# HIG pass -- charter and worklist

## Charter

The reference is not taste, it is inventory: the libadwaita
widget gallery (Adwaita Demo) and the GNOME core apps --
Settings, Calendar, Files, Calculator. The method is to borrow,
never to invent: every control in this app gets a verdict,
either `borrowed(<source>)` naming the pattern it copies, or
`self-made -> replace` naming the gallery widget that should
stand there instead. When the two of us disagree, a screenshot
of ours next to the reference decides.

## Rules earned in the field (design rounds of the .pdeq sprint)

1. `linked` means facets of ONE control -- undo/redo, spin
   plus/minus. Two independent verbs never share a pill.
2. An action group under a list sits LEFT, in one box, flat or
   raised as rule 3 says; grid cells are not alignment.
3. `flat` lives where a structured container teaches the
   pattern -- header bars, toolbars, grids of uniform targets.
   A lone button with a long label needs its background;
   Calculator is the precedent that dropping flat is not a sin.

## Worklist

Verdicts below are provisional, read from the code by someone
who cannot run the GUI; [Mikhail] marks the items where the
deciding eye must be yours.

Since these rounds several of the widgets they judged have
changed or gone (checked against the code on Oct 14). The sink
dropdown is a two-level menu button, ports grouped by card. The
FL / FR selector is the shared tab row (`chantabs.py`), linked
only when there is more than one tab. In the measurement window
the ComboRows became action rows with flat menu-button
suffixes, the Capsules row is gone, and one calibration row
serves the capture channel in view; the ring, its Gtk.Grid
transport and the left-edge fader are gone too -- the fader is
a row under Output. The profile name is a single-line entry above
the microphone. In a wide window the name and Target card stay
above the rig and the measurements respectively. In a single column
the same card follows Output and stays visible while scrolling takes.
The header shows status in the centre and level search, Play and Stop
on the right. A tooltip supplies any missing detail. The entries below
keep their verdicts as history.

- Header bar: undo/redo linked pair -- borrowed (HeaderBar
  history pattern). Sink dropdown + pin toggle: [Mikhail]
  compare against Adw.SplitButton and the Settings device
  pickers; is the pin discoverable?
- Device card / Taste card shells: SETTLED (the pickers-vs-
  Sound round). Settings' row is flat because the row IS the
  control -- one action per strip; our header multiplexes two
  (collapse + pick), and the GNOME grammar for a multiplexed
  header is the expander row: arrow at the end, the whole strip
  toggles, suffix controls keep their own clicks.
  CollapsibleCard already carried that grammar; the one delta
  was chrome, and the header pickers now wear flat in-row style
  (the suffix idiom). Raised was never a sin -- Sound's own
  Test... button is raised -- it was compensating for the wrong
  container. Ratchet: the card header is a structured container
  for rule H3 (css card-header -> in_bar). The graph stays in a
  card, not a boxed list -- too wide, deliberately.
  [Mikhail] confirm by screenshot.
- FL / FR selector: linked ToggleButtons of equal size --
  borrowed (segmented control; rule 1 satisfied, uniform grid).
- Band table: SETTLED (the table-of-controls round). The
  dense grid stays, a deliberate exception -- density is the
  point, and EasyEffects is the libadwaita-world precedent for
  exactly this widget. Two clarifications made it easy: HIG
  flatness is about buttons and pickers, never about entry-like
  controls (spins carry chrome by nature, like Sound's own
  sliders), and Settings' Search list IS a table of controls --
  its grammar, state then a vertical separator then the action,
  is borrowed verbatim: the band row now draws a separator
  between On and the delete blade.
  [Mikhail] confirm by screenshot.
- Band actions row (Add band / Replace bands from file): raised
  icon+label buttons, left in one box -- closed by rules 2 and
  3 this sprint. Reopened round four on new field evidence: once
  the pickers went flat everywhere, the pair stood as the last
  chrome on the card. Verdict: not naked flat (rule 3 holds) --
  the box declares the toolbar class and the buttons declare
  flat themselves (round five: the stylesheet's own flattening
  was not trusted alone). The auditor's ratchet: the toolbar
  class counts as a bar. Round six (Nov 10): the toolbar was a bar
  to the auditor and nothing on screen -- its one visible trace, a
  6 px padding, set the first outline off the column's edge (H11)
  -- and the GNOME HIG (Buttons) says that outside header bars a
  button carries an icon or a label, not both. Verdict: icons
  only, flat like the rows' delete buttons, the names in the
  tooltips; no toolbar. The add buttons of the tab strips, here
  and in the measurement window, took Text Editor's New Tab icon
  (tab-new-symbolic), so a card's + is the band table's alone.
- Freq header (Nov 17): a label like its neighbours, flush with
  the fields' edge, and the sort an icon button
  (view-sort-ascending-symbolic) at the column's right end, in
  the Tab walk with the header row -- his layout. The word was
  the face of a flat button, which shows no outline until
  hovered: the eye read the word, set in by the button's padding
  (10 px on libadwaita 1.5, about 17 on his screen), while H11,
  which reads a control at its outline, saw a straight column.
  And the button was in no stop of the Tab walk.
- The band table across a rebuild (Nov 17, his finds): a sort, an
  add or a delete rebuilt the whole grid and destroyed the control
  under the hand -- GTK sent the focus to the walk's first stop,
  the Balance, and the pointer resting on the sort lost its hover.
  The Balance, the header and the actions are now built once; a
  rebuild replaces only the band rows, and a hand in a row gets
  the same field of the same band back -- a deleted band's row
  passes it to the row that took its place.
- Eye toggle (measured curves): icon-only flat in a card corner.
  [Mikhail] against Calendar's icon buttons -- fine as is?
- Preamp spin + Auto: linked pair -- borrowed (facets of one
  value; rule 1).
- Profile picker popover: list rows + Import + pin.
  [Mikhail] against Files' popover lists and Settings' boxed
  lists; row affordances (hover chrome, chevrons) to check.
- Export wizard: Adw.NavigationView, PreferencesGroup rows,
  SwitchRow / ComboRow / SpinRow -- borrowed throughout; the
  one-page picker rule (no scrolling on defaults) holds as of
  this sprint.
- Dialogs: Adw.AlertDialog everywhere -- borrowed. Audit the
  button labels against HIG verb rules (no Yes/No, name the
  action).
- Measurement window, round one (three field findings):
  the Takes fold snapped while the main cards breathe -- a
  self-made per-row visibility toggle where the borrowed
  grammar is the Revealer; it now folds through the same
  200 ms slide as CollapsibleCard, and its face declares
  card-header for rule H3. The calibration buttons read set
  and unset apart at a glance: a chosen file wears its capsule
  letter, a check mark and its name, with the path and the cal
  sha16 in the tooltip -- the same fingerprint the rig block
  records. The mic pickers stay Gtk.DropDown with native
  chrome: this is a form body, not a row-as-control, and flat
  here is exactly what rule H3 exists to catch; the settled
  TARGET is row grammar -- Profile name, Measurement mic and
  Calibration as one boxed group -- in a dedicated round.
  Round one confirmed in the field (fold, walls, cal marks,
  EQ range in sight).
- Measurement window, round two: the mic and calibration
  blocks join the Profile name row's grammar -- AdwActionRow
  with title and subtitle, the dropdowns and cal buttons as
  flat suffixes, exactly the Sound-settings shape the
  round-one verdict named. The auditor's ratchet: Adw rows
  join _BARS as the second legal home for flat chrome (a
  suffix inside a boxed row IS the row's own control).
  Field verdict: revised -- the wide suffixes crushed the
  title column into hyphenation (Calibrat-ion is the tell),
  and GtkDropDown ignores the flat class, so the pickers
  kept their chrome. The _BARS ratchet stands.
- Measurement window, round three: Sound's actual grammar is
  the ComboRow -- the row IS the picker, flat by birth, the
  selected value ellipsized by the row itself. Measurement
  mic and Capsules become AdwComboRows; Calibration becomes
  one ActionRow per capsule with the state in the subtitle
  (check mark and file name, or "runs raw"), a flat
  Choose/Change button as the suffix, path and cal sha16 in
  the row tooltip. No suffix is ever wider than its title
  again. Confirmed in the field on both rig shapes: the
  stereo E.A.R.S renders L and R calibration rows, the mono
  UMIK-1 a single Mono calibration row; the vertical cost was
  accepted, the column had the headroom. The bench's answer
  to "may one row hold several picker controls": the HIG has
  no such ban. The rules that actually bit were narrower --
  a ComboRow IS one choice by construction (the row is the
  control), and a suffix must never out-grow its title. Two
  modest suffix controls in one ActionRow stay legal (Sound's
  own rows carry a control beside a button); our split was
  width plus the Capsules warning earning a subtitle of its
  own, not a prohibition.
- Measurement window, rounds four and five (field review): the
  ring's transport hung centered BETWEEN the column axes -- the
  center now lives on a real Gtk.Grid, two column axes shared
  by mic icons, capsule pickers, play and stop (mono keeps the
  centered pair). The card's macro layout follows the field
  spec: the volume fader holds the card's left edge at ring
  height, the auto-level button joins the status line (its lead
  bin size-grouped with the fader), and ring plus status center
  together in the space right of the fader -- one axis, no
  card-versus-ring drift. And an empty fold promises nothing:
  the chevron is born hidden, arrives with the first take and
  leaves with the last (round five caught the fresh-session
  gap the refresh path missed).
- Toasts vs status labels: the wizard uses both. [Mikhail]
  decide the rule: toasts for outcomes of actions, labels for
  standing state?

## The auditor

Three tiers, honestly delimited. Tier one is the GATE:
perdeviceeq/hig.py holds mechanical rules that run
deterministically over a widget tree -- each finding names the
rule, the path, and a suggested replacement.
tools/hig_audit.py walks the LIVE widgets under a display
(xvfb in CI); the rules themselves are pure dicts-in,
findings-out and stay under test with no GTK in sight. Tier two
would be EVIDENCE: a CI screenshot rig rendering each surface to
PNG artifacts, so every merge request carries pictures and a
pixel diff flags unintended drift. It does not exist yet; the
Tests lane runs tier one only. Tier three is JUDGMENT: taste calls like dense-grid-vs-rows have no
mechanical judge -- GNOME reviews Circle apps with human eyes,
and so do we. The tiers connect by a RATCHET: every judgment
call this file settles gets minted into a tier-one rule, so the
gate grows stricter with every dispute instead of re-arguing it.

Rules on the floor today: H1 linked means one instrument --
facets of one control, or one value control with its
ToggleButton modifiers (the --window round's verdict; a spin
with its Auto, a picker with its follow pin), where a menu
button that shows a word counts as the value control and an
icon-only one as an action -- and, the letter of the libadwaita
style-classes doc, a linked box carries no spacing;
H2 an action group takes a place, and fill is not one: a
stretched group is always a finding, centring is one only for
worded groups (an icon cluster such as play and stop may stand
centred), and a vertical box of buttons is a menu, not a group;
H3 flat needs a structured container; H4 an icon-only button
describes itself; H5 spacing comes from the grid 0, 3, 6, 12,
18, 24, 30, 36 -- multiples of six with 3 for tight pairs, so 42
or more is a finding even on the six -- read from Gtk.Box
spacing and widget margins, not from Gtk.Grid spacing; H6 dialog
buttons name the action; H7 prose belongs to a card, a boxed
list, a dialog, a bar, a banner or a toast, at any depth inside
them (About's own Troubleshooting page sets its paragraph loose
in a dialog page): a label of more than 40 characters loose in a
bare column is a finding, headings and titles excepted; H8 a label dresses from the type scale (the
wardrobe: title-1..4, heading, caption, caption-heading,
dim-label, numeric, monospace, accent, the stock colors,
chantab-count --
anything else on a GtkLabel is a hand-rolled style and a
finding; the toolkit's own dress -- .title/.subtitle of Adw
rows and AdwWindowTitle, EntryRow's floating .dimmed title,
.body/.description of group headers, heading levels, GtkScale's
value position -- is the toolkit's business and exempt, and the
app stylesheet's state trio done/warn/bad on the channel tab's
count is sanctioned, and the cal cloud's pill with its three moods
joined by name after the ratchet accused its own birth; the
first live run taught both); H10 the list
dresses evenly (the architect's law from the cal-cloud round:
information fills the interface uniformly -- a row hoarding
text against its own sisters is cramped and must decompose or
shed its noise to the tooltip; the jurisdiction is the row's
OWN population, so the uniformly verbose archive is uniformly
clean: a row is a finding when its subtitle runs to more lines
than its sisters' most common count, or its text past the larger
of twice their median length and the median plus 80 characters);
H11 a grid column has one left edge: the cells of a column
that start at its left (halign start or fill, a filling label
with its text at the left) start at the same place to the eye,
the one most of them keep -- a control at its outline, a label
at its text, a box at its first child through the box's padding
-- or the column reads crooked whatever grid each margin is on
(minted by eye on the Balance row, its label 12 px in over a
column whose header and dropdowns start at 0, and on the Add
band row, its outline 6 px in on a toolbar's padding);
H12 one scroller per axis: a scroller inside another one of the
same surface that scrolls the same way is a double scroll -- the
wheel moves whichever the pointer is over (minted on the
measurement window, where the passport's own scroller took the
wheel from the right column's, the second scroller to nest there;
a text area with its own scroll in a scrolled page is the same
thing, and the architect has seen it in no GNOME app -- About
shows a long text as part of its page, Legal, or as the page
itself, Debugging Information); a popover and a dialog are
surfaces of their own;
H9 the Tab walk
must round the room -- the audit
presses Tab itself, and a walk that repeats a stop without
returning to its first is a trapped subset (born from the
field's play -> auto-level loop; a custom jump without a
forward neighbor is the classic cause); a walk that reaches
none of the window's stops is a finding, and a window that
cannot be walked -- not shown, not the active one, taking no
input, a dialog still in it -- is the audit's own failure and
says so (both windows had been walked where Tab goes nowhere,
and passed; and in a window that is not active Tab sticks on
the first row of a list, which an Alt-Tab during a run reported
as a trap). H1-H3 are the .pdeq sprint's earned rules; H4-H6 are the
HIG's own letter. Run: `xvfb-run -a python3 tools/hig_audit.py
--peq-view` for the band card alone, `--window` for the whole
house: the main window in both channel costumes, the measurement
window in both its layouts, narrow and wide, the command dialog,
About, the export wizard with every preview, the cal history.

## The manual half

The half the floor cannot read. Each line carries its evidence
or names its sitting; settled sittings get minted above, the
same way rounds do.

- [x] Spacing and margins -- enforced house-wide by H5 under
  the CI ratchet (Tests lane, step seven).
- [x] Symbolic icons only -- the registry greps clean: every
  icon name in perdeviceeq/ and data/ ends in -symbolic (two
  multiline call sites verified by eye: pan-down, go-next).
- [x] Responses name the action -- the inventory: Cancel,
  Delete, Play sweep, Play and rebuild, Play and resume, Play
  and replace the map, Import, Install, Re-fit, Move, Remove.
  The first-run modal with Not now and Quit became the hook
  banner (Install, Retry), and Update/Reinstall integration
  became the main menu's Install and Remove integration. One
  word is OPEN below.
- [x] Dialog against popover -- pickers ride popovers,
  confirmations ride alerts, focused surfaces (command, cal
  history, export) ride Adw.Dialog; the transient/focused
  split of the HIG.
- [ ] Esc and defaults -- the alerts that ask set a close
  response and a default, and the seven single-Close
  acknowledgements rely on the stock close response, `close`,
  which their one response carries; Adw.Dialog closes on Esc by
  stock. Open: the Import confirmation (Cancel / Import) sets no
  close response.
- [x] About -- version pinned by test_version_sync, links
  follow the renamed repository, GPL-3.0, icon by app id.
- [x] Acknowledgments say Close -- the architect's word: every
  informational alert answers a single Close, response id
  matches the stock close-response so Esc lands on it, and
  Enter does too (a default on all twelve sites; ten had
  none before this sitting).
- [ ] The drawings introduce themselves -- every DrawingArea
  in the tree carries an accessible label: per-channel output
  meters, the overlaid responses, take curves, the EQ range,
  the EQ curve, band color dots, the export residual. Open: the
  passport canvas (`ladder_area`) has none. The speaker ring is
  gone.
- [x] Width appetites, the sweep's verdict: data-fed labels
  yield (take-row metrics ellipsize, tooltips carry the full
  passport), the CLAMP owns content width so a wider window
  rightly changes nothing -- and the repeated foreign-rig mark
  left the rows entirely: rows sharing one rig share ONE
  full-width ListBox section header, the palette's word for
  several rows under one dictionary value; the native rig
  stays headerless.
- [x] Focus order, from the field walk, all three verdicts:
  the ring's Tab speaks the pult grammar (speakers, capsule
  map, transport -- groups survive surround); the auto-level
  rides SECOND, right after the fader, by the architect's word
  -- the widget keeps its settled home, the jump is
  focus-only, backward included; and the band grid reads as
  written -- type, freq, gain, Q, on/off second to last,
  delete -- through the same grammar walker, now a module
  (focus.py) both instruments share. Geometry proposes, the
  grammar disposes. Amended by the field once already: the
  first cut lacked a FORWARD neighbor on the ring's exit and
  looped play -> auto-level; neighbors now cover both exits,
  and the loop class is H9's to police. Amended by the field
  twice: the forward neighbor's first aim skipped the takes
  list (a wrap can be round and still wrong), so the ring now
  hands the takes card, and H9 grew a coverage half -- a full
  wrap must have visited every reachable stop. Since then the
  ring and its Tab walk are gone with the ring: the band grid is
  focus.py's only user, and the fader's jump to the auto-level
  button is a key handler in measure_window.py.
- [x] The costume floor -- converted from a read to a rule on
  the architect's word ("I do not trust eyes"): H8 polices
  every label's size and style against the type-scale wardrobe
  under the CI ratchet. The words themselves -- case,
  terminology -- stay the author's pen, applied as text is
  written or touched.
- [ ] Take rows stand before the floor -- the architect's
  word closed the last gap with mocks: the audit mounts a
  fixture session (three takes, three verdicts -- clean,
  flagged, clipped) through the REAL row builder before the
  snapshot, so the rows, their dots, their delete buttons and
  the rig headers are judged and walked like everything else.
  A lint tool never plays a sweep: the fixture is data, not
  audio. Open: the third fixture take carries no SNR, and the
  verdict now answers `silent` before it looks at clipping, so
  the clipped row is no longer built; the fixture needs a heard
  take that clipped.

## Process

Top to bottom, one item per sitting; each contested item gets a
screenshot of ours against the reference before any code moves.
The charter and rules above are amended in this file as rounds
settle them.
