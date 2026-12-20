#!/bin/sh
# AvaNTPServerPorts uninstaller. Run as root:  sudo ./deploy/uninstall.sh   (or /opt/avantp/deploy/uninstall.sh)
# Removes everything install.sh added: the services, /opt/avantp, /etc/avantp, /var/lib/avantp (WebUI users and
# certificate), the avantp user, avantp-passwd and chrony (purged), and gives the clock back to systemd-timesyncd.
# Non-interactive. The source clone (~/AvaNTPServerPorts-src) is left alone: this script may be running from it.
set -eu

[ "$(id -u)" -eq 0 ] || { echo "run as root (sudo)" >&2; exit 1; }
SD=""; command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ] && SD=1   # empty in containers
UNITS="avantp-web.service avantp-timecode.service avantp-heal.service avantp-apply.path avantp-apply.service
       avantp-software.path avantp-software.service"
echo "AvaNTPServerPorts: uninstalling"

# ---- services first: the watchdog runs as chrony's user, which the purge below removes
if [ -n "$SD" ]; then
  # shellcheck disable=SC2086
  systemctl disable --now $UNITS >/dev/null 2>&1 || true
fi
for u in $UNITS; do rm -f "/etc/systemd/system/$u"; done
if [ -n "$SD" ]; then
  systemctl daemon-reload
  # shellcheck disable=SC2086
  systemctl reset-failed $UNITS >/dev/null 2>&1 || true
fi

# ---- code, settings, data, the password tool, the user
rm -rf /opt/avantp /etc/avantp /var/lib/avantp /run/avantp /run/avantp-heal /run/avantp-timecode
rm -f /usr/local/sbin/avantp-passwd
if id avantp >/dev/null 2>&1; then userdel avantp; fi

# ---- chrony out, systemd-timesyncd back (installing chrony had removed it)
export DEBIAN_FRONTEND=noninteractive
apt-get purge -y -qq chrony
apt-get update -qq || true                       # package lists may have been cleaned since the install; offline, the cache decides
apt-get install -y -qq systemd-timesyncd
if [ -n "$SD" ]; then systemctl enable --now systemd-timesyncd; fi
echo "AvaNTPServerPorts removed; the clock is kept by systemd-timesyncd again"
