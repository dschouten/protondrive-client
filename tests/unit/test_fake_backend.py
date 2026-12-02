import asyncio

import pytest

from protondrive_client.core.errors import AlreadyExists, NotFound
from protondrive_client.core.fake_backend import FakeBackend


def run(coro):
    return asyncio.run(coro)


def test_name_and_uid_paths_and_trash(tmp_path):
    async def main():
        fb = FakeBackend()
        docs = fb.add(None, "Docs", folder=True)
        fb.add(docs, "a.txt", content=b"abc")
        by_name = await fb.list("/my-files/Docs")
        by_uid = await fb.list(f"/my-files/{docs}")
        assert [n.name for n in by_name] == [n.name for n in by_uid] == ["a.txt"]
        f = by_uid[0]
        await fb.trash([f.location])
        assert await fb.list(f"/my-files/{docs}") == []
        trashed = await fb.list("/trash")
        assert trashed[0].location == "/trash/a.txt" and trashed[0].trash_time
        await fb.restore([trashed[0].location])
        assert len(await fb.list("/my-files/Docs")) == 1
        with pytest.raises(AlreadyExists):
            await fb.mkdir("/my-files", "Docs")
        with pytest.raises(NotFound):
            await fb.list("/my-files/Nope")
        size = await fb.size("/my-files")
        assert (size.size, size.descendants) == (3, 2)

    run(main())


def test_upload_download_revision(tmp_path):
    async def main():
        fb = FakeBackend()
        src = tmp_path / "up"
        src.mkdir()
        (src / "f.txt").write_text("v1")
        r = await fb.upload([src / "f.txt"], "/my-files")
        assert r.transferred_items == 1
        r = await fb.upload([src / "f.txt"], "/my-files", file_strategy="create-new-revision")
        assert r.skipped_items == 1  # identical content
        (src / "f.txt").write_text("v2")
        await fb.upload([src / "f.txt"], "/my-files", file_strategy="create-new-revision")
        [node] = await fb.list("/my-files")
        assert node.revision_uid.endswith("~r2")
        out = tmp_path / "down"
        out.mkdir()
        await fb.download([node.location], out)
        assert (out / "f.txt").read_text() == "v2"

    run(main())
