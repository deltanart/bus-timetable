"""Frame composition for the 296x128 black/white panel.

Pure: given a `StationData` and a timestamp it returns a PIL image. No hardware, no
clock reads, no network — which is what makes the layout testable on a laptop.

Composition happens directly in mode "1". PIL disables font antialiasing for 1-bit
images, giving crisp glyphs; rendering in "L" and thresholding afterwards produces
noticeably muddier text at these sizes.
"""

from __future__ import annotations

import glob
import logging
import math
import os
from dataclasses import dataclass
from datetime import datetime

from PIL import Image, ImageDraw, ImageFont

from .models import Departure, StationData

log = logging.getLogger(__name__)

WIDTH = 296
HEIGHT = 128

MARGIN = 3
# Exclusive right boundary: content may occupy up to RIGHT_EDGE - 1.
RIGHT_EDGE = WIDTH - MARGIN
HEADER_H = 22
RULE_Y = 23
ROW_START = 25
ROW_H = 20

BLACK = 0
WHITE = 255

# Condensed buys roughly 10% horizontally, which is worth real characters of
# destination text. It ships in fonts-dejavu-extra, so fall back gracefully.
_REGULAR_CANDIDATES = ("DejaVuSansCondensed.ttf", "DejaVuSans.ttf")
_BOLD_CANDIDATES = ("DejaVuSansCondensed-Bold.ttf", "DejaVuSans-Bold.ttf")

_FONT_SEARCH_DIRS = (
    "/usr/share/fonts",
    "/usr/local/share/fonts",
    os.path.expanduser("~/.fonts"),
    os.path.expanduser("~/.local/share/fonts"),
)


def _find_font_file(candidates: tuple[str, ...]) -> str | None:
    override = os.environ.get("FONT_DIR")
    search_dirs = (override, *_FONT_SEARCH_DIRS) if override else _FONT_SEARCH_DIRS

    for name in candidates:
        for directory in search_dirs:
            if not directory or not os.path.isdir(directory):
                continue
            hits = glob.glob(os.path.join(directory, "**", name), recursive=True)
            if hits:
                return sorted(hits)[0]
    return None


class FontUnavailableError(RuntimeError):
    """Fonts could not be loaded; the message explains how to fix it."""


def _load_font(candidates: tuple[str, ...], size: int) -> ImageFont.FreeTypeFont:
    path = _find_font_file(candidates)
    if path is None:
        log.warning(
            "none of %s found; falling back to PIL's bitmap font. Install "
            "fonts-dejavu-core and fonts-dejavu-extra for a readable display.",
            ", ".join(candidates),
        )
        return ImageFont.load_default()

    try:
        return ImageFont.truetype(path, size)
    except ImportError as exc:
        # The font file exists but Pillow cannot render it: piwheels' Pillow links
        # against system freetype rather than bundling it. Failing here is better
        # than falling back to load_default(), whose bitmap font is far too small to
        # read on this panel — a silent fallback would look like a broken display.
        raise FontUnavailableError(
            f"Found {path} but Pillow cannot render TrueType fonts ({exc}).\n"
            "  On the Pi: sudo apt install -y python3-pil\n"
            "             (installed for its dependencies — freetype, openjp2,\n"
            "              tiff, jpeg, webp, lcms2 — which piwheels' Pillow needs\n"
            "              but does not bundle)"
        ) from exc


class Fonts:
    """Font set for one display, loaded once and reused across renders."""

    def __init__(self, row_size: int = 15, clock_size: int = 17, label_size: int = 14):
        self.row = _load_font(_REGULAR_CANDIDATES, row_size)
        self.row_bold = _load_font(_BOLD_CANDIDATES, row_size)
        self.clock = _load_font(_BOLD_CANDIDATES, clock_size)
        self.label = _load_font(_BOLD_CANDIDATES, label_size)
        self.small = _load_font(_REGULAR_CANDIDATES, 11)


def _text_width(draw: ImageDraw.ImageDraw, text: str, font) -> int:
    """Advance width in whole pixels, always rounded up.

    Rounding down would let right-aligned text creep a pixel past the margin, since
    the caller subtracts this from a fixed right edge.
    """
    return math.ceil(draw.textlength(text, font=font))


def _fit(draw: ImageDraw.ImageDraw, text: str, font, max_width: int) -> str:
    """Truncate to fit, appending an ellipsis when anything was dropped.

    Each candidate is measured whole rather than as prefix-plus-ellipsis: kerning
    means the parts do not sum to the total, and the difference is enough to overflow
    a tight column.
    """
    if _text_width(draw, text, font) <= max_width:
        return text

    ellipsis = "…"
    if _text_width(draw, ellipsis, font) > max_width:
        return ""

    best = ellipsis
    lo, hi = 0, len(text)
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = text[:mid].rstrip() + ellipsis
        if _text_width(draw, candidate, font) <= max_width:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def _countdown_text(minutes: int) -> str:
    if minutes <= 0:
        return "now"
    return str(minutes)


def _draw_header(
    draw: ImageDraw.ImageDraw,
    fonts: Fonts,
    *,
    label: str,
    now: datetime,
    index: int,
    total: int,
    stale_note: str | None,
) -> None:
    clock = now.strftime("%H:%M")
    clock_w = _text_width(draw, clock, fonts.clock)
    clock_x = RIGHT_EDGE - clock_w
    draw.text((clock_x, 2), clock, font=fonts.clock, fill=BLACK)

    # Cycle position: filled dot for the active stop, hollow for the others.
    dot_r = 3
    dot_gap = 9
    dots_w = total * dot_gap
    dots_x = clock_x - MARGIN - dots_w
    cy = 2 + HEADER_H // 2 - 2
    for i in range(total):
        cx = dots_x + i * dot_gap
        box = (cx, cy - dot_r, cx + dot_r * 2, cy + dot_r)
        if i == index:
            draw.ellipse(box, fill=BLACK)
        else:
            draw.ellipse(box, outline=BLACK)

    label_max = dots_x - MARGIN - MARGIN
    text = label
    if stale_note:
        text = f"{label}  {stale_note}"
    draw.text((MARGIN, 4), _fit(draw, text, fonts.label, label_max), font=fonts.label, fill=BLACK)

    # line() endpoints are inclusive, so stop one pixel short of the right edge.
    draw.line((MARGIN, RULE_Y, RIGHT_EDGE - 1, RULE_Y), fill=BLACK)


def _draw_centered_message(
    draw: ImageDraw.ImageDraw, fonts: Fonts, message: str, detail: str | None = None
) -> None:
    y = ROW_START + 20
    w = _text_width(draw, message, fonts.row_bold)
    draw.text(((WIDTH - w) // 2, y), message, font=fonts.row_bold, fill=BLACK)
    if detail:
        detail = _fit(draw, detail, fonts.small, WIDTH - 2 * MARGIN)
        dw = _text_width(draw, detail, fonts.small)
        draw.text(((WIDTH - dw) // 2, y + 22), detail, font=fonts.small, fill=BLACK)


def render_frame(
    station: StationData,
    now: datetime,
    *,
    index: int,
    total: int,
    fonts: Fonts,
    rows: int = 5,
    min_departure_min: int = 0,
    delay_marker_min: int = 3,
    stale_after: float | None = None,
) -> Image.Image:
    image = Image.new("1", (WIDTH, HEIGHT), WHITE)
    draw = ImageDraw.Draw(image)

    age = station.age_seconds(now)
    stale_note = None
    if stale_after is not None and age is not None and age > stale_after:
        stale_note = f"({int(age // 60)}m alt)"

    _draw_header(
        draw,
        fonts,
        label=station.label,
        now=now,
        index=index,
        total=total,
        stale_note=stale_note,
    )

    if not station.has_data:
        _draw_centered_message(draw, fonts, "Keine Daten", station.last_error)
        return image

    departures = station.upcoming(now, min_departure_min, rows)
    if not departures:
        _draw_centered_message(draw, fonts, "Keine Abfahrten")
        return image

    columns = _measure_columns(draw, fonts)
    for i, dep in enumerate(departures):
        _draw_row(
            draw,
            fonts,
            dep,
            now,
            y=ROW_START + i * ROW_H,
            columns=columns,
            show_unit=(i == 0),
            delay_marker_min=delay_marker_min,
        )

    return image


@dataclass(frozen=True)
class Columns:
    """Fixed x positions for one departure row."""

    dest_x: int
    dest_max_w: int
    time_right: int
    marker_right: int
    number_right: int
    unit_x: int


def _measure_columns(draw: ImageDraw.ImageDraw, fonts: Fonts) -> Columns:
    """Lay out the right-hand columns from measured glyph widths.

    Every column is reserved on every row even when a row leaves it empty. That is
    what keeps the countdown numbers in a straight vertical line — otherwise the
    "min" suffix on the first row would shunt its number left of the rest.
    Measuring rather than hardcoding keeps this correct across fonts and languages.
    """
    number_w = max(
        _text_width(draw, "88", fonts.row_bold),
        _text_width(draw, "now", fonts.row_bold),
    )
    unit_w = _text_width(draw, " min", fonts.small)
    marker_w = _text_width(draw, "!", fonts.small)
    time_w = _text_width(draw, "88:88", fonts.row)
    line_w = max(_text_width(draw, "M41", fonts.row_bold), 30)

    unit_x = RIGHT_EDGE - unit_w
    number_right = unit_x - 1
    marker_right = number_right - number_w - 2
    time_right = marker_right - marker_w - 4
    dest_x = MARGIN + line_w + 6

    return Columns(
        dest_x=dest_x,
        dest_max_w=time_right - time_w - 6 - dest_x,
        time_right=time_right,
        marker_right=marker_right,
        number_right=number_right,
        unit_x=unit_x,
    )


def _draw_row(
    draw: ImageDraw.ImageDraw,
    fonts: Fonts,
    dep: Departure,
    now: datetime,
    *,
    y: int,
    columns: Columns,
    show_unit: bool,
    delay_marker_min: int,
) -> None:
    text_y = y + 1

    draw.text((MARGIN, text_y), dep.line, font=fonts.row_bold, fill=BLACK)

    destination = _fit(draw, dep.direction, fonts.row, columns.dest_max_w)
    draw.text((columns.dest_x, text_y), destination, font=fonts.row, fill=BLACK)

    if dep.cancelled:
        # Strike through rather than hide: riders need to know the bus they were
        # waiting for is not coming.
        dest_w = _text_width(draw, destination, fonts.row)
        strike_y = text_y + 8
        draw.line(
            (columns.dest_x, strike_y, columns.dest_x + dest_w, strike_y), fill=BLACK
        )

    clock_text = dep.when.astimezone(now.tzinfo).strftime("%H:%M")
    clock_w = _text_width(draw, clock_text, fonts.row)
    draw.text(
        (columns.time_right - clock_w, text_y), clock_text, font=fonts.row, fill=BLACK
    )

    if dep.cancelled:
        marker = "X"
        marker_w = _text_width(draw, marker, fonts.row_bold)
        draw.text(
            (columns.number_right - marker_w, text_y),
            marker,
            font=fonts.row_bold,
            fill=BLACK,
        )
        return

    if dep.delay_seconds >= delay_marker_min * 60:
        marker_w = _text_width(draw, "!", fonts.small)
        draw.text(
            (columns.marker_right - marker_w, text_y + 3),
            "!",
            font=fonts.small,
            fill=BLACK,
        )

    countdown = _countdown_text(dep.minutes_until(now))
    countdown_w = _text_width(draw, countdown, fonts.row_bold)
    draw.text(
        (columns.number_right - countdown_w, text_y),
        countdown,
        font=fonts.row_bold,
        fill=BLACK,
    )

    # The unit is stated once at the top; repeating it on every row would cost
    # ~25px of destination width for no added meaning. Skip it after "now", which
    # would otherwise read "now min".
    if show_unit and countdown.isdigit():
        draw.text((columns.unit_x, text_y + 3), " min", font=fonts.small, fill=BLACK)
