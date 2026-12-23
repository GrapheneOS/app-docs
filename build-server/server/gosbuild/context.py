"""Execution context of a job: logging, events, cancellable subprocesses."""

from __future__ import annotations

import collections
import contextlib
import os
import re
import select
import shlex
import signal
import subprocess
import time
from pathlib import Path

from .config import Config
from .store import Store

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|[\x00-\x08\x0b-\x1f]")
_SPLIT = re.compile(rb"[\r\n]+")
TAIL_LINES = 400


def strip_ansi(text: str) -> str:
    return _ANSI.sub("", text)


class Cancelled(Exception):
    """The job was cancelled by a user."""


class StepError(Exception):
    """A job step failed in a way worth explaining to the tester."""

    def __init__(self, summary: str, detail: str = "", hint: str = ""):
        super().__init__(summary)
        self.summary = summary
        self.detail = detail
        self.hint = hint


class RunResult:
    def __init__(self, rc: int, tail: list[str]):
        self.rc = rc
        self.tail = tail

    @property
    def text(self) -> str:
        return "\n".join(self.tail)


class Context:
    """Runs commands for one job (or for tree recovery when ``job`` is None)."""

    def __init__(self, cfg: Config, store: Store | None, job: dict | None,
                 log_path: Path, cgroup: Path | None = None, stopping=None):
        self.cfg = cfg
        self.store = store
        self.job = job
        self.cgroup = cgroup
        self.stopping = stopping or (lambda: False)
        self.abort_reason: StepError | None = None
        self.shielded = False  # set while restoring the tree: nothing may interrupt that
        self._log_path = log_path
        self._log = None
        self._last_progress = 0.0
        self._last_saved = 0.0

    def close(self) -> None:
        if self._log:
            self._log.close()

    # -- reporting ---------------------------------------------------------
    #
    # Best effort: when the disk is full, a job must still get as far as
    # restoring the tree and recording its result.

    def _write_log(self, data: bytes) -> None:
        with contextlib.suppress(OSError):
            if self._log is None:
                self._log = open(self._log_path, "ab", buffering=0)
            self._log.write(data)

    def log(self, text: str) -> None:
        self._write_log((text.rstrip("\n") + "\n").encode("utf-8", "replace"))

    def emit(self, ev: str, **data) -> None:
        if self.job is not None:
            with contextlib.suppress(OSError):
                self.store.emit(self.job["id"], ev, **data)

    def update_job(self, **changes) -> None:
        if self.job is not None:
            self.job = self.store.update(self.job["id"], **changes)

    def phase(self, name: str, title: str) -> None:
        self.log(f"\n===== [{time.strftime('%Y-%m-%d %H:%M:%S')}] {title} =====")
        with contextlib.suppress(OSError):
            self.update_job(phase=name, phase_title=title, progress=None)
        self.emit("phase", name=name, title=title)

    def msg(self, text: str, level: str = "info") -> None:
        self.log(f"[gosbuild] {text}")
        self.emit("msg", text=text, level=level)

    def progress(self, pct: int, done: int | None = None, total: int | None = None,
                 text: str = "") -> None:
        now = time.monotonic()
        if now - self._last_progress < 1.0 and pct < 100:
            return
        self._last_progress = now
        self.emit("progress", pct=pct, done=done, total=total, text=text[:160])
        if now - self._last_saved >= 5.0:
            self._last_saved = now
            with contextlib.suppress(OSError):
                self.update_job(progress={"pct": pct, "done": done, "total": total})

    # -- interruption ------------------------------------------------------

    def interrupted(self) -> Exception | None:
        if self.shielded:
            return None
        if self.abort_reason:
            return self.abort_reason
        if self.job is not None:
            by = self.store.cancel_requested(self.job["id"])
            if by:
                return Cancelled(by)
        if self.stopping():
            return StepError("the build service was stopped while the job was running",
                             hint="Submit the job again.")
        return None

    def check(self) -> None:
        exc = self.interrupted()
        if exc:
            raise exc

    def sleep(self, seconds: float) -> None:
        """Wait, unless the job is interrupted."""
        deadline = time.monotonic() + seconds
        while (left := deadline - time.monotonic()) > 0:
            self.check()
            time.sleep(min(1.0, left))

    # -- subprocesses ------------------------------------------------------

    def env(self, extra: dict | None = None) -> dict:
        env = dict(os.environ)
        for name in ("OUT_DIR", "OUT_DIR_COMMON_BASE", "DIST_DIR", "BUILD_NUMBER", "BUILD_DATETIME",
                     "TARGET_PRODUCT", "TARGET_BUILD_VARIANT", "TARGET_RELEASE",
                     "ANDROID_BUILD_TOP", "ANDROID_PRODUCT_OUT"):
            env.pop(name, None)
        env.update({k: str(v) for k, v in self.cfg.env.items()})
        if self.cfg.path_prepend:
            env["PATH"] = os.pathsep.join([*self.cfg.path_prepend, env.get("PATH", "")])
        # Never let git or ssh wait for input that nobody can give.
        env["GIT_TERMINAL_PROMPT"] = "0"
        env.setdefault("GIT_SSH_COMMAND", "ssh -oBatchMode=yes")
        if extra:
            env.update({k: str(v) for k, v in extra.items()})
        return env

    def kill_stragglers(self) -> None:
        """Kill whatever the job left behind (build daemons and the like)."""
        if self.cgroup:
            try:
                (self.cgroup / "cgroup.kill").write_text("1")
            except OSError:
                pass

    def run(self, cmd: list[str], cwd: Path | str | None = None, env: dict | None = None,
            on_line=None, check: bool = True, what: str | None = None,
            quiet: bool = False) -> RunResult:
        """Run a command, streaming its output to the job log.

        ``on_line`` receives every output line (ANSI stripped). Raises
        Cancelled/StepError when the job is interrupted, and StepError when
        ``check`` is set and the command fails.
        """
        self.check()
        cmd = [str(c) for c in cmd]
        if not quiet:
            self.log("$ " + shlex.join(cmd))
        argv = cmd
        if self.cgroup:
            # Join the job cgroup before exec so that every descendant can be
            # killed reliably, even ones that leave the process group.
            argv = ["/bin/sh", "-c", 'echo $$ > "$0/cgroup.procs" 2>/dev/null; exec "$@"',
                    str(self.cgroup), *cmd]
        proc = subprocess.Popen(
            argv, cwd=cwd, env=env if env is not None else self.env(),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        fd = proc.stdout.fileno()
        tail: collections.deque[str] = collections.deque(maxlen=TAIL_LINES)
        pending = b""
        interrupted: Exception | None = None
        killed_at = None
        idle_after_exit = 0

        def feed(data: bytes) -> None:
            nonlocal pending
            parts = _SPLIT.split(pending + data)
            pending = parts.pop()
            for part in parts:
                line = strip_ansi(part.decode("utf-8", "replace")).rstrip()
                if line:
                    tail.append(line)
                    if on_line:
                        on_line(line)

        def check_interruption() -> None:
            nonlocal interrupted, killed_at
            if interrupted is None:
                interrupted = self.interrupted()
                if interrupted is not None:
                    self.log(f"[gosbuild] interrupting: {interrupted}")
                    self._signal(proc, signal.SIGTERM)
                    killed_at = time.monotonic()
            elif killed_at is not None and time.monotonic() - killed_at > 15:
                self._signal(proc, signal.SIGKILL)
                self.kill_stragglers()
                killed_at = None

        try:
            while True:
                ready, _, _ = select.select([fd], [], [], 1.0)
                if ready:
                    data = os.read(fd, 65536)
                    if not data:
                        break
                    self._write_log(data)
                    feed(data)
                elif proc.poll() is not None:
                    # The command exited but something still holds its output
                    # open (a daemon it started). Don't wait for that forever.
                    idle_after_exit += 1
                    if idle_after_exit >= 3:
                        break
                check_interruption()

            # The command can close or redirect its output long before it exits.
            while True:
                try:
                    rc = proc.wait(timeout=1.0)
                    break
                except subprocess.TimeoutExpired:
                    check_interruption()
        except BaseException:
            if proc.poll() is None:
                self._signal(proc, signal.SIGKILL)
                proc.wait()
            raise
        finally:
            proc.stdout.close()
        if pending:
            feed(b"\n")
        if interrupted is not None:
            raise interrupted
        if not quiet or rc != 0:
            self.log(f"[gosbuild] exit code {rc}")
        if check and rc != 0:
            raise StepError(f"{what or cmd[0]} failed (exit code {rc})",
                            detail="\n".join(list(tail)[-40:]))
        return RunResult(rc, list(tail))

    @staticmethod
    def _signal(proc: subprocess.Popen, sig: int) -> None:
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
