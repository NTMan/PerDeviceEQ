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


def test_undo_sensitivity_does_not_run_the_ladder_or_write_hardware(rig, monkeypatch):
    from test_ladder_end import _verdict
    m, w = rig, rig.parent
    m._point_col(0, [])
    src = m._selected_source()
    writes = []
    monkeypatch.setattr(history.gui.pw_backend, "in_thread", lambda fn: fn())
    monkeypatch.setattr(m, "_write_gain", lambda *args: writes.append(args))
    m.gain_spin.set_value(12)
    history._tips(w, "Enable Input AUX0")
    m._stop_asked = False
    m._knee_done(dict(src=src, col=0, verdict=_verdict(-20), error=None))
    history._tips(w, "Measure Input Sensitivity")
    key = m._knee_key()
    assert key in m._knee
    writes.clear()
    w._undo()
    assert key not in m._knee and not writes
    w._redo()
    assert key in m._knee and not writes
    w._undo()
    history._close_measure(m)
    assert "knee" not in measure_prefs.MicProfileStore().match(src["name"])["columns"]["0"]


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
