"""Desktop notifications from the service.

The UI shows its own in-window messages; the service only notifies when the window
isn't running (e.g. a transfer finishes after the window was closed) or when sign-in
is needed.
"""

from __future__ import annotations

import logging

from gi.repository import Gio, GLib

from .. import APP_ID
from ..core.jobs import Job, JobState

log = logging.getLogger(__name__)

_NOTIFY_KINDS = {"upload", "download"}  # incl. edit saves (kind "upload")


class Notifier:
    def __init__(self, conn: Gio.DBusConnection):
        self.conn = conn

    def ui_running(self) -> bool:
        try:
            res = self.conn.call_sync(
                "org.freedesktop.DBus",
                "/org/freedesktop/DBus",
                "org.freedesktop.DBus",
                "NameHasOwner",
                GLib.Variant("(s)", (APP_ID,)),
                GLib.VariantType("(b)"),
                Gio.DBusCallFlags.NONE,
                500,
                None,
            )
            return res.unpack()[0]
        except GLib.Error:
            return False

    def send(self, summary: str, body: str = "", icon: str = APP_ID) -> None:
        hints = {"desktop-entry": GLib.Variant("s", APP_ID)}
        self.conn.call(
            "org.freedesktop.Notifications",
            "/org/freedesktop/Notifications",
            "org.freedesktop.Notifications",
            "Notify",
            GLib.Variant(
                "(susssasa{sv}i)", ("Proton Drive Client", 0, icon, summary, body, [], hints, -1)
            ),
            None,
            Gio.DBusCallFlags.NONE,
            -1,
            None,
            None,
            None,
        )

    def job_finished(self, job: Job) -> None:
        if job.kind not in _NOTIFY_KINDS or self.ui_running():
            return
        if job.state is JobState.DONE:
            self.send(
                job.title.replace("Uploading", "Uploaded").replace("Downloading", "Downloaded")
            )
        elif job.state is JobState.FAILED and job.error:
            self.send(f"{job.title} failed", job.error.message)

    def notice(self, title: str, body: str) -> None:
        if not self.ui_running():
            self.send(title, body)

    def status_changed(self, status: dict) -> None:
        if status.get("state") == "signed-out" and not self.ui_running():
            self.send("Sign in to Proton Drive", "Open Proton Drive Client to sign in again.")
