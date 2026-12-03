import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import cli  # noqa: E402
from muse import AuthError  # noqa: E402


class MissingCookiesTests(unittest.TestCase):
    def test_connect_without_a_cookies_file_gives_an_actionable_auth_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cookies.txt")
            with self.assertRaises(AuthError) as ctx:
                cli.connect({"cookies_file": path})
        self.assertIn("auth export", str(ctx.exception))
        self.assertIn(path, str(ctx.exception))

    def test_connect_with_an_empty_cookies_file_is_an_auth_error_not_a_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cookies.txt")
            open(path, "w").close()
            with self.assertRaises(AuthError):
                cli.connect({"cookies_file": path})

    def test_doctor_without_cookies_exits_2_with_a_message_not_a_traceback(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, MUSE_CONFIG_DIR=tmp)
            res = subprocess.run([sys.executable, "-m", "muse_mcp.cli", "doctor"], cwd=ROOT, env=env,
                                 capture_output=True, text=True, timeout=60)
        self.assertEqual(res.returncode, 2)
        self.assertIn("auth error", res.stderr)
        self.assertNotIn("Traceback", res.stderr)


class BrowserLaunchTests(unittest.TestCase):
    """agent-browser is an npm program. On Windows it is a .cmd shim that only starts by its full path."""

    class Done:
        returncode = 0
        stderr = ""
        stdout = '{"success": true, "data": {"tabs": []}}'

    def test_it_runs_the_full_path_that_which_found_not_the_bare_name(self):
        full = r"C:\Users\AA\AppData\Roaming\npm\agent-browser.CMD"
        with mock.patch.object(cli.shutil, "which", return_value=full), \
                mock.patch("subprocess.run", return_value=self.Done()) as run:
            cli._browser_run(["agent-browser", "tab", "list", "--json"])
        self.assertEqual(run.call_args[0][0], [full, "tab", "list", "--json"])

    def test_it_keeps_the_name_when_which_finds_nothing(self):
        with mock.patch.object(cli.shutil, "which", return_value=None), \
                mock.patch("subprocess.run", return_value=self.Done()) as run:
            cli._browser_run(["agent-browser", "cookies", "get", "--json"])
        self.assertEqual(run.call_args[0][0], ["agent-browser", "cookies", "get", "--json"])

    def test_a_program_that_cannot_start_is_a_runtime_error_not_a_crash(self):
        with mock.patch.object(cli.shutil, "which", return_value=None), \
                mock.patch("subprocess.run", side_effect=FileNotFoundError(2, "The system cannot find the file specified")):
            with self.assertRaises(RuntimeError) as ctx:
                cli._browser_run(["agent-browser", "tab", "list"])
        self.assertIn("could not start agent-browser", str(ctx.exception))

    def test_auth_export_prints_a_clear_failure_when_agent_browser_cannot_start(self):
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(cli, "CONFIG_DIR", tmp), \
                mock.patch.object(cli.shutil, "which", return_value=r"C:\npm\agent-browser.CMD"), \
                mock.patch.object(cli.time, "sleep"), \
                mock.patch("subprocess.run", side_effect=FileNotFoundError(2, "The system cannot find the file specified")), \
                contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as ctx:
                cli.cmd_auth_export(None)
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("cookie export failed", err.getvalue())
        self.assertIn("could not start", err.getvalue())


if __name__ == "__main__":
    unittest.main()
