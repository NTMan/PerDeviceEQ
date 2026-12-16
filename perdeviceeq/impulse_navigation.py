"""Pointer and keyboard input for impulse plots in Measure."""
import weakref

import gi
gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, Gtk

from . import impulse_view


def make_strip():
    strip = Gtk.DrawingArea(hexpand=True, focusable=True,
                            height_request=impulse_view.STRIP_HEIGHT,
                            tooltip_text="Scroll or drag to move. Shift+scroll to zoom in time. "
                                         "Home aligns 0 ms with the left edge.")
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
    if canvas.strip and key == Gdk.KEY_Home:
        if canvas.plot.pan_to(0.):
            canvas.controls.range_changed(canvas.plot)
        return True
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
        if plot.pan(step / 5):
            canvas.controls.range_changed(plot)
    else:
        plot.step(step)
        canvas.controls.redraw()
    return True


def _trace_drag(ref):
    """Wait for release to pin. A drag must leave an existing pin alone."""
    origin = None
    dragging = False

    def begin(gesture, x, y):
        nonlocal origin, dragging
        origin, dragging = None, False
        chart = ref()
        if not chart or not isinstance(chart.plot, impulse_view.Plot):
            return
        plot = chart.plot
        if plot.time_at(x, y) is None:
            return
        origin = plot, plot.lo, x, y
        chart.area.grab_focus()
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)

    def move(gesture, dx, dy):
        nonlocal dragging
        chart = ref()
        if not chart or not origin or chart.plot is not origin[0]:
            return
        plot, left = origin[:2]
        if not dragging:
            if not chart.area.drag_check_threshold(0, 0, round(dx), round(dy)):
                return
            dragging = True
            chart.area.set_cursor_from_name("grabbing")
        if plot.drag(left, dx):
            chart.controls.range_changed(plot)

    def clear(gesture, *_):
        nonlocal origin, dragging
        if dragging and gesture.get_widget():
            gesture.get_widget().set_cursor_from_name(None)
        origin, dragging = None, False

    def end(gesture, dx, dy):
        move(gesture, dx, dy)
        chart = ref()
        if chart and origin and not dragging and chart.plot is origin[0]:
            chart.plot.click(*origin[2:])
            chart.controls.redraw()
        clear(gesture)

    gesture = Gtk.GestureDrag(button=1)
    gesture.connect("drag-begin", begin)
    gesture.connect("drag-update", move)
    gesture.connect("drag-end", end)
    gesture.connect("cancel", clear)
    return gesture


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

    def reset_zoom(ctrl):
        ctrl.zoom_key, ctrl.zoom_delta = None, 0.

    def scroll(ctrl, _dx, dy):
        chart = current()
        if not chart or not dy:
            return False
        plot = chart.plot
        state = ctrl.get_current_event_state() & Gtk.accelerator_get_default_mod_mask()
        if not state:
            reset_zoom(ctrl)
            # Surface deltas are pixels. A wheel notch moves 1/48 of the
            # window, taking Peak from -0.25 ms to exactly 0 in eight steps.
            if ctrl.get_unit() == Gdk.ScrollUnit.SURFACE:
                moved = plot.drag(plot.lo, -dy)
            else:
                moved = plot.pan(dy / 48)
            if moved:
                chart.controls.range_changed(plot)
            return True
        if state not in (Gdk.ModifierType.CONTROL_MASK, Gdk.ModifierType.SHIFT_MASK):
            return False
        if state == Gdk.ModifierType.CONTROL_MASK and (ctrl.get_widget() == chart.strip
                                                       or plot.log):
            return False
        if ctrl.get_unit() == Gdk.ScrollUnit.SURFACE:
            dy /= 24
        # Zoom changes a whole preset at a time, even on a touchpad.
        if abs(dy) >= 1:
            reset_zoom(ctrl)
        else:
            if ctrl.zoom_key != state or ctrl.zoom_delta * dy < 0:
                ctrl.zoom_delta = 0.
            ctrl.zoom_key = state
            ctrl.zoom_delta += dy
            if abs(ctrl.zoom_delta) < 1:
                return True
            ctrl.zoom_delta -= 1 if dy > 0 else -1
        if state == Gdk.ModifierType.CONTROL_MASK:
            chart.controls.zoom_amplitude(dy)
            return True
        factor = .5 if dy < 0 else 2
        # The overview has a fixed time axis. Zoom there like the buttons.
        if ctrl.get_widget() == chart.strip or not plot.zoom_at_pointer(factor):
            plot.zoom(factor)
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
    canvas.area.add_controller(_trace_drag(ref))
    for widget in (canvas.area, canvas.strip):
        wheel = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
        reset_zoom(wheel)
        wheel.connect("scroll-begin", reset_zoom)
        wheel.connect("scroll", scroll)
        widget.add_controller(wheel)
    start = 0.
    drag = Gtk.GestureDrag(button=1)
    drag.connect("drag-begin", begin)
    drag.connect("drag-update", update)
    canvas.strip.add_controller(drag)
