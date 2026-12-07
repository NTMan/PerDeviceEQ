#!/usr/bin/env python3
"""Walk a LIVE widget tree and run the mechanical HIG floor.

The rules live in perdeviceeq.hig and run on plain dicts; this
tool is the thin GTK side: describe() maps a realized widget
tree into that shape, main() builds what it can of the app and
lints it. The snapshots present nothing; each window IS
presented for its H9 walk, after its snapshots, so a local run
flashes them briefly -- the price of a keyboard the tool can
press. It still runs on your session display as-is:

    python3 tools/hig_audit.py --peq-view

Headless CI has no session; there, and only there, wrap it:

    xvfb-run -a python3 tools/hig_audit.py --peq-view

--peq-view audits the band card (PeqView) standalone -- the
surface that minted rules H2 and H3 in the field. --window
builds the REAL windows inside an application cycle and audits
both trees: the main window header to band card, then the
Measure window opened through the same door the Edit button
uses (born-gone design means it needs no live sink), in both its
layouts; it needs
a PipeWire to talk to -- the live one on a workstation, or the
shims:

    PATH="$PWD/tests/shims:$PATH" \
        xvfb-run -a python3 tools/hig_audit.py --window

Nothing is asked: the audit application overrides activation,
skips the first-run dialog, shows a window only for its keyboard
walk and quits.

Exit code 1 on any finding; the findings name rule, path, and a
suggested replacement, because an audit that cannot propose a
fix is a complaint.
"""

import os
import sys
import time
import warnings

import numpy as np

# The walk phase presents the windows (live focus needs mapped
# widgets), and presenting wakes GSK's renderer; CI containers
# ship no libGLESv2 and the GL path aborts. The audit needs
# correctness, not frames -- default to cairo, overridable.
os.environ.setdefault("GSK_RENDERER", "cairo")

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk, Adw, Gio, GLib  # noqa: E402

sys.path.insert(0, ".")
from perdeviceeq import hig  # noqa: E402

_BARS = ("GtkHeaderBar", "AdwHeaderBar", "GtkActionBar",
         # the bench's second legal home for flat chrome: a
         # suffix inside a boxed row IS the row's own control
         "AdwActionRow", "AdwEntryRow", "AdwExpanderRow")

_ALIGN = {Gtk.Align.FILL: "fill", Gtk.Align.START: "start",
          Gtk.Align.CENTER: "center", Gtk.Align.END: "end"}

# Children the toolkit assembles are not the app's to answer
# for: the floor judges what WE placed. A sealed widget keeps
# its subtree to itself (a SpinButton's +/- chrome, a
# DropDown's innards, the window controls, the back button).
_SEALED = ("GtkSpinButton", "GtkDropDown", "GtkWindowControls",
           "AdwSheetControls", "AdwBackButton",
           # assembled from properties end to end, nothing in it
           # is placed by the app
           "AdwAboutDialog",
           # built by the toolkit from a GMenuModel: the section
           # boxes and item rows inside are GTK's, and no
           # application can set halign on a GtkMenuSectionBox.
           # It answered for nineteen of twenty-four findings in
           # one run, every one of them unfixable by us.
           "GtkPopoverMenu")


def _own_children(w, t):
    """The children the app placed. A MenuButton contributes
    only its popover, an AlertDialog only its extra child --
    that content is ours, the rest is assembled by the toolkit
    from properties and is the toolkit's to answer for."""
    if t in _SEALED:
        return []
    if isinstance(w, Gtk.MenuButton):
        return [c for c in _kids(w)
                if isinstance(c, Gtk.Popover)]
    if isinstance(w, Adw.AlertDialog):
        extra = w.get_extra_child()
        return [extra] if extra is not None else []
    return list(_kids(w))


def _walk(w):
    yield w
    for c in _kids(w):
        yield from _walk(c)


def _in_layout(win, name):
    """Findings over win with every AdwMultiLayoutView in it that
    has a layout called name showing it, and the layouts they
    showed put back. A window that was never presented has never
    met its breakpoints: it shows each view's first layout, and a
    snapshot judges that one alone."""
    views = [v for v in _walk(win)
             if _gtype(v) == "AdwMultiLayoutView"
             and v.get_layout_by_name(name) is not None]
    if not views:
        return []
    shown = [v.get_property("layout-name") for v in views]
    for v in views:
        v.set_property("layout-name", name)
    found, _ = audit_widget(win)
    for v, was in zip(views, shown):
        v.set_property("layout-name", was)
    return found


def _gtype(w):
    try:
        return type(w).__gtype__.name
    except Exception:
        return type(w).__name__


def _kids(w):
    c = w.get_first_child()
    while c is not None:
        yield c
        c = c.get_next_sibling()


def _button_face(w):
    """(label, icon_only) for a button, looking through custom
    icon+label children the way a reader's eye does."""
    label = None
    if hasattr(w, "get_label"):
        label = w.get_label()
    has_icon = False
    stack = list(_kids(w))
    while stack:
        c = stack.pop()
        t = _gtype(c)
        if t == "GtkImage":
            has_icon = True
        elif t == "GtkLabel" and not label:
            label = c.get_label()
        stack.extend(_kids(c))
    return label, (has_icon and not label)


def _sides(b, w):
    """A Gtk.Border in the margins' order: top, bottom, start, end.
    Gtk.Widget's own direction: a MenuButton's get_direction is
    where its popup opens."""
    if Gtk.Widget.get_direction(w) == Gtk.TextDirection.RTL:
        return [b.top, b.bottom, b.right, b.left]
    return [b.top, b.bottom, b.left, b.right]


def describe(w, in_bar=False, housed=False, scrolled=(False, False)):
    """The neutral tree perdeviceeq.hig lints: class, the props
    the rules read, children. Unknown stays absent -- the floor
    accuses only on evidence."""
    t = _gtype(w)
    css = list(w.get_css_classes())
    in_bar = (in_bar or t in _BARS or "card-header" in css
              or "toolbar" in css)
    # a card, a boxed list or a dialog houses prose at any depth
    # (H7): About's own Troubleshooting page sets its paragraph
    # loose in the page's column
    housed = (housed or "card" in css or "boxed-list" in css
              or isinstance(w, Adw.Dialog))
    # a popover or a dialog is a surface of its own: a scroller in
    # it does not sit in the page's scroller (H12)
    if isinstance(w, (Gtk.Popover, Adw.Dialog)):
        scrolled = (False, False)
    props = {"css": css,
             "in_bar": in_bar,
             "housed": housed,
             "tooltip": w.get_tooltip_text(),
             "halign": _ALIGN.get(w.get_halign()),
             "margins": [w.get_margin_top(),
                         w.get_margin_bottom(),
                         w.get_margin_start(),
                         w.get_margin_end()]}
    # the CSS box inside the margins: H11 reads a cell's start
    # through a toolbar's padding. StyleContext is deprecated since
    # GTK 4.10, and GTK 4 has no other public read of it.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        sc = w.get_style_context()
        props["padding"] = _sides(sc.get_padding(), w)
        props["border"] = _sides(sc.get_border(), w)
    if isinstance(w, Gtk.Box):
        props["spacing"] = w.get_spacing()
        props["vertical"] = (w.get_orientation()
                             == Gtk.Orientation.VERTICAL)
    if isinstance(w, Gtk.Label):
        props["xalign"] = w.get_xalign()
        # the text as it reads, without markup: H7 measures prose
        props["label"] = w.get_text()
    if isinstance(w, Adw.PreferencesRow):
        props["title"] = w.get_title()
        if hasattr(w, "get_subtitle"):
            props["subtitle"] = w.get_subtitle()
    if isinstance(w, Gtk.Button):
        label, icon_only = _button_face(w)
        props["label"] = label
        props["icon_only"] = icon_only
    elif isinstance(w, Gtk.MenuButton):
        # not a Gtk.Button subclass, but H4 judges it by face:
        # an icon-only menu opener needs a tooltip too
        label = w.get_label()
        props["label"] = label
        props["icon_only"] = bool(w.get_icon_name()) and not label
    if isinstance(w, Gtk.ScrolledWindow):
        # the axes it scrolls, and the axes a scroller around it in
        # the same surface already scrolls: H12 finds the double
        # scroll where both hold
        never = Gtk.PolicyType.NEVER
        own = [p != never for p in w.get_policy()]
        props["scrolls"] = own
        props["scrolled"] = list(scrolled)
        scrolled = (scrolled[0] or own[0], scrolled[1] or own[1])
    kids = []
    for c in _own_children(w, t):
        node = describe(c, in_bar, housed, scrolled)
        if isinstance(w, Gtk.Grid):
            # a cell's place: H11 lines up the cells of a column
            node["props"]["cell"] = list(w.query_child(c))
        kids.append(node)
    if isinstance(w, Gtk.Grid):
        props["grid"] = True
    return {"class": t, "props": props, "children": kids}


class _FixtureRec:
    """A take record with every field the row builder reads.
    The curves are numpy arrays because the REAL records carry
    numpy arrays -- the summary broadcasts mag_db + shift, and
    the first field run proved a plain list is not the same
    animal. Still no audio: the fixture is data."""

    def __init__(self, i, snr, peak, noise, clipped):
        self.id = i
        self.output_channel = "AUX5" if i == 1 else "AUX6"
        self.snr_db = snr
        self.peak_dbfs = peak
        self.noise_dbfs = noise
        self.clipped = clipped
        self.repaired = 0
        self.wav_path = None
        self.created_utc = "2026-07-26T00:00:00"
        self.soft_vol = None
        self.freq_hz = np.geomspace(20.0, 20000.0, 64)
        self.mag_db = ((np.arange(64) % 16) - 8) * 0.3 + i


class _FixtureSession:
    """The architect's word: mocks, so the take rows exist
    before the floor. Three takes, three verdicts -- clean,
    flagged, clipped -- through the REAL row builder; a lint
    tool never plays a sweep."""

    def __init__(self):
        self._recs = [
            _FixtureRec(1, 41.0, -1.2, -55.0, 0),
            _FixtureRec(2, 5.0, -1.5, -40.0, 0),
            _FixtureRec(3, None, -0.1, None, 1),
        ]

    def takes_of(self, ch):
        # FL only -- the session keeps takes under the targets'
        # names: the partner stays empty, so the summary's ghost
        # path exits on its own first guard and the mock owes the
        # page nothing further
        return list(self._recs) if ch == "FL" else []

    def set_play_map(self, _pm, _device=None):
        # the tabs hand the session their pairing; a lint tool
        # aims nothing
        pass

    def average_and_spread(self, _ch):
        return None, None

    def comp_shift_db(self, _ch):
        return None

    def spread_db(self, _ch):
        return None

    def judged(self, ch):
        # the real verdict over the fixture's takes: the page asks
        # which ones count and which stand apart, as it asks the
        # session it draws in the field
        from perdeviceeq import measure_session as ms
        return ms.judge(self.takes_of(ch))


def _stop_name(w):
    """A short human handle for a focus stop: a row by its title,
    anything else by its tooltip or label.

    A row has neither of the other two, so every row of a window was
    "ActionRow()" -- and one field finding named a trap in the
    measurement window by exactly that, which is any row of it."""
    name = w.__class__.__name__
    tip = None
    if isinstance(w, Adw.PreferencesRow):
        tip = w.get_title()
    if not tip and hasattr(w, "get_tooltip_text"):
        tip = w.get_tooltip_text()
    if not tip and hasattr(w, "get_label"):
        try:
            tip = w.get_label()
        except Exception:
            tip = None
    return "%s(%s)" % (name, (tip or "")[:24])


def _lineage(w, depth=3):
    """ClassA/ClassB/Widget -- enough ancestry to find a
    nameless stop in the source."""
    parts = [w.__gtype__.name]
    p = w.get_parent()
    while p is not None and len(parts) < depth:
        parts.append(p.__gtype__.name)
        p = p.get_parent()
    return "/".join(reversed(parts))


def _stops(win):
    """The window's reachable focus stops. A candidate is an
    outermost focusable (no focusable ancestor), shown and taking
    input. The descent honors the same ownership seals as the
    snapshot -- the first live run flagged a toolkit-internal
    button the static walk would never have judged."""
    out = []

    def rec(w, under):
        t = w.__gtype__.name
        mine = (w is not win and w.get_focusable()
                and w.get_mapped() and w.get_sensitive())
        if mine and not under:
            out.append(w)
        for c in _own_children(w, t):
            rec(c, under or mine)

    rec(win, False)
    return out


def _stop_names(stops):
    names = ", ".join("%s [%s]" % (_stop_name(w), _lineage(w))
                      for w in stops[:6])
    if len(stops) > 6:
        names += ", ..."
    return names


def _coverage(win, visited):
    """Reachable focus stops the walk never met; a stop counts as
    visited when focus landed on it or anywhere inside it."""
    missing = [w for w in _stops(win)
               if not any(v is w or v.is_ancestor(w) for v in visited)]
    if not missing:
        return []
    names = _stop_names(missing)
    return [{
        "rule": "H9",
        "path": "%s (keyboard walk)" % win.__class__.__name__,
        "msg": "the walk wraps but skips %d reachable "
               "stop%s: %s"
               % (len(missing),
                  "" if len(missing) == 1 else "s", names),
        "fix": "re-aim the forward neighbor to include them, "
               "or check what pulls focus past the group"}]


def _walk_when_ready(win, dialogs, then, cap_s=3.0):
    """Close the dialogs opened for the snapshots, and call then()
    once the window can be walked -- or after cap_s, when _unwalkable
    says why it cannot.

    THEIR WINDOW MUST BE SHOWN BY NOW. In libadwaita 1.5
    Adw.Dialog.force_close() leaves a dialog open for good if its
    window has not painted twice since it was shown (about 27 ms
    here), and this closes them at the first idle after present() --
    on 1.5 too early in two runs of six, which left the main window's
    doors in it, and the walk says so. That libadwaita is older than
    the app needs, and a newer one does not leave a dialog behind. A
    closed dialog leaves the tree when its closing animation ends --
    217 ms on 1.5 -- and until then its rows and buttons are still
    shown and focusable. And the window has to be the active one,
    which it may not be at once, or again after a hand switched to
    another."""
    for d in dialogs:
        if d is not None:
            d.force_close()
    end = time.monotonic() + cap_s

    def poll():
        if _unwalkable(win) is None or time.monotonic() > end:
            then()
            return False
        return True
    GLib.timeout_add(20, poll)


_FIX_SETUP = "walk the window shown, taking input and with no dialog open"


def _unwalkable(win):
    """(why, fix) when the window cannot be walked right now, or None.

    Each of these made the walk judge nothing, or the wrong thing: the
    main window takes no input while the measurement window lives (it
    makes its parent insensitive), and a dialog still in the window
    owns its focus or adds its own stops.

    AND A WINDOW THAT IS NOT ACTIVE. GtkListBoxRow takes Tab to mean
    "focus me" unless it has-focus (gtk_list_box_row_focus, GTK
    4.14), and a row in a window that is not the active one never has
    it, so there Tab focuses the first row of a list again and again.
    His Alt-Tab to the browser during a run reported exactly that: a
    cycle of one stop on the measurement mic's row."""
    if not win.get_mapped():
        return "the window is not shown", _FIX_SETUP
    if not win.is_active():
        return ("another window has the keyboard",
                "run it again and do not switch to another window "
                "until it ends")
    if not win.get_sensitive():
        return "the window takes no input", _FIX_SETUP
    left = next((w for w in _walk(win)
                 if isinstance(w, Adw.Dialog) and w.get_mapped()), None)
    if left is not None:
        return "%s is still in it" % left.__class__.__name__, _FIX_SETUP
    return None


def _tab_walk(win, limit=400):
    """H9, the dynamic half of the floor: the Tab walk must
    round the room. The audit presses Tab itself, records the
    stops, and whistles when the walk repeats a stop without
    ever returning to the first -- a trapped subset, the loop
    class the field caught (play -> auto-level). A full wrap
    (back to stop one) is the healthy shape; a walk that never
    repeats within the limit is a finding too.

    A WALK THAT NEVER TOOK A STEP IS NOT A CLEAN ONE. It was
    counted as one, and both windows were walked in a state where
    Tab moves nowhere, so H9 judged nothing in either of them --
    and passed. A window that cannot be walked says why; a window
    whose stops Tab does not reach is a finding."""
    path = "%s (keyboard walk)" % win.__class__.__name__
    held = _unwalkable(win)
    if held is not None:
        return [{"rule": "fixture", "path": path,
                 "msg": "not checked -- %s" % held[0],
                 "fix": held[1]}]
    win.set_focus(None)
    seen = []
    index = {}
    for _ in range(limit):
        moved = win.child_focus(Gtk.DirectionType.TAB_FORWARD)
        f = win.get_focus()
        if not moved or f is None:
            stops = [] if seen else _stops(win)
            if not stops:
                return []      # walked out cleanly, or nothing to walk
            return [{"rule": "H9", "path": path,
                     "msg": "Tab reaches none of the %d reachable "
                            "stop%s: %s"
                            % (len(stops),
                               "" if len(stops) == 1 else "s",
                               _stop_names(stops)),
                     "fix": "check what keeps focus out of the "
                            "window"}]
        key = id(f)
        if key in index:
            if index[key] == 0:
                # full wrap -- now prove it ROUNDED the room:
                # every reachable stop must have been visited
                # (the field's second lesson: a wrap that skips
                # the takes list is round and still wrong)
                return _coverage(win, seen)
            cycle = seen[index[key]:]
            names = " -> ".join(_stop_name(w)
                                for w in cycle[:6])
            if len(cycle) > 6:
                names += " ..."
            return [{
                "rule": "H9",
                "path": "%s (keyboard walk)"
                        % win.__class__.__name__,
                "msg": "Tab traps in a cycle of %d stops "
                       "away from the walk's start: %s"
                       % (len(cycle), names),
                "fix": "give the trapping container focus "
                       "neighbors (focus.set_focus_neighbors) "
                       "or drop the custom jump"}]
        index[key] = len(seen)
        seen.append(f)
    return [{
        "rule": "H9",
        "path": "%s (keyboard walk)" % win.__class__.__name__,
        "msg": "Tab walk did not settle in %d steps" % limit,
        "fix": "the focus graph never repeats or exits; check "
               "dynamic focus handlers"}]


def audit_widget(root):
    """(findings, lines) for a realized widget."""
    findings = hig.lint(describe(root))
    return findings, hig.report(findings)


def _peq_view():
    from perdeviceeq.peq_view import PeqView
    return PeqView(lambda *a, **k: None,
                   on_import_file=lambda: None,
                   on_balance=lambda db: None)


def _window_audit():
    """Build the real EqWindow inside an application cycle and
    audit it. NON_UNIQUE keeps the audit local even when the
    real app is running on the same session -- without it the
    second instance remote-activates the first and this
    function would audit nothing."""
    from perdeviceeq import gui as G
    out = {}

    from perdeviceeq.measure_window import MeasureWindow

    class AuditApp(G.EqApplication):
        def do_activate(self):
            self.win = G.EqWindow(self)

            def grab_measure():
                # the take rows join the judged tree: a
                # fixture session mounted before the snapshot,
                # rows born through the real builder -- for a
                # target, which the rows belong to. The window is
                # born on the audit's node, which names no side,
                # and since a profile's targets come from the
                # profile or the card (b14b773) its page said "No
                # target", built no row and never asked the
                # fixture: three months of rows nobody judged
                self.mwin.ch_keys = ["FL"]
                self.mwin.n_ch = 1
                self.mwin.session = _FixtureSession()
                self.mwin._selected_ch = 0
                self.mwin._rebuild_page()
                # the cal-history door: a hand-built dialog,
                # mounted into THIS window's host; on the
                # audit's empty canvas it shows its honest
                # empty list, which is a UI state too
                self._cal_door = self.mwin._open_cal_manager()
                f2, _ = audit_widget(self.mwin)
                if not self.mwin._page["take_rows"]:
                    # the page went blank once and nobody noticed:
                    # an audit that judged no row says so
                    f2.append({
                        "rule": "fixture", "path": "MeasureWindow",
                        "msg": "the take rows were not built, so "
                               "none was judged",
                        "fix": "give the measurement window a target "
                               "before its page is rebuilt"})
                # and in its wide layout, which only a window wide
                # enough shows, and this one is not presented
                f2 += _in_layout(self.mwin, "wide")
                f1, _ = out["result"]
                seen = set()
                fs = []
                for f in f1 + f2:
                    key = (f.get("rule"), f.get("path"),
                           f.get("msg"))
                    if key in seen:
                        continue
                    seen.add(key)
                    fs.append(f)
                out["result"] = (fs, None)
                # its walk, the same way round as the main window's:
                # shown first, its door closed after
                self.mwin.present()
                GLib.idle_add(walk_measure)
                return False

            def walk_measure():
                _walk_when_ready(self.mwin, [self._cal_door],
                                 walk_measure_now)
                return False

            def walk_measure_now():
                fs, _ = out["result"]
                fs = list(fs) + _tab_walk(self.mwin)
                out["result"] = (fs, hig.report(fs))
                self.quit()

            def walk_main():
                _walk_when_ready(self.win, self._dlgs, walk_main_now)
                return False

            def walk_main_now():
                fs, ls = out["result"]
                out["result"] = (fs + _tab_walk(self.win), ls)
                # the second door: the Measure window births on
                # any node (born-gone), unpresented, unresolved
                node = getattr(self.win, "node", "") or "audit"
                # Edit mode: the cal-manager door guards on an
                # edited profile, and Edit builds strictly more
                pid = getattr(self.win, "current_pid", None)
                self.mwin = MeasureWindow(self.win, node, node,
                                          edit_pid=pid)
                GLib.idle_add(grab_measure)

            def grab():
                # the third door first: the command dialog (the
                # restart-WirePlumber window) mounts into this
                # window's AdwDialogHost, so one snapshot holds
                # the window and the dialog together
                self._dlgs = []
                self._dlgs.append(self.win._command_dialog(
                    "System integration",
                    "The hook is installed. Restart WirePlumber "
                    "to load it.",
                    "systemctl --user restart wireplumber"))
                # the fourth door: About (sealed type -- the
                # walk proves it builds and mounts)
                self._dlgs.append(self.win._on_about())
                # the fifth: the export wizard, targets page
                # plus EVERY target's preview page pushed --
                # NavigationView keeps the whole stack in the
                # tree, one snapshot judges them all; on the
                # audit's empty body the statuses speak their
                # honest refusals, which are UI states too
                from perdeviceeq.export_wizard import (
                    ExportDialog)
                from perdeviceeq import export_peq as xp
                xdlg = ExportDialog(self.win)
                xdlg.present(self.win)
                self._dlgs.append(xdlg)
                for t in xp.load_targets():
                    xdlg._on_target(None, t)
                f1, l1 = audit_widget(self.win)
                # the same window in its second costume: a wider
                # output populates more tabs and more per-channel
                # band cards -- strictly more widgets; the merge
                # dedups what both snapshots share
                try:
                    self.win.ch_keys = ["FL", "FR", "FC", "LFE"]
                    self.win._build_channel_bar()
                except Exception:
                    pass
                f2, l2 = audit_widget(self.win)
                out["result"] = (f1 + f2, l1 + l2)
                # THE WALK OF THIS WINDOW COMES NOW, before the
                # measurement window is born: that window takes its
                # parent's input for as long as it lives, and Tab in
                # a window that takes no input goes nowhere -- which
                # is how this walk always went until now. And the
                # window is SHOWN before its doors close: on
                # libadwaita 1.5 a dialog closed in a window that was
                # never shown stays in it, and Tab goes into the
                # dialog or nowhere (_walk_when_ready).
                self.win.present()
                GLib.idle_add(walk_main)
                return False
            GLib.idle_add(grab)

    app = AuditApp()
    app.set_flags(Gio.ApplicationFlags.NON_UNIQUE)
    app.run([])
    if "result" not in out:
        raise SystemExit("hig_audit: the activation cycle never "
                         "reached the audit")
    return out["result"]


def main(argv):
    if not Gtk.init_check():
        print("hig_audit: no display available -- run inside "
              "your session (nothing is shown), or under "
              "xvfb-run in headless CI", file=sys.stderr)
        return 2
    Adw.init()
    if "--peq-view" in argv:
        root = _peq_view()
        win = Gtk.Window()
        win.set_child(root)
        findings, lines = audit_widget(root)
    elif "--window" in argv:
        findings, lines = _window_audit()
    else:
        print(__doc__)
        return 2
    for ln in lines:
        print(ln)
    print("hig_audit: %d finding%s"
          % (len(findings), "" if len(findings) == 1 else "s"))
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
