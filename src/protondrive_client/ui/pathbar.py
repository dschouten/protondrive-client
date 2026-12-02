"""Files-style path bar: clickable folder segments; Ctrl+L turns it into a text field."""

from __future__ import annotations

from collections.abc import Callable

from gi.repository import Adw, GLib, GObject, Gtk

from ..core import paths as P

#: Icons for the first segment of each section.
SECTION_ICONS = {
    P.MY_FILES: "user-home-symbolic",
    P.SHARED_WITH_ME: "folder-publicshare-symbolic",
    P.TRASH: "user-trash-symbolic",
}


class PathBar(Gtk.Stack):
    """Shows a trail of (name, location) segments.

    Signals:
      segment-activated(index): a segment button was clicked.
      path-entered(text): a path was typed and confirmed in the entry.
    """

    __gtype_name__ = "PdcPathBar"
    __gsignals__ = {
        "segment-activated": (GObject.SignalFlags.RUN_FIRST, None, (int,)),
        "path-entered": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
    }

    def __init__(self):
        super().__init__(transition_type=Gtk.StackTransitionType.CROSSFADE, hexpand=True)
        self.set_size_request(120, -1)

        # Buttons mode
        self._box = Gtk.Box(spacing=0, valign=Gtk.Align.CENTER)
        self._scroller = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.EXTERNAL,
            vscrollbar_policy=Gtk.PolicyType.NEVER,
            propagate_natural_width=True,
            hexpand=True,
        )
        self._scroller.set_child(self._box)
        self._spinner = Adw.Spinner(visible=False, margin_start=6, margin_end=6)
        frame = Gtk.Box(css_classes=["pdc-pathbar"], valign=Gtk.Align.CENTER)
        frame.append(self._scroller)
        frame.append(self._spinner)
        self.add_named(frame, "buttons")

        # Entry mode
        self._entry = Gtk.Entry(
            placeholder_text="/my-files/Folder/Subfolder",
            valign=Gtk.Align.CENTER,
            hexpand=True,
        )
        self._entry.connect("activate", self._on_entry_activate)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_entry_key)
        self._entry.add_controller(keys)
        focus = Gtk.EventControllerFocus()
        focus.connect("leave", lambda *_: self.show_buttons())
        self._entry.add_controller(focus)
        self.add_named(self._entry, "entry")

        self._trail: list[tuple[str, str]] = []
        self._name_path: Callable[[], str] | None = None

    # ---------------------------------------------------------------- public

    def set_trail(self, trail: list[tuple[str, str]], section: str) -> None:
        self._trail = trail
        child = self._box.get_first_child()
        while child:
            nxt = child.get_next_sibling()
            self._box.remove(child)
            child = nxt
        for i, (name, _loc) in enumerate(trail):
            if i:
                self._box.append(Gtk.Label(label="/", css_classes=["pdc-sep"]))
            btn = Gtk.Button(css_classes=["flat"])
            content = Gtk.Box(spacing=6)
            if i == 0:
                content.append(
                    Gtk.Image(
                        icon_name=SECTION_ICONS.get(section, "folder-symbolic"),
                        css_classes=["pdc-segment-icon"],
                    )
                )
            label = Gtk.Label(label=name, ellipsize=3, max_width_chars=24)
            content.append(label)
            btn.set_child(content)
            if i == len(trail) - 1:
                btn.add_css_class("pdc-current")
            btn.connect("clicked", lambda _b, idx=i: self.emit("segment-activated", idx))
            self._box.append(btn)
        GLib.idle_add(self._scroll_to_end)

    def set_busy(self, busy: bool) -> None:
        self._spinner.set_visible(busy)

    def show_entry(self, text: str) -> None:
        self._entry.set_text(text)
        self.set_visible_child_name("entry")
        self._entry.grab_focus()
        self._entry.select_region(0, -1)

    def show_buttons(self) -> None:
        self.set_visible_child_name("buttons")

    # ---------------------------------------------------------------- internals

    def _scroll_to_end(self):
        adj = self._scroller.get_hadjustment()
        adj.set_value(adj.get_upper())
        return False

    def _on_entry_activate(self, entry):
        text = entry.get_text().strip()
        self.show_buttons()
        if text:
            self.emit("path-entered", text)

    def _on_entry_key(self, _ctrl, keyval, _code, _state):
        from gi.repository import Gdk

        if keyval == Gdk.KEY_Escape:
            self.show_buttons()
            return True
        return False
