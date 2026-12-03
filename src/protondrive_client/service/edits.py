"""Open/edit round-trip: open a Drive file in a local app, upload saves back.

Each opened file gets a private copy in ``~/.cache/protondrive-client/edit/<uid>/``.
The copy is polled for changes; a few seconds after the last save it is uploaded as a
new revision. If the Drive file changed in the meantime (its revision no longer matches
the one the copy started from), the save is uploaded as
``name (conflicted copy YYYY-MM-DD HHMM).ext`` instead, and later saves follow that copy.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from pathlib import Path

from ..core import paths as P
from ..core.backend import DriveBackend
from ..core.cache import default_cache_dir

log = logging.getLogger(__name__)

POLL_SECONDS = 2.0
SETTLE_SECONDS = 3.0
CLEANUP_AFTER_DAYS = 7
RETRY_DELAY_SECONDS = 30.0


@dataclass
class EditRecord:
    uid: str
    location: str  # UID path of the Drive file
    parent_location: str
    remote_name: str  # name on Drive (changes to the conflicted copy's name after a conflict)
    path: str  # local copy
    base_revision: str | None
    synced_mtime: float
    synced_size: int
    last_activity: float
    pending_since: float = 0.0  # when a change was first seen; 0 = in sync


def conflicted_name(name: str, when: float | None = None) -> str:
    stamp = time.strftime("%Y-%m-%d %H%M", time.localtime(when or time.time()))
    stem, dot, ext = name.rpartition(".")
    if dot and stem:
        return f"{stem} (conflicted copy {stamp}).{ext}"
    return f"{name} (conflicted copy {stamp})"


class EditManager:
    def __init__(self, backend: DriveBackend, edit_dir: Path | None = None):
        self.backend = backend
        self.dir = edit_dir or default_cache_dir() / "edit"
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        self.records: dict[str, EditRecord] = {}
        #: Called to run an upload as a queued job: (record, coroutine factory) -> awaitable.
        self.submit_upload: Callable[[EditRecord, Callable[[], Awaitable]], None] | None = None
        self.on_notice: list[Callable[[str, str], None]] = []
        self.on_uploaded: list[Callable[[EditRecord], None]] = []
        self._uploading: set[str] = set()
        self._task: asyncio.Task | None = None
        self._load()

    # ---------------------------------------------------------------- persistence

    @property
    def _state_file(self) -> Path:
        return self.dir / "edits.json"

    def _load(self) -> None:
        try:
            data = json.loads(self._state_file.read_text())
            self.records = {d["uid"]: EditRecord(**d) for d in data}
        except (OSError, ValueError, TypeError):
            self.records = {}

    def _save(self) -> None:
        tmp = self._state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps([asdict(r) for r in self.records.values()]))
        tmp.replace(self._state_file)

    # ---------------------------------------------------------------- open

    async def open(self, location: str) -> str:
        """Ensure an up-to-date local copy exists; returns its path."""
        node = await self.backend.info(location)
        if node.is_folder:
            raise ValueError("folders can't be opened for editing")
        rec = self.records.get(node.uid)
        if rec and Path(rec.path).exists():
            local_changed = self._changed(rec)
            if local_changed or rec.base_revision == node.revision_uid:
                rec.last_activity = time.time()
                self._save()
                return rec.path
        section = P.section_of(location) or P.MY_FILES
        parent = (
            (P.section_root(section) + "/" + node.parent_uid)
            if node.parent_uid
            else P.section_root(section)
        )
        d = self.dir / node.uid
        if d.exists():
            shutil.rmtree(d)
        d.mkdir(parents=True)
        os.chmod(d, 0o700)
        await self.backend.download(
            [P.node_location(section, node.uid, node.name)], str(d), file_strategy="remove"
        )
        path = d / (node.name or node.uid)
        if not path.exists():
            files = [p for p in d.iterdir() if p.is_file()]
            if not files:
                raise FileNotFoundError("download produced no file")
            path = files[0]
        if node.mtime:
            os.utime(path, (node.mtime, node.mtime))
        st = path.stat()
        self.records[node.uid] = EditRecord(
            uid=node.uid,
            location=P.node_location(section, node.uid, node.name),
            parent_location=parent,
            remote_name=node.name or path.name,
            path=str(path),
            base_revision=node.revision_uid,
            synced_mtime=st.st_mtime,
            synced_size=st.st_size,
            last_activity=time.time(),
        )
        self._save()
        return str(path)

    # ---------------------------------------------------------------- watching

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._poll_loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    @staticmethod
    def _changed(rec: EditRecord) -> bool:
        try:
            st = os.stat(rec.path)
        except OSError:
            return False
        return st.st_mtime != rec.synced_mtime or st.st_size != rec.synced_size

    async def _poll_loop(self) -> None:
        self.cleanup()
        while True:
            await asyncio.sleep(POLL_SECONDS)
            self.poll()

    def poll(self, now: float | None = None) -> list[EditRecord]:
        """Check copies for saves; queue uploads for those that have settled."""
        now = now or time.time()
        ready = []
        for rec in list(self.records.values()):
            if rec.uid in self._uploading:
                continue
            if not self._changed(rec):
                rec.pending_since = 0.0
                continue
            st = os.stat(rec.path)
            if not rec.pending_since:
                rec.pending_since = now
            # Wait until the file has stopped changing for a few seconds.
            if (
                now - max(rec.pending_since, st.st_mtime) >= SETTLE_SECONDS
                or now - rec.pending_since >= 30
            ):
                ready.append(rec)
        for rec in ready:
            self._uploading.add(rec.uid)
            if self.submit_upload:
                self.submit_upload(rec, lambda rec=rec: self.upload(rec))
            else:
                asyncio.ensure_future(self.upload(rec))
        return ready

    # ---------------------------------------------------------------- upload

    async def upload(self, rec: EditRecord) -> str:
        """Upload the local copy. Returns:

        - "uploaded": saved as a new revision of the Drive file;
        - "conflict": the Drive file changed since the copy was opened, so the save went to
          a conflicted copy instead;
        - "superseded": the save became a revision, but another device's save replaced it
          before we could confirm it, so it was also saved as a conflicted copy.

        Drive offers no conditional upload, so the revision check runs as late as possible
        (right before the upload starts) and the result is verified afterwards.
        """
        original_uid = rec.uid
        try:
            src = Path(rec.path)
            st = src.stat()
            # Prepare everything local first, so the check below is the last step before
            # the upload starts.
            staging = Path(rec.path).parent / ".upload"
            if staging.exists():
                shutil.rmtree(staging)
            staging.mkdir()
            tmp = staging / rec.remote_name
            shutil.copy2(src, tmp)

            current = await self.backend.info(rec.location)
            if current.revision_uid != rec.base_revision:
                original = rec.remote_name
                await self._save_conflicted_copy(rec, src, staging)
                outcome = "conflict"
                self._notice(rec, original, "The file changed on Drive while you were editing it.")
            else:
                result = await self.backend.upload(
                    [str(tmp)], rec.parent_location, file_strategy="create-new-revision"
                )
                after = await self.backend.info(rec.location)
                if self._is_ours(after, st, result):
                    rec.base_revision = after.revision_uid
                    outcome = "uploaded"
                else:
                    # Another device's save landed right after ours and is now current. Ours
                    # is in the version history; also keep it visible as a conflicted copy.
                    original = rec.remote_name
                    await self._save_conflicted_copy(rec, src, staging)
                    outcome = "superseded"
                    self._notice(
                        rec,
                        original,
                        "Another device saved a change moments after yours. Its version is "
                        "the current one; yours is kept as this copy.",
                    )
            shutil.rmtree(staging, ignore_errors=True)
            rec.synced_mtime, rec.synced_size = st.st_mtime, st.st_size
            rec.pending_since = 0.0
            rec.last_activity = time.time()
            self.records[rec.uid] = rec
            self._save()
            for cb in self.on_uploaded:
                cb(rec)
            return outcome
        except BaseException:
            # Try again later rather than on every poll (e.g. while offline).
            rec.pending_since = time.time() + RETRY_DELAY_SECONDS
            raise
        finally:
            self._uploading.discard(original_uid)
            self._uploading.discard(rec.uid)

    @staticmethod
    def _is_ours(node, st: os.stat_result, result) -> bool:
        """Is the Drive file's current revision the one we just uploaded?

        The CLI returns no revision ID for uploads, so compare what it records: the claimed
        size and the original modification time (kept to the millisecond). If our content
        was identical to the current revision, the CLI skips the upload: that's ours too.
        """
        if result is not None and result.transferred_items == 0 and result.skipped_items:
            return True
        return (
            node.size == st.st_size
            and node.mtime is not None
            and abs(node.mtime - st.st_mtime) < 0.002
        )

    async def _save_conflicted_copy(self, rec: EditRecord, src: Path, staging: Path) -> None:
        """Upload the local copy as a conflicted copy and follow it from now on."""
        name = conflicted_name(rec.remote_name)
        tmp = staging / name
        shutil.copy2(src, tmp)
        await self.backend.upload([str(tmp)], rec.parent_location, file_strategy="rename")
        for n in await self.backend.list(rec.parent_location):
            if n.name == name:
                self.records.pop(rec.uid, None)
                rec.uid, rec.remote_name = n.uid, name
                rec.location = n.location
                rec.base_revision = n.revision_uid
                break

    def _notice(self, rec: EditRecord, original: str, body: str) -> None:
        title = f"Your copy of “{original}” was saved as “{rec.remote_name}”"
        for cb in self.on_notice:
            cb(title, body)

    # ---------------------------------------------------------------- cleanup

    def cleanup(self, now: float | None = None) -> int:
        """Remove copies that are in sync and untouched for a week."""
        now = now or time.time()
        removed = 0
        for rec in list(self.records.values()):
            if self._changed(rec) or now - rec.last_activity < CLEANUP_AFTER_DAYS * 86400:
                continue
            shutil.rmtree(Path(rec.path).parent, ignore_errors=True)
            self.records.pop(rec.uid, None)
            removed += 1
        if removed:
            self._save()
        return removed
