"""Remote path helpers matching the proton-drive CLI's path rules.

- POSIX-style paths; the first segment is a section (``my-files``, ``trash``, ...).
- An unescaped ``/`` separates segments; ``\\/`` is a literal ``/`` inside a name.
- A node UID may stand in for any segment and is looked up directly, regardless of
  its position. UID paths are used wherever possible (robust to renames, duplicate
  names and unusual characters). Trash is the exception: it only resolves names.
"""

from __future__ import annotations

import re

MY_FILES = "my-files"
SHARED_WITH_ME = "shared-with-me"
TRASH = "trash"

#: Sections shown in the sidebar, in order, with their display names.
SECTIONS: dict[str, str] = {
    MY_FILES: "My files",
    SHARED_WITH_ME: "Shared with me",
    TRASH: "Trash",
}

_UID_PART = r"(?:[a-zA-Z0-9=_-]{88,108}|[a-zA-Z0-9_-]{22})"
_UID_RE = re.compile(rf"^{_UID_PART}~{_UID_PART}$")


def is_node_uid(segment: str) -> bool:
    return bool(_UID_RE.match(segment))


def escape_name(name: str) -> str:
    return name.replace("/", "\\/")


def split_segments(path: str) -> list[str]:
    """Split a remote path into unescaped segments (port of the CLI's splitPathSegments)."""
    segments: list[str] = []
    current = ""
    i = 0
    while i < len(path):
        ch = path[i]
        if ch == "\\" and i + 1 < len(path) and path[i + 1] == "/":
            current += "/"
            i += 2
            continue
        if ch == "/":
            segments.append(current)
            current = ""
        else:
            current += ch
        i += 1
    segments.append(current)
    return segments


def join_segments(segments: list[str]) -> str:
    return "/" + "/".join(escape_name(s) for s in segments if s != "")


def section_of(path: str) -> str:
    """Section name of a remote path ('' for the top level '/')."""
    segs = [s for s in split_segments(path) if s]
    return segs[0] if segs else ""


def section_root(section: str) -> str:
    return "/" + section


def node_location(section: str, uid: str, name: str | None) -> str:
    """Path used to address a node in ``section``.

    UID paths everywhere except Trash, which only resolves names.
    """
    if section == TRASH:
        return section_root(TRASH) + "/" + escape_name(name if name is not None else uid)
    return section_root(section) + "/" + uid


def parent_path(path: str) -> str:
    segs = [s for s in split_segments(path) if s]
    return join_segments(segs[:-1]) if len(segs) > 1 else "/"


def child_path(parent: str, name: str) -> str:
    return parent.rstrip("/") + "/" + escape_name(name)
