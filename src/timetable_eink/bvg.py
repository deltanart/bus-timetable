"""Client for the v6.bvg.transport.rest API.

The API needs no key but is shared infrastructure, so this module is deliberately
conservative: a hard request ceiling, per-station backoff, and a descriptive
User-Agent. Parsing is a free function so it can be tested against a recorded
response without touching the network.
"""

from __future__ import annotations

import logging
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable

import requests

from .models import Departure

log = logging.getLogger(__name__)


class RateLimiter:
    """Sliding-window limiter: at most `max_per_min` acquisitions in any 60s window.

    A backstop rather than the primary mechanism — the scheduler already staggers
    fetches. This exists so that retries and backoff can never breach the ceiling.
    """

    def __init__(self, max_per_min: int, clock: Callable[[], float] | None = None):
        if max_per_min < 1:
            raise ValueError("max_per_min must be >= 1")
        self.max_per_min = max_per_min
        self._clock = clock or _monotonic
        self._hits: deque[float] = deque()

    def _evict(self, now: float) -> None:
        while self._hits and now - self._hits[0] >= 60.0:
            self._hits.popleft()

    def try_acquire(self) -> bool:
        """Consume a slot if one is free. Never blocks."""
        now = self._clock()
        self._evict(now)
        if len(self._hits) >= self.max_per_min:
            return False
        self._hits.append(now)
        return True

    def retry_after(self) -> float:
        """Seconds until a slot frees up, or 0 if one is available now."""
        now = self._clock()
        self._evict(now)
        if len(self._hits) < self.max_per_min:
            return 0.0
        return max(0.0, 60.0 - (now - self._hits[0]))


def _monotonic() -> float:
    import time

    return time.monotonic()


def _brief_error(exc: Exception, limit: int = 90) -> str:
    """Condense a requests exception to one readable line.

    requests wraps urllib3 errors in a repr that includes the full query string and
    buries the actual reason at the end, which floods journalctl on a headless Pi
    once a flaky network starts retrying. The full traceback still goes to DEBUG.
    """
    text = str(exc).replace("\n", " ").strip()
    if "Caused by" in text:
        text = text.split("Caused by", 1)[1].strip(" ()")
    if len(text) > limit:
        # Truncate from the front: the actual reason ("Connection refused",
        # "[Errno 111]") is at the end, and the class name is already prefixed.
        text = "…" + text[-limit:].lstrip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


class BvgError(Exception):
    """Any failure to obtain usable data for a stop."""


class RateLimitedError(BvgError):
    """The upstream returned 429; `retry_after` carries the server's hint."""

    def __init__(self, message: str, retry_after: float):
        super().__init__(message)
        self.retry_after = retry_after


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        # The API emits ISO 8601 with a real offset ("+02:00"), which fromisoformat
        # handles. The Z-suffix branch is defensive against upstream changes.
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        log.warning("could not parse timestamp %r", value)
        return None


def parse_departures(payload: Any) -> list[Departure]:
    """Convert an API response body into `Departure` objects.

    Tolerant by design: a single malformed entry is dropped rather than failing the
    whole screen, and an unexpected payload shape yields an empty list.
    """
    if not isinstance(payload, dict):
        log.warning("unexpected payload type %s", type(payload).__name__)
        return []

    raw_departures = payload.get("departures")
    if not isinstance(raw_departures, list):
        log.warning("payload has no 'departures' list")
        return []

    result: list[Departure] = []
    for entry in raw_departures:
        if not isinstance(entry, dict):
            continue

        cancelled = bool(entry.get("cancelled"))
        # Cancelled trips have a null `when`; the planned time is what riders
        # recognise on the timetable, so fall back to it.
        when = _parse_time(entry.get("when")) or _parse_time(entry.get("plannedWhen"))
        if when is None:
            continue

        line_obj = entry.get("line") or {}
        line_name = str(line_obj.get("name") or "?").strip()
        product = str(line_obj.get("product") or "").strip()

        direction = entry.get("direction") or entry.get("destination", {}).get("name")
        delay = entry.get("delay")

        result.append(
            Departure(
                line=line_name,
                direction=str(direction or "").strip() or "—",
                when=when,
                delay_seconds=int(delay) if isinstance(delay, (int, float)) else 0,
                cancelled=cancelled,
                product=product,
            )
        )

    result.sort(key=lambda d: d.when)
    return result


class BvgClient:
    def __init__(
        self,
        base_url: str,
        *,
        user_agent: str,
        products: list[str],
        duration: int,
        results: int,
        timeout: tuple[int, int],
        rate_limiter: RateLimiter,
    ):
        self.base_url = base_url.rstrip("/")
        self.products = products
        self.duration = duration
        self.results = results
        self.timeout = timeout
        self.rate_limiter = rate_limiter
        # A single session keeps the TLS handshake warm, which is a meaningful
        # saving on a Pi Zero.
        self.session = requests.Session()
        self.session.headers.update(
            {"User-Agent": user_agent, "Accept": "application/json"}
        )

    def close(self) -> None:
        self.session.close()

    def _get(self, path: str, params: dict[str, Any]) -> Any:
        if not self.rate_limiter.try_acquire():
            wait = self.rate_limiter.retry_after()
            raise RateLimitedError(
                f"local rate limit reached, {wait:.0f}s until a slot frees", wait
            )

        url = f"{self.base_url}{path}"
        try:
            response = self.session.get(url, params=params, timeout=self.timeout)
        except requests.RequestException as exc:
            log.debug("request to %s failed", path, exc_info=True)
            raise BvgError(f"{path}: {_brief_error(exc)}") from exc

        if response.status_code == 429:
            hint = response.headers.get("Retry-After")
            try:
                wait = float(hint) if hint else 60.0
            except ValueError:
                wait = 60.0
            raise RateLimitedError(f"upstream returned 429 for {path}", wait)

        if response.status_code >= 400:
            raise BvgError(f"{path} returned HTTP {response.status_code}")

        try:
            return response.json()
        except ValueError as exc:
            raise BvgError(f"{path} returned invalid JSON") from exc

    def resolve_stop(self, query: str) -> tuple[str, str]:
        """Map a free-text stop name to (id, name). Numeric input passes through."""
        if query.isdigit():
            return query, query

        payload = self._get(
            "/locations",
            {"query": query, "results": 5, "addresses": "false", "poi": "false"},
        )
        if not isinstance(payload, list):
            raise BvgError(f"unexpected /locations response for {query!r}")

        for item in payload:
            if isinstance(item, dict) and item.get("type") == "stop" and item.get("id"):
                return str(item["id"]), str(item.get("name") or query)

        raise BvgError(f"no stop found matching {query!r}")

    def fetch_departures(self, stop_id: str) -> list[Departure]:
        params: dict[str, Any] = {
            "duration": self.duration,
            "results": self.results,
            "remarks": "false",
            "linesOfStops": "false",
            "pretty": "false",
            "language": "de",
        }
        # Explicitly enable only the requested products; everything else off keeps
        # the payload small and the screen relevant.
        for product in (
            "bus",
            "tram",
            "subway",
            "suburban",
            "regional",
            "express",
            "ferry",
        ):
            params[product] = "true" if product in self.products else "false"

        payload = self._get(f"/stops/{stop_id}/departures", params)
        return parse_departures(payload)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
