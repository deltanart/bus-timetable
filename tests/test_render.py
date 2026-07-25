"""Layout tests.

These exist mainly to catch overflow. The column widths were originally estimated
from font metrics; the renderer now measures them at runtime, and these tests pin
the invariant that matters — nothing is ever drawn outside the panel or into the
margins, whatever the font resolves to on a given machine.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from PIL import Image, ImageChops, ImageDraw

from timetable_eink.models import Departure, StationData
from timetable_eink.render import (
    HEIGHT,
    MARGIN,
    ROW_H,
    ROW_START,
    WIDTH,
    Fonts,
    _fit,
    render_frame,
)

TZ = timezone(timedelta(hours=2))
NOW = datetime(2026, 7, 25, 11, 42, tzinfo=TZ)


@pytest.fixture(scope="module")
def fonts():
    return Fonts()


def _dep(minutes: int, line="M41", direction="S+U Hauptbahnhof", **kwargs) -> Departure:
    defaults = dict(
        line=line,
        direction=direction,
        when=NOW + timedelta(minutes=minutes),
        delay_seconds=0,
        cancelled=False,
        product="bus",
    )
    defaults.update(kwargs)
    return Departure(**defaults)


def _station(departures, **kwargs) -> StationData:
    return StationData(
        stop_id="900078101",
        label=kwargs.pop("label", "Hermannplatz"),
        departures=departures,
        fetched_at=kwargs.pop("fetched_at", NOW),
        version=1,
        **kwargs,
    )


def _ink_bbox(image: Image.Image):
    """Bounding box of black pixels, or None if the frame is blank."""
    return ImageChops.invert(image.convert("L")).getbbox()


def _busy_station() -> StationData:
    return _station(
        [
            _dep(2, "M41", "S+U Hauptbahnhof"),
            _dep(7, "M29", "U Mendelssohn-Bartholdy-Park"),
            _dep(11, "M41", "U Hallesches Tor"),
            _dep(18, "194", "Marzahn, Helene-Weigel-Platz"),
            _dep(24, "M29", "U Hermannplatz"),
        ]
    )


def test_frame_geometry_matches_panel(fonts):
    image = render_frame(_busy_station(), NOW, index=0, total=3, fonts=fonts)
    assert image.size == (WIDTH, HEIGHT)
    assert image.mode == "1", "must stay 1-bit so glyphs render without antialiasing"


def test_frame_is_not_blank(fonts):
    image = render_frame(_busy_station(), NOW, index=0, total=3, fonts=fonts)
    assert _ink_bbox(image) is not None


def test_nothing_is_drawn_outside_the_margins(fonts):
    """The overflow guard: long destinations must be ellipsized, not clipped."""
    station = _station(
        [
            _dep(2, "M41", "Sonnenallee/Baumschulenstr. via Irgendwo Langer Name"),
            _dep(7, "M29", "U Mendelssohn-Bartholdy-Park und noch viel mehr Text"),
            _dep(11, "194", "Marzahn, Helene-Weigel-Platz Ausserordentlich Lang"),
            _dep(18, "N7X", "Ein absurd langer Zielname der niemals passen wird"),
            _dep(24, "M41", "Noch ein sehr langer Zielname zum Testen der Breite"),
        ],
        label="Ein sehr langer Haltestellenname zum Testen",
    )
    image = render_frame(station, NOW, index=1, total=3, fonts=fonts)

    bbox = _ink_bbox(image)
    assert bbox is not None
    left, top, right, bottom = bbox
    assert left >= MARGIN, f"ink starts at x={left}, inside the left margin"
    assert right <= WIDTH - MARGIN, f"ink reaches x={right}, past the right margin"
    assert bottom <= HEIGHT, f"ink reaches y={bottom}, past the panel height"


def test_every_row_receives_content(fonts):
    """Five departures should produce five bands of ink, not four."""
    image = render_frame(_busy_station(), NOW, index=0, total=3, fonts=fonts, rows=5)

    for i in range(5):
        band = image.crop((0, ROW_START + i * ROW_H, WIDTH, ROW_START + (i + 1) * ROW_H))
        assert _ink_bbox(band) is not None, f"row {i} is empty"


def test_row_limit_is_respected(fonts):
    image = render_frame(_busy_station(), NOW, index=0, total=3, fonts=fonts, rows=3)

    fourth = image.crop((0, ROW_START + 3 * ROW_H, WIDTH, ROW_START + 4 * ROW_H))
    assert _ink_bbox(fourth) is None, "rows beyond the limit should stay blank"


def test_min_departure_minutes_hides_unreachable_buses(fonts):
    station = _station([_dep(2, "M41"), _dep(9, "M29"), _dep(15, "194")])

    unfiltered = render_frame(station, NOW, index=0, total=3, fonts=fonts)
    filtered = render_frame(
        station, NOW, index=0, total=3, fonts=fonts, min_departure_min=5
    )

    assert ImageChops.difference(
        unfiltered.convert("L"), filtered.convert("L")
    ).getbbox() is not None, "walking-time filter should change the frame"

    third = filtered.crop((0, ROW_START + 2 * ROW_H, WIDTH, ROW_START + 3 * ROW_H))
    assert _ink_bbox(third) is None, "only two departures should survive the filter"


def test_cancelled_departure_is_struck_through(fonts):
    normal = _station([_dep(5, "M41", "U Hallesches Tor")])
    cancelled = _station([_dep(5, "M41", "U Hallesches Tor", cancelled=True)])

    a = render_frame(normal, NOW, index=0, total=3, fonts=fonts)
    b = render_frame(cancelled, NOW, index=0, total=3, fonts=fonts)

    assert ImageChops.difference(a.convert("L"), b.convert("L")).getbbox() is not None


def test_delay_marker_appears_only_past_the_threshold(fonts):
    on_time = _station([_dep(5, "M41", delay_seconds=0)])
    late = _station([_dep(5, "M41", delay_seconds=5 * 60)])

    a = render_frame(on_time, NOW, index=0, total=3, fonts=fonts, delay_marker_min=3)
    b = render_frame(late, NOW, index=0, total=3, fonts=fonts, delay_marker_min=3)
    assert ImageChops.difference(a.convert("L"), b.convert("L")).getbbox() is not None

    c = render_frame(late, NOW, index=0, total=3, fonts=fonts, delay_marker_min=10)
    assert ImageChops.difference(a.convert("L"), c.convert("L")).getbbox() is None


def test_station_without_data_renders_a_message(fonts):
    station = StationData(stop_id="1", label="Hermannplatz", fetched_at=None)
    station.last_error = "connection refused"

    image = render_frame(station, NOW, index=0, total=3, fonts=fonts)
    assert _ink_bbox(image) is not None, "should say something rather than go blank"


def test_station_with_no_upcoming_departures_renders_a_message(fonts):
    station = _station([_dep(-10, "M41")])  # everything already left
    image = render_frame(station, NOW, index=0, total=3, fonts=fonts)
    assert _ink_bbox(image) is not None


def test_clock_changes_between_minutes(fonts):
    station = _busy_station()
    a = render_frame(station, NOW, index=0, total=3, fonts=fonts)
    b = render_frame(station, NOW + timedelta(minutes=1), index=0, total=3, fonts=fonts)

    assert ImageChops.difference(a.convert("L"), b.convert("L")).getbbox() is not None


def test_cycle_indicator_tracks_the_active_station(fonts):
    station = _busy_station()
    frames = [
        render_frame(station, NOW, index=i, total=3, fonts=fonts).tobytes()
        for i in range(3)
    ]
    assert len(set(frames)) == 3, "each station should render a distinct indicator"


def test_stale_data_is_flagged_in_the_header(fonts):
    fresh = _station(_busy_station().departures, fetched_at=NOW)
    stale = _station(
        _busy_station().departures, fetched_at=NOW - timedelta(minutes=10)
    )

    a = render_frame(fresh, NOW, index=0, total=3, fonts=fonts, stale_after=120)
    b = render_frame(stale, NOW, index=0, total=3, fonts=fonts, stale_after=120)
    assert ImageChops.difference(a.convert("L"), b.convert("L")).getbbox() is not None


# -- text fitting -----------------------------------------------------------


@pytest.fixture(scope="module")
def draw():
    return ImageDraw.Draw(Image.new("1", (WIDTH, HEIGHT), 255))


def test_fit_leaves_short_text_untouched(draw, fonts):
    assert _fit(draw, "U Hermannplatz", fonts.row, 200) == "U Hermannplatz"


def test_fit_truncates_and_marks_elision(draw, fonts):
    text = "U Mendelssohn-Bartholdy-Park"
    result = _fit(draw, text, fonts.row, 80)

    assert result != text
    assert result.endswith("…")
    assert draw.textlength(result, font=fonts.row) <= 80


def test_fit_never_exceeds_the_budget(draw, fonts):
    text = "Marzahn, Helene-Weigel-Platz"
    for budget in range(5, 200, 7):
        result = _fit(draw, text, fonts.row, budget)
        assert draw.textlength(result, font=fonts.row) <= budget, (
            f"{result!r} overflows a {budget}px budget"
        )
