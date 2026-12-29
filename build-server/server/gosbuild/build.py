"""Run the OS build and turn its output into something a tester can read."""

from __future__ import annotations

import os
import re
import shlex
import time
from pathlib import Path

from .context import Context, StepError, strip_ansi
from .targets import Target

_PROGRESS = re.compile(r"^\[\s*(\d+)% (\d+)/(\d+)(?: [^\]]*)?\]\s*(.*)$")
_ERROR_HINTS = re.compile(r"(^FAILED: |\berror:|^error\b|Error:|ninja: build stopped|"
                          r"^Traceback |panic:|fatal:)", re.I)


def parse_progress(line: str) -> tuple[int, int, int, str] | None:
    m = _PROGRESS.match(line)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4)


def build_number(job_id: int, now: float | None = None) -> str:
    """Numeric like the official ones: the date followed by a two-digit serial."""
    return time.strftime("%Y%m%d", time.gmtime(now)) + f"{job_id % 100:02d}"


def summarize_failure(out_dir: Path, started: float, tail: list[str], limit: int = 120) -> str:
    """The most useful part of a failed build's output.

    The build writes the output of failed actions to ``error.log``; failures
    that happen before any action runs (bad Android.bp, product configuration)
    are only in the regular output.
    """
    error_log = out_dir / "error.log"
    try:
        if error_log.stat().st_mtime >= started - 1:
            text = strip_ansi(error_log.read_text(errors="replace")).strip()
            if text:
                lines = text.splitlines()
                if len(lines) > limit:
                    lines = lines[:limit] + [f"... ({len(lines) - limit} more lines in the log)"]
                return "\n".join(lines)
    except OSError:
        pass
    first = next((i for i, line in enumerate(tail) if _ERROR_HINTS.search(line)), None)
    if first is not None:
        selected = tail[max(0, first - 2):]
        return "\n".join(selected[:limit])
    return "\n".join(tail[-40:])


def run_build(ctx: Context, target: Target, variant: str, out_dir: Path,
              number: str | None, datetime: int | None) -> None:
    cfg = ctx.cfg
    goals = cfg.emulator_goals if target.kind == "emulator" else []
    lunch = f"{target.product}-{cfg.release}-{variant}"
    script = (
        "source build/envsetup.sh && "
        f"lunch {shlex.quote(lunch)} && "
        f"m {' '.join(shlex.quote(g) for g in goals)}"
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    link = cfg.tree / cfg.out_link
    if link.is_symlink() or not link.exists():
        tmp = link.with_name(link.name + ".new")
        tmp.unlink(missing_ok=True)
        tmp.symlink_to(out_dir)
        os.replace(tmp, link)
    else:
        raise StepError(f"{link} exists and is not a symbolic link",
                        hint="Tell the server administrator.")
    env = {"OUT_DIR": cfg.out_link}
    if number:
        env.update(BUILD_NUMBER=number, BUILD_DATETIME=datetime)

    def on_line(line: str) -> None:
        p = parse_progress(line)
        if p:
            ctx.progress(*p)

    started = time.time()
    ctx.msg(f"lunch {lunch} && {' '.join(['m', *goals])}")
    res = ctx.run(["bash", "-c", script], cwd=cfg.tree, env=ctx.env(env), on_line=on_line,
                  check=False)
    if res.rc != 0:
        raise StepError(f"the build of {lunch} failed",
                        detail=summarize_failure(out_dir, started, res.tail))


def product_out(out_dir: Path, target: Target) -> Path:
    """The $OUT directory of the build (the device name can differ from the product)."""
    base = out_dir / "target/product"
    candidates = [p for p in base.iterdir() if p.is_dir()] if base.is_dir() else []
    direct = base / target.product
    if direct in candidates:
        return direct
    with_images = [p for p in candidates if (p / "android-info.txt").exists()
                   or (p / "system.img").exists()]
    if len(with_images) == 1:
        return with_images[0]
    raise StepError(f"cannot find the product output directory under {base}")
