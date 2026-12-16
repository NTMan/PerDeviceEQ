"""Comparing captures does not make them share a sample clock or polarity."""
import csv

import numpy as np
import pytest

from perdeviceeq import impulse_view as iv
from test_impulse_view import _block


LABELS = ("Origin · FL · Take 1", "Avant, W1 · FR · Take 2")


def _pair(log=False, labels=LABELS):
    a, b = np.zeros(160), np.zeros(80)
    a[24], a[72] = -1., .125
    b[11], b[55], b[63] = .5, -.025, .01
    return iv.Plot(_block(a, 24), iv.FULL, log, expanded=True,
                   comparison=(_block(b, 11, 44100), labels))


@pytest.mark.parametrize("log", [True, False])
def test_pair_uses_two_origins_peaks_and_clocks(log):
    p = _pair(log)
    q = p.other
    assert (p.start, p.end) == (-.5, 136 / 48)
    assert (p.peak, q.peak) == (1., .5)
    assert p.values[24] == (0 if log else -100)
    assert q.values[11] == (0 if log else 100)
    p.step(48)
    assert p.index() == 72 and q.index() == 55
    assert q.values[55] == pytest.approx(20 * np.log10(.05) if log else -5)
    p.set_threshold(1)
    assert p.last_ms == 1 and q.last_ms == pytest.approx(52 / 44.1)
    p.step(48)
    assert p.index() == 120 and q.index() is None
    p.zoom(.1)
    assert p.last_ms < p.lo and q.last_ms < p.lo
    p.set_threshold(None)
    assert p.last_ms is q.last_ms is None


def test_pair_csv_keeps_every_sample_even_when_only_one_trace_is_visible():
    p = _pair()
    p.zoom(.1, 2.)
    rows = list(csv.DictReader(p.csv_bytes().decode().splitlines()))
    assert len(rows) == 240
    for series, name, plot in zip("AB", LABELS, (p, p.other)):
        samples = [r for r in rows if r["series"] == series]
        assert {r["label"] for r in samples} == {name}
        assert {int(r["sample_rate_hz"]) for r in samples} == {plot.fs}
        np.testing.assert_array_equal([float(r["raw"]) for r in samples], plot.samples)
        assert [int(r["sample_from_peak"]) for r in samples] == list(
            range(-plot.zero, len(samples) - plot.zero))
        assert float(samples[plot.zero + 1]["time_ms"]) == pytest.approx(1000 / plot.fs)
    assert p.csv_bytes() == _pair(log=True).csv_bytes()


def test_pair_preserves_pin_and_thresholds_in_both_exports(monkeypatch):
    cairo = pytest.importorskip("cairo")
    from perdeviceeq import curve_export as ce
    p = _pair()
    cr = cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 500, 300))
    p.draw(None, cr, 500, 300)
    assert not p.click(100, 30)  # second legend row
    bare = ce.svg_bytes(p)
    assert p.set_cursor(240, 150)
    assert ce.svg_bytes(p) == bare
    p.cursor.ms = None
    p.step(48)
    p.set_threshold(1)
    saved = p.snapshot()
    image = ce.svg_bytes(p)
    assert image != bare and b"<text" not in image and b"<image" not in image
    p.step(48)
    p.set_threshold(10)
    p.zoom(.1)
    assert saved.other.index() == 55 and saved.other.last_index == 63
    assert image == ce.svg_bytes(saved)
    labels = []
    monkeypatch.setattr(iv.cv, "show_text", lambda cr, text: labels.append(text))
    ce.png_bytes(saved)
    assert all(any(name in s for s in labels) for name in LABELS)
    assert "Full impulse · A" in labels
    assert "Last |h| > 1%  ·  1.000 ms" in labels
    assert "Last |h| > 1%  ·  1.179 ms" in labels
    assert any("1.000 ms" in s and "+12.5%" in s for s in labels)
    assert any("0.998 ms" in s and "-5%" in s for s in labels)
    labels.clear()
    ce.png_bytes(p)
    assert "Outside recording" in labels


def test_long_names_leave_room_for_the_two_readouts(monkeypatch):
    cairo = pytest.importorskip("cairo")
    cr = cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 360, 240))
    p = _pair(labels=("Профиль " * 20 + "FL · Take 1", "Avant " * 20 + "FR · Take 5"))
    p.set_threshold(.25)
    p.step(48)
    rows = {}

    def read(cr, text):
        x, y = cr.get_current_point()
        if y < p._top:
            rows.setdefault(y, []).append((x, x + cr.text_extents(text).x_advance))

    monkeypatch.setattr(iv.cv, "show_text", read)
    p.draw(None, cr, 360, 240)
    assert len(rows) == 2
    for name, cursor, last in rows.values():
        assert name[1] < cursor[0] and cursor[1] < last[0] and last[1] <= 360
