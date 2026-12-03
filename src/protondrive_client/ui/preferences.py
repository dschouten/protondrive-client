"""Preferences: mirror folders and checks, transfers, appearance, account."""

from __future__ import annotations

import os
from pathlib import Path

from gi.repository import Adw, Gio, GLib, Gtk

from .client import DaemonClient
from .dialogs import FolderPicker, confirm
from .items import format_time


def _home_relative(path: str) -> str:
    home = str(Path.home())
    return "~" + path[len(home) :] if path.startswith(home) else path


def _duration(seconds: float) -> str:
    if seconds < 90:
        return f"about {max(1, round(seconds))} seconds"
    return f"about {round(seconds / 60)} minutes"


class PreferencesDialog(Adw.PreferencesDialog):
    def __init__(self, client: DaemonClient, window):
        super().__init__(title="Preferences", search_enabled=False)
        self.client = client
        self.window = window
        self.config: dict = {}
        self.mirror: dict = {}
        self._loading = True

        self.add(self._mirror_page())
        self.add(self._general_page())
        self.add(self._account_page())

        self._tokens = [
            client.connect_signal("MirrorChanged", self._on_mirror),
            client.connect_signal("ConfigChanged", self._on_config),
            client.connect_signal("StatusChanged", self._on_status),
        ]
        self.connect("closed", lambda *_: [client.disconnect_signal(t) for t in self._tokens])
        client.get_config(lambda c, e: e is None and self._on_config(c))
        client.get_mirror_status(lambda m, e: e is None and self._on_mirror(m))
        client.get_status(lambda s, e: e is None and self._on_status(s))

    # ================================================================ pages

    def _mirror_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage(title="Mirror", icon_name="folder-download-symbolic")

        g = Adw.PreferencesGroup(
            title="Local Mirror",
            description="Read-only copies of chosen Drive folders, available in Files and "
            "in other apps' Open dialogs. To change a file, open it from this app.",
        )
        self.location_row = Adw.ActionRow(title="Location", subtitle="~/ProtonDrive")
        change = Gtk.Button(label="Change…", valign=Gtk.Align.CENTER)
        change.connect("clicked", self._change_location)
        self.location_row.add_suffix(change)
        open_btn = Gtk.Button(
            icon_name="folder-open-symbolic",
            valign=Gtk.Align.CENTER,
            tooltip_text="Open in Files",
            css_classes=["flat"],
        )
        open_btn.connect("clicked", self._open_mirror)
        self.location_row.add_suffix(open_btn)
        g.add(self.location_row)
        page.add(g)

        self.folders_group = Adw.PreferencesGroup(title="Mirrored Folders")
        add = Gtk.Button(
            icon_name="list-add-symbolic",
            tooltip_text="Add Folder",
            css_classes=["flat"],
            valign=Gtk.Align.CENTER,
        )
        add.connect("clicked", self._add_folder)
        self.folders_group.set_header_suffix(add)
        self.empty_row = Adw.ActionRow(
            title="No folders mirrored", subtitle="Add a folder to keep a copy on this computer"
        )
        self.folders_group.add(self.empty_row)
        self.folder_rows: list[Gtk.Widget] = []
        page.add(self.folders_group)

        g = Adw.PreferencesGroup(title="Checking for Changes")
        self.status_row = Adw.ActionRow(title="Status", subtitle="Off")
        self.sync_btn = Gtk.Button(label="Sync Now", valign=Gtk.Align.CENTER)
        self.sync_btn.connect("clicked", lambda *_: self.client.sync_now())
        self.status_row.add_suffix(self.sync_btn)
        g.add(self.status_row)
        self.quick_row = Adw.SpinRow.new_with_range(1, 120, 1)
        self.quick_row.set_title("Quick check every")
        self.quick_row.set_subtitle("Minutes. Finds new, deleted and resized files.")
        self.quick_row.connect("notify::value", self._on_spin, "quick_check_minutes")
        g.add(self.quick_row)
        self.sweep_row = Adw.SpinRow.new_with_range(1, 100, 1)
        self.sweep_row.set_title("Folders rechecked per quick check")
        self.sweep_row.connect("notify::value", self._on_spin, "sweep_folders")
        g.add(self.sweep_row)
        self.full_row = Adw.SpinRow.new_with_range(1, 48, 1)
        self.full_row.set_title("Full check every")
        self.full_row.set_subtitle("Hours. Also finds renames and moves.")
        self.full_row.connect("notify::value", self._on_spin, "full_check_hours")
        g.add(self.full_row)
        page.add(g)
        return page

    def _general_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage(title="General", icon_name="preferences-system-symbolic")
        g = Adw.PreferencesGroup(title="Transfers")
        self.transfers_row = Adw.SpinRow.new_with_range(1, 4, 1)
        self.transfers_row.set_title("Parallel transfers")
        self.transfers_row.set_subtitle("Uploads and downloads that run at the same time")
        self.transfers_row.connect("notify::value", self._on_spin, "max_transfers")
        g.add(self.transfers_row)
        page.add(g)
        g = Adw.PreferencesGroup(title="Appearance")
        tint = Adw.SwitchRow(
            title="Tint header bar", subtitle="A subtle purple tint that sets this window apart"
        )
        action = self.window.lookup_action("header-tint")
        tint.set_active(action.get_state().unpack())
        tint.connect(
            "notify::active",
            lambda r, _p: r.get_active() != action.get_state().unpack() and action.activate(None),
        )
        g.add(tint)
        page.add(g)
        return page

    def _account_page(self) -> Adw.PreferencesPage:
        page = Adw.PreferencesPage(title="Account", icon_name="avatar-default-symbolic")
        g = Adw.PreferencesGroup(title="Proton Account")
        self.account_row = Adw.ActionRow(title="Status", subtitle="…")
        sign_in = Gtk.Button(label="Sign In Again", valign=Gtk.Align.CENTER)
        sign_in.connect("clicked", lambda *_: self.client.sign_in())
        self.account_row.add_suffix(sign_in)
        g.add(self.account_row)
        self.cli_row = Adw.ActionRow(
            title="proton-drive CLI", subtitle="…", subtitle_selectable=True
        )
        g.add(self.cli_row)
        page.add(g)
        return page

    # ================================================================ updates

    def _on_config(self, cfg: dict):
        self.config = cfg
        self._loading = True
        self.quick_row.set_value(cfg.get("quick_check_minutes", 5))
        self.full_row.set_value(cfg.get("full_check_hours", 2))
        self.sweep_row.set_value(cfg.get("sweep_folders", 10))
        self.transfers_row.set_value(cfg.get("max_transfers", 2))
        self.location_row.set_subtitle(
            GLib.markup_escape_text(cfg.get("mirror_dir", "~/ProtonDrive"))
        )
        self._loading = False
        self._update_sweep_hint()

    def _on_mirror(self, st: dict):
        self.mirror = st
        self._update_sweep_hint()
        for row in self.folder_rows:
            self.folders_group.remove(row)
        self.folder_rows = []
        roots, names = st.get("roots", []), st.get("root_names", [])
        self.empty_row.set_visible(not roots)
        for loc, name in zip(roots, names, strict=False):
            row = Adw.ActionRow(title=GLib.markup_escape_text(name))
            row.add_prefix(Gtk.Image(icon_name="pdc-folder", pixel_size=24))
            rm = Gtk.Button(
                icon_name="user-trash-symbolic",
                tooltip_text="Stop Mirroring",
                css_classes=["flat"],
                valign=Gtk.Align.CENTER,
            )
            rm.connect("clicked", self._remove_folder, loc, name)
            row.add_suffix(rm)
            self.folders_group.add(row)
            self.folder_rows.append(row)
        if roots:
            self.folders_group.set_description(
                f"Checking these folders takes {_duration(st.get('estimate_seconds', 0))}."
            )
        else:
            self.folders_group.set_description(None)
        state = st.get("state", "off")
        last = st.get("last_sync", 0)
        text = {
            "off": "Off",
            "idle": f"Up to date · {st.get('files', 0)} files, "
            f"{GLib.format_size(st.get('bytes', 0))}"
            + (f" · checked {format_time(last)}" if last else ""),
            "syncing": "Updating…",
            "error": st.get("message") or "Something went wrong",
        }.get(state, state)
        self.status_row.set_subtitle(GLib.markup_escape_text(text))
        self.sync_btn.set_sensitive(bool(roots) and state != "syncing")
        if st.get("dir"):
            self.location_row.set_subtitle(GLib.markup_escape_text(_home_relative(st["dir"])))

    def _on_status(self, status: dict):
        labels = {
            "online": "Signed in",
            "offline": "Offline",
            "signed-out": "Signed out",
            "signing-in": "Waiting for sign-in…",
            "starting": "Starting…",
            "error": status.get("message", "Error"),
        }
        self.account_row.set_subtitle(labels.get(status.get("state"), status.get("state", "")))
        if status.get("cli_version"):
            note = " (not the tested version)" if status.get("cli_untested") else ""
            self.cli_row.set_subtitle(GLib.markup_escape_text(status["cli_version"] + note))

    # ================================================================ actions

    def _update_sweep_hint(self) -> None:
        """Explain the sweep setting in terms of this mirror: how often each folder is seen."""
        base = "Rechecks folders in turn, which catches edits that keep the same size."
        roots = self.mirror.get("roots", [])
        folders = self.mirror.get("folders", 0) + len(roots)
        sweep = int(self.sweep_row.get_value()) or 1
        quick = int(self.quick_row.get_value()) or 1
        if not roots or not folders:
            self.sweep_row.set_subtitle(base)
            return
        rounds = -(-folders // sweep)  # ceiling division
        every = rounds * quick
        when = (
            f"{every} minute{'s' if every != 1 else ''}"
            if every < 120
            else f"{round(every / 60, 1):g} hours"
        )
        self.sweep_row.set_subtitle(
            f"{base} With {folders} folders, each is rechecked about every {when}."
        )

    def _on_spin(self, row, _pspec, key):
        if key in ("sweep_folders", "quick_check_minutes"):
            self._update_sweep_hint()
        if self._loading:
            return
        value = int(row.get_value())
        if self.config.get(key) != value:
            self.client.set_config({key: value})

    def _change_location(self, *_):
        dialog = Gtk.FileDialog(title="Choose Mirror Location", modal=True)

        def done(d, res):
            try:
                folder = d.select_folder_finish(res)
            except GLib.Error:
                return
            path = os.path.join(folder.get_path(), "ProtonDrive")
            confirm(
                self,
                "Move Mirror?",
                f"The mirror will move to {_home_relative(path)}.",
                "Move",
                lambda: self.client.set_config({"mirror_dir": path}),
                destructive=False,
            )

        dialog.select_folder(self.window, None, done)

    def _open_mirror(self, *_):
        path = self.mirror.get("dir")
        if path and os.path.isdir(path):
            Gtk.FileLauncher(file=Gio.File.new_for_path(path)).launch(self.window, None, None)
        else:
            self.add_toast(Adw.Toast(title="The mirror folder hasn't been created yet"))

    def _add_folder(self, *_):
        roots = set(self.mirror.get("roots", []))

        def picked(location, trail):
            if location in roots:
                return
            self.client.set_config({"mirror_folders": [*self.mirror.get("roots", []), location]})

        FolderPicker(self.client, "Mirror Folder", "Mirror", picked, exclude=roots).present(self)

    def _remove_folder(self, _btn, location, name):
        def remove():
            roots = [r for r in self.mirror.get("roots", []) if r != location]
            self.client.set_config({"mirror_folders": roots})

        confirm(
            self,
            f"Stop Mirroring “{name}”?",
            "The local copies are removed from this computer. Nothing on Drive changes.",
            "Stop Mirroring",
            remove,
        )
