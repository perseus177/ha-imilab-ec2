"""A diary of one gateway and its cameras, kept across restarts.

The cameras fail over days, not minutes: one goes quiet, its battery level stays
where it was, and weeks later nobody can tell when that happened. The Home
Assistant log is gone by then. This keeps the few lines that answer it, and goes
into the diagnostics.
"""

from __future__ import annotations

from collections import deque
from datetime import datetime
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .battery import BatteryRecord
from .const import AWAKE_ANSWER, DOMAIN

STORE_VERSION = 1
SAVE_DELAY = 30
LINES = 1000
# Readings of the battery and the Wi-Fi kept for each camera.
READINGS = 1000
# Where a reading came from: the camera said so itself when it was asked, the
# gateway showed what it had been told before, or the camera was asked and stayed
# silent.
CAMERA = "camera"
LISTED = "gateway"
NO_ANSWER = "no answer"


def journal_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    return Store(hass, STORE_VERSION, f"{DOMAIN}.journal_{entry_id}")


class Journal:
    """The lines, and what else has to survive a restart."""

    def __init__(self, store: Store[dict[str, Any]] | None = None) -> None:
        self._store = store
        self.lines: deque[str] = deque(maxlen=LINES)
        # When each camera was last known to be alive, per slug.
        self.heard: dict[str, datetime] = {}
        # When the gateway started, as far as its uptime says.
        self.gateway_boot: datetime | None = None
        self.batteries: dict[str, BatteryRecord] = {}
        # The latest low battery report that has been dealt with.
        self.low_seen: datetime | None = None
        # The motions whose clips have been dealt with, by the time of the event,
        # and the folder the clips are in.
        self.clips: set[int] = set()
        self.clip_folder: str | None = None
        # The motions that were people, by the time of the event, and up to which
        # one the cloud was asked.
        self.people: set[int] = set()
        self.people_asked = 0
        # The recordings on the SD card there is or was a clip of, those among them
        # that came from the card, and from when on it is looked through.
        self.card_done: set[int] = set()
        self.card_filled: set[int] = set()
        self.card_from = 0
        # Whether each camera answered the last time.
        self.answers: dict[str, bool] = {}
        # Since when a camera, by its slug, or the gateway is known to be offline.
        self.offline: dict[str, datetime] = {}
        # What is left to look at when a camera has gone silent: for each one its
        # battery level, battery_status and Wi-Fi level with the time, and whether
        # the camera said so itself at that moment ("camera") or the gateway showed
        # what it had been told before ("gateway"). What the camera said itself
        # has two more: how many seconds it took to answer, and at which attempt.
        # A question it left unanswered is kept as well ("no answer").
        self.readings: dict[str, deque[list[Any]]] = {}
        # The Wi-Fi level each camera last reported while it was awake, and when.
        self.signals: dict[str, tuple[int, datetime]] = {}

    async def async_load(self) -> None:
        data = await self._store.async_load() if self._store else None
        if not isinstance(data, dict):
            return
        self.lines.extend(data.get("lines", []))
        for slug, moment in data.get("heard", {}).items():
            if (parsed := dt_util.parse_datetime(moment)) is not None:
                self.heard[slug] = parsed
        if boot := data.get("gateway_boot"):
            self.gateway_boot = dt_util.parse_datetime(boot)
        for slug, record in data.get("batteries", {}).items():
            self.batteries[slug] = BatteryRecord.load(record)
        if seen := data.get("low_seen"):
            self.low_seen = dt_util.parse_datetime(seen)
        self.clips = set(data.get("clips", []))
        self.clip_folder = data.get("clip_folder")
        self.people = set(data.get("people", []))
        self.people_asked = data.get("people_asked", 0)
        self.card_done = set(data.get("card_done", []))
        self.card_filled = set(data.get("card_filled", []))
        self.card_from = data.get("card_from", 0)
        self.answers = dict(data.get("answers", {}))
        for name, moment in data.get("offline", {}).items():
            if (parsed := dt_util.parse_datetime(moment)) is not None:
                self.offline[name] = parsed
        for slug, items in data.get("readings", {}).items():
            self.readings[slug] = deque(items, maxlen=READINGS)
        for slug, (level, moment) in data.get("signals", {}).items():
            if (parsed := dt_util.parse_datetime(moment)) is not None:
                self.signals[slug] = (level, parsed)
        if "signals" not in data:
            # From before that was kept: the readings tell which answers came
            # from a camera that was awake.
            for slug, items in self.readings.items():
                for item in reversed(items):
                    awake = (
                        len(item) > 5 and item[4] == CAMERA and item[5] < AWAKE_ANSWER
                    )
                    parsed = dt_util.parse_datetime(item[0]) if awake else None
                    if parsed is not None and item[3] is not None:
                        self.signals[slug] = (item[3], parsed)
                        break

    def note_reading(
        self,
        slug: str,
        level: int | None,
        status: int | None,
        wifi: int | None,
        moment: datetime,
        *,
        asked: bool,
        took: tuple[float, int] | None = None,
    ) -> None:
        """Keep a reading: every one of the camera's own, others when they differ.

        `took` is how long the camera needed to answer, and at which attempt.
        """
        items = self.readings.setdefault(slug, deque(maxlen=READINGS))
        values = [level, status, wifi]
        if not asked:
            # A question in between that went unanswered is not a reading.
            last = next((item for item in reversed(items) if item[4] != NO_ANSWER), [])
            if last[1:4] == values:
                return
        item = [
            moment.isoformat(timespec="seconds"),
            *values,
            CAMERA if asked else LISTED,
        ]
        if asked and took is not None:
            item += took
        items.append(item)
        self.save()

    def note_no_answer(self, slug: str, moment: datetime) -> None:
        """Keep that the camera was asked and stayed silent."""
        items = self.readings.setdefault(slug, deque(maxlen=READINGS))
        items.append(
            [moment.isoformat(timespec="seconds"), None, None, None, NO_ANSWER]
        )
        self.save()

    def last_asked(self, slug: str) -> list[Any] | None:
        """The last time the camera itself was asked, answered or not."""
        for item in reversed(self.readings.get(slug, ())):
            if item[4] != LISTED:
                return item
        return None

    def note_offline(self, name: str, offline: bool) -> None:
        """Remember when something went offline, until it is back."""
        if offline and name not in self.offline:
            self.offline[name] = dt_util.utcnow()
        elif not offline and self.offline.pop(name, None) is None:
            return
        self.save()

    def add(self, text: str) -> None:
        self.lines.append(f"{dt_util.now():%Y-%m-%d %H:%M:%S} {text}")
        self.save()

    def save(self) -> None:
        if self._store is not None:
            self._store.async_delay_save(self._data, SAVE_DELAY)

    def _data(self) -> dict[str, Any]:
        return {
            "lines": list(self.lines),
            "heard": {slug: moment.isoformat() for slug, moment in self.heard.items()},
            "gateway_boot": self.gateway_boot.isoformat()
            if self.gateway_boot
            else None,
            "batteries": {slug: item.dump() for slug, item in self.batteries.items()},
            "low_seen": self.low_seen.isoformat() if self.low_seen else None,
            "clips": sorted(self.clips),
            "clip_folder": self.clip_folder,
            "people": sorted(self.people),
            "people_asked": self.people_asked,
            "card_done": sorted(self.card_done),
            "card_filled": sorted(self.card_filled),
            "card_from": self.card_from,
            "answers": dict(self.answers),
            "offline": {name: at.isoformat() for name, at in self.offline.items()},
            "readings": {slug: list(items) for slug, items in self.readings.items()},
            "signals": {
                slug: [level, moment.isoformat()]
                for slug, (level, moment) in self.signals.items()
            },
        }
