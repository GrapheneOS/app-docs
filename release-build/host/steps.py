"""One release step in a VM: prepare its disks, boot it, and check its status."""

import dataclasses
import os
import shutil
import subprocess

from . import cache as cachedir
from . import images, kernel, vm
from .common import Error, log, run

# The disks are sparse, but code in a VM can fill them. A release of Backup
# writes much less.
SCRATCH_SIZE = 16 << 30
OUTPUT_SIZE = {"fetch": 4 << 30, "build": 1 << 30}
STATUS_SIZE = 4096
# The most that a build takes, while the build VM runs, with 1 GiB for the
# source and the logs.
SPACE_NEEDED = SCRATCH_SIZE + sum(OUTPUT_SIZE.values()) + (1 << 30)
DEFAULT_TIMEOUT = 3 * 3600


@dataclasses.dataclass
class Machine:
    """What every build VM boots: pinned binaries and cached images."""

    firecracker: str
    kernel: str
    rootfs: str
    toolchain: str
    vcpus: int
    mem_mib: int


def prepare(cache, toolchain, vcpus=None, mem_mib=None):
    """Make what the VMs boot, if the cache lacks it.

    Returns the Machine and the paths in the cache that it uses, for
    cache.in_use.
    """
    if vcpus is not None and vcpus != 1 and vcpus % 2:
        raise Error("the number of vCPUs must be 1 or even")
    machine = Machine(
        firecracker=vm.firecracker_binary(cache, toolchain["firecracker"]),
        kernel=kernel.vmlinux(cache, toolchain),
        rootfs=images.rootfs(cache, toolchain),
        toolchain=images.toolchain_image(cache, toolchain),
        vcpus=vcpus or vm.default_vcpus(),
        mem_mib=mem_mib or vm.DEFAULT_MEM_MIB,
    )
    keep = [os.path.join(cache, "downloads", sha256) for sha256 in cachedir.pinned_hashes(toolchain)]
    keep += [
        os.path.dirname(machine.firecracker),
        os.path.dirname(machine.kernel),
        os.path.dirname(machine.kernel) + ".log",
        machine.rootfs,
        machine.rootfs + ".packages",
        machine.toolchain,
    ]
    return machine, keep


def check_space(cache):
    """Fail if the VMs could fill the file system of the cache."""
    free = shutil.disk_usage(cache).free
    if free < SPACE_NEEDED:
        raise Error(
            f"{cache} has {free / (1 << 30):.1f} GiB free, and a build can take {SPACE_NEEDED >> 30} GiB;"
            " free some space or pass --cache with a directory on another disk"
        )


def resolve_commit(project, rev):
    result = run(
        ["git", "-C", project, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{rev}^{{commit}}"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, check=False,
    )
    if result.returncode != 0:
        raise Error(f"{rev} is not a commit in {project}")
    return result.stdout.strip()


def run_step(
    machine, step, *, run_dir, project, commit, config, input_disk=None, vsock_dir=None, timeout=DEFAULT_TIMEOUT
):
    """Run the fetch or build step and return the path of its output disk.

    The fetch step needs vsock_dir, where the proxy listens; the build step
    needs input_disk, the fetch step's output.
    """
    if (step == "fetch") != (vsock_dir is not None) or (step == "build") != (input_disk is not None):
        raise ValueError(f"the {step} step got the wrong inputs")
    job = {"step": step, "commit": commit, "tasks": config["tasks"]}
    if step == "build":
        job["collect"] = config["collect"]
    disk = lambda name: os.path.join(run_dir, f"{step}-{name}")
    log(f"making the disks of the {step} VM")
    images.job_image(disk("job.ext4"), project, commit, job)
    images.scratch_disk(disk("scratch.img"), SCRATCH_SIZE)
    images.blank_disk(disk("output.img"), OUTPUT_SIZE[step])
    images.blank_disk(disk("status.img"), STATUS_SIZE)
    drives = [
        vm.Drive("job", disk("job.ext4"), read_only=True),
        vm.Drive("toolchain", machine.toolchain, read_only=True),
        vm.Drive("scratch", disk("scratch.img"), read_only=False),
        vm.Drive("output", disk("output.img"), read_only=False),
        vm.Drive("status", disk("status.img"), read_only=False),
    ]
    if input_disk is not None:
        drives.append(vm.Drive("input", input_disk, read_only=True))
    try:
        vm.run(
            name=step,
            run_dir=run_dir,
            firecracker=machine.firecracker,
            kernel=machine.kernel,
            rootfs=machine.rootfs,
            drives=drives,
            vcpus=machine.vcpus,
            mem_mib=machine.mem_mib,
            timeout=timeout,
            vsock_dir=vsock_dir,
        )
    finally:
        os.unlink(disk("scratch.img"))
        os.unlink(disk("job.ext4"))
    status = vm.read_status(disk("status.img"))
    if status != "ok":
        log_path = os.path.join(run_dir, f"{step}.log")
        raise Error(f"the {step} step failed ({status or 'the VM wrote no status'}); see {log_path}")
    return disk("output.img")
