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
            env = dict(os.environ, MUSE_CONFIG_DIR=tmp, MUSE_ACCOUNTS_FILE=os.path.join(tmp, "no-accounts.json"))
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

    def test_it_reads_the_output_as_utf_8_and_never_with_the_windows_code_page(self):
        with mock.patch.object(cli.shutil, "which", return_value=None), \
                mock.patch("subprocess.run", return_value=self.Done()) as run:
            cli._browser_run(["agent-browser", "tab", "list", "--json"])
        self.assertEqual(run.call_args[1].get("encoding"), "utf-8")
        self.assertEqual(run.call_args[1].get("errors"), "replace")

    def test_a_real_program_printing_non_ascii_json_is_read_correctly(self):
        code = ("import sys, json; sys.stdout.buffer.write(json.dumps({'success': True, 'data': {'title': "
                "'\u029d \u2714 \U0001F600 \u2014 caf\u00e9'}}, ensure_ascii=False).encode('utf-8'))")
        data = cli._browser_run([sys.executable, "-c", code])
        self.assertEqual(data["title"], "\u029d \u2714 \U0001F600 \u2014 caf\u00e9")

    def test_a_stray_invalid_byte_in_the_output_is_replaced_not_fatal(self):
        payload = b'{"success": true, "data": {"t": "a\x9db"}}'            # 0x9d alone is not valid UTF-8
        data = cli._browser_run([sys.executable, "-c", f"import sys; sys.stdout.buffer.write({payload!r})"])
        self.assertEqual(data["t"], "a\ufffdb")

    def test_empty_output_is_a_runtime_error_not_a_type_error(self):
        class Empty:
            returncode = 0
            stdout = None
            stderr = ""
        with mock.patch.object(cli.shutil, "which", return_value=None), \
                mock.patch("subprocess.run", return_value=Empty()):
            with self.assertRaises(RuntimeError) as ctx:
                cli._browser_run(["agent-browser", "tab", "list"])
        self.assertIn("empty output", str(ctx.exception))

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
