"""Knows which motions were people.

The Xiaomi cloud looks at the clip of every motion and tags those that show a
person. The Mi Home app uses the tags to filter its list. They are asked for by
the name of the clip, so neither the gateway nor the camera is involved.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN
from .recordings import clip_name
from .xiaomi_cloud import XiaomiCloudError

if TYPE_CHECKING:
    from .coordinator import CloudSource, Ec2Coordinator

_LOGGER = logging.getLogger(__name__)

# How far back to ask at first, and how long the answers are kept.
LOOKBACK = 14 * 86400
KEEP = 60 * 86400
# A clip without a tag may only be waiting for one. Ask again in quick
# succession at first, then with every poll, and settle for "no person" later.
QUICK = 180
QUICK_PAUSE = 20
WAIT = 900
RETRY_PAUSE = 300
# How many clips to ask about in one call.
BATCH = 50


class People:
    """Asks the cloud about the motions of one gateway."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: Ec2Coordinator,
        cloud: CloudSource,
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._journal = coordinator.journal
        self._cloud = cloud
        self._task: asyncio.Task[None] | None = None
        # Clips without a tag so far, by the time of their event.
        self._pending: dict[int, str] = {}
        # The newest event of the last list, None before the first one.
        self._listed: int | None = None
        self._retry_at = 0.0
        self.last_error: str | None = None
        # How long after its motion the latest tag was seen.
        self.last_delay: int | None = None

    @callback
    def async_check(self) -> None:
        """Ask the cloud if there is anything to ask about."""
        if self._task and not self._task.done():
            return
        if time.monotonic() < self._retry_at:
            return
        if self._pending or self._unlisted():
            self._task = self._entry.async_create_background_task(
                self._hass, self._async_run(), f"{DOMAIN} people {self._entry.title}"
            )

    def _unlisted(self) -> bool:
        if self._listed is None:
            return True
        motion = self._coordinator.last_motion
        return motion is not None and int(motion.timestamp()) > self._listed

    async def _async_run(self) -> None:
        try:
            while True:
                if self._unlisted():
                    await self._async_list()
                await self._async_ask()
                newest = max(self._pending, default=0)
                if time.time() - newest > QUICK:
                    break
                await asyncio.sleep(QUICK_PAUSE)
        except (XiaomiCloudError, ValueError) as err:
            self._retry_at = time.monotonic() + RETRY_PAUSE
            if self.last_error is None:
                _LOGGER.warning(
                    "%s: could not ask the cloud which motions were people: %s; "
                    "trying again every %d min",
                    self._entry.title,
                    err,
                    RETRY_PAUSE // 60,
                )
            self.last_error = str(err) or type(err).__name__
        else:
            self.last_error = None

    async def _async_list(self) -> None:
        motion = self._coordinator.last_motion
        since = max(int(time.time()) - LOOKBACK, self._journal.people_asked - WAIT)
        clips = await self._cloud.async_clips(since)
        for clip in clips:
            if clip.time not in self._journal.people:
                self._pending[clip.time] = clip.video
        self._listed = max(
            [clip.time for clip in clips]
            + ([int(motion.timestamp())] if motion else [])
            + [self._listed or 0]
        )

    async def _async_ask(self) -> None:
        asked = sorted(self._pending.items(), reverse=True)
        found: set[int] = set()
        for start in range(0, len(asked), BATCH):
            batch = asked[start : start + BATCH]
            tagged = await self._cloud.async_people([name for _, name in batch])
            found |= {moment for moment, name in batch if name in tagged}
        now = int(time.time())
        self._pending = {
            moment: name
            for moment, name in self._pending.items()
            if moment not in found and now - moment < WAIT
        }
        self._journal.people = {
            moment for moment in self._journal.people | found if now - moment < KEEP
        }
        self._journal.people_asked = max(self._journal.people_asked, self._listed or 0)
        self._journal.save()
        if found:
            self.last_delay = now - max(found)
            self._coordinator.async_update_listeners()

    def names(self) -> list[str]:
        """The clips that show a person, as `<day>/<time>`."""
        return [clip_name(moment) for moment in sorted(self._journal.people)]

    def diagnostics(self) -> dict[str, Any]:
        people = self._journal.people
        return {
            "known": len(people),
            "last": datetime.fromtimestamp(max(people), tz=UTC).isoformat()
            if people
            else None,
            "last_delay_s": self.last_delay,
            "pending": len(self._pending),
            "last_error": self.last_error,
        }


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/people"})
@callback
def ws_people(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Tell the card which clips show a person, by the folder they are in."""
    result: dict[str, list[str]] = {}
    for entry in hass.config_entries.async_entries(DOMAIN):
        data = getattr(entry, "runtime_data", None)
        if data is None or data.people is None or data.recordings is None:
            continue
        if folder := data.recordings.folder_name:
            result[folder] = data.people.names()
    connection.send_result(msg["id"], result)
