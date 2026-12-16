"""Cumulative spectral decay for one measured impulse, before EQ or calibration."""
import numpy as np

from . import measure_core as mc


def slices(block, times_ms, rise_ms=1.):
    """Return actual gate times, FFT frequencies and linear magnitudes.

    Keep the phase of each take separate. Never roll the head around
    to replace missing tail samples, or interpret them as silence.
    """
    ir = mc.linear_ir_samples(block)
    if ir is None:
        raise ValueError("missing or unreadable linear impulse")
    fs, zero = block["fs"], block["zero"]
    pre, post = block.get("pre"), block.get("post")
    if (type(pre) is not int or pre != zero or type(post) is not int
            or post != len(ir) - zero):
        raise ValueError("incomplete impulse window")
    if not np.any(ir):
        raise ValueError("silent impulse")
    times = np.asarray(times_ms, dtype=float)
    if (times.ndim != 1 or not times.size or times[0] != 0
            or not np.isfinite(times).all() or times.min() < 0
            or times.max() >= post * 1000 / fs):
        raise ValueError("start at zero and stay inside the impulse")
    if not np.isfinite(rise_ms) or not 0 < rise_ms <= zero * 1000 / fs:
        raise ValueError("rise must fit before the origin")
    rise = round(rise_ms * fs / 1000)
    steps = np.rint(times * fs / 1000).astype(int)
    fall = max(1, post // 5)
    if not rise or np.any(np.diff(steps) <= 0) or steps[-1] >= post - fall:
        raise ValueError("use distinct samples before the end taper")
    x = ir.astype(float)
    x[-fall:] *= .5 + .5 * np.cos(np.pi * (np.arange(fall) + 1) / fall)
    ramp = .5 - .5 * np.cos(np.pi * np.arange(rise) / rise)
    # Use one transform length for all slices. Padding interpolates the
    # frequency grid only. It never extends the measured time range.
    n = 1 << (len(x) - 1).bit_length()
    mag = np.empty((len(steps), n // 2 + 1))
    for row, end in zip(mag, zero + steps):
        tail = x[end - rise:].copy()
        tail[:rise] *= ramp
        np.abs(np.fft.rfft(tail, n), out=row)
    return steps * (1000. / fs), np.fft.rfftfreq(n, 1. / fs), mag


def relative_db(mag):
    """Keep nulls in the reference undefined and floor ratios at -240 dB."""
    ref = mag[0]
    ratio = np.full(mag.shape, np.nan)
    np.divide(mag, ref, out=ratio, where=ref > ref.max() * 1e-12)
    return 20 * np.log10(np.maximum(ratio, 1e-12))


def bands(block, lo, hi, rise_ms=1., end_ms=4.):
    """Return sample times in ms, band centres in Hz and relative dB.

    Average power in each 1/12 octave before comparing it to the same
    band at time zero. Only use complete bands within the sweep.
    """
    try:
        lo, hi, rise_ms, end_ms = map(float, (lo, hi, rise_ms, end_ms))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("invalid decay settings") from exc
    if not 0 < lo < hi < np.inf or not 0 < end_ms <= 250:
        raise ValueError("invalid sweep or time range")
    # Keep short views fine enough to follow the gate. Longer views
    # trade time resolution for coverage, up to 126 transforms per take.
    step = next(s for limit, s in ((4, .125), (20, .25), (50, .5),
                                   (100, 1.), (250, 2.)) if end_ms <= limit)
    times = np.linspace(0, end_ms, 1 + int(np.ceil(end_ms / step)))
    times, freq, mag = slices(block, times, rise_ms)
    centres = 125. * 2 ** (np.arange(169) / 24)  # 125 Hz to 16 kHz
    lower, upper = centres / 2**(1/24), centres * 2**(1/24)
    left, right = np.searchsorted(freq, (lower, upper))
    keep = (lower >= lo) & (upper <= min(hi, freq[-1])) & (right > left)
    if not keep.any():
        raise ValueError("no complete decay bands inside the sweep")
    np.square(mag, out=mag)
    power = np.column_stack([mag[:, a:b].mean(axis=1)
                             for a, b in zip(left[keep], right[keep])])
    return times, centres[keep], relative_db(np.sqrt(power))
