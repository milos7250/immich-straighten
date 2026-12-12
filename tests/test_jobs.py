import asyncio
import os
import time

import pytest

from app.jobs import JobManager, Tokens, key_hash
from app.video import VideoError


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
async def mgr(tmp_path, clock):
    m = JobManager(tmp_path / "work", idle_seconds=10, clock=clock)
    await m.start()
    yield m
    await m.stop()


async def finished(job, timeout=2):
    async def wait():
        while job.state in ("queued", "running"):
            await asyncio.sleep(0)
    await asyncio.wait_for(wait(), timeout)


async def noop(job):
    return None


def test_key_hash_is_sha256_hex():
    assert key_hash("abc") == (
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    )


async def test_jobs_run_one_at_a_time(mgr):
    log = []
    release = asyncio.Event()

    async def first(job):
        log.append("start1")
        await release.wait()
        log.append("end1")

    async def second(job):
        log.append("start2")

    j1 = mgr.submit("a", "s", "save", "x", first)
    j2 = mgr.submit("a", "s", "save", "y", second)
    for _ in range(20):
        await asyncio.sleep(0)
    assert log == ["start1"]
    assert j1.state == "running" and j2.state == "queued"
    release.set()
    await finished(j2)
    assert log == ["start1", "end1", "start2"]
    assert j1.state == "done" and j2.state == "done"


async def test_get_other_owner_is_keyerror(mgr):
    job = mgr.submit("a", "s", "save", "x", noop)
    assert mgr.get("a", job.id) is job
    with pytest.raises(KeyError):
        mgr.get("b", job.id)
    with pytest.raises(KeyError):
        mgr.get("a", "missing")


async def test_get_updates_last_seen(mgr, clock):
    job = mgr.submit("a", "s", "save", "x", noop)
    clock.now += 50
    mgr.get("a", job.id)
    assert job.last_seen == clock.now


async def test_public_has_no_paths_or_owner(mgr):
    job = mgr.submit("a", "s", "save", "x", noop)
    assert set(job.public()) == {
        "id", "kind", "state", "phase", "progress", "error", "result"
    }


async def test_job_dirs_are_unique_and_created(mgr):
    j1 = mgr.submit("a", "s", "save", "x", noop)
    j2 = mgr.submit("a", "s", "save", "x", noop)
    assert j1.dir != j2.dir
    assert j1.dir.is_dir() and j2.dir.is_dir()
    assert j1.dir.parent == mgr.work_dir / "jobs"


async def test_new_preview_cancels_previous_in_same_session(mgr):
    async def wait_cancel(job):
        await job.cancel.wait()
        raise asyncio.CancelledError

    first = mgr.submit("a", "s1", "preview", "x", wait_cancel)
    other = mgr.submit("a", "s2", "preview", "x", wait_cancel)
    await asyncio.sleep(0)
    second = mgr.submit("a", "s1", "preview", "x", noop)
    await finished(first)
    assert first.state == "cancelled"
    assert not first.dir.exists()
    assert other.state in ("queued", "running")
    assert other.dir.exists()
    mgr.cancel("a", other.id)
    await finished(other)
    await finished(second)
    assert second.state == "done"


async def test_cancel_running_preview_keeps_dir_until_work_returns(mgr):
    in_work = asyncio.Event()
    release = asyncio.Event()

    async def stubborn(job):
        in_work.set()
        await release.wait()

    job = mgr.submit("a", "s", "preview", "x", stubborn)
    await in_work.wait()
    mgr.cancel("a", job.id)
    assert job.cancel.is_set()
    # The race helper cancels the task; give it a chance, dir goes only after.
    await finished(job)
    assert job.state == "cancelled"
    assert not job.dir.exists()


async def test_cancel_queued_preview_removes_it_and_dir(mgr):
    release = asyncio.Event()

    async def block(job):
        await release.wait()

    mgr.submit("a", "s", "save", "x", block)
    queued = mgr.submit("a", "s", "preview", "x", noop)
    mgr.cancel("a", queued.id)
    assert queued.state == "cancelled"
    assert not queued.dir.exists()
    release.set()
    for _ in range(20):
        await asyncio.sleep(0)
    assert queued.state == "cancelled"


async def test_cancel_other_owner_is_keyerror(mgr):
    job = mgr.submit("a", "s", "preview", "x", noop)
    with pytest.raises(KeyError):
        mgr.cancel("b", job.id)


async def test_cancel_running_save_is_ignored(mgr):
    started = asyncio.Event()
    release = asyncio.Event()

    async def work(job):
        started.set()
        await release.wait()

    job = mgr.submit("a", "s", "save", "x", work)
    await started.wait()
    mgr.cancel("a", job.id)
    assert not job.cancel.is_set()
    assert job.state == "running"
    release.set()
    await finished(job)
    assert job.state == "done"


async def test_cancel_queued_save_is_removed(mgr):
    release = asyncio.Event()
    ran = []

    async def block(job):
        await release.wait()

    async def work(job):
        ran.append(job.id)

    mgr.submit("a", "s", "save", "x", block)
    queued = mgr.submit("a", "s", "save", "y", work)
    mgr.cancel("a", queued.id)
    assert queued.state == "cancelled"
    release.set()
    for _ in range(20):
        await asyncio.sleep(0)
    assert ran == []


async def test_sweep_cancels_unpolled_preview(mgr):
    async def wait_cancel(job):
        await job.cancel.wait()
        raise asyncio.CancelledError

    job = mgr.submit("a", "s", "preview", "x", wait_cancel)
    await asyncio.sleep(0)
    mgr.sweep(job.last_seen + 121)
    await finished(job)
    assert job.state == "cancelled"
    assert not job.dir.exists()


async def test_sweep_keeps_polled_preview_and_unpolled_save(mgr):
    release = asyncio.Event()

    async def block(job):
        await release.wait()

    prev = mgr.submit("a", "s", "preview", "x", block)
    save = mgr.submit("a", "t", "save", "y", block)
    await asyncio.sleep(0)
    mgr.sweep(prev.last_seen + 119)
    assert not prev.cancel.is_set()
    mgr.sweep(save.last_seen + 100000)
    assert not save.cancel.is_set()
    assert save.dir.exists()
    release.set()
    await finished(save)


async def test_sweep_deletes_idle_finished_job_dir(mgr, clock):
    job = mgr.submit("a", "s", "save", "x", noop)
    await finished(job)
    mgr.sweep(clock.now + 5)
    assert job.dir.exists()
    mgr.sweep(clock.now + 11)
    assert not job.dir.exists()
    with pytest.raises(KeyError):
        mgr.get("a", job.id)


async def test_sweep_deletes_stale_originals_only(mgr):
    mgr.originals_dir.mkdir(parents=True, exist_ok=True)
    old = mgr.original_path("a" * 64, "old")
    new = mgr.original_path("a" * 64, "new")
    old.write_bytes(b"1")
    new.write_bytes(b"2")
    past = time.time() - 100
    os.utime(old, (past, past))
    mgr.sweep(0)
    assert not old.exists()
    assert new.exists()


async def test_sweep_keeps_original_used_by_active_job(mgr):
    release = asyncio.Event()

    async def block(job):
        await release.wait()

    owner = "a" * 64
    job = mgr.submit(owner, "s", "save", "x", block)
    path = mgr.original_path(owner, "x")
    path.write_bytes(b"1")
    past = time.time() - 100
    os.utime(path, (past, past))
    mgr.sweep(0)
    assert path.exists()
    release.set()
    await finished(job)


def test_original_path(tmp_path):
    m = JobManager(tmp_path, idle_seconds=1)
    assert m.original_path("0123456789abcdef9999", "asset") == (
        tmp_path / "originals" / "0123456789abcdef-asset"
    )


async def test_failure_message(mgr):
    async def user_facing(job):
        raise VideoError("bad")

    class HTTPLike(Exception):
        def __init__(self, detail):
            self.detail = detail

    async def http_like(job):
        raise HTTPLike("Immich said no")

    async def boom(job):
        raise RuntimeError("secret internals")

    j1 = mgr.submit("a", "s", "save", "x", user_facing)
    j2 = mgr.submit("a", "s", "save", "x", http_like)
    j3 = mgr.submit("a", "s", "save", "x", boom)
    j4 = mgr.submit("a", "s", "save", "x", noop)
    await finished(j4)
    assert (j1.state, j1.error) == ("failed", "bad")
    assert (j2.state, j2.error) == ("failed", "Immich said no")
    assert j3.state == "failed"
    assert j3.error == "Rendering failed. The server log has the details."


async def test_failure_is_logged_with_traceback(mgr, caplog):
    async def boom(job):
        raise RuntimeError("secret internals")

    job = mgr.submit("a", "s", "save", "x", boom)
    await finished(job)
    assert "secret internals" in caplog.text


async def test_worker_survives_failure_and_sets_result(mgr):
    async def boom(job):
        raise RuntimeError("x")

    async def ok(job):
        job.output = job.dir / "out.mp4"
        job.result = {"n": 1}

    mgr.submit("a", "s", "save", "x", boom)
    job = mgr.submit("a", "s", "save", "x", ok)
    await finished(job)
    assert job.state == "done" and job.result == {"n": 1}
    assert job.progress == 1.0


async def test_start_clears_work_dir(tmp_path):
    work = tmp_path / "work"
    (work / "jobs" / "old").mkdir(parents=True)
    (work / "jobs" / "old" / "f").write_text("x")
    (work / "originals").mkdir()
    (work / "originals" / "o").write_text("x")
    (work / "lost+found").mkdir()
    (work / "keep.txt").write_text("x")
    m = JobManager(work, idle_seconds=10)
    await m.start()
    try:
        assert list((work / "jobs").iterdir()) == []
        assert list((work / "originals").iterdir()) == []
        # anything else on the volume isn't ours to delete
        assert (work / "lost+found").is_dir()
        assert (work / "keep.txt").read_text() == "x"
    finally:
        await m.stop()


def test_tokens_resolve_and_expire():
    now = [100.0]
    t = Tokens(ttl=10, clock=lambda: now[0])
    tok = t.issue("key", "asset")
    assert len(tok) >= 43
    assert t.resolve(tok) == ("key", "asset")
    with pytest.raises(KeyError):
        t.resolve("nope")
    now[0] += 11
    with pytest.raises(KeyError):
        t.resolve(tok)


def test_tokens_ttl_zero_expires_immediately():
    t = Tokens(ttl=0)
    with pytest.raises(KeyError):
        t.resolve(t.issue("k", "a"))


def test_expired_tokens_dropped_on_issue():
    now = [0.0]
    t = Tokens(ttl=10, clock=lambda: now[0])
    old = t.issue("k", "a")
    now[0] = 20
    t.issue("k", "b")
    assert old not in t._tokens


def test_tokens_slide_while_used():
    now = [0.0]
    t = Tokens(ttl=10, clock=lambda: now[0])
    tok = t.issue("k", "a")
    for _ in range(5):  # used every 8 s: well past the 10 s TTL in total
        now[0] += 8
        assert t.resolve(tok) == ("k", "a")
    now[0] += 11  # then left alone for longer than the TTL
    with pytest.raises(KeyError):
        t.resolve(tok)


def test_tokens_hard_cap():
    now = [0.0]
    t = Tokens(ttl=10, clock=lambda: now[0], max_age=25)
    tok = t.issue("k", "a")
    for at in (8, 16, 24):
        now[0] = at
        t.resolve(tok)
    now[0] = 25.5  # within the sliding TTL but past the cap
    with pytest.raises(KeyError):
        t.resolve(tok)
