"""Load and validate the app config. Everything that ends up in a generated file passes through here.

The network itself (switch ports, VLAN subinterfaces, addresses, firewall) belongs to the Enzo's own WebUI. This config only
names interfaces that already exist there and says what the app does on each of them; their addresses are read live."""
import ipaddress
import json
import re
import zoneinfo

# \Z, not $: "$" also matches before a final newline, and these names end up in a URL and a redirect header
IFACE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,14}\Z")
TZ_RE = re.compile(r"^[A-Za-z0-9_+-]+(/[A-Za-z0-9_+-]+){0,2}$")
# a display name is a label ("Dante Prim", "MA-NET", "Über (1)"): letters in any language, digits, space, - _ . ( )
NAME_RE = re.compile(r"^\w[\w .()\-\u2010-\u2015]{0,31}$")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f\x85\u2028\u2029]")
HOST_RE = re.compile(r"^(?=.{1,253}\Z)([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*\Z")
MAX_HOLDOVER_HOURS = 8760        # one year
MAX_INTERFACES = 20
FRAME_RATES = (24, 25, 29.97, 30)
TOP_LEVEL = ("upstream", "interfaces", "webui")
# never offered and never accepted: loopback, end0 (the i.MX6's own Ethernet underneath the switch ports) and the IPv6
# tunnel devices the kernel creates by itself. None of them is a network anyone sits on.
NOT_SELECTABLE = ("lo", "end0")
NOT_SELECTABLE_PREFIX = ("sit", "ip6tnl")
# the public wall clock page (/clock/<interface>): what it shows and how it looks, per interface
CLOCK_FLAGS = ("seconds", "weekday", "day", "month", "year", "zone", "name", "sync", "hours12", "blink")
CLOCK_CHOICES = {"month_style": ("long", "short", "numeric"), "lang": ("en", "de"),
                 "font": ("ds-digital", "chakra-petch", "oxanium", "share-tech-mono", "system")}
CLOCK_DEFAULT = {"seconds": True, "weekday": True, "day": True, "month": True, "year": True, "zone": True, "name": False,
                 "sync": True, "hours12": False, "blink": True, "month_style": "long", "lang": "en", "font": "ds-digital",
                 "fg": "#00ee88", "bg": "#000000"}
COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}\Z")


class ConfigError(ValueError):
    pass


def _need(cond, msg):
    if not cond:
        raise ConfigError(msg)


def _host(h, where):
    _need(isinstance(h, str) and HOST_RE.match(h), f"{where}: invalid host {h!r}")
    return h


def selectable(name):
    """Whether an interface may be used by this app (the WebUI's picker offers only these)."""
    return name not in NOT_SELECTABLE and not name.startswith(NOT_SELECTABLE_PREFIX)


def _interface(v, names):
    _need(isinstance(v, dict), "every interface must be an object")
    i = v.get("iface")
    _need(isinstance(i, str) and IFACE_RE.match(i), f"invalid interface name {i!r} (e.g. lan1, lan2.10)")
    _need(selectable(i), f"interface {i} cannot be used: choose a switch port or a VLAN interface such as lan2.10")
    where = f"interface {i}"
    name = v.get("name")
    if name is None or (isinstance(name, str) and not name.strip()):
        name = i                                           # unnamed: the interface name is the label
    _need(isinstance(name, str) and not CONTROL_RE.search(name), f"{where}: the name must be plain text")
    name = v["name"] = " ".join(name.split())              # trim, collapse repeated spaces
    _need(NAME_RE.match(name), f"{where}: invalid name {name!r} (1-32 characters: letters, digits, space, - _ . ( ))")
    _need(name.casefold() not in names, f"duplicate name {name!r}")
    names.add(name.casefold())
    tz = v.setdefault("timezone", "UTC")
    _need(isinstance(tz, str) and len(tz) <= 40 and TZ_RE.match(tz), f"{where}: invalid timezone {tz!r}")
    try:
        zoneinfo.ZoneInfo(tz)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError):
        raise ConfigError(f"{where}: unknown timezone {tz!r}")
    v.setdefault("ntp", True)
    tc = v.setdefault("timecode", {})
    _need(isinstance(tc, dict), f"{where}: timecode must be an object")
    tc.setdefault("artnet", False)
    tc.setdefault("mtc_rtp", False)
    # these switches decide what is served and sent: "no" or "0" must not count as on
    for k, d in (("ntp", v), ("artnet", tc), ("mtc_rtp", tc)):
        _need(isinstance(d[k], bool), f"{where}: {k} must be true or false")
    tc.setdefault("fps", 25)
    _need(tc["fps"] in FRAME_RATES, f"{where}: timecode.fps must be one of {FRAME_RATES}")
    # Art-Net goes out as a broadcast on the interface's network, or as unicast to one receiver on it. The network is only
    # known at run time (the address may come from DHCP), so the sender checks that the receiver is on it before sending.
    dest = tc.setdefault("artnet_dest", "broadcast")
    _need(isinstance(dest, str), f"{where}: timecode.artnet_dest must be 'broadcast' or an IPv4 address")
    dest = tc["artnet_dest"] = "broadcast" if dest.strip().lower() in ("", "broadcast") else dest.strip()
    if dest != "broadcast":
        try:
            ip = ipaddress.ip_address(dest)
        except ValueError:
            raise ConfigError(f"{where}: Art-Net destination {dest!r} is not an IPv4 address (or 'broadcast')")
        _need(ip.version == 4 and not (ip.is_multicast or ip.is_loopback or ip.is_unspecified or ip.is_link_local
                                       or ip.is_reserved), f"{where}: Art-Net destination {dest} must be a normal unicast IPv4 address")
    v["clock"] = clock_settings(v.get("clock"), i)
    return v


def validate(cfg):
    """Return a normalised copy of cfg or raise ConfigError."""
    _need(isinstance(cfg, dict), "config must be an object")
    unknown = sorted(set(cfg) - set(TOP_LEVEL))
    # a config of the full AVAntpServer appliance (wan, lan, vlans) must not load as "no interfaces" without a word
    _need(not unknown, f"unknown setting {unknown}: network, VLANs and firewall are configured in the Enzo WebUI, not here")
    up = cfg.setdefault("upstream", {})
    _need(isinstance(up, dict), "upstream must be an object")
    for k in ("default", "backup", "custom"):
        up.setdefault(k, [])
        _need(isinstance(up[k], list), f"upstream.{k} must be a list")
        up[k] = [_host(h, f"upstream.{k}") for h in up[k]]
    _need(up["default"] or up["backup"] or up["custom"], "at least one upstream NTP source required")
    up.setdefault("local_fallback", False)
    _need(isinstance(up["local_fallback"], bool), "upstream.local_fallback must be true or false")
    up.setdefault("holdover_hours", None)
    h = up["holdover_hours"]
    _need(h is None or isinstance(h, int) and not isinstance(h, bool) and 0 <= h <= MAX_HOLDOVER_HOURS,
          f"upstream.holdover_hours must be empty (never stop) or a whole number from 0 (stop at once) to {MAX_HOLDOVER_HOURS}")

    ifs = cfg.setdefault("interfaces", [])
    _need(isinstance(ifs, list), "interfaces must be a list")
    _need(len(ifs) <= MAX_INTERFACES, f"at most {MAX_INTERFACES} interfaces")
    seen, names = set(), set()
    for v in ifs:
        _interface(v, names)
        _need(v["iface"] not in seen, f"interface {v['iface']} is listed twice")
        seen.add(v["iface"])
    web = cfg.setdefault("webui", {})
    _need(isinstance(web, dict), "webui must be an object")
    web.setdefault("port", 8443)
    _need(web["port"] == 8443, "webui.port is fixed at 8443")
    return cfg


def clock_settings(raw, where="?"):
    """The wall clock's settings with defaults filled in. Raises ConfigError for anything not allowed."""
    _need(raw is None or isinstance(raw, dict), f"interface {where}: clock must be an object")
    c = dict(CLOCK_DEFAULT, **(raw or {}))
    _need(set(c) == set(CLOCK_DEFAULT), f"interface {where}: unknown clock setting {sorted(set(c) - set(CLOCK_DEFAULT))}")
    for k in CLOCK_FLAGS:
        _need(isinstance(c[k], bool), f"interface {where}: clock.{k} must be true or false")
    for k, allowed in CLOCK_CHOICES.items():
        _need(c[k] in allowed, f"interface {where}: clock.{k} must be one of {allowed}")
    for k in ("fg", "bg"):
        _need(isinstance(c[k], str) and COLOR_RE.match(c[k]), f"interface {where}: clock.{k} must be a colour like #00ee88")
        c[k] = c[k].lower()
    return c


def load(path):
    with open(path) as f:
        return validate(json.load(f))


def dump(cfg):
    """JSON-safe copy of a validated config."""
    return json.loads(json.dumps(cfg))
