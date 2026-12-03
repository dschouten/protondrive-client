"""The background service's logic, independent of D-Bus (so it can be tested directly).

It owns the backend, the job queue and the metadata cache. Every change to Drive goes
through here; after a change, the affected listings are refreshed and listeners are
told which locations changed.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from ..core import paths as P
from ..core.backend import DriveBackend
from ..core.cache import MetadataCache
from ..core.config import Config, save_config
from ..core.errors import AuthRequired, DriveError, NetworkError
from ..core.jobs import Job, JobQueue, JobState, Limits, Priority, Resource
from ..core.models import Node, SizeInfo

log = logging.getLogger(__name__)

# Service states, as reported by GetStatus / StatusChanged.
STARTING = "starting"
ONLINE = "online"
OFFLINE = "offline"
SIGNED_OUT = "signed-out"
SIGNING_IN = "signing-in"
ERROR = "error"

RECONNECT_INTERVAL = 30.0

#: Job kinds that are bookkeeping, not user-visible activity.
INTERNAL_KINDS = {"list", "mirror-check"}

#: Settings the UI may read and change through GetConfig/SetConfig.
CONFIG_KEYS = (
    "mirror_dir",
    "mirror_folders",
    "quick_check_minutes",
    "sweep_folders",
    "full_check_hours",
    "max_transfers",
    "setup_done",
)


def _local_size(paths: Sequence[str]) -> int | None:
    total = 0
    try:
        for p in map(Path, paths):
            if p.is_dir():
                for root, _dirs, files in os.walk(p):
                    total += sum((Path(root) / f).stat().st_size for f in files)
            else:
                total += p.stat().st_size
    except OSError:
        return None
    return total


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


class DriveService:
    def __init__(
        self,
        backend: DriveBackend,
        cache: MetadataCache,
        config: Config,
        *,
        mirror_state=None,
        edit_dir: Path | None = None,
        config_path=None,
    ):
        self.backend = backend
        self.config_path = config_path
        self.cache = cache
        self.config = config
        self.queue = JobQueue(
            Limits(
                repl_total=config.repl_workers,
                process_total=config.max_transfers + 1,  # +1 so sign-in always fits
                per_priority={
                    Priority.BROWSE: config.repl_workers,
                    Priority.OPS: max(1, config.repl_workers - 1),
                    Priority.SYNC: max(1, config.repl_workers - 1),
                    Priority.TRANSFER: config.max_transfers,
                },
            )
        )
        self.status: dict[str, Any] = {
            "state": STARTING,
            "message": "",
            "cli_version": "",
            "sign_in_url": "",
            "cli_untested": False,
        }
        self.root_uid: str | None = cache.get_meta("root_uid")
        # Listeners (the D-Bus layer subscribes to these).
        self.on_status: list[Callable[[dict], None]] = []
        self.on_nodes_changed: list[Callable[[str], None]] = []
        self.on_list_failed: list[Callable[[str, DriveError], None]] = []
        self.on_notice: list[Callable[[str, str], None]] = []
        self.on_config: list[Callable[[dict], None]] = []
        self._reconnect_task: asyncio.Task | None = None

        from .edits import EditManager
        from .mirror_ctl import MirrorController

        self.edits = EditManager(backend, edit_dir)
        self.edits.submit_upload = self._submit_edit_upload
        self.edits.on_notice.append(self.notice)
        self.edits.on_uploaded.append(lambda rec: self._after_change({rec.parent_location}))
        self.mirror = MirrorController(self, mirror_state)

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        try:
            self.status["cli_version"] = await self.backend.version()
            pinned = getattr(self.backend, "pinned_version", lambda: None)()
            version = self.status["cli_version"]
            self.status["cli_untested"] = bool(pinned and pinned not in version)
            if self.status["cli_untested"]:
                log.warning(
                    "proton-drive CLI %s differs from the tested %s; its output format "
                    "may have changed",
                    version,
                    pinned,
                )
        except DriveError as e:
            self._set_status(ERROR, e.message)
            return
        if await self._probe():
            warm_up = getattr(self.backend, "warm_up", None)
            if warm_up is not None:
                asyncio.create_task(warm_up())
        self.edits.start()
        self.mirror.start()

    async def stop(self) -> None:
        if self._reconnect_task:
            self._reconnect_task.cancel()
        await self.edits.stop()
        await self.mirror.stop()
        await self.queue.shutdown()
        await self.backend.close()
        self.cache.close()

    async def _probe(self) -> bool:
        """Check the session; learn the root folder UID. Returns True when online."""
        try:
            root = await self.backend.info(P.section_root(P.MY_FILES))
        except DriveError as e:
            self._note_error(e)
            return False
        if root.uid != self.root_uid:
            self.root_uid = root.uid
            self.cache.set_meta("root_uid", root.uid)
        self._note_success()
        return True

    # ------------------------------------------------------------------ status

    def _set_status(self, state: str, message: str = "") -> None:
        if self.status["state"] == state and self.status["message"] == message:
            return
        self.status.update(state=state, message=message)
        if state != SIGNING_IN:
            self.status["sign_in_url"] = ""
        log.info("status: %s %s", state, message)
        for cb in self.on_status:
            cb(dict(self.status))

    def _note_success(self) -> None:
        if self.status["state"] != ONLINE:
            self._set_status(ONLINE)

    def _note_error(self, e: DriveError) -> None:
        if isinstance(e, AuthRequired):
            self._set_status(SIGNED_OUT, e.message)
        elif isinstance(e, NetworkError):
            self._set_status(OFFLINE, e.message)
            self._ensure_reconnect()

    def _ensure_reconnect(self) -> None:
        if self._reconnect_task and not self._reconnect_task.done():
            return

        async def loop():
            while self.status["state"] == OFFLINE:
                await asyncio.sleep(RECONNECT_INTERVAL)
                if await self._probe():
                    for loc in self.cache.locations():
                        self.cache.mark_stale(loc)
                    for cb in self.on_nodes_changed:
                        cb("*")  # everything may have changed while offline

        self._reconnect_task = asyncio.create_task(loop())

    async def _call(self, coro):
        """Await a backend call, tracking online/offline/signed-out state."""
        try:
            result = await coro
        except DriveError as e:
            self._note_error(e)
            raise
        self._note_success()
        return result

    # ------------------------------------------------------------------ browsing

    def list(self, location: str) -> tuple[list[Node], float, bool]:
        """Cached listing, refreshed in the background if missing or stale.

        Returns (nodes, listed_at, refreshing); listed_at is 0 if never listed.
        """
        cached = self.cache.get_listing(location)
        nodes, listed_at = cached if cached else ([], 0.0)
        refreshing = False
        if time.time() - listed_at > self.config.listing_max_age_seconds:
            self.refresh(location, Priority.BROWSE, prefetch=True)
            refreshing = True
        elif self.queue.find_pending_or_running(f"list:{location}"):
            refreshing = True
        return nodes, listed_at, refreshing

    def refresh(
        self, location: str, priority: Priority = Priority.BROWSE, *, prefetch: bool = False
    ) -> Job:
        async def work(job: Job):
            try:
                nodes = await self._call(self.backend.list(location))
            except DriveError as e:
                for cb in self.on_list_failed:
                    cb(location, e)
                raise
            self.cache.put_listing(location, nodes)
            # Always notify, changed or not: a listener may be waiting for first data or
            # for its "refreshing" spinner to stop.
            for cb in self.on_nodes_changed:
                cb(location)
            if prefetch and self.config.prefetch_subfolders:
                self._prefetch(nodes)
            return len(nodes)

        return self.queue.submit(
            "list", work, priority=priority, key=f"list:{location}", title=f"Listing {location}"
        )

    def _prefetch(self, nodes: list[Node]) -> None:
        folders = [n for n in nodes if n.is_folder and n.location]
        for n in folders[: self.config.prefetch_limit]:
            if self.cache.get_listing(n.location) is None:
                self.refresh(n.location, Priority.SYNC)

    # ------------------------------------------------------------------ changes

    def _uid_of(self, location: str) -> str | None:
        last = [s for s in P.split_segments(location) if s][-1:]
        if last and P.is_node_uid(last[0]):
            return last[0]
        return self.cache.uid_for_location(location)

    def _folder_locations(self, uid: str | None) -> list[str]:
        """Listing locations that show the contents of folder ``uid``."""
        if not uid:
            return []
        locs = [P.section_root(P.MY_FILES) + "/" + uid]
        if uid == self.root_uid:
            locs.append(P.section_root(P.MY_FILES))
        return locs

    def _containing(self, locations: Sequence[str]) -> set[str]:
        out: set[str] = set()
        for loc in locations:
            uid = self._uid_of(loc)
            if uid:
                out.update(self.cache.listings_containing(uid))
                node = self.cache.get_node(uid)
                if node:
                    out.update(self._folder_locations(node.parent_uid))
            if P.section_of(loc) == P.TRASH:
                out.add(P.section_root(P.TRASH))
        return out

    def _after_change(self, locations: set[str]) -> None:
        for loc in locations:
            self.cache.mark_stale(loc)
            self.refresh(loc, Priority.OPS)
        self.mirror.on_remote_change(set(locations))

    def notice(self, title: str, body: str = "") -> None:
        log.info("notice: %s", title)
        for cb in self.on_notice:
            cb(title, body)

    def _op(
        self,
        kind: str,
        title: str,
        coro_factory,
        affected: Callable[[], set[str]],
        resource: Resource = Resource.REPL,
        priority: Priority = Priority.OPS,
    ) -> Job:
        async def work(job: Job):
            # Work out affected listings before the change (the cache still knows parents).
            before = affected()
            result = await self._call(coro_factory(job))
            self._after_change(before | affected())
            return result

        return self.queue.submit(kind, work, priority=priority, resource=resource, title=title)

    def mkdir(self, parent: str, name: str) -> Job:
        return self._op(
            "mkdir",
            f"Creating folder “{name}”",
            lambda job: self.backend.mkdir(parent, name),
            lambda: {parent},
        )

    def rename(self, location: str, new_name: str) -> Job:
        return self._op(
            "rename",
            f"Renaming to “{new_name}”",
            lambda job: self.backend.rename(location, new_name),
            lambda: self._containing([location]),
        )

    def move(self, locations: Sequence[str], target: str) -> Job:
        return self._op(
            "move",
            f"Moving {_plural(len(locations), 'item')}",
            lambda job: self.backend.move(locations, target),
            lambda: self._containing(locations) | {target},
        )

    def trash(self, locations: Sequence[str]) -> Job:
        return self._op(
            "trash",
            f"Moving {_plural(len(locations), 'item')} to Trash",
            lambda job: self.backend.trash(locations),
            lambda: self._containing(locations) | {P.section_root(P.TRASH)},
        )

    def restore(self, locations: Sequence[str]) -> Job:
        def affected():
            out = {P.section_root(P.TRASH)}
            for loc in locations:
                uid = self._uid_of(loc)
                node = self.cache.get_node(uid) if uid else None
                if node:
                    out.update(self._folder_locations(node.parent_uid))
            return out

        return self._op(
            "restore",
            f"Restoring {_plural(len(locations), 'item')}",
            lambda job: self.backend.restore(locations),
            affected,
        )

    def delete(self, locations: Sequence[str]) -> Job:
        return self._op(
            "delete",
            f"Deleting {_plural(len(locations), 'item')} permanently",
            lambda job: self.backend.delete(locations),
            lambda: self._containing(locations) | {P.section_root(P.TRASH)},
        )

    def empty_trash(self) -> Job:
        return self._op(
            "empty-trash",
            "Emptying Trash",
            lambda job: self.backend.empty_trash(),
            lambda: {P.section_root(P.TRASH)},
            resource=Resource.PROCESS,
        )

    # ------------------------------------------------------------------ transfers

    def upload(self, local_paths: Sequence[str], parent: str) -> Job:
        names = [Path(p).name for p in local_paths]
        title = (
            f"Uploading “{names[0]}”"
            if len(names) == 1
            else f"Uploading {_plural(len(names), 'item')}"
        )
        total = _local_size(local_paths)

        def coro(job: Job):
            return self.backend.upload(
                local_paths,
                parent,
                file_strategy="rename",
                folder_strategy="merge",
                total_bytes=total,
                on_progress=lambda s: job.set_progress(s.fraction, s.summary),
            )

        return self._op(
            "upload",
            title,
            coro,
            lambda: {parent},
            resource=Resource.PROCESS,
            priority=Priority.TRANSFER,
        )

    def download(self, locations: Sequence[str], local_folder: str) -> Job:
        nodes = [self.cache.get_node(u) for u in map(self._uid_of, locations) if u]
        names = [n.display_name for n in nodes if n]
        title = (
            f"Downloading “{names[0]}”"
            if len(locations) == 1 and names
            else f"Downloading {_plural(len(locations), 'item')}"
        )
        sizes = [n.size for n in nodes if n and not n.is_folder]
        total = sum(sizes) if nodes and len(sizes) == len(locations) else None

        def coro(job: Job):
            return self.backend.download(
                locations,
                local_folder,
                file_strategy="rename",
                folder_strategy="merge",
                total_bytes=total,
                on_progress=lambda s: job.set_progress(s.fraction, s.summary),
            )

        return self._op(
            "download", title, coro, set, resource=Resource.PROCESS, priority=Priority.TRANSFER
        )

    # ------------------------------------------------------------------ sign-in

    def sign_in(self) -> Job:
        existing = self.queue.find_pending_or_running("sign-in")
        if existing:
            return existing

        def on_url(url: str) -> None:
            self.status["sign_in_url"] = url
            for cb in self.on_status:
                cb(dict(self.status))

        async def work(job: Job):
            self._set_status(SIGNING_IN, "Waiting for sign-in in your browser…")
            try:
                await self.backend.login(on_url)
            except DriveError as e:
                self._set_status(SIGNED_OUT, e.message)
                raise
            except asyncio.CancelledError:
                self._set_status(SIGNED_OUT, "Sign-in cancelled")
                raise
            if await self._probe():
                for loc in self.cache.locations():
                    self.cache.mark_stale(loc)
                for cb in self.on_nodes_changed:
                    cb("*")

        return self.queue.submit(
            "sign-in",
            work,
            priority=Priority.OPS,
            resource=Resource.PROCESS,
            key="sign-in",
            title="Signing in",
        )

    # ------------------------------------------------------------------ open/edit

    def open_for_edit(self, location: str) -> Job:
        uid = self._uid_of(location)
        node = self.cache.get_node(uid) if uid else None
        name = node.display_name if node else "file"

        async def work(job: Job):
            return await self._call(self.edits.open(location))

        return self.queue.submit(
            "open",
            work,
            priority=Priority.OPS,
            resource=Resource.PROCESS,
            title=f"Opening “{name}”",
            key=f"open:{location}",
        )

    def _submit_edit_upload(self, rec, factory) -> None:
        async def work(job: Job):
            outcome = await self._call(factory())
            return outcome

        self.queue.submit(
            "upload",
            work,
            priority=Priority.TRANSFER,
            resource=Resource.PROCESS,
            title=f"Saving “{rec.remote_name}” to Drive",
        )

    async def size(self, location: str) -> SizeInfo:
        return await self._call(self.backend.size(location))

    # ------------------------------------------------------------------ settings

    def get_config(self) -> dict[str, Any]:
        return {k: getattr(self.config, k) for k in CONFIG_KEYS}

    def set_config(self, changes: dict[str, Any]) -> dict[str, Any]:
        unknown = set(changes) - set(CONFIG_KEYS)
        if unknown:
            raise ValueError(f"unknown settings: {', '.join(sorted(unknown))}")
        old_dir, old_roots = self.config.mirror_path, list(self.config.mirror_folders)
        for k, v in changes.items():
            current = getattr(self.config, k)
            if isinstance(current, bool):
                v = bool(v)
            elif isinstance(current, int):
                v = int(v)
                if v < 1:
                    raise ValueError(f"{k} must be at least 1")
            elif isinstance(current, list):
                v = [str(x) for x in v]
            else:
                v = str(v)
            setattr(self.config, k, v)
        save_config(self.config, self.config_path)
        if "max_transfers" in changes:
            self.queue.limits.process_total = self.config.max_transfers + 1
            self.queue.limits.per_priority[Priority.TRANSFER] = self.config.max_transfers
        if "mirror_dir" in changes or "mirror_folders" in changes:
            self.mirror.apply_settings(old_dir, old_roots)
        cfg = self.get_config()
        for cb in self.on_config:
            cb(cfg)
        return cfg

    # ------------------------------------------------------------------ jobs

    @staticmethod
    def job_info(job: Job) -> dict[str, Any]:
        return {
            "id": job.id,
            "kind": job.kind,
            "title": job.title,
            "state": job.state.value,
            "fraction": -1.0 if job.fraction is None else float(job.fraction),
            "detail": job.detail,
            "error_kind": job.error.kind if job.error else "",
            "error_message": (job.error.message if job.error else ""),
            "error_detail": (job.error.detail if job.error else ""),
            "result": job.result if isinstance(job.result, str) else "",
        }

    def jobs(self) -> list[dict[str, Any]]:
        recent = [
            j
            for j in self.queue.jobs.values()
            if j.state in (JobState.PENDING, JobState.RUNNING) or time.time() - j.created < 300
        ]
        return [self.job_info(j) for j in recent if j.kind not in INTERNAL_KINDS]
