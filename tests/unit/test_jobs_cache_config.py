import asyncio

import pytest

from protondrive_client.core.cache import MetadataCache
from protondrive_client.core.config import Config, load_config, save_config
from protondrive_client.core.errors import NotFound
from protondrive_client.core.jobs import JobQueue, JobState, Limits, Priority, Resource
from protondrive_client.core.models import Node


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------ jobs


def test_priority_order_and_limits():
    async def main():
        q = JobQueue(Limits(repl_total=1, per_priority={}))
        order = []

        def make(tag):
            async def f(job):
                order.append(tag)
                await asyncio.sleep(0.01)

            return f

        blocker = q.submit("x", make("first"), priority=Priority.SYNC)
        q.submit("x", make("sync"), priority=Priority.SYNC)
        q.submit("x", make("ops"), priority=Priority.OPS)
        q.submit("x", make("browse"), priority=Priority.BROWSE)
        await blocker.wait()
        await asyncio.sleep(0.1)
        return order

    assert run(main()) == ["first", "browse", "ops", "sync"]


def test_sync_never_takes_all_repl_workers():
    async def main():
        q = JobQueue(Limits(repl_total=2, per_priority={Priority.SYNC: 1}))
        running = []
        gate = asyncio.Event()

        async def slow(job):
            running.append(job.kind)
            await gate.wait()

        for _ in range(3):
            q.submit("sync", slow, priority=Priority.SYNC)
        browse = q.submit("browse", slow, priority=Priority.BROWSE)
        await asyncio.sleep(0.05)
        snapshot = list(running)
        gate.set()
        await browse.wait()
        await asyncio.sleep(0.05)
        return snapshot

    assert sorted(run(main())) == ["browse", "sync"]


def test_transfers_use_process_slots_not_repl():
    async def main():
        q = JobQueue(Limits(repl_total=1, process_total=2, per_priority={}))
        gate = asyncio.Event()
        started = []

        async def slow(job):
            started.append(job.kind)
            await gate.wait()

        q.submit("upload", slow, priority=Priority.TRANSFER, resource=Resource.PROCESS)
        q.submit("upload", slow, priority=Priority.TRANSFER, resource=Resource.PROCESS)
        q.submit("list", slow, priority=Priority.BROWSE)
        await asyncio.sleep(0.05)
        gate.set()
        return started

    assert sorted(run(main())) == ["list", "upload", "upload"]


def test_dedupe_and_promote_pending():
    async def main():
        q = JobQueue(Limits(repl_total=1, per_priority={}))
        gate = asyncio.Event()

        async def slow(job):
            await gate.wait()

        q.submit("block", slow, priority=Priority.BROWSE)
        a = q.submit("list", slow, priority=Priority.SYNC, key="list:/x")
        b = q.submit("list", slow, priority=Priority.BROWSE, key="list:/x")
        gate.set()
        return a is b, a.priority

    same, prio = run(main())
    assert same and prio is Priority.BROWSE


def test_failure_and_cancel_states():
    async def main():
        q = JobQueue()
        finished = []
        q.on_finished.append(lambda j: finished.append((j.kind, j.state)))

        async def boom(job):
            raise NotFound(detail="gone")

        async def forever(job):
            await asyncio.sleep(60)

        f = q.submit("boom", boom, priority=Priority.OPS)
        with pytest.raises(NotFound):
            await f.wait()
        s = q.submit("forever", forever, priority=Priority.OPS)
        await asyncio.sleep(0.01)
        assert q.cancel(s.id)
        await asyncio.sleep(0.01)
        return finished, f.error.kind

    finished, kind = run(main())
    assert ("boom", JobState.FAILED) in finished
    assert ("forever", JobState.CANCELLED) in finished
    assert kind == "not-found"


def test_progress_callbacks():
    async def main():
        q = JobQueue()
        seen = []
        q.on_progress.append(lambda j: seen.append(j.fraction))

        async def work(job):
            job.set_progress(0.5, "half")
            job.set_progress(1.0)

        await q.submit("upload", work, priority=Priority.TRANSFER, resource=Resource.PROCESS).wait()
        return seen

    assert run(main()) == [0.5, 1.0]


# ------------------------------------------------------------------ cache


def _n(uid, name, **kw):
    return Node(uid=uid, type=kw.pop("type", "file"), name=name, location=f"/my-files/{uid}", **kw)


def test_cache_listing_round_trip(tmp_path):
    c = MetadataCache(tmp_path / "m.sqlite")
    assert c.get_listing("/my-files") is None
    nodes = [_n("u1", "a", size=1), _n("u2", "b", type="folder")]
    assert c.put_listing("/my-files", nodes, now=100.0) is True
    got, listed_at = c.get_listing("/my-files")
    assert listed_at == 100.0
    assert {n.uid: n for n in got} == {n.uid: n for n in nodes}
    assert c.put_listing("/my-files", nodes) is False  # unchanged
    assert c.put_listing("/my-files", [nodes[0]]) is True  # b removed
    assert [n.uid for n in c.get_listing("/my-files")[0]] == ["u1"]


def test_cache_rename_detected_and_stale_marking(tmp_path):
    c = MetadataCache(tmp_path / "m.sqlite")
    c.put_listing("/my-files", [_n("u1", "a")])
    assert c.put_listing("/my-files", [_n("u1", "renamed")]) is True
    assert c.get_node("u1").name == "renamed"
    c.mark_stale("/my-files")
    assert c.get_listing("/my-files")[1] == 0


def test_cache_remove_nodes_and_containing(tmp_path):
    c = MetadataCache(tmp_path / "m.sqlite")
    c.put_listing("/my-files", [_n("u1", "a"), _n("u2", "b")])
    c.put_listing("/my-files/u9", [_n("u1", "a")])
    assert sorted(c.listings_containing("u1")) == ["/my-files", "/my-files/u9"]
    c.remove_nodes(["u1"])
    assert [n.uid for n in c.get_listing("/my-files")[0]] == ["u2"]
    assert c.get_node("u1") is None


def test_cache_persists_across_instances(tmp_path):
    p = tmp_path / "m.sqlite"
    MetadataCache(p).put_listing("/trash", [_n("u1", "x")])
    assert MetadataCache(p).get_listing("/trash")[0][0].name == "x"


# ------------------------------------------------------------------ config


def test_config_defaults_and_round_trip(tmp_path):
    p = tmp_path / "c.toml"
    assert load_config(p) == Config()
    cfg = Config(mirror_folders=['/my-files/a "b"'], quick_check_minutes=7, header_tint=False)
    save_config(cfg, p)
    assert load_config(p) == cfg


def test_config_ignores_unknown_and_bad(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('quick_check_minutes = 3\nfuture_key = "x"\n')
    assert load_config(p).quick_check_minutes == 3
    p.write_text("this is not toml = = =")
    assert load_config(p) == Config()
