# per-device-eq Roadmap

Goal: any output device corrected through per-device-eq should sound the
same to *this* listener — measured correction per device, taste per
listener, headroom that never lies.

## Shipped

### 5.2.0 (Nov 9, 2026)

- Only a final node, a card or a network sink, is corrected: network
  outputs play the taste, and nothing is set on a filter-chain, a
  loopback or a null sink. A default that is not a device is shown as
  it is, with its correction disabled.
- The hook moves to protocol 4, and every change to the hook now comes
  with a new number, so the window offers to install it again.
- An edit in the main window, the playback fader and the floor handle
  are heard as they move. Graph writes go through one writer, at most
  20 a second per device, and a write the server refuses is logged
  with its key. The other bound devices get a taste change when the
  drag ends.
- Undo keeps a manual preamp, a turn of the preamp no longer copies
  the profile, and a text import brings the bands without the preamp.
- A removed profile stops playing on every device it was bound to.
- A floor set on Default or a built-in profile makes a copy, as a band
  edit does.

### 5.1.0 (Oct 14, 2026)

- The taste plays on every device, one with no profile of its own
  included, through the hook's common entry (hook protocol 3).
- The window and the hook build what a device plays with one function.
- A graph names one port pair per channel, so a mono node such as a
  headset in Handsfree no longer gets full-scale DC (pipewire#5473).
  Clean and Bypass remove the graph instead of applying a flat one.
- A measurement takes the device's own EQ off under its device key.
- The hook reads back keys with a space or a bracket, as UCM ports have.

### 5.0.2 (Oct 4, 2026; profile schema 7)

- The level search and the level passport: walked per channel from
  below the working level, kept in the profile with its conditions.
- Distortion per take (THD, H2, H3, THD+N), graphed in the takes panel.
- The floor is set by hand (Off, Set), with the level map under its
  handle.
- A device is its node and the port in use, on the microphone side too.
- The routing rework: capture columns declared by hand, targets in the
  sink's card.
- A profile carries its measurement, rig and calibration passports, and
  a package is named by its content.
- Faster fits: the argmax mask at saturated anchors and a windowed joint
  refine.
- The Auto preamp lands again when the floor is toggled.
- Profiles from before 5.0 are skipped, not migrated: a take either
  recorded its distortion or it did not.

### 4.x and earlier

- Measurement: Farina sweep through the selected sink, per-capsule
  calibration, averaging across seatings, per-take quality gates, and a
  biquad fit whose range follows the take-to-take spread.
- Headroom: an estimate that includes the taste, live post-EQ meters,
  the Auto preamp and a session clamp.
- The taste layer: named preference EQs over any profile on any device.
- One undo timeline for device, taste and profile switches.
- A measurement session belongs to its sink; only New takes the current
  output.
- The adaptive two-column measurement window and one band editor for
  the device and the taste.
- Integration and CLI: `--install`, `--uninstall`, `--list-sinks`,
  `--list-sources`.
- The export wizard (3.2.0) and the profile package.
- The AppImage (4.0.1), Flatpak bundles and COPR.
- CI that sees the GUI: pyflakes, every `.ui` loaded, the suite under
  Xvfb, the Flatpak built for both arches.
- The GNOME HIG pass, with its audit in CI (HIG.md).
- A calibration slot shows the file's history across all profiles, and
  the inventory reassigns calibrations in bulk.

## WIP

- The next release, in main since 5.2.0:
  - Both windows edit the same output positions on the device. Changing
    profiles leaves them in place. Unassigned outputs get no device EQ,
    even with a single correction. Each Correction tab edits one target.
  - Measure loads saved takes even with the rig disconnected. The Target
    card stays in view while scrolling. Sweep via selects one output
    per position. Takes and level maps record which one played.
  - Measure and the EQ hook accept the same final outputs, including
    split ALSA and network sinks. Network playback gets a longer capture.
    The sweep, preview and recorder ask WirePlumber to keep their targets.
  - A run locks the microphone card (including its input tabs) and the
    output settings. You can still switch targets and delete earlier
    takes. The run keeps the target name and input it started with.
  - Each enabled input keeps its working gain, set by hand or by the
    gain search. While the meter runs, Measure restores it on activation
    and after an external change, even in the background. Attenuators
    and software volume controls stay at 100%.
  - Input levels come from the active PipeWire Route, falling back to
    the node when necessary. Writes run in order and carry all columns.
    Before a take or a level walk, Measure checks the Record via input,
    corrects its gain if needed and refuses to play if it cannot verify
    the setting. Each take, probe and rung records the gain and type
    of control for its capture column. The take tooltip shows the
    type even at 100%.
  - The selected target marks the input gain used by its level search
    on the Record via input. Click the mark to restore that gain.
    Moving away from it frees the sweep level. Returning to it restores
    the shared level when the rig still matches the maps. Older searches
    without a recorded gain leave the faders as before.
  - Before a partial rebuild, the sweep confirmation compares the
    Record via gain with the retained rungs and search answer, or with
    the earlier steps of a resumed search. A mismatch defaults to Cancel.
  - The Sweep Limit starts at zero for each profile and output port.
    It stays local and supports Undo. Opening the dialog leaves music
    playing with EQ. Dragging from zero plays pink noise without EQ.
    Release stops the noise and saves the level if playback reached it.
    Cancellation or the 30-second timeout keeps the previous limit.
  - Measure checks the route and level before playback, including
    repeats and rebuilds. Ordinary takes check links as fresh snapshots
    arrive. Stop reaches the player during a level walk.
  - Measure rejects truncated sweeps and short, deep dropouts. Automatic
    sweeps must rise at least 3 dB above the background and follow
    the emitted frequency over time on the selected input. If the
    impulse fails to locate a sweep, Measure tries correlation on
    the same recording. A failed search leaves the working level alone.
  - Before accepting a take or a level step, Measure also checks for
    brief losses of the sweep tone over background and filtered jumps
    in the bass. In debug runs a failed take keeps its raw recording
    across retries. The error names the file.
  - Each new take keeps its linear impulse before windowing, its time
    origin, sample rate and sweep settings in the profile and in the
    command-line result. Older takes still fit without an impulse.
  - Measure shows each take's response, impulse and cumulative spectral
    decay. An expanded take offers both a decay map and a waterfall.
    Graphs can be copied or saved as SVG or PNG and the data saved as CSV.
  - Expanded windows compare recorded responses and peak-aligned
    impulses across profiles without changing playback. Select a band
    on a map or waterfall to compare decay with each take's estimated
    background. New takes keep the microphone noise spectrum from
    the existing pre-sweep lead. Decay projects it through the sweep
    inverse and each gate. A labelled fallback uses the last 100 ms
    of the impulse when the pre-sweep spectrum is unavailable.
  - Impulse rows share a cursor by time from the peak. Each expanded
    window has its own cursor, zoom and full recording overview.
    Pictures keep the selected interval and pin. CSV keeps every sample.
  - When a sweep fails after a new rung was accepted, Measure saves
    the partial map as one undoable edit and reports both steps in a
    dialog. The recording level stays unchanged. Stop cancels the run.
    A red dashed Retry row lets the user keep every saved rung and
    resume after a seating check. The row exists only on the canvas.
  - A fresh map uses the higher peak of its two base sweeps for the
    next step. A clipped base or failed seating check stops the walk.
  - On resume the replay checks both level and response shape. It
    also catches local changes that a third-octave median can miss.
    A mismatch leaves the saved map intact and opens a dialog naming
    the affected bands or the frequency of the largest local change.
  - A level map can lower analogue input gain within the Sweep Limit.
    One repeat at unchanged output measures the gain difference. The
    pair shares a row. A rebuild just above it resumes at the lower
    gain. Measure restores the working gain when the walk ends.
  - Each rung gets a knee check against the nearest lower rung with
    at least 2 dB of measured rise. Without a detected knee the heading
    reports the last measured level and why the walk stopped.
  - The map labels the RMS change from the previous rung and flags
    changes that reverse on the next one. Both rows point to the
    shared recording. Debug WAV names include the displayed step.
  - The playback fader updates when Taste changes. Grey marks levels
    beyond the map. Red shows a shortfall and turns striped where
    the map ends. Without a map the fader has no extra marks.
    The line under the graph reports the largest shortfall, its
    frequency and the separate affected bands. Each map uses the
    chain of its measured output. The strip takes the first loss
    across matching positions, even if a later rung recovers. The
    curve and advice stay with the selected position.
  - The correction, the taste and the preamp are separate filter graphs
    on a node (hook protocol 5): a change of the taste or the preamp is
    one write, and every device that is playing hears it as the hand
    moves. A device's preamp travels with its correction.
  - A measurement no longer writes the device's EQ: it names the device
    to the hook, which keeps it bare for the sweep and then plays what
    it holds for it.
  - An edit made just before the window closes is saved, and what the
    window sent reaches the hook; a sweep the close cancels gives its
    device back.
  - A measurement killed in the middle (kill -9, a crash) no longer
    leaves its device without correction until WirePlumber restarts:
    the window clears the name it left, at its next start or, while
    open, within three seconds. The level and the mutes stay as it left
    them. A measurement is refused while another process measures.
  - Bypass takes every output raw and stays, through a change of
    output, an edit and a restart, until it is released.
  - A channel's balance is a number of the channel, not a band: a
    Balance row above its band table, either sign by hand. Profile
    schema 8; tools/convert_v8.py converts schema 7 profiles and
    packages once.
  - An export carries Safe over the channels it carries, each at its
    balance; the window's preamp, Auto or set by hand, stays home.
  - A saved profile plays on every device bound to it.
  - Both windows share one history. The Undo and Redo tooltips name
    the next action. Measure can undo and redo only edits made since
    it opened. After it closes the main window can step through the
    whole history. A drag of a band is one undo step.
  - Undo covers profile and target edits, refits, routing, microphone
    settings, calibration changes, takes and level maps. Redo restores
    a recording without playing another sweep. Deleting a populated
    target asks for confirmation in either window. Undo restores its
    correction and measurements.
  - Only clean takes are measured with: a silent, clipped or flagged
    take, or one that differs from the others where they agree, stays
    on the canvas, shown and deletable, and goes into no mean, spread
    or count -- in the window, the fit, the export and the trust score
    alike.
  - At known gains Measure can exclude several takes with weaker bass
    together. If the midrange spread blocks the comparison, it can
    try once more after individual midrange outliers drop out. A strict
    majority of the original clean takes must still agree.
  - A known change of output device or channel, microphone, jack or
    capture column releases the measurement level fader. The line under
    it names the passport and the difference. Select a probe to resume
    the search there, or a rung to repeat it and the rungs above it.
  - The AppImage includes the WirePlumber hook. Its menu entry runs
    the image after the temporary mount has gone away.
  - The command-line sweep generator and recorder use the same lead
    as Measure. The map fan reads the passport. The scatter probe
    checks each peak before repeating a sweep and keeps the readings
    of an interrupted step with their input gain when available.
  - A launch while the program is already running says so, with the
    running one's pid, instead of ending without a word.
- A reference profile and a comparison of desktop speakers (iLoud Micro
  Monitor, NUX AXON 3, Adam D3V) with and without the sub. Waiting on a
  place for the sub: a room notch of about 20 dB at 40-41 Hz.

## Planned

### Sweep level limit

- Verify the limit on hardware with a dummy load. Check stepped
  controls, delayed volume changes and loss of the device mid-sweep.
  The last PipeWire reading before playback cannot catch later changes.
- Check sweep recognition on real subwoofers and in noisy rooms,
  including the delay and passband response after realignment.
  A sweep leaking from the wrong earpiece can still pass the check.
- Test dropout detection on room recordings, especially at low
  frequencies where reflections and background noise can mask a gap.
- Compare the bare sweep with normal playback after EQ and preamp,
  using the same output gain. Check peaks, short windows, frequency
  bands and the whole sequence of sweeps. Music can help lower a
  limit. A fader position alone cannot tell what the amplifier drives
  or how much the connected transducer can take.

### Capture gain and level maps

- Field-test partial rebuilds from a search probe, a gain pair and
  the rung just above it. Check stepped input controls and recovery
  after a failed overlap. Lower gain cannot rule out capsule overload.
- Establish an independent drive reference for uniform compression.
  A loss shared by all bands disappears from the relative comparison.
- Before suggesting a Floor setting, predict the change in bass loss
  with the actual high-pass filters and Auto Preamp. Check for new
  losses elsewhere when Auto raises the level.
- A first search probe has no neighbour to draw a difference against.
  Decide whether to repeat it or use the mirror rule. Check reversal
  warnings on room measurements and real changes of device state.
- Investigate how to remeasure one suspect rung without replacing
  valid higher rungs. On Origin FL a 3.25 ms interruption in step
  (14) affected both (14) and (15) and produced an apparent 1.14 dB
  shortfall around 250 Hz. Check seating and gain before combining
  runs. The last rung has no subsequent sweep to confirm a reversal.
- Check whether scatter at the base represents the rest of the map,
  especially after a gain change (tools/scatter_probe.py).
- Decide when takes from different sittings on one canvas can be
  averaged together if the measurement conditions changed.
- Check a whole sitting against a repeatable reference for the same
  device, channel, rig and levels. On Origin, 14 of 18 takes counted
  despite a drop of over 20 dB in the bass across the sitting. Test
  both directions with a known seal and an open vent. More bass can
  also mean a covered vent. Warn about a change without diagnosing
  its cause or dropping takes. With no comparable reference leave
  the result unknown.
- Find a common level axis for carrying a map to another amplifier.
- The UMIK-2's analogue preamp over its vendor HID interface, with the
  M62 work, and only for rigs whose own chain already reaches their
  border.

### Level map reference and display

Discuss mockups on real measurements before changing the graph. On
Origin FR the step from 75.69% to 76% changed the shape by just
0.03 dB RMS while the relative shortfall near 3.2 kHz stayed around
4.5 dB. Make the last step, the loss from a common reference and
the scatter of a repeated sweep distinguishable. Keep the knee and
playback calculations separate from this display experiment.

- **Reference.** Try a per-frequency median of several quiet sweeps
  after matching their levels. Require adequate signal above noise
  and check for clipping, clicks, distortion and early compression
  independently of the final knee. A median can retain a bias shared
  by several rungs. Leave gaps where too few clean readings remain.
- **Updates.** Compare freezing the reference after enough clean
  rungs with updating it as eligible sweeps arrive. Show when the
  reference is provisional. Whenever it changes, recompute all curves
  and their numbers together, including after a rebuild or Undo.
  Check that adding compressed rungs cannot hide an existing loss.
- **Scale.** Compare taller rows on a common dB scale with one graph
  overlaying selected levels. Show small changes and large losses
  without silently clipping peaks or rescaling each row independently.
  Keep the level, step number and suspect sweep easy to identify.

Use the Origin FL click at (14) and its mirror at (15), the short
last step on Origin FR and Hane resumes with and without reseating.
Include ADAM D3V + iLoud Sub in the room from the first mockup.
Check noise, deep nulls and changes of microphone gain there.

### Measurement time and decay

- Compare decay across driver types after matching level and frequency
  response. Check how much changes with seating and the measurement rig.
- Keep the 131072-sample exponential sweep at 48 kHz as the reference.
  Time a complete session, including waits and repeats. Check any
  shorter protocol against the reference for magnitude, distortion,
  high-order noise floor, compression onset and decay. Include slow
  limiters, room noise and transport latency in the comparison.

### Integration, calibration and export

- Once a PipeWire release reports a node's loaded graph (master
  d4329600d): check the hook's half of "a node seen before its card",
  and detect another writer's graph and offer to take over or leave it,
  per device.
- Loopback calibration of an output: a REW soundcard cal per sink, so a
  take carries both the microphone's and the output's calibration.
- Frames: a canvas carries the rig it was measured on; bridge ORIGIN
  across EARS and the 711 coupler; arbitrary targets only if EARS-flat
  plus the taste fails to match an EARS-to-Harman profile.
- Hardware PEQ export: per-device capability tables, bank naming,
  multi-bank export.
- For earbud and phone EQ presets, measure the vendor's actual band
  shapes one slider at a time and use them in the fit for manual entry.
- Write-ups of what the measurements established, demo videos, a
  comparison with static AutoEq presets.
- Flathub: the submission was closed under its AI policy
  (flathub#9484); re-engage if the policy changes, or ship an own
  OSTree repository.
