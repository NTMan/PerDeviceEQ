"""The audio-server seam: one authority manages all the audio
hardware the program touches.

Everything platform-dependent lives behind this class. The abstract
half owns BOTH stores and the whole moratorium logic, once,
platform-free:

  desired   what the program wants: a filter-graph string (or
            nothing) per device, a volume per device, stream mutes;
  observed  what the last snapshot of the server said: sinks,
            sources, the default sink.

Heirs implement only the verbs that touch a real server: push a
graph, push a volume, push stream mutes, pull a snapshot, open
capture and playback streams. Swap the heir and the program rides a
different audio server -- the PulseAudio-to-PipeWire migration is
living memory, and the next one should cost one module, not a
rewrite. Sibling heirs for other platforms make the program
cross-platform without touching anything above this line.

Windows subscribe here, and the heir's heartbeat -- one poll for
every window -- keeps the observed side in sync.

The moratorium (a measurement in progress):

  * moratorium_begin(sink, volume) names the measured device to the
    hook, which keeps every graph off it (config.MEASURE_KEY), mutes
    foreign streams, sets the measurement volume, and remembers the
    level and the mutes to restore;
  * while active, every set_volume from anywhere in the program is
    COALESCED into a pending map -- last write per device wins -- and
    no level touches the server. A graph goes out as ever: the hook
    keeps the measured device bare whatever it is told, and plays
    what it was told last once the name goes;
  * moratorium_end() restores mutes and volume, clears the name, then
    applies the pending levels in one pass, each step whatever became
    of the one before. A forced sweep stop ends it the same way, and so
    does a begin that fails once it has changed anything. One
    moratorium at a time; nesting is a programming error and raises.
  * one at a time across processes too: a moratorium holds the claim,
    a lock on config.MEASURE_LOCK_FILE, from before it reads anything
    until everything is back, and a begin whose claim another process
    holds is refused (RefusalError). The kernel gives a lock back when
    its process dies, kill -9 included, so a name with no claim behind
    it was left by a measurement that is gone: the program clears it
    when a snapshot shows it (_clear_abandoned). Nothing else such a
    measurement changed is put back -- a level, a mute is a value
    anyone may have set since, and the server does not say who.

The writer coalesces the rest, a graph always and a level outside a
measurement. publish_graph, clear_graph and set_volume record the
wish and return at once; one writer thread puts the newest wish of
each device on the server, one write at a time and a device no
sooner than WRITE_PACE_S after its last write of that kind, so the
last wish always lands last however fast they come. Graph values go
out in the order they were last wished, whatever their keys
(_next_turn). A whole wire state and the moratorium still write
before they return. flush() waits for the writer.

No GTK, no windows, no knowledge of who calls: the presence of a
measure window must never gate code anywhere else.
"""

import fcntl
import os
import signal
import sys
import threading
import time
import traceback
from abc import ABC, abstractmethod
from contextlib import nullcontext

from . import config, debug
from .config import MEASURE_KEY, STRIP


class RefusalError(RuntimeError):
    """Precondition not met; nothing was played, nothing was changed.

    Defined here, not in sweep_io, which imports it from here: the
    moratorium raises it too, for a claim another process holds, and
    sweep_io sits above this module."""


CLAIM_POLL_S = 0.01


def _claim(wait):
    """The measurement claim: an exclusive lock on
    config.MEASURE_LOCK_FILE. Returns the open file that holds it, or
    None when another holder kept it for `wait` seconds. Closing the
    file gives it back, and so does the end of the process."""
    path = config.MEASURE_LOCK_FILE
    os.makedirs(os.path.dirname(path), exist_ok=True)
    f = open(path, "a")
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return f
        except BlockingIOError:
            if time.monotonic() >= deadline:
                f.close()
                return None
            time.sleep(CLAIM_POLL_S)


def _route_sig(routes):
    """A card's ports as the population sees them: the flags that
    decide what a chooser offers, and nothing that moves on its own.
    """
    return tuple((r.get("index"), r.get("mine"), r.get("reachable"),
                  r.get("available"), r.get("active"))
                 for r in (routes or []))


class AudioBackend(ABC):
    """Process-wide authority over the audio server.

    Public verbs (the only door the rest of the program uses):

      publish_graph(device, value)   desire a filter graph
      clear_graph(device)            desire a clean device
      flush(timeout)                 wait until the wishes are out
      land(timeout)                  what an ending program owes
      set_volume(device, cubic)      desire a device volume
      moratorium_begin(sink, cubic)  measurement starts
      moratorium_end()               measurement over, replay pending
      refresh()                      pull one snapshot into observed
      subscribe(cb)                  observed-state change callbacks
      capture / monitor_capture / play   measurement streams

    Introspection: moratorium_active, pending_count, sinks, sources,
    default_sink.
    """

    def __init__(self):
        # the server: whoever holds it is the one write in progress
        self._lock = threading.Lock()
        # the stores below; held only for a moment, never across a
        # write, so a wish never waits for the server
        self._wish_lock = threading.Lock()
        self._idle = threading.Condition(self._wish_lock)
        # desired
        self._graphs = {}          # device -> value or None (clean)
        self._volumes = {}         # device -> cubic float
        self._dirty = {}           # (kind, device) whose newest wish is
                                   # not out; kind is "graph" or "volume"
        self._writing = False      # the writer thread is at work
        self._written = {}         # (kind, device) -> when its last
                                   # write ended
        # moratorium
        self._moratorium = None    # None or dict(sink=, restore=)
        self._pending = {}         # device -> level wished meanwhile
        # observed
        self.sinks = []
        self.sources = []
        self.default_sink = None
        self._subs = []
        self._input_subs = []

    # -- equalization state -------------------------------------------

    def _graph_key(self, sink):
        """The key a sink's filter graph is published under.

        The moratorium is handed a NODE, because volume, mute and the
        foreign streams belong to the node. The graph does not: it is
        published for the device the node is playing through, and the
        window and the hook both address it by that key. An heir whose
        devices are its nodes keeps this default."""
        return sink

    def _queue(self, device, cubic):
        self._pending[device] = cubic
        names = [f.name for f in
                 traceback.extract_stack(limit=7)][:-2]
        print("backend: queued volume for %s until the moratorium "
              "lifts (caller: %s)"
              % (device, " > ".join(names)),
              file=sys.stderr)

    def publish_graph(self, device, value):
        """Desire `value` on `device` and return at once: the writer
        puts it on the server (_wish). A measurement does not hold it
        back: the hook keeps the measured device bare, and plays the
        newest value it was told when the measurement ends."""
        self._wish("graph", device, value)

    def clear_graph(self, device):
        """Desire no correction of its own for `device`: it follows the
        listener then (config.LISTENER_KEY)."""
        self._wish("graph", device, None)

    def set_volume(self, device, cubic):
        """Desire a device volume (cubic, 0..1) and return at once,
        like a graph: the writer puts it on the server in its turn.
        During a measurement it is queued until the moratorium lifts.

        A fader used to pace its own writes and put each one on a
        thread of its own, around this door: in no order, so the last
        level to land need not have been the last the hand chose, and
        unseen by a measurement's moratorium."""
        self._wish("volume", device, cubic)

    # A DEVICE IS WRITTEN NO SOONER THAN THIS AFTER ITS LAST WRITE OF
    # THE SAME KIND ENDED. A graph write is a pw-metadata run, after
    # which the hook rewrites its state file and sets the graph on the
    # node again; a volume is a wpctl run; and a drag wishes one on
    # every move of the mouse. Merging what arrives during a write
    # bounds nothing when a write is short: on his machine (Nov 7) 73
    # graph writes went out in one second, so a write took 14 ms or
    # less, and a taste drag put up to 72 writes a second on the
    # device in view. 50 ms is the cap agreed with him, not a measured
    # threshold: at most 20 writes a second for one device, and he
    # does not feel the lag (Nov 8). The newest wish waits for its
    # turn, so what is heard can trail the hand by up to 50 ms and two
    # writes -- the one in flight when the hand stopped, and its own.
    WRITE_PACE_S = 0.05

    def _store(self, kind):
        return self._graphs if kind == "graph" else self._volumes

    def _wish(self, kind, device, value):
        """Record a wish; one writer thread delivers the wishes.

        A drag wishes on every move of the mouse. Written one per
        wish, each on a thread of its own carrying its own value, the
        writes waited on a lock that keeps no order, so the write that
        landed last need not have been the last wish. Now a wish only
        replaces the one still waiting for its device, and the writer
        takes one at a time, each in its turn (WRITE_PACE_S): the
        newest value every time, and the last wish lands last. A graph
        wish goes behind every graph wish made before it (_next_turn)."""
        with self._wish_lock:
            self._store(kind)[device] = value
            if self._moratorium is not None and kind == "volume":
                self._queue(device, value)
                return
            if kind == "graph":
                self._dirty.pop((kind, device), None)
            self._dirty[(kind, device)] = None
            if self._writing:
                return
            self._writing = True
        threading.Thread(target=self._write_wishes, daemon=True,
                         name="pde-writer").start()

    def _write_wishes(self):
        """The writer: the newest wish of each waiting device, one
        write at a time and a device only in its turn; of those whose
        turn has come, the one wished first. It sleeps, holding
        nothing, until the soonest turn, and stands down in the same
        moment it finds nothing waiting, so a wish made after that
        starts a new writer."""
        while True:
            with self._lock:
                with self._wish_lock:
                    if not self._dirty:
                        self._writing = False
                        self._idle.notify_all()
                        return
                    item, wait = self._next_turn()
                    if item is not None:
                        del self._dirty[item]
                        kind, device = item
                        value = self._store(kind)[device]
                if item is not None:
                    try:
                        if kind == "graph":
                            self._put_graph(device, value)
                        else:
                            self._put_volume(device, value)
                    except Exception:
                        traceback.print_exc()
                    continue
            time.sleep(wait)

    def _next_turn(self):
        """((kind, device), 0) for the first waiting wish whose turn
        has come, else (None, seconds until the soonest turn). Called
        with the stores held.

        GRAPH VALUES GO OUT IN THE ORDER THEY WERE LAST WISHED, whatever
        their keys: only the oldest graph wish may go, and a newer one
        waits for its turn. A device's preamp travels in two keys -- its
        own and the listener's (config.py, the contract) -- and the hook
        plays the one that arrives last, so the value made last must
        arrive last. Taken in any order, a device value made before a
        taste change could land after the listener record made with it
        and leave the device on the old taste's preamp, whose device
        waited for its turn. A level is another knob and waits for no
        graph."""
        now = time.monotonic()
        soonest = None
        graph = False
        for item in self._dirty:
            if item[0] == "graph":
                if graph:
                    continue
                graph = True
            ended = self._written.get(item)
            if ended is None or now - ended >= self.WRITE_PACE_S:
                return item, 0.0
            turn = ended + self.WRITE_PACE_S
            soonest = turn if soonest is None else min(soonest, turn)
        return None, soonest - now

    def _put_graph(self, device, value):
        """Every graph write, from every path, with the server held:
        a device's turn counts from the end of its last write,
        whoever made it.

        A write the server did not accept is said on stderr with its
        key, whoever made it, too. The writer dropped the answer and
        the window's pass over the other devices dropped the count,
        so such a write left nothing behind."""
        try:
            ok = self._push_graph(device, value)
        finally:
            with self._wish_lock:
                self._written[("graph", device)] = time.monotonic()
        if not ok:
            debug.log("the server did not accept the graph for %s"
                      % device)
        return ok

    def _put_volume(self, device, cubic):
        """Every volume write, from every path, with the server held:
        a turn counts from the end of the last write, as for a graph.
        A refusal raises, as _push_volume does."""
        try:
            self._push_volume(device, cubic)
        finally:
            with self._wish_lock:
                self._written[("volume", device)] = time.monotonic()

    def flush(self, timeout=None):
        """Wait until every graph and volume wished so far is on the
        server, a level wished during a measurement excepted: that one
        waits for the measurement's end. True if that happened in
        time."""
        with self._idle:
            return self._idle.wait_for(lambda: not self._writing,
                                       timeout)

    def land(self, timeout):
        """What a program that is ending owes the server, within
        `timeout` seconds: its measurement over, and every wish out.
        The writer is a daemon thread and so is a sweep's worker, and
        both die with the process wherever they are.

        A measurement is given the time to end on its own thread -- a
        sweep cancelled by the close ends there, after its child
        processes -- and is ended here when it has not, so that its
        device is not left named to the hook. An end in progress holds
        the server, and moratorium_end waits for it. True if every wish
        was out in time.

        ITS STREAMS ARE STOPPED BEFORE IT IS ENDED HERE (_stop_streams).
        Its worker dies with the process, its own finally unrun, and
        the sweep is a process of its own that plays its file to the
        end: ended first, the measurement gave the device its level and
        its correction back, and the rest of the sweep played through
        them after the program was gone. A rung of the level search is
        that sweep -- the close cancels a take, not a rung -- and so was
        every sweep a Ctrl+C ended: PyGObject turns it into
        Application.quit, and no window close cancels anything."""
        deadline = time.monotonic() + timeout
        with self._idle:
            ended = self._idle.wait_for(lambda: self._moratorium is None,
                                        timeout)
        if not ended:
            self._stop_streams()
        self.moratorium_end()
        return self.flush(max(0.0, deadline - time.monotonic()))

    def publish_state(self, wire):
        """Put a whole wire_state on the wire. Returns (sent, total).

        `total` counts the entries with a value to send -- a device's
        own correction, and the listener record -- not every binding: a
        device that is only told to follow the listener is not counted.
        `sent` counts the writes the server accepted.

        What that proves is exactly one thing -- the write reached the
        metadata object. The hook does not answer for a graph it
        applied, so no caller may say "applied"; the honest word is
        sent.

        It writes before it returns, the whole state in one hold of
        the server: a wish for one of its devices still waiting for the
        writer is superseded by this newer one, and a wish made during
        the pass goes out after it. It does not wait for a device's
        turn; the turn is the writer's.
        """
        sent = total = 0
        with self._lock:
            for device, value in (wire or {}).items():
                with self._wish_lock:
                    self._graphs[device] = value
                    self._dirty.pop(("graph", device), None)
                if value is not None:
                    total += 1
                ok = self._put_graph(device, value)
                if value is not None:
                    sent += 1 if ok else 0
        return sent, total

    # -- the moratorium ------------------------------------------------

    def _measurement_reads(self, sink):
        """Group reads between writes. A backend can share a single sample
        and return a handle to address the observed output during preview."""
        return nullcontext(None)

    def moratorium_begin(self, sink, measure_cubic=None,
                         mute_others=True, *, before_claim=None, confirm=None):
        """A measurement claims the server for ONE sweep: mute foreign
        streams (when asked), name the device `sink` plays through to
        the hook, which keeps every graph off it (config.MEASURE_KEY),
        set the measurement volume (when given). The level and the
        sink's own mute to restore are read from the SERVER at this
        very begin, so any process, however fresh, restores what the
        server actually had, every sweep. The EQ needs no restore: the
        device's value is never written here, and the hook gives the
        device back what it holds once the name goes. Returns the
        evidence dict the session records as eq_profile_state: the
        device's key, the value the metadata held under it (None when
        it holds nothing, which after a cold start of PipeWire says
        nothing of what the hook plays), that it was played bare and
        that it was given back. Raises if one is already active, and
        refuses (RefusalError) when another process holds the claim. A
        begin that raises leaves nothing to end: what it changed is put
        back before the exception goes on.

        THE SINK'S OWN MUTE IS CLEARED with the volume, and this is
        his finding: a desktop fader dragged to its far left does not
        set zero, it sets MUTE, and a measurement that only writes a
        volume then plays a whole sweep into a muted card. Setting a
        level and leaving a mute standing is not setting a level. It
        is restored at the end like everything else here.
        """
        with self._lock:
            with self._wish_lock:
                if self._moratorium is not None:
                    raise RuntimeError("moratorium already active")
            # THE CLAIM BEFORE ANYTHING IS READ: a measurement running
            # in another process would hand us its own level, its
            # unmuted sink and its muted streams as the server's, to
            # put back at our end
            claim = _claim(self.CLAIM_WAIT_S)
            if claim is None:
                raise RefusalError("a measurement is running in another "
                                   "per-device-eq process")
            try:
                with self._measurement_reads(sink) as output_id:
                    # The preview checks the very sample used to restore
                    # the output, before changing any stream or control.
                    if before_claim is not None:
                        before_claim()
                    key = self._graph_key(sink)
                    state = {"metadata_key": key,
                             "profile": self._read_graph(key),
                             "bypass": False, "restored": None}
                    restore = {
                        "volume": (self._read_volume(sink)
                                   if measure_cubic is not None else None),
                        # ALWAYS, not only when a level is written. A mute
                        # is not part of setting a level, it is the other
                        # half of the same act: we move the knob and put it
                        # back, and the mute is a knob. Tying it to the
                        # volume left a hole exactly where nothing needed
                        # writing -- a sink already standing at the
                        # measurement level, and muted, got neither the
                        # write nor the unmute and played a whole sweep
                        # into silence
                        "mute": self._read_mute(sink),
                        "mutes": (self._push_stream_mutes(sink, True)
                                  if mute_others else None),
                        "state": state,
                        "output_id": output_id,
                    }
            except BaseException:
                claim.close()            # not recorded: no end gives it back
                raise
            with self._wish_lock:
                # levels still waiting for the writer go behind the
                # measurement with every later one: none may land
                # inside it. One for the measured sink is newer than
                # what the server had, so it outranks the restore. A
                # graph waiting there goes out: the hook keeps the
                # measured device bare
                for kind, device in list(self._dirty):
                    if kind == "volume":
                        del self._dirty[(kind, device)]
                        self._pending[device] = self._volumes[device]
                self._moratorium = {"sink": sink, "restore": restore,
                                    "muted": mute_others, "claim": claim}
            # FROM HERE THE MORATORIUM IS RECORDED, and a begin that
            # raises may not leave it behind: its callers end only what
            # a begin returned. A write below that failed (the sink
            # gone, its id stale) or a Ctrl+C in the wait left the
            # device named, the foreign streams muted and the claim held
            # -- until the window closed, and past the exit of a
            # command-line tool. The end puts back what was changed, as
            # after a sweep, and the failure goes on.
            try:
                # ALWAYS, whatever the device holds: one with no
                # correction of its own still plays the listener's
                # taste and preamp
                self._put_graph(MEASURE_KEY, key)
                state["bypass"] = True
                if restore["mute"]:
                    self._push_mute(sink, False)
                if measure_cubic is not None:
                    self._put_volume(sink, measure_cubic)
                # AND IT DOES NOT RETURN UNTIL IT IS IN FORCE. Every
                # push above is a metadata write the server applies
                # when it gets to it, and this returned the instant
                # they were SENT -- so a caller could start a sweep
                # into a sink that still wore its correction.
                #
                # That is not a theory. One rung of a walk came back
                # 26 dB quiet, and subtracting the profile's own
                # correction curve from the shortfall halved its spread
                # and flattened its tilt: the sweep had been played
                # through the EQ. It was his recollection that put us
                # onto it -- the same thing happened once before, when
                # the bypass was a separate toggle rather than this.
                #
                # The takes waited for the volume and nothing waited
                # for the graph; the map's rungs waited for neither.
                # Waiting here covers both, because both come through
                # this door.
                #
                # The wait is NOT recorded in the evidence dict. That
                # dict is a contract two courts compare whole, and a
                # duration differs on every run -- a number that cannot
                # be equal to itself does not belong in a record whose
                # job is to be compared.
                if confirm is None:
                    self._await_moratorium(sink, key, measure_cubic)
                else:
                    # Preview verifies the player, claim and zero in a single
                    # fresh graph. A failed check rolls the whole claim back.
                    confirm()
            except BaseException:
                self._end()
                raise
            return state

    # how long to wait for the pushes above to be visible on the
    # server. A sweep is twenty seconds and a metadata write is
    # milliseconds, so this is generous by two orders and still
    # cheaper than one ruined rung
    SETTLE_TIMEOUT_S = 1.5
    SETTLE_POLL_S = 0.01

    # how long a begin waits for a claim another process holds. A
    # measurement holds it for a sweep, twenty seconds and more, and is
    # refused; _clear_abandoned in another process holds it for one
    # metadata read and one write, milliseconds each, and is waited for
    CLAIM_WAIT_S = 1.0

    def _await_moratorium(self, sink, key, measure_cubic):
        """Block until the server shows the moratorium in force, or
        the timeout runs out.

        NOT AN ERROR ON TIMEOUT. A backend that cannot read one of
        these back would otherwise refuse every measurement, and the
        old behaviour -- not waiting at all -- is what this replaces:
        a bounded wait that sometimes gives up is strictly better than
        no wait, and the base rung's own check catches what slips
        through.
        """
        t0 = time.monotonic()
        while time.monotonic() - t0 < self.SETTLE_TIMEOUT_S:
            try:
                with self._measurement_reads(sink):
                    ok = self._read_graph(MEASURE_KEY) == key
                    if ok and measure_cubic is not None:
                        now = self._read_volume(sink)
                        ok = now is not None and abs(now - measure_cubic) <= 0.01
            except Exception:
                ok = False
            if ok:
                break
            time.sleep(self.SETTLE_POLL_S)

    def preview_volume(self, sink, cubic):
        """Only the live preview may move the held measurement output."""
        with self._lock:
            if (not self._moratorium or self._moratorium["sink"] != sink
                    or self._moratorium["restore"]["volume"] is None
                    or not 0 <= cubic <= 1):
                raise RefusalError("No matching output to preview.")
            self._put_volume(sink, cubic)

    def moratorium_end(self):
        """Measurement over (normal end or forced stop): restore in
        the sweep's own order -- volume and the sink's own mute back,
        the device's name cleared so the hook gives it its EQ back,
        foreign streams unmuted -- then apply the levels wished
        meanwhile, one pass, last write per device. A level wished for
        the measured sink outranks its restore. Fills
        state["restored"]: whether the name was cleared.

        EVERY STEP IS TRIED, whatever became of the ones before it, the
        claim goes back last, and the first failure is raised after
        them all. The end used to stop at the first, which is the
        measured sink's level: a sink gone during the sweep took the
        name's clearing and the foreign streams' unmute down with it.
        A Ctrl+C that comes meanwhile waits for the rest too."""
        with self._lock:
            self._end()

    def _end(self):
        """moratorium_end with the server already held. A begin calls
        it too, for the moratorium it recorded and could not finish."""
        with self._wish_lock:
            m = self._moratorium
            if m is None:
                return
            self._moratorium = None
            self._idle.notify_all()          # land() waits for it
            # a wish made from here on goes to the writer, which
            # waits for the server until this pass is done
            pending, self._pending = self._pending, {}
        failed = []

        def attempt(put, *args):
            try:
                return put(*args)
            except BaseException as e:       # a Ctrl+C waits for the rest
                failed.append(e)

        try:
            sink, restore = m["sink"], m["restore"]
            state = restore["state"]

            def restore_controls():
                # Do not apply a saved volume to a replacement node or port.
                with self._measurement_reads(sink) as current:
                    if (current != restore["output_id"]
                            or self._graph_key(sink) != state["metadata_key"]):
                        raise RefusalError("Output changed during measurement.")
                    if restore["volume"] is not None:
                        attempt(self._put_volume, sink, restore["volume"])
                    if restore.get("mute"):
                        attempt(self._push_mute, sink, True)

            if sink not in pending and (restore["volume"] is not None
                                        or restore.get("mute")):
                attempt(restore_controls)
            ok = bool(attempt(self._put_graph, MEASURE_KEY, STRIP))
            state["restored"] = ok
            if not ok:
                self._restore_failed(MEASURE_KEY, STRIP)
            if m["muted"]:
                attempt(self._push_stream_mutes, sink, False,
                        restore["mutes"])
            for device, cubic in pending.items():
                attempt(self._put_volume, device, cubic)
        finally:
            # LAST: until everything is back, a begin in another
            # process would read what we changed as the server's
            m["claim"].close()
        if failed:
            raise failed[0]

    def _clear_abandoned(self):
        """Clear a name under MEASURE_KEY that no measurement holds.

        Only a measurement writes the name, and it holds the claim from
        before it writes it until after it clears it. So a name standing
        while the claim is free was left by a measurement that is gone
        -- killed, or its own clear refused -- and the hook keeps that
        device bare until WirePlumber restarts. The claim is held while
        the name is read and cleared, so no measurement can start in
        between. Asked from _ingest, whose snapshot may be older than
        the name: it is read again here."""
        with self._lock:
            with self._wish_lock:
                if self._moratorium is not None:
                    return
            claim = _claim(0)
            if claim is None:
                return
            try:
                name = self._read_graph(MEASURE_KEY)
                if name and self._put_graph(MEASURE_KEY, STRIP):
                    debug.log("a measurement that is no longer running "
                              "left %s named to the hook; the name is "
                              "cleared" % name)
            finally:
                claim.close()

    def moratorium_muted_ids(self):
        """Stream ids the active moratorium muted -- the session's
        evidence bookkeeping reads them right after begin."""
        m = self._moratorium
        if m is None:
            return []
        return list(m["restore"]["mutes"] or [])

    @property
    def moratorium_active(self):
        return self._moratorium is not None

    def volume_of(self, device):
        """The device's current volume (cubic), or None."""
        return self._read_volume(device)

    @property
    def pending_count(self):
        return len(self._pending)

    # -- observed side ---------------------------------------------------

    def refresh(self):
        """Pull one snapshot from the server into the observed store;
        notify subscribers when it changed. Synchronous; heirs may
        drive it from a timer. Change means the POPULATION changed
        (names or the default), not any property: a volume tick must
        not rebuild every picker."""
        return self._ingest(self._pull())

    last_dump = None        # the graph picture the last pull paid for

    def _ingest(self, snap):
        self.sinks = snap.get("sinks", [])
        self.sources = snap.get("sources", [])
        self.default_sink = snap.get("default_sink")
        # A NAME THE HOOK HOLDS WHILE THIS PROCESS MEASURES NOTHING:
        # whether anyone does, the claim says. Off this thread, which
        # may be the window's, since the answer may be a write
        if snap.get("measure") and self._moratorium is None:
            threading.Thread(target=self._clear_abandoned, daemon=True,
                             name="pde-abandoned").start()
        # (found, version) of the loaded hook, as of this beat. It is
        # in the signature below: a hook that dies, or comes back, or
        # comes back speaking another protocol, is a change the window
        # has to hear -- it is the difference between a correction
        # being applied and not.
        self.hook = snap.get("hook", (None, None))
        # THE PORTS BELONG IN THE SIGNATURE, not just the names. A
        # jack event changes no name and no default: pulling the
        # cable out of a microphone socket only flips that route's
        # `available`, and a signature built from names went on
        # saying nothing had happened, so a row for an empty socket
        # stayed and a door for a jack just plugged in never came.
        # The desktop reacts to both, and it reacts to them because
        # this is what it is watching.
        #
        # These are the flags the listing reads and the census
        # prints, and none of them ticks with a volume: an index, who
        # owns it, whether the loaded profile carries it, whether a
        # jack is behind it, and whether it is the one in use.
        sig = (tuple((s.get("name"), _route_sig(s.get("routes")))
                     for s in self.sinks),
               tuple((s.get("name"), _route_sig(s.get("routes")))
                     for s in self.sources),
               self.default_sink,
               self.hook)
        changed = sig != getattr(self, "_sig", None)
        self._sig = sig
        if changed:
            self._notify()
        # THE VOLUME GETS ITS OWN WORD, quietly. It is deliberately not
        # in the signature above -- the desktop moves it constantly and
        # rebuilding the listing on every notch would be absurd -- but
        # a graph that draws what a rig can no longer deliver has to
        # follow the knob, and the tick above has just refreshed the
        # number anyway. Listeners here get told and nobody else pays.
        vols = tuple((s.get("name"), s.get("gain")) for s in self.sinks)
        if vols != getattr(self, "_vol_sig", None):
            self._vol_sig = vols
            for cb in list(getattr(self, "_vol_subs", ())):
                try:
                    cb(self)
                except Exception:
                    pass
        # A gain-only change is invisible to the pickers. Give the
        # meter each new reading, including a failed write's unchanged
        # value, without paying for another poll.
        for cb in list(self._input_subs):
            try:
                cb(self.sources)
            except Exception as e:
                debug.crashed("input levels subscriber", e)
        return changed

    def subscribe_input_levels(self, cb):
        """Deliver the fresh source list on each heartbeat."""
        self._input_subs.append(cb)
        return lambda: self._input_subs.remove(cb)

    def subscribe_volume(self, cb):
        """Register cb(state), called when a sink's volume changed.

        Separate from subscribe() on purpose: that one means the graph
        itself changed and everything must be rebuilt, which a volume
        never warrants.
        """
        if not hasattr(self, "_vol_subs"):
            self._vol_subs = []
        self._vol_subs.append(cb)
        return lambda: self._vol_subs.remove(cb)

    def _notify(self):
        for cb in list(self._subs):
            try:
                cb(self)
            except Exception as e:
                # NOT SILENTLY. The catch is right -- one window's
                # broken callback must not stop the next one's -- but
                # swallowing the reason turned every such break into a
                # ghost: the beat arrived, half of a window's refresh
                # ran, and nothing anywhere said why the other half
                # did not.
                debug.crashed("pw state subscriber", e)

    def subscribe(self, cb):
        """Register cb(state), called after each observed change.
        Returns a callable that unsubscribes; windows MUST call it
        on teardown so a closed window's callback is not fired on
        dead widgets."""
        self._subs.append(cb)

        def off():
            try:
                self._subs.remove(cb)
            except ValueError:
                pass
        return off

    # -- heir verbs: the only platform-dependent surface ----------------

    @abstractmethod
    def _push_graph(self, device, value):
        """Make the server wear `value` on `device`: a graph, STRIP
        for explicitly nothing, None for no value of its own. Returns
        truthy on success -- the restore's evidence."""

    @abstractmethod
    def _push_volume(self, device, cubic):
        """Make the server set the device volume."""

    @abstractmethod
    def _push_stream_mutes(self, sink, mute, prior=None):
        """Mute (or restore with `prior`) foreign playback streams on
        `sink`. Returns the restore token when muting."""

    @abstractmethod
    def _read_graph(self, device):
        """The value the metadata holds under `device` right now, None
        when nothing or the listener: what a measurement records as on
        the device, and how it sees its own name land."""

    @abstractmethod
    def _read_volume(self, device):
        """The device's current cubic volume, or None."""

    @abstractmethod
    def _read_mute(self, device):
        """Whether the DEVICE itself is muted right now, or None when
        the server does not say. Its own flag, not its streams'."""

    @abstractmethod
    def _push_mute(self, device, mute):
        """Set the device's own mute."""

    def _restore_failed(self, device, value):
        """A write that hands a device back after a measurement was
        refused; heirs say how to recover."""

    @abstractmethod
    def _pull(self):
        """One snapshot of the server: a dict with sinks, sources
        and default_sink, shaped as the program already uses."""

    # -- measurement streams (platform half of the pipeline) ------------

    @abstractmethod
    def capture(self, device, channels, rate):
        """Open a raw capture stream from `device`. Returns a handle
        with .read(nbytes), .terminate() and .alive() -- the
        measurement capture rides this verb."""

    @abstractmethod
    def monitor_capture(self, sink, channels, rate):
        """Capture a sink's monitor (what plays into it) -- the
        level meter rides this verb. Same handle contract as
        capture()."""

    @abstractmethod
    def play(self, device, wav_path, stream_volume=1.0,
             channel_map=None):
        """Play a file into `device`. Returns a handle with .wait(),
        .poll(), .returncode, .stderr_read(), .terminate() and
        .alive() -- the sweep rides this verb."""

    @abstractmethod
    def _stop_streams(self):
        """Stop every stream play() and capture() started that is
        still running, and return when they are gone. Called by an
        ending program (land) whose measurement did not end in time:
        a stream left running outlives the program."""


def end_on_signals():
    """In a command-line program that measures: SIGTERM and SIGHUP end
    it the way Ctrl+C does, as an exception in the main thread, so
    every finally on the way out runs -- a sweep's kill of its child
    processes (sweep_io.run_take) and the moratorium's end among them.
    Left alone, both end the process without running a line of
    Python: a sweep in the air left its sink at the measurement's
    level and unmuted, its device named to the hook and foreign
    streams muted. The window application has its own way out
    (EqApplication.end_by_signal)."""
    def _end(signum, _frame):
        raise SystemExit(128 + signum)
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, _end)
