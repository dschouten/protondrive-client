"""Read-only mirror of selected Drive folders (Drive → local only).

Runs inside the per-user background service, as the user, against the user's own
Proton session; all files live under the user's home directory.

A *walk* lists a folder subtree on Drive and makes the local copy match it:
renames/moves become local renames, deleted items are removed, new or changed files are
downloaded (in batches, into a staging area, then renamed into place), and locally
modified files are restored. Files are 0444 and folders 0555 between walks.

Checks are tiered (see docs/ARCHITECTURE.md): a cheap ``fs size`` per root every few
minutes triggers a full walk when anything changed; a full walk runs periodically, on
"Sync now" and at startup; changes made through the app trigger a walk of just the
affected folder.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from ..core import paths as P
from ..core.backend import DriveBackend
from ..core.errors import DriveError
from ..core.models import Node
from .state import Entry, MirrorState, RootInfo

log = logging.getLogger(__name__)

STAGING = ".protondrive-staging"
BATCH_SIZE = 40
FREE_SPACE_MARGIN = 500 * 1024 * 1024
SECONDS_PER_FOLDER = 1.1  # measured cost of one REPL listing, used for estimates
FILE_MODE = 0o444
DIR_MODE = 0o555


MAX_NAME_BYTES = 240  # below the usual 255-byte limit, leaving room for a suffix


def local_name(name: str) -> str:
    """A Drive name as a safe local file name (no "/", not "." or "..", not too long)."""
    name = name.replace("/", "∕").replace("\0", "")
    if name in ("", ".", ".."):
        name = name.replace(".", "․") or "_"
    if len(name.encode()) > MAX_NAME_BYTES:
        stem, dot, ext = name.rpartition(".")
        if not dot or len(ext.encode()) > 20:
            stem, ext = name, ""
        budget = MAX_NAME_BYTES - len(ext.encode()) - (1 if ext else 0) - len("…".encode())
        stem = stem.encode()[:budget].decode("utf-8", "ignore")
        name = f"{stem}…{'.' + ext if ext else ''}"
    return name


@dataclass
class Remote:
    uid: str
    parent_uid: str | None
    rel_path: str
    type: str
    location: str
    revision_uid: str | None = None
    size: int | None = None
    mtime: float | None = None
    drive_name: str = ""  # the CLI saves downloads under this name

    @property
    def is_folder(self) -> bool:
        return self.type == "folder"


@dataclass
class WalkResult:
    downloaded: int = 0
    restored: int = 0
    removed: int = 0
    moved: int = 0
    failed: list[str] = field(default_factory=list)
    folders: int = 0
    written: dict[str, os.stat_result] = field(default_factory=dict)


class MirrorError(DriveError):
    """The mirror could not be updated."""

    kind = "mirror"


class DiskFull(MirrorError):
    """Not enough free disk space for the mirror."""

    kind = "disk-full"


class MirrorEngine:
    def __init__(self, backend: DriveBackend, state: MirrorState, mirror_dir: Path):
        self.backend = backend
        self.state = state
        self.mirror_dir = Path(mirror_dir).expanduser()
        self.on_restored: list[Callable[[int], None]] = []
        self._lock = asyncio.Lock()  # one walk at a time

    # ================================================================ paths

    def abs(self, rel: str) -> Path:
        p = (self.mirror_dir / rel).resolve() if rel else self.mirror_dir.resolve()
        base = self.mirror_dir.resolve()
        if p != base and base not in p.parents:
            raise MirrorError(detail=f"refusing path outside the mirror: {rel}")
        return p

    @property
    def staging(self) -> Path:
        return self.mirror_dir / STAGING

    def local_path(self, uid: str) -> Path | None:
        e = self.state.get(uid)
        if e is None:
            return None
        p = self.abs(e.rel_path)
        return p if p.exists() else None

    @contextlib.contextmanager
    def _writable(self, base: Path | None = None):
        """Make the mirror's folders writable for the duration of a walk."""
        base = Path(base) if base else self.mirror_dir
        base.mkdir(parents=True, exist_ok=True)
        dirs = [base] + [Path(r) / d for r, ds, _ in os.walk(base) for d in ds]
        for d in dirs:
            with contextlib.suppress(OSError):
                os.chmod(d, 0o755)
        try:
            yield
        finally:
            for r, ds, _ in os.walk(base, topdown=False):
                for d in ds:
                    p = Path(r) / d
                    if STAGING in p.parts:
                        continue
                    with contextlib.suppress(OSError):
                        os.chmod(p, DIR_MODE)
            with contextlib.suppress(OSError):
                os.chmod(base, DIR_MODE)

    def _rmtree(self, p: Path) -> None:
        if not p.exists() and not p.is_symlink():
            return
        if p.is_dir() and not p.is_symlink():
            for r, ds, _fs in os.walk(p):
                os.chmod(r, 0o755)
                for d in ds:
                    with contextlib.suppress(OSError):
                        os.chmod(Path(r) / d, 0o755)
            shutil.rmtree(p)
        else:
            p.unlink()

    # ================================================================ roots

    async def root_info(self, location: str) -> tuple[Node, str]:
        """Root node and its local folder name."""
        node = await self.backend.info(location)
        is_section_root = location.rstrip("/") == P.section_root(P.MY_FILES)
        name = P.SECTIONS[P.MY_FILES] if is_section_root else node.display_name
        return node, local_name(name)

    def remove_root(self, location: str) -> None:
        info = self.state.root(location)
        if info and info.rel_path:
            with self._writable():
                self._rmtree(self.abs(info.rel_path))
        self.state.forget_root(location)

    # ================================================================ walking

    async def walk(
        self,
        root_location: str,
        start_uid: str | None = None,
        progress: Callable[[float | None, str], None] | None = None,
        recursive: bool = True,
    ) -> WalkResult:
        """Make the local copy of a subtree match Drive.

        ``recursive=False`` re-lists only the start folder (plus any *new* subfolders it
        finds); existing subfolders are left alone. Used for the rolling sweep that catches
        same-size edits between full checks.
        """
        async with self._lock:
            return await self._walk(
                root_location, start_uid, progress or (lambda f, d: None), recursive
            )

    async def _walk(self, root_location, start_uid, progress, recursive=True) -> WalkResult:
        result = WalkResult()
        root_node, root_name = await self.root_info(root_location)
        info = self.state.root(root_location) or RootInfo(
            root_location, root_node.uid, root_name, 0, None, None, 0
        )
        # Another root may already use this name; keep them apart.
        taken = {r.rel_path for r in self.state.roots() if r.location != root_location}
        if info.rel_path != root_name and root_name in taken:
            root_name = f"{root_name} ({root_node.uid[:6]})"
        state = self.state.entries(root_location)

        if (
            start_uid
            and start_uid != root_node.uid
            and start_uid in state
            and state[start_uid].is_folder
        ):
            start = state[start_uid]
            start_rel, start_loc = start.rel_path, self._loc(root_location, start_uid)
        else:
            start_uid, start_rel, start_loc = root_node.uid, root_name, root_location
        full = recursive and start_uid == root_node.uid

        # ---- list the remote subtree
        progress(None, "Checking for changes")
        remote: dict[str, Remote] = {}
        queue = [(start_uid, start_loc, start_rel)]
        while queue:
            uid, loc, rel = queue.pop(0)
            result.folders += 1
            nodes = await self.backend.list(loc)
            used: set[str] = set()
            for n in sorted(nodes, key=lambda n: (n.name or "", n.uid)):
                if n.name is None:
                    continue  # undecryptable names can't be mirrored
                name = local_name(n.name)
                if name in used or name == STAGING:
                    stem, dot, ext = name.rpartition(".")
                    name = (
                        f"{stem} ({n.uid[:6]}).{ext}" if dot and stem else f"{name} ({n.uid[:6]})"
                    )
                used.add(name)
                child_rel = f"{rel}/{name}"
                child_loc = self._loc(root_location, n.uid)
                remote[n.uid] = Remote(
                    n.uid,
                    uid,
                    child_rel,
                    n.type,
                    child_loc,
                    n.revision_uid,
                    n.size,
                    n.mtime,
                    n.name,
                )
                if n.is_folder and (recursive or n.uid not in state):
                    queue.append((n.uid, child_loc, child_rel))

        def in_subtree(rel: str) -> bool:
            return rel == start_rel or rel.startswith(start_rel + "/")

        with self._writable():
            # Leftovers from an interrupted walk (e.g. network loss mid-download).
            if self.staging.exists():
                shutil.rmtree(self.staging, ignore_errors=True)
            self.abs(start_rel).mkdir(parents=True, exist_ok=True)
            if full and info.rel_path and info.rel_path != root_name:
                # Root folder renamed on Drive
                old = self.abs(info.rel_path)
                if old.exists():
                    os.rename(old, self.abs(root_name))
                state = {u: _reroot(e, info.rel_path, root_name) for u, e in state.items()}
            # ---- moves and renames (two-phase through staging to avoid collisions)
            reloc = [u for u, r in remote.items() if u in state and _relocated(state[u], r)]
            mv_dir = self.staging / "mv"
            mv_dir.mkdir(parents=True, exist_ok=True)
            parked: list[str] = []
            for u in sorted(reloc, key=lambda u: state[u].rel_path.count("/"), reverse=True):
                src = self.abs(state[u].rel_path)
                if src.exists():
                    os.rename(src, mv_dir / u)
                    parked.append(u)
            for u in sorted(reloc, key=lambda u: remote[u].rel_path.count("/")):
                dest = self.abs(remote[u].rel_path)
                dest.parent.mkdir(parents=True, exist_ok=True)
                if u in parked:
                    if dest.exists():
                        self._rmtree(dest)
                    os.rename(mv_dir / u, dest)
                    result.moved += 1
            # Descendants of moved folders moved with them; refresh their recorded paths.
            moved_dirs = {
                state[u].rel_path: remote[u].rel_path for u in reloc if remote[u].is_folder
            }
            state = _apply_paths(state, remote)
            # Descendants that weren't listed (shallow or partial walks) keep stale paths
            # unless rewritten here.
            rewritten: set[str] = set()
            for old, new in sorted(moved_dirs.items(), key=lambda kv: -len(kv[0])):
                for u, e in state.items():
                    if u not in remote and u not in rewritten and e.rel_path.startswith(old + "/"):
                        e.rel_path = new + e.rel_path[len(old) :]
                        rewritten.add(u)

            # ---- deletions (inside the walked subtree only)
            if recursive:
                gone = [
                    u
                    for u, e in state.items()
                    if u not in remote and in_subtree(e.rel_path) and e.rel_path != start_rel
                ]
            else:
                # Only direct children were listed: an unlisted grandchild isn't "gone".
                direct = [
                    u for u, e in state.items() if u not in remote and e.parent_uid == start_uid
                ]
                prefixes = tuple(state[u].rel_path + "/" for u in direct)
                gone = direct + [
                    u
                    for u, e in state.items()
                    if u not in direct and prefixes and e.rel_path.startswith(prefixes)
                ]
            for u in sorted(gone, key=lambda u: state[u].rel_path.count("/"), reverse=True):
                self._rmtree(self.abs(state[u].rel_path))
                result.removed += 1
            self.state.delete_many(gone)
            for u in gone:
                state.pop(u, None)

            # ---- new folders
            for r in remote.values():
                if r.is_folder:
                    self.abs(r.rel_path).mkdir(parents=True, exist_ok=True)

            # ---- files to download: new, changed, missing or modified locally
            todo: list[Remote] = []
            restored = 0
            for r in remote.values():
                if r.is_folder:
                    continue
                e = state.get(r.uid)
                local = self.abs(r.rel_path)
                if e is None or e.revision_uid != r.revision_uid or not local.exists():
                    todo.append(r)
                elif _tampered(local, e):
                    todo.append(r)
                    restored += 1
            await self._download(todo, result, progress)
            result.restored = restored

            # ---- record state
            new_entries = []
            for r in remote.values():
                e = state.get(r.uid)
                if r.is_folder:
                    new_entries.append(
                        Entry(r.uid, root_location, r.parent_uid, r.rel_path, r.type)
                    )
                elif r.uid in result.written:
                    st = result.written[r.uid]
                    new_entries.append(
                        Entry(
                            r.uid,
                            root_location,
                            r.parent_uid,
                            r.rel_path,
                            r.type,
                            r.revision_uid,
                            r.size,
                            r.mtime,
                            st.st_size,
                            st.st_mtime,
                        )
                    )
                elif e is not None and r.uid not in {t.uid for t in todo}:
                    new_entries.append(
                        Entry(
                            r.uid,
                            root_location,
                            r.parent_uid,
                            r.rel_path,
                            r.type,
                            r.revision_uid,
                            r.size,
                            r.mtime,
                            e.local_size,
                            e.local_mtime,
                        )
                    )
            new_entries += [state[u] for u in rewritten if u in state]
            self.state.put_many(new_entries)
            with contextlib.suppress(OSError):
                shutil.rmtree(self.staging)

        info.uid, info.rel_path = root_node.uid, root_name
        if full:
            info.last_full = time.time()
            info.folders = result.folders
            try:
                size = await self.backend.size(root_location)
                info.quick_size, info.quick_count = size.size, size.descendants
            except DriveError as e:
                log.info("size check after walk failed: %s", e.kind)
        self.state.put_root(info)
        if restored:
            for cb in self.on_restored:
                cb(restored)
        log.info(
            "mirror walk %s: %d folders, %d downloaded, %d moved, %d removed, "
            "%d restored, %d failed",
            "full" if full else "partial",
            result.folders,
            result.downloaded,
            result.moved,
            result.removed,
            restored,
            len(result.failed),
        )
        return result

    async def _download(self, todo: list[Remote], result: WalkResult, progress) -> None:
        if not todo:
            return
        need = sum(r.size or 0 for r in todo)
        free = shutil.disk_usage(self.mirror_dir).free
        if need + FREE_SPACE_MARGIN > free:
            raise DiskFull(detail=f"needs {need} bytes, {free} free")
        total = len(todo)
        done = 0
        for batch in _batches(todo):
            bdir = self.staging / "dl" / str(done)
            bdir.mkdir(parents=True, exist_ok=True)
            progress(done / total, f"Downloading {done} of {total} files")
            try:
                await self.backend.download(
                    [r.location for r in batch],
                    str(bdir),
                    file_strategy="remove",
                    folder_strategy="merge",
                )
            except DriveError as e:
                # Partial batches still deliver the files that succeeded.
                log.warning("mirror batch failed: %s %s", e.kind, e.detail)
            for r in batch:
                src = bdir / _remote_basename(r)
                if not src.is_file():
                    result.failed.append(r.uid)
                    continue
                if r.mtime:
                    os.utime(src, (r.mtime, r.mtime))
                os.chmod(src, FILE_MODE)
                dest = self.abs(r.rel_path)
                dest.parent.mkdir(parents=True, exist_ok=True)
                if dest.is_dir():
                    self._rmtree(dest)
                os.replace(src, dest)
                result.written[r.uid] = dest.stat()
                result.downloaded += 1
            done += len(batch)
        progress(1.0, f"Downloaded {total} files")

    # ================================================================ quick check

    async def quick_changed(self, root_location: str) -> bool:
        """True if the root's total size or item count changed since the last full walk."""
        info = self.state.root(root_location)
        if info is None or info.quick_size is None:
            return True
        size = await self.backend.size(root_location)
        return (size.size, size.descendants) != (info.quick_size, info.quick_count)

    def estimate_seconds(self, roots: list[str]) -> float:
        folders = sum((self.state.root(r).folders if self.state.root(r) else 0) or 1 for r in roots)
        return folders * SECONDS_PER_FOLDER

    @staticmethod
    def _loc(root_location: str, uid: str) -> str:
        return P.section_root(P.section_of(root_location) or P.MY_FILES) + "/" + uid


# ==================================================================== helpers


def _relocated(e: Entry, r: Remote) -> bool:
    """Moved to another folder or renamed (not merely carried along by an ancestor)."""
    return e.parent_uid != r.parent_uid or Path(e.rel_path).name != Path(r.rel_path).name


def _apply_paths(state: dict[str, Entry], remote: dict[str, Remote]) -> dict[str, Entry]:
    for u, e in state.items():
        if u in remote:
            e.rel_path = remote[u].rel_path
            e.parent_uid = remote[u].parent_uid
    return state


def _reroot(e: Entry, old: str, new: str) -> Entry:
    if e.rel_path == old or e.rel_path.startswith(old + "/"):
        e.rel_path = new + e.rel_path[len(old) :]
    return e


def _tampered(local: Path, e: Entry) -> bool:
    try:
        st = local.stat()
    except OSError:
        return True
    if st.st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH):
        return True
    return (e.local_size is not None and st.st_size != e.local_size) or (
        e.local_mtime is not None and abs(st.st_mtime - e.local_mtime) > 1e-3
    )


def _remote_basename(r: Remote) -> str:
    """The name the CLI uses when downloading: the Drive name (we stored the local one)."""
    return r.drive_name or Path(r.rel_path).name


def _batches(todo: list[Remote]):
    """Batches of files whose download names don't collide inside one staging folder."""
    batch: list[Remote] = []
    names: set[str] = set()
    for r in todo:
        n = _remote_basename(r)
        if len(batch) >= BATCH_SIZE or n in names:
            yield batch
            batch, names = [], set()
        batch.append(r)
        names.add(n)
    if batch:
        yield batch
