"""Entry point of the protondrive-client window."""

from __future__ import annotations

import os
import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402

from .. import APP_ID, __version__  # noqa: E402
from ..core.log import setup_logging  # noqa: E402
from .client import DaemonClient  # noqa: E402
from .resources import install_theme  # noqa: E402
from .window import MainWindow, install_key_shortcuts  # noqa: E402


class Application(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.client: DaemonClient | None = None
        GLib.set_application_name("Proton Drive Client")

    def do_startup(self):
        Adw.Application.do_startup(self)
        install_theme()
        Gtk.Window.set_default_icon_name(APP_ID)
        for name, cb in (
            ("about", self._about),
            ("preferences", self._preferences),
            ("sign-in", self._sign_in),
            ("quit", lambda: self.quit()),
        ):
            a = Gio.SimpleAction.new(name, None)
            a.connect("activate", lambda *_a, cb=cb: cb())
            self.add_action(a)
        self.set_accels_for_action("app.quit", ["<Control>q"])
        self.set_accels_for_action("app.preferences", ["<Control>comma"])
        self.set_accels_for_action("window.close", ["<Control>w"])

    def do_activate(self):
        win = self.get_active_window()
        if win is None:
            self.client = self.client or DaemonClient()
            win = MainWindow(self, self.client)
            install_key_shortcuts(win)
            if shot := os.environ.get("PDC_SCREENSHOT"):
                from .screenshot import schedule_screenshot

                schedule_screenshot(win, shot)
            self.client.get_config(lambda cfg, err: self._maybe_setup(win, cfg, err))
        win.present()

    def _maybe_setup(self, win, cfg, err):
        if os.environ.get("PDC_SKIP_SETUP") == "1":
            return
        if err is None and not cfg.get("setup_done", False):
            from .setup import SetupDialog

            SetupDialog(self.client, win).present(win)

    def _preferences(self):
        from .preferences import PreferencesDialog

        win = self.get_active_window()
        if win and self.client:
            PreferencesDialog(self.client, win).present(win)

    def _sign_in(self):
        if self.client:
            self.client.sign_in()

    def _about(self):
        about = Adw.AboutDialog(
            application_name="Proton Drive Client",
            application_icon=APP_ID,
            version=__version__,
            developer_name="Doug Schouten",
            developers=["Doug Schouten"],
            comments=(
                "An unofficial GNOME client for Proton Drive, built on Proton's official "
                "proton-drive command-line tool.\n\nNot made or endorsed by Proton AG."
            ),
            license_type=Gtk.License.CUSTOM,
            license="Bundles the proton-drive CLI © Proton AG, MIT License.",
        )
        about.present(self.get_active_window())


def main() -> None:
    setup_logging("protondrive-client")
    sys.exit(Application().run(sys.argv))


if __name__ == "__main__":
    main()
