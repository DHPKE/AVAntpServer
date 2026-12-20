#!/bin/sh
# AvaNTPServerPorts installer for Debian 13 (Trixie) on the AMX Enzo. Run as root:  sudo ./deploy/install.sh
# Installs chrony and the code, creates the services (WebUI unprivileged, a small config helper as root) and a
# self-signed certificate. Fully non-interactive when stdin is not a terminal (the Enzo WebUI runs it that way).
# It does NOT touch the network, DNS or the firewall: those belong to the Enzo WebUI. Open the ports listed at the end there.
set -eu

[ "$(id -u)" -eq 0 ] || { echo "run as root (sudo)" >&2; exit 1; }
. /etc/os-release
[ "${VERSION_ID:-}" = "13" ] || { echo "this installer targets Debian 13, found ${PRETTY_NAME:-unknown}" >&2; exit 1; }

SRC=$(cd "$(dirname "$0")/.." && pwd)
SD=""; command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ] && SD=1   # empty in containers
DATA=/var/lib/avantp
echo "AvaNTPServerPorts: installing from $SRC"

# ---- packages. chrony replaces systemd-timesyncd (Debian lets only one time daemon be installed): that is intended.
# Keep the existing version of any changed configuration file instead of asking.
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold \
  chrony python3 openssl iproute2

# ---- user, directories, code
id avantp >/dev/null 2>&1 || useradd --system --home-dir "$DATA" --shell /usr/sbin/nologin avantp
install -d -o avantp -g avantp -m 750 "$DATA"
install -d -m 755 /etc/avantp
rm -rf /opt/avantp && mkdir /opt/avantp
cp -r "$SRC/avantp" "$SRC/ui" "$SRC/deploy" /opt/avantp/            # deploy/ too, so /opt/avantp/deploy/update.sh always exists
# which code is this? In a clone: the newest commit that changed this folder (the app shares the AVAntpServer
# repository), with -dirty for local changes in it. Else the VERSION file that came with a copy.
# root reads the user's clone, so git must be told to trust it: only that clone's top folder, the parent of this one.
g() { git -c safe.directory="$(dirname "$SRC")" -C "$SRC" "$@"; }
if command -v git >/dev/null 2>&1 && g rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  V=$(g log -1 --format=%h -- . 2>/dev/null) || V=""
  if [ -n "$V" ] && [ -n "$(g status --porcelain -- . 2>/dev/null)" ]; then V="$V-dirty"; fi
fi
[ -n "${V:-}" ] || V=$(cat "$SRC/VERSION" 2>/dev/null || echo "unknown")
echo "$V" > /opt/avantp/VERSION
echo "installing version $V"
find /opt/avantp -name __pycache__ -prune -exec rm -rf {} +
chown -R root:root /opt/avantp && chmod -R go-w /opt/avantp

# ---- who owns the source clone (~/AvaNTPServerPorts-src): update.sh, also when started by the WebUI, pulls as that user
if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != root ]; then echo "$SUDO_USER" > /etc/avantp/owner
elif [ ! -f /etc/avantp/owner ]; then echo root > /etc/avantp/owner; fi

# ---- the WebUI's certificate. $DATA belongs to the WebUI user and this runs as root: a symlink there must never make
# root write or chown elsewhere
for f in users.json tls.crt tls.key; do [ ! -L "$DATA/$f" ] || { rm -f "${DATA:?}/${f:?}"; echo "removed a symlink $DATA/$f"; }; done
if [ ! -f "$DATA/tls.key" ]; then
  openssl req -x509 -newkey rsa:3072 -nodes -days 3650 -subj "/CN=AvaNTPServerPorts" \
    -keyout "$DATA/tls.key" -out "$DATA/tls.crt" 2>/dev/null
  echo "created a self-signed certificate"
fi
find "$DATA" -maxdepth 1 -type f -exec chown avantp:avantp {} +          # regular files only: chown follows symlinks
for f in tls.key users.json; do
  if [ -f "$DATA/$f" ] && [ ! -L "$DATA/$f" ]; then chmod 600 "$DATA/$f"; fi
done

# ---- the password tool: interactive, or from a pipe:  printf 'pw\npw\n' | sudo avantp-passwd --stdin admin
cat > /usr/local/sbin/avantp-passwd <<'WRAP'
#!/bin/sh
# set or change an AvaNTPServerPorts WebUI password:  sudo avantp-passwd [--stdin] [user]   (user: admin if not given)
exec runuser -u avantp -- env PYTHONPATH=/opt/avantp python3 -m avantp passwd "$@"
WRAP
chmod 755 /usr/local/sbin/avantp-passwd

# ---- services
cp "$SRC"/deploy/systemd/avantp-* /etc/systemd/system/
if [ -n "$SD" ]; then
  systemctl daemon-reload
  systemctl enable --now chrony >/dev/null 2>&1 || true
fi

if [ ! -f "$DATA/users.json" ]; then
  if [ -t 0 ]; then echo "create the first WebUI user (admin):"; /usr/local/sbin/avantp-passwd admin
  else echo "no WebUI user yet: run  printf 'PASSWORD\nPASSWORD\n' | sudo avantp-passwd --stdin admin"; fi
fi

UNITS="avantp-web.service avantp-apply.path avantp-software.path avantp-timecode.service avantp-heal.service"
if [ -n "$SD" ]; then
  # shellcheck disable=SC2086
  systemctl enable --now $UNITS >/dev/null
  systemctl restart avantp-web.service avantp-timecode.service avantp-heal.service   # a re-run must not leave the old code running in memory
  # an update may bring a new chrony.conf template: put the active config through it once (no-op when nothing changed)
  if [ -f /etc/avantp/config.json ]; then systemctl start avantp-apply.service || echo "chrony.conf could not be refreshed: see journalctl -u avantp-apply"; fi
  sleep 1
  # shellcheck disable=SC2086
  systemctl is-active $UNITS || FAILED=1
fi
echo "installed version $V: $(chronyd --version | head -1 | cut -c1-30)"
echo "WebUI: https://$(hostname -I 2>/dev/null | awk '{print $1}'):8443"
echo "Ports to allow in the Enzo WebUI firewall, on the interfaces you use: tcp 8443 (WebUI), udp 123 (NTP),"
echo "  udp 5004+5005 in (MTC over RTP-MIDI), udp 6454 out (Art-Net); out to the internet: udp 123, dns, tcp 443 (updates)."
[ -z "${FAILED:-}" ] || { echo "not every service is running: journalctl -u avantp-web -u avantp-heal -u avantp-timecode -n 50" >&2; exit 1; }
