import asyncio
import os
import stat
from pathlib import Path

import pytest

from protondrive_client.core.fake_backend import FakeBackend
from protondrive_client.mirror.engine import MirrorEngine, local_name
from protondrive_client.mirror.state import MirrorState


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def mirror_dir(tmp_path):
    d = tmp_path / "ProtonDrive"
    yield d
    # Mirror folders are read-only; make them writable so pytest can clean up.
    for r, ds, fs in os.walk(tmp_path):
        os.chmod(r, 0o755)
        for x in ds + fs:
            os.chmod(Path(r) / x, 0o755)


def setup_drive():
    fb = FakeBackend()
    docs = fb.add(None, "Docs", folder=True)
    sub = fb.add(docs, "Sub", folder=True)
    fb.add(docs, "a.txt", content=b"A")
    fb.add(sub, "b.txt", content=b"BB")
    fb.add(None, "top.txt", content=b"T")
    return fb, docs, sub


def make(fb, mirror_dir, tmp_path):
    return MirrorEngine(fb, MirrorState(tmp_path / "m.sqlite"), mirror_dir)


def downloads(fb):
    return [c for c in fb.calls if c[0] == "download"]


def test_local_name_sanitising():
    assert local_name("a/b") == "a∕b"
    assert local_name("..") == "․․"
    assert local_name("") == "_"


def test_first_fill_contents_times_and_permissions(mirror_dir, tmp_path):
    fb, docs, sub = setup_drive()
    eng = make(fb, mirror_dir, tmp_path)
    r = run(eng.walk("/my-files"))
    root = mirror_dir / "My files"
    assert (root / "Docs" / "a.txt").read_bytes() == b"A"
    assert (root / "Docs" / "Sub" / "b.txt").read_bytes() == b"BB"
    assert (root / "top.txt").read_bytes() == b"T"
    assert r.downloaded == 3 and r.folders == 3
    # One batched download call, not one per file
    assert len(downloads(fb)) == 1
    # Original modification times and read-only modes
    entry = fb.entries[next(u for u, e in fb.entries.items() if e.name == "a.txt")]
    assert abs((root / "Docs" / "a.txt").stat().st_mtime - entry.mtime) < 1e-3
    assert stat.S_IMODE((root / "Docs" / "a.txt").stat().st_mode) == 0o444
    assert stat.S_IMODE((root / "Docs").stat().st_mode) == 0o555
    assert not (mirror_dir / ".protondrive-staging").exists()
    # Second walk with no changes downloads nothing
    fb.calls.clear()
    r = run(eng.walk("/my-files"))
    assert r.downloaded == 0 and not downloads(fb)


def test_remote_renames_and_moves_are_local_renames(mirror_dir, tmp_path):
    fb, docs, sub = setup_drive()
    eng = make(fb, mirror_dir, tmp_path)
    run(eng.walk("/my-files"))
    root = mirror_dir / "My files"
    ino = (root / "Docs" / "Sub" / "b.txt").stat().st_ino

    fb.entries[docs].name = "Documents"  # rename a folder
    a = next(u for u, e in fb.entries.items() if e.name == "a.txt")
    fb.entries[a].parent = sub  # move a file
    fb.entries[a].name = "a2.txt"
    fb.calls.clear()
    r = run(eng.walk("/my-files"))
    assert r.downloaded == 0 and not downloads(fb)
    assert (root / "Documents" / "Sub" / "b.txt").stat().st_ino == ino
    assert (root / "Documents" / "Sub" / "a2.txt").read_bytes() == b"A"
    assert not (root / "Docs").exists()


def test_name_swap_does_not_collide(mirror_dir, tmp_path):
    fb = FakeBackend()
    x = fb.add(None, "x.txt", content=b"X")
    y = fb.add(None, "y.txt", content=b"Y")
    eng = make(fb, mirror_dir, tmp_path)
    run(eng.walk("/my-files"))
    fb.entries[x].name, fb.entries[y].name = "y.txt", "x.txt"
    run(eng.walk("/my-files"))
    root = mirror_dir / "My files"
    assert (root / "x.txt").read_bytes() == b"Y" and (root / "y.txt").read_bytes() == b"X"


def test_deletions_and_new_revisions(mirror_dir, tmp_path):
    fb, docs, sub = setup_drive()
    eng = make(fb, mirror_dir, tmp_path)
    run(eng.walk("/my-files"))
    root = mirror_dir / "My files"
    fb._purge(sub)
    top = next(u for u, e in fb.entries.items() if e.name == "top.txt")
    fb.entries[top].content, fb.entries[top].revision = b"T2", 2
    r = run(eng.walk("/my-files"))
    assert not (root / "Docs" / "Sub").exists()
    assert (root / "top.txt").read_bytes() == b"T2"
    assert r.removed == 2 and r.downloaded == 1


def test_locally_modified_files_are_restored(mirror_dir, tmp_path):
    fb, *_ = setup_drive()
    eng = make(fb, mirror_dir, tmp_path)
    restored = []
    eng.on_restored.append(restored.append)
    run(eng.walk("/my-files"))
    f = mirror_dir / "My files" / "top.txt"
    os.chmod(f, 0o644)
    f.write_bytes(b"local edit")
    r = run(eng.walk("/my-files"))
    assert f.read_bytes() == b"T" and r.restored == 1 and restored == [1]
    assert stat.S_IMODE(f.stat().st_mode) == 0o444


def test_partial_walk_only_touches_subtree(mirror_dir, tmp_path):
    fb, docs, sub = setup_drive()
    eng = make(fb, mirror_dir, tmp_path)
    run(eng.walk("/my-files"))
    fb.add(sub, "new.txt", content=b"N")
    top = next(u for u, e in fb.entries.items() if e.name == "top.txt")
    fb._purge(top)  # outside the subtree: must survive a partial walk
    fb.calls.clear()
    r = run(eng.walk("/my-files", start_uid=sub))
    root = mirror_dir / "My files"
    assert (root / "Docs" / "Sub" / "new.txt").read_bytes() == b"N"
    assert (root / "top.txt").exists()
    assert r.folders == 1
    assert [c[1] for c in fb.calls if c[0] == "list"] == [(f"/my-files/{sub}",)]


def test_quick_check_and_estimate(mirror_dir, tmp_path):
    fb, docs, _ = setup_drive()
    eng = make(fb, mirror_dir, tmp_path)
    assert run(eng.quick_changed("/my-files")) is True  # never walked
    run(eng.walk("/my-files"))
    assert run(eng.quick_changed("/my-files")) is False
    fb.add(docs, "c.txt", content=b"CCC")
    assert run(eng.quick_changed("/my-files")) is True
    assert eng.estimate_seconds(["/my-files"]) == pytest.approx(3 * 1.1)


def test_subfolder_root_duplicate_names_and_removal(mirror_dir, tmp_path):
    fb, docs, sub = setup_drive()
    fb.add(docs, "dup", content=b"1")
    fb.add(docs, "dup", content=b"2")
    eng = make(fb, mirror_dir, tmp_path)
    run(eng.walk(f"/my-files/{docs}"))
    root = mirror_dir / "Docs"
    names = sorted(p.name for p in root.iterdir())
    assert names[0] == "Sub" and "a.txt" in names
    assert len([n for n in names if n.startswith("dup")]) == 2
    eng.remove_root(f"/my-files/{docs}")
    assert not root.exists()
    assert eng.state.entries() == {}


def test_local_path_lookup(mirror_dir, tmp_path):
    fb, *_ = setup_drive()
    eng = make(fb, mirror_dir, tmp_path)
    run(eng.walk("/my-files"))
    top = next(u for u, e in fb.entries.items() if e.name == "top.txt")
    assert eng.local_path(top) == (mirror_dir / "My files" / "top.txt").resolve()
    assert eng.local_path("nope") is None


def test_disk_full_is_reported(mirror_dir, tmp_path, monkeypatch):
    import shutil

    from protondrive_client.mirror import engine as E

    fb, *_ = setup_drive()
    eng = make(fb, mirror_dir, tmp_path)
    monkeypatch.setattr(shutil, "disk_usage", lambda p: type("U", (), {"free": 10})())
    with pytest.raises(E.DiskFull):
        run(eng.walk("/my-files"))
