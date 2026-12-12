import importlib.util
import subprocess
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest.mock import Mock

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
