"""One take's cumulative spectral decay, in bands relative to time zero."""
import contextlib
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
        if self.waterfall:
            pick = self._waterfall(cr, xs, height, offset, pointer)
        else:
            pick = self._map(cr, xs, _TOP + self._time * height, right, pointer)

        text = "Rise %g ms" % self.rise_ms
        if w >= 300:
            text = "1/12 oct  ·  %s  ·  dB re 0 ms" % text
        if pick is not None:
            i, j, x, y = pick
            v = self.db[i, j]
            db = "%+.1f dB" % v if np.isfinite(v) else "no reference"
            text = "%.0f Hz  ·  %.3g ms  ·  %s" % (
                self.freqs[j], self.times[i], db)
            if self.times[i] < self.rise_ms:
                text += "  ·  Peak inside gate"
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
