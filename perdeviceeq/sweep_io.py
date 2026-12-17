"""Moving one sweep through PipeWire: the floor everything else stands on.

THREE CONSUMERS OF THE HARDWARE, one at a time -- the sensitivity
search, the level search, and the take. They are independent jobs, and
what they share is not each other but this: resolving the nodes,
reading and claiming the graph, playing a wav while recording, proving
the sound went where it was aimed, and writing the wavs out.

All of it used to live in measure_session, which meant the level
search had to import from the module it was being taken OUT of -- a
function-level import to dodge a cycle, and the last thread tying two
jobs together. Nothing here knows what a take is, what a profile is,
or that a search exists.

Method notes (worth not re-deriving):

- No clock synchronization between playback and capture is attempted:
  the core aligns every take by the peak of its own linear impulse and
  averages in magnitude only (a BT sink and a USB mic run on
  independent clocks). pw-record simply starts BEFORE pw-play and stops
  after enough frames. The capture is pinned to the requested source
  with node.target (NOT --target, which the session manager overrides
  by relinking to the DEFAULT source -- a wrong default silently
  records the wrong mic).
- Path verification: shortly after pw-play starts, pw-dump must show
  our sweep stream linked DIRECTLY to the target node and to nothing
  else. Use the same public outputs as the picker and EQ hook.
  A dirty path (loopback sinks, effect chains, unknown nodes) aborts
  the run. The local graph cannot see beyond a network receiver.
  Symmetrically, the capture stream must link FROM the requested source
  and no other, or the run aborts -- a wrong default source hijacking
  the recording is a common, silent failure. The verdict and any
  unknown node names ride out in `path_clean`, which the caller keeps.
- pw-record is asked for a bare stream with --raw; without it the
  stdout stream is prefixed with a format descriptor (rate/channels
  POD) whose bytes decode to a NaN at the start of channel 0 on every
  capture.
- Raw takes (float32 wav, all captured channels) plus the sweep wav,
  its sidecar and the analytic inverse (REW cross-check) are saved
  under tests/fixtures-local/<device>_<stamp>/ -- .gitignore'd, real
  captures never enter git.
"""

import json
import math
import os
import re
import shutil
import sys
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Callable

import numpy as np

from . import debug
from . import measure_core as mc
from . import pw_backend
from .audio_backend import RefusalError
from .pw_backend import playback_channels, sink_channels


PLAY_NODE = pw_backend.PLAY_NODE
CAPTURE_NODE = pw_backend.CAPTURE_NODE
FULLSCALE = 0.999                        # |sample| >= this = clipped
BT_WARM_S = 2.0                          # silence played to a bluez sink
#                                          after a volume change: absolute
#                                          volume applies asynchronously
#                                          (observed ~3 s into a sweep)
REPAIR_MAX_MS = 2.0                      # interp this many ms of dropouts;
#                                          more non-finite than that = fault
# Bound slow links on loaded machines. Each retry already waits for a
# fresh pw-dump from the shared reader.
VERIFY_TIMEOUT_S = 10.0
CAPTURE_LEAD_S = 0.5                     # record head start (extra pre-roll)
EXTRA_TAIL_S = 1.0                       # decay + link latency margin
NETWORK_BUFFER_S = 2.0                   # room for buffered playback (e.g. RAOP)


class MeasureError(RuntimeError):
    pass


class FaultyCaptureError(MeasureError):
    """A flood of non-finite samples: a broken input, not a dropout.
    Neutral wording; the CLI appends its --channel flag hint."""

    def __init__(self, channel, channels, bad):
        super().__init__(
            "channel %d capture has %d non-finite sample(s) (NaN/Inf) -- "
            "too many to be a dropout; the input is faulty, not merely "
            "quiet." % (channel, bad))
        self.channel = channel
        self.channels = channels
        self.bad = bad


class MeasureCancelled(Exception):
    """A sweep was cancelled by the user (Stop). A control-flow signal,
    not an error: the child processes are killed and the partial capture
    is discarded, so nothing is stored."""


def require_tools(tools):
    missing = [t for t in tools if shutil.which(t) is None]
    if missing:
        raise RefusalError("required PipeWire tools not in PATH: %s"
                           % " ".join(missing))


# --- pw-dump graph inspection ------------------------------------------------

def _snapshot(*, owner=False):
    try:
        return pw_backend.snapshot(owner=owner)
    except pw_backend.SnapshotError as e:
        raise MeasureError(str(e)) from e


def pw_dump():
    return _snapshot().dump


def _props(obj):
    return (obj.get("info") or {}).get("props") or {}


def _params(obj):
    return (obj.get("info") or {}).get("params") or {}


def _nodes(dump):
    return [o for o in dump if o.get("type") == "PipeWire:Interface:Node"]


def _links(dump):
    out = []
    for o in dump:
        if o.get("type") != "PipeWire:Interface:Link":
            continue
        i = o.get("info") or {}
        out.append((i.get("output-node-id"), i.get("input-node-id")))
    return out


def resolve_node(dump, ident, want_class):
    """id, exact node.name, or unique case-insensitive substring of
    node.name/node.description among nodes of `want_class`."""
    ns = _nodes(dump)
    if re.fullmatch(r"\d+", str(ident)):
        for o in ns:
            if o["id"] == int(ident):
                return o
        raise RefusalError("no node with id %s" % ident)
    for o in ns:
        if _props(o).get("node.name") == ident:
            return o
    needle = str(ident).lower()
    hits = [o for o in ns
            if _props(o).get("media.class") == want_class
            and (needle in (_props(o).get("node.name") or "").lower()
                 or needle in (_props(o).get("node.description")
                               or "").lower())]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise RefusalError("no %s matches %r (pw-dump for names)"
                           % (want_class, ident))
    names = ", ".join(_props(o).get("node.name") or "?" for o in hits)
    raise RefusalError("%r is ambiguous: %s" % (ident, names))


def node_ident(obj, dump=()):
    p = _props(obj)
    api = p.get("device.api")
    card = p.get("device.id")
    # Split outputs may leave the transport on the card. This is
    # diagnostic metadata, including the Bluetooth warm-up hint.
    if not api and card is not None:
        api = next((_props(o).get("device.api") for o in dump
                    if o.get("type") == "PipeWire:Interface:Device"
                    and o.get("id") == card), None)
    return {"id": obj["id"], "name": p.get("node.name"),
            "description": p.get("node.description"),
            "media_class": p.get("media.class"),
            "device_api": api}


def check_sink_identity(sink, dump):
    """Measure the same public outputs the EQ hook can bypass."""
    p = _props(sink)
    if p.get("media.class") != "Audio/Sink" or not pw_backend.is_final_node(p):
        raise RefusalError("Choose a device output for measurement. "
                           "The selected node %r is not a final output."
                           % p.get("node.name"))
    return node_ident(sink, dump)


def require_complete_sweep(take, chan, sweep):
    """Reject a truncated or interrupted sweep and return the aligned audio."""
    start = round(take.delay_ms * sweep.fs / 1000)
    end = start + sweep.n_samples
    if end > len(chan):
        raise RefusalError("The recording ended before the sweep finished. "
                           "Check the output latency.")
    active = chan[start:end]

    def interrupted(pos, detail=""):
        raise RefusalError("Possible interruption %.3f s into the sweep "
                           "(%.3f s into the recording). %s"
                           "Check the audio path and retry."
                           % (pos / sweep.fs, (start + pos) / sweep.fs, detail))

    block = mc.sweep_zero_block(active, sweep.fs)
    if block is not None:
        pos, count = block
        interrupted(pos, f"{count} consecutive zero samples "
                         f"({1000 * count / sweep.fs:.2f} ms). ")

    score, pos = mc.sweep_gap_score(active, sweep.fs, fullscale=FULLSCALE)
    if score >= mc.SWEEP_GAP_DB:
        # The dropout detector removes DC. A flat top at full scale
        # can therefore look as quiet as a missing block.
        if abs(active[pos]) >= FULLSCALE:
            raise RefusalError("The recording clipped %.3f s into the sweep. "
                               "Check microphone gain." % (pos / sweep.fs))
    else:
        pos = mc.sweep_jump(active, sweep.fs)
        if pos is None:
            pos = mc.sweep_tone_gap(active, sweep, fullscale=FULLSCALE)
        if pos is None:
            pos = mc.sweep_bass_jump(active, sweep)
    if pos is not None:
        interrupted(pos)
    return active


def props_param(obj):
    """The Props param block that carries volume/mute/channelVolumes."""
    for d in _params(obj).get("Props", []):
        if isinstance(d, dict) and "channelVolumes" in d:
            return d
    return {}


def foreign_streams(dump, sink_id):
    """Output streams currently linked into the sink, ours excluded."""
    linked = {a for a, b in _links(dump) if b == sink_id}
    out = []
    for o in _nodes(dump):
        if o["id"] not in linked:
            continue
        p = _props(o)
        if p.get("media.class") != "Stream/Output/Audio":
            continue
        name = p.get("node.name") or ""
        if name.startswith("pde-measure"):
            continue
        out.append({"id": o["id"], "node_name": name,
                    "app": p.get("application.name") or p.get("app.name"),
                    "prior_mute": bool(props_param(o).get("mute", False)),
                    "muted_for_measure": False})
    return out


# --- volume ------------------------------------------------------------------

def sink_volume_state(dump, sink_id):
    """(cubic, raw channelVolumes, mute) from the sink's Props param.
    PipeWire stores channelVolumes linear; the user-facing value (wpctl,
    GNOME) is its cube root."""
    for o in _nodes(dump):
        if o["id"] == sink_id:
            d = props_param(o)
            cv = [float(v) for v in d.get("channelVolumes") or []]
            cubic = (sum(cv) / len(cv)) ** (1.0 / 3.0) if cv else None
            return cubic, cv, bool(d.get("mute", False))
    return None, [], False


def watch_volume_ends(sink_id, stop_evt, source_id=None):
    """Sample every volume that can affect a take, ten times a
    second, and print any change with a timestamp
    (PDEQ_TRACE_VOL=1). Watched: the sink device, the source
    device, and every Stream/* node -- the playback and
    capture streams carry their own channelVolumes and
    softVolumes, which no device slider shows and which
    session policy may touch asynchronously after connect."""
    t0 = time.monotonic()
    last = {}

    def observe(graph):
        dump = graph.dump
        for o in _nodes(dump):
            props = _props(o)
            cls = props.get("media.class") or ""
            oid = o["id"]
            if not (oid in (sink_id, source_id)
                    or cls.startswith("Stream/")):
                continue
            d = props_param(o)
            cv = tuple(float(v) for v in
                       d.get("channelVolumes") or ())
            sv = tuple(float(v) for v in
                       d.get("softVolumes") or ())
            if oid not in last:
                # census: announce every end on first sight,
                # including streams born mid-take -- a live
                # watcher is distinguishable from a dead one,
                # and a census missing our own streams
                # convicts the node filter
                debug.vol_trace(
                    "t=+%.3fs seen %s(%d) %s cv=%s sv=%s"
                    % (time.monotonic() - t0,
                       props.get("node.name") or "?",
                       oid, cls or "device",
                       ["%.4f" % v for v in cv],
                       ["%.4f" % v for v in sv]))
                last[oid] = (cv, sv)
                continue
            if last[oid] != (cv, sv):
                name = props.get("node.name") or "?"
                debug.vol_trace(
                    "t=+%.3fs end=%s(%d) cv=%s sv=%s"
                    % (time.monotonic() - t0, name, oid,
                       ["%.4f" % v for v in cv],
                       ["%.4f" % v for v in sv]))
                last[oid] = (cv, sv)

    pw_backend.trace_volume(stop_evt, observe)


def await_sink_volume(sink_id, cubic, timeout_s=2.5):
    """Poll the sink until a just-written volume actually LANDS
    (channelVolumes ~= cubic**3), or the deadline passes. The
    field corpse: a take whose head played at the user's
    listening volume with our measurement level ramping in 2.6
    seconds later -- a 16 dB step mid-sweep, once per session,
    under first-take congestion. The old cure ("settle a
    Bluetooth sink") trusted the transport to name the risk;
    the write's round trip can be late on ANY sink, so the
    settle is now a READBACK, not a faith. Returns True when
    the volume is seen in place; on timeout returns False and
    lets the caller decide whether to proceed."""
    target = float(cubic) ** 3
    tol = max(0.02 * target, 1e-4)
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            cv, _ = sink_applied_volumes(pw_dump(), sink_id)
        except Exception:
            cv = None
        if cv and max(abs(v - target) for v in cv) <= tol:
            return True
        if time.monotonic() >= deadline:
            print("volume settle timeout on sink %s; "
                  "volume not confirmed" % sink_id)
            return False
        time.sleep(0.05)


def sink_applied_volumes(dump, sink_id):
    """(channelVolumes, softVolumes) linear arrays from the sink's
    Props. channelVolumes is the user-facing volume cubed; softVolumes
    is the gain PipeWire actually multiplies into the samples -- equal
    on a software-volume sink, pinned at 1.0 when the device does the
    volume in hardware (a BT sink's absolute volume), where the applied
    gain is genuinely unknowable from the node."""
    for o in _nodes(dump):
        if o["id"] == sink_id:
            d = props_param(o)
            cv = [float(v) for v in d.get("channelVolumes") or []]
            sv = [float(v) for v in d.get("softVolumes") or []]
            return cv, sv
    return [], []


def _utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _clamp_vol(v):
    return max(0.02, min(1.0, v))


def peak_dbfs(x):
    if not len(x):
        return float("-inf")
    p = float(np.max(np.abs(x)))
    if not math.isfinite(p):
        return float("nan")               # NaN/Inf in the capture
    return 20.0 * math.log10(p) if p > 0 else float("-inf")


def repair_nonfinite(x):
    """Replace isolated non-finite samples (a capture xrun/dropout) with
    a linear interpolation of the surrounding good samples."""
    bad = ~np.isfinite(x)
    idx = np.arange(len(x))
    out = x.copy()
    out[bad] = np.interp(idx[bad], idx[~bad], x[~bad])
    return out


# --- capture -----------------------------------------------------------------

class CaptureStream:
    """pw-record streaming raw interleaved f32 to stdout (filename '-'),
    accumulated on a reader thread. Raw-to-stdout instead of letting
    pw-record write the wav: no header-finalization worries on kill, and
    the stop condition is an exact frame count, not a timer."""

    def __init__(self, target, channels, rate):
        self.channels = channels
        self.rate = rate
        self.target = int(target)
        # The spawn (--raw, node.target pinning, the measure dress)
        # is the backend's verb now; the exact-frame framing below
        # stays measurement law.
        self.proc = pw_backend.backend().capture(
            self.target, channels, rate)
        self._chunks = []
        self._bytes = 0
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._reader, daemon=True)
        self._thread.start()

    def _reader(self):
        while True:
            chunk = self.proc.read(65536)
            if not chunk:
                return
            with self._lock:
                self._chunks.append(chunk)
                self._bytes += len(chunk)

    def _died(self):
        """Why the capture ended, in one line, with whatever pw-record
        said on its way out. A bare exit code names the actor and not
        the cause, and the cause is usually in that last line."""
        why = (self.proc.stderr_read() or "").strip()
        # the LAST line: a python traceback ends with its exception,
        # which is the sentence worth carrying. Say so when there is
        # nothing, or a silent death reads like a lost diagnostic
        return ("pw-record exited early (rc=%s): %s"
                % (self.proc.returncode,
                   why.splitlines()[-1] if why else "it said nothing"))

    def wait_frames(self, n_frames, timeout, cancel=None):
        need = n_frames * self.channels * 4
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if cancel is not None and cancel.is_set():
                raise MeasureCancelled()
            with self._lock:
                if self._bytes >= need:
                    return
            if self.proc.poll() is not None:
                raise MeasureError(self._died())
            time.sleep(0.05)
        raise MeasureError("capture timed out: got %d of %d frames "
                           "(is the mic source alive?)"
                           % (self._bytes // (4 * self.channels), n_frames))

    def stop(self):
        self.proc.terminate(kill_after=3)
        self._thread.join(timeout=3)

    def data(self):
        buf = b"".join(self._chunks)
        n = len(buf) // (4 * self.channels) * self.channels
        return np.frombuffer(buf[:n * 4], dtype="<f4") \
            .reshape(-1, self.channels).astype(np.float64)


# --- playback + path verification --------------------------------------------

def _play_error(play):
    return MeasureError("pw-play failed (rc=%d): %s"
                        % (play.returncode,
                           play.stderr_read().strip()))


def verify_path(sink, play, cancel=None, *, node_name=PLAY_NODE):
    """The sweep stream must exist and link into the target node and
    NOTHING else. Returns the path_clean dict; raises on a dirty path
    (and on pw-play dying before the stream ever links)."""
    deadline = time.monotonic() + VERIFY_TIMEOUT_S
    targets = set()
    while time.monotonic() < deadline:
        if cancel is not None and cancel.is_set():
            raise MeasureCancelled()
        if play.poll() is not None:
            if play.returncode != 0:
                raise _play_error(play)
            break
        dump = pw_dump()
        stream = next((o for o in _nodes(dump)
                       if _props(o).get("node.name") == node_name), None)
        if stream is None:
            continue
        targets = {b for a, b in _links(dump) if a == stream["id"]}
        if targets:
            break
    if not targets:
        raise MeasureError("sweep stream never appeared/linked; "
                           "cannot verify the playback path")
    unknown = []
    for t in sorted(targets - {sink["id"]}):
        name = "?"
        for o in _nodes(dump):
            if o["id"] == t:
                name = _props(o).get("node.name") or "?"
        unknown.append({"id": t, "node_name": name})
    d = props_param(stream)
    cv = d.get("channelVolumes") or [None]
    vol = d.get("volume")
    stream_volume = vol if vol is not None else cv[0]
    info = {"verified": not unknown and sink["id"] in targets,
            "target": node_ident(sink, dump),
            "playback_stream": {"id": stream["id"], "name": node_name,
                                "volume": stream_volume},
            "unknown_nodes": unknown}
    if unknown:
        raise MeasureError(
            "playback path is not clean, refusing to measure through an "
            "unidentified chain: %s"
            % ", ".join("%(node_name)s (id %(id)s)" % u for u in unknown))
    if stream_volume is not None and abs(stream_volume - 1.0) > 1e-3:
        print("WARNING: sweep stream volume is %.3f, not 1.0 (session "
              "manager restore rule?)" % stream_volume, file=sys.stderr)
    return info


def _capture_graph(source, cap, cancel, *, owner):
    """Return the snapshot that proved the capture links only to source.
    The output guard can check the same instant before starting pw-play.
    """
    deadline = time.monotonic() + VERIFY_TIMEOUT_S
    while time.monotonic() < deadline:
        if cancel is not None and cancel.is_set():
            raise MeasureCancelled()
        if cap.proc.poll() is not None:
            raise MeasureError(cap._died())
        graph = _snapshot(owner=owner)
        dump = graph.dump
        node = next((o for o in _nodes(dump)
                     if _props(o).get("node.name") == CAPTURE_NODE), None)
        if node is None:
            continue
        sources = {a for a, b in _links(dump) if b == node["id"]}
        if sources:
            break
    else:
        raise MeasureError("capture stream never appeared/linked; "
                           "cannot verify the mic path (is the source "
                           "alive?)")
    wrong = []
    for s in sorted(sources - {source["id"]}):
        name = "?"
        for o in _nodes(dump):
            if o["id"] == s:
                name = _props(o).get("node.name") or "?"
        wrong.append({"id": s, "node_name": name})
    if source["id"] not in sources or wrong:
        raise MeasureError(
            "the capture opened on the wrong device: got %s, "
            "wanted %s -- the target was not honored, the take "
            "is refused"
            % (", ".join("%(node_name)s (id %(id)s)" % w for w in wrong)
               or "nothing", node_ident(source)["name"]))
    return graph


def _aim_layout(name, dump=None):
    """The names a sweep can be aimed with, in channel order.

    The ports first, because that is what pw-play matches against; the
    position list only as a fallback for a node with no readable ports.
    Getting this backwards spread every sweep over the whole card: the
    M62 answers AUX0..AUX9 for audio.position while its ports are
    called FL..SL, so a sweep tagged AUX0 matched nothing at all."""
    return (playback_channels(name, dump)
            or sink_channels(name, dump))


class VolumeMismatch(RefusalError):
    """The output volume read from PipeWire differs from the requested value."""


@dataclass(frozen=True)
class SweepLimit:
    """One Measure run, bound to the output selected at the press."""
    maximum: float
    device: str
    output: str
    stopped: Callable[[], bool]
    readback: tuple = ()  # (channel, linear volume) at the chosen fader position

    def __post_init__(self):
        if not 0 < self.maximum <= 1 or not self.device or not self.output:
            raise RefusalError("Set a Sweep Limit and choose an output first.")

    def is_set(self):
        return self.stopped()

    def with_cancel(self, event):
        return replace(self, stopped=lambda: self.stopped() or event.is_set())

    def check(self, level):
        if self.stopped():
            raise MeasureCancelled()
        if level is None or not 0 < level <= self.maximum:
            raise RefusalError("The requested level is outside the Sweep Limit "
                               "of %.0f%%." % (100 * self.maximum))

    def port(self, sink, dump):
        name = node_ident(sink)["name"]
        current = resolve_node(dump, name, "Audio/Sink")
        if (current["id"] != sink["id"] or _props(current).get("node.name") != name
                or _props(current).get("media.class") != "Audio/Sink"
                or pw_backend.device_key(name, "Output", dump) != self.device):
            raise RefusalError("The output device changed. Check Sweep via.")
        keys = sink_channels(name, dump)
        ports = [p.split(".")[0] for p in _aim_layout(name, dump)]
        if (keys.count(self.output) != 1 or len(keys) != len(ports)
                or not ports[keys.index(self.output)]
                or ports.count(ports[keys.index(self.output)]) != 1):
            raise RefusalError("The output layout changed. Check Sweep via.")
        return ports[keys.index(self.output)] if len(ports) > 1 else None

    def verify(self, sink, channel_map, level, *, preview=False, graph=None):
        """Check the same snapshot for identity, port mapping and volume."""
        if not (preview and level == 0):
            self.check(level)
        if graph is None:
            graph = _snapshot(owner=True)
        return self._verify_graph(sink, channel_map, graph, level, preview)

    def verify_preview(self, sink, channel_map, graph, levels):
        """A read can span writes. All channels must match one of them."""
        for level in levels:
            if level:
                self.check(level)
        return self._verify_graph(sink, channel_map, graph, levels[0], True,
                                  levels[1:])

    def _verify_graph(self, sink, channel_map, graph, level, preview, others=()):
        dump = graph.dump
        if graph.measure != self.device:
            raise RefusalError("Cannot confirm measurement mode for this output.")
        if self.port(sink, dump) != channel_map:
            raise RefusalError("The output layout changed. Check Sweep via.")
        keys = sink_channels(node_ident(sink)["name"], dump)
        if sink_volume_state(dump, sink["id"])[2]:
            raise RefusalError("The output is muted.")
        # A stepped control can report slightly more than level**3.
        # Compare its reading with the one the user actually previewed.
        # The requested fader position still has a separate, strict cap.
        volumes, _ = sink_applied_volumes(dump, sink["id"])
        if len(volumes) != len(keys):
            raise RefusalError(f"PipeWire returned volume data for {len(volumes)} "
                               f"of {len(keys)} outputs. Playback stopped.")
        if self.readback and tuple(keys) != tuple(k for k, _ in self.readback):
            raise RefusalError("The output channels changed. Set Sweep Limit again.")
        for candidate in others:
            target = candidate ** 3
            if all(abs(v - target) <= 0.02 * target for v in volumes):
                level = candidate
                break
        target = level ** 3
        for i, (key, v) in enumerate(zip(keys, volumes)):
            ceiling = self.readback[i][1] if self.readback else self.maximum ** 3
            if (not 0 <= v <= ceiling * (1 + 1e-6)
                    or abs(v - target) > 0.02 * target):
                actual = (f"{100 * v ** (1 / 3):.6f}%" if math.isfinite(v) and v >= 0
                          else "an invalid volume")
                reason = (f"{key} requested {100 * level:.4f}%, "
                          f"PipeWire reported {actual} (linear {v:.9g}). ")
                if not preview:
                    reason += (f"Sweep Limit {100 * self.maximum:.0f}% "
                               f"(linear {ceiling:.9g}). ")
                    if not self.readback and v > ceiling:
                        reason += "This limit has no saved readback. Set it again. "
                raise VolumeMismatch(reason + "Playback stopped.")
        return tuple(zip(keys, volumes))


def run_take(sink, source, wav_path, wav_duration_s, channels, rate,
             verify, raw_dump_path=None, cancel=None, channel_map=None,
             limit=None, level=None):
    """One sweep: start capture, play the wav, collect exactly enough
    frames. Returns (frames x channels array, path_clean or None). With
    raw_dump_path, the untouched capture is written there first,
    for glitch diagnostics."""
    cap = CaptureStream(source["id"], channels, rate)
    play = None
    path_info = None
    try:
        time.sleep(CAPTURE_LEAD_S)
        graph = None
        if verify:
            graph = _capture_graph(source, cap, cancel, owner=limit is not None)
        if limit is not None:
            limit.verify(sink, channel_map, level, graph=graph)
        del graph
        if cancel is not None and cancel.is_set():
            raise MeasureCancelled()
        play = pw_backend.backend().play(
            sink["id"], wav_path, stream_volume=1.0,
            channel_map=channel_map)
        if verify:
            path_info = verify_path(sink, play, cancel=cancel)
            path_info["capture"] = {"verified": True, "source": node_ident(source)}
        deadline = time.monotonic() + wav_duration_s + 30
        while True:
            if cancel is not None and cancel.is_set():
                raise MeasureCancelled()
            rc = play.poll()
            if rc is not None:
                break
            if time.monotonic() > deadline:
                raise MeasureError("pw-play did not finish in time")
            time.sleep(0.05)
        if rc != 0:
            raise _play_error(play)
        # A local player can finish while the receiver still has audio
        # queued. Extend capture only, keeping the excitation unchanged.
        tail = EXTRA_TAIL_S
        if pw_backend.is_network_node(_props(sink)):
            tail += NETWORK_BUFFER_S
        need = int((CAPTURE_LEAD_S + wav_duration_s + tail) * rate)
        cap.wait_frames(need, timeout=wav_duration_s + 60, cancel=cancel)
    finally:
        if play is not None and play.poll() is None:
            play.kill()
        cap.stop()
    if raw_dump_path is not None:
        import soundfile as sf
        sf.write(raw_dump_path, cap.data(), rate, subtype="FLOAT")
    return cap.data(), path_info


# --- sweep files ---------------------------------------------------------

def write_sweep_files(outdir, sweep, pre_s, post_s):
    import soundfile as sf
    pad0 = np.zeros(int(pre_s * sweep.fs))
    pad1 = np.zeros(int(post_s * sweep.fs))
    wav = os.path.join(outdir, "sweep.wav")
    sf.write(wav, np.concatenate([pad0, sweep.signal, pad1])
             .astype("float32"), sweep.fs, subtype="FLOAT")
    sf.write(os.path.join(outdir, "sweep-inverse.wav"),
             mc.inverse_sweep(sweep).astype("float32"), sweep.fs,
             subtype="FLOAT")
    with open(wav + ".json", "w") as f:
        json.dump({"n_samples": sweep.n_samples, "fs": sweep.fs,
                   "f_start": sweep.f_start, "f_end": sweep.f_end,
                   "level_dbfs": sweep.level_dbfs, "pre_silence_s": pre_s,
                   "post_silence_s": post_s}, f, indent=1)
    return wav


def save_take_wav(path, data, rate):
    import soundfile as sf
    sf.write(path, data.astype("float32"), rate, subtype="FLOAT")


def default_save_base():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    local = os.path.join(root, "tests", "fixtures-local")
    return local if os.path.isdir(local) else os.getcwd()


# --- session: the wizard-facing single-take API ---------------------------

DEBUG_RAW_ENV = "PDEQ_DEBUG_RAW"
