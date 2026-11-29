"""The audit's keyboard walk (tools/hig_audit.py, rule H9), on small
real windows.

It passed by walking nothing. Both windows were walked where Tab goes
nowhere -- the main one taking no input while the measurement window
lived, the doors of both still open -- and a walk that never took a
step counted as a clean one. Needs gi and a display; a GTK-less
sandbox skips and CI with xvfb judges."""
import importlib.util
import pathlib
import time

import pytest

gi = pytest.importorskip("gi")
try:
    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
except ValueError as e:                        # pragma: no cover
    pytest.skip(str(e), allow_module_level=True)

from gi.repository import Adw, GLib, Gtk       # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "hig_audit", pathlib.Path(__file__).resolve().parent.parent
    / "tools" / "hig_audit.py")
ha = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ha)


def _settle(seconds=0.3):
    ctx = GLib.MainContext.default()
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        ctx.iteration(False)
        time.sleep(0.005)


@pytest.fixture
def win():
    Adw.init()
    w = Adw.Window()
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    for label in ("One", "Two"):
        box.append(Gtk.Button(label=label))
    w.set_content(box)
    yield w
    w.destroy()
    _settle(0.1)


def _dialog(win):
    d = Adw.Dialog()
    d.set_child(Gtk.Button(label="In the dialog"))
    d.present(win)
    _settle(0.1)
    return d


def test_a_window_that_takes_no_input_is_not_walked_clean(win):
    win.present()
    _settle()
    win.set_sensitive(False)
    got = ha._tab_walk(win)
    assert [g["rule"] for g in got] == ["fixture"], (
        "the walk passed a window Tab cannot move in: %r" % got)
    assert got[0]["msg"] == ("the window takes no input, so nothing "
                             "was walked")


def test_a_dialog_in_the_window_is_named(win):
    """A dialog in the window owns its focus: Tab goes round inside it,
    and the old walk reported the window's own buttons as skipped.

    The dialog is simply left open. A dialog closed before its window
    was shown would do -- libadwaita 1.5 leaves it there -- but a newer
    libadwaita does not, and this test failed on his machine for it."""
    win.present()
    _settle()
    _dialog(win)
    got = ha._tab_walk(win)
    assert [g["rule"] for g in got] == ["fixture"], (
        "the walk passed a window with a dialog in it: %r" % got)
    assert got[0]["msg"] == "Dialog is still in it, so nothing was walked"


def test_doors_closed_in_a_shown_window_are_gone_before_the_walk(win):
    d = _dialog(win)
    win.present()
    _settle()
    done = []
    ha._walk_when_ready(win, [d],
                        lambda: done.append(d.get_parent() is None))
    end = time.monotonic() + 5
    while not done and time.monotonic() < end:
        _settle(0.02)
    assert done == [True]
    assert ha._tab_walk(win) == []



def test_a_window_that_is_not_active_is_not_walked():
    """His Alt-Tab to the browser during a run: in a window that is not
    the active one, Tab focuses the first row of a list again and
    again, and the walk reported it as a trap -- "Tab traps in a cycle
    of 1 stops away from the walk's start: ActionRow(Measurement
    mic)". A bare window with one list of two rows does the same."""
    Adw.init()
    w = Adw.Window()
    group = Adw.PreferencesGroup()
    for title in ("Measurement mic", "Output"):
        row = Adw.ActionRow(title=title)
        row.add_suffix(Gtk.Button(label="Pick", valign=Gtk.Align.CENTER))
        group.add(row)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    box.append(Gtk.Button(label="Before"))
    box.append(group)
    w.set_content(box)
    w.present()
    _settle()
    other = Gtk.Window(title="the browser")
    other.present()
    _settle()
    try:
        if w.is_active():
            pytest.skip("this display left the first window active")
        got = ha._tab_walk(w)
    finally:
        other.destroy()
        w.destroy()
        _settle(0.1)
    assert [g["rule"] for g in got] == ["fixture"], (
        "the walk judged a window that is not active: %r" % got)
    assert got[0]["msg"] == ("the window is not active -- another one "
                             "has the keyboard, so nothing was walked")
    assert got[0]["fix"] == "leave the audit's windows alone until it ends"

def test_a_walk_that_reaches_no_stop_is_a_finding():
    """can-focus off on a box keeps Tab out of everything in it, while
    the button inside is still a shown, focusable stop."""
    Adw.init()
    w = Gtk.Window()
    box = Gtk.Box()
    box.set_can_focus(False)
    box.append(Gtk.Button(label="Out of reach"))
    w.set_child(box)
    w.present()
    _settle()
    try:
        got = ha._tab_walk(w)
    finally:
        w.destroy()
        _settle(0.1)
    assert [g["rule"] for g in got] == ["H9"], (
        "a walk that never took a step passed as clean: %r" % got)
    assert got[0]["msg"].startswith(
        "Tab reaches none of the 1 reachable stop: Button(Out of reach)")


def test_a_row_is_named_by_its_title():
    row = Adw.ActionRow(title="Recorded calibrations")
    assert ha._stop_name(row) == "ActionRow(Recorded calibrations)"
