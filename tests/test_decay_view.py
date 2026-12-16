"""The decay scale only limits the picture, never a readout or export."""
import csv

import numpy as np
import pytest

cairo = pytest.importorskip("cairo")

from perdeviceeq import curve_export, curve_view, decay_view     # noqa: E402


def _plot(**kwargs):
    # Uneven gate times, a missing reference and a rise above time zero.
    return decay_view.Plot([0, .25, 1, 4], [500, 1000, 2000],
                           [[0, 0, np.nan], [-3, 1.5, np.nan],
                            [-40, -42, np.nan], [-62, -82, np.nan]], **kwargs)


def _draw(plot, w=480, h=150):
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
    plot.draw(None, cairo.Context(surface), w, h)
    return bytes(surface.get_data())


def test_csv_keeps_actual_slice_times_depth_and_missing_values():
    raw = _plot().csv_bytes()
    assert _plot(depth=30, waterfall=True).csv_bytes() == raw
    rows = list(csv.reader(raw.decode().splitlines()))
    assert [float(v) for v in rows[0][1:]] == [500, 1000, 2000]
    assert [float(r[0]) for r in rows[1:]] == [0, .25, 1, 4]
    assert [float(r[2]) for r in rows[1:]] == [0, 1.5, -42, -82]
    assert all(r[3] == "" for r in rows[1:])


@pytest.mark.parametrize("waterfall", [False, True])
def test_depth_changes_the_picture_and_pointer_stays_off_paper(waterfall):
    plot = _plot(waterfall=waterfall)
    paper = curve_export.png_bytes(plot)
    assert paper != curve_export.png_bytes(_plot(waterfall=waterfall, depth=30))
    screen = _draw(plot)
    assert plot.set_cursor(270, 28)
    assert not plot.set_cursor(270, 28)
    assert _draw(plot) != screen
    assert curve_export.png_bytes(plot) == paper
    svg = curve_export.svg_bytes(plot)
    assert b"<path" in svg and b"<image" not in svg and b"<text" not in svg
    assert plot.cursor == (270, 28)
    assert plot.set_cursor(None, None)
    assert _draw(plot) == screen


def test_map_reads_nearest_band_and_time_without_clipping(monkeypatch):
    labels = []
    monkeypatch.setattr(curve_view, "show_text", lambda cr, s: labels.append(s))
    plot = _plot(depth=30)

    def label_at(x, y):
        labels.clear()
        plot.set_cursor(x, y)
        _draw(plot)
        return next(s for s in labels if " Hz " in s)

    early = label_at(250, 31)
    assert "1000 Hz" in early and "0.25 ms" in early and "+1.5 dB" in early
    assert "Peak inside gate" in early
    late = label_at(250, 131)
    assert "-82.0 dB" in late and "Peak inside gate" not in late
    assert "no reference" in label_at(455, 131)


def test_scale_bounds_survive_without_math_glyphs(monkeypatch):
    # Suppress all text. The two comparison signs must still leave ink
    # immediately before the numeric labels, even on a font without them.
    labels = {}

    def record(cr, text):
        labels[text] = cr.get_current_point()

    monkeypatch.setattr(curve_view, "show_text", record)
    surface = cairo.ImageSurface(cairo.FORMAT_A8, 480, 150)
    cr = cairo.Context(surface)
    _plot().draw(None, cr, 480, 150)
    ink = np.frombuffer(surface.get_data(), dtype=np.uint8).reshape(150, -1)
    for text in ("-60", "0 dB"):
        x, y = map(round, labels[text])
        assert ink[y - 9:y, x - 9:x].any()
    _plot(waterfall=True).draw(None, cr, 480, 150)
    assert "-30" in labels
    assert not any(set(label) & set("≤≥−") for label in labels)
