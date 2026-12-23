"""End to end on a fake source tree: client -> ssh command -> queue -> worker."""

import hashlib
import json
import os
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CONTACTS = "GrapheneOS/platform_packages_apps_Contacts"
GH = "https://github.com/" + CONTACTS

FAKE_REPO = r'''#!/usr/bin/env python3
import subprocess, sys, xml.etree.ElementTree as ET
from pathlib import Path
top = Path.cwd()
if sys.argv[1] == "init":
    branch = sys.argv[sys.argv.index("-b") + 1]
    (top / ".repo/branch").write_text(branch)
    manifest = top / ".repo/branches" / branch
    if manifest.is_file():
        (top / ".repo/manifests/default.xml").write_text(manifest.read_text())
    sys.exit(0)
assert sys.argv[1] == "sync", sys.argv
root = ET.parse(top / ".repo/manifests/default.xml").getroot()
fetch = root.find("remote").get("fetch")
projects = root.findall("project")
for n, p in enumerate(projects, 1):
    wd = top / p.get("path")
    if "-l" not in sys.argv:
        subprocess.run(["git", "fetch", "-q", "--depth", "1", fetch + p.get("name"),
                        p.get("revision") or root.find("remote").get("revision")], cwd=wd, check=True)
        subprocess.run(["git", "update-ref", "refs/remotes/m/base", "FETCH_HEAD"], cwd=wd, check=True)
    subprocess.run(["git", "checkout", "-q", "--detach", "refs/remotes/m/base"], cwd=wd, check=True)
    print("Syncing: %d%% (%d/%d) %s" % (n * 100 // len(projects), n, len(projects), p.get("name")))
'''

ENVSETUP = r'''
lunch() { PRODUCT=${1%%-*}; VARIANT=${1##*-}; echo "lunch $1"; }
m() {
    dev=$PRODUCT; [ "$PRODUCT" = sdk_phone64_x86_64 ] && dev=emu64x
    out=$OUT_DIR/target/product/$dev
    mkdir -p "$out" "$OUT_DIR/soong"
    if [ "$PRODUCT" = tokay ] && [ ! -d vendor/google_devices/tokay ]; then
        echo "error: vendor module missing"; return 1
    fi
    echo "[ 10% 1/10] compiling"
    if [ -e packages/apps/Contacts/BREAK ]; then
        printf 'FAILED: Contacts.apk\nContacts.java:7: error: cannot find symbol FooBar\n' > "$OUT_DIR/error.log"
        echo "FAILED: Contacts.apk"; echo "ninja: build stopped: subcommand failed."
        return 1
    fi
    [ -e packages/apps/Contacts/SLOW ] && sleep 30
    cat packages/apps/Contacts/*.txt > "$out/system.img"
    echo "$VARIANT $BUILD_NUMBER" > "$out/boot.img"
    echo "board=$dev" > "$out/android-info.txt"
    echo "flash system" > "$out/fastboot-info.txt"
    [ $dev = emu64x ] && cp "$out/system.img" "$out/sdk-repo-linux-system-images.zip"
    echo "[100% 10/10] done"
}
'''


def git(wd, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@t")
    return subprocess.run(["git", *args], cwd=wd, check=True, capture_output=True, text=True,
                          env=env).stdout.strip()


def commit(wd, name, text, msg):
    (wd / name).write_text(text)
    git(wd, "add", "-A")
    git(wd, "commit", "-qm", msg)
    return git(wd, "rev-parse", "HEAD")


class Env:
    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.remotes = tmp / "remotes"
        self.tree = tmp / "tree"
        self.dl = tmp / "dl"
        self.cfg_path = tmp / "config.toml"
        self.worker = None
        self.make_remotes()
        self.make_tree()
        (tmp / "repo").write_text(FAKE_REPO)
        (tmp / "repo").chmod(0o755)
        fields = {
            "tree": self.tree, "state_dir": tmp / "state", "out_base": tmp / "out",
            "artifacts_dir": tmp / "artifacts", "client_file": ROOT / "client/gosbuild",
            "repo_cmd": tmp / "repo", "manifest_branch": "17",
        }
        text = "".join(f'{k} = "{v}"\n' for k, v in fields.items())
        text += ('sync_retries = 1\n' 'yarn_cmd = ["true"]\nmin_free_new_gb = 0\nmin_free_incremental_gb = 0\n'
                 'critical_free_gb = 0\nabort_free_gb = 0\nartifacts_min_free_gb = 0\n'
                 f'[url_rewrites]\n"https://github.com/" = "file://{self.remotes}/"\n'
                 f'[pr_api]\n"github.com" = "file://{tmp}/api/{{owner}}/{{repo}}/{{number}}.json"\n')
        self.api = tmp / "api" / CONTACTS
        self.api.mkdir(parents=True)
        for number, branch in {134: "17", 135: "17", 136: "17", 137: "17", 138: "main"}.items():
            (self.api / f"{number}.json").write_text(json.dumps({"base": {"ref": branch}}))
        self.cfg_path.write_text(text)
        for user in ("alice", "bob"):
            (tmp / f"ssh-{user}").write_text(
                f'#!/bin/sh\nSSH_ORIGINAL_COMMAND="$1" PYTHONPATH={ROOT}/server exec {sys.executable} '
                f'{ROOT}/server/bin/gosbuild-ssh --user {user} --config {self.cfg_path}\n')
            (tmp / f"ssh-{user}").chmod(0o755)

    def make_remotes(self):
        work = self.tmp / "work"
        self.shas = {}
        for name, files in {
            CONTACTS: {"a.txt": "base\n"},
            "GrapheneOS/adevtool": {"package.json": "{}", "yarn.lock": "",
                                    "config/device/tokay.yml": "device:\n  name: tokay\n",
                                    "bin/run": "#!/bin/sh\necho adevtool \"$@\"\n"
                                               "mkdir -p vendor/google_devices/$3\n"},
            "GrapheneOS/vendor_state": {"tokay.json": "{}"},
        }.items():
            wd = work / name
            wd.mkdir(parents=True)
            git(wd, "init", "-q", "-b", "17")
            for rel, text in files.items():
                (wd / rel).parent.mkdir(parents=True, exist_ok=True)
                (wd / rel).write_text(text)
            (wd / "bin/run").chmod(0o755) if "bin/run" in files else None
            git(wd, "add", "-A")
            git(wd, "commit", "-qm", "initial")
            bare = self.remotes / name
            bare.parent.mkdir(parents=True, exist_ok=True)
            git(work, "clone", "-q", "--bare", str(wd), str(bare))
        wd = work / CONTACTS
        base = git(wd, "rev-parse", "HEAD")
        self.shas["base"] = base

        def pr(number, name, text, msg, start=base):
            git(wd, "checkout", "-q", "--detach", start)
            sha = commit(wd, name, text, msg)
            git(wd, "push", "-q", str(self.remotes / CONTACTS), f"HEAD:refs/pull/{number}/head")
            return sha

        self.shas["pr134"] = pr(134, "pr134.txt", "from pr 134\n", "PR 134")
        self.shas["pr135"] = pr(135, "BREAK", "x", "PR 135 breaks the build")
        self.shas["pr136"] = pr(136, "a.txt", "conflicting\n", "PR 136 conflicts")
        self.shas["pr137"] = pr(137, "SLOW", "x", "PR 137 is slow")
        # a development branch that diverged from the OS branch, and a PR for it
        git(wd, "checkout", "-q", "--detach", base)
        self.shas["main"] = commit(wd, "a.txt", "rewritten on main\n", "main rewrite")
        git(wd, "push", "-q", str(self.remotes / CONTACTS), "HEAD:refs/heads/main")
        self.shas["pr138"] = pr(138, "pr138.txt", "from pr 138\n", "PR 138", self.shas["main"])
        # upstream moved on after the PRs were opened
        git(wd, "checkout", "-q", "17")
        for i in range(3):
            self.shas["tip"] = commit(wd, "a.txt", f"base\nupstream {i}\n", f"upstream {i}")
        self.shas["extra"] = commit(wd, "extra.txt", "extra\n", "extra commit")
        git(wd, "reset", "-q", "--hard", self.shas["tip"])
        git(wd, "push", "-q", str(self.remotes / CONTACTS), "17",
            f"{self.shas['extra']}:refs/heads/feature")

    def make_tree(self):
        t = self.tree
        (t / ".repo/manifests").mkdir(parents=True)
        (t / ".repo/manifest.xml").write_text('<manifest><include name="default.xml"/></manifest>')
        projects = {CONTACTS.split("/")[1]: "packages/apps/Contacts", "adevtool": "vendor/adevtool",
                    "vendor_state": "vendor/state"}
        (t / ".repo/manifests/default.xml").write_text(
            f'<manifest><remote name="grapheneos" fetch="file://{self.remotes}/GrapheneOS/" '
            'revision="refs/heads/17"/><default remote="grapheneos"/>'
            + "".join(f'<project name="{n}" path="{p}"/>' for n, p in projects.items())
            + "</manifest>")
        for name, path in projects.items():
            git(self.tmp, "clone", "-q", "--depth", "1", "-b", "17",
                f"file://{self.remotes}/GrapheneOS/{name}", str(t / path))
            git(t / path, "update-ref", "refs/remotes/m/base", "HEAD")
            git(t / path, "checkout", "-q", "--detach")
        (t / "build").mkdir()
        (t / "build/envsetup.sh").write_text(ENVSETUP)
        (t / "prebuilts").mkdir()

    def start_worker(self):
        self.worker = subprocess.Popen(
            [sys.executable, "-m", "gosbuild.worker", str(self.cfg_path)],
            env=dict(os.environ, PYTHONPATH=str(ROOT / "server"), PYTHONUNBUFFERED="1"))

    def stop_worker(self):
        if self.worker:
            self.worker.terminate()
            self.worker.wait(60)
            self.worker = None

    def client(self, *args, user="alice", timeout=120):
        env = dict(os.environ, GOSBUILD_SSH=str(self.tmp / f"ssh-{user}"),
                   XDG_CONFIG_HOME=str(self.tmp / "xdg"))
        proc = subprocess.run([sys.executable, str(ROOT / "client/gosbuild"), *args], env=env,
                              capture_output=True, text=True, timeout=timeout, cwd=self.tmp)
        print(proc.stdout, proc.stderr)
        return proc

    def contacts_head(self):
        wd = self.tree / "packages/apps/Contacts"
        assert git(wd, "status", "--porcelain") == ""
        return git(wd, "rev-parse", "HEAD")

    def job(self, job_id):
        return json.loads((self.tmp / "state/jobs" / str(job_id) / "job.json").read_text())


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    e.start_worker()
    yield e
    e.stop_worker()


def test_emulator_build_with_pr(env):
    p = env.client("build", "emulator", GH + "/pull/134", "-o", str(env.dl))
    assert p.returncode == 0, p.stderr
    assert "BUILD SUCCESSFUL" in p.stdout and "==> Building sdk_phone64_x86_64 userdebug" in p.stdout
    (zip_path,) = env.dl.glob("gos-emulator-userdebug-job1-*.zip")
    assert zip_path.read_text() == "base\nupstream 2\nfrom pr 134\n"  # merged onto the new tip
    job = env.job(1)
    assert job["artifact"]["sha256"] == hashlib.sha256(zip_path.read_bytes()).hexdigest()
    assert job["applied"][0]["mode"] == "merged"
    assert env.contacts_head() == env.shas["tip"]  # the tree is back to default
    assert not (env.tmp / "state/tree-dirty").exists()
    assert "Already downloaded" in env.client("download", "1", "-o", str(env.dl)).stdout


def test_download_defaults_to_callers_latest_job(env):
    p = env.client("download", "-o", str(env.dl))
    assert p.returncode == 1 and "no jobs yet" in p.stderr
    for user in ("alice", "bob"):
        assert env.client("build", "emulator", "--no-download", user=user).returncode == 0
    assert "Recently finished" in env.client("status").stdout
    p = env.client("download", "-o", str(env.dl))
    assert p.returncode == 0, p.stderr
    (download,) = env.dl.iterdir()
    assert download.name == env.job(1)["artifact"]["name"]
    assert hashlib.sha256(download.read_bytes()).hexdigest() == env.job(1)["artifact"]["sha256"]


def test_build_selects_manifest_before_sync(env):
    repo = env.tree / ".repo"
    manifest = repo / "manifests/default.xml"
    development = manifest.read_text()
    release = development.replace('path="packages/apps/Contacts"',
                                  f'path="packages/apps/Contacts" revision="{env.shas["base"]}"')
    tag = "2026120400"
    (repo / "branches/refs/tags").mkdir(parents=True)
    (repo / "branches/17").write_text(development)
    (repo / "branches/refs/tags" / tag).write_text(release)

    # The checkout was provisioned at a release, without a gosbuild switch marker.
    manifest.write_text(release)
    (repo / "branch").write_text(f"refs/tags/{tag}")
    p = env.client("build", "emulator", "-o", str(env.dl))
    assert p.returncode == 0, p.stdout
    (latest,) = env.dl.glob("*-job1-*.zip")
    assert latest.read_text() == "base\nupstream 2\n"
    assert (repo / "branch").read_text() == "17"

    p = env.client("build", "emulator", "--base", tag, "-o", str(env.dl))
    assert p.returncode == 0, p.stdout
    (tagged,) = env.dl.glob("*-job2-*.zip")
    assert tagged.read_text() == "base\n"
    assert (repo / "branch").read_text() == "17"
    assert env.contacts_head() == env.shas["tip"]


def test_submit_while_checked_out_manifest_lacks_project(env):
    repo = env.tree / ".repo"
    manifest = repo / "manifests/default.xml"
    (repo / "branches").mkdir()
    (repo / "branches/17").write_text(manifest.read_text())
    manifest.write_text(manifest.read_text().replace(
        '<project name="platform_packages_apps_Contacts" path="packages/apps/Contacts"/>', ''))
    p = env.client("build", "emulator", GH + "/pull/134", "--no-download")
    assert p.returncode == 0, p.stdout + p.stderr
    assert env.job(1)["applied"][0]["sha"] == env.shas["pr134"]


def test_release_only_device(env):
    wd = env.tmp / "work/GrapheneOS/adevtool"
    commit(wd, "config/device/legacy.yml", "device:\n  name: legacy\n", "release device")
    git(env.remotes / "GrapheneOS/adevtool", "fetch", "-q", str(wd), "HEAD:refs/heads/release")
    repo = env.tree / ".repo"
    development = (repo / "manifests/default.xml").read_text()
    (repo / "branches/refs/tags").mkdir(parents=True)
    (repo / "branches/17").write_text(development)
    (repo / "branches/refs/tags/2026120400").write_text(development.replace(
        'name="adevtool"', 'name="adevtool" revision="refs/heads/release"'))
    p = env.client("build", "legacy", "--base", "2026120400", "--no-download")
    assert p.returncode == 0, p.stdout + p.stderr
    assert env.job(1)["product"] == "legacy"
    assert not (env.tree / "vendor/adevtool/config/device/legacy.yml").exists()


def test_device_build_user_with_commit_and_branch(env):
    (env.tree / "packages/apps/Contacts/junk").write_text("left behind")  # a dirty tree is reset
    p = env.client("build", "tokay", "user", GH + "/commit/" + env.shas["extra"],
                   GH + "/pull/134", "-o", str(env.dl))
    assert p.returncode == 0, p.stdout + p.stderr
    assert "generating them with adevtool" in p.stdout
    (zip_path,) = env.dl.glob("gos-tokay-user-job1-*.zip")
    with zipfile.ZipFile(zip_path) as z:
        assert {"system.img", "boot.img", "android-info.txt", "fastboot-info.txt",
                "BUILD_INFO.txt"} <= set(z.namelist())
        assert z.read("system.img") == b"base\nupstream 2\nextra\nfrom pr 134\n"
        assert z.read("boot.img").startswith(b"user 20")
        assert "cherry-picked" in z.read("BUILD_INFO.txt").decode()
    assert env.contacts_head() == env.shas["tip"]
    assert (env.tmp / "out/tokay-user/.gosbuild-out.json").exists()
    # second build of the same target reuses the vendor module
    p = env.client("build", "tokay", "user", "--no-download")
    assert p.returncode == 0 and "are up to date" in p.stdout
    assert "tokay" in env.client("targets").stdout


def test_failed_build_shows_the_error(env):
    p = env.client("build", "emulator", GH + "/pull/135")
    assert p.returncode == 1
    assert "BUILD FAILED (job 1) while: Building" in p.stdout
    assert "Contacts.java:7: error: cannot find symbol FooBar" in p.stdout
    assert env.contacts_head() == env.shas["tip"]
    assert "cannot find symbol" in env.client("status", "1").stdout
    assert "FAILED: Contacts.apk" in env.client("log", "1").stdout


def test_conflict_and_as_is(env):
    p = env.client("build", "emulator", GH + "/pull/136")
    assert p.returncode == 1 and "a.txt" in p.stdout and "onflict" in p.stdout
    assert env.contacts_head() == env.shas["tip"]
    p = env.client("build", "emulator", GH + "/pull/136", "--as-is", "-o", str(env.dl))
    assert p.returncode == 0
    (zip_path,) = env.dl.glob("*.zip")
    assert zip_path.read_text() == "conflicting\n"
    assert env.contacts_head() == env.shas["tip"]


def test_as_is_rejects_replacing_an_earlier_change(env):
    p = env.client("build", "emulator", GH + "/pull/134", GH + "/tree/feature",
                   "--as-is", "-o", str(env.dl))
    assert p.returncode == 1
    assert "--as-is" in p.stdout and "packages/apps/Contacts" in p.stdout
    job = env.job(1)
    assert job["error"]["phase"] == "apply"
    assert [a["sha"] for a in job["applied"]] == [env.shas["pr134"]]
    assert not job.get("artifact")
    assert env.contacts_head() == env.shas["tip"]


def test_as_is_keeps_related_changes_in_one_project(env):
    p = env.client("build", "emulator", GH + "/tree/main", GH + "/pull/138",
                   "--as-is", "-o", str(env.dl))
    assert p.returncode == 0, p.stdout
    assert [a["sha"] for a in env.job(1)["applied"]] == [env.shas["main"], env.shas["pr138"]]
    (zip_path,) = env.dl.glob("*.zip")
    assert zip_path.read_text() == "rewritten on main\nfrom pr 138\n"
    assert env.contacts_head() == env.shas["tip"]


def test_as_is_deepens_history_to_verify_ancestry(env):
    # The initial depth-2 fetch of the commit stops before the earlier revision.
    p = env.client("build", "emulator", GH + "/tree/" + env.shas["base"],
                   GH + "/commit/" + env.shas["extra"], "--as-is", "-o", str(env.dl))
    assert p.returncode == 0, p.stdout
    (zip_path,) = env.dl.glob("*.zip")
    assert zip_path.read_text() == "base\nupstream 2\nextra\n"
    assert env.contacts_head() == env.shas["tip"]


def test_as_is_exact_root_commit(env):
    p = env.client("build", "emulator", GH + "/commit/" + env.shas["base"],
                   "--as-is", "-o", str(env.dl))
    assert p.returncode == 0, p.stdout
    (zip_path,) = env.dl.glob("*.zip")
    assert zip_path.read_text() == "base\n"
    assert env.job(1)["applied"][0]["head"] == env.shas["base"]
    assert env.contacts_head() == env.shas["tip"]


def test_as_is_exact_merge_commit(env):
    wd = env.tmp / "work" / CONTACTS
    git(wd, "merge", "-q", "-m", "Merge PR 134", env.shas["pr134"])
    sha = git(wd, "rev-parse", "HEAD")
    git(env.remotes / CONTACTS, "fetch", "-q", str(wd), "HEAD:refs/heads/merged")
    link = GH + "/commit/" + sha
    p = env.client("build", "emulator", link, "--as-is", "-o", str(env.dl))
    assert p.returncode == 0, p.stdout
    assert env.job(1)["applied"][0]["head"] == sha
    (zip_path,) = env.dl.glob("*.zip")
    assert zip_path.read_text() == "base\nupstream 2\nfrom pr 134\n"
    p = env.client("build", "emulator", link)
    assert p.returncode == 1 and "merge commit" in p.stdout
    assert env.contacts_head() == env.shas["tip"]


def test_pr_for_another_branch(env):
    p = env.client("build", "emulator", GH + "/pull/138", "-o", str(env.dl))
    assert p.returncode == 0, p.stdout
    assert "targets branch main" in p.stdout
    (zip_path,) = env.dl.glob("*.zip")
    assert zip_path.read_text() == "rewritten on main\nfrom pr 138\n"
    assert env.contacts_head() == env.shas["tip"]


def test_unknown_target_branch_fails_the_job(env):
    (env.api / "138.json").unlink()
    p = env.client("build", "emulator", GH + "/pull/138")
    assert p.returncode == 1
    assert "could not find out which branch" in p.stdout and "--as-is" in p.stdout
    assert env.contacts_head() == env.shas["tip"]
    p = env.client("build", "emulator", GH + "/pull/138", "--as-is", "--no-download")
    assert p.returncode == 0, p.stdout


def test_pr_base_and_deeper_history_come_from_fork(env):
    name = CONTACTS.replace("GrapheneOS/", "tester/")
    fork = env.remotes / name
    git(env.tmp, "clone", "-q", "-b", "main", str(env.remotes / CONTACTS), str(fork))
    git(fork, "fetch", "-q", "origin", "refs/pull/138/head:refs/pull/138/head")
    git(fork, "checkout", "-qb", "fork-only")
    # Put the merge base beyond the initial depth of 50.
    for i in range(50):
        git(fork, "commit", "-q", "--allow-empty", "-m", str(i))
    tip = commit(fork, "fork.txt", "fork changes\n", "advance fork branch")
    api = env.tmp / "api" / name
    api.mkdir(parents=True)
    (api / "138.json").write_text('{"base": {"ref": "fork-only"}}')

    p = env.client("build", "emulator", f"https://github.com/{name}/pull/138", "-o", str(env.dl))
    assert p.returncode == 0, p.stdout + p.stderr
    assert env.job(1)["applied"][0]["base"] == tip
    (zip_path,) = env.dl.glob("*.zip")
    assert zip_path.read_text() == "rewritten on main\nfork changes\nfrom pr 138\n"
    assert env.contacts_head() == env.shas["tip"]


def test_rejected_requests(env):
    p = env.client("build", "emulator", GH + "/pull/999")
    assert p.returncode == 1 and "not found" in p.stderr
    p = env.client("build", "bad-target")
    assert p.returncode == 1 and "invalid target" in p.stderr
    p = env.client("build", "emulator", GH + "/pull/x")
    assert p.returncode == 1 and "unrecognised" in p.stderr
    p = env.client("build", "emulator", "eng")
    assert p.returncode == 1 and "variant" in p.stderr
    assert not list((env.tmp / "state/jobs").iterdir())


def test_unknown_device_and_project_fail_after_sync(env):
    p = env.client("build", "nosuchphone")
    assert p.returncode == 1 and "unknown target" in p.stdout
    p = env.client("build", "emulator", "https://github.com/GrapheneOS/nope/pull/1")
    assert p.returncode == 1 and "nope is not part of the OS tree" in p.stdout
    assert not list((env.tmp / "out").iterdir())


def test_queue_and_cancel(env):
    p = env.client("build", "emulator", GH + "/pull/137", "--detach")
    assert p.returncode == 0
    p = env.client("build", "emulator", GH + "/pull/137", "--detach")
    assert p.returncode == 1 and "already" in p.stderr  # duplicate
    assert env.client("build", "emulator", "--detach", user="bob").returncode == 0
    deadline = time.time() + 30
    while env.job(1).get("phase") != "build":
        assert time.time() < deadline
        time.sleep(0.3)
    st = env.client("status", user="bob").stdout
    assert "running" in st and "queued" in st
    p = env.client("cancel", "1", user="bob")
    assert p.returncode == 1 and "belongs to alice" in p.stderr
    assert env.client("cancel").returncode == 0  # alice cancels her running job
    p = env.client("attach", "2", user="bob")   # bob's job runs next and succeeds
    assert p.returncode == 0 and "BUILD SUCCESSFUL" in p.stdout
    assert env.job(1)["state"] == "cancelled" and env.job(2)["state"] == "done"
    assert env.client("attach", "1").returncode == 3
    assert env.contacts_head() == env.shas["tip"]


def test_recovery_after_crash(env):
    assert env.client("build", "emulator", GH + "/pull/137", "--detach").returncode == 0
    deadline = time.time() + 30
    while env.job(1).get("phase") != "build":
        assert time.time() < deadline
        time.sleep(0.3)
    env.worker.kill()
    env.worker.wait()
    assert (env.tree / "packages/apps/Contacts/SLOW").exists()
    env.start_worker()
    deadline = time.time() + 30
    while (env.tmp / "state/tree-dirty").exists():
        assert time.time() < deadline
        time.sleep(0.1)
    # Checked before the next build, which resets the tree anyway.
    assert env.contacts_head() == env.shas["tip"]
    assert env.job(1)["state"] == "failed" and "restarted" in env.job(1)["error"]["summary"]
    assert env.client("build", "emulator", "--no-download").returncode == 0
