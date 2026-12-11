"""Prepare Sweep Limit in silence. Only a drag may start the noise."""
from contextlib import ExitStack
import fcntl
import math
import os
import select
import threading
import time
import uuid

import numpy as np

from . import measure_core as mc, pw_backend, sweep_io as io

SECONDS = 30
RATE = 48000


def pink_noise():
    """Equal energy per octave, with the RMS of the steady sweep.

    Project the peaks back into range, then restore the pink spectrum.
    Normalising arbitrary noise by its peak would make the reference
    much quieter than the sweep. This does not match narrow-band load.
    """
    # Repeat a periodic FFT block before fading its outer ends. Keep the
    # original spectrum and synthesis cost as the timeout grows.
    n = RATE * 10
    f = np.fft.rfftfreq(n, 1 / RATE)
    bins = (f >= 20) & (f <= 20000)
    amplitude = np.zeros_like(f)
    amplitude[bins] = 1 / np.sqrt(f[bins])
    rms = 10 ** (mc.SWEEP_LEVEL_DBFS / 20) / math.sqrt(2)
    amplitude *= rms * n / np.sqrt(2 * np.sum(amplitude ** 2))
    phase = np.random.default_rng(126).uniform(-np.pi, np.pi, len(f))
    for _ in range(24):
        samples = np.fft.irfft(amplitude * np.exp(1j * phase), n)
        if np.max(np.abs(samples)) < .98:
            break
        phase = np.angle(np.fft.rfft(np.clip(samples, -.82, .82)))
    else:
        raise io.RefusalError("Could not prepare the pink noise.")
    samples = np.resize(samples.astype("float32"), RATE * SECONDS)
    fade = np.sin(np.linspace(0, np.pi / 2, RATE // 25)) ** 2
    samples[:len(fade)] *= fade
    samples[-len(fade):] *= fade[::-1]
    return samples


class Preview:
    """The UI supplies positions. Only a verified position can be saved."""

    def __init__(self, name, device, output, *, noise=None, standby=False):
        self.noise = noise
        self.name = name
        self.device = device
        self.output = output
        self.deadline = time.monotonic() + SECONDS
        self.pressed = threading.Event()
        if not standby:
            self.pressed.set()
        self.stop = threading.Event()
        self.changed = threading.Event()
        self.ready = False
        self.player_id = None
        self.requested = 0
        self.sent = 0
        self.connected = False
        self.catching_up = False
        self.activation = threading.Event()
        self.node_name = "pde-measure-preview-" + uuid.uuid4().hex
        self.readback = ()
        self.released = 0

    def press(self):
        if self.ended() or self.pressed.is_set():
            return False
        # The idle timeout is separate from the user's full drag time.
        self.deadline = time.monotonic() + SECONDS
        self.pressed.set()
        self.changed.set()
        return True

    def remaining(self):
        return max(0., self.deadline - time.monotonic())

    def ended(self):
        return self.stop.is_set() or not self.remaining()

    def move(self, percent):
        position = max(0, min(100, int(percent)))
        if not self.pressed.is_set() or position == self.requested or self.ended():
            return
        self.requested = position
        if position:
            self.activation.set()
        self.changed.set()

    def finish(self, save=False):
        self.released = (self.requested if save and self.ready
                         and not self.catching_up and not self.ended() else 0)
        self.stop.set()
        self.activation.set()
        self.changed.set()

    def run(self):
        if self.ended():
            return 0
        back = pw_backend.backend()
        # Release stops the player immediately. Keep hardware checks active
        # for the chosen level until we restore the output.
        guard = io.SweepLimit(1., self.device, self.output,
                              lambda: self.ended() and not self.released)
        try:
            dump = io.pw_dump()
            sink = io.resolve_node(dump, self.name, "Audio/Sink")
            io.check_sink_identity(sink, dump)
            port = guard.port(sink, dump)
            with ExitStack() as session:
                self._listen(back, sink, port, guard, session)
                if self.released:
                    self._read_released_level(back, sink, port, guard)
        except io.MeasureCancelled:
            if not self.ended():
                raise
        return self.released

    def _read_released_level(self, back, sink, port, guard):
        # The player has exited. Keep the output claimed until the final
        # fader write is visible, including when release beat the writer.
        chosen = self.released
        deadline = time.monotonic() + back.SETTLE_TIMEOUT_S
        while self.released:
            try:
                # Check the held output before applying a queued last motion.
                reading = guard.verify(sink, port, self.sent / 100, preview=True)
            except io.VolumeMismatch:
                if time.monotonic() >= deadline:
                    raise
                continue
            if self.sent == chosen:
                self.readback = reading
                return
            if self.released:
                back.preview_volume(self.name, chosen / 100)
                self.sent = chosen

    def _confirm_start(self, sink, port, guard, timeout):
        deadline = time.monotonic() + timeout
        while not self.ended():
            graph = io._snapshot(owner=True)
            if (graph.measure == self.device
                    and not io.sink_volume_state(graph.dump, sink["id"])[2]):
                try:
                    guard.verify(sink, port, 0., preview=True, graph=graph)
                    if self._check_player(graph.dump, sink, starting=True):
                        return
                except io.VolumeMismatch:
                    if time.monotonic() >= deadline:
                        raise
            if time.monotonic() >= deadline:
                raise io.RefusalError("Cannot confirm the preview output is ready at zero with other playback muted.")
        raise io.MeasureCancelled()

    def _listen(self, back, sink, port, guard, session):
        # The player receives only silence until _stream verifies the
        # route, measurement mode and zero output level.
        if self.ended():
            return
        source, dest = os.pipe()
        try:
            with os.fdopen(source, "rb") as stream:
                # A default Linux pipe can queue hundreds of ms of silence.
                fcntl.fcntl(dest, fcntl.F_SETPIPE_SZ, 4096)
                play = back.preview_player(sink["id"], port, RATE, stream, self.node_name)
            self._stream(back, play, sink, port, guard, dest, session)
        finally:
            os.close(dest)

    def _stream(self, back, play, sink, port, guard, dest, session):
        # The watchdog must still stop playback if the reader, writer or
        # GTK blocks. Bound the pipe backlog and never block on a write.
        def feed():
            quiet = bytes(4096)
            offset = 0
            attack = None
            try:
                os.set_blocking(dest, False)
                poll = select.poll()
                poll.register(dest, select.POLLOUT)
                while not self.ended():
                    if not poll.poll(10):
                        continue
                    if self.ended():
                        break
                    level = self.sent
                    if level and offset < len(samples):
                        if attack is None:
                            # The hand can travel far while the output connects.
                            # Fade the first noise samples without slowing down
                            # the hardware fader. Allow 4 ms per initial percent.
                            frames = max(RATE // 25, RATE * 4 * level // 1000)
                            frames = min(frames, len(noise))
                            ramp = np.linspace(0., 1., frames, dtype="float32")
                            attack = memoryview(noise[:frames] * ramp).cast("B")
                        block = attack if offset < len(attack) else samples
                        offset += os.write(dest, block[offset:offset + len(quiet)])
                        if offset >= len(attack) and level == self.sent == self.requested:
                            self.catching_up = False
                    else:
                        os.write(dest, quiet)
            except OSError as exc:
                if not self.ended():
                    failures.append(exc)
            finally:
                self.stop.set()
                self.activation.set()
                self.changed.set()
                play.terminate(kill_after=.1)

        failures = []
        samples = None
        watchdog = threading.Thread(target=feed, daemon=True)
        try:
            watchdog.start()
        except BaseException:
            play.terminate(kill_after=.1)
            raise
        try:
            info = io.verify_path(sink, play, cancel=self.stop, node_name=self.node_name)
            volume = info["playback_stream"]["volume"]
            if volume is None or not math.isclose(volume, 1., abs_tol=.001):
                raise io.RefusalError("Cannot confirm pink noise stream volume.")
            noise = self.noise.result() if self.noise is not None else pink_noise()
            samples = memoryview(noise).cast("B")
            self.player_id = info["playback_stream"]["id"]
            self.connected = True
            # Keep sending zeros through the verified player. The first
            # movement takes the output from music, even on a busy sink.
            while not self.ended() and not self.activation.is_set():
                self.activation.wait(self.remaining())
            if self.ended():
                return

            def check(dump):
                if self.ended():
                    raise io.MeasureCancelled()
                if guard.port(sink, dump) != port:
                    raise io.RefusalError("The output layout changed. Check Sweep via.")
                if io.sink_volume_state(dump, sink["id"])[0] is None:
                    raise io.RefusalError("Cannot read the original output volume.")

            back.begin_preview(self.name, check, lambda: self._confirm_start(
                sink, port, guard, back.SETTLE_TIMEOUT_S))
            session.callback(back.moratorium_end)
            self.catching_up = True
            self.ready = True
            self._follow(back, play, sink, port, guard)
        finally:
            self.stop.set()
            watchdog.join()
            if failures:
                raise io.MeasureError("Pink noise playback interrupted: "
                                      + str(failures[0])) from failures[0]

    def _check_player(self, dump, sink, *, starting=False):
        stream = next((node for node in io._nodes(dump)
                       if node["id"] == self.player_id
                       and io._props(node).get("node.name") == self.node_name), None)
        targets = {b for a, b in io._links(dump) if a == self.player_id}
        if stream is None or targets != {sink["id"]}:
            raise io.RefusalError("Pink noise routing changed.")
        props = io.props_param(stream)
        volumes = props.get("channelVolumes") or []
        if (props.get("mute") or not (volumes or "volume" in props)
                or any(not math.isclose(v, 1., abs_tol=.001)
                       for v in [props.get("volume", 1.), *volumes])):
            raise io.RefusalError("Cannot confirm pink noise stream volume.")
        if any(not entry["prior_mute"] for entry in io.foreign_streams(dump, sink["id"])):
            if starting:
                return False  # The mute written during the claim is still settling.
            raise io.RefusalError("Another stream is playing on the preview output.")
        return True

    def _follow(self, back, play, sink, port, guard):
        # The regular set_volume queue defers all writes until the end of
        # a measurement. Pace its privileged preview equivalent here.
        turn = check = 0.
        future = None
        deadline = 0.
        levels = []
        while not self.ended():
            self.changed.clear()
            if play.poll() is not None:
                if self.ended():
                    break
                raise io.MeasureError("Pink noise playback ended early.")
            now = time.monotonic()
            if future is not None and future.done():
                graph = future.result()
                if self.player_id is not None:
                    self._check_player(graph.dump, sink)
                guard.verify_preview(sink, port, graph, levels)
                if len(levels) == 1:
                    check = now + (back.WRITE_PACE_S if self.pressed.is_set() else .2)
                future = None
            if future is not None and now >= deadline:
                raise io.RefusalError("Cannot confirm pink noise output.")
            if now >= turn and self.requested != self.sent:
                value = self.requested
                if self.ended():
                    break
                back.preview_volume(self.name, value / 100)
                self.sent = value
                if future is not None:
                    levels.append(value / 100)
                turn = time.monotonic() + back.WRITE_PACE_S
                check = 0.
            if self.ended():
                break
            if future is None and time.monotonic() >= check:
                levels = [self.sent / 100]
                deadline = time.monotonic() + back.SETTLE_TIMEOUT_S
                future = pw_backend.request_snapshot(owner=True)
                future.add_done_callback(lambda _: self.changed.set())
            wake = deadline if future is not None else check
            if self.requested != self.sent:
                wake = min(wake, turn)
            self.changed.wait(max(0., wake - time.monotonic()))
