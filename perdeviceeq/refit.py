# -*- coding: utf-8 -*-
"""Rebuild the fit from the canvas alone. No GTK, no session.

A v3 profile's `fit` is a cache over its `measurement`: the bands were
derived from the stored takes, the embedded cal and the fit
parameters, and the fingerprint in fit.inputs_sha256 says from exactly
which. This module makes the cache recomputable: channel_results()
reconstructs the per-channel result dicts fit_peq consumes -- the same
align / power-average / cal / smooth pipeline process_takes runs on
fresh captures, minus the time domain -- and refit_profile() re-runs
the fit over them, grafting a new playback body and a new `fit` block
onto the profile without touching the canvas. fit_is_stale() is the
check a profile view runs on open: recompute the fingerprint over the
stored take ids + params and compare.

Hand edits are respected: a fit marked `edited` refuses to be thrown
away unless the caller says so explicitly (the GUI turns that into a
confirmation dialog).
"""
import hashlib
import math
from datetime import datetime, timezone

import numpy as np

from . import fit_peq
from . import measure_core as mc
from .measure_build import FIT_ALGO, fit_fingerprint
from .measure_session import canvas_rec, gain_comp_factors, judge
from .profiles import playback_sha256


class RefitError(RuntimeError):
    """The canvas cannot support the requested re-fit."""


def _utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")



# THE CANVAS'S VERDICT, KEPT BY WHAT IT READS. Which takes count is a
# function of the takes alone (measure_session.judge), and the profile
# view asks it of one canvas again and again -- the curves, the trust
# report, the takes a fit should cover, staleness, after every edit's
# save -- while the judge of a take that differs reads each take
# against the others, a millisecond or two a take. Kept by everything
# the judge reads, so a canvas changed in place is judged again.
_VERDICTS = {}
_VERDICTS_KEPT = 8


def _verdict_key(takes, ppo):
    h = hashlib.sha1(repr(ppo).encode())
    for t in takes:
        h.update(repr((t.get("id"), t.get("channel"), t.get("clipped"),
                       t.get("peak_dbfs"), t.get("snr_db"),
                       t.get("soft_vol"))).encode())
        for k in ("mag_db_uncal", "thd_noise_db"):
            v = t.get(k)
            h.update(np.asarray([] if v is None else v, float).tobytes())
            h.update(b"|")
    return h.digest()


def counted_takes(measurement):
    """{channel: [take, ...]}: the canvas takes that count
    (measure_session.judge), each channel judged among its own takes
    on the canvas grid, in canvas order; a channel none of whose
    takes counts maps to []."""
    m = measurement or {}
    takes = m.get("takes") or []
    ppo = int((m.get("grid") or {}).get("ppo", mc.GRID_PPO))
    key = _verdict_key(takes, ppo)
    ids = _VERDICTS.get(key)
    if ids is None:
        by_ch = {}
        for t in takes:
            by_ch.setdefault(t.get("channel"), []).append(t)
        ids = set()
        for ch_takes in by_ch.values():
            counted, _odd = judge([canvas_rec(t) for t in ch_takes], ppo)
            ids |= {r.id for r in counted}
        if len(_VERDICTS) >= _VERDICTS_KEPT:
            _VERDICTS.pop(next(iter(_VERDICTS)))
        _VERDICTS[key] = ids
    out = {}
    for t in takes:
        out.setdefault(t.get("channel"), [])
        if t.get("id") in ids:
            out[t.get("channel")].append(t)
    return out


def channel_results(measurement, take_ids=None, smoothing=6):
    """Canvas -> {channel key: result dict}, plus the take ids used.

    Mirrors the live pipeline: each channel's takes are aligned DOWN
    onto the quietest recorded software gain (the session scales the
    raw samples by gain_comp_factors; in the magnitude domain that is
    an exact dB shift), corrected PER TAKE by each take's own cal
    from measurement.cal_library (schema v5: the statistics must
    judge calibrated curves -- uncalibrated ones from different mics
    differ by the mics' own responses, not by the seating), then
    power-averaged and box-smoothed on the stored grid. The result
    dicts carry data.freq_hz / mag_db_* / spread_db, the per-take
    drives under `levels` and the takes' cal shas as `cal_shas`, so
    fit_peq's balance trims keep their validity gate: channels
    measured on distinct couplers still refuse to cross-balance.

    take_ids, when given, restricts the fit to those takes (unknown
    ids are an error); default is every take on the canvas that
    counts (counted_takes: the clean ones that stand with the
    others), the takes the live session averages. A channel with
    none is refused rather than dropped: a fit without it would play
    the profile with one channel uncorrected, and the trust score
    would judge what is left as the whole."""
    grid = measurement.get("grid") or {}
    ppo = int(grid.get("ppo", mc.GRID_PPO))
    freqs = mc.log_grid(float(grid.get("f_lo", mc.GRID_F_LO)),
                        float(grid.get("f_hi", mc.GRID_F_HI)), ppo)
    all_takes = measurement.get("takes") or []
    if take_ids is not None:
        wanted = set(take_ids)
        sel = [t for t in all_takes if t.get("id") in wanted]
        missing = wanted - {t.get("id") for t in sel}
        if missing:
            raise RefitError("unknown take id(s): %s"
                             % ", ".join(sorted(missing)))
    else:
        counted = counted_takes(measurement)
        none = sorted(str(ch) for ch, ts in counted.items() if not ts)
        if none:
            raise RefitError("no clean take to fit on %s"
                             % ", ".join(none))
        keep = {t.get("id") for ts in counted.values() for t in ts}
        sel = [t for t in all_takes if t.get("id") in keep]
    if not sel:
        raise RefitError("the canvas has no takes to fit")

    lib = measurement.get("cal_library") or {}
    by_ch = {}
    for t in sel:
        by_ch.setdefault(t.get("channel"), []).append(t)

    results = {}
    for key, takes in by_ch.items():
        for t in takes:
            if len(t.get("mag_db_uncal") or []) != len(freqs):
                raise RefitError("take %s of %s is not on the "
                                 "profile grid" % (t.get("id"), key))
        mags = np.array([t["mag_db_uncal"] for t in takes], float)
        factors = gain_comp_factors([t.get("soft_vol")
                                     for t in takes])
        comp_db = None
        if factors is not None:
            comp_db = [round(20.0 * math.log10(k), 3)
                       for k in factors]
            mags = mags + np.array(
                [20.0 * math.log10(k) for k in factors])[:, None]
        uncal = 10.0 * np.log10(np.mean(10.0 ** (mags / 10.0),
                                        axis=0))
        # per-take cal BEFORE the statistics: the spread judges
        # the seating only when every curve is on its own
        # acoustic reference
        for i, t in enumerate(takes):
            pts = np.asarray(((lib.get(t.get("cal_sha")) or {})
                              .get("points") or []), float)
            if pts.size:
                mags[i] = mc.apply_mic_cal(freqs, mags[i],
                                           pts[:, 0], pts[:, 1])
        avg = 10.0 * np.log10(np.mean(10.0 ** (mags / 10.0), axis=0))
        spread = (mags.std(axis=0, ddof=1) if len(takes) > 1
                  else None)
        smoothed = mc.smooth_fractional_octave(avg, ppo, smoothing)
        results[key] = {
            "grid": dict(grid),
            "smoothing": {"type": "fractional-octave",
                          "fraction": smoothing, "domain": "power"},
            "cal_shas": [t.get("cal_sha") for t in takes],
            "takes": {"count": len(takes),
                      "snr_db": [t.get("snr_db") for t in takes],
                      "delay_ms": [t.get("delay_ms")
                                   for t in takes]},
            "levels": {
                "take_soft_volumes": [t.get("soft_vol")
                                      for t in takes],
                "take_channel_volumes": [t.get("chan_vol")
                                         for t in takes],
                "gain_comp_db": comp_db},
            "data": {"freq_hz": freqs, "mag_db_raw": avg,
                     "mag_db_smoothed": smoothed,
                     "mag_db_uncal": uncal, "spread_db": spread},
        }
    return results, [t.get("id") for t in sel]


def resolve_fit_params(prof, bands=None, f_lo=None, f_hi=None,
                       max_boost=None, smoothing=None):
    """The one place fit knobs resolve: an explicit argument wins,
    then the profile's pending `fit_prefs` (the dial's word parked
    by the measure window when no fit ran at close), then the last
    fit's params, then the defaults. Returns the params dict the
    fit stamps; the caller consumes `fit_prefs` after a successful
    fit so params never lie about what produced the bands."""
    fit = prof.get("fit") or {}
    old = fit.get("params") or {}
    prefs = prof.get("fit_prefs") or {}

    def pick(explicit, key, default):
        if explicit is not None:
            return explicit
        return prefs.get(key, old.get(key, default))

    return {"bands": int(pick(bands, "bands", 10)),
            "f_lo": float(pick(f_lo, "f_lo", 20.0)),
            "f_hi": float(pick(f_hi, "f_hi", 12000.0)),
            "max_boost": float(pick(max_boost, "max_boost", 6.0)),
            "smoothing": pick(smoothing, "smoothing", 6)}


def refit_profile(prof, bands=None, f_lo=None, f_hi=None,
                  max_boost=None, smoothing=None, take_ids=None,
                  allow_edited=False, progress=None):
    """Re-derive the playback body from the profile's own canvas.

    Fit parameters default to the stored fit.params (falling back to
    the build defaults for a canvas that never had a fit); any of
    them can be overridden. Returns a NEW profile dict: same id, name
    and canvas, new channels (bands and balance) and ch_keys; the
    preamp is NOT
    touched -- the mode governs it (Auto lands the composed Safe,
    manual is protected by the session clamp)
    exactly like a fresh fit (the bands changed, the app re-derives
    Safe/Session), and a new `fit` block with a fresh timestamp, the
    take ids actually consumed and a recomputed inputs_sha256.

    Raises RefitError when the profile has no canvas, when the fit is
    marked hand-edited and allow_edited is False, or when the takes
    cannot be combined (unknown ids, off-grid data)."""
    m = prof.get("measurement")
    if not m:
        raise RefitError("the profile carries no measurement canvas")
    fit = prof.get("fit") or {}
    if fit.get("edited") and not allow_edited:
        raise RefitError("the bands were edited by hand after the "
                         "fit; re-fitting discards those edits "
                         "(pass allow_edited=True to proceed)")
    params = resolve_fit_params(prof, bands=bands, f_lo=f_lo,
                                f_hi=f_hi, max_boost=max_boost,
                                smoothing=smoothing)
    results, used = channel_results(m, take_ids=take_ids,
                                    smoothing=params["smoothing"])
    fitted = fit_peq.fit_profiles(results, name=prof.get("name"),
                                  bands=params["bands"],
                                  f_lo=params["f_lo"],
                                  f_hi=params["f_hi"],
                                  max_boost=params["max_boost"],
                                  progress=progress)
    out = dict(prof)
    for k in ("ch_keys", "channels"):
        out[k] = fitted[k]

    # The fit lands the CORRECTION ONLY: each channel's bands and
    # balance. Its old gain staging predated the
    # preamp mode and knew nothing of the taste layer: in Auto the
    # composed Safe (device + taste) lands right after the reload,
    # and a manual compromise is the user's to keep -- the session
    # clamp protects it either way.
    out["fit"] = {"at": _utc_now(), "algo": FIT_ALGO,
                  "params": params, "target": {"kind": "flat"},
                  "takes": list(used),
                  "inputs_sha256": fit_fingerprint(m, used, params),
                  "edited": False}
    # the parked dial word (if any) was spent by this fit;
    # params carry the truth now
    out.pop("fit_prefs", None)
    # The zone rides the fit. The floor's source is the MEASURED
    # controlled band, not the hand-draggable fit range -- the
    # architect's own field caught the difference (his stored
    # f_lo was the 20.0 default while the trust header said
    # 38.3). The trust doctrine keeps the SCORE unstored, but
    # the fit block is the house's derived-but-stored pattern
    # and inputs_sha256 already staleness-guards it; a re-fit
    # re-mints the zone from the same takes it consumed. The
    # import is function-level to sidestep the trust->refit
    # module cycle.
    from . import trust
    rep_ = trust.assess(out)
    band = rep_.get("band") if isinstance(rep_, dict) else None
    out["fit"]["zone"] = ({"lo": float(band[0]),
                           "hi": float(band[1])}
                          if band else None)
    out["fit"]["output_sha256"] = playback_sha256(out)
    return out


def fit_take_ids(measurement):
    """The ids of the canvas takes a fit is made of when none are
    named: the ones that count (counted_takes). What a fit "does not
    cover" is judged against these -- a take left out by the rule is
    not one the fit missed."""
    return {t.get("id") for ts in counted_takes(measurement).values()
            for t in ts}


def fit_is_stale(prof):
    """True when the stored fit's fingerprint no longer matches the
    canvas it claims to come from (takes removed or reweighed, cal
    swapped, parameters edited), or when it consumed a take that does
    not count (counted_takes): a fit made from a clipped, flagged or
    differing take before such takes stopped counting, or from one a
    judge reads differently since, is a fit to redo -- as one made by
    an older solver is. A profile missing either block is never
    'stale' -- there is nothing to compare."""
    m, fit = prof.get("measurement"), prof.get("fit")
    if not m or not fit or not fit.get("inputs_sha256"):
        return False
    used = set(fit.get("takes") or [])
    held = {t.get("id") for t in m.get("takes") or []}
    if (used & held) - fit_take_ids(m):
        return True
    return (fit_fingerprint(m, fit.get("takes") or [],
                            fit.get("params") or {})
            != fit["inputs_sha256"])
