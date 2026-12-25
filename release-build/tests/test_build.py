import contextlib
import importlib.machinery
import importlib.util
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "build"


def load_build():
    loader = importlib.machinery.SourceFileLoader("release_build", str(SCRIPT))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("release_build", loader))
    loader.exec_module(module)
    return module


@pytest.fixture
def build(tmp_path, monkeypatch):
    """The build script with a fake machine and VMs, and a project named Backup to build."""
    module = load_build()
    (tmp_path / "Backup").mkdir()

    @contextlib.contextmanager
    def proxy(run_dir):
        yield type("Proxy", (), {"net_dir": os.path.join(run_dir, "net")})

    def run_step(machine, step, *, run_dir, **kwargs):
        for name in (f"{step}-output.img", f"{step}.log"):
            Path(run_dir, name).write_text("")
        return os.path.join(run_dir, f"{step}-output.img")

    def extract(disk, dest, patterns, max_bytes):
        os.mkdir(dest)
        Path(dest, "app.apk").write_text("apk")
        return ["app.apk"]

    monkeypatch.setattr(module.steps, "resolve_commit", lambda project, rev: "c" * 40)
    monkeypatch.setattr(module.steps, "prepare", lambda *args: ("machine", []))
    monkeypatch.setattr(module.steps, "check_space", lambda cache: None)
    monkeypatch.setattr(module.steps, "run_step", run_step)
    monkeypatch.setattr(module.network, "Proxy", proxy)
    monkeypatch.setattr(module.unpack, "extract", extract)
    monkeypatch.setattr(sys, "argv", [
        "build", str(tmp_path / "Backup"), "v1", "--out", str(tmp_path / "out"), "--cache", str(tmp_path / "cache"),
    ])
    handlers = {number: signal.getsignal(number) for number in module.STOP_SIGNALS}
    umask = os.umask(0o077)
    yield module
    os.umask(umask)
    for number, handler in handlers.items():
        signal.signal(number, handler)


def files_of_the_run(tmp_path):
    (run_dir,) = (tmp_path / "cache/runs").iterdir()
    return sorted(os.listdir(run_dir))


def test_build_keeps_only_the_logs(build, tmp_path):
    build.main()
    assert (tmp_path / "out/app.apk").read_text() == "apk"
    assert files_of_the_run(tmp_path) == ["build.log", "fetch.log"]
    assert sorted(os.listdir(tmp_path)) == ["Backup", "cache", "out"]


def test_failed_build_keeps_only_the_logs(build, tmp_path, monkeypatch):
    def extract(disk, dest, patterns, max_bytes):
        raise build.Error("bad output")

    monkeypatch.setattr(build.unpack, "extract", extract)
    with pytest.raises(SystemExit, match="release-build: bad output"):
        build.main()
    assert files_of_the_run(tmp_path) == ["build.log", "fetch.log"]
    assert sorted(os.listdir(tmp_path)) == ["Backup", "cache"]


@pytest.mark.parametrize("mode", [0o500, 0o600])
def test_unwritable_out_is_found_before_the_build(build, tmp_path, monkeypatch, mode):
    parent = tmp_path / "parent"
    parent.mkdir()
    parent.chmod(mode)
    monkeypatch.setattr(sys, "argv", [*sys.argv, "--out", str(parent / "out")])
    with pytest.raises(SystemExit, match=f"release-build: cannot write to {parent}$"):
        build.main()
    assert not (tmp_path / "cache").exists()


def test_unwritable_cache_is_an_error(build, tmp_path):
    (tmp_path / "cache").mkdir(mode=0o500)
    with pytest.raises(SystemExit, match="release-build: cannot use the cache: .*Permission denied"):
        build.main()


def test_too_little_space_is_found_before_the_vms(build, tmp_path, monkeypatch):
    def check_space(cache):
        assert cache == str(tmp_path / "cache")
        raise build.Error("no space")

    monkeypatch.setattr(build.steps, "check_space", check_space)
    with pytest.raises(SystemExit, match="release-build: no space"):
        build.main()
    assert not (tmp_path / "cache/runs").exists()


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGHUP])
def test_signal_removes_the_disks(build, tmp_path, monkeypatch, number):
    run_step = build.steps.run_step

    def interrupted(machine, step, **kwargs):
        run_step(machine, step, **kwargs)
        signal.raise_signal(number)

    monkeypatch.setattr(build.steps, "run_step", interrupted)
    signal.signal(number, signal.SIG_DFL)
    with pytest.raises(SystemExit) as e:
        build.main()
    assert e.value.code == 128 + number
    assert files_of_the_run(tmp_path) == ["fetch.log"]


def test_nohup_still_works(build):
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    build.handle_stop_signals()
    assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN


def test_file_modes_do_not_depend_on_the_umask(build, tmp_path):
    # The fixture sets umask 077, and the guest could not read files made with it.
    build.main()
    assert (tmp_path / "out/app.apk").stat().st_mode & 0o777 == 0o644
    assert os.umask(0o022) == 0o022


def test_help():
    result = subprocess.run([SCRIPT, "--help"], capture_output=True, text=True, check=True)
    assert "PROJECT REV" in result.stdout
