"""The installer, with its paths moved to a temporary directory."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from gosbuild.store import Store

ROOT = Path(__file__).resolve().parent.parent


class Server:
    def __init__(self, tmp: Path):
        self.lib = tmp / "opt/gosbuild/lib"
        self.lib.mkdir(parents=True)
        (self.lib / "old").touch()
        for name in ("etc/gosbuild", "etc/systemd/system", "etc/apparmor.d", "usr/local/bin", "bin"):
            (tmp / name).mkdir(parents=True)
        for name in ("server", "client"):
            shutil.copytree(ROOT / name, tmp / "src" / name)
        self.script = tmp / "src/server/install.sh"
        text = self.script.read_text().replace(' -o "$BUILD_USER" -g "$BUILD_USER"', "")
        for prefix in ("/opt/", "/etc/", "/usr/local/bin/"):
            text = text.replace(prefix, f"{tmp}{prefix}")
        self.script.write_text(text)
        self.calls = tmp / "calls"
        self.calls.touch()
        for name, body in {"id": '[ "$1" = -un ] && echo build || echo 0',
                           "systemctl": f'echo "$1" >> {self.calls}', "apparmor_parser": ":"}.items():
            (tmp / "bin" / name).write_text(f"#!/bin/sh\n{body}\n")
            (tmp / "bin" / name).chmod(0o755)
        self.config = tmp / "etc/gosbuild/config.toml"
        self.config.write_text("".join(f'{key} = "{tmp / key}"\n' for key in (
            "tree", "state_dir", "out_base", "artifacts_dir")))
        self.env = dict(os.environ, PATH=f"{tmp}/bin:{os.environ['PATH']}",
                        GOSBUILD_CONFIG=str(self.config))
        self.store = Store(tmp / "state_dir")
        self.store.init_dirs()

    def install(self, *args):
        proc = subprocess.run(["sh", str(self.script), *args], env=self.env,
                              capture_output=True, text=True)
        print(proc.stdout, proc.stderr)
        return proc

    def restarted(self):
        return "restart" in self.calls.read_text().split()


@pytest.fixture
def server(tmp_path):
    return Server(tmp_path)


def test_idle_worker_is_restarted(server):
    assert server.install().returncode == 0
    assert server.restarted()
    assert (server.lib / "gosbuild/worker.py").is_file() and not (server.lib / "old").exists()


def test_running_job_is_not_interrupted(server):
    server.store.create(dict(user="alice", target="tokay", product="tokay", variant="user"))
    server.store.claim_next()
    p = server.install()
    assert p.returncode == 0 and "a job is running" in p.stdout
    assert not server.restarted()
    assert server.install("--restart").returncode == 0
    assert server.restarted()


def test_unknown_status_does_not_restart(server):
    server.store.jobs_dir.rmdir()
    server.store.jobs_dir.touch()
    p = server.install()
    assert p.returncode == 1 and "cannot tell whether a job is running" in p.stderr
    assert not server.restarted()


def test_rejected_config_changes_nothing(server):
    server.config.write_text("removed_setting = 1\n")
    p = server.install()
    assert p.returncode == 1 and "removed_setting" in p.stderr
    assert server.calls.read_text() == ""
    assert [f.name for f in server.lib.iterdir()] == ["old"]
