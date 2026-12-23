"""The steps of a build job.

A job is a fixed sequence of steps over a shared tree::

    reset -> sync -> apply changes -> disk guard -> pre-build -> build -> package
    and, whatever happened, restore the tree to its default state.

Extension points for things the OS build does not cover by itself (kernel,
prebuilt apps): add a function to PRE_BUILD_STEPS. Each receives the job
context and the resolved target and runs after the changes are applied.
"""

from __future__ import annotations

import time
import traceback

from . import adevtool, build, disk, gitops, manifest, package, targets, tree
from .changes import Change
from .config import Config
from .context import Cancelled, Context, StepError
from .store import CANCELLED, DONE, FAILED, Store
from .targets import Target


def step_vendor_files(ctx: Context, target: Target) -> None:
    if target.kind == "device":
        ctx.phase("vendor", f"Preparing vendor files for {target.name} (adevtool)")
        adevtool.ensure_vendor_module(ctx, target.name)


PRE_BUILD_STEPS = [step_vendor_files]


def _apply_changes(ctx: Context, job: dict) -> None:
    changes = [Change.from_json(c) for c in job["changes"]]
    if not changes:
        return
    ctx.phase("apply", f"Applying {len(changes)} change(s)")
    cfg = ctx.cfg
    mf = manifest.load(cfg.tree)
    touched: dict[str, str] = {}
    applied = []
    for change in changes:
        try:
            project = mf.find(change.repo, change.owner, change.path)
        except manifest.ManifestError as e:
            raise StepError(str(e)) from None
        wd = cfg.tree / project.path
        fresh = project.path not in touched
        if fresh:
            touched[project.path] = gitops.head(wd)
            ctx.update_job(touched=touched)  # recorded before the project is modified
        applied.append(gitops.apply_change(ctx, cfg.tree, project, change,
                                           job.get("as_is", False), fresh))
        ctx.update_job(applied=applied)


def _run_steps(ctx: Context, target: Target) -> None:
    cfg, job = ctx.cfg, ctx.job
    out_dir = cfg.out_dir(target.product, job["variant"])

    ctx.phase("reset", "Resetting the source tree to its default state")
    disk.purge_trash(cfg)
    reset = tree.reset_all(ctx)
    if reset:
        ctx.msg(f"Discarded leftover modifications in {len(reset)} project(s)")

    base = job.get("base")
    if base:
        ctx.phase("sync", f"Syncing sources to release {base}")
    else:
        ctx.phase("sync", f"Syncing sources to the latest state of {cfg.manifest_branch}")
    tree.switch_manifest(ctx, base)
    tree.sync(ctx)

    ctx.phase("validate", f"Checking build target {target.name}")
    try:
        targets.validate(cfg, target)
    except targets.TargetError as e:
        raise StepError(str(e)) from None
    _apply_changes(ctx, job)

    ctx.phase("disk", "Checking disk space")
    if job.get("clean") and out_dir.exists():
        ctx.msg(f"Deleting previous build output {out_dir.name} (--clean)")
        disk.delete_dir(ctx, out_dir)
    disk.ensure_space(ctx, out_dir)
    disk.mark_used(out_dir, target.product, job["variant"], job["id"])
    ctx.msg(f"{disk.free_gb(cfg.out_base):.0f} GiB free; build output: {out_dir.name}"
            + ("" if (out_dir / "soong").exists() else " (first build for this target: full build)"))

    for step in PRE_BUILD_STEPS:
        step(ctx, target)

    number = build.build_number(job["id"]) if cfg.stamp_build_number else None
    ctx.update_job(build_number=number, out_dir=str(out_dir))
    ctx.phase("build", f"Building {target.product} {job['variant']}")
    with disk.Watchdog(ctx, out_dir):
        build.run_build(ctx, target, job["variant"], out_dir, number, int(time.time()))
    disk.mark_used(out_dir, target.product, job["variant"], job["id"], complete=True)

    ctx.phase("package", "Packaging the images")
    artifact = package.package(ctx, target, build.product_out(out_dir, target))
    ctx.update_job(artifact=artifact)
    ctx.msg(f"Artifact: {artifact['name']} ({artifact['size'] / 1024**3:.2f} GiB)")


def run_job(cfg: Config, store: Store, job: dict, cgroup=None, stopping=None) -> dict:
    """Run a claimed job to completion.

    Raises only when the result cannot be recorded even after making room for it.
    """
    ctx = Context(cfg, store, job, store.log_path(job["id"]), cgroup=cgroup, stopping=stopping)
    state, error = DONE, None
    try:
        target = Target(job["target"], job["product"], job["kind"])
        ctx.log(f"[gosbuild] job {job['id']} for {job['user']}: {job['target']} {job['variant']}")
        tree.dirty_marker(ctx).write_text(str(job["id"]))
        _run_steps(ctx, target)
    except Cancelled as e:
        state = CANCELLED
        ctx.log(f"[gosbuild] cancelled by {e}")
    except StepError as e:
        state = FAILED
        error = {"phase": ctx.job.get("phase"), "phase_title": ctx.job.get("phase_title"),
                 "summary": e.summary, "detail": e.detail, "hint": e.hint}
        ctx.log(f"[gosbuild] FAILED: {e.summary}\n{e.detail}")
    except Exception:
        state = FAILED
        ctx.log("[gosbuild] internal error:\n" + traceback.format_exc())
        error = {"phase": ctx.job.get("phase"), "phase_title": ctx.job.get("phase_title"),
                 "summary": "internal error in the build service",
                 "detail": traceback.format_exc(limit=3),
                 "hint": "This is a bug in gosbuild; tell the server administrator."}

    # Restoring must not be interrupted by the cancellation that ended the job.
    ctx.shielded = True
    try:
        ctx.kill_stragglers()
        ctx.phase("restore", "Restoring the source tree to its default state")
        tree.restore(ctx, ctx.job.get("touched") or {})
    except Exception as e:
        # The next job (and the worker on start) resets the tree again, so
        # this is not fatal, but it must be visible.
        ctx.log("[gosbuild] restore failed:\n" + traceback.format_exc())
        ctx.msg(f"Could not restore the source tree: {e}. It will be reset before the "
                "next build.", "warn")
    finally:
        ctx.kill_stragglers()

    fields = {"error": error, "phase": None, "phase_title": None, "progress": None}
    job = disk.write_state(ctx, lambda: store.finish(job["id"], state, **fields))
    ctx.close()
    return job
