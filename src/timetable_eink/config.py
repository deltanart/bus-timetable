"""Environment-driven configuration.

Everything is read once at startup and validated eagerly: a misconfigured Pi should
fail loudly in `journalctl` rather than quietly render an empty screen.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

VALID_PRODUCTS = (
    "bus",
    "tram",
    "subway",
    "suburban",
    "regional",
    "express",
    "ferry",
)


KNOWN_VARS = (
    "BVG_STATIONS",
    "BVG_STATION_LABELS",
    "BVG_PRODUCTS",
    "BVG_API_BASE",
    "BVG_USER_AGENT",
    "FETCH_INTERVAL",
    "CYCLE_INTERVAL",
    "MAX_REQ_PER_MIN",
    "DEPARTURE_ROWS",
    "DEPARTURE_DURATION",
    "DEPARTURE_RESULTS",
    "MIN_DEPARTURE_MIN",
    "DELAY_MARKER_MIN",
    "FULL_REFRESH_EVERY",
    "QUIET_HOURS",
    "EPD_DRIVER",
    "PNG_OUT",
    "HEARTBEAT_FILE",
    "LOG_LEVEL",
)


class ConfigError(Exception):
    """Raised for any unusable configuration; the message is shown to the operator."""


def _reject_inline_comments() -> None:
    """Catch the systemd EnvironmentFile trailing-comment trap.

    systemd only strips whole-line comments, so `FETCH_INTERVAL=60  # seconds` yields
    the literal string "60  # seconds". Diagnosed up front and all at once, because
    otherwise each bad line surfaces as a separate confusing error one restart apart.
    """
    offenders = [
        name
        for name in KNOWN_VARS
        if "#" in os.environ.get(name, "") and not name.endswith(("PNG_OUT", "FILE"))
    ]
    if not offenders:
        return
    listing = "\n".join(f"    {name}={os.environ[name]}" for name in offenders)
    raise ConfigError(
        "These settings contain a '#', which usually means a trailing comment was "
        "written on the same line as the value:\n"
        f"{listing}\n\n"
        "systemd's EnvironmentFile= only strips whole-line comments, so everything "
        "after the '=' is kept verbatim. Move each comment onto its own line, or:\n"
        "    sudo sed -i -E '/^[A-Za-z_]+=/ s/[[:space:]]+#.*$//' /etc/timetable-eink.env"
    )


def _int(name: str, default: int, *, minimum: int | None = None) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        value = default
    else:
        try:
            value = int(raw.strip())
        except ValueError as exc:
            raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc
    if minimum is not None and value < minimum:
        raise ConfigError(f"{name} must be >= {minimum}, got {value}")
    return value


def _csv(name: str) -> list[str]:
    raw = os.environ.get(name, "")
    return [part.strip() for part in raw.split(",") if part.strip()]


def _parse_quiet_hours(raw: str | None) -> tuple[int, int] | None:
    """Parse ``HH:MM-HH:MM`` into minutes-since-midnight. May wrap past midnight."""
    if not raw or not raw.strip():
        return None
    try:
        start_s, end_s = raw.strip().split("-", 1)
        start_h, start_m = (int(p) for p in start_s.strip().split(":"))
        end_h, end_m = (int(p) for p in end_s.strip().split(":"))
    except ValueError as exc:
        raise ConfigError(
            f"QUIET_HOURS must look like '01:00-05:00', got {raw!r}"
        ) from exc
    start = start_h * 60 + start_m
    end = end_h * 60 + end_m
    for label, value in (("start", start), ("end", end)):
        if not 0 <= value < 24 * 60:
            raise ConfigError(f"QUIET_HOURS {label} is not a valid time of day: {raw!r}")
    return start, end


@dataclass(frozen=True)
class Config:
    stations: list[str]
    station_labels: list[str]
    products: list[str] = field(default_factory=lambda: ["bus"])

    api_base: str = "https://v6.bvg.transport.rest"
    user_agent: str = "timetable-eink (https://github.com/; raspberry-pi departure board)"

    fetch_interval: int = 60
    cycle_interval: int = 20
    max_req_per_min: int = 10
    request_timeout: tuple[int, int] = (5, 10)

    departure_rows: int = 5
    departure_duration: int = 60
    departure_results: int = 10
    min_departure_min: int = 0
    delay_marker_min: int = 3

    full_refresh_every: int = 20
    quiet_hours: tuple[int, int] | None = None

    driver: str = "waveshare"
    png_out: str = "./out.png"
    heartbeat_file: str = "/tmp/timetable-eink.heartbeat"
    log_level: str = "INFO"

    @property
    def fetch_stagger(self) -> float:
        """Seconds between individual station fetches.

        Spreading the round out means we never emit a burst of N requests at once,
        which is what keeps us comfortably inside the rate limit.
        """
        return self.fetch_interval / max(1, len(self.stations))


def load_config(env: dict[str, str] | None = None) -> Config:
    if env is not None:
        os.environ.update(env)

    _reject_inline_comments()

    stations = _csv("BVG_STATIONS")
    if not stations:
        raise ConfigError(
            "BVG_STATIONS is required and must not be empty. "
            "Set it to a comma-separated list of BVG stop IDs or names, e.g. "
            "BVG_STATIONS=900078101,900078106,900078105"
        )

    labels = _csv("BVG_STATION_LABELS")
    if labels and len(labels) != len(stations):
        raise ConfigError(
            f"BVG_STATION_LABELS has {len(labels)} entries but BVG_STATIONS has "
            f"{len(stations)}; they must line up index-for-index (or omit labels entirely)."
        )

    products = _csv("BVG_PRODUCTS") or ["bus"]
    unknown = sorted(set(products) - set(VALID_PRODUCTS))
    if unknown:
        raise ConfigError(
            f"BVG_PRODUCTS contains unknown product(s): {', '.join(unknown)}. "
            f"Valid values: {', '.join(VALID_PRODUCTS)}"
        )

    driver = os.environ.get("EPD_DRIVER", "waveshare").strip().lower()
    if driver not in ("waveshare", "png"):
        raise ConfigError(f"EPD_DRIVER must be 'waveshare' or 'png', got {driver!r}")

    cfg = Config(
        stations=stations,
        station_labels=labels,
        products=products,
        api_base=os.environ.get("BVG_API_BASE", "https://v6.bvg.transport.rest").rstrip("/"),
        user_agent=os.environ.get(
            "BVG_USER_AGENT",
            "timetable-eink (raspberry-pi departure board)",
        ),
        fetch_interval=_int("FETCH_INTERVAL", 60, minimum=10),
        cycle_interval=_int("CYCLE_INTERVAL", 20, minimum=5),
        max_req_per_min=_int("MAX_REQ_PER_MIN", 10, minimum=1),
        departure_rows=_int("DEPARTURE_ROWS", 5, minimum=1),
        departure_duration=_int("DEPARTURE_DURATION", 60, minimum=1),
        departure_results=_int("DEPARTURE_RESULTS", 10, minimum=1),
        min_departure_min=_int("MIN_DEPARTURE_MIN", 0),
        delay_marker_min=_int("DELAY_MARKER_MIN", 3, minimum=0),
        full_refresh_every=_int("FULL_REFRESH_EVERY", 20, minimum=1),
        quiet_hours=_parse_quiet_hours(os.environ.get("QUIET_HOURS")),
        driver=driver,
        png_out=os.environ.get("PNG_OUT", "./out.png"),
        heartbeat_file=os.environ.get(
            "HEARTBEAT_FILE", "/tmp/timetable-eink.heartbeat"
        ),
        log_level=os.environ.get("LOG_LEVEL", "INFO").strip().upper(),
    )

    # A station must be fetched at least as often as it is shown, otherwise the
    # board would cycle back to visibly stale numbers.
    if cfg.fetch_interval < cfg.cycle_interval:
        raise ConfigError(
            f"FETCH_INTERVAL ({cfg.fetch_interval}s) must be >= CYCLE_INTERVAL "
            f"({cfg.cycle_interval}s)."
        )

    # Guard the rate limit at config time rather than discovering it at runtime.
    requests_per_min = 60.0 / cfg.fetch_stagger
    if requests_per_min > cfg.max_req_per_min:
        raise ConfigError(
            f"This configuration would issue {requests_per_min:.1f} requests/min "
            f"({len(stations)} stations every {cfg.fetch_interval}s) which exceeds "
            f"MAX_REQ_PER_MIN={cfg.max_req_per_min}. Raise FETCH_INTERVAL or the ceiling."
        )

    return cfg
