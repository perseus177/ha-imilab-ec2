"""What is known about a camera's battery beyond the level the gateway shows.

The camera reports its level roughly every four hours, and the gateway goes on
showing the last one without saying how old it is. One camera was at 100 % in Home
Assistant when it reported a low battery. So this keeps what tells a fresh level
from an old one: when it last changed, how long the camera has been on its
charger, and the low battery reports, which reach the cloud at once and with a
time.

Nothing here imports Home Assistant, so it can be tested on its own.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Any

# A battery at or below this many percent is low.
LOW = 15
# On the charger the level goes up by about 10 % an hour. One that has not moved
# for this long is not a reading, it is a leftover.
STUCK = timedelta(hours=6)


@dataclass
class BatteryRecord:
    """The battery of one camera, kept across restarts."""

    level: int | None = None
    # When the level last changed; None while it is the same as at the first look.
    level_since: datetime | None = None
    # Since when the camera has been on its charger, as far as it was seen.
    charging_since: datetime | None = None
    # When the camera reported a low battery, unless it was charged after that.
    low_since: datetime | None = None
    # When the camera itself last said its level, in answer to a question. What
    # the gateway shows in between is what it was told at some earlier time.
    asked_at: datetime | None = None
    # The level it said then.
    own: int | None = None

    def read(
        self,
        level: int | None,
        charging: bool | None,
        now: datetime,
        asked: bool = False,
    ) -> bool:
        """Take in a level; returns whether anything changed.

        `asked` says that the camera has just told it, not the gateway.
        """
        before = asdict(self)
        if level is not None:
            if asked:
                self.asked_at = now
                self.own = level
            if self.level is not None and level != self.level:
                self.level_since = now
                if level > self.level:
                    self.low_since = None
            self.level = level
        if charging:
            self.charging_since = self.charging_since or now
            self.low_since = None
        elif charging is False:
            self.charging_since = None
        return asdict(self) != before

    def reported_low(self, moment: datetime) -> bool:
        """Note a low battery report; returns whether it is news."""
        if self.charging_since is not None or self.low_since is not None:
            return False
        self.low_since = moment
        return True

    @property
    def low(self) -> bool | None:
        """Whether the camera needs charging; None when nothing is known."""
        if self.low_since is not None:
            return True
        if self.level is None:
            return None
        return self.level <= LOW and self.charging_since is None

    def outdated(self, now: datetime) -> bool:
        """Whether the level can't be right any more."""
        if self.level is None:
            return False
        if self.low_since is not None and self.level > LOW:
            return True
        if self.charging_since is None or self.level >= 100:
            return False
        since = max(self.charging_since, self.level_since or self.charging_since)
        return now - since > STUCK

    def dump(self) -> dict[str, Any]:
        """For the store and the diagnostics."""
        return {
            key: value.isoformat() if isinstance(value, datetime) else value
            for key, value in asdict(self).items()
        }

    @classmethod
    def load(cls, data: dict[str, Any]) -> BatteryRecord:
        """Undo dump."""
        record = cls(level=data.get("level"), own=data.get("own"))
        for key in ("level_since", "charging_since", "low_since", "asked_at"):
            if moment := data.get(key):
                setattr(record, key, datetime.fromisoformat(moment))
        return record
