"""Device output positions. The caller owns the fader and commits each
assignment as one edit. The selection belongs only to this view.
"""
import math

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gtk, Pango

from . import eq

_NAMES = dict(FL="Front Left", FR="Front Right", FC="Front Center",
              LFE="Subwoofer", RL="Rear Left", RR="Rear Right",
              SL="Side Left", SR="Side Right", FLC="Front Left of Center",
              FRC="Front Right of Center", RC="Rear Center", TC="Top Center",
              TFL="Top Front Left", TFC="Top Front Center", TFR="Top Front Right",
              TRL="Top Rear Left", TRC="Top Rear Center", TRR="Top Rear Right")

_CSS = """
    .routing-header scale { padding: 6px 12px; }
    .output-tag {
        background: alpha(currentColor, .09);
        border-radius: 999px;
    }
    .output-tag.free {
        background: transparent;
        box-shadow: inset 0 0 0 1px alpha(currentColor, .22);
    }
    .output-tag.chosen {
        background: var(--accent-bg-color);
        color: var(--accent-fg-color);
        box-shadow: none;
    }
    .output-tag button, .output-tag button:checked {
        background: transparent;
        color: inherit;
        box-shadow: none;
        border: none;
        border-radius: 999px;
        padding: 0;
        min-height: 28px;
        min-width: 28px;
        font-weight: 500;
    }
    .output-tag button.output-key {
        padding-left: 11px;
        padding-right: 1px;
        border-radius: 999px 0 0 999px;
    }
    .output-tag.free button.output-key {
        padding-left: 8px;
        padding-right: 8px;
        border-radius: 999px;
    }
    .output-tag button:hover {background: alpha(currentColor, .09);}
    .output-tag button:active {background: alpha(currentColor, .17);}
    .output-tag button:focus-visible {
        outline: 2px solid var(--accent-color);
        outline-offset: 1px;
    }
    .output-tag .detach image { -gtk-icon-size: 13px; }
    .output-tag .detach:hover { background: alpha(currentColor, .16); }
    .routing-destination {min-width: 28px; padding-left: 8px; padding-right: 8px;}
"""


def _label(text, *classes):
    return Gtk.Label(label=text, xalign=0, css_classes=list(classes))


def _stack(gap=0):
    return Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=gap)


class _OutputGrid(Gtk.Widget):
    """Let each group wrap its own tags within a whole number of columns."""

    columns = 5
    gap = 12
    line_gap = 6

    def __init__(self):
        super().__init__()
        self.connect("destroy", self._unparent_groups)

    @staticmethod
    def _unparent_groups(grid):
        while (group := grid.get_first_child()):
            group.unparent()

    def do_get_request_mode(self):
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def _sizes(self):
        child = self.get_first_child()
        while child:
            yield child, child.measure(Gtk.Orientation.HORIZONTAL, -1)[:2]
            child = child.get_next_sibling()

    def _layout(self, width, allocate=False):
        children = list(self._sizes())
        if not children:
            return 0
        unit = max(dims[0] for _, dims in children)
        n = max(1, min(self.columns, (width + self.gap) // (unit + self.gap)))
        step = (width + self.gap) / n
        row_height = x = y = 0
        for child, (_, natural) in children:
            span = min(n, math.ceil((natural + self.gap) / step))
            if x + span > n:
                y += row_height + self.line_gap
                row_height = x = 0
            start = round(x * step)
            end = round((x + span) * step) - self.gap
            length = end - start
            height = child.measure(Gtk.Orientation.VERTICAL, length)[1]
            if allocate:
                rect = Gdk.Rectangle()
                rect.x = (width - end if self.get_direction() == Gtk.TextDirection.RTL
                          else start)
                rect.y = y
                rect.width = length
                rect.height = height
                child.size_allocate(rect, -1)
            row_height = max(row_height, height)
            x += span
        return y + row_height

    def do_measure(self, orientation, for_size):
        unit = max((dims[0] for _, dims in self._sizes()), default=0)
        natural = (unit + self.gap) * self.columns - self.gap
        if orientation == Gtk.Orientation.HORIZONTAL:
            return unit, natural, -1, -1
        height = self._layout(max(unit, for_size if for_size >= 0 else natural))
        return height, height, -1, -1

    def do_size_allocate(self, width, height, baseline):
        self._layout(width, True)


class RoutingCard(Gtk.Box):
    _css_installed = False

    def __init__(self, level, on_route, *, expanded, on_toggled, title=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        if not RoutingCard._css_installed:
            css = Gtk.CssProvider()
            css.load_from_string(_CSS)
            Gtk.StyleContext.add_provider_for_display(
                self.get_display(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
            RoutingCard._css_installed = True

        self.add_css_class("card")
        self._on_route = on_route
        self.device = None
        self.positions = {}
        self.buttons = {}
        self.remove_buttons = {}
        self.level = level
        # Keep the user's choice even while the device has no outputs.
        self._expanded = expanded
        self._on_toggled = on_toggled
        row = Gtk.Box(spacing=6, margin_end=3, margin_top=6, margin_bottom=6,
                      css_classes=["card-header", "routing-header"])
        self.toggle = Gtk.Button(css_classes=["flat"], visible=False,
                                 valign=Gtk.Align.CENTER)
        self.toggle.update_property([Gtk.AccessibleProperty.LABEL], ["Output assignments"])
        # Measure already has an Output heading above the sweep level.
        if title:
            label = _label(title, "heading")
            label.set_margin_start(12)
            click = Gtk.GestureClick(button=1)
            click.connect("released", self._toggle)
            label.add_controller(click)
            row.append(label)
        row.append(Adw.Bin(child=level, hexpand=True))
        row.append(self.toggle)
        self.append(row)
        self.panel = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.SLIDE_DOWN,
                                  transition_duration=160)
        self.append(self.panel)
        routing = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                          margin_start=12, margin_end=12, margin_bottom=12)
        self.panel.set_child(routing)
        self.groups = _stack(12)
        routing.append(self.groups)
        # Keep the tags under the pointer when a selection starts.
        self.actions = Adw.WrapBox(child_spacing=12, line_spacing=6)
        self.clear = Gtk.Button(tooltip_text="Clear selection (Esc)",
                                halign=Gtk.Align.START, hexpand=True)
        self.clear.connect("clicked", lambda *_: self.clear_selection())
        self.actions.append(self.clear)
        self.destinations = Gtk.Box(spacing=6)
        self.destinations.append(_label("Assign to"))
        shortcuts = Gtk.Box()
        shortcuts.add_css_class("linked")
        self.quick = {}
        for code in ("FL", "FR"):
            b = Gtk.Button(label=code, tooltip_text="Assign to " + _NAMES[code]
                           + " on this device")
            b.add_css_class("routing-destination")
            b.connect("clicked", self._send, code)
            self.quick[code] = b
            shortcuts.append(b)
        self.more = Gtk.MenuButton(icon_name="view-more-symbolic",
                                   tooltip_text="All positions and Unassigned")
        self.destinations.append(shortcuts)
        self.destinations.append(self.more)
        self.actions.append(self.destinations)
        routing.append(self.actions)
        self._make_picker()
        self.toggle.connect("clicked", self._toggle)
        level.connect("notify::visible", self._visibility)
        self._visibility()
        self._fold()
        keyboard = Gtk.EventControllerKey()
        keyboard.connect("key-pressed", self._key_press)
        self.add_controller(keyboard)

    def _toggle(self, *_):
        if self.positions:
            self._expanded = not self._expanded
            self._fold()
            self._on_toggled(self._expanded)

    def _visibility(self, *_):
        self.set_visible(self.level.get_visible() or self.toggle.get_visible())

    def set_device(self, device, positions):
        """Refresh only on a change of device, port order or placement.
        Loading a different correction need not disturb a selection.
        """
        if (device == self.device
                and tuple(positions.items()) == tuple(self.positions.items())):
            return
        self.popup.popdown()
        self.device = device
        self.positions = dict(positions)
        self.toggle.set_visible(bool(positions))
        self._visibility()
        while (child := self.groups.get_first_child()):
            self.groups.remove(child)
        self.buttons.clear()
        self.remove_buttons.clear()
        self._fold()

    def _fold(self, *_):
        opened = self._expanded and bool(self.positions)
        if opened and not self.buttons:
            self._draw_routes()
        elif not opened:
            if self.panel.get_focus_child() is not None and self.toggle.get_visible():
                self.toggle.grab_focus()
            self.clear_selection()
        self.panel.set_reveal_child(opened)
        self.toggle.set_icon_name("pan-up-symbolic" if opened else "pan-down-symbolic")
        self.toggle.update_state([Gtk.AccessibleState.EXPANDED], [int(opened)])
        detail = "\n".join(f"{pos} → {', '.join(keys)}" for pos, keys in self._groups())
        tip = "Hide output assignments" if opened else "Show output assignments"
        if not opened:
            tip += "\n" + (detail or "No outputs assigned")
        self.toggle.set_tooltip_text(tip)

    def _groups(self):
        groups = {pos: [] for pos in eq.TARGETS}
        for key, pos in self.positions.items():
            if pos:
                groups.setdefault(pos, []).append(key)
        return ((pos, keys) for pos, keys in groups.items() if keys)

    def _make_picker(self):
        self.popup = Gtk.Popover(halign=Gtk.Align.END)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                          margin_start=6, margin_end=6, margin_top=6, margin_bottom=6)
        self.popup.set_child(content)
        self.preview = _label("", "heading")
        self.preview.set_wrap(True)
        self.preview.set_lines(3)
        self.preview.set_ellipsize(Pango.EllipsizeMode.END)
        self.preview.set_max_width_chars(25)
        content.append(self.preview)
        grid = Gtk.Grid(column_homogeneous=True, column_spacing=6, row_spacing=6)
        content.append(grid)
        rows = (("FL", "FC", "FR"), ("SL", "LFE", "SR"), ("RL", "RC", "RR"),
                ("FLC", "TC", "FRC"), ("TFL", "TFC", "TFR"), ("TRL", "TRC", "TRR"))
        self.options = {}
        for row, codes in enumerate(rows):
            for col, code in enumerate(codes):
                b = Gtk.Button(label=code, tooltip_text=_NAMES[code])
                b.update_property([Gtk.AccessibleProperty.LABEL], [_NAMES[code]])
                b.connect("clicked", self._send, code)
                self.options[code] = b
                grid.attach(b, col, row, 1, 1)
        off = Gtk.Button(label="Unassigned")
        off.connect("clicked", self._send, None)
        self.options[None] = off
        content.append(off)
        self.more.set_popover(self.popup)

    def _output(self, key, pos):
        pair = Gtk.Box(valign=Gtk.Align.CENTER, halign=Gtk.Align.START)
        pair.add_css_class("output-tag")
        if not pos:
            pair.add_css_class("free")
        b = Gtk.ToggleButton(label=key)
        b.add_css_class("output-key")
        b.update_property([Gtk.AccessibleProperty.LABEL],
                          [key + ", " + _NAMES.get(pos, pos or "Unassigned")])
        b.set_tooltip_text("Select or deselect " + key)
        b.connect("toggled", self._select_output)
        self.buttons[key] = b
        pair.append(b)
        self.key_sizes[bool(pos)].add_widget(b)
        if pos:
            cross = Gtk.Button(icon_name="window-close-symbolic",
                               tooltip_text="Unassign " + key)
            cross.add_css_class("detach")
            cross.update_property([Gtk.AccessibleProperty.LABEL], ["Unassign " + key])
            cross.connect("clicked", self._detach, key)
            self.remove_buttons[key] = cross
            pair.append(cross)
        return pair

    def _draw_routes(self):
        self.key_sizes = [Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
                          for _ in range(2)]
        self.caption_sizes = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
        placed = _OutputGrid()
        for pos, members in self._groups():
            group = Gtk.Box(spacing=6, valign=Gtk.Align.START)
            caption = _label(pos, "heading")
            caption.set_valign(Gtk.Align.START)
            caption.set_size_request(-1, 28)
            self.caption_sizes.add_widget(caption)
            caption.set_tooltip_text(_NAMES.get(pos, pos))
            group.append(caption)
            chips = Adw.WrapBox(child_spacing=6, line_spacing=6)
            for k in members:
                chips.append(self._output(k, pos))
            group.append(chips)
            group.set_parent(placed)
        if placed.get_first_child():
            self.groups.append(placed)
        free = [k for k, v in self.positions.items() if not v]
        if free:
            if placed.get_first_child():
                self.groups.append(Gtk.Separator())
            line = Gtk.Box(spacing=12)
            unassigned = Adw.WrapBox(child_spacing=6, line_spacing=6)
            tag = _label("Unassigned", "dim-label")
            tag.set_valign(Gtk.Align.START)
            tag.set_size_request(-1, 28)
            line.append(tag)
            line.append(unassigned)
            for k in free:
                unassigned.append(self._output(k, None))
            self.groups.append(line)
        self._update_selection()

    def _select_output(self, button):
        pair = button.get_parent()
        if button.get_active():
            pair.add_css_class("chosen")
        else:
            pair.remove_css_class("chosen")
        self._update_selection()

    def _selected(self):
        return [key for key in self.positions
                if key in self.buttons and self.buttons[key].get_active()]

    def _update_selection(self):
        keys = self._selected()
        self.destinations.set_sensitive(bool(keys))
        self.actions.set_visible(bool(keys))
        self.clear.set_label(f"Deselect ({len(keys)})")
        self.preview.set_text(", ".join(keys))
        current = {self.positions[key] for key in keys}
        for choices in (self.quick, self.options):
            for code, button in choices.items():
                button.set_sensitive(bool(keys) and current != {code})

    def clear_selection(self):
        self.popup.popdown()
        keys = self._selected()
        # Return keyboard focus before hiding the action row.
        if keys and self.actions.get_focus_child() is not None:
            self.buttons[keys[0]].grab_focus()
        for key in keys:
            button = self.buttons[key]
            button.handler_block_by_func(self._select_output)
            button.set_active(False)
            button.handler_unblock_by_func(self._select_output)
            button.get_parent().remove_css_class("chosen")
        self._update_selection()

    def _key_press(self, controller, key, keycode, state):
        if key != Gdk.KEY_Escape or not self._selected():
            return False
        if self.popup.get_visible():
            self.popup.popdown()
        else:
            self.clear_selection()
        return True

    def _detach(self, button, key):
        if self.remove_buttons.get(key) is button:
            self._assign([key], None)

    def _send(self, button, pos):
        self.popup.popdown()
        self._assign(self._selected(), pos)

    def _assign(self, keys, pos):
        if not keys or not self.panel.get_reveal_child():
            return
        self._on_route(self.device, tuple(self.positions), dict.fromkeys(keys, pos))
        if keys[0] in self.buttons:
            self.buttons[keys[0]].grab_focus()
