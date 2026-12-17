"""Measure sweeps with no audio server or physical load."""
from types import SimpleNamespace

import numpy as np
import pytest
from scipy import signal

from perdeviceeq import level_run as lr, sweep_io as io


def guard(maximum=.25, stopped=lambda: False):
    return io.SweepLimit(maximum, "sink", "FL", stopped)


@pytest.mark.parametrize("value", [0., -.2, 1.01, np.inf, np.nan])
def test_bad_limit_or_request_refused(value):
    with pytest.raises(io.RefusalError):
        guard(value)
    with pytest.raises(io.RefusalError):
        guard().check(value)


def test_wrong_level_or_route_never_reaches_play(monkeypatch):
    cap = SimpleNamespace(stop=lambda: None)
    monkeypatch.setattr(io, "CaptureStream", lambda *a: cap)
    monkeypatch.setattr(io, "CAPTURE_LEAD_S", 0)
    sink = {"id": 9, "type": "PipeWire:Interface:Node",
            "info": {"props": {"node.name": "sink", "media.class": "Audio/Sink",
                               "audio.position": ["FL", "FR"]},
                     "params": {"Props": [{}]}}}
    props = sink["info"]["params"]["Props"][0]
    monkeypatch.setattr(io, "_snapshot", lambda **kw:
                        io.pw_backend.PipeWireSnapshot([sink], "sink"))
    calls = []

    def play(*a, **k):
        calls.append(k["channel_map"])
        raise io.MeasureCancelled()

    monkeypatch.setattr(io.pw_backend, "backend", lambda: SimpleNamespace(play=play))

    def try_play(limit, level=.15, port="FL"):
        io.run_take(sink, {"id": 10}, "none", 1, 1, 48000, False,
                    cancel=limit, channel_map=port, limit=limit, level=level)

    for values in ([], [.15**3], [.15**3, .88**3], [np.nan, .15**3], [.88**3]*2):
        props["channelVolumes"] = values
        with pytest.raises(io.RefusalError):
            try_play(guard())
    props["channelVolumes"] = [.251**3] * 2
    with pytest.raises(io.RefusalError):
        try_play(guard(), .25)
    props["channelVolumes"] = [.15**3] * 2
    with pytest.raises(io.RefusalError):
        try_play(guard(), port="FR")
    with pytest.raises(io.MeasureCancelled):
        try_play(guard(stopped=lambda: True))
    assert not calls
    with pytest.raises(io.MeasureCancelled):
        try_play(guard())
    assert calls == ["FL"]
    monkeypatch.setattr(io.pw_backend, "device_key", lambda *a: "sink#other")
    with pytest.raises(io.RefusalError):
        try_play(guard())
    assert calls == ["FL"]


@pytest.fixture
def rig(monkeypatch):
    state = SimpleNamespace(levels=[], stops=0, capture=None, stopped=False)

    def end():
        state.stops += 1

    def begin(name, volume, mute_others):
        state.levels.append(volume)

    def read(*a, **kw):
        assert kw["cancel"] is kw["limit"] and kw["level"] == state.levels[-1]
        if state.capture is not None:
            return state.capture()[:, None], None
        return np.pad(lr.mc.default_sweep().signal * .01, (48000, 48000))[:, None], None

    back = SimpleNamespace(moratorium_begin=begin, moratorium_end=end)
    monkeypatch.setattr(lr.pw_backend, "backend", lambda: back)
    monkeypatch.setattr(lr, "write_sweep_files", lambda *a: "unused")
    monkeypatch.setattr(lr, "run_take", read)
    return state


@pytest.mark.parametrize("maximum, levels", [(.08, [.08]), (.25, [.15, .25])])
def test_quiet_signal_never_promotes_a_failed_search(rig, maximum, levels):
    with pytest.raises(io.RefusalError, match="within the Sweep Limit"):
        lr.hunt("sink", {}, 1, limit=guard(maximum))
    assert rig.levels == levels and rig.stops == len(levels)


@pytest.mark.parametrize("maximum", [1., .35])
def test_search_keeps_moving_inside_the_peak_window(rig, maximum):
    # A room sweep can clear the -11 dBFS threshold while still short
    # of SNR. At -10.57 dBFS aiming for -10.5 moves the knob by less
    # than 0.1 percentage point and used to abort the search.
    x = np.pad(lr.mc.default_sweep().signal, (48000, 48000))
    noise = np.random.default_rng(42).normal(0, .008, x.size)
    noisy = x + noise
    noisy /= np.max(np.abs(noisy))
    captures = [noisy * 10 ** (p / 20) for p in (-29.93, -12.967, -10.57)]
    captures.append(.75 * x + .02 * x**2 + .01 * noise)  # measurable H2
    rig.capture = iter(captures).__next__
    volume, probes = lr.hunt("sink", {}, 1, limit=guard(maximum))
    assert [p.verdict for p in probes] == ["quiet"] * 3 + ["ok"]
    third = .30 * 10 ** ((12.967 - 10.5) / 60)
    fourth = min(third * lr.AUTO_RAMP_NEAR, maximum)
    assert rig.levels == pytest.approx([.15, .30, third, fourth])
    assert volume == pytest.approx(fourth)


def test_replay_does_not_blame_the_limit_at_the_input_ceiling(rig):
    old = [{"level": .461, "peak_dbfs": -2.014, "snr_db": 39.9}]
    with pytest.raises(io.RefusalError, match="No usable level near") as error:
        lr.hunt("sink", {}, 1, replay=old, limit=guard(1.))
    assert "Sweep Limit" not in str(error.value)
    assert "-2.01 dBFS" in str(error.value) and "39.90 dB" in str(error.value)
    assert not rig.levels


def test_room_noise_cannot_drive_the_search_up(rig):
    rng = np.random.default_rng(20261208)
    rig.capture = lambda: rng.normal(0, .00035, 48000 * 6)
    with pytest.raises(io.RefusalError, match="background noise"):
        lr.hunt("sink", {}, 1, limit=guard(.8))
    assert rig.levels == [.15] and rig.stops == 1


def _burst():
    # The rise test alone sees about +25 dB over the lead-in.
    sw = lr.mc.default_sweep()
    rng = np.random.default_rng(0)
    x = rng.normal(0, .0001, 6 * sw.fs)
    x[2*sw.fs:2*sw.fs + sw.n_samples] += .002 * rng.normal(size=sw.n_samples)
    return x


def test_a_loud_burst_does_not_count_as_a_probe(rig):
    rig.capture = _burst
    probes = []
    with pytest.raises(io.RefusalError, match="identify the sweep"):
        lr.hunt("sink", {}, 1, limit=guard(.8), on_probe=probes.append)
    assert not probes and rig.levels == [.15] and rig.stops == 1


def test_scatter_repeat_must_also_contain_the_sweep(rig):
    rec = np.pad(lr.mc.default_sweep().signal * .01, (48000, 48000))
    rig.capture = iter([rec, _burst()]).__next__
    with pytest.raises(io.RefusalError, match="identify the sweep"):
        lr.headroom_map("sink", {}, 1, .1, limit=guard(.25))
    assert rig.levels == [.1, .1] and rig.stops == 2


@pytest.mark.parametrize("at", [1, 2])
def test_clipped_base_never_becomes_a_reference(rig, at):
    x = np.pad(lr.mc.default_sweep().signal, (48000, 48000))
    rig.capture = iter([x * .01] * (at - 1) + [np.clip(x * 2.1, -1, 1)]).__next__
    rows = []
    with pytest.raises(io.RefusalError, match="clipped"):
        lr.headroom_map("sink", {}, 1, .1, limit=guard(), on_step=rows.append)
    assert not rows and rig.levels == [.1] * at and rig.stops == at


def test_flat_topped_sweep_is_reported_as_clipping(rig):
    x = np.pad(lr.mc.default_sweep().signal, (48000, 48000))
    rig.capture = lambda: np.clip(x * 3, -1, 1)
    with pytest.raises(io.RefusalError, match="recording clipped"):
        lr.headroom_map("sink", {}, 1, .1, limit=guard())
    assert rig.levels == [.1] and rig.stops == 1


def test_louder_repeat_consumes_capture_headroom(rig):
    x = np.pad(lr.mc.default_sweep().signal, (48000, 48000))
    rig.capture = iter([x * .01, x * 1.9]).__next__
    rows = lr.headroom_map("sink", {}, 1, .1, limit=guard())
    assert rig.levels == [.1, .1] and rig.stops == 2
    assert rows[-1]["stopped_by"] == "capture"
    assert rows[0]["peak_dbfs"] == pytest.approx(-.42, abs=.01)


def test_bass_burst_clipping_a_rung_preserves_only_clean_steps(rig):
    # Hane FL step 8. The tone stays in sync while a low-frequency
    # transient pushes its peaks into clipping.
    sweep = lr.mc.default_sweep()
    base = np.pad(.29 * sweep.signal, (96000, 24000))
    clean = [base * 10 ** (db / 20) for db in (0, 0, 6, 12)]
    bad = base * 10 ** (14 / 20)
    start = 96000 + round(1.9 * sweep.fs)
    t = np.arange(round(.12 * sweep.fs)) / sweep.fs
    bad[start:start + len(t)] += .65 * np.hanning(len(t)) * np.sin(2 * np.pi * 40 * t)
    np.clip(bad, -1, 1, out=bad)
    rig.capture = iter([*clean, bad]).__next__
    steps, published = [], []
    with pytest.raises(lr.MapInterrupted, match=r"clipped 1\.9.*3\.9.*recording") as caught:
        lr.headroom_map("sink", {}, 1, .1866, limit=guard(.7),
                        gain_of=lambda: [.1, "analog"],
                        set_gain=lambda _: pytest.fail("unexpected overlap"),
                        on_step=steps.append,
                        on_rung=lambda i, *_: published.append(i))
    error = caught.value
    assert error.kind == "rung" and error.level == rig.levels[-1]
    assert len(error.rungs) == 3 and lr.map_state(error.rungs) == (False, "interrupted")
    assert error.rungs[-1]["level"] == round(rig.levels[-2], 4)
    assert published == [len(rows) for rows in steps] == [1, 2, 3]
    assert "stopped_by" not in steps[-1][-1]
    assert len(rig.levels) == rig.stops == 5


def test_clip_after_sweep_on_first_retry_keeps_partial_map(rig):
    clean = np.pad(.1 * lr.mc.default_sweep().signal, (96000, 24000))
    bad = clean.copy()
    bad[-1000] = -1.
    rig.capture = iter([clean, clean, clean, bad]).__next__
    old = lr.headroom_map("sink", {}, 1, .12, limit=guard(), max_rungs=1)
    old[0]["stopped_by"] = "interrupted"
    with pytest.raises(io.RefusalError, match=r"clipped .* into the recording") as caught:
        lr.headroom_map("sink", {}, 1, .12, limit=guard(), have=old)
    assert "into the sweep" not in str(caught.value)
    assert not isinstance(caught.value, lr.MapInterrupted)
    assert len(old) == 1 and lr.map_state(old) == (False, "interrupted")
    assert len(rig.levels) == rig.stops == 4


def test_failed_seating_check_cannot_authorise_a_louder_sweep(rig):
    old = [{"level": .10, "peak_dbfs": -25.}]
    x = np.pad(lr.mc.default_sweep().signal, (48000, 48000))
    rig.capture = lambda: np.clip(x * 2.1, -1, 1)
    with pytest.raises(io.RefusalError, match="seating check clipped"):
        lr.headroom_map("sink", {}, 1, .1, have=old, limit=guard())
    assert rig.levels == [.1] and rig.stops == 1
    assert "stopped_by" not in old[0]


def test_unavailable_capture_column_cannot_fall_back_to_another(rig):
    with pytest.raises(io.RefusalError, match="unavailable"):
        lr.hunt("sink", {}, 1, analyze=1, limit=guard())
    assert not rig.levels
    # The rig returns one column even if two were requested.
    with pytest.raises(io.RefusalError, match="was not recorded"):
        lr.hunt("sink", {}, 2, analyze=1, limit=guard())
    assert rig.levels == [.15] and rig.stops == 1


def test_weak_inverted_sweep_above_background_is_usable(rig):
    sw = lr.mc.default_sweep()
    rng = np.random.default_rng(1)
    x = rng.normal(.01, .0001, 6 * sw.fs)
    x[2*sw.fs:2*sw.fs + sw.n_samples] -= .0003 * sw.signal
    rig.capture = lambda: x
    # Just over the 3 dB gate. A second request is allowed.
    with pytest.raises(io.RefusalError, match="No usable level"):
        lr.hunt("sink", {}, 1, limit=guard(.25))
    assert rig.levels == [.15, .25] and rig.stops == 2


@pytest.mark.parametrize("fs", [44100, 48000, 96000])
def test_sweep_follows_the_emitted_signal(fs):
    sw = lr.mc.default_sweep(fs)
    assert lr.mc.sweep_matches(sw.signal, sw) >= lr.MIN_SWEEP_MATCHES
    assert lr.mc.sweep_matches(sw.signal[::-1], sw) < lr.MIN_SWEEP_MATCHES
    # A stationary tone can coincide with several windows in a narrow sweep.
    sub = lr.mc.generate_sweep(fs=fs, f_start=40, f_end=120)
    tone = np.sin(2*np.pi * 70 * np.arange(sub.n_samples) / fs)
    assert lr.mc.sweep_matches(tone, sub) < lr.MIN_SWEEP_MATCHES
    assert lr.mc.sweep_matches(sub.signal, sub) >= lr.MIN_SWEEP_MATCHES


def test_replay_does_not_authorise_a_saved_louder_probe_or_seating(rig):
    old = [{"level": .25001, "peak_dbfs": -9., "snr_db": 60.}]
    with pytest.raises(io.RefusalError):
        lr.hunt("sink", {}, 1, replay=old, limit=guard())
    with pytest.raises(io.RefusalError):
        lr.headroom_map("sink", {}, 1, .2, have=old, limit=guard())
    assert not rig.levels and "stopped_by" not in old[0]


def test_walk_keeps_the_last_measured_step_and_names_the_limit(rig):
    rows = lr.headroom_map("sink", {}, 1, .1, limit=guard(.14))
    assert rig.levels[:2] == [.1, .1]
    assert len(rows) >= 2 and max(rig.levels) <= .14
    assert lr.map_state(rows) == (True, "limit")
    assert rows[-1]["level"] == round(max(rig.levels), 4)


def test_stop_during_base_cancels_the_repeat(rig):
    def first():
        rig.stopped = True
        return np.pad(lr.mc.default_sweep().signal * .01, (48000, 48000))

    rig.capture = first
    def stopped():
        return rig.stopped

    with pytest.raises(io.MeasureCancelled):
        lr.headroom_map("sink", {}, 1, .1, limit=guard(.15, stopped),
                        should_stop=stopped)
    assert rig.levels == [.1] and rig.stops == 1


def test_preview_and_play_compare_with_the_same_channel_levels(monkeypatch):
    props = {"channelVolumes": [.097337, .097336]}
    sink = {"id": 9, "type": "PipeWire:Interface:Node",
            "info": {"props": {"node.name": "sink", "media.class": "Audio/Sink",
                               "audio.position": ["FL", "FR"]},
                     "params": {"Props": [props]}}}
    monkeypatch.setattr(io, "_snapshot", lambda **kw:
                        io.pw_backend.PipeWireSnapshot([sink], "sink"))
    reading = guard(1.).verify(sink, "FL", .46, preview=True)
    assert reading == (("FL", .097337), ("FR", .097336))
    limit = io.SweepLimit(.46, "sink", "FL", lambda: False, reading)
    assert limit.verify(sink, "FL", .46) == reading
    with pytest.raises(io.RefusalError, match="outside"):
        limit.verify(sink, "FL", .460001)
    props["channelVolumes"][0] = .097338
    with pytest.raises(io.RefusalError, match="FL requested"):
        limit.verify(sink, "FL", .46)
    props["channelVolumes"] = [.097336]
    with pytest.raises(io.RefusalError, match="1 of 2 outputs"):
        limit.verify(sink, "FL", .46)


def test_measurement_owner_reads_only_the_claim_on_the_core(monkeypatch):
    monkeypatch.setattr(io.pw_backend, "_read_metadata", lambda key: "fallback")
    assert io.pw_backend._owner([], True) == "fallback"
    obj = {"type": "PipeWire:Interface:Metadata",
           "props": {"metadata.name": "per-device-eq"},
           "metadata": [{"subject": 3, "key": "@measure", "value": "wrong"},
                        {"subject": 0, "key": "@measure", "value": "sink"}]}
    assert io.pw_backend._owner([obj], True) == "sink"
    assert io.pw_backend._owner([obj, obj], True) is None
    obj["metadata"][1]["value"] = ""
    assert io.pw_backend._owner([obj], True) == ""
    obj["props"]["metadata.name"] = "default"
    assert io.pw_backend._owner([obj], True) == "fallback"


def test_noisy_subwoofer_realigns_the_same_recording():
    # With no treble the largest peak of the inverse filter can be
    # several seconds away from the impulse. Compare with the clean
    # low-pass response on its own passband, including its level.
    mc = lr.mc
    sw = mc.default_sweep()
    sos = signal.butter(4, 80., fs=sw.fs, output="sos")
    y = signal.sosfilt(sos, sw.signal) * .001
    clean = np.zeros(6 * sw.fs)
    clean[2*sw.fs:2*sw.fs + len(y)] = y
    noisy = clean + np.random.default_rng(1).normal(0, .0001, len(clean))
    freqs = mc.log_grid(30, 75)
    ref = mc.analyze_take(clean, sw, freqs)
    got = lr._rung_response(noisy, sw, freqs, guard())
    assert got.delay_ms == pytest.approx(2006., abs=5)
    assert got.snr_db >= lr.MIN_SWEEP_RISE_DB
    assert np.percentile(abs(got.mag_db - ref.mag_db), 95) < .3


def test_correlation_does_not_force_an_unfinished_sweep_into_the_file():
    sw = lr.mc.default_sweep()
    late = np.pad(sw.signal[:-480], (sw.fs, 0))
    assert lr.mc.correlation_peak(late, sw) is None


def test_no_fallback_on_a_match_or_a_dropout(monkeypatch):
    mc = lr.mc
    sw = mc.default_sweep()
    monkeypatch.setattr(mc, "correlation_peak", lambda *a: pytest.fail("unexpected retry"))
    rec = np.pad(sw.signal, (sw.fs, sw.fs))
    lr._rung_response(rec, sw, mc.log_grid(), guard())
    rec[2*sw.fs:2*sw.fs+1024] = 0.
    with pytest.raises(io.RefusalError, match="Possible interruption"):
        lr._rung_response(rec, sw, mc.log_grid(), guard())


def test_late_sweep_stops_the_walk(rig):
    rig.capture = lambda: np.pad(lr.mc.default_sweep().signal[:-4800] * .01,
                                 (96000, 0))
    with pytest.raises(io.RefusalError, match="recording ended"):
        lr.hunt("sink", {}, 1, limit=guard(.8))
    assert rig.levels == [.15] and rig.stops == 1


@pytest.mark.parametrize("missing", [512, 1024])
def test_interrupted_sweep_stops_the_walk(rig, missing):
    # Both field captures lost the tone for 1024 frames. Only one
    # resumed with a different delay.
    x = lr.mc.default_sweep().signal
    broken = np.r_[x[:50880], np.zeros(1024), x[50880 + missing:]]
    rig.capture = lambda: np.pad(broken * .01, (96000, 24000))
    with pytest.raises(io.RefusalError, match="Possible interruption"):
        lr.hunt("sink", {}, 1, limit=guard(.8))
    assert rig.levels == [.15] and rig.stops == 1


def test_zero_block_in_the_final_fade_keeps_the_previous_rung(rig):
    x = lr.mc.default_sweep().signal
    clean = np.pad(.01 * x, (96000, 24000))
    bad = clean.copy()
    bad[-24000-1024:-24000] = 0
    rig.capture = iter([clean, clean, bad]).__next__
    with pytest.raises(lr.MapInterrupted, match="1024 consecutive zero samples") as caught:
        lr.headroom_map("sink", {}, 1, .12, limit=guard(.5))
    partial = caught.value.rungs
    assert len(partial) == 1 and partial[0]["level"] == .12
    assert lr.map_state(partial) == (False, "interrupted")
    assert len(rig.levels) == rig.stops == 3


def test_missing_samples_without_a_quiet_gap_stop_before_overlap(rig):
    x = lr.mc.default_sweep().signal
    # The FR capture skipped about 60 samples near 1.2 kHz. Both
    # sides of the splice have full signal, so the RMS test passes.
    cut = 77625
    broken = np.r_[x[:cut], x[cut + 60:]]
    assert lr.mc.sweep_gap_score(broken, 48000)[0] < lr.mc.SWEEP_GAP_DB
    assert lr.mc.sweep_jump(broken, 48000) == cut
    clean = np.pad(.8 * x, (96000, 24000))
    bad = np.pad(1.5 * broken, (96000, 24000))
    rig.capture = iter([clean, clean, bad]).__next__
    rows = []
    with pytest.raises(lr.MapInterrupted, match=r"Possible interruption .*3\.617 s") as caught:
        lr.headroom_map("sink", {}, 1, .12, limit=guard(.5),
                        gain_of=lambda: [.1, "analog"],
                        set_gain=lambda _: pytest.fail("unexpected overlap"),
                        on_step=rows.append)
    partial = caught.value.rungs
    assert len(partial) == 1 and partial[0]["level"] == .12
    assert lr.map_state(partial) == (False, "interrupted")
    assert lr.working_level({"FL": partial})[0] is None
    assert "stopped_by" not in rows[0][0]
    assert len(rows) == 1 and len(rows[0]) == 1
    assert len(rig.levels) == rig.stops == 3


@pytest.mark.parametrize("clip_elsewhere", [False, True])
def test_short_gap_with_filtered_edges_is_rejected(clip_elsewhere):
    # Origin FL step 14. Several steep samples at each edge defeat
    # the isolated jump check, and a 6 ms window spans both edges.
    sw = lr.mc.default_sweep()
    start = round(1.0225 * sw.fs)
    x = sw.signal.copy()
    x[start:start + 156] = 0
    window = np.hanning(15)
    x = np.convolve(x, window / window.sum(), mode="same")
    x += .04 + np.random.default_rng(77).normal(0, .0001, len(x))
    if clip_elsewhere:
        x = np.clip(2.1 * (x - .04), -1, 1)
    assert lr.mc.sweep_jump(x, sw.fs) is None
    with pytest.raises(io.RefusalError, match=r"Possible interruption 1\.02\d s"):
        io.require_complete_sweep(SimpleNamespace(delay_ms=0), x, sw)


@pytest.mark.parametrize("rate", [44100, 48000, 96000])
def test_short_loss_of_the_sweep_tone_over_background(rate):
    # Origin FL raw04. Less than a millisecond of quiet between
    # transients near 19 kHz. Even there the mic still hears sound.
    sw = lr.mc.default_sweep(rate)
    start = round(rate * sw.sweep_rate_l * np.log(18500 / sw.f_start))
    stop = start + round(.00095 * rate)
    t = np.arange(sw.n_samples) / rate
    background = .04 + .02 * np.sin(2 * np.pi * 1000 * t)
    x = sw.signal.copy()
    x[start:stop] = 0
    x += background
    assert lr.mc.sweep_jump(x, rate) is None
    take = SimpleNamespace(delay_ms=1000)
    with pytest.raises(io.RefusalError, match="Possible interruption") as caught:
        io.require_complete_sweep(take, np.pad(x, (rate, 0)), sw)
    centre = (start + stop) / (2 * rate)
    assert f"{centre:.3f} s into the sweep" in str(caught.value)
    assert f"{1 + centre:.3f} s into the recording" in str(caught.value)

    # An abrupt 24 dB dip still carries the tone.
    x[start:stop] += .063 * sw.signal[start:stop]
    io.require_complete_sweep(take, np.pad(x, (rate, 0)), sw)


@pytest.mark.parametrize("rate", [44100, 48000, 96000])
@pytest.mark.parametrize("when", [.207, .608])
def test_filtered_splice_in_the_bass(rate, when):
    # Origin FL had a series of interruptions near 34 Hz. FR had
    # a phase jump near 93 Hz without an appreciable loss of level.
    mc = lr.mc
    sw = mc.generate_sweep(n_samples=round(rate * mc.DEFAULT_N / 48000), fs=rate)
    x = sw.signal.copy()
    cut = round(when * rate)
    if when == .207:
        block = round(.010 * rate)
        for i in (cut, cut + 2 * block):
            x[i:i + block] *= .12
    else:
        shift = round(.00025 * rate)
        x[:cut] = x[shift:cut + shift]
    window = np.hanning(round(.000125 * rate) + 1)
    x = np.convolve(x, window / window.sum(), mode="same")
    x += .04 + np.random.default_rng(42).normal(0, .0001, len(x))
    assert mc.sweep_gap_score(x, rate)[0] < mc.SWEEP_GAP_DB
    assert mc.sweep_jump(x, rate) is None
    assert mc.sweep_tone_gap(x, sw) is None
    with pytest.raises(io.RefusalError, match="Possible interruption") as caught:
        io.require_complete_sweep(SimpleNamespace(delay_ms=1000),
                                  np.pad(x, (rate, 0)), sw)
    assert f"{when:.3f} s into the sweep" in str(caught.value)
    assert f"{1 + when:.3f} s into the recording" in str(caught.value)


@pytest.mark.parametrize("rate, offset", [(44100, 0), (48000, 137),
                                          (48000, -1200), (96000, -1024)])
def test_zero_block_reports_only_the_missing_audio_inside_the_sweep(rate, offset):
    sw = lr.mc.default_sweep(rate)
    start = offset if offset >= 0 else sw.n_samples + offset
    chan = np.pad(sw.signal, (rate, rate))
    chan[rate + start:rate + start + 1024] = 0
    with pytest.raises(io.RefusalError, match="Possible interruption") as caught:
        io.require_complete_sweep(SimpleNamespace(delay_ms=1000), chan, sw)
    reason = str(caught.value)
    assert f"{start / rate:.3f} s into the sweep" in reason
    assert f"{1 + start / rate:.3f} s into the recording" in reason
    assert f"1024 consecutive zero samples ({1024000 / rate:.2f} ms)" in reason


def test_short_gap_ignores_quantization_in_the_stop_band():
    # Near the end of a subwoofer sweep the last few nonzero samples
    # can surround a window of digital silence.
    sw = lr.mc.default_sweep(44100)
    low = signal.butter(2, 40, fs=sw.fs, output="sos")
    x = signal.sosfilt(low, sw.signal)
    x = np.round(2 * x * 32768) / 32768
    io.require_complete_sweep(SimpleNamespace(delay_ms=0), x, sw)


def test_gap_outside_the_sweep_is_ignored():
    sweep = lr.mc.default_sweep()
    lead = np.ones(sweep.fs) * .01
    lead[::2] *= -1
    lead[24000:25024] = 0
    chan = np.r_[lead, sweep.signal, lead]
    io.require_complete_sweep(SimpleNamespace(delay_ms=1000), chan, sweep)


def _stream(node_id, name):
    return {"id": node_id, "type": "PipeWire:Interface:Node",
            "info": {"props": {"node.name": name}, "params": {"Props": [
                {"volume": 1., "channelVolumes": [.008, .008]}]}}}


def _link(a, b):
    return {"type": "PipeWire:Interface:Link",
            "info": {"output-node-id": a, "input-node-id": b}}


def test_take_checks_links_without_sleeping_between_snapshots(monkeypatch):
    sink, source = _stream(10, "sink"), _stream(20, "mic")
    sink["info"]["props"].update({"media.class": "Audio/Sink",
                                  "audio.position": ["FL", "FR"]})
    rec, player = _stream(30, io.CAPTURE_NODE), _stream(40, io.PLAY_NODE)
    capture = [sink, source, rec, _link(20, 30)]
    graphs = iter([[rec], capture, [player], [sink, player, _link(40, 10)]])
    reads, sleeps = [], []

    def snapshot(*, owner=False):
        reads.append(owner)
        return io.pw_backend.PipeWireSnapshot(next(graphs), "sink" if owner else None)

    cap = SimpleNamespace(proc=SimpleNamespace(poll=lambda: None),
                          wait_frames=lambda *a, **k: None, stop=lambda: None,
                          data=lambda: None)
    poll = iter([None, None, 0])
    play = SimpleNamespace(poll=lambda: next(poll, 0))
    monkeypatch.setattr(io, "_snapshot", snapshot)
    monkeypatch.setattr(io, "CaptureStream", lambda *a: cap)
    monkeypatch.setattr(io.pw_backend, "backend", lambda:
                        SimpleNamespace(play=lambda *a, **k: play))
    monkeypatch.setattr(io, "time", SimpleNamespace(
        monotonic=lambda: 0., sleep=sleeps.append))
    _, result = io.run_take(sink, source, "unused", 1., 1, 48000, True,
                            channel_map="FL", limit=guard(), level=.2)
    assert result["verified"] and result["capture"]["verified"]
    assert sleeps == [io.CAPTURE_LEAD_S]
    assert reads == [True, True, False, False]


@pytest.mark.parametrize("capture", [False, True])
def test_stop_while_linking_takes_no_more_snapshots(monkeypatch, capture):
    calls = []

    def snapshot(*, owner=False):
        calls.append(owner)
        return io.pw_backend.PipeWireSnapshot([], None)

    monkeypatch.setattr(io, "_snapshot", snapshot)
    proc = SimpleNamespace(poll=lambda: None)
    cancel = SimpleNamespace(is_set=lambda: bool(calls))
    with pytest.raises(io.MeasureCancelled):
        if capture:
            io._capture_graph({}, SimpleNamespace(proc=proc), cancel, owner=False)
        else:
            io.verify_path({}, proc, cancel=cancel)
    assert calls == [False]
