"""Recorded noise belongs to a single take and precedes its excitation."""
import base64
import json

import numpy as np
import pytest

from perdeviceeq import measure_core as mc


def _psd(noise):
    raw = base64.b64decode("".join(noise["psd_f32le"]), validate=True)
    return np.frombuffer(raw, "<f4")


@pytest.mark.parametrize("rate", [44100, 48000, 96000])
def test_pre_sweep_clock_guard_and_density(rate, tmp_path):
    sw = mc.generate_sweep(fs=rate, fade_in_ms=12., fade_out_ms=6.)
    hop = round(rate / 8)
    pre, guard = 8 * hop, round(.05 * rate)
    # A deliberately loud start-up burst and noise inside the guard must
    # not contaminate the quiet recording. Use a known RMS and density.
    rng = np.random.default_rng(rate)
    x = rng.normal(0, .0001, pre)
    lead = np.r_[rng.normal(0, .02, rate // 3), x, rng.normal(0, .01, guard)]
    rec = np.r_[lead, sw.signal, np.zeros(rate // 2)]
    result = mc.process_takes([rec], sw)
    path = tmp_path / "measurement.json"
    mc.save_result(result, path)
    block, = json.loads(path.read_text())["takes"]["linear_ir"]
    p = block["pre_sweep_noise"]
    assert block["lag"] == len(lead)
    assert p["start"] == rate // 3 and p["count"] == pre
    assert p["segment"] == 2 * hop
    assert p["fade_in"] == sw.fade_in_samples and p["fade_out"] == sw.fade_out_samples
    assert p["n_fft"] == len(mc.deconvolve(rec, sw))
    w = np.hanning(2 * hop + 1)[:-1]
    chunks = x.reshape(8, hop)
    samples = np.stack([np.r_[a, b] for a, b in zip(chunks[:-1], chunks[1:])])
    spec = np.fft.rfft(w * (samples - samples.mean(axis=1, keepdims=True)))
    expected = (abs(spec)**2).mean(axis=0) / (rate * np.sum(w*w))
    expected[1:-1] *= 2
    np.testing.assert_allclose(_psd(p), expected, rtol=1.e-6)
    assert np.sum(_psd(p)) * rate / p["segment"] == pytest.approx(1e-8, rel=.04)
    assert max(map(len, p["psd_f32le"])) <= 1024


def test_pre_sweep_needs_live_samples_and_does_not_pad():
    sw = mc.default_sweep()
    x = np.random.default_rng(42).normal(0, 1.e-5, sw.fs)
    guard = 2400

    def noise(prefix):
        return mc._pre_sweep_noise(np.r_[prefix, np.zeros(guard)], len(prefix) + guard, sw)

    assert noise(x[:11999]) is None
    assert noise(np.zeros(sw.fs)) is None
    assert noise(np.full(sw.fs, .03)) is None
    assert noise(np.r_[x, np.zeros(1024)]) is None
    assert noise(np.r_[x, 1.]) is None
    assert noise(np.r_[x, np.nan]) is None
    assert noise(np.r_[np.zeros(1024), x[:12000]])["count"] == 12000
    assert noise(np.r_[x, np.zeros(1024), x[:20000]])["count"] == 18000
    assert noise(x)["psd_f32le"] == noise(np.r_[1., x])["psd_f32le"]


def test_noise_only_for_retained_impulses(monkeypatch):
    sw = mc.default_sweep()
    rec = np.pad(sw.signal, (sw.fs, sw.fs // 2))

    def unexpected(*args):
        pytest.fail("level probes should not compute a noise spectrum")

    monkeypatch.setattr(mc, "_pre_sweep_noise", unexpected)
    assert mc.analyze_take(rec, sw, mc.log_grid()).linear_ir is None
