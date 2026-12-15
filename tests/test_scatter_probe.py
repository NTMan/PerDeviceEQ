"""A repeat is a new sweep even when the requested level stays put."""
import json
from types import SimpleNamespace

import pytest

import scatter_probe as probe
from perdeviceeq import level_run, pw_backend, sweep_io


@pytest.fixture
def walk(tmp_path, monkeypatch):
    source = {"name": "mic", "id": 8, "channels": ["FL", "FR"]}
    monkeypatch.setattr(pw_backend, "list_sources", lambda: [source])
    monkeypatch.setattr(pw_backend, "list_sinks", lambda: [{"name": "sink"}])
    monkeypatch.setattr(pw_backend, "backend", lambda: None)
    monkeypatch.setattr(sweep_io, "write_sweep_files", lambda *args: "test.wav")
    out = tmp_path / "readings.json"

    def run(events, *args):
        readings = iter(events)
        node = {"type": "PipeWire:Interface:Node", "id": 8, "info": {
            "props": {"node.name": "mic", "media.class": "Audio/Source"}}}
        route = {"active": True, "hw_volume": True, "volume_base": .1,
                 "channel_volumes": [.125, .064]}
        monkeypatch.setattr(sweep_io, "pw_dump", lambda: [node])
        monkeypatch.setattr(pw_backend, "input_routes", lambda name, dump: [route])

        def play(*unused):
            event = next(readings)  # an unexpected repeat fails the test
            if isinstance(event, BaseException):
                raise event
            route["channel_volumes"][1] = .008
            got = SimpleNamespace(noise_dbfs=-80., mag_db=[-30., float("nan")])
            return None, event, event >= 0, got

        monkeypatch.setattr(level_run, "_play_rung", play)
        status = probe.main(["--sink", "sink", "--mic", "mic", "--column", "1",
                             "--start", ".2", "--out", str(out), *args])
        return status, json.loads(out.read_text()) if out.exists() else None
    return run


@pytest.mark.parametrize("peak, reason", [(0., "clipped"), (-2., "peak"),
                                          (-1.999, "peak")])
def test_stop_before_another_repeat(walk, peak, reason):
    status, data = walk([peak])
    assert status == 0 and data["stopped_by"] == reason
    assert len(data["rungs"][0]["sweeps"]) == 1


def test_each_repeat_keeps_its_own_column_gain(walk):
    # This peak rounds to the limit but is still below it.
    status, data = walk([-2.001, -3.], "--rungs", "1")
    assert status == 0 and "stopped_by" not in data
    a, b = data["rungs"][0]["sweeps"]
    assert a["capture_gain"][0] == pytest.approx(.4)
    assert b["capture_gain"][0] == pytest.approx(.2)
    assert a["capture_gain"][1] == b["capture_gain"][1] == "analog"
    assert a["mag_db"] == [-30., None]


@pytest.mark.parametrize("error, code", [(sweep_io.RefusalError("gap"), 2),
                                         (sweep_io.MeasureError("timeout"), 1),
                                         (KeyboardInterrupt(), 130)])
def test_stop_in_a_partial_rung_keeps_completed_sweeps(walk, error, code):
    status, data = walk([-18., -17., -12., error])
    assert status == code
    assert [len(r["sweeps"]) for r in data["rungs"]] == [2, 1]


def test_first_refusal_writes_no_empty_rung(walk):
    assert walk([sweep_io.RefusalError("busy")]) == (2, None)


def test_missing_gain_stays_unknown_and_reused_id_is_refused(monkeypatch):
    source = {"id": 8, "name": "mic"}
    props = {"node.name": "mic", "media.class": "Audio/Source"}
    node = {"type": "PipeWire:Interface:Node", "id": 8, "info": {"props": props}}
    monkeypatch.setattr(sweep_io, "pw_dump", lambda: [node])
    assert probe.capture_gain(source, 0) is None
    props["node.name"] = "other"
    with pytest.raises(sweep_io.RefusalError):
        probe.capture_gain(source, 0)
