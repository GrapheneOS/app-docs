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
for d in (cfg.state_dir, cfg.out_base, cfg.artifacts_dir, cfg.env.get("TMPDIR")):
    if d:
        print(d)
PY
    install -d -o "$BUILD_USER" -g "$BUILD_USER" "$dir"
done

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
if ! systemctl is-active --quiet gosbuild-worker; then
    systemctl start gosbuild-worker
    echo "worker started"
elif [ "$restart" = yes ] || ! /usr/local/bin/gosbuild-admin status | grep -q ' running '; then
    systemctl restart gosbuild-worker
    echo "worker restarted"
else
    echo "a job is running: the worker keeps the old code until 'systemctl restart gosbuild-worker'"
fi
echo "installed. Add testers with: gosbuild-admin add-user NAME KEY.pub"
