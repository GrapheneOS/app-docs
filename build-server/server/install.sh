#!/bin/sh
# Install or upgrade gosbuild on the build server. Run as root from this directory:
#   sudo ./install.sh [--restart]
# --restart restarts the worker even when a job is running (the job fails).
set -eu

BUILD_USER=build
PREFIX=/opt/gosbuild
here=$(cd "$(dirname "$0")" && pwd)
restart=no
[ "${1:-}" = "--restart" ] && restart=yes
[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }
id "$BUILD_USER" >/dev/null

# Nothing may be replaced before it is clear that the new code can start.
if ! PYTHONPATH="$here" python3 -B -c 'from gosbuild import config; config.load()'; then
    echo "the new version does not accept the configuration: nothing was changed" >&2
    exit 1
fi

install -d "$PREFIX" "$PREFIX/bin" "$PREFIX/client" /etc/gosbuild
rm -rf "$PREFIX/lib.new"
install -d "$PREFIX/lib.new/gosbuild"
install -m 644 "$here"/gosbuild/*.py "$PREFIX/lib.new/gosbuild/"
rm -rf "$PREFIX/lib.old"
[ -d "$PREFIX/lib" ] && mv "$PREFIX/lib" "$PREFIX/lib.old"
mv "$PREFIX/lib.new" "$PREFIX/lib"
rm -rf "$PREFIX/lib.old"
install -m 755 "$here"/bin/gosbuild-ssh "$here"/bin/gosbuild-worker "$here"/bin/gosbuild-admin "$PREFIX/bin/"
install -m 755 "$here"/../client/gosbuild "$PREFIX/client/gosbuild"
install -m 644 "$here"/../client/gosbuild.cmd "$PREFIX/client/gosbuild.cmd"

if [ ! -e /etc/gosbuild/config.toml ]; then
    install -m 644 "$here/config.example.toml" /etc/gosbuild/config.toml
    echo "created /etc/gosbuild/config.toml - review it"
fi

# Directories named in the configuration, owned by the build user.
PYTHONPATH="$PREFIX/lib" python3 - <<'PY' | while read -r dir; do
from gosbuild import config
cfg = config.load()
for d in (cfg.state_dir, cfg.out_base, cfg.artifacts_dir,
          cfg.env.get("CCACHE_DIR"), cfg.env.get("TMPDIR")):
    if d:
        print(d)
PY
    install -d -o "$BUILD_USER" -g "$BUILD_USER" "$dir"
done

# Ubuntu denies unprivileged user namespaces to programs without an AppArmor
# profile. The build system's sandbox (nsjail) needs them, and adevtool fails
# when the sandbox does not work.
if [ -e /proc/sys/kernel/apparmor_restrict_unprivileged_userns ]; then
    tree=$(PYTHONPATH="$PREFIX/lib" python3 -c \
        'from gosbuild import config; print(config.load().tree.resolve())')
    cat > /etc/apparmor.d/gosbuild-nsjail <<PROFILE
abi <abi/4.0>,
include <tunables/global>

"$tree/prebuilts/build-tools/linux-x86/bin/nsjail" flags=(unconfined) {
    userns,
}
PROFILE
    apparmor_parser -r /etc/apparmor.d/gosbuild-nsjail
fi

# For administrators whose key has a normal shell: the client works for them too.
cat > /usr/local/bin/gosbuild1 <<'SH'
#!/bin/sh
exec /opt/gosbuild/bin/gosbuild-ssh --user "${GOSBUILD_USER:-admin}" --admin --request "$1"
SH
chmod 755 /usr/local/bin/gosbuild1
cat > /usr/local/bin/gosbuild-admin <<SH
#!/bin/sh
if [ "\$(id -un)" = "$BUILD_USER" ]; then exec $PREFIX/bin/gosbuild-admin "\$@"; fi
exec sudo -u $BUILD_USER $PREFIX/bin/gosbuild-admin "\$@"
SH
chmod 755 /usr/local/bin/gosbuild-admin

install -m 644 "$here/systemd/gosbuild-worker.service" /etc/systemd/system/gosbuild-worker.service
systemctl daemon-reload
systemctl enable gosbuild-worker >/dev/null 2>&1
keeps="the worker keeps the old code until 'systemctl restart gosbuild-worker'"
if ! systemctl is-active --quiet gosbuild-worker; then
    systemctl start gosbuild-worker
    echo "worker started"
elif [ "$restart" = yes ]; then
    systemctl restart gosbuild-worker
    echo "worker restarted"
elif ! status=$(/usr/local/bin/gosbuild-admin status); then
    echo "cannot tell whether a job is running: $keeps" >&2
    exit 1
elif printf '%s\n' "$status" | grep -q ' running '; then
    echo "a job is running: $keeps"
else
    systemctl restart gosbuild-worker
    echo "worker restarted"
fi
echo "installed. Add testers with: gosbuild-admin add-user NAME KEY.pub"
