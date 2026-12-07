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
