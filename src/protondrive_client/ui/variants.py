"""Python values to GLib variants for a{sv} dictionaries."""

from __future__ import annotations

from typing import Any

from gi.repository import GLib


def to_variant_dict(d: dict[str, Any]) -> dict[str, GLib.Variant]:
    out = {}
    for k, v in d.items():
        if isinstance(v, bool):
            out[k] = GLib.Variant("b", v)
        elif isinstance(v, int):
            out[k] = GLib.Variant("x", v)
        elif isinstance(v, float):
            out[k] = GLib.Variant("d", v)
        elif isinstance(v, list | tuple):
            out[k] = GLib.Variant("as", [str(x) for x in v])
        elif v is not None:
            out[k] = GLib.Variant("s", str(v))
    return out
