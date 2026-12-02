"""Regression tests for edge cases found while hardening (phase 10)."""

import asyncio
import os
import shutil
import stat
import time
from pathlib import Path

import pytest

from protondrive_client.core import errors as E
from protondrive_client.core.cache import MetadataCache
from protondrive_client.core.cli_backend import ProtonCliBackend
from protondrive_client.core.config import Config
from protondrive_client.core.fake_backend import FakeBackend
from protondrive_client.mirror.engine import MAX_NAME_BYTES, MirrorEngine, local_name
from protondrive_client.mirror.state import MirrorState
from protondrive_client.service.daemon import DriveService

FAKE_CLI = Path(__file__).resolve().parents[1] / "fixtures" / "fake_cli.py"


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _cleanup(tmp_path):
    FAKE_CLI.chmod(0o755)
    yield
    for r, ds, fs in os.walk(tmp_path):
        os.chmod(r, 0o755)
        for x in ds + fs:
            os.chmod(Path(r) / x, 0o755)


def backend(cli=FAKE_CLI):
    return ProtonCliBackend(cli, spawn_interval=0.05)


# ------------------------------------------------------------------ CLI arguments


def test_positionals_follow_double_dash():
    assert ProtonCliBackend._argv(["filesystem", "create-folder", "/my-files", "--help"]) == [
        "filesystem",
        "create-folder",
        "--json",
        "--",
        "/my-files",
        "--help",
    ]


def test_option_like_names_reach_the_cli_literally():
    async def main():
        b = backend()
        try:
            node = await b.rename("/my-files/x", "--help")
            assert node.name == "--help"
            node = await b.rename("/my-files/x", "-j")
            assert node.name == "-j"
        finally:
            await b.close()

    run(main())


# ------------------------------------------------------------------ errors


def test_unexpected_output_is_a_clear_error():
    async def main():
        b = backend()
        try:
            with pytest.raises(E.UnexpectedOutput):
                await b.list("/my-files/weird")
        finally:
            await b.close()

    run(main())


def test_local_disk_full_is_recognised():
    assert E.classify(1, "", "Error: ENOSPC: No space left on device, write").kind == "disk-full"

    async def main():
        b = backend()
        try:
            with pytest.raises(E.DiskFull):
                await b.list("/my-files/diskfull")
        finally:
            await b.close()

    run(main())


def test_signed_out_during_transfer(monkeypatch):
    monkeypatch.setenv("FAKE_CLI_SIGNED_OUT", "1")

    async def main():
        b = backend()
        try:
            with pytest.raises(E.AuthRequired):
                await b.upload(["/tmp/x"], "/my-files")
        finally:
            await b.close()

    run(main())


def test_untested_cli_version_is_flagged(tmp_path):
    cli_dir = tmp_path / "cli"
    cli_dir.mkdir()
    cli = cli_dir / "proton-drive"
    shutil.copy(FAKE_CLI, cli)
    cli.chmod(0o755)
    (cli_dir / "proton-drive.version").write_text("cli-drive@9.9.9")

    async def main():
        svc = DriveService(
            backend(cli),
            MetadataCache(":memory:"),
            Config(mirror_dir=str(tmp_path / "m")),
            mirror_state=MirrorState(":memory:"),
            edit_dir=tmp_path / "e",
            config_path=tmp_path / "c.toml",
        )
        await svc.start()
        flagged = svc.status["cli_untested"]
        (cli_dir / "proton-drive.version").write_text("cli-drive@0.0-fake")
        await svc.start()
        ok = svc.status["cli_untested"]
        await svc.stop()
        return flagged, ok

    assert run(main()) == (True, False)


# ------------------------------------------------------------------ mirror


def test_long_names_are_shortened_keeping_extension():
    long = "a" * 300 + ".txt"
    short = local_name(long)
    assert len(short.encode()) <= MAX_NAME_BYTES and short.endswith("….txt")
    multibyte = local_name("ü" * 200)
    assert len(multibyte.encode()) <= MAX_NAME_BYTES
    assert local_name("normal.txt") == "normal.txt"


def test_interrupted_walk_recovers(tmp_path):
    async def main():
        fb = FakeBackend()
        docs = fb.add(None, "Docs", folder=True)
        for i in range(5):
            fb.add(docs, f"f{i}.txt", content=b"x")
        eng = MirrorEngine(fb, MirrorState(tmp_path / "m.sqlite"), tmp_path / "mirror")
        real_download = fb.download

        async def failing(*a, **k):
            (Path(a[1]) / "partial.tmp").write_bytes(b"half")
            raise E.NetworkError(detail="Unable to connect")

        fb.download = failing
        r = await eng.walk("/my-files")
        assert len(r.failed) == 5  # nothing mirrored, but no crash
        assert stat.S_IMODE((tmp_path / "mirror" / "My files").stat().st_mode) == 0o555
        fb.download = real_download
        r = await eng.walk("/my-files")
        assert r.downloaded == 5 and not r.failed
        assert not (tmp_path / "mirror" / ".protondrive-staging").exists()

    run(main())


def test_large_tree_performance(tmp_path):
    async def main():
        fb = FakeBackend()
        n = 0
        for f in range(60):
            folder = fb.add(None, f"Folder {f}", folder=True)
            for _ in range(50):
                fb.add(folder, f"file {n}.txt", content=b"data")
                n += 1
        eng = MirrorEngine(fb, MirrorState(tmp_path / "m.sqlite"), tmp_path / "mirror")
        t = time.monotonic()
        r = await eng.walk("/my-files")
        first = time.monotonic() - t
        assert r.downloaded == 3000 and r.folders == 61
        assert len([c for c in fb.calls if c[0] == "download"]) == 75  # batches of 40
        t = time.monotonic()
        r = await eng.walk("/my-files")
        second = time.monotonic() - t
        assert r.downloaded == 0
        return first, second

    first, second = run(main())
    # Engine overhead only (the fake backend is instant): generous bounds for slow machines.
    assert first < 30 and second < 15, (first, second)
