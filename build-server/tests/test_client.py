import hashlib
import importlib.util
import os
import subprocess
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest

CLIENT = Path(__file__).resolve().parents[1] / "client" / "gosbuild"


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
