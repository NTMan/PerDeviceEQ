"""Read-only take selection in one expanded Measure window."""
from collections import Counter
import json
import math
import weakref

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

from . import measure_core as mc, measure_session as ms
from .picker import NodeMenu


def _token(pid, channel, cid):
    # A live take gets a different local number when the rig is reopened.
    # A copied profile can have all the same stored take IDs as its source.
    return json.dumps([pid, channel, cid])


def short_label(text, limit):
    if len(text) <= limit:
        return text
    left = limit // 2
    return text[:left] + "…" + text[left - limit + 1:]


def _external(measurement, take):
    """Read only the selected curve, on the grid of its own profile."""
    rec = ms.canvas_rec(take)
    rec.linear_ir = take.get("linear_ir")
    # Keep a readable impulse available even if the response grid is bad.
    rec.freq_hz = []
    try:
        g = measurement.get("grid") or {}
        lo, hi = float(g.get("f_lo", mc.GRID_F_LO)), float(g.get("f_hi", mc.GRID_F_HI))
        ppo = int(g.get("ppo", mc.GRID_PPO))
        if (0 < lo < hi and ppo > 0 and
                1 + round(math.log2(hi / lo) * ppo) == len(rec.mag_db)):
            rec.freq_hz = mc.log_grid(lo, hi, ppo)
    except (AttributeError, ValueError, TypeError, OverflowError):
        pass
    return rec


class Selector:
    """The first menu browses the open canvas. Compare can cross profiles."""

    def __init__(self, changed):
        self._changed = weakref.WeakMethod(changed)
        self.widget = Adw.WrapBox(child_spacing=12, line_spacing=6, hexpand=True)
        main = Gtk.MenuButton(tooltip_text="Select a take or mean response")
        other = Gtk.MenuButton()
        main.update_property([Gtk.AccessibleProperty.LABEL], ["Selected take"])
        other.update_property([Gtk.AccessibleProperty.LABEL], ["Compare with"])
        self.main = NodeMenu(main, self._select)
        self.compare = NodeMenu(other, self._select)
        self.widget.append(main)
        self.pair = Gtk.Box(spacing=6)
        self.pair.append(Gtk.Label(label="Compare"))
        self.pair.append(other)
        self.widget.append(self.pair)
        self.subject = None
        self.labels = ()
        self.second = self.sweep = None

    def _select(self, *_):
        callback = self._changed()
        if callback is not None:
            callback(self)

    def refresh(self, owner, initial=None):
        """Reconcile both selections by ID, before binding the new painters."""
        session, pid = owner.session, owner.edit_pid
        if session is None:
            return False
        local, choices, labels = {}, [], {}
        name = owner._profile_name()
        for ch in owner.ch_keys:
            records = session.takes_of(ch)
            if not records:
                continue
            if session.judged(ch)[0]:
                key = _token(pid, ch, None)
                local[key] = ("face", ch)
                choices.append(dict(name=key, desc=f"{ch} · Mean"))
            for n, rec in enumerate(records, 1):
                cid = owner._canvas_ids.get((ch, rec.id), rec.id)
                key = _token(pid, ch, cid)
                local[key] = ("take", ch, rec.id)
                desc = f"{ch} · Take {n}"
                labels[key] = f"{name} · {desc}"
                choices.append(dict(name=key, desc=desc))

        selected = self.main.core.node
        if initial is not None:
            selected = next((k for k, s in local.items() if s == initial), None)
        if selected not in local:
            return False
        self.subject = local[selected]
        self.main.select(selected)
        self.main.refresh(choices)
        self.labels = ()
        self.second = self.sweep = None
        take = self.subject[0] == "take"
        self.pair.set_visible(take)
        if not take:
            self.compare.select(None, "Off")
            return True

        # Use the live, unrounded records for this profile, including
        # uncommitted takes. Only inspect metadata for other profiles.
        entries = [c for c in choices if c["name"] in labels and c["name"] != selected]
        self.labels = (labels[selected],)
        partner = self.compare.core.node
        if partner in labels and partner != selected:
            _, ch, rid = local[partner]
            self.second = next(r for r in session.takes_of(ch) if r.id == rid)
            cid = owner._canvas_ids.get((ch, rid), rid)
            m = (owner.parent.store.get(pid) or {}).get("measurement") or {}
            other = next((t for t in m.get("takes", []) if t.get("id") == cid), {})
            self.sweep = _sweep(m, other)
        profiles = owner.parent.store.ordered()
        names = Counter(p["name"] for p in profiles)
        for profile in profiles:
            other_pid = profile["id"]
            if other_pid == pid:
                continue
            m = profile.get("measurement") or {}
            title = profile["name"] or other_pid
            if names[title] > 1 or title == name:
                title += f" ({other_pid})"
            counts = Counter()
            for item in m.get("takes") or ():
                ch, cid = item.get("channel"), item.get("id")
                if not ch or cid is None:
                    continue
                counts[ch] += 1
                key = _token(other_pid, ch, cid)
                desc = f"{ch} · Take {counts[ch]}"
                entries.append(dict(name=key, desc=f"{desc} · {short_label(title, 19)}",
                                    card=other_pid, card_desc=short_label(title, 40), port=desc))
                if key == partner:
                    self.second = _external(m, item)
                    self.sweep = _sweep(m, item)
                    labels[key] = f"{title} · {desc}"
        if self.second is None:
            self.compare.select(None, "Off")
        else:
            self.labels += (labels[partner],)
        self.compare.refresh([dict(name=None, desc="Off"), *entries])
        self.compare.btn.set_sensitive(bool(entries))
        self.compare.btn.set_tooltip_text(
            self.labels[1] if self.second else "Compare with another take or profile")
        return True


def _sweep(measurement, take):
    sessions = measurement.get("sessions") or {}
    return (sessions.get(take.get("session")) or {}).get("sweep")
