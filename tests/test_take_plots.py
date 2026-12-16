"""Measure controls over accepted takes with and without saved impulses."""
import csv
from copy import deepcopy
import weakref

import pytest

pytest.importorskip("gi")
import test_canvas_history as history
from test_measure_header import _until
from test_decay import _block
from gi.repository import Gio, GLib, Gtk
from perdeviceeq import curve_view, decay_view, impulse_view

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
