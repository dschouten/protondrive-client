"""DriveBackend implementation on top of the proton-drive CLI."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from . import paths as P
from .backend import (
    DOWNLOAD_FILE_STRATEGIES,
    DOWNLOAD_FOLDER_STRATEGIES,
    UPLOAD_FILE_STRATEGIES,
    UPLOAD_FOLDER_STRATEGIES,
    DriveBackend,
    ProgressCallback,
)
from .errors import CliCrash, DriveError, LockBusy, TransferFailed, UnexpectedOutput, classify
from .models import Node, SizeInfo, TransferResult
from .progress import ProgressParser, parse_transfer_summary
from .runner import CliOutput, ReplWorker, SpawnGate, find_cli, run_oneshot

log = logging.getLogger(__name__)

#: Upload/download JSON summaries are a single object on the last JSON line(s).
_TRANSFER_TIMEOUT = None  # transfers may legitimately take hours


def _node(d: Any) -> Node:
    """Node from CLI JSON, turning shape surprises into a clear error."""
    try:
        return Node.from_cli(d)
    except (KeyError, TypeError, AttributeError, ValueError) as e:
        raise UnexpectedOutput(detail=f"unexpected node data: {e!r}") from e


def _parse_json(text: str) -> Any:
    text = text.strip()
    if not text:
        raise ValueError("empty output")
    return json.loads(text)


class ProtonCliBackend(DriveBackend):
    """Runs metadata commands on a small pool of persistent REPL workers and transfers
    as one-shot processes inside a pseudo-terminal (for progress).

    Concurrency limits are the caller's responsibility (the JobQueue); the backend just
    hands each metadata command to an idle worker, starting one if needed.
    """

    def __init__(
        self,
        cli: Path | None = None,
        *,
        repl_workers: int = 2,
        spawn_interval: float = 1.0,
        command_timeout: float = 120.0,
    ):
        self.cli = cli or find_cli()
        self.gate = SpawnGate(spawn_interval)
        self.command_timeout = command_timeout
        self._workers = [
            ReplWorker(self.cli, self.gate, name=f"repl{i}") for i in range(repl_workers)
        ]
        self._idle: asyncio.Queue[ReplWorker] = asyncio.Queue()
        for w in self._workers:
            self._idle.put_nowait(w)

    async def warm_up(self) -> None:
        """Start idle REPL workers that aren't running yet and let each make one request, so
        the first user actions don't pay the CLI's start-up and session-setup cost. Busy
        workers are left alone; failures are ignored."""
        idle = []
        while not self._idle.empty():
            idle.append(self._idle.get_nowait())
        # Put live ones straight back so browsing can use them meanwhile.
        cold = []
        for w in idle:
            if w.alive:
                self._idle.put_nowait(w)
            else:
                cold.append(w)
        for w in cold:
            try:
                await w.start()
                # A session's first request to Proton pays a one-off setup cost (1.5-2 s);
                # make a cheap one now so the user's first real action doesn't.
                await w.run(
                    self._argv(["filesystem", "info", P.section_root(P.MY_FILES)]),
                    timeout=self.command_timeout,
                )
            except DriveError as e:
                log.info("warm-up of %s failed: %s", w.name, e.kind)
            finally:
                self._idle.put_nowait(w)

    async def close(self) -> None:
        await asyncio.gather(*(w.close() for w in self._workers), return_exceptions=True)

    # ------------------------------------------------------------------ plumbing

    @staticmethod
    def _argv(args: Sequence[str]) -> list[str]:
        """``group command positionals…`` -> ``group command --json -- positionals…``.

        ``--`` ends option parsing, so names starting with ``-`` (``-x``, ``--help``) are
        taken literally instead of as options.
        """
        return [*args[:2], "--json", "--", *args[2:]]

    async def _repl(self, *args: str, retries: int = 1) -> Any:
        """Run a metadata command on an idle REPL worker and return parsed JSON."""
        worker = await self._idle.get()
        try:
            for attempt in range(retries + 1):
                try:
                    out = await worker.run(self._argv(args), timeout=self.command_timeout)
                except (CliCrash, LockBusy) as e:
                    # The worker died; a fresh one is started on the next attempt.
                    if attempt < retries:
                        log.info("%s died (%s); retrying %s", worker.name, e.kind, args[:2])
                        continue
                    raise
                return self._result(out, args)
        finally:
            self._idle.put_nowait(worker)

    @staticmethod
    def _result(out: CliOutput, args: Sequence[str]) -> Any:
        if out.stdout.strip():
            try:
                return _parse_json(out.stdout)
            except ValueError:
                pass
        if not out.stderr.strip() and not out.stdout.strip():
            return None  # command succeeded with no output
        raise classify(out.returncode, out.stdout, out.stderr)

    async def _oneshot_json(self, *args: str) -> Any:
        out = await run_oneshot(self.cli, self._argv(args), self.gate, timeout=self.command_timeout)
        if out.returncode == 0:
            try:
                return _parse_json(out.stdout) if out.stdout.strip() else None
            except ValueError:
                pass
        raise classify(out.returncode, out.stdout, out.stderr)

    @staticmethod
    def _with_locations(nodes: list[Node], listing_path: str) -> list[Node]:
        section = P.section_of(listing_path)
        for n in nodes:
            n.location = P.node_location(section, n.uid, n.name)
        return nodes

    # ------------------------------------------------------------------ metadata

    def pinned_version(self) -> str | None:
        """The CLI version this build was tested with (shipped next to the binary)."""
        f = self.cli.parent / "proton-drive.version"
        try:
            return f.read_text().strip() or None
        except OSError:
            return None

    async def version(self) -> str:
        out = await run_oneshot(self.cli, ["version"], self.gate, timeout=30)
        return out.stdout.splitlines()[0].strip() if out.stdout else ""

    async def list(self, path: str) -> list[Node]:
        data = await self._repl("filesystem", "list", path)
        if data is not None and not isinstance(data, list):
            raise UnexpectedOutput(detail=f"list returned {type(data).__name__}")
        nodes = [_node(d) for d in (data or []) if isinstance(d, dict) and "uid" in d]
        return self._with_locations(nodes, path)

    async def info(self, path: str) -> Node:
        node = _node(await self._repl("filesystem", "info", path))
        section = P.section_of(path)
        node.location = (
            path
            if P.split_segments(path)[-1] in ("", section)
            else P.node_location(section, node.uid, node.name)
        )
        return node

    async def size(self, path: str) -> SizeInfo:
        d = await self._repl("filesystem", "size", path)
        return SizeInfo(
            size=int(d.get("size", 0)), descendants=int(d.get("numberOfDescendants", 0))
        )

    async def check_session(self) -> None:
        await self._repl("filesystem", "list", P.section_root(P.MY_FILES), retries=0)

    # ------------------------------------------------------------------ changes

    async def mkdir(self, parent: str, name: str) -> Node:
        node = Node.from_cli(
            await self._repl("filesystem", "create-folder", parent, name, retries=0)
        )
        return self._with_locations([node], parent)[0]

    async def rename(self, path: str, new_name: str) -> Node:
        node = _node(await self._repl("filesystem", "rename", path, new_name, retries=0))
        return self._with_locations([node], path)[0]

    async def move(self, paths: Sequence[str], target_parent: str) -> None:
        self._check_batch(await self._repl("filesystem", "move", *paths, target_parent, retries=0))

    async def trash(self, paths: Sequence[str]) -> None:
        self._check_batch(await self._repl("filesystem", "trash", *paths, retries=0))

    async def restore(self, paths: Sequence[str]) -> None:
        self._check_batch(await self._repl("filesystem", "restore", *paths, retries=0))

    async def delete(self, paths: Sequence[str]) -> None:
        self._check_batch(await self._repl("filesystem", "delete", *paths, retries=0))

    async def empty_trash(self) -> None:
        await self._oneshot_json("filesystem", "empty-trash")

    @staticmethod
    def _check_batch(result: Any) -> None:
        """Batch commands return [{"uid", "ok", "error"?}, ...]; raise if any failed."""
        if not isinstance(result, list):
            return
        failed = [r for r in result if isinstance(r, dict) and r.get("ok") is False]
        if failed:
            msg = "; ".join(str(r.get("error") or r.get("message") or "failed") for r in failed)
            err = classify(1, "", msg)
            if err.kind == "error":
                err = DriveError(message=msg, detail=msg)
            raise err

    # ------------------------------------------------------------------ transfers

    async def _transfer(
        self, args: list[str], on_progress: ProgressCallback | None, total_bytes: int | None
    ) -> TransferResult:
        parser = ProgressParser(total_bytes)

        def on_output(chunk: bytes) -> None:
            state = parser.feed(chunk)
            if state is not None and on_progress:
                on_progress(state)

        # No --json here: JSON mode suppresses the progress display even on a terminal,
        # so the plain-text summary is parsed instead.
        out = await run_oneshot(
            self.cli,
            args,
            self.gate,
            use_pty=True,
            on_output=on_output,
            timeout=_TRANSFER_TIMEOUT,
        )
        parser.finish()
        summary = parse_transfer_summary(parser.other_text())
        if summary is None:
            raise classify(out.returncode, out.stdout, out.stderr)
        result = TransferResult.from_cli(summary)
        if result.failed_items:
            detail = "; ".join(
                str(f.get("error", f)) if isinstance(f, dict) else str(f) for f in result.failures
            )[:500]
            err = classify(1, "", detail)
            if err.kind == "error":
                err = TransferFailed(detail=detail)
            err.result = result  # type: ignore[attr-defined]
            raise err
        return result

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
        assert file_strategy in UPLOAD_FILE_STRATEGIES
        assert folder_strategy in UPLOAD_FOLDER_STRATEGIES
        args = [
            "filesystem",
            "upload",
            "-f",
            file_strategy,
            "-d",
            folder_strategy,
            "--",
            *(os.path.abspath(str(p)) for p in local_paths),
            parent,
        ]
        return await self._transfer(args, on_progress, total_bytes)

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
        assert file_strategy in DOWNLOAD_FILE_STRATEGIES
        assert folder_strategy in DOWNLOAD_FOLDER_STRATEGIES
        args = [
            "filesystem",
            "download",
            "-f",
            file_strategy,
            "-d",
            folder_strategy,
            "--",
            *paths,
            os.path.abspath(str(local_folder)),
        ]
        return await self._transfer(args, on_progress, total_bytes)

    # ------------------------------------------------------------------ sign-in

    async def login(self, on_url: Callable[[str], None]) -> None:
        buf = bytearray()

        def on_output(chunk: bytes) -> None:
            buf.extend(chunk)
            for line in bytes(buf).decode("utf-8", "replace").splitlines():
                line = line.strip()
                if line.startswith("{") and "signInUrl" in line:
                    try:
                        url = json.loads(line)["signInUrl"]
                    except (ValueError, KeyError):
                        continue
                    on_url(url)
                    buf.clear()
                    return

        out = await run_oneshot(
            self.cli, ["auth", "login", "--json"], self.gate, on_output=on_output, timeout=None
        )
        if out.returncode != 0:
            raise classify(out.returncode, out.stdout, out.stderr)
        # The REPL workers hold the old (signed-out) session; restart them.
        for w in self._workers:
            await w.kill()
