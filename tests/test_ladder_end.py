"""Where the card stands when the gain ladder ends. Real MeasureWindow
methods over a stub self; they need gi (measure_window imports GTK at
the top), so a GTK-less sandbox skips and CI with xvfb judges.

A walk leaves the column on the last rung it visited -- full gain,
once it has run to the end -- and the window moved the card again only
when it took a new working point. His field case: the M62's IN 1 at
full gain in GNOME Settings and in the meter, under a fader showing 10,
after "Gain left where it was".
"""

import types

import pytest

gi = pytest.importorskip("gi")
try:
    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
except ValueError as e:      # gi without the typelibs
    pytest.skip(str(e), allow_module_level=True)

from perdeviceeq import knee_run, measure_window as mw, pw_backend  # noqa

M = mw.MeasureWindow
SRC = {"id": 41, "name": "m62-in1", "gains": [0.1, 0.5],
       "routes": [{"name": "Mic1", "active": True,
                   "channel_volumes": [1.0, 0.125]}]}


class _Fader:
    def __init__(self, value):
        self.value = value

    def get_value(self):
        return self.value

    def set_value(self, value):
        self.value = value


def _window(monkeypatch, fader=10, stopped=False):
    """The ladder walked column 0 with the fader at `fader`; the card
    is on the walk's top rung."""
    monkeypatch.setattr(pw_backend, "in_thread", lambda fn: fn())
    w = types.SimpleNamespace(
        _busy=True, _stop_asked=stopped, mic_col=0, _knee={},
        _gain_set={}, mic_cols=[0, 1], _gain_ok=True, _gain_guard=False, gain_spin=_Fader(fader))
    w.said = []
    w.wrote = []
    w._say = w.said.append
    w._set_row_sensitive = lambda on: None
    w._update_pult = lambda: None
    w._refresh_knee_caption = lambda: None
    w._save_mic_edit = lambda label, gain_before=None: None
    w._selected_source = lambda: SRC
    w._input_jobs = mw._InputJobs()
    w._queue_gain = M._queue_gain.__get__(w)
    w._write_gain = lambda src, col, cubic, want: w.wrote.append(
        (col, round(cubic, 4)))
    for name in ("_knee_key", "_apply_knee", "_column_cubics"):
        setattr(w, name, getattr(M, name).__get__(w))
    w._finish_knee = M._finish_knee.__get__(w)
    w._gain_back = lambda src, col: M._gain_back(w, src, col)
    return w


def _verdict(work_db, usable=True):
    return types.SimpleNamespace(usable=usable, kind="knee",
                                 knee_db=work_db - 10.0, work_db=work_db,
                                 segments=[], scatter=0.1, note="flat")


def _out(verdict=None, error=None):
    return {"error": error, "verdict": verdict, "walk": None,
            "src": SRC, "col": 0}


ENDINGS = {
    "a fader already in the band": dict(
        verdict=_verdict(knee_run.cubic_to_db(0.1))),
    "a Stop": dict(stopped=True, verdict=_verdict(-20.0)),
    "a failure": dict(error=RuntimeError("the capture did not start")),
    "no usable answer": dict(verdict=_verdict(-20.0, usable=False)),
}


@pytest.mark.parametrize("ending", sorted(ENDINGS))
def test_the_card_goes_back_under_the_fader(monkeypatch, ending):
    kw = dict(ENDINGS[ending])
    w = _window(monkeypatch, stopped=kw.pop("stopped", False))
    M._knee_done(w, _out(**kw))
    assert w.wrote == [(0, 0.1)], (
        "after %s the card was left on the walk's last rung: the "
        "fader's 10%% went back as %r" % (ending, w.wrote))
    assert w.gain_spin.get_value() == 10


def test_a_stop_says_where_the_gain_is(monkeypatch):
    w = _window(monkeypatch, stopped=True)
    M._knee_done(w, _out(verdict=_verdict(-20.0)))
    assert w.said == ["Stopped. The gain is back where it was."]


def test_a_found_point_is_the_only_write(monkeypatch):
    """The ladder's answer moves the fader and the card together, and
    nothing puts the old value back over it."""
    w = _window(monkeypatch)
    M._knee_done(w, _out(verdict=_verdict(-20.0)))
    cubic = round(knee_run.db_to_cubic(-20.0), 4)
    assert w.wrote == [(0, round(cubic, 2))]
    assert w.gain_spin.get_value() == round(cubic * 100.0)


def test_a_column_out_of_view_gets_what_the_window_holds(monkeypatch):
    """The capture tabs stay free during a ladder, so the column in
    view at its end can be another one: the walked column gets back
    what the window holds for it, not the other column's fader."""
    w = _window(monkeypatch, fader=70)
    w.mic_col = 1                       # the other tab, picked mid-walk
    M._knee_done(w, _out(verdict=_verdict(-20.0, usable=False)))
    assert w.wrote == [(0, 0.1)]
