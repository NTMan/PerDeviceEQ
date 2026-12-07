"""The capture column a run listens on stays put until the run ends,
and so does the microphone.

A take reads the calibration of its column when it ends, so the column
taken back with the x on the microphone card mid-take left the take
stored with none; a ladder writes its answer to the column it walked,
and that one could be taken back under it too. Pointing a capsule at
the run's target moved its input while its sweep was being captured.
And a microphone picked mid-take moved the card's input to the jack
it names and built a new session under the capture: in the real
window over the test shims, "Measurement failed: expected str, bytes
or os.PathLike object, not NoneType", nothing stored.

Real MeasureWindow methods over a stub self; they need gi
(measure_window imports GTK at the top), so a GTK-less sandbox skips
and CI with xvfb judges.
"""

import types

import pytest

gi = pytest.importorskip("gi")
try:
    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
except ValueError as e:      # gi without the typelibs
    pytest.skip(str(e), allow_module_level=True)

from gi.repository import Gtk  # noqa: E402

from perdeviceeq import measure_window as mw  # noqa: E402

M = mw.MeasureWindow


def _real(w, *names):
    """The real methods, looked up at the call: a window from before
    this change lacks some of them, and it should fail on what it
    does, not on being built."""
    for name in names:
        setattr(w, name, (lambda n: lambda *a: getattr(M, n)(w, *a))(name))


def _strip_window(run_target=None, run_col=None, mic_col=0):
    """Two declared capture columns, IN 1 and IN 2; FL and FR."""
    w = types.SimpleNamespace(
        mic_cols=[0, 1], mic_col=mic_col, mic_ch=2,
        ch_keys=["FL", "FR"], _meter_bars={},
        _run_target=run_target, _run_col=run_col)
    w._mic_labels = lambda: ["IN 1", "IN 2"]
    w._takes_of_col = lambda c: []
    w._meter_fraction = lambda c: 0.0
    w._on_col_pick = lambda key: None
    w._undeclare_col = lambda col: None
    _real(w, "_label_of_col", "_col_add_popover", "_make_chan_popup",
          "_measuring", "_listening", "_dress_col_buttons")
    return w


def _walk(widget):
    yield widget
    child = widget.get_first_child()
    while child is not None:
        yield from _walk(child)
        child = child.get_next_sibling()


def _strip_x(row):
    return next(b for b in _walk(row) if isinstance(b, Gtk.Button)
                and b.get_icon_name() == "window-close-symbolic")


def _popover_targets(row):
    add = next(b for b in _walk(row) if isinstance(b, Gtk.MenuButton)
               and b.get_icon_name() == "tab-new-symbolic")
    return [b.get_label() for b in _walk(add.get_popover())
            if isinstance(b, Gtk.MenuButton)]


def test_the_x_is_dead_on_the_column_a_run_listens_on():
    row = M._build_col_row(_strip_window(run_target="FL", run_col=0))
    x = _strip_x(row)
    assert not x.get_sensitive(), (
        "the x stayed live on the column the run listens on")
    assert x.get_tooltip_text() == "A run is listening on this capture channel"


def test_the_x_takes_another_column_back_during_a_run():
    row = M._build_col_row(_strip_window(run_target="FL", run_col=0,
                                         mic_col=1))
    assert _strip_x(row).get_sensitive()


def test_the_x_is_live_between_runs():
    row = M._build_col_row(_strip_window())
    x = _strip_x(row)
    assert x.get_sensitive()
    assert x.get_tooltip_text().startswith("Take this capture channel back")


def test_a_capsule_cannot_be_pointed_at_the_target_being_measured():
    row = M._build_col_row(_strip_window(run_target="FL", run_col=0))
    offered = _popover_targets(row)
    assert "FL" not in offered, (
        "the add offered to point a capsule at FL during its sweep")
    assert offered == ["FR"]


def test_capture_menu_tracks_profile_targets():
    w = _strip_window()
    row = M._build_col_row(w)
    assert _popover_targets(row) == ["FL", "FR"]
    w.ch_keys.clear()
    w._dress_col_buttons()
    assert not w._col_add.get_sensitive()
    w.ch_keys.append("FC")
    w._dress_col_buttons()
    assert w._col_add.get_sensitive()
    assert _popover_targets(row) == ["FC"]


def test_the_column_a_run_listens_on_is_not_taken_back():
    w = types.SimpleNamespace(mic_cols=[0, 1], mic_col=0, cal={0: "c"},
                              _run_col=0)
    for name in ("_persist_mic", "_recompute_mic", "_rebuild_map_slots",
                 "_sync_level_fader", "_update_pult"):
        setattr(w, name, lambda *a, **k: None)
    _real(w, "_listening")
    M._undeclare_col(w, 0)
    assert w.mic_cols == [0, 1], (
        "the column was taken back while the run listened on it")
    assert w.cal == {0: "c"}


class _Row:
    def __init__(self):
        self.live = None

    def set_sensitive(self, on):
        self.live = on

    def set_tooltip_text(self, text):
        pass


def test_the_microphone_list_rests_during_a_run():
    w = types.SimpleNamespace(
        _busy=True, sources=[{"name": "m62-in1"}], source_dd=_Row(),
        mic_picker=types.SimpleNamespace(
            core=types.SimpleNamespace(node="m62-in1")))
    w._refresh_gain = lambda: None
    M._lock_baked_rows(w)
    assert w.source_dd.live is False, (
        "the microphone list stayed live during a run")
    w._busy = False
    M._lock_baked_rows(w)
    assert w.source_dd.live is True


def test_a_microphone_pick_during_a_run_is_vetoed():
    adopted = []
    w = types.SimpleNamespace(_busy=True, _mic_gone=False)
    w._apply_entry_route = lambda: adopted.append("route")
    w._adopt_selected_source = lambda chosen=False: adopted.append("new")
    w._update_pult = lambda: None
    assert M._on_mic_pick(w, "m62-in2", "M62 IN 2") is False
    assert adopted == [], (
        "the pick reached the card and the session: %r" % adopted)


class _NoThread:
    def __init__(self, target=None, args=(), daemon=None):
        pass

    def start(self):
        pass


def test_a_ladder_holds_its_column_from_the_press_to_the_end(
        monkeypatch):
    """The strip is redressed when the row goes dead at the press and
    live again at the end, so the column has to be set before the
    first and cleared before the second."""
    monkeypatch.setattr(mw.threading, "Thread", _NoThread)
    seen = []
    w = types.SimpleNamespace(_busy=False, mic_col=1, _run_col=None,
                              _stop_asked=False)
    w._selected_source = lambda: {"id": 41}
    w._set_row_sensitive = lambda on: seen.append((on, w._run_col))
    w._knee_worker = lambda src: None
    for name in ("_update_pult", "_say", "_error"):
        setattr(w, name, lambda *a: None)
    M._on_knee(w, None)
    assert w._busy
    w._gain_back = lambda src, col: None
    M._knee_done(w, {"error": RuntimeError("no capture"), "verdict": None,
                     "walk": None, "src": {"id": 41}, "col": 1})
    assert seen == [(False, 1), (True, None)], (
        "the strip was redressed with %r" % seen)


def test_a_take_holds_its_column_from_the_press_to_the_end(monkeypatch):
    monkeypatch.setattr(mw.threading, "Thread", _NoThread)
    monkeypatch.setattr(mw.pw_backend, "live_device_key", lambda node: node)
    seen = []
    w = types.SimpleNamespace(
        ch_keys=["FL", "FR"], _mapped_targets={"FL": "FL", "FR": "AUX6"},
        _play_map=lambda: {"FR": "AUX6"}, sink_node="sink", _sweep_device="sink",
        _busy=False, _loud_ack=True,
        _rebuild_ack=False, vol_spin=types.SimpleNamespace(
            get_value=lambda: 30), gain_spin=types.SimpleNamespace(
            get_value=lambda: 10),
        mic_of={1: 1}, _sink_gone=False, _mic_gone=False,
        _run_target=None, _run_col=None)
    w._map_rungs = lambda: []
    w._measure_worker = lambda ch: None
    w._ensure_session = lambda *a, **k: True
    w._arm_walk = lambda level_only: None
    w._set_row_sensitive = lambda on: seen.append((on, w._run_col))
    for name in ("_update_pult", "_say", "_error", "_ladder_repaint",
                 "_refresh_all"):
        setattr(w, name, lambda *a: None)
    M._start_measure(w, 1)
    assert w._run_output == "AUX6"
    M._measure_done(w, 1, {"error": mw.sweep_io.MeasureCancelled(),
                           "word": None})
    assert w._run_output is None
    assert seen == [(False, 1), (True, None)], (
        "the strip was redressed with %r" % seen)
