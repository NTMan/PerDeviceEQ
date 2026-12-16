"""Recorded responses with independent frequency grids and no level matching."""
import csv
from types import SimpleNamespace

import numpy as np
import pytest

cairo = pytest.importorskip("cairo")

from perdeviceeq import curve_export, curve_view as cv, response_pair


def _record(freqs, db):
    return SimpleNamespace(freq_hz=freqs, mag_db=db)


def _plot():
    return response_pair.Plot(_record([20, 100, 400, 20000], [-12, -20, -16, -25]),
                              _record([100, 200, 400], [-22, -21, np.nan]),
                              ("Origin · FL · Take 1", "Avant, W1 · FR · Take 2"))


def test_csv_keeps_both_original_grids_with_missing_bins():
    plot = _plot()
    rows = list(csv.DictReader(plot.csv_bytes().decode().splitlines()))
    assert [r["series"] for r in rows] == list("AAAABBB")
    assert [float(r["frequency_hz"]) for r in rows] == [20, 100, 400, 20000, 100, 200, 400]
    assert [r["response_db"] for r in rows] == [
        "-12.0", "-20.0", "-16.0", "-25.0", "-22.0", "-21.0", ""]
    assert [rows[i]["label"] for i in [0, -1]] == list(plot.labels)
    assert cv.csv_label(" =1 + 1") == "' =1 + 1"


def test_readout_follows_drawn_lines_only_inside_both_grids(monkeypatch):
    labels = []
    monkeypatch.setattr(cv, "show_text", lambda cr, s: labels.append(s))
    plot = _plot()
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 800, 360)
    cr = cairo.Context(surface)

    def at(f):
        labels.clear()
        plot.set_cursor(cv.log_x(f, cv.ML, 800 - cv.ML - cv.MR), 180)
        plot.draw(None, cr, 800, 360)

    at(200)
    assert "200.0 Hz" in labels
    assert "-18.00 dB" in labels and "-21.00 dB" in labels
    assert "B - A  -3.00 dB" in labels
    for f in (50, 300, 1000):
        at(f)
        assert "n/a" in labels and not any("B - A" in t for t in labels)


def test_paper_keeps_two_traces_and_drops_hover():
    plot = _plot()
    paper = curve_export.png_bytes(plot, 480, 200)
    assert plot.set_cursor(220, 100)
    assert not plot.set_cursor(220, 100)
    assert curve_export.png_bytes(plot, 480, 200) == paper
    svg = curve_export.svg_bytes(plot)
    assert b"<path" in svg and b"stroke-dasharray" in svg and b"<text" not in svg
    assert plot.cursor == (220, 100)
    assert plot.set_cursor(None, None)


def test_long_profile_preserves_its_channel_and_take():
    cr = cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 320, 200))
    name = "Avant " * 120 + "FR · Take 5"
    text = cv.fit_label(cr, name, 150)
    assert cr.text_extents(text).x_advance <= 150
    assert text.startswith("Avant") and text.endswith("FR · Take 5")


@pytest.mark.parametrize("record", [
    _record([100, 1000], [-10]), _record([1, 0], [1, 2]),
    _record([], []), _record([100, 1000], [None, None])])
def test_bad_partner_has_no_invented_trace(record):
    with pytest.raises(ValueError):
        response_pair.Plot(_record([20, 100], [-1, -2]), record, ("A", "B"))
