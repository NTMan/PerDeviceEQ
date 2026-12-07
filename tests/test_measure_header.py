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


def test_header_and_name_survive_layout_switch():
    if Gtk.init_check() is False:
        pytest.skip("needs a display")
    Adw.init()
    path = next((Path(__file__).parents[1] / "data").glob("*.Measure.ui"))
    b = Gtk.Builder.new_from_file(str(path))
    name = b.get_object("name_row")
    name.set_text("Long profile name " * 12)
    header = b.get_object("header_bar")
    row = b.get_object("transport")
    win = Adw.Window(default_width=480, default_height=600)
    # A virtual screen can be narrower than the wide layout. Size the
    # content inside a viewport so the window can stay on that screen.
    content = b.get_object("content")
    viewport = Gtk.ScrolledWindow()
    viewport.set_policy(Gtk.PolicyType.EXTERNAL, Gtk.PolicyType.EXTERNAL)
    viewport.set_child(content)
    win.set_content(viewport)
    channel = b.get_object("channel_host")
    picked = []
    tabs, more = chantabs.channel_strip(
        row, picked.append, targets=True, inline=True)
    tabs.rebuild(eq.TARGETS)
    for key in tabs.keys:
        tabs.set_status(key, "12", "done")
    try:
        win.present()
        _until(lambda: more.get_mapped())
        assert row.is_ancestor(header)
        assert not name.is_ancestor(header)
        assert 0 < content.get_width() <= 480
        page = name.get_ancestor(Gtk.ScrolledWindow)
        assert page not in (None, viewport)
        assert channel.get_ancestor(Gtk.ScrolledWindow) == page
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
        left = name.get_ancestor(Gtk.ScrolledWindow)
        right = channel.get_ancestor(Gtk.ScrolledWindow)
        assert left not in (None, viewport)
        assert right not in (None, viewport, left)
        assert name.get_text() == "Long profile name " * 12
        assert row.get_mapped()
        tabs.rebuild(["FL", "FR"])
        _until(lambda: not more.get_visible())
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
