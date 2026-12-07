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


def test_move_on_aux_keeps_the_output_name_and_profile(monkeypatch):
    w = _window(monkeypatch, ["FL", "FR"], {"AUX0": "FL", "AUX1": "FR"})
    w._pw_output_channels = lambda node: ["AUX0", "AUX1", "AUX2"]
    assert M._play_map(w) == {"FL": None, "FR": None}
    M._place_output(w, "AUX2", "FL")
    assert M._play_map(w) == {"FL": "AUX2", "FR": None}
    assert w.parent.store.pins == {"AUX2": "FL"}
    w._busy = True
    M._place_output(w, "AUX2", None)
    assert M._play_map(w)["FL"] == "AUX2"
    w._busy = False
    M._place_output(w, "AUX2", None)
    assert M._play_map(w)["FL"] is None
    assert w.ch_keys == ["FL", "FR"]


def test_stereo_profile_on_ten_aux_channels(monkeypatch):
    w = _window(monkeypatch, [], {}, {"AUX10": "FC"})
    w._pw_output_channels = lambda node: ["AUX%d" % i for i in range(1, 11)]
    w._out_add, w._out_rm = _Button(), _Button()
    w._output_key = None
    w._outputs = types.SimpleNamespace(rebuild=lambda *args: "AUX10")
    w._unplaced = types.SimpleNamespace(set_visible=lambda value: None)
    w._output_row = types.SimpleNamespace(get_first_child=lambda: w._unplaced)
    M._dress_outputs(w)
    assert not w._out_add.live
    w.ch_keys = ["FL", "FR"]
    M._dress_outputs(w)
    assert w._out_add.live
    menu = w._out_add.menu
    assert [menu.get_item_attribute_value(i, "label", None).get_string()
            for i in range(menu.get_n_items())] == w.ch_keys
    for i, channel in enumerate(("AUX5", "AUX8")):
        sub = menu.get_item_link(i, "submenu")
        assert sub.get_n_items() == 9
        target = sub.get_item_attribute_value((4, 7)[i], "target", None)
        assert target.unpack() == (channel, w.ch_keys[i])
        M._place_output(w, *target.unpack())
    assert M._play_map(w) == {"FL": "AUX5", "FR": "AUX8"}
    M._place_output(w, "AUX9", "FC")
    assert w._positions()["AUX9"] is None
    assert w._positions()["AUX10"] == "FC"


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
