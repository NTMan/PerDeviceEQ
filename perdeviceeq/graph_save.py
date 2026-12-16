"""Format picker and file chooser shared by EQ and measurement plots."""
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk

from . import curve_export, graph_clipboard


def menu(choose, *, data=False):
    """Offer the format before asking for a name. Only Measure has CSV."""
    tip = "Save graph or data" if data else "Save this graph as SVG or PNG"
    save = Gtk.MenuButton(icon_name="document-save-symbolic", css_classes=["flat"],
                          tooltip_text=tip)
    pop = Gtk.Popover()
    formats = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    pop.set_child(formats)
    save.set_popover(pop)

    def clicked(item, ext):
        parent = item.get_root()
        item.get_ancestor(Gtk.Popover).popdown()
        choose(parent, ext)

    options = [("Vector (SVG)", "svg"), ("Image (PNG)", "png")]
    if data:
        options.append(("Data (CSV)", "csv"))
    for label, ext in options:
        item = Gtk.Button(label=label, css_classes=["flat"])
        item.connect("clicked", clicked, ext)
        formats.append(item)
    return save


def save(parent, plot, prefix, parts, ext, *, button=None):
    """Suggest the selected suffix and honour edits in the file chooser."""
    title = "Save graph or data" if hasattr(plot, "csv_bytes") else "Save graph"
    dlg = Gtk.FileDialog(title=title)
    dlg.set_initial_name(curve_export.export_name(prefix, parts, ext=ext))

    def error(exc):
        alert = Adw.AlertDialog(heading="Could not save the graph", body=str(exc))
        alert.add_response("close", "Close")
        alert.set_default_response("close")
        alert.present(parent)

    def done(dialog, res):
        try:
            gfile = dialog.save_finish(res)
        except GLib.Error as exc:
            if not exc.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED):
                error(exc)
            return
        if not gfile:
            return
        try:
            name = gfile.get_basename()
            content = curve_export.file_bytes(plot, name)
            gfile.replace_contents(content, None, False, Gio.FileCreateFlags.NONE, None)
        except Exception as exc:
            error(exc)
            return
        # Keep the exported name ready to paste into a document.
        parent.get_clipboard().set_content(
            Gdk.ContentProvider.new_for_value(GObject.Value(str, name)))
        if button is not None:
            graph_clipboard.flash(button, "document-save-symbolic")

    dlg.save(parent, None, done)
