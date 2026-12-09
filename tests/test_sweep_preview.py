"""Exercise the actual player lifecycle exclusively through the CLI shims."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import time

import numpy as np
import pytest

from perdeviceeq import pw_backend, sweep_preview as sp, sweep_io as io


def test_noise_level_bandwidth_and_fades():
    assert sp.SECONDS == 30
    x = sp.pink_noise()
    assert len(x) == sp.RATE * sp.SECONDS and x[0] == x[-1] == 0
    assert np.max(np.abs(x)) < 1
    assert np.mean(x**2) == pytest.approx(10**(sp.mc.SWEEP_LEVEL_DBFS / 10) / 2,
                                        rel=.01)
    f = np.fft.rfftfreq(len(x), 1 / sp.RATE)
    p = abs(np.fft.rfft(x))**2
    octaves = [p[(f >= lo) & (f < 2*lo)].sum() for lo in 40 * 2**np.arange(8)]
    assert 10*np.log10(max(octaves) / min(octaves)) < .25


@pytest.fixture
def preview(monkeypatch, tmp_path):
    shims = Path(__file__).resolve().parent / "shims"
    monkeypatch.setenv("PDE_SHIM_DIR", str(tmp_path))
    monkeypatch.setenv("PATH", str(shims) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("PDE_SHIM_PLAY_SECONDS", "14")
    monkeypatch.setattr(pw_backend, "_instance", pw_backend.PipeWireBackend())
    return sp.Preview("test_sink", "test_sink", "FL")


def test_drag_starts_at_zero_stops_then_restores(preview, tmp_path, monkeypatch):
    monkeypatch.setenv("PDE_SHIM_DUMP_METADATA", "1")

    def read(name):
        return json.loads((tmp_path / (name + ".json")).read_text())

    with ThreadPoolExecutor(1) as pool:
        preview.move(2)
        task = pool.submit(preview.run)
        try:
            for n in (2, 4):
                preview.move(n)
                while not task.done() and preview.confirmed != n and not preview.ended():
                    time.sleep(.01)
                if task.done():
                    pytest.fail(f"unexpected end {task.result()}")
                assert preview.confirmed == n
            assert read("played")["target"] == 50
            assert read("meta_at_play_1")[pw_backend.MEASURE_KEY] == "test_sink"
            preview.move(90)
            preview.finish(save=True)
            assert task.result(timeout=4) == 4
            assert preview.readings[4] == (("FL", .000064), ("FR", .000064))
        finally:
            preview.finish()
    writes = [v["cubic"] for v in read("volume_log")]
    assert writes[0] == 0 and writes[-1] == pytest.approx(.30)
    assert max(writes[1:-1]) <= .08
    assert not pw_backend.backend().moratorium_active
    assert not Path(read("played")["wav"]).exists()


def test_expired_drag_cannot_save_or_launch(preview, tmp_path):
    preview.move(2)
    preview.deadline = 0
    preview.finish(save=True)
    assert preview.run() == 0
    assert not (tmp_path / "played.json").exists()


def test_wrong_port_refused_before_any_write(preview, tmp_path):
    preview.device = "test_sink#other"
    with pytest.raises(io.RefusalError):
        preview.run()
    assert not (tmp_path / "volume_log.json").exists()


def test_player_failure_restores_output(preview, monkeypatch, tmp_path):
    monkeypatch.setenv("PDE_SHIM_PLAY_FAIL", "1")
    with pytest.raises(io.MeasureError):
        preview.run()
    assert not preview.released
    assert json.loads((tmp_path / "volume.json").read_text())["cubic"] == pytest.approx(.30)


def test_timeout_stops_player_even_without_gui(preview, tmp_path, monkeypatch):
    # Keep the player alive past the deadline and never call finish from the UI.
    original = io.verify_path
    players = []

    def observe(sink, play, cancel):
        players.append(play)
        return original(sink, play, cancel=cancel)

    monkeypatch.setattr(io, "verify_path", observe)
    monkeypatch.setattr(sp, "pink_noise", lambda: np.zeros(48000, dtype="float32"))
    preview.deadline = time.monotonic() + 2.5
    preview.move(2)
    assert preview.run() == 0
    assert players and players[0].poll() is not None
    assert not preview.remaining()
    preview.finish(save=True)
    assert not preview.released
    assert json.loads((tmp_path / "volume.json").read_text())["cubic"] == pytest.approx(.30)


def test_stationary_pointer_and_backtracking_cannot_raise_the_level(preview):
    preview.move(70)
    assert preview.requested == 2
    preview.ready = True
    preview.confirmed = 2
    preview.move(70)
    assert preview.requested == 2
    preview.move(71)
    assert 2 < preview.requested <= 6
    preview.move(65)
    assert preview.requested == 2
    preview.move(0)
    preview.finish(save=True)
    assert not preview.released
