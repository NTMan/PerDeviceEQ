"""The capture gain fader during a run. Real MeasureWindow methods over
a stub self; they need gi (measure_window imports GTK at the top), so
a GTK-less sandbox skips and CI with xvfb judges.

It stayed live while a take, a level walk or a ladder ran, and it
writes the card at once: in the real window, moved to 20 during the
fourth sweep of a walk, it put 0.2 on the card while every record of
that walk kept the 0.5 the pre-flight had put on.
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


class _Row:
    def __init__(self):
        self.live = None
        self.value = 10

    def set_sensitive(self, on):
        self.live = on

    def set_value(self, v):
        self.value = v

    def get_value(self):
        return self.value

    def set_tooltip_text(self, text):
        pass


def _window(monkeypatch, kind, busy):
    monkeypatch.setattr(pw_backend, "fader_kind",
                        lambda routes, gain=None: kind)
    w = types.SimpleNamespace(gain_spin=_Row(), mic_col=0, _busy=busy,
                              _gain_guard=False)
    w._selected_source = lambda: {"name": "m62-in1", "gains": [0.1],
                                  "gain": (0.1, "hardware"),
                                  "routes": []}
    w._seed_fader = lambda row, key, cubic: None
    w._knee_key = lambda: None
    w._refresh_knee_caption = lambda: None
    return w


def test_the_fader_rests_while_a_run_is_on(monkeypatch):
    w = _window(monkeypatch, "analog", busy=True)
    M._refresh_gain(w)
    assert w.gain_spin.live is False, (
        "the gain fader stayed under the hand while a run was on")


def test_the_fader_is_free_between_runs(monkeypatch):
    w = _window(monkeypatch, "analog", busy=False)
    M._refresh_gain(w)
    assert w.gain_spin.live is True


def test_a_fader_held_at_full_stays_held(monkeypatch):
    w = _window(monkeypatch, "attenuator", busy=False)
    M._refresh_gain(w)
    assert w.gain_spin.live is False
    assert w.gain_spin.value == 100
