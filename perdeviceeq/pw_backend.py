"""PipeWireBackend: the heir of AudioBackend that speaks PipeWire.

Every verb delegates to the battle-tested functions in py
where one exists; what did not exist there yet (stream mute, sink
volume) landed there as this heir's permanent verbs. Reading the
graph dump is this class's native tongue: the foreign-stream reader
lives here, and the session's private copies retire when the weaving
step routes the program through the backend.

One instance per process: use backend().
"""

# ---- engine room (formerly py) ----
# Runtime bridge to PipeWire and, through the 'per-device-eq' metadata object,
# to the WirePlumber Lua hook.
#
# The app never talks to Lua directly: it writes a device's inline graph string
# into the metadata (`metadata_set`) and the hook -- subscribed to that object --
# applies it to the live node and re-applies on every reconnect. Reading state
# (sinks, channels, params, default) is done by shelling out to pw-dump /
# pw-metadata. No GTK here; only stdlib + the PipeWire CLI tools.

def _run(cmd, timeout=2.0):
    """Run a helper. A hung pw-* child is the classic way to freeze the GUI, so
    every call is bounded by a timeout; on timeout/failure we kill the child and
    return a sentinel CompletedProcess instead of blocking forever."""
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", "timeout")
    except Exception as e:
        return subprocess.CompletedProcess(cmd, 1, "", str(e))


def pw_dump():
    """Compatibility view for graph parsers. Measurement fails closed."""
    try:
        return snapshot().dump
    except SnapshotError:
        return []


def default_sink_name():
    return _reader.submit(_read_default).result()


def _read_default():
    try:
        out = _run(["pw-metadata", "-n", "default", "0", "default.audio.sink"]).stdout
        m = re.search(r"value:'?(\{.*?\})'?", out)
        if m:
            return json.loads(m.group(1)).get("name")
    except Exception:
        pass
    return None


def default_sink_from_dump(dump):
    """Default sink name from the 'default' Metadata object in a pw dump,
    or None -- lets one dump yield the default without a pw-metadata call."""
    for o in dump:
        if o.get("type") != "PipeWire:Interface:Metadata":
            continue
        props = o.get("props") or (o.get("info") or {}).get("props") or {}
        if props.get("metadata.name") != "default":
            continue
        for e in (o.get("metadata") or []):
            if e.get("key") == "default.audio.sink":
                v = e.get("value")
                if isinstance(v, dict):
                    return v.get("name")
                if isinstance(v, str):
                    try:
                        return json.loads(v).get("name")
                    except Exception:
                        pass
    return None


def list_sinks(dump=None, default=None):
    dump = dump if dump is not None else pw_dump()
    if default is None:
        default = default_sink_name()
    _cards = card_names(dump)
    sinks = []
    for o in dump:
        if o.get("type") != "PipeWire:Interface:Node":
            continue
        p = (o.get("info") or {}).get("props") or {}
        if p.get("media.class") == "Audio/Sink":
            name = p.get("node.name")
            if not name:
                continue
            _routes = card_output_ports(name, dump)
            final = is_final_node(p)
            sinks.append({"id": o["id"], "name": name,
                          "desc": p.get("node.description") or name,
                          "card": p.get("device.id"),
                          "card_desc": _cards.get(p.get("device.id")),
                          "port": own_port(_routes),
                          # the sound leaves PipeWire here: only such
                          # a node is offered, corrected and bound; the
                          # default is shown whatever it is
                          # (is_final_node, gui _sync_device_state)
                          "final": final,
                          "offerable": final and node_offerable(_routes),
                          "prio": p.get("priority.session") or 0,
                          "routes": _routes,
                          # the channel list rides along: the dump is
                          # already in hand here, and a window that
                          # asks for it separately pays a pw-dump
                          # SUBPROCESS on the main loop every time
                          "channels": _node_channels(name, dump),
                          # and the node's own volume, for the same
                          # reason: a window that wants to know where
                          # the knob stands would otherwise pay a
                          # pw-dump per ask, and the loss a rig shows
                          # on the graph has to follow that knob
                          "gain": gain_of_node(o),
                          "default": name == default})
    sinks.sort(key=lambda s: -(s["prio"] or 0))
    return sinks


def _door_desc(route):
    """A door reads the way the desktop reads: PORT then CARD, and
    nothing else.

    It used to say "(switches the card)", which explained OUR
    machinery rather than the choice. From where a person sits,
    picking a port behind another profile and picking a port that
    happens to have a live node are the same act -- choose another
    output -- and only PipeWire knows the difference. No desktop
    mentions it, and neither do we now.

    The card is still named, because several cards have a port called
    Speakers and a row that says only "Speakers" is a coin toss."""
    port = door_port(route)
    card = route.get("card")
    return "%s - %s" % (port, card) if card else port


def own_port(routes):
    """The port THIS node speaks for, by description, or None.

    THE ACTIVE ONE AMONG ITS OWN, in that order, and both halves are
    a real card.

    `mine` alone is not enough: a Bluetooth headset has one sink node
    and TWO output holes under it, Headphones and Handsfree, and both
    belong to that node. Answering with the first left a header
    reading "Headphones" while the headset was plainly in Handsfree.

    `active` alone is not enough either: a CM106 exposes its
    Microphone and its Line Input as two nodes over one capture
    device, so only one of them is ever the active route while both
    are somebody's own. Asked which port it is, the idle one answered
    "none" and fell back to naming its profile.

    So: the active one among this node's own, then any of its own,
    then the active one for a card that marks no port as anyone's.
    """
    mine = [r for r in (routes or []) if r.get("mine")]
    return (next((r["description"] for r in mine if r.get("active")), None)
            or next((r["description"] for r in mine), None)
            or active_port(routes))


def is_network_node(props):
    return props.get("node.network") in (True, "true", "1")


def is_final_node(props):
    """Whether the sound leaves PipeWire at this node: a card behind it
    (device.id), or a network (node.network -- AirPlay, a pulse tunnel,
    roc). Only such a node is a device this program corrects.

    Every other sink passes the sound on or keeps it. A loopback, a
    filter-chain and a combine-stream mark their nodes node.link-group,
    internally linked onward; a null sink is a dead end heard through
    its monitor if at all. A correction bound to one of those plays on
    top of the one at the device it feeds, the taste with it: twice.
    node.virtual decides nothing, the network sinks set it too.

    Not every node the sound leaves at says so: rtp-sink, vban-send and
    a JACK tunnel set no node.network unless told to, and an ALSA node
    declared by hand in pipewire.conf has no device.id. Such a node is
    not offered.

    The hook asks the same question of the same properties
    (wireplumber/90-per-device-eq.lua, is_final), and both read the
    flag as PipeWire does (spa_atob: "true" or "1"); pw-dump prints it
    as a JSON true or 1, and 1 == True."""
    return props.get("device.id") is not None or is_network_node(props)


def node_to_open(sinks):
    """The node a window opens on: the default sink, whatever it is,
    or None when there is none.

    The header with the pin pressed says where the sound goes, so it
    names the default even when that is no device -- the window then
    has nothing to correct and says so (gui, _sync_device_state). Any
    other node would be a guess, and with the pin pressed a wrong
    one: a null sink as the default once opened the window on the
    first final sink by priority, an output the desktop did not even
    list."""
    return next((s["name"] for s in sinks or [] if s.get("default")),
                None)


def node_offerable(routes):
    """Whether a live node is worth offering at all.

    The rule the doors have always used, applied to the other kind of
    row: a port with no jack behind it is not an offer. A card can
    publish a node for a socket with nothing in it -- the CM106's
    Microphone sits there with available=no while its Line Input is
    the one in use -- and the desktop does not list it. Neither
    should we.

    Only the node's OWN ports are asked, and a node with none of its
    own passes (a Bluetooth card claims none, a network sink has no
    card at all): no evidence is not evidence against. For a sink,
    whether the node is a device at all is the other half of the
    listing's answer (is_final_node).
    """
    mine = [r for r in (routes or []) if r.get("mine")]
    return not mine or any(r.get("available", True) for r in mine)


def active_port(routes):
    """The description of the port a live node is listening on or
    playing through, or None when its card has no ports.

    The same string a desktop prints beside the card ("Microphone",
    "Line In", "Digital Input (S/PDIF)"), and the same one a door
    carries -- so a chooser that already shows the card can show this
    half for a live node exactly as it does for a door. A node's own
    description names the card and its PROFILE ("Analog Stereo"),
    which is a different fact and the wrong one for that row.
    """
    return next((r["description"] for r in (routes or [])
                 if r.get("active")), None)


ENTRY_SEP = "#"


def port_key(node, port):
    """A device key: the node and the hole in use, spelled once.

    Every writer of an identity goes through here -- the device door,
    the input list, the hook's own copy of the rule -- because two
    spellings of one idea are two identities, and the second one is
    always found by a window looking for the first.
    """
    if not node or not port:
        return node
    return "%s%s%s" % (node, ENTRY_SEP, port)


# The last key each node answered to with a port.
_LAST_KEY = {}


def key_from_routes(node, routes):
    """device_key's rule, for a caller that already holds the routes.

    The window reads a fresh listing every three seconds and each sink
    in it carries its ports, so asking the server again -- a subprocess
    on the main loop -- would be paying twice for one fact. Same rule,
    one place: whoever has the routes gets the same string as whoever
    has to go and fetch them.

    A NODE THAT SHOWS NO PORT RIGHT NOW IS THE DEVICE IT WAS LAST SEEN
    AS. No port meant the bare name, and the bare name is also what a
    node with no card is keyed by -- so a headset that was gone for the
    seconds WirePlumber took to restart became another device: the
    window loaded Default for it and published under a key no node
    answers to. Only a node never seen with a port keys as its bare name.
    """
    if not node:
        return node
    port = next((r.get("name") for r in (routes or [])
                 if r.get("active")), None)
    if port is None:
        return _LAST_KEY.get(node, node)
    key = port_key(node, port)
    _LAST_KEY[node] = key
    return key


def live_device_key(node):
    """The device key for a sink, off the heartbeat's own listing.

    THE ONE DOOR every window uses, outputs and inputs alike: a
    microphone jack and a headphone jack are the same kind of fact,
    and a rig measured through Line In is not the one measured
    through the Microphone socket beside it. Both windows hold the same
    observed listing -- it is one poll feeding all of them -- and each
    sink in it carries its ports already, so going to the server for
    a fact the program is already holding would be a subprocess on the
    main loop. Having ONE function for it is the point: the first cut
    of this let each window reach for the node name where it happened
    to have one, and a bound profile stopped being found the moment
    the output was changed.
    """
    b = backend()
    for listing in (getattr(b, "sinks", None) or [],
                    getattr(b, "sources", None) or []):
        s = next((s for s in listing if s.get("name") == node), None)
        if s is not None:
            return key_from_routes(node, s.get("routes"))
    return key_from_routes(node, None)


def device_key(node, direction="Output", dump=None):
    """WHAT THIS PROGRAM CALLS ONE DEVICE: a node and the hole in use.

    A node name alone is not an identity. A Bluetooth headset answers
    to one name in Headphones and in Handsfree, a CM106 answers to one
    name on its microphone jack and its line jack, and a card with
    several outputs answers to one name on all of them -- so a setting
    stored under the name is applied to holes a hand never chose it
    for. The desktop has never had this problem because it lists the
    HOLE: "Handsfree - JBL Tour Pro 3" is a port and a device, and its
    Configuration row is a separate fact underneath.

    The key carries the port's own NAME (`headset-hf-output`), not its
    description. Descriptions are translated and rewritten; names are
    what the card calls its own wiring.

    A node with no card behind it -- a network sink, a virtual
    source -- keys as its bare name. It has no holes to choose
    between, so a suffix would say nothing and would have to be
    migrated the day one appeared.

    `direction` is "Output" for a sink and "Input" for a source, since
    a card's routes are listed per direction and a node lives in one.
    """
    return key_from_routes(node, _card_ports(node, direction, dump))


def door_port(route):
    """The port's own name, without the card after it.

    It exists so nothing has to take `_door_desc`'s string apart
    again: a chooser that already shows the card (a menu grouped by
    it) wants this half, and taking the joined form apart by looking
    for " - " would eventually eat a port genuinely called
    "Line - Rear panel".
    """
    return route.get("description") or route.get("name") or "?"


def _offerable(route):
    """A port with no jack behind it is not an offer.

    PipeWire marks a route `available: no` when nothing is plugged in,
    and a graphics card enumerates one output per connector -- with a
    single television that is one available port and three that lead
    nowhere. The desktop filters on this; not filtering is how the
    list grew four HDMI entries. `unknown` counts as available, which
    is what most sound cards report."""
    return route.get("available", True)


def list_playback_entries_from(sinks):
    """The sinks, plus a DOOR for every output port the loaded profile
    does not carry.

    The same answer the input list already gives, from the other side:
    a card's other outputs are real and the desktop offers them, so
    the app must too. Leaving them out meant going to the desktop's
    own settings to come back to a profile -- for the M62, the whole
    Direct output vanished from the list the moment its Default
    profile was loaded."""
    out, doors, seen = [], [], set()
    for s in sinks or []:
        e = dict(s)
        e["node"] = s["name"]
        # A LIVE ROW WEARS ITS HOLE TOO, so the list reads the one way
        # all through: "Headphones - JBL Tour Pro 3" beside "Handsfree
        # - JBL Tour Pro 3", which is what the desktop shows and what
        # this program now keys on. Until here a live sink wore its
        # NODE's description while the doors beside it wore their
        # port's, so one card answered in two vocabularies and the
        # header said only "JBL Tour Pro 3" -- true of two devices at
        # once. A node with no card keeps its own description: it has
        # no hole to name.
        if s.get("port") and s.get("card_desc"):
            e["desc"] = "%s - %s" % (s["port"], s["card_desc"])
        out.append(e)
        for r in (s.get("routes") or []):
            if r.get("reachable", True) or not _offerable(r):
                continue
            ident = (r.get("device_id"), r.get("index"))
            if ident in seen:
                continue
            seen.add(ident)
            d = dict(s)
            d["name"] = card_entry_key(r["device_id"], r["index"])
            d["node"] = None
            d["route"] = r
            d["default"] = False
            d["prio"] = -1
            d["desc"] = _door_desc(r)
            d["port"] = door_port(r)
            doors.append(d)
    return out + doors

def card_names(dump):
    """{device id: its description} for every card in the dump.

    The picker groups by the CARD a node belongs to, and the card is
    `device.id` on the node -- never a prefix of the description. The
    M62's nodes happen to be described "M62 IN 1", "M62 AUX" and so
    on, which makes grouping by the first word look right and fail on
    the first card whose description does not repeat its own name.
    """
    out = {}
    for o in dump or []:
        if o.get("type") != "PipeWire:Interface:Device":
            continue
        p = (o.get("info") or {}).get("props") or {}
        desc = p.get("device.description") or p.get("device.nick")
        if desc:
            out[o.get("id")] = desc
    return out


def list_sources(dump=None):
    """Audio/Source nodes (measurement mics live here): id, name, desc,
    priority.session, sorted by priority. No 'default' flag on purpose --
    the system default source is the comms/webcam mic, never the
    measurement rig, so the measure window pre-selects the last-used
    source (per-sink recall) instead of the default."""
    dump = dump if dump is not None else pw_dump()
    _cards = card_names(dump)
    sources = []
    for o in dump:
        if o.get("type") != "PipeWire:Interface:Node":
            continue
        p = (o.get("info") or {}).get("props") or {}
        if p.get("media.class") == "Audio/Source":
            name = p.get("node.name")
            if not name:
                continue
            routes = card_input_ports(name, dump)
            sources.append({"id": o["id"], "name": name,
                            "desc": p.get("node.description") or name,
                            "card": p.get("device.id"),
                            "card_desc": _cards.get(p.get("device.id")),
                            "port": own_port(routes),
                            "offerable": node_offerable(routes),
                            "prio": p.get("priority.session") or 0,
                            "routes": routes,
                            # as on the sink side: the dump is in hand
                            # here, and a window that asks separately
                            # pays a subprocess on the main loop
                            "channels": _node_channels(name, dump),
                            "gain": gain_of_node(o),
                            # and the columns APART, because a capture
                            # column is a wire with its own gain: the
                            # folded reading is true of neither channel
                            # the moment they differ
                            "gains": _column_gains(o, routes)})
    sources.sort(key=lambda s: -(s["prio"] or 0))
    return sources

def card_output_ports(node_name, dump=None):
    """The output half of card_input_ports: every output port of the
    card behind a node, with the same `reachable` and `profiles`."""
    return _card_ports(node_name, "Output", dump)


def _spa_info(info):
    """A route's `info` is a flat SPA array: a count, then key, value,
    key, value. PipeWire publishes route.hw-volume and route.hw-mute
    there, and pactl's HW_VOLUME_CTRL flag is that same bit under
    another name."""
    if not isinstance(info, (list, tuple)) or len(info) < 3:
        return {}
    body = list(info[1:])
    return {str(k): str(v) for k, v in zip(body[0::2], body[1::2])}


def _card_ports(node_name, want, dump=None):
    """EVERY port of the card behind a node in one direction, not just
    the ones the loaded profile exposes.

    GNOME lists a card's Microphone, Line In and S/PDIF as separate
    entries in its input list. PipeWire has ONE node for the card's
    analog input and calls the choice a ROUTE on the device behind
    it. Our picker lists nodes, so that choice was invisible: the
    app could be listening to the microphone jack while the cable
    sat in line in, and nothing in the window could say so or move
    it.

    A port the loaded profile cannot reach is still real: the M62
    keeps Mic 1, Mic 2 and Aux stereo in behind its Default profile
    while Direct is loaded, and refusing to name them is how this
    app came to offer fewer inputs than the desktop does. Each entry
    carries `reachable` -- whether choosing it costs a profile
    change -- and `profiles`, the profiles that carry it. The caller
    decides what that costs, because switching profile replaces the
    card's OUTPUTS too.

    Returns {index, device_id, card_device, name, description,
    available, profiles, reachable, active}, or an empty list when
    there is no card behind the node, which is the honest answer for
    a virtual node: it has no ports to choose from."""
    dump = dump if dump is not None else pw_dump()
    props = None
    for o in dump:
        if o.get("type") != "PipeWire:Interface:Node":
            continue
        p = (o.get("info") or {}).get("props") or {}
        if p.get("node.name") == node_name:
            props = p
            break
    if props is None:
        return []
    dev_id = props.get("device.id")
    card_dev = props.get("card.profile.device")
    if dev_id is None or card_dev is None:
        return []
    device = None
    for o in dump:
        if (o.get("type") == "PipeWire:Interface:Device"
                and o.get("id") == dev_id):
            device = o
            break
    if device is None:
        return []
    params = (device.get("info") or {}).get("params") or {}
    # the card's ACTIVE routes include the output one, and route
    # indices are not guaranteed to be unique across directions:
    # matching on the index alone let an active OUTPUT route crown
    # an input port that merely shared its number, and the app then
    # believed the sweep came in through a jack with nothing in it
    active = [r for r in (params.get("Route") or [])
              if r.get("device") == card_dev
              and r.get("direction") == want]
    cur_profile = (params.get("Profile") or [{}])[0].get("index")
    card_desc = ((device.get("info") or {}).get("props") or {}).get(
        "device.description") or ""
    out = []
    for r in params.get("EnumRoute") or []:
        if r.get("direction") != want:
            continue
        devs = list(r.get("devices") or [])
        profs = list(r.get("profiles") or [])
        idx = r.get("index")
        out.append({
            "index": idx,
            "device_id": dev_id,
            "card_device": devs[0] if devs else card_dev,
            "name": r.get("name"),
            "description": r.get("description") or r.get("name"),
            "available": r.get("available") != "no",
            "profiles": profs,
            "card": card_desc,
            # MINE: this node's own device carries it, so the node can
            # be switched to it. REACHABLE: the loaded profile carries
            # it at all, on this node or a sibling. The two are not the
            # same question, and treating them as one is what put a
            # door beside every live sibling -- five outputs of one
            # profile each offering to "switch the card" to the other
            # four. Without a profile list to go by, the node's own
            # device is the only honest answer.
            "mine": card_dev in devs,
            "reachable": (cur_profile in profs if profs
                          else card_dev in devs),
            "active": (card_dev in devs
                       and any(a.get("index") == idx for a in active))})
        # volumeBase and the hw-volume bit are published only for the
        # ACTIVE route, so they can be attached to that one and to no
        # other. Unknown is the honest answer for the rest, and it is
        # what None says here.
        cur = next((a for a in active if a.get("index") == idx), None)
        out[-1]["hw_volume"] = None
        out[-1]["volume_base"] = None
        out[-1]["channel_volumes"] = None
        if cur is not None:
            flag = _spa_info(cur.get("info")).get("route.hw-volume")
            if flag is not None:
                out[-1]["hw_volume"] = (flag == "true")
            base = (cur.get("props") or {}).get("volumeBase")
            if base is not None:
                out[-1]["volume_base"] = float(base)
            # the LINEAR per-channel volumes: a Route takes the whole
            # list, so a caller setting one column has to hand back
            # the others, and this is where it reads them
            cv = (cur.get("props") or {}).get("channelVolumes")
            if cv:
                out[-1]["channel_volumes"] = [float(v) for v in cv]
    return out


def card_input_ports(node_name, dump=None):
    """Every INPUT port of the card behind a node."""
    return _card_ports(node_name, "Input", dump)


def input_routes(node_name, dump=None):
    """The input ports THIS node can be switched between without
    touching the card's profile -- the list the picker has always
    built its rows from."""
    return [r for r in card_input_ports(node_name, dump)
            if r.get("mine", r["reachable"])]


def _profile_devices(classes):
    """The card devices a profile's classes name, by media class.

    pw-dump writes them as a count followed by entries shaped
    ['Audio/Source', n, 'card.profile.devices', [7, 8, 9]] -- walked
    rather than indexed, since the count sits in front and a future
    key could sit between."""
    out = {}
    for item in (classes or []):
        if not isinstance(item, list) or not item:
            continue
        cls = item[0]
        if not isinstance(cls, str):
            continue
        for i, k in enumerate(item):
            if k == "card.profile.devices" and i + 1 < len(item):
                v = item[i + 1]
                if isinstance(v, list):
                    out.setdefault(cls, []).extend(v)
    return out


def card_profiles(node_name, dump=None):
    """The profiles the card behind a node can be switched between:
    {index, description, active, sources, sinks} where sources and
    sinks are the card devices that profile provides. Empty when
    there is no card behind the node."""
    dump = dump if dump is not None else pw_dump()
    dev_id = None
    for o in dump:
        if o.get("type") != "PipeWire:Interface:Node":
            continue
        p = (o.get("info") or {}).get("props") or {}
        if p.get("node.name") == node_name:
            dev_id = p.get("device.id")
            break
    if dev_id is None:
        return []
    for o in dump:
        if (o.get("type") != "PipeWire:Interface:Device"
                or o.get("id") != dev_id):
            continue
        params = (o.get("info") or {}).get("params") or {}
        cur = (params.get("Profile") or [{}])[0].get("index")
        out = []
        for pr in params.get("EnumProfile") or []:
            devs = _profile_devices(pr.get("classes"))
            out.append({"index": pr.get("index"),
                        "device_id": dev_id,
                        "description": (pr.get("description")
                                        or pr.get("name")),
                        "active": pr.get("index") == cur,
                        "sources": devs.get("Audio/Source") or [],
                        "sinks": devs.get("Audio/Sink") or []})
        return out
    return []


def find_port_entry(entries, want):
    """The LIVE row that carries a port, or None while none does.

    `want` is (device id, card device) -- what a switch was asked for.
    After the card moves, the port arrives on a node with a row of its
    own, and this is how the window finds it without knowing the name
    that node will be given."""
    if not want:
        return None
    dev, card_dev = want
    for e in entries or []:
        if not e.get("node"):
            continue
        rs = list(e.get("routes") or [])
        one = e.get("route")
        if one:
            rs.append(one)
        for r in rs:
            if (r.get("device_id") == dev
                    and r.get("card_device") == card_dev
                    and r.get("mine", True)):
                return e
    return None


def switch_to_port(key, entries):
    """Put the card on a profile that carries the port a row names.

    Returns (device id, card device) so the caller can watch for the
    port arriving, or None when the key is not a door or nothing
    carries it. The caller vetoes its pick either way: the row it
    chose is about to stop existing."""
    dev, idx = card_entry_target(key)
    if dev is None:
        return None
    port = next((r for e in (entries or [])
                 for r in (list(e.get("routes") or [])
                           + ([e["route"]] if e.get("route") else []))
                 if r.get("device_id") == dev
                 and r.get("index") == idx), None)
    prof = (port or {}).get("profiles") or []
    if not prof:
        return None
    target = prof[0]

    def work():
        try:
            set_card_profile(dev, target)
        except Exception as e:
            from . import debug
            debug.log("card profile: %s" % e)

    in_thread(work)
    return dev, port.get("card_device")


def set_card_profile(device_id, index):
    """Switch the card to another profile, kept the way GNOME keeps
    it. This REPLACES the card's nodes -- inputs and outputs both --
    so a caller measuring on one of them has to be told first."""
    r = _run(["pw-cli", "set-param", str(device_id), "Profile",
              "{ index: %d, save: true }" % int(index)])
    if r.returncode != 0:
        raise RuntimeError("pw-cli set-param Profile failed: %s"
                           % ((r.stderr or r.stdout) or "").strip())


def entry_key(node, route=None):
    """The identity of a capture ENTRY: a node, or a node on one of
    its card ports. GNOME lists ports as separate inputs and so do
    we now, which means the port stops being a hidden setting and
    becomes part of WHICH RIG this is -- and that is the truth:
    the microphone jack and the line jack of one card are different
    preamps, different gain and different noise, so they deserve
    their own calibration rather than sharing one.

    The port is named, not numbered. It was numbered here first --
    this list had its own spelling before a device key had one -- and
    an index moves with the card's profile while a name does not, so
    the name is the identity and the number is where it happens to
    sit today."""
    if not route:
        return node
    return port_key(node, route.get("name"))


CARD_ENTRY = "card:"


def card_entry_key(device_id, index):
    """The identity of a port that has no node yet: the CARD and the
    port, since the node it will speak for does not exist until the
    card is switched to the profile that carries it."""
    return "%s%d%s%d" % (CARD_ENTRY, int(device_id), ENTRY_SEP,
                         int(index))


def is_card_entry(key):
    return str(key or "").startswith(CARD_ENTRY)


def card_entry_target(key):
    """(device id, route index) from such a key, (None, None) from
    anything else.

    A door keeps NUMBERS on both sides: it stands for a port whose
    node does not exist yet, so there is no node to name and the
    index is all there is. It reads its own shape rather than the
    entry splitter's, which now answers with a port NAME."""
    head, sep, idx = str(key or "").rpartition(ENTRY_SEP)
    if not sep or not is_card_entry(head):
        return None, None
    try:
        return int(head[len(CARD_ENTRY):]), int(idx)
    except ValueError:
        return None, None


def split_entry(key):
    """(node, port name or None) from an entry key. The graph gets
    the NODE; everything else keeps the identity.

    The last separator decides, and whatever follows it is the port.
    The tail used to have to be a NUMBER, which quietly made this the
    splitter for one of the two spellings: a key written by the
    device door came back whole, the window looked for a live node
    under a name no node carries, and the field read that as the
    measurement microphone being gone while it sat plugged in. Node
    names do not carry the separator, so there is nothing left for
    the old guard to protect."""
    if not key:
        return key, None
    node, sep, port = str(key).rpartition(ENTRY_SEP)
    if not sep or not port or not node:
        return key, None
    return node, port


def entry_node(key):
    return split_entry(key)[0]


def list_capture_entries_from(sources):
    """The same expansion over a source list already pulled by the
    heartbeat -- the window never runs a dump of its own."""
    out, doors, seen = [], [], set()
    for s in sources or []:
        routes = [r for r in (s.get("routes") or [])
                  if r.get("mine", r.get("reachable", True))]
        for r in (s.get("routes") or []):
            # a port the loaded profile does not carry: listed, so
            # the app offers what the desktop offers, and marked
            # with what choosing it costs. It speaks for no node
            # until the card is switched, which is what its key
            # says -- the card, not a node.
            if r.get("reachable", True) or not _offerable(r):
                continue
            ident = (r.get("device_id"), r.get("index"))
            if ident in seen:
                continue
            seen.add(ident)
            e = dict(s)
            e["name"] = card_entry_key(r["device_id"], r["index"])
            e["node"] = None
            # and no ID either. It was a copy of the LIVE source, so
            # the door kept the live node's id while declaring it
            # spoke for no node -- and a caller that reached past
            # `node` for `id` got a working handle to a device the
            # person had not chosen. The input meter did exactly that
            # and metered a stranger; the capture-gain slider reads
            # the same field and would have turned a stranger's knob.
            # A door speaks for no node: not by its name, not by its
            # id, not by its channels.
            e["id"] = None
            e["channels"] = []
            e["route"] = r
            e["gain"] = None
            e["prio"] = -1
            e["desc"] = _door_desc(r)
            e["port"] = door_port(r)
            doors.append(e)
        if len(routes) < 2:
            e = dict(s)
            e["node"] = s["name"]
            e["route"] = routes[0] if routes else None
            e["routes"] = routes
            # ONE PORT IS STILL A PORT. Left under the bare node name,
            # a single-jack rig was called one thing in this list and
            # another by every record written about it, and the two
            # only ever met when a stored key came back looking for
            # its row. A node with no ports at all keeps its name:
            # there is no hole to name.
            e["name"] = entry_key(s["name"], e["route"])
            out.append(e)
            continue
        for r in routes:
            e = dict(s)
            e["name"] = entry_key(s["name"], r)
            e["node"] = s["name"]
            e["route"] = r
            e["routes"] = routes
            e["desc"] = "%s - %s" % (r["description"], s["desc"])
            out.append(e)
    return out + doors


def list_capture_entries(dump=None):
    """The input list the way every desktop shows it: one row per
    jack. A card with several input ports contributes one entry per
    port, described the way GNOME describes them ("Line In - CM106
    Like Sound Device"); a node with one port or none contributes
    itself. Each entry carries the node it speaks for and the route
    it means, so nothing downstream has to parse a label."""
    return list_capture_entries_from(list_sources(dump))


def active_input_route(node_name, dump=None):
    """The port a capture node is listening on right now, by
    description, or None when the node has no card ports. Goes into
    the take's passport: "captured with CM106" does not say whether
    the sweep came in through the microphone jack or the line one,
    and those are different measurements."""
    for r in input_routes(node_name, dump):
        if r["active"]:
            return r["description"]
    return None



def route_channel_cubic(route, channel):
    """What a route's channel is standing at, as a cubic volume.

    READ WHERE IT IS WRITTEN. The node's Props do not follow a Route
    write, so anything that writes the route must read the route --
    the ladder was reading the node, so it restored a gain that had
    never been there and reported "unknown" for a card plainly set.
    """
    for o in pw_dump():
        if o.get("id") != route.get("device_id"):
            continue
        for rt in ((o.get("info") or {}).get("params") or {}).get(
                "Route") or []:
            if (not isinstance(rt, dict)
                    or rt.get("index") != route.get("index")):
                continue
            cv = (rt.get("props") or {}).get("channelVolumes") or []
            if channel < len(cv):
                return float(cv[channel]) ** (1.0 / 3.0)
    return None


def route_hw_position(route, channel):
    """Where the CARD's own control is standing, as a linear volume.

    channelVolumes is what was asked for; softVolumes is what the graph
    is making up on top; their quotient is the hardware itself. Below
    the card's floor the quotient stops moving while the request goes
    on falling, which is how the floor is found -- measured on a CM106
    as 0.04436 from five different requests, agreeing to a part in
    three thousand.
    """
    for o in pw_dump():
        if o.get("id") != route.get("device_id"):
            continue
        for rt in ((o.get("info") or {}).get("params") or {}).get(
                "Route") or []:
            if (not isinstance(rt, dict)
                    or rt.get("index") != route.get("index")):
                continue
            p = rt.get("props") or {}
            cv = p.get("channelVolumes") or []
            sv = p.get("softVolumes") or []
            if channel >= len(cv):
                return None
            soft = float(sv[channel]) if channel < len(sv) else 1.0
            return float(cv[channel]) / (soft or 1.0)
    return None


def set_route_volumes(route, cubics):
    """Set every capture column of a route at once.

    The hardware really is per channel -- a CM106 declares cvolume,
    and 60% / 80% set independently read back as 0.287401 / 0.535773
    -- while wpctl takes one number and writes it to all of them.

    It takes the WHOLE list on purpose. A Route accepts nothing less,
    and the alternative -- set one column and carry the rest across
    from the graph's snapshot -- is what made this hard: the snapshot
    is a beat behind, two drags land inside one beat, and the second
    write hands the card the first column's pre-drag value. Only the
    caller knows what every column is meant to be, so only the caller
    may say.

    Route props are LINEAR while wpctl speaks the cubic volume, hence
    the cube.
    """
    if not cubics:
        raise ValueError("no volumes given")
    lin = [max(0.0, min(1.0, float(c))) ** 3 for c in cubics]
    r = _run(["pw-cli", "set-param", str(route["device_id"]), "Route",
              "{ index: %d, device: %d, props: { channelVolumes: [ %s ] },"
              " save: true }"
              % (int(route["index"]), int(route["card_device"]),
                 ", ".join("%.6f" % v for v in lin))])
    if r.returncode != 0:
        raise RuntimeError("pw-cli set-param Route failed: %s"
                           % ((r.stderr or r.stdout) or "").strip())
    return lin


def set_input_route(route):
    """Switch the card to that port, and keep it (save: true) the way
    GNOME's own switch does -- the route belongs to the device, so
    every application sees the change, which is exactly why the app
    may set it rather than work around it."""
    r = _run(["pw-cli", "set-param", str(route["device_id"]), "Route",
              "{ index: %d, device: %d, save: true }"
              % (int(route["index"]), int(route["card_device"]))])
    if r.returncode != 0:
        raise RuntimeError("pw-cli set-param Route failed: %s"
                           % ((r.stderr or r.stdout) or "").strip())


def node_params(name, dump=None):
    dump = dump if dump is not None else pw_dump()
    for o in dump:
        if o.get("type") != "PipeWire:Interface:Node":
            continue
        p = (o.get("info") or {}).get("props") or {}
        if p.get("node.name") == name:
            return (o.get("info") or {}).get("params") or {}, o["id"]
    return None, None


def node_props(name, dump=None):
    dump = dump if dump is not None else pw_dump()
    for o in dump:
        if o.get("type") != "PipeWire:Interface:Node":
            continue
        p = (o.get("info") or {}).get("props") or {}
        if p.get("node.name") == name:
            return p
    return None


def _parse_position(raw):
    """audio.position as pw-dump gives it: the string "[ FL, FR ]" or a
    plain list. Empty when the property is absent or unreadable."""
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if not isinstance(raw, str):
        return []
    return [s.strip() for s in raw.strip().strip("[]").split(",")
            if s.strip()]

def resolve_sink_id(name, dump=None):
    _, nid = node_params(name, dump)
    return nid

def metadata_set(node_name, graph):
    """Write a key's value into the 'per-device-eq' metadata: a device's
    value or the listener record (config.py, the contract). The WP hook
    is subscribed and applies it to the live nodes (and on every later
    reconnect). Stored as a plain string (no type tag), which the hook
    reads verbatim."""
    r = _run(["pw-metadata", "-n", METADATA_NAME, "0", node_name, graph])
    return r.returncode == 0 and "Found" in (r.stdout + r.stderr)

_POS_FALLBACK = ["FL", "FR", "FC", "LFE", "RL", "RR", "SL", "SR"]



def _node_channels(name, dump=None):
    """Channel keys for any node (sink or source).

    audio.position FIRST, because that is what the node's PORTS are
    called -- what pw-dump, pw-link, the desktop and any capture we open
    on this node will match against by name. The negotiated Format can
    carry a different vocabulary for the same channels: the M62 in its
    ten-channel mode has ports AUX0..AUX9 while its Format still repeats
    the firmware's surround fiction FL..SL. Both lists describe the same
    channels in the same ORDER, so the graph we publish is unaffected --
    filtersN is the Nth channel either way -- but everything that
    matches by NAME breaks, and the window then labels a card with
    channels it does not have. Format is the fallback, then the channel
    count, then stereo.
    """
    dump = dump if dump is not None else pw_dump()
    pos = _parse_position((node_props(name, dump) or {}).get(
        "audio.position"))
    if pos:
        return _dedup_channels(pos)
    params, _ = node_params(name, dump)
    pos, nch = None, None
    if params:
        for blk in (params.get("Format") or []):
            if isinstance(blk, dict):
                if blk.get("position"):
                    pos = blk["position"]
                if blk.get("channels"):
                    nch = blk["channels"]
        if nch is None:
            for d in (params.get("Props") or []):
                if isinstance(d, dict) and isinstance(d.get("channelVolumes"), list):
                    nch = len(d["channelVolumes"])
    if isinstance(pos, list) and pos:
        keys = [str(p) for p in pos]
    elif nch:
        keys = _POS_FALLBACK[:nch] if nch <= len(_POS_FALLBACK) \
               else ["Ch%d" % (i + 1) for i in range(nch)]
    else:
        keys = ["FL", "FR"]
    return _dedup_channels(keys)


def _dedup_channels(keys):
    """A channel name repeated in a map still has to address one
    channel each, so the second one wears a suffix."""
    seen, out = {}, []
    for k in keys:
        if k in seen:
            seen[k] += 1
            out.append("%s.%d" % (k, seen[k]))
        else:
            seen[k] = 0
            out.append(k)
    return out


def playback_channels(name, dump=None):
    """The channel names a sink's PLAYBACK PORTS carry, in port order.

    What a sweep must be aimed with. pw-play routes a mono stream by
    NAME, and the name it matches against is the port's -- so on a card
    whose ports are called FL..SL, asking for AUX0 matches nothing and
    the sweep is spread over every channel instead of one. That is the
    monitor tap's lesson from the other end: labels come from
    audio.position, routing comes from the ports."""
    return _port_channels(name, "in", dump)


def monitor_channels(name, dump=None):
    """The channel names the node's MONITOR PORTS carry, in port order.

    A third vocabulary, and the only one that matters for LINKING: the
    M62 in its ten-channel mode has audio.position AUX0..AUX9, a
    negotiated Format of FL..SL, and ports called monitor_FL..monitor_SL.
    A capture asks for a channel map and PipeWire matches it against the
    PORTS, so a map from any other list matches nothing and the columns
    arrive wherever the fallback puts them -- which is what left the
    level meter reading channels 7 and 8 while the music played on 1
    and 2. Empty when the node or its ports cannot be read; the caller
    then states no map at all.
    """
    return _port_channels(name, "out", dump)


def _port_channels(name, direction, dump=None):
    """A node's port channel names in port order, one direction."""
    dump = dump if dump is not None else pw_dump()
    nid = None
    for o in dump:
        if o.get("type") != "PipeWire:Interface:Node":
            continue
        p = (o.get("info") or {}).get("props") or {}
        if p.get("node.name") == name:
            nid = o["id"]
            break
    if nid is None:
        return []
    rows = []
    for o in dump:
        if "Port" not in (o.get("type") or ""):
            continue
        p = (o.get("info") or {}).get("props") or {}
        if str(p.get("node.id")) != str(nid):
            continue
        if (p.get("port.direction") or "") != direction:
            continue
        ch = p.get("audio.channel")
        if ch:
            rows.append((int(p.get("port.id") or 0), str(ch)))
    return [c for _i, c in sorted(rows)]


def sink_channels(name, dump=None):
    return _node_channels(name, dump)


def source_channels(name, dump=None):
    """Capture-channel keys for a source (mic/rig), e.g. ['FL','FR']. A
    measurement rig is 1- or 2-channel; the count is how many calibration
    files it needs, one per capture channel."""
    return _node_channels(name, dump)

def in_thread(fn):
    """Run fn on a daemon thread (off-main-loop subprocess work)."""
    import threading
    threading.Thread(target=fn, daemon=True).start()


# The PipeWire command-line tools we shell out to. Names are the same
# across distributions; the *package* that ships them is not, so we
# check for the tools and let the user install them as their distro
# prefers.
REQUIRED_TOOLS = ["pw-metadata", "pw-dump"]

def missing_tools_message(missing):
    return ("These PipeWire command-line tools are required but were not found "
            "in PATH:\n\n    %s\n\nInstall the PipeWire utilities with your "
            "distribution's package manager and try again." % "  ".join(missing))


PLAY_NODE = "pde-measure-sweep"
CAPTURE_NODE = "pde-measure-capture"
_STREAM_PROPS = ("{ node.name = %s, node.target = %d, "
                 "node.dont-reconnect = true, node.dont-move = true, "
                 "application.name = \"per-device-eq measure\" }")

import json
import os
import re
import subprocess
import threading
import time
import sys
import weakref
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass
from queue import Empty, Queue

from .config import LISTENER_KEY, MEASURE_KEY, METADATA_NAME
from .audio_backend import AudioBackend, RefusalError


class SnapshotError(RuntimeError):
    pass


@dataclass(frozen=True)
class PipeWireSnapshot:
    # Treat the graph and its objects as read-only. Only the heartbeat
    # publishes a desktop view, even when a sweep requests fresh samples.
    dump: list
    measure: str | None
    desktop: dict | None = None


def _core_values(dump, key):
    """Only subject zero can hold the claim. Keep duplicate claims visible."""
    values = []
    for obj in dump:
        if obj.get("type") != "PipeWire:Interface:Metadata":
            continue
        props = obj.get("props") or (obj.get("info") or {}).get("props") or {}
        if props.get("metadata.name") != METADATA_NAME:
            continue
        for item in obj.get("metadata") or []:
            if item.get("subject") == 0 and item.get("key") == key:
                values.append(item.get("value"))
    return values


def _owner(dump, required):
    owners = _core_values(dump, MEASURE_KEY)
    if not owners and required:
        return _read_metadata(MEASURE_KEY)
    return owners[0] if len(owners) == 1 else None


class _GraphReader:
    """One reader for the desktop, measurement and CLI. Never waits for GTK
    or takes the writer's locks. Combine requests only until a read starts.
    A request made after wpctl returns must not join an earlier read.
    """
    def __init__(self):
        self.jobs = Queue()
        self.lock = threading.Lock()
        self.pending = self.worker = self.trace = None
        self.owner = self.desktop = False

    def _enqueue(self, fn, *args):
        if self.worker is None:
            self.worker = threading.Thread(target=self._serve, daemon=True,
                                           name="pde-pw")
            self.worker.start()
        future = Future()
        self.jobs.put((future, fn, args))
        return future

    def submit(self, fn, *args):
        with self.lock:
            return self._enqueue(fn, *args)

    def set_trace(self, stop, observe):
        self.trace = (stop, observe)

    def _serve(self):
        # Even the optional volume trace uses this reader. Reuse an
        # intervening graph read instead of taking another sample.
        while True:
            try:
                item = self.jobs.get(timeout=.1 if self.trace else None)
            except Empty:
                if self.trace and not self.trace[0].is_set():
                    self.request()
                else:
                    self.trace = None
                continue
            future, fn, args = item
            if not future.set_running_or_notify_cancel():
                continue
            try:
                future.set_result(fn(*args))
            except BaseException as e:
                future.set_exception(e)

    def request(self, *, owner=False, desktop=False):
        with self.lock:
            self.owner |= owner
            self.desktop |= desktop
            if self.pending is None:
                self.pending = self._enqueue(self._collect)
            return self.pending

    def _collect(self):
        with self.lock:
            owner, desktop = self.owner, self.desktop
            self.pending = None
            self.owner = self.desktop = False
        r = _run(["pw-dump"], timeout=5.0)
        if r.returncode:
            raise SnapshotError(f"pw-dump failed: {r.stderr.strip() or r.returncode}")
        try:
            dump = json.loads(r.stdout)
        except ValueError as e:
            raise SnapshotError(f"pw-dump returned unparsable JSON: {e}") from e
        if not isinstance(dump, list) or not dump or not all(
                isinstance(o, dict) for o in dump):
            raise SnapshotError("pw-dump returned no usable graph")
        measure = _owner(dump, owner)
        view = None
        if desktop:
            default = default_sink_from_dump(dump) or _read_default()
            view = _desktop_view(dump, default, measure)
        graph = PipeWireSnapshot(dump, measure, view)
        if self.trace and not self.trace[0].is_set():
            try:
                self.trace[1](graph)
            except Exception:
                self.trace = None
        return graph


_reader = _GraphReader()


def trace_volume(stop, observe):
    _reader.submit(_reader.set_trace, stop, observe)


def request_snapshot(*, owner=False):
    """A fresh read on the shared graph reader, without blocking the caller."""
    return _reader.request(owner=owner)


def snapshot(*, owner=False):
    return request_snapshot(owner=owner).result()


def metadata_get(key):
    return _reader.submit(_read_metadata, key).result()


def _read_metadata(key):
    r = _run(["pw-metadata", "-n", METADATA_NAME, "0", key])
    m = re.search(r"key:'%s' value:'(.*?)' type:" % re.escape(key),
                  r.stdout, re.S)
    return m.group(1) if m else None


def set_stream_mute(node_id, mute):
    """Props mute on a stream node; True on success. The backend's
    verb; the session's private twin retires when the weaving step
    routes it here."""
    r = _run(["pw-cli", "set-param", str(node_id), "Props",
              "{ mute = %s }" % ("true" if mute else "false")])
    return r.returncode == 0


def gain_state(node_name, dump=None):
    """(cubic gain, "hardware"/"software"/None) for a capture node.

    PipeWire stores channelVolumes linear; every user-facing number
    -- wpctl, GNOME, ours -- is its cube root. softVolumes is the
    part PipeWire multiplies into the SAMPLES: when the card has a
    real gain control the route takes the volume and softVolumes
    stays at unity, and when it does not, the same slider is only
    arithmetic after the converter. The two are worth telling apart
    on a measurement rig -- software gain buys no headroom against
    an analog overload and improves no noise, it just scales what
    was already digitised."""
    dump = dump if dump is not None else pw_dump()
    for o in dump:
        if o.get("type") != "PipeWire:Interface:Node":
            continue
        p = (o.get("info") or {}).get("props") or {}
        if p.get("node.name") == node_name:
            return gain_of_node(o)
    return None, None


def fader_kind(routes, gain=None):
    """What a capture fader can actually DO, decided from the active
    route rather than from a value that happens to be in it.

    gain_of_node() can tell a hardware multiplier from a software one,
    but only while the fader is off unity -- at unity both multiply by
    one and it honestly returns None. Unity is where an untouched rig
    sits, so that answer arrives exactly when it is not useful. The
    route carries the same fact statically:

      "analog"      the route has a hardware volume and its unity
                    point is below the top, so there is travel ABOVE
                    unity: real gain, worth searching, buys SNR
      "attenuator"  a hardware volume whose unity point IS the top:
                    it can only cut. Moving it throws resolution away
                    and buys nothing, so it belongs at maximum
      "software"    no hardware volume on the route, or no route at
                    all: the fader is a multiplier in the graph. It
                    buys no headroom and no noise, and belongs at one

    A fader is worth showing in exactly one of these three cases.
    """
    active = next((r for r in (routes or []) if r.get("active")), None)
    if active is None or not active.get("hw_volume"):
        return "software"
    base = active.get("volume_base")
    if base is None:
        # a hardware volume whose unity point was not published: the
        # live reading is the only evidence left, and at unity there
        # is none
        return "analog" if (gain or (None, None))[1] == "hardware" else \
            "attenuator"
    return "analog" if base < 0.999 else "attenuator"


def source_width(src, fallback=2):
    """How many capture columns a source record stands for.

    A source's "channels" is the list of its channel KEYS, not a
    count. Reading it as one crashed a tool, and the window and that
    tool were computing this two ways -- which is how the second one
    came to be wrong. One place now.

    The list from the heartbeat's snapshot is preferred because asking
    the backend costs a pw-dump SUBPROCESS, and this is called from
    the prefill, from the rig selection and from every pair change.
    And there is NO clamp to two: "a measurement rig is 1- or
    2-channel" was true of a USB dongle and false of an interface,
    where a loopback comes back on column 2 of sixteen.
    """
    n = len(src.get("channels") or [])
    if not n:
        try:
            n = len(backend().input_channels(
                src.get("node") or src["name"]))
        except Exception:                              # noqa: BLE001
            n = fallback
    return max(1, n)


def gain_of_node(o):
    """The same reading straight off a node object, so the list of
    sources can carry it from the graph dump the window already
    receives -- nothing in this window may shell out on the main
    loop."""
    d = {}
    for blk in ((o.get("info") or {}).get("params")
                or {}).get("Props") or []:
        if isinstance(blk, dict):
            d.update(blk)
    cv = [float(v) for v in d.get("channelVolumes") or []]
    if not cv:
        return None, None
    cubic = (sum(cv) / len(cv)) ** (1.0 / 3.0)
    sv = [float(v) for v in d.get("softVolumes") or []]
    if not sv or cubic > 0.999:
        # at unity there is nothing to tell apart: both kinds
        # multiply by one, and guessing would be invention
        kind = None
    elif all(abs(v - 1.0) < 1e-6 for v in sv):
        kind = "hardware"
    elif all(abs(a - b) < 1e-6 for a, b in zip(sv, cv)):
        kind = "software"
    else:
        kind = None
    return cubic, kind


def capture_gain_of_node(o, routes, column):
    """The recorded column and its control, from one capture snapshot."""
    levels = _column_gains(o, routes)
    if not 0 <= column < len(levels):
        return None
    return levels[column], fader_kind(routes, gain_of_node(o))


def _column_gains(o, routes):
    """Every capture column's gain as a cubic, in the node's order.

    READ FROM WHERE IT IS WRITTEN. A hardware capture gain is set on
    the device's Route, and the node's own Props do not always follow:
    the field saw a route holding [0.125, 0.822567] -- the two values
    that had just been set -- while the node still reported 0.008 for
    the first column, so the window seeded its fader from a number the
    card did not hold.

    The node is the fallback for a card whose route publishes no
    channels, which is what a device with one shared control has.
    """
    active = next((r for r in (routes or []) if r.get("active")), None)
    cv = (active or {}).get("channel_volumes")
    if cv:
        return [float(v) ** (1.0 / 3.0) for v in cv]
    return channel_gains_of_node(o)


def channel_gains_of_node(o):
    """Every channel's gain as a cubic, in the node's own order.

    gain_of_node() folds them into one number, which is right for a
    single reading and wrong the moment the channels differ: a CM106
    set to 60% and 80% would report 70% for both. A capture column is
    a wire and has its own gain, so anything that speaks for one
    column reads it here.
    """
    d = {}
    for blk in ((o.get("info") or {}).get("params")
                or {}).get("Props") or []:
        if isinstance(blk, dict):
            d.update(blk)
    return [float(v) ** (1.0 / 3.0) for v in d.get("channelVolumes") or []]


def set_gain(node_id, cubic):
    """wpctl writes through to the device Route where one exists,
    which is what makes a card's real input gain move; raw Props
    writes on ALSA nodes do not stick. Raises on failure."""
    r = _run(["wpctl", "set-volume", str(node_id), "%.4f" % cubic])
    if r.returncode != 0:
        raise RuntimeError("wpctl set-volume failed: %s"
                           % (r.stderr or "").strip())


def set_sink_volume(sink_id, cubic):
    """wpctl writes through to the device Route where one exists; raw
    Props writes on ALSA sinks do not stick. Raises on failure."""
    r = _run(["wpctl", "set-volume", str(sink_id), "%.4f" % cubic])
    if r.returncode != 0:
        raise RuntimeError("wpctl set-volume failed: %s"
                           % r.stderr.strip())


def set_sink_mute(sink_id, mute):
    """The same lesson as its volume twin above, learned twice: wpctl
    writes through to the device Route where one exists, and a raw
    Props write on an ALSA sink does not stick. `set_stream_mute` is
    the Props verb and is right for application streams, which have
    no route behind them; using it on a SINK left a desktop fader's
    mute standing while the level was set, and a whole sweep played
    into a silent card. Raises on failure, like the volume."""
    r = _run(["wpctl", "set-mute", str(sink_id),
              "1" if mute else "0"])
    if r.returncode != 0:
        raise RuntimeError("wpctl set-mute failed: %s"
                           % r.stderr.strip())


class StreamHandle:
    """A live capture or playback stream. read(n) for captures
    (raw interleaved bytes from stdout), wait() for playbacks,
    terminate() and alive() for both; poll(), returncode and
    stderr_read() serve the path courts."""

    def __init__(self, proc):
        self._proc = proc

    def read(self, nbytes):
        return self._proc.stdout.read(nbytes)

    def wait(self, timeout=None):
        return self._proc.wait(timeout=timeout)

    def poll(self):
        return self._proc.poll()

    @property
    def returncode(self):
        return self._proc.returncode

    def stderr_read(self):
        """What the process said on its way out, as TEXT.

        Always text, whichever mode it was spawned in. The play side
        opens in text mode; the capture side cannot, because its
        stdout is raw f32 audio and would be mangled by a decoder --
        so its stderr arrives as bytes, and a caller building a
        message out of it got a TypeError instead of a diagnostic.
        The decode belongs here, where the two modes meet.
        """
        if self._proc.stderr is None:
            return ""
        out = self._proc.stderr.read() or ""
        if isinstance(out, bytes):
            out = out.decode("utf-8", "replace")
        return out

    def kill(self):
        if self._proc.poll() is None:
            self._proc.kill()
        self._proc.wait()

    def terminate(self, kill_after=3.0):
        if self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=kill_after)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        self._proc.wait()

    def alive(self):
        return self._proc.poll() is None


def _desktop_view(dump, default, measure):
    entries = PipeWireBackend._channel(dump)
    ver = (entries or {}).get("protocol")
    return {"sinks": list_sinks(dump, default=default or ""),
            "sources": list_sources(dump), "default_sink": default,
            "hook": (entries is not None, None if ver is None else str(ver)),
            "measure": measure}


class PipeWireBackend(AudioBackend):
    """The audio server is PipeWire. Volume, mute and streams address
    a node by its name; a filter graph is published for a device, the
    node and the port in use (device_key)."""

    def __init__(self):
        super().__init__()
        # the measurement streams, for an ending program to stop
        # (_stop_streams); weak, so a finished sweep's handles go with
        # the sweep
        self._streams = weakref.WeakSet()
        self._streams_lock = threading.Lock()
        self._samples = threading.local()
        # the heartbeat (start/stop); stop() reads it before any start
        self._timer = 0
        self._busy = False
        self._glib = None

    def _keep(self, handle):
        with self._streams_lock:
            self._streams.add(handle)
        return handle

    def _stop_streams(self):
        with self._streams_lock:
            live = list(self._streams)
        for handle in live:
            handle.kill()

    # -- state verbs ---------------------------------------------------

    @contextmanager
    def _measurement_reads(self, sink):
        dump = pw_dump()
        self._samples.dump = dump
        try:
            node_id = resolve_sink_id(sink, dump)
            if node_id is None:
                raise RefusalError("The measurement output disappeared.")
            yield node_id
        finally:
            del self._samples.dump

    def _sample(self):
        dump = getattr(self._samples, "dump", None)
        return pw_dump() if dump is None else dump

    def _graph_key(self, sink):
        return device_key(sink, dump=self._sample())

    def _push_graph(self, device, value):
        return metadata_set(device,
                            LISTENER_KEY if value is None else value)

    def _push_volume(self, device, cubic):
        set_sink_volume(self._sink_id(device), cubic)

    def _sink_id(self, name):
        """The sink's id off the heartbeat's listing, which is already
        in hand. A fader writes many times a second, and asking the
        server for the id with a pw-dump per write was a poll per
        write; the server is asked only for a sink the listing does
        not have yet."""
        sample = getattr(self._samples, "dump", None)
        if sample is not None:
            return resolve_sink_id(name, sample)
        hold = self._moratorium
        if hold and hold["sink"] == name:
            return hold["restore"]["output_id"]
        for s in self.sinks or []:
            if s.get("name") == name:
                return s["id"]
        return resolve_sink_id(name)

    def _read_mute(self, device):
        """The sink's OWN mute, not its streams'. A desktop fader at
        its far left sets this rather than a zero volume."""
        dump = self._sample()
        try:
            sink_id = resolve_sink_id(device, dump)
        except Exception:
            return None
        for o in dump:
            if o.get("id") != sink_id:
                continue
            params = (o.get("info") or {}).get("params") or {}
            for entry in params.get("Props") or []:
                if "mute" in entry:
                    return bool(entry["mute"])
        return None

    def _push_mute(self, device, mute):
        try:
            sink_id = self._sink_id(device)
        except Exception:
            return
        set_sink_mute(sink_id, mute)

    def _push_stream_mutes(self, sink, mute, prior=None):
        if not mute:
            for node_id in (prior or []):
                set_stream_mute(node_id, False)
            return None
        dump = self._sample()
        sink_id = resolve_sink_id(sink, dump)
        muted = []
        for st in self._foreign_output_streams(dump, sink_id):
            if st["prior_mute"]:
                continue
            if set_stream_mute(st["id"], True):
                muted.append(st["id"])
        return muted

    @staticmethod
    def _foreign_output_streams(dump, sink_id):
        """Output streams linked into the sink, ours excluded."""
        linked = set()
        for o in dump:
            if not str(o.get("type", "")).endswith("Link"):
                continue
            info = o.get("info") or {}
            if info.get("input-node-id") == sink_id:
                linked.add(info.get("output-node-id"))
        out = []
        for o in dump:
            if not str(o.get("type", "")).endswith("Node"):
                continue
            if o.get("id") not in linked:
                continue
            props = (o.get("info") or {}).get("props") or {}
            if props.get("media.class") != "Stream/Output/Audio":
                continue
            name = props.get("node.name") or ""
            if name.startswith("pde-measure"):
                continue
            prior = False
            params = (o.get("info") or {}).get("params") or {}
            for entry in params.get("Props") or []:
                if "mute" in entry:
                    prior = bool(entry["mute"])
            out.append({"id": o["id"], "node_name": name,
                        "prior_mute": prior})
        return out

    def _read_graph(self, device):
        dump = getattr(self._samples, "dump", None)
        values = _core_values(dump, device) if dump is not None else []
        if len(values) > 1:
            return None
        if values and isinstance(values[0], str):
            value = values[0]
        else:
            # pw-dump may decode a JSON graph. Preserve the exact string.
            value = metadata_get(device)
        return None if value == LISTENER_KEY else value

    def _read_volume(self, device):
        dump = self._sample()
        try:
            sink_id = resolve_sink_id(device, dump)
        except Exception:
            return None
        for o in dump:
            if o.get("id") != sink_id:
                continue
            params = (o.get("info") or {}).get("params") or {}
            for entry in params.get("Props") or []:
                cv = entry.get("channelVolumes")
                if cv:
                    return (sum(cv) / len(cv)) ** (1.0 / 3.0)
        return None

    def _restore_failed(self, device, value):
        print("CRITICAL: the measured device was not given its EQ "
              "back; do it by hand:\n  pw-metadata -n per-device-eq 0 "
              "'%s' '%s'" % (device, value), file=sys.stderr)

    def missing_requirements(self):
        """Command-line tools the platform still needs."""
        import shutil
        return [t for t in REQUIRED_TOOLS
                if shutil.which(t) is None]

    def meter_available(self):
        """pw-record is needed only by the tier-2 live meter: its
        absence degrades the app to the static tier-1 estimate,
        nothing more. PDEQ_NO_METER=1 forces the degraded mode for
        diagnostics: the GUI then runs without its sink-monitor tap,
        so a measurement can be compared with and without that
        stream present."""
        import shutil
        if os.environ.get("PDEQ_NO_METER"):
            return False
        return shutil.which("pw-record") is not None

    def wait_for_hook(self, timeout=15.0, step=0.25):
        """Wait until the LOADED hook says it is listening.

        The stamp is the only evidence there is. The hook writes
        `protocol` into the metadata on the line AFTER it subscribes
        to changes, so seeing it means a publish cannot be missed --
        the race is closed by construction rather than by a sleep.
        Anything weaker proves less than it looks: the metadata
        object belongs to WirePlumber's own component and can be up
        while our hook is not.

        It is also the only liveness evidence we have at all. The
        hook never answers for a graph it received, so a caller can
        learn that somebody is listening and nothing more.

        Measured on the field machine: 3.17 s and 3.30 s from
        `systemctl restart` returning to the stamp appearing, at two
        different poll rates, with the polling costing nothing beside
        it. The ceiling is four times the worst of those, for a
        machine slower than his; a finer step buys nothing against
        three seconds.

        Returns (up, version).
        """
        deadline = time.monotonic() + timeout
        while True:
            found, ver = self.hook_protocol()
            if found and ver is not None:
                return True, ver
            if time.monotonic() >= deadline:
                return False, ver
            time.sleep(step)

    def hook_protocol(self, dump=None):
        """The protocol the LOADED hook stamped into the channel.

        READ OFF THE SNAPSHOT the program already takes. The metadata
        object is an ordinary PipeWire object and carries its whole
        content in a dump, so asking after it costs no second process
        -- which is what lets the heartbeat watch the hook instead of
        checking it once at startup and never again.

        The stamp arrives as a JSON number (2), while the hook writes
        a string ("2"), so the version is normalised to text or the
        comparison is false forever.

        Returns (found, version): found False = no metadata object of
        ours (WirePlumber or the hook is not up); found True with
        version None = a pre-versioning hook.
        """
        if dump is None:
            dump = pw_dump()
        entries = self._channel(dump)
        if entries is None:
            return False, None
        v = entries.get("protocol")
        return True, (None if v is None else str(v))

    @staticmethod
    def _channel(dump):
        """The hook's metadata object off a dump, key -> value, or None
        when the dump has none.

        Its properties sit at o["props"], NOT at o["info"]["props"]
        where every other object keeps them; reading the usual place
        returns an empty dict and the object looks anonymous."""
        for o in dump or []:
            if not str(o.get("type", "")).endswith("Metadata"):
                continue
            if (o.get("props") or {}).get("metadata.name") != METADATA_NAME:
                continue
            return {e.get("key"): e.get("value")
                    for e in o.get("metadata") or []}
        return None

    def monitor_positions(self, device):
        """What a capture on this node's monitor must ask for."""
        return monitor_channels(device)

    def input_channels(self, device):
        """Channel positions of an input device."""
        return source_channels(device)

    # -- observed side ---------------------------------------------------

    def _pull(self, dump=None):
        if dump is None:
            dump = pw_dump()
        # kept, not thrown away: a window that needs the graph a
        # moment later would otherwise spawn pw-dump again, on the
        # main loop, for a picture this one already holds
        self.last_dump = dump
        default = default_sink_from_dump(dump)
        if default is None:
            default = default_sink_name()
        return _desktop_view(dump, default, _owner(dump, False))

    def update(self, dump=None):
        """Refresh from one pw_dump (fetched if not given). Returns
        True if the population changed. Synchronous; tests and the
        birth reconcile call it directly."""
        return self._ingest(self._pull(dump))

    # -- the heartbeat: one poll feeds every window ----------------------

    POLL_S = 3

    def start(self, interval_s=None):
        """Begin the periodic refresh (idempotent). Uses GLib; only
        the app calls this -- tests drive update() directly."""
        if self._timer:
            return
        from gi.repository import GLib
        self._glib = GLib
        self._timer = GLib.timeout_add_seconds(
            interval_s or self.POLL_S, self._tick)

    def stop(self):
        if self._timer and self._glib is not None:
            self._glib.source_remove(self._timer)
        self._timer = 0

    def _tick(self):
        if self._busy:
            return True                  # previous refresh running
        self._busy = True

        _reader.request(desktop=True).add_done_callback(
            lambda future: self._glib.idle_add(self._apply_snap, future))
        return True

    def _apply_snap(self, future):
        self._busy = False
        try:
            graph = future.result()  # already complete
        except SnapshotError:
            return False
        self.last_dump = graph.dump
        self._ingest(graph.desktop)
        return False

    # -- measurement streams ---------------------------------------------

    def capture(self, device, channels, rate):
        """Raw interleaved f32 from `device` (a node id), pinned via
        node.target (NOT --target, which the session manager relinks
        to the default source) and named for the path courts."""
        cmd = ["pw-record", "--raw",
               "-P", _STREAM_PROPS % (CAPTURE_NODE, int(device)),
               "--format", "f32", "--rate", str(int(rate)),
               "--channels", str(int(channels)), "-"]
        # stderr is KEPT, not discarded: when pw-record dies the only
        # thing that says why is its own last line, and throwing it
        # away turns every capture failure into a bare exit code. The
        # play side has read its stderr since the beginning; this side
        # cost a CI round to learn the same lesson
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
        return self._keep(StreamHandle(proc))

    @staticmethod
    def monitor_cmd(sink, channels, rate=48000, positions=None):
        """The pw-record command line for a monitor tap.

        The channel MAP is stated, not left to be guessed. Asking for a
        count alone lets PipeWire pick the default positions for that
        count and matrix the monitor onto them, so the order of the
        columns we read is the STREAM's, not the node's -- while the
        caller labels those columns with the node's own channel names
        and applies one EQ chain per column. On a stereo card the two
        agree by luck; on a ten-channel node they part, and both the
        bars and the filtering land on the wrong channels. Naming the
        node's own positions makes the tap a pass-through.
        """
        pos = list(positions or [])
        # --raw, or pw-record writes a 24-byte .snd header first and the
        # reader eats it as audio. Six float32 samples of offset rotate
        # every channel by six: on a ten-channel node the music showed up
        # on rows 7 and 8 while it played on 1 and 2, and on stereo six
        # samples are exactly three frames, so the rotation is zero and
        # nobody noticed for as long as this code has existed. The
        # measurement capture in this same file always passed it.
        # stream.monitor: the tap WATCHES, it does not consume. Without
        # the mark PipeWire counts it as an ordinary reader of the sink
        # and will not tear the device out from under it: with the
        # window open a Bluetooth headset could not be put into
        # Handsfree at all, 0 of 10 attempts, while 10 of 10 succeeded
        # with the meter off. It is the same mark GNOME's own level bar
        # carries -- its "Peak detect" stream asks pulse for
        # PA_STREAM_PEAK_DETECT, and module-protocol-pulse turns that
        # into exactly this property. Marked, the same bare pw-record
        # lets the profile through.
        cmd = ["pw-record", "--raw", "--target", str(sink),
               "-P", "{ stream.capture.sink = true,"
                     " stream.monitor = true,"
                     " node.name = per-device-eq-meter,"
                     " node.dont-reconnect = true,"
                     " application.name = \"Per-Device EQ\" }",
               "--format", "f32", "--rate", str(int(rate)),
               "--channels", str(int(channels))]
        if len(pos) == int(channels):
            cmd += ["--channel-map", ",".join(pos)]
        cmd.append("-")
        return cmd

    def monitor_capture(self, sink, channels, rate=48000,
                        positions=None):
        """Spawn pw-record on a sink's monitor (PRE-EQ tap in the in-node
        topology) streaming raw interleaved f32 to stdout. Returns the Popen;
        the caller owns its lifetime and reads .stdout.

        Privacy note (field-verified observations): this capture alone does
        NOT light GNOME's microphone indicator (monitor-source recordings are
        excluded), and gnome-control-center's Sound page alone does not
        either -- the icon appears only when BOTH run, and dies with the
        panel while this capture keeps going. The trigger is therefore an
        interaction (likely an extra meter stream the panel creates in
        reaction to a foreign recording); `pactl list source-outputs` while
        the icon is lit names the culprit. The stream stays named anyway, so
        mixer UIs show who is listening to what.

        node.dont-reconnect pins the tap to its pipe: without it,
        WirePlumber re-parents a capture whose target died onto the
        DEFAULT sink's monitor, and rerouted streams do not come home
        when the target returns. A sink that forks per card profile
        (IL-DSP: analog and iec958 alternate, one node at a time) can
        die and be reborn between two of our polls, so the wander was
        invisible to the app -- the meter kept dancing to another
        device's music (field catch). With the flag the tap dies with
        its pipe; the GUI notices the dead worker and re-arms."""
        cmd = self.monitor_cmd(sink, channels, rate, positions)
        return StreamHandle(subprocess.Popen(
            cmd, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL))

    def play(self, device, wav_path, stream_volume=1.0,
             channel_map=None):
        """Play a wav into `device` (a node id), pinned and named
        like capture(); stderr is kept for the play court."""
        return self._player(device, stream_volume, channel_map, [wav_path])

    def begin_preview(self, name, check, confirm):
        return self.moratorium_begin(name, 0., mute_others=True,
                                     before_claim=lambda: check(self._sample()),
                                     confirm=confirm)

    def preview_player(self, device, channel_map, rate, source, node_name):
        """One mono pipe, silent until the first fader write."""
        args = ["--raw", "--format", "f32", "--rate", str(rate),
                "--channels", "1", "--latency", "10ms", "-"]
        return self._player(device, 1., channel_map, args, stdin=source,
                            node_name=node_name)

    def _player(self, device, stream_volume, channel_map, args, stdin=None,
                node_name=PLAY_NODE):
        cmd = ["pw-play", "--volume", "%.1f" % stream_volume,
               "-P", _STREAM_PROPS % (node_name, int(device))]
        if channel_map:
            cmd += ["--channel-map", channel_map]
        cmd.extend(args)
        # the sweep is aimed by NAME, and a name the sink does not have
        # matches nothing and spreads the sweep over every channel --
        # so what was asked for goes in the log. A whole evening went
        # on reasoning about which channel a sweep reached; one line
        # here answers it.
        from . import debug
        debug.sweep_trace("node %s channel-map=%s"
                          % (device, channel_map
                             or "(none, plain mono)"))
        proc = subprocess.Popen(cmd, stdin=stdin, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, text=True)
        return self._keep(StreamHandle(proc))


_instance = None


def backend():
    """The process-wide PipeWireBackend."""
    global _instance
    if _instance is None:
        _instance = PipeWireBackend()
    return _instance
