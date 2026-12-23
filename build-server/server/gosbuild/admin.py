"""Administration of the build service. Run on the server as the build user."""

from __future__ import annotations

import argparse
import os
import re
import sys
import time

from . import config, disk
from .store import RUNNING, TERMINAL, Store

_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_KEY = re.compile(r"^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(?:256|384|521)|"
                  r"sk-ssh-ed25519@openssh\.com|sk-ecdsa-sha2-nistp256@openssh\.com)"
                  r"\s+([A-Za-z0-9+/=]+)(\s+.*)?$")
MARK = "gosbuild:"


def _keys_path(cfg):
    return cfg.authorized_keys.expanduser()


def _read_keys(cfg) -> list[str]:
    try:
        return _keys_path(cfg).read_text().splitlines()
    except FileNotFoundError:
        return []


def _write_keys(cfg, lines: list[str]) -> None:
    path = _keys_path(cfg)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".gosbuild-tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, path)


def _user_of(line: str) -> str | None:
    m = re.search(rf"\s{MARK}([a-z0-9_-]+)\s*$", line)
    return m.group(1) if m else None


def users(cfg) -> list[tuple[str, bool, str]]:
    result = []
    for line in _read_keys(cfg):
        name = _user_of(line)
        if name:
            keytype = next((p for p in line.split() if p.startswith(("ssh-", "ecdsa-", "sk-"))), "?")
            result.append((name, " --admin" in line.split('"')[1] if '"' in line else False,
                           keytype))
    return result


def add_user(cfg, name: str, key: str, admin: bool = False) -> None:
    if not _NAME.match(name):
        raise SystemExit(f"invalid user name {name!r} (lowercase letters, digits, - and _)")
    m = _KEY.match(key.strip())
    if not m:
        raise SystemExit("this does not look like an SSH public key "
                         "(expected the contents of a .pub file)")
    keytype, blob = m.group(1), m.group(2)
    lines = _read_keys(cfg)
    for line in lines:
        if blob in line.split() and _user_of(line) is None:
            raise SystemExit("this key is already in authorized_keys without restrictions; "
                             "use a separate key for gosbuild")
    lines = [line for line in lines if _user_of(line) != name and blob not in line.split()]
    command = f"{cfg.ssh_command} --user {name}" + (" --admin" if admin else "")
    lines.append(f'command="{command}",restrict {keytype} {blob} {MARK}{name}')
    _write_keys(cfg, lines)


def remove_user(cfg, name: str) -> bool:
    lines = _read_keys(cfg)
    kept = [line for line in lines if _user_of(line) != name]
    if len(kept) == len(lines):
        return False
    _write_keys(cfg, kept)
    return True


def _age(ts: float | None) -> str:
    if not ts:
        return "-"
    s = int(time.time() - ts)
    return f"{s // 86400}d" if s >= 86400 else f"{s // 3600}h{s % 3600 // 60:02d}m" if s >= 3600 \
        else f"{s // 60}m"


def status(cfg, store: Store) -> None:
    paused = store.paused()
    if paused:
        print(f"QUEUE PAUSED by {paused.get('by')}: {paused.get('reason') or 'no reason given'}")
    active = store.active()
    print("Active jobs:" if active else "No active jobs.")
    for j in active:
        extra = ""
        if j["state"] == RUNNING:
            pct = (j.get("progress") or {}).get("pct")
            extra = f" - {j.get('phase_title') or 'starting'}" + (f" {pct}%" if pct is not None else "")
        print(f"  #{j['id']} {j['state']:8} {j['user']:12} {j['target']} {j['variant']}{extra}")
    recent = [j for j in store.jobs() if j["state"] in TERMINAL][-10:]
    if recent:
        print("Recent jobs:")
    for j in recent:
        err = f" - {j['error']['summary']}" if j.get("error") else ""
        print(f"  #{j['id']} {j['state']:9} {j['user']:12} {j['target']} {j['variant']} "
              f"({_age(j.get('finished'))} ago){err}")
    print(f"Build outputs in {cfg.out_base} ({disk.free_gb(cfg.out_base):.0f} GiB free), "
          "least recently used first:")
    for o in disk.list_out_dirs(cfg):
        print(f"  {o.name:40} last used {_age(o.last_used)} ago"
              + ("" if o.complete else " (no complete build)"))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="gosbuild-admin", description=__doc__)
    p.add_argument("--config")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="queue, recent jobs, disk")
    sp = sub.add_parser("pause", help="stop starting new jobs (the running one finishes)")
    sp.add_argument("reason", nargs="*")
    sub.add_parser("resume", help="start jobs again")
    sp = sub.add_parser("cancel", help="cancel a job")
    sp.add_argument("id", type=int)
    sp = sub.add_parser("add-user", help="allow an SSH public key to use the service")
    sp.add_argument("name")
    sp.add_argument("key", help="public key text, a .pub file, or - for stdin")
    sp.add_argument("--admin", action="store_true", help="may cancel other people's jobs, pause")
    sp = sub.add_parser("remove-user", help="revoke a user's key")
    sp.add_argument("name")
    sub.add_parser("users", help="list users")
    sp = sub.add_parser("rm-out", help="delete a build output directory (see status)")
    sp.add_argument("name")
    args = p.parse_args(argv)

    cfg = config.load(args.config)
    store = Store(cfg.state_dir)
    me = os.environ.get("SUDO_USER") or os.environ.get("USER") or "admin"

    if args.cmd == "status":
        status(cfg, store)
    elif args.cmd == "pause":
        store.set_paused(me, " ".join(args.reason))
        print("Queue paused. The running job (if any) finishes; new jobs wait.")
    elif args.cmd == "resume":
        store.clear_paused()
        print("Queue resumed.")
    elif args.cmd == "cancel":
        if not store.load(args.id):
            raise SystemExit(f"job {args.id} does not exist")
        print(f"Job {args.id} was {store.request_cancel(args.id, me)}.")
    elif args.cmd == "add-user":
        key = args.key
        if key == "-":
            key = sys.stdin.read()
        elif os.path.isfile(key):
            key = open(key).read()
        add_user(cfg, args.name, key, args.admin)
        print(f"User {args.name} added to {_keys_path(cfg)}.")
    elif args.cmd == "remove-user":
        print(f"User {args.name} removed." if remove_user(cfg, args.name)
              else f"No user named {args.name}.")
    elif args.cmd == "users":
        for name, admin, keytype in users(cfg):
            print(f"{name:20} {'admin' if admin else 'tester':7} {keytype}")
    elif args.cmd == "rm-out":
        with store.lock():
            if any(j["state"] == RUNNING for j in store.active()):
                raise SystemExit("a job is running; pause the queue and wait for it first")
            victim = cfg.out_base / args.name
            if "/" in args.name or args.name.startswith(".") or disk.output_marker(victim) is None:
                raise SystemExit(f"no build output named {args.name}")
            trash = victim.with_name(f".trash-{victim.name}-{int(time.time())}")
            os.rename(victim, trash)
        disk.purge_trash(cfg)
        print(f"Deleted {victim}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
