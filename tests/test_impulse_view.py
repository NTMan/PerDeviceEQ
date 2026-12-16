"""A signed take, not a phase-aligned mean or an absolute SPL scale."""
import csv

import numpy as np
import pytest

from perdeviceeq import impulse_view as iv, measure_core as mc


def _block(samples, zero, fs=48000):
    sweep = mc.default_sweep(fs)
    return mc._save_linear_ir(samples, zero, sweep,
                              len(samples) + sweep.n_samples - 1,
                              (zero, len(samples) - zero, 0), 1e-8)


@pytest.mark.parametrize("rate", [44100, 48000, 96000])
def test_full_uses_actual_capture_and_signed_peak(rate):
    samples = np.array([.125, -.5, .25, 0.])
    block = dict(_block(samples, 1, rate), pre=960, post=16800)
    p = iv.Plot(block, span=3)
    assert p.lo == pytest.approx(-1000 / rate)
    assert p.hi == pytest.approx(3000 / rate)
    np.testing.assert_array_equal(p.values, [25., -100., 50., 0.])
    np.testing.assert_allclose(iv.Plot(block, log=True).values,
                               [-12.0412, 0., -6.0206, -100.], atol=.0001)


def test_export_preserves_original_samples_and_quiet_tail_at_every_zoom():
    x = np.zeros(210, dtype="<f4")
    x[1], x[73], x[-1] = .12345678, -.5, 1e-9
    block = _block(x, 73)
    data = iv.Plot(block).csv_bytes()
    for span in (1, 2, 3):
        assert iv.Plot(block, span, True).csv_bytes() == data
    rows = list(csv.DictReader(data.decode().splitlines()))
    assert [float(row["raw"]) for row in rows] == x.tolist()
    assert rows[0]["db_peak"] == ""
    assert int(rows[0]["sample_from_peak"]) == -73
    assert float(rows[72]["time_ms"]) == pytest.approx(-1000 / 48000)
    assert float(rows[73]["pct"]) == -100.
    assert float(rows[73]["db_peak"]) == 0.
    assert float(rows[-1]["db_peak"]) == pytest.approx(20 * np.log10(2e-9))


def test_dense_trace_keeps_both_extrema_in_time_order():
    x = np.zeros(17760)
    x[[959, 960, 1420, 1421, -2]] = [.5, -1., -.2, .4, -.1]
    for width in [1, 148, 615, 1200]:
        idx = iv._envelope(x, width)
        assert np.all(np.diff(idx) > 0)
        assert idx[0] == 0 and idx[-1] == len(x) - 1
        assert len(idx) <= 2 * width + 2
        if width > 1:
            assert np.isin([959, 960, 1420, 1421, len(x) - 2], idx).all()


def test_missing_corrupt_or_silent_impulse():
    block = _block(np.array([1.]), 0)
    for bad in (None, {}, dict(block, f32le=["!"]), dict(block, count=2),
                _block(np.zeros(4), 2), _block(np.array([np.nan]), 0)):
        with pytest.raises(ValueError):
            iv.Plot(bad)


@pytest.mark.parametrize("log,span", [(False, 0), (True, 3)])
def test_cursor_tracks_the_sample_and_stays_out_of_exports(log, span,
                                                           monkeypatch):
    cairo = pytest.importorskip("cairo")
    from perdeviceeq import curve_export as ce
    x = np.zeros(17760)
    x[960] = -1.
    p = iv.Plot(_block(x, 960), span=span, log=log)
    bare = ce.svg_bytes(p)
    assert b"<path" in bare and b"<text" not in bare
    cr = cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 500, 200))
    p.draw(None, cr, 500, 200)
    origin = 112 if span == 0 else 62
    assert p.set_cursor(origin, 90)
    assert not p.set_cursor(origin, 90)
    labels = []
    with monkeypatch.context() as m:
        m.setattr(iv.cv, "show_text", lambda cr, text: labels.append(text))
        p.draw(None, cr, 500, 200)
    assert "0.000 ms  ·  -100%  ·  0.0 dB  ·  sample 0  ·  raw -1" in labels
    assert ce.svg_bytes(p) == bare
    assert ce.png_bytes(p)[:4] == b"\x89PNG"
    assert p.cursor.ms == 0.
    assert p.set_cursor(None, None)
    assert p.cursor.ms is None


@pytest.mark.parametrize("fs", [44100, 48000, 96000, 192000])
def test_zoom_and_pan_stay_on_recording_and_keep_anchor(fs):
    x = np.ones(round(.37 * fs))
    p = iv.Plot(_block(x, round(.02 * fs), fs), span=iv.FULL)
    p.zoom(.5, 135.)
    assert (135. - p.lo) / (p.hi - p.lo) == pytest.approx(155 / 370)
    for _ in range(15):
        p.zoom(.5, 135.)
    assert p.hi - p.lo == pytest.approx(.25)
    p.center(-100)
    assert p.lo == p.start
    p.step(-10000)
    assert p.index() == 0
    p.center(1000)
    assert p.hi == pytest.approx(p.end) and p.index() is None
    p.step(10000)
    assert p.index() == len(x) - 1
    assert p.span == iv.CUSTOM and "ms" in p.export_parts()[-1]
    for _ in range(15):
        p.zoom(2)
        assert p.index() == len(x) - 1
        assert p.start <= p.lo < p.hi <= p.end
    assert p.span == iv.FULL and (p.lo, p.hi) == (p.start, p.end)


@pytest.mark.parametrize("span", range(4))
def test_presets_fit_a_partial_capture(span):
    p = iv.Plot(_block(np.ones(1), 0), span)
    p.zoom(.5)
    p.center(50.)
    p.step(1)
    assert p.index() == 0 and p.lo == 0 and p.hi == 1 / 48


def test_shared_time_uses_each_clock_and_never_extends_a_short_take():
    a = iv.Plot(_block(np.ones(4800), 40), span=3)
    b = iv.Plot(_block(np.ones(2205), 84, 44100), span=3, cursor=a.cursor)
    a.step(49)
    assert a.index() == 40 + 49 and b.index() == 84 + 45
    b.step(10)
    assert b.index() == 84 + 55 and a.index() == 40 + 60
    a.step(3200)
    assert b.index() is None
    assert b.cursor.release()
    assert a.index() is None and not a.cursor.locked


def test_pin_and_snapshot_survive_redraw_zoom_and_export():
    cairo = pytest.importorskip("cairo")
    from perdeviceeq import curve_export as ce
    p = iv.Plot(_block(np.ones(17760), 960), span=3)
    cr = cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 500, 200))
    p.draw(None, cr, 500, 200)
    bare = ce.svg_bytes(p)
    assert not p.click(2, 2)
    assert p.click(482, 100)
    assert p.index() == 17759 and p.cursor.locked
    assert not p.set_cursor(None, None)
    img = ce.svg_bytes(p)
    assert img != bare
    saved = p.snapshot()
    p.zoom(.5)
    assert p.index() == 17759 and p.csv_bytes() == saved.csv_bytes()
    assert p.click(62, 100) and not p.cursor.locked
    assert p.index() != 17759
    assert saved.index() == 17759 and saved.samples is p.samples
    assert ce.svg_bytes(saved) == img


def test_pan_moves_hover_but_keeps_pin_and_width_at_both_ends():
    cairo = pytest.importorskip("cairo")
    p = iv.Plot(_block(np.ones(17760), 960), span=1)
    cr = cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 500, 200))
    p.draw(None, cr, 500, 200)
    assert p.set_cursor(260, 100) and p.cursor.ms == 2.
    assert p.pan(1 / 48)
    assert (p.lo, p.hi) == pytest.approx((-.875, 5.125))
    assert p.index() == 960 + round(2.125 * 48)
    assert p.click(260, 100)
    pinned = p.cursor.ms
    assert p.pan(1000) and (p.lo, p.hi) == (344., 350.)
    assert not p.pan(1)
    assert p.pan(-1000) and (p.lo, p.hi) == (-20., -14.)
    assert not p.pan(-1)
    assert p.cursor.ms == pinned and p.cursor.locked and p.index() is None


def test_repeated_wheel_steps_after_hitting_the_right_edge():
    cairo = pytest.importorskip("cairo")
    p = iv.Plot(_block(np.ones(17760), 960), expanded=True)
    cr = cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 500, 200))
    p.center(350)
    p.draw(None, cr, 500, 200)
    assert not p.zoom_at_pointer(.5)
    assert p.set_cursor(260, 100)
    assert p.zoom_at_pointer(2)
    assert p.hi == 350. and p.cursor.ms == 348.5
    assert p.zoom_at_pointer(.5)
    assert p.cursor.ms == 348.5 and p.lo == 347.75
    p.click(260, 100)
    p.set_cursor(149, 100)
    assert p.zoom_at_pointer(.5)
    assert p.cursor.ms == 348.5 and p.lo == 347.9375


def test_amplitude_zoom_changes_only_the_drawing(monkeypatch):
    cairo = pytest.importorskip("cairo")
    from perdeviceeq import curve_export as ce
    x = np.zeros(200)
    x[24:27] = [-1., .003, -.004]
    p = iv.Plot(_block(x, 24), expanded=True)
    p.step(0)
    full = p.snapshot()
    image = ce.png_bytes(full)
    p.amplitude = .5
    labels = []
    cr = cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 800, 200))
    with monkeypatch.context() as m:
        m.setattr(iv.cv, "show_text", lambda cr, text: labels.append(text))
        p.draw(None, cr, 800, 200)
    assert "0.5%" in labels and "-0.25" in labels
    assert any("Pinned" in text and "-100%" in text for text in labels)
    assert ce.png_bytes(p) != image and ce.png_bytes(full) == image
    assert (p.lo, p.hi, p.index()) == (full.lo, full.hi, 24)
    assert p.csv_bytes() == full.csv_bytes()
    np.testing.assert_allclose(p.values[24:27], [-100., .3, -.4])


@pytest.mark.parametrize("rate", [44100, 48000, 96000])
@pytest.mark.parametrize("log", [False, True])
def test_last_above_uses_signed_samples_from_zero_through_the_whole_tail(rate, log):
    x = np.zeros(4000)
    x[10], x[11], x[-2], x[-1] = -1., .25, -.125, .0625
    p = iv.Plot(_block(x, 10, rate), log=log)
    assert p.last_ms is None
    p.set_threshold(6.25)  # The last sample is exactly at the threshold.
    assert p.last_index == len(x) - 2
    assert p.last_ms == pytest.approx((len(x) - 12) * 1000 / rate)
    assert p.last_ms > p.hi
    p.center(p.last_ms)
    p.zoom(.5, p.last_ms)
    assert p.lo < p.last_ms < p.hi and p.last_index == len(x) - 2
    p.set_threshold(5)
    assert p.last_index == len(x) - 1
    p.set_threshold(25)
    assert p.last_index == p.zero and p.last_ms == 0.
    p.set_threshold(None)
    assert p.last_index is None and p.last_ms is None


def test_last_above_is_independent_of_pin_and_included_in_pictures(monkeypatch):
    pytest.importorskip("cairo")
    from perdeviceeq import curve_export as ce
    x = np.zeros(17760)
    x[960], x[1019] = -1., -.01029
    p = iv.Plot(_block(x, 960), expanded=True)
    p.step(48)
    original, csv_data = ce.svg_bytes(p), p.csv_bytes()
    p.set_threshold(1)
    saved = p.snapshot()
    image = ce.svg_bytes(p)
    assert image != original and p.index() == 1008 and p.cursor.locked
    p.set_threshold(None)
    assert ce.svg_bytes(p) == original and ce.svg_bytes(saved) == image
    assert saved.last_index == 1019 and saved.csv_bytes() == csv_data
    labels = []
    monkeypatch.setattr(iv.cv, "show_text", lambda cr, text: labels.append(text))
    for amplitude in (3, .1):
        saved.amplitude = amplitude
        labels.clear()
        ce.png_bytes(saved)
        assert "Last |h| > 1%  ·  1.229 ms" in labels
        assert any("Pinned" in text and "1.000 ms" in text for text in labels)
    log = iv.Plot(_block(x, 960), log=True)
    log.set_threshold(1)
    ce.png_bytes(log)
    assert "Last > -40.0 dB  ·  1.229 ms" in labels
