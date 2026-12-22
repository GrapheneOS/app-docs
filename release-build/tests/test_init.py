"""Which user runs what in the build VMs. The scripts themselves only run in a VM."""

import importlib.machinery
import importlib.util
from pathlib import Path

import pytest

GUEST = Path(__file__).resolve().parents[1] / "guest"
DISKS = {name: f"/dev/{name}" for name in ("job", "toolchain", "scratch", "output", "status")}
FETCH = {"step": "fetch", "tasks": [":app:assembleRelease"]}
BUILD = {"step": "build", "tasks": [":app:assembleRelease"], "collect": ["app/*.apk"]}


@pytest.fixture
def init(monkeypatch):
    loader = importlib.machinery.SourceFileLoader("guest_init", str(GUEST / "init"))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("guest_init", loader))
    monkeypatch.setattr("sys.dont_write_bytecode", True)
    loader.exec_module(module)

    module.events = []
    module.exit_codes = {}

    def run_as(user, argv, env, cwd):
        script = next((Path(arg).name for arg in argv if arg.startswith("/job/guest/")), Path(argv[0]).name)
        module.events.append((script, user, argv, env))
        return module.exit_codes.get(script, 0)

    monkeypatch.setattr(module, "setup", lambda disks: module.events.append(("setup",)))
    monkeypatch.setattr(module, "start_proxy_bridge", lambda: module.events.append(("bridge",)))
    monkeypatch.setattr(module, "run_as", run_as)
    return module


def names(init):
    return [event[0] for event in init.events]


def test_build_filters_the_input_before_the_builder_runs(init):
    assert init.run_job(BUILD, DISKS | {"input": "/dev/input"}) == 0

    assert names(init) == ["setup", "depfilter.py", "cp", "release-step"]
    _, filter_run, *builder_runs = init.events
    assert filter_run[1] == init.FILTER
    assert filter_run[2][filter_run[2].index("--input") + 1] == "/dev/input"
    # The pins come from the source on the read-only job disk, not from the builder's copy.
    assert filter_run[2][filter_run[2].index("--source") + 1] == "/job/src"
    deps = filter_run[2][filter_run[2].index("--output") + 1]
    for _, user, argv, env in builder_runs:
        assert user == init.BUILDER
        assert "/dev/input" not in argv and "/dev/input" not in env.values()
    command = builder_runs[-1][2]
    assert command[command.index("--deps") + 1] == deps


def test_build_stops_when_the_filter_fails(init):
    init.exit_codes["depfilter.py"] = 1

    assert init.run_job(BUILD, DISKS | {"input": "/dev/input"}) == 1

    assert names(init) == ["setup", "depfilter.py"]


def test_step_does_not_run_without_its_source(init):
    init.exit_codes["cp"] = 1

    assert init.run_job(FETCH, DISKS) == 1

    assert names(init) == ["setup", "bridge", "cp"]


def test_fetch_runs_as_the_builder_with_the_proxy(init):
    assert init.run_job(FETCH, DISKS) == 0

    assert names(init) == ["setup", "bridge", "cp", "release-step"]
    assert {event[1] for event in init.events[2:]} == {init.BUILDER}
    assert "--proxy" in init.events[-1][2] and "--deps" not in init.events[-1][2]


def test_users_are_distinct(init):
    assert len({0, init.BUILDER, init.FILTER, init.NOBODY}) == 4


def test_harden_sets_every_sysctl_and_fails_on_a_missing_one(init, tmp_path):
    for name in init.SYSCTLS:
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("")

    init.harden(tmp_path)

    assert {name: (tmp_path / name).read_text() for name in init.SYSCTLS} == init.SYSCTLS

    (tmp_path / "kernel/io_uring_disabled").unlink()
    with pytest.raises(FileNotFoundError):
        init.harden(tmp_path)
