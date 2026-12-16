"""The run's last word reaches the line.

A rebuild that refused looked exactly like a button that did
nothing: the seating sweep played and the window went back to
"Ready" with no sentence anywhere, because the report and the
pult's state share one line and the state was always posted last.
These run the REAL methods unbound over a stub self. They need gi
(measure_window imports GTK at the top), so a GTK-less sandbox
skips and CI with xvfb judges.
"""

import pytest

gi = pytest.importorskip("gi")
try:
    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
except ValueError as e:      # gi without the typelibs
    pytest.skip(str(e), allow_module_level=True)

from perdeviceeq import level_run, measure_window as mw  # noqa: E402


class _Obj:
    pass


class _Idle:
    """GLib.idle_add with no main loop: run it now, so a court sees
    what a frame would have seen."""

    @staticmethod
    def idle_add(fn, *a):
        fn(*a)
        return 0


def _cfg():
    c = _Obj()
    c.channels = 2
    c.pre_silence = 1.0
    c.post_silence = 0.5
    c.ppo = 96
    return c


def _session():
    s = _Obj()
    s.sink = {"name": "sink"}
    s.source = {"name": "source"}
    s.cfg = _cfg()
    s.sink_ident = {"name": "sink"}
    s.sweep = None
    s.freqs = None
    s.prepare_sweep = lambda key: (0, "AUX5")
    s._channel_map = lambda ch: None
    s.set_headroom = lambda *a: None
    s.set_level = lambda *a, **k: None
    s._v_cur = None
    return s


def _win():
    w = _Obj()
    w.ch_keys = ["FL", "FR"]
    w.mic_of = {0: 0, 1: 0}
    w.session = _session()
    w.said = []
    w._say = w.said.append
    w._walk_why = None
    w._ladder_repaint = lambda: False
    w._walk_settled = None
    w._walk_probes = []
    w._stop_asked = False
    w._level_only = True
    w._run_limit = None
    w._run_target = "FL"
    w._run_col = 0
    w._busy = True
    w._map_pick = None
    w._map_partial = []
    w._map_live = lambda *a: None
    w._sync_relevel = lambda: None
    w._set_row_sensitive = lambda on: None
    w._update_pult = lambda: None
    w._refresh_all = lambda: None
    w._error = lambda *a: None
    w._commit_live_take = lambda *a: None
    w._source_name = lambda: None
    w.memory = _Obj()
    w.memory.remember = lambda *a, **k: None
    w.sink_node = "sink"
    w._assert_entry_route = lambda: None
    w._assert_capture_gain = lambda: None
    w._run_gain = lambda col: None
    w._key_of = lambda ch: mw.MeasureWindow._key_of(w, ch)
    return w


def _done(win, result):
    mw.MeasureWindow._measure_done(win, result)
    return win.said[-1]


# ---- the line at the end of a run ---------------------------------

def test_the_word_the_run_ended_with_is_the_word_on_the_line():
    win = _win()
    assert _done(win, {"error": None, "outcome": None, "level": 0.24,
                       "found": None, "word": "FL: level 24%"}) \
        == "FL: level 24%"


def test_ready_only_when_the_run_has_nothing_to_report():
    win = _win()
    assert _done(win, {"error": None, "outcome": None, "level": None,
                       "found": None, "word": None}) == "Ready"


# ---- the walk's two refusals --------------------------------------

def _refuse(monkeypatch, exc):
    win = _win()
    monkeypatch.setattr(mw, "GLib", _Idle)

    def boom(*a, **k):
        raise exc
    monkeypatch.setattr(level_run, "headroom_map", boom)
    got = mw.MeasureWindow._walk_map(win, lambda *a: None, 0.12, [])
    return win, got[:2], got[2]


def test_a_seating_that_moved_leaves_its_reason(monkeypatch):
    win, got, stored = _refuse(
        monkeypatch, level_run.SeatingChanged("the rig is not sitting "
                                              "where they were measured"))
    assert got == (None, None)
    assert not stored
    assert "not sitting" in (win._walk_why or "")


def test_a_walk_error_reaches_the_measurement_dialog(monkeypatch):
    with pytest.raises(RuntimeError, match="wpctl failed"):
        _refuse(monkeypatch, RuntimeError("wpctl failed"))


# ---- and the two halves together, which is his case ---------------

def test_a_seating_change_survives_to_the_line(monkeypatch):
    """The worker's report must survive the final refresh."""
    win = _win()
    monkeypatch.setattr(mw, "GLib", _Idle)
    seen = {}
    win._measure_done = lambda result: seen.update(result)

    def hunt():
        win._walk_why = "the rig moved"
        return None, None, None
    win._hunt_level = hunt

    mw.MeasureWindow._measure_worker(win)
    dialogs = []
    win._error = dialogs.append
    assert _done(win, seen) == (
        "FL: search stopped -- the level is unchanged  "
        "(the rig moved)")
    assert len(dialogs) == 1
    assert "FL level map unchanged" in dialogs[0]
    assert "the rig moved" in dialogs[0]
    assert "no row selected" in dialogs[0]

    stopped = _win()
    stopped._stop_asked = True
    stopped._error = dialogs.append
    _done(stopped, seen)
    assert len(dialogs) == 1


def test_failed_gain_check_shares_its_primary_step_number():
    status, dialog = mw._interrupted_map_report(
        "FL", [{"step": 4}], [{"level": .12}, {"level": .15}],
        ("overlap", .15, "interrupted"))
    assert "gain check at step 6" in dialog
    assert "Saved through step 6" in status and "step 7" not in dialog


@pytest.mark.parametrize("outcome", ["saved", "stop", "restore error", "save error"])
def test_gain_check_notice_follows_restoration_and_save(monkeypatch, outcome):
    win = _win()
    win._run_target = "FR"
    win._run_source = {}
    win._run_gain_kind = "analog"
    win._run_gains = [.1]
    win._run_gain = lambda col: [.1, "hardware"]
    win._run_limit = object()
    win._walk_probes = [{"step": 2}]
    win._hunt_level = lambda: mw.MeasureWindow._walk_map(win, lambda *a: None, .1, [])
    rows = [{"level": v} for v in (.10, .13, .16, .18, .19, .21, .2214)]
    rows[-1]["stopped_by"] = "overlap"
    reason = "SNR 36.6 dB below 40 dB"
    events, result = [], {}

    def adjust(gain=None, restoring=False):
        if restoring:
            events.append("restore")
            if outcome == "restore error":
                raise mw.sweep_io.MeasureError(outcome)

    def walk(*args, set_gain, on_overlap_failure, **kwargs):
        set_gain(.03)
        on_overlap_failure(reason)
        return rows

    def commit(report):
        assert report["rungs"] == rows
        if outcome == "save error":
            raise OSError(outcome)
        events.append("save")

    monkeypatch.setattr(mw, "GLib", _Idle)
    monkeypatch.setattr(level_run, "headroom_map", walk)
    monkeypatch.setattr(level_run, "working_level", lambda *a: (.1629, "FR", "answer"))
    win._assert_capture_gain = adjust
    win._measure_done = result.update
    win._commit_map = commit
    win._error = events.append
    mw.MeasureWindow._measure_worker(win)
    win._stop_asked = outcome == "stop"  # Stop while the GTK callback is queued
    word = _done(win, result)
    if outcome == "saved":
        assert events[:2] == ["restore", "save"] and len(events) == 3
        assert "16%" in word and "22.14%" in word
        for part in ("FR", "step 9", "22.14%", "16%", reason, "retry"):
            assert part in events[2]
        assert "unchanged" not in events[2] and "interrupted" not in events[2]
    elif outcome == "stop":
        assert events == ["restore"]
    else:
        assert events == ["restore", f"Measurement failed: {outcome}"]


def test_a_run_that_walked_cleanly_says_its_level(monkeypatch):
    win = _win()
    monkeypatch.setattr(mw, "GLib", _Idle)
    seen = {}
    win._measure_done = lambda result: seen.update(result)
    win._hunt_level = lambda: (0.24, None, None)

    mw.MeasureWindow._measure_worker(win)
    assert _done(_win(), dict(seen, error=None)) == "FL: level 24%"


# ---- a Stop is not a failure, on the console either ---------------

def _take_that_raises(monkeypatch, exc):
    win = _win()
    monkeypatch.setattr(mw, "GLib", _Idle)
    win._level_only = False
    win._take_level = None
    win._measure_done = lambda result: None

    def take(ch, analyze=None, capture_gain=None, limit=None):
        raise exc
    win.session.capture = take
    mw.MeasureWindow._measure_worker(win)


def test_a_cancelled_take_says_nothing_on_the_console(monkeypatch, capsys):
    """The Stop button, the close and a signal all cancel a take. The
    window keeps quiet about it, and the console printed "the
    measurement failed: MeasureCancelled:" on every one."""
    _take_that_raises(monkeypatch, mw.sweep_io.MeasureCancelled())
    assert capsys.readouterr().err == ""


def test_a_take_that_failed_still_says_so(monkeypatch, capsys):
    _take_that_raises(monkeypatch, mw.sweep_io.MeasureError("no signal"))
    assert ("the measurement failed: MeasureError: no signal"
            in capsys.readouterr().err)


def test_the_end_of_a_walk_asks_for_the_frame():
    """The rungs move back from the walk's own stack to what is on
    disk here, and nothing told the canvas: the last live frame stood
    until a pointer or a resize forced a repaint, which is why the
    lines came back only when the mouse crossed them."""
    win = _win()
    drawn = []
    win._ladder_repaint = lambda: drawn.append(1)
    _done(win, {"error": None, "outcome": None, "level": None,
                "found": None, "word": None})
    assert not win._walk_live
    assert drawn, "the canvas was never asked to repaint"


# ---- the walk's rungs stay on the canvas until the walk ends -------

def test_the_walk_keeps_its_rungs_until_it_ends(monkeypatch):
    """His screenshot: the moment the last rung landed, the map said
    "no level map for this channel yet", the passport canvas lost
    every rung it had just drawn, and a second later everything was
    back. _walk_map emptied the walk's live rungs on the worker while
    _walk_live still said a walk was on, so a frame drawn in that
    second read a walk with no rungs. The rungs stay with the walk;
    _measure_done hands the canvas back to the disk, on the thread
    that draws."""
    win = _win()
    monkeypatch.setattr(mw, "GLib", _Idle)
    rungs = [{"level": 0.12, "mag_db": [0.0]},
             {"level": 0.15, "mag_db": [0.0]}]

    def walk(*a, **k):
        k["on_step"](list(rungs))        # handed over as it is taken
        return list(rungs)
    monkeypatch.setattr(level_run, "headroom_map", walk)
    monkeypatch.setattr(level_run, "working_level",
                        lambda *a, **k: (0.15, None, None))
    win._map_live = lambda r: setattr(win, "_map_partial", list(r))
    win._walk_live = True
    mw.MeasureWindow._walk_map(win, lambda *a: None, 0.12, None)
    # the worker has returned and the walk is still on: a frame drawn
    # now sees the rungs it saw a moment ago
    assert win._walk_live and win._map_partial == rungs
    _done(win, {"error": None, "outcome": None, "level": 0.15,
                "found": None, "word": "FL: level 15%"})
    assert not win._walk_live and win._map_partial == []


# ---- a search resumed from a step ------------------------------------

def test_a_resumed_search_keeps_the_steps_it_replayed(monkeypatch):
    """A rebuild chosen on a probe row resumes the search from that
    step: the steps before it go to the controller as replay, not to
    the room, and the record written afterwards holds them first and
    the played ones after -- one search, in the order it stands."""
    win = _win()
    monkeypatch.setattr(mw, "GLib", _Idle)
    seen = {}

    def hunt(*a, **k):
        seen.update(k)
        p = level_run.Probe(volume=0.19, peak_dbfs=-10.0, step=3,
                            verdict="ok", phase="closing",
                            mag_db=[0.0], floor_db=[-60.0])
        return 0.19, [p]
    monkeypatch.setattr(level_run, "hunt", hunt)
    win._walk_map = lambda *a, **k: (0.19, None, [{"level": 0.19}])
    win._post_status = lambda *a: None
    win._probe_judged = lambda p: False
    win._ladder_announce = lambda *a: False
    win._walk_keep = None
    win._walk_replay = [{"step": 1, "level": 0.15, "peak_dbfs": -17.0},
                        {"step": 2, "level": 0.17, "peak_dbfs": -14.0}]
    mw.MeasureWindow._hunt_level(win)
    assert seen["replay"] == win._walk_replay
    assert [p["step"] for p in win._walk_probes] == [1, 2, 3]
    assert win._walk_settled == 0.19


# ---- status in the measurement header --------------------------------

def _status_window():
    w = _Obj()
    w._busy = False
    w._status_tooltip = lambda *args: mw.MeasureWindow._status_tooltip(w, *args)
    w._dress_status = lambda: mw.MeasureWindow._dress_status(w)
    w._say = lambda text: mw.MeasureWindow._say(w, text)
    mw.MeasureWindow._build_status(w)
    return w


def test_fit_status_is_a_passive_indicator():
    w = _status_window()
    w._say("Ready")
    assert not w._status.get_visible()
    w._fit_ready = True
    w._dress_status()
    assert w._status.get_visible()
    assert w._status.get_accessible_role() == mw.Gtk.AccessibleRole.STATUS
    assert not w._status.get_focusable()
    assert w._status_summary.get_text() == "Ready to fit"
    theme = mw.Gtk.IconTheme.get_for_display(w._status.get_display())
    assert theme.has_icon(w._status_icon.get_icon_name())
    assert w._status_icon.has_css_class("success")
    report = "FL: level 24%\n" + "long report " * 20
    w._say(report)
    assert w._status_details.startswith(report + "\nReady to fit")
    w._busy = True
    w._say("Measuring FL…")
    assert w._status_spinner.get_spinning()
    assert w._status_details == "Measuring FL…"
    w._busy = w._fit_ready = False
    w._say("Ready")
    assert not w._status_spinner.get_spinning()
    assert not w._status.get_visible()


def test_tooltip_only_supplies_missing_information():
    w = _status_window()
    tip = mw.Gtk.Label()
    w._say("FL: level 24%")
    assert w._status_tooltip(w._status, 0, 0, False, tip)
    assert tip.get_text() == "FL: level 24%"
    w._status_summary.set_visible(True)
    w._status.allocate(360, 32, -1, None)
    assert not w._status_tooltip(w._status, 0, 0, False, tip)
    w._status.allocate(54, 32, -1, None)
    assert w._status_tooltip(w._status, 0, 0, False, tip)
    w._status.allocate(360, 32, -1, None)
    w._fit_ready = True
    w._dress_status()
    assert w._status_tooltip(w._status, 0, 0, False, tip)
    assert "close this window" in tip.get_text()
