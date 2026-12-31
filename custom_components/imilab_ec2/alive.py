"""Finds out whether a camera is still there, and how its battery is.

The gateway does not say when it loses a camera. It goes on listing it with the
last battery level it got, so a dead camera looks like one with nothing to see,
and the level of a living one can be hours old.

But one question the gateway passes on, `get_camera_prop`: a camera answers it
within two seconds, asleep or not, with its battery and its Wi-Fi as they are at
that moment, and a dead one never does. As it wakes the camera for a moment, it is
asked only

* when nothing else has been heard from it for an hour,
* when it has just started to send video, which costs nothing, and
* every hour for a battery reading, unless the owner has set another interval or
  turned that off.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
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
# How often to look whether a dead camera is back, and how often once it has been
# gone for a few hours. One that is back says so by itself as well: its values in
# the list of the gateway change.
DEAD = timedelta(minutes=30)
DEAD_CHECKS = 6
DEAD_LATER = timedelta(hours=2)
# A camera that sends video is awake, and asking it costs nothing. Once is enough
# for somebody who opens and closes it a few times in a row.
WATCHED = timedelta(minutes=10)


def _span(length: timedelta) -> str:
    """How long, in words a diary can do with."""
    minutes = int(length.total_seconds() // 60)
    days, minutes = divmod(minutes, 1440)
    hours, minutes = divmod(minutes, 60)
    if days:
        return f"{days} d {hours} h"
    return f"{hours} h {minutes} min" if hours else f"{minutes} min"


class Alive:
    """Looks after the cameras of one gateway."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: Ec2Coordinator,
        gateway: MiioGateway | None,
        every: Callable[[], int] = lambda: 0,
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._gateway = gateway
        # Hours between battery readings, 0 for none of its own.
        self._every = every
        self._task: asyncio.Task[None] | None = None
        self._misses: dict[str, int] = {}
        self._ask_at: dict[str, datetime] = {}
        self._asked_at: dict[str, datetime] = {}
        # When each camera was last asked, answered or not.
        self._tried: dict[str, datetime] = {}
        # Kept over a restart: whoever is told when a camera dies must not be told
        # again because Home Assistant has started.
        self._state = coordinator.journal.answers
        self.asked = 0
        coordinator.video_started = self.async_video_started
        # A camera that was dead before the restart is not asked again at once.
        for slug, alive in self._state.items():
            if alive is False:
                self._ask_at[slug] = dt_util.utcnow() + DEAD

    @property
    def can_ask(self) -> bool:
        """Whether there is a miio token to ask a camera with."""
        return self._gateway is not None

    def state(self, slug: str) -> bool | None:
        """Whether the camera answers; None when that is not known."""
        return self._state.get(slug)

    def last_checked(self, slug: str) -> datetime | None:
        """When it was last known whether the camera is there."""
        moments = (self._asked_at.get(slug), self._coordinator.last_heard(slug))
        return max((moment for moment in moments if moment), default=None)

    def _last_try(self, slug: str) -> datetime | None:
        """When the camera last said how it is, or was last asked in vain."""
        moments = (self._coordinator.battery(slug).asked_at, self._tried.get(slug))
        return max((moment for moment in moments if moment), default=None)

    def _reading_due(self, slug: str, now: datetime) -> bool:
        """Whether it is time for a battery reading the owner has asked for."""
        hours = self._every()
        if not hours:
            return False
        tried = self._last_try(slug)
        return tried is None or now - tried >= timedelta(hours=hours)

    @callback
    def async_check(self) -> None:
        """Ask those it is time to ask."""
        now = dt_util.utcnow()
        due = []
        for slug in self._coordinator.data or {}:
            heard = self._coordinator.last_heard(slug)
            if heard is not None and now - heard < FRESH:
                self._set(slug, True)
                if not self._reading_due(slug, now):
                    continue
            asked = self._ask_at.get(slug)
            if asked is None or now >= asked:
                due.append(slug)
        self._ask(due)

    @callback
    def async_video_started(self, slug: str) -> None:
        """The camera is awake, so it can say how its battery is for nothing."""
        tried = self._last_try(slug)
        if tried is None or dt_util.utcnow() - tried >= WATCHED:
            self._ask([slug])

    def _ask(self, slugs: list[str]) -> None:
        if not slugs or self._gateway is None:
            return
        if self._task and not self._task.done():
            return
        self._task = self._entry.async_create_background_task(
            self._hass, self._async_ask(slugs), f"{DOMAIN} alive {self._entry.title}"
        )

    async def _async_ask(self, slugs: list[str]) -> None:
        assert self._gateway is not None
        for slug in slugs:
            camera = self._coordinator.data.get(slug)
            if camera is None:
                continue
            self.asked += 1
            self._tried[slug] = dt_util.utcnow()
            try:
                answer = await self._hass.async_add_executor_job(
                    self._gateway.ask_camera, "get_camera_prop", [camera.mac, 0]
                )
            except MiioError as err:
                await self._async_missed(slug, err)
            else:
                self._coordinator.async_camera_answered(
                    slug, answer.result, (answer.seconds, answer.attempt)
                )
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
        # One lost question raises no alarm, but it is worth knowing later.
        self._coordinator.journal.note_no_answer(slug, now)
        if self._misses[slug] >= MISSES:
            later = self._misses[slug] >= MISSES + DEAD_CHECKS
            self._ask_at[slug] = now + (DEAD_LATER if later else DEAD)
            self._set(slug, False)
        self._coordinator.async_update_listeners()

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
        since = self._coordinator.journal.offline.get(slug)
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
            # What there is to tell a flat battery from a camera that hangs.
            if known := self._coordinator.last_known(slug):
                text += f". What is known: {known}"
            _LOGGER.warning(text)
            self._coordinator.journal.add(text)
        elif before is False:
            text = f"{name}: answers again"
            if since is not None:
                text += f" after {_span(dt_util.utcnow() - since)}"
            _LOGGER.info(text)
            self._coordinator.journal.add(text)
        # Not at once: this runs while the listeners are being told already.
        self._hass.loop.call_soon(self._coordinator.async_update_listeners)

    def diagnostics(self) -> dict[str, Any]:
        return {
            "answers": self._state,
            "missed": self._misses,
            "asked_since_start": self.asked,
            "hours_between_battery_readings": self._every(),
            # For each method: calls, attempts left unanswered, calls that got
            # no answer at all. `get_camera_prop` is the one that goes on to the
            # camera; the others are answered by the gateway itself.
            "gateway_calls": dict(self._gateway.calls) if self._gateway else None,
        }
