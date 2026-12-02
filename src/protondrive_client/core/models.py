"""Plain data types shared by the backend, cache, service and UI.

Nothing here imports GObject; conversion to D-Bus variants lives in the service/UI.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

FOLDER = "folder"
FILE = "file"


def parse_time(value: str | None) -> float | None:
    """ISO-8601 timestamp from the CLI ('2024-11-11T06:16:54.000Z') to epoch seconds."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


@dataclass
class Node:
    uid: str
    type: str
    name: str | None  # None when the name could not be decrypted
    parent_uid: str | None = None
    size: int | None = None  # claimed (plain) size for files
    mtime: float | None = None  # epoch seconds; the file's original mtime where known
    ctime: float | None = None
    media_type: str | None = None
    revision_uid: str | None = None
    trash_time: float | None = None
    is_shared: bool = False
    #: CLI path used to address this node (filled in by whoever knows the section).
    location: str = ""

    @property
    def is_folder(self) -> bool:
        return self.type == FOLDER

    @property
    def display_name(self) -> str:
        return self.name if self.name is not None else f"(undecryptable {self.uid[:8]}…)"

    @classmethod
    def from_cli(cls, d: dict[str, Any]) -> Node:
        name_field = d.get("name") or {}
        name = name_field.get("value") if name_field.get("ok") else None
        rev = d.get("activeRevision") or {}
        size = rev.get("claimedSize")
        if size is None:
            size = d.get("totalStorageSize")
        mtime = parse_time(rev.get("claimedModificationTime")) or parse_time(
            d.get("modificationTime")
        )
        return cls(
            uid=d["uid"],
            type=d.get("type", FILE),
            name=name,
            parent_uid=d.get("parentUid"),
            size=size,
            mtime=mtime,
            ctime=parse_time(d.get("creationTime")),
            media_type=d.get("mediaType"),
            revision_uid=rev.get("uid"),
            trash_time=parse_time(d.get("trashTime")),
            is_shared=bool(d.get("isShared")),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Node:
        return cls(**{k: d.get(k) for k in cls.__dataclass_fields__ if k in d})


@dataclass
class TransferResult:
    transferred_items: int = 0
    transferred_bytes: int = 0
    skipped_items: int = 0
    failed_items: int = 0
    failures: list[Any] = field(default_factory=list)

    @classmethod
    def from_cli(cls, d: dict[str, Any]) -> TransferResult:
        return cls(
            transferred_items=d.get("transferredItems", 0),
            transferred_bytes=d.get("transferredBytes", 0),
            skipped_items=d.get("skippedItems", 0),
            failed_items=d.get("failedItems", 0),
            failures=list(d.get("failures") or []),
        )


@dataclass
class SizeInfo:
    size: int
    descendants: int
