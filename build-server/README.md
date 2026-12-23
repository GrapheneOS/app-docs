# gosbuild: GrapheneOS builds on demand

A tester runs one command on their own computer. The build server takes the
latest sources, adds the requested changes (pull requests, commits, branches),
builds the OS for one device or the emulator, and the result is downloaded to
the tester's computer, ready for `fastboot`.

```
gosbuild build tokay https://github.com/GrapheneOS/platform_packages_apps_Contacts/pull/134
```

There is one source tree on the server, so builds run one at a time; further
requests wait in a queue.

## For testers

### Install (once)

You need Python 3.8+ and the OpenSSH client (`ssh`). Both come with Linux and
macOS; on Windows install Python from python.org (tick "py launcher") and enable
*OpenSSH Client* in *Optional features*.

1. Create an SSH key if you have none (`ssh-keygen -t ecdsa -b 521`) and send the
   **public** file (`~/.ssh/id_ecdsa.pub`) to the server administrator.
2. Get the two files from `client/` (`gosbuild`, and `gosbuild.cmd` for
   Windows) and put them in a directory on your `PATH`.
3. Tell it where the server is and check that it works:

   ```
   gosbuild setup build@SERVER_ADDRESS
   gosbuild targets
   ```

Later, `gosbuild update` replaces the client with the server's current version
(it tells you when there is one).

### Build

```
gosbuild build TARGET [user|userdebug] [CHANGE ...] [options]
```

* `TARGET` is a device codename (`gosbuild targets` lists them) or `emulator`
  (x86_64). The variant defaults to `userdebug`.
* Each `CHANGE` is a link, copied from the browser:

  | Link | What happens |
  | --- | --- |
  | `.../pull/134` (also `/files`, `/commits`) | the pull request is merged into the latest sources |
  | `.../pull/131/commits/<hash>` or `/changes/<hash>` | the pull request up to that commit is merged |
  | `.../commit/<full hash>` | that single commit is cherry-picked |
  | `.../tree/<branch>` | the branch is merged |
  | GitLab `.../-/merge_requests/7`, `/-/commit/<hash>`, `/-/tree/<branch>` | the same |

  Give several links for changes that belong together, from the same or from
  different repositories. Forks are fine. The repository must be part of the
  OS source tree (apps shipped as prebuilts and the kernel are not supported
  yet). If a fork has an unusual name, say where it belongs:
  `packages/apps/Contacts=https://github.com/someone/my-contacts/pull/3`.
* A pull request opened against another branch than the one the OS is built
  from (an app developed on `main`, for example) is built on top of that
  branch; the client says so when it happens. If GitHub or GitLab does not tell
  the server which branch that is, the job fails: try again later.
* Everything else is always updated to the latest state first, so a build with
  no changes at all (`gosbuild build tokay`) is "today's GrapheneOS".

Options:

| Option | Meaning |
| --- | --- |
| `--base TAG` | build from a release tag (for example `2026120400`) instead of the latest sources |
| `--as-is` | check out exact revisions. For the same project, list them oldest first. Each revision must contain the previous one. |
| `--clean` | throw away the previous build output of this target first (slow; only if a build misbehaves) |
| `--detach` | queue the build and return immediately |
| `--no-download`, `-o DIR` | skip the download / choose where to save (default: current directory) |

The worker checks that the target and projects exist after syncing the requested
revision. A detached job can fail these checks after it enters the queue.

While it runs you see the queue, each step, and the build progress. **Ctrl+C
only stops watching**: the build goes on. If the connection drops, the client
reconnects by itself.

The first build of a target takes a long time (an hour or more); following
builds of the same target and variant are incremental.

### Other commands

```
gosbuild status [ID]      the queue and recent jobs, or the details of one job
gosbuild attach [ID]      watch a job again (default: your latest)
gosbuild cancel [ID]      cancel your job
gosbuild log [ID]         the complete server log of a job (--tail N for the end)
gosbuild download [ID]    download or resume a finished build (default: your latest job)
gosbuild flash ZIP|ID     unpack and flash with fastboot (--wipe to erase data)
```

### Flashing

The download is `gos-<target>-<variant>-job<N>-<date>.zip` with the images
that a normal `m` produces, plus `BUILD_INFO.txt` listing exactly what was
built. Connect only the phone you want to flash. `gosbuild flash` requires
exactly one device in `fastboot devices` and uses its serial number for
flashing and wiping. To flash by hand, replace `SERIAL` with that number.

```
unzip gos-tokay-userdebug-job12-....zip -d build12
fastboot devices
ANDROID_PRODUCT_OUT=build12 fastboot -s SERIAL flashall
```

The phone must be in bootloader mode with an unlocked bootloader, and
`fastboot` (Android SDK Platform-Tools) must be recent. Only the OS is flashed,
not the bootloader/radio firmware, so the phone should already run a
GrapheneOS release of about the same age. These are test builds signed with
the public test keys: switching to or from an official release, between `user`
and `userdebug`, or to an older build needs `--wipe`.

For `emulator` the download is the SDK system image zip
(`sdk-repo-linux-system-images.zip` renamed): unpack it under
`<Android SDK>/system-images/` and create an AVD that uses it.

### When a build fails

The client prints the step that failed and the relevant part of the output
(compiler errors, the conflicting files of a merge, ...).

* *Merge conflict*: the change no longer applies to the latest sources. Ask the
  author to rebase, or build with `--as-is` or `--base TAG`.
* *repo sync failed*: network trouble or a hosting outage; try again.
* Anything unclear: `gosbuild log ID` has everything.

## For the administrator

### How it works

* `gosbuild-worker` (systemd service, user `build`) takes jobs from an on-disk
  queue in `/build/gosbuild` and runs them one by one:
  reset the tree → `repo sync` → apply the changes → disk guard → adevtool
  (devices only, when adevtool or the device's state changed) → `m` →
  package → **restore the tree**. The tree is also reset before every job and
  when the worker starts, so a crash or reboot cannot leave it on wrong commits.
* Testers have no shell. Their keys are bound in `~build/.ssh/authorized_keys`
  to `/opt/gosbuild/bin/gosbuild-ssh`, which only accepts queue requests.
* Every target/variant pair gets its own output directory
  `/build/out/<product>-<variant>`, created when first ordered. Only directories
  with a matching `.gosbuild-out.json` marker are reused or deleted. When free
  space falls below the limits in the config, the least recently used output
  directory is deleted (never the one being built), before and during a build.
  Finished downloads live in `/var/lib/gosbuild/artifacts`. The server keeps
  the last 12 by default and applies this limit after packaging succeeds.
  It may remove older downloads earlier to meet `artifacts_min_free_gb`.
* Builds run arbitrary code from the given links as the `build` user. Keep
  release signing keys and write-capable tokens off this machine, and give
  access only to people you trust with that.

### Install / upgrade

```
rsync -a build-server/ SERVER:gosbuild-src/
ssh SERVER 'cd gosbuild-src/server && sudo ./install.sh'
```

Installs to `/opt/gosbuild`, creates `/etc/gosbuild/config.toml` from
`server/config.example.toml` if missing, and (re)starts the service unless a
job is running. Requirements: Python 3.11+, git, `repo`, and a working checkout
that `build` can build by hand.

The build system runs in a sandbox (nsjail) where the root filesystem is
read-only. Keep `CCACHE_DIR` and `TMPDIR` on a separate filesystem, like the
default `/build`. On Ubuntu the installer adds an AppArmor profile that allows
the sandbox, `/etc/apparmor.d/gosbuild-nsjail`.

### Daily use (`gosbuild-admin`, on the server)

```
gosbuild-admin add-user alice alice.pub      register a tester's public key (--admin: may cancel any job, pause)
gosbuild-admin remove-user alice
gosbuild-admin users
gosbuild-admin status                        queue, recent jobs, output directories
gosbuild-admin pause [reason] / resume       stop starting new jobs, e.g. to work in the tree by hand
gosbuild-admin cancel ID
gosbuild-admin rm-out NAME                   delete one output directory
journalctl -u gosbuild-worker                service log; job logs are in /build/gosbuild/jobs/ID/build.log
```

Pause the queue (and wait for the running job) before doing anything by hand
in `/build/aosp`: jobs discard local modifications in the tree.

People whose key has a normal shell for `build` can use the client too (it
goes through `/usr/local/bin/gosbuild1` and acts as an administrator).

### Extending

* More emulator products: `emulators` in the config (`name = "lunch product"`).
* Extra preparation before the build (kernel, prebuilt apps): add a step to
  `PRE_BUILD_STEPS` in `server/gosbuild/pipeline.py`.
* Other code hosts or mirrors: `changes.py` (link formats), `url_rewrites` in
  the config.
* Jobs have a `priority` field (lower runs first) for future automated builds.

### Tests

```
python3 -m pytest build-server/tests
```

They run the real client, SSH entry point and worker against a small fake
source tree (no network, about half a minute).
