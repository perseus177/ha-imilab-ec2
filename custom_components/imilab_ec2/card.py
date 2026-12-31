"""The recordings on the SD card of a gateway.

The gateway records every motion on its card, whether the internet is there or
not, and keeps them for years. go2rtc reads the card for us (see internal/xiaomi/
card.go in our fork); neither the camera nor its battery is involved.

Two things limit what can be done with it. The gateway plays a recording at the
pace it was recorded, so half a minute takes half a minute. And it serves one
client at a time: whoever watches the camera live goes first.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import AsyncIterator
from datetime import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util

from .go2rtc_manager import CardBusy, Go2rtcError

if TYPE_CHECKING:
    from .go2rtc_manager import Go2rtcManager

_LOGGER = logging.getLogger(__name__)

# The list is fetched again when it is older than this. Reading it takes the
# gateway about two seconds.
LIST_TTL = 120
# How many recordings are kept in memory after they have been played, about 3 MB
# each. A player asks for the same one several times.
KEEP_PLAYED = 6
# How long to wait for the previous reading of the card to end.
BUSY_TRIES = 8
# The sensor of the card says how many recordings there are and how far back they
# go. For that the list is read a minute after the start and whenever nobody has
# read it for this long; after a reading that failed, a while later, and later
# still each time it fails again.
CONTENT_FIRST = 60
CONTENT_TTL = 6 * 3600
CONTENT_RETRY = 600


class Playback:
    """One recording on its way from the card, for any number of readers."""

    def __init__(self) -> None:
        self.data = bytearray()
        self.error: Exception | None = None
        self.done = False
        self._changed = asyncio.Condition()

    async def async_add(self, chunk: bytes) -> None:
        async with self._changed:
            self.data += chunk
            self._changed.notify_all()

    async def async_end(self, error: Exception | None = None) -> None:
        async with self._changed:
            self.error = error
            self.done = True
            self._changed.notify_all()

    async def async_started(self) -> None:
        """Wait for the first piece; raises what went wrong instead."""
        async with self._changed:
            await self._changed.wait_for(lambda: self.data or self.done)
        if self.error is not None:
            raise self.error

    async def async_whole(self) -> bytes:
        async with self._changed:
            await self._changed.wait_for(lambda: self.done)
        if self.error is not None:
            raise self.error
        return bytes(self.data)

    async def async_chunks(self) -> AsyncIterator[bytes]:
        at = 0
        while True:
            async with self._changed:
                await self._changed.wait_for(
                    lambda at=at: len(self.data) > at or self.done
                )
                chunk = bytes(self.data[at:])
            if chunk:
                at += len(chunk)
                yield chunk
            elif self.error is not None:
                raise self.error
            else:
                return


class SdCard:
    """Reads the card of one gateway, one thing at a time."""

    def __init__(self, hass: HomeAssistant, manager: Go2rtcManager, mac: str) -> None:
        self._hass = hass
        self._manager = manager
        self._mac = mac
        self._list: dict[int, int] = {}
        self._listed_at: float | None = None
        # The same moment by the clock, for whoever is shown what is on the card.
        self.listed: datetime | None = None
        self._list_lock = asyncio.Lock()
        self._content_task: asyncio.Task[None] | None = None
        self._content_at = time.monotonic() + CONTENT_FIRST
        self._content_failures = 0
        self._played: OrderedDict[int, Playback] = OrderedDict()
        self._task: asyncio.Task[None] | None = None
        self._play_lock = asyncio.Lock()

    async def async_list(self, max_age: float = LIST_TTL) -> dict[int, int]:
        """The recordings: their length in seconds by the time they start."""
        async with self._list_lock:
            if self._listed_at is None or time.monotonic() - self._listed_at >= max_age:
                if self._listed_at is not None and self.playing:
                    return self._list  # rather an older one than to interrupt it
                reply = await self._async_patiently(
                    lambda: self._manager.async_card_list(self._mac)
                )
                self._list = dict(sorted(reply))
                self._listed_at = time.monotonic()
                self.listed = dt_util.utcnow()
            return self._list

    def content(self) -> dict[str, Any] | None:
        """What is on the card, as the list last read says; None before that."""
        if self.listed is None:
            return None
        return {
            "recordings": len(self._list),
            "oldest": min(self._list, default=None),
            "newest": max(self._list, default=None),
            "seconds": sum(self._list.values()),
            "listed": self.listed,
        }

    @callback
    def async_keep_listed(self) -> None:
        """Read the list when nobody has for hours, for the sensor of the card."""
        now = time.monotonic()
        if self._content_task is not None and not self._content_task.done():
            return
        if now < self._content_at:
            return
        if self._listed_at is not None and now - self._listed_at < CONTENT_TTL:
            return
        self._content_task = self._hass.async_create_background_task(
            self._async_read_content(), f"SD card {self._mac} content"
        )

    async def _async_read_content(self) -> None:
        try:
            await self.async_list(max_age=CONTENT_TTL)
        except Go2rtcError as err:
            # Somebody is watching the camera, or the card cannot be read now.
            _LOGGER.debug("SD card: no list for the sensor: %s", err)
            self._content_failures += 1
            pause = min(CONTENT_RETRY * 2 ** (self._content_failures - 1), CONTENT_TTL)
        else:
            self._content_failures = 0
            pause = CONTENT_RETRY
        self._content_at = time.monotonic() + pause

    async def _async_patiently(self, call):
        """The gateway needs a moment to let go of the previous reading."""
        for attempt in range(BUSY_TRIES):
            try:
                return await call()
            except CardBusy as err:
                if err.watched or attempt == BUSY_TRIES - 1:
                    raise
                await asyncio.sleep(0.5)
        raise AssertionError  # not reached

    @property
    def playing(self) -> bool:
        return self._task is not None and not self._task.done()

    async def async_play(self, start: int, *, person: bool = True) -> Playback:
        """Play a recording, or go on with one that is being played already.

        A person goes first and ends what is being played for somebody else.
        """
        async with self._play_lock:
            return await self._async_play(start, person)

    async def _async_play(self, start: int, person: bool) -> Playback:
        played = self._played.get(start)
        if played is not None and played.error is None:
            self._played.move_to_end(start)
            return played

        seconds = (await self.async_list()).get(start)
        if seconds is None:
            raise Go2rtcError("this recording is not on the card any more")
        if self.playing:
            if not person:
                raise CardBusy("another recording is being played", watched=False)
            assert self._task is not None
            self._task.cancel()
            await asyncio.wait([self._task])

        playback = self._played[start] = Playback()
        self._played.move_to_end(start)
        while len(self._played) > KEEP_PLAYED:
            self._played.popitem(last=False)
        self._task = self._hass.async_create_background_task(
            self._async_read(playback, start, seconds), f"SD card {self._mac} {start}"
        )
        return playback

    async def _async_read(self, playback: Playback, start: int, seconds: int) -> None:
        async def read() -> None:
            async for chunk in self._manager.async_card_clip(self._mac, start, seconds):
                await playback.async_add(chunk)

        try:
            await self._async_patiently(read)
        except asyncio.CancelledError:
            await playback.async_end(
                CardBusy("interrupted by another recording", watched=False)
            )
            raise
        except Go2rtcError as err:
            _LOGGER.debug("SD card: recording %s: %s", start, err)
            await playback.async_end(err)
        except Exception as err:  # nobody may be left waiting
            _LOGGER.exception("SD card: recording %s", start)
            await playback.async_end(Go2rtcError(str(err)))
        else:
            await playback.async_end()

    @callback
    def async_cancel(self) -> None:
        if self._task is not None:
            self._task.cancel()
        if self._content_task is not None:
            self._content_task.cancel()
