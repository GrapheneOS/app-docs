import hashlib
import importlib.util
import os
import shutil
import subprocess
import zipfile
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest

CLIENT = Path(__file__).resolve().parents[1] / "client" / "gosbuild"


@pytest.mark.skipif(not shutil.which("cmd.exe"), reason="needs Windows cmd.exe")
@pytest.mark.parametrize("has_py", [True, False])
def test_windows_launcher_runs_once(tmp_path, has_py):
    folder = tmp_path / "client folder"
    folder.mkdir()
    shutil.copy(CLIENT.with_suffix(".cmd"), folder)
    (tmp_path / "python.cmd").write_text("@echo python %~nx1 %2 %3\n@exit /b 4\n")
    if has_py:
        (tmp_path / "py.cmd").write_text("@echo py %1 %~nx2 %3 %4\n@exit /b 3\n")
    # Limit the search to the stubs and the system's where.exe.
    (tmp_path / "run.cmd").write_text(
        "@echo off\nset PATH=%SystemRoot%\\System32\nset PATHEXT=.COM;.EXE;.BAT;.CMD\n"
        '"client folder\\gosbuild.cmd" build emulator\n')
    proc = subprocess.run(["cmd.exe", "/d", "/c", "run.cmd"], cwd=tmp_path,
                          capture_output=True, text=True, timeout=30)
    assert proc.stdout.strip() == ("py -3 gosbuild build emulator" if has_py
                                   else "python gosbuild build emulator")
    assert proc.returncode == (3 if has_py else 4)


@pytest.fixture
def client():
    loader = SourceFileLoader("client", str(CLIENT))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


@pytest.fixture
def fastboot(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: name)
    devices = Mock()
    flash = Mock(return_value=0)
    monkeypatch.setattr(subprocess, "run", devices)
    monkeypatch.setattr(subprocess, "call", flash)
    return devices, flash


@pytest.mark.parametrize("wipe", [False, True])
def test_flash_selects_serial(client, fastboot, tmp_path, wipe):
    devices, flash = fastboot
    devices.return_value = subprocess.CompletedProcess([], 0, b"ABC123\t fastboot\r\n")
    args = ["flash", str(tmp_path)] + (["--wipe"] if wipe else [])
    assert client.main(args) == client.EXIT_OK
    assert devices.call_args.args[0] == ["fastboot", "devices"]
    assert flash.call_count == 1
    assert flash.call_args.args[0] == ["fastboot", "-s", "ABC123"] + (["-w"] if wipe else []) + ["flashall"]


@pytest.mark.parametrize("code", [0, 1])
def test_flash_zip_uses_fresh_directory(client, fastboot, tmp_path, code):
    devices, flash = fastboot
    devices.return_value = subprocess.CompletedProcess([], 0, b"ABC123\t fastboot\n")
    archive = tmp_path / "build.zip"
    old = tmp_path / "build"
    old.mkdir()
    (old / "fastboot-info.txt").write_text("old commands")
    (old / "boot.img").write_bytes(b"old")
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("android-info.txt", "board=tokay")
        z.writestr("system.img", b"new")

    def inspect_images(cmd, env):
        directory = Path(env["ANDROID_PRODUCT_OUT"])
        assert {p.name for p in directory.iterdir()} == {"android-info.txt", "system.img"}
        assert (directory / "system.img").read_bytes() == b"new"
        return code

    flash.side_effect = inspect_images
    assert client.main(["flash", str(archive)]) == code
    assert not Path(flash.call_args.kwargs["env"]["ANDROID_PRODUCT_OUT"]).exists()
    assert (old / "boot.img").read_bytes() == b"old"
    assert not (old / "system.img").exists()


@pytest.mark.parametrize("code,listing", [
    (0, b""),
    (0, b"ABC123\t fastboot\nDEF456\t fastboot\n"),
    (0, b"????????????\t fastboot\n"),
    (0, b"no permissions\t fastboot\n"),
    (0, b"ABC123\t offline\n"),
    (1, b"ABC123\t fastboot\n"),
])
def test_flash_rejects_unverified_device(client, fastboot, tmp_path, code, listing):
    devices, flash = fastboot
    devices.return_value = subprocess.CompletedProcess([], code, listing)
    assert client.main(["flash", str(tmp_path), "--wipe"]) == client.EXIT_FAILED
    flash.assert_not_called()


@pytest.fixture
def artifact(client, monkeypatch):
    data = {"name": "gos-tokay-user-job1-20261212-1200.zip", "size": 5,
            "sha256": hashlib.sha256(b"image").hexdigest()}
    job = {"id": 1, "state": "done", "artifact": data}
    monkeypatch.setattr(client, "simple", Mock(return_value={"job": job}))
    monkeypatch.setattr(client, "Call", MagicMock())
    return data


@pytest.mark.parametrize("name", [
    "", ".", "..", None, "../other.zip", "sub/image.zip", r"..\other.zip",
    r"C:\other.zip", "C:other.zip", r"\\server\share\image.zip", "NUL.zip",
    "gos-image.zip:stream", "gos-image\0.zip",
])
def test_download_rejects_unsafe_names(client, artifact, tmp_path, name):
    artifact["name"] = name
    with pytest.raises(client.Fail, match="filename"):
        client.download({}, 1, tmp_path / "dl")
    client.Call.assert_not_called()


def test_download_rejects_absolute_path(client, artifact, tmp_path):
    outside = tmp_path / artifact["name"]
    outside.write_bytes(b"keep")
    artifact["name"] = str(outside)
    with pytest.raises(client.Fail, match="filename"):
        client.download({}, 1, tmp_path / "dl")
    client.Call.assert_not_called()
    assert outside.read_bytes() == b"keep"
    assert not Path(str(outside) + ".part").exists()


@pytest.mark.parametrize("suffix", ["", ".part"])
@pytest.mark.parametrize("link", [os.symlink, os.link])
def test_download_rejects_link(client, artifact, tmp_path, suffix, link):
    outside = tmp_path / "outside"
    outside.write_bytes(b"keep")
    directory = tmp_path / "dl"
    directory.mkdir()
    link(outside, directory / (artifact["name"] + suffix))
    with pytest.raises(client.Fail, match="download path"):
        client.download({}, 1, directory)
    client.Call.assert_not_called()
    assert outside.read_bytes() == b"keep"


def test_download_checks_partial_again_after_fetch(client, artifact, tmp_path):
    outside = tmp_path / "outside"
    outside.write_bytes(b"keep")
    part = tmp_path / (artifact["name"] + ".part")

    def header(event):
        part.symlink_to(outside)
        return artifact

    call = client.Call.return_value.__enter__.return_value
    call.expect.side_effect = header
    call.read.return_value = b"image"
    with pytest.raises(client.Fail, match="download path"):
        client.download({}, 1, tmp_path)
    assert outside.read_bytes() == b"keep"


def test_download_resumes_regular_file(client, artifact, tmp_path):
    part = tmp_path / (artifact["name"] + ".part")
    part.write_bytes(b"im")
    call = client.Call.return_value.__enter__.return_value
    call.expect.return_value = dict(artifact, offset=2)
    call.read.return_value = b"age"
    dest = client.download({}, 1, tmp_path)
    client.Call.assert_called_once_with({}, {"cmd": "fetch", "id": 1, "offset": 2})
    assert Path(dest) == tmp_path / artifact["name"]
    assert Path(dest).read_bytes() == b"image"
    assert not part.exists()
