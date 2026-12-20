"""Timecode senders. Time of day, in each interface's own time zone, sent at the interface's frame rate.

Art-Net: an ArtTimeCode packet (UDP 6454) per frame, broadcast on the interface's subnet (or unicast to one receiver on
it), only for interfaces that have the toggle on. The clock is the system clock (kept right by chrony). This runs
unprivileged: it only needs to send UDP. MTC over RTP-MIDI (rtpmidi.py) is a session listener per interface: receivers
connect to the box and then get the quarter frames.

The addresses are the ones the interfaces have right now (netinfo, re-read every 2 s): an interface that is missing, down
or still without an address is skipped and tried again, so a DHCP lease or a cable plugged in later is picked up by itself.

Status is written to a JSON file about once a second for the WebUI. The active config is re-read when it changes,
so an apply takes effect without restarting this service.
"""
import datetime
import errno
import ipaddress
import json
import logging
import os
import select
import socket
import struct
import subprocess
import time
import zoneinfo

from . import config, netinfo, syncstate

log = logging.getLogger("timecode")
ARTNET_PORT = 6454
ARTNET_OPCODE_TIMECODE = 0x9700
# ArtTimeCode "Type": 0 = 24 fps, 1 = 25 fps, 2 = 29.97 fps (drop frame), 3 = 30 fps
ARTNET_TYPE = {24: 0, 25: 1, 29.97: 2, 30: 3}
FRAME_RATE = {24: 24.0, 25: 25.0, 29.97: 30000 / 1001, 30: 30.0}


def drop_frame(n):
    """Frame count since midnight -> (h, m, s, f) in 29.97 fps drop-frame labelling (frames 0 and 1 are skipped each
    minute except every tenth minute)."""
    d, m = divmod(n, 17982)
    n += 18 * d + (2 * ((m - 2) // 1798) if m >= 2 else 0)
    return n // 108000 % 24, n // 1800 % 60, n // 30 % 60, n % 30


def timecode_at(epoch, tz, fps):
    """Time of day at `epoch` in zone `tz` as (hours, minutes, seconds, frames) for the frame rate `fps`."""
    local = datetime.datetime.fromtimestamp(epoch, zoneinfo.ZoneInfo(tz))
    since_midnight = local.hour * 3600 + local.minute * 60 + local.second + local.microsecond / 1e6
    if fps == 29.97:
        return drop_frame(int(since_midnight * 30000 / 1001))
    rate = int(fps)
    return local.hour, local.minute, local.second, min(rate - 1, int(local.microsecond / 1e6 * rate))


def artnet_packet(h, m, s, f, fps):
    """ArtTimeCode: 'Art-Net\\0', OpCode (low byte first), protocol version 14, two filler bytes, F S M H, Type."""
    return (b"Art-Net\x00" + struct.pack("<H", ARTNET_OPCODE_TIMECODE) + bytes([0, 14, 0, 0, f, s, m, h, ARTNET_TYPE[fps]]))


def fmt(tc):
    return "%02d:%02d:%02d:%02d" % tc


def route_dev(dest, src):
    """The interface the kernel would send a packet from `src` to `dest` through (None when it cannot tell)."""
    try:
        out = subprocess.run(["ip", "-j", "route", "get", dest, "from", src], capture_output=True, text=True, timeout=3).stdout
        return json.loads(out)[0].get("dev")
    except (OSError, ValueError, IndexError, KeyError, subprocess.TimeoutExpired):
        return None


# states in which an output waits for its interface; each is retried with every address refresh (every 2 s)
WAITING = {"missing": "interface {iface} does not exist (create it in the Enzo WebUI, or choose another one)",
           "link-down": "interface {iface} is down",
           "no-address": "waiting for an IPv4 address on {iface}"}


class Sender:
    """One Art-Net output and one MTC session listener per configured interface that has them on."""

    def __init__(self, cfg_path, status_path, dest_override=None, now=time.time, addresses=netinfo.links, route=route_dev):
        self.cfg_path, self.status_path, self.dest_override = cfg_path, status_path, dest_override
        self.now, self.addresses, self.route = now, addresses, route
        self.outputs = {}                  # interface -> dict(state, fps, tz, name, next, sent, last, dest, sock)
        self.mtc = {}                      # interface -> rtpmidi.Endpoint (MTC over RTP-MIDI session listener)
        self.cfg_mtime = None
        self.addr_at = 0
        self.addr = {}
        self.held, self.held_at = False, 0          # hold time without an upstream used up (the watchdog says so): send nothing
        self.written = 0

    # ---- configuration
    def reload(self):
        try:
            mtime = os.stat(self.cfg_path).st_mtime
            if mtime == self.cfg_mtime:
                return
            cfg = config.load(self.cfg_path)
        except (OSError, ValueError, config.ConfigError) as e:
            if self.cfg_mtime is None:
                self.cfg_mtime = -1
                log.warning("no usable configuration yet (%s); sending nothing until there is one", e)
            return
        self.cfg_mtime = mtime
        self.cfg = cfg
        log.info("configuration loaded: %d interfaces, Art-Net on for %s", len(cfg["interfaces"]),
                 [v["iface"] for v in cfg["interfaces"] if v["timecode"]["artnet"]] or "none")
        keep = {}
        for v in cfg["interfaces"]:
            old = self.outputs.get(v["iface"])
            on = v["timecode"]["artnet"]
            o = dict(old) if old else {"sent": 0, "last": None, "next": 0, "sock": None, "error": None}
            o.update(name=v["name"], iface=v["iface"], tz=v["timezone"], fps=v["timecode"]["fps"],
                     artnet=on, mtc=v["timecode"]["mtc_rtp"], to=v["timecode"]["artnet_dest"])
            keep[v["iface"]] = o
        for iface, o in self.outputs.items():
            if iface not in keep and o.get("sock"):
                o["sock"].close()
        for iface in [i for i in self.mtc if i not in keep]:
            self.mtc.pop(iface).close()
        self.outputs = keep

    def _state(self, o, state, detail=""):
        """Write every change of an interface's output state to the log (and nothing while it stays the same)."""
        if o.get("logged") != (state, detail):
            o["logged"] = (state, detail)
            msg = f"{o['iface']} {o['name']}: Art-Net {state}{' ' + detail if detail else ''}"
            (log.warning if state in ("error",) + tuple(WAITING) else log.info)(msg)

    def _route_ok(self, o, target, local_ip, net, t):
        """A unicast address inside this interface's network can still be reached through another interface when that
        other interface has a more specific route. Timecode for this interface must not leave by another one, so ask the
        kernel where the packet would go (re-checked every 5 s) and refuse if it is not this interface."""
        key = (target, local_ip)
        if o.get("route_key") != key or t - o.get("route_at", 0) > 5:
            o["route_key"], o["route_at"], o["route_via"] = key, t, self.route(target, local_ip)
        via = o["route_via"]
        if via is None or via == o["iface"]:
            return True
        why = (f"the kernel would send to {target} through {via}, not through this interface ({o['iface']}); nothing is sent. "
               f"Choose a receiver on {o['iface']}{' (' + net + ')' if net else ''}")
        o["error"], o["state"], o["dest"] = why, "error", None
        self._state(o, "error", f"({why})")
        return False

    def refresh_held(self):
        if self.now() - self.held_at >= 1:
            wan = syncstate.read_wan(self.now())
            self.held, self.held_at = bool(wan) and wan.get("serving") is False, self.now()

    def refresh_addresses(self):
        if self.now() - self.addr_at >= 2:
            self.addr, self.addr_at = self.addresses(), self.now()

    def where(self, iface):
        """(state, local ip, broadcast, network) of an interface right now; state is 'ok' or one of WAITING."""
        if self.dest_override:                                   # development / tests: fixed addresses
            return "ok", self.dest_override[0], self.dest_override[1], None
        link = self.addr.get(iface)
        if link is None:
            return "missing", None, None, None
        if not link["up"]:
            return "link-down", None, None, None
        if not link["v4"]:
            return "no-address", None, None, None
        return ("ok",) + tuple(link["v4"][0])

    # ---- sending
    def _socket(self, local_ip):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.bind((local_ip, 0))              # the source address picks the interface: the broadcast leaves on it
        return s

    def _close(self, o):
        if o["sock"]:
            o["sock"].close()
            o["sock"] = None

    def tick(self):
        """Send every frame that is due. Returns the time of the next due frame (or None when nothing is enabled)."""
        self.reload()
        self.refresh_addresses()
        self.refresh_held()
        t = self.now()
        nxt = None
        for o in self.outputs.values():
            if not o["artnet"]:
                self._close(o)
                o["error"] = None
                self._state(o, "off")
                continue
            if self.held:
                o["error"], o["state"] = None, "held"
                self._state(o, "held", "(no upstream for longer than the configured hold time; nothing is sent)")
                continue
            rate = FRAME_RATE[o["fps"]]
            state, local_ip, bcast, net = self.where(o["iface"])
            if state != "ok":
                # the interface is gone, down or without an address: nothing to send from; looked at again in 2 s
                self._close(o)
                o["error"], o["dest"], o["state"], o["next"] = None, None, state, 0
                self._state(o, state, "(" + WAITING[state].format(iface=o["iface"]) + ")")
                continue
            if o["sock"] is None or o.get("bound") != local_ip:
                try:
                    self._close(o)
                    o["sock"], o["bound"] = self._socket(local_ip), local_ip
                except OSError as e:
                    o["sock"], o["error"], o["state"] = None, str(e), "error"
                    self._state(o, "error", f"(cannot open a socket on {local_ip}: {e})")
                    continue
            unicast = o["to"] != "broadcast" and not self.dest_override
            target = o["to"] if unicast else bcast
            if not target:
                o["error"], o["state"], o["dest"] = f"{local_ip} ({net}) has no broadcast address: choose a unicast receiver", "error", None
                self._state(o, "error", f"({o['error']})")
                continue
            if unicast and net and ipaddress.ip_address(target) not in ipaddress.ip_network(net):
                # timecode for this interface stays on its network: refuse instead of letting it leave by another interface
                o["error"], o["state"], o["dest"] = f"{target} is not on this interface's network {net}", "error", None
                self._state(o, "error", f"(destination {target} is not on this interface's network {net}; nothing is sent)")
                continue
            if unicast and not self._route_ok(o, target, local_ip, net, t):
                continue
            o["dest"] = (f"{target}:{ARTNET_PORT} (unicast)" if unicast else
                         f"{target}:{ARTNET_PORT} (broadcast)" if not self.dest_override else f"{bcast}:{self.dest_override[2]}")
            if o["next"] == 0 or t - o["next"] > 1.0:          # first frame, or we fell behind: realign
                o["next"] = (int(t * rate) + 1) / rate
            while o["next"] <= t:
                # label the frame from 0.1 ms after its start: frame starts such as 1/24 s are not whole microseconds,
                # and rounding right on the boundary would repeat the previous frame number
                tc = timecode_at(o["next"] + 1e-4, o["tz"], o["fps"])
                try:
                    port = self.dest_override[2] if self.dest_override else ARTNET_PORT
                    o["sock"].sendto(artnet_packet(*tc, o["fps"]), (target if not self.dest_override else bcast, port))
                    o["sent"] += 1
                    o["last"], o["error"], o["state"] = fmt(tc), None, "sending"
                    self._state(o, "sending", f"{o['fps']} fps, zone {o['tz']}, to {o['dest']}")
                except OSError as e:
                    why = (f"a firewall rule blocked the packet: allow UDP {ARTNET_PORT} out on {o['iface']} in the Enzo WebUI"
                           if e.errno == errno.EPERM else str(e))
                    o["error"], o["state"] = f"send to {o['dest']} failed: {why}", "error"
                    self._state(o, "error", f"(send to {o['dest']} failed: {why})")
                    # the address may have gone a moment ago: open a new socket on the next look instead of failing every frame
                    self._close(o)
                    o["next"] = 0
                    break
                o["next"] += 1 / rate
            if o["next"]:
                nxt = o["next"] if nxt is None else min(nxt, o["next"])
        mtc_due = self._tick_mtc()
        if mtc_due is not None:
            nxt = mtc_due if nxt is None else min(nxt, mtc_due)
        self.write_status()
        return nxt

    # ---- MTC over RTP-MIDI
    def _tick_mtc(self):
        from . import rtpmidi
        due, t = None, self.now()
        for iface, o in self.outputs.items():
            ep = self.mtc.get(iface)
            if not o["mtc"] or self.held:
                if ep:
                    ep.close()
                    del self.mtc[iface]
                    log.info("%s %s: MTC %s", iface, o["name"], "off" if not o["mtc"] else "held (hold time without an upstream used up)")
                o["mtc_state"] = {"state": "off" if not o["mtc"] else "held"}
                continue
            state, local_ip, _, net = self.where(iface)
            ports = (rtpmidi.CONTROL_PORT, rtpmidi.DATA_PORT)
            if self.dest_override and len(self.dest_override) > 3:      # development / tests: fixed ports
                ports = (self.dest_override[3], self.dest_override[3] + 1)
            if state != "ok":
                if ep:
                    ep.close()
                    del self.mtc[iface]
                o["mtc_state"] = {"state": state}
                self._mtc_note(o, state, "(" + WAITING[state].format(iface=iface) + ")")
                continue
            ident = (local_ip, o["fps"], o["tz"], o["name"], ports)
            if ep is not None and o.get("mtc_ident") != ident:
                ep.close()
                ep = None
            if ep is None:
                try:
                    ep = self.mtc[iface] = rtpmidi.Endpoint("AvaNTPServerPorts " + o["name"], local_ip, o["fps"], o["tz"], net, ports)
                    o["mtc_ident"], o["mtc_state_at"] = ident, None
                except OSError as e:
                    self.mtc.pop(iface, None)
                    o["mtc_state"] = {"state": "error", "error": f"cannot listen on {local_ip}:{ports[0]}: {e}"}
                    self._mtc_note(o, "error", f"({o['mtc_state']['error']})")
                    continue
            nxt = ep.tick()
            due = nxt if due is None else min(due, nxt)
            if o.get("mtc_state_at") is None or t - o["mtc_state_at"] >= 1:     # the quarter frames run at 100 Hz: report once a second
                o["mtc_state_at"] = t
                st = o["mtc_state"] = ep.status()
                self._mtc_note(o, st["state"], f"on {st['listen']}, session \"{st['name']}\", {len(st['peers'])} receiver(s) connected")
        return due

    def _mtc_note(self, o, state, detail=""):
        if o.get("mtc_logged") != (state, detail):
            o["mtc_logged"] = (state, detail)
            (log.warning if state in ("error",) + tuple(WAITING) else log.info)(f"{o['iface']} {o['name']}: MTC {state} {detail}")

    def mtc_sockets(self):
        return [sock for ep in self.mtc.values() for sock in ep.sockets()]

    # ---- status for the WebUI
    def write_status(self, force=False):
        if not force and self.now() - self.written < 1.0:
            return
        self.written = self.now()
        out = []
        for iface, o in self.outputs.items():
            a = ({"state": "off"} if not o["artnet"] else
                 {"state": o.get("state", "starting"), "fps": o["fps"], "dest": o.get("dest"), "sent": o["sent"],
                  "last": o["last"], "error": o["error"]})
            m = o.get("mtc_state", {"state": "starting"}) if o["mtc"] else {"state": "off"}
            out.append({"iface": iface, "name": o["name"], "tz": o["tz"], "artnet": a, "mtc_rtp": m})
        doc = json.dumps({"time": self.now(), "interfaces": out})
        os.makedirs(os.path.dirname(self.status_path), exist_ok=True)
        tmp = self.status_path + ".tmp"
        with open(tmp, "w") as f:
            f.write(doc)
        os.replace(tmp, self.status_path)

    def run(self):
        log.info("timecode sender started")
        failures = 0
        while True:
            try:
                nxt = self.tick()
                failures = 0
            except Exception:
                # never die on a bug: log it with its traceback, wait a moment (so a persistent fault cannot spin), carry on
                failures += 1
                log.exception("unexpected error in the sender loop (failure %d in a row)", failures)
                time.sleep(min(30, failures))
                continue
            wait = 0.5 if nxt is None else max(0.0, min(0.5, nxt - self.now()))
            socks = self.mtc_sockets()
            if socks:
                select.select(socks, [], [], wait)                      # wake up for a session packet or the next quarter frame
            else:
                time.sleep(wait)


def main(cfg_path, status_path, dest=None):
    Sender(cfg_path, status_path, dest_override=dest).run()
