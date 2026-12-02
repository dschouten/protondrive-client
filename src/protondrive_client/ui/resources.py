"""Locating data files (stylesheet, icons) in a source checkout or an installed package."""

from __future__ import annotations

from pathlib import Path

from gi.repository import Gdk, Gtk

_SOURCE_DATA = Path(__file__).resolve().parents[3] / "data"
_INSTALLED_DATA = Path("/usr/share/protondrive-client")


def data_dir() -> Path:
    if (_SOURCE_DATA / "styles" / "style.css").exists():
        return _SOURCE_DATA
    return _INSTALLED_DATA


def install_theme(display: Gdk.Display | None = None) -> None:
    display = display or Gdk.Display.get_default()
    d = data_dir()
    provider = Gtk.CssProvider()
    provider.load_from_path(str(d / "styles" / "style.css"))
    # One above USER priority: a theme installed in ~/.config/gtk-4.0/gtk.css would
    # otherwise replace the purple accent. Our stylesheet only sets the accent and a few
    # app-specific details, so the rest of the user's theme still applies.
    Gtk.StyleContext.add_provider_for_display(
        display, provider, Gtk.STYLE_PROVIDER_PRIORITY_USER + 1
    )
    icons = d / "icons"
    if icons.exists():
        Gtk.IconTheme.get_for_display(display).add_search_path(str(icons))
