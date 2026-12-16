"""Band selection belongs to one expanded view, even during asynchronous FFTs."""
from concurrent.futures import Future
import csv
import weakref

import pytest

pytest.importorskip("gi")
import test_canvas_history as history
from test_measure_header import _until
from test_decay import _block
from test_take_picker import _foreign, _open, _pick
from gi.repository import Gdk, GLib
from perdeviceeq import decay_view, graph_save, take_plots

win, rig, ready = history.win, history.rig, history.ready


def test_long_rise_applies_to_both_takes_on_expand(ready):
    m = ready
    for i in (1, 2):
        history._record(m, i, _block())
    controls = m._take_plots
    menu = controls.rise.get_model()
    assert [menu.get_string(i) for i in range(menu.get_n_items())] == [
        "0.25 ms", "1 ms", "2 ms", "4 ms", "8 ms", "16 ms", "20 ms"]
    assert menu.get_string(controls.rise.get_selected()) == "1 ms"
    controls.rise.set_selected(take_plots.RISES.index(20))
    controls.end.set_selected(take_plots.ENDS.index(20))
    controls.view.set_active(2)
    chart = _open(m)
    _pick(chart.selector.compare, "FL · Take 2")
    _until(lambda: chart.pending is None)
    assert chart.plot.rise_ms == 20 and len(chart.plot.series) == 2
    for times, _, db, *_ in chart.plot.series:
        # A unit impulse has half weight halfway through the half-Hann.
        assert db[times == 10, 0].item() == pytest.approx(-6.02, abs=.01)
        assert db[times == 20, 0].item() == -240.


def test_decay_pair_shares_time_and_band_but_keeps_both_clocks(ready, monkeypatch):
    m = ready
    history._record(m, 1, _block(noise=1.e-5))
    _foreign(m)
    chart = _open(m)
    s, c = chart.selector, chart.controls
    _pick(s.compare, "FR · Take 1", "other")
    c.view.set_active(2)
    _until(lambda: chart.pending is None)
    assert isinstance(chart.plot, decay_view.Detail)
    assert not c.slice_row.get_visible() and s.pair.get_visible()
    data = chart.data
    assert data[0][0][1] != data[1][0][1]
    c.style.set_active(1)
    assert c.slice_row.get_visible()
    c.slice.set_value(8)
    assert chart.plot.slice_index == 8 and c.selection.ms == 1
    assert c.slice_time.get_text() == "1 ms"
    for key in [Gdk.KEY_Up, Gdk.KEY_Right]:
        assert take_plots._decay_key(None, key, 0, 0, weakref.ref(chart))
    assert c.slice.get_value() == 9
    assert c.selection.locked and c.selection.hz > 1000
    before = chart.plot.csv_bytes()
    c.depth.set_selected(0)
    assert chart.data is data and before == chart.plot.csv_bytes()
    samples = list(csv.DictReader(before.decode().splitlines()))
    assert {r["series"] for r in samples} == {"A", "B"}
    assert any(r["estimated_noise_db_re_t0"] for r in samples if r["series"] == "A")

    saved = []
    monkeypatch.setattr(graph_save, "save", lambda parent, plot, *args: saved.append(plot))
    key = "take", "FL", 1
    window = m._big[key][0]
    m._save_canvas(key, chart.plot, "png", window)
    c.slice.set_value(2)
    assert saved[0].slice_index == 9
    assert m._on_big_key(None, Gdk.KEY_Escape, 0, 0, window, key)
    assert not c.selection.locked and key in m._big
    c.style.set_active(0)
    assert chart.plot.slice_index == 2 and not c.slice_row.get_visible()
    _pick(s.compare, "Off")
    _until(lambda: chart.pending is None)
    assert len(chart.plot.series) == 1 and chart.plot.selection.hz > 1000
    assert m._take_plots.mode == "response"


def test_replacing_comparison_invalidates_running_fft(ready, monkeypatch):
    m = ready
    history._record(m, 1, _block())
    history._record(m, 2, _block(noise=1.e-6))
    chart = _open(m)
    jobs = []

    def queue(fn, *args):
        job = Future()
        job.set_running_or_notify_cancel()
        jobs.append((job, fn, args))
        return job

    monkeypatch.setattr(m._decay_worker, "submit", queue)
    chart.controls.view.set_active(2)
    _pick(chart.selector.compare, "FL · Take 2")
    first, second = jobs
    second[0].set_result(second[1](*second[2]))
    _until(lambda: chart.pending is None)
    assert len(chart.plot.series) == 2
    latest = chart.plot
    first[0].set_result(None)
    done = []
    GLib.idle_add(done.append, True)
    _until(lambda: done)
    assert chart.plot is latest
    chart.selector.sweep = {"fs": 44100}
    chart.refresh()
    assert chart.plot is None and not chart.actions.is_sensitive()
    assert "Comparison" in chart.message.get_text()
