#!/usr/bin/env python3
"""The measurement session: one take at a time, and its record.

MeasureSession is the wizard-facing API. Preconditions in the
constructor (it refuses before any sound), a moratorium claimed and
released around every sweep -- our own profile bypassed on the target
sink, foreign streams muted -- and take(channel) for one physical
sweep, returning a structured TakeOutcome: the analyzed curve plus the
running per-frequency spread across the channel's takes that count
(judge(): the clean ones that stand with the others), the GUI's live
fan. discard() drops a bad take, set_level() names the level its
sweeps play at, finalize(channel) writes one result.json per channel
(fit_peq --left/--right takes it from there). No printing, no
prompts.

It stands on sweep_io, which moves one sweep and knows nothing about
takes, profiles or searches. THE TWO SEARCHES ARE SIBLINGS ON THAT
FLOOR, not parts of this one: knee_run walks the capture gain,
level_run the playback level. What arrives here from either is a
NUMBER the session is told to use -- nothing in here hunts. Extracted
from tools/measure_run.py, which remains the CLI on top.

Method notes (worth not re-deriving):

- EQ state (Task 4 lesson): the sweep runs with every graph off the
  target device -- the backend's moratorium names the device under
  '@measure' in the 'per-device-eq' metadata (config.MEASURE_KEY), and
  the WirePlumber hook keeps it bare until the name goes, then gives it
  back what the hook holds for it. Nothing is read back to restore, so
  a cold PipeWire start, which seeds the hook from its own state and
  leaves the metadata empty, needs nothing either. The claim is taken
  per sweep and released in a finally, so an exception or a cancel
  gives the device back too. The value the metadata held for the
  device, that it was played bare and that it was given back are
  recorded in `eq_profile_state`; a failed release is loudly reported
  with the manual recovery command.
- Foreign streams: anything else playing into the sink during the
  sweep is measured too. By default their presence refuses the run
  with a list; mute_others instead has the moratorium mute them for
  the duration and restore the previous mute state after. The list,
  muted or not, goes into `foreign_streams` of the result; the reading
  of the graph for it is sweep_io's.
- Levels policy: the digital sweep level is FIXED at -6 dBFS (core),
  the sweep stream volume is forced to 1.0 (pw-play --volume, verified
  from the node's Props), and the sink volume is written only to the
  level this session was given -- given none, it is not written at
  all. Everything ends up in `levels`, including a search's own
  description of itself when one produced the number. The sink's
  applied volumes (channelVolumes and softVolumes) are read from its
  Props during every sweep and stored on the take: when the level was
  moved between takes of one channel and the move was applied in
  software, averaging and finalize align the takes onto the channel's
  quietest one by exactly the recorded gain ratio -- the known
  bookkeeping is removed, seating variation is kept. A hardware-volume
  device (softVolumes pinned at 1.0, e.g. BT absolute volume) records
  unity gains, the alignment is a no-op and mixed levels stay visible
  in the spread, which is the honest answer there.
- What a take is judged on here: a quick pre-roll noise-floor look
  right after capture (same threshold and wording as the core) so a
  noisy room is caught on take 1, not after five reseats; up to
  REPAIR_MAX_MS of isolated non-finite (NaN/Inf) samples on the
  analyzed channel are interpolated as a capture xrun (with a warning)
  while a larger flood aborts as a faulty input; the non-finite scan
  covers ALL channels, not just the analyzed one, so a glitch on the
  other side is not invisible. A full-scale sample count flags a
  genuinely clipped (unusable) take and a peak above HOT_DBFS is only
  a low-headroom advisory. The authoritative numbers are still
  computed by the core from the aligned impulse.
- Where the sweep actually went is sweep_io's verdict, kept here in
  `path_clean` and carried into the result: a sweep through an
  unidentified chain is not a measurement of the device.
"""
import math
import os
import re
from datetime import datetime
from itertools import count
import shutil
import tempfile
import threading
from dataclasses import dataclass, field
from types import SimpleNamespace

import numpy as np

from scipy.stats import chi2

from . import debug, level_run
from . import measure_build as mb
from . import measure_core as mc
# THE FLOOR, imported by name so the call sites read the same as before
# and so this list IS the dependency: everything measure_session needs
# from the sweep-moving layer, and nothing else
from .sweep_io import (                              # noqa: F401
    BT_WARM_S, DEBUG_RAW_ENV, FULLSCALE, FaultyCaptureError,
    MeasureError, REPAIR_MAX_MS, RefusalError, _aim_layout, _props,
    _utc_now, await_sink_volume, check_sink_identity, foreign_streams,
    node_ident, peak_dbfs, pw_dump, repair_nonfinite,
    require_complete_sweep, require_tools,
    resolve_node, run_take, save_take_wav, sink_applied_volumes,
    sink_volume_state, watch_volume_ends, write_sweep_files)
from . import pw_backend

HOT_DBFS = -1.0                          # peak above this = low headroom
AUTO_TRUST_FLOOR_PK = -20.0              # trust the room's floor read only
#                                          on a probe at least this hot
SPREAD_MAX_DB = 3.0                      # take-to-take spread above this
#                                          is untrustworthy (red on the
#                                          strip; the auto EQ ceiling)
DRIVER_MIN_OCT = 0.25                    # a spread-driver flag must win
#                                          back at least this much band
TRUST_CONFIDENCE = 0.68                  # the ceiling judges an upper
#                                          confidence bound on the spread,
#                                          not the point estimate: two or
#                                          three takes cannot certify calm


def gain_comp_factors(gains):
    """Per-take linear factors (each <= 1.0) that align takes captured
    at different software volumes onto the quietest one: a take
    recorded with gain g is scaled by min/g, removing exactly the known
    level move and nothing else. Downward only, so scaling the samples
    can never clip. Any unknown or unusable gain (None, <= 0,
    non-finite) returns None and disables compensation for the whole
    set -- aligning the known takes around an unknown one would shift
    real data by a guess."""
    vals = [_gain(g) for g in gains]
    if not vals or None in vals:
        return None
    ref = min(vals)
    return [ref / g for g in vals]


def _gain(g):
    """A recorded software gain as a float, or None when it is unknown
    or unusable (None, <= 0, non-finite)."""
    try:
        g = float(g)
    except (TypeError, ValueError):
        return None
    return g if math.isfinite(g) and g > 0.0 else None


def mirror_key(key):
    """The L<->R mirror partner of a speaker key ("FL"->"FR",
    "SL"->"SR", "RL"->"RR"), or None when the channel has no
    symmetric partner (FC, LFE, MONO): the ghost overlay compares a
    PAIR's symmetry, and a center or a sub has no symmetric
    reference -- comparing a speaker against "the others" in a room
    compares POSITIONS and their modes, not devices."""
    if key.endswith("L"):
        return key[:-1] + "R"
    if key.endswith("R"):
        return key[:-1] + "L"
    return None


@dataclass
class SessionConfig:
    """Everything a measurement session needs up front. The analyzed
    channel is deliberately NOT here: it is an argument of every take,
    so one session accumulates L and R side by side."""
    sink: str
    source: str
    channels: int = 1
    samples: int = mc.DEFAULT_N
    fs: int = mc.DEFAULT_FS
    f_start: float = mc.DEFAULT_F_START
    f_end: float = mc.DEFAULT_F_END
    # The lead lives with the sweep in measure_core: the two are
    # halves of one decision, since the image of order k sits
    # L*ln(k) before the linear IR. See DEFAULT_PRE_SILENCE there for
    # why it is 1.50 and why the group runs to order forty.
    pre_silence: float = mc.DEFAULT_PRE_SILENCE
    post_silence: float = mc.DEFAULT_POST_SILENCE
    cal: str = None
    smoothing: int = 6
    device: str = None
    rig: str = None
    mic: str = None
    save_dir: str = None    # None -> throwaway tempdir, wiped on exit
    mute_others: bool = False
    raw_capture_dump: bool = False  # also forced on by DEBUG_RAW_ENV
    start_volume: float = None      # the level sweeps play at
    # Measure names the physical output, e.g. {"FL": "AUX5", "FR": None}.
    # Resolve it against the live channel order at the start of a run.
    # Index mappings and the CLI's unmapped numeric targets still work.
    play_map: dict = None
    play_device: str = None   # sink and active jack at selection time


@dataclass
class TakeRecord:
    """One accepted take: the analyzed curve and its vital signs."""
    id: int                   # session sequence, independent of the target row
    channel: object           # the target it is kept under: the
                              # window's name ("FL"), the command
                              # line's sink channel index
    freq_hz: np.ndarray       # analysis grid (log, shared per session)
    mag_db: np.ndarray        # raw magnitude, no cal, no smoothing
    delay_ms: float           # linear-IR peak position in the recording
    snr_db: object            # core estimate from the aligned impulse
    peak_dbfs: float
    clipped: int              # full-scale sample count (0 = clean)
    repaired: int             # interpolated non-finite samples
    wav_path: str
    chan_vol: object = None   # sink channelVolumes entry (linear) for
                              # the played channel at sweep time
    soft_vol: object = None   # softVolumes ditto -- the gain PipeWire
                              # actually multiplied into the samples;
                              # 1.0 when the device does the volume
    noise_dbfs: object = None  # core pre-sweep noise-floor estimate
    capture_channel: object = None  # analyze column (which mic saw it)
    # Capture column at sweep time. [cubic, "analog"/"attenuator"/"software"].
    # Older records may have "hardware" or no kind at all.
    capture_gain: object = None
    created_utc: object = None      # ISO 8601 UTC acceptance time
    h2_db: object = None            # harmonic confession, core axes
    h3_db: object = None
    thd_db: object = None
    thd_noise_db: object = None     # the floor of the same reading
    hohd_db: object = None          # harmonics of order 8..40 as one
    hohd_floor_db: object = None    # group, and its own noise floor
    output_channel: str = None      # sink channel at the time of the sweep
    linear_ir: dict = None          # optional, at the original capture gain


def spread_trust_bound(spread, n_takes):
    """Upper TRUST_CONFIDENCE bound on a sample std over `n_takes`
    takes: s * sqrt(df / chi2_a(df)). A std of three takes must not
    flip trust back up while an outlier seating sits in the sample;
    trust is earned by accumulating agreeing takes -- x2.42 at two,
    x1.61 at three, approaching 1 -- or restored by deleting the
    outlier, never by dilution."""
    df = n_takes - 1
    k = math.sqrt(df / chi2.ppf(1.0 - TRUST_CONFIDENCE, df))
    return np.asarray(spread, float) * k


def trusted_band_hz(freqs, ok, min_run_oct=1.0 / 6.0):
    """(floor, ceiling) of the trusted band from a per-frequency ok
    mask: each edge scans inward to the first at-least-`min_run_oct`
    contiguous trusted run, so a short island never moves an edge
    while a cliff moves it to its exact brink. A mask with no
    qualifying run degenerates to floor >= ceiling, which reads as
    'no trusted band'. The pure half of trusted_ceiling_hz /
    trusted_floor_hz, shared with the profile-side trust report."""
    f = np.asarray(freqs, float)
    ok = np.asarray(ok, bool)
    min_ratio = 2.0 ** min_run_oct
    n = len(f)
    ceiling = float(f[0])
    i = n - 1
    while i >= 0:
        if not ok[i]:
            i -= 1
            continue
        j = i
        while j >= 0 and ok[j]:
            j -= 1
        if j < 0 or f[i] / f[j + 1] >= min_ratio:
            ceiling = float(f[i])
            break
        i = j
    floor = float(f[-1])
    i = 0
    while i < n:
        if not ok[i]:
            i += 1
            continue
        j = i
        while j < n and ok[j]:
            j += 1
        if j >= n or f[j - 1] / f[i] >= min_ratio:
            floor = float(f[i])
            break
        i = j
    return floor, ceiling


TAKE_CLEAN = "clean"        # counts toward a channel's three good takes
TAKE_FLAGGED = "flagged"    # usable but not ideal; does NOT count
TAKE_CLIPPED = "clipped"    # unusable
TAKE_SILENT = "silent"      # not a measurement at all


def testified(rec):
    """Did this take hear anything at all?

    A capture with no onset -- nothing plugged in, the wrong port,
    a sweep that never left the sink -- still becomes a TakeRecord:
    the deconvolution runs on noise, the delay detector locks onto
    whatever peak the noise offered, and out comes a magnitude two
    hundred decibels down with a confession made of nothing. Such a
    take is not a bad measurement, it is an absence of one, and it
    must not be averaged into a channel's mean or asked about
    harmonics. An infinite or missing SNR is the mark: the onset
    search found no signal to measure noise against."""
    snr = getattr(rec, "snr_db", None)
    return snr is not None and math.isfinite(snr)


def _finite(values):
    """A curve as a float array with NaN wherever it is not finite --
    what margin_of reads as a bin without a value."""
    a = np.asarray(values, float)
    return np.where(np.isfinite(a), a, np.nan)


def take_quality(rec):
    """Classify an accepted take. Single source of truth for the wizard's
    ring/row status and the 'three clean takes' rule -- CLI, GUI and tests
    all judge quality here, using the same thresholds the live take() path
    warns on.

    FOUR verdicts, and the first is the one this judge lacked. A take
    that heard NOTHING -- no onset, so no SNR to compute -- used to
    fall through every test and come out clean, because each test asks
    whether something is WRONG and nothing is wrong with silence. A
    green dot went on a flat line at -240 dBFS and counted toward
    "three clean takes". The file already knew the case: testified()
    says such a take is "not a bad measurement, it is an absence of
    one", and this function simply never asked it. It asks now, first,
    before anything else can call the silence fine.

    Then: clipping is unusable (red); a hot peak (>= HOT_DBFS) or a
    curve not heard over its own floor is usable-but-flagged (amber)
    and does not count; everything else is clean (green). A repaired
    single-sample glitch stays clean -- the take is unaffected by an
    interpolated sample.

    LOW SNR IS READ WHERE THE CURVE IS READ, per bin. One broadband
    number -- SNR_WARN_DB against signal over noise in the time
    domain -- called his NUX's takes flagged at 37 dB while their
    curves stood 33 to 64 dB over their own floor from 40 Hz to
    5 kHz: the number was the room's rumble at 20 Hz and the mic's
    hiss above 10 kHz, both of which the fit already cuts by the
    spread. The walk learnt this first -- "one number for the whole
    band called a base deaf across its middle" -- and its floor went
    per bin; this was the last judge reading one number. A take is
    flagged when the median of its margin over its own floor is
    under the walk's heard bar; the noise it does carry lives in the
    spread the fit trusts by, and in the trust score, which keeps
    its penalty. A take with no floor of its own is judged by the
    broadband number as before.
    """
    if not testified(rec):
        return TAKE_SILENT
    if rec.clipped:
        return TAKE_CLIPPED
    if rec.peak_dbfs >= HOT_DBFS:
        return TAKE_FLAGGED
    floor = getattr(rec, "thd_noise_db", None)
    mag = getattr(rec, "mag_db", None)
    if floor is not None and mag is not None \
            and len(floor) and len(mag):
        n = min(len(mag), len(floor))
        marg = level_run.margin_of(
            {"mag_db": _finite(mag)[:n], "floor_db": _finite(floor)[:n]},
            n)
        heard = marg[np.isfinite(marg)]
        if heard.size and float(np.median(heard)) \
                < level_run.HEARD_OVER_NOISE_DB:
            return TAKE_FLAGGED
        return TAKE_CLEAN
    if rec.snr_db is not None and rec.snr_db < mc.SNR_WARN_DB:
        return TAKE_FLAGGED
    return TAKE_CLEAN


def canvas_rec(t):
    """A canvas take as the judges here read a take: the stored fields
    under the record's names, the magnitude the uncalibrated one, as
    the record's own is. The canvas is judged by the same take_quality
    and odd_takes as the live session."""
    return SimpleNamespace(
        id=t.get("id"),
        clipped=t.get("clipped"),
        peak_dbfs=(t.get("peak_dbfs")
                   if t.get("peak_dbfs") is not None else -200.0),
        snr_db=t.get("snr_db"),
        soft_vol=t.get("soft_vol"),
        mag_db=t.get("mag_db_uncal"),
        thd_noise_db=t.get("thd_noise_db"))


_BASS_MID_LO, _BASS_MID_HI = 500., 2000.


def _bass_outliers(recs, mags, ref, ppo, thresh):
    """Find a group with consistently less bass than a tight majority.

    With several poor seals, leaving out one take still leaves the
    others in the spread. Require the same split across two octaves
    and comparable midrange levels. A split alone cannot tell what
    caused it. Never prefer the louder group against a majority.

    Return None only when the midrange spread blocks the comparison.
    An empty dict rules out a retry, even if a single third elsewhere
    in the response disagrees.
    """
    w = max(3, round(float(ppo) / 3))
    bass = level_run.THIRDS_HZ.index(80.) * w
    mid = slice(level_run.THIRDS_HZ.index(_BASS_MID_LO) * w,
                level_run.THIRDS_HZ.index(_BASS_MID_HI) * w)
    if len(recs) < 5 or mags.shape[1] < mid.stop:
        return {}
    # Use only shared bins with an actual floor reading on every take.
    heard = np.isfinite(mags[:, :mid.stop]).all(axis=0)
    for r in recs:
        floor = getattr(r, "thd_noise_db", None)
        if floor is None or len(floor) < mid.stop:
            return {}
        margin = -_finite(floor[:mid.stop])
        error = level_run.SEATING_K * level_run.noise_of(margin)
        heard &= np.isfinite(margin) & (error < thresh)
    need = max(2, w // 2)
    if (heard[mid].reshape(-1, w).sum(axis=1) < need).any():
        return {}
    offsets = np.median((mags[:, mid] - ref[mid])[:, heard[mid]], axis=1)
    if np.ptp(offsets) >= thresh:
        return None

    # Propose one group, then check the gap to its nearest neighbour
    # and the majority's own spread in every third from 20 to 80 Hz.
    common = heard[:bass]
    available = common.reshape(-1, w).sum(axis=1)
    if (available < need).any():
        return {}
    diff = mags[:, :bass] - ref[:bass]
    low = np.median(diff[:, common], axis=1) < -2 * thresh
    if not 2 <= low.sum() < len(recs) / 2:
        return {}
    core = mags[~low, :bass]
    gap = core.min(axis=0) - mags[low, :bass].max(axis=0)
    bound = spread_trust_bound(core.std(axis=0, ddof=1), len(core))
    ok = common & (gap > 2 * thresh) & (bound < thresh)
    # A tie among the audible bins cannot establish the split.
    votes = ok.reshape(-1, w).sum(axis=1)
    if (votes < need).any() or (2 * votes <= available).any():
        return {}
    base = np.median(core, axis=0)
    out = {}
    for i in np.flatnonzero(low):
        out[recs[i].id] = level_run.disagreement(
            mags[i, :bass] - base, common, np.zeros(bass), ppo, k=0.,
            floor=2 * thresh)
    return out


def odd_takes(takes, shifts=None, ppo=mc.GRID_PPO, thresh=SPREAD_MAX_DB):
    """{take id: [(f_lo, f_hi, dev_db, bar_db), ...]}: the takes that
    stand apart from the channel's others, and where.

    take_quality judges a take alone -- silence, clipping, a hot
    peak, a curve in its own noise -- and never whether the takes
    agree. So a take recorded with the device in another STATE
    counted as clean: his Liberty's leakage compensation switched on
    in the middle of the third take of three, 3.2 dB below 300 Hz,
    the three read "3/3 clean", and the mean carried a third of it.
    The spread knew -- it is what the fit trusts by -- but nothing
    said WHICH take, and the trust doctrine's own remedy, "restored
    by deleting the outlier", needs the outlier named.

    AN OUTLIER EXISTS ONLY AGAINST A CONSENSUS. The first cut named a
    take wherever it stood further from the median of the set than
    the fit tolerates, and his Adam in a room paid for it: below
    25 Hz, where a small monitor has nothing but the room, the takes
    wander by four decibels either way, and the judge named one, then
    another, then none, as each new take moved the median -- the
    conditions between takes never changed, the verdicts did. Where
    the others disagree among themselves there is no one to stand
    apart from; that band is the spread's, and the spread already
    withholds trust there. So a take is odd in a band only where the
    OTHER takes agree -- the upper trust bound on their own spread,
    the statistic the trust mask lives by, under the tolerance -- and
    where its own curve is worth reading: SEATING_K times the noise
    its margin over its floor implies is under the tolerance, the
    standard the ladder holds its gate to. Judged as the median of a
    third of an octave, from at least half the band's bins, against
    SPREAD_MAX_DB -- exactly the disagreement that would cost the
    band the fit's trust, now with the take's name on it. Takes are
    aligned onto the quietest recorded gain first, as the mean is.

    Several takes with weak bass can mask one another. At known gains
    check for this group against a stable majority before judging
    individual takes on the remaining evidence. If a midrange outlier
    blocked that check, try once more without it. The majority still
    has to hold against the original set.

    With two takes there is no consensus and no one is named: nothing
    says which is right until a third arrives. The consensus is made
    of the clean takes: a clipped take that wandered with a clean one
    used to vouch for it.
    """
    recs = [r for r in takes if take_quality(r) == TAKE_CLEAN]
    if len(recs) < 3:
        return {}
    shift = shifts or {}
    mags = np.array([np.asarray(r.mag_db, float) + float(shift.get(r.id, 0.0))
                     for r in recs])
    ref = np.nanmedian(mags, axis=0)
    n = mags.shape[1]
    # Only compare groups at known gains. Make one pass over the
    # remainder so the missing bass cannot move the treble reference.
    known_gains = all(r.id in shift for r in recs)
    out = _bass_outliers(recs, mags, ref, ppo, thresh) if known_gains else {}
    retry_bass = out is None
    if retry_bass:
        out = {}
    elif out:
        keep = [i for i, r in enumerate(recs) if r.id not in out]
        recs = [recs[i] for i in keep]
        mags = mags[keep]
        ref = np.nanmedian(mags, axis=0)
    for i, r in enumerate(recs):
        floor = getattr(r, "thd_noise_db", None)
        marg = level_run.margin_of(
            {"mag_db": _finite(r.mag_db),
             "floor_db": _finite(floor) if floor is not None else []}, n)
        others = np.delete(mags, i, axis=0)
        with np.errstate(all="ignore"):
            bound = spread_trust_bound(np.nanstd(others, axis=0, ddof=1),
                                       len(others))
            noise = level_run.noise_of(np.where(np.isfinite(marg), marg,
                                                -200.0))
            heard = (np.isfinite(marg)
                     & (level_run.SEATING_K * noise < thresh)
                     & np.isfinite(bound) & (bound < thresh))
        bands = level_run.disagreement(mags[i] - ref, heard,
                                       np.zeros(n), ppo, k=0.0,
                                       floor=thresh)
        if bands:
            out[r.id] = bands

    # One poor seal can also shift the mids enough to veto the group
    # check. Only set aside takes independently identified in that
    # same range. Never iterate or turn an original tie into a majority.
    if (retry_bass and out and len(recs) - len(out) >= 5
            and all(any(_BASS_MID_LO <= lo < _BASS_MID_HI for lo, *_ in bands)
                    for bands in out.values())):
        keep = [i for i, r in enumerate(recs) if r.id not in out]
        rest = mags[keep]
        more = _bass_outliers([recs[i] for i in keep], rest,
                              np.nanmedian(rest, axis=0), ppo, thresh)
        if more and 2 * (len(keep) - len(more)) > len(recs):
            out.update(more)
    return out


def judge(recs, ppo=mc.GRID_PPO):
    """(counted, odd) for one channel's takes. `counted`: the takes
    that go into the channel's mean, its spread and the count their
    statistics are paid by, in the order given. `odd`: odd_takes'
    {take id: bands} for the clean takes that stand apart.

    A TAKE COUNTS WHEN IT IS CLEAN AND STANDS WITH THE OTHERS. Any
    other -- silent, clipped, flagged, or clean and apart from the
    others where they agree -- stays where it is, shown and deletable,
    and nothing is measured with it. Only the silence used to be left
    out, and only by the live session: a clipped take or a flagged one
    entered the mean and the spread and counted toward the two takes
    a band needs, so two clipped takes certified a band; on the
    profile's canvas -- what the fit, the export and the trust score
    are built from -- not even a silent take was left out. His rule:
    none of them counts. None of the twenty profiles he keeps holds
    one, and that is how it should be.

    THE TAKE APART WAS NOT ONE OF THE THREE CLEAN TAKES AND STAYED IN
    THE MEAN. Three that agree and a fourth in another state of the
    device -- his Liberty's leakage compensation, 3.9 dB below 300 Hz
    -- read 3/3 clean, the fit ran, the trust report took the bass
    in at a score of 100, and the mean stood 1.35 dB off the state of
    the three there: a power average leans to the louder state, and a
    mean of two states is a curve the device plays in neither. His
    rule again: a take not counted clean is not counted at all. The
    argument three takes have among themselves is settled by the
    three clean takes the fit waits for -- a take apart loses only
    to three that agree, an even split names no one, and its spread
    is the band's to judge. He deletes such a take and measures
    again; it stays on the canvas only to be studied.

    Judged among the clean takes, level moves aligned as the mean
    aligns them (gain_comp_factors over their recorded gains; with
    one unknown, the raw curves), on the grid's own `ppo`."""
    clean = [r for r in recs if take_quality(r) == TAKE_CLEAN]
    f = gain_comp_factors([r.soft_vol for r in clean])
    shifts = ({r.id: 20.0 * math.log10(k) for r, k in zip(clean, f)}
              if f is not None else None)
    odd = odd_takes(clean, shifts, ppo)
    return [r for r in clean if r.id not in odd], odd


@dataclass
class TakeOutcome:
    """What one MeasureSession.take() call produced.

    kind == "take": `take` is the accepted TakeRecord and `spread_db`
    the per-frequency std (ddof=1) across the channel's takes that
    count (None until there are two) -- the live fan and its width.
    A take() has ONE outcome now. Searching for a level is a different
    job with a different owner -- level_run.hunt -- and this class used
    to carry two more kinds because the two jobs shared a method.
    `notes` are printable warnings in the CLI's exact wording.
    """
    kind: str
    take: TakeRecord = None
    spread_db: object = None
    level: dict = None
    notes: list = field(default_factory=list)


class MeasureSession:
    """Single-take measurement lifecycle for the CLI and the wizard.

    Preconditions run in the constructor and raise RefusalError before
    anything is played or changed. __enter__ writes the sweep files
    -- into a throwaway tempdir when cfg.save_dir is unset, wiped again
    on __exit__: the canvas in the profile is the artifact, not the
    wavs -- and engages foreign-stream muting and the profile bypass
    (restored on ANY exit). take(channel) runs one physical sweep and
    returns a
    TakeOutcome; discard() drops a bad take from the accumulation (the
    wav stays on disk for the session's lifetime, ids are never
    reused); finalize(channel) assembles the channel's result via
    measure_core and writes it as JSON only when out_path is given.
    No printing, no prompts: decisions surface as outcomes, warning
    texts as `notes`.

    A channel here is a TARGET, and the takes are kept under whatever
    names it: the window's target names ("FL"), or the command line's
    sink channel indexes. Kept by name, they survive the window's list
    of targets changing -- one added, removed or moved to another
    output is a new pairing (set_play_map), not a new session.
    """

    def __init__(self, cfg, resolve=True, dump=None):
        if cfg.channels < 1:
            raise RefusalError("channels must be >= 1")
        self.cfg = cfg
        self.precondition_notes = []

        # The unresolved skeleton: enough for adopting canvas
        # takes, statistics and parking -- a session for an
        # absent sink is livable (the gone Measure window browses
        # and refits offline). The graph is consulted at resolve
        # time: at construction by default, or at __enter__ for a
        # deferred birth -- which also means the live
        # preconditions are FRESH at arming instead of stale from
        # open time.
        self.sink = None
        self.source = None
        self.sink_ident = {"name": cfg.sink,
                           "description": cfg.device or cfg.sink}
        self.source_ident = {"name": cfg.source}
        self.sink_layout = []
        self.output_keys = []
        self.volume_start = None
        self._gain_now = None
        self._raw0 = None
        self.foreign = []
        self._resolved = False
        if resolve:
            # the caller's graph picture when it has one: a session is
            # built at every window open and again at every change of
            # rig or pairing, and each pw-dump here was a subprocess on
            # the main loop between the click and the window
            self._resolve(dump if dump is not None else pw_dump())

        self.sweep = mc.generate_sweep(cfg.samples, cfg.fs, cfg.f_start,
                                       cfg.f_end)
        self.wav_duration = (cfg.pre_silence + self.sweep.duration_s
                             + cfg.post_silence)
        self.freqs = mc.log_grid()          # process_takes' exact grid
        slug = re.sub(r"[^\w.+-]+", "_",
                      cfg.device or self.sink_ident["name"]
                      or "device").strip("_")
        dbg = os.environ.get(DEBUG_RAW_ENV)
        if dbg and not cfg.save_dir:
            # the debug hand: an investigation sometimes needs the
            # RAW material -- the sweep files, every take and
            # its multichannel raw capture -- and the
            # profile is the wrong home for megabytes of base64
            # (the package stays bare; the canvas is the record).
            # Both halves already existed unwired: save_dir keeps
            # the session dir, raw_capture_dump writes the raw
            # captures. The environment hand joins them; an
            # explicit save_dir outranks it.
            cfg.save_dir = os.path.expanduser(dbg)
            cfg.raw_capture_dump = True
        if cfg.save_dir:
            self.outdir = os.path.join(
                cfg.save_dir,
                "%s_%s" % (slug,
                           datetime.now().strftime("%Y%m%d-%H%M%S")))
        else:                     # nothing here is worth keeping: the
            self.outdir = None    # canvas in the profile is the record
        self._ephemeral = not cfg.save_dir
        self._slug = slug

        self.wav = None                     # written on __enter__
        self.started_utc = None             # stamped on __enter__
        self.path_clean = None
        self.eq_state = None
        self._cancel = threading.Event()    # set by cancel() to abort a sweep
        # NONE MEANS NOBODY HAS ESTABLISHED A LEVEL YET, and the
        # sink's own listening volume is not one: wearing it made
        # an unarmed session report a level nobody chose -- the
        # very fallback the window's refresh docstring warns
        # about, alive one floor down. cfg seeds this once, at
        # birth; after that set_level() is the only writer.
        self._v_cur = cfg.start_volume
        self._level_found = None            # a search's own words, if any
        self._headroom = {}                 # ch key -> the map's rungs
        self._take_seq = 0                  # accepted captures, never reused
        self._takes = {}                    # channel -> [(record, samples)]
        self._judgements = {}   # channel -> (records, judge() of them)

    def _resolve(self, dump):
        """Consult the live graph: identities, layout, volume,
        foreign streams. All RefusalErrors of the old
        construction-time preconditions live here; a deferred
        birth meets them at __enter__ instead."""
        tools = ["pw-dump", "pw-metadata", "pw-play", "pw-record"]
        if self.cfg.mute_others:
            tools.append("pw-cli")
        require_tools(tools)
        self.sink = resolve_node(dump, self.cfg.sink, "Audio/Sink")
        self.sink_ident = check_sink_identity(self.sink, dump)
        self.source = resolve_node(dump, self.cfg.source,
                                   "Audio/Source")
        src_p = _props(self.source)
        if src_p.get("media.class") != "Audio/Source":
            raise RefusalError(
                "capture target %r is %r, expected Audio/Source"
                % (self.cfg.source, src_p.get("media.class")))
        if not (src_p.get("device.api") or "").startswith("alsa"):
            self.precondition_notes.append(
                "WARNING: mic source device.api is %r; measurement "
                "mics are expected on USB/ALSA"
                % src_p.get("device.api"))
        self._read_input(dump)
        self._read_outputs(dump)

        v0, raw0, muted = sink_volume_state(dump, self.sink["id"])
        if muted:
            # NOT A REFUSAL ANY MORE. It was one because clearing the
            # mute rode on writing the volume, and a sink already
            # standing at the measurement level got neither -- so the
            # session refused rather than play a sweep into silence.
            # The moratorium now clears and restores the mute on its
            # own, as it does the level: they are two knobs, not one
            # act with a passenger. What survives is the note, because
            # the level restored afterwards is a level nobody was
            # listening at.
            self.precondition_notes.append(
                "the sink was muted; it is unmuted for each sweep and "
                "muted again after, and the level recorded as the "
                "listening one is whatever the fader held")
        if v0 is None:
            self.precondition_notes.append(
                "WARNING: could not read the sink volume from "
                "pw-dump")
        self.volume_start = v0
        self._raw0 = raw0

        self.foreign = foreign_streams(dump, self.sink["id"])
        if self.foreign and not self.cfg.mute_others:
            raise RefusalError(
                "other streams are playing into this sink (a sweep "
                "on top of them is not a measurement):\n  %s\nstop "
                "them or re-run with --mute-others" % "\n  ".join(
                    "id %(id)s  %(node_name)s  app=%(app)s" % s
                    for s in self.foreign))
        self._resolved = True

    # -- lifecycle ----------------------------------------------------------

    def __enter__(self):
        return self.arm(None if self._resolved else pw_dump())

    def arm(self, dump):
        """The window supplies its latest graph. Only the CLI pulls one here."""
        if not self._resolved:
            if dump is None:
                raise RefusalError("No PipeWire snapshot available yet.")
            self._resolve(dump)
        if self.outdir is None:             # ephemeral working dir
            self.outdir = tempfile.mkdtemp(
                prefix="per-device-eq-%s-" % self._slug)
        elif self.wav is None:
            # Two sessions opened in the same second both start at 001.
            base = self.outdir
            for n in count(1):
                folder = base if n == 1 else f"{base}-{n:02d}"
                try:
                    os.makedirs(folder)
                except FileExistsError:
                    continue
                self.outdir = folder
                break
        self.started_utc = _utc_now()
        self.wav = write_sweep_files(self.outdir, self.sweep,
                                     self.cfg.pre_silence,
                                     self.cfg.post_silence)
        return self

    def __exit__(self, *exc):
        # NOTHING TO UNWIND: the hardware is claimed and given back
        # per sweep, inside take(), and the level search that used to
        # register a restore here lives in level_run now. What is left
        # is the throwaway directory.
        if self._ephemeral and self.outdir:
            shutil.rmtree(self.outdir, ignore_errors=True)
            self.outdir = None
            self.wav = None       # take() after exit fails loudly again
        return False

    # -- one physical sweep --------------------------------------------------

    def cancel(self):
        """Abort the sweep in flight (from the Stop button, on another
        thread): the running take() raises MeasureCancelled, its child
        processes are killed and the partial capture is dropped. A no-op
        when nothing is playing -- take() clears the flag as it starts."""
        self._cancel.set()

    def set_level(self, cubic, found=None):
        """The level this session's sweeps play at.

        Nothing to freeze: a session records takes and does not search.
        Whoever wants a level searched runs level_run.hunt and passes
        the number it returns.

        `found` is that search's own description of itself, carried
        verbatim into the passport. The session does not read it --
        interpreting it would put the search back inside here through
        the schema.
        """
        # Undo of the first manual level restores an unlevelled session.
        self._v_cur = None if cubic is None else max(0.0, min(1.0, float(cubic)))
        if found is not None:
            self._level_found = dict(found)

    def set_headroom(self, ch_key, rungs):
        """The search's epilogue for one channel, carried verbatim.

        As with the search's own words above, the session does not
        read this: interpreting a map here would put the walk back
        inside the session through the schema.
        """
        if rungs:
            self._headroom[str(ch_key)] = list(rungs)
        else:
            self._headroom.pop(str(ch_key), None)

    def _meas_volume_arg(self):
        """The measurement volume for this sweep, or None when the
        sink already stands there: a no-op toggle must write nothing
        and must not trigger the settle or the Bluetooth warm-up."""
        if self._v_cur is None or self.volume_start is None:
            return None
        if abs(self._v_cur - self.volume_start) < 1e-4:
            return None                     # nothing to change
        return self._v_cur

    def _warm_sink(self):
        """Play BT_WARM_S of silence to the sink. A Bluetooth headset
        applies absolute volume asynchronously and may be resuming
        from A2DP suspend; the observed field failure was a sweep
        whose head played at the OLD volume with the 6 dB step landing
        three seconds in -- a mixed-level take no gate can repair.
        The silence wakes the link and gives the volume time to land
        before the real sweep starts. Best-effort: a failed warm-up
        must never fail the take."""
        try:
            import soundfile as sf
            wav = os.path.join(self.outdir, "warmup-silence.wav")
            if not os.path.exists(wav):
                sf.write(wav, np.zeros(int(BT_WARM_S * self.sweep.fs),
                                       dtype=np.float32),
                         self.sweep.fs)
            pw_backend.backend().play(
                self.sink["id"], wav).wait(timeout=BT_WARM_S + 5.0)
        except Exception:
            pass

    def _applied_gains(self, idx):
        """The sink's applied volumes for sink channel `idx`, the one the
        sweep played through, read from the node while the measurement
        level is engaged: (channelVolumes entry, softVolumes entry),
        linear, None when unreadable. Read AFTER the sweep so the server
        had the whole take to settle any just-written volume. Metadata
        must never break a sweep, hence the broad catch."""
        try:
            cv, sv = sink_applied_volumes(pw_dump(), self.sink["id"])
        except Exception:
            return None, None

        def pick(arr):
            if not arr:
                return None
            if idx is not None and 0 <= idx < len(arr):
                return arr[idx]
            return sum(arr) / len(arr)
        return pick(cv), pick(sv)

    def set_play_map(self, play_map, device=None):
        """The pairing changed: a target was added, removed or moved to
        another output. Each sweep reads it as it starts, so one already
        playing keeps the output it started on; nothing else here
        depends on it -- the takes are kept under the targets' names."""
        self.cfg.play_device = device
        self.cfg.play_map = dict(play_map) if play_map is not None \
            else None

    def _sink_index(self, channel):
        """The sink channel a target sweeps through: the pairing when
        there is one, the target itself otherwise -- the command line
        names its targets by sink index."""
        pm = self.cfg.play_map
        if pm is None:
            return channel
        output = pm.get(channel)
        if isinstance(output, str):
            if self.output_keys.count(output) != 1:
                return None
            return self.output_keys.index(output)
        return output

    def _read_input(self, dump):
        # The CM106 mic and line jacks share a node. Read the jack's
        # name, device key and gain from the same set of input routes.
        self.source_ident = node_ident(self.source)
        name = self.source_ident["name"]
        self._input_routes = pw_backend.input_routes(name, dump)
        self.source_ident["route"] = pw_backend.active_port(self._input_routes)
        self.source_ident["key"] = pw_backend.key_from_routes(name, self._input_routes)

    def _read_outputs(self, dump):
        # These two lists can use different names for the same wire.
        # On the M62 the user chooses an AUX, pw-play may need e.g. SL.
        name = self.sink_ident["name"]
        self.output_keys = pw_backend.sink_channels(name, dump)
        self.sink_layout = _aim_layout(name, dump)

    def _playback(self, channel, dump):
        """Validate the route before a sweep can fall back to plain mono."""
        idx = self._sink_index(channel)
        if self.cfg.play_map is not None:
            name = self.sink_ident["name"]
            if (self.cfg.play_device and self.cfg.play_device !=
                    pw_backend.device_key(name, "Output", dump)):
                raise RefusalError("The output device changed. Check Sweep via.")
            if (idx is None or not 0 <= idx < len(self.output_keys)
                    or len(self.output_keys) != len(self.sink_layout)):
                raise RefusalError("Check the sweep output for %s." % channel)
            port = self.sink_layout[idx].split(".")[0]
            if not port or sum(p.split(".")[0] == port for p in self.sink_layout) != 1:
                raise RefusalError("Cannot address output %s individually."
                                   % self.output_keys[idx])
        output = (self.output_keys[idx]
                  if idx is not None and 0 <= idx < len(self.output_keys) else None)
        return idx, output

    def prepare_sweep(self, channel):
        """Resolve both endpoints for a take or a complete level walk."""
        cfg = self.cfg
        # Names are identity, ids are addresses, and PipeWire
        # recycles addresses on graph churn: the ids resolved at
        # enter time can point at a RECYCLED number by the next
        # take (the field caught a webcam wearing the mic's old
        # id -- the pin held, the address lied). Every take
        # re-resolves both ends by name, fresh; an absent end
        # fails to open, honestly, before anything is spawned.
        dump = pw_dump()
        try:
            self.sink = resolve_node(dump, cfg.sink, "Audio/Sink")
        except RefusalError:
            raise MeasureError(
                "output device %r failed to open: it is not in "
                "the graph" % (cfg.device or cfg.sink))
        try:
            self.source = resolve_node(dump, cfg.source,
                                       "Audio/Source")
        except RefusalError:
            raise MeasureError(
                "capture device %r failed to open: it is not in "
                "the graph" % cfg.source)
        self.sink_ident = check_sink_identity(self.sink, dump)
        self._read_input(dump)
        self._read_outputs(dump)
        return self._playback(channel, dump)

    def _channel_map(self, channel):
        """The position for pw-play --channel-map, e.g. 'FL'. A mono
        sweep tagged with one position plays only that speaker, because
        PipeWire routes it by NAME.

        The name is read from the SINK'S OWN layout rather than from
        the profile: a card that calls its outputs AUX0..AUX9 matches
        nothing when handed 'FL', and a sweep that matches nothing is
        spread over every channel instead of one. None for a mono sink
        or an index outside the layout -- then the plain mono sweep is
        the honest thing to play."""
        n = len(self.sink_layout)
        idx = self._sink_index(channel)
        if idx is None or n <= 1 or not 0 <= idx < n:
            return None
        return self.sink_layout[idx].split(".")[0]

    def take(self, channel, analyze=None, capture_gain=None):
        """One sweep played and captured, analyzed on capture column
        `analyze` but stored under `channel`, the target, so one capture
        column can feed several targets (e.g. measure the left cup on
        the right mic). `analyze` defaults to `channel` for a caller
        that names its targets by sink index, the command line.

        `capture_gain` is what the caller put that column at before
        calling in, [cubic, kind]; without it the session reads the
        gain off the graph."""
        rec, samples, notes = self.capture(channel, analyze, capture_gain)
        self.add_capture(rec, samples)
        return TakeOutcome("take", take=rec,
                           spread_db=self.spread_db(channel), notes=notes)

    def add_capture(self, rec, samples):
        """Publish a finished capture on the thread that owns the takes."""
        entries = self._takes.setdefault(rec.channel, [])
        entries.append((rec, samples))
        # A previous row can be deleted while the worker is recording.
        self._label_wav(rec, len(entries))

    def _take_paths(self, channel, seq, number, discarded=False):
        """The target and its row match Measure, even with a shared mic."""
        if isinstance(channel, str):
            target = re.sub(r"[^\w.+-]+", "_", channel)
            stem = f"{seq:03d}-{target}-take{number:02d}"
            if discarded:
                stem += "-discarded"
            raw = stem + "-raw"
        else:
            # The CLI measures a single numeric channel per invocation.
            stem, raw = f"take{seq:02d}", f"raw{seq:02d}"
        return (os.path.join(self.outdir, stem + ".wav"),
                os.path.join(self.outdir, raw + ".wav"))

    def _label_wav(self, rec, number, discarded=False):
        """Follow edits in the current debug directory. The fixed prefix
        keeps each pair separate even when two takes trade row numbers.
        """
        if (not rec.wav_path or not isinstance(rec.channel, str)
                or self._ephemeral or os.path.dirname(rec.wav_path) != self.outdir):
            return
        wav, raw = self._take_paths(rec.channel, rec.id, number, discarded)
        if wav == rec.wav_path:
            return
        old_raw = os.path.splitext(rec.wav_path)[0] + "-raw.wav"
        try:
            if os.path.lexists(wav) or os.path.lexists(raw):
                raise FileExistsError("destination already exists")
            paired = self.cfg.raw_capture_dump and os.path.exists(old_raw)
            if paired:
                os.rename(old_raw, raw)
            try:
                os.rename(rec.wav_path, wav)
            except OSError:
                if paired:
                    os.rename(raw, old_raw)
                raise
            rec.wav_path = wav
        except OSError as e:
            # A moved or read-only debug folder must not break Undo.
            debug.log("Could not relabel take WAVs", rec.wav_path, e)

    def _renumber_wavs(self, entries, start):
        for i in range(start, len(entries)):
            self._label_wav(entries[i][0], i + 1)

    def capture(self, channel, analyze=None, capture_gain=None, limit=None):
        """Play and analyse a sweep without changing the visible take list."""
        cfg = self.cfg
        a = channel if analyze is None else analyze
        if not 0 <= a < cfg.channels:
            raise RefusalError("capture column %d out of range for a "
                               "%d-channel capture" % (a, cfg.channels))
        if cfg.play_map is not None and cfg.play_map.get(channel) is None:
            # a sweep with no output to aim at would be played as plain
            # mono into EVERY channel, and the curve that came back
            # would look like a measurement while being a mixture
            raise RefusalError("%s is paired with no output; pair it "
                               "before measuring" % channel)
        if self.wav is None:
            raise MeasureError("session not entered (use `with session:`)")
        wav, raw = self._take_paths(channel, self._take_seq + 1,
                                    len(self._takes.get(channel, ())) + 1)
        if not cfg.raw_capture_dump:
            return self._capture(channel, a, capture_gain, limit, wav, None)

        # A refusal does not consume a take number. Reserve a fresh name
        # for each attempt and give only a successful one its take's ID.
        stem = os.path.splitext(os.path.basename(raw))[0]
        if not isinstance(channel, str):
            stem += f"-{channel}"
        for attempt in count(1):
            name = f"rejected-{stem}-{attempt:02d}.wav"
            path = os.path.join(self.outdir, name)
            try:
                open(path, "xb").close()
                break
            except FileExistsError:
                continue
        try:
            result = self._capture(channel, a, capture_gain, limit, wav, path)
        except Exception:
            try:
                if os.path.getsize(path):
                    debug.log("Rejected capture saved to", path)
                else:
                    os.unlink(path)  # stopped before run_take wrote a capture
            except OSError as e:
                debug.log("Could not check the raw capture", path, e)
            raise
        try:
            os.replace(path, raw)
        except OSError as e:
            # The take itself was already saved successfully.
            debug.log("Could not rename accepted raw capture", path, e)
        return result

    def _capture(self, channel, a, capture_gain, limit, wav_path, raw_path):
        cfg = self.cfg
        played, output = self.prepare_sweep(channel)
        # what the card's input gain IS at this sweep. The window puts
        # it on the card right before calling in and says what it put:
        # a node read back now can still show the number from before
        # the write, and it is the average of the columns, true of
        # neither once two differ. A caller that set nothing -- the
        # command line -- leaves the session to read the graph.
        self._gain_now = (list(capture_gain) if capture_gain
                          else pw_backend.capture_gain_of_node(
                              self.source, self._input_routes, a))
        self._pending = None                # a new sweep supersedes it
        self._cancel.clear()                # fresh; cancel() sets it to abort
        cmap = self._channel_map(channel)
        vol_arg = self._meas_volume_arg()
        if limit is not None:
            limit = limit.with_cancel(self._cancel)
            limit.check(self._v_cur)
            # The opening volume can be stale by the time Play is pressed.
            vol_arg = self._v_cur
        auth = pw_backend.backend()
        self.eq_state = auth.moratorium_begin(
            self.sink_ident["name"], vol_arg,
            mute_others=bool(cfg.mute_others))
        muted = set(auth.moratorium_muted_ids())
        for st in self.foreign:
            if st["id"] in muted:
                st["muted_for_measure"] = True
        try:
            changed = vol_arg is not None
            if changed:
                # readback settle on EVERY transport; the
                # warm-up stays as the Bluetooth link wake
                settled = await_sink_volume(self.sink["id"], self._v_cur)
                if limit is not None and not settled:
                    raise RefusalError("Cannot confirm the measurement volume.")
                if (self.sink_ident.get("device_api")
                        or "").startswith("bluez"):
                    self._warm_sink()
            vstop = threading.Event()
            if os.environ.get("PDEQ_TRACE_VOL"):
                watch_volume_ends(self.sink["id"], vstop, self.source["id"])
            try:
                data, info = run_take(self.sink, self.source, self.wav,
                                      self.wav_duration, cfg.channels,
                                      self.sweep.fs,
                                      verify=self.path_clean is None,
                                      raw_dump_path=raw_path,
                                      cancel=limit if limit is not None else self._cancel,
                                      channel_map=cmap, limit=limit,
                                      level=vol_arg)
                gains = self._applied_gains(played)
            finally:
                vstop.set()
        finally:
            auth.moratorium_end()   # volume, EQ, unmute -- right after
        if info is not None:
            self.path_clean = info

        notes = []
        # diagnostic: scan ALL channels, not just the one we analyze,
        # so a glitch on the other channel isn't invisible
        for c in range(data.shape[1]):
            w = np.nonzero(~np.isfinite(data[:, c]))[0]
            if w.size:
                notes.append("note: %d non-finite sample(s) on channel %d "
                             "at %s of %d"
                             % (w.size, c, list(w[:6]), data.shape[0]))
        chan = data[:, a]
        where = np.nonzero(~np.isfinite(chan))[0]
        bad = int(where.size)
        if bad:
            limit = max(1, int(REPAIR_MAX_MS / 1000.0 * self.sweep.fs))
            if bad > limit or bad >= len(chan):
                raise FaultyCaptureError(a, cfg.channels, bad)
            chan = repair_nonfinite(chan)
            data = data.copy()
            data[:, a] = chan               # keep the saved take finite
            notes.append("WARNING: interpolated %d non-finite capture "
                         "sample(s) on column %d at %s of %d -- a benign "
                         "single-sample glitch during the sweep; the take "
                         "is unaffected."
                         % (bad, a, list(where[:6]), len(chan)))
        pk = peak_dbfs(chan)
        clipped = int(np.count_nonzero(np.abs(chan) >= FULLSCALE))
        if clipped:
            notes.append("WARNING: %d sample(s) at full scale -- the sweep "
                         "is clipped and this take is unusable; lower the "
                         "sink volume (or use --auto-level) and remeasure."
                         % clipped)
        elif pk >= HOT_DBFS:
            notes.append("WARNING: capture peak %.1f dBFS leaves little "
                         "headroom (risk of inter-sample clipping); "
                         "consider a lower level, or let the level "
                         "search choose one." % pk)

        return self._accept(channel, data, chan, pk, clipped, bad, notes, wav_path,
                            gains, capture=a, output=output)

    def _accept(self, channel, data, chan, pk, clipped, repaired, notes, wav_path,
                gains=(None, None), capture=None, output=None):
        t = mc.analyze_take(chan, self.sweep, self.freqs, keep_ir=True)
        require_complete_sweep(t, chan, self.sweep)
        self._take_seq += 1
        save_take_wav(wav_path, data, self.sweep.fs)
        # WARNED FROM THE ANALYSIS, not the quick estimate. The take
        # already carries the analysed SNR and prints it; warning from
        # a second number put two figures about one recording side by
        # side -- "SNR 46.1 dB" over "WARNING: low SNR (2.9 dB)" -- and
        # the quick one is the wrong of the two here: it finds the
        # sweep's onset by a threshold ten times the pre-roll, which a
        # card with fixed spikes in its pre-roll defeats.
        snr = t.snr_db if t.snr_db is not None else self._quick_snr(chan)[0]
        if snr is not None and math.isfinite(float(snr)) \
                and float(snr) < mc.SNR_WARN_DB:
            notes.append("WARNING: low SNR (%.1f dB): raise the level or "
                         "kill the noise source" % float(snr))
        rec = TakeRecord(self._take_seq, channel, self.freqs, t.mag_db,
                         t.delay_ms, t.snr_db, pk, clipped, repaired, wav_path,
                         chan_vol=gains[0], soft_vol=gains[1],
                         noise_dbfs=t.noise_dbfs,
                         capture_channel=capture, output_channel=output,
                         capture_gain=getattr(self, "_gain_now", None),
                         created_utc=_utc_now(),
                         h2_db=t.h2_db, h3_db=t.h3_db,
                         thd_db=t.thd_db,
                         thd_noise_db=t.thd_noise_db,
                         hohd_db=t.hohd_db,
                         hohd_floor_db=t.hohd_floor_db, linear_ir=t.linear_ir)
        # whether the headline figure is a measurement or a bound is
        # a fact about the take, so it rides with the take rather than
        # a status line the next sweep wipes
        bound = mb.thd_bound_note(rec)
        if bound:
            notes.append(bound)
        return rec, chan, notes

    def _quick_snr(self, chan):
        """Fast per-take (snr, noise_dbfs) so a noisy room is caught
        before the next reseat and the auto-level can target SNR.
        Onset = first sustained crossing of 10x the pre-roll RMS;
        threshold and wording match the core. (None, None) when no
        onset is found."""
        fs = self.sweep.fs
        head = chan[:int(0.4 * fs)]
        noise = math.sqrt(float(np.mean(head ** 2))) if len(head) else 0.0
        thr = max(10.0 * noise, 1e-6)
        over = np.flatnonzero(np.abs(chan) > thr)
        if not len(over):
            return None, None
        snr, _, noise_db = mc.estimate_snr(chan, int(over[0]),
                                           self.sweep)
        return snr, noise_db

    # -- the accumulated fan --------------------------------------------------

    def takes_of(self, channel):
        """The channel's accepted TakeRecords, oldest first."""
        return [rec for rec, _ in self._takes.get(channel, [])]

    def adopt_take(self, channel, rec, position=None):
        """Seed the accumulation with a take from a previous session
        (the profile's canvas): the take list, the counts, the
        spread statistics and the quality gates treat it as one of
        their own. An optional impulse cannot replace a raw recording.
        Only a canvas re-fit can use these takes."""
        rec.freq_hz = np.asarray(rec.freq_hz, float)
        rec.mag_db = np.asarray(rec.mag_db, float)
        entries = self._takes.setdefault(channel, [])
        pos = len(entries) if position is None else position
        entries.insert(pos, (rec, None))
        self._renumber_wavs(entries, pos)

    def _comp_factors(self, entries):
        """gain_comp_factors over the entries' recorded soft gains;
        None disables compensation (an unknown gain, or no takes)."""
        return gain_comp_factors([rec.soft_vol for rec, _ in entries])

    def comp_shift_db(self, channel):
        """Per-take dB shifts aligning the channel's accepted takes onto
        the mean's reference -- the quietest recorded software gain of
        the takes that count, or of all of them while none does -- in
        takes_of() order; None when compensation is off (an unknown
        gain among those, or no takes).

        A TAKE THAT DOES NOT COUNT IS DRAWN WHERE THE MEAN WOULD HOLD
        IT. The shifts and the mean share one reference, or every take
        is drawn off a mean it agrees with. A flagged take played too
        quietly -- the hand turns the level up after it -- is the
        quietest of all and counts for nothing, so the reference is
        taken from the takes that count, and such a take comes out
        above zero; with a gain of its own unknown, at zero."""
        entries = self._takes.get(channel, [])
        base = self._counted(channel) or entries
        if self._comp_factors(base) is None:
            return None
        ref = min(_gain(rec.soft_vol) for rec, _ in base)
        return [20.0 * math.log10(ref / g) if g is not None else 0.0
                for g in (_gain(rec.soft_vol) for rec, _ in entries)]

    def judged(self, channel):
        """judge() over the channel's takes, on the session's grid
        (log_grid()'s, the grid of every take it holds): the records
        that count, and {take id: bands} of the clean ones that stand
        apart. Kept until the channel's takes change -- the mean, the
        trust bound, the spread driver and the window ask it many
        times a refresh, and the odd-take judge reads every take
        against the others."""
        recs = [rec for rec, _ in self._takes.get(channel, [])]
        kept = self._judgements.get(channel)
        if kept is None or len(kept[0]) != len(recs) \
                or any(a is not b for a, b in zip(kept[0], recs)):
            kept = (recs, judge(recs))
            self._judgements[channel] = kept
        return kept[1]

    def _counted(self, channel, exclude_id=None):
        """The channel's entries that count (judged()), oldest first,
        `exclude_id` left out of them. A take left out is not judged
        again: the others stand with each other as they did."""
        ids = {rec.id for rec in self.judged(channel)[0]}
        return [e for e in self._takes.get(channel, [])
                if e[0].id in ids
                and (exclude_id is None or e[0].id != exclude_id)]

    def average_and_spread(self, channel, exclude_id=None):
        """Mean curve + take-to-take spread of the channel's takes that
        count, with recorded level moves compensated: each curve is
        shifted down by its take's known software-gain excess over the
        quietest of them, so a manual level change or a re-level
        between takes neither smears the mean nor widens the corridor.
        Unknown gains fall back to the raw curves. The exact alignment
        finalize applies to the samples, so the live fan shows what the
        result will average. (None, None) while no take counts; spread
        is None until two do.

        Only a take that counts is in this arithmetic (judged()). The
        others still exist, are still shown and can still be deleted
        by hand. A capture that heard NOTHING was the first left out:
        averaging it dragged the mean two hundred decibels away from
        every real take while the spread -- the same call, one line
        down -- opened to the width of the canvas and painted the
        whole picture in untrustworthy red; the field saw exactly
        that and asked what the pink was."""
        entries = self._counted(channel, exclude_id)
        if not entries:
            return None, None
        mags = [rec.mag_db for rec, _ in entries]
        factors = self._comp_factors(entries)
        if factors is not None:
            mags = [m + 20.0 * math.log10(k)
                    for m, k in zip(mags, factors)]
        return mc.average_takes(mags)

    def spread_db(self, channel, exclude_id=None):
        """Per-frequency std (ddof=1) across the channel's takes that
        count, level moves compensated; None until there are two. The
        live fan's width."""
        return self.average_and_spread(channel, exclude_id)[1]

    def _trust_mask(self, thresh, exclude=None):
        """(freqs, ok) under the confidence bound, or None without
        statistics. The judged quantity is not the point estimate but
        the upper TRUST_CONFIDENCE bound on each channel's spread,
        s*sqrt(df/chi2_a(df)): a sample std of three takes must not
        flip trust back up while an outlier seating sits in the
        sample. Trust is earned by accumulating agreeing takes --
        x2.42 at two, x1.61 at three, approaching 1 -- or restored by
        deleting the outlier, never by dilution. Shared by the
        ceiling (the auto EQ handle) and the spread driver. The bound
        is paid by the takes the spread is taken over, the ones that
        count: a silent take counted toward it while the spread left
        it out, and bought two takes the x1.61 of three."""
        combined = None
        for c in self._takes:
            entries = self._counted(c, exclude)
            if len(entries) < 2:
                continue
            sp = self.spread_db(c, exclude_id=exclude)
            if sp is None:
                continue
            sp = spread_trust_bound(sp, len(entries))
            combined = (sp if combined is None
                        else np.maximum(combined, sp))
        if combined is None:
            return None
        return np.asarray(self.freqs, float), combined <= thresh

    def trusted_ceiling_hz(self, thresh=SPREAD_MAX_DB):
        """Highest frequency the take-to-take statistics still trust:
        scanning DOWN from the top of the grid, the top of the first
        at-least-1/6-octave run where the bound (see _trust_mask)
        stays under `thresh`. A red island lower in the band does not
        pull the ceiling (it is visible on the strip and is the left
        handle's business); the HF cliff does, to its edge exactly.
        None while no channel has two takes. The bars on the strip
        keep showing the point estimate: they say what happened, the
        ceiling says what cannot be ruled out, so it may sit below
        the red. The statistics only mean what the takes vary over:
        reseat between takes, or the spread flatters the seating."""
        m = self._trust_mask(thresh)
        if m is None:
            return None
        return trusted_band_hz(*m)[1]

    def trusted_floor_hz(self, thresh=SPREAD_MAX_DB):
        """Mirror of trusted_ceiling_hz for the bottom of the band:
        scanning UP from the bottom of the grid, the bottom of the
        first at-least-1/6-octave trusted run under the bound. A red
        island mid-band does not push the floor up; a bass cliff (a
        seal that seats differently every take) does, to its edge
        exactly. None while no channel has two takes."""
        m = self._trust_mask(thresh)
        if m is None:
            return None
        return trusted_band_hz(*m)[0]

    def _trusted_octaves(self, thresh, exclude=None):
        """Total trustworthy bandwidth in octaves under the bound,
        with an optional take excluded."""
        m = self._trust_mask(thresh, exclude)
        if m is None:
            return None
        f, ok = m
        step = math.log2(f[-1] / f[0]) / max(1, len(f) - 1)
        return float(ok.sum()) * step

    def drive_shift_db(self, src, dst):
        """dB to add to `src`'s compensated mean to place it at
        `dst`'s drive -- the display-side twin of balance_trims'
        accounting, so an on-screen offset between two channels is
        the TRUE acoustic difference, not a trace of different sweep
        levels. 0.0 when both were driven identically; None when a
        difference exists but cannot be known, mirroring the trim's
        validity gate: the gains of every take the two means are made
        of -- the takes that count -- must be usable, and either the
        volume was applied in software (softVolumes track
        channelVolumes) or every such take of both channels sat at one
        identical volume, which cancels an unknown hardware law."""
        pairs = []
        for c in (src, dst):
            entries = self._counted(c)
            if not entries:
                return None
            for rec, _ in entries:
                sv, cv = rec.soft_vol, rec.chan_vol
                try:
                    sv, cv = float(sv), float(cv)
                except (TypeError, ValueError):
                    return None
                if not (math.isfinite(sv) and math.isfinite(cv)) \
                        or sv <= 0 or cv <= 0:
                    return None
                pairs.append((sv, cv))
        software = all(math.isclose(sv, cv, rel_tol=1e-3,
                                    abs_tol=1e-6)
                       for sv, cv in pairs)
        one_vol = all(math.isclose(cv, pairs[0][1], rel_tol=1e-3,
                                   abs_tol=1e-6) for _, cv in pairs)
        if not (software or one_vol):
            return None
        gm = {}
        for c in (src, dst):
            softs = [rec.soft_vol for rec, _ in self._counted(c)]
            gm[c] = 20.0 * math.log10(min(softs))
        return gm[dst] - gm[src]

    def spread_driver(self, thresh=SPREAD_MAX_DB):
        """The one take that counts whose removal wins back the most
        trustworthy BANDWIDTH, as (take_id, octaves_regained), or
        None. Judged over the whole band, not the ceiling: a
        seal-leak take poisons the bass while the ceiling stays
        pinned by an HF region red in every take, and a ceiling-only
        verdict stays silent about it (observed in the field within
        a day of shipping it). Leave-one-out over channels with at
        least three takes that count (removing one of two leaves no
        statistics at all; one that does not count is in none of
        them to remove), the reduced sample honestly paying the higher
        confidence factor. A real improvement is required
        (DRIVER_MIN_OCT): when the scatter is spread evenly over the
        takes, deleting any one of them fixes nothing and nothing is
        flagged -- a highlight that cannot deliver on its promise
        would be a lie."""
        base = self._trusted_octaves(thresh)
        if base is None:
            return None
        best = None
        for c in self._takes:
            entries = self._counted(c)
            if len(entries) < 3:
                continue
            for rec, _ in entries:
                oc = self._trusted_octaves(thresh, exclude=rec.id)
                if oc is None:
                    continue
                gain = oc - base
                if gain < DRIVER_MIN_OCT:
                    continue
                if best is None or gain > best[1]:
                    best = (rec.id, gain)
        return best

    def discard(self, channel, take_id):
        """Drop a bad take from the accumulation. The wav stays on disk
        as evidence. Its sequence number is never reused."""
        entries = self._takes.get(channel, [])
        for i, (rec, _) in enumerate(entries):
            if rec.id == take_id:
                del entries[i]
                self._label_wav(rec, i + 1, discarded=True)
                self._renumber_wavs(entries, i)
                return rec
        raise MeasureError("no take %s on channel %s" % (take_id, channel))

    # -- result ---------------------------------------------------------------

    def finalize(self, channel, out_path=None, cal=None):
        """Average the channel's takes that count into a result dict via
        measure_core.process_takes; out_path, when given, also writes
        the dict as JSON (the CLI's result.json -- the wizard keeps it
        in memory and stores the canvas in the profile instead).

        cal defaults to the session's cfg.cal; pass cal= to override per
        channel. The wizard measures both ears in one session but each
        coupler has its own mic-cal file (L_RAW vs R_RAW), so it finalizes
        each channel with that channel's cal. mag_db_uncal is stored
        regardless, so a different cal can still be applied later.

        Takes captured at different software volumes are aligned onto
        the channel's quietest one before averaging (recordings scaled
        by the recorded gain ratio, downward only); the per-take gains
        and the applied shifts land in `levels` so a stored result can
        be re-fit later with full knowledge of how it was driven.

        Only the takes that count are averaged, as the live fan showed
        them (average_and_spread); a channel with none refuses."""
        entries = self._takes.get(channel, [])
        if not entries:
            raise MeasureError("no accepted takes on channel %s" % channel)
        if any(samples is None for _, samples in entries):
            raise MeasureError(
                "channel %r holds adopted canvas takes; finalize "
                "needs raw samples -- re-fit from the canvas "
                "instead" % channel)
        entries = self._counted(channel)
        if not entries:
            raise MeasureError("no clean take on channel %s: nothing "
                               "to average" % channel)
        factors = self._comp_factors(entries)
        recordings = [samples for _, samples in entries]
        comp_db = None
        if factors is not None:
            comp_db = [round(20.0 * math.log10(k), 3) for k in factors]
            if any(abs(k - 1.0) > 1e-9 for k in factors):
                # align the takes onto the channel's quietest recorded
                # gain: exact, downward only, so it can never clip
                recordings = [s * k
                              for s, k in zip(recordings, factors)]
        dump = pw_dump()
        v_final, raw_final, _ = sink_volume_state(dump, self.sink["id"])
        # per-channel truth: the (compensated) result sits at the level
        # of THIS channel's quietest take; the session-wide scalar (the
        # last sweep's level, possibly another channel's) is only the
        # fallback when the applied gains could not be read
        v_report = None
        if factors is not None:
            k = min(range(len(entries)),
                    key=lambda i: entries[i][0].soft_vol)
            cv = entries[k][0].chan_vol
            if cv is not None and cv > 0:
                v_report = cv ** (1.0 / 3.0)
        if v_report is None:
            v_report = self._v_cur if self._v_cur is not None else v_final
        auto = dict(getattr(self, "_level_found", None)
                    or {"enabled": False, "adjustments": 0,
                        "initial": None, "final": None,
                        "in_window": None})
        if auto.get("enabled") and auto.get("final") is None:
            auto["final"] = round(v_report, 4)

        def _r6(v):
            return None if v is None else round(v, 6)
        levels = {
            "sink_volume": (round(v_report, 4)
                            if v_report is not None else None),
            "sink_volume_start": (round(self.volume_start, 4)
                                  if self.volume_start is not None
                                  else None),
            "sink_channel_volumes": raw_final or self._raw0,
            "stream_volume": (self.path_clean or {}).get(
                "playback_stream", {}).get("volume"),
            "capture_peak_dbfs": [round(r.peak_dbfs, 2)
                                  for r, _ in entries],
            "take_channel_volumes": [_r6(r.chan_vol)
                                     for r, _ in entries],
            "take_soft_volumes": [_r6(r.soft_vol) for r, _ in entries],
            "take_noise_dbfs": [round(r.noise_dbfs, 1)
                                if r.noise_dbfs is not None else None
                                for r, _ in entries],
            "gain_comp_db": comp_db,
            "auto_level": auto,
        }
        result = mc.process_takes(
            recordings, self.sweep,
            cal=(cal if cal is not None else self.cfg.cal),
            smoothing_fraction=self.cfg.smoothing,
            device=(self.cfg.device or self.sink_ident["description"]
                    or self.sink_ident["name"]),
            rig=self.cfg.rig, mic=self.cfg.mic,
            sink_api=self.sink_ident.get("device_api"),
            eq_profile_state=self.eq_state, levels=levels,
            path_clean=self.path_clean, foreign_streams=self.foreign,
            # Keep each impulse at its measured level, before the
            # compensation applied to the recordings for the mean.
            linear_irs=[r.linear_ir for r, _ in entries])
        if out_path:
            mc.save_result(result, out_path)
        return result
