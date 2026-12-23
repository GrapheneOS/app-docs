"""Parsing of the change links testers pass on the command line.

Supported forms (GitHub; GitLab equivalents are accepted too):

    https://github.com/O/R/pull/N                  the whole PR
    https://github.com/O/R/pull/N/changes/SHA      the PR up to and including SHA
    https://github.com/O/R/pull/N/commits/SHA      same
    https://github.com/O/R/commit/SHA              that single commit (cherry-pick)
    https://github.com/O/R/tree/BRANCH             a branch
    https://github.com/O/R/compare/BASE...BRANCH   a branch

A link may be prefixed with ``<tree path>=`` to say which project of the tree
it applies to when the repository name does not identify it.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from urllib.parse import unquote, urlsplit

_HEX = re.compile(r"^[0-9a-fA-F]{7,40}$")
_FULL_SHA = re.compile(r"^[0-9a-fA-F]{40}$")
_OVERRIDE = re.compile(r"^([A-Za-z0-9_.\-/]+)=(https?://.+)$")
_SAFE = re.compile(r"^[A-Za-z0-9_.\-]+$")
_PR_TABS = {"files", "commits", "changes", "checks", "diffs", "pipelines"}


class ChangeError(ValueError):
    pass


@dataclass(frozen=True)
class Change:
    raw: str
    host: str
    owner: str
    repo: str
    kind: str  # "pr" | "commit" | "branch" | "rev"
    number: int | None = None
    sha: str | None = None
    branch: str | None = None
    path: str | None = None  # explicit tree path

    @property
    def clone_url(self) -> str:
        return f"https://{self.host}/{self.owner}/{self.repo}"

    @property
    def pick(self) -> bool:
        """True when the change is applied as a single cherry-picked commit."""
        return self.kind == "commit"

    @property
    def ref(self) -> str:
        """What to fetch from ``clone_url``."""
        if self.kind == "pr":
            if self.host == "github.com":
                return f"refs/pull/{self.number}/head"
            return f"refs/merge-requests/{self.number}/head"
        if self.kind == "branch":
            return f"refs/heads/{self.branch}"
        return self.sha

    @property
    def label(self) -> str:
        where = f"{self.owner}/{self.repo}"
        if self.kind == "pr":
            name = "PR" if self.host == "github.com" else "MR"
            pin = f" at {self.sha[:10]}" if self.sha else ""
            return f"{where} {name} #{self.number}{pin}"
        if self.kind == "branch":
            return f"{where} branch {self.branch}"
        return f"{where} commit {self.sha[:10]}"

    def to_json(self) -> dict:
        return asdict(self)

    @classmethod
    def from_json(cls, data: dict) -> "Change":
        return cls(**data)


def _sha(text: str, raw: str, full: bool = False) -> str:
    text = re.split(r"\.{2,3}", text)[-1]  # a range selects everything up to its end
    if not (_FULL_SHA if full else _HEX).match(text):
        need = "a full 40-character commit hash" if full else "a commit hash"
        raise ChangeError(f"{raw}: expected {need}, got {text!r}")
    return text.lower()


def _branch(parts: list[str], raw: str) -> str:
    name = "/".join(parts)
    if not name or name.startswith("-") or ".." in name or re.search(r"[\s~^:?*\[\\]", name):
        raise ChangeError(f"{raw}: invalid branch name {name!r}")
    return name


def parse(raw: str) -> Change:
    raw = raw.strip()
    path = None
    m = _OVERRIDE.match(raw)
    url = raw
    if m:
        path, url = m.group(1).strip("/"), m.group(2)
        if ".." in path.split("/"):
            raise ChangeError(f"{raw}: invalid tree path")
    u = urlsplit(url)
    if u.scheme not in ("http", "https") or not u.netloc:
        raise ChangeError(f"{raw}: not a link (expected https://github.com/...)")
    host = u.hostname.lower().removeprefix("www.")
    parts = [unquote(p) for p in u.path.split("/") if p]

    if host == "github.com":
        if len(parts) < 3:
            raise ChangeError(f"{raw}: link to a pull request, commit or branch, not to the repository")
        owner, repo, what, rest = parts[0], parts[1], parts[2], parts[3:]
    elif host == "gitlab.com" or "-" in parts:
        if "-" not in parts or parts.index("-") < 2 or len(parts) < parts.index("-") + 2:
            raise ChangeError(f"{raw}: unrecognised GitLab link")
        i = parts.index("-")
        owner, repo, what, rest = "/".join(parts[: i - 1]), parts[i - 1], parts[i + 1], parts[i + 2:]
        what = {"merge_requests": "pull"}.get(what, what)
    else:
        raise ChangeError(f"{raw}: unsupported host {host} (GitHub and GitLab links are supported)")

    repo = repo.removesuffix(".git")
    if not all(_SAFE.match(p) for p in owner.split("/")) or not _SAFE.match(repo):
        raise ChangeError(f"{raw}: unexpected repository name")
    common = dict(raw=raw, host=host, owner=owner, repo=repo, path=path)

    if what == "pull" and rest and rest[0].isdigit():
        number, tail = int(rest[0]), rest[1:]
        sha = None
        if len(tail) >= 2 and tail[0] in ("commits", "changes"):
            sha = _sha(tail[1], raw)
        elif tail and tail[0] not in _PR_TABS:
            raise ChangeError(f"{raw}: unrecognised pull request link")
        return Change(kind="pr", number=number, sha=sha, **common)
    if what == "commit" and len(rest) == 1:
        return Change(kind="commit", sha=_sha(rest[0], raw, full=True), **common)
    if what == "tree" and rest:
        if len(rest) == 1 and _FULL_SHA.match(rest[0]):
            return Change(kind="rev", sha=rest[0].lower(), **common)
        return Change(kind="branch", branch=_branch(rest, raw), **common)
    if what == "compare" and rest:
        head = re.split(r"\.{2,3}", "/".join(rest))[-1]
        if ":" in head:
            raise ChangeError(f"{raw}: for a branch in a fork, link to the branch in the fork itself")
        if _FULL_SHA.match(head):
            return Change(kind="rev", sha=head.lower(), **common)
        return Change(kind="branch", branch=_branch([head], raw), **common)
    raise ChangeError(
        f"{raw}: unrecognised link (expected .../pull/N, .../pull/N/changes/SHA, "
        ".../commit/SHA or .../tree/BRANCH)"
    )
