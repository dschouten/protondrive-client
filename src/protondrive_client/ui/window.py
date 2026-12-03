"""The main window: a stripped-down GNOME Files for Proton Drive (read-only browsing)."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from gi.repository import Adw, Gio, GLib, GObject, Gtk

from ..core import paths as P
from .busybar import BusyBar
from .client import DaemonClient
from .file_actions import FileActions
from .items import (
    NodeItem,
    folders_first_sorter,
    mtime_sorter,
    name_sorter,
    size_sorter,
    trash_sorter,
)
from .pathbar import SECTION_ICONS, PathBar

log = logging.getLogger(__name__)

Trail = list[tuple[str, str]]  # [(display name, location)]

EMPTY_PAGES = {
    P.MY_FILES: ("folder-symbolic", "Folder Is Empty", ""),
    P.SHARED_WITH_ME: (
        "folder-publicshare-symbolic",
        "Nothing Shared With You",
        "Files and folders others share with you appear here.",
    ),
    P.TRASH: ("user-trash-symbolic", "Trash Is Empty", ""),
}


def _state_path() -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return base / "protondrive-client" / "ui-state.json"


def _load_state() -> dict[str, Any]:
    try:
        return json.loads(_state_path().read_text())
    except (OSError, ValueError):
        return {}


def _save_state(state: dict[str, Any]) -> None:
    try:
        p = _state_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(state))
    except OSError:
        pass


def section_trail(section: str) -> Trail:
    return [(P.SECTIONS[section], P.section_root(section))]


def trail_from_text(text: str) -> Trail | None:
    """'/my-files/A/B' (or 'my-files/A/B', or 'A/B' relative to My files) to a trail."""
    segs = [s for s in P.split_segments(text if text.startswith("/") else "/" + text) if s]
    if not segs:
        return None
    if segs[0] not in P.SECTIONS:
        segs = [P.MY_FILES, *segs]
    section, rest = segs[0], segs[1:]
    trail = section_trail(section)
    for i, name in enumerate(rest):
        trail.append((name, P.join_segments([section, *rest[: i + 1]])))
    return trail


def _icon_with_spinner(size: int) -> Gtk.Overlay:
    """An item icon with a small spinner in its corner, shown while the item is opening."""
    overlay = Gtk.Overlay(child=Gtk.Image(pixel_size=size), halign=Gtk.Align.CENTER)
    spin = max(12, size // 3)
    spinner = Adw.Spinner(
        width_request=spin,
        height_request=spin,
        visible=False,
        halign=Gtk.Align.END,
        valign=Gtk.Align.END,
        css_classes=["pdc-item-spinner"],
    )
    overlay.add_overlay(spinner)
    overlay._pdc_spinner = spinner
    return overlay


def _bind_spinner(li, item, icon: Gtk.Overlay) -> None:
    _unbind_spinner(li)
    li._pdc_binding = item.bind_property(
        "opening", icon._pdc_spinner, "visible", GObject.BindingFlags.SYNC_CREATE
    )


def _unbind_spinner(li) -> None:
    binding = getattr(li, "_pdc_binding", None)
    if binding is not None:
        binding.unbind()
        li._pdc_binding = None


class MainWindow(Adw.ApplicationWindow):
    __gtype_name__ = "PdcMainWindow"

    def __init__(self, app: Adw.Application, client: DaemonClient):
        super().__init__(application=app, title="Proton Drive Client")
        self.client = client
        self._ui_state = _load_state()
        self.set_default_size(self._ui_state.get("width", 1000), self._ui_state.get("height", 660))
        if self._ui_state.get("header_tint", True):
            self.add_css_class("pdc-tint")

        self.trail: Trail = section_trail(P.MY_FILES)
        self._back: list[Trail] = []
        self._fwd: list[Trail] = []
        self._listed_at = 0.0
        self._refreshing = False
        self._list_error: tuple[str, str] | None = None  # (kind, message) for current location
        self._status: dict[str, Any] = {"state": "starting"}
        self._service_down = False
        self._view_mode = self._ui_state.get("view", "grid")
        self._search_text = ""
        self._suppress_sidebar = False

        self._build()
        self._install_actions()
        self.actions = FileActions(self)
        # Header-bar extras owned by FileActions, left of the search button (as in Files).
        self.content_header.pack_end(self.actions.indicator)
        self.content_header.pack_end(self.actions.empty_trash_btn)
        self._connect_client()
        self.connect("close-request", self._on_close)
        self.client.get_status(self._on_status_reply)
        self.navigate(self.trail, push=False)

    # ================================================================ building

    def _build(self) -> None:
        self.toasts = Adw.ToastOverlay()
        self.split = Adw.OverlaySplitView(min_sidebar_width=200, max_sidebar_width=260)
        self.toasts.set_child(self.split)
        self.set_content(self.toasts)

        bp = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 560sp"))
        bp.add_setter(self.split, "collapsed", GObject.Value(bool, True))
        self.add_breakpoint(bp)

        self.split.set_sidebar(self._build_sidebar())
        self.split.set_content(self._build_content())
        # Narrow windows: drop secondary header buttons (still on the keyboard), as Files does.
        bp.add_setter(self.fwd_btn, "visible", GObject.Value(bool, False))
        bp.add_setter(self.view_btn, "visible", GObject.Value(bool, False))
        self.set_size_request(360, 320)

    def _build_sidebar(self) -> Gtk.Widget:
        tv = Adw.ToolbarView()
        header = Adw.HeaderBar(show_title=True)
        header.set_title_widget(Adw.WindowTitle(title="Proton Drive"))
        tv.add_top_bar(header)

        self.sidebar = Gtk.ListBox(
            css_classes=["navigation-sidebar"], selection_mode=Gtk.SelectionMode.SINGLE
        )
        self._sidebar_rows: dict[str, Gtk.ListBoxRow] = {}
        for section, label in P.SECTIONS.items():
            row = Gtk.ListBoxRow()
            box = Gtk.Box(spacing=12, margin_start=6, margin_end=6, margin_top=4, margin_bottom=4)
            box.append(Gtk.Image(icon_name=SECTION_ICONS[section]))
            box.append(Gtk.Label(label=label, xalign=0, hexpand=True))
            row.set_child(box)
            row.section = section
            self.sidebar.append(row)
            self._sidebar_rows[section] = row
        self.sidebar.connect("row-selected", self._on_sidebar_selected)
        scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        scroller.set_child(self.sidebar)
        tv.set_content(scroller)
        return tv

    def _build_content(self) -> Gtk.Widget:
        tv = Adw.ToolbarView(top_bar_style=Adw.ToolbarStyle.FLAT)
        header = Adw.HeaderBar(show_title=True)
        self.content_header = header

        toggle = Gtk.ToggleButton(icon_name="sidebar-show-symbolic", tooltip_text="Show Sidebar")
        self.split.bind_property("collapsed", toggle, "visible", GObject.BindingFlags.SYNC_CREATE)
        self.split.bind_property(
            "show-sidebar",
            toggle,
            "active",
            GObject.BindingFlags.SYNC_CREATE | GObject.BindingFlags.BIDIRECTIONAL,
        )
        header.pack_start(toggle)
        self.back_btn = Gtk.Button(
            icon_name="go-previous-symbolic", tooltip_text="Back", action_name="win.back"
        )
        self.fwd_btn = Gtk.Button(
            icon_name="go-next-symbolic", tooltip_text="Forward", action_name="win.forward"
        )
        header.pack_start(self.back_btn)
        header.pack_start(self.fwd_btn)

        # Title: path bar, or the search entry while searching (as in Files).
        self.pathbar = PathBar()
        self.pathbar.connect("segment-activated", self._on_segment)
        self.pathbar.connect("path-entered", self._on_path_entered)
        self.search_entry = Gtk.SearchEntry(
            placeholder_text="Search current folder", hexpand=True, valign=Gtk.Align.CENTER
        )
        self.search_entry.connect("search-changed", self._on_search_changed)
        self.search_entry.connect("stop-search", lambda *_: self.search_btn.set_active(False))
        self.search_entry.set_key_capture_widget(self)
        self.title_stack = Gtk.Stack(
            transition_type=Gtk.StackTransitionType.CROSSFADE, hexpand=True
        )
        self.title_stack.add_named(self.pathbar, "path")
        self.title_stack.add_named(self.search_entry, "search")
        clamp = Adw.Clamp(
            maximum_size=760, tightening_threshold=500, hexpand=True, child=self.title_stack
        )
        header.set_title_widget(clamp)

        menu = Gio.Menu()
        sec = Gio.Menu()
        sec.append("New Folder…", "win.new-folder")
        sec.append("Upload Files…", "win.upload-files")
        sec.append("Upload Folder…", "win.upload-folder")
        menu.append_section(None, sec)
        sec = Gio.Menu()
        sec.append("Refresh", "win.refresh")
        sec.append("Enter Location", "win.location")
        sec.append("Sync Mirror Now", "win.sync-now")
        menu.append_section(None, sec)
        sec = Gio.Menu()
        sec.append("Preferences", "app.preferences")
        menu.append_section(None, sec)
        sec = Gio.Menu()
        sec.append("Sign In Again…", "app.sign-in")
        sec.append("About Proton Drive Client", "app.about")
        menu.append_section(None, sec)
        header.pack_end(
            Gtk.MenuButton(
                icon_name="open-menu-symbolic",
                menu_model=menu,
                tooltip_text="Main Menu",
                primary=True,
            )
        )
        self.view_btn = Gtk.Button(action_name="win.toggle-view")
        header.pack_end(self.view_btn)
        self.search_btn = Gtk.ToggleButton(
            icon_name="system-search-symbolic", tooltip_text="Search"
        )
        self.search_btn.connect("toggled", self._on_search_toggled)
        header.pack_end(self.search_btn)
        tv.add_top_bar(header)

        self.banner = Adw.Banner(revealed=False)
        self.banner.connect("button-clicked", self._on_banner_button)
        tv.add_top_bar(self.banner)

        # Model: store -> filter -> sort -> selection, shared by both views.
        self.store = Gio.ListStore(item_type=NodeItem)
        self.filter = Gtk.CustomFilter.new(self._filter_func)
        filtered = Gtk.FilterListModel(model=self.store, filter=self.filter)
        self.sorter = Gtk.MultiSorter()
        self.sorter.append(folders_first_sorter())
        self.sort_model = Gtk.SortListModel(model=filtered, sorter=self.sorter)
        self.selection = Gtk.MultiSelection(model=self.sort_model)

        self.stack = Gtk.Stack(
            transition_type=Gtk.StackTransitionType.CROSSFADE, transition_duration=120, vexpand=True
        )
        self.stack.add_named(self._build_grid(), "grid")
        self.stack.add_named(self._build_list(), "list")
        self.status_page = Adw.StatusPage()
        self.stack.add_named(self.status_page, "status")
        spinner_box = Gtk.Box(halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        spinner_box.append(Adw.Spinner(width_request=48, height_request=48))
        self.stack.add_named(spinner_box, "loading")
        # The busy bar floats over the top edge of the file area (no layout shift).
        self.busy = BusyBar()
        content = Gtk.Overlay(child=self.stack)
        content.add_overlay(self.busy)
        tv.set_content(content)
        self._update_view_button()
        return tv

    def _build_grid(self) -> Gtk.Widget:
        factory = Gtk.SignalListItemFactory()

        def setup(_f, li):
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, width_request=104)
            box.append(_icon_with_spinner(64))
            box.append(
                Gtk.Label(
                    wrap=True,
                    wrap_mode=2,
                    lines=2,
                    ellipsize=2,
                    justify=2,
                    max_width_chars=14,
                    css_classes=["pdc-grid-label"],
                )
            )
            li.set_child(box)

        def bind(_f, li):
            item: NodeItem = li.get_item()
            box = li.get_child()
            icon, label = box.get_first_child(), box.get_last_child()
            icon.get_child().set_from_gicon(item.gicon())
            _bind_spinner(li, item, icon)
            label.set_label(item.name)
            box.set_tooltip_text(item.name)
            box._pdc_item = item  # lets context menus and drops find the item

        factory.connect("setup", setup)
        factory.connect("bind", bind)
        factory.connect("unbind", lambda _f, li: _unbind_spinner(li))
        self.grid = Gtk.GridView(
            model=self.selection,
            factory=factory,
            max_columns=20,
            min_columns=2,
            enable_rubberband=True,
            css_classes=["pdc-grid"],
        )
        self.grid.connect("activate", self._on_activate)
        sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        sw.set_child(self.grid)
        return sw

    def _build_list(self) -> Gtk.Widget:
        self.columns = Gtk.ColumnView(
            model=self.selection,
            show_row_separators=False,
            enable_rubberband=True,
            reorderable=False,
            css_classes=["data-table"],
        )
        self.columns.connect("activate", self._on_activate)

        def name_factory():
            f = Gtk.SignalListItemFactory()

            def setup(_f, li):
                box = Gtk.Box(spacing=10)
                box.append(_icon_with_spinner(24))
                box.append(Gtk.Label(xalign=0, ellipsize=3, hexpand=True))
                li.set_child(box)

            def bind(_f, li):
                item, box = li.get_item(), li.get_child()
                box.get_first_child().get_child().set_from_gicon(item.gicon())
                _bind_spinner(li, item, box.get_first_child())
                box.get_last_child().set_label(item.name)
                box._pdc_item = item

            f.connect("setup", setup)
            f.connect("bind", bind)
            f.connect("unbind", lambda _f, li: _unbind_spinner(li))
            return f

        def text_factory(attr: str, xalign: float):
            f = Gtk.SignalListItemFactory()
            f.connect(
                "setup",
                lambda _f, li: li.set_child(Gtk.Label(xalign=xalign, css_classes=["pdc-dim"])),
            )

            def bind(_f, li):
                label = li.get_child()
                label.set_label(getattr(li.get_item(), attr))
                label._pdc_item = li.get_item()

            f.connect("bind", bind)
            return f

        self.col_name = Gtk.ColumnViewColumn(
            title="Name", factory=name_factory(), expand=True, sorter=name_sorter(), resizable=True
        )
        col_size = Gtk.ColumnViewColumn(
            title="Size",
            factory=text_factory("size_text", 1.0),
            sorter=size_sorter(),
            fixed_width=110,
        )
        col_mtime = Gtk.ColumnViewColumn(
            title="Modified",
            factory=text_factory("mtime_text", 0.0),
            sorter=mtime_sorter(),
            fixed_width=150,
        )
        self.col_trash = Gtk.ColumnViewColumn(
            title="Trashed",
            factory=text_factory("trash_text", 0.0),
            sorter=trash_sorter(),
            fixed_width=150,
            visible=False,
        )
        for c in (self.col_name, col_size, col_mtime, self.col_trash):
            self.columns.append_column(c)
        self.sorter.append(self.columns.get_sorter())
        self.columns.sort_by_column(self.col_name, Gtk.SortType.ASCENDING)
        sw = Gtk.ScrolledWindow()
        sw.set_child(self.columns)
        return sw

    # ================================================================ actions

    def _install_actions(self) -> None:
        def add(name, cb, accels=()):
            a = Gio.SimpleAction.new(name, None)
            a.connect("activate", lambda *_: cb())
            self.add_action(a)
            if accels:
                self.get_application().set_accels_for_action(f"win.{name}", list(accels))
            return a

        self._a_back = add("back", self.go_back, ["<Alt>Left", "Back"])
        self._a_fwd = add("forward", self.go_forward, ["<Alt>Right", "Forward"])
        add("up", self.go_up, ["<Alt>Up"])
        add("location", self._enter_location, ["<Control>l"])
        add("search", lambda: self.search_btn.set_active(True), ["<Control>f"])
        add("refresh", self.refresh, ["F5", "<Control>r"])
        add("toggle-view", self._toggle_view)
        add("view-list", lambda: self._set_view("list"), ["<Control>1"])
        add("view-grid", lambda: self._set_view("grid"), ["<Control>2"])
        tint = Gio.SimpleAction.new_stateful(
            "header-tint", None, GLib.Variant("b", self._ui_state.get("header_tint", True))
        )
        tint.connect("activate", self._on_tint)
        self.add_action(tint)
        self._update_nav_actions()

    def _on_tint(self, action, _param):
        on = not action.get_state().unpack()
        action.set_state(GLib.Variant("b", on))
        (self.add_css_class if on else self.remove_css_class)("pdc-tint")
        self._ui_state["header_tint"] = on

    # ================================================================ navigation

    @property
    def location(self) -> str:
        return self.trail[-1][1]

    @property
    def section(self) -> str:
        return P.section_of(self.trail[0][1])

    def navigate(self, trail: Trail, push: bool = True) -> None:
        if push and trail != self.trail:
            self._back.append(self.trail)
            self._fwd.clear()
        self.trail = trail
        self.search_btn.set_active(False)
        self.pathbar.show_buttons()
        self.pathbar.set_trail(trail, self.section)
        self.col_trash.set_visible(self.section == P.TRASH)
        self._select_sidebar(self.section)
        self._update_nav_actions()
        self.store.remove_all()
        self.actions.update_actions()
        self._listed_at = 0.0
        self._list_error = None
        self._load()

    def go_back(self):
        if self._back:
            self._fwd.append(self.trail)
            self.navigate(self._back.pop(), push=False)

    def go_forward(self):
        if self._fwd:
            self._back.append(self.trail)
            self.navigate(self._fwd.pop(), push=False)

    def go_up(self):
        if len(self.trail) > 1:
            self.navigate(self.trail[:-1])

    def refresh(self):
        self._list_error = None
        self.client.refresh(self.location)
        self._set_refreshing(True)

    def _update_nav_actions(self):
        self._a_back.set_enabled(bool(self._back))
        self._a_fwd.set_enabled(bool(self._fwd))

    def _select_sidebar_and_go(self, section: str):
        self.navigate(section_trail(section))

    def _select_sidebar(self, section: str):
        row = self._sidebar_rows.get(section)
        if row and self.sidebar.get_selected_row() is not row:
            self._suppress_sidebar = True
            self.sidebar.select_row(row)
            self._suppress_sidebar = False

    def _on_sidebar_selected(self, _lb, row):
        if row is None or self._suppress_sidebar:
            return
        if self.split.get_collapsed():
            self.split.set_show_sidebar(False)
        self.navigate(section_trail(row.section))

    def _on_segment(self, _bar, index: int):
        if index < len(self.trail) - 1:
            self.navigate(self.trail[: index + 1])
        else:
            self.refresh()

    def _enter_location(self):
        names = [P.section_of(self.trail[0][1])] + [n for n, _ in self.trail[1:]]
        self.title_stack.set_visible_child_name("path")
        self.pathbar.show_entry(P.join_segments(names))

    def _on_path_entered(self, _bar, text: str):
        trail = trail_from_text(text)
        if trail is None:
            return
        self.navigate(trail)

    def _on_activate(self, _view, position: int):
        item: NodeItem = self.sort_model.get_item(position)
        if item is None:
            return
        self.actions.activate_item(item)

    # ================================================================ loading

    def _load(self):
        location = self.location

        def done(result, error):
            if location != self.location:
                return  # navigated away meanwhile
            if error is not None:
                self._update_view()
                return
            nodes, listed_at, refreshing = result
            self._apply_nodes(nodes)
            self._listed_at = listed_at
            self._set_refreshing(refreshing)
            self._update_view()

        self.client.list(location, done)

    def _apply_nodes(self, nodes: list[dict]):
        selected = {
            self.sort_model.get_item(i).uid
            for i in range(self.sort_model.get_n_items())
            if self.selection.is_selected(i)
        }
        items = [NodeItem(n) for n in nodes]
        self.store.splice(0, self.store.get_n_items(), items)
        self.actions.after_load(items)
        if selected:
            for i in range(self.sort_model.get_n_items()):
                if self.sort_model.get_item(i).uid in selected:
                    self.selection.select_item(i, False)

    def _set_refreshing(self, on: bool):
        self._refreshing = on
        self.pathbar.set_busy(on)

    # ================================================================ view state

    def _visible_count(self) -> int:
        return self.sort_model.get_n_items()

    def _update_view(self):
        self._update_banner()
        first_load = (
            self._listed_at == 0
            and not self._list_error
            and not self._service_down
            and self._status.get("state") in ("starting", "online")
        )
        self.busy.set("load", first_load)
        if self._service_down:
            return self._show_status(
                "dialog-warning-symbolic",
                "Can't Reach the Background Service",
                "protondrive-syncd isn't running or couldn't start.",
                ("Try Again", self._retry_service),
            )
        if self._visible_count():
            self.stack.set_visible_child_name(self._view_mode)
            return
        state = self._status.get("state")
        if self._listed_at == 0:
            err = self._list_error
            if state == "signed-out" or (err and err[0] == "auth-required"):
                return self._show_status(
                    "system-lock-screen-symbolic",
                    "Sign In to Proton Drive",
                    "Sign in with your Proton account in your web browser.",
                    ("Sign In", self._sign_in),
                )
            if state == "signing-in":
                return self._show_signing_in()
            if state == "offline" or (err and err[0] == "network"):
                return self._show_status(
                    "network-offline-symbolic",
                    "You're Offline",
                    "This folder hasn't been saved for offline viewing yet.",
                    ("Try Again", self.refresh),
                )
            if err and err[0] == "not-found":
                return self._show_status(
                    "folder-symbolic",
                    "Folder Not Found",
                    "It may have been moved, renamed or deleted.",
                    ("Go to My Files", lambda: self.navigate(section_trail(P.MY_FILES))),
                )
            if err:
                return self._show_status(
                    "dialog-error-symbolic",
                    "Couldn't Open Folder",
                    err[1],
                    ("Try Again", self.refresh),
                )
            if state == "error":
                return self._show_status(
                    "dialog-error-symbolic",
                    "Something Went Wrong",
                    self._status.get("message", ""),
                    None,
                )
            self.stack.set_visible_child_name("loading")
            return
        if self._search_text and self.store.get_n_items():
            return self._show_status(
                "system-search-symbolic", "No Results Found", "Try a different search.", None
            )
        icon, title, desc = EMPTY_PAGES.get(self.section, EMPTY_PAGES[P.MY_FILES])
        self._show_status(icon, title, desc, None)

    def _show_status(self, icon, title, desc, button):
        self.status_page.set_icon_name(icon)
        self.status_page.set_title(title)
        self.status_page.set_description(desc or None)
        if button:
            label, cb = button
            btn = Gtk.Button(
                label=label, halign=Gtk.Align.CENTER, css_classes=["pill", "suggested-action"]
            )
            btn.connect("clicked", lambda *_: cb())
            self.status_page.set_child(btn)
        else:
            self.status_page.set_child(None)
        self.stack.set_visible_child_name("status")

    def _show_signing_in(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, halign=Gtk.Align.CENTER)
        url = self._status.get("sign_in_url", "")
        if url:
            open_btn = Gtk.Button(
                label="Open Sign-In Page", css_classes=["pill", "suggested-action"]
            )
            open_btn.connect(
                "clicked", lambda *_: Gtk.UriLauncher(uri=url).launch(self, None, None, None)
            )
            box.append(open_btn)
            copy_btn = Gtk.Button(label="Copy Link", css_classes=["pill"])
            copy_btn.connect(
                "clicked", lambda *_: (self.get_clipboard().set(url), self.toast("Link copied"))
            )
            box.append(copy_btn)
        self.status_page.set_icon_name("system-lock-screen-symbolic")
        self.status_page.set_title("Waiting for Sign-In")
        self.status_page.set_description(
            "Finish signing in in your browser. You can also open the link on another device."
        )
        self.status_page.set_child(box)
        self.stack.set_visible_child_name("status")

    def _update_banner(self):
        state = self._status.get("state")
        has_content = self._listed_at > 0
        if self._service_down:
            self.banner.set_revealed(False)
        elif state == "signed-out" and has_content:
            self.banner.set_title("Sign-in expired. Showing saved copies.")
            self.banner.set_button_label("Sign In")
            self.banner.set_revealed(True)
        elif state == "offline" and has_content:
            self.banner.set_title("You're offline. Showing saved copies.")
            self.banner.set_button_label(None)
            self.banner.set_revealed(True)
        elif state == "signing-in" and has_content:
            self.banner.set_title("Waiting for sign-in in your browser…")
            self.banner.set_button_label("Open Page" if self._status.get("sign_in_url") else None)
            self.banner.set_revealed(True)
        else:
            self.banner.set_revealed(False)

    def _on_banner_button(self, _banner):
        state = self._status.get("state")
        if state == "signing-in" and self._status.get("sign_in_url"):
            Gtk.UriLauncher(uri=self._status["sign_in_url"]).launch(self, None, None, None)
        else:
            self._sign_in()

    def _toggle_view(self):
        self._set_view("list" if self._view_mode == "grid" else "grid")

    def _set_view(self, mode: str):
        self._view_mode = mode
        self._ui_state["view"] = mode
        self._update_view_button()
        if self.stack.get_visible_child_name() in ("grid", "list"):
            self.stack.set_visible_child_name(mode)

    def _update_view_button(self):
        if self._view_mode == "grid":
            self.view_btn.set_icon_name("view-list-symbolic")
            self.view_btn.set_tooltip_text("List View")
        else:
            self.view_btn.set_icon_name("view-grid-symbolic")
            self.view_btn.set_tooltip_text("Grid View")

    # ================================================================ search

    def _filter_func(self, item: NodeItem) -> bool:
        return not self._search_text or self._search_text in item.name.casefold()

    def _on_search_toggled(self, btn):
        if btn.get_active():
            self.title_stack.set_visible_child_name("search")
            self.search_entry.grab_focus()
        else:
            self.search_entry.set_text("")
            self.title_stack.set_visible_child_name("path")

    def _on_search_changed(self, entry):
        text = entry.get_text().strip().casefold()
        if text and not self.search_btn.get_active():
            self.search_btn.set_active(True)
        self._search_text = text
        self.filter.changed(Gtk.FilterChange.DIFFERENT)
        self._update_view()

    # ================================================================ service

    def _connect_client(self):
        c = self.client
        c.connect_signal("StatusChanged", self._on_status)
        c.connect_signal("NodesChanged", self._on_nodes_changed)
        c.connect_signal("ListFailed", self._on_list_failed)
        c.connect_signal("OwnerChanged", self._on_owner_changed)

    def _on_status_reply(self, status, error):
        if error is not None:
            self._service_down = not os.environ.get("PDC_DEV")
            if self._service_down:
                self._update_view()
            return
        self._service_down = False
        self._on_status(status)

    def _on_status(self, status: dict):
        prev = self._status.get("state")
        self._status = status
        if prev != "online" and status.get("state") == "online" and self._listed_at == 0:
            self._load()
        self._update_view()

    def _on_nodes_changed(self, location: str):
        if location in ("*", self.location):
            self._list_error = None
            self._load()

    def _on_list_failed(self, location: str, kind: str, message: str):
        if location != self.location:
            return
        self._list_error = (kind, message)
        self._set_refreshing(False)
        if self._listed_at > 0 and kind not in ("network", "auth-required"):
            self.toast(f"Couldn't refresh: {message}")
        self._update_view()

    def _on_owner_changed(self, owner):
        self.actions.reset_opening()
        if owner:
            self._service_down = False
            self.client.get_status(self._on_status_reply)
            self._load()

    def _retry_service(self):
        self._service_down = False
        self.stack.set_visible_child_name("loading")
        self.client.get_status(self._on_status_reply)
        self._load()

    def _sign_in(self):
        self.client.sign_in()

    # ================================================================ misc

    def toast(self, text: str):
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(text), timeout=4))

    def _on_close(self, *_):
        w, h = self.get_default_size()
        self._ui_state.update(width=w, height=h)
        _save_state(self._ui_state)
        return False


def install_key_shortcuts(window: MainWindow) -> None:
    """Extra keys not covered by actions (mouse back/forward buttons)."""
    click = Gtk.GestureClick(button=0)

    def pressed(gesture, _n, _x, _y):
        btn = gesture.get_current_button()
        if btn == 8:
            window.go_back()
        elif btn == 9:
            window.go_forward()

    click.connect("pressed", pressed)
    window.add_controller(click)
