"""File operations for the main window: actions, context menus, drag and drop, opening.

Everything that changes Drive goes through the background service; this module only
gathers the user's intent (selection, dialogs, drops) and reports outcomes.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from typing import TYPE_CHECKING

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk

from ..core import paths as P
from .dialogs import FolderPicker, PropertiesDialog, ask_name, confirm
from .items import NodeItem
from .transfers import VISIBLE_KINDS, TransferIndicator

if TYPE_CHECKING:
    from .window import MainWindow

log = logging.getLogger(__name__)

DRAG_PREFIX = "pdc-items:"
SLOW_OPEN_MS = 5000  # after this, say in words that we're still waiting


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


class FileActions:
    def __init__(self, win: MainWindow):
        self.win = win
        self.client = win.client
        self.requests: dict[str, tuple[str, tuple, str]] = {}
        self.pending_open: dict[str, NodeItem] = {}  # job id -> item being opened
        self._opening: dict[str, dict] = {}  # item uid -> {"item", "timer", "toast"}
        self.pending_trash: dict[str, list[str]] = {}  # job -> names (for Undo)
        self.mirror_on = False
        self._popover: Gtk.PopoverMenu | None = None

        self.indicator = TransferIndicator(self.client, self.retry_for, self._on_job_finished)
        self.empty_trash_btn = Gtk.Button(
            icon_name="edit-clear-all-symbolic",
            tooltip_text="Empty Trash",
            action_name="win.empty-trash",
            visible=False,
        )
        self._install_actions()
        for view in (win.grid, win.columns):
            self._attach_controllers(view)
        win.selection.connect("selection-changed", lambda *_: self.update_actions())
        win.store.connect("items-changed", lambda *_: self.update_actions())
        self.client.connect_signal("JobFinished", self._on_any_job_finished)
        self.client.connect_signal("MirrorChanged", self._on_mirror)
        self.client.connect_signal("Notice", lambda t, b: win.toast(t))
        self.client.get_mirror_status(lambda st, e: e is None and self._on_mirror(st))

    # ================================================================ selection

    def selected(self) -> list[NodeItem]:
        m, sel = self.win.sort_model, self.win.selection
        return [m.get_item(i) for i in range(m.get_n_items()) if sel.is_selected(i)]

    def item_at(self, view: Gtk.Widget, x: float, y: float) -> NodeItem | None:
        w = view.pick(x, y, Gtk.PickFlags.DEFAULT)
        while w is not None and w is not view:
            item = getattr(w, "_pdc_item", None)
            if item is not None:
                return item
            w = w.get_parent()
        return None

    def _select_only(self, item: NodeItem) -> None:
        m = self.win.sort_model
        for i in range(m.get_n_items()):
            if m.get_item(i) is item:
                self.win.selection.select_item(i, True)
                return

    def _targets(self, item: NodeItem | None) -> list[NodeItem]:
        sel = self.selected()
        if item is not None and item not in sel:
            self._select_only(item)
            return [item]
        return sel

    # ================================================================ actions

    def _install_actions(self) -> None:
        app = self.win.get_application()
        self.actions: dict[str, Gio.SimpleAction] = {}

        def add(name, cb, accels=()):
            a = Gio.SimpleAction.new(name, None)
            a.connect("activate", lambda *_: cb())
            self.win.add_action(a)
            self.actions[name] = a
            if accels:
                app.set_accels_for_action(f"win.{name}", list(accels))

        add("open", self.open_selected)
        add("show-in-files", self.show_in_files)
        add("download", self.download)
        add("rename", self.rename, ["F2"])
        add("move-to", self.move_to)
        add("trash", self.trash, ["Delete", "KP_Delete"])
        add("delete", self.delete, ["<Shift>Delete"])
        add("restore", self.restore)
        add("properties", self.properties, ["<Alt>Return", "<Control>i"])
        add("new-folder", self.new_folder, ["<Control><Shift>n"])
        add("upload-files", self.upload_files)
        add("upload-folder", self.upload_folder)
        add("empty-trash", self.empty_trash)
        add("sync-now", self.sync_now)
        self.update_actions()

    def update_actions(self) -> None:
        win = self.win
        sel = self.selected()
        section = win.section
        in_trash = section == P.TRASH
        can_create = section == P.MY_FILES or (section == P.SHARED_WITH_ME and len(win.trail) > 1)
        one = len(sel) == 1
        enable = {
            "open": one and not in_trash,
            "show-in-files": one and bool(getattr(sel[0], "mirror_path", "")),
            "download": bool(sel) and not in_trash,
            "rename": one and not in_trash and can_create,
            "move-to": bool(sel) and section == P.MY_FILES,
            "trash": bool(sel) and not in_trash and can_create,
            "delete": bool(sel) and in_trash,
            "restore": bool(sel) and in_trash,
            "properties": one,
            "new-folder": can_create,
            "upload-files": can_create,
            "upload-folder": can_create,
            "empty-trash": in_trash and win.store.get_n_items() > 0,
            "sync-now": self.mirror_on,
        }
        for name, on in enable.items():
            self.actions[name].set_enabled(on)
        self.empty_trash_btn.set_visible(in_trash)

    # ================================================================ requests

    def start(
        self, method: str, args: tuple, sig: str, then: Callable[[str], None] | None = None
    ) -> None:
        def done(job_id, error):
            if error is not None:
                self.win.toast(error.message.split(":")[-1].strip() or "Request failed")
                return
            self.requests[job_id] = (method, args, sig)
            if then:
                then(job_id)

        self.client.job(method, args, sig, done)

    def retry_for(self, job_id: str) -> Callable[[], None] | None:
        req = self.requests.get(job_id)
        return (lambda: self.start(*req)) if req else None

    # ================================================================ operations

    def activate_item(self, item: NodeItem) -> None:
        if item.is_folder:
            self.win.navigate([*self.win.trail, (item.name, item.location)])
        elif self.win.section == P.TRASH:
            self.win.toast("Restore the file to open it")
        else:
            self.open_file(item)

    def open_selected(self) -> None:
        sel = self.selected()
        if len(sel) == 1:
            self.activate_item(sel[0])

    def open_file(self, item: NodeItem) -> None:
        if item.uid in self._opening:
            return  # already on its way (e.g. an impatient second double-click)
        # Immediate, local feedback before any reply from the service.
        item.opening = True
        self.win.busy.set(f"open:{item.uid}", True)
        self.win.toasts.set_cursor_from_name("progress")
        entry = {"item": item, "toast": None}
        entry["timer"] = GLib.timeout_add(SLOW_OPEN_MS, self._slow_open, item.uid)
        self._opening[item.uid] = entry

        def done(job_id, error):
            if error is not None:
                self._open_finished(item.uid)
                self.win.toast(f"Couldn't open “{item.name}”")
                return
            self.pending_open[job_id] = item

        self.client.open_for_edit(item.location, done)

    def _slow_open(self, uid: str) -> bool:
        entry = self._opening.get(uid)
        if entry is not None:
            entry["timer"] = None
            toast = Adw.Toast(
                title=GLib.markup_escape_text(
                    f"Opening “{entry['item'].name}”… waiting for Proton Drive"
                ),
                timeout=0,
            )
            entry["toast"] = toast
            self.win.toasts.add_toast(toast)
        return False

    def _open_finished(self, uid: str) -> None:
        entry = self._opening.pop(uid, None)
        if entry is None:
            return
        entry["item"].opening = False
        if entry["timer"] is not None:
            GLib.source_remove(entry["timer"])
        if entry["toast"] is not None:
            entry["toast"].dismiss()
        self.win.busy.set(f"open:{uid}", False)
        if not self._opening:
            self.win.toasts.set_cursor(None)

    def reset_opening(self) -> None:
        """Forget pending opens (e.g. the background service restarted)."""
        for uid in list(self._opening):
            self._open_finished(uid)
        self.pending_open.clear()

    def _launch(self, path: str) -> None:
        if os.environ.get("PDC_SCREENSHOT"):
            return  # headless screenshot runs never start other apps
        launcher = Gtk.FileLauncher(file=Gio.File.new_for_path(path))

        def done(lnch, res):
            try:
                lnch.launch_finish(res)
            except GLib.Error as e:
                if not e.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED):
                    self.win.toast("No app is available to open this file")

        launcher.launch(self.win, None, done)

    def show_in_files(self) -> None:
        sel = self.selected()
        if len(sel) == 1 and sel[0].mirror_path:
            Gtk.FileLauncher(file=Gio.File.new_for_path(sel[0].mirror_path)).open_containing_folder(
                self.win, None, None
            )

    def download(self) -> None:
        locs = [i.location for i in self.selected()]
        if not locs:
            return

        def done(d, res):
            try:
                folder = d.select_folder_finish(res)
            except GLib.Error:
                return
            self.start("Download", (locs, folder.get_path()), "(ass)")

        Gtk.FileDialog(title="Download To", accept_label="Download").select_folder(
            self.win, None, done
        )

    def rename(self) -> None:
        sel = self.selected()
        if len(sel) != 1:
            return
        item = sel[0]
        ask_name(
            self.win,
            "Rename Folder" if item.is_folder else "Rename File",
            "Rename",
            item.name,
            lambda new: self.start("Rename", (item.location, new), "(ss)"),
            select_stem=not item.is_folder,
        )

    def new_folder(self) -> None:
        parent = self.win.location
        ask_name(
            self.win,
            "New Folder",
            "Create",
            "New Folder",
            lambda name: self.start("Mkdir", (parent, name), "(ss)"),
        )

    def move_to(self) -> None:
        sel = self.selected()
        if not sel:
            return
        locs = [i.location for i in sel]
        FolderPicker(
            self.client,
            f"Move {_plural(len(sel), 'Item')}",
            "Move Here",
            lambda target, _t: self.start("Move", (locs, target), "(ass)"),
            exclude=set(locs) | {self.win.location},
            start=list(self.win.trail) if self.win.section == P.MY_FILES else None,
        ).present(self.win)

    def trash(self) -> None:
        sel = self.selected()
        if not sel or self.win.section == P.TRASH:
            return
        names = [i.name for i in sel]
        self.start(
            "Trash",
            ([i.location for i in sel],),
            "(as)",
            then=lambda jid: self.pending_trash.__setitem__(jid, names),
        )

    def delete(self) -> None:
        sel = self.selected()
        if not sel:
            return
        what = f"“{sel[0].name}”" if len(sel) == 1 else _plural(len(sel), "item")
        confirm(
            self.win,
            f"Permanently Delete {what}?",
            "Permanently deleted items can't be restored.",
            "Delete",
            lambda: self.start("Delete", ([i.location for i in sel],), "(as)"),
        )

    def restore(self) -> None:
        sel = self.selected()
        if sel:
            self.start("Restore", ([i.location for i in sel],), "(as)")

    def empty_trash(self) -> None:
        confirm(
            self.win,
            "Empty Trash?",
            "All items in the Trash will be permanently deleted.",
            "Empty Trash",
            lambda: self.start("EmptyTrash", (), "()"),
        )

    def upload_files(self) -> None:
        parent = self.win.location

        def done(d, res):
            try:
                files = d.open_multiple_finish(res)
            except GLib.Error:
                return
            paths = [f.get_path() for f in files if f.get_path()]
            if paths:
                self.start("Upload", (paths, parent), "(ass)")

        Gtk.FileDialog(title="Upload Files", accept_label="Upload").open_multiple(
            self.win, None, done
        )

    def upload_folder(self) -> None:
        parent = self.win.location

        def done(d, res):
            try:
                folder = d.select_folder_finish(res)
            except GLib.Error:
                return
            self.start("Upload", ([folder.get_path()], parent), "(ass)")

        Gtk.FileDialog(title="Upload Folder", accept_label="Upload").select_folder(
            self.win, None, done
        )

    def properties(self) -> None:
        sel = self.selected()
        if len(sel) == 1:
            where = " / ".join(n for n, _ in self.win.trail)
            PropertiesDialog(
                self.client, sel[0], where, getattr(sel[0], "mirror_path", "")
            ).present(self.win)

    def sync_now(self) -> None:
        self.client.sync_now()
        self.win.toast("Checking mirrored folders for changes")

    # ================================================================ outcomes

    def _on_job_finished(self, job: dict) -> None:
        """Jobs shown in the transfer indicator."""
        jid, state, kind = job.get("id"), job.get("state"), job.get("kind")
        if kind == "open":
            return  # handled in _on_any_job_finished
        if state == "done" and kind in ("upload", "download") and jid in self.requests:
            title = (
                job.get("title", "")
                .replace("Uploading", "Uploaded")
                .replace("Downloading", "Downloaded")
            )
            self.win.toast(title)
            self._notify(title)
        elif state == "failed" and kind in ("upload", "download"):
            self._notify(f"{job.get('title', 'Transfer')} failed", job.get("error_message", ""))

    def _on_any_job_finished(self, job: dict) -> None:
        """Quick operations not shown in the indicator: report failures, offer Undo."""
        jid, state, kind = job.get("id"), job.get("state"), job.get("kind")
        if jid in self.pending_open:
            item = self.pending_open.pop(jid)
            self._open_finished(item.uid)
            if state == "done" and job.get("result"):
                self._launch(job["result"])
            elif state == "failed":
                msg = job.get("error_message") or "Something went wrong"
                self.win.toast(f"Couldn't open “{item.name}”: {msg}")
            return
        if kind in VISIBLE_KINDS:
            return
        if state == "failed":
            msg = job.get("error_message") or "Something went wrong"
            self.win.toast(f"{job.get('title', 'Operation')} failed: {msg}")
        elif state == "done" and jid in self.pending_trash:
            names = self.pending_trash.pop(jid)
            toast = Adw.Toast(
                title=GLib.markup_escape_text(
                    f"“{names[0]}” moved to Trash"
                    if len(names) == 1
                    else f"{_plural(len(names), 'item')} moved to Trash"
                ),
                button_label="Undo",
                timeout=6,
            )
            locs = [P.section_root(P.TRASH) + "/" + P.escape_name(n) for n in names]
            toast.connect("button-clicked", lambda *_: self.start("Restore", (locs,), "(as)"))
            self.win.toasts.add_toast(toast)

    def _notify(self, title: str, body: str = "") -> None:
        if self.win.is_active():
            return
        n = Gio.Notification.new(title)
        if body:
            n.set_body(body)
        self.win.get_application().send_notification("transfers", n)

    def _on_mirror(self, status: dict) -> None:
        self.mirror_on = bool(status.get("roots"))
        if status.get("state") == "idle":
            # A mirror update finished: local copies may have appeared or moved.
            store = self.win.store
            self.after_load([store.get_item(i) for i in range(store.get_n_items())])
        self.update_actions()

    def after_load(self, items: list[NodeItem]) -> None:
        """Look up local mirror copies so drag-out and Show in Files work instantly."""
        if not self.mirror_on or not items:
            return
        location = self.win.location

        def done(paths, error):
            if error or location != self.win.location:
                return
            for item, path in zip(items, paths, strict=False):
                item.mirror_path = path
            self.update_actions()

        self.client.mirror_paths([i.location for i in items], done)

    # ================================================================ context menus

    def _attach_controllers(self, view: Gtk.Widget) -> None:
        click = Gtk.GestureClick(button=Gdk.BUTTON_SECONDARY)
        click.connect("pressed", self._on_right_click, view)
        view.add_controller(click)
        press = Gtk.GestureLongPress(touch_only=True)
        press.connect("pressed", lambda g, x, y: self._show_menu(view, x, y))
        view.add_controller(press)

        drag = Gtk.DragSource(actions=Gdk.DragAction.COPY | Gdk.DragAction.MOVE)
        drag.connect("prepare", self._on_drag_prepare, view)
        drag.connect("drag-begin", self._on_drag_begin)
        view.add_controller(drag)

        drop = Gtk.DropTarget(actions=Gdk.DragAction.COPY | Gdk.DragAction.MOVE)
        drop.set_gtypes([Gdk.FileList, GObject.TYPE_STRING])
        drop.connect("drop", self._on_drop, view)
        view.add_controller(drop)

    def _on_right_click(self, gesture, _n, x, y, view):
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        self._show_menu(view, x, y)

    def _show_menu(self, view, x, y) -> None:
        item = self.item_at(view, x, y)
        if item is None:
            self.win.selection.unselect_all()
            menu = self._background_menu()
        else:
            self._targets(item)
            menu = self._item_menu(item)
        if self._popover is not None:
            self._popover.unparent()
        pop = Gtk.PopoverMenu.new_from_model(menu)
        pop.set_parent(view)
        pop.set_has_arrow(False)
        pop.set_halign(Gtk.Align.START)
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
        pop.set_pointing_to(rect)
        self._popover = pop
        pop.popup()

    def _item_menu(self, item: NodeItem) -> Gio.Menu:
        menu = Gio.Menu()
        if self.win.section == P.TRASH:
            s = Gio.Menu()
            s.append("Restore From Trash", "win.restore")
            s.append("Delete Permanently…", "win.delete")
            menu.append_section(None, s)
        else:
            s = Gio.Menu()
            s.append("Open", "win.open")
            if getattr(item, "mirror_path", ""):
                s.append("Show in Files", "win.show-in-files")
            menu.append_section(None, s)
            s = Gio.Menu()
            s.append("Download To…", "win.download")
            menu.append_section(None, s)
            s = Gio.Menu()
            s.append("Rename…", "win.rename")
            s.append("Move To…", "win.move-to")
            s.append("Move to Trash", "win.trash")
            menu.append_section(None, s)
        s = Gio.Menu()
        s.append("Properties", "win.properties")
        menu.append_section(None, s)
        return menu

    def _background_menu(self) -> Gio.Menu:
        menu = Gio.Menu()
        if self.win.section == P.TRASH:
            s = Gio.Menu()
            s.append("Empty Trash…", "win.empty-trash")
            menu.append_section(None, s)
        else:
            s = Gio.Menu()
            s.append("New Folder…", "win.new-folder")
            s.append("Upload Files…", "win.upload-files")
            s.append("Upload Folder…", "win.upload-folder")
            menu.append_section(None, s)
        s = Gio.Menu()
        s.append("Refresh", "win.refresh")
        s.append("Properties", "win.properties")
        menu.append_section(None, s)
        return menu

    # ================================================================ drag and drop

    def _on_drag_prepare(self, source, x, y, view):
        item = self.item_at(view, x, y)
        if item is None or self.win.section == P.TRASH:
            return None
        items = self._targets(item)
        self._drag_items = items
        providers = [
            Gdk.ContentProvider.new_for_value(
                GObject.Value(str, DRAG_PREFIX + "\n".join(i.location for i in items))
            )
        ]
        # Dragging out to Files/other apps works for items that have a mirror copy.
        paths = [getattr(i, "mirror_path", "") for i in items]
        if all(paths):
            files = Gdk.FileList.new_from_array([Gio.File.new_for_path(p) for p in paths])
            providers.insert(
                0, Gdk.ContentProvider.new_for_value(GObject.Value(Gdk.FileList, files))
            )
        return Gdk.ContentProvider.new_union(providers)

    def _on_drag_begin(self, source, _drag):
        items = getattr(self, "_drag_items", [])
        if not items:
            return
        theme = Gtk.IconTheme.get_for_display(self.win.get_display())
        paintable = theme.lookup_by_gicon(
            items[0].gicon(), 48, self.win.get_scale_factor(), Gtk.TextDirection.NONE, 0
        )
        source.set_icon(paintable, 24, 24)

    def _on_drop(self, _target, value, x, y, view):
        item = self.item_at(view, x, y)
        dest = item.location if item is not None and item.is_folder else self.win.location
        if not self.actions["upload-files"].get_enabled() and (item is None or not item.is_folder):
            self.win.toast("You can't add items here")
            return False
        if isinstance(value, str):
            if not value.startswith(DRAG_PREFIX):
                return False
            locs = value[len(DRAG_PREFIX) :].split("\n")
            if dest in locs or (item is None and dest == self.win.location):
                return False  # dropped onto itself or its own folder
            self.start("Move", (locs, dest), "(ass)")
            return True
        if isinstance(value, Gdk.FileList):
            paths = [f.get_path() for f in value.get_files() if f.get_path()]
            if not paths:
                self.win.toast("Only local files can be uploaded")
                return False
            self.start("Upload", (paths, dest), "(ass)")
            return True
        return False
