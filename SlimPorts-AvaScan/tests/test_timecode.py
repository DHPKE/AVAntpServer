import copy
import datetime
import json
import os
import socket
import tempfile
import time
import unittest

from avantp import config, timecode as tcm
from tests.test_avantp import BASE, link


def utc(*a):
    return datetime.datetime(*a, tzinfo=datetime.timezone.utc).timestamp()


class TimeMath(unittest.TestCase):
    def test_time_of_day_per_zone_including_daylight_saving(self):
        e = utc(2026, 10, 23, 12, 0, 0)                                        # Berlin and New York are on summer time
        self.assertEqual(tcm.timecode_at(e, "UTC", 25), (12, 0, 0, 0))
        self.assertEqual(tcm.timecode_at(e, "Europe/Berlin", 25), (14, 0, 0, 0))
        self.assertEqual(tcm.timecode_at(e, "America/New_York", 25), (8, 0, 0, 0))
        self.assertEqual(tcm.timecode_at(e, "Asia/Kathmandu", 25), (17, 45, 0, 0))   # +05:45
        w = utc(2026, 12, 23, 12, 0, 0)                                        # winter: Berlin +1, New York -5
        self.assertEqual(tcm.timecode_at(w, "Europe/Berlin", 25)[0], 13)
        self.assertEqual(tcm.timecode_at(w, "America/New_York", 25)[0], 7)

    def test_the_dst_changeover_moves_the_clock_by_an_hour(self):
        before = utc(2026, 10, 25, 0, 59, 59)                                  # 02:59:59 CEST
        after = utc(2026, 10, 25, 1, 0, 0)                                     # 02:00:00 CET again
        self.assertEqual(tcm.timecode_at(before, "Europe/Berlin", 25)[:3], (2, 59, 59))
        self.assertEqual(tcm.timecode_at(after, "Europe/Berlin", 25)[:3], (2, 0, 0))

    def test_frames_follow_the_frame_rate(self):
        base = utc(2026, 10, 23, 12, 0, 0)
        for fps, rate in ((24, 24), (25, 25), (30, 30)):
            self.assertEqual(tcm.timecode_at(base + 0.5, "UTC", fps)[3], rate // 2, fps)       # half a second in
            self.assertEqual(tcm.timecode_at(base + 0.999, "UTC", fps)[3], rate - 1, fps)      # never reaches `rate`
        self.assertEqual(tcm.timecode_at(base, "UTC", 29.97)[:3], (12, 0, 0))

    def test_drop_frame_labels(self):
        self.assertEqual(tcm.drop_frame(0), (0, 0, 0, 0))
        self.assertEqual(tcm.drop_frame(1798), (0, 0, 59, 28))
        self.assertEqual(tcm.drop_frame(1799), (0, 0, 59, 29))
        self.assertEqual(tcm.drop_frame(1800), (0, 1, 0, 2))                  # frames 0 and 1 are skipped
        self.assertEqual(tcm.drop_frame(17982), (0, 10, 0, 0))                # but not every tenth minute
        self.assertEqual(tcm.drop_frame(17982 * 6)[:2], (1, 0))               # an hour of 29.97 fps is 107892 frames
        self.assertEqual(tcm.drop_frame(17982 * 6 * 24 - 1)[0], 23)

    def test_every_frame_of_a_second_is_labelled_exactly_once_at_every_rate(self):
        base = utc(2026, 10, 23, 12, 0, 0)
        for fps in (24, 25, 30, 29.97):
            rate = tcm.FRAME_RATE[fps]
            labels = [tcm.timecode_at(base + (k + 0.0) / rate + 1e-4, "UTC", fps) for k in range(int(rate * 3))]
            self.assertEqual(len(set(labels)), len(labels), f"{fps} fps: a frame label repeated")
            if fps == 29.97:      # drop-frame counts 29.97 frames/s and so drifts up to a couple of frames from the wall clock
                self.assertEqual(labels[0][:3], (12, 0, 0))
                self.assertLessEqual(labels[0][3], 2)
            else:
                self.assertEqual(labels[0], (12, 0, 0, 0))

    def test_artnet_packet_layout(self):
        p = tcm.artnet_packet(13, 5, 21, 7, 25)
        self.assertEqual(len(p), 19)
        self.assertEqual(p[:8], b"Art-Net\x00")
        self.assertEqual(p[8:10], bytes([0x00, 0x97]))                        # OpCode 0x9700, low byte first
        self.assertEqual(p[10:12], bytes([0, 14]))                            # protocol version 14
        self.assertEqual(p[14:19], bytes([7, 21, 5, 13, 1]))                  # frames, seconds, minutes, hours, type 1 = 25 fps
        for fps, typ in ((24, 0), (25, 1), (29.97, 2), (30, 3)):
            self.assertEqual(tcm.artnet_packet(0, 0, 0, 0, fps)[18], typ)


class SupervisionTest(unittest.TestCase):
    def test_the_sender_loop_survives_an_unexpected_error_and_logs_it(self):
        from unittest import mock
        d = tempfile.mkdtemp()
        s = tcm.Sender(os.path.join(d, "c.json"), os.path.join(d, "s.json"))
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            if calls["n"] <= 2:
                raise RuntimeError("bug in the sender")
            if calls["n"] == 3:
                return None
            raise SystemExit                       # ends the test: SystemExit is not an Exception, so the loop lets it out
        s.tick = flaky
        with mock.patch("avantp.timecode.time.sleep") as sl, self.assertLogs("timecode", "ERROR") as cm:
            with self.assertRaises(SystemExit):
                s.run()
        self.assertEqual(calls["n"], 4)                                    # it kept going after both failures
        self.assertTrue(any("unexpected error in the sender loop (failure 2 in a row)" in m for m in cm.output))
        self.assertTrue(any("Traceback" in m and "bug in the sender" in m for m in cm.output))          # with the traceback
        self.assertIn(1, [c.args[0] for c in sl.call_args_list])           # backs off, so a permanent fault cannot spin
        self.assertIn(2, [c.args[0] for c in sl.call_args_list])

    def test_state_changes_are_logged_once_not_every_frame(self):
        d = tempfile.mkdtemp()
        cfg = copy.deepcopy(BASE)
        for v in cfg["interfaces"]:
            v["timecode"] = {"artnet": False, "mtc_rtp": False, "fps": 25}
        cfg["interfaces"][1]["timecode"]["artnet"] = True
        json.dump(config.dump(config.validate(cfg)), open(os.path.join(d, "c.json"), "w"))
        rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rx.bind(("127.0.0.1", 0))
        s = tcm.Sender(os.path.join(d, "c.json"), os.path.join(d, "s.json"), dest_override=("127.0.0.1", "127.0.0.1", rx.getsockname()[1]))
        with self.assertLogs("timecode", "INFO") as cm:
            end = time.time() + 0.6
            while time.time() < end:
                s.tick()
                time.sleep(0.004)
        rx.close()
        sending = [m for m in cm.output if "Art-Net sending" in m]
        self.assertEqual(len(sending), 1, cm.output)                       # ~15 frames were sent, one log line
        self.assertIn("lan2.20 show", sending[0])
        self.assertTrue(any("configuration loaded" in m for m in cm.output))


class AddressTest(unittest.TestCase):
    def test_broadcast_is_derived_when_the_kernel_has_none(self):
        from unittest import mock
        from avantp import netinfo
        js = json.dumps([
            {"ifname": "lo", "operstate": "UNKNOWN", "flags": ["LOOPBACK", "UP"],
             "addr_info": [{"family": "inet", "local": "127.0.0.1", "prefixlen": 8, "broadcast": "127.255.255.255"}]},
            {"ifname": "lan2.20", "operstate": "UP", "address": "aa:bb", "addr_info": [{"family": "inet", "local": "10.20.0.2", "prefixlen": 24}]},
            {"ifname": "lan2.30", "operstate": "UP",
             "addr_info": [{"family": "inet", "local": "10.3.10.1", "prefixlen": 19, "broadcast": "10.3.31.255"},
                           {"family": "inet", "local": "10.9.0.1", "prefixlen": 24}]},
            {"ifname": "ppp0", "operstate": "UNKNOWN", "addr_info": [{"family": "inet", "local": "10.0.0.1", "prefixlen": 32}]},
            {"ifname": "lan1", "operstate": "LOWERLAYERDOWN", "addr_info": [{"family": "inet", "local": "10.1.0.1", "prefixlen": 24}]},
            {"ifname": "lan3", "operstate": "DOWN", "flags": ["BROADCAST", "MULTICAST"], "addr_info": []},
            {"ifname": "x", "operstate": "UP", "addr_info": [{"family": "inet6", "local": "fe80::1", "prefixlen": 64}]}])
        with mock.patch("avantp.netinfo.subprocess.run", return_value=mock.Mock(stdout=js)):
            a = netinfo.links()
        self.assertEqual(a["lan2.20"]["v4"], [("10.20.0.2", "10.20.0.255", "10.20.0.0/24")])   # broadcast derived
        self.assertEqual(a["lan2.20"]["mac"], "aa:bb")
        self.assertEqual(a["lan2.30"]["v4"], [("10.3.10.1", "10.3.31.255", "10.3.0.0/19"),      # as reported; network from the prefix
                                              ("10.9.0.1", "10.9.0.255", "10.9.0.0/24")])        # every address, in order
        self.assertEqual(a["ppp0"]["v4"], [("10.0.0.1", None, "10.0.0.1/32")])                  # a /32 has no broadcast
        self.assertTrue(a["ppp0"]["up"])                                                        # UNKNOWN: no carrier detection, works
        self.assertFalse(a["lan1"]["up"])                                                       # no carrier: an address, but no link
        self.assertFalse(a["lan3"]["up"])
        self.assertEqual(a["x"]["v4"], [])
        with mock.patch("avantp.netinfo.subprocess.run", side_effect=FileNotFoundError):
            self.assertEqual(netinfo.links(), {})
        with mock.patch("avantp.netinfo.subprocess.run", return_value=mock.Mock(stdout="garbage")):
            self.assertEqual(netinfo.links(), {})


class UnicastTest(unittest.TestCase):
    """Art-Net to one receiver instead of a broadcast."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.cfg = os.path.join(self.dir, "c.json")
        self.rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.rx.bind(("127.0.0.1", 0))
        self.rx.settimeout(0.05)
        self.sent = []

    def tearDown(self):
        self.rx.close()

    def write(self, dest, tz="UTC"):
        c = copy.deepcopy(BASE)
        for v in c["interfaces"]:
            v["timecode"] = {"artnet": False, "mtc_rtp": False, "fps": 25}
        c["interfaces"][1]["timecode"] = {"artnet": True, "mtc_rtp": False, "fps": 25, "artnet_dest": dest}
        json.dump(config.dump(config.validate(c)), open(self.cfg, "w"))

    def sender(self, addresses):
        s = tcm.Sender(self.cfg, os.path.join(self.dir, "s.json"), addresses=lambda: addresses)
        # capture what would be sent and where, without a real network
        class FakeSock:
            def sendto(inner, data, addr):
                self.sent.append((addr, data))
            def close(inner): pass
        s._socket = lambda ip: FakeSock()
        return s

    def run_for(self, s, secs=0.3, iface="lan2.20"):
        end = time.time() + secs
        while time.time() < end:
            s.tick()
            time.sleep(0.004)
        s.write_status(force=True)
        return [x for x in json.load(open(os.path.join(self.dir, "s.json")))["interfaces"] if x["iface"] == iface][0]["artnet"]

    def test_unicast_goes_to_that_address_only(self):
        self.write("10.20.0.50")
        a = self.run_for(self.sender({"lan2.20": link(("10.20.0.2", "10.20.0.255", "10.20.0.0/24"))}))
        self.assertGreater(len(self.sent), 3)
        self.assertEqual({addr for addr, _ in self.sent}, {("10.20.0.50", 6454)})        # never the broadcast address
        self.assertEqual(a["state"], "sending")
        self.assertEqual(a["dest"], "10.20.0.50:6454 (unicast)")
        self.assertEqual(self.sent[0][1][:10], b"Art-Net\x00\x00\x97")                      # still a normal ArtTimeCode packet

    def test_broadcast_is_still_the_default_and_says_so(self):
        self.write("broadcast")
        a = self.run_for(self.sender({"lan2.20": link(("10.20.0.2", "10.20.0.255", "10.20.0.0/24"))}))
        self.assertEqual({addr for addr, _ in self.sent}, {("10.20.0.255", 6454)})
        self.assertEqual(a["dest"], "10.20.0.255:6454 (broadcast)")

    def test_a_destination_off_the_interface_is_refused_not_sent(self):
        # the subnet is only known at run time. 8.8.8.8 would leave through the default route
        c = copy.deepcopy(BASE)
        c["interfaces"][2]["timecode"] = {"artnet": True, "mtc_rtp": False, "fps": 25, "artnet_dest": "8.8.8.8"}   # lan2.30
        json.dump(config.dump(config.validate(c)), open(self.cfg, "w"))
        s = self.sender({"lan2.30": link(("10.3.10.1", "10.3.31.255", "10.3.0.0/19"))})
        a = self.run_for(s, iface="lan2.30")
        self.assertEqual(self.sent, [])                                                 # nothing at all went out
        self.assertEqual(a["state"], "error")
        self.assertIn("not on this interface's network 10.3.0.0/19", a["error"])
        # ... and it recovers by itself once the receiver is on that network
        c["interfaces"][2]["timecode"]["artnet_dest"] = "10.3.5.5"
        json.dump(config.dump(config.validate(c)), open(self.cfg, "w"))
        os.utime(self.cfg, (time.time() + 5, time.time() + 5))
        end = time.time() + 0.3
        while time.time() < end:
            s.tick()
            time.sleep(0.004)
        self.assertEqual({addr for addr, _ in self.sent}, {("10.3.5.5", 6454)})


def src_dev(src):
    return {"10.20.0.2": "lan2.20", "10.3.10.1": "lan2.30"}.get(src)


class RouteCheckTest(UnicastTest):
    """The kernel decides the interface: an address inside one interface's /19 may still be routed to another's /24."""

    def sender2(self, addresses, route, now=time.time):
        s = self.sender(addresses)
        s.route, s.now = route, now
        return s

    def test_an_address_the_kernel_routes_elsewhere_is_refused_with_a_clear_reason(self):
        c = copy.deepcopy(BASE)
        c["interfaces"][2]["timecode"] = {"artnet": True, "mtc_rtp": False, "fps": 25, "artnet_dest": "10.3.1.50"}   # lan2.30
        json.dump(config.dump(config.validate(c)), open(self.cfg, "w"))
        s = self.sender2({"lan2.30": link(("10.3.10.1", "10.3.31.255", "10.3.0.0/19"))}, lambda dest, src: "lan1")
        a = self.run_for(s, iface="lan2.30")
        self.assertEqual(self.sent, [])                                                 # nothing left the sender
        self.assertEqual(a["state"], "error")
        self.assertIn("through lan1, not through this interface (lan2.30)", a["error"])
        self.assertIn("Choose a receiver on lan2.30 (10.3.0.0/19)", a["error"])

    def test_a_bad_receiver_on_one_interface_does_not_stop_the_others(self):
        c = copy.deepcopy(BASE)
        c["interfaces"][1]["timecode"] = {"artnet": True, "mtc_rtp": False, "fps": 25, "artnet_dest": "broadcast"}       # lan2.20 fine
        c["interfaces"][2]["timecode"] = {"artnet": True, "mtc_rtp": False, "fps": 25, "artnet_dest": "10.3.1.50"}       # routed away
        json.dump(config.dump(config.validate(c)), open(self.cfg, "w"))
        s = self.sender2({"lan2.20": link(("10.20.0.2", "10.20.0.255", "10.20.0.0/24")),
                          "lan2.30": link(("10.3.10.1", "10.3.31.255", "10.3.0.0/19"))},
                         lambda d, src: "lan1" if d.startswith("10.3.1.") else src_dev(src))
        self.run_for(s, 0.4)
        st = {v["iface"]: v["artnet"] for v in json.load(open(os.path.join(self.dir, "s.json")))["interfaces"]}
        self.assertEqual(st["lan2.20"]["state"], "sending")                           # the other interface keeps its timecode
        self.assertEqual(st["lan2.30"]["state"], "error")                             # only the bad receiver is refused
        self.assertEqual({a for a, _ in self.sent}, {("10.20.0.255", 6454)})

    def test_routing_through_the_interface_is_fine_and_an_unknown_route_does_not_block(self):
        self.write("10.20.0.50")
        self.run_for(self.sender2({"lan2.20": link(("10.20.0.2", "10.20.0.255", "10.20.0.0/24"))}, lambda d, s: "lan2.20"))
        self.assertGreater(len(self.sent), 3)
        self.sent.clear()
        self.run_for(self.sender2({"lan2.20": link(("10.20.0.2", "10.20.0.255", "10.20.0.0/24"))}, lambda d, s: None))   # `ip` failed
        self.assertGreater(len(self.sent), 3)                                           # the firewall remains the backstop

    def test_a_route_that_changes_later_is_noticed(self):
        self.write("10.20.0.50")
        clock = [time.time()]
        via = ["lan2.20"]
        s = self.sender2({"lan2.20": link(("10.20.0.2", "10.20.0.255", "10.20.0.0/24"))}, lambda d, src: via[0], now=lambda: clock[0])
        for _ in range(3):
            clock[0] += 0.05
            s.tick()
        self.assertGreater(len(self.sent), 0)
        self.sent.clear()
        via[0] = "lan1"                                                                 # a more specific route appears
        clock[0] += 6                                                                   # the check repeats every 5 s
        s.tick()
        clock[0] += 0.2
        s.tick()
        self.assertEqual(self.sent, [])

    def test_a_blocked_send_is_explained_not_just_errno_1(self):
        self.write("10.20.0.50")
        s = self.sender2({"lan2.20": link(("10.20.0.2", "10.20.0.255", "10.20.0.0/24"))}, lambda d, src: None)

        class Blocked:
            def sendto(inner, data, addr):
                raise PermissionError(1, "Operation not permitted")
            def close(inner): pass
        s._socket = lambda ip: Blocked()
        a = self.run_for(s, 0.2)
        self.assertEqual(a["state"], "error")
        self.assertIn("a firewall rule blocked the packet", a["error"])
        self.assertIn("UDP 6454 out on lan2.20 in the Enzo WebUI", a["error"])
        self.assertNotIn("Operation not permitted", a["error"])


class SenderTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.cfg_path = os.path.join(self.dir, "config.json")
        self.status = os.path.join(self.dir, "status.json")
        self.rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.rx.bind(("127.0.0.1", 0))
        self.rx.settimeout(0.05)
        self.port = self.rx.getsockname()[1]

    def tearDown(self):
        self.rx.close()

    def write_cfg(self, mutate=None):
        c = copy.deepcopy(BASE)
        for v in c["interfaces"]:
            v["timecode"] = {"artnet": False, "mtc_rtp": False, "fps": 25}
        if mutate:
            mutate(c)
        json.dump(config.dump(config.validate(c)), open(self.cfg_path, "w"))

    def packets(self, secs):
        out, end = [], time.time() + secs
        while time.time() < end:
            yield_ = None
            try:
                yield_ = self.rx.recv(100)
            except socket.timeout:
                pass
            if yield_:
                out.append(yield_)
        return out

    def run_sender(self, s, secs):
        got, end = [], time.time() + secs
        while time.time() < end:
            s.tick()
            try:
                while True:
                    got.append(self.rx.recv(100))
            except socket.timeout:
                pass
            time.sleep(0.005)
        return got

    def test_nothing_is_sent_while_every_toggle_is_off(self):
        self.write_cfg()
        s = tcm.Sender(self.cfg_path, self.status, dest_override=("127.0.0.1", "127.0.0.1", self.port))
        self.assertEqual(self.run_sender(s, 0.5), [])
        st = json.load(open(self.status))
        self.assertTrue(all(v["artnet"]["state"] == "off" and v["mtc_rtp"]["state"] == "off" for v in st["interfaces"]))

    def test_nothing_is_sent_while_the_hold_time_without_an_upstream_is_used_up(self):
        from unittest import mock

        def mutate(c):
            c["interfaces"][1]["timecode"] = {"artnet": True, "mtc_rtp": True, "fps": 25}
        self.write_cfg(mutate)
        s = tcm.Sender(self.cfg_path, self.status, dest_override=("127.0.0.1", "127.0.0.1", self.port))
        with mock.patch.object(tcm.syncstate, "read_wan", return_value={"serving": False}):
            self.assertEqual(self.run_sender(s, 0.5), [])
            s.write_status(force=True)
            v = [x for x in json.load(open(self.status))["interfaces"] if x["iface"] == "lan2.20"][0]
            self.assertEqual((v["artnet"]["state"], v["mtc_rtp"]["state"]), ("held", "held"))
        s.held_at = 0                                                                         # the watchdog says serving again
        with mock.patch.object(tcm.syncstate, "read_wan", return_value={"serving": True}):
            self.assertTrue(len(self.run_sender(s, 0.5)) > 5)

    def test_one_packet_per_frame_in_the_interfaces_own_time_zone(self):
        def mutate(c):
            c["interfaces"][1]["timecode"] = {"artnet": True, "mtc_rtp": False, "fps": 25}   # lan2.20, New York
        self.write_cfg(mutate)
        s = tcm.Sender(self.cfg_path, self.status, dest_override=("127.0.0.1", "127.0.0.1", self.port))
        t0 = time.time()
        got = self.run_sender(s, 1.0)
        n = len(got)
        self.assertTrue(20 <= n <= 30, f"expected about 25 packets in 1 s, got {n}")
        ny = datetime.datetime.fromtimestamp(t0, __import__("zoneinfo").ZoneInfo("America/New_York"))
        first = got[0]
        self.assertEqual(first[:8], b"Art-Net\x00")
        self.assertEqual(first[17], ny.hour)                                              # hours field = New York's hour
        frames = [p[14] for p in got]
        for a, b in zip(frames, frames[1:]):
            self.assertIn((b - a) % 25, (1, 2), "frames must advance one at a time (a late tick may skip one)")
        s.write_status(force=True)                         # the service refreshes this file about once a second
        st = json.load(open(self.status))
        v = [x for x in st["interfaces"] if x["iface"] == "lan2.20"][0]
        self.assertEqual(v["artnet"]["state"], "sending")
        self.assertEqual(v["artnet"]["fps"], 25)
        self.assertEqual(v["artnet"]["sent"], n)
        self.assertEqual(v["artnet"]["dest"], f"127.0.0.1:{self.port}")
        self.assertRegex(v["artnet"]["last"], r"^\d\d:\d\d:\d\d:\d\d$")
        self.assertEqual([x["artnet"]["state"] for x in st["interfaces"] if x["iface"] != "lan2.20"], ["off", "off"])

    def state(self, s, key="artnet"):
        s.write_status(force=True)
        return [x for x in json.load(open(self.status))["interfaces"] if x["iface"] == "lan2.20"][0][key]["state"]

    def test_waits_for_the_interface_its_link_and_an_address_and_never_crashes(self):
        self.write_cfg(lambda c: c["interfaces"][1]["timecode"].update(artnet=True, mtc_rtp=True))
        s = tcm.Sender(self.cfg_path, self.status, addresses=lambda: {})
        orig = tcm.ARTNET_PORT
        tcm.ARTNET_PORT = self.port
        try:
            for links, expect in (({}, "missing"),                                                     # not created in the Enzo yet
                                  ({"lan2.20": link(("127.0.0.1", "127.0.0.1", "127.0.0.1/32"), up=False)}, "link-down"),
                                  ({"lan2.20": link()}, "no-address"),                                 # waiting for DHCP
                                  ({"lan2.20": link(("127.0.0.1", "127.0.0.1", "127.0.0.1/32"))}, "sending"),   # the lease arrives
                                  ({}, "missing")):                                                    # and the interface goes away
                s.addresses, s.addr_at = (lambda l=links: l), 0
                got = self.run_sender(s, 0.3)
                self.assertEqual(self.state(s), expect, links)
                self.assertEqual(bool(got), expect == "sending")
                if expect != "sending":
                    self.assertEqual(self.state(s, "mtc_rtp"), expect)
                    self.assertEqual(s.mtc, {})                                                         # no session socket left open
        finally:
            tcm.ARTNET_PORT = orig
            for ep in s.mtc.values():
                ep.close()

    def test_an_address_without_broadcast_says_so(self):
        self.write_cfg(lambda c: c["interfaces"][1]["timecode"].update(artnet=True))
        s = tcm.Sender(self.cfg_path, self.status, addresses=lambda: {"lan2.20": link(("10.0.0.1", None, "10.0.0.1/32"))})
        s._socket = lambda ip: None
        s.tick()
        s.write_status(force=True)
        v = [x for x in json.load(open(self.status))["interfaces"] if x["iface"] == "lan2.20"][0]["artnet"]
        self.assertEqual(v["state"], "error")
        self.assertIn("no broadcast address", v["error"])

    def test_a_send_error_reopens_the_socket_instead_of_failing_every_frame(self):
        self.write_cfg(lambda c: c["interfaces"][1]["timecode"].update(artnet=True))
        s = tcm.Sender(self.cfg_path, self.status, addresses=lambda: {"lan2.20": link(("10.20.0.2", "10.20.0.255", "10.20.0.0/24"))})
        opened, sent = [], []

        class Flaky:
            def sendto(inner, data, addr):
                sent.append(addr)
                if len(opened) == 1:
                    raise OSError(101, "Network is unreachable")                  # the address went away a moment ago
            def close(inner): pass
        s._socket = lambda ip: opened.append(ip) or Flaky()
        self.run_sender(s, 0.4)
        self.assertEqual(len(opened), 2)                                          # the failing socket was replaced once
        self.assertEqual(self.state(s), "sending")

    def test_a_changed_config_is_picked_up_without_restart(self):
        self.write_cfg()
        s = tcm.Sender(self.cfg_path, self.status, dest_override=("127.0.0.1", "127.0.0.1", self.port))
        self.assertEqual(self.run_sender(s, 0.2), [])
        time.sleep(0.05)
        self.write_cfg(lambda c: c["interfaces"][1]["timecode"].update(artnet=True, fps=30))
        os.utime(self.cfg_path, (time.time() + 5, time.time() + 5))
        got = self.run_sender(s, 0.6)
        self.assertGreater(len(got), 10)
        self.assertEqual(got[0][18], 3)                                                    # now 30 fps
        self.write_cfg()                                                                   # switched off again
        os.utime(self.cfg_path, (time.time() + 10, time.time() + 10))
        self.run_sender(s, 0.1)
        self.assertEqual(self.run_sender(s, 0.3), [])

    def test_a_broken_config_keeps_the_last_good_one(self):
        self.write_cfg(lambda c: c["interfaces"][1]["timecode"].update(artnet=True))
        s = tcm.Sender(self.cfg_path, self.status, dest_override=("127.0.0.1", "127.0.0.1", self.port))
        self.assertGreater(len(self.run_sender(s, 0.3)), 3)
        open(self.cfg_path, "w").write("{ not json")
        os.utime(self.cfg_path, (time.time() + 5, time.time() + 5))
        self.assertGreater(len(self.run_sender(s, 0.3)), 3)


if __name__ == "__main__":
    unittest.main()
