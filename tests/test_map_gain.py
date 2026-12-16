"""One real map walk, with a deterministic recording front end."""
from types import SimpleNamespace

import numpy as np
import pytest

from perdeviceeq import level_run as lr, sweep_io


class Rig:
    def __init__(self, monkeypatch):
        self.freqs = lr.mc.log_grid()
        self.gain = .10
        self.levels = []
        self.changes = []
        self.stopped = False
        self.gain_slope = 1.0
        self.shelf = False
        self.noisy = False
        monkeypatch.setattr(lr.pw_backend, "backend", lambda: None)
        monkeypatch.setattr(lr, "write_sweep_files", lambda *args: "")
        monkeypatch.setattr(lr, "_play_rung", self.record)

    def set_gain(self, value):
        self.gain = value
        self.changes.append(value)

    def record(self, back, name, sink, source, wav, duration, channels,
               sweep, freqs, analyze, v, play_map, limit):
        if limit:
            limit.check(v)
        self.levels.append((v, self.gain))
        drive = 60 * np.log10(v / .25)
        # Actual change differs from the control's nominal dB scale.
        preamp = self.gain_slope * 60 * np.log10(self.gain / .1) - (0.7 if self.gain < .1 else 0)
        peak = -2.2 + drive + preamp
        mag = np.full(freqs.shape, peak)
        mag[(freqs > 2500) & (freqs < 4000)] -= max(drive, 0) / 4
        if self.shelf and self.gain < .1:
            mag[freqs < 300] -= 3
        got = SimpleNamespace(mag_db=mag, snr_db=10 if self.noisy and self.gain < .1 else 60,
                              thd_noise_db=np.full(freqs.shape, -50.))
        return None, peak, peak >= 0, got

    def walk(self, cap=.61, **kwargs):
        limit = sweep_io.SweepLimit(cap, "sink", "FL", lambda: self.stopped) if cap else None
        return lr.headroom_map("sink", "source", 1, .12, freqs=self.freqs,
                               gain_of=lambda: [self.gain, "hardware"], set_gain=self.set_gain,
                               limit=limit, **kwargs)


def test_one_overlap_retains_the_measured_compression_and_raw_peaks(monkeypatch):
    rig = Rig(monkeypatch)
    events = []

    def announce(v, what):
        events.append((round(v, 4), what))

    def publish(rows):
        row = rows[-1]
        events.append((row["level"], "pair" if "overlap_offset_db" in row else "single"))

    rows = rig.walk(on_level=announce, on_step=publish)
    assert len(rig.changes) == 1
    assert len(rig.levels) == len(rows) + 2  # base repeat, then one overlap
    assert rows[-1]["level"] == .61 and rows[-1]["stopped_by"] == "limit"
    assert max(v for v, g in rig.levels) == .61
    split = next(i for i, (_, g) in enumerate(rig.levels) if g < .1)
    assert rig.levels[split - 1][0] == rig.levels[split][0]
    bridge = next(r for r in rows if "overlap_offset_db" in r)
    assert bridge["level"] == round(rig.levels[split][0], 4)
    phases = [what for v, what in events if v == bridge["level"]]
    assert len(phases) == 3 and isinstance(phases[0], int)
    assert phases[1:] == ["overlap", "pair"]
    assert bridge["overlap_offset_db"] == rows[-1]["capture_offset_db"]
    row = rows[-1]
    drive = 60 * np.log10(.61 / .25)
    offset = 60 * np.log10(.1 / rig.gain) + .7
    assert row["capture_offset_db"] == pytest.approx(offset, abs=.015)
    assert row["peak_dbfs"] == pytest.approx(-2.2 + drive - offset, abs=.015)
    assert row["floor_db"][0] == -50
    assert row["mag_db"][np.argmin(abs(rig.freqs - 3000))] == pytest.approx(
        -2.2 + drive * .75, abs=.02)


@pytest.mark.parametrize("cap", [.21, None])
def test_no_extra_sweep_when_no_switch_is_needed_or_allowed(monkeypatch, cap):
    rig = Rig(monkeypatch)
    rows = rig.walk(cap)
    assert not rig.changes and len(rig.levels) == len(rows) + 1
    assert rows[-1]["stopped_by"] == ("limit" if cap else "capture")


@pytest.mark.parametrize("fault", ["shelf", "noisy"])
def test_failed_overlap_keeps_only_the_old_range(monkeypatch, fault):
    rig = Rig(monkeypatch)
    setattr(rig, fault, True)
    rows = rig.walk()
    assert rows[-1]["stopped_by"] == "overlap"
    assert all(r["capture_gain"][0] == .1 for r in rows)
    assert all("overlap_offset_db" not in r for r in rows)
    assert rig.levels[-1][0] == rig.levels[-2][0]


@pytest.mark.parametrize("snr, reason", [(36.596, "36.6 dB"), (39.999, "just below"),
                                         (None, "no usable SNR"),
                                         (np.nan, "no usable SNR")])
def test_overlap_snr_rejection_explains_the_stop_without_changing_the_map(
        monkeypatch, snr, reason):
    rig = Rig(monkeypatch)
    failures = []

    def record(*args):
        result = rig.record(*args)
        if rig.gain < .1:
            result[-1].snr_db = snr
        return result

    monkeypatch.setattr(lr, "_play_rung", record)
    rows = rig.walk(on_overlap_failure=failures.append)
    assert len(failures) == 1 and reason in failures[0]
    assert f"{rig.gain:.0%} microphone gain" in failures[0]
    if snr is not None and np.isfinite(snr):
        assert f"{lr.mc.SNR_WARN_DB:g} dB" in failures[0]
    assert lr.map_state(rows) == (True, "overlap")
    assert len(rig.levels) == len(rows) + 2
    assert rows[-1]["capture_gain"][0] == .1 and "overlap_failure" not in rows[-1]


def test_interrupted_overlap_keeps_the_verified_reading_only(monkeypatch):
    rig = Rig(monkeypatch)

    def record(*args):
        if rig.gain < .1:
            raise sweep_io.RefusalError("interrupted overlap")
        return rig.record(*args)

    monkeypatch.setattr(lr, "_play_rung", record)
    with pytest.raises(lr.MapInterrupted) as caught:
        rig.walk()
    exc = caught.value
    top = exc.rungs[-1]
    assert exc.kind == "overlap" and round(exc.level, 4) == top["level"]
    assert top["capture_gain"][0] == .1 and "overlap_gain" not in top
    assert lr.map_state(exc.rungs) == (False, "interrupted")
    monkeypatch.setattr(lr, "_play_rung", rig.record)
    phases = []
    resumed = rig.walk(have=exc.rungs, on_level=lambda v, what: phases.append((v, what)))
    assert phases[:2] == [(top["level"], "seating"), (top["level"], "overlap")]
    assert "overlap_gain" in resumed[len(exc.rungs) - 1]
    assert "overlap_gain" not in top


def test_first_failed_new_rung_cannot_truncate_a_rebuild(monkeypatch):
    rig = Rig(monkeypatch)
    kept = rig.walk()[:3]
    rig.gain = .1
    rig.levels.clear()

    def record(*args):
        if rig.levels:  # seating passed
            raise sweep_io.RefusalError("first new rung failed")
        return rig.record(*args)

    monkeypatch.setattr(lr, "_play_rung", record)
    with pytest.raises(sweep_io.RefusalError, match="first new rung") as caught:
        rig.walk(have=kept)
    assert not isinstance(caught.value, lr.MapInterrupted)
    assert "stopped_by" not in kept[-1]


def test_resume_moves_the_stop_reason_only_after_a_new_reading(monkeypatch):
    rig = Rig(monkeypatch)
    kept = rig.walk()[:-2]
    top = kept[-1]
    top["stopped_by"] = "interrupted"
    rig.gain = .1
    rig.levels.clear()
    events = []
    with pytest.raises(sweep_io.RefusalError, match="Sweep Limit"):
        rig.walk(have=kept, cap=top["level"])
    assert not rig.levels
    rows = rig.walk(have=kept, on_level=lambda v, what: events.append(what))
    assert events[:2] == ["seating", 1]
    assert rig.levels[0] == (top["level"], top["capture_gain"][0])
    assert rig.levels[1][0] > top["level"]
    assert rows[:len(kept) - 1] == kept[:-1]
    assert rows[len(kept) - 1] == {k: v for k, v in top.items() if k != "stopped_by"}
    assert lr.map_state(kept) == (False, "interrupted")
    assert lr.map_state(rows) == (True, "limit")


def test_rebuild_uses_the_kept_range_and_preserves_its_reference(monkeypatch):
    rig = Rig(monkeypatch)
    original = rig.walk()
    kept = [r for r in original if r["level"] < .58]
    assert kept[-1]["capture_offset_db"] > 10
    rig.gain = .1
    rig.levels.clear()
    rows = rig.walk(have=kept)
    assert rig.levels[0] == (kept[-1]["level"], kept[-1]["capture_gain"][0])
    assert rows[-1]["level"] == .61
    assert rows[-1]["mag_db"] == pytest.approx(original[-1]["mag_db"], abs=.02)


def test_shape_change_stops_at_the_replay_on_the_saved_range(monkeypatch):
    rig = Rig(monkeypatch)
    kept = rig.walk()[:-2]
    top = kept[-1]
    assert top["capture_offset_db"] > 10
    rig.gain = .1
    rig.levels.clear()

    def reseated(*args):
        result = rig.record(*args)
        result[-1].mag_db[rig.freqs > 8000] -= 1.3
        return result

    monkeypatch.setattr(lr, "_play_rung", reseated)
    with pytest.raises(lr.SeatingChanged, match="shape"):
        rig.walk(have=kept)
    assert rig.levels == [(top["level"], top["capture_gain"][0])]


def test_rebuild_can_make_the_kept_top_a_pair(monkeypatch):
    rig = Rig(monkeypatch)
    original = rig.walk()
    split = next(i for i, r in enumerate(original) if "capture_offset_db" in r)
    kept = [dict(r) for r in original[:split]]
    kept[-1].pop("overlap_offset_db")
    kept[-1].pop("overlap_gain")  # no retained calibration for the new range
    rig.levels.clear()
    rows = rig.walk(have=kept)
    assert rig.levels[:2] == [(kept[-1]["level"], .10), (kept[-1]["level"], rig.gain)]
    assert "overlap_offset_db" not in kept[-1]
    assert rows[split - 1]["overlap_offset_db"] == rows[split]["capture_offset_db"]


@pytest.mark.parametrize("old_map", [False, True])
def test_rebuild_after_a_range_pair_uses_only_its_lower_gain(monkeypatch, old_map):
    rig = Rig(monkeypatch)
    original = rig.walk()
    split = next(i for i, r in enumerate(original) if r.get("capture_offset_db"))
    if old_map:
        for r in original:
            r.pop("overlap_offset_db", None)
            r.pop("overlap_gain", None)
    kept = lr.rolled_back(original, split)
    if old_map:
        assert "overlap_gain" not in original[split - 1]
    low = original[split]["capture_gain"][0]
    rig.gain = .10
    rig.levels.clear()
    rebuilt = rig.walk(have=kept)
    assert rig.levels[0] == (kept[-1]["level"], low)
    assert rig.levels[1] == pytest.approx((original[split]["level"], low), abs=.0001)
    assert len(rig.levels) == 1 + len(rebuilt) - len(kept)
    assert rebuilt[split]["capture_offset_db"] == original[split]["capture_offset_db"]
    rig.shelf = True
    with pytest.raises(lr.SeatingChanged):
        rig.walk(have=kept)
    rig.shelf, rig.noisy = False, True
    with pytest.raises(sweep_io.RefusalError, match="seating"):
        rig.walk(have=kept)


def test_stop_after_gain_write_never_starts_the_overlap(monkeypatch):
    rig = Rig(monkeypatch)
    failures = []
    def cancel(value):
        rig.stopped = True
    rig.set_gain = cancel
    with pytest.raises(sweep_io.MeasureCancelled):
        rig.walk(on_overlap_failure=failures.append)
    assert not failures
    assert len(set(rig.levels[1:])) == len(rig.levels) - 1


def test_unconfirmed_write_keeps_the_last_rung_without_playing_a_probe(monkeypatch):
    rig = Rig(monkeypatch)
    failures = []
    def failed(value):
        raise sweep_io.MeasureError("gain readback failed")
    rig.set_gain = failed
    rows = rig.walk(on_overlap_failure=failures.append)
    assert len(failures) == 1 and "gain readback failed" in failures[0]
    assert rows[-1]["stopped_by"] == "overlap"
    assert len(rig.levels) == len(rows) + 1
    assert all(g == .1 for _, g in rig.levels)


def test_second_range_change_stays_on_the_original_scale(monkeypatch):
    rig = Rig(monkeypatch)
    rig.gain_slope = .65
    rows = rig.walk()
    assert len(rig.changes) >= 2
    assert len(rig.levels) == len(rows) + 1 + len(rig.changes)
    row = rows[-1]
    drive = 60 * np.log10(.61 / .25)
    assert row["level"] == .61
    assert row["mag_db"][0] == pytest.approx(-2.2 + drive, abs=.02)
    assert row["capture_offset_db"] == pytest.approx(
        rig.gain_slope * 60 * np.log10(.1 / rig.gain) + .7, abs=.02)
