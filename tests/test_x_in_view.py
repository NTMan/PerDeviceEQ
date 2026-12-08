"""The x follows the target in view. Only a nonempty one opens a dialog."""

import types

import pytest

gi = pytest.importorskip("gi")
try:
    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
except ValueError as e:      # gi without the typelibs
    pytest.skip(str(e), allow_module_level=True)

from perdeviceeq import measure_window as mw  # noqa: E402

M = mw.MeasureWindow


class _Button:
    def __init__(self, live, tip):
        self.live, self.tip = live, tip

    def set_sensitive(self, on):
        self.live = on

    def set_tooltip_text(self, text):
        self.tip = text


def _window(selected, x_live, x_tip):
    """FL has a take, FR has none; the x as it was last dressed."""
    w = types.SimpleNamespace(
        ch_keys=["FL", "FR"], _selected_ch=selected, edit_pid=None,
        _run_target=None, tabs=None, _map_pick=None, _rebuild_ack=False,
        _del_btn=_Button(x_live, x_tip))
    w.session = types.SimpleNamespace(
        takes_of=lambda key: ["t1"] if key == "FL" else [])
    for name in ("_sync_relevel", "_sync_level_fader", "_ladder_repaint",
                 "_dress_act_row", "_refresh_gain", "_rebuild_page",
                 "_dress_sweep", "_update_pult"):
        setattr(w, name, lambda *a: None)
    # the real methods, looked up at the call: a window from before
    # this change lacks one of them, and it should fail on what it does
    for name in ("_dress_del_button", "_target_is_empty", "_key_of",
                 "_measuring"):
        setattr(w, name,
                (lambda n: lambda *a: getattr(M, n)(w, *a))(name))
    return w


def test_picking_an_empty_target_offers_immediate_removal():
    w = _window(0, True, "Delete target FL…")
    M._select_channel(w, 1)
    assert w._del_btn.live
    assert w._del_btn.tip == "Remove this target"


def test_picking_a_target_with_takes_offers_confirmation():
    w = _window(1, True, "Remove this target")
    M._select_channel(w, 0)
    assert w._del_btn.live
    assert w._del_btn.tip == "Delete target FL…"
