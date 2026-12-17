#!/usr/bin/env python3
"""Offline DSP core for the measurement wizard (ROADMAP Task 3, increment 1).

No GUI, no hardware: sweep -> impulse -> magnitude math, CI-testable against
pde_audit's biquad chains. Increment 2 adds the PipeWire front-end
(pw-play/pw-record, link-path verification, foreign-stream detection),
increment 3 the constrained fit, increment 4 the GTK wizard.

Method notes (worth not re-deriving):

- Excitation is a Farina exponential sine sweep at a FIXED -6 dBFS digital
  level. Level methodology: measure at the working listening level via the
  sink's own volume control, never bypass or normalize volumes; the actual
  sink/stream volumes are *recorded* in the result metadata instead.
- Deconvolution is a regularized spectral division by the FFT of the ACTUAL
  generated sweep (fades and all), not the analytic inverse: for the linear
  part this is exact within the sweep band, so the synthetic loop closes to
  numerical noise. The classic time-reversed analytic inverse
  (`inverse_sweep`) is still provided; increment 2 saves it next to the
  sweep wav for cross-checks against REW.
- Farina's property holds either way: harmonic distortion deconvolves to
  impulses BEFORE the linear IR (k-th harmonic at t = -L*ln k; ~0.55 s for
  the 2nd with the default sweep), so a window around the linear peak drops
  them.
- Every take is aligned by the peak of its OWN impulse and takes are averaged
  in magnitude (power/RMS) only. Playback (BT sink) and capture (USB mic)
  clocks are independent: vector/time-domain averaging is wrong by
  construction. Inter-take delay jitter > ~2 ms raises the ROADMAP BT
  warning; per-frequency magnitude spread across takes is stored alongside.
- A measurement is only interpretable against a known EQ state (Task 4
  lesson): it must run with our profile bypassed, and `eq_profile_state`
  must be filled by the caller. Increment 1 keeps the field as a stub, but
  the schema carries it from day one.
"""
import argparse
import base64
import json
import math
import sys
from dataclasses import dataclass
from datetime import datetime, timezone

import numpy as np
from scipy import signal as sg

# 128k samples, ~2.73 s @ 48 kHz. HALVED FROM 256k, and it costs
# nothing measurable: three takes a side on his monitors, same mic,
# same room, same fader, gave the same SNR (46-49 either way), the
# same THD at 1 kHz to a tenth, and a response inside the ordinary
# spread between reseatings -- 0.44 dB median against 0.48.
#
# What it BUYS is the reason. Farina's image of ratio r sits
# L*ln(r) before the linear IR, and L falls with the sweep, so a
# shorter sweep pulls every image closer and brings ratios the
# recording could not reach into view. At 256k even the fourth and
# fifth orders needed more lead than the take records and were
# silently skipped -- our "THD over orders 2..5" was really 2 and 3.
# At 128k with 1.1 s of lead the whole ladder to sixteen fits.
#
# And the take is 2.6 s shorter, which nobody will mourn.
DEFAULT_N = 131072
DEFAULT_FS = 48000

# THE LEAD BELONGS TO THE SWEEP, and it lives here so nobody can hold
# one without the other. The image of order k sits L*ln(k) before the
# linear IR, so the length and the silence in front of it are two
# halves of one decision: at 2.73 s the ladder to order forty needs
# 1.46 s of lead, while the old 5.46 s sweep would have needed 2.92.
#
# It had been declared in the session's config alone, and the tools
# that play their own sweeps each carried a literal 262144 instead --
# written when the sweep WAS that long and never revisited when it was
# halved. The cost was not the wasted seconds: a ladder's captures
# could not be read for the high-order group at all, because its one
# second of lead falls short of the 2.92 its own sweep demanded, and
# the field only found this out when the two measurements were finally
# asked to agree.
DEFAULT_PRE_SILENCE = 1.50
DEFAULT_POST_SILENCE = 0.5


def default_sweep(fs=None):
    """The sweep this project measures with. One place, so a tool and
    a take cannot drift apart."""
    return generate_sweep(DEFAULT_N, fs or DEFAULT_FS,
                          DEFAULT_F_START, DEFAULT_F_END)

SWEEP_LEVEL_DBFS = -6.0       # fixed digital sweep level, by protocol
DEFAULT_F_START = 20.0
DEFAULT_F_END = 20000.0
SNR_WARN_DB = 40.0
SWEEP_GAP_DB = 30.0           # minimum abrupt loss on both sides of a gap
SWEEP_TONE_FRACTION = .2      # minimum share of window energy in the excitation
SNR_HP_HZ = 20.0              # level stats ignore below the grid floor
JITTER_WARN_MS = 2.0          # ROADMAP Task 3 BT sanity threshold
BT_JITTER_WARNING = "wireless link unstable, HF may be unreliable"
SCHEMA = "pde-measurement"
SCHEMA_VERSION = 1


# --- excitation ------------------------------------------------------------

@dataclass
class Sweep:
    signal: np.ndarray        # float64, peak = 10**(level_dbfs/20)
    fs: int
    f_start: float
    f_end: float
    level_dbfs: float
    fade_in_samples: int = 0
    fade_out_samples: int = 0

    @property
    def n_samples(self):
        return len(self.signal)

    @property
    def duration_s(self):
        return self.n_samples / self.fs

    @property
    def sweep_rate_l(self):
        """Farina L = T / ln(f2/f1); k-th harmonic image sits at -L*ln k."""
        return self.duration_s / math.log(self.f_end / self.f_start)


def generate_sweep(n_samples=DEFAULT_N, fs=DEFAULT_FS, f_start=DEFAULT_F_START,
                   f_end=DEFAULT_F_END, fade_in_ms=30.0, fade_out_ms=10.0):
    """Farina log sweep at the fixed -6 dBFS digital level.

    Raised-cosine fades avoid on/off clicks; their spectral splash cancels in
    deconvolution because the division uses this exact signal.
    """
    t = np.arange(n_samples) / fs
    L = (n_samples / fs) / math.log(f_end / f_start)
    x = np.sin(2 * np.pi * f_start * L * (np.exp(t / L) - 1.0))
    n_in = int(round(fade_in_ms * fs / 1000))
    n_out = int(round(fade_out_ms * fs / 1000))
    if n_in:
        x[:n_in] *= 0.5 - 0.5 * np.cos(np.pi * np.arange(n_in) / n_in)
    if n_out:
        x[-n_out:] *= 0.5 + 0.5 * np.cos(np.pi * (np.arange(n_out) + 1) / n_out)
    return Sweep(10 ** (SWEEP_LEVEL_DBFS / 20) * x, fs, f_start, f_end,
                 SWEEP_LEVEL_DBFS, n_in, n_out)


def inverse_sweep(sweep):
    """Analytic Farina inverse: time-reversed sweep with an exponential
    amplitude envelope (-6 dB/oct overall), normalized so that convolving it
    with the sweep peaks at 1.0. Provided for REW cross-checks; the pipeline
    itself deconvolves by exact spectral division (see `deconvolve`)."""
    n = sweep.n_samples
    t = np.arange(n) / sweep.fs
    inv = sweep.signal[::-1] * np.exp(-t / sweep.sweep_rate_l)
    m = 2 * n
    ref = np.fft.irfft(np.fft.rfft(sweep.signal, m) * np.fft.rfft(inv, m), m)
    inv /= np.max(np.abs(ref))
    return inv


# --- recording -> impulse -> magnitude --------------------------------------

def _division_size(recorded, sweep):
    return 1 << (int(recorded + sweep.n_samples) - 1).bit_length()


def _division_filter(sweep, n_fft, reg):
    x = np.fft.rfft(sweep.signal, n_fft)
    px = np.abs(x) ** 2
    return np.conj(x), px + reg * px.max()


def _highpass(sweep, hz=None):
    if hz is None:
        hz = sweep.f_start / 4
    if hz:
        return sg.butter(4, hz, "highpass", fs=sweep.fs, output="sos")


def deconvolve(recording, sweep, reg=1e-8, hp_hz=None):
    """Recording -> full (circular) impulse response.

    Tikhonov-regularized division by the sweep spectrum: exact for the linear
    part in-band, bounded out-of-band. The linear IR lands at the system
    delay; distortion harmonics land ~L*ln(k) earlier (wrapping to the buffer
    end when the delay is short) and are removed by `extract_linear_ir`.
    hp_hz defaults to f_start/4 (0 disables the highpass).
    """
    rec = np.asarray(recording, dtype=float)
    sos = _highpass(sweep, hp_hz)
    if sos is not None:
        # Kill sub-band junk BEFORE the division, causally. Even-order
        # distortion carries a slow near-DC envelope term; left in, the
        # regularized division turns it into broadband time smear that leaks
        # through the IR window and tilts the low end by tenths of a dB.
        # A minimum-phase highpass rings only forward in time (window-safe;
        # a zero-phase gate on H was tried and its acausal LF ringing,
        # truncated by the window, cost ~0.35 dB at 40 Hz) and biases the
        # passband by < 1e-4 dB at 2*hp_hz. Real captures get DC/rumble
        # removal for free.
        rec = sg.sosfilt(sos, rec)
    n_fft = _division_size(len(rec), sweep)
    r = np.fft.rfft(rec, n_fft)
    numerator, denominator = _division_filter(sweep, n_fft, reg)
    h = r * numerator / denominator
    return np.fft.irfft(h, n_fft)


def correlation_peak(recording, sweep):
    """Alternative sweep onset for a band-limited response.

    The inverse filter can amplify out-of-band noise enough to hide a
    subwoofer's impulse. Correlation weights the frequencies present
    in the excitation. Search all lags so a truncated sweep cannot
    win by being forced into the available time.
    """
    if len(recording) < sweep.n_samples or not np.isfinite(recording).all():
        return None
    corr = sg.correlate(recording, sweep.signal, mode="full", method="fft")
    peak = int(np.argmax(np.abs(corr))) - (sweep.n_samples - 1)
    if 0 <= peak <= len(recording) - sweep.n_samples:
        return peak
    return None


def _ir_span(fs, pre_flat_ms, pre_taper_ms, post_ms):
    taper = round(pre_taper_ms * fs / 1000)
    pre = taper + round(pre_flat_ms * fs / 1000)
    return pre, round(post_ms * fs / 1000), taper


def extract_linear_ir(ir, fs, pre_flat_ms=10.0, pre_taper_ms=10.0,
                      post_ms=350.0, *, peak_index=None):
    """Window the linear impulse out of the deconvolution buffer.

    Aligned to this recording's impulse peak unless a correlation lag
    is supplied. The IR |max| of a resonant system lags the causal onset by
    milliseconds, so the window keeps full weight over pre_flat_ms BEFORE the
    peak and only tapers (half-Hann) further out, where a causal response is
    silent -- a taper touching the peak eats real onset energy and tilts the
    low end by ~0.4 dB. The whole pre region stays two orders of magnitude
    under the 2nd-harmonic offset (~548 ms for the default sweep), so
    Farina's pre-impulse distortion images are cut. Returns
    (windowed_ir, peak_index); the tail is half-Hann over the last fifth of
    post_ms.
    """
    ir = np.asarray(ir)
    peak = int(np.argmax(np.abs(ir))) if peak_index is None else peak_index
    pre, post, taper = _ir_span(fs, pre_flat_ms, pre_taper_ms, post_ms)
    seg = ir[(peak + np.arange(-pre, post)) % len(ir)].copy()
    if taper:
        seg[:taper] *= 0.5 - 0.5 * np.cos(np.pi * np.arange(taper) / taper)
    fall = max(1, post // 5)
    seg[-fall:] *= 0.5 + 0.5 * np.cos(np.pi * (np.arange(fall) + 1) / fall)
    return seg, peak


def _pack_f32(samples):
    # Split the text so the .pdeq preview never lays out a 95,000-character line.
    raw = np.asarray(samples, dtype="<f4").tobytes()
    text = base64.b64encode(raw).decode("ascii")
    return [text[i:i + 1024] for i in range(0, len(text), 1024)]


def _save_linear_ir(ir, peak, sweep, recorded, span, reg):
    """Keep the linear response before the magnitude window tapers it.

    At lag i the sweep needs samples [i, i + n) in the recording.
    Never offer a wrapped prefix or a zero-padded tail as decay.
    """
    pre, post, taper = span
    start = max(0, peak - pre)
    stop = min(peak + post, recorded - sweep.n_samples + 1)
    if not start <= peak < stop:
        return None
    # Keep quiet tails below the JSON curve rounding floor.
    return {"fs": int(sweep.fs), "lag": int(peak), "zero": int(peak - start),
            "count": int(stop - start), "reg": float(reg),
            "pre": pre, "post": post, "taper": taper,
            "f32le": _pack_f32(ir[start:stop])}


def linear_ir_samples(block):
    """Read an optional canvas or result IR. Time is (i - zero) / fs.

    Decode on demand. A missing or unreadable IR must not prevent a
    magnitude-only take from playing or fitting.
    """
    if not isinstance(block, dict):
        return None
    try:
        if any(type(block[k]) is not int for k in ("fs", "zero", "lag", "count")):
            return None
        if (block["fs"] <= 0 or not 0 <= block["zero"] < block["count"]
                or block["lag"] < block["zero"]):
            return None
        chunks = block["f32le"]
        if not isinstance(chunks, list):
            return None
        raw = base64.b64decode("".join(chunks), validate=True)
        samples = np.frombuffer(raw, dtype="<f4")
        if len(samples) == block["count"] and np.isfinite(samples).all():
            return samples
    except (KeyError, TypeError, ValueError):
        pass
    return None


GRID_F_LO, GRID_F_HI, GRID_PPO = 20.0, 20000.0, 96   # the analysis grid


def log_grid(f_lo=GRID_F_LO, f_hi=GRID_F_HI, ppo=GRID_PPO):
    """Uniform-in-log2 frequency grid, `ppo` points per octave."""
    n = int(round(math.log2(f_hi / f_lo) * ppo)) + 1
    return f_lo * 2.0 ** (np.arange(n) / ppo)


def ir_to_magnitude(ir_seg, fs, freqs):
    """Windowed IR -> magnitude (dB) sampled on `freqs` (log-f interp)."""
    n_fft = 2 ** (int(math.ceil(math.log2(len(ir_seg)))) + 3)
    mag = np.abs(np.fft.rfft(ir_seg, n_fft))
    f_lin = np.fft.rfftfreq(n_fft, 1.0 / fs)
    db = 20 * np.log10(np.maximum(mag, 1e-12))
    return np.interp(np.log(freqs), np.log(f_lin[1:]), db[1:])


def smooth_fractional_octave(mag_db, ppo, fraction=6):
    """1/`fraction`-octave box smoothing in the POWER domain on a uniform-log
    grid (`ppo` points/octave). Psychoacoustic (variable-window) smoothing is
    a later refinement; fraction=None/0 returns the input unchanged."""
    mag_db = np.asarray(mag_db, dtype=float)
    if not fraction:
        return mag_db.copy()
    half = max(1, int(round(ppo / (2 * fraction))))
    p = np.pad(10 ** (mag_db / 10), half, mode="edge")
    ker = np.full(2 * half + 1, 1.0 / (2 * half + 1))
    return 10 * np.log10(np.convolve(p, ker, mode="valid"))


# --- mic calibration ---------------------------------------------------------

def load_mic_cal(path):
    """Read miniDSP/REW `freq dB [phase]` or Earthworks ECF `freq, dB` rows."""
    fr, db = [], []
    with open(path) as f:
        for line in f:
            parts = line.split()
            if parts and "," in parts[0]:
                parts = line.split(",", 2)
            if len(parts) < 2:
                continue
            try:
                freq, gain = float(parts[0]), float(parts[1])
            except ValueError:
                continue
            fr.append(freq)
            db.append(gain)
    if len(fr) < 2:
        raise ValueError(f"{path}: no parsable 'freq dB' rows")
    order = np.argsort(fr)
    return np.asarray(fr)[order], np.asarray(db)[order]


def apply_mic_cal(freqs, mag_db, cal_freq, cal_db):
    """Subtract the mic's own response (log-f interp, edge values held)."""
    return np.asarray(mag_db) - np.interp(np.log(freqs), np.log(cal_freq),
                                          cal_db)


# --- SNR ---------------------------------------------------------------------

def band_rms(seg, fs, hp_hz=SNR_HP_HZ):
    """RMS of `seg` with DC and sub-`hp_hz` drift taken out first.

    A capture chain can park a long way off zero: a C-Media dongle here
    sits ~613 LSB high, which is -34.6 dBFS of pure DC, and a sealed
    coupler adds slow pressure wander on top of it. A broadband RMS
    counts both as noise and understates SNR by tens of dB -- the same
    rig reads -34.6 dBFS raw and -82 dBFS above 20 Hz. Neither term
    lives in a band the grid covers, so high-passing at the grid floor
    leaves the measured band untouched.
    """
    seg = np.asarray(seg, dtype=float)
    if seg.size == 0:
        return 0.0
    seg = seg - float(seg.mean())
    nyq = 0.5 * fs
    if 0.0 < hp_hz < nyq:
        sos = sg.butter(2, hp_hz / nyq, btype="highpass", output="sos")
        if seg.size > 3 * (2 * sos.shape[0] + 1):
            seg = sg.sosfiltfilt(sos, seg)
    return math.sqrt(float(np.mean(seg ** 2)))


NOISE_GUARD_MS = 50.


def _zero_runs(x, minimum):
    """Half-open intervals of consecutive exact zeros in one channel."""
    edges = np.flatnonzero(np.diff(np.r_[False, x == 0, False])).reshape(-1, 2)
    return edges[edges[:, 1] - edges[:, 0] >= minimum]


def _pre_sweep_noise(recording, peak, sweep):
    """Measure the microphone power spectrum before the aligned sweep.

    Use the last second of recorded background, skipping start-up padding
    and keeping the same guard as the broadband SNR. End-align up to seven
    whole, half-overlapping 250 ms Hann segments. At 48 kHz their noise
    bandwidth is 6 Hz, narrower than a 1/12 octave even at 125 Hz.
    """
    fs = int(sweep.fs)
    stop = int(peak) - int(NOISE_GUARD_MS * fs / 1000)
    hop = round(fs / 8)
    if hop < 2 or not 2 * hop <= stop <= len(recording):
        return None
    x = np.asarray(recording[max(0, stop - 8 * hop):stop], float)
    # A muted stretch cannot stand in for microphone noise. Only use
    # complete segments after the last run of at least 10 ms of zeros.
    gaps = _zero_runs(x, round(.01 * fs))
    if len(gaps):
        x = x[gaps[-1, 1]:]
    n = len(x) // hop * hop
    if n < 2 * hop:
        return None
    x = x[-n:]
    if not np.isfinite(x).all() or np.max(np.abs(x)) >= 1 or np.ptp(x) == 0:
        return None
    _, psd = sg.welch(x, fs, window="hann", nperseg=2 * hop, noverlap=hop,
                      detrend="constant", scaling="density")
    # Keep the one-sided density (full scale squared per Hz), never raw
    # microphone audio. Store enough to reconstruct this sweep's inverse
    # even when the file is opened under different measurement settings.
    if not np.any(psd.astype("<f4") > 0):
        return None
    return {"method": "welch-hann", "fs": fs, "start": stop - n, "count": n,
            "segment": 2 * hop, "sweep_samples": int(sweep.n_samples),
            "n_fft": _division_size(len(recording), sweep),
            "level_dbfs": float(sweep.level_dbfs),
            "f_start": float(sweep.f_start), "f_end": float(sweep.f_end),
            "fade_in": int(sweep.fade_in_samples), "fade_out": int(sweep.fade_out_samples),
            "psd_f32le": _pack_f32(psd)}


def estimate_snr(recording, peak_index, sweep, guard_ms=NOISE_GUARD_MS,
                 min_noise_ms=100.0):
    """Noise floor from the pre-sweep silence vs in-sweep signal RMS.

    `peak_index` (linear-IR position from `extract_linear_ir`) doubles as the
    sweep onset in the recording. Both windows go through `band_rms`, so
    the numbers describe the measured band and not the capture chain's
    DC. Returns (snr_db, signal_dbfs, noise_dbfs); all None when the
    recording has no usable pre-roll.
    """
    rec = np.asarray(recording, dtype=float)
    fs = sweep.fs
    stop = peak_index - int(guard_ms * fs / 1000)
    lead = rec[:max(0, stop)]
    if lead.size and lead[0] == 0:
        # The jump from start-up padding to a DC offset rings through
        # the high-pass. Keep every live sample, including early bursts.
        # argmax returns 0 for an entirely silent digital loopback.
        lead = lead[np.argmax(lead != 0):]
    if lead.size < max(1, int(min_noise_ms * fs / 1000)):
        return None, None, None
    noise = band_rms(lead, fs)
    s1 = min(len(rec), peak_index + sweep.n_samples)
    sig = band_rms(rec[peak_index:s1], fs)
    sig_db = 20 * math.log10(sig) if sig > 0 else float("-inf")
    noise_db = 20 * math.log10(noise) if noise > 0 else float("-inf")
    snr = sig_db - noise_db
    return snr, sig_db, noise_db


def _sweep_phasor(sweep, samples):
    """Both quadratures of the excitation at aligned sample indices."""
    rate = sweep.sweep_rate_l
    phase = 2 * np.pi * sweep.f_start * rate * np.expm1(samples / sweep.fs / rate)
    return np.exp(1j * phase)


def sweep_matches(active, sweep):
    """Count windows following the excitation in an aligned recording.

    Check every 5% of the sweep after the first 10% (about half an
    octave apart for 20 Hz to 20 kHz). Project onto both quadratures
    of the local chirp so phase shifts do not cancel the match.
    A fixed tone can coincide briefly. A burst can raise the RMS
    throughout the sweep without following its frequency at all.
    """
    fs, n = sweep.fs, sweep.n_samples
    if len(active) != n:
        return 0
    rate = sweep.sweep_rate_l
    hits = 0
    low, high = 0., math.inf
    for i in range(2, 20):
        mid = i * n // 20
        freq = sweep.f_start * math.exp(mid / (fs * rate))
        # About six periods. Keep the windows disjoint and short
        # enough to tolerate room reflections and clock drift.
        half = min(n // 40, round(fs * min(.05, max(.0075, 3 / freq))))
        if half <= 0 or 2 * half * freq < 3 * fs:
            continue
        left, right = mid - half, mid + half
        y = active[left:right]
        y = y - y.mean()
        power = y @ y
        # A matched sinusoid puts about N² A² / 4 in this projection
        # and N A² / 2 in the window. Require a fifth of its energy.
        match = y @ _sweep_phasor(sweep, np.arange(left, right))
        if 2 * abs(match)**2 > SWEEP_TONE_FRACTION * len(y) * power:
            hits += 1
            # A narrow custom sweep can keep a fixed tone in several
            # successive windows. Count only if no single frequency
            # fits all matches within one bin of each window.
            width = fs / len(y)
            low, high = max(low, freq - width), min(high, freq + width)
    return hits if low > high else 0


def sweep_zero_block(active, fs):
    """Start and length of the first digital gap in an aligned mono sweep.

    A capture can lose a whole block even in a fade where the RMS test
    has no two flanks to compare. Count only zeros inside the sweep.
    """
    flank = max(1, round(.00025 * fs))
    for start, stop in _zero_runs(active, math.ceil(.002 * fs)):
        # A quantized fade or subwoofer stop band can end with only
        # 0 and +/- one LSB. Look for more than one nonzero magnitude
        # next to the gap, even if only one side is available.
        near = np.concatenate((active[max(0, start - flank):start],
                               active[stop:stop + flank]))
        levels = np.abs(near[near != 0])
        if levels.size and np.ptp(levels) > 0:
            return int(start), int(stop - start)
    return None


def sweep_gap_score(active, fs, *, fullscale=None):
    """Strongest short interruption in an aligned mono sweep.

    Return the contrast in dB and the centre sample of its quiet window.
    A 3.25 ms interruption left less than 2 ms of quiet between the
    transients. The 1.5 ms window catches it while the longer windows
    cover missing blocks. A lightly clipped bass cycle can stay at
    full scale for a few ms. Leave those short plateaus to the
    existing clipping checks in the search, base pair and replay.
    """
    return max(_gap_at_scale(active, max(1, round(hop_ms * fs / 1000)),
                             fullscale if hop_ms < 1 else None)
               for hop_ms in (.25, .5, 1, 2, 4))


def sweep_jump(active, fs):
    """First sample after a sharp splice, or None.

    A missing block can join two loud parts of the sweep without a
    quiet interval. Look for an isolated step over four times the
    steepest slope in the surrounding 2 ms on each side. Ordinary
    high-frequency cycles also have steep slopes, but they recur.
    Ignore steps below one percent of the sweep peak.
    """
    span = max(1, round(.002 * fs))
    steps = np.abs(np.diff(active))
    if len(steps) <= 2 * span:
        return None
    peaks = np.lib.stride_tricks.sliding_window_view(steps, span).max(axis=1)
    # Exclude the candidate step itself from both neighbourhoods.
    sides = np.maximum(peaks[:-span-1], peaks[span+1:])
    middle = steps[span:-span]
    jumps = np.flatnonzero((middle > 4 * sides) &
                           (middle > .01 * np.max(np.abs(active))))
    return int(jumps[0]) + span + 1 if jumps.size else None


def _repeated_bend(curvature, pos, lag, sweep):
    """Does the same bend recur at the same phase on three nearby cycles?"""
    # On a log sweep, one cycle is not a fixed number of samples.
    # Invert f_start * L * (exp(t / L) - 1) at the neighbouring phases.
    scale = sweep.fs * sweep.sweep_rate_l
    phase = math.exp(pos / scale)
    step = 1 / (sweep.f_start * sweep.sweep_rate_l)
    half = max(1, round(.00025 * sweep.fs))
    start = pos - lag - half
    ref = curvature[start:start + 2 * half + 1]
    energy = ref @ ref
    # Accept matches on either side: a real splice in the next cycle
    # must not turn earlier, intact cycles into the reported fault.
    matches = 0
    for k in (-1, 1, -2, 2, -3, 3):
        if phase + k * step < 1:
            continue
        at = scale * math.log(phase + k * step) - lag - half
        if at < 0 or at + len(ref) >= len(curvature):
            continue
        # Interpolate at the predicted phase. Searching for the best
        # shift here would let short skips masquerade as normal cycles.
        frac = at - int(at)
        window = curvature[int(at):int(at) + len(ref) + 1]
        other = (1 - frac) * window[:-1] + frac * window[1:]
        # Require the same sign, shape and size: squared error at
        # most 4% of the two windows' total energy.
        if 2 * (other @ ref) >= .96 * (energy + other @ other):
            matches += 1
            if matches == 3:
                return True
    return False


def sweep_bass_jump(active, sweep):
    """Find a splice smeared over several samples in the bass.

    The transducer can turn a phase jump into several steep slopes.
    No single step stands out. Compare the change of slope across
    about 60 us with both neighbouring 2 ms stretches, leaving half
    a millisecond on either side for the transient. At 250 Hz each
    stretch already spans half a cycle.
    """
    fs = sweep.fs
    lag = max(1, round(fs / 16000))
    guard = round(.0005 * fs)
    span = max(1, round(.002 * fs))
    margin = span + guard
    end = int(fs * sweep.sweep_rate_l * math.log(250 / sweep.f_start))
    if min(end, len(active)) <= 2 * (margin + lag):
        return None
    bass = active[:end]
    slope = bass[lag:] - bass[:-lag]
    curvature = slope[lag:] - slope[:-lag]
    bend = np.abs(curvature)
    # A clipped sine changes slope abruptly, but by no more than
    # the slope leading into the flat top. Require both a large
    # change and a fivefold excess over the local curvature.
    steep = np.maximum(np.abs(slope[:-lag]), np.abs(slope[lag:]))
    limit = np.maximum(1.5 * steep, 5 * bend)
    windows = np.lib.stride_tricks.sliding_window_view
    peaks = windows(limit, span).max(axis=1)
    offset = span + 2 * guard + 1
    sides = np.maximum(peaks[:-offset], peaks[offset:])
    middle = bend[margin:-margin]
    edges = np.flatnonzero((middle > sides) & (middle > .01 * np.ptp(active)))
    if not edges.size:
        return None
    # Severe clipping can put the entire crossing between two flat
    # plateaus inside the guard. Look for an actual swing above the
    # local noise on at least one side (a dropout can mute the other).
    frames = windows(bass, span)
    left = np.ptp(frames[edges + lag], axis=1)
    right = np.ptp(frames[edges + lag + offset], axis=1)
    jumps = edges[np.maximum(left, right) > sides[edges]]
    # A nonlinear response can have a sharp bend once per period,
    # outside the 2 ms neighbourhoods. Keep looking for isolated splices.
    for edge in jumps:
        pos = int(edge) + margin + lag
        if not _repeated_bend(curvature, pos, lag, sweep):
            return pos
    return None


def _gap_contrast(levels, centres, span, guard=0):
    """Drop in dB relative to both sides, leaving guard hops for transients."""
    db = 20 * np.log10(np.maximum(levels, 1e-12))

    def flank(side):
        # A smooth acoustic null can be 30 dB below both distant flanks.
        # Discount the slope that continues outside the immediate drop.
        near = db[centres + side * (span + guard)]
        far = db[centres + side * (2 * span + guard)]
        return near - np.abs(far - near)

    return np.minimum(flank(-1), flank(1)) - db[centres]


def _gap_at_scale(active, hop, fullscale=None):
    """Compare one window with the next two windows on either side."""
    span = 6                         # six hops per window (1.5 to 24 ms)
    width = span * hop
    if len(active) < 5 * width:
        return 0., 0
    frames = np.lib.stride_tricks.sliding_window_view(active, width)[::hop]
    # A muted output can still leave DC on the input.
    rms = frames.std(axis=1, dtype=np.float64)
    centres = np.arange(2 * span, len(rms) - 2 * span)
    score = _gap_contrast(rms, centres, span)
    if fullscale is not None:
        # Ignore only the flat top itself. A separate gap still counts.
        score[np.abs(frames[centres, width // 2]) >= fullscale] = 0.
    i = int(score.argmax())
    return float(score[i]), int(centres[i]) * hop + width // 2


def sweep_tone_gap(active, sweep, *, fullscale=None):
    """Centre sample of a brief loss of the sweep tone, or None.

    An interruption near 19 kHz left just 0.83 ms between transients.
    The mic still heard background in that window. Look for a tenfold
    drop in RMS and require the full 30 dB drop in the excitation
    itself. Restrict the test to windows with at least four cycles.
    """
    fs = sweep.fs
    hop = max(1, round(.000125 * fs))
    span, guard = 6, 3               # 0.75 ms window, half a window each side
    width = span * hop
    first = max(0, math.ceil(fs * sweep.sweep_rate_l
                             * math.log(4 * fs / (width * sweep.f_start))))
    margin = 2 * span + guard
    if len(active) - first < width + 2 * margin * hop:
        return None
    windows = np.lib.stride_tricks.sliding_window_view
    frames = windows(active[first:], width)[::hop]
    centres = np.arange(margin, len(frames) - margin)
    rms = frames.std(axis=1, dtype=np.float64)
    # Quantization in a stop band can leave just a few isolated bits.
    # A tenfold drop must start above 1% of the sweep's half-range.
    rms = np.maximum(rms, .001 * np.ptp(active) / 2)
    centres = centres[_gap_contrast(rms, centres, span, guard) >= 20.]
    if fullscale is not None:
        centres = centres[np.abs(frames[centres, width // 2]) < fullscale]
    if not centres.size:
        return None

    ref = _sweep_phasor(sweep, np.arange(first, len(active)))
    ac = frames - frames.mean(axis=1, keepdims=True)
    tone = np.abs(np.einsum("ij,ij->i", ac, windows(ref, width)[::hop]))
    # A pause in unrelated sound can pass the RMS test. Require the
    # same evidence as sweep_matches on both sides of the gap.
    heard = 2 * tone**2 > SWEEP_TONE_FRACTION * (width * rms)**2
    offset = span + guard
    centres = centres[heard[centres - offset] & heard[centres + offset]]
    if not centres.size:
        return None
    score = _gap_contrast(tone, centres, span, guard)
    i = int(score.argmax())
    if score[i] >= SWEEP_GAP_DB:
        return first + int(centres[i]) * hop + width // 2
    return None


# --- takes, averaging, result ------------------------------------------------

@dataclass
class Take:
    freq: np.ndarray
    mag_db: np.ndarray        # raw magnitude on the grid, no cal, no smoothing
    delay_ms: float           # linear-IR peak position in the recording
    snr_db: object
    signal_dbfs: object
    noise_dbfs: object
    h2_db: object = None      # 2nd-harmonic level re fundamental (dB),
    #                           NaN where the sweep cannot testify
    h3_db: object = None      # 3rd ditto
    thd_db: object = None     # power sum of harmonics 2..5, same axis
    thd_noise_db: object = None  # the floor of the same measurement
    hohd_db: object = None    # harmonics of order 8..40 as one group
    hohd_floor_db: object = None  # and the same window from the IR's
    #                            tail: zero margin means nothing there
    linear_ir: dict = None


def extract_harmonics(ir, sweep, freqs, peak, main_mag_db,
                      ks=(2, 3, 4, 5)):
    """Farina's free confession: the k-th harmonic of the exponential
    sweep deconvolves to an impulse at -L*ln(k) BEFORE the linear IR.
    Window each image (half-width 0.45x the gap to its nearest
    neighbour, Hann), read its spectrum at k*f with the same grid
    machinery as the fundamental, and the ratio to the linear
    magnitude at f IS the harmonic level at fundamental f. Costs no
    field seconds -- the images sit in every take already; only the
    math was being thrown away.

    Returns (h2_db, h3_db, thd_db, noise_db) arrays on `freqs`,
    NaN where the sweep cannot testify (k*f beyond the sweep's top
    or Nyquist guard, or the image window off the recording);
    (None, None, None, None) when no image is extractable at all.
    THD is the power sum over the available orders. noise_db is
    the floor of the SAME measurement: for each order a window of
    the image's own length, taken from the quiet land BEFORE the
    earliest image, read with the same spectrum machinery at k*f
    and ratioed to the same fundamental -- then power-summed like
    the THD itself. A reading within a few dB of this line is the
    instrument speaking, not the device; the field corpse was a
    quiet run whose mid-band THD stopped following the drive
    because it had landed on this very floor, invisibly.
    invisibly."""

    fs = sweep.fs
    L = sweep.sweep_rate_l
    fmax_img = min(sweep.f_end, 0.45 * fs)
    freqs = np.asarray(freqs, float)
    main = np.asarray(main_mag_db, float)
    quiet_end = peak - int(round((L * math.log(max(ks))
                                  + 0.05) * fs))
    ratios, floors = {}, {}
    for k in ks:
        center = peak - int(round(L * math.log(k) * fs))
        d_lo = math.log((k + 1) / k)
        d_hi = math.log(k / (k - 1)) if k > 2 else math.log(2.0)
        half = int(0.45 * min(d_lo, d_hi) * L * fs)
        if center - half <= 0 or half < 8:
            continue
        seg = np.array(ir[center - half:center + half + 1], float)
        seg *= np.hanning(len(seg))
        valid = (freqs * k) < fmax_img
        if not np.any(valid):
            continue
        m = ir_to_magnitude(seg, fs, freqs[valid] * k)
        r = np.full(len(freqs), np.nan)
        r[valid] = m - main[valid]
        ratios[k] = r
        # the quiet land can be shorter than the image's own
        # window (the real rig leaves ~0.26 s before the k=5
        # image); a white-noise floor read with a shrunken
        # window corrects exactly by 10*log10(W/W_used)
        lo_q = int(0.02 * fs)
        avail = (quiet_end - lo_q) // 2
        h_use = min(half, avail)
        if h_use >= int(0.008 * fs):
            n_c = quiet_end - h_use
            nseg = np.array(ir[n_c - h_use:n_c + h_use + 1],
                            float)
            nseg *= np.hanning(len(nseg))
            nm = ir_to_magnitude(nseg, fs, freqs[valid] * k)
            nm += 10.0 * math.log10(half / max(h_use, 1))
            nr = np.full(len(freqs), np.nan)
            nr[valid] = nm - main[valid]
            floors[k] = nr

    def psum(d):
        if not d:
            return None
        stack = np.array(list(d.values()))
        with np.errstate(all="ignore"):
            p = np.nansum(10.0 ** (stack / 10.0), axis=0)
            cnt = np.sum(np.isfinite(stack), axis=0)
            return np.where(cnt > 0,
                            10.0 * np.log10(
                                np.maximum(p, 1e-30)),
                            np.nan)
    if not ratios:
        return None, None, None, None
    return (ratios.get(2), ratios.get(3), psum(ratios),
            psum(floors))


# THE HIGH-ORDER GROUP, read by ORDER rather than by a band of
# frequencies. A defect -- a rubbing coil, a buzzing joint, a vent
# letting go -- puts its energy into harmonics far above the fifth,
# where the driver's own honest nonlinearity has long since died
# away. Those orders cannot be separated from each other in a room
# (image k sits L*ln(k) before the linear IR, so neighbours crowd as
# L/k while the room's tail runs for hundreds of ms), and they do not
# need to be: the whole stretch between the images of order 8 and
# order 40 is read as one, and nothing but multiples of the tone can
# land there -- a room's reflections have no reason to fall on
# L*ln(k).
#
# HIS THREE RIGS, three takes each, margin over the floor below:
#
#                              25    32    40    50    63 Hz
#     iLoud, port open        9.8  23.5  20.1  18.9  22.6
#     iLoud, port PLUGGED    -2.0  11.1  -1.8  -4.3   9.1
#     Adam D3V                1.1  -1.3   4.6  -2.0   3.2
#
# The Adams purr and read zero. The iLoud chuffs and reads twenty. A
# rag in its port takes it back to zero. The line is not a taste and
# not a number from anyone's collection: it is ZERO, where the
# reading rises out of the same measurement's own noise, exactly as
# thd_noise_db serves thd_db.
HOHD_ORDERS = (8.0, 40.0)

# ABOVE THE BASS THIS QUANTITY SAYS NOTHING, and a direct look at a
# capture was needed to see it. Read against the music where the
# rubbish LANDS -- eighteen times the drive -- a drive of 600 Hz puts
# that band at 11 kHz, where a loudspeaker in a room has almost
# nothing: the divisor collapses and the reading soars on emptiness.
# His iLoud read +19 dB at 613 Hz while the capture at that moment
# holds -60 there, and the energy near 613 appears while the sweep is
# at 25-33 Hz -- its own eighteenth multiple, which is the thing this
# measure is actually for.
#
# 150 Hz is FROM HIS COLLECTION, NOT FROM PHYSICS, and is written
# down so nobody mistakes it for a law: every rig of his that shows
# anything -- the subwoofer, the AXON, the iLoud -- is marked between
# 20 and 105 Hz and falls away above that, which is also the region a
# floor can act in at all.
HOHD_TOP_DRIVE_HZ = 150.0


def high_order_group(ir, sweep, freqs, peak, main_mag_db,
                     orders=HOHD_ORDERS):
    """Harmonics of order 8..40 as one group, and the same window
    read from the IR's tail as its floor.

    Returns (db, floor_db) against the fundamental, or (None, None)
    when the stretch runs off the recording. The floor comes from
    AFTER the linear IR has decayed rather than from the quiet land
    before the images: at these orders the group begins 0.64 s ahead
    of the linear IR on the shipped sweep, and no take records that
    far back.
    """
    k_lo, k_hi = float(min(orders)), float(max(orders))
    L, fs = sweep.sweep_rate_l, float(sweep.fs)
    a = peak - int(round(L * math.log(k_hi) * fs))
    b = peak - int(round(L * math.log(k_lo) * fs))
    if a <= 0 or b <= a + 32:
        return None, None
    n = b - a + 1
    w = np.hanning(n)
    k_mid = math.sqrt(k_lo * k_hi)
    f = np.asarray(freqs, float)
    main = np.asarray(main_mag_db, float)
    ok = f * k_mid < min(sweep.f_end, 0.45 * fs)
    if not ok.any():
        return None, None
    ir = np.asarray(ir, float)
    m = ir_to_magnitude(ir[a:b + 1] * w, sweep.fs, f[ok] * k_mid)
    val = np.full(len(f), np.nan)
    val[ok] = m - main[ok]
    t0 = peak + int(0.6 * fs)
    if t0 + n >= len(ir):
        return val, None
    flo = np.full(len(f), np.nan)
    mq = ir_to_magnitude(ir[t0:t0 + n] * w, sweep.fs, f[ok] * k_mid)
    flo[ok] = mq - main[ok]
    return val, flo


def analyze_take(recording, sweep, freqs, pre_flat_ms=10.0,
                 pre_taper_ms=10.0, post_ms=350.0, reg=1e-8, *, peak_index=None,
                 keep_ir=False):
    """One recording of one sweep -> raw magnitude curve + per-take stats."""
    ir = deconvolve(recording, sweep, reg)
    seg, peak = extract_linear_ir(ir, sweep.fs, pre_flat_ms, pre_taper_ms,
                                  post_ms, peak_index=peak_index)
    mag = ir_to_magnitude(seg, sweep.fs, freqs)
    snr, sig_db, noise_db = estimate_snr(recording, peak, sweep)
    h2, h3, thd, nfl = extract_harmonics(ir, sweep, freqs, peak, mag)
    hi, hi_floor = high_order_group(ir, sweep, freqs, peak, mag)
    linear = None
    if keep_ir:
        span = _ir_span(sweep.fs, pre_flat_ms, pre_taper_ms, post_ms)
        linear = _save_linear_ir(ir, peak, sweep, len(recording), span, reg)
        if linear is not None:
            noise = _pre_sweep_noise(recording, peak, sweep)
            if noise is not None:
                linear["pre_sweep_noise"] = noise
    return Take(freqs, mag, 1000.0 * peak / sweep.fs, snr, sig_db, noise_db,
                h2_db=h2, h3_db=h3, thd_db=thd, thd_noise_db=nfl,
                hohd_db=hi, hohd_floor_db=hi_floor, linear_ir=linear)


def average_takes(takes):
    """Magnitude-only (power/RMS) average + per-frequency spread (dB std,
    ddof=1). Items are Take-likes (anything with .mag_db) or bare
    magnitude arrays -- the session passes gain-compensated arrays.
    Alignment is inherent: each take was windowed around its own
    impulse peak. Returns (avg_db, spread_db_or_None)."""
    mags = np.vstack([getattr(t, "mag_db", t) for t in takes])
    avg = 10 * np.log10(np.mean(10 ** (mags / 10), axis=0))
    spread = mags.std(axis=0, ddof=1) if len(takes) > 1 else None
    return avg, spread


def process_takes(recordings, sweep, cal=None, smoothing_fraction=6,
                  f_lo=GRID_F_LO, f_hi=GRID_F_HI, ppo=GRID_PPO,
                  pre_flat_ms=10.0,
                  pre_taper_ms=10.0, post_ms=350.0, reg=1e-8, device=None, rig=None, mic=None, cal_file=None,
                  sink_api=None, eq_profile_state=None, levels=None,
                  path_clean=None, foreign_streams=None, *, linear_irs=None):
    """Full offline pipeline: N recordings of the same sweep -> result dict.

    When the session matches gains before averaging, it supplies the
    original `linear_irs` in recording order at their measured levels.

    `cal` is a path or a (freq, db) pair; both raw and smoothed output curves
    are cal-corrected ("raw" = unsmoothed). The increment-2 metadata
    (`device`, `eq_profile_state`, `levels`, `path_clean`, `foreign_streams`)
    is carried as stubs so the schema never has to migrate:
    - eq_profile_state: the measurement MUST run with our profile bypassed
      and the state pinned (a capture against an unknown EQ state is
      archaeology, Task 4 lesson);
    - levels: sink volume, sweep-stream volume, fixed digital sweep level
      (measure at the working listening level via the sink's own control);
    - path_clean: link-path verification verdict + unidentified nodes between
      the sweep stream and the device;
    - foreign_streams: other streams on the sink at measure time (increment 2
      refuses to start when non-empty; muting them is opt-in only).
    """
    freqs = log_grid(f_lo, f_hi, ppo)
    if isinstance(cal, str):
        cal_file = cal_file or cal
        cal = load_mic_cal(cal)
    takes = [analyze_take(r, sweep, freqs, pre_flat_ms, pre_taper_ms,
                          post_ms, reg, keep_ir=linear_irs is None)
             for r in recordings]
    if linear_irs is None:
        linear_irs = [t.linear_ir for t in takes]
    elif len(linear_irs) != len(takes):
        raise ValueError("one impulse response per recording required")
    avg, spread = average_takes(takes)
    uncal = np.asarray(avg).copy()          # before any cal: lets a different
    #                                         cal (HEQ/IDF/RAW/HPN) be applied
    #                                         later without re-measuring
    if cal is not None:
        avg = apply_mic_cal(freqs, avg, cal[0], cal[1])
    smoothed = smooth_fractional_octave(avg, ppo, smoothing_fraction)

    delays = [t.delay_ms for t in takes]
    jitter = max(delays) - min(delays) if len(takes) > 1 else 0.0
    snrs = [t.snr_db for t in takes]
    known_snrs = [s for s in snrs if s is not None]
    snr_min = min(known_snrs) if known_snrs else None

    warnings = []
    if jitter > JITTER_WARN_MS:
        api = sink_api or ""
        if api.startswith("bluez"):
            warnings.append("%s (delay jitter %.1f ms)"
                            % (BT_JITTER_WARNING, jitter))
        elif not api:
            # offline processing: the sink is unknown, stay cautious
            warnings.append("delay jitter %.1f ms between takes; on a "
                            "wireless link HF may be unreliable"
                            % jitter)
        # a known wired sink's start-time jitter is pw-play spawn
        # timing, not link clock drift: each take aligns on its own
        # impulse, magnitude is unaffected -- say nothing
    if snr_min is not None and snr_min < SNR_WARN_DB:
        warnings.append(f"low SNR ({snr_min:.1f} dB): raise the level or "
                        f"kill the noise source")
    if len(known_snrs) < len(takes):
        warnings.append("no usable pre-sweep silence in some takes, "
                        "noise floor not estimated")

    lv = {"sink_volume": None, "stream_volume": None}
    lv.update(levels or {})
    lv["sweep_level_dbfs"] = sweep.level_dbfs

    result = {
        "schema": SCHEMA,
        "schema_version": SCHEMA_VERSION,
        "created_utc": datetime.now(timezone.utc).isoformat(
            timespec="seconds"),
        "sample_rate": sweep.fs,
        "sweep": {"n_samples": sweep.n_samples, "f_start": sweep.f_start,
                  "f_end": sweep.f_end, "level_dbfs": sweep.level_dbfs,
                  "fade_in_samples": sweep.fade_in_samples,
                  "fade_out_samples": sweep.fade_out_samples,
                  "duration_s": round(sweep.duration_s, 6)},
        "grid": {"f_lo": f_lo, "f_hi": f_hi, "ppo": ppo},
        "smoothing": {"type": "fractional-octave",
                      "fraction": smoothing_fraction, "domain": "power"},
        "window": {"pre_flat_ms": pre_flat_ms, "pre_taper_ms": pre_taper_ms,
                   "post_ms": post_ms},
        "sink_api": sink_api,
        "device": device,
        "rig": rig,
        "mic": mic,
        "cal_file": cal_file,
        "takes": {"count": len(takes), "delay_ms": delays,
                  "delay_jitter_ms": jitter, "snr_db": snrs,
                  "snr_min_db": snr_min,
                  "signal_dbfs": [t.signal_dbfs for t in takes],
                  "noise_floor_dbfs": [t.noise_dbfs for t in takes]},
        "spread": None if spread is None else {
            "max_db": float(spread.max()),
            "median_db": float(np.median(spread))},
        "eq_profile_state": eq_profile_state or {"profile": None,
                                                 "bypass": None},
        "levels": lv,
        "path_clean": path_clean or {"verified": None, "unknown_nodes": []},
        "foreign_streams": foreign_streams or [],
        "warnings": warnings,
        "data": {"freq_hz": freqs, "mag_db_raw": avg,
                 "mag_db_smoothed": smoothed, "mag_db_uncal": uncal,
                 "spread_db": spread},
    }
    result = _jsonable(result)
    # Keep exact sample coordinates and the small regularisation term.
    result["takes"]["linear_ir"] = linear_irs
    return result


def _jsonable(obj):
    if isinstance(obj, dict):
        return {k: _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, np.ndarray):
        return [_jsonable(float(v)) for v in obj]
    if isinstance(obj, (np.floating, float)):
        f = float(obj)
        return round(f, 4) if math.isfinite(f) else None
    if isinstance(obj, np.integer):
        return int(obj)
    return obj


def save_result(result, path):
    with open(path, "w") as f:
        json.dump(result, f, indent=1)
        f.write("\n")


# --- CLI (offline: generate sweep wavs, process recorded wavs) ---------------

def _cli_gen(a):
    import soundfile as sf
    sw = generate_sweep(a.samples, a.fs, a.f_start, a.f_end)
    pad0 = np.zeros(int(a.pre_silence * a.fs))
    pad1 = np.zeros(int(a.post_silence * a.fs))
    sf.write(a.out, np.concatenate([pad0, sw.signal, pad1]).astype("float32"),
             a.fs, subtype="FLOAT")
    if a.inverse:
        sf.write(a.inverse, inverse_sweep(sw).astype("float32"), a.fs,
                 subtype="FLOAT")
    sidecar = {"n_samples": sw.n_samples, "fs": sw.fs,
               "f_start": sw.f_start, "f_end": sw.f_end,
               "level_dbfs": sw.level_dbfs, "pre_silence_s": a.pre_silence,
               "post_silence_s": a.post_silence}
    with open(a.out + ".json", "w") as f:
        json.dump(sidecar, f, indent=1)
    print(f"{a.out}: {sw.duration_s:.2f} s sweep {sw.f_start:g}-{sw.f_end:g} "
          f"Hz @ {sw.level_dbfs:g} dBFS, sidecar {a.out}.json")


def _cli_process(a):
    import soundfile as sf
    if a.sweep_json:
        with open(a.sweep_json) as f:
            sc = json.load(f)
        sw = generate_sweep(sc["n_samples"], sc["fs"], sc["f_start"],
                            sc["f_end"])
    else:
        sw = generate_sweep(a.samples, a.fs, a.f_start, a.f_end)
    recs = []
    for path in a.recording:
        x, fs = sf.read(path, dtype="float64", always_2d=True)
        if fs != sw.fs:
            sys.exit(f"{path}: rate {fs} != sweep rate {sw.fs}")
        recs.append(x[:, a.channel])
    result = process_takes(recs, sw, cal=a.cal,
                           smoothing_fraction=a.smoothing, device=a.device,
                           rig=a.rig, mic=a.mic)
    save_result(result, a.out)
    t = result["takes"]
    print(f"{a.out}: {t['count']} take(s), delay jitter "
          f"{t['delay_jitter_ms']:.2f} ms, SNR min "
          f"{t['snr_min_db'] if t['snr_min_db'] is not None else 'n/a'} dB")
    for w in result["warnings"]:
        print(f"WARNING: {w}")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    g = sub.add_parser("gen", help="write sweep wav (+ sidecar, + inverse)")
    g.add_argument("out")
    g.add_argument("--inverse", help="also write the analytic inverse wav")
    g.add_argument("--samples", type=int, default=DEFAULT_N)
    g.add_argument("--fs", type=int, default=DEFAULT_FS)
    g.add_argument("--f-start", type=float, default=DEFAULT_F_START)
    g.add_argument("--f-end", type=float, default=DEFAULT_F_END)
    g.add_argument("--pre-silence", type=float, default=DEFAULT_PRE_SILENCE)
    g.add_argument("--post-silence", type=float, default=DEFAULT_POST_SILENCE)
    g.set_defaults(func=_cli_gen)

    r = sub.add_parser("process", help="recorded take wavs -> result JSON")
    r.add_argument("out", help="output JSON path")
    r.add_argument("recording", nargs="+", help="one wav per take")
    r.add_argument("--sweep-json", help="sidecar from `gen`")
    r.add_argument("--samples", type=int, default=DEFAULT_N)
    r.add_argument("--fs", type=int, default=DEFAULT_FS)
    r.add_argument("--f-start", type=float, default=DEFAULT_F_START)
    r.add_argument("--f-end", type=float, default=DEFAULT_F_END)
    r.add_argument("--channel", type=int, default=0)
    r.add_argument("--cal", help="mic calibration file (miniDSP/REW or Earthworks ECF)")
    r.add_argument("--smoothing", type=int, default=6,
                   help="1/N octave (0 = off)")
    r.add_argument("--device")
    r.add_argument("--rig")
    r.add_argument("--mic")
    r.set_defaults(func=_cli_process)

    a = p.parse_args(argv)
    a.func(a)


if __name__ == "__main__":
    main()
