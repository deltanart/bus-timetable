"""Domain types shared across the fetch, render and scheduling layers."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True)
class Departure:
    """A single upcoming departure, already normalised away from the API's shape."""

    line: str
    direction: str
    when: datetime
    """Realtime departure time, or the planned one if the trip is cancelled."""
    delay_seconds: int
    cancelled: bool
    product: str

    def minutes_until(self, now: datetime) -> int:
        """Whole minutes until departure, rounded down, negative once it has left.

        Recomputed on every render so the countdown stays truthful between fetches.
        """
        return math.floor((self.when - now).total_seconds() / 60)


@dataclass
class StationData:
    """Everything known about one stop, including how stale it is."""

    stop_id: str
    label: str
    departures: list[Departure] = field(default_factory=list)
    fetched_at: datetime | None = None
    version: int = 0
    """Bumped on every successful fetch; used to decide whether a re-render is needed."""
    consecutive_failures: int = 0
    last_error: str | None = None

    @property
    def has_data(self) -> bool:
        return self.fetched_at is not None

    def age_seconds(self, now: datetime) -> float | None:
        if self.fetched_at is None:
            return None
        return (now - self.fetched_at).total_seconds()

    def upcoming(self, now: datetime, min_minutes: int, limit: int) -> list[Departure]:
        """Departures still worth walking to, soonest first."""
        rows = [d for d in self.departures if d.minutes_until(now) >= min_minutes]
        rows.sort(key=lambda d: d.when)
        return rows[:limit]
