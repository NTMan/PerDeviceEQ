"""Measure controls over accepted takes with and without saved impulses."""
import csv
from copy import deepcopy
import weakref

import pytest

pytest.importorskip("gi")
import test_canvas_history as history
from test_measure_header import _until
from test_decay import _block
from gi.repository import Gdk, Gio, GLib, Gtk
from perdeviceeq import curve_export, curve_view, decay_view, impulse_view

win, rig, ready = history.win, history.rig, history.ready


def _row(m, i=0):
    return m._page["take_rows"][i]._canvas


def test_take_views_keep_the_face_fit_and_history(ready):
    m = ready
    history._record(m, 1, _block())
    history._record(m, 2)
    history._record(m, 3, dict(_block(), f32le=["!"]))
    before = deepcopy(m.parent.store.get("b"))
    face, fit = m._page["plot"], (m.fit_lo, m.fit_hi, m.bands_spin.get_value())
    controls = m._take_plots
    assert controls.mode == "response"
    assert _row(m).area.get_ancestor(Gtk.ScrolledWindow) == (
        m.range_area.get_ancestor(Gtk.ScrolledWindow))
    controls.view.set_active(1)
    assert controls.mode == "impulse" and isinstance(_row(m).plot, impulse_view.Plot)
    for i in [1, 2]:
        assert _row(m, i).plot is None and not _row(m, i).actions.get_sensitive()
    controls.span.set_selected(3)
    controls.scale.set_active(1)
    assert _row(m).plot.log and _row(m).plot.span == 3
    assert _row(m).plot.fs == 48000
    controls.view.set_active(2)
    _until(lambda: _row(m).pending is None)
    assert isinstance(_row(m).plot, decay_view.Plot)
    assert _row(m, 1).plot is None
    data = _row(m).data
    controls.depth.set_selected(0)
    assert _row(m).data is data and _row(m).plot.depth == 30
    controls.view.set_active(0)
    assert isinstance(_row(m, 1).plot, curve_view.Plot)
    assert m._page["plot"] is face
    assert fit == (m.fit_lo, m.fit_hi, m.bands_spin.get_value())
    assert m.parent.store.get("b") == before
    m.parent._undo()
    assert len(m._page["take_rows"]) == 2


def test_expand_and_export_resolve_the_visible_view(ready, monkeypatch, tmp_path):
    m = ready
    history._record(m, 1, _block(echo_ms=5))
    key = ("take", "FL", 1)
    m._open_big(key)
    big, _, canvas = m._big[key]
    m._take_plots.view.set_active(1)
    assert isinstance(canvas.plot, curve_view.Plot)
    _row(m).actions.get_last_child().emit("clicked")
    assert m._big[key][0] is big and isinstance(canvas.plot, impulse_view.Plot)
    canvas.actions.get_first_child().emit("clicked")
    formats = m.get_clipboard().get_formats()
    for mime in ("image/png", "image/svg+xml"):
        assert formats.contain_mime_type(mime)
    target = tmp_path / "take.csv"

    def choose(dialog, parent, cancel, callback):
        assert parent == big and "impulse" in dialog.get_initial_name()
        callback(dialog, None)

    monkeypatch.setattr(Gtk.FileDialog, "save", choose)
    monkeypatch.setattr(Gtk.FileDialog, "save_finish",
                        lambda *_: Gio.File.new_for_path(str(target)))
    menu = canvas.actions.get_last_child()
    menu.get_popover().get_child().get_last_child().emit("clicked")
    rows = list(csv.DictReader(target.read_text().splitlines()))
    assert len(rows) == 17760 and float(rows[960]["raw"]) == 1.
    canvas.controls.view.set_active(2)
    _until(lambda: canvas.pending is None)
    canvas.controls.style.set_active(1)
    assert canvas.plot.waterfall and isinstance(_row(m).plot, impulse_view.Plot)
    m._make_discard_cb("FL", 1)(None)
    assert key not in m._big and not m._take_plots.widget.get_visible()
    m.parent._undo()
    assert isinstance(_row(m).plot, impulse_view.Plot)


def test_late_decay_after_mode_switch_and_deletion(ready, monkeypatch):
    from concurrent.futures import Future
    m = ready
    history._record(m, 1, _block())
    jobs = []

    def queue(fn, *args):
        job = Future()
        job.set_running_or_notify_cancel()
        jobs.append(job)
        return job

    monkeypatch.setattr(m._decay_worker, "submit", queue)
    c = m._take_plots
    m._set_takes_open(False)
    c.view.set_active(2)
    m._rebuild_page()
    assert not jobs
    m._set_takes_open(True)
    assert len(jobs) == 1 and _row(m).plot is None
    c.view.set_active(1)
    jobs[0].set_result(None)
    drained = []
    GLib.idle_add(drained.append, True)
    _until(lambda: drained)
    assert isinstance(_row(m).plot, impulse_view.Plot)
    c.view.set_active(2)
    assert len(jobs) == 2
    old = weakref.ref(_row(m))
    m._make_discard_cb("FL", 1)(None)
    jobs.pop().set_result(None)
    jobs.clear()
    _until(lambda: old() is None)
    assert not m._page["take_rows"]


@pytest.mark.parametrize("sweep", [None, "bad", {"fs": 44100}])
def test_decay_requires_the_original_sweep(ready, sweep):
    history._record(ready, 1, _block())
    chart = _row(ready)
    chart.sweep = sweep
    ready._take_plots.view.set_active(2)
    assert chart.plot is None and chart.pending is None
    assert "sweep" in chart.message.get_text()


def test_other_target_cannot_receive_an_old_decay_result(ready, monkeypatch):
    from concurrent.futures import Future
    m = ready
    m._add_pair("FR")
    m._select_channel(0)
    history._record(m, 1, _block())
    job = Future()
    job.set_running_or_notify_cancel()
    monkeypatch.setattr(m._decay_worker, "submit", lambda *_: job)
    m._take_plots.view.set_active(2)
    assert _row(m).pending is job
    m._select_channel(1)
    job.set_exception(ValueError("old result"))
    drained = []
    GLib.idle_add(drained.append, True)
    _until(lambda: drained)
    assert not m._page["take_rows"] and not m._take_plots.widget.get_visible()


def _key(widget, key, state=0):
    keys = next(c for c in widget.observe_controllers()
                if isinstance(c, Gtk.EventControllerKey))
    return keys.emit("key-pressed", key, 0, Gdk.ModifierType(state))


def test_impulse_time_is_shared_only_in_the_list(ready):
    m = ready
    history._record(m, 1, _block())
    history._record(m, 2, _block(rate=44100))
    before = deepcopy(m.parent.store.get("b"))
    m._take_plots.view.set_active(1)
    first, second = _row(m), _row(m, 1)
    assert first.area.get_focusable()
    assert not any(isinstance(c, Gtk.EventControllerScroll)
                   for c in first.area.observe_controllers())
    assert not _key(first.area, Gdk.KEY_Right, Gdk.ModifierType.CONTROL_MASK)
    assert not _key(first.area, Gdk.KEY_plus)
    assert not _key(first.area, Gdk.KEY_Home)
    assert _key(first.area, Gdk.KEY_Right, Gdk.ModifierType.SHIFT_MASK)
    assert first.plot.index() == 960 + 10 and second.plot.index() == 882 + 9
    assert _key(first.area, Gdk.KEY_Left)
    assert second.plot.index() == 882 + 8

    a, b = ("take", "FL", 1), ("take", "FL", 2)
    m._open_big(a)
    m._open_big(b)
    win, area, detail = m._big[a]
    other = m._big[b][2]
    assert detail.strip.get_visible() and other.plot.index() == 882 + 8
    assert _key(area, Gdk.KEY_Right)
    assert detail.plot.index() == 960 + 10
    assert first.plot.index() == 960 + 9 and other.plot.index() == 882 + 8
    assert _key(first.area, Gdk.KEY_Escape)
    assert second.plot.index() is None and detail.plot.cursor.locked

    ctrl = detail.controls
    ctrl.zoom_in.emit("clicked")
    assert ctrl.span.get_selected() == impulse_view.CUSTOM
    lo, hi = ctrl.interval
    assert hi - lo == pytest.approx(.75)
    assert _key(detail.strip, Gdk.KEY_Right)
    assert ctrl.interval == pytest.approx((lo + .15, hi + .15))
    assert _key(detail.strip, Gdk.KEY_plus)
    assert detail.plot.hi - detail.plot.lo == pytest.approx(.375)
    interval = ctrl.interval
    ctrl.scale.set_active(1)
    m._refresh_big()
    assert (detail.plot.lo, detail.plot.hi) == interval
    assert detail.plot.log and detail.plot.index() == 970
    assert not other.plot.log and other.plot.span == 0
    ctrl.span.set_selected(3)
    assert ctrl.span.get_model().get_n_items() == 4 and ctrl.interval is None
    assert not ctrl.zoom_out.get_sensitive() and detail.plot.index() == 970
    assert _key(area, Gdk.KEY_minus)
    assert detail.plot.span == impulse_view.FULL
    assert m._on_big_key(None, Gdk.KEY_Escape, 0, 0, win, a)
    assert a in m._big and not detail.plot.cursor.locked
    assert m._on_big_key(None, Gdk.KEY_Escape, 0, 0, win, a)
    assert a not in m._big
    other.controls.view.set_active(0)
    assert not other.strip.get_visible() and not other.area.get_focusable()
    assert not _key(other.area, Gdk.KEY_Right)
    assert m.parent.store.get("b") == before


def _expanded_impulse(m):
    import cairo

    history._record(m, 1, _block())
    m._take_plots.view.set_active(1)
    key = ("take", "FL", 1)
    m._open_big(key)
    win, area, chart = m._big[key]
    assert win.get_focus() == area
    cr = cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 500, 200))
    chart.plot.draw(None, cr, 500, 200)
    return chart


def test_expanded_impulse_wheel_pans_and_shift_zooms_time(ready, monkeypatch):
    m = ready
    chart = _expanded_impulse(m)
    area = chart.area
    assert chart.plot.click(112, 100) and chart.plot.cursor.ms == 0.
    chart.plot.set_cursor(260, 100)

    def scroll(widget, dy, state=0):
        wheel = next(c for c in widget.observe_controllers()
                     if isinstance(c, Gtk.EventControllerScroll))
        monkeypatch.setattr(wheel, "get_current_event_state",
                            lambda: Gdk.ModifierType(state))
        return wheel.emit("scroll", 0., dy)

    for widget in (area, chart.strip):
        assert scroll(widget, 1)
        assert chart.controls.interval == pytest.approx((-.21875, 1.28125))
        assert scroll(widget, -1)
        assert chart.controls.interval == pytest.approx((-.25, 1.25))
        assert scroll(widget, -1, Gdk.ModifierType.SHIFT_MASK)
        # The detail follows the pointer at 0.5 ms, the strip the pin at 0.
        expected = (.125, .875) if widget == area else (-.125, .625)
        assert chart.controls.interval == pytest.approx(expected)
        assert scroll(widget, 1, Gdk.ModifierType.SHIFT_MASK)
        assert chart.controls.interval == pytest.approx((-.25, 1.25))
        assert chart.plot.cursor.locked and chart.plot.cursor.ms == 0.
        assert not scroll(widget, 1, Gdk.ModifierType.ALT_MASK)
    for _ in range(8):
        assert scroll(area, 1)
    assert chart.controls.interval == (0., 1.5)
    assert scroll(area, -.5)
    assert chart.controls.interval == (-.015625, 1.484375)
    assert _key(chart.strip, Gdk.KEY_Home)
    assert chart.controls.interval == (0., 1.5)
    assert not scroll(chart.strip, -1, Gdk.ModifierType.CONTROL_MASK)
    assert chart.plot.amplitude == 100
    chart.controls.scale.set_active(1)
    assert not scroll(area, -1, Gdk.ModifierType.CONTROL_MASK)
    assert scroll(area, -1, Gdk.ModifierType.SHIFT_MASK)
    assert chart.plot.hi - chart.plot.lo == pytest.approx(.75)
    chart.controls.span.set_selected(impulse_view.FULL)
    assert scroll(area, 1) and scroll(chart.strip, -1)
    assert chart.controls.interval is None and chart.plot.span == impulse_view.FULL
    assert _row(m).plot.span == 0
    chart.controls.view.set_active(0)
    assert not scroll(area, 1)


def test_expanded_impulse_drag_preserves_pin_and_click_toggles_it(ready):
    m = ready
    chart = _expanded_impulse(m)
    area = chart.area
    drag = next(c for c in area.observe_controllers() if isinstance(c, Gtk.GestureDrag))
    assert drag.get_button() == 1

    def press():
        drag.emit("drag-begin", 260., 100.)

    press()
    assert not chart.plot.cursor.locked
    drag.emit("drag-end", 1., 0.)
    assert chart.plot.cursor.locked and chart.plot.cursor.ms == .5
    press()
    drag.emit("drag-update", -37., 0.)
    drag.emit("drag-update", -74., 0.)
    # Absolute offset from the press, 74 of the trace's 444 pixels.
    assert chart.controls.interval == (0., 1.5)
    drag.emit("drag-end", 0., 0.)
    assert chart.controls.interval == (-.25, 1.25)
    assert chart.plot.cursor.locked and chart.plot.cursor.ms == .5
    assert _key(area, Gdk.KEY_Home)
    assert chart.controls.interval == (0., 1.5)
    assert chart.plot.cursor.ms == .5
    press()
    drag.emit("drag-end", 0., 0.)
    assert not chart.plot.cursor.locked
    press()
    drag.emit("drag-end", 9000., 0.)
    assert chart.controls.interval == (-20., -18.5)
    assert not chart.plot.cursor.locked and _row(m).plot.span == 0


def test_surface_scroll_pans_by_pixels_and_accumulates_zoom(ready, monkeypatch):
    chart = _expanded_impulse(ready)
    wheel = next(c for c in chart.area.observe_controllers()
                 if isinstance(c, Gtk.EventControllerScroll))
    monkeypatch.setattr(wheel, "get_unit", lambda: Gdk.ScrollUnit.SURFACE)
    state = Gdk.ModifierType(0)
    monkeypatch.setattr(wheel, "get_current_event_state", lambda: state)
    assert wheel.emit("scroll", 0., 74.)
    assert chart.controls.interval == (0., 1.5)
    state = Gdk.ModifierType.CONTROL_MASK
    assert wheel.emit("scroll", 0., -12.)
    wheel.emit("scroll-begin")
    assert wheel.emit("scroll", 0., -12.)
    assert chart.plot.amplitude == 100
    assert wheel.emit("scroll", 0., -12.)
    assert chart.plot.amplitude == 85 and chart.controls.interval == (0., 1.5)


def test_impulse_file_chooser_keeps_interval_and_pin(ready, monkeypatch, tmp_path):
    m = ready
    history._record(m, 1, _block(echo_ms=5))
    m._take_plots.view.set_active(1)
    key = ("take", "FL", 1)
    m._open_big(key)
    win, area, chart = m._big[key]
    chart.controls.zoom_in.emit("clicked")
    assert _key(area, Gdk.KEY_Right)
    image = curve_export.svg_bytes(chart.plot)
    path = tmp_path / "pinned.svg"

    def choose(dialog, parent, cancel, callback):
        assert parent == win and "_to_" in dialog.get_initial_name()
        chart.controls.zoom_out.emit("clicked")
        assert _key(area, Gdk.KEY_Escape)
        assert image != curve_export.svg_bytes(chart.plot)
        callback(dialog, None)

    monkeypatch.setattr(Gtk.FileDialog, "save", choose)
    monkeypatch.setattr(Gtk.FileDialog, "save_finish",
                        lambda *_: Gio.File.new_for_path(str(path)))
    m._save_canvas(key, chart.plot, "svg", win)
    assert path.read_bytes() == image


def test_amplitude_range_follows_rows_then_zooms_independently(ready, monkeypatch):
    from perdeviceeq.take_plots import AMPLITUDES, AMPLITUDE_STEPS

    m = ready
    history._record(m, 1, _block())
    history._record(m, 2, _block())
    before = deepcopy(m.parent.store.get("b"))
    rows = m._take_plots
    rows.view.set_active(1)
    rows.amplitude.set_selected(AMPLITUDES.index(2))
    assert _row(m).plot.amplitude == _row(m, 1).plot.amplitude == 2
    key = ("take", "FL", 1)
    m._open_big(key)
    _, area, chart = m._big[key]
    assert chart.plot.amplitude == 2
    chart.controls.zoom_in.emit("clicked")
    assert _key(area, Gdk.KEY_Right)
    plot, interval = chart.plot, chart.controls.interval
    wheel = next(c for c in area.observe_controllers()
                 if isinstance(c, Gtk.EventControllerScroll))
    monkeypatch.setattr(wheel, "get_current_event_state",
                        lambda: Gdk.ModifierType.CONTROL_MASK)
    assert wheel.emit("scroll", 0., -1.)
    assert chart.plot is plot and plot.amplitude == 1.7
    assert chart.controls.amplitude.get_selected_item().get_string() == "±1.7%"
    assert plot.index() == 961 and chart.controls.interval == interval
    assert _row(m).plot.amplitude == 2
    chart.controls.scale.set_active(1)
    assert not chart.controls.amplitude.get_parent().get_visible()
    assert not wheel.emit("scroll", 0., 1.)
    chart.controls.scale.set_active(0)
    assert chart.controls.amplitude.get_parent().get_visible()
    assert chart.plot.amplitude == 1.7
    for _ in AMPLITUDE_STEPS:
        assert wheel.emit("scroll", 0., -1.)
    assert chart.plot.amplitude == AMPLITUDES[-1]
    for _ in AMPLITUDE_STEPS:
        assert wheel.emit("scroll", 0., 1.)
    assert chart.plot.amplitude == 100
    assert chart.plot.index() == 961 and chart.controls.interval == interval
    assert m.parent.store.get("b") == before


def test_fine_amplitude_steps_keep_the_preset_menu_short(ready):
    from perdeviceeq.take_plots import AMPLITUDES, AMPLITUDE_STEPS

    chart = _expanded_impulse(ready)
    c = chart.controls
    menu = c.amplitude
    presets = [f"±{v:g}%" for v in AMPLITUDES]

    def labels():
        return [item.get_string() for item in menu.get_model()]

    for before, after in zip(AMPLITUDE_STEPS, AMPLITUDE_STEPS[1:]):
        assert 1 < before / after <= 1.25
        c.zoom_amplitude(-1)
        assert chart.plot.amplitude == after
        assert menu.get_selected_item().get_string() == f"±{after:g}%"
        assert len(labels()) == len(presets) + (after not in AMPLITUDES)
    for value in reversed(AMPLITUDE_STEPS[:-1]):
        c.zoom_amplitude(1)
        assert chart.plot.amplitude == value
    assert labels() == presets
    c.zoom_amplitude(-1)
    assert labels()[:3] == ["±100%", "±85%", "±50%"]
    menu.set_selected(labels().index("±2%"))
    assert chart.plot.amplitude == 2 and labels() == presets
    c.zoom_amplitude(-1)
    ready._open_big(("take", "FL", 1))
    assert chart.plot.amplitude == 100 and labels() == presets


def test_last_above_follows_each_take_and_survives_view_changes(ready):
    from perdeviceeq.take_plots import THRESHOLDS

    m = ready
    history._record(m, 1, _block(echo_ms=5))
    history._record(m, 2, _block(rate=44100, echo_ms=10))
    history._record(m, 3)
    before = deepcopy(m.parent.store.get("b"))
    rows = m._take_plots
    rows.view.set_active(1)
    assert _row(m).plot.last_index is None
    rows.threshold.set_selected(THRESHOLDS.index(5))
    assert _row(m).plot.last_ms == 5 and _row(m, 1).plot.last_ms == 10
    assert _row(m, 2).plot is None
    key = ("take", "FL", 1)
    m._open_big(key)
    _, area, chart = m._big[key]
    assert chart.plot.last_ms == 5 and chart.plot.hi < 5
    chart.controls.zoom_in.emit("clicked")
    assert _key(area, Gdk.KEY_Right)
    interval = chart.controls.interval
    chart.controls.scale.set_active(1)
    assert chart.plot.log and chart.plot.last_ms == 5
    chart.controls.threshold.set_selected(0)
    assert chart.plot.last_ms is None and _row(m).plot.last_ms == 5
    assert chart.plot.index() == 961 and chart.controls.interval == interval
    assert m.parent.store.get("b") == before
