"""The selected band, both actual clocks and each noise source."""
import csv

import numpy as np
import pytest

cairo = pytest.importorskip("cairo")

from perdeviceeq import curve_export, curve_view, decay_view     # noqa: E402


def _detail(waterfall=False, selection=None):
    a = (np.array([0., .25, 1., 4.]), np.array([500., 1000., 2000.]),
         np.array([[0, 0, np.nan], [-3, 1.5, np.nan],
                   [-40, -42, np.nan], [-62, -82, np.nan]]),
         np.array([[np.nan, -80. - i, np.nan] for i in range(4)]))
    b = (np.array([0., .24, 1., 3.]), np.array([1000.]),
         np.array([[0.], [-1.], [-44.], [-67.]]),
         np.array([[-64.], [-65.], [-66.], [-67.]]))
    return decay_view.Detail(a, 1., 30, waterfall, ("Тест, FL", "=B"), b, selection)


def _screen(plot):
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 980, 435)
    plot.draw(None, cairo.Context(surface), 980, 435)
    return bytes(surface.get_data())


def test_map_and_history_share_a_pinnable_selection():
    plot = _detail()
    assert not plot.set_cursor(39, 25)     # no layout yet
    _screen(plot)
    x, y = curve_view.ML, 24
    width, height, top, _ = plot._geometry
    assert plot.set_cursor(x, y + height / 4)
    assert plot.selection == decay_view.Selection(1, 500)
    assert plot.set_cursor(x + width, top + 1)
    assert plot.selection == decay_view.Selection(4, 500)
    assert not plot.set_cursor(None, None)
    assert not plot.click(0, 0)
    assert plot.click(x + width / 2, y)
    assert not plot.set_cursor(x, y + height)
    assert plot.selection == decay_view.Selection(0, 1000, True)
    plot.step(1, 1)
    assert plot.selection == decay_view.Selection(.25, 2000, True)
    assert plot.click(x, y)
    assert not plot.selection.locked


def test_waterfall_preserves_selected_slice_and_export_preserves_hit_regions():
    s = decay_view.Selection(.2, 960.)
    plot = _detail(True, s)
    assert s == decay_view.Selection(.25, 1000.)
    _screen(plot)
    assert plot.set_cursor(39, 65)
    assert s == decay_view.Selection(.25, 500.)
    plot.select_slice(2)
    assert plot.slice_index == 2 and s.ms == 1.
    geometry = plot._geometry
    saved = plot.snapshot()
    before = curve_export.png_bytes(plot, 480, 300, 1)
    assert plot._geometry == geometry
    assert b"<path" in curve_export.svg_bytes(plot)
    plot.step(1, 1)
    assert saved.selection == decay_view.Selection(1, 500)
    assert curve_export.png_bytes(saved, 480, 300, 1) == before
    assert curve_export.png_bytes(plot, 480, 300, 1) != before


def test_readout_reports_both_totals_and_floor_without_extrapolation(monkeypatch):
    labels = []
    monkeypatch.setattr(curve_view, "show_text", lambda cr, s: labels.append(s))
    plot = _detail()
    plot.select_slice(1)
    _screen(plot)
    assert {"Total", "Noise est.", "1.5 dB", "-81.0 dB", "-1.0 dB", "-65.0 dB"} <= set(labels)
    assert any("last 100 ms" in text for text in labels)
    assert any("0.24 ms" in text for text in labels)
    labels.clear()
    plot.select_slice(3)
    _screen(plot)
    assert "-82.0 dB" in labels and "-83.0 dB" in labels
    assert labels.count("n/a") == 2      # B ends at 3 ms
    labels.clear()
    plot.step(0, -1)
    _screen(plot)
    assert "no band" in labels and "n/a" in labels


def test_noise_changes_the_trace_itself_not_just_the_legend():
    plot = _detail()
    before = _screen(plot)
    _, _, top, bottom = plot._geometry
    plot.series[0][3][:, 1] = -50
    after = _screen(plot)
    region = slice((top + 8) * 980 * 4, bottom * 980 * 4)
    assert before[region] != after[region]


def test_csv_keeps_each_grid_and_undefined_noise():
    raw = _detail().csv_bytes()
    assert raw == _detail(True, decay_view.Selection(4., 2000.)).csv_bytes()
    rows = list(csv.DictReader(raw.decode().splitlines()))
    assert len(rows) == 12 + 4
    assert rows[0]["label"] == "Тест, FL" and rows[-1]["label"] == "'=B"
    assert rows[0]["estimated_noise_db_re_t0"] == rows[2]["db_re_t0"] == ""
    assert float(rows[10]["db_re_t0"]) == -82
    assert float(rows[10]["estimated_noise_db_re_t0"]) == -83
    assert [float(r["time_ms"]) for r in rows if r["series"] == "B"] == [0, .24, 1, 3]


@pytest.mark.parametrize("width", [320, 600, 980])
def test_mixed_noise_sources_are_legible_and_separate_from_relative_db(monkeypatch, width):
    a, b = _detail().series
    labels = {}

    def record(cr, text):
        x, y = cr.get_current_point()
        labels[text] = x, y, x + cr.text_extents(text).width

    monkeypatch.setattr(curve_view, "show_text", record)
    plot = decay_view.Detail(a, 1., 60, True, ("Origin FL", "Avant FR"),
                             (*b, np.array([-110.4])))
    plot.step(1, 0)
    curve_export.png_bytes(plot, width, 320, 1)
    source_a = "IR tail · last 100 ms"
    source_b = "Pre-sweep · -110.4 dBFS"
    assert labels[source_a][1] == labels["-81.0 dB"][1]
    assert labels[source_b][1] == labels["-65.0 dB"][1]
    assert labels[source_a][1] < labels[source_b][1]
    assert labels[source_b][2] < labels["-1.0 dB"][0]
    assert labels["-1.0 dB"][2] < labels["-65.0 dB"][0]
    assert labels["-65.0 dB"][2] < width
    # Pre-sweep noise has no gate time. B's readout ends at 3 ms, but its
    # measured level remains available at this frequency.
    labels.clear()
    plot.select_slice(3)
    curve_export.png_bytes(plot, width, 320, 1)
    assert source_b in labels and "n/a" in labels


def test_csv_keeps_pre_sweep_noise_independent_of_missing_reference():
    a, b = _detail().series
    before = np.array([np.nan, -109.2, -111.1])
    plot = decay_view.Detail((*a, before), 1., 60, False, ("Origin", "Avant"), b)
    rows = list(csv.DictReader(plot.csv_bytes().decode().splitlines()))
    assert all(row["noise_source"] == "pre_sweep" for row in rows[:12])
    assert [row["pre_sweep_noise_dbfs"] for row in rows[:12]] == ["", "-109.2", "-111.1"] * 4
    assert rows[2]["estimated_noise_db_re_t0"] == ""
    assert all(row["noise_source"] == "ir_tail_100ms" and row["pre_sweep_noise_dbfs"] == ""
               for row in rows[12:])
