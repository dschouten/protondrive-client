"""A very thin indeterminate progress bar along the top of the file area.

Shown while the window waits on Proton Drive for something the user asked for (opening a
file, a folder's first load). Several reasons can be active at once; the bar appears only
after a short delay so instant actions never make it flicker.
"""

from __future__ import annotations

from gi.repository import GLib, Gtk

SHOW_DELAY_MS = 300
PULSE_MS = 90


class BusyBar(Gtk.ProgressBar):
    def __init__(self):
        super().__init__(
            css_classes=["pdc-busybar"],
            valign=Gtk.Align.START,
            halign=Gtk.Align.FILL,
            visible=False,
            can_target=False,
            pulse_step=0.06,
        )
        self._reasons: set[str] = set()
        self._show_timer: int | None = None
        self._pulse_timer: int | None = None

    @property
    def active(self) -> bool:
        return bool(self._reasons)

    def set(self, reason: str, on: bool) -> None:
        if on:
            self._reasons.add(reason)
        else:
            self._reasons.discard(reason)
        self._sync()

    def clear(self, prefix: str = "") -> None:
        self._reasons = {r for r in self._reasons if not r.startswith(prefix)} if prefix else set()
        self._sync()

    def _sync(self) -> None:
        if self._reasons:
            if not self.get_visible() and self._show_timer is None:
                self._show_timer = GLib.timeout_add(SHOW_DELAY_MS, self._show)
        else:
            if self._show_timer is not None:
                GLib.source_remove(self._show_timer)
                self._show_timer = None
            if self._pulse_timer is not None:
                GLib.source_remove(self._pulse_timer)
                self._pulse_timer = None
            self.set_visible(False)

    def _show(self) -> bool:
        self._show_timer = None
        if self._reasons:
            self.set_visible(True)
            if self._pulse_timer is None:
                self._pulse_timer = GLib.timeout_add(PULSE_MS, self._pulse)
        return False

    def _pulse(self) -> bool:
        self.pulse()
        return True
