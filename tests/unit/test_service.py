"""DriveService tests with the in-memory FakeBackend, plus a D-Bus smoke test."""

import asyncio
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from protondrive_client import DBUS_NAME, DBUS_PATH
from protondrive_client.core.cache import MetadataCache
from protondrive_client.core.config import Config
from protondrive_client.core.fake_backend import FakeBackend
from protondrive_client.service import daemon as D

ROOT = Path(__file__).resolve().parents[2]


def run(coro):
    return asyncio.run(coro)


async def make_service(fb=None, **cfg):
    fb = fb or FakeBackend()
    svc = D.DriveService(fb, MetadataCache(":memory:"), Config(**cfg))
    changed, statuses = [], []
    svc.on_nodes_changed.append(changed.append)
    svc.on_status.append(lambda s: statuses.append(s["state"]))
    await svc.start()
    return svc, fb, changed, statuses


async def settle(svc):
    for _ in range(100):
        if not svc.queue.active():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("jobs did not finish")


def names(nodes):
    return sorted(n.name for n in nodes)


def test_list_is_cache_first_with_background_refresh_and_prefetch():
    async def main():
        fb = FakeBackend()
        docs = fb.add(None, "Docs", folder=True)
        fb.add(docs, "inner.txt")
        fb.add(None, "a.txt")
        svc, fb, changed, statuses = await make_service(fb)
        assert statuses == ["online"] and svc.root_uid == fb.root

        nodes, listed_at, refreshing = svc.list("/my-files")
        assert nodes == [] and listed_at == 0 and refreshing
        await settle(svc)
        nodes, listed_at, refreshing = svc.list("/my-files")
        assert names(nodes) == ["Docs", "a.txt"] and listed_at > 0 and not refreshing
        # Subfolder was prefetched at low priority
        docs_loc = next(n.location for n in nodes if n.name == "Docs")
        assert docs_loc in changed
        assert names(svc.list(docs_loc)[0]) == ["inner.txt"]
        await svc.stop()

    run(main())


def test_stale_listing_refreshes():
    async def main():
        svc, fb, changed, _ = await make_service(listing_max_age_seconds=0)
        svc.list("/my-files")
        await settle(svc)
        fb.add(None, "new.txt")
        changed.clear()
        assert svc.list("/my-files")[2] is True  # max age 0 -> refreshing
        await settle(svc)
        assert names(svc.list("/my-files")[0]) == ["new.txt"]
        await svc.stop()

    run(main())


def test_changes_refresh_affected_listings():
    async def main():
        fb = FakeBackend()
        docs = fb.add(None, "Docs", folder=True)
        f = fb.add(docs, "f.txt")
        svc, fb, changed, _ = await make_service(fb)
        svc.list("/my-files")
        await settle(svc)
        docs_loc = f"/my-files/{docs}"
        svc.list(docs_loc)
        await settle(svc)

        await svc.rename(f"/my-files/{f}", "g.txt").wait()
        await settle(svc)
        assert names(svc.cache.get_listing(docs_loc)[0]) == ["g.txt"]

        await svc.trash([f"/my-files/{f}"]).wait()
        await settle(svc)
        assert svc.cache.get_listing(docs_loc)[0] == []
        assert names(svc.cache.get_listing("/trash")[0]) == ["g.txt"]

        await svc.restore(["/trash/g.txt"]).wait()
        await settle(svc)
        assert names(svc.cache.get_listing(docs_loc)[0]) == ["g.txt"]
        assert svc.cache.get_listing("/trash")[0] == []

        await svc.mkdir("/my-files", "Sub").wait()
        await settle(svc)
        assert "Sub" in names(svc.cache.get_listing("/my-files")[0])

        sub = next(n for n in svc.cache.get_listing("/my-files")[0] if n.name == "Sub")
        await svc.move([f"/my-files/{f}"], sub.location).wait()
        await settle(svc)
        assert svc.cache.get_listing(docs_loc)[0] == []
        assert names(svc.cache.get_listing(sub.location)[0]) == ["g.txt"]
        await svc.stop()

    run(main())


def test_failed_change_reports_error_kind():
    async def main():
        fb = FakeBackend()
        fb.add(None, "Docs", folder=True)
        svc, *_ = await make_service(fb)
        job = svc.mkdir("/my-files", "Docs")
        with pytest.raises(Exception):  # noqa: B017
            await job.wait()
        info = svc.job_info(job)
        assert info["state"] == "failed" and info["error_kind"] == "already-exists"
        await svc.stop()

    run(main())


def test_offline_and_signed_out_states(monkeypatch):
    monkeypatch.setattr(D, "RECONNECT_INTERVAL", 0.05)

    async def main():
        svc, fb, changed, statuses = await make_service()
        fb.online = False
        with pytest.raises(Exception):  # noqa: B017
            await svc.refresh("/my-files").wait()
        assert svc.status["state"] == "offline"
        fb.online = True
        for _ in range(50):
            await asyncio.sleep(0.02)
            if svc.status["state"] == "online":
                break
        assert svc.status["state"] == "online" and "*" in changed

        fb.signed_in = False
        with pytest.raises(Exception):  # noqa: B017
            await svc.refresh("/my-files").wait()
        assert svc.status["state"] == "signed-out"
        urls = []
        svc.on_status.append(lambda s: s["sign_in_url"] and urls.append(s["sign_in_url"]))
        await svc.sign_in().wait()
        assert svc.status["state"] == "online" and urls == ["https://example.invalid/fake-sign-in"]
        assert statuses[:3] == ["online", "offline", "online"]
        await svc.stop()

    run(main())


def test_upload_and_download_jobs(tmp_path):
    async def main():
        svc, fb, changed, _ = await make_service()
        src = tmp_path / "report.txt"
        src.write_text("data")
        job = svc.upload([str(src)], "/my-files")
        assert job.title == "Uploading “report.txt”"
        await job.wait()
        await settle(svc)
        [node] = svc.cache.get_listing("/my-files")[0]
        assert node.name == "report.txt"
        out = tmp_path / "out"
        out.mkdir()
        await svc.download([node.location], str(out)).wait()
        assert (out / "report.txt").read_text() == "data"
        assert {j["kind"] for j in svc.jobs()} == {"upload", "download"}
        await svc.stop()

    run(main())


@pytest.mark.skipif(
    not shutil.which("dbus-run-session") or not shutil.which("gdbus"),
    reason="needs dbus-run-session and gdbus",
)
def test_dbus_smoke():
    script = f"""
set -e
PDC_FAKE_BACKEND=1 PYTHONPATH={ROOT}/src {sys.executable} -m protondrive_client.service.main &
SVC=$!
c() {{ gdbus call -e -d {DBUS_NAME} -o {DBUS_PATH} -m {DBUS_NAME}.$1 "${{@:2}}"; }}
for i in $(seq 1 100); do c GetStatus 2>/dev/null | grep -q "<'online'>" && break; sleep 0.1; done
c GetStatus
c List /my-files >/dev/null
sleep 1.5
c List /my-files
c Mkdir /my-files 'From DBus'
sleep 1
c List /my-files
kill -TERM $SVC; wait $SVC
"""
    env = dict(os.environ)
    env.pop("DBUS_SESSION_BUS_ADDRESS", None)
    start = time.time()
    r = subprocess.run(
        ["dbus-run-session", "--", "bash", "-c", script],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )
    assert r.returncode == 0, r.stderr[-2000:]
    assert "'state': <'online'>" in r.stdout
    assert "'name': <'Documents'>" in r.stdout
    assert "'name': <'From DBus'>" in r.stdout
    assert time.time() - start < 30
