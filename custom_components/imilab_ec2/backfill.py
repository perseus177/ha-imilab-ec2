"""Fills the gaps in the saved clips from the SD card of the gateway.

The clips come from the Xiaomi cloud, and what does not get there is missing:
above all everything that happened while the internet was down. The gateway has
recorded it on its card all the same. So compare the two now and then, and fetch
from the card what there is no clip of.

It takes its time, half a minute for every clip, and gives way to anybody who
wants to see the camera or a recording.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util

from .card import SdCard
from .const import DOMAIN
from .go2rtc_manager import CardBusy, Go2rtcError
from .recordings import CLIP_LEAD, EARLY, LATE, DiskFull, clip_name, write_file

if TYPE_CHECKING:
    from .coordinator import Ec2Coordinator
    from .recordings import Recordings

_LOGGER = logging.getLogger(__name__)

# When to compare: a while after the start, after the cloud was out of reach, and
# every few hours, because it can lose a clip on an ordinary day as well.
FIRST_PAUSE = 600
INTERVAL = 6 * 3600
BUSY_PAUSE = 300
# A clip can take this long to get here through the cloud, so leave it that time.
SETTLE = 1200
# On the first day do not go back further than this; the card holds years.
FIRST_LOOKBACK = 86400
ATTEMPTS = 3
BETWEEN = 5


def match(recordings: Iterable[int], clips: Iterable[int]) -> set[int]:
    """The recordings there is a clip of; both are times in seconds.

    Each clip belongs to the last recording before it that has none yet.
    """
    left = sorted(recordings)
    matched = set()
    for clip in sorted(clips):
        fitting = [at for at in left if clip - LATE <= at <= clip + EARLY]
        if fitting:
            left.remove(fitting[-1])
            matched.add(fitting[-1])
    return matched


def saved_clips(folder: Path) -> list[int]:
    """The times of the clips in the media folder, as their names say."""
    times = []
    for file in folder.glob("????-??-??/??-??-??.mp4"):
        try:
            moment = datetime.strptime(
                f"{file.parent.name} {file.stem}", "%Y-%m-%d %H-%M-%S"
            ).replace(tzinfo=dt_util.get_default_time_zone())
        except ValueError:
            continue
        times.append(int(moment.timestamp()))
    return times


class Backfill:
    """Looks after the clips of one gateway."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: Ec2Coordinator,
        recordings: Recordings,
        cards: dict[str, SdCard],
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._journal = coordinator.journal
        self._recordings = recordings
        self._cards = cards
        self._task: asyncio.Task[None] | None = None
        self._next_at = time.monotonic() + FIRST_PAUSE
        self._cloud_down = False
        self._attempts: dict[int, int] = {}
        # Runs in a row that the card could not be read at all.
        self._failures = 0
        self.saved = 0
        self.missing: int | None = None
        self.last_error: str | None = None

    @callback
    def async_check(self) -> None:
        """Compare if it is time to."""
        down = self._coordinator.cloud_down
        if self._cloud_down and not down:
            # The gateway may still be sending what it could not send before.
            self._next_at = min(self._next_at, time.monotonic() + SETTLE)
        self._cloud_down = down

        if self._task and not self._task.done():
            return
        if down or self._recordings.days <= 0 or time.monotonic() < self._next_at:
            return
        self._task = self._entry.async_create_background_task(
            self._hass, self._async_run(), f"{DOMAIN} backfill {self._entry.title}"
        )

    async def _async_run(self) -> None:
        pause = BUSY_PAUSE
        try:
            if self._recordings.busy:
                return  # what comes from the cloud goes first
            missing = await self._async_missing()
            self.missing = len(missing)
            for start, card in missing:
                if self._recordings.days <= 0:
                    break
                await self._async_fetch(start, card)
                self.missing -= 1
                await asyncio.sleep(BETWEEN)
        except CardBusy as err:
            _LOGGER.debug("%s: the SD card has to wait: %s", self._entry.title, err)
        except DiskFull:
            self.last_error = "too little space is left"
            pause = INTERVAL
        except (Go2rtcError, OSError) as err:
            _LOGGER.debug("%s: SD card: %s", self._entry.title, err)
            self.last_error = str(err) or type(err).__name__
            # A card that cannot be read is not tried every five minutes for good.
            self._failures += 1
            pause = min(BUSY_PAUSE * 2 ** (self._failures - 1), INTERVAL)
        else:
            self.last_error = None
            self._failures = 0
            pause = INTERVAL
        finally:
            self._next_at = time.monotonic() + pause

    async def _async_missing(self) -> list[tuple[int, SdCard]]:
        """The recordings without a clip, the newest first."""
        now = int(time.time())
        if not self._journal.card_from:
            self._journal.card_from = now - FIRST_LOOKBACK
        oldest = max(now - self._recordings.days * 86400, self._journal.card_from)

        found: dict[int, SdCard] = {}
        for card in self._cards.values():
            for start in await card.async_list(max_age=0):
                if start >= oldest:
                    found[start] = card
        clips = await self._hass.async_add_executor_job(
            saved_clips, self._recordings.folder
        )
        # Once there was a clip, it is settled: somebody may delete it later, and
        # does not want to have it back.
        done = {start for start in self._journal.card_done if start >= oldest}
        done |= match(found, clips)
        self._journal.card_done = done
        self._journal.save()
        return [
            (start, found[start])
            for start in sorted(found, reverse=True)
            if start not in done and start < now - SETTLE
        ]

    async def _async_fetch(self, start: int, card: SdCard) -> None:
        video = self._recordings.folder / f"{clip_name(start + CLIP_LEAD)}.mp4"
        try:
            playback = await card.async_play(start, person=False)
            data = await playback.async_whole()
            data, photo = await self._recordings.async_convert(data, photo=True)
        except CardBusy:
            raise
        except Go2rtcError as err:
            attempts = self._attempts[start] = self._attempts.get(start, 0) + 1
            if attempts < ATTEMPTS:
                raise
            _LOGGER.warning(
                "%s: gave up on the recording of %s on the SD card: %s",
                self._entry.title,
                clip_name(start + CLIP_LEAD),
                err,
            )
        else:
            if photo:
                await self._hass.async_add_executor_job(
                    write_file, video.with_suffix(".jpg"), photo
                )
            await self._hass.async_add_executor_job(write_file, video, data)
            self.saved += 1
            self._journal.card_filled.add(start)
            _LOGGER.info(
                "%s: the clip of %s was missing and comes from the SD card",
                self._entry.title,
                clip_name(start + CLIP_LEAD),
            )
        self._attempts.pop(start, None)
        self._journal.card_done.add(start)
        self._journal.save()

    def diagnostics(self) -> dict[str, Any]:
        return {
            "saved_since_start": self.saved,
            "missing": self.missing,
            "settled": len(self._journal.card_done),
            "filled": len(self._journal.card_filled),
            "next_in_s": round(self._next_at - time.monotonic()),
            "last_error": self.last_error,
        }
