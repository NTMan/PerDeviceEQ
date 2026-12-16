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
    assert p.cursor == (origin, 90)
    assert p.set_cursor(None, None)
    assert p.cursor is None
