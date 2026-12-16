"""Time-domain view of one saved take, independent of GTK and of the fit."""
import contextlib
from copy import copy
import csv
from dataclasses import dataclass
import io
import math

import numpy as np

from . import curve_view as cv
from . import measure_core as mc
from .impulse_overview import C_LAST, Overview, trace_width


_SPANS = ((-.25, 1.25), (-1., 5.), (-5., 25.))
FULL = len(_SPANS)
CUSTOM = FULL + 1
STRIP_HEIGHT = 110
_TOP = 24


@dataclass
class Cursor:
    """Shared by the rows. Pixel positions and sample numbers are local."""
    ms: float = None
    locked: bool = False

    def release(self):
        if not self.locked:
            return False
        self.ms, self.locked = None, False
        return True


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

    def __init__(self, block, span=0, log=False, *, cursor=None,
                 interval=None, expanded=False):
        samples = mc.linear_ir_samples(block)
        if samples is None:
            raise ValueError("missing or unreadable linear impulse")
        self.peak = float(np.max(np.abs(samples)))
        if not self.peak:
            raise ValueError("silent impulse")
        self.samples = samples
        self.fs, self.zero = block["fs"], block["zero"]
        self.span, self.log = span, log
        self.amplitude = 100.  # signed axis limit, in percent of the original peak
        self.threshold = self.last_index = None
        self.overview = Overview(samples, self.zero, self.fs) if expanded else None
        self.cursor = cursor or Cursor()
        self._size = None
        self._pointer = (None, None)
        self._exporting = False
        self.rate = self.fs / 1000.
        self.start = -self.zero / self.rate
        self.end = (len(samples) - self.zero) / self.rate
        self.minimum = min(self.end - self.start, max(.25, 1 / self.rate))
        self.lo, self.hi = self.start, self.end
        if span == CUSTOM:
            lo, hi = interval
            self._window(lo, hi - lo)
        elif span != FULL:
            lo, hi = _SPANS[span]
            self.lo, self.hi = max(lo, self.start), min(hi, self.end)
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

    def set_threshold(self, percent):
        """Find the last exceedance from t=0 through the full saved tail.

        A later slow wave or noise counts too. This is a sample marker,
        not a decay time. Never search the zoomed or decimated trace.
        """
        if percent == self.threshold:
            return
        self.threshold, self.last_index = percent, None
        if percent is not None:
            tail = np.abs(self.samples[self.zero:].astype(float)) / self.peak
            hits = np.flatnonzero(100 * tail > percent)
            if hits.size:
                self.last_index = self.zero + int(hits[-1])

    @property
    def last_ms(self):
        if self.last_index is not None:
            return (self.last_index - self.zero) / self.rate
        return None

    def export_parts(self):
        name = (("%.3f_to_%.3fms" % (self.lo, self.hi)).replace("-", "minus")
                if self.span == CUSTOM
                else ("peak", "6ms", "30ms", "full")[self.span])
        return ("impulse", "dB" if self.log else "amplitude", name)

    def csv_bytes(self):
        """All samples, regardless of zoom. Digital zero has no finite dB."""
        out = io.StringIO()
        writer = csv.writer(out, lineterminator="\n")
        writer.writerow(("sample_from_peak", "time_ms", "raw", "pct",
                         "db_peak"))
        writer.writerows(self._sample(i) for i in range(len(self.samples)))
        return out.getvalue().encode("ascii")

    def _window(self, left, width):
        width = max(self.minimum, width)
        if width >= self.end - self.start - 1e-10:
            self.lo, self.hi, self.span = self.start, self.end, FULL
        else:
            self.lo = max(self.start, min(left, self.end - width))
            self.hi = min(self.end, self.lo + width)
            self.span = CUSTOM

    def zoom(self, factor, anchor=None):
        """Keep the anchor under the same pixel until a recording edge."""
        width = self.hi - self.lo
        target = min(self.end - self.start, max(self.minimum, width * factor))
        if anchor is None:
            anchor = self.cursor.ms
        if anchor is None or not self.lo <= anchor <= self.hi:
            anchor = 0. if self.lo <= 0 <= self.hi else (self.lo + self.hi) / 2
        self._window(anchor - (anchor - self.lo) * target / width, target)

    def center(self, ms):
        width = self.hi - self.lo
        self._window(ms - width / 2, width)

    def pan_to(self, left):
        """Move the interval without moving a pin or changing its duration."""
        width = self.hi - self.lo
        left = max(self.start, min(left, self.end - width))
        if abs(left - self.lo) < 1e-10:
            return False
        self._window(left, width)
        self.set_cursor(*self._pointer)
        return True

    def pan(self, fraction):
        return self.pan_to(self.lo + fraction * (self.hi - self.lo))

    def drag(self, left, dx):
        """Drag the trace with the pointer, using the original press as anchor."""
        if not self._size:
            return False
        pixels = trace_width(self._size[0])
        return self.pan_to(left - dx * (self.hi - self.lo) / pixels)

    def _limits(self):
        # The rightmost edge of Full is one sample past the recording.
        first = math.ceil(self.lo * self.rate - 1e-8)
        last = min(len(self.samples) - 1 - self.zero,
                   math.floor(self.hi * self.rate + 1e-8))
        return first, last

    def index(self):
        """Nearest sample on this take's clock, never a fictitious endpoint."""
        ms = self.cursor.ms
        if ms is None or not self.start <= ms < self.end:
            return None
        # A clipped boundary may differ from its own sample by one ULP.
        if ms < self.lo - 1e-10 or ms > self.hi + 1e-10:
            return None
        first, last = self._limits()
        return self.zero + min(last, max(first, round(ms * self.rate)))

    def step(self, delta):
        first, last = self._limits()
        i = self.index()
        offset = i - self.zero if i is not None else min(last, max(first, 0))
        self.cursor.ms = min(last, max(first, offset + delta)) / self.rate
        self.cursor.locked = True

    def time_at(self, x, y):
        if x is None or self._size is None:
            return None
        w, h = self._size
        width = trace_width(w)
        if cv.ML <= x <= cv.ML + width and _TOP <= y <= h - cv.MB:
            f = (x - cv.ML) / width
            return self.lo + f * (self.hi - self.lo)
        return None

    def zoom_at_pointer(self, factor):
        # Re-evaluate the pixel after every wheel step. At the ends of the
        # recording the viewport may have shifted under a stationary mouse.
        anchor = self.time_at(*self._pointer)
        if anchor is None:
            return False
        self.zoom(factor, anchor)
        self.set_cursor(*self._pointer)
        return True

    def set_cursor(self, x, y):
        self._pointer = x, y
        if self.cursor.locked:
            return False
        ms = self.time_at(x, y)
        if ms is not None:
            first, last = self._limits()
            ms = min(last, max(first, round(ms * self.rate))) / self.rate
        if ms == self.cursor.ms:
            return False
        self.cursor.ms = ms
        return True

    def click(self, x, y):
        if self.time_at(x, y) is None:
            return False
        was_locked = self.cursor.release()
        self.set_cursor(x, y)
        self.cursor.locked = not was_locked
        return True

    def snapshot(self):
        """The file chooser may outlive this view. Share the immutable data."""
        plot = copy(self)
        plot.cursor = copy(self.cursor)
        return plot

    @contextlib.contextmanager
    def quiet(self):
        previous, self._exporting = self._exporting, True
        try:
            yield
        finally:
            self._exporting = previous

    def draw_strip(self, _area, cr, w, h):
        mark = self.cursor.ms if self.cursor.locked else None
        self.overview.draw(cr, w, h, self.lo, self.hi, mark, self.last_ms)

    def _draw_threshold(self, cr, left, right, bottom, origin, scale, y_of):
        """Draw guides in display units and mark the original signed sample."""
        pct = self.threshold
        levels = (20 * math.log10(pct / 100),) if self.log else (-pct, pct)
        cr.save()
        cr.set_source_rgba(*C_LAST, .7)
        cr.set_dash((5, 4))
        cr.set_line_width(1)
        for level in levels:
            y = y_of(level)
            if _TOP <= y <= bottom:
                cr.move_to(left, y)
                cr.line_to(right, y)
                cr.stroke()
        t = self.last_ms
        if t is not None and self.lo <= t <= self.hi:
            x = origin + t * scale
            y = y_of(self.values[self.last_index])
            cr.set_source_rgb(*C_LAST)
            cr.set_line_width(1.5)
            cr.move_to(x, _TOP)
            cr.line_to(x, bottom)
            cr.stroke()
            cr.set_dash(())
            if _TOP <= y <= bottom:
                cr.arc(x, y, 5, 0, math.tau)
                cr.stroke()
            else:
                # The actual sample can be far beyond the selected Y range.
                edge, offset = (_TOP, 8) if y < _TOP else (bottom, -8)
                cr.move_to(x, edge)
                cr.line_to(x - 5, edge + offset)
                cr.line_to(x + 5, edge + offset)
                cr.fill()
        cr.restore()
        when = "%.3f ms" % t if t is not None else "none"
        if self.log:
            return "Last > %.1f dB  ·  %s" % (levels[0], when)
        return "Last |h| > %g%%  ·  %s" % (pct, when)

    def draw(self, _area, cr, w, h, *_):
        if not self._exporting:
            self._size = w, h
        elif self.overview and h >= 2 * STRIP_HEIGHT:
            # GTK gives the strip its own input surface. Pictures include
            # both views with the same horizontal margins.
            cr.save()
            cr.translate(0, h - STRIP_HEIGHT)
            self.draw_strip(None, cr, w, STRIP_HEIGHT)
            cr.restore()
            h -= STRIP_HEIGHT + 6
        left, top = cv.ML, _TOP
        width, height = trace_width(w), max(1, h - top - cv.MB)
        bottom = top + height
        scale = width / (self.hi - self.lo)
        origin = left - self.lo * scale

        def y_of(v):
            y = .025 - .0095 * v if self.log else .5 - v / (2.2 * self.amplitude)
            return top + height * y

        def label(text, x, y, anchor=0., color=(.4, .4, .4)):
            cr.set_source_rgb(*color)
            size = cr.text_extents(text).x_advance
            cr.move_to(max(1, min(w - size - 1, x - size * anchor)), y)
            cv.show_text(cr, text)
            cr.new_path()

        cr.save()
        cr.select_font_face("Sans", 0, 0)
        cr.set_font_size(11 if w >= 800 else 9)
        cr.set_source_rgba(.5, .5, .5, .10)
        cr.rectangle(left, top, width, height)
        cr.fill()
        cr.set_source_rgba(*cv.C_RESPONSE[:3], .07)
        cr.rectangle(left, top, min(width, max(0, origin - left)), height)
        cr.fill()
        cr.set_line_width(1)
        for t in _ticks(self.lo, self.hi, width, 12 if self.span == FULL else 6):
            x = origin + t * scale
            cr.set_source_rgba(.5, .5, .5, .6 if t == 0 else .25)
            cr.move_to(x, top)
            cr.line_to(x, bottom)
            cr.stroke()
            label("%g" % t, x, bottom + 13, .5)
        label("ms", 2, bottom + 13)
        ticks = (range(0, -101, -20) if self.log else
                 (self.amplitude * k / 2 for k in (2, 1, 0, -1, -2)))
        for v in ticks:
            y = y_of(v)
            cr.set_source_rgba(.5, .5, .5, .6 if v == 0 else .25)
            cr.move_to(left, y)
            cr.line_to(left + width, y)
            cr.stroke()
            if self.log:
                unit = " dB" if v == 0 else ""
            else:
                # Leave room for negative fractions in the fixed gutter.
                unit = "%" if v == self.amplitude or self.amplitude >= 1 else ""
            label("%g%s" % (v, unit), left - 5, y + 3, 1.)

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
        last, room = None, w
        if self.threshold is not None:
            last = self._draw_threshold(cr, left, left + width, bottom,
                                        origin, scale, y_of)
            room -= cr.text_extents(last).x_advance + 30
        i = self.index()
        if i is not None and (self.cursor.locked or not self._exporting):
            x = origin + (i - self.zero) * scale / self.rate
            info = self._mark(cr, i, x, y_of(self.values[i]), room, bottom)
        cr.restore()
        label(info, 2, 14)
        if last and cr.text_extents(info).x_advance <= room:
            label(last, left + width, 14, 1., C_LAST)
        cr.restore()

    def _mark(self, cr, i, x, y, w, bottom):
        if self.cursor.locked:
            cr.set_source_rgb(.9, .43, .08)
        else:
            cr.set_dash(cv.CROSS_DASH)
        cr.move_to(x, _TOP)
        cr.line_to(x, bottom)
        cr.stroke()
        cr.arc(x, y, 3.5, 0, math.tau)
        cr.fill()
        offset, t, raw, pct, db = self._sample(i)
        fields = ["%.3f ms" % t, "%+.3g%%" % pct,
                  "%.1f dB" % db if db is not None else "−∞ dB"]
        if self.cursor.locked:
            fields.insert(0, "Pinned")
        if w >= 470:
            fields.extend(("sample %d" % offset, "raw %.6g" % raw))
        return ("  ·  " if w >= 200 else " ").join(fields)
