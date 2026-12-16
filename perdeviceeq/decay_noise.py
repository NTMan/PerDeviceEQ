"""Project a microphone noise spectrum through the same inverse and gates as Decay."""
import base64

import numpy as np
from scipy import fft, signal

from . import measure_core as mc


def _read(block):
    """Treat optional spectra like optional IRs. Bound sizes before regenerating a sweep."""
    p = block.get("pre_sweep_noise")
    if not isinstance(p, dict) or p.get("method") != "welch-hann":
        return None
    try:
        if any(type(p[k]) is not int for k in ("fs", "segment", "start", "count", "n_fft",
                                               "sweep_samples", "fade_in", "fade_out")):
            return None
        fs, segment = p["fs"], p["segment"]
        n, samples = p["n_fft"], p["sweep_samples"]
        lo, hi, reg = p["f_start"], p["f_end"], block["reg"]
        if not (fs == block["fs"] and 0 < lo < hi <= fs / 2
                and p["level_dbfs"] == mc.SWEEP_LEVEL_DBFS
                and 0 < reg < np.inf and segment == 2 * round(fs / 8) and segment >= 4
                and p["start"] >= 0 and segment <= p["count"] <= 4 * segment
                and p["count"] % (segment // 2) == 0
                and p["start"] + p["count"] == block["lag"] - int(mc.NOISE_GUARD_MS * fs / 1000)
                and 0 < samples and 0 <= p["fade_in"] <= samples and 0 <= p["fade_out"] <= samples
                and 2 * samples + block["lag"] + block["post"] - 1 <= n <= 2**22
                and n & (n - 1) == 0):
            return None
        chunks = p["psd_f32le"]
        if not isinstance(chunks, list):
            return None
        psd = np.frombuffer(base64.b64decode("".join(chunks), validate=True), "<f4")
        if (len(psd) != segment // 2 + 1 or not np.isfinite(psd).all()
                or np.any(psd < 0) or not np.any(psd)):
            return None
        sweep = mc.generate_sweep(samples, fs, lo, hi,
                                  p["fade_in"] * 1000 / fs, p["fade_out"] * 1000 / fs)
        return psd.astype(float), sweep, n, reg
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def _covariance(psd, sweep, n, reg, length):
    """Stationary IR autocovariance for lags covered by a single gate."""
    fs = sweep.fs
    grid = fft.rfftfreq(n, 1 / fs)
    # Welch reports a one-sided density per Hz. Undo its doubling of
    # interior bins before converting to the two-sided discrete spectrum.
    density = psd.copy()
    density[1:-1] *= .5
    power = fs * np.interp(grid, np.linspace(0, fs / 2, len(psd)), density)
    freqz = signal.freqz_sos if hasattr(signal, "freqz_sos") else signal.sosfreqz
    _, hp = freqz(mc._highpass(sweep), worN=grid, fs=fs)
    num, den = mc._division_filter(sweep, n, reg)
    power *= np.abs(hp * num / den)**2
    return fft.irfft(power, n)[:length]


def _gate_power(cov, gate, size):
    """Expected |FFT(gate * noise)|², including leakage from outside the band.

    At each lag the gated autocorrelation is the stationary covariance
    times the gate's *linear* autocorrelation. Sum positive and negative
    lags on the Decay FFT grid, counting lag zero once.
    """
    g = fft.irfft(abs(fft.rfft(gate, 2 * size))**2, 2 * size)[:len(gate)]
    r = cov[:len(gate)] * g
    return np.maximum(0., 2 * fft.rfft(r, size).real - r[0])


def project(block, lower, upper, bins, times, ramp, taper, size):
    """Return expected IR bin powers and actual microphone band levels in dBFS."""
    source = _read(block)
    if source is None:
        return None
    psd, sweep, n, reg = source
    # Integrate the measured density over fractional end bins too.
    df = sweep.fs / (2 * (len(psd) - 1))
    edges = (np.arange(len(psd) + 1) - .5) * df
    cdf = np.r_[0., np.cumsum(psd) * df]
    measured = np.interp(upper, edges, cdf) - np.interp(lower, edges, cdf)
    raw = np.full(len(lower), np.nan)
    valid = measured > 0
    raw[valid] = 10 * np.log10(measured[valid])

    length = len(ramp) + block["post"]
    cov = _covariance(psd, sweep, n, reg, length)
    expected = np.empty((len(times), len(bins)))
    gate = np.ones(length)
    gate[-len(taper):] = taper
    for row, t in zip(expected, times):
        w = gate[round(t * sweep.fs / 1000):]
        w[:len(ramp)] = ramp
        power = _gate_power(cov, w, size)
        row[:] = [power[a:b].mean() for a, b in bins]
    return expected, raw
