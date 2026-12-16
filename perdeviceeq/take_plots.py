"""Presentation state for the take rows and independent large windows."""
import weakref

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk

from . import decay, decay_view, impulse_view, response_pair


RISES = (.25, 1., 2., 4., 8., 16., 20.)
ENDS = (2, 4, 10, 20, 50, 100, 250)
DEPTHS = (30, 45, 60)
AMPLITUDES = (100, 50, 20, 10, 5, 3, 2, 1, .5, .2, .1)
# Four wheel steps from 100 to 50 and from 20 to 10. Repeat the
# same ratios in each decade and land on the presets in both directions.
AMPLITUDE_STEPS = tuple(v / divisor for divisor in (1, 10, 100)
                        for v in (100, 85, 70, 60, 50, 42, 36, 30, 25, 20, 17, 14, 12)) + (.1,)
THRESHOLDS = (None, 15, 10, 5, 3, 2, 1, .75, .5, .25, .1, .05, .02, .01)


def _group(labels, initial):
    group = Adw.ToggleGroup(halign=Gtk.Align.START)
    for label in labels:
        group.add(Adw.Toggle(label=label))
    group.set_active(initial)
    return group


class Controls:
    """One set of controls for all rows, a private copy for a detail view."""

    def __init__(self, changed, source=None, selector=None):
        self.widget = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                              margin_top=6, margin_bottom=6, margin_start=12,
                              margin_end=12)
        top = Adw.WrapBox(child_spacing=12, line_spacing=6)
        heading = Gtk.Label(label="Take plots", css_classes=["heading"],
                            xalign=0, hexpand=True)
        top.append(selector.widget if selector else heading)
        self.view = _group(["Response", "Impulse", "Decay"], 0)
        self.view.update_property([Gtk.AccessibleProperty.LABEL], ["Take plots"])
        self.widget.append(top)

        impulse = Adw.WrapBox(child_spacing=12 if source else 6, line_spacing=6)
        self.scale = _group(["Amplitude", "dB"], 0)
        self.scale.set_tooltip_text("Signed amplitude or magnitude relative to the peak")
        # In the list, use the heading's slot for the scale selector.
        # The view switch stays put and the three selectors fit below it.
        if source:
            impulse.append(self.scale)
        else:
            self.scale.set_hexpand(True)
            top.append(self.scale)
        top.append(self.view)
        self.widget.append(impulse)
        spectral = Adw.WrapBox(child_spacing=12, line_spacing=6)
        self.style = _group(["Map", "Waterfall"], 0) if source else None
        if self.style:
            spectral.append(self.style)
        self.widget.append(spectral)

        self.cursor = impulse_view.Cursor()
        self.interval = None
        self._charts = weakref.WeakSet()
        self._changed = weakref.WeakMethod(changed)
        self._syncing = False
        owner = weakref.ref(self)

        def notify(widget, *_):
            controls = owner()
            if controls and not controls._syncing:
                if widget == controls.amplitude:
                    controls._select_amplitude(controls._amplitude_limit)
                    controls._redraw_axes()
                    return
                if widget == controls.threshold:
                    controls._redraw_axes()
                    return
                if widget == controls.span:
                    controls.clear_interval()
                if not controls.cursor.locked:
                    controls.cursor.ms = None
                callback = controls._changed()
                if callback is not None:
                    callback()

        def choice(parent, label, names, index):
            box = Gtk.Box(spacing=3 if parent is impulse and not source else 6)
            dropdown = Gtk.DropDown.new_from_strings(names)
            dropdown.set_selected(index)
            dropdown.update_property([Gtk.AccessibleProperty.LABEL], [label])
            box.append(Gtk.Label(label=label))
            box.append(dropdown)
            parent.append(box)
            dropdown.connect("notify::selected", notify)
            return dropdown

        self.span = choice(impulse, "Range" if source else "X",
                           ["Peak", "−1…5 ms", "−5…25 ms", "Full"], 0)
        self.span.update_property([Gtk.AccessibleProperty.LABEL], ["Time range"])
        self.span.set_tooltip_text("Time range relative to the impulse peak")
        if source:
            zoom = Gtk.Box(css_classes=["linked"])
            self.zoom_out = Gtk.Button(icon_name="zoom-out-symbolic",
                                       tooltip_text="Zoom out (-)")
            self.zoom_in = Gtk.Button(icon_name="zoom-in-symbolic",
                                      tooltip_text="Zoom in (+)")
            zoom.append(self.zoom_out)
            zoom.append(self.zoom_in)
            impulse.append(zoom)
        self._amplitudes = AMPLITUDES
        self.amplitude = choice(impulse, "Y", [f"±{v:g}%" for v in AMPLITUDES], 0)
        self.amplitude.update_property([Gtk.AccessibleProperty.LABEL],
                                       ["Amplitude range as a percentage of the peak"])
        self.amplitude.set_tooltip_text(
            "Vertical range around zero. Ctrl+scroll on the expanded graph to zoom.")
        axis = self.amplitude.get_parent()

        def show_axis(group, *_):
            axis.set_visible(group.get_active() == 0)

        self.scale.connect("notify::active", show_axis)
        self.threshold = choice(impulse, "Last above",
                                ["Off" if v is None else f"{v:g}%" for v in THRESHOLDS], 0)
        self.threshold.set_tooltip_text(
            "Last sample from 0 ms whose magnitude exceeds this percentage "
            "of the peak, including noise anywhere in the recorded tail.")
        self.rise = choice(spectral, "Rise", [f"{t:g} ms" for t in RISES], 1)
        self.end = choice(spectral, "Time", [f"{t} ms" for t in ENDS], 1)
        self.depth = choice(spectral, "Depth", [f"{d} dB" for d in DEPTHS], 2)
        self.depth.set_tooltip_text("Display range below each band's level at 0 ms")
        self.rise.set_tooltip_text(
            "Duration of the leading half-Hann window. A longer rise can reduce "
            "spectral leakage in the bass. Set Time longer than Rise to see "
            "slices that exclude the peak.")

        if selector:
            self.selection = decay_view.Selection()
            row = self.slice_row = Gtk.Box(spacing=6, hexpand=True, visible=False)
            self.slice = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 1, 1)
            self.slice.set_draw_value(False)
            self.slice.set_hexpand(True)
            self.slice.set_size_request(95, -1)
            self.slice.update_property([Gtk.AccessibleProperty.LABEL], ["Waterfall slice"])
            self.slice_time = Gtk.Label(width_chars=8, xalign=1)
            row.append(Gtk.Label(label="Slice"))
            row.append(self.slice)
            row.append(self.slice_time)
            spectral.append(row)

        inline_scale = None if source else self.scale

        def show_options(group, *_):
            show_impulse = group.get_active() == 1
            if inline_scale:
                heading.set_visible(not show_impulse)
                inline_scale.set_visible(show_impulse)
            impulse.set_visible(show_impulse)
            spectral.set_visible(group.get_active() == 2)

        if source:
            self.follow(source)
        show_options(self.view)
        self.view.connect("notify::active", show_options)
        for group in (self.view, self.scale, self.style):
            if group:
                group.connect("notify::active", notify)

    def follow(self, source):
        """One snapshot on Expand, independent controls thereafter."""
        self._syncing = True
        self.cursor = (impulse_view.Cursor(source.cursor.ms, True)
                       if source.cursor.locked else impulse_view.Cursor())
        self.interval = None
        self.view.set_active(source.view.get_active())
        self.scale.set_active(source.scale.get_active())
        self._select_amplitude(source._amplitude_limit)
        for dropdown, other in ((self.span, source.span),
                                (self.threshold, source.threshold), (self.rise, source.rise),
                                (self.end, source.end), (self.depth, source.depth)):
            dropdown.set_selected(other.get_selected())
        self.clear_interval()
        self.style.set_active(0)
        self._syncing = False

    def apply_axes(self, plot):
        plot.amplitude = self._amplitude_limit
        plot.set_threshold(THRESHOLDS[self.threshold.get_selected()])

    def _redraw_axes(self):
        # Axis changes keep the time window, pointer and pin.
        for chart in self._charts:
            if isinstance(chart.plot, impulse_view.Plot):
                self.apply_axes(chart.plot)
        self.redraw()

    @property
    def _amplitude_limit(self):
        return self._amplitudes[self.amplitude.get_selected()]

    def _select_amplitude(self, value):
        # Keep the Y menu short. Only the current intermediate value
        # joins the presets, in place between its neighbours.
        choices = AMPLITUDES
        if value not in choices:
            choices = tuple(sorted((*choices, value), reverse=True))
        syncing, self._syncing = self._syncing, True
        if self._amplitudes != choices:
            self._amplitudes = choices
            model = self.amplitude.get_model()
            model.splice(0, model.get_n_items(), [f"±{v:g}%" for v in choices])
        self.amplitude.set_selected(choices.index(value))
        self._syncing = syncing

    def zoom_amplitude(self, dy):
        index = AMPLITUDE_STEPS.index(self._amplitude_limit) + (1 if dy < 0 else -1)
        if 0 <= index < len(AMPLITUDE_STEPS):
            self._select_amplitude(AMPLITUDE_STEPS[index])
            self._redraw_axes()

    def clear_interval(self):
        self.interval = None
        model = self.span.get_model()
        if model.get_n_items() > impulse_view.CUSTOM:
            model.remove(impulse_view.CUSTOM)

    def range_changed(self, plot):
        """Reflect a drag or zoom without rebuilding the painter."""
        self._syncing = True
        if plot.span == impulse_view.CUSTOM:
            if self.interval is None:
                self.span.get_model().append("Custom")
            self.interval = (plot.lo, plot.hi)
            self.span.set_selected(impulse_view.CUSTOM)
        else:
            self.span.set_selected(impulse_view.FULL)
            self.clear_interval()
        self._syncing = False
        self.update_zoom(plot)
        self.redraw()

    def update_zoom(self, plot):
        self.zoom_in.set_sensitive(bool(plot and plot.hi - plot.lo > plot.minimum + 1e-10))
        self.zoom_out.set_sensitive(bool(plot and (plot.lo > plot.start or plot.hi < plot.end)))

    def redraw(self):
        for canvas in self._charts:
            canvas.area.queue_draw()
            if canvas.strip:
                canvas.strip.queue_draw()

    @property
    def mode(self):
        return ("response", "impulse", "decay")[self.view.get_active()]


def _detail_data(first, second):
    return decay.with_floor(*first), decay.with_floor(*second) if second else None


def _slice_moved(scale, ref):
    chart = ref()
    if chart and isinstance(chart.plot, decay_view.Detail):
        chart.plot.select_slice(round(scale.get_value()))
        chart.redraw_decay()


def _decay_key(_controller, key, _code, state, ref):
    chart = ref()
    if not chart or not isinstance(chart.plot, decay_view.Detail):
        return False
    if state & Gtk.accelerator_get_default_mod_mask():
        return False
    step = {Gdk.KEY_Left: (-1, 0), Gdk.KEY_Right: (1, 0),
            Gdk.KEY_Up: (0, 1), Gdk.KEY_Down: (0, -1)}
    if key not in step:
        return False
    chart.plot.step(*step[key])
    chart.redraw_decay()
    return True


class Canvas:
    """Keep the original response ready. Only Decay schedules FFT work."""

    def __init__(self, worker, controls, *, selector=None):
        self.worker = worker
        self.selector = selector
        self.strip = None
        # Rows share the page controls. An expanded view owns a copy.
        self.controls = Controls(self.refresh, controls, selector) if selector else controls
        self.record = None
        self.area = Gtk.DrawingArea(hexpand=True, vexpand=True)
        self.message = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER,
                                 css_classes=["dim-label"])
        self.widget = Gtk.Stack()
        self.widget.add_child(self.area)
        self.widget.add_child(self.message)
        self.plot = self.pending = self.data = self.key = None
        if selector:
            ref = weakref.ref(self)
            self._slice_handler = self.controls.slice.connect("value-changed", _slice_moved, ref)
            keys = Gtk.EventControllerKey()
            keys.connect("key-pressed", _decay_key, ref)
            self.area.add_controller(keys)

    def bind(self, response, block=None, sweep=None, *, record=None, defer=False):
        if self.controls:
            self.controls._charts.add(self)
        self.response, self.block, self.sweep = response, block, sweep
        self.record = record
        if not defer:
            self.refresh()

    def cancel(self):
        if self.pending is not None:
            self.pending.cancel()
            self.pending = None

    def redraw_decay(self):
        c = self.controls
        if self.plot.waterfall:
            with c.slice.handler_block(self._slice_handler):
                c.slice.set_range(0, len(self.plot.times) - 1)
                c.slice.set_value(self.plot.slice_index)
                c.slice_time.set_text(f"{self.plot.selection.ms:.4g} ms")
        self.area.queue_draw()

    def _show(self, plot, message=""):
        self.plot = plot
        impulse = isinstance(plot, impulse_view.Plot)
        detail = isinstance(plot, decay_view.Detail)
        self.area.set_focusable(impulse or detail)
        if self.selector:
            self.controls.slice_row.set_visible(detail and plot.waterfall)
        if impulse:
            self.controls.apply_axes(plot)
            self.area.update_property([Gtk.AccessibleProperty.DESCRIPTION], [
                "Click to pin or release. Arrows move by one sample, Shift by ten."])
        elif detail:
            self.area.update_property([Gtk.AccessibleProperty.DESCRIPTION], [
                "Click to pin or release. Left and right change time, up and down "
                "change frequency. Noise is estimated from the last 100 ms."])
            self.redraw_decay()
        else:
            self.area.reset_property(Gtk.AccessibleProperty.DESCRIPTION)
        if self.strip:
            self.strip.set_visible(impulse)
            self.strip.set_draw_func(plot.draw_strip if impulse else None)
            self.controls.update_zoom(plot if impulse else None)
        self.actions.set_sensitive(plot is not None)
        if plot is None:
            self.message.set_text(message)
            self.widget.set_visible_child(self.message)
            self.area.set_draw_func(None)
        else:
            self.widget.set_visible_child(self.area)
            self.area.set_draw_func(plot.draw)
            self.area.queue_draw()

    def refresh(self):
        controls = self.controls
        mode = controls.mode if controls else "response"
        self.area.update_property([Gtk.AccessibleProperty.LABEL], [{
            "response": "Frequency response", "impulse": "Impulse response",
            "decay": "Cumulative spectral decay",
        }[mode]])
        if mode != "decay":
            self.cancel()
        other = self.selector.second if self.selector else None
        if mode == "response":
            if other is None:
                self._show(self.response)
            else:
                try:
                    self._show(response_pair.Plot(self.record, other, self.selector.labels))
                except (TypeError, ValueError, OverflowError):
                    self._show(None, "Cannot compare these frequency responses")
        elif not isinstance(self.block, dict):
            self.cancel()
            self._show(None, "No impulse recorded for this take")
        elif mode == "impulse":
            comparison = None
            if other is not None:
                if not other.linear_ir:
                    self._show(None, "No impulse recorded for the comparison take")
                    return
                comparison = other.linear_ir, self.selector.labels
            try:
                self._show(impulse_view.Plot(
                    self.block, controls.span.get_selected(),
                    bool(controls.scale.get_active()), cursor=controls.cursor,
                    interval=controls.interval, expanded=self.strip is not None,
                    comparison=comparison))
            except ValueError as exc:
                self._show(None, f"Impulse unavailable · {exc}")
        else:
            self._decay()

    def _decay(self):
        # A session may contain takes made under several sweep settings.
        # Never use the current rig's rate or frequency limits for an old take.
        sweep = self.sweep
        if not isinstance(sweep, dict) or sweep.get("fs") != self.block.get("fs"):
            self.cancel()
            self._show(None, "Decay unavailable · missing or mismatched sweep")
            return
        c = self.controls
        rise, end = RISES[c.rise.get_selected()], ENDS[c.end.get_selected()]
        args = (self.block, sweep.get("f_start"), sweep.get("f_end"), rise, end)
        compute = decay.bands
        if self.selector:
            compute = _detail_data
            partner = self.selector.second
            second = None
            if partner is not None:
                block = partner.linear_ir
                other = self.selector.sweep
                if not isinstance(block, dict):
                    self.cancel()
                    self._show(None, "No impulse recorded for the comparison take")
                    return
                if not isinstance(other, dict) or other.get("fs") != block.get("fs"):
                    self.cancel()
                    self._show(None, "Comparison unavailable · missing or mismatched sweep")
                    return
                second = (block, other.get("f_start"), other.get("f_end"), rise, end)
            args = (args, second)
        if self.key != args:
            self.cancel()
            self.key, self.data = args, None
        if self.data is not None:
            waterfall = bool(c.style and c.style.get_active())
            depth = DEPTHS[c.depth.get_selected()]
            if self.selector:
                first, second = self.data
                self._show(decay_view.Detail(first, rise, depth, waterfall,
                                             self.selector.labels, second, c.selection))
            else:
                self._show(decay_view.Plot(*self.data, rise, depth, waterfall))
        elif self.pending is None:
            self._show(None, "Computing spectral decay…")
            self.pending = self.worker.submit(compute, *args)
            self.pending.add_done_callback(lambda job: GLib.idle_add(self._finished, job))

    def _finished(self, job):
        # A running FFT may finish after a switch, deletion or window close.
        if self.pending is not job:
            return False
        self.pending = None
        try:
            self.data = job.result()
        except ValueError as exc:
            self._show(None, f"Decay unavailable · {exc}")
        else:
            self._decay()
        return False
