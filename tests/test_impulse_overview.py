"""Full impulse strip, independent of GTK and of the main plot's zoom."""
import io

import numpy as np
import pytest

from perdeviceeq import curve_view as cv, impulse_overview as overview


@pytest.mark.parametrize("rate", [44100, 48000, 96000])
def test_time_at_tracks_real_samples_and_clamps_to_the_recording(rate):
    # Partial pre-roll and an uneven tail. No invented 20 or 350 ms edges.
    strip = overview.Overview(np.ones(371), 57, rate)
    for width in (311, 1000):
        assert strip.time_at(-100, width) == pytest.approx(-57000 / rate)
        assert strip.time_at(width + 10, width) == pytest.approx(314000 / rate)
        for i in [0, 57, 201, 370]:
            x = cv.ML + (width - cv.ML - 18) * i / 371
            assert strip.time_at(x, width) == pytest.approx((i - 57) * 1000 / rate)


def test_every_column_keeps_the_loudest_sample_regardless_of_sign():
    x = [.25, -.1, .5, .01, -1., 0., 0., 0., .1, -.02, .8]
    strip = overview.Overview(x, 4, 48000)
    # 11 samples divide into columns of 3, 3, 3 and 2.
    np.testing.assert_allclose(overview._peaks(strip._db, 4),
                               20 * np.log10([.5, 1., .1, .8]))
    assert overview._peaks(strip._db, 1)[0] == 0.
    assert len(overview._peaks(strip._db, 1000)) == len(x)


def test_strip_is_vector_and_keeps_offscreen_pin(monkeypatch):
    cairo = pytest.importorskip("cairo")
    monkeypatch.setattr(cv, "TEXT_AS_PATH", True)

    def draw(strip, mark):
        stream = io.BytesIO()
        surface = cairo.SVGSurface(stream, 480, 110)
        strip.draw(cairo.Context(surface), 480, 110, 0., .125, mark)
        surface.finish()
        return stream.getvalue()

    strip = overview.Overview([.5, -1., .25] + [0.] * 200, 1, 48000)
    data = draw(strip, 2.)
    assert data.count(b"<path") > draw(strip, None).count(b"<path")
    assert b"<path" in data and b"<text" not in data and b"<image" not in data
    assert b"<path" in draw(overview.Overview([-1.], 0, 48000), 0.)
