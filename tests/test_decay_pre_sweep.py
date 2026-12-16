"""Noise power can be measured in the lead and predicted at a later CSD gate."""
from copy import deepcopy
import json

import numpy as np
import pytest

from perdeviceeq import decay, decay_noise, measure_core as mc


def _capture(rate=48000, hi=20000, tone=0., level=1.e-5):
    sw = mc.generate_sweep(fs=rate, f_end=hi, fade_in_ms=10, fade_out_ms=5)
    lag = round(1.2 * rate)
    x = np.pad(sw.signal, (lag, rate // 2))
    x += np.random.default_rng(42).normal(0, level, len(x))
    x[:lag] += tone * np.sin(2 * np.pi * 1000 * np.arange(lag) / rate)
    t = mc.analyze_take(x, sw, mc.log_grid(), keep_ir=True)
    return json.loads(json.dumps(t.linear_ir, allow_nan=False))


def test_measured_tone_and_tail_contamination_are_independent():
    block = _capture(tone=.001, level=1.e-6)
    times, hz, db, floor, raw = decay.with_floor(block, 20, 20000)
    j = np.argmin(abs(hz - 1000))
    assert raw[j] == pytest.approx(20 * np.log10(.001 / np.sqrt(2)), abs=.08)
    assert floor[-1, j] > floor[-1, j + 10] + 35
    for actual, expected in zip((times, hz, db), decay.bands(block, 20, 20000)):
        np.testing.assert_array_equal(actual, expected)

    def absolute(projected):
        _, f, mag = decay.slices(block, [0.])
        band = (f >= 1000 / 2**(1/24)) & (f < 1000 * 2**(1/24))
        return projected[:, j] + 10 * np.log10(np.mean(mag[0, band]**2))

    # A late tone changes Total and its 0 ms reference, never the input PSD.
    expected = absolute(floor)
    ir = mc.linear_ir_samples(block).astype(float)
    ir[-4800:] += .001 * np.cos(2 * np.pi * 1000 * np.arange(4800) / 48000)
    block["f32le"] = mc._pack_f32(ir)
    after = decay.with_floor(block, 20, 20000)
    np.testing.assert_array_equal(after[-1], raw)
    np.testing.assert_allclose(absolute(after[3]), expected)
    assert after[2][-1, j] > db[-1, j] + 20


@pytest.mark.parametrize("rate", [44100, 48000, 96000])
def test_white_noise_level_gates_and_per_band_units(rate):
    block = _capture(rate)
    times, freq, data, floor, raw = decay.with_floor(block, 20, 20000, 1, 250)
    width = freq * (2**(1/24) - 2**(-1/24))
    # One-sided power in a band of width B for noise of variance 1e-10.
    expected = 10 * np.log10(1.e-10 * 2 * width / rate)
    assert np.median(abs(expected - raw)) < .65
    high = freq > 4000
    for i in [5, -1]:
        assert abs(np.median(data[i, high] - floor[i, high])) < 1.5
    assert times[-1] == pytest.approx(250, abs=.02)
    assert np.isfinite(floor).all()


def test_projection_keeps_the_inverse_gain_and_leakage_across_a_sweep_edge():
    block = _capture(hi=1600)
    psd, sw, n, reg = decay_noise._read(block)
    fs = sw.fs
    # Direct circular spectral convolution at two bins, independent of
    # the implementation's time-domain autocovariance shortcut.
    from scipy import signal
    freq = np.fft.fftfreq(n, 1 / fs)
    w = np.hanning(1201)
    cov = decay_noise._covariance(psd, sw, n, reg, len(w))
    psd[1:-1] /= 2
    density = np.interp(abs(freq), np.linspace(0, fs / 2, len(psd)), psd) * fs
    a = abs(np.fft.fft(sw.signal, n))**2
    hp = signal.butter(4, sw.f_start / 4, "highpass", fs=fs, output="sos")
    response = np.abs(np.fft.fft(signal.sosfilt(hp, np.r_[1., np.zeros(n-1)])))**2
    power = density * response * a / (a + reg * a.max())**2
    kernel = abs(np.fft.fft(w, n))**2 / n
    size = 2048
    projected = decay_noise._gate_power(cov, w, size)
    for k in (42, 66):
        expected = np.sum(power * np.roll(kernel, k * (n // size)))
        assert projected[k] == pytest.approx(expected, rel=1.e-5, abs=1.e-20)


def test_damaged_metadata_returns_to_the_labelled_tail_estimate():
    block = _capture()
    old = deepcopy(block)
    source = old.pop("pre_sweep_noise")
    expected = decay.with_floor(old, 20, 20000)
    assert len(expected) == 4
    for change in (dict(psd_f32le=["!"]), dict(psd_f32le=42), dict(n_fft=2**32),
                   dict(fs=24000), dict(segment=1), dict(start=-1), dict(count=1),
                   dict(method="unknown"), dict(level_dbfs=7),
                   dict(f_end=float("nan")), dict(fade_out=-1),
                   dict(psd_f32le=mc._pack_f32(np.full(6001, -1.)))):
        block["pre_sweep_noise"] = dict(source, **change)
        result = decay.with_floor(block, 20, 20000)
        assert len(result) == 4
        np.testing.assert_array_equal(result[3], expected[3])
