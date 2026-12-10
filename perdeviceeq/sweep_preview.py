"""One held drag, one finite noise file and one claim on the sweep output."""
import math
import os
import tempfile
import threading
import time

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

    def __init__(self, name, device, output, *, noise=None):
        self.noise = noise
        self.name = name
        self.device = device
        self.output = output
        self.deadline = time.monotonic() + SECONDS
        self.stop = threading.Event()
        self.changed = threading.Event()
        self.ready = False
        self.pointer = 0
        self.requested = 0
        self.confirmed = 0
        self.readings = {}
        self.released = 0

    def remaining(self):
        return max(0., self.deadline - time.monotonic())

    def ended(self):
        return self.stop.is_set() or not self.remaining()

    def move(self, percent):
        # A jump or a slow server must not queue a climb after the
        # hand has stopped. A downward move has no rate limit.
        position = max(0, min(100, int(percent)))
        if position == self.pointer or self.ended():
            return
        if position < self.pointer:
            self.requested = min(position, self.confirmed)
        else:
            self.requested = min(position, self.confirmed + (4 if self.ready else 2))
        self.pointer = position
        self.changed.set()

    def finish(self, save=False, shown=100):
        if not save:
            self.released = 0
        elif not self.ended():
            self.released = min(shown, self.requested, self.confirmed)
        self.stop.set()
        self.changed.set()

    def run(self):
        if self.ended():
            return 0
        import soundfile as sf
        with tempfile.TemporaryDirectory(prefix="pde-limit-") as tmp:
            path = os.path.join(tmp, "preview.wav")
            samples = self.noise.result() if self.noise is not None else pink_noise()
            sf.write(path, samples, RATE, subtype="FLOAT")
            if self.ended():
                return 0
            dump = io.pw_dump()
            sink = io.resolve_node(dump, self.name, "Audio/Sink")
            io.check_sink_identity(sink, dump)
            guard = io.SweepLimit(1., self.device, self.output, self.ended)
            port = guard.port(sink, dump)
            back = pw_backend.backend()
            if io.sink_volume_state(dump, sink["id"])[0] is None:
                raise io.RefusalError("Cannot read the original output volume.")
            if self.ended():
                return 0
            back.moratorium_begin(self.name, 0., mute_others=True)
            try:
                if not self.ended():
                    self._listen(back, sink, port, path, guard)
            except io.MeasureCancelled:
                if not self.ended():
                    raise
            finally:
                back.moratorium_end()
        return self.released

    def _listen(self, back, sink, port, path, guard):
        # Start pinned at verified zero. The first nonzero hardware
        # write waits until the player itself is linked to this sink.
        guard.verify(sink, port, 0., preview=True)
        if self.ended():
            return
        play = back.play(sink["id"], path, channel_map=port)

        def silence():
            # Independent of the GTK clock and of any blocked server read.
            self.stop.wait(self.remaining())
            self.stop.set()
            play.terminate(kill_after=.1)

        watchdog = threading.Thread(target=silence, daemon=True)
        try:
            watchdog.start()
        except BaseException:
            play.terminate(kill_after=.1)
            raise
        try:
            info = io.verify_path(sink, play, cancel=self.stop)
            volume = info["playback_stream"]["volume"]
            if volume is None or not math.isclose(volume, 1., abs_tol=.001):
                raise io.RefusalError("Cannot confirm pink noise stream volume.")
            self.ready = True
            value = 0
            while not self.ended():
                # One fresh snapshot confirms the last write and checks
                # the route before the next. Recheck even while held.
                reading = guard.verify(sink, port, value / 100, preview=True)
                if self.ended():
                    break
                if play.poll() is not None:
                    raise io.MeasureError("Pink noise playback ended early.")
                if value != self.confirmed:
                    self.readings[value] = reading
                    self.confirmed = value
                self.changed.clear()
                value = self.requested
                if value == self.confirmed:
                    self.changed.wait(.05)
                elif not self.ended():
                    back.preview_volume(self.name, value / 100)
        finally:
            self.stop.set()
            watchdog.join()
