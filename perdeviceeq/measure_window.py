# -*- coding: utf-8 -*-
"""GTK4 / libadwaita measurement wizard window (ROADMAP increment 4).

The header acts on the selected profile target. The microphone and
output cards describe the rig independently of that selection.

This is a thin VIEW: all the real work is in tested, GTK-free modules --
measure_session (one sweep -> TakeOutcome, spread, discard, quality),
measure_build (finalize + fit_peq.fit_profiles + save + bind) and
measure_prefs (mic profiles + per-sink recall). A sweep blocks for
seconds, so capture() runs on a worker thread and results are marshalled
back with GLib.idle_add, the same pattern meter.py uses for capture.
"""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from itertools import count
import math
import os
import re
import threading
import time
import weakref
from datetime import datetime, timezone

import numpy as np

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import (Gtk, GLib, Gdk, Gio, GObject, Adw,
                           Pango)                    # noqa: E402

from . import config, measure_build       # noqa: E402
from . import curve_view as cv                      # noqa: E402
from . import decay_view, graph_save, impulse_view, take_plots  # noqa: E402
from . import graph_clipboard, impulse_navigation, take_picker
from . import pw_backend
from . import chantabs                               # noqa: E402
from . import inmeter                                # noqa: E402
from . import knee                                   # noqa: E402
from . import knee_run                               # noqa: E402
from . import level_run                              # noqa: E402
from . import eq                                     # noqa: E402
from . import debug
from .focus import connect_graph_copy, shortcut_blocked
from .gain_scale import GainScale
from .history_controls import add_history_buttons
from .mic_inputs import MicInputs
from .routing import RoutingCard
from .limit_dialog import LimitDialog, prepare_preview_noise
from .canvas_history import LevelMapEdit, TakeEdit, TargetDeletion
from .profiles import TakeCalibration
from .picker import NodeMenu                       # noqa: E402
from . import measure_core as mc                    # noqa: E402
from . import measure_session as ms
from . import sweep_io                 # noqa: E402
from . import measure_prefs                         # noqa: E402


CLEAN_TARGET = 3            # clean takes per channel before "all clean"

# The failures this window is WRITTEN to have: a refusal, a measurement
# error. They are reported to the hand in words and need no traceback.
# Anything else is a defect and gets one on stderr. A Stop is not here:
# it is not a failure, and nothing reports it.
EXPECTED_FAILURES = (sweep_io.MeasureError, sweep_io.RefusalError)

# Where each channel sits on the ring, as a compass angle from the front
# (0 = straight ahead, positive = clockwise toward the right), so a
# speaker is drawn where it physically belongs the way GNOME's speaker
# test lays them out, instead of being spread evenly in channel order.
# LFE has no direction; park it at the bottom. Screen angle = this - 90.
FIT_BANDS = 12
FIT_FLO = 20.0
FMIN_PLOT, FMAX_PLOT = 20.0, 20000.0
# the architect's decree: stop economising pixels down the
# vertical -- one axis has to carry the response AND its
# harmonics fifty decibels below it, and that needs room
FACE_H, ROW_H = 300, 200
LADDER_ROW_H = 26      # one shelf per record on the passport canvas
LADDER_RULE_H = 24     # the rule above the search's rows, and its words
# THE PASSPORT'S VERDICT AS AN ICON beside its words, in libadwaita's
# status colours: the icon names the problem the walk found. Red when
# it is critical -- the rig stopped following (a knee, the very thing
# the fader keeps the takes under), or a hand stopped the walk;
# yellow when it is not -- the capture ran out or the rungs did, and
# linearity above that is left undiagnosed; green for the answer a
# passport is for: the volume reached 100% and the rig still
# followed, linear at any volume. The words carry the meaning
# whatever the colour.
LADDER_ICONS = {
    "knee": ("audio-speakers-symbolic", "error"),
    "asked": ("media-playback-stop-symbolic", "error"),
    "interrupted": ("dialog-warning-symbolic", "warning"),
    "overlap": ("audio-input-microphone-symbolic", "warning"),
    "capture": ("audio-input-microphone-symbolic", "warning"),
    "rungs": ("dialog-warning-symbolic", "warning"),
    "limit": ("media-playback-stop-symbolic", "warning"),
    "knob": ("audio-speakers-symbolic", "success"),
}
# what ended a walk that found no knee, after "no knee detected up to N%"
LADDER_ENDS = {
    "capture": " -- the capture ran out first",
    "overlap": " -- could not confirm the lower microphone range",
    "knob": " -- the volume reached 100% first",
    "rungs": " -- the walk used all its rungs first",
    "limit": " -- stopped at the Sweep Limit",
    "asked": " -- the walk was stopped",
}
# The level button with no row chosen: the search, then the map. It
# said "probe sweeps only" from when a press ran the search alone.
RELEVEL_TIP = ("Find the playback level and build the level map in one pass. "
               "Keep the earpiece and microphone in place throughout. "
               "No takes are recorded.")
LADDER_SPAN_DB = 2.0   # a shelf shows this much either way; beyond it
                       # a line is pinned to the shelf's edge


def _walk_raw_path(session, target):
    """Number actual captures, including repeats and rejected probes.
    A retry may share the same session directory after a refusal.
    """
    if not getattr(session.cfg, "raw_capture_dump", False):
        return None
    channel = re.sub(r"[^\w.+-]+", "_", target)
    for walk in count(1):
        folder = os.path.join(session.outdir, f"walk{walk:02d}-{channel}")
        try:
            os.mkdir(folder)
            break
        except FileExistsError:
            continue
    seq = count(1)

    def path(kind, level, step):
        name = f"{next(seq):03d}-{kind}-step{step:02d}-{float(level)}.wav"
        return os.path.join(folder, name)
    return path


def _walk_step(probes, rungs):
    """Last step on the graph. A repeated sweep shares its rung's number."""
    return max((int(p.get("step") or 0) for p in probes or ()), default=0) + len(rungs or ())


def _resume_hint(level, step=None):
    start = f"Continue with step {step}. " if step is not None else ""
    return (f"{start}The first sweep checks the setup at {level:.2%}. "
            "All saved steps are kept.")


def _interrupted_map_report(target, probes, rows, interruption):
    kind, at, reason = interruption
    last = _walk_step(probes, rows)
    failed = (f"the gain check at step {last}" if kind == "overlap"
              else f"step {last + 1}")
    saved = f"Saved through step {last} ({100 * rows[-1]['level']:.2f}%)"
    return (f"{target}: {saved}",
            f"{target} stopped at {failed} ({100 * at:.2f}%).\n"
            f"{reason}\n\n{saved}. Use Undo to revert this change.\n\n"
            "If the earpiece or microphone moved, start over with no row "
            "selected. Otherwise, select the red Retry row and press the "
            f"level button. {_resume_hint(rows[-1]['level'])}")


def _overlap_map_report(target, probes, rows, level, reason):
    last = _walk_step(probes, rows)
    top = rows[-1]["level"]
    working = (f"Recording level {round(100 * level)}%" if level is not None
               else "Recording level unchanged")
    return (f"{target}: {working} · map to {top:.2%}",
            f"{target} stopped at the gain check on step {last}.\n"
            f"{reason}\n\nSaved through step {last} ({top:.2%} output). "
            f"{working}.\n\nIf the earpiece and microphone stayed in place, "
            "select the last saved step to retry. Otherwise, start over "
            "with no row selected.")


def _walk_callbacks(about_to, raw_path, first=0):
    """Number new steps and keep named repeats with their rung on disk.

    A seating WAV belongs to the last retained rung even though the UI
    displays the check as preparation for the next step.
    """
    current = first

    def announce(v, step):
        nonlocal current
        if isinstance(step, int):
            current = first + step
            step = current
        about_to(v, step)

    def path(kind, level):
        return raw_path(kind, level, current)

    return announce, path if raw_path is not None else None


def _ctrl_down(gesture):
    """True when Ctrl rides this click: add-or-remove, the
    modifier every file manager already taught the hand."""
    return bool(gesture.get_current_event_state()
                & Gdk.ModifierType.CONTROL_MASK)


SPEAKER_NAMES = {
    "FL": "Front Left", "FR": "Front Right", "FC": "Front Center",
    "LFE": "Subwoofer", "RL": "Rear Left", "RR": "Rear Right",
    "SL": "Side Left", "SR": "Side Right",
}


def _speaker_name(key):
    return SPEAKER_NAMES.get(key, key)


def _stride_idx(n, cap=240):
    """Indices for drawing at most ~cap points of an n-point curve.
    Resize-time redraws are Python-loop-bound, every DrawingArea in
    the window repaints on every frame of a drag, and a thumbnail
    cannot show 958 points anyway. The last point always rides."""
    if n <= cap:
        return range(n)
    step = max(1, n // cap)
    idx = list(range(0, n, step))
    if idx[-1] != n - 1:
        idx.append(n - 1)
    return idx


def _ui_path():
    """First existing measurement .ui path (ships in data/, or installed)."""
    for p in config.MEASURE_UI_FILE_CANDIDATES:
        if os.path.exists(p):
            return p
    raise FileNotFoundError(
        "measurement design not found; looked in:\n  "
        + "\n  ".join(config.MEASURE_UI_FILE_CANDIDATES))


def _node_identity(node):
    """A rig's node identity past the usb enumeration tail:
    alsa_input.usb-X_00002-00.analog-stereo and _00003-00 are
    the same instrument replugged."""
    return re.sub(r"_\d+-\d+(?=\.)", "", node or "")


def _pin_targets(builder):
    """In a single column the target card sticks only once the rig scrolls away."""
    page = builder.get_object("single_content")
    section = builder.get_object("target_section")
    space = builder.get_object("target_space")
    adj = builder.get_object("single_scroll").get_vadjustment()

    def place(overlay, child, rect):
        ok, bounds = overlay.compute_bounds(page)
        if not ok:
            return False
        rect.x = 0
        rect.y = max(0, round(adj.get_value() - bounds.get_y()))
        rect.width = overlay.get_width()
        rect.height = space.get_height()
        return True

    # Allocate just the overlay. Changing margins here would make the
    # whole page measure itself again on each scroll event.
    section.connect("get-child-position", place)
    adj.connect("value-changed", lambda *_: section.queue_allocate())
    # Expanding the rig can move the section without changing the scroll
    # offset. GtkViewport emits changed during allocation, so defer this one.
    adj.connect("changed", lambda *_: GLib.idle_add(section.queue_allocate))


def _same_gain(actual, wanted):
    """The fader shows whole percentages. Zero must stay distinct."""
    return (actual == 0) == (wanted == 0) and abs(actual - wanted) < 0.005


class _InputJobs:
    """One writer for the capture card. Start a daemon only when needed."""

    def __init__(self):
        self._lock = threading.Lock()
        self._jobs = deque()

    def submit(self, fn, *args):
        with self._lock:
            self._jobs.append((fn, args))
            if len(self._jobs) > 1:
                return
        pw_backend.in_thread(self._drain)

    def _drain(self):
        while True:
            # Leave the running job at the head so a second submit
            # cannot start a second worker while pw-cli is in flight.
            with self._lock:
                fn, args = self._jobs[0]
            try:
                fn(*args)
            except Exception as e:
                debug.crashed("capture input", e)
            with self._lock:
                self._jobs.popleft()
                if not self._jobs:
                    return


class MeasureWindow(Adw.Window):
    """Measurement wizard for one output sink."""

    def __init__(self, parent, sink_node, sink_desc, edit_pid=None):
        super().__init__()
        self.parent = parent
        self.sink_node = sink_node
        self.sink_desc = sink_desc
        self.edit_pid = edit_pid            # editing this profile
        self.edit_prof = (parent.store.get(edit_pid)
                          if edit_pid else None)
        self.set_title("Edit profile" if edit_pid
                       else "Measure speakers")
        self.set_default_size(1100, 760)  # opens two-column
        self.set_size_request(480, 600)   # the narrow floor
        # NOT modal: GNOME attaches modal transients to the parent
        # and re-centers them on every frame of an interactive
        # resize, so the window fights the pointer. The incremental
        # model needs no modality anyway -- the profile is live and
        # every take is persisted the moment it lands. transient_for
        # stays for stacking.
        self.set_transient_for(parent)
        # The one hazard modality used to mask: closing the MAIN
        # window mid-session would kill this one without teardown,
        # leaving foreign streams muted and the bypass engaged.
        # Close ourselves first (cancelling a sweep if one is in the
        # air), then let the parent go.
        self._parent_close_id = parent.connect(
            "close-request", self._on_parent_close)
        # Client-side modality, the same trick Adw.Dialog plays
        # inside a window: the parent goes insensitive for the
        # session -- input blocked, header buttons included -- while
        # the compositor sees a plain window and leaves the resize
        # alone. Restored on any close.
        parent.set_sensitive(False)

        _born = time.monotonic()
        prepare_preview_noise()
        self.mic_store = measure_prefs.MicProfileStore()
        self.memory = measure_prefs.MeasureMemory()
        # The backend handle is born before anything asks it:
        # sources are read a few lines below, _sink_present later.
        self._pw = pw_backend.backend()
        self._pw_unsub = None
        # An existing profile owns its target list, even when empty.
        prof = self.edit_prof or {}
        self.ch_keys = list(prof.get("ch_keys")
                            or list((prof.get("channels") or {})))
        self.n_ch = len(self.ch_keys)

        _t = time.monotonic()
        # only when there is nothing to read yet. The heartbeat pulls
        # on its own schedule and holds the result, so a second dump
        # here bought freshness measured in one tick and cost 159 ms
        # of the 316 this window took to open -- half of it, for a
        # list the next tick would have corrected anyway.
        if getattr(self._pw, "last_dump", None) is None:
            self._pw.update()
        debug.timing("pw.update (a dump)", _t)
        self.sources = pw_backend.list_capture_entries_from(
            self._pw.sources)
        if not edit_pid:
            # Seed a new profile from named positions. AUX has no
            # spatial meaning until the user assigns a channel.
            self.ch_keys = eq.spatial_targets(
                self._pw_output_channels(self.sink_node))
            self.n_ch = len(self.ch_keys)
        self.cal = {}               # mic capture-channel idx -> cal
        self.mic_ch = 0             # the CARD's width, for the meter
        self.mic_cols = []          # columns this rig has DECLARED
        self.mic_col = None         # the declared column in view
        self.mic_inputs = None
        self._takes_pending = None  # an edit on its way to the file
        self._input_identity = None
        self.mic_of = {}            # sink channel -> analyzed mic ch
        self.session = None         # created on first measure
        self._entered = False
        self._pending_port = None   # an input awaiting its profile
        self._pending_out = None    # an output awaiting its profile
        self._input_jobs = _InputJobs()
        self._pending_graph = None
        self._run_source = self._run_cal = self._run_info = None
        self._busy = False
        self._level_only = False
        self._take_level = 0.0
        # THE TARGET A TAKE OR A LEVEL WALK IS SWEEPING, by name, from
        # the press to the end of the run; None between runs and for a
        # ladder, which plays nothing. Its output is the run's route:
        # the target cannot be removed or moved while it is measured
        # (_measuring).
        self._run_target = None
        self._run_output = None
        self._run_limit = None
        self._sweep_choices = {}     # explicit choices in this window only
        self._sweep_device = None
        self._limit_device = None
        self._limit_dialog = None
        self._mapped_targets = {}
        self._map_pick = None
        # AND THE CAPTURE COLUMN THE RUN LISTENS ON, over the same span:
        # the column that captures a take's or a walk's target, the one
        # a ladder walks. The run's input route: it cannot be taken
        # back while the run listens there (_listening), and the run's
        # target cannot be pointed at another one.
        self._run_col = None
        # ONE STOP FOR THE ONE LONG THING THAT CAN BE RUNNING: only a
        # single job runs at a time (_busy guards that), so the flag
        # means "the hand has asked the running job to stop" and every
        # job clears it as it starts. Born here because a reader must
        # never depend on some other job having run first.
        self._stop_asked = False
        # Why a seating or gain check stopped the walk.
        # It is two frames below the worker that reports, and a
        # refusal there is the one thing the hand has to be told, so
        # it is left here rather than threaded back through a return
        # shape two callers share. Written by _walk_map, read by
        # _measure_worker, cleared where a run is armed.
        self._walk_why = None
        self._loud_ack = False
        # the loud warning is answered ONCE for the window: headphones
        # come off and stay off. The rebuild warning is answered for
        # EVERY walk that carries a choice, because what it destroys
        # is different each time
        self._rebuild_ack = False
        self._canvas_ids = {}       # (target, live rec.id) -> canvas id
        self._canvas_session = None  # one session entry per sitting
        self._mic_gone = False      # selected rig left the graph
        self._sink_gone = False
        self._big = {}              # subject -> (window, area, canvas)
        self._decay_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="decay")
        self._read_range(prof.get("fit_prefs") or {})
        self._spread_driver = None      # LOO verdict, set on refresh
        self._page = None            # selected channel's page widgets
        self._selected_ch = 0        # target the row has selected
        # what a ladder found, per (source node, active route, capture
        # column). The route belongs in the key because a node name
        # does NOT distinguish jacks: a CM106 answers to one node name
        # on both its microphone and its line input, and the knee of
        # one says nothing about the other.
        self._knee = {}
        self.tabs = None             # the shared channel row
        self._inmeter = inmeter.InputMeter()
        self._meter_shown = {}       # column -> the dB the eye sees
        self._meter_tick = None

        _t = time.monotonic()
        self._build_ui()
        debug.timing("_build_ui", _t)
        self.connect("map", lambda *_: self._sync_inmeter())
        self.connect("map", lambda *_: self._sync_input_gain())
        self.connect("unmap", lambda *_: self._inmeter.stop())
        self._select_channel(0)
        self.connect("close-request", self._on_close)
        self.connect("notify::is-active", self._gain_on_focus)
        _t = time.monotonic()
        self._prefill_from_memory()
        debug.timing("_prefill_from_memory", _t)
        _t = time.monotonic()
        self._ensure_session(arm=False, quiet=True)
        debug.timing("_ensure_session", _t)
        _t = time.monotonic()
        self._refresh_all()
        self.name_row.set_position(0)
        self.set_focus(self.tabs.widget(self._key_of(self._selected_ch))
                       or self._add_btn)
        debug.timing("_refresh_all", _t)
        debug.timing("MeasureWindow total", _born)
        self._pw_unsub = self._pw.subscribe(self._on_pw_state)
        self._gain_unsub = self._pw.subscribe_input_levels(self._on_input_levels)
        self._pw.start()
        # Birth reconcile: the backend notifies on CHANGE only, so a
        # home already gone at open would stay un-announced until
        # the graph happens to move -- no banner, no locks, a
        # split state (reachable since the edit opens on an
        # absent home). At idle, so every widget the gone costume
        # touches exists: ordering has bitten this constructor
        # before. Guarded on a non-empty pump; a still-empty pump
        # fills on the first poll, which IS a change and
        # notifies.
        if self._pw.sinks:
            GLib.idle_add(self._on_pw_state, self._pw)

    # ---- layout -----------------------------------------------------------
    def _build_ui(self):
        _t = time.monotonic()
        b = Gtk.Builder.new_from_file(_ui_path())
        debug.timing("Gtk.Builder (the .ui)", _t)
        self.set_content(b.get_object("content"))
        # ---- adaptive layout. Adw.MultiLayoutView owns both
        # arrangements declaratively (narrow single column / wide two
        # independently scrolling columns); the breakpoint only names which one applies.
        # No reparenting in allocation callbacks, no scroller games:
        # the upstream-blessed pattern.
        mlv = b.get_object("mlv")
        bp = Adw.Breakpoint.new(
            Adw.BreakpointCondition.parse("min-width: 940sp"))
        bp.add_setter(mlv, "layout-name", "wide")
        self.add_breakpoint(bp)

        self.gone_banner = b.get_object("gone_banner")
        self.mic_banner = b.get_object("mic_banner")
        self.sink_dd = b.get_object("sink_row")
        self.picker = NodeMenu(b.get_object("sink_row_btn"),
                               self._on_sink_pick,
                                 ellipsis=34)
        self._tame_scroll(self.sink_dd)
        self.picker.select(self.sink_node, self.sink_desc)
        self._refresh_sinks_from(self._pw)
        self.name_row = b.get_object("name_row")
        self.name_row.set_text(
            (self.edit_prof or {}).get("name") or self.sink_desc)
        self.name_row.set_tooltip_text(self.name_row.get_text())
        self.name_row.connect("changed", self._name_input)
        self.name_row.connect("entry-activated", self._commit_name)
        focus = Gtk.EventControllerFocus()
        focus.connect("leave", self._commit_name)
        self.name_row.add_controller(focus)

        self._build_mic_controls(b.get_object("source_row"),
                                 b.get_object("source_row_btn"),
                                 b.get_object("mic_group"))

        _pin_targets(b)
        group = Gio.SimpleActionGroup()
        self.insert_action_group("measure", group)
        self._build_history(b.get_object("header_bar"), group)
        self._build_measure_col(b.get_object("target_row"), group)
        self._build_status()
        b.get_object("report").append(self._status)
        transport = b.get_object("transport")
        for button in (self.relevel_btn, self.play_btn, self.stop_btn):
            transport.append(button)
        ring = b.get_object("ring_host")
        ring.set_orientation(Gtk.Orientation.VERTICAL)
        ring.set_spacing(18)
        ring.append(b.get_object("out_group"))
        # The rig owns the sweep level, including its passport warning.
        # The routing panel below it is the same one as in Main.
        self.level_note = Gtk.Label(xalign=0.0, margin_start=12)
        self.level_note.add_css_class("dim-label")
        self.level_note.add_css_class("caption")
        self.level_note.set_wrap(True)
        self.level_note.set_visible(False)
        level = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        level_row = Gtk.Box(spacing=6)
        level_row.append(self.vol_spin)
        self.level_lock = Gtk.Image(visible=False, css_classes=["dim-label"])
        actions = Gtk.Box(spacing=6, valign=Gtk.Align.START)
        actions.append(self.level_lock)
        level_row.append(actions)
        level.append(level_row)
        level.append(self.level_note)
        # A profile identifies the headphones. A percentage only has
        # meaning on the local device and port where it was chosen.
        self.limit_button = self._pult_btn(
            "pde-sweep-limit-symbolic", "Sweep Limit", self._open_limit)
        self.limit_button.update_property(
            [Gtk.AccessibleProperty.LABEL], ["Sweep Limit"])
        actions.append(self.limit_button)
        self._show_limit(None)
        self.routing = RoutingCard(
            level, self._assign_outputs,
            expanded=bool(self.parent._ui_state.get("measure_routing_card")),
            on_toggled=self._routing_toggled)
        self.routing.remove_css_class("card")  # already inside the Output group
        self.routing.toggle.set_valign(Gtk.Align.START)
        b.get_object("routing_host").set_child(self.routing)
        self._dress_tabs()
        self._map_partial = []
        # A WALK OWNS THE CANVAS FROM THE PRESS, not from its first
        # result. The emptiness of _map_partial cannot say that: a
        # walk that has not produced a rung yet and a window with no
        # walk look identical in it.
        self._walk_live = False
        self._walk_ch = None
        self._walk_keep = None
        self._walk_old = []
        self._walk_probes = []
        self._walk_settled = None
        # THE FADER IS NOT HERE. A capture column is a wire with its
        # own gain -- the hardware says so, a CM106 declaring cvolume
        # and taking 60% and 80% independently -- so the control that
        # sets it belongs in the card that speaks for the column,
        # beside that column's calibration and its working point. This
        # row stays in the ui file and stands empty rather than being
        # deleted, so the mic card keeps its shape if it is ever wanted
        # back.
        b.get_object("gain_host").set_visible(False)
        self._rebuild_map_slots()

        _t = time.monotonic()
        # NO SCROLLER OF ITS OWN. The passport grows a row per record
        # and the takes a row per take, and each layout in the .ui
        # already scrolls them: the narrow one the whole page, the
        # wide one the right column, its bar in the 12 px at the
        # window's edge. A scroller here sat inside that one and took
        # the wheel from it: its bar rode the cards' right edge, its
        # edges cut the cards' shadows, and in the narrow layout it
        # got only the height the cards above it left -- a page's
        # viewport allocates by minimum height, and a scroller's
        # minimum is tiny by design.
        b.get_object("channel_host").append(self._build_page())
        debug.timing("_build_page", _t)
        _t = time.monotonic()
        fa = self._build_fit_area()
        debug.timing("_build_fit_area", _t)
        # The walk needs no hand now. The ring was a Gtk.Fixed, where
        # "next" is undefined, so every neighbour was named by hand --
        # fader, auto-level, into the ring, back out, then the takes
        # card. A ROW is already an order: the tabs walk left to right
        # and hand on to what follows them. His question, and he was
        # right to ask it.
        for side in ("start", "end", "bottom"):
            getattr(fa, "set_margin_" + side)(12)
        fa.set_margin_top(6)
        # always in sight: the range lives on the card, below
        # the fold -- only the take rows tuck away
        self._page["card"].append(fa)

    def _build_mic_controls(self, source_row, source_btn, mic_group):
        # the ROW carries the title and the sensitivity, the BUTTON
        # carries the menu; the ellipsis cap stays so a monster ALSA
        # description never dictates the window's minimum width
        self.source_dd = source_row
        self._source_btn = source_btn
        self.mic_picker = NodeMenu(source_btn,
                                   self._on_mic_pick,
                                   ellipsis=34,
                                     # this row may legitimately hold
                                     # no choice, and an AdwComboRow
                                     # cannot show that by itself
                                     placeholder="Not chosen")
        self.mic_picker.refresh(self.sources)
        self.source_dd.set_sensitive(bool(self.sources))
        self._tame_scroll(self.source_dd)
        self.mic_group = mic_group
        self._recompute_mic()
        self._rebuild_cal_row()

    def _build_history(self, header, group):
        # This is an Adw.Window. Only the two history actions belong here
        # from Main, with the same accelerators and live step descriptions.
        self.undo_btn, self.redo_btn = add_history_buttons(header, "measure")
        shortcuts = Gtk.ShortcutController()
        app = self.parent.get_application()
        for name, source, button in (("undo", self.parent.undo_btn, self.undo_btn),
                                     ("redo", self.parent.redo_btn, self.redo_btn)):
            group.add_action(self.parent.lookup_action(name))
            source.bind_property("tooltip-text", button, "tooltip-text",
                                 GObject.BindingFlags.SYNC_CREATE)
            for accel in app.get_accels_for_action("win." + name):
                shortcuts.add_shortcut(Gtk.Shortcut.new(
                    Gtk.ShortcutTrigger.parse_string(accel),
                    Gtk.CallbackAction.new(self._history_key, name)))
        self.add_controller(shortcuts)

    @staticmethod
    def _history_key(window, _args, name):
        # An entry with an empty undo stack can let the key bubble up.
        # Don't let a second Ctrl+Z undo a routing edit behind it.
        if shortcut_blocked(window):
            return False
        return window.activate_action("measure." + name, None)

    def _build_measure_col(self, row, group):
        """One target strip shared by both measurement layouts."""
        self._target_row = row
        self.tabs, self._more = chantabs.channel_strip(
            row, self._on_tab_pick, targets=True, inline=True)
        pair_box = Gtk.Box(spacing=6, hexpand=True, halign=Gtk.Align.END)
        row.append(pair_box)
        self._add_btn = Gtk.MenuButton(icon_name="tab-new-symbolic",
                                       valign=Gtk.Align.CENTER)
        self._add_btn.add_css_class("flat")
        # Keep this action local to the measurement window.
        pair = Gio.SimpleAction.new("pair-add",
                                    GLib.VariantType.new("s"))
        pair.connect("activate",
                     lambda _a, p: self._add_pair(p.get_string()))
        group.add_action(pair)
        self._del_btn = Gtk.Button(icon_name="window-close-symbolic",
                                   valign=Gtk.Align.CENTER)
        self._del_btn.add_css_class("flat")
        self._del_btn.connect("clicked", lambda _b: self._del_pair())
        pair_box.append(self._del_btn)      # remove, then add
        pair_box.append(self._add_btn)
        self._via = Gtk.Box(spacing=6, valign=Gtk.Align.CENTER)
        self._via_label = Gtk.Label(label="Sweep via", css_classes=["dim-label"])
        self._via.append(self._via_label)
        self._via_output = Gtk.Label()
        self._via.append(self._via_output)
        self._via_picker = Gtk.MenuButton(always_show_arrow=True,
                                          tooltip_text="Choose one output for this sweep")
        self._via.append(self._via_picker)
        self._via_action = Gio.SimpleAction.new_stateful(
            "sweep-via", GLib.VariantType.new("(sss)"),
            GLib.Variant("(sss)", ("", "", "")))
        self._via_action.connect("activate", self._pick_sweep)
        group.add_action(self._via_action)

        self.play_btn = self._pult_btn(
            "media-playback-start-symbolic",
            "Measure the selected channel", self._on_play)
        self.stop_btn = self._pult_btn(
            "media-playback-stop-symbolic", "Stop the sweep",
            self._on_stop)
        self.stop_btn.set_sensitive(False)

        # The faders and auto-level were born inside the ring's method
        # and outlive it: the fader is the sweep's level, auto-level
        # speaks the same language, and the input gain sits where the
        # signal returns. Their vertical shape is the ring's last
        # inheritance -- they become horizontal rows under their own
        # pickers when the picker layout is settled.
        adj = Gtk.Adjustment(lower=0, upper=100, step_increment=1,
                             page_increment=5)
        self.vol_spin = Gtk.Scale(
            orientation=Gtk.Orientation.HORIZONTAL, adjustment=adj)
        self.vol_spin.set_draw_value(True)
        self.vol_spin.set_value_pos(Gtk.PositionType.RIGHT)
        self.vol_spin.set_digits(0)
        self.vol_spin.set_hexpand(True)
        self.vol_spin.set_tooltip_text(
            "Sweep playback level (%). Auto-level sets it; drag to "
            "override if it misses.")
        self._level_drag = None
        self._manual_pairs = set()
        self.vol_spin.connect("state-flags-changed", self._fader_state)
        self.vol_spin.connect("value-changed", self._on_vol_edited)
        self._tame_scroll(self.vol_spin)
        self.vol_spin.set_format_value_func(lambda _, v: f"{v:.0f}%")
        self.gain_spin = GainScale()
        self._gain_drag = None
        self.gain_spin.connect("state-flags-changed", self._fader_state)
        self.gain_spin.connect("value-changed", self._on_gain_edited)
        self._tame_scroll(self.gain_spin)
        self._gain_guard = False
        self._gain_ok = False
        self._gain_seeded = None
        # Working percentages for enabled inputs, keyed like the knee.
        # A graph update may correct the card, never these values.
        self._gain_set = {}
        self._take_gain = None
        # what the pre-flight put on each capture column for the run
        # under way, or None (_assert_capture_gain)
        self._run_gains = None
        self._run_gain_kind = None
        self.relevel_btn = self._pult_btn(
            "pde-level-symbolic", RELEVEL_TIP, self._on_relevel)
        self.relevel_btn.set_halign(Gtk.Align.CENTER)

    def _record_gain_percent(self, key, col):
        """Working gain of the recording input, even on a hidden tab."""
        return self._gain_set.get((*key[:2], col)) if self._gain_ok else 100

    def _sync_gain_reference(self, prof, drift, usable):
        """Compare Record via even when a different input tab is open."""
        target = self._key_of(self._selected_ch)
        col = self.mic_of.get(self._selected_ch)
        key = self._knee_key()
        ref = None
        if key and col is not None and target and target not in drift:
            rec = level_run.passport_of(prof).get(target) or {}
            if rec.get("rungs"):
                ref = level_run.search_gain(rec)
        # Browsing targets must never select an input or set its gain.
        self.gain_spin.set_reference(ref if col == self.mic_col else None, target)
        self.level_lock.set_visible(usable and ref is not None)
        if ref is None or not usable:
            return False
        held = self._record_gain_percent(key, col)
        mismatch = held is not None and held != ref
        self.level_lock.set_from_icon_name(
            "changes-allow-symbolic" if mismatch else "changes-prevent-symbolic")
        hint = f"{target} · {self._mic_labels()[col]} · level map at {ref}% input gain"
        if mismatch:
            hint += ". Sweep level is manual."
        self.level_lock.set_tooltip_text(hint)
        return mismatch

    def _open_limit(self, *_):
        if self._busy or self._limit_dialog is not None or not self._limit_device:
            return
        target = self._key_of(self._selected_ch)
        output = self._mapped_targets.get(target)
        name, pid, device = self.sink_node, self.edit_pid, self._limit_device

        def current():
            return (not self._sink_gone and self.sink_node == name
                    and self.edit_pid == pid and self._limit_device == device
                    and pw_backend.live_device_key(name) == device
                    and self._key_of(self._selected_ch) == target
                    and self._play_map().get(target) == output)

        if not output or not current():
            self._error("Choose a target and check Sweep via before setting a limit.")
            return

        def accept(value, readback=()):
            if current():
                self._save_limit(value, readback)
            else:
                self._error("The output changed. The limit was not saved.")

        self._limit_dialog = LimitDialog(self, device, output, accept)
        self._limit_dialog.present(self)

    def _save_limit(self, value, readback=()):
        device = self._limit_device
        if not device or self._busy or self._sink_gone:
            return
        pid = self._ensure_pid()
        before = self.memory.sweep_setting(pid, device)
        after = value, readback
        if before == after:
            return
        self._commit_name()
        change = measure_prefs.SweepLimitEdit(pid, device, before, after)
        try:
            change.apply(self.mic_store, self.memory, True)
        except OSError as e:
            self._show_limit(device)
            self._error("Could not save the Sweep Limit. %s" % e)
            return
        self.parent._push_history("Change Sweep Limit", change)
        self._show_limit(device)

    def _show_limit(self, device):
        if self._limit_dialog is not None and device != self._limit_device:
            self._limit_dialog.cancel(dismiss=True)
        self._limit_device = device
        value, self._limit_readback = self.memory.sweep_setting(self.edit_pid, device)
        self._limit_percent = value
        self.limit_button.set_sensitive(bool(device) and not self._busy)
        self.limit_button.set_tooltip_text(
            f"Change Sweep Limit ({value}%)" if value else "Set Sweep Limit")
        self.vol_spin.clear_marks()
        if value:
            self.vol_spin.add_mark(value, Gtk.PositionType.BOTTOM, f"{value}%")
        self._loud_ack = False
        self._rebuild_ack = False

    def _sync_level_fader(self):
        """The level fader: the passport's level, locked, while the
        passport fits the rig in this window; the hand's otherwise.

        THIS IS WHAT THE PASSPORT WAS FOR. The takes of one canvas
        share one level -- one sink, one knob -- so the level that may
        be used is the loudest one EVERY channel still follows
        (level_run.working_level), and the tooltip names the channel
        that set it and why. His Origin answers 1.1 dB louder on one
        side than the other, which is the ordinary case rather than a
        corner of it.

        Two earlier cuts locked the fader without computing anything,
        and the second locked it on whatever the pair's memory
        happened to hold -- one per cent, on his machine. A lock whose
        caption claims the map chose the number while the number came
        from somewhere else is worse than no lock at all: it takes the
        control away AND leaves nobody able to say what will play.

        With no map worth reading it stays the operator's, because a
        level nobody measured must not arrive wearing the authority
        of one.

        NOR MAY A MAP OF ANOTHER RIG. A passport walked on another
        output, with another microphone or through another capture
        channel gives a number about a chain that is not on the
        screen, and it used to lock the fader all the same. Then the
        fader is the hand's, as with no map, and the line under it
        says which passport and what differs, until the walk is made
        again. Nothing is refused: what to do about it is his call.
        """
        gone = getattr(self, "_sink_gone", False)
        prof = ((self.parent.store.get(self.edit_pid) or {})
                if self.edit_pid and getattr(self.parent, "store", None)
                else {})
        ppo = ((prof.get("measurement") or {}).get("grid") or {}).get("ppo")
        maps = level_run.maps_of(prof)
        drift = {ch: kinds for ch, kinds in self._passport_drift(prof).items()
                 if ch in maps} if maps else {}
        if self._busy:
            self._sync_gain_reference(prof, drift, False)
            self.vol_spin.set_sensitive(False)
            return
        v, who, why = level_run.working_level(
            maps, ppo, level_run.settled_of(prof))
        note = None
        if v is not None:
            note = level_run.drift_words(
                drift, [k for k in self.ch_keys if k in maps])
        mismatch = self._sync_gain_reference(prof, drift, v is not None and not note)
        self.level_note.set_text(note or "")
        self.level_note.set_visible(note is not None)
        if mismatch:
            # Restore a hand edit across a temporary lock (including Undo).
            # The pair's memory alone can predate this profile. Do not
            # recall an unrelated level on the first move off the mark.
            pair = self.sink_node, self._source_name()
            if pair in self._manual_pairs:
                manual = self.memory.volume_for(*pair)
                if manual is not None:
                    self._set_volume_display(manual)
                    if self.session is not None:
                        self.session.set_level(manual)
        if v is None or note is not None or mismatch:
            self.vol_spin.set_sensitive(not gone)
            self.vol_spin.set_tooltip_text(
                "Sweep playback level (%). Auto-level sets it; drag "
                "to override if it misses.")
            return
        self._set_volume_display(v)
        if self.session is not None:
            self.session.set_level(v)
        self.vol_spin.set_sensitive(False)
        self.vol_spin.set_tooltip_text(
            "Sweep playback level (%%). The loudest level every "
            "channel still follows, read from the maps. %s sets it: "
            "%s. Walk the maps again to change it."
            % (who, {"answer": "its search answered loudest",
                     "knee": "a fine step under its knee",
                     "top": "the loudest rung its map checked"}[why]))

    def _passport_drift(self, prof):
        """Which passports were walked on another rig than the one in
        this window, as level_run.passport_drift says.

        THE RIG IS READ OFF WHAT THE WINDOW ALREADY HOLDS: the output
        it sweeps, the input in the picker and the jack that row stands
        for, and the column each target is heard through. Nothing is
        asked of the graph for it, and the microphone is judged by the
        law the take rows use, so a replugged one is still itself.
        """
        key = self.mic_picker.core.node
        src = self._selected_source() or {}
        base = {"sink": self.sink_node,
                "source": pw_backend.entry_node(key) if key else None,
                "route": (src.get("route") or {}).get("description")}
        now = {k: dict(base, capture_channel=self.mic_of.get(i),
                       output_channel=self._mapped_targets.get(k))
               for i, k in enumerate(self.ch_keys)}
        return level_run.passport_drift(prof, now, rig=_node_identity)

    def _sync_relevel(self):
        """The button says which of the two things it will do.

        A control that does one thing on Tuesday and another on
        Wednesday without saying so is the kind of surprise this
        window has been cured of twice today. With no rung chosen it
        walks the whole map; with one chosen it keeps everything below
        and rebuilds from there, and the icon and the words change
        together.
        """
        btn = getattr(self, "relevel_btn", None)
        if btn is None:
            return
        img = btn.get_child()
        if self._map_pick is None:
            if isinstance(img, Gtk.Image):
                img.set_from_icon_name("pde-level-symbolic")
            btn.set_tooltip_text(RELEVEL_TIP)
            return
        if isinstance(img, Gtk.Image):
            img.set_from_icon_name("pde-map-rebuild-symbolic")
        k = self._pick_rung()
        if k is not None:
            got = self._map_rungs()
            if got and k == len(got):
                btn.set_tooltip_text(_resume_hint(got[-1]["level"], self._map_pick))
                return
            btn.set_tooltip_text(
                "Remeasure the rung at %d%% and all higher rungs. "
                "Keep the original search result and %d lower rung(s). "
                "For a fresh search, click the selected row again to clear it first."
                % (round(100.0 * got[k]["level"]) if k < len(got) else 0, k))
            return
        st = self._pick_step()
        btn.set_tooltip_text(
            "Resume the search from step %d: the %d step(s) before it "
            "are kept and replayed to the search without a sound, the "
            "search goes on from there, and the map is walked again"
            % (st, st - 1))

    def _arm_walk(self, level_only):
        """Hand the canvas to the walk, before a sound is played.

        WHAT SURVIVES THE PRESS IS WHAT IS DRAWN, from the press. The
        canvas used to keep the whole old map until the first new rung
        landed -- a sweep and a half of looking at a picture the
        button had already thrown away, and 0331 spends the chosen
        rung here, so even the fading of the doomed rungs went with
        it.

        AND THE FRAME IS ASKED FOR HERE TOO, which is what 0336 left
        out and the field found at once: the state changed and nothing
        told the widget, so the picture still waited for the first
        rung to arrive and call queue_draw on its way past. Setting
        what a canvas shows in one place and repainting it in another
        is the same fault the floor strip had, and the cure is the
        same -- the two live together.
        """
        if not level_only:
            return
        # INDEX ZERO IS A CHOICE, and `if keep:` read it as no choice
        # at all. Marking the lowest rung means "keep none of them",
        # and it was answered as "nobody marked anything": the choice
        # was never spent, so every rung above it stayed faded for the
        # whole walk against a ladder that no longer had them -- and
        # the same falsy zero sent the rebuild into a level search it
        # had no business running.
        # THE CHOICE WAS MADE ON WHAT THE CANVAS SHOWED, and the rows
        # it showed are read here before anything below changes what
        # the canvas shows -- the slot's meaning and the probes a
        # resumed search keeps both come from that picture.
        keep = self._pick_rung()
        st = self._pick_step()
        shown = self._ladder_probes()
        self._walk_keep = keep
        # A WALK BELONGS TO ONE CHANNEL. Its probes, its rungs so far
        # and its announce used to hang on the window, and the canvas
        # of whichever channel was on screen wore them: after a walk
        # on FL, the FR tab showed FL's search under FR's own rungs
        # until the next press. What the walk left on disk was always
        # that channel's; only the picture was borrowed.
        self._walk_ch = self._key_of(self._selected_ch)
        # A SEARCH RESUMED FROM A STEP keeps the probes before it:
        # they are replayed to the controller, not to the room, and
        # they stay on the canvas as what they are -- records.
        self._walk_replay = (level_run.probes_before(shown, st)
                             if st is not None else [])
        # A rebuild skips the search. Keep its answer with its probes
        # so working_level cannot fall back to the top of the rebuilt map.
        self._walk_probes = list(shown if keep is not None else self._walk_replay)
        self._walk_settled = (self._ladder_record().get("settled")
                              if keep is not None else None)
        # A FRESH SEARCH STARTS WITH AN EMPTY BAND. Until its first
        # probe lands the canvas used to fall back to the record and
        # show the LAST search's probes under a new one's announce,
        # which read as the search doing nothing. A rebuild from a
        # rung never searches and keeps the record's probes, as it
        # keeps the rest; a search resumed from a step starts with
        # the steps it kept.
        self._probes_fresh = keep is None
        self._walk_phase = None
        self._walk_old = self._map_rungs()
        self._map_partial = (
            level_run.rolled_back(self._walk_old, keep)
            if keep is not None else [])
        self._walk_live = True
        # SPENT AT THE PRESS, wherever it points. It has done its work
        # the moment the doomed rungs are dropped, which is here.
        self._map_pick = None
        self._rebuild_ack = False
        self._sync_relevel()
        self._ladder_repaint()

    def _map_live(self, rungs):
        """The rungs a walk has taken SO FAR, for drawing.

        They are not on disk and they are not a map yet -- the walk
        may still be stopped or refuse to be built on -- so they live
        for the length of the walk and no longer. What they buy is the
        minute a hand used to spend watching a blank canvas and a
        status line, unable to see a rung go wrong until every rung
        was already spent.
        """
        self._map_partial = list(rungs or [])
        self._map_announce = None
        return self._ladder_repaint()

    def _map_rungs(self):
        """This channel's rungs, quietest first, as they stand on
        disk."""
        store = getattr(self.parent, "store", None)
        prof = (store.get(self.edit_pid)
                if store is not None and self.edit_pid else None)
        keys = self.ch_keys or []
        if not (0 <= self._selected_ch < len(keys)):
            return []
        # A WALK IN PROGRESS OUTRANKS WHAT IS ON DISK, for as long as
        # it runs and on its own channel: the canvas should show the
        # rungs being taken, not the ones the last walk left.
        got = (self._map_partial
               if self._busy and self._walk_live and self._walk_here()
               else level_run.maps_of(prof or {})
               .get(keys[self._selected_ch]))
        return sorted(got or [], key=lambda r: r["level"])

    @staticmethod
    def _wrapped(cr, text, width):
        """Break text to fit a width. Cairo has no idea what a line
        is, so a sentence written straight out runs off the canvas and
        is simply cut -- which is what happened to the one explaining
        why the canvas was empty."""
        out, line = [], ""
        for word in text.split():
            trial = (line + " " + word).strip()
            if line and cr.text_extents(trial)[4] > width:
                out.append(line)
                line = word
            else:
                line = trial
        if line:
            out.append(line)
        return out

    def _probe_judged(self, p):
        # THE PROBE LANDS ON THE CANVAS AS IT IS JUDGED, not when the
        # whole search returns: a row below the rule, with its curve,
        # the moment its sweep is over -- the same rhythm the rungs
        # keep above it
        self._walk_probes = list(getattr(self, "_walk_probes", None) or []) \
            + level_run.probe_records([p])
        self._ladder_repaint()
        return False

    def _ladder_record(self):
        """This channel's passport record on disk, or {}."""
        store = getattr(self.parent, "store", None)
        prof = (store.get(self.edit_pid)
                if store is not None and self.edit_pid else None) or {}
        book = prof.get(level_run.PASSPORT) or {}
        keys = self.ch_keys or []
        if not (0 <= self._selected_ch < len(keys)):
            return {}
        return book.get(keys[self._selected_ch]) or {}

    def _build_ladder_card(self):
        """The passport, drawn: every sweep of one command on one canvas.

        ABOVE THE RULE, THE GRAPH -- the rungs by level, loudest on top,
        each row that rung against the one below it minus what the
        step asked for: the dynamic-linearity picture read one step at
        a time. The base row, which has no step below it, is the pair:
        the base's two sweeps against each other, the walk's own
        scale. BELOW THE RULE, WHAT IS NOT THE GRAPH: the search's
        probes, the same reading in the order the search played them
        -- each against the probe before it. Both bands are shelves --
        a row per record, equal height, the level a label and not a
        coordinate -- so nothing bunches where the search dwelt.

        EVERY ROW CARRIES ITS SLOT NUMBER, one sequence for the whole
        command: the probes as they were played, then the rungs
        climbing. A chosen row tells the hand what a rebuild from it
        keeps and replays, in numbers rather than in heights.

        TWO STATES OF A LINE: dashed while the sweep is announced and
        playing, black once it is a record -- a probe's as a rung's. A
        probe's line was grey, from when it was its curve against the
        nearest rung, drawn late and rewritten as the ladder climbed;
        since the search is read against itself it is a record like a
        rung's, and the grey only hid the choice below the rule. The
        chosen row's line is blue, and the lines of the slots after it
        fade, above the rule and below it alike.

        THIS IS THE WALK'S ONLY PICTURE. The fan in the level card and
        the search's strip of dots drew the same rungs and the same
        probes with less said about them, and went once this canvas
        had been looked at in the field.
        """
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        for side in ("top", "bottom", "start", "end"):
            getattr(box, "set_margin_" + side)(12)
        # Give the channel, icon and caption one tooltip target, including
        # older maps with a measured range but no stop icon.
        self._ladder_status = Gtk.Box(spacing=6, hexpand=True)
        self.ladder_title = Gtk.Label(xalign=0.0)
        self.ladder_title.add_css_class("heading")
        self.ladder_icon = Gtk.Image(
            accessible_role=Gtk.AccessibleRole.PRESENTATION)
        self.ladder_icon.set_visible(False)
        self._ladder_mark = None        # the LADDER_ICONS key it shows
        self.ladder_word = Gtk.Label(xalign=0.0,
                                      css_classes=["dim-label", "caption"])
        # Keep the full verdict available to screen readers.
        self._ladder_status.connect(
            "notify::tooltip-text",
            lambda row, _prop: self.ladder_word.update_property(
                [Gtk.AccessibleProperty.DESCRIPTION], [row.get_tooltip_text() or ""]))
        self._ladder_status.append(self.ladder_title)
        self._ladder_status.append(self.ladder_icon)
        self._ladder_status.append(self.ladder_word)
        # On narrow windows only the routing can wrap. Keep Delete at
        # the top trailing edge, even when it would wrap on its own.
        heading = Gtk.Box(spacing=12)
        routes = Adw.WrapBox(child_spacing=12, line_spacing=6, hexpand=True)
        heading.append(routes)
        routes.append(self._ladder_status)
        routes.append(self._via)
        via = Gtk.Box(spacing=6)
        self._record_label = Gtk.Label(label="Record via", css_classes=["dim-label"])
        via.append(self._record_label)
        self._record_input = Gtk.Label(css_classes=["heading"])
        via.append(self._record_input)
        via.append(Gtk.Image(icon_name="go-next-symbolic"))
        self._record_link = Gtk.Button(child=via, css_classes=["flat"])
        self._record_link.connect("clicked", self._focus_input)
        routes.append(self._record_link)
        self._delete_map = Gtk.Button(icon_name="user-trash-symbolic",
                                      css_classes=["flat"], visible=False,
                                      valign=Gtk.Align.START,
                                      tooltip_text="Delete Level Map")
        self._delete_map.connect("clicked", self._on_delete_map)
        heading.append(self._delete_map)
        box.append(heading)
        self.ladder_area = Gtk.DrawingArea(has_tooltip=True)
        self.ladder_area.connect("query-tooltip", self._ladder_tooltip)
        self.ladder_area.set_hexpand(True)
        self.ladder_area.set_content_height(LADDER_ROW_H * 4 + 60)
        self.ladder_area.set_draw_func(self._draw_ladder)
        pick = Gtk.GestureClick()
        pick.set_button(1)
        pick.connect("released", self._on_ladder_pick)
        self.ladder_area.add_controller(pick)
        box.append(self.ladder_area)
        self._map_announce = None
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        card.add_css_class("card")
        card.append(box)
        return card

    def _ladder_repaint(self):
        area = getattr(self, "ladder_area", None)
        if area is None:
            return False
        walking = self._walk_live and self._walk_here()
        self._delete_map.set_sensitive(not walking)
        self._delete_map.set_visible(not walking and bool(self._map_rungs()))
        rows = self._ladder_rows()
        area.set_content_height(LADDER_ROW_H * max(4, len(rows) + 1) + 60)
        area.queue_draw()
        self._show_ladder_heading()
        return False

    def _ladder_announce(self, level, what):
        self._map_announce = (level, what)
        self._ladder_repaint()
        return False

    def _walk_here(self):
        """Whether the walk -- running, or the last one -- is this
        channel's. Its live state is shown on its own canvas only;
        every other channel reads its record."""
        return self._walk_ch is not None and self._walk_ch == self._key_of(self._selected_ch)

    def _ladder_probes(self):
        live = getattr(self, "_walk_probes", None) if self._walk_here() \
            else None
        if live or (getattr(self, "_probes_fresh", False)
                    and self._walk_here()):
            return list(live or [])
        return list(self._ladder_record().get("probes") or [])

    @staticmethod
    def _ladder_labels(records, *extra_levels):
        """Use the passport's precision only where whole percentages collide."""
        levels = [float(r.get("level") or 0) for r in records]
        levels.extend(v for v in extra_levels if v is not None)
        groups = {}
        for level in levels:
            # Announcements carry the unrounded request. A repeat at the
            # same recorded level must not count as a different setting.
            value = round(level, 4)
            groups.setdefault(round(100 * value), {})[level] = value
        labels = {}
        for percent, group in groups.items():
            precise = len(set(group.values())) > 1
            for level, value in group.items():
                number = (f"{100 * value:.2f}".rstrip("0").rstrip(".")
                          if precise else str(percent))
                labels[level] = number + "%"
        return labels

    def _ladder_rows(self):
        """Every row of the canvas, top to bottom, as
        (kind, slot, level, row, label, note). A "retry" has a slot
        but no level or reading. Rungs are numbered after the last
        probe, in level order, so the sequence is the command's.
        """
        rungs = self._map_rungs()
        probes = sorted(self._ladder_probes(),
                        key=lambda p: float(p.get("level") or 0.0))
        steps = (self._map_steps(rungs) if len(rungs) >= 2
                 else [[None] * len(r.get("mag_db") or []) for r in rungs])
        first = max((int(p.get("step") or 0) for p in probes), default=0)
        here = self._walk_here()
        ann = getattr(self, "_map_announce", None) if here else None
        searching = here and getattr(self, "_walk_phase", None) == "search"
        # Include the cap before playing the penultimate rung so its
        # label need not change when the final short step is announced.
        limit = getattr(self, "_run_limit", None) if here and self._walk_live else None
        labels = self._ladder_labels(rungs, ann[0] if ann and not searching else None,
                                     limit.maximum if limit else None)
        out = []
        for k in range(len(rungs) - 1, -1, -1):
            r = rungs[k]
            slot = first + k + 1
            row = steps[k] if k < len(steps) else None
            label = "%s (%d)" % (labels[r["level"]], slot)
            if k == 0:
                # THE BASE ROW IS THE PAIR. It has no step below it to
                # be read against, so it drew nothing and its shelf
                # showed only its own zero line. The disagreement of
                # two sweeps at the same gain is the walk's own scale:
                # every line above is believed only where it
                # clears this. So that is the base's line, and its
                # number on the right is that scatter.
                sc = r.get("scatter_db")
                row = list(sc) if sc else None
                label += " pair"
            elif ("overlap_offset_db" in r or
                  (k + 1 < len(rungs) and rungs[k + 1].get("capture_offset_db", 0)
                   > r.get("capture_offset_db", 0))):
                # Older maps put the accepted offset only on the next rung.
                label += " pair"
            out.append(("rung", slot, float(r["level"]), row, label, None))
        # Reserve the chosen row until its first reading arrives. The
        # setup sweep uses the saved level, but that row stays intact.
        resuming = (here and self._walk_live and rungs
                    and len(rungs) == getattr(self, "_walk_keep", None))
        if resuming and (ann is None or ann[1] == "seating"):
            slot = first + len(rungs) + 1
            out.insert(0, ("announce", None, None, None, f"Step {slot}",
                           "Check" if ann else "Waiting"))
        elif ann is not None and not searching:
            lv, what = ann
            if what == "overlap":
                # A rebuild can repeat a *kept* rung on the new range.
                # Replace that row for the duration of its second sweep.
                out = [item for item in out if round(item[2], 4) != round(lv, 4)]
            label = f"{labels[lv]} ({what})" if isinstance(what, int) else labels[lv]
            row = ("announce", None, float(lv), None, label,
                   what if isinstance(what, str) else "playing")
            at = 0
            while at < len(out) and out[at][2] > lv:
                at += 1
            out.insert(at, row)
        elif (rungs and rungs[-1].get("stopped_by") == "interrupted"
              and not (here and self._walk_live)):
            # Only the canvas has this extra slot. Its rung index is
            # len(rungs), so a rebuild keeps the entire measured prefix.
            # A gain check may have failed on the last saved step. The
            # walk decides the next level after checking the seating.
            slot = first + len(rungs) + 1
            out.insert(0, ("retry", slot, None, None, f"Next ({slot})", "Retry"))
        n_up = len(out)
        self._ladder_split = n_up    # the rule goes after this many rows
        # THE SEARCH IS READ AGAINST ITSELF: each probe against the
        # probe played before it, the step it asked for subtracted --
        # the arithmetic the rungs use above the rule, in the order
        # the search was played rather than by level. A probe used to
        # be read against the nearest RUNG by level, and a search
        # runs before there is any rung: six sweeps went out and the
        # band below the rule showed six labelled shelves and no
        # line, until the base landed and every probe appeared at
        # once. And as the ladder climbed, the nearest rung changed
        # and the probes' lines rewrote themselves underneath the
        # hand. Read against its own neighbour a probe draws the
        # moment it is judged and never changes afterwards. The first
        # probe has no neighbour and draws nothing, as the base did.
        by_step = sorted(probes, key=lambda p: int(p.get("step") or 0))
        read = dict(zip((int(p.get("step") or 0) for p in by_step),
                        self._map_steps(by_step)))
        labels = self._ladder_labels(probes, ann[0] if ann and searching else None)
        for p in reversed(probes):
            lv = float(p.get("level") or 0.0)
            step = int(p.get("step") or 0)
            out.append(("probe", step, lv, read.get(step),
                        "(%d) %s" % (step, labels[lv]),
                        p.get("verdict")))
        if ann is not None and searching:
            # THE SEARCH'S ANNOUNCE LIVES BELOW THE RULE, among the
            # probes by level: a probe about to be played is not a rung
            # and was drawn as one, in the graph's band, with the old
            # probes sitting untouched underneath it
            lv, what = ann
            row = ("announce", None, float(lv), None, labels[lv],
                   what if isinstance(what, str) else "playing")
            at = n_up
            while at < len(out) and out[at][2] > lv:
                at += 1
            out.insert(at, row)
        return out

    def _ladder_tooltip(self, area, _x, y, keyboard, tooltip):
        if keyboard:
            return False
        for top, text in getattr(self, "_ladder_tips", {}).items():
            if top <= y < top + LADDER_ROW_H:
                rect = Gdk.Rectangle()
                rect.x, rect.y = 0, top
                rect.width, rect.height = area.get_width(), LADDER_ROW_H
                tooltip.set_tip_area(rect)
                tooltip.set_text(text)
                return True
        return False

    def _draw_ladder(self, _area, cr, w, h):
        rows = self._ladder_rows()
        self._ladder_tips = {}
        ml, mr, mt = 70, 48, 8
        pw_ = max(1, w - ml - mr)
        cr.set_font_size(10)
        # THE VERDICT IS WRITTEN WHEN THE RECORD IS READ, here, not at
        # a refresh that may run before the profile is bound
        self._show_ladder_heading()
        if not rows:
            cr.set_source_rgba(0.5, 0.5, 0.5, 0.85)
            cr.move_to(ml, mt + 24)
            cr.show_text("no level map for this channel yet")
            self._ladder_geom = ([], None)
            return
        lo, hi = math.log10(FMIN_PLOT), math.log10(FMAX_PLOT)
        grid = (((self.parent.store.get(self.edit_pid) or {})
                 .get("measurement", {}).get("grid") or {})
                if self.edit_pid else {})
        g_lo = float(grid.get("f_lo") or FMIN_PLOT)
        ppo = float(grid.get("ppo") or 96.0)

        # A pending repeat may replace a row. Never compare across it,
        # or use the base pair's scatter as an ordinary step.
        base = self._ladder_first() + 1
        steps = {r[1]: r[3] for r in rows if r[0] == "rung"}
        checks = {}
        for slot, step in steps.items():
            if slot <= base:
                continue
            i = level_run.reversal_bin(step, steps.get(slot + 1), steps.get(base), ppo)
            if i is not None:
                freq = g_lo * 2.0 ** (i / ppo)
                checks[slot] = (f"Check step ({slot}) near {freq:.0f} Hz. "
                                f"The change reverses at ({slot + 1}).")

        def px(i):
            fhz = g_lo * 2.0 ** (i / ppo)
            return ml + (math.log10(max(fhz, 1e-6)) - lo) / (hi - lo) * pw_

        n_up = getattr(self, "_ladder_split", len(rows))
        field_h = LADDER_ROW_H * len(rows) + (LADDER_RULE_H
                                              if n_up < len(rows) else 0)
        cr.set_source_rgba(0.5, 0.5, 0.5, 0.08)
        cr.rectangle(ml, mt, pw_, field_h)
        cr.fill()
        cr.set_source_rgba(0.5, 0.5, 0.5, 0.25)
        cr.set_line_width(1)
        for fhz in (100, 1000, 10000):
            gx = ml + (math.log10(fhz) - lo) / (hi - lo) * pw_
            cr.move_to(round(gx) + 0.5, mt)
            cr.line_to(round(gx) + 0.5, mt + field_h)
            cr.stroke()
        pick = self._map_pick
        y = mt
        rule_y = None
        scale = (LADDER_ROW_H / 2.0 - 2) / LADDER_SPAN_DB
        for idx, (kind, slot, _lv, row, label, note) in enumerate(rows):
            if idx == n_up and idx < len(rows):
                # the rule, then the band that is not the graph
                cr.set_source_rgba(0.5, 0.5, 0.5, 0.6)
                cr.set_line_width(1)
                cr.move_to(4, y + 6.5)
                cr.line_to(w - 4, y + 6.5)
                cr.stroke()
                cr.set_source_rgba(0.5, 0.5, 0.5, 0.85)
                cr.move_to(ml, y + 18)
                cr.show_text("not the graph: the search, and the sweeps "
                             "that serve it")
                rule_y = y
                y += LADDER_RULE_H
            mid = y + LADDER_ROW_H / 2.0
            # THE CHOICE, ON THE ROWS. The chosen slot's row is tinted
            # and every later slot -- what a rebuild from it re-records
            # -- is faded, so what the click means is visible where
            # the click landed. On a probe that is the rest of the
            # search and the whole ladder.
            chosen = pick is not None and slot == pick
            gone = pick is not None and slot is not None and slot > pick
            if chosen:
                cr.set_source_rgba(0.20, 0.45, 0.85, 0.12)
                cr.rectangle(ml, y, pw_, LADDER_ROW_H)
                cr.fill()
            cr.set_source_rgba(0.5, 0.5, 0.5, 0.18)
            cr.set_line_width(1)
            cr.move_to(ml, mid + 0.5)
            cr.line_to(ml + pw_, mid + 0.5)
            cr.stroke()
            cr.set_source_rgba(0.35, 0.35, 0.35, 0.3 if gone else 0.95)
            cr.move_to(4, mid + 3.5)
            # A fractional level with a pair marker can exceed the gutter.
            width = cr.text_extents(label).x_advance
            if width > ml - 6:
                cr.save()
                cr.set_font_size(10 * (ml - 6) / width)
                cr.show_text(label)
                cr.restore()
            else:
                cr.show_text(label)
            if kind in ("announce", "retry"):
                if kind == "retry":
                    cr.set_source_rgba(0.85, 0.16, 0.18, 0.35 if gone else 1.0)
                    self._ladder_tips[y] = (
                        f"Interrupted. No data for step {slot}.\n"
                        f"Select this row to keep all steps through {slot - 1} "
                        "and continue after a seating check.")
                else:
                    cr.set_source_rgba(0.20, 0.45, 0.85, 0.9)
                cr.set_dash([4.0, 3.0])
                cr.set_line_width(1.2)
                cr.move_to(ml, mid)
                cr.line_to(ml + pw_, mid)
                cr.stroke()
                cr.set_dash([])
                cr.move_to(ml + pw_ + 4, mid + 3.5)
                cr.show_text(note or "playing")
            elif row is None or not any(v is not None for v in row):
                cr.set_source_rgba(0.5, 0.5, 0.5, 0.85)
                cr.move_to(ml + pw_ + 4, mid + 3.5)
                cr.show_text(note or "-")
            else:
                if chosen:
                    cr.set_source_rgba(0.16, 0.40, 0.85, 1.0)
                else:
                    cr.set_source_rgba(0.12, 0.12, 0.12, 0.3 if gone else 0.95)
                cr.set_line_width(1.0)
                pen = False
                for i, v in enumerate(row):
                    if v is None:
                        pen = False
                        continue
                    vy = mid - max(-LADDER_SPAN_DB,
                                   min(LADDER_SPAN_DB, v)) * scale
                    (cr.line_to if pen else cr.move_to)(px(i), vy)
                    pen = True
                cr.stroke()
                vals = [v for v in row if v is not None]
                rms = math.sqrt(sum(v * v for v in vals) / len(vals))
                cr.set_source_rgba(0.5, 0.5, 0.5, 0.95)
                cr.move_to(ml + pw_ + 4, mid + 3.5)
                value = f"{rms:.2f}"
                if kind == "rung" and slot == base:
                    self._ladder_tips[y] = f"Base pair scatter · {value} dB RMS"
                elif kind == "rung":
                    tip = (f"Response shape change from ({slot - 1}) to ({slot}) "
                           f"· {value} dB RMS\nOverall level change removed.")
                    if slot in checks:
                        cr.set_source_rgba(0.78, 0.42, 0.05, 0.95)
                        cr.show_text("!")
                    # Cairo's toy text API may lack a Greek fallback.
                    x = ml + pw_ + 9
                    cr.move_to(x, mid + 3.5)
                    cr.line_to(x + 3.5, mid - 3.5)
                    cr.line_to(x + 7, mid + 3.5)
                    cr.close_path()
                    cr.stroke()
                    cr.move_to(x + 10, mid + 3.5)
                    check = checks.get(slot) or checks.get(slot - 1)
                    self._ladder_tips[y] = tip + ("\n" + check if check else "")
                cr.show_text(note or value)
            y += LADDER_ROW_H
        cr.set_source_rgba(0.5, 0.5, 0.5, 0.8)
        for fhz, txt in ((20, "20"), (100, "100"), (1000, "1k"),
                         (10000, "10k"), (20000, "20k")):
            gx = ml + (math.log10(fhz) - lo) / (hi - lo) * pw_ + 2
            gx = min(gx, ml + pw_ - cr.text_extents(txt).x_advance)
            cr.move_to(gx, h - 6)
            cr.show_text(txt)
        self._ladder_geom = (rows, rule_y)

    def _show_ladder_heading(self):
        """The channel, the verdict and its icon, each set only when it
        changes: the draw calls this, and a set text relayouts the
        card -- a relayout must not chase its own tail."""
        name = self._key_of(self._selected_ch) or ""
        output = (self._ladder_record().get("conditions") or {}).get("output_channel")
        walking = self._walk_live and self._walk_here()
        if walking:
            output = self._run_output
        if output and output != name:
            name += " · " + output
        if self.ladder_title.get_text() != name:
            self.ladder_title.set_text(name)
        if walking and self._map_announce and self._map_announce[1] == "seating":
            word, mark, tip = "Setup check", None, f"Checking at {self._map_announce[0]:.2%}"
        else:
            word, mark, tip = self._ladder_verdict(self._map_rungs())
        if self.ladder_word.get_text() != word:
            self.ladder_word.set_text(word)
        # Sweep via can change without remeasuring the displayed map.
        if output:
            channel = ("Measuring via " if walking else "Measured via ") + output
            tip = channel + "\n" + tip if tip else channel
        if self._ladder_status.get_tooltip_text() != tip:
            self._ladder_status.set_tooltip_text(tip)
        # BY THE VERDICT, NOT BY THE ICON'S NAME: a knee and a volume
        # that reached 100% share the loudspeaker and differ by colour
        if self._ladder_mark != mark:
            self._ladder_mark = mark
            for t in ("error", "success", "warning"):
                self.ladder_icon.remove_css_class(t)
            if mark:
                icon, tone = LADDER_ICONS[mark]
                self.ladder_icon.set_from_icon_name(icon)
                self.ladder_icon.add_css_class(tone)
            else:
                self.ladder_icon.clear()
            self.ladder_icon.set_visible(mark is not None)

    def _ladder_verdict(self, rungs):
        """Report the knee, or how far the walk got without detecting one
        and why it stopped. (caption, mark, tooltip): mark is a LADDER_ICONS
        key -- "knee", or what ended a walk that found none -- or None
        while no end is written.

        The walk writes what stopped it on its loudest rung
        (level_run.map_state), and the sentence used to blame the
        capture whatever it was: a walk that reached the top of the
        volume, used up its rungs or was stopped read the same. A map
        written before the walk wrote its end gets no reason: what is
        not known is not claimed."""
        if rungs and rungs[-1].get("stopped_by") == "interrupted":
            top = 100 * rungs[-1]["level"]
            return (f"partial to {top:.0f}%", "interrupted",
                    f"Measurement interrupted. Saved through {top:.2f}%.\n"
                    "If nothing moved, select the red Retry row to keep all saved "
                    "steps and continue.\nAfter repositioning, start over with no row selected.")
        if len(rungs) < 2:
            if rungs and rungs[-1].get("stopped_by") == "overlap":
                return ("gain unverified", "overlap",
                        "Could not match the two microphone gains")
            if rungs and rungs[-1].get("stopped_by") == "limit":
                return ("Sweep Limit", "limit",
                        "Sweep Limit reached before a second rung")
            return "", None, None
        ppo = ((((self.parent.store.get(self.edit_pid) or {})
                 .get("measurement", {}).get("grid") or {}).get("ppo"))
               if self.edit_pid else None)
        end = level_run.map_state(rungs)[1]
        if end not in LADDER_ENDS:
            end = None
        labels = self._ladder_labels(rungs)
        knee = level_run.knee_of(rungs, ppo=ppo)
        if knee is not None:
            # The walk can continue past the knee. Its last rung need
            # not be the first one that failed the linearity check.
            failed = next(r["level"] for r in rungs if r["level"] > knee)
            caption = "knee at " + labels[knee]
            tip = (f"The knee is at {labels[knee]}, one step before the first "
                   f"failed linearity check ({labels[failed]}).")
            if end:
                tip += f"\nMeasured to {labels[rungs[-1]['level']]}{LADDER_ENDS[end]}."
            return caption, "knee", tip
        top = level_run.linear_top(rungs, ppo=ppo)
        if top is None:
            return "", None, None
        caption = "up to " + labels[top]
        tip = "no knee detected " + caption + LADDER_ENDS.get(end, "")
        return caption, end, tip

    def _ladder_first(self):
        """How many slots the search holds: the last probe's step."""
        return max((int(p.get("step") or 0)
                    for p in self._ladder_probes()), default=0)

    def _ladder_k(self, slot):
        """A rung's slot number back to its index in the map."""
        return slot - self._ladder_first() - 1

    def _pick_rung(self):
        """Number of rungs to keep, including all of them for Retry.
        None means no selection or a search probe."""
        pick = self._map_pick
        if pick is None or pick <= self._ladder_first():
            return None
        return self._ladder_k(pick)

    def _pick_step(self):
        """The chosen slot as a search step, or None when nothing is
        chosen or a rung is."""
        pick = self._map_pick
        if pick is None or pick > self._ladder_first():
            return None
        return pick

    def _map_output_changed(self):
        """A partial walk would keep probes from the previous output."""
        key = self.ch_keys[self._selected_ch]
        prof = {level_run.PASSPORT: {key: self._ladder_record()}}
        return "output" in self._passport_drift(prof).get(key, ())

    def _on_ladder_pick(self, _g, _n, _x, y):
        """A row chosen on the canvas is the slot to rebuild from.

        THE CHOICE IS A SLOT, not a rung: the passport is one command
        -- the search's probes, then the pair, then the rungs -- and
        what a rebuild does is re-record the chosen slot and every
        slot after it. On a rung that is the ladder above it; on a
        probe it is the rest of the search, resumed from that step
        with the probes before it replayed to the controller, and
        then the whole ladder -- every rung is a later slot than any
        probe. The same operation, wherever it starts.
        """
        if self._busy:
            return
        rows, rule_y = getattr(self, "_ladder_geom", ([], None))
        rows = rows or []
        # THE ROWS BELOW THE RULE ARE DRAWN LOWER BY ITS HEIGHT, and the
        # pick counted them as if the rule were not there: a click on
        # a row below it picked its neighbour, and the last row could
        # not be picked at all. A click on the rule picks nothing.
        top = 8
        if rule_y is not None and y >= rule_y:
            if y < rule_y + LADDER_RULE_H:
                return
            top += LADDER_RULE_H
        idx = int((y - top) // LADDER_ROW_H)
        if not 0 <= idx < len(rows) or rows[idx][0] not in ("rung", "probe", "retry"):
            return
        slot = rows[idx][1]
        if slot is None:
            return
        if self._map_output_changed():
            self._say("This map used another output. Measure the full map "
                      "or select the original output.")
            return
        self._map_pick = None if self._map_pick == slot else slot
        self._sync_relevel()
        self._ladder_repaint()

    def _map_steps(self, rungs):
        """Each rung against the one below it, minus what the step
        delivered.

            line_k(f) = (mag_k(f) - mag_k-1(f)) - asked_db(k-1, k)

        asked_db is the step as the verdict reads it: the rise of the
        rung's own curve, the median over the bins both rungs heard,
        the knob's ratio only where no curve can speak. Zero means the
        rung's curve moved here by what it moved as a whole; a line
        below zero lost that much of it at that frequency.

        NO REFERENCE RUNG, AND THAT IS THE POINT. Every previous
        picture subtracted one chosen recording from all the others --
        the quietest, then a blend of the quietest pair, then a median
        of all -- and whatever was in the chosen one, or wherever the
        chosen one sat, went into every line. Five patches chased the
        consequences. A step is compared only with its own neighbour,
        so nothing propagates further than one line.

        AND AN EVENT MIRRORS. Something that happened during rung k's
        sweep -- a click, a dropout -- appears in line k with one sign
        and in line k+1 with the other, because the next step subtracts
        the same recording back out. A reversal can flag the shared
        recording for inspection. It cannot identify the cause.

        THE CURVE'S OWN RISE IS SUBTRACTED, NOT THE KNOB AND NOT THE
        PEAK. The knob was, on the ground that a wired knob delivers
        what it promises to hundredths -- and it does; over Bluetooth
        a knob decibel is not a decibel: his Liberty answered 8.0, 0.0
        and 3.1 dB to asks of 6, 2 and 2, and the picture read the
        difference as two decibels of loss on every other rung of a
        ladder the verdict called linear. The capture peak came next
        and over-read by the harmonics the curve is cleaned of, a few
        tenths growing with level on every rig (see asked_db). One
        arithmetic for the picture and the verdict, and a knob step
        the device did not take is not a failure on either.

        Each line is drawn only where both rungs of its step were heard
        over their own noise. Row zero is the base and has no step, so
        it is empty and draws nothing; the rows line up with the rungs
        so colour, label and aim need no translation.
        """
        n = max((len(r.get("mag_db") or []) for r in rungs), default=0)

        def heard(r):
            marg = level_run.margin_of(r, n)
            return [bool(marg[i] > level_run.HEARD_OVER_NOISE_DB)
                    if i < len(marg) and not math.isnan(marg[i])
                    else False for i in range(n)]

        rows = [[None] * n]
        for k in range(1, len(rungs)):
            lo, hi = rungs[k - 1], rungs[k]
            ok = [a and b for a, b in zip(heard(lo), heard(hi))]
            la, lb = (float(lo.get("level") or 0.0),
                      float(hi.get("level") or 0.0))
            if la <= 0 or lb <= 0:
                rows.append([None] * n)
                continue
            asked = level_run.asked_db(lo, hi)
            ml, mh = lo.get("mag_db") or [], hi.get("mag_db") or []
            rows.append([
                (mh[i] - ml[i]) - asked if ok[i] else None
                for i in range(n)])
        return rows

    def _pult_btn(self, icon, tip, cb):
        b = Gtk.Button()
        b.add_css_class("flat")
        b.add_css_class("circular")
        b.set_valign(Gtk.Align.CENTER)
        b.set_child(Gtk.Image.new_from_icon_name(icon))
        b.set_tooltip_text(tip)
        b.connect("clicked", cb)
        return b

    def _build_page(self):
        # the gap between cards is the window's one gap, the eighteen
        # the left column keeps between its own; six was the spacing
        # of a column that held one card
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        graph = Gtk.DrawingArea()
        graph.update_property(
            [Gtk.AccessibleProperty.LABEL],
            ["Mean response of the channel with its distortion "
             "and the reading's own noise floor"])
        graph.set_content_height(FACE_H)
        graph.set_hexpand(True)
        # The summary IS the accordion's face: the channel's
        # result with a chevron on the right -- the same expander
        # grammar as the main window's cards, Revealer breath
        # included; a click anywhere on the face folds the take
        # rows underneath.
        lb = Gtk.ListBox()
        # the architect's grammar: the dot and the SNR line
        # already separate take from take, so the drawn line
        # keeps ONE job -- dividing the cal groups
        lb.set_show_separators(False)
        lb.set_selection_mode(Gtk.SelectionMode.NONE)
        face = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                       margin_top=6, margin_bottom=6)
        # Allow the flat button to extend beyond the graph's inset.
        # Keep the title padded even when there are no takes to reveal.
        trow = Gtk.Box(spacing=6, margin_start=12, margin_end=3)
        title = Gtk.Label(xalign=0.0, margin_top=6, margin_bottom=6)
        title.add_css_class("heading")
        trow.append(title)
        header = Gtk.Label(xalign=0.0, wrap=True)
        header.add_css_class("dim-label")
        header.add_css_class("caption")
        header.set_hexpand(True)
        trow.append(header)
        actions = self._plot_actions(
            lambda: ("face", self._key_of(self._selected_ch)), scope=face)
        trow.append(actions)
        chev = Gtk.Button(css_classes=["flat"], valign=Gtk.Align.CENTER,
                          visible=False)
        chev.update_property([Gtk.AccessibleProperty.LABEL], ["Takes"])
        chev.connect("clicked", self._on_takes_face)
        trow.append(chev)
        face.append(trow)
        graph.set_margin_start(12)
        graph.set_margin_end(12)
        graph.set_margin_bottom(6)
        face.append(graph)
        # the legend's hands: hover lights a name, a click pins
        # it. A hit CLAIMS the sequence so the face's own click
        # (which folds the takes) does not fire underneath.
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._on_legend_motion)
        motion.connect("leave", self._on_legend_leave)
        graph.add_controller(motion)
        lclick = Gtk.GestureClick()
        lclick.set_button(1)
        lclick.connect("pressed", self._on_legend_press)
        graph.add_controller(lclick)
        face.add_css_class("card-header")
        click = Gtk.GestureClick()
        click.set_button(1)
        click.connect("released", self._on_takes_face)
        face.add_controller(click)
        rev = Gtk.Revealer()
        rev.set_transition_type(
            Gtk.RevealerTransitionType.SLIDE_DOWN)
        rev.set_transition_duration(200)
        lb.set_header_func(self._take_header)
        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self._take_plots = take_plots.Controls(self._redraw_takes)
        panel.append(self._take_plots.widget)
        panel.append(lb)
        rev.set_child(panel)
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        card.add_css_class("card")
        card.append(face)
        card.append(rev)
        # THE PASSPORT FIRST: it is what a hand looks at while the rig
        # is being walked, the takes come after
        col.append(self._build_ladder_card())
        col.append(card)
        self._hl = cv.Highlight()
        self._face = None
        self._win = (-80.0, 0.0)
        self._page = {"title": title, "header": header,
                      "graph": graph, "actions": actions,
                      "plot": None,
                      "canvases": [graph],
                      "takes_list": lb,
                      "takes_rev": rev, "card": card,
                      "chevron": chev, "take_rows": []}
        self._set_takes_open(True)
        return col

    def _redraw_takes(self):
        if not self._page["takes_rev"].get_reveal_child():
            return
        for row in self._page["take_rows"]:
            row._canvas.refresh()

    def _set_takes_open(self, opened):
        self._page["takes_rev"].set_reveal_child(opened)
        for row in self._page["take_rows"]:
            if opened:
                row._canvas.refresh()
            else:
                row._canvas.cancel()
        button = self._page["chevron"]
        button.set_icon_name("pan-up-symbolic" if opened else "pan-down-symbolic")
        button.set_tooltip_text("Collapse Takes" if opened else "Expand Takes")
        button.update_state([Gtk.AccessibleState.EXPANDED], [int(opened)])

    def _on_takes_face(self, *_):
        if self._page["take_rows"]:
            self._set_takes_open(not self._page["takes_rev"].get_reveal_child())

    def _conf_curves(self, freqs, mag, thd, h2, h3, noise):
        """The confession as LEVELS on the response's own axis:
        the harmonic ratio lifted onto the fundamental, which is
        what a REW distortion plot shows and what makes the gap
        between signal and distortion readable at a glance. A
        line the take cannot testify about is simply absent."""
        out = []
        for name, arr, col, wd in (("H2", h2, cv.C_H2, 1.0),
                                   ("H3", h3, cv.C_H3, 1.0),
                                   ("THD", thd, cv.C_THD, 1.6)):
            lv = cv.as_level(mag, arr)
            if lv is not None:
                out.append(cv.Curve(name,
                                    cv.smooth_oct(freqs, lv),
                                    col, wd, harmonic=True))
        lv = cv.as_level(mag, noise)
        if lv is not None:
            out.append(cv.Curve("noise", cv.smooth_oct(freqs, lv),
                                cv.C_NOISE, 1.2,
                                harmonic=True, land=True))
        return out

    def _take_curves(self, rec, mean=None, shift=0.0):
        """One take's lines: its raw curve, the red segments where
        the (gain-compensated) take strays from the channel mean
        past the trust threshold -- a lone bad take lights alone, a
        collective scatter lights the same region on EVERY row --
        and its own confession."""
        mag = np.asarray(rec.mag_db, float)
        out = [cv.Curve("take", mag, cv.C_RESPONSE, 1.4,
                        key="response")]
        if mean is not None:
            m = np.asarray(mean, float)
            bad = np.abs(mag + shift - m) > ms.SPREAD_MAX_DB
            out.append(cv.Curve("off mean",
                                np.where(bad, mag, np.nan),
                                cv.C_BAD, 1.8, legend=False,
                                key="response"))
        if not ms.testified(rec):
            return out          # noise cannot confess to harmonics
        out.extend(self._conf_curves(
            rec.freq_hz, mag,
            getattr(rec, "thd_db", None),
            getattr(rec, "h2_db", None),
            getattr(rec, "h3_db", None),
            getattr(rec, "thd_noise_db", None)))
        return out

    def _take_passport(self, target, rec):
        """The take's provenance off its canvas passport (schema
        v4: the session's rig stamp, the take's own cal). Returns
        (group, tooltip): group is (key, label) for a take
        whose rig differs from the current one, None otherwise.
        The label is the FULL rig name for a ListBox section
        header -- the architect's palette verdict: a truncated
        mark repeated on every row is the smell, several rows
        under one dictionary value get ONE full-width title,
        and the native rig stays headerless (unmarked is the
        home team). The tooltip keeps the take's own passport,
        degrading gracefully:
        name falls back to the node, the serial appears when
        known, the cal names its file and sha, raw says raw. The
        serial-else-node comparison is informational; nothing is
        gated on it (field doctrine: statistics judge)."""
        if not self.edit_pid:
            return None, None
        m = ((self.parent.store.get(self.edit_pid) or {})
             .get("measurement") or {})
        cid = self._canvas_ids.get((target, rec.id), rec.id)
        take = next((t for t in m.get("takes") or []
                     if t.get("id") == cid), None)
        if take is None:
            return None, None
        stamp = (((m.get("sessions") or {})
                  .get(take.get("session")) or {})
                 .get("source") or {})
        # Identity law (field-diagnosed on the liberty
        # profile): the NODE decides, normalized past its usb
        # instance tail, so a replugged rig stays itself; the
        # serial speaks only to tell twins apart. Serials copy
        # through the mic store and serial_from_cal, and a
        # store entry saved with a foreign cal in the slots
        # carried the E.A.R.S serial into the Umik -- serial
        # equality must never veto what the nodes say.
        s = stamp.get("serial") or ""
        cur = (self._source_info() or {}).get("serial") or ""
        same_node = (_node_identity(stamp.get("node_match"))
                     == _node_identity(
                         self.mic_picker.core.node))
        if not same_node:
            foreign = True
        elif s and cur and s != cur:
            foreign = True          # twin models, one node name
        else:
            foreign = False
        name = stamp.get("name") or stamp.get("node_match")
        parts = []
        if name:
            head = "Captured with %s" % name
            if s:
                head += " S/N %s" % s
            parts.append(head)
        if take.get("output_channel"):
            parts.append("Swept via " + take["output_channel"])
        g = take.get("capture_gain") or None
        if g and g[0] is not None:
            kind = g[1] if len(g) > 1 else None
            parts.append("input gain %d%%%s" % (
                round(float(g[0]) * 100.0), " (%s)" % kind if kind else ""))
        sha = take.get("cal_sha")
        if sha:
            e = (m.get("cal_library") or {}).get(sha) or {}
            parts.append("cal %s (sha %s)"
                         % (e.get("file") or "?", sha[:16]))
        else:
            parts.append("raw capture")
        tip = " \u00b7 ".join(parts) if parts else None
        group = None
        if foreign and name:
            group = (s or stamp.get("node_match") or name,
                     head)
        return group, tip

    def _take_header(self, row, before):
        """The architect's three-rule grammar: a group OPENS
        with its capsule information, right-aligned; take is
        separated from take by its own signal line (the list
        draws no separators of its own); a group CLOSES with a
        gray rule. The closer lives in the NEXT group's header
        slot, so a boundary between two groups stacks rule
        then title. The native rig stays untitled -- the home
        team opens implicitly and closes like everyone."""
        group = getattr(row, "_rig_group", None)
        prev = (getattr(before, "_rig_group", None)
                if before is not None else None)

        def _rule():
            sep = Gtk.Separator(
                orientation=Gtk.Orientation.HORIZONTAL)
            sep.set_margin_start(12)
            sep.set_margin_end(12)
            sep.set_margin_top(6)
            sep.set_margin_bottom(3)
            return sep

        if group and group != prev:
            head = group[1]
            n = getattr(row, "_rig_run_len", 0)
            if n:
                head += " \u00b7 %d take%s" % (
                    n, "" if n == 1 else "s")
            lbl = Gtk.Label(label=head, xalign=1.0,
                            wrap=True)
            lbl.add_css_class("caption")
            lbl.add_css_class("dim-label")
            lbl.set_margin_start(12)
            lbl.set_margin_end(12)
            lbl.set_margin_top(3)
            lbl.set_margin_bottom(3)
            if before is None:
                row.set_header(lbl)
            else:
                box = Gtk.Box(
                    orientation=Gtk.Orientation.VERTICAL)
                box.append(_rule())
                box.append(lbl)
                row.set_header(box)
        elif group is None and prev is not None:
            row.set_header(_rule())
        else:
            row.set_header(None)

    def _make_take_row(self, ch, rec, lo, hi, driver=None,
                       mean=None, shift=0.0, odd=None):
        q = ms.take_quality(rec)
        # a take apart from the others wears the flagged colour: its
        # own numbers may be fine, the set it belongs to is not
        if odd and q == ms.TAKE_CLEAN:
            q = ms.TAKE_FLAGGED
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        body.set_margin_top(6)
        body.set_margin_bottom(6)
        body.set_margin_start(12)
        body.set_margin_end(12)
        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        dot = Gtk.Label(label="\u25cf")
        dot.add_css_class({ms.TAKE_CLEAN: "success",
                           ms.TAKE_FLAGGED: "warning",
                           ms.TAKE_CLIPPED: "error"}.get(q, "dim-label"))
        head.append(dot)
        if q == ms.TAKE_SILENT:
            # name the absence instead of describing it. "SNR n/a
            # -inf dBFS" reads as a measurement with two poor numbers;
            # this take is not a poor measurement, it is none.
            info = "no sweep heard on this column"
        elif rec.clipped:
            info = "clipped  %.1f dBFS" % rec.peak_dbfs
        else:
            snr = ("SNR %.1f dB" % rec.snr_db
                   if rec.snr_db is not None else "SNR n/a")
            info = "%s  %.1f dBFS" % (snr, rec.peak_dbfs)
            if rec.noise_dbfs is not None:
                info += "  noise %.0f" % rec.noise_dbfs
            if odd:
                worst = max(odd, key=lambda b: abs(b[2]))
                info += "  \u00b7 differs from the others at %s (%+.1f dB)" % (
                    level_run.band_words(odd), worst[2])
        stamp = ""
        if rec.created_utc:
            try:
                stamp = datetime.fromisoformat(rec.created_utc).astimezone().strftime(
                    "%Y-%m-%d %H:%M:%S %z")
            except (TypeError, ValueError, OverflowError, OSError):
                stamp = str(rec.created_utc)
            info = "%s  ·  %s" % (stamp[11:19] or stamp, info)
        drives = driver is not None and driver[0] == rec.id
        if drives:
            info += "  ·  spread driver"
        if rec.output_channel:
            info = "%s  ·  %s" % (rec.output_channel, info)
        group, passport = self._take_passport(self._key_of(ch), rec)
        n = len(self._page["take_rows"]) + 1
        head.append(Gtk.Label(label=f"Take {n}", css_classes=["heading"]))
        if stamp:
            passport = "\n".join(filter(None, (stamp, passport)))
        if rec.wav_path and self.session.cfg.save_dir:
            passport = "\n".join(filter(None, (passport, os.path.basename(rec.wav_path))))
        lbl = Gtk.Label(label=info, xalign=0.0, hexpand=True)
        # the info line must never dictate the window's width:
        # with a foreign-rig mark appended, its natural width
        # exceeded the window and AdwToolbarView complained on
        # every resize (requested 1110, 1100 available). The
        # mark yields first -- ellipsis at the end -- and the
        # row's tooltip already carries the full passport.
        lbl.set_ellipsize(Pango.EllipsizeMode.END)
        lbl.add_css_class("caption")
        lbl.add_css_class("warning" if drives else "dim-label")
        if drives:
            lbl.set_tooltip_text(
                "This take drives the spread: deleting it wins back "
                "%.1f octaves of trustworthy band. Reseat and "
                "remeasure." % driver[1])
        head.append(lbl)
        subject = ("take", self._key_of(ch), rec.id)
        row = Gtk.ListBoxRow()
        canvas = take_plots.Canvas(self._decay_worker, self._take_plots)
        canvas.actions = self._plot_actions(lambda: subject, canvas, scope=row)
        head.append(canvas.actions)
        head.append(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL,
                                  margin_top=6, margin_bottom=6))
        rm = Gtk.Button()
        rm.add_css_class("flat")
        rm.set_child(Gtk.Image.new_from_icon_name("user-trash-symbolic"))
        rm.set_tooltip_text("Delete this take")
        rm.connect("clicked",
                   self._make_discard_cb(self._key_of(ch), rec.id))
        head.append(rm)
        if passport:
            passport = info + "\n" + passport
            # the passport rides the HEADER line only: on the whole
            # row it covered the graph the moment the pointer came
            # to read it, which is exactly when it is least welcome
            head.set_tooltip_text(passport)
        body.append(head)

        canvas.area.set_content_width(150)
        canvas.area.set_content_height(ROW_H)
        plot = cv.Plot(rec.freq_hz,
                       self._take_curves(rec, mean, shift),
                       lo, hi, state=self._hl, legend=False,
                       say_evidence=False)
        self._bind_canvas(canvas, subject, plot, rec)
        self._wire_cursor(canvas)
        self._page["canvases"].append(canvas.area)
        body.append(canvas.widget)

        # wrap in an explicit row: add_row auto-wraps a bare widget in a
        # GtkListBoxRow, and then remove() cannot drop it, so rows pile up
        row.set_activatable(False)
        row.set_child(body)
        row._canvas = canvas
        row._rig_group = group
        return row

    def _build_fit_area(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        lbl = Gtk.Label(xalign=0.0)
        lbl.set_markup("<b>EQ range</b>  <span size='small'>Red bars show "
                       "the spread between takes. The handles follow it until "
                       "you drag them. With few takes they may sit inside the "
                       "red. Reseat between takes. Keep the same position "
                       "throughout a level map.</span>")
        lbl.set_wrap(True)
        box.append(lbl)
        self.range_area = Gtk.DrawingArea()
        self.range_area.update_property(
            [Gtk.AccessibleProperty.LABEL],
            ["EQ range over the take-to-take spread"])
        self.range_area.set_content_height(90)
        self.range_area.set_hexpand(True)
        self.range_area.set_draw_func(self._draw_range)
        drag = Gtk.GestureDrag()
        drag.connect("drag-begin", self._range_drag_begin)
        drag.connect("drag-update", self._range_drag_update)
        drag.connect("drag-end", self._range_drag_end)
        self.range_area.add_controller(drag)
        box.append(self.range_area)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.range_label = Gtk.Label(xalign=0.0)
        self.range_label.add_css_class("dim-label")
        self.range_label.set_hexpand(True)
        row.append(self.range_label)
        row.append(Gtk.Label(label="Bands"))
        self.bands_spin = Gtk.SpinButton.new_with_range(1, 20, 1)
        self._tame_scroll(self.bands_spin)
        prof = self.edit_prof or {}
        seed = ((prof.get("fit_prefs") or {}).get(
            "bands", ((prof.get("fit") or {}).get("params")
                      or {}).get("bands", FIT_BANDS)))
        self.bands_spin.set_value(int(seed))
        self.bands_spin.connect("value-changed", self._bands_changed)
        self.bands_spin.set_tooltip_text("Max biquads per channel; the fit "
                                         "stops early once the worst "
                                         "residual is under ~0.5 dB")
        row.append(self.bands_spin)
        box.append(row)
        self._range_plot = None
        self._drag_handle = None
        self._update_range_label()
        return box

    def _freq_to_x(self, f):
        if not self._range_plot:
            return 0
        ml, _mt, pw_, _ph = self._range_plot
        lo, hi = math.log10(FMIN_PLOT), math.log10(FMAX_PLOT)
        f = min(max(float(f), FMIN_PLOT), FMAX_PLOT)
        return ml + (math.log10(f) - lo) / (hi - lo) * pw_

    def _x_to_freq(self, x):
        ml, _mt, pw_, _ph = self._range_plot
        lo, hi = math.log10(FMIN_PLOT), math.log10(FMAX_PLOT)
        frac = min(1.0, max(0.0, (x - ml) / max(1, pw_)))
        return 10 ** (lo + frac * (hi - lo))

    def _max_spread(self):
        if self.session is None:
            return None, None
        freqs, best = None, None
        for i in range(self.n_ch):
            key = self._key_of(i)
            sp = self.session.spread_db(key)
            if sp is None:
                continue
            vals = [float(x) for x in sp]
            freqs = list(self.session.takes_of(key)[0].freq_hz)
            best = vals if best is None else [max(a, b)
                                              for a, b in zip(best, vals)]
        return best, freqs

    def _draw_range(self, _area, cr, w, h, *_):
        ml, mr, mt, mb = 6, 6, 6, 16
        pw_ = max(1, w - ml - mr)
        ph = max(1, h - mt - mb)
        self._range_plot = (ml, mt, pw_, ph)
        lo, hi = math.log10(FMIN_PLOT), math.log10(FMAX_PLOT)
        cr.set_source_rgba(0.5, 0.5, 0.5, 0.10)
        cr.rectangle(ml, mt, pw_, ph)
        cr.fill()
        spread, freqs = self._max_spread()
        if spread and freqs:
            top = max(ms.SPREAD_MAX_DB, max(spread))
            idx = _stride_idx(len(freqs))
            bw = max(1.0, pw_ / max(1, len(idx)))
            for j in idx:
                gx = self._freq_to_x(freqs[j])
                if spread[j] >= ms.SPREAD_MAX_DB:
                    cr.set_source_rgba(0.87, 0.19, 0.19, 0.85)
                else:
                    cr.set_source_rgba(0.5, 0.5, 0.5, 0.5)
                bar = min(1.0, spread[j] / top) * ph
                cr.rectangle(gx, mt + ph - bar, bw, bar)
                cr.fill()
        xlo = self._freq_to_x(self.fit_lo)
        xhi = self._freq_to_x(self.fit_hi)
        cr.set_source_rgba(0.22, 0.52, 0.90, 0.18)
        cr.rectangle(xlo, mt, max(1, xhi - xlo), ph)
        cr.fill()
        for hx in (xlo, xhi):
            cr.set_source_rgb(0.22, 0.52, 0.90)
            cr.set_line_width(2)
            cr.move_to(hx, mt)
            cr.line_to(hx, mt + ph)
            cr.stroke()
        cr.set_source_rgba(0.5, 0.5, 0.5, 0.8)
        cr.set_font_size(10)
        for fhz, txt in ((100, "100"), (1000, "1k"), (10000, "10k")):
            gx = ml + (math.log10(fhz) - lo) / (hi - lo) * pw_
            cr.move_to(gx + 2, h - 4)
            cr.show_text(txt)

    def _read_range(self, prefs):
        # Only explicit handles are preferences. An automatic handle
        # follows today's takes, including after Undo and reopen.
        self._lo_auto = "f_lo" not in prefs
        self._hi_auto = "f_hi" not in prefs
        self.fit_lo = float(prefs.get("f_lo", FIT_FLO))
        self.fit_hi = float(prefs.get("f_hi", FMAX_PLOT))

    def _bands_changed(self, spin):
        if not self.parent._restoring:
            self._save_fit_prefs("Change Band Count", bands=spin.get_value_as_int())

    def _save_fit_prefs(self, label, **values):
        self._commit_name()
        store = self.parent.store
        prof = store.get(self.edit_pid)
        if prof.get("builtin"):
            return
        prefs = prof.get("fit_prefs") or {}
        updated = {**prefs, **values}
        if updated == prefs:
            return
        store.save_user(dict(prof, fit_prefs=updated))
        self.parent._record_profile_edit(label, prof, ("fit_prefs",))
        self._refresh_fit_status()

    def _refresh_fit_status(self):
        self._fit_ready = not self._busy and self._should_autofit(self.edit_pid)
        self._dress_status()

    def _range_drag_begin(self, _g, sx, _sy):
        self._drag_handle = None
        if not self._range_plot:
            return
        xlo = self._freq_to_x(self.fit_lo)
        xhi = self._freq_to_x(self.fit_hi)
        self._commit_name()
        self._drag_handle = "lo" if abs(sx - xlo) <= abs(sx - xhi) else "hi"

    def _range_drag_update(self, g, ox, _oy):
        if self._drag_handle is None or not self._range_plot:
            return
        ok, sx, _sy = g.get_start_point()
        if not ok:
            return
        f = self._x_to_freq(sx + ox)
        if self._drag_handle == "lo":
            self.fit_lo = max(FMIN_PLOT, min(f, self.fit_hi - 1))
            self._lo_auto = False           # the user took the handle
        else:
            self.fit_hi = min(FMAX_PLOT, max(f, self.fit_lo + 1))
            self._hi_auto = False           # the user took the handle
        self.range_area.queue_draw()
        self._update_range_label()

    def _range_drag_end(self, *_):
        handle, self._drag_handle = self._drag_handle, None
        if handle == "lo" and not self._lo_auto:
            self._save_fit_prefs("Change EQ Range", f_lo=self.fit_lo)
        elif handle == "hi" and not self._hi_auto:
            self._save_fit_prefs("Change EQ Range", f_hi=self.fit_hi)

    def _update_range_label(self):
        lo_a = getattr(self, "_lo_auto", True)
        hi_a = getattr(self, "_hi_auto", True)
        auto = (" · auto" if lo_a and hi_a else
                " · auto hi" if hi_a else
                " · auto lo" if lo_a else "")
        self.range_label.set_text(
            "Fit %d – %d Hz%s"
            % (round(self.fit_lo), round(self.fit_hi), auto))

    def _auto_fit_range(self):
        """Park each handle at its edge of trust after every change
        to the takes: the full sweep while there are no statistics,
        the start of the red otherwise -- the ceiling from the top,
        the floor from the bottom (a leaky-seal bass is a blind zone
        exactly like an HF cliff). A manual drag of a handle
        parks just that edge until the fit consumes it. The other
        keeps following."""
        if self.session is None:
            return
        hi, lo = self.fit_hi, self.fit_lo
        if self._hi_auto:
            ceil = self.session.trusted_ceiling_hz()
            hi = FMAX_PLOT if ceil is None else min(FMAX_PLOT, ceil)
        if self._lo_auto:
            floor = self.session.trusted_floor_hz()
            lo = FIT_FLO if floor is None else max(FIT_FLO, floor)
            lo = min(lo, hi / 2.0)          # keep at least an octave
        elif self._hi_auto:
            hi = max(hi, lo + 1)            # respect the manual lower edge
        if abs(hi - self.fit_hi) >= 1.0:
            self.fit_hi = hi
        if abs(lo - self.fit_lo) >= 0.1:
            self.fit_lo = lo
        self._update_range_label()

    # ---- drawing ----------------------------------------------------------
    # ---- prefill / refresh ------------------------------------------------
    def _prefill_from_memory(self):
        pid = self.memory.mic_for(self.sink_node)
        prof = self.mic_store.get(pid) if pid else None
        debug.mic_trace("prefill sink=%r pid=%r prof=%s nm=%r "
                     "live=%d" % (self.sink_node, pid,
                                  bool(prof),
                                  (prof or {}).get("node_match"),
                                  len(self.sources)))
        key = (prof or {}).get("node_match")
        if key or self.parent._restoring:
            entry = self._entry_for(key)
            self.mic_picker.select(entry["name"] if entry else key,
                                   entry["desc"] if entry else (prof or {}).get("name", ""))
            self._mic_gone = bool(key and not entry)
            self.mic_banner.set_revealed(self._mic_gone)
            if self.parent._restoring and entry:
                self._apply_entry_route()
            self._adopt_selected_source()
        debug.mic_trace("prefill done core=%r"
                     % self.mic_picker.core.node)
        self._sync_cal_labels()

    def _sync_cal_labels(self):
        """Set and unset must read apart at a glance: the row's
        subtitle wears the check mark and the chosen file's
        name, the button flips Choose/Change, and the row's
        tooltip carries the path plus the cal sha16 -- the same
        fingerprint the profile's rig block records. Unset says
        plainly that the capture channel runs raw."""
        labels = self._mic_labels()
        # the COLUMN, not the row's position: there is one row now
        # and it speaks for whichever column the tab in view reads --
        # column 2 on his loopback. Enumerating would have read the
        # calibration of column 0 and written it back there too.
        for i, row in zip(getattr(self, "cal_cols", []),
                          getattr(self, "cal_rows", [])):
            path = self.cal.get(i)
            btn = self.cal_btns[i]
            if not path:
                badge = self.cal_badges.get(i)
                if badge is not None:
                    badge.set_visible(False)
                clear = getattr(self, "cal_clears", {}).get(i)
                if clear is not None:
                    clear.set_visible(False)
                row.set_subtitle("not set -- the capture "
                                 "channel runs raw")
                row.set_tooltip_text(
                    "Calibration for the rig's %s capture "
                    "channel; its RAW/HEQ/IDF/HPN domain is "
                    "the compensation" % labels[i])
                btn.set_label("Choose\u2026")
                continue
            clear = getattr(self, "cal_clears", {}).get(i)
            if clear is not None:
                clear.set_visible(True)
            row.set_subtitle("\u2713 " + os.path.basename(path))
            cnt, sev, brk = self._cal_testimony(path)
            badge = self.cal_badges.get(i)
            if badge is not None:
                for c in ("green", "amber", "red"):
                    badge.remove_css_class(c)
                if cnt is not None:
                    badge.set_label(str(cnt))
                    badge.add_css_class(sev)
                badge.set_visible(cnt is not None)
            tip = path
            try:
                sha = measure_build.cal_sha_cached(path)
                tip += ("\nsha256 %s -- the profile's rig "
                        "fingerprint records this" % sha[:16])
            except OSError:
                pass
            if brk:
                tip += "\n" + brk
            row.set_tooltip_text(tip)
            btn.set_label("Change\u2026")
        # the sensitivity line speaks for the same column as
        # these titles do, so it is refreshed with them and
        # cannot lag behind by a heartbeat
        self._refresh_knee_caption()

    def _selected_source(self):
        """The LIVE source entry behind the picker's choice; None
        when nothing is chosen or the chosen rig is gone (callers
        that can live with a gone rig ask the picker itself)."""
        name = self.mic_picker.core.node
        if name is None:
            return None
        return next((s for s in self.sources
                     if s["name"] == name), None)

    def _entry_for(self, key):
        """The entry a stored identity means today. An exact key
        wins; a bare node name -- what older profiles carry, and
        what a rig is called before anyone thought about jacks --
        resolves to that card's LIVE jack, because that is the rig
        the graph is actually offering right now."""
        if not key:
            return None
        exact = next((s for s in self.sources
                      if s["name"] == key), None)
        if exact is not None:
            return exact
        # A remembered jack can be offline while another jack on the
        # same node is live. Only a legacy bare node may follow it.
        node, port = pw_backend.split_entry(key)
        if port is not None:
            return None
        mine = [s for s in self.sources
                if (s.get("node") or s["name"]) == node]
        live = next((s for s in mine
                     if (s.get("route") or {}).get("active")), None)
        return live or (mine[0] if mine else None)

    def _source_name(self):
        s = self._selected_source()
        return s["name"] if s else None

    def _set_volume_display(self, v):
        if self._sink_gone or v is None:
            return
        self.vol_spin.handler_block_by_func(self._on_vol_edited)
        self.vol_spin.set_value(round(100 * v))
        self.vol_spin.handler_unblock_by_func(self._on_vol_edited)

    def _fader_state(self, scale, previous):
        # GtkRange claims pointer sequences itself. Its active state
        # spans the press and all the motion up to release.
        if (previous & Gtk.StateFlags.ACTIVE
                and not scale.get_state_flags() & Gtk.StateFlags.ACTIVE):
            self._finish_fader_drags()

    def _finish_fader_drags(self):
        if self._gain_drag is not None:
            start, self._gain_drag = self._gain_drag, None
            self._record_gain(*start)
            self.parent._update_undo_buttons()
        if self._level_drag is not None:
            start, self._level_drag = self._level_drag, None
            self._record_level(*start)
            self.parent._update_undo_buttons()

    def _record_level(self, sink, src, before):
        after = self.memory.volume_for(sink, src)
        if before != after:
            self.parent._push_history("Change Sweep Level",
                                      measure_prefs.SweepLevel(sink, src, before, after))

    def _on_vol_edited(self, _spin):
        """Manual override of the sweep level -- the stop-crane when
        auto-level misses. Set it on the session and stop auto-levelling
        so it sticks for the next sweep. Before a session the hand on
        the knob WINS too: the value is remembered for this sink and
        mic and the next session builds on it instead of hunting --
        the old path canceled the relevel and then let the refresh
        overwrite the hand's number with the memory's."""
        if self._busy:
            return
        v = self.vol_spin.get_value() / 100.0
        if self.session is not None:
            self.session.set_level(v)
        src = self._source_name()
        if src:
            # the LAST fader value is always restorable: the
            # pair remembers every hand, in-session or before,
            # and because it is remembered IMMEDIATELY, any
            # later refresh reads the hand's own number back
            self._manual_pairs.add((self.sink_node, src))
            before = self.memory.volume_for(self.sink_node, src)
            self.memory.remember(self.sink_node, source=src, volume=v)
            if self._level_drag is None:
                self._commit_name()
                if self.vol_spin.get_state_flags() & Gtk.StateFlags.ACTIVE:
                    self._level_drag = (self.sink_node, src, before)
                    self.parent._update_undo_buttons()
                else:
                    self._record_level(self.sink_node, src, before)
        self._refresh_volume()

    def _refresh_volume(self):
        """The spin always shows the last established sweep level --
        the session's current, the remembered one, or the level the
        hunt will start from. Never the sink's LISTENING volume: that
        fallback once invented a number nobody asked for. The caption
        under the fader names the level's source, so a remembered 33
        and a pending hunt can never wear the same face again."""
        v = None
        if self.session is not None:
            v = getattr(self.session, "_v_cur", None)
        debug.mic_trace("refresh session_v=%r" % v)
        if v is None:
            # NO ESTABLISHED LEVEL, so the fader shows the pair's
            # memory -- a hand edit is remembered immediately, so
            # this read-back IS the hand. It runs with a session
            # alive too: one born before anything was measured
            # holds no level, and the sink's listening volume is
            # not a substitute for one. No memory means ZERO on
            # the dial: an obviously wrong number is the cue to
            # press auto-level, never a hidden fifteen.
            src = self._source_name()
            v = (self.memory.volume_for(self.sink_node, src)
                 if src else None)
            debug.mic_trace("refresh mem_v=%r src=%r"
                            % (v, src))
        self._set_volume_display(v if v is not None else 0.0)
        self._sync_level_fader()

    def _on_relevel(self, _btn):
        """Keep the old level until the new map has been saved."""
        if self._busy:
            return
        self._start_measure(self._selected_ch, level_only=True)

    def _odd_takes(self, ch):
        """{take id: bands} for the takes that stand apart from this
        channel's others: the session's own verdict (ms.judge), the
        one its mean and the fit are made by. The window judged
        them itself, and the mean took them in all the same."""
        if self.session is None:
            return {}
        return self.session.judged(self._key_of(ch))[1]

    def _clean_count(self, ch):
        """Takes that are clean on their own AND stand with the
        others -- the takes that count: a take in another state of
        the device is not one of the three, however clean its own
        numbers, and nothing is measured with it."""
        if self.session is None:
            return 0
        return len(self.session.judged(self._key_of(ch))[0])

    def _refresh_cal_manage(self):
        """The Manage row states the canvas's cal reality --
        "2 calibrations \u00b7 12 takes" -- and hides on a
        canvas with no history (nothing to manage)."""
        row = getattr(self, "cal_manage_row", None)
        if row is None:
            return
        m = (((self.parent.store.get(self.edit_pid) or {})
              .get("measurement")) if self.edit_pid else None) or {}
        groups = measure_build.cal_groups(m)
        row.set_visible(bool(groups))
        if groups:
            takes = sum(g["count"] for g in groups)
            cals = sum(1 for g in groups if g["sha"])
            row.set_subtitle("%d calibration%s \u00b7 %d take%s"
                             % (cals, "" if cals == 1 else "s",
                                takes, "" if takes == 1 else "s"))

    def _refresh_all(self):
        self._ladder_repaint()
        ready = self.session is not None
        self._dress_tabs()
        self._refresh_cal_manage()
        for i in range(self.n_ch):
            n = self._clean_count(i)
            if n < CLEAN_TARGET:
                ready = False
            status = self._channel_status(i)
            total = (len(self.session.takes_of(self._key_of(i)))
                     if self.session else 0)
            if self.tabs is not None and i < len(self.ch_keys):
                self.tabs.set_status(self.ch_keys[i],
                                     str(total) if total else None,
                                     status)
        self._spread_driver = (self.session.spread_driver()
                               if self.session else None)
        self._rebuild_page()
        self._update_pult()
        self.parent._update_undo_buttons()
        self._fit_ready = (ready and not self._busy
                           and self.edit_pid is not None
                           and self._should_autofit(self.edit_pid))
        self._dress_status()
        self._refresh_volume()
        self._auto_fit_range()
        if getattr(self, "range_area", None) is not None:
            self.range_area.queue_draw()

    def _channel_status(self, ch):
        """Ring status for a channel: 'done' (enough clean takes), 'bad'
        (a clipped take), 'warn' (takes disagree, max spread past the
        threshold), or '' (neutral / still going)."""
        if self.session is None:
            return ""
        key = self._key_of(ch)
        takes = self.session.takes_of(key)
        if not takes:
            return ""
        if self._clean_count(ch) >= CLEAN_TARGET:
            return "done"
        if any(ms.take_quality(r) in (ms.TAKE_CLIPPED, ms.TAKE_SILENT)
               for r in takes):
            # silence is as red as clipping and for the same reason:
            # neither is a measurement, and a tab that looks neutral
            # invites another sweep down the same dead column
            return "bad"
        spread = self.session.spread_db(key)
        if spread is not None and len(spread) \
                and max(spread) >= ms.SPREAD_MAX_DB:
            return "warn"
        return ""

    def _rebuild_page(self):
        if self._page is None:
            return
        lb = self._page["takes_list"]
        for row in self._page["take_rows"]:
            row._canvas.cancel()
            lb.remove(row)
        self._page["take_rows"].clear()
        self._page["canvases"] = [self._page["graph"]]
        self._take_plots.widget.set_visible(False)
        ch = self._selected_ch
        if not (0 <= ch < len(self.ch_keys)):
            # NO TARGET, NO SUBJECT. This panel is about one side of a
            # transducer, and a profile that declares none leaves it
            # with nothing to be about -- so it says that, once, here,
            # rather than every reader of self.ch_keys[ch] growing its
            # own guard. The state is reachable now that the window no
            # longer invents FL and FR for a profile that has neither.
            self._page["title"].set_text("No target")
            self._page["header"].set_markup(
                "Use + on the Target card")
            lb.set_visible(False)
            self._page["chevron"].set_visible(False)
            self._face = None
            self._refresh_summary(ch, [])
            return
        n = self._clean_count(ch)
        odd = self._odd_takes(ch)
        has_bad = self.session is not None and (bool(odd) or any(
            ms.take_quality(r) != ms.TAKE_CLEAN
            for r in self.session.takes_of(self._key_of(ch))))
        mark = " \u2713" if n >= CLEAN_TARGET else ""
        warn = " \u26a0" if has_bad else ""
        # THE ODD TAKE IS NAMED HERE, where "3/3 clean" used to stand
        # over a mean carrying a third of another state of the device
        apart = ""
        if odd:
            where = level_run.band_words(sorted(
                {b[:2] + (0.0, 0.0) for bs in odd.values() for b in bs}))
            apart = (" \u00b7 one take differs at %s" % where
                     if len(odd) == 1 else
                     " \u00b7 %d takes differ at %s" % (len(odd), where))
        self._page["title"].set_text(
            "Takes %s" % self.ch_keys[ch])
        self._page["header"].set_markup(
            "%d/%d clean%s%s%s%s"
            % (n, CLEAN_TARGET, mark, warn, apart, self._thd_word(ch)))
        # ONE vertical window for the whole channel -- the face and
        # every row are painted on the same axis, harmonics and
        # noise floor included, so the grid aligns down the list
        # and neighbouring rows compare line to line
        takes, face, mean, shifts, self._win = \
            self._channel_view(ch)
        self._face = face
        lo, hi = self._win
        rows = []
        for rec in takes:
            row = self._make_take_row(ch, rec, lo, hi,
                                      driver=self._spread_driver,
                                      mean=mean,
                                      shift=shifts.get(rec.id, 0.0),
                                      odd=odd.get(rec.id))
            rows.append(row)
            lb.append(row)
            self._page["take_rows"].append(row)
        # the run length rides the first row of each foreign
        # run: the header closes its membership in words
        # ("· N takes") before the eye reaches the closer
        i = 0
        while i < len(rows):
            g = getattr(rows[i], "_rig_group", None)
            j = i + 1
            while j < len(rows) and getattr(
                    rows[j], "_rig_group", None) == g:
                j += 1
            if g:
                rows[i]._rig_run_len = j - i
            i = j
        lb.set_visible(bool(takes))
        self._take_plots.widget.set_visible(bool(takes))
        # an empty fold has nothing to promise: the chevron
        # leaves with the takes instead of wagging at nothing
        self._page["chevron"].set_visible(bool(takes))
        self._refresh_summary(ch, takes)

    def _face_curves(self, ch, takes):
        """The channel's result as lines: the mean response over
        the takes that count, the take-to-take spread as a band
        around it, the mirror partner as a dashed ghost, and the
        mean confession lifted onto the mean. Level moves between
        takes are compensated with the session's recorded gains, so
        the mean matches what finalize will build. None when no
        take of the channel counts -- and then nothing is drawn at
        all, because a confession without a take confesses
        nothing."""
        if not takes or self.session is None:
            return None
        key = self._key_of(ch)
        shifts = self.session.comp_shift_db(key)
        by_id = {}
        if shifts is not None:
            by_id = {r.id: s for r, s
                     in zip(self.session.takes_of(key), shifts)}
        # ONLY A TAKE THAT COUNTS JOINS THE MEAN (the session's
        # verdict), as in the session's own: a silent, clipped,
        # flagged or differing one does not, not even when nothing
        # better exists -- a flagged take was drawn as the channel's
        # mean while no clean one was there, a mean the fit would
        # never be made of. Then there is no mean, and the takes
        # below show themselves.
        base = self.session.judged(key)[0]
        if not base:
            return None
        mean = sum(r.mag_db + by_id.get(r.id, 0.0)
                   for r in base) / len(base)
        spread = self.session.spread_db(key)
        sp = np.asarray(
            spread if spread is not None else mean * 0.0, float)
        ghost, glabel = self._partner_ghost(ch)
        # both means say WHOSE they are, in the legend. The
        # partner's name used to sit alone in the top right corner
        # of the canvas -- a decision from before there was any
        # legend, and to a new pair of eyes those two letters are
        # an artefact rather than a label. The keys stay put, so
        # the highlight machinery does not notice the rename.
        curves = [cv.Curve("%s mean" % self.ch_keys[ch], mean,
                           cv.C_RESPONSE, 1.8, key="response")]
        if ghost is not None:
            curves.append(cv.Curve(glabel, ghost, cv.C_GHOST,
                                   1.2, dash=(4.0, 3.0),
                                   key="partner"))
        curves.extend(self._conf_curves(
            base[0].freq_hz, mean,
            *(measure_build.mean_confession(base)
              or (None, None, None, None))))
        band = (mean - sp / 2.0, mean + sp / 2.0,
                sp >= ms.SPREAD_MAX_DB)
        return base[0].freq_hz, curves, band

    def _refresh_summary(self, ch, takes):
        """The face canvas. One gate for the whole picture: no
        takes, no canvas -- the old code hid the response and
        returned BEFORE the distortion canvas, which then kept
        yesterday's confession hanging over an empty list."""
        area = self._page["graph"]
        if not takes or self._face is None:
            self._page["plot"] = None
            area.set_visible(False)
            self._page["actions"].set_visible(False)
            self._refresh_big()
            return
        freqs, curves, band = self._face
        plot = cv.Plot(freqs, curves, self._win[0], self._win[1],
                       band=band, state=self._hl, legend=True,
                       dim_outside=(self.fit_lo, self.fit_hi))
        self._page["plot"] = plot
        area.set_draw_func(plot.draw)
        area.set_visible(True)
        self._page["actions"].set_visible(True)
        area.queue_draw()
        self._refresh_big()

    def _thd_word(self, ch):
        """The datasheet's own figure, next to the clean count:
        THD at 1 kHz, where every manufacturer quotes it. A "<="
        says the reading is sitting on our own noise floor, so the
        number is this rig's ceiling and the device is somewhere
        below it. No SPL claim rides along."""
        self._page["header"].set_tooltip_text(
            "Total harmonic distortion at 1 kHz, the frequency "
            "datasheets quote. Measured at the drive of these "
            "takes, NOT at a calibrated 94 dB SPL. \u2264 means "
            "the reading sits on this rig's own noise floor: the "
            "device is below the number, by how much the rig "
            "cannot say.")
        base = (self.session.judged(self._key_of(ch))[0]
                if self.session else [])
        if not base:
            return ""
        conf = measure_build.mean_confession(base)
        if conf is None:
            return ""
        thd, _h2, _h3, noise = conf
        got = measure_build.thd_at(base[0].freq_hz, thd, noise)
        if got is None:
            return ""
        pct, clamped = got
        word = measure_build.pct_word(pct)
        if word is None:
            return ""
        return " \u00b7 <small>THD@1k %s%s%%</small>" % (
            "\u2264" if clamped else "", word)

    def _bind_canvas(self, canvas, subject, plot, rec=None):
        if subject[0] == "face":
            canvas.bind(plot)
            return
        _, key, rid = subject
        if rec is None:
            rec = next(r for r in self.session.takes_of(key) if r.id == rid)
        cid = self._canvas_ids.get((key, rid), rid)
        p = self.parent.store.get(self.edit_pid) if self.edit_pid else None
        m = (p or {}).get("measurement") or {}
        take = next((t for t in m.get("takes") or [] if t.get("id") == cid), {})
        session = (m.get("sessions") or {}).get(take.get("session")) or {}
        folded = (canvas.controls is self._take_plots
                  and not self._page["takes_rev"].get_reveal_child())
        canvas.bind(plot, getattr(rec, "linear_ir", None), session.get("sweep"),
                    record=rec, defer=folded)

    def _plot_actions(self, subject, canvas=None, *, scope, large=False):
        """Keep the controls out of the graph and reachable by keyboard."""
        bar = Gtk.Box(spacing=3, valign=Gtk.Align.CENTER, halign=Gtk.Align.END)
        copy = Gtk.Button(icon_name="edit-copy-symbolic", css_classes=["flat"],
                          tooltip_text="Copy this picture to the clipboard (Ctrl+C)")
        # A button owns its callbacks. Do not retain the whole canvas
        # through an action after GTK removes the row.
        chart = weakref.ref(canvas) if canvas else None

        def painter():
            # Rebuild small response graphs with the full legend. The
            # time-domain painters already have the exact selected view.
            if chart:
                current = chart()
                if current is None:
                    return None
                if large or not isinstance(current.plot, cv.Plot):
                    return current.plot
            return self._big_plot(subject())

        copy.connect("clicked", lambda b: self._copy_canvas(painter(), b))
        bar.append(copy)

        connect_graph_copy(scope, lambda _: copy)

        def choose(parent, ext):
            self._save_canvas(subject(), painter(), ext, parent)

        bar.append(graph_save.menu(choose, data=True))
        if not large:
            big = Gtk.Button(icon_name="view-fullscreen-symbolic",
                             css_classes=["flat"],
                             tooltip_text="Open this graph in its own window")
            big.connect("clicked", lambda _b: self._open_big(subject()))
            bar.append(big)
        return bar

    def _copy_canvas(self, plot, btn=None):
        if plot is None:
            return
        try:
            graph_clipboard.copy(self.get_clipboard(), plot, btn)
        except Exception as exc:
            self._error("Could not copy the graph. %s" % exc)

    def _save_canvas(self, subject, plot, ext, parent):
        # Resolve the subject before opening the chooser. A channel switch
        # while it is open must not substitute a different measurement.
        if plot is None:
            return
        if isinstance(plot, (impulse_view.Plot, decay_view.Detail)):
            plot = plot.snapshot()
        parts = self._export_parts(subject)
        labels = getattr(plot, "labels", None)
        if labels and len(labels) == 2:
            parts = (take_picker.short_label(labels[0], 76), "vs",
                     take_picker.short_label(labels[1], 76))
        if not isinstance(plot, cv.Plot):
            parts += plot.export_parts()
        graph_save.save(parent, plot, "pdeq", parts, ext)

    def _export_parts(self, subject):
        """Whose device, which channel, which canvas -- the
        architect's naming scheme, with the canvas kept because a
        channel's mean and its second take would otherwise want the
        same file name."""
        ch = subject[1]
        if subject[0] == "face":
            what = "mean"
        else:
            takes = (self.session.takes_of(ch)
                     if self.session else [])
            ids = [r.id for r in takes]
            n = ids.index(subject[2]) + 1 if subject[2] in ids else 0
            what = "take%d" % n
        return (self.name_row.get_text(), ch, what)

    def _channel_view(self, ch):
        """Everything any canvas of this channel needs: its takes,
        the face pieces, the mean, the per-take gain compensation
        and the ONE vertical window they all share. In one place
        because the large window may show a different channel than
        the page does, and its grid must still match the small
        canvas it was opened from."""
        key = self._key_of(ch)
        takes = self.session.takes_of(key) if self.session else []
        mean, shifts = None, {}
        if self.session is not None and takes:
            mean, _sp = self.session.average_and_spread(key)
            sh = self.session.comp_shift_db(key)
            if sh is not None:
                shifts = {r.id: s for r, s in zip(takes, sh)}
        face = self._face_curves(ch, takes)
        allc = list(face[1]) if face else []
        band = face[2] if face else None
        for rec in takes:
            allc.extend(self._take_curves(
                rec, mean, shifts.get(rec.id, 0.0)))
        return takes, face, mean, shifts, cv.window_db(allc, band)

    def _big_plot(self, subject):
        """A fresh painter for what the large window points AT --
        never a picture copied at opening time, which would go
        quietly stale the moment a take is added or re-measured.
        None means the subject is gone and the window must go."""
        if self.session is None:
            return None
        # A target before this one may have disappeared or come back.
        kind, key = subject[:2]
        if key not in self.ch_keys:
            return None
        ch = self.ch_keys.index(key)
        takes, face, mean, shifts, win = self._channel_view(ch)
        if kind == "face":
            if face is None:
                return None
            freqs, curves, band = face
            return cv.Plot(freqs, curves, win[0], win[1],
                           band=band, state=self._hl, legend=True,
                           dim_outside=(self.fit_lo, self.fit_hi))
        rec = next((r for r in takes if r.id == subject[2]), None)
        if rec is None:
            return None
        return cv.Plot(rec.freq_hz,
                       self._take_curves(rec, mean,
                                         shifts.get(rec.id, 0.0)),
                       win[0], win[1], state=self._hl, legend=True)

    def _big_title(self, subject):
        ch = subject[1]
        if subject[0] == "face":
            return "%s \u00b7 mean" % ch
        takes = (self.session.takes_of(ch)
                 if self.session else [])
        ids = [r.id for r in takes]
        n = ids.index(subject[2]) + 1 if subject[2] in ids else 0
        return "%s \u00b7 take %d of %d" % (ch, n, len(ids))

    def _open_big(self, subject):
        """One window per subject: a second click on the same
        canvas raises the window that is already open instead of
        breeding twins. Not modal, so two channels can sit side by
        side and be compared -- which is the whole reason the large
        view exists -- and NOT transient for this window either,
        because the field showed what that costs: a maximised large
        window sits above its parent forever, and then the only way
        to reach the channel tabs and pick the other earpiece is to
        dig the parent out from under it, which Alt+` cannot do
        across a transient. So the window joins the application
        instead -- it stacks and cycles like any other -- and the
        rule that it must not outlive the measure window is carried
        by the close handler alone, which never needed transient-for
        to do its job."""
        held = self._big.get(subject)
        if held is not None:
            canvas = held[2]
            canvas.controls.follow(self._take_plots)
            self._show_detail(held[0], canvas, subject)
            held[0].present()
            return
        selector = take_picker.Selector(self._refresh_big)
        canvas = take_plots.Canvas(self._decay_worker, self._take_plots, selector=selector)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                      margin_top=6, margin_bottom=6, margin_start=6, margin_end=6)
        box.append(canvas.controls.widget)
        box.append(canvas.widget)
        canvas.strip = impulse_navigation.make_strip()
        box.append(canvas.strip)
        head = Adw.HeaderBar()
        win = Adw.Window()
        canvas.actions = self._plot_actions(lambda: selector.subject, canvas,
                                           scope=win, large=True)
        head.pack_end(canvas.actions)
        if not self._show_detail(win, canvas, subject):
            win.destroy()
            return
        self._wire_cursor(canvas)
        view = Adw.ToolbarView()
        view.add_top_bar(head)
        view.set_content(box)
        win.set_default_size(1000, 680)
        app = self.get_application()
        if app is not None:
            win.set_application(app)
        win.set_content(view)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_big_key, win, subject)
        win.add_controller(keys)
        win.connect("close-request", self._on_big_close, subject)
        self._big[subject] = (win, canvas.area, canvas)
        if isinstance(canvas.plot, impulse_view.Plot):
            win.set_focus(canvas.area)
        win.present()

    def _on_big_key(self, _c, keyval, _code, _state, win, subject):
        if keyval == Gdk.KEY_Escape:
            held = self._big.get(subject)
            if held and isinstance(held[2].plot, decay_view.Detail):
                selection = held[2].plot.selection
                if selection.locked:
                    selection.locked = False
                    held[2].redraw_decay()
                    return True
            if held and impulse_navigation.release(held[2]):
                return True
            win.close()
            return True
        return False

    def _on_big_close(self, _win, subject):
        held = self._big.pop(subject, None)
        if held:
            held[2].cancel()
        return False

    def _show_detail(self, win, canvas, initial=None):
        selector = canvas.selector
        if not selector.refresh(self, initial):
            return False
        subject = selector.subject
        plot = self._big_plot(subject)
        if plot is None:
            return False
        # The mean has no time-domain samples. Keep the take menu usable.
        mean = subject[0] == "face"
        if mean:
            canvas.controls.view.set_active(0)
        canvas.controls.view.set_sensitive(not mean)
        win.set_title(self._big_title(subject))
        self._bind_canvas(canvas, subject, plot)
        return True

    def _refresh_big(self, changed=None):
        # The original row owns its window. The menus choose the displayed
        # records independently in each open window, including after Undo.
        for win, area, canvas in list(self._big.values()):
            if changed is not None and changed is not canvas.selector:
                continue
            if not self._show_detail(win, canvas):
                win.close()

    def _wire_cursor(self, canvas):
        """Resolve the current painter after a refresh or a view switch."""
        if canvas.controls:
            impulse_navigation.connect(canvas)
        chart = weakref.ref(canvas)

        def moved(controller, x=None, y=None):
            current = chart()
            plot = current.plot if current else None
            if plot is not None and plot.set_cursor(x, y):
                if isinstance(plot, impulse_view.Plot):
                    current.controls.redraw()
                elif isinstance(plot, decay_view.Detail):
                    current.redraw_decay()
                else:
                    controller.get_widget().queue_draw()

        def pressed(gesture, _n, x, y):
            current = chart()
            plot = current.plot if current else None
            # Expanded impulses distinguish a click from a pan on release.
            if (isinstance(plot, impulse_view.Plot) and not current.strip
                    and plot.click(x, y)):
                current.area.grab_focus()
                gesture.set_state(Gtk.EventSequenceState.CLAIMED)
                current.controls.redraw()
            elif isinstance(plot, decay_view.Detail) and plot.click(x, y):
                current.area.grab_focus()
                gesture.set_state(Gtk.EventSequenceState.CLAIMED)
                current.redraw_decay()
            elif isinstance(plot, cv.Plot) and plot.state.hit(
                    plot.pick_at(x, y), _ctrl_down(gesture)):
                gesture.set_state(Gtk.EventSequenceState.CLAIMED)
                self._repaint_curves()

        mo = Gtk.EventControllerMotion()
        mo.connect("motion", moved)
        mo.connect("leave", moved)
        canvas.area.add_controller(mo)
        cl = Gtk.GestureClick()
        cl.set_button(1)
        cl.connect("pressed", pressed)
        canvas.area.add_controller(cl)

    def _repaint_curves(self):
        for a in self._page.get("canvases", []):
            a.queue_draw()
        for _w, area, _h in self._big.values():
            area.queue_draw()

    def _on_legend_motion(self, _ctrl, x, y):
        plot = self._page.get("plot") if self._page else None
        if plot is None:
            return
        name = plot.legend_at(x, y)
        if name != plot.state.hover:
            plot.state.hover = name
            self._repaint_curves()
        if plot.set_cursor(x, y):
            self._page["graph"].queue_draw()

    def _on_legend_leave(self, _ctrl):
        plot = self._page.get("plot") if self._page else None
        if plot is None:
            return
        left = plot.set_cursor(None, None)
        if plot.state.hover is not None:
            plot.state.hover = None
            self._repaint_curves()
        elif left:
            self._page["graph"].queue_draw()

    def _on_legend_press(self, gesture, _n, x, y):
        plot = self._page.get("plot") if self._page else None
        if plot is None:
            return
        # a press that changes nothing is not claimed, so the
        # card's own fold click still works through the canvas
        if plot.state.hit(plot.pick_at(x, y), _ctrl_down(gesture)):
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            self._repaint_curves()

    def _partner_ghost(self, ch):
        """(curve, label) of the mirror partner's compensated mean --
        a dashed reference for the PAIR's symmetry -- or (None, None).
        The ghost is drawn WHERE IT LANDED. The drive difference
        is subtracted when it is knowable, because that is
        accounting for what we did to the machine and not a claim
        about the measurement; nothing else is corrected. It used to
        be slid onto this channel by the 200-2000 Hz band means
        whenever the level claim could not be made, which lined the
        curves up beautifully and deleted the very thing the
        operator was looking at: a level gap between two channels is
        a FACT, and it is the first sign of a different coupler, a
        moved gain knob or a seal that leaks on one side. Bitter
        truth over sweet lie -- the gap stays on the graph and the
        label says only that the level is not ours to vouch for.

        The ghost is drawn whenever there is something to draw. It
        used to be suppressed when the two channels sat on different
        capture columns, on the theory that different columns mean
        different capsules -- which hid the comparison from everyone
        whose fixture has two working capsules, and hid it on the
        strength of an equation that is false anyway: a column is a
        wire, not a microphone. Nothing is drawn only when the
        channel has no L<->R partner or the partner has no takes."""
        if self.session is None:
            return None, None
        pk = ms.mirror_key(self.ch_keys[ch])
        if pk is None or pk not in self.ch_keys:
            return None, None
        p = self.ch_keys.index(pk)
        key = self.ch_keys[ch]
        if not self.session.takes_of(pk):
            return None, None
        # the TAKES say which column saw them: a dropdown touched
        # today must not change how yesterday's takes are read
        cap_p = measure_build.capsule_of(self.session.takes_of(pk),
                                         self.mic_of.get(p, p))
        cap_c = measure_build.capsule_of(self.session.takes_of(key),
                                         self.mic_of.get(ch, ch))
        pavg, _sp = self.session.average_and_spread(pk)
        if pavg is None:
            return None, None
        shift = self.session.drive_shift_db(pk, key)
        claim = measure_build.partner_claim(
            cap_p is not None and cap_p == cap_c, shift is not None)
        where = pavg + shift if shift is not None else pavg
        if claim == "level":
            return where, "%s mean" % pk
        return where, "%s mean, no level claim" % pk

    # ---- callbacks (config) -----------------------------------------------
    def _on_pw_state(self, st):
        """The shared heartbeat refresh drives the whole window: keep the
        input list current, then reconcile the target sink against the
        graph. One pipewire poll feeds this instead of a window timer."""
        # Reconnection can rebuild the session. Adopt the latest graph
        # only after the result is in the session that captured it.
        if self._busy:
            self._pending_graph = st
            return False
        self._refresh_sources_from(st.sources)
        self._reconcile_source(st)
        self._refresh_sinks_from(st)
        self._reconcile_sink(st)
        return False

    def _refresh_sinks_from(self, st):
        """The shared picker mirrors the graph; the doctrine
        (the target sink always listed, gone when the graph
        lost it, the selection never dangling) lives in
        picker.py now, one implementation for both windows."""
        rows = pw_backend.list_playback_entries_from(st.sinks)
        self.picker.refresh(rows)
        hit = pw_backend.find_port_entry(rows,
                                         getattr(self, "_pending_out",
                                                 None))
        if hit is not None:
            self._pending_out = None
            self._retarget(hit["node"], hit["desc"])

    def _on_sink_pick(self, node, desc):
        """A user pick from the shared picker; vetoed while a
        sweep runs (the dropdown is insensitive then, this is
        the second lock on the same door)."""
        if self._busy:
            return False
        if pw_backend.is_card_entry(node):
            # an output behind another profile: switch, remember what
            # to watch for, and veto -- the row just chosen is about
            # to stop existing, and the one that replaces it has a
            # name we cannot know yet
            self._pending_out = pw_backend.switch_to_port(
                node, self.picker.core.sinks)
            return False
        self._retarget(node, desc)

    def _retarget(self, node, desc):
        """Move the sitting to another output, keeping everything
        that is the sitting's: the profile, its takes, the rig and
        the cals. The park-then-rebuild is _on_close's own
        sequence -- the canvas is persisted first, the session
        torn down, then reconstructed on the new sink, which
        re-adopts the stored takes. Volume memory and the mic
        home are per-sink and follow the switch."""
        if node == self.sink_node or self._busy:
            return
        self._commit_name()
        if self.session is not None and self._entered:
            try:
                self.session.__exit__(None, None, None)
            except Exception:
                pass
            self._entered = False
        self.session = None
        self._show_limit(None)
        self.sink_node = node
        self.sink_desc = desc
        # legal even when the retarget arrives through a pick:
        # the shell defers its mirror to idle (the synchronous
        # select here is what segfaulted the gone-to-live
        # retarget in the field)
        self.picker.select(node, desc)
        try:
            self._persist_mic()          # the new home learns the rig
        except Exception:
            pass
        self._ensure_session(arm=False, quiet=True)
        self._refresh_volume()
        GLib.idle_add(self._on_pw_state, self._pw)
        self._refresh_all()
        self._update_pult()

    def _reconcile_sink(self, st):
        """The session belongs to its sink: alive or Unavailable.
        Auto-chasing the default stays dead -- stay-or-go prompts
        made sense only when the wizard owned unsaved takes. A
        USER retarget is different (field verdict): the profile
        is the headphones, the sink is merely the route, so the
        header picker moves the sitting deliberately -- parked
        first, rebuilt on the new sink, takes re-adopted."""
        alive = any(s["name"] == self.sink_node for s in st.sinks)
        self._set_sink_gone(not alive)
        positions = self._positions()
        if (alive and not self._busy
                and (self._sweep_device != pw_backend.live_device_key(self.sink_node)
                     or list(positions.items()) != list(self.routing.positions.items()))):
            self._refresh_routing()

    def _refresh_sources_from(self, sources):
        """The mic picker wears the sink picker's doctrine: the
        selected rig is never substituted. An unplugged mic
        keeps its row, the mic banner names the state, and only
        the user (or the rig's return) moves anything --
        auto-falling to row 0 is how a foreign mic used to hide
        the measured takes."""
        prev = [s["name"] for s in self.sources]
        self.sources = pw_backend.list_capture_entries_from(sources)
        self.mic_picker.refresh(self.sources)
        self._adopt_pending_port()
        self._lock_baked_rows()
        if [s["name"] for s in self.sources] != prev:
            self._refresh_all()

    def _sink_present(self):
        return any(s["name"] == self.sink_node for s in self._pw.sinks)

    def _source_present(self):
        return self._selected_source() is not None

    def _reconcile_source(self, st):
        """The rig is never substituted: a vanished mic keeps
        the selection, the banner names the state, the pult
        locks, measuring waits. On the rig's return the mic
        state re-derives and the session rebuilds
        against it."""
        node = self.mic_picker.core.node
        gone = bool(node) and not self._source_present()
        if gone and self._mic_gone and self._entry_for(node):
            # A bare key saved before ports were supported can first
            # resolve to a jack when the mic returns after opening.
            self._prefill_from_memory()
            return
        if gone == self._mic_gone:
            return
        self._mic_gone = gone
        if self.mic_inputs is not None and gone:
            self.mic_inputs.inputs.popdown()
            self.mic_inputs.assign.popdown()
            self.mic_inputs.set_sensitive(False)
        self.mic_banner.set_revealed(gone)
        self._update_pult()
        if not gone and node:
            self._adopt_selected_source()


    def _set_sink_gone(self, gone):
        if gone and self._limit_dialog is not None:
            self._limit_dialog.cancel(dismiss=True)
        if gone == self._sink_gone:
            return
        self._sink_gone = gone
        if gone:
            self._show_limit(None)
        # field verdict: the banner names the state and the
        # insensitivity shows where it bites -- no homebrew
        # badges, no loose prose outside a card
        self.gone_banner.set_revealed(gone)
        if not gone:
            self._refresh_all()
        else:
            self._sweep_choices.clear()
            self._refresh_routing()

    def _on_mic_pick(self, node, desc):
        """A deliberate re-pick from the mic picker: the pick IS
        the exit from the gone state (field doctrine: only the
        user or the rig's return moves the mic).

        A row for a port behind another profile speaks for no node
        yet, so it is a DOOR rather than a choice: switch the card
        and veto the pick, and the port arrives as an ordinary row
        when the graph settles. Nothing here handles the output
        going away with it -- an output that leaves is an output
        that leaves, whether a profile switch or a pulled cable
        took it, and the window already has one banner and one
        heartbeat for that.

        Vetoed while a run is on, as the output's pick is: the list is
        insensitive then (_lock_baked_rows), this is the second lock
        on the same door."""
        if self._busy:
            return False
        if pw_backend.is_card_entry(node):
            return self._switch_card_for(node)
        if self._mic_gone:
            self._mic_gone = False
            self.mic_banner.set_revealed(False)
            self._update_pult()
        self._apply_entry_route()
        self._adopt_selected_source(chosen=True)

    def _switch_card_for(self, key):
        """Put the card on the profile that carries this port, then
        let the ordinary refresh find it. Returns False so the
        picker rolls its selection back: the row that was chosen is
        about to stop existing, and the row that replaces it is a
        different one."""
        self._pending_port = pw_backend.switch_to_port(key,
                                                       self.sources)
        return False

    def _adopt_pending_port(self):
        """After a profile switch the port arrives as an ordinary
        row; select it once, then forget it. One shot on purpose --
        a port that never arrives must not keep moving the
        selection under the person's hand."""
        hit = pw_backend.find_port_entry(
            self.sources, getattr(self, "_pending_port", None))
        if hit is None:
            return
        self._pending_port = None
        self.mic_picker.select(hit["name"], hit["desc"])
        self._on_mic_pick(hit["name"], hit["desc"])

    def _apply_entry_route(self):
        """A row names a jack, so choosing it moves the card there
        -- the route belongs to the device, which is why GNOME
        follows us and why we must follow it. Off the main loop:
        pw-cli is a subprocess and a route change makes the graph
        churn. Nothing is read back here; the next heartbeat brings
        the new state."""
        src = self._selected_source() or {}
        route = src.get("route")
        if not route or route.get("active"):
            return

        def work():
            try:
                pw_backend.set_input_route(route)
            except Exception as e:
                debug.log("input route: %s" % e)

        self._input_jobs.submit(work)

    def _adopt_selected_source(self, chosen=False):
        """chosen says a HAND moved the picker, which is the one
        thing a load cannot claim: the rig it names is saved even
        when nothing has been said about it yet."""
        src = self._selected_source()
        debug.mic_trace("adopt src=%r core=%r in_list=%s"
                     % ((src or {}).get("name"),
                        self.mic_picker.core.node,
                        any(s["name"] == self.mic_picker.core.node
                            for s in self.sources)))
        if chosen and not src:
            return
        self._load_inputs(src)
        # the rig is row context: take passports compare against
        # the SELECTED mic, so a rig switch rebuilds the rows.
        # Field-caught with the liberty profile: opened native
        # (E.A.R.S), switched to the Umik in place -- the rows
        # kept their open-time _rig_group=None and no header
        # appeared, while the tooltip (built unconditionally)
        # kept telling the truth. The data was clean; the rows
        # were stale.
        self._rebuild_page()
        self._rebuild_map_slots()
        self._sync_cal_labels()
        if chosen:
            self._commit_name()
            before = self.memory.for_sink(self.sink_node).get("mic_profile")
            self._persist_mic(chosen=True)
            after = self.memory.for_sink(self.sink_node).get("mic_profile")
            if before != after:
                self.parent._push_history("Change Measurement Mic",
                                          measure_prefs.MicChoice(self.sink_node, before, after))
        self._rebuild_session()
        # THE LEVEL TRAVELS ONE WAY ONLY: _ensure_session reads
        # the pair's memory when it builds the session, and
        # _refresh_volume reads it when no level is established
        # yet. A restore here was a second door to the same
        # number, and it was shut anyway -- _rebuild_session
        # above leaves self.session None until the constructor
        # arms it, so the branch could never fire at open.
        self._refresh_volume()
        # the field's stale verdict: the pult judged BEFORE the
        # mic was born (constructor order), the prefill then
        # bound the canonical node, and nobody re-judged -- the
        # "mic not resolved" text and the locked buttons
        # outlived their own truth until the next graph event.
        # The law: the court sits again after every move of the
        # rig -- prefill, profile restore, user pick, cal alike.
        self._update_pult()
        self._sync_input_gain()

    def _load_inputs(self, src):
        self._recompute_mic()
        self.cal = {}
        if src:
            prof = self.mic_store.match(pw_backend.live_device_key(src["name"]))
            for k, path in (prof or {}).get("cal", {}).items():
                if k.isdigit():
                    self.cal[int(k)] = path
            self._load_knees(src)

    def _show_rig_edit(self, change):
        if isinstance(change, measure_prefs.InputGain):
            # Keep the working copy in step with the saved one, even
            # when the user has since selected another input tab.
            name, route, col = change.key
            self._gain_set[change.key] = self.memory.input_fader(name, col)
            if self._gain_seeded == change.key:
                self._gain_seeded = None
            if change.sensitivity is not None:
                self._show_rig_edit(change.sensitivity)
            current = self._knee_key()
            if (current and current[:2] == (name, route)
                    and col in self.mic_cols and self._gain_ok):
                self._refresh_gain()
                self._sync_level_fader()
                # The last graph dump may predate the drag. Queue the
                # restored vector behind any outstanding fader writes.
                self._sync_input_gain(force=True)
            return
        if isinstance(change, measure_prefs.MicChoice):
            if change.sink == self.sink_node:
                self._pending_port = None
                self._prefill_from_memory()
            return
        if isinstance(change, measure_prefs.SweepLimitEdit):
            if (change.pid, change.device) == (self.edit_pid, self._limit_device):
                self._show_limit(change.device)
            return
        if isinstance(change, measure_prefs.SweepLevel):
            if (change.sink, change.source) == (self.sink_node, self._source_name()):
                level = self.memory.volume_for(change.sink, change.source)
                if self.session is not None:
                    self.session.set_level(level)
                self._refresh_volume()
            return
        # Drop cached verdicts even when disconnected. Otherwise a
        # later reconnect/close could write the undone knee back.
        profile = self.mic_store.get(change.pid)
        if not profile:
            return
        node = profile["node_match"]
        self._knee = {k: v for k, v in self._knee.items() if k[0] != node}
        if self.mic_picker.core.node != node:
            return
        self._load_inputs(self._selected_source())
        self._rebuild_map_slots()
        self._update_pult()
        self._sync_level_fader()

    def _rebuild_session(self):
        """The input or the capture width changed: the session's cfg
        is baked at construction, so rebuild it and re-adopt the
        stored takes rather than measure with a stale one.

        An ENTERED session is torn down first, the same __exit__ the
        window's own close and retarget already use. It used to be
        locked instead, and the lock could not do the job it was
        given: it never protected a profile from mixed rigs (close
        the window, reopen, and any mic measures into the same
        takes), while it did stop a person who had just swept the
        wrong jack from moving to the right one. It also never
        lifted -- _entered is set by the first sweep and cleared by
        nothing, so a sweep cancelled with Stop, or a take deleted,
        left the row dead with nothing recorded.

        A window that opened with no rig has nothing to tear down and
        everything to build, so there is no early return here: the
        guard that stood at the top made the one door to a first
        session unreachable, and a mic picked in an open window left
        the canvas empty until the window was opened again.
        """
        if self._entered:
            try:
                self.session.__exit__(None, None, None)
            except Exception:
                pass
            self._entered = False
        self.session = None
        self._canvas_ids = {}
        self._canvas_session = None
        self._ensure_session(arm=False, quiet=True)
        self._refresh_all()

    def _positions(self):
        """Card positions survive a change of profile. A playback
        spread never selects a sweep output."""
        if not self.sink_node:
            return {}
        channels = self._pw_output_channels(self.sink_node)
        pins = self.parent.store.pins_for(
            pw_backend.live_device_key(self.sink_node))
        return eq.output_positions(channels, pins)

    def _play_map(self, positions=None):
        """One physical output per target. Only a sole match is implicit."""
        if positions is None:
            positions = self._positions()
        device = pw_backend.live_device_key(self.sink_node) if self.sink_node else None
        if device != self._sweep_device:
            self._sweep_choices.clear()
            self._sweep_device = device
        self._sweep_choices = {
            key: out for key, out in self._sweep_choices.items()
            if key in self.ch_keys and positions.get(out) == key}
        chosen = {}
        for key in self.ch_keys:
            outputs = [out for out, pos in positions.items() if pos == key]
            chosen[key] = (outputs[0] if len(outputs) == 1
                           else self._sweep_choices.get(key))
        return chosen

    def _pick_sweep(self, _action, value):
        device, target, output = value.unpack()
        if (self._busy or not self.sink_node
                or target != self._key_of(self._selected_ch)
                or device != self._sweep_device
                or device != pw_backend.live_device_key(self.sink_node)
                or self._positions().get(output) != target):
            return
        self._sweep_choices[target] = output
        self._refresh_routing()

    def _refresh_routing(self):
        """Update sweep eligibility and passport drift without rebuilding takes."""
        self._dress_outputs()
        self._sync_level_fader()
        self._update_pult()

    def _dress_sweep(self):
        key = self._key_of(self._selected_ch)
        outputs = [out for out, pos in self.routing.positions.items()
                   if key and pos == key]
        self._via.set_visible(bool(key))
        # The header already explains how to assign a missing output.
        # Keep Record via on the same line when switching targets.
        hint = None
        if key and not outputs:
            hint = (self._output_hint(key) if self.routing.positions
                    else "No output available")
        self._via.set_tooltip_text(hint)
        selected = self._mapped_targets.get(key)
        self._via_label.set_visible(len(outputs) < 2 or bool(selected))
        self._via_output.set_visible(len(outputs) < 2)
        self._via_output.set_text(outputs[0] if len(outputs) == 1 else "—")
        self._via_picker.popdown()
        self._via_picker.set_visible(len(outputs) > 1)
        self._via_picker.set_sensitive(not self._busy)
        if len(outputs) < 2:
            self._via_picker.set_menu_model(None)
            return
        self._via_picker.set_label(selected or "Sweep via…")
        self._via_action.set_state(GLib.Variant(
            "(sss)", (self._sweep_device, key, selected or "")))
        menu = Gio.Menu()
        for out in outputs:
            item = Gio.MenuItem.new(out, None)
            item.set_action_and_target_value(
                "measure.sweep-via", GLib.Variant("(sss)", (self._sweep_device, key, out)))
            menu.append_item(item)
        self._via_picker.set_menu_model(menu)

    def _pw_output_channels(self, node):
        """The sink's channels, off the heartbeat's own snapshot.

        Asking pw_backend directly costs a pw-dump SUBPROCESS, and this
        is called from the tab row and the Add menu -- at window open
        and again on every refresh. That is what made the window take a
        visible moment to appear. The rule this window already learned
        once, when switching a route froze it long enough for the shell
        to offer Force Quit: anything that shells out rides the
        heartbeat's dump or goes off the main loop."""
        for s in (self._pw.sinks or []):
            if s.get("name") == node:
                return list(s.get("channels") or [])
        return []

    def _assert_entry_route(self):
        """Put the card on the jack this rig IS, right before the
        sweep. The identity carries the jack now, so there is
        nothing separate to remember -- but the route belongs to the
        device and anyone may move it, and a sweep aimed at the
        wrong jack records silence. Synchronous on purpose: this
        runs on the worker thread, before the sound."""
        route = self._run_source.get("route")
        if not route or route.get("active"):
            return
        try:
            pw_backend.set_input_route(route)
        except Exception as e:
            debug.log("assert input port: %s" % e)
            return
        debug.mic_trace("input port asserted: %s"
                        % route.get("description"))

    def _recompute_mic(self):
        self.mic_ch = self._mic_channels()
        self.mic_cols = self._declared_cols()
        if self.mic_col not in self.mic_cols:
            self.mic_col = self.mic_cols[0] if self.mic_cols else None
        self.mic_of = self._mic_of_map()

    def _declared_cols(self):
        """Which columns of this card carry a capsule, per the hand.

        Disabled inputs keep their calibration and sensitivity on disk.
        """
        src = self._selected_source()
        prof = self.mic_store.match(pw_backend.live_device_key(src["name"])) if src else None
        if not prof:
            return []
        return [c for c in self.mic_store.columns_of(prof["id"])
                if 0 <= c < self.mic_ch]

    def _point_col(self, col, keys):
        """Update the rig without dropping targets from other profiles."""
        if self._busy or not (0 <= col < self.mic_ch):
            return
        by_name = dict(self._stored_takes())
        for key in keys:
            by_name[key] = col
        if col not in self.mic_cols:
            self.mic_cols = sorted(self.mic_cols + [col])
        self.mic_col = col
        label = ("Assign Input to " + ", ".join(keys) if keys else
                 "Enable Input " + self._mic_labels()[col])
        self._save_inputs(label, by_name)

    def _unassign_target(self, key):
        if self._busy or len(self.mic_cols) < 2:
            return
        by_name = dict(self._stored_takes())
        by_name.pop(key, None)
        self._save_inputs("Unassign Input from " + key, by_name)

    def _undeclare_col(self, col):
        """Disconnect an input without discarding its calibration or gain."""
        if self._listening(col) or self._busy or col not in self.mic_cols:
            return
        self.mic_cols = [c for c in self.mic_cols if c != col]
        if self.mic_col == col:
            self.mic_col = self.mic_cols[0] if self.mic_cols else None
        self._save_inputs("Disable Input " + self._mic_labels()[col])

    def _save_inputs(self, label, by_name=None):
        self._takes_pending = by_name
        try:
            self._save_mic_edit(label, by_hand=True)
        finally:
            self._takes_pending = None
        self._recompute_mic()
        self._rebuild_map_slots()
        # Seed newly enabled inputs before comparing the recording gain.
        self._update_pult()
        self._sync_level_fader()
        self._sync_input_gain()

    def _mic_channels(self):
        src = self._selected_source()
        if not src:
            # NO MICROPHONE, NO COLUMNS. Two was a placeholder from
            # when the width was clamped there anyway, and it showed as
            # a card with channels L and R, a sensitivity fader and an
            # offer to calibrate "L" -- for a microphone that had not
            # been chosen. The same fiction the targets carried until
            # they were born from the card instead of from a constant.
            return 0
        # No stored override. It existed because a card could enumerate
        # a width it did not capture, and a hand could correct it -- but
        # the correction was a COUNT, and a count cannot say which wire
        # carries what. The per-target column picker says it exactly,
        # and a stale stored 2 was what kept his sixteen-column
        # interface showing L and R.
        return pw_backend.source_width(src)

    def _mic_labels(self):
        """A capture column wears the name the CARD gives it.

        His ports read capture_AUX0..capture_AUX15 and the picker was
        offering Column 0..Column 15 -- a numbering I invented while
        the width was still clamped to two and there was nothing real
        to read. The source has carried its channel names in the
        heartbeat's snapshot since the width became honest, so the
        column is called what the card calls it, and a name in the
        picker matches a name in pw-top.

        Mono and L/R survive for a rig that has no names of its own,
        because that is what everyone calls those."""
        src = self._selected_source() or {}
        names = list(src.get("channels") or [])
        if len(names) == self.mic_ch and self.mic_ch > 1:
            # Tabs are keyed by label. Some interfaces repeat UNKNOWN.
            duplicates = {n for n in set(names) if names.count(n) > 1}
            return [f"{name} ({i + 1})" if name in duplicates else name
                    for i, name in enumerate(names)]
        if not self.mic_ch:
            return []
        if self.mic_ch == 1:
            return ["Mono"]
        if self.mic_ch == 2:
            return ["L", "R"]
        return ["Column %d" % i for i in range(self.mic_ch)]

    def _mic_of_map(self):
        """Which declared column captures each target, BY THE HAND.

        With ONE declared column there is nothing to choose and nothing
        to record: it captures everything, and the question is never
        asked. With two or more the hand says, per column, and a target
        nobody named is not captured by anybody -- which the window
        reports rather than papering over.

        What stood here was a guess: the right side on the second
        column, the rest on the first. It was right for a two-capsule
        rig sitting the obvious way round and silently wrong for every
        other arrangement, and nothing on screen said which it was.
        """
        cols = self.mic_cols
        if not cols:
            return {}
        if len(cols) == 1:
            # ONE MICROPHONE CAPTURES EVERY TARGET -- his rule, and it
            # is the whole answer for most rigs: nothing is asked, on a
            # stereo set and on a 7.1 set alike. A menu item saying
            # "all targets" would have been the same rule spelled as a
            # click, which he refused for exactly that reason.
            return {k: cols[0] for k in range(len(self.ch_keys))}
        by_name = self._stored_takes()
        m = {}
        for k, key in enumerate(self.ch_keys):
            col = by_name.get(key)
            if col in cols:
                m[k] = col
        return m


    def _stored_takes(self):
        src = self._selected_source()
        prof = self.mic_store.match(pw_backend.live_device_key(src["name"])) if src else None
        return self.mic_store.takes_of(prof["id"]) if prof else {}


    def _takes_of_col(self, col):
        """The targets this column captures, in profile order.

        The EFFECTIVE answer, so the rule is visible: a lone capsule
        reads as capturing all of them, which is what it does, rather
        than as capturing the one target that happened to be named
        while declaring it.
        """
        return [self.ch_keys[k] for k, c in sorted(self.mic_of.items())
                if c == col and 0 <= k < len(self.ch_keys)]


    def _cal_testimony(self, path):
        """The slot's cloud: ONE number -- foreign profiles --
        in a colored pill, everything verbal in the tooltip
        (the architect's dress code: every row equally
        dressed, the noise off the surface). The color is the
        WEIGHT of the statistical anomaly, never a verdict --
        the analog doctrine stands, the one who knows the
        analog layer judges. Native-only biography is an echo
        and shows nothing. Returns (count, severity, tip) or
        three Nones."""
        try:
            sha = measure_build.cal_sha_cached(path)
        except OSError:
            return None, None, None
        entries = measure_build.cal_biography(
            self.parent.store.profiles.values(), sha)
        if not entries:
            return None, None, None
        me = _node_identity(self.mic_picker.core.node)
        f_prof, n_prof = set(), set()
        f_takes = 0
        f_lines = []
        for e in entries:
            if _node_identity(e["node_match"]) == me:
                n_prof.update(e["profiles"])
                continue
            f_prof.update(e["profiles"])
            f_takes += e["count"]
            f_lines.append("%s: %s" % (e["name"], ", ".join(
                "%s (%d)" % (pn, c)
                for pn, c in sorted(e["profiles"].items()))))
        sev = measure_build.badge_severity(
            len(n_prof), len(f_prof))
        if sev is None:
            return None, None, None
        tip = ("used with another rig in %d profile%s "
               "\u00b7 %d take%s"
               % (len(f_prof), "" if len(f_prof) == 1 else "s",
                  f_takes, "" if f_takes == 1 else "s"))
        for ln in f_lines:
            tip += "\n" + ln
        if not n_prof:
            tip += "\nthis pairing has no prior takes"
        return len(f_prof), sev, tip

    _badge_css_installed = False

    @classmethod
    def _install_badge_css(cls):
        if cls._badge_css_installed:
            return
        cls._badge_css_installed = True
        css = Gtk.CssProvider()
        data = """
        .cal-badge {
          border-radius: 10px;
          padding: 1px 8px;
          font-size: 0.85em;
        }
        .cal-badge.green {
          background-color: alpha(@success_bg_color, .2);
          color: @success_color;
        }
        .cal-badge.amber {
          background-color: alpha(@warning_bg_color, .25);
          color: @warning_color;
        }
        .cal-badge.red {
          background-color: alpha(@error_bg_color, .2);
          color: @error_color;
        }
        """
        if hasattr(css, "load_from_string"):
            css.load_from_string(data)
        else:
            css.load_from_data(data.encode())
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), css,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    def _rebuild_cal_row(self):
        self._install_badge_css()
        grp = getattr(self, "cal_group", None)
        if grp is None:
            return
        for row in (list(getattr(self, "cal_rows", []))
                    + list(getattr(self, "knee_rows", []))):
            if row.get_parent() is not None:
                grp.remove(row)
        self.cal_rows = []
        # their own list: cal_rows is zipped with cal_cols in
        # _sync_cal_labels, and a sensitivity row in that list would be
        # paired with the next column and given a calibration's text
        self.knee_rows = []
        self.cal_cols = []
        self.cal_btns = {}
        self.cal_badges = {}
        self.cal_clears = {}
        labels = self._mic_labels()
        # ONE column: the one the tab in view reads. A row per column
        # asked which of sixteen belonged to the target on screen; the
        # answer is directly above it now.
        # THE COLUMN IN VIEW, which is the tab above these rows. It
        # used to be the column the selected TARGET reads, back when
        # the card had one channel for the whole rig and no strip of
        # its own -- so the fader under a picker pointed at whatever
        # the target picker said.
        used = [self.mic_col] if self.mic_col is not None else []
        for i in used:
            # ONE row: the fader, its search, and the line that says
            # where it stands. No heading -- a fader in this card IS
            # the sensitivity, and a title would cost a line of a card
            # he is deliberately shortening. The column is named by
            # the row above it.
            frow = Adw.PreferencesRow()
            frow.set_activatable(False)
            # SIX, not two: the audit keeps every spacing on the 6px
            # grid, and a stray two here was the one finding in the
            # whole window
            fcol = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            fbox = Gtk.Box(spacing=6)
            for side in ("start", "end"):
                getattr(fbox, "set_margin_" + side)(12)
            fbox.set_margin_top(6)
            # ONE scale, re-parented rather than rebuilt: it carries
            # the operator's hand position, and a fresh widget on every
            # tab change would drop it
            old_parent = self.gain_spin.get_parent()
            if old_parent is not None:
                old_parent.remove(self.gain_spin)
            fbox.append(self.gain_spin)
            # a microphone with an arrow down its stand, beside the
            # fader it walks. The word "Find" said nothing about WHAT
            # was being found, and this row has no heading to say it
            kb = Gtk.Button()
            kb.set_icon_name("pde-find-gain-symbolic")
            # Keep the button level with the trough above the mark.
            kb.set_valign(Gtk.Align.START)
            kb.add_css_class("flat")
            kb.set_tooltip_text(
                "Walk this input's gain in SILENCE -- nothing is played "
                "-- and find where the microphone's own noise stops "
                "being buried in the converter's. Below that point SNR "
                "is being thrown away; above it more gain buys nothing "
                "and costs headroom. Decibels here are the CONTROL's "
                "own axis, not the card's.")
            kb.connect("clicked", self._on_knee)
            kb.set_sensitive(self._knee_btn_live())
            fbox.append(kb)
            fcol.append(fbox)
            krow = Gtk.Label(xalign=0.0)
            krow.add_css_class("dim-label")
            krow.add_css_class("caption")
            krow.set_wrap(True)
            for side in ("start", "end"):
                getattr(krow, "set_margin_" + side)(12)
            krow.set_margin_bottom(6)
            fcol.append(krow)
            frow.set_child(fcol)
            grp.add(frow)
            self.knee_rows.append(frow)
            self.knee_row = krow
            self.knee_btn = kb
            row = Adw.ActionRow()
            row.set_title("%s calibration" % labels[i])
            badge = Gtk.Label()
            badge.add_css_class("cal-badge")
            badge.set_valign(Gtk.Align.CENTER)
            badge.set_visible(False)
            row.add_suffix(badge)
            self.cal_badges[i] = badge
            rm = Gtk.Button(label="Remove")
            rm.set_valign(Gtk.Align.CENTER)
            rm.add_css_class("flat")
            rm.set_visible(False)
            rm.set_tooltip_text(
                "Measure with no calibration on this capture "
                "channel. Takes already recorded keep the "
                "calibration they were made with.")
            rm.connect("clicked", self._make_cal_clear_cb(i))
            row.add_suffix(rm)
            self.cal_clears[i] = rm
            btn = Gtk.Button(label="Choose\u2026")
            btn.set_valign(Gtk.Align.CENTER)
            btn.add_css_class("flat")
            btn.connect("clicked", self._make_cal_cb(i))
            row.add_suffix(btn)
            row.set_activatable_widget(btn)
            grp.add(row)
            self.cal_rows.append(row)
            self.cal_cols.append(i)
            self.cal_btns[i] = btn
            # SENSITIVITY, sibling of the calibration and for the same
            # reason: both are the provenance of the microphone plugged
            # into THIS column, they share an owner and a lifetime, and
            # the store keeps them in one record. On the microphone's
            # fader row it read as a property of the card, and that row
            # cannot say which column a knee was measured on -- this
            # row's own title does, so the line under it stays short.
        self._ensure_cal_manage_row()
        self._refresh_cal_manage()
        self._sync_cal_labels()

    def _ensure_cal_manage_row(self):
        """The recorded-calibration library, in the RIG's card.

        It was under the capture column for a while, which read as if
        it belonged to the target being measured. It does not: it is
        every calibration this app has ever recorded, and it belongs
        beside the microphone."""
        if not hasattr(self, "cal_manage_row"):
            r = Adw.ActionRow()
            r.set_title("Recorded calibrations")
            b = Gtk.Button(label="Manage\u2026")
            b.set_valign(Gtk.Align.CENTER)
            b.add_css_class("flat")
            b.connect("clicked", lambda *_: self._open_cal_manager())
            r.add_suffix(b)
            r.set_activatable_widget(b)
            self.cal_manage_row = r
            self.mic_group.add(r)
        else:
            # the rows above it are removed and re-added on every
            # rebuild, and Adw.PreferencesGroup.add appends, so this
            # one has to be pushed back down or it climbs above them.
            # Same shape as the transport: an invariant belongs to the
            # code that adds rows.
            r = self.cal_manage_row
            if r.get_parent() is not None:
                self.mic_group.remove(r)
                self.mic_group.add(r)

    def _rebuild_map_slots(self):
        """Keep the Inputs popover open while the user checks several inputs."""
        grp = getattr(self, "mic_group", None)
        if grp is None:
            return
        src = self._selected_source() or {}
        identity = ((src.get("name"), src.get("id"), tuple(self._mic_labels()))
                    if self.mic_ch else None)
        if identity != self._input_identity:
            if self.mic_inputs is not None:
                grp.remove(self.mic_inputs)
            self._input_identity = identity
            self.mic_inputs = MicInputs(self) if identity else None
            if self.mic_inputs is not None:
                grp.add(self.mic_inputs)
        if self.mic_inputs is not None:
            self.mic_inputs.set_sensitive(not self._mic_gone)
            self.mic_inputs.sync()
        self.cal_group = grp
        self._rebuild_cal_row()
        self._dress_act_row()

    def _listening(self, col):
        return col is not None and col == self._run_col

    def _can_toggle_input(self, col):
        return not self._mic_gone and not self._busy

    def _dress_col_buttons(self):
        if self.mic_inputs is not None:
            self.mic_inputs.refresh_actions()

    def _on_col_pick(self, col):
        if self._busy or col not in self.mic_cols or col == self.mic_col:
            return
        self.mic_col = col
        self._rebuild_cal_row()
        self._dress_col_buttons()
        self._sync_level_fader()
        self._update_pult()

    def _focus_input(self, *_):
        if self._busy or self._mic_gone:
            return
        if self.mic_inputs is None:
            self._source_btn.grab_focus()
            self._source_btn.popup()
        else:
            self.mic_inputs.focus_input(self.mic_of.get(self._selected_ch))

    def _dress_record(self, target):
        self._record_link.set_visible(bool(target))
        self._record_link.set_sensitive(not self._busy and not self._mic_gone
                                        and bool(self.mic_inputs or self.sources))
        col = self.mic_of.get(self._selected_ch)
        labels = self.mic_inputs.labels if self.mic_inputs is not None else []
        name = labels[col] if col is not None and 0 <= col < len(labels) else None
        self._record_label.set_visible(bool(name))
        if self.mic_inputs is None:
            prompt = "Choose mic…"
        elif not self.mic_cols:
            prompt = "Select inputs…"
        else:
            prompt = "Assign input…"
        self._record_input.set_text(name or prompt)
        tip = "Show microphone settings for " + name if name else "Set up the microphone input"
        self._record_link.set_tooltip_text(tip)

    def _build_status(self):
        """The header reports progress without adding a control."""
        self._status_report = ""
        self._fit_ready = False
        self._status = Gtk.Box(spacing=6, visible=False, has_tooltip=True,
                               accessible_role=Gtk.AccessibleRole.STATUS)
        self._status_spinner = Gtk.Spinner(visible=False, valign=Gtk.Align.CENTER)
        self._status_icon = Gtk.Image()
        self._status_summary = Gtk.Label(
            max_width_chars=38,
            ellipsize=Pango.EllipsizeMode.END)
        self._status_summary.add_css_class("caption")
        self._status.append(self._status_spinner)
        self._status.append(self._status_icon)
        self._status.append(self._status_summary)
        self._status.connect("query-tooltip", self._status_tooltip)

    def _status_tooltip(self, _widget, _x, _y, _keyboard, tooltip):
        label = self._status_summary
        if (label.get_visible() and not label.get_layout().is_ellipsized()
                and label.get_text() == self._status_details):
            return False
        tooltip.set_text(self._status_details)
        return True

    def _say(self, text):
        if hasattr(self, "_status"):
            self._status_report = "" if text == "Ready" else (text or "")
            self._dress_status()

    def _dress_status(self):
        report = self._status_report
        fit = self._fit_ready and not self._busy
        summary = report or ("Ready to fit" if fit else "")
        hint = ("Ready to fit — close this window to hear your best version."
                if fit else "")
        self._status_details = "\n".join(filter(None, (report, hint)))
        self._status.update_property([Gtk.AccessibleProperty.LABEL],
                                     [self._status_details])
        self._status_summary.set_text(" ".join(summary.split()))
        self._status_spinner.set_visible(self._busy)
        self._status_spinner.set_spinning(self._busy)
        self._status_icon.set_visible(not self._busy)
        self._status_icon.set_from_icon_name(
            "object-select-symbolic" if fit else "dialog-information-symbolic")
        if fit:
            self._status_icon.add_css_class("success")
        else:
            self._status_icon.remove_css_class("success")
        self._status.set_visible(bool(summary))

    def _dress_act_row(self):
        """The play button names its target: a triangle alone leaves
        the person to remember which tab it obeys."""
        btn = getattr(self, "play_btn", None)
        if btn is None:
            return
        ch = self._selected_ch
        btn.set_tooltip_text(
            "Measure %s" % _speaker_name(self.ch_keys[ch])
            if 0 <= ch < len(self.ch_keys) else "Measure")

    # ---- the input meter, one bar per capture column ------------------
    #
    # His idea, and the best one of the evening: a card with sixteen
    # columns tells you nothing about which one the microphone is on.
    # Knock on the capsule, watch the list, see the column move. No
    # measurement, no guessing, no probe script.
    METER_FLOOR = -60.0          # the bottom of the bars
    METER_FALL = 40.0            # dB per second the display falls

    def _meter_wanted(self):
        """A tap costs a capture stream, so it runs only when it can
        be both useful and harmless: the window on screen, a rig that
        is actually THERE, and no sweep in flight -- during a sweep
        the only thing this window offers is Stop, and the capture
        belongs to the take.

        Present, not merely chosen, and by the window's OWN test --
        the same pair that darkens the transport and raises the
        banner. The picker keeps a vanished rig on purpose, so that a
        mic pulled out and put back is the same rig; asking the picker
        whether a mic exists answers a different question, and the
        field showed it at once: the banner said the mic was gone
        while the bars beside it still moved. One window, one idea of
        what present means."""
        return bool(self.get_mapped() and not self._busy
                    and self.mic_ch and self._source_present()
                    and not self._mic_gone)

    def _sync_inmeter(self):
        src = self._selected_source() or {}
        # its own claim to a live node, then the id. A door row
        # declares node = None and carries no id now, but a meter
        # is the last place to trust one field alone: what it taps
        # must be the node the picker resolves to and nothing else.
        node = src.get("id") if src.get("node") else None
        if not (self._meter_wanted() and node is not None):
            if self._inmeter.alive():
                self._inmeter.stop()
                self._meter_dark()
            return
        # THE TAP IS ASKED WHAT IT IS READING, not merely whether it
        # is running. Started once and left, it went on reading the
        # rig that was chosen when the window opened: picking another
        # microphone moved the picker, the calibration row and the
        # width, and the bars beside them kept metering the old jack.
        # The width belongs in the question too -- it is the column
        # count the capture was opened with, and two rigs rarely
        # share it.
        if (self._inmeter.alive()
                and self._inmeter.node == node
                and self._inmeter.channels == self.mic_ch):
            return
        try:
            self._inmeter.start(node, self.mic_ch)
        except Exception as e:
            debug.log("input meter: %s" % e)
            return
        # the levels on the bars belong to the rig that just left
        self._meter_dark()
        if self._meter_tick is None:
            self._meter_tick = GLib.timeout_add(
                66, self._on_meter_tick)

    def _meter_dark(self):
        """A meter with nothing behind it reads EMPTY.

        Leaving the last levels on the bars would be the same lie as a
        green dot on digital silence: a picture that outlives the thing
        it pictured."""
        self._meter_shown = {}
        self._paint_meters()

    def _on_meter_tick(self):
        if not self._meter_wanted():
            self._inmeter.stop()
            self._meter_tick = None
            self._meter_dark()
            return False
        peaks = self._inmeter.latest()
        fall = self.METER_FALL * 0.066
        shown = self._meter_shown
        for i in range(self.mic_ch):
            live = peaks[i] if peaks and i < len(peaks) else self.METER_FLOOR
            was = shown.get(i, self.METER_FLOOR)
            shown[i] = live if live >= was else max(live, was - fall)
        self._paint_meters()
        return True

    def _meter_fraction(self, ch):
        db = self._meter_shown.get(ch, self.METER_FLOOR)
        lo = self.METER_FLOOR
        return min(1.0, max(0.0, (db - lo) / (0.0 - lo)))

    def _paint_meters(self):
        if self.mic_inputs is not None:
            self.mic_inputs.paint()

    def _open_cal_manager(self):
        """The cal history, reified the HIG way: a boxed list in
        a dialog, one row per cal origin, bulk reassign on each
        (the operation is by-sha by design). The refilled list
        after a move IS the feedback."""
        if not self.edit_pid:
            return
        dlg = Adw.Dialog()
        dlg.set_title("Recorded calibrations")
        dlg.set_content_width(440)
        tv = Adw.ToolbarView()
        tv.add_top_bar(Adw.HeaderBar())
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.set_margin_top(12)
        box.set_margin_bottom(18)
        box.set_margin_start(18)
        box.set_margin_end(18)
        lb = Gtk.ListBox()
        lb.set_selection_mode(Gtk.SelectionMode.NONE)
        lb.add_css_class("boxed-list")
        box.append(lb)
        tv.set_content(box)
        dlg.set_child(tv)

        def refill():
            child = lb.get_first_child()
            while child:
                nxt = child.get_next_sibling()
                lb.remove(child)
                child = nxt
            m = ((self.parent.store.get(self.edit_pid) or {})
                 .get("measurement")) or {}
            for g in measure_build.cal_groups(m):
                row = Adw.ActionRow()
                row.set_title(g["file"] or "Raw capture")
                n = g["count"]
                sub = "%d take%s" % (n, "" if n == 1 else "s")
                if len(g["rigs"]) == 1:
                    sub += " \u00b7 " + g["rigs"][0]
                elif g["rigs"]:
                    # a cal that served several rigs answers
                    # HOW MANY TIMES on each -- the sitting's
                    # word on the inventory
                    sub += " \u00b7 " + ", ".join(
                        "%s (%d)" % (r, g["rig_counts"][r])
                        for r in g["rigs"])
                row.set_subtitle(sub)
                if g["sha"]:
                    rm = Gtk.Button(label="Remove")
                    rm.set_valign(Gtk.Align.CENTER)
                    rm.add_css_class("flat")
                    rm.set_tooltip_text(
                        "Read these takes raw. The stored "
                        "magnitude is uncalibrated either way -- "
                        "the calibration is applied at reading "
                        "time, so taking it off corrects a "
                        "reading rather than the recording.")
                    rm.connect("clicked", self._make_reassign_cb(
                        g["sha"], g["file"], g["count"], refill,
                        to_raw=True))
                    row.add_suffix(rm)
                b = Gtk.Button(label=("Reassign\u2026" if g["sha"]
                                      else "Assign\u2026"))
                b.set_valign(Gtk.Align.CENTER)
                b.add_css_class("flat")
                b.connect("clicked", self._make_reassign_cb(
                    g["sha"], g["file"], g["count"], refill))
                row.add_suffix(b)
                row.set_activatable_widget(b)
                lb.append(row)
        refill()
        dlg.present(self)
        return dlg

    def _make_reassign_cb(self, sha, fname, count, refill,
                          to_raw=False):
        """Chooser, then a plain-words confirmation, then the
        bulk move; the fit stales honestly through its
        fingerprint and the Re-fit machinery offers the
        recompute. With to_raw the chooser is skipped: there is
        no file to pick, the takes simply go back to being read
        without a calibration."""
        def ask_and_move(path):
            ask = Adw.AlertDialog(
                heading="Move %d take%s?"
                        % (count, "" if count == 1 else "s"),
                body="%s \u2192 %s\nThe old calibration "
                     "stays in the library; the fit will be "
                     "marked stale."
                     % (fname or "raw capture",
                        os.path.basename(path) if path
                        else "raw capture"))
            ask.add_response("cancel", "Cancel")
            ask.add_response("move", "Move")
            ask.set_default_response("move")
            ask.set_close_response("cancel")

            def done2(_d, resp):
                if resp != "move":
                    return
                self._reassign_cal(sha, path)
                refill()
                self._refresh_all()
            ask.connect("response", done2)
            ask.present(self)

        def cb(_btn):
            if to_raw:
                ask_and_move(None)
                return
            dialog = Gtk.FileDialog()
            dialog.set_title("Choose the calibration to move "
                             "%d take%s onto"
                             % (count, "" if count == 1 else "s"))

            def done(d, res):
                try:
                    gfile = d.open_finish(res)
                except GLib.Error:
                    return
                path = gfile.get_path() if gfile else None
                if not path:
                    return
                ask_and_move(path)
            dialog.open(self, None, done)
        return cb

    def _reassign_cal(self, sha, path):
        self._commit_name()
        store, pid = self.parent.store, self.edit_pid
        takes = store.get(pid)["measurement"]["takes"]
        ids = frozenset(t["id"] for t in takes if t.get("cal_sha") == sha)
        if measure_build.reassign_cal(store, pid, sha, path):
            updated = store.get(pid)["measurement"]["takes"]
            new = next(t.get("cal_sha") for t in updated if t["id"] in ids)
            self.parent._push_history("Change Recorded Calibration",
                                      TakeCalibration(pid, ids, sha, new))
            self._sync_cal_labels()

    def _set_input_cal(self, ch, path):
        if self._busy or self._mic_gone or ch not in self.mic_cols or self.cal.get(ch) == path:
            return
        if path:
            self.cal[ch] = path
        else:
            self.cal.pop(ch, None)
        self._sync_cal_labels()
        label = "Change" if path else "Remove"
        self._save_mic_edit(f"{label} Microphone Calibration ({self._mic_labels()[ch]})",
                            by_hand=True)

    def _make_cal_cb(self, ch):
        def cb(_btn):
            dialog = Gtk.FileDialog()
            identity = self._input_identity
            dialog.set_title("Choose cal for rig channel %s"
                             % self._mic_labels()[ch])

            def done(d, res):
                try:
                    gfile = d.open_finish(res)
                except GLib.Error:
                    return
                path = gfile.get_path() if gfile else None
                if path and identity == self._input_identity:
                    self._set_input_cal(ch, path)
            dialog.open(self, None, done)
        return cb

    def _make_cal_clear_cb(self, ch):
        """Take the calibration off this capture channel. The
        library keeps the file and every take keeps the sha it was
        measured with -- provenance is not undone by a later
        choice. Only what the NEXT take will carry changes."""
        def cb(_btn):
            self._set_input_cal(ch, None)
        return cb

    def _record_take_edit(self, old, cid, rec, recorded):
        new = self.parent.store.get(old["id"])
        change = TakeEdit.between(old, new, cid, rec, recorded)
        label = "%s Take %d (%s)" % ("Record" if recorded else "Delete",
                                     change.position + 1, rec.channel)
        self.parent._push_history(label, change)

    def _make_discard_cb(self, key, take_id):
        def cb(_btn):
            if self.session is None:
                return
            rec = next((r for r in self.session.takes_of(key) if r.id == take_id), None)
            if rec is None:
                return
            cid = self._canvas_ids.get((key, take_id))
            if cid is not None:
                self._commit_name()
                store = self.parent.store
                old = store.get(self.edit_pid)
                try:
                    if not measure_build.remove_takes(store, self.edit_pid, [cid]):
                        return
                except OSError as e:
                    self._error("Could not delete the stored take: %s" % e)
                    return
                del self._canvas_ids[key, take_id]
            self.session.discard(key, take_id)
            if cid is not None:
                self._record_take_edit(old, cid, rec, False)
            self._refresh_all()
        return cb

    def _show_take_edit(self, change, redo):
        if self.session is None:
            return
        key, cid = change.take["channel"], change.take["id"]
        if redo == change.recorded:
            rec = change.record
            # A different rig can have reused the same local number.
            # Its adopted takes are keyed by persistent id.
            if self._canvas_session != change.take.get("session"):
                rec = replace(rec, id=cid, wav_path=None)
            self.session.adopt_take(key, rec, change.position)
            self._canvas_ids[key, rec.id] = cid
        else:
            for (channel, rid), stored in self._canvas_ids.items():
                if channel == key and stored == cid:
                    self.session.discard(key, rid)
                    del self._canvas_ids[key, rid]
                    break

    # ---- measurement ------------------------------------------------------
    def _dress_tabs(self):
        """Keep hardware and profile selections independent."""
        if self.tabs is None:
            return
        focus = self.get_focus()
        in_targets = focus is not None and focus.is_ancestor(self._target_row)
        got = self.tabs.rebuild(self.ch_keys, {},
                                self._key_of(self._selected_ch))
        if got in self.ch_keys:
            self._selected_ch = self.ch_keys.index(got)
        self._dress_add_button()
        # A rebuild can remove the focused tab or disable + after the
        # last available position is added. Keep keyboard focus in the card.
        if in_targets and self.get_focus() is None:
            (self.tabs.widget(got) or self._add_btn).grab_focus()
        self._dress_outputs()

    def _dress_add_button(self):
        """A profile target does not require a free output."""
        menu = Gio.Menu()
        for target in eq.TARGETS:
            if target not in self.ch_keys:
                item = Gio.MenuItem.new(target, None)
                item.set_action_and_target_value(
                    "measure.pair-add", GLib.Variant("s", target))
                menu.append_item(item)
        self._add_btn.set_menu_model(menu)
        self._add_btn.set_sensitive(bool(menu.get_n_items()))
        self._add_btn.set_tooltip_text("Add a profile target")
        self._dress_del_button()

    def _routing_toggled(self, expanded):
        # The two windows can fold independently. Both save the same UI file.
        self.parent._ui_state["measure_routing_card"] = expanded
        config.save_ui_state(self.parent._ui_state)

    def _dress_outputs(self):
        positions = self._positions()
        device = pw_backend.live_device_key(self.sink_node) if self.sink_node else None
        self.routing.set_device(device, positions)
        # A worker can be between probes while other targets change.
        # Keep its route fixed until the entire run has finished.
        if not self._busy:
            previous = self._sweep_device
            if not self._sink_gone and self._limit_device != device:
                self._show_limit(device)
            pm = self._play_map(positions)
            mapped = {k: out for k, out in pm.items() if out is not None}
            key = self._key_of(self._selected_ch)
            if (previous != self._sweep_device
                    or self._mapped_targets.get(key) != mapped.get(key)):
                self._rebuild_ack = False
                if self._map_pick is not None:
                    self._map_pick = None
                    self._sync_relevel()
                    self._ladder_repaint()
            self._mapped_targets = mapped
            if self.session is not None:
                self.session.set_play_map(pm, self._sweep_device)
        self._dress_sweep()

    def _assign_outputs(self, key, outputs, assignments):
        """Commit one device edit, even when Main is playing another profile."""
        if self._busy or self._sink_gone or not self.sink_node:
            return
        # A jack or layout can change under an open position picker.
        positions = self._positions()
        if (key == pw_backend.live_device_key(self.sink_node)
                and outputs == tuple(positions)
                and self.routing.positions == positions):
            self._commit_name()
            self.parent._route_outputs(key, outputs, assignments)
        self._refresh_routing()

    def _dress_del_button(self):
        rm = getattr(self, "_del_btn", None)
        if rm is None:
            return
        ch = self._selected_ch
        key = self._key_of(ch)
        busy = self._measuring(key)
        rm.set_sensitive(key is not None and not busy)
        if busy:
            tip = "This target is being measured"
        elif not key:
            tip = "No target selected"
        elif self._target_is_empty(ch):
            tip = "Remove this target"
        else:
            tip = "Delete target %s…" % key
        rm.set_tooltip_text(tip)

    def _measuring(self, key):
        """A take or a level walk is sweeping this target now.

        Its output is the run's route. On a target with no takes yet
        the x was live through its first sweep, and removing the
        target there lost the take ("Measurement failed: expected str,
        bytes or os.PathLike object, not NoneType"); moving it with
        the + lost it the same way. Both rebuild the session the take
        is running in."""
        return key is not None and key == self._run_target

    def _target_is_empty(self, ch):
        """Nothing has been measured or typed on this target.

        Takes, bands and a balance all count: a target carries the
        takes of this sitting and whatever curve the main window has on
        it, and none of it is something a stray click should be able
        to erase. So does the sweep playing on it now."""
        key = self._key_of(ch)
        if self._measuring(key):
            return False
        if self.session is not None and self.session.takes_of(key):
            return False
        p = self.parent.store.get(self.edit_pid) if self.edit_pid else {}
        band = (((p or {}).get("channels") or {}).get(key) or {})
        return not (band.get("bands") or band.get("balance")
                    or level_run.has_measurements(p or {}, key))

    def _del_pair(self):
        ch = self._selected_ch
        key = self._key_of(ch)
        if not key or self._measuring(key):
            return
        if self._target_is_empty(ch):
            self._edit_target(key, add=False)
        else:
            self._commit_name()
            self.parent._confirm_target(key, self)

    def _add_pair(self, target):
        if target in eq.TARGETS and target not in self.ch_keys:
            self._edit_target(target, add=True)

    def _edit_target(self, target, add):
        """Edit the ordered profile targets, leaving device pins alone."""
        self._commit_name()
        store = self.parent.store
        pid = self._ensure_pid()
        prof = store.get(pid)
        keys = list(self.ch_keys)
        channels = dict(prof.get("channels") or {})
        if add:
            keys.append(target)
            channels.setdefault(target, {"bands": []})
        else:
            keys.remove(target)
            channels.pop(target, None)
        store.save_user(dict(prof, ch_keys=keys, channels=channels))
        label = ("Add Target " if add else "Delete Target ") + target
        self.parent._record_profile_edit(label, prof, ("ch_keys",), target)
        self._show_targets(keys)

    def _show_targets(self, keys):
        # Keep the selected speaker by name across insertions. The live
        # session also keys its takes by name and must not be rebuilt.
        selected = self._key_of(self._selected_ch)
        self.ch_keys = list(keys)
        self.n_ch = len(self.ch_keys)
        if selected in self.ch_keys:
            self._selected_ch = self.ch_keys.index(selected)
        else:
            self._selected_ch = max(0, min(self._selected_ch, self.n_ch - 1))
            self._map_pick = None
            self._rebuild_ack = False
        self._recompute_mic()
        self._rebuild_map_slots()
        self._refresh_all()

    def _show_target_data(self, change, profile):
        """Keep the other channels in the live session, including raw audio."""
        if self.session is None:
            return
        key = change.target
        if key in (profile.get("ch_keys") or profile["channels"]):
            self._adopt_canvas(only=key, records=dict(change.records))
        else:
            for rec in self.session.takes_of(key):
                self.session.discard(key, rec.id)
                self._canvas_ids.pop((key, rec.id), None)
        self.session.set_headroom(key, level_run.maps_of(profile).get(key))
        self._sync_cal_labels()

    def _show_profile_edit(self, change):
        """Refresh only controls owned by this history step."""
        prof = self.parent.store.get(self.edit_pid)
        if "name" in change.before:
            self.name_row.set_text(prof["name"])
            self._refresh_big()
        if isinstance(change, TargetDeletion):
            self._show_target_data(change, prof)
        if "ch_keys" in change.before:
            self._show_targets(prof.get("ch_keys") or list(prof["channels"]))
            self._sync_relevel()
        if "fit_prefs" in change.before:
            prefs = prof.get("fit_prefs") or {}
            params = (prof.get("fit") or {}).get("params") or {}
            self.bands_spin.set_value(prefs.get("bands", params.get("bands", FIT_BANDS)))
            self._read_range(prefs)
            self._auto_fit_range()
            self._update_range_label()
            self.range_area.queue_draw()
            self._refresh_fit_status()

    def _on_tab_pick(self, key):
        """A hand chose a target. The window's currency is the index
        into ch_keys; the row speaks names, so this is where the two
        meet on the way in. _key_of is the way out, to the session."""
        if key in self.ch_keys:
            self._select_channel(self.ch_keys.index(key))

    def _key_of(self, ch):
        """The name of target `ch`, or None past the end of the list.

        THE SESSION KEEPS TAKES UNDER NAMES. Under indexes, a target
        removed from the list shifted every take after it onto its
        neighbour, so the + and the x rebuilt the whole session -- and
        a take running in it was lost with it."""
        return self.ch_keys[ch] if 0 <= ch < len(self.ch_keys) else None

    def _select_channel(self, ch):
        self._selected_ch = ch
        if self.tabs is not None and 0 <= ch < len(self.ch_keys):
            self.tabs.select(self.ch_keys[ch])
        # AND THE CHOICE GOES WITH THE OLD TAB. It is an index into
        # one channel's rungs; carried across it would point at a
        # different rung of a different map, and the button would
        # rebuild from somewhere nobody chose.
        self._map_pick = None
        self._rebuild_ack = False
        self._dress_del_button()
        self._dress_sweep()
        self._sync_relevel()
        self._sync_level_fader()
        self._ladder_repaint()
        self._dress_act_row()
        self._refresh_gain()
        self._rebuild_page()
        self._update_pult()

    def _on_play(self, _btn):
        self._start_measure(self._selected_ch)

    def _on_stop(self, _btn):
        # The queued worker, the walk and the player share this flag.
        # The gain search also checks it between capture steps.
        self._stop_asked = True
        if self.session is not None and self._busy:
            self.session.cancel()            # aborts the sweep in flight

    def _refresh_gain(self):
        """The capture gain, read from the same graph dump the
        window already has. It is a property of the RIG, not of a
        take: two takes of one canvas measured at different input
        gains cannot be compared, and their spread stops meaning
        anything -- which is exactly how five and a half decibels
        once looked like a crooked sound card."""
        row = getattr(self, "gain_spin", None)
        if row is None:
            return
        src = self._selected_source()
        if not src:
            # NOTHING is claimed about an input the window has not
            # reached. fader_kind of an empty record is honestly
            # "software" -- there is no element in nothing -- and that
            # was being printed as a fact about the device: "this
            # input has no gain of its own", under a card whose own
            # status line said the mic was not resolved. A partial
            # denial is worse than none, because the fields that still
            # work look authoritative.
            self._fader_kind = None
            self._gain_ok = False
            self._gain_seeded = None
            row.set_sensitive(False)
            row.set_tooltip_text("No measurement mic resolved.")
            self._refresh_knee_caption()
            return
        cubic, kind = src.get("gain") or (None, None)
        # the COLUMN's own gain where the card has one: the folded
        # reading is true of neither channel the moment they differ
        col = self.mic_col
        per = list(src.get("gains") or [])
        if col is not None and 0 <= col < len(per):
            cubic = per[col]
        # what the fader CAN do is a property of the route, not of the
        # value standing in it: at unity a hardware multiplier and a
        # software one look the same, and unity is where an untouched
        # rig sits.
        self._fader_kind = pw_backend.fader_kind(src.get("routes"),
                                                 src.get("gain"))
        self._gain_ok = self._fader_kind == "analog"
        # IT RESTS WHILE A RUN IS ON -- a take, a level walk, a ladder.
        # A take and a walk are measured at what the pre-flight put on
        # the card, and their records carry that value (_run_gain); a
        # ladder writes the gain itself. The fader writes the card at
        # once, so a hand on it mid-run moved the gain under a record
        # that kept the old one. Between runs it is free again: record,
        # see the clip, lower the gain, record again.
        row.set_sensitive(self._gain_ok and not self._busy)
        if not self._gain_ok:
            # shown, not hidden: an absent control cannot be told from
            # a broken app, while a dead one at full says something
            # about the device. It is pinned rather than left where it
            # was, because a multiplier that buys nothing still costs
            # the take its level.
            self._gain_seeded = None
            self._gain_guard = True
            row.set_value(100)
            self._gain_guard = False
            row.set_tooltip_text(
                {"attenuator": "This input's gain has no travel above "
                               "unity: it can only cut. Whether that "
                               "reaches the converter or only the "
                               "recording is not something the flags "
                               "say, and on the one input measured "
                               "here it did not. Held at full.",
                 "software": "This input has no gain of its own -- "
                             "this fader would only be a multiplier "
                             "in software, which buys no headroom and "
                             "improves no noise. Held at full."}[
                     self._fader_kind])
            self._refresh_knee_caption()
            return
        key = self._knee_key()
        if key is not None:
            # Prime the other enabled channels too. Their meters run
            # even if their tabs have never been opened.
            for i in self.mic_cols:
                self._working_percent((key[0], key[1], i),
                                      per[i] if i < len(per) else cubic)
            self._seed_fader(row, key)
        else:
            self._gain_seeded = None
        note = {"hardware": "The card's own gain: it moves the "
                            "signal BEFORE the converter, so it "
                            "buys real headroom and real noise.",
                "software": "A software multiplier: it scales what "
                            "was already digitised, so it buys no "
                            "headroom against an analog overload "
                            "and improves no noise.",
                None: "Capture gain."}[kind]
        note += (" Every take records the gain it was measured at; "
                 "takes made at different gains are not comparable.")
        row.set_tooltip_text(note)
        self._refresh_knee_caption()

    def _input_gain_for_run(self):
        if self.mic_col == self._run_col:
            return self.gain_spin.get_value() / 100.0
        if not self._gain_ok:
            return 1.0
        name, route, _ = self._knee_key()
        return self._gain_set[name, route, self._run_col] / 100.0

    def _assert_capture_gain(self, target=None, *, restoring=False):
        """Check the recording input on the worker before making sound.

        The heartbeat can predate an external mixer change. Resolve the
        jack again, preserve unrelated inputs and wait for readback
        after a write. A successful pw-cli exit alone proves nothing.
        """
        self._run_gains = None
        self._run_gain_kind = None
        name = self._run_source["name"]
        col = self._run_col
        changing_range = target is not None
        if not changing_range:
            target = self._take_gain
        for attempt in range(5):
            if self._stop_asked and not restoring:
                raise sweep_io.MeasureCancelled()
            src = next((s for s in pw_backend.list_capture_entries()
                        if s["name"] == name and s.get("id") is not None
                        and (not s.get("route") or s["route"].get("active"))), None)
            if src is None:
                raise sweep_io.MeasureError("The measurement input changed. Check the microphone.")
            levels = src.get("gains") or []
            kind = pw_backend.fader_kind(src.get("routes"), src.get("gain"))
            if changing_range:
                route = src.get("route") or {}
                if (src["id"] != self._run_source.get("id")
                        or kind != "analog"
                        or col >= len(levels)
                        or (len(levels) > 1 and not route.get("channel_volumes"))):
                    raise sweep_io.MeasureError("The analogue microphone gain is unavailable.")
            if col < len(levels) and _same_gain(levels[col], target):
                self._run_gains = list(levels)
                self._run_gain_kind = kind
                return
            if attempt == 0:
                try:
                    if changing_range:
                        self._write_gain(src, col, target, want=list(levels))
                    else:
                        self._write_gain(src, col, target)
                except Exception as e:
                    raise sweep_io.MeasureError("Could not set the microphone gain: %s" % e) from e
            if attempt < 4:
                time.sleep(0.04)
        raise sweep_io.MeasureError(
            "Could not confirm the microphone gain at %d%%. Check the input and try again."
            % round(target * 100))

    def _run_gain(self, col):
        """The gain the pre-flight put capture column `col` at for the
        run under way, spelled as a take spells its own: [cubic, kind],
        or None where it put nothing on that column.

        The readback belongs to the last confirmed gain change on the
        measurement worker, including a range change during a map.

        The COLUMN's number, not the node's average a take used to
        record, which is true of neither column once two differ. The
        active route in that same readback identifies the control even
        at 100%, where the node's multipliers are both at unity.
        """
        gains = self._run_gains or []
        if not 0 <= col < len(gains):
            return None
        return [round(float(gains[col]), 4), self._run_gain_kind]

    # ---- the working gain, found rather than guessed -----------------
    #
    # The fader says what it CAN do; this says where on it to stand.
    # An input gain sits after the microphone, so it multiplies the
    # signal and the microphone's own noise together and cannot change
    # the ratio between them -- all it changes is how far that package
    # sits above the converter's fixed floor. Below the point where the
    # input's noise overtakes that floor, SNR is being thrown away in
    # the converter; above it, more gain buys nothing and costs
    # headroom. The point is found in SILENCE, because the signal
    # cancels out of the question.

    def _knee_btn_live(self):
        """Whether the search may run at all.

        NOT gated on the pult's `live`: the ladder plays nothing, so
        it wants a source and has no use for a sink. Gated on the
        fader being analogue, because that is the only kind with
        anything to search.

        It lives here rather than only in _update_pult because the row
        is REBUILT -- a fresh button is sensitive by default, and a
        rebuild after the pult had spoken left an enabled Find under a
        card that had just said the mic was not resolved. The same
        shape as the transport landing below the rows: a state kept by
        somebody else is one the next builder misses.
        """
        return bool(not self._busy
                    and self._source_present() and not self._mic_gone
                    and getattr(self, "_fader_kind", None) == "analog")

    def _on_knee(self, _btn):
        if self._busy:
            return
        src = self._selected_source()
        if not src:
            self._error("Pick a measurement mic first.")
            return
        self._stop_asked = False
        if self.mic_col is None:
            return
        self._run_col = self.mic_col
        self._busy = True
        self._set_row_sensitive(False)
        self._update_pult()
        self._say("Finding the working gain -- keep the room quiet, "
                  "nothing is played.")
        self._input_jobs.submit(self._knee_worker, src)

    def _knee_worker(self, src):
        col = self._run_col
        out = {"error": None, "verdict": None, "walk": None, "src": src,
               "col": col}
        try:
            def said(rung, done, total):
                self._post_status(
                    "gain %+.1f dB -> %.1f dBFS   (rung %d of %d)"
                    % (rung.gain_db, rung.rms_dbfs, done, total))

            if self._stop_asked:
                GLib.idle_add(self._knee_done, out)
                return
            out["verdict"], out["walk"] = knee_run.ladder(
                src, col, on_rung=said,
                should_stop=lambda: self._stop_asked,
                # the ladder measures SILENCE, so claim the output
                # this window is measuring against for its duration:
                # otherwise a notification lands in the noise floor
                # and the transient test has to throw the rung away
                quiet_sink=self.sink_node)
        except Exception as e:                          # noqa: BLE001
            out["error"] = e
            debug.crashed("the gain ladder", e,
                          expected=EXPECTED_FAILURES)
        GLib.idle_add(self._knee_done, out)

    def _knee_done(self, out):
        """A walk does not put anything back (knee_run.Walk.close): it
        leaves the column on the last rung it visited, the top of the
        walk -- full gain -- once it has run to the end. Only a found
        point the window takes moves the fader there.

        EVERY OTHER ENDING PUTS THE CARD BACK UNDER THE FADER: a fader
        already in the band, a Stop, a failure, no usable answer. They
        used to leave the card where the walk stopped and the fader
        where it was, and the fader IS the card's gain while this
        window is open (_assert_capture_gain). His field case: the
        M62's IN 1 at full gain in GNOME Settings and in the meter,
        under a fader showing 10, after "Gain left where it was"."""
        # _finish_knee posts the final report. Its icon is chosen
        # when the text is set, before the controls are enabled again.
        self._busy = False
        try:
            self._finish_knee(out)
        finally:
            self._run_col = None
            self._set_row_sensitive(True)
            self._update_pult()

    def _finish_knee(self, out):
        v = out["verdict"]
        if out["error"] is not None:
            self._say("Could not walk the gain: %s" % out["error"])
        elif self._stop_asked:
            self._say("Stopped. The gain is back where it was.")
        elif v is None or not v.usable:
            self._say("No working gain found: %s"
                      % (v.note if v is not None else "nothing measured"))
        else:
            before = round(self.gain_spin.get_value())
            moved = self._apply_knee(out["src"], v)
            self._save_mic_edit("Measure Input Sensitivity", gain_before=before)
            if moved:
                return
        self._gain_back(out["src"], out.get("col"))

    def _gain_back(self, src, col):
        """Put capture column `col` back where this window holds it:
        the fader when the column is in view, otherwise what the window
        put on it or found there (_column_cubics)."""
        if not src or col is None:
            return
        row = getattr(self, "gain_spin", None)
        if col == self.mic_col and row is not None:
            cubic = row.get_value() / 100.0
        else:
            held = self._column_cubics(src)
            if not 0 <= col < len(held):
                return
            cubic = held[col]

        self._queue_gain(src, col, cubic)

    def _queue_gain(self, src, col, cubic):
        # A Route writes all columns. Freeze its vector on GTK before a
        # later drag on another input changes the values in _gain_set.
        want = self._column_cubics(src)

        def work():
            try:
                self._write_gain(src, col, cubic, want)
            except Exception as e:
                debug.log("capture gain: %s" % e)

        self._input_jobs.submit(work)

    def _on_input_levels(self, sources):
        if self._busy or self._mic_gone or not self.get_mapped():
            return
        selected = self._selected_source()
        if not selected:
            return
        # The picker is rebuilt only for topology changes. Use this
        # beat's address and sibling levels for subsequent writes too.
        fresh = next((s for s in pw_backend.list_capture_entries_from(sources)
                      if s["name"] == selected["name"]), None)
        if fresh is None:
            return
        self.sources[self.sources.index(selected)] = fresh
        self._sync_input_gain()

    def _gain_on_focus(self, *_):
        if self.is_active():
            self._sync_input_gain(force=True)

    def _sync_input_gain(self, force=False):
        """Keep the live meters at their working gains, even out of focus."""
        if (self._busy or self._mic_gone or self.mic_col is None
                or not self.get_mapped()):
            return
        src = self._selected_source()
        if not src or src.get("id") is None:
            return
        route = src.get("route")
        if route and not route.get("active"):
            return
        col = self.mic_col
        actual = src.get("gains") or []
        wanted = self._column_cubics(src)
        cubic = self.gain_spin.get_value() / 100.0
        if not force:
            if (route or {}).get("channel_volumes"):
                if all(_same_gain(actual[i], wanted[i]) for i in self.mic_cols
                       if i < len(actual)):
                    return
            elif col >= len(actual) or _same_gain(actual[col], cubic):
                return
        self._queue_gain(src, col, cubic)

    def _knees_for_store(self, src, existing):
        """Verdicts to write: what this session measured on this
        source's ACTIVE route, plus whatever the store already had for
        columns this session did not touch.

        The route is not part of the stored key -- one microphone
        profile stands for one jack, which is what node_match already
        says -- so only the verdicts belonging to the route in view
        may be written, or a line-in ladder would overwrite the
        microphone's.
        """
        out = dict((existing or {}).get("columns") and
                   {k: v["knee"] for k, v
                    in existing["columns"].items() if v.get("knee")}
                   or {})
        name = src.get("name")
        route = next((r.get("name") for r in src.get("routes") or []
                      if r.get("active")), None)
        for (node, rt, col), v in self._knee.items():
            if node != name or rt != route:
                continue
            rec = measure_prefs.sane_knee(v)
            if rec:
                out[str(col)] = rec
        return out

    def _load_knees(self, src):
        """Bring a rig's remembered verdicts into this session, so the
        sensitivity line is there before anything is measured and a
        ladder is a CHECK rather than a first acquaintance."""
        if not src or not src.get("name"):
            return
        prof = self.mic_store.match(pw_backend.live_device_key(src["name"]))
        if not prof:
            return
        route = next((r.get("name") for r in src.get("routes") or []
                      if r.get("active")), None)
        for col, rec in self.mic_store.knees_of(prof["id"]).items():
            try:
                key = (src["name"], route, int(col))
            except (TypeError, ValueError):
                continue
            self._knee.setdefault(key, dict(rec))

    def _working_percent(self, key, observed):
        """Prefer the last fader, then the saved sensitivity measurement."""
        if key not in self._gain_set:
            value = self.memory.input_fader(key[0], key[2])
            if value is None:
                gain = self._knee.get(key, {}).get("gain")
                if gain is None or not 0 < gain <= 1:
                    # Only a new input needs a starting point. At zero
                    # there would be no signal to set up the first take.
                    gain = observed if observed and 0 < observed <= 1 else 0.10
                value = max(1, round(100 * gain))
            self._gain_set[key] = value
        return self._gain_set[key]

    def _seed_fader(self, row, seed):
        if self._gain_seeded == seed:
            return
        self._gain_seeded = seed
        held = self._gain_set[seed]
        self._gain_guard = True
        row.set_value(held)
        self._gain_guard = False

    def _column_cubics(self, src):
        """What every capture column of this rig should be standing at.

        A Route takes the WHOLE list, so setting one column means
        saying what all of them are. Carrying the others across from
        the graph's snapshot is what broke: it is a beat behind, two
        drags land inside one beat, and the second write hands the
        card the first column's pre-drag value. This window knows what
        it put on each column; for a column it never touched, the card
        is the answer.
        """
        gains = list(src.get("gains") or [])
        name = src.get("name")
        route = next((r.get("name") for r in src.get("routes") or []
                      if r.get("active")), None)
        out = []
        for i, g in enumerate(gains):
            if i not in self.mic_cols:
                out.append(g)
            elif not self._gain_ok:
                out.append(1.0)
            else:
                held = self._gain_set.get((name, route, i))
                out.append(held / 100.0 if held is not None else g)
        return out

    def _write_gain(self, src, col, cubic, want=None):
        """Put ONE capture column's gain on the card.

        Three callers want this -- the fader, the search and the
        pre-flight before a sweep -- and written out three times the
        search kept the whole-node call and quietly moved both
        columns. A rule kept in three places is one that will be
        missed in one of them.

        Returns what it put on each column, or None when it put
        nothing. A Route takes every column at once; a node's volume
        is one number, and every column gets it.
        """
        route = next((r for r in (src.get("routes") or [])
                      if r.get("active")), None)
        nid = src.get("id")
        if want is None:
            want = self._column_cubics(src)
        if (route or {}).get("channel_volumes"):
            if not 0 <= col < len(want):
                return None
            want[col] = cubic
            pw_backend.set_route_volumes(route, want)
            return want
        if nid is not None:
            pw_backend.set_gain(nid, cubic)
            return [cubic] * max(1, len(want))
        return None

    def _knee_key(self):
        """Which input a ladder's answer belongs to.

        The ROUTE is in the key because a node name does not
        distinguish jacks: a CM106 answers to one node name on both its
        microphone and its line input. And the COLUMN is in it because
        a card's columns are different wires -- on an M62, column 0 is
        Mic1 and column 1 is Mic2. Nothing needs erasing when any of
        the three changes: the lookup simply finds no answer, which is
        the truth.
        """
        src = self._selected_source() or {}
        name = src.get("name")
        if not name:
            return None
        route = next((r.get("name") for r in src.get("routes") or []
                      if r.get("active")), None)
        if self.mic_col is None:
            return None
        return (name, route, self.mic_col)

    def _apply_knee(self, src, v):
        """Remember what the ladder found, and move the fader only if
        it is not already standing somewhere equivalent. True when it
        moved the fader and put the found point on the card.

        Above the knee every position has the same SNR, so a fader
        already inside the margin band is already right, and moving it
        would buy nothing while fragmenting the canvas: takes made at
        different capture gains sit at different levels, which lands in
        the per-frequency spread and reads as disagreement. The knee is
        an extrapolation and wanders by a few tenths between runs, so
        without this a re-run nudges the gain every time for no reason.
        """
        key = self._knee_key()
        row = getattr(self, "gain_spin", None)
        if key is not None:
            self._knee[key] = {
                "kind": v.kind, "knee_db": v.knee_db,
                "work_db": v.work_db,
                # what the store keeps: the position to stand at, and
                # the numbers that let a second ladder agree or not
                "gain": knee_run.db_to_cubic(v.work_db)
                if v.work_db is not None else None,
                "knee_axis_db": v.knee_db,
                "flat_dbfs": next((s.rungs[-1].rms_dbfs
                                   for s in v.segments
                                   if s.kind == "flat"), None),
                "scatter_db": v.scatter,
                "at": time.strftime("%Y-%m-%d")}
        row = getattr(self, "gain_spin", None)
        cur_db = (knee_run.cubic_to_db(row.get_value() / 100.0)
                  if row is not None else None)
        moved = False
        if knee.already_good(cur_db, v.work_db):
            self._say("Gain left where it was -- already in the band the "
                      "ladder would have chosen.")
        else:
            cubic = max(1, round(knee_run.db_to_cubic(v.work_db) * 100)) / 100.0
            if row is not None:
                self._gain_guard = True
                row.set_value(round(cubic * 100.0))
                self._gain_guard = False
            # the search moves the fader, so it owns the value the
            # same way a hand would
            if key is not None:
                self._gain_set[key] = round(cubic * 100.0)
            col = self.mic_col
            if col is None:
                return False

            self._queue_gain(src, col, cubic)
            moved = True
            self._say("Gain set to %d%%." % round(cubic * 100.0))
        self._refresh_knee_caption()
        return moved

    def _refresh_knee_caption(self):
        """Where the gain stands relative to the knee measured on the
        column in view, recomputed every time the fader moves and
        every time the tab changes. With two capsules in two jacks the
        two tabs carry two different lines, which is how a pair
        standing at different sensitivities becomes visible at all."""
        krow = getattr(self, "knee_row", None)
        row = getattr(self, "gain_spin", None)
        if krow is None:
            return
        if getattr(self, "_fader_kind", None) is None:
            krow.set_text("no measurement mic resolved")
            return
        if not getattr(self, "_gain_ok", False):
            # two different facts, and one line was stating the wrong
            # one on half the devices: an ATTENUATOR has a gain, fifty
            # decibels of it on a UMIK-2, it simply has no travel above
            # unity. Only "software" means there is no element at all.
            krow.set_text(
                "this input's gain can only cut, held at full"
                if getattr(self, "_fader_kind", None) == "attenuator"
                else "this input has no gain of its own")
            return
        v = self._knee.get(self._knee_key())
        text = None
        if v is not None and row is not None:
            v = dict(v)
            v.setdefault("knee_db", v.get("knee_axis_db"))
            text = knee.caption(v["kind"], v.get("knee_db"),
                                knee_run.cubic_to_db(
                                    row.get_value() / 100.0))
        krow.set_text(text or "not measured yet")

    def _record_gain(self, label, key, before):
        after = self._gain_set[key]
        if before != after:
            self.parent._push_history(label, measure_prefs.InputGain(key, before, after))

    def _on_gain_edited(self, scale):
        if self._gain_guard or self._busy:
            return
        src = self._selected_source() or {}
        nid = src.get("id")
        if nid is None:
            return
        cubic = scale.get_value() / 100.0
        self._refresh_knee_caption()
        col = self.mic_col
        if col is None:
            return
        seed = self._knee_key()
        if seed is not None and self._gain_ok:
            before = self._gain_set[seed]
            after = round(scale.get_value())
            self._gain_set[seed] = after
            # Only entering or leaving the mark requires reading the maps.
            if before != after and scale.reference in (before, after):
                self._sync_level_fader()
            if self._gain_drag is None and before != after:
                self._commit_name()
                label = f"Change Input Gain ({self._mic_labels()[col]})"
                if scale.get_state_flags() & Gtk.StateFlags.ACTIVE:
                    self._gain_drag = (label, seed, before)
                    self.parent._update_undo_buttons()
                else:
                    self._record_gain(label, seed, before)

        self._queue_gain(src, col, cubic)

    def _lock_baked_rows(self):
        """Nothing is locked here any more; the name is kept because
        the row refresh still runs through it.

        Both rows used to go dead the moment a sweep had run, on the
        grounds that the session bakes the input and the capture
        width into its config. The config really is baked -- but the
        session can be rebuilt, which is what the window already
        does when the OUTPUT changes, and the lock could not do the
        job it was given. It never kept a profile to one rig: close
        the window, reopen it, and any input measures into the same
        takes. It never lifted either, since _entered is set by the
        first sweep and cleared by nothing, so a sweep cancelled
        with Stop -- or a take deleted straight after -- left the
        rows dead with nothing recorded. And it stood in the way of
        the one case that matters: sweeping the wrong jack and
        wanting the right one.

        What survives is the bounds check in measure_session.take(),
        which is an array bound rather than a policy: one line, and
        it cannot be wrong about a rebuilt session."""
        have = bool(self.sources or self.mic_picker.core.node)
        # mid-sweep the microphone is no more a choice than the output
        # is (_update_pult): a pick moves the card's input to the jack
        # it names and builds a new session, under the capture running
        self.source_dd.set_sensitive(have and not self._busy)
        self._refresh_gain()
        self.source_dd.set_tooltip_text(None)

    def _output_hint(self, key):
        if key in self.routing.positions.values():
            return "Choose a sweep output for %s under Sweep via" % key
        return "Select an output and assign it to %s under Output" % key

    def _update_pult(self):
        self._sync_inmeter()
        """The pult is the shared gone lock (field verdict): a
        sweep needs a speaker AND a mic, so both sweep triggers
        -- play and the releveler -- obey both ends of the
        chain. The rig's identity gates nothing: a mixed canvas
        is judged by its own spread (spread_trust_bound sinks
        the trust and shrinks the trusted band), and the mic row
        names a foreign rig as a fact. The speakers stay free:
        takes are per channel, and browsing the neighbor's pile
        must survive a gone device."""
        self._lock_baked_rows()
        # Browsing a target needs neither an output nor a microphone.
        # Only the actions that start a sweep require both.
        target = self._key_of(self._selected_ch)
        mapped = target in self._mapped_targets
        self._dress_record(target)
        for i, key in enumerate(self.ch_keys):
            btn = self.tabs.widget(key)
            if btn is None:
                continue
            if key not in self._mapped_targets or i not in self.mic_of:
                btn.add_css_class("dim-label")
                btn.set_tooltip_text(self._output_hint(key)
                                     if key not in self._mapped_targets else
                                     "No microphone assigned to %s" % key)
            else:
                btn.remove_css_class("dim-label")
                btn.set_tooltip_text(_speaker_name(key))
        live = (mapped and self._sink_present() and not self._sink_gone
                and self._source_present() and not self._mic_gone
                and bool(self.ch_keys)
                and self._selected_ch in self.mic_of)
        debug.mic_trace("pult live=%s sinkP=%s sinkG=%s srcP=%s "
                     "micG=%s busy=%s core=%r"
                     % (live, self._sink_present(),
                        self._sink_gone,
                        self._source_present(),
                        self._mic_gone, self._busy,
                        self.mic_picker.core.node))
        if not live and not self._busy:
            # Report the first missing step in setup order.
            if not self.ch_keys:
                miss = "Use + on the Target card"
            elif not self.mic_picker.core.node:
                miss = ("mic not resolved -- re-pick the mic"
                        if self.memory.mic_for(self.sink_node)
                        else "pick a measurement mic to start")
            elif not self._source_present() or self._mic_gone:
                miss = "mic offline: %s" % self.mic_picker.core.node
            elif self._selected_ch not in self.mic_of:
                miss = "Assign a capture channel to %s" % target
            elif not self._sink_present() or self._sink_gone:
                miss = "sink offline: %s" % (self.sink_node or "?")
            else:
                miss = self._output_hint(target)
            debug.mic_trace("pult %r core=%r"
                         % (miss, self.mic_picker.core.node))
            self._say(miss)
            self._pult_missed = True
        elif not self._busy and getattr(self, "_pult_missed",
                                        False):
            # the court announces the acquittal too: a verdict
            # written before the mic was born used to outlive
            # its own truth -- the live passes moved the
            # buttons but never erased the text, and the field
            # judged the window by the words
            self._say("Ready")
            self._pult_missed = False
        self.play_btn.set_sensitive(not self._busy and live)
        if getattr(self, "relevel_btn", None) is not None:
            self.relevel_btn.set_sensitive(not self._busy and live)
        if getattr(self, "knee_btn", None) is not None:
            self.knee_btn.set_sensitive(self._knee_btn_live())
        self.stop_btn.set_sensitive(self._busy)
        if getattr(self, "sink_dd", None) is not None:
            # mid-sweep the route is not a choice
            self.sink_dd.set_sensitive(not self._busy)

    def _ensure_session(self, arm=True, quiet=False):
        """Open the profile offline. Only Play needs a usable graph.

        A sink can appear in the picker but still fail the playback
        checks. A refusal must leave the existing takes available.
        """
        if self.session is None:
            mic = self.mic_picker.core.node
            # A SESSION IS BUILT ONCE, in the constructor, so nothing
            # about a single run may be settled here. Which sweeps
            # hunt is not a property of a session at all: the
            # auto-level button runs the search and hands the number
            # over, and the flag that used to be passed here went out
            # of SessionConfig with the search itself.
            _t = time.monotonic()
            cfg = ms.SessionConfig(
                sink=self.sink_node,
                source=pw_backend.entry_node(mic),
                # the CARD's width where there is a card. One column
                # holds a canvas, and a session built to SHOW takes
                # records nothing with that number: the arming half
                # below is what a sweep has to get past.
                channels=self.mic_ch or 1,
                mute_others=True, device=self.sink_desc,
                play_map=self._play_map(), play_device=self._sweep_device,
                start_volume=self.memory.volume_for(
                    self.sink_node, self._source_name()))
            try:
                self.session = ms.MeasureSession(cfg, resolve=False)
                debug.timing("  session construct", _t)
            except ms.RefusalError as e:
                self.session = None
                if not quiet:
                    self._error(str(e))
                return False
            except Exception as e:               # missing tools, etc.
                self.session = None
                if not quiet:
                    self._error("Could not start: %s" % e)
                return False
            self._adopt_canvas()
        if arm and not self._entered:
            if not self.mic_picker.core.node:
                if not quiet:
                    self._error("Pick a measurement mic first.")
                return False
            if not self.mic_ch:
                # A REMEMBERED NAME THAT NEVER RESOLVED still fills
                # the picker, and the width comes from the live card,
                # so there is nothing to sweep into. The canvas above
                # does not care: those takes are already recorded.
                if not quiet:
                    self._error("That microphone is not on the "
                                "system right now.")
                return False
            try:
                self.session.arm(self._pw.last_dump)
                self._entered = True
            except ms.RefusalError as e:
                if not quiet:
                    self._error(str(e))
                return False
            except Exception as e:
                if not quiet:
                    self._error("Could not start: %s" % e)
                return False
        return True

    def _start_measure(self, ch, level_only=False):
        if self._busy or getattr(self, "_limit_dialog", None) is not None:
            return
        if not 0 <= ch < len(self.ch_keys):
            return
        target = self.ch_keys[ch]
        if target not in self._mapped_targets:
            self._error(self._output_hint(target))
            return
        if (self._sweep_device != pw_backend.live_device_key(self.sink_node)
                or self._play_map().get(target) != self._mapped_targets[target]):
            self._refresh_all()
            self._error("The output changed. Check Sweep via before measuring.")
            return
        maximum = self._limit_percent / 100.0
        if not maximum or self._limit_device != self._sweep_device:
            self.limit_button.grab_focus()
            self._error("Set a Sweep Limit in Output before playing a sweep.")
            return
        if not level_only and self.vol_spin.get_value() / 100.0 > maximum:
            self._error("The measurement level exceeds the Sweep Limit. "
                        "Lower the level or measure it again within the limit.")
            return
        # A WALK REPLACES THE MAP, PICK OR NO PICK. With a rung chosen
        # it replaces the rungs above it; with none chosen it replaces
        # all of them, which is the bigger loss of the two and was the
        # one nobody was told about.
        eats_map = level_only and bool(self._map_rungs())
        if not self._loud_ack or (eats_map and not self._rebuild_ack):
            self._confirm_loud(
                lambda: self._start_measure(ch, level_only),
                level_only=level_only)
            return
        # spent on the way past: a walk that is stopped or fails must
        # ask again, and by here the re-entrant call has already
        # cleared the gate
        self._rebuild_ack = False
        # A LEVEL OF ZERO IS NOT A REQUEST TO GUESS. It used to start
        # a hunt, which was my invention and nobody asked for it -- and
        # it punched a hole in the fader law this window is built on:
        # the sweep plays the fader's number, ALWAYS, so the behaviour
        # is always predictable. Implicit behaviour is worse than a
        # refusal that names the next move.
        if not level_only and self.vol_spin.get_value() <= 0:
            self._error("The measurement level is at zero, so the sweep "
                        "would be silent.\n\nSet a level, or press the "
                        "auto-level button to measure one.")
            return
        if ch not in self.mic_of:
            # WITH TWO CAPSULES DECLARED a target has to be pointed at
            # one of them. The pult already refuses, and this is the
            # same refusal at the other door: the releveler starts a
            # sweep too, and a missing key used to read as column 0.
            self._error("Nothing captures %s yet.\n\nOn the "
                        "microphone's card, say which capture channel "
                        "captures it."
                        % (self.ch_keys[ch]
                           if 0 <= ch < len(self.ch_keys) else "it"))
            return
        if not self._ensure_session():
            return
        if self._sink_gone or self._mic_gone:
            return    # play is locked; stray starts no-op here
        self._level_only = level_only
        # THE ONE DOOR of the fader law: every take starts by
        # setting the session level to the fader's number, read
        # on the main thread here, applied by the worker after
        # the session is entered. One door, zero shield flags.
        # the fader's number, snapshotted here because a worker thread
        # cannot read a widget. Not a mode, not a signal: a level
        self._take_level = self.vol_spin.get_value() / 100.0
        # The recording input need not be the visible microphone tab.
        self._run_source = self._selected_source() or {}
        self._run_col = self.mic_of[ch]
        self._run_cal = self.cal.get(self._run_col, self.cal.get(str(self._run_col)))
        self._run_info = self._source_info()
        self._take_gain = self._input_gain_for_run()
        self._stop_asked = False
        self._walk_why = None
        self._run_target = target
        self._run_output = self._mapped_targets[target]
        self._run_limit = sweep_io.SweepLimit(
            maximum, self._sweep_device, self._run_output, lambda: self._stop_asked,
            self._limit_readback)
        self._arm_walk(level_only)
        self._busy = True
        self._set_row_sensitive(False)
        self._update_pult()
        self._say(
            "Measuring the level on %s\u2026" % self.ch_keys[ch]
            if level_only else
            "Measuring %s\u2026" % self.ch_keys[ch])
        self._input_jobs.submit(self._measure_worker)

    def _hunt_level(self):
        """Return the level, search report and completed map together.

        The search is a DIFFERENT JOB with a different owner. It plays
        its own sweeps, claims the hardware for each, and hands back a
        number; nothing it does is a take, so nothing has to be
        discarded afterwards to pretend it was not one.
        """
        WHY = {"overlap": "checking the lower microphone gain at the same output",
               "scatter": "measuring the scatter at the same level"}
        resume = None

        def about_to(v, step):
            """BEFORE the sweep, because after it the level has
            already been in someone's ears. His near miss: a walk at
            80% with the wrong earphone in the coupler, stopped only
            because he read the line in time.

            `step` is a number for a rung of the ladder and a WORD for
            the sweeps that are not rungs -- the base's repeat and a
            rebuild's seating check. Announced as bare numbers they
            read as a stutter, or as one step played twice at two
            different volumes, which is what he saw.
            """
            cap = self._run_limit.maximum if self._run_limit else None
            label = MeasureWindow._ladder_labels((), v, cap)[v]
            if step == "seating":
                status = f"{self._run_target} · Step {resume} · Setup check at {v:.2%}"
            elif step == resume:
                status = f"{self._run_target} · Step {step} · Measuring at {label}"
            else:
                status = ("%s: about to sweep at %s  (%s)"
                          % (self._run_target, label, WHY.get(step, "step %s" % step)))
            self._post_status(status)
            GLib.idle_add(self._ladder_announce, float(v), step)

        def said(p):
            GLib.idle_add(self._probe_judged, p)
            thd = ("n/a" if p.thd_pct is None else
                   "%s%s%%%s" % ("<=" if p.thd_bound else "",
                                 measure_build.pct_word(p.thd_pct),
                                 "" if p.margin_db is None else
                                 " (%+.0f dB over its floor)" % p.margin_db))
            self._post_status(
                "%s: leveling %d%%  (%s, peak %.1f dBFS, SNR %s, "
                "THD@1k %s, step %d)"
                % (self._run_target, round(100 * p.volume), p.phase,
                   p.peak_dbfs,
                   "%.1f" % p.snr_db if p.snr_db is not None else "n/a",
                   thd, p.step))

        # A REBUILD DOES NOT SEARCH. The search exists to find a level
        # for a rig nothing is known about; when a rung is chosen,
        # everything below it is already measured and the level is
        # read off those rungs. Searching again spends five or six
        # sweeps on ground already walked -- and worse, it MOVES the
        # level, so the rungs kept and the rungs added would be about
        # two different settings of the knob.
        raw_path = _walk_raw_path(self.session, self._run_target)
        keep = getattr(self, "_walk_keep", None)
        if keep is not None:
            old = getattr(self, "_walk_old", None) or []
            got = level_run.rolled_back(old, keep)
            if not got and old:
                # KEEPING NONE IS STILL NOT A SEARCH. His rule: if I
                # want a hunt I mark nothing, and that is a different
                # operation. With every rung dropped there is nothing
                # to read a level off -- but the levels the old map
                # walked are recorded, and the quietest of them is
                # where this walk starts. The search's answer is
                # already in the map; spending six sweeps to find it
                # again is the full cycle he asked to be rid of.
                return self._walk_map(
                    about_to, min(r["level"] for r in old), None, raw_path)
            if got:
                # AND IT IS STEPPED LIKE THE WALK IT CONTINUES,
                # without being told how: coarse or fine is decided by
                # how many rungs the ladder holds, so a rebuild that
                # keeps three of them is at rung three and steps the
                # way rung three does. Two earlier cuts passed a
                # boundary LEVEL here -- one guessed from the kept
                # top, one read from the map -- and both were answering
                # a question that a count does not raise.
                keep_top = max(r["level"] for r in got)
                resume = _walk_step(self._walk_probes, got) + 1
                return self._walk_map(about_to, keep_top, got, raw_path)
        replay = list(getattr(self, "_walk_replay", None) or [])
        self._walk_probes = list(replay)
        self._walk_phase = "search"
        col = self._run_col
        # A resumed search already announces absolute probe numbers.
        announce, capture = _walk_callbacks(about_to, raw_path)
        vol, probes = level_run.hunt(
            self.session.sink, self.session.source,
            self.session.cfg.channels,
            sink_name=self.session.sink_ident["name"],
            analyze=col,
            sweep=self.session.sweep, freqs=self.session.freqs,
            pre_silence=self.session.cfg.pre_silence,
            post_silence=self.session.cfg.post_silence,
            play_map=self.session._channel_map(self._run_target),
            on_probe=said, on_level=announce, raw_path=capture,
            should_stop=lambda: self._stop_asked,
            replay=replay, limit=self._run_limit,
            gain_of=lambda: self._run_gain(col))

        # Keep replayed steps before the probes made by this search.
        # Save them with the accepted rungs, even if a later sweep fails.
        self._walk_probes = replay + level_run.probe_records(probes)
        self._walk_settled = None if vol is None else float(vol)
        # THE EPILOGUE. The search stops as soon as it can name a safe
        # level; the map has to go UP until something gives, and the
        # two want opposite things. But the tedious half -- the quiet
        # rungs, the approach -- is already behind us, so this costs
        # three or four sweeps rather than a walk of its own.
        if vol is None:
            # AN INTERRUPTED SEARCH IS NOT A SEARCH. Half a walk knows
            # nothing, and letting it through would overwrite a level
            # that was settled properly -- his case, and an ordinary
            # one: a search started by accident and stopped in time
            # must leave what was there alone.
            return None, None, None
        if self._stop_asked:
            return None, None, None
        start = vol * 10.0 ** (-level_run.MAP_BELOW_DB / 60.0)
        _, _, rungs = self._walk_map(about_to, start, None, raw_path)
        if not rungs:
            return None, None, None
        return vol, level_run.summary(vol, probes), rungs

    def _walk_map(self, about_to, start, have, raw_path=None):
        """The map itself. Returns (level, summary, rungs) so the search's
        caller and the rebuild can share one exit.

        A REBUILD ENTERS HERE DIRECTLY, without a search: the level is
        already known from the rungs being kept.
        """
        self._walk_phase = "ladder"
        # THE COLUMN THAT HEARS THIS CHANNEL, read once: the walk
        # listens on it and the passport records it, and the two have
        # to name the same wire
        col = self._run_col
        initial = None
        if self._run_limit is not None and self._run_gain_kind == "analog":
            route = next((r for r in self._run_source.get("routes", []) if r.get("active")), {})
            if len(self._run_gains or []) == 1 or route.get("channel_volumes"):
                initial = self._run_gain(col)
        changed = False

        def set_gain(value):
            nonlocal changed
            changed = True  # a write may land even if readback fails
            self._assert_capture_gain(value)

        def overlap_failed(reason):
            self._walk_why = reason

        # headroom_map numbers only the new rungs. The canvas counts
        # search probes and kept rungs too. Repeats have named phases.
        probes = getattr(self, "_walk_probes", None) or []
        first = _walk_step(probes, have)
        announce, capture = _walk_callbacks(about_to, raw_path, first)

        try:
            rungs = level_run.headroom_map(
                self.session.sink, self.session.source,
                self.session.cfg.channels, start,
                sink_name=self.session.sink_ident["name"],
                analyze=col,
                sweep=self.session.sweep, freqs=self.session.freqs,
                pre_silence=self.session.cfg.pre_silence,
                post_silence=self.session.cfg.post_silence,
                play_map=self.session._channel_map(self._run_target),
                on_level=announce,
                on_step=lambda rows: GLib.idle_add(self._map_live, rows),
                have=have, limit=self._run_limit, raw_path=capture,
                set_gain=set_gain if initial else None,
                on_overlap_failure=overlap_failed,
                should_stop=lambda: self._stop_asked,
                gain_of=lambda: self._run_gain(col))
        except level_run.SeatingChanged as e:
            # Report the mismatch after restoring gain. Keep the saved map.
            self._walk_why = str(e)
            rungs = None
        finally:
            if changed:
                # Restore even after Stop or a failed overlap, before the
                # input is returned to the meters or ordinary takes.
                self._assert_capture_gain(initial[0], restoring=True)
        # Stop may return all the rungs measured so far. Only the GTK
        # completion callback can publish a finished walk.
        if not rungs or self._stop_asked or rungs[-1].get("stopped_by") == "asked":
            return None, None, None
        got = level_run.working_level(
            {self._run_target: rungs},
            (self.session.cfg.ppo if hasattr(self.session.cfg, "ppo")
             else None),
            {self._run_target: self._walk_settled}
            if self._walk_settled is not None else None)[0]
        return got, None, rungs

    def _map_entry(self, ch_key, rungs, col, old):
        """Stamp the walk with the wires it actually used."""
        src = self.session.source_ident or {}
        # prepare_sweep resolved the active jack immediately before
        # the first probe. A later graph may already show another jack.
        return {
            "rungs": list(rungs),
            # a rebuild never searches, so it keeps the search it had
            "probes": list(getattr(self, "_walk_probes", None)
                           or old.get("probes")
                           or []),
            # THE SEARCH'S ANSWER IS KEPT WITH THE MAP: it is the
            # recording level, and a rebuild that never searches must
            # still know it
            "settled": (self._walk_settled
                        if getattr(self, "_walk_settled", None) is not None
                        else old.get("settled")),
            # WHERE THE FINE STEP BEGAN, as an observation. Nothing
            # reads it to decide anything -- coarse or fine follows
            # from a rung's POSITION in the ladder, which needs no
            # record -- but a map that cannot say where its own
            # resolution changed is harder to argue with later.
            "fine_from": (float(rungs[level_run.MAP_DOWN_STEPS]["level"])
                          if len(rungs) > level_run.MAP_DOWN_STEPS
                          else None),
            "walked_utc": datetime.now(timezone.utc).isoformat(
                timespec="seconds").replace("+00:00", "Z"),
            # CONDITIONS, WRITTEN LIKE A TAKE'S. What can be read back
            # later is here to be COMPARED; what cannot is here to be
            # SHOWN. The analogue preamp inside a UMIK-2 is the second
            # kind today and is deliberately absent rather than
            # guessed: it answers only on the vendor HID interface,
            # two of these microphones report the same empty serial,
            # and a passport that claimed to know it would be lying.
            # It moves into the compared half by itself once a driver
            # publishes it.
            "conditions": {
                "sink": self.session.sink_ident.get("name"),
                "output_channel": self._run_output,
                "source": src.get("name"),
                "route": src.get("route"),
                # THE COLUMN THAT HEARD THE WALK, as a take records the
                # one that heard it. It was the column in view, the
                # microphone card's tab, which is the same wire only
                # while one capsule hears every target: with two,
                # walking FR with the other capsule's tab open wrote
                # the other capsule's column.
                "capture_channel": col,
                # AND NO CAPTURE GAIN. It is no condition of the walk
                # but of each sweep, and every probe and rung carries
                # its own (_run_gain). What stood here was the
                # session's last TAKE's: None for a walk no take came
                # before, and for one that did, the node's average at
                # that take, whichever column the walk listened on.
            },
        }
    def _commit_map(self, result):
        self._commit_name()
        pid = self._ensure_pid()
        profile = self.parent.store.get(pid)
        key = self._run_target
        old = level_run.passport_of(profile).get(key)
        entry = self._map_entry(key, result["rungs"], self._run_col, old or {})
        grid = None
        if "grid" not in (profile.get("measurement") or {}):
            grid = {"f_lo": mc.GRID_F_LO, "f_hi": mc.GRID_F_HI, "ppo": mc.GRID_PPO}
        level = None
        src = self._source_name()
        if src and result["level"] is not None:
            level = measure_prefs.SweepLevel(
                self.sink_node, src, self.memory.volume_for(self.sink_node, src),
                result["level"])
        change = LevelMapEdit(pid, key, old, entry, grid, level,
                              self.session._level_found, result.get("found"))
        label = "Rebuild" if old or key in level_run.maps_of(profile) else "Record"
        self._save_map_edit(change, label)

    def _on_delete_map(self, _button):
        if (self._walk_live and self._walk_here()) or not self._map_rungs():
            return
        self._commit_name()
        profile = self.parent.store.get(self.edit_pid)
        key = self.ch_keys[self._selected_ch]
        try:
            self._save_map_edit(LevelMapEdit.delete(profile, key), "Delete")
        except OSError as e:
            self._error("Could not delete the level map: %s" % e)
            return
        self._refresh_all()

    def _save_map_edit(self, change, verb):
        store = self.parent.store
        store.save_user(change.apply(store.get(change.pid), True))
        if change.level:
            try:
                change.level.apply(None, self.memory, True)
            except OSError as e:
                # The profile is already on disk. Keep its Undo available.
                self._error("Could not remember the sweep level: %s" % e)
        self._show_map_edit(change, True)
        self.parent._push_history("%s Level Map (%s)" % (verb, change.key), change)
        if self.parent.current_pid == change.pid:
            self.parent._canvas_refresh()

    def _show_map_edit(self, change, redo):
        self._map_pick = None
        self._rebuild_ack = False
        self._sync_relevel()
        if change.level and redo:
            self._manual_pairs.discard((change.level.sink, change.level.source))
        if self.session is None:
            return
        profile = self.parent.store.get(change.pid)
        self.session.set_headroom(change.key, level_run.maps_of(profile).get(change.key))
        level = change.level
        if level and (level.sink, level.source) == (self.sink_node, self._source_name()):
            self.session.set_level(level.after if redo else level.before)
            self.session._level_found = change.search if redo else change.previous_search

    def _measure_worker(self):
        """One take on a worker thread, or one level search.

        THE FADER DOES NOT FOLLOW A SEARCH: an intermediate level is
        not a setting anyone chose, so the search narrates itself in
        the status line and the control learns the answer at the end.
        """
        result = {"error": None, "capture": None, "level": None,
                  "found": None, "word": None}
        try:
            # Stop can arrive while a preceding fader write is finishing.
            if self._stop_asked:
                raise sweep_io.MeasureCancelled()
            self._assert_entry_route()
            self._assert_capture_gain()
            if self._stop_asked:
                raise sweep_io.MeasureCancelled()
            if self._level_only:
                _, self._run_output = self.session.prepare_sweep(self._run_target)
                result["level"], result["found"], result["rungs"] = self._hunt_level()
                # IT TRAVELS WITH THE RESULT, and does not go through
                # _post_status. That channel is for progress, which is
                # meant to be overwritten -- including by the "Ready"
                # _measure_done posts a callback later, which is what
                # erased every closing sentence this window ever said.
                if result["level"] is None:
                    said = ("%s: search stopped -- the level "
                            "is unchanged" % self._run_target)
                else:
                    said = ("%s: level %d%%"
                            % (self._run_target,
                               round(100 * result["level"])))
                # and the map's own reason, when it left one: a walk
                # can refuse while the level stands, and it can be the
                # whole reason there is no level at all
                result["word"] = said
                if self._walk_why and result["rungs"]:
                    result["overlap_failure"] = self._walk_why
                elif self._walk_why and not self._stop_asked:
                    result["word"] = "%s  (%s)" % (said, self._walk_why)
                    result["notice"] = (
                        "%s level map unchanged.\n\n%s\n\n"
                        "Check the earpiece or microphone position. "
                        "If either moved, start over with no row selected."
                        % (self._run_target, self._walk_why))
            else:
                self.session.set_level(self._take_level)
                col = self._run_col
                result["capture"] = self.session.capture(
                    self._run_target, analyze=col,
                    capture_gain=self._run_gain(col), limit=self._run_limit)
        except level_run.MapInterrupted as e:
            # Keep the accepted rows as a single map edit. An unfinished
            # walk cannot set the recording level.
            result["rungs"] = e.rungs
            result["interruption"] = (e.kind, e.level, str(e))
            debug.crashed("the level map", e, expected=EXPECTED_FAILURES)
        except sweep_io.MeasureCancelled as e:
            # A STOP IS NOT A FAILURE. The Stop button, the close and a
            # signal all cancel a take; _measure_done keeps quiet about
            # it, and so does the console.
            result["error"] = e
        except Exception as e:
            result["error"] = e
            debug.crashed("the measurement", e, expected=EXPECTED_FAILURES)
        GLib.idle_add(self._measure_done, result)

    def _post_status(self, text):
        GLib.idle_add(self._say, text)

    def _measure_done(self, result):
        # The worker produces samples. GTK alone changes the take list,
        # so a concurrent trash click always refers to a published take.
        if result.get("capture") and result["error"] is None:
            rec, samples, _notes = result["capture"]
            self.session.add_capture(rec, samples)
            self._commit_live_take(rec)
        notice = result.get("notice")
        if result.get("rungs") and result["error"] is None:
            if self._stop_asked:
                result["word"] = "%s: search stopped -- the level is unchanged" % self._run_target
            else:
                try:
                    self._commit_map(result)
                except OSError as e:
                    result["error"] = e
                else:
                    if result.get("interruption"):
                        result["word"], notice = _interrupted_map_report(
                            self._run_target, self._walk_probes, result["rungs"],
                            result["interruption"])
                    elif result.get("overlap_failure"):
                        result["word"], notice = _overlap_map_report(
                            self._run_target, self._walk_probes, result["rungs"],
                            result["level"], result["overlap_failure"])
        self._run_source = self._run_cal = self._run_info = None
        self._walk_ch = None
        self._walk_probes = []
        self._walk_old = []
        self._busy = False
        self._run_target = None
        self._run_output = None
        self._run_limit = None
        self._run_col = None
        self._walk_live = False
        self._map_partial = []
        # AND THE FRAME, by the same law as everywhere in this window:
        # the rungs move from the walk's own stack back to what is on
        # disk here, and whoever changes what a canvas shows asks for
        # the frame in the same place.
        self._map_announce = None
        self._walk_phase = None
        self._probes_fresh = False
        self._ladder_repaint()
        self._set_row_sensitive(True)
        self._update_pult()
        # THE RUN'S REPORT, NOT THE PULT'S STATE. "Ready" describes the
        # buttons, and it was also the last thing posted on every run:
        # it arrived through the same idle queue as whatever the worker
        # had just said, one callback later, so the report was drawn
        # and wiped inside one turn of the main loop. Ordering the two
        # by hand is a rule the next caller breaks; the report having
        # one owner is not.
        self._say(result.get("word") or "Ready")
        err = result["error"]
        if isinstance(err, sweep_io.MeasureCancelled):
            self._refresh_all()              # Stop: quiet, nothing stored
            return False
        if err is not None:
            self._error("Measurement failed: %s" % err)
        elif notice and not self._stop_asked:
            self._error(notice)
        self._refresh_all()
        return False

    def _set_row_sensitive(self, on):
        self.parent._update_undo_buttons()
        self.mic_group.set_sensitive(on)
        if on:
            self._dress_outputs()
        else:
            self.routing.popup.popdown()
            self._via_picker.popdown()
            self._source_btn.popdown()
            if self.mic_inputs is not None:
                self.mic_inputs.inputs.popdown()
                self.mic_inputs.assign.popdown()
        self.limit_button.set_sensitive(on and bool(self._limit_device))
        self.routing.panel.set_sensitive(on)
        self._via_picker.set_sensitive(on)
        self._sync_level_fader()
        # The target strip stays live. Only the running target is pinned.
        self._dress_add_button()
        self._dress_col_buttons()
        if on and self._pending_graph is not None:
            graph, self._pending_graph = self._pending_graph, None
            self._on_pw_state(graph)

    # ---- the incremental contract ------------------------------------
    def _ensure_pid(self):
        """New starts with the targets shown when the window opens.
        Only the final output can claim its binding, at close.
        """
        if self.edit_pid:
            return self.edit_pid
        store = self.parent.store
        keys = list(self.ch_keys)
        pid = store.save_user({
            "name": self._profile_name(),
            "preamp": 0.0, "ch_keys": keys,
            "channels": {k: {"bands": []} for k in keys}})
        self.edit_pid = pid
        self._minted = pid
        return pid

    def _settle_home(self, pid):
        """Give a profile this window MINTED a home, if it earned
        one: the sink it ended up measuring, and only when that sink
        is the one the parent is playing. Measuring a device you are
        not listening to must not reach across and change what you
        ARE listening to. An edited profile is never rehomed -- its
        home is not this window's business."""
        if getattr(self, "_minted", None) != pid or not pid:
            return
        if not self.sink_node or self.sink_node != getattr(
                self.parent, "node", None):
            return
        try:
            key = pw_backend.live_device_key(self.sink_node)
            self._creation_step.device = key
            self._creation_step.previous = self.parent.store.binding_for(key)
            self.parent.store.set_binding(key, pid)
        except Exception as e:
            debug.log("settle home: %s" % e)

    def _name_input(self, row):
        row.set_tooltip_text(row.get_text())
        self.parent._update_undo_buttons()

    def _name_changed(self):
        if not self.edit_pid:
            return False
        prof = self.parent.store.get(self.edit_pid)
        return (not prof.get("builtin") and self.name_row.get_text() != prof.get("name")
                and self._profile_name() != prof.get("name"))

    def _commit_name(self, *_):
        # Leave typing to the entry's own undo stack until Enter, focus
        # loss or the next model operation. A rename is one global step.
        if self.parent._restoring or not self._name_changed():
            return
        store = self.parent.store
        prof = store.get(self.edit_pid)
        store.save_user(dict(prof, name=self._profile_name()))
        self.parent._record_profile_edit("Rename Profile", prof, ("name",))
        self._refresh_big()

    def _commit_live_take(self, rec):
        """An accepted take is a fact of the profile the moment it
        exists: kill the app, pull the plug -- the take survives.
        Threads one canvas session entry through the sitting and remembers
        the canvas id so this row's trash can deletes from the
        profile too.

        Stored under the name the session kept it under, the target
        the sweep was started for -- not under whatever sits at that
        tab's position by the time the sweep ends."""
        try:
            pid = self._ensure_pid()
            key = rec.channel
            cal = self._run_cal
            self._commit_name()
            old = self.parent.store.get(pid)
            ids = measure_build.commit_take(
                self.parent.store, pid, self.session, key, key, rec.id,
                cal=cal, source=self._run_info,
                canvas_session=self._canvas_session)
            self._canvas_session = ids["session"]
        except Exception as e:
            self._error("Could not store the take: %s" % e)
            return
        self._canvas_ids[(key, rec.id)] = ids["take"]
        self._record_take_edit(old, ids["take"], rec, True)

    def _adopt_canvas(self, only=None, records=None):
        """Seed the fresh session with the profile's stored takes so
        the counts, the spread statistics and the take list span the
        whole history instead of one sitting. Adoption is
        unconditional -- a foreign rig blocks ADDING, not viewing
        -- and adopted takes come back as records without samples
        (the canvas magnitudes on the canvas grid); their trash
        cans delete from the profile."""
        if not self.edit_pid or self.session is None:
            return
        prof = self.parent.store.get(self.edit_pid) or {}
        m = prof.get("measurement") or {}
        takes = m.get("takes") or []
        if not takes:
            return
        # The rig's identity gates nothing (field doctrine): a
        # mixed canvas is judged by its own statistics -- the
        # per-take-calibrated spread feeds spread_trust_bound,
        # trust sinks, the trusted band shrinks. The per-take
        # passports (schema v5) will mark foreign takes in the
        # take rows; the whole-canvas subtitle enumeration died
        # with measurement.source.
        g = m.get("grid") or {}
        freqs = mc.log_grid(float(g.get("f_lo", mc.GRID_F_LO)),
                            float(g.get("f_hi", mc.GRID_F_HI)),
                            int(g.get("ppo", mc.GRID_PPO)))
        keys = {only} if only else set(self.ch_keys[:self.n_ch])

        def conf(a):
            # stored abstentions are None (JSON has no NaN);
            # the pen wants NaN back
            if a is None:
                return None
            return [float("nan") if v is None else float(v)
                    for v in a]

        for t in takes:
            key = t.get("channel")
            if key not in keys:
                continue
            # Undo in the same sitting keeps the unrounded analysis and
            # the local ID. After a rig change use the saved canvas IDs.
            cid = t.get("id")
            if records and cid in records and t.get("session") == self._canvas_session:
                rec = records[cid]
                self.session.adopt_take(key, rec)
                self._canvas_ids[key, rec.id] = cid
                continue
            rec = ms.TakeRecord(
                t.get("id"), key, freqs,
                t.get("mag_db_uncal") or [],
                t.get("delay_ms"), t.get("snr_db"),
                t.get("peak_dbfs"), int(t.get("clipped") or 0),
                int(t.get("repaired") or 0), None,
                chan_vol=t.get("chan_vol"),
                soft_vol=t.get("soft_vol"),
                noise_dbfs=t.get("noise_dbfs"),
                capture_channel=t.get("capture_channel"),
                capture_gain=t.get("capture_gain"),
                output_channel=t.get("output_channel"),
                created_utc=t.get("created_utc"),
                h2_db=conf(t.get("h2_db")),
                h3_db=conf(t.get("h3_db")),
                thd_db=conf(t.get("thd_db")),
                thd_noise_db=conf(t.get("thd_noise_db")),
                hohd_db=conf(t.get("hohd_db")),
                linear_ir=t.get("linear_ir"),
                hohd_floor_db=conf(t.get("hohd_floor_db")))
            self.session.adopt_take(key, rec)
            self._canvas_ids[(key, rec.id)] = rec.id
        if only is None:
            self._refresh_all()

    def _should_autofit(self, pid):
        """Full house and an unsettled fit: three clean takes on
        every channel (the session adopted the history, so the
        counts span it) and a fit that is absent, stale or does not
        cover the canvas. Hand-edited fits are never discarded
        silently -- the editor's Re-fit asks."""
        if self.session is None:
            return False
        if any(self._clean_count(i) < CLEAN_TARGET
               for i in range(self.n_ch)):
            return False
        prof = self.parent.store.get(pid) or {}
        m = prof.get("measurement") or {}
        if not m.get("takes"):
            return False
        fit = prof.get("fit")
        if not fit:
            return True
        if fit.get("edited"):
            return False
        want = int(self.bands_spin.get_value_as_int())
        have = (fit.get("params") or {}).get("bands")
        if have is not None and int(have) != want:
            return True    # the dial moved past the fitted budget
        prefs = prof.get("fit_prefs") or {}
        params = fit.get("params") or {}
        if any(k in prefs and prefs[k] != params.get(k) for k in ("f_lo", "f_hi")):
            return True
        from . import refit
        ids = refit.fit_take_ids(m)
        return (refit.fit_is_stale(prof)
                or bool(ids - set(fit.get("takes") or [])))

    def _parent_reload(self, pid):
        """Freshen the parent after a session WITHOUT changing what
        the device plays.

        Editing a profile is not choosing it. This used to load the
        edited profile into the parent whenever it belonged to the
        parent's current device, so opening any inactive profile
        just to look at it switched the machine over on close: the
        field put the original back more than twenty times in one
        day. The fit runner already had the right rule and this
        borrows it -- reload only what is ALREADY playing, otherwise
        refresh the list and leave the sound alone.

        A newly created profile still lands active, and by the
        honest route rather than a special case: creating it bound
        it to the sink, and the parent reloads that binding when the
        window closes."""
        try:
            if (self.parent.node == self.sink_node
                    and self.parent.current_pid == pid):
                self.parent._select_device(self.sink_node,
                                           load=False)
                self.parent._load_profile(pid)
            else:
                self.parent._populate_picker()
        except Exception:
            pass
        return False

    def _save_mic_edit(self, label, by_hand=False, gain_before=None):
        self._commit_name()
        src = self._selected_source()
        if not src:
            return
        key = pw_backend.live_device_key(src["name"])
        before = self.mic_store.match(key) or {"columns": {}, "serial": ""}
        self._persist_mic(by_hand=by_hand)
        after = self.mic_store.match(key)
        change = measure_prefs.MicEdit.between(before, after) if after else None
        if change and change.before == change.after:
            change = None
        # A repeat can find the same knee but move a manually set fader.
        if gain_before is not None:
            gain_after = round(self.gain_spin.get_value())
            if gain_before != gain_after:
                change = measure_prefs.InputGain(self._knee_key(), gain_before,
                                                 gain_after, change)
        if change is not None:
            self.parent._push_history(label, change)

    def _persist_mic(self, by_hand=False, chosen=False):
        """Save the chosen mic + its per-capture-channel cal (bound to the
        source node) and remember the mic for this sink as soon as either
        changes -- not only at create."""
        src = self._selected_source()
        if not src:
            debug.mic_trace("persist skip core=%r"
                         % self.mic_picker.core.node)
            return
        existing = self.mic_store.match(pw_backend.live_device_key(src["name"]))
        # an empty set means "still loading" from a handler and
        # "take it off" from a hand -- measure_prefs decides which,
        # and only a hand may empty the block
        cal = measure_prefs.cal_to_store(
            self.cal, (existing or {}).get("cal"), by_hand)
        # a measured sensitivity is a statement about this rig, worth
        # writing down for the same reason a calibration is -- and a
        # rig with no calibration is every rig until one is chosen
        knees = self._knees_for_store(src, existing)
        # BY_HAND AND CHOSEN ARE NOT ONE FLAG, and the file lost a
        # pick because they were treated as one: by_hand empties the
        # calibration block (an operator taking a cal off), while
        # choosing a rig says nothing about calibration and must
        # never erase one.
        if not measure_prefs.worth_saving(cal, existing, by_hand,
                                          knees=knees,
                                          columns=self.mic_cols,
                                          chosen=chosen):
            return
        chans = {str(c): {} for c in self.mic_cols}
        for k, old in (existing or {}).get("columns", {}).items():
            if k in chans or not k.isdigit():
                continue
            if int(k) >= self.mic_ch:
                # A narrower device configuration can hide existing inputs.
                chans[k] = {n: v for n, v in old.items() if n != "takes"}
            else:
                chans[k] = {"disabled": True}
        by_name = (self._takes_pending if self._takes_pending is not None
                   else self._stored_takes())
        # THE PROFILE IN FRONT OF THE RIG DECIDES NOTHING HERE. This
        # walked the open profile's targets and wrote only those, so
        # every save quietly dropped the assignments made for any
        # other target -- the ones just made on a profile that has no
        # sides yet, and the ones made earlier on a wider one. The
        # profile's own order is kept where it applies and the rest
        # follows it, because order is display and this file is a
        # record of the RIG.
        rest = sorted(k for k in by_name if k not in self.ch_keys)
        for key in list(self.ch_keys) + rest:
            col = by_name.get(key)
            if str(col) in chans:
                chans[str(col)].setdefault("takes", []).append(key)
        for k, path in cal.items():
            chans.setdefault(str(k), {})["cal"] = path
        for k, rec in knees.items():
            chans.setdefault(str(k), {})["knee"] = rec
        body = {"name": src["desc"], "node_match": src["name"],
                "serial": ((existing or {}).get("serial", "")
                           or measure_prefs.serial_from_cal(cal.values())),
                "columns": chans}
        if existing:
            body["id"] = existing["id"]
        pid = self.mic_store.save(body)
        if chosen or self.memory.mic_for(self.sink_node) != pid:
            self.memory.remember(self.sink_node, mic_profile=pid)

    def _source_info(self):
        """What the session cannot know about the rig: its display
        name and serial (from the saved mic profile matching the
        selected source, when one exists). Feeds measure_build's
        source block; called on the main thread before the worker."""
        name = self.mic_picker.core.node
        if not name:
            return None
        existing = self.mic_store.match(pw_backend.live_device_key(name))
        return {"name": self.mic_picker.core.desc,
                "serial": ((existing or {}).get("serial", "")
                           or measure_prefs.serial_from_cal(
                               self.cal.values()))}

    def _profile_name(self):
        return (self.name_row.get_text().strip() or self.sink_desc)

    # ---- scroll taming (wheel must not change spin/dropdown values) ----
    def _tame_scroll(self, widget):
        """Keep the wheel from editing a value; scroll the page."""
        ctrl = Gtk.EventControllerScroll.new(
            Gtk.EventControllerScrollFlags.VERTICAL)
        ctrl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        ctrl.connect("scroll", self._on_widget_scroll)
        widget.add_controller(ctrl)

    def _on_widget_scroll(self, ctrl, dx, dy):
        """CAPTURE-phase handler backing _tame_scroll: forward the
        wheel to the enclosing scrolled page and swallow it here, so
        the hovered value is left untouched."""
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
                          min(new,
                              adj.get_upper() - adj.get_page_size()))
                adj.set_value(new)
        return True

    # ---- dialogs / teardown -----------------------------------------------
    def _rebuild_gain_warning(self, rungs, keep, step):
        """Check only the measurements this partial walk will reuse."""
        col = self.mic_of.get(self._selected_ch)
        key = self._knee_key()
        if col is None or key is None:
            return ""
        current = self._record_gain_percent(key, col)
        if current is None:
            return ""
        if keep is not None:
            # Even a rebuild from the lowest rung keeps the search answer.
            saved = {level_run.search_gain(self._ladder_record())}
            kept = level_run.rolled_back(rungs, keep)
        else:
            saved = set()
            kept = level_run.probes_before(self._ladder_probes(), step)
        # A map switches back to the kept range for its seating replay.
        # Calibrated ranges are already on the base rung's scale.
        saved.update(level_run.sweep_gain_percent(row) for row in kept
                     if not row.get("capture_offset_db"))
        saved.discard(None)
        if not saved or saved == {current}:
            return ""
        gains = ", ".join(f"{n}%" for n in sorted(saved))
        target = self.ch_keys[self._selected_ch]
        label = self._mic_labels()[col]
        note = (f"{label} input gain is now {current}%. "
                f"The {target} measurements you’re keeping used {gains}.")
        if keep:
            return note + " A gain change can look like a shift in seating."
        if step is not None:
            return note + " Earlier steps may skew the level search."
        return note + " The saved sweep level may no longer be valid."

    def _confirm_loud(self, on_ok, level_only=False):
        """The last gate before minutes and data are spent.

        IT HAS TO NAME BOTH COSTS. The volume was the only one it knew
        about, and that was enough while every walk started from
        nothing. With a rung chosen, pressing through this dialog also
        THROWS AWAY the rungs above it, and a dialog that mentions the
        noise and not the deletion is worse than none: it is read as
        the whole warning.

        The mark itself is harmless -- it changes nothing until this
        button is pressed -- which is exactly why the warning belongs
        here rather than at the moment of marking.
        """
        maximum = self._limit_percent
        body = f"“{self._profile_name()}” on {self.sink_desc}. "
        if level_only:
            body += f"The search can raise the output to {maximum}%."
        else:
            body += (f"This sweep will play at {self.vol_spin.get_value():.0f}%. "
                     f"Automatic sweeps can reach {maximum}%.")
        body += (" Take your headphones off before playback. The limit "
                 "controls the output fader. It cannot guarantee a safe sound level.")
        go = "Play sweep"
        got = self._map_rungs() if level_only else []
        k = self._pick_rung() if level_only else None
        st = self._pick_step() if level_only else None
        warning = ""
        if got and k is not None and k <= len(got):
            warning = self._rebuild_gain_warning(got, k, None)
            if k == len(got):
                body += "\n\n" + _resume_hint(got[-1]["level"], self._map_pick)
                go = "Play and resume"
            else:
                body += (
                    "\n\nRebuilding from %d%% replaces the top %d rung(s) "
                    "and keeps the original search result and %d lower rung(s)."
                    % (round(100.0 * got[k]["level"]), len(got) - k, k))
                go = "Play and rebuild"
        elif st is not None:
            warning = self._rebuild_gain_warning(got, None, st)
            body += (
                "\n\nResuming the search from step %d keeps the first "
                "%d step(s), repeats the rest of the search and replaces "
                "all %d rung(s) of this channel's map."
                % (st, st - 1, len(got)))
            go = "Play and resume"
        elif got:
            body += (
                "\n\nA new level search will replace all %d rung(s) "
                "of this channel's map." % len(got))
            if not self._map_output_changed():
                body += " If nothing moved, you can select a row to rebuild from instead."
            go = "Play and replace the map"
        if k is not None or (st is not None and st > 1):
            body += ("\n\nIf you moved the earpiece or microphone, cancel "
                     "and start over with no row selected.")
        if warning:
            body = warning + "\n\n" + body
            go = "Play anyway"
        dlg = Adw.AlertDialog(
            heading="This will play loudly",
            body=body)
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("go", go)
        if not warning:
            dlg.set_response_appearance("go", Adw.ResponseAppearance.SUGGESTED)
        dlg.set_default_response("cancel" if warning else "go")
        dlg.set_close_response("cancel")

        def on_resp(_d, resp):
            if resp == "go":
                self._loud_ack = True
                self._rebuild_ack = True
                on_ok()
        dlg.connect("response", on_resp)
        dlg.present(self)

    def _error(self, text):
        dlg = Adw.AlertDialog(heading="Measurement", body=text)
        dlg.add_response("close", "Close")
        dlg.set_default_response("close")
        dlg.present(self)

    def _on_parent_close(self, *_):
        if self._limit_dialog is not None:
            self._limit_dialog.cancel(dismiss=True)
        if self._busy and self.session is not None:
            self._stop_asked = True
            try:
                self.session.cancel()
            except Exception:
                pass
            self._busy = False
        self.close()
        return False                     # the parent proceeds

    def _on_close(self, *_):
        if self._limit_dialog is not None:
            self._limit_dialog.cancel(dismiss=True)
        if self._busy:
            return True                  # a sweep is in the air
        for win, _a, _h in list(self._big.values()):
            win.close()                  # no orphaned pictures
        self._finish_fader_drags()
        self._commit_name()
        self.bands_spin.update()
        self._range_drag_end()
        pid = self.edit_pid
        self._settle_home(pid)           # where it ENDED up, if minted
        try:
            self._persist_mic()
        except Exception:
            pass
        fit = self._should_autofit(pid)
        bands = self.bands_spin.get_value_as_int()
        f_lo, f_hi = float(self.fit_lo), float(self.fit_hi)
        if getattr(self, "_parent_close_id", None) is not None:
            try:
                self.parent.disconnect(self._parent_close_id)
            except Exception:
                pass
            self._parent_close_id = None
        self.parent.set_sensitive(True)
        self._teardown()
        GLib.idle_add(self._parent_reload, pid)
        if fit:
            source = self.parent.store.get(pid)

            def start_fit():
                # Undo may already have changed the profile by this idle.
                if self.parent.store.profiles.get(pid) is source:
                    self.parent._start_profile_fit(
                        pid, bands, f_lo, f_hi,
                        initial=getattr(self, "_minted", None) == pid)
                return False

            GLib.idle_add(start_fit)
        return False

    def _teardown(self):
        for row in self._page["take_rows"]:
            row._canvas.cancel()
        self._decay_worker.shutdown(wait=False, cancel_futures=True)
        # Drop the shared actions before Main reopens the full history.
        self.insert_action_group("measure", None)
        if self._gain_unsub is not None:
            self._gain_unsub()
            self._gain_unsub = None
            try:
                self.memory.remember_input_faders(self._gain_set)
            except OSError as e:
                debug.log("saving input gains: %s" % e)
        if getattr(self, "_pw_unsub", None) is not None:
            self._pw_unsub()
            self._pw_unsub = None
        if self.session is not None and self._entered:
            try:
                self.session.__exit__(None, None, None)
            except Exception:
                pass
            self._entered = False
