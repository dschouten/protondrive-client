"""Minimal transfer indicator, modelled on the operations button in GNOME Files.

A single small button in the header bar, present only while something is running (or a
failure hasn't been looked at). It shows a progress ring for overall progress; clicking it
opens a compact popover with one line per transfer: name, thin progress bar, cancel.
Failures turn the ring into a warning icon and offer Retry in the popover.
"""

from __future__ import annotations

import math
from collections.abc import Callable

from gi.repository import Adw, GLib, Gtk

from .client import DaemonClient

#: Job kinds shown in the indicator. Mirror jobs appear only once they're downloading.
VISIBLE_KINDS = {"upload", "download", "open", "empty-trash", "mirror"}
DONE_LINGER_MS = 2500


class ProgressRing(Gtk.DrawingArea):
    def __init__(self):
        super().__init__(content_width=16, content_height=16, valign=Gtk.Align.CENTER)
        self.fraction = 0.0
        self.set_draw_func(self._draw)

    def set_fraction(self, f: float) -> None:
        self.fraction = max(0.0, min(1.0, f))
        self.queue_draw()

    def _draw(self, _area, cr, w, h):
        color = self.get_color()
        r = min(w, h) / 2 - 1.5
        cx, cy = w / 2, h / 2
        cr.set_line_width(2.5)
        cr.set_source_rgba(color.red, color.green, color.blue, 0.25)
        cr.arc(cx, cy, r, 0, 2 * math.pi)
        cr.stroke()
        cr.set_source_rgba(0x6D / 255, 0x4A / 255, 1.0, 1.0)  # Proton purple
        cr.arc(cx, cy, r, -math.pi / 2, -math.pi / 2 + 2 * math.pi * self.fraction)
        cr.stroke()


class _Row(Gtk.Box):
    def __init__(self, job: dict, on_cancel: Callable[[], None]):
        super().__init__(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=4,
            margin_top=6,
            margin_bottom=6,
            margin_start=10,
            margin_end=6,
        )
        top = Gtk.Box(spacing=6)
        self.title = Gtk.Label(
            label=job.get("title", ""), xalign=0, hexpand=True, ellipsize=3, max_width_chars=34
        )
        top.append(self.title)
        self.cancel = Gtk.Button(
            icon_name="window-close-symbolic",
            tooltip_text="Cancel",
            css_classes=["flat", "circular"],
            valign=Gtk.Align.CENTER,
        )
        self.cancel._handlers = [self.cancel.connect("clicked", lambda *_: on_cancel())]
        top.append(self.cancel)
        self.append(top)
        self.bar = Gtk.ProgressBar()
        self.append(self.bar)
        self.detail = Gtk.Label(
            xalign=0,
            css_classes=["caption", "dim-label"],
            wrap=True,
            max_width_chars=40,
            visible=False,
        )
        self.append(self.detail)
        self.retry = Gtk.Button(
            label="Retry", halign=Gtk.Align.START, visible=False, css_classes=["pill", "small"]
        )
        self.append(self.retry)
        self._pulse: int | None = None

    def set_progress(self, fraction: float, detail: str) -> None:
        if fraction < 0:
            if self._pulse is None:
                self._pulse = GLib.timeout_add(150, lambda: self.bar.pulse() or True)
        else:
            self._stop_pulse()
            self.bar.set_fraction(fraction)
        if detail:
            self.detail.set_label(detail)
            self.detail.set_visible(True)

    def _stop_pulse(self):
        if self._pulse is not None:
            GLib.source_remove(self._pulse)
            self._pulse = None

    def set_done(self) -> None:
        self._stop_pulse()
        self.bar.set_fraction(1.0)
        self.cancel.set_visible(False)

    def set_failed(
        self, message: str, retry: Callable[[], None] | None, dismiss: Callable[[], None]
    ) -> None:
        self._stop_pulse()
        self.bar.set_visible(False)
        self.detail.set_label(message or "Failed")
        self.detail.remove_css_class("dim-label")
        self.detail.add_css_class("error")
        self.detail.set_visible(True)
        self.cancel.set_icon_name("window-close-symbolic")
        self.cancel.set_tooltip_text("Dismiss")
        for h in getattr(self.cancel, "_handlers", []):
            self.cancel.disconnect(h)
        self.cancel._handlers = [self.cancel.connect("clicked", lambda *_: dismiss())]
        if retry:
            self.retry.set_visible(True)
            self.retry.connect("clicked", lambda *_: (dismiss(), retry()))

    def destroy(self):
        self._stop_pulse()


class TransferIndicator(Gtk.MenuButton):
    """``retry_for(job_id)`` may return a callable that repeats the request."""

    def __init__(
        self,
        client: DaemonClient,
        retry_for: Callable[[str], Callable | None],
        on_finished: Callable[[dict], None],
    ):
        super().__init__(visible=False, tooltip_text="Transfers", css_classes=["flat"])
        self.client = client
        self.retry_for = retry_for
        self.on_finished = on_finished
        self.ring = ProgressRing()
        self.warn = Gtk.Image(icon_name="dialog-warning-symbolic")
        self.spinner = Adw.Spinner()
        self.icon_stack = Gtk.Stack()
        self.icon_stack.add_named(self.ring, "ring")
        self.icon_stack.add_named(self.spinner, "spin")
        self.icon_stack.add_named(self.warn, "warn")
        self.set_child(self.icon_stack)

        self.rows_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        sw = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            propagate_natural_height=True,
            propagate_natural_width=True,
            max_content_height=360,
        )
        self.rows_box.set_size_request(320, -1)
        sw.set_child(self.rows_box)
        pop = Gtk.Popover(child=sw)
        self.set_popover(pop)
        pop.connect("closed", lambda *_: self._ack_failures())

        self.jobs: dict[str, dict] = {}
        self.rows: dict[str, _Row] = {}
        self.failed: set[str] = set()
        client.connect_signal("JobAdded", self._on_added)
        client.connect_signal("JobProgress", self._on_progress)
        client.connect_signal("JobFinished", self._on_finished)
        client.get_jobs(self._on_initial)

    # ---------------------------------------------------------------- signals

    def _on_initial(self, jobs, error):
        if error:
            return
        for j in jobs:
            if j.get("state") in ("pending", "running"):
                self._on_added(j)

    def _on_added(self, job: dict):
        if job.get("kind") not in VISIBLE_KINDS:
            return
        self.jobs[job["id"]] = dict(job)
        if job["kind"] != "mirror":
            self._ensure_row(job["id"])
        self._update()

    def _on_progress(self, job_id: str, fraction: float, detail: str):
        job = self.jobs.get(job_id)
        if job is None:
            return
        job["fraction"], job["detail"] = fraction, detail
        if job["kind"] == "mirror" and fraction < 0:
            return  # still checking: not a transfer yet
        row = self._ensure_row(job_id)
        row.set_progress(fraction, detail if job["kind"] == "mirror" else "")
        self._update()

    def _on_finished(self, job: dict):
        jid = job.get("id")
        if jid not in self.jobs:
            return
        self.jobs.pop(jid)
        state = job.get("state")
        row = self.rows.get(jid)
        if state == "failed":
            if row is None:
                row = self._ensure_row(jid, job)
            self.failed.add(jid)
            retry = self.retry_for(jid)
            row.set_failed(job.get("error_message", ""), retry, lambda: self._remove(jid))
        elif row is not None:
            row.set_done() if state == "done" else None
            GLib.timeout_add(
                DONE_LINGER_MS if state == "done" else 0, lambda: self._remove(jid) or False
            )
        self.on_finished(job)
        self._update()

    # ---------------------------------------------------------------- rows

    def _ensure_row(self, jid: str, job: dict | None = None) -> _Row:
        row = self.rows.get(jid)
        if row is None:
            job = job or self.jobs[jid]
            row = _Row(job, lambda: self.client.cancel_job(jid))
            if job.get("fraction", -1) < 0:
                row.set_progress(-1, "")
            self.rows[jid] = row
            if self.rows_box.get_first_child():
                self.rows_box.append(Gtk.Separator())
            self.rows_box.append(row)
        return row

    def _remove(self, jid: str):
        row = self.rows.pop(jid, None)
        self.failed.discard(jid)
        if row is not None:
            row.destroy()
            prev = row.get_prev_sibling()
            if isinstance(prev, Gtk.Separator):
                self.rows_box.remove(prev)
            elif isinstance(row.get_next_sibling(), Gtk.Separator):
                self.rows_box.remove(row.get_next_sibling())
            self.rows_box.remove(row)
        self._update()

    def _ack_failures(self):
        for jid in list(self.failed):
            if jid in self.rows and not self.rows[jid].retry.get_visible():
                self._remove(jid)

    # ---------------------------------------------------------------- display

    def _update(self):
        active = [
            j for j in self.jobs.values() if j["kind"] != "mirror" or j.get("fraction", -1) >= 0
        ]
        self.set_visible(bool(active) or bool(self.failed) or bool(self.rows))
        if self.failed and not active:
            self.icon_stack.set_visible_child_name("warn")
            self.set_tooltip_text("A transfer failed")
            return
        fractions = [j.get("fraction", -1) for j in active]
        known = [f for f in fractions if f >= 0]
        if active and not known:
            self.icon_stack.set_visible_child_name("spin")
        else:
            self.icon_stack.set_visible_child_name("ring")
            self.ring.set_fraction(sum(known) / len(known) if known else 1.0)
        n = len(active)
        self.set_tooltip_text(
            f"{n} transfer{'s' if n != 1 else ''} in progress" if n else "Transfers"
        )
