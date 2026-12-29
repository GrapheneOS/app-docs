"""The build worker: runs queued jobs one at a time."""

from __future__ import annotations

import fcntl
import os
import signal
import sys
import time
import traceback
from pathlib import Path

from . import __version__, config, disk, package, pipeline, tree
from .context import Context
from .store import FAILED, RUNNING, Store

POLL = 2.0


def log(text: str) -> None:
    print(text, flush=True)


def job_cgroup() -> Path | None:
    """A child cgroup for job processes, so leftovers can be killed reliably.

    Needs a delegated cgroup (``Delegate=yes`` in the systemd unit), which is
    announced by GOSBUILD_USE_CGROUP=1. Without it the worker still works and
    falls back to killing process groups.
    """
    if os.environ.get("GOSBUILD_USE_CGROUP") != "1":
        return None
    try:
        for line in Path("/proc/self/cgroup").read_text().splitlines():
            if line.startswith("0::"):
                path = Path("/sys/fs/cgroup") / line[3:].lstrip("/") / "job"
                path.mkdir(exist_ok=True)
                if not os.access(path / "cgroup.procs", os.W_OK):
                    return None
                return path
    except OSError as e:
        log(f"cannot set up the job cgroup: {e}")
    return None


def recover(ctx: Context) -> None:
    """Clean up after a worker that died in the middle of a job."""
    store = ctx.store
    ctx.kill_stragglers()
    # First of all: the disk may be too full to record anything.
    disk.purge_trash(ctx.cfg)
    package.purge_staging(ctx.cfg)
    for job in store.jobs():
        if job["state"] == RUNNING:
            log(f"job {job['id']} was running when the service stopped: marking it failed")
            error = {"phase": job.get("phase"), "phase_title": job.get("phase_title"),
                     "summary": "the build service was restarted while the job was running",
                     "detail": "", "hint": "Submit the job again."}
            disk.write_state(ctx, lambda: store.finish(
                job["id"], FAILED, phase=None, phase_title=None, progress=None, error=error))
    try:
        if tree.dirty_marker(ctx).exists() or tree.base_marker(ctx).exists():
            log("the source tree was left modified: restoring it")
            ctx.log(f"\n===== [{time.strftime('%Y-%m-%d %H:%M:%S')}] recovery =====")
            tree.recover(ctx)
            log("source tree restored")
    except Exception:
        # Every job resets and syncs the tree before it builds, so go on.
        log("could not restore the source tree:\n" + traceback.format_exc())


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    cfg = config.load(argv[0] if argv else None)
    store = Store(cfg.state_dir)
    store.init_dirs()
    cfg.out_base.mkdir(parents=True, exist_ok=True)
    cfg.artifacts_dir.mkdir(parents=True, exist_ok=True)

    single = os.open(cfg.state_dir / "worker.lock", os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(single, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("another gosbuild worker is already running")
        return 1

    stop = {"flag": False}

    def on_signal(signum, frame):
        log(f"received signal {signum}: stopping")
        stop["flag"] = True

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    stopping = lambda: stop["flag"]  # noqa: E731

    cgroup = job_cgroup()
    log(f"gosbuild worker {__version__}: tree {cfg.tree}, state {cfg.state_dir}, "
        f"job cgroup {cgroup or 'not used'}")
    ctx = Context(cfg, store, None, cfg.state_dir / "recovery.log", cgroup=cgroup)
    recover(ctx)

    while not stop["flag"]:
        job = disk.write_state(ctx, store.claim_next)
        if job is None:
            time.sleep(POLL)
            continue
        log(f"job {job['id']} ({job['user']}: {job['target']} {job['variant']}) started")
        job = pipeline.run_job(cfg, store, job, cgroup=cgroup, stopping=stopping)
        log(f"job {job['id']} finished: {job['state']}")
        try:
            store.prune(cfg.jobs_keep)
        except Exception:
            log("prune failed:\n" + traceback.format_exc())
    log("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
