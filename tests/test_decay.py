"""Known signals for spectral decay, independent of GTK and PipeWire."""
import csv
import json

import numpy as np
import pytest

import decay as cli
from perdeviceeq import decay, measure_core as mc


def _block(rate=48000, echo_ms=None, ringing=False, noise=0.):
    pre, post = round(.02 * rate), round(.35 * rate)
    x = np.zeros(pre + post)
    x[pre] = 1.
    if echo_ms is not None:
        x[pre + round(echo_ms * rate / 1000)] = .25
    if ringing:
        t = np.arange(post) / rate
        x[pre:] = np.exp(-t / .010) * np.cos(2 * np.pi * 1000 * t)
    if noise:
        x += np.random.default_rng(42).normal(0, noise, len(x))
    sweep = mc.default_sweep(rate)
    return mc._save_linear_ir(x, pre, sweep, len(x) + sweep.n_samples,
                              (pre, post, pre // 2), 1e-8)


@pytest.mark.parametrize("rate", [44100, 48000, 96000])
def test_one_impulse_tracks_the_gate_and_the_sample_clock(rate):
    times, _, mag = decay.slices(_block(rate), [0, .5, 1, 3])
    np.testing.assert_allclose(times * rate / 1000, np.rint(times * rate / 1000))
    np.testing.assert_allclose(mag[0], 1.)
    np.testing.assert_allclose(mag[1], .5, atol=.02)
    assert not mag[2:].any()
    # Increasing the rise alone can make an ideal impulse look longer.
    assert decay.slices(_block(rate), [0, 1], 2.)[2][1].min() > .48


def test_echo_stays_until_the_gate_passes_it():
    _, _, mag = decay.slices(_block(echo_ms=12), [0, 2, 12, 12.5, 13])
    np.testing.assert_allclose(mag[1:3], .25)
    np.testing.assert_allclose(mag[3], .125)
    assert not mag[4].any()


def test_exponential_ring_loses_one_neper_in_ten_ms():
    _, f, mag = decay.slices(_block(ringing=True), [0, 2, 12, 22])
    db = decay.relative_db(mag)
    np.testing.assert_allclose(np.diff(db[1:, np.argmin(abs(f - 1000))]),
                               -20 * np.log10(np.e), atol=.001)


def test_tail_noise_is_visible_and_a_reference_null_is_unknown():
    _, _, mag = decay.slices(_block(noise=1e-5), [0, 2, 25])
    db = decay.relative_db(mag)
    assert -65 < np.median(db[2]) < -50
    assert np.isnan(decay.relative_db(np.array([[0., 1.], [1., .5]]))[:, 0]).all()


def test_missing_samples_do_not_turn_into_decay():
    b = _block()
    for block in (None, dict(b, post=b["post"] + 1), dict(b, zero=0),
                  dict(b, f32le=["!"])):
        with pytest.raises(ValueError):
            decay.slices(block, [0, 1])
    for times in ([1], [0, -1], [0, .001], [0, np.nan], [0, 280], [0, 350]):
        with pytest.raises(ValueError):
            decay.slices(b, times)


@pytest.mark.parametrize("rate", [44100, 48000, 96000])
def test_decay_bands_follow_the_gate_on_the_recorded_clock(rate):
    times, hz, db = decay.bands(_block(rate), 20, 20000)
    assert db.shape == (len(times), len(hz)) and len(hz) == 169
    np.testing.assert_allclose(hz[[0, -1]], [125, 16000])
    assert np.all(np.diff(times) > 0) and abs(times[-1] - 4) <= 500 / rate
    np.testing.assert_allclose(times * rate / 1000, np.rint(times * rate / 1000))
    np.testing.assert_allclose(db[0], 0.)
    np.testing.assert_allclose(db[np.argmin(abs(times - .5))], -6.02, atol=.4)
    np.testing.assert_allclose(db[-1], -240.)


def test_decay_averages_power_before_normalising_within_sweep():
    block = _block(echo_ms=12)
    times, hz, db = decay.bands(block, 900, 1100, end_ms=250)
    assert times[-1] == pytest.approx(250)
    assert 900 <= hz[0] / 2**(1/24) and hz[-1] * 2**(1/24) <= 1100
    # The delayed copy combs the reference. Averaging relative dB
    # across bins instead would give a different result.
    _, freq, mag = decay.slices(block, [0, times[1]])
    select = (freq >= 1000 / 2**(1/24)) & (freq < 1000 * 2**(1/24))
    power = np.mean(mag[:, select]**2, axis=1)
    index, = np.flatnonzero(hz == 1000)
    assert db[1, index] == pytest.approx(10 * np.log10(power[1] / power[0]))


def test_decay_bands_require_real_bins_and_valid_time_ranges():
    block = _block()
    for lo, hi in [(None, 20000), (1000, 1001), (500, 300), (20, np.inf)]:
        with pytest.raises(ValueError):
            decay.bands(block, lo, hi)
    for rise, end in [(21, 2), (np.nan, 2), (1, 0), (1, 350)]:
        with pytest.raises(ValueError):
            decay.bands(block, 20, 20000, rise, end)


def test_cli_selects_only_counted_takes_and_stays_inside_the_sweep(tmp_path, capsys):
    profile = tmp_path / "source.json"
    good = dict(id="good", session="s", channel="FL", peak_dbfs=-12,
                mag_db_uncal=[0.] * 958, snr_db=60., clipped=0)
    sweep = dict(fs=48000, f_start=100, f_end=200)
    block = _block()
    takes = [dict(good, linear_ir=block), dict(good, id="old"),
             dict(good, id="bad", clipped=2, linear_ir=block)]
    profile.write_text(json.dumps({"measurement": {
        "sessions": {"s": {"sweep": sweep}}, "takes": takes}}))
    path = str(profile)
    assert cli.main([path]) == 0
    assert capsys.readouterr().out.splitlines() == ["good FL IR", "old FL no IR"]
    for key in ["old", "bad", "unknown"]:
        with pytest.raises(SystemExit):
            cli.main([path, "--take", key])
    assert cli.main([path, "--take", "good", "--steps", "2"]) == 0
    rows = list(csv.reader(capsys.readouterr().out.splitlines()))
    assert 100 <= float(rows[0][1]) < float(rows[0][-1]) <= 200
    assert [float(r[0]) for r in rows[1:]] == [0, .25, .5]
    assert all(float(v) == 0 for v in rows[1][1:])


def test_cli_refuses_a_mismatched_clock(tmp_path, capsys):
    profile = tmp_path / "source.json"
    sweep = dict(fs=44100, f_start=20, f_end=20000)
    take = dict(id="x", session="s", channel="FR", peak_dbfs=-9,
                mag_db_uncal=[0.] * 958, snr_db=50., clipped=0, linear_ir=_block())
    profile.write_text(json.dumps({"measurement": {
        "sessions": {"s": {"sweep": sweep}}, "takes": [take]}}))
    with pytest.raises(SystemExit):
        cli.main([str(profile), "--take", "x"])
    out, err = capsys.readouterr()
    assert not out and "rates differ" in err
