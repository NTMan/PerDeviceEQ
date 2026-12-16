"""Impulse settings in the Measure column."""
import pytest

pytest.importorskip("gi")
import test_canvas_history as history
from test_decay import _block
from gi.repository import Gtk
from perdeviceeq.take_plots import THRESHOLDS

win, rig, ready = history.win, history.rig, history.ready


def test_impulse_settings_fit_in_two_rows(ready):
    history._record(ready, 1, _block())
    c = ready._take_plots
    c.view.set_active(1)
    c.span.set_selected(2)
    c.threshold.set_selected(THRESHOLDS.index(.25))

    def width(widget):
        return widget.measure(Gtk.Orientation.HORIZONTAL, -1).natural

    # Allow for themes and larger fonts than the 425 px column was tested with.
    top = width(c.scale) + width(c.view) + 12
    settings = sum(width(d.get_parent()) for d in (c.span, c.amplitude, c.threshold)) + 12
    column = max(425, top, settings) + c.widget.get_margin_start() + c.widget.get_margin_end()
    assert c.scale.is_visible() and c.threshold.is_visible()
    assert width(c.widget) <= column
    c.scale.set_active(1)
    assert not c.amplitude.is_visible() and c.threshold.is_visible()
    assert width(c.widget) <= column
    c.view.set_active(0)
    assert not c.scale.is_visible() and not c.threshold.is_visible()
