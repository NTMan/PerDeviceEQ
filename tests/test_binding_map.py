"""The channel map lives with the binding, not with the profile.

A profile's channels name the sides of a transducer; a sink's channels name
routes. The correspondence between them belongs to neither, so it is kept
where the node's other route facts are kept: in bindings.json, next to the
profile id.
"""
import json
import os

import pytest

from perdeviceeq import eq, profiles as P


NODE = "alsa_output.usb-Topping_M62-00.HiFi__Line1__sink"
OTHER = "alsa_output.usb-miniDSP_IL-DSP-00.analog-stereo"
PK = {"type": "PK", "freq": 1000, "gain": -3.0, "q": 1.0, "enabled": True}


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(P, "CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(P, "BINDINGS_FILE", str(tmp_path / "bindings.json"))
    monkeypatch.setattr(P, "USER_PROFILES_DIR", str(tmp_path / "profiles"))
    os.makedirs(tmp_path / "profiles", exist_ok=True)
    return P.ProfileStore()


def _written(tmp_path):
    with open(tmp_path / "bindings.json", encoding="utf-8") as f:
        return json.load(f)


# ---- file format ----------------------------------------------------------

def test_a_bare_id_is_not_read(store, tmp_path):
    """The shape before maps existed, and no reader is kept alive for
    it: one file, one form. The row is dropped, not silently adopted."""
    with open(tmp_path / "bindings.json", "w", encoding="utf-8") as f:
        json.dump({NODE: "abc123"}, f)
    s = P.ProfileStore()
    assert s.binding_for(NODE) is None
    assert s.map_for(NODE) == {}
    assert s.slots_for(NODE) is None


def test_every_node_is_written_as_a_record(store, tmp_path):
    """All three keys, present even when empty: an absent key and an
    empty one would be two ways to say one nothing."""
    store.set_binding(NODE, "abc123")
    assert _written(tmp_path) == {
        NODE: {"profile": "abc123", "map": {}, "pinned": {}}}


def test_a_node_that_remembers_nothing_is_not_written(store, tmp_path):
    """A row with no profile, no map and no pin says nothing about the
    node it names."""
    store.set_binding(NODE, "abc123")
    store.set_map(NODE, {"FL": "FL"})
    store.set_binding(NODE, None)
    store.set_map(NODE, {})
    assert _written(tmp_path) == {}


def test_a_mapped_node_is_written_as_a_record(store, tmp_path):
    store.set_binding(NODE, "abc123")
    store.set_map(NODE, {"AUX0": "FL", "AUX1": "FR", "AUX2": None})
    rec = _written(tmp_path)[NODE]
    assert rec["profile"] == "abc123"
    assert rec["map"] == {"AUX0": "FL", "AUX1": "FR", "AUX2": None}


def test_a_record_survives_a_reload(store, tmp_path):
    store.set_binding(NODE, "abc123")
    store.set_map(NODE, {"AUX0": "FL", "AUX1": "FR"})
    s = P.ProfileStore()
    assert s.binding_for(NODE) == "abc123"
    assert s.slots_for(NODE) == ["FL", "FR"]


def test_one_node_s_map_does_not_reach_another(store):
    """Two identical cards on one machine are two outputs, not one."""
    store.set_binding(NODE, "abc123")
    store.set_binding(OTHER, "abc123")
    store.set_map(NODE, {"AUX0": "FL", "AUX1": "FR"})
    assert store.slots_for(OTHER) is None


# ---- what a card has declared ---------------------------------------------

def test_a_card_that_names_a_channel_has_declared_it():
    """FL beside FL is read, not guessed, so a profile born on this
    sink starts with the sides the card names -- in sink order."""
    assert eq.spatial_targets(["FL", "FR"]) == ["FL", "FR"]
    assert eq.spatial_targets(
        ["FL", "FR", "FC", "LFE", "SL", "SR"]) == \
        ["FL", "FR", "FC", "LFE", "SL", "SR"]


def test_a_card_that_declares_nothing_gets_nothing():
    """AUX0 is a bus, not a place. A ten-channel card offering only
    buses starts empty and the hand pairs it, once."""
    assert eq.spatial_targets(
        ["AUX0", "AUX1", "AUX2", "AUX3"]) == []
    assert eq.spatial_targets([]) == []
    assert eq.spatial_targets(None) == []
    assert eq.spatial_targets(["AUX0", "FR", "AUX1"]) == ["FR"]


# ---- which capsule captures which target ----------------------------------

def test_a_column_says_what_it_captures(tmp_path, monkeypatch):
    """Kept per column, because a column is the thing that exists;
    read per target, because that is the question a take asks."""
    from perdeviceeq import measure_prefs as MP
    monkeypatch.setattr(MP, "MIC_PROFILES_FILE",
                        str(tmp_path / "mic.json"))
    st = MP.MicProfileStore()
    pid = st.save({"name": "EARS", "node_match": "n#0",
                   "columns": {"0": {"takes": ["FL"]},
                               "1": {"takes": ["FR"]}}})
    st = MP.MicProfileStore()
    assert st.takes_of(pid) == {"FL": 0, "FR": 1}
    assert st.columns_of(pid) == [0, 1]


def test_a_declared_column_captures_nothing_until_told(tmp_path,
                                                       monkeypatch):
    """Declaring a wire and pointing it at a target are two acts, and
    the first survives without the second."""
    from perdeviceeq import measure_prefs as MP
    monkeypatch.setattr(MP, "MIC_PROFILES_FILE",
                        str(tmp_path / "mic.json"))
    st = MP.MicProfileStore()
    pid = st.save({"name": "CM106", "node_match": "n#0",
                   "columns": {"0": {}}})
    st = MP.MicProfileStore()
    assert st.columns_of(pid) == [0]
    assert st.takes_of(pid) == {}


# ---- reconciliation -------------------------------------------------------

def test_a_first_bind_answers_itself(store):
    m = store.reconcile_map(NODE, ["FL", "FR"], ["FL", "FR"])
    assert m == {"FL": "FL", "FR": "FR"}


def test_aux_buses_need_positions_even_for_a_single_curve(store):
    sink = ["AUX0", "AUX1", "AUX2"]
    for keys in (["FL"], ["FL", "FR"]):
        assert store.reconcile_map(NODE, keys, sink) == dict.fromkeys(sink)
    store.pin_channel(NODE, "AUX2", "FR")
    assert store.reconcile_map(NODE, ["FL"], sink) == {
        "AUX0": None, "AUX1": None, "AUX2": "FL"}
    assert store.reconcile_map(NODE, ["FL", "FR"], sink) == {
        "AUX0": None, "AUX1": None, "AUX2": "FR"}


def test_multiple_outputs_can_share_a_position(store):
    sink = ["AUX%d" % i for i in range(1, 11)]
    pins = {"AUX5": "FL", "AUX6": "FL", "AUX8": "FR"}
    for ch, pos in pins.items():
        store.pin_channel(NODE, ch, pos)
    expected = dict.fromkeys(sink)
    expected.update(pins)
    assert store.reconcile_map(NODE, ["FL", "FR"], sink) == expected
    assert store.reconcile_map(NODE, ["FL"], sink) == {
        ch: "FL" if ch in pins else None for ch in sink}
    assert store.reconcile_map(NODE, [], sink) == dict.fromkeys(sink)
    assert P.ProfileStore().reconcile_map(NODE, ["FL", "FR"], sink) == expected


def test_a_widened_sink_keeps_what_was_and_answers_the_rest(store):
    """The card changed mode and grew from two channels to ten."""
    store.set_map(NODE, {"FL": "FL", "FR": "FR"})
    m = store.reconcile_map(NODE, ["FL", "FR"],
                            ["FL", "FR", "FC", "LFE"])
    assert m == {"FL": "FL", "FR": "FR", "FC": None, "LFE": None}


def test_a_narrowed_sink_drops_the_channels_it_no_longer_has(store):
    store.set_map(NODE, {"FL": "FL", "FR": "FR", "FC": None, "LFE": None})
    assert store.reconcile_map(NODE, ["FL", "FR"], ["FL", "FR"]) == \
        {"FL": "FL", "FR": "FR"}


def test_reordered_outputs_keep_the_new_wire_order(store):
    store.reconcile_map(NODE, ["FL", "FR"], ["FL", "FR"])
    store.reconcile_map(NODE, ["FL", "FR"], ["FR", "FL"])
    assert list(P.ProfileStore().map_for(NODE)) == ["FR", "FL"]


def test_reconciling_an_unchanged_map_writes_nothing(store, tmp_path):
    store.set_binding(NODE, "abc123")
    store.reconcile_map(NODE, ["FL", "FR"], ["FL", "FR"])
    before = os.stat(tmp_path / "bindings.json").st_mtime_ns
    store.reconcile_map(NODE, ["FL", "FR"], ["FL", "FR"])
    assert os.stat(tmp_path / "bindings.json").st_mtime_ns == before


# ---- what reaches the wire ------------------------------------------------

def test_the_hook_s_graph_is_cut_by_the_stored_map(store):
    """The feed runs where the sink cannot be asked, so the map is the
    only thing that knows how wide the node is. (A cut asks for no
    preamp, so every filters list here is the correction's.)"""
    pid = store.save_user({"name": "Pair",
                           "floor_off": True, "preamp": 0.0,
                           "ch_keys": ["FL", "FR", "FC", "LFE"],
                           "channels": {"FL": {"bands": [PK]},
                                        "FR": {"bands": [PK]},
                                        "FC": {"bands": []},
                                        "LFE": {"bands": []}}})
    store.set_binding(NODE, pid)
    layers = ([], None)
    assert store.device_value(NODE, layers).count("filters") == 4
    store.pin_channel(NODE, "AUX0", "FL")
    store.pin_channel(NODE, "AUX1", "FR")
    store.reconcile_map(NODE, ["FL", "FR", "FC", "LFE"], ["AUX0", "AUX1"])
    g = store.device_value(NODE, layers)
    assert g.count("filters") == 2
    assert g.count("gain = -3") == 2


# ---- a hand's choice, kept apart from the resolver's answer ---------------

def test_the_resolver_s_answer_is_never_mistaken_for_a_choice(store):
    """The bug this file's second half exists for: reconciling once while no
    profile was loaded wrote a map of all None, and every later reconcile
    read those Nones as deliberate and kept them, so the node stayed
    uncorrected for good."""
    store.reconcile_map(NODE, [], ["FL", "FR"])          # nothing to map yet
    # nothing was decided, so nothing is kept -- which makes the bug
    # impossible rather than merely survivable: a later reconcile has
    # no stored Nones to read back as a hand's choice
    assert store.map_for(NODE) == {}
    assert store.reconcile_map(NODE, ["FL", "FR"], ["FL", "FR"]) == \
        {"FL": "FL", "FR": "FR"}


def test_a_pinned_none_is_deliberate_and_stays(store):
    store.reconcile_map(NODE, ["FL", "FR"], ["FL", "FR"])
    store.pin_channel(NODE, "FR", None)
    assert store.reconcile_map(NODE, ["FL", "FR"], ["FL", "FR"]) == \
        {"FL": "FL", "FR": None}


def test_a_pin_survives_a_reload(store):
    store.set_binding(NODE, "abc123")
    store.reconcile_map(NODE, ["FL", "FR"], ["AUX0", "AUX1", "AUX2"])
    store.pin_channel(NODE, "AUX2", "FL")
    s = P.ProfileStore()
    assert s.pins_for(NODE) == {"AUX2": "FL"}
    assert s.reconcile_map(NODE, ["FL", "FR"], ["AUX0", "AUX1", "AUX2"]) == \
        {"AUX0": None, "AUX1": None, "AUX2": "FL"}


def test_a_pin_whose_channel_is_gone_is_forgotten(store):
    store.pin_channel(NODE, "AUX9", "FR")
    store.reconcile_map(NODE, ["FL", "FR"], ["FL", "FR"])
    assert store.pins_for(NODE) == {}


def test_a_pin_outlives_a_profile_that_lacks_its_channel(store):
    """The routing is a fact about the CARD. A profile that has no
    channel of that name cannot use the pin, but it must not destroy
    it -- selecting No EQ, which has no channels at all, once wiped
    every routing choice on the card off the disk (field report)."""
    store.pin_channel(NODE, "AUX0", "SL")
    m = store.reconcile_map(NODE, ["FL", "FR"], ["AUX0", "AUX1"])
    assert m["AUX0"] is None
    assert store.pins_for(NODE) == {"AUX0": "SL"}
    m = store.reconcile_map(NODE, ["SL"], ["AUX0", "AUX1"])
    assert m["AUX0"] == "SL"                  # the profile is back


def test_no_eq_does_not_wipe_the_routing(store):
    """His sequence: AUX6 paired to FL by hand, then No EQ, then any
    profile again -- the pair has to still be there."""
    store.pin_channel(NODE, "AUX6", "FL")
    sink = ["AUX%d" % i for i in range(10)]
    store.reconcile_map(NODE, [], sink)                    # No EQ
    assert store.pins_for(NODE) == {"AUX6": "FL"}
    m = store.reconcile_map(NODE, ["FL", "FR"], sink)
    assert m["AUX6"] == "FL"


def test_unpinning_returns_the_channel_to_the_resolver(store):
    store.pin_channel(NODE, "FR", None)
    store.reconcile_map(NODE, ["FL", "FR"], ["FL", "FR"])
    store.unpin_channel(NODE, "FR")
    assert store.reconcile_map(NODE, ["FL", "FR"], ["FL", "FR"]) == \
        {"FL": "FL", "FR": "FR"}


def test_pins_are_written_beside_the_map(store, tmp_path):
    store.set_binding(NODE, "abc123")
    store.reconcile_map(NODE, ["FL", "FR"], ["FL", "FR"])
    store.pin_channel(NODE, "FR", None)
    rec = _written(tmp_path)[NODE]
    assert rec["map"] == {"FL": "FL", "FR": "FR"}
    assert rec["pinned"] == {"FR": None}


def test_named_outputs_spread_until_explicitly_cleared(store):
    sink = ["FL", "FR"]
    store.pin_channel(NODE, "FR", "FR")
    assert store.reconcile_map(NODE, ["FL"], sink) == {"FL": "FL", "FR": "FL"}
    store.pin_channel(NODE, "FL", None)
    store.pin_channel(NODE, "FR", "FL")
    assert store.reconcile_map(NODE, ["FL"], sink) == {"FL": None, "FR": "FL"}
    store.pin_channel(NODE, "FL", "FL")
    store.pin_channel(NODE, "FR", "FR")
    assert store.reconcile_map(NODE, ["FL"], sink) == {"FL": "FL", "FR": "FL"}


def test_login_rebuilds_old_aux_guesses_without_writing(store, tmp_path):
    pid = store.save_user({"name": "Single", "floor_hz": 80,
                           "ch_keys": ["FL"],
                           "channels": {"FL": {"bands": [PK], "balance": -1}}})
    store.set_binding(NODE, pid)
    store.set_map(NODE, {"AUX0": "FL", "AUX1": "FL", "AUX2": None})
    store.pin_channel(NODE, "AUX1", None)
    store.pin_channel(NODE, "AUX2", "FR")
    before = _written(tmp_path)
    login = P.ProfileStore()
    slots = [None, None, "FL"]
    assert login.slots_for(NODE) == slots
    taste = [dict(PK, type="LSC", freq=30, gain=9)]
    layers = (taste, None)
    wire = login.wire_state(layers)
    expected = login.device_value(NODE, layers, {NODE: (login.get(pid), slots)})
    assert wire[NODE] == expected
    assert expected.count("bq_highpass") == len(eq.FLOOR_QS)
    assert expected.count("gain = -3") == 1
    assert _written(tmp_path) == before
    login.pin_channel(NODE, "AUX2", None)
    assert login.wire_state(layers)[NODE] is None


def test_every_caller_asks_the_same_door_for_a_device_key():
    """The census this series needed and did not get the first time.

    The key moved and eight callers kept passing a NODE NAME, because
    the first sweep grepped for the variable it happened to be held in
    rather than for the functions that take a key. In the field that
    read as a bound profile vanishing the moment the output changed.
    """
    import re
    import pathlib
    src = pathlib.Path(__file__).resolve().parents[1] / "perdeviceeq"
    takers = ("binding_for", "set_binding", "pin_channel",
              "reconcile_map", "map_for", "slots_for", "plan_routing")
    bad = []
    for f in ("gui.py", "measure_window.py"):
        text = (src / f).read_text(encoding="utf-8")
        for m in re.finditer(
                r"\b(%s)\(\s*\n?\s*([^,\n)]+)" % "|".join(takers), text):
            arg = m.group(2).strip()
            if arg.startswith(("pw_backend.live_device_key",
                               "pw.live_device_key", "self._dev()",
                               "key", "self._dev")):
                continue
            bad.append("%s: %s(%s" % (f, m.group(1), arg))
    assert not bad, "a key-taker handed something else:\n" + "\n".join(bad)


def _store(tmp_path, monkeypatch):
    from perdeviceeq import profiles, config
    monkeypatch.setattr(config, "BINDINGS_FILE",
                        str(tmp_path / "bindings.json"), raising=False)
    monkeypatch.setattr(profiles, "BINDINGS_FILE",
                        str(tmp_path / "bindings.json"), raising=False)
    return profiles.ProfileStore()


def test_a_device_with_nothing_decided_gets_no_record(tmp_path,
                                                      monkeypatch):
    """Selecting an output used to mint a record holding only a
    derived map. Nobody reads a map for an unbound device -- the hook
    leaves such a node alone before it ever looks at one -- so it was
    residue, and with a device being a node AND a hole there is one
    per hole ever visited."""
    st = _store(tmp_path, monkeypatch)
    st.reconcile_map("headset#hf", [], ["MONO"])
    assert st.map_for("headset#hf") == {}


def test_a_pin_earns_the_record_on_its_own(tmp_path, monkeypatch):
    """A hand can unpair a channel with No EQ in front of it, and that
    is a decision, not residue."""
    st = _store(tmp_path, monkeypatch)
    st.pin_channel("card#out", "FR", None)
    st.reconcile_map("card#out", [], ["FL", "FR"])
    assert st.pins_for("card#out") == {"FR": None}
    assert st.map_for("card#out")


def test_unbinding_clears_the_record_it_had_earned(tmp_path,
                                                   monkeypatch):
    """The record follows the decision both ways."""
    st = _store(tmp_path, monkeypatch)
    st.set_binding("card#out", "abc123")
    st.reconcile_map("card#out", ["FL", "FR"], ["FL", "FR"])
    assert st.map_for("card#out")
    st.set_binding("card#out", None)
    st.reconcile_map("card#out", [], ["FL", "FR"])
    assert st.map_for("card#out") == {}


def test_the_map_is_kept_whichever_order_the_load_takes(tmp_path,
                                                        monkeypatch):
    """A profile load reconciles before it records the binding, and
    another path records it first. Both are the same act and must
    leave the same record -- the field caught one output with a
    profile and no map beside two with both."""
    st = _store(tmp_path, monkeypatch)
    # reconcile first, bind after
    st.reconcile_map("card#a", ["FL", "FR"], ["FL", "FR"])
    st.set_binding("card#a", "abc123")
    # bind first, reconcile after
    st.set_binding("card#b", "abc123")
    st.reconcile_map("card#b", ["FL", "FR"], ["FL", "FR"])
    assert st.map_for("card#a") == st.map_for("card#b")
    assert st.map_for("card#a") == {"FL": "FL", "FR": "FR"}


def test_an_unreadable_state_file_is_kept_not_erased(tmp_path, capsys):
    """A stray comma in bindings.json used to cost every binding on the
    machine, silently: the reader answered an unparsable file the way it
    answered a missing one, and the next save wrote nothing over it."""
    from perdeviceeq.config import read_state
    p = tmp_path / "bindings.json"
    p.write_text('{"a": {"map": {"FL": "FL",}}}', encoding="utf-8")
    assert read_state(str(p), {}) == {}
    assert not p.exists()                       # moved aside
    kept = tmp_path / "bindings.json.bad"
    assert kept.exists()
    assert "FL" in kept.read_text(encoding="utf-8")
    assert "not valid JSON" in capsys.readouterr().err


def test_a_missing_state_file_is_not_an_error(tmp_path, capsys):
    """Starting fresh is normal and says nothing."""
    from perdeviceeq.config import read_state
    assert read_state(str(tmp_path / "nope.json"), {}) == {}
    assert capsys.readouterr().err == ""
    assert not (tmp_path / "nope.json.bad").exists()


def test_a_good_state_file_is_read_and_left_alone(tmp_path):
    from perdeviceeq.config import read_state
    p = tmp_path / "prefs.json"
    p.write_text('{"k": 1}', encoding="utf-8")
    assert read_state(str(p), {}) == {"k": 1}
    assert p.exists()


def test_the_store_says_what_the_wire_should_hold(tmp_path, monkeypatch):
    """Pure data: a value for a device that has a correction, None for a
    device that follows the listener, and Bypass and the listener's
    record always. No publishing in the store."""
    from perdeviceeq import profiles
    from perdeviceeq.config import BYPASS_KEY, LISTENER_KEY, STRIP
    monkeypatch.setattr(profiles, "BINDINGS_FILE",
                        str(tmp_path / "b.json"), raising=False)
    st = profiles.ProfileStore()
    st.bindings = {"a": "p1", "b": profiles.CLEAN_ID, "c": None}
    monkeypatch.setattr(st, "device_value",
                        lambda node, listener=None, held=None:
                        "g" if node == "a" else None)
    monkeypatch.setattr(st, "listener_value",
                        lambda listener=None, held=None: "L")
    assert st.wire_state(([], None)) == {BYPASS_KEY: STRIP,
                                         LISTENER_KEY: "L", "a": "g",
                                         "b": None, "c": None}


def test_the_backend_counts_only_what_it_could_send():
    """`total` counts the entries with a value to send -- a device
    only told to follow the listener is not counted -- and `sent`
    counts writes the server took. Neither is evidence the hook
    applied anything."""
    from perdeviceeq.audio_backend import AudioBackend

    class B(AudioBackend):
        def __init__(self):
            super().__init__()
            self.pushed = []

        def _push_graph(self, device, value):
            self.pushed.append((device, value))
            return device != "b"          # one write refused

    # the rest of the abstract surface is not this court's business
    for name in ("_push_volume", "_push_stream_mutes", "_read_graph",
                 "_read_volume", "_read_mute", "_push_mute", "_pull",
                 "capture", "monitor_capture", "play"):
        setattr(B, name, lambda self, *a, **k: None)
    B.__abstractmethods__ = frozenset()

    b = B()
    assert b.publish_state({"a": "g", "b": "g", "c": None}) == (1, 2)
    assert ("c", None) in b.pushed        # the clear still went out


def test_routing_is_one_write_even_when_the_effective_map_is_unchanged(
        store, tmp_path, monkeypatch):
    pid = store.save_user({"name": "Single", "ch_keys": ["FL"],
                           "channels": {"FL": {"bands": [PK]}}})
    store.set_binding(NODE, pid)
    outputs = ["FL", "FR", "AUX5", "AUX6"]
    store.pin_channel(NODE, "FR", None)
    store.pin_channel(NODE, "AUX5", "FL")
    store.pin_channel(NODE, "AUX6", "FL")
    store.reconcile_map(NODE, ["FL"], outputs)
    before = _written(tmp_path)[NODE]
    writes = []
    save = store.save_bindings

    def record():
        save()
        writes.append(_written(tmp_path)[NODE])

    monkeypatch.setattr(store, "save_bindings", record)
    change = store.plan_routing(NODE, outputs, {"FL": "SL", "AUX5": "FR",
                                                "AUX6": "FR", "FR": None})
    assert change.before == {"AUX5": "FL", "AUX6": "FL"}
    assert not writes
    store.apply_routing(change, outputs, forward=True)
    after = dict(before, pinned={"FL": "SL", "FR": None, "AUX5": "FR", "AUX6": "FR"})
    assert writes == [after]
    store.apply_routing(change, outputs, forward=False)
    assert writes == [after, before]
    store.apply_routing(change, outputs, forward=True)
    assert writes == [after, before, after]


def test_routing_replay_keeps_unrelated_pins_and_current_output_order(store):
    outputs = ["FL", "FR", "AUX5", "AUX6"]
    store.pin_channel(NODE, "FL", None)
    change = store.plan_routing(NODE, outputs, {"FL": "FR", "AUX5": "SL"})
    store.apply_routing(change, outputs, forward=True)
    store.pin_channel(NODE, "AUX6", "FC")
    current = ["AUX6", "FR", "FL"]
    store.apply_routing(change, current, forward=False)
    assert P.ProfileStore().pins_for(NODE) == {"FL": None, "AUX6": "FC"}
    store.apply_routing(change, current, forward=True)
    disk = P.ProfileStore()
    assert disk.pins_for(NODE) == {"FL": "FR", "AUX6": "FC"}
    assert list(disk.map_for(NODE)) == current


def test_a_stale_or_unchanged_gesture_writes_nothing(store, tmp_path):
    for edits in ({}, {"FL": "FL"}, {"AUX5": None}, {"FL": "FR", "AUX9": None},
                  {"FL": "AUX5"}, {"FR": "SL", "FL": "unknown"}):
        assert store.plan_routing(NODE, ["FL", "FR", "AUX5"], edits) is None
    assert not store.pins_for(NODE)
    assert not (tmp_path / "bindings.json").exists()
