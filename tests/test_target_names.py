"""The session keeps the takes under the targets' names.

Under indexes, removing a target shifted every take after it onto its
neighbour, so the + and the x rebuilt the whole session -- and a take
running in it was lost with it: in the real window, a target added
with the + during a sweep cost that sweep its take.

The window methods run unbound over a stub self; they need gi
(measure_window imports GTK at the top), so a GTK-less sandbox skips
and CI with xvfb judges.
"""

import types

import numpy as np
import pytest

gi = pytest.importorskip("gi")
try:
    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
except ValueError as e:      # gi without the typelibs
    pytest.skip(str(e), allow_module_level=True)

from perdeviceeq import measure_session as ms  # noqa: E402
from perdeviceeq import measure_window as mw, pw_backend  # noqa: E402

M = mw.MeasureWindow


def _rec(rid, target):
    f = np.array([100.0, 1000.0])
    return ms.TakeRecord(rid, target, f, np.zeros(2), 5.0, 50.0, -6.0,
                         0, 0, None)


def test_a_new_pairing_keeps_the_takes_and_moves_the_aim():
    """FL gone, C added on the third output: FR's take stays FR's,
    and C is aimed where the new pairing says."""
    ses = ms.MeasureSession.__new__(ms.MeasureSession)
    ses.cfg = ms.SessionConfig(sink="s", source="m", channels=1,
                               play_map={"FL": 0, "FR": 1})
    ses.sink_layout = ["FL", "FR", "RL", "RR"]
    fr = _rec(7, "FR")
    ses._takes = {"FR": [(fr, None)]}
    ses.set_play_map({"FR": 1, "C": 2})
    assert ses.takes_of("FR") == [fr]
    assert ses._channel_map("C") == "RL"
    assert ses._sink_index("FL") is None


class _Store:
    def __init__(self, profiles=None):
        self.profiles = profiles or {}
        self.saved = []

    def get(self, pid):
        return self.profiles.get(pid)

    def save_user(self, body):
        self.saved.append(body)
        self.profiles[body.get("id", "p1")] = body

    def pin_channel(self, node, ch, target):
        pass

    def pins_for(self, node):
        return {}


class _Session:
    """Takes by name, as the real session keeps them."""

    def __init__(self, takes):
        self.takes = takes
        self.maps = []

    def takes_of(self, key):
        return list(self.takes.get(key, []))

    def set_play_map(self, pm, device=None):
        self.maps.append(pm)


def _window(monkeypatch, keys, takes=None):
    monkeypatch.setattr(pw_backend, "live_device_key", lambda node: node)
    w = types.SimpleNamespace(
        ch_keys=list(keys), n_ch=len(keys), _selected_ch=0,
        edit_pid=None, sink_node="sink", _run_target=None,
        _sweep_choices={}, _sweep_device=None, _mapped_targets={}, _map_pick=None,
        session=_Session(takes or {}))
    prof = {"id": "p1", "ch_keys": list(keys),
            "channels": {k: {"bands": []} for k in keys}}
    w.parent = types.SimpleNamespace(store=_Store({"p1": prof}))
    w._pw_output_channels = lambda node: ["FL", "FR", "RL", "RR"]
    w._ensure_pid = lambda: "p1"
    w._commit_name = lambda: None
    w._record_take_edit = lambda *a: None
    w.parent._record_profile_edit = lambda *args: None
    w._edit_target = M._edit_target.__get__(w)
    w._show_targets = M._show_targets.__get__(w)
    w.rebuilt = []
    w._rebuild_session = lambda: w.rebuilt.append(True)
    for name in ("_recompute_mic", "_rebuild_map_slots",
                 "_refresh_all"):
        setattr(w, name, lambda *a: None)
    # the real methods, looked up at the call: a window from before
    # this change has some of them under other signatures or not at
    # all, and it should fail on what it does, not on being built
    for name in ("_measuring", "_key_of", "_target_is_empty",
                 "_positions", "_play_map", "_commit_live_take"):
        setattr(w, name,
                (lambda n: lambda *a: getattr(M, n)(w, *a))(name))
    return w


def test_the_plus_leaves_the_session_alone(monkeypatch):
    w = _window(monkeypatch, ["FL", "FR"])
    M._add_pair(w, "FC")
    assert w.ch_keys == ["FL", "FR", "FC"]
    assert w.rebuilt == [], (
        "the + rebuilt the session -- a take running in it is lost")


def test_the_x_leaves_the_session_alone(monkeypatch):
    w = _window(monkeypatch, ["FL", "FR"])
    M._del_pair(w)
    assert w.ch_keys == ["FR"]
    assert w.rebuilt == [], (
        "the x rebuilt the session -- a take running in it is lost")


def test_the_session_gets_the_physical_output_names(monkeypatch):
    w = _window(monkeypatch, ["FL", "FR"])
    w._busy = False
    w.sink_desc = "Speakers"
    w._limit_device = "sink"
    w._sink_gone = False
    w.routing = types.SimpleNamespace(set_device=lambda *args: None)
    w._dress_sweep = lambda: None
    M._dress_outputs(w)
    assert w.session.maps == [{"FL": "FL", "FR": "FR"}], (
        "the session was told %r" % w.session.maps)


def test_takes_stay_with_their_target_when_one_before_it_goes(
        monkeypatch):
    """C, empty, is removed from between FL and FR. FR moves to C's
    old position, and its takes must move with it: looked up by
    position they were C's (none), and FR's x went live with three
    takes on it."""
    w = _window(monkeypatch, ["FL", "C", "FR"],
                takes={"FR": [_rec(1, "FR")]})
    w._selected_ch = 1
    M._del_pair(w)
    assert w.ch_keys == ["FL", "FR"]
    assert not M._target_is_empty(w, 1), (
        "FR's takes were looked up at the position C used to hold")


def test_a_take_is_stored_under_the_target_it_was_started_for(
        monkeypatch):
    """The take keeps its target's name; the tab's position can have
    moved by the time the sweep ends."""
    stored = []
    monkeypatch.setattr(
        mw.measure_build, "commit_take",
        lambda store, pid, session, target, key, take_id, **k:
        stored.append((target, key, take_id)) or
        {"take": "c%d" % take_id, "session": "s"})
    w = _window(monkeypatch, ["FR"])
    w.cal = {}
    w._source_info = lambda: None
    w._canvas_session = None
    w._canvas_ids = {}
    w._error = lambda text: stored.append(("error", text))
    for name in ("_ladder_repaint", "_set_row_sensitive", "_update_pult",
                 "_say", "_source_name"):
        setattr(w, name, lambda *a: None)
    w.memory = types.SimpleNamespace(remember=lambda *a, **k: None)
    w._run_cal = w._run_info = None
    w.session.add_capture = lambda rec, samples: None
    take = (_rec(4, "FR"), None, [])
    M._measure_done(w, {"error": None, "capture": take,
                           "level": None, "found": None, "word": None})
    assert stored == [("FR", "FR", 4)], (
        "the take was stored as %r" % stored)
    assert w._canvas_ids == {("FR", 4): "c4"}
