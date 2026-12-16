"""Time-domain view of one saved take, independent of GTK and of the fit."""
import contextlib
import csv
import io
import math

import numpy as np

from . import curve_view as cv
from . import measure_core as mc


_SPANS = ((-.25, 1.25), (-1., 5.), (-5., 25.))
_TOP = 24


def _envelope(values, width):
    """Keep both extrema in sample order, including a one-sample spike.

    A fixed stride can skip the impulse entirely in the full view.
    """
    n = len(values)
    if n <= 2 * width:
        return np.arange(n)
    step = math.ceil(n / width)
    whole = n // step * step
    blocks = values[:whole].reshape(-1, step)
    base = np.arange(0, whole, step)
    idx = [0, n - 1]
    if whole < n:
        idx.extend((whole + values[whole:].argmin(),
                    whole + values[whole:].argmax()))
    return np.unique(np.concatenate((idx, base + blocks.argmin(axis=1),
                                     base + blocks.argmax(axis=1))))


def _ticks(lo, hi, width, intervals):
    step = (hi - lo) / max(1, min(intervals, width // 54))
    unit = 10. ** math.floor(math.log10(step))
    pitch = next(p * unit for p in (1, 2, 2.5, 5, 10) if p * unit >= step)
    for i in range(math.ceil(lo / pitch), math.floor(hi / pitch) + 1):
        yield i * pitch


class Plot:
    """Zero is the recorded origin. Only the vertical scale is normalised."""

    def __init__(self, block, span=0, log=False):
        samples = mc.linear_ir_samples(block)
        if samples is None:
            raise ValueError("missing or unreadable linear impulse")
        self.peak = float(np.max(np.abs(samples)))
        if not self.peak:
            raise ValueError("silent impulse")
        self.samples = samples
        self.fs, self.zero = block["fs"], block["zero"]
        self.span, self.log = span, log
        self.cursor = None
        self.rate = self.fs / 1000.
        if span == len(_SPANS):
            self.lo = -self.zero / self.rate
            self.hi = (len(samples) - self.zero) / self.rate
        else:
            self.lo, self.hi = _SPANS[span]
        # Limit the *drawing* to 100 dB. The cursor and CSV still use
        # the original samples even in the quietest part of the tail.
        rel = samples.astype(float) / self.peak
        self.values = (20 * np.log10(np.maximum(np.abs(rel), 1e-5))
                       if log else 100 * rel)

    def _sample(self, i):
        raw = float(self.samples[i])
        rel = raw / self.peak
        db = 20 * math.log10(abs(rel)) if raw else None
        return i - self.zero, (i - self.zero) / self.rate, raw, 100 * rel, db

    def export_parts(self):
        return ("impulse", "dB" if self.log else "amplitude",
                ("peak", "6ms", "30ms", "full")[self.span])

    def csv_bytes(self):
        """All samples, regardless of zoom. Digital zero has no finite dB."""
        out = io.StringIO()
        writer = csv.writer(out, lineterminator="\n")
        writer.writerow(("sample_from_peak", "time_ms", "raw", "pct",
                         "db_peak"))
        writer.writerows(self._sample(i) for i in range(len(self.samples)))
        return out.getvalue().encode("ascii")

    def set_cursor(self, x, y):
        cursor = None if x is None else (x, y)
        if cursor == self.cursor:
            return False
        self.cursor = cursor
        return True

    @contextlib.contextmanager
    def quiet(self):
        cursor, self.cursor = self.cursor, None
        try:
            yield
        finally:
            self.cursor = cursor

    def draw(self, _area, cr, w, h, *_):
        left, top = cv.ML, _TOP
        width, height = max(1, w - left - 18), max(1, h - top - cv.MB)
        bottom = top + height
        scale = width / (self.hi - self.lo)
        origin = left - self.lo * scale

        def y_of(v):
            y = .025 - .0095 * v if self.log else .5 - v / 220
            return top + height * y

        def label(text, x, y, anchor=0.):
            cr.set_source_rgb(.4, .4, .4)
            cr.move_to(x - cr.text_extents(text).width * anchor, y)
            cv.show_text(cr, text)
            cr.new_path()

        cr.save()
        cr.select_font_face("Sans", 0, 0)
        cr.set_font_size(11 if w >= 800 else 9)
        cr.set_source_rgba(.5, .5, .5, .10)
        cr.rectangle(left, top, width, height)
        cr.fill()
        cr.set_source_rgba(*cv.C_RESPONSE[:3], .07)
        cr.rectangle(left, top, origin - left, height)
        cr.fill()
        cr.set_line_width(1)
        for t in _ticks(self.lo, self.hi, width, 12 if self.span == 3 else 6):
            x = origin + t * scale
            cr.set_source_rgba(.5, .5, .5, .6 if t == 0 else .25)
            cr.move_to(x, top)
            cr.line_to(x, bottom)
            cr.stroke()
            label("%g" % t, x, bottom + 13, .5)
        label("ms", 2, bottom + 13)
        ticks = range(0, -101, -20) if self.log else range(100, -101, -50)
        for v in ticks:
            y = y_of(v)
            cr.set_source_rgba(.5, .5, .5, .6 if v == 0 else .25)
            cr.move_to(left, y)
            cr.line_to(left + width, y)
            cr.stroke()
            unit = (" dB" if v == 0 else "") if self.log else "%"
            label(str(v) + unit, left - 5, y + 3, 1.)

        start = max(0, self.zero + math.floor(self.lo * self.rate))
        stop = min(len(self.samples),
                   self.zero + math.ceil(self.hi * self.rate) + 1)
        indices = start + _envelope(self.values[start:stop], width)
        xs = origin + (indices - self.zero) * (scale / self.rate)
        ys = y_of(self.values[indices])
        cr.save()
        cr.rectangle(left - 1, top, width + 2, height)
        cr.clip()
        cr.set_source_rgba(*cv.C_RESPONSE)
        cr.set_line_width(1.6 if len(xs) <= width else 1.)
        for x, y in zip(xs, ys):
            cr.line_to(x, y)
        cr.stroke()
        if scale / self.rate > 8 or len(xs) == 1:
            for x, y in zip(xs, ys):
                cr.arc(x, y, 1.9, 0, math.tau)
                cr.fill()

        # Leave the trace uncovered, including the peak at the pointer.
        info = "%g kHz  ·  %s" % (self.rate, "dB re peak" if self.log
                                   else "% of peak")
        if self.cursor:
            x, y = self.cursor
            i = self.zero + round((x - origin) * self.rate / scale)
            if (left <= x <= left + width and top <= y <= bottom
                    and start <= i < stop):
                x = origin + (i - self.zero) * scale / self.rate
                info = self._mark(cr, i, x, y_of(self.values[i]), w, bottom)
        cr.restore()
        label(info, 2, 14)
        cr.restore()

    def _mark(self, cr, i, x, y, w, bottom):
        cr.set_dash(cv.CROSS_DASH)
        cr.move_to(x, _TOP)
        cr.line_to(x, bottom)
        cr.stroke()
        cr.arc(x, y, 3.5, 0, math.tau)
        cr.fill()
        offset, t, raw, pct, db = self._sample(i)
        fields = ["%.3f ms" % t, "%+.3g%%" % pct,
                  "%.1f dB" % db if db is not None else "−∞ dB"]
        if w > 400:
            fields.extend(("sample %d" % offset, "raw %.6g" % raw))
        return ("  ·  " if w >= 200 else " ").join(fields)
