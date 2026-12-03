"""Scheduling and status for the mirror engine inside the service."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..core import paths as P
from ..core.errors import DriveError
from ..core.jobs import Job, Priority, Resource
from ..mirror.engine import MirrorEngine
from ..mirror.state import MirrorState

if TYPE_CHECKING:
    from .daemon import DriveService

log = logging.getLogger(__name__)

TICK_SECONDS = 30.0
CHANGE_DEBOUNCE_SECONDS = 3.0


def add_files_bookmark(path: Path) -> None:
    """Add the mirror folder to the Files sidebar (GTK bookmarks), once."""
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    bm = config_home / "gtk-3.0" / "bookmarks"
    uri = path.resolve().as_uri()
    try:
        lines = bm.read_text().splitlines() if bm.exists() else []
        if any(line.split(" ")[0] == uri for line in lines):
            return
        bm.parent.mkdir(parents=True, exist_ok=True)
        lines.append(f"{uri} {path.name}")
        bm.write_text("\n".join(lines) + "\n")
    except OSError as e:
        log.warning("could not add Files bookmark: %s", e)


class MirrorController:
    def __init__(self, service: DriveService, state: MirrorState | None = None):
        self.svc = service
        cfg = service.config
        self.engine = MirrorEngine(service.backend, state or MirrorState(), cfg.mirror_path)
        self.engine.on_restored.append(self._on_restored)
        self.status: dict[str, Any] = {"state": "off", "message": "", "last_sync": 0.0}
        self.on_status: list[Callable[[dict], None]] = []
        self._last_quick: dict[str, float] = {}
        self._sweep_cursor: dict[str, int] = {}
        self._pending_partial: dict[str, set[str]] = {}
        self._partial_timer: asyncio.TimerHandle | None = None
        self._task: asyncio.Task | None = None
        self._refresh_status()

    # ---------------------------------------------------------------- lifecycle

    @property
    def roots(self) -> list[str]:
        return list(self.svc.config.mirror_folders)

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def _loop(self) -> None:
        while True:
            try:
                self._tick()
            except Exception:  # noqa: BLE001 - never let the scheduler die
                log.exception("mirror scheduler tick failed")
            await asyncio.sleep(TICK_SECONDS)

    def _tick(self, now: float | None = None) -> None:
        if self.svc.status["state"] != "online" or not self.roots:
            return
        now = now or time.time()
        cfg = self.svc.config
        for root in self.roots:
            info = self.engine.state.root(root)
            if (
                info is None
                or not info.last_full
                or now - info.last_full >= cfg.full_check_hours * 3600
            ):
                self.walk(root)
            elif now - self._last_quick.get(root, 0) >= cfg.quick_check_minutes * 60:
                self._last_quick[root] = now
                self.quick_check(root)

    # ---------------------------------------------------------------- jobs

    def walk(self, root: str, start_uid: str | None = None) -> Job:
        key = f"mirror:{root}:{start_uid or ''}"

        async def work(job: Job):
            self._set_status("syncing", "Updating mirror…")
            try:
                result = await self.svc._call(
                    self.engine.walk(root, start_uid, progress=lambda f, d: job.set_progress(f, d))
                )
            except DriveError as e:
                if e.kind == "network":
                    self._set_status("idle", "Offline: will update when the connection is back")
                elif e.kind == "disk-full":
                    self._set_status("error", "Not enough disk space for the mirror")
                else:
                    self._set_status("error", e.message)
                raise
            if result.failed:
                self._set_status("error", f"{len(result.failed)} files couldn't be mirrored")
            else:
                self.status["last_sync"] = time.time()
                self._set_status("idle")
            return result.downloaded

        return self.svc.queue.submit(
            "mirror",
            work,
            priority=Priority.SYNC,
            resource=Resource.REPL,
            key=key,
            title="Updating mirror",
        )

    def quick_check(self, root: str) -> Job:
        async def work(job: Job):
            if await self.svc._call(self.engine.quick_changed(root)):
                log.info("mirror quick check: %s changed", root)
                self.walk(root)
                return
            # Totals unchanged; edits that keep the same size don't show in them. Re-list the
            # next few folders in turn, so every folder is rechecked every few quick checks.
            for uid in self._next_sweep(root):
                await self.svc._call(self.engine.walk(root, uid, recursive=False))

        return self.svc.queue.submit(
            "mirror-check",
            work,
            priority=Priority.SYNC,
            key=f"mirror-check:{root}",
            title="Checking mirror",
        )

    def _next_sweep(self, root: str) -> list[str]:
        """The next ``sweep_folders`` folders of ``root`` in a rolling order."""
        info = self.engine.state.root(root)
        folders = sorted(
            (e.rel_path, u) for u, e in self.engine.state.entries(root).items() if e.is_folder
        )
        uids = ([info.uid] if info and info.uid else []) + [u for _, u in folders]
        if not uids:
            return []
        n = min(max(1, self.svc.config.sweep_folders), len(uids))
        start = self._sweep_cursor.get(root, 0) % len(uids)
        self._sweep_cursor[root] = (start + n) % len(uids)
        return [uids[(start + i) % len(uids)] for i in range(n)]

    def sync_now(self) -> list[Job]:
        return [self.walk(r) for r in self.roots]

    # ---------------------------------------------------------------- reacting to changes

    def on_remote_change(self, locations: set[str]) -> None:
        """Locations whose listings changed through the app: walk just those folders."""
        if not self.roots:
            return
        root_uids = {r.uid: r.location for r in self.engine.state.roots() if r.uid}
        for loc in locations:
            segs = [s for s in P.split_segments(loc) if s]
            if not segs or segs[0] != P.MY_FILES:
                continue
            uid = segs[-1] if len(segs) > 1 else self.svc.root_uid
            if uid in root_uids:
                self._pending_partial.setdefault(root_uids[uid], set()).add(uid)
                continue
            entry = self.engine.state.get(uid) if uid else None
            if entry and entry.is_folder and entry.root in self.roots:
                self._pending_partial.setdefault(entry.root, set()).add(uid)
        if self._pending_partial:
            loop = asyncio.get_running_loop()
            if self._partial_timer:
                self._partial_timer.cancel()
            self._partial_timer = loop.call_later(CHANGE_DEBOUNCE_SECONDS, self._flush_partial)

    def _flush_partial(self) -> None:
        pending, self._pending_partial = self._pending_partial, {}
        for root, uids in pending.items():
            info = self.engine.state.root(root)
            if info and info.uid in uids:
                self.walk(root)
            else:
                for uid in uids:
                    self.walk(root, uid)

    # ---------------------------------------------------------------- settings

    def apply_settings(self, old_dir: Path, old_roots: list[str]) -> None:
        new_dir = self.svc.config.mirror_path
        if new_dir != old_dir:
            self._move_dir(old_dir, new_dir)
        for root in old_roots:
            if root not in self.roots:
                self.engine.remove_root(root)
        added = [r for r in self.roots if r not in old_roots]
        if added:
            add_files_bookmark(self.engine.mirror_dir)
            if self.svc.status["state"] == "online":
                for r in added:
                    self.walk(r)
        self._refresh_status()

    def _move_dir(self, old: Path, new: Path) -> None:
        self.engine.mirror_dir = new
        if not old.exists():
            return
        try:
            new.parent.mkdir(parents=True, exist_ok=True)
            with self.engine._writable(old):
                if not new.exists():
                    shutil.move(str(old), str(new))
                    return
            log.warning("mirror target %s exists; refilling instead of moving", new)
        except OSError as e:
            log.warning("could not move mirror (%s); refilling", e)
        for r in self.engine.state.roots():
            self.engine.state.forget_root(r.location)
        self._set_status("idle")

    # ---------------------------------------------------------------- status

    def local_path(self, location: str) -> str:
        segs = [s for s in P.split_segments(location) if s]
        if len(segs) < 2:
            return ""
        p = self.engine.local_path(segs[-1])
        return str(p) if p else ""

    def _root_name(self, location: str) -> str:
        if location.rstrip("/") == P.section_root(P.MY_FILES):
            return P.SECTIONS[P.MY_FILES]
        info = self.engine.state.root(location)
        if info and info.rel_path:
            return info.rel_path
        node = self.svc.cache.get_node(location.rsplit("/", 1)[-1])
        return node.display_name if node else "Folder"

    def _on_restored(self, count: int) -> None:
        self.svc.notice(
            f"Restored {count} file{'s' if count != 1 else ''} in the mirror",
            "Mirror files are read-only. To change a file, open it in Proton Drive Client.",
        )

    def _set_status(self, state: str, message: str = "") -> None:
        self.status.update(state=state, message=message)
        self._refresh_status()

    def _refresh_status(self) -> None:
        files, folders, size = self.engine.state.totals()
        if not self.roots:
            self.status.update(state="off", message="")
        elif self.status.get("state") == "off":
            self.status["state"] = "idle"
        self.status.update(
            files=files,
            folders=folders,
            bytes=size,
            dir=str(self.engine.mirror_dir),
            roots=self.roots,
            root_names=[self._root_name(r) for r in self.roots],
            estimate_seconds=self.engine.estimate_seconds(self.roots),
            last_sync=max(
                [self.status.get("last_sync", 0.0)]
                + [r.last_full for r in self.engine.state.roots()]
            ),
        )
        for cb in self.on_status:
            cb(dict(self.status))
