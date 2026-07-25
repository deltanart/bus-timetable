#!/usr/bin/env python3
"""Entrypoint. Reads configuration from the environment and runs the display loop."""

from __future__ import annotations

import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

try:
    from timetable_eink.app import Application  # noqa: E402
    from timetable_eink.config import ConfigError, load_config  # noqa: E402
    from timetable_eink.display import DisplayUnavailableError  # noqa: E402
    from timetable_eink.render import FontUnavailableError  # noqa: E402
except ImportError as exc:
    # A missing dependency here means a bare traceback in journalctl on a headless
    # device. The common cause on a Pi is a shared library rather than a Python
    # package: piwheels' Pillow links against the system image codecs instead of
    # bundling them, so pip reports success and the import fails at runtime.
    message = str(exc)
    print(f"Startup error: {message}", file=sys.stderr)
    if ".so" in message:
        print(
            "\nThis is a missing system library, not a missing Python package.\n"
            "On Raspberry Pi OS:\n"
            "    sudo apt install -y libopenjp2-7 libtiff6\n"
            "(libtiff5 on Bullseye and older.)",
            file=sys.stderr,
        )
    else:
        print(
            "\nInstall the dependencies:\n"
            "    .venv/bin/pip install -r requirements-pi.txt   # on the Pi\n"
            "    .venv/bin/pip install -r requirements.txt      # elsewhere\n"
            "See requirements-pi.txt for the apt packages that must be present too.",
            file=sys.stderr,
        )
    sys.exit(4)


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
    except FontUnavailableError as exc:
        print(f"Font error: {exc}", file=sys.stderr)
        return 5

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
