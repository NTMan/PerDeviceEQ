"""Compare two recorded responses at their original levels and frequencies."""
import contextlib
import csv
import io
import math

import numpy as np

from . import curve_view as cv


_HEADER = 35


class Plot:
    """The ruler is shared. Each trace and the CSV keep their own grid."""

    def __init__(self, a, b, labels):
        self.labels = tuple(labels)
        self.cursor = None
        self.lines = []
        for record, key, colour, dash in ((a, "A", cv.C_RESPONSE, ()),
                                          (b, "B", cv.C_COMPARE, cv.COMPARE_DASH)):
            freqs = np.asarray(record.freq_hz, float)
            line = cv.Curve(key, record.mag_db, colour, 1.7, dash)
            if (freqs.ndim != 1 or not freqs.size or not np.isfinite(freqs).all()
                    or freqs[0] <= 0 or np.any(np.diff(freqs) <= 0)
                    or line.values is None or line.values.shape != freqs.shape
                    or not np.isfinite(line.values).any()):
                raise ValueError(f"Invalid frequency response for take {key}")
            self.lines.append((freqs, line))
        # With no harmonics there is room for the entire response, even
        # a narrow notch that would fall below the usual percentile floor.
        data = np.concatenate([line.values for _, line in self.lines])
        data = data[np.isfinite(data)]
        lo, hi = data.min() - cv.PAD_DB, data.max() + cv.PAD_DB
        pitch = cv.grid_pitch(hi - lo)
        self.axes = cv.Plot([], [], math.floor(lo / pitch) * pitch,
                            math.ceil(hi / pitch) * pitch, legend=False)

    def export_parts(self):
        return ("response",)

    def csv_bytes(self):
        out = io.StringIO()
        writer = csv.writer(out, lineterminator="\n")
        writer.writerow(("series", "label", "frequency_hz", "response_db"))
        for label, (freqs, line) in zip(self.labels, self.lines):
            name = cv.csv_label(label)
            writer.writerows((line.key, name, f, v if math.isfinite(v) else "")
                             for f, v in zip(freqs, line.values))
        return out.getvalue().encode()

    def set_cursor(self, x, y):
        point = None if x is None else (x, y)
        if point == self.cursor:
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

    def _levels(self, hz):
        """Read the drawn segments in log-frequency space, leaving gaps blank."""
        levels = []
        for freqs, line in self.lines:
            # A pixel round trip can move the last valid bin an ulp into
            # a gap. Snap that case before interpolating between bins.
            i = np.argmin(abs(freqs - hz))
            if math.isclose(hz, freqs[i], rel_tol=1e-12):
                levels.append(line.values[i])
            else:
                levels.append(np.interp(np.log(hz), np.log(freqs), line.values,
                                        left=np.nan, right=np.nan))
        return levels

    def _legend(self, cr, right, hz, levels):
        cr.select_font_face("Sans", 0, 0)
        cr.set_font_size(11 if right >= 600 else 9)
        notes = ("Recorded level (dB)", "No EQ or mic calibration")
        if hz is not None:
            a, b = levels
            diff = f"B - A  {b - a:+.2f} dB" if math.isfinite(b - a) else ""
            notes = (f"{hz:.1f} Hz", diff)

        for i, (name, (_, line)) in enumerate(zip(self.labels, self.lines)):
            y = 13 + 17 * i
            cr.set_source_rgba(*line.rgba)
            cr.set_line_width(2)
            cr.set_dash(line.dash)
            cr.move_to(2, y - 4)
            cr.line_to(31, y - 4)
            cr.stroke()
            cr.set_dash(())
            note = notes[i]
            x = right - cr.text_extents(note).x_advance
            cr.set_source_rgb(.4, .4, .4)
            cr.move_to(x, y)
            cv.show_text(cr, note)
            if hz is not None:
                db = f"{levels[i]:.2f} dB" if math.isfinite(levels[i]) else "n/a"
                x = right - 116 - cr.text_extents(db).x_advance
                cr.set_source_rgba(*line.rgba)
                cr.move_to(x, y)
                cv.show_text(cr, db)
            cr.set_source_rgb(.4, .4, .4)
            cr.save()
            cv.label_font(cr, name)
            cr.move_to(cv.ML, y)
            cv.show_text(cr, cv.fit_label(cr, line.key + "   " + name, x - cv.ML - 9))
            cr.restore()
            cr.new_path()

    def draw(self, _area, cr, w, h, *_):
        # Use the same grid as a take. Draw each unsmoothed line on its
        # own frequencies, with no extrapolation onto the other's grid.
        cr.save()
        cr.translate(0, _HEADER)
        self.axes.draw(None, cr, w, h - _HEADER)
        cr.restore()
        width = max(1, w - cv.ML - cv.MR)
        top = _HEADER + cv.MT
        height = max(1, h - top - cv.MB)
        right = cv.ML + width
        hz, levels = None, None
        cr.save()
        cr.rectangle(cv.ML, top, width, height)
        cr.clip()
        if self.cursor:
            x, y = self.cursor
            if cv.ML <= x <= right and top <= y <= top + height:
                hz = cv.f_at_x(x, cv.ML, width)
                levels = self._levels(hz)
                cr.set_source_rgba(.5, .5, .5, .75)
                cr.set_dash(cv.CROSS_DASH)
                cr.set_line_width(1)
                cr.move_to(x, top)
                cr.line_to(x, top + height)
                cr.stroke()

        scale = height / (self.axes.hi - self.axes.lo)
        xscale = width / math.log(cv.FMAX_PLOT / cv.FMIN_PLOT)
        for i, (freqs, line) in enumerate(self.lines):
            cr.set_source_rgba(*line.rgba)
            cr.set_line_width(line.width)
            cr.set_dash(line.dash)
            xs = cv.ML + xscale * np.log(freqs / cv.FMIN_PLOT)
            ys = top + scale * (self.axes.hi - line.values)
            for x1, y1 in zip(xs, ys):
                if math.isfinite(y1):
                    cr.line_to(x1, y1)
                else:
                    cr.stroke()
            cr.stroke()
            if levels is not None and math.isfinite(levels[i]):
                cr.arc(x, top + scale * (self.axes.hi - levels[i]), 3.5, 0, math.tau)
                cr.fill()
        cr.restore()
        cr.save()
        self._legend(cr, right, hz, levels)
        cr.restore()
