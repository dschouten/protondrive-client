"""Asynchronous client for the protondrive-syncd D-Bus API.

Calls auto-start the service through D-Bus activation when it is installed. When the
UI runs from a source checkout (PDC_DEV=1) and the service isn't installed, the UI
starts it itself.
"""

from __future__ import annotations

import contextlib
import logging
import os
import subprocess
import sys
from collections.abc import Callable
from typing import Any

from gi.repository import Gio, GLib

from .. import DBUS_IFACE, DBUS_NAME, DBUS_PATH

log = logging.getLogger(__name__)

Callback = Callable[[Any, GLib.Error | None], None]


class DaemonClient:
    def __init__(self):
        self.proxy = Gio.DBusProxy.new_for_bus_sync(
            Gio.BusType.SESSION,
            Gio.DBusProxyFlags.DO_NOT_LOAD_PROPERTIES,
            None,
            DBUS_NAME,
            DBUS_PATH,
            DBUS_IFACE,
            None,
        )
        self._handlers: dict[str, list[Callable]] = {}
        self.proxy.connect("g-signal", self._on_signal)
        self.proxy.connect("notify::g-name-owner", self._on_owner)
        self._spawned: subprocess.Popen | None = None

    # ------------------------------------------------------------ signals

    def connect_signal(self, name: str, handler: Callable) -> tuple[str, Callable]:
        """Subscribe to a service signal (or "OwnerChanged"). Returns a token for
        ``disconnect_signal``."""
        self._handlers.setdefault(name, []).append(handler)
        return (name, handler)

    def disconnect_signal(self, token: tuple[str, Callable]) -> None:
        name, handler = token
        with contextlib.suppress(ValueError):
            self._handlers.get(name, []).remove(handler)

    def _on_signal(self, proxy, sender, name, params):
        for h in self._handlers.get(name, []):
            h(*params.unpack())

    def _on_owner(self, *_):
        owner = self.proxy.get_name_owner()
        for h in self._handlers.get("OwnerChanged", []):
            h(owner)

    @property
    def running(self) -> bool:
        return self.proxy.get_name_owner() is not None

    # ------------------------------------------------------------ calls

    def call(
        self,
        method: str,
        args: tuple = (),
        signature: str = "()",
        callback: Callback | None = None,
        timeout_ms: int = 30000,
    ) -> None:
        params = GLib.Variant(signature, args) if args else None

        def done(proxy, res):
            try:
                value = proxy.call_finish(res).unpack()
            except GLib.Error as e:
                if self._maybe_spawn(e):
                    GLib.timeout_add(
                        800,
                        lambda: self.call(method, args, signature, callback, timeout_ms) and False,
                    )
                    return
                log.warning("%s failed: %s", method, e.message)
                if callback:
                    callback(None, e)
                return
            if callback:
                callback(value[0] if len(value) == 1 else value, None)

        self.proxy.call(method, params, Gio.DBusCallFlags.NONE, timeout_ms, None, done)

    def _maybe_spawn(self, e: GLib.Error) -> bool:
        """In a source checkout, start the service if it isn't installed for activation."""
        unknown = "ServiceUnknown" in e.message or "was not provided" in e.message
        if not unknown or os.environ.get("PDC_DEV") != "1":
            return False
        if self._spawned and self._spawned.poll() is None:
            return True  # already starting
        log.info("starting the background service from source")
        self._spawned = subprocess.Popen(
            [sys.executable, "-m", "protondrive_client.service.main"],
            start_new_session=True,
        )
        return True

    # ------------------------------------------------------------ API helpers

    def get_status(self, cb: Callback) -> None:
        self.call("GetStatus", callback=cb)

    def list(self, location: str, cb: Callback) -> None:
        self.call("List", (location,), "(s)", cb)

    def refresh(self, location: str, cb: Callback | None = None) -> None:
        self.call("Refresh", (location,), "(s)", cb)

    def sign_in(self, cb: Callback | None = None) -> None:
        self.call("SignIn", callback=cb)

    def cancel_job(self, job_id: str, cb: Callback | None = None) -> None:
        self.call("CancelJob", (job_id,), "(s)", cb)

    def get_jobs(self, cb: Callback) -> None:
        self.call("GetJobs", callback=cb)

    def job(
        self, method: str, args: tuple = (), signature: str = "()", cb: Callback | None = None
    ) -> None:
        """Start a job-returning method (Mkdir, Rename, Upload, ...)."""
        self.call(method, args, signature, cb)

    def size(self, location: str, cb: Callback) -> None:
        self.call("Size", (location,), "(s)", cb, timeout_ms=120000)

    def open_for_edit(self, location: str, cb: Callback) -> None:
        self.call("OpenForEdit", (location,), "(s)", cb)

    def get_config(self, cb: Callback) -> None:
        self.call("GetConfig", callback=cb)

    def set_config(self, changes: dict, cb: Callback | None = None) -> None:
        from .variants import to_variant_dict

        self.call("SetConfig", (to_variant_dict(changes),), "(a{sv})", cb)

    def get_mirror_status(self, cb: Callback) -> None:
        self.call("GetMirrorStatus", callback=cb)

    def mirror_paths(self, locations: list[str], cb: Callback) -> None:
        self.call("MirrorPaths", (locations,), "(as)", cb)

    def sync_now(self, cb: Callback | None = None) -> None:
        self.call("SyncNow", callback=cb)
