"""Overlapping writes from other devices: edit saves and the mirror's rolling sweep."""

import asyncio
import os
import time
from pathlib import Path

import pytest

from protondrive_client.core.cache import MetadataCache
from protondrive_client.core.config import Config
from protondrive_client.core.fake_backend import FakeBackend
from protondrive_client.mirror.engine import MirrorEngine
from protondrive_client.mirror.state import MirrorState
from protondrive_client.service import edits as ED
from protondrive_client.service.daemon import DriveService


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _chmod_cleanup(tmp_path):
    yield
    for r, ds, fs in os.walk(tmp_path):
        os.chmod(r, 0o755)
        for x in ds + fs:
            os.chmod(Path(r) / x, 0o755)


def uid_of(fb, name):
    return next(u for u, e in fb.entries.items() if e.name == name)


# ------------------------------------------------------------------ edit saves


def test_save_replaced_by_another_device_moments_later(tmp_path):
    """Our upload lands, then another device's lands before we verify: ours is kept as a
    conflicted copy and the user is told."""

    async def main():
        fb = FakeBackend()
        f = fb.add(None, "plan.odt", content=b"base")
        em = ED.EditManager(fb, tmp_path / "edit")
        notices = []
        em.on_notice.append(lambda t, b: notices.append((t, b)))
        path = Path(await em.open(f"/my-files/{f}"))
        real_upload = fb.upload

        async def upload_then_other_device(*a, **k):
            result = await real_upload(*a, **k)
            if k.get("file_strategy") == "create-new-revision":
                e = fb.entries[f]
                e.content, e.revision, e.mtime = b"theirs, later", e.revision + 1, time.time() + 5
            return result

        fb.upload = upload_then_other_device
        path.write_bytes(b"mine")
        assert await em.upload(em.records[f]) == "superseded"
        assert fb.entries[f].content == b"theirs, later"  # theirs stays current
        copy = [e for e in fb.entries.values() if "conflicted copy" in e.name]
        assert len(copy) == 1 and copy[0].content == b"mine"
        assert copy[0].uid in em.records and f not in em.records  # follows the copy
        ((title, body),) = notices
        assert title.startswith("Your copy of “plan.odt” was saved as “plan (conflicted copy")
        assert "Another device" in body

    run(main())


def test_unchanged_content_save_is_not_a_false_alarm(tmp_path):
    """Saving without changes: the CLI skips identical content, which still counts as ours."""

    async def main():
        fb = FakeBackend()
        f = fb.add(None, "a.txt", content=b"same")
        em = ED.EditManager(fb, tmp_path / "edit")
        path = Path(await em.open(f"/my-files/{f}"))
        os.utime(path, (time.time() + 60, time.time() + 60))  # "saved", content unchanged
        assert await em.upload(em.records[f]) == "uploaded"
        assert not [e for e in fb.entries.values() if "conflicted" in e.name]

    run(main())


def test_revision_check_is_the_last_step_before_upload(tmp_path):
    async def main():
        fb = FakeBackend()
        f = fb.add(None, "a.txt", content=b"v1")
        em = ED.EditManager(fb, tmp_path / "edit")
        path = Path(await em.open(f"/my-files/{f}"))
        path.write_bytes(b"v2")
        fb.calls.clear()
        assert await em.upload(em.records[f]) == "uploaded"
        ops = [c[0] for c in fb.calls]
        i = ops.index("upload")
        assert ops[i - 1] == "info"  # checked immediately before uploading
        assert ops[i + 1] == "info"  # and verified immediately after

    run(main())


def test_conflict_notice_names_original_and_copy(tmp_path):
    async def main():
        fb = FakeBackend()
        f = fb.add(None, "notes.md", content=b"base")
        em = ED.EditManager(fb, tmp_path / "edit")
        notices = []
        em.on_notice.append(lambda t, b: notices.append(t))
        path = Path(await em.open(f"/my-files/{f}"))
        fb.entries[f].content, fb.entries[f].revision = b"other", 2
        path.write_bytes(b"mine")
        assert await em.upload(em.records[f]) == "conflict"
        assert notices[0].startswith("Your copy of “notes.md” was saved as “notes (conflicted")

    run(main())


# ------------------------------------------------------------------ mirror: shallow walks


def tree():
    fb = FakeBackend()
    a = fb.add(None, "A", folder=True)
    b = fb.add(a, "B", folder=True)
    fb.add(a, "a.txt", content=b"X")
    fb.add(b, "b.txt", content=b"Y")
    return fb, a, b


def test_shallow_walk_catches_same_size_edit_without_touching_subfolders(tmp_path):
    async def main():
        fb, a, b = tree()
        eng = MirrorEngine(fb, MirrorState(tmp_path / "m.sqlite"), tmp_path / "mirror")
        await eng.walk("/my-files")
        root = tmp_path / "mirror" / "My files"
        f = uid_of(fb, "a.txt")
        fb.entries[f].content, fb.entries[f].revision = b"Z", 2  # same size
        assert await eng.quick_changed("/my-files") is False  # totals can't see it
        fb.calls.clear()
        r = await eng.walk("/my-files", a, recursive=False)
        assert (root / "A" / "a.txt").read_bytes() == b"Z" and r.downloaded == 1
        assert [c[1] for c in fb.calls if c[0] == "list"] == [(f"/my-files/{a}",)]
        assert (root / "A" / "B" / "b.txt").read_bytes() == b"Y"  # unlisted, untouched
        assert eng.state.get(uid_of(fb, "b.txt")) is not None

    run(main())


def test_shallow_walk_new_subfolder_and_deleted_subfolder(tmp_path):
    async def main():
        fb, a, b = tree()
        eng = MirrorEngine(fb, MirrorState(tmp_path / "m.sqlite"), tmp_path / "mirror")
        await eng.walk("/my-files")
        root = tmp_path / "mirror" / "My files"
        c = fb.add(a, "C", folder=True)
        fb.add(c, "c.txt", content=b"new")
        fb._purge(b)
        await eng.walk("/my-files", a, recursive=False)
        assert (root / "A" / "C" / "c.txt").read_bytes() == b"new"  # new: fetched fully
        assert not (root / "A" / "B").exists()
        assert eng.state.get(uid_of(fb, "c.txt")) is not None
        assert not [e for e in eng.state.entries().values() if "/B" in e.rel_path]

    run(main())


def test_shallow_walk_renamed_subfolder_rewrites_descendant_paths(tmp_path):
    async def main():
        fb, a, b = tree()
        eng = MirrorEngine(fb, MirrorState(tmp_path / "m.sqlite"), tmp_path / "mirror")
        await eng.walk("/my-files")
        root = tmp_path / "mirror" / "My files"
        fb.entries[b].name = "B renamed"
        await eng.walk("/my-files", a, recursive=False)
        assert (root / "A" / "B renamed" / "b.txt").read_bytes() == b"Y"
        bt = eng.state.get(uid_of(fb, "b.txt"))
        assert bt.rel_path == "My files/A/B renamed/b.txt"
        fb.calls.clear()
        r = await eng.walk("/my-files")  # a full walk finds nothing left to fix
        assert r.downloaded == r.moved == r.removed == 0

    run(main())


# ------------------------------------------------------------------ mirror: rolling sweep


def test_rolling_sweep_catches_same_size_edits_between_full_checks(tmp_path):
    async def main():
        fb = FakeBackend()
        folders = [fb.add(None, f"F{i}", folder=True) for i in range(5)]
        for i, d in enumerate(folders):
            fb.add(d, f"f{i}.txt", content=b"0")
        svc = DriveService(
            fb,
            MetadataCache(":memory:"),
            Config(mirror_dir=str(tmp_path / "mirror"), sweep_folders=2),
            mirror_state=MirrorState(tmp_path / "m.sqlite"),
            edit_dir=tmp_path / "edit",
            config_path=tmp_path / "c.toml",
        )
        await svc.start()
        svc.set_config({"mirror_folders": ["/my-files"]})
        await settle(svc)
        last = uid_of(fb, "f4.txt")
        fb.entries[last].content, fb.entries[last].revision = b"1", 2  # same size
        local = tmp_path / "mirror" / "My files" / "F4" / "f4.txt"
        now = time.time()
        ticks = 0
        while local.read_bytes() != b"1" and ticks < 4:  # 6 folders, 2 per check: <= 3
            ticks += 1
            svc.mirror._tick(now=now + ticks * 6 * 60)
            await settle(svc)
        assert local.read_bytes() == b"1" and ticks <= 3
        await svc.stop()

    run(main())


async def settle(svc):
    for _ in range(500):
        if not svc.queue.active():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("jobs did not finish")
