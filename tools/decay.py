#!/usr/bin/env python3
"""Inspect a saved linear impulse without playing a sweep or refitting.

    tools/decay.py PROFILE.json
    tools/decay.py PROFILE.json --take ID --rise-ms 1 > decay.csv

The first command lists counted takes. The second writes cumulative
spectral decay for one of them. At t ms from the stored origin the
leading half-Hann reaches full weight. It spans the preceding rise_ms.
The right edge stays fixed, falling over the last fifth of the tail.

Each column is an FFT bin. Each row is the remaining magnitude in dB
relative to the same bin at t=0 with the same gate. A blank means no
reference. Positive differences are possible. Changing the gate changes
the result, especially at low frequencies. Noise and reflections also
remain in the tail. No noise subtraction, calibration or EQ is applied.
"""
import argparse
import csv
import json
from pathlib import Path
import sys

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from perdeviceeq import refit  # noqa: E402
from perdeviceeq.decay import relative_db, slices  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("profile", type=Path)
    parser.add_argument("--take", help="exact take id")
    parser.add_argument("--rise-ms", type=float, default=1.)
    parser.add_argument("--step-ms", type=float, default=.25)
    parser.add_argument("--steps", type=int, default=40,
                        help="number of steps after zero (1 to 200)")
    args = parser.parse_args(argv)
    m = json.loads(args.profile.read_text(encoding="utf-8")).get("measurement")
    takes = [t for group in refit.counted_takes(m).values() for t in group]
    if not takes:
        parser.error("no counted takes")
    if args.take is None:
        for t in takes:
            print(t["id"], t["channel"], "IR" if t.get("linear_ir") else "no IR")
        return 0
    matches = [t for t in takes if t["id"] == args.take]
    if len(matches) != 1:
        parser.error("select one counted take by id")
    if not 1 <= args.steps <= 200:
        parser.error("choose between 1 and 200 steps")
    if not np.isfinite(args.step_ms) or args.step_ms <= 0:
        parser.error("choose a finite positive step")
    t = matches[0]
    try:
        times, freq, mag = slices(t.get("linear_ir"),
                                  np.arange(args.steps + 1) * args.step_ms,
                                  args.rise_ms)
    except ValueError as exc:
        parser.error(str(exc))
    session = (m.get("sessions") or {}).get(t.get("session")) or {}
    sweep = session.get("sweep") or {}
    try:
        lo, hi = float(sweep["f_start"]), float(sweep["f_end"])
    except (KeyError, TypeError, ValueError):
        parser.error("missing sweep range")
    if sweep.get("fs") != t["linear_ir"]["fs"]:
        parser.error("impulse and sweep rates differ")
    band = (freq >= lo) & (freq <= hi)
    if not band.any():
        parser.error("no FFT bins inside the sweep")
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(["time_ms / frequency_hz", *freq[band]])
    for time, row in zip(times, relative_db(mag[:, band])):
        writer.writerow([time, *("" if np.isnan(v) else "%.5f" % v for v in row)])
    return 0


if __name__ == "__main__":
    sys.exit(main())
