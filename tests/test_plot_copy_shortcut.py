"""Ctrl+C copies an EQ or measurement plot without editing it."""
import pytest

pytest.importorskip("gi")
import test_canvas_history as history
from test_decay import _block
from gi.repository import Adw, GLib, Gtk
from test_measure_header import _until
from perdeviceeq import graph_clipboard, gui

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


def test_main_copies_the_pointed_eq_without_editing_or_moving_focus(win, monkeypatch):
    win.device_card.set_expanded(True)
    win.taste_card.set_expanded(True)
    win._on_taste_new()
    win._land_save()
    win.present()
    device, taste = win.view, win.taste_view
    _until(lambda: device.graph.get_mapped() and taste.tools.get_mapped())
    before = (device.get_bands(), taste.get_bands(), win._history.peek(False))
    for view in (device, taste):
        assert view.graph.get_parent() == view
        assert view.copy_button.get_mapped() and view.save_button.get_mapped()
        assert view.copy_button.get_focusable() and view.save_button.grab_focus()
    calls = []
    monkeypatch.setattr(graph_clipboard, "copy", lambda _, v, b: calls.append((v, b)))
    hit = None
    monkeypatch.setattr(win, "_under_pointer", lambda: hit)
    win.bypass_row.grab_focus()
    assert not _copy(win)  # two open graphs, neither chosen
    for target, other in ((taste, device), (device, taste)):
        assert other.save_button.grab_focus()
        focused = win.get_focus()  # GtkMenuButton focuses its internal toggle
        assert focused == other.save_button or focused.is_ancestor(other.save_button)
        hit = target.graph
        assert _copy(win)
        assert calls.pop() == (target, target.copy_button)
        assert win.get_focus() == focused
        hit = None
        assert _copy(win)
        assert calls.pop() == (other, other.copy_button)
        hit = target.graph
        target.set_sensitive(False)
        assert not _copy(win)
        target.set_sensitive(True)
    device._balance_spin.grab_focus()
    device._balance_spin.select_region(0, -1)
    assert not _copy(win)
    assert not calls
    assert (device.get_bands(), taste.get_bands(), win._history.peek(False)) == before


def test_main_copy_works_with_just_one_graph_and_leaves_default_clean(win, monkeypatch):
    win._load_profile(gui.CLEAN_ID)
    win.device_card.set_expanded(True)
    win.taste_card.set_expanded(True)
    win.present()
    _until(win.view.graph.get_mapped)
    assert not win.taste_view.tools.get_mapped()  # no active layer
    monkeypatch.setattr(win, "_under_pointer", lambda: None)
    win.bypass_row.grab_focus()
    assert _copy(win)
    for mime in ("image/png", "image/svg+xml"):
        assert win.get_clipboard().get_formats().contain_mime_type(mime)
    assert win.current_pid == gui.CLEAN_ID and not win.view.get_bands()
    assert not win.lookup_action("undo").get_enabled()
    win.device_card.set_expanded(False)
    assert not _copy(win)
    win._on_taste_new()
    _until(win.taste_view.tools.get_mapped)
    assert _copy(win)
    assert win.taste_view.copy_button.get_icon_name() == "object-select-symbolic"
    win.taste_card.set_expanded(False)
    assert not _copy(win)
    _until(lambda: not win.taste_view.tools.get_mapped())


def test_repeated_copy_restarts_the_same_buttons_feedback():
    button = Gtk.Button(icon_name="edit-copy-symbolic")
    graph_clipboard.flash(button, "edit-copy-symbolic")
    first = button._graph_timer
    graph_clipboard.flash(button, "edit-copy-symbolic")
    assert button.get_icon_name() == "object-select-symbolic"
    context = GLib.MainContext.default()
    assert context.find_source_by_id(first) is None
    context.find_source_by_id(button._graph_timer).set_ready_time(0)
    _until(lambda: button.get_icon_name() == "edit-copy-symbolic")
