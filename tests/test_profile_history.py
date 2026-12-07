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

from gi.repository import Adw, Gio, Gtk  # noqa: E402
from perdeviceeq import gui, profiles  # noqa: E402


def _bands(gain):
    return [gui.eq.Band("PK", 800, gain, 1, True).to_dict()]


@pytest.fixture
def win(tmp_path, monkeypatch):
    if not Gtk.init_check():
        pytest.skip("needs a display")
    Adw.init()
    monkeypatch.setattr(gui.config, "CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(gui, "FAVORITES_FILE", str(tmp_path / "favorites.json"))
    monkeypatch.setattr(profiles, "CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(profiles, "USER_PROFILES_DIR", str(tmp_path / "profiles"))
    monkeypatch.setattr(profiles, "BINDINGS_FILE", str(tmp_path / "bindings.json"))
    monkeypatch.setattr(profiles, "SYS_PROFILE_DIRS", [])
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
    pid = w.store.save_user({"name": "New", "channels": {}})
    if active:
        w.store.set_binding(w.node, pid)
    w._measure_win = SimpleNamespace(_minted=pid, edit_pid=pid)
    w._on_measure_closed(w._measure_win)
    return pid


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
    w._undo()
    assert not profiles.ProfileStore().has("b") and w.current_pid == "a"
    w._redo()
    assert pdeq.pdeq_pack(profiles.ProfileStore().get("b")) == package.read_text()


@pytest.mark.parametrize("late", [False, True])
def test_initial_fit_belongs_to_new(win, monkeypatch, late):
    from perdeviceeq import refit
    w = win
    pid = _new(w)
    callbacks = []

    def fit(source, **kwargs):
        return dict(source, ch_keys=["FL"], channels={"FL": {"bands": _bands(4)}})

    # Hold the result until either side of Undo, without racing a real worker.
    with monkeypatch.context() as m:
        m.setattr(refit, "refit_profile", fit)
        m.setattr(gui, "threading", SimpleNamespace(
            Thread=lambda target, daemon: SimpleNamespace(start=target)))
        m.setattr(gui, "GLib", SimpleNamespace(idle_add=callbacks.append))
        w._start_profile_fit(pid, initial=True)
    done, = callbacks
    if late:
        w._undo()
        done()
        assert not profiles.ProfileStore().has(pid)
    else:
        done()
        assert w.bands[0].gain == 4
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


def test_first_pair_on_default_creates_a_profile(win):
    w = win
    w._load_profile(gui.CLEAN_ID)
    w._add_pair("FL|FL")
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
