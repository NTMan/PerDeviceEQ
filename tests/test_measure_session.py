"""In-process tests for the MeasureSession single-take API (increment 4,
part 1 of the GTK wizard).

Same fake pw-* executables as the end-to-end CLI tests, but driven as a
library -- exactly what the wizard will do: construct a session, click a
"speaker" (take(channel)), watch the fan (takes_of/spread_db), throw a
bad take away (discard), finalize one result.json per channel. The CLI
contract itself is pinned by test_measure_run.py; this file pins the
API shapes and the accumulation semantics.
"""
import json
import os
import threading
from pathlib import Path

import numpy as np
import pytest

from perdeviceeq.pde_audit import DEMO_PROFILE, chain_curve
from perdeviceeq import level_run
from perdeviceeq.config import MEASURE_KEY, STRIP
from perdeviceeq import measure_core as mc
from perdeviceeq import measure_session as ms
from perdeviceeq import sweep_io

ROOT = Path(__file__).resolve().parent.parent
SHIMS = ROOT / "tests" / "shims"

# The minimal live graph for construction-time tests that resolve at
# birth without the shim PATH: an alsa sink with a Props volume block
# and an alsa source. Tests that need subprocess behavior request the
# shim_state fixture instead.
TWO_NODE_GRAPH = [
    {"id": 1, "type": "PipeWire:Interface:Node",
     "info": {"props": {"node.name": "test_sink", "device.id": 12,
                        "media.class": "Audio/Sink",
                        "device.api": "alsa"},
              "params": {"Props": [{
                  "channelVolumes": [0.074087, 0.074087],
                  "mute": False}]}}},
    {"id": 2, "type": "PipeWire:Interface:Node",
     "info": {"props": {"node.name": "test_source",
                        "media.class": "Audio/Source",
                        "device.api": "alsa"}}},
]
F_LO_CHECK, F_HI_CHECK = 40.0, 16000.0
TOL_DB = 0.5

# any non-trivial graph string; the session must treat it as opaque
GRAPH = ("{ nodes = [ { type = builtin name = eq label = param_eq "
         "config = { filters = [ { type = bq_peaking, freq = 200, "
         "gain = 9.6, q = 2.25 } ] } } ] }")


@pytest.fixture
def shim_state(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    (state / "metadata.json").write_text(json.dumps({"test_sink": GRAPH}))
    (state / "volume.json").write_text(json.dumps({"cubic": 0.30}))
    monkeypatch.setenv("PDE_SHIM_DIR", str(state))
    monkeypatch.setenv("PDE_SHIM_REPO", str(ROOT))
    monkeypatch.setenv("PDE_SHIM_PLAY_SECONDS", "0.9")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    monkeypatch.setenv("PATH", "%s%s%s"
                       % (SHIMS, os.pathsep, os.environ["PATH"]))
    return state


def make_cfg(tmp_path, **kw):
    kw.setdefault("samples", 131072)      # 2.7 s sweep: enough for the
    return ms.SessionConfig(              # 0.5 dB closure, fast in CI
        sink="test_sink", source="test_source",
        save_dir=str(tmp_path / "takes"), **kw)


def assert_matches_chain(freqs, mag_db):
    ref = chain_curve(DEMO_PROFILE["channels"]["FL"], 48000,
                      np.asarray(freqs))
    band = (np.asarray(freqs) >= F_LO_CHECK) \
        & (np.asarray(freqs) <= F_HI_CHECK)
    err = np.asarray(mag_db, dtype=float)[band] - ref[band]
    err -= np.median(err)                 # absolute level is arbitrary
    assert np.max(np.abs(err)) < TOL_DB


# --- the fan lifecycle: take -> spread -> discard -> finalize --------------

def test_take_spread_discard_finalize(shim_state, tmp_path):
    ses = ms.MeasureSession(make_cfg(tmp_path))
    with ses:
        out1 = ses.take(0)
        assert out1.kind == "take"
        assert out1.take.id == 1
        assert out1.take.channel == 0
        assert out1.spread_db is None                 # one take, no fan yet
        assert out1.take.clipped == 0
        assert out1.take.repaired == 0
        # The shim's own ~800 ms plus the wav's pre-silence, and that
        # second term is READ rather than written down: it was 1.0 s
        # and became 1.10 when the sweep was halved, and a court that
        # spells the sum out fails on the arithmetic rather than on
        # anything it meant to guard.
        lead = 1000.0 * ms.SessionConfig.pre_silence
        assert lead + 700.0 < out1.take.delay_ms < lead + 900.0
        assert os.path.basename(out1.take.wav_path) == "take01.wav"
        assert os.path.exists(out1.take.wav_path)
        assert_matches_chain(out1.take.freq_hz, out1.take.mag_db)
        assert ses.path_clean["verified"] is True
        assert ses.path_clean["capture"]["verified"] is True

        out2 = ses.take(0)
        assert out2.take.id == 2
        assert abs(out2.take.delay_ms - out1.take.delay_ms) < 2.0
        spread = out2.spread_db
        assert spread is not None and len(spread) == len(ses.freqs)
        assert np.all(np.isfinite(spread))
        assert float(np.max(spread)) < 0.5            # synthetic: tiny fan

        # the device was named DURING the sound, its value untouched
        snap = json.loads((shim_state / "meta_at_play_1.json").read_text())
        assert snap == {"test_sink": GRAPH, MEASURE_KEY: "test_sink"}

        dropped = ses.discard(0, out1.take.id)
        assert dropped.id == 1
        assert [r.id for r in ses.takes_of(0)] == [2]
        assert ses.spread_db(0) is None               # fan collapsed
        assert os.path.exists(dropped.wav_path)       # evidence stays

        out3 = ses.take(0)
        assert out3.take.id == 3                      # ids never reused
        assert os.path.basename(out3.take.wav_path) == "take03.wav"
        assert out3.spread_db is not None

    # given back on exit: the name cleared
    assert json.loads((shim_state / "metadata.json").read_text()) \
        == {"test_sink": GRAPH, MEASURE_KEY: STRIP}
    assert ses.eq_state == {"metadata_key": "test_sink", "profile": GRAPH,
                            "bypass": True, "restored": True}

    out_json = tmp_path / "result.json"
    r = ses.finalize(0, str(out_json))
    assert out_json.exists()
    assert r["schema"] == "pde-measurement"
    assert r["takes"]["count"] == 2                   # takes 2 and 3
    assert len(r["levels"]["capture_peak_dbfs"]) == 2
    assert r["levels"]["sink_volume"] == pytest.approx(0.30, abs=1e-3)
    assert r["levels"]["auto_level"]["enabled"] is False
    assert_matches_chain(r["data"]["freq_hz"], r["data"]["mag_db_raw"])
    # the sink volume was never written
    assert not (shim_state / "volume_log.json").exists()


# --- one session, both ears: the analyzed channel is a take argument -------

def test_two_channels_accumulate_side_by_side(shim_state, tmp_path):
    ses = ms.MeasureSession(make_cfg(tmp_path, channels=2))
    with ses:
        left = ses.take(0)
        right = ses.take(1)
    assert [r.id for r in ses.takes_of(0)] == [left.take.id] == [1]
    assert [r.id for r in ses.takes_of(1)] == [right.take.id] == [2]
    out_l = tmp_path / "left.json"
    out_r = tmp_path / "right.json"
    rl = ses.finalize(0, str(out_l))
    rr = ses.finalize(1, str(out_r))
    assert out_l.exists() and out_r.exists()
    for r in (rl, rr):
        assert r["takes"]["count"] == 1
        assert len(r["levels"]["capture_peak_dbfs"]) == 1
        assert_matches_chain(r["data"]["freq_hz"], r["data"]["mag_db_raw"])


# --- auto-level: probes move the volume and are not accumulated ------------



def test_foreign_stream_refuses_in_the_constructor(shim_state, tmp_path,
                                                   monkeypatch):
    monkeypatch.setenv("PDE_SHIM_FOREIGN", "1")
    with pytest.raises(ms.RefusalError, match="firefox"):
        ms.MeasureSession(make_cfg(tmp_path))
    assert not (shim_state / "played.json").exists()  # nothing played
    assert json.loads((shim_state / "metadata.json").read_text()) \
        == {"test_sink": GRAPH}                       # bypass never engaged

    monkeypatch.setenv("PDE_SHIM_FOREIGN", "0")
    ses = ms.MeasureSession(make_cfg(tmp_path))
    with pytest.raises(ms.MeasureError, match="not entered"):
        ses.take(0)                                   # guard: no `with` yet
    assert not (shim_state / "played.json").exists()


# --- take quality classification: the single source of truth ---------------

def _q_rec(clipped=0, peak_dbfs=-10.0, snr_db=50.0, repaired=0):
    return ms.TakeRecord(id=1, channel=0, freq_hz=None, mag_db=None,
                         delay_ms=0.0, snr_db=snr_db, peak_dbfs=peak_dbfs,
                         clipped=clipped, repaired=repaired, wav_path="x")


def test_take_quality_thresholds():
    from perdeviceeq import measure_core as mc
    assert ms.take_quality(_q_rec()) == ms.TAKE_CLEAN
    # clipping is unusable, and wins over everything else
    assert ms.take_quality(_q_rec(clipped=3)) == ms.TAKE_CLIPPED
    assert ms.take_quality(
        _q_rec(clipped=3, peak_dbfs=0.0, snr_db=1.0)) == ms.TAKE_CLIPPED
    # a hot peak (at or above HOT_DBFS) is flagged, not clean
    assert ms.take_quality(_q_rec(peak_dbfs=ms.HOT_DBFS)) == ms.TAKE_FLAGGED
    assert ms.take_quality(
        _q_rec(peak_dbfs=ms.HOT_DBFS + 0.5)) == ms.TAKE_FLAGGED
    assert ms.take_quality(
        _q_rec(peak_dbfs=ms.HOT_DBFS - 0.5)) == ms.TAKE_CLEAN
    # low SNR is flagged -- by the broadband number, for a take that
    # carries no floor of its own
    assert ms.take_quality(
        _q_rec(snr_db=mc.SNR_WARN_DB - 1.0)) == ms.TAKE_FLAGGED
    assert ms.take_quality(_q_rec(snr_db=mc.SNR_WARN_DB)) == ms.TAKE_CLEAN
    # NO SNR AT ALL IS NOT A TAKE. This court used to pin the opposite
    # -- None meant "unknown, and unknown is not low, so clean" -- and
    # the field showed what that costs: a sweep aimed at a column
    # nothing came back on produced a flat line at -240 dBFS wearing a
    # green dot and counting toward three clean takes. Unknown is not
    # the same as fine.
    assert ms.take_quality(_q_rec(snr_db=None)) == ms.TAKE_SILENT
    assert ms.take_quality(
        _q_rec(snr_db=float("-inf"))) == ms.TAKE_SILENT
    # and silence wins over every other complaint: there is nothing
    # there to be hot or clipped about
    assert ms.take_quality(
        _q_rec(snr_db=None, clipped=3, peak_dbfs=0.0)) == ms.TAKE_SILENT
    # a repaired single-sample glitch stays clean
    assert ms.take_quality(_q_rec(repaired=1)) == ms.TAKE_CLEAN


# --- finalize(cal=): per-channel calibration override ----------------------

def test_finalize_cal_override_per_channel(shim_state, tmp_path):
    import numpy as np
    flat = tmp_path / "flat.txt"
    flat.write_text("20 0.0\n1000 0.0\n20000 0.0\n")
    tilt = tmp_path / "tilt.txt"                 # -6 dB by 20 kHz
    tilt.write_text("20 0.0\n1000 -3.0\n20000 -6.0\n")
    ses = ms.MeasureSession(make_cfg(tmp_path, cal=str(flat)))
    with ses:
        ses.take(0)
    # explicit override wins over cfg.cal
    r_flat = ses.finalize(0, str(tmp_path / "f.json"), cal=str(flat))
    r_tilt = ses.finalize(0, str(tmp_path / "t.json"), cal=str(tilt))
    assert os.path.basename(r_flat["cal_file"]) == "flat.txt"
    assert os.path.basename(r_tilt["cal_file"]) == "tilt.txt"
    # same capture, different cal subtracted -> raw curves differ, and the
    # pre-cal magnitude is identical (only the cal application changed)
    raw_flat = np.asarray(r_flat["data"]["mag_db_raw"], dtype=float)
    raw_tilt = np.asarray(r_tilt["data"]["mag_db_raw"], dtype=float)
    assert float(np.max(np.abs(raw_flat - raw_tilt))) > 2.0
    unc_flat = np.asarray(r_flat["data"]["mag_db_uncal"], dtype=float)
    unc_tilt = np.asarray(r_tilt["data"]["mag_db_uncal"], dtype=float)
    assert float(np.max(np.abs(unc_flat - unc_tilt))) < 1e-9
    # no cal argument falls back to the session's cfg.cal (flat here)
    r_default = ses.finalize(0, str(tmp_path / "d.json"))
    assert os.path.basename(r_default["cal_file"]) == "flat.txt"


# --- start_volume (apply a remembered level) and relevel() -----------------

def test_start_volume_is_what_sweeps_play_at(shim_state, tmp_path):
    ses = ms.MeasureSession(make_cfg(tmp_path, start_volume=0.5))
    with ses:
        assert ses._v_cur == pytest.approx(0.5)



def test_take_analyze_column_decoupled(shim_state, tmp_path):
    # analyze capture column 1 but store the take under profile channel 0
    ses = ms.MeasureSession(make_cfg(tmp_path, channels=2))
    with ses:
        out = ses.take(0, analyze=1)
        assert out.kind == "take"
        assert len(ses.takes_of(0)) == 1
        assert ses.takes_of(1) == []


def test_a_take_records_the_gain_its_caller_put_on(shim_state, tmp_path):
    """The window puts the gain on the card right before a take and
    says what it put; the take records that, not what the graph shows
    a moment later. A caller that set nothing -- the command line --
    still gets the graph's reading (the shim's source stands at 100%)."""
    ses = ms.MeasureSession(make_cfg(tmp_path))
    with ses:
        told = ses.take(0, capture_gain=[0.42, "hardware"])
        read = ses.take(0)
    assert told.take.capture_gain == [0.42, "hardware"]
    assert tuple(read.take.capture_gain) == (1.0, "software")


def test_cli_take_uses_the_recorded_column_on_the_active_route(shim_state, tmp_path,
                                                             monkeypatch):
    ses = ms.MeasureSession(make_cfg(tmp_path, channels=2))
    with ses:
        # The shim's node reports unity. The jack has separate gains.
        routes = [dict(name="line", description="Line", active=True,
                       hw_volume=True, volume_base=.25, channel_volumes=[1., .125])]
        monkeypatch.setattr(ms.pw_backend, "input_routes", lambda name, dump: routes)
        rec = ses.take(0, analyze=1).take
    assert tuple(rec.capture_gain) == (.5, "analog")
    assert ses.source_ident["route"] == "Line"
    assert ses.source_ident["key"] == "test_source#line"


# --- Stop: the sweep is interruptible ------------------------------------

def test_run_take_cancelled_raises_and_stores_nothing(shim_state, tmp_path):
    """A cancel set before the sweep makes run_take raise MeasureCancelled
    and kill its children; the session captured nothing."""
    ses = ms.MeasureSession(make_cfg(tmp_path))
    with ses:
        cancel = threading.Event()
        cancel.set()
        with pytest.raises(sweep_io.MeasureCancelled):
            ms.run_take(ses.sink, ses.source, ses.wav, ses.wav_duration,
                        ses.cfg.channels, ses.sweep.fs, verify=False,
                        cancel=cancel)
        assert list(ses.takes_of(0)) == []    # nothing stored


def test_cancel_flag_is_cleared_at_each_take(shim_state, tmp_path):
    """cancel() while idle must not abort the next sweep: take() clears the
    flag as it starts, so a stray Stop is harmless."""
    ses = ms.MeasureSession(make_cfg(tmp_path))
    with ses:
        ses.cancel()                          # stray Stop, nothing playing
        out = ses.take(0)                     # must still play and capture
        assert out.kind == "take"
        assert [r.id for r in ses.takes_of(0)] == [1]

# --- level moves between takes: recorded, compensated, reported ------------

def test_gain_comp_factors_policy():
    """Align onto the quietest gain, downward only; any unknown or
    unusable gain disables the whole set (no guessing)."""
    f = ms.gain_comp_factors([0.5, 1.0, 0.25])
    assert f == [pytest.approx(0.5), pytest.approx(0.25), 1.0]
    assert ms.gain_comp_factors([0.3, 0.3]) == [1.0, 1.0]
    assert ms.gain_comp_factors([]) is None
    assert ms.gain_comp_factors([0.5, None]) is None
    assert ms.gain_comp_factors([0.5, 0.0]) is None
    assert ms.gain_comp_factors([0.5, -1.0]) is None
    assert ms.gain_comp_factors([0.5, float("nan")]) is None


def test_sink_applied_volumes_reads_props():
    dump = [{"id": 7, "type": "PipeWire:Interface:Node",
             "info": {"props": {"media.class": "Audio/Sink"},
                      "params": {"Props": [
                          {"mute": False,
                           "channelVolumes": [0.064, 0.064],
                           "softVolumes": [1.0, 1.0]}]}}}]
    cv, sv = ms.sink_applied_volumes(dump, 7)
    assert cv == [0.064, 0.064]
    assert sv == [1.0, 1.0]                   # hardware-volume shape
    assert ms.sink_applied_volumes(dump, 8) == ([], [])


def test_level_move_between_takes_is_compensated(shim_state, tmp_path):
    """The stop-crane between takes of one channel used to smear the
    mean and widen the corridor by pure bookkeeping; with the applied
    gains recorded per take, the known move is removed exactly and the
    result sits at the quietest take's level, saying so in `levels`."""
    ses = ms.MeasureSession(make_cfg(tmp_path))
    with ses:
        out1 = ses.take(0)
        assert out1.take.chan_vol == pytest.approx(0.027, rel=1e-3)
        assert out1.take.soft_vol == pytest.approx(0.027, rel=1e-3)
        ses.set_level(0.60)                   # the manual stop-crane
        out2 = ses.take(0)
        assert out2.take.soft_vol == pytest.approx(0.216, rel=1e-3)
        # +18 dB of bookkeeping is gone from the fan and the mean
        assert float(np.max(out2.spread_db)) < 0.5
        avg, sp = ses.average_and_spread(0)
        assert float(np.max(sp)) < 0.5
        shifts = ses.comp_shift_db(0)
        assert shifts[0] == pytest.approx(0.0, abs=1e-9)
        assert shifts[1] == pytest.approx(-18.062, abs=0.05)
        # one unknown gain disables compensation for the channel
        rec2 = ses._takes[0][1][0]
        rec2.soft_vol = None
        assert ses.comp_shift_db(0) is None
        assert float(np.max(ses.spread_db(0))) > 10.0
        rec2.soft_vol = 0.216
    r = ses.finalize(0, str(tmp_path / "result.json"))
    lv = r["levels"]
    assert lv["take_soft_volumes"] == [pytest.approx(0.027, rel=1e-3),
                                       pytest.approx(0.216, rel=1e-3)]
    assert lv["take_channel_volumes"] == lv["take_soft_volumes"]
    assert lv["gain_comp_db"][0] == pytest.approx(0.0, abs=1e-6)
    assert lv["gain_comp_db"][1] == pytest.approx(-18.062, abs=0.05)
    blocks = r["takes"]["linear_ir"]
    assert blocks == [out1.take.linear_ir, out2.take.linear_ir]
    assert all(b["pre_sweep_noise"]["count"] == ses.sweep.fs for b in blocks)
    a, b = [max(abs(mc.linear_ir_samples(block))) for block in blocks]
    assert b / a == pytest.approx(8., rel=.02)
    # the reference is the quietest take: its cubic, not the last level
    assert lv["sink_volume"] == pytest.approx(0.30, abs=1e-3)
    med_r = float(np.median(np.asarray(r["data"]["mag_db_raw"])))
    med_1 = float(np.median(np.asarray(out1.take.mag_db)))
    assert abs(med_r - med_1) < 0.5
    assert_matches_chain(r["data"]["freq_hz"], r["data"]["mag_db_raw"])

# --- SNR-targeted leveling: verdicts, ceiling prediction, refusal ----------




def _inject_pair(ses, ch, delta, lo_hz=0.0, hi_hz=1e9, base_id=1):
    """Two takes at one gain whose curves differ by `delta` dB inside
    [lo_hz, hi_hz) and agree elsewhere."""
    f = np.asarray(ses.freqs, float)
    m1 = np.zeros_like(f)
    m2 = m1.copy()
    m2[(f >= lo_hz) & (f < hi_hz)] += delta
    r1 = ms.TakeRecord(base_id, ch, ses.freqs, m1, 5.0, 50.0, -6.0,
                       0, 0, "a", chan_vol=0.1, soft_vol=0.1)
    r2 = ms.TakeRecord(base_id + 1, ch, ses.freqs, m2, 5.0, 50.0,
                       -6.0, 0, 0, "b", chan_vol=0.1, soft_vol=0.1)
    ses._takes[ch] = [(r1, None), (r2, None)]


def test_trusted_ceiling_follows_the_statistics(shim_state, tmp_path):
    ses = ms.MeasureSession(make_cfg(tmp_path))
    with ses:
        f_top = float(np.asarray(ses.freqs)[-1])
        assert ses.trusted_ceiling_hz() is None       # no statistics
        # identical takes: the whole band is trusted
        _inject_pair(ses, 0, 0.0)
        assert ses.trusted_ceiling_hz() == pytest.approx(f_top)
        # an HF cliff pulls the ceiling to its edge exactly
        _inject_pair(ses, 0, 8.0, lo_hz=12000.0)      # spread ~5.7 dB
        c = ses.trusted_ceiling_hz()
        assert 11000.0 <= c <= 12000.0
        # a red island mid-band is the strip's business, not the
        # ceiling's
        _inject_pair(ses, 0, 8.0, lo_hz=500.0, hi_hz=700.0)
        assert ses.trusted_ceiling_hz() == pytest.approx(f_top)
        # the ceiling is the min across measured channels
        _inject_pair(ses, 0, 0.0)
        _inject_pair(ses, 1, 8.0, lo_hz=9000.0, base_id=3)
        c = ses.trusted_ceiling_hz()
        assert 8000.0 <= c <= 9000.0


def _inject_takes(ses, ch, deltas, lo_hz, base_id=0):
    """Takes at one gain: curve k is flat plus deltas[k] above lo_hz."""
    f = np.asarray(ses.freqs, float)
    entries = []
    for k, d in enumerate(deltas):
        m = np.zeros_like(f)
        m[f >= lo_hz] += d
        entries.append((ms.TakeRecord(base_id + k + 1, ch, ses.freqs,
                                      m, 5.0,
                                      50.0, -6.0, 0, 0, str(k),
                                      chan_vol=0.1, soft_vol=0.1),
                        None))
    ses._takes[ch] = entries


def test_trust_is_earned_not_diluted(shim_state, tmp_path):
    """The observed bounce: two takes 4.5 dB apart in the highs pull
    the ceiling down, a third agreeing take SHRINKS the sample std
    under the threshold and the point estimate would trust again.
    Under the confidence bound the ceiling stays down at three,
    stays down at four, is earned back at five agreeing takes -- or
    instantly by deleting the outlier."""
    ses = ms.MeasureSession(make_cfg(tmp_path))
    with ses:
        f_top = float(np.asarray(ses.freqs)[-1])
        seq = [0.0, 4.5, 0.2, 0.1, 0.15]
        for n in (2, 3, 4):
            _inject_takes(ses, 0, seq[:n], lo_hz=15000.0)
            assert ses.trusted_ceiling_hz() < 15000.0, n
        _inject_takes(ses, 0, seq, lo_hz=15000.0)         # five takes
        assert ses.trusted_ceiling_hz() == pytest.approx(f_top)
        # deleting the outlier restores trust immediately
        _inject_takes(ses, 0, [0.0, 0.2], lo_hz=15000.0)
        assert ses.trusted_ceiling_hz() == pytest.approx(f_top)


def test_spread_driver_flags_the_outlier_only(shim_state, tmp_path):
    """LOO: the take whose removal raises the ceiling gets flagged;
    evenly spread scatter flags nothing (deleting any one take fixes
    nothing); two takes are never judged; across channels the best
    single improvement wins."""
    ses = ms.MeasureSession(make_cfg(tmp_path))
    with ses:
        # a pair cannot be judged
        _inject_takes(ses, 0, [0.0, 4.5], lo_hz=15000.0)
        assert ses.spread_driver() is None
        # the bounce sample: the 4.5 take is the driver; the win is
        # the ~0.4 octaves above 15 kHz
        _inject_takes(ses, 0, [0.0, 4.5, 0.2], lo_hz=15000.0)
        drv = ses.spread_driver()
        assert drv is not None and drv[0] == 2
        assert 0.3 < drv[1] < 0.6
        # even scatter: no single removal clears the threshold
        _inject_takes(ses, 0, [0.0, 6.0, 12.0], lo_hz=15000.0)
        assert ses.spread_driver() is None
        # two channels: the outlier is found in the right one
        _inject_takes(ses, 0, [0.0, 0.05, 0.1], lo_hz=15000.0)
        _inject_takes(ses, 1, [0.0, 4.5, 0.2], lo_hz=12000.0,
                      base_id=10)
        drv = ses.spread_driver()
        assert drv is not None and drv[0] == 12
        assert 0.6 < drv[1] < 0.9


def test_driver_judges_bandwidth_not_the_ceiling(shim_state, tmp_path):
    """The field case: a seal-leak take poisons the bass while the
    ceiling stays pinned by HF scatter present in EVERY take. A
    ceiling-only verdict stayed silent; the bandwidth verdict must
    flag the leak with the octaves it holds hostage."""
    ses = ms.MeasureSession(make_cfg(tmp_path))
    with ses:
        f = np.asarray(ses.freqs, float)
        hf = [0.0, 8.0, 4.0]         # pairwise-red above 16k, all takes
        leak = [0.0, -8.0, 0.0]      # take 2 alone loses the bass
        entries = []
        for k in range(3):
            m = np.zeros_like(f)
            m[f >= 16000.0] += hf[k]
            m[f <= 700.0] += leak[k]
            entries.append((ms.TakeRecord(k + 1, 0, ses.freqs, m,
                                          5.0, 50.0, -6.0, 0, 0,
                                          str(k), chan_vol=0.1,
                                          soft_vol=0.1), None))
        ses._takes[0] = entries
        assert ses.trusted_ceiling_hz() < 16000.0   # pinned by HF
        drv = ses.spread_driver()
        assert drv is not None and drv[0] == 2
        assert drv[1] > 4.0          # ~5 octaves of bass won back


def test_trusted_floor_follows_the_statistics(shim_state, tmp_path):
    """Mirror of the ceiling: a bass cliff (leaky seal every other
    take) lifts the floor to its edge; a mid-band island does not."""
    ses = ms.MeasureSession(make_cfg(tmp_path))
    with ses:
        f0 = float(np.asarray(ses.freqs)[0])
        assert ses.trusted_floor_hz() is None      # no statistics
        _inject_pair(ses, 0, 0.0)
        assert ses.trusted_floor_hz() == pytest.approx(f0)
        _inject_pair(ses, 0, 8.0, lo_hz=0.0, hi_hz=700.0)
        fl = ses.trusted_floor_hz()
        assert 700.0 <= fl <= 780.0
        # a red island mid-band is the strip's business, not the
        # floor's
        _inject_pair(ses, 0, 8.0, lo_hz=2000.0, hi_hz=3000.0)
        assert ses.trusted_floor_hz() == pytest.approx(f0)

def test_mirror_key_pairs():
    assert ms.mirror_key("FL") == "FR"
    assert ms.mirror_key("SR") == "SL"
    assert ms.mirror_key("RL") == "RR"
    assert ms.mirror_key("FC") is None
    assert ms.mirror_key("LFE") is None
    assert ms.mirror_key("MONO") is None


def test_drive_shift_mirrors_the_trim_gate(shim_state, tmp_path):
    """The ghost's level accounting must follow balance_trims: exact
    on software volume, zero on one shared hardware volume, refused
    when the difference is unknowable."""
    ses = ms.MeasureSession(make_cfg(tmp_path))
    with ses:
        f = np.asarray(ses.freqs, float)

        def put(ch, soft, chan, base_id):
            m = np.zeros_like(f)
            ses._takes[ch] = [
                (ms.TakeRecord(base_id + i, ch, ses.freqs, m, 5.0,
                               50.0, -6.0, 0, 0, str(i),
                               chan_vol=chan[i], soft_vol=soft[i]),
                 None) for i in range(len(soft))]

        # software volume, different drives: exact dB
        put(0, [0.064, 0.064], [0.064, 0.064], 1)
        put(1, [0.0689, 0.0689], [0.0689, 0.0689], 10)
        d = ses.drive_shift_db(1, 0)
        assert d == pytest.approx(20 * np.log10(0.064 / 0.0689),
                                  abs=1e-6)
        # one shared hardware volume: the law cancels, shift is zero
        put(0, [1.0, 1.0], [0.216, 0.216], 1)
        put(1, [1.0, 1.0], [0.216, 0.216], 10)
        assert ses.drive_shift_db(1, 0) == pytest.approx(0.0)
        # hardware volume at different positions: unknowable
        put(0, [1.0, 1.0], [0.216, 0.216], 1)
        put(1, [1.0, 1.0], [0.064, 0.064], 10)
        assert ses.drive_shift_db(1, 0) is None
        # a take without recorded gains disables the ghost
        put(0, [None, 0.064], [0.064, 0.064], 1)
        put(1, [0.064, 0.064], [0.064, 0.064], 10)
        assert ses.drive_shift_db(1, 0) is None
        # an unmeasured partner has nothing to show
        ses._takes.pop(1)
        assert ses.drive_shift_db(1, 0) is None


def test_meas_volume_reports_a_real_write(shim_state, tmp_path,
                                          monkeypatch):
    """The BT warm-up keys off whether the sink volume was actually
    written; a no-op toggle must not trigger it, a bluez sink with a
    fresh change must."""
    ses = ms.MeasureSession(make_cfg(tmp_path, start_volume=0.6))
    with ses:
        ses.volume_start = 0.6
        ses._v_cur = 0.6
        assert ses._meas_volume_arg() is None
        ses._v_cur = 0.4
        assert ses._meas_volume_arg() == 0.4
        # the warm-up itself is best-effort and bluez-gated in take();
        # calling it directly must never raise even without pw-play
        monkeypatch.setenv("PATH", str(tmp_path))
        ses._warm_sink()


def test_ephemeral_outdir_wiped_and_takes_stamped(shim_state, tmp_path):
    """No save_dir: the working dir is a throwaway tempdir, gone with
    the session; each accepted take is stamped with the analyze column
    and its UTC time (the canvas needs both)."""
    cfg = ms.SessionConfig(sink="test_sink", source="test_source",
                           channels=2, samples=131072)
    ses = ms.MeasureSession(cfg)
    assert ses.outdir is None            # nothing until __enter__
    with ses:
        out = ses.outdir
        assert out and os.path.isdir(out)
        ses.take(0)
        ses.take(1, analyze=0)           # right cup on the left mic
        assert (Path(out) / "take01.wav").exists()
        r0 = ses.takes_of(0)[0]
        r1 = ses.takes_of(1)[0]
        assert r0.capture_channel == 0
        assert r1.capture_channel == 0   # the analyze column, not 1
        assert r0.created_utc and "T" in r0.created_utc
    assert not os.path.exists(out)       # wiped with the session
    assert ses.outdir is None and ses.wav is None


def test_adopt_take_joins_the_statistics(shim_state, tmp_path):
    """A canvas take adopted into a fresh session behaves like one
    of its own -- listed, counted, spread-judged, discardable -- but
    finalize() refuses the channel: adopted takes carry magnitudes,
    not samples."""
    cfg = ms.SessionConfig(sink="test_sink", source="test_source",
                           channels=2, samples=131072,
                           save_dir=str(tmp_path / "takes"))
    ses = ms.MeasureSession(cfg)
    with ses:
        ses.take(0)
        live = ses.takes_of(0)[-1]
        ghost = ms.TakeRecord(
            "abc123def456", 0, live.freq_hz,
            [float(v) for v in live.mag_db],
            5.0, 45.0, -6.0, 0, 0, None,
            chan_vol=live.chan_vol, soft_vol=live.soft_vol,
            noise_dbfs=-80.0, capture_channel=0,
            created_utc="2026-07-10T00:00:00+00:00")
        ses.adopt_take(0, ghost)
        recs = ses.takes_of(0)
        assert len(recs) == 2 and recs[-1].id == "abc123def456"
        assert ms.take_quality(ghost) == ms.TAKE_CLEAN
        mean, spread = ses.average_and_spread(0)
        assert mean is not None and spread is not None
        with pytest.raises(ms.MeasureError, match="adopted"):
            ses.finalize(0)
        ses.discard(0, "abc123def456")
        assert len(ses.takes_of(0)) == 1
        ses.finalize(0)                  # pure live takes: fine again


def test_offline_birth_carries_the_canvas(shim_state, tmp_path):
    """A session for an absent sink constructs unresolved (the
    gone Measure window is livable -- field verdict): adoption,
    statistics and discard all work; __enter__ consults the
    graph and refuses while the sink is still away."""
    cfg = ms.SessionConfig(sink="no_such_sink",
                           source="test_source", channels=1,
                           samples=131072,
                           save_dir=str(tmp_path / "takes"))
    ses = ms.MeasureSession(cfg, resolve=False)
    assert ses.sink is None and ses.volume_start is None
    assert ses.sink_ident["name"] == "no_such_sink"
    freqs = ms.mc.log_grid()
    ghost = ms.TakeRecord(
        "abc123def456", 0, freqs,
        [0.0 for _ in freqs],
        5.0, 45.0, -6.0, 0, 0, None,
        noise_dbfs=-80.0, capture_channel=0,
        created_utc="2026-07-10T00:00:00+00:00")
    ses.adopt_take(0, ghost)
    assert len(ses.takes_of(0)) == 1
    mean, spread = ses.average_and_spread(0)
    assert mean is not None
    with pytest.raises(ms.RefusalError):
        ses.__enter__()
    ses.discard(0, "abc123def456")
    assert ses.takes_of(0) == []


def test_a_canvas_needs_no_microphone(tmp_path):
    """And no microphone either: the rig that recorded a canvas may
    be renamed, unplugged or in a bin, while the profile it measured
    is alive and being read. So a session with no source at all
    constructs, adopts and computes; only arming asks the graph."""
    cfg = ms.SessionConfig(sink="test_sink", source=None, channels=1,
                           samples=131072,
                           save_dir=str(tmp_path / "takes"))
    ses = ms.MeasureSession(cfg, resolve=False)
    assert ses.source is None
    freqs = ms.mc.log_grid()
    ghost = ms.TakeRecord(
        "abc123def456", 0, freqs,
        [0.0 for _ in freqs],
        5.0, 45.0, -6.0, 0, 0, None,
        noise_dbfs=-80.0, capture_channel=0,
        created_utc="2026-07-10T00:00:00+00:00")
    ses.adopt_take(0, ghost)
    assert len(ses.takes_of(0)) == 1
    mean, _spread = ses.average_and_spread(0)
    assert mean is not None


def test_enter_resolves_a_deferred_birth(shim_state, tmp_path):
    """resolve=False defers the graph to __enter__: the live
    preconditions run FRESH at arming and the session fills its
    identities there."""
    ses = ms.MeasureSession(make_cfg(tmp_path), resolve=False)
    assert ses.sink is None and not ses._resolved
    with ses:
        assert ses._resolved and ses.sink is not None
        assert ses.sink_ident["name"] == "test_sink"
        assert ses.volume_start is not None


def test_take_fails_honestly_when_an_end_left(shim_state, tmp_path,
                                              monkeypatch):
    """Ids are recycled addresses: a take must re-resolve both
    ends by name from a FRESH dump and refuse plainly when one
    is absent -- never spawn against an id resolved at enter
    time (the field caught a webcam wearing the mic's recycled
    number)."""
    ses = ms.MeasureSession(make_cfg(tmp_path))
    with ses:
        full = ms.pw_dump()
        no_mic = [o for o in full
                  if (o.get("info", {}).get("props", {})
                      .get("node.name")) != "test_source"]
        monkeypatch.setattr(ms, "pw_dump", lambda: no_mic)
        with pytest.raises(ms.MeasureError,
                           match="failed to open"):
            ses.take(0)
        no_sink = [o for o in full
                   if (o.get("info", {}).get("props", {})
                       .get("node.name")) != "test_sink"]
        monkeypatch.setattr(ms, "pw_dump", lambda: no_sink)
        with pytest.raises(ms.MeasureError,
                           match="failed to open"):
            ses.take(0)


def test_debug_env_keeps_the_raw(tmp_path, monkeypatch):
    """PDEQ_DEBUG_RAW joins two organs that always existed --
    save_dir (persistent session dir, never reaped) and
    raw_capture_dump (multichannel capture per take) -- so
    an investigation can receive the raw material without
    stuffing megabytes of base64 into the profile. An explicit
    save_dir outranks the environment hand."""
    monkeypatch.setattr(ms, "pw_dump",
                        lambda: TWO_NODE_GRAPH)
    monkeypatch.setenv(ms.DEBUG_RAW_ENV, str(tmp_path / "dbg"))
    cfg = ms.SessionConfig(sink="test_sink",
                           source="test_source",
                           samples=131072)
    ses = ms.MeasureSession(cfg)
    assert not ses._ephemeral
    assert cfg.raw_capture_dump is True
    assert ses.outdir and str(tmp_path / "dbg") in ses.outdir

    own = ms.SessionConfig(sink="test_sink",
                           source="test_source",
                           samples=131072,
                           save_dir=str(tmp_path / "own"))
    ses2 = ms.MeasureSession(own)
    assert not ses2._ephemeral
    assert own.raw_capture_dump is False
    assert str(tmp_path / "own") in ses2.outdir


def test_await_sink_volume_reads_back(monkeypatch):
    """The settle is a readback, not a faith in transports: the
    field corpse was a take whose head played at the listening
    volume, our level ramping in 2.6 s later -- a 16 dB step
    mid-sweep. The await polls until channelVolumes land."""
    seq = [([0.9 ** 3, 0.9 ** 3], [1.0, 1.0]),
           ([0.9 ** 3, 0.9 ** 3], [1.0, 1.0]),
           ([0.614 ** 3, 0.614 ** 3], [1.0, 1.0])]
    calls = {"n": 0}

    def fake_dump():
        return "dump"

    def fake_applied(dump, sink_id):
        i = min(calls["n"], len(seq) - 1)
        calls["n"] += 1
        return seq[i]
    monkeypatch.setattr(sweep_io, "pw_dump", fake_dump)
    monkeypatch.setattr(sweep_io, "sink_applied_volumes",
                        fake_applied)
    assert sweep_io.await_sink_volume(7, 0.614, timeout_s=2.0)
    assert calls["n"] == 3

    calls["n"] = 0
    seq[:] = [([0.9 ** 3, 0.9 ** 3], [1.0, 1.0])]
    assert not sweep_io.await_sink_volume(7, 0.614, timeout_s=0.15)


def test_a_level_nobody_chose_is_not_a_level(tmp_path, monkeypatch):
    """cfg.start_volume seeds the level at birth. Without it the
    session has NO level, because the sink's LISTENING volume is
    not one: it was worn as a fallback once, and an unarmed
    session then reported a number nobody had chosen -- which the
    window duly showed on its fader.

    Nothing about the sweep changes: with no level established
    the volume argument is None, exactly as it was when the
    fallback made it equal to the sink's own volume."""
    monkeypatch.setattr(ms, "pw_dump",
                        lambda: TWO_NODE_GRAPH)
    cfg = ms.SessionConfig(sink="test_sink",
                           source="test_source",
                           samples=131072,
                           start_volume=0.42)
    ses = ms.MeasureSession(cfg)
    assert abs(ses._v_cur - 0.42) < 1e-9

    bare = ms.SessionConfig(sink="test_sink",
                            source="test_source",
                            samples=131072)
    ses2 = ms.MeasureSession(bare)
    assert ses2._v_cur is None
    assert ses2.volume_start is not None
    assert ses2._meas_volume_arg() is None


def test_a_take_that_heard_nothing_never_testifies():
    """Nothing plugged in, the wrong port, a sweep that never left
    the sink: the capture still becomes a record, the delay
    detector locks onto noise and the magnitude comes out two
    hundred decibels down. That is not a bad measurement, it is the
    absence of one."""
    class R(object):
        def __init__(self, snr):
            self.snr_db = snr

    assert ms.testified(R(62.1)) is True
    assert ms.testified(R(0.0)) is True
    assert ms.testified(R(-12.0)) is True       # bad, but heard
    assert ms.testified(R(float("-inf"))) is False
    assert ms.testified(R(float("inf"))) is False
    assert ms.testified(R(float("nan"))) is False
    assert ms.testified(R(None)) is False
    assert ms.testified(object()) is False

def test_a_deaf_take_widens_nothing(monkeypatch):
    """The pink field: a capture with no onset used to enter the
    mean AND the spread, so the corridor opened to the width of the
    canvas and every real take counted as straying from it."""
    class Rec(object):
        def __init__(self, tid, mag, snr):
            self.id = tid
            self.mag_db = np.asarray(mag, float)
            self.snr_db = snr
            self.soft_vol = 1.0
            self.chan_vol = 1.0
            self.clipped = 0
            self.peak_dbfs = -10.0

    good1 = Rec("a", [0.0, 0.0, 0.0], 60.0)
    good2 = Rec("b", [1.0, 1.0, 1.0], 55.0)
    deaf = Rec("c", [-200.0, -200.0, -200.0], float("-inf"))
    ses = ms.MeasureSession.__new__(ms.MeasureSession)
    ses._judgements = {}
    ses._takes = {0: [(good1, None), (good2, None), (deaf, None)]}
    ses._comp_factors = lambda entries: None
    mean, spread = ses.average_and_spread(0)
    # the mean is a POWER average of 0 and 1 dB, not 0.5
    assert 0.4 < float(np.mean(mean)) < 0.7
    assert float(np.max(spread)) < 1.0
    # and with nothing but the deaf take there is no mean at all
    ses._takes = {0: [(deaf, None)]}
    assert ses.average_and_spread(0) == (None, None)


# ---- the sweep is aimed through the pairing -------------------------------

def test_a_sweep_is_aimed_at_the_paired_output():
    """A target names a side of a transducer; a sink channel names a
    route. Which route carries which side is the binding's answer, and
    the sweep has to follow it -- on a card whose outputs are called
    AUX0..AUX9 the ring's own position is not an output index."""
    cfg = ms.SessionConfig(sink="s", source="m", channels=1,
                           play_map={"FL": 6, "FR": 7})
    ses = ms.MeasureSession.__new__(ms.MeasureSession)
    ses.cfg = cfg
    ses.sink_layout = ["AUX%d" % i for i in range(10)]
    assert ses._channel_map("FL") == "AUX6"
    assert ses._channel_map("FR") == "AUX7"


def test_without_a_pairing_the_old_index_for_index_stands():
    cfg = ms.SessionConfig(sink="s", source="m", channels=1)
    ses = ms.MeasureSession.__new__(ms.MeasureSession)
    ses.cfg = cfg
    ses.sink_layout = ["FL", "FR"]
    assert ses._channel_map(0) == "FL"
    assert ses._channel_map(1) == "FR"


def test_an_unpaired_target_has_no_output_to_aim_at():
    """None would play the plain mono sweep into EVERY channel, and the
    curve that came back would look like a measurement while being a
    mixture -- so the map says nothing and take() refuses."""
    cfg = ms.SessionConfig(sink="s", source="m", channels=1,
                           play_map={"FL": 0, "FR": None})
    ses = ms.MeasureSession.__new__(ms.MeasureSession)
    ses.cfg = cfg
    ses.sink_layout = ["FL", "FR"]
    assert ses._channel_map("FL") == "FL"
    assert ses._channel_map("FR") is None
    assert ses._sink_index("FR") is None
    assert ses._sink_index("C") is None     # not in the pairing at all


def test_a_session_can_be_handed_the_graph_it_needs():
    """Building a session resolved used to spawn pw-dump from the
    constructor -- at every window open and again at every change of
    rig or pairing, on the main loop, between the click and the window.
    The caller usually holds that picture already."""
    import inspect
    sig = inspect.signature(ms.MeasureSession.__init__)
    assert "dump" in sig.parameters
    src = inspect.getsource(ms.MeasureSession.__init__)
    assert "dump if dump is not None else pw_dump()" in src


def test_a_take_that_heard_nothing_is_not_a_clean_take():
    """The bug he found in the field, as an assertion. A sweep aimed at
    a column nothing comes back on still produces a record: the
    deconvolution runs on noise and out comes a flat line at -240 dBFS.
    Every test in the judge asks whether something is WRONG, and
    nothing is wrong with silence -- so it came out clean, wore a green
    dot, and counted toward three clean takes."""
    assert ms.take_quality(_q_rec(snr_db=None)) == ms.TAKE_SILENT
    assert ms.take_quality(_q_rec(snr_db=float("-inf"))) == ms.TAKE_SILENT
    assert ms.take_quality(_q_rec(snr_db=float("nan"))) == ms.TAKE_SILENT
    # and it is not merely "not clean" -- it is its own verdict, so a
    # caller can say "no sweep heard" rather than "poor measurement"
    assert ms.TAKE_SILENT not in (ms.TAKE_CLEAN, ms.TAKE_FLAGGED,
                                  ms.TAKE_CLIPPED)
    # testified() has known this all along; the judge just never asked
    assert ms.testified(_q_rec(snr_db=None)) is False
    assert ms.testified(_q_rec(snr_db=40.0)) is True


# ---- a take apart from the others ------------------------------------

def _take_rec(i, mag, snr=50.0):
    from types import SimpleNamespace
    n = len(mag)
    return SimpleNamespace(id=i, mag_db=np.asarray(mag, float),
                           thd_noise_db=np.full(n, -70.0), snr_db=snr,
                           peak_dbfs=-10.0, clipped=False, noise_dbfs=-80.0,
                           delay_ms=1.0)


def test_a_take_in_another_state_of_the_device_is_named():
    """Three takes read 3/3 clean while the third carried 3.9 dB below
    300 Hz -- the device's leakage compensation, switched on between
    takes -- because a take is judged alone. Against the median of the
    channel's takes, by thirds of an octave, at the fit's own trust
    tolerance, the third is named and the band is called."""
    freqs = np.asarray(mc.log_grid())
    n = len(freqs)
    shape = -12.0 + 3.0 * np.sin(np.log(freqs))
    shelf = np.where(freqs < 300.0, 3.9,
                     np.where(freqs < 400.0,
                              3.9 * np.log(400.0 / freqs) / np.log(400.0 / 300.0),
                              0.0))
    rng = np.random.default_rng(5)
    takes = [_take_rec(1, shape + rng.normal(0, 0.03, n)),
             _take_rec(2, shape + rng.normal(0, 0.03, n)),
             _take_rec(3, shape + shelf + rng.normal(0, 0.03, n))]
    odd = ms.odd_takes(takes)
    assert list(odd) == [3]
    assert odd[3][0][0] == 20.0 and abs(odd[3][0][2] - 3.9) < 0.2
    # three seatings that differ the way seatings do -- a tilt of
    # two decibels at the bottom, the resonances at the top -- are
    # not odd: that disagreement is the spread the fit trusts by
    tilt = 1.8 * np.clip(np.log(2000.0 / freqs) / np.log(100.0), 0.0, 1.0)
    seats = [_take_rec(1, shape), _take_rec(2, shape - 0.3),
             _take_rec(3, shape + tilt)]
    assert ms.odd_takes(seats) == {}
    # two takes eight decibels apart: no consensus, no one is named --
    # nothing says which is right until a third arrives
    two = [_take_rec(1, shape), _take_rec(2, shape + 8.0)]
    assert ms.odd_takes(two) == {}
    # a take that heard nothing is no witness and is not judged
    silent = _take_rec(4, shape + 30.0, snr=None)
    silent.peak_dbfs = -240.0
    assert ms.odd_takes(takes + [silent]) == odd


def test_a_clipped_take_vouches_for_no_one():
    """The consensus a take is odd against is made of the takes that
    count. A clipped take that wandered with a clean one -- 4 dB up in
    the bass, both -- used to stand among the others, and the others
    disagreed enough there for no one to be named; the clean outlier
    went into the mean as one of the three."""
    freqs = np.asarray(mc.log_grid())
    shape = -12.0 + 3.0 * np.sin(np.log(freqs))
    up = np.where(freqs < 300.0, 4.0, 0.0)
    takes = [_take_rec(1, shape), _take_rec(2, shape),
             _take_rec(3, shape + up), _take_rec(4, shape + up)]
    takes[3].clipped = 3
    odd = ms.odd_takes(takes)
    assert list(odd) == [3] and odd[3][0][0] == 20.0


def _bare_session(entries, freqs):
    ses = ms.MeasureSession.__new__(ms.MeasureSession)
    ses._takes = entries
    ses._judgements = {}
    ses.freqs = freqs
    return ses


def _rec(i, mag, freqs, soft=0.2, **kw):
    r = ms.TakeRecord(i, 0, freqs, np.asarray(mag, float), 5.0, 50.0,
                      -6.0, 0, 0, str(i), chan_vol=soft, soft_vol=soft)
    for k, v in kw.items():
        setattr(r, k, v)
    return r


def _bass_series(losses, ppo=mc.GRID_PPO):
    freq = mc.log_grid(ppo=ppo)
    shape = -12.0 + 3.0 * np.sin(np.log(freq))
    return [_rec(i, shape - np.where(freq < 80, loss, 0.), freq,
                 thd_noise_db=np.full(len(freq), -45.))
            for i, loss in enumerate(losses, 1)]


@pytest.mark.parametrize("ppo", [48, 96])
def test_several_poor_seals_cannot_mask_one_another(ppo):
    # Origin FL with the four discarded captures added back.
    recs = _bass_series([13, 0, 0, 0, 16, 0, 0, 19, 0, 25, 0], ppo)
    # One poor seal also differs at the top. Include it in the
    # treble spread and it hides a separate single-take outlier.
    recs[0].mag_db[recs[0].freq_hz > 8000] += 15.
    recs[2].mag_db[recs[2].freq_hz > 8000] += 4.
    recs[4].mag_db -= 20 * np.log10(2)
    recs[4].soft_vol /= 2
    for batch in (recs, recs[::-1], recs[:3] + recs[4:]):
        kept, odd = ms.judge(batch, ppo)
        assert set(odd) == {1, 3, 5, 8, 10}
        assert [r.id for r in kept] == [r.id for r in batch if r.id not in odd]
        for i in (1, 5, 8, 10):
            assert len(odd[i]) == 6 and odd[i][-1][1] == 80
            assert all(band[2] < -6 for band in odd[i])
        assert odd[3][0][0] >= 8000


@pytest.mark.parametrize("ppo", [48, 96])
def test_midrange_outlier_cannot_hide_a_bass_minority(ppo):
    # Origin FR. The worst seal also moves the mids enough to block
    # the group check. It stands apart there even with both leaks in.
    recs = _bass_series([0, 0, 9, 13, 29, 0, 0, 0, 0, 0, 0, 0], ppo)
    worst = recs[4]
    worst.mag_db[(worst.freq_hz >= 500) & (worst.freq_hz < 2000)] += 4.
    for batch in (recs, recs[::-1]):
        kept, odd = ms.judge(batch, ppo)
        assert set(odd) == {3, 4, 5}
        assert [r.id for r in kept] == [r.id for r in batch if r.id not in odd]
        assert any(lo == 500 for lo, *_ in odd[5])
        assert all(len(odd[i]) == 6 and odd[i][-1][1] == 80 for i in (3, 4))

    # Three of five agree without the outlier, but three of the
    # original six is a tie. The independent finding stands.
    assert set(ms.judge(recs[:6], ppo)[1]) == {5}
    worst.soft_vol = None
    assert set(ms.judge(recs, ppo)[1]) == {5}
    worst.soft_vol = recs[0].soft_vol
    # Even without take 5 the mids must agree on the second pass.
    for r, delta in zip(recs[:2], (-1.6, 1.6)):
        r.mag_db[(r.freq_hz >= 500) & (r.freq_hz < 2000)] += delta
    assert set(ms.judge(recs, ppo)[1]) == {5}


@pytest.mark.parametrize("lo, hi", [(630, 800), (8000, 16000)])
def test_unrelated_outlier_cannot_create_a_bass_split(lo, hi):
    # Take 5 bridges the gap in the bass. A narrow midrange peak
    # or treble change does not prevent the mids from agreeing.
    recs = _bass_series([0, 0, 9, 13, 4, 0, 0, 0, 0])
    f = recs[4].freq_hz
    recs[4].mag_db[(f >= lo) & (f < hi)] += 5.
    assert set(ms.judge(recs)[1]) == {5}
    assert set(ms.judge(recs[:4] + recs[5:])[1]) == {3, 4}


def test_bass_minority_requires_a_clear_split_and_common_evidence():
    for losses in ([0, 0, 15, 15], [0, 0, 0, 15, 15, 15],
                   [0, 0, 0, -15, -15], [0, 0, 0, 6, 6],
                   [0, 2, 4, 15, 15]):
        assert not ms.judge(_bass_series(losses))[1]

    def batch():
        return _bass_series([0, 0, 0, 15, 15])

    recs = batch()
    recs[0].soft_vol = None
    assert not ms.judge(recs)[1]
    recs = batch()
    recs[0].thd_noise_db = None
    assert not ms.judge(recs)[1]
    recs = batch()
    recs[0].thd_noise_db[:16] = -10.
    recs[1].thd_noise_db[16:32] = -10.
    assert not ms.judge(recs)[1]
    recs = batch()
    for r in recs[-2:]:
        r.mag_db[r.freq_hz >= 80] -= 15.  # a broadband level change
    assert not ms.judge(recs)[1]
    recs = batch()
    for r in recs[-2:]:
        r.mag_db[:32] += 15.              # missing one of the six bands
    assert not ms.judge(recs)[1]
    recs = batch()
    for r in recs[-2:]:
        r.mag_db[:16] += 30.              # half the band points the other way
    assert not ms.judge(recs)[1]


def test_only_the_takes_that_count_are_measured_with():
    """A clipped take and a flagged one stayed out of the three clean
    takes and went into the mean and the spread all the same; a silent
    one stayed out of the spread and still paid for its bound -- two
    takes 2.2 dB apart in the top octave were trusted there as if
    they were three. The takes that count are the clean ones, for the
    mean, the spread and the count alike."""
    freqs = mc.log_grid()
    f = np.asarray(freqs, float)
    top = np.where(f >= 15000.0, 2.2, 0.0)
    a, b = _rec(1, np.zeros(len(f)), freqs), _rec(2, top, freqs)
    ses = _bare_session({0: [(a, None), (b, None)]}, freqs)
    alone = ses.average_and_spread(0)
    assert ses.trusted_ceiling_hz() < 15000.0      # x2.42: not trusted
    silent = _rec(5, np.full(len(f), -200.0), freqs,
                  snr_db=float("-inf"))
    ses._takes[0].append((silent, None))
    assert ses.trusted_ceiling_hz() < 15000.0      # still two, not three
    bad = [_rec(3, np.full(len(f), -10.0), freqs, clipped=3),
           _rec(4, np.full(len(f), 5.0), freqs, peak_dbfs=-0.5)]
    assert [ms.take_quality(r) for r in bad + [silent]] == [
        ms.TAKE_CLIPPED, ms.TAKE_FLAGGED, ms.TAKE_SILENT]
    ses._takes[0].extend((r, None) for r in bad)
    mean, spread = ses.average_and_spread(0)
    assert np.allclose(mean, alone[0]) and np.allclose(spread, alone[1])
    assert ses.spread_driver() is None              # two that count


def test_a_quiet_take_that_does_not_count_moves_no_reference():
    """The mean is aligned onto the quietest take that counts, and the
    takes are drawn on the same reference. A take played too quietly
    and flagged -- the level is turned up after it -- used to be the
    reference of the drawing while the mean's moved on: every take
    that counts would stand 6 dB under a mean it agrees with, and the
    pair's ghost 6 dB off its partner."""
    freqs = mc.log_grid()
    n = len(freqs)
    quiet = _rec(1, np.full(n, -6.02), freqs, soft=0.1, snr_db=30.0)
    a, b = _rec(2, np.zeros(n), freqs), _rec(3, np.zeros(n), freqs)
    assert ms.take_quality(quiet) == ms.TAKE_FLAGGED
    fr = _rec(4, np.zeros(n), freqs)
    ses = _bare_session({0: [(quiet, None), (a, None), (b, None)],
                         1: [(fr, None)]}, freqs)
    sh = ses.comp_shift_db(0)
    assert sh[1:] == [0.0, 0.0] and abs(sh[0] - 6.02) < 0.01
    mean, _ = ses.average_and_spread(0)
    assert np.allclose(mean, 0.0)
    assert ses.drive_shift_db(0, 1) == 0.0


def test_a_curve_reads_the_same_as_an_array_and_as_a_list():
    """take_quality and odd_takes handed margin_of their curves as
    lists, a None for every bin that was not finite, and margin_of
    made arrays of the lists again: a millisecond and a half per
    take, asked of every take on every canvas refresh since a take
    has to be clean to count -- 132 ms after every edit's save on a
    profile of ten takes. Arrays go as arrays now, with NaN where a
    list had None, and the margin is the same bin for bin."""
    from perdeviceeq import level_run
    n = 958
    rng = np.random.default_rng(3)
    mag = rng.normal(-20.0, 5.0, n)
    mag[[3, 50]] = [-np.inf, np.nan]
    floor = rng.normal(-45.0, 5.0, n)
    floor[[7, 900, 901]] = [np.inf, np.nan, np.nan]

    def listed(a):
        return [None if not np.isfinite(v) else float(v) for v in a]

    as_list = level_run.margin_of(
        {"mag_db": listed(mag), "floor_db": listed(floor)}, n)
    as_array = level_run.margin_of(
        {"mag_db": np.where(np.isfinite(mag), mag, np.nan),
         "floor_db": np.where(np.isfinite(floor), floor, np.nan)}, n)
    assert np.array_equal(as_list, as_array, equal_nan=True)


def _liberty(freqs, levels):
    """Takes of one channel, flat but for a 3.9 dB shelf below 300 Hz
    on those whose level says so: his Liberty's leakage compensation
    switched on between takes."""
    f = np.asarray(freqs, float)
    shelf = np.where(f < 300.0, 3.9, 0.0)
    rng = np.random.default_rng(7)
    out = []
    for i, up in enumerate(levels):
        r = _rec(i + 1, rng.normal(0.0, 0.03, len(f)) + (shelf if up else 0.0),
                 freqs)
        r.thd_noise_db = np.full(len(f), -70.0)
        out.append(r)
    return out


def test_a_take_that_differs_counts_for_nothing():
    """It was left out of the three clean takes and kept in the mean:
    three that agree and a fourth in another state read 3/3 clean,
    the fit ran, and the mean below 300 Hz leaned 1.35 dB toward the
    fourth. A take that is not counted clean is not counted at all;
    the verdict is the session's, kept until the takes change."""
    freqs = mc.log_grid()
    f = np.asarray(freqs, float)
    three = _liberty(freqs, [0, 0, 0])
    ses = _bare_session({0: [(r, None) for r in three]}, freqs)
    alone = ses.average_and_spread(0)
    fourth = _liberty(freqs, [0, 0, 0, 1])[3]
    ses._takes[0].append((fourth, None))
    mean, spread = ses.average_and_spread(0)
    assert abs(float(np.median(mean[f < 250.0]))) < 0.05
    assert np.allclose(mean, alone[0]) and np.allclose(spread, alone[1])
    counted, odd = ses.judged(0)
    assert [r.id for r in counted] == [1, 2, 3] and list(odd) == [4]
    # the takes changed, the verdict follows: a fifth like the three
    # counts, and with the fourth deleted no one stands apart
    fifth = _liberty(freqs, [0, 0, 0, 0, 0])[4]
    fifth.id = 5
    ses._takes[0].append((fifth, None))
    assert [r.id for r in ses.judged(0)[0]] == [1, 2, 3, 5]
    ses.discard(0, 4)
    counted, odd = ses.judged(0)
    assert [r.id for r in counted] == [1, 2, 3, 5] and odd == {}


def test_low_snr_is_read_per_bin_where_the_take_carries_its_floor():
    """His NUX in a room: takes at the rig's linear level read 35 to
    41 dB of broadband SNR against a warn line of 40 and were flagged,
    none counted, the correction refused -- while their curves stood
    33 to 64 dB over their own floor from 40 Hz to 5 kHz. The number
    was the room's rumble at 20 Hz and the mic's hiss above 10 kHz,
    which the fit cuts by the spread anyway. A take that carries its
    floor is judged where its curve is read: the median of its margin
    over the floor against the walk's own heard bar."""
    from perdeviceeq import level_run
    n = 958
    mag = np.full(n, -30.0)
    # the floor is the harmonic measurement's own, re the response:
    # fifty under it across the band, five under it below 30 Hz (the
    # room), eight under it above 15 kHz (the mic)
    floor = np.full(n, -50.0)
    floor[:40] = -5.0
    floor[-60:] = -8.0
    rec = ms.TakeRecord(id=1, channel=0, freq_hz=None, mag_db=mag,
                        delay_ms=0.0, snr_db=36.0, peak_dbfs=-17.0,
                        clipped=0, repaired=0, wav_path="x",
                        thd_noise_db=floor)
    assert ms.take_quality(rec) == ms.TAKE_CLEAN
    # and a curve that sits in its own noise across the band is
    # flagged whatever the broadband number says
    drowned = ms.TakeRecord(id=2, channel=0, freq_hz=None, mag_db=mag,
                            delay_ms=0.0, snr_db=50.0, peak_dbfs=-17.0,
                            clipped=0, repaired=0, wav_path="x",
                            thd_noise_db=np.full(n, -5.0))
    assert ms.take_quality(drowned) == ms.TAKE_FLAGGED
    assert level_run.HEARD_OVER_NOISE_DB < 50.0


def test_a_band_the_takes_all_wander_in_names_no_one():
    """His Adam D3V in a room: below 25 Hz, where a small monitor has
    nothing but the room, the takes wander by four decibels either
    way -- the room, not the rig -- and the judge named one, then
    another, then none, as each new take moved the median, with
    nothing between the takes changed. An outlier exists only
    against a consensus: where the others disagree among themselves
    the band is the spread's, and no take is named at any count."""
    freqs = np.asarray(mc.log_grid())
    n = len(freqs)
    rng = np.random.default_rng(6)
    shape = -12.0 + 3.0 * np.sin(np.log(freqs))
    bottom = freqs < 25.0
    takes = []
    # the room's rumble sat at a different level in each take,
    # coherently across the bottom: his record's own offsets at 20 Hz
    for k, rumble in enumerate((4.0, 3.8, 0.6, -4.4, -4.2, 1.3), 1):
        mag = shape + rng.normal(0, 0.03, n)
        mag[bottom] += rumble + rng.normal(0, 0.5, bottom.sum())
        r = _take_rec(k, mag)
        # the floor at the bottom is the room: fifteen under the curve
        r.thd_noise_db = np.where(bottom, -15.0, -70.0)
        takes.append(r)
    for k in range(2, 7):
        assert ms.odd_takes(takes[:k]) == {}, k
    # and a take that stands apart where the others DO agree is still
    # named, whatever the bottom does
    apart = takes[:3]
    apart[2].mag_db = apart[2].mag_db + np.where(
        (freqs > 100.0) & (freqs < 300.0), 3.9, 0.0)
    odd = ms.odd_takes(apart)
    assert list(odd) == [3]
    assert level_run.band_words(odd[3]).startswith("100")


def test_guarded_capture_checks_the_live_volume_even_at_the_opening_level(
        shim_state, tmp_path):
    cfg = make_cfg(tmp_path, play_map={"FL": "FL"}, start_volume=.30)
    limit = sweep_io.SweepLimit(.30, "test_sink", "FL", lambda: False)
    with ms.MeasureSession(cfg) as ses:
        (shim_state / "volume.json").write_text(json.dumps({"cubic": .88}))
        rec, _, _ = ses.capture("FL", analyze=0, limit=limit)
        assert rec.channel == "FL"
        assert json.loads((shim_state / "volume.json").read_text())["cubic"] == .88
        ses.set_level(.31)
        with pytest.raises(sweep_io.RefusalError, match="Sweep Limit"):
            ses.capture("FL", analyze=0, limit=limit)


def test_take_at_46_percent_uses_the_preview_readback(shim_state, tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path, play_map={"FL": "FL"}, start_volume=.46)
    # A reproducible one-unit difference in the last printed decimal.
    # The preview honours this as 46%. The same reading used to fail Play.
    volumes = [.097337, .097336]
    original = sweep_io.sink_applied_volumes

    def stepped(dump, sink_id):
        cv, sv = original(dump, sink_id)
        return (volumes[:], sv) if cv == [.097336] * 2 else (cv, sv)

    monkeypatch.setattr(sweep_io, "sink_applied_volumes", stepped)
    with ms.MeasureSession(cfg) as ses:
        limit = sweep_io.SweepLimit(.46, "test_sink", "FL", lambda: False)
        with pytest.raises(sweep_io.RefusalError, match="0.097337.*0.097336"):
            ses.capture("FL", analyze=0, limit=limit)
        assert not (shim_state / "played.json").exists()
        # The saved values are per channel. A louder sibling must not
        # borrow FL's reading, even if both controls still display 46%.
        limit = sweep_io.SweepLimit(.46, "test_sink", "FL", lambda: False,
                                   (("FL", .097337), ("FR", .097336)))
        volumes[1] = .097337
        with pytest.raises(sweep_io.RefusalError, match="FR requested"):
            ses.capture("FL", analyze=0, limit=limit)
        assert not (shim_state / "played.json").exists()
        volumes[1] = .097336
        rec, _, _ = ses.capture("FL", analyze=0, limit=limit)
        assert rec.channel == "FL"
        assert json.loads((shim_state / "played.json").read_text())["counter"] == 1
        assert json.loads((shim_state / "volume.json").read_text())["cubic"] == .30


def test_split_sink_stays_public_and_is_rechecked_before_play(tmp_path, monkeypatch):
    from copy import deepcopy

    dump = deepcopy(TWO_NODE_GRAPH)
    sink = dump[0]["info"]["props"]
    del sink["device.api"]
    sink.update({"api.alsa.split.name": "alsa_output.hw_M62_0",
                 "audio.position": "[ FL, FR ]"})
    dump.append({"id": 12, "type": "PipeWire:Interface:Device",
                 "info": {"props": {"device.api": "alsa"}}})
    monkeypatch.setattr(ms, "pw_dump", lambda: dump)
    session = ms.MeasureSession(make_cfg(tmp_path, play_map={"FL": "FL"}), resolve=False)
    session.arm(dump)
    try:
        assert session.prepare_sweep("FL") == (0, "FL")
        assert session.sink_ident["id"] == 1
        assert session.sink_ident["device_api"] == "alsa"
        del sink["device.id"]
        sink["device.api"] = "alsa"
        with pytest.raises(ms.RefusalError, match="not a final output"):
            session.prepare_sweep("FL")
    finally:
        session.__exit__(None, None, None)


def test_network_sink_without_api_can_record(shim_state, tmp_path, monkeypatch):
    import soundfile as sf

    monkeypatch.setenv("PDE_SHIM_NETWORK", "1")
    monkeypatch.setenv("PDE_SHIM_DELAY_MS", "2500")
    with ms.MeasureSession(make_cfg(tmp_path)) as session:
        take = session.take(0).take
        assert session.path_clean["verified"]
        assert session.sink_ident["device_api"] is None
        assert sf.info(take.wav_path).duration >= session.wav_duration + 3.5
        assert_matches_chain(take.freq_hz, take.mag_db)


def test_only_public_device_outputs_can_play():
    for extra in ({"media.class": "Audio/Sink/Internal", "device.id": 4},
                  {"media.class": "Audio/Source", "node.network": True},
                  {"media.class": "Audio/Sink", "node.virtual": True},
                  {"media.class": "Audio/Sink", "node.network": "false"}):
        with pytest.raises(ms.RefusalError, match="not a final output"):
            sweep_io.check_sink_identity({"id": 1, "info": {"props": extra}}, [])


def test_late_sweep_is_not_saved(shim_state, tmp_path, monkeypatch):
    with ms.MeasureSession(make_cfg(tmp_path)) as session:
        def late(*args, **kwargs):
            signal = np.pad(session.sweep.signal[:-4800], (96000, 0))
            return signal[:, None], None

        monkeypatch.setattr(ms, "run_take", late)
        with pytest.raises(ms.RefusalError, match="recording ended"):
            session.take(0)
        assert not session.takes_of(0)
        assert not list(Path(session.outdir).glob("take*.wav"))


def test_interrupted_sweep_is_not_saved(shim_state, tmp_path, monkeypatch):
    with ms.MeasureSession(make_cfg(tmp_path)) as session:
        def interrupted(*args, **kwargs):
            signal = session.sweep.signal.copy()
            signal[50880:51904] = 0
            return np.pad(signal, (96000, 24000))[:, None], None

        monkeypatch.setattr(ms, "run_take", interrupted)
        with pytest.raises(ms.RefusalError, match=r"1[.]0[67].*s into the sweep .*3[.]0[67]"):
            session.take(0)
        assert not session.takes_of(0)
        assert not list(Path(session.outdir).glob("take*.wav"))


def test_debug_retries_keep_each_refused_capture(shim_state, tmp_path,
                                                monkeypatch, capsys):
    import soundfile as sf

    monkeypatch.setenv(ms.DEBUG_RAW_ENV, str(tmp_path / "debug"))
    cfg = ms.SessionConfig(sink="test_sink", source="test_source",
                           samples=131072, play_map={"FL": 0})
    with ms.MeasureSession(cfg) as session:
        folder = Path(session.outdir)

        def capture(*args, raw_dump_path, **kwargs):
            signal = session.sweep.signal.copy()
            if gap:
                signal[gap:gap + 1024] = 0
            data = np.pad(signal, (96000, 24000))[:, None]
            sf.write(raw_dump_path, data, session.sweep.fs, subtype="FLOAT")
            return data, None

        monkeypatch.setattr(ms, "run_take", capture)
        refused = {}
        for attempt, gap in enumerate((50880, 137), 1):
            with pytest.raises(ms.RefusalError, match="1024 consecutive zero samples") as exc:
                session.take("FL", analyze=0)
            path = folder / f"rejected-001-FL-take01-raw-{attempt:02d}.wav"
            assert str(path) in capsys.readouterr().err
            assert str(path) not in str(exc.value)
            refused[path] = path.read_bytes()
            assert not list(folder.glob("001-*.wav"))
            assert not session.takes_of("FL")
        gap = None
        take = session.take("FL", analyze=0).take
        assert Path(take.wav_path) == folder / "001-FL-take01.wav"
        assert (folder / "001-FL-take01-raw.wav").is_file()
        assert {p: p.read_bytes() for p in folder.glob("rejected-*")} == refused


def test_debug_wavs_follow_the_target_row_across_edits(shim_state, tmp_path,
                                                       monkeypatch):
    import soundfile as sf
    import take_probe

    cfg = make_cfg(tmp_path, raw_capture_dump=True, play_map={"FL": 0, "FR": 0})
    with ms.MeasureSession(cfg) as session:
        folder = Path(session.outdir)

        def capture(*args, raw_dump_path, **kwargs):
            signal = session.sweep.signal * next(gain)
            data = np.pad(signal, (96000, 24000))[:, None]
            sf.write(raw_dump_path, data, session.sweep.fs, subtype="FLOAT")
            return data, None

        def pair(rec, stem):
            assert Path(rec.wav_path) == folder / (stem + ".wav")
            return tuple((folder / (stem + suffix)).read_bytes()
                         for suffix in (".wav", "-raw.wav"))

        gain = iter((1., .9, .8, .7))
        monkeypatch.setattr(ms, "run_take", capture)
        # A reopened profile already has an FL row, without a local WAV.
        session.adopt_take("FL", ms.TakeRecord(
            "old", "FL", session.freqs, np.zeros_like(session.freqs),
            1., 50., -10., 0, 0, None))
        left = session.take("FL", analyze=0).take
        pair(left, "001-FL-take02")
        assert take_probe.first_take(folder) == Path(left.wav_path)
        bad = session.take("FR", analyze=0).take
        original = pair(bad, "002-FR-take01")
        session.discard("FR", bad.id)
        right = session.take("FR", analyze=0).take
        replacement = pair(right, "003-FR-take01")
        assert pair(bad, "002-FR-take01-discarded") == original != replacement

        # A trash click while recording changes the row at publication.
        last, samples, _ = session.capture("FR", analyze=0)
        session.discard("FR", right.id)
        session.add_capture(last, samples)
        final = pair(last, "004-FR-take01")
        session.adopt_take("FR", right, position=0)
        assert pair(right, "003-FR-take01") == replacement
        assert pair(last, "004-FR-take02") == final
        session.discard("FR", right.id)
        assert pair(last, "004-FR-take01") == final
        assert pair(right, "003-FR-take01-discarded") == replacement
        assert len(list(folder.glob("[0-9]*.wav"))) == 8


def test_debug_session_does_not_overwrite_an_existing_folder(shim_state, tmp_path):
    session = ms.MeasureSession(make_cfg(tmp_path))
    folder = Path(session.outdir)
    folder.mkdir(parents=True)
    evidence = folder / "sweep.wav"
    evidence.write_bytes(b"old")
    with session:
        assert Path(session.outdir) != folder
        assert evidence.read_bytes() == b"old"


def test_debug_cancel_before_capture_leaves_no_wav(shim_state, tmp_path,
                                                    monkeypatch, capsys):
    def cancel(*args, **kwargs):
        raise sweep_io.MeasureCancelled()

    monkeypatch.setattr(ms, "run_take", cancel)
    with ms.MeasureSession(make_cfg(tmp_path, raw_capture_dump=True)) as session:
        with pytest.raises(sweep_io.MeasureCancelled):
            session.take(0)
        assert not list(Path(session.outdir).glob("*raw*.wav"))
        assert "Rejected capture" not in capsys.readouterr().err


def test_playback_tools_are_checked_only_when_arming(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    session = ms.MeasureSession(make_cfg(tmp_path), resolve=False)
    with pytest.raises(ms.RefusalError, match="pw-play"):
        session.arm(TWO_NODE_GRAPH)
