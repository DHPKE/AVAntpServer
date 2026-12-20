"""The interfaces as the kernel has them right now (`ip -j addr`), read only.

The Enzo's own WebUI creates the interfaces and gives them their addresses (static or DHCP); this app never changes
them. Whatever needs an address (chrony's allow lines, the Art-Net and MTC sockets, the wall clock's home page) asks here
again and again, so a new DHCP lease or an interface that comes and goes is noticed without anyone pressing anything.
"""
import ipaddress
import json
import subprocess

# operstate values of a link that can carry packets. UNKNOWN is what drivers without carrier detection (tun devices,
# some VLAN setups) report while they work fine.
UP_STATES = ("UP", "UNKNOWN")


def _ip_addr(timeout=3):
    try:
        out = subprocess.run(["ip", "-j", "addr"], capture_output=True, text=True, timeout=timeout).stdout
        data = json.loads(out or "[]")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []
    return data if isinstance(data, list) else []


def links(data=None):
    """{name: {"state", "up", "mac", "v4": [(ip, broadcast or None, network), ...]}} in the kernel's order. The broadcast
    address is worked out from address and prefix when the kernel has none recorded (a /31 or /32 has none)."""
    out = {}
    for i in _ip_addr() if data is None else data:
        name = i.get("ifname")
        if not isinstance(name, str):
            continue
        state = str(i.get("operstate", "UNKNOWN")).upper()
        v4 = []
        for a in i.get("addr_info", []):
            if a.get("family") != "inet" or "local" not in a:
                continue
            try:
                ifc = ipaddress.ip_interface(f"{a['local']}/{a.get('prefixlen', 32)}")
            except ValueError:
                continue
            bcast = a.get("broadcast")
            if not bcast and ifc.network.prefixlen <= 30:
                bcast = str(ifc.network.broadcast_address)
            v4.append((str(ifc.ip), bcast or None, str(ifc.network)))
        # a link that is administratively down has no "UP" flag even if its operstate is still being worked out
        up = state in UP_STATES and "UP" in i.get("flags", ["UP"])
        out[name] = {"state": state.lower(), "up": up, "mac": i.get("address", ""), "v4": v4}
    return out
