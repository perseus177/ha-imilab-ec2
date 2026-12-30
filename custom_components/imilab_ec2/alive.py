"""Finds out whether a camera is still there.

The gateway does not say when it loses a camera. It goes on listing it with the
last battery level it got, so a dead camera looks like one with nothing to see.

But one question the gateway passes on, `get_camera_prop`: a camera answers it
within two seconds, asleep or not, and a dead one never does. As it wakes the
camera for a moment, it is only asked when nothing else has been heard from it for
an hour, and a camera that records motion is not asked at all.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .miio import MiioError, MiioGateway

if TYPE_CHECKING:
    from .coordinator import Ec2Coordinator

_LOGGER = logging.getLogger(__name__)

# A sign of life is good for this long.
FRESH = timedelta(hours=1)
# One question can get lost, so ask again before raising the alarm.
SOON = timedelta(minutes=10)
MISSES = 2
# How often to look whether a dead camera is back.
DEAD = timedelta(minutes=30)


class Alive:
    """Looks after the cameras of one gateway."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: Ec2Coordinator,
        gateway: MiioGateway | None,
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._gateway = gateway
        self._task: asyncio.Task[None] | None = None
        self._misses: dict[str, int] = {}
        self._ask_at: dict[str, datetime] = {}
        self._asked_at: dict[str, datetime] = {}
        # Kept over a restart: whoever is told when a camera dies must not be told
        # again because Home Assistant has started.
        self._state = coordinator.journal.answers
        self.asked = 0

    def state(self, slug: str) -> bool | None:
        """Whether the camera answers; None when that is not known."""
        return self._state.get(slug)

    def last_checked(self, slug: str) -> datetime | None:
        """When it was last known whether the camera is there."""
        moments = (self._asked_at.get(slug), self._coordinator.last_heard(slug))
        return max((moment for moment in moments if moment), default=None)

    @callback
    def async_check(self) -> None:
        """Ask those it is time to ask."""
        now = dt_util.utcnow()
        due = []
        for slug in self._coordinator.data or {}:
            heard = self._coordinator.last_heard(slug)
            asked = self._ask_at.get(slug)
            if heard is not None and now - heard < FRESH:
                self._set(slug, True)
            elif asked is None or now >= asked:
                due.append(slug)
        if not due or self._gateway is None or (self._task and not self._task.done()):
            return
        self._task = self._entry.async_create_background_task(
            self._hass, self._async_ask(due), f"{DOMAIN} alive {self._entry.title}"
        )

    async def _async_ask(self, slugs: list[str]) -> None:
        assert self._gateway is not None
        for slug in slugs:
            camera = self._coordinator.data.get(slug)
            if camera is None:
                continue
            self.asked += 1
            try:
                await self._hass.async_add_executor_job(
                    self._gateway.call, "get_camera_prop", [camera.mac, 0]
                )
            except MiioError as err:
                await self._async_missed(slug, err)
            else:
                self._coordinator.async_heard(slug)
                self._set(slug, True)

    async def _async_missed(self, slug: str, err: MiioError) -> None:
        assert self._gateway is not None
        now = dt_util.utcnow()
        self._ask_at[slug] = now + SOON
        try:
            await self._hass.async_add_executor_job(self._gateway.camera_list)
        except MiioError:
            _LOGGER.debug("Neither the gateway nor the camera %s answers", slug)
            return  # that says nothing about the camera
        self._asked_at[slug] = now
        self._misses[slug] = self._misses.get(slug, 0) + 1
        _LOGGER.debug("%s does not answer (%d): %s", slug, self._misses[slug], err)
        if self._misses[slug] >= MISSES:
            self._ask_at[slug] = now + DEAD
            self._set(slug, False)

    @callback
    def _set(self, slug: str, alive: bool) -> None:
        if alive:
            self._misses.pop(slug, None)
            self._ask_at.pop(slug, None)
        before = self._state.get(slug)
        if before is alive:
            if not alive:
                # Known from before the time was noted.
                self._coordinator.journal.note_offline(slug, True)
            return
        self._state[slug] = alive
        self._coordinator.journal.note_offline(slug, not alive)
        self._coordinator.journal.save()
        name = self._coordinator.name_for(slug)
        if not alive:
            text = (
                f"{name}: does not answer any more. It is off, discharged, frozen or "
                "out of reach of the gateway. Turn it off and on with its button, and "
                "charge it if that does not help"
            )
            _LOGGER.warning(text)
            self._coordinator.journal.add(text)
        elif before is False:
            text = f"{name}: answers again"
            _LOGGER.info(text)
            self._coordinator.journal.add(text)
        # Not at once: this runs while the listeners are being told already.
        self._hass.loop.call_soon(self._coordinator.async_update_listeners)

    def diagnostics(self) -> dict[str, Any]:
        return {
            "answers": self._state,
            "missed": self._misses,
            "asked_since_start": self.asked,
        }
