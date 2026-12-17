"""The level search: its policy, and the field runs that shaped it."""

import math
import types
import random

import numpy as np
import pytest

from perdeviceeq import measure_core as mc
from perdeviceeq import level_run
from perdeviceeq import measure_session as ms          # noqa: F401


def test_reversal_requires_a_substantial_change_and_a_return_on_the_same_bins():
    check = level_run.reversal_bin
    down = [-2.] * 32
    up = [1.95] * 32
    scatter = [.02] * 32
    assert check(down, up, scatter, 96) is not None
    assert check(down, down, scatter, 96) is None
    assert check(down, [1.5] * 32, scatter, 96) is None
    assert check(down, up, [1.] * 32, 96) is None
    assert check(down, up, None, 96) is None
    assert check(down, up[:16] + [None] * 16, scatter, 96) is None
    assert check(down, None, scatter, 96) is None
    assert check(down, up, scatter, 192) is None


# --- the auto-level's third question ---------------------------------

def test_hot_and_clean_is_not_enough_while_the_figure_is_a_bound():
    """Peak and SNR say the capture is usable. They cannot say whether
    the distortion figure is a MEASUREMENT -- on his rig the midband
    stayed a bound until a recorded peak near -16 dBFS, well inside
    the old window, so the hunt stopped early and every THD number
    afterwards was a ceiling."""
    hot_and_clean = dict(peak=-8.0, snr=55.0)
    assert level_run.AutoLevel.verdict(thd_bound=False, **hot_and_clean) == "ok"
    assert level_run.AutoLevel.verdict(thd_bound=True, **hot_and_clean) == "quiet"
    assert level_run.AutoLevel.verdict(thd_bound=None, **hot_and_clean) == "ok"


def test_at_the_ceiling_a_bound_is_accepted_rather_than_chased():
    """There is nowhere left to climb, and a take that says its figure
    is a bound beats no take at all."""
    at_ceiling = level_run.AUTO_PEAK_CEIL - 0.5
    assert level_run.AutoLevel.verdict(at_ceiling, 55.0, thd_bound=True) == "ok"


def test_past_the_ceiling_is_loud_whatever_the_figure_says():
    assert level_run.AutoLevel.verdict(level_run.AUTO_PEAK_CEIL + 1.0, 55.0,
                                thd_bound=False) == "loud"


def test_a_quiet_probe_stays_quiet():
    assert level_run.AutoLevel.verdict(-40.0, 20.0, thd_bound=False) == "quiet"


def _walk(judge, start=0.15, steps=24):
    """Drive a whole hunt over a synthetic chain. `judge(v)` returns
    the (peak, snr, bound) that chain would give at volume v. Returns
    (settled level, every volume tried)."""
    a = level_run.AutoLevel()
    v, seen = start, []
    for _ in range(steps):
        pk, snr, bound = judge(v)
        a.observe(v, pk, snr, False, bound)
        seen.append(v)
        if a.settled():
            break
        nv = a.next_volume(v)
        if abs(nv - v) < 1e-4:
            break
        v = nv
    return (a.ok[0] if a.ok else None), seen


def test_the_hunt_does_not_overshoot_the_peak_floor():
    """WHAT THAT COURT ALWAYS GUARDED, said as the harm rather than as
    the mechanism.

    Its first form asserted that the crossing outranks the peak floor,
    because on his Liberty 5 Pro through the coupler the crossing sits
    at a peak of -13.6 dBFS, BELOW the floor, and a cut that asked the
    floor first rejected that level and sailed to full volume. He
    caught it from a screenshot.

    But the runaway was the RAMP: doubling the cubic is eighteen
    decibels a step, so one rejection threw the hunt across everything
    above it. The creep cured that, and his ladders since put only
    4.6 dB between the crossing and the floor on that same chain, with
    the measured figure not moving across them at all. So the rule
    worth keeping is not "the floor never binds" -- it is that the
    hunt lands NEAR the floor rather than beyond it.

    His own ladder, as measured, with the rungs between filled in.
    """
    def liberty(v):
        # peak follows the level one for one; the crossing at -13.6
        pk = -13.6 + 60.0 * math.log10(max(v, 1e-6) / 0.30)
        return pk, 50.0, pk < -13.6

    got, seen = _walk(liberty)
    assert got is not None, seen
    peak = -13.6 + 60.0 * math.log10(got / 0.30)
    # Near the aim, not beyond it, and nowhere near full volume. The
    # tolerance is ONE CREEP STEP, because that is the search's whole
    # resolution: the step is a ratio on the CUBIC volume, and 1.12
    # there is 60*log10(1.12) = 2.95 dB, not the decibel it reads as.
    # What this court forbids is a runaway, not the granularity.
    step_db = 60.0 * math.log10(level_run.AUTO_RAMP_NEAR)
    aim = level_run.AUTO_PEAK_FLOOR + level_run.AUTO_PEAK_BAND
    assert peak <= aim + step_db + 0.2, (peak, step_db, seen)
    assert max(seen) < 0.9, seen


def test_without_a_judgement_the_peak_floor_still_rules():
    """Nothing is said about the figure on a clipped probe, or before
    an analysis exists. The old behaviour has to survive there."""
    assert level_run.AutoLevel.verdict(-13.6, 50.0, False, None) == "quiet"
    assert level_run.AutoLevel.verdict(-7.5, 56.2, False, None) == "ok"


def test_a_dirty_probe_is_quiet_whatever_the_figure_says():
    """SNR is the lower guard and it comes first: a figure that looks
    like a measurement under a noisy capture is not one."""
    assert level_run.AutoLevel.verdict(-13.6, 20.0, False, False) == "quiet"


def test_the_hunt_closes_on_the_lowest_ok_not_the_first():
    """The ramp doubles, so it steps straight over the crossing: 4, 8,
    16, 32, 64 walks past a crossing at 79 and lands on full volume --
    the old behaviour wearing new clothes, which is what he saw in a
    screenshot. An ok level is a CEILING to close on."""
    def judge(v):
        # A PHYSICAL CHAIN: the peak follows the level. It used to
        # stand still at -25 and -13 whatever the volume, which is the
        # very signature a whole afternoon was spent identifying as a
        # broken rig -- and it put both "ok" rungs under the peak
        # floor. The rule under test is the CLOSING, not the peak.
        pk = (level_run.AUTO_PEAK_FLOOR + level_run.AUTO_PEAK_BAND
              + 1.0 + 60.0 * math.log10(max(v, 1e-6) / 0.80))
        return pk, (45.0 if v < 0.76 else 50.0), v < 0.76

    a = level_run.AutoLevel()
    v, seen = 0.04, []
    for _ in range(14):
        pk, snr, bound = judge(v)
        a.observe(v, pk, snr, False, bound)
        seen.append(round(v * 100))
        if a.settled():
            break
        v = a.next_volume(v)
    assert a.settled()
    assert 76 <= round(a.ok[0] * 100) <= 84, seen
    assert max(seen) >= 90 or a.ok[0] < 0.9   # it did come back down


def test_settling_needs_a_quiet_below_the_ok():
    """Ok on the very first probe: nothing to close on, take it."""
    a = level_run.AutoLevel()
    a.observe(0.5, -10.0, 50.0, False, False)
    assert a.settled() and a.ok[0] == 0.5


def test_a_wide_bracket_is_not_settled():
    a = level_run.AutoLevel()
    a.observe(0.10, -30.0, 45.0, False, True)
    a.observe(0.80, -12.0, 50.0, False, False)
    assert not a.settled()


def test_the_hunt_steers_by_the_analysed_snr_not_the_quick_one():
    """The quick estimate finds the sweep's onset as the first crossing
    of ten times the pre-roll RMS. That cannot work on a card whose
    pre-roll carries fixed spikes: his CM106 sits at -34 dBFS there, so
    the threshold lands at -14 and every probe quieter than that
    reports no onset at all.

    The field showed what that costs: SNR n/a on every ramp step, the
    hunt steering with no lower guard, ramping to the ceiling and
    declaring the rig hopeless -- on a take the analysis scored at
    50 dB. Two estimators, two verdicts about one recording.
    """
    import numpy as np
    fs = 48000
    chan = np.zeros(fs, dtype=np.float64)
    chan[::4096] = 10 ** (-34.0 / 20.0)          # the fixed spikes
    chan[fs // 2:] += 10 ** (-25.0 / 20.0)       # a sweep quieter than 10x
    ses = ms.MeasureSession.__new__(ms.MeasureSession)
    ses.sweep = type("S", (), {"fs": fs})()
    snr, noise = ms.MeasureSession._quick_snr(ses, chan)
    assert snr is None, "the quick estimate is expected to fail here"


def test_a_closed_bracket_ends_the_hunt_even_on_a_quiet_probe():
    """The stop must not require THIS probe to be the ok one. As the
    bracket narrows the probes land on the QUIET side, and demanding
    both left his hunt circling 69, 64, 67, 68, 69 until it ran out of
    steps and stopped short on a bound -- with the answer, 69, already
    in hand three sweeps earlier."""
    a = level_run.AutoLevel()

    def peak(v):                      # a physical chain, as above
        return (level_run.AUTO_PEAK_FLOOR + level_run.AUTO_PEAK_BAND
                + 0.5 + 60.0 * math.log10(max(v, 1e-6) / 0.69))

    for v, bound in ((0.15, True), (0.30, True), (0.60, True),
                     (0.80, False), (0.69, False), (0.64, True)):
        a.observe(v, peak(v), 45.0, False, bound)
    assert a.settled()
    assert a.ok[0] == pytest.approx(0.69)
    # and the probe that closed it was judged quiet, not ok
    assert a.verdict(peak(0.64), 45.0, False, True) == "quiet"


def test_a_take_warns_from_the_snr_it_reports():
    """One recording, one figure. The take prints the analysed SNR and
    used to warn from the quick estimate, so his run showed "SNR 46.1
    dB" over "WARNING: low SNR (2.9 dB)" about the same sweep. The
    quick one is the wrong of the two on a card whose pre-roll carries
    fixed spikes."""
    import inspect
    src = inspect.getsource(ms.MeasureSession._accept)
    head = src[:src.index("notes.append(\"WARNING: low SNR")]
    assert "analyze_take" in head, "the analysis must come first"
    assert "t.snr_db" in head, "the warning must read the analysed SNR"


def test_a_hunt_never_starts_from_zero():
    """A multiplicative ramp cannot move from zero: it doubles to zero,
    sees no change and stops after one sweep. A rig nobody has measured
    shows ZERO on the fader, so this is not a corner case. Zero is not
    quieter than the quiet start; it is nothing."""
    for asked in (None, 0.0, 0.5, 1.0):
        v = level_run.start_volume(asked)
        assert v == pytest.approx(level_run.AUTO_START_VOLUME)
        assert level_run.AutoLevel().next_volume(v) > v
    # something genuinely quieter is kept, because the ramp can move
    assert level_run.start_volume(0.05) == pytest.approx(0.05)


def test_the_ramp_stops_doubling_once_the_margin_says_it_is_close():
    """Doubling the cubic volume is EIGHTEEN decibels a step, which
    guarantees an overshoot at the crossing -- and then a coin flip in
    the bound test decides whether the hunt closes DOWN from eighty or
    UP from a hundred. Two consecutive ladders on one earphone chose 74
    and 89 that way, 4.8 dB apart, on readings of 0.25 and 0.23 per
    cent at the same level."""
    far = level_run.AutoLevel()
    far.observe(0.60, -22.0, 45.0, False, True, margin_db=-30.0)
    assert not far.near
    assert far.next_volume(0.60) == pytest.approx(0.80)   # ceiling

    close = level_run.AutoLevel()
    close.observe(0.60, -22.0, 45.0, False, True, margin_db=-1.0)
    assert close.near
    assert close.next_volume(0.60) == pytest.approx(0.672, abs=1e-3)


def test_the_margin_and_the_mark_cannot_disagree():
    """Same band, same median, one bar between them."""
    import numpy as np
    from perdeviceeq import measure_build as mb
    f = np.array([980.0, 1000.0, 1020.0])
    for gap in (0.5, 2.9, 3.1, 12.0):
        thd = np.full(3, -60.0)
        noise = np.full(3, -60.0 - gap)
        margin = mb.thd_margin_db(f, thd, noise)
        bound = mb.thd_is_bound(f, thd, noise)
        assert margin == pytest.approx(gap)
        assert bound == (margin < 3.0)


# --- the policy's own courts, moved here with the policy ---------------
# These build AutoLevel directly, so they belong beside it rather than
# beside the command line that used to own it.



def test_autolevel_steps_up_but_never_blasts_when_quiet():
    ac = level_run.AutoLevel()
    ac.observe(0.15, -45.0, None, False)
    nv = ac.next_volume(0.15)
    assert nv > 0.15                                 # move toward the target
    assert nv <= 0.15 * level_run.AUTO_RAMP                 # bounded ramp per step
    assert nv <= level_run.AUTO_EXPLORE_CEIL                # no full-volume probe

def test_autolevel_brackets_and_stays_below_the_loud_side():
    ac = level_run.AutoLevel()
    ac.observe(0.2, -20.0, 25.0, False)              # too quiet (low SNR)
    ac.observe(0.8, 0.0, None, True)                 # clipped -> loud
    nv = ac.next_volume(0.8)
    assert 0.2 < nv < 0.8                            # interpolated inside
    assert nv <= 0.8 * level_run.AUTO_CLIP_BACKOFF          # kept below the clip

def test_autolevel_never_returns_to_a_clipping_level():
    ac = level_run.AutoLevel()
    ac.observe(0.3, -30.0, 30.0, False)
    ac.observe(1.0, 0.5, None, True)
    assert ac.next_volume(1.0) <= 1.0 * level_run.AUTO_CLIP_BACKOFF

def test_autolevel_ceiling_lifts_when_stuck_below_window():
    # a probe sitting at the explore ceiling but still below the window
    # means the device needs more: the ceiling must lift past its start
    ac = level_run.AutoLevel()
    ac.observe(level_run.AUTO_EXPLORE_CEIL, -20.0, 25.0,
               False)                                # at ceiling, quiet
    nv = ac.next_volume(level_run.AUTO_EXPLORE_CEIL)
    assert nv > level_run.AUTO_EXPLORE_CEIL                 # allowed to go higher now

def test_autolevel_bisects_between_brackets():
    # once bracketed, the next probe is the geometric midpoint of the two
    # -- no slope/law assumption, so it converges on a steep BT law where
    # a slope estimate overshoots
    ac = level_run.AutoLevel()
    ac.observe(0.30, -20.0, 25.0, False)              # too quiet
    ac.observe(0.90, -1.0, 60.0, False)               # past the ceiling
    nv = ac.next_volume(0.90)
    assert nv == pytest.approx((0.30 * 0.90) ** 0.5, abs=1e-6)


# --- the glitch probe imports and parses (hardware tool, smoke only) --------


def test_the_climb_is_aimed_and_never_predicts_a_clip():
    """His field run, the first after the floor gained its band: probe
    at 15% came back at a peak of -16.4 dBFS, the ramp doubled to 30%,
    and the sweep hit 0.0 dBFS -- clipped into an earphone on a card
    that can destroy one. The ramp doubles the CUBIC, eighteen
    decibels a step, and it had only ever been safe because the search
    settled before taking a second one.

    The peak follows the level one for one, so the step is chosen."""
    a = level_run.AutoLevel()
    a.observe(0.15, -16.4, 46.1, False, False, margin_db=4.0)
    nv = a.next_volume(0.15)
    predicted = -16.4 + 60.0 * math.log10(nv / 0.15)
    assert predicted <= level_run.AUTO_PEAK_CEIL, (nv, predicted)
    # it crosses the aim rather than landing on it, by half a decibel:
    # a step that lands exactly there leaves the probe a rounding
    # error below and the search asks for the same level forever
    aim = level_run.AUTO_PEAK_FLOOR + level_run.AUTO_PEAK_BAND
    assert aim < predicted <= aim + 1.0, (nv, predicted)


def test_a_climb_with_nothing_measured_yet_still_ramps():
    """Before any quiet probe is recorded there is no peak to aim by,
    and the old ramp is what remains."""
    a = level_run.AutoLevel()
    assert a.next_volume(0.15) == pytest.approx(0.15 * level_run.AUTO_RAMP)


def test_no_step_predicts_a_peak_past_the_ceiling():
    """His second field run, after the climb was first aimed: probe
    at 19% came back at a peak of -10.5, already PAST the aim, so
    there was nothing left to want -- and the first cut fell back to
    the full ramp there, doubled to 38%, and the sweep hit 0.0 dBFS.

    A probe sits past the aim and is still refused when something
    OTHER than the level is refusing it, an untrustworthy SNR being
    the case in hand. Whatever the reason, the ceiling caps the step.
    """
    a = level_run.AutoLevel()
    v = 0.19
    a.observe(v, -10.5, 34.1, False, False, margin_db=10.0)
    nv = a.next_volume(v)
    predicted = -10.5 + 60.0 * math.log10(nv / v)
    assert predicted <= level_run.AUTO_PEAK_CEIL, (nv, predicted)
    # and it creeps rather than ramps: the level is not the problem
    step = 60.0 * math.log10(level_run.AUTO_RAMP_NEAR)
    assert predicted - (-10.5) == pytest.approx(step, abs=0.2)


def test_the_level_is_announced_before_the_sweep(monkeypatch, tmp_path):
    """HIS NEAR MISS, and the reason this hook exists: a walk reached
    80% with the wrong earphone in the coupler, and the only thing
    that stopped the next rung -- full volume -- was that he read the
    line and hit stop. A level announced AFTER the sweep is a level
    that has already been in someone's ears.

    So on_level fires before the sound, and with the volume that is
    about to play."""
    seen = []

    class FakeBack:
        def moratorium_begin(self, *a, **k):
            # by the time a claim is made the level must already have
            # been announced
            assert seen, "the sweep was claimed before it was announced"

        def moratorium_end(self):
            pass

    monkeypatch.setattr(level_run.pw_backend, "backend",
                        lambda: FakeBack())
    monkeypatch.setattr(level_run, "write_sweep_files",
                        lambda *a, **k: str(tmp_path / "s.wav"))
    # A quiet, identifiable response keeps the search running.
    rec = np.pad(mc.default_sweep().signal * .01, (48000, 48000))
    monkeypatch.setattr(
        level_run, "run_take",
        lambda *a, **k: (rec[:, None], {}))

    level_run.hunt({"name": "s"}, {"name": "m"}, 1, sink_name="s",
                   on_level=lambda v, step: seen.append((round(v, 4),
                                                         step)),
                   max_adjust=2)
    assert seen and seen[0][1] == 1
    assert seen[0][0] == pytest.approx(level_run.AUTO_START_VOLUME,
                                       abs=0.05)


def test_the_shortfall_is_also_a_quantity():
    """A ceiling is a yes/no, but "past it" has degrees: his iLoud
    falls 1.1 dB short of a 2 dB step at 43% of the knob and 1.9 at
    50%, which is the difference between a hint and nothing left.

    Both ends of the scale are given rather than chosen -- we picked
    the step, and the rig either delivered it or did not."""
    freqs = np.asarray(mc.log_grid())
    prev = np.zeros(len(freqs))
    heard = np.full(len(freqs), 30.0)
    # took the whole 4 dB step everywhere
    quietly = np.full(len(freqs), 0.1)      # a coupler's own floor
    full = level_run.shortfall_db(prev, prev + 4.0, heard, 4.0,
                                  freqs, mc.GRID_PPO, quietly)
    assert np.nanmax(full) == 0.0
    # took none of it
    none = level_run.shortfall_db(prev, prev, heard, 4.0,
                                  freqs, mc.GRID_PPO, quietly)
    assert abs(float(np.nanmax(none)) - 4.0) < 1e-9
    # took half
    half = level_run.shortfall_db(prev, prev + 2.0, heard, 4.0,
                                  freqs, mc.GRID_PPO, quietly)
    assert abs(float(np.nanmax(half)) - 2.0) < 1e-9
    # and a bin whose two sweeps would land further apart than the
    # shortfall being looked for is absent, not short
    quiet = np.full(len(freqs), 0.0)
    out = level_run.shortfall_db(prev, prev, quiet, 4.0,
                                 freqs, mc.GRID_PPO,
                                 np.full(len(freqs), 9.0))
    assert not np.isfinite(out).any()


def test_the_step_is_what_arrived_not_what_the_knob_promised():
    """The knob's ratio is an intention. Over Bluetooth it is not even
    that: his JBL Tour Pro 3 answers AVRCP's own 128-step scale, and
    rungs the walk asked 4.0 dB of arrived 8.0 and 14.1 dB louder.

    Everything downstream compares what came back against what was
    asked, so a fictitious ask makes a fictitious verdict: where twice
    the step arrived and one step was taken, the band is a step short
    and the walk called it answered in full. The capture peak was the
    witness and over-read by the harmonics the curve is cleaned of;
    the curve's own rise is what arrived."""
    def rung(level, rise, peak):
        n = 200
        return {"level": level, "peak_dbfs": peak, "heard_offset_db": -40.0,
                "mag_db": [rise + 20.0 * math.sin(i / 7.0) for i in range(n)]}
    # the knob says 4 dB and the curve rose 3.9: a wired rig
    assert abs(level_run.asked_db(rung(0.40, 0.0, -20.0),
                                  rung(0.50, 3.9, -16.1)) - 3.9) < 1e-9
    # the knob says 4 dB and twice that arrived: his Bluetooth JBL
    assert abs(level_run.asked_db(rung(0.59, 0.0, -22.4),
                                  rung(0.69, 8.0, -14.4)) - 8.0) < 1e-9
    # THE PEAK IS NOT THE WITNESS: a peak that rose a quarter more
    # than the curve -- the harmonics it carries and the curve does
    # not -- changes nothing
    assert abs(level_run.asked_db(rung(0.40, 0.0, -20.0),
                                  rung(0.50, 3.9, -15.8)) - 3.9) < 1e-9
    # no curve to ask, so the knob is all there is
    got = level_run.asked_db({"level": 0.40}, {"level": 0.50})
    assert abs(got - 60.0 * math.log10(0.5 / 0.4)) < 1e-9
    # nor where nothing was heard
    deaf = rung(0.40, 0.0, -20.0)
    deaf["heard_offset_db"] = 60.0
    got = level_run.asked_db(deaf, rung(0.50, 3.9, -16.1))
    assert abs(got - 60.0 * math.log10(0.5 / 0.4)) < 1e-9


def test_the_map_records_what_stopped_it():
    """Whether anything may be said about levels ABOVE the loudest
    rung depends on what ended the walk.

    A clean top rung that ended at the CAPTURE says nothing about
    louder: his Tanchjim answered every rung of fourteen decibels and
    stopped only because the microphone ran out of room, and three of
    his five rigs stop that way. A top rung that already shows a loss
    does say something, because the mechanisms are monotone in level.

    The rig itself never stops the walk -- a map climbs past a ceiling
    on purpose, since the rungs above one are where the loss grows."""
    freqs = np.asarray(mc.log_grid())

    class Got:
        def __init__(self, mag):
            self.mag_db = mag
            self.noise_dbfs = -80.0
            self.signal_dbfs = -40.0

    def rig(head_db, start):
        """A rig that answers everything; only the capture limits it."""
        def play(back, name, sink, source, wav, duration, channels,
                 sweep, fr, analyze, v, play_map, limit=None):
            db = 60.0 * math.log10(v / start)
            return None, -level_run.AUTO_PEAK_CEIL * 0 - head_db + db, \
                False, Got(np.full(len(freqs), db))
        return play

    class Back:
        def moratorium_begin(self, *a, **k):
            pass

        def moratorium_end(self, *a, **k):
            pass

    real_backend = level_run.pw_backend.backend
    real_rung = level_run._play_rung
    level_run.pw_backend.backend = lambda: Back()
    try:
        # eight decibels of room under the ceiling: the microphone
        # stops the walk long before the rig would have
        level_run._play_rung = rig(8.0, 0.5)
        rungs = level_run.headroom_map({"name": "x"}, {"name": "y"}, 2,
                                       0.5, sink_name="x", freqs=freqs)
        assert rungs[-1]["stopped_by"] == "capture"
        # and with the volume already at its top there is nowhere to go
        level_run._play_rung = rig(40.0, 1.0)
        rungs = level_run.headroom_map({"name": "x"}, {"name": "y"}, 2,
                                       1.0, sink_name="x", freqs=freqs)
        assert rungs[-1]["stopped_by"] == "knob"
    finally:
        level_run._play_rung = real_rung
        level_run.pw_backend.backend = real_backend


def test_an_interrupted_search_is_not_a_search():
    """A level settled on days ago, a new search started by accident,
    caught and stopped -- and the half-finished walk used to overwrite
    the good number with wherever it happened to be standing.

    Half a walk knows nothing, so it answers None and every caller
    keeps what it had."""
    freqs = np.asarray(mc.log_grid())

    class Got:
        mag_db = None
        thd_db = None
        thd_noise_db = None
        snr_db = 45.0

    def play(back, name, sink, source, wav, duration, channels,
             sweep, fr, analyze, v, play_map, limit=None):
        g = Got()
        g.mag_db = np.zeros(len(freqs))
        g.thd_db = np.full(len(freqs), -60.0)
        g.thd_noise_db = np.full(len(freqs), -80.0)
        return None, -30.0, False, g

    class Back:
        def moratorium_begin(self, *a, **k):
            pass

        def moratorium_end(self, *a, **k):
            pass

    real_backend = level_run.pw_backend.backend
    real_rung = level_run._play_rung
    level_run.pw_backend.backend = lambda: Back()
    level_run._play_rung = play
    try:
        vol, probes = level_run.hunt(
            {"name": "x"}, {"name": "y"}, 2, sink_name="x",
            freqs=freqs, should_stop=lambda: True)
        assert vol is None
        assert probes == []
    finally:
        level_run._play_rung = real_rung
        level_run.pw_backend.backend = real_backend


def test_the_map_climbs_past_the_border_rather_than_closing_on_it():
    """Bracketing is the SEARCH's job: it wants one number and stops
    the moment it has it. A map's rungs are the points of a curve, and
    the ones ABOVE a border are the most valuable, because that is
    where the loss grows.

    An earlier cut walked boldly and halved onto the border, then
    stopped: on his iLoud it ended at 57% while the level he listens
    at delivers 70% at 40 Hz, so it stopped just short of the only
    part he needed. With an even step the border is located to that
    step anyway."""
    freqs = np.asarray(mc.log_grid())
    played = []

    class Got:
        def __init__(self, mag):
            self.mag_db = mag
            self.noise_dbfs = -80.0
            self.signal_dbfs = -40.0

    def rig(border):
        def play(back, name, sink, source, wav, duration, channels,
                 sweep, fr, analyze, v, play_map, limit=None):
            played.append(v)
            db = 60.0 * math.log10(v / 0.42)
            mag = np.full(len(freqs), db)
            inb = (freqs >= 40.0) & (freqs <= 90.0)
            mag[inb] -= 2.0 * max(0.0, 60.0 * math.log10(v / border))
            return None, -22.0 + db, False, Got(mag)
        return play

    class Back:
        def moratorium_begin(self, *a, **k):
            pass

        def moratorium_end(self, *a, **k):
            pass

    real_backend = level_run.pw_backend.backend
    real_rung = level_run._play_rung
    level_run.pw_backend.backend = lambda: Back()
    try:
        level_run._play_rung = rig(0.55)
        rungs = level_run.headroom_map({"name": "x"}, {"name": "y"}, 2,
                                       0.42, sink_name="x", freqs=freqs)
        lv = sorted(r["level"] for r in rungs)
        # it did not stop at the border it found around 55%
        assert lv[-1] > 0.80
        # and above the descent the rungs are an even ladder, so the
        # border is located to one step without any closing in. The
        # first strides are the descent and are deliberately coarse:
        # they exist to reach where a listener plays and to give the
        # reading a quiet reference, not to resolve anything.
        steps = [60.0 * math.log10(b / a) for a, b in zip(lv, lv[1:])]
        fine = steps[level_run.MAP_DOWN_STEPS:]
        assert max(fine) - min(fine) < 0.3
    finally:
        level_run._play_rung = real_rung
        level_run.pw_backend.backend = real_backend

def test_a_silent_capture_does_not_send_the_ramp_climbing():
    """SILENCE IS NOT QUIETNESS. analyze_take reports -120 dBFS for a
    channel that is digitally silent, and the ramp's arithmetic then
    sees a hundred decibels of room and asks for the whole step: his
    Tanchjim walk went 15%, 30%, 60% and would have gone on, because
    the coupler was not hearing the earphone at all.

    Doubling into an earphone is the accident this ramp was rewritten
    to prevent. A silent capture creeps instead, and two silent probes
    end the walk -- no volume fixes a microphone that is not in the
    path."""
    ctl = level_run.AutoLevel()
    ctl.observe(0.15, -120.0, None, False)
    assert ctl.next_volume(0.15) < 0.18          # creeping, not doubling

    heard = level_run.AutoLevel()
    heard.observe(0.15, -45.0, 30.0, False)
    assert heard.next_volume(0.15) > 0.25        # a real quiet probe climbs

    freqs = np.asarray(mc.log_grid())
    played = []

    class Got:
        def __init__(self):
            self.mag_db = np.zeros(len(freqs))
            self.snr_db = 2.0
            self.thd_db = np.full(len(freqs), -20.0)
            self.thd_noise_db = np.full(len(freqs), -20.0)

    def silent(back, name, sink, source, wav, duration, channels,
               sweep, fr, analyze, v, play_map, limit=None):
        played.append(v)
        return None, -120.0, False, Got()

    class Back:
        def moratorium_begin(self, *a, **k):
            pass

        def moratorium_end(self, *a, **k):
            pass

    real_backend = level_run.pw_backend.backend
    real_rung = level_run._play_rung
    level_run.pw_backend.backend = lambda: Back()
    level_run._play_rung = silent
    try:
        with pytest.raises(RuntimeError):
            level_run.hunt({"name": "x"}, {"name": "y"}, 2,
                           sink_name="x", freqs=freqs)
        assert len(played) == 2
    finally:
        level_run._play_rung = real_rung
        level_run.pw_backend.backend = real_backend


def test_a_knob_decibel_is_not_a_decibel():
    """On a sink with a volume scale of its own the delivered gain
    outruns the asked one: his JBL answers AVRCP's 128 steps and
    arrived 7.0 dB louder for 4.1 asked, 1.72 to one.

    A wall that predicts its landing from the knob therefore lands
    somewhere else, and the bolder the stride the worse it is: two of
    his rigs came back at 0.0 dBFS, clipped, from a step computed to
    reach exactly -2.0. The walk measures the ratio as it goes, and
    before it has one it assumes the worst it has ever seen."""
    freqs = np.asarray(mc.log_grid())
    peaks = []

    class Got:
        def __init__(self, mag):
            self.mag_db = mag
            self.noise_dbfs = -80.0
            self.signal_dbfs = -40.0

    def bluetooth(start, pk0, gain_ratio):
        """A sink that delivers `gain_ratio` dB for every knob dB."""
        def play(back, name, sink, source, wav, duration, channels,
                 sweep, fr, analyze, v, play_map, limit=None):
            db = 60.0 * math.log10(v / start) * gain_ratio
            peaks.append(pk0 + db)
            return None, pk0 + db, False, \
                Got(np.full(len(freqs), db))
        return play

    class Back:
        def moratorium_begin(self, *a, **k):
            pass

        def moratorium_end(self, *a, **k):
            pass

    real_backend = level_run.pw_backend.backend
    real_rung = level_run._play_rung
    level_run.pw_backend.backend = lambda: Back()
    try:
        level_run._play_rung = bluetooth(0.73, -9.8, 1.72)
        level_run.headroom_map({"name": "x"}, {"name": "y"}, 2, 0.73,
                               sink_name="x", freqs=freqs)
        # nothing was played past the capture ceiling
        assert max(peaks) <= level_run.AUTO_PEAK_CEIL + 0.1
    finally:
        level_run._play_rung = real_rung
        level_run.pw_backend.backend = real_backend


def test_the_map_begins_below_the_search_not_at_it():
    """The search settles at the loudest level a take can be made at.
    A listener plays much quieter, because the correction stands in
    between: on his iLoud, with a preamp of -17.5 and his taste layer,
    a knob at 85% delivers the equivalent of 58% at 50 Hz and 47% at
    80 -- while the map ran from 66% up, so almost the whole range he
    uses lay BELOW the quietest rung, where a map says nothing.

    And the reference matters as much as the range: every rung is read
    against the first, whose loss is therefore zero BY DEFINITION.
    Starting at the search's level made the loudest level in the
    profile the thing everything else was believed against."""
    assert level_run.MAP_BELOW_DB > 0
    start = 0.66 * 10.0 ** (-level_run.MAP_BELOW_DB / 60.0)
    assert 0.40 < start < 0.45
    # and the budget reaches back up past where the search settled
    top = start * 10.0 ** (level_run.MAP_STEP_DB
                           * (level_run.MAP_MAX_RUNGS - 1) / 60.0)
    assert top > 0.66


def test_the_map_measures_its_own_scatter():
    """A loss has to clear the disagreement between two sweeps to be
    worth believing, and that number used to come from the profile's
    TAKES -- which tied a map to a measurement it has nothing to do
    with, and threw the map away when a hand ran only the search.

    A map is a property of the rig. It plays its base rung twice and
    measures the scatter itself, in the same conditions as the loss it
    gates: 0.05 dB on a quiet chain here, 0.37 on a noisy one."""
    freqs = np.asarray(mc.log_grid())
    rng = np.random.default_rng(3)

    class Got:
        def __init__(self, mag):
            self.mag_db = mag
            self.noise_dbfs = -80.0
            self.signal_dbfs = -40.0

    def rig(noise):
        def play(back, name, sink, source, wav, duration, channels,
                 sweep, fr, analyze, v, play_map, limit=None):
            db = 60.0 * math.log10(v / 0.4)
            mag = np.full(len(freqs), db) + rng.normal(0, noise,
                                                       len(freqs))
            return None, -25.0 + db, False, Got(mag)
        return play

    class Back:
        def moratorium_begin(self, *a, **k):
            pass

        def moratorium_end(self, *a, **k):
            pass

    real_backend = level_run.pw_backend.backend
    real_rung = level_run._play_rung
    level_run.pw_backend.backend = lambda: Back()
    try:
        level_run._play_rung = rig(0.05)
        quiet = level_run.headroom_map({"name": "x"}, {"name": "y"}, 2,
                                       0.4, sink_name="x", freqs=freqs,
                                       max_rungs=4)
        level_run._play_rung = rig(0.4)
        noisy = level_run.headroom_map({"name": "x"}, {"name": "y"}, 2,
                                       0.4, sink_name="x", freqs=freqs,
                                       max_rungs=4)
    finally:
        level_run._play_rung = real_rung
        level_run.pw_backend.backend = real_backend

    def median(rungs):
        a = np.array([np.nan if x is None else float(x)
                      for x in rungs[0]["scatter_db"]], float)
        return float(np.nanmedian(a))

    assert median(quiet) < median(noisy)
    # and only the base carries it -- the others are read against it
    assert all(r.get("scatter_db") is None for r in quiet[1:])
    # WHERE A RIG MAKES NO SOUND the two sweeps compare two noises,
    # and the difference is whatever the room felt like: his iLoud
    # read 0.06 dB across the band and 33.95 at the edges of the grid.
    # The gate is closed there anyway, but a number that size sitting
    # in a profile is a trap for whoever takes its maximum.
    a = np.array([np.nan if x is None else float(x)
                  for x in quiet[0]["scatter_db"]], float)
    assert np.nanmax(a) < 2.0


# --- a map outlives the takes it was walked beside --------------------

def _rung(level, n=4):
    return {"level": level, "mag_db": [0.0] * n, "stopped_by": None}


def test_a_map_in_its_own_home_is_read():
    prof = {"passport": {"FL": {"rungs": [_rung(0.3), _rung(0.5)]}}}
    got = level_run.maps_of(prof)
    assert list(got) == ["FL"] and len(got["FL"]) == 2


def test_a_map_in_an_old_session_block_is_still_read():
    """Profiles written before the move must not go blind."""
    prof = {"measurement": {"sessions": {
        "s1": {"headroom": {"FR": [_rung(0.4)]}}}}}
    assert list(level_run.maps_of(prof)) == ["FR"]


def test_the_pseudo_session_is_read_too():
    """An earlier cut had nowhere to put a map when the profile had no
    session, so it keyed one 'headroom' -- and the window's reader has
    stepped over it ever since, because it looks for a block WITH a
    headroom key rather than a block that IS one."""
    prof = {"measurement": {"sessions": {
        "headroom": {"FL": [_rung(0.2), _rung(0.6)]}}}}
    assert len(level_run.maps_of(prof)["FL"]) == 2


def test_the_new_home_wins_over_an_old_block():
    prof = {"passport": {"FL": {"rungs": [_rung(0.9)]}},
            "measurement": {"sessions": {
                "s1": {"headroom": {"FL": [_rung(0.1), _rung(0.2)]}}}}}
    got = level_run.maps_of(prof)["FL"]
    assert len(got) == 1 and got[0]["level"] == 0.9


def test_a_passport_survives_what_kills_a_session():
    """The reason for the move, in one court. remove_takes prunes any
    session with no takes left, so a map stored inside one died the
    moment its takes were deleted -- and one was lost exactly so."""
    prof = {"passport": {"FL": {"rungs": [_rung(0.5)]}},
            "measurement": {"takes": [], "sessions": {}}}
    assert level_run.maps_of(prof)["FL"]


def test_a_profile_with_no_map_reads_as_none():
    assert level_run.maps_of({"measurement": {"sessions": {}}}) == {}
    assert level_run.maps_of({}) == {}


# --- a passport walked on another rig ----------------------------------
#
# The names are his: the M62's first input before and after it was
# renamed, and the earphones of two of his profiles.

M62_IN1 = "alsa_input.usb-Topping_M62-00.HiFi__In1__source"
M62_MIC1 = "alsa_input.usb-Topping_M62-00.HiFi__Mic1__source"
ATVEL = "bluez_output.70_5A_6F_6B_E0_6A.1"
LIBERTY = "bluez_output.F4_9D_8A_C4_5C_76.1"


def _walked(**cond):
    was = {"sink": ATVEL, "source": M62_MIC1, "route": "IN 1",
           "capture_gain": None, "capture_channel": 0}
    was.update(cond)
    return {"rungs": [_rung(0.2)], "conditions": was}


def _now(**cond):
    cur = {"sink": ATVEL, "source": M62_MIC1, "route": "IN 1",
           "capture_channel": 0}
    cur.update(cond)
    return cur


def test_a_passport_walked_on_the_rig_in_the_window_fits():
    prof = {"passport": {"FL": _walked(), "FR": _walked()}}
    assert level_run.passport_drift(
        prof, {"FL": _now(), "FR": _now()}) == {}


def test_a_passport_says_what_differs():
    """Six of his passports name the input by the name it had before
    the rename, so the node they were walked with is not the one the
    picker offers today."""
    prof = {"passport": {"FL": _walked(source=M62_IN1),
                         "FR": _walked(sink=LIBERTY)}}
    assert level_run.passport_drift(
        prof, {"FL": _now(), "FR": _now()}) == {
            "FL": {"microphone"}, "FR": {"output"}}


def test_another_jack_is_another_microphone():
    prof = {"passport": {"FL": _walked(route="IN 2")}}
    assert level_run.passport_drift(prof, {"FL": _now()}) == {
        "FL": {"microphone"}}


def test_a_column_is_compared_on_the_same_microphone_only():
    """Column 0 of another card is another wire whatever its number."""
    prof = {"passport": {"FL": _walked(capture_channel=1)}}
    assert level_run.passport_drift(prof, {"FL": _now()}) == {
        "FL": {"column"}}
    prof = {"passport": {"FL": _walked(capture_channel=1,
                                       source=M62_IN1)}}
    assert level_run.passport_drift(prof, {"FL": _now()}) == {
        "FL": {"microphone"}}


def test_what_either_side_cannot_say_is_no_difference():
    """A passport written before its conditions were, a condition it
    holds as None, a gain nobody compares and a target the window hears
    through no column claim nothing."""
    prof = {"passport": {"FL": {"rungs": [_rung(0.2)]},
                         "FR": _walked(route=None,
                                       capture_gain=[0.5, "hardware"])}}
    assert level_run.passport_drift(
        prof, {"FL": _now(sink=LIBERTY),
               "FR": _now(route="IN 2", capture_channel=None)}) == {}


def test_the_microphone_is_judged_by_the_identity_it_is_given():
    """The window hands its take rows' law, the node past its usb
    instance tail: a replugged rig is still the one that walked."""
    a = "alsa_input.usb-miniDSP_UMIK-2_00000-00.analog-stereo"
    b = "alsa_input.usb-miniDSP_UMIK-2_00001-00.analog-stereo"
    prof = {"passport": {"FL": _walked(source=a)}}
    now = {"FL": _now(source=b)}
    assert level_run.passport_drift(prof, now) == {"FL": {"microphone"}}
    assert level_run.passport_drift(
        prof, now, rig=lambda n: n.replace("_00001-", "_00000-")) == {}


def test_the_line_names_the_passport_when_every_map_moved():
    assert level_run.drift_words(
        {"FL": {"microphone"}, "FR": {"microphone"}}, ["FL", "FR"]) == (
            "the passport was walked with another microphone, so this "
            "level is yours until it is walked again")


def test_the_line_names_the_channel_when_one_moved():
    assert level_run.drift_words({"FR": {"output"}}, ["FL", "FR"]) == (
        "FR's passport was walked on another output, so this level is "
        "yours until it is walked again")


def test_the_line_says_each_difference_once():
    both = {"output", "microphone"}
    assert level_run.drift_words({"FL": both, "FR": set(both)},
                                 ["FL", "FR"]) == (
        "the passport was walked on another output and with another "
        "microphone, so this level is yours until it is walked again")


def test_channels_that_moved_apart_are_told_apart():
    drift = {"FL": {"output"}, "FR": {"column"}, "C": {"column"}}
    assert level_run.drift_words(drift, ["FL", "FR", "C", "LFE"]) == (
        "FL's passport was walked on another output and the passports "
        "of FR and C were walked through another capture channel, so "
        "this level is yours until they are walked again")


def test_no_line_while_every_passport_fits():
    assert level_run.drift_words({}, ["FL", "FR"]) is None


# --- rebuilding from a chosen rung ------------------------------------

def test_rolling_back_drops_everything_above():
    """A map is a STACK. Each rung is read against the ones below it
    and the step to the next comes from the last pair, so a rung
    pulled from the middle leaves a hole that can only be refilled at
    a level nobody recorded, in a seating nobody checked."""
    got = [{"level": 0.1}, {"level": 0.2}, {"level": 0.3},
           {"level": 0.4}]
    assert [r["level"] for r in level_run.rolled_back(got, 2)] == \
        [0.1, 0.2]
    assert level_run.rolled_back(got, 0) == []
    assert len(level_run.rolled_back(got, 99)) == 4
    assert level_run.rolled_back(None, 3) == []


def test_rolling_back_sorts_by_level_not_by_arrival():
    got = [{"level": 0.3}, {"level": 0.1}, {"level": 0.2}]
    assert [r["level"] for r in level_run.rolled_back(got, 2)] == \
        [0.1, 0.2]


class _Got:
    def __init__(self, mag):
        self.mag_db = mag
        self.noise_dbfs = -80.0
        self.signal_dbfs = 0.0


def _rig(played, head_db=30.0, start=0.4, bump=0.0):
    def play(back, name, sink, source, wav, duration, channels,
             sweep, fr, analyze, v, play_map, limit=None):
        played.append(round(float(v), 4))
        db = 60.0 * math.log10(v / start)
        return None, -head_db + db, False, _Got(
            np.full(len(fr), db + bump))
    return play


def _fake_backend(monkeypatch, play):
    class Back:
        def moratorium_begin(self, *a, **k):
            pass

        def moratorium_end(self, *a, **k):
            pass
    monkeypatch.setattr(level_run.pw_backend, "backend", lambda: Back())
    monkeypatch.setattr(level_run, "_play_rung", play)


def test_a_rebuild_keeps_what_was_below_and_climbs_from_it(monkeypatch):
    freqs = np.array([100.0, 1000.0, 10000.0])
    played = []
    _fake_backend(monkeypatch, _rig(played))
    first = level_run.headroom_map({"name": "x"}, {"name": "y"}, 2, 0.4,
                                   sink_name="x", freqs=freqs,
                                   max_rungs=4)
    kept = level_run.rolled_back(first, 2)
    played.clear()
    got = level_run.headroom_map({"name": "x"}, {"name": "y"}, 2, 0.4,
                                 sink_name="x", freqs=freqs,
                                 max_rungs=4, have=kept)
    assert [r["level"] for r in got[:2]] == [r["level"] for r in kept]
    assert len(got) > len(kept)
    assert min(played) >= min(r["level"] for r in kept)


def test_a_rig_that_moved_refuses_to_be_built_on(monkeypatch):
    """Rungs from two seatings look exactly like a rig that gave out,
    and a map's rungs are never repeated, so nothing downstream could
    notice. The kept top is played again and has to agree."""
    freqs = np.array([100.0, 1000.0, 10000.0])
    played = []
    _fake_backend(monkeypatch, _rig(played))
    first = level_run.headroom_map({"name": "x"}, {"name": "y"}, 2, 0.4,
                                   sink_name="x", freqs=freqs,
                                   max_rungs=3)
    assert first[0]["scatter_db"] is not None
    _fake_backend(monkeypatch, _rig(played, bump=9.0))
    with pytest.raises(level_run.SeatingChanged):
        level_run.headroom_map({"name": "x"}, {"name": "y"}, 2, 0.4,
                               sink_name="x", freqs=freqs,
                               max_rungs=6,
                               have=level_run.rolled_back(first, 1))


def test_a_rebuild_from_a_rung_above_the_base_is_checked_too(monkeypatch):
    """Only the base carries a scatter, so a kept top rung above it
    had none of its own and the check let it through: a rig that had
    moved by 9 dB was built on. It is judged against the base's
    scatter, as every reading above the base is."""
    freqs = np.array([100.0, 1000.0, 10000.0])
    played = []
    _fake_backend(monkeypatch, _rig(played))
    first = level_run.headroom_map({"name": "x"}, {"name": "y"}, 2, 0.4,
                                   sink_name="x", freqs=freqs,
                                   max_rungs=3)
    kept = level_run.rolled_back(first, 2)
    assert kept[-1]["scatter_db"] is None      # the rung above the base
    _fake_backend(monkeypatch, _rig(played, bump=9.0))
    with pytest.raises(level_run.SeatingChanged):
        level_run.headroom_map({"name": "x"}, {"name": "y"}, 2, 0.4,
                               sink_name="x", freqs=freqs,
                               max_rungs=6, have=kept)
    _fake_backend(monkeypatch, _rig(played))   # sitting where it was
    got = level_run.headroom_map({"name": "x"}, {"name": "y"}, 2, 0.4,
                                 sink_name="x", freqs=freqs,
                                 max_rungs=6, have=kept)
    assert len(got) > len(kept)


def test_a_kept_rung_with_no_scatter_is_built_on_without_a_check(
        monkeypatch):
    freqs = np.array([100.0, 1000.0, 10000.0])
    played = []
    _fake_backend(monkeypatch, _rig(played))
    first = level_run.headroom_map({"name": "x"}, {"name": "y"}, 2, 0.4,
                                   sink_name="x", freqs=freqs,
                                   max_rungs=3)
    old = [dict(r, scatter_db=None) for r in first[:1]]
    _fake_backend(monkeypatch, _rig(played, bump=9.0))
    got = level_run.headroom_map({"name": "x"}, {"name": "y"}, 2, 0.4,
                                 sink_name="x", freqs=freqs,
                                 max_rungs=6, have=old)
    assert len(got) > len(old)




# --- finished or interrupted ------------------------------------------

def test_a_walk_that_ended_on_its_own_terms_is_finished():
    """Eleven rungs of a walk that ran out of capture and eleven of a
    walk somebody stopped look exactly alike on the picture, and only
    the second is missing the rungs that would have answered the
    question the map exists for."""
    for what in ("capture", "knob", "rungs"):
        got = [{"level": 0.2}, {"level": 0.4, "stopped_by": what}]
        assert level_run.map_state(got) == (True, what)


def test_a_walk_somebody_stopped_is_not():
    got = [{"level": 0.2}, {"level": 0.4, "stopped_by": "asked"}]
    assert level_run.map_state(got) == (False, "asked")


def test_the_word_is_read_off_the_loudest_rung():
    """Order on disk is not guaranteed, and the walk puts the word on
    the rung it stopped at, which is the loudest one."""
    a = [{"level": 0.4, "stopped_by": "capture"}, {"level": 0.2}]
    b = [{"level": 0.2}, {"level": 0.4, "stopped_by": "capture"}]
    assert level_run.map_state(a) == level_run.map_state(b) == \
        (True, "capture")
    # a word on a quieter rung is not the end of the walk
    c = [{"level": 0.2, "stopped_by": "capture"}, {"level": 0.4}]
    assert level_run.map_state(c) == (False, None)


def test_a_map_with_no_word_claims_nothing():
    """Maps walked before the reason was recorded carry none. What is
    not known is not claimed, so they read as unfinished."""
    assert level_run.map_state([{"level": 0.2}, {"level": 0.4}]) == \
        (False, None)
    assert level_run.map_state([]) == (False, None)
    assert level_run.map_state(None) == (False, None)


def test_a_walk_records_why_it_stopped(monkeypatch):
    freqs = np.array([100.0, 1000.0, 10000.0])
    played = []
    _fake_backend(monkeypatch, _rig(played, head_db=6.0))
    got = level_run.headroom_map({"name": "x"}, {"name": "y"}, 2, 0.4,
                                 sink_name="x", freqs=freqs,
                                 max_rungs=8)
    done, what = level_run.map_state(got)
    assert done and what == "capture"


# --- the level every channel still follows -----------------------------

def _rungs(levels, loss_from=None, n=200, ppo=96, A=0.05, floor=0.1):
    """A ladder whose steps arrive in full, or fall short from a given
    rung upward.

    Its base carries a scatter, because that is what a map is read
    against now: the response slopes across the band so the base's own
    SNR spans it, which is what lets one rung fit the model.
    """
    out = []
    slope = [45.0 - 90.0 * i / (n - 1) for i in range(n)]
    for j, lv in enumerate(levels):
        mag = [j * 4.0 + sl for sl in slope]
        if loss_from is not None and j >= loss_from:
            for i in range(n // 3):        # the bottom third gives way
                mag[i] -= 3.0 * (j - loss_from + 1)
        r = {"level": lv, "peak_dbfs": -40.0 + j * 4.0,
             "heard_offset_db": -40.0, "mag_db": mag,
             "stopped_by": "capture" if j == len(levels) - 1 else None}
        if j == 0:
            r["scatter_db"] = [
                math.sqrt((A * 10.0 ** (-(m + 40.0) / 20.0)) ** 2
                          + floor ** 2) for m in mag]
        out.append(r)
    return out


def test_a_rig_that_follows_all_the_way_tops_out_at_its_last_rung():
    got = _rungs([0.10, 0.16, 0.25, 0.40])
    assert level_run.linear_top(got) == 0.40


def test_a_rig_that_gives_way_tops_out_below_it():
    """The step it did not deliver is where following stopped."""
    got = _rungs([0.10, 0.16, 0.25, 0.40], loss_from=2)
    assert level_run.linear_top(got) == 0.16


def test_the_working_level_is_set_by_the_weaker_channel():
    """One sink, one knob, so the takes of one canvas share a level:
    it is the quietest of the tops, and a rig whose sides differ is
    decided by its weaker one."""
    maps = {"FL": _rungs([0.10, 0.16, 0.25, 0.40]),
            "FR": _rungs([0.10, 0.16, 0.25, 0.40], loss_from=2)}
    assert level_run.working_level(maps) == (0.16, "FR", "top")


def test_an_unfinished_map_does_not_set_a_level():
    """A walk somebody stopped is missing the rungs that would have
    said where following ends."""
    got = _rungs([0.10, 0.16, 0.25, 0.40])
    got[-1]["stopped_by"] = "asked"
    assert level_run.working_level({"FL": got}) == (None, None, None)


def test_no_map_names_no_level():
    assert level_run.working_level({}) == (None, None, None)
    assert level_run.working_level(None) == (None, None, None)


def test_the_step_is_read_from_the_capture_peak_not_the_knob():
    """A knob decibel is not a decibel: his JBL answered 8 and 11 dB
    to a 4 dB ask, and a fictitious ask makes a fictitious verdict."""
    got = _rungs([0.10, 0.16, 0.25, 0.40])
    for r in got:                       # the knob lies, the peak does not
        r["level"] = 0.10 + 0.001 * got.index(r)
    assert level_run.linear_top(got) == got[-1]["level"]


def test_a_step_the_device_did_not_take_is_not_a_failure():
    """His Liberty 5 answers Bluetooth's own scale in jumps: rungs
    arrived at -24.1, -20.0, -20.1, -16.0, -16.0 dBFS, so every other
    one landed where the rung below it already was. Judged pair by
    pair the second of each such pair delivers nothing and reads as
    the rig giving out, and a rig that followed to the top of its walk
    came back with a working level of 41% instead of 75%."""
    peaks = [-24.06, -19.96, -20.10, -15.97, -16.01, -11.90,
             -7.92, -7.94, -4.97, -2.89]
    lv = [0.3786, 0.4088, 0.4414, 0.4766, 0.5146, 0.5557, 0.6,
          0.6479, 0.6995, 0.7554]
    got = []
    for j, (v, pk) in enumerate(zip(lv, peaks)):
        n = 200
        slope = [45.0 - 90.0 * i / (n - 1) for i in range(n)]
        r = {"level": v, "peak_dbfs": pk, "heard_offset_db": -40.0,
             "mag_db": [pk - peaks[0] + sl for sl in slope],
             "stopped_by": "capture" if j == len(lv) - 1 else None}
        if j == 0:
            r["scatter_db"] = [
                math.sqrt((0.05 * 10.0 ** (-(m + 40.0) / 20.0)) ** 2
                          + 0.1 ** 2) for m in r["mag_db"]]
        got.append(r)
    assert level_run.linear_top(got) == 0.7554


def test_the_reference_stays_put_until_the_asking_adds_up():
    """Under MIN_READABLE_STEP nothing is asked, so nothing can be
    answered: the rung is carried and the comparison waits."""
    got = _rungs([0.10, 0.11, 0.16, 0.25])
    for r, pk in zip(got, (-40.0, -39.9, -36.0, -32.0)):
        r["peak_dbfs"] = pk
    assert level_run.linear_top(got) == 0.25


def test_knee_at_the_end_of_overlapping_small_steps():
    rungs = _rungs([0.40, 0.44, 0.48, 0.52])
    # Each broadband step buys 1.8 dB. The low band buys 1.8, 0.9,
    # then 0.1 dB. The last two together cross the shortfall threshold.
    for rung, broadband, low in zip(rungs, [0, 1.8, 3.6, 5.4],
                                    [0, 1.8, 2.7, 2.8]):
        rung["mag_db"] = [low if i < 80 else broadband for i in range(200)]
    assert level_run.knee_of(rungs) == 0.48


def test_a_walk_hands_over_its_rungs_as_it_takes_them(monkeypatch):
    """A map used to appear all at once when the walk ended, so a hand
    watching a rig climb had a blank canvas for a minute -- and the
    whole point of drawing rungs is to see a bad one while there is
    still a walk to stop."""
    freqs = np.array([100.0, 1000.0, 10000.0])
    played, seen = [], []
    _fake_backend(monkeypatch, _rig(played))
    got = level_run.headroom_map({"name": "x"}, {"name": "y"}, 2, 0.4,
                                 sink_name="x", freqs=freqs,
                                 max_rungs=4,
                                 on_step=lambda rs: seen.append(len(rs)))
    # one handover per rung, each carrying every rung so far
    assert seen == list(range(1, len(got) + 1))


def test_the_handover_carries_a_copy(monkeypatch):
    """The list handed over must not be the walk's own, or a caller
    holding it would watch its rungs change under it."""
    freqs = np.array([100.0, 1000.0, 10000.0])
    played, kept = [], []
    _fake_backend(monkeypatch, _rig(played))
    level_run.headroom_map({"name": "x"}, {"name": "y"}, 2, 0.4,
                           sink_name="x", freqs=freqs, max_rungs=3,
                           on_step=kept.append)
    assert [len(x) for x in kept] == list(range(1, len(kept) + 1))


def test_a_base_sweep_that_lost_a_whole_level_is_not_kept(monkeypatch):
    """One walk came back with 26 dB between the two sweeps of its
    base, its correction still engaged for the first. Measured, two
    sweeps of a rung differ by tenths of a decibel."""
    freqs = np.array([100.0, 1000.0, 10000.0])
    played = []
    calls = {"n": 0}

    def rig(back, name, sink, source, wav, duration, channels,
            sweep, fr, analyze, v, play_map, limit=None):
        played.append(round(float(v), 4))
        calls["n"] += 1
        db = 60.0 * math.log10(v / 0.4)
        # the FIRST sweep of all is 26 dB down, as his was
        drop = 26.0 if calls["n"] == 1 else 0.0
        return None, -30.0 + db - drop, False, _Got(
            np.full(len(fr), db - drop))
    _fake_backend(monkeypatch, rig)
    rungs = level_run.headroom_map({"name": "x"}, {"name": "y"}, 2, 0.4,
                                   sink_name="x", freqs=freqs,
                                   max_rungs=3)
    base = rungs[0]
    # the good sweep is the one kept, so the base is NOT 26 dB down
    assert base["mag_db"][0] > -1.0
    assert base["peak_dbfs"] == -30.
    # and its scatter is the honest zero, not 26
    assert max(base["scatter_db"]) < 1.0


def test_two_agreeing_base_sweeps_are_left_alone(monkeypatch):
    freqs = np.array([100.0, 1000.0, 10000.0])
    played = []
    _fake_backend(monkeypatch, _rig(played))
    rungs = level_run.headroom_map({"name": "x"}, {"name": "y"}, 2, 0.4,
                                   sink_name="x", freqs=freqs,
                                   max_rungs=3)
    assert rungs[0]["scatter_db"] is not None
    assert max(rungs[0]["scatter_db"]) < 0.001


# --- what a bin's reading is worth, measured rather than assumed ------

def _scatter_rung(A, floor, n=400, lo_snr=-15.0, hi_snr=60.0, seed=5):
    """A rung whose two sweeps disagree the way the model says."""
    rng = random.Random(seed)
    snr = [lo_snr + (hi_snr - lo_snr) * i / (n - 1) for i in range(n)]
    off = -70.0
    return {"heard_offset_db": off,
            "mag_db": [off + s for s in snr],
            "scatter_db": [
                math.sqrt((A * 10.0 ** (-s / 20.0)) ** 2 + floor ** 2)
                * math.exp(rng.gauss(0, 0.15)) for s in snr]}


def test_the_model_is_recovered_from_one_rung():
    """One rung is enough because its own SNR spans sixty decibels
    across frequency; the base of a walk is the quietest there is,
    which is why it is the one played twice."""
    A, F = level_run.scatter_model(_scatter_rung(7.0, 0.10))
    assert 4.0 < A < 12.0
    assert 0.05 < F < 0.20


def test_a_coupler_fits_almost_no_noise_term():
    """On a coupler the error of a rung-to-rung difference does not
    grow down to an SNR of minus fifteen: a deconvolution spreads
    stationary noise and concentrates the sweep."""
    A, F = level_run.scatter_model(_scatter_rung(0.05, 0.10))
    assert A < 1.0


def test_a_rung_that_never_saw_a_low_snr_gets_the_floor_alone():
    """A is what the scatter does as the signal falls away; a curve
    that never goes there cannot constrain it. It used to get no model
    at all, and with the margin read per bin against the measured
    floor that refused the cleanest walk a rig can make -- his Origin,
    37 dB above its noise in every bin, came back with no top, no knee
    and no verdict. Every rung of a walk is at least as far from its
    noise as the base, so no bin is ever asked about at a margin the
    base did not see: the floor alone is the model, A pinned to zero.
    """
    A, F = level_run.scatter_model(_scatter_rung(7.0, 0.10, lo_snr=25.0))
    assert A == 0.0
    assert 0.05 < F < 0.5


def test_scatter_kept_only_where_heard_still_yields_a_floor():
    """Scatter kept only where the base was heard has no quiet end by
    construction; that too is a walk that never went quiet."""
    r = _scatter_rung(7.0, 0.10)
    r["scatter_db"] = [None if s < 10 else v
                       for s, v in zip(
                           [m - r["heard_offset_db"] for m in r["mag_db"]],
                           r["scatter_db"])]
    A, F = level_run.scatter_model(r)
    assert A == 0.0 and F > 0


def test_the_gate_follows_the_scatter_not_the_ratio():
    """Same bins, same SNR, two different evenings: the coupler's are
    worth reading and the room's are not."""
    n = 60
    prev = np.zeros(n)
    cur = np.full(n, 4.0)
    heard = np.full(n, 2.0)               # two decibels over the noise
    quiet = level_run.expected_scatter((0.05, 0.10), heard)
    loud = level_run.expected_scatter((7.0, 0.10), heard)
    _s1, ok1 = level_run.shortfall(prev, cur, heard, 4.0, None, 96.0,
                                   scatter=quiet)
    _s2, ok2 = level_run.shortfall(prev, cur, heard, 4.0, None, 96.0,
                                   scatter=loud)
    assert ok1.all() and not ok2.any()


def test_the_descent_is_coarse_and_the_climb_is_fine(monkeypatch):
    """The rungs below the search's level are there to reach where a
    listener plays and to give the reading a quiet reference; neither
    wants resolution. Thinning his own two ladders from 2 dB to 6
    below that level left every channel on the level it had."""
    freqs = np.array([100.0, 1000.0, 10000.0])
    played = []
    _fake_backend(monkeypatch, _rig(played, head_db=40.0, start=0.2))
    level_run.headroom_map({"name": "x"}, {"name": "y"}, 2, 0.2,
                           sink_name="x", freqs=freqs, max_rungs=8)
    pairs = [round(60 * math.log10(b / a), 1)
             for a, b in zip(played, played[1:]) if b > a]
    coarse = pairs[:level_run.MAP_DOWN_STEPS]
    fine = pairs[level_run.MAP_DOWN_STEPS:]
    assert coarse and all(d >= level_run.MAP_DOWN_STEP_DB - 0.1
                          for d in coarse)
    assert fine and all(d <= level_run.MAP_STEP_DB + 0.1 for d in fine)


def test_the_boundary_is_counted_and_not_compared(monkeypatch):
    """The walk came back 12.2, 15.4, 19.4, 24.4, 26.3 -- three coarse
    strides and one fine rung before the ceiling -- while the walk
    before it, same rig, had four fine ones. The descent used to end
    where the level passed the one the search settled at, and with a
    12 dB descent in 6 dB strides the third rung lands EXACTLY there:
    which side of it a float falls on decided the shape of the map.

    Counted, the answer cannot depend on where the search sat."""
    freqs = np.array([100.0, 1000.0, 10000.0])
    seen = []
    for start in (0.2, 0.2001, 0.19999, 0.31, 0.117):
        played = []
        _fake_backend(monkeypatch, _rig(played, head_db=40.0,
                                        start=start))
        level_run.headroom_map({"name": "x"}, {"name": "y"}, 2, start,
                               sink_name="x", freqs=freqs, max_rungs=9)
        pairs = [round(60 * math.log10(b / a), 1)
                 for a, b in zip(played, played[1:]) if b > a]
        seen.append(pairs[:level_run.MAP_DOWN_STEPS + 1])
    for got in seen:
        assert got[:level_run.MAP_DOWN_STEPS] == \
            [level_run.MAP_DOWN_STEP_DB] * level_run.MAP_DOWN_STEPS
        assert got[level_run.MAP_DOWN_STEPS] <= level_run.MAP_STEP_DB
    assert len({tuple(g) for g in seen}) == 1






def test_a_rebuild_does_not_measure_the_rung_it_kept(monkeypatch):
    """The loop plays wherever v stands, and seeding v with the kept
    top made the walk measure that level a second time and append it:
    his rebuilt map came back with two rungs at 12%."""
    freqs = np.array([100.0, 1000.0, 10000.0])
    played = []
    _fake_backend(monkeypatch, _rig(played))
    first = level_run.headroom_map({"name": "x"}, {"name": "y"}, 2, 0.4,
                                   sink_name="x", freqs=freqs,
                                   max_rungs=5)
    kept = level_run.rolled_back(first, 2)
    got = level_run.headroom_map({"name": "x"}, {"name": "y"}, 2, 0.4,
                                 sink_name="x", freqs=freqs,
                                 max_rungs=5, have=kept)
    lv = [round(r["level"], 6) for r in got]
    assert len(lv) == len(set(lv)), "a level was measured twice: %s" % lv
    assert lv[:2] == [round(r["level"], 6) for r in kept]


def test_a_rebuild_from_inside_the_coarse_part_keeps_the_shape(
        monkeypatch):
    """His case. The boundary between the coarse descent and the fine
    climb is the level the search settled at; a rebuild that guesses
    it from the rungs it kept is right only when the chosen rung is
    above the boundary. Choose one inside the coarse part and
    everything above it comes back fine: seven rungs became twelve."""
    freqs = np.array([100.0, 1000.0, 10000.0])
    played = []
    _fake_backend(monkeypatch, _rig(played, head_db=40.0, start=0.12))
    first = level_run.headroom_map({"name": "x"}, {"name": "y"}, 2, 0.12,
                                   sink_name="x", freqs=freqs,
                                   max_rungs=12)
    assert len(first) >= 5
    # a rung inside the COARSE part
    keep = level_run.rolled_back(first, level_run.MAP_DOWN_STEPS)
    again = level_run.headroom_map({"name": "x"}, {"name": "y"}, 2, 0.12,
                                   sink_name="x", freqs=freqs,
                                   max_rungs=12, have=keep)
    assert len(again) == len(first), \
        "%d rungs became %d" % (len(first), len(again))
    for a, b in zip(first, again):
        assert abs(a["level"] - b["level"]) < 2e-4


def test_a_rebuild_keeps_the_shape_wherever_it_starts(monkeypatch):
    """Coarse or fine follows from a rung's POSITION, so a rebuild
    from any rung -- inside the coarse part or above it -- lands on
    the same ladder. Two earlier cuts passed a boundary LEVEL here,
    one guessed and one recorded, and both were answering a question
    a count does not raise."""
    freqs = np.array([100.0, 1000.0, 10000.0])
    played = []
    _fake_backend(monkeypatch, _rig(played, head_db=40.0, start=0.12))
    first = level_run.headroom_map({"name": "x"}, {"name": "y"}, 2, 0.12,
                                   sink_name="x", freqs=freqs,
                                   max_rungs=12)
    for keep_n in (1, 2, 3, len(first) - 1):
        keep = level_run.rolled_back(first, keep_n)
        again = level_run.headroom_map(
            {"name": "x"}, {"name": "y"}, 2, 0.12, sink_name="x",
            freqs=freqs, max_rungs=12, have=keep)
        assert len(again) == len(first), \
            "from %d kept: %d rungs became %d" % (keep_n, len(first),
                                                  len(again))
        for a, b in zip(first, again):
            # levels are stored rounded, and the walk re-derives them
            # from the kept ones -- a ten-thousandth is the grid, not
            # a difference in shape
            assert abs(a["level"] - b["level"]) < 2e-4

def test_every_sweep_of_a_walk_is_announced_first(monkeypatch):
    """A level is worth knowing while it can still be refused, so the
    announcement comes BEFORE the sound. The seating sweep of a
    rebuild went out silent, and the base's second sweep with it: a
    hand watching saw a sweep begin with no level and no step."""
    freqs = np.array([100.0, 1000.0, 10000.0])
    played, said = [], []

    def rig(back, name, sink, source, wav, duration, channels,
            sweep, fr, analyze, v, play_map, limit=None):
        # every sweep must have been announced before it plays
        assert len(said) >= len(played) + 1, \
            "sweep %d played unannounced" % (len(played) + 1)
        played.append(round(float(v), 4))
        db = 60.0 * math.log10(v / 0.4)
        return None, -30.0 + db, False, _Got(np.full(len(fr), db))
    _fake_backend(monkeypatch, rig)
    first = level_run.headroom_map(
        {"name": "x"}, {"name": "y"}, 2, 0.4, sink_name="x",
        freqs=freqs, max_rungs=4,
        on_level=lambda v, i: said.append((round(v, 4), i)))
    said.clear()
    played.clear()
    level_run.headroom_map(
        {"name": "x"}, {"name": "y"}, 2, 0.4, sink_name="x",
        freqs=freqs, max_rungs=4,
        have=level_run.rolled_back(first, 2),
        on_level=lambda v, i: said.append((round(v, 4), i)))
    assert said, "a rebuild announced nothing at all"


def test_a_sweep_that_is_not_a_rung_says_what_it_is(monkeypatch):
    """Two sweeps announced identically say nothing about why the
    second one is sounding, and there are two of them for two
    different reasons: a fresh walk plays its base twice at ONE level
    to measure the scatter, and a rebuild replays the kept top at ITS
    level to check the seating. Announced as bare numbers, the first
    reads as a stutter and the second as one step at two volumes."""
    freqs = np.array([100.0, 1000.0, 10000.0])
    played, said = [], []
    _fake_backend(monkeypatch, _rig(played))
    first = level_run.headroom_map(
        {"name": "x"}, {"name": "y"}, 2, 0.4, sink_name="x",
        freqs=freqs, max_rungs=4,
        on_level=lambda v, i: said.append((round(v, 4), i)))
    # the base is played twice at ONE level, and the second says why
    assert said[0][0] == said[1][0]
    assert said[0][1] == 1 and said[1][1] == "scatter"
    assert all(isinstance(i, int) for _v, i in said[2:])

    said.clear()
    played.clear()
    level_run.headroom_map(
        {"name": "x"}, {"name": "y"}, 2, 0.4, sink_name="x",
        freqs=freqs, max_rungs=4,
        have=level_run.rolled_back(first, 2),
        on_level=lambda v, i: said.append((round(v, 4), i)))
    # the seating sweep names itself and does not take a step number
    assert said[0][1] == "seating"
    assert said[1][0] > said[0][0] and said[1][1] == 1


def test_the_last_rung_may_be_shorter_than_the_nominal_step():
    """One walk cleared the old threshold by 0.01 dB and took seven
    rungs; the next missed by 0.07 and took six, same rig and same
    ceiling. A step has to be readable, not equal to the nominal one.
    """
    from perdeviceeq import level_run as L

    assert L.MAP_TOP_STEP_DB < L.MIN_READABLE_STEP

    # his own two walks, at the rung before the ceiling
    exact = [(0.2332, -6.11), (0.2518, -4.06)]
    took = L._next_step_db(exact, 0.2518, -4.06, 6, 2.0, L.AUTO_PEAK_CEIL)
    assert took >= L.MAP_TOP_STEP_DB          # 2.01 of room: taken before too

    exact = [(0.2332, -6.01), (0.2518, -3.97)]
    short = L._next_step_db(exact, 0.2518, -3.97, 6, 2.0, L.AUTO_PEAK_CEIL)
    assert short < L.MIN_READABLE_STEP        # 1.93: refused before
    assert short >= L.MAP_TOP_STEP_DB         # and taken now
    assert 1.8 < short < 2.0

    # but a rung a hair from its neighbour still adds nothing
    exact = [(0.26, -2.60), (0.27, -2.30)]
    none = L._next_step_db(exact, 0.27, -2.30, 7, 2.0, L.AUTO_PEAK_CEIL)
    assert none < L.MAP_TOP_STEP_DB


def test_the_base_is_built_from_its_pair():
    """Every line of the fan is a rung minus the base, so whatever is
    in that ONE recording is copied into every line and survives every
    rebuild -- and it is the one rung the reading cannot name. The
    pair is the cure, and it costs no sound: where the two sweeps
    agree they are averaged, where one carries an event the quieter
    wins, because an event adds energy.
    """
    import numpy as np
    from perdeviceeq import level_run as L

    n = 400
    truth = np.linspace(-20.0, -30.0, n)
    rng = np.random.default_rng(7)
    a = truth + rng.normal(0, 0.02, n)
    b = truth + rng.normal(0, 0.02, n)
    # a click during the first sweep: ringing over a dozen bins
    a[200:214] += np.array([0.4, 1.1, 2.6, 4.0, 3.1, 1.9, 1.0,
                            2.2, 3.4, 2.0, 1.1, 0.6, 0.3, 0.15])

    mag = L.blend_base(a, b)

    # the event leaves no reference behind rather than a guess
    assert float(np.max(np.abs(a - truth))) > 3.0
    assert np.isnan(mag[203:210]).all()
    good = ~np.isnan(mag)
    assert float(np.max(np.abs(mag[good] - truth[good]))) < 0.25
    # away from the event the pair is averaged, not picked
    quiet = np.ones(n, bool)
    quiet[190:225] = False
    assert np.allclose(mag[quiet], 0.5 * (a + b)[quiet])
    # and the noise of the base falls, which is the whole point
    assert (float(np.sqrt(np.mean((mag[quiet] - truth[quiet]) ** 2)))
            < float(np.sqrt(np.mean((a[quiet] - truth[quiet]) ** 2))))


def test_a_rebased_analysis_passes_everything_else_through():
    from perdeviceeq import level_run as L

    class Got:
        mag_db = [1.0, 2.0]
        snr_db = 44.0
        noise_dbfs = -70.0

    r = L._Rebased(Got(), [9.0, 9.0])
    assert r.mag_db == [9.0, 9.0]
    assert r.snr_db == 44.0 and r.noise_dbfs == -70.0


def test_a_dropout_is_not_answered_by_taking_the_quieter():
    """His FR base: ten bins around 1.37 kHz, down to -3.36 dB,
    present in one sweep of the pair and not the other. An event that
    REMOVES energy is as real as one that adds it, and the rule that
    took the quieter picked the damaged sweep every time."""
    import numpy as np
    from perdeviceeq import level_run as L

    n = 200
    truth = np.full(n, -23.0)
    a = truth.copy()
    b = truth.copy()
    a[100:110] -= np.array([1.0, 1.3, 1.8, 2.5, 3.2, 3.4, 2.5, 1.2, 0.6, 0.3])

    mag = L.blend_base(a, b)
    hurt = np.isnan(mag)
    assert hurt[103:107].all()               # the deep bins have no reference
    assert not hurt[:90].any() and not hurt[130:].any()
    # and nothing anywhere is the damaged value
    good = ~hurt
    assert float(np.max(np.abs(mag[good] - truth[good]))) < 0.3


def test_the_event_scale_is_local_not_a_constant():
    """A fresh pair agrees to hundredths everywhere, so a constant was
    about right. The seating sweep is hours from the base it is
    compared with, and half a decibel of seating drift in the treble
    is ordinary -- against a whole-band median it looked like a
    dropout and blanked the top of the band."""
    import numpy as np
    from perdeviceeq import level_run as L

    n = 958                      # the real grid, 20 Hz to 20 kHz
    f = np.array([20.0 * 2 ** (i / 96) for i in range(n)])
    rng = np.random.default_rng(11)
    a = np.full(n, -23.0) + rng.normal(0, 0.01, n)
    b = np.full(n, -23.0) + rng.normal(0, 0.01, n)
    # ordinary seating drift, smooth and only up top
    b += np.clip(0.9 * (np.log10(f) - np.log10(3000.0)), 0, None)
    # and one real hole, ten bins wide, in the quiet middle
    a[560:570] -= np.array([0.8, 1.4, 2.2, 3.0, 3.4, 3.1, 2.3, 1.3, 0.7, 0.3])

    mag = L.blend_base(a, b)
    gone = np.isnan(mag)
    assert gone[562:568].all(), "the hole must lose its reference"
    top = f > 6000
    assert not gone[top].any(), "smooth drift is not an event"
    assert int(gone.sum()) < 20


def test_a_search_is_remembered_as_records_in_the_order_played():
    """A search whose sweeps left no record was a black box. Each
    probe now carries its curve, and the search rides to the passport
    beside the rungs, in the order it was played."""
    from perdeviceeq import level_run as L

    ps = [L.Probe(volume=0.15, peak_dbfs=-30.0, snr_db=40.0, thd_pct=0.2,
                  thd_bound=1.0, margin_db=12.0, clipped=False,
                  phase="up", step=1, verdict="quiet",
                  mag_db=[-30.0, -30.5], heard_offset_db=-70.0,
                  floor_db=[-40.0, -41.0]),
          L.Probe(volume=0.30, peak_dbfs=-12.0, snr_db=48.0, thd_pct=2.0,
                  thd_bound=1.0, margin_db=6.0, clipped=False,
                  phase="up", step=2, verdict="loud",
                  mag_db=[-12.0, -12.4], heard_offset_db=-70.0,
                  floor_db=[-48.0, -47.0])]
    rec = L.probe_records(ps)
    assert [r["step"] for r in rec] == [1, 2]
    assert [r["verdict"] for r in rec] == ["quiet", "loud"]
    assert rec[0]["mag_db"] == [-30.0, -30.5]
    assert rec[1]["level"] == 0.30 and rec[1]["peak_dbfs"] == -12.0
    assert L.probe_records(None) == []


def _fader_ladder(steps, knee_after=None, n=200):
    """A map climbing by `steps` decibels; with `knee_after`, a rig
    that runs out in the bass first from that rung on: the low third
    of the band falls behind while the rest still climbs -- the only
    kind of knee a step read from the curve's own rise can see, and
    the kind every rig here has shown."""
    slope = [45.0 - 90.0 * i / (n - 1) for i in range(n)]
    out, up = [], 0.0
    for j, d in enumerate([0.0] + list(steps)):
        up += d
        lost = (0.0 if knee_after is None or j <= knee_after
                else 1.5 * (j - knee_after))
        r = {"level": 0.12 * 10.0 ** (up / 60.0), "peak_dbfs": -30.0 + up,
             "heard_offset_db": -40.0,
             "mag_db": [up + s - (lost if i < n // 3 else 0.0)
                        for i, s in enumerate(slope)],
             "stopped_by": "capture" if j == len(steps) else None}
        if j == 0:
            r["scatter_db"] = [0.1] * n
        out.append(r)
    return out


def test_the_fader_carries_the_recording_level_not_the_loudest_rung():
    """Linear to 26%, no knee found, and the fader stood at 26 --
    "checked this far" read as "may go this far". The level is the
    search's answer, capped by a knee when the map found one below
    it, with a fine step of margin."""
    from perdeviceeq import level_run as L

    ladder = _fader_ladder
    clean = ladder([6.0, 6.0, 2.0, 2.0, 2.0, 2.0])
    top = max(r["level"] for r in clean)
    # no knee: the search's answer stands, and the top does not
    lvl, who, why = L.working_level({"FL": clean}, 96, {"FL": 0.19})
    assert abs(lvl - 0.19) < 1e-9 and (who, why) == ("FL", "answer")
    assert L.knee_of(clean, 96) is None
    # no search remembered: the old behaviour, the top
    lvl, _, why = L.working_level({"FL": clean}, 96, None)
    assert abs(lvl - top) < 1e-9 and why == "top"
    # a knee below the search's answer caps it, a fine step under
    bent = ladder([6.0, 6.0, 2.0, 2.0, 2.0, 2.0], knee_after=2)
    knee = L.knee_of(bent, 96)
    assert knee is not None and knee < top
    lvl, _, why = L.working_level({"FL": bent}, 96, {"FL": 0.90})
    assert abs(lvl - knee * 10.0 ** (-L.KNEE_MARGIN_DB / 60.0)) < 1e-9
    assert why == "knee"
    # one fader for both channels, and with no knee the louder wins
    lvl, who, _ = L.working_level({"FL": clean, "FR": clean}, 96,
                                  {"FL": 0.19, "FR": 0.20})
    assert abs(lvl - 0.20) < 1e-9 and who == "FR"
    # but a knee on either side caps the whole fader
    lvl, who, _ = L.working_level({"FL": clean, "FR": bent}, 96,
                                  {"FL": 0.90, "FR": 0.90})
    assert abs(lvl - knee * 10.0 ** (-L.KNEE_MARGIN_DB / 60.0)) < 1e-9
    assert who == "FR"


def test_a_knee_caps_the_fader_whatever_the_channels_are_called():
    """The channels were read in the order of their names, a knee
    capping what had been read so far, so a louder answer met after a
    capped channel lifted the fader back over that channel's knee:
    the bent side sorted first, the clean side's 20% stood above its
    knee; the same maps the other way round gave the knee."""
    clean = _fader_ladder([6.0, 6.0, 2.0, 2.0, 2.0, 2.0])
    bent = _fader_ladder([6.0, 6.0, 2.0, 2.0, 2.0, 2.0], knee_after=2)
    cap = (level_run.knee_of(bent, 96)
           * 10.0 ** (-level_run.KNEE_MARGIN_DB / 60.0))
    assert cap < 0.19
    for capped, louder in (("FL", "FR"), ("FR", "FL")):
        lvl, who, why = level_run.working_level(
            {capped: bent, louder: clean}, 96, {capped: 0.19, louder: 0.20})
        assert abs(lvl - cap) < 1e-9 and (who, why) == (capped, "knee")


def test_the_margin_is_per_bin_from_the_floor():
    """One broadband number called the base of a ladder deaf across
    the middle of the band: 8 dB of margin by its arithmetic against
    45 by the floor the analysis had already measured."""
    import numpy as np
    from perdeviceeq import level_run as L

    rec = {"mag_db": [-26.5, -26.5, None, -30.0],
           "heard_offset_db": -34.8,
           "floor_db": [-45.0, -8.0, -45.0, None]}
    m = L.margin_of(rec)
    assert abs(m[0] - 45.0) < 1e-9          # the floor, not the sum
    assert abs(m[1] - 8.0) < 1e-9
    assert np.isnan(m[2])                    # no magnitude, no margin
    # where the harmonic measurement stopped, the nearest measured
    # floor stands in: the top octave is heard, not blanked
    assert abs(m[3] - 45.0) < 1e-9
    # without a floor the old broadband arithmetic is what there is
    old = {"mag_db": [-26.5], "heard_offset_db": -34.8}
    assert abs(L.margin_of(old)[0] - 8.3) < 1e-9
    # padded to a requested width with nothing
    assert len(L.margin_of(rec, 6)) == 6 and np.isnan(L.margin_of(rec, 6)[5])


def _knob_rig(played, start=0.15):
    """A rig that follows its knob: peak, SNR and curve all rise with
    the level, the distortion floor stays far under the signal, so
    the search brackets and closes on its own."""
    def play(back, name, sink, source, wav, duration, channels,
             sweep, fr, analyze, v, play_map, limit=None):
        played.append(round(float(v), 4))
        db = 60.0 * math.log10(v / start)
        n = len(fr)
        got = types.SimpleNamespace(
            mag_db=np.full(n, db), thd_db=np.full(n, -60.0 + db),
            thd_noise_db=np.full(n, -95.0), snr_db=45.0 + db,
            noise_dbfs=-85.0, signal_dbfs=-40.0 + db)
        peak = -40.0 + db
        return None, peak, peak >= 0.0, got
    return play


def test_a_search_resumed_from_its_record_goes_on_where_it_stood(
        monkeypatch):
    """His ask: rebuild from a step of the search, the way a ladder
    is rebuilt from a rung. The controller is a pure function of what
    it was shown, so the probes of a recorded search, shown to a
    fresh one in order, put it where it stood after them -- and the
    speakers hear nothing of that. From step 3 the search plays
    exactly the levels it played from step 3 the first time and
    settles where it settled; replayed whole, it settles without a
    sound."""
    freqs = np.asarray(mc.log_grid())
    played = []
    _fake_backend(monkeypatch, _knob_rig(played))
    args = ({"name": "x"}, {"name": "y"}, 2)
    kw = dict(sink_name="x", freqs=freqs)
    vol, probes = level_run.hunt(*args, **kw)
    assert vol is not None and len(probes) >= 3
    whole = list(played)
    recs = level_run.probe_records(probes)
    # the record carries what the controller was shown
    assert all(k in recs[0] for k in
               ("snr_db", "clipped", "thd_bound", "margin_db"))

    played.clear()
    vol2, rest = level_run.hunt(*args, replay=recs[:2], **kw)
    assert played == whole[2:]
    assert [p.step for p in rest] == list(range(3, len(recs) + 1))
    assert abs(vol2 - vol) < 1e-9
    assert level_run.probe_records(rest) == recs[2:]

    played.clear()
    vol3, none = level_run.hunt(*args, replay=recs, **kw)
    assert played == [] and none == []
    assert abs(vol3 - vol) < 1e-9


def test_a_probe_and_a_rung_are_one_record():
    """Two builders with two copies of the same rounding, one of
    which had lost the broadband offset: a probe never carried
    heard_offset_db because the analysis has no such attribute. One
    record now, and both halves of a walk read it."""
    got = types.SimpleNamespace(
        mag_db=np.array([1.234, float("nan"), -2.0]),
        thd_noise_db=np.array([-70.04, -71.0, float("nan")]),
        noise_dbfs=-80.0, signal_dbfs=-30.5)
    rec = level_run.sweep_record(0.123456, -12.345, got)
    assert rec == {"level": 0.1235, "peak_dbfs": -12.35,
                   "heard_offset_db": -49.5,
                   "floor_db": [-70.0, -71.0, None],
                   "mag_db": [1.23, None, -2.0],
                   "capture_gain": None}
    rec = level_run.sweep_record(0.123456, -12.345, got,
                                 (0.1, "hardware"))
    assert rec["capture_gain"] == [0.1, "hardware"]


def test_every_sweep_of_a_walk_records_the_gain_it_was_heard_at():
    """His question: what happens when the rungs of one map were taken
    at different sensitivities -- kept by a rebuild from an earlier
    run, or changed by a walker once the microphone runs out. The gain
    is asked for once each sweep is over and rides on that sweep's
    record, the search's and the map's alike, so a gain changed in the
    middle of a walk is on the record from the sweep it changed in."""
    freqs = np.asarray(mc.log_grid())
    card = {"gain": [0.1, "hardware"], "played": 0, "at": None}

    class Got:
        def __init__(self, db):
            self.mag_db = np.full(len(freqs), db)
            self.noise_dbfs = -80.0
            self.signal_dbfs = -40.0
            self.snr_db = 45.0
            self.thd_db = np.full(len(freqs), -70.0)
            self.thd_noise_db = np.full(len(freqs), -90.0)

    def play(back, name, sink, source, wav, duration, channels,
             sweep, fr, analyze, v, play_map, limit=None):
        card["played"] += 1
        if card["played"] == card["at"]:          # the walker moves it
            card["gain"] = [0.2, "hardware"]
        db = 60.0 * math.log10(v / 0.3)
        return None, -30.0 + db, False, Got(db)

    class Back:
        def moratorium_begin(self, *a, **k):
            pass

        def moratorium_end(self, *a, **k):
            pass

    def gain_of():
        return list(card["gain"])

    real_backend = level_run.pw_backend.backend
    real_rung = level_run._play_rung
    level_run.pw_backend.backend = lambda: Back()
    level_run._play_rung = play
    try:
        card["at"] = 2
        _vol, probes = level_run.hunt({"name": "x"}, {"name": "y"}, 2,
                                      sink_name="x", freqs=freqs,
                                      gain_of=gain_of)
        assert len(probes) >= 2
        assert [p.capture_gain for p in probes] == (
            [[0.1, "hardware"]] + [[0.2, "hardware"]] * (len(probes) - 1))
        assert [r["capture_gain"] for r in
                level_run.probe_records(probes)] == \
            [p.capture_gain for p in probes]

        # the map: the base is played twice and is one rung, so the
        # fourth sweep is the third rung
        card.update(gain=[0.1, "hardware"], played=0, at=4)
        rungs = level_run.headroom_map({"name": "x"}, {"name": "y"}, 2,
                                       0.1, sink_name="x", freqs=freqs,
                                       gain_of=gain_of)
        assert len(rungs) >= 3
        assert [r["capture_gain"] for r in rungs] == (
            [[0.1, "hardware"]] * 2
            + [[0.2, "hardware"]] * (len(rungs) - 2))

        # nobody asked, nothing claimed
        rungs = level_run.headroom_map({"name": "x"}, {"name": "y"}, 2,
                                       0.1, sink_name="x", freqs=freqs)
        assert {repr(r["capture_gain"]) for r in rungs} == {"None"}
    finally:
        level_run._play_rung = real_rung
        level_run.pw_backend.backend = real_backend


# ---- where two sweeps that should be the same are not ----------------

def _shelf(freqs, db=3.9, corner=300.0, top=400.0):
    """A plateau below `corner`, gone by `top`: the shape his Liberty's
    leakage compensation switches on and off."""
    f = np.asarray(freqs, float)
    return np.where(f < corner, db,
                    np.where(f < top, db * np.log(top / f) / np.log(top / corner),
                             0.0))


def test_a_shelf_a_quarter_of_the_band_wide_is_named():
    """One median over the whole band ignores a shelf that three
    quarters of the bins know nothing about; read by thirds of an
    octave the shelf is named, band by band, and the bands are called
    by their names."""
    freqs = np.asarray(mc.log_grid())
    n = len(freqs)
    diff = _shelf(freqs) + np.random.default_rng(2).normal(0, 0.02, n)
    heard = np.ones(n, bool)
    scatter = np.full(n, 0.05)
    # the whole-band median does not see it
    assert abs(float(np.median(diff))) < 0.5
    bands = level_run.disagreement(diff, heard, scatter, 96)
    assert bands and bands[0][0] == 20.0
    # the plateau and the transition band both clear a bar of 0.15
    assert level_run.band_words(bands) == "20\u2013400 Hz"
    assert all(abs(b[2]) > b[3] for b in bands)
    # nothing is named where the sweeps agree to their own scatter
    quiet = np.random.default_rng(3).normal(0, 0.02, n)
    assert level_run.disagreement(quiet, heard, scatter, 96) == []
    # the caller's floor holds the bar up where the scale is tiny
    assert level_run.disagreement(diff * 0.4, heard, scatter, 96,
                                  floor=2.0) == []
    # bins not heard do not vote
    deaf = np.zeros(n, bool)
    assert level_run.disagreement(diff, deaf, scatter, 96) == []
    # names join their neighbours
    assert level_run.band_words([(100.0, 125.0, 1, 0), (125.0, 160.0, 1, 0),
                                 (1000.0, 1250.0, 1, 0)]) == \
        "100\u2013160 Hz, 1\u20131.25 kHz"
    assert level_run.band_words([(800.0, 1000.0, 1, 0)]) == "800 Hz\u20131 kHz"


def test_the_seating_check_reads_by_thirds():
    """A base replayed with the device in its other state -- 3.9 dB
    below 300 Hz, nothing above -- passed the old check: the median
    of all its bins moved by a tenth. It is refused now, and the
    refusal says where; a replay a decibel off everywhere, under the
    map's own readable step, is still the same seating."""
    freqs = np.asarray(mc.log_grid())
    n = len(freqs)
    base = {"level": 0.12, "mag_db": [0.0] * n, "scatter_db": [0.05] * n,
            "heard_offset_db": -40.0}
    other = _shelf(freqs)
    with pytest.raises(level_run.SeatingChanged) as why:
        level_run._check_seating(base, other, ppo=96)
    assert "20\u2013315 Hz" in str(why.value)
    level_run._check_seating(base, np.full(n, 1.0), ppo=96)   # a decibel: the map's floor
    level_run._check_seating(base, np.zeros(n), ppo=96)


def test_rebuild_checks_shape_under_a_common_level_shift():
    # Hane FL after reseating. No third moved by a full 2 dB step.
    freqs = np.asarray(mc.log_grid())
    n = len(freqs)
    base = {"mag_db": [0.0] * n, "heard_offset_db": -40.0}
    scatter = [0.02] * n
    replay = np.full(n, 0.26)
    shifted = (freqs >= 8000) & (freqs < 10000)
    replay[shifted] -= 1.28
    with pytest.raises(level_run.SeatingChanged, match="shape.*1.28 dB.*8–10 kHz"):
        level_run._check_seating(base, replay, scatter=scatter)

    # Uniform drift still has the original limit.
    level_run._check_seating(base, np.full(n, 1.5), scatter=scatter)
    with pytest.raises(level_run.SeatingChanged):
        level_run._check_seating(base, np.full(n, 2.5), scatter=scatter)

    # Don't count a noisy band or one below the replay's noise margin.
    level_run._check_seating(base, replay, scatter=[0.5] * n)
    margin = np.where(shifted, 5.0, 40.0)
    level_run._check_seating(base, replay, scatter=scatter, replay_margin=margin)
    level_run._check_seating(base, replay, scatter=scatter, replay_margin=margin * 0)


def test_retry_stops_at_a_shifted_notch_before_playing_the_next_step(monkeypatch):
    # Hane FL, step 8. The two sides of the moving dip pulled the
    # signed median of the 63–80 Hz band back below 1 dB.
    freqs = mc.log_grid()
    n = len(freqs)
    # Replay minus kept response, rounded to hundredths around the dip.
    delta = np.full(n, -.01)
    delta[152:187] = [
        .79, .86, .93, 1.01, 1.08, 1.17, 1.25, 1.34, 1.44, 1.53,
        1.61, 1.65, 1.62, 1.50, 1.32, 1.07, .77, .43, .04, -.38,
        -.81, -1.19, -1.48, -1.68, -1.78, -1.82, -1.80, -1.74, -1.63,
        -1.49, -1.31, -1.13, -.94, -.79, -.66]
    kept = [{"level": .20, "peak_dbfs": -20., "scatter_db": [.05] * n},
            {"level": .3077, "peak_dbfs": -8., "mag_db": [0.] * n,
             "heard_offset_db": -60., "stopped_by": "interrupted"}]
    played, published = [], []

    def replay(back, name, sink, source, wav, duration, channels,
               sweep, fr, analyze, v, play_map, limit=None):
        played.append(v)
        return None, -8., False, _Got(delta)

    _fake_backend(monkeypatch, replay)
    with pytest.raises(level_run.SeatingChanged, match=r"shape.*1\.81 dB.*71\.8 Hz"):
        level_run.headroom_map("sink", {}, 1, .2, have=kept, freqs=freqs,
                               max_rungs=3, on_step=published.append)
    assert played == [.3077]
    assert not published
    assert kept[-1]["stopped_by"] == "interrupted"


@pytest.mark.parametrize("ppo", [48, 96, 192])
def test_local_seating_change_needs_a_continuous_reliable_band(ppo):
    n = len(mc.log_grid(ppo=ppo))
    base = {"mag_db": [0.] * n, "heard_offset_db": -40.}
    sc = [.02] * n
    replay = np.full(n, .75)
    # Straddle a third-octave boundary. Uniform drift is removed first.
    width = ppo // 12
    mid = 2 * ppo
    band = slice(mid - width // 2, mid + width // 2)
    replay[band] += 1.25
    with pytest.raises(level_run.SeatingChanged, match=r"shape.*1\.25 dB"):
        level_run._check_seating(base, replay, ppo=ppo, scatter=sc)

    margin = np.full(n, 40.)
    margin[mid] = 5.
    level_run._check_seating(base, replay, ppo=ppo, scatter=sc, replay_margin=margin)
    level_run._check_seating(dict(base, floor_db=(-margin).tolist()), replay,
                             ppo=ppo, scatter=sc)
    for noisy in (.5, None):
        local = sc.copy()
        local[mid] = noisy
        level_run._check_seating(base, replay, ppo=ppo, scatter=local)
    replay[mid] -= 2.5
    level_run._check_seating(base, replay, ppo=ppo, scatter=sc)
    replay[band] = .75
    replay[mid] -= 8.
    level_run._check_seating(base, replay, ppo=ppo, scatter=sc)


def test_the_running_median_is_the_loop_it_replaced():
    """A third-octave median bin by bin -- a Python loop over 958 bins
    calling np.median on a slice -- ran eleven thousand times on every
    repaint of the passport canvas, and the measure window waited on
    it to open and to switch a channel. One sort of an (n, w) view is
    the same arithmetic at once, bin for bin, NaN and short windows
    included."""
    rng = np.random.default_rng(11)

    def loop(got, w, need):
        sm = np.full(len(got), np.nan)
        for k in range(len(got)):
            seg = got[max(0, k - w // 2):k + w // 2 + 1]
            seg = seg[np.isfinite(seg)]
            if seg.size >= need:
                sm[k] = float(np.median(seg))
        return sm
    for n, w, need in ((958, 32, 10), (958, 33, 2), (5, 3, 1), (40, 64, 4),
                       (1, 3, 1)):
        x = rng.normal(0, 3, n)
        x[rng.random(n) < 0.3] = np.nan
        a = loop(x, w, need)
        b = level_run.running_median(x, w, need=need)
        assert (np.isnan(a) == np.isnan(b)).all()
        m = ~np.isnan(a)
        assert np.allclose(a[m], b[m], atol=0, rtol=0)
    # the fill value stands where the window is empty
    assert (level_run.running_median(np.full(6, np.nan), 3, fill=1.0)
            == 1.0).all()
    assert level_run.running_median(np.array([]), 3).size == 0


def test_a_room_speaker_is_not_read_at_the_edge_of_its_own_band():
    """His iLoud, walked in a room: the base pair disagrees by 2.8 dB
    below 25 Hz -- a three-inch monitor has nothing there but its
    port and the room -- and the scatter model by SNR said 1.4, so
    the bins were asked, five of them at 20 Hz read short on the
    first step, and the ladder broke at the base: working level 30%,
    takes at an SNR of 35, the correction refused. Read against the
    base's own measured scatter, three times over, the bottom is not
    asked; a real knee in the bass -- ninety bins short between 50
    and 100 Hz -- still ends the ladder where it should, and a sliver
    of nine bins at the top edge does not."""
    freqs = np.asarray(mc.log_grid())
    n = len(freqs)
    rng = np.random.default_rng(4)
    noisy = freqs < 25.0                      # the room, not the rig
    codec = freqs > 18000.0                   # nine bins of roll-off
    knee_lo = (freqs > 50.0) & (freqs < 100.0)
    levels = [0.30, 0.38, 0.48, 0.56, 0.65, 0.73]
    rungs = []
    for j, lv in enumerate(levels):
        up = 60.0 * math.log10(lv / levels[0])
        mag = np.full(n, -30.0) + up
        mag[noisy] += rng.normal(0, 2.0, noisy.sum())       # noise, every rung
        mag[:12] -= 8.0 * j                                 # a notch deepening at 20 Hz
        if j >= 4:
            mag[knee_lo] -= 3.0 * (j - 3)                     # the limiter
        if j >= 2:
            mag[codec] -= 1.2 * (j - 1)                       # the codec's edge
        r = {"level": lv, "peak_dbfs": -25.0 + up, "heard_offset_db": -50.0,
             "mag_db": list(mag),
             "stopped_by": "capture" if j == len(levels) - 1 else None}
        if j == 0:
            sc = np.full(n, 0.03)
            sc[noisy] = np.abs(rng.normal(0, 2.8, noisy.sum()))
            r["scatter_db"] = list(sc)
        rungs.append(r)
    assert level_run.linear_top(rungs) == 0.56
    # and with a quiet bottom the same sliver of five short bins at
    # 20 Hz is a sliver, not a region
    quiet = [dict(r) for r in rungs]
    quiet[0] = dict(quiet[0], scatter_db=[0.03] * n)
    for j, r in enumerate(quiet):
        m = np.array(r["mag_db"])
        m[noisy] = -30.0 + 60.0 * math.log10(r["level"] / levels[0])
        m[:12] -= 8.0 * j
        r["mag_db"] = list(m)
    assert level_run.linear_top(quiet) == 0.56


def test_search_gain_belongs_to_the_answer_not_the_last_probe():
    rec = {"settled": .19, "conditions": {"capture_gain": [.8, "hardware"]},
           "probes": [{"level": .19, "verdict": "quiet", "capture_gain": [.06, None]},
                      {"level": .19, "verdict": "ok", "capture_gain": [.1002, "hardware"]},
                      {"level": .18, "verdict": "quiet", "capture_gain": [.3, None]}]}
    assert level_run.search_gain(rec) == 10
    rec["settled"] = .18999
    assert level_run.search_gain(rec) is None
    del rec["settled"]
    assert level_run.search_gain(rec) is None


@pytest.mark.parametrize("gain, expected", [
    (None, None), ([], None), ([None, "hardware"], None), ([float("nan"), None], None),
    ([1.2, None], None), ([0, None], 0), ([1., None], 100)])
def test_search_gain_never_falls_back_to_the_walk_or_a_rung(gain, expected):
    rec = {"settled": .19, "conditions": {"capture_gain": [.5, None]},
           "rungs": [{"level": .19, "capture_gain": [.2, None]}],
           "probes": [{"level": .19, "capture_gain": gain}]}
    assert level_run.search_gain(rec) == expected


def test_rebuild_stops_if_the_recorder_fails_during_the_seating_check(monkeypatch):
    kept = [{"level": .4, "peak_dbfs": -20.}]
    played = []

    def lost(back, name, sink, source, wav, duration, channels,
             sweep, fr, analyze, v, play_map, limit=None):
        played.append(v)
        raise OSError("capture lost")

    _fake_backend(monkeypatch, lost)
    with pytest.raises(OSError, match="capture lost"):
        level_run.headroom_map("sink", {}, 1, .4, have=kept)
    assert played == [.4]


def test_the_map_follows_the_measured_output_and_position():
    walks = {"FL": {"rungs": [{"level": .4}]},
             "FR": {"rungs": [{"level": .5}]}}
    p = {"passport": walks}
    positions = {"AUX0": "FL", "AUX1": "FR", "AUX2": "FL", "AUX3": None}
    assert level_run.mapped_outputs(p, "sink", positions) == {"FR": "AUX1"}
    walks["FL"]["conditions"] = {"sink": "sink", "output_channel": "AUX2"}
    assert level_run.mapped_outputs(p, "sink", positions) == {
        "FL": "AUX2", "FR": "AUX1"}
    assert level_run.mapped_outputs(p, "other", positions) == {"FR": "AUX1"}
    positions["AUX2"] = None
    assert level_run.mapped_outputs(p, "sink", positions) == {"FR": "AUX1"}
