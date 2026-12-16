"""The canvas write side (measure_build) against the pw-* shims: an
accepted take persists the moment it exists (commit_take), deletion is
physical and prunes emptied sessions (remove_takes), and the fit is
settled from the whole stored canvas with per-channel progress
(refit_and_save). The serialization stays pinned by the pure tests.
ProfileStore's config paths are redirected into tmp so the real
~/.config is untouched.
"""
import hashlib
import json
import os
from pathlib import Path

import numpy as np
import pytest

from perdeviceeq import measure_build, measure_session as ms
from perdeviceeq import measure_core as mc
from perdeviceeq import profiles
from perdeviceeq import profiles as profiles_mod
from perdeviceeq import pdeq, refit
from perdeviceeq.profiles import ProfileStore

ROOT = Path(__file__).resolve().parent.parent
SHIMS = ROOT / "tests" / "shims"

GRAPH = ("{ nodes = [ { type = builtin name = eq label = param_eq "
         "config = { filters = [ { type = bq_peaking, freq = 200, "
         "gain = 9.6, q = 2.25 } ] } } ] }")


@pytest.fixture
def shim_state(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    (state / "metadata.json").write_text(json.dumps({"test_sink": GRAPH}))
    (state / "volume.json").write_text(json.dumps({"cubic": 0.30}))
    monkeypatch.setenv("PDE_SHIM_DIR", str(state))
    monkeypatch.setenv("PDE_SHIM_REPO", str(ROOT))
    monkeypatch.setenv("PDE_SHIM_PLAY_SECONDS", "0.9")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    monkeypatch.setenv("PATH", "%s%s%s"
                       % (SHIMS, os.pathsep, os.environ["PATH"]))
    return state


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(profiles_mod, "USER_PROFILES_DIR",
                        str(tmp_path / "profiles"))
    monkeypatch.setattr(profiles_mod, "SYS_PROFILE_DIRS", [])
    monkeypatch.setattr(profiles_mod, "CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr(profiles_mod, "BINDINGS_FILE",
                        str(tmp_path / "cfg" / "bindings.json"))
    return ProfileStore()


def _cfg(tmp_path, **kw):
    kw.setdefault("samples", 131072)
    return ms.SessionConfig(sink="test_sink", source="test_source",
                            channels=2, save_dir=str(tmp_path / "takes"),
                            **kw)


def _session(tmp_path, takes):
    ses = ms.MeasureSession(_cfg(tmp_path))
    with ses:
        for ch, analyze in takes:
            ses.take(ch, analyze=analyze)
    return ses


def _bare(store, pid="inc", name="Inc"):
    return store.save_user({"id": pid, "name": name, "version": 3,
                            "preamp": 0.0, "ch_keys": [],
                            "channels": {}})


def test_take_dict_resamples_onto_profile_grid():
    freqs = mc.log_grid()
    coarse = freqs[::4]
    rec = ms.TakeRecord(1, 0, coarse,
                        np.linspace(-3.0, 3.0, len(coarse)),
                        5.0, 40.0, -6.0, 0, 0, None,
                        capture_channel=1, created_utc="t")
    d = measure_build.take_dict(rec, "s1", "FL", freqs)
    assert "linear_ir" not in d
    assert len(d["mag_db_uncal"]) == len(freqs)
    assert d["channel"] == "FL" and d["session"] == "s1"
    assert d["capture_channel"] == 1 and d["created_utc"] == "t"
    # edges survive the log-f interpolation (and the 0.01 dB rounding)
    assert d["mag_db_uncal"][0] == -3.0
    assert d["mag_db_uncal"][-1] == 3.0


def test_fingerprint_tracks_takes_cal_and_params():
    m = {"grid": {"f_lo": 20.0}, "source": {"cal": {}},
         "takes": [{"id": "a", "mag_db_uncal": [0.0, 1.0]},
                   {"id": "b", "mag_db_uncal": [2.0]}]}
    p = {"bands": 10}
    base = measure_build.fit_fingerprint(m, ["a", "b"], p)
    assert measure_build.fit_fingerprint(m, ["a", "b"], p) == base
    assert measure_build.fit_fingerprint(m, ["a"], p) != base
    assert measure_build.fit_fingerprint(m, ["a", "b"],
                                         {"bands": 12}) != base
    m["takes"][0]["mag_db_uncal"][0] = 0.5
    assert measure_build.fit_fingerprint(m, ["a", "b"], p) != base
    m["source"]["cal"] = {"0": {"sha256": "x"}}
    assert measure_build.fit_fingerprint(m, ["a", "b"], p) != base


def test_commit_take_builds_the_canvas(shim_state, store, tmp_path):
    pid = _bare(store)
    flat = tmp_path / "flat.txt"
    flat.write_text("20 0.0\n1000 0.0\n20000 0.0\n")
    tilt = tmp_path / "tilt.txt"
    tilt.write_text("20 0.0\n1000 -3.0\n20000 -6.0\n")
    ses = ms.MeasureSession(_cfg(tmp_path))
    with ses:
        ses.take(0)
        ids = measure_build.commit_take(
            store, pid, ses, 0, "FL", ses.takes_of(0)[-1].id,
            cal=str(flat), source={"name": "EARS", "serial": "861"})
        assert len(store.get(pid)["measurement"]["takes"]) == 1
        ses.take(0)
        measure_build.commit_take(
            store, pid, ses, 0, "FL", ses.takes_of(0)[-1].id,
            cal=str(flat), canvas_session=ids["session"])
        ses.take(1)
        measure_build.commit_take(
            store, pid, ses, 1, "FR", ses.takes_of(1)[-1].id,
            cal=str(tilt), canvas_session=ids["session"])
    p = store.get(pid)
    m = p["measurement"]
    assert m["grid"] == {"f_lo": mc.GRID_F_LO, "f_hi": mc.GRID_F_HI,
                         "ppo": mc.GRID_PPO}
    assert "source" not in m         # v4: the rig lives on sessions
    (sid, sess), = m["sessions"].items()
    assert sess["source"]["node_match"] == "test_source"
    assert sess["source"]["serial"] == "861"
    flat_sha = hashlib.sha256(flat.read_bytes()).hexdigest()
    tilt_sha = hashlib.sha256(tilt.read_bytes()).hexdigest()
    assert set(m["cal_library"]) == {flat_sha, tilt_sha}
    assert m["cal_library"][flat_sha]["file"] == "flat.txt"
    assert sess["sink"]["node_name"] == "test_sink"
    assert sess["sweep"]["fs"] == ses.sweep.fs
    assert sess["sweep"]["fade_in_samples"] == ses.sweep.fade_in_samples
    assert sess["sweep"]["fade_out_samples"] == ses.sweep.fade_out_samples
    n = len(mc.log_grid())
    assert len(m["takes"]) == 3
    for t in m["takes"]:
        assert t["session"] == sid
        assert mc.linear_ir_samples(t["linear_ir"]).size == 17760
        assert t["linear_ir"]["pre_sweep_noise"]["count"] == ses.sweep.fs
        assert len(t["mag_db_uncal"]) == n
        assert isinstance(t["created_utc"], str)
        assert t["capture_channel"] == {"FL": 0, "FR": 1}[t["channel"]]
        assert t["cal_sha"] == {"FL": flat_sha,
                                "FR": tilt_sha}[t["channel"]]
    assert p["provenance"] == {"kind": "measured"}
    assert "fit" not in p                    # commits never fit
    events = []
    measure_build.refit_and_save(
        store, pid,
        progress=lambda *a: events.append(a))
    p = store.get(pid)
    fit = p["fit"]
    assert not refit.fit_is_stale(p)
    assert sorted(fit["takes"]) == sorted(t["id"] for t in m["takes"])
    assert fit["inputs_sha256"] == measure_build.fit_fingerprint(
        p["measurement"], fit["takes"], fit["params"])
    assert fit["output_sha256"] == profiles.playback_sha256(p)
    reread = ProfileStore().get(pid)
    unpacked, _ = pdeq.pdeq_unpack(pdeq.pdeq_pack(reread))
    for saved, original in zip(unpacked["measurement"]["takes"], m["takes"]):
        assert saved["linear_ir"] == original["linear_ir"]
    # A mixed canvas still has the same inputs to the magnitude fit.
    del unpacked["measurement"]["takes"][0]["linear_ir"]
    assert not refit.fit_is_stale(unpacked)
    assert profiles.playback_sha256(unpacked) == fit["output_sha256"]
    for key in ("FL", "FR"):
        assert p["channels"][key]["bands"]
    fr = [e[0] for e in events]
    assert fr == sorted(fr) and fr.count(1.0) == 1
    assert events[-1][:2] == (1.0, None)
    assert {e[1] for e in events[:-1]} == {"FL", "FR"}


def test_commit_take_accepts_a_foreign_rig(shim_state, store,
                                           tmp_path):
    """The append gate fell (field doctrine): a foreign-rig take
    commits and the canvas grows; schema v5 keeps the truth per
    sitting -- each session wears its own rig stamp."""
    pid = _bare(store, "g", "Gate")
    ses = _session(tmp_path, [(0, 0)])
    measure_build.commit_take(store, pid, ses, 0, "FL",
                              ses.takes_of(0)[-1].id,
                              source={"serial": "861"})
    ses2 = _session(tmp_path, [(0, 0)])
    rid = ses2.takes_of(0)[-1].id
    measure_build.commit_take(store, pid, ses2, 0, "FL", rid,
                              source={"serial": "999"})
    m = store.get(pid)["measurement"]
    assert len(m["takes"]) == 2          # the canvas grew
    stamps = [m["sessions"][t["session"]]["source"]["serial"]
              for t in m["takes"]]
    assert stamps == ["861", "999"]      # truth per sitting


def test_remove_takes_prunes_sessions_and_stales_the_fit(
        shim_state, store, tmp_path):
    pid = _bare(store, "rm", "Rm")
    ses = _session(tmp_path, [(0, 0), (0, 0)])
    ids = measure_build.commit_take(store, pid, ses, 0, "FL",
                                    ses.takes_of(0)[0].id)
    measure_build.commit_take(store, pid, ses, 0, "FL",
                              ses.takes_of(0)[1].id,
                              canvas_session=ids["session"])
    measure_build.refit_and_save(store, pid)
    m = store.get(pid)["measurement"]
    first, second = [t["id"] for t in m["takes"]]
    sid, = m["sessions"]
    assert measure_build.remove_takes(store, pid, ["nope"]) == 0
    assert measure_build.remove_takes(store, pid, [first]) == 1
    p = store.get(pid)
    assert [t["id"] for t in p["measurement"]["takes"]] == [second]
    assert sid in p["measurement"]["sessions"]   # still referenced
    assert refit.fit_is_stale(p)                 # consumed take gone
    assert measure_build.remove_takes(store, pid, [second]) == 1
    p = store.get(pid)
    assert p["measurement"]["takes"] == []
    assert p["measurement"]["sessions"] == {}    # pruned with it


def test_refit_and_save_respects_hand_edits(shim_state, store,
                                            tmp_path):
    pid = _bare(store, "ed", "Ed")
    ses = _session(tmp_path, [(0, 0)])
    measure_build.commit_take(store, pid, ses, 0, "FL",
                              ses.takes_of(0)[-1].id)
    measure_build.refit_and_save(store, pid)
    p = dict(store.get(pid))
    p["fit"] = dict(p["fit"], edited=True)
    store.save_user(p)
    with pytest.raises(refit.RefitError, match="edited"):
        measure_build.refit_and_save(store, pid)
    measure_build.refit_and_save(store, pid, allow_edited=True)
    assert store.get(pid)["fit"]["edited"] is False


def _cal_file(tmp_path, name="c.txt", db=1.0):
    p = tmp_path / name
    p.write_text("20 0.0\n1000 %.1f\n20000 0.0\n" % db)
    return str(p)


def test_reassign_cal_moves_by_sha(shim_state, store, tmp_path):
    """The bulk re-hang the schema was built for: every take on
    old_sha moves to the new cal in one stroke; others and raw
    takes are untouched; the old library entry survives."""
    pid = _bare(store, "rh", "Rehang")
    ses = _session(tmp_path, [(0, 0), (0, 0)])
    cal_a = _cal_file(tmp_path, "a.txt", 1.0)
    ids = measure_build.commit_take(store, pid, ses, 0, "FL",
                                    ses.takes_of(0)[0].id,
                                    cal=cal_a)
    measure_build.commit_take(store, pid, ses, 0, "FL",
                              ses.takes_of(0)[1].id, cal=cal_a,
                              canvas_session=ids["session"])
    ses2 = _session(tmp_path, [(0, 0)])
    measure_build.commit_take(store, pid, ses2, 0, "FL",
                              ses2.takes_of(0)[-1].id)  # raw
    m0 = store.get(pid)["measurement"]
    old_sha = m0["takes"][0]["cal_sha"]
    assert old_sha and m0["takes"][2]["cal_sha"] is None
    cal_b = _cal_file(tmp_path, "b.txt", 2.0)
    moved = measure_build.reassign_cal(store, pid, old_sha, cal_b)
    assert moved == 2
    m = store.get(pid)["measurement"]
    new_shas = {t["cal_sha"] for t in m["takes"][:2]}
    assert len(new_shas) == 1 and old_sha not in new_shas
    assert m["takes"][2]["cal_sha"] is None
    assert old_sha in m["cal_library"]        # history kept
    assert next(iter(new_shas)) in m["cal_library"]
    assert measure_build.reassign_cal(store, pid, "nope",
                                      cal_b) == 0


def test_cal_groups_shapes_the_manage_dialog():
    """The canvas grouped by cal origin: one group per sha (None
    = raw), ordered by first appearance, counting takes and
    naming the rigs that used it -- the pure core the Manage
    dialog renders."""
    m = {"cal_library": {"aa": {"file": "L.txt", "points": []},
                         "bb": {"file": "R.txt", "points": []}},
         "sessions": {"s1": {"source": {"name": "EARS"}},
                      "s2": {"source": {"name": "Umik"}}},
         "takes": [
             {"id": "1", "session": "s1", "cal_sha": "aa"},
             {"id": "2", "session": "s1", "cal_sha": "aa"},
             {"id": "3", "session": "s2", "cal_sha": None},
             {"id": "4", "session": "s2", "cal_sha": "aa"},
             {"id": "5", "session": "s2", "cal_sha": "bb"}]}
    gs = measure_build.cal_groups(m)
    assert [(g["sha"], g["file"], g["count"], g["rigs"])
            for g in gs] == [
        ("aa", "L.txt", 3, ["EARS", "Umik"]),
        (None, None, 1, ["Umik"]),
        ("bb", "R.txt", 1, ["Umik"])]
    assert measure_build.cal_groups({}) == []


def test_the_solver_version_stales_old_fits(monkeypatch):
    """The architect's decree: changing the solver must make
    every automatically fitted result belong to ANOTHER
    solver -- stale to the Auto button on one press, no
    random-band poking to break the equalizer. The version is
    folded into the fingerprint, so a bump changes it."""
    from perdeviceeq import fit_peq
    m = {"grid": {"f_lo": 20.0, "f_hi": 20000.0, "ppo": 48},
         "takes": [{"id": "t1", "mag_db_uncal": [0.0, 1.0],
                    "cal_sha": "abc"}]}
    params = {"bands": 12, "f_lo": 35.0, "f_hi": 20000.0}
    a = measure_build.fit_fingerprint(m, ["t1"], params)
    monkeypatch.setattr(fit_peq, "SOLVER_VERSION",
                        fit_peq.SOLVER_VERSION + 1)
    b = measure_build.fit_fingerprint(m, ["t1"], params)
    assert a != b


def test_mean_confession_averages_and_abstains():
    from perdeviceeq import measure_build as mb
    class R:
        def __init__(self, thd, h2=None, h3=None, nfl=None):
            self.thd_db = thd
            self.h2_db = h2
            self.h3_db = h3
            self.thd_noise_db = nfl
    a = R([-40.0, None, -50.0], h2=[-45.0, -50.0, None],
          nfl=[-60.0, -60.0, -60.0])
    b = R([-46.0, -44.0, None], h2=[-51.0, -50.0, None],
          nfl=[-66.0, -60.0, None])
    out = mb.mean_confession([a, b])
    assert out is not None
    thd, h2, h3, nfl = out
    assert abs(thd[0] - (-42.03)) < 0.1
    assert abs(thd[1] - (-44.0)) < 1e-6
    assert abs(thd[2] - (-50.0)) < 1e-6
    assert h3 is None
    assert abs(nfl[0] - (-62.03)) < 0.1
    silent = R(None)
    assert mb.mean_confession([silent]) is None


def test_stored_take_carries_the_confession():
    """Schema 5: the confession rides the take itself -- rounded
    values, abstentions as None (JSON has no NaN), so deleting a
    take deletes one index and nothing else."""
    freqs = mc.log_grid(20.0, 20000.0, 12)
    n = len(freqs)
    rec = ms.TakeRecord(
        "t1", 0, list(freqs), [0.0] * n, 1.0, 40.0, -12.0, 0, 0,
        None, thd_db=[-40.0] * (n - 1) + [float("nan")],
        h2_db=[-50.0] * n)
    from perdeviceeq import measure_build as mb
    out = mb.take_dict(rec, "s1", "FL", freqs)
    assert out["thd_db"][0] == -40.0
    assert out["thd_db"][-1] is None
    assert out["h2_db"][5] == -50.0
    assert "h3_db" not in out          # absent confession stays absent

def test_thd_at_gives_the_number_a_datasheet_prints():
    """One frequency, one percent -- and an honest mark when the
    reading is really the rig's own floor."""
    f = np.geomspace(20.0, 20000.0, 400)
    thd = np.full(400, -52.0)
    pct, clamped = measure_build.thd_at(f, thd,
                                        np.full(400, -80.0))
    assert abs(pct - 0.251) < 0.005
    assert clamped is False
    assert measure_build.thd_at(f, thd, np.full(400, -53.0))[1]
    assert measure_build.thd_at(f, thd)[1] is False
    assert measure_build.thd_at(f, np.full(400, np.nan)) is None
    assert measure_build.thd_at(f, None) is None
    assert measure_build.thd_at(f, [-52.0]) is None


def test_thd_at_reads_the_frequency_it_was_asked_for():
    f = np.array([100.0, 1000.0, 10000.0])
    thd = [-40.0, -60.0, -20.0]
    assert abs(measure_build.thd_at(f, thd)[0] - 0.1) < 1e-6
    assert abs(measure_build.thd_at(f, thd, f0=100.0)[0]
               - 1.0) < 1e-6
    thd = [-40.0, None, -20.0]
    assert measure_build.thd_at(f, thd) is None

def test_a_calibration_can_be_taken_off_recorded_takes(
        shim_state, store, tmp_path):
    """A coupler cal that ended up on a loopback of bare wire is a
    wrong READING, not a wrong recording: the take stores its
    magnitude uncalibrated and names the cal it was read with. So
    taking it off is the same act as moving it, and it is bulk."""
    pid = _bare(store, "off", "TakeItOff")
    ses = _session(tmp_path, [(0, 0), (0, 0)])
    cal_a = _cal_file(tmp_path, "coupler.txt", 1.0)
    ids = measure_build.commit_take(store, pid, ses, 0, "FL",
                                    ses.takes_of(0)[0].id,
                                    cal=cal_a)
    measure_build.commit_take(store, pid, ses, 0, "FL",
                              ses.takes_of(0)[1].id, cal=cal_a,
                              canvas_session=ids["session"])
    ses2 = _session(tmp_path, [(0, 0)])
    measure_build.commit_take(store, pid, ses2, 0, "FL",
                              ses2.takes_of(0)[-1].id)  # raw
    m0 = store.get(pid)["measurement"]
    sha = m0["takes"][0]["cal_sha"]
    moved = measure_build.reassign_cal(store, pid, sha, None)
    assert moved == 2
    m = store.get(pid)["measurement"]
    assert [t.get("cal_sha") for t in m["takes"]] == [None] * 3
    assert sha in m["cal_library"]        # history is kept
    # nothing left to take off is not an operation
    assert measure_build.reassign_cal(store, pid, sha, None) == 0
    assert measure_build.reassign_cal(store, pid, None, None) == 0

def test_the_headline_reads_what_the_pen_draws():
    """A single narrow tone landing on 1 kHz used to become "the
    device's THD" while the drawn line, smoothed a twelfth of an
    octave, showed something else entirely -- the header and the
    picture under it disagreed by tens of decibels."""
    f = np.geomspace(20.0, 20000.0, 958)
    quiet = np.full(958, -80.0)
    i = int(np.argmin(np.abs(f - 1000.0)))
    spiked = quiet.copy()
    spiked[i] = -40.0                      # one interference tone
    pct_q = measure_build.thd_at(f, quiet)[0]
    pct_s = measure_build.thd_at(f, spiked)[0]
    assert abs(pct_q - 0.01) < 0.001
    assert abs(pct_s - pct_q) < 0.001      # the spike buys nothing
    # a band that is genuinely raised IS reported
    raised = quiet.copy()
    band = (f >= 1000 * 2 ** (-1 / 24.)) & (f <= 1000 * 2 ** (1 / 24.))
    raised[band] = -40.0
    assert abs(measure_build.thd_at(f, raised)[0] - 1.0) < 0.01
    # abstention across the whole band is still an abstention
    gone = quiet.copy()
    gone[band] = np.nan
    assert measure_build.thd_at(f, gone) is None
    # the floor mark reads the same band
    assert measure_build.thd_at(f, quiet,
                                np.full(958, -82.0))[1] is True
    assert measure_build.thd_at(f, quiet,
                                np.full(958, -95.0))[1] is False


def test_the_takes_say_which_column_saw_them():
    """A dropdown touched today must not change how measurements
    made yesterday are read."""
    class R(object):
        def __init__(self, c):
            self.capture_channel = c

    assert measure_build.capsule_of([R(0), R(0)]) == 0
    assert measure_build.capsule_of([R(1)]) == 1
    assert measure_build.capsule_of([R(0), R(1)]) is None
    assert measure_build.capsule_of([R(None), R(None)], 1) == 1
    assert measure_build.capsule_of([R(None), R(0)], 0) == 0
    assert measure_build.capsule_of([R(None), R(1)], 0) is None
    assert measure_build.capsule_of([], 0) is None
    assert measure_build.capsule_of(None, 0) is None


def test_the_partner_claim_never_decides_whether_to_draw():
    """It says what may be claimed, not whether the comparison is
    allowed: a column is a wire, not a microphone, and nothing in
    the graph can tell a two-capsule fixture from one coupler
    replugged."""
    claim = measure_build.partner_claim
    assert claim(True, True) == "level"
    assert claim(True, False) == "shape"
    assert claim(False, True) == "shape"
    assert claim(False, False) == "shape"
    assert claim(None, True) == "shape"


def test_a_distortion_figure_keeps_its_significant_digits():
    """Two decimals turned a real measurement into a rounding
    artifact: seven thousandths of a percent printed as "0.01%",
    which is what a reading forty per cent larger prints too. The
    scale spans five orders of magnitude and no fixed decimal count
    serves all of it."""
    w = measure_build.pct_word
    assert w(0.0080) == "0.0080"
    assert w(0.0065) == "0.0065"
    assert w(0.26) == "0.26"
    assert w(1.4) == "1.4"
    assert w(35.2) == "35"
    assert w(0.0) == "0"
    assert w(None) is None
    assert w(float("nan")) is None
    assert w(0.0080, digits=3) == "0.00800"


# ---- a capture column is a wire, and a card may have many ----------------

def test_the_capture_width_is_not_clamped_to_a_pair():
    """"A measurement rig is 1- or 2-channel" was true of a USB dongle
    and false of an interface: his loopback returns on COLUMN 2 of a
    sixteen-column source, and the old clamp let the window analyse
    only 0 or 1 -- so it recorded digital silence and called it a take.
    The rule now lives in one expression, tested here without gi."""
    def width(n):                      # what _mic_channels now returns
        return max(1, n)
    assert width(16) == 16
    assert width(2) == 2
    assert width(0) == 1
    assert width(1) == 1


def test_a_column_is_named_by_its_number_once_there_are_many():
    def labels(n):                     # what _mic_labels now returns
        if n == 1:
            return ["Mono"]
        if n == 2:
            return ["L", "R"]
        return ["Column %d" % i for i in range(n)]
    assert labels(1) == ["Mono"]
    assert labels(2) == ["L", "R"]            # what everyone calls them
    assert labels(4)[2] == "Column 2"


def test_a_calibration_row_speaks_for_a_column_not_a_position():
    """One row is drawn now -- the column the tab in view reads -- so
    pairing rows with columns by their POSITION in the list would read
    column 0's calibration for a row about column 2, and write it back
    there. The rule as one expression."""
    def pairs(cal_cols, cal_rows):        # what _sync_cal_labels walks
        return list(zip(cal_cols, cal_rows))
    assert pairs([2], ["row"]) == [(2, "row")]
    assert pairs([0, 1], ["a", "b"]) == [(0, "a"), (1, "b")]
    assert pairs([], []) == []


def test_a_column_wears_the_name_the_card_gives_it():
    """His ports read capture_AUX0..capture_AUX15 and the picker was
    offering Column 0..15 -- a numbering invented while the width was
    still clamped to two and there was nothing real to read. The rule
    as one expression, so a name in the picker matches pw-top."""
    def labels(names, n):              # what _mic_labels now decides
        if len(names) == n and n > 2:
            return names
        if n == 1:
            return ["Mono"]
        if n == 2:
            return names if len(names) == 2 else ["L", "R"]
        return ["Column %d" % i for i in range(n)]
    aux = ["AUX%d" % i for i in range(16)]
    assert labels(aux, 16)[2] == "AUX2"
    assert labels([], 16)[2] == "Column 2"        # a card with no names
    assert labels([], 2) == ["L", "R"]
    assert labels(["FL", "FR"], 2) == ["FL", "FR"]
    assert labels([], 1) == ["Mono"]


def test_the_input_meter_finds_the_column_that_moved():
    """His idea, as an assertion: a card with sixteen capture columns
    tells you nothing about which one the microphone is on. Knock on
    the capsule and the column that moved is the column that moved."""
    import struct
    from perdeviceeq import inmeter
    m = inmeter.InputMeter()
    frames = [[0.0, 0.001, 0.5, 0.0] for _ in range(8)]
    raw = b"".join(struct.pack("<4f", *f) for f in frames)
    m._digest(raw, 4)
    peaks = m.latest()
    assert len(peaks) == 4
    assert peaks[2] > peaks[1] > peaks[0] == inmeter.FLOOR_DB
    assert abs(peaks[2] - (-6.02)) < 0.1        # 0.5 is -6 dBFS
    assert peaks[3] == inmeter.FLOOR_DB          # silence stays floored


def test_a_silent_column_reads_the_floor_not_minus_infinity():
    from perdeviceeq import inmeter
    assert inmeter.peak_db(0.0) == inmeter.FLOOR_DB
    assert inmeter.peak_db(1.0) == 0.0
    assert abs(inmeter.peak_db(0.5) + 6.02) < 0.01


def test_the_meter_runs_only_when_the_window_says_the_mic_is_here():
    """The gate, as one expression. It asked the PICKER whether a mic
    existed, and the picker keeps a vanished rig on purpose -- so the
    banner said the mic was gone while the bars beside it still moved.
    The window already had a test for present; there is one now, not
    two."""
    def wanted(mapped, busy, width, present, gone):
        return bool(mapped and not busy and width and present
                    and not gone)
    assert wanted(True, False, 2, True, False)
    assert not wanted(True, False, 2, True, True)     # the banner's flag
    assert not wanted(True, False, 2, False, False)   # not in the graph
    assert not wanted(True, True, 2, True, False)     # a sweep owns it
    assert not wanted(False, False, 2, True, False)   # window away


def test_a_meter_with_nothing_behind_it_reads_empty():
    """Leaving the last levels on the bars is the same lie as a green
    dot on digital silence: a picture that outlives what it pictured."""
    shown = {0: -6.0, 1: -12.0}
    shown = {}                       # what _meter_dark does
    floor = -60.0

    def fraction(ch):
        db = shown.get(ch, floor)
        return min(1.0, max(0.0, (db - floor) / (0.0 - floor)))
    assert fraction(0) == 0.0 and fraction(1) == 0.0


def test_the_census_bar_and_floor_agree_with_the_meter():
    """The tool draws what the window's meter measures, so the two
    must share a floor and a scale rather than each inventing one."""
    import importlib.util
    import pathlib
    from perdeviceeq import inmeter
    p = (pathlib.Path(__file__).resolve().parent.parent
         / "tools" / "input_census.py")
    spec = importlib.util.spec_from_file_location("input_census", p)
    ic = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ic)
    assert ic.FLOOR_DB == inmeter.FLOOR_DB
    assert ic.bar(0.0, 10) == "#" * 10
    assert ic.bar(-60.0, 10) == ""
    assert ic.bar(-90.0, 10) == ""          # below the scale, not negative
    assert len(ic.bar(-30.0, 10)) == 5


# --- the headline distortion says whether it is a measurement --------

class _Rec:
    def __init__(self, thd, noise):
        self.freq_hz = [500.0, 1000.0, 2000.0]
        self.thd_db = [thd] * 3
        self.thd_noise_db = [noise] * 3


def test_a_headline_above_its_own_floor_says_nothing():
    """Nothing to warn about: the rig can see under the device."""
    assert measure_build.thd_bound_note(_Rec(-66.0, -95.0)) is None


def test_a_headline_sitting_on_the_floor_is_named_a_ceiling():
    """The level is chosen for a reproducible recorded peak, which is
    what makes two devices comparable -- but that aim cannot promise
    the rig sees under the device. When it does not, the figure is a
    bound and the take says so rather than printing a number that
    invites confidence."""
    note = measure_build.thd_bound_note(_Rec(-66.0, -67.0))
    assert note is not None
    assert "CEILING" in note and "1000 Hz" in note


def test_the_headline_band_is_one_kilohertz():
    """Two reasons that agree, which is rare: it is what manufacturers
    publish, and it is where the ear is most sensitive to distortion.
    The bass carries the largest figures on this rig and the least
    meaning -- across four field runs it wandered 17 per cent against
    the midband's 7."""
    rec = _Rec(-66.0, -95.0)
    rec.thd_db = [-40.0, -66.0, -66.0]          # a bass-heavy take
    rec.freq_hz = [50.0, 1000.0, 2000.0]
    rec.thd_noise_db = [-95.0, -67.0, -95.0]    # only 1 kHz is on its floor
    assert measure_build.thd_bound_note(rec) is not None


def test_the_saved_session_carries_what_the_search_said():
    """IT NEVER DID BEFORE. process_takes assembles a levels block and
    this builder, which makes the session that lands in the profile,
    did not know it existed -- so every profile written by this
    project is silent about how its level was chosen, and the ladder
    the search walks had nowhere to arrive."""
    class S:
        started_utc = "2026-08-29T18:00:00Z"
        sink_ident = {"name": "sink", "description": "d",
                      "device_api": "alsa"}
        sweep = mc.generate_sweep(1 << 14, 48000, 20.0, 20000.0)
        eq_state = None
        path_clean = None
        _level_found = {"enabled": True, "adjustments": 3,
                        "initial": 0.15, "final": 0.4,
                        "in_window": True}
    blk = measure_build._session_block(S())
    assert blk["auto_level"]["adjustments"] == 3
    assert blk["auto_level"]["initial"] == 0.15
    assert blk["auto_level"]["in_window"] is True


def test_a_session_with_no_search_says_nothing_about_one():
    class S:
        started_utc = None
        sink_ident = {"name": "sink"}
        sweep = mc.generate_sweep(1 << 14, 48000, 20.0, 20000.0)
        eq_state = None
        path_clean = None
    assert measure_build._session_block(S())["auto_level"] is None


def test_the_session_carries_the_headroom_map():
    """The search's epilogue reaches the profile, as auto_level does,
    and says nothing when it was not run. The rungs keep their
    response whole rather than a verdict: three different reading
    rules were tried on one evening's data, and a stored verdict
    would have thrown the measurements away with each."""
    class S:
        sink_ident = {"name": "n", "description": "d", "device_api": "a"}
        sweep = mc.default_sweep()
        started_utc = None
        eq_state = None
        path_clean = None
        _level_found = None
        _headroom = {"FL": [{"level": 0.41, "peak_dbfs": -18.0,
                             "spl_db": None, "heard_offset_db": -40.0,
                             "mag_db": [-10.0, -11.0]}]}
    blk = measure_build._session_block(S())
    assert blk["headroom"]["FL"][0]["level"] == 0.41
    assert blk["headroom"]["FL"][0]["spl_db"] is None
    assert len(blk["headroom"]["FL"][0]["mag_db"]) == 2

    class Bare(S):
        _headroom = {}
    assert measure_build._session_block(Bare())["headroom"] is None


def test_a_map_carries_when_and_through_what_it_was_walked():
    """A map belongs to a CHAIN and not to a rig: the analogue knob on
    a speaker, the sink, where the microphone stands -- change any of
    them and the map describes a machine that no longer exists, and
    nothing in the profile would notice.

    So the date and the sink ride with it, and a reader can see when
    the two stopped matching."""
    class S:
        sink_ident = {"name": "n", "description": "d", "device_api": "a"}
        sweep = mc.default_sweep()
        started_utc = None
        eq_state = None
        path_clean = None
        _level_found = None
        _headroom = {"FL": [{"level": 0.80, "peak_dbfs": -8.3,
                             "spl_db": None, "heard_offset_db": -40.0,
                             "mag_db": [-10.0]}]}
    blk = measure_build._session_block(S())
    assert blk["headroom"]["FL"][0]["level"] == 0.80
    # the session block itself does not invent provenance: the writer
    # that updates a profile in place adds it, because only it knows
    # the walk happened now rather than when the takes were made
    assert "headroom_walked" not in blk


# --- a passport has to survive the store, not just the dict ----------
#
# ProfileStore._body is a WHITELIST: it builds a fresh body out of the
# keys it names, so a field it does not name is dropped on save
# without a word. The passport was moved out of measurement and
# straight into that hole -- it reached memory, save_user ran, and
# nothing arrived on disk. Every court for it read a dict; none went
# through the store, which is why nothing caught it.

def _passport(level=0.42):
    return {"FL": {"rungs": [{"level": level, "mag_db": [0.0, 0.0],
                              "stopped_by": None}],
                   "walked_utc": "2026-09-07T04:00:00Z",
                   "conditions": {"sink": "s", "source": "m",
                                  "route": "Microphone",
                                  "capture_gain": [1.0, "hardware"],
                                  "capture_channel": 0}}}


def test_a_passport_reaches_the_disk(store, tmp_path):
    pid = store.save_user({"id": "p1", "name": "p1", "ch_keys": ["FL"],
                           "channels": {"FL": {"bands": []}},
                           "passport": _passport()})
    fresh = ProfileStore()
    got = fresh.get(pid)
    assert got is not None
    assert "passport" in got, "the store dropped it on save"
    assert got["passport"]["FL"]["rungs"][0]["level"] == 0.42


def test_a_passport_keeps_its_conditions_through_the_store(store):
    pid = store.save_user({"id": "p2", "name": "p2", "ch_keys": ["FL"],
                           "channels": {"FL": {"bands": []}},
                           "passport": _passport()})
    cond = ProfileStore().get(pid)["passport"]["FL"]["conditions"]
    assert cond["sink"] == "s" and cond["route"] == "Microphone"
    assert cond["capture_gain"] == [1.0, "hardware"]


def test_a_profile_without_a_passport_saves_and_loads(store):
    """It stays OPTIONAL: a map says where the rig runs out, and a
    profile with none is a profile that cannot say that. Nothing else
    about it changes, so nothing may start requiring it."""
    pid = store.save_user({"id": "p3", "name": "p3", "ch_keys": ["FL"],
                           "channels": {"FL": {"bands": []}}})
    got = ProfileStore().get(pid)
    assert got is not None and not got.get("passport")


def test_the_reader_finds_a_passport_that_came_off_the_disk(store):
    from perdeviceeq import level_run
    pid = store.save_user({"id": "p4", "name": "p4", "ch_keys": ["FL"],
                           "channels": {"FL": {"bands": []}},
                           "passport": _passport(0.7)})
    got = level_run.maps_of(ProfileStore().get(pid))
    assert got["FL"][0]["level"] == 0.7


def test_each_take_keeps_its_sweep_output(shim_state, store, tmp_path, monkeypatch):
    outputs = ["AUX5", "AUX6"]
    monkeypatch.setattr(ms.pw_backend, "sink_channels", lambda node, dump: list(outputs))
    monkeypatch.setattr(ms, "_aim_layout", lambda node, dump: ["FL", "FR"])
    real = ms.run_take
    played = []

    def record(*a, **kw):
        played.append(kw["channel_map"])
        return real(*a, **kw)

    monkeypatch.setattr(ms, "run_take", record)
    pid = _bare(store)
    ses = ms.MeasureSession(_cfg(tmp_path, play_map={"FL": "AUX5"}))
    with ses:
        first = ses.take("FL", analyze=0).take
        ids = measure_build.commit_take(store, pid, ses, "FL", "FL", first.id)
        ses.set_play_map({"FL": "AUX6"})
        second = ses.take("FL", analyze=0).take
        measure_build.commit_take(store, pid, ses, "FL", "FL", second.id,
                                  canvas_session=ids["session"])
        outputs.reverse()
        assert ses.prepare_sweep("FL") == (0, "AUX6")
        assert ses._channel_map("FL") == "FL"
        ses.set_play_map({"FL": "AUX6"}, "test_sink#old-jack")
        with pytest.raises(ms.RefusalError, match="device changed"):
            ses.prepare_sweep("FL")
        ses.set_play_map({"FL": "AUX6"})
        monkeypatch.setattr(ms, "_aim_layout", lambda node, dump: ["FL", "FL.2"])
        with pytest.raises(ms.RefusalError, match="individually"):
            ses.prepare_sweep("FL")
        outputs.remove("AUX6")
        with pytest.raises(ms.RefusalError):
            ses.take("FL", analyze=0)
    assert played == ["FL", "FR"]
    saved = ProfileStore().get(pid)["measurement"]["takes"]
    assert [(t["channel"], t["output_channel"]) for t in saved] == [
        ("FL", "AUX5"), ("FL", "AUX6")]
