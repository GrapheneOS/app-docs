"""The SSH side: what a tester's key is allowed to run on the server.

Installed as the forced command of every tester key::

    command="/opt/gosbuild/bin/gosbuild-ssh --user NAME",restrict ssh-ed25519 ...

The client sends ``gosbuild1 <base64 of a JSON request>`` as the SSH command.
The reply is a stream of JSON lines, the first one always being ``hello``.
The ``log``, ``fetch`` and ``client`` requests follow their header line with
raw bytes.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import hashlib
import json
import os
import re
import subprocess
import sys
import time

from . import PROTOCOL, __version__, changes as changes_mod, config, disk, manifest, targets
from .store import DONE, QUEUED, RUNNING, TERMINAL, Store

PREFIX = "gosbuild1"
PING_EVERY = 15.0
LS_REMOTE_TIMEOUT = 25
_TAG = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]{0,80}$")
_CLIENT_VERSION = re.compile(r'^__version__\s*=\s*"([^"]+)"', re.M)


class RequestError(Exception):
    def __init__(self, message: str, hint: str = ""):
        super().__init__(message)
        self.message = message
        self.hint = hint


class Session:
    def __init__(self, cfg, store: Store, user: str, admin: bool, out=None):
        self.cfg = cfg
        self.store = store
        self.user = user
        self.admin = admin
        self.out = out or sys.stdout.buffer
        self.last_sent = time.monotonic()

    # -- output ------------------------------------------------------------

    def send(self, ev: str, **data) -> None:
        self.out.write(json.dumps({"ev": ev, **data}).encode() + b"\n")
        self.out.flush()
        self.last_sent = time.monotonic()

    def send_file(self, path, name: str, offset: int = 0, sha256: str | None = None) -> None:
        size = os.path.getsize(path)
        if offset < 0 or offset > size:
            raise RequestError("invalid resume offset")
        if sha256 is None:
            h = hashlib.sha256()
            with open(path, "rb") as f:
                while chunk := f.read(1 << 20):
                    h.update(chunk)
            sha256 = h.hexdigest()
        self.send("file", name=name, size=size, sha256=sha256, offset=offset)
        with open(path, "rb") as f:
            f.seek(offset)
            while chunk := f.read(1 << 20):
                self.out.write(chunk)
        self.out.flush()

    def client_version(self) -> str | None:
        try:
            with open(self.cfg.client_file, encoding="utf-8") as f:
                m = _CLIENT_VERSION.search(f.read(20000))
            return m.group(1) if m else None
        except OSError:
            return None

    # -- helpers -----------------------------------------------------------

    def summary(self, job: dict, full: bool = False) -> dict:
        keys = ["id", "user", "state", "target", "product", "kind", "variant", "base", "clean",
                "as_is", "created", "started", "finished", "phase", "phase_title", "progress",
                "artifact", "cancelled_by", "build_number"]
        s = {k: job.get(k) for k in keys}
        s["changes"] = [c["raw"] for c in job.get("changes", [])]
        error = job.get("error")
        if error:
            s["error"] = error if full else {"summary": error.get("summary"),
                                              "phase_title": error.get("phase_title")}
        if full:
            s["applied"] = job.get("applied", [])
        return s

    def find_job(self, job_id) -> dict:
        if job_id is None:
            mine = [j for j in self.store.jobs() if j["user"] == self.user]
            if not mine:
                raise RequestError("you have no jobs yet", "Start one with: gosbuild build ...")
            return mine[-1]
        try:
            job = self.store.load(int(job_id))
        except (TypeError, ValueError):
            job = None
        if not job:
            raise RequestError(f"job {job_id} does not exist (old jobs are deleted)")
        return job

    def queue_info(self, job_id: int) -> dict:
        active = self.store.active()
        ahead = []
        for job in active:
            if job["id"] == job_id:
                break
            ahead.append(self.summary(job))
        paused = self.store.paused()
        return {"position": len(ahead), "ahead": ahead,
                "paused": paused.get("reason") or "paused" if paused else None}

    # -- requests ----------------------------------------------------------

    def cmd_submit(self, req: dict) -> None:
        cfg = self.cfg
        try:
            target = targets.resolve(cfg, str(req.get("target", "")))
        except targets.TargetError as e:
            raise RequestError(str(e)) from None
        variant = req.get("variant") or cfg.default_variant
        if variant not in cfg.variants:
            raise RequestError(f"unknown build variant {variant!r}; use one of: "
                               + ", ".join(cfg.variants))
        base = req.get("base") or None
        if base is not None and not _TAG.match(str(base)):
            raise RequestError(f"invalid release tag {base!r}")
        raw_changes = req.get("changes") or []
        if not isinstance(raw_changes, list) or len(raw_changes) > 50:
            raise RequestError("invalid list of changes")
        parsed = []
        try:
            for raw in raw_changes:
                change = changes_mod.parse(str(raw))
                if change not in parsed:
                    parsed.append(change)
        except changes_mod.ChangeError as e:
            raise RequestError(str(e)) from None

        warnings = []
        if base is None:
            # With a release tag the project list may differ; the job checks it.
            mf = manifest.load(cfg.tree)
            try:
                for change in parsed:
                    mf.find(change.repo, change.owner, change.path)
            except manifest.ManifestError as e:
                raise RequestError(str(e)) from None
        warnings += self.check_remote(parsed, base)

        spec = {
            "user": self.user, "target": target.name, "product": target.product,
            "kind": target.kind, "variant": variant, "base": base,
            "changes": [c.to_json() for c in parsed],
            "clean": bool(req.get("clean")), "as_is": bool(req.get("as_is")),
            "priority": 0,
        }
        with self.store.lock():
            for other in self.store.active():
                if all(other.get(k) == v for k, v in spec.items()):
                    raise RequestError(
                        f"the same build is already {other['state']} as job {other['id']}",
                        f"Follow it with: gosbuild attach {other['id']}")
            job = self.store.create(spec)
            self.store.emit(job["id"], "queued", job=self.summary(job))
        self.send("submitted", id=job["id"], warnings=warnings, job=self.summary(job))
        if req.get("follow", True):
            self.follow(job["id"], 0)

    def check_remote(self, parsed: list, base: str | None) -> list[str]:
        """Fail early when a PR, branch or release tag does not exist."""
        checks = []
        for change in parsed:
            if change.kind in ("pr", "branch"):
                checks.append((change.raw, self.cfg.rewrite_url(change.clone_url), change.ref))
        if base:
            url = manifest.manifest_url(self.cfg.tree)
            if url:
                checks.append((f"release {base}", url, f"refs/tags/{base}"))
        if not checks:
            return []
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_SSH_COMMAND="ssh -oBatchMode=yes")

        def one(check):
            label, url, ref = check
            try:
                proc = subprocess.run(["git", "ls-remote", "--", url, ref], env=env,
                                      capture_output=True, text=True, timeout=LS_REMOTE_TIMEOUT,
                                      stdin=subprocess.DEVNULL)
            except (subprocess.TimeoutExpired, OSError) as e:
                return label, None, str(e)
            if proc.returncode != 0:
                return label, None, (proc.stderr.strip().splitlines() or ["failed"])[-1]
            return label, bool(proc.stdout.strip()), ""

        warnings = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            for label, found, problem in pool.map(one, checks):
                if found is False:
                    raise RequestError(f"{label}: not found on the server it points to",
                                       "Check the link (a closed or merged PR still works, "
                                       "a deleted branch does not).")
                if found is None:
                    warnings.append(f"could not verify {label} in advance ({problem})")
        return warnings

    def follow(self, job_id: int, since: int) -> None:
        """Stream the events of a job until it ends."""
        path = self.store.events_path(job_id)
        offset = index = 0
        last_queue = None
        last_queue_check = 0.0
        buf = b""
        while True:
            ended = False
            try:
                with open(path, "rb") as f:
                    f.seek(offset)
                    data = f.read()
            except FileNotFoundError:
                data = b""
            offset += len(data)
            buf += data
            *lines, buf = buf.split(b"\n")
            for line in lines:
                if not line.strip():
                    continue
                if index >= since:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        index += 1
                        continue
                    self.send(event.pop("ev"), i=index, **event)
                    ended = ended or line.startswith(b'{"ev": "end"')
                elif line.startswith(b'{"ev": "end"'):
                    ended = True
                index += 1
            if ended:
                return
            job = self.store.load(job_id)
            if job is None:
                raise RequestError(f"job {job_id} no longer exists")
            if job["state"] in TERMINAL:
                if not data:
                    # Finished without an end event (should not happen): make one up.
                    self.send("end", i=index, state=job["state"], error=job.get("error"),
                              artifact=job.get("artifact"))
                    return
                continue
            now = time.monotonic()
            if job["state"] == QUEUED and now - last_queue_check >= 2.0:
                last_queue_check = now
                info = self.queue_info(job_id)
                key = (info["position"], info["paused"],
                       tuple((a["id"], a["state"], a.get("phase")) for a in info["ahead"]))
                if key != last_queue:
                    last_queue = key
                    self.send("queue", **info)
            if now - self.last_sent >= PING_EVERY:
                self.send("ping")
            time.sleep(0.5)

    def cmd_follow(self, req: dict) -> None:
        job = self.find_job(req.get("id"))
        self.send("job", job=self.summary(job, full=True))
        self.follow(job["id"], int(req.get("since") or 0))

    def cmd_status(self, req: dict) -> None:
        cfg = self.cfg
        if req.get("id") is not None:
            self.send("job", job=self.summary(self.find_job(req["id"]), full=True))
            return
        jobs = self.store.jobs()
        recent = [j for j in jobs if j["state"] in TERMINAL][-int(req.get("recent") or 8):]
        paused = self.store.paused()
        self.send(
            "status",
            paused=(paused.get("reason") or "paused") if paused else None,
            active=[self.summary(j) for j in self.store.active()],
            recent=[self.summary(j) for j in recent],
            free_gb=round(disk.free_gb(cfg.out_base)),
            outputs=[{"name": o.name, "last_used": o.last_used, "complete": o.complete}
                     for o in disk.list_out_dirs(cfg)],
        )

    def cmd_cancel(self, req: dict) -> None:
        if req.get("id") is None:
            mine = [j for j in self.store.active() if j["user"] == self.user]
            if not mine:
                raise RequestError("you have no queued or running job to cancel")
            job = mine[-1]
        else:
            job = self.find_job(req["id"])
        if job["user"] != self.user and not self.admin:
            raise RequestError(f"job {job['id']} belongs to {job['user']}; only they or an "
                               "administrator can cancel it")
        was = self.store.request_cancel(job["id"], self.user)
        if was in TERMINAL:
            raise RequestError(f"job {job['id']} has already finished ({was})")
        self.send("cancelled", id=job["id"], was=was)

    def cmd_log(self, req: dict) -> None:
        job = self.find_job(req.get("id"))
        path = self.store.log_path(job["id"])
        try:
            size = os.path.getsize(path)
        except OSError:
            raise RequestError(f"job {job['id']} has no log yet") from None
        tail = req.get("tail")
        with open(path, "rb") as f:
            if tail:
                f.seek(max(0, size - 4 * 1024 * 1024))
                data = b"\n".join(f.read().replace(b"\r", b"\n").split(b"\n")[-int(tail) - 1:])
            else:
                data = None
            self.send("log", id=job["id"], state=job["state"],
                      size=len(data) if data is not None else size)
            if data is not None:
                self.out.write(data)
            else:
                f.seek(0)
                left = size
                while left > 0 and (chunk := f.read(min(1 << 20, left))):
                    self.out.write(chunk)
                    left -= len(chunk)
        self.out.flush()

    def cmd_fetch(self, req: dict) -> None:
        job = self.find_job(req.get("id"))
        artifact = job.get("artifact")
        if job["state"] != DONE or not artifact:
            raise RequestError(f"job {job['id']} has no artifact (state: {job['state']})")
        path = self.cfg.artifacts_dir / str(job["id"]) / artifact["name"]
        if artifact.get("expired") or not path.exists():
            raise RequestError(f"the artifact of job {job['id']} was deleted to free up space",
                               "Build it again.")
        self.send_file(path, artifact["name"], int(req.get("offset") or 0), artifact["sha256"])

    def cmd_targets(self, req: dict) -> None:
        cfg = self.cfg
        built = {(o.product, o.variant) for o in disk.list_out_dirs(cfg) if o.complete}
        result = [{"name": alias, "product": product, "kind": "emulator"}
                  for alias, product in cfg.emulators.items()]
        result += [{"name": d, "product": d, "kind": "device"} for d in targets.devices(cfg)]
        for t in result:
            t["warm"] = [v for v in cfg.variants if (t["product"], v) in built]
        self.send("targets", targets=result, variants=cfg.variants,
                  default_variant=cfg.default_variant)

    def cmd_client(self, req: dict) -> None:
        if not os.path.exists(self.cfg.client_file):
            raise RequestError("the client is not installed on the server")
        self.send_file(self.cfg.client_file, "gosbuild")

    def cmd_pause(self, req: dict) -> None:
        self.require_admin()
        self.store.set_paused(self.user, str(req.get("reason") or ""))
        self.send("ok", message="queue paused: the running job finishes, new ones wait")

    def cmd_resume(self, req: dict) -> None:
        self.require_admin()
        self.store.clear_paused()
        self.send("ok", message="queue resumed")

    def require_admin(self) -> None:
        if not self.admin:
            raise RequestError("this needs an administrator key")

    def handle(self, req: dict) -> int:
        self.send("hello", server=__version__, protocol=PROTOCOL, user=self.user,
                  admin=self.admin, client_version=self.client_version())
        handler = getattr(self, "cmd_" + str(req.get("cmd", "")).replace("-", "_"), None)
        if not callable(handler) or str(req.get("cmd", "")).startswith("_"):
            self.send("error", message=f"unknown request {req.get('cmd')!r}",
                      hint="Your client may be newer than the server.")
            return 1
        try:
            handler(req)
        except RequestError as e:
            self.send("error", message=e.message, hint=e.hint)
            return 1
        return 0


def plain_status(session: Session) -> str:
    """For people who ssh in without the client."""
    lines = [f"gosbuild {__version__}: this account only runs the build service.",
             "Use the gosbuild client on your computer (see the README).", ""]
    active = session.store.active()
    if not active:
        lines.append("No builds are running or queued.")
    for job in active:
        what = f"{job['target']} {job['variant']}"
        if job["state"] == RUNNING:
            pct = (job.get("progress") or {}).get("pct")
            where = (job.get("phase_title") or "starting") + (f" {pct}%" if pct is not None else "")
            lines.append(f"job {job['id']} ({job['user']}, {what}): running - {where}")
        else:
            lines.append(f"job {job['id']} ({job['user']}, {what}): queued")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gosbuild-ssh")
    parser.add_argument("--user", required=True)
    parser.add_argument("--admin", action="store_true")
    parser.add_argument("--request", help="base64 request (default: from SSH_ORIGINAL_COMMAND)")
    parser.add_argument("--config")
    args = parser.parse_args(argv)

    cfg = config.load(args.config)
    store = Store(cfg.state_dir)
    session = Session(cfg, store, args.user, args.admin)

    encoded = args.request
    if encoded is None:
        parts = os.environ.get("SSH_ORIGINAL_COMMAND", "").split()
        if len(parts) == 2 and parts[0] == PREFIX:
            encoded = parts[1]
    try:
        if encoded is None:
            sys.stdout.write(plain_status(session))
            return 0
        try:
            req = json.loads(base64.b64decode(encoded, validate=True))
            if not isinstance(req, dict):
                raise ValueError("not an object")
        except ValueError:
            session.send("error", message="malformed request", hint="Update the client.")
            return 2
        return session.handle(req)
    except BrokenPipeError:
        # The client went away; the job (if any) carries on without it.
        try:
            sys.stdout = open(os.devnull, "w")
        except OSError:
            pass
        return 0
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
