"""Build targets: every device adevtool knows, plus the emulator."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .config import Config

_NAME = re.compile(r"^[a-z0-9_]+$")
_ENTRY = re.compile(r"^\s*-\s*([A-Za-z0-9_.\-/]+\.yml)\s*(#.*)?$")


class TargetError(ValueError):
    pass


@dataclass(frozen=True)
class Target:
    name: str      # what the tester types
    product: str   # lunch product
    kind: str      # "device" | "emulator"


def _device_dir(cfg: Config) -> Path:
    return cfg.tree / "vendor/adevtool/config/device"


def _is_list(path: Path) -> bool:
    try:
        return bool(re.search(r"^type:\s*device-list", path.read_text(), re.M))
    except OSError:
        return False


def devices(cfg: Config) -> list[str]:
    """Device names, the ones GrapheneOS lists as supported first."""
    directory = _device_dir(cfg)
    every = sorted(p.stem for p in directory.glob("*.yml") if not _is_list(p))
    listed: list[str] = []

    def walk(path: Path, depth: int = 0) -> None:
        if depth > 5 or not path.is_file():
            return
        if not _is_list(path):
            if path.stem not in listed:
                listed.append(path.stem)
            return
        for line in path.read_text().splitlines():
            m = _ENTRY.match(line)
            if m:
                walk(directory / m.group(1), depth + 1)

    walk(directory / "all.yml")
    listed = [d for d in listed if d in every]
    return listed + [d for d in every if d not in listed]


def parse(cfg: Config, name: str) -> Target:
    """Normalize a submission without consulting the shared checkout."""
    name = name.strip().lower()
    if not _NAME.match(name):
        raise TargetError(f"invalid target name {name!r}")
    for alias, product in cfg.emulators.items():
        if name in (alias, product):
            return Target(alias, product, "emulator")
    return Target(name, name, "device")


def validate(cfg: Config, target: Target) -> None:
    """Check device availability in the revision synced for this job."""
    if target.kind == "device":
        known = devices(cfg)
        if target.name not in known:
            raise TargetError(
                f"unknown target {target.name!r}. Available: {', '.join([*cfg.emulators, *known])}")
