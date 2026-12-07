"""Disk guard: per-target out directories with least-recently-used eviction.

Every ordered (target, variant) pair gets its own out directory, created on
first use. When free space runs low the out directory that was used longest
ago is deleted, never the one of the running job.
"""

from __future__ import annotations

import os
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from . import adevtool
from .config import Config
from .context import Context, StepError
from .store import read_json, write_json_atomic

MARKER = ".gosbuild-out.json"
GIB = 1024 ** 3


def free_gb(path: Path) -> float:
    path = Path(path)
    while not path.exists():
        path = path.parent
    return shutil.disk_usage(path).free / GIB


@dataclass
class OutDir:
    path: Path
    product: str
    variant: str
    last_used: float
    complete: bool

    @property
    def name(self) -> str:
        return self.path.name


def list_out_dirs(cfg: Config) -> list[OutDir]:
    """Out directories, least recently used first."""
    result = []
    try:
        entries = sorted(cfg.out_base.iterdir())
    except FileNotFoundError:
        return []
    for path in entries:
        if not path.is_dir() or path.name.startswith("."):
            continue
        meta = read_json(path / MARKER, {})
        product, _, variant = path.name.rpartition("-")
        result.append(OutDir(
            path=path, product=meta.get("product", product), variant=meta.get("variant", variant),
            last_used=meta.get("last_used") or path.stat().st_mtime,
            complete=bool(meta.get("complete")),
        ))
    return sorted(result, key=lambda o: o.last_used)


def mark_used(path: Path, product: str, variant: str, job_id: int,
              complete: bool | None = None) -> None:
    path.mkdir(parents=True, exist_ok=True)
    meta = read_json(path / MARKER, {})
    meta.update(product=product, variant=variant, last_used=time.time(), last_job=job_id)
    if complete is not None:
        meta["complete"] = complete
    write_json_atomic(path / MARKER, meta)


def pick_victim(dirs: list[OutDir], protect: Path | None) -> OutDir | None:
    for out in dirs:  # already ordered oldest first
        if protect is None or out.path != protect:
            return out
    return None


def delete_dir(ctx: Context, path: Path) -> None:
    """Delete a big directory. Renamed first so a half-deleted dir is never reused."""
    trash = path.with_name(f".trash-{path.name}-{int(time.time())}")
    os.rename(path, trash)
    ctx.run(["rm", "-rf", "--", trash], what=f"deleting {path}", quiet=True)


def purge_trash(cfg: Config) -> None:
    try:
        entries = list(cfg.out_base.iterdir())
    except FileNotFoundError:
        return
    for path in entries:
        if path.name.startswith(".trash-"):
            shutil.rmtree(path, ignore_errors=True)


def evict_one(ctx: Context, protect: Path | None) -> bool:
    """Delete the least recently used out directory. False if none is left."""
    cfg = ctx.cfg
    victim = pick_victim(list_out_dirs(cfg), protect)
    if victim is None:
        return False
    before = free_gb(cfg.out_base)
    age_days = (time.time() - victim.last_used) / 86400
    ctx.msg(f"Low disk space: deleting the least recently used build output "
            f"{victim.name} (last used {age_days:.1f} days ago)", "warn")
    delete_dir(ctx, victim.path)
    remaining = {o.product for o in list_out_dirs(cfg)}
    if victim.product not in remaining and victim.product not in cfg.emulators.values():
        adevtool.forget_device(ctx, victim.product)
    ctx.msg(f"Freed {free_gb(cfg.out_base) - before:.0f} GiB, "
            f"{free_gb(cfg.out_base):.0f} GiB free now")
    return True


def ensure_space(ctx: Context, out_dir: Path) -> None:
    """Make room for a build into ``out_dir`` before it starts."""
    cfg = ctx.cfg
    meta = read_json(out_dir / MARKER, {})
    need = cfg.min_free_incremental_gb if meta.get("complete") else cfg.min_free_new_gb
    while free_gb(cfg.out_base) < need:
        ctx.check()
        if not evict_one(ctx, protect=out_dir):
            raise StepError(
                f"not enough disk space on the build server: {free_gb(cfg.out_base):.0f} GiB "
                f"free, {need:.0f} GiB needed, and no other build output is left to delete",
                hint="Ask the server administrator to free up space.")


class Watchdog:
    """Evicts old build outputs while a build runs; aborts the job as a last resort."""

    def __init__(self, ctx: Context, out_dir: Path, interval: float = 30.0):
        self.ctx = ctx
        self.out_dir = out_dir
        self.interval = interval
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="disk-watchdog", daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join()

    def _run(self) -> None:
        cfg = self.ctx.cfg
        while not self._stop.wait(self.interval):
            try:
                free = free_gb(cfg.out_base)
                if free >= cfg.critical_free_gb:
                    continue
                if evict_one(self.ctx, protect=self.out_dir):
                    continue
                if free < cfg.abort_free_gb and self.ctx.abort_reason is None:
                    self.ctx.abort_reason = StepError(
                        f"the build server ran out of disk space ({free:.1f} GiB free) and "
                        "no other build output is left to delete",
                        hint="Ask the server administrator to free up space.")
            except Exception as e:  # the watchdog must never take the job down
                self.ctx.log(f"[gosbuild] disk watchdog error: {e!r}")
