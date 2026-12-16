"""The full recorded impulse underneath a movable time interval."""
import math

import numpy as np

from . import curve_view as cv


C_LAST = (.62, .28, .76)


def trace_width(w):
    """Keep the overview, detail and pointer on the same horizontal axis."""
    return max(1, int(w) - cv.ML - 18)


def _peaks(levels, width):
    """Assign sample i to column floor(i * width / n), without losing the tail."""
    n = len(levels)
    if n <= width:
        return levels
    starts = (np.arange(width) * n + width - 1) // width
    return np.maximum.reduceat(levels, starts)


class Overview:
    """The time axis always spans the saved recording, even when zoomed."""

    def __init__(self, samples, zero, fs):
        self.lo = -zero / (fs / 1000.)
        self.hi = (len(samples) - zero) / (fs / 1000.)
        magnitude = np.abs(np.asarray(samples, float))
        # The main plot has already rejected silent impulses.
        self._db = 20 * np.log10(np.maximum(magnitude / magnitude.max(), 1e-5))

    def time_at(self, x, w):
        fraction = min(1., max(0., (x - cv.ML) / trace_width(w)))
        return self.lo + fraction * (self.hi - self.lo)

    def draw(self, cr, w, h, lo, hi, mark=None, last=None, *,
             paired=False, other_last=None):
        left, top = cv.ML, 24
        width, height = trace_width(w), max(1, h - top - cv.MB)
        right, bottom = left + width, top + height
        scale = width / (self.hi - self.lo)

        def x_of(t):
            return left + (t - self.lo) * scale

        def label(text, x, y, anchor=0.):
            cr.set_source_rgb(.46, .46, .46)
            size = cr.text_extents(text).x_advance
            cr.move_to(max(1, min(w - size - 1, x - size * anchor)), y)
            cv.show_text(cr, text)
            cr.new_path()

        cr.save()
        cr.select_font_face("Sans", 0, 0)
        cr.set_font_size(11 if w >= 800 else 9)
        lo, hi = max(lo, self.lo), min(hi, self.hi)
        if w >= 240:
            label("Full impulse · A" if paired else "Full impulse", 2, 14)
        label("%.3f … %.3f ms" % (lo, hi), right, 14, 1.)
        cr.set_source_rgba(.5, .5, .5, .10)
        cr.rectangle(left, top, width, height)
        cr.fill()
        cr.set_line_width(1.)
        for db in (0, -45, -90):
            y = top - height * db / 90
            label("0 dB" if not db else str(db), left - 5, y + 3, 1.)
        # Keep both ends of a partial capture visible on the ruler.
        label("%g" % round(self.lo, 3), left - 5, bottom + 13, 1.)
        label("%g" % round(self.hi, 3), right, bottom + 13, .5)
        step = 60. / scale
        unit = 10. ** math.floor(math.log10(step))
        pitch = next(p * unit for p in (1, 2, 5, 10) if p * unit >= step)
        for i in range(math.ceil(self.lo / pitch), math.ceil(self.hi / pitch)):
            x = x_of(i * pitch)
            if right - x > 40 and (x - left > 30 or (i == 0 and self.lo < 0)):
                label("%g" % (i * pitch), x, bottom + 13, .5)
            cr.set_source_rgba(.5, .5, .5, .6 if not i else .25)
            cr.move_to(x, top)
            cr.line_to(x, bottom)
            cr.stroke()

        levels = _peaks(self._db, width)
        dx = width / len(levels)
        cr.set_source_rgba(*cv.C_RESPONSE[:3], .4)
        for i, size in enumerate(height * np.maximum(0., 1 + levels / 90)):
            cr.rectangle(left + i * dx, bottom, dx, -size)
        cr.fill()
        cr.rectangle(x_of(lo), top, (hi - lo) * scale, height)
        cr.set_source_rgba(*cv.C_RESPONSE[:3], .2)
        cr.fill_preserve()
        cr.set_source_rgba(*cv.C_RESPONSE)
        cr.set_line_width(1.8)
        cr.stroke()
        if mark is not None and self.lo <= mark < self.hi:
            cr.set_source_rgb(*(C_LAST if paired else cv.C_COMPARE[:3]))
            cr.move_to(x_of(mark), top)
            cr.line_to(x_of(mark), bottom)
            cr.stroke()
        # Opposite edges keep both markers visible at coincident times.
        markers = ((last, top, 8, cv.C_RESPONSE[:3] if paired else C_LAST),
                   (other_last, bottom, -8, cv.C_COMPARE[:3]))
        for time, edge, offset, color in markers:
            if time is None or not self.lo <= time < self.hi:
                continue
            x = x_of(time)
            cr.set_source_rgb(*color)
            cr.move_to(x - 5, edge)
            cr.line_to(x + 5, edge)
            cr.line_to(x, edge + offset)
            cr.fill()
        cr.restore()
