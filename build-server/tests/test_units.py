import time

import pytest

from gosbuild import admin, build, changes, config, disk, store

GH = "https://github.com/GrapheneOS/platform_packages_apps_Contacts"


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
