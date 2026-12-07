"""The capture gain a run is measured at: what the pre-flight puts on
the card before the first sweep, kept for the run and carried by its
records. Real MeasureWindow methods over a stub self; they need gi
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


def _window(routes):
    """The microphone card open on column 0 with the fader at 30%, on
    a two-column input standing at 10% and 50%."""
    w = types.SimpleNamespace()
    src = {"id": 41, "name": "mic", "gains": [0.1, 0.5],
           "routes": routes}
    w._selected_source = lambda: src
    w._take_gain_col = 0
    w._take_gain = 0.3
    w.mic_col = 0
    w._gain_set = {}
    w._gain_kind = "hardware"
    w._run_gains = None
    for name in ("_column_cubics", "_write_gain"):
        setattr(w, name, getattr(M, name).__get__(w))
    w._run_gain = lambda col: M._run_gain(w, col)
    return w


ROUTE = [{"name": "analog-input", "active": True,
          "channel_volumes": [0.001, 0.125]}]


def test_the_pre_flight_keeps_what_it_put_on_every_column(monkeypatch):
    """A Route takes every column at once: the one in view gets the
    fader, the other what the window holds for it. Both are what the
    run is measured at."""
    wrote = []
    monkeypatch.setattr(pw_backend, "set_route_volumes",
                        lambda route, want: wrote.append(list(want)))
    w = _window(ROUTE)
    w.mic_col = 1  # the editor moved after the press
    M._assert_capture_gain(w)
    assert wrote == [[0.3, 0.5]]
    assert w._run_gains == [0.3, 0.5], (
        "the pre-flight kept %r of the %r it put on"
        % (w._run_gains, wrote[0]))
    assert w._run_gain(0) == [0.3, "hardware"]
    assert w._run_gain(1) == [0.5, "hardware"]


def test_a_node_volume_puts_one_number_on_every_column(monkeypatch):
    wrote = []
    monkeypatch.setattr(pw_backend, "set_gain",
                        lambda nid, cubic: wrote.append((nid, cubic)))
    w = _window([])
    M._assert_capture_gain(w)
    assert wrote == [(41, 0.3)]
    assert w._run_gains == [0.3, 0.3], (
        "the pre-flight kept %r of the 0.3 it put on" % (w._run_gains,))


def test_a_failed_write_claims_nothing(monkeypatch):
    """Then nobody knows where the card stands -- and the run before
    this one says nothing about it either."""
    def fail(route, want):
        raise RuntimeError("pw-cli failed")
    monkeypatch.setattr(pw_backend, "set_route_volumes", fail)
    w = _window(ROUTE)
    w._run_gains = [0.9, 0.9]           # the run before
    M._assert_capture_gain(w)
    assert w._run_gains is None, (
        "a failed write left %r for the run" % (w._run_gains,))
    assert w._run_gain(1) is None


class _Idle:
    @staticmethod
    def idle_add(fn, *a):
        fn(*a)
        return 0


def test_a_take_is_told_the_gain_of_the_column_that_hears_it(monkeypatch):
    """A take read the gain off the graph right after the pre-flight
    had written it, as the node's average. It is now told what was put
    on the column that hears it: FR, heard on column 1, at 50%."""
    told = []

    def take(ch, analyze=None, **k):
        told.append(k.get("capture_gain", "nothing"))
        return None
    monkeypatch.setattr(mw, "GLib", _Idle)
    w = types.SimpleNamespace(
        ch_keys=["FL", "FR"],
        mic_of={0: 0, 1: 1}, _level_only=False, _take_level=0.2,
        _run_gains=[0.1, 0.5], _gain_kind="hardware",
        _assert_entry_route=lambda: None,
        _assert_capture_gain=lambda: None,
        _measure_done=lambda ch, result: None,
        session=types.SimpleNamespace(set_level=lambda v: None,
                                      take=take))
    w._run_gain = lambda col: M._run_gain(w, col)
    w._key_of = lambda ch: M._key_of(w, ch)
    M._measure_worker(w, 1)
    assert told == [[0.5, "hardware"]], (
        "the take was told %r, the pre-flight put column 1 at 50%%"
        % told)
