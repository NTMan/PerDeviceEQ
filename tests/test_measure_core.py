"""Synthetic-loop tests for the measurement core (ROADMAP Task 3, incr. 1).

No audio hardware: the "room" is a known pde_audit biquad chain, the "mic" is
ideal. The loop must close within +-0.5 dB in 40 Hz - 16 kHz. If it does not,
fix the core, do not relax the tolerance: in synthetics there is no mic and
no room, only math.
"""
import json
import math

import numpy as np
import pytest

from perdeviceeq.pde_audit import (
    DEMO_PROFILE, apply_chain, chain_curve)
from perdeviceeq import measure_core as mc

FS = 48000
F_LO_CHECK, F_HI_CHECK = 40.0, 16000.0
TOL_DB = 0.5


@pytest.mark.parametrize("rate", [44100, 48000, 96000])
def test_zero_block_counts_only_consecutive_exact_zeros(rate):
    n = math.ceil(.002 * rate)
    x = np.random.default_rng(42).normal(0, 1e-8, 10 * n)
    x[:n - 1] = 0
    x[2*n:3*n] = 0
    x[2*n + 1] = 1e-20
    assert mc.sweep_zero_block(x, rate) is None
    x[4*n:5*n] = -0.
    x[6*n:] = 0
    assert mc.sweep_zero_block(x, rate) == (4*n, n)


def test_zero_block_skips_quantized_fade_and_keeps_looking():
    x = np.round(mc.default_sweep().signal * 300)
    assert np.all(x[:96] == 0)
    assert mc.sweep_zero_block(x, FS) is None
    x[12345:12345 + 1024] = 0
    assert mc.sweep_zero_block(x, FS) == (12345, 1024)
    assert mc.sweep_zero_block(np.zeros_like(x), FS) is None


@pytest.mark.parametrize("rate", [44100, 48000, 96000])
@pytest.mark.parametrize("duration", [156 / FS, 256 / FS, 512 / FS, 1024 / FS, 2048 / FS])
def test_gap_in_a_noisy_sweep_with_dc(rate, duration):
    x = mc.default_sweep(rate).signal.copy()
    start = int(.89 * rate)
    end = start + round(duration * rate)
    x[start:end] = 0
    x += .04 + np.random.default_rng(77).normal(0, .0005, len(x))
    score, pos = mc.sweep_gap_score(x, rate)
    assert score >= mc.SWEEP_GAP_DB
    assert start < pos < end


def test_sweep_gap_ignores_a_deep_acoustic_null():
    # Cascaded reflections, no missing samples. The null alone drops
    # more than 30 dB relative to the windows 24 ms either side.
    sw = mc.default_sweep()
    x = sw.signal
    for _ in range(4):
        x = .5 * (x + np.pad(x[:-24], (24, 0)))
    assert mc.sweep_gap_score(x, FS)[0] < mc.SWEEP_GAP_DB
    assert mc.sweep_jump(x, FS) is None
    assert mc.sweep_tone_gap(x, sw) is None
    assert mc.sweep_bass_jump(x, sw) is None


def test_short_gap_requires_the_tone_on_both_sides():
    # An attenuated recording of loud, clipped hum has short flat
    # spots even though the sweep continues uninterrupted.
    sw = mc.default_sweep()
    hum = 1.01 * np.sin(2 * np.pi * 50 * np.arange(sw.n_samples) / FS)
    x = .8 * np.clip(.01 * sw.signal + hum, -1, 1)
    assert mc.sweep_tone_gap(x, sw) is None


@pytest.mark.parametrize("rate", [44100, 48000, 96000])
def test_jump_ignores_normal_slopes_and_small_steps(rate):
    sw = mc.default_sweep(rate)
    x = sw.signal.copy()
    x[len(x) // 4:] += .003
    assert mc.sweep_jump(x, rate) is None
    assert mc.sweep_bass_jump(x, sw) is None


@pytest.mark.parametrize("rate", [44100, 48000, 96000])
def test_bass_jump_ignores_clipped_cycles_and_quantization(rate):
    sw = mc.default_sweep(rate)
    noise = np.random.default_rng(42).normal(0, .0001, sw.n_samples)
    for gain in (2.1, 10, 40):
        x = np.clip(gain * sw.signal, -1, 1)
        assert mc.sweep_bass_jump(x + noise, sw) is None
    assert mc.sweep_bass_jump(np.round(16 * sw.signal), sw) is None


def test_bass_jump_requires_enough_bass_to_compare():
    for start in (249.9, 500):
        sw = mc.generate_sweep(f_start=start)
        assert mc.sweep_bass_jump(sw.signal, sw) is None


@pytest.mark.parametrize("rate", [44100, 48000, 96000])
def test_bass_jump_distinguishes_a_single_bad_cycle_from_distortion(rate):
    # A narrow bend at each descending zero crossing in part of the
    # bass. Its neighbours fall outside the detector's local windows.
    sw = mc.generate_sweep(n_samples=round(rate * mc.DEFAULT_N / FS), fs=rate)
    t = np.arange(sw.n_samples) / rate
    hz = sw.f_start * np.exp(t / sw.sweep_rate_l)
    cycles = (hz - sw.f_start) * sw.sweep_rate_l
    strength = .1 * np.exp(-.5 * ((hz - 127) / 19)**2)
    bends = strength * np.exp(-.5 * ((cycles % 1 - .5) / .009)**2)
    assert mc.sweep_bass_jump(sw.signal + bends, sw) is None

    # Identical magnitude, wrong sign on just one cycle. Report that
    # cycle even though earlier bends also passed the local thresholds.
    turn = int(cycles[np.searchsorted(hz, 128)])
    bends[(cycles >= turn) & (cycles < turn + 1)] *= -1
    pos = mc.sweep_bass_jump(sw.signal + bends, sw)
    assert abs(pos - np.searchsorted(cycles, turn + .5)) <= round(.0001 * rate)


@pytest.fixture(scope="module")
def sweep():
    return mc.generate_sweep()          # 256k @ 48k, -6 dBFS, 20-20k


def band(freqs):
    return (freqs >= F_LO_CHECK) & (freqs <= F_HI_CHECK)


def synth_recording(sweep, bands, delay_s=1.0, tail_s=0.5, noise_sigma=1e-3,
                    seed=0, k2=0.0):
    """Sweep through a known chain (+ optional x + k2*x**2 distortion at the
    'speaker') into a recording with leading silence and additive noise."""
    y = apply_chain(sweep.signal, bands, sweep.fs) if bands \
        else sweep.signal.copy()
    if k2:
        y = y + k2 * y * y
    rec = np.concatenate([np.zeros(int(delay_s * sweep.fs)), y,
                          np.zeros(int(tail_s * sweep.fs))])
    rec += noise_sigma * np.random.default_rng(seed).standard_normal(len(rec))
    return rec


def raw_curve(result):
    return (np.asarray(result["data"]["freq_hz"]),
            np.asarray(result["data"]["mag_db_raw"], dtype=float))


# --- excitation ---------------------------------------------------------

def test_sweep_level_length_and_fades(sweep):
    assert sweep.n_samples == mc.DEFAULT_N
    assert np.max(np.abs(sweep.signal)) == pytest.approx(10 ** (-6 / 20),
                                                         rel=1e-4)
    assert abs(sweep.signal[0]) < 1e-6 and abs(sweep.signal[-1]) < 1e-3


def test_inverse_sweep_flattens_the_sweep(sweep):
    inv = mc.inverse_sweep(sweep)
    m = 2 * sweep.n_samples
    d = np.fft.irfft(np.fft.rfft(sweep.signal, m) * np.fft.rfft(inv, m), m)
    assert np.max(np.abs(d)) == pytest.approx(1.0, rel=1e-6)
    f = np.fft.rfftfreq(m, 1 / sweep.fs)
    sel = (f >= 100) & (f <= 10000)
    db = 20 * np.log10(np.abs(np.fft.rfft(d, m))[sel])
    db -= np.median(db)                 # peak-normalization offsets the level
    assert np.max(np.abs(db)) < 0.1     # mid-band flat within +-0.1 dB


# --- the loop -----------------------------------------------------------

@pytest.mark.parametrize("ch", ["FL", "FR"])
def test_loop_recovers_chain_curve(sweep, ch):
    bands = DEMO_PROFILE["channels"][ch]
    rec = synth_recording(sweep, bands, seed=1)
    result = mc.process_takes([rec], sweep)
    freqs, mag = raw_curve(result)
    sel = band(freqs)
    ref = chain_curve(bands, FS, freqs[sel])
    err = np.abs(mag[sel] - ref)
    assert err.max() <= TOL_DB, f"max err {err.max():.3f} dB"
    assert not result["warnings"]


def test_harmonic_distortion_is_windowed_out(sweep):
    bands = DEMO_PROFILE["channels"]["FL"]
    clean = mc.process_takes([synth_recording(sweep, bands, seed=2)], sweep)
    dirty = mc.process_takes(
        [synth_recording(sweep, bands, seed=2, k2=0.05)], sweep)
    freqs, mag_c = raw_curve(clean)
    _, mag_d = raw_curve(dirty)
    sel = band(freqs)
    ref = chain_curve(bands, FS, freqs[sel])
    assert np.abs(mag_d[sel] - ref).max() <= TOL_DB
    # Farina windowing: the curve must not move when distortion is added.
    assert np.abs(mag_d[sel] - mag_c[sel]).max() <= 0.2


def test_three_takes_with_delay_scatter_converge(sweep):
    bands = DEMO_PROFILE["channels"]["FR"]
    recs = [synth_recording(sweep, bands, delay_s=d, seed=s)
            for d, s in [(0.96, 3), (1.00, 4), (1.04, 5)]]   # +-40 ms
    result = mc.process_takes(recs, sweep)
    freqs, mag = raw_curve(result)
    sel = band(freqs)
    ref = chain_curve(bands, FS, freqs[sel])
    assert np.abs(mag[sel] - ref).max() <= TOL_DB
    spread = np.asarray(result["data"]["spread_db"], dtype=float)
    assert spread[sel].max() < 0.3      # magnitude-only averaging converged
    # 80 ms peak-to-peak delay jitter must trip the ROADMAP BT warning.
    assert result["takes"]["delay_jitter_ms"] == pytest.approx(80.0, abs=1.0)
    # the transport is unknown here (offline processing): the warning
    # stays cautious about a possible wireless link
    assert any("wireless" in w for w in result["warnings"])


def test_stable_delays_do_not_warn(sweep):
    bands = DEMO_PROFILE["channels"]["FL"]
    recs = [synth_recording(sweep, bands, seed=s) for s in (6, 7)]
    result = mc.process_takes(recs, sweep)
    assert result["takes"]["delay_jitter_ms"] <= 1.0
    assert mc.BT_JITTER_WARNING not in result["warnings"]


# --- SNR ----------------------------------------------------------------

def test_low_snr_warns(sweep):
    bands = DEMO_PROFILE["channels"]["FL"]
    y = apply_chain(sweep.signal, bands, FS)
    sigma = float(np.sqrt(np.mean(y ** 2))) * 10 ** (-20 / 20)
    rec = synth_recording(sweep, bands, noise_sigma=sigma, seed=8)
    result = mc.process_takes([rec], sweep)
    assert result["takes"]["snr_min_db"] == pytest.approx(20.0, abs=3.0)
    assert any(w.startswith("low SNR") for w in result["warnings"])


def test_clean_loop_snr_is_sane(sweep):
    rec = synth_recording(sweep, DEMO_PROFILE["channels"]["FL"], seed=9)
    result = mc.process_takes([rec], sweep)
    assert result["takes"]["snr_min_db"] > mc.SNR_WARN_DB


def test_dc_and_drift_are_not_noise(sweep):
    """A capture parked off zero must not read as a noisy one.

    613 LSB of DC is -34.6 dBFS; counted broadband it swamps a floor
    that sits below -80 dBFS in the measured band.
    """
    bands = DEMO_PROFILE["channels"]["FL"]
    rec = synth_recording(sweep, bands, seed=10)
    clean = mc.process_takes([rec], sweep)["takes"]["snr_min_db"]
    t = np.arange(len(rec)) / FS
    stained = rec + 613 / 32768 + 3e-3 * np.sin(2 * np.pi * 1.5 * t)
    got = mc.process_takes([stained], sweep)["takes"]["snr_min_db"]
    assert got == pytest.approx(clean, abs=1.0)


@pytest.mark.parametrize("rate,padding", [(44100, 512), (48000, 1024), (96000, 256)])
def test_snr_ignores_startup_padding_before_a_mic_offset(rate, padding):
    sw = mc.default_sweep(rate)
    rng = np.random.default_rng(42)
    # M62 starts with digital zeros, then the live input sits off zero.
    lead = rng.normal(.038, .0002, 2 * rate)
    rec = np.r_[lead, sw.signal + .038]
    ref = mc.estimate_snr(rec, len(lead), sw)
    padded = np.pad(rec, (padding, 0))
    got = mc.estimate_snr(padded, padding + len(lead), sw)
    assert got == pytest.approx(ref)
    np.testing.assert_array_equal(padded, np.pad(rec, (padding, 0)))


def test_snr_keeps_early_noise_even_before_an_internal_gap(sweep):
    lead = np.random.default_rng(2).normal(0, .0001, 2 * FS)
    lead[FS // 2:FS // 2 + 1024] = 0
    lead[FS // 4:FS // 4 + 128] += .2
    rec = np.r_[np.zeros(1024), lead, sweep.signal]
    _, _, noise = mc.estimate_snr(rec, 1024 + len(lead), sweep)
    live = lead[:-int(mc.NOISE_GUARD_MS * FS / 1000)]
    assert noise == pytest.approx(20 * math.log10(mc.band_rms(live, FS)))


def test_snr_requires_enough_background_after_padding_and_guard(sweep):
    x = np.random.default_rng(3).normal(0, .0001, FS // 10)

    def estimate(live):
        lead = np.r_[np.zeros(1024), live, np.ones(FS // 20)]
        return mc.estimate_snr(np.r_[lead, sweep.signal], len(lead), sweep)

    assert estimate(x[:-1]) == (None, None, None)
    assert estimate(x)[2] == pytest.approx(20 * math.log10(mc.band_rms(x, FS)))
    # A digitally silent loopback has no transition to a live input.
    assert estimate(np.zeros_like(x))[0] == math.inf


# --- mic calibration ------------------------------------------------------

def test_earthworks_ecf(tmp_path):
    cal = tmp_path / "mic.txt"
    cal.write_text('"Transfer Function Mag - dB volts/volts (0.10 oct)(eq)(eq:aux)"\n'
                   '      "Hz"      "Data"\n'
                   '  10.000,  0.0603111\n'
                   '  765.414,  0.0603111\n'
                   '  1000.000,  invalid\n'
                   '  6123.311,  -0.4886729\n'
                   '  12246.620,0.2471961\n')
    fr, db = mc.load_mic_cal(cal)
    assert list(fr) == [10, 765.414, 6123.311, 12246.62]
    corrected = mc.apply_mic_cal([80, 6123.311, 12246.62], np.zeros(3), fr, db)
    assert corrected == pytest.approx([-0.0603111, 0.4886729, -0.2471961])


def test_mic_cal_parse_and_apply(sweep, tmp_path):
    cal = tmp_path / "umik.txt"
    cal.write_text('"Sens Factor =-.6383dB, SERNO: 7000000"\n'
                   "* comment line\n"
                   "20 0.0\n"
                   "1000 1.0 45.0\n"      # optional phase column
                   "20000 3.0\n")
    fr, db = mc.load_mic_cal(str(cal))
    assert list(fr) == [20.0, 1000.0, 20000.0]
    rec = synth_recording(sweep, [], seed=10)      # flat chain
    result = mc.process_takes([rec], sweep, cal=str(cal))
    freqs, mag = raw_curve(result)
    for f, expect in [(1000.0, -1.0), (100.0, -0.411)]:
        i = int(np.argmin(np.abs(freqs - f)))
        assert mag[i] == pytest.approx(expect, abs=0.1)
    assert result["cal_file"] == str(cal)


# --- result schema ----------------------------------------------------------

def test_result_schema_carries_increment2_stubs(sweep, tmp_path):
    rec = synth_recording(sweep, [], seed=11)
    result = mc.process_takes([rec], sweep, device="bt_sink.node.name")
    out = tmp_path / "m.json"
    mc.save_result(result, out)
    r = json.loads(out.read_text())
    assert r["schema"] == mc.SCHEMA and r["schema_version"] == 1
    assert r["device"] == "bt_sink.node.name"
    assert r["eq_profile_state"] == {"profile": None, "bypass": None}
    assert r["levels"]["sweep_level_dbfs"] == -6.0
    assert set(r["levels"]) == {"sink_volume", "stream_volume",
                                "sweep_level_dbfs"}
    assert r["path_clean"] == {"verified": None, "unknown_nodes": []}
    assert r["foreign_streams"] == []
    n = len(r["data"]["freq_hz"])
    assert n == len(r["data"]["mag_db_raw"]) == len(
        r["data"]["mag_db_smoothed"])
    assert r["data"]["spread_db"] is None          # single take
    assert r["takes"]["count"] == 1


def test_jitter_warning_gated_by_transport(sweep):
    """Start-time jitter between takes is pw-play spawn timing on a
    wired sink (each take aligns on its own impulse); the wireless
    wording must fire only for a bluez sink, stay cautious when the
    transport is unknown, and stay silent on known-wired."""
    bands = DEMO_PROFILE["channels"]["FL"]
    recs = [synth_recording(sweep, bands, delay_s=1.0, seed=1),
            synth_recording(sweep, bands, delay_s=1.02, seed=2)]

    def jitter_warns(r):
        return [w for w in r["warnings"] if "jitter" in w
                or "wireless" in w]

    bt = mc.process_takes(recs, sweep, sink_api="bluez5")
    assert bt["takes"]["delay_jitter_ms"] > mc.JITTER_WARN_MS
    assert any("wireless" in w for w in jitter_warns(bt))
    assert bt["sink_api"] == "bluez5"

    unknown = mc.process_takes(recs, sweep)
    assert any("wireless" in w for w in jitter_warns(unknown))

    wired = mc.process_takes(recs, sweep, sink_api="alsa")
    assert jitter_warns(wired) == []
    assert wired["sink_api"] == "alsa"


def test_the_sweep_confesses_known_harmonics():
    """The Farina confession, judged against analytic truth: a
    memoryless nonlinearity y = x + a*x^2 + b*x^3 on the house
    sweep must read back as H2 = 20log10(a*A/2) and
    H3 = 20log10(b*A^2/4) re the fundamental (A is the sweep
    amplitude), flat with frequency; a linear pass must read
    silence. The images sit in every take already -- this pins
    that the math finally reads them."""
    fs = 48000
    sweep = mc.generate_sweep(n_samples=2 * fs, fs=fs,
                              f_start=20.0, f_end=20000.0)
    a, b = 0.02, 0.04
    x = sweep.signal
    lead = np.zeros(fs // 2)
    y = np.concatenate([lead, x + a * x * x + b * x ** 3,
                        np.zeros(fs // 2)])
    freqs = mc.log_grid(50.0, 8000.0, 48)
    t = mc.analyze_take(y, sweep, freqs)
    A = 10.0 ** (sweep.level_dbfs / 20.0)
    exp2 = 20.0 * math.log10(a * A / 2.0)
    exp3 = 20.0 * math.log10(b * A * A / 4.0)
    band = (freqs >= 100.0) & (freqs <= 4000.0)
    h2 = np.asarray(t.h2_db, float)[band]
    h3 = np.asarray(t.h3_db, float)[band]
    assert np.all(np.isfinite(h2)) and np.all(np.isfinite(h3))
    assert abs(float(np.median(h2)) - exp2) < 0.7, (
        float(np.median(h2)), exp2)
    assert abs(float(np.median(h3)) - exp3) < 0.7, (
        float(np.median(h3)), exp3)
    assert float(np.max(np.abs(h2 - exp2))) < 1.5
    thd = np.asarray(t.thd_db, float)[band]
    ref = 10.0 * np.log10(10 ** (exp2 / 10.0)
                          + 10 ** (exp3 / 10.0))
    assert abs(float(np.median(thd)) - ref) < 0.8

    lin = np.concatenate([lead, x, np.zeros(fs // 2)])
    tl = mc.analyze_take(lin, sweep, freqs)
    h2l = np.asarray(tl.h2_db, float)[band]
    assert float(np.median(h2l)) < -70.0


def test_the_noise_floor_rides_the_confession():
    """The gray line law: a clean sweep in noise must read THD
    hugging its own floor (both are the same noise, measured
    the same way), and a truly distorted sweep must stand far
    above it. The field corpse: a quiet run whose mid-band THD
    stopped following the drive because it had landed on this
    floor, invisibly."""
    fs = 48000
    sweep = mc.generate_sweep(n_samples=2 * fs, fs=fs,
                              f_start=20.0, f_end=20000.0)
    rng = np.random.default_rng(11)
    x = sweep.signal
    # a realistic second of pre-silence: the session's own
    # pre_silence is 1.0 s, and the quiet land BEFORE the
    # earliest harmonic image is where the floor is read
    lead = np.zeros(fs)
    freqs = mc.log_grid(50.0, 8000.0, 48)
    band = (freqs >= 100.0) & (freqs <= 4000.0)

    lin = np.concatenate([lead, x, np.zeros(fs // 2)])
    lin = lin + rng.normal(0.0, 10 ** (-70.0 / 20.0),
                           len(lin))
    tl = mc.analyze_take(lin, sweep, freqs)
    thd = np.asarray(tl.thd_db, float)[band]
    nfl = np.asarray(tl.thd_noise_db, float)[band]
    assert np.all(np.isfinite(nfl))
    assert abs(float(np.median(thd - nfl))) < 4.0

    a, b = 0.02, 0.04
    y = np.concatenate([lead, x + a * x * x + b * x ** 3,
                        np.zeros(fs // 2)])
    y = y + rng.normal(0.0, 10 ** (-70.0 / 20.0), len(y))
    td = mc.analyze_take(y, sweep, freqs)
    gap = (np.asarray(td.thd_db, float)
           - np.asarray(td.thd_noise_db, float))[band]
    assert float(np.median(gap)) > 15.0


# --- the high-order group -------------------------------------------

def test_high_orders_are_read_as_one_group_against_their_own_noise():
    """HIS THREE RIGS settled this. Harmonics above the fifth cannot
    be separated from each other in a room -- image k sits L*ln(k)
    before the linear IR, so neighbours crowd as L/k while the room's
    tail runs for hundreds of milliseconds -- and they do not need to
    be. Read as one stretch, nothing but multiples of the tone can
    land there.

    A rig that adds no high orders reads its own noise floor, so the
    margin is about zero. That zero is the line, and it comes from
    the measurement rather than from anyone's collection."""
    sw = mc.generate_sweep(mc.DEFAULT_N, 48000, 20.0, 20000.0)
    freqs = mc.log_grid()
    rng = np.random.default_rng(21)
    pre = np.zeros(int(1.5 * sw.fs))
    post = np.zeros(int(0.8 * sw.fs))
    rec = np.concatenate([pre, sw.signal, post])
    rec = rec + rng.normal(0, 1e-5, rec.size)
    got = mc.analyze_take(rec, sw, freqs)
    assert got.hohd_db is not None and got.hohd_floor_db is not None
    a = np.asarray(got.hohd_db, float)
    b = np.asarray(got.hohd_floor_db, float)
    ok = np.isfinite(a) & np.isfinite(b)
    assert ok.any()
    assert abs(float(np.median(a[ok] - b[ok]))) < 8.0


def test_a_rig_full_of_high_orders_clears_that_floor():
    """And one that buzzes stands well clear of it. Twelve harmonics
    from the 8th up, which is what a rub or a vent puts out and what
    an honest motor nonlinearity does not."""
    sw = mc.generate_sweep(mc.DEFAULT_N, 48000, 20.0, 20000.0)
    freqs = mc.log_grid()
    rng = np.random.default_rng(22)
    t = np.arange(sw.n_samples) / sw.fs
    ph = (2 * np.pi * sw.f_start * sw.sweep_rate_l
          * (np.exp(t / sw.sweep_rate_l) - 1))
    dirty = sw.signal.copy()
    for k in range(8, 20):
        dirty = dirty + 0.02 * np.sin(k * ph)
    pre = np.zeros(int(1.5 * sw.fs))
    post = np.zeros(int(0.8 * sw.fs))
    rec = np.concatenate([pre, dirty, post])
    rec = rec + rng.normal(0, 1e-5, rec.size)
    got = mc.analyze_take(rec, sw, freqs)
    a = np.asarray(got.hohd_db, float)
    b = np.asarray(got.hohd_floor_db, float)
    ok = np.isfinite(a) & np.isfinite(b)
    assert float(np.median(a[ok] - b[ok])) > 20.0


def test_the_high_order_reading_has_a_top_drive():
    """Read against the music where the rubbish LANDS -- eighteen
    times the drive -- the quantity dies above the bass: a 600 Hz
    drive puts that band at 11 kHz, where a loudspeaker in a room has
    almost nothing, so the divisor collapses and the reading soars on
    emptiness. His iLoud read +19 dB at 613 Hz while the capture
    holds -60 there.

    The bound is from his collection rather than from physics, and
    the point of this court is that it stays written down."""
    assert mc.HOHD_TOP_DRIVE_HZ == 150.0
    k = math.sqrt(mc.HOHD_ORDERS[0] * mc.HOHD_ORDERS[1])
    # at the bound the rubbish still lands inside hearing
    assert mc.HOHD_TOP_DRIVE_HZ * k < 20000.0


def test_the_sweep_and_its_lead_come_from_one_place():
    """Three places played sweeps: the session, the hunt and the
    ladder. The session read its length from config while the other
    two carried a literal 262144, written when the sweep WAS that
    long and never revisited when it was halved.

    The cost was not the wasted seconds. A ladder's captures could not
    be read for the high-order group at all: its one second of lead
    falls short of the 2.92 s its own long sweep demanded, so the
    field found the drift only when the two measurements were asked to
    agree."""
    sw = mc.default_sweep()
    assert sw.n_samples == mc.DEFAULT_N
    # the lead covers the highest order the group tracks
    need = sw.sweep_rate_l * math.log(mc.HOHD_ORDERS[1])
    assert mc.DEFAULT_PRE_SILENCE >= need


@pytest.mark.parametrize("options,lead,tail", [
    ([], mc.DEFAULT_PRE_SILENCE, mc.DEFAULT_POST_SILENCE),
    (["--pre-silence", "2", "--post-silence", "1"], 2., 1.),
])
def test_command_line_sweeps_share_the_session_padding(
        tmp_path, monkeypatch, options, lead, tail):
    from tools import measure_run

    wav = tmp_path / "sweep.wav"
    mc.main(["gen", str(wav)] + options)
    sidecar = json.loads((tmp_path / "sweep.wav.json").read_text())
    assert (sidecar["pre_silence_s"], sidecar["post_silence_s"]) == (lead, tail)

    monkeypatch.setattr(measure_run, "measure",
                        lambda a: (a.pre_silence, a.post_silence))
    assert measure_run.main(["--sink", "s", "--source", "m"] + options) == (
        lead, tail)


def test_the_standalone_tracker_follows_the_measurement_sweep():
    """tools/sweep_track.py stays free of imports so it can be dropped
    on a machine with nothing installed, which means its copy of the
    sweep length has to be kept in step by hand -- and it was not: it
    read 262144 for weeks after the measurement halved to 131072, so
    it walked a trajectory for a sweep that was never played.

    This court is the thing that would have caught that."""
    import os
    import re
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    src = open(os.path.join(here, "tools", "sweep_track.py")).read()
    n = int(re.search(r"^N_SWEEP = (\d+)", src, re.M).group(1))
    assert n == mc.DEFAULT_N


@pytest.mark.parametrize("rate", [44100, 48000, 96000])
def test_keep_the_untapered_impulse_of_each_take(rate, tmp_path):
    sw = mc.generate_sweep(fs=rate, fade_in_ms=12., fade_out_ms=6.)
    # A quiet, inverted echo in the final taper must survive storage.
    echo = round(.331 * rate)
    delay = 12345
    rec = np.pad(sw.signal, (delay, rate // 2))
    rec[delay + echo:delay + echo + sw.n_samples] -= sw.signal * 2e-5
    later = np.pad(rec, (113, 0))
    result = mc.process_takes([rec, later], sw, cal=([20, 20000], [7, 7]))
    path = tmp_path / "result.json"
    mc.save_result(result, path)
    result = json.loads(path.read_text())
    assert result["sweep"]["fade_in_samples"] == round(.012 * rate)
    assert result["sweep"]["fade_out_samples"] == round(.006 * rate)
    a, b = result["takes"]["linear_ir"]
    assert a["lag"] == delay and b["lag"] == delay + 113
    assert a["fs"] == rate and a["reg"] == 1e-8
    zero = 2 * round(.01 * rate)
    assert a["zero"] == b["zero"] == zero
    assert a["count"] == zero + round(.350 * rate)
    assert max(map(len, a["f32le"])) <= 1024
    raw = mc.deconvolve(rec, sw)
    samples = mc.linear_ir_samples(a)
    expected = raw[delay - zero:delay + round(.350 * rate)]
    np.testing.assert_array_equal(samples, expected.astype("f4"))
    # At higher sample rates a 20 kHz sweep spreads both peaks.
    assert samples[zero + echo] / samples[zero] < -1.5e-5
    windowed, _ = mc.extract_linear_ir(samples.astype(float), rate,
                                       peak_index=zero)
    recovered = mc.ir_to_magnitude(windowed, rate, mc.log_grid())
    baseline = mc.analyze_take(rec, sw, mc.log_grid())
    np.testing.assert_allclose(recovered, baseline.mag_db, atol=.0001)
    assert baseline.linear_ir is None  # level search and map steps
    assert mc.linear_ir_samples(dict(a, f32le=a["f32le"][:-1])) is None
    assert mc.linear_ir_samples(dict(a, f32le=["!"])) is None
    assert mc.linear_ir_samples(dict(a, zero=a["count"])) is None
    assert mc.linear_ir_samples(dict(a, zero=.5)) is None
    assert mc.linear_ir_samples(dict(a, fs=0)) is None
    assert mc.linear_ir_samples(None) is None


def test_impulse_only_keeps_lags_covered_by_the_recording(sweep):
    rec = np.pad(sweep.signal, (57, 123))
    opts = dict(keep_ir=True, pre_taper_ms=6., pre_flat_ms=2., post_ms=90.)
    t = mc.analyze_take(rec, sweep, mc.log_grid(), **opts)
    block = t.linear_ir
    assert (block["pre"], block["post"], block["taper"]) == (384, 4320, 288)
    assert block["zero"] == 57
    expected = mc.deconvolve(rec, sweep)[:57 + 123 + 1]
    np.testing.assert_array_equal(mc.linear_ir_samples(block), expected.astype("f4"))
    short = mc.analyze_take(rec[:-124], sweep, mc.log_grid(), peak_index=57,
                            **opts)
    assert short.linear_ir is None
