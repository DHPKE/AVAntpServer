import copy
import unittest

from avantp import config, render

BASE = {
    "upstream": {"default": ["pool.ntp.org"], "backup": ["time.cloudflare.com"], "custom": []},
    "interfaces": [
        {"iface": "lan1", "name": "mgmt", "timezone": "Europe/Berlin"},
        {"iface": "lan2.20", "name": "show", "timezone": "America/New_York", "timecode": {"artnet": True}},
        {"iface": "lan2.30", "name": "dhcp-site"},
    ],
}


def link(*addrs, up=True):
    """A netinfo.links() entry: addrs are (ip, broadcast, network) tuples."""
    return {"state": "up" if up else "down", "up": up, "mac": "", "v4": list(addrs)}


LINKS = {
    "lan1": link(("10.10.10.2", "10.10.10.255", "10.10.10.0/24")),
    "lan2.20": link(("10.20.0.2", "10.20.0.255", "10.20.0.0/24")),
    "lan2.30": link(("10.3.10.1", "10.3.31.255", "10.3.0.0/19")),
}


def cfg(**edit):
    c = copy.deepcopy(BASE)
    for k, v in edit.items():
        c[k] = v
    return config.validate(c)


class Validation(unittest.TestCase):
    def bad(self, c, text=""):
        with self.assertRaises(config.ConfigError) as cm:
            config.validate(c)
        self.assertIn(text, str(cm.exception))

    def test_ok(self):
        c = cfg()
        self.assertEqual([v["iface"] for v in c["interfaces"]], ["lan1", "lan2.20", "lan2.30"])
        self.assertTrue(all(v["ntp"] for v in c["interfaces"]))                    # NTP is on unless switched off
        self.assertEqual(c["interfaces"][2]["timezone"], "UTC")

    def test_first_start_has_no_interfaces(self):
        self.assertEqual(config.validate({"upstream": {"default": ["pool.ntp.org"]}})["interfaces"], [])

    def test_max_20_interfaces(self):
        ifs = [{"iface": f"lan2.{100 + i}"} for i in range(21)]
        self.bad({**copy.deepcopy(BASE), "interfaces": ifs}, "at most 20")
        config.validate({**copy.deepcopy(BASE), "interfaces": ifs[:20]})

    def test_each_interface_once(self):
        c = copy.deepcopy(BASE)
        c["interfaces"][1]["iface"] = "lan1"
        self.bad(c, "listed twice")

    def test_interface_names_are_checked(self):
        for ok in ("lan1", "lan2.10", "lan2.4094", "tailscale0", "zt5u4y6hmc", "wg0", "br-lan"):
            c = copy.deepcopy(BASE)
            c["interfaces"][0]["iface"] = ok
            self.assertEqual(config.validate(c)["interfaces"][0]["iface"], ok)
        for bad in ("", "LAN1", "lan 1", "lan1;reboot", "../x", ".hidden", "a" * 16, None, 5, "lan1\n"):
            c = copy.deepcopy(BASE)
            c["interfaces"][0]["iface"] = bad
            self.bad(c, "invalid interface name")

    def test_loopback_end0_and_tunnels_cannot_be_chosen(self):
        for bad in ("lo", "end0", "sit0", "ip6tnl0"):
            c = copy.deepcopy(BASE)
            c["interfaces"][0]["iface"] = bad
            self.bad(c, "cannot be used")
            self.assertFalse(config.selectable(bad))
        for ok in ("lan1", "lan2.10", "end1", "tun0", "tailscale0"):
            self.assertTrue(config.selectable(ok), ok)

    def test_the_network_belongs_to_the_enzo(self):
        """A config of the full appliance must not load as 'nothing to do': it would silently serve nobody."""
        for k in ("wan", "lan", "vlans", "nodered"):
            c = copy.deepcopy(BASE)
            c[k] = {}
            self.bad(c, "Enzo WebUI")

    def test_name_defaults_to_the_interface(self):
        c = copy.deepcopy(BASE)
        del c["interfaces"][0]["name"]
        c["interfaces"][1]["name"] = "   "
        got = config.validate(c)["interfaces"]
        self.assertEqual((got[0]["name"], got[1]["name"]), ("lan1", "lan2.20"))

    def test_timezone_by_city(self):
        for ok in ("Europe/Berlin", "America/Argentina/Buenos_Aires", "UTC", "Asia/Kathmandu"):
            c = copy.deepcopy(BASE)
            c["interfaces"][0]["timezone"] = ok
            self.assertEqual(config.validate(c)["interfaces"][0]["timezone"], ok)
        for bad in ("Mars/Olympus", "../../etc/passwd", "Europe/Berlin\nx", "", 60, "A" * 50):
            c = copy.deepcopy(BASE)
            c["interfaces"][0]["timezone"] = bad
            self.bad(c)

    def test_injection_rejected(self):
        for h in ("pool.ntp.org\nlocal stratum 1", "pool.ntp.org\n", "a b", "x;y", ""):
            c = copy.deepcopy(BASE)
            c["upstream"]["custom"] = [h]
            self.bad(c)
        c = copy.deepcopy(BASE)
        c["interfaces"][0]["name"] = "a\nb"
        self.bad(c)

    def test_names_are_human_labels(self):
        for ok in ("Dante Prim", "Dante Sec", "Audio Control", "MA\u2013NET", "MA-NET", "sACN", "VideoStreaming",
                   "\u00dcber (1)", "A", "x" * 32, "  spaced   out  "):
            c = copy.deepcopy(BASE)
            c["interfaces"][0]["name"] = ok
            v = config.validate(c)["interfaces"][0]
            self.assertEqual(v["name"], " ".join(ok.split()))        # trimmed + collapsed
        for bad in ("x" * 33, "a#b", 'a"b', "a;b", "<script>", "a\nb", "a\tb", "a\x00b", "a\u2028b", "-lead", 5):
            c = copy.deepcopy(BASE)
            c["interfaces"][0]["name"] = bad
            self.bad(c)

    def test_name_error_says_what_is_allowed(self):
        c = copy.deepcopy(BASE)
        c["interfaces"][0]["name"] = "a#b"
        with self.assertRaises(config.ConfigError) as cm:
            config.validate(c)
        self.assertIn("letters, digits, space", str(cm.exception))
        self.assertIn("interface lan1", str(cm.exception))

    def test_names_unique_ignoring_case(self):
        c = copy.deepcopy(BASE)
        c["interfaces"][0]["name"], c["interfaces"][1]["name"] = "Dante Prim", "dante  PRIM"
        self.bad(c, "duplicate name")

    def test_switches_must_be_real_booleans(self):
        for where, key in ((None, "ntp"), ("timecode", "artnet"), ("timecode", "mtc_rtp")):
            for bad in ("no", 0, 1, None):
                c = copy.deepcopy(BASE)
                d = c["interfaces"][0] if where is None else c["interfaces"][0].setdefault("timecode", {})
                d[key] = bad
                self.bad(c, "true or false")

    def test_artnet_destination_validation(self):
        def with_dest(dest):
            c = copy.deepcopy(BASE)
            c["interfaces"][1]["timecode"] = {"artnet": True, "mtc_rtp": False, "fps": 25, "artnet_dest": dest}
            return c
        self.assertEqual(config.validate(with_dest("broadcast"))["interfaces"][1]["timecode"]["artnet_dest"], "broadcast")
        self.assertEqual(config.validate(with_dest(" BROADCAST "))["interfaces"][1]["timecode"]["artnet_dest"], "broadcast")
        self.assertEqual(config.validate(with_dest(""))["interfaces"][1]["timecode"]["artnet_dest"], "broadcast")
        self.assertEqual(config.validate(with_dest(" 10.20.0.50 "))["interfaces"][1]["timecode"]["artnet_dest"], "10.20.0.50")
        # the network is only known at run time (DHCP): any plain unicast IPv4 is accepted here, the sender checks the rest
        self.assertEqual(config.validate(with_dest("10.99.1.1"))["interfaces"][1]["timecode"]["artnet_dest"], "10.99.1.1")
        for bad, why in (("224.0.0.1", "unicast"), ("127.0.0.1", "unicast"), ("0.0.0.0", "unicast"), ("169.254.1.1", "unicast"),
                         ("255.255.255.255", "unicast"), ("::1", "unicast"), ("host.example.org", "not an IPv4"),
                         ("10.20.0.5; reboot", "not an IPv4"), ("10.20.0", "not an IPv4"), (5, "must be")):
            with self.assertRaises(config.ConfigError, msg=repr(bad)) as cm:
                config.validate(with_dest(bad))
            self.assertIn(why, str(cm.exception), repr(bad))

    def test_fps(self):
        for ok in config.FRAME_RATES:
            c = copy.deepcopy(BASE)
            c["interfaces"][1]["timecode"]["fps"] = ok
            config.validate(c)
        for bad in (23.976, 50, "25", None):
            c = copy.deepcopy(BASE)
            c["interfaces"][1]["timecode"]["fps"] = bad
            self.bad(c, "fps")

    def test_holdover_hours_validated(self):
        self.assertIsNone(cfg()["upstream"]["holdover_hours"])                        # not set: never stop
        for good in (None, 0, 1, 24, config.MAX_HOLDOVER_HOURS):
            c = copy.deepcopy(BASE)
            c["upstream"]["holdover_hours"] = good
            self.assertEqual(config.validate(c)["upstream"]["holdover_hours"], good)
        for bad in (-1, config.MAX_HOLDOVER_HOURS + 1, 1.5, "6", True, ""):
            c = copy.deepcopy(BASE)
            c["upstream"]["holdover_hours"] = bad
            with self.assertRaises(config.ConfigError):
                config.validate(c)

    def test_clock_settings_get_defaults_and_reject_anything_else(self):
        self.assertEqual(cfg()["interfaces"][0]["clock"], config.CLOCK_DEFAULT)
        c = copy.deepcopy(BASE)
        c["interfaces"][0]["clock"] = {"seconds": False, "month_style": "numeric", "lang": "de", "font": "oxanium", "fg": "#FF9900"}
        got = config.validate(c)["interfaces"][0]["clock"]
        self.assertEqual((got["seconds"], got["month_style"], got["lang"], got["font"], got["fg"]), (False, "numeric", "de", "oxanium", "#ff9900"))
        self.assertTrue(got["year"])                                                  # what was not given keeps its default
        for bad in ({"seconds": "yes"}, {"seconds": 1}, {"font": "comic-sans"}, {"lang": "fr"}, {"month_style": "x"},
                    {"fg": "red"}, {"bg": "#12345"}, {"bg": "#12345g"}, {"nonsense": True}, [], "x"):
            c = copy.deepcopy(BASE)
            c["interfaces"][0]["clock"] = bad
            with self.assertRaises(config.ConfigError, msg=bad):
                config.validate(c)

    def test_survives_dump_and_reload(self):
        c = cfg()
        self.assertEqual(config.validate(config.dump(c)), c)


class Render(unittest.TestCase):
    def test_chrony(self):
        c = render.chrony(cfg(), LINKS)
        self.assertIn("pool pool.ntp.org iburst prefer", c)
        self.assertIn("server time.cloudflare.com iburst", c)
        self.assertIn("allow 10.3.0.0/19\nallow 10.10.10.0/24\nallow 10.20.0.0/24\n", c)     # in address order
        self.assertNotIn("allow all", c)
        self.assertNotIn("local stratum", c)

    def test_allow_lines_follow_the_live_subnets_of_serving_interfaces_only(self):
        c = copy.deepcopy(BASE)
        c["interfaces"][1]["ntp"] = False
        c = config.validate(c)
        self.assertEqual(render.chrony_access(c, LINKS), ["allow 10.3.0.0/19", "allow 10.10.10.0/24"])
        moved = dict(LINKS, **{"lan2.30": link(("192.168.7.20", "192.168.7.255", "192.168.7.0/24"))})   # a new DHCP lease
        self.assertEqual(render.chrony_access(c, moved), ["allow 10.10.10.0/24", "allow 192.168.7.0/24"])

    def test_missing_interfaces_and_ones_without_an_address_serve_nobody_yet(self):
        c = cfg()
        self.assertEqual(render.chrony_access(c, {}), [])                                  # chronyd's default: answer nobody
        self.assertEqual(render.chrony_access(c, {"lan1": link(), "lan2.20": link(up=False)}), [])
        self.assertNotIn("allow", render.chrony(c, {}))

    def test_every_address_of_an_interface_counts_once(self):
        two = {"lan1": link(("10.10.10.2", "10.10.10.255", "10.10.10.0/24"), ("10.10.10.3", "10.10.10.255", "10.10.10.0/24"),
                            ("172.16.0.1", "172.16.0.255", "172.16.0.0/24")),
               "lan2.20": link(("10.10.10.9", "10.10.10.255", "10.10.10.0/24"))}
        self.assertEqual(render.serving_networks(cfg(), two), ["10.10.10.0/24", "172.16.0.0/24"])

    def test_local_fallback(self):
        c = copy.deepcopy(BASE)
        c["upstream"]["local_fallback"] = True
        self.assertIn("local stratum 10 orphan", render.chrony(config.validate(c), LINKS))

    def test_ip_upstreams_are_servers_not_pools(self):
        c = copy.deepcopy(BASE)
        c["upstream"]["default"] = ["192.0.2.1"]
        self.assertIn("server 192.0.2.1 iburst prefer", render.chrony(config.validate(c), LINKS))

    def test_without_access_compares_everything_but_the_allow_lines(self):
        a, b = render.chrony(cfg(), LINKS), render.chrony(cfg(), {})
        self.assertNotEqual(a, b)
        self.assertEqual(render.without_access(a), render.without_access(b))
        c = copy.deepcopy(BASE)
        c["upstream"]["backup"] = []
        self.assertNotEqual(render.without_access(a), render.without_access(render.chrony(config.validate(c), LINKS)))

    def test_names_never_reach_chrony_conf(self):
        c = copy.deepcopy(BASE)
        c["interfaces"][0]["name"] = "Dante Prim (A\u2013B)"
        self.assertNotIn("Dante", render.chrony(config.validate(c), LINKS))


if __name__ == "__main__":
    unittest.main()
