"""In-memory background job queue and media tokens (no FastAPI, no ffmpeg)."""

import asyncio
import hashlib
import logging
import os
import secrets
import shutil
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable, Literal

from app.video import VideoError

log = logging.getLogger("immich-straighten.jobs")

GENERIC_ERROR = "Rendering failed. The server log has the details."
SWEEP_INTERVAL = 30
ACTIVE = ("queued", "running")


def key_hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


@dataclass
class Job:
    id: str
    owner: str
    session: str
    kind: Literal["preview", "save"]
    asset_id: str
    dir: Path
    state: Literal["queued", "running", "done", "failed", "cancelled"] = "queued"
    phase: str = "queued"
    progress: float = 0.0
    error: str | None = None
    result: dict | None = None
    output: Path | None = None
    last_seen: float = 0.0
    cancel: asyncio.Event = field(default_factory=asyncio.Event)

    def public(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "state": self.state,
            "phase": self.phase,
            "progress": self.progress,
            "error": self.error,
            "result": self.result,
        }


def _user_message(exc: BaseException) -> str:
    """User-facing text for VideoError or any exception with a string detail."""
    if isinstance(exc, VideoError):
        return str(exc)
    detail = getattr(exc, "detail", None)
    if isinstance(detail, str):
        return detail
    return GENERIC_ERROR


class JobManager:
    def __init__(
        self,
        work_dir: Path,
        *,
        idle_seconds: float,
        preview_timeout: float = 120,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.work_dir = Path(work_dir)
        self.jobs_dir = self.work_dir / "jobs"
        self.originals_dir = self.work_dir / "originals"
        self.idle_seconds = idle_seconds
        self.preview_timeout = preview_timeout
        self._clock = clock
        self._jobs: dict[str, Job] = {}
        self._work: dict[str, Callable[[Job], Awaitable[None]]] = {}
        self._queue: asyncio.Queue[Job] = asyncio.Queue()
        self._tasks: list[asyncio.Task] = []

    # -- lifecycle -------------------------------------------------------

    async def start(self) -> None:
        # Only our own folders: the work volume may be a bind mount holding other files.
        for path in (self.jobs_dir, self.originals_dir):
            if path.is_symlink() or path.is_file():
                path.unlink()
            elif path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.originals_dir.mkdir(parents=True, exist_ok=True)
        self._tasks = [
            asyncio.create_task(self._worker()),
            asyncio.create_task(self._sweeper()),
        ]

    async def stop(self) -> None:
        tasks, self._tasks = self._tasks, []
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # -- public API ------------------------------------------------------

    def submit(self, owner, session, kind, asset_id, work) -> Job:
        if kind == "preview":
            for old in list(self._jobs.values()):
                if (
                    old.kind == "preview"
                    and old.owner == owner
                    and old.session == session
                ):
                    self._cancel_job(old)
        job_id = uuid.uuid4().hex
        job_dir = self.jobs_dir / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        job = Job(
            id=job_id,
            owner=owner,
            session=session,
            kind=kind,
            asset_id=asset_id,
            dir=job_dir,
            last_seen=self._clock(),
        )
        self._jobs[job_id] = job
        self._work[job_id] = work
        self._queue.put_nowait(job)
        return job

    def get(self, owner: str, job_id: str) -> Job:
        job = self._jobs.get(job_id)
        if job is None or job.owner != owner:
            raise KeyError(job_id)
        job.last_seen = self._clock()
        return job

    def cancel(self, owner: str, job_id: str) -> None:
        job = self._jobs.get(job_id)
        if job is None or job.owner != owner:
            raise KeyError(job_id)
        self._cancel_job(job)

    def original_path(self, owner: str, asset_id: str) -> Path:
        return self.originals_dir / f"{owner[:16]}-{asset_id}"

    def sweep(self, now: float) -> None:
        for job in list(self._jobs.values()):
            idle = now - job.last_seen
            if (
                job.kind == "preview"
                and job.state in ACTIVE
                and idle > self.preview_timeout
            ):
                self._cancel_job(job)
            elif job.state not in ACTIVE and idle > self.idle_seconds:
                shutil.rmtree(job.dir, ignore_errors=True)
                self._jobs.pop(job.id, None)
        self._sweep_originals()

    # -- internals -------------------------------------------------------

    def _cancel_job(self, job: Job) -> None:
        if job.state == "queued":
            job.state = job.phase = "cancelled"
            if job.kind == "preview":
                job.cancel.set()
            self._discard(job)
        elif job.state == "running":
            if job.kind == "preview":
                # The worker deletes the dir once the work coroutine is done.
                job.cancel.set()
        elif job.kind == "preview":
            job.output = None
            shutil.rmtree(job.dir, ignore_errors=True)

    def _discard(self, job: Job) -> None:
        self._work.pop(job.id, None)
        shutil.rmtree(job.dir, ignore_errors=True)

    def _sweep_originals(self) -> None:
        if not self.originals_dir.is_dir():
            return
        in_use = {
            self.original_path(j.owner, j.asset_id).name
            for j in self._jobs.values()
            if j.state in ACTIVE
        }
        cutoff = time.time() - self.idle_seconds
        for path in self.originals_dir.iterdir():
            try:
                if path.name not in in_use and path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                log.warning("Could not remove cached original %s", path.name)

    async def _sweeper(self) -> None:
        while True:
            await asyncio.sleep(SWEEP_INTERVAL)
            try:
                self.sweep(self._clock())
            except Exception:
                log.exception("Job sweep failed")

    async def _worker(self) -> None:
        while True:
            job = await self._queue.get()
            work = self._work.pop(job.id, None)
            if job.state != "queued" or work is None:
                continue
            try:
                await self._run(job, work)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Job %s crashed the runner", job.id)
                job.state, job.error = "failed", GENERIC_ERROR

    async def _run(self, job: Job, work) -> None:
        job.state, job.phase = "running", "running"
        task = asyncio.ensure_future(work(job))
        waiter = asyncio.ensure_future(job.cancel.wait())
        try:
            await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
            if job.cancel.is_set() and not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        except asyncio.CancelledError:
            # Worker is being stopped.
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise
        finally:
            waiter.cancel()

        if job.cancel.is_set():
            job.state, job.phase = "cancelled", "cancelled"
            job.output = None
            shutil.rmtree(job.dir, ignore_errors=True)
        elif task.cancelled():
            job.state, job.phase, job.error = "failed", "failed", GENERIC_ERROR
        elif task.exception() is not None:
            exc = task.exception()
            job.state, job.phase = "failed", "failed"
            job.error = _user_message(exc)
            if job.error == GENERIC_ERROR:
                log.error(
                    "Job %s failed", job.id, exc_info=(type(exc), exc, exc.__traceback__)
                )
        else:
            job.state, job.phase, job.progress = "done", "done", 1.0
        # Poll clock is the idle reference for finished jobs.
        job.last_seen = self._clock()


class Tokens:
    """Media tokens for the browser's <video> element, which can't send headers.

    Expiry slides: every successful resolve extends a token by `ttl`, so an editor left
    open keeps playing, but never past `max_age` after it was issued.
    """

    def __init__(self, ttl: float = 3600, clock: Callable[[], float] = time.monotonic,
                 max_age: float = 12 * 3600):
        self.ttl = ttl
        self.max_age = max_age
        self._clock = clock
        # token -> (key, asset id, expires at, hard limit)
        self._tokens: dict[str, tuple[str, str, float, float]] = {}

    def issue(self, key: str, asset_id: str) -> str:
        now = self._clock()
        self._tokens = {t: v for t, v in self._tokens.items() if v[2] > now}
        token = secrets.token_urlsafe(32)
        limit = now + self.max_age
        self._tokens[token] = (key, asset_id, min(now + self.ttl, limit), limit)
        return token

    def resolve(self, token: str) -> tuple[str, str]:
        entry = self._tokens.get(token)
        now = self._clock()
        if entry is None or entry[2] <= now:
            self._tokens.pop(token, None)
            raise KeyError(token)
        key, asset_id, _, limit = entry
        self._tokens[token] = (key, asset_id, min(now + self.ttl, limit), limit)
        return key, asset_id
