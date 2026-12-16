"""Measure can look at another profile without switching to it."""
from copy import deepcopy
import csv

import pytest

pytest.importorskip("gi")
import test_canvas_history as history
from test_decay import _block
from gi.repository import Gio, GLib, Gtk
from perdeviceeq import curve_view, impulse_view, measure_core as mc, response_pair

win, rig, ready = history.win, history.rig, history.ready


def _pick(menu, text, pid=None):
    entry, = [e for e in menu.core.sinks if e["desc"].startswith(text)
              and e.get("card") == pid]
    menu._act.activate(GLib.Variant("s", entry["name"] or ""))


def _foreign(m):
    # A copy can have the same IDs. Give it a different grid, rate and
    # channel, while leaving its first take ID identical to the live one.
    copy = deepcopy(m.parent.store.get(m.edit_pid))
    copy.update(id="other", name="Long profile name " * 12 + "Avant", ch_keys=["FR"])
    measurement = copy["measurement"]
    measurement["grid"] = {"f_lo": 30, "f_hi": 18000, "ppo": 24}
    for t in measurement["takes"]:
        t.update(channel="FR", mag_db_uncal=[-3.] * len(mc.log_grid(30, 18000, 24)),
                 linear_ir=_block(rate=44100, echo_ms=10))
        measurement["sessions"][t["session"]]["sweep"]["fs"] = 44100
    m.parent.store.save_user(copy)
    return copy


def _open(m):
    key = ("take", "FL", 1)
    m._open_big(key)
    return m._big[key][2]


def test_cross_profile_pair_uses_own_samples_and_leaves_playback_alone(ready, monkeypatch, tmp_path):
    m, w = ready, ready.parent
    history._record(m, 1, _block(echo_ms=5))
    history._record(m, 2, _block())
    _foreign(m)
    before = deepcopy((w.store.profiles, w.store.bindings, w.current_pid, w.graphs))
    undo = w._history.peek(False)
    chart = _open(m)
    s = chart.selector
    assert s.compare.btn.get_label() == "Off"
    _pick(s.compare, "FR · Take 1", "other")
    assert s.second.id == m._canvas_ids["FL", 1]
    assert isinstance(chart.plot, response_pair.Plot)
    a, b = chart.plot.lines
    assert a[1].values[0] == 1.001  # full precision live record
    assert b[0][0] == 30 and b[1].values[0] == -3.
    assert "Avant" in chart.plot.labels[1]
    assert len(s.compare.btn.get_label()) < 50
    c = chart.controls
    c.view.set_active(1)
    c.zoom_in.emit("clicked")
    c.cursor.ms, c.cursor.locked = .2, True
    interval = c.interval
    assert chart.plot.fs == 48000 and chart.plot.other.fs == 44100
    _pick(s.main, "FL · Take 2")
    assert chart.plot.cursor.ms == .2 and c.interval == interval
    assert "Take 2" in chart.plot.labels[0]
    assert "Take 1" in chart.plot.labels[1]
    assert chart.area.get_root().get_title() == "FL · take 2 of 2"
    assert s.sweep["fs"] == 44100
    saved = []
    path = tmp_path / "pair.csv"

    def choose(dialog, parent, cancel, done):
        saved.append(dialog.get_initial_name())
        _pick(s.compare, "Off")
        done(dialog, None)

    monkeypatch.setattr(Gtk.FileDialog, "save", choose)
    monkeypatch.setattr(Gtk.FileDialog, "save_finish",
                        lambda *_: Gio.File.new_for_path(str(path)))
    chart.actions.get_last_child().get_popover().get_child().get_last_child().emit("clicked")
    assert "-vs-" in saved[0] and "Take_2" in saved[0]
    assert len(saved[0].encode()) <= 255
    assert {r["series"] for r in csv.DictReader(path.read_text().splitlines())} == {"A", "B"}
    assert chart.plot.other is None and s.compare.btn.get_label() == "Off"
    assert (w.store.profiles, w.store.bindings, w.current_pid, w.graphs) == before
    assert w._history.peek(False) == undo


def test_local_selection_survives_renumbering_then_removes_only_missing_partner(ready):
    m = ready
    for i in [1, 2, 3]:
        history._record(m, i, _block(echo_ms=i))
    chart = _open(m)
    s = chart.selector
    _pick(s.main, "FL · Take 2")
    _pick(s.compare, "FL · Take 3")
    partner = s.compare.core.node
    m._make_discard_cb("FL", 1)(None)
    assert chart.record.id == 2 and s.second.id == 3 and s.compare.core.node == partner
    assert chart.plot.labels[1].endswith("FL · Take 2")
    m.parent._undo()
    assert chart.plot.labels[1].endswith("FL · Take 3")
    m._make_discard_cb("FL", 3)(None)
    assert s.compare.btn.get_label() == "Off" and s.second is None
    assert isinstance(chart.plot, curve_view.Plot) and chart.record.id == 2
    m._make_discard_cb("FL", 2)(None)
    assert not m._big


def test_mean_has_no_impulse_and_missing_partner_never_invents_one(ready):
    m = ready
    history._record(m, 1, _block())
    history._record(m, 2)
    m._take_plots.view.set_active(1)
    chart = _open(m)
    s = chart.selector
    _pick(s.compare, "FL · Take 2")
    assert chart.plot is None and not chart.actions.is_sensitive()
    assert "comparison" in chart.message.get_text()
    chart.controls.view.set_active(0)
    assert isinstance(chart.plot, response_pair.Plot)
    _pick(s.main, "FL · Mean")
    assert isinstance(chart.plot, curve_view.Plot)
    assert not chart.controls.view.get_sensitive() and not s.pair.get_visible()
    _pick(s.main, "FL · Take 1")
    assert chart.controls.view.get_sensitive() and s.second is None
    chart.controls.view.set_active(1)
    assert isinstance(chart.plot, impulse_view.Plot)


def test_foreign_deletion_drops_comparison_without_using_clean(ready):
    m = ready
    history._record(m, 1, _block())
    _foreign(m)
    chart = _open(m)
    _pick(chart.selector.compare, "FR · Take 1", "other")
    assert isinstance(chart.plot, response_pair.Plot)
    m.parent.store.delete_user("other")
    m._refresh_big()
    assert isinstance(chart.plot, curve_view.Plot)
    assert chart.selector.second is None and not chart.selector.compare.btn.get_sensitive()
