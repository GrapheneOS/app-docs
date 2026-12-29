import errno
import io
import json
import subprocess
import time
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest

from gosbuild import (admin, build, changes, config, disk, gitops, pipeline, store, tree,
                      worker)
from gosbuild.context import Cancelled, Context, StepError

GH = "https://github.com/GrapheneOS/platform_packages_apps_Contacts"


def test_example_disk_settings_are_top_level(tmp_path):
    example = Path(__file__).resolve().parents[1] / "server/config.example.toml"
    text = example.read_text().replace("# min_free_new_gb = 200", "min_free_new_gb = 7")
    text = text.replace("# artifacts_keep = 12", "artifacts_keep = 2")
    path = tmp_path / "config.toml"
    path.write_text(text)
    cfg = config.load(path)
    assert cfg.min_free_new_gb == 7
    assert cfg.artifacts_keep == 2
    assert cfg.env["USE_CCACHE"] == "1"


@pytest.mark.parametrize("url,kind,ref", [
    (GH + "/pull/134", "pr", "refs/pull/134/head"),
    (GH + "/pull/134/files", "pr", "refs/pull/134/head"),
    (GH + "/tree/some/branch", "branch", "refs/heads/some/branch"),
    ("https://gitlab.com/grapheneos/foo/-/merge_requests/7", "pr", "refs/merge-requests/7/head"),
])
def test_parse_refs(url, kind, ref):
    c = changes.parse(url)
    assert (c.kind, c.ref) == (kind, ref)
    assert changes.Change.from_json(c.to_json()) == c


def test_parse_pr_at_commit_and_commit():
    sha = "bd19592e089d0a8c2ac3518e0cb586edfd94cf59"
    c = changes.parse(GH + "/pull/131/changes/" + sha)
    assert (c.kind, c.number, c.sha, c.pick) == ("pr", 131, sha, False)
    c = changes.parse(GH + "/commit/" + sha)
    assert (c.kind, c.sha, c.pick) == ("commit", sha, True)
    c = changes.parse("packages/apps/Foo=" + GH + "/pull/1")
    assert c.path == "packages/apps/Foo"


def test_gitlab_subgroups_in_mr_lookup(monkeypatch):
    change = changes.parse("https://gitlab.com/group/sub/team/app/-/merge_requests/7")
    lookup = Mock(return_value=io.BytesIO(b'{"target_branch":"main"}'))
    monkeypatch.setattr("urllib.request.urlopen", lookup)
    assert gitops.pr_target_branch(Mock(cfg=config.Config()), change) == "main"
    assert lookup.call_args.args[0].full_url == (
        "https://gitlab.com/api/v4/projects/group%2Fsub%2Fteam%2Fapp/merge_requests/7")
    assert change.clone_url == "https://gitlab.com/group/sub/team/app"


def http_error(code):
    return HTTPError("https://api.github.com", code, "failed", {}, None)


@pytest.mark.parametrize("failure", [OSError("connection reset"), http_error(502),
                                     io.BytesIO(b'{"message": "try again"}')])
def test_target_branch_lookup_is_retried(monkeypatch, failure):
    monkeypatch.setattr("urllib.request.urlopen", Mock(
        side_effect=[failure, io.BytesIO(b'{"base": {"ref": "main"}}')]))
    ctx = Mock(cfg=config.Config())
    assert gitops.pr_target_branch(ctx, changes.parse(GH + "/pull/1")) == "main"
    ctx.sleep.assert_called_once()


@pytest.mark.parametrize("failure,attempts", [(OSError("connection reset"), 3),
                                              (http_error(403), 1)])
def test_target_branch_lookup_failure_is_an_error(monkeypatch, failure, attempts):
    lookup = Mock(side_effect=failure)
    monkeypatch.setattr("urllib.request.urlopen", lookup)
    with pytest.raises(StepError, match="could not find out which branch") as e:
        gitops.pr_target_branch(Mock(cfg=config.Config()), changes.parse(GH + "/pull/1"))
    assert str(failure) in e.value.detail
    assert lookup.call_count == attempts


def test_target_branch_of_a_host_without_api():
    ctx = Mock(cfg=config.Config(pr_api={}))
    assert gitops.pr_target_branch(ctx, changes.parse(GH + "/pull/1")) is None
    assert "cannot look up on github.com" in ctx.msg.call_args.args[0]


@pytest.mark.parametrize("bad", ["", "tokay", "https://example.com/a/b/pull/1", GH,
                                 GH + "/commit/abc", GH + "/pull/x"])
def test_parse_rejects(bad):
    with pytest.raises(changes.ChangeError):
        changes.parse(bad)


def test_progress_and_build_number():
    assert build.parse_progress("[ 42% 123/456] //foo:bar clang x.c") == (42, 123, 456, "//foo:bar clang x.c")
    assert build.parse_progress("[100% 5/5 1m2s remaining] done")[0] == 100
    assert build.parse_progress("ninja: no work to do") is None
    assert build.build_number(107, now=0) == "1970010107"


def test_failure_summary(tmp_path):
    (tmp_path / "error.log").write_text("FAILED: out/foo.o\nfoo.c:1: error: nope\n")
    assert "foo.c:1" in build.summarize_failure(tmp_path, time.time() - 5, ["noise"])
    tail = ["ok", "ok", "error: bad Android.bp", "more"]
    assert build.summarize_failure(tmp_path, time.time() + 100, tail).endswith("more")


@pytest.mark.parametrize("code", [0, 7])
def test_run_waits_after_output_closes(tmp_path, code):
    with closing(Context(config.Config(), None, None, tmp_path / "log")) as ctx:
        result = ctx.run(["sh", "-c", f"printf partial; exec 1>&- 2>&-; sleep 0.1; exit {code}"],
                         check=False)
    assert result.rc == code
    assert result.tail == ["partial"]


def test_run_honors_cancel_after_output_closes(tmp_path):
    s = store.Store(tmp_path)
    s.init_dirs()
    job = s.create({"user": "alice"})
    with closing(Context(config.Config(), s, job, s.log_path(job["id"]))) as ctx:
        with pytest.raises(Cancelled, match="alice"):
            ctx.run(["sh", "-c", "exec 1>&- 2>&-; sleep 0.1; printf alice >cancel; sleep 4"],
                    cwd=s.job_dir(job["id"]))


def test_store_queue(tmp_path):
    s = store.Store(tmp_path)
    s.init_dirs()
    a = s.create({"user": "a"})
    b = s.create({"user": "b"})
    assert [j["id"] for j in s.active()] == [a["id"], b["id"]]
    assert s.claim_next()["id"] == a["id"]
    assert s.request_cancel(b["id"], "b") == store.QUEUED
    assert s.load(b["id"])["state"] == store.CANCELLED
    assert s.request_cancel(a["id"], "x") == store.RUNNING
    assert s.cancel_requested(a["id"]) == "x"
    assert s.claim_next() is None


def test_pause_blocks_claim_until_resume(tmp_path):
    worker = store.Store(tmp_path)
    worker.init_dirs()
    job = worker.create({"user": "alice"})
    administrator = store.Store(tmp_path)
    administrator.set_paused("admin", "maintenance")
    assert worker.claim_next() is None
    assert worker.load(job["id"])["state"] == store.QUEUED
    administrator.clear_paused()
    assert worker.claim_next()["id"] == job["id"]
    administrator.set_paused("admin")
    assert worker.load(job["id"])["state"] == store.RUNNING


def test_disk_lru(tmp_path):
    cfg = config.Config(out_base=tmp_path)
    for i, name in enumerate(["tokay-userdebug", "husky-user", "emu-userdebug"]):
        disk.mark_used(tmp_path / name, name.split("-")[0], name.split("-")[1], i)
        time.sleep(0.02)
    disk.mark_used(tmp_path / "tokay-userdebug", "tokay", "userdebug", 9, complete=True)
    dirs = disk.list_out_dirs(cfg)
    assert [d.name for d in dirs] == ["husky-user", "emu-userdebug", "tokay-userdebug"]
    assert disk.pick_victim(dirs, tmp_path / "husky-user").name == "emu-userdebug"
    assert disk.pick_victim(dirs[:1], tmp_path / "husky-user") is None


def test_evict_only_managed_outputs(tmp_path):
    cfg = config.Config(out_base=tmp_path / "out", tree=tmp_path / "tree")
    ctx = Mock(cfg=cfg)
    managed = cfg.out_dir("tokay", "user")
    disk.mark_used(managed, "tokay", "user", 1)
    other = cfg.out_dir("husky", "user")
    other.mkdir()
    (other / "keep").write_text("unmanaged")
    with pytest.raises(StepError):
        disk.ensure_space(ctx, other)
    assert disk.evict_one(ctx, protect=None)
    assert not managed.exists()
    assert not disk.evict_one(ctx, protect=None)
    assert (other / "keep").read_text() == "unmanaged"
    with pytest.raises(StepError):
        disk.delete_dir(ctx, other)
    with pytest.raises(StepError):
        disk.mark_used(other, "husky", "user", 2)
    assert not (other / disk.MARKER).exists()


def test_disk_skips_invalid_markers_and_links(tmp_path):
    cfg = config.Config(out_base=tmp_path / "out")
    out = cfg.out_dir("tokay", "user")
    out.mkdir(parents=True)
    marker = out / disk.MARKER
    meta = dict(product="tokay", variant="user", last_used=1, last_job=2)
    for data in ["{", "[]", "{}", json.dumps(dict(meta, product="husky")),
                 json.dumps(dict(meta, last_used="invalid")), json.dumps(dict(meta, last_job=None))]:
        marker.write_text(data)
        assert disk.list_out_dirs(cfg) == []
    external = tmp_path / "external" / out.name
    disk.mark_used(external, "tokay", "user", 1)
    marker.unlink()
    marker.symlink_to(external / disk.MARKER)
    assert disk.list_out_dirs(cfg) == []
    out.rename(tmp_path / "moved")
    out.symlink_to(external)
    assert disk.list_out_dirs(cfg) == []


def test_purge_only_managed_trash(tmp_path):
    cfg = config.Config(out_base=tmp_path)
    old = cfg.out_dir("tokay", "user")
    disk.mark_used(old, "tokay", "user", 1)
    trash = old.rename(tmp_path / ".trash-tokay-user-123")
    other = tmp_path / ".trash-husky-user-123"
    other.mkdir()
    disk.purge_trash(cfg)
    assert not trash.exists()
    assert other.is_dir()


def test_interrupted_deletion_is_finished_later(tmp_path):
    cfg = config.Config(out_base=tmp_path)
    out = cfg.out_dir("tokay", "user")
    disk.mark_used(out, "tokay", "user", 1)
    (out / "soong").mkdir()

    def cancelled(cmd, **kwargs):
        subprocess.run(cmd, check=True)
        raise Cancelled("alice")

    with pytest.raises(Cancelled):
        disk.delete_dir(Mock(cfg=cfg, run=cancelled), out)
    (trash,) = tmp_path.iterdir()
    assert [p.name for p in trash.iterdir()] == [disk.MARKER]
    disk.purge_trash(cfg)
    assert not trash.exists()


@pytest.fixture
def full_disk(tmp_path, monkeypatch):
    """A running and a queued job; nothing can be written while a build output exists."""
    cfg = config.Config(tree=tmp_path / "tree", out_base=tmp_path / "out",
                        state_dir=tmp_path / "state", artifacts_dir=tmp_path / "artifacts")
    cfg.artifacts_dir.mkdir()
    s = store.Store(cfg.state_dir)
    s.init_dirs()
    for user in ("alice", "bob"):
        s.create(dict(user=user, target="tokay", product="tokay", variant="user", kind="device"))
    s.claim_next()
    for path in (s.log_path(1), s.events_path(1), cfg.state_dir / "recovery.log"):
        path.symlink_to("/dev/full")
    out = cfg.out_dir("tokay", "user")
    disk.mark_used(out, "tokay", "user", 1)
    save = store.Store.save

    def save_if_space(self, job):
        if out.exists():
            raise OSError(errno.ENOSPC, "No space left on device")
        save(self, job)

    monkeypatch.setattr(store.Store, "save", save_if_space)
    return cfg, s, out


def test_job_ends_on_a_full_disk(full_disk, monkeypatch):
    cfg, s, out = full_disk
    monkeypatch.setattr(pipeline, "_run_steps", lambda ctx, target: ctx.msg("building"))
    restore = Mock()
    monkeypatch.setattr(tree, "restore", restore)
    assert pipeline.run_job(cfg, s, s.load(1))["state"] == store.DONE
    restore.assert_called_once()
    assert not out.exists()
    assert [j["state"] for j in s.jobs()] == [store.DONE, store.QUEUED]


def test_worker_recovers_on_a_full_disk(full_disk):
    cfg, s, out = full_disk
    partial = cfg.artifacts_dir / ".job1-abc/gos.zip"
    finished = cfg.artifacts_dir / "7/gos.zip"
    for path in (partial, finished):
        path.parent.mkdir()
        path.write_bytes(b"image")
    with closing(Context(cfg, s, None, cfg.state_dir / "recovery.log")) as ctx:
        worker.recover(ctx)
    assert not out.exists()
    assert [j["state"] for j in s.jobs()] == [store.FAILED, store.QUEUED]
    assert list(cfg.artifacts_dir.iterdir()) == [finished.parent]
    assert finished.exists()


@pytest.mark.parametrize("code,state_dir", [(errno.EIO, ""), (errno.ENOSPC, "/proc")])
def test_outputs_are_kept_when_deleting_them_does_not_help(tmp_path, code, state_dir):
    cfg = config.Config(out_base=tmp_path, state_dir=Path(state_dir or tmp_path))
    out = cfg.out_dir("tokay", "user")
    disk.mark_used(out, "tokay", "user", 1)
    with pytest.raises(OSError):
        disk.write_state(Mock(cfg=cfg), Mock(side_effect=OSError(code, "failed")))
    assert out.exists()


def test_admin_rm_out_requires_marker(tmp_path, monkeypatch):
    cfg = config.Config(out_base=tmp_path / "out", state_dir=tmp_path)
    monkeypatch.setattr(config, "load", lambda path: cfg)
    path = cfg.out_dir("tokay", "user")
    disk.mark_used(path, "tokay", "user", 1)
    assert admin.main(["rm-out", path.name]) == 0
    assert not path.exists()
    path.mkdir()
    with pytest.raises(SystemExit, match="no build output"):
        admin.main(["rm-out", path.name])
    assert path.exists()


def test_users(tmp_path):
    cfg = config.Config(authorized_keys=tmp_path / "ak")
    (tmp_path / "ak").write_text("ssh-ed25519 AAAAadmin me@host\n")
    admin.add_user(cfg, "alice", "ssh-ed25519 AAAAalice alice@pc")
    admin.add_user(cfg, "bob", "ssh-ed25519 AAAAbob", admin=True)
    admin.add_user(cfg, "alice", "ssh-ed25519 AAAAalice2")  # replaces the key
    text = (tmp_path / "ak").read_text()
    assert "AAAAadmin me@host" in text and "AAAAalice " not in text
    assert 'command="/opt/gosbuild/bin/gosbuild-ssh --user alice",restrict ssh-ed25519 AAAAalice2' in text
    assert admin.users(cfg) == [("bob", True, "ssh-ed25519"), ("alice", False, "ssh-ed25519")]
    with pytest.raises(SystemExit):
        admin.add_user(cfg, "eve", "ssh-ed25519 AAAAadmin")  # unrestricted key
    with pytest.raises(SystemExit):
        admin.add_user(cfg, "eve", 'command="x" ssh-ed25519 AAAA')
    assert admin.remove_user(cfg, "bob") and not admin.remove_user(cfg, "bob")
