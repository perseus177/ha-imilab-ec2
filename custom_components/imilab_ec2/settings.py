"""The settings of the gateway and its cameras that the Mi Home app offers.

The gateway keeps them and answers by itself, so reading and changing them does
not wake a camera. The commands are those of the app's own page for this gateway.

Night vision is left out on purpose: `set_night_mode` goes unanswered while the
camera sleeps. So are formatting and ejecting the SD card.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import time
from typing import Any

from homeassistant.exceptions import HomeAssistantError

from .miio import CameraInfo, MiioError
from .xiaomi_cloud import XiaomiCloudError

_LOGGER = logging.getLogger(__name__)

# What the app offers.
CLIP_LENGTHS = (10, 15, 20, 25, 30)
THRESHOLDS = (10, 20, 40, 60)
SD_STATES = {
    0: "ok",
    1: "missing",
    2: "full",
    3: "error",
    4: "formatting",
    5: "ejected",
}

# Newer camera hardware than this has its own pair of commands, which counts the
# interval between two alarms in seconds instead of minutes.
_OLD_HARDWARE = 110100
_MODE, _FROM, _TO, _LENGTH = 0, 1, 3, 7
# 0 is off and 1 the whole day, but the app itself only ever sends this one.
_BY_TIME = 2


def _suffix(camera: CameraInfo) -> str:
    try:
        return "2" if int(camera.hardver or 0) > _OLD_HARDWARE else ""
    except ValueError:
        return ""


class GatewaySettings:
    """Reads and changes the settings of one gateway."""

    def __init__(self, call: Callable[[str, list[Any]], Awaitable[Any]]) -> None:
        self._call = call
        # Per camera: [mode, from h, from min, to h, to min, push, interval, length]
        self._monitoring: dict[str, list[int]] = {}
        # [state, total MB, free MB]
        self.sd_card: list[int] | None = None
        self.threshold: int | None = None

    async def async_read(self, cameras: list[CameraInfo]) -> None:
        """Read everything; what does not answer keeps its last value."""
        for camera in cameras:
            await self._async_try(self._async_read_monitoring(camera))
        await self._async_try(self._async_read_sd_card())
        await self._async_try(self._async_read_threshold())

    @staticmethod
    async def _async_try(reading: Awaitable[None]) -> None:
        try:
            await reading
        except (MiioError, XiaomiCloudError, ValueError) as err:
            _LOGGER.debug("Could not read a setting: %s", err)

    async def _async_numbers(self, method: str, params: list[Any], count: int) -> list:
        reply = await self._call(method, params)
        if (
            not isinstance(reply, list)
            or len(reply) < count
            or not all(isinstance(item, int) for item in reply)
        ):
            raise ValueError(f"{method}: unexpected reply {str(reply)[:100]}")
        return reply

    async def _async_read_monitoring(self, camera: CameraInfo) -> None:
        self._monitoring[camera.slug] = await self._async_numbers(
            f"get_alarm_config{_suffix(camera)}", [camera.mac], 7
        )

    async def _async_read_sd_card(self) -> None:
        self.sd_card = await self._async_numbers("get_sd_storage", [], 3)

    async def _async_read_threshold(self) -> None:
        self.threshold = (await self._async_numbers("get_power_threshold", [], 1))[0]

    # -- what the entities show -----------------------------------------------

    def monitoring(self, slug: str) -> bool | None:
        """Whether the camera reacts to motion at all."""
        config = self._monitoring.get(slug)
        return bool(config[_MODE]) if config else None

    def _time(self, slug: str, at: int) -> time | None:
        if not (config := self._monitoring.get(slug)):
            return None
        if config[at] >= 24:
            return time(23, 59)
        return time(config[at], config[at + 1])

    def start(self, slug: str) -> time | None:
        return self._time(slug, _FROM)

    def end(self, slug: str) -> time | None:
        return self._time(slug, _TO)

    def clip_length(self, slug: str) -> int | None:
        """In seconds; None when the camera does not say."""
        config = self._monitoring.get(slug)
        return config[_LENGTH] if config and len(config) > _LENGTH else None

    # -- changes ---------------------------------------------------------------

    async def _async_change(self, camera: CameraInfo, changes: dict[int, int]) -> None:
        """Change part of the monitoring settings, which are written as a whole."""
        try:
            # Somebody may have changed the others in Mi Home meanwhile.
            await self._async_read_monitoring(camera)
            config = list(self._monitoring[camera.slug])
            for at, value in changes.items():
                config[at] = value
            await self._async_set(
                f"set_alarm_config{_suffix(camera)}", [camera.mac, *config]
            )
            await self._async_read_monitoring(camera)
        except (MiioError, XiaomiCloudError, ValueError) as err:
            raise HomeAssistantError(f"Could not change the setting: {err}") from err
        after = self._monitoring[camera.slug]
        if any(after[at] != value for at, value in changes.items()):
            raise HomeAssistantError("The gateway did not take the setting over")

    async def _async_set(self, method: str, params: list[Any]) -> None:
        reply = await self._call(method, params)
        if str(reply).strip("[]'\"").lower() != "ok":
            raise ValueError(f"{method}: {str(reply)[:100]}")

    async def async_set_monitoring(self, camera: CameraInfo, on: bool) -> None:
        await self._async_change(camera, {_MODE: _BY_TIME if on else 0})

    async def async_set_start(self, camera: CameraInfo, value: time) -> None:
        await self._async_change(camera, {_FROM: value.hour, _FROM + 1: value.minute})

    async def async_set_end(self, camera: CameraInfo, value: time) -> None:
        await self._async_change(camera, {_TO: value.hour, _TO + 1: value.minute})

    async def async_set_clip_length(self, camera: CameraInfo, seconds: int) -> None:
        if self.clip_length(camera.slug) is None:
            raise HomeAssistantError("This camera does not offer a clip length")
        await self._async_change(camera, {_LENGTH: seconds})

    async def async_set_threshold(self, percent: int) -> None:
        try:
            await self._async_set("set_power_threshold", [str(percent)])
            await self._async_read_threshold()
        except (MiioError, XiaomiCloudError, ValueError) as err:
            raise HomeAssistantError(f"Could not change the setting: {err}") from err

    def diagnostics(self) -> dict[str, Any]:
        return {
            "monitoring": self._monitoring,
            "sd_card": self.sd_card,
            "low_battery_level": self.threshold,
        }
