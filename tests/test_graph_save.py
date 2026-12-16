"""Save both main graphs through their menus, replacing only the native chooser."""
import xml.etree.ElementTree as ET

import pytest

pytest.importorskip("gi")
import test_profile_history as history
from gi.repository import Gio, GLib, Gtk
from test_measure_header import _until

win = history.win


def test_eq_save_offers_both_formats_and_writes_the_selected_one(win, tmp_path, monkeypatch):
    win.device_card.set_expanded(True)
    win.taste_card.set_expanded(True)
    win._on_taste_new()
    win._land_save()
    win.present()
    _until(lambda: win.view.save_button.get_mapped() and win.taste_view.save_button.get_mapped())
    before = (win.view.get_bands(), win.taste_view.get_bands(), win._history.peek(False))
    requests = []

    def prompt(dialog, parent, cancellable, done):
        requests.append((parent, tmp_path / dialog.get_initial_name()))
        done(dialog, None)

    monkeypatch.setattr(Gtk.FileDialog, "save", prompt)
    monkeypatch.setattr(Gtk.FileDialog, "save_finish",
                        lambda *_: Gio.File.new_for_path(str(requests[-1][1])))
    for view, prefix in ((win.view, "pdeq-A-FL-"), (win.taste_view, "taste-Layer_1-")):
        menu = view.save_button
        svg, png = menu.get_popover().get_child()
        assert (svg.get_label(), png.get_label()) == ("Vector (SVG)", "Image (PNG)")
        for item, ext in ((svg, ".svg"), (png, ".png")):
            item.emit("clicked")
            parent, path = requests.pop()
            assert parent == win
            assert path.name.startswith(prefix) and path.suffix == ext
            if ext == ".svg":
                assert ET.parse(path).getroot().tag == "{http://www.w3.org/2000/svg}svg"
            else:
                assert path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
            assert menu.get_icon_name() == "object-select-symbolic"
    assert (win.view.get_bands(), win.taste_view.get_bands(), win._history.peek(False)) == before


def test_eq_save_respects_renames_and_leaves_unsupported_files_alone(win, tmp_path, monkeypatch):
    win.device_card.set_expanded(True)
    win.present()
    menu = win.view.save_button
    _until(menu.get_mapped)
    svg = menu.get_popover().get_child().get_first_child()
    path = None

    def finish(dialog, result):
        if path is None:
            raise GLib.Error.new_literal(Gtk.dialog_error_quark(), "Dismissed",
                                         Gtk.DialogError.DISMISSED)
        return Gio.File.new_for_path(str(path))

    monkeypatch.setattr(Gtk.FileDialog, "save", lambda dlg, parent, c, done: done(dlg, None))
    monkeypatch.setattr(Gtk.FileDialog, "save_finish", finish)
    svg.emit("clicked")
    assert win.get_visible_dialog() is None
    assert menu.get_icon_name() == "document-save-symbolic"
    path = tmp_path / "existing.csv"
    path.write_bytes(b"keep")
    svg.emit("clicked")
    assert path.read_bytes() == b"keep"
    alert = win.get_visible_dialog()
    assert alert.get_body() == "Choose a .svg or .png file name."
    assert menu.get_icon_name() == "document-save-symbolic"
    alert.force_close()
    path = tmp_path / "renamed.PNG"
    svg.emit("clicked")
    assert path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
