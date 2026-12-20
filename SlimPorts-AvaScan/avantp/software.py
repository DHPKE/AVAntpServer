"""Software update from the WebUI: look for a newer version on GitHub, or install it.

Same pattern as the other root helper: the unprivileged WebUI only writes software.request ("check" or "update");
this helper (avantp-software.path/.service, root) reads nothing else from it. It talks to GitHub at one fixed address,
over whatever route the Enzo has (its own firewall must let HTTPS out). The update itself is deploy/update.sh
(git pull + install.sh), the same as typing it.

The app lives in the folder SUBDIR of the AVAntpServer repository, next to the full appliance. Only commits that
change that folder count as versions of this app: the installed version is the newest such commit (install.sh).

Progress and the result go to run/software.json, which survives the WebUI restart that an update causes, so the page
can pick up where it left off.
"""

import json
import logging
import os
import re
import subprocess
import time
import urllib.error
import urllib.request

from . import apply

log = logging.getLogger("software")

# where this app's code lives: a folder of the AVAntpServer repository. The appliance at the top of that repository is
# never installed on the Enzo (its installer takes over network and firewall, which belong to the Enzo WebUI).
# deploy/update.sh clones the same repository and installs from the same folder.
REPO = "DHPKE/AVAntpServer"
SUBDIR = "SlimPorts-AvaScan"
API = f"https://api.github.com/repos/{REPO}"
HISTORY = f"/commits?sha=main&path={SUBDIR}&per_page=100"       # newest first, only commits that change this app
UPDATE_SCRIPT = "/opt/avantp/deploy/update.sh"
HINT = "Could not reach GitHub. Check that the Enzo has internet access (Enzo WebUI: network, DNS, firewall)."
PRIVATE_HINT = ("GitHub answered %d: the repository %s is private (or does not exist), so the box cannot read it without credentials. "
                "Make it public, or update by hand (see deploy/UPDATE.md, 'Private repository').")


def github(path, timeout=10):
    """GET https://api.github.com/repos/<repo><path> as parsed JSON. The only network call this module makes."""
    req = urllib.request.Request(API + path, headers={"User-Agent": "AvaNTPServerPorts", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def installed(paths):
    try:
        with open(paths.under("opt/avantp/VERSION")) as f:
            return f.read().strip()[:60] or "unknown"
    except OSError:
        return "unknown"


def compare(inst, fetch=github):
    """What GitHub's main looks like compared with the installed version `inst` (e.g. 'b47ea20' or '0021bf5-dirty')."""
    history = fetch(HISTORY)
    if not isinstance(history, list) or not history:
        raise ValueError(f"GitHub lists no commits for {SUBDIR} on main")
    head = history[0]
    sha = head["sha"]
    commit = head.get("commit") or {}
    msg = ((commit.get("message") or "").splitlines() or [""])[0][:140]
    out = {"latest": sha[:7], "latest_full": sha, "message": msg, "date": (commit.get("committer") or {}).get("date", ""),
           "installed": inst, "state": "unknown", "ahead_by": 0}
    base = re.match(r"^[0-9a-f]{7,40}", inst or "")
    if not base or inst.endswith("-dirty"):
        out["state"] = "local-build"                       # copied from a working tree: not a GitHub version
        return out
    base = base.group(0)
    for behind, c in enumerate(history):                   # the usual case: the installed version is in the app's history
        if c["sha"].startswith(base):
            out["state"], out["ahead_by"] = ("newer", behind) if behind else ("uptodate", 0)
            return out
    try:                                                   # older than the last 100 changes, newer, or never pushed
        cmp = fetch(f"/compare/{base}...{sha}")
    except urllib.error.HTTPError as e:
        out["state"] = "local-build" if e.code in (404, 422) else "unknown"      # GitHub has never seen that commit
        return out
    st = cmp.get("status")
    out["state"] = {"ahead": "newer", "identical": "uptodate", "behind": "local-newer", "diverged": "diverged"}.get(st, "unknown")
    out["ahead_by"] = len(history) if st == "ahead" else 0                     # at least this many changes of the app
    return out


def _status(paths, **kw):
    prev = apply._json_or(os.path.join(paths.run, "software.json"), {})
    doc = {"check": prev.get("check"), "installed": installed(paths), "time": time.time()}
    doc.update(kw)
    apply._write(os.path.join(paths.run, "software.json"), json.dumps(doc))
    return doc


def run_update_script(on_line, timeout=900):
    """Run deploy/update.sh and stream its output. Returns (exit code, last lines)."""
    lines = []
    p = subprocess.Popen([UPDATE_SCRIPT], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    deadline = time.time() + timeout
    for line in p.stdout:
        line = line.rstrip()
        if line:
            lines.append(line[:300])
            on_line(lines[-12:])
        if time.time() > deadline:
            p.kill()
            lines.append("stopped: took longer than %d s" % timeout)
            break
    return p.wait(), lines[-12:]


STEPS = (("installed version", "Done"), ("installing version", "Installing"), ("code:", "Downloaded"), ("cloning", "Downloading"),
         ("git is not installed", "Installing git"))


def step_of(lines):
    for needle, label in STEPS:
        if any(needle in l for l in lines):
            return label
    return "Working"


def handle(paths, fetch=github, runner=run_update_script, now=time.time):
    """Process paths.data/software.request. Returns the resulting state."""
    req = os.path.join(paths.data, "software.request")
    try:
        fd = os.open(req, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd) as f:
            word = f.read(16).strip()
    except OSError:
        word = ""
    try:
        os.unlink(req)
    except FileNotFoundError:
        pass
    if word not in ("check", "update"):
        _status(paths, state="error", error="invalid request")
        return "error"
    inst = installed(paths)
    if apply._json_or(os.path.join(paths.run, "status.json"), {}).get("state") == "applying":
        _status(paths, state="error", error="an apply is running: wait until it has finished")
        return "error"
    log.info("software %s requested (installed: %s)", word, inst)
    _status(paths, state="checking" if word == "check" else "updating", step="Asking GitHub for the latest version")
    try:
        result = compare(inst, fetch)
    except urllib.error.HTTPError as e:                  # GitHub answered, so the connection works: say what it said
        log.error("GitHub answered %s", e.code)
        msg = PRIVATE_HINT % (e.code, REPO) if e.code in (401, 403, 404) else f"GitHub answered HTTP {e.code}; try again later."
        _status(paths, state="error", error=msg)
        return "error"
    except Exception as e:
        log.error("cannot reach GitHub: %s", e)
        _status(paths, state="error", error=f"{HINT} ({str(e)[:120]})")
        return "error"
    if word == "check":
        _status(paths, state="checked", check=result)
        return "checked"
    if result["state"] == "uptodate":
        _status(paths, state="uptodate", check=result)
        return "uptodate"
    _status(paths, state="updating", check=result, step="Downloading", log=[])
    try:
        code, tail = runner(lambda lines: _status(paths, state="updating", check=result, step=step_of(lines), log=lines))
    except Exception as e:
        log.exception("the update script could not be run")
        _status(paths, state="error", check=result, error=f"the update script could not be run: {str(e)[:150]}")
        return "error"
    new = installed(paths)
    if code != 0:
        hint = next((l for l in reversed(tail) if "Could not reach" in l or "fatal" in l or "rror" in l), "the update script failed")
        log.error("update failed (exit %s): %s", code, hint)
        _status(paths, state="error", check=result, error=f"update failed: {hint}", log=tail)
        return "error"
    log.info("updated: %s -> %s", inst, new)
    # what was "newer" a minute ago is now installed: the remembered check must not keep saying there is something to update
    _status(paths, state="done", check=dict(result, state="uptodate", ahead_by=0, installed=new), step="Done", log=tail,
            from_version=inst, installed=new)
    return "done"
