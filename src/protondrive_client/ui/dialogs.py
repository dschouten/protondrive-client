"""Dialogs: name entry, confirmation, Drive folder picker, properties."""

from __future__ import annotations

from collections.abc import Callable

from gi.repository import Adw, Gio, GLib, Gtk

from ..core import paths as P
from .client import DaemonClient
from .items import NodeItem


def invalid_name_reason(name: str) -> str | None:
    if not name.strip():
        return "Name can't be empty"
    if "/" in name:
        return "Name can't contain “/”"
    if name in (".", ".."):
        return f"“{name}” isn't a valid name"
    if len(name.encode()) > 255:
        return "Name is too long"
    return None


def ask_name(
    parent: Gtk.Widget,
    heading: str,
    accept: str,
    initial: str,
    on_accept: Callable[[str], None],
    *,
    select_stem: bool = False,
) -> None:
    """A small dialog with a name entry (New Folder, Rename)."""
    dialog = Adw.AlertDialog(heading=heading)
    dialog.add_response("cancel", "Cancel")
    dialog.add_response("ok", accept)
    dialog.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)
    dialog.set_default_response("ok")
    dialog.set_close_response("cancel")
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    entry = Gtk.Entry(text=initial, activates_default=True)
    error = Gtk.Label(xalign=0, css_classes=["caption", "error"], visible=False)
    box.append(entry)
    box.append(error)
    dialog.set_extra_child(box)

    def validate(*_):
        name = entry.get_text()
        reason = invalid_name_reason(name)
        unchanged = name == initial and accept == "Rename"
        error.set_label(reason or "")
        error.set_visible(bool(reason) and bool(name))
        dialog.set_response_enabled("ok", not reason and not unchanged)

    entry.connect("changed", validate)
    validate()

    def on_response(_d, response):
        if response == "ok":
            on_accept(entry.get_text().strip())

    dialog.connect("response", on_response)
    dialog.present(parent)

    def focus():
        entry.grab_focus()
        stem_end = initial.rfind(".") if select_stem and initial.rfind(".") > 0 else -1
        entry.select_region(0, stem_end)
        return False

    # After the dialog has focused the entry (which selects everything).
    GLib.timeout_add(120, focus)


def confirm(
    parent: Gtk.Widget,
    heading: str,
    body: str,
    accept: str,
    on_accept: Callable[[], None],
    *,
    destructive: bool = True,
) -> None:
    dialog = Adw.AlertDialog(heading=heading, body=body)
    dialog.add_response("cancel", "Cancel")
    dialog.add_response("ok", accept)
    dialog.set_response_appearance(
        "ok",
        Adw.ResponseAppearance.DESTRUCTIVE if destructive else Adw.ResponseAppearance.SUGGESTED,
    )
    dialog.set_close_response("cancel")
    dialog.connect("response", lambda _d, r: r == "ok" and on_accept())
    dialog.present(parent)


class FolderPicker(Adw.Dialog):
    """Pick a Drive folder (Move to…, choosing mirror folders)."""

    def __init__(
        self,
        client: DaemonClient,
        title: str,
        accept_label: str,
        on_pick: Callable[[str, list[tuple[str, str]]], None],
        exclude: set[str] | None = None,
        start: list[tuple[str, str]] | None = None,
        allow_section_root: bool = True,
    ):
        super().__init__(title=title, content_width=420, content_height=480)
        self.client = client
        self.on_pick = on_pick
        self.exclude = exclude or set()
        self.allow_section_root = allow_section_root
        self.trail = start or [(P.SECTIONS[P.MY_FILES], P.section_root(P.MY_FILES))]

        tv = Adw.ToolbarView()
        header = Adw.HeaderBar()
        self.up_btn = Gtk.Button(icon_name="go-up-symbolic", tooltip_text="Parent Folder")
        self.up_btn.connect("clicked", lambda *_: self._go(self.trail[:-1]))
        header.pack_start(self.up_btn)
        self.where = Adw.WindowTitle(title=title)
        header.set_title_widget(self.where)
        tv.add_top_bar(header)

        self.list = Gtk.ListBox(
            css_classes=["boxed-list"],
            selection_mode=Gtk.SelectionMode.NONE,
            margin_top=12,
            margin_bottom=12,
            margin_start=12,
            margin_end=12,
            valign=Gtk.Align.START,
        )
        self.list.connect("row-activated", self._on_row)
        self.stack = Gtk.Stack()
        sw = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        sw.set_child(self.list)
        self.stack.add_named(sw, "list")
        self.stack.add_named(
            Adw.StatusPage(
                icon_name="folder-symbolic",
                title="No Folders",
                description="This folder has no subfolders.",
            ),
            "empty",
        )
        spin = Gtk.Box(halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        spin.append(Adw.Spinner(width_request=32, height_request=32))
        self.stack.add_named(spin, "loading")
        tv.set_content(self.stack)

        bottom = Gtk.Box(
            spacing=12,
            margin_top=6,
            margin_bottom=12,
            margin_start=12,
            margin_end=12,
            halign=Gtk.Align.END,
        )
        cancel = Gtk.Button(label="Cancel")
        cancel.connect("clicked", lambda *_: self.close())
        self.accept = Gtk.Button(label=accept_label, css_classes=["suggested-action"])
        self.accept.connect("clicked", self._on_accept)
        bottom.append(cancel)
        bottom.append(self.accept)
        tv.add_bottom_bar(bottom)
        self.set_child(tv)

        self._token = client.connect_signal("NodesChanged", self._on_changed)
        self.connect("closed", lambda *_: client.disconnect_signal(self._token))
        self._go(self.trail)

    def _go(self, trail):
        if not trail:
            return
        self.trail = trail
        self.where.set_subtitle(" / ".join(n for n, _ in trail))
        self.up_btn.set_sensitive(len(trail) > 1)
        loc = trail[-1][1]
        ok = loc not in self.exclude and (self.allow_section_root or len(trail) > 1)
        self.accept.set_sensitive(ok)
        self.stack.set_visible_child_name("loading")
        self._load()

    def _load(self):
        loc = self.trail[-1][1]

        def done(result, error):
            if error or loc != self.trail[-1][1]:
                return
            nodes, listed_at, _refreshing = result
            folders = sorted(
                (NodeItem(n) for n in nodes if n.get("type") == "folder"), key=lambda i: i._sort_key
            )
            child = self.list.get_first_child()
            while child:
                nxt = child.get_next_sibling()
                self.list.remove(child)
                child = nxt
            for item in folders:
                row = Adw.ActionRow(title=GLib.markup_escape_text(item.name), activatable=True)
                row.add_prefix(Gtk.Image(gicon=item.gicon(), pixel_size=24))
                row.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
                row.item = item
                if item.location in self.exclude:
                    row.set_sensitive(False)
                self.list.append(row)
            if folders:
                self.stack.set_visible_child_name("list")
            elif listed_at:
                self.stack.set_visible_child_name("empty")

        self.client.list(loc, done)

    def _on_changed(self, location):
        if location in ("*", self.trail[-1][1]):
            self._load()

    def _on_row(self, _lb, row):
        self._go([*self.trail, (row.item.name, row.item.location)])

    def _on_accept(self, *_):
        self.on_pick(self.trail[-1][1], list(self.trail))
        self.close()


class PropertiesDialog(Adw.Dialog):
    def __init__(self, client: DaemonClient, item: NodeItem, where: str, mirror_path: str = ""):
        super().__init__(title="Properties", content_width=420)
        page = Adw.PreferencesPage()
        head = Adw.PreferencesGroup()
        icon = Gtk.Image(gicon=item.gicon(), pixel_size=96, margin_top=12)
        name = Gtk.Label(
            label=item.name,
            wrap=True,
            justify=Gtk.Justification.CENTER,
            css_classes=["title-2"],
            selectable=True,
        )
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin_bottom=12)
        box.append(icon)
        box.append(name)
        head.add(box)
        page.add(head)

        group = Adw.PreferencesGroup()
        if item.is_folder:
            self.contents = self._row(group, "Contents", "Calculating…")
            client.size(item.location, self._on_size)
        else:
            ctype = (
                Gio.content_type_from_mime_type(item.media_type or "")
                or Gio.content_type_guess(item.name, None)[0]
            )
            self._row(group, "Type", Gio.content_type_get_description(ctype))
            self._row(
                group,
                "Size",
                f"{item.size_text} ({item.size:,} bytes)" if item.size >= 0 else "Unknown",
            )
        self._row(group, "Location", where)
        if item.mtime:
            self._row(group, "Modified", _long_time(item.mtime))
        if getattr(item, "ctime", 0):
            self._row(group, "Created", _long_time(item.ctime))
        if item.trash_time:
            self._row(group, "Moved to Trash", _long_time(item.trash_time))
        if item.is_shared:
            self._row(group, "Sharing", "Shared")
        page.add(group)

        if mirror_path:
            mg = Adw.PreferencesGroup(title="On This Computer")
            row = self._row(mg, "Mirror Copy", mirror_path)
            btn = Gtk.Button(
                icon_name="folder-open-symbolic",
                valign=Gtk.Align.CENTER,
                tooltip_text="Show in Files",
                css_classes=["flat"],
            )
            btn.connect(
                "clicked",
                lambda *_: Gtk.FileLauncher(
                    file=Gio.File.new_for_path(mirror_path)
                ).open_containing_folder(self.get_root(), None, None),
            )
            row.add_suffix(btn)
            page.add(mg)

        tv = Adw.ToolbarView()
        tv.add_top_bar(Adw.HeaderBar())
        tv.set_content(page)
        self.set_child(tv)

    @staticmethod
    def _row(group, title, value):
        row = Adw.ActionRow(
            title=title,
            subtitle=GLib.markup_escape_text(value or ""),
            subtitle_selectable=True,
            css_classes=["property"],
        )
        group.add(row)
        return row

    def _on_size(self, result, error):
        if error:
            self.contents.set_subtitle("Unavailable")
            return
        size, count = result
        items = f"{count} item{'s' if count != 1 else ''}"
        self.contents.set_subtitle(f"{items}, {GLib.format_size(size)}")


def _long_time(ts: float) -> str:
    if not ts:
        return ""
    return GLib.DateTime.new_from_unix_local(int(ts)).format("%e %B %Y, %H:%M").strip()
