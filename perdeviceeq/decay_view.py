"""Cumulative spectral decay and comparison of a selected frequency band."""
import contextlib
from copy import copy
from dataclasses import dataclass
import csv
import io
import math

import cairo
import numpy as np

from . import curve_view as cv


_STOPS = np.array([[20, 40, 65], [36, 87, 138], [37, 134, 143], [111, 186, 168],
                   [239, 219, 132], [248, 151, 69], [180, 55, 31]]) / 255.
_COLOURS = np.column_stack([np.interp(np.linspace(0, 6, 181), np.arange(7), c)
                            for c in _STOPS.T]).tolist()
_LEFT, _TOP = cv.ML, 24


def _label(cr, text, x, y, anchor=0.):
    cr.set_source_rgb(.4, .4, .4)
    cr.move_to(x - cr.text_extents(text).width * anchor, y)
    cv.show_text(cr, text)
    cr.new_path()


def _limit(cr, text, x, y, *, left):
    """Draw the inclusive bounds even when Sans lacks ≤ and ≥.

    Cairo's simple text API does not fall back to another font. Mirror
    the same mark at the two ends of the bar, also in vector exports.
    """
    size = cr.get_font_matrix().yy
    tx = x - cr.text_extents(text).x_advance if left else x + size
    _label(cr, text, tx, y)
    a, b = tx - .9 * size, tx - .3 * size
    tip, back = (a, b) if left else (b, a)
    cr.move_to(back, y - .74 * size)
    cr.line_to(tip, y - .51 * size)
    cr.line_to(back, y - .28 * size)
    cr.move_to(a, y - .5)
    cr.line_to(b, y - .5)
    cr.stroke()


def _line(cr, x1, y1, x2, y2, colour):
    cr.set_source_rgba(*colour)
    cr.move_to(x1, y1)
    cr.line_to(x2, y2)
    cr.stroke()


class Plot:
    """Map all slices or project a subset in time order as a waterfall.

    The depth limits only the picture. The pointer and CSV can still
    report a rise above the reference or a drop beyond the colour scale.
    """

    def __init__(self, times, freqs, db, rise_ms=1., depth=60, waterfall=False):
        self.times = np.asarray(times, float)
        self.freqs = np.asarray(freqs, float)
        self.db = np.asarray(db, float)
        self.rise_ms, self.depth, self.waterfall = rise_ms, depth, waterfall
        self.cursor = None
        self._time = self.times / self.times[-1]
        span = np.log2(self.freqs / self.freqs[0])
        self._freq = span / span[-1] if span[-1] else np.array([.5])
        self._drop = np.clip(-self.db / depth, 0., 1.)
        if not waterfall:
            # Group runs of equal colour. A quiet tail can span many
            # thousands of cells but costs only one rectangle per row.
            codes = np.rint((1 - self._drop) * (len(_COLOURS) - 1))
            self._runs = [[] for _ in _COLOURS]
            codes = np.where(np.isfinite(codes), codes, -1).astype(int)
            for j, row in enumerate(codes):
                cuts = (np.flatnonzero(np.diff(row)) + 1).tolist()
                edges = [0, *cuts, len(row)]
                for a, b in zip(edges, edges[1:]):
                    if row[a] >= 0:
                        self._runs[row[a]].append((j, a, b))

    def export_parts(self):
        return ("waterfall" if self.waterfall else "decay",
                f"rise{self.rise_ms:g}ms", f"{self.times[-1]:g}ms", f"{self.depth}dB")

    def csv_bytes(self):
        out = io.StringIO()
        writer = csv.writer(out, lineterminator="\n")
        writer.writerow(["time_ms / frequency_hz", *self.freqs])
        for t, row in zip(self.times, self.db):
            writer.writerow([t, *(v if np.isfinite(v) else "" for v in row)])
        return out.getvalue().encode("ascii")

    def set_cursor(self, x, y):
        point = None if x is None else (x, y)
        if self.cursor == point:
            return False
        self.cursor = point
        return True

    @contextlib.contextmanager
    def quiet(self):
        cursor, self.cursor = self.cursor, None
        try:
            yield
        finally:
            self.cursor = cursor

    def draw(self, _area, cr, w, h, *_):
        self._spectral(cr, w, h)

    def _spectral(self, cr, w, h, selected=None):
        width, height = max(1, w - _LEFT - 18), max(1, h - _TOP - cv.MB)
        right, bottom = _LEFT + width, _TOP + height
        pointer = self.cursor
        if pointer and not (_LEFT <= pointer[0] <= right
                            and _TOP <= pointer[1] <= bottom):
            pointer = None
        cr.save()
        cr.select_font_face("Sans", 0, 0)
        cr.set_font_size(11 if w >= 800 else 9)
        cr.set_line_width(1.)
        cr.set_source_rgba(.5, .5, .5, .10)
        cr.rectangle(_LEFT, _TOP, width, height)
        cr.fill()

        offset = .095 * width if self.waterfall else 0
        xs = _LEFT + self._freq * (width - offset)
        _label(cr, "Hz", 2, bottom + 13)
        prev = -100
        for j, (x, f) in enumerate(zip(xs, self.freqs)):
            octave = math.log2(f / 125.)
            if j and j != len(xs) - 1:
                if abs(octave - round(octave)) > .001 or xs[-1] - x < 36:
                    continue
            if x - prev >= 36:
                _label(cr, cv.fmt_hz(f), x, bottom + 13, .5)
                prev = x
        if selected is not None and not self.waterfall:
            i, j = selected
            pointer = xs[j], _TOP + self._time[i] * height
        if self.waterfall:
            pick = self._waterfall(cr, xs, height, offset, pointer)
        else:
            pick = self._map(cr, xs, _TOP + self._time * height, right, pointer)

        text = "Rise %g ms" % self.rise_ms
        if w >= 300:
            text = "1/12 oct  ·  %s  ·  dB re 0 ms" % text
        if selected is not None:
            i, j = selected
            if self.waterfall:
                # The slider can select a slice between the drawn ridges.
                x = xs + (1 - self._time[i]) * offset
                y = _TOP + height * (.49 * self._time[i] + .51 * self._drop[i])
                # Project the selected frequency down to the front axis.
                if np.isfinite(y[j]):
                    cr.set_dash(cv.CROSS_DASH)
                    _line(cr, x[j], y[j], xs[j], bottom, (.12, .23, .32, .7))
                    cr.set_dash([])
                _trace(cr, x, y, (.06, .23, .42, 1.), (), 2.)
                pick = (i, j, x[j], y[j]) if np.isfinite(y[j]) else None
            if w >= 460:
                text = "A  ·  " + text
                if self.times[i] < self.rise_ms:
                    text += "  ·  Peak inside gate"
        elif pick is not None:
            i, j, x, y = pick
            v = self.db[i, j]
            db = "%+.1f dB" % v if np.isfinite(v) else "no reference"
            text = "%.0f Hz  ·  %.3g ms  ·  %s" % (
                self.freqs[j], self.times[i], db)
            if self.times[i] < self.rise_ms:
                text += "  ·  Peak inside gate"
        if pick is not None:
            _, _, x, y = pick
            cr.set_source_rgb(.08, .17, .27)
            cr.arc(x, y, 3.5, 0, math.tau)
            cr.fill_preserve()
            cr.set_source_rgb(1., 1., 1.)
            cr.stroke()
        tw = cr.text_extents(text).width
        if pick or tw + 150 < w or self.waterfall:
            _label(cr, text, 2, 14)
        else:
            tw = 0
        if not self.waterfall and w > tw + 145:
            x = w - 105
            _limit(cr, "%g" % -self.depth, x - 5, 14, left=True)
            bar = cairo.LinearGradient(x, 0, x + 60, 0)
            for i, colour in enumerate(_STOPS):
                bar.add_color_stop_rgb(i / 6, *colour)
            cr.set_source(bar)
            cr.rectangle(x, 6, 60, 8)
            cr.fill()
            _limit(cr, "0 dB", x + 65, 14, left=False)
        cr.restore()

    def _map(self, cr, xs, ys, right, pointer):
        # Slice times need not be evenly spaced. Put cell boundaries
        # halfway between actual samples, as in the pointer lookup.
        xx = np.r_[_LEFT, (xs[1:] + xs[:-1]) / 2, right].round().tolist()
        yy = ((ys[1:] + ys[:-1]) / 2).round()
        # Preserve the reference and the last slice even when one cell
        # at the edge would round to less than a pixel.
        if ys[-1] - _TOP >= 3:
            yy = yy.clip(_TOP + 1, ys[-1] - 1)
        yy = [_TOP, *yy.tolist(), ys[-1]]
        for colour, runs in zip(_COLOURS, self._runs):
            if runs:
                cr.set_source_rgb(*colour)
                for i, a, b in runs:
                    cr.rectangle(xx[a], yy[i], xx[b] - xx[a], yy[i + 1] - yy[i])
                cr.fill()
        for q in np.linspace(0, 1, 5):
            y = _TOP + q * (ys[-1] - _TOP)
            title = "0 ms" if not q else "%.4g" % (q * self.times[-1])
            _label(cr, title, _LEFT - 5, y + 3, 1.)
            if 0 < q < 1:
                _line(cr, _LEFT, y, right, y, (1., 1., 1., .23))
        if pointer:
            j = np.argmin(abs(xs - pointer[0]))
            i = np.argmin(abs(ys - pointer[1]))
            cr.set_dash(cv.CROSS_DASH)
            _line(cr, xs[j], _TOP, xs[j], ys[-1], (1., 1., 1., .8))
            _line(cr, _LEFT, ys[i], right, ys[i], (1., 1., 1., .8))
            cr.set_dash([])
            return i, j, xs[j], ys[i]

    def _waterfall(self, cr, xs, height, offset, pointer):
        amplitude = height * .51
        for q in (0., .5, 1.):
            y = _TOP + q * amplitude
            title = "0 dB" if not q else "%g" % (-q * self.depth)
            _label(cr, title, _LEFT - 5, y + 3, 1.)
            _line(cr, xs[0] + offset, y, xs[-1] + offset, y, (.5, .5, .5, .25))
        _label(cr, "0 ms", _LEFT - 5, _TOP + amplitude + 16, 1.)
        _label(cr, "%.4g" % self.times[-1], _LEFT - 5, _TOP + height, 1.)
        _line(cr, _LEFT, _TOP + height, _LEFT + offset, _TOP + amplitude,
              (.5, .5, .5, .5))

        # A visible ridge is one real slice. Snap to those points only.
        slices = np.unique([np.argmin(abs(self._time - q))
                            for q in np.linspace(0, 1, 19)])
        best, pick = cv.NEAR_PX, None
        for i in slices:
            x = xs + (1 - self._time[i]) * offset
            base = _TOP + self._time[i] * (height - amplitude)
            y = base + self._drop[i] * amplitude
            valid = np.isfinite(y)
            edges = np.flatnonzero(np.diff(np.r_[False, valid, False]))
            for a, b in edges.reshape(-1, 2):
                if b == a + 1:
                    cr.set_source_rgb(.23, .48, .76)
                    cr.arc(x[a], y[a], 1.5, 0, math.tau)
                    cr.fill()
                    continue
                cr.move_to(x[a], y[a])
                for xx, yy in zip(x[a + 1:b], y[a + 1:b]):
                    cr.line_to(xx, yy)
                path = cr.copy_path()
                cr.line_to(x[b - 1], base + amplitude)
                cr.line_to(x[a], base + amplitude)
                # Do not mark an earlier ridge hidden by this one.
                if pick and cr.in_fill(pick[2], pick[3]):
                    best, pick = cv.NEAR_PX, None
                cr.set_source_rgb(.94, .97, 1.)
                cr.fill()
                cr.append_path(path)
                cr.set_source_rgb(.23, .48, .76)
                cr.stroke()
            if pointer and valid.any():
                dist = np.hypot(x - pointer[0], y - pointer[1])
                j = np.nanargmin(dist)
                if dist[j] <= best:
                    best, pick = dist[j], (i, j, x[j], y[j])
        return pick


def _trace(cr, xs, ys, colour, dash, width):
    """Never bridge gaps in the measured band or the noise estimate."""
    cr.set_source_rgba(*colour)
    cr.set_dash(dash)
    cr.set_line_width(width)
    for x, y in zip(xs, ys):
        if math.isfinite(y):
            cr.line_to(x, y)
        else:
            cr.stroke()
    cr.stroke()
    cr.set_dash([])


@dataclass
class Selection:
    """Hold physical coordinates across changes of take, span and style."""
    ms: float = 0.
    hz: float = 1000.
    locked: bool = False


_COLOURS_AB = (cv.C_RESPONSE, cv.C_COMPARE)
_DASHES = ((), cv.COMPARE_DASH)
_NOISE = ((.03, .36, .34, 1.), (.56, .22, .52, 1.))
_DOTS = (2., 3.)


class Detail(Plot):
    """Select a band on the primary map, then read each take on its own clock.

    The optional fifth array is the measured pre-sweep level per band.
    It describes the input to the estimate, not a third decay curve.
    """

    def __init__(self, data, rise_ms, depth, waterfall, labels, other=None, selection=None):
        super().__init__(*data[:3], rise_ms, depth, waterfall)
        self.series = (data, other) if other is not None else (data,)
        self.labels = tuple(labels)
        self.selection = selection or Selection()
        self._geometry = None
        self._exporting = False
        self._select(self.slice_index, self._band_index)

    @property
    def slice_index(self):
        return int(np.argmin(abs(self.times - self.selection.ms)))

    @property
    def _band_index(self):
        return int(np.argmin(abs(self.freqs - self.selection.hz)))

    def _select(self, i, j):
        s = self.selection
        ms = self.times[max(0, min(i, len(self.times) - 1))]
        hz = self.freqs[max(0, min(j, len(self.freqs) - 1))]
        changed = (ms, hz) != (s.ms, s.hz)
        s.ms, s.hz = ms, hz
        return changed

    def select_slice(self, i):
        self._select(int(i), self._band_index)

    def step(self, dt, df):
        self._select(self.slice_index + dt, self._band_index + df)
        self.selection.locked = True

    def _point(self, x, y):
        if not self._geometry or x is None or y is None:
            return None
        width, height, top, bottom = self._geometry
        q = (x - _LEFT) / width
        if not 0 <= q <= 1:
            return None
        if top <= y <= bottom:
            return np.argmin(abs(self._time - q)), self._band_index
        if _TOP <= y <= _TOP + height:
            if self.waterfall:
                i = self.slice_index
                q = (q - .095 * (1 - self._time[i])) / .905
            else:
                i = np.argmin(abs(self._time - (y - _TOP) / height))
            return i, np.argmin(abs(self._freq - q))

    def set_cursor(self, x, y):
        point = self._point(x, y)
        return bool(point and not self.selection.locked and self._select(*point))

    def click(self, x, y):
        point = self._point(x, y)
        if not point:
            return False
        if not self.selection.locked:
            self._select(*point)
        self.selection.locked = not self.selection.locked
        return True

    def snapshot(self):
        plot = copy(self)
        plot.selection = copy(self.selection)
        return plot

    @contextlib.contextmanager
    def quiet(self):
        # The selected frequency and slice define the picture. Do not
        # replace the on-screen hit regions with the paper coordinates.
        old, self._exporting = self._exporting, True
        try:
            yield
        finally:
            self._exporting = old

    def export_parts(self):
        return (*super().export_parts(), f"{self.selection.hz:.1f}Hz")

    def csv_bytes(self):
        out = io.StringIO()
        writer = csv.writer(out, lineterminator="\n")
        writer.writerow(("series", "label", "time_ms", "rise_ms", "band_hz",
                         "db_re_t0", "estimated_noise_db_re_t0", "noise_source",
                         "pre_sweep_noise_dbfs"))
        for key, name, series in zip("AB", self.labels, self.series):
            times, freqs, db, floor = series[:4]
            if len(series) == 5:
                source = "pre_sweep"
                raw = [v if math.isfinite(v) else "" for v in series[4]]
            else:
                source = "ir_tail_100ms"
                raw = [""] * len(freqs)
            name = cv.csv_label(name)
            for t, row, noise in zip(times, db, floor):
                writer.writerows((key, name, t, self.rise_ms, f,
                                  d if math.isfinite(d) else "",
                                  n if math.isfinite(n) else "", source, before)
                                 for f, d, n, before in zip(freqs, row, noise, raw))
        return out.getvalue().encode()

    def _band(self, series):
        """Centres belong to a common octave grid. A shorter sweep can
        lack the selected band, so never substitute its nearest neighbour."""
        times, freqs, db, floor = series[:4]
        hit = np.flatnonzero(freqs == self.selection.hz)
        if not hit.size:
            return None
        i = None
        if times[0] <= self.selection.ms <= times[-1]:
            i = np.argmin(abs(times - self.selection.ms))
        j = hit[0]
        before = series[4][j] if len(series) == 5 else np.nan
        return times, db[:, j], floor[:, j], i, before

    def draw(self, _area, cr, w, h, *_):
        rows = [self._band(d) for d in self.series]
        width = max(1, w - _LEFT - 18)
        right = _LEFT + width
        narrow = right < 550
        legend = 25 + (31 if narrow else 17) * len(rows)
        free = max(2, h - _TOP - 2 * cv.MB - legend)
        height = round(.58 * free)
        top = _TOP + height + cv.MB + legend
        bottom = top + free - height
        if not self._exporting:
            self._geometry = width, height, top, bottom
        self._spectral(cr, w, _TOP + height + cv.MB, (self.slice_index, self._band_index))

        cr.save()
        cr.select_font_face("Sans", 0, 0)
        cr.set_font_size(11 if w >= 600 else 9)
        self._legend(cr, right, top - legend, rows, narrow)
        self._history(cr, width, top, bottom, rows)
        cr.restore()

    def _legend(self, cr, right, y, rows, narrow):
        s = self.selection
        title = f"{s.hz:.0f} Hz  ·  {s.ms:.4g} ms"
        if right >= 350:
            title = "Decay at " + title
        if s.locked:
            title += "  ·  Pinned"
        _label(cr, title, 2, y + 13)
        if not narrow:
            _label(cr, "Noise source", right - 180, y + 13, 1.)
        _label(cr, "Total", right - 100, y + 13, 1.)
        _label(cr, "Noise est.", right, y + 13, 1.)
        for k, (name, row) in enumerate(zip(self.labels, rows)):
            y += 17
            level = noise = "n/a"
            if row is None:
                level = "no band"
            elif row[3] is not None:
                times, db, floor, i, _ = row
                if abs(times[i] - s.ms) > .0001:
                    name += f"  ·  {times[i]:.5g} ms"
                if math.isfinite(db[i]):
                    level = f"{db[i]:.1f} dB"
                if math.isfinite(floor[i]):
                    noise = f"{floor[i]:.1f} dB"
            _trace(cr, (2, 31), (y + 9,) * 2, _COLOURS_AB[k], _DASHES[k], 2.)
            name = "AB"[k] + "   " + name
            cr.save()
            cv.label_font(cr, name)
            room = right - _LEFT - (0 if narrow else 340)
            _label(cr, cv.fit_label(cr, name, room), _LEFT, y + 13)
            cr.restore()
            source = "IR tail · last 100 ms"
            if len(self.series[k]) == 5:
                before = row[4] if row is not None else np.nan
                raw = f"{before:.1f} dBFS" if math.isfinite(before) else "n/a"
                source = f"Pre-sweep · {raw}"
            if narrow:
                y += 14
                _label(cr, source, 2, y + 13)
            else:
                _label(cr, source, right - 180, y + 13, 1.)
            _label(cr, level, right - 100, y + 13, 1.)
            _trace(cr, (right - 87, right - 61), (y + 9,) * 2, _NOISE[k], _DOTS, 2.)
            _label(cr, noise, right, y + 13, 1.)

    def _history(self, cr, width, top, bottom, rows):
        # Depth sets the map colours. Leave room below that limit for
        # the noise estimate even when only the top 30 dB are coloured.
        bands = np.concatenate([a for row in rows if row for a in row[1:3]])
        finite = bands[np.isfinite(bands) & (bands > -240)]
        lo = 20 * math.floor(finite.min(initial=-60.) / 20)
        hi = 20 * math.ceil(finite.max(initial=0.) / 20)
        scale = (bottom - top) / (hi - lo)
        right = _LEFT + width
        dx = width / self.times[-1]
        cr.set_source_rgba(.5, .5, .5, .08)
        cr.rectangle(_LEFT, top, width, bottom - top)
        cr.fill()
        cr.set_source_rgba(*cv.C_RESPONSE[:3], .10)
        cr.rectangle(_LEFT, top, min(width, self.rise_ms * dx), bottom - top)
        cr.fill()
        cr.set_line_width(1.)
        pitch = 20 * max(1, math.ceil(.8 / scale))
        for v in range(hi, lo - 1, -pitch):
            y = top + (hi - v) * scale
            _line(cr, _LEFT, y, right, y, (.5, .5, .5, .25))
            _label(cr, "0 dB" if not v else str(v), _LEFT - 5, y + 3, 1.)
        _label(cr, "ms", 2, bottom + 13)
        for q in np.linspace(0, 1, 5 if self.times[-1] < 50 else 6):
            x = _LEFT + q * width
            _line(cr, x, top, x, bottom, (.5, .5, .5, .20))
            _label(cr, f"{q * self.times[-1]:.3g}", x, bottom + 13, .5)
        cr.rectangle(_LEFT - 5, top - 5, width + 10, bottom - top + 10)
        cr.clip()
        cr.set_dash(cv.CROSS_DASH if not self.selection.locked else ())
        x = _LEFT + self.selection.ms * dx
        _line(cr, x, top, x, bottom, (.45, .45, .45, .8))
        for k, row in enumerate(rows):
            if row is None:
                continue
            times, db, _, i, _ = row
            xs = _LEFT + times * dx
            ys = top + (hi - db) * scale
            _trace(cr, xs, ys, _COLOURS_AB[k], _DASHES[k], 2.)
            if i is not None and math.isfinite(ys[i]):
                cr.arc(xs[i], ys[i], 3.5, 0, math.tau)
                cr.fill()
        # Dots remain visible even when the signal follows its own floor.
        for k, row in enumerate(rows):
            if row is not None:
                times, _, floor, i, _ = row
                xs = _LEFT + times * dx
                ys = top + (hi - floor) * scale
                _trace(cr, xs, ys, (1., 1., 1., .9), _DOTS, 3.)
                _trace(cr, xs, ys, _NOISE[k], _DOTS, 1.8)
                if i is not None and math.isfinite(ys[i]):
                    cr.arc(xs[i], ys[i], 4., 0, math.tau)
                    cr.stroke()
