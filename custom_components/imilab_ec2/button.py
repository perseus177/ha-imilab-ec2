"""Buttons that end the streams of a camera, or the wait before the next one.

Closing the picture is not always enough: the connection of the viewer, and with
it the camera, can go on for hours after that. Press "Stop stream" from an
automation when the viewing is over.

After the time limit the camera stays off while anybody keeps asking for it,
because a player that was left open can't be told from a person. "Allow viewing"
is how a person says so. While the camera is running it starts the time limit
again, so that somebody who joins late gets as much of it as the first viewer.
"""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .camera import camera_device_info
from .coordinator import Ec2RuntimeData
from .go2rtc_manager import Go2rtcError


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data: Ec2RuntimeData = entry.runtime_data
    async_add_entities(
        button(data, slug)
        for slug in data.coordinator.data
        for button in (Ec2StopStreamButton, Ec2AllowViewingButton)
    )


class Ec2CameraButton(ButtonEntity):
    """A button on the device of one camera."""

    _attr_has_entity_name = True

    def __init__(self, data: Ec2RuntimeData, slug: str) -> None:
        self._data = data
        self._slug = slug
        self._attr_unique_id = f"{slug}_{self._attr_translation_key}"

    @property
    def device_info(self) -> DeviceInfo:
        return camera_device_info(
            self._data, self._slug, self._data.coordinator.data.get(self._slug)
        )


class Ec2StopStreamButton(Ec2CameraButton):
    """Ends the streams of one camera, whoever watches them."""

    _attr_translation_key = "stop_stream"

    async def async_press(self) -> None:
        try:
            await self._data.go2rtc.async_stop_camera(self._slug)
        except Go2rtcError as err:
            raise HomeAssistantError(f"Could not stop the stream: {err}") from err


class Ec2AllowViewingButton(Ec2CameraButton):
    """Lets one camera be opened at once, or go on for the whole time again."""

    _attr_translation_key = "allow_viewing"

    async def async_press(self) -> None:
        try:
            ended, renewed = await self._data.go2rtc.async_allow_camera(self._slug)
        except Go2rtcError as err:
            raise HomeAssistantError(f"Could not allow viewing: {err}") from err
        if ended:
            self._data.coordinator.async_viewing_allowed(self._slug)
        if renewed:
            self._data.coordinator.async_viewing_renewed(self._slug)
