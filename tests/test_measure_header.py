"""The same target strip stays in reach in both layouts."""
from pathlib import Path
from types import SimpleNamespace
import time

import pytest

gi = pytest.importorskip("gi")
try:
    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
except ValueError as exc:
    pytest.skip(str(exc), allow_module_level=True)

from gi.repository import Adw, GLib, Gtk  # noqa: E402
from perdeviceeq import chantabs, eq, measure_window as mw  # noqa: E402


def _until(condition):
    end = time.monotonic() + 2
    context = GLib.MainContext.default()
    while time.monotonic() < end:
        context.iteration(False)
        if condition():
            return
        time.sleep(.002)
    assert condition()


def _y(widget, parent):
    ok, bounds = widget.compute_bounds(parent)
    assert ok
    return bounds.get_y()


def test_header_and_name_survive_layout_switch():
    if Gtk.init_check() is False:
        pytest.skip("needs a display")
    Adw.init()
    path = next((Path(__file__).parents[1] / "data").glob("*.Measure.ui"))
    b = Gtk.Builder.new_from_file(str(path))
    name = b.get_object("name_row")
    name.set_text("Long profile name " * 12)
    header = b.get_object("header_bar")
    mw._pin_targets(b)
    row = b.get_object("target_row")
    card = b.get_object("targets_host")
    mic = b.get_object("mic_group")
    mic.set_size_request(-1, 900)
    assert b.get_object("transport").is_ancestor(header)
    win = Adw.Window(default_width=480, default_height=600)
    # A virtual screen can be narrower than the wide layout. Size the
    # content inside a viewport so the window can stay on that screen.
    content = b.get_object("content")
    viewport = Gtk.ScrolledWindow()
    viewport.set_policy(Gtk.PolicyType.EXTERNAL, Gtk.PolicyType.EXTERNAL)
    viewport.set_child(content)
    win.set_content(viewport)
    channel = b.get_object("channel_host")
    channel.set_size_request(-1, 2400)  # a long list of takes
    picked = []
    tabs, more = chantabs.channel_strip(
        row, picked.append, targets=True, inline=True)
    tabs.rebuild(eq.TARGETS)
    for key in tabs.keys:
        tabs.set_status(key, "12", "done")
    try:
        win.present()
        _until(lambda: more.get_mapped())
        assert not row.is_ancestor(header)
        assert not name.is_ancestor(header)
        assert 0 < content.get_width() <= 480
        page = name.get_ancestor(Gtk.ScrolledWindow)
        assert page not in (None, viewport)
        assert channel.get_ancestor(Gtk.ScrolledWindow) == page
        assert card.get_ancestor(Gtk.ScrolledWindow) == page
        scroll = page.get_vadjustment()
        start = _y(card, page)
        assert start > _y(mic, page) + mic.get_height()
        assert start < _y(channel, page)
        scroll.set_value(120)
        _until(lambda: abs(_y(card, page) - (start - 120)) < 2)
        scroll.set_value(start + 400)
        _until(lambda: 0 <= _y(card, page) <= 12)
        pinned = _y(card, page)
        # An input or routing row can change the rig's height above us.
        height = mic.get_height()
        mic.set_size_request(-1, 1050)
        _until(lambda: mic.get_height() > height and abs(_y(card, page) - pinned) < 2)
        mic.set_size_request(-1, 900)
        _until(lambda: mic.get_height() == height and abs(_y(card, page) - pinned) < 2)
        scroll.set_value(scroll.get_upper() - scroll.get_page_size())
        _until(lambda: _y(channel, page) < -1000 and abs(_y(card, page) - pinned) < 2)
        scroll.set_value(0)
        _until(lambda: abs(_y(card, page) - start) < 2)
        scroll.set_value(start + 300)
        _until(lambda: abs(_y(card, page) - pinned) < 2)
        more.popup()
        pop = more.get_popover()
        _until(pop.get_mapped)
        choices = pop.get_child().get_child().get_child()
        choices.get_last_child().emit("clicked")
        assert picked == [eq.TARGETS[-1]]
        assert tabs.selected == picked[0]
        b.get_object("mlv").set_layout_name("wide")
        content.set_size_request(1080, 710)
        _until(lambda: content.get_width() >= 940)
        _until(name.get_mapped)
        left = mic.get_ancestor(Gtk.ScrolledWindow)
        right = channel.get_ancestor(Gtk.ScrolledWindow)
        assert left not in (None, viewport)
        assert right not in (None, viewport, left)
        assert name.get_ancestor(Gtk.ScrolledWindow) == viewport
        assert card.get_ancestor(Gtk.ScrolledWindow) == viewport
        top = _y(card, content)
        assert abs(top - _y(name, content)) < 2
        left.get_vadjustment().set_value(150)
        right.get_vadjustment().set_value(850)
        _until(lambda: _y(channel, content) < -600 and _y(mic, content) < 0)
        assert abs(_y(card, content) - top) < 2
        assert abs(_y(name, content) - top) < 2
        assert tabs.selected == picked[0]
        assert name.get_text() == "Long profile name " * 12
        assert row.get_mapped()
        tabs.rebuild(["FL", "FR"])
        _until(lambda: not more.get_visible())
        b.get_object("mlv").set_layout_name("narrow")
        content.set_size_request(-1, -1)
        _until(lambda: page.get_mapped() and content.get_width() <= 480)
        scroll.set_value(start + 500)
        _until(lambda: abs(_y(card, page) - pinned) < 2)
        assert row.get_mapped() and tabs.keys == ["FL", "FR"]
        assert name.get_text() == "Long profile name " * 12
    finally:
        win.destroy()


def test_unmapped_target_cannot_start_either_sweep():
    errors = []
    w = SimpleNamespace(_busy=False, ch_keys=["FR"], _mapped_targets={},
                        routing=SimpleNamespace(positions={}),
                        _error=errors.append)
    w._output_hint = lambda key: mw.MeasureWindow._output_hint(w, key)
    for level in (False, True):
        mw.MeasureWindow._start_measure(w, 0, level)
    assert len(errors) == 2
    assert all("output" in error for error in errors)
