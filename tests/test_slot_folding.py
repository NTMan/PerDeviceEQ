"""The device map and the profile target vocabulary."""
from perdeviceeq import eq


PK = {"type": "PK", "freq": 1000, "gain": -3.0, "q": 1.0, "enabled": True}


def test_an_unpaired_channel_plays_dry(tmp_path, monkeypatch):
    """An unassigned output carries no device filters."""
    from perdeviceeq import profiles as P
    monkeypatch.setattr(P, "BINDINGS_FILE", str(tmp_path / "b.json"))
    monkeypatch.setattr(P, "USER_PROFILES_DIR", str(tmp_path / "p"))
    monkeypatch.setattr(P, "CONFIG_DIR", str(tmp_path))
    st = P.ProfileStore()
    st.maps = {"n": {"AUX0": "FL", "AUX3": None}}
    assert st.slots_for("n") == ["FL", None]
    body = {"preamp": 0.0, "floor_off": True, "ch_keys": ["FL"],
            "channels": {"FL": {"bands": [PK]}}}
    g = eq.profile_graph(body, slots=st.slots_for("n"))
    # the empty channel carries a transparent filter, so the GAIN is
    # what tells the real band from the placeholder
    assert g.count("gain = -3") == 1


def test_a_deleted_pair_is_pinned_and_survives_a_reconcile(tmp_path,
                                                           monkeypatch):
    """A None the resolver produced and a None a hand chose look the
    same in the map, so the choice is kept apart as a PIN -- otherwise
    the next reconcile hands the pair straight back."""
    from perdeviceeq import profiles as P
    monkeypatch.setattr(P, "BINDINGS_FILE", str(tmp_path / "b.json"))
    monkeypatch.setattr(P, "USER_PROFILES_DIR", str(tmp_path / "p"))
    monkeypatch.setattr(P, "CONFIG_DIR", str(tmp_path))
    st = P.ProfileStore()
    sink = ["FL", "FR", "FC", "LFE"]
    assert set(st.reconcile_map("n", ["FL"], sink).values()) == {"FL"}
    st.pin_channel("n", "FC", None)
    m = st.reconcile_map("n", ["FL"], sink)
    assert m["FC"] is None and m["FR"] == "FL"
    assert list(m.values()) == ["FL", "FL", None, "FL"]
    # Reassigning one position leaves all the other speakers in place.
    st.pin_channel("n", "FC", "FL")
    assert set(st.reconcile_map("n", ["FL"], sink).values()) == {"FL"}


def test_the_first_band_under_no_eq_spreads(tmp_path, monkeypatch):
    from perdeviceeq import profiles as P
    monkeypatch.setattr(P, "CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(P, "BINDINGS_FILE", str(tmp_path / "b.json"))
    monkeypatch.setattr(P, "USER_PROFILES_DIR", str(tmp_path / "p"))
    (tmp_path / "p").mkdir()
    st = P.ProfileStore()
    node = "m62.direct"
    sink = ["FL", "FR", "FC", "LFE", "RL", "RR", "FLC", "FRC", "RC", "SL"]

    assert set(st.reconcile_map(node, [], sink).values()) == {None}

    pid = st.save_user({"name": "Custom EQ", "preamp": 0.0,
                        "ch_keys": ["FL"],
                        "channels": {"FL": {"bands": [PK]}}})
    p = st.get(pid)
    cmap = st.reconcile_map(node, list(p["ch_keys"]), sink)
    assert set(cmap.values()) == {"FL"}

    slots = [(cmap.get(k) or k) for k in sink]
    g = eq.profile_graph(dict(p, floor_off=True), slots=slots)
    # every assigned output gets the curve, up to what one param_eq can carry
    assert g.count("gain = -3") == min(len(sink), eq.PARAM_EQ_PORTS)


def test_only_the_assigned_bus_gets_the_curve(tmp_path, monkeypatch):
    from perdeviceeq import profiles as P
    monkeypatch.setattr(P, "BINDINGS_FILE", str(tmp_path / "b.json"))
    monkeypatch.setattr(P, "USER_PROFILES_DIR", str(tmp_path / "p"))
    monkeypatch.setattr(P, "CONFIG_DIR", str(tmp_path))
    st = P.ProfileStore()
    sink = ["AUX0", "AUX1", "AUX2"]
    assert set(st.reconcile_map("n", ["FL"], sink).values()) == {None}
    st.pin_channel("n", "AUX2", "FL")
    m = st.reconcile_map("n", ["FL"], sink)
    assert m == {"AUX0": None, "AUX1": None, "AUX2": "FL"}


def test_the_target_vocabulary_leads_with_the_stereo_pair():
    """A target is the normalisation of a physical channel, so the list
    is the standard enumeration -- and the two channels an earphone has
    come first, because that is what nearly every profile needs."""
    assert eq.TARGETS[:2] == ["FL", "FR"]
    assert len(set(eq.TARGETS)) == len(eq.TARGETS)
    for name in ("FC", "LFE", "RL", "RR", "SL", "SR", "FLC", "FRC"):
        assert name in eq.TARGETS
    # no sink ever calls a channel this, and no target is a bus number
    assert not any(t.startswith("AUX") for t in eq.TARGETS)


def test_a_one_channel_sink_can_be_pointed_at_another_target():
    assert eq.resolve_slots(["FL", "FR"], ["MONO"]) == [None]
    assert eq.resolve_slots(["FL", "FR"], ["MONO"], {"MONO": "FR"}) == ["FR"]
