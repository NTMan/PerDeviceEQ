"""The main window's loss reading: what it paints and what it does
not. Needs gi to import the window; without it the module skips and
CI with xvfb judges."""

import types

import numpy as np
import pytest

gi = pytest.importorskip("gi")
try:
    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
except ValueError as e:                        # pragma: no cover
    pytest.skip(str(e), allow_module_level=True)

from perdeviceeq import gui, level_run, measure_core as mc  # noqa: E402


def _window(rungs):
    prof = {"measurement": {"grid": {"f_lo": 20.0, "f_hi": 20000.0,
                                     "ppo": 96}, "takes": []},
            "passport": {"FL": {"rungs": rungs}}}
    return types.SimpleNamespace(
        store=types.SimpleNamespace(get=lambda pid: prof),
        current_pid="p", _loss_cache=None,
        _spread=lambda ppo, n: np.full(n, 0.02))


def test_a_loss_under_half_a_readable_step_paints_nothing():
    """His TWS at their working level: the peak rises a hair more
    than the curve on every rig, a few tenths across the band, and
    the curve went red and renamed itself "what you hear" over a line
    that had not visibly moved -- while the advice, the strip and the
    cubes waited for half a readable step. One bar now: the tenths
    paint nothing, a real loss stands at its size."""
    freqs = np.asarray(mc.log_grid())
    n = len(freqs)
    base = {"level": 0.12, "peak_dbfs": -30.0, "mag_db": [0.0] * n,
            "scatter_db": [0.02] * n, "heard_offset_db": -50.0}
    # the peak rose 20.3 dB, the curve 20.0 everywhere -- three
    # tenths short across the band -- and 3 dB more below 100 Hz
    top = {"level": 0.26, "peak_dbfs": -9.7,
           "mag_db": [20.0 - (3.0 if f < 100.0 else 0.0) for f in freqs],
           "heard_offset_db": -50.0}
    got = gui.EqWindow._loss_prepared(_window([base, top]))
    fq, prepared = got
    (_level, d), = prepared["FL"]
    assert float(np.max(d[fq > 200.0])) == 0.0
    assert 2.5 < float(np.median(d[fq < 80.0])) < 3.5
    assert level_run.WORTH_A_LINE_DB == 0.5 * level_run.MIN_READABLE_STEP


def test_loss_line_preserves_the_gaps_and_locates_the_peak():
    w = _window([])
    f = mc.log_grid()
    loss = np.zeros(len(f))
    loss[(f >= 1800) & (f <= 5000)] = 1.5
    loss[np.argmin(abs(f - 3200))] = 2.94
    loss[(f >= 12700) & (f <= 14400)] = 1.1
    loss[-2:] = 1.8
    line = gui.EqWindow._loss_advice(w, loss.tolist())
    assert line == ("Shortfall up to 2.9 dB at 3.2 kHz · "
                    "1.8–5 kHz, 12.7–14.4 kHz, 19.9–20 kHz")


def test_loss_line_does_not_span_unmeasured_bins_or_prescribe_a_floor():
    w = _window([])
    advice = gui.EqWindow._loss_advice
    assert advice(w, [None, .04, np.nan, np.inf]) is None
    loss = [level_run.WORTH_A_LINE_DB, None, 2., np.inf, .04]
    assert advice(w, loss) == "Shortfall up to 2.0 dB at 20.3 Hz · 20 Hz, 20.3 Hz"
    assert advice(w, [.04, 1.]) == "Shortfall up to 1.0 dB at 20.1 Hz"
    assert advice(w, [1., 0.] * 4) == "Shortfall up to 1.0 dB at 20 Hz · 4 affected bands"


def test_the_strip_reads_both_positions_but_the_curve_reads_its_own():
    prepared = {"FL": [(.60, np.array([3.]))], "FR": [(.75, np.array([2.]))]}
    w = types.SimpleNamespace(_loss_prepared=lambda: ([120.], prepared))
    adj = {"FL": np.array([-12.]), "FR": np.array([0.])}
    for ch, loss in (("FR", [2.]), ("FL", [0.])):
        w.cur_ch = ch
        assert gui.EqWindow._loss_at(w, .80, adj) == loss
        assert gui.EqWindow._unsafe_from(w, adj) == .75
    assert gui.EqWindow._loss_at(w, .80, {"FR": adj["FR"]}) is None
