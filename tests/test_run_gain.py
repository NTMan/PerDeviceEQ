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
    w._run_source = src
    w._run_col = 0
    w._stop_asked = False
    w._gain_ok = True
    w.mic_cols = [0, 1]
    w._take_gain = 0.3
    w.mic_col = 0
    w._gain_set = {}
    w._run_gains = None
    for name in ("_column_cubics", "_write_gain"):
        setattr(w, name, getattr(M, name).__get__(w))
    w._run_gain = lambda col: M._run_gain(w, col)
    return w


ROUTE = [{"name": "analog-input", "active": True,
          "channel_volumes": [0.001, 0.125]}]


def _readback(monkeypatch, w, levels):
    src = w._run_source
    readings = iter([[src], [dict(src, gains=levels)]])
    monkeypatch.setattr(pw_backend, "list_capture_entries", lambda: next(readings))


def test_the_pre_flight_keeps_what_it_put_on_every_column(monkeypatch):
    """A Route takes every column at once: the one in view gets the
    fader, the other what the window holds for it. Both are what the
    run is measured at."""
    wrote = []
    monkeypatch.setattr(pw_backend, "set_route_volumes",
                        lambda route, want: wrote.append(list(want)))
    w = _window([dict(ROUTE[0], hw_volume=True, volume_base=.25)])
    w.mic_col = 1  # the editor moved after the press
    _readback(monkeypatch, w, [0.3, 0.5])
    M._assert_capture_gain(w)
    assert wrote == [[0.3, 0.5]]
    assert w._run_gains == [0.3, 0.5], (
        "the pre-flight kept %r of the %r it put on"
        % (w._run_gains, wrote[0]))
    assert w._run_gain(0) == [0.3, "analog"]
    assert w._run_gain(1) == [0.5, "analog"]


def test_a_node_volume_puts_one_number_on_every_column(monkeypatch):
    wrote = []
    monkeypatch.setattr(pw_backend, "set_gain",
                        lambda nid, cubic: wrote.append((nid, cubic)))
    w = _window([])
    _readback(monkeypatch, w, [0.3, 0.3])
    M._assert_capture_gain(w)
    assert wrote == [(41, 0.3)]
    assert w._run_gains == [0.3, 0.3], (
        "the pre-flight kept %r of the 0.3 it put on" % (w._run_gains,))


@pytest.mark.parametrize("hardware, base, expected", [
    (True, .25, "analog"), (True, 1., "attenuator"), (False, 1., "software"),
])
def test_unity_gain_uses_the_confirmed_route(monkeypatch, hardware, base, expected):
    w = _window([])
    w._take_gain = 1.
    w._fader_kind = "software"  # the previous UI snapshot
    route = dict(ROUTE[0], hw_volume=hardware, volume_base=base)
    src = dict(w._run_source, gains=[1., 1.], gain=(1., None),
               routes=[dict(route, active=False, hw_volume=not hardware), route])
    readings = iter([[src]])
    monkeypatch.setattr(pw_backend, "list_capture_entries", lambda: next(readings))
    M._assert_capture_gain(w)
    w._fader_kind = None  # a later update cannot change the run
    assert w._run_gain(0) == [1., expected]


def test_a_failed_write_claims_nothing(monkeypatch):
    """Then nobody knows where the card stands -- and the run before
    this one says nothing about it either."""
    def fail(route, want):
        raise RuntimeError("pw-cli failed")
    monkeypatch.setattr(pw_backend, "set_route_volumes", fail)
    w = _window(ROUTE)
    w._run_gains = [0.9, 0.9]           # the run before
    _readback(monkeypatch, w, [0.1, 0.5])
    with pytest.raises(mw.sweep_io.MeasureError, match="pw-cli failed"):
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
        _run_limit=None, _run_target="FR", _run_col=1, _stop_asked=False, _level_only=False, _take_level=0.2,
        _run_gains=[0.1, 0.5], _run_gain_kind="analog",
        _assert_entry_route=lambda: None,
        _assert_capture_gain=lambda: None,
        _measure_done=lambda result: None,
        session=types.SimpleNamespace(set_level=lambda v: None,
                                      capture=take))
    w._run_gain = lambda col: M._run_gain(w, col)
    w._key_of = lambda ch: M._key_of(w, ch)
    M._measure_worker(w)
    assert told == [[0.5, "analog"]], (
        "the take was told %r, the pre-flight put column 1 at 50%%"
        % told)


def test_stuck_zero_aborts_the_sweep_even_if_the_write_succeeds(monkeypatch):
    w = _window(ROUTE)
    w._run_source["gains"] = [0., .5]
    writes, results, played = [], [], []
    monkeypatch.setattr(pw_backend, "list_capture_entries", lambda: [w._run_source])
    monkeypatch.setattr(pw_backend, "set_route_volumes", lambda r, v: writes.append(v))
    monkeypatch.setattr(mw, "GLib", _Idle)
    w._assert_entry_route = lambda: None
    w._assert_capture_gain = M._assert_capture_gain.__get__(w)
    w._measure_done = results.append
    w._level_only = False
    w._take_level = .1
    w._run_target = "FL"
    w.session = types.SimpleNamespace(set_level=played.append)
    M._measure_worker(w)
    assert writes == [[.3, .5]] and not played
    assert isinstance(results[0]["error"], mw.sweep_io.MeasureError)
    assert w._run_gains is None


def test_adaptive_readback_preserves_the_other_column_on_restore_after_stop(monkeypatch):
    route = dict(ROUTE[0], hw_volume=True, volume_base=.25)
    w = _window([route])
    w._run_source["route"] = route
    w._run_source["gains"] = [.04, .72]
    w._gain_set[("mic", "analog-input", 1)] = 20  # unrelated GUI setting
    w._stop_asked = True
    _readback(monkeypatch, w, [.30, .72])
    writes = []
    monkeypatch.setattr(pw_backend, "set_route_volumes",
                        lambda _, values: writes.append(list(values)))
    M._assert_capture_gain(w, .30, restoring=True)
    assert w._run_gains == [.30, .72]
    assert writes == [[.30, .72]]


@pytest.mark.parametrize("cancel", [True, False])
def test_map_restores_initial_gain_even_if_the_range_write_fails(monkeypatch, cancel):
    w = _window(ROUTE)
    w._run_gains = [.1, .5]
    w._run_gain_kind = "analog"
    w._fader_kind = "software"  # stale UI state must not override the confirmed route
    w._run_target = "FL"
    w._run_limit = object()
    w._map_live = lambda rows: None
    w.session = types.SimpleNamespace(
        sink={}, source={}, sink_ident={"name": "sink"}, sweep=None, freqs=None,
        cfg=types.SimpleNamespace(channels=1, pre_silence=1., post_silence=.5),
        _channel_map=lambda ch: ch)
    writes = []

    def adjust(target, restoring=False):
        writes.append((target, restoring))
        if not restoring and not cancel:
            raise mw.sweep_io.MeasureError("gain readback failed")

    def walk(*args, set_gain, **kwargs):
        set_gain(.04)
        raise mw.sweep_io.MeasureCancelled()

    w._assert_capture_gain = adjust
    monkeypatch.setattr(mw.level_run, "headroom_map", walk)
    if cancel:
        with pytest.raises(mw.sweep_io.MeasureCancelled):
            M._walk_map(w, lambda *args: None, .12, None)
    else:
        with pytest.raises(mw.sweep_io.MeasureError, match="gain readback failed"):
            M._walk_map(w, lambda *args: None, .12, None)
    assert writes == [(.04, False), (.1, True)]
