"""Microphone inputs and the targets they capture in Measure."""
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk, Pango

from . import chantabs


def _row():
    return Gtk.Box(spacing=12, margin_start=12, margin_end=12,
                   margin_top=6, margin_bottom=6)


def _menu(title):
    button = Gtk.MenuButton(label=title, always_show_arrow=True,
                            valign=Gtk.Align.CENTER, css_classes=["flat"])
    pop = Gtk.Popover()
    scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER,
                                max_content_height=320,
                                propagate_natural_height=True,
                                propagate_natural_width=True)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                  margin_start=6, margin_end=6, margin_top=6, margin_bottom=6)
    scroll.set_child(box)
    pop.set_child(scroll)
    button.set_popover(pop)
    return button, box


class MicInputs(Adw.PreferencesRow):
    """The selected tab edits a capsule. Only assignments choose the recording input."""

    def __init__(self, window):
        super().__init__(activatable=False)
        self.window = window
        self.labels = window._mic_labels()
        self.columns = {name: i for i, name in enumerate(self.labels)}
        self.checks = {}
        self.bars = {}
        self.remove_buttons = {}
        self.assign_buttons = {}
        self._syncing = False
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.set_child(body)
        top = _row()
        body.append(top)
        self.tabs, self.more = chantabs.channel_strip(top, self._pick)
        self.more.set_tooltip_text("All microphone inputs in use")
        self.strip = top.get_first_child()
        self.hint = Gtk.Label(xalign=0, hexpand=True, css_classes=["dim-label"],
                              ellipsize=Pango.EllipsizeMode.END)
        top.append(self.hint)
        self.inputs, choices = _menu("Inputs")
        self.inputs.set_tooltip_text("Select the inputs with microphones connected")
        top.append(self.inputs)
        choices.append(Gtk.Label(label="Microphone inputs", xalign=0,
                                  css_classes=["heading"]))
        for col, name in enumerate(self.labels):
            check = Gtk.CheckButton()
            check.update_property([Gtk.AccessibleProperty.LABEL], [name])
            line = Gtk.Box(spacing=12)
            line.append(Gtk.Label(label=name, xalign=0, hexpand=True))
            bar = Gtk.LevelBar(valign=Gtk.Align.CENTER, width_request=90)
            line.append(bar)
            self.bars[col] = bar
            check.set_child(line)
            check.connect("toggled", self._toggle, col)
            choices.append(check)
            self.checks[col] = check
        self.inputs.get_popover().connect("show", lambda *_: self.paint())
        self.divider = Gtk.Separator()
        body.append(self.divider)
        self.captures = _row()
        body.append(self.captures)
        self.captures.append(Gtk.Label(label="Captures"))
        self.tags = Adw.WrapBox(child_spacing=6, line_spacing=6, hexpand=True,
                                valign=Gtk.Align.CENTER)
        self.captures.append(self.tags)
        self.assign, self.choices = _menu("Assign")
        self.assign.set_tooltip_text("Assign a target to this microphone input")
        self.captures.append(self.assign)

    def sync(self):
        w = self.window
        cols = w.mic_cols
        keys = [self.labels[c] for c in cols]
        selected = self.labels[w.mic_col] if w.mic_col is not None else None
        if keys != self.tabs.keys:
            self.tabs.rebuild(keys, selected=selected, meters=True)
        elif selected is not None:
            self.tabs.select(selected)
        self.strip.set_visible(bool(cols))
        self.strip.set_hexpand(len(cols) > 1)
        self.strip.set_propagate_natural_width(len(cols) == 1)
        if len(cols) < 2:
            self.more.set_visible(False)
        self.hint.set_visible(len(cols) < 2)
        self.hint.set_text("Captures all targets" if cols else "Select microphone inputs")
        self._syncing = True
        try:
            for col, check in self.checks.items():
                check.set_active(col in cols)
        finally:
            self._syncing = False
        self.paint()
        self.refresh_actions()

    def paint(self):
        fraction = self.window._meter_fraction
        for name, bar in self.tabs.meters():
            bar.set_value(fraction(self.columns[name]))
        if self.inputs.get_popover().get_visible():
            for col, bar in self.bars.items():
                bar.set_value(fraction(col))

    def _pick(self, name):
        if self is self.window.mic_inputs:
            self.window._on_col_pick(self.columns[name])

    def _toggle(self, check, col):
        if self._syncing or self is not self.window.mic_inputs:
            return
        if not self.window._can_toggle_input(col):
            self.sync()
        elif check.get_active():
            self.window._point_col(col, [])
        else:
            self.window._undeclare_col(col)

    def refresh_actions(self):
        w = self.window
        for col, check in self.checks.items():
            check.set_sensitive(w._can_toggle_input(col))
        # A gain search reports its result to the editor it started in.
        searching = w._run_col is not None and w._run_target is None
        self.captures.set_sensitive(not searching)
        self.tabs.set_sensitive(not searching)
        self.more.set_sensitive(not searching)
        self.assign.popdown()
        multiple = len(w.mic_cols) > 1
        self.captures.set_visible(multiple)
        self.divider.set_visible(multiple)
        self.remove_buttons.clear()
        self.assign_buttons.clear()
        while (child := self.tags.get_first_child()):
            self.tags.remove(child)
        while (child := self.choices.get_first_child()):
            self.choices.remove(child)
        if not multiple:
            return
        col = w.mic_col
        name = self.labels[col]
        self.choices.append(Gtk.Label(label="Assign to " + name, xalign=0,
                                      css_classes=["heading"]))
        for target in w._takes_of_col(col):
            tag = Gtk.Box(spacing=0, css_classes=["output-tag"], halign=Gtk.Align.START)
            tag.append(Gtk.Label(label=target, margin_start=12, css_classes=["heading"]))
            remove = Gtk.Button(icon_name="window-close-symbolic",
                                tooltip_text=f"Stop capturing {target} on {name}",
                                css_classes=["detach"])
            remove.update_property([Gtk.AccessibleProperty.LABEL], ["Unassign " + target])
            remove.set_sensitive(not w._measuring(target))
            remove.connect("clicked", self._move, target, col, None)
            self.remove_buttons[target] = remove
            tag.append(remove)
            self.tags.append(tag)
        if not self.remove_buttons:
            self.tags.append(Gtk.Label(label="No targets", css_classes=["dim-label"]))
        for i, key in sorted(enumerate(w.ch_keys), key=lambda pair: pair[0] in w.mic_of):
            src = w.mic_of.get(i)
            if src == col or w._measuring(key):
                continue
            detail = "Unassigned" if src is None else "Move from " + self.labels[src]
            button = Gtk.Button()
            row = Gtk.Box(spacing=18)
            row.append(Gtk.Label(label=key, xalign=0, hexpand=True, css_classes=["heading"]))
            row.append(Gtk.Label(label=detail, css_classes=["dim-label"]))
            button.set_child(row)
            button.connect("clicked", self._move, key, src, col)
            self.choices.append(button)
            self.assign_buttons[key] = button
        self.assign.set_sensitive(bool(self.assign_buttons))

    def _move(self, button, key, src, dest):
        w = self.window
        buttons = self.remove_buttons if dest is None else self.assign_buttons
        if (self is not w.mic_inputs or buttons.get(key) is not button
                or not self.captures.get_sensitive()
                or w._mic_gone or w._measuring(key) or key not in w.ch_keys
                or w.mic_of.get(w.ch_keys.index(key)) != src):
            return
        self.assign.popdown()
        if dest is None:
            w._unassign_target(key)
        else:
            w._point_col(dest, [key])

    def focus_input(self, col):
        if col is not None:
            name = self.labels[col]
            self.tabs.select(name)
            self._pick(name)
            self.tabs.widget(name).grab_focus()
        elif not self.window.mic_cols:
            self.inputs.grab_focus()
            self.inputs.popup()
        else:
            self.assign.grab_focus()
            self.assign.popup()
