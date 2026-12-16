"""Pointer and keyboard input for impulse plots in Measure."""
import weakref

import gi
gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, Gtk

from . import impulse_view


def make_strip():
    strip = Gtk.DrawingArea(hexpand=True, focusable=True,
                            height_request=impulse_view.STRIP_HEIGHT,
                            tooltip_text="Scroll or drag to move. Shift+scroll to zoom in time.")
    strip.update_property([Gtk.AccessibleProperty.LABEL], ["Full impulse"])
    return strip


def release(canvas):
    if (canvas and isinstance(canvas.plot, impulse_view.Plot)
            and canvas.plot.cursor.release()):
        canvas.controls.redraw()
        return True
    return False


def _zoom(canvas, factor):
    plot = canvas.plot
    plot.zoom(factor)
    canvas.controls.range_changed(plot)


def _key(controller, key, _code, state, ref):
    canvas = ref()
    if not canvas or not isinstance(canvas.plot, impulse_view.Plot):
        return False
    if state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK
                | Gdk.ModifierType.SUPER_MASK | Gdk.ModifierType.META_MASK):
        return False
    if key == Gdk.KEY_Escape:
        return release(canvas)
    if canvas.strip and key in (Gdk.KEY_plus, Gdk.KEY_equal, Gdk.KEY_KP_Add,
                                Gdk.KEY_minus, Gdk.KEY_KP_Subtract):
        _zoom(canvas, 2 if key in (Gdk.KEY_minus, Gdk.KEY_KP_Subtract) else .5)
        return True
    if key not in (Gdk.KEY_Left, Gdk.KEY_Right, Gdk.KEY_Up, Gdk.KEY_Down):
        return False
    step = 10 if state & Gdk.ModifierType.SHIFT_MASK else 1
    if key in (Gdk.KEY_Left, Gdk.KEY_Up):
        step = -step
    plot = canvas.plot
    if controller.get_widget() == canvas.strip:
        if plot.pan(step):
            canvas.controls.range_changed(plot)
    else:
        plot.step(step)
        canvas.controls.redraw()
    return True


def connect(canvas):
    """Keep row controllers weak and leave scrolling to the enclosing page."""
    ref = weakref.ref(canvas)
    for widget in (canvas.area, canvas.strip):
        if widget:
            keys = Gtk.EventControllerKey()
            keys.connect("key-pressed", _key, ref)
            widget.add_controller(keys)
    if not canvas.strip:
        return

    def current():
        chart = ref()
        if chart and isinstance(chart.plot, impulse_view.Plot):
            return chart

    def clicked(_button, factor):
        chart = current()
        if chart:
            _zoom(chart, factor)

    def scroll(ctrl, _dx, dy):
        chart = current()
        if not chart or not dy:
            return False
        plot = chart.plot
        state = ctrl.get_current_event_state() & Gtk.accelerator_get_default_mod_mask()
        if state == Gdk.ModifierType.CONTROL_MASK:
            if ctrl.get_widget() == chart.strip or plot.log:
                return False
            chart.controls.zoom_amplitude(dy)
            return True
        if state == Gdk.ModifierType.SHIFT_MASK:
            factor = .5 if dy < 0 else 2
            # The overview has a fixed time axis. Zoom there like the buttons.
            if ctrl.get_widget() == chart.strip or not plot.zoom_at_pointer(factor):
                plot.zoom(factor)
        elif state:
            return False
        elif not plot.pan(dy):
            return True
        chart.controls.range_changed(plot)
        return True

    def begin(gesture, x, _y):
        nonlocal start
        chart = current()
        if not chart:
            return
        chart.strip.grab_focus()
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        plot = chart.plot
        ms = plot.overview.time_at(x, chart.strip.get_width())
        # Preserve the grab offset inside the highlighted interval.
        start = (plot.lo + plot.hi) / 2
        if not plot.lo <= ms <= plot.hi:
            start = ms
            plot.center(start)
            chart.controls.range_changed(plot)

    def update(gesture, dx, _dy):
        chart = current()
        if not chart:
            return
        _, x, _ = gesture.get_start_point()
        at = chart.plot.overview.time_at
        width = chart.strip.get_width()
        chart.plot.center(start + at(x + dx, width) - at(x, width))
        chart.controls.range_changed(chart.plot)

    canvas.controls.zoom_in.connect("clicked", clicked, .5)
    canvas.controls.zoom_out.connect("clicked", clicked, 2)
    for widget in (canvas.area, canvas.strip):
        wheel = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL
                                              | Gtk.EventControllerScrollFlags.DISCRETE)
        wheel.connect("scroll", scroll)
        widget.add_controller(wheel)
    start = 0.
    drag = Gtk.GestureDrag(button=1)
    drag.connect("drag-begin", begin)
    drag.connect("drag-update", update)
    canvas.strip.add_controller(drag)
