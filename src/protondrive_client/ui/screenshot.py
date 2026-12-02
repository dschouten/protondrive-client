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
