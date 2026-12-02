"""Persistent state of the read-only mirror: which local file is which Drive node."""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path

_SCHEMA = """
PRAGMA journal_mode = WAL;
CREATE TABLE IF NOT EXISTS entries (
    uid TEXT PRIMARY KEY,
    root TEXT NOT NULL,          -- mirrored root location
    parent_uid TEXT,
    rel_path TEXT NOT NULL,      -- relative to the mirror directory
    type TEXT NOT NULL,
    revision_uid TEXT,
    size INTEGER,
    mtime REAL,
    local_size INTEGER,          -- stat of the local copy when written (tamper check)
    local_mtime REAL
);
CREATE INDEX IF NOT EXISTS entries_root ON entries(root);
CREATE TABLE IF NOT EXISTS roots (
    location TEXT PRIMARY KEY,
    uid TEXT,
    rel_path TEXT,
    last_full REAL NOT NULL DEFAULT 0,
    quick_size INTEGER,
    quick_count INTEGER,
    folders INTEGER NOT NULL DEFAULT 0
);
"""


def default_state_path() -> Path:
    base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    d = base / "protondrive-client"
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    return d / "mirror.sqlite"


@dataclass
class Entry:
    uid: str
    root: str
    parent_uid: str | None
    rel_path: str
    type: str
    revision_uid: str | None = None
    size: int | None = None
    mtime: float | None = None
    local_size: int | None = None
    local_mtime: float | None = None

    @property
    def is_folder(self) -> bool:
        return self.type == "folder"


@dataclass
class RootInfo:
    location: str
    uid: str | None
    rel_path: str | None
    last_full: float
    quick_size: int | None
    quick_count: int | None
    folders: int


_COLS = (
    "uid",
    "root",
    "parent_uid",
    "rel_path",
    "type",
    "revision_uid",
    "size",
    "mtime",
    "local_size",
    "local_mtime",
)


class MirrorState:
    def __init__(self, path: Path | str | None = None):
        self.db = sqlite3.connect(str(path or default_state_path()))
        self.db.row_factory = sqlite3.Row
        self.db.executescript(_SCHEMA)
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    # ---------------------------------------------------------------- entries

    def entries(self, root: str | None = None) -> dict[str, Entry]:
        q, args = "SELECT * FROM entries", ()
        if root is not None:
            q, args = q + " WHERE root=?", (root,)
        return {r["uid"]: Entry(**{c: r[c] for c in _COLS}) for r in self.db.execute(q, args)}

    def get(self, uid: str) -> Entry | None:
        r = self.db.execute("SELECT * FROM entries WHERE uid=?", (uid,)).fetchone()
        return Entry(**{c: r[c] for c in _COLS}) if r else None

    def put_many(self, entries: list[Entry]) -> None:
        with self.db:
            self.db.executemany(
                f"INSERT OR REPLACE INTO entries ({', '.join(_COLS)}) "
                f"VALUES ({', '.join('?' * len(_COLS))})",
                [tuple(getattr(e, c) for c in _COLS) for e in entries],
            )

    def delete_many(self, uids: list[str]) -> None:
        with self.db:
            self.db.executemany("DELETE FROM entries WHERE uid=?", [(u,) for u in uids])

    # ---------------------------------------------------------------- roots

    def root(self, location: str) -> RootInfo | None:
        r = self.db.execute("SELECT * FROM roots WHERE location=?", (location,)).fetchone()
        return RootInfo(**dict(r)) if r else None

    def roots(self) -> list[RootInfo]:
        return [RootInfo(**dict(r)) for r in self.db.execute("SELECT * FROM roots")]

    def put_root(self, info: RootInfo) -> None:
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO roots VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    info.location,
                    info.uid,
                    info.rel_path,
                    info.last_full,
                    info.quick_size,
                    info.quick_count,
                    info.folders,
                ),
            )

    def forget_root(self, location: str) -> None:
        with self.db:
            self.db.execute("DELETE FROM entries WHERE root=?", (location,))
            self.db.execute("DELETE FROM roots WHERE location=?", (location,))

    def totals(self) -> tuple[int, int, int]:
        """(files, folders, bytes) across all roots."""
        r = self.db.execute(
            "SELECT SUM(type='file'), SUM(type='folder'), SUM(CASE WHEN type='file' "
            "THEN size ELSE 0 END) FROM entries"
        ).fetchone()
        return int(r[0] or 0), int(r[1] or 0), int(r[2] or 0)
