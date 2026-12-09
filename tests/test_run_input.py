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

from perdeviceeq import measure_window as mw  # noqa: E402

M = mw.MeasureWindow


def _real(w, *names):
    """The real methods, looked up at the call: a window from before
    this change lacks some of them, and it should fail on what it
    does, not on being built."""
    for name in names:
        setattr(w, name, (lambda n: lambda *a: getattr(M, n)(w, *a))(name))


def _strip_window(run_target=None, run_col=None, mic_col=0):
    w = types.SimpleNamespace(
        mic_cols=[0, 1], mic_col=mic_col, mic_ch=2, _mic_gone=False,
        ch_keys=["FL", "FR"], mic_of={0: 0},
        _run_target=run_target, _run_col=run_col, _busy=run_col is not None)
    w._mic_labels = lambda: ["IN 1", "IN 2"]
    w._meter_fraction = lambda c: 0.0
    _real(w, "_measuring", "_listening", "_can_toggle_input", "_takes_of_col")
    w.mic_inputs = mw.MicInputs(w)
    w.mic_inputs.sync()
    return w


def test_recording_freezes_the_capture_card():
    row = _strip_window("FL", 0).mic_inputs
    assert not row.checks[0].get_sensitive()
    assert not row.checks[1].get_sensitive()
    assert not row.remove_buttons["FL"].get_sensitive()
    assert set(row.assign_buttons) == {"FR"}
    row.checks[0].set_active(False)
    assert row.checks[0].get_active()


def test_recording_cannot_move_to_another_input():
    row = _strip_window("FL", 0, mic_col=1).mic_inputs
    assert set(row.assign_buttons) == {"FR"}
    assert not row.checks[1].get_sensitive()


def test_a_second_input_cannot_break_implicit_capture_mid_run():
    w = _strip_window("FL", 0)
    w.mic_cols = [0]
    w.mic_inputs.sync()
    assert not w.mic_inputs.checks[1].get_sensitive()
    w._run_col = w._run_target = None
    w._busy = False
    w.mic_inputs.refresh_actions()
    assert w.mic_inputs.checks[1].get_sensitive()


def test_gain_search_keeps_the_editor_on_its_input():
    row = _strip_window(run_col=0).mic_inputs
    assert not row.captures.get_sensitive()
    assert not row.tabs.widget("IN 2").get_sensitive()
    assert not any(b.get_sensitive() for b in row.checks.values())


def test_an_obsolete_assignment_button_cannot_move_a_target():
    w = _strip_window()
    row = w.mic_inputs
    old = row.assign_buttons["FR"]
    w.mic_col = 1
    row.sync()
    moves = []
    w._point_col = lambda *args: moves.append(args)
    old.emit("clicked")
    assert not moves
    row.assign_buttons["FR"].emit("clicked")
    assert moves == [(1, ["FR"])]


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
    w._input_jobs = mw._InputJobs()
    w._set_row_sensitive = lambda on: seen.append((on, w._run_col))
    w._knee_worker = lambda src: None
    for name in ("_update_pult", "_say", "_error"):
        setattr(w, name, lambda *a: None)
    M._on_knee(w, None)
    assert w._busy
    w._finish_knee = M._finish_knee.__get__(w)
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
        mic_col=0, ch_keys=["FL", "FR"], _mapped_targets={"FL": "FL", "FR": "AUX6"},
        _play_map=lambda: {"FR": "AUX6"}, sink_node="sink", _sweep_device="sink",
        _limit_device="sink",
        _limit_percent=35, _limit_readback=(),
        _busy=False, _loud_ack=True,
        _rebuild_ack=False, vol_spin=types.SimpleNamespace(
            get_value=lambda: 30), gain_spin=types.SimpleNamespace(
            get_value=lambda: 10),
        mic_of={1: 1}, _sink_gone=False, _mic_gone=False,
        _run_target=None, _run_col=None)
    w._map_rungs = lambda: []
    w._measure_worker = lambda: None
    w._selected_source = lambda: {}
    w.cal = {}
    w._source_info = lambda: {}
    w._input_gain_for_run = lambda: 0.1
    w._ensure_session = lambda *a, **k: True
    w._arm_walk = lambda level_only: None
    w._input_jobs = mw._InputJobs()
    w._set_row_sensitive = lambda on: seen.append((on, w._run_col))
    for name in ("_update_pult", "_say", "_error", "_ladder_repaint",
                 "_refresh_all"):
        setattr(w, name, lambda *a: None)
    M._start_measure(w, 1)
    assert w._run_output == "AUX6"
    M._measure_done(w, {"error": mw.sweep_io.MeasureCancelled(),
                           "word": None})
    assert w._run_output is None
    assert seen == [(False, 1), (True, None)], (
        "the strip was redressed with %r" % seen)
