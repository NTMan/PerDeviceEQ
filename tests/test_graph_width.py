"""The published graph is as wide as the SINK, not as wide as the profile.

A profile keeps channels the sink does not have -- save_user never strips a
stored channel -- and param_eq silently refuses a config naming more
channels than the node carries, taking the whole chain with it. Two
pieces: resolve_slots answers which profile channel feeds each sink
channel, profile_graph builds exactly that. The taste and the preamp are
graphs of their own, one channel wide, which audioconvert runs on every
channel of the node.
"""
from perdeviceeq import eq


PK = {"type": "PK", "freq": 1000, "gain": -3.0, "q": 1.0, "enabled": True}
LSC = {"type": "LSC", "freq": 50, "gain": 6.0, "q": 1.0, "enabled": True}

SURROUND = ["FL", "FR", "FC", "LFE", "RL", "RR", "FLC", "FRC", "RC", "SL"]
AUX = ["AUX%d" % i for i in range(10)]


def _wide():
    """A stereo correction wearing the keys of two past sinks: ten surround
    names from a card that declared a fake map, ten AUX names from the same
    card before that. Only FL and FR carry bands."""
    keys = SURROUND + AUX
    chans = {k: {"bands": []} for k in keys}
    chans["FL"] = {"bands": [PK]}
    chans["FR"] = {"bands": [PK]}
    return {"preamp": -6.0, "floor_off": True,
            "ch_keys": keys, "channels": chans}


def _sets(graph):
    return graph.count("filters")


# ---- resolution -----------------------------------------------------------

def test_names_win_when_they_agree():
    assert eq.resolve_slots(["FL", "FR"], ["FL", "FR"]) == ["FL", "FR"]


def test_a_partial_agreement_is_still_an_agreement():
    """FL and FR are themselves wherever they appear; the rest get nothing
    rather than being handed a side they are not."""
    assert eq.resolve_slots(["FL", "FR"], SURROUND) == \
        ["FL", "FR"] + [None] * 8


def test_a_bus_number_does_not_select_a_speaker():
    assert eq.resolve_slots(["FL", "FR"], AUX) == [None] * len(AUX)
    assert eq.resolve_slots(SURROUND, ["AUX0", "AUX1"]) == [None, None]
    assert eq.resolve_slots(["AUX0", "AUX1"], AUX) == [None] * len(AUX)


def test_no_sink_no_slots():
    assert eq.resolve_slots(["FL", "FR"], []) == []


# ---- the graph ------------------------------------------------------------

def test_graph_follows_the_sink_not_the_profile():
    p = _wide()
    # what the profile holds, up to what one param_eq can carry
    assert _sets(eq.profile_graph(p)) == eq.PARAM_EQ_PORTS
    g = eq.profile_graph(p, slots=["FL", "FR"])
    assert _sets(g) == 2                             # what the sink can take
    assert "filters3" not in g


def test_only_assigned_outputs_get_the_floor():
    p = dict(_wide(), floor_off=False, floor_hz=40.0)
    slots = eq.playback_slots(["FL", "FR"], ["FL", "AUX0", "SL", "FR"],
                              {"FR": None})
    assert slots == ["FL", None, "SL", None]
    g = eq.correction_graph(p, slots)
    assert _sets(g) == 4
    assert g.count("bq_highpass") == 2 * len(eq.FLOOR_QS)
    assert g.count("gain = -3") == 1
    assert eq.correction_graph(p, [None, None]) is None


def test_auto_preamp_includes_taste_on_unassigned_outputs():
    p = {"floor_hz": 120, "ch_keys": ["FL"],
         "channels": {"FL": {"bands": [], "balance": -12}}}
    assert eq.auto_preamp_db(p, [LSC], ["FL"]) == 0
    assert eq.auto_preamp_db(p, [LSC], ["FL", None]) == eq.auto_preamp_db({}, [LSC])
    assert eq.auto_preamp_db(p, [LSC], ["FL", None]) > 0
    wide = ["FL"] * eq.PARAM_EQ_PORTS + [None]
    assert eq.auto_preamp_db(p, [LSC], wide) == eq.auto_preamp_db({}, [LSC])


def test_the_correction_survives_a_narrow_sink():
    """The regression that cost an evening: a twenty-key profile on a
    two-channel node published a graph param_eq would not build, so the
    node played dry and the taste layer vanished with the correction."""
    g = eq.correction_graph(_wide(), slots=["FL", "FR"])
    assert _sets(g) == 2
    assert g.count("gain = -3") == 2
    assert "bq_highshelf" not in g                   # the preamp is graph 2


def test_the_same_side_may_feed_several_routes():
    """A card that sums five stereo buses into one output wants the left
    correction on every left bus."""
    g = eq.profile_graph(_wide(), slots=["FL", "FR", "FL", "FR"])
    assert _sets(g) == 4
    assert g.count("gain = -3") == 4


def test_without_slots_nothing_changes():
    """Callers that do not know the sink keep the profile's own layout."""
    p = _wide()
    assert eq.profile_graph(p) == eq.profile_graph(p, slots=None)
    assert eq.profile_graph(p) == eq.profile_graph(p, slots=[])


# ---- one channel is one curve --------------------------------------------

def test_a_single_curve_reaches_only_assigned_outputs():
    assert eq.resolve_slots(["ALL"], ["FL", "FR"]) == ["ALL", "ALL"]
    assert eq.resolve_slots(["ALL"], AUX) == [None] * len(AUX)
    assert eq.resolve_slots(["FL"], ["FL", "FR", "AUX0", "AUX1"],
                            {"FL": None, "AUX1": "FR"}) == [None, "FL", None, "FL"]


def test_a_single_channel_spreads_even_over_its_own_name():
    """One channel is one curve and it goes everywhere. Measuring one
    ear and correcting both is the case this serves; letting the name
    win would feed FL and leave FR dry."""
    assert eq.resolve_slots(["FL"], ["FL", "FR"]) == ["FL", "FL"]


def test_two_channels_do_not_spread():
    """Two sides on a four-channel sink stay two: guessing which of the
    spare routes wants a copy is not the resolver's business."""
    assert eq.resolve_slots(["L", "R"], ["AUX0", "AUX1", "AUX2", "AUX3"]) \
        == [None, None, None, None]


def test_the_single_curve_reaches_every_chain():
    p = {"preamp": -6.0, "floor_off": True,
         "ch_keys": ["ALL"], "channels": {"ALL": {"bands": [PK]}}}
    g = eq.profile_graph(p, slots=eq.resolve_slots(["ALL"], ["FL", "FR"]))
    assert _sets(g) == 2
    assert g.count("gain = -3") == 2


# ---- the graph states its own width --------------------------------------
# param_eq declares PARAM_EQ_PORTS ports whatever the config names, and a
# graph naming no ports inherits that number. On a node narrower than that
# the surplus outputs are never written, and a MONO node averages them
# into its one channel: silence becomes full scale DC.

def test_one_curve_is_one_channel_wide():
    """The shared form names ONE port pair, so the filter graph runs a
    copy per channel instead of claiming eight."""
    g = eq.build_graph(0.0, [])
    assert 'inputs = [ "eq:In 1" ]' in g
    assert 'outputs = [ "eq:Out 1" ]' in g


def test_a_chain_per_channel_names_a_port_per_chain():
    g = eq.build_graph_channels([(0.0, []), (0.0, [])])
    assert 'inputs = [ "eq:In 1" "eq:In 2" ]' in g
    assert 'outputs = [ "eq:Out 1" "eq:Out 2" ]' in g
    assert _sets(g) == 2


def test_the_names_belong_to_the_graph_not_to_its_node():
    """The lists come after the nodes array closes."""
    g = eq.build_graph_channels([(0.0, [])])
    assert "} ] inputs = [" in g
    assert g.endswith('outputs = [ "eq:Out 1" ] }')


def test_a_published_graph_on_a_mono_sink_is_one_channel_wide():
    """The case this exists for, through the calls the publishers use:
    the correction at the sink's width, the taste and the preamp at
    one channel everywhere."""
    for g in (eq.correction_graph(_wide(), slots=["FL"]),
              eq.taste_graph([LSC]), eq.gain_graph(-6.0)):
        assert 'inputs = [ "eq:In 1" ]' in g
        assert 'outputs = [ "eq:Out 1" ]' in g
        assert '"eq:In 2"' not in g


def test_eight_chains_are_all_named():
    g = eq.build_graph_channels([(0.0, [])] * eq.PARAM_EQ_PORTS)
    assert '"eq:In %d"' % eq.PARAM_EQ_PORTS in g
    assert _sets(g) == eq.PARAM_EQ_PORTS


def test_a_ninth_chain_is_not_emitted():
    """param_eq clamps the number in filtersN to 1..8: filters9 would be
    parsed into the eighth bank, on top of filters8."""
    sets = [(0.0, [eq.Band.from_dict(PK)])] * (eq.PARAM_EQ_PORTS + 2)
    g = eq.build_graph_channels(sets)
    assert _sets(g) == eq.PARAM_EQ_PORTS
    assert "filters9" not in g
    assert '"eq:In 9"' not in g
