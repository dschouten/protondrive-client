"""GObject wrapper for listing entries, plus formatting and sorting helpers."""

from __future__ import annotations

import re
import time
from datetime import datetime
from typing import Any

from gi.repository import Gio, GLib, GObject, Gtk

FOLDER_ICON = "pdc-folder"


class NodeItem(GObject.Object):
    __gtype_name__ = "PdcNodeItem"

    #: True while the file is being fetched to open it (drives the item spinner).
    opening = GObject.Property(type=bool, default=False)

    def __init__(self, d: dict[str, Any]):
        super().__init__()
        self.uid: str = d.get("uid", "")
        self.name: str = d.get("name", "")
        self.name_ok: bool = d.get("name_ok", True)
        self.type: str = d.get("type", "file")
        self.size: int = d.get("size", -1)
        self.mtime: float = d.get("mtime", 0.0)
        self.media_type: str = d.get("media_type", "")
        self.location: str = d.get("location", "")
        self.trash_time: float = d.get("trash_time", 0.0)
        self.is_shared: bool = d.get("is_shared", False)
        self.ctime: float = d.get("ctime", 0.0)
        self.mirror_path: str = ""  # local mirror copy, if any (filled in after loading)
        self._sort_key = natural_key(self.name)

    @property
    def is_folder(self) -> bool:
        return self.type == "folder"

    def gicon(self) -> Gio.Icon:
        if self.is_folder:
            return Gio.ThemedIcon.new_with_default_fallbacks(FOLDER_ICON)
        ctype = None
        if self.media_type:
            ctype = Gio.content_type_from_mime_type(self.media_type)
        if not ctype or Gio.content_type_is_unknown(ctype):
            ctype, _ = Gio.content_type_guess(self.name, None)
        return Gio.content_type_get_icon(ctype)

    @property
    def size_text(self) -> str:
        if self.is_folder or self.size < 0:
            return ""
        return GLib.format_size(self.size)

    @property
    def mtime_text(self) -> str:
        return format_time(self.mtime)

    @property
    def trash_text(self) -> str:
        return format_time(self.trash_time)


_NUM_RE = re.compile(r"(\d+)")


def natural_key(name: str) -> tuple:
    """Case-insensitive natural sort ("file2" before "file10")."""
    return tuple(int(p) if p.isdigit() else p.casefold() for p in _NUM_RE.split(name))


def format_time(ts: float, now: float | None = None) -> str:
    """Files-style relative dates: '14:05', 'Yesterday', 'Mon', '3 Feb', '3 Feb 2023'."""
    if not ts:
        return ""
    now = now or time.time()
    dt, today = datetime.fromtimestamp(ts), datetime.fromtimestamp(now)
    days = (today.date() - dt.date()).days
    if days == 0:
        return dt.strftime("%H:%M")
    if days == 1:
        return "Yesterday"
    if 1 < days < 7:
        return dt.strftime("%a")
    if dt.year == today.year:
        return f"{dt.day} {dt.strftime('%b')}"
    return f"{dt.day} {dt.strftime('%b %Y')}"


def folders_first_sorter() -> Gtk.Sorter:
    def cmp(a: NodeItem, b: NodeItem, *_):
        if a.is_folder != b.is_folder:
            return -1 if a.is_folder else 1
        return 0

    return Gtk.CustomSorter.new(cmp)


def name_sorter() -> Gtk.Sorter:
    def cmp(a: NodeItem, b: NodeItem, *_):
        return (a._sort_key > b._sort_key) - (a._sort_key < b._sort_key)

    return Gtk.CustomSorter.new(cmp)


def size_sorter() -> Gtk.Sorter:
    return Gtk.CustomSorter.new(lambda a, b, *_: (a.size > b.size) - (a.size < b.size))


def mtime_sorter() -> Gtk.Sorter:
    return Gtk.CustomSorter.new(lambda a, b, *_: (a.mtime > b.mtime) - (a.mtime < b.mtime))


def trash_sorter() -> Gtk.Sorter:
    return Gtk.CustomSorter.new(
        lambda a, b, *_: (a.trash_time > b.trash_time) - (a.trash_time < b.trash_time)
    )
