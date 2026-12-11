"""Hold the handle to audition a ceiling on the selected sweep output."""
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
import math
import threading

from gi.repository import Adw, Gdk, GLib, Gtk

from .sweep_preview import Preview, SECONDS, pink_noise


@lru_cache(maxsize=1)
def prepare_preview_noise():
    """Called on the GTK thread. All previews use the same noise buffer."""
    pool = ThreadPoolExecutor(max_workers=1)
    noise = pool.submit(pink_noise)
    pool.shutdown(wait=False)
    return noise


class LimitDialog(Adw.Dialog):
    def __init__(self, owner, device, output, accept):
        super().__init__(title="Sweep Limit", content_width=460)
        self.owner = owner
        self.accept = accept
        self.route = (owner.sink_node, device, output)
        self.noise = prepare_preview_noise()
        self.job = None
        self.armed = False
        self.rtl = False
        self.travel = 0
        self.dismiss = False
        self.clearing = False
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
            label="Drag the handle slowly from zero to play "
                  "pink noise without EQ. Release to stop the noise and save the level. "
                  "Press Esc to cancel.", wrap=True, xalign=0))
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
                             "Connecting to the output…")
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
        self._start(standby=True)

    def _start(self, standby=False):
        self.set_can_close(False)
        self.job = Preview(*self.route, noise=self.noise, standby=standby)
        self.timer = GLib.timeout_add(16, self._tick)
        threading.Thread(target=self._worker, args=(self.job,)).start()

    def _begin(self, gesture, x, y):
        # The handle always starts at zero. Never seek on a trough press.
        self.rtl = self.scale.get_direction() == Gtk.TextDirection.RTL
        distance = self.track.get_width() - x if self.rtl else x
        # The far end mirrors the zero handle across the scale centre.
        # Keep this travel fixed even if the dialog resizes during a drag.
        start, end = self.scale.get_slider_range()
        self.travel = abs(self.scale.get_width() - (start + end))
        self.armed = (0 <= distance <= 28 and self.travel > 0
                      and (self.job is None or self.job.press()))
        if not self.armed:
            gesture.set_state(Gtk.EventSequenceState.DENIED)
            return
        if self.job is None:
            self._start()
        if self.job.connected:
            self._show_output()
        else:
            self.status.set_text("Connecting to the output…")

    def _position(self, dx):
        return max(0., min(100., 100 * (-dx if self.rtl else dx) / self.travel))

    def _move(self, gesture, dx, dy):
        if not self.armed:
            return
        position = self._position(dx)
        self.job.move(round(position))
        self._display(position)
        self._show_output()

    def _release(self, gesture, dx, dy):
        if self.armed and self.job is not None:
            # A coalesced release may lower the choice, never raise it past
            # the last level displayed while the handle was held.
            if round(self._position(dx)) < self.job.requested:
                self._move(gesture, dx, dy)
            self.job.finish(save=True)
            if self.job.released:
                self.status.set_text("Saving…")
        self.armed = False

    def _tick(self):
        if not self.armed:
            if self.job.connected and not self.job.ended():
                self._show_output()
            return True
        if self.job.ended():
            self.timer = None
            self.clock.set_text("0 s")
            self.status.set_text("Stopping…")
            return False
        clock = f"{math.ceil(self.job.remaining())} s"
        if self.clock.get_text() != clock:
            self.clock.set_text(clock)
        self._show_output()
        return True

    def _show_output(self):
        if not self.job.connected or self.job.ended():
            return
        if not self.job.requested:
            hint = "Ready. Drag to adjust the level."
            if not self.armed and self.owner._limit_percent:
                hint = f"Current limit {self.owner._limit_percent}%. " + hint
        elif not self.job.ready or self.job.catching_up:
            hint = "Starting noise from zero…"
        else:
            hint = "Release to save."
        if self.status.get_text() != hint:
            self.status.set_text(hint)

    def _display(self, value):
        self.scale.set_value(value)
        self.value.set_text(f"{round(value)}%")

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
        elif self.clearing:
            self.accept(0)
            self.close()
        elif not job.pressed.is_set() and not error:
            current = self.owner._limit_percent
            self.status.set_text((f"Current limit {current}%. " if current else "") +
                                 "Drag the handle from zero.")
        elif result and job.released and not error and job.readback:
            self.accept(result, job.readback)
            self.close()
        else:
            self._display(0)
            self.clock.set_text(f"{SECONDS} s")
            reason = error or ("Time expired." if not job.remaining() else "Stopped.")
            self.status.set_text(f"{reason} No change to the limit.")
        return False

    def _clear(self, button):
        if self.armed:
            return
        if self.job is not None:
            self.clearing = True
            self.cancel()
        else:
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
