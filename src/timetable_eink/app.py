"""Scheduler and main loop.

One process, one thread, a one-second tick. Three cadences run independently off that
tick — fetching, station cycling, and clock updates — which avoids threads entirely
while still letting the clock advance every minute regardless of network state.

Fetches are staggered round-robin: one station every `FETCH_INTERVAL / n` seconds
rather than all `n` at once. At the defaults that is one request every 20s, a smooth
3 req/min that never bursts.
"""

from __future__ import annotations

import logging
import os
import signal
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from .bvg import BvgClient, BvgError, RateLimitedError, RateLimiter
from .config import Config
from .display import create_display
from .models import StationData
from .render import Fonts, render_frame

log = logging.getLogger(__name__)

TICK_SECONDS = 1.0
BACKOFF_BASE = 2.0
BACKOFF_CAP = 60.0


def _in_quiet_hours(config: Config, now: datetime) -> bool:
    if config.quiet_hours is None:
        return False
    start, end = config.quiet_hours
    minutes = now.hour * 60 + now.minute
    if start <= end:
        return start <= minutes < end
    return minutes >= start or minutes < end  # window wraps past midnight


class Application:
    def __init__(self, config: Config):
        self.config = config
        self.tz = ZoneInfo(os.environ.get("TZ", "Europe/Berlin"))

        self.client = BvgClient(
            config.api_base,
            user_agent=config.user_agent,
            products=config.products,
            duration=config.departure_duration,
            results=config.departure_results,
            timeout=config.request_timeout,
            rate_limiter=RateLimiter(config.max_req_per_min),
        )
        self.fonts = Fonts()
        self.display = create_display(
            config.driver,
            png_out=config.png_out,
            full_refresh_every=config.full_refresh_every,
        )

        self.stations: list[StationData] = []
        self.active_index = 0
        self._fetch_cursor = 0
        self._retry_at: dict[str, float] = {}
        self._last_frame_key: tuple | None = None
        self._sleeping = False
        self._stopping = False

    # -- lifecycle ---------------------------------------------------------

    def resolve_stations(self) -> None:
        """Turn configured entries into stop IDs, once, at startup.

        Logs the resolved mapping so a typo shows up plainly in journalctl rather
        than as a silently empty board.
        """
        labels = self.config.station_labels
        for i, entry in enumerate(self.config.stations):
            try:
                stop_id, api_name = self.client.resolve_stop(entry)
            except BvgError as exc:
                if entry.isdigit():
                    raise
                raise SystemExit(
                    f"Could not resolve station {entry!r}: {exc}\n"
                    "Use a numeric BVG stop ID, or check the spelling."
                ) from exc

            label = labels[i] if i < len(labels) else _shorten_stop_name(api_name)
            self.stations.append(StationData(stop_id=stop_id, label=label))
            log.info("station %d: %s -> %s (%s)", i + 1, entry, stop_id, label)

    def install_signal_handlers(self) -> None:
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, self._handle_signal)

    def _handle_signal(self, signum, _frame) -> None:
        log.info("received %s, shutting down", signal.Signals(signum).name)
        self._stopping = True

    # -- fetching ----------------------------------------------------------

    def _fetch_station(self, station: StationData) -> None:
        try:
            departures = self.client.fetch_departures(station.stop_id)
        except RateLimitedError as exc:
            # Not the station's fault; back off without escalating its failure count.
            self._retry_at[station.stop_id] = time.monotonic() + exc.retry_after
            log.warning("rate limited for %s: %s", station.label, exc)
            return
        except BvgError as exc:
            station.consecutive_failures += 1
            station.last_error = str(exc)
            delay = min(
                BACKOFF_CAP, BACKOFF_BASE ** min(station.consecutive_failures, 6)
            )
            self._retry_at[station.stop_id] = time.monotonic() + delay
            log.warning(
                "fetch failed for %s (attempt %d, retrying in %.0fs): %s",
                station.label,
                station.consecutive_failures,
                delay,
                exc,
            )
            return

        station.departures = departures
        station.fetched_at = datetime.now(self.tz)
        station.version += 1
        station.consecutive_failures = 0
        station.last_error = None
        self._retry_at.pop(station.stop_id, None)
        log.debug("fetched %d departures for %s", len(departures), station.label)

    def _prime(self) -> None:
        """One-time fetch of every station so the first cycle is fully populated."""
        for station in self.stations:
            if self._stopping:
                return
            self._fetch_station(station)

    # -- rendering ---------------------------------------------------------

    def _render(self, now: datetime, *, force_full: bool = False) -> None:
        station = self.stations[self.active_index]
        image = render_frame(
            station,
            now,
            index=self.active_index,
            total=len(self.stations),
            fonts=self.fonts,
            rows=self.config.departure_rows,
            min_departure_min=self.config.min_departure_min,
            delay_marker_min=self.config.delay_marker_min,
            stale_after=self.config.fetch_interval * 2,
        )
        self.display.show(image, full=force_full)
        self._write_heartbeat()

    def _write_heartbeat(self) -> None:
        path = self.config.heartbeat_file
        if not path:
            return
        try:
            with open(path, "w") as handle:
                handle.write(str(int(time.time())))
        except OSError as exc:
            log.warning("could not write heartbeat to %s: %s", path, exc)

    # -- main loop ---------------------------------------------------------

    def run(self) -> None:
        self.resolve_stations()
        self.install_signal_handlers()

        log.info(
            "starting: %d stations, fetch every %ds (one every %.1fs), "
            "cycle every %ds, ceiling %d req/min",
            len(self.stations),
            self.config.fetch_interval,
            self.config.fetch_stagger,
            self.config.cycle_interval,
            self.config.max_req_per_min,
        )

        self._prime()

        now = datetime.now(self.tz)
        if not self._stopping:
            self._render(now, force_full=True)
            self._last_frame_key = self._frame_key(now, quiet=False)

        stagger = self.config.fetch_stagger
        mono = time.monotonic()
        next_fetch_at = mono + stagger
        next_cycle_at = mono + self.config.cycle_interval

        try:
            while not self._stopping:
                time.sleep(TICK_SECONDS)
                if self._stopping:
                    break

                mono = time.monotonic()
                now = datetime.now(self.tz)
                quiet = _in_quiet_hours(self.config, now)

                if quiet:
                    if not self._sleeping:
                        log.info("entering quiet hours, sleeping panel")
                        self.display.sleep()
                        self._sleeping = True
                        self._last_frame_key = None
                    continue

                if mono >= next_fetch_at:
                    next_fetch_at = mono + stagger
                    self._fetch_due(mono)

                if mono >= next_cycle_at:
                    next_cycle_at = mono + self.config.cycle_interval
                    self.active_index = (self.active_index + 1) % len(self.stations)

                key = self._frame_key(now, quiet=quiet)
                if key != self._last_frame_key:
                    # Leaving quiet hours needs a full refresh to re-establish the
                    # partial-refresh baseline the panel lost when it slept.
                    force_full = self._sleeping
                    self._sleeping = False
                    self._render(now, force_full=force_full)
                    self._last_frame_key = key
        finally:
            self.shutdown()

    def _fetch_due(self, mono: float) -> None:
        """Fetch the next station in the rotation, honouring its backoff."""
        for _ in range(len(self.stations)):
            station = self.stations[self._fetch_cursor]
            self._fetch_cursor = (self._fetch_cursor + 1) % len(self.stations)

            retry_at = self._retry_at.get(station.stop_id)
            if retry_at is not None and mono < retry_at:
                continue  # still backing off; try the next station instead
            self._fetch_station(station)
            return

    def _frame_key(self, now: datetime, *, quiet: bool) -> tuple:
        """Identity of the frame currently on screen.

        Re-rendering only when this changes is what keeps panel wear proportional to
        actual information change: the clock rolls the minute over, the station
        cycles, or fresh data arrives for the station being shown.
        """
        station = self.stations[self.active_index]
        return (
            quiet,
            self.active_index,
            now.strftime("%H:%M"),
            station.version,
            station.has_data,
        )

    def shutdown(self) -> None:
        log.info("shutting down")
        try:
            self.display.close()
        finally:
            self.client.close()


def _shorten_stop_name(name: str) -> str:
    """Trim the API's long stop names down to something that fits the header.

    "U Hermannplatz/Sonnenallee (Berlin)" is 35 characters; the header has room for
    roughly half that.
    """
    trimmed = name.replace(" (Berlin)", "").strip()
    return trimmed or name
