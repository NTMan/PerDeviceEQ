"""The target a take or a level walk is sweeping keeps its output until
the run ends.

On a target with no takes yet the x stayed live through its first
sweep. Removing the target there lost the take -- in the real window,
"Measurement failed: expected str, bytes or os.PathLike object, not
NoneType" and nothing stored -- and moving it to another output with
the + lost it the same way: both rebuild the session the take is
running in.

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

from perdeviceeq import measure_window as mw, pw_backend, sweep_io  # noqa: E402,E501

M = mw.MeasureWindow


class _Button:
    def __init__(self):
        self.live = None
        self.tip = None
        self.menu = None

    def set_sensitive(self, on):
        self.live = on

    def set_tooltip_text(self, text):
        self.tip = text

    def set_menu_model(self, menu):
        self.menu = menu


class _Store:
    def __init__(self):
        self.saved = []

    def get(self, pid):
        return None

    def save_user(self, body):
        self.saved.append(body)

    def reconcile_map(self, node, prof_keys, sink_keys):
        # FL and FR carry the two targets, RL and RR are free
        return {"FL": "FL", "FR": "FR"}


def _window(monkeypatch, run_target):
    """FL selected and empty, FR beside it, two free outputs."""
    monkeypatch.setattr(pw_backend, "live_device_key", lambda node: node)
    w = types.SimpleNamespace(
        ch_keys=["FL", "FR"], n_ch=2, _selected_ch=0, edit_pid=None,
        sink_node="sink", _run_target=run_target,
        _add_btn=_Button(), _del_btn=_Button())
    w.parent = types.SimpleNamespace(store=_Store())
    w.session = types.SimpleNamespace(takes_of=lambda ch: [])
    w._pw_output_channels = lambda node: ["FL", "FR", "RL", "RR"]
    w._measuring = lambda key: M._measuring(w, key)
    w._key_of = lambda ch: M._key_of(w, ch)
    w._target_is_empty = lambda ch: M._target_is_empty(w, ch)
    w._dress_del_button = lambda: M._dress_del_button(w)
    for name in ("_recompute_mic", "_rebuild_map_slots",
                 "_rebuild_session", "_refresh_all"):
        setattr(w, name, lambda *a: None)
    return w


def _offered(menu):
    """The targets the + menu offers an output for."""
    if menu is None:
        return []
    return [menu.get_item_attribute_value(i, "label", None).get_string()
            for i in range(menu.get_n_items())]


def test_the_x_is_dead_on_the_target_being_measured(monkeypatch):
    w = _window(monkeypatch, run_target="FL")
    M._dress_add_button(w)
    assert w._del_btn.live is False, (
        "the x stayed live on FL while FL was being measured")
    assert w._del_btn.tip == "This target is being measured"


def test_the_x_is_live_on_an_empty_target_between_runs(monkeypatch):
    w = _window(monkeypatch, run_target=None)
    M._dress_add_button(w)
    assert w._del_btn.live is True
    assert w._del_btn.tip == "Remove this target"


def test_the_target_being_measured_is_not_removed(monkeypatch):
    w = _window(monkeypatch, run_target="FL")
    M._del_pair(w)
    assert w.ch_keys == ["FL", "FR"], (
        "FL was removed while its sweep was playing")


def test_the_plus_does_not_offer_to_move_the_target_being_measured(
        monkeypatch):
    w = _window(monkeypatch, run_target="FL")
    M._dress_add_button(w)
    offered = _offered(w._add_btn.menu)
    assert "FL" not in offered, (
        "the + offered to move FL to another output during its sweep")
    assert "FR" not in offered
    assert "FC" in offered


def test_the_plus_offers_only_new_targets_between_runs(monkeypatch):
    w = _window(monkeypatch, run_target=None)
    M._dress_add_button(w)
    assert _offered(w._add_btn.menu) == mw.eq.TARGETS[2:]


class _Spin:
    def __init__(self, value):
        self.value = value

    def get_value(self):
        return self.value


class _NoThread:
    def __init__(self, target=None, args=(), daemon=None):
        pass

    def start(self):
        pass


def test_a_run_holds_its_target_from_the_press_to_the_end(monkeypatch):
    """The + and the x are redressed when the row goes dead at the
    press and live again at the end, so the run's target has to be
    set before the first and cleared before the second."""
    monkeypatch.setattr(mw.threading, "Thread", _NoThread)
    monkeypatch.setattr(mw.pw_backend, "live_device_key", lambda node: node)
    seen = []
    w = types.SimpleNamespace(
        mic_col=0, ch_keys=["FL", "FR"], _mapped_targets={"FL": "FL", "FR": "AUX6"},
        _play_map=lambda: {"FR": "AUX6"}, sink_node="sink", _sweep_device="sink",
        _limit_device="sink",
        _limit_percent=35, _limit_readback=(),
        _busy=False, _loud_ack=True,
        _rebuild_ack=False, vol_spin=_Spin(30), gain_spin=_Spin(10),
        mic_of={1: 0}, _sink_gone=False, _mic_gone=False,
        _run_target=None)
    w._map_rungs = lambda: []
    w._measure_worker = lambda: None
    w._selected_source = lambda: {}
    w.cal = {}
    w._source_info = lambda: {}
    w._input_gain_for_run = lambda: 0.1
    w._ensure_session = lambda *a, **k: True
    w._arm_walk = lambda level_only: None
    w._input_jobs = mw._InputJobs()
    w._set_row_sensitive = lambda on: seen.append((on, w._run_target))
    for name in ("_update_pult", "_say", "_error", "_ladder_repaint",
                 "_refresh_all"):
        setattr(w, name, lambda *a: None)
    M._start_measure(w, 1)
    assert w._busy
    assert w._run_output == "AUX6"
    M._measure_done(w, {"error": sweep_io.MeasureCancelled(),
                           "word": None})
    assert w._run_output is None
    assert seen == [(False, "FR"), (True, None)], (
        "the row was redressed with %r" % seen)
