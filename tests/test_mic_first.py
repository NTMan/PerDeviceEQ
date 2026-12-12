"""Exercise the microphone card with a synthetic multichannel source."""
import pytest

pytest.importorskip("gi")
import test_profile_history as history
from perdeviceeq import measure_prefs  # noqa: E402


win = history.win


@pytest.fixture
def rig(win, tmp_path, monkeypatch):
    for key in ("MIC_PROFILES_FILE", "MEASURE_STATE_FILE"):
        monkeypatch.setattr(measure_prefs, key, str(tmp_path / key))
    w = win
    history._enable_measure(w)
    w._pw.sources = [dict(id=42, name="mic", desc="M62",
                          channels=["AUX0", "AUX1", "AUX2"], final=True,
                          gain=(0.1, "hardware"), gains=[0.1, 0.3, 0.4],
                          routes=[dict(active=True, name="in", hw_volume=True,
                                       volume_base=0.2)])]
    w.store.save_user({"id": "b", "name": "Empty", "ch_keys": [], "channels": {}})
    w._edit_profile(w.store.get("b"))
    m = w._measure_win
    monkeypatch.setattr(m, "_sync_inmeter", lambda: None)
    m.mic_picker.select(m.sources[0]["name"], "M62")
    m._adopt_selected_source(chosen=True)
    try:
        yield m
    finally:
        if w._measure_win is m:
            history._close_measure(m)


def test_inputs_before_targets_and_live_meters(rig):
    m = rig
    row = m.mic_inputs
    assert not m.ch_keys and not m.mic_cols and not m.cal_rows
    assert not m._record_link.get_visible()
    row.inputs.popup()
    row.checks[0].set_active(True)
    assert row is m.mic_inputs and row.inputs.get_popover().get_visible()
    assert not row.captures.get_visible()
    row.checks[1].set_active(True)
    assert row.inputs.get_popover().get_visible()
    assert row.tabs.keys == ["AUX0", "AUX1"] and not row.assign.get_sensitive()
    m._meter_shown = {0: -12, 1: -30, 2: -6}
    m._paint_meters()
    assert row.bars[2].get_value() == pytest.approx(0.9)
    assert row.tabs.meter("AUX0").get_value() == row.bars[0].get_value() == 0.8
    row.inputs.popdown()
    m._add_pair("FL")
    assert not m.mic_of and row.assign.get_sensitive()
    m._record_link.emit("clicked")
    assert row.assign.get_popover().get_visible()
    row.assign_buttons["FL"].emit("clicked")
    assert m.mic_of == {0: 1}
    row.checks[1].set_active(False)
    assert m.mic_of == {0: 0}
    row.checks[0].set_active(False)
    assert not m.cal_rows and not m.mic_of and not m.play_btn.get_sensitive()


def test_record_via_is_independent_of_the_edited_input(rig):
    m = rig
    row = m.mic_inputs
    m._add_pair("FL")
    m._add_pair("FR")
    row.checks[0].set_active(True)
    assert m.mic_of == {0: 0, 1: 0}
    row.checks[1].set_active(True)
    assert m.mic_of == {}
    row.assign_buttons["FR"].emit("clicked")
    row.tabs.widget("AUX0").set_active(True)
    row.assign_buttons["FL"].emit("clicked")
    assert m.mic_of == {0: 0, 1: 1}
    assert m.gain_spin.get_value() == 10 and m.cal_cols == [0]
    m._select_channel(1)
    assert m._record_input.get_text() == "AUX1"
    assert m.mic_col == 0 and m.cal_cols == [0]
    via = m._mapped_targets.copy()
    m._record_link.emit("clicked")
    assert m.mic_col == 1 and m.cal_cols == [1] and m.gain_spin.get_value() == 30
    assert row.tabs.selected == "AUX1"
    row.assign_buttons["FL"].emit("clicked")
    assert m.mic_of == {0: 1, 1: 1}
    row.remove_buttons["FR"].emit("clicked")
    assert m.mic_of == {0: 1} and not m.play_btn.get_sensitive()
    assert m.ch_keys == ["FL", "FR"] and m._mapped_targets == via
    assert m._record_input.get_text() == "Assign input…"


def test_disabling_an_input_keeps_rig_settings_across_reload(rig, tmp_path):
    m = rig
    m._add_pair("FL")
    m._point_col(0, ["FL", "FC"])
    m._point_col(1, ["FR"])
    path = str(tmp_path / "left.txt")
    m.cal[0] = path
    m._knee[(m.sources[0]["name"], "in", 0)] = {"gain": 0.2, "kind": "input"}
    m.mic_inputs.checks[0].set_active(False)
    m.mic_store = measure_prefs.MicProfileStore()
    m._adopt_selected_source()
    assert m.mic_cols == [1] and m.mic_of == {0: 1}
    assert not m.mic_inputs.checks[0].get_active()
    m.mic_inputs.checks[0].set_active(True)
    assert m.cal[0] == path and m.mic_of == {0: 0}
    assert m._stored_takes() == {"FL": 0, "FC": 0, "FR": 1}
    pid = m.mic_store.match(m.sources[0]["name"])["id"]
    assert m.mic_store.knee_for(pid, 0)["gain"] == 0.2
    m.mic_inputs.checks[0].set_active(False)
    m.mic_inputs.checks[2].set_active(True)
    m.mic_inputs.assign_buttons["FL"].emit("clicked")
    m.mic_inputs.checks[0].set_active(True)
    assert m._stored_takes() == {"FL": 2, "FC": 0, "FR": 1}


def test_unplug_and_reconnect_rejects_stale_input_edits(rig):
    m = rig
    m._add_pair("FL")
    old = m.mic_inputs
    old.checks[0].set_active(True)
    sources = m._pw.sources
    m._pw.sources = []
    m._on_pw_state(m._pw)
    assert not old.is_sensitive() and not m._record_link.get_sensitive()
    sources[0]["id"] += 1
    m._pw.sources = sources
    m._on_pw_state(m._pw)
    assert m.mic_inputs is not old and m.mic_inputs.is_sensitive()
    old.checks[1].set_active(True)
    assert m.mic_cols == [0] and m.mic_of == {0: 0}


def test_reopening_measure_restores_only_enabled_inputs(rig, monkeypatch):
    m = rig
    m._add_pair("FL")
    m._point_col(0, ["FL"])
    m._point_col(1, ["FR"])
    m.mic_inputs.checks[0].set_active(False)
    w = m.parent
    history._close_measure(m)
    monkeypatch.setattr(type(m), "_sync_inmeter", lambda self: None)
    w._edit_profile(w.store.get("b"))
    other = w._measure_win
    try:
        assert other.mic_cols == [1] and other.mic_of == {0: 1}
        assert other._record_input.get_text() == "AUX1"
        other.mic_inputs.checks[0].set_active(True)
        assert other._record_input.get_text() == "AUX0"
    finally:
        history._close_measure(other)


def test_repeated_channel_names_keep_distinct_meters_and_tabs(rig):
    m = rig
    m.sources[0]["channels"] = ["UNK", "UNK", "AUX2"]
    m._adopt_selected_source()
    row = m.mic_inputs
    row.checks[0].set_active(True)
    row.checks[1].set_active(True)
    first, second = row.tabs.keys
    assert first != second
    m._meter_shown = {0: -30, 1: -12}
    m._paint_meters()
    assert row.tabs.meter(first).get_value() == 0.5
    assert row.tabs.meter(second).get_value() == 0.8
    row.tabs.widget(first).set_active(True)
    assert m.mic_col == 0


def test_undo_first_pick_keeps_the_pairs_level(rig):
    m, w = rig, rig.parent
    src = m._source_name()
    m.memory.remember(m.sink_node, source=src, volume=0.23)
    history._tips(w, "Change Measurement Mic")
    m.activate_action("measure.undo", None)
    history._tips(w, None, "Change Measurement Mic")
    assert m.mic_picker.core.node is None and not m.mic_inputs
    assert m._source_btn.get_label() == "Not chosen"
    assert not m.play_btn.get_sensitive() and not m._mic_gone
    memory = measure_prefs.MeasureMemory()
    assert memory.mic_for("one") is None
    assert memory.volume_for("one", src) == .23
    m.activate_action("measure.redo", None)
    assert m._source_name() == src and m.vol_spin.get_value() == 23
    assert w.current_pid == "a"
    w._undo()
    history._close_measure(m)
    assert measure_prefs.MeasureMemory().mic_for("one") is None
    w._redo()
    assert measure_prefs.MeasureMemory().mic_for("one") is not None


def test_input_history_tracks_explicit_assignments_not_the_open_tab(rig):
    m, w = rig, rig.parent
    m._add_pair("FL")
    m._add_pair("FR")
    row = m.mic_inputs
    row.checks[0].set_active(True)
    assert m.mic_of == {0: 0, 1: 0}
    row.checks[1].set_active(True)
    history._tips(w, "Enable Input AUX1")
    assert m.mic_of == {}
    row.assign_buttons["FR"].emit("clicked")
    row.tabs.widget("AUX0").set_active(True)
    history._tips(w, "Assign Input to FR")
    row.assign_buttons["FR"].emit("clicked")
    m._select_channel(1)
    assert m._record_input.get_text() == "AUX0"
    w._undo()
    assert m.mic_of == {1: 1} and m.mic_col == 0
    assert m._record_input.get_text() == "AUX1"
    w._undo()
    assert not m.mic_of and not m.play_btn.get_sensitive()
    w._undo()
    assert m.mic_of == {0: 0, 1: 0} and not row.checks[1].get_active()
    w._redo()
    w._redo()
    row.tabs.widget("AUX1").set_active(True)
    m._point_col(1, ["FR"])  # same assignment preserves Redo
    w._redo()
    assert m.mic_of == {1: 0}
    row.tabs.widget("AUX0").set_active(True)
    row.remove_buttons["FR"].emit("clicked")
    assert not m.mic_of
    w._undo()
    assert m.mic_of == {1: 0}
    row.checks[0].set_active(False)
    history._tips(w, "Disable Input AUX0")
    assert m.mic_of == {0: 1, 1: 1}
    w._undo()
    assert m.mic_of == {1: 0} and row.checks[0].get_active()
    assert m.ch_keys == ["FL", "FR"] and w.current_pid == "a"


def test_replay_disconnected_mic_and_return_to_its_exact_jack(rig):
    m, w = rig, rig.parent
    original = m._source_name()
    m._point_col(0, ["FL", "FC"])
    m._point_col(1, ["FR"])
    source = m._pw.sources[0]
    other = dict(source, routes=[dict(source["routes"][0], name="line")])
    m._pw.sources = [other]
    m._on_pw_state(m._pw)
    assert m._mic_gone and m._selected_source() is None
    key = m.sources[0]["name"]
    assert key != original
    m._source_btn.activate_action("picker.pick", history.GLib.Variant("s", key))
    assert m._source_name() == key and not m.mic_cols
    w._undo()
    assert m.mic_picker.core.node == original and m._mic_gone
    assert not m.play_btn.get_sensitive() and not m.mic_inputs
    w._undo()
    m._pw.sources = [dict(source, id=77)]
    m._on_pw_state(m._pw)
    assert m.mic_cols == [0] and not m._mic_gone
    w._redo()
    assert m._stored_takes() == {"FL": 0, "FC": 0, "FR": 1}
    assert m.mic_store.match(key)["columns"] == {}
    w._redo()
    assert m._mic_gone and m.mic_picker.core.node == key


def test_calibration_and_assignments_from_main_after_close(rig, tmp_path):
    m, w = rig, rig.parent
    key = m._source_name()
    m._point_col(0, ["FL", "FC"])
    m._point_col(1, ["FR"])
    path = tmp_path / "L_123456.txt"
    path.write_text("20 1\n1000 0\n20000 -1\n")
    m._set_input_cal(1, str(path))
    m.cal_clears[1].emit("clicked")
    history._tips(w, "Remove Microphone Calibration (AUX1)")
    w._undo()
    assert m.cal == {1: str(path)} and m.cal_clears[1].get_visible()
    m.mic_inputs.tabs.widget("AUX0").set_active(True)
    m._point_col(0, ["FR"])
    history._close_measure(m)

    def saved():
        return measure_prefs.MicProfileStore().match(key)

    assert saved()["serial"] == "123456"
    w._undo()
    assert saved()["columns"]["1"]["takes"] == ["FR"]
    w._undo()
    assert saved()["cal"] == {} and saved()["serial"] == ""
    assert saved()["columns"]["0"]["takes"] == ["FC", "FL"]
    w._redo()
    assert saved()["cal"] == {"1": str(path)} and w.current_pid == "a"
    assert w.store.binding_for("one") == "a"


def test_one_step_for_a_sweep_level_drag_and_back_to_no_level(rig):
    m, w = rig, rig.parent
    src = m._source_name()
    scale = m.vol_spin
    scale.set_state_flags(history.Gtk.StateFlags.ACTIVE, False)
    for value in (17, 26, 34):
        scale.set_value(value)
    history._tips(w, "Change Sweep Level")
    scale.unset_state_flags(history.Gtk.StateFlags.ACTIVE)
    history._tips(w, "Change Sweep Level")
    assert m.memory.volume_for("one", src) == .34
    m.memory.remember("one", source="other", volume=.17)
    w._undo()
    history._tips(w, "Change Measurement Mic", "Change Sweep Level")
    assert scale.get_value() == 0 and m.memory.volume_for("one", src) is None
    assert m.memory.volume_for("one", "other") == .17
    w._redo()
    assert scale.get_value() == 34
    history._close_measure(m)
    w._undo()
    assert measure_prefs.MeasureMemory().volume_for("one", src) is None


def test_one_gain_drag_restores_the_original_input_even_on_another_tab(rig, monkeypatch):
    m, w = rig, rig.parent
    writes = _track_writes(monkeypatch)
    _route_beat(m, [.1, .3, .4])
    m._point_col(0, [])
    m._point_col(1, [])
    scale = m.gain_spin
    scale.set_state_flags(history.Gtk.StateFlags.ACTIVE, False)
    for value in (24, 16, 0):
        scale.set_value(value)
    label = "Change Input Gain (AUX1)"
    history._tips(w, label)
    scale.unset_state_flags(history.Gtk.StateFlags.ACTIVE)
    m._on_col_pick(0)
    writes.clear()
    w._undo()
    history._tips(w, "Enable Input AUX1", label)
    assert m.mic_col == 0 and scale.get_value() == 10
    assert writes == [[.1, .3, .4]]
    w._redo()
    assert writes[-1] == [.1, 0., .4]
    m._on_col_pick(1)
    assert scale.get_value() == 0
    source = m._selected_source()["name"]
    history._close_measure(m)
    writes.clear()
    w._undo()
    assert measure_prefs.MeasureMemory().input_fader(source, 1) == 30
    w._redo()
    assert measure_prefs.MeasureMemory().input_fader(source, 1) == 0
    assert not writes


def test_gain_drag_back_to_start_keeps_redo_and_undo_can_end_a_drag(rig, monkeypatch):
    m, w = rig, rig.parent
    _track_writes(monkeypatch)
    _route_beat(m, [.1, .3, .4])
    m._point_col(0, [])
    scale = m.gain_spin
    scale.set_value(19)
    w._undo()
    assert scale.get_value() == 10
    scale.set_state_flags(history.Gtk.StateFlags.ACTIVE, False)
    scale.set_value(15)
    scale.set_value(10)
    scale.unset_state_flags(history.Gtk.StateFlags.ACTIVE)
    history._tips(w, "Enable Input AUX0", "Change Input Gain (AUX0)")
    scale.set_state_flags(history.Gtk.StateFlags.ACTIVE, False)
    scale.set_value(11)
    scale.set_value(12)
    w._undo()
    scale.unset_state_flags(history.Gtk.StateFlags.ACTIVE)
    assert scale.get_value() == 10
    w._redo()
    assert scale.get_value() == 12


def test_undo_sensitivity_restores_gain_and_verdict_in_one_step(rig, monkeypatch):
    from test_ladder_end import _verdict
    m, w = rig, rig.parent
    writes = _track_writes(monkeypatch)
    _route_beat(m, [.1, .3, .4])
    m._point_col(0, [])
    src = m._selected_source()
    m.gain_spin.set_value(12)
    history._tips(w, "Change Input Gain (AUX0)")
    m._stop_asked = False
    m._knee_done(dict(src=src, col=0, verdict=_verdict(-20), error=None))
    history._tips(w, "Measure Input Sensitivity")
    key = m._knee_key()
    auto = m.gain_spin.get_value()
    assert key in m._knee and auto != 12
    writes.clear()
    w._undo()
    history._tips(w, "Change Input Gain (AUX0)", "Measure Input Sensitivity")
    assert key not in m._knee and m.gain_spin.get_value() == 12
    assert writes == [[.12, .3, .4]]
    w._redo()
    assert key in m._knee and m.gain_spin.get_value() == auto
    assert writes[-1] == [auto / 100, .3, .4]
    m.gain_spin.set_value(21)
    w._undo()
    assert key in m._knee and m.gain_spin.get_value() == auto
    w._undo()
    history._close_measure(m)
    assert measure_prefs.MeasureMemory().input_fader(src["name"], 0) == 12
    assert "knee" not in measure_prefs.MicProfileStore().match(src["name"])["columns"]["0"]
    writes.clear()
    w._redo()
    assert measure_prefs.MeasureMemory().input_fader(src["name"], 0) == auto
    assert "knee" in measure_prefs.MicProfileStore().match(src["name"])["columns"]["0"]
    assert not writes


def test_same_sensitivity_verdict_can_still_move_the_fader(rig, monkeypatch):
    from test_ladder_end import _verdict
    m, w = rig, rig.parent
    _track_writes(monkeypatch)
    m._point_col(0, [])
    out = dict(src=m._selected_source(), col=0, verdict=_verdict(-20), error=None)
    m._knee_done(out)
    auto = m.gain_spin.get_value()
    m.gain_spin.set_value(13)
    m._knee_done(out)
    history._tips(w, "Measure Input Sensitivity")
    w._undo()
    assert m.gain_spin.get_value() == 13 and m._knee_key() in m._knee
    w._redo()
    assert m.gain_spin.get_value() == auto


@pytest.mark.parametrize("ending, message", [
    ("in band", "Gain left where it was"),
    ("moved", "Gain set to"),
    ("stopped", "Stopped."),
    ("unusable", "No working gain found"),
    ("error", "Could not walk the gain"),
])
def test_sensitivity_result_replaces_the_spinner(rig, monkeypatch, ending, message):
    from perdeviceeq import knee_run
    from test_ladder_end import _verdict
    m = rig
    m._add_pair("FL")
    m._point_col(0, ["FL"])
    assert m.play_btn.get_sensitive()
    monkeypatch.setattr(m._input_jobs, "submit", lambda *args: None)
    m._on_knee(None)
    assert m._status_spinner.get_visible() and m._status_spinner.get_spinning()
    if ending == "stopped":
        m._on_stop(None)
    db = knee_run.cubic_to_db(.1) if ending == "in band" else -20
    m._knee_done(dict(src=m._selected_source(), col=0,
                      verdict=_verdict(db, usable=ending != "unusable"),
                      error=RuntimeError("no capture") if ending == "error" else None))
    assert m._status_summary.get_text().startswith(message)
    assert not m._status_spinner.get_spinning()
    assert not m._status_spinner.get_visible()
    assert m._status_icon.get_visible()


def test_sensitivity_in_band_only_undoes_the_verdict(rig, monkeypatch):
    from perdeviceeq import knee_run
    from test_ladder_end import _verdict
    m, w = rig, rig.parent
    writes = _track_writes(monkeypatch)
    _route_beat(m, [.1, .3, .4])
    m._point_col(0, [])
    verdict = _verdict(knee_run.cubic_to_db(.1))
    m._knee_done(dict(src=m._selected_source(), col=0, verdict=verdict, error=None))
    key = m._knee_key()
    writes.clear()
    w._undo()
    assert key not in m._knee and m.gain_spin.get_value() == 10
    w._redo()
    assert key in m._knee and m.gain_spin.get_value() == 10
    assert not writes


def test_recorded_calibration_undo_does_not_move_other_takes(rig, tmp_path):
    from perdeviceeq import measure_build
    m, w = rig, rig.parent
    path = tmp_path / "other.txt"
    path.write_text("20 1\n1000 0\n20000 -1\n")
    sha = measure_build.cal_entry(path)["sha256"]
    canvas = {"takes": [{"id": "1", "cal_sha": "old"}, {"id": "2", "cal_sha": sha},
                        {"id": "3"}, {"id": "4", "cal_sha": "old"}]}
    w.store.save_user(dict(w.store.get("b"), measurement=canvas))

    def saved():
        return w.store.get("b")["measurement"]

    m._reassign_cal("old", str(path))
    history._tips(w, "Change Recorded Calibration")
    path.unlink()
    later = dict(saved(), takes=saved()["takes"] + [{"id": "5", "cal_sha": sha}])
    w.store.save_user(dict(w.store.get("b"), measurement=later))
    w._undo()
    assert saved()["takes"] == canvas["takes"] + [later["takes"][-1]]
    assert sha in saved()["cal_library"]
    w._redo()
    assert saved()["takes"] == later["takes"]
    m._reassign_cal(sha, None)
    assert not any("cal_sha" in t for t in saved()["takes"])
    history._close_measure(m)
    w._undo()
    assert saved()["takes"] == later["takes"] and w.current_pid == "a"


def test_mic_choice_and_restore_do_not_materialize_a_sibling_pick(rig, monkeypatch):
    m, w = rig, rig.parent
    m._point_col(0, ["FL"])
    first = m.memory.mic_for("one")
    m.memory.remember("one.sibling", mic_profile=first)
    m.memory.forget_mic("one")
    m._pw.sources.append(dict(id=77, name="second", desc="Second", channels=["MONO"]))
    m._on_pw_state(m._pw)
    m.name_row.set_text("Renamed")
    m._source_btn.activate_action("picker.pick", history.GLib.Variant("s", "second"))
    second = m.memory.mic_for("one")
    assert second != first and not m.mic_cols
    m._point_col(0, [])
    w._undo()
    assert m.mic_cols == [] and m._source_name() == "second"
    w._undo()
    history._tips(w, "Rename Profile", "Change Measurement Mic")
    assert m.mic_cols == [0] and m._stored_takes() == {"FL": 0}
    assert m.memory.mic_for("one") == first
    assert "mic_profile" not in m.memory.for_sink("one")
    history._close_measure(m)
    assert "mic_profile" not in measure_prefs.MeasureMemory().for_sink("one")
    monkeypatch.setattr(type(m), "_sync_inmeter", lambda self: None)
    w._edit_profile(w.store.get("b"))
    other = w._measure_win
    try:
        history._tips(w)
        w._redo()
        assert other.memory.mic_for("one") == first
    finally:
        history._close_measure(other)
    w._redo()
    assert measure_prefs.MeasureMemory().mic_for("one") == second
    w._redo()
    assert measure_prefs.MicProfileStore().columns_of(second) == [0]
    assert measure_prefs.MicProfileStore().takes_of(first) == {"FL": 0}


def test_activation_reasserts_the_visible_input_once_and_never_during_a_run(rig, monkeypatch):
    m = rig
    writes = []
    monkeypatch.setattr(history.gui.pw_backend, "in_thread", lambda fn: fn())
    monkeypatch.setattr(history.gui.pw_backend, "set_gain", lambda *args: writes.append(args))
    active = False
    monkeypatch.setattr(m, "is_active", lambda: active)
    m._point_col(0, [])
    m._point_col(1, [])
    m.notify("is-active")
    assert not writes
    # Another mixer moves AUX0 while we are away. This window already
    # met it at 10%, and switching tabs does not surrender that value.
    m.sources[0]["gains"] = [0.7, 0.8, 0.9]
    m._on_col_pick(0)
    assert m.gain_spin.get_value() == 10
    before = m.parent._history.peek(False)
    active = True
    m.notify("is-active")
    assert writes == [(42, 0.1)]
    m._busy = True
    m.notify("is-active")
    m._busy = False
    m._mic_gone = True
    m.notify("is-active")
    m._mic_gone = False
    assert writes == [(42, 0.1)] and m.parent._history.peek(False) is before


def test_two_faders_and_play_are_ordered_even_if_the_first_write_stalls(rig, monkeypatch):
    from threading import Event
    m = rig
    m._add_pair("FL")
    m._point_col(0, ["FL"])
    m._point_col(1, [])
    m.vol_spin.set_value(20)
    m._save_limit(30)
    m._loud_ack = True
    m._selected_source()["routes"][0]["channel_volumes"] = [0.001, 0.027, 0.064]
    first, release, played = Event(), Event(), Event()
    writes = []

    def write(route, want):
        writes.append(list(want))
        if len(writes) == 1:
            first.set()
            release.wait(5)

    monkeypatch.setattr(history.gui.pw_backend, "set_route_volumes", write)
    monkeypatch.setattr(m, "_ensure_session", lambda: True)
    monkeypatch.setattr(m, "_measure_worker", played.set)
    try:
        m.gain_spin.set_value(50)
        assert first.wait(2)
        m._on_col_pick(0)
        m.gain_spin.set_value(17)
        m.gain_spin.set_value(23)
        m._start_measure(0)
        assert m._busy and len(writes) == 1 and not played.is_set()
    finally:
        release.set()
    assert played.wait(2)
    assert writes == [[0.10, 0.50, 0.40], [0.17, 0.50, 0.40], [0.23, 0.50, 0.40]]
    m._measure_done({"error": None})


def test_stop_before_queued_sweep_makes_no_sound(rig, monkeypatch):
    from perdeviceeq import sweep_io
    m = rig
    m._add_pair("FL")
    m._point_col(0, ["FL"])
    m.vol_spin.set_value(20)
    m._save_limit(30)
    m._loud_ack = True
    queued, played = [], []
    monkeypatch.setattr(m, "_ensure_session", lambda: True)
    monkeypatch.setattr(m._input_jobs, "submit", queued.append)
    monkeypatch.setattr(m, "_assert_entry_route", lambda: played.append("route"))
    monkeypatch.setattr(m, "_assert_capture_gain", lambda: played.append("gain"))
    done = []
    monkeypatch.setattr(m, "_measure_done", done.append)
    m._start_measure(0)
    m._on_stop(None)
    queued.pop()()
    while not done:
        history.GLib.MainContext.default().iteration(True)
    assert isinstance(done[0]["error"], sweep_io.MeasureCancelled) and not played
    m._busy = False


def _route_beat(m, values, active=True):
    source = m._pw.sources[0]
    route = dict(source["routes"][0], active=active,
                 channel_volumes=[v ** 3 for v in values])
    m._pw.sources = [dict(source, routes=[route], gains=values)]
    for cb in m._pw.input_subs:
        cb(m._pw.sources)


def _track_writes(monkeypatch):
    writes = []
    pw = history.gui.pw_backend
    monkeypatch.setattr(pw, "in_thread", lambda fn: fn())
    monkeypatch.setattr(pw, "set_route_volumes", lambda r, v: writes.append(list(v)))
    return writes


def test_external_zero_while_unfocused_restores_only_enabled_faders(rig, monkeypatch):
    m = rig
    writes = _track_writes(monkeypatch)
    _route_beat(m, [.1, .3, .4])
    m._point_col(0, [])
    m._point_col(1, [])
    m.gain_spin.set_value(23)
    m._on_col_pick(0)
    m.gain_spin.set_value(17)
    m._point_col(2, [])
    m.gain_spin.set_value(65)
    m._undeclare_col(2)
    before = m.parent._history.peek(False)
    monkeypatch.setattr(m, "is_active", lambda: False)
    writes.clear()
    _route_beat(m, [0., 0., .54])
    assert m.gain_spin.get_value() == 17
    assert writes == [[.17, .23, .54]]
    _route_beat(m, [.16999, .23, .48])
    _route_beat(m, [0., 0., .48], active=False)
    m._busy = True
    _route_beat(m, [1., 1., .48])
    m._busy = False
    assert len(writes) == 1 and m.parent._history.peek(False) is before
    _route_beat(m, [.17, 0., .42])
    assert writes[-1] == [.17, .23, .42]
    history._close_measure(m)
    assert not m._pw.input_subs


def test_reopen_at_system_zero_uses_manual_and_automatic_faders(rig, monkeypatch):
    from test_ladder_end import _verdict
    m, w = rig, rig.parent
    writes = _track_writes(monkeypatch)
    _route_beat(m, [.1, .3, .4])
    m._point_col(0, [])
    m._knee_done(dict(src=m._selected_source(), col=0, verdict=_verdict(-20), error=None))
    auto = m.gain_spin.get_value()
    m._point_col(1, [])
    m.gain_spin.set_value(26)
    history._close_measure(m)
    _route_beat(m, [0., 0., .56])
    writes.clear()
    monkeypatch.setattr(type(m), "_sync_inmeter", lambda self: None)
    w._edit_profile(w.store.get("b"))
    other = w._measure_win
    try:
        assert auto > 0 and other.gain_spin.get_value() == auto
        assert writes and all(v == [auto / 100, .26, .56] for v in writes)
        other._on_col_pick(1)
        assert other.gain_spin.get_value() == 26
    finally:
        history._close_measure(other)


def test_saved_knee_precedes_the_first_reading_and_manual_zero_wins(rig, monkeypatch):
    m = rig
    writes = _track_writes(monkeypatch)
    _route_beat(m, [0., 0., .2])
    m._knee[(m._selected_source()["name"], "in", 0)] = {"gain": .22, "kind": "knee"}
    m._point_col(0, [])
    assert m.gain_spin.get_value() == 22 and writes[-1] == [.22, 0., .2]
    m._point_col(1, [])
    assert m.gain_spin.get_value() > 0
    m.gain_spin.set_value(0)
    _route_beat(m, [.22, .6, .3])
    assert writes[-1] == [.22, 0., .3] and m.gain_spin.get_value() == 0


def test_preflight_checks_the_input_that_will_record(rig, monkeypatch):
    m = rig
    writes = _track_writes(monkeypatch)
    _route_beat(m, [.1, .3, .4])
    m._add_pair("FR")
    m._point_col(0, [])
    m._point_col(1, ["FR"])
    m.gain_spin.set_value(27)
    m._on_col_pick(0)
    m.vol_spin.set_value(20)
    m._save_limit(30)
    m._loud_ack = True
    monkeypatch.setattr(m, "_ensure_session", lambda: True)
    monkeypatch.setattr(m, "_measure_worker", lambda: None)
    m._start_measure(0)
    assert m._run_col == 1 and m.mic_col == 0 and m._take_gain == .27
    writes.clear()
    src = m._selected_source()
    replies = iter([[dict(src, gains=[.1, 0., .65])],
                    [dict(src, gains=[.1, .27, .65])]])
    monkeypatch.setattr(history.gui.pw_backend, "list_capture_entries", lambda: next(replies))
    m._assert_capture_gain()
    assert writes == [[.1, .27, .65]]
    assert m._run_gain(1)[0] == .27
    m._measure_done({"error": None})


def _gain_maps(m, right=0):
    from test_curve_view import map_rungs
    m._add_pair("FL")
    m._add_pair("FR")
    m.mic_inputs.checks[0].set_active(True)
    if right:
        m.mic_inputs.checks[1].set_active(True)
        m.mic_inputs.assign_buttons["FR"].emit("clicked")
        m._on_col_pick(0)
        m.mic_inputs.assign_buttons["FL"].emit("clicked")
    assert m.mic_of == {0: 0, 1: right}
    book = {}
    for key, col, gain, level in (("FL", 0, .1, .18), ("FR", right, .3, .19)):
        book[key] = dict(conditions=dict(source="mic", capture_channel=col),
                         settled=level, rungs=map_rungs([6., 6.]),
                         probes=[dict(level=level, step=1, verdict="ok",
                                      capture_gain=[gain, "hardware"])])
    store = m.parent.store
    store.save_user(dict(store.get("b"), passport=book))
    m._select_channel(0)


def test_ladder_verdict_and_delete_stay_in_the_heading(rig, monkeypatch):
    from gi.repository import Gtk
    _gain_maps(rig)
    rungs = rig._map_rungs()
    rungs[-1]["stopped_by"] = "overlap"
    monkeypatch.setattr(rig, "_map_rungs", lambda: rungs)
    rig._ladder_repaint()
    assert rig._ladder_mark == "overlap" and rig._delete_map.get_visible()
    assert "could not confirm" in rig._ladder_status.get_tooltip_text()
    heading = rig._delete_map.get_parent()

    def bounds(child):
        ok, rect = child.compute_bounds(heading)
        assert ok
        return rect

    # Allow for differences in font and theme. The routing fits beside
    # a short caption but has to wrap at the heading's minimum width.
    narrow = heading.measure(Gtk.Orientation.HORIZONTAL, -1)[0]
    for width in (narrow, narrow + 400):
        height = heading.measure(Gtk.Orientation.VERTICAL, width)[0]
        heading.allocate(width, height, -1, None)
        trash = bounds(rig._delete_map)
        assert trash.get_x() + trash.get_width() == pytest.approx(width)
        assert trash.get_y() == 0
        if width == narrow:
            assert bounds(rig._record_link).get_y() > trash.get_y()
        else:
            for child in (rig.ladder_word, rig._via, rig._record_link):
                rect = bounds(child)
                centre = rect.get_y() + rect.get_height() / 2
                assert abs(centre - trash.get_height() / 2) <= 1

    rungs.clear()
    rig._ladder_repaint()
    assert not rig._ladder_status.get_tooltip_text()
    assert not rig._delete_map.get_visible()


def test_unassigned_target_keeps_the_map_at_the_same_height(rig):
    from gi.repository import Gtk
    _gain_maps(rig)
    rig.parent.store.pin_channel("one", "FL", "FL")
    rig._refresh_routing()
    assert rig._via_output.get_text() == "FL"
    heading = rig._delete_map.get_parent()
    width = heading.measure(Gtk.Orientation.HORIZONTAL, -1)[1]
    height = heading.measure(Gtk.Orientation.VERTICAL, width)[0]
    rig.parent.store.pin_channel("one", "FL", None)
    rig._refresh_routing()
    assert rig._via_output.get_text() == "—"
    assert not rig.play_btn.get_sensitive() and not rig.relevel_btn.get_sensitive()
    assert heading.measure(Gtk.Orientation.VERTICAL, width)[0] == height
    rig.parent.store.pin_channel("one", "FL", "FL")
    rig._refresh_routing()
    assert not rig._via.get_tooltip_text()


def test_one_gain_mark_per_target_without_writing_the_input(rig, monkeypatch):
    m, w = rig, rig.parent
    writes = _track_writes(monkeypatch)
    _route_beat(m, [.1, .3, .4])
    _gain_maps(m)
    scale = m.gain_spin
    assert scale.reference == scale.get_value() == 10
    assert not m.vol_spin.get_sensitive() and m.vol_spin.get_value() == 19
    assert m.level_lock.get_icon_name() == "changes-prevent-symbolic"
    before = w._history.peek(False)
    writes.clear()
    m._select_channel(1)
    assert scale.reference == 30 and scale.get_value() == 10
    assert m.vol_spin.get_sensitive() and not m.level_note.get_visible()
    assert m.level_lock.get_icon_name() == "changes-allow-symbolic"
    assert not writes and w._history.peek(False) == before
    m.vol_spin.set_value(23)
    scale.set_value(30)
    assert writes == [[.3, .3, .4]]
    assert not m.vol_spin.get_sensitive() and m.vol_spin.get_value() == 19
    w._undo()
    assert m.vol_spin.get_sensitive() and scale.get_value() == 10
    assert m.vol_spin.get_value() == 23
    w._redo()
    assert not m.vol_spin.get_sensitive() and scale.get_value() == 30
    m._select_channel(0)
    assert scale.reference == 10 and scale.get_value() == 30
    assert m.vol_spin.get_sensitive()
    m._delete_map.emit("clicked")
    assert scale.reference is None and not m.level_lock.get_visible()
    w._undo()
    assert scale.reference == 10 and m.vol_spin.get_sensitive()


def test_gain_comparison_follows_record_via_not_the_visible_fader(rig, monkeypatch):
    m = rig
    _track_writes(monkeypatch)
    _route_beat(m, [.1, .3, .4])
    _gain_maps(m, right=1)
    m._select_channel(1)
    assert m.mic_col == 0 and m.gain_spin.reference is None
    assert not m.vol_spin.get_sensitive()
    m.gain_spin.set_value(15)
    assert not m.vol_spin.get_sensitive()
    m._record_link.emit("clicked")
    assert m.mic_col == 1 and m.gain_spin.reference == 30
    m.gain_spin.set_value(44)
    assert m.vol_spin.get_sensitive()
    m._on_col_pick(0)
    assert m.gain_spin.reference is None and m.vol_spin.get_sensitive()
    m.parent._undo()
    assert m.mic_col == 0 and not m.vol_spin.get_sensitive()
    m._point_col(0, ["FL", "FR"])
    assert m.gain_spin.reference is None and m.level_note.get_visible()
    assert m.vol_spin.get_sensitive()


def test_gain_mark_during_a_run_and_after_a_sensitivity_search(rig, monkeypatch):
    from test_ladder_end import _verdict
    m, w = rig, rig.parent
    writes = _track_writes(monkeypatch)
    _route_beat(m, [.1, .3, .4])
    _gain_maps(m)
    writes.clear()
    m._run_target, m._run_col, m._take_gain = "FL", 0, .1
    m._busy = True
    m._set_row_sensitive(False)
    m._select_channel(1)
    assert m.gain_spin.reference == 30 and m.gain_spin.get_value() == 10
    assert not m.gain_spin.is_sensitive() and not m.vol_spin.get_sensitive()
    assert m._run_target == "FL" and m._take_gain == .1 and not writes
    m._measure_done(dict(error=None))
    assert m.vol_spin.get_sensitive()
    m._select_channel(0)
    m._knee_done(dict(src=m._selected_source(), col=0, verdict=_verdict(-20), error=None))
    assert m.gain_spin.reference == 10 and m.vol_spin.get_sensitive()
    w._undo()
    assert m.gain_spin.get_value() == 10 and not m.vol_spin.get_sensitive()


def test_old_search_does_not_invent_a_mark_or_free_the_level(rig, monkeypatch):
    m, w = rig, rig.parent
    _track_writes(monkeypatch)
    _gain_maps(m)
    prof = w.store.get("b")
    rec = prof["passport"]["FL"]
    rec["conditions"]["capture_gain"] = [.8, None]
    del rec["probes"][0]["capture_gain"]
    w.store.save_user(prof)
    m._refresh_all()
    assert m.gain_spin.reference is None and not m.level_lock.get_visible()
    m.gain_spin.set_value(26)
    assert not m.vol_spin.get_sensitive() and m.vol_spin.get_value() == 19


def test_reopen_marks_the_search_without_overwriting_the_working_gain(rig, monkeypatch):
    m, w = rig, rig.parent
    writes = _track_writes(monkeypatch)
    _route_beat(m, [.1, .3, .4])
    _gain_maps(m)
    m.gain_spin.set_value(26)
    history._close_measure(m)
    writes.clear()
    monkeypatch.setattr(type(m), "_sync_inmeter", lambda self: None)
    w._edit_profile(w.store.get("b"))
    other = w._measure_win
    try:
        assert other.gain_spin.reference == 10 and other.gain_spin.get_value() == 26
        assert other.vol_spin.get_sensitive()
        assert writes and all(v == [.26, .3, .4] for v in writes)
    finally:
        history._close_measure(other)


def test_rebuild_warning_uses_record_via_and_leaves_the_choice_to_the_user(rig, monkeypatch):
    m = rig
    writes = _track_writes(monkeypatch)
    _route_beat(m, [.1, .3, .4])
    _gain_maps(m, right=1)
    m._select_channel(1)
    m._on_col_pick(1)
    m.gain_spin.set_value(44)
    m._on_col_pick(0)
    assert m.gain_spin.get_value() == 10 and m.mic_of[1] == 1
    m._map_pick = m._ladder_first() + 2
    writes.clear()
    played = []
    m._confirm_loud(lambda: played.append(True), level_only=True)
    dialog = m.get_visible_dialog()
    assert dialog.get_default_response() == dialog.get_close_response() == "cancel"
    assert "AUX1 input gain is now 44%" in dialog.get_body()
    assert "FR measurements" in dialog.get_body() and "30%" in dialog.get_body()
    assert "seating" in dialog.get_body()
    assert "Take your headphones off" in dialog.get_body()
    assert "no row selected" in dialog.get_body()
    dialog.emit("response", "cancel")
    dialog.close()
    assert not played and not m._rebuild_ack and m._pick_rung() == 1
    assert not writes
    m._confirm_loud(lambda: played.append(True), level_only=True)
    dialog = m.get_visible_dialog()
    assert dialog.get_response_label("go") == "Play anyway"
    dialog.emit("response", "go")
    dialog.close()
    assert played == [True] and m._rebuild_ack and not writes


def test_first_rung_still_reuses_the_search(rig, monkeypatch):
    m = rig
    _track_writes(monkeypatch)
    _route_beat(m, [.1, .3, .4])
    _gain_maps(m)
    m._map_pick = m._ladder_first() + 1
    m._sync_relevel()
    assert "original search result" in m.relevel_btn.get_tooltip_text()
    m._confirm_loud(lambda: None, level_only=True)
    dialog = m.get_visible_dialog()
    assert "original search result" in dialog.get_body()
    assert "no row selected" in dialog.get_body()
    dialog.close()


def test_rebuild_checks_the_kept_rungs_even_when_the_fader_is_on_the_mark(rig, monkeypatch):
    m = rig
    _track_writes(monkeypatch)
    _route_beat(m, [.1, .3, .4])
    _gain_maps(m)
    assert m.gain_spin.reference == m.gain_spin.get_value() == 10
    rungs = m._map_rungs()
    rungs[0]["capture_gain"] = [.1, "hardware"]
    rungs[1]["capture_gain"] = [.26, "hardware"]
    rungs[2]["capture_gain"] = [.44, "hardware"]
    assert not m._rebuild_gain_warning(rungs, 1, None)
    warning = m._rebuild_gain_warning(rungs, 2, None)
    assert "10%, 26%" in warning and "44%" not in warning
    m.gain_spin.set_value(35)
    assert "saved sweep level" in m._rebuild_gain_warning(rungs, 0, None)
    monkeypatch.setattr(m, "_ladder_record", lambda: {"conditions": {"capture_gain": [.1, "hardware"]}})
    assert not m._rebuild_gain_warning([{"level": .12}], 1, None)


def test_resume_checks_only_earlier_probes_and_never_warns_on_replacement(rig, monkeypatch):
    m = rig
    _track_writes(monkeypatch)
    _route_beat(m, [.1, .3, .4])
    _gain_maps(m)
    m.gain_spin.set_value(26)
    monkeypatch.setattr(m, "_ladder_probes", lambda: [
        dict(step=1, capture_gain=[.26, "hardware"]),
        dict(step=2, capture_gain=[.10, "hardware"]),
        dict(step=3, capture_gain=[.40, "hardware"])])
    for pick, level_only in [(None, True), (1, True), (2, True), (3, False), (3, True)]:
        m._map_pick = pick
        m._confirm_loud(lambda: None, level_only=level_only)
        dialog = m.get_visible_dialog()
        assert ("no row selected" in dialog.get_body()) == (level_only and pick in (2, 3))
        if pick == 3 and level_only:
            assert "10%, 26%" in dialog.get_body() and "40%" not in dialog.get_body()
            assert "level search" in dialog.get_body()
            assert dialog.get_default_response() == "cancel"
        else:
            assert "input gain" not in dialog.get_body()
            assert dialog.get_default_response() == "go"
        dialog.close()


def test_sweep_limit_is_explicit_and_never_raised_by_the_working_level(rig, monkeypatch):
    m = rig
    m._add_pair("FL")
    m._point_col(0, ["FL"])
    errors, jobs = [], []
    monkeypatch.setattr(m, "_error", errors.append)
    monkeypatch.setattr(m._input_jobs, "submit", jobs.append)
    monkeypatch.setattr(m, "_ensure_session", lambda: True)
    m.vol_spin.set_value(20)
    assert m._limit_percent == 0
    for walk in (False, True):
        m._start_measure(0, level_only=walk)
        assert "Sweep Limit" in errors[-1] and not jobs
    reading = (("FL", .005833), ("FR", .005832))
    m._save_limit(18, reading)
    m._set_volume_display(.22)
    m.vol_spin.set_sensitive(False)
    m._start_measure(0)
    assert "exceeds" in errors[-1] and not jobs
    assert m._limit_percent == 18 and m.vol_spin.get_value() == 22
    m._loud_ack = True
    m._start_measure(0, level_only=True)
    assert jobs and not m.limit_button.is_sensitive()
    assert m._run_limit.maximum == .18 and m._run_limit.output == "FL"
    assert m._run_limit.readback == reading
    m._measure_done({"error": None})
    m._set_sink_gone(True)
    assert not m._limit_percent and not m.limit_button.is_sensitive()


def test_limit_follows_the_edited_profile_and_undo_never_plays(rig, monkeypatch):
    m, w = rig, rig.parent
    monkeypatch.setattr(type(m), "_sync_inmeter", lambda self: None)
    assert w.current_pid == "a" and m.edit_pid == "b"
    device = m._sweep_device
    m._save_limit(22)
    m._save_limit(19)
    m._loud_ack = True
    w._undo()
    assert not m._loud_ack and m._limit_percent == 22
    assert m.memory.sweep_limit("a", device) == 0
    w._redo()
    assert m._limit_percent == 19 and not m._busy
    history._close_measure(m)
    w._undo()
    assert measure_prefs.MeasureMemory().sweep_limit("b", device) == 22
    w._edit_profile(w.store.get("a"))
    other = w._measure_win
    assert not other._limit_percent
    other._save_limit(11)
    history._close_measure(other)
    w._edit_profile(w.store.get("b"))
    reopened = w._measure_win
    try:
        assert reopened._limit_percent == 22 and not reopened._loud_ack
        assert reopened.memory.sweep_limit("a", device) == 11
        assert "sweep_limits" not in w.store.get("b")
        reopened._set_sink_gone(True)
        assert not reopened._limit_percent
        reopened._set_sink_gone(False)
        assert reopened._limit_percent == 22
    finally:
        history._close_measure(reopened)


@pytest.mark.parametrize("how", ["release", "early", "cancel", "timeout",
                                "focus", "changed", "zero", "back",
                                "ahead", "last", "late", "limited"])
def test_limit_drag(rig, monkeypatch, how):
    import time
    from types import SimpleNamespace
    from perdeviceeq import limit_dialog
    m = rig
    m._add_pair("FL")
    m._point_col(0, ["FL"])
    m._save_limit(9)
    errors = []
    monkeypatch.setattr(m, "_error", errors.append)

    def simulate(job):
        job.stop.wait(2)
        level = job.released / 100
        job.readback = tuple((ch, level**3) for ch in ("FL", "FR"))
        return job.released

    monkeypatch.setattr(limit_dialog.Preview, "run", simulate)
    m.limit_button.emit("clicked")
    d = m._limit_dialog
    assert d.clock.get_text() == "30 s"
    assert m.limit_button.get_child().get_icon_name() == "pde-sweep-limit-symbolic"
    assert "Sweep Limit" in m.limit_button.get_tooltip_text()
    assert d.scale.get_value() == 0
    denied = []
    gesture = SimpleNamespace(set_state=denied.append)
    # 400 px of travel with a 2 px inset at either end.
    monkeypatch.setattr(d.scale, "get_width", lambda: 404)
    monkeypatch.setattr(d.scale, "get_slider_range", lambda: (-8, 12))
    d._begin(gesture, 105, 12)
    d._move(gesture, 30, 0)
    assert denied and not d.job.pressed.is_set()
    d._begin(gesture, 12, 12)
    assert d.job.pressed.is_set() and d.job.requested == 0
    # The hand can cross half the track before the player links.
    d._move(gesture, 216, 0)
    job = d.job
    assert job is not None and job.output == "FL"
    assert job.requested == 54
    assert d.scale.get_value() == 54 and d.value.get_text() == "54%"
    assert "Connecting" in d.status.get_text()
    dx = 216
    if how != "early":
        job.connected = job.ready = job.catching_up = True
        d._tick()
        assert "Starting noise" in d.status.get_text()
    if how == "limited":
        dx += 4
        d._move(gesture, dx, 0)
        assert d.value.get_text() == "55%" and job.requested == 55
        assert "Starting noise" in d.status.get_text()
    elif how != "early":
        job.catching_up = False
        for value in (6, 8):
            dx = value * 4
            d._move(gesture, dx, 0)
            assert job.requested == value
            assert d.scale.get_value() == value and d.value.get_text() == f"{value}%"
            assert "Release to save" in d.status.get_text()
        if how == "ahead":
            dx = 264
            d._move(gesture, dx, 0)
        elif how == "back":
            d._move(gesture, 48, 0)
            d._move(gesture, dx, 0)
        elif how in ("last", "late"):
            dx += 4
            if how == "late":
                d._move(gesture, dx, 0)
    if how == "timeout":
        job.deadline = 0
    elif how == "cancel":
        d.cancel()
    elif how == "focus":
        d._focus(SimpleNamespace(is_active=lambda: False))
    elif how == "changed":
        monkeypatch.setattr(m, "_play_map", lambda: {"FL": "FR"})
    d._release(gesture, 0 if how == "zero" else dx, 0)
    assert job.stop.is_set()
    end = time.monotonic() + 3
    while d.job is job and time.monotonic() < end:
        history.GLib.MainContext.default().iteration(False)
        time.sleep(.005)
    assert d.job is None
    saved = {"release": 8, "ahead": 66, "back": 8, "last": 8, "late": 9}
    assert m._limit_percent == saved.get(how, 9)
    assert m._limit_readback == (job.readback if how in saved else ())
    assert bool(errors) == (how == "changed")
    if how not in saved and how != "changed":
        assert d.scale.get_value() == 0
        d.close()
