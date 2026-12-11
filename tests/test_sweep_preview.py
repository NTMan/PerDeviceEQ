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
        task = pool.submit(preview.run)
        try:
            _wait_for(task, lambda: preview.connected)
            preview.move(2)
            _wait_for(task, lambda: preview.sent == 2 and not preview.catching_up)
            preview.move(4)
            assert read("played")["target"] == 50
            assert pw_backend.MEASURE_KEY not in read("meta_at_play_1")
            assert read("metadata")[pw_backend.MEASURE_KEY] == "test_sink"
            preview.finish(save=True)
            assert task.result(timeout=4) == 4
            assert preview.readback == (("FL", .000064), ("FR", .000064))
        finally:
            preview.finish()
    writes = [v["cubic"] for v in read("volume_log")]
    assert writes[0] == 0 and writes[-1] == pytest.approx(.30)
    assert max(writes[1:-1]) <= .08
    assert not pw_backend.backend().moratorium_active
    assert read("played")["wav"] == "-"


@pytest.mark.parametrize("outcome", ["applied", "rejected", "cancelled"])
def test_release_before_last_write(preview, monkeypatch, tmp_path, outcome):
    # Finish the gesture before the writer gets a turn. Check the real
    # player lifecycle and the sink reading obtained before restoration.
    monkeypatch.setenv("PDE_SHIM_DUMP_METADATA", "1")
    back = pw_backend.backend()
    final_write = back.preview_volume
    monkeypatch.setattr(back, "SETTLE_TIMEOUT_S", .25)
    writes = []

    def drag(backend, play, sink, port, guard):
        def write(name, level):
            assert play.poll() is not None
            assert back.moratorium_active
            writes.append(level)
            if outcome == "cancelled":
                preview.finish()
            if outcome == "applied":
                final_write(name, level)
        monkeypatch.setattr(back, "preview_volume", write)
        preview.catching_up = False  # playback already caught up to the hand
        preview.move(23)
        preview.finish(save=True)

    monkeypatch.setattr(preview, "_follow", drag)
    preview.move(1)
    if outcome == "rejected":
        with pytest.raises(io.VolumeMismatch):
            preview.run()
        assert not preview.readback
    elif outcome == "cancelled":
        assert preview.run() == 0 and not preview.readback
    else:
        assert preview.run() == 23
        assert dict(preview.readback) == pytest.approx(
            {"FL": .23**3, "FR": .23**3})
    assert writes == [.23]
    assert not back.moratorium_active
    assert json.loads((tmp_path / "volume.json").read_text())["cubic"] == pytest.approx(.30)


def test_release_during_volume_check(preview, monkeypatch):
    monkeypatch.setenv("PDE_SHIM_DUMP_METADATA", "1")
    verify = io.SweepLimit.verify_preview

    def release_during_read(guard, sink, port, graph, levels):
        if preview.sent == 11 and not preview.catching_up and not preview.released:
            preview.finish(save=True)
        return verify(guard, sink, port, graph, levels)

    monkeypatch.setattr(io.SweepLimit, "verify_preview", release_during_read)
    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(preview.run)
        try:
            _wait_for(task, lambda: preview.connected)
            preview.move(11)
            assert task.result(timeout=5) == 11
            assert dict(preview.readback) == pytest.approx(
                {"FL": .11**3, "FR": .11**3})
        finally:
            preview.finish()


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
    assert not (tmp_path / "volume_log.json").exists()


def test_timeout_stops_player_even_without_gui(preview, tmp_path, monkeypatch):
    # Keep the player alive past the deadline and never call finish from the UI.
    original = io.verify_path
    players = []

    def observe(sink, play, **kwargs):
        players.append(play)
        return original(sink, play, **kwargs)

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


def test_release_during_startup_keeps_the_previous_limit(preview):
    preview.move(70)
    preview.ready = True
    preview.catching_up = True
    preview.sent = 5
    preview.finish(save=True)
    assert preview.released == 0


def test_drag_does_not_wait_for_the_graph(preview, monkeypatch):
    from concurrent.futures import Future
    from types import SimpleNamespace
    import threading

    reads, writes = [], []
    issued = threading.Event()
    wrote = threading.Event()

    def request(*, owner):
        assert owner
        reads.append(Future())
        issued.set()
        return reads[-1]

    def write(name, v):
        writes.append(v)
        wrote.set()

    def check(sink, port, graph, levels):
        assert levels == graph
        return (("FL", levels[0] ** 3),)

    monkeypatch.setattr(pw_backend, "request_snapshot", request)
    back = SimpleNamespace(WRITE_PACE_S=.05, SETTLE_TIMEOUT_S=5, preview_volume=write)
    play = SimpleNamespace(poll=lambda: None)
    preview.ready = True
    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(preview._follow, back, play, {}, "FL",
                          SimpleNamespace(verify_preview=check))
        try:
            assert issued.wait(2)
            issued.clear()
            for v in (2, 44, 65, 12, 44):
                preview.move(v)
                assert wrote.wait(2)
                wrote.clear()
                assert writes[-1] == v / 100
            # This graph can describe any of the writes it overlapped.
            # Even a match for the final 44 cannot confirm the return.
            reads[0].set_result([0., .02, .44, .65, .12, .44])
            assert issued.wait(2)
            reads[1].set_result([.44])
            preview.move(48)
            preview.finish(save=True)
            assert preview.released == 48
        finally:
            preview.finish()
            job.result(timeout=2)


def test_preview_graph_accepts_only_one_matching_stereo_write():
    guard = io.SweepLimit(1., "sink", "FL", lambda: False)
    sink = {"id": 9, "type": "PipeWire:Interface:Node",
            "info": {"props": {"node.name": "sink", "media.class": "Audio/Sink",
                               "audio.position": ["FL", "FR"]},
                     "params": {"Props": [{}]}}}
    graph = pw_backend.PipeWireSnapshot([sink], "sink")
    props = sink["info"]["params"]["Props"][0]
    props["channelVolumes"] = [.44**3] * 2
    levels = [.02, .44, .65]
    assert guard.verify_preview(sink, "FL", graph, levels)[0][1] == .44**3
    with pytest.raises(io.RefusalError):
        guard.verify_preview(sink, "FR", graph, levels)
    with pytest.raises(io.RefusalError):
        guard.verify_preview(sink, "FL", pw_backend.PipeWireSnapshot([sink], None), levels)
    for values in ([.44**3, .65**3], [.85**3] * 2):
        props["channelVolumes"] = values
        with pytest.raises(io.RefusalError):
            guard.verify_preview(sink, "FL", graph, levels)


@pytest.mark.parametrize("pointer", [0, 47, 48, 66])
def test_release_only_saves_the_displayed_position(preview, pointer):
    preview.ready = True
    preview.sent = preview.requested = 48
    preview.move(pointer)
    preview.finish(save=True)
    assert preview.released == pointer


@pytest.mark.parametrize("event", ["release", "exit", "timeout"])
def test_blocked_reader_does_not_hold_preview_open(preview, monkeypatch, event):
    from concurrent.futures import Future
    from types import SimpleNamespace

    read = Future()
    writes = []
    back = SimpleNamespace(WRITE_PACE_S=.05, SETTLE_TIMEOUT_S=.1,
                           preview_volume=lambda name, v: writes.append(v))
    play = SimpleNamespace(poll=lambda: None)

    def request(*, owner):
        if event == "release":
            preview.finish()
        elif event == "exit":
            play.poll = lambda: 1
            preview.move(8)
        return read

    monkeypatch.setattr(pw_backend, "request_snapshot", request)
    args = (back, play, {}, "FL", None)
    if event == "release":
        preview._follow(*args)
    else:
        with pytest.raises(io.MeasureError if event == "exit" else io.RefusalError):
            preview._follow(*args)
    read.set_result(None)
    assert not writes and not preview.released


def _wait_for(task, condition):
    end = time.monotonic() + 5
    while not condition():
        if task.done():
            pytest.fail(f"unexpected end {task.result()}")
        assert time.monotonic() < end
        time.sleep(.005)


@pytest.mark.parametrize("how", ["drag", "close", "expire", "music"])
def test_warm_player_receives_only_silence_until_motion(
        preview, tmp_path, monkeypatch, how):
    monkeypatch.setenv("PDE_SHIM_DUMP_METADATA", "1")
    job = sp.Preview(preview.name, preview.device, preview.output, standby=True)
    raw = tmp_path / "preview.raw"
    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(job.run)
        try:
            _wait_for(task, lambda: job.connected and raw.exists() and raw.stat().st_size)
            job.move(65)
            assert job.requested == 0
            assert not any(raw.read_bytes())
            assert job.requested == 0
            if how == "drag":
                first = job.deadline
                assert job.press() and job.deadline > first
                assert not job.press()
                count = raw.stat().st_size
                _wait_for(task, lambda: raw.stat().st_size > count + 4096)
                assert not any(raw.read_bytes())
                job.move(12)
                _wait_for(task, lambda: job.sent == 12 and not job.catching_up and any(raw.read_bytes()))
                job.finish(save=True)
            elif how == "music":
                monkeypatch.setenv("PDE_SHIM_FOREIGN", "1")
                job.finish()
            elif how == "expire":
                job.deadline = 0
                job.activation.set()
            else:
                job.finish()
            assert task.result(timeout=5) == (12 if how == "drag" else 0)
        finally:
            job.finish()
    assert not pw_backend.backend().moratorium_active
    if how == "drag":
        assert json.loads((tmp_path / "volume.json").read_text())["cubic"] == pytest.approx(.30)
    else:
        assert not (tmp_path / "volume_log.json").exists()
    assert json.loads((tmp_path / "played.json").read_text())["counter"] == 1
    if how != "drag":
        assert not any(raw.read_bytes())


@pytest.mark.parametrize("release", ["early", "after_start", "during_start"])
def test_drag_while_connecting(preview, tmp_path, monkeypatch, release):
    from concurrent.futures import Future

    monkeypatch.setenv("PDE_SHIM_DUMP_METADATA", "1")
    monkeypatch.setenv("PDE_SHIM_FOREIGN", "1")
    preview.noise = Future()
    raw = tmp_path / "preview.raw"
    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(preview.run)
        try:
            _wait_for(task, lambda: raw.exists() and raw.stat().st_size)
            preview.move(57)
            assert preview.requested == 57 and preview.sent == 0
            assert not any(raw.read_bytes())
            assert not (tmp_path / "volume_log.json").exists()
            if release == "early":
                preview.finish(save=True)
            preview.noise.set_result(np.full(24000, .1, dtype="float32"))
            if release != "early":
                _wait_for(task, lambda: preview.sent > 0)
                assert preview.sent == 57 and preview.catching_up
                if release == "after_start":
                    preview.move(14)
                    _wait_for(task, lambda: preview.sent == 14 and not preview.catching_up)
                    def reached_full_amplitude():
                        pcm = np.fromfile(raw, dtype="float32")
                        return np.any(pcm >= .09999)
                    _wait_for(task, reached_full_amplitude)
                    pcm = np.fromfile(raw, dtype="float32")
                    onset = pcm[np.flatnonzero(pcm)[0]:]
                    assert 0 < onset[0] < .0001
                    np.testing.assert_array_less(np.abs(np.diff(onset[:4096])), .0001)
                preview.finish(save=True)
            assert task.result(timeout=5) == (14 if release == "after_start" else 0)
        finally:
            preview.finish()
            if not preview.noise.done():
                preview.noise.cancel()
    if release == "early":
        assert not any(raw.read_bytes())
        assert not (tmp_path / "volume_log.json").exists()
    else:
        levels = [v["cubic"] for v in json.loads((tmp_path / "volume_log.json").read_text())]
        assert levels[:2] == [0, .57]
        assert levels[-1] == pytest.approx(.30)
        assert not any(json.loads((tmp_path / "muted.json").read_text()).values())


@pytest.mark.parametrize("reason", ["music", "muted", "balance"])
def test_opening_on_busy_output_leaves_it_alone(preview, tmp_path, monkeypatch, reason):
    from concurrent.futures import Future

    if reason == "music":
        monkeypatch.setenv("PDE_SHIM_FOREIGN", "1")
    original_dump = io.pw_dump
    def custom():
        dump = original_dump()
        props = io.resolve_node(dump, preview.name, "Audio/Sink")["info"]["params"]["Props"][0]
        if reason == "muted":
            props["mute"] = True
        elif reason == "balance":
            props["channelVolumes"][0] = .125
        return dump
    monkeypatch.setattr(io, "pw_dump", custom)
    noise = Future()
    noise.set_result(np.ones(24000, dtype="float32"))
    job = sp.Preview(preview.name, preview.device, preview.output, noise=noise, standby=True)
    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(job.run)
        try:
            _wait_for(task, lambda: job.connected)
            assert job.press()
            assert not pw_backend.backend().moratorium_active
            assert not any((tmp_path / "preview.raw").read_bytes())
        finally:
            job.finish()
        assert task.result(timeout=5) == 0
    for name in ("volume_log", "metadata", "muted"):
        assert not (tmp_path / (name + ".json")).exists()

@pytest.mark.parametrize("event", ["extra_link", "release"])
def test_warmed_player_is_checked_again_before_noise(preview, tmp_path, monkeypatch, event):
    from concurrent.futures import Future

    preview.noise = Future()
    preview.noise.set_result(np.ones(24000, dtype="float32"))
    monkeypatch.setenv("PDE_SHIM_DUMP_METADATA", "1")
    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(preview.run)
        try:
            _wait_for(task, lambda: preview.connected)
            if event == "extra_link":
                monkeypatch.setenv("PDE_SHIM_OTHER_SINK", "1")
                monkeypatch.setenv("PDE_SHIM_EXTRA_LINK", "1")
                preview.move(70)
                with pytest.raises(io.RefusalError, match="routing changed"):
                    task.result(timeout=5)
            else:
                preview.finish(save=True)
                assert task.result(timeout=5) == 0
        finally:
            preview.finish()
    assert not any((tmp_path / "preview.raw").read_bytes())
    assert not pw_backend.backend().moratorium_active
