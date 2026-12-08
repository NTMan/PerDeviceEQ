"""Header controls for the shared edit history."""
import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk  # noqa: E402


def add_history_buttons(header, prefix):
    pair = Gtk.Box(valign=Gtk.Align.CENTER, css_classes=["linked"])
    undo = Gtk.Button(icon_name="edit-undo-symbolic",
                      action_name=prefix + ".undo")
    redo = Gtk.Button(icon_name="edit-redo-symbolic",
                      action_name=prefix + ".redo")
    pair.append(undo)
    pair.append(redo)
    header.pack_start(pair)
    return undo, redo
