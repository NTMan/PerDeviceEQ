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
from perdeviceeq import eq, measure_window as mw  # noqa: E402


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
    win.set_content(b.get_object("content"))
    picked = []
    tabs, more = mw.MeasureWindow._channel_strip(
        None, row, picked.append, inline=True)
    tabs.rebuild(eq.TARGETS)
    for key in tabs.keys:
        tabs.set_status(key, "12", "done")
    try:
        win.present()
        _until(lambda: more.get_mapped())
        assert row.is_ancestor(header)
        assert not name.is_ancestor(header)
        assert win.get_width() <= 480
        more.popup()
        pop = more.get_popover()
        _until(pop.get_mapped)
        choices = pop.get_child().get_child().get_child()
        choices.get_last_child().emit("clicked")
        assert picked == [eq.TARGETS[-1]]
        assert tabs.selected == picked[0]
        b.get_object("mlv").set_layout_name("wide")
        win.set_default_size(1080, 710)
        _until(lambda: win.get_width() >= 940 and name.get_mapped())
        assert name.get_text() == "Long profile name " * 12
        assert row.get_mapped()
        tabs.rebuild(["FL", "FR"])
        _until(lambda: not more.get_visible())
    finally:
        win.destroy()


def test_unmapped_target_cannot_start_either_sweep():
    errors = []
    w = SimpleNamespace(_busy=False, ch_keys=["FR"], _mapped_targets=set(),
                        _error=errors.append)
    for level in (False, True):
        mw.MeasureWindow._start_measure(w, 0, level)
    assert len(errors) == 2
    assert all("output" in error for error in errors)
