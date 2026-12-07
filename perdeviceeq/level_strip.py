"""The sink's own volume, with optional limits from the level map."""

from time import monotonic

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Graphene, Gsk, Gtk  # noqa: E402


def _regions(unsafe, unknown):
    """Loss and incomplete coverage can start in either order."""
    loss = 1.0 if unsafe is None else max(0.0, min(1.0, unsafe))
    limit = 1.0 if unknown is None else max(0.0, min(1.0, unknown))
    if loss < limit:
        yield "loss", loss, limit
    elif limit < loss:
        yield "unknown", limit, loss
    if max(loss, limit) < 1.0:
        yield "both", max(loss, limit), 1.0


def _stripes(red):
    """A thin, lighter diagonal stripe on the same red track."""
    light = Gdk.RGBA()
    light.parse("#ffafb5")
    stops = []
    for offset, color in ((0, red), (.65, red), (.75, light),
                          (.9, light), (1, red)):
        stop = Gsk.ColorStop()
        stop.offset = offset
        stop.color = color
        stops.append(stop)
    return stops


class LevelStrip(Gtk.Scale):
    # The backend paces writes. Give its last write a chance to land
    # before letting a poll move the handle back under the pointer.
    HOLD_MS = 600

    def __init__(self, on_change=None):
        super().__init__(
            orientation=Gtk.Orientation.HORIZONTAL, hexpand=True,
            valign=Gtk.Align.CENTER, visible=False, draw_value=True,
            value_pos=Gtk.PositionType.RIGHT, digits=0,
            adjustment=Gtk.Adjustment(lower=0, upper=100, step_increment=1,
                                      page_increment=5))
        self.set_round_digits(-1)  # round the label only
        self._maximum_label = None
        self._set_maximum_label(100)
        self.update_property([Gtk.AccessibleProperty.LABEL], ["Playback volume"])
        self._cb = on_change
        self._held = 0.0
        self._regions = None
        grey = Gdk.RGBA()
        grey.parse("#919196")
        self._colors = {"unknown": grey,
                        "loss": Adw.AccentColor.to_rgba(Adw.AccentColor.RED)}
        self._stripes = _stripes(self._colors["loss"])
        self._handler = self.connect("value-changed", self._changed)
        self.connect("state-flags-changed", self._state_changed)
        self.set_limits(None, None)

    def _set_maximum_label(self, value):
        # The desktop may allow amplification. Report its actual level
        # at the right stop without extending the range we can write.
        if self._maximum_label != value:
            self._maximum_label = value
            self.set_format_value_func(
                lambda _, v: f"{value if v == 100 else v:.0f}%")

    def _state_changed(self, _, before):
        if (before & Gtk.StateFlags.ACTIVE
                and not self.get_state_flags() & Gtk.StateFlags.ACTIVE):
            self._held = monotonic() + self.HOLD_MS / 1000

    def _changed(self, _):
        self._set_maximum_label(100)
        self._held = monotonic() + self.HOLD_MS / 1000
        if self._cb:
            self._cb(self.get_value() / 100)

    def holding(self):
        active = self.get_state_flags() & Gtk.StateFlags.ACTIVE
        return bool(active) or monotonic() < self._held

    def set_state(self, volume=None, unsafe=None, unknown=None):
        self.set_visible(volume is not None)
        if volume is None:
            self._held = 0.0
        else:
            with self.handler_block(self._handler):
                self._set_maximum_label(max(100, volume * 100))
                self.set_value(volume * 100)
        self.set_limits(unsafe, unknown)

    def set_limits(self, unsafe, unknown):
        regions = tuple(_regions(unsafe, unknown))
        if self._regions == regions:
            return
        self._regions = regions
        lines = []
        if unsafe is not None and unsafe < 1:
            lines.append(f"Output falls short from {max(0, unsafe):.0%}")
        if unknown is not None and unknown < 1:
            lines.append(f"Level map incomplete above {max(0, unknown):.0%}")
        description = "\n".join(lines)
        self.set_tooltip_text(description or "Playback volume")
        self.update_property([Gtk.AccessibleProperty.DESCRIPTION],
                             [description])
        self.queue_draw()

    def do_snapshot(self, snapshot):
        Gtk.Scale.do_snapshot(self, snapshot)
        if not self._regions:
            return
        # Keep GTK's highlight, handle, focus ring and value. Both range
        # rectangles are in widget coordinates and follow the active theme.
        r = self.get_range_rect()
        start, end = self.get_slider_range()
        reverse = self.get_inverted() != (
            self.get_flippable() and self.get_direction() == Gtk.TextDirection.RTL)
        bounds = Graphene.Rect().init(r.x, r.y, r.width, r.height)
        clip = Gsk.RoundedRect()
        clip.init_from_rect(bounds, r.height / 2)
        snapshot.push_rounded_clip(clip)
        for kind, lo, hi in self._regions:
            if reverse:
                lo, hi = 1 - hi, 1 - lo
            x1 = r.x + round(lo * r.width)
            x2 = r.x + round(hi * r.width)
            for left, right in ((x1, min(x2, start)), (max(x1, end), x2)):
                if right > left:
                    rect = Graphene.Rect().init(left, r.y, right - left, r.height)
                    if kind == "both":
                        # Anchor the pattern to the track so dragging the
                        # handle does not move the stripes on either side.
                        snapshot.append_repeating_linear_gradient(
                            rect, Graphene.Point().init(r.x, r.y),
                            Graphene.Point().init(r.x + 4, r.y + 4),
                            self._stripes)
                    else:
                        snapshot.append_color(self._colors[kind], rect)
        snapshot.pop()
