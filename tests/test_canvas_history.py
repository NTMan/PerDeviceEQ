"""Measure's recording actions, using the real editor and profile files."""
from copy import deepcopy

import numpy as np
import pytest

pytest.importorskip("gi")
import test_mic_first as mic
import test_profile_history as history
from perdeviceeq import level_run, measure_prefs, measure_session as ms, sweep_io
from perdeviceeq.canvas_history import LevelMapEdit


win = history.win
rig = mic.rig


@pytest.fixture
def ready(rig, monkeypatch):
    m = rig
    m.mic_inputs.checks[0].set_active(True)
    m._add_pair("FL")
    monkeypatch.setattr(m, "_error", pytest.fail)
    m.session = ms.MeasureSession(ms.SessionConfig(m.sink_node, "mic", channels=3),
                                  resolve=False)
    m._refresh_all()
    return m


def _record(m, number, linear_ir=None):
    f = m.session.freqs
    rec = ms.TakeRecord(number, "FL", f, np.zeros_like(f) + number + 0.001,
                        0.3, 60., -10., 0, 0, None, capture_channel=0,
                        capture_gain=(0.1, "hardware"), output_channel="AUX5",
                        hohd_db=np.full_like(f, -80.), linear_ir=linear_ir)
    m._run_cal, m._run_info = m.cal.get(0), m._source_info()
    m._measure_done(dict(error=None, capture=(rec, None, [])))


def _map(m, v, stop=False, error=None):
    m._busy = m._walk_live = True
    m._run_target, m._run_output, m._run_col = "FL", "FL", 0
    m._stop_asked = stop
    m._walk_ch, m._walk_settled = "FL", v
    mag = [0.] * len(m.session.freqs)
    m._walk_probes = [{"level": v, "step": 1, "mag_db": mag}]
    m._measure_done(dict(error=error, level=v, found={"level": v},
                            rungs=[{"level": v, "mag_db": mag, "stopped_by": "knob"}]))


def test_record_and_delete_keep_identity_and_order(ready, tmp_path):
    m, w = ready, ready.parent
    cal = tmp_path / "mic.txt"
    cal.write_text("20 1\n1000 0\n20000 -1\n")
    m.cal[0] = str(cal)
    before = deepcopy(w.store.get("b"))
    for i in (1, 2, 3):
        _record(m, i)
    history._tips(w, "Record Take 3 (FL)")
    full = deepcopy(w.store.get("b"))
    takes = full["measurement"]["takes"]
    assert takes[1]["cal_sha"] and takes[1]["output_channel"] == "AUX5"
    cal.unlink()
    m._make_discard_cb("FL", 2)(None)
    history._tips(w, "Delete Take 2 (FL)")
    assert w.store.get("b")["measurement"]["takes"] == [takes[0], takes[2]]
    for _ in range(2):
        w._undo()
        assert w.store.get("b") == full
        assert [r.id for r in m.session.takes_of("FL")] == [1, 2, 3]
        assert m.session.takes_of("FL")[1].mag_db[0] == 2.001
        w._redo()
        assert [r.id for r in m.session.takes_of("FL")] == [1, 3]
    w._undo()
    for _ in range(3):
        w._undo()
    assert w.store.get("b") == before
    assert not m._canvas_ids and not m.session.takes_of("FL")
    w._undo()
    assert not m.ch_keys
    w._redo()
    for _ in range(3):
        w._redo()
    assert w.store.get("b") == full and w.current_pid == "a"


def test_debug_wav_names_follow_delete_and_undo(ready, tmp_path):
    m = ready
    m.session = ms.MeasureSession(ms.SessionConfig(
        m.sink_node, "mic", channels=3, save_dir=str(tmp_path)), resolve=False)
    m.session.outdir = str(tmp_path)
    for i in (1, 2):
        _record(m, i)
        path = tmp_path / f"{i:03d}-FL-take{i:02d}.wav"
        path.write_bytes(bytes([i]))
        m.session.takes_of("FL")[-1].wav_path = str(path)

    def check(row, name):
        head = m._page["take_rows"][row].get_child().get_first_child()
        assert name in head.get_tooltip_text()
        assert (tmp_path / name).read_bytes() == b"\x02"

    m._make_discard_cb("FL", 1)(None)
    check(0, "002-FL-take01.wav")
    m.parent._undo()
    check(1, "002-FL-take02.wav")
    m.parent._redo()
    check(0, "002-FL-take01.wav")
    assert (tmp_path / "001-FL-take01-discarded.wav").read_bytes() == b"\x01"


def test_replay_after_reopening_the_rig_and_after_close(ready, monkeypatch):
    m, w = ready, ready.parent
    block = {"fs": 48000, "zero": 0, "lag": 4, "count": 1,
             "f32le": ["AACAPw=="]}
    _record(m, 1, linear_ir=block)
    original = deepcopy(w.store.get("b"))
    cid = m._canvas_ids["FL", 1]
    monkeypatch.setattr(m, "_source_present", lambda: False)
    m._rebuild_session()
    assert m.session.takes_of("FL")[0].id == cid
    assert m.session.takes_of("FL")[0].linear_ir == block
    w._undo()
    assert not m.session.takes_of("FL")
    w._redo()
    assert m._canvas_ids == {("FL", cid): cid}
    assert m.session.takes_of("FL")[0].linear_ir == block
    m._make_discard_cb("FL", cid)(None)
    assert not w.store.get("b")["measurement"]["sessions"]
    history._close_measure(m)
    w._undo()
    assert w.current_pid == "a" and w.store.get("b") == original
    w._redo()
    assert not w.store.get("b")["measurement"]["takes"]


def test_walk_and_delete_restore_map_probes_and_level(ready):
    m, w = ready, ready.parent
    m.vol_spin.set_value(19)
    pair = m.sink_node, m._source_name()
    initial = deepcopy(w.store.get("b"))
    assert not m._delete_map.get_visible()
    _map(m, 0.24)
    history._tips(w, "Record Level Map (FL)")
    first = deepcopy(w.store.get("b"))
    assert m._delete_map.get_visible()
    assert first["passport"]["FL"]["conditions"]["capture_channel"] == 0
    _map(m, 0.35)
    history._tips(w, "Rebuild Level Map (FL)")
    second = deepcopy(w.store.get("b"))
    w._undo()
    assert w.store.get("b") == first
    assert m._ladder_probes()[0]["level"] == m.memory.volume_for(*pair) == 0.24
    assert m.session._level_found == {"level": 0.24}
    w._undo()
    assert w.store.get("b") == initial and not m._map_rungs()
    assert m.vol_spin.get_value() == 19 and m.memory.volume_for(*pair) == 0.19
    assert not m.session._headroom and not m._ladder_probes()
    w._redo()
    w._redo()
    assert w.store.get("b") == second
    m._delete_map.emit("clicked")
    history._tips(w, "Delete Level Map (FL)")
    assert not m._delete_map.get_visible() and not m._ladder_probes()
    assert not m.session._headroom and m.vol_spin.get_sensitive()
    w._undo()
    assert w.store.get("b") == second and m._map_rungs()
    history._close_measure(m)
    w._undo()
    assert w.store.get("b") == first
    assert measure_prefs.MeasureMemory().volume_for(*pair) == 0.24
    w._redo()
    assert w.store.get("b") == second
    assert measure_prefs.MeasureMemory().volume_for(*pair) == 0.35


def test_stop_cancel_and_failed_writes_leave_redo_intact(ready, monkeypatch):
    m, w = ready, ready.parent
    _map(m, 0.24)
    _map(m, 0.35)
    w._undo()
    old = deepcopy(w.store.get("b"))
    _map(m, 0.4, stop=True)
    _map(m, 0.4, error=sweep_io.MeasureCancelled())
    errors = []

    def fail(_):
        raise OSError("disk full")
    with monkeypatch.context() as patch:
        patch.setattr(w.store, "save_user", fail)
        patch.setattr(m, "_error", errors.append)
        _map(m, 0.5)
    assert "disk full" in errors[0]
    assert w.store.get("b") == old and m._ladder_probes()[0]["level"] == 0.24
    assert m.memory.volume_for(m.sink_node, m._source_name()) == 0.24
    history._tips(w, "Record Level Map (FL)", "Rebuild Level Map (FL)")


def test_delete_map_does_not_uncover_a_legacy_copy():
    left, right = [{"level": 0.11}], [{"level": 0.22}]
    old = {"id": "p", "passport": {"FL": {"rungs": [{"level": 0.33}]}},
           "measurement": {"sessions": {"s": {"headroom": {"FL": left, "FR": right}},
                                        "headroom": {"FL": left}}}}
    original = deepcopy(old)
    change = LevelMapEdit.delete(old, "FL")
    deleted = change.apply(old, True)
    assert level_run.maps_of(deleted) == {"FR": right}
    assert change.apply(deleted, False) == old == original


@pytest.mark.parametrize("pick", [1, 2])
def test_rebuild_uses_the_saved_search_level_instead_of_the_map_top(ready, monkeypatch, pick):
    m = ready
    n = len(m.session.freqs)
    base = {"level": .1434, "mag_db": [0.] * n, "scatter_db": [.01] * n,
            "heard_offset_db": -50.}
    rows = [base, dict(base, level=.309, scatter_db=None, stopped_by="interrupted")]
    m._run_target, m._run_output, m._run_col = "FL", "FL", 0
    m._walk_settled = .2273
    m._measure_done(dict(rungs=rows, level=None, error=None))
    m._run_target, m._run_col, m._map_pick = "FL", 0, pick
    m._arm_walk(True)
    monkeypatch.setattr(m.session, "_channel_map", lambda key: "FL")
    completed = [base, dict(base, level=.7189, mag_db=[42.] * n,
                            scatter_db=None, stopped_by="limit")]
    monkeypatch.setattr(level_run, "headroom_map", lambda *a, **k: completed)
    level, found, result = m._hunt_level()
    assert level == .2273
    m._measure_done(dict(rungs=result, level=level, found=found, error=None))
    assert m.memory.volume_for(m.sink_node, m._source_name()) == .2273


def test_worker_publishes_once_and_redo_never_plays(ready, monkeypatch):
    m, w = ready, ready.parent
    monkeypatch.setattr(m, "_assert_entry_route", lambda: None)
    monkeypatch.setattr(m, "_assert_capture_gain", lambda: None)
    monkeypatch.setattr(m.session, "prepare_sweep", lambda key: (0, "AUX5"))
    monkeypatch.setattr(m.session, "_channel_map", lambda key: "FL")
    monkeypatch.setattr(level_run, "hunt", lambda *a, **k: (0.25, []))
    calls = []

    def walk(*a, **kw):
        calls.append(kw["analyze"])
        return [{"level": 0.3, "mag_db": [0.] * len(m.session.freqs),
                 "stopped_by": "knob" if len(calls) == 1 else "asked"}]

    monkeypatch.setattr(level_run, "headroom_map", walk)
    for _ in range(2):
        before = w._history.peek(False)
        m._run_limit = None
        m._run_target, m._run_col = "FL", 0
        m._level_only, m._stop_asked, m._walk_why = True, False, None
        m._arm_walk(True)
        m._busy = True
        m._measure_worker()
        assert w._history.peek(False) is before
        while m._busy:
            history.GLib.MainContext.default().iteration(True)
        history._tips(w, "Record Level Map (FL)")
    profile = deepcopy(w.store.get("b"))
    assert profile["passport"]["FL"]["conditions"]["output_channel"] == "AUX5"
    w._undo()
    assert "passport" not in w.store.get("b")
    w._redo()
    assert w.store.get("b") == profile and calls == [0, 0]


@pytest.mark.parametrize("outcome", ["new", "replace", "stop", "disk full", "early"])
def test_failed_sweep_reports_only_saved_steps(ready, monkeypatch, outcome):
    m, w = ready, ready.parent
    if outcome != "new":
        _map(m, .24)
    original = deepcopy(w.store.get("b"))
    before = w._history.peek(False)
    pair = (m.sink_node, m._source_name())
    level = m.memory.volume_for(*pair)
    messages = []
    monkeypatch.setattr(m, "_error", messages.append)
    monkeypatch.setattr(m, "_assert_entry_route", lambda: None)
    monkeypatch.setattr(m, "_assert_capture_gain", lambda: None)
    monkeypatch.setattr(m.session, "prepare_sweep", lambda key: (0, "FL"))
    monkeypatch.setattr(m.session, "_channel_map", lambda key: "FL")
    monkeypatch.setattr(level_run, "hunt", lambda *a, **k: (.19, []))

    def walk(*a, **kw):
        if outcome == "early":
            raise sweep_io.RefusalError("base interrupted")
        mag = [0.] * len(m.session.freqs)
        m._walk_probes = [{"level": .19, "step": 4, "mag_db": mag}]
        rows = [{"level": .12, "mag_db": mag, "stopped_by": "interrupted"}]
        raise level_run.MapInterrupted("Possible interruption", rows, .15, "rung")

    def fail(_):
        raise OSError("disk full")

    monkeypatch.setattr(level_run, "headroom_map", walk)
    if outcome == "disk full":
        monkeypatch.setattr(w.store, "save_user", fail)
    m._run_limit = None
    m._run_target, m._run_col = "FL", 0
    m._level_only, m._stop_asked, m._walk_why = True, False, None
    m._arm_walk(True)
    m._busy = True
    m._measure_worker()
    assert w._history.peek(False) is before and not messages
    m._stop_asked = outcome == "stop"
    while m._busy:
        history.GLib.MainContext.default().iteration(True)
    assert m.memory.volume_for(*pair) == level
    if outcome in ("early", "disk full", "stop"):
        assert w.store.get("b") == original and w._history.peek(False) is before
        if outcome == "stop":
            assert not messages
        else:
            assert len(messages) == 1 and "Saved" not in messages[0]
            assert ("disk full" if outcome == "disk full" else "base interrupted") in messages[0]
        return
    assert len(messages) == 1 and "Possible interruption" in messages[0]
    assert "step 6 (15.00%)" in messages[0] and "Saved through step 5 (12.00%)" in messages[0]
    _, mark, tip = m._ladder_verdict(m._map_rungs())
    assert mark == "interrupted"
    assert "Retry" in messages[0] and "Retry" in tip
    assert "no row selected" in messages[0] and "no row selected" in tip
    saved = deepcopy(w.store.get("b"))
    assert level_run.map_state(saved["passport"]["FL"]["rungs"]) == (False, "interrupted")
    w._undo()
    assert w.store.get("b") == original
    assert not any(row[0] == "retry" for row in m._ladder_rows())
    w._redo()
    assert w.store.get("b") == saved and len(messages) == 1
    assert m._ladder_rows()[0][:4] == ("retry", 6, None, None)


def test_retry_selects_the_first_missing_step_without_spending_the_last(ready, monkeypatch):
    import cairo

    m, w = ready, ready.parent
    mag = [0.] * len(m.session.freqs)
    m._run_target, m._run_output, m._run_col = "FL", "FL", 0
    m._walk_settled = .1897
    m._walk_probes = [dict(step=i, level=.1 + .02 * i, mag_db=mag) for i in range(1, 5)]
    levels = [.1197, .1507, .1897, .2048, .2211, .2388, .2578, .2784, .3006]
    rows = [dict(level=v, mag_db=mag) for v in levels]
    rows[-1]["stopped_by"] = "interrupted"
    m._measure_done(dict(rungs=rows, level=None, error=None))
    saved = deepcopy(w.store.get("b"))
    assert saved["passport"]["FL"]["rungs"] == rows
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 500, 500)
    m._draw_ladder(None, cairo.Context(surface), 500, 500)
    assert m._ladder_geom[0][0][:4] == ("retry", 14, None, None)
    assert "No data" in m._ladder_tips[8]
    m._on_ladder_pick(None, 1, 100, 18)
    assert m._pick_rung() == len(rows) and m._pick_step() is None
    assert "step 14" in m.relevel_btn.get_tooltip_text()
    m._confirm_loud(lambda: pytest.fail("unexpected playback"), level_only=True)
    dialog = m.get_visible_dialog()
    assert dialog.get_response_label("go") == "Play and resume"
    assert m.relevel_btn.get_tooltip_text() in dialog.get_body()
    assert "check" in dialog.get_body() and "30.06%" in dialog.get_body()
    assert "step 13" not in dialog.get_body() and "replace" not in dialog.get_body()
    dialog.close()
    assert w.store.get("b") == saved

    m._run_target, m._run_col = "FL", 0
    m._arm_walk(True)
    m._busy = True
    pending, *kept = m._ladder_rows()
    assert pending[4:] == ("Step 14", "Waiting") and kept[0][:2] == ("rung", 13)
    assert m._walk_probes == saved["passport"]["FL"]["probes"]
    assert m._walk_settled == .1897
    calls = []
    monkeypatch.setattr(m, "_walk_map", lambda announce, start, have, raw:
                        calls.append((start, have)))
    m._hunt_level()
    assert calls == [(.3006, rows)]
    m._ladder_announce(.3006, "seating")
    assert m.ladder_word.get_text() == "Setup check"
    assert m._ladder_rows() == [
        ("announce", None, None, None, "Step 14", "Check"), *kept]
    m._ladder_announce(.3246, 14)
    assert m._ladder_rows() == [
        ("announce", None, .3246, None, "32% (14)", "playing"), *kept]
    m._stop_asked = True
    m._measure_done(dict(rungs=None, level=None, error=None))
    assert m._ladder_rows()[0][:2] == ("retry", 14)
    assert w.store.get("b") == saved


def test_failed_delete_keeps_the_live_take(ready, monkeypatch):
    m, w = ready, ready.parent
    _record(m, 1)
    original = deepcopy(w.store.get("b"))
    errors = []

    def fail(_):
        raise OSError("disk full")
    with monkeypatch.context() as patch:
        patch.setattr(w.store, "save_user", fail)
        patch.setattr(m, "_error", errors.append)
        m._make_discard_cb("FL", 1)(None)
    assert "disk full" in errors[0]
    assert w.store.get("b") == original
    assert m.session.takes_of("FL")[0].id == 1 and ("FL", 1) in m._canvas_ids
    history._tips(w, "Record Take 1 (FL)")


def test_delete_measured_target_is_one_step_in_both_windows(ready, tmp_path):
    m, w = ready, ready.parent
    m._add_pair("FR")
    m._select_channel(0)
    file = tmp_path / "mic.txt"
    file.write_text("20 1\n1000 0\n20000 -1\n")
    m.cal[0] = str(file)
    _map(m, 0.24)
    _record(m, 1)
    _record(m, 2)
    profile = deepcopy(w.store.get("b"))
    profile["channels"]["FL"] = {"bands": history._bands(3) * 8, "balance": -0.86}
    w.store.save_user(profile)
    before = deepcopy(w.store.get("b"))
    ids = dict(m._canvas_ids)
    session, graphs = m.session, dict(w.graphs)
    file.unlink()
    m._del_btn.emit("clicked")
    history._answer_target(m, "cancel", "8 filters", "-0.86 dB", "2 takes",
                           "level map", "FR correction", "all assigned outputs")
    history._tips(w, "Record Take 2 (FL)")
    assert w.store.get("b") == before
    m._del_pair()
    history._answer_target(m, "delete", "8 filters", "2 takes")
    history._tips(w, "Delete Target FL")
    after = deepcopy(w.store.get("b"))
    assert m.tabs.keys == ["FR"] and not m.session.takes_of("FL")
    assert not after["measurement"]["takes"] and not after["measurement"]["sessions"]
    assert not level_run.maps_of(after) and not m._canvas_ids and not m.session._headroom
    assert list(after["channels"]) == ["FR"]
    m.undo_btn.emit("clicked")
    history._tips(w, "Record Take 2 (FL)", "Delete Target FL")
    assert m.tabs.keys == ["FL", "FR"] and m.session is session
    assert w.store.get("b") == before and m._canvas_ids == ids
    assert m.session.takes_of("FL")[1].mag_db[0] == 2.001
    assert m.session._headroom["FL"] == level_run.maps_of(before)["FL"]
    m.redo_btn.emit("clicked")
    assert w.store.get("b") == after and not m._canvas_ids
    history._close_measure(m)
    w._undo()
    assert w.current_pid == "a" and w.store.get("b") == before and w.graphs == graphs
    w._redo()
    assert w.store.get("b") == after and w.graphs == graphs


def test_last_target_in_measure_can_be_recreated_without_old_data(ready):
    m, w = ready, ready.parent
    _map(m, 0.21)
    _record(m, 1)
    original = deepcopy(w.store.get("b"))
    m._del_pair()
    history._answer_target(m, "delete", "no targets left", "1 take", "level map")
    assert not m.ch_keys and not m._del_btn.get_sensitive()
    assert m.ladder_title.get_text() == ""
    m._add_pair("FL")
    assert not m._map_rungs() and not m.session.takes_of("FL")
    w._undo()
    w._undo()
    assert w.store.get("b") == original and m._delete_map.get_visible()
    w._undo()
    assert not m.session.takes_of("FL") and m._map_rungs()
    w._redo()
    w._redo()
    assert not m.ch_keys and "FL" not in m.session._headroom


def test_preserve_other_takes_and_map_when_deleting_a_target():
    from perdeviceeq.canvas_history import TargetDeletion
    left, right = [{"level": 0.1}], [{"level": 0.2}]
    sessions = {"both": {"headroom": {"FL": left, "FR": right}},
                "left": {"headroom": {"FL": left}}, "headroom": {"FL": left, "FR": right}}
    takes = [{"id": n, "channel": key, "session": "left" if n == 3 else "both"}
             for n, key in enumerate(("FL", "FR", "FR", "FL", "FR"))]
    p = {"id": "p", "ch_keys": ["FL", "FR", "FC"],
         "channels": {key: {"bands": []} for key in ["FL", "FR", "FC"]},
         "measurement": {"takes": takes, "sessions": sessions},
         "passport": {"FL": {"rungs": [{"level": 0.4}]}, "FR": {"rungs": right}}}
    before = deepcopy(p)
    change = TargetDeletion.prepare(p, p["ch_keys"], "FL")
    assert "all assigned outputs" not in change.description("P")
    deleted = change.apply(p, True)
    assert level_run.maps_of(deleted) == {"FR": right}
    assert [t["id"] for t in deleted["measurement"]["takes"]] == [1, 2, 4]
    assert set(deleted["measurement"]["sessions"]) == {"both", "headroom"}
    assert change.apply(deleted, False) == before == p


def test_large_graphs_follow_targets_across_delete_and_undo(ready):
    m, w = ready, ready.parent
    m._add_pair("FR")
    _record(m, 1)
    f = m.session.freqs
    rec = ms.TakeRecord(2, "FR", f, np.zeros_like(f), 0.3, 60., -10., 0, 0,
                        None, capture_channel=0, output_channel="AUX8")
    m.session.adopt_take("FR", rec)
    m._commit_live_take(rec)
    m._select_channel(0)
    left, right = ("face", "FL"), ("take", "FR", 2)
    m._open_big(left)
    m._open_big(right)
    other = m._big[right][0]
    m._del_pair()
    history._answer_target(m, "delete", "1 take")
    assert left not in m._big and m._big[right][0] is other
    assert m._export_parts(right)[1:] == ("FR", "take1")
    assert m.session.takes_of("FR")[0] is rec
    w._undo()
    assert m._big[right][0] is other and other.get_title() == "FR · take 1 of 1"
    assert m.session.takes_of("FR")[0] is rec


def _pause_run(m, monkeypatch, walk=False):
    """Stop just before the worker reads its inputs, with the real UI live."""
    from threading import Event
    m._add_pair("FR")
    m._select_channel(1)
    m.mic_inputs.checks[1].set_active(True)
    m.mic_inputs.assign_buttons["FR"].emit("clicked")
    m.mic_inputs.tabs.widget("AUX0").set_active(True)
    m.mic_inputs.assign_buttons["FL"].emit("clicked")
    m.vol_spin.set_value(20)
    m._save_limit(30)
    m._loud_ack = True
    monkeypatch.setattr(m, "_ensure_session", lambda: True)
    monkeypatch.setattr(m, "_assert_capture_gain", lambda: None)
    worker = m._measure_worker
    paused = Event()
    monkeypatch.setattr(m, "_measure_worker", paused.set)
    m._start_measure(1, level_only=walk)
    assert paused.wait(2) and m._busy and m._run_col == 1
    assert not m.mic_group.is_sensitive() and not m.source_dd.is_sensitive()
    assert not m.routing.panel.is_sensitive() and not m._via_picker.is_sensitive()
    assert not m._del_btn.is_sensitive() and not m.vol_spin.is_sensitive()
    assert m.tabs.widget("FL").is_sensitive() and m._add_btn.is_sensitive()
    m._del_pair()
    m._point_col(0, ["FR"])
    m._undeclare_col(1)
    assert m.ch_keys == ["FL", "FR"] and m.mic_of[1] == 1
    m.tabs.widget("FL").set_active(True)
    assert m._del_btn.is_sensitive() and m._selected_ch == 0
    return worker


def _finish_run(m, worker):
    worker()
    while m._busy:
        history.GLib.MainContext.default().iteration(True)
    assert m.mic_group.is_sensitive() and m.routing.panel.is_sensitive()


@pytest.mark.parametrize("confirm_first", [False, True])
def test_delete_left_during_right_capture(ready, monkeypatch, confirm_first):
    m, w = ready, ready.parent
    _record(m, 1)
    session = m.session
    worker = _pause_run(m, monkeypatch)
    original = deepcopy(w.store.get("b"))
    m._del_btn.emit("clicked")
    rec = ms.TakeRecord(2, "FR", session.freqs, np.zeros_like(session.freqs),
                        0.3, 60., -10., 0, 0, None, capture_channel=1, output_channel="FR")
    heard = []

    def capture(key, analyze, capture_gain, limit):
        assert limit.maximum == .30 and limit.output == "FR"
        heard.append((key, analyze, session.cfg.play_map[key]))
        return rec, None, []

    monkeypatch.setattr(session, "capture", capture)
    if confirm_first:
        history._answer_target(m, "delete", "1 take")
        assert m.ch_keys == ["FR"] and m.session is session
    _finish_run(m, worker)
    if not confirm_first:
        history._answer_target(m, "delete", "1 take")
    assert heard == [("FR", 1, "FR")]
    assert m.session is session and m.ch_keys == ["FR"]
    canvas = w.store.get("b")["measurement"]
    assert [t["channel"] for t in canvas["takes"]] == ["FR"]
    assert canvas["takes"][0]["session"] in canvas["sessions"]
    w._undo()
    w._undo()
    assert w.store.get("b") == original
    w._redo()
    w._redo()
    assert w.store.get("b")["measurement"] == canvas


def test_trash_and_add_during_level_walk(ready, monkeypatch):
    m, w = ready, ready.parent
    session = m.session
    _record(m, 1)
    _map(m, 0.21)
    worker = _pause_run(m, monkeypatch, walk=True)
    assert m._delete_map.is_sensitive()
    m._delete_map.emit("clicked")
    assert not m._map_rungs()
    m._make_discard_cb("FL", 1)(None)
    assert not session.takes_of("FL") and not w.store.get("b")["measurement"]["takes"]
    assert not m.undo_btn.is_sensitive()
    m._del_pair()
    m._add_pair("FC")
    assert m.session is session and m.ch_keys == ["FR", "FC"]
    assert m._walk_here() and m.tabs.selected == "FR"
    m.tabs.widget("FC").set_active(True)
    assert not m._walk_here() and m.tabs.selected == "FC"
    heard = []
    monkeypatch.setattr(session, "prepare_sweep", lambda key: (1, "FR"))
    monkeypatch.setattr(session, "_channel_map", lambda key: session.cfg.play_map[key])

    def hunt(*a, **kw):
        heard.append((kw["analyze"], kw["play_map"]))
        return 0.25, []

    def walk(*a, **kw):
        heard.append((kw["analyze"], kw["play_map"]))
        return [{"level": 0.3, "mag_db": [0.] * len(session.freqs), "stopped_by": "knob"}]

    monkeypatch.setattr(level_run, "hunt", hunt)
    monkeypatch.setattr(level_run, "headroom_map", walk)
    _finish_run(m, worker)
    assert heard == [(1, "FR"), (1, "FR")]
    assert m.tabs.selected == "FC" and m.session is session
    conditions = w.store.get("b")["passport"]["FR"]["conditions"]
    assert conditions["capture_channel"] == 1 and conditions["output_channel"] == "FR"
    for label in ("Record Level Map (FR)", "Add Target FC", "Delete Target FL",
                  "Delete Take 1 (FL)", "Delete Level Map (FL)"):
        assert label in m.undo_btn.get_tooltip_text()
        w._undo()
    assert len(session.takes_of("FL")) == 1


def test_visible_rig_that_cannot_play_keeps_saved_takes(ready, monkeypatch):
    m = ready
    _record(m, 1)
    saved = deepcopy(m.parent.store.get("b"))
    errors = []
    monkeypatch.setattr(m, "_error", errors.append)
    monkeypatch.setattr(ms, "pw_dump", lambda: pytest.fail("unexpected graph read"))
    assert m._sink_present() and m._source_present()
    # Both pickers are populated but this snapshot cannot resolve the sink.
    m._pw.last_dump = []
    m._rebuild_session()
    assert len(m._page["take_rows"]) == 1
    assert not m._ensure_session()
    assert "no Audio/Sink" in errors[0]
    assert len(m._page["take_rows"]) == 1
    assert m.session.takes_of("FL")[0].id == saved["measurement"]["takes"][0]["id"]
    assert m.parent.store.get("b") == saved
