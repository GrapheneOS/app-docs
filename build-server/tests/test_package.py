from contextlib import closing
from unittest.mock import Mock

import pytest

from gosbuild import config, disk, package, store
from gosbuild.context import Cancelled, Context, StepError
from gosbuild.targets import Target


@pytest.fixture
def build(tmp_path):
    cfg = config.Config(tree=tmp_path, artifacts_dir=tmp_path / "artifacts",
                        artifacts_keep=1, artifacts_min_free_gb=0)
    jobs = store.Store(tmp_path / "state")
    jobs.init_dirs()
    spec = dict(user="alice", target="tokay", product="tokay", variant="user")
    previous = jobs.create(spec)
    old = cfg.artifacts_dir / str(previous["id"]) / "old.zip"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"retained image")
    jobs.finish(previous["id"], store.DONE, artifact={"name": old.name})
    job = jobs.create(spec)
    out = tmp_path / "out"
    out.mkdir()
    (out / "android-info.txt").write_text("board=tokay")
    (out / "system.img").write_bytes(b"new image")
    with closing(Context(cfg, jobs, job, jobs.log_path(job["id"]))) as ctx:
        yield ctx, Target("tokay", "tokay", "device"), out, old


@pytest.mark.parametrize("kind", ["device", "emulator"])
def test_missing_images_preserve_retained_artifact(build, kind, monkeypatch):
    ctx, target, out, old = build
    (out / "system.img").unlink()
    ctx.cfg.artifacts_min_free_gb = 1
    monkeypatch.setattr(disk, "free_gb", lambda path: 0)
    if kind == "emulator":
        target = Target("emulator", "sdk_phone64_x86_64", kind)
    with pytest.raises(StepError, match="did not produce"):
        package.package(ctx, target, out)
    assert list(ctx.cfg.artifacts_dir.iterdir()) == [old.parent]
    assert old.read_bytes() == b"retained image"
    assert not ctx.store.load(1)["artifact"].get("expired")


@pytest.mark.parametrize("error", [OSError, Cancelled])
def test_failed_packaging_cleans_partial_files(build, monkeypatch, error):
    ctx, target, out, old = build
    monkeypatch.setattr(package, "sha256_file", Mock(side_effect=error))
    with pytest.raises(error):
        package.package(ctx, target, out)
    assert list(ctx.cfg.artifacts_dir.iterdir()) == [old.parent]
    assert old.read_bytes() == b"retained image"
    assert not ctx.store.load(1)["artifact"].get("expired")


def test_count_retention_waits_for_checksum(build, monkeypatch):
    ctx, target, out, old = build
    checksum = package.sha256_file

    def verify(path):
        assert old.is_file()
        assert not (ctx.cfg.artifacts_dir / "2").exists()
        return checksum(path)

    monkeypatch.setattr(package, "sha256_file", verify)
    artifact = package.package(ctx, target, out)
    assert not old.parent.exists()
    assert ctx.store.load(1)["artifact"]["expired"]
    assert checksum(ctx.cfg.artifacts_dir / "2" / artifact["name"]) == artifact["sha256"]


def test_low_space_can_reclaim_before_packaging(build, monkeypatch):
    ctx, target, out, old = build
    ctx.cfg.artifacts_keep = 12
    ctx.cfg.artifacts_min_free_gb = 1
    monkeypatch.setattr(disk, "free_gb", lambda path: 0 if old.exists() else 2)
    artifact = package.package(ctx, target, out)
    assert ctx.store.load(1)["artifact"]["expired"]
    assert (ctx.cfg.artifacts_dir / "2" / artifact["name"]).is_file()
