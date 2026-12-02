"""Running the proton-drive CLI.

Two modes (see docs/CLI-NOTES.md):

- ``ReplWorker``: a long-lived ``proton-drive`` process in REPL mode (started with no
  arguments). One session serves many commands at ~0.2–0.4 s each instead of 2–5 s per
  process. Commands are written as single lines; the ``proton-drive> `` prompt on
  stdout marks the end of each command's output.
- ``run_oneshot``: one process per command, optionally inside a pseudo-terminal so the
  CLI prints transfer progress. Used for transfers (which can prompt and need progress)
  and sign-in.

All process starts go through a shared ``SpawnGate``: simultaneous starts crash on the
CLI's internal SQLite lock, while starts ~0.7 s apart are fine.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import logging
import os
import pty
import struct
import termios
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from .errors import CliCrash, CliNotFound, CliTimeout, LockBusy, classify

log = logging.getLogger(__name__)

PROMPT = b"proton-drive> "
INSTALLED_CLI = Path("/usr/lib/protondrive-client/proton-drive")
_DEV_CLI = Path(__file__).resolve().parents[3] / "vendor" / "proton-drive"


def find_cli() -> Path:
    """Locate the CLI: $PDC_CLI, then the bundled install path, then the dev vendor copy."""
    candidates = []
    if env := os.environ.get("PDC_CLI"):
        candidates.append(Path(env))
    candidates += [INSTALLED_CLI, _DEV_CLI]
    for c in candidates:
        if c.is_file() and os.access(c, os.X_OK):
            return c
    raise CliNotFound(detail="looked in: " + ", ".join(map(str, candidates)))


def quote_arg(arg: str) -> str:
    """Quote one argument for the REPL's POSIX-like line splitter.

    Single quotes are literal (no escapes), so ``\\/`` path escapes survive intact.
    """
    if "\n" in arg or "\r" in arg:
        raise ValueError("arguments containing newlines can't be sent to the CLI REPL")
    return "'" + arg.replace("'", "'\"'\"'") + "'"


class SpawnGate:
    """Serialise CLI process starts with a minimum interval between them."""

    def __init__(self, min_interval: float = 1.0):
        self.min_interval = min_interval
        self._lock = asyncio.Lock()
        self._last = 0.0

    async def wait_turn(self) -> None:
        async with self._lock:
            delay = self._last + self.min_interval - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            self._last = time.monotonic()


@dataclass
class CliOutput:
    returncode: int | None
    stdout: str
    stderr: str


class ReplWorker:
    """One persistent CLI process in REPL mode. Not re-entrant: one command at a time."""

    def __init__(
        self,
        cli: Path,
        gate: SpawnGate,
        name: str = "repl",
        startup_timeout: float = 60.0,
        lock_retries: int = 3,
    ):
        self.cli = cli
        self.gate = gate
        self.name = name
        self.startup_timeout = startup_timeout
        self.lock_retries = lock_retries
        self._proc: asyncio.subprocess.Process | None = None
        self._out = bytearray()
        self._err = bytearray()
        self._out_event = asyncio.Event()
        self._readers: list[asyncio.Task] = []
        self._eof = False
        self.busy = False

    @property
    def alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None and not self._eof

    async def start(self) -> None:
        for attempt in range(self.lock_retries + 1):
            try:
                await self._start_once()
                return
            except LockBusy:
                if attempt == self.lock_retries:
                    raise
                log.info("%s: CLI cache busy at startup, retrying", self.name)
                await asyncio.sleep(1.0 + attempt)

    async def _start_once(self) -> None:
        await self.kill()
        await self.gate.wait_turn()
        self._out.clear()
        self._err.clear()
        self._eof = False
        self._proc = await asyncio.create_subprocess_exec(
            str(self.cli),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        self._readers = [
            asyncio.create_task(self._pump(self._proc.stdout, self._out, True)),
            asyncio.create_task(self._pump(self._proc.stderr, self._err, False)),
        ]
        await self._read_until_prompt(self.startup_timeout)
        self._out.clear()
        self._err.clear()
        log.debug("%s: started (pid %s)", self.name, self._proc.pid)

    async def _pump(self, stream: asyncio.StreamReader, buf: bytearray, is_stdout: bool):
        while True:
            chunk = await stream.read(65536)
            if not chunk:
                if is_stdout:
                    self._eof = True
                    self._out_event.set()
                return
            buf.extend(chunk)
            if is_stdout:
                self._out_event.set()

    async def _read_until_prompt(self, timeout: float) -> tuple[str, str]:
        deadline = time.monotonic() + timeout
        while True:
            if self._out.endswith(PROMPT):
                out = bytes(self._out[: -len(PROMPT)])
                # stderr travels on a separate pipe; give it a moment to catch up.
                await asyncio.sleep(0.02)
                return out.decode("utf-8", "replace"), bytes(self._err).decode("utf-8", "replace")
            if self._eof:
                # Process died (fatal error). Wait for stderr to drain, then classify.
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(asyncio.gather(*self._readers), 2)
                rc = self._proc.returncode if self._proc else None
                if self._proc and rc is None:
                    with contextlib.suppress(Exception):
                        rc = await asyncio.wait_for(self._proc.wait(), 2)
                out = bytes(self._out).decode("utf-8", "replace")
                err = bytes(self._err).decode("utf-8", "replace")
                error = classify(rc, out, err)
                if error.kind == "error":
                    error = CliCrash(detail=error.detail)
                raise error
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                await self.kill()
                raise CliTimeout()
            self._out_event.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._out_event.wait(), min(remaining, 1.0))

    async def run(self, args: Sequence[str], timeout: float = 60.0) -> CliOutput:
        """Run one command. Raises a DriveError if the process dies; ordinary command
        errors are returned (``returncode`` 1 with stderr) for the caller to classify."""
        if not self.alive:
            await self.start()
        assert self._proc and self._proc.stdin
        self._out.clear()
        self._err.clear()
        line = " ".join(quote_arg(a) for a in args) + "\n"
        try:
            self._proc.stdin.write(line.encode())
            await self._proc.stdin.drain()
            out, err = await self._read_until_prompt(timeout)
        except asyncio.CancelledError:
            # A REPL command can't be interrupted; restart the worker instead.
            await self.kill()
            raise
        except (BrokenPipeError, ConnectionResetError) as e:
            await self.kill()
            raise CliCrash(detail=str(e)) from e
        return CliOutput(0 if not err.strip() else 1, out, err)

    async def kill(self) -> None:
        proc, self._proc = self._proc, None
        for t in self._readers:
            t.cancel()
        self._readers = []
        if proc and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), 5)

    async def close(self) -> None:
        if self.alive and self._proc and self._proc.stdin:
            with contextlib.suppress(Exception):
                self._proc.stdin.write(b"exit\n")
                await self._proc.stdin.drain()
                await asyncio.wait_for(self._proc.wait(), 3)
        await self.kill()


async def run_oneshot(
    cli: Path,
    args: Sequence[str],
    gate: SpawnGate,
    *,
    use_pty: bool = False,
    on_output: Callable[[bytes], None] | None = None,
    timeout: float | None = None,
    lock_retries: int = 3,
) -> CliOutput:
    """Run a single CLI command in its own process.

    With ``use_pty`` the CLI's stdout is a pseudo-terminal (so it prints progress) and
    ``on_output`` receives raw chunks as they arrive. stdin is always closed so the CLI
    can never block on a prompt. Retries automatically on the startup lock crash.
    Cancelling the calling task terminates the process.
    """
    for attempt in range(lock_retries + 1):
        out = await _oneshot_once(cli, args, gate, use_pty, on_output, timeout)
        if (
            out.returncode != 0
            and "database is locked" in (out.stdout + out.stderr)
            and attempt < lock_retries
        ):
            log.info("CLI cache busy at startup, retrying %s", args[:2])
            await asyncio.sleep(1.0 + attempt)
            continue
        return out
    return out  # pragma: no cover


async def _oneshot_once(cli, args, gate, use_pty, on_output, timeout) -> CliOutput:
    await gate.wait_turn()
    loop = asyncio.get_running_loop()
    master = slave = None
    if use_pty:
        master, slave = pty.openpty()
        # Wide terminal so long names aren't wrapped; no echo.
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 500, 0, 0))
        attrs = termios.tcgetattr(slave)
        attrs[3] &= ~termios.ECHO
        termios.tcsetattr(slave, termios.TCSANOW, attrs)
    proc = await asyncio.create_subprocess_exec(
        str(cli),
        *args,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=slave if use_pty else asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    out_buf = bytearray()
    done_reading = asyncio.Event()

    if use_pty:
        os.close(slave)
        os.set_blocking(master, False)

        def on_readable():
            try:
                chunk = os.read(master, 65536)
            except BlockingIOError:
                return
            except OSError:  # EIO once the child closes the terminal
                chunk = b""
            if not chunk:
                loop.remove_reader(master)
                done_reading.set()
                return
            out_buf.extend(chunk)
            if on_output:
                on_output(chunk)

        loop.add_reader(master, on_readable)

        async def read_stdout():
            await done_reading.wait()
    else:

        async def read_stdout():
            while chunk := await proc.stdout.read(65536):
                out_buf.extend(chunk)
                if on_output:
                    on_output(chunk)

    async def collect():
        stderr_task = asyncio.create_task(proc.stderr.read())
        await read_stdout()
        err = await stderr_task
        rc = await proc.wait()
        return rc, err

    try:
        rc, err = await asyncio.wait_for(collect(), timeout)
    except (asyncio.CancelledError, TimeoutError) as e:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, 15)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), 5)
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, 9)
        if isinstance(e, TimeoutError):
            raise CliTimeout() from e
        raise
    finally:
        if master is not None:
            with contextlib.suppress(Exception):
                loop.remove_reader(master)
            os.close(master)
    return CliOutput(rc, out_buf.decode("utf-8", "replace"), err.decode("utf-8", "replace"))
