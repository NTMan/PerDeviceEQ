# -*- coding: utf-8 -*-
"""GTK4 / libadwaita GUI for per-device-eq.

Structure mirrors a GNOME "Sound" settings panel (the long-term goal is to be
liftable into gnome-control-center):
  * device context = the active output (Follow default),
  * a Weather-style profile picker in the header (empty query = favorites,
    typing = the whole catalog; check on the active one, x to remove),
  * the EQ controls inline on the page (FR graph + bands + preamp + bypass),
  * channel tabs (one per channel the output has),
  * undo/redo (Ctrl+Z / Ctrl+Shift+Z / Ctrl+Y; buttons in the header).

The static shell is loaded from data/<APP_ID>.ui; everything dynamic (graph,
band rows, channel buttons, picker rows, footer buttons, header buttons) is
built here. Backend logic (graph building, profiles, the metadata bridge to the
WP hook) lives in the sibling package modules and is reused as-is.

Editor state is kept as channel "slots": self.slots maps each channel key to
{"bands": [eq.Band], "balance": float}. self.cur_ch selects which slot the
single editor (graph + band table + preamp) is currently editing. On save/apply
the slots are assembled into a profile body and handed to the tested
profiles.save_user / ProfileStore.device_value.

Undo/redo is a history of serialized editor snapshots; a new snapshot is pushed
on each settled (debounced) edit, so a drag of a spin button collapses into one
undo step. Scroll over spin buttons / dropdowns is intercepted so the wheel
never changes a value by accident; the scroll is forwarded to the page instead.

Deferred to a later increment: dragging band handles on the graph, GtkColumnView
for the band table, per-row sparklines, the online AutoEQ catalog.
"""

import json, math, os, sys, threading, time

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk, Gio, GLib, Gdk, Adw, Pango

from . import (__version__, chantabs, config, debug, eq, focus,
               level_run, pw_backend, integration)

import numpy as np
from .picker import NodeMenu
from .config import (APP_ID, BYPASS_KEY, BYPASS_ON, CLEAN_ID,
                     FAVORITES_FILE, LISTENER_KEY, STRIP,
                     load_ui_state, save_ui_state,
                     UI_FILE_CANDIDATES, read_state)
from . import level_strip
from .peq_view import CollapsibleCard, PeqView
from .preferences import PreferenceLayers
from .profiles import ProfileStore, editor_body

DB_MAX = 24.0
FMIN, FMAX = config.FMIN, config.FMAX
_SAVE_DEBOUNCE_MS = 200
_HISTORY_CAP = 100
# How long the application, its windows gone, waits for what they
# wished to reach the server (EqApplication.do_shutdown). Nobody sees
# the wait; the bound keeps a server that does not answer from keeping
# the process.
LAND_TIMEOUT_S = 1.0


def _ui_path():
    """Return the first existing .ui path from UI_FILE_CANDIDATES."""
    for p in UI_FILE_CANDIDATES:
        if os.path.exists(p):
            return p
    raise FileNotFoundError(
        "GUI design not found; looked in:\n  " + "\n  ".join(UI_FILE_CANDIDATES))



def _resid_addr(fgd, des, bl, cap):
    """The frequency where a residual number lives: argmax of
    the centered capped error -- so the strip's records carry
    addresses and never play hide and seek across channels or
    needle-thin room nulls again."""
    import numpy as _np
    f = _np.asarray(list(fgd), float)
    d = _np.minimum(_np.asarray(list(des), float), cap)
    bands = [eq.Band.from_dict(b) for b in bl]
    r = _np.asarray(eq.response_db(0.0, bands, list(f)), float)
    e = d - r
    e = e - e.mean()
    return float(f[int(_np.argmax(_np.abs(e)))])

def _fmt_hz(f):
    """20, 512.5, 8.1k -- the plaque's band endpoints."""
    if f >= 1000:
        return "%gk" % round(f / 1000.0, 1)
    return "%g" % round(f, 1)




def _load_favorites():
    """Read the pinned built-in profile ids from FAVORITES_FILE."""
    data = read_state(FAVORITES_FILE, [])
    return list(data) if isinstance(data, list) else []


def _save_favorites(ids):
    """Persist the pinned built-in profile ids to FAVORITES_FILE."""
    try:
        os.makedirs(config.CONFIG_DIR, exist_ok=True)
        tmp = FAVORITES_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(list(ids), f, indent=2)
        os.replace(tmp, FAVORITES_FILE)
    except Exception:
        pass


def _new_slot():
    """Fresh empty per-channel slot: no bands, no balance."""
    return {"bands": [], "balance": 0.0}


def _slot_from(chan):
    """An editor slot from a profile channel: its bands, as Band objects
    a drag can move, and its balance."""
    return {"bands": [eq.Band.from_dict(x)
                      for x in (chan or {}).get("bands", [])],
            "balance": eq.balance_db(chan)}


class EqWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        """Build the window from the .ui design and wire all behavior to it."""
        super().__init__(application=app)
        self.set_title("Per-Device EQ")
        self.set_default_size(640, 820)
        self.set_size_request(620, 560)  # floor: the taste table

        _born = time.monotonic()
        self.store = ProfileStore()
        debug.timing("ProfileStore", _born)
        self.favorites = set(_load_favorites())
        self.node = None
        self._loss_beat = None
        self._loss_vol = None
        self._loss_cache = None
        self.live = False
        self.current_pid = CLEAN_ID
        self.floor_off = False
        self.floor_hz = None
        self._save_source = 0
        self._step_due = False      # an edit asked for an undo step
        self._shared = {}           # key -> value _publish_sharers sent
        self._loading = False
        self.sinks = []
        self._born_pending = None   # a fork waiting for its history mark
        self._pending_out = None    # an output awaiting its profile
        self._node_gone = False
        self._seen_final = {}       # node name -> final when last listed
        self._pw = pw_backend.backend()
        self._pw_unsub = None
        self._measure_win = None

        # editor state ("slots": one per channel key)
        self.sink_keys = ["FL", "FR"]   # what the card has
        self.ch_keys = ["FL", "FR"]     # what is PAIRED: one tab each
        self.slots = {k: _new_slot() for k in self.ch_keys}
        self.cur_ch = self.ch_keys[0]
        self.preamp = 0.0
        self.bands = self.slots[self.cur_ch]["bands"]   # alias: current slot
        self.tabs = None            # the shared channel row

        # tier-2 live meter (engine created lazily: scipy is optional)
        self._meter = None
        self._meter_dev = None
        self._dev_seen = None
        self._meter_state = None
        self._meter_areas = {}
        self._bal = []
        self._sess_peak = None      # measured session max, post-EQ dBFS
        self._dead_frames = []      # capture-link watchdog (see below)
        self._meter_relinks = 0
        self._sess_samples = 0      # metered samples per channel (session)
        self.connect("map", lambda *_: self._update_meter())
        self.connect("unmap", lambda *_: self._update_meter())
        self.connect("close-request", self._on_close)

        # undo/redo history (serialized snapshots); the timeline
        # is GLOBAL -- device and taste edits interleave in it
        self._hist = []
        self._hidx = -1
        self._restoring = False
        self._dev_dirty = False     # a device-side edit awaits saving
        self.preamp_auto = True     # preamp follows Safe (Next #4)
        self._preamp_syncing = False
        self._auto_syncing = False
        self._autofit_syncing = False
        self._clamped_note = None
        self._graveyard = {}        # deleted profiles, session-kept
        self._pending_sel = None    # a mid-history switch, deferred

        b = Gtk.Builder.new_from_file(_ui_path())
        self._builder = b
        self.set_content(b.get_object("content"))
        self.header_bar = b.get_object("header_bar")
        self.header_note = b.get_object("header_note")
        self.gone_banner = b.get_object("gone_banner")
        self.not_device_banner = b.get_object("not_device_banner")
        self.hook_banner = b.get_object("hook_banner")
        self.hook_banner.connect("button-clicked",
                                 lambda _b: self._install_async())
        self.profile_button = b.get_object("profile_button")
        # the header picker is a suffix in an expander-style
        # row: flat in-row chrome, not a raised pill (HIG
        # ruling: the container was the fix, not the button)
        self.profile_button.add_css_class("flat")
        self.profile_popover = b.get_object("profile_popover")
        self.search_entry = b.get_object("search_entry")
        self.profile_list = b.get_object("profile_list")
        self.device_dd = b.get_object("device_dd")
        self.follow_btn = b.get_object("follow_btn")
        self.channel_row = b.get_object("channel_row")
        self.bypass_row = Gtk.ToggleButton(label="Bypass")
        self.bypass_row.set_tooltip_text(
            "Every output plays raw, without correction, taste and "
            "preamp, until pressed again")
        self.channel_bar = b.get_object("channel_bar")
        self.bands_group = b.get_object("bands_group")

        # ---- the device card (Next #2): picker + trust in the
        # header, the editor collapsing underneath ------------------
        self._ui_state = load_ui_state()
        self.device_card = CollapsibleCard(
            expanded=bool(self._ui_state.get("device_card", False)),
            on_toggled=self._on_device_card_toggled)
        dt = Gtk.Label(label="Device", xalign=0.0)
        dt.add_css_class("heading")
        self.device_card.add_header(dt)
        self.device_hdr = Gtk.Label(xalign=0.0)
        self.device_hdr.add_css_class("dim-label")
        self.device_hdr.add_css_class("caption")
        self.device_hdr.set_ellipsize(Pango.EllipsizeMode.END)
        self.device_card.add_header(self.device_hdr, expand=True)
        self.device_card.add_header(self.profile_button)
        card_body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                            spacing=12)
        for side in ("start", "end", "bottom"):
            getattr(card_body, "set_margin_" + side)(12)
        card_body.append(self.channel_row)
        card_body.append(self.bands_group)
        self.device_card.set_body(card_body)
        self._device_body = card_body
        b.get_object("device_card_slot").append(self.device_card)
        self.level_strip = level_strip.LevelStrip(self._level_dragged)
        b.get_object("level_slot").append(self.level_strip)

        # ---- the taste card: the layer picker in the header, the
        # active layer's editor underneath ---------------------------
        self.taste_card = CollapsibleCard(
            expanded=bool(self._ui_state.get("taste_card", False)),
            on_toggled=self._on_taste_card_toggled)
        tl = Gtk.Label(label="Taste", xalign=0.0)
        tl.add_css_class("heading")
        self.taste_card.add_header(tl)
        spacer = Gtk.Box()
        self.taste_card.add_header(spacer, expand=True)
        self.taste_button = Gtk.MenuButton()
        self.taste_button.set_valign(Gtk.Align.CENTER)
        self.taste_button.set_always_show_arrow(True)
        self.taste_button.add_css_class("flat")
        _t = time.monotonic()
        self.taste_button.set_popover(self._build_taste_popover())
        debug.timing("_build_taste_popover", _t)
        self.taste_card.add_header(self.taste_button)
        tbody = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                        spacing=12)
        for side in ("start", "end", "bottom"):
            getattr(tbody, "set_margin_" + side)(12)
        self.taste_view = PeqView(self._on_taste_view_changed,
                                  compact=True,
                                  export_prefix="taste")
        self.taste_hint = Gtk.Label(
            label="No taste layer active. Pick or create one to "
                  "dial your EQ over every device.")
        self.taste_hint.set_wrap(True)
        self.taste_hint.set_max_width_chars(46)
        self.taste_hint.add_css_class("dim-label")
        tbody.append(self.taste_hint)
        tbody.append(self.taste_view)
        self.taste_card.set_body(tbody)
        b.get_object("taste_card_slot").append(self.taste_card)

        _t = time.monotonic()
        self._build_header_buttons()
        debug.timing("_build_header_buttons", _t)
        _t = time.monotonic()
        self._build_graph()
        debug.timing("_build_graph", _t)
        self._build_preamp()
        _t = time.monotonic()
        self._build_bands_area()
        debug.timing("_build_bands_area", _t)
        self._wire_picker_actions(b)
        self._install_shortcuts(app)

        # Bypass stays until it is released, a restart included
        # (_on_bypass): the window opens showing it as it was left
        self.bypass_row.set_active(bool(self._ui_state.get("bypass")))
        self.view.set_active(not self.bypass_row.get_active())

        self.search_entry.connect("search-changed", lambda *_: self._populate_picker())
        self.bypass_row.connect("notify::active", self._on_bypass)
        self.profile_button.connect("notify::active", self._on_picker_toggle)
        self.follow_btn.connect("toggled", self._on_follow_toggled)

        self.picker = NodeMenu(self.device_dd, self._on_sink_pick)
        _t = time.monotonic()
        self._init_devices()
        debug.timing("_init_devices", _t)
        self.current_pid = self.store.binding_for(self._dev()) or CLEAN_ID
        # Bypass goes first, as the window shows it, so that a device
        # written while it is pressed is not heard with its correction
        # on the way. apply=True then writes the startup device's value.
        # Before the app starts, the hook plays what it keeps; writing
        # the same is inaudible and keeps the hook and the window in step
        # from the first turn.
        self._publish_bypass()
        _t = time.monotonic()
        self._load_profile(self.current_pid, apply=True)
        debug.timing("_load_profile", _t)
        _t = time.monotonic()
        self._populate_picker()
        debug.timing("_populate_picker", _t)
        debug.timing("EqWindow total", _born)
        if self.live:
            self._pw_unsub = self._pw.subscribe(self._on_pw_state)
            self._pw.start()
            # THE FIRST BEAT IS SPENT BEFORE ANYONE IS LISTENING.
            # _init_devices pulls the server once, up at the top of
            # this constructor, and a subscriber is only called when
            # the signature CHANGES -- so the one notify that would
            # have carried the opening state fires before this line
            # subscribes, and every tick after it says nothing
            # because nothing moved. Field-found: the banner appeared
            # only once the default sink was changed, which is simply
            # the first thing that ever changed.
            #
            # So ask for the state instead of waiting to be told,
            # through the SAME handler a beat would use: painting one
            # widget here would fix one symptom and leave the rest of
            # the opening refresh owed.
            self._on_pw_state(self._pw)

    # ---- widget construction ----------------------------------------------
    def _build_header_buttons(self):
        """Undo/redo at the start of the header bar, the primary menu
        and the bypass switch at its end."""
        self.undo_btn = Gtk.Button.new_from_icon_name("edit-undo-symbolic")
        self.undo_btn.set_tooltip_text("Undo (Ctrl+Z)")
        self.undo_btn.connect("clicked", lambda *_: self._undo())
        self.redo_btn = Gtk.Button.new_from_icon_name("edit-redo-symbolic")
        self.redo_btn.set_tooltip_text("Redo (Ctrl+Shift+Z)")
        self.redo_btn.connect("clicked", lambda *_: self._redo())
        hist_pair = Gtk.Box(spacing=0, valign=Gtk.Align.CENTER)
        hist_pair.add_css_class("linked")
        hist_pair.append(self.undo_btn)
        hist_pair.append(self.redo_btn)
        self.header_bar.pack_start(hist_pair)
        self.pref_layers = PreferenceLayers()
        menu = Gio.Menu()
        menu.append("Export EQ\u2026", "win.export-eq")
        menu.append("About Per-Device EQ", "win.about")
        # Every incarnation gets the integration switch (field
        # verdict v2): on a host run the restart just happens,
        # no questions asked; in a sandbox the dialog narrates
        # the one command. One item, labeled by the CURRENT hook
        # state, acting as a trigger.
        self._integ_menu = Gio.Menu()
        menu.append_section(None, self._integ_menu)
        self._refresh_integration_menu()
        self.menu_btn = Gtk.MenuButton(icon_name="open-menu-symbolic")
        self.menu_btn.set_tooltip_text("Main menu")
        self.menu_btn.set_menu_model(menu)
        self.menu_btn.set_primary(True)
        self.header_bar.pack_end(self.menu_btn)
        self.header_bar.pack_end(self.bypass_row)
        self._sync_taste_card()

    def _build_graph(self):
        """Create the response plot (DrawingArea) with drag + right-click gestures."""
        # The one EQ editor -- graph over band table, shared with
        # the taste layers. Edits return through _on_view_changed.
        self.view = PeqView(self._on_view_changed,
                            on_import_file=self._import_rew,
                            on_balance=self._on_balance_changed)
        self.view.graph.set_content_height(240)

        self._canvas = None          # measurement overlay cache
        self.show_meas = True
        # Text registers only: their strings feed the card header's
        # dim trust line. The bar that showed them under the table
        # duplicated that line and is gone; the eye and Re-fit moved
        # into the Bands header (see _build_bands_area).
        self.trust_label = Gtk.Label(xalign=0.0)
        self.fit_state_label = Gtk.Label()
        self.fit_bar = Gtk.ProgressBar()
        self.fit_bar.set_show_text(True)
        fit_lbl = Gtk.Label(label="Calculating new fit")
        fit_lbl.add_css_class("title-4")
        self.fit_overlay = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.fit_overlay.add_css_class("osd")
        self.fit_overlay.set_halign(Gtk.Align.CENTER)
        self.fit_overlay.set_valign(Gtk.Align.CENTER)
        for side in ("top", "bottom", "start", "end"):
            getattr(self.fit_overlay, "set_margin_" + side)(12)
        self.fit_overlay.append(fit_lbl)
        self.fit_overlay.append(self.fit_bar)
        self.fit_overlay.set_visible(False)
        over = Gtk.Overlay()
        over.set_child(self.view)
        over.add_overlay(self.fit_overlay)
        self._fitting = False
        wrap = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                       spacing=6)
        wrap.append(over)
        self.bands_group.add(wrap)

    def _on_device_card_toggled(self, expanded):
        self._ui_state["device_card"] = bool(expanded)
        save_ui_state(self._ui_state)

    def _on_meas_toggle(self, btn):
        self.show_meas = btn.get_active()
        self._sync_view_curves()

    def _sync_view_curves(self):
        """Push the measurement overlay (or its absence) into the
        editor: the view renders what it is handed, never fetches.

        The warning band rides here rather than with the floor
        button, because this runs when the canvas is REBUILT.
        The button syncs at the top of a profile load, when
        self._canvas still holds the profile being left."""
        self._start_loss_beat()
        self._loss_vol = None       # the profile changed under it
        self._loss_cache = None     # and so did everything it depends on
        self._sync_loss()
        ov = self._overlay_curve()
        if ov is None:
            self.view.set_curves(None, None)
            self.view.set_target(None)
        else:
            f, meas, spread, band = ov
            self.view.set_curves(f, meas, spread, band)
            self.view.set_target(self._lawful_target(f, meas))

    def _played_band(self, p, lo, hi):
        """The contract's frequency span: the trust zone clipped
        by ENGAGED protection. Below an engaged floor and above
        an engaged ceiling the system deliberately reproduces
        nothing -- a band we chose to mute has no flatness to
        grade and no target to draw. The gates: floor when not
        floor_off, ceiling when it stands under the engage
        threshold. The fit itself still spends over the whole
        zone; this clips only the contract's map and the flat
        number."""
        if not p.get("floor_off"):
            fl = eq.floor_hz_effective(p)
            if fl is not None:
                lo = max(lo, float(fl))
        return lo, hi

    def _lawful_target(self, f, meas):
        """The curve the solver is LAWFULLY aiming at, in the
        measured plane: the trust zone's mean level wherever the
        sag under it is within the boost cap, and measured+cap
        over deeper sags -- the gain law's silhouette. Without
        it the graph implies the solver owes what the cap
        forbids (the architect read an in-zone dip as an unmet
        lawful target; the zone border answers WHERE the law
        applies, this curve answers HOW MUCH it allows). None
        entries mark points outside the zone; None result when
        the profile has no fit to testify."""
        p = self.store.get(self.current_pid) or {}
        zone = eq.fit_zone(p)
        if zone is None or f is None or len(f) == 0:
            return None
        params = (p.get("fit") or {}).get("params") or {}
        try:
            cap = float(params.get("max_boost", 6.0))
        except (TypeError, ValueError):
            cap = 6.0
        lo, hi = self._played_band(p, *zone)
        sel = [i for i, fq in enumerate(f) if lo <= fq <= hi]
        if len(sel) < 8:
            return None
        line = sum(float(meas[i]) for i in sel) / len(sel)
        tgt = [None] * len(f)
        for i in sel:
            m = float(meas[i])
            tgt[i] = line if line - m <= cap else m + cap
        return tgt

    def _on_view_changed(self, bands, final):
        """The editor reports an edit of the shown slot: land it in
        the slot IN PLACE (the alias and the slot share the list)
        and run the classic pipeline -- fork built-ins, live apply,
        headroom, debounced save with undo history.

        A drag is one undo step. Its live reports (final False) are
        heard and saved as any edit is and ask for no step; the
        settled report that ends it asks for one. The step used to
        come with every rest of the hand longer than the save timer:
        one drag of a taste band took ten presses of Ctrl+Z to undo.
        A step still waiting from an edit made just before the grab
        lands at the first live report, on the state it was made on,
        and not in the middle of the drag with the drag's first
        stretch in it."""
        if self._loading:
            return
        if not final and self._step_due:
            self._land_save()
        self.bands[:] = [eq.Band.from_dict(b) for b in bands]
        self._ensure_editable()
        self._on_edit(step=final)

    def _on_balance_changed(self, db):
        """The Balance row of the channel in view: an edit of the
        device's correction like a band's -- a built-in is copied first,
        the device hears it, Auto follows, and the save and the undo
        step come as for any edit."""
        if self._loading:
            return
        self._slot(self.cur_ch)["balance"] = db
        self._ensure_editable()
        self._on_edit()

    def _headroom_cubes(self, loss=None):
        """Thirds of an octave where the rig is short RIGHT NOW.

        THE SAME NUMBERS AS THE CURVE. These used to be built from the
        whole map at once, band by band across every rung, while the
        curve was built from what the rig receives at the level it is
        being driven at. So they disagreed on screen: the cubes drew
        40-92 Hz off the map while the line and the red stretch said
        40.6-54.2 Hz at his knob and his correction. Two answers to
        one question is one answer too many.

        A cube is now a third of an octave of the loss curve, and it
        appears and moves with it.
        """
        if not loss:
            return (None, None)
        p = self.store.get(self.current_pid) or {}
        grid = ((p.get("measurement") or {}).get("grid") or {})
        if not grid:
            return (None, None)
        lo, ppo = float(grid["f_lo"]), float(grid["ppo"])
        a = np.array([np.nan if x is None else float(x) for x in loss],
                     float)
        n = len(a)
        freqs = np.array([lo * 2.0 ** (i / ppo) for i in range(n)])
        w = max(1, int(round(ppo / 3.0)))
        floor = level_run.WORTH_A_LINE_DB
        cubes = []
        for k in range(0, n, w):
            seg = a[k:k + w]
            hit = np.isfinite(seg) & (seg >= floor)
            if not hit.any():
                continue
            cubes.append((float(freqs[k]),
                          float(freqs[min(k + w, n) - 1]),
                          float(np.nanmax(seg[hit])),
                          float(level_run.MAP_STEP_DB), None))
        if not cubes:
            return (None, None)
        return cubes, None

    def _start_loss_beat(self):
        """Ride the backend's own tick rather than starting another.

        The first cut added a GLib timeout of its own that called
        _read_volume once a second -- and _read_volume spawns a
        pw-dump, so it paid a subprocess on the main loop every
        second, which is exactly what the sink listing carries its
        extra fields to avoid. The backend already polls; it now says
        a quiet word when a volume moves, and this listens.
        """
        if getattr(self, "_loss_beat", None) is not None:
            return
        try:
            self._loss_beat = pw_backend.backend().subscribe_volume(
                lambda _s: GLib.idle_add(self._sync_loss))
        except Exception:
            self._loss_beat = None

    def _sync_loss(self):
        """Read where the volume stands and hand the view the loss."""
        name = getattr(self, "node", None)
        vol = None
        if name:
            for snk in (pw_backend.backend().sinks or []):
                if snk.get("name") == name:
                    # gain_of_node reports (value, "hardware"/
                    # "software"/None): WHERE the multiplier lives
                    # matters to a caller that means to MOVE it, and
                    # not at all to one that only wants to know where
                    # it stands.
                    g = snk.get("gain")
                    vol = g[0] if isinstance(g, (tuple, list)) else g
                    break
        if vol is None:
            self.view.set_loss(None)
            return
        try:
            vol = float(vol)
        except (TypeError, ValueError):
            self.view.set_loss(None)
            return
        if abs(vol - (getattr(self, "_loss_vol", None) or -1)) < 1e-4:
            return
        self._loss_vol = vol
        loss = self._loss_at(vol)
        self.view.set_loss(loss)
        self.level_strip.set_state(vol, self._unsafe_from(),
                                   self._unknown_from())
        self.view.set_headroom(*self._headroom_cubes(loss))
        self.view.set_advice(self._loss_advice(loss))

    def _unsafe_from(self, adj=None):
        """The quietest knob position at which this rig is already
        short somewhere, or None when it never is.

        Bisected rather than swept: _loss_at is cheap, the answer is
        monotone in level -- every mechanism here gets worse with
        drive, never better -- and ten halvings put it inside a tenth
        of a percent.
        """
        got = self._loss_prepared()
        if not got:
            return None
        freqs, _prepared = got
        if adj is None:
            with np.errstate(all="ignore"):
                adj = self._delivered_db(freqs)
        if self._loss_advice(self._loss_at(1.0, adj)) is None:
            return None
        lo, hi = 0.0, 1.0
        for _ in range(10):
            mid = 0.5 * (lo + hi)
            if self._loss_advice(self._loss_at(mid, adj)) is None:
                lo = mid
            else:
                hi = mid
        return hi

    def _unknown_from(self):
        """The knob position above which nothing was measured.

        A map ends for a reason, and the reason decides what may be
        said about louder. If the CAPTURE ran out -- the microphone,
        not the rig -- then nothing at all is known up there, and
        three of his five rigs end that way after answering every rung
        they were given. The knob that would deliver the loudest rung
        is where the grey starts.
        """
        p = self.store.get(self.current_pid) or {}
        m = (p.get("measurement") or {})
        grid = m.get("grid") or {}
        top, why = None, None
        for rungs in level_run.maps_of(p).values():
            if not rungs:
                continue
            last = max(rungs, key=lambda r: r["level"])
            if top is None or last["level"] < top:
                top, why = last["level"], last.get("stopped_by")
        if top is None or not grid or why == "rungs":
            return None
        # the map speaks in what the rig RECEIVES; the strip speaks in
        # knob, so undo the correction at its most generous frequency
        lo, ppo = float(grid["f_lo"]), float(grid["ppo"])
        n = 0
        for rungs in level_run.maps_of(p).values():
            if rungs:
                n = max(n, max(len(r["mag_db"]) for r in rungs))
        freqs = np.array([lo * 2.0 ** (i / ppo) for i in range(n)])
        with np.errstate(all="ignore"):
            adj = self._delivered_db(freqs)
            worst = float(np.nanmax(adj)) if len(adj) else 0.0
        knob = top * 10.0 ** (-worst / 60.0)
        return None if knob >= 1.0 else max(0.0, min(1.0, knob))

    def _level_dragged(self, volume):
        """The strip is a duplicate of the system knob, so it writes
        THROUGH to the sink rather than keeping a level of its own.

        Through the one door, like every write. It used to pace its
        own writes and send each on a thread of its own: in no order,
        and unseen by a measurement. A wish returns at once and the
        wpctl runs on the backend's writer, so nothing per motion
        happens on the main loop but the handle and the picture."""
        name = getattr(self, "node", None)
        auth = pw_backend.backend()
        if not name or not any(s.get("name") == name
                               for s in (auth.sinks or [])):
            return
        auth.set_volume(name, volume)

        # the poll runs every few seconds; the picture should not wait
        self._loss_vol = None
        loss = self._loss_at(volume)
        self.view.set_loss(loss)
        self.view.set_headroom(*self._headroom_cubes(loss))
        self.view.set_advice(self._loss_advice(loss))

    def _loss_advice(self, loss):
        """One line: how far past the rig this is, and the floor that
        would fix it without giving up level.

        BOTH NUMBERS COME OUT OF THE MAP, and neither is new work. How
        far past is the worst loss on the curve. Where to cut is the
        TOP of the band the loss lives in -- everything below it is
        being asked for and not delivered, so a floor there stops
        asking without touching anything the rig can still do.

        Checked against his ear on the iLoud: the map put the loss in
        40-92 Hz, he tried a floor at 60 Hz, and the noise went. The
        top of the band is what the arithmetic offers, which is the
        same neighbourhood he found by hand.
        """
        if not loss:
            return None
        a = np.array([np.nan if x is None else float(x) for x in loss],
                     float)
        # AND IT HAS TO BE WORTH SAYING. A deficit can clear the
        # scatter and still be nothing: his Tanchjim reads a few
        # hundredths of a decibel around 35 Hz, which is a true
        # measurement and an absurd sentence -- "short by up to
        # 0.0 dB". Half a readable step is the smallest thing worth a
        # line, and it is not a taste: below it two sweeps of one rig
        # are already closer together than the claim.
        bad = np.isfinite(a) & (a >= level_run.WORTH_A_LINE_DB)
        if not bad.any():
            return None
        grid = ((self.store.get(self.current_pid) or {})
                .get("measurement") or {}).get("grid") or {}
        if not grid:
            return None
        lo, ppo = float(grid["f_lo"]), float(grid["ppo"])
        freqs = np.array([lo * 2.0 ** (i / ppo) for i in range(len(a))])
        f_lo, f_hi = float(freqs[bad][0]), float(freqs[bad][-1])
        return ("%s-%s Hz is short by up to %.1f dB; a floor at %s "
                "asks for none of it"
                % (_fmt_hz(f_lo), _fmt_hz(f_hi), float(np.nanmax(a)),
                   _fmt_hz(f_hi)))

    def _delivered_db(self, freqs, preamp=None):
        """What the correction adds at each frequency, in dB.

        The preamp takes decibels off everywhere and the filters give
        some back where they lift, so this is a CURVE and not a
        number. At a frequency lifted by 10 dB against a preamp of
        -10 it is zero -- the rig gets exactly what the sweep gave it
        -- and two octaves up it is -10.
        """
        # THE TASTE IS PART OF WHAT THE RIG RECEIVES. It is not part
        # of a profile -- it composes over the correction, after it,
        # for every chain -- and this reading had been leaving it out
        # entirely. His own layer lifts 50 Hz by twelve decibels, so
        # the arithmetic was crediting the driver with twelve it never
        # got to keep, and reported clean at levels where his ear and
        # a multitone probe both say the rig is four decibels short.
        bands = [eq.Band.from_dict(b) if isinstance(b, dict) else b
                 for b in (self.bands or [])]
        # THE FLOOR IS IN THE CHAIN TOO, and it was the one part of it
        # this reading could not see. floor_bands() never enters a
        # profile's band lists -- it is assembled when the graph is
        # built -- so cutting the floor lower did nothing here except
        # let the automatic preamp off its leash, which made
        # EVERYTHING read louder and walked the safe level backwards.
        # His words: the harder he cut, the less volume he was
        # allowed.
        try:
            prof = self.store.get(self.current_pid) or {}
            bands += [eq.Band.from_dict(b)
                      for b in (eq.floor_bands(prof) or [])]
        except Exception:
            pass
        try:
            bands += [eq.Band.from_dict(b) if isinstance(b, dict) else b
                      for b in (self.pref_layers.active_bands() or [])]
        except Exception:
            pass
        pre = (float(getattr(self, "preamp", 0.0) or 0.0)
               if preamp is None else float(preamp))
        # and the channel plays at its own level: its balance rides on
        # the preamp
        pre += float((self.slots.get(self.cur_ch) or {})
                     .get("balance") or 0.0)
        try:
            return np.asarray(eq.response_db(pre, bands, list(freqs)),
                              float)
        except Exception:
            return np.full(len(freqs), pre)

    def _loss_prepared(self):
        """Everything the loss reading needs that does NOT depend on
        the volume, worked out once.

        A RUNG'S LOSS IS A PROPERTY OF THE MAP. It does not move when
        the knob does -- only WHICH rung a frequency reads changes.
        Recomputing all of them per motion event cost 268 ms a call
        here, with the take-to-take spread walked again inside every
        iteration on top, and the fader felt like porridge next to
        gnome-control-center's, which does nothing per motion but move
        a handle.

        Cleared whenever the canvas is rebuilt, which is what happens
        when the profile, the bands, the preamp or the taste change.
        """
        got = getattr(self, "_loss_cache", None)
        if got is not None:
            return got
        p = self.store.get(self.current_pid) or {}
        m = (p.get("measurement") or {})
        grid = m.get("grid") or {}
        maps = []
        for rungs in level_run.maps_of(p).values():
            if len(rungs or []) >= 2:
                maps.append(sorted(rungs, key=lambda r: r["level"]))
        if not maps or not grid:
            self._loss_cache = ()
            return self._loss_cache
        lo, ppo = float(grid["f_lo"]), float(grid["ppo"])
        n = max(len(r["mag_db"]) for rungs in maps for r in rungs)
        freqs = np.array([lo * 2.0 ** (i / ppo) for i in range(n)])
        # THE MAP CARRIES ITS OWN SCATTER, measured by playing its
        # base rung twice, in the same conditions as the loss it
        # gates. Older maps have none and fall back to the takes,
        # which is where this number used to come from -- and which
        # tied a map to a measurement it has nothing to do with.
        own = None
        for rungs in maps:
            sc = rungs[0].get("scatter_db")
            if sc:
                a = np.array([np.nan if x is None else float(x)
                              for x in sc], float)
                own = a if own is None else np.fmax(own, a[:len(own)])
        if own is not None and len(own) >= n:
            w = max(3, int(round(ppo / 3.0)))
            sm = level_run.running_median(own[:n], w, fill=1.0)
            gate = 2.0 * sm
        else:
            gate = 2.0 * self._spread(ppo, n)
        # AND NEVER UNDER WHAT IS WORTH SAYING. The gate says a loss
        # is real -- twice what two sweeps of this rig disagree by,
        # hundredths on a coupler -- and the curve turned red on it
        # while the advice line, the strip and the cubes waited for
        # half a readable step: his TWS at their working level lose a
        # few tenths across the band, the peak rising a hair more
        # than the curve on every rig, and the line went red and
        # renamed itself "what you hear" over a curve that had not
        # visibly moved. One bar for everything the loss feeds, and
        # it is the bar three of the four already used.
        gate = np.fmax(gate, level_run.WORTH_A_LINE_DB)
        prepared = []
        for rungs in maps:
            # THE BASE IS THE QUIETEST RUNG THAT IS ITSELF HEARD, not
            # simply the quietest. Everything is read against it, so
            # its own noise enters every reading: on a walk whose base
            # stood 1.4 dB over the noise at 50 Hz the loss at the top
            # read 4.89 dB, and against a base standing 21.5 dB over
            # it the same rung read 3.92. Nearly a decibel of the
            # answer was the reference's hiss.
            #
            # It happens when the search settles low -- a sensitive
            # microphone reaches the capture ceiling at a lower knob
            # -- and the map then starts twelve decibels under that,
            # in the noise. Choosing the base by AUDIBILITY costs
            # nothing: the rungs are already walked.
            base = rungs[0]
            for cand in rungs[:-1]:
                off = cand.get("heard_offset_db")
                if off is None:
                    continue
                cm = np.array([np.nan if x is None else float(x)
                               for x in cand["mag_db"]], float)
                with np.errstate(all="ignore"):
                    heard = cm - off
                    ok = np.isfinite(heard) & (
                        heard > level_run.HEARD_OVER_NOISE_DB)
                if ok.sum() >= 0.25 * len(cm):
                    base = cand
                    break
            bm = np.array([np.nan if x is None else float(x)
                           for x in base["mag_db"]], float)
            # what a bin of THIS walk is worth, fitted from the rung
            # that was played twice. A map with none cannot be read.
            model = level_run.scatter_model(rungs[0])
            if model is None:
                continue
            steps = []
            for r in rungs[rungs.index(base) + 1:]:
                rise = level_run.asked_db(base, r)
                off = r.get("heard_offset_db")
                if off is None or rise < level_run.MIN_READABLE_STEP:
                    continue
                cm = np.array([np.nan if x is None else float(x)
                               for x in r["mag_db"]], float)
                with np.errstate(all="ignore"):
                    d = level_run.shortfall_db(
                        bm, cm, cm - off, rise, freqs, ppo,
                        level_run.expected_scatter(model, cm - off))
                    d = np.where(d > gate, d, 0.0)
                steps.append((float(r["level"]), np.nan_to_num(d)))
            if steps:
                prepared.append(steps)
        # THE CORRECTION'S OWN CURVE IS NOT CACHED WITH THE MAP. The
        # map is a property of the rig and costs a sixth of a second
        # to work out; the correction changes whenever a handle moves
        # and now costs under a millisecond. Keeping them together
        # meant a floor drag had to rebuild the whole thing, so the
        # shading only caught up when the hand let go.
        self._loss_cache = (freqs, prepared) if prepared else ()
        return self._loss_cache

    def _loss_at(self, volume, adj=None):
        """Output the rig is not giving at `volume`, per grid point.

        THE SWEEP PLAYED FLAT AND THE MUSIC DOES NOT, so the knob is
        not the level the rig receives. Every rung of the map was
        measured with an unattenuated sweep; what a listener plays
        goes through the correction first, and the correction is a
        curve. His words for it: the bass arrives at the sweep's own
        level because the filters give back what the preamp took,
        while everything that shouts is turned down.

        So each frequency is read at the rung matching what the rig
        RECEIVES there -- knob plus correction plus taste -- and
        different frequencies may come from different rungs.

        THE MAP IS A FEW MEASURED LEVELS AND NOTHING BETWEEN THEM, so
        each frequency holds the last rung at or below its delivered
        level rather than interpolating to the next: on his JBL the
        transition is a step, not a slope. Below the quietest rung and
        above the loudest there is nothing to say, and it says
        nothing.
        """
        got = self._loss_prepared()
        if not got or volume is None:
            return None
        freqs, prepared = got
        if adj is None:
            with np.errstate(all="ignore"):
                adj = self._delivered_db(freqs)
        with np.errstate(all="ignore"):
            here = float(volume) * 10.0 ** (adj / 60.0)
        worst = None
        for steps in prepared:
            take = np.zeros(len(freqs))
            for level, d in steps:
                take = np.where(here >= level - 1e-9, d, take)
            worst = take if worst is None else np.fmax(worst, take)
        if worst is None:
            return None
        return [None if not np.isfinite(v) else float(v) for v in worst]

    def _spread(self, ppo, n):
        """How much two sweeps of one rig disagree, per frequency --
        the floor a loss has to clear to be worth drawing.

        THE TAKES ALREADY MEASURE THIS. A channel is swept several
        times at ONE level, and the difference between those takes is
        exactly the scatter, with no level change mixed in. The first
        cut of this read the spread between RUNGS instead, which is
        circular: rungs differ by level and by the very loss being
        tested, so the loss would have been measured against itself.
        """
        p = self.store.get(self.current_pid) or {}
        takes = ((p.get("measurement") or {}).get("takes") or [])
        by_ch = {}
        for t in takes:
            if t.get("mag_db_uncal"):
                by_ch.setdefault(t.get("channel"), []).append(
                    np.array([np.nan if x is None else float(x)
                              for x in t["mag_db_uncal"]], float))
        w = max(3, int(round(ppo / 3.0)))
        best = None
        for rows in by_ch.values():
            if len(rows) < 2:
                continue
            a = np.vstack([r[:n] for r in rows if len(r) >= n])
            if a.shape[0] < 2:
                continue
            with np.errstate(all="ignore"):
                sp = np.nanmax(a, 0) - np.nanmin(a, 0)
            best = sp if best is None else np.fmax(best, sp)
        if best is None:
            return 1.0
        return level_run.running_median(best[:n], w, fill=1.0)

    def _overlay_curve(self):
        """(freqs, measured, spread, trust_band) for the slot on
        screen, or None: no canvas, overlay off, or this tab feeds
        from a channel the canvas never measured."""
        c = self._canvas
        if not c or not self.show_meas or not c.get("curves"):
            return None
        # the tab wears a SINK name, the canvas is keyed by the
        # PROFILE channel it feeds from -- the same translation the
        # slots use, and the one that makes a lone channel show up
        # under every tab it spreads to
        key = (getattr(self, "ch_map", None) or {}).get(self.cur_ch,
                                                        self.cur_ch)
        if key not in c["curves"]:
            return None
        cv = c["curves"][key]
        return cv["f"], cv["meas"], cv["spread"], c["band"].get(key)

    def _canvas_refresh(self):
        """Recompute the measurement overlay and the trust plaque for
        the loaded profile: cheap (a few ms over the stored
        magnitudes), runs on every load and debounced save so the
        stale / incomplete / edited chips never lie."""
        p = self.store.get(self.current_pid) or {}
        m = p.get("measurement")
        has = isinstance(m, dict) and bool(m.get("takes"))
        self.meas_toggle.set_visible(bool(has))
        if not has:
            self._canvas = None
            self.device_hdr.set_text("")
            self._sync_view_curves()
            return
        from . import refit, trust      # heavy deps stay lazy
        from . import export_peq, fit_peq
        fit = p.get("fit") or {}
        params = fit.get("params") or {}
        cache = {"curves": {}, "band": {}, "err": None,
                 "ylo": None, "yhi": None}
        try:
            results, _ = refit.channel_results(
                m, smoothing=params.get("smoothing", 6))
        except refit.RefitError as e:
            cache["err"] = str(e)
            results = {}
        rep = trust.assess(p)
        lo_all = hi_all = None
        for key, r in results.items():
            d = r["data"]
            f = [float(v) for v in d["freq_hz"]]
            mag = [float(v) for v in d["mag_db_smoothed"]]
            band = ((rep or {}).get("channels", {})
                    .get(key, {}).get("band"))
            nlo = params.get("f_lo") or (band[0] if band else f[0])
            nhi = params.get("f_hi") or (band[1] if band else f[-1])
            sel = [v for fv, v in zip(f, mag) if nlo <= fv <= nhi]
            off = (sum(sel) / len(sel)) if sel else 0.0
            meas = [v - off for v in mag]
            sp = d.get("spread_db")
            spread = ([float(v) for v in sp]
                      if sp is not None else None)
            lo = min(v - (spread[i] if spread else 0.0)
                     for i, v in enumerate(meas))
            hi = max(v + (spread[i] if spread else 0.0)
                     for i, v in enumerate(meas))
            lo_all = lo if lo_all is None else min(lo_all, lo)
            hi_all = hi if hi_all is None else max(hi_all, hi)
            cache["curves"][key] = {"f": f, "meas": meas,
                                    "spread": spread}
            cache["band"][key] = band
            bl = [b for b in ((p.get("channels") or {})
                              .get(key, {}).get("bands") or [])
                  if b.get("enabled", True)]
            if bl and fit:
                fgd, des, _m = fit_peq.desired_curve(f, mag,
                                                     nlo, nhi)
                rv = export_peq.chain_fit_residual(
                    list(fgd), list(des), bl,
                    cap=float(params.get("max_boost", 6.0)))
                if (cache.get("fit_resid") is None
                        or rv > cache["fit_resid"]):
                    cache["fit_resid"] = rv
                    cache["fit_addr"] = (_resid_addr(
                        fgd, des, bl,
                        float(params.get("max_boost", 6.0))),
                        key)
                # the second truth: distance to the STRAIGHT
                # line, unpayable debt included -- so the low
                # fit number cannot read as a finish line drawn
                # right after the start. Two numbers, two
                # questions: fit grades the solver against the
                # lawful target, flat grades the RESULT against
                # the wish.
                plo, phi = self._played_band(p, nlo, nhi)
                ps = [i for i, fq in enumerate(fgd)
                      if plo <= fq <= phi]
                fv = export_peq.chain_fit_residual(
                    [fgd[i] for i in ps],
                    [des[i] for i in ps], bl,
                    cap=float("inf"))
                if (cache.get("flat_resid") is None
                        or fv > cache["flat_resid"]):
                    cache["flat_resid"] = fv
                    cache["flat_addr"] = (_resid_addr(
                        [fgd[i] for i in ps],
                        [des[i] for i in ps], bl,
                        float("inf")), key)
        if lo_all is not None:
            cache["ylo"], cache["yhi"] = lo_all - 3.0, hi_all + 3.0
        self._canvas = cache

        ids = refit.fit_take_ids(m)
        used = set(fit.get("takes") or [])
        stale = refit.fit_is_stale(p)
        incomplete = bool(fit) and bool(ids - used)
        edited = bool(fit.get("edited"))
        if cache["err"]:
            txt = "Measurement: %s" % cache["err"]
        elif rep:
            band = rep.get("band")
            btxt = ("%s–%s Hz" % (_fmt_hz(band[0]),
                                       _fmt_hz(band[1]))
                    if band else "no controlled band")
            txt = "Trust %d · %s" % (rep.get("score", 0), btxt)
            fr = cache.get("fit_resid")
            if fr is not None:
                txt += " · fit %.2f dB" % fr
                fl2 = cache.get("flat_resid")
                if fl2 is not None and fl2 > fr + 0.05:
                    txt += " · flat %.1f dB" % fl2
            # the floor number moved onto its own handle: the
            # caption never had room for the tail and cut it off
        else:
            txt = "Measurement attached"
        self.trust_label.set_text(txt)
        tips = list((rep or {}).get("reasons") or [])
        if cache.get("fit_resid") is not None:
            addr = cache.get("fit_addr")
            if addr:
                tips.append("fit: worst at %s Hz (%s)"
                            % (_fmt_hz(addr[0]), addr[1]))
        if cache.get("flat_resid") is not None:
            addr = cache.get("flat_addr")
            if addr:
                tips.append("flat (played band): worst at %s Hz"
                            " (%s)" % (_fmt_hz(addr[0]), addr[1]))
        self.device_hdr.set_tooltip_text("\n".join(tips) or None)
        chips = [t for t, on in (("stale", stale),
                                 ("incomplete", incomplete),
                                 ("edited", edited)) if on]
        self.fit_state_label.set_visible(bool(chips))
        self.fit_state_label.set_text(" · ".join(chips))
        for cls in ("error", "warning", "dim-label"):
            self.fit_state_label.remove_css_class(cls)
        if chips:
            self.fit_state_label.add_css_class(
                "error" if stale else
                "warning" if incomplete else "dim-label")
        self._autofit_syncing = True
        try:
            self.refit_btn.set_active(bool(fit) and not edited
                                      and not stale)
        finally:
            self._autofit_syncing = False
        self.refit_btn.set_sensitive(
            not cache["err"] and bool(fit or ids)
            and self._editable(self.current_pid))
        bits = [self.trust_label.get_text(),
                self.fit_state_label.get_text()]
        self.device_hdr.set_text(
            " \u00b7 ".join(x for x in bits if x))
        self._sync_view_curves()

    def _on_refit(self, *_):
        """Re-fit the profile from its own canvas; hand edits ask."""
        p = self.store.get(self.current_pid) or {}
        if (p.get("fit") or {}).get("edited"):
            dlg = Adw.AlertDialog(
                heading="Discard hand edits?",
                body="The bands were edited by hand after the fit. "
                     "Re-fitting rebuilds them from the stored "
                     "measurement and discards those edits.")
            dlg.add_response("cancel", "Cancel")
            dlg.add_response("refit", "Re-fit")
            dlg.set_response_appearance(
                "refit", Adw.ResponseAppearance.DESTRUCTIVE)
            dlg.set_default_response("cancel")
            dlg.set_close_response("cancel")
            dlg.connect("response", lambda _d, r:
                        self._refit_now() if r == "refit" else None)
            dlg.present(self)
            return
        self._refit_now()

    def _refit_now(self):
        self._start_profile_fit(self.current_pid, allow_edited=True)

    def _start_profile_fit(self, pid, bands=None, f_lo=None,
                           f_hi=None, allow_edited=False):
        """The one fit runner: the plaque's Re-fit and the closing
        measurement window both land here. Runs refit_and_save on a
        worker while an OSD overlay with a real per-channel progress
        bar sits over the response plot; the graph is insensitive
        for the duration so a drag cannot race the reload."""
        if self._fitting or self.store.get(pid) is None:
            return
        self._fitting = True
        self.fit_bar.set_fraction(0.0)
        self.fit_bar.set_text("Fitting\u2026")
        self.fit_overlay.set_visible(True)
        self.view.set_sensitive(False)
        self.refit_btn.set_sensitive(False)
        res = {}

        def tick(frac, key, band, horizon, evals):
            def ui():
                self.fit_bar.set_fraction(frac)
                if key and horizon:
                    self.fit_bar.set_text(
                        "Fitting %s -- band %d/%d,"
                        " %d evaluations"
                        % (key, min(band + 1, horizon), horizon,
                           evals))
                else:
                    self.fit_bar.set_text(
                        "Fitting %s\u2026" % key if key
                        else "Done")
                return False
            GLib.idle_add(ui)

        def done():
            self._fitting = False
            self.fit_overlay.set_visible(False)
            self.view.set_sensitive(True)
            self.refit_btn.set_sensitive(True)
            if res.get("err") is not None:
                dlg = Adw.AlertDialog(
                    heading="Could not fit",
                    body=str(res["err"]))
                dlg.add_response("close", "Close")
                dlg.set_default_response("close")
                dlg.set_close_response("close")
                dlg.present(self)
            elif self.current_pid == pid:
                self._load_profile(pid, edit=True)
            else:
                self._populate_picker()
            return False

        def work():
            from . import measure_build
            try:
                measure_build.refit_and_save(
                    self.store, pid, bands=bands, f_lo=f_lo,
                    f_hi=f_hi, allow_edited=allow_edited,
                    progress=tick)
            except Exception as e:
                res["err"] = e
            GLib.idle_add(done)
        threading.Thread(target=work, daemon=True).start()

    # ---- graph geometry / interaction (drag band handles) ------------------
    def _build_preamp(self):
        """The closing card, hand-rolled like the others: a header
        row (the Preamp title, the readout, the warning, the spin,
        the Auto mode) over the per-channel meters."""
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        card.add_css_class("card")
        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,
                      spacing=6)
        for side in ("top", "bottom"):
            getattr(hdr, "set_margin_" + side)(6)
        for side in ("start", "end"):
            getattr(hdr, "set_margin_" + side)(12)
        pt = Gtk.Label(label="Preamp", xalign=0.0)
        pt.add_css_class("heading")
        hdr.append(pt)
        self.preamp_sub = Gtk.Label(xalign=0.0)
        self.preamp_sub.add_css_class("dim-label")
        self.preamp_sub.add_css_class("caption")
        self.preamp_sub.set_hexpand(True)
        self.preamp_sub.set_ellipsize(Pango.EllipsizeMode.END)
        hdr.append(self.preamp_sub)
        self.preamp_spin = Gtk.SpinButton.new_with_range(-DB_MAX, DB_MAX, 0.5)
        self.preamp_spin.set_digits(1)
        self.preamp_spin.set_valign(Gtk.Align.CENTER)
        self._put_preamp = focus.connect_value(self.preamp_spin,
                                               self._on_preamp)
        self._tame_scroll(self.preamp_spin)
        self.auto_button = Gtk.ToggleButton(label="Auto")
        self.auto_button.set_active(True)
        self.auto_button.set_valign(Gtk.Align.CENTER)
        self.auto_button.set_tooltip_text(
            "Preamp follows the Safe value on every edit of either "
            "layer. Turning the preamp by hand un-presses this and "
            "leaves you in charge; the session clamp still pulls the "
            "level down when a real peak clips. One shared value for "
            "all channels, so the balance encoded by the curves "
            "survives.")
        self.auto_button.connect("toggled", self._on_auto_toggled)
        # tier-1 clip lamp (ROADMAP Task 2): shown when the headroom estimate
        # crosses 0 dBFS; the row subtitle carries the estimate readout.
        self.clip_icon = Gtk.Image.new_from_icon_name("dialog-warning-symbolic")
        self.clip_icon.add_css_class("error")
        self.clip_icon.set_valign(Gtk.Align.CENTER)
        self.clip_icon.set_visible(False)
        hdr.append(self.clip_icon)
        ppair = Gtk.Box(spacing=0, valign=Gtk.Align.CENTER)
        ppair.add_css_class("linked")
        ppair.append(self.preamp_spin)
        ppair.append(self.auto_button)
        hdr.append(ppair)
        card.append(hdr)
        self._preamp_subtitle = "Headroom for this device"
        # the closing card's second half: per-channel level meters
        # (rows are rebuilt whenever the channel set changes)
        self.meters_grid = Gtk.Grid(column_spacing=10, row_spacing=4)
        for side in ("top", "bottom", "start", "end"):
            getattr(self.meters_grid, "set_margin_" + side)(12)
        self._meters_row = self.meters_grid
        self._meters_row.set_visible(False)
        card.append(self.meters_grid)
        b = self._builder
        b.get_object("preamp_card_slot").append(card)

    def _build_bands_area(self):
        """The editor's action strip inside the device card: the
        measurement eye on the left, Import and the Auto-fit mode
        on the right. The Bands caption died -- the channel tab
        above already says it; Clear died -- six trash cans and
        Ctrl+Z cover it."""
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,
                      spacing=6)
        self.meas_toggle = Gtk.ToggleButton()
        self.meas_toggle.set_icon_name("view-reveal-symbolic")
        self.meas_toggle.set_active(True)
        self.meas_toggle.add_css_class("flat")
        self.meas_toggle.set_visible(False)
        self.meas_toggle.set_tooltip_text(
            "Show the measurement behind this profile")
        self.meas_toggle.connect("toggled", self._on_meas_toggle)
        row.append(self.meas_toggle)
        # the globals-row law (the architect's rule): everything
        # under a tab affects only the tab; the eye, Auto and
        # the floor act profile-wide, so they share this strip.
        #
        # ALL THREE ARE FLAT: this strip is the plotter's own
        # toolbar, and a toolbar wears flat. The old line here
        # said the opposite for two reasons and both were bad.
        # It claimed a flat toggle does not show its pressed
        # state, which the eye has been disproving in this very
        # strip since the day it was built: flat, on, and
        # filled. And it took the preamp's Auto as the
        # precedent, which does not transfer -- that one sits
        # in a box carrying the css class "linked", welded to
        # its spin button as one instrument, and the frame
        # there belongs to the GROUP rather than to the button.
        # A flat member would break the group's own outline.
        # Nothing in this strip is linked to anything, so
        # nothing here inherits that frame.
        self.floor_btn = Gtk.ToggleButton()
        self.floor_btn.add_css_class("flat")
        self.floor_btn.set_icon_name("pde-floor-symbolic")
        # the glyph is the filter's own response, so a hand that has
        # never met the word "Floor" still sees which end is cut. The
        # word survives where a word is the right medium: in the
        # tooltip, and here for anyone who reads the screen rather
        # than looks at it
        self.floor_btn.update_property(
            [Gtk.AccessibleProperty.LABEL], ["Floor"])
        self.floor_btn.set_visible(False)
        self.floor_btn.connect("toggled", self._on_floor_toggled)
        row.append(self.floor_btn)
        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        row.append(spacer)
        self.refit_btn = Gtk.ToggleButton(label="Auto")
        # it stays a pair with the preamp's Auto in its WORD,
        # which is what a pair of them is about; the frame is
        # decided by the container instead, and this one has no
        # group. Flat with a label is legal by the house's own
        # H3, which bites at FLAT_LABEL_MAX characters, where a
        # label stops reading as a control: "Auto" is four
        self.refit_btn.add_css_class("flat")
        self.refit_btn.set_tooltip_text(
            "The EQ follows the measurement. Hand edits un-press "
            "this; pressing it re-fits from the stored takes and "
            "returns the scientific correction")
        self.refit_btn.connect("toggled", self._on_autofit_toggled)
        row.append(self.refit_btn)
        self._device_body.insert_child_after(row, self.channel_row)

    def _on_autofit_toggled(self, btn):
        """Pressing Auto returns the scientific correction: a
        re-fit from the stored takes (hand edits ask first).
        Un-pressing by hand means nothing -- edits un-press it
        themselves."""
        if self._autofit_syncing or self._loading:
            return
        if btn.get_active():
            self._on_refit()
        else:
            self._autofit_syncing = True
            try:
                btn.set_active(True)
            finally:
                self._autofit_syncing = False

    def _wire_picker_actions(self, b):
        """The picker's actions live beside the search entry now --
        New and Import as flat icon buttons, Text-Editor style --
        and the list itself is a navigation sidebar: compact rows,
        no separators."""
        new_btn = b.get_object("picker_new_btn")
        new_btn.add_css_class("flat")
        new_btn.connect("clicked", self._on_create_new)
        imp_btn = b.get_object("picker_import_btn")
        imp_btn.add_css_class("flat")
        imp_btn.connect("clicked", lambda *_: self._import_profile())
        self.profile_list.connect("row-activated", self._on_pick_row)

    def _install_shortcuts(self, app):
        """Register the win.* actions: undo / redo with their
        accelerators, the primary-menu items without."""
        for name, cb, accels in (("undo", self._undo, ["<Control>z"]),
                                 ("redo", self._redo,
                                  ["<Control><Shift>z", "<Control>y"]),
                                 ("export-eq", self._on_export_eq, []),
                                 ("integration",
                                  self._on_integration, []),
                                 ("about", self._on_about, [])):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", lambda _a, _p, cb=cb: cb())
            self.add_action(action)
            if accels:
                app.set_accels_for_action("win." + name, accels)
        pair = Gio.SimpleAction.new("pair-add",
                                    GLib.VariantType.new("s"))
        pair.connect("activate",
                     lambda _a, p: self._add_pair(p.get_string()))
        self.add_action(pair)

    _WP_RESTART_CMD = "systemctl --user restart wireplumber"

    _chip_css_installed = False

    @classmethod
    def _install_chip_css(cls):
        """The command chip borrows the accent, the way About's
        version pill does -- and follows the system accent color
        the same way (field verdict, shown live by switching the
        accent to pink)."""
        if cls._chip_css_installed:
            return
        cls._chip_css_installed = True
        css = Gtk.CssProvider()
        data = """
        .command-chip {
          background-color: alpha(@accent_bg_color, .15);
          color: @accent_color;
        }
        .command-chip:hover {
          background-color: alpha(@accent_bg_color, .25);
        }
        """
        if hasattr(css, "load_from_string"):
            css.load_from_string(data)
        else:
            css.load_from_data(data.encode())
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), css,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    def _command_dialog(self, heading, body, command):
        """The command dialog, built the way About is built
        inside (field verdict: the toast must come from the same
        shelf): Adw.Dialog + ToastOverlay, a header bar whose
        close button is the only chrome, the command as a pill
        chip, and a REAL Adw.Toast rising from the bottom on
        copy. AlertDialog offers no room for an overlay, so this
        one dialog composes the stock parts by hand."""
        dlg = Adw.Dialog()
        dlg.set_title(heading)
        dlg.set_content_width(420)
        overlay = Adw.ToastOverlay()
        tv = Adw.ToolbarView()
        hb = Adw.HeaderBar()
        hb.set_show_title(False)
        tv.add_top_bar(hb)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                      spacing=12)
        box.set_margin_start(24)
        box.set_margin_end(24)
        box.set_margin_bottom(24)
        head = Gtk.Label(label=heading, wrap=True,
                         justify=Gtk.Justification.CENTER)
        head.add_css_class("title-2")
        text = Gtk.Label(label=body, wrap=True,
                         justify=Gtk.Justification.CENTER)
        self._install_chip_css()
        chip = Gtk.Button(label=command)
        chip.add_css_class("pill")
        chip.add_css_class("monospace")
        chip.add_css_class("command-chip")
        chip.set_halign(Gtk.Align.CENTER)
        chip.set_tooltip_text("Copy to clipboard")

        def copied(_b):
            self.get_clipboard().set(command)
            overlay.add_toast(Adw.Toast.new("Copied to clipboard"))
        chip.connect("clicked", copied)
        box.append(head)
        box.append(text)
        box.append(chip)
        tv.set_content(box)
        overlay.set_child(tv)
        dlg.set_child(overlay)
        dlg.present(self)
        return dlg

    def _refresh_integration_menu(self):
        """The integration item states the opposite of the
        CURRENT hook state. Refreshed at build and after each
        trigger; an external change (CLI in a parallel shell)
        is picked up on the next toggle."""
        m = getattr(self, "_integ_menu", None)
        if m is None:
            return
        m.remove_all()
        m.append("Remove integration"
                 if integration.hook_installed()
                 else "Install integration", "win.integration")

    def _hook_banner(self, hook):
        """The hook, watched rather than checked once at launch.

        It used to be asked one question at startup and believed for
        the rest of the session; a hook that died, or came back
        speaking another protocol, went unremarked while nothing was
        applied. It now rides the heartbeat, so the banner appears by
        itself and leaves by itself when the thing is fixed --
        nothing to dismiss, because there is nothing to dismiss when
        a problem stops existing.

        No banner for success. The menu entry flipping to Remove
        integration already says it landed, and a strip of chrome
        that has to be closed by hand is work handed to the person
        for no news.

        A dialog is kept for exactly one case, elsewhere: when the
        person has to run a command themselves. That needs a copy
        button and an OK, which a banner cannot carry.

        The states, in the order they are asked: BROKEN (one file of
        two), ABSENT (nothing installed, or removed by hand), SILENT
        (installed but not answering), MISMATCHED (answering another
        protocol), and well -- the only one that says nothing.
        """
        found, ver = hook
        if found is None:
            # nothing has been pulled yet, so the SERVER's half is
            # unknown -- but the disk's half is not, and "no files at
            # all" is answerable right now. Silence here was what
            # hid the strip on a machine whose state never changed.
            if integration.hook_installed() \
                    or integration.hook_half_installed():
                return
        if integration.hook_half_installed():
            # one file of two: WirePlumber loads nothing and says so
            # on every start, and this used to read as "removed"
            self.hook_banner.set_title(
                "The integration is broken: one of its two files is "
                "missing")
            self.hook_banner.set_revealed(True)
            return
        if not integration.hook_installed():
            # NOT A SILENCE ANY MORE. A first run used to stop behind
            # a modal asking to install, with Quit as the other
            # answer; a removal afterwards said nothing at all, and
            # the window then sat there looking normal while nothing
            # it did reached the ears. Both are the same state --
            # there is no hook -- and it belongs in the strip that
            # carries every other thing wrong with the hook.
            self.hook_banner.set_title(
                "The EQ is not applied: the WirePlumber integration "
                "is not installed")
            self.hook_banner.set_button_label("Install")
            self.hook_banner.set_revealed(True)
            return
        self.hook_banner.set_button_label("Retry")
        if not found:
            self.hook_banner.set_title(
                "The correction is not being applied: the hook is "
                "not answering")
        elif str(ver) != config.PROTOCOL:
            shown = ver if ver is not None else "pre-1 (no stamp)"
            self.hook_banner.set_title(
                "The hook speaks protocol %s, this app speaks %s -- "
                "edits may not apply until they match"
                % (shown, config.PROTOCOL))
        else:
            self.hook_banner.set_revealed(False)
            return
        self.hook_banner.set_revealed(True)

    def _install_async(self):
        """Install OFF THE MAIN LOOP, and narrate once when it ends.

        install_full now waits for the hook to answer and feeds it
        before returning -- about three seconds after a WirePlumber
        restart -- so running it here would freeze the window for
        that long, which is its own kind of lie. The narration waits
        with it: saying "installed" and then, seconds later, "the
        hook never came up" is one lie in two acts.
        """
        def work():
            try:
                result = integration.install_full()
            except FileNotFoundError as e:
                GLib.idle_add(failed, str(e))
                return
            GLib.idle_add(landed, result)

        def failed(msg):
            err = Adw.AlertDialog(heading="Install failed", body=msg)
            err.add_response("close", "Close")
            err.set_default_response("close")
            err.present(self)
            return False

        def landed(result):
            self._refresh_integration_menu()
            self._show_install_result(result)
            return False

        pw_backend.in_thread(work)

    def _show_install_result(self, result):
        """Say something ONLY when the person has to do something.

        A dialog is for work, not for news: it stops everything and
        waits to be dismissed. The one case that earns it is a
        WirePlumber that would not restart from here, because then
        there is a command to copy and run by hand.

        Everything else is silence. Success says nothing -- the menu
        entry flipping to Remove integration is the news, and a modal
        that has to be closed is a chore handed over for none. A hook
        that did not come up says nothing HERE either: it is a
        standing condition, not an event, and the banner carries it
        for as long as it lasts -- this window used to pop "Integration
        installed" over a banner reading "the hook is not answering",
        two voices contradicting each other in one frame.
        """
        if result.get("restarted") is False:
            where = (" on the host"
                     if os.environ.get("FLATPAK_ID") else "")
            body = ("The WirePlumber hook is installed but "
                    "the service was not restarted, so it is "
                    "not loaded yet -- run the command below "
                    "once%s.\n\nTo remove it later, use Remove "
                    "integration in the main menu." % where)
            self._command_dialog("Integration installed", body,
                                 self._WP_RESTART_CMD)

    def _on_integration(self):
        """The menu trigger: install or remove by the CURRENT
        hook state."""
        if not integration.hook_installed():
            self._install_async()
            return
        ask = Adw.AlertDialog(
            heading="Remove system integration?",
            body="The WirePlumber hook and its config leave "
                 "your user session; the EQ stops applying once "
                 "the service restarts. Profiles and the saved "
                 "EQ state stay on disk.")
        ask.add_response("cancel", "Cancel")
        ask.add_response("remove", "Remove")
        ask.set_response_appearance(
            "remove", Adw.ResponseAppearance.DESTRUCTIVE)
        ask.set_default_response("cancel")
        ask.set_close_response("cancel")

        def done(_d, resp):
            if resp != "remove":
                return
            result = integration.uninstall_full()
            self._refresh_integration_menu()
            if result.get("restarted") is False:
                where = (" on the host"
                         if os.environ.get("FLATPAK_ID") else "")
                body = ("The files are removed, but WirePlumber "
                        "still runs the loaded hook until the "
                        "command below runs once%s." % where)
                self._command_dialog("Integration removed", body,
                                     self._WP_RESTART_CMD)
            # and nothing when it simply worked: removing is a
            # deliberate act, the menu entry has already flipped back
            # to Install integration, and a modal that has to be
            # closed is a chore handed over for news the person
            # already has. The same rule the install side follows --
            # a dialog is for work, not for saying yes.
        ask.connect("response", done)
        ask.present(self)

    def _on_export_eq(self):
        """Open the export wizard (primary menu). Imported lazily:
        the dialog module is only needed once someone exports."""
        from .export_wizard import ExportDialog
        ExportDialog(self).present(self)

    def _on_about(self):
        d = Adw.AboutDialog(
            application_name="Per-Device EQ",
            application_icon=APP_ID,
            developer_name="Mikhail Gavrilov",
            version=__version__,
            website="https://github.com/NTMan/PerDeviceEQ",
            issue_url="https://github.com/NTMan/PerDeviceEQ"
                      "/issues",
            license_type=Gtk.License.GPL_3_0)
        d.present(self)
        return d

    # ---- scroll taming (wheel must not change spin/dropdown values) --------
    def _tame_scroll(self, widget):
        """Keep the wheel from editing a value; scroll the page instead."""
        ctrl = Gtk.EventControllerScroll.new(
            Gtk.EventControllerScrollFlags.VERTICAL)
        ctrl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        ctrl.connect("scroll", self._on_widget_scroll)
        widget.add_controller(ctrl)

    def _on_widget_scroll(self, ctrl, dx, dy):
        """CAPTURE-phase scroll handler backing _tame_scroll: forward the
        wheel to the enclosing scrolled page and swallow it here, so the
        spin button / dropdown value is left untouched.
        """
        w = ctrl.get_widget()
        sw = w.get_ancestor(Gtk.ScrolledWindow) if w else None
        if sw is not None:
            adj = sw.get_vadjustment()
            if adj is not None:
                step = adj.get_step_increment()
                if step <= 0:
                    step = 30.0
                new = adj.get_value() + dy * step
                new = max(adj.get_lower(),
                          min(new, adj.get_upper() - adj.get_page_size()))
                adj.set_value(new)
        return True

    # ---- device ------------------------------------------------------------
    # ---- device picker (header) + follow default (live) -------------------
    def _init_devices(self):
        """Fill the device dropdown from PipeWire and select the default
        sink, whatever it is (pw_backend.node_to_open)."""
        self.sinks = []
        miss = pw_backend.backend().missing_requirements()
        if miss:
            self.live = False
            self.node = None
            self.header_note.set_text("PipeWire tools not found")
            self.header_note.set_visible(True)
            self.device_dd.set_sensitive(False)
            self.follow_btn.set_sensitive(False)
            return
        self.live = True
        b = pw_backend.backend()
        b.update()
        self.sinks = b.sinks
        self.node = pw_backend.node_to_open(self.sinks)
        self.picker.refresh(
            pw_backend.list_playback_entries_from(self.sinks))
        self.picker.select(self.node)
        self.device_dd.set_sensitive(not self.follow_btn.get_active())
        # before the first profile load publishes and binds: both ask
        self._sync_device_state()

    def _select_device(self, name, load=True):
        """Programmatically select a sink; optionally load its
        bound profile. The single door for moving the selection
        from code -- the picker restores on rebuilds, only this
        (and a user pick) moves it."""
        self.node = name
        self.picker.select(name)
        self._reconcile_node()
        if load:
            self._load_profile(
                self.store.binding_for(pw_backend.live_device_key(name))
                or CLEAN_ID)

    def _on_sink_pick(self, node, desc):
        """A user pick from the shared picker (vetoed while
        following: the dropdown is insensitive then, this is the
        second lock on the same door). Runs inside the picker's
        emission, so no model work happens here -- the shell
        reconciles itself at idle."""
        if self.follow_btn.get_active():
            return False
        if pw_backend.is_card_entry(node):
            # switch, remember what to watch for, and veto: the row
            # just chosen is about to stop existing
            self._pending_out = pw_backend.switch_to_port(
                node, self.picker.core.sinks)
            return False
        self.node = node
        self._reconcile_node()
        self._load_profile(
            self.store.binding_for(pw_backend.live_device_key(node))
            or CLEAN_ID)

    def _on_follow_toggled(self, *_):
        """Follow-default toggled; snap to the current default when turned on."""
        follow = self.follow_btn.get_active()
        self.device_dd.set_sensitive(not follow)
        if follow and self.live:
            self._maybe_follow(self._pw.default_sink)

    def _on_pw_state(self, st):
        """Heartbeat refresh: keep the device model current and, with follow
        on and no measure window open, chase the default sink. One poll in
        the backend feeds this instead of a per-window timer."""
        self.sinks = st.sinks
        rows = pw_backend.list_playback_entries_from(st.sinks)
        self.picker.refresh(rows)
        hit = pw_backend.find_port_entry(rows,
                                         getattr(self, "_pending_out",
                                                 None))
        if hit is not None:
            self._pending_out = None
            self.picker.select(hit["node"], hit["desc"])
            self._on_sink_pick(hit["node"], hit["desc"])
        self._hook_banner(getattr(st, "hook", (None, None)))
        self._maybe_follow(st.default_sink)
        self._reconcile_node()
        self._follow_device()
        # the meter heartbeat: a tap that died with its pipe
        # (node.dont-reconnect) re-arms on the next poll even
        # when nothing else changed -- a profile fork can die
        # and be reborn between two polls, invisibly to the
        # gone machinery
        self._update_meter()
        return False

    def _follow_device(self):
        """A hole change is a DEVICE change, so the window rebinds.

        Nothing reloads a profile when a headset goes from Headphones
        to Handsfree: the node keeps its name, and the one place that
        reads a device's channels is a profile load. The window went on
        holding what it was opened with -- one tab and one meter row
        after a switch to Handsfree, and after switching back the right
        channel had no tab to carry its correction.

        Re-reading the width alone would be worse than doing nothing:
        the tabs would follow while current_pid stayed put, and the
        next save would bind the Headphones profile to the Handsfree
        device. What the hole change means is that this is another
        device, so the answer is the one a device change already has --
        ask the binding what belongs here and load that.

        The heartbeat already hears the switch: a route's `active` flag
        is part of the population signature. It simply had nothing to
        do with it.
        """
        if not (self.live and self.node):
            return
        key = self._dev()
        if key == self._dev_seen:
            return
        if self._dev_seen is None:        # first beat: adopt, do not reload
            self._dev_seen = key
            return
        self._load_profile(self.store.binding_for(key) or CLEAN_ID)

    def _dev(self):
        """THE KEY EVERYTHING IS STORED AND PUBLISHED UNDER: the node
        and the hole in use.

        self.node stays the node's real name, because a tap and a
        set_param address a NODE. What a binding, a pairing and the
        metadata address is a DEVICE, and a headset in Handsfree is
        not the device it was in Headphones even though the name has
        not moved.

        Read off the heartbeat's own listing, which carries each
        sink's ports already -- going to the server again would be a
        subprocess on the main loop for a fact this window holds.
        """
        if not self.node:
            return self.node
        return pw_backend.live_device_key(self.node)

    def _maybe_follow(self, default):
        """Following works even while a measurement window is
        open (field verdict). Playback and measurement are not
        coupled: finalize binds by the measure window's OWN sink
        node, so the main window moving with the system default
        cannot corrupt the result. The old freeze bought no
        correctness and set a trap instead -- following resumed
        only on the NEXT default change, so after closing the
        measurement the app could sit on yesterday's sink until
        the default was toggled again by hand.

        Any default is followed, one that is no device included: the
        header names where the sound goes, and the window then has
        nothing to correct and says so (_sync_device_state)."""
        if (self.follow_btn.get_active() and default
                and default != self.node):
            self._select_device(default, load=True)

    def _reconcile_node(self):
        """The panel belongs to its node: alive or Unavailable.
        The pinned selection survives the node's death -- the
        panel is the profile's home, and edits keep landing in
        the metadata under the node's name; the WP hook delivers
        them on reconnect. Only the meters stop: a capture on a
        vanished node is a tap on a removed pipe."""
        alive = bool(self.node) and any(
            s["name"] == self.node for s in self.sinks)
        self._set_node_gone(bool(self.node) and not alive)
        self._sync_device_state()

    def _set_node_gone(self, gone):
        if gone == self._node_gone:
            return
        self._node_gone = gone
        self.gone_banner.set_revealed(gone)
        self._update_meter()

    def _sync_device_state(self):
        """Whether the output in view is a device, and the window
        saying so.

        The header shows what is selected, the default when the pin is
        pressed, whatever it is. When that is no device
        (pw_backend.is_final_node) -- a filter-chain, a loopback, a null
        sink -- there is nothing to correct on it: the device card goes
        insensitive, a banner says why, and the window publishes and
        binds nothing under its key (_apply_now, _bind). The taste, the
        preamp and Bypass stay: they are the listener's, for every
        device.

        Read off the heartbeat's listing. A node that has left it keeps
        what it was last seen as, as the panel survives a gone node
        (_reconcile_node). A node never seen is not corrected until it
        shows, and the banner waits for it too: it says only what the
        listing said."""
        for s in self.sinks or []:
            self._seen_final[s["name"]] = bool(s.get("final"))
        self.device_card.set_sensitive(self._is_device())
        self.not_device_banner.set_revealed(
            bool(self.node) and self._seen_final.get(self.node) is False)

    def _is_device(self):
        """Whether the node in view is a device (_sync_device_state)."""
        return bool(self.node) and self._seen_final.get(self.node, False)

    def _bind(self, pid):
        """THE WINDOW'S ONE BINDING WRITE: `pid` to the device in view.
        A node that is no device gets none: only a device is corrected,
        and a binding for anything else would wait in bindings.json for
        nothing -- an undo walking back to another profile included."""
        if self._is_device():
            self.store.set_binding(self._dev(), pid)

    # ---- slots / working profile body -------------------------------------
    def _slot(self, ch):
        """The slot dict for a channel key."""
        return self.slots.setdefault(ch, _new_slot())

    def _slot_to_dict(self, ch):
        """Serialize a slot into the plain profile-body form: a 0 dB
        balance is no balance, and is left out (ProfileStore._sane_slot)."""
        s = self.slots.get(ch) or _new_slot()
        out = {"bands": [bnd.to_dict() for bnd in s["bands"]]}
        bal = round(float(s.get("balance") or 0.0), 2)
        if bal:
            out["balance"] = bal
        return out

    def _load_floor(self):
        """The floor is the profile's: whatever puts another profile in
        view, a load or an undo, takes that profile's floor. The editor
        writes its own floor into the profile on every save, so a floor
        left over from the previous profile would be saved into this
        one."""
        p = self.store.get(self.current_pid)
        self.floor_off = bool(p.get("floor_off"))
        self.floor_hz = p.get("floor_hz")
        self._sync_floor_btn()

    def _sync_floor_btn(self):
        """Speaker protection, the architect's manual decree:
        the floor button ALWAYS shows (the old visibility rule
        -- button only when a floor already stands -- made the
        organ unreachable on a fresh profile), and the floor
        answers only to the hand. No zone in the tooltip, no
        zone anywhere near this organ: the zone is a fit
        organ, not a protection source."""
        p = self.store.get(self.current_pid) or {}
        lo = eq.floor_hz_effective(p)
        on = lo is not None and not p.get("floor_off")
        self.floor_btn.set_visible(True)
        self._floor_sync = True
        try:
            self.floor_btn.set_active(on)
        finally:
            self._floor_sync = False
        self.floor_btn.set_tooltip_text(
            "Speaker protection floor: LR8 highpass, 4 biquads "
            "per channel, outside the band budget. The "
            "frequency is the hand's -- drag the handle under "
            "the graph until the distortion is gone")
        self.view.set_protection(
            lo, visible=on, on_change=self._on_protect_edges)

    def _fork_for_floor(self):
        """The floor is a correction, and a correction changes a
        profile of the user's own: on Default or a built-in profile
        the floor makes the same copy a band edit makes and leaves the
        original as it was. The copy is a step of the timeline, so
        undo takes it back; the save that pushes the step carries the
        mark that the copy was born here, and marking the edit dirty
        lets a switch to another profile land that save first."""
        if self._ensure_editable():
            self._dev_dirty = True
            self._schedule_save()

    def _on_floor_toggled(self, btn):
        if self._loading or getattr(self, "_floor_sync", False):
            return
        self._fork_for_floor()
        p = self.store.get(self.current_pid)
        if not p:
            return
        if btn.get_active():
            p.pop("floor_off", None)
            if p.get("floor_hz") is None:
                # first engagement on this profile: seed the
                # handle somewhere grabbable, nothing more
                p["floor_hz"] = eq.FLOOR_SEED_HZ
            self.floor_hz = p.get("floor_hz")
        else:
            p["floor_off"] = True
        self.floor_off = bool(p.get("floor_off"))
        self._save_profile(p)
        self._load_slot(self.cur_ch)
        # the architect's field catch: _load_slot runs its
        # headroom pass INSIDE the loading gate, which mutes
        # _land_safe -- so Auto never re-landed after the
        # toggle until the automation was jiggled by hand.
        # Re-run outside the gate, before the publish.
        self._update_headroom()
        self._canvas_refresh()
        self._apply_now()
        self._sync_floor_btn()

    def _on_protect_edges(self, lo, final):
        """The strip's drags land here, every move of them.
        No zone, no snap: the handle is the law, the frequency
        lands verbatim. Intermediate moves republish the graph
        so the sweep is HEARD; only the final one touches the
        disk."""
        self._fork_for_floor()
        p = self.store.get(self.current_pid)
        if not p:
            return
        p["floor_hz"] = float(lo)
        self.floor_hz = p.get("floor_hz")
        if final:
            self._save_profile(p)
        # ONLY THE FLOOR MOVED. _load_slot rebuilds the band table --
        # GTK widgets, one row per band -- and the floor changes no
        # bands at all; the clip estimate walks every chain. Doing
        # either per motion event is why the HANDLE ITSELF lagged the
        # mouse: the redraw it asks for only happens once the handler
        # returns, and the handler was rebuilding the editor first.
        #
        # A drag needs three things and no more: the floor's own
        # stages, so the strip and the curve show where it stands; the
        # curves; and the sound.
        if final:
            self._load_slot(self.cur_ch)
            self._update_headroom()   # outside the loading gate
        else:
            self.view.set_floor(eq.floor_bands(p))
            # EVERYTHING THE FLOOR CHANGES MOVES WITH IT. Cutting
            # higher is done to buy volume back, and every reading of
            # that was waiting for the hand to let go: the shading on
            # the level strip, the red stretch of the curve, the cubes
            # and the line. The volume fader beside it renames the
            # curve the instant it crosses -- this one should too.
            #
            # The correction's curve is computed once here and handed
            # to both readings, since it is the same curve and the
            # only part of this that the floor moved.
            # WITH THE PREAMP THAT WILL BE APPLIED, not the one still
            # showing. Auto follows the chain's own peak, so cutting
            # the floor lower lets it off its leash and everything
            # gets louder again -- and Auto only recomputes when the
            # hand lets go. So the sweep promised a clear zone and the
            # release took it back: he watched the red leave the strip
            # and return the moment he let go.
            #
            # That is not an oscillation to be tamed. Every floor
            # position has exactly ONE answer; the preview was simply
            # showing a different one. Costing half a millisecond a
            # channel, the honest answer is affordable per motion, and
            # what he sweeps past is now what he gets.
            got = self._loss_prepared()
            adj = None
            if got:
                pre = self.preamp
                if self.preamp_auto:
                    t = self._auto_preamp_db()
                    pre = -t if t else 0.0
                with np.errstate(all="ignore"):
                    adj = self._delivered_db(got[0], preamp=pre)
            loss = self._loss_at(self._loss_vol, adj)
            self.view.set_loss(loss)
            self.view.set_headroom(*self._headroom_cubes(loss))
            self.view.set_advice(self._loss_advice(loss))
            # THE SAME adj FOR BOTH. The cubes were reading the
            # preamp that will land while the shading was still
            # reading the one on screen: one picture, two answers.
            self.level_strip.set_state(self._loss_vol,
                                       self._unsafe_from(adj),
                                       self._unknown_from())
        # THE SWEEP IS HEARD ON EVERY MOVE; THE CANVAS IS NOT REBUILT.
        # A rebuild throws away everything the loss reading precomputed
        # and works it out again -- a sixth of a second -- so doing it
        # per motion event gave this handle the same porridge the level
        # fader had. The graph still republishes each move, because the
        # point of sweeping the floor is to HEAR it.
        if final:
            self._canvas_refresh()
        else:
            ov = self._overlay_curve()
            if ov is not None:
                f, meas, spread, band = ov
                self.view.set_curves(f, meas, spread, band)
                self.view.set_target(self._lawful_target(f, meas))
        # THE SOUND FOLLOWS THE HAND AS THE PICTURE DOES. Every move
        # is a wish, and the audio backend writes the newest in its
        # turn (WRITE_PACE_S). The window used to pace this itself, at
        # most once per 120 ms, so the last place the hand stopped at
        # could go unheard until the release.
        self._apply_now()
        if final:
            self._sync_floor_btn()

    def _working_body(self):
        """Assemble the full profile body from the current editor
        state. editor_body() reattaches the stored v3 blocks (the
        editor edits sound, not the canvas) and marks a measured fit
        whose sound diverged as edited."""
        p = self.store.get(self.current_pid)
        body = {"id": self.current_pid,
                "name": (p or {}).get("name", self.current_pid),
                # the effective value rides along for the WIRE; the store
                # does not keep it and the mode is not a profile fact
                "preamp": float(self.preamp),
                "channels": {}}
        # the view is keyed by the SINK: fold each tab onto the profile
        # channel it feeds, drop the routes the profile does not reach
        # (those belong to the binding), and keep only slots with
        # something in them, so a card's channel list cannot settle into
        # a profile that never measured it
        prof = eq.profile_slots(
            {k: self._slot_to_dict(k) for k in self.ch_keys},
            getattr(self, "ch_map", None))
        # A DECLARED channel survives even while it is empty. A pair
        # made by hand says "this profile has this side, played here",
        # and dropping it for having no bands yet would erase the
        # declaration on the very next save -- which is how the
        # profile could never be born.
        declared = set(self.ch_map.get(k) or k for k in self.ch_keys) \
            if getattr(self, "ch_map", None) else set(self.ch_keys)
        full = {k: d for k, d in prof.items()
                if (d or {}).get("bands") or (d or {}).get("balance")
                or k in declared}
        order = eq.keep_channel_order(
            full, (p or {}).get("ch_keys")
            or list(((p or {}).get("channels") or {})))
        body["channels"] = {k: full[k] for k in order}
        body["ch_keys"] = order
        if self.floor_off:
            body["floor_off"] = True
        if self.floor_hz is not None:
            body["floor_hz"] = float(self.floor_hz)
        return editor_body(body, p)

    def _load_slot(self, ch):
        """Show one channel slot in the editor (preamp, table, graph, title)."""
        prev = self._loading
        self._loading = True
        try:
            self.cur_ch = ch
            # the tab row follows the viewed channel, and it is not
            # decoration: the x acts on cur_ch, so a highlight that
            # disagrees with it removes a tab the person did not point
            # at. _loading is on here, so the toggle does not bounce
            # back through _make_chan_cb.
            if getattr(self, "tabs", None) is not None:
                self.tabs.select(ch)
            slot = self._slot(ch)
            self.bands = slot["bands"]               # alias: edits mutate the slot
            self._put_preamp(self.preamp)
            prof = self.store.get(self.current_pid) or {}
            self.view.export_parts = (prof.get("name") or "", ch)
            self.view.set_bands([b.to_dict() for b in self.bands])
            self.view.set_balance(slot.get("balance", 0.0))
            self.view.set_floor(eq.floor_bands(
                self.store.get(self.current_pid)))
            self.view.set_zone(eq.fit_zone(
                self.store.get(self.current_pid)))
            self.view.set_preamp(self.preamp)
            self._sync_view_curves()
            self._update_headroom()
            # what the x would remove has just changed
            self._dress_pair_controls()
        finally:
            self._loading = prev

    # ---- channel selector --------------------------------------------------
    def _clear_box(self, box):
        """Remove every child of a container widget."""
        child = box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            box.remove(child)
            child = nxt

    def _build_channel_bar(self):
        """Rebuild the channel tab bar: one tab per channel the output
        has, FL | FR | ... -- there is no second mode to switch to, so
        the row carries the tabs and nothing else."""
        self._build_pair_controls()
        show_meters = pw_backend.backend().meter_available()
        if getattr(self, "tabs", None) is None:
            self.tabs = chantabs.ChannelTabs(self.channel_bar,
                                             self._on_tab_pick)
        self._dress_tabs()
        self._dress_pair_controls()
        # SHOWN EVEN FOR ONE CHANNEL. Hiding the row took the x and
        # the + away with it, and on a one-channel sink -- a
        # Bluetooth headset in Handsfree -- those are the only way
        # to point the tab at a different channel of the profile.
        # The resolver picks the first one; a hand had no way to
        # disagree.
        self.channel_row.set_visible(bool(self.sink_keys))
        self._rebuild_meter_rows(show_meters)

    def _rebuild_meter_rows(self, show):
        """Per-channel post-composition levels with clip lamps, in
        the closing card next to the preamp -- they belong to the
        SUM of the layers, not to one, and they must survive the
        cards folding."""
        self._clear_box(self.meters_grid)
        self._meter_areas = {}
        self._meter_lamps = {}
        self._meters_row.set_visible(show and bool(self.sink_keys))
        for i, k in enumerate(self.sink_keys):
            lbl = Gtk.Label(label=k, xalign=0.0)
            lbl.add_css_class("dim-label")
            lbl.add_css_class("caption")
            self.meters_grid.attach(lbl, 0, i, 1, 1)
            area = Gtk.DrawingArea()
            area.update_property(
                [Gtk.AccessibleProperty.LABEL],
                ["Output level, %s" % k])
            area.set_hexpand(True)
            area.set_content_height(12)
            area.set_valign(Gtk.Align.CENTER)
            area.set_draw_func(self._draw_level_bar, i)
            self.meters_grid.attach(area, 1, i, 1, 1)
            lamp = Gtk.Image.new_from_icon_name(
                "dialog-warning-symbolic")
            lamp.add_css_class("error")
            lamp.set_visible(False)
            self.meters_grid.attach(lamp, 2, i, 1, 1)
            self._meter_areas[i] = area
            self._meter_lamps[i] = lamp

    def _draw_level_bar(self, _area, cr, w, h, i):
        """Post-EQ level, -24..+3 dB, horizontal: blue below the
        0 dBFS line, red above it -- the old tab meters' palette,
        moved to the closing card."""
        LO, HI = -24.0, 3.0
        st = self._meter_state

        def x_of(v):
            return (min(max(v, LO), HI) - LO) / (HI - LO) * w
        zero = x_of(0.0)
        cr.set_source_rgba(0.5, 0.5, 0.5, 0.28)
        cr.rectangle(0, 0, w, h)
        cr.fill()
        db = st[i][0] if st and i < len(st) else LO
        if db > LO:
            xr = x_of(db)
            cr.set_source_rgba(0.22, 0.52, 0.90, 1.0)
            cr.rectangle(0, 0, min(xr, zero), h)
            cr.fill()
            if db > 0.0:
                cr.set_source_rgba(0.87, 0.19, 0.19, 1.0)
                cr.rectangle(zero, 0, xr - zero, h)
                cr.fill()
        cr.set_source_rgba(1, 1, 1, 0.55)
        cr.rectangle(zero - 0.5, 0, 1, h)
        cr.fill()

    def _on_tab_pick(self, key):
        """A hand chose a tab: a view change only, nothing to re-apply."""
        if not self._loading:
            self._load_slot(key)

    # ---- profile load / edit ----------------------------------------------
    def _display_name(self, p):
        """Profile name for display ('Default (no EQ)' for Clean)."""
        if p["id"] == CLEAN_ID:
            return "Default (no EQ)"
        return p.get("name", p["id"])

    def _editable(self, pid):
        """True when the profile may be edited in place (a user profile)."""
        p = self.store.profiles.get(pid)
        return bool(p and not p.get("builtin") and pid != CLEAN_ID)

    def _flush_pending_save(self):
        """A debounced edit lands BEFORE the editor leaves its
        profile: the timer used to survive a switch and fire
        against whatever state came next -- the pending debt
        belongs to the profile that incurred it."""
        if self._save_source:
            GLib.source_remove(self._save_source)
            self._save_source = 0
            if self._dev_dirty:
                self._save_now()

    def _load_profile(self, pid, apply=True, born=False,
                      edit=False):
        """Load profile `pid` into the editor and bind it to the device.
        With apply=True also publish the device's value (_apply_now).
        """
        self._flush_pending_save()
        self._loading = True
        try:
            self.current_pid = pid
            p = self.store.get(pid)
            self._load_floor()

            # off the heartbeat's snapshot, not a fresh pw-dump: this
            # runs on every profile load, and a subprocess on the main
            # loop is what this app already paid for once
            dev = []
            if self.live and self.node:
                dev = next((list(s.get("channels") or [])
                            for s in (self.sinks or [])
                            if s.get("name") == self.node), [])
            pch = list(p.get("ch_keys") or list((p.get("channels") or {}).keys()))
            self.sink_keys = dev or pch or ["FL", "FR"]
            # what this load was made FOR: the heartbeat compares
            # against it and rebinds when the hole moves
            self._dev_seen = self._dev()
            self._sync_map(widen=False)

            # the ride belongs to the app, not to the earphone: mode and
            # manual value come from the ui state, and Auto is computed
            self.preamp_auto = bool(self._ui_state.get("preamp_auto", True))
            self.preamp = (0.0 if self.preamp_auto
                           else float(self._ui_state.get("preamp", 0.0) or 0))
            self._clamped_note = None
            self._auto_syncing = True
            try:
                self.auto_button.set_active(self.preamp_auto)
            finally:
                self._auto_syncing = False
            self.slots = {}
            pchan = p.get("channels") or {}
            for k in self.ch_keys:
                # the tab wears a SINK name; what fills it is the profile
                # channel it feeds from, and a tab the map does not answer
                # for carries its own name into the profile
                tgt = (self.ch_map.get(k) if self.ch_map else k) or k
                self.slots[k] = _slot_from(pchan.get(tgt))

            self.cur_ch = (self.cur_ch if self.cur_ch in self.slots
                           else next(iter(self.slots), ""))
            self.profile_button.set_label(self._display_name(p))
            self._build_channel_bar()
            self._load_slot(self.cur_ch)
            self._bind(pid)
        finally:
            self._loading = False
        # land the composed Safe under Auto: a profile saved before
        # Auto existed (or whose cache went stale while nobody was
        # editing) carries a preamp the current chain never
        # blessed; in manual this only refreshes the readout
        self._update_headroom()
        # remember built-ins you select, so they stay in the default picker list
        if pid != CLEAN_ID and self.store.get(pid).get("builtin") \
                and pid not in self.favorites:
            self.favorites.add(pid)
            _save_favorites(self.favorites)
        # The timeline survives profile switches: the first load
        # seeds it; a later switch adds a SILENT selection baseline
        # that undo/redo walk through without counting it a step --
        # it exists so an edit made here has a pre-state to revert
        # to, since device snapshots carry one profile, not all.
        if not self._hist:
            self._hist = [self._snapshot()]
            self._hidx = 0
        elif not self._restoring:
            # A freshly created profile (clone, import) is a real
            # step: undo deletes it into the graveyard. A plain
            # switch is a selection baseline -- pushed at the tip,
            # but DEFERRED when we stand mid-history, so a mere
            # selection cannot destroy the redo branch; the next
            # real edit materializes it (and truncates rightfully).
            if born:
                self._push_history(born=pid)
            elif edit:
                # a re-fit arrives through the load door, but it
                # is an EDIT: the reloaded bands must count as a
                # real step, or the arrows stay dark -- the undo
                # law says selections never light them, and the
                # dedup (content without marks) refuses a second
                # push that would upgrade the baseline
                self._push_history()
            elif self._hidx < len(self._hist) - 1:
                self._pending_sel = self._snapshot()
            else:
                self._push_history(sel=True)
        self._update_undo_buttons()
        if apply:
            self._apply_now()
        self._canvas_refresh()

    def _ensure_editable(self):
        """If the current profile is read-only (built-in / Clean), fork it to a
        new user profile so edits have somewhere to live. True when it
        forked."""
        if self._editable(self.current_pid):
            return False
        body = self._working_body()
        src = self.store.get(self.current_pid)
        if self.current_pid == CLEAN_ID:
            body["name"] = self._unique_name("Custom EQ")
        else:
            body["name"] = self._unique_name(src.get("name", "Custom") + " (custom)")
        body.pop("id", None)               # let save_user mint a fresh id
        pid = self.store.save_user(body)
        self.favorites.add(pid)
        _save_favorites(self.favorites)
        # the fork is a BIRTH, and undo buries a birth -- but the entry
        # that carries the mark is the one this edit is about to push,
        # so the mark waits for it here. Without this every touch of a
        # built-in left a profile that no undo could take back.
        self._born_pending = pid
        self.current_pid = pid
        self._bind(pid)
        self.profile_button.set_label(self._display_name(self.store.get(pid)))
        return True

    def _on_edit(self, step=True):
        """Any edit: redraw, publish, debounce the save. An edit of the
        bands forks a built-in first, in its caller (_ensure_editable);
        a turn of the preamp does not -- the ride is the listener's,
        and a copy of the profile would hold nothing the turn changed.

        The publish used to ride the debounced save, so an edit was
        heard only after 200 ms of stillness: a slow drag of a band
        stayed silent until the hand stopped, and one click of an
        arrow came 200 ms late. The door paces the writes now
        (WRITE_PACE_S); the save keeps the disk and the timeline.

        step=False is a live report of a drag: heard and saved, with
        no undo step of its own (_on_view_changed)."""
        if self._loading:
            return
        # the edit may have just given the profile its first channel, so
        # the map is answered again BEFORE the siblings are handed the
        # slot -- that is what makes one channel spread as it is typed
        self._sync_map()
        self._mirror_siblings()
        self._dev_dirty = True
        self.view.graph.queue_draw()
        # any edit starts a new measurement era: peak, percentages and
        # the latch all belonged to the old chain
        self._sess_peak = None
        self._sess_samples = 0
        for b in self._bal:
            b.reset_session()
        self._update_headroom()
        self._apply_now()
        self._schedule_save(step)

    def _build_pair_controls(self):
        """Add and remove, at the end of the tab row. Built once and
        kept: _clear_box only empties the tab strip beside them."""
        if getattr(self, "_pair_add", None) is not None:
            return
        rm = Gtk.Button(icon_name="window-close-symbolic",
                        valign=Gtk.Align.CENTER)
        rm.add_css_class("flat")
        rm.connect("clicked", lambda *_: self._del_pair())
        # a new tab, with the icon GNOME's Text Editor gives its New
        # Tab button: the + of the card is the band table's
        add = Gtk.MenuButton(icon_name="tab-new-symbolic",
                             valign=Gtk.Align.CENTER)
        add.add_css_class("flat")
        box = Gtk.Box(spacing=6, hexpand=True, valign=Gtk.Align.CENTER,
                      halign=Gtk.Align.END)
        box.append(rm)
        box.append(add)
        self.channel_row.append(box)
        self._pair_add, self._pair_del = add, rm

    def _profile_channels(self):
        """The profile's own channels, in its order, plus anything the
        tabs already fold to -- the second half because the store lags
        the editor by one debounce."""
        p = self.store.get(self.current_pid) or {}
        out = list(p.get("ch_keys") or list((p.get("channels") or {})))
        cmap = getattr(self, "ch_map", None) or {}
        for k in self.ch_keys:
            t = cmap.get(k) or k
            if t not in out:
                out.append(t)
        return out

    def _fill_tab(self, k):
        """Give a newly paired tab its bands: the slot of a tab already
        fed by the same profile channel (the SAME object, so the two
        stay one correction), or a fresh read of that channel."""
        cmap = getattr(self, "ch_map", None) or {}
        tgt = cmap.get(k) or k
        for other in list(self.slots):
            if other != k and (cmap.get(other) or other) == tgt:
                self.slots[k] = self.slots[other]
                return
        p = self.store.get(self.current_pid) or {}
        self.slots[k] = _slot_from((p.get("channels") or {}).get(tgt))

    def _declare_channel(self, key):
        """The profile gains a side, empty.

        A pair says "this profile has this channel, played there", so
        adding one for a channel the profile does not have yet has to
        create it -- otherwise the pin names a channel the resolver
        cannot honour and no tab appears. Empty is a legitimate state:
        a side measured flat still carries the tail, and the band table
        is where it stops being empty."""
        self._ensure_editable()
        p = self.store.get(self.current_pid) or {}
        keys = list(p.get("ch_keys") or list((p.get("channels") or {})))
        if key in keys:
            return
        chans = dict(p.get("channels") or {})
        chans.setdefault(key, {"bands": []})
        body = dict(p)
        body["channels"] = chans
        body["ch_keys"] = keys + [key]
        self._save_profile(body)

    def _add_pair(self, value):
        """Pair a sink channel with a profile channel by hand."""
        prof, _, sink = (value or "").partition("|")
        if not (prof and sink and self.node):
            return
        self._declare_channel(prof)
        self.store.pin_channel(self._dev(), sink, prof)
        self._sync_map()
        if sink in self.ch_keys:
            # the pair is new or has changed hands, so the tab reads its
            # channel again -- and it is safe here because the reload
            # right after re-aliases self.bands onto the new slot
            self._fill_tab(sink)
            self._tab_src[sink] = prof
            self._load_slot(sink)
        self._apply_now()

    def _del_pair(self):
        """Unpair the tab in view: it disappears and the sink channel
        plays dry. Deliberate, so it is PINNED -- the resolver must not
        hand the pair back on the next reconcile. Add EQ sink is the way
        back."""
        ch = self.cur_ch
        if not (ch and self.node):
            return
        self.slots.pop(ch, None)
        getattr(self, "_tab_src", {}).pop(ch, None)
        self.store.pin_channel(self._dev(), ch, None)
        self._sync_map()
        self._load_slot(self.cur_ch)
        self._apply_now()

    def _dress_pair_controls(self):
        """What can be paired with what.

        The first level is the profile's own channels FOLLOWED BY the
        rest of the target vocabulary, because a profile with no
        channels has to be able to gain its first one. Without that the
        window was a dead end: No EQ pairs nothing, so it shows no tab,
        so there is nowhere to type a band, so no channel is ever born
        -- and the menu that was supposed to be the way in listed only
        channels that already existed."""
        add = getattr(self, "_pair_add", None)
        if add is None:
            return
        free = [k for k in self.sink_keys if k not in self.ch_keys]
        have = self._profile_channels()
        rest = [t for t in eq.TARGETS if t not in have]
        menu = Gio.Menu()
        for prof in have + rest:
            sub = Gio.Menu()
            for sink in free:
                item = Gio.MenuItem.new(sink, None)
                item.set_action_and_target_value(
                    "win.pair-add", GLib.Variant("s",
                                                 "%s|%s" % (prof, sink)))
                sub.append_item(item)
            menu.append_submenu(prof, sub)
        add.set_menu_model(menu if free else None)
        add.set_sensitive(bool(free))
        add.set_tooltip_text(
            "Add EQ sink: play a profile channel on an output channel"
            if free else "Every output channel already has a tab")
        rm = self._pair_del
        # THE LAST TAB GOES LIKE ANY OTHER. It used to stay, on the
        # doctrine that a profile feeding nothing is what No EQ is
        # for -- which does not survive the question his field asked:
        # eight channels of an M62 may hang with no correction and
        # nobody calls it wrong, so the single channel of a headset is
        # not a special case. Nothing is destroyed either way; the
        # bands stay in the profile's channel and only the pairing is
        # undone.
        rm.set_sensitive(bool(self.cur_ch))
        rm.set_tooltip_text(
            "Remove the %s tab: that output channel plays dry"
            % self.cur_ch)

    def _dress_tabs(self):
        """Redraw the row: one tab per SINK channel, with the profile
        channel that feeds it in small type when the two names differ.
        Which name leads is not a setting -- the KEY leads, and this
        window's keys are sink channels because it edits what an OUTPUT
        plays. The measurement window's keys are targets, so the same
        widget reads the other way round there without a branch."""
        if getattr(self, "tabs", None) is None:
            return
        cmap = getattr(self, "ch_map", None) or {}
        got = self.tabs.rebuild(list(self.ch_keys),
                                {k: cmap.get(k) for k in self.ch_keys},
                                self.cur_ch)
        if got is not None and got != self.cur_ch:
            self.cur_ch = got

    def _sync_map(self, widen=True):
        """Recompute which profile channel feeds each tab.

        The answer depends on how many channels the profile HAS -- one
        spreads over the whole sink, two or more match by name -- so it
        goes stale the moment that set changes, and it changes more
        often than a profile switch. The first band typed under No EQ
        forks a brand-new ONE-channel profile; undo lands on another
        profile entirely; a tab that gains its first band adds a
        channel. Deciding this once at load was the bug behind every
        symptom in this area: an edit that did not spread, a headroom
        row quoting a stale sibling, and a save that folded the tabs
        through names belonging to the profile before this one.

        The channel list is the STORED profile's, widened by whatever
        the tabs already fold to, since the store lags the editor by
        one debounce. `widen` is off where the tabs are about to be
        replaced wholesale -- a load or an undo -- and still hold the
        previous profile's bands.
        """
        if not (self.live and self.node):
            self.ch_map = {}
            self.ch_keys = list(self.sink_keys)
            return
        p = self.store.get(self.current_pid) or {}
        pch = list(p.get("ch_keys") or list((p.get("channels") or {})))
        cmap = getattr(self, "ch_map", None) or {}
        for k in (list(self.ch_keys) if widen else []):
            t = cmap.get(k) or k
            # read, never create: _slot() is a setdefault, and asking it
            # about a tab that was just unpaired put an empty slot back
            # where the delete had removed one -- which then looked like
            # a slot worth keeping when the pair came back
            s = self.slots.get(k) or {}
            if (s.get("bands") or s.get("balance")) and t not in pch:
                pch.append(t)
        was = getattr(self, "ch_map", None)
        self.ch_map = self.store.reconcile_map(self._dev(), pch,
                                               self.sink_keys)
        tabs = eq.paired_tabs(self.ch_map, self.sink_keys)
        srcs = getattr(self, "_tab_src", None)
        if srcs is None:
            srcs = self._tab_src = {}
        # never the tab in view: self.bands is an ALIAS of its band
        # list, and swapping the slot under it would send the next
        # keystroke into an orphan. The two callers that re-pair the
        # viewed tab refill it themselves and reload it after.
        for k in eq.tabs_needing_fill(tabs, self.slots, srcs,
                                      self.ch_map):
            if k != self.cur_ch:
                self._fill_tab(k)
        self._tab_src = {k: (self.ch_map.get(k) or k) for k in tabs}
        if tabs != self.ch_keys:
            self.ch_keys = tabs
            moved = self.cur_ch not in tabs
            if moved:
                self.cur_ch = tabs[0] if tabs else ""
            held, self._loading = self._loading, True
            try:
                self._build_channel_bar()
            finally:
                self._loading = held
            if moved and not held:
                self._load_slot(self.cur_ch)
        elif self.ch_map != was:
            # the row is built once per profile load, but the map moves
            # under it: the first band typed makes a one-channel profile
            # spread, and nine tabs change what they are playing
            self._dress_tabs()

    def _mirror_siblings(self):
        """Hand the edited slot to every tab fed by the same profile
        channel. They ARE that channel, seen several times -- most often
        because a one-channel profile spreads over the whole sink -- so
        they share one band list and stay identical by construction."""
        src = self._slot(self.cur_ch)
        for k in eq.sibling_tabs(self.cur_ch,
                                 getattr(self, "ch_map", None),
                                 self.ch_keys):
            self.slots[k] = src

    def _schedule_save(self, step=True):
        """(Re)arm the save debounce timer. step: the edit asks for an
        undo step when the timer lands (_save_now); a live report of a
        drag asks for none and leaves a step already asked for due."""
        if step:
            self._step_due = True
        if self._save_source:
            GLib.source_remove(self._save_source)
        self._save_source = GLib.timeout_add(_SAVE_DEBOUNCE_MS, self._save_now)

    def _save_now(self):
        """Land the debounce: persist the device profile when a
        device-side edit is pending, and record ONE history entry when
        an edit since the last landing asked for one (_schedule_save)
        -- the timeline is global, taste edits arrive here through the
        same timer; a drag's live reports ask for none, its end does.
        It publishes nothing: an edit was heard when it was made
        (_on_edit), and the floor's edits by their own handlers."""
        self._save_source = 0
        step, self._step_due = self._step_due, False
        step = step and not self._restoring
        if self._dev_dirty:
            self._dev_dirty = False
            if self._editable(self.current_pid):
                self._save_profile(self._working_body())
            if step:
                self._push_history(born=self._born_pending)
                self._born_pending = None
            self._canvas_refresh()
        elif step:
            self._push_history(born=self._born_pending)
            self._born_pending = None
        return GLib.SOURCE_REMOVE

    def _land_save(self):
        """Land the save now, its undo step with it, instead of when the
        timer would."""
        if self._save_source:
            GLib.source_remove(self._save_source)
            self._save_source = 0
        self._save_now()

    def _apply_now(self):
        """Publish the device's live state to the per-device-eq metadata:
        its correction with its preamp, or no correction of its own -- it
        follows the listener then. One write, the device's key: what the
        listener owns, the taste and the preamp ride, goes out in its own
        record (_publish_listener), and Bypass in its own key
        (_publish_bypass), which leaves this value as it is.

        The publish rides the backend authority: the editor's wish
        lands in its desired store and the store pushes the server,
        one door for the whole program. A wish returns at once, so it
        is made right here on the main thread, in the order the window
        makes them; the authority's writer sends the newest. A
        measurement does not hold it back: the hook keeps the measured
        device bare, and plays the newest value it was told when the
        measurement ends. No window gates any code here.

        A node that is no device gets nothing under its key
        (_sync_device_state).
        """
        self._update_meter()
        if not self.live or not self.node or not self._is_device():
            return
        node = self._dev()
        auth = pw_backend.backend()
        self._shared.pop(node, None)    # the window's own write now
        value = self.store.device_value(node, self._listener_layers(),
                                        self._held())
        if value is None:
            auth.clear_graph(node)
        else:
            auth.publish_graph(node, value)

    def _listener_layers(self):
        """(taste, manual): the listener's layers as the window holds
        them, manual None in Auto (profiles.ProfileStore._listener)."""
        return (self.pref_layers.active_bands(),
                None if self.preamp_auto else self.preamp)

    def _held(self):
        """The device in view as the window holds it, for the store's
        answers: {key: (body, slots)}, or {key: None} under Clean. The
        window may be ahead of the store by an edit not saved yet, and
        what it holds is what the device plays. {} when no device is in
        view."""
        if not (self.live and self.node and self._is_device()):
            return {}
        if self.current_pid == CLEAN_ID:
            return {self._dev(): None}
        body = self._working_body()
        return {self._dev(): (body, self._graph_slots(body))}

    def _graph_slots(self, body):
        """One entry per channel the CARD has: the profile channel that
        feeds it, or None. An unpaired channel has no tab, but it is
        still in the graph and still carries the floor and the taste."""
        if getattr(self, "ch_map", None):
            return [self.ch_map.get(k) for k in self.sink_keys]
        return eq.resolve_slots(
            (body.get("ch_keys") or list((body.get("channels") or {}))),
            self.sink_keys)

    # ---- undo / redo -------------------------------------------------------
    def _snapshot(self):
        """Serialize editor state for undo (the viewed channel is left out).

        The bands go in as held, in the profile's order: the table
        hands them back in the order it was given (PeqView.get_bands),
        so a sort of its rows never reads as a change here, and an
        undo must give back the exact body it recorded -- the fit
        stamps a hash of the body it produced, bands in its placement
        order, and the mark that the fit was edited clears only when
        a save hashes the same again."""
        keys = list(self.ch_keys)
        return {"pid": self.current_pid,
                "preamp": float(self.preamp),
                "preamp_auto": bool(self.preamp_auto),
                "ch_keys": list(self.ch_keys),
                "slots": {k: self._slot_to_dict(k) for k in keys},
                "taste": {
                    "active": self.pref_layers.active_id,
                    "layers": [
                        {"id": l["id"], "name": l["name"],
                         "bands": [dict(x) for x in
                                   (l.get("bands") or [])]}
                        for l in self.pref_layers.layers]}}

    def _restore(self, snap):
        """Load an undo snapshot back into the editor. Snapshots
        carry the profile id: restoring one made under another
        profile switches to it without reseeding the timeline."""
        pid = snap.get("pid")
        if pid and pid != self.current_pid:
            if not self.store.has(pid):
                body = self._graveyard.get(pid)
                if body is None:
                    return           # truly gone; the walk skips these
                # undo rolls the deletion back: resurrect the body,
                # then the snapshot state lands on top of it
                self.store.save_user(json.loads(json.dumps(body)))
            self.current_pid = pid
            self.profile_button.set_label(
                self._display_name(self.store.get(pid)))
            if self.live and self.node:
                # rewind the sink binding too, or a restart would
                # resurrect the selection undo just unwound
                self._bind(pid)
            self._load_floor()
            self._sync_map(widen=False)
            self._populate_picker()
        view = self.cur_ch          # keep the user's current tab if still valid
        was = self._listener_state()
        self._loading = True
        try:
            self.preamp = float(snap.get("preamp", 0.0))
            self.preamp_auto = bool(snap.get("preamp_auto", True))
            self._auto_syncing = True
            try:
                self.auto_button.set_active(self.preamp_auto)
            finally:
                self._auto_syncing = False
            # the tab set is NOT the profile's history: pairing a
            # channel changes what plays, not what the profile holds,
            # so undo restores bands and leaves the pairs alone
            self.slots = {}
            for k, sd in snap["slots"].items():
                self.slots[k] = _slot_from(sd)
            for k in self.ch_keys:
                self.slots.setdefault(k, _new_slot())
            self.cur_ch = (view if view in self.ch_keys
                           else (self.ch_keys[0] if self.ch_keys else ""))
            self._build_channel_bar()
            self._load_slot(self.cur_ch)
        finally:
            self._loading = False
        t = snap.get("taste")
        if t is not None:
            self.pref_layers.restore(t.get("layers"),
                                     t.get("active"))
            self._sync_taste_card()
        if self._editable(self.current_pid):
            self._save_profile(self._working_body())
        self._apply_now()
        if self._listener_state() != was:
            self._save_preamp_state()       # the ride, and the listener record
        self._update_headroom()
        self._canvas_refresh()

    def _push_history(self, sel=False, born=None):
        """Append a snapshot, dropping any redo tail (cap
        _HISTORY_CAP). sel=True marks a selection baseline (a state
        between edits, never an undo step of its own); born=pid
        marks a profile birth: undo, leaving that entry, buries the
        profile. A real push first materializes a deferred
        mid-history switch, so the edit's pre-state is on record.
        Dedup compares content without the marks.

        A push that brings no new content -- the state already on
        record, the entry it stands at or a deferred switch -- is no
        step: it enters nothing and drops no redo branch. The branch
        used to go first and the comparison after, so an edit that
        changed nothing, landing after an undo, took the redo away."""
        snap = self._snapshot()
        if sel:
            snap["sel"] = True
        if born:
            snap["born"] = born

        def _bare(d):
            return {k: v for k, v in d.items()
                    if k not in ("sel", "born")}
        pend = self._pending_sel
        known = (pend if pend is not None and not sel
                 else self._hist[self._hidx] if self._hist else None)
        if known is not None and _bare(known) == _bare(snap):
            self._update_undo_buttons()
            return
        if self._hidx < len(self._hist) - 1:        # drop the redo branch
            del self._hist[self._hidx + 1:]
        self._pending_sel = None
        if pend is not None and not sel:
            pend = dict(pend)
            pend["sel"] = True
            if _bare(self._hist[self._hidx]) != _bare(pend):
                self._hist.append(pend)
                self._hidx = len(self._hist) - 1
        if not self._hist or _bare(self._hist[self._hidx]) \
                != _bare(snap):
            self._hist.append(snap)
            self._hidx = len(self._hist) - 1
            if len(self._hist) > _HISTORY_CAP:
                self._hist.pop(0)
                self._hidx -= 1
        self._update_undo_buttons()

    def _snap_alive(self, snap):
        pid = snap.get("pid")
        return (not pid or self.store.has(pid)
                or pid in self._graveyard)

    def _undo(self, *_):
        """ONE step back: restore the previous live entry, sel or
        not -- undoing an edit lands its pre-state and STAYS on
        that profile; only dead entries are skipped. A deferred
        switch is abandoned: undo navigates the recorded branch.

        An edit whose step still waits on the save timer lands first,
        so Ctrl+Z pressed within 200 ms of it takes it back. Undo used
        to go back past it to the step before, and the timer then
        found the restored state on record: the edit was gone, and
        Redo did not bring it back."""
        self._land_save()
        if self._hidx <= 0:
            return
        self._pending_sel = None
        self._restoring = True
        try:
            while self._hidx > 0:
                leaving = self._hist[self._hidx]
                bpid = leaving.get("born")
                if bpid and self.store.has(bpid):
                    # undoing a birth: bury it (redo resurrects)
                    self._graveyard[bpid] = json.loads(
                        json.dumps(self.store.get(bpid)))
                    self._publish_unbound(self.store.delete_user(bpid))
                    self.favorites.discard(bpid)
                    _save_favorites(self.favorites)
                    self._populate_picker()
                self._hidx -= 1
                snap = self._hist[self._hidx]
                if not self._snap_alive(snap):
                    continue
                self._restore(snap)
                break
        finally:
            self._restoring = False
        self._update_undo_buttons()

    def _redo(self, *_):
        """ONE step forward, skipping only dead entries. A waiting step
        lands first: an edit made after an undo drops the redo branch
        at once, as it does when the timer lands it."""
        self._land_save()
        if self._hidx >= len(self._hist) - 1:
            return
        self._pending_sel = None
        self._restoring = True
        try:
            while self._hidx < len(self._hist) - 1:
                self._hidx += 1
                snap = self._hist[self._hidx]
                if not self._snap_alive(snap):
                    continue
                self._restore(snap)
                break
        finally:
            self._restoring = False
        self._update_undo_buttons()

    def _update_undo_buttons(self):
        """Selections and dead entries never light the arrows: undo
        is offered only when a real edit sits at or below the
        current position (the seed at index 0 is a baseline, not a
        step), redo -- when one sits ahead."""
        def _step(rng):
            return any(not self._hist[i].get("sel")
                       and self._snap_alive(self._hist[i])
                       for i in rng)
        self.undo_btn.set_sensitive(
            _step(range(1, self._hidx + 1)))
        self.redo_btn.set_sensitive(
            _step(range(self._hidx + 1, len(self._hist))))

    # ---- band table --------------------------------------------------------
    def _on_preamp(self, spin):
        """Preamp spin changed: one value for every device. A HAND
        turn is a compromise -- it un-presses Auto. It edits no
        profile, so it forks none (_on_edit)."""
        self.preamp = float(spin.get_value())
        self.view.set_preamp(self.preamp)
        if self._loading or self._preamp_syncing:
            return
        self._clamped_note = None
        self._set_preamp_auto(False)
        self._save_preamp_state()
        self._on_edit()

    def _save_preamp_state(self):
        """Mode and, in Manual, the number the user rides. App state: the
        preamp card sits above every profile and the ride is not a fact
        about the earphone. In Auto nothing is stored at all -- the value
        is computed from the composition, and one of its inputs is the
        taste layer, so storing it made a taste change rewrite profiles."""
        self._ui_state["preamp_auto"] = bool(self.preamp_auto)
        if self.preamp_auto:
            self._ui_state.pop("preamp", None)
        else:
            self._ui_state["preamp"] = round(float(self.preamp), 1)
        save_ui_state(self._ui_state)
        self._publish_listener()

    def _listener_state(self):
        """What the listener owns rather than the device: the active
        taste and, in Manual, the ride. Auto is left out -- it is
        computed per device and changes with every device edit."""
        return (json.dumps(self.pref_layers.active_bands(), sort_keys=True),
                bool(self.preamp_auto),
                None if self.preamp_auto else round(float(self.preamp), 1))

    def _publish_listener(self):
        """The taste, the preamp ride or Auto changed. They belong to
        every device, and one write reaches every one: the listener
        record (hook protocol 5), with the preamp of every device in it,
        made on every move of a drag -- every device that is playing
        hears it as the hand moves. The device in view is in it as the
        window holds it (_held)."""
        if not self.live:
            return
        value = self.store.listener_value(self._listener_layers(),
                                          self._held())
        pw_backend.backend().publish_graph(LISTENER_KEY, value)

    def _save_profile(self, body):
        """Save the profile in view, and every other device bound to it
        plays what was saved (_publish_sharers)."""
        pid = self.store.save_user(body)
        self._publish_sharers(pid)
        return pid

    def _publish_sharers(self, pid):
        """A saved profile plays on every device bound to it, not only on
        the one in view: the others get their value from the store, which
        now holds the edit. The listener record works out their preamp
        from the store too, so a device left on the old correction would
        play it with a preamp made for the new one. The device in view is
        the window's to publish (_apply_now).

        A save that changed nothing a device plays -- a rename, a take
        landing in a measurement -- writes nothing: a write reloads the
        device's graphs, and they would be the same."""
        if not (self.live and pid):
            return
        here = self._dev() if self.node and self._is_device() else None
        keys = [k for k, p in self.store.bindings.items()
                if p == pid and k != here]
        layers = self._listener_layers()
        auth = pw_backend.backend()
        for k in keys:
            value = self.store.device_value(k, layers)
            if k in self._shared and self._shared[k] == value:
                continue
            self._shared[k] = value
            if value is None:
                auth.clear_graph(k)
            else:
                auth.publish_graph(k, value)

    def _publish_unbound(self, keys):
        """Devices whose profile was just deleted have no binding now
        and follow the listener, and the hook must hear it now. It
        keeps a device's value until that key is written again, and
        nothing else writes a key that has no binding: they would go on
        playing the deleted profile. The device in view is the window's
        to publish (_apply_now)."""
        if self.live and self.node:
            keys = [k for k in keys if k != self._dev()]
        auth = pw_backend.backend()
        for k in keys:
            self._shared.pop(k, None)
            auth.clear_graph(k)

    def _set_preamp_auto(self, on, land=False):
        """Flip the follow mode and sync the toggle without echo. The
        mode rides undo: the snapshot records it, and a flip lands a
        history entry through the save timer, as a taste edit does --
        otherwise undoing an edit made after pressing Auto would
        release Auto."""
        on = bool(on)
        changed = on != self.preamp_auto
        self.preamp_auto = on
        self._auto_syncing = True
        try:
            self.auto_button.set_active(on)
        finally:
            self._auto_syncing = False
        if on and land:
            self._land_safe()
        if changed and not self._loading and not self._restoring:
            self._save_preamp_state()
            self._schedule_save()

    def _on_auto_toggled(self, btn):
        if self._auto_syncing or self._loading:
            return
        self._clamped_note = None
        self._set_preamp_auto(btn.get_active(), land=True)
        # landing rides the guarded path (no _on_edit echo), so the
        # readout -- the warning icon and the Over/Headroom line --
        # must be refreshed HERE; without playback no meter frame
        # would ever do it, and the stale warning outlives Safe
        self._update_headroom()

    def _land_safe(self):
        """Impose the Safe value: -(max of the summed EQ curve),
        dueling boosts and cuts cancelling in the sum; ONE shared
        value for all channels (the worst channel's requirement),
        so the balance encoded by the curves survives."""
        t = self._auto_preamp_db()
        v = -t if t else 0.0
        if abs(v - self.preamp) < 0.05:
            return
        self._preamp_syncing = True
        try:
            self._put_preamp(v)
        finally:
            self._preamp_syncing = False
        self._apply_now()          # Auto stores nothing: it is derived

    def _clamp_to_session(self):
        """A latched over-0 peak pulls the preamp down -- silently
        but attributed in the subtitle: the compromise keeps only
        as much loudness as the session proved safe. Never below
        Safe: a broadband transient can exceed the sine bound, and
        a compromise louder than safety is nonsense."""
        c = self._sess_c()
        if c is None or c <= self._CLIP_EPS_DB:
            return
        t = self._auto_preamp_db()
        v = max(-t if t else 0.0, self.preamp - c)
        if v >= self.preamp - 1e-9:
            return
        self._preamp_syncing = True
        try:
            self._put_preamp(v)
        finally:
            self._preamp_syncing = False
        self._sess_peak = None          # consumed, like Session did
        self._clamped_note = "pulled to session %.1f" % v
        self._apply_now()               # clipping is live: right now
        self._save_preamp_state()       # and it survives a restart

    def _floor_tail(self):
        """The sealed protection stages as Band objects, built
        from the same body the wire gets (_working_body carries
        fit.zone and the protection keys). The tier-1 estimate
        and Safe must see what the chain actually plays -- the
        architect's question ("пол не влияет на preamp -- баг
        или фича?") was a bug report: Safe was overcharging
        loudness exactly where he fights for it."""
        return [eq.Band.from_dict(b)
                for b in eq.floor_bands(self._working_body())]

    def _auto_preamp_db(self):
        """Preamp that zeroes the tier-1 estimate (eq.auto_preamp_db):
        the max over every chain of the device's correction with the
        taste on top, so one shared value clears them all -- the number
        the feed computes for this device (ProfileStore.device_value),
        from the same body and slots."""
        body = self._working_body()
        return eq.auto_preamp_db(body, self.pref_layers.active_bands(),
                                 self._graph_slots(body))

    def _on_bypass(self, *_):
        """Bypass pressed or released. It is the listener's, not the
        device's -- it takes off the taste as well, which every output
        plays -- so every output goes raw. Only the button releases it: a
        change of output, an edit, another profile and a restart leave it
        as it is. Kept in ui-state.json for the window and in the hook's
        table for the sound (config.py, BYPASS_KEY)."""
        on = self.bypass_row.get_active()
        self.view.set_active(not on)
        self._ui_state["bypass"] = on
        save_ui_state(self._ui_state)
        self._publish_bypass()
        self._update_meter()
        self._update_headroom()

    def _publish_bypass(self):
        """Bypass as the window shows it, to the hook, through the one
        door like every other key."""
        if not self.live:
            return
        pw_backend.backend().publish_graph(
            BYPASS_KEY, BYPASS_ON if self.bypass_row.get_active() else STRIP)

    # ---- headroom / clip estimate (ROADMAP Task 2, tier 1) -----------------
    _CLIP_EPS_DB = 0.05     # "crossed 0 dBFS" once it can show as +0.1 dB

    def _applied_chains(self):
        """(key, slot) pairs the device actually runs: one per channel
        tab. With no channels at all the profile plays nothing of its
        own, and the estimate still needs a chain to stand on."""
        return ([(k, self._slot(k)) for k in self.ch_keys]
                or [(self.cur_ch, self._slot(self.cur_ch))])

    def _update_headroom(self):
        """Tier-1 clip estimate, no capture running:  monitor_peak +
        max(total EQ curve)  per applied chain, with the monitor peak pinned
        to 0 dBFS (legal full-scale content) until the live meter (tier 2)
        exists. The preamp is ONE shared per-profile value, so the row
        reads out the WORST applied chain -- exactly what its spin and
        Auto act on -- and turns error-red past 0 dBFS. Clipping is still
        per output channel: every over-0 channel is also flagged on its
        row in the closing card; each lamp's tooltip carries that
        channel's clipped-sample percentage -- the same metric
        audit_headroom prints. In Bypass
        tier 1 has nothing to warn about -- the profile adds no gain and the
        input level is not measured yet -- so everything goes back to
        neutral (the tier-2 meter will keep flagging hot inputs here)."""
        if self.bypass_row.get_active():
            self.clip_icon.set_visible(False)
            self.preamp_sub.set_text(self._preamp_subtitle)
            self.preamp_sub.set_tooltip_text(None)
            return
        if (self.preamp_auto and not self._loading
                and not self._restoring):
            self._land_safe()       # AUTO: the preamp follows Safe
        tail = [eq.Band.from_dict(b)
                for b in self.pref_layers.active_bands()]
        tail += self._floor_tail()
        bounds = {k: eq.headroom_bound_db(
                      self.preamp + s.get("balance", 0.0),
                      s["bands"] + tail)
                  for k, s in self._applied_chains()}
        bound, key = max(((v, k) for k, v in bounds.items()),
                         key=lambda t: t[0])
        over = bound > self._CLIP_EPS_DB
        shown = bound if abs(bound) >= self._CLIP_EPS_DB else 0.0  # no "-0.0"
        where = "" if key == self.cur_ch else " on %s" % key
        offenders = [(k, v) for k, v in bounds.items()
                     if v > self._CLIP_EPS_DB]

        self.clip_icon.set_visible(over)
        t = self._auto_preamp_db()
        safe_txt = "Safe %.1f" % (-t if t else 0.0)
        if over:
            sub = ("Over 0 dBFS by %.1f dB%s · %s"
                   % (shown, where, safe_txt))
        else:
            sub = "Headroom %.1f dB%s · %s" % (0.0 - shown,
                                                    where, safe_txt)
        if self._clamped_note:
            sub = self._clamped_note + " · " + sub
        self.preamp_sub.set_text(sub)

        tip = None
        if over:
            tip = ("Estimated for content peaking at 0 dBFS: the profile "
                   "pushes it past full scale (the input side is not "
                   "measured yet). Lower the shared preamp; "
                   "press Auto to follow Safe.")
            if len(offenders) > 1:
                listed = ", ".join("%s %+.1f" % (k, v) for k, v in offenders)
                tip += "\nOver 0 dBFS: %s." % listed
        self.preamp_sub.set_tooltip_text(tip)
        self.clip_icon.set_tooltip_text(tip if over else None)


    # ---- live post-EQ meter (ROADMAP Task 2, tier 2) ------------------------
    def _sess_c(self):
        """The session peak on the 0.1 dB grid -- ONE formatter for the
        subtitle, the button and the applied value, so they always agree."""
        if self._sess_peak is None:
            return None
        return math.ceil(self._sess_peak * 10.0 - 1e-9) / 10.0

    def _meter_chains(self):
        """(preamp, per-input-channel band lists, per-input-channel
        balances) the device actually runs: identity everywhere in
        Bypass -- the meter then shows the raw input, closing the
        hot-master-in-bypass blind spot."""
        if self.bypass_row.get_active():
            return (0.0, [[] for _ in self.sink_keys],
                    [0.0 for _ in self.sink_keys])
        tail = [eq.Band.from_dict(b)
                for b in self.pref_layers.active_bands()]
        # an unpaired channel plays the tail alone, exactly as the
        # published graph gives it
        paired = [k in self.ch_keys for k in self.sink_keys]
        return (self.preamp,
                [((self._slot(k)["bands"] if p else []) + tail)
                 for k, p in zip(self.sink_keys, paired)],
                [(self._slot(k).get("balance", 0.0) if p else 0.0)
                 for k, p in zip(self.sink_keys, paired)])

    def _update_meter(self):
        """Single choke point (first line of _apply_now): keep the engine's
        chains fresh and its lifecycle matched to window visibility and the
        selected device. The capture holds the sink awake, so it runs only
        while the window is mapped."""
        want = bool(self.live and self.node
                    and not self._node_gone and self.get_mapped()
                    and pw_backend.backend().meter_available())
        if want and self._meter is None:
            try:
                from .meter import Ballistics, MeterEngine  # lazy: scipy
            except ImportError:
                return
            self._Ballistics = Ballistics
            self._meter = MeterEngine(self._publish_meter)
        if self._meter is None:
            return
        # the hole is part of what the device IS, so a switch from
        # Headphones to Handsfree restarts the tap for the same reason
        # picking another card does -- and it must, since the engine
        # pins a capture's channel count for its lifetime
        restart = want and (self._meter_dev != self._dev()
                            or not self._meter.alive())
        if restart:
            self._meter.stop()      # never swap a running worker's count
        pre, chains, bals = self._meter_chains()
        self._meter.set_chains(pre, chains, balances_db=bals)
        if len(self._bal) != len(chains):
            self._bal = [self._Ballistics() for _ in chains]
            self._sess_samples = 0
        if restart:
            # the tap is matched against the node's PORTS, whose names
            # are their own list -- not the positions the tabs wear
            pos = pw_backend.backend().monitor_positions(self.node)
            self._meter.start(self.node, pos or list(self.sink_keys))
            self._meter_dev = self._dev()
            self._dead_frames = []
            self._meter_relinks = 0
            # Empirically (BT sink, in-node graph): a capture stream comes
            # up with one monitor port unlinked, and what completes the
            # links is the WP hook's graph (re)apply -- a fresh stream does
            # NOT help. Nudge once after the capture starts.
            GLib.timeout_add(400, lambda: (self._apply_now(), False)[1])
        elif not want and self._meter_dev is not None:
            self._meter.stop()
            self._meter_dev = None
            self._live_db = None

    def _on_close(self, *_):
        """An edit whose save still waits for its debounce lands before
        the window goes: the timer belongs to the main loop, which ends
        with the window. What the window wished from the server lands
        when the application shuts down (EqApplication.do_shutdown)."""
        try:
            self._flush_pending_save()
        finally:
            if self._meter is not None:
                self._meter.stop()
            if self._pw_unsub is not None:
                self._pw_unsub()
                self._pw_unsub = None
        return False

    def _publish_meter(self, frame):        # called from the worker thread
        GLib.idle_add(self._on_meter_frame, frame)

    def _on_meter_frame(self, frame):
        """One aggregated engine frame (~30 Hz): ballistics, bars, the tab
        latch, and a throttled numeric readout in the Preamp row."""
        if not self._bal:
            return False
        if os.environ.get("PDE_METER_DEBUG"):
            print("meter: frame peaks=%s clips=%s bal=%d areas=%s"
                  % (["%.1f" % p for p in frame["peaks_db"]],
                     frame["clips"], len(self._bal),
                     list(self._meter_areas)), file=sys.stderr)
        # Capture-link watchdog: publishing the graph reconfigures the sink
        # at the same instant the capture links to its monitor, and
        # WirePlumber can leave a monitor port unlinked -- that channel then
        # reads EXACT digital zero forever while the others play. Real
        # linked audio never holds a true zero for a second, so restart the
        # capture (a fresh link) when we see it; cap the retries.
        pks = frame["peaks_db"]
        if len(self._dead_frames) != len(pks):
            self._dead_frames = [0] * len(pks)
        if max(pks) > -60.0:
            for i, p in enumerate(pks):
                self._dead_frames[i] = self._dead_frames[i] + 1 \
                    if p <= -139.0 else 0
            if (max(self._dead_frames) > 36 and self._meter_relinks < 3
                    and self._meter is not None and self._meter_dev):
                self._meter_relinks += 1
                self._dead_frames = [0] * len(pks)
                if os.environ.get("PDE_METER_DEBUG"):
                    print("meter: dead channel, republishing graph to"
                          " relink (try %d)" % self._meter_relinks,
                          file=sys.stderr)
                self._apply_now()
                return False
        self._sess_samples += int(frame.get("samples", 0))
        st = []
        for i, (pk, cl) in enumerate(zip(frame["peaks_db"], frame["clips"])):
            if i >= len(self._bal):
                break
            bar, latched = self._bal[i].update(frame["t"], pk, cl)
            st.append((bar, latched, self._bal[i].clip_total))
        self._meter_state = st
        for i, area in self._meter_areas.items():
            area.queue_draw()
            lamp = self._meter_lamps.get(i)
            if lamp is None or i >= len(st):
                continue
            lamp.set_visible(bool(st[i][1]))
            if self._sess_samples:
                lamp.set_tooltip_text(
                    "%.3f%% clipped this session"
                    % (100.0 * st[i][2] / self._sess_samples))
        if not self.bypass_row.get_active():
            mx = max(frame["peaks_db"])
            if mx > self._CLIP_EPS_DB and (self._sess_peak is None
                                           or mx > self._sess_peak):
                self._sess_peak = mx
                self._clamp_to_session()
                self._update_headroom()
        return False

    # ---- profile picker ----------------------------------------------------
    def _on_picker_toggle(self, *_):
        """Refill the picker whenever the popover opens (GTK4 has no 'show')."""
        if self.profile_button.get_active():
            self._populate_picker()

    def _removable(self, p):
        """True when a picker row gets an X: user profiles (delete from disk)
        and built-ins you've pinned (unpin from favorites).
        """
        if p["id"] == CLEAN_ID:
            return False
        return (not p.get("builtin")) or (p["id"] in self.favorites)

    def _populate_picker(self):
        """Fill the profile list for the current search query."""
        self._clear_box(self.profile_list)
        query = self.search_entry.get_text().strip().lower()
        allp = self.store.ordered()
        if query:
            shown = [p for p in allp if query in self._display_name(p).lower()]
        else:
            # default view: Clean + all user profiles + built-ins you've used
            shown = [p for p in allp
                     if p["id"] == CLEAN_ID
                     or not p.get("builtin")
                     or p["id"] in self.favorites
                     or p["id"] == self.current_pid]
        shown.sort(key=lambda p: (p["id"] != CLEAN_ID,
                                  bool(p.get("builtin")),
                                  self._display_name(p).lower()))
        for p in shown:
            self.profile_list.append(self._picker_row(p))

    def _picker_row(self, p):
        """Build one picker row: check, name, clone/rename/delete buttons."""
        pid = p["id"]
        row = Gtk.ListBoxRow()
        row.pid = pid
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,
                      spacing=6)
        box.set_margin_top(3); box.set_margin_bottom(3)
        box.set_margin_start(6); box.set_margin_end(6)

        check = Gtk.Image.new_from_icon_name("object-select-symbolic")
        check.set_opacity(1.0 if pid == self.current_pid else 0.0)
        box.append(check)

        label = Gtk.Label(label=self._display_name(p), xalign=0.0)
        label.set_hexpand(True)
        box.append(label)

        is_user = (not p.get("builtin")) and pid != CLEAN_ID
        if pid != CLEAN_ID:
            clone = Gtk.Button.new_from_icon_name("edit-copy-symbolic")
            clone.add_css_class("flat")
            clone.set_valign(Gtk.Align.CENTER)
            clone.set_tooltip_text("Duplicate")
            clone.connect("clicked", self._make_clone_cb(p))
            box.append(clone)
        if is_user:
            edit = Gtk.Button.new_from_icon_name("document-edit-symbolic")
            edit.add_css_class("flat")
            edit.set_valign(Gtk.Align.CENTER)
            edit.set_tooltip_text("Edit")
            edit.connect("clicked", self._make_edit_cb(p))
            box.append(edit)

        if self._removable(p):
            x = Gtk.Button.new_from_icon_name("window-close-symbolic")
            x.add_css_class("flat")
            x.set_valign(Gtk.Align.CENTER)
            x.set_tooltip_text("Delete" if is_user else "Remove from list")
            x.connect("clicked", self._make_remove_fav_cb(p))
            box.append(x)

        row.set_child(box)
        return row

    def _on_pick_row(self, _listbox, row):
        """A profile row was activated: close the popover and load it."""
        pid = getattr(row, "pid", None)
        if pid is None:
            return
        self.profile_popover.popdown()
        self._load_profile(pid)

    def _make_remove_fav_cb(self, p):
        """Factory: unpin a built-in profile from favorites."""
        def cb(_btn):
            pid = p["id"]
            if not p.get("builtin"):     # user profile -> delete from disk (confirm)
                self._confirm_delete(p)
            else:                        # built-in / downloaded -> just unpin
                self.favorites.discard(pid)
                _save_favorites(self.favorites)
                self._populate_picker()
        return cb

    def _confirm_delete(self, p):
        """Confirm (AlertDialog) and delete a user profile from disk."""
        pid = p["id"]
        self.profile_popover.popdown()      # popovers sit above dialogs in GTK4
        dlg = Adw.AlertDialog(
            heading="Delete profile?",
            body="“%s” will be permanently deleted from disk. This cannot be undone."
                 % self._display_name(p))
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("delete", "Delete")
        dlg.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.set_default_response("cancel")
        dlg.set_close_response("cancel")

        def on_resp(_d, resp):
            if resp != "delete":
                return
            # the session graveyard: undo entries made under this
            # profile can resurrect it, takes and all
            self._graveyard[pid] = json.loads(
                json.dumps(self.store.get(pid)))
            self._publish_unbound(self.store.delete_user(pid))
            self.favorites.discard(pid)
            _save_favorites(self.favorites)
            if self.current_pid == pid:
                self._load_profile(CLEAN_ID)
            self._populate_picker()
        dlg.connect("response", on_resp)
        dlg.present(self)

    def _make_edit_cb(self, p):
        """Factory: open the measurement window on the row's
        profile."""
        def cb(_btn):
            self._edit_profile(p)
        return cb

    def _edit_profile(self, p):
        """The profile's Edit: the measurement window carries the
        name field, take appends and channel re-measures. It aims
        at the profile's OWN sink, present or not -- the current
        output is picked up only when creating a NEW profile, and
        stealing it is still rude. An absent home is a livable
        state now, not a question: the window opens under the
        gone banner, the takes browse, the biquads refit on a
        bigger budget, the header picker retargets deliberately,
        and plugging the device back in revives the sitting. The
        Device-not-connected dialog that used to stand here was a
        relic of the days when that state was unrepresentable."""
        if not self.live or not self.node:
            return
        self.profile_popover.popdown()
        if self._measure_win is not None:
            self._measure_win.present()
            return
        # where it was LAST MEASURED wins over where it is bound:
        # a chain profile is measured out of one card and bound to
        # another, and reopening it on the binding threw away the
        # retarget every time. Falling back: the binding, then the
        # current device.
        m = (p.get("measurement") or {})
        takes = m.get("takes") or []
        sid = takes[-1].get("session") if takes else None
        last = (((m.get("sessions") or {}).get(sid) or {})
                .get("sink") or {}).get("node_name")
        # A BINDING IS KEYED BY DEVICE, THE WINDOW IS OPENED ON A
        # NODE. Comparing the two lists directly never matched once a
        # device became its node AND the hole in use, so this fell
        # through to the first binding and handed the window a KEY --
        # which is no sink's name, so the window reported the output
        # device gone while it was playing. The live sinks are asked
        # through the same door the binding was written with.
        homes = [n for n, x in self.store.bindings.items()
                 if x == p["id"]]
        here = {s["name"] for s in self.sinks}
        homed = next((s["name"] for s in self.sinks
                      if pw_backend.live_device_key(s["name"]) in homes),
                     None)
        node = (last if last in here else
                homed or last
                or (pw_backend.entry_node(homes[0]) if homes else None))
        self._open_measure_for(node or self.node, p["id"])

    def _open_measure_for(self, node, pid):
        try:
            from .measure_window import MeasureWindow
        except Exception as e:
            dlg = Adw.AlertDialog(
                heading="Editing needs extra packages",
                body="The measurement window needs python3-numpy, "
                     "python3-scipy and python3-soundfile.\n\n%s" % e)
            dlg.add_response("close", "Close")
            dlg.set_default_response("close")
            dlg.present(self)
            return
        p = self.store.get(pid) or {}
        desc = next((s["desc"] for s in self.sinks
                     if s["name"] == node),
                    ((p.get("device") or {}).get("label")
                     or p.get("name") or node))
        self._measure_win = MeasureWindow(self, node, desc,
                                          edit_pid=pid)
        self._measure_win.connect("close-request",
                                  self._on_measure_closed)
        self._measure_win.present()

    def _make_clone_cb(self, p):
        """Factory: duplicate the row's profile."""
        def cb(_btn):
            self._clone_profile(p)
        return cb

    def _clone_profile(self, p):
        """Deep-copy a profile into a new user profile and switch to it."""
        src = self.store.get(p["id"])
        # the store's canonical body carries the v3 blocks
        # (provenance, device, fit, measurement) verbatim -- a
        # copy of a measured profile stays a measured profile.
        # The json round-trip keeps the copy deep, sharing
        # nothing with the original's live record.
        body = json.loads(json.dumps(self.store._body(src)))
        body.pop("id", None)
        body["name"] = self._unique_name(
            self._display_name(p) + " copy")
        pid = self.store.save_user(body)
        self.favorites.add(pid)
        _save_favorites(self.favorites)
        self.profile_popover.popdown()
        self._load_profile(pid, born=True)   # a birth: undo removes it

    def _unique_name(self, base):
        """First of `base`, `base 2`, ... not taken by an existing profile."""
        names = {pp.get("name") for pp in self.store.profiles.values()}
        if base not in names:
            return base
        i = 2
        while "%s %d" % (base, i) in names:
            i += 1
        return "%s %d" % (base, i)

    # ---- create / import ---------------------------------------------------
    def _on_measure(self):
        """Open the measurement window for the current sink -- the
        New entry lands here. The window and its measurement math
        (numpy/scipy/soundfile) are optional weak deps, so a missing
        one degrades to a clear message, not a crash."""
        if not self.live or not self.node:
            return
        self.profile_popover.popdown()
        if self._measure_win is not None:
            self._measure_win.present()      # already open; bring it forward
            return
        try:
            from .measure_window import MeasureWindow
        except Exception as e:
            dlg = Adw.AlertDialog(
                heading="Measurement needs extra packages",
                body="The measurement wizard needs python3-numpy, "
                     "python3-scipy and python3-soundfile.\n\n%s" % e)
            dlg.add_response("close", "Close")
            dlg.set_default_response("close")
            dlg.present(self)
            return
        desc = next((s["desc"] for s in self.sinks
                     if s["name"] == self.node), self.node)
        self._measure_win = MeasureWindow(self, self.node, desc)
        self._measure_win.connect("close-request", self._on_measure_closed)
        self._measure_win.present()

    def _on_measure_closed(self, win, *_):
        """Drop the reference when the measure window closes.
        Compare identity: during a retarget the old window closes
        after the new one is stored, and must not clear it. Also re-apply
        the current device's bound profile so the shown profile and the
        applied EQ match -- measuring or switching can leave the previous
        device's EQ live otherwise."""
        if win is self._measure_win:
            self._measure_win = None
            if self.live and self.node:
                self._load_profile(
                    self.store.binding_for(self._dev()) or CLEAN_ID)
            self._publish_sharers(getattr(win, "edit_pid", None))
        return False

    def _on_create_new(self, _btn):
        """New: the measurement window on a fresh profile. Measure
        into it and close for a fitted profile; close empty for an
        empty one -- the window creates it either way."""
        self._on_measure()

    def _import_rew(self):
        """Import a mono REW/AutoEQ text file into the CURRENT slot."""
        dialog = Gtk.FileDialog()
        dialog.set_title("Import EQ text")
        txt = Gtk.FileFilter()
        txt.set_name("Parametric EQ text (*.txt)")
        txt.add_pattern("*.txt")
        allf = Gtk.FileFilter()
        allf.set_name("All files")
        allf.add_pattern("*")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(txt)
        filters.append(allf)
        dialog.set_filters(filters)
        dialog.set_default_filter(txt)

        def done(d, res):
            try:
                gfile = d.open_finish(res)
            except GLib.Error:
                return
            path = gfile.get_path() if gfile else None
            if not path:
                return
            try:
                with open(path, encoding="utf-8") as f:
                    text = f.read()
            except OSError:
                return
            bands = eq.parse_autoeq(text)[1]     # REW/AutoEQ is mono
            if not bands:
                looks = False
                try:
                    j = json.loads(text)
                    looks = (isinstance(j, dict)
                             and "version" in j and "channels" in j)
                except Exception:
                    pass
                msg = ("This is a per-device-eq profile package. "
                       "Use Import profile in the profile menu; "
                       "this button replaces the bands of the "
                       "current channel from a parametric-EQ "
                       "text file."
                       if looks else
                       "No parametric-EQ bands found in the "
                       "file. Nothing was changed.")
                err = Adw.AlertDialog(heading="Cannot import",
                                      body=msg)
                err.add_response("close", "Close")
                err.set_default_response("close")
                err.present(self)
                return
            self._apply_rew_import(bands)
        dialog.open(self, None, done)

    def _apply_rew_import(self, bands):
        """Load a parsed REW/AutoEQ result into the CURRENT slot. The
        file's Preamp line is left out: it is REW's answer for these
        bands alone, and the preamp here is the listener's -- computed
        over the correction, the floor and the taste in Auto, one
        number for every device in Manual. The import is an edit of
        the bands like any other, and the preamp follows it the same
        way. The channel's balance stays: the file brings bands."""
        self.slots[self.cur_ch] = {
            "bands": bands,
            "balance": self._slot(self.cur_ch).get("balance", 0.0)}
        self._load_slot(self.cur_ch)
        self._ensure_editable()
        self._on_edit()

    def _import_profile(self):
        """Import a .pdeq package (or an older raw-JSON export):
        validate, show the package's own claims for confirmation,
        then land it without destroying anything in the store."""
        self.profile_popover.popdown()
        dialog = Gtk.FileDialog()
        dialog.set_title("Import profile")
        flt = Gtk.FileFilter()
        flt.set_name("per-device-eq profiles (*.pdeq, *.json)")
        flt.add_pattern("*.pdeq")
        flt.add_pattern("*.json")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(flt)
        dialog.set_filters(filters)

        def done(d, res):
            try:
                gfile = d.open_finish(res)
            except GLib.Error:
                return
            path = gfile.get_path() if gfile else None
            if not path:
                return
            from . import pdeq
            try:
                with open(path, encoding="utf-8") as f:
                    text = f.read()
                prof, sha = pdeq.pdeq_unpack(text)
            except (OSError, ValueError) as e:
                err = Adw.AlertDialog(heading="Import failed",
                                      body=str(e))
                err.add_response("close", "Close")
                err.set_default_response("close")
                err.present(self)
                return
            taken = str(prof.get("name") or "") in {
                pp.get("name")
                for pp in self.store.profiles.values()}
            dlg = Adw.AlertDialog(
                heading="Import profile?",
                body="\n".join(pdeq.package_report(prof, sha)))
            dlg.add_response("cancel", "Cancel")
            dlg.add_response("import", "Import")
            dlg.set_response_appearance(
                "import", Adw.ResponseAppearance.SUGGESTED)
            dlg.set_default_response("import")

            def picked(_d, resp):
                if resp != "import":
                    return
                pid, lines = pdeq.absorb(self.store, text)
                if any("nothing imported" in ln for ln in lines):
                    info = Adw.AlertDialog(
                        heading="Already in the store",
                        body="An identical copy of this package "
                             "is already here.")
                    info.add_response("close", "Close")
                    info.set_default_response("close")
                    info.present(self)
                    self._load_profile(pid)
                    return
                rec = self.store.get(pid)
                if taken:
                    fresh = self._unique_name(
                        str(rec.get("name") or "Imported"))
                    self.store.save_user(dict(rec, name=fresh))
                self.favorites.add(pid)
                _save_favorites(self.favorites)
                self._load_profile(pid, born=True)
            dlg.connect("response", picked)
            dlg.present(self)
        dialog.open(self, None, done)

    @staticmethod
    def _safe_filename(name):
        """Filesystem-safe stem for export file names."""
        s = "".join(c if (c.isalnum() or c in " ._-") else "_" for c in name).strip()
        return s.replace(" ", "_") or "profile"

    # ---- FR graph ----------------------------------------------------------
    # ---- settings: preference EQ layers ---------------------------------
    def _taste_refresh(self):
        """After any layer change: publish the listener record,
        recompute the headroom hints and keep the card in step with the
        store. The device's own value carries no taste: the meter is
        all of _apply_now a taste needs."""
        self._update_meter()
        self._publish_listener()
        self._update_headroom()
        self._sync_taste_card()

    def _build_taste_popover(self):
        """The layer picker, patterned on the profile one: New in
        the header, per-row rename and delete, No layer on top."""
        self.taste_popover = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                      spacing=6)
        for side in ("top", "bottom", "start", "end"):
            getattr(box, "set_margin_" + side)(6)
        head = Gtk.Box(spacing=6)
        title = Gtk.Label(label="Preference EQ layers", xalign=0.0)
        title.add_css_class("dim-label")
        title.add_css_class("caption")
        title.set_hexpand(True)
        new_btn = Gtk.Button.new_from_icon_name("list-add-symbolic")
        new_btn.add_css_class("flat")
        new_btn.set_tooltip_text("New layer")
        new_btn.connect("clicked", self._on_taste_new)
        head.append(title)
        head.append(new_btn)
        box.append(head)
        self.taste_list = Gtk.ListBox()
        self.taste_list.set_selection_mode(Gtk.SelectionMode.NONE)
        self.taste_list.add_css_class("navigation-sidebar")
        self.taste_list.connect("row-activated", self._on_taste_row)
        box.append(self.taste_list)
        self.taste_popover.set_child(box)
        return self.taste_popover

    def _taste_row_widget(self, lay):
        """One layer row: checkmark, editable name, pencil, X."""
        row = Gtk.ListBoxRow()
        row.lid = None if lay is None else lay["id"]
        h = Gtk.Box(spacing=6)
        chk = Gtk.Image.new_from_icon_name("object-select-symbolic")
        chk.set_opacity(
            1.0 if row.lid == self.pref_layers.active_id else 0.0)
        h.append(chk)
        if lay is None:
            name = Gtk.Label(label="No layer", xalign=0.0)
            name.set_hexpand(True)
            h.append(name)
        else:
            name = Gtk.EditableLabel()
            name.set_text(lay["name"])
            name.set_hexpand(True)
            name.set_valign(Gtk.Align.CENTER)
            name.connect("notify::editing",
                         self._make_taste_rename_cb(lay["id"], name))
            h.append(name)
            # EditableLabel starts editing on ANY click, and the
            # name spans most of the row -- a plain click kept
            # landing in rename instead of selection. The capture
            # gesture hands the click to selection; the pencil
            # starts editing programmatically, and while editing
            # the gesture stands aside.
            g = Gtk.GestureClick()
            g.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)

            def _pick(gest, *_a, r=row, e=name):
                if e.get_editing():
                    return
                gest.set_state(Gtk.EventSequenceState.CLAIMED)
                self._on_taste_row(self.taste_list, r)
            g.connect("pressed", _pick)
            name.add_controller(g)
            pen = Gtk.Button.new_from_icon_name(
                "document-edit-symbolic")
            pen.add_css_class("flat")
            pen.set_valign(Gtk.Align.CENTER)
            pen.set_tooltip_text("Rename")
            pen.connect("clicked",
                        lambda *_a, e=name: e.start_editing())
            h.append(pen)
            x = Gtk.Button.new_from_icon_name(
                "window-close-symbolic")
            x.add_css_class("flat")
            x.set_valign(Gtk.Align.CENTER)
            x.set_tooltip_text("Delete")
            x.connect("clicked",
                      lambda *_a, l=lay: self._on_taste_delete(l))
            h.append(x)
        row.set_child(h)
        return row

    def _sync_taste_card(self):
        """The button label, the picker rows and the body all
        mirror the layer store."""
        lb = self.taste_list
        child = lb.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            lb.remove(child)
            child = nxt
        lb.append(self._taste_row_widget(None))
        for lay in self.pref_layers.layers:
            lb.append(self._taste_row_widget(lay))
        act = self.pref_layers.active()
        self.taste_button.set_label(act["name"] if act
                                    else "No layer")
        has = act is not None
        self.taste_hint.set_visible(not has)
        self.taste_view.set_visible(has)
        if has:
            self.taste_view.export_parts = (act.get("name") or "",)
            self.taste_view.set_bands(act.get("bands") or [])

    def _make_taste_rename_cb(self, lid, editable):
        def cb(*_):
            if editable.get_editing():
                return               # commit happens on leave
            cur = self.pref_layers.get(lid)
            txt = editable.get_text().strip()
            if cur is None or not txt or txt == cur["name"]:
                return
            self.pref_layers.upsert(dict(cur, name=txt))
            self._sync_taste_card()
            self._schedule_save()    # renames join the timeline
        return cb

    def _on_taste_card_toggled(self, expanded):
        self._ui_state["taste_card"] = bool(expanded)
        save_ui_state(self._ui_state)

    def _on_taste_row(self, _lb, row):
        self.taste_popover.popdown()
        self.pref_layers.set_active(getattr(row, "lid", None))
        self._taste_refresh()

    def _on_taste_new(self, *_):
        names = {l["name"] for l in self.pref_layers.layers}
        i = 1
        while ("Layer %d" % i) in names:
            i += 1
        lid = self.pref_layers.upsert({"name": "Layer %d" % i,
                                       "bands": []})
        self.pref_layers.set_active(lid)
        self._taste_refresh()
        self._schedule_save()        # creating a layer is an edit

    def _on_taste_delete(self, lay):
        self.taste_popover.popdown()    # popovers sit above dialogs
        dlg = Adw.AlertDialog(
            heading="Delete layer?",
            body="“%s” will be deleted. This cannot be "
                 "undone." % lay["name"])
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("delete", "Delete")
        dlg.set_response_appearance(
            "delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.set_default_response("cancel")
        dlg.set_close_response("cancel")

        def on_resp(_d, resp):
            if resp != "delete":
                return
            self.pref_layers.delete(lay["id"])
            self._taste_refresh()
            self._schedule_save()    # Ctrl+Z resurrects the layer
        dlg.connect("response", on_resp)
        dlg.present(self)

    def _on_taste_view_changed(self, bands, final):
        """Write-through: the active layer takes every edit, and the
        listener record carries it to every device. The undo step is
        the global history's, one per drag as for a band of the device
        (_on_view_changed)."""
        act = self.pref_layers.active()
        if act is None:
            return
        if not final and self._step_due:
            self._land_save()
        self.pref_layers.upsert(dict(act, bands=bands))
        self._update_meter()
        self._publish_listener()
        self._schedule_save(step=final)
        if final:
            self._update_headroom()

class EqApplication(Adw.Application):
    def __init__(self):
        """Single-instance Adw application wrapper."""
        super().__init__(application_id=APP_ID,
                         flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.win = None

    def do_startup(self):
        """Teach the icon theme where the bundled action glyphs are.

        The RPM installs them into hicolor and this is a no-op there;
        run from git they live in data/icons and nothing would find
        them. It belongs HERE, at the one point every window is built
        after: the measure window used to register the path in its own
        constructor, which was invisible for as long as the only
        glyphs were its own, and became a blank button in the main
        window the moment the floor got one.
        """
        Adw.Application.do_startup(self)
        try:
            theme = Gtk.IconTheme.get_for_display(
                Gdk.Display.get_default())
            theme.add_search_path(os.path.join(
                os.path.dirname(os.path.dirname(
                    os.path.abspath(__file__))), "data", "icons"))
        except Exception:
            pass

    def do_activate(self):
        """Present the (single) main window; on a portable first
        run, ask about the system integration before anything
        else."""
        if self.win is None:
            self.win = EqWindow(self)
        self.win.present()

    def do_shutdown(self):
        """The windows are gone, and what they wished lands before the
        process ends (AudioBackend.land): a wish still waiting for its
        turn, and the end of a sweep the close cancelled, which would
        otherwise leave its device bare until WirePlumber restarts."""
        pw_backend.backend().land(LAND_TIMEOUT_S)
        Adw.Application.do_shutdown(self)

    def end_by_signal(self):
        """SIGINT, SIGTERM and SIGHUP end the program the way closing
        its window does. The main window's close saves an edit still
        waiting for its timer and cancels a take in the air
        (MeasureWindow._on_parent_close); the last window gone ends the
        application, and its shutdown lands what is owed (land).

        Left alone, SIGTERM and SIGHUP end the process without running
        a line of Python -- no finally, no shutdown: a sweep in the air
        left its sink at the measurement's level and unmuted, its
        device named to the hook and foreign streams muted -- and
        PyGObject turns SIGINT into Application.quit, which closes no
        window: a take went on until the shutdown ended it, and an
        edit waiting for its timer was lost."""
        windows = list(self.get_windows())
        if not windows:
            self.quit()
        for w in windows:
            w.close()


def _owner_pid(name):
    """The pid of the process owning `name` on the session bus, or
    None when the bus will not say."""
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        res = bus.call_sync(
            "org.freedesktop.DBus", "/org/freedesktop/DBus",
            "org.freedesktop.DBus", "GetConnectionUnixProcessID",
            GLib.Variant("(s)", (name,)), GLib.VariantType("(u)"),
            Gio.DBusCallFlags.NONE, 1000, None)
        return int(res.unpack()[0])
    except Exception:
        return None


def launch_gui():
    """Entry point used by the launcher: run the Adw application.

    A launch while the application is already running only hands the
    activation to it and ends -- at once, exit 0. Said nowhere, it
    looked like a program that would not start: a first instance that
    had died building its window stayed up without one, owning the
    name, and took every later launch without a word (field). So the
    launch says where it went."""
    import signal
    try:                      # `kill -USR1 <pid>` dumps a live stack to stderr
        import faulthandler
        faulthandler.register(signal.SIGUSR1)
    except Exception:
        pass
    app = EqApplication()
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda *_: app.end_by_signal())
    # asked before run(): a remote instance is no longer registered
    # once run() has handed over, and is_remote then only complains
    remote = False
    try:
        remote = bool(app.register(None)) and app.get_is_remote()
    except Exception:          # run() reports a failed registration
        pass
    rc = app.run(None)
    if remote:
        pid = _owner_pid(APP_ID)
        print("per-device-eq: already running%s; asked it to show its "
              "window" % (" (pid %d)" % pid if pid else ""),
              file=sys.stderr)
    return rc
