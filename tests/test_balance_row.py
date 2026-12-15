"""The Balance row of a device channel's editor, and the window behind it.

The row stands above the column header, a gain field with two decimals
and either sign and nothing else of a band's. The window keeps the
balance in the channel's slot: the tab in view shows it, an edit of it
is an edit of the correction like a band's, a file of bands leaves it
alone, and the meter and the headroom reading hear it. Needs gi; a
GTK-less sandbox skips and CI with xvfb judges."""
import ast
import pathlib
import types

import pytest

gi = pytest.importorskip("gi")
try:
    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
except ValueError as e:                        # pragma: no cover
    pytest.skip(str(e), allow_module_level=True)

from gi.repository import Gtk                  # noqa: E402

from perdeviceeq import eq, gui                # noqa: E402
from perdeviceeq.peq_view import PeqView       # noqa: E402

PK = {"type": "PK", "freq": 1000.0, "gain": 3.0, "q": 1.0,
      "enabled": True}


def _text(w):
    return w.get_label() if isinstance(w, Gtk.Label) else None


class _Row:
    def __init__(self, on):
        self.on = on

    def get_active(self):
        return self.on


def _win(slots, **kw):
    return types.SimpleNamespace(slots=slots, **kw)


def test_the_row_stands_above_the_header():
    got = []
    v = PeqView(lambda *a: None, on_balance=got.append)
    v.set_bands([PK])
    v.set_balance(-1.3)
    assert _text(v.grid.get_child_at(1, 0)) == "Balance"
    spin = v.grid.get_child_at(3, 0)
    assert isinstance(spin, Gtk.SpinButton)
    assert spin.get_digits() == 2
    assert spin.get_value() == pytest.approx(-1.3)
    lo, hi = spin.get_range()
    assert lo < 0.0 < hi
    # nothing else of a band's: no colour, type, frequency, Q,
    # switch or bin
    assert [c for c in (0, 2, 4, 5, 6, 7)
            if v.grid.get_child_at(c, 0) is not None] == []
    # the header sets it off from the bands under it
    assert _text(v.grid.get_child_at(1, 1)) == "Type"
    assert isinstance(v.grid.get_child_at(1, 2), Gtk.DropDown)
    assert got == []                   # showing it is not an edit
    spin.set_value(-1.37)
    assert got == [-1.37]
    # a table rebuilt keeps what it showed
    v.set_bands([PK, dict(PK, freq=2000.0)])
    assert v.grid.get_child_at(3, 0).get_value() == pytest.approx(-1.37)


def test_the_taste_has_no_row():
    v = PeqView(lambda *a: None)
    v.set_bands([PK])
    assert _text(v.grid.get_child_at(1, 0)) == "Type"


def test_the_window_gives_the_device_view_the_row_and_the_taste_none():
    src = (pathlib.Path(__file__).resolve().parents[1]
           / "perdeviceeq" / "gui.py").read_text(encoding="utf-8")
    views = [n for n in ast.walk(ast.parse(src))
             if isinstance(n, ast.Call) and ast.unparse(n.func) == "PeqView"]
    kw = {ast.unparse(n.args[0]): {k.arg for k in n.keywords}
          for n in views}
    assert "on_balance" in kw["self._on_view_changed"]
    assert "on_balance" not in kw["self._on_taste_view_changed"]


def test_a_slot_holds_the_balance_and_gives_it_back():
    s = gui._slot_from({"bands": [PK], "balance": -1.3})
    assert s["balance"] == -1.3
    assert isinstance(s["bands"][0], eq.Band)
    win = _win({"FL": s, "FR": gui._slot_from({"bands": [PK]})})
    assert gui.EqWindow._slot_to_dict(win, "FL") == {
        "bands": [PK], "balance": -1.3}
    assert gui.EqWindow._slot_to_dict(win, "FR") == {"bands": [PK]}


def test_the_tab_in_view_shows_its_balance():
    shown = {}
    view = types.SimpleNamespace(
        export_parts=None,
        set_bands=lambda b: shown.update(bands=b),
        set_balance=lambda db: shown.update(balance=db),
        set_floor=lambda f: None, set_zone=lambda z: None,
        set_preamp=lambda p: None)
    win = _win({"FR": gui._slot_from({"bands": [PK], "balance": -0.4})},
               _loading=False, tabs=types.SimpleNamespace(select=lambda ch: None),
               preamp=-3.0, current_pid="p",
               _put_preamp=lambda v: None,
               store=types.SimpleNamespace(get=lambda pid: {"name": "P"}),
               view=view, _sync_view_curves=lambda: None,
               _update_headroom=lambda: None,
               _dress_remove_target=lambda: None)
    gui.EqWindow._load_slot(win, "FR")
    assert win.cur_ch == "FR"
    assert shown == {"bands": [PK], "balance": -0.4}


def test_an_edit_of_the_balance_is_an_edit_of_the_correction():
    """The slot first, so that a built-in forked by the edit is forked
    with it; then the device hears it, Auto follows and the save and the
    undo step come, as for a band."""
    seen = []
    win = _win({"FL": gui._new_slot()}, _loading=False, cur_ch="FL")
    win._ensure_editable = lambda: seen.append(
        ("fork", win.slots["FL"]["balance"]))
    win._on_edit = lambda step: seen.append(step)
    gui.EqWindow._on_balance_changed(win, -0.75)
    assert seen == [("fork", -0.75), "Change Balance (FL)"]
    win._loading = True                # a tab being shown is no edit
    gui.EqWindow._on_balance_changed(win, -2.0)
    assert win.slots["FL"]["balance"] == -0.75 and len(seen) == 2


def test_a_file_of_bands_leaves_the_balance():
    seen = []
    win = _win({"FL": gui._slot_from({"bands": [PK], "balance": -1.3})},
               cur_ch="FL", _load_slot=lambda ch: seen.append(ch),
               _ensure_editable=lambda: None, _on_edit=lambda step: None)
    bands = [eq.Band.from_dict(dict(PK, gain=-2.0))]
    gui.EqWindow._apply_rew_import(win, bands)
    assert win.slots["FL"]["bands"] is bands
    assert win.slots["FL"]["balance"] == -1.3
    assert seen == ["FL"]


def test_the_meter_hears_each_channels_balance():
    body = {"ch_keys": ["FL", "FR"], "floor_hz": 80,
            "channels": {"FL": {"bands": [PK], "balance": -1.3},
                         "FR": {"bands": [PK]}}}
    win = _win({}, bypass_row=_Row(False), sink_keys=["FL", "FR", "AUX0"],
               live=True, node="sink", preamp=-4.0, _dev=lambda: "sink",
               store=types.SimpleNamespace(pins_for=lambda node: {}),
               _working_body=lambda: body,
               pref_layers=types.SimpleNamespace(active_bands=lambda: [PK]))
    win._graph_slots = lambda p: gui.EqWindow._graph_slots(win, p)
    win._applied_chains = lambda: gui.EqWindow._applied_chains(win)
    pre, chains, bals = gui.EqWindow._meter_chains(win)
    assert pre == -4.0 and bals == [-1.3, 0.0, 0.0]
    assert [b.type for b in chains[0]] == ["PK"] + ["HP"] * 4 + ["PK"]
    assert [b.to_dict() for b in chains[2]] == [PK]  # taste alone
    win.bypass_row = _Row(True)
    assert gui.EqWindow._meter_chains(win) == (
        0.0, [[], [], []], [0.0, 0.0, 0.0])


def test_what_the_rig_receives_counts_the_balance():
    p = {"passport": {"FL": {"rungs": [{"level": 0.1}]}}}
    win = _win({}, cur_ch="FR", preamp=-3.0, current_pid="p",
               store={"p": p}, node="sink", bypass_row=_Row(False),
               _positions=lambda: {"AUX0": "FL"},
               _applied_chains=lambda: [("AUX0", -1.0, [])])
    deliver = gui.EqWindow._delivered_db
    assert list(deliver(win, [100., 1000.])["FL"]) == pytest.approx([-4., -4.])
    assert list(deliver(win, [100.], preamp=-2.)["FL"]) == [-3.]
    win.bypass_row = _Row(True)
    assert list(deliver(win, [100.], preamp=-2.)["FL"]) == [0.]
