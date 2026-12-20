import copy
import json
import os
import tempfile
import unittest

from avantp import apply, config, render
from tests.test_avantp import BASE, LINKS, link


class ApplyTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.p = apply.Paths(self.root)
        os.makedirs(self.p.data)
        os.makedirs(self.p.run)
        self.ex = apply.FakeExecutor(links=dict(LINKS))

    def pend(self, cfg=None):
        with open(os.path.join(self.p.data, "pending.json"), "w") as f:
            json.dump(cfg or BASE, f)
        open(os.path.join(self.p.data, "apply.request"), "w").close()

    def status(self):
        try:
            return json.load(open(os.path.join(self.p.run, "status.json")))
        except (FileNotFoundError, ValueError):
            return {}

    def f(self, rel):
        return os.path.join(self.root, rel)

    def chrony_conf(self):
        return open(self.f("etc/chrony/chrony.conf")).read()

    def test_happy_path(self):
        self.pend()
        self.assertEqual(apply.run_once(self.p, self.ex), "applied")
        self.assertEqual(self.status()["state"], "applied")
        self.assertIn("allow 10.20.0.0/24", self.chrony_conf())                       # from the live address of lan2.20
        self.assertEqual(json.load(open(self.f("etc/avantp/config.json")))["interfaces"][0]["iface"], "lan1")
        self.assertFalse(os.path.exists(os.path.join(self.p.data, "apply.request")))
        self.assertEqual(self.ex.calls, ["preflight", "restart"])                     # a new chrony.conf: chronyd restarts

    def test_only_two_files_are_written(self):
        self.pend()
        apply.run_once(self.p, self.ex)
        written = {os.path.relpath(os.path.join(d, n), self.root) for d, _, files in os.walk(self.root) for n in files}
        self.assertEqual({w.replace(os.sep, "/") for w in written if not w.startswith(("var", "run"))},
                         {"etc/chrony/chrony.conf", "etc/avantp/config.json"})        # no network file, no firewall

    def test_reapplying_the_same_config_does_not_restart_chronyd(self):
        self.pend()
        apply.run_once(self.p, self.ex)
        self.ex.calls.clear()
        self.pend()
        self.assertEqual(apply.run_once(self.p, self.ex), "applied")
        self.assertEqual(self.ex.calls, [])

    def test_a_change_of_the_ntp_switches_only_does_not_restart_chronyd(self):
        self.pend()
        apply.run_once(self.p, self.ex)
        self.ex.calls.clear()
        c = copy.deepcopy(BASE)
        c["interfaces"][1]["ntp"] = False
        self.pend(c)
        self.assertEqual(apply.run_once(self.p, self.ex), "applied")
        self.assertNotIn("allow 10.20.0.0/24", self.chrony_conf())
        self.assertEqual(self.ex.calls, ["preflight"])                                 # the watchdog sets the rules live
        c["upstream"]["backup"] = []
        self.pend(c)
        apply.run_once(self.p, self.ex)
        self.assertEqual(self.ex.calls, ["preflight", "preflight", "restart"])          # another server: chronyd must restart

    def test_invalid_pending_changes_nothing(self):
        bad = copy.deepcopy(BASE)
        bad["interfaces"][1]["iface"] = "lan1"
        self.pend(bad)
        self.assertEqual(apply.run_once(self.p, self.ex), "error")
        self.assertIn("listed twice", self.status()["error"])
        self.assertFalse(os.path.exists(self.f("etc/chrony/chrony.conf")))
        self.assertFalse(os.path.exists(self.f("etc/avantp/config.json")))
        self.assertEqual(self.ex.calls, [])

    def test_an_old_appliance_config_is_refused_with_a_reason(self):
        self.pend({"wan": {"iface": "enp4s0"}, "lan": {"iface": "enp3s0"}, "upstream": {"default": ["pool.ntp.org"]}, "vlans": []})
        self.assertEqual(apply.run_once(self.p, self.ex), "error")
        self.assertIn("Enzo WebUI", self.status()["error"])

    def test_a_chrony_conf_that_chronyd_refuses_is_never_put_in_place(self):
        os.makedirs(self.f("etc/chrony"))
        open(self.f("etc/chrony/chrony.conf"), "w").write("ORIGINAL\n")
        self.ex = apply.FakeExecutor(links=LINKS, fail_preflight=True)
        self.pend()
        self.assertEqual(apply.run_once(self.p, self.ex), "error")
        self.assertIn("nothing was changed", self.status()["error"])
        self.assertEqual(self.chrony_conf(), "ORIGINAL\n")
        self.assertFalse(os.path.exists(self.f("etc/avantp/config.json")))             # the active config stays what runs

    def test_a_chronyd_that_does_not_start_gets_its_previous_file_back(self):
        os.makedirs(self.f("etc/chrony"))
        open(self.f("etc/chrony/chrony.conf"), "w").write("ORIGINAL\n")
        self.ex = apply.FakeExecutor(links=LINKS, fail_restart=True)
        self.pend()
        self.assertEqual(apply.run_once(self.p, self.ex), "error")
        self.assertIn("previous one is back", self.status()["error"])
        self.assertEqual(self.chrony_conf(), "ORIGINAL\n")
        self.assertEqual(self.ex.calls, ["preflight", "restart", "restart"])           # and chronyd is started with it again
        self.assertFalse(os.path.exists(self.f("etc/avantp/config.json")))

    def test_symlinked_pending_is_refused(self):
        secret = self.f("secret.json")
        json.dump(BASE, open(secret, "w"))
        os.symlink(secret, os.path.join(self.p.data, "pending.json"))
        open(os.path.join(self.p.data, "apply.request"), "w").close()
        self.assertEqual(apply.run_once(self.p, self.ex), "error")
        self.assertFalse(os.path.exists(self.f("etc/chrony/chrony.conf")))

    def test_oversize_pending_is_refused(self):
        self.pend({"x": "a" * (apply.MAX_JSON + 10)})
        self.assertEqual(apply.run_once(self.p, self.ex), "error")


class FollowAddressesTest(unittest.TestCase):
    """The watchdog's report of new subnets starts the helper without a request: chrony.conf must follow by itself."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.p = apply.Paths(self.root)
        os.makedirs(self.p.data)
        os.makedirs(self.p.run)
        self.ex = apply.FakeExecutor(links=dict(LINKS))

    def activate(self):
        json.dump(BASE, open(os.path.join(self.p.data, "pending.json"), "w"))
        open(os.path.join(self.p.data, "apply.request"), "w").close()
        self.assertEqual(apply.run_once(self.p, self.ex), "applied")
        self.ex.calls.clear()

    def conf(self):
        return open(os.path.join(self.root, "etc/chrony/chrony.conf")).read()

    def test_nothing_happens_before_the_first_apply(self):
        self.assertEqual(apply.run_once(self.p, self.ex), "no-config")
        self.assertFalse(os.path.exists(os.path.join(self.root, "etc/chrony/chrony.conf")))   # Debian's file stays
        self.assertEqual(self.ex.calls, [])

    def test_unchanged_addresses_change_nothing(self):
        self.activate()
        before = os.stat(os.path.join(self.root, "etc/chrony/chrony.conf")).st_mtime_ns
        self.assertEqual(apply.run_once(self.p, self.ex), "unchanged")
        self.assertEqual(os.stat(os.path.join(self.root, "etc/chrony/chrony.conf")).st_mtime_ns, before)
        self.assertEqual(self.ex.calls, [])

    def test_a_new_dhcp_lease_rewrites_the_allow_lines_without_restarting_chronyd(self):
        self.activate()
        self.ex._links["lan2.30"] = link(("192.168.7.20", "192.168.7.255", "192.168.7.0/24"))
        self.assertEqual(apply.run_once(self.p, self.ex), "updated")
        self.assertIn("allow 192.168.7.0/24", self.conf())
        self.assertNotIn("allow 10.3.0.0/19", self.conf())
        self.assertEqual(self.ex.calls, ["preflight"])

    def test_an_interface_that_goes_away_and_comes_back(self):
        self.activate()
        gone = self.ex._links.pop("lan2.20")
        self.assertEqual(apply.run_once(self.p, self.ex), "updated")
        self.assertNotIn("10.20.0.0/24", self.conf())
        self.ex._links["lan2.20"] = gone
        self.assertEqual(apply.run_once(self.p, self.ex), "updated")
        self.assertIn("allow 10.20.0.0/24", self.conf())
        self.assertNotIn("restart", self.ex.calls)

    def test_a_failure_is_reported_in_the_status(self):
        self.activate()
        self.ex.fail_preflight = True
        self.ex._links["lan2.30"] = link(("192.168.7.20", "192.168.7.255", "192.168.7.0/24"))
        self.assertEqual(apply.run_once(self.p, self.ex), "error")
        st = json.load(open(os.path.join(self.p.run, "status.json")))
        self.assertEqual(st["state"], "error")
        self.assertIn("could not follow the new interface addresses", st["error"])
        self.assertIn("allow 10.3.0.0/19", self.conf())                                # the old file stays


class PreflightTest(unittest.TestCase):
    def test_chrony_candidate_is_readable_by_the_unprivileged_chronyd_and_cleaned_up(self):
        import stat
        from unittest import mock
        root = tempfile.mkdtemp()
        os.makedirs(os.path.join(root, "etc/chrony"))
        ex = apply.SystemExecutor(apply.Paths(root))
        seen = {}

        def fake_run(argv, **kw):
            if argv[0] == "chronyd":
                path = argv[-1]
                seen["path"], seen["mode"] = path, stat.S_IMODE(os.stat(path).st_mode)
                seen["dir_mode"] = stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode)
            return mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch("avantp.apply.subprocess.run", fake_run):
            ok, why = ex.preflight(render.chrony(config.validate(copy.deepcopy(BASE)), LINKS))
        self.assertTrue(ok, why)
        self.assertEqual(os.path.dirname(seen["path"]), os.path.join(root, "etc/chrony"))   # where AppArmor allows reads
        self.assertTrue(seen["mode"] & 0o044 and seen["dir_mode"] & 0o055)                    # others can read + traverse
        self.assertEqual(os.listdir(os.path.join(root, "etc/chrony")), [])                    # nothing left behind

    def test_failure_text_is_reported(self):
        from unittest import mock
        root = tempfile.mkdtemp()
        os.makedirs(os.path.join(root, "etc/chrony"))
        ex = apply.SystemExecutor(apply.Paths(root))
        with mock.patch("avantp.apply.subprocess.run",
                        lambda argv, **kw: mock.Mock(returncode=1 if argv[0] == "chronyd" else 0, stdout="", stderr="bad directive")):
            ok, why = ex.preflight("nonsense\n")
        self.assertFalse(ok)
        self.assertIn("bad directive", why)
        self.assertEqual(os.listdir(os.path.join(root, "etc/chrony")), [])

    def test_the_system_executor_only_ever_restarts_chrony(self):
        ex = apply.SystemExecutor(apply.Paths(tempfile.mkdtemp()))
        ran = []
        ex.sh = lambda *argv, check=True, timeout=60: ran.append(argv)
        ex.restart_chrony()
        self.assertEqual(ran, [("systemctl", "enable", "chrony"), ("systemctl", "restart", "chrony")])


if __name__ == "__main__":
    unittest.main()
