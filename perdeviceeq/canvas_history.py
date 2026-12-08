"""Reversible edits to a measurement canvas. Keep just the affected
record and its dependencies. No audio buffers or copies of other takes.
"""
from dataclasses import dataclass

from . import level_run
from .profiles import ProfileEdit, editor_body


@dataclass(frozen=True)
class TakeEdit:
    pid: str
    take: dict
    index: int
    position: int
    recorded: bool
    record: object
    metadata: ProfileEdit
    session: dict
    calibration: dict
    grid: dict
    empty_keys: set

    @classmethod
    def between(cls, old, new, cid, record, recorded):
        # The same operation in opposite directions. A deletion can
        # prune a sitting, a recording can introduce a calibration.
        full, bare = (new, old) if recorded else (old, new)
        m = full["measurement"]
        other = bare.get("measurement") or {}
        takes = m["takes"]
        i = next(i for i, t in enumerate(takes) if t["id"] == cid)
        take = takes[i]
        pos = sum(t["channel"] == take["channel"] for t in takes[:i])
        sid, sha = take.get("session"), take.get("cal_sha")
        session = (m.get("sessions") or {}).get(sid)
        cal = (m.get("cal_library") or {}).get(sha)
        fields = [k for k in ("device", "provenance") if old.get(k) != new.get(k)]
        return cls(old["id"], take, i, pos, recorded, record,
                   ProfileEdit.between(old, new, fields),
                   session if sid not in (other.get("sessions") or {}) else None,
                   cal if sha not in (other.get("cal_library") or {}) else None,
                   m.get("grid") if "grid" not in other else None,
                   m.keys() - other.keys())

    def apply(self, profile, redo):
        body = self.metadata.apply(profile, redo)
        m = dict(body.get("measurement") or {})
        takes = list(m.get("takes") or [])
        add = redo == self.recorded
        if add:
            takes.insert(self.index, self.take)
            if self.grid:
                m.setdefault("grid", self.grid)
            for key in ("sessions", "cal_library"):
                if key in self.empty_keys:
                    m.setdefault(key, {})
        else:
            takes = [t for t in takes if t["id"] != self.take["id"]]
        m["takes"] = takes
        for key, field, entry in (("sessions", "session", self.session),
                                  ("cal_library", "cal_sha", self.calibration)):
            if entry is None:
                continue
            ident = self.take[field]
            table = dict(m.get(key) or {})
            if add:
                table[ident] = entry
            elif not any(t.get(field) == ident for t in takes):
                table.pop(ident, None)
            m[key] = table
        if not add:
            for key in self.empty_keys:
                if not m.get(key) or (key == "grid" and not takes and not body.get("passport")):
                    m.pop(key, None)
        body["measurement"] = m
        return body


@dataclass(frozen=True)
class LevelMapEdit:
    pid: str
    key: str
    before: dict
    after: dict
    grid: dict = None
    level: object = None
    previous_search: dict = None
    search: dict = None
    legacy: tuple = ()

    @classmethod
    def delete(cls, profile, key):
        # A modern passport can mask an older copy of this map.
        # Removing only the passport would bring the old map back.
        m = profile.get("measurement") or {}
        legacy = []
        for sid, block in (m.get("sessions") or {}).items():
            hr = block.get("headroom")
            if isinstance(hr, dict):
                if key in hr:
                    legacy.append((sid, "headroom", hr[key]))
            elif sid == level_run.PASSPORT_LEGACY_SID and key in block:
                legacy.append((sid, None, block[key]))
        return cls(profile["id"], key, level_run.passport_of(profile).get(key),
                   None, legacy=tuple(legacy))

    def apply(self, profile, redo):
        book = dict(profile.get(level_run.PASSPORT) or {})
        entry = self.after if redo else self.before
        if entry is None:
            book.pop(self.key, None)
        else:
            book[self.key] = entry
        m = dict(profile.get("measurement") or {})
        if self.grid:
            if redo:
                m["grid"] = self.grid
            elif not book and not m.get("takes"):
                m.pop("grid", None)
        if self.legacy:
            sessions = m["sessions"] = dict(m["sessions"])
            for sid, field, rungs in self.legacy:
                block = sessions[sid] = dict(sessions[sid])
                if field:
                    block[field] = dict(block[field])
                    block = block[field]
                if redo:
                    block.pop(self.key, None)
                else:
                    block[self.key] = rungs
        return dict(profile, measurement=m, passport=book)


@dataclass(frozen=True)
class TargetDeletion(ProfileEdit):
    """One destructive edit, including the measurements behind the tab.

    Keep positions in the interleaved take list and only the sittings
    losing their last take. Calibration points belong to the library.
    """
    takes: tuple = ()
    sessions: tuple = ()
    level_map: LevelMapEdit = None
    records: tuple = ()

    @classmethod
    def prepare(cls, profile, keys, key, records=()):
        channels = dict(profile.get("channels") or {})
        channels.pop(key, None)
        remaining = [k for k in keys if k != key]
        # Removing a correction is a hand edit. In particular, closing
        # Measure must not silently refit the remaining channels.
        body = editor_body(dict(profile, ch_keys=remaining, channels=channels),
                           profile, complete=True)
        edit = ProfileEdit.between(profile, body, ("ch_keys", "fit"), key)
        level_map = LevelMapEdit.delete(profile, key)
        canvas = level_map.apply(profile, True)["measurement"]
        takes = canvas.get("takes") or []
        removed = tuple((i, t) for i, t in enumerate(takes) if t.get("channel") == key)
        emptied = ({t.get("session") for _, t in removed} -
                   {t.get("session") for t in takes if t.get("channel") != key})
        sessions = tuple((sid, s) for sid, s in (canvas.get("sessions") or {}).items()
                         if sid in emptied and not s.get("headroom"))
        return cls(edit.pid, edit.before, edit.after, key, removed, sessions,
                   level_map, records)

    def apply(self, profile, redo):
        body = super().apply(profile, redo)
        # Strip old map copies before dropping sessions, and put the
        # sessions back before restoring their maps.
        if redo:
            body = self.level_map.apply(body, True)
        canvas = dict(body.get("measurement") or {})
        if self.takes:
            takes = list(canvas.get("takes") or [])
            if redo:
                takes = [t for t in takes if t.get("channel") != self.target]
            else:
                for index, take in self.takes:
                    takes.insert(index, take)
            canvas["takes"] = takes
        if self.sessions:
            sessions = canvas["sessions"] = dict(canvas.get("sessions") or {})
            for sid, session in self.sessions:
                if redo:
                    sessions.pop(sid, None)
                else:
                    sessions[sid] = session
        body["measurement"] = canvas
        return body if redo else self.level_map.apply(body, False)

    def still_matches(self, profile):
        """Redo only covers the data named in the original confirmation."""
        current = profile.get("measurement") or {}
        takes = [t for t in current.get("takes") or [] if t.get("channel") == self.target]
        return ((profile.get("channels") or {}).get(self.target) == self.before["channels"]
                and takes == [t for _, t in self.takes]
                and LevelMapEdit.delete(profile, self.target) == self.level_map)

    def description(self, name, builtin=False):
        slot = self.before["channels"] or {}
        losses = []
        bands = len(slot.get("bands") or [])
        if bands:
            losses.append("1 filter" if bands == 1 else "%d filters" % bands)
        if slot.get("balance"):
            losses.append("a balance adjustment (%+.2f\u00a0dB)" % slot["balance"])
        count = len(self.takes)
        if count:
            losses.append("1 take" if count == 1 else "%d takes" % count)
        if self.level_map.before or self.level_map.legacy:
            losses.append("the level map")
        items = ", ".join(losses[:-1]) + " and " + losses[-1] if len(losses) > 1 else losses[0]
        if builtin:
            lines = ["A custom copy of “%s” will be created without %s. "
                     "The original will stay unchanged." % (name, items)]
        else:
            lines = ["This will delete %s from “%s”." % (items, name)]
        remaining = self.after["ch_keys"]
        if len(remaining) == 1:
            lines.append("The %s correction will apply to all assigned outputs." % remaining[0])
        elif not remaining:
            lines.append("The profile will have no targets left.")
        lines.append("You can undo this deletion.")
        return "\n\n".join(lines)
