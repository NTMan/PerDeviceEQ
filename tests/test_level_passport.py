"""The level passport as the window writes it and reads it back, run
with the REAL methods unbound over a stub self. They need gi
(measure_window imports GTK at the top), so a GTK-less sandbox skips
and CI with xvfb judges.
"""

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
    w._walk_phase = None
    w._walk_why = None
    w._walk_probes = []
    w._walk_settled = None
    w._stop_asked = False
    w._map_pick = None
    w._map_live = lambda *a: None
    w._sync_relevel = lambda: None
    w._sync_level_fader = lambda: None
    w._ensure_pid = lambda: "p"
    w.sources = []
    w._store_headroom = (
        lambda *a: mw.MeasureWindow._store_headroom(w, *a))
    w.parent = types.SimpleNamespace(store=types.SimpleNamespace(
        get=lambda _pid: prof, save_user=saved.append))
    w.session = types.SimpleNamespace(
        sink=None, source=None, sweep=None, freqs=None,
        cfg=types.SimpleNamespace(channels=2, pre_silence=1.0,
                                  post_silence=0.5, ppo=96),
        sink_ident={"name": "sink"},
        source_ident={"name": "source", "route": "Microphone"},
        _gain_now=None,
        _channel_map=lambda ch: None,
        set_headroom=lambda *a: None)
    return w


def test_a_passport_names_the_column_that_heard_the_walk(monkeypatch):
    """The walk listens on the column its channel is heard through; the
    passport wrote the column in view, which is another wire as soon as
    two capsules are declared."""
    saved, heard = [], []

    def walk(*a, **k):
        heard.append(k["analyze"])
        return [{"level": 0.1, "mag_db": [0.0], "stopped_by": None}]
    monkeypatch.setattr(level_run, "headroom_map", walk)
    monkeypatch.setattr(mw, "GLib", _Idle)
    w = _walker(saved)
    mw.MeasureWindow._walk_map(w, 1, lambda *a: None, 0.12, [])
    assert heard == [1]
    assert saved, "the walk was not written down"
    got = saved[-1]["passport"]["FR"]["conditions"]["capture_channel"]
    assert got == 1, ("the passport names column %r, the walk listened "
                      "on column 1" % got)


def test_a_passport_names_the_jack_the_walk_was_on(monkeypatch):
    """A jack chosen in the open window is switched on a thread after
    the session is built, so the session goes on naming the jack before
    it. By the end of the walk the window's source list shows the jack
    the walk was on."""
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
    mw.MeasureWindow._walk_map(w, 0, lambda *a: None, 0.12, [])
    got = saved[-1]["passport"]["FL"]["conditions"]["route"]
    assert got == "Line In", ("the passport names %r, the jack before the "
                              "switch" % got)


def test_a_node_the_list_no_longer_shows_keeps_the_session_s_jack(
        monkeypatch):
    saved = []
    monkeypatch.setattr(level_run, "headroom_map", lambda *a, **k: [
        {"level": 0.1, "mag_db": [0.0], "stopped_by": None}])
    monkeypatch.setattr(mw, "GLib", _Idle)
    w = _walker(saved)
    mw.MeasureWindow._walk_map(w, 0, lambda *a: None, 0.12, [])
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
                              cal={}, _takes_pending=None)
    synced = []
    w._stored_takes = lambda: {}
    w._persist_mic = lambda by_hand=False: None
    for name in ("_recompute_mic", "_rebuild_map_slots", "_update_pult"):
        setattr(w, name, lambda *a: None)
    w._sync_level_fader = lambda: synced.append("point")
    mw.MeasureWindow._point_col(w, 1, ["FR"])
    w._sync_level_fader = lambda: synced.append("take back")
    mw.MeasureWindow._undeclare_col(w, 1)
    assert synced == ["point", "take back"], (
        "the fader went on reading the passports against the columns "
        "as they were")
