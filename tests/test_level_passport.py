"""The level passport as the window writes it, run with the REAL
methods unbound over a stub self. They need gi (measure_window imports
GTK at the top), so a GTK-less sandbox skips and CI with xvfb judges.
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
