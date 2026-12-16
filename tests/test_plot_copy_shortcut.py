"""Ctrl+C follows the focused row or its independent graph window."""
import pytest

pytest.importorskip("gi")
import test_canvas_history as history
from test_decay import _block
from gi.repository import Adw, Gtk

win, rig, ready = history.win, history.rig, history.ready


def _copy(scope):
    trigger = Gtk.ShortcutTrigger.parse_string("<Control>c").to_string()
    actions = [s.get_action() for c in scope.observe_controllers()
               if isinstance(c, Gtk.ShortcutController) for s in c
               if s.get_trigger().to_string() == trigger]
    action, = actions
    return action.activate(Gtk.ShortcutActionFlags.EXCLUSIVE, scope, None)


def test_copy_uses_current_plot_and_button_in_its_own_scope(ready, monkeypatch):
    m = ready
    history._record(m, 1, _block())
    history._record(m, 2, _block(echo_ms=5))
    m._take_plots.view.set_active(1)
    first, second = m._page["take_rows"]
    row = second._canvas
    assert row.area.grab_focus()
    assert _copy(second)
    assert row.actions.get_first_child().get_icon_name() == "object-select-symbolic"
    assert first._canvas.actions.get_first_child().get_icon_name() == "edit-copy-symbolic"
    for mime in ("image/png", "image/svg+xml"):
        assert m.get_clipboard().get_formats().contain_mime_type(mime)

    calls = []
    monkeypatch.setattr(m, "_copy_canvas", lambda p, b: calls.append((p, b)))
    key = ("take", "FL", 2)
    m._open_big(key)
    big, _, canvas = m._big[key]
    canvas.controls.zoom_in.emit("clicked")
    canvas.controls.zoom_in.grab_focus()
    assert _copy(big)
    button = canvas.actions.get_first_child()
    assert calls == [(canvas.plot, button)]
    canvas.controls.view.set_active(0)
    assert _copy(big)
    assert calls[-1] == (canvas.plot, button)
    assert calls[0][0] is not canvas.plot
    assert row.area.grab_focus()
    assert _copy(second)
    assert calls[-1] == (row.plot, row.actions.get_first_child())


def test_copy_yields_to_unavailable_plots_text_and_dialogs(ready, monkeypatch):
    m = ready
    history._record(m, 1)
    m._take_plots.view.set_active(1)
    row, = m._page["take_rows"]
    monkeypatch.setattr(m, "_copy_canvas", lambda *_: pytest.fail("unexpected copy"))
    row.grab_focus()
    assert not _copy(row)
    m._take_plots.view.set_active(0)
    m.name_row.grab_focus()
    assert not _copy(row)
    dialog = Adw.AlertDialog(heading="Test")
    dialog.add_response("close", "Close")
    dialog.present(m)
    assert not _copy(row)
    dialog.force_close()
