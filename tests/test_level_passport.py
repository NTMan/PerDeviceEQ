"""The level passport as the window writes it and reads it back, run
with the REAL methods unbound over a stub self. They need gi
(measure_window imports GTK at the top), so a GTK-less sandbox skips
and CI with xvfb judges.
"""

import math
import types

import pytest

gi = pytest.importorskip("gi")
try:
    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
except ValueError as e:      # gi without the typelibs
    pytest.skip(str(e), allow_module_level=True)

from perdeviceeq import level_run, measure_window as mw  # noqa: E402


class _Idle:
    """GLib.idle_add with no main loop: run it now."""

    @staticmethod
    def idle_add(fn, *a):
        fn(*a)
        return 0


def _walker(saved):
    """A window with two capsules, FL heard on column 0 and FR on 1,
    and the microphone card open on column 0."""
    prof = {"id": "p", "name": "p"}
    w = types.SimpleNamespace()
    w.ch_keys = ["FL", "FR"]
    w.mic_of = {0: 0, 1: 1}
    w.mic_col = 0
    w._run_limit = None
    w._walk_phase = None
    w._walk_why = None
    w._walk_probes = []
    w._run_output = "AUX6"
    w._walk_settled = None
    w._stop_asked = False
    w._map_pick = None
    w._map_live = lambda *a: None
    w._sync_relevel = lambda: None
    w._sync_level_fader = lambda: None
    w._ensure_pid = lambda: "p"
    w.sources = []
    # what the pre-flight put on the two columns for this run: 10% and
    # 50%, which no average of the two is
    w._run_gains = [0.1, 0.5]
    w._run_gain_kind = "analog"
    w._run_gain = lambda col: mw.MeasureWindow._run_gain(w, col)
    w._commit_name = lambda: None
    w._source_name = lambda: None
    w._show_map_edit = lambda *a: None
    w._map_entry = mw.MeasureWindow._map_entry.__get__(w)
    w._save_map_edit = mw.MeasureWindow._save_map_edit.__get__(w)
    w.parent = types.SimpleNamespace(store=types.SimpleNamespace(
        get=lambda _pid: prof, save_user=saved.append))
    w.parent._push_history = lambda *a: None
    w.parent.current_pid = "other"
    w.session = types.SimpleNamespace(_level_found=None,
        sink=None, source=None, sweep=None, freqs=None,
        cfg=types.SimpleNamespace(channels=2, pre_silence=1.0,
                                  post_silence=0.5, ppo=96),
        sink_ident={"name": "sink"},
        source_ident={"name": "source", "route": "Microphone"},
        _gain_now=None,
        _channel_map=lambda ch: "FLC",
        set_headroom=lambda *a: None)
    w._key_of = lambda ch: mw.MeasureWindow._key_of(w, ch)
    return w


def _walk_and_commit(w, ch):
    w._run_target, w._run_col = w.ch_keys[ch], w.mic_of[ch]
    level, found, rungs = mw.MeasureWindow._walk_map(w, lambda *a: None, 0.12, [])
    mw.MeasureWindow._commit_map(w, dict(rungs=rungs, level=level, found=found))


def test_a_passport_names_the_column_that_heard_the_walk(monkeypatch):
    """The walk listens on the column its channel is heard through; the
    passport wrote the column in view, which is another wire as soon as
    two capsules are declared."""
    saved, heard = [], []

    def walk(*a, **k):
        heard.append((k["analyze"], k["play_map"]))
        return [{"level": 0.1, "mag_db": [0.0], "stopped_by": None}]
    monkeypatch.setattr(level_run, "headroom_map", walk)
    monkeypatch.setattr(mw, "GLib", _Idle)
    w = _walker(saved)
    _walk_and_commit(w, 1)
    assert heard == [(1, "FLC")]
    assert saved, "the walk was not written down"
    assert saved[-1]["passport"]["FR"]["conditions"]["output_channel"] == "AUX6"
    got = saved[-1]["passport"]["FR"]["conditions"]["capture_channel"]
    assert got == 1, ("the passport names column %r, the walk listened "
                      "on column 1" % got)


def test_a_passport_names_the_jack_the_walk_was_on(monkeypatch):
    """prepare_sweep read the jack at the start. The next heartbeat
    already shows a different one when the walk finishes."""
    saved = []
    monkeypatch.setattr(level_run, "headroom_map", lambda *a, **k: [
        {"level": 0.1, "mag_db": [0.0], "stopped_by": None}])
    monkeypatch.setattr(mw, "GLib", _Idle)
    w = _walker(saved)
    w.session.source_ident = {"name": "cm106", "route": "Microphone"}
    w.sources = [{"name": "cm106#analog-input-linein", "node": "cm106",
                  "routes": [{"description": "Microphone",
                              "active": False},
                             {"description": "Line In", "active": True}]}]
    _walk_and_commit(w, 0)
    got = saved[-1]["passport"]["FL"]["conditions"]["route"]
    assert got == "Microphone"


def test_a_walk_records_the_gain_of_the_column_that_heard_it(monkeypatch):
    """The passport wrote the gain of the session's last TAKE as the
    walk's: here a take on column 0 at 10%, while FR is walked on
    column 1, which the pre-flight put at 50%. Each rung now carries
    what the pre-flight put on its column, and the conditions claim no
    gain for the walk."""
    saved = []

    class Got:
        def __init__(self, db):
            self.mag_db = [db] * 4
            self.noise_dbfs = -80.0
            self.signal_dbfs = -40.0

    def play(back, name, sink, source, wav, duration, channels,
             sweep, fr, analyze, v, play_map, limit=None):
        db = 60.0 * math.log10(v / 0.12)
        return None, -30.0 + db, False, Got(db)

    class Back:
        def moratorium_begin(self, *a, **k):
            pass

        def moratorium_end(self, *a, **k):
            pass
    monkeypatch.setattr(level_run, "_play_rung", play)
    monkeypatch.setattr(level_run.pw_backend, "backend", lambda: Back())
    monkeypatch.setattr(mw, "GLib", _Idle)
    w = _walker(saved)
    w.session.freqs = [100.0, 200.0, 400.0, 800.0]
    w.session._gain_now = [0.1, "hardware"]      # the last take's
    _walk_and_commit(w, 1)
    fr = saved[-1]["passport"]["FR"]
    said = fr["conditions"].get("capture_gain")
    assert said is None, ("the passport names %r, the gain of the last "
                          "take, for a walk heard on column 1 at 50%%"
                          % (said,))
    assert len(fr["rungs"]) >= 2
    assert [r["capture_gain"] for r in fr["rungs"]] == \
        [[0.5, "analog"]] * len(fr["rungs"])


def test_the_search_records_the_column_that_hears_it(monkeypatch):
    """The search's sweeps carry the gain of the same column as the
    map's."""
    asked = []

    def hunt(*a, **k):
        asked.append(k.get("gain_of", lambda: "nothing to give")())
        return None, []
    monkeypatch.setattr(level_run, "hunt", hunt)
    w = _walker([])
    w._walk_keep = None
    w._walk_replay = None
    w._run_target, w._run_col = "FR", 1
    mw.MeasureWindow._hunt_level(w)
    assert asked == [[0.5, "analog"]]


def test_a_column_the_pre_flight_put_nothing_on_claims_nothing():
    w = _walker([])
    assert mw.MeasureWindow._run_gain(w, 2) is None
    w._run_gains = None                 # it wrote nothing, or failed
    assert mw.MeasureWindow._run_gain(w, 0) is None


def test_a_node_the_list_no_longer_shows_keeps_the_session_s_jack(
        monkeypatch):
    saved = []
    monkeypatch.setattr(level_run, "headroom_map", lambda *a, **k: [
        {"level": 0.1, "mag_db": [0.0], "stopped_by": None}])
    monkeypatch.setattr(mw, "GLib", _Idle)
    w = _walker(saved)
    _walk_and_commit(w, 0)
    assert saved[-1]["passport"]["FL"]["conditions"]["route"] == \
        "Microphone"


# ---- and reads it back --------------------------------------------

EARS = ("alsa_input.usb-miniDSP_E.A.R.S_Gain__0dB_00002-00"
        ".analog-stereo")
EARS2 = ("alsa_input.usb-miniDSP_E.A.R.S_Gain__0dB_00003-00"
         ".analog-stereo")
M62_IN1 = "alsa_input.usb-Topping_M62-00.HiFi__In1__source"
M62_MIC1 = "alsa_input.usb-Topping_M62-00.HiFi__Mic1__source"


def _reader(node, route, mic_of):
    """A window whose picker stands on `node`'s jack `route`, with the
    microphone card open on column 0."""
    w = types.SimpleNamespace()
    w.sink_node = "sink"
    w.ch_keys = ["FL", "FR"]
    w._mapped_targets = {"FL": "AUX5", "FR": "AUX8"}
    w.mic_of = mic_of
    w.mic_col = 0
    key = node + "#analog-input"
    w.mic_picker = types.SimpleNamespace(
        core=types.SimpleNamespace(node=key))
    w._selected_source = lambda: {
        "name": key, "node": node,
        "route": {"name": "analog-input", "description": route,
                  "active": True}}
    return w


def _walked(source, route, cols):
    return {"passport": {
        ch: {"rungs": [], "conditions": {
            "sink": "sink", "source": source, "route": route,
            "capture_gain": None, "capture_channel": col}}
        for ch, col in cols.items()}}


def test_a_replugged_microphone_is_the_one_that_walked():
    """The take rows' law, read by the passport as well: the E.A.R.S
    plugged in again comes back under another usb tail, and the take
    rows call it the same rig."""
    w = _reader(EARS2, "Microphone", {0: 0, 1: 0})
    prof = _walked(EARS, "Microphone", {"FL": 0, "FR": 0})
    assert mw.MeasureWindow._passport_drift(w, prof) == {}


def test_a_renamed_input_is_another_microphone():
    """Six of his passports were walked through the M62 input before it
    was renamed. Nothing can tell from the names that it is the same
    socket, and the take rows do not claim it either."""
    w = _reader(M62_MIC1, "IN 1", {0: 0, 1: 0})
    prof = _walked(M62_IN1, "IN 1", {"FL": 0, "FR": 0})
    assert mw.MeasureWindow._passport_drift(w, prof) == {
        "FL": {"microphone"}, "FR": {"microphone"}}


def test_a_target_is_compared_with_the_column_that_hears_it():
    """Two capsules, the card open on column 0: FR is heard on 1, and
    the tab in view says nothing about FR's passport."""
    w = _reader(EARS, "Microphone", {0: 0, 1: 1})
    prof = _walked(EARS, "Microphone", {"FL": 0, "FR": 1})
    assert mw.MeasureWindow._passport_drift(w, prof) == {}
    w.mic_of = {0: 0, 1: 0}          # FR pointed at the other capsule
    assert mw.MeasureWindow._passport_drift(w, prof) == {
        "FR": {"column"}}


def test_pointing_a_capsule_reads_the_passports_again():
    """Which column hears a target is a condition of its passport, and
    pointing a capsule, or taking one back, changes it."""
    w = types.SimpleNamespace(mic_ch=2, mic_cols=[0, 1], mic_col=0,
                              cal={}, _takes_pending=None, _run_col=None, _busy=False)
    synced = []
    w._listening = lambda col: mw.MeasureWindow._listening(w, col)
    w._sync_input_gain = lambda: None
    w._save_inputs = mw.MeasureWindow._save_inputs.__get__(w)
    w._stored_takes = lambda: {}
    w._save_mic_edit = lambda label, by_hand=False: None
    w._mic_labels = lambda: ["L", "R"]
    for name in ("_recompute_mic", "_rebuild_map_slots", "_update_pult"):
        setattr(w, name, lambda *a: None)
    w._sync_level_fader = lambda: synced.append("point")
    mw.MeasureWindow._point_col(w, 1, ["FR"])
    w._sync_level_fader = lambda: synced.append("take back")
    mw.MeasureWindow._undeclare_col(w, 1)
    assert synced == ["point", "take back"], (
        "the fader went on reading the passports against the columns "
        "as they were")


def test_only_a_known_change_of_sweep_output_invalidates_the_level():
    w = _reader(EARS, "Microphone", {0: 0, 1: 1})
    prof = _walked(EARS, "Microphone", {"FL": 0, "FR": 1})
    assert mw.MeasureWindow._passport_drift(w, prof) == {}
    prof["passport"]["FL"]["conditions"]["output_channel"] = "AUX6"
    assert mw.MeasureWindow._passport_drift(w, prof) == {"FL": {"output"}}
    w._mapped_targets["FL"] = "AUX6"
    assert mw.MeasureWindow._passport_drift(w, prof) == {}


def test_sweep_status_counts_the_probes_and_kept_rungs(monkeypatch):
    w = _walker([])
    w._run_target, w._run_col = "FR", 1
    w._run_gain_kind = "software"
    w._run_limit = types.SimpleNamespace(maximum=.76)
    w._walk_probes = [{"step": i} for i in range(1, 5)]
    w._walk_keep = 20
    w._walk_old = [{"level": i / 30} for i in range(1, 23)]
    w._walk_map = mw.MeasureWindow._walk_map.__get__(w)
    messages = []
    w._post_status = messages.append
    w._ladder_announce = lambda *a: None

    def walk(*args, on_level, **kwargs):
        on_level(20 / 30, "seating")
        on_level(.7550138068896523, 1)
        on_level(.7550138068896523, "overlap")
        on_level(.76, 2)
        return []

    monkeypatch.setattr(mw, "GLib", _Idle)
    monkeypatch.setattr(level_run, "headroom_map", walk)
    mw.MeasureWindow._hunt_level(w)
    assert messages[0] == "FR · Step 25 · Setup check at 66.67%"
    assert messages[1] == "FR · Step 25 · Measuring at 75.5%"
    assert "lower microphone gain" in messages[2]
    assert "76%" in messages[3] and "(step 26)" in messages[3]


def test_debug_raw_keeps_the_refused_probe_and_repeated_rung(monkeypatch, tmp_path):
    """Run the real capture writer, with only the hardware replaced."""
    import numpy as np
    import soundfile as sf
    from perdeviceeq import sweep_io

    w = _walker([])
    w._run_target, w._run_col = "FR", 1
    w._post_status = w._ladder_announce = lambda *a: None
    w.session.outdir = tmp_path
    w.session.sink = {"name": "sink", "id": 20}
    w.session.source = {"id": 21}
    assert mw._walk_raw_path(w.session, "FR") is None
    assert not list(tmp_path.iterdir())
    w.session.cfg.raw_capture_dump = True
    sweep = level_run.mc.default_sweep()
    chan = np.pad(sweep.signal * .01, (48000, 48000))
    data = np.column_stack((chan, np.zeros_like(chan))).astype("float32")
    back = types.SimpleNamespace(moratorium_begin=lambda *a, **k: None,
                                 moratorium_end=lambda: None,
                                 play=lambda *a, **k: types.SimpleNamespace(poll=lambda: 0))
    cap = types.SimpleNamespace(wait_frames=lambda *a, **k: None,
                                data=lambda: data, stop=lambda: None)
    monkeypatch.setattr(level_run.pw_backend, "backend", lambda: back)
    monkeypatch.setattr(sweep_io, "CaptureStream", lambda *a: cap)
    monkeypatch.setattr(sweep_io, "CAPTURE_LEAD_S", 0)
    monkeypatch.setattr(mw, "GLib", _Idle)

    # Resume at probe 2. Probe 1 goes only to the search controller.
    w._walk_replay = [{"step": 1, "level": .15, "peak_dbfs": -40.0, "snr_db": 30}]
    with pytest.raises(sweep_io.RefusalError):
        mw.MeasureWindow._hunt_level(w)
    first, = (tmp_path / "walk01-FR").glob("001-search-step02-*.wav")
    assert sf.info(first).subtype == "FLOAT"
    np.testing.assert_array_equal(sf.read(first)[0], data)

    data[:, 1] = chan
    w._walk_probes = [{"step": i} for i in range(1, 4)]
    w._walk_keep, w._walk_old = 0, [{"level": .12}]
    w._walk_map = mw.MeasureWindow._walk_map.__get__(w)
    monkeypatch.setattr(level_run, "MAP_MAX_RUNGS", 1)
    mw.MeasureWindow._hunt_level(w)
    assert first.is_file()
    assert sorted(p.name for p in (tmp_path / "walk02-FR").iterdir()) == [
        "001-rung-step04-0.12.wav", "002-scatter-step04-0.12.wav"]


def test_debug_raw_labels_the_kept_row_and_new_rungs(monkeypatch, tmp_path):
    w = _walker([])
    w._run_target, w._run_col = "FL", 0
    w.session.outdir = tmp_path
    w.session.cfg.raw_capture_dump = True
    w._post_status = w._ladder_announce = lambda *a: None
    w._walk_probes = [{"step": i} for i in range(1, 4)]
    w._walk_keep = 7
    w._walk_old = [{"level": i / 100} for i in range(19, 27)]
    w._walk_map = mw.MeasureWindow._walk_map.__get__(w)
    paths = []

    def walk(*args, on_level, raw_path, **kwargs):
        for level, step in [(.25, "seating"), (.25, "overlap"), (.26978, 1),
                            (.2913, 2), (.3145, 3), (.33963627719329953, 4)]:
            on_level(level, step)
            path = raw_path(step if isinstance(step, str) else "rung", level)
            paths.append(path)
        return []

    monkeypatch.setattr(mw, "GLib", _Idle)
    monkeypatch.setattr(level_run, "headroom_map", walk)
    mw.MeasureWindow._hunt_level(w)
    folder = tmp_path / "walk01-FL"
    assert paths == [str(folder / n) for n in [
        "001-seating-step10-0.25.wav", "002-overlap-step10-0.25.wav",
        "003-rung-step11-0.26978.wav", "004-rung-step12-0.2913.wav",
        "005-rung-step13-0.3145.wav", "006-rung-step14-0.33963627719329953.wav"]]
