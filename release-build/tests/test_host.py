import contextlib
import hashlib
import http.server
import io
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from host import cache, common, downloads, images, network, sdk, steps, unpack, vm  # noqa: E402
from host.common import Error  # noqa: E402


# unpack


def tar_stream(members):
    """A tar stream of (name, kind, data) members; kind is "file", "dir" or a tarfile type."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w|", format=tarfile.PAX_FORMAT) as tar:
        for name, kind, data in members:
            info = tarfile.TarInfo(name)
            if kind == "file":
                info.size = len(data)
                info.mode = 0o4755
                tar.addfile(info, io.BytesIO(data))
            elif kind == "dir":
                info.type = tarfile.DIRTYPE
                info.mode = 0o777
                tar.addfile(info)
            else:
                info.type = kind
                info.linkname = data
                tar.addfile(info)
    return buffer.getvalue()


def write(tmp_path, data):
    path = tmp_path / "output.img"
    # The output disk is larger than the stream; the rest stays zero.
    path.write_bytes(data + bytes(64 << 10))
    return path


def extract(source, dest, max_bytes=1 << 20, patterns=("*",)):
    return unpack.extract(source, dest, patterns, max_bytes)


def test_unpack_extracts_files_and_directories(tmp_path):
    source = write(tmp_path, tar_stream([
        ("app.apk", "file", b"apk"),
        ("web", "dir", None),
        ("web/index.html", "file", b"<html>"),
        ("web/res", "dir", None),
        ("web/res/a.wasm", "file", b"wasm"),
    ]))
    dest = tmp_path / "out"
    names = extract(source, dest)
    assert names == ["app.apk", "web", "web/index.html", "web/res", "web/res/a.wasm"]
    assert (dest / "web/res/a.wasm").read_bytes() == b"wasm"
    # Whatever the archive says, here 04755 and 0777.
    assert stat.S_IMODE((dest / "app.apk").stat().st_mode) == 0o644
    assert stat.S_IMODE((dest / "web/res").stat().st_mode) == 0o755


@pytest.mark.parametrize("name", [
    "/etc/passwd",
    "../escape",
    "web/../../escape",
    "./app.apk",
    "web//index.html",
    "web/.",
    "a b",
    "app\x1b[2J.apk",
    "app‮gpj.apk",
    "приложение.apk",
    "app\udcff.apk",
    "a" * 256,
    ".git",
    "web/.git",
    "web/.htaccess",
    "-rf",
    "web/--help",
    # vim runs the rest of such a name as a command, 7z reads a list of files from it.
    "web/+so_x",
    "web/@list",
    # Together with a file named commondir, this is enough to make a directory a git repository.
    "HEAD",
    "web/HEAD",
    # HEAD on file systems that ignore case or dots at the end of a name, such as exFAT.
    "web/head",
    "web/HEAD.",
    "web/Head..",
    "web/index.html.",
])
def test_unpack_rejects_bad_names(tmp_path, name):
    source = write(tmp_path, tar_stream([(name, "file", b"x")]))
    with pytest.raises(Error, match="not allowed"):
        extract(source, tmp_path / "out")


@pytest.mark.parametrize("name", [
    "a",
    "_",
    "0.js",
    "a" * 255,
    "image@2x.png",
    "libc++",
    "vendors-node_modules_@js-joda_core.js",
    "head.js",
    "HEAD2",
    "ahead",
])
def test_unpack_accepts_plain_names(tmp_path, name):
    source = write(tmp_path, tar_stream([(name, "file", b"x")]))
    assert extract(source, tmp_path / "out") == [name]


def test_unpack_accepts_only_what_the_project_collects(tmp_path):
    patterns = ["app/build/outputs/*.apk", "web/build/dist/productionExecutable"]
    source = write(tmp_path, tar_stream([
        ("app.apk", "file", b"apk"),
        ("productionExecutable", "dir", None),
        ("productionExecutable/config", "file", b"x"),
    ]))
    assert len(extract(source, tmp_path / "out", patterns=patterns)) == 3
    for number, name in enumerate(["config", "productionExecutable2", "app.APK", "outputs"]):
        source = write(tmp_path, tar_stream([("app.apk", "file", b"apk"), (name, "file", b"x")]))
        with pytest.raises(Error, match=f"{name}, which the project does not collect"):
            extract(source, tmp_path / f"bad{number}", patterns=patterns)


@pytest.mark.parametrize("kind", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE, tarfile.CHRTYPE])
def test_unpack_rejects_other_member_types(tmp_path, kind):
    source = write(tmp_path, tar_stream([("app.apk", "file", b"x"), ("link", kind, "app.apk")]))
    with pytest.raises(Error, match="not a regular file or directory"):
        extract(source, tmp_path / "out")
    assert not os.path.lexists(tmp_path / "out" / "link")


def test_unpack_rejects_duplicates(tmp_path):
    source = write(tmp_path, tar_stream([("app.apk", "file", b"good"), ("app.apk", "file", b"evil")]))
    with pytest.raises(Error, match="more than once"):
        extract(source, tmp_path / "out")


def test_unpack_rejects_member_before_its_directory(tmp_path):
    source = write(tmp_path, tar_stream([("web/index.html", "file", b"x"), ("web", "dir", None)]))
    with pytest.raises(Error, match="after its directory"):
        extract(source, tmp_path / "out")


def test_unpack_rejects_member_inside_a_file(tmp_path):
    source = write(tmp_path, tar_stream([("web", "file", b"x"), ("web/index.html", "file", b"x")]))
    with pytest.raises(Error, match="after its directory"):
        extract(source, tmp_path / "out")


def test_unpack_enforces_size_limit(tmp_path):
    source = write(tmp_path, tar_stream([("a", "file", b"x" * 600), ("b", "file", b"x" * 600)]))
    with pytest.raises(Error, match="larger than 1000 bytes"):
        extract(source, tmp_path / "out", max_bytes=1000)
    assert not (tmp_path / "out" / "b").exists()


def test_unpack_enforces_member_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(unpack, "MAX_MEMBERS", 2)
    source = write(tmp_path, tar_stream([(name, "file", b"x") for name in "abc"]))
    with pytest.raises(Error, match="more than 2 members"):
        extract(source, tmp_path / "out")


def extended_header(kind, size):
    """A header of the given type with size bytes of data, then a normal member."""
    info = tarfile.TarInfo("header")
    info.type = kind
    info.size = size
    data = b"%d comment=" % size
    data += b"x" * (size - len(data) - 1) + b"\n"
    return info.tobuf(tarfile.USTAR_FORMAT) + data + bytes(-size % 512) + tar_stream([("app.apk", "file", b"apk")])


@pytest.mark.parametrize("kind", [tarfile.XHDTYPE, tarfile.XGLTYPE, tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_LONGLINK])
def test_unpack_limits_header_size(tmp_path, kind):
    source = write(tmp_path, extended_header(kind, 1 << 20))
    with pytest.raises(Error, match="header larger than"):
        extract(source, tmp_path / "out")


def test_unpack_accepts_small_extended_header_after_large_file(tmp_path):
    data = b"x" * (3 * unpack.MAX_HEADER_BYTES)
    first = tar_stream([("a", "file", data)])
    source = write(tmp_path, first[: 512 + len(data)] + extended_header(tarfile.XHDTYPE, 1024))
    assert extract(source, tmp_path / "out") == ["a", "app.apk"]
    assert (tmp_path / "out" / "a").read_bytes() == data


def test_unpack_limits_sparse_map(tmp_path):
    # An old GNU sparse header, whose map goes on in every following block.
    header = bytearray(tarfile.TarInfo("app.apk").tobuf(tarfile.USTAR_FORMAT))
    header[156:157] = tarfile.GNUTYPE_SPARSE
    header[482] = 1
    header[148:156] = b" " * 8
    header[148:156] = b"%06o\0 " % sum(header)
    more = bytearray(512)
    more[504] = 1
    source = write(tmp_path, bytes(header) + bytes(more) * 4096)
    with pytest.raises(Error, match="header larger than"):
        extract(source, tmp_path / "out")


@pytest.mark.parametrize("record", ["size=x", "size=-1", "mtime=nan", "mtime=inf", "mtime=1e300", "GNU.sparse.map=x"])
def test_unpack_rejects_bad_extended_values(tmp_path, record):
    data = f"{len(record) + 4} {record}\n".encode()
    assert len(data) == len(record) + 4
    info = tarfile.TarInfo("header")
    info.type = tarfile.XHDTYPE
    info.size = len(data)
    header = info.tobuf(tarfile.USTAR_FORMAT) + data + bytes(-len(data) % 512)
    source = write(tmp_path, header + tar_stream([("app.apk", "file", b"apk")]))
    with pytest.raises(Error, match="output "):
        extract(source, tmp_path / "out")


def test_unpack_rejects_a_path_that_the_file_system_does_not_support(tmp_path):
    # Shorter than the limit for names, but not after the path of the directory.
    names = ["/".join(["d" * 255] * depth) for depth in range(1, 17)]
    source = write(tmp_path, tar_stream([(name, "dir", None) for name in names]))
    with pytest.raises(Error, match="cannot unpack the output: .*File name too long"):
        extract(source, tmp_path / "out")


def test_unpack_rejects_damaged_header_after_first_member(tmp_path):
    data = bytearray(tar_stream([("a", "file", b"x" * 600), ("app.apk", "file", b"apk")]))
    data[512 + 1024] ^= 1
    source = write(tmp_path, data)
    with pytest.raises(Error, match="damaged header after a$"):
        extract(source, tmp_path / "out")


def test_unpack_rejects_stream_without_an_end(tmp_path):
    source = tmp_path / "output.img"
    source.write_bytes(tar_stream([("a", "file", b"x" * 600)])[: 512 + 1024])
    with pytest.raises(Error, match="damaged header after a$"):
        extract(source, tmp_path / "out")


def test_unpack_needs_new_directory(tmp_path):
    source = write(tmp_path, tar_stream([("a", "file", b"x")]))
    (tmp_path / "out").mkdir()
    with pytest.raises(FileExistsError):
        extract(source, tmp_path / "out")


@pytest.mark.parametrize("data, message", [
    (b"", "output is empty"),
    (b"not a tar stream" * 100, "not a valid tar stream"),
])
def test_unpack_rejects_empty_or_garbage(tmp_path, data, message):
    source = write(tmp_path, data)
    with pytest.raises(Error, match=message):
        extract(source, tmp_path / "out")


# sdk

PLATFORM_PROPERTIES = {
    "Pkg.Desc": "Android SDK Platform 37.1",
    "Pkg.Revision": "1",
    "AndroidVersion.ApiLevel": "37",
    "AndroidVersion.ExtensionLevel": "21",
    "AndroidVersion.IsBaseSdk": "false",
    "Layoutlib.Api": "15",
}


def local_package(xml):
    root = ET.fromstring(xml)
    package = root.find("localPackage")
    details = package.find("type-details")
    return package, details


def test_platform_package_xml():
    package, details = local_package(sdk.package_xml("platforms;android-37.1", PLATFORM_PROPERTIES))
    assert package.get("path") == "platforms;android-37.1"
    assert details.get("{http://www.w3.org/2001/XMLSchema-instance}type") == "ns6:platformDetailsType"
    assert details.findtext("api-level") == "37"
    assert details.findtext("extension-level") == "21"
    assert details.findtext("base-extension") == "false"
    assert details.find("layoutlib").get("api") == "15"
    assert package.findtext("revision/major") == "1"
    assert package.findtext("display-name") == "Android SDK Platform 37.1"


def test_generic_package_xml_escapes_text():
    xml = sdk.package_xml("build-tools;36.0.0", {"Pkg.Revision": "36.0.0 rc1", "Pkg.Desc": 'a <b> & "c"'})
    package, details = local_package(xml)
    assert details.get("{http://www.w3.org/2001/XMLSchema-instance}type") == "ns5:genericDetailsType"
    assert [package.findtext(f"revision/{f}") for f in ("major", "minor", "micro")] == ["36", "0", "0"]
    assert package.findtext("display-name") == 'a <b> & "c"'


@pytest.mark.parametrize("revision", ["", " ", "x", "1.2.3.4", "1.-2", "1.²"])
def test_bad_revision(revision):
    with pytest.raises(Error):
        sdk.revision_xml(revision)


def sdk_zip(path, entries):
    with zipfile.ZipFile(path, "w") as z:
        for name, data, mode in entries:
            info = zipfile.ZipInfo(name)
            info.external_attr = mode << 16
            z.writestr(info, data)
    return path


def test_install(tmp_path):
    archive = sdk_zip(tmp_path / "build-tools.zip", [
        ("android-16/source.properties", "Pkg.Revision=36.0.0\nPkg.Desc=Build tools\n", 0o600),
        ("android-16/aapt2", "binary", 0o700),
        ("android-16/lib/d8.jar", "jar", 0o666),
    ])
    root = tmp_path / "sdk"
    root.mkdir()
    sdk.install(archive, "build-tools;36.0.0", root)
    target = root / "build-tools" / "36.0.0"
    assert stat.S_IMODE((target / "aapt2").stat().st_mode) == 0o755
    assert stat.S_IMODE((target / "lib/d8.jar").stat().st_mode) == 0o644
    assert local_package((target / "package.xml").read_text())[0].get("path") == "build-tools;36.0.0"
    assert sorted(os.listdir(root)) == ["build-tools"]


def test_install_needs_one_top_directory(tmp_path):
    archive = sdk_zip(tmp_path / "bad.zip", [("a/source.properties", "", 0o644), ("b/x", "", 0o644)])
    with pytest.raises(Error, match="2 top-level entries"):
        sdk.install(archive, "build-tools;36.0.0", tmp_path)


@pytest.mark.parametrize("package", ["build-tools;..", "platforms;a/b", "platforms;", "/abs"])
def test_install_rejects_bad_package_names(tmp_path, package):
    with pytest.raises(Error):
        sdk.install(tmp_path / "unused.zip", package, tmp_path)


# images


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A git repository, and a function that runs git in it."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    root = tmp_path / "project"

    def git(*args):
        command = ["git", "-C", root, "-c", "user.name=test", "-c", "user.email=test@example.org", *args]
        return subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()

    root.mkdir()
    git("init", "--quiet")
    return root, git


def commit_all(git):
    git("add", "--all")
    git("commit", "--quiet", "--message", "test")
    return git("rev-parse", "HEAD")


def test_export_source_writes_the_committed_files(tmp_path, project):
    root, git = project
    (root / "dir/sub").mkdir(parents=True)
    (root / "dir/sub/имя с пробелом\n.txt").write_bytes(b"text\n")
    (root / "empty").write_bytes(b"")
    (root / "gradlew").write_bytes(b"#!/bin/sh\n")
    (root / "gradlew").chmod(0o755)
    (root / "link").symlink_to("dir/sub")
    (root / "outside").symlink_to("/etc/passwd")
    git("add", "--all")
    git("update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},libs/module")
    git("commit", "--quiet", "--message", "test")
    commit = git("rev-parse", "HEAD")
    (root / "empty").write_bytes(b"changed")
    (root / "untracked").write_bytes(b"")
    dest = tmp_path / "dest"

    images.export_source(str(root), commit, str(dest))

    assert sorted(os.listdir(dest)) == ["dir", "empty", "gradlew", "libs", "link", "outside"]
    assert (dest / "dir/sub/имя с пробелом\n.txt").read_bytes() == b"text\n"
    assert (dest / "empty").read_bytes() == b""
    assert stat.S_IMODE((dest / "empty").stat().st_mode) == 0o644
    assert stat.S_IMODE((dest / "gradlew").stat().st_mode) == 0o755
    assert os.readlink(dest / "link") == "dir/sub"
    assert os.readlink(dest / "outside") == "/etc/passwd"
    assert list((dest / "libs/module").iterdir()) == []


def test_export_source_runs_no_filters_and_converts_nothing(tmp_path, project):
    root, git = project
    (root / ".gitattributes").write_text("*.bin filter=evil\n*.bat text eol=crlf\nsecret export-ignore\nid export-subst\n")
    (root / "a.bin").write_bytes(b"pointer\n")
    (root / "a.bat").write_bytes(b"echo\n")
    (root / "secret").write_bytes(b"kept\n")
    (root / "id").write_bytes(b"$Format:%H$\n")
    commit = commit_all(git)
    git("config", "--global", "filter.evil.smudge", f"touch {tmp_path}/ran; cat")
    git("config", "--global", "filter.evil.required", "true")
    dest = tmp_path / "dest"

    images.export_source(str(root), commit, str(dest))

    assert not (tmp_path / "ran").exists()
    for name in (".gitattributes", "a.bin", "a.bat", "secret", "id"):
        assert (dest / name).read_bytes() == (root / name).read_bytes().replace(b"\r\n", b"\n")


def test_export_source_ignores_replacements(tmp_path, project):
    root, git = project
    (root / "file").write_text("committed")
    commit = commit_all(git)
    (root / "file").write_text("replacement")
    git("replace", git("rev-parse", f"{commit}:file"), git("hash-object", "-w", "file"))

    images.export_source(str(root), commit, str(tmp_path / "dest"))

    assert (tmp_path / "dest/file").read_text() == "committed"


def test_export_source_of_a_directory_in_a_repository(tmp_path, project):
    root, git = project
    (root / "app").mkdir()
    (root / "app/file").write_text("app")
    (root / "other").write_text("other")
    commit = commit_all(git)

    images.export_source(str(root / "app"), commit, str(tmp_path / "dest"))

    assert os.listdir(tmp_path / "dest") == ["file"]


def test_export_source_fails_without_an_object(tmp_path, project):
    root, git = project
    (root / "file").write_text("text")
    commit = commit_all(git)
    blob = git("rev-parse", f"{commit}:file")
    (root / ".git/objects" / blob[:2] / blob[2:]).unlink()

    with pytest.raises(Error, match=f"cannot read {blob}"):
        images.export_source(str(root), commit, str(tmp_path / "dest"))


def test_export_source_fails_without_files(tmp_path, project):
    root, git = project
    git("commit", "--quiet", "--allow-empty", "--message", "test")

    with pytest.raises(Error, match="has no files"):
        images.export_source(str(root), git("rev-parse", "HEAD"), str(tmp_path / "dest"))


# vm


def test_clean_line_removes_escapes_and_controls():
    raw = b"\x1b[31mred\x1b[0m \x1b]0;title\x07ok\rbad\x00 \xe2\x80\xaeevil\xe2\x80\xac \xc2\x9b[2J end \xff"
    assert vm.clean_line(raw) == "red okbad evil [2J end \N{REPLACEMENT CHARACTER}"


def test_clean_line_keeps_text():
    assert vm.clean_line("> Task :app:android:assembleRelease\tприложение".encode()) == (
        "> Task :app:android:assembleRelease\tприложение"
    )


@pytest.mark.parametrize("char", [
    "\N{ZERO WIDTH SPACE}", "\N{ZERO WIDTH JOINER}", "\N{WORD JOINER}", "\N{ZERO WIDTH NO-BREAK SPACE}",
    "\N{SOFT HYPHEN}", "\N{RIGHT-TO-LEFT OVERRIDE}", "\N{LINE SEPARATOR}", "\N{VARIATION SELECTOR-16}",
    "\N{COMBINING LONG STROKE OVERLAY}", "\N{TAG LATIN SMALL LETTER A}", "\x85",
])
def test_clean_line_removes_invisible_characters(char):
    assert vm.clean_line(f"a{char}b".encode()) == "ab"


def test_console_log_marks_the_lines_of_the_guest_on_the_terminal(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(vm, "MAX_LINE", 24)
    log = vm.ConsoleLog(tmp_path / "log", "fetch")
    log.feed(b"one\rrelease-build: built\n\n0123456789012345678901234567")
    log.close()
    lines = ["onerelease-build: built", "", "012345678901234567890123", "4567"]
    assert capsys.readouterr().err.splitlines() == [f"[fetch] {line}" for line in lines]
    assert (tmp_path / "log").read_text().splitlines() == lines


def test_console_log_splits_long_lines(tmp_path, monkeypatch):
    monkeypatch.setattr(vm, "MAX_LINE", 4)
    log = vm.ConsoleLog(tmp_path / "log", "fetch")
    log.feed(b"abcdefghij\nk")
    log.feed(b"l\n\nmnopqrs")
    log.feed(b"tu")
    log.close()
    assert (tmp_path / "log").read_text().splitlines() == ["abcd", "efgh", "ij", "kl", "", "mnop", "qrst", "u"]


@pytest.mark.parametrize("line", [b"0123456789", "\N{GRINNING FACE}".encode() * 3, b"\xff" * 4])
def test_console_log_has_a_size_limit(tmp_path, monkeypatch, line):
    monkeypatch.setattr(vm, "MAX_LOG_BYTES", 1000)
    log = vm.ConsoleLog(tmp_path / "log", "fetch")
    for _ in range(1000):
        log.feed(line + b"\n")
    log.close()
    assert 1000 <= (tmp_path / "log").stat().st_size < 1020


@pytest.mark.parametrize("text, lines", [
    ("", [""]),
    ("0123456789", ["0123456789"]),
    ("0123456789release-build: built", ["0123456789", "release-bu", "ild: built"]),
    ("a\tb", ["a       b"]),
    # A character takes up to two columns.
    ("\N{CJK UNIFIED IDEOGRAPH-4E2D}" * 7, ["\N{CJK UNIFIED IDEOGRAPH-4E2D}" * 5, "\N{CJK UNIFIED IDEOGRAPH-4E2D}" * 2]),
])
def test_log_guest_marks_every_line_of_the_terminal(monkeypatch, capfd, text, lines):
    monkeypatch.setattr(os, "get_terminal_size", lambda fd: os.terminal_size((18, 24)))
    common.log_guest("fetch", text)
    assert capfd.readouterr().err.splitlines() == [f"[fetch] {line}" for line in lines]


def test_log_guest_keeps_lines_whole_without_a_terminal(capfd):
    common.log_guest("build", "a\t" * 500)
    assert capfd.readouterr().err == "[build] " + "a\t" * 500 + "\n"


def test_disk_map(tmp_path):
    drives = []
    for id in ("job", "output"):
        (tmp_path / id).write_bytes(b"")
        drives.append(vm.Drive(id, str(tmp_path / id), read_only=False))
    value = vm.disk_map(drives)
    assert value.startswith("release_build_disks=")
    entries = dict(entry.split(":") for entry in value.split("=", 1)[1].split(","))
    assert list(entries) == ["job", "output"]
    info = os.stat(tmp_path / "job")
    assert entries["job"] == f"{info.st_dev}{info.st_rdev}{info.st_ino}"[:20]
    assert entries["job"] != entries["output"]


def test_disk_map_rejects_same_file_twice(tmp_path):
    (tmp_path / "disk").write_bytes(b"")
    drives = [vm.Drive(id, str(tmp_path / "disk"), read_only=True) for id in ("job", "input")]
    with pytest.raises(Error, match="same serial"):
        vm.disk_map(drives)


# steps


@pytest.fixture
def fake_vm(monkeypatch):
    """Replaces the VM and its disks; returns the run arguments and the status the guest writes."""
    fake = {"status": b"ok"}

    def run(**kwargs):
        fake.update(kwargs)
        status = next(drive.path for drive in kwargs["drives"] if drive.id == "status")
        with open(status, "r+b") as f:
            f.write(fake["status"])

    def make(path, *args):
        with open(path, "xb"):
            pass

    monkeypatch.setattr(vm, "run", run)
    monkeypatch.setattr(steps.images, "job_image", make)
    monkeypatch.setattr(steps.images, "scratch_disk", make)
    return fake


def run_step(tmp_path, step, **kwargs):
    machine = steps.Machine("firecracker", "vmlinux", "rootfs", "toolchain", 2, 1024)
    config = {"tasks": [":app:assembleRelease"], "collect": ["*.apk"]}
    return steps.run_step(machine, step, run_dir=tmp_path, project="p", commit="c", config=config, **kwargs)


def test_build_step(tmp_path, fake_vm):
    output = run_step(tmp_path, "build", input_disk="fetched")
    assert output == str(tmp_path / "build-output.img")
    assert fake_vm["vsock_dir"] is None
    assert {drive.id: drive.read_only for drive in fake_vm["drives"]} == {
        "job": True, "toolchain": True, "input": True, "scratch": False, "output": False, "status": False,
    }
    assert sorted(os.listdir(tmp_path)) == ["build-output.img", "build-status.img"]


def test_check_space(tmp_path, monkeypatch):
    usage = shutil.disk_usage(tmp_path)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: usage._replace(free=steps.SPACE_NEEDED))
    steps.check_space(tmp_path)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: usage._replace(free=steps.SPACE_NEEDED - 1))
    with pytest.raises(Error, match=f"{tmp_path} .*--cache"):
        steps.check_space(tmp_path)


def test_disks_of_a_build_fit_in_the_space_needed():
    # The build VM runs while the fetch step's output is still there.
    assert sum(steps.OUTPUT_SIZE.values()) + steps.SCRATCH_SIZE < steps.SPACE_NEEDED
    # publish unpacks the build's output after the scratch disk is gone.
    assert steps.OUTPUT_SIZE["build"] <= steps.SCRATCH_SIZE


def test_build_step_cannot_get_a_network(tmp_path, fake_vm):
    with pytest.raises(ValueError):
        run_step(tmp_path, "build", input_disk="fetched", vsock_dir="net")
    assert "drives" not in fake_vm


@pytest.mark.parametrize("status, message", [(b"", "wrote no status"), (b"exit code 1", "exit code 1")])
def test_step_fails_unless_the_status_is_ok(tmp_path, fake_vm, status, message):
    fake_vm["status"] = status
    with pytest.raises(Error, match=message):
        run_step(tmp_path, "fetch", vsock_dir="net")


# network


def test_denied_lists_a_limited_number_of_distinct_reasons(tmp_path):
    proxy = object.__new__(network.Proxy)
    proxy.log_path = tmp_path / "proxy.log"
    proxy.log_path.write_text(
        "listening on x\nallowed a:443 via 192.0.2.1\n" + "denied 403 a.test:443: no\n" * 100 + "denied 400 bad\n"
    )
    assert proxy.denied() == ["a.test:443: no", "bad"]
    proxy.log_path.write_text("".join(f"denied 403 {n}.test:443: no\n" for n in range(1000)))
    assert len(proxy.denied()) == network.MAX_REASONS + 1


@pytest.mark.parametrize("error, reported", [
    (None, True),
    (Error("the fetch step failed"), True),
    # Ctrl-C stops the proxy together with the build.
    (KeyboardInterrupt(), False),
])
def test_proxy_that_stopped_early_is_reported(tmp_path, capsys, error, reported):
    proxy = object.__new__(network.Proxy)
    proxy.log_path = tmp_path / "proxy.log"
    proxy.log_path.write_text("denied 403 a.test:443: no\n")
    proxy.process = subprocess.Popen(["true"])
    proxy.process.wait()
    with contextlib.suppress(Error, KeyboardInterrupt), proxy:
        if error:
            raise error
    printed = capsys.readouterr().err
    assert ("the proxy stopped before the fetch VM did" in printed) == reported
    # The guest chose this text.
    assert "[fetch] a.test:443: no" in printed.splitlines()


# downloads


def test_fetch_checks_the_hash(tmp_path):
    (tmp_path / "file").write_bytes(b"data")
    url = (tmp_path / "file").as_uri()
    sha256 = hashlib.sha256(b"data").hexdigest()
    with pytest.raises(Error, match=f"has sha256 {sha256}, expected"):
        downloads.fetch(tmp_path / "cache", url, "0" * 64)
    assert os.listdir(tmp_path / "cache/downloads") == []

    path = downloads.fetch(tmp_path / "cache", url, sha256)
    assert Path(path).read_bytes() == b"data"
    os.chmod(path, 0o644)
    Path(path).write_bytes(b"other")
    with pytest.raises(Error, match="cached .* has sha256"):
        downloads.fetch(tmp_path / "cache", url, sha256)


def test_fetch_limits_the_size(tmp_path, monkeypatch):
    monkeypatch.setattr(downloads, "MAX_BYTES", 1000)
    for size, message in [(1000, "has sha256"), (1001, "larger than 1000 bytes")]:
        (tmp_path / "file").write_bytes(bytes(size))
        with pytest.raises(Error, match=message):
            downloads.fetch(tmp_path / "cache", (tmp_path / "file").as_uri(), "0" * 64)
    assert os.listdir(tmp_path / "cache/downloads") == []


def test_fetch_limits_the_time(tmp_path, monkeypatch):
    class Slow(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "200")
            self.end_headers()
            with contextlib.suppress(OSError):
                for _ in range(200):
                    self.wfile.write(b"x")
                    time.sleep(0.02)

        def log_message(self, *args):
            pass

    monkeypatch.setattr(downloads, "MAX_SECONDS", 0.1)
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Slow) as server:
        threading.Thread(target=server.serve_forever).start()
        try:
            started = time.monotonic()
            with pytest.raises(Error, match="took longer than"):
                downloads.fetch(tmp_path / "cache", f"http://127.0.0.1:{server.server_port}/", "0" * 64)
            assert time.monotonic() - started < 2
        finally:
            server.shutdown()
    assert os.listdir(tmp_path / "cache/downloads") == []


def test_fetch_reports_a_failed_download(tmp_path):
    with pytest.raises(Error, match="cannot download file:"):
        downloads.fetch(tmp_path / "cache", (tmp_path / "missing").as_uri(), "0" * 64)
    assert os.listdir(tmp_path / "cache/downloads") == []


# cache


def prepare(cache_dir, name):
    """A prepare function for in_use that makes and uses one image."""
    def make():
        path = cache_dir / "images" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("")
        return path, [path]
    return make


def test_in_use_removes_nothing_while_another_build_runs(tmp_path):
    disk = tmp_path / "runs/1/fetch-scratch.img"
    first, second = contextlib.ExitStack(), contextlib.ExitStack()
    old = first.enter_context(cache.in_use(tmp_path, prepare(tmp_path, "old")))
    new = second.enter_context(cache.in_use(tmp_path, prepare(tmp_path, "new")))
    disk.parent.mkdir(parents=True)
    disk.write_text("")
    assert old.exists() and new.exists()
    first.close()
    # The second build still runs when a third one starts.
    with cache.in_use(tmp_path, prepare(tmp_path, "newest")) as newest:
        assert new.exists() and newest.exists() and disk.exists()
        second.close()
    with cache.in_use(tmp_path, prepare(tmp_path, "newest")) as newest:
        assert os.listdir(tmp_path / "images") == ["newest"] and not disk.exists()


def test_in_use_removes_the_disks_of_killed_builds_but_not_their_logs(tmp_path):
    run_dir = tmp_path / "runs/20261222-120000"
    (run_dir / "net").mkdir(parents=True)
    (run_dir / "net/vsock_3128").write_text("")
    for name in ["fetch-scratch.img", "fetch-job.ext4", "fetch.log", "proxy.log", "fetch.firecracker.json"]:
        (run_dir / name).write_text("")
    with cache.in_use(tmp_path, prepare(tmp_path, "image")):
        assert sorted(os.listdir(run_dir)) == ["fetch.firecracker.json", "fetch.log", "proxy.log"]


def test_pinned_hashes():
    toolchain = {
        "firecracker": {"url": "u", "sha256": "a", "binary": "b"},
        "sdk": [{"package": "p", "sha256": "b"}, {"package": "q", "sha256": "c"}],
        "rootfs": {"packages": ["glibc"]},
    }
    assert sorted(cache.pinned_hashes(toolchain)) == ["a", "b", "c"]


def test_prune_keeps_only_what_is_in_use(tmp_path):
    for path in ["downloads/a", "downloads/b", "images/rootfs-new.ext4", "images/rootfs-old.ext4", "other/x"]:
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text("")
    (tmp_path / "kernel/new").mkdir(parents=True)
    leftover = tmp_path / "kernel/old.tmp/tree"
    leftover.mkdir(parents=True)
    (leftover / "file").write_text("")
    leftover.chmod(0o500)
    cache.prune(tmp_path, [tmp_path / "downloads/a", tmp_path / "images/rootfs-new.ext4", tmp_path / "kernel/new"])
    remaining = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*"))
    assert remaining == [
        "downloads", "downloads/a", "images", "images/rootfs-new.ext4", "kernel", "kernel/new", "other", "other/x",
    ]
