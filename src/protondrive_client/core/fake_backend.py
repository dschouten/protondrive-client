"""In-memory DriveBackend for tests and UI development (``PDC_FAKE_BACKEND=1``).

Mimics the CLI's addressing rules: name paths, UID segments anywhere, Trash by name.
"""

from __future__ import annotations

import asyncio
import itertools
import os
import shutil
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from . import paths as P
from .backend import DriveBackend
from .errors import AlreadyExists, AuthRequired, NetworkError, NotFound
from .models import FILE, FOLDER, Node, SizeInfo, TransferResult
from .progress import ProgressState

_counter = itertools.count(1)


def _uid() -> str:
    n = next(_counter)
    return f"{'A' * 21}{n % 10}~{str(n).rjust(22, 'B')}"


@dataclass
class _Entry:
    uid: str
    name: str
    type: str
    parent: str | None
    content: bytes = b""
    mtime: float = field(default_factory=time.time)
    revision: int = 1
    trashed_at: float | None = None
    media_type: str | None = None

    def node(self, section: str) -> Node:
        n = Node(
            uid=self.uid,
            type=self.type,
            name=self.name,
            parent_uid=self.parent,
            size=len(self.content) if self.type == FILE else None,
            mtime=self.mtime,
            ctime=self.mtime,
            media_type=self.media_type,
            revision_uid=f"{self.uid}~r{self.revision}" if self.type == FILE else None,
            trash_time=self.trashed_at,
        )
        n.location = P.node_location(section, self.uid, self.name)
        return n


class FakeBackend(DriveBackend):
    def __init__(self, latency: float = 0.0, transfer_seconds: float = 0.0):
        self.latency = latency
        self.transfer_seconds = transfer_seconds  # simulate slow transfers (UI work)
        self.entries: dict[str, _Entry] = {}
        self.root = _uid()
        self.entries[self.root] = _Entry(self.root, "root", FOLDER, None)
        self.signed_in = True
        self.online = True
        self.calls: list[tuple[str, tuple]] = []

    # ------------------------------------------------------------ test helpers

    def add(
        self,
        parent_uid: str | None,
        name: str,
        *,
        folder: bool = False,
        content: bytes = b"",
        media_type: str | None = None,
    ) -> str:
        uid = _uid()
        self.entries[uid] = _Entry(
            uid,
            name,
            FOLDER if folder else FILE,
            parent_uid or self.root,
            content,
            media_type=media_type or (None if folder else "text/plain"),
        )
        return uid

    def children(self, uid: str, *, trashed: bool = False) -> list[_Entry]:
        return [
            e
            for e in self.entries.values()
            if e.parent == uid and (e.trashed_at is not None) == trashed
        ]

    # ------------------------------------------------------------ resolution

    async def _tick(self, op: str, *args) -> None:
        self.calls.append((op, args))
        if self.latency:
            await asyncio.sleep(self.latency)
        if not self.online:
            raise NetworkError(detail="Unable to connect (fake)")
        if not self.signed_in:
            raise AuthRequired(detail="You need to login first")

    def _resolve(self, path: str) -> tuple[str, _Entry | None]:
        segs = [s for s in P.split_segments(path) if s]
        if not segs:
            raise NotFound(detail=path)
        section, rest = segs[0], segs[1:]
        if section == P.TRASH:
            if not rest:
                return section, None
            for e in self.entries.values():
                if e.trashed_at is not None and e.name == rest[0]:
                    entry = e
                    break
            else:
                raise NotFound(detail="Trashed node not found")
            for seg in rest[1:]:
                entry = self._child(entry, seg)
            return section, entry
        if section == P.SHARED_WITH_ME:
            if rest:
                raise NotFound(detail=rest[-1])
            return section, None
        if section != P.MY_FILES:
            raise NotFound(detail=section)
        entry = self.entries[self.root]
        for seg in rest:
            entry = self._child(entry, seg)
        return section, entry

    def _child(self, entry: _Entry, seg: str) -> _Entry:
        if P.is_node_uid(seg):
            e = self.entries.get(seg)
            if e is None or e.trashed_at is not None:
                raise NotFound(detail=seg)
            return e
        for c in self.children(entry.uid):
            if c.name == seg:
                return c
        raise NotFound(detail=f"Node not found: {seg}")

    def _check_free(self, parent_uid: str, name: str) -> None:
        if any(c.name == name for c in self.children(parent_uid)):
            raise AlreadyExists(detail=f"{name} already exists")

    # ------------------------------------------------------------ DriveBackend

    async def version(self) -> str:
        return "fake-backend"

    async def check_session(self) -> None:
        await self._tick("check_session")

    async def list(self, path: str) -> list[Node]:
        await self._tick("list", path)
        section, entry = self._resolve(path)
        if section == P.TRASH and entry is None:
            return [e.node(P.TRASH) for e in self.entries.values() if e.trashed_at is not None]
        if entry is None:
            return []
        if entry.type != FOLDER:
            return [entry.node(section)]
        return [c.node(section) for c in self.children(entry.uid)]

    async def info(self, path: str) -> Node:
        await self._tick("info", path)
        section, entry = self._resolve(path)
        if entry is None:
            raise NotFound(detail=path)
        return entry.node(section)

    async def size(self, path: str) -> SizeInfo:
        await self._tick("size", path)
        _, entry = self._resolve(path)
        total = count = 0
        stack = [entry.uid] if entry else []
        while stack:
            for c in self.children(stack.pop()):
                count += 1
                total += len(c.content)
                if c.type == FOLDER:
                    stack.append(c.uid)
        return SizeInfo(total, count)

    async def mkdir(self, parent: str, name: str) -> Node:
        await self._tick("mkdir", parent, name)
        section, entry = self._resolve(parent)
        self._check_free(entry.uid, name)
        return self.entries[self.add(entry.uid, name, folder=True)].node(section)

    async def rename(self, path: str, new_name: str) -> Node:
        await self._tick("rename", path, new_name)
        section, entry = self._resolve(path)
        self._check_free(entry.parent, new_name)
        entry.name = new_name
        return entry.node(section)

    async def move(self, paths: Sequence[str], target_parent: str) -> None:
        await self._tick("move", tuple(paths), target_parent)
        _, target = self._resolve(target_parent)
        for p in paths:
            _, e = self._resolve(p)
            self._check_free(target.uid, e.name)
            e.parent = target.uid

    async def trash(self, paths: Sequence[str]) -> None:
        await self._tick("trash", tuple(paths))
        for p in paths:
            _, e = self._resolve(p)
            e.trashed_at = time.time()

    async def restore(self, paths: Sequence[str]) -> None:
        await self._tick("restore", tuple(paths))
        for p in paths:
            _, e = self._resolve(p)
            e.trashed_at = None

    async def delete(self, paths: Sequence[str]) -> None:
        await self._tick("delete", tuple(paths))
        for p in paths:
            _, e = self._resolve(p)
            self._purge(e.uid)

    def _purge(self, uid: str) -> None:
        for c in [c for c in self.entries.values() if c.parent == uid]:
            self._purge(c.uid)
        self.entries.pop(uid, None)

    async def empty_trash(self) -> None:
        await self._tick("empty_trash")
        for e in [e for e in self.entries.values() if e.trashed_at is not None]:
            self._purge(e.uid)

    async def upload(
        self,
        local_paths,
        parent,
        *,
        file_strategy="rename",
        folder_strategy="merge",
        on_progress=None,
        total_bytes=None,
    ):
        await self._tick("upload", tuple(map(str, local_paths)), parent)
        _, target = self._resolve(parent)
        result = TransferResult()
        await self._slow_progress(on_progress)
        for lp in map(Path, local_paths):
            self._upload_one(lp, target.uid, file_strategy, result)
            if on_progress:
                on_progress(ProgressState(fraction=1.0, summary="", active={}))
        return result

    def _upload_one(self, lp: Path, parent_uid: str, strategy: str, result: TransferResult):
        existing = next((c for c in self.children(parent_uid) if c.name == lp.name), None)
        if lp.is_dir():
            uid = existing.uid if existing else self.add(parent_uid, lp.name, folder=True)
            result.transferred_items += 0 if existing else 1
            for child in sorted(lp.iterdir()):
                self._upload_one(child, uid, strategy, result)
            return
        data = lp.read_bytes()
        if existing and existing.content == data:
            result.skipped_items += 1
            return
        if existing and strategy == "create-new-revision":
            existing.content, existing.revision = data, existing.revision + 1
            existing.mtime = lp.stat().st_mtime
        elif existing and strategy == "skip":
            result.skipped_items += 1
            return
        else:
            name = lp.name
            if existing:
                stem, dot, ext = name.partition(".")
                n = 1
                while any(c.name == name for c in self.children(parent_uid)):
                    name = f"{stem} ({n}){dot}{ext}"
                    n += 1
            uid = self.add(parent_uid, name, content=data)
            self.entries[uid].mtime = lp.stat().st_mtime
        result.transferred_items += 1
        result.transferred_bytes += len(data)

    async def download(
        self,
        paths,
        local_folder,
        *,
        file_strategy="rename",
        folder_strategy="merge",
        on_progress=None,
        total_bytes=None,
    ):
        await self._tick("download", tuple(paths), str(local_folder))
        await self._slow_progress(on_progress)
        result = TransferResult()
        for p in paths:
            _, e = self._resolve(p)
            self._download_one(e, Path(local_folder), file_strategy, result)
        if on_progress:
            on_progress(ProgressState(fraction=1.0, summary="", active={}))
        return result

    def _download_one(self, e: _Entry, dest: Path, strategy: str, result: TransferResult):
        target = dest / e.name
        if e.type == FOLDER:
            target.mkdir(parents=True, exist_ok=True)
            result.transferred_items += 1
            for c in self.children(e.uid):
                self._download_one(c, target, strategy, result)
            return
        if target.exists():
            if strategy == "skip":
                result.skipped_items += 1
                return
            if strategy == "remove":
                if target.is_dir():
                    shutil.rmtree(target)
                else:
                    target.unlink()
        target.write_bytes(e.content)
        os.utime(target)  # like the CLI: mtime = download time
        result.transferred_items += 1
        result.transferred_bytes += len(e.content)

    async def _slow_progress(self, on_progress) -> None:
        steps = 20
        for i in range(steps):
            if not self.transfer_seconds:
                return
            await asyncio.sleep(self.transfer_seconds / steps)
            if on_progress:
                on_progress(ProgressState(fraction=i / steps, summary="", active={}))

    async def login(self, on_url: Callable[[str], None]) -> None:
        on_url("https://example.invalid/fake-sign-in")
        await asyncio.sleep(self.latency)
        self.signed_in = True


def demo_backend(latency: float = 0.3) -> FakeBackend:
    """A small populated drive for running the UI without an account."""
    fb = FakeBackend(
        latency=latency, transfer_seconds=float(os.environ.get("PDC_FAKE_TRANSFER_SECONDS", "0"))
    )
    docs = fb.add(None, "Documents", folder=True)
    photos = fb.add(None, "Photos", folder=True)
    fb.add(docs, "Taxes 2025", folder=True)
    fb.add(docs, "Notes.txt", content=b"hello")
    fb.add(docs, "Report.pdf", content=b"%PDF" * 5000, media_type="application/pdf")
    fb.add(photos, "Beach.jpg", content=b"\xff" * 300000, media_type="image/jpeg")
    fb.add(
        None,
        "Budget.ods",
        content=b"x" * 12000,
        media_type="application/vnd.oasis.opendocument.spreadsheet",
    )
    fb.add(None, "Archive.zip", content=b"z" * 4_000_000, media_type="application/zip")
    old = fb.add(None, "Old draft.txt", content=b"old")
    fb.entries[old].trashed_at = time.time() - 86400
    return fb
