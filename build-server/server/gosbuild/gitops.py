"""Git operations on a single project of the tree."""

from __future__ import annotations

import json
import os
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote

from .changes import Change
from .context import Context, StepError
from .manifest import Project

# History depths tried, in order, until a change can be merged. The tree is a
# depth-1 checkout, so both sides have to be deepened to find a common base.
DEPTHS = (50, 500, 3000)

# Seconds to wait before asking again which branch a pull request targets.
LOOKUP_DELAYS = (2, 5)

_IDENTITY = {
    "GIT_AUTHOR_NAME": "gosbuild", "GIT_AUTHOR_EMAIL": "gosbuild@localhost",
    "GIT_COMMITTER_NAME": "gosbuild", "GIT_COMMITTER_EMAIL": "gosbuild@localhost",
}


def git(wd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C", **_IDENTITY)
    proc = subprocess.run(["git", "-C", str(wd), *args], env=env, text=True,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, errors="replace")
    if check and proc.returncode != 0:
        raise StepError(f"git {args[0]} failed in {wd}", detail=proc.stdout.strip())
    return proc


def rev_parse(wd: Path, rev: str) -> str | None:
    proc = git(wd, "rev-parse", "--verify", "-q", rev + "^{commit}", check=False)
    return proc.stdout.strip() if proc.returncode == 0 else None


def head(wd: Path) -> str:
    return git(wd, "rev-parse", "HEAD").stdout.strip()


def is_shallow(wd: Path) -> bool:
    return git(wd, "rev-parse", "--is-shallow-repository").stdout.strip() == "true"


def is_ancestor(wd: Path, ancestor: str, descendant: str) -> bool:
    return git(wd, "merge-base", "--is-ancestor", ancestor, descendant, check=False).returncode == 0


def have_merge_base(wd: Path, a: str, b: str) -> bool:
    return git(wd, "merge-base", a, b, check=False).returncode == 0


# -- reset -------------------------------------------------------------------

def _abort_operations(wd: Path, git_dir: Path) -> None:
    for marker, args in (
        ("MERGE_HEAD", ("merge", "--abort")),
        ("CHERRY_PICK_HEAD", ("cherry-pick", "--abort")),
        ("REVERT_HEAD", ("revert", "--abort")),
        ("rebase-merge", ("rebase", "--abort")),
        ("rebase-apply", ("rebase", "--abort")),
    ):
        if (git_dir / marker).exists():
            git(wd, *args, check=False)


def reset_project(wd: Path, excludes: list[str] = ()) -> bool:
    """Throw away every local modification. Returns True if there was any.

    ``excludes`` are untracked files/directories (relative to the project) to
    keep. Ignored files are always kept: they are caches, not source.
    """
    git_dir = Path(git(wd, "rev-parse", "--absolute-git-dir").stdout.strip())
    for lock in ("index.lock", "shallow.lock", "HEAD.lock"):
        # Nothing else touches the tree while the worker holds it, so a lock
        # file can only be left over from a killed git.
        try:
            os.unlink(git_dir / lock)
        except FileNotFoundError:
            pass
    _abort_operations(wd, git_dir)
    status = git(wd, "status", "--porcelain", "--untracked-files=normal").stdout.splitlines()
    keep = {e.rstrip("/") for e in excludes}
    dirty = [line for line in status
             if not (line.startswith("??") and line[3:].strip('"').rstrip("/") in keep)]
    if not dirty:
        return False
    git(wd, "reset", "--hard", "-q")
    clean = ["clean", "-fdq"]
    for e in excludes:
        clean += ["-e", "/" + e.strip("/")]
    git(wd, *clean)
    return True


def checkout_detached(wd: Path, sha: str) -> None:
    git(wd, "checkout", "-q", "--detach", "--force", sha)


# -- applying changes ---------------------------------------------------------

def _fetch(ctx: Context, wd: Path, url: str, ref: str, depth: int | None, what: str) -> str:
    cmd = ["git", "-C", wd, "fetch", "--no-tags", "--force"]
    if depth:
        cmd.append(f"--depth={depth}")
    cmd += [url, ref]
    res = ctx.run(cmd, check=False, env=ctx.env({"LC_ALL": "C"}))
    if res.rc != 0:
        text = res.text.lower()
        if "couldn't find remote ref" in text or "not our ref" in text or "no such remote ref" in text:
            raise StepError(f"{what} was not found in {url}",
                            hint="Check the link. Deleted branches and commits that were "
                                 "force-pushed away can no longer be fetched.")
        if "repository not found" in text or "authentication failed" in text or "could not read" in text:
            raise StepError(f"cannot access {url}",
                            hint="The repository does not exist or is private; the build "
                                 "server can only read public repositories.")
        raise StepError(f"fetching {what} from {url} failed", detail=res.text[-3000:])
    return head_of_fetch(wd)


def head_of_fetch(wd: Path) -> str:
    return git(wd, "rev-parse", "FETCH_HEAD").stdout.strip()


def _resolve_target(ctx: Context, wd: Path, url: str, change: Change, depth: int | None,
                    last: bool) -> str | None:
    """Fetch the change and return the commit to apply, or None to deepen."""
    if change.kind == "pr" and change.sha:
        pr_head = _fetch(ctx, wd, url, change.ref, depth, change.label)
        sha = rev_parse(wd, change.sha)
        if sha and is_ancestor(wd, sha, pr_head):
            return sha
        if last:
            raise StepError(
                f"commit {change.sha[:12]} is not part of {change.owner}/{change.repo} "
                f"#{change.number}",
                hint="The pull request was probably force-pushed since the link was copied.")
        return None
    return _fetch(ctx, wd, url, change.ref, depth, change.label)


def pr_target_branch(ctx: Context, change: Change) -> str | None:
    """The branch a pull request was opened against.

    None if the change is not a pull request or its host has no known API.
    A failed lookup is an error: the build would silently get the wrong sources.
    """
    if change.kind != "pr":
        return None
    template = ctx.cfg.pr_api.get(change.host)
    if not template:
        ctx.msg(f"cannot look up on {change.host} which branch {change.label} targets; "
                "assuming the branch the OS is built from", "warn")
        return None
    # GitLab's {owner}%2F{repo} must stay a single path segment even for subgroups.
    url = template.format(owner=quote(change.owner, safe=""), repo=quote(change.repo, safe=""),
                          number=change.number)
    req = urllib.request.Request(url, headers={"User-Agent": "gosbuild",
                                               "Accept": "application/json"})
    for delay in (*LOOKUP_DELAYS, None):
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.load(resp)
            branch = data.get("target_branch") or (data.get("base") or {}).get("ref")
            if not isinstance(branch, str) or not branch:
                raise ValueError("no target branch in the reply")
            return branch
        except Exception as e:
            ctx.log(f"[gosbuild] looking up the target branch of {change.label} failed: {e}")
            # Asking again right away does not help against a rate limit or a missing page.
            refused = isinstance(e, urllib.error.HTTPError) and e.code < 500
            if refused or delay is None:
                raise StepError(
                    f"could not find out which branch {change.label} targets",
                    detail=f"{change.host}: {e}",
                    hint="Try again later, or build the change exactly as it is with "
                         "--as-is.") from None
            ctx.sleep(delay)


def _other_base(ctx: Context, project: Project, change: Change) -> str | None:
    """The branch to build the project from when the pull request targets
    another branch than the one the OS is built from (for example an app
    developed on ``main`` and released to the OS branch from time to time).
    Merging such a change into the OS branch would drag the whole other
    branch along and usually conflicts."""
    revision = project.revision
    if ctx.job.get("base") or revision.startswith("refs/tags/"):
        return None
    target = pr_target_branch(ctx, change)
    if not target or target == revision.removeprefix("refs/heads/"):
        return None
    return target


def apply_change(ctx: Context, tree: Path, project: Project, change: Change,
                 as_is: bool = False, fresh: bool = True) -> dict:
    """Apply one change to its project on top of the current HEAD.

    ``fresh`` is False when an earlier change of the job already modified the
    project; its base is then left alone.
    """
    wd = tree / project.path
    url = ctx.cfg.rewrite_url(change.clone_url)
    before = head(wd)
    shallow = is_shallow(wd)
    base_url, base_ref = project.url, project.revision
    switched = ""
    if fresh and not as_is:
        other = _other_base(ctx, project, change)
        if other:
            base_url, base_ref = url, f"refs/heads/{other}"
            tip = _fetch(ctx, wd, base_url, base_ref, DEPTHS[0] if shallow else None,
                         f"branch {other}")
            checkout_detached(wd, tip)
            before = tip
            switched = f" (on branch {other}, which the change targets, instead of " \
                       f"{project.revision.removeprefix('refs/heads/')})"
            ctx.msg(f"{change.label} targets branch {other}: building {project.path} from "
                    f"{other} instead of {project.revision.removeprefix('refs/heads/')}", "warn")
    depths: tuple = DEPTHS if shallow else (None,)
    if change.pick and shallow:
        depths = (2, *DEPTHS)  # a cherry-pick only needs the commit and its parent

    target = None
    applicable = False
    for i, depth in enumerate(depths):
        ctx.check()
        last = i == len(depths) - 1
        target = _resolve_target(ctx, wd, url, change, depth, last=last)
        if target is None:
            continue
        # Each further exact checkout must preserve every earlier one in this project.
        if as_is and not fresh and not is_ancestor(wd, before, target):
            if not last and is_shallow(wd):
                continue
            raise StepError(
                f"cannot verify that {change.label} includes the earlier revision "
                f"{before[:12]} of {project.path} with --as-is",
                hint="List related revisions oldest first, or omit --as-is to combine changes.")
        if as_is:
            applicable = True
        elif change.pick:
            applicable = rev_parse(wd, target + "^") is not None
        elif is_ancestor(wd, "HEAD", target) or have_merge_base(wd, "HEAD", target):
            applicable = True
        else:
            # The change forked from an older commit of the base branch than
            # the checkout has history for: deepen the base side as well.
            cmd = ["git", "-C", wd, "fetch", "--no-tags"]
            if depth:
                cmd.append(f"--depth={depth}")
            ctx.run([*cmd, base_url, base_ref],
                    what=f"fetching history of {project.path}")
            if rev_parse(wd, "HEAD") != before:  # cannot happen; never build a moved base
                raise StepError(f"{project.path} changed while applying {change.label}")
            applicable = have_merge_base(wd, "HEAD", target)
        if applicable:
            break
    if not applicable:
        raise StepError(
            f"{change.label} has no recent common history with {project.path} "
            f"({project.revision})",
            hint="The change is based on a very old or unrelated state. Rebase it onto the "
                 "current branch, or build it exactly as it is with --as-is.")

    if as_is:
        checkout_detached(wd, target)
        mode = "checked out as is"
    elif change.pick:
        parents = git(wd, "rev-list", "--parents", "-n", "1", target).stdout.split()
        if len(parents) > 2:
            raise StepError(f"{change.label} is a merge commit and cannot be applied on its own",
                            hint="Link to the pull request or the branch instead.")
        proc = git(wd, "cherry-pick", "--allow-empty", "--keep-redundant-commits", target,
                   check=False)
        if proc.returncode != 0:
            _conflict(wd, project, change, proc.stdout, "cherry-pick")
        mode = "cherry-picked"
    else:
        proc = git(wd, "merge", "--no-edit", "-m", f"gosbuild: merge {change.label}", target,
                   check=False)
        if proc.returncode != 0:
            _conflict(wd, project, change, proc.stdout, "merge")
        mode = "fast-forwarded" if head(wd) == target else "merged"

    result = {"change": change.raw, "label": change.label, "project": project.path,
              "sha": target, "base": before, "head": head(wd), "mode": mode + switched}
    ctx.msg(f"{project.path}: {mode} {change.label} ({target[:12]}) onto {before[:12]}{switched}")
    return result


def _conflict(wd: Path, project: Project, change: Change, output: str, op: str) -> None:
    files = git(wd, "diff", "--name-only", "--diff-filter=U", check=False).stdout.split("\n")
    files = [f for f in files if f]
    git(wd, op, "--abort", check=False)
    git(wd, "reset", "--hard", "-q", check=False)
    if files:
        shown = "\n".join("  " + f for f in files[:30])
        more = f"\n  ... and {len(files) - 30} more" if len(files) > 30 else ""
        raise StepError(
            f"{change.label} conflicts with the current state of {project.path}",
            detail=f"Conflicting files:\n{shown}{more}",
            hint="Rebase the change onto the current branch (or onto the other changes of "
                 "this build), or build it exactly as it is with --as-is.")
    raise StepError(f"{change.label} could not be applied to {project.path}",
                    detail=output.strip()[-3000:])
