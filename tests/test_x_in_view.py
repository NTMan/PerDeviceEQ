"""The x beside the targets answers for the target in view.

It was dressed only with the +, so it answered for whichever target
was in view when the + was last dressed: in the real window over the
test shims, after a take on FL, picking FR left the x dead with "This
target has measurements -- delete its takes first" on a target with
none (in the field: "phantom takes"); and with the x dressed live on
an empty FR, picking FL left it live over FL's take.

Real MeasureWindow methods over a stub self; they need gi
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
                 "_rebuild_map_slots", "_refresh_gain", "_rebuild_page",
                 "_dress_sweep", "_update_pult"):
        setattr(w, name, lambda *a: None)
    # the real methods, looked up at the call: a window from before
    # this change lacks one of them, and it should fail on what it does
    for name in ("_dress_del_button", "_target_is_empty", "_key_of",
                 "_measuring"):
        setattr(w, name,
                (lambda n: lambda *a: getattr(M, n)(w, *a))(name))
    return w


def test_picking_an_empty_target_after_one_with_takes_frees_the_x():
    w = _window(0, False,
                "This target has measurements -- delete its takes first")
    M._select_channel(w, 1)
    assert w._del_btn.live is True, (
        "FR, with no takes, kept the x FL's take had put out: %r"
        % w._del_btn.tip)
    assert w._del_btn.tip == "Remove this target"


def test_picking_a_target_with_takes_puts_the_x_out():
    w = _window(1, True, "Remove this target")
    M._select_channel(w, 0)
    assert w._del_btn.live is False, (
        "the x stayed live over FL's take")
    assert w._del_btn.tip == (
        "This target has measurements -- delete its takes first")
