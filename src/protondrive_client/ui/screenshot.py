"""Development helper: render the window to PNG files (PDC_SCREENSHOT=/path/prefix).

Used to review the UI in a headless GNOME Shell. ``PDC_SCREENSHOT_STEPS`` is a
comma-separated list of steps to capture, e.g. ``home,list,folder,trash,dark``.
"""

from __future__ import annotations

import logging

from gi.repository import Adw, GLib, Gtk

log = logging.getLogger(__name__)


def _render(win: Gtk.Window, path: str) -> None:
    paintable = Gtk.WidgetPaintable.new(win)
    w, h = win.get_width(), win.get_height()
    snap = Gtk.Snapshot()
    paintable.snapshot(snap, w, h)
    node = snap.to_node()
    if node is None:
        log.warning("nothing to render for %s", path)
        return
    texture = win.get_native().get_renderer().render_texture(node, None)
    texture.save_to_png(path)
    log.info("saved %s", path)
    # Popovers are separate surfaces: render any open one to its own file.
    for i, pop in enumerate(_open_popovers(win)):
        _render_widget(pop, path.replace(".png", f"-popover{i}.png"))


def _render_widget(widget: Gtk.Widget, path: str) -> None:
    paintable = Gtk.WidgetPaintable.new(widget)
    snap = Gtk.Snapshot()
    paintable.snapshot(snap, widget.get_width(), widget.get_height())
    node = snap.to_node()
    if node is not None:
        widget.get_native().get_renderer().render_texture(node, None).save_to_png(path)


def _open_popovers(win) -> list:
    pops = [getattr(win.actions, "_popover", None), win.actions.indicator.get_popover()]
    return [p for p in pops if p is not None and p.get_visible()]


def schedule_screenshot(win, prefix: str) -> None:
    import os

    steps = os.environ.get("PDC_SCREENSHOT_STEPS", "home").split(",")
    delay = int(os.environ.get("PDC_SCREENSHOT_DELAY_MS", "2500"))

    actions = {
        "home": lambda: None,
        "list": lambda: win._set_view("list"),
        "grid": lambda: win._set_view("grid"),
        "folder": lambda: _open_first_folder(win),
        "back": win.go_back,
        "trash": lambda: win._select_sidebar_and_go("trash"),
        "shared": lambda: win._select_sidebar_and_go("shared-with-me"),
        "search": lambda: win.search_entry.set_text("a"),
        "nosearch": lambda: win.search_btn.set_active(False),
        "location": win._enter_location,
        "dark": lambda: Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK),
        "light": lambda: Adw.StyleManager.get_default().set_color_scheme(
            Adw.ColorScheme.FORCE_LIGHT
        ),
        "narrow": lambda: win.set_default_size(420, 700),
        "about": lambda: win.get_application().activate_action("about", None),
        "selectfirst": lambda: win.selection.select_item(0, True),
        "menu": lambda: win.actions._show_menu(win.grid, 70, 60),
        "listmenu": lambda: win.actions._show_menu(win.columns, 200, 95),
        "bgmenu": lambda: win.actions._show_menu(win.grid, 600, 420),
        "closemenu": lambda: win.actions._popover and win.actions._popover.popdown(),
        "props": lambda: (win.selection.select_item(0, True), win.actions.properties()),
        "rename": lambda: (win.selection.select_item(2, True), win.actions.rename()),
        "prefs": lambda: win.get_application().activate_action("preferences", None),
        "setup": lambda: _show_setup(win),
        "upload": lambda: _demo_upload(win),
        "openpopover": lambda: win.actions.indicator.popup(),
        "mirror": lambda: win.client.set_config({"mirror_folders": ["/my-files"]}),
        "closedialog": lambda: _close_dialogs(win),
        "openfile": lambda: _open_first_file(win),
        "wait": lambda: None,
        "prefsdown": lambda: _scroll_prefs_down(win),
        "trashsel": lambda: (win.selection.select_item(2, True), win.actions.trash()),
        "newfolder": lambda: win.actions.start("Mkdir", (win.location, "Projects"), "(ss)"),
    }

    def run_step(i: int):
        if i >= len(steps):
            win.get_application().quit()
            return False
        name = steps[i]
        actions.get(name.split(":")[0], lambda: None)()

        def capture():
            _render(win, f"{prefix}-{i:02d}-{name}.png")
            GLib.timeout_add(100, run_step, i + 1)
            return False

        GLib.timeout_add(delay, capture)
        return False

    GLib.timeout_add(300, run_step, 0)


def _open_first_folder(win) -> None:
    for i in range(win.sort_model.get_n_items()):
        item = win.sort_model.get_item(i)
        if item.is_folder:
            win._on_activate(None, i)
            return


def _show_setup(win) -> None:
    from .setup import SetupDialog

    SetupDialog(win.client, win).present(win)


def _demo_upload(win) -> None:
    import tempfile
    from pathlib import Path

    d = Path(tempfile.mkdtemp(prefix="pdc-shot-"))
    files = []
    for name in ("Holiday video.mp4", "Slides.odp"):
        (d / name).write_bytes(b"x" * 1024)
        files.append(str(d / name))
    for f in files:
        win.actions.start("Upload", ([f], win.location), "(ass)")


def _close_dialogs(win) -> None:
    dialog = win.get_visible_dialog()
    while dialog is not None:
        dialog.force_close()
        dialog = win.get_visible_dialog()


def _open_first_file(win) -> None:
    for i in range(win.sort_model.get_n_items()):
        item = win.sort_model.get_item(i)
        if not item.is_folder:
            win.actions.activate_item(item)
            return


def _scroll_prefs_down(win) -> None:
    dialog = win.get_visible_dialog()
    if dialog is None:
        return
    page = dialog.get_visible_page()
    sw = page.get_first_child() if page else None
    while sw is not None and not isinstance(sw, Gtk.ScrolledWindow):
        sw = sw.get_first_child()
    if sw is not None:
        adj = sw.get_vadjustment()
        adj.set_value(adj.get_upper())
