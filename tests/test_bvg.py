"""Parsing and rate-limiting tests.

The fixture is a real recorded response from stop 900078101 (U Hermannplatz), so the
parser is exercised against the API's actual shape rather than an idealised one.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from timetable_eink.bvg import RateLimiter, parse_departures
from timetable_eink.models import Departure, StationData

FIXTURE = Path(__file__).parent / "fixtures" / "departures_sample.json"


@pytest.fixture
def payload():
    return json.loads(FIXTURE.read_text())


def test_parses_recorded_response(payload):
    departures = parse_departures(payload)

    assert departures, "fixture should contain departures"
    assert len(departures) == len(payload["departures"])

    for dep in departures:
        assert dep.line
        assert dep.direction
        assert dep.when.tzinfo is not None, "timestamps must stay timezone-aware"
        assert dep.product == "bus"


def test_results_are_sorted_by_departure_time(payload):
    departures = parse_departures(payload)
    assert departures == sorted(departures, key=lambda d: d.when)


def test_cancelled_departure_falls_back_to_planned_time():
    payload = {
        "departures": [
            {
                "when": None,
                "plannedWhen": "2026-07-25T11:38:00+02:00",
                "delay": None,
                "cancelled": True,
                "direction": "S+U Hauptbahnhof",
                "line": {"name": "M41", "product": "bus"},
            }
        ]
    }
    (dep,) = parse_departures(payload)

    assert dep.cancelled is True
    assert dep.when == datetime(
        2026, 7, 25, 11, 38, tzinfo=timezone(timedelta(hours=2))
    )
    assert dep.delay_seconds == 0, "null delay should normalise to 0, not crash"


def test_departure_without_any_timestamp_is_dropped():
    payload = {
        "departures": [
            {"when": None, "plannedWhen": None, "line": {"name": "M41"}},
            {
                "when": "2026-07-25T11:38:00+02:00",
                "line": {"name": "M29", "product": "bus"},
                "direction": "U Hermannplatz",
            },
        ]
    }
    departures = parse_departures(payload)

    assert len(departures) == 1
    assert departures[0].line == "M29"


def test_negative_delay_is_preserved():
    """Buses do run early; the countdown must reflect that rather than clamp."""
    payload = {
        "departures": [
            {
                "when": "2026-07-25T11:37:00+02:00",
                "plannedWhen": "2026-07-25T11:38:00+02:00",
                "delay": -60,
                "direction": "U Hallesches Tor",
                "line": {"name": "M41", "product": "bus"},
            }
        ]
    }
    (dep,) = parse_departures(payload)
    assert dep.delay_seconds == -60


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"departures": None},
        {"departures": []},
        [],
        None,
        "not json at all",
    ],
)
def test_malformed_payloads_degrade_to_empty(payload):
    """A bad response must blank the rows, never take the process down."""
    assert parse_departures(payload) == []


def test_malformed_entries_are_skipped_individually():
    payload = {
        "departures": [
            "not a dict",
            {
                "when": "2026-07-25T11:38:00+02:00",
                "line": {"name": "194", "product": "bus"},
                "direction": "Marzahn",
            },
        ]
    }
    departures = parse_departures(payload)
    assert len(departures) == 1


def test_unparseable_timestamp_is_skipped():
    payload = {
        "departures": [
            {"when": "yesterday-ish", "line": {"name": "M41"}, "direction": "X"}
        ]
    }
    assert parse_departures(payload) == []


# -- countdown behaviour ----------------------------------------------------


def _dep(when: datetime, **kwargs) -> Departure:
    defaults = dict(
        line="M41",
        direction="S+U Hauptbahnhof",
        when=when,
        delay_seconds=0,
        cancelled=False,
        product="bus",
    )
    defaults.update(kwargs)
    return Departure(**defaults)


def test_minutes_until_rounds_down():
    now = datetime(2026, 7, 25, 11, 40, tzinfo=timezone.utc)
    assert _dep(now + timedelta(seconds=119)).minutes_until(now) == 1
    assert _dep(now + timedelta(seconds=120)).minutes_until(now) == 2
    assert _dep(now + timedelta(seconds=30)).minutes_until(now) == 0


def test_minutes_until_goes_negative_after_departure():
    now = datetime(2026, 7, 25, 11, 40, tzinfo=timezone.utc)
    assert _dep(now - timedelta(minutes=3)).minutes_until(now) == -3


def test_upcoming_filters_and_limits():
    now = datetime(2026, 7, 25, 11, 40, tzinfo=timezone.utc)
    station = StationData(
        stop_id="1",
        label="Test",
        departures=[
            _dep(now - timedelta(minutes=5)),  # already gone
            _dep(now + timedelta(minutes=2)),
            _dep(now + timedelta(minutes=8)),
            _dep(now + timedelta(minutes=15)),
        ],
    )

    rows = station.upcoming(now, min_minutes=0, limit=5)
    assert [d.minutes_until(now) for d in rows] == [2, 8, 15]

    walkable = station.upcoming(now, min_minutes=5, limit=5)
    assert [d.minutes_until(now) for d in walkable] == [8, 15]

    assert len(station.upcoming(now, min_minutes=0, limit=2)) == 2


# -- rate limiter -----------------------------------------------------------


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_rate_limiter_allows_up_to_the_ceiling():
    clock = FakeClock()
    limiter = RateLimiter(10, clock=clock)

    assert sum(limiter.try_acquire() for _ in range(10)) == 10
    assert limiter.try_acquire() is False


def test_rate_limiter_never_exceeds_ceiling_in_any_window():
    """Hammer it and assert the invariant directly over a sliding window."""
    clock = FakeClock()
    limiter = RateLimiter(10, clock=clock)
    grants: list[float] = []

    for _ in range(1000):
        if limiter.try_acquire():
            grants.append(clock.now)
        clock.advance(0.5)  # 120 attempts/min against a ceiling of 10

    assert grants, "limiter should grant something"
    for start in grants:
        in_window = [t for t in grants if start <= t < start + 60.0]
        assert len(in_window) <= 10, f"window at t={start} had {len(in_window)} grants"


def test_rate_limiter_recovers_after_the_window_passes():
    clock = FakeClock()
    limiter = RateLimiter(2, clock=clock)

    assert limiter.try_acquire()
    assert limiter.try_acquire()
    assert not limiter.try_acquire()

    clock.advance(60.0)
    assert limiter.try_acquire(), "slots should free up once the window slides"


def test_retry_after_reports_time_until_next_slot():
    clock = FakeClock()
    limiter = RateLimiter(1, clock=clock)

    assert limiter.retry_after() == 0.0
    limiter.try_acquire()
    clock.advance(20.0)
    assert limiter.retry_after() == pytest.approx(40.0)
