"""Package the build output into the file the tester downloads."""

from __future__ import annotations

import hashlib
import shutil
import time
import zipfile
from pathlib import Path

from . import disk
from .context import Context, StepError
from .store import TERMINAL
from .targets import Target

EMULATOR_ZIP = "sdk-repo-linux-system-images.zip"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(4 * 1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def build_info(job: dict) -> str:
    lines = [
        f"gosbuild job:  {job['id']}",
        f"requested by:  {job['user']}",
        f"target:        {job['target']} ({job['product']}-{job['variant']})",
        f"base:          {job.get('base') or 'latest sources'}",
        f"build number:  {job.get('build_number') or 'default'}",
        f"built:         {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}",
        "",
        "changes:" if job.get("applied") else "changes: none",
    ]
    for a in job.get("applied", []):
        lines.append(f"  {a['change']}")
        lines.append(f"    {a['project']}: {a['mode']} {a['sha']} onto {a['base']}")
    return "\n".join(lines) + "\n"


def fastboot_files(out: Path) -> list[Path]:
    """What ``fastboot flashall`` reads from $ANDROID_PRODUCT_OUT."""
    files = sorted(out.glob("*.img"))
    files += [p for p in (out / "android-info.txt", out / "fastboot-info.txt") if p.exists()]
    return files


def _zip(ctx: Context, dest: Path, root: Path, files: list[Path], extra: dict[str, str]) -> None:
    soong_zip = ctx.cfg.tree / "prebuilts/build-tools/linux-x86/bin/soong_zip"
    staging = dest.with_name(dest.name + ".extra")
    staging.mkdir()
    try:
        for name, text in extra.items():
            (staging / name).write_text(text)
        if soong_zip.exists():
            listing = staging.with_name(dest.name + ".list")
            listing.write_text("".join(f"{f}\n" for f in files))
            try:
                ctx.run([soong_zip, "-o", dest, "-L", "1", "-C", root, "-l", listing,
                         "-C", staging, *sum((["-f", staging / n] for n in extra), [])],
                        what="packaging the images")
            finally:
                listing.unlink(missing_ok=True)
        else:
            with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED, compresslevel=1,
                                 allowZip64=True) as z:
                for f in files:
                    ctx.check()
                    z.write(f, f.relative_to(root).as_posix())
                for name in extra:
                    z.write(staging / name, name)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def expire_artifacts(ctx: Context, keep_job: int) -> None:
    """Drop the oldest artifacts beyond the retention limits."""
    cfg, store = ctx.cfg, ctx.store
    cfg.artifacts_dir.mkdir(parents=True, exist_ok=True)
    dirs = sorted((int(p.name), p) for p in cfg.artifacts_dir.iterdir()
                  if p.is_dir() and p.name.isdigit() and int(p.name) != keep_job)
    while dirs and (len(dirs) >= cfg.artifacts_keep
                    or disk.free_gb(cfg.artifacts_dir) < cfg.artifacts_min_free_gb):
        job_id, path = dirs.pop(0)
        shutil.rmtree(path, ignore_errors=True)
        job = store.load(job_id)
        if job and job["state"] in TERMINAL and job.get("artifact"):
            store.update(job_id, artifact={**job["artifact"], "expired": True})
        ctx.log(f"[gosbuild] expired the artifact of job {job_id}")
    if disk.free_gb(cfg.artifacts_dir) < cfg.artifacts_min_free_gb:
        raise StepError(
            f"not enough disk space for the build artifact "
            f"({disk.free_gb(cfg.artifacts_dir):.0f} GiB free in {cfg.artifacts_dir})",
            hint="Ask the server administrator to free up space.")


def package(ctx: Context, target: Target, out: Path) -> dict:
    job = ctx.job
    expire_artifacts(ctx, job["id"])
    dest_dir = ctx.cfg.artifacts_dir / str(job["id"])
    shutil.rmtree(dest_dir, ignore_errors=True)
    dest_dir.mkdir(parents=True)
    stamp = time.strftime("%Y%m%d-%H%M", time.gmtime())
    name = f"gos-{job['target']}-{job['variant']}-job{job['id']}-{stamp}.zip"
    dest = dest_dir / name
    info = build_info(job)
    (dest_dir / "BUILD_INFO.txt").write_text(info)

    if target.kind == "emulator":
        source = out / EMULATOR_ZIP
        if not source.exists():
            raise StepError(f"the build did not produce {EMULATOR_ZIP}")
        ctx.run(["cp", "--", source, dest], what="copying the emulator image")
        kind = "emulator-system-image"
    else:
        files = fastboot_files(out)
        names = {f.name for f in files}
        if "android-info.txt" not in names or not any(n.endswith(".img") for n in names):
            raise StepError(f"the build did not produce flashable images in {out}")
        _zip(ctx, dest, out, files, {"BUILD_INFO.txt": info})
        kind = "fastboot-images"

    ctx.msg("Computing checksum")
    artifact = {"name": name, "size": dest.stat().st_size, "sha256": sha256_file(dest),
                "kind": kind}
    return artifact
