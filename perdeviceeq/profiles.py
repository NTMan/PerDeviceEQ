# -*- coding: utf-8 -*-
"""Profile store: load reusable EQ profiles (system read-only + user
read-write), the built-in Clean profile, and the node.name -> profile bindings.

Schema v3 = the v2 playback body (one shared preamp, per-channel bands)
plus four OPTIONAL dict blocks the store carries verbatim: `provenance`
(where the profile came from), `device` (what it corrects), `fit` (how
the bands were derived and from which takes) and `measurement` (the
canvas: the single rig with its per-capture-channel cal points, the
sessions, and the per-take uncalibrated magnitudes on the profile's
log grid). A profile without `measurement` is an import or a hand-made
one. The blocks' shape is owned by their producers; the store only
guarantees a save/load round-trip never strips them.

No GTK. Filesystem + JSON only.
"""

from dataclasses import dataclass
import hashlib
import os, sys, json, uuid

from .config import (SYS_PROFILE_DIRS, USER_PROFILES_DIR, BINDINGS_FILE,
                     BYPASS_KEY, BYPASS_ON, CONFIG_DIR, CLEAN_ID,
                     LISTENER_KEY, SCHEMA_VERSION, STRIP, V3_BLOCKS,
                     load_ui_state, read_state)
from .eq import (TARGETS, correction_graph, device_value, gain_graph,
                 has_correction, listener_value, output_positions,
                 playback_slots, preamp_db, resolve_slots, taste_graph)
from .preferences import PreferenceLayers


def _new_id():
    return uuid.uuid4().hex[:12]


def _clean_profile():
    return {"id": CLEAN_ID, "name": "Clean (no EQ)",
            "version": SCHEMA_VERSION, "preamp": 0.0, "ch_keys": [],
            "channels": {}, "builtin": True, "path": None}


PLAYBACK_KEYS = ("preamp", "ch_keys", "channels")
SHAPE_KEYS = ("ch_keys", "channels")


def _channel_is_earned(key, block, out, stored):
    """True when a stored channel is worth carrying past a save: it holds
    bands or a balance, or a take in either body measured it. Provenance,
    not presence."""
    if (block or {}).get("bands") or (block or {}).get("balance"):
        return True
    for body in (out, stored):
        for t in (((body or {}).get("measurement") or {}).get("takes") or []):
            if (t or {}).get("channel") == key:
                return True
    return False


def playback_sha256(p):
    """sha256 over the canonical playback body, with the preamp
    PINNED to 0.0 in the hash: preamp is gain staging -- the
    Safe/Session headroom the app derives and the user rides -- not
    the shape the fit produced, so riding it must never read as
    editing the fit. Every fit ever stamped had preamp exactly 0.0,
    which keeps all stored output_sha256 values valid. The fit
    stamps its output with this, so `edited` is derived instead of
    sticky: change a band and it appears, undo back to the fitted
    shape and it clears."""
    body = {k: p.get(k) for k in PLAYBACK_KEYS}
    body["preamp"] = 0.0
    ck = body.get("ch_keys")
    if isinstance(ck, list):
        # channel-list ORDER is presentation, not playback:
        # every channel gets its own chain and the seating
        # order changes no audible bit. A measurement can mint
        # the fit with FR first while the editor always seats
        # FL first, so hashing the order made `edited` stick
        # forever after the first editor save -- the
        # architect's field bisector (his own post-undo
        # profile) convicted exactly this key.
        body["ch_keys"] = sorted(ck)
    # protection is staging, like preamp, not fit editing:
    # pinned out of the hash so riding the floor or the
    # ceiling never reads as editing the fit, and every
    # stored output_sha256 stays valid
    for k in ("floor_off", "floor_hz"):
        body.pop(k, None)
    blob = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def editor_body(body, stored, *, complete=False):
    """The editor rebuilds only the PLAYBACK body (it edits sound,
    not history). This reattaches the stored profile's v3 blocks so
    a debounced save can never strip a canvas, and keeps the fit's
    `edited` mark truthful. A fit carrying output_sha256 (the hash
    of the playback body it produced) gets the mark DERIVED: diverge
    and it appears, undo back to the exact fitted sound and it
    clears. A fit from before the output hash falls back to the
    sticky rule: any divergence sets the mark, only a re-fit clears
    it."""
    out = dict(body)
    # an editor-assembled body is a v3 body and says so: the
    # native package export packs it directly, and its schema
    # gate must not refuse the app's own working profile
    out.setdefault("version", SCHEMA_VERSION)
    for key in (*V3_BLOCKS, "fit_prefs"):
        block = (stored or {}).get(key)
        if isinstance(block, dict) and block and key not in out:
            out[key] = block
    # Partial bodies can omit channels with real work on them. Main
    # supplies the full target list, including empty targets. In that
    # case merging old channels would undo an explicit removal or
    # resurrect the first band after Undo on a blank user profile.
    if not complete:
        sch = (stored or {}).get("channels") or {}
        mine = out.get("channels") or {}
        keep = {k: v for k, v in sch.items()
                if k not in mine and _channel_is_earned(k, v, out, stored)}
        if keep:
            out["channels"] = {**keep, **mine}
            keys = list(out.get("ch_keys") or [])
            keys += [k for k in ((stored or {}).get("ch_keys")
                                 or sch.keys())
                     if k not in keys and k in out["channels"]]
            out["ch_keys"] = keys
    fit = out.get("fit")
    if isinstance(fit, dict):
        ref = fit.get("output_sha256")
        if ref:                     # derived: undo clears the mark
            ed = playback_sha256(out) != ref
            if bool(fit.get("edited")) != ed:
                out["fit"] = dict(fit, edited=ed)
        elif (isinstance(stored, dict) and not fit.get("edited")
                and any(out.get(k) != stored.get(k)
                        for k in SHAPE_KEYS)):
            out["fit"] = dict(fit, edited=True)   # pre-hash fits
    return out


@dataclass(frozen=True)
class ProfileEdit:
    """Only the fields owned by a Measure edit. Never snapshot the canvas.

    For a target edit keep the order and just that target's slot. A fit
    replaces the whole correction, including the parameters it consumed.
    """
    pid: str
    before: dict
    after: dict
    target: str = None

    @classmethod
    def between(cls, old, new, fields, target=None):
        def select(profile):
            values = {k: profile.get(k) for k in fields}
            if target:
                values["channels"] = (profile.get("channels") or {}).get(target)
            return values
        return cls(old["id"], select(old), select(new), target)

    def apply(self, profile, redo):
        values = self.after if redo else self.before
        body = dict(profile)
        for key, value in values.items():
            if self.target and key == "channels":
                channels = dict(profile.get(key) or {})
                if value is None:
                    channels.pop(self.target, None)
                else:
                    channels[self.target] = value
                body[key] = channels
            elif value is None:
                body.pop(key, None)
            else:
                body[key] = value
        return body


@dataclass(frozen=True)
class TakeCalibration:
    """Only the takes moved by one reassignment. The destination may
    already have takes of its own, including raw captures."""
    pid: str
    ids: frozenset
    before: str
    after: str

    def apply(self, profile, redo):
        src, dst = (self.before, self.after) if redo else (self.after, self.before)
        canvas = profile.get("measurement") or {}
        takes = list(canvas.get("takes") or [])
        for i, t in enumerate(takes):
            if t.get("id") in self.ids and t.get("cal_sha") == src:
                take = takes[i] = dict(t)
                if dst is None:
                    take.pop("cal_sha", None)
                else:
                    take["cal_sha"] = dst
        return dict(profile, measurement=dict(canvas, takes=takes))


@dataclass(frozen=True)
class RoutingChange:
    """One device gesture, including all the outputs moved together.

    `after` names exactly the affected outputs. A missing key in `before`
    means the speaker used its default. An explicit None means the user
    had cleared that assignment. Undo must preserve the distinction.
    """
    device: str
    outputs: tuple
    before: dict
    after: dict


class ProfileStore:
    """Loads profiles from system (read-only) + user dirs and the bindings map.
    A built-in Clean profile is always present. 'No binding == Clean'."""
    def __init__(self):
        self.profiles = {}
        self.bindings = {}
        self.reload()

    def reload(self):
        self.profiles = {}
        for d in SYS_PROFILE_DIRS:          # system first (read-only)
            self._load_dir(d, builtin=True)
        self._load_dir(USER_PROFILES_DIR, builtin=False)   # user can override
        # Default is linear and nobody's to change: no file stands in
        # for it, so a clean.json that the floor button once wrote
        # among the user's profiles is ignored
        self.profiles[CLEAN_ID] = _clean_profile()
        self.bindings = self._load_bindings()

    def _load_dir(self, d, builtin):
        if not os.path.isdir(d):
            return
        for fn in sorted(os.listdir(d)):
            if not fn.endswith(".json"):
                continue
            path = os.path.join(d, fn)
            p = read_state(path, None)
            if p is None:
                continue
            if not isinstance(p, dict):
                continue
            if p.get("version") == 7:
                print("per-device-eq: skipping %s (profile schema v7 "
                      "-- convert it once with tools/convert_v8.py)"
                      % path, file=sys.stderr)
                continue
            if p.get("version") != SCHEMA_VERSION:
                print("per-device-eq: skipping %s (profile schema "
                      "v%s -- deprecated; a take's confession, "
                      "harmonic or otherwise, is recorded while the "
                      "sweep plays and cannot be converted in, "
                      "re-measure with the current core)"
                      % (path, p.get("version", 1)), file=sys.stderr)
                continue
            pid = p.get("id") or os.path.splitext(fn)[0]
            p["id"] = pid
            p.setdefault("name", pid)
            p.setdefault("channels", {})
            p.setdefault("ch_keys", [])
            p["builtin"] = builtin
            p["path"] = path
            self.profiles[pid] = p          # user dir overrides system on id clash

    def get(self, pid):
        return self.profiles.get(pid) or self.profiles[CLEAN_ID]

    def has(self, pid):
        """Existence, honestly: get() falls back to CLEAN by design
        and must not be used as a liveness test."""
        return pid in self.profiles

    def ordered(self):
        def key(p):
            grp = 0 if p["id"] == CLEAN_ID else (1 if p["builtin"] else 2)
            return (grp, p["name"].lower())
        return sorted(self.profiles.values(), key=key)

    @staticmethod
    def _sane_slot(s):
        """A channel as the store keeps it: its bands, and its balance
        when it has one -- a 0 dB balance is no balance, and is not
        written, so a body hashes the same whichever way it got there
        (playback_sha256)."""
        out = {"bands": list((s or {}).get("bands") or [])}
        bal = round(float((s or {}).get("balance") or 0.0), 2)
        if bal:
            out["balance"] = bal
        return out

    @classmethod
    def _body(cls, p):
        body = {"id": p["id"], "name": p.get("name", p["id"]),
                "version": SCHEMA_VERSION,
                "ch_keys": list(p.get("ch_keys") or []),
                "channels": {k: cls._sane_slot(v)
                             for k, v in (p.get("channels") or {}).items()}}
        # speaker protection is a first-class citizen of the
        # schema: the QA field run caught save_user stripping
        # these -- handles snapped back on release and the
        # override never reached the wire
        if p.get("floor_off"):
            body["floor_off"] = True
        for key in ("floor_hz",):
            v = p.get(key)
            if v is not None:
                body[key] = float(v)
        prefs = p.get("fit_prefs")
        if isinstance(prefs, dict) and prefs:
            # the dial's parked word (refit.resolve_fit_params
            # spends it): a preference, not history -- carried,
            # never invented
            body["fit_prefs"] = dict(prefs)
        for key in V3_BLOCKS:            # carried verbatim, never made up
            block = p.get(key)
            if isinstance(block, dict) and block:
                body[key] = block
        return body

    def save_user(self, prof):
        """Write/overwrite a user profile (.json named by id). Returns the id."""
        os.makedirs(USER_PROFILES_DIR, exist_ok=True)
        pid = prof.get("id") or _new_id()
        body = self._body({**prof, "id": pid})
        path = os.path.join(USER_PROFILES_DIR, "%s.json" % pid)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(body, f, indent=2, ensure_ascii=False)
        os.replace(tmp, path)
        rec = dict(body); rec["builtin"] = False; rec["path"] = path
        self.profiles[pid] = rec
        return pid

    def delete_user(self, pid):
        """Delete a user profile. Every device bound to it falls back
        to no profile, and the devices are returned: the store does not
        publish, so whoever deletes must tell the hook, or the hook
        keeps the deleted profile's graph under their keys."""
        p = self.profiles.get(pid)
        if not p or p.get("builtin") or not p.get("path"):
            return []
        try:
            os.remove(p["path"])
        except OSError:
            pass
        self.profiles.pop(pid, None)
        dropped = [n for n, i in self.bindings.items() if i == pid]
        for node in dropped:
            self.bindings.pop(node, None)
        self.save_bindings()
        return dropped

    # ---- bindings ----
    def _load_bindings(self):
        """bindings.json holds ONE shape: a record per node, always.

        A node remembers more than which profile it wears. It remembers
        WHICH CHANNEL OF THE PROFILE FEEDS WHICH OF ITS OWN -- the sink
        owns the route, the profile owns the earphone, and the
        correspondence between them belongs to neither -- and which of
        those the hand chose rather than the app guessed. So: `profile`
        (an id or null), `map` (sink channel -> profile channel or null,
        in sink order), `pinned` (the same, for the hand's own choices).

        NULL IN `map` MEANS NOTHING FEEDS THAT SINK CHANNEL -- either the
        profile has no channel left for it (a ten-channel card wearing a
        stereo profile) or there is no profile at all. The KEYS are the
        sink's own channels, so a map of nothing but nulls is not an
        empty map: it is the record of how wide the node is, which is
        what the hook reads at login. Null in `pinned` is the opposite,
        a hand saying feed this from nothing -- see pin_channel: the two
        look identical in the map, and treating the resolver's null as
        deliberate would make it permanent.

        A bare profile id was the shape before maps existed. It is
        neither written nor read now: one file, one form, and no reader
        kept alive for a past nobody needs. A row in the old shape is
        named on stderr and dropped -- re-selecting the profile writes
        it back in one click, and losing a binding without a word is
        the one outcome not worth the tidiness.

        Read into three dicts: self.bindings is node -> profile id,
        self.maps and self.pins are node -> {sink channel: ...}.
        """
        binds, maps, pins = {}, {}, {}
        b = read_state(BINDINGS_FILE, {})
        if isinstance(b, dict):
            for node, v in b.items():
                if not isinstance(v, dict):
                    print("per-device-eq: bindings.json: %s is not a "
                          "record, not read" % node, file=sys.stderr)
                    continue
                pid = v.get("profile")
                if pid:
                    binds[node] = pid
                m = v.get("map")
                if isinstance(m, dict) and m:
                    maps[node] = {k: (x or None) for k, x in m.items()}
                q = v.get("pinned")
                if isinstance(q, dict) and q:
                    pins[node] = {k: (x or None) for k, x in q.items()}
        self.maps = maps
        self.pins = pins
        return binds

    def save_bindings(self):
        """Every node as a record, with all three keys present: an
        absent key and an empty one would be two ways to say the same
        nothing, and this file is read by hand.

        A node that remembers NOTHING is not written at all. An
        all-null map is not nothing -- it is the record of how wide
        the node is, which the hook reads at login when there is no
        sink to ask.
        """
        os.makedirs(CONFIG_DIR, exist_ok=True)
        maps = getattr(self, "maps", {}) or {}
        pins = getattr(self, "pins", {}) or {}
        nodes = list(self.bindings)
        for n in list(maps) + list(pins):
            if n not in nodes:
                nodes.append(n)
        out = {}
        for node in nodes:
            pid = self.bindings.get(node)
            m = maps.get(node) or {}
            q = pins.get(node) or {}
            if not pid and not m and not q:
                continue
            out[node] = {"profile": pid, "map": m, "pinned": q}
        tmp = BINDINGS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(out, f, indent=2, ensure_ascii=False)
        os.replace(tmp, BINDINGS_FILE)

    # ---- channel map: which profile channel feeds which sink channel ----
    def map_for(self, node):
        return dict(getattr(self, "maps", {}).get(node) or {})

    def set_map(self, node, m):
        """Cache the effective targets and the sink's output order."""
        if not node:
            return
        maps = getattr(self, "maps", None)
        if maps is None:
            maps = self.maps = {}
        if m:
            maps[node] = dict(m)
        else:
            maps.pop(node, None)
        self.save_bindings()

    def pins_for(self, node):
        return dict(getattr(self, "pins", {}).get(node) or {})

    def pin_channel(self, node, sink_ch, prof_ch):
        """A hand chose where this sink channel feeds from -- including the
        choice to feed it from nothing, which is why pins are kept apart
        from the effective map: a None that a person meant and a None that
        the resolver produced look identical in the map, and treating the
        second as deliberate makes it permanent."""
        if not node or not sink_ch:
            return
        pins = getattr(self, "pins", None)
        if pins is None:
            pins = self.pins = {}
        pins.setdefault(node, {})[sink_ch] = prof_ch or None
        self.save_bindings()

    def unpin_channel(self, node, sink_ch):
        pins = getattr(self, "pins", {}).get(node)
        if pins and sink_ch in pins:
            pins.pop(sink_ch)
            if not pins:
                self.pins.pop(node, None)
            self.save_bindings()

    def plan_routing(self, node, outputs, assignments):
        """Validate a whole gesture against the displayed device layout."""
        if not node or not assignments:
            return None
        pins = self.pins_for(node)
        positions = output_positions(outputs, pins)
        if any(ch not in positions or (pos is not None and pos not in TARGETS)
               for ch, pos in assignments.items()):
            return None
        after = {ch: pos for ch, pos in assignments.items()
                 if positions[ch] != pos}
        if not after:
            return None
        before = {ch: pins[ch] for ch in after if ch in pins}
        return RoutingChange(node, tuple(positions), before, after)

    def apply_routing(self, change, outputs, *, forward):
        """Merge just this gesture into today's pins and resolve the
        profile currently bound to the device. Save the pins and the
        effective map together, even when a single curve hides the move.
        """
        key = change.device
        pins = self.pins_for(key)
        for ch in change.after:
            pins.pop(ch, None)
        pins.update(change.after if forward else change.before)
        profile = self.get(self.binding_for(key))
        targets = profile.get("ch_keys") or list(profile.get("channels") or {})
        return self.reconcile_map(key, targets, outputs, pins=pins)

    def slots_for(self, node):
        """Rebuild playback from the stored output order and device pins.

        The login feed can run before the first live reconcile. Cached
        values may still reflect an earlier profile or guessed AUX order.
        """
        outputs = self.map_for(node)
        if not outputs:
            return None
        p = self.profiles.get(self.binding_for(node))
        if not p:
            return list(outputs.values())
        keys = p.get("ch_keys") or list(p.get("channels") or {})
        return playback_slots(keys, outputs, self.pins_for(node))

    def reconcile_map(self, node, prof_keys, sink_keys, *, pins=None):
        """Refresh the effective targets without changing assignments when
        the profile changes. Drop only pins for outputs the sink has lost.
        """
        sink = list(sink_keys or ())
        pinned = self.pins_for(node)
        if pins is None:
            pins = pinned
        keep = {ch: pins[ch] for ch in sink if ch in pins}
        out = dict(zip(sink, resolve_slots(prof_keys, sink, keep)))
        if keep != pinned:
            if keep:
                self.pins[node] = keep
            else:
                self.pins.pop(node, None)
        # A RECORD IS EARNED, NOT VISITED. The map is not a decision:
        # resolve_slots computes it from the profile's channels and the
        # sink's, and it is kept on disk for ONE reader -- the hook, at
        # login, with no sink to ask. A device with no profile gives
        # that reader nothing to apply (device_value answers None for a
        # Clean or unbound node before it ever looks at a map), so a
        # record holding only a map is residue of having opened the
        # window on that device. Merely selecting an output was enough
        # to mint one, and with a device now being a node AND a hole,
        # that is one more entry per hole ever visited.
        #
        # A PIN is a decision and earns the record by itself, including
        # under No EQ, where a hand can unpair a channel with no
        # profile in front of it at all.
        # DECIDED BY WHAT IS IN FRONT OF IT NOW, not by what has
        # already reached the store. A profile load reconciles BEFORE
        # it records the binding, and another path records it first,
        # so asking the store produced a map on one route and none on
        # the other for the same act. prof_keys is the profile being
        # mapped -- Clean and No EQ bring none.
        bound = self.bindings.get(node)
        if prof_keys or (bound and bound != CLEAN_ID) or keep:
            # Dict equality alone misses a change of port order.
            old = self.map_for(node)
            if out != old or list(out) != list(old) or keep != pinned:
                self.set_map(node, out)
        elif self.map_for(node) or keep != pinned:
            self.set_map(node, {})       # drops the record and saves
        return out

    def binding_for(self, node):
        return self.bindings.get(node)

    def set_binding(self, node, pid):
        if not node:
            return
        if pid is None or pid == CLEAN_ID:   # no binding == Clean
            self.bindings.pop(node, None)
        else:
            self.bindings[node] = pid
        self.save_bindings()

    def restore_bindings(self, pid, devices):
        """Restore bindings dropped by delete_user, including devices
        outside the editor. Use today's pins and output names when
        available. The saved names are a fallback for a cleared map."""
        if not devices or pid == CLEAN_ID or not self.has(pid):
            return
        p = self.get(pid)
        channels = p.get("ch_keys") or list(p.get("channels") or {})
        for key, outputs in devices.items():
            self.bindings[key] = pid
            outputs = list(self.map_for(key)) or outputs
            if outputs:
                self.reconcile_map(key, channels, outputs)
        self.save_bindings()

    @staticmethod
    def _listener():
        """The layers that belong to the listener rather than to a device:
        the active taste, and in Manual the preamp the user rides (None in
        Auto). Read from disk on every call, because the feed runs where
        no window is open to ask. Neither is a property of the earphone,
        so neither is written into a profile."""
        st = load_ui_state()
        manual = (None if bool(st.get("preamp_auto", True))
                  else float(st.get("preamp", 0.0) or 0.0))
        return PreferenceLayers().active_bands(), manual

    def _layers(self, listener):
        return listener if listener is not None else self._listener()

    def _correction(self, node, held=None):
        """(body, slots) of the device's own correction, or None when it
        has none: Clean, no binding, a profile that is gone, or one with
        nothing to play. `held` answers instead of the store for the keys
        it holds, None for no correction: the window's device in view,
        which may be ahead of the store by an edit not saved yet."""
        if held and node in held:
            c = held[node]
        else:
            pid = self.bindings.get(node)
            p = self.profiles.get(pid) if pid and pid != CLEAN_ID else None
            c = (p, self.slots_for(node)) if p else None
        return c if c is not None and has_correction(*c) else None

    def device_value(self, node, listener=None, held=None):
        """What the device's key carries (config.py has the contract): its
        correction with its preamp, or None when it has no correction of
        its own and follows the listener. The window asks this for the
        device in view and the feed for every device -- one answer,
        whoever writes it. `listener` is (taste, manual) when the caller
        holds them, else they are read from disk."""
        c = self._correction(node, held)
        if c is None:
            return None
        taste, manual = self._layers(listener)
        body, slots = c
        return device_value(
            correction_graph(body, slots),
            gain_graph(preamp_db(body, slots, taste, manual)))

    def listener_value(self, listener=None, held=None):
        """The listener record (config.LISTENER_KEY): the taste, and the
        preamp of every device. In Auto, a device with a correction of its
        own gets the preamp that clears that correction under the taste,
        and "*" clears the taste alone for the rest; in Manual "*" is the
        ride, for all of them."""
        taste, manual = self._layers(listener)
        gains = {"*": gain_graph(preamp_db({}, None, taste, manual))}
        if manual is None:
            keys = list(self.bindings)
            keys += [k for k in (held or {}) if k not in self.bindings]
            for node in keys:
                c = self._correction(node, held)
                if c is not None:
                    gains[node] = gain_graph(
                        preamp_db(c[0], c[1], taste, None))
        return listener_value(taste_graph(taste), gains)

    def wire_state(self, listener=None):
        """WHAT THE HOOK SHOULD BE HOLDING: {key: value}.

        Pure data -- no publishing here. Bypass and the listener record
        are always there, Bypass first, so that a device written while it
        is pressed is never heard with its correction on the way. A device
        bound to a profile with something to play gets its correction
        with its preamp; one bound to Clean, or whose profile plays
        nothing, gets None: it follows the listener. The store is the
        only thing that knows this, and the backend is the only thing
        that knows how to put it on the wire, so neither does the other's
        half.
        """
        listener = self._layers(listener)
        wire = {BYPASS_KEY: (BYPASS_ON if load_ui_state().get("bypass")
                             else STRIP),
                LISTENER_KEY: self.listener_value(listener)}
        for node in self.bindings:
            wire[node] = self.device_value(node, listener)
        return wire
