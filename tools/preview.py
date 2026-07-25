#!/usr/bin/env python3
"""Render a frame to PNG without hardware or network, for layout calibration.

    python tools/preview.py                      # recorded fixture, frozen clock
    python tools/preview.py --live 900078101     # one live API call
    python tools/preview.py --scale 3 -o big.png

The pixel budget for the destination column is the number most likely to need
adjusting for a different font or language; this is how you check it.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from PIL import Image  # noqa: E402

from timetable_eink.bvg import parse_departures  # noqa: E402
from timetable_eink.models import StationData  # noqa: E402
from timetable_eink.render import Fonts, render_frame  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "departures_sample.json"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", metavar="STOP_ID", help="fetch one live response")
    parser.add_argument("-o", "--out", default="preview.png")
    parser.add_argument("--scale", type=int, default=3)
    parser.add_argument("--label", default="Hermannplatz")
    parser.add_argument("--rows", type=int, default=5)
    parser.add_argument("--index", type=int, default=0)
    parser.add_argument("--total", type=int, default=3)
    parser.add_argument(
        "--min-departure", type=int, default=0, help="hide departures under N minutes"
    )
    args = parser.parse_args()

    if args.live:
        import requests

        response = requests.get(
            f"https://v6.bvg.transport.rest/stops/{args.live}/departures",
            params={
                "duration": 60,
                "results": 10,
                "bus": "true",
                "subway": "false",
                "tram": "false",
                "suburban": "false",
                "remarks": "false",
                "pretty": "false",
            },
            headers={"User-Agent": "timetable-eink preview"},
            timeout=15,
        )
        response.raise_for_status()
        payload = response.json()
        now = datetime.now().astimezone()
    else:
        payload = json.loads(FIXTURE.read_text())
        recorded = parse_departures(payload)
        # Freeze the clock two minutes before the first departure, so the countdowns
        # stay meaningful however old the recording has become.
        now = (
            recorded[0].when - timedelta(minutes=2)
            if recorded
            else datetime.now().astimezone()
        )

    departures = parse_departures(payload)
    station = StationData(
        stop_id=args.live or "fixture",
        label=args.label,
        departures=departures,
        fetched_at=now,
        version=1,
    )

    image = render_frame(
        station,
        now,
        index=args.index,
        total=args.total,
        fonts=Fonts(),
        rows=args.rows,
        min_departure_min=args.min_departure,
    )

    out = image
    if args.scale > 1:
        out = image.resize(
            (image.width * args.scale, image.height * args.scale), Image.NEAREST
        )
    out.save(args.out)

    print(f"clock       : {now:%H:%M}")
    print(f"departures  : {len(departures)} parsed, {args.rows} shown")
    for dep in station.upcoming(now, args.min_departure, args.rows):
        flag = "CANCELLED" if dep.cancelled else f"+{dep.delay_seconds // 60}m"
        print(
            f"  {dep.line:<4} {dep.direction[:32]:<34} "
            f"{dep.when:%H:%M}  {dep.minutes_until(now):>3}min  {flag}"
        )
    print(f"wrote {args.out} ({out.width}x{out.height}, source {image.width}x{image.height})")
    return 0


def _minutes(n: int):
    from datetime import timedelta

    return timedelta(minutes=n)


if __name__ == "__main__":
    sys.exit(main())
