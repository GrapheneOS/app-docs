"""On-disk job queue.

Layout under ``state_dir``::

    lock                 global flock for queue mutations
    next_id              job id counter
    paused               present while the queue is paused (JSON: who/why)
    jobs/<id>/job.json   job description and current state
    jobs/<id>/events.jsonl   append-only event stream followed by clients
    jobs/<id>/build.log  full output of every command the job ran
    jobs/<id>/cancel     present once cancellation was requested
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import shutil
import threading
import time
from pathlib import Path

QUEUED, RUNNING, DONE, FAILED, CANCELLED = "queued", "running", "done", "failed", "cancelled"
TERMINAL = (DONE, FAILED, CANCELLED)


def write_json_atomic(path: Path, data) -> None:
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def read_json(path: Path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


class Store:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.jobs_dir = self.root / "jobs"
        self._tlock = threading.RLock()
        self._depth = 0
        self._fd = None

    def init_dirs(self) -> None:
        self.jobs_dir.mkdir(parents=True, exist_ok=True)

    # -- locking -----------------------------------------------------------

    @contextlib.contextmanager
    def lock(self):
        """Cross-process lock, re-entrant within a process."""
        with self._tlock:
            if self._depth == 0:
                self._fd = os.open(self.root / "lock", os.O_RDWR | os.O_CREAT, 0o644)
                fcntl.flock(self._fd, fcntl.LOCK_EX)
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
                if self._depth == 0:
                    os.close(self._fd)
                    self._fd = None

    # -- jobs --------------------------------------------------------------

    def job_dir(self, job_id: int) -> Path:
        return self.jobs_dir / str(job_id)

    def events_path(self, job_id: int) -> Path:
        return self.job_dir(job_id) / "events.jsonl"

    def log_path(self, job_id: int) -> Path:
        return self.job_dir(job_id) / "build.log"

    def create(self, spec: dict) -> dict:
        with self.lock():
            counter = self.root / "next_id"
            try:
                job_id = int(counter.read_text())
            except (FileNotFoundError, ValueError):
                job_id = max(self.ids(), default=0) + 1
            counter.write_text(str(job_id + 1))
            job = dict(spec)
            job.update(id=job_id, state=QUEUED, created=time.time())
            self.job_dir(job_id).mkdir(parents=True)
            self.save(job)
        return job

    def load(self, job_id: int) -> dict | None:
        return read_json(self.job_dir(job_id) / "job.json")

    def save(self, job: dict) -> None:
        write_json_atomic(self.job_dir(job["id"]) / "job.json", job)

    def update(self, job_id: int, **changes) -> dict:
        with self.lock():
            job = self.load(job_id)
            job.update(changes)
            self.save(job)
        return job

    def ids(self) -> list[int]:
        try:
            names = os.listdir(self.jobs_dir)
        except FileNotFoundError:
            return []
        return sorted(int(n) for n in names if n.isdigit())

    def jobs(self, limit: int | None = None) -> list[dict]:
        ids = self.ids()
        if limit:
            ids = ids[-limit:]
        return [j for j in (self.load(i) for i in ids) if j]

    def active(self) -> list[dict]:
        """Running job first, then queued jobs in execution order."""
        jobs = [j for j in self.jobs() if j["state"] in (QUEUED, RUNNING)]
        return sorted(jobs, key=lambda j: (j["state"] != RUNNING, j.get("priority", 0), j["id"]))

    def claim_next(self) -> dict | None:
        """Unless paused, move the next queued job to running and return it."""
        with self.lock():
            if self.paused() is not None:
                return None
            queued = [j for j in self.active() if j["state"] == QUEUED]
            if not queued:
                return None
            return self.update(queued[0]["id"], state=RUNNING, started=time.time())

    def prune(self, keep: int) -> None:
        """Drop the logs of the oldest finished jobs beyond ``keep``."""
        with self.lock():
            finished = [j for j in self.jobs() if j["state"] in TERMINAL]
            for job in finished[:-keep] if keep else finished:
                shutil.rmtree(self.job_dir(job["id"]), ignore_errors=True)

    # -- events ------------------------------------------------------------

    def emit(self, job_id: int, ev: str, **data) -> None:
        line = json.dumps({"ev": ev, "t": round(time.time(), 1), **data}) + "\n"
        fd = os.open(self.events_path(job_id), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, line.encode())
        finally:
            os.close(fd)

    def finish(self, job_id: int, state: str, **fields) -> dict:
        job = self.update(job_id, state=state, finished=time.time(), **fields)
        with contextlib.suppress(OSError):  # followers notice the state without it
            self.emit(
                job_id, "end", state=state,
                error=job.get("error"), artifact=job.get("artifact"),
            )
        return job

    # -- cancellation and pause ---------------------------------------------

    def request_cancel(self, job_id: int, by: str) -> str:
        """Cancel a job. Returns the state the job was in."""
        with self.lock():
            job = self.load(job_id)
            if job["state"] == QUEUED:
                self.finish(job_id, CANCELLED, cancelled_by=by)
            elif job["state"] == RUNNING:
                (self.job_dir(job_id) / "cancel").write_text(by)
            return job["state"]

    def cancel_requested(self, job_id: int) -> str | None:
        try:
            return (self.job_dir(job_id) / "cancel").read_text() or "unknown"
        except FileNotFoundError:
            return None

    def paused(self) -> dict | None:
        return read_json(self.root / "paused")

    def set_paused(self, by: str, reason: str = "") -> None:
        with self.lock():
            write_json_atomic(self.root / "paused",
                              {"by": by, "reason": reason, "since": time.time()})

    def clear_paused(self) -> None:
        with self.lock():
            (self.root / "paused").unlink(missing_ok=True)
