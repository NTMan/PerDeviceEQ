"""An output a lone target reaches only by spreading is free for the +.

A target spreads over every output when it is the profile's only one
(resolve_slots), but it is measured through one of them. Read as
taken, the rest left the + dead after the x had removed the
second-to-last target: in the real window over the test shims, a
fresh window's FR removed left FL spread over both outputs, the +
said "Every output channel already carries a target", and FR could
come back only once FL had been removed too.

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

    def get(self, pid):
        return None

    def reconcile_map(self, node, prof_keys, sink_keys):
        return dict(self.cmap)

    def pins_for(self, node):
        return dict(self.pins)


def _window(monkeypatch, keys, cmap, pins=None):
    monkeypatch.setattr(pw_backend, "live_device_key", lambda node: node)
    w = types.SimpleNamespace(
        ch_keys=list(keys), _selected_ch=0, edit_pid=None,
        sink_node="sink", _run_target=None, session=None,
        _add_btn=_Button(), _del_btn=_Button())
    w.parent = types.SimpleNamespace(store=_Store(cmap, pins or {}))
    w._pw_output_channels = lambda node: ["FL", "FR"]
    for name in ("_measuring", "_key_of", "_target_is_empty",
                 "_dress_del_button"):
        setattr(w, name,
                (lambda n: lambda *a: getattr(M, n)(w, *a))(name))
    return w


def _offers(menu):
    """{target: [outputs]} as the + menu offers them."""
    got = {}
    if menu is None:
        return got
    for i in range(menu.get_n_items()):
        label = menu.get_item_attribute_value(i, "label", None).get_string()
        sub = menu.get_item_link(i, "submenu")
        got[label] = [sub.get_item_attribute_value(j, "label", None)
                      .get_string() for j in range(sub.get_n_items())]
    return got


def test_an_output_a_lone_target_only_spreads_to_is_free(monkeypatch):
    """FR removed: FL spreads over FR's output too, and is measured
    through its own."""
    w = _window(monkeypatch, ["FL"], {"FL": "FL", "FR": "FL"})
    M._dress_add_button(w)
    assert w._add_btn.live is True, (
        "the + stayed dead: %r" % w._add_btn.tip)
    offers = _offers(w._add_btn.menu)
    assert offers.get("FR") == ["FR"], offers
    assert "FL" not in offers["FR"], "FL's own output was offered"


def test_a_pinned_output_stays_taken_whatever_it_carries(monkeypatch):
    """Two routes for one target, set by a hand: a decision about the
    card, not a spread."""
    w = _window(monkeypatch, ["FL"], {"FL": "FL", "FR": "FL"},
                pins={"FL": "FL", "FR": "FL"})
    M._dress_add_button(w)
    assert w._add_btn.live is False
    assert w._add_btn.tip == "Every output channel already carries a target"


def test_two_targets_on_their_own_outputs_leave_nothing_free(monkeypatch):
    w = _window(monkeypatch, ["FL", "FR"], {"FL": "FL", "FR": "FR"})
    M._dress_add_button(w)
    assert w._add_btn.live is False
