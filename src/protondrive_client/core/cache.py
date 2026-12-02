"""SQLite metadata cache.

Listings are keyed by *location*: the CLI path that was listed (``/my-files``,
``/my-files/<uid>``, ``/trash``, a typed name path, ...). Nodes are stored once by UID.
The UI draws from the cache immediately and the service refreshes in the background
("stale while revalidate").

Only the background service writes to the cache.
"""

from __future__ import annotations

import os
import sqlite3
import time
from collections.abc import Iterable
from pathlib import Path

from .models import Node

_SCHEMA = """
PRAGMA journal_mode = WAL;
CREATE TABLE IF NOT EXISTS nodes (
    uid TEXT PRIMARY KEY,
    parent_uid TEXT,
    type TEXT NOT NULL,
    name TEXT,
    size INTEGER,
    mtime REAL,
    ctime REAL,
    media_type TEXT,
    revision_uid TEXT,
    trash_time REAL,
    is_shared INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS nodes_parent ON nodes(parent_uid);
CREATE TABLE IF NOT EXISTS listings (
    location TEXT PRIMARY KEY,
    listed_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS listing_items (
    location TEXT NOT NULL,
    uid TEXT NOT NULL,
    child_location TEXT NOT NULL,
    PRIMARY KEY (location, uid)
);
CREATE INDEX IF NOT EXISTS listing_items_uid ON listing_items(uid);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""

SCHEMA_VERSION = "1"

_NODE_COLS = (
    "uid",
    "parent_uid",
    "type",
    "name",
    "size",
    "mtime",
    "ctime",
    "media_type",
    "revision_uid",
    "trash_time",
    "is_shared",
)


def default_cache_dir() -> Path:
    base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "protondrive-client"


class MetadataCache:
    def __init__(self, path: Path | str | None = None):
        if path is None:
            d = default_cache_dir()
            d.mkdir(parents=True, exist_ok=True)
            os.chmod(d, 0o700)
            path = d / "metadata.sqlite"
        self.path = str(path)
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(_SCHEMA)
        row = self.db.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
        if row is None:
            self.db.execute("INSERT INTO meta VALUES ('schema', ?)", (SCHEMA_VERSION,))
        elif row["value"] != SCHEMA_VERSION:
            self.clear()
            self.db.execute("UPDATE meta SET value=? WHERE key='schema'", (SCHEMA_VERSION,))
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    # ---------------------------------------------------------------- reads

    def get_listing(self, location: str) -> tuple[list[Node], float] | None:
        row = self.db.execute(
            "SELECT listed_at FROM listings WHERE location=?", (location,)
        ).fetchone()
        if row is None:
            return None
        rows = self.db.execute(
            f"SELECT {', '.join('n.' + c for c in _NODE_COLS)}, li.child_location "
            "FROM listing_items li JOIN nodes n ON n.uid = li.uid WHERE li.location=?",
            (location,),
        ).fetchall()
        return [self._node(r) for r in rows], row["listed_at"]

    def get_node(self, uid: str) -> Node | None:
        r = self.db.execute(
            f"SELECT {', '.join('n.' + c for c in _NODE_COLS)}, "
            "(SELECT child_location FROM listing_items WHERE uid=n.uid LIMIT 1) "
            "AS child_location FROM nodes n WHERE uid=?",
            (uid,),
        ).fetchone()
        return self._node(r) if r else None

    def listings_containing(self, uid: str) -> list[str]:
        return [
            r[0] for r in self.db.execute("SELECT location FROM listing_items WHERE uid=?", (uid,))
        ]

    def uid_for_location(self, child_location: str) -> str | None:
        r = self.db.execute(
            "SELECT uid FROM listing_items WHERE child_location=? LIMIT 1", (child_location,)
        ).fetchone()
        return r[0] if r else None

    def locations(self) -> list[str]:
        return [r[0] for r in self.db.execute("SELECT location FROM listings")]

    def get_meta(self, key: str) -> str | None:
        r = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r[0] if r else None

    # ---------------------------------------------------------------- writes

    def put_listing(self, location: str, nodes: Iterable[Node], now: float | None = None) -> bool:
        """Store a fresh listing. Returns True if its contents changed (or it's new)."""
        nodes = list(nodes)
        now = time.time() if now is None else now
        old = self.get_listing(location)
        changed = old is None or _fingerprint(old[0]) != _fingerprint(nodes)
        with self.db:
            self.db.executemany(
                f"INSERT OR REPLACE INTO nodes ({', '.join(_NODE_COLS)}, updated_at) "
                f"VALUES ({', '.join('?' * (len(_NODE_COLS) + 1))})",
                [(*(_col(n, c) for c in _NODE_COLS), now) for n in nodes],
            )
            self.db.execute("DELETE FROM listing_items WHERE location=?", (location,))
            self.db.executemany(
                "INSERT OR REPLACE INTO listing_items VALUES (?, ?, ?)",
                [(location, n.uid, n.location) for n in nodes],
            )
            self.db.execute("INSERT OR REPLACE INTO listings VALUES (?, ?)", (location, now))
        return changed

    def put_node(self, node: Node, now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self.db:
            self.db.execute(
                f"INSERT OR REPLACE INTO nodes ({', '.join(_NODE_COLS)}, updated_at) "
                f"VALUES ({', '.join('?' * (len(_NODE_COLS) + 1))})",
                (*(_col(node, c) for c in _NODE_COLS), now),
            )

    def mark_stale(self, location: str) -> None:
        """Keep the listing for display but force the next List to refresh it."""
        with self.db:
            self.db.execute("UPDATE listings SET listed_at=0 WHERE location=?", (location,))

    def remove_nodes(self, uids: Iterable[str]) -> None:
        uids = list(uids)
        with self.db:
            self.db.executemany("DELETE FROM listing_items WHERE uid=?", [(u,) for u in uids])
            self.db.executemany("DELETE FROM nodes WHERE uid=?", [(u,) for u in uids])

    def set_meta(self, key: str, value: str) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))

    def clear(self) -> None:
        with self.db:
            for t in ("nodes", "listings", "listing_items"):
                self.db.execute(f"DELETE FROM {t}")

    # ---------------------------------------------------------------- helpers

    @staticmethod
    def _node(r: sqlite3.Row) -> Node:
        n = Node(**{c: r[c] for c in _NODE_COLS})
        n.is_shared = bool(n.is_shared)
        n.location = r["child_location"] or ""
        return n


def _col(n: Node, c: str):
    v = getattr(n, c)
    return int(v) if isinstance(v, bool) else v


def _fingerprint(nodes: list[Node]) -> frozenset:
    return frozenset(
        (n.uid, n.name, n.type, n.size, n.mtime, n.revision_uid, n.trash_time, n.location)
        for n in nodes
    )
