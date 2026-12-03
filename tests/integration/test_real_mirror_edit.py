"""Mirror engine and edit round-trip against a real account (opt-in: PDC_INTEGRATION=1).

Works in a uniquely named Drive folder (permanently deleted afterwards) and mirrors into
pytest's temporary directory; the user's real mirror and settings are not involved.
"""

import asyncio
import os
import stat
import time
from pathlib import Path

import pytest

from protondrive_client.core.cli_backend import ProtonCliBackend
from protondrive_client.mirror.engine import MirrorEngine
from protondrive_client.mirror.state import MirrorState
from protondrive_client.service.edits import EditManager

pytestmark = pytest.mark.integration


def run(coro):
    return asyncio.run(coro)


async def _cleanup(b, name):
    for n in await b.list("/my-files"):
        if n.name == name:
            await b.trash([n.location])
    for n in await b.list("/trash"):
        if n.name == name:
            await b.delete([n.location])


@pytest.fixture
def writable_tmp(tmp_path):
    yield tmp_path
    for r, ds, fs in os.walk(tmp_path):
        os.chmod(r, 0o755)
        for x in ds + fs:
            os.chmod(Path(r) / x, 0o755)


def test_mirror_against_real_drive(writable_tmp):
    tmp = writable_tmp
    name = f"protondrive-client-mirror-it-{int(time.time())}"
    up = tmp / "up"
    up.mkdir()
    (up / "one.txt").write_text("one")
    (up / "two.txt").write_text("two")
    os.utime(up / "one.txt", (1_700_000_000, 1_700_000_000))

    async def main():
        b = ProtonCliBackend()
        try:
            folder = await b.mkdir("/my-files", name)
            sub = await b.mkdir(folder.location, "sub")
            await b.upload([up / "one.txt"], folder.location)
            await b.upload([up / "two.txt"], sub.location)
            eng = MirrorEngine(b, MirrorState(tmp / "m.sqlite"), tmp / "mirror")
            r = await eng.walk(folder.location)
            local = tmp / "mirror" / name
            assert r.downloaded == 2 and not r.failed
            assert (local / "one.txt").read_text() == "one"
            assert (local / "sub" / "two.txt").read_text() == "two"
            # Original modification time comes from Drive's metadata
            assert abs((local / "one.txt").stat().st_mtime - 1_700_000_000) < 1
            assert stat.S_IMODE((local / "one.txt").stat().st_mode) == 0o444

            # Rename on Drive -> local rename, no download
            one = next(n for n in await b.list(folder.location) if n.name == "one.txt")
            await b.rename(one.location, "uno.txt")
            r = await eng.walk(folder.location)
            assert r.downloaded == 0 and r.moved == 1
            assert (local / "uno.txt").read_text() == "one"
            assert await eng.quick_changed(folder.location) is False
        finally:
            await _cleanup(b, name)
            await b.close()

    run(main())


def test_edit_round_trip_against_real_drive(tmp_path):
    name = f"protondrive-client-edit-it-{int(time.time())}"
    up = tmp_path / "up"
    up.mkdir()
    (up / "doc.txt").write_text("v1")

    async def main():
        b = ProtonCliBackend()
        try:
            folder = await b.mkdir("/my-files", name)
            await b.upload([up / "doc.txt"], folder.location)
            doc = (await b.list(folder.location))[0]
            em = EditManager(b, tmp_path / "edit")
            path = Path(await em.open(doc.location))
            assert path.read_text() == "v1"
            path.write_text("v2 from editor")
            assert await em.upload(em.records[doc.uid]) == "uploaded"
            after = await b.info(doc.location)
            assert after.revision_uid != doc.revision_uid and after.uid == doc.uid

            # Saving again without changing the content is not mistaken for a conflict
            os.utime(path, (time.time() + 60, time.time() + 60))
            assert await em.upload(em.records[doc.uid]) == "uploaded"

            # Change on Drive meanwhile -> conflicted copy
            (up / "doc.txt").write_text("v3 from elsewhere")
            await b.upload([up / "doc.txt"], folder.location, file_strategy="create-new-revision")
            path.write_text("v4 from editor")
            assert await em.upload(em.records[doc.uid]) == "conflict"
            names = sorted(n.name for n in await b.list(folder.location))
            assert names[0].startswith("doc (conflicted copy ")
            assert "doc.txt" in names and len(names) == 2
        finally:
            await _cleanup(b, name)
            await b.close()

    run(main())


def test_save_superseded_by_another_device_against_real_drive(tmp_path):
    """Another device's upload lands right after ours: detected and kept as conflicted copy."""
    name = f"protondrive-client-race-it-{int(time.time())}"
    up = tmp_path / "up"
    up.mkdir()
    (up / "race.txt").write_text("v1")
    other = tmp_path / "other"
    other.mkdir()

    async def main():
        b = ProtonCliBackend()
        try:
            folder = await b.mkdir("/my-files", name)
            await b.upload([up / "race.txt"], folder.location)
            doc = (await b.list(folder.location))[0]
            em = EditManager(b, tmp_path / "edit")
            path = Path(await em.open(doc.location))
            real_upload = b.upload

            async def upload_then_other_device(*a, **k):
                result = await real_upload(*a, **k)
                if k.get("file_strategy") == "create-new-revision" and "race.txt" in str(a[0]):
                    (other / "race.txt").write_text("from the other device, longer")
                    await real_upload(
                        [other / "race.txt"], folder.location, file_strategy="create-new-revision"
                    )
                return result

            b.upload = upload_then_other_device
            path.write_text("mine")
            assert await em.upload(em.records[doc.uid]) == "superseded"
            names = sorted(n.name for n in await b.list(folder.location))
            assert "race.txt" in names and any("conflicted copy" in n for n in names)
        finally:
            b.upload = real_upload
            await _cleanup(b, name)
            await b.close()

    run(main())
