"""A sweep needs a physical position, even for a single target."""

import types

import pytest

gi = pytest.importorskip("gi")
try:
    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
except ValueError as e:      # gi without the typelibs
    pytest.skip(str(e), allow_module_level=True)

from perdeviceeq import measure_window as mw, pw_backend  # noqa: E402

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
    """The map and the pins as the real store answers them."""

    def __init__(self, cmap, pins):
        self.cmap, self.pins = cmap, pins

    def route(self, node, channels, assignments):
        self.pins.update(assignments)
        return True

    def pins_for(self, node):
        return dict(self.pins)


def _window(monkeypatch, keys, cmap, pins=None):
    monkeypatch.setattr(pw_backend, "live_device_key", lambda node: node)
    w = types.SimpleNamespace(
        ch_keys=list(keys), _selected_ch=0, edit_pid=None,
        sink_node="sink", _run_target=None, session=None,
        _sweep_choices={}, _sweep_device=None,
        _add_btn=_Button(), _del_btn=_Button())
    store = _Store(cmap, pins or {})
    w.parent = types.SimpleNamespace(store=store, _route_outputs=store.route)
    w._pw_output_channels = lambda node: ["FL", "FR"]
    for name in ("_measuring", "_key_of", "_target_is_empty",
                 "_dress_del_button"):
        setattr(w, name,
                (lambda n: lambda *a: getattr(M, n)(w, *a))(name))
    w._positions = lambda: M._positions(w)
    w._busy = False
    w._refresh_all = lambda: None
    return w


def test_mono_spread_does_not_redirect_a_right_sweep(monkeypatch):
    w = _window(monkeypatch, ["FR"], {"FL": "FR", "FR": "FR"})
    assert M._play_map(w) == {"FR": "FR"}
    M._dress_add_button(w)
    menu = w._add_btn.menu
    assert menu.get_item_attribute_value(0, "label", None).get_string() == "FL"
    assert menu.get_item_link(0, "submenu") is None


def test_a_pin_stays_put_when_its_target_is_absent(monkeypatch):
    w = _window(monkeypatch, ["FC"], {}, {"FL": "FR", "FR": None})
    assert w._positions() == {"FL": "FR", "FR": None}
    assert M._play_map(w) == {"FC": None}
    w.ch_keys.append("FR")
    assert M._play_map(w) == {"FC": None, "FR": "FL"}


def test_the_profile_plus_does_not_require_a_free_output(monkeypatch):
    w = _window(monkeypatch, ["FL", "FR"], {"FL": "FL", "FR": "FR"})
    M._dress_add_button(w)
    assert w._add_btn.live
    w.ch_keys = list(mw.eq.TARGETS)
    M._dress_add_button(w)
    assert not w._add_btn.live


def test_routing_checks_the_live_device_layout_and_positions(monkeypatch):
    w = _window(monkeypatch, ["FL"], {})
    outputs = ["AUX5", "AUX6", "AUX8"]
    w._pw_output_channels = lambda node: list(outputs)
    w.routing = types.SimpleNamespace(positions=w._positions())
    w._sink_gone = False
    w._refresh_routing = lambda: setattr(w.routing, "positions", w._positions())
    shown = tuple(outputs)
    commits = []
    w._commit_name = lambda: commits.append(dict(w.parent.store.pins))

    def assign(key="sink"):
        M._assign_outputs(w, key, shown, {"AUX5": "FL", "AUX6": "FL"})

    assign("sink#previous-jack")
    outputs.reverse()
    assign()
    outputs.reverse()
    w._sink_gone = True
    assign()
    w._sink_gone = False
    w._busy = True
    assign()
    w._busy = False
    assert not w.parent.store.pins
    w.parent.store.pins["AUX5"] = "FR"  # another edit while the picker is up
    assign()
    assert w.parent.store.pins == {"AUX5": "FR"}
    assert w.routing.positions["AUX5"] == "FR"
    assert commits == []
    assign()
    assert commits == [{"AUX5": "FR"}]  # before the routing edit
    assert w.parent.store.pins == {"AUX5": "FL", "AUX6": "FL"}
    assert M._play_map(w) == {"FL": None}


def test_a_sweep_choice_follows_the_wire_only_on_this_device(monkeypatch):
    pins = {"AUX5": "FL", "AUX6": "FL", "AUX8": "FR"}
    w = _window(monkeypatch, ["FL", "FR"], {}, pins)
    outputs = list(pins)
    w._pw_output_channels = lambda node: outputs
    assert M._play_map(w) == {"FL": None, "FR": "AUX8"}
    w._sweep_choices["FL"] = "AUX6"
    outputs.reverse()
    assert M._play_map(w)["FL"] == "AUX6"
    w.sink_node = "other"
    assert M._play_map(w)["FL"] is None
    w._sweep_choices["FL"] = "AUX6"
    w.parent.store.pins["AUX6"] = None
    assert M._play_map(w)["FL"] == "AUX5"
    w.parent.store.pins["AUX6"] = "FL"
    assert M._play_map(w)["FL"] is None
