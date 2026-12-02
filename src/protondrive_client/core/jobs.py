"""Prioritised job queue with per-kind concurrency limits.

Two resources:
- ``REPL``: the persistent CLI workers used for metadata and quick changes;
- ``PROCESS``: one-shot CLI processes used for transfers and sign-in.

Priorities (lower runs first): BROWSE < OPS < TRANSFER < SYNC. Limits guarantee that
background sync can never occupy every REPL worker, so browsing stays responsive, and
transfers never use REPL workers at all.
"""

from __future__ import annotations

import asyncio
import enum
import itertools
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from .errors import DriveError

log = logging.getLogger(__name__)


class Priority(enum.IntEnum):
    BROWSE = 0
    OPS = 1
    TRANSFER = 2
    SYNC = 3


class Resource(enum.Enum):
    REPL = "repl"
    PROCESS = "process"


class JobState(enum.Enum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass
class Job:
    id: str
    kind: str  # e.g. "list", "upload", "rename"
    title: str  # short human description for the transfer popover
    priority: Priority
    resource: Resource
    factory: Callable[[Job], Awaitable[Any]]
    seq: int = 0
    state: JobState = JobState.PENDING
    fraction: float | None = None
    detail: str = ""
    error: DriveError | None = None
    result: Any = None
    created: float = field(default_factory=time.time)
    key: str | None = None  # de-duplication key (e.g. "list:/my-files")
    _task: asyncio.Task | None = None
    _done: asyncio.Future | None = None

    def set_progress(self, fraction: float | None, detail: str = "") -> None:
        self.fraction = fraction
        self.detail = detail
        if self._queue:
            self._queue._emit_progress(self)

    _queue: JobQueue | None = None

    async def wait(self) -> Any:
        assert self._done is not None
        return await asyncio.shield(self._done)


@dataclass
class Limits:
    repl_total: int = 2
    process_total: int = 2
    per_priority: dict[Priority, int] = field(
        default_factory=lambda: {
            Priority.BROWSE: 2,
            Priority.OPS: 1,
            Priority.SYNC: 1,
            Priority.TRANSFER: 2,
        }
    )


class JobQueue:
    def __init__(self, limits: Limits | None = None):
        self.limits = limits or Limits()
        self._ids = itertools.count(1)
        self._seq = itertools.count()
        self.jobs: dict[str, Job] = {}
        self._pending: list[Job] = []
        self._running: list[Job] = []
        self.on_added: list[Callable[[Job], None]] = []
        self.on_progress: list[Callable[[Job], None]] = []
        self.on_finished: list[Callable[[Job], None]] = []

    # ---------------------------------------------------------------- public

    def submit(
        self,
        kind: str,
        factory: Callable[[Job], Awaitable[Any]],
        *,
        priority: Priority,
        resource: Resource = Resource.REPL,
        title: str = "",
        key: str | None = None,
    ) -> Job:
        """Queue a job. With ``key``, an identical job that is still pending is reused
        (and promoted if the new request has higher priority)."""
        if key:
            for j in self._pending:
                if j.key == key:
                    if priority < j.priority:
                        j.priority = priority
                    self._schedule()
                    return j
        job = Job(
            id=str(next(self._ids)),
            kind=kind,
            title=title or kind,
            priority=priority,
            resource=resource,
            factory=factory,
            seq=next(self._seq),
            key=key,
        )
        job._queue = self
        job._done = asyncio.get_running_loop().create_future()
        self.jobs[job.id] = job
        self._pending.append(job)
        for cb in self.on_added:
            cb(job)
        self._schedule()
        return job

    def find_pending_or_running(self, key: str) -> Job | None:
        for j in (*self._running, *self._pending):
            if j.key == key:
                return j
        return None

    def cancel(self, job_id: str) -> bool:
        job = self.jobs.get(job_id)
        if job is None:
            return False
        if job.state is JobState.PENDING:
            self._pending.remove(job)
            self._finish(job, JobState.CANCELLED)
            self._schedule()
            return True
        if job.state is JobState.RUNNING and job._task:
            job._task.cancel()
            return True
        return False

    def active(self) -> list[Job]:
        return [*self._running, *self._pending]

    async def shutdown(self) -> None:
        for j in list(self._pending):
            self.cancel(j.id)
        for j in list(self._running):
            if j._task:
                j._task.cancel()
        await asyncio.gather(*(j._task for j in self._running if j._task), return_exceptions=True)

    # ---------------------------------------------------------------- internals

    def _count(self, *, resource: Resource | None = None, priority: Priority | None = None):
        return sum(
            1
            for j in self._running
            if (resource is None or j.resource is resource)
            and (priority is None or j.priority is priority)
        )

    def _fits(self, job: Job) -> bool:
        total = (
            self.limits.repl_total if job.resource is Resource.REPL else self.limits.process_total
        )
        if self._count(resource=job.resource) >= total:
            return False
        cap = self.limits.per_priority.get(job.priority, total)
        return self._count(resource=job.resource, priority=job.priority) < cap

    def _schedule(self) -> None:
        self._pending.sort(key=lambda j: (j.priority, j.seq))
        for job in list(self._pending):
            if self._fits(job):
                self._pending.remove(job)
                self._running.append(job)
                job.state = JobState.RUNNING
                job._task = asyncio.create_task(self._run(job), name=f"job-{job.id}-{job.kind}")

    async def _run(self, job: Job) -> None:
        try:
            job.result = await job.factory(job)
        except asyncio.CancelledError:
            self._finish(job, JobState.CANCELLED)
        except DriveError as e:
            job.error = e
            self._finish(job, JobState.FAILED)
        except Exception as e:  # noqa: BLE001 - report, don't kill the queue
            log.exception("job %s (%s) crashed", job.id, job.kind)
            job.error = DriveError(message=f"Unexpected error: {e}", detail=repr(e))
            self._finish(job, JobState.FAILED)
        else:
            self._finish(job, JobState.DONE)
        finally:
            if job in self._running:
                self._running.remove(job)
            self._schedule()

    def _finish(self, job: Job, state: JobState) -> None:
        job.state = state
        if job._done and not job._done.done():
            if state is JobState.DONE:
                job._done.set_result(job.result)
            elif state is JobState.FAILED:
                job._done.set_exception(job.error)
                job._done.exception()  # mark retrieved; callers may not await
            else:
                job._done.cancel()
        for cb in self.on_finished:
            cb(job)
        # Keep finished jobs briefly for GetJobs; prune old ones.
        if len(self.jobs) > 500:
            for jid in [
                k
                for k, j in self.jobs.items()
                if j.state not in (JobState.PENDING, JobState.RUNNING)
            ][:250]:
                del self.jobs[jid]

    def _emit_progress(self, job: Job) -> None:
        for cb in self.on_progress:
            cb(job)
