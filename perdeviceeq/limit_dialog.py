"""Hold the handle to audition a ceiling on the selected sweep output."""
from concurrent.futures import ThreadPoolExecutor
import math
import threading

from gi.repository import Adw, Gdk, GLib, Gtk

from .sweep_preview import Preview, SECONDS, pink_noise


class LimitDialog(Adw.Dialog):
    def __init__(self, owner, device, output, accept):
        super().__init__(title="Sweep Limit", content_width=460)
        self.owner = owner
        self.accept = accept
        self.route = (owner.sink_node, device, output)
        # Synthesis needs no audio device. Start it while the user reads
        # the dialog, before the drag starts the countdown.
        pool = ThreadPoolExecutor(max_workers=1)
        self.noise = pool.submit(pink_noise)
        pool.shutdown(wait=False)
        self.shown = 0
        self.job = None
        self.armed = False
        self.rtl = False
        self.dismiss = False
        self.timer = None
        view = Adw.ToolbarView()
        view.add_top_bar(Adw.HeaderBar())
        self.set_child(view)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16,
                      margin_top=8, margin_bottom=22, margin_start=22, margin_end=22)
        view.set_content(box)
        warning = Gtk.Box(spacing=12, css_classes=["card"])
        warning.append(Gtk.Image(icon_name="dialog-warning-symbolic",
                                 margin_start=14, css_classes=["warning"]))
        warning.append(Gtk.Label(
            label="Remove headphones before testing. Loud noise and sweeps "
                  "can damage hearing and equipment, even within the limit.",
            wrap=True, xalign=0, margin_end=14, margin_top=12, margin_bottom=12))
        box.append(warning)
        box.append(Gtk.Label(label=f"{owner.sink_desc} · {output}", wrap=True,
                             xalign=0, css_classes=["heading"]))
        box.append(Gtk.Label(
            label="Drag the handle slowly to play pink noise without EQ. "
                  "Release to stop and save the confirmed percentage for this profile "
                  "and output device. Press Esc to cancel.", wrap=True, xalign=0))
        row = Gtk.Box(spacing=8)
        self.value = Gtk.Label(label="0%", width_chars=5, xalign=0,
                               css_classes=["heading", "numeric"])
        row.append(self.value)
        self.track = Gtk.Box(hexpand=True)
        self.scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
        self.scale.set_hexpand(True)
        self.scale.set_round_digits(-1)
        self.scale.set_can_target(False)
        self.scale.set_focusable(False)
        self.track.append(self.scale)
        drag = Gtk.GestureDrag(button=1)
        drag.connect("drag-begin", self._begin)
        drag.connect("drag-update", self._move)
        drag.connect("drag-end", self._release)
        drag.connect("cancel", lambda *_: self.cancel())
        self.track.add_controller(drag)
        row.append(self.track)
        self.clock = Gtk.Label(label=f"{SECONDS} s", width_chars=4, xalign=1,
                               css_classes=["numeric"])
        row.append(self.clock)
        box.append(row)
        self.status = Gtk.Label(wrap=True, xalign=0, css_classes=["dim-label"])
        current = owner._limit_percent
        self.status.set_text((f"Current limit {current}%. " if current else "") +
                             "If time runs out, nothing is saved.")
        box.append(self.status)
        if current:
            clear = Gtk.Button(label="Clear Limit", halign=Gtk.Align.CENTER,
                               css_classes=["flat", "destructive-action"])
            clear.connect("clicked", self._clear)
            box.append(clear)
        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._key)
        self.add_controller(keys)
        self.active_id = owner.connect("notify::is-active", self._focus)
        self.connect("close-attempt", lambda *_: self.cancel(dismiss=True))
        self.connect("closed", self._closed)

    def _begin(self, gesture, x, y):
        # The handle always starts at zero. Never seek on a trough press.
        self.rtl = self.scale.get_direction() == Gtk.TextDirection.RTL
        distance = self.track.get_width() - x if self.rtl else x
        self.armed = self.job is None and 0 <= distance <= 28
        if not self.armed:
            gesture.set_state(Gtk.EventSequenceState.DENIED)

    def _position(self, dx):
        width = max(1, self.track.get_width() - 32)
        return max(0., min(100., 100 * (-dx if self.rtl else dx) / width))

    def _move(self, gesture, dx, dy):
        if not self.armed:
            return
        position = self._position(dx)
        if self.job is None:
            if position <= 0:
                return
            self.set_can_close(False)
            self.job = Preview(*self.route, noise=self.noise)
            self.status.set_text("Preparing pink noise…")
            self.timer = GLib.timeout_add(16, self._tick)
            threading.Thread(target=self._worker, args=(self.job,)).start()
        # As in LevelStrip, move at pointer resolution. Only the server
        # and the saved ceiling use whole percentages.
        self.scale.set_value(position)
        self.job.move(round(position))

    def _release(self, gesture, dx, dy):
        if self.armed and self.job is not None:
            # The final pointer event and the last server reply can
            # both be ahead of the frame the user saw.
            limit = min(self.shown, round(self._position(dx)))
            self.job.finish(save=True, shown=limit)
        self.armed = False

    def _tick(self):
        if self.job.ended():
            self.timer = None
            self.clock.set_text("0 s")
            self.status.set_text("Stopping…")
            return False
        clock = f"{math.ceil(self.job.remaining())} s"
        if self.clock.get_text() != clock:
            self.clock.set_text(clock)
        confirmed = self.job.confirmed
        if confirmed != self.shown:
            self._display(confirmed)
        if self.job.ready:
            hint = ("Release to save the confirmed percentage." if confirmed
                    else "Drag to adjust the level.")
            if self.status.get_text() != hint:
                self.status.set_text(hint)
        return True

    def _display(self, value):
        self.shown = value
        if self.job is None:
            self.scale.set_value(value)
        self.value.set_text(f"{value}%")

    def _worker(self, job):
        try:
            result = job.run()
        except Exception as exc:
            GLib.idle_add(self._done, 0, str(exc))
        else:
            GLib.idle_add(self._done, result, None)

    def _done(self, result, error):
        if self.timer is not None:
            GLib.source_remove(self.timer)
            self.timer = None
        job, self.job = self.job, None
        self.armed = False
        self.set_can_close(True)
        if self.dismiss:
            self.close()
        elif result and job.released and not error and result in job.readings:
            self.accept(result, job.readings[result])
            self.close()
        else:
            self._display(0)
            self.clock.set_text(f"{SECONDS} s")
            if result and job.released and not error:
                error = "That position was not confirmed before release."
            reason = error or ("Time expired." if not job.remaining() else "Stopped.")
            self.status.set_text(f"{reason} No change to the limit.")
        return False

    def _clear(self, button):
        if self.job is None:
            self.accept(0)
            self.close()

    def cancel(self, dismiss=False):
        self.armed = False
        if self.job is not None:
            self.dismiss |= dismiss
            self.job.finish()
        elif dismiss:
            self.close()

    def _key(self, controller, key, *_):
        if key == Gdk.KEY_Escape:
            self.cancel(dismiss=True)
            return True
        return False

    def _focus(self, owner, *_):
        if not owner.is_active():
            self.cancel()

    def _closed(self, *_):
        self.cancel()
        self.owner.disconnect(self.active_id)
        self.owner._limit_dialog = None
