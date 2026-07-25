"""Display backends.

Two implementations behind one interface: the real panel, and a PNG writer that lets
the whole application run on a laptop with no hardware attached.

The refresh strategy is the reason the always-on clock is viable. A full refresh
flashes the panel black/white and takes ~2s; doing that every minute would be both
ugly and hard on the hardware. Instead we establish a baseline with `display_Base`
once, then push subsequent frames through `display_Partial`, which uses the partial
waveform LUT and does not flash. Partial refreshes accumulate ghosting, so a full
refresh is forced periodically.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

from PIL import Image

log = logging.getLogger(__name__)


class DisplayUnavailableError(RuntimeError):
    """The panel could not be brought up; the message explains how to fix it."""


class DisplayBackend:
    """Interface implemented by both backends."""

    def show(self, image: Image.Image, *, full: bool = False) -> None:
        raise NotImplementedError

    def sleep(self) -> None:
        """Put the panel into deep sleep. Safe to call repeatedly."""

    def close(self) -> None:
        """Clear and power down. Must be safe to call from a signal handler."""


class PngDisplay(DisplayBackend):
    """Writes each frame to disk. Used for development and layout verification."""

    def __init__(self, path: str = "./out.png", scale: int = 1):
        self.path = Path(path)
        self.scale = max(1, scale)
        self.frames = 0

    def show(self, image: Image.Image, *, full: bool = False) -> None:
        self.frames += 1
        out = image
        if self.scale > 1:
            out = image.resize(
                (image.width * self.scale, image.height * self.scale), Image.NEAREST
            )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        out.save(self.path)
        log.debug(
            "wrote frame %d to %s (%s refresh)",
            self.frames,
            self.path,
            "full" if full else "partial",
        )

    def close(self) -> None:
        log.info("png backend wrote %d frame(s) to %s", self.frames, self.path)


class WaveshareDisplay(DisplayBackend):
    """Waveshare 2.9" e-Paper Module V2 / Rev2.1, 296x128, black/white.

    Note the method names: this model uses `display_Base` / `display_Partial` /
    `init_Fast`. The `displayPartBaseImage` / `displayPartial` spelling found in many
    tutorials belongs to other models and will raise AttributeError here. The driver
    is vendored under `vendor/waveshare_epd` so an upstream rename cannot break a
    device that is already deployed.
    """

    def __init__(self, full_refresh_every: int = 20):
        self.full_refresh_every = max(1, full_refresh_every)
        self._partials_since_full = 0
        self._initialised = False
        self._asleep = False

        epd_module = _import_driver()
        self._epd = epd_module.EPD()
        log.info(
            "waveshare epd2in9_V2 driver loaded (panel %dx%d)",
            self._epd.height,
            self._epd.width,
        )

    def _wake(self) -> None:
        if self._initialised and not self._asleep:
            return
        self._epd.init()
        self._initialised = True
        self._asleep = False
        # Waking always invalidates the partial-refresh baseline.
        self._partials_since_full = self.full_refresh_every

    def show(self, image: Image.Image, *, full: bool = False) -> None:
        self._wake()
        buffer = self._epd.getbuffer(image)

        needs_full = full or self._partials_since_full >= self.full_refresh_every
        if needs_full:
            # display_Base writes both RAM banks and does a full refresh, which both
            # clears accumulated ghosting and re-establishes the partial baseline.
            self._epd.display_Base(buffer)
            self._partials_since_full = 0
            log.debug("full refresh")
        else:
            self._epd.display_Partial(buffer)
            self._partials_since_full += 1
            log.debug(
                "partial refresh (%d/%d until full)",
                self._partials_since_full,
                self.full_refresh_every,
            )

    def sleep(self) -> None:
        if not self._initialised or self._asleep:
            return
        self._epd.sleep()  # also calls epdconfig.module_exit()
        self._asleep = True
        log.info("panel asleep")

    def close(self) -> None:
        """Clear to white, then sleep.

        Leaving an e-paper panel holding charge without entering deep sleep can
        damage it, so this must run on every exit path.
        """
        try:
            self._wake()
            self._epd.Clear(0xFF)
            self._epd.sleep()
            self._asleep = True
            log.info("panel cleared and asleep")
        except Exception:  # noqa: BLE001 - shutdown must not raise
            log.exception("failed to cleanly shut down the panel")


def _import_driver():
    """Import the vendored driver, adding `vendor/` to the path if needed."""
    vendor_dir = Path(__file__).resolve().parents[2] / "vendor"
    if vendor_dir.is_dir() and str(vendor_dir) not in sys.path:
        sys.path.insert(0, str(vendor_dir))

    try:
        from waveshare_epd import epd2in9_V2  # type: ignore[import-not-found]
    except Exception as exc:
        # Not just ImportError: epdconfig picks a platform implementation at import
        # time from /proc/cpuinfo and raises RuntimeError when it guesses wrong,
        # which is exactly what happens on a development machine.
        raise DisplayUnavailableError(
            f"Could not initialise the waveshare_epd driver ({type(exc).__name__}: {exc}).\n"
            f"  Driver location : {vendor_dir / 'waveshare_epd'}\n"
            "  On the Pi       : enable SPI (dtparam=spi=on in /boot/firmware/config.txt,\n"
            "                    then reboot) and install python3-lgpio, spidev, gpiozero.\n"
            "  Off the Pi      : set EPD_DRIVER=png to render to a file instead."
        ) from exc

    return epd2in9_V2


def create_display(driver: str, *, png_out: str, full_refresh_every: int) -> DisplayBackend:
    if driver == "png":
        scale = int(os.environ.get("PNG_SCALE", "1"))
        return PngDisplay(png_out, scale=scale)
    if driver == "waveshare":
        return WaveshareDisplay(full_refresh_every=full_refresh_every)
    raise ValueError(f"unknown display driver {driver!r}")
