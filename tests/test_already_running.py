"""A launch that only hands the activation to a running instance says so.

Field: the first instance had died building its window and stayed up
without one, owning the application's name on the session bus. Every
later launch from the terminal handed its activation over and ended at
once, exit 0, without a word -- it looked like a program that would
not start. The real application over two processes on one bus is
exercised outside the suite; here launch_gui runs over a stand-in
application, so the test needs gi (gui imports GTK at the top) and a
GTK-less sandbox skips it.
"""

import signal

import pytest

gi = pytest.importorskip("gi")
try:
    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
except ValueError as e:      # gi without the typelibs
    pytest.skip(str(e), allow_module_level=True)

from perdeviceeq import gui as G  # noqa: E402


class _App:
    """What launch_gui asks of the application."""

    def __init__(self, remote):
        self.remote = remote

    def register(self, cancellable):
        return True

    def run(self, argv):
        return 0

    def get_is_remote(self):
        return self.remote

    def end_by_signal(self):
        pass


def _launch(monkeypatch, remote):
    monkeypatch.setattr(signal, "signal", lambda *a: None)
    monkeypatch.setattr(G, "EqApplication", lambda: _App(remote))
    monkeypatch.setattr(G, "_owner_pid", lambda name: 4242, raising=False)
    return G.launch_gui()


def test_a_launch_that_hands_over_says_so(monkeypatch, capsys):
    assert _launch(monkeypatch, True) == 0
    err = capsys.readouterr().err
    assert "already running" in err and "4242" in err, (
        "the launch that handed its activation over said %r" % err)


def test_the_first_instance_says_nothing(monkeypatch, capsys):
    assert _launch(monkeypatch, False) == 0
    assert "already running" not in capsys.readouterr().err
