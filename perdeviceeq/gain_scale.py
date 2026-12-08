"""The microphone's working gain and the selected target's search gain."""

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk  # noqa: E402


class GainScale(Gtk.Scale):
    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, hexpand=True,
                         draw_value=True, value_pos=Gtk.PositionType.RIGHT,
                         digits=0, adjustment=Gtk.Adjustment(
                             lower=0, upper=100, step_increment=1, page_increment=5))
        self.set_format_value_func(lambda _, v: f"{v:.0f}%")
        self.update_property([Gtk.AccessibleProperty.LABEL], ["Microphone gain"])
        self.reference = None
        self._hint = ""
        self.connect("query-tooltip", self._tip)
        click = Gtk.GestureClick(button=1)
        click.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        click.connect("pressed", self._pressed)
        self.add_controller(click)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._motion)
        motion.connect("leave", lambda *_: self.set_cursor(None))
        self.add_controller(motion)

    def set_reference(self, percent, target):
        self._hint = (f"{target} level map at {percent}% input gain."
                      if percent is not None else "")
        self.update_property([Gtk.AccessibleProperty.DESCRIPTION], [self._hint])
        if self.reference == percent:
            return
        self.reference = percent
        self.clear_marks()
        self.set_cursor(None)
        if percent is not None:
            self.add_mark(percent, Gtk.PositionType.BOTTOM, f"<small>{percent}%</small>")

    def _over_mark(self, x, y):
        # GTK positions the caption independently of the tick near the
        # ends of the trough. Use its hit area, including at 100%.
        child = self.pick(x, y, Gtk.PickFlags.DEFAULT)
        while child is not None and child != self:
            if child.get_css_name() == "mark":
                return True
            child = child.get_parent()
        return False

    def _tip(self, scale, x, y, keyboard, tooltip):
        if self.reference is None or not (keyboard or self._over_mark(x, y)):
            return False
        tooltip.set_text(self._hint + (" Click to restore." if self.is_sensitive() else ""))
        return True

    def _motion(self, controller, x, y):
        self.set_cursor_from_name("pointer" if self._over_mark(x, y) else "default")

    def _pressed(self, gesture, count, x, y):
        if self.reference is not None and self._over_mark(x, y):
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            # Same value-changed path and history entry as a hand edit.
            self.set_value(self.reference)
