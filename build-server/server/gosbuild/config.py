"""Server configuration, loaded from a TOML file."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

DEFAULT_CONFIG_PATH = "/etc/gosbuild/config.toml"


@dataclass
class Config:
    # Locations
    tree: Path = Path("/build/aosp")
    state_dir: Path = Path("/build/gosbuild")
    out_base: Path = Path("/build/out")
    artifacts_dir: Path = Path("/var/lib/gosbuild/artifacts")
    client_file: Path = Path("/opt/gosbuild/client/gosbuild")
    # Where tester keys are registered, and the command they are bound to.
    authorized_keys: Path = Path("~/.ssh/authorized_keys")
    ssh_command: str = "/opt/gosbuild/bin/gosbuild-ssh"

    # Sources
    manifest_branch: str = "17"
    repo_cmd: str = "repo"
    sync_jobs: int = 8
    sync_retries: int = 3
    # Untracked files that a tree reset must keep, per project path.
    clean_excludes: dict = field(
        default_factory=lambda: {"vendor/adevtool": [".yarn", ".yarnrc.yml"]}
    )
    # Prefix rewrites applied to change URLs before fetching (mirrors, tests).
    url_rewrites: dict = field(default_factory=dict)
    # Where to ask which branch a pull request targets: host -> URL template.
    pr_api: dict = field(default_factory=lambda: {
        "github.com": "https://api.github.com/repos/{owner}/{repo}/pulls/{number}",
        "gitlab.com": "https://gitlab.com/api/v4/projects/{owner}%2F{repo}/merge_requests/{number}",
    })

    # Build
    release: str = "cur"
    variants: list = field(default_factory=lambda: ["user", "userdebug"])
    default_variant: str = "userdebug"
    # user-facing target name -> lunch product
    emulators: dict = field(default_factory=lambda: {"emulator": "sdk_phone64_x86_64"})
    emulator_goals: list = field(default_factory=lambda: ["droid", "emu_img_zip"])
    stamp_build_number: bool = True
    # Name of a symlink in the root of the tree that points at the output
    # directory of the running build. The build gets it as a relative OUT_DIR:
    # siso does not work with an OUT_DIR outside of the tree.
    out_link: str = "gosbuild-out"
    yarn_cmd: list = field(default_factory=lambda: ["yarnpkg"])
    path_prepend: list = field(default_factory=list)
    env: dict = field(default_factory=dict)

    # Disk guard (GiB of free space on the filesystem holding out_base)
    min_free_new_gb: float = 200
    min_free_incremental_gb: float = 40
    critical_free_gb: float = 20
    abort_free_gb: float = 5

    # Retention
    artifacts_keep: int = 12
    artifacts_min_free_gb: float = 30
    jobs_keep: int = 300

    def out_dir(self, product: str, variant: str) -> Path:
        return self.out_base / f"{product}-{variant}"

    def rewrite_url(self, url: str) -> str:
        for prefix, replacement in self.url_rewrites.items():
            if url.startswith(prefix):
                return replacement + url[len(prefix):]
        return url


_PATH_FIELDS = {"tree", "state_dir", "out_base", "artifacts_dir", "client_file",
                "authorized_keys"}


def load(path: str | os.PathLike | None = None) -> Config:
    path = path or os.environ.get("GOSBUILD_CONFIG") or DEFAULT_CONFIG_PATH
    cfg = Config()
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError:
        return cfg
    known = {f.name for f in fields(Config)}
    for key, value in data.items():
        if key not in known:
            raise ValueError(f"{path}: unknown setting {key!r}")
        if key in _PATH_FIELDS:
            value = Path(value)
        setattr(cfg, key, value)
    if cfg.default_variant not in cfg.variants:
        raise ValueError(f"{path}: default_variant must be one of variants")
    return cfg
