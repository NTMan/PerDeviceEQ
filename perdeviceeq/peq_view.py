# -*- coding: utf-8 -*-
"""PeqView: the one parametric-EQ editor.

A response graph over a band table, rendered and driven identically
wherever an EQ is edited -- the device correction and the taste
layers must look and feel like the same instrument, because they
are. The view owns NO storage: every edit is reported through
``on_changed(bands, final)`` with the bands as plain dicts, and the
owner decides what persistence, undo and application mean (the
correction editor keeps an undo stack; a taste layer writes
through). Context curves -- a measurement behind a correction --
are injected via :meth:`set_curves`, never fetched.

Rendering and interaction are lifted verbatim from the main
window's editor: the same margins, palette, dB window around the
preamp, 11 px handle hit radius, create-on-empty-plot, the
frequency guard for bands below the plot, remove on right click.

A device channel's editor also shows the channel's balance, its own
flat gain, in a row above the column header: a number of the
channel, not a band -- no handle on the plot, no colour, type,
frequency or Q, nothing to switch off or delete. The curves count
it. Edits go to ``on_balance(db)``; an owner that does not pass it
(a taste layer has no channels) gets no such row.
"""
import contextlib
import math
import os

import gi
from . import focus
gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, GLib, GObject, Gtk

from . import curve_export
from . import curve_view as cv
from . import eq
from .eq import FMIN, FMAX

# A band's gain either way, as its field takes it. The plot's window
# stands this far either side of the level the bands act from, so the
# window's height is exactly a band's range (_band_ref, _y_window).
GAIN_MAX = 24.0
_TYPES = ["PK", "LSC", "HSC"]
# the four house lines, for the label that names one of them
_LINE_COL = {"measured": (0.85, 0.85, 0.90),
             "predicted": (0.45, 0.95, 0.55),
             "EQ": (0.30, 0.78, 1.0),
             "target": (0.95, 0.85, 0.40)}


def _log_freqs(n=240):
    a, b = math.log10(FMIN), math.log10(FMAX)
    return [10 ** (a + (b - a) * i / (n - 1)) for i in range(n)]


def _hsv(h, s, v):
    i = int(h * 6.0); f = h * 6.0 - i
    p, q, t = v * (1 - s), v * (1 - s * f), v * (1 - s * (1 - f))
    return [(v, t, p), (q, v, p), (p, v, t),
            (p, q, v), (t, p, v), (v, p, q)][i % 6]


def _band_color(f):
    """Rainbow by log frequency (blue=low .. red=high)."""
    lf = math.log10(min(FMAX, max(FMIN, f)))
    t = (lf - math.log10(FMIN)) / (math.log10(FMAX) - math.log10(FMIN))
    return _hsv((1.0 - t) * 0.66, 0.65, 1.0)


def _tame_scroll(widget, handler):
    ctrl = Gtk.EventControllerScroll.new(
        Gtk.EventControllerScrollFlags.VERTICAL)
    ctrl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
    ctrl.connect("scroll", handler)
    widget.add_controller(ctrl)


class PeqView(Gtk.Box):
    """Graph + band table; edits go to ``on_changed(bands, final)``.

    ``final`` is False during a live drag and True when the edit
    settles (drag end, a spin/dropdown/toggle change, add, remove);
    write-through owners can persist on every call and do the
    expensive follow-ups only on final ones.
    """

    def __init__(self, on_changed, preamp=0.0, compact=False,
                 on_import_file=None, export_prefix="pdeq",
                 on_balance=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL,
                         spacing=6)
        self._on_changed = on_changed
        self._on_balance = on_balance
        self._balance = 0.0
        self._balance_spin = None
        self._put_balance = None    # its value, set by the program
        self._top = 0               # grid rows above the column header
        self.export_prefix = export_prefix
        self.export_parts = ()      # set by the owner, who knows
        # an editor verb, not an "import": replaces THIS view's
        # bands from a parametric-EQ text file. Rendered only
        # where the owner wires it (the device channel card) --
        # a document-level import lives in the profile menu.
        self._on_import_file = on_import_file
        self._preamp = float(preamp)
        self._bands = []    # the rows' order: what the table shows
        self._given = []    # the same bands in the owner's order
        self._floor = []  # sealed stages: drawn, never listed
        self._zone = None  # trust edges: drawn always
        self._tgt = None   # lawful target: the gain law's silhouette
        self._pin = set()         # click-pinned curve names
        self._hover = None        # legend name under pointer
        self._cursor = None       # pointer for the crosshair
        self._legend_hits = []    # (x0,y0,x1,y1,name)
        self._curves = None         # (freqs, measured, spread, band)
        self._headroom = None       # bands the rig stopped answering in
        self._loss = None           # dB of output missing, per grid point
        self._headroom_level = None
        self._traces = {}           # name -> [(x, y, value)] as drawn
        self._under = None          # the line under the pointer
        self._under_v = None
        self._plot = None
        self._drag_band = None
        self._grab = None           # the band and the scale at the press
        self._held = None           # the window around _band_ref, held
        self._sent = []             # the bands as last reported (_emit)
        self._settled = []          # ...as last reported settled, or loaded
        self._loading = False
        self._active = True

        self.graph = Gtk.DrawingArea()
        self.graph.update_property(
            [Gtk.AccessibleProperty.LABEL],
            ["EQ curve: band responses and their sum"])
        self.graph.set_content_height(150 if compact else 220)
        self.graph.set_hexpand(True)
        self.graph.set_draw_func(self._draw)
        drag = Gtk.GestureDrag()
        drag.connect("drag-begin", self._on_drag_begin)
        drag.connect("drag-update", self._on_drag_update)
        drag.connect("drag-end", self._on_drag_end)
        self.graph.add_controller(drag)
        mo = Gtk.EventControllerMotion()
        mo.connect("motion", self._on_motion)
        mo.connect("leave", self._on_hover_leave)
        self.graph.add_controller(mo)
        rclick = Gtk.GestureClick()
        rclick.set_button(3)
        rclick.connect("pressed", self._on_right_click)
        self.graph.add_controller(rclick)
        self.append(self._with_tools(self.graph))

        # the architect's spec verbatim: the Measure window's
        # EQ-range handles repeated under the PEQ graph -- two
        # draggable edges on the graph's own log axis, shown
        # only while speaker protection is engaged
        self.protect_strip = Gtk.DrawingArea()
        self.protect_strip.set_content_height(26)
        self.protect_strip.set_hexpand(True)
        self.protect_strip.set_visible(False)
        self.protect_strip.update_property(
            [Gtk.AccessibleProperty.LABEL],
            ["Speaker protection range"])
        self.protect_strip.set_draw_func(self._draw_protect)
        pdrag = Gtk.GestureDrag()
        pdrag.connect("drag-begin", self._protect_drag_begin)
        pdrag.connect("drag-update", self._protect_drag_update)
        pdrag.connect("drag-end", self._protect_drag_end)
        self.protect_strip.add_controller(pdrag)
        self.append(self.protect_strip)

        # WHAT TO DO ABOUT IT, in one line under the strip. The strip
        # and the curve say WHERE a rig runs out and HOW MUCH; a
        # listener still has to decide what to do, and the two things
        # worth knowing -- how far past this is, and the floor that
        # would stop asking for it -- both come straight out of the
        # map. It stays hidden while there is nothing to say.
        self.advice = Gtk.Label(xalign=0.0)
        self.advice.add_css_class("dim-label")
        self.advice.add_css_class("caption")
        self.advice.set_wrap(True)
        self.advice.set_visible(False)
        self.append(self.advice)

        self._protect = None
        self._protect_cb = None
        self._protect_drag = None

        self.grid = focus.OrderedGrid(column_spacing=4,
                                      row_spacing=4)
        self._focus_stops = []
        self._head_stops = []     # the frame's stops above the rows
        self._row_bands = []      # the band each row shows, as built
        self._acts = None         # the actions under the rows
        for side in ("top", "bottom", "start", "end"):
            getattr(self.grid, "set_margin_" + side)(3)
        self.append(self.grid)
        self._rebuild_table()

    # ---- public API --------------------------------------------------
    def set_bands(self, band_dicts):
        """Replace the whole band list (dicts; the view keeps Band
        objects internally so a drag can mutate freq/gain).

        A load is the one moment the table may reorder itself:
        the solver hands its bands over in placement order and
        nobody is looking at a row yet. The ROWS reorder; the
        owner's order is kept beside them and is what get_bands()
        hands back. The order is presentation, and handing the
        sorted list back made the first edit -- an empty one too,
        a click on a handle -- rewrite the profile's order: its
        history took a reading order for content, and an undo to
        a fitted body no longer matched the hash the fit stamped.
        """
        self._given = [eq.Band.from_dict(b) for b in (band_dicts or [])]
        self._bands = sorted(self._given, key=lambda b: b.freq)
        self._sent = self._settled = self.get_bands()
        self._drag_band = None
        self._held = None
        self._rebuild_table()
        self.graph.queue_draw()

    def get_bands(self):
        """The bands as dicts, in the order the owner gave them; a new
        band comes last. The rows' order is the table's own."""
        return [b.to_dict() for b in self._given]

    def set_balance(self, db):
        """The channel's balance, dB, as the owner holds it."""
        self._balance = float(db or 0.0)
        if self._balance_spin is not None:
            held, self._loading = self._loading, True
            try:
                self._put_balance(self._balance)
            finally:
                self._loading = held
        self.graph.queue_draw()

    def _sync_strip(self):
        """The strip stands for either organ. The warning band
        is not the floor's servant: a hand deciding whether to
        engage the floor at all wants to see what it would be
        engaging against, so the band shows with the floor off
        and with the floor never set."""
        self.protect_strip.set_visible(
            self._protect is not None or self._headroom is not None)
        self.protect_strip.queue_draw()

    def set_protection(self, lo, visible, on_change=None):
        """Feed the protection strip: lo is the floor's
        frequency, the ONE handle -- the ceiling came down and
        the zone lost its ticks here (a fit organ has no
        business marking a manual one). on_change(lo, final)
        fires on every move of a drag and once with final=True
        at its end."""
        self._protect = lo if visible else None
        self._protect_cb = on_change
        self._sync_strip()
        self.protect_strip.queue_draw()

    def _strip_geo(self):
        pl = self._plot
        w = self.protect_strip.get_width()
        if pl and pl[2] > 0:
            return pl[0], pl[2]
        return 10.0, max(1.0, w - 20.0)

    def _px_of(self, f, ml, pw_):
        t = ((math.log10(max(FMIN, min(FMAX, f)))
              - math.log10(FMIN))
             / (math.log10(FMAX) - math.log10(FMIN)))
        return ml + t * pw_

    def _pf_of(self, x, ml, pw_):
        t = min(1.0, max(0.0, (x - ml) / pw_))
        return 10 ** (math.log10(FMIN)
                      + t * (math.log10(FMAX) - math.log10(FMIN)))


    # WHERE THE RIG STOPS ANSWERING, drawn in the top half of the
    # strip the floor handle already lives on. His arrangement: the
    # handle divides the track, the upper part belongs to the device
    # and the lower will belong to the material once there is
    # something live to show.
    #
    # CUBES, NOT A WASH. The map is a handful of measured levels and
    # nothing is known between them; a smooth fill would be inventing
    # the gaps. Each cube is a third of an octave -- the width the
    # reading is taken over, and a constant width on a log axis, so
    # they come out as actual squares without any arithmetic.
    #
    # The shade is HOW SHORT the band came, from nothing at zero to
    # full at the whole step: neither end is chosen, since we picked
    # the step and the rig either delivered it or did not.
    _CUBE_PX = 10
    _CUBE_GAP = 1

    def set_advice(self, text=None):
        """One line of what to do, or nothing."""
        self.advice.set_text(text or "")
        self.advice.set_visible(bool(text))

    def set_loss(self, loss=None):
        """Output the rig is not giving at the current level, per grid
        point, in dB. None or NaN where nothing is missing or nothing
        was measured."""
        self._loss = list(loss) if loss else None
        self.graph.queue_draw()

    def set_headroom(self, cubes=None, level=None):
        """Bands where the rig stopped answering, as
        (f_lo, f_hi, deficit_db, step_db, level) tuples."""
        self._headroom = list(cubes) if cubes else None
        self._headroom_level = level
        self._sync_strip()

    def _draw_headroom(self, cr, ml, pw_):
        if not self._headroom:
            return
        for lo, hi, deficit, step, _lvl in self._headroom:
            x0 = self._px_of(lo, ml, pw_)
            x1 = self._px_of(hi, ml, pw_)
            if x1 - x0 < 2.0:
                x1 = x0 + 2.0
            t = 0.0 if not step else max(0.0, min(1.0, deficit / step))
            cr.set_source_rgba(0.85, 0.45, 0.1, 0.15 + 0.55 * t)
            cr.rectangle(x0, 0, max(1.0, x1 - x0 - self._CUBE_GAP),
                         self._CUBE_PX)
            cr.fill()

    def _draw_protect(self, _a, cr, w, h, *_):
        ml, pw_ = self._strip_geo()
        self._draw_headroom(cr, ml, pw_)
        if not self._protect:
            return
        lo = self._protect
        xr = ml + pw_
        mid = h / 2.0
        cr.set_line_width(1.0)
        cr.set_source_rgba(0.5, 0.5, 0.5, 0.5)
        cr.move_to(ml, mid)
        cr.line_to(xr, mid)
        cr.stroke()
        xlo = self._px_of(lo, ml, pw_)
        cr.set_source_rgba(0.5, 0.5, 0.5, 0.18)
        cr.rectangle(ml, 2, max(0.0, xlo - ml), h - 4)
        cr.fill()
        cr.set_source_rgba(0.21, 0.52, 0.89, 0.95)
        cr.set_line_width(3.0)
        cr.move_to(xlo, 2)
        cr.line_to(xlo, h - 2)
        cr.stroke()
        # the number rides the handle: the strip caption could not
        # hold it (it was the tail that got cut off), and a floor
        # is set by watching where you are as you drag
        cr.select_font_face("Sans", 0, 0)
        cr.set_font_size(9)
        lab = cv.fmt_hz(lo) + " Hz"
        ext = cr.text_extents(lab)
        tx = xlo + 5
        if tx + ext.width > xr:
            tx = xlo - 5 - ext.width
        cr.move_to(max(ml, tx), 11)
        cr.show_text(lab)

    def _protect_drag_begin(self, _g, sx, _sy):
        self._protect_drag = bool(self._protect)

    def _protect_drag_update(self, g, ox, _oy):
        if not self._protect_drag or not self._protect:
            return
        ok, sx, _sy = g.get_start_point()
        if not ok:
            return
        ml, pw_ = self._strip_geo()
        f = self._pf_of(sx + ox, ml, pw_)
        lo = max(FMIN, min(f, FMAX / 1.2))
        self._protect = lo
        self.protect_strip.queue_draw()
        # EVERY MOTION IS DRAWN AND HANDED OVER. This used to hand
        # the handle over six or seven times a second, which is what a
        # hand feels as steps; then at most once per 30 ms, so the
        # curves moved every other frame and the last place the hand
        # stopped at could wait for the release. The window's work per
        # move is cheap, and what it writes the audio backend paces.
        if self._protect_cb:
            self._protect_cb(lo, False)

    def _protect_drag_end(self, *_a):
        if self._protect_drag and self._protect \
                and self._protect_cb:
            self._protect_cb(self._protect, True)
        self._protect_drag = None

    def set_zone(self, zone):
        """The measured trust zone's BOTH edges, drawn always:
        a light shade beyond them and a dashed line on each.
        The graph tells where the measurement's honesty ends
        even when the floor organ sleeps -- the architect asked
        why an 18.4 kHz border he computed was nowhere to be
        seen."""
        self._zone = zone
        self.graph.queue_draw()

    def set_target(self, tgt):
        """The curve the solver LAWFULLY aims at, aligned to
        set_curves' grid; None entries mark points outside the
        trust zone. Drawn as a dashed gold line at predicted's
        own level -- the metric is level-free (the constant
        rides in the preamp), so the target's SHAPE is the law
        and its height follows the prediction it judges."""
        self._tgt = tgt
        self.graph.queue_draw()

    def _names(self):
        """The lines this picture WILL contain, decided before the
        brush touches it.

        Reading it back from what had been drawn made the answer one
        frame old, and one frame is forever when the frame that
        changed the picture is the last one: switching the eye off
        left EQ dimmed by a line that was already gone, until the
        pointer came back to the canvas and asked for another frame.
        The target's threshold lives here and the drawing asks THIS
        method, so the two can never drift apart."""
        names = {"EQ"}
        if self._curves is None:
            return names
        fo = self._curves[0]
        names |= {"measured", "predicted"}
        tgt = self._tgt
        if tgt is not None and len(tgt) == len(fo):
            if sum(1 for t in tgt if t is not None) > 8:
                names.add("target")
        return names

    def draw(self, area, cr, w, h, *_a):
        """The same brush the widget uses, for an exporter."""
        self._draw(area, cr, w, h)

    @contextlib.contextmanager
    def quiet(self):
        """Everything a render at another size would disturb: the
        pointer, the highlight it implies, the plot rectangle and
        the traces read back for hit-testing. Without this an
        export left the widget hit-testing against a 1200x675
        canvas it does not have."""
        keep = (self._cursor, self._under, self._under_v,
                self._hover, self._plot, self._traces,
                self._legend_hits)
        self._cursor = None
        self._under = None
        self._under_v = None
        self._hover = None
        try:
            yield
        finally:
            (self._cursor, self._under, self._under_v,
             self._hover, self._plot, self._traces,
             self._legend_hits) = keep

    def _with_tools(self, area):
        """Copy and save, in the corner, revealed by the pointer --
        the same two hands the measure window's canvases wear. No
        gesture is spent: a press on this graph builds a band."""
        ov = Gtk.Overlay()
        ov.set_child(area)
        bar = Gtk.Box(spacing=6)
        bar.set_halign(Gtk.Align.END)
        bar.set_valign(Gtk.Align.START)
        bar.set_margin_top(6)
        bar.set_margin_end(6)
        bar.set_visible(False)
        copy = Gtk.Button.new_from_icon_name("edit-copy-symbolic")
        copy.set_tooltip_text("Copy this picture to the clipboard")
        copy.connect("clicked", self._on_copy)
        save = Gtk.Button.new_from_icon_name(
            "document-save-symbolic")
        save.set_tooltip_text("Save this picture as a file")
        save.connect("clicked", self._on_save)
        for btn in (copy, save):
            btn.add_css_class("osd")
            btn.add_css_class("circular")
            btn.set_can_focus(False)
            bar.append(btn)
        ov.add_overlay(bar)
        mo = Gtk.EventControllerMotion()
        mo.connect("enter", lambda *_a: bar.set_visible(True))
        mo.connect("leave", lambda *_a: bar.set_visible(False))
        ov.add_controller(mo)
        return ov

    def _settle(self, btn, icon):
        btn.set_icon_name(icon)
        return False

    def _on_copy(self, btn):
        try:
            svg = curve_export.svg_bytes(self)
            png = curve_export.png_bytes(self)
        except Exception:
            return
        parts = [Gdk.ContentProvider.new_for_bytes(
                     "image/svg+xml", GLib.Bytes.new(svg)),
                 Gdk.ContentProvider.new_for_bytes(
                     "image/png", GLib.Bytes.new(png))]
        try:
            val = GObject.Value(
                Gdk.Texture,
                Gdk.Texture.new_from_bytes(GLib.Bytes.new(png)))
            parts.append(Gdk.ContentProvider.new_for_value(val))
        except Exception:
            pass
        self.get_clipboard().set_content(
            Gdk.ContentProvider.new_union(parts))
        btn.set_icon_name("object-select-symbolic")
        GLib.timeout_add(1500, self._settle, btn,
                         "edit-copy-symbolic")

    def _on_save(self, btn):
        dlg = Gtk.FileDialog()
        dlg.set_title("Save this picture")
        dlg.set_initial_name(curve_export.export_name(
            self.export_prefix, self.export_parts))

        def done(dialog, res):
            try:
                gfile = dialog.save_finish(res)
                path = gfile.get_path() if gfile else None
                if not path:
                    return
                data = (curve_export.png_bytes(self)
                        if path.lower().endswith(".png")
                        else curve_export.svg_bytes(self))
                with open(path, "wb") as fh:
                    fh.write(data)
            except Exception:
                return
            try:
                self.get_clipboard().set_content(
                    Gdk.ContentProvider.new_for_value(
                        GObject.Value(str,
                                      os.path.basename(path))))
            except Exception:
                pass
            btn.set_icon_name("object-select-symbolic")
            GLib.timeout_add(1500, self._settle, btn,
                             "document-save-symbolic")

        dlg.save(self.get_root(), None, done)

    def _lit(self):
        """The pinned names THIS PICTURE ACTUALLY CONTAINS.

        The pointer used to be folded in here, which made hover
        invisible whenever everything was pinned -- the state that
        already looks like nothing pinned. It has its own level in
        _dress now.

        And the set is intersected with the lines this picture
        contains, because otherwise the eye button built a dead
        end: pin any name but EQ while the legend is there, switch
        the legend off, and EQ stood dimmed by an absent line with
        no hand left to lift it. 0046 said a hidden legend has no
        hands; a pin is a hand too. The pins stay in memory and
        return with the eye."""
        return set(self._pin) & self._names()

    def _dress(self, name, r, g, b, a, w):
        """Highlight dressing: lit curves brighten and thicken,
        the rest step back to a readable shadow (0.35x, not
        darkness -- divergence is a comparison and the
        neighbours must stay legible). Nothing lit = the house
        dress unchanged."""
        if name in (self._hover, self._under):
            return r, g, b, min(1.0, a + 0.25), w + 1.6
        lit = self._lit()
        if lit:
            if name in lit:
                a, w = min(1.0, a + 0.25), w + 0.8
            else:
                a, w = a * 0.35, max(0.8, w - 0.4)
        return r, g, b, a, w

    def _legend_at(self, x, y):
        if self._curves is None:
            return None           # a hidden legend has no hands
        for x0, y0, x1, y1, lab in self._legend_hits:
            if x0 <= x <= x1 and y0 <= y <= y1:
                return lab
        return None

    def _on_motion(self, _c, x, y):
        """REW-style: hovering a legend name lights its curve,
        leaving releases it; the pointer cursor over the legend
        says the names are live. A click pins the highlight --
        either road leads to the same light. The repaint goes
        to the CANVAS: a GTK4 DrawingArea re-renders only when
        queued itself, and the field photo proved it -- the
        cursor flipped while the curves stood frozen."""
        hit = self._legend_at(x, y)
        moved = self._cursor != (x, y)
        self._cursor = (x, y)
        if hit != self._hover:
            self._hover = hit
            self.graph.set_cursor_from_name(
                "pointer" if hit else None)
            self.graph.queue_draw()
        elif moved:
            self.graph.queue_draw()

    def _on_hover_leave(self, *_a):
        self._cursor = None
        if self._hover:
            self._hover = None
            self.graph.set_cursor_from_name(None)
        self.graph.queue_draw()

    def set_floor(self, band_dicts):
        """Sealed floor stages: the curve and the prediction
        wear them, the table never does -- their handle lives
        in the Measure window, and its name is trust."""
        self._floor = [eq.Band.from_dict(b)
                       for b in (band_dicts or [])]
        self.graph.queue_draw()

    def set_active(self, active):
        """Bypass dimming: an inactive EQ draws gray with a dashed
        zero line, exactly like the main editor always did."""
        self._active = bool(active)
        self.graph.queue_draw()

    def set_preamp(self, v):
        """The dB window and the handles follow the preamp (_band_ref):
        a handle and the EQ line keep their place on screen, and the
        numbers of the scale move."""
        self._preamp = float(v or 0.0)
        self.graph.queue_draw()

    def set_curves(self, freqs=None, measured=None, spread=None,
                   band=None):
        """Context behind the EQ: a measured curve (with an optional
        spread fan and certified band) plus the predicted result,
        which the view derives as measured + response. None clears."""
        if freqs is None or measured is None:
            self._curves = None
        else:
            meas = list(measured)
            spr = list(spread) if spread is not None else None
            fan = [m + (spr[i] if spr else 0.0)
                   for i, m in enumerate(meas)]
            dip = [m - (spr[i] if spr else 0.0)
                   for i, m in enumerate(meas)]
            # extremes cached HERE: _y_window runs per mapped point
            # during hit tests and must stay O(1); recomputing these
            # lists inside it made the draw quadratic
            self._curves = (list(freqs), meas, spr,
                            tuple(band) if band is not None else None,
                            min(dip), max(fan))
        self.graph.queue_draw()

    # ---- geometry -----------------------------------------------------
    def _band_ref(self):
        """The level a band's gain counts from on the plot: the
        preamp and this channel's balance, as the EQ line is drawn.
        A handle stands at this plus its band's gain -- where the
        band acts on the scale -- as on the taste card, whose
        reference is 0. Drawn from 0 dB under a preamp of -12.5, a
        handle could not rise past +11.5 and could sink to -36.5,
        below what its field takes, and the dB under a fixed pixel
        moved whenever Auto moved the preamp."""
        return self._preamp + self._balance

    def _y_window(self):
        ref = self._band_ref()
        if self._held is not None:
            return ref + self._held[0], ref + self._held[1]
        lo, hi = -GAIN_MAX + ref, GAIN_MAX + ref
        c = self._curves
        if c is not None:
            lo = min(lo, c[4])
            hi = max(hi, c[5])
        return lo, hi

    def _x_of(self, f):
        ml, mt, pw_, ph = self._plot
        return ml + (math.log10(f) - math.log10(FMIN)) / \
            (math.log10(FMAX) - math.log10(FMIN)) * pw_

    def _y_of(self, db):
        ml, mt, pw_, ph = self._plot
        lo, hi = self._y_window()
        return mt + (hi - db) / (hi - lo) * ph

    def _f_of(self, x):
        ml, mt, pw_, ph = self._plot
        if pw_ <= 0:
            return None
        t = min(1.0, max(0.0, (x - ml) / pw_))
        return 10 ** (math.log10(FMIN)
                      + t * (math.log10(FMAX) - math.log10(FMIN)))

    def _db_of(self, y):
        ml, mt, pw_, ph = self._plot
        if ph <= 0:
            return None
        lo, hi = self._y_window()
        t = min(1.0, max(0.0, (y - mt) / ph))
        return hi - t * (hi - lo)

    def _line_at(self, x, y):
        """(name, dB) of the curve the pointer stands on. Reads the
        polylines recorded during the last draw, so what gets named
        is exactly what was painted; that makes it one frame old,
        which no pointer can notice because every motion queues its
        own redraw. Silent over a band handle: there the hand is
        aiming to grab, not to read."""
        if self._plot is None or self._hit_band(x, y) is not None:
            return None, None
        ml, mt, pw_, ph = self._plot
        if not (ml <= x <= ml + pw_ and mt <= y <= mt + ph):
            return None, None
        # a polyline from the last frame may name a line the eye
        # has just switched off; the roster decides who exists
        live = self._names()
        return cv.nearest_trace(
            {k: v for k, v in (self._traces or {}).items()
             if k in live}, x, y)

    def _hit_band(self, x, y, r=11):
        if not self._plot:
            return None
        best, bestd = None, r * r
        wlo, whi = self._y_window()
        ref = self._band_ref()
        for b in self._bands:
            bx = self._x_of(max(b.freq, FMIN))  # below the plot: its edge
            by = self._y_of(max(wlo, min(whi, ref + b.gain)))
            d = (bx - x) ** 2 + (by - y) ** 2
            if d <= bestd:
                best, bestd = b, d
        return best

    # ---- drawing ------------------------------------------------------
    def _draw(self, _area, cr, w, h, *_):
        ml, mr, mt, mb = 44, 10, 10, 22
        pw_, ph = max(1, w - ml - mr), max(1, h - mt - mb)
        self._plot = (ml, mt, pw_, ph)
        cr.set_source_rgb(0.12, 0.12, 0.14); cr.paint()
        cr.rectangle(ml, mt, pw_, ph)
        cr.set_source_rgb(0.08, 0.08, 0.10); cr.fill()
        wlo, whi = self._y_window()
        lg_lo = math.log10(FMIN)
        lg_span = math.log10(FMAX) - lg_lo

        def x_of(f):
            return ml + (math.log10(f) - lg_lo) / lg_span * pw_

        def y_of(db):
            return mt + (whi - db) / (whi - wlo) * ph

        cr.set_line_width(1.0)
        cr.select_font_face("Sans", 0, 0); cr.set_font_size(9)
        for f in (20, 50, 100, 200, 500, 1000, 2000, 5000, 10000,
                  20000):
            x = x_of(f)
            cr.set_source_rgba(1, 1, 1, 0.10)
            cr.move_to(x, mt); cr.line_to(x, mt + ph); cr.stroke()
            cr.set_source_rgba(1, 1, 1, 0.45)
            lab = ("%dk" % (f // 1000)) if f >= 1000 else str(f)
            cr.move_to(x - 8, mt + ph + 14); cr.show_text(lab)
        for db in range(int(math.ceil(wlo / 6.0)) * 6,
                        int(math.floor(whi)) + 1, 6):
            y = y_of(db)
            cr.set_source_rgba(1, 1, 1, 0.16 if db == 0 else 0.08)
            cr.move_to(ml, y); cr.line_to(ml + pw_, y); cr.stroke()
            cr.set_source_rgba(1, 1, 1, 0.45)
            cr.move_to(4, y + 3); cr.show_text("%+d" % db)

        if self._zone is not None:
            zlo, zhi = self._zone
            for f0, left in ((zlo, True), (zhi, False)):
                if not (FMIN < f0 < FMAX):
                    continue
                x = x_of(f0)
                cr.set_source_rgba(0.5, 0.5, 0.5, 0.10)
                if left:
                    cr.rectangle(ml, mt, max(0.0, x - ml), ph)
                else:
                    cr.rectangle(x, mt, max(0.0, ml + pw_ - x),
                                 ph)
                cr.fill()
                cr.set_source_rgba(0.5, 0.5, 0.5, 0.55)
                cr.set_dash([3, 3], 0)
                cr.move_to(x, mt)
                cr.line_to(x, mt + ph)
                cr.stroke()
                cr.set_dash([], 0)

        if self._curves is None:
            # the eye is off: no curves, no legend -- and no
            # GHOST legend either. The hit rectangles used to
            # outlive the drawing, leaving an invisible hover
            # strip that kept toggling curve highlights on a
            # plot that showed none of them.
            self._legend_hits = []
            self._hover = None
        traces = {}
        if self._cursor is not None:
            self._under, self._under_v = self._line_at(*self._cursor)
        else:
            self._under, self._under_v = None, None
        if self._curves is not None:
            fo, meas, spread, band = self._curves[:4]
            cr.save()
            cr.rectangle(ml, mt, pw_, ph)
            cr.clip()
            if spread is not None:
                lit = self._lit()
                sa = (0.14 if not lit or "measured" in lit
                      or self._hover == "measured" else 0.05)
                cr.set_source_rgba(0.55, 0.65, 0.85, sa)
                for i, f in enumerate(fo):
                    x = x_of(f)
                    y = y_of(meas[i] + spread[i])
                    cr.move_to(x, y) if i == 0 else cr.line_to(x, y)
                for i in range(len(fo) - 1, -1, -1):
                    cr.line_to(x_of(fo[i]),
                               y_of(meas[i] - spread[i]))
                cr.close_path()
                cr.fill()
            mr, mg, mb, ma, mw = self._dress(
                "measured", 0.85, 0.85, 0.90, 0.55, 1.2)
            cr.set_source_rgba(mr, mg, mb, ma)
            cr.set_line_width(mw)
            tr_m = []
            for i, f in enumerate(fo):
                x, y = x_of(f), y_of(meas[i])
                tr_m.append((x, y, meas[i]))
                cr.move_to(x, y) if i == 0 else cr.line_to(x, y)
            cr.stroke()
            traces["measured"] = tr_m
            resp = eq.response_db(self._preamp + self._balance,
                                  self._bands + self._floor, fo)
            tgt = self._tgt
            if "target" in self._names():
                sel = [i for i, t in enumerate(tgt)
                       if t is not None]
                shift = (sum(meas[i] + resp[i] for i in sel)
                         - sum(tgt[i] for i in sel)) / len(sel)
                tr, tg, tb, ta, tw = self._dress(
                    "target", 0.95, 0.85, 0.40, 0.55, 1.0)
                cr.set_source_rgba(tr, tg, tb, ta)
                cr.set_line_width(tw)
                cr.set_dash([5, 3], 0)
                first = True
                tr_t = []
                for i in sel:
                    x = x_of(fo[i])
                    y = y_of(tgt[i] + shift)
                    tr_t.append((x, y, tgt[i] + shift))
                    cr.move_to(x, y) if first \
                        else cr.line_to(x, y)
                    first = False
                cr.stroke()
                cr.set_dash([], 0)
                traces["target"] = tr_t
            # WHERE THE PREDICTION STOPS BEING ONE. `predicted` is the
            # solver's promise: measured plus the filters, on the
            # assumption that a rig answers whatever it is given. At
            # some level it does not, and then the promise is simply
            # wrong -- his JBL gives 3.9 dB less at 20 Hz once the
            # knob passes about 80%, and his iLoud loses the whole
            # 60-90 Hz region past 48%.
            #
            # So the curve carries the loss where there is one, and
            # says so by turning red THERE and nowhere else: the eye
            # gets the place and the size in one line, and the rest of
            # the curve keeps its promise and its colour. A shortfall
            # counts only where it clears the spread between sweeps in
            # that band -- measured, not chosen: two tenths of a
            # decibel in the midrange, near a whole one at 20 Hz over
            # Bluetooth.
            pr, pg, pb, pa, pw2 = self._dress(
                "predicted", 0.45, 0.95, 0.55, 0.90, 1.5)
            loss = self._loss or []
            tr_p = []
            pts = []
            for i, f in enumerate(fo):
                d = loss[i] if i < len(loss) else None
                lost = d if d is not None and math.isfinite(d) else 0.0
                v = meas[i] + resp[i] - lost
                x, y = x_of(f), y_of(v)
                tr_p.append((x, y, v))
                pts.append((x, y, lost > 0.0))
            cr.set_line_width(pw2)
            run = []
            for x, y, red in pts + [(None, None, None)]:
                if run and (red is not run[0][2] or x is None):
                    if run[0][2]:
                        cr.set_source_rgba(0.90, 0.30, 0.25, 0.95)
                    else:
                        cr.set_source_rgba(pr, pg, pb, pa)
                    cr.move_to(run[0][0], run[0][1])
                    for xx, yy, _ in run[1:]:
                        cr.line_to(xx, yy)
                    if x is not None:
                        cr.line_to(x, y)
                    cr.stroke()
                    run = []
                if x is not None:
                    run.append((x, y, red))
            traces["predicted"] = tr_p
            cr.set_source_rgba(0, 0, 0, 0.30)
            if band is not None:
                blo, bhi = max(band[0], FMIN), min(band[1], FMAX)
                if blo > FMIN:
                    cr.rectangle(ml, mt, x_of(blo) - ml, ph)
                    cr.fill()
                if bhi < FMAX:
                    cr.rectangle(x_of(bhi), mt,
                                 ml + pw_ - x_of(bhi), ph)
                    cr.fill()
            else:                    # nothing certified: dim it all
                cr.rectangle(ml, mt, pw_, ph)
                cr.fill()
            cr.select_font_face("Sans", 0, 0)
            cr.set_font_size(9)
            lx, ly = ml + 10, mt + 14
            # THE NAME CHANGES WITH THE CLAIM. While the rig answers
            # what it is given, the green line is a prediction and
            # says so. Once part of it is measured loss rather than
            # arithmetic, it is no longer a forecast of anything --
            # it is what comes out -- and calling it "predicted" then
            # would be the one lie this whole day was spent removing.
            lossy = any(d is not None and math.isfinite(d) and d > 0.0
                        for d in (self._loss or []))
            labels = [
                ("measured", "measured", (0.85, 0.85, 0.90, 0.9)),
                ("predicted", "what you hear" if lossy else "predicted",
                 (0.90, 0.30, 0.25, 0.95) if lossy
                 else (0.45, 0.95, 0.55, 0.9)),
                ("EQ", "EQ", (0.30, 0.78, 1.0, 0.9))]
            if self._tgt is not None:
                labels.append(("target", "target",
                               (0.95, 0.85, 0.40, 0.9)))
            self._legend_hits = []
            lit = self._lit()
            for key, lab, rgba in labels:
                r0, g0, b0, a0 = rgba
                if lit and key not in lit and key != self._hover:
                    a0 *= 0.35
                cr.set_source_rgba(r0, g0, b0, a0)
                cr.set_line_width(2.0)
                cr.move_to(lx, ly - 3)
                cr.line_to(lx + 14, ly - 3)
                cr.stroke()
                # a pinned name wears a dot: brightness alone
                # cannot tell "nothing pinned" from "all pinned"
                shown = "\u2022 " + lab if key in lit else lab
                cr.move_to(lx + 18, ly)
                cr.show_text(shown)
                tw2 = cr.text_extents(shown).width
                self._legend_hits.append(
                    (lx - 4, ly - 14, lx + 18 + tw2 + 4,
                     ly + 8, key))
                lx += 18 + tw2 + 14
            cr.restore()

        cv.draw_crosshair(
            cr, (ml, mt, pw_, ph), self._cursor,
            self._f_of, self._db_of,
            rgba=(1.0, 1.0, 1.0, 0.35),
            text_rgba=(1.0, 1.0, 1.0, 0.85),
            bg_rgba=(0.08, 0.08, 0.10, 0.90))
        freqs = _log_freqs(int(max(60, pw_)))
        curve = eq.response_db(self._preamp + self._balance,
                                self._bands + self._floor, freqs)
        if self._active:
            er, eg, eb, ea, ew = self._dress(
                "EQ", 0.30, 0.78, 1.0, 1.0, 2.0)
        else:
            er, eg, eb, ea, ew = self._dress(
                "EQ", 0.6, 0.6, 0.6, 0.7, 2.0)
        cr.set_source_rgba(er, eg, eb, ea)
        cr.set_line_width(ew)
        tr_e = []
        for i, f in enumerate(freqs):
            db = max(wlo, min(whi, curve[i]))
            px, py = x_of(f), y_of(db)
            tr_e.append((px, py, db))
            cr.move_to(px, py) if i == 0 else cr.line_to(px, py)
        cr.stroke()
        traces["EQ"] = tr_e
        self._traces = traces
        if self._under is not None:
            r0, g0, b0 = _LINE_COL.get(self._under, (1.0, 1.0, 1.0))
            cv.name_the_line(cr, (ml, mt, pw_, ph), self._cursor,
                             self._under, self._under_v,
                             (r0, g0, b0, 1.0),
                             bg_rgba=(0.08, 0.08, 0.10, 0.90))
        if not self._active:
            cr.set_source_rgba(0.30, 0.78, 1.0, 0.5)
            cr.set_line_width(1.5); cr.set_dash([4, 4], 0)
            cr.move_to(ml, y_of(0))
            cr.line_to(ml + pw_, y_of(0)); cr.stroke()
            cr.set_dash([], 0)

        ref = self._band_ref()
        for b in self._bands:
            bx = x_of(max(b.freq, FMIN))
            by = y_of(max(wlo, min(whi, ref + b.gain)))
            r, g, bl = _band_color(b.freq)
            cr.arc(bx, by, 5.5, 0, 2 * math.pi)
            if b.enabled:
                cr.set_source_rgb(r, g, bl); cr.fill_preserve()
                cr.set_source_rgba(0, 0, 0, 0.55)
                cr.set_line_width(1.0); cr.stroke()
            else:
                cr.set_source_rgba(r, g, bl, 0.7)
                cr.set_line_width(1.5); cr.stroke()

    # ---- graph interaction ---------------------------------------------
    def _on_drag_begin(self, gesture, sx, sy):
        self._drag_band = None
        self._held = None
        add = bool(gesture.get_current_event_state()
                   & Gdk.ModifierType.CONTROL_MASK)
        lab = self._legend_at(sx, sy)
        if lab is None and add:
            # Ctrl is the selection modifier and never a sculptor:
            # under it this graph pins the line it is standing on,
            # exactly as a take canvas does, and no band is born.
            # That leaves ONE deliberate difference between the two
            # pictures -- a bare click here builds a biquad.
            name, _v = self._line_at(sx, sy)
            if name is not None:
                self._pin.symmetric_difference_update({name})
                self.graph.queue_draw()
            return
        if lab is not None:
            # a click on the legend pins the highlight -- and
            # never gives birth to a band under the names. Plain
            # click replaces the set, Ctrl adds or removes, and a
            # plain click on the only pinned name lets it go: the
            # measure window's canvases speak the same grammar
            if add:
                self._pin.symmetric_difference_update({lab})
            elif self._pin == {lab}:
                self._pin = set()
            else:
                self._pin = {lab}
            self.graph.queue_draw()
            return
        if not self._plot:
            return
        b = self._hit_band(sx, sy)
        created = False
        if b is None:                 # empty spot -> a band is born
            f = self._f_of(sx); db = self._db_of(sy)
            if f is None or db is None:
                return
            b = eq.Band("PK", f, self._gain_at(db), 1.0, True)
            self._bands.append(b)
            self._given.append(b)
            created = True
        self._drag_band = b
        # The grab: the band as it stood and the plot's scale at the
        # press. A drag moves the band by the pointer's offset from the
        # press, in those units, instead of putting it under the
        # pointer: a press lands anywhere on the 11 px handle, and the
        # first motion jumped the band there -- a half-pixel tremor of
        # a click took one from 63.00 Hz -0.94 dB to 65.83 Hz -0.47 dB,
        # and a straight vertical drag retuned the band. An offset of
        # zero leaves the band exactly as it was.
        ml, mt, pw_, ph = self._plot
        lo, hi = self._y_window()
        self._grab = (b.freq, b.gain,
                      (math.log10(FMAX) - math.log10(FMIN)) / pw_
                      if pw_ > 0 else 0.0,
                      (hi - lo) / ph if ph > 0 else 0.0)
        # ...and the window holds that span around the band reference
        # until the release. It follows the preamp, but a measured
        # line stays where it was measured, and the window widened to
        # keep it in sight: once Auto had taken the preamp far enough,
        # the dB per pixel changed under the hand, and the handle fell
        # behind it -- 40 px behind after 80 px of a hand going up.
        # The release lets the window fit the lines again.
        ref = self._band_ref()
        self._held = (lo - ref, hi - ref)
        if created:
            self._rebuild_table()
            # the start of a drag, reported live as its moves are: the
            # release settles it, and the owner takes one undo step for
            # the band and the drag
            self._emit(False)
        self.graph.queue_draw()

    def _on_drag_update(self, gesture, ox, oy):
        if self._drag_band is None:
            return
        b = self._drag_band
        f0, g0, dec_px, db_px = self._grab
        if f0 >= FMIN:
            # a band below the plot (the frequency field goes down to
            # 10 Hz) keeps its frequency under drag -- the plot cannot
            # express it and a vertical gain drag must not retune it
            # to 20 Hz
            b.freq = min(max(FMAX, f0),
                         max(FMIN, f0 * 10 ** (ox * dec_px)))
        # within the band's range; a band already past it, from an
        # older profile or an import, stays where it was at an offset
        # of zero and is not dragged further out
        b.gain = min(max(GAIN_MAX, g0),
                     max(min(-GAIN_MAX, g0), g0 - oy * db_px))
        self.graph.queue_draw()
        self._emit(False)             # live; no table rebuild

    def _gain_at(self, db):
        """A band's gain for a level on the scale, where a band is
        born: counted from the band reference, kept within the band's
        range -- the window can be wider than it when context curves
        reach past."""
        return max(-GAIN_MAX, min(GAIN_MAX, db - self._band_ref()))

    def _on_drag_end(self, gesture, ox, oy):
        """The release settles the drag (_emit); the fields, which a
        drag leaves alone, catch up only when something was reported:
        a click that moved nothing reports nothing and rebuilds
        nothing."""
        if self._drag_band is None:
            return
        self._drag_band = None
        self._grab = None
        self._held = None
        if self._emit(True):
            self._rebuild_table()
        self.graph.queue_draw()

    def _on_right_click(self, gesture, n, x, y):
        b = self._hit_band(x, y)
        if b is not None and b in self._bands:
            self._bands.remove(b)
            self._given.remove(b)
            self._rebuild_table()
            self.graph.queue_draw()   # the handle must die with it
            self._emit(True)

    # ---- the band table -------------------------------------------------
    def _rebuild_table(self):
        # THE FRAME STAYS, THE ROWS ARE REBUILT. A sort, an add, a
        # delete, a load each rebuilt the whole grid, so the widget
        # under the hand died with the rest: GTK then sent the focus
        # forward from nothing, some 300 ms later, to the walk's first
        # stop -- the Balance since it came, the first row's type
        # before -- and the pointer resting on the sort no longer
        # hovered what it rested on. The Balance, the header and the
        # actions are built once (_build_frame); a rebuild replaces the
        # band rows and moves the actions under the last of them, and
        # a hand in a row gets its field back (_refocus).
        if self._acts is None:
            self._build_frame()
        held = self._held_row()
        rows = range(self._top + 1, self._top + 1 + len(self._row_bands))
        child = self.grid.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            if self.grid.query_child(child)[1] in rows:
                self.grid.remove(child)
            child = nxt
        # the rows ARE the storage order, verbatim -- nothing
        # reshuffles under the hand that is editing it
        self._row_bands = list(self._bands)
        self.grid.get_layout_manager().get_layout_child(
            self._acts).set_row(self._top + len(self._row_bands) + 1)
        self._focus_stops = list(self._head_stops)
        for i, b in enumerate(self._row_bands):
            self._attach_band(i, b)
        # the walk's verdict: Tab reads a band row as written --
        # type, freq, gain, Q, on/off, delete -- the on/off is
        # second to last, not first, whatever geometry says
        self._focus_stops.append(self._acts)
        self.grid.set_focus_order(self._focus_stops)
        self._refocus(held)

    def _build_frame(self):
        """The Balance, the column header and the actions, once: they
        outlive every rebuild of the rows."""
        self._focus_stops = []
        # the channel's balance stands above the header, which is
        # what sets it off from the bands
        if self._on_balance is not None:
            self._attach_balance(0)
            self._top = 1
        heads = ("", "Type", "Freq (Hz)", "Gain (dB)", "Q",
                 "On", "", "")
        for c, t in enumerate(heads):
            lbl = Gtk.Label(label=t, xalign=0.0)
            lbl.add_css_class("dim-label")
            lbl.add_css_class("caption")
            if t.startswith("Freq"):
                self.grid.attach(self._freq_head(lbl), c, self._top, 1, 1)
            else:
                self.grid.attach(lbl, c, self._top, 1, 1)
        self._head_stops = list(self._focus_stops)

        def _action(icon, name, tip):
            # outside a header bar a button carries an icon or a
            # label, not both (GNOME HIG, Buttons): an icon, flat
            # like the delete buttons of the rows above. The name
            # stays in the tooltip, and for a screen reader, as the
            # floor button keeps its own
            b = Gtk.Button(icon_name=icon, tooltip_text=tip)
            b.add_css_class("flat")
            b.update_property([Gtk.AccessibleProperty.LABEL], [name])
            return b
        # 6 px above and below set the actions off from the rows,
        # which stand 4 px apart
        acts = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,
                       spacing=6, halign=Gtk.Align.START,
                       margin_top=6, margin_bottom=6)
        addb = _action("list-add-symbolic", "Add band", "Add band")
        addb.connect("clicked", self._on_add)
        acts.append(addb)
        if self._on_import_file is not None:
            repl = _action("document-open-symbolic",
                           "Replace bands from file\u2026",
                           "Replace this channel's bands from a "
                           "parametric-EQ text file (REW / AutoEq)")
            repl.connect("clicked",
                         lambda *_: self._on_import_file())
            acts.append(repl)
        # under the rows: every rebuild moves it to follow the last
        self.grid.attach(acts, 1, self._top + 1, 7, 1)
        self._acts = acts

    def _held_row(self):
        """Where in the band rows the focus is, as a key that outlives
        their rebuild: the band, its row, the column. None when the
        focus is elsewhere -- the frame keeps its own."""
        root = self.get_root()
        f = root.get_focus() if root is not None else None
        if f is None or not f.is_ancestor(self.grid):
            return None
        w = f
        while w.get_parent() is not self.grid:
            w = w.get_parent()
        col, row, _w, _h = self.grid.query_child(w)
        i = row - self._top - 1
        if not 0 <= i < len(self._row_bands):
            return None
        return self._row_bands[i], i, col

    def _refocus(self, held):
        """The focus back in the rows: the same field of the same band
        -- of the same row when the bands are new (a load, an undo), of
        the row that took its place when the band is gone, the last
        row when it was the last, Add band when no row is left."""
        if held is None:
            return
        band, i, col = held
        idx = next((n for n, x in enumerate(self._bands) if x is band),
                   None)
        if idx is None:
            idx = min(i, len(self._bands) - 1)
        w = (self.grid.get_child_at(col, self._top + 1 + idx)
             if idx >= 0 else self._acts.get_first_child())
        if w is not None:
            w.grab_focus()

    def _freq_head(self, lbl):
        """The Freq header: its word where the other headers keep
        theirs, flush with the fields' edge, and the sort at the
        column's right end. The word used to be the face of a flat
        button, which shows no outline until hovered, so the eye read
        the word -- set in by the button's padding (10 px on
        libadwaita 1.5 here, about 17 on his screen) -- and H11, which reads a
        control at its outline, saw a straight column. The sort
        stands in the Tab walk with the header row, before the bands."""
        lbl.set_hexpand(True)
        btn = Gtk.Button.new_from_icon_name("view-sort-ascending-symbolic")
        btn.add_css_class("flat")
        btn.set_tooltip_text("Sort the rows by frequency")
        btn.update_property([Gtk.AccessibleProperty.LABEL],
                            ["Sort by frequency"])
        btn.connect("clicked", self._on_sort_freq)
        self._focus_stops.append(btn)
        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        head.append(lbl)
        head.append(btn)
        return head

    def _on_sort_freq(self, *_a):
        """Order the rows by frequency, once, on request.

        No edit is emitted: the response does not depend on the
        order, and a load sorts anyway, so the click buys the
        reading order without forking a built-in profile or
        resetting the headroom session behind the user's back.
        The owner's order (get_bands) is not touched either.
        """
        if len(self._bands) < 2:
            return
        self._bands.sort(key=lambda b: b.freq)
        self._rebuild_table()

    def _attach_balance(self, row):
        """The Balance row: a label where a band shows its type and a
        gain field in the Gain column, stepping as a band's gain does,
        with two decimals -- the fit writes the balance to the
        hundredth -- and either sign, as the hand may move any number
        of the correction."""
        # where its column starts, as the headers sit over the fields
        # under them: flush with Type and the dropdowns' edge
        lbl = Gtk.Label(label="Balance", xalign=0.0)
        self.grid.attach(lbl, 1, row, 1, 1)
        sp = Gtk.SpinButton.new_with_range(-24.0, 24.0, 0.1)
        sp.set_digits(2)
        sp.set_hexpand(True)
        sp.set_width_chars(5)
        sp.set_max_width_chars(5)
        sp.set_tooltip_text("This channel's level against the "
                            "others, dB")
        sp.set_value(self._balance)
        self._put_balance = focus.connect_value(sp, self._on_balance_spin)
        _tame_scroll(sp, self._on_widget_scroll)
        self.grid.attach(sp, 3, row, 1, 1)
        self._focus_stops.append(sp)
        self._balance_spin = sp

    def _on_balance_spin(self, sp):
        if self._loading:
            return
        self._balance = round(sp.get_value(), 2)
        self.graph.queue_draw()
        self._on_balance(self._balance)

    def _attach_band(self, i, b):
        row = self._top + i + 1
        dot = Gtk.DrawingArea()
        dot.update_property(
            [Gtk.AccessibleProperty.LABEL],
            ["Band color"])
        dot.set_content_width(12)
        dot.set_content_height(12)
        dot.set_valign(Gtk.Align.CENTER)
        dot.set_draw_func(self._make_dot_draw(b))
        self.grid.attach(dot, 0, row, 1, 1)
        dd = Gtk.DropDown.new_from_strings(_TYPES)
        dd.set_selected(_TYPES.index(b.type)
                        if b.type in _TYPES else 0)
        dd.connect("notify::selected",
                   lambda d, *_a, b=b:
                   self._write(b, "type", _TYPES[d.get_selected()]))
        _tame_scroll(dd, self._on_widget_scroll)
        self.grid.attach(dd, 1, row, 1, 1)
        self._focus_stops.append(dd)
        col = 2
        for key, lo, hi, step, dig, tip in (
                ("freq", 10.0, 20000.0, 1.0, 0, "Frequency, Hz"),
                ("gain", -GAIN_MAX, GAIN_MAX, 0.1, 1, "Gain, dB"),
                ("q", 0.1, 10.0, 0.05, 2, "Q")):
            sp = Gtk.SpinButton.new_with_range(lo, hi, step)
            sp.set_digits(dig)
            sp.set_hexpand(True)
            sp.set_width_chars(5)
            sp.set_max_width_chars(5)
            sp.set_tooltip_text(tip)
            sp.set_value(float(getattr(b, key)))
            focus.connect_value(sp, lambda spb, key=key, b=b:
                                self._write(b, key, spb.get_value()))
            _tame_scroll(sp, self._on_widget_scroll)
            self.grid.attach(sp, col, row, 1, 1)
            self._focus_stops.append(sp)
            col += 1
        sw = Gtk.CheckButton()
        sw.set_valign(Gtk.Align.CENTER)
        sw.set_active(bool(b.enabled))
        sw.set_tooltip_text("Band on/off")
        sw.connect("toggled",
                   lambda swb, b=b:
                   self._write(b, "enabled", swb.get_active()))
        self.grid.attach(sw, 5, row, 1, 1)
        self._focus_stops.append(sw)
        sep = Gtk.Separator(
            orientation=Gtk.Orientation.VERTICAL)
        self.grid.attach(sep, 6, row, 1, 1)
        tr = Gtk.Button.new_from_icon_name("user-trash-symbolic")
        tr.add_css_class("flat")
        tr.set_tooltip_text("Delete this band")
        tr.connect("clicked", lambda *_a, b=b: self._on_del(b))
        self.grid.attach(tr, 7, row, 1, 1)
        self._focus_stops.append(tr)

    def _make_dot_draw(self, b):
        def draw(_a, cr, w, h, *_):
            r, g, bl = _band_color(b.freq)
            cr.arc(w / 2.0, h / 2.0, min(w, h) / 2.0 - 1,
                   0, 2 * math.pi)
            if b.enabled:
                cr.set_source_rgb(r, g, bl); cr.fill()
            else:
                cr.set_source_rgba(r, g, bl, 0.7)
                cr.set_line_width(1.5); cr.stroke()
        return draw

    # ---- edits ----------------------------------------------------------
    def _write(self, b, key, val):
        if self._loading or b not in self._bands:
            return
        setattr(b, key, val if key in ("type", "enabled")
                else float(val))
        self.graph.queue_draw()
        self._emit(True)

    def _on_add(self, *_):
        b = eq.Band("PK", 1000.0, 0.0, 1.0, True)
        self._bands.append(b)
        self._given.append(b)
        self._rebuild_table()
        self.graph.queue_draw()
        self._emit(True)

    def _on_del(self, b):
        if b in self._bands:
            self._bands.remove(b)
            self._given.remove(b)
            self._rebuild_table()
            self.graph.queue_draw()
            self._emit(True)

    def _emit(self, final):
        """Report the bands to the owner -- only when they changed,
        whoever changed them: a field of a row, a row added or removed,
        a handle on the graph. Returns whether it reported.

        The owner takes every report for an edit: the device card's
        resets the headroom session's latched peak, publishes the graph
        and saves the profile. Only the graph asks with nothing changed
        -- a click on a handle, a motion that moves nothing, a drag
        back to where it began; the fields, the type picker and the
        switch speak only on a change, and a row added or removed
        always makes one. The rule is the same for all of them.

        A report is live (final False: a drag under way, a band born
        by its press included) or settled (final True: a gesture
        ended, a field set, a row added or removed). The taste card's
        owner recomputes the headroom on a settled report only, so the
        end of a drag must reach it even though the last live report
        already carried the same bands; hence two marks. A live report
        goes out when the bands differ from the last report of either
        kind; a settled one, when they differ from the last settled
        report or the load.
        """
        if self._loading:
            return False
        now = self.get_bands()
        if now == (self._settled if final else self._sent):
            return False
        self._sent = now
        if final:
            self._settled = now
        self._on_changed(now, final)
        return True

    # ---- scroll taming ---------------------------------------------------
    def _on_widget_scroll(self, ctrl, dx, dy):
        """Forward the wheel to the enclosing scrolled page; the
        hovered value stays untouched."""
        w = ctrl.get_widget()
        sw = w.get_ancestor(Gtk.ScrolledWindow) if w else None
        if sw is not None:
            adj = sw.get_vadjustment()
            if adj is not None:
                step = adj.get_step_increment()
                if step <= 0:
                    step = 30.0
                new = adj.get_value() + dy * step
                new = max(adj.get_lower(),
                          min(new,
                              adj.get_upper() - adj.get_page_size()))
                adj.set_value(new)
        return True


class CollapsibleCard(Gtk.Box):
    """The notification pattern GNOME Shell draws by hand, in GTK
    parts: a .card whose clickable header row (rotating chevron on
    the right) sits over a Gtk.Revealer body with a slide-down
    transition. Header children that consume clicks (buttons, menu
    buttons) keep them; a click anywhere else on the row toggles.
    on_toggled(expanded) fires after every user toggle, so the
    owner can persist the state."""

    def __init__(self, title, expanded=False, on_toggled=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.add_css_class("card")
        self._on_toggled = on_toggled
        self._last = None
        self._header = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        # the expander-row header is a structured container:
        # rule H3 treats it like a bar (see tools/hig_audit.py)
        self._header.add_css_class("card-header")
        self._header.set_margin_top(6)
        self._header.set_margin_bottom(6)
        self._header.set_margin_start(12)
        self._header.set_margin_end(3)
        self._title = title
        self._chevron = Gtk.Button(css_classes=["flat"], valign=Gtk.Align.CENTER)
        self._chevron.update_property([Gtk.AccessibleProperty.LABEL], [title])
        self._chevron.connect("clicked", self._on_header_click)
        self._header.append(self._chevron)
        click = Gtk.GestureClick()
        click.set_button(1)
        click.connect("released", self._on_header_click)
        self._header.add_controller(click)
        self._rev = Gtk.Revealer()
        self._rev.set_transition_type(
            Gtk.RevealerTransitionType.SLIDE_DOWN)
        self._rev.set_transition_duration(200)
        self._rev.set_reveal_child(bool(expanded))
        self.append(self._header)
        self.append(self._rev)
        self._sync_chevron()
        self.add_header(Gtk.Label(label=title, xalign=0.0, css_classes=["heading"]))

    def add_header(self, w, expand=False):
        """Insert a header widget before the chevron, in call
        order."""
        if expand:
            w.set_hexpand(True)
        if self._last is None:
            self._header.prepend(w)
        else:
            self._header.insert_child_after(w, self._last)
        self._last = w

    def set_body(self, w):
        self._rev.set_child(w)

    def get_expanded(self):
        return self._rev.get_reveal_child()

    def set_expanded(self, v):
        self._rev.set_reveal_child(bool(v))
        self._sync_chevron()

    def _sync_chevron(self):
        opened = self.get_expanded()
        self._chevron.set_icon_name("pan-up-symbolic" if opened else "pan-down-symbolic")
        self._chevron.set_tooltip_text(("Collapse " if opened else "Expand ") + self._title)
        self._chevron.update_state([Gtk.AccessibleState.EXPANDED], [int(opened)])

    def _on_header_click(self, *_):
        self.set_expanded(not self.get_expanded())
        if self._on_toggled:
            self._on_toggled(self.get_expanded())
