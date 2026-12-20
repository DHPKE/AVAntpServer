import json
import os
import subprocess
import sys
import tempfile
import unittest

from avantp import auth

ROOT = os.path.join(os.path.dirname(__file__), "..")


class PasswdTest(unittest.TestCase):
    """The Enzo WebUI runs the installer without a terminal: the first password must be settable from a pipe."""

    def run_passwd(self, args, text):
        d = tempfile.mkdtemp()
        env = dict(os.environ, AVANTP_DIR=d, PYTHONPATH=ROOT)
        r = subprocess.run([sys.executable, "-m", "avantp", "passwd", *args], input=text, capture_output=True, text=True,
                           env=env, cwd=ROOT, timeout=30)
        return r, auth.Users(os.path.join(d, "users.json")), d

    def test_two_lines_from_a_pipe(self):
        r, users, _ = self.run_passwd(["admin"], "correct horse battery\ncorrect horse battery\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(users.check("admin", "correct horse battery"))
        self.assertNotIn("GetPassWarning", r.stderr)                         # not getpass: it would read /dev/tty if there is one

    def test_explicit_stdin_one_line_and_the_default_user(self):
        r, users, _ = self.run_passwd(["--stdin"], "correct horse battery\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(users.check("admin", "correct horse battery"))

    def test_lines_that_differ_or_a_short_password_change_nothing(self):
        for text in ("correct horse battery\nother horse battery\n", "short\nshort\n", ""):
            r, users, d = self.run_passwd(["--stdin", "admin"], text)
            self.assertEqual(r.returncode, 1, text)
            self.assertFalse(os.path.exists(os.path.join(d, "users.json")), text)

    def test_the_file_is_private(self):
        r, _, d = self.run_passwd(["ops"], "correct horse battery\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(os.stat(os.path.join(d, "users.json")).st_mode & 0o077, 0)
        self.assertEqual(list(json.load(open(os.path.join(d, "users.json")))), ["ops"])

    def test_bad_arguments_print_the_usage(self):
        r, _, _ = self.run_passwd(["--force", "admin"], "")
        self.assertEqual(r.returncode, 2)
        self.assertIn("passwd [--stdin] [user]", r.stderr)


if __name__ == "__main__":
    unittest.main()
