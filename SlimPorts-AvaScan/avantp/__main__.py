import os
import sys

from . import config, render


def _read_password_lines(stream):
    """One or two lines from a pipe: the password, and optionally the same again (as typed at the two prompts)."""
    first, second = stream.readline(), stream.readline()
    pw = first.rstrip("\r\n")
    if second and second.rstrip("\r\n") != pw:
        return None
    return pw


def passwd(data_dir, user, from_stdin):
    """Set a WebUI password. Interactive: asks twice. From a pipe (--stdin, or whenever stdin is not a terminal):
    `printf 'pw\\npw\\n' | avantp-passwd admin`. Not getpass in that case: with a terminal around (sudo in an SSH session)
    getpass reads /dev/tty instead of the pipe, and without one it warns on every call."""
    from . import auth
    if from_stdin:
        pw = _read_password_lines(sys.stdin)
        if pw is None:
            print("passwords differ", file=sys.stderr)
            return 1
    else:
        import getpass
        pw = getpass.getpass(f"new password for {user}: ")
        if pw != getpass.getpass("again: "):
            print("passwords differ", file=sys.stderr)
            return 1
    try:
        auth.Users(os.path.join(data_dir, "users.json")).set_password(user, pw)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1
    print(f"password for {user} set")
    return 0


def paths():
    """(data dir of the WebUI user, root-owned dir with the active config, root-owned dir with the helper's status).
    With AVANTP_DIR set (development) everything lives below that one directory."""
    d = os.environ.get("AVANTP_DIR")
    if d:
        return d, os.path.join(d, "sysroot", "etc", "avantp"), os.path.join(d, "run")
    return "/var/lib/avantp", "/etc/avantp", "/run/avantp"


def run_timecode():
    """Art-Net timecode sender (unprivileged service). Development: AVANTP_TC_DEST=<local ip>,<dest ip>,<artnet port>[,<MTC control port>]."""
    from . import timecode
    _, etc, _ = paths()
    dest = os.environ.get("AVANTP_TC_DEST")
    if dest:
        ip, to, port, *mtc = dest.split(",")
        dest = (ip, to, int(port)) + ((int(mtc[0]),) if mtc else ())
    timecode.main(os.path.join(etc, "config.json"), timecode_status_path(), dest)


def timecode_status_path():
    d = os.environ.get("AVANTP_DIR")
    return os.path.join(d, "run-timecode", "status.json") if d else "/run/avantp-timecode/status.json"


def _helper_paths(args):
    """Paths and executor of a root helper. --fake (development): records instead of touching the system; files go to
    AVANTP_DIR/sysroot."""
    from . import apply
    data, _, run = paths()
    if "--fake" in args:
        p = apply.Paths(root=os.path.join(os.environ["AVANTP_DIR"], "sysroot"))
        p.data, p.run = data, run
        os.makedirs(run, exist_ok=True)
        from . import netinfo
        ex = apply.FakeExecutor()
        ex.links = netinfo.links                       # the development machine's real interfaces: read only
        return p, ex
    p = apply.Paths()
    return p, apply.SystemExecutor(p)


def run_software(args):
    """One-shot (started by avantp-software.path): handle software.request. --fake --watch is the development loop:
    GitHub answers come from AVANTP_DIR/fake-github.json ({"history": [commits, newest first], "/compare/<base>": ...}) and 'installing' only rewrites a VERSION file."""
    import time
    from . import software
    p, _ = _helper_paths(args)
    kw = {}
    if "--fake" in args:
        d = os.environ["AVANTP_DIR"]

        def fake_github(path):
            import json
            doc = json.load(open(os.path.join(d, "fake-github.json")))
            if "error" in doc:
                raise OSError(doc["error"])
            if path == software.HISTORY:
                return doc.get("history")
            return doc.get(path.split("...")[0])

        def fake_run(on_line):
            import json
            lines = []
            for step in ("git is not installed: installing it...", "first run: cloning x into y", "code: abc1234", "installing version fake"):
                time.sleep(1.3)                                  # slower than the page's 2 s refresh, like a real install
                lines.append(step)
                on_line(list(lines))
            new = json.load(open(os.path.join(d, "fake-github.json")))["history"][0]["sha"][:7]
            v = p.under("opt/avantp/VERSION")
            os.makedirs(os.path.dirname(v), exist_ok=True)
            open(v, "w").write(new)
            lines.append("installed version " + new)
            return 0, lines
        kw = {"fetch": fake_github, "runner": fake_run}
    while True:
        if os.path.lexists(os.path.join(p.data, "software.request")):
            print("software:", software.handle(p, **kw), flush=True)
        if "--watch" not in args:
            return 0
        time.sleep(0.5)


def run_apply(args):
    """One-shot (started by avantp-apply.path): a waiting apply request, else bring chrony.conf in step with the
    interfaces' addresses. --watch (development): do that in a loop, the address check every 5 s."""
    import time
    from . import apply
    p, ex = _helper_paths(args)
    last_sync = 0.0
    while True:
        if os.path.lexists(os.path.join(p.data, "apply.request")) or time.time() - last_sync >= 5:
            last_sync = time.time()
            result = apply.run_once(p, ex)
            if result not in ("unchanged", "no-config"):
                print("apply:", result, flush=True)
        if "--watch" not in args:
            return 0
        time.sleep(0.5)


def web(data_dir, host, port):
    from . import web as webmod
    cert, key = os.path.join(data_dir, "tls.crt"), os.path.join(data_dir, "tls.key")
    tls = os.path.exists(cert) and os.path.exists(key)
    if not tls and os.environ.get("AVANTP_ALLOW_HTTP") != "1":
        print("no TLS certificate (tls.crt/tls.key) in %s; set AVANTP_ALLOW_HTTP=1 for local testing only" % data_dir,
              file=sys.stderr)
        return 1
    _, etc, run = paths()
    _, srv = webmod.serve(data_dir, host, port, cert if tls else None, key if tls else None, etc_dir=etc, run_dir=run,
                          tc_status=timecode_status_path())
    print("listening on %s:%d (%s)" % (host, port, "https" if tls else "HTTP, TESTING ONLY"))
    srv.serve_forever()


def main(argv):
    from . import logfmt
    logfmt.setup()
    if len(argv) >= 2 and argv[1] == "passwd" and len(argv) <= 4:
        rest = [a for a in argv[2:] if a != "--stdin"]
        if len(rest) <= 1 and all(not a.startswith("-") for a in rest):
            return passwd(paths()[0], rest[0] if rest else "admin", "--stdin" in argv[2:] or not sys.stdin.isatty())
    if len(argv) == 4 and argv[1] == "web":
        return web(paths()[0], argv[2], int(argv[3]))
    if len(argv) >= 2 and argv[1] == "apply":
        return run_apply(argv[2:])
    if len(argv) == 2 and argv[1] == "timecode":
        return run_timecode()
    if len(argv) == 2 and argv[1] == "heal":
        from . import heal
        return heal.main(os.path.join(paths()[1], "config.json"))
    if len(argv) >= 2 and argv[1] == "software":
        return run_software(argv[2:])
    if len(argv) != 3 or argv[1] != "render":
        print("usage: python -m avantp render <config.json> | web <host> <port> | passwd [--stdin] [user] | timecode | heal\n"
              "       | apply|software [--fake] [--watch]", file=sys.stderr)
        return 2
    try:
        cfg = config.load(argv[2])
    except config.ConfigError as e:
        print(f"config error: {e}", file=sys.stderr)
        return 1
    from . import netinfo
    sys.stdout.write(render.chrony(cfg, netinfo.links()))       # what chrony.conf would be with the addresses of this moment
    return 0


sys.exit(main(sys.argv))
