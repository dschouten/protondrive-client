import asyncio
import os
import time
from pathlib import Path

import pytest

from protondrive_client.core.cache import MetadataCache
from protondrive_client.core.config import Config, load_config
from protondrive_client.core.fake_backend import FakeBackend
from protondrive_client.mirror.state import MirrorState
from protondrive_client.service import edits as ED
from protondrive_client.service import mirror_ctl as MC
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


# ------------------------------------------------------------------ edit round-trip


def test_open_save_upload_new_revision(tmp_path):
    async def main():
        fb = FakeBackend()
        docs = fb.add(None, "Docs", folder=True)
        f = fb.add(docs, "notes.txt", content=b"v1")
        em = ED.EditManager(fb, tmp_path / "edit")
        path = Path(await em.open(f"/my-files/{f}"))
        assert path.read_bytes() == b"v1" and path.name == "notes.txt"
        assert oct(os.stat(tmp_path / "edit").st_mode & 0o777) == "0o700"
        # Reopening without changes reuses the copy (no second download)
        n = len([c for c in fb.calls if c[0] == "download"])
        assert await em.open(f"/my-files/{f}") == str(path)
        assert len([c for c in fb.calls if c[0] == "download"]) == n

        path.write_bytes(b"v2 edited")
        now = time.time()
        assert em.poll(now) == []  # just changed: wait for it to settle
        ready = em.poll(now + ED.SETTLE_SECONDS + 1)
        assert len(ready) == 1
        assert await em.upload(ready[0]) == "uploaded"
        assert fb.entries[f].content == b"v2 edited" and fb.entries[f].revision == 2
        assert em.records[f].base_revision.endswith("~r2")
        assert em.poll(now + 100) == []  # in sync now

    run(main())


def test_conflict_creates_conflicted_copy_and_follows_it(tmp_path):
    async def main():
        fb = FakeBackend()
        f = fb.add(None, "plan.odt", content=b"base")
        em = ED.EditManager(fb, tmp_path / "edit")
        notices = []
        em.on_notice.append(lambda t, b: notices.append(t))
        path = Path(await em.open(f"/my-files/{f}"))
        # Someone else changes the file on Drive meanwhile
        fb.entries[f].content, fb.entries[f].revision = b"theirs", 2
        path.write_bytes(b"mine")
        rec = em.records[f]
        assert await em.upload(rec) == "conflict"
        assert fb.entries[f].content == b"theirs"  # their version untouched
        copy = [e for e in fb.entries.values() if "conflicted copy" in e.name]
        assert len(copy) == 1 and copy[0].content == b"mine"
        assert copy[0].name.startswith("plan (conflicted copy ") and copy[0].name.endswith(".odt")
        assert notices and f not in em.records and copy[0].uid in em.records
        # Further saves go to the conflicted copy as new revisions
        path.write_bytes(b"mine v2")
        assert await em.upload(em.records[copy[0].uid]) == "uploaded"
        assert copy[0].content == b"mine v2"

    run(main())


def test_state_persists_and_cleanup(tmp_path):
    async def main():
        fb = FakeBackend()
        f = fb.add(None, "a.txt", content=b"x")
        em = ED.EditManager(fb, tmp_path / "edit")
        await em.open(f"/my-files/{f}")
        em2 = ED.EditManager(fb, tmp_path / "edit")
        assert f in em2.records
        assert em2.cleanup(time.time() + 8 * 86400) == 1
        assert not (tmp_path / "edit" / f).exists()

    run(main())


def test_conflicted_name():
    t = time.mktime((2026, 12, 1, 15, 30, 0, 0, 0, -1))
    assert ED.conflicted_name("a.txt", t) == "a (conflicted copy 2026-12-01 1530).txt"
    assert ED.conflicted_name("Makefile", t) == "Makefile (conflicted copy 2026-12-01 1530)"


# ------------------------------------------------------------------ service wiring


async def make_service(tmp_path, fb):
    cfg = Config(mirror_dir=str(tmp_path / "ProtonDrive"))
    svc = DriveService(
        fb,
        MetadataCache(":memory:"),
        cfg,
        mirror_state=MirrorState(tmp_path / "m.sqlite"),
        edit_dir=tmp_path / "edit",
        config_path=tmp_path / "config.toml",
    )
    await svc.start()
    return svc


async def settle(svc, extra=0.0):
    await asyncio.sleep(extra)
    for _ in range(300):
        if not svc.queue.active():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("jobs did not finish")


def test_settings_add_and_remove_mirror_root(tmp_path, monkeypatch):
    async def main():
        fb = FakeBackend()
        docs = fb.add(None, "Docs", folder=True)
        fb.add(docs, "a.txt", content=b"A")
        svc = await make_service(tmp_path, fb)
        changes = []
        svc.mirror.on_status.append(lambda s: changes.append(s["state"]))
        cfg = svc.set_config({"mirror_folders": [f"/my-files/{docs}"]})
        assert cfg["mirror_folders"] == [f"/my-files/{docs}"]
        await settle(svc)
        assert (tmp_path / "ProtonDrive" / "Docs" / "a.txt").read_bytes() == b"A"
        assert load_config(tmp_path / "config.toml").mirror_folders == [f"/my-files/{docs}"]
        bm = Path(os.environ["XDG_CONFIG_HOME"]) / "gtk-3.0" / "bookmarks"
        assert (tmp_path / "ProtonDrive").resolve().as_uri() in bm.read_text()
        assert svc.mirror.status["files"] == 1 and "syncing" in changes
        a = uid_of(fb, "a.txt")
        assert svc.mirror.local_path(f"/my-files/{a}").endswith("Docs/a.txt")

        svc.set_config({"mirror_folders": []})
        assert not (tmp_path / "ProtonDrive" / "Docs").exists()
        assert svc.mirror.status["state"] == "off"
        with pytest.raises(ValueError):
            svc.set_config({"bogus": 1})
        with pytest.raises(ValueError):
            svc.set_config({"quick_check_minutes": 0})
        await svc.stop()

    run(main())


def test_changes_through_app_update_mirror(tmp_path, monkeypatch):
    monkeypatch.setattr(MC, "CHANGE_DEBOUNCE_SECONDS", 0.05)

    async def main():
        fb = FakeBackend()
        docs = fb.add(None, "Docs", folder=True)
        svc = await make_service(tmp_path, fb)
        svc.set_config({"mirror_folders": ["/my-files"]})
        await settle(svc)
        svc.list(f"/my-files/{docs}")
        await settle(svc)
        src = tmp_path / "up.txt"
        src.write_text("uploaded")
        await svc.upload([str(src)], f"/my-files/{docs}").wait()
        await settle(svc, 0.2)
        assert (tmp_path / "ProtonDrive" / "My files" / "Docs" / "up.txt").read_text() == "uploaded"
        await svc.stop()

    run(main())


def test_quick_check_schedules_walk_when_drive_changes(tmp_path):
    async def main():
        fb = FakeBackend()
        svc = await make_service(tmp_path, fb)
        svc.set_config({"mirror_folders": ["/my-files"]})
        await settle(svc)
        fb.add(None, "elsewhere.txt", content=b"E")  # changed on another device
        svc.mirror._tick(now=time.time() + 6 * 60)  # quick-check interval passed
        await settle(svc)
        assert (tmp_path / "ProtonDrive" / "My files" / "elsewhere.txt").exists()
        await svc.stop()

    run(main())


def test_open_for_edit_job_returns_path(tmp_path):
    async def main():
        fb = FakeBackend()
        f = fb.add(None, "doc.txt", content=b"d")
        svc = await make_service(tmp_path, fb)
        job = svc.open_for_edit(f"/my-files/{f}")
        path = await job.wait()
        assert Path(path).read_bytes() == b"d"
        assert svc.job_info(job)["result"] == path
        await svc.stop()

    run(main())


def test_sweep_setting_is_exposed_and_validated(tmp_path):
    async def main():
        svc = await make_service(tmp_path, FakeBackend())
        assert svc.get_config()["sweep_folders"] == 10
        assert svc.set_config({"sweep_folders": 25})["sweep_folders"] == 25
        assert load_config(tmp_path / "config.toml").sweep_folders == 25
        with pytest.raises(ValueError):
            svc.set_config({"sweep_folders": 0})
        await svc.stop()

    run(main())
