"""Root helper: puts the saved (pending) config into effect, and keeps chrony.conf in step with the interfaces' addresses.

The unprivileged WebUI only writes pending.json and an apply.request file. This helper (started by a systemd path unit)
re-validates pending.json itself, so everything it writes comes from the validated config and nothing else. It writes
exactly two files: /etc/avantp/config.json (the active config, which the timecode sender and the watchdog follow) and
/etc/chrony/chrony.conf. It never touches the network or the firewall: those belong to the Enzo's own WebUI. So there is
nothing that could cut anyone off, and no confirm-or-roll-back step: a chrony.conf that chronyd refuses is never put in
place, and if chronyd does not come back up with a new one the previous file is restored at once.

The same path unit starts it when the watchdog reports that the subnets of the NTP-serving interfaces changed (a new DHCP
lease, an interface that appeared): then chrony.conf's allow lines are rewritten for the next start of chronyd. The
running chronyd gets the same rules from the watchdog at once (chronyc), so it is not restarted for that.
"""
import json
import logging
import os
import subprocess
import tempfile
import time

from . import config, netinfo, render

MAX_JSON = 256 * 1024
log = logging.getLogger("apply")
CHRONY_CONF = "etc/chrony/chrony.conf"


class Paths:
    """All locations in one place; `root` lets the tests run against a temporary tree."""

    def __init__(self, root="/", data="/var/lib/avantp", run="/run/avantp"):
        self.root = root
        self.data = data if root == "/" else os.path.join(root, data.lstrip("/"))
        self.run = run if root == "/" else os.path.join(root, run.lstrip("/"))
        self.etc = self.under("etc/avantp")

    def under(self, rel):
        return os.path.join(self.root, rel)


def _write(path, text, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def _read_json_nofollow(path):
    """pending.json lives in a directory the WebUI user owns: never follow a symlink planted there."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd) as f:
        if os.fstat(f.fileno()).st_size > MAX_JSON:
            raise ValueError("pending.json too large")
        return json.load(f)


def _json_or(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return default


def _read_or_none(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return None


def set_status(paths, **kw):
    kw["time"] = time.time()
    _write(os.path.join(paths.run, "status.json"), json.dumps(kw), 0o644)


def sync_chrony(paths, ex, cfg=None):
    """Render chrony.conf from the config (default: the active one) and the addresses the interfaces have now, and put it
    in place if it differs. Returns 'unchanged', 'updated' (only the allow lines differ: chronyd keeps running, the
    watchdog sets the same rules live), 'restarted' or 'no-config'. Raises RuntimeError when chronyd refuses the new file
    or does not start with it; the previous file is then in place again."""
    if cfg is None:
        raw = _json_or(os.path.join(paths.etc, "config.json"), None)
        if raw is None:
            return "no-config"                  # nothing applied yet: the chrony.conf Debian installed stays as it is
        cfg = config.validate(raw)
    path, links = paths.under(CHRONY_CONF), ex.links()
    text, old = render.chrony(cfg, links), _read_or_none(path)
    if text == old:
        return "unchanged"
    ok, why = ex.preflight(text)
    if not ok:
        raise RuntimeError(f"chronyd refused the new chrony.conf, nothing was changed: {why}")
    _write(path, text)
    if old is not None and render.without_access(old) == render.without_access(text):
        log.info("chrony.conf: the NTP clients allowed are now %s", ", ".join(render.serving_networks(cfg, links)) or "none")
        return "updated"
    try:
        ex.restart_chrony()
    except Exception as e:
        if old is not None:
            _write(path, old)
            try:
                ex.restart_chrony()
            except Exception as e2:   # keep going: the error below says what happened first
                log.error("chronyd did not start with the previous chrony.conf either: %s", e2)
        raise RuntimeError(f"chronyd did not start with the new chrony.conf, the previous one is back in place: {e}")
    return "restarted"


def apply_once(paths, ex):
    """Apply paths.data/pending.json. Returns 'applied' or 'error'."""
    try:
        os.unlink(os.path.join(paths.data, "apply.request"))
    except FileNotFoundError:
        pass
    try:
        cfg = config.validate(_read_json_nofollow(os.path.join(paths.data, "pending.json")))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, config.ConfigError) as e:
        log.error("pending config rejected: %s", e)
        set_status(paths, state="error", error=f"pending config rejected: {e}")
        return "error"
    set_status(paths, state="applying")
    try:
        # chrony first: if chronyd refuses the new file, the active config stays what is really running
        result = sync_chrony(paths, ex, cfg)
        _write(os.path.join(paths.etc, "config.json"), json.dumps(config.dump(cfg), indent=1))
    except Exception as e:
        log.error("apply failed: %s", e)
        set_status(paths, state="error", error=str(e)[:400])
        return "error"
    log.info("applied (chrony: %s)", result)
    set_status(paths, state="applied")
    return "applied"


def run_once(paths, ex):
    """One run of the helper: a waiting apply request, else keep chrony.conf in step with the addresses."""
    if os.path.lexists(os.path.join(paths.data, "apply.request")):
        return apply_once(paths, ex)
    try:
        return sync_chrony(paths, ex)
    except (RuntimeError, OSError, ValueError, config.ConfigError) as e:
        log.error("chrony.conf could not follow the new interface addresses: %s", e)
        set_status(paths, state="error", error=f"chrony.conf could not follow the new interface addresses: {e}"[:400])
        return "error"


# ---- executors: the only code that touches the running system
class FakeExecutor:
    """For tests and development: records what would run."""

    def __init__(self, links=None, fail_preflight=False, fail_restart=False):
        self.calls, self.fail_preflight, self.fail_restart = [], fail_preflight, fail_restart
        self._links = links if links is not None else {}

    def links(self):
        return self._links

    def preflight(self, text):
        self.calls.append("preflight")
        return (False, "fake failure") if self.fail_preflight else (True, "")

    def restart_chrony(self):
        self.calls.append("restart")
        if self.fail_restart:
            raise RuntimeError("fake restart failure")


class SystemExecutor:
    def __init__(self, paths):
        self.p = paths

    def sh(self, *argv, check=True, timeout=60):
        try:
            r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        except FileNotFoundError:
            r = subprocess.CompletedProcess(argv, 127, "", f"{argv[0]}: command not found")
        if check and r.returncode:
            raise RuntimeError(f"{' '.join(argv)}: {(r.stderr or r.stdout).strip()[:300]}")
        return r

    def links(self):
        return netinfo.links()

    def preflight(self, text):
        """Let chronyd itself judge the new file before it is put in place."""
        # chronyd drops privileges (and Debian confines it with AppArmor) before it reads the file, so a private temp
        # directory is unreadable for it: check the candidate inside /etc/chrony, world-readable, then remove it
        cand = self.p.under("etc/chrony/.avantp-preflight.conf")
        try:
            _write(cand, text, 0o644)
            r = subprocess.run(["chronyd", "-p", "-f", cand], capture_output=True, text=True)
        finally:
            try:
                os.unlink(cand)
            except FileNotFoundError:
                pass
        if r.returncode:
            return False, f"chronyd: {(r.stderr or r.stdout).strip()[:300]}"
        return True, ""

    def restart_chrony(self):
        self.sh("systemctl", "enable", "chrony")
        self.sh("systemctl", "restart", "chrony")
