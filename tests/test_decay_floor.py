"""The tail estimate follows each slice's gate and leaves the CSD intact."""
import numpy as np
import pytest

from test_decay import _block
from perdeviceeq import decay, measure_core as mc


@pytest.mark.parametrize("rate,rise", [(44100, .25), (48000, 1.), (96000, 2.)])
def test_floor_matches_the_measured_reference_and_gate_energy(rate, rise):
    block = _block(rate, noise=1e-5, echo_ms=5)
    times, hz, db, floor = decay.with_floor(block, 20, 20000, rise, 250)
    for arr, expected in zip((times, hz, db), decay.bands(block, 20, 20000, rise, 250)):
        np.testing.assert_array_equal(arr, expected)
    assert floor.shape == db.shape

    # Independently integrate a full gate and a short Hann on the same
    # FFT bins. The echo in the reference makes a broadband ratio wrong.
    ir = mc.linear_ir_samples(block)
    tail = np.hanning(rate // 10)
    _, freq, mag = decay.slices(block, [0], rise)
    late = np.fft.rfft(ir[-len(tail):] * tail, 2 * (len(freq) - 1))
    j = np.argmin(abs(hz - 7127))
    band = (freq >= hz[j] / 2**(1/24)) & (freq < hz[j] * 2**(1/24))
    ratio = np.sum(abs(late[band])**2) / np.sum(mag[0, band]**2)
    left = round(rise * rate / 1000)
    right = block["post"] // 5
    for i in [0, 5, -1]:
        gate = np.ones(block["post"] - round(times[i] * rate / 1000) + left)
        gate[:left] = np.hanning(2 * left + 1)[:left]
        gate[-right:] = np.hanning(2 * right + 1)[-right:]
        expected = 10 * np.log10(ratio * np.sum(gate**2) / np.sum(tail**2))
        assert floor[i, j] == pytest.approx(expected)


def test_stationary_background_falls_as_the_gate_shortens():
    times, hz, db, floor = decay.with_floor(_block(noise=1e-5), 20, 20000, end_ms=250)
    start = np.searchsorted(times, 10)
    high = hz > 4000
    for i in (start, -1):
        assert abs(np.median(db[i, high] - floor[i, high])) < 1.
    np.testing.assert_allclose(floor[-1, high] - floor[start, high], -7.19, atol=.01)


def test_tone_in_tail_raises_the_estimate_in_its_own_band():
    block = _block(noise=1e-5)
    ir = mc.linear_ir_samples(block).astype(float)
    ir[-4800:] += .0001 * np.cos(2 * np.pi * 1000 * np.arange(4800) / 48000)
    ringing = mc._save_linear_ir(ir, 960, mc.default_sweep(), 200000,
                                 (960, 16800, 480), 1e-8)
    _, hz, _, floor = decay.with_floor(block, 20, 20000)
    tone = decay.with_floor(ringing, 20, 20000)[3]
    assert np.all(tone[:, hz == 1000] > floor[:, hz == 1000] + 20)
    np.testing.assert_allclose(tone[:, hz == 4000], floor[:, hz == 4000], atol=.05)


def test_unresolved_silent_and_short_tails_do_not_claim_a_floor():
    block = _block(noise=1e-5)
    _, hz, _, floor = decay.with_floor(block, 20, 20000)
    assert np.isnan(floor[:, hz <= 250]).all()
    assert np.isfinite(floor[:, hz >= 265]).all()
    assert np.isnan(decay.with_floor(_block(), 20, 20000)[3]).all()
    # A shorter valid impulse can still show the measured decay.
    pre, post = block["pre"], 3840
    short = mc._save_linear_ir(mc.linear_ir_samples(block)[:pre + post], pre,
                               mc.default_sweep(48000), 200000,
                               (pre, post, pre // 2), 1e-8)
    _, _, db, floor = decay.with_floor(short, 20, 20000)
    assert np.isfinite(db).all() and np.isnan(floor).all()
