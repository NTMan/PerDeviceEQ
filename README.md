🇷🇺 Читайте инструкцию на русском: [README.ru.md](README.ru.md)

# per-device-eq — measure and correct any output device, inside PipeWire

`per-device-eq` measures your speakers, headphones or IEMs with your own
measurement rig, fits a parametric EQ to the result, and applies it as an
in-node filter-graph **directly inside the real sink** — no virtual sink, no
extra node, no background process. A small WirePlumber hook re-applies the
correction whenever the device starts playing, so it survives reboot, hotplug
and Bluetooth reconnect with nothing of yours running.

On top of the per-device correction sits a **taste layer**: your personal EQ,
composed after whatever profile is active on every device -- a device with
no profile of its own included -- without ever touching the measured
profiles.

![Per-Device EQ — Main window](per-device-eq-main.png)

![Per-Device EQ — Measurement window](per-device-eq-measurements.png)

Projects like REW, AutoEq and EasyEffects inspired this one with the results
they achieve; I wanted the same correctness with more comfort, so the whole
loop — measure, fit, apply, keep — lives in one app.

How the fit thinks — the gold target it lawfully aims at, why that target
is not a straight line, and the full mathematics of the solver — lives in
[SOLVER.md](SOLVER.md). What a measurement must earn before the fit will
trust it — the score, the controlled band, and why a single sweep earns
nothing — lives in [TRUST.md](TRUST.md).

### What per-device-eq gives you

- **Built-in measurement.** Sweep generation, capture, per-capsule mic
  calibration, take averaging and a constrained parametric fit — the app is
  the instrument. No external measurement software involved.
- **Incremental takes.** Every accepted sweep is persisted the moment it
  lands. Add takes across sessions, delete a bad one, re-fit — the profile
  only improves.
- **What the rig can still follow.** The level search walks upward past
  the level it measures at and records where the rig stops delivering
  what the correction asks of it. The volume strip shades the part of
  the knob it cannot follow, the curve turns red there and calls itself
  *what you hear*. A line shows the largest shortfall and its frequency.
  Every take also stores its harmonics and its own noise floor.
- **Per output device.** Each output, together with the port it plays
  through — built-in speakers, HDMI, a specific Bluetooth headset (by MAC)
  in Headphones and in Handsfree, a card's line out and its headphone
  out — remembers its own EQ and gets it back automatically.
- **Taste, separated from correction.** Named preference layers
  ("Basshead", one per listener on a shared machine) ride over any profile
  and never flip a profile's `edited` mark. They play on every device, one
  without a profile included.
- **Honest headroom.** A shared preamp with a Safe suggestion computed over
  the *composition* (profile + taste), a live post-EQ meter, and a fit that
  lands gain-staged instead of clipping.
- **Interactive editor.** Drag bands on the response graph, per-channel EQ,
  bypass A/B, Undo/Redo (`Ctrl+Z` / `Ctrl+Shift+Z`), a trust line over the
  graph and one-click Re-fit.

---

## Requirements & install

### AppImage (any distro with PipeWire)

Grab `PerDeviceEQ-<version>-x86_64.AppImage` from the
[releases page](https://github.com/NTMan/PerDeviceEQ/releases),
make it executable and run it -- no root, no install:

    chmod +x PerDeviceEQ-*-x86_64.AppImage
    ./PerDeviceEQ-*-x86_64.AppImage

The bundle carries Python, GTK 4 and libadwaita; PipeWire's
own client tools (`pw-dump`, `pw-cat`) come from your distro,
as on every PipeWire desktop. Floor: glibc 2.42 -- Fedora
43+, Ubuntu 25.10+/26.04 LTS, and any rolling distro (Arch,
Gentoo, openSUSE Tumbleweed) qualifies by nature; Debian 13
and Mint 22 sit below the floor and are out until a
source-built-stack build on an older base earns its keep. The
build base tracks the oldest supported Fedora. The `.zsync`
file next to it is the auto-update channel for
AppImageUpdate.

**PipeWire ≥ 1.6** (the in-node `audioconvert.filter-graph` is required),
**WirePlumber**, **GTK 4** with **libadwaita ≥ 1.7**, **PyGObject**,
**PyCairo**, **Python 3**. Measuring and the live meter additionally need
**python3-numpy**, **python3-scipy** and **python3-soundfile**. At runtime
the app also calls `pw-metadata` and `pw-dump`; if either is missing it says
so on launch.

### Fedora (COPR) — recommended

```
sudo dnf copr enable mikhail/per-device-eq
sudo dnf install per-device-eq
```

This installs the `per-device-eq` launcher, the WirePlumber hook (under
`/usr/share/per-device-eq/`), and the desktop entry + icon. Start it from
your application menu as **Per-Device EQ**, or run `per-device-eq`. On first
launch a banner at the top of the window says the integration is not
installed; its **Install** button puts the WirePlumber hook into your user
session (WirePlumber restarts once). Remove everything later with
`per-device-eq --uninstall`. After that the EQ is restored automatically on
every reboot and reconnect.

### The hook outlives the package

Removing the package (`dnf remove per-device-eq`,
`flatpak uninstall io.github.ntman.PerDeviceEQ`) does NOT remove
the per-user hook: an RPM must not touch user homes, and Flatpak
has no uninstall scripts at all -- this is platform design, and
it is the same for both. Remove the integration BEFORE removing
the package (*Remove integration* in the main menu, or
`--uninstall`). If the package is already gone, the hook keeps
applying the last EQ; both installed files carry these removal
instructions in their headers:

```
rm ~/.local/share/wireplumber/scripts/90-per-device-eq.lua
rm ~/.config/wireplumber/wireplumber.conf.d/90-per-device-eq.conf
systemctl --user restart wireplumber
```

### Updating

The app hands the hook its EQs through PipeWire metadata, and an update
can change that exchange or the hook itself -- 5.1.0 changed the
exchange (hook protocol 3), 5.2.0 changed which outputs the hook serves
(protocol 4), and the next release sets the correction, the taste and
the preamp as separate graphs (protocol 5). Every change to the hook
comes with a new protocol number. The installed hook is a copy and does
not update with the package. Until it is replaced, the window's banner
reads *The hook speaks protocol 4, this app speaks 5*; its **Retry**
button installs the hook that came with the update and hands it every
device's EQ, the same as `per-device-eq --install`. Installing restarts WirePlumber once, and a
Bluetooth headset playing at that moment drops; reconnect it if it does
not come back by itself.

The next release also moves a channel's balance out of its bands
(profile schema 8). The app reads schema 8 only. If you have schema 7
profiles, quit the app and convert them from a checkout of the new
release before starting the updated app. Preview the changes first.

```
python3 tools/convert_v8.py -n
python3 tools/convert_v8.py
```

It converts every profile in `~/.config/per-device-eq/profiles` and
keeps each schema 7 file beside it as `<id>.json.v7`, which the app does
not read. Conversion preserves the channel filters and balance.
For an earlier export, `python3 tools/convert_v8.py buds.pdeq` writes
`buds.v8.pdeq` beside it. With `-n` it shows what would change and
writes nothing.

**Check AUX outputs before playback.** Version 5.2.0 could guess
positions from the order of the buses. After the update, manual
assignments remain, but those guesses become **Unassigned**. Expand
**Device** and assign each AUX output you use according to its wiring.
An unassigned output keeps Taste and Preamp but gets no device
correction, Balance or protective high-pass filter (Floor).

### Run from source

```
# Fedora; other distros ship the same tools under different package names:
sudo dnf install gtk4 libadwaita python3-gobject python3-cairo \
    python3-numpy python3-scipy python3-soundfile \
    pipewire pipewire-utils wireplumber
git clone https://github.com/NTMan/PerDeviceEQ.git
cd PerDeviceEQ
chmod +x per-device-eq.py
./per-device-eq.py
```

To install the system integration from a checkout -- the WirePlumber
hook plus the menu entry and icon (reversible; writes only under
`~/.local` and `~/.config`):

```
./per-device-eq.py --install
./per-device-eq.py --uninstall
```

### Build the RPM yourself

From the root of a checkout on Fedora -- the same build CI runs on every
push:

```
sudo dnf install rpm-build dnf5-plugins
sudo dnf builddep per-device-eq.spec
rpmbuild -bb --build-in-place per-device-eq.spec
```

The package lands in `~/rpmbuild/RPMS/noarch/`.

### Flatpak

Every release carries a bundle for x86_64 and one for aarch64 on the
[releases page](https://github.com/NTMan/PerDeviceEQ/releases):

```
flatpak install --user ./per-device-eq-x86_64.flatpak
```

It needs the GNOME 50 runtime, which comes from Flathub
(`flatpak remote-add --user --if-not-exists flathub
https://dl.flathub.org/repo/flathub.flatpakrepo`). The app itself is not on
Flathub: the submission was closed under Flathub's policy on AI-assisted
code. Install the WirePlumber hook with *Install integration* in the main
menu; the sandbox cannot restart WirePlumber, so the app shows the command
to run on the host.

---

# Measuring a device

For headphones and IEMs, use a headphone rig such as miniDSP EARS or a
711-class coupler. For speakers, use a USB measurement mic or an XLR
measurement mic with an audio interface. You can load the mic's
miniDSP/REW calibration file or Earthworks ECF directly.

Mount the device on the rig, then open the profile picker on the output
you are correcting and press **+** (New) — editing an existing profile
opens the same window on the profile's *own* device. Enter a name above
the microphone. A new profile starts with the output's named positions.
On an AUX-only device, use **+** on the **Target** card to add targets
such as FL and FR. **×** removes an empty target.

In a wide window, the profile name and **Target** stay above the two
scrolling columns. In a narrow window, **Target** follows **Output** and
stays below the header as you scroll through takes.

1. **Pick the measurement mic** in *Measurement mic* — the input the
   sweep is captured on.
2. **Select microphone inputs** under *Inputs*. Watch the live meters to
   identify each microphone. You can do this before adding any targets.
   A single checked input records every target. With several inputs,
   open an input tab and use **Assign** to add or move targets to it.
   **×** removes just that assignment. Unchecking an input keeps its
   calibration, sensitivity measurements and assignments for later.
   Each tab has its own gain and **calibration** file. **Record via**
   shows which input will record the current target. Click it to open
   that input's settings.
3. **Calibrate the sensitivity.** The button beside the gain fader walks
   that input's gain **in silence** — nothing is played — and finds the
   point where the microphone's own noise stops being buried in the
   converter's. Below it signal-to-noise is being thrown away; above it
   more gain buys nothing and costs headroom. An input with no analogue
   gain of its own, like a UMIK-1, says so under the fader and skips
   this step; one whose gain can only cut, like a UMIK-2's, is held at
   full and skips it too.
4. **Pick the device** in *Output*. Click the arrow beside the sweep
   level. Select one or more outputs to show the position controls
   below them. For example, select AUX5 and AUX6 together and press
   **FL**. Both now carry FL. **×** releases one output.
   Assignments are saved on the device and affect playback immediately,
   even when another profile is playing. The profile's targets stay
   unchanged. After closing Measure, **Undo** in the main window
   reverses a group assignment in one step.
5. **Choose a tab** on the **Target** card. If the tabs overflow, the menu
   lists all targets in the profile. You can inspect and delete takes
   even when the target has no output or microphone. Assign both before
   starting a sweep. **Sweep via** shows the output for the next sweep.
   A dash means no output is assigned. If several outputs share this
   target, choose one for the sweep.
   Measure remembers the choice for this target until you close the
   window or change devices. Playback routing stays unchanged. Each
   take and level map records the output used. The map heading
   *FL · AUX5* means target FL was measured via AUX5. Matching names
   appear only once. When you change outputs, you can add takes to the
   same target, but a new level map needs a full run.
6. **Set a Sweep Limit** using the speaker with a stop bar in **Output**.
   Music playing on the selected output keeps its EQ when you open the
   dialog. Press the handle at zero to start the 30-second countdown and
   drag slowly to the right. On the first movement, music on this output
   is muted and pink noise starts from zero with EQ bypassed. When you hear
   the volume you want, release the handle to stop the noise and save that
   level as the limit. Releasing before the noise reaches the handle during
   startup keeps the previous limit. Pressing Esc or letting the timer
   expire stops the noise and keeps the previous limit.
   The ceiling applies to all targets on this profile and local
   output port. It only limits the Measure fader. A sweep concentrates
   energy at one frequency at a time and can still damage equipment.
   Other players are unaffected.
   Near the recording ceiling, the level map can lower an analogue microphone
   gain. It repeats the last readable rung at the same output to measure the
   gain change, then continues up to the Sweep Limit if the curves agree.
   The original input gain returns when the walk ends. Rebuilding the paired
   rung measures the gain change again if needed. Rebuilding the next rung
   checks seating at the paired output once, using the lower microphone gain.
7. **Measure the level.** For each channel, try to finish the search
   and level map in one pass. Keep the earpiece in the same position in
   the coupler throughout. For speakers, keep the microphone in place
   and pointed in the same direction. The button next to Play in the
   header runs the search, then builds the map from 12 dB below the
   level it found (see *What the rig can still follow*).
   The whole rig shares one level. The fader holds it while the
   profile has a passport measured on this output, with this
   microphone and through the capture channel that hears each target.
   Without one the fader is yours, and it starts
   at the level last used for this output and microphone. A passport
   walked on another rig leaves the fader yours as well, and the line
   under it says which passport and what differs.
8. **Land about three clean takes per channel.** A green dot marks a
   clean take: the sweep was heard, nothing clipped, and the curve stands
   at least 10 dB over its own noise in most of the band. A take that is
   not clean goes into no mean, spread or fit, and stays on the list until
   you delete it. With three or more takes, one that differs from the
   others by more than 3 dB over a third of an octave, where the others
   agree, turns amber and is not clean either. The takes card shows where.
   With at least five clean takes and known gains, Measure also checks
   for two or more takes with consistently weaker bass. It excludes
   them together if a stable majority has over 6 dB more bass in each
   third of an octave from 20 to 80 Hz and midrange levels agree.
   If individual takes stand apart at 500–2000 Hz, Measure can repeat
   the bass check once without them. More than half of the original
   clean takes must still agree.
   If a whole sitting loses bass, the takes can still agree. Compare
   with a known good sitting at the same levels. Check the seal and
   the vent on the earpiece, or the microphone position in the room.
   **Between ordinary takes**, reseat the earpiece or move the room
   microphone slightly. The spread between takes tells the fit which
   frequencies to trust. Each take is saved as it finishes. Use its
   trash button to remove it.

New takes also keep the linear impulse response in the profile and
its .pdeq package. The command-line result keeps one per take too.
It is stored at the original capture gain, before microphone
calibration and windowing, for up to 20 ms before the peak and
350 ms after it (about 95 kB per take at 48 kHz). Older takes still
work, but their magnitude curves cannot recover the decay. Level
searches and maps do not store impulses.

During level search and mapping, Measure checks that the recording rises
at least 3 dB above the background and follows the sweep at several
frequencies. A weak signal can stop the run. A sweep leaking from the
other earpiece can still pass. Check **Sweep via** and **Record via**
before starting.

If Measure detects a deep dropout, an isolated sharp jump or a block
of digital silence, it stops the run and discards that sweep. The
message gives the approximate time from the start of the sweep and
from the start of the recording. For a block of exact zeros lasting
at least 2 ms within the sweep, it also gives the sample count and
duration. The check allows for quiet fades rounded to zero. Small
clicks and interruptions masked by room sound can still get through.

If the recording clips on a new rung, Measure reports the overload
and discards that rung. A clean rung still ends the map normally
when there is too little recording headroom for another step.

If a sweep fails after Measure accepts a new rung, the dialog shows
the failed step and the last saved step. The partial map leaves the
recording level unchanged. **Undo** restores the previous map.
Pressing **Stop** discards the current run.

- **Same position.** Select the red dashed **Retry** row, press the
  level button and choose **Play and resume**. If step 14 failed,
  the header shows **Step 14** throughout **Setup check** and
  **Measuring**. The check uses the output level of step 13 and
  keeps its untoched. The row marks the next step
  even after reopening the profile. It adds no data to the map.
- **Earpiece reseated or microphone moved.** Start over with no row
  selected. Click a selected row again to clear it, then press the
  level button and choose **Play and replace the map**.

The card above the takes shows the channel's mean response with the
spread band; the **EQ range** handles below it follow the trustworthy
band until you drag them, and **Bands** sets the fit's filter budget.
Close the window and the fit runs right on the main window's graph with
a per-channel progress bar, lands gain-staged (Safe preamp), and the
profile is playing. The **Auto** button above the graph re-fits after you
add or remove takes later, and the Correction card's header line says how far
the fit can be trusted and whether it is stale.

### Reading the take plots

The view switch above the list changes all take plots together.
The channel's mean frequency response stays above the list.
Expand a take to adjust its view independently.

- **Response** shows the second and third harmonics, total harmonic
  distortion and noise below the response. The header shows `THD@1k`.
  Harmonic traces stop where the harmonic falls outside the sweep.
- **Impulse** places the peak at 0 ms. Choose signed **Amplitude** or
  magnitude in **dB** relative to the peak. Set the time interval with
  **X** in the list or **Range** in an expanded window. **Full** shows the
  whole recording. In **Amplitude**, set **Y** to ±2% to inspect small
  oscillations around zero. The cursor still reads the original sample
  even where the peak goes off the graph. Choose ±100% to see it again.
- **Decay** shows each 1/12-octave band's level relative to its own level
  at 0 ms. These values are independent of any absolute SPL calibration.
  **Rise** sets how long the analysis window takes to open (0.25, 1, 2,
  4, 8, 16 or 20 ms). For bass, try 16 ms alongside the default 1 ms.
  A slower rise can reduce spectral leakage but keeps the peak in the
  window longer. Set **Time** longer than **Rise** to see slices that
  exclude the peak. **Depth** (30, 45 or 60 dB) changes only the
  display scale. The expanded window offers **Map** and **Waterfall**.

In an expanded window choose a channel and take from the first menu.
**Compare** adds a second take from this or another saved profile without
switching playback. Each window keeps its own selection. **Mean** shows
the channel's mean response alone.

The solid line is the first take, the dashed line the second. **Response**
compares the recorded fundamentals without EQ, microphone calibration or
level matching. A change in gain can shift a whole curve. **Impulse**
aligns the peaks and scales each take by its own absolute peak, preserving
polarity. **Last above** uses the same threshold for both. CSV keeps
the original sample grids and labels each series A or B.

In expanded **Decay**, the map or waterfall shows A. Point to a frequency
to plot its decay below for both takes. Use **Slice** to select a time
on the waterfall, or point at the lower graph. Click to pin. Left and
right step through time, up and down through frequency. Click again or
press `Esc` to release. Shading marks the interval during which the
peak is still inside the analysis window.

**Total** includes noise. **Pre-sweep** gives the microphone level in
the selected band in dBFS. Measure takes up to one second of the existing
lead, ending 50 ms before the detected sweep. It averages power spectra
of 250 ms Hann windows with 50% overlap. The profile keeps the spectrum
with the impulse. At 48 kHz this adds about 32 kB per take and no extra
recording time.

The dotted **Noise est.** lines predict the contribution of that
background if it stays stationary. The calculation uses the sweep
inverse and the full window of each slice. Like **Total**, it is in dB
relative to the level of that band at 0 ms in the same take. The
measured curve stays intact. A particular slice can lie below the
estimate. Overlap alone cannot establish a decay time.

**IR tail** marks a fallback when a usable pre-sweep spectrum is
missing. It uses the last 100 ms of the impulse. A late echo or tone
can raise it. Narrow bands can have too little resolution for this
estimate. The expanded CSV includes the source, measured input level
when available and both relative levels for every band and time.

In **Impulse**, point at one take to read the same time from the peak
across the list. Each row shows its nearest sample if the recording
covers that time. Click to pin the cursor. The arrow keys move it by one
sample on the focused graph, or ten with `Shift`. Click again or press
`Esc` to release it. The wheel scrolls the page.

Choose **Last above** to mark the last sample whose absolute amplitude
exceeds a percentage of the peak. Each take is searched from 0 ms to
the end of the recording, regardless of zoom. At 1% the dashed guides
sit at ±1% in **Amplitude** and at −40 dB in **dB**. A purple ring marks
the sample. A triangle on **Full impulse** shows its time even when it
falls outside the view. A later slow wave or noise can also exceed the
threshold, so this time alone cannot tell you when ringing stops.

An expanded take opens at the same pinned time. Drag the graph with
the left mouse button to pan without moving the pin. With the graph
or **Full impulse** strip focused, press `Home` to place 0 ms at the
left edge if the interval fits. Each wheel notch moves 1/48 of the
visible interval. Scroll down for later samples and up for earlier ones.

Use `Ctrl` + wheel on the **Amplitude** graph for fine adjustments
between **Y** presets. Four notches take you from ±100% to ±50%
through ±85%, ±70% and ±60%. The menu adds only the current
intermediate value. Pick a preset to jump straight to that scale.
Hold `Shift` while scrolling to zoom in time around the pointer on
the graph. On the overview strip, `Shift` + wheel works like the `+`
and `-` buttons or keys. Click or drag in the strip to move the
visible interval. The arrow keys pan while the strip has focus.
Choose a preset under **Range** to reset the interval. With the pin
released, `Esc` closes the expanded window.

Copy or save the graph as SVG or PNG. Press `Ctrl+C` in a focused
take row or an expanded window to copy the same picture as the Copy
button. The picture keeps the selected interval, vertical scale,
threshold marker and any pinned cursor. Hover marks disappear.
**Data (CSV)**
exports the response grid, every original signed sample of the impulse
even when zoomed in, or all calculated decay slices, including values
below the display range.

### What the rig can still follow

A correction assumes the rig is LINEAR: ask for 6 dB more at 60 Hz and
expect 6 dB more. Past some level that stops being true — a port
breaks up, a driver runs out of stroke, a limiter clamps — and the
prediction on screen is then simply wrong.

The level button in the measurement window measures where that begins,
and the profile keeps the answer as a **passport** for each channel,
drawn at the top of the window's right column. One press plays two
things:

* **The search.** The first probe plays at 15% or the Sweep Limit,
  whichever is lower. The search uses up to twelve probes to find a
  working level with a peak between −11 and −2 dBFS. It aims for
  −10.5 dBFS and a signal 41 dB above the background. Each row below
  the divider gives the verdict for one probe (*loud*, *quiet* or *ok*).
* **The ladder.** It starts 12 dB below the working level. Two sweeps
  at the first rung measure the scatter. The next two steps are up to
  6 dB each, then up to 2 dB each. With adaptive input gain the ladder
  can exceed twelve rungs. Each gain change adds a repeat at the same
  output level. The two sweeps share one row marked *pair*.
  The last step to the Sweep Limit can be shorter. If two levels round
  to the same percentage, the map shows decimals to tell them apart.
  The loudest rung appears at the top. **Δ** is the RMS change in
  response shape in dB from the rung below, after removing the overall
  rise. Even above the knee a short final step can look flat. The base
  row shows the scatter of its two sweeps.
  **!** marks a change that reverses on the next step. A click in one
  recording can affect both rows. Hover over either row to see which
  step to check. The mark alone leaves the data and the knee unchanged.

*Knee at N%* names the recorded rung just below the first one that
failed the knee check. Each rung is compared with the nearest lower
rung that gives at least 2 dB of measured rise. Smaller losses can
already be visible in the rows. If no knee is detected, the heading
shows how far the walk got. Hover over the channel, icon or percentage
to see why it stopped, if recorded. Where a knee sits below the
search's level, takes are recorded a 2 dB step under it. While a
passport gives a level, the fader shows it and cannot be dragged, as
long as the passport was walked on the rig in the window. Walked on
another output, with another microphone or through another capture
channel, it gives the fader back, and the line under the fader says so
until the walk is made again.

To repeat part of a run with the same setup, select a row and press
the level button. Measure repeats the selected rung and all higher
rungs. Even the first rung reuses the original search result.
Selecting a search probe resumes the search from that step.

Measure repeats the highest rung you keep and checks both level and
response shape. A dip can move within a third of an octave without
changing the band's median much. Measure also checks for a rise or fall
across at least 1/12 octave after removing the overall level shift.
Each point must exceed both 1 dB and three times the scatter at that
frequency. If the check fails, the dialog lists the affected bands or
the frequency of the largest local change. The saved map stays unchanged.
If you moved the earpiece or microphone, clear the selection and start over.

What the editor does with that map:

* **The volume slider above Correction** controls the system volume of
  the selected output device. It looks like an ordinary slider without
  a level map. **Red** starts where the output first falls short and
  continues to 100%. **Grey** means the map ends before any loss was
  found. **Striped red** means the output already falls short and the
  map cannot tell how much worse it gets. Hover over the slider to
  see both limits in percent. The slider uses the earliest limit
  across matched outputs. The graph and the line below it follow
  the selected position. Each map uses the EQ on its own output.
  A different device name or output breaks the match. For an older
  map with no output name the position must have exactly one output.
* **The green curve** (*predicted*, visible with the eye button) turns
  red at the affected frequencies and becomes *what you hear*. Beyond
  the last measured level for a frequency it keeps the last known loss.
* **Marks under the graph** show the thirds of an octave involved.
* **A line under them** shows the largest shortfall and its frequency.
  It lists up to three affected bands, or gives their count if there
  are more. For bass loss, move Floor and watch how the curve changes.

All of that is read at the level the rig actually RECEIVES, which is
not the knob: the correction, its preamp, the floor and the taste layer
all stand in between, and they are a curve rather than a number. A
frequency lifted 10 dB against a preamp of −10 gets exactly what the
sweep gave it; two octaves up it gets ten less.

### The Floor

The **Floor** is a high-pass under the correction: the answer to a
woofer asked for excursion it does not have. Sweeping it, everything
above follows the handle live — the strip's shading, the curve, the
marks and the line — so the trade is visible while it is made.

The floor is kept in the device's profile. On `Default (no EQ)` or a
built-in profile, pressing it makes a copy of the profile, as a band
edit does (`Custom EQ` from Default), and the original stays as it was.
Undo takes the copy back.

Two things about it are worth knowing before reaching for it.

**With Auto preamp on, a floor buys no volume.** Auto follows the
chain's own peak, so cutting the floor higher frees headroom that Auto
immediately hands to the neighbouring bands: the marks do not clear,
they climb. On one small ported monitor here, cutting to 40 Hz doubled
the marks and cost thirteen points of safe level; the same floor with
the preamp held fixed took the safe level from 70% to 95%.

**And a floor cannot fix what the rig has not got.** Where the marks
say a band is short, the choices are to ask for less of it — a floor,
or less volume — or to give that band to something that can play it.
The tool does not choose; it shows what each choice costs.

### What the map does not cover

* **It belongs to a CHAIN, not to a transducer.** The knob is measured
  through one amplifier; the same earphone on a weaker one reaches a
  different level at the same percentage, and the map does not
  transfer. Re-run the level search after changing amplifier, sink, or
  the card's own analogue level.
* **A rig standing AT its border reads unstably there.** Three walks of
  one earphone differed by 1.5 dB below 30 Hz with nothing at 1 kHz —
  a seal's signature rather than a driver's. That is one specimen; the
  other in-ear rigs tested never showed it, but neither did they reach
  a border at all.
* **Above the loudest rung it says nothing** when the capture stopped
  the walk rather than the rig. That is the grey stretch, and on three
  of the five rigs tested here it is where the walk ended. It is left
  grey on purpose: a speaker past its border makes a noise, an earphone
  past its border may not come back, and on a TWS the modest amplifier
  is itself the protection.
* **Every rung but the first is one sweep.** The first is played twice
  and its scatter judges the rest. Over Bluetooth one rung once came
  back 0.78 dB down across a few dozen hertz that two other runs did not
  see. On a wired Origin, an interruption at step (14) also changed
  the difference at (15). A reversal is reason to check the sweep
  shared by the two steps.

### Speakers with a UMIK

Measure at the listening position with the mic at ear height. miniDSP
ships two calibration files per unit and they are not interchangeable:
each corrects the capsule for ONE incidence angle, and the difference
lives in the treble, where the capsule stops being omnidirectional.
This flow drives one speaker per sweep, so for a stereo pair point the
mic **at the active speaker** and load the **0°** file: the direct
on-axis sound is what the correction acts on, and 0° is the curve
measured individually for your unit. For a multichannel rig point the
mic **at the ceiling** with the **90°** file: with speakers all around
there is no on-axis to aim at, and a vertical mic meets every
horizontal arrival at the same 90°, one geometry for every channel.
Below the room transition (roughly 200 Hz) the files coincide, so none
of this matters for bass. "Reseat between takes" still means moving
the mic a hand's width around the seat.

A UMIK-2 has an analogue preamp, but only miniDSP's tool for Mac and
Windows reaches it: both capture controls Linux sees sit after the
converter and can only cut, so the app holds them at full. Its
calibration file is computed for the factory setting of +18 dB, and
moving the preamp moves the sensitivity the file states.

### Taste: your EQ over every device

The **Taste** card holds your preference EQ layers: named, hand-dialed EQs
composed after the device's correction on *every* device. Its button shows
the active layer and opens **Preference EQ layers**, where **+** makes a
new layer, a click switches to another — handy when two people share the
machine — the pencil renames and the cross deletes; **No layer** turns the
taste off. Unfold the card to edit the active layer: the same graph and
band table as the device's. Layers never modify the measured profiles, and
the headroom hints account for the composition, so a bass shelf on top
cannot clip behind the meter's back. The active layer plays on every
output where the sound leaves PipeWire — a sound card, or a network sink
such as AirPlay — one with no profile of its own included, and a change
reaches all of them at once.

### Everyday use

- **Output picker:** with the pin pressed, as at every launch, the window
  follows the system's default output; release it to stay on the output
  you pick. Ports of a card's other profiles are listed too, and picking
  one switches the card to that profile. Only outputs where the sound
  leaves PipeWire are listed: a filter-chain or a loopback passes it on
  to one of them, and a correction there would play on top of the
  device's own. A null sink is not listed either. When the default is
  one of these, the window still follows it and shows it as it is, with
  the Correction card unavailable: there is nothing to correct on it.
- **Profile picker** (the button in the Correction card's header): switch the
  profile bound to the current output and port; **+** measures a new one,
  the folder icon imports a profile shared by someone else, and each row
  can be duplicated, edited or removed. `Default (no EQ)` means no
  correction of the device's own: the taste and the preamp still play on
  it, the floor does not.
- **Bypass** in the header bar takes PerDeviceEQ off every output: the
  correction, the floor, the taste and the preamp. Like the taste, it is
  the listener's, not a device's: a change of output, an edit, another
  profile and a restart leave it pressed, and only the button releases
  it. The hook keeps it as well, so the sound stays raw with the window
  closed and after a reboot. Use it to A/B against the raw sound, or to
  switch the correction off without removing the integration.
- **Preamp:** **Auto** gives each device its Safe value, the largest boost
  of its composed curve turned into a cut; changing the number switches to
  one manual value for every device.
- To copy an EQ graph, point at **Correction** or **Taste** and press
  `Ctrl+C` without clicking. When the pointer is away from both graphs,
  the shortcut uses the open card with keyboard focus or the only open
  graph. Text fields keep their normal copy command. To save a file,
  click the save button above the graph and choose **Vector (SVG)** or
  **Image (PNG)**. The file name includes the selected extension.
- **Tune by hand:** drag a point on the graph to move a band, click empty
  space to add one, right-click to remove; or edit the table. Hand edits
  release **Auto** and mark the fit `edited`; pressing **Auto** re-fits
  and asks before discarding them. Prefer making taste adjustments in the
  **Taste** layer, not in the device correction: corrections stay
  measured, and every device keeps sounding equally right.
- **Correction** has one tab per profile target, including targets with
  no output. **+** adds a target and **×** removes an empty one. A direct
  edit on **Default (no EQ)** creates **Custom EQ** with FL as the first
  target. To start with a different target, choose it with **+**.
- Expand **Device** and select one or more outputs. In the row that
  appears below them, choose **FL**, **FR** or **⋮** for more positions.
  The change takes effect immediately and stays with the device when
  you switch profiles.
  **×** clears one output. For several, use **⋮ → Unassigned**.
  **Esc** clears the selection. Named speakers start at their own positions.
  Assign AUX buses according to their wiring. A single curve
  plays on every assigned output. With multiple curves, each position
  uses its matching curve. Unassigned outputs keep Taste and Preamp and
  skip the device filters, balance and protective high-pass.
  **Undo** and **Redo** follow the device and port you changed, even
  if you have since selected another output or profile.
- **Balance:** the row above a channel's band table is its level
  against the other channels. The fit sets it when every channel was
  measured through one capsule with one calibration, bringing the
  louder channels down to the quietest, and it can be changed by hand
  either way. The channel's curve on the graph includes it; it has no
  point of its own there.

---

## Command line

```
./per-device-eq.py --list-sinks      # list sinks (default marked with *)
./per-device-eq.py --list-sources    # list capture sources
./per-device-eq.py --list-profiles   # list profiles and their device bindings
./per-device-eq.py --inspect NAME    # dump a sink's params (node.name)
./per-device-eq.py --apply           # send every bound device's correction, the taste and the preamps to the hook now
./per-device-eq.py --install         # install the hook + desktop integration
./per-device-eq.py --uninstall       # remove the hook + desktop integration
./per-device-eq.py --bridge A B      # the measured delta between two profiles of one device on two rigs
```

`--bridge` writes to `bridge-out/` unless `--out DIR` says otherwise;
`--published CURVE` adds a trusted curve of the same device, in freq/dB
text, to check B against.

## Files

| Path                                                             | What                                                                     |
| ---------------------------------------------------------------- | ------------------------------------------------------------------------ |
| `~/.config/per-device-eq/profiles/*.json`                        | your profiles (bands, takes, fit metadata)                               |
| `~/.config/per-device-eq/preference-layers.json`                 | the taste layers and which one is active                                 |
| `~/.config/per-device-eq/bindings.json`                          | per device (`node.name#port`, or `node.name` for a node with no card): its profile, and which profile channel feeds which of its own |
| `~/.config/per-device-eq/ui-state.json`                          | the preamp mode and its manual value, and which of the Device and Taste cards are open |
| `~/.config/per-device-eq/favorites.json`                         | the built-in profiles pinned to the picker                               |
| `~/.config/per-device-eq/mic-profiles.json`                      | measurement microphones: the source and jack they match, each capture channel's calibration and working point |
| `~/.config/per-device-eq/measure-state.json`                     | per output: the last microphone used and the last level that measured it well |
| `~/.local/share/wireplumber/scripts/90-per-device-eq.lua`        | the persistence hook (a static script, installed verbatim from the repo) |
| `~/.local/state/wireplumber/per-device-eq`                       | the hook's table, written by the hook: each device's correction with the preamp it plays, or an explicit nothing, and the listener's record `@listener`, the taste and the preamps; read at startup only if it carries the hook's protocol |
| `~/.config/wireplumber/wireplumber.conf.d/90-per-device-eq.conf` | loads the hook and creates the `per-device-eq` metadata object           |
| `~/.config/per-device-eq/export-targets/*.json`                  | your own export targets (see below); never created by the app, read if a hand makes it |
| `profiles/clean.json`, `/usr/share/per-device-eq/profiles/`      | built-in / system profiles                                               |

### Export targets of your own

The export wizard's list of targets is built-ins plus JSON drop-ins from
`~/.config/per-device-eq/export-targets/`. The app never creates that
directory; make it and the wizard reads it.

One file holds one target object or a list of them. A target needs an
`id`, a `name` and a `writer` from the set the wizard knows
(`pdeq`, `parametric`, `graphiceq`, `poweramp`, `fixed`), and may carry
`ext`, `note`, `max_bands` and `presets`. **A drop-in whose `id` matches
a built-in replaces it in place**; new ids are appended in filename
order. A malformed file or entry is skipped with a line on stderr rather
than taking the wizard down.

That is the seam for a player we do not ship a target for, and for
overriding one we do ship when a particular receiver has its own habits.

```json
{ "id": "my-player", "name": "My player", "writer": "parametric",
  "ext": ".txt", "max_bands": 8,
  "note": "eight bands, no shelves" }
```

## Development: audit tools & tests

The `tools/` directory contains the measurement/clipping audit toolkit; the
development plan lives in [ROADMAP.md](ROADMAP.md).

| Tool                      | Purpose                                                                    |
| ------------------------- | -------------------------------------------------------------------------- |
| `perdeviceeq/pde_audit.py`| shared RBJ biquad library, clip statistics, demo profile                   |
| `tools/audit_peaks.py`    | peak / clip counter for float32 captures                                   |
| `tools/audit_headroom.py` | pre-EQ capture × profile → post-EQ peak, clip count, recommended preamp    |
| `tools/make_fixtures.py`  | deterministic clean/hot-master test fixtures (seed-pinned)                 |
| `tools/convert_v8.py`     | converts schema 7 profiles and packages to schema 8, once (see *Updating*) |

### Capturing audio for audits

The sink monitor taps **pre-EQ** in the in-node topology, so a capture shows
what *enters* the EQ; `audit_headroom.py` computes what *leaves* it:

```
pw-record -P '{ stream.capture.sink = true }' \
          --target <sink-name> --format f32 capture.wav
```

`--format f32` is mandatory — integer formats destroy over-full-scale peaks
at write time, and those peaks are the whole point of the audit. Real
captures (including copyrighted material) belong in `tests/fixtures-local/`
(gitignored), never in the repository.

### Debugging takes and level searches

Start the app with `env PDEQ_DEBUG_RAW=/tmp/pdeq ./per-device-eq.py`.
In `007-FR-take01.wav`, `007` is the order of acceptance in this session
and `FR-take01` matches the target and row in Measure. The untouched capture
is `007-FR-take01-raw.wav`. Hover over the row header to see the file name.
Rows include takes already in the profile.

Deleting a take keeps both files with a `-discarded` marker. Delete, Undo
and Redo update the row numbers in the current session folder. The prefix
stays fixed. Earlier session folders stay untouched.
If the app rejects a sweep, it prints the raw path to stderr, for example
`rejected-007-FR-take01-raw-02.wav` for the second failed attempt.
Retries preserve these files. The single-channel command-line runner keeps
`take01.wav` and `raw01.wav`.

Each level run gets a separate folder.
In `walk01-FL/016-rung-step14-0.33963627719329953.wav`,
`016` is the capture order in this run and `step14` points to row (14)
on the graph. The last number is the requested output level (about 34%).
Search probes (`search`) and map steps (`rung`) get their own rows. Base
repeats (`scatter`), gain changes (`overlap`) and seating checks (`seating`)
share the number of the row they repeat.
The app writes all recorded channels before analysis, so a rejected
sweep remains available. A retry gets a new folder.

### Tests

```
python3 -m pytest tests/
```

Fixtures are generated on the fly by `tests/conftest.py` — deterministic and
seed-pinned, so no binary test data is stored in git.

The hook has tests of its own: `tests/test_hook.py` runs
`wireplumber/90-per-device-eq.lua` against a fake WirePlumber
(`tests/hook_harness.lua`) and needs a Lua interpreter (`lua`); without one
that test is skipped.

## Known issues

- **Volume drop after enabling EQ -- fixed in PipeWire 1.6.8.** On sinks
  with hardware volume, the first volume change made *after* an in-node
  EQ was active could collapse the real output level while the reported
  volume looked correct: the filter-graph ate the softVolume/softMute
  properties instead of passing them through, so channel volumes applied
  twice, in hardware and again in software. Fixed upstream in **1.6.8**
  (<https://gitlab.freedesktop.org/pipewire/pipewire/-/work_items/5344>);
  on 1.6.7 and older, set the volume before enabling the EQ, or
  `systemctl --user restart wireplumber`.
- **Two identical cards can swap profiles.** Two units of one model may
  report the same serial, and WirePlumber names them `...-00` and
  `...-00.2` in the order it sees them. A profile is bound to that name,
  not to the USB port, so if the cards appear in the other order (after a
  reboot or a re-plug) their profiles swap. Binding to the USB port would
  tie a profile to the socket instead, and moving a card to another port
  would lose it; this app chose the first.
- **Installing or updating the hook restarts WirePlumber**, and a
  Bluetooth headset playing at that moment drops. Reconnect it if it does
  not come back by itself.
