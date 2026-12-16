"""GTK clipboard and visual feedback for EQ and measurement plots."""
import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, GLib, GObject

from . import curve_export


def flash(button, icon):
    """Keep the check mark up for 1.5 s after the most recent action."""
    def restore():
        button._graph_timer = 0
        button.set_icon_name(icon)
        return GLib.SOURCE_REMOVE

    if getattr(button, "_graph_timer", 0):
        GLib.source_remove(button._graph_timer)
    button.set_icon_name("object-select-symbolic")
    button._graph_timer = GLib.timeout_add(1500, restore)


def copy(clipboard, plot, button):
    """Offer the same drawing to vector, raster and native GTK clients."""
    svg = GLib.Bytes.new(curve_export.svg_bytes(plot))
    png = GLib.Bytes.new(curve_export.png_bytes(plot))
    parts = [Gdk.ContentProvider.new_for_bytes("image/svg+xml", svg),
             Gdk.ContentProvider.new_for_bytes("image/png", png)]
    try:
        # Some GTK clients request a texture rather than image bytes.
        texture = GObject.Value(Gdk.Texture, Gdk.Texture.new_from_bytes(png))
        parts.append(Gdk.ContentProvider.new_for_value(texture))
    except GLib.Error:
        pass
    if clipboard.set_content(Gdk.ContentProvider.new_union(parts)) and button is not None:
        flash(button, "edit-copy-symbolic")
