"""Runner and CLI backend tests against tests/fixtures/fake_cli.py (no network)."""

import asyncio
import os
from pathlib import Path

import pytest

from protondrive_client.core import errors as E
from protondrive_client.core.cli_backend import ProtonCliBackend
from protondrive_client.core.runner import ReplWorker, SpawnGate, quote_arg, run_oneshot

FAKE_CLI = Path(__file__).resolve().parents[1] / "fixtures" / "fake_cli.py"


@pytest.fixture(autouse=True)
def _executable():
    FAKE_CLI.chmod(0o755)


def run(coro):
    return asyncio.run(coro)


def backend(**kw):
    return ProtonCliBackend(FAKE_CLI, spawn_interval=0.05, **kw)


def test_quote_arg():
    assert quote_arg("plain") == "'plain'"
    assert quote_arg("it's") == "'it'\"'\"'s'"
    assert quote_arg("/my-files/a\\/b") == "'/my-files/a\\/b'"
    with pytest.raises(ValueError):
        quote_arg("two\nlines")


def test_spawn_gate_spaces_starts():
    async def main():
        gate = SpawnGate(0.1)
        loop = asyncio.get_running_loop()
        times = []

        async def one():
            await gate.wait_turn()
            times.append(loop.time())

        await asyncio.gather(*(one() for _ in range(3)))
        return times

    t = run(main())
    assert t[1] - t[0] >= 0.09 and t[2] - t[1] >= 0.09


def test_repl_worker_runs_many_commands_in_one_process():
    async def main():
        w = ReplWorker(FAKE_CLI, SpawnGate(0))
        a = await w.run(["filesystem", "list", "/my-files", "--json"])
        pid = w._proc.pid
        b = await w.run(["filesystem", "list", "/my-files/missing", "--json"])
        same = w._proc.pid == pid
        await w.close()
        return a, b, same

    a, b, same = run(main())
    assert a.returncode == 0 and '"Docs"' in a.stdout
    assert b.returncode == 1 and "Node not found" in b.stderr
    assert same


def test_repl_worker_reports_crash_and_restarts():
    async def main():
        w = ReplWorker(FAKE_CLI, SpawnGate(0))
        with pytest.raises(E.NetworkError):
            await w.run(["filesystem", "crash"])
        assert not w.alive
        out = await w.run(["filesystem", "list", "/my-files", "--json"])  # auto-restart
        await w.close()
        return out

    assert run(main()).returncode == 0


def test_repl_worker_retries_startup_lock(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_CLI_LOCK_FAILS", "2")
    monkeypatch.setenv("FAKE_CLI_STATE", str(tmp_path / "n"))

    async def main():
        w = ReplWorker(FAKE_CLI, SpawnGate(0))
        out = await w.run(["filesystem", "list", "/my-files", "--json"])
        await w.close()
        return out

    assert run(main()).returncode == 0
    assert (tmp_path / "n").read_text() == "3"


def test_oneshot_pty_progress():
    chunks = []

    async def main():
        return await run_oneshot(
            FAKE_CLI,
            ["filesystem", "upload", "x", "/my-files", "--json"],
            SpawnGate(0),
            use_pty=True,
            on_output=chunks.append,
        )

    out = run(main())
    assert out.returncode == 0
    assert any(b"55.50%" in c for c in chunks)
    assert '"transferredItems": 1' in out.stdout


def test_oneshot_cancel_kills_process():
    async def main():
        task = asyncio.create_task(run_oneshot(FAKE_CLI, ["slow", "30"], SpawnGate(0)))
        await asyncio.sleep(0.5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(main())  # returns promptly instead of waiting 30 s


# ------------------------------------------------------------------ backend


def test_backend_list_sets_uid_locations():
    async def main():
        b = backend()
        nodes = await b.list("/my-files")
        await b.close()
        return nodes

    nodes = run(main())
    assert [n.name for n in nodes] == ["Docs", "Notes.txt"]
    assert nodes[0].location == "/my-files/" + "F" * 22 + "~" + "F" * 22
    assert nodes[0].is_folder and nodes[1].size == 5


def test_backend_errors_are_typed(monkeypatch):
    async def main():
        b = backend()
        try:
            with pytest.raises(E.NotFound):
                await b.list("/my-files/missing")
            with pytest.raises(E.DriveError) as ei:
                await b.delete(["/my-files/x"])  # batch result with ok: false
            assert ei.value.kind == "not-found"
        finally:
            await b.close()

    run(main())


def test_backend_signed_out(monkeypatch):
    monkeypatch.setenv("FAKE_CLI_SIGNED_OUT", "1")

    async def main():
        b = backend()
        try:
            with pytest.raises(E.AuthRequired):
                await b.check_session()
        finally:
            await b.close()

    run(main())


def test_backend_transfer_progress_and_summary():
    states = []

    async def main():
        b = backend()
        r = await b.upload(["x"], "/my-files", on_progress=states.append)
        await b.close()
        return r

    r = run(main())
    assert r.transferred_items == 1 and r.transferred_bytes == 1048576
    assert states and abs(states[-1].fraction - 0.99) < 1e-6


def test_backend_transfer_failure_is_classified():
    async def main():
        b = backend()
        try:
            with pytest.raises(E.QuotaExceeded):
                await b.upload(["fail-me"], "/my-files")
        finally:
            await b.close()

    run(main())


def test_backend_login_reports_url():
    urls = []

    async def main():
        b = backend()
        await b.login(urls.append)
        await b.close()

    run(main())
    assert urls == ["https://example.invalid/login"]


def test_backend_concurrent_commands_use_separate_workers():
    async def main():
        b = backend(repl_workers=2)
        res = await asyncio.gather(*(b.list("/my-files") for _ in range(6)))
        pids = {w._proc.pid for w in b._workers if w._proc}
        await b.close()
        return res, pids

    res, pids = run(main())
    assert all(len(r) == 2 for r in res)
    assert len(pids) == 2


def test_env_cli_override(monkeypatch):
    from protondrive_client.core.runner import find_cli

    monkeypatch.setenv("PDC_CLI", str(FAKE_CLI))
    assert find_cli() == FAKE_CLI
    assert os.access(find_cli(), os.X_OK)


def test_warm_up_starts_idle_workers_ahead_of_use():
    async def main():
        b = backend(repl_workers=2)
        assert not any(w.alive for w in b._workers)
        await b.warm_up()
        alive = [w.alive for w in b._workers]
        pids = {w._proc.pid for w in b._workers}
        await b.list("/my-files")  # served by an already-running worker: no new process
        same = {w._proc.pid for w in b._workers} == pids
        idle = b._idle.qsize()
        await b.close()
        return alive, same, idle

    alive, same, idle = run(main())
    assert alive == [True, True] and same and idle == 2
