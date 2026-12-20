#!/bin/sh
# Update AvaNTPServerPorts from GitHub and install:   sudo /opt/avantp/deploy/update.sh
# The Enzo must reach github.com (and the Debian mirrors, for git) over HTTPS: its own firewall decides that.
# First run: installs git, clones the repository into ~/AvaNTPServerPorts-src. Later runs: fetch + reset to main. Then
# the installer of the app's folder, SlimPorts-AvaScan/deploy/install.sh.
set -eu
# the same repository and folder as avantp/software.py. The appliance at the top of AVAntpServer is never installed here:
# its installer would take over network and firewall, which on the Enzo belong to the Enzo WebUI.
REPO=${AVANTP_REPO:-https://github.com/DHPKE/AVAntpServer.git}
[ "$(id -u)" -eq 0 ] || { echo "run it with sudo" >&2; exit 1; }
OWNER=${SUDO_USER:-$(cat /etc/avantp/owner 2>/dev/null || echo root)}
HOME_DIR=$(getent passwd "$OWNER" | cut -d: -f6)
[ -n "$HOME_DIR" ] || { echo "unknown user $OWNER" >&2; exit 1; }
SRC="$HOME_DIR/AvaNTPServerPorts-src"
hint() { echo >&2; echo "Could not reach GitHub/Debian. Does the Enzo have internet access (Enzo WebUI: network, DNS, firewall)?" >&2; exit 2; }

if ! command -v git >/dev/null 2>&1; then
  echo "git is not installed: installing it..."
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq || true                       # a failed index refresh is tolerated; the install below decides
  apt-get install -y -qq git || hint
fi

if [ -d "$SRC/.git" ]; then
  # The clone is only a mirror of GitHub's main: never depend on its previous state (an empty repository left by an
  # earlier failed clone, local edits, a detached HEAD from a rollback, diverged history). Fetch and reset every time.
  before=$(runuser -u "$OWNER" -- git -C "$SRC" rev-parse --short HEAD 2>/dev/null || echo none)
  runuser -u "$OWNER" -- git -C "$SRC" remote set-url origin "$REPO" 2>/dev/null || true
  runuser -u "$OWNER" -- git -C "$SRC" fetch origin main || hint
  runuser -u "$OWNER" -- git -C "$SRC" checkout -q -f -B main FETCH_HEAD || { echo "could not switch to the downloaded version" >&2; exit 1; }
  after=$(runuser -u "$OWNER" -- git -C "$SRC" rev-parse --short HEAD)
  echo "code: $before -> $after"
else
  echo "first run: cloning $REPO into $SRC"
  runuser -u "$OWNER" -- git clone "$REPO" "$SRC" || hint            # full history: the version is the folder's last commit
  echo "code: $(runuser -u "$OWNER" -- git -C "$SRC" rev-parse --short HEAD)"
fi
exec "$SRC/SlimPorts-AvaScan/deploy/install.sh" </dev/null
