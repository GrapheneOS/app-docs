"""Read the repo manifest of the tree to map repositories to tree paths."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path


class ManifestError(Exception):
    pass


@dataclass(frozen=True)
class Project:
    name: str
    path: str
    remote: str
    revision: str
    fetch: str

    @property
    def url(self) -> str:
        return self.fetch.rstrip("/") + "/" + self.name


def _norm(name: str) -> str:
    return name.lower().removesuffix(".git").replace("/", "_")


class Manifest:
    def __init__(self, projects: list[Project]):
        self.projects = projects
        self.by_path = {p.path: p for p in projects}

    def find(self, repo: str, owner: str | None = None, path: str | None = None) -> Project:
        """Find the project a repository belongs to.

        Forks keep the repository name, so the name alone identifies the
        project; ``owner`` only breaks ties.
        """
        if path:
            project = self.by_path.get(path.strip("/"))
            if not project:
                raise ManifestError(f"{path} is not a project of the OS tree")
            return project
        want = _norm(repo)
        matches = [p for p in self.projects if _norm(p.name) == want]
        if len(matches) > 1 and owner:
            narrowed = [p for p in matches if f"/{owner.lower()}/" in (p.fetch.lower().rstrip("/") + "/")]
            matches = narrowed or matches
        if not matches:
            raise ManifestError(
                f"repository {repo} is not part of the OS tree. Only repositories from the "
                "OS manifest can be built (prebuilt apps and kernel sources are not supported "
                "yet). If the repository was renamed, prefix the link with the tree path: "
                "path/in/tree=https://..."
            )
        if len(matches) > 1:
            paths = ", ".join(p.path for p in matches)
            raise ManifestError(
                f"repository {repo} is checked out at several paths ({paths}); "
                "prefix the link with the one you mean: path/in/tree=https://..."
            )
        return matches[0]


def load(tree: Path) -> Manifest:
    repo_dir = Path(tree) / ".repo"
    remotes: dict[str, dict] = {}
    default: dict = {}
    projects: dict[str, dict] = {}

    def read(path: Path, depth: int = 0) -> None:
        if depth > 10:
            raise ManifestError("manifest includes nest too deeply")
        try:
            root = ET.parse(path).getroot()
        except (OSError, ET.ParseError) as e:
            raise ManifestError(f"cannot read manifest {path}: {e}") from None
        for el in root:
            if el.tag == "include":
                read(repo_dir / "manifests" / el.get("name"), depth + 1)
            elif el.tag == "remote":
                remotes[el.get("name")] = dict(el.attrib)
            elif el.tag == "default":
                default.update(el.attrib)
            elif el.tag == "project":
                attrs = dict(el.attrib)
                attrs.setdefault("path", attrs["name"])
                projects[attrs["path"]] = attrs
            elif el.tag == "remove-project":
                for key in [k for k, p in projects.items()
                            if p["name"] == el.get("name") or k == el.get("path")]:
                    del projects[key]
            elif el.tag == "extend-project":
                for p in projects.values():
                    if p["name"] == el.get("name") and el.get("path") in (None, p["path"]):
                        for attr in ("revision", "remote"):
                            if el.get(attr):
                                p[attr] = el.get(attr)

    read(repo_dir / "manifest.xml")
    local = repo_dir / "local_manifests"
    if local.is_dir():
        for extra in sorted(local.glob("*.xml")):
            read(extra)

    result = []
    for attrs in projects.values():
        remote_name = attrs.get("remote") or default.get("remote")
        remote = remotes.get(remote_name)
        if not remote:
            raise ManifestError(f"project {attrs['name']} uses unknown remote {remote_name}")
        revision = attrs.get("revision") or remote.get("revision") or default.get("revision")
        result.append(Project(
            name=attrs["name"], path=attrs["path"].strip("/"), remote=remote_name,
            revision=revision, fetch=remote.get("fetch", ""),
        ))
    return Manifest(result)


def manifest_url(tree: Path) -> str | None:
    """URL of the manifest repository, read from repo's git config."""
    try:
        text = (Path(tree) / ".repo/manifests.git/config").read_text()
    except OSError:
        return None
    section = None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("["):
            section = line
        elif section == '[remote "origin"]' and line.startswith("url"):
            return line.split("=", 1)[1].strip()
    return None
