"""Profile lifetime in the main window. Use real actions and a temporary
profile store. No PipeWire server, microphone or audio hardware required."""
from pathlib import Path
from types import SimpleNamespace

import pytest

gi = pytest.importorskip("gi")
try:
    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
except ValueError as exc:
    pytest.skip(str(exc), allow_module_level=True)

from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402
from perdeviceeq import gui, preferences, profiles  # noqa: E402


def _bands(gain):
    return [gui.eq.Band("PK", 800, gain, 1, True).to_dict()]


@pytest.fixture
def win(tmp_path, monkeypatch):
    if not Gtk.init_check():
        pytest.skip("needs a display")
    Adw.init()
    monkeypatch.setattr(gui.config, "CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(gui, "FAVORITES_FILE", str(tmp_path / "favorites.json"))
    monkeypatch.setattr(gui.config, "UI_STATE_FILE", str(tmp_path / "ui.json"))
    monkeypatch.setattr(profiles, "CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(profiles, "USER_PROFILES_DIR", str(tmp_path / "profiles"))
    monkeypatch.setattr(profiles, "BINDINGS_FILE", str(tmp_path / "bindings.json"))
    monkeypatch.setattr(profiles, "SYS_PROFILE_DIRS", [])
    monkeypatch.setattr(preferences, "PREF_LAYERS_FILE", str(tmp_path / "taste.json"))
    graphs = {}
    backend = SimpleNamespace(sinks=[], meter_available=lambda: False,
                              publish_graph=graphs.__setitem__,
                              clear_graph=lambda k: graphs.pop(k, None))
    monkeypatch.setattr(gui.pw_backend, "backend", lambda: backend)
    monkeypatch.setattr(gui.pw_backend, "live_device_key", lambda n: n)
    monkeypatch.setattr(gui.EqWindow, "_init_devices", lambda self: None)
    app = Adw.Application(flags=Gio.ApplicationFlags.NON_UNIQUE)
    app.register(None)
    w = gui.EqWindow(app)
    w.node = "one"
    w.sinks = [{"name": "one", "channels": ["FL", "FR"]}]
    w._seen_final[w.node] = True
    w.live = True
    w.store.save_user({"id": "a", "name": "A", "ch_keys": ["FL"],
                       "channels": {"FL": {"bands": _bands(1)}}})
    w._load_profile("a")
    w.graphs = graphs
    try:
        yield w
    finally:
        w._flush_pending_save()
        w.destroy()


def _delete(w, pid, response="delete"):
    w._confirm_delete(w.store.get(pid))
    dialog = w.get_visible_dialog()
    dialog.emit("response", response)
    dialog.close()


def _available(w, undo, redo):
    for name, expected in (("undo", undo), ("redo", redo)):
        assert w.lookup_action(name).get_enabled() == expected
        assert getattr(w, name + "_btn").get_sensitive() == expected


def _new(w, active=True):
    _enable_measure(w)
    # An AUX card starts with no targets. Keep the fixture's original
    # playback layout when Main takes over again.
    sink = w.sinks[0]
    channels = sink["channels"]
    sink.update(desc="New", channels=["AUX0", "AUX1"])
    w._on_measure()
    m = w._measure_win
    pid = m.edit_pid
    if not active:
        m.sink_node = "other"
    sink["channels"] = channels
    _close_measure(m)
    return pid


def _tips(w, undo=None, redo=None):
    _available(w, undo is not None, redo is not None)
    assert w.undo_btn.get_tooltip_text() == (
        "Undo %s (Ctrl+Z)" % undo if undo else "Undo (Ctrl+Z)")
    assert w.redo_btn.get_tooltip_text() == (
        "Redo %s (Ctrl+Shift+Z)" % redo if redo else "Redo (Ctrl+Shift+Z)")


def test_tooltips_follow_pending_edits_and_skip_selections(win):
    w = win
    _tips(w)
    w._on_view_changed(_bands(3), True)
    _tips(w, "Edit Filter (FL)")
    w._undo()                      # before the timer fires
    _tips(w, None, "Edit Filter (FL)")
    w._on_view_changed(_bands(1), True)
    _tips(w, None, "Edit Filter (FL)")
    w._on_balance_changed(-1)
    _tips(w, "Change Balance (FL)")
    w._land_save()
    w._on_balance_changed(-1)       # the label is not part of the snapshot
    w._land_save()
    w._undo()
    _tips(w, None, "Change Balance (FL)")
    w._redo()
    w._load_profile(gui.CLEAN_ID)
    _tips(w, "Change Balance (FL)")
    w._add_target("FR")
    _tips(w, "Create Profile “Custom EQ”")
    w._undo()
    _tips(w, "Change Balance (FL)", "Create Profile “Custom EQ”")
    w._undo()
    _tips(w, None, "Change Balance (FL)")


def test_tooltips_keep_the_original_target(win):
    w = win
    w._add_target("FR")
    _tips(w, "Add Target FR")
    w._on_view_changed(_bands(1), False)
    w._land_save()                 # pause while dragging a new handle
    _tips(w, "Add Target FR")
    w._on_view_changed(_bands(2), True)
    w._on_tab_pick("FL")
    _tips(w, "Add Filter (FR)")
    w._undo()
    _tips(w, "Add Target FR", "Add Filter (FR)")
    w._on_tab_pick("FR")
    w._remove_target()
    _tips(w, "Delete Target FR")
    _place(w, "FR", None)
    _tips(w, "Change Output Routing")
    w._undo()
    _tips(w, "Delete Target FR", "Change Output Routing")


def test_profile_names_survive_removal_and_navigation(win):
    w = win
    pid = _new(w, active=False)
    _tips(w, "Create Profile “New”")
    _delete(w, pid)
    _tips(w, "Delete Profile “New”")
    w._undo()
    _tips(w, "Create Profile “New”", "Delete Profile “New”")
    w._clone_profile(w.store.get("a"))
    _tips(w, "Duplicate Profile “A copy”")
    w._undo()
    _tips(w, "Create Profile “New”", "Duplicate Profile “A copy”")


def test_taste_repaints_the_volume_strip_with_the_knob_stationary(win):
    w = win
    gui.pw_backend.backend().sinks = [{"name": "one", "gain": (.5, "hardware")}]
    profile = w.store.get("a")
    profile["measurement"] = {"grid": {"f_lo": 20., "ppo": 12}}
    profile["passport"] = {"FL": {"rungs": [
        {"level": .64, "mag_db": [0.] * 120, "stopped_by": "limit"}]}}
    w.store.save_user(profile)
    w._load_profile("a")
    w.preamp_spin.set_value(-6)
    w._sync_view_curves()
    initial = w.level_strip.get_tooltip_text()
    assert "Level map incomplete" in initial

    w._on_taste_new()
    w._on_taste_view_changed(_bands(9), True)
    assert w.level_strip.get_tooltip_text() != initial
    w._on_taste_row(None, SimpleNamespace(lid=None))
    assert w.level_strip.get_tooltip_text() == initial
    assert w.level_strip.get_value() == 50


def test_taste_and_preamp_tooltips(win):
    w = win
    w._on_taste_new()
    _tips(w, "Create Taste Layer “Layer 1”")
    w._land_save()
    w._on_taste_view_changed(_bands(3), True)
    _tips(w, "Add Filter in Taste Layer “Layer 1”")
    w._land_save()
    w.preamp_spin.set_value(-8)
    _tips(w, "Change Preamp")
    w._land_save()
    w.auto_button.set_active(True)
    _tips(w, "Enable Auto Preamp")
    w._undo()
    _tips(w, "Change Preamp", "Enable Auto Preamp")


def test_coalesced_edits_have_one_label(win):
    w = win
    w._on_view_changed([], True)
    _tips(w, "Delete Filter (FL)")
    w._on_balance_changed(-1.0)
    _tips(w, "Edit Settings")
    w._undo()
    _tips(w, None, "Edit Settings")
    assert w.bands[0].gain == 1 and w.slots["FL"]["balance"] == 0


def test_tooltips_distinguish_filter_import_and_fit(win, monkeypatch):
    w = win
    w._apply_rew_import([gui.eq.Band.from_dict(_bands(2)[0])])
    _tips(w, "Import Filters (FL)")
    w._land_save()
    done = _queue_fit(w, monkeypatch, "a", initial=False)
    done()
    _tips(w, "Fit Correction")
    w._undo()
    _tips(w, "Import Filters (FL)", "Fit Correction")


def test_new_and_duplicate(win):
    w = win
    _available(w, False, False)
    pid = _new(w)
    _available(w, True, False)
    w.activate_action("win.undo", None)
    assert w.current_pid == "a" and not profiles.ProfileStore().has(pid)
    _available(w, False, True)
    w.redo_btn.emit("clicked")
    assert w.current_pid == pid and profiles.ProfileStore().has(pid)
    _available(w, True, False)
    w._clone_profile(w.store.get(pid))
    clone = w.current_pid
    assert clone in gui._load_favorites()
    w._undo()
    assert not w.store.has(clone) and clone not in gui._load_favorites()
    w._redo()
    assert w.store.has(clone) and clone in gui._load_favorites()


def test_delete_as_first_step_restores_all_bindings(win):
    w = win
    w.store.set_binding("two", "a")
    w.store.pin_channel("two", "FR", None)
    w.store.set_map("two", {"FL": "FL", "FR": None})
    w._publish_sharers("a")
    before = dict(w.graphs)
    assert "two" in before
    _delete(w, "a")
    assert not w.graphs and not profiles.ProfileStore().has("a")
    _available(w, True, False)
    w.undo_btn.emit("clicked")
    _available(w, False, True)
    disk = profiles.ProfileStore()
    assert disk.bindings == {"one": "a", "two": "a"}
    assert disk.pins_for("two") == {"FR": None}
    assert w.graphs == before
    w.activate_action("win.redo", None)
    assert not profiles.ProfileStore().has("a") and not w.graphs
    _available(w, True, False)


@pytest.mark.parametrize("operation", ["delete", "new"])
def test_pending_edit_is_a_separate_step(win, operation):
    w = win
    w._on_view_changed(_bands(3), True)
    _available(w, True, False)
    if operation == "delete":
        _delete(w, "a")
    else:
        _new(w)
    w._undo()
    assert w.current_pid == "a" and w.bands[0].gain == 3
    w._undo()
    assert w.bands[0].gain == 1
    _available(w, False, True)
    w._redo()
    assert w.bands[0].gain == 3
    w._redo()
    assert w.current_pid != "a"
    assert w.store.has("a") == (operation == "new")


def test_inactive_profile_keeps_its_measurements(win):
    w = win
    pid = _new(w, active=False)
    w._undo()
    assert not w.store.has(pid) and w.current_pid == "a"
    w._redo()
    measurement = {"takes": [{"id": "t", "cal": "c"}],
                   "calibrations": {"c": {"name": "mic"}}}
    w.store.save_user(dict(w.store.get(pid), measurement=measurement))
    path = Path(w.store.get(pid)["path"])
    before = path.read_bytes()
    _delete(w, pid)
    assert not path.exists()
    w._undo()
    assert path.read_bytes() == before
    assert w.current_pid == "a" and w.store.bindings == {"one": "a"}
    w._redo()
    assert not path.exists() and w.current_pid == "a"
    w._undo()                      # undo Delete
    w._undo()                      # undo New
    assert not path.exists()
    w._redo()
    assert path.read_bytes() == before and w.current_pid == "a"


def test_navigation_and_cancel_preserve_redo(win):
    w = win
    w._on_view_changed(_bands(2), True)
    w.activate_action("win.undo", None)
    w._load_profile(gui.CLEAN_ID)
    _delete(w, "a", "cancel")
    _available(w, False, True)
    w._redo()
    assert w.current_pid == "a" and w.bands[0].gain == 2
    w._load_profile(gui.CLEAN_ID)
    w._undo()
    assert w.current_pid == "a" and w.bands[0].gain == 1
    w._on_view_changed(_bands(4), True)
    w._land_save()
    _available(w, True, False)


def test_import_and_shortcuts(win, tmp_path, monkeypatch):
    from perdeviceeq import pdeq
    w = win
    app = w.get_application()
    for action, shortcuts in (("win.undo", ["<Control>z"]),
                              ("win.redo", ["<Control><Shift>z", "<Control>y"])):
        assert {Gtk.accelerator_parse(a) for a in app.get_accels_for_action(action)} == {
            Gtk.accelerator_parse(a) for a in shortcuts}
    package = tmp_path / "import.pdeq"
    package.write_text(pdeq.pdeq_pack(dict(w.store.get("a"), id="b", name="B")))
    file = Gio.File.new_for_path(str(package))
    monkeypatch.setattr(Gtk.FileDialog, "open",
                        lambda d, parent, cancel, cb: cb(d, None))
    monkeypatch.setattr(Gtk.FileDialog, "open_finish", lambda d, result: file)
    w._import_profile()
    dialog = w.get_visible_dialog()
    dialog.emit("response", "import")
    dialog.close()
    assert w.current_pid == "b"
    _tips(w, "Import Profile “B”")
    w._undo()
    _tips(w, None, "Import Profile “B”")
    assert not profiles.ProfileStore().has("b") and w.current_pid == "a"
    w._redo()
    assert pdeq.pdeq_pack(profiles.ProfileStore().get("b")) == package.read_text()


def _queue_fit(w, monkeypatch, pid, initial):
    from perdeviceeq import refit
    callbacks = []

    def fit(source, **kwargs):
        return dict(source, ch_keys=["FL"], channels={"FL": {"bands": _bands(4)}})

    # Hold the result until either side of Undo, without racing a real worker.
    with monkeypatch.context() as m:
        m.setattr(refit, "refit_profile", fit)
        m.setattr(gui, "threading", SimpleNamespace(
            Thread=lambda target, daemon: SimpleNamespace(start=target)))
        m.setattr(gui, "GLib", SimpleNamespace(idle_add=callbacks.append))
        w._start_profile_fit(pid, initial=initial)
    done, = callbacks
    return done


@pytest.mark.parametrize("late", [False, True])
def test_initial_fit_belongs_to_new(win, monkeypatch, late):
    w = win
    pid = _new(w)
    done = _queue_fit(w, monkeypatch, pid, initial=True)
    if late:
        w._undo()
        done()
        assert not profiles.ProfileStore().has(pid)
    else:
        done()
        assert w.bands[0].gain == 4
        _tips(w, "Create Profile “New”")
        w._undo()
        assert not w.store.has(pid)
        w._redo()
        assert w.current_pid == pid and w.bands[0].gain == 4


def test_undo_creation_after_switching_device(win):
    w = win
    before = w.graphs["one"]
    pid = _new(w)
    w.node = "other"
    w._seen_final[w.node] = True
    w._load_profile(gui.CLEAN_ID)
    w._undo()
    assert w.current_pid == gui.CLEAN_ID and w.graphs["one"] == before
    assert profiles.ProfileStore().bindings == {"one": "a"}
    w._redo()
    assert w.current_pid == gui.CLEAN_ID
    assert profiles.ProfileStore().bindings == {"one": pid}


def test_no_op_during_debounce_keeps_redo(win):
    w = win
    w._on_view_changed(_bands(2), True)
    w._undo()
    w._on_view_changed(_bands(1), True)
    _available(w, False, True)
    w.activate_action("win.redo", None)
    assert w.bands[0].gain == 2
    w._undo()
    w._on_view_changed(_bands(3), True)
    _available(w, True, False)


def test_editing_a_builtin_forks_once(win):
    w = win
    w.store.profiles["factory"] = dict(w.store.get("a"), id="factory",
                                       builtin=True, path=None)
    w._load_profile("factory")
    w._on_view_changed(_bands(3), True)
    pid = w.current_pid
    assert pid != "factory"
    w._undo()
    assert w.current_pid == "factory" and not w.store.has(pid)
    _available(w, False, True)
    w._redo()
    assert w.current_pid == pid and w.bands[0].gain == 3


def test_first_target_on_default_creates_a_profile(win):
    w = win
    w._load_profile(gui.CLEAN_ID)
    w._add_target("FR")
    assert w.ch_keys == ["FR"] and not w.store.pins_for("one")
    pid = w.current_pid
    _available(w, True, False)
    w._on_view_changed(_bands(3), True)
    w._undo()
    assert w.current_pid == pid and not w.bands
    w._undo()
    assert w.current_pid == gui.CLEAN_ID and not w.store.has(pid)
    w._redo()
    w._redo()
    assert w.current_pid == pid and w.bands[0].gain == 3


def test_switching_profiles_while_disconnected_keeps_the_aux_layout(win):
    w = win
    w.sinks[0]["channels"] = ["AUX0", "AUX1", "AUX2"]
    w.store.pin_channel("one", "AUX1", "FR")
    w._load_profile("a")
    assert w.ch_map == {"AUX0": None, "AUX1": "FL", "AUX2": None}
    assert w._held()["one"][1] == [None, "FL", None]
    w.sinks = []
    w._load_profile(gui.CLEAN_ID)
    w._load_profile("a")
    assert w.store.pins_for("one") == {"AUX1": "FR"}
    assert w._held()["one"][1] == [None, "FL", None]
    assert w.store.slots_for("one") == w._held()["one"][1]


def test_an_unrouted_empty_target_does_not_turn_stereo_into_mono(win):
    w = win
    w.sinks[0]["channels"] = ["FL", "SL", "AUX0"]
    w.store.save_user({"id": "b", "name": "B", "ch_keys": ["FL", "FR"],
                       "channels": {"FL": {"bands": _bands(2)}, "FR": {"bands": []}}})
    w._load_profile("b")
    assert w.ch_map == {"FL": "FL", "SL": None, "AUX0": None}
    assert w._held()["one"][1] == ["FL", "SL", None]
    assert w._held()["one"][1] == w.store.slots_for("one")
    assert w.graphs["one"].count("gain = 2") == 1


@pytest.mark.parametrize("edit", ["band", "balance", "import", "drag", "floor"])
def test_default_first_edit_has_a_target_and_one_undo_step(win, edit):
    w = win
    w.sinks[0]["channels"] = ["AUX5", "AUX6", "AUX8"]
    w._load_profile(gui.CLEAN_ID)
    assert not w.tabs.keys and not w.slots
    w._on_view_changed([], True)
    w._on_balance_changed(0)
    assert w.current_pid == gui.CLEAN_ID
    _available(w, False, False)
    if edit == "band":
        w.view._on_add()
    elif edit == "balance":
        w.view.grid.get_child_at(3, 0).set_value(-1.25)
    elif edit == "import":
        w._apply_rew_import([gui.eq.Band.from_dict(_bands(4)[0])])
    elif edit == "drag":
        w._on_view_changed(_bands(2), False)
        w._land_save()
        w._on_view_changed(_bands(4), True)
    else:
        w.floor_btn.set_active(True)
    pid = w.current_pid
    assert pid != gui.CLEAN_ID
    assert w.tabs.keys == ["FL"] and w.tabs.selected == "FL"
    assert list(w.slots) == ["FL"]
    assert w.store.get(pid)["ch_keys"] == ["FL"]
    w._flush_pending_save()
    disk = profiles.ProfileStore()
    p = disk.get(pid)
    assert p["name"] == "Custom EQ" and list(p["channels"]) == ["FL"]
    assert not disk.get(gui.CLEAN_ID)["channels"]
    assert not disk.pins_for("one") and disk.slots_for("one") == [None] * 3
    if edit == "balance":
        assert p["channels"]["FL"]["balance"] == -1.25
    elif edit == "floor":
        assert p["floor_hz"] == gui.eq.FLOOR_SEED_HZ
    elif edit == "band":
        assert p["channels"]["FL"]["bands"] == w.view.get_bands()
        assert len(w.bands) == 1
    else:
        assert p["channels"]["FL"]["bands"] == _bands(4)
    w._undo()
    assert w.current_pid == gui.CLEAN_ID and not w.tabs.keys
    assert not profiles.ProfileStore().has(pid)
    _available(w, False, True)
    w._redo()
    assert w.current_pid == pid and w.tabs.keys == ["FL"]
    assert profiles.ProfileStore().get(pid) == p


def _enable_measure(w):
    w.sinks[0].update(desc="M62", final=True)
    w._pw.sinks = w.sinks
    w._pw.sources = []
    w._pw.last_dump = []
    w._pw.subscribe = lambda cb: lambda: None
    w._pw.input_subs = []
    def watch(cb):
        w._pw.input_subs.append(cb)
        return lambda: w._pw.input_subs.remove(cb)
    w._pw.subscribe_input_levels = watch
    w._pw.start = lambda: None


def _close_measure(measure):
    measure.close()
    # Measure schedules a second reload on idle.
    ctx = GLib.MainContext.default()
    while ctx.pending():
        ctx.iteration(False)


def test_measure_cannot_replay_the_deletion_of_its_profile(win):
    w = win
    _enable_measure(w)
    w._on_balance_changed(-1)
    _delete(w, "a")
    w._undo()
    _tips(w, "Change Balance (FL)", "Delete Profile “A”")
    w._edit_profile(w.store.get("a"))
    m = w._measure_win
    _tips(w)
    w._redo()  # even a direct call must respect the boundary
    w._undo()
    assert w.store.has("a") and w.slots["FL"]["balance"] == -1
    m._busy = True
    m.close()
    assert w._measure_win is m
    _tips(w)
    m._busy = False
    _close_measure(m)
    _tips(w, "Change Balance (FL)", "Delete Profile “A”")
    w._redo()
    assert not w.store.has("a")


def test_measure_routing_uses_its_own_part_of_the_timeline(win):
    w = win
    _enable_measure(w)
    w._on_view_changed(_bands(3), True)  # save timer is still pending
    w._edit_profile(w.store.get("a"))
    m = w._measure_win
    _tips(w)
    m._assign_outputs("one", ("FL", "FR"), {"FL": None})
    _tips(w, "Change Output Routing")
    w._on_measure()                     # present the same window again
    assert w._measure_win is m
    _tips(w, "Change Output Routing")
    w._undo()
    _tips(w, None, "Change Output Routing")
    assert not w.store.pins_for("one")
    assert m.routing.positions["FL"] == "FL"
    assert m._mapped_targets == {"FL": "FL"}
    w._undo()
    assert w.bands[0].gain == 3
    w._redo()
    assert m.routing.positions["FL"] is None
    assert not m._mapped_targets
    w._undo()
    _close_measure(m)
    _tips(w, "Edit Filter (FL)", "Change Output Routing")
    w._edit_profile(w.store.get("a"))
    _tips(w)
    w._redo()
    assert not w.store.pins_for("one")
    _close_measure(w._measure_win)
    w._undo()
    assert w.bands[0].gain == 1
    w._redo()
    w._redo()
    assert w.bands[0].gain == 3 and w.store.pins_for("one") == {"FL": None}


def test_measure_header_follows_the_session_and_locks_during_a_run(win):
    w = win
    _enable_measure(w)
    w._on_balance_changed(-1)
    w._edit_profile(w.store.get("a"))
    m = w._measure_win

    def check(undo, redo):
        _available(w, undo, redo)
        for button, main in ((m.undo_btn, w.undo_btn), (m.redo_btn, w.redo_btn)):
            assert button.get_ancestor(Adw.HeaderBar) is not None
            assert button.get_sensitive() == main.get_sensitive()
            assert button.get_tooltip_text() == main.get_tooltip_text()

    check(False, False)
    m._assign_outputs("one", ("FL", "FR"), {"FR": None})
    check(True, False)
    assert m.undo_btn.get_tooltip_text() == "Undo Change Output Routing (Ctrl+Z)"
    m._assign_outputs("one", ("FL", "FR"), {"FL": None})
    m.undo_btn.emit("clicked")
    check(True, True)
    assert m.redo_btn.get_tooltip_text() == "Redo Change Output Routing (Ctrl+Shift+Z)"
    assert w.store.pins_for("one") == {"FR": None}

    m._busy = True
    m._set_row_sensitive(False)
    check(False, False)
    for name in ("undo", "redo"):
        m.activate_action("measure." + name, None)
        getattr(w, "_" + name)()
        assert w.store.pins_for("one") == {"FR": None}
    m._busy = False
    m._set_row_sensitive(True)
    check(True, True)
    m.redo_btn.emit("clicked")
    check(True, False)
    assert not m._mapped_targets
    _close_measure(m)
    assert not m.activate_action("measure.undo", None)
    _tips(w, "Change Output Routing")


def test_measure_shortcuts_leave_text_and_dialogs_alone(win):
    w = win
    _enable_measure(w)
    w._edit_profile(w.store.get("a"))
    m = w._measure_win
    keys = {s.get_trigger().to_string(): s.get_action()
            for c in m.observe_controllers() if isinstance(c, Gtk.ShortcutController)
            for s in c if isinstance(s.get_action(), Gtk.CallbackAction)}

    def press(accel):
        key = Gtk.ShortcutTrigger.parse_string(accel).to_string()
        return keys[key].activate(Gtk.ShortcutActionFlags.EXCLUSIVE, m, None)

    m._assign_outputs("one", ("FL", "FR"), {"FL": None})
    m.name_row.grab_focus()
    assert not press("<Control>z")
    assert not m._mapped_targets
    m.tabs.widget("FL").grab_focus()
    for accel in ("<Control><Shift>z", "<Control>y"):
        assert press("<Control>z")
        assert m._mapped_targets == {"FL": "FL"}
        m.name_row.grab_focus()
        assert not press(accel)
        m.tabs.widget("FL").grab_focus()
        assert press(accel)
        assert not m._mapped_targets
    dialog = Adw.AlertDialog(heading="Test")
    dialog.add_response("close", "Close")
    dialog.present(m)
    assert not press("<Control>z")
    assert not m._mapped_targets
    dialog.force_close()
    _close_measure(m)


def test_new_keeps_creation_before_the_session(win):
    w = win
    _enable_measure(w)
    w._on_balance_changed(-1)
    w._on_measure()
    m = w._measure_win
    _tips(w)
    w._undo()
    assert w.slots["FL"]["balance"] == -1
    _close_measure(m)
    pid = w.current_pid
    assert pid != "a"
    w._undo()
    assert not w.store.has(pid) and w.current_pid == "a"
    assert w.slots["FL"]["balance"] == -1
    w._undo()
    assert w.slots["FL"]["balance"] == 0


def test_first_real_measure_edit_replaces_hidden_redo(win):
    w = win
    _enable_measure(w)
    w._on_view_changed(_bands(3), True)
    w._undo()
    w._edit_profile(w.store.get("a"))
    m = w._measure_win
    _tips(w)
    m._assign_outputs("one", ("FL", "FR"), {"FR": None})
    _tips(w, "Change Output Routing")
    _close_measure(m)
    _tips(w, "Change Output Routing")
    w._undo()
    w._redo()
    _tips(w, "Change Output Routing")
    assert w.bands[0].gain == 1


def test_measure_new_can_undo_to_birth_and_redo_across_close(win):
    w = win
    _enable_measure(w)
    w._on_measure()
    m = w._measure_win
    pid = m.edit_pid
    assert w.store.has(pid) and w.store.binding_for("one") == "a"
    assert m.ch_keys == ["FL", "FR"]
    _tips(w)
    m.name_row.set_text("M62 left")
    m.name_row.set_text("Desk")
    _tips(w, "Rename Profile")
    m.name_row.emit("entry-activated")
    m._add_pair("FC")
    _tips(w, "Add Target FC")
    m.undo_btn.emit("clicked")
    m.undo_btn.emit("clicked")
    _tips(w, None, "Rename Profile")
    assert m.ch_keys == ["FL", "FR"] and m.name_row.get_text() == "M62"
    assert profiles.ProfileStore().get(pid)["name"] == "M62"
    m.redo_btn.emit("clicked")
    _close_measure(m)
    assert w.current_pid == pid
    _tips(w, "Rename Profile", "Add Target FC")
    w._undo()
    _tips(w, "Create Profile “M62”", "Rename Profile")
    w._undo()
    assert w.current_pid == "a" and not w.store.has(pid)
    w._redo()
    w._redo()
    w._redo()
    assert w.current_pid == pid and w.tabs.keys == ["FL", "FR", "FC"]
    assert profiles.ProfileStore().get(pid)["name"] == "Desk"


def test_measure_rename_closes_as_one_step_and_noop_keeps_redo(win):
    w = win
    _enable_measure(w)
    w._edit_profile(w.store.get("a"))
    m = w._measure_win
    m.name_row.set_text("Test")
    m.undo_btn.emit("clicked")  # before Enter or focus loss
    assert m.name_row.get_text() == "A"
    _tips(w, None, "Rename Profile")
    m.name_row.set_text("  A ")
    m.name_row.emit("entry-activated")
    _tips(w, None, "Rename Profile")
    m.redo_btn.emit("clicked")
    m.name_row.set_text("Different")
    m.name_row.set_text("Final")
    _close_measure(m)
    assert w.store.get("a")["name"] == "Final"
    w._undo()
    assert w.profile_button.get_label() == "Test"
    w._undo()
    assert w.profile_button.get_label() == "A"
    _tips(w, None, "Rename Profile")


def test_measure_target_order_session_and_inactive_profile(win):
    w = win
    _enable_measure(w)
    keys = ["FL", "FC", "FR"]
    w.store.save_user({"id": "b", "name": "B", "ch_keys": keys,
                       "channels": {k: {"bands": []} for k in keys}})
    before = dict(w.graphs)
    w._edit_profile(w.store.get("b"))
    m = w._measure_win
    session = m.session
    m._select_channel(1)
    _tips(w)
    m._del_pair()
    assert m.tabs.keys == ["FL", "FR"] and m.tabs.selected == "FR"
    _tips(w, "Delete Target FC")
    m.undo_btn.emit("clicked")
    assert m.tabs.keys == keys and m.tabs.selected == "FR"
    assert m._key_of(m._selected_ch) == "FR" and m.session is session
    m.redo_btn.emit("clicked")
    assert m._mapped_targets == {"FL": "FL", "FR": "FR"}
    m._add_pair("SL")
    m.name_row.set_text("Other")
    m._assign_outputs("one", ("FL", "FR"), {"FR": None})
    _tips(w, "Change Output Routing")
    m.undo_btn.emit("clicked")
    _tips(w, "Rename Profile", "Change Output Routing")
    _close_measure(m)
    for expected in (["FL", "FR", "SL"], ["FL", "FR"], keys):
        w._undo()
        assert profiles.ProfileStore().get("b")["ch_keys"] == expected
        assert w.current_pid == "a" and w.store.bindings == {"one": "a"}
        assert w.graphs == before and not w.store.pins_for("one")
    assert w.store.get("b")["name"] == "B"


def test_measure_target_undo_keeps_new_data_and_never_orphans_a_take(win):
    w = win
    _enable_measure(w)
    w._edit_profile(w.store.get("a"))
    m = w._measure_win
    m._add_pair("FR")
    assert w.tabs.keys == m.tabs.keys == ["FL", "FR"]
    measurement = {"takes": [{"channel": "FL", "id": "one"}]}
    w.store.save_user(dict(w.store.get("a"), measurement=measurement))
    w._undo()
    assert w.tabs.keys == m.tabs.keys == ["FL"]
    assert w.store.get("a")["measurement"] == measurement
    w._redo()
    passport = {"FR": {"rungs": [{"level": 0.2}]}}
    w.store.save_user(dict(w.store.get("a"), passport=passport))
    w._update_undo_buttons()
    _available(w, False, False)
    w._undo()
    assert m.ch_keys == ["FL", "FR"]
    _close_measure(m)
    w._undo()
    assert w.tabs.keys == ["FL", "FR"]
    assert profiles.ProfileStore().get("a")["passport"] == passport


def test_measure_fit_preferences_and_drag_survive_reopen(win):
    w = win
    _enable_measure(w)
    w._edit_profile(w.store.get("a"))
    m = w._measure_win
    original = m.bands_spin.get_value_as_int()
    m.bands_spin.set_value(15)
    _tips(w, "Change Band Count")
    m._range_plot = (10, 0, 500, 60)
    start = m._freq_to_x(m.fit_lo)
    gesture = SimpleNamespace(get_start_point=lambda: (True, start, 0))
    m._range_drag_begin(gesture, start, 0)
    for f in (30, 45, 70):
        m._range_drag_update(gesture, m._freq_to_x(f) - start, 0)
    m._range_drag_end(gesture, 0, 0)
    _tips(w, "Change EQ Range")
    assert m.fit_lo == pytest.approx(70) and not m._lo_auto and m._hi_auto
    m.undo_btn.emit("clicked")
    _tips(w, "Change Band Count", "Change EQ Range")
    assert m._lo_auto and m._hi_auto and m.fit_lo == 20
    m.undo_btn.emit("clicked")
    assert m.bands_spin.get_value_as_int() == original
    assert "fit_prefs" not in w.store.get("a")
    m.redo_btn.emit("clicked")
    m.redo_btn.emit("clicked")
    _close_measure(m)
    w._edit_profile(w.store.get("a"))
    m = w._measure_win
    _tips(w)
    assert m.bands_spin.get_value_as_int() == 15
    assert m.fit_lo == pytest.approx(70) and not m._lo_auto and m._hi_auto
    _close_measure(m)
    w._on_balance_changed(-1)
    w._land_save()
    assert profiles.ProfileStore().get("a")["fit_prefs"]["bands"] == 15
    w._undo()
    w._undo()
    assert w.store.get("a")["fit_prefs"] == {"bands": 15}
    w._undo()
    assert "fit_prefs" not in profiles.ProfileStore().get("a")


def test_measure_late_fit_waits_for_the_next_window_to_close(win, monkeypatch):
    w = win
    _enable_measure(w)
    w.store.save_user({"id": "b", "name": "B", "channels": {}})
    done = _queue_fit(w, monkeypatch, "a", initial=False)
    w._edit_profile(w.store.get("b"))
    m = w._measure_win
    done()
    _tips(w)
    assert w.bands[0].gain == 1
    m._add_pair("SL")
    _tips(w, "Add Target SL")
    _close_measure(m)
    _tips(w, "Fit Correction")
    assert w.bands[0].gain == 4
    w._undo()
    assert w.bands[0].gain == 1
    _tips(w, "Add Target SL", "Fit Correction")


def test_measure_auto_fit_and_its_parameters_undo_separately(win, monkeypatch):
    from perdeviceeq import refit

    w = win
    _enable_measure(w)
    w.store.save_user({"id": "b", "name": "B", "ch_keys": ["FL"],
                       "channels": {"FL": {"bands": _bands(2)}}})
    w._edit_profile(w.store.get("b"))
    m = w._measure_win
    m.bands_spin.set_value(15)
    _close_measure(m)

    def fitted(source, **kwargs):
        out = dict(source, fit={"params": {"bands": 15}},
                   channels={"FL": {"bands": _bands(4)}})
        out.pop("fit_prefs")
        return out

    monkeypatch.setattr(refit, "refit_profile", fitted)
    monkeypatch.setattr(gui, "threading", SimpleNamespace(
        Thread=lambda target, daemon: SimpleNamespace(start=target)))
    w._start_profile_fit("b", bands=15)
    ctx = GLib.MainContext.default()
    while ctx.pending():
        ctx.iteration(False)
    _tips(w, "Fit Correction")
    assert w.store.get("b")["fit"]["params"] == {"bands": 15}
    w._undo()
    _tips(w, "Change Band Count", "Fit Correction")
    b = w.store.get("b")
    assert b["fit_prefs"] == {"bands": 15} and "fit" not in b
    assert b["channels"]["FL"]["bands"] == _bands(2)
    w._undo()
    assert "fit_prefs" not in w.store.get("b")
    w._redo()
    w._redo()
    b = profiles.ProfileStore().get("b")
    assert "fit_prefs" not in b and b["channels"]["FL"]["bands"] == _bands(4)
    assert w.current_pid == "a" and w.bands[0].gain == 1


def test_measure_takes_chevron(win):
    from perdeviceeq.measure_session import TakeRecord

    _enable_measure(win)
    win._edit_profile(win.store.get("a"))
    m = win._measure_win
    page = m._page
    button, rev = page["chevron"], page["takes_rev"]
    assert not button.get_visible()
    assert not page["graph"].get_visible() and not page["actions"].get_visible()
    m._on_takes_face()
    assert rev.get_reveal_child()

    freqs = m.session.freqs
    m.session.adopt_take("FL", TakeRecord(
        1, "FL", freqs, freqs * 0, delay_ms=0, snr_db=45, peak_dbfs=-3,
        clipped=0, repaired=0, wav_path=None))
    m._rebuild_page()
    assert isinstance(button, Gtk.Button) and button.get_visible()
    assert button.has_css_class("flat") and button.get_focusable()
    assert button.get_icon_name() == "pan-up-symbolic"
    assert button.get_tooltip_text() == "Collapse Takes"
    assert page["graph"].get_visible() and page["actions"].get_visible()
    button.emit("clicked")
    assert not rev.get_reveal_child()
    assert button.get_icon_name() == "pan-down-symbolic"
    assert button.get_tooltip_text() == "Expand Takes"
    assert page["graph"].get_visible() and page["actions"].get_visible()
    assert not page["graph"].is_ancestor(rev)
    assert not page["actions"].is_ancestor(rev)
    m._rebuild_page()
    assert not rev.get_reveal_child()
    m._on_takes_face()
    assert rev.get_reveal_child() and button.get_icon_name() == "pan-up-symbolic"

    m.session.discard("FL", 1)
    m._rebuild_page()
    assert not button.get_visible()
    assert not page["graph"].get_visible() and not page["actions"].get_visible()
    _close_measure(m)


def test_custom_eq_survives_opening_and_closing_measure(win):
    w = win
    _enable_measure(w)
    w._load_profile(gui.CLEAN_ID)
    w._on_view_changed(_bands(2), True)
    pid = w.current_pid
    # Reopen before the second edit's save timer fires.
    w._on_view_changed(_bands(4), True)
    w._edit_profile(w.store.get(pid))
    measure = w._measure_win
    assert measure.tabs.keys == ["FL"]
    assert measure.edit_prof["channels"]["FL"]["bands"] == _bands(4)
    _close_measure(measure)
    assert w._measure_win is None
    assert w.tabs.keys == ["FL"] and w.view.get_bands() == _bands(4)
    assert profiles.ProfileStore().get(pid)["channels"] == {"FL": {"bands": _bands(4)}}
    assert w.graphs["one"].count("gain = 4") == 2


def test_blank_user_profile_can_undo_the_implicit_target(win):
    w = win
    pid = _new(w)
    w._on_view_changed(_bands(4), True)
    assert w.current_pid == pid and w.cur_ch == "FL"
    w._undo()
    assert w.current_pid == pid and w.tabs.keys == []
    assert not profiles.ProfileStore().get(pid)["channels"]
    w._redo()
    assert w.tabs.keys == ["FL"] and w.view.get_bands() == _bands(4)


def _place(w, output, pos):
    w._route_outputs(w._dev(), w.sink_keys, {output: pos})


def test_two_buses_share_one_editor_and_routing_does_not_edit_it(win):
    w = win
    w.sinks[0]["channels"] = ["AUX5", "AUX6", "AUX8"]
    w._load_profile("a")
    assert w.tabs.keys == ["FL"] and len(w.bands) == 1
    _place(w, "AUX5", "FL")
    _place(w, "AUX6", "FL")
    _place(w, "AUX8", "FR")
    assert w.tabs.keys == ["FL"]
    w._on_view_changed(_bands(3), True)
    assert w.graphs["one"].count("gain = 3") == 3
    pins = w.store.pins_for("one")
    w.activate_action("win.target-add", GLib.Variant("s", "FR"))
    assert w.tabs.keys == ["FL", "FR"] and w.cur_ch == "FR"
    assert w.graphs["one"].count("gain = 3") == 2
    assert w.store.pins_for("one") == pins
    w._on_balance_changed(-1.25)
    w._land_save()
    body = w._working_body()
    w.routing.toggle.emit("clicked")
    w.routing.buttons["AUX5"].emit("clicked")
    w.routing.quick["FR"].emit("clicked")
    assert w.cur_ch == "FR" and w.tabs.keys == ["FL", "FR"]
    assert w._working_body() == body
    assert w._meter_chains()[2] == [-1.25, 0.0, -1.25]
    assert w.graphs["one"].count("gain = 3") == 1
    assert w.store.slots_for("one") == ["FR", "FL", "FR"]
    _place(w, "AUX6", None)
    w.tabs.widget("FL").set_active(True)
    assert w.cur_ch == "FL" and w.bands[0].gain == 3
    assert w._auto_preamp_db() == 0
    assert w._working_body() == dict(body, preamp=0.0)
    assert profiles.ProfileStore().get("a")["channels"] == body["channels"]


def test_target_lifetime_and_navigation_are_independent_of_outputs(win):
    w = win
    _place(w, "FR", None)
    w._add_target("FR")
    w._add_target("AUX2")
    w._add_target("FR")
    assert w.tabs.keys == ["FL", "FR"]
    assert w._target_del.get_sensitive()
    w.tabs.widget("FL").set_active(True)
    assert w._target_del.get_sensitive()
    w._remove_target()
    _answer_target(w, "cancel", "1 filter")
    assert w.tabs.keys == ["FL", "FR"]
    w.tabs.widget("FR").set_active(True)
    w._target_del.emit("clicked")
    assert profiles.ProfileStore().get("a")["ch_keys"] == ["FL"]
    w._undo()
    assert w.tabs.keys == ["FL", "FR"]
    w._undo()
    assert w.tabs.keys == ["FL"]
    w._redo()
    w._redo()
    assert w.tabs.keys == ["FL"] and w.store.pins_for("one") == {"FR": None}


def _answer_target(owner, response, *words):
    dialog = owner.get_visible_dialog()
    assert dialog.get_default_response() == dialog.get_close_response() == "cancel"
    assert dialog.get_response_appearance("delete") == Adw.ResponseAppearance.DESTRUCTIVE
    for word in words:
        assert word in dialog.get_body().replace("\u00a0", " ")
    dialog.emit("response", response)
    dialog.close()


@pytest.mark.parametrize("kind,word", [("balance", "-1.00 dB"), ("measurement", "1 take"),
                                        ("passport", "level map")])
def test_no_accidental_removal_of_balance_take_or_level_map(win, kind, word):
    w = win
    w._add_target("FR")
    if kind == "balance":
        w._on_balance_changed(-1.0)   # pending when x is pressed
    else:
        p = w.store.get("a")
        data = ({"takes": [{"channel": "FR", "id": "abc"}]} if kind == "measurement"
                else {"FR": {"rungs": [{"level": .2}]}})
        w.store.save_user(dict(p, **{kind: data}))
    assert w._target_del.get_sensitive()
    w._remove_target()
    _answer_target(w, "cancel", word, "FL correction", "all assigned outputs")
    assert w.ch_keys == ["FL", "FR"]
    _tips(w, "Change Balance (FR)" if kind == "balance" else "Add Target FR")


def test_target_deletion_preserves_routing_and_updates_the_playing_graph(win):
    w = win
    w.sinks[0]["channels"] = ["FL", "FR", "SL", "AUX1"]
    w.store.pin_channel("one", "SL", None)
    w.store.pin_channel("one", "AUX1", "FR")
    w.store.save_user({"id": "a", "name": "A", "ch_keys": ["FL", "FR"],
                       "channels": {"FL": {"bands": _bands(2)},
                                    "FR": {"bands": _bands(3), "balance": -0.75}}})
    w._load_profile("a")
    original, pins = w.store.get("a"), dict(w.store.pins_for("one"))
    w._on_tab_pick("FR")
    w._target_del.emit("clicked")
    assert w.get_visible_dialog().get_heading() == "Delete target FR?"
    _answer_target(w, "delete", "1 filter", "-0.75 dB", "FL correction")
    _tips(w, "Delete Target FR")
    assert w.tabs.keys == ["FL"] and w._held()["one"][1] == ["FL", "FL", None, "FL"]
    assert w.graphs["one"].count("gain = 2") == 3
    w._undo()
    assert w.tabs.keys == ["FL", "FR"] and profiles.ProfileStore().get("a") == original
    assert w._held()["one"][1] == ["FL", "FR", None, "FR"]
    w._redo()
    assert w.tabs.keys == ["FL"] and w.store.pins_for("one") == pins
    assert w.get_visible_dialog() is None


def test_last_target_deletion_keeps_the_profile_and_undo_restores_the_fit(win):
    w = win
    old = w.store.get("a")
    w.store.save_user(dict(old, fit={"edited": False, "output_sha256": profiles.playback_sha256(old)}))
    before = w.store.get("a")
    w._remove_target()
    assert "all assigned outputs" not in w.get_visible_dialog().get_body()
    _answer_target(w, "delete", "no targets left")
    assert w.current_pid == "a" and not w.tabs.keys and not w._target_del.get_sensitive()
    assert w.store.get("a")["fit"]["edited"]
    w._undo()
    assert w.tabs.keys == ["FL"] and w.store.get("a") == before
    w._redo()
    assert not w.ch_keys and not w.store.get("a")["channels"]


def test_cancel_on_a_builtin_does_not_create_a_copy(win):
    w = win
    factory = w.store.profiles["factory"] = dict(w.store.get("a"), id="factory",
                                                   builtin=True, path=None)
    w._load_profile("factory")
    saved = set(w.store.profiles)
    w._remove_target()
    _answer_target(w, "cancel", "custom copy")
    assert set(w.store.profiles) == saved
    _tips(w)
    w._remove_target()
    _answer_target(w, "delete", "custom copy")
    pid = w.current_pid
    assert w._editable(pid) and not w.tabs.keys and w.store.get("factory") == factory
    w._undo()
    assert not w.store.has(pid) and w.current_pid == "factory" and w.tabs.keys == ["FL"]
    w._redo()
    assert w.current_pid == pid and not w.tabs.keys


def test_confirmation_cannot_follow_a_profile_switch(win):
    w = win
    before = w.store.get("a")
    w._remove_target()
    w._load_profile(gui.CLEAN_ID)
    _answer_target(w, "delete", "1 filter")
    assert w.store.get("a") == before and not w.ch_keys
    _tips(w)


def test_route_changes_leave_default_and_profile_history_alone(win):
    w = win
    w._load_profile(gui.CLEAN_ID)
    _place(w, "FR", None)
    _place(w, "FL", "SL")
    assert w.current_pid == gui.CLEAN_ID and not w.tabs.keys
    assert w.store.pins_for("one") == {"FR": None, "FL": "SL"}
    w._on_view_changed(_bands(3), True)
    assert w._held()["one"][1] == ["FL", None]
    w._undo()
    assert w.current_pid == gui.CLEAN_ID
    assert w.store.pins_for("one") == {"FR": None, "FL": "SL"}


def test_overlay_and_order_survive_swapped_outputs(win):
    w = win
    w.store.save_user({"id": "b", "name": "B", "ch_keys": ["FR", "FL"],
                       "channels": {"FL": {"bands": _bands(2)}, "FR": {"bands": []}}})
    w._load_profile("b")
    _place(w, "FL", "FR")
    _place(w, "FR", "FL")
    w._canvas = {"curves": {"FL": {"f": [100], "meas": [3], "spread": [1]}},
                 "band": {}}
    assert w._overlay_curve()[1] == [3]
    assert w.tabs.keys == ["FR", "FL"]
    assert w._working_body()["ch_keys"] == ["FR", "FL"]
    assert w._held()["one"][1] == ["FR", "FL"]


def test_history_cannot_orphan_a_new_level_map(win):
    w = win
    w._add_target("FR")
    passport = {"FR": {"rungs": [{"level": .2}]}}
    w.store.save_user(dict(w.store.get("a"), passport=passport))
    w._undo()
    assert w.tabs.keys == ["FL", "FR"]
    assert profiles.ProfileStore().get("a")["passport"] == passport


def test_route_undo_distinguishes_unassigned_from_the_device_default(win):
    w = win
    w._load_profile(gui.CLEAN_ID)
    _place(w, "FR", None)
    _place(w, "FR", "FL")
    assert w.current_pid == gui.CLEAN_ID and not w.tabs.keys
    w.undo_btn.emit("clicked")
    assert profiles.ProfileStore().pins_for("one") == {"FR": None}
    assert w._positions() == {"FL": "FL", "FR": None}
    w.activate_action("win.undo", None)
    assert w._positions() == {"FL": "FL", "FR": "FR"}
    disk = profiles.ProfileStore()
    assert not disk.pins_for("one") and not disk.map_for("one")
    _available(w, False, True)
    _place(w, "FR", "FR")   # already the default
    _place(w, "missing", None)
    _available(w, False, True)
    w._redo()
    assert w._positions()["FR"] is None
    w._redo()
    assert w._positions()["FR"] == "FL"
    assert w.current_pid == gui.CLEAN_ID and not w.tabs.keys
    assert not w.store.binding_for("one")


def test_routing_settles_a_pending_fork_and_keeps_the_profile_intact(win):
    w = win
    w._load_profile(gui.CLEAN_ID)
    w._on_view_changed(_bands(4), True)
    pid = w.current_pid
    _place(w, "FR", None)
    assert w.graphs["one"].count("gain = 4") == 1
    w._undo()
    assert w.current_pid == pid and w.graphs["one"].count("gain = 4") == 2
    w._undo()
    assert w.current_pid == gui.CLEAN_ID and not w.store.has(pid)
    _available(w, False, True)
    w._redo()
    assert w.current_pid == pid and w.store.pins_for("one") == {}
    w._redo()
    assert w.store.pins_for("one") == {"FR": None}
    assert profiles.ProfileStore().get(pid)["channels"]["FL"]["bands"] == _bands(4)


def test_route_replay_uses_the_profile_playing_now_and_keeps_its_tab(win):
    w = win
    _place(w, "FR", "FL")  # both positions need the same curve in A
    assert w.ch_map == {"FL": "FL", "FR": "FL"}
    w.store.save_user({"id": "b", "name": "B", "ch_keys": ["FL", "FR"],
                       "channels": {"FL": {"bands": _bands(2)},
                                    "FR": {"bands": _bands(6)}}})
    w._load_profile("b")
    w.tabs.widget("FR").set_active(True)
    assert w.preamp == -2
    w._undo()
    assert w.current_pid == "b" and w.cur_ch == "FR"
    assert w.preamp == -6 and w.ch_map["FR"] == "FR"
    assert w.graphs["one"].count("gain = 6") == 1
    w._redo()
    assert w.current_pid == "b" and w.tabs.selected == "FR"
    assert w.preamp == -2 and w.ch_map["FR"] == "FL"
    assert w.graphs["one"].count("gain = 2") == 2
    assert profiles.ProfileStore().get("b")["channels"]["FR"]["bands"] == _bands(6)


def test_routing_after_a_device_switch_replays_on_the_original_jack(win, monkeypatch):
    w = win
    jack = ["one#phones"]
    monkeypatch.setattr(gui.pw_backend, "live_device_key", lambda n: jack[0])
    w._load_profile("a")
    _place(w, "FR", None)
    jack[0] = "one#line"
    w._load_profile("a")
    current = w.graphs["one#line"]
    w._undo()
    assert not w.store.pins_for("one#phones")
    assert w.graphs["one#phones"].count("gain = 1") == 2
    assert w.graphs["one#line"] == current
    w._redo()
    assert w.graphs["one#phones"].count("gain = 1") == 1
    assert w.store.pins_for("one#phones") == {"FR": None}
    assert w.graphs["one#line"] == current and not w.store.pins_for("one#line")
    assert w._positions() == {"FL": "FL", "FR": "FR"}


def test_routing_tags_group_select_and_clear_without_editing_default(win):
    w = win
    w.sinks[0].update(desc="M62", channels=["AUX5", "AUX6", "AUX8"],
                      gain=(.3, "hardware"))
    w._pw.sinks = w.sinks
    w._load_profile(gui.CLEAN_ID)
    r = w.routing
    assert not r.panel.get_reveal_child() and w.level_strip.get_visible()
    r.toggle.emit("clicked")
    assert not r.actions.get_visible()
    assert set(r.options) == {None, *gui.eq.TARGETS}
    assert not r.destinations.get_sensitive() and not r.remove_buttons
    for key in ("AUX5", "AUX6"):
        r.buttons[key].emit("clicked")
    assert r.preview.get_text() == "AUX5, AUX6"
    assert not r.options[None].get_sensitive()
    _available(w, False, False)
    r.quick["FL"].emit("clicked")
    assert r.positions == {"AUX5": "FL", "AUX6": "FL", "AUX8": None}
    assert set(r.remove_buttons) == {"AUX5", "AUX6"}
    assert not r.destinations.get_sensitive()
    r.buttons["AUX6"].emit("clicked")
    assert not r.quick["FL"].get_sensitive()
    r.buttons["AUX8"].emit("clicked")
    assert r.quick["FL"].get_sensitive()
    r.options["SL"].emit("clicked")
    assert r.positions == {"AUX5": "FL", "AUX6": "SL", "AUX8": "SL"}
    assert w.current_pid == gui.CLEAN_ID and not w.tabs.keys
    w._undo()
    assert r.positions == {"AUX5": "FL", "AUX6": "FL", "AUX8": None}
    r.buttons["AUX6"].emit("clicked")
    r.toggle.emit("clicked")
    assert not r.panel.get_reveal_child() and w.level_strip.get_visible()
    assert w.level_strip.get_value() == 30
    assert not gui.load_ui_state()["routing_card"]
    r.toggle.emit("clicked")
    assert not r.destinations.get_sensitive()
    _available(w, True, True)
    w._redo()
    r.buttons["AUX5"].emit("clicked")
    r.buttons["AUX8"].emit("clicked")
    r.remove_buttons["AUX6"].emit("clicked")
    assert r.positions == {"AUX5": "FL", "AUX6": None, "AUX8": "SL"}
    w._undo()
    assert r.positions["AUX6"] == "SL"
    for button in r.buttons.values():
        button.emit("clicked")
    r.options[None].emit("clicked")
    assert not r.remove_buttons and not any(r.positions.values())
    w._undo()
    assert r.positions == {"AUX5": "FL", "AUX6": "SL", "AUX8": "SL"}


def test_routing_selection_follows_the_device_and_survives_a_profile_switch(win):
    w = win
    r = w.routing
    r.toggle.emit("clicked")
    r.buttons["FL"].emit("clicked")
    w._load_profile(gui.CLEAN_ID)
    assert r.buttons["FL"].get_active()
    r.clear.emit("clicked")
    assert not r.destinations.get_sensitive()
    r.buttons["FR"].emit("clicked")
    assert r._key_press(None, gui.Gdk.KEY_Escape, 0, 0)
    assert not r.buttons["FR"].get_active()
    r.buttons["FL"].emit("clicked")
    old = r.remove_buttons["FL"]
    w.sinks.append(dict(name="two", desc="DAC", channels=["FL", "FR"]))
    w._seen_final["two"] = True
    w.node = "two"
    w._load_profile("a")
    assert r.device == "two" and not r.destinations.get_sensitive()
    old.emit("clicked")
    assert not w.store.pins_for("one") and not w.store.pins_for("two")
    r.buttons["FR"].emit("clicked")
    w.sinks[-1]["channels"] = ["FR", "AUX5"]
    w._follow_device()
    assert list(r.positions) == ["FR", "AUX5"]
    assert not r.destinations.get_sensitive()
    _available(w, False, False)


def test_routing_header_lines_up_with_correction_and_taste(win):
    r = win.routing
    scale = win.level_strip
    scale.set_state(.27)

    def bounds(widget, card):
        ok, rect = widget.compute_bounds(card)
        assert ok
        return rect

    def center(icon, card):
        rect = bounds(icon, card)
        return rect.get_x() + rect.get_width() / 2

    for width, opened in ((600, False), (726, True)):
        if opened:
            r.toggle.emit("clicked")
        for card in (r, win.device_card, win.taste_card):
            height = card.measure(Gtk.Orientation.VERTICAL, width)[0]
            card.allocate(width, height, -1, None)
        x = center(r.toggle, r)
        for card in (win.device_card, win.taste_card):
            assert center(card._chevron, card) == x
        title = r.get_first_child().get_first_child()
        assert title.get_text() == "Device"
        left = bounds(title, r).get_x()
        assert left == bounds(win.device_card._header, win.device_card).get_x()
        assert left == bounds(win.taste_card._header, win.taste_card).get_x()
        assert bounds(scale, r).get_x() >= left + title.get_width()
    assert not isinstance(r.panel.get_child().get_first_child(), Gtk.Separator)


def test_flat_chevrons_toggle_only_their_own_card(win):
    r = win.routing
    cards = [(r.toggle, r.panel.get_reveal_child, "routing_card"),
             (win.device_card._chevron, win.device_card.get_expanded, "device_card"),
             (win.taste_card._chevron, win.taste_card.get_expanded, "taste_card")]
    before = [opened() for _, opened, _ in cards]
    for i, (button, opened, key) in enumerate(cards):
        assert button.has_css_class("flat") and button.get_focusable()
        assert not isinstance(button, Gtk.ToggleButton)
        for expected in (not before[i], before[i]):
            button.emit("clicked")
            assert opened() == gui.load_ui_state()[key] == expected
            assert button.get_icon_name() == ("pan-up-symbolic" if expected
                                              else "pan-down-symbolic")
            assert button.get_tooltip_text()
            states = before.copy()
            states[i] = expected
            assert [read() for _, read, _ in cards] == states
    _available(win, False, False)


def test_output_actions_appear_below_the_selection_without_moving_tags(win):
    r = win.routing
    r.toggle.emit("clicked")
    assert r.panel.get_reveal_child() and not r.actions.get_visible()

    def tag_positions():
        height = r.measure(Gtk.Orientation.VERTICAL, 600)[0]
        r.allocate(600, height, -1, None)
        return [b.compute_bounds(r)[1].get_y() for b in r.buttons.values()]

    before = tag_positions()
    r.buttons["FL"].emit("clicked")
    assert r.actions.get_visible() and r.clear.get_label() == "Deselect (1)"
    assert tag_positions() == before
    assert r.actions.compute_bounds(r)[1].get_y() > max(before)
    r.buttons["FR"].emit("clicked")
    assert r.clear.get_label() == "Deselect (2)" and tag_positions() == before
    r.clear.grab_focus()
    r.clear.emit("clicked")
    assert not r.actions.get_visible() and win.get_focus() is r.buttons["FL"]
    r.buttons["FR"].emit("clicked")
    r.buttons["FR"].emit("clicked")
    assert not r.actions.get_visible()
    r.toggle.emit("clicked")
    assert not r.panel.get_reveal_child()
    _available(win, False, False)


def test_routing_grid_aligns_five_columns_and_wraps_at_its_measured_width(win):
    w = win
    keys = ["AUX%d" % n for n in range(1, 11)]
    w.sinks[0]["channels"] = keys
    w._load_profile("a")
    r = w.routing
    r.toggle.emit("clicked")
    w._route_outputs("one", keys, dict(zip(keys, gui.eq.TARGETS)))
    grid = r.groups.get_first_child()
    assert not grid.get_next_sibling()  # no empty Unassigned section
    minimum, natural = grid.measure(Gtk.Orientation.HORIZONTAL, -1)[:2]

    def layout(width):
        height = grid.measure(Gtk.Orientation.VERTICAL, width)[0]
        grid.allocate(width, height, -1, None)
        points = []
        for key in keys:
            ok, bounds = r.buttons[key].compute_bounds(grid)
            assert ok
            points.append((bounds.get_x(), bounds.get_y()))
        return points

    wide = layout(natural)
    assert len({x for x, y in wide}) == 5
    assert len({y for x, y in wide}) == 2
    assert [x for x, y in wide[:5]] == [x for x, y in wide[5:]]
    assert len({y for x, y in layout(minimum)}) == len(keys)


def test_batch_route_and_auto_reach_the_backend_once(win, monkeypatch):
    w = win
    w.sinks[0]["channels"] = ["AUX5", "AUX6", "AUX8"]
    w._load_profile("a")
    calls = []
    monkeypatch.setattr(w._pw, "publish_graph",
                        lambda key, value: calls.append((key, value)))
    monkeypatch.setattr(w._pw, "clear_graph",
                        lambda key: calls.append((key, None)))
    w.routing.toggle.emit("clicked")
    w.routing.buttons["AUX5"].emit("clicked")
    w.routing.buttons["AUX6"].emit("clicked")
    assert not calls
    w.routing.quick["FL"].emit("clicked")
    assert w.preamp == -1 and len(calls) == 1
    assert calls[0][1].count("gain = 1") == 2
    w._undo()
    assert w.preamp == 0 and calls[1:] == [("one", None)]
    _available(w, False, True)
    w._redo()
    assert w.preamp == -1 and calls[2:] == calls[:1]
    w._undo()
    _place(w, "AUX8", "FR")
    _available(w, True, False)
    assert w.store.pins_for("one") == {"AUX8": "FR"}


def test_measure_groups_outputs_in_one_step_while_another_profile_plays(win):
    w = win
    w.sinks[0]["channels"] = ["AUX5", "AUX6", "AUX8"]
    _enable_measure(w)
    w.store.pin_channel("one", "AUX8", "FR")
    w._load_profile("a")
    w.store.save_user({"id": "b", "name": "Measured", "ch_keys": ["FL", "FR"],
                       "channels": {"FL": {"bands": _bands(9)}, "FR": {"bands": []}}})
    before = w.graphs["one"]
    w._edit_profile(w.store.get("b"))
    measure = w._measure_win
    r = measure.routing
    assert isinstance(r, gui.RoutingCard)
    assert not r.actions.get_visible()
    assert not r.panel.get_reveal_child() and measure.vol_spin.get_visible()
    r.toggle.emit("clicked")
    assert not w.routing.panel.get_reveal_child()
    for output in ("AUX5", "AUX6"):
        r.buttons[output].emit("clicked")
    measure._select_channel(1)
    assert r.actions.get_visible() and r.clear.get_label() == "Deselect (2)"
    assert r.preview.get_text() == "AUX5, AUX6"
    assert measure._via_output.get_text() == "AUX8"
    assert w.graphs["one"] == before
    _available(w, False, False)
    r.quick["FL"].emit("clicked")
    assert w.current_pid == "a" and measure.edit_pid == "b"
    assert w.store.pins_for("one") == {"AUX5": "FL", "AUX6": "FL", "AUX8": "FR"}
    assert w.routing.positions == r.positions
    assert measure._selected_ch == 1
    measure._select_channel(0)
    assert measure._via_picker.get_label() == "Sweep via…"
    assert w.graphs["one"].count("gain = 1") == 3
    grouped = w.graphs["one"]
    _close_measure(measure)
    assert w.current_pid == "a" and w.graphs["one"] == grouped
    w._undo()
    assert w.graphs["one"] == before
    assert w.store.pins_for("one") == {"AUX8": "FR"}
    _available(w, False, True)
    w._redo()
    assert w.graphs["one"] == grouped and w.current_pid == "a"
    assert profiles.ProfileStore().get("b")["channels"]["FL"]["bands"] == _bands(9)


def test_measure_routing_on_an_empty_profile_does_not_create_targets(win):
    w = win
    w.sinks[0]["channels"] = ["AUX%d" % i for i in range(1, 11)]
    _enable_measure(w)
    w.store.save_user({"id": "b", "name": "Empty", "ch_keys": [], "channels": {}})
    w._edit_profile(w.store.get("b"))
    m = w._measure_win
    r = m.routing
    r.toggle.emit("clicked")
    assert len(r.buttons) == 10 and not r.remove_buttons
    r.buttons["AUX5"].emit("clicked")
    r.quick["FL"].emit("clicked")
    r.buttons["AUX8"].emit("clicked")
    r.quick["FR"].emit("clicked")
    r.buttons["AUX10"].emit("clicked")
    r.options["FC"].emit("clicked")
    assert not m.ch_keys and not m._via.get_visible()
    assert w.store.pins_for("one") == {"AUX5": "FL", "AUX8": "FR", "AUX10": "FC"}
    _close_measure(m)
    assert not w.store.get("b")["channels"]
    w._edit_profile(w.store.get("b"))
    m = w._measure_win
    assert m.routing.panel.get_reveal_child()
    assert not w.routing.panel.get_reveal_child()
    m.activate_action("measure.pair-add", GLib.Variant("s", "FL"))
    assert m.ch_keys == ["FL"] and m._mapped_targets == {"FL": "AUX5"}
    assert m.routing.positions["AUX10"] == "FC"
    _close_measure(m)


def test_measure_reroutes_only_selected_outputs_and_refreshes_sweep_via(win):
    w = win
    w.sinks[0]["channels"] = ["AUX5", "AUX6", "AUX7", "AUX8"]
    _enable_measure(w)
    w.store.pin_channel("one", "AUX5", "FL")
    w._load_profile("a")
    w._edit_profile(w.store.get("a"))
    m = w._measure_win
    r = m.routing
    r.toggle.emit("clicked")
    assert m._via_output.get_text() == "AUX5"
    tab = m.tabs.widget("FL")
    m.tabs.set_status("FL", "3", "done")
    r.buttons["AUX6"].emit("clicked")
    r.quick["FL"].emit("clicked")
    assert set(r.remove_buttons) == {"AUX5", "AUX6"}
    assert m._via_picker.get_label() == "Sweep via…"
    m.activate_action("measure.sweep-via", GLib.Variant("(sss)", ("one", "FL", "AUX6")))
    r.buttons["AUX8"].emit("clicked")
    r.quick["FR"].emit("clicked")
    assert m._mapped_targets == {"FL": "AUX6"}
    assert m.tabs.widget("FL") is tab  # keep the take count and status
    r.buttons["AUX6"].emit("clicked")
    r.buttons["AUX7"].emit("clicked")
    m._busy = True
    m._set_row_sensitive(False)
    assert not r.panel.is_sensitive()
    r.quick["FR"].emit("clicked")
    r.remove_buttons["AUX5"].emit("clicked")
    assert w.store.pins_for("one") == {"AUX5": "FL", "AUX6": "FL", "AUX8": "FR"}
    m._busy = False
    m._set_row_sensitive(True)
    assert r.panel.is_sensitive()
    r.quick["FR"].emit("clicked")
    assert r.positions == {"AUX5": "FL", "AUX6": "FR", "AUX7": "FR", "AUX8": "FR"}
    assert m._via_output.get_text() == "AUX5" and not m._via_picker.get_visible()
    assert not m._sweep_choices
    r.remove_buttons["AUX5"].emit("clicked")
    assert not m._mapped_targets and m._via_output.get_text() == "—"
    assert m._via_label.get_visible() and "under Output" in m._via.get_tooltip_text()
    assert m.ch_keys == ["FL"] and w.store.get("a")["channels"]["FL"]["bands"] == _bands(1)
    _close_measure(m)
    w._undo()
    assert w.routing.positions["AUX5"] == "FL"
    w._undo()
    assert w.routing.positions == {"AUX5": "FL", "AUX6": "FL", "AUX7": None, "AUX8": "FR"}


def test_sweep_via_is_local_to_the_target_and_leaves_playback_alone(win):
    w = win
    w.sinks[0]["channels"] = ["AUX5", "AUX6", "AUX7", "AUX8"]
    _enable_measure(w)
    pins = {"AUX5": "FL", "AUX6": "FL", "AUX8": "FR"}
    for out, pos in pins.items():
        w.store.pin_channel("one", out, pos)
    w._load_profile("a")
    w.store.save_user({"id": "b", "name": "Measured", "ch_keys": ["FL", "FR"],
                       "channels": {"FL": {"bands": _bands(9)}, "FR": {"bands": []}}})
    before = w.graphs["one"]
    w._edit_profile(w.store.get("b"))
    m = w._measure_win
    assert m._via_picker.get_label() == "Sweep via…"
    assert not m._via_label.get_visible()
    menu = m._via_picker.get_menu_model()
    choices = [menu.get_item_attribute_value(i, "target", None)
               for i in range(menu.get_n_items())]
    assert [v.unpack() for v in choices] == [("one", "FL", "AUX5"),
                                             ("one", "FL", "AUX6")]
    m._source_present = lambda: True
    m._mic_gone = False
    m.mic_of = {0: 0, 1: 0}
    m._update_pult()
    assert not m.play_btn.get_sensitive() and not m.relevel_btn.get_sensitive()
    errors = []
    m._error = errors.append
    for level in (False, True):
        m._start_measure(0, level)
    assert len(errors) == 2 and all("Sweep via" in error for error in errors)
    m.activate_action("measure.sweep-via", choices[1])
    assert m._via_label.get_visible() and m._via_picker.get_label() == "AUX6"
    assert m._mapped_targets == {"FL": "AUX6", "FR": "AUX8"}
    assert m.play_btn.get_sensitive() and m.relevel_btn.get_sensitive()
    m._busy = True
    m.activate_action("measure.sweep-via", choices[0])
    m._busy = False
    assert m._play_map()["FL"] == "AUX6"
    m._select_channel(1)
    assert m._via_output.get_text() == "AUX8" and not m._via_picker.get_visible()
    m.activate_action("measure.sweep-via", choices[0])  # stale FL action
    m._select_channel(0)
    assert m._via_picker.get_label() == "AUX6"
    assert w.store.pins_for("one") == pins and w.graphs["one"] == before
    _close_measure(m)
    _available(w, False, False)
    w._edit_profile(w.store.get("b"))
    assert w._measure_win._play_map()["FL"] is None
    _close_measure(w._measure_win)


def test_measure_card_follows_its_own_device_and_clears_stale_selections(win):
    w = win
    _enable_measure(w)
    w.sinks.append(dict(name="two", desc="Interface", channels=["AUX5", "AUX6"],
                        final=True))
    w.store.save_user({"id": "b", "name": "B", "ch_keys": ["FL"],
                       "channels": {"FL": {"bands": _bands(4)}}})
    w.store.set_binding("two", "b")
    before = w.graphs["one"]
    w._edit_profile(w.store.get("b"))
    m = w._measure_win
    r = m.routing
    assert r.device == "two" and w.routing.device == "one"
    r.toggle.emit("clicked")
    r.buttons["AUX5"].emit("clicked")
    other = w.sinks.pop()
    m._reconcile_sink(w._pw)
    assert not r.toggle.get_visible() and not r.positions
    assert not r.destinations.get_sensitive()
    w.sinks.append(other)
    m._reconcile_sink(w._pw)
    assert not r.buttons["AUX5"].get_active()
    r.buttons["AUX6"].emit("clicked")
    r.quick["FL"].emit("clicked")
    assert w.store.pins_for("two") == {"AUX6": "FL"}
    assert not w.store.pins_for("one") and w.graphs["one"] == before
    assert m._mapped_targets == {"FL": "AUX6"}
    _close_measure(m)
    w._undo()
    assert not w.store.pins_for("two")
    assert w.node == "one" and w.graphs["one"] == before


def test_adding_the_last_target_keeps_focus_in_the_card(win):
    w = win
    _enable_measure(w)
    keys = gui.eq.TARGETS[:-1]
    w.store.save_user({"id": "b", "name": "Multi", "ch_keys": keys,
                       "channels": {k: {"bands": []} for k in keys}})
    w._edit_profile(w.store.get("b"))
    m = w._measure_win
    m._add_btn.grab_focus()
    m.activate_action("measure.pair-add", GLib.Variant("s", gui.eq.TARGETS[-1]))
    assert not m._add_btn.get_sensitive()
    assert m.get_focus() is m.tabs.widget(m.tabs.selected)
    assert m.tabs.keys == gui.eq.TARGETS
    _close_measure(m)


def test_playback_scale_follows_the_sink_without_writing_back(win, monkeypatch):
    w = win
    s = w.level_strip
    assert isinstance(s, Gtk.Scale)
    now = [10.]
    monkeypatch.setattr(gui.level_strip, "monotonic", lambda: now[0])
    writes = []
    w._pw.sinks = w.sinks
    w._pw.set_volume = lambda n, v: writes.append((n, v))
    w.sinks[0]["gain"] = (.3542, "software")
    w._sync_loss()
    assert s.get_visible() and s.get_value() == pytest.approx(35.42)
    assert s._regions == () and not writes
    s.set_state_flags(Gtk.StateFlags.ACTIVE, False)
    for value in (44.5, 50, 60):
        s.set_value(value)
    now[0] += 3
    w._sync_loss()
    assert w._loss_vol == .60 and s.get_value() == 60
    s.unset_state_flags(Gtk.StateFlags.ACTIVE)
    w._sync_loss(True)
    assert w._loss_retry is not None and s.get_value() == 60
    GLib.source_remove(w._loss_retry)
    now[0] += 1
    w.sinks[0]["gain"] = .59
    w._retry_loss()
    assert w._loss_vol == .59 and s.get_value() == 59
    assert writes == [("one", .445), ("one", .50), ("one", .60)]
    s.emit("move-slider", Gtk.ScrollType.STEP_RIGHT)
    assert writes[-1] == ("one", .60)
    w.node = "two"
    w.sinks.append({"name": "two", "gain": (0., "hardware")})
    w._sync_loss()
    assert s.get_visible() and s.get_value() == 0
    w.sinks[-1]["gain"] = None
    w._sync_loss()
    assert not s.get_visible() and len(writes) == 4


def test_volume_marks_loss_and_incomplete_coverage_independently(win):
    s = win.level_strip
    s.set_state(.5, .6, .8)
    assert s._regions == (("loss", .6, .8), ("both", .8, 1.))
    assert s.get_tooltip_text().splitlines() == [
        "Output falls short from 60%", "Level map incomplete above 80%"]
    s.set_limits(.8, .8)
    assert s._regions == (("both", .8, 1.),)
    s.set_limits(.9, .8)
    assert s._regions == (("unknown", .8, .9), ("both", .9, 1.))
    s.set_limits(None, .8)
    assert s._regions == (("unknown", .8, 1.),)
    s.set_limits(.7, None)
    assert s._regions == (("loss", .7, 1.),)
    s.set_limits(0., 0.)
    assert s._regions == (("both", 0., 1.),)
    s.set_limits(1., 1.)
    assert s._regions == () and s.get_value() == 50
    assert s.get_tooltip_text() == "Playback volume"


@pytest.mark.parametrize("order", [("FL", "FR"), ("FR", "FL")])
def test_volume_capture_limit_is_independent_of_map_order(win, monkeypatch, order):
    w = win
    maps = {ch: [{"level": .8, "mag_db": [0.],
                  "stopped_by": "capture" if ch == "FR" else "rungs"}]
            for ch in order}
    p = {"measurement": {"grid": {"f_lo": 20, "ppo": 12},
                         "sessions": {"headroom": maps}}}
    monkeypatch.setattr(w.store, "get", lambda pid: p)
    monkeypatch.setattr(w, "_delivered_db", lambda f: {"FR": [0.], "FL": [0.]})
    assert w._unknown_from() == .8
    assert w._unknown_from({"FR": [6.], "FL": [-12.]}) == pytest.approx(.8 * 10 ** (-.1))
    assert w._unknown_from({"FR": [-12.], "FL": [6.]}) is None
    maps["FR"][0]["stopped_by"] = "rungs"
    assert w._unknown_from() is None


def test_volume_limits_refresh_at_the_same_sink_level(win, monkeypatch):
    w = win
    s = w.level_strip
    w._pw.sinks = w.sinks
    w.sinks[0]["gain"] = (1.2, "software")
    writes = []
    w._pw.set_volume = lambda n, v: writes.append((n, v))
    w._sync_loss()
    assert s.get_value() == 100 and s._maximum_label == 120
    assert w._loss_vol == 1.2
    w.sinks[0]["gain"] = .35
    w._sync_loss()
    assert s._maximum_label == 100
    with monkeypatch.context() as m:
        m.setattr(w, "_unknown_from", lambda: .75)
        w._sync_view_curves()
        assert s._regions == (("unknown", .75, 1.),)
    w._sync_view_curves()
    assert s._regions == () and s.get_value() == 35 and not writes


def test_volume_keeps_the_graphs_loss_above_the_last_rung(win, monkeypatch):
    # A prepared map with a bass deficit, then a microphone limit.
    w = win
    w._pw.sinks = w.sinks
    w.sinks[0]["gain"] = .93
    grid = {"f_lo": 20, "ppo": 12}
    last = {"level": .656, "mag_db": [0., 0.], "stopped_by": "capture"}
    p = {"measurement": {"grid": grid, "sessions": {"headroom": {"FL": [last]}}}}
    monkeypatch.setattr(w.store, "get", lambda pid: p)
    monkeypatch.setattr(w, "_delivered_db", lambda f: {"FL": gui.np.zeros(len(f))})
    steps = [(.515, gui.np.array([2., 0.])), (.656, gui.np.array([10.7, 0.]))]
    w._loss_cache = (gui.np.array([20., 21.2]), {"FL": steps})
    w._sync_loss()
    assert w.view._loss == [10.7, 0.]
    strip = w.level_strip
    assert strip.get_value() == 93
    start, overlap = strip._regions
    assert start[0] == "loss" and start[1] == pytest.approx(.515, abs=.001)
    assert start[2] == .656
    assert overlap == ("both", .656, 1.)
    assert w.view.advice.get_visible() and w.view._headroom

    w.sinks[0]["gain"] = None
    w._sync_loss()
    assert w.view._loss is None and w.view._headroom is None
    assert not w.view.advice.get_visible()


def test_target_redo_never_discards_unconfirmed_measurements(win):
    w = win
    w._remove_target()
    _answer_target(w, "delete", "1 filter")
    w._undo()
    passport = {"FL": {"rungs": [{"level": 0.2}]}}
    w.store.save_user(dict(w.store.get("a"), passport=passport))
    w._redo()
    assert w.tabs.keys == ["FL"] and w.store.get("a")["passport"] == passport


def test_failed_target_write_keeps_the_step_available(win, monkeypatch):
    w = win
    errors = []

    def fail(_):
        raise OSError("disk full")
    monkeypatch.setattr(w, "_profile_save_error", lambda owner, e: errors.append(str(e)))
    with monkeypatch.context() as patch:
        patch.setattr(w.store, "save_user", fail)
        w._remove_target()
        _answer_target(w, "delete", "1 filter")
    assert w.tabs.keys == ["FL"]
    _tips(w)
    w._remove_target()
    _answer_target(w, "delete", "1 filter")
    with monkeypatch.context() as patch:
        patch.setattr(w.store, "save_user", fail)
        w._undo()
    assert not w.tabs.keys and errors == ["disk full", "disk full"]
    _tips(w, "Delete Target FL")
    w._undo()
    assert w.tabs.keys == ["FL"] and w.bands[0].gain == 1
