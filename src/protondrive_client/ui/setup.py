"""First-run setup: sign in, then optionally choose folders to mirror."""

from __future__ import annotations

import os
from pathlib import Path

from gi.repository import Adw, GLib, Gtk

from .. import APP_ID
from ..core import paths as P
from .client import DaemonClient
from .items import NodeItem


class SetupDialog(Adw.Dialog):
    def __init__(self, client: DaemonClient, window):
        # can_close=False: the close button is handled in close-attempt, so only an explicit
        # choice marks setup as done, never the app shutting down.
        super().__init__(title="Welcome", content_width=480, content_height=560, can_close=False)
        self.client = client
        self.window = window
        self.selected: set[str] = set()
        self.mirror_dir = str(Path.home() / "ProtonDrive")
        self.status = "starting"
        self.nav = Adw.NavigationView()
        self.nav.add(self._welcome_page())
        self.set_child(self.nav)
        self._tokens = [
            client.connect_signal("StatusChanged", self._on_status),
            client.connect_signal("NodesChanged", self._on_nodes),
        ]
        self.connect("close-attempt", self._on_close_attempt)
        self.connect("closed", self._on_closed)
        client.get_status(lambda s, e: e is None and self._on_status(s))
        client.get_config(lambda c, e: e is None and self._set_dir(c.get("mirror_dir")))

    # ---------------------------------------------------------------- pages

    def _page(self, title: str, child: Gtk.Widget, tag: str) -> Adw.NavigationPage:
        tv = Adw.ToolbarView()
        tv.add_top_bar(Adw.HeaderBar())
        tv.set_content(child)
        return Adw.NavigationPage(title=title, child=tv, tag=tag)

    def _welcome_page(self):
        sp = Adw.StatusPage(
            icon_name=APP_ID,
            title="Welcome to Proton Drive Client",
            description="Browse your Proton Drive, upload and download "
            "files, and keep chosen folders on this computer.\n"
            "<small>An unofficial client, not made by Proton AG."
            "</small>",
        )
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, halign=Gtk.Align.CENTER)
        self.signin_btn = Gtk.Button(label="Sign In", css_classes=["pill", "suggested-action"])
        self.signin_btn.connect("clicked", lambda *_: self.client.sign_in())
        self.signin_note = Gtk.Label(
            css_classes=["dim-label"],
            wrap=True,
            justify=Gtk.Justification.CENTER,
            max_width_chars=40,
        )
        self.continue_btn = Gtk.Button(
            label="Continue", css_classes=["pill", "suggested-action"], visible=False
        )
        self.continue_btn.connect("clicked", lambda *_: self._show_mirror())
        box.append(self.signin_btn)
        box.append(self.continue_btn)
        box.append(self.signin_note)
        sp.set_child(box)
        return self._page("Welcome", sp, "welcome")

    def _mirror_page(self):
        page = Adw.PreferencesPage()
        intro = Adw.PreferencesGroup(
            title="Keep Folders on This Computer?",
            description="Chosen folders get a read-only copy that you can reach from Files "
            "and from other apps' Open dialogs. You can change this later in "
            "Preferences.",
        )
        page.add(intro)
        self.folder_group = Adw.PreferencesGroup()
        everything = Adw.SwitchRow(title="Everything in My files")
        everything.connect("notify::active", self._on_everything)
        self.everything = everything
        self.folder_group.add(everything)
        self.folder_rows: list[Adw.SwitchRow] = []
        page.add(self.folder_group)
        loc = Adw.PreferencesGroup()
        self.dir_row = Adw.ActionRow(title="Location", subtitle=self._pretty(self.mirror_dir))
        change = Gtk.Button(label="Change…", valign=Gtk.Align.CENTER)
        change.connect("clicked", self._change_dir)
        self.dir_row.add_suffix(change)
        loc.add(self.dir_row)
        page.add(loc)

        buttons = Gtk.Box(
            spacing=12,
            halign=Gtk.Align.END,
            margin_top=6,
            margin_bottom=12,
            margin_start=12,
            margin_end=12,
        )
        skip = Gtk.Button(label="Not Now")
        skip.connect("clicked", lambda *_: self._finish(False))
        self.mirror_btn = Gtk.Button(
            label="Mirror Selected", css_classes=["suggested-action"], sensitive=False
        )
        self.mirror_btn.connect("clicked", lambda *_: self._finish(True))
        buttons.append(skip)
        buttons.append(self.mirror_btn)
        tv = Adw.ToolbarView()
        tv.add_top_bar(Adw.HeaderBar())
        tv.set_content(page)
        tv.add_bottom_bar(buttons)
        self._load_folders()
        return Adw.NavigationPage(title="Mirror", child=tv, tag="mirror")

    def _done_page(self, mirrored: bool):
        desc = (
            "Your folders are being copied now. Find them in the "
            f"“{Path(self.mirror_dir).name}” folder in Files."
            if mirrored
            else "You can choose folders to mirror any time in Preferences."
        )
        sp = Adw.StatusPage(icon_name="emblem-ok-symbolic", title="All Set", description=desc)
        btn = Gtk.Button(
            label="Start Browsing",
            css_classes=["pill", "suggested-action"],
            halign=Gtk.Align.CENTER,
        )
        btn.connect("clicked", lambda *_: self.close())
        sp.set_child(btn)
        return self._page("Done", sp, "done")

    # ---------------------------------------------------------------- behaviour

    def _on_status(self, status: dict):
        self.status = status.get("state", "")
        online = self.status == "online"
        self.signin_btn.set_visible(not online)
        self.continue_btn.set_visible(online)
        notes = {
            "online": "You're signed in.",
            "signing-in": "Finish signing in in your browser…",
            "signed-out": "Sign in with your Proton account in your web browser.",
            "offline": "You're offline. Connect to the internet to sign in.",
            "starting": "Starting…",
        }
        self.signin_note.set_label(notes.get(self.status, status.get("message", "")))
        self.signin_btn.set_sensitive(self.status in ("signed-out", "error"))

    def _show_mirror(self):
        if self.nav.find_page("mirror") is None:
            self.nav.add(self._mirror_page())
        self.nav.push_by_tag("mirror")

    def _load_folders(self):
        def done(result, error):
            if error:
                return
            nodes, listed_at, _r = result
            for row in self.folder_rows:
                self.folder_group.remove(row)
            self.folder_rows = []
            for item in sorted(
                (NodeItem(n) for n in nodes if n.get("type") == "folder"), key=lambda i: i._sort_key
            ):
                row = Adw.SwitchRow(title=GLib.markup_escape_text(item.name))
                row.add_prefix(Gtk.Image(icon_name="pdc-folder", pixel_size=24))
                row.location = item.location
                row.set_active(item.location in self.selected)
                row.connect("notify::active", self._on_folder_toggled)
                self.folder_group.add(row)
                self.folder_rows.append(row)

        self.client.list(P.section_root(P.MY_FILES), done)

    def _on_nodes(self, location):
        if location in ("*", P.section_root(P.MY_FILES)) and hasattr(self, "folder_group"):
            self._load_folders()

    def _on_folder_toggled(self, row, _p):
        (self.selected.add if row.get_active() else self.selected.discard)(row.location)
        self._update_mirror_btn()

    def _on_everything(self, row, _p):
        for r in self.folder_rows:
            r.set_sensitive(not row.get_active())
        self._update_mirror_btn()

    def _update_mirror_btn(self):
        self.mirror_btn.set_sensitive(self.everything.get_active() or bool(self.selected))

    def _set_dir(self, d):
        if d:
            self.mirror_dir = os.path.expanduser(d)
            if hasattr(self, "dir_row"):
                self.dir_row.set_subtitle(self._pretty(self.mirror_dir))

    @staticmethod
    def _pretty(path: str) -> str:
        home = str(Path.home())
        return "~" + path[len(home) :] if path.startswith(home) else path

    def _change_dir(self, *_):
        def done(d, res):
            try:
                folder = d.select_folder_finish(res)
            except GLib.Error:
                return
            self._set_dir(os.path.join(folder.get_path(), "ProtonDrive"))

        Gtk.FileDialog(title="Choose Mirror Location").select_folder(self.window, None, done)

    def _finish(self, mirror: bool):
        changes = {"setup_done": True}
        if mirror:
            roots = (
                [P.section_root(P.MY_FILES)]
                if self.everything.get_active()
                else sorted(self.selected)
            )
            changes.update(mirror_dir=self.mirror_dir, mirror_folders=roots)
        self.client.set_config(changes)
        self.set_can_close(True)
        self.nav.push(self._done_page(mirror))

    def _on_close_attempt(self, *_):
        # The user closed the dialog early: that still counts as having seen it.
        self.client.set_config({"setup_done": True})
        self.force_close()

    def _on_closed(self, *_):
        for t in self._tokens:
            self.client.disconnect_signal(t)
