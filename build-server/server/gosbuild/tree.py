"""Whole-tree operations: reset to the default state, sync, restore."""

from __future__ import annotations

import concurrent.futures
import re
import time
from pathlib import Path

from . import gitops, manifest
from .context import Context, StepError

_SYNC_PROGRESS = re.compile(r"^(Fetching|Syncing|Checking out|Updating files)[^:]*:\s+(\d+)% \((\d+)/(\d+)\)")


def dirty_marker(ctx: Context) -> Path:
    """Present from the moment a job touches the tree until it is restored."""
    return ctx.cfg.state_dir / "tree-dirty"


def base_marker(ctx: Context) -> Path:
    """Present while the manifest is switched to a release tag."""
    return ctx.cfg.state_dir / "manifest-switched"


def reset_all(ctx: Context) -> list[str]:
    """Drop local modifications in every project. Returns the paths reset."""
    tree = ctx.cfg.tree
    projects = manifest.load(tree).projects
    excludes = ctx.cfg.clean_excludes

    def one(project) -> str | None:
        wd = tree / project.path
        if not (wd / ".git").exists():
            return None  # not checked out yet; sync will create it
        return project.path if gitops.reset_project(wd, excludes.get(project.path, ())) else None

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        reset = sorted(p for p in pool.map(one, projects) if p)
    for path in reset:
        ctx.log(f"[gosbuild] discarded local modifications in {path}")
    return reset


def _repo(ctx: Context, *args: str, what: str, check: bool = True):
    def on_line(line: str) -> None:
        m = _SYNC_PROGRESS.match(line)
        if m:
            ctx.progress(int(m.group(2)), int(m.group(3)), int(m.group(4)), m.group(1))
    return ctx.run([ctx.cfg.repo_cmd, *args], cwd=ctx.cfg.tree, on_line=on_line,
                   what=what, check=check)


def sync(ctx: Context, local: bool = False) -> None:
    """Bring every project to the revision the manifest asks for, detached."""
    args = ["sync", "-c", "-d", "--no-tags", "--no-clone-bundle", "--force-sync",
            f"-j{ctx.cfg.sync_jobs}"]
    if local:
        args.append("-l")
    attempts = 1 if local else max(1, ctx.cfg.sync_retries)
    for attempt in range(1, attempts + 1):
        res = _repo(ctx, *args, what="repo sync", check=False)
        if res.rc == 0:
            return
        if attempt < attempts:
            delay = 15 * attempt
            ctx.msg(f"repo sync failed (attempt {attempt} of {attempts}), retrying in {delay}s",
                    "warn")
            deadline = time.monotonic() + delay
            while time.monotonic() < deadline:
                ctx.check()
                time.sleep(1)
    raise StepError("repo sync failed", detail="\n".join(res.tail[-40:]),
                    hint="This is usually a network problem or an outage of the source "
                         "hosting. Try again later.")


def switch_manifest(ctx: Context, tag: str | None) -> None:
    """Point the manifest at a release tag, or back at the default branch."""
    if tag:
        base_marker(ctx).write_text(tag)
        res = _repo(ctx, "init", "-b", f"refs/tags/{tag}", what="repo init", check=False)
        if res.rc != 0:
            raise StepError(f"cannot switch the sources to release {tag}",
                            detail="\n".join(res.tail[-20:]),
                            hint="Check that the release tag exists.")
    else:
        _repo(ctx, "init", "-b", ctx.cfg.manifest_branch, what="repo init")
        base_marker(ctx).unlink(missing_ok=True)


def restore(ctx: Context, touched: dict[str, str]) -> None:
    """Return the tree to the default state after a job.

    ``touched`` maps the projects the job modified to their original commits.
    """
    tree = ctx.cfg.tree
    for path, sha in touched.items():
        wd = tree / path
        gitops.reset_project(wd, ctx.cfg.clean_excludes.get(path, ()))
        gitops.checkout_detached(wd, sha)
    reset_all(ctx)
    if base_marker(ctx).exists():
        switch_manifest(ctx, None)
        sync(ctx)
    else:
        wrong = [path for path, sha in touched.items() if gitops.head(tree / path) != sha]
        if wrong:
            raise StepError("could not restore " + ", ".join(wrong))
    dirty_marker(ctx).unlink(missing_ok=True)


def recover(ctx: Context) -> None:
    """Bring the tree back to the default state after an unclean shutdown."""
    reset_all(ctx)
    if base_marker(ctx).exists():
        switch_manifest(ctx, None)
        sync(ctx)
    else:
        try:
            sync(ctx, local=True)
        except StepError:
            sync(ctx)
    dirty_marker(ctx).unlink(missing_ok=True)
