"""Integration tests against a real Proton Drive account (opt-in: PDC_INTEGRATION=1).

Everything happens inside a uniquely named folder in My files that is permanently
deleted afterwards. Requires a signed-in CLI (``vendor/proton-drive auth login``).
"""

import asyncio
import time

import pytest

from protondrive_client.core import errors as E
from protondrive_client.core import paths as P
from protondrive_client.core.cli_backend import ProtonCliBackend
from protondrive_client.core.jobs import JobQueue, Priority

pytestmark = pytest.mark.integration


def run(coro):
    return asyncio.run(coro)


async def _cleanup(b: ProtonCliBackend, name: str) -> None:
    for n in await b.list("/my-files"):
        if n.name == name:
            await b.trash([n.location])
    for n in await b.list("/trash"):
        if n.name == name:
            await b.delete([n.location])


def test_full_cycle(tmp_path):
    name = f"protondrive-client-it-{int(time.time())}"
    up = tmp_path / "up"
    up.mkdir()
    (up / "hello.txt").write_text("v1")
    (up / "big.bin").write_bytes(b"\0" * 6_000_000)
    down = tmp_path / "down"
    down.mkdir()
    progress = []

    async def main():
        b = ProtonCliBackend()
        try:
            folder = await b.mkdir("/my-files", name)
            assert folder.is_folder and folder.location == f"/my-files/{folder.uid}"
            with pytest.raises(E.AlreadyExists):
                await b.mkdir("/my-files", name)

            r = await b.upload(
                [up / "hello.txt", up / "big.bin"],
                folder.location,
                on_progress=progress.append,
                total_bytes=6_000_002,
            )
            assert r.transferred_items == 2 and r.failed_items == 0
            files = {n.name: n for n in await b.list(folder.location)}
            assert set(files) == {"hello.txt", "big.bin"}
            rev1 = files["hello.txt"].revision_uid

            (up / "hello.txt").write_text("v2")
            await b.upload([up / "hello.txt"], folder.location, file_strategy="create-new-revision")
            hello = await b.info(files["hello.txt"].location)
            assert hello.revision_uid != rev1 and hello.uid == files["hello.txt"].uid

            await b.download([hello.location], down, file_strategy="remove")
            assert (down / "hello.txt").read_text() == "v2"

            renamed = await b.rename(hello.location, "renamed / slash.txt")
            assert renamed.name == "renamed / slash.txt"
            sub = await b.mkdir(folder.location, "sub")
            await b.move([renamed.location], sub.location)
            assert [n.name for n in await b.list(sub.location)] == ["renamed / slash.txt"]

            size = await b.size(folder.location)
            assert size.descendants == 3

            await b.trash([files["big.bin"].location])
            trashed = [n for n in await b.list("/trash") if n.uid == files["big.bin"].uid]
            assert trashed and trashed[0].location.startswith("/trash/")
            await b.restore([trashed[0].location])
            assert "big.bin" in {n.name for n in await b.list(folder.location)}

            with pytest.raises(E.NotFound):
                await b.list(P.child_path(folder.location, "does-not-exist"))
        finally:
            await _cleanup(b, name)
            await b.close()

    run(main())
    fractions = [s.fraction for s in progress if s.fraction is not None]
    assert fractions, "no progress reported during upload"


def test_queued_calls_do_not_crash_on_lock():
    async def main():
        b = ProtonCliBackend(repl_workers=2)
        q = JobQueue()
        try:
            jobs = [
                q.submit("list", lambda j: b.list("/my-files"), priority=Priority.BROWSE)
                for _ in range(10)
            ]
            results = await asyncio.gather(*(j.wait() for j in jobs))
            return [len(r) for r in results]
        finally:
            await b.close()

    counts = run(main())
    assert len(counts) == 10 and len(set(counts)) == 1


def test_unusual_names():
    """Names that look like options or contain quotes/odd whitespace reach Drive intact."""
    name = f"protondrive-client-names-it-{int(time.time())}"
    odd = ["--help", "-x weird", 'a\'b "c"', "  spaces  ", "emoji 📁"]

    async def main():
        b = ProtonCliBackend()
        try:
            folder = await b.mkdir("/my-files", name)
            for n in odd:
                assert (await b.mkdir(folder.location, n)).name == n
            listed = {n.name: n for n in await b.list(folder.location)}
            assert set(listed) == set(odd)
            renamed = await b.rename(listed["--help"].location, "-renamed")
            assert renamed.name == "-renamed"
        finally:
            await _cleanup(b, name)
            await b.close()

    run(main())
