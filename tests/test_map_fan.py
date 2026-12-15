"""The offline fan draws the same walk per channel as Measure."""
import json
import xml.etree.ElementTree as ET

import map_fan


def _profile(tmp_path, passport, sessions):
    profile = tmp_path / "profile.json"
    profile.write_text(json.dumps({
        "version": 8, "name": "D3V & Sub",
        "passport": passport,
        "measurement": {"grid": {"f_lo": 20, "ppo": 3},
                        "sessions": sessions},
    }))
    return str(profile)


BASE = {"level": .2, "mag_db": [-34., -31., -36.],
        "scatter_db": [.1, .2, .1], "capture_gain": [.1, "analog"]}
TOP = {"level": .3, "mag_db": [-28., -27., -30.],
       "capture_gain": [.03, "analog"], "capture_offset_db": 12.}


def test_passport_without_a_session(tmp_path):
    profile = _profile(tmp_path, {"FR": {"rungs": [BASE, TOP]}}, {})
    out = tmp_path / "fan.svg"
    assert map_fan.main([profile, "-o", str(out)]) == 0
    root = ET.parse(out).getroot()
    assert "D3V & Sub -- FR, 2 rungs" in root.find("{*}text").text
    assert len(root.findall("{*}path")) == 3  # two rungs and base scatter
    # The stored magnitudes already include the 12 dB gain correction.
    lines = map_fan._fan([BASE, TOP], [20., 25., 32.], BASE["scatter_db"])
    assert lines[1][1] == [6., 4., 6.]


def test_passport_wins_per_channel_and_old_walks_still_draw(tmp_path):
    profile = _profile(tmp_path, {"FL": {"rungs": [BASE, TOP]}}, {
        "s1": {"headroom": {"FL": [BASE], "FR": [BASE]}},
        "headroom": {"FC": [BASE]},
    })
    out = tmp_path / "fan.svg"
    assert map_fan.main([profile, "-o", str(out)]) == 0
    assert not out.exists()
    for ch, n in (("FL", 2), ("FR", 1), ("FC", 1)):
        text = (tmp_path / ("fan-%s.svg" % ch)).read_text()
        assert "%s, %d rungs" % (ch, n) in text
    assert map_fan.main([profile, "--channel", "FL", "-o", str(out)]) == 0
    assert out.read_bytes() == (tmp_path / "fan-FL.svg").read_bytes()
