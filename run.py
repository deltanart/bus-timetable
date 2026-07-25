#!/usr/bin/env python3
"""Entrypoint. Reads configuration from the environment and runs the display loop."""

from __future__ import annotations

import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from timetable_eink.app import Application  # noqa: E402
from timetable_eink.config import ConfigError, load_config  # noqa: E402
from timetable_eink.display import DisplayUnavailableError  # noqa: E402


def main() -> int:
    try:
        config = load_config()
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    logging.basicConfig(
        level=getattr(logging, config.log_level, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    try:
        app = Application(config)
    except DisplayUnavailableError as exc:
        print(f"Display error: {exc}", file=sys.stderr)
        return 3

    try:
        app.run()
    except KeyboardInterrupt:
        return 0
    except SystemExit as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
