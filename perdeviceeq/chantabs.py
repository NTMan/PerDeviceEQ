"""One channel row, for both windows.

A channel tab can show its partner underneath if their names differ.
The measurement header instead puts a count next to each target,
so the title bar stays one line high.

The row also carries a STATUS BUBBLE per tab. That is the ring's own
invention and the one thing worth keeping from it: how many clean takes
a channel has, in three colours. The main window has no takes and simply
never sets it.

Nothing here knows what a pair means, what a take is, or which window it
is in. It draws a row, reports clicks, and shows what it is told.
"""

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk          # noqa: E402

_CSS = """
.chantab-count { padding: 0px 5px; border-radius: 9px;
                 background-color: alpha(currentColor, 0.15); }
.chantab-count.done { background-color: @success_bg_color;
                      color: @success_fg_color; }
.chantab-count.warn { background-color: @warning_bg_color;
                      color: @warning_fg_color; }
.chantab-count.bad  { background-color: @error_bg_color;
                      color: @error_fg_color; }
.chantab-meter trough { min-width: 6px; border-radius: 3px;
                        background-color: alpha(currentColor, 0.15); }
.chantab-meter block.filled { border-radius: 3px;
                              background-color: @accent_bg_color; }
"""

_TONES = ("done", "warn", "bad")
_css_done = False


def _install_css():
    global _css_done
    if _css_done:
        return
    _css_done = True
    from gi.repository import Gdk
    css = Gtk.CssProvider()
    if hasattr(css, "load_from_string"):
        css.load_from_string(_CSS)
    else:
        css.load_from_data(_CSS.encode())
    display = Gdk.Display.get_default()
    if display is not None:
        Gtk.StyleContext.add_provider_for_display(
            display, css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)


class ChannelTabs:
    """The row of channel tabs inside `box`.

    on_pick(key) is called when a tab is chosen by hand -- never while
    the row is being rebuilt or moved from code, so a caller can rely on
    it meaning "a person did this".
    """

    def __init__(self, box, on_pick, *, inline=False):
        self._inline = inline
        _install_css()
        self.box = box
        self._on_pick = on_pick
        self._buttons = {}
        self._counts = {}
        self._meters = {}
        self._keys = []
        self._selected = None
        self._quiet = False

    # ---- building ------------------------------------------------------
    def rebuild(self, keys, partner=None, selected=None,
                meters=False):
        """Draw one tab per key. `partner` maps a key to the other half
        of its pair; a partner equal to the key, or missing, prints
        nothing. With `meters` each tab carries a thin vertical bar on
        its trailing edge -- see meter()."""
        child = self.box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self.box.remove(child)
            child = nxt
        self._buttons, self._counts = {}, {}
        self._meters = {}
        self._keys = list(keys or [])
        want = selected if selected in self._keys else (
            self._keys[0] if self._keys else None)
        first = None
        self._quiet = True
        try:
            for key in self._keys:
                btn = Gtk.ToggleButton()
                body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                               spacing=0)
                if self._inline:
                    body.set_orientation(Gtk.Orientation.HORIZONTAL)
                    body.set_spacing(6)
                body.set_valign(Gtk.Align.CENTER)
                lbl = Gtk.Label(label=key)
                body.append(lbl)
                mate = (partner or {}).get(key)
                if mate and mate != key:
                    small = Gtk.Label()
                    small.set_markup(
                        "<small>%s</small>"
                        % GLib.markup_escape_text(str(mate)))
                    small.add_css_class("dim-label")
                    body.append(small)
                count = Gtk.Label()
                count.add_css_class("caption")
                count.add_css_class("chantab-count")
                count.set_visible(False)
                body.append(count)
                if meters:
                    # the bar rides the TRAILING edge, beside the
                    # label rather than under it: a tab grows a
                    # second line when it names a partner, and a
                    # bar inside the label box would move with it
                    row = Gtk.Box(
                        orientation=Gtk.Orientation.HORIZONTAL,
                        spacing=6)
                    row.append(body)
                    bar = Gtk.LevelBar()
                    bar.set_orientation(Gtk.Orientation.VERTICAL)
                    bar.set_inverted(True)
                    bar.set_min_value(0.0)
                    bar.set_max_value(1.0)
                    bar.set_value(0.0)
                    bar.set_size_request(6, -1)
                    bar.set_valign(Gtk.Align.FILL)
                    bar.add_css_class("chantab-meter")
                    row.append(bar)
                    self._meters[key] = bar
                    btn.set_child(row)
                else:
                    btn.set_child(body)
                btn.set_active(key == want)
                btn.connect("toggled", self._on_toggled, key)
                if first is None:
                    first = btn
                else:
                    btn.set_group(first)
                self.box.append(btn)
                self._buttons[key] = btn
                self._counts[key] = count
            if len(self._keys) == 1:
                first.set_can_target(False)   # a lone tab is not a control
            # the style groups SIBLINGS, so one child in a linked box is
            # costume rather than clothing (the CI floor called this on a
            # single-channel profile)
            if len(self._keys) > 1:
                self.box.add_css_class("linked")
            else:
                self.box.remove_css_class("linked")
        finally:
            self._quiet = False
        self._selected = want
        return want

    # ---- state ---------------------------------------------------------
    def select(self, key):
        """Move the selection from code. Silent: on_pick is for hands."""
        if key not in self._buttons or key == self._selected:
            self._selected = key if key in self._buttons else self._selected
            return
        self._quiet = True
        try:
            self._buttons[key].set_active(True)
        finally:
            self._quiet = False
        self._selected = key

    @property
    def selected(self):
        return self._selected

    @property
    def keys(self):
        return list(self._keys)

    def meter(self, key):
        """The tab's level bar, or None when built without meters.
        The window registers it so the paint pass drives it, which
        is why every tab carries one rather than only the chosen
        tab: finding a microphone means watching the tabs one has
        NOT picked."""
        return self._meters.get(key)

    def meters(self):
        """Every (key, bar) pair, for registering them at once."""
        return list(self._meters.items())

    def widget(self, key):
        return self._buttons.get(key)

    def set_sensitive(self, on):
        for btn in self._buttons.values():
            btn.set_sensitive(bool(on))

    def set_status(self, key, text=None, tone=None):
        """The bubble on one tab: `text` or nothing, in one of three
        tones. An unknown tone is drawn plain rather than refused --
        a caller's typo must not cost the count."""
        lbl = self._counts.get(key)
        if lbl is None:
            return
        for t in _TONES:
            lbl.remove_css_class(t)
        if not text:
            lbl.set_visible(False)
            return
        if tone in _TONES:
            lbl.add_css_class(tone)
        lbl.set_text(str(text))
        lbl.set_visible(True)

    # ---- plumbing ------------------------------------------------------
    def _on_toggled(self, btn, key):
        if self._quiet or not btn.get_active():
            return
        self._selected = key
        if self._on_pick is not None:
            self._on_pick(key)


def channel_strip(row, pick, *, targets=False, inline=False):
    """Overflow must not set the minimum width of the window."""
    box = Gtk.Box(valign=Gtk.Align.CENTER)
    view = Gtk.ScrolledWindow(hexpand=not inline, min_content_width=60,
                              propagate_natural_width=inline)
    view.set_policy(Gtk.PolicyType.EXTERNAL, Gtk.PolicyType.NEVER)
    view.set_child(box)
    row.append(view)
    more = Gtk.MenuButton(icon_name="view-more-symbolic", visible=False,
                          tooltip_text="All targets" if targets else
                          "All output channels", valign=Gtk.Align.CENTER)
    more.add_css_class("flat")
    row.append(more)
    adj = view.get_hadjustment()

    def reveal():
        btn = tabs.widget(tabs.selected)
        if btn and btn.get_width():
            ok, rect = btn.compute_bounds(box)
            if ok:
                adj.clamp_page(rect.get_x(), rect.get_x() + rect.get_width())
        return False

    def select(key):
        pick(key)
        GLib.idle_add(reveal)

    tabs = ChannelTabs(box, select, inline=inline)

    def overflow(_adj):
        width = adj.get_page_size()
        if more.get_visible():
            width += more.get_width() + row.get_spacing()
        more.set_visible(adj.get_upper() > width and width > 0)
        GLib.idle_add(reveal)

    adj.connect("changed", overflow)
    pop = Gtk.Popover()
    more.set_popover(pop)

    def choose(_button, key):
        pop.popdown()
        if key in tabs.keys and more.get_sensitive():
            tabs.select(key)
            select(key)

    def fill(_pop):
        choices = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        for key in tabs.keys:
            btn = Gtk.Button(label=key)
            btn.add_css_class("flat")
            if key == tabs.selected:
                btn.add_css_class("accent")
            btn.connect("clicked", choose, key)
            choices.append(btn)
        scroll = Gtk.ScrolledWindow(max_content_height=360,
                                    propagate_natural_height=True,
                                    propagate_natural_width=True)
        scroll.set_child(choices)
        pop.set_child(scroll)

    pop.connect("show", fill)
    return tabs, more
