"""bubblewrap command lines for host steps that need no home."""


def bwrap(binds, env, chdir="/", network=False):
    """A bwrap command line with the host's /usr and nothing else shared but, optionally, the network.

    binds: (option, source, target) tuples, such as ("--bind", path, "/build").
    """
    command = [
        "bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--ro-bind", "/usr", "/usr",
        "--symlink", "usr/bin", "/bin",
        "--symlink", "usr/bin", "/sbin",
        "--symlink", "usr/lib", "/lib",
        "--symlink", "usr/lib", "/lib64",
        "--proc", "/proc",
        "--dev", "/dev",
        "--tmpfs", "/tmp",
    ]
    if network:
        command.append("--share-net")
    for option, source, target in binds:
        command += [option, source, target]
    command += ["--clearenv", "--setenv", "PATH", "/usr/bin", "--setenv", "HOME", "/tmp"]
    for name, value in env.items():
        command += ["--setenv", name, value]
    return command + ["--chdir", chdir]
