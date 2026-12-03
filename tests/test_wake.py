"""A sleeping Muse VM refuses connections with a 502. The client wakes it, waits, and says clearly when it is not ready."""
import asyncio
import contextlib
import io
import json
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cli  # noqa: E402
import muse  # noqa: E402
from muse_mcp import accounts, client as client_mod, server  # noqa: E402
from muse_mcp.client import MuseClient, VMNotReady, _exception_error, wake_wait_seconds  # noqa: E402
from test_accounts import AccountsBase, FakeGateway  # noqa: E402

CURL_502 = "Failed to perform, curl: (22) Refused WebSocket upgrade: 502. See https://curl.se/libcurl/c/libcurl-errors.html"


class Clock:
    """A clock that only moves when the client sleeps, so waits cost no real time."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class Sleepy:
    """Gateway factory that refuses `fail` times (like a sleeping VM) and then connects."""

    def __init__(self, fail, error=None, vm_id="vm-1"):
        self.fail = fail
        self.error = error or RuntimeError(CURL_502)
        self.vm_id = vm_id
        self.attempts = 0
        self.gateways = []

    def __call__(self, cookies, vm_id=None):
        self.attempts += 1
        if self.attempts <= self.fail:
            raise self.error
        gw = FakeGateway(self.vm_id)
        self.gateways.append(gw)
        return gw


class WakeRecorder:
    def __init__(self, answer=None, error=None):
        self.calls = []
        self.answer = answer if answer is not None else {"vm_id": "vm-1", "status": 200, "body": {"state": "waking"}}
        self.error = error

    def __call__(self, cookies, vm_id=None, retry_count=0):
        self.calls.append({"vm_id": vm_id, "retry_count": retry_count})
        if self.error:
            raise self.error
        return self.answer


class WakeBase(AccountsBase):
    def setUp(self):
        super().setUp()
        self._wake_env = os.environ.pop("MUSE_WAKE_WAIT_SECONDS", None)
        self.clock = Clock()
        self.acct = self.login("a")
        self.config = {"cookies_file": self.acct.cookies_file, "account": "a"}

    def tearDown(self):
        os.environ.pop("MUSE_WAKE_WAIT_SECONDS", None)
        if self._wake_env is not None:
            os.environ["MUSE_WAKE_WAIT_SECONDS"] = self._wake_env
        super().tearDown()

    def client(self, factory, wake=None, wait=None, notice=None):
        self.wake = wake or WakeRecorder()
        return MuseClient(config_loader=lambda: dict(self.config), gateway_factory=factory, wake_wait=wait,
                          wake_fn=self.wake, sleep_fn=self.clock.sleep, clock=self.clock, notice=notice)


class DetectionTests(unittest.TestCase):
    def test_the_refused_upgrade_seen_live_counts_as_not_ready(self):
        self.assertTrue(muse.vm_not_ready(RuntimeError(CURL_502)))

    def test_502_503_504_count_and_other_statuses_do_not(self):
        for code in (502, 503, 504):
            self.assertTrue(muse.vm_not_ready(RuntimeError(f"Refused WebSocket upgrade: {code}")), code)
        for text in ("Refused WebSocket upgrade: 400", "Refused WebSocket upgrade: 401", "status 500",
                     "no such file C:\\data\\15020\\x", "id a502b", "took 5.02 s", "port 50234"):
            self.assertFalse(muse.vm_not_ready(RuntimeError(text)), text)

    def test_a_gateway_error_with_a_status_counts(self):
        self.assertTrue(muse.vm_not_ready(muse.GatewayError(502, "x")))
        self.assertFalse(muse.vm_not_ready(muse.GatewayError(404, "x")))

    def test_a_bad_login_is_never_taken_for_sleep(self):
        self.assertFalse(muse.vm_not_ready(muse.AuthError("auth/check -> 401 nope (cookies expired? re-export)")))
        self.assertFalse(muse.vm_not_ready(muse.AuthError("could not read Muse cookies: C:\\502\\cookies.txt")))
        self.assertTrue(muse.vm_not_ready(muse.AuthError("hatch/token -> 502 bad gateway")))


class WaitSettingTests(unittest.TestCase):
    def setUp(self):
        self._old = os.environ.pop("MUSE_WAKE_WAIT_SECONDS", None)

    def tearDown(self):
        os.environ.pop("MUSE_WAKE_WAIT_SECONDS", None)
        if self._old is not None:
            os.environ["MUSE_WAKE_WAIT_SECONDS"] = self._old

    def test_default_and_overrides(self):
        self.assertEqual(wake_wait_seconds(), 45.0)
        for raw, expect in (("0", 0.0), ("10", 10.0), ("500", 120.0), ("-5", 0.0), ("abc", 45.0), ("", 45.0),
                            ("nan", 45.0)):
            os.environ["MUSE_WAKE_WAIT_SECONDS"] = raw
            self.assertEqual(wake_wait_seconds(), expect, raw)


class ConnectTests(WakeBase):
    def test_an_awake_vm_connects_at_once_and_no_wake_is_sent(self):
        factory = Sleepy(fail=0)
        gw, info = self.client(factory)._open_gateway("c", self.config)
        self.assertIs(gw, factory.gateways[0])
        self.assertEqual(self.wake.calls, [])
        self.assertEqual(self.clock.sleeps, [])
        self.assertFalse(info["was_asleep"])

    def test_a_sleeping_vm_is_woken_and_the_call_goes_through_when_it_comes_up(self):
        factory = Sleepy(fail=3)
        gw, info = self.client(factory)._open_gateway("c", self.config)
        self.assertEqual(factory.attempts, 4)
        self.assertEqual(len(self.wake.calls), 1)                     # one request, not one per retry
        self.assertTrue(info["was_asleep"])
        self.assertEqual(info["wake_requests"], 1)
        self.assertEqual(self.clock.sleeps, [5.0, 5.0, 5.0])
        self.assertEqual(info["wake_response"]["status"], 200)

    def test_the_wake_request_is_repeated_every_twenty_seconds_with_a_rising_retry_count(self):
        factory = Sleepy(fail=7)
        self.client(factory)._open_gateway("c", self.config)
        self.assertEqual([c["retry_count"] for c in self.wake.calls], [0, 1])

    def test_the_wake_uses_the_pinned_vm_id_when_there_is_one(self):
        self.config["expect_vm_id"] = "pinned-vm"
        self.client(Sleepy(fail=1))._open_gateway("c", self.config)
        self.assertEqual(self.wake.calls[0]["vm_id"], "pinned-vm")

    def test_when_it_never_comes_up_the_call_ends_with_a_clear_not_ready_error(self):
        client = self.client(Sleepy(fail=10 ** 6), wait=20)
        with self.assertRaises(VMNotReady) as ctx:
            client._open_gateway("c", self.config)
        err = ctx.exception
        self.assertTrue(err.wake_requested)
        self.assertAlmostEqual(err.waited, 20, delta=0.5)
        self.assertIn("HTTP 502", str(err))
        self.assertIn("account 'a'", str(err))
        self.assertIn("muse_wake", str(err))
        self.assertEqual(sum(self.clock.sleeps), 20.0)                # never waits past the budget

    def test_the_error_reaches_the_caller_as_data_with_what_muse_answered(self):
        res = self.client(Sleepy(fail=10 ** 6), wait=10).status()
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"]["code"], "VM_NOT_READY")
        self.assertEqual(res["error"]["retry_after_seconds"], 30)
        self.assertTrue(res["error"]["wake_requested"])
        self.assertEqual(res["error"]["wake_response"]["status"], 200)
        self.assertIn("waking", res["error"]["wake_response"]["body"])

    def test_waiting_off_reports_it_at_once_without_waking(self):
        client = self.client(Sleepy(fail=10 ** 6), wait=0)
        res = client.status()
        self.assertEqual(res["error"]["code"], "VM_NOT_READY")
        self.assertFalse(res["error"]["wake_requested"])
        self.assertIn("No wake was requested", res["error"]["message"])
        self.assertEqual(self.wake.calls, [])
        self.assertEqual(self.clock.sleeps, [])

    def test_the_environment_setting_is_used_when_nothing_is_passed(self):
        os.environ["MUSE_WAKE_WAIT_SECONDS"] = "0"
        res = self.client(Sleepy(fail=10 ** 6)).status()
        self.assertFalse(res["error"]["wake_requested"])
        os.environ["MUSE_WAKE_WAIT_SECONDS"] = "10"
        res = self.client(Sleepy(fail=10 ** 6)).status()
        self.assertTrue(res["error"]["wake_requested"])
        self.assertEqual(res["error"]["waited_seconds"], 10.0)

    def test_other_failures_are_not_retried_or_mistaken_for_sleep(self):
        for error in (RuntimeError("Refused WebSocket upgrade: 400"), muse.AuthError("auth/check -> 401 expired"),
                      ValueError("boom")):
            factory = Sleepy(fail=10 ** 6, error=error)
            res = self.client(factory).status()
            self.assertNotEqual(res["error"]["code"], "VM_NOT_READY", repr(error))
            self.assertEqual(factory.attempts, 1, repr(error))
            self.assertEqual(self.wake.calls, [])

    def test_a_failing_wake_request_does_not_stop_the_wait(self):
        factory = Sleepy(fail=2)
        client = self.client(factory, wake=WakeRecorder(error=RuntimeError("wake endpoint down")))
        gw, info = client._open_gateway("c", self.config)
        self.assertIs(gw, factory.gateways[0])
        self.assertIn("wake endpoint down", info["wake_response"]["error"])

    def test_the_wake_answer_is_redacted(self):
        answer = {"vm_id": "vm-1", "status": 200, "body": {"note": "access_token=abc123secret ok"}}
        client = self.client(Sleepy(fail=10 ** 6), wake=WakeRecorder(answer=answer), wait=5)
        res = client.status()
        self.assertNotIn("abc123secret", json.dumps(res))

    def test_a_working_call_keeps_its_result_and_the_pin_check_still_runs(self):
        self.config["expect_vm_id"] = "someone-else"
        res = self.client(Sleepy(fail=2, vm_id="vm-1")).status()
        self.assertEqual(res["error"]["code"], "ACCOUNT_MISMATCH")
        self.config["expect_vm_id"] = "vm-1"
        res = self.client(Sleepy(fail=2, vm_id="vm-1")).status()
        self.assertTrue(res["ok"])
        self.assertEqual(res["vm_id"], "vm-1")

    def test_every_gateway_that_was_opened_is_closed(self):
        factory = Sleepy(fail=2)
        self.client(factory).status()
        self.assertTrue(all(g.closed >= 1 for g in factory.gateways))

    def test_background_jobs_get_the_same_wait_because_they_use_the_same_door(self):
        factory = Sleepy(fail=2)
        client = self.client(factory)
        with client._gateway(self.config) as gw:
            self.assertIs(gw, factory.gateways[0])
        self.assertEqual(len(self.wake.calls), 1)


class NoticeTests(WakeBase):
    def test_a_wait_is_announced_once_and_its_end_too(self):
        told = []
        self.client(Sleepy(fail=3), notice=told.append)._open_gateway("c", self.config)
        self.assertEqual(len(told), 2)
        self.assertIn("asleep or warming up", told[0])
        self.assertIn("up to 45 s", told[0])
        self.assertIn("is up", told[1])

    def test_an_awake_vm_says_nothing(self):
        told = []
        self.client(Sleepy(fail=0), notice=told.append)._open_gateway("c", self.config)
        self.assertEqual(told, [])

    def test_the_tools_do_not_print_anything_by_default(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.client(Sleepy(fail=2)).status()
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))


class WakeToolTests(WakeBase):
    def test_wake_reports_connected_and_whether_it_had_been_asleep(self):
        res = self.client(Sleepy(fail=2)).wake(30)
        self.assertEqual((res["ok"], res["state"]), (True, "connected"))
        self.assertTrue(res["was_asleep"])
        self.assertEqual(res["vm_id"], "vm-1")
        res = self.client(Sleepy(fail=0)).wake(30)
        self.assertFalse(res["was_asleep"])
        self.assertEqual(res["wake_requests"], 0)

    def test_wake_that_times_out_is_the_not_ready_error(self):
        res = self.client(Sleepy(fail=10 ** 6)).wake(12)
        self.assertEqual(res["error"]["code"], "VM_NOT_READY")
        self.assertTrue(res["error"]["wake_requested"])

    def test_wake_always_waits_at_least_a_moment_so_a_request_really_goes_out(self):
        res = self.client(Sleepy(fail=10 ** 6), wait=0).wake(0)
        self.assertTrue(res["error"]["wake_requested"])
        self.assertEqual(len(self.wake.calls), 1)

    def test_wake_wait_is_capped_and_checked(self):
        client = self.client(Sleepy(fail=10 ** 6))
        client.wake(10 ** 6)
        self.assertLessEqual(sum(self.clock.sleeps), 120.0)
        self.assertEqual(client.wake("soon")["error"]["code"], "INVALID_ARGUMENT")

    def test_wake_checks_the_pin_too(self):
        self.config["expect_vm_id"] = "another"
        self.assertEqual(self.client(Sleepy(fail=0)).wake(5)["error"]["code"], "ACCOUNT_MISMATCH")

    def test_a_missing_login_is_reported_as_one(self):
        os.remove(self.acct.cookies_file)
        self.assertEqual(self.client(Sleepy(fail=0)).wake(5)["error"]["code"], "AUTH_REQUIRED")

    def test_the_tool_is_registered_and_takes_an_account(self):
        tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
        props = tools["muse_wake"].inputSchema["properties"]
        self.assertIn("account", props)
        self.assertIn("wait_seconds", props)
        self.assertEqual(tools["muse_wake"].inputSchema.get("required", []), [])

    def test_the_tool_runs_as_the_chosen_account(self):
        seen = {}

        def fake_wake(self_, wait_seconds=45):
            seen["account"] = accounts.current().name
            seen["wait"] = wait_seconds
            return {"ok": True, "state": "connected"}

        with mock.patch.object(MuseClient, "wake", fake_wake):
            result = asyncio.run(server.mcp.call_tool("muse_wake", {"account": "b", "wait_seconds": 7}))
        content = result[0] if isinstance(result, tuple) else result
        data = json.loads(content[0].text)
        self.assertEqual(seen, {"account": "b", "wait": 7})
        self.assertEqual(data["account"], "b")


class ProbeTests(WakeBase):
    def test_a_check_reports_a_sleeping_account_as_asleep_and_does_not_wake_it(self):
        calls = []
        asleep = Sleepy(fail=10 ** 6)

        class Probing(MuseClient):
            def __init__(self, **kw):
                super().__init__(gateway_factory=asleep, wake_fn=lambda *a, **k: calls.append(1) or {},
                                 sleep_fn=self.sleep_fn, clock=self.clock_fn, **kw)

            sleep_fn = staticmethod(lambda s: None)
            clock_fn = staticmethod(lambda: 0.0)

        self.login("b")
        with mock.patch("muse_mcp.client.MuseClient", Probing):
            info = accounts.describe(check=True)
        rows = {r["name"]: r for r in info["accounts"]}
        self.assertFalse(rows["a"]["reachable"])
        self.assertTrue(rows["a"]["asleep"])
        self.assertIn("muse_wake", rows["a"]["hint"])
        self.assertEqual(rows["a"]["error"]["code"], "VM_NOT_READY")
        self.assertEqual(calls, [])
        self.assertEqual(info["reachable"], 0)

    def test_the_accounts_command_prints_asleep_and_the_command_that_wakes_it(self):
        from muse_mcp import accounts_cli
        line = accounts_cli._line({"name": "a", "has_login": True, "reachable": False, "asleep": True,
                                   "error": {"code": "VM_NOT_READY", "message": "x"}})
        self.assertIn("ASLEEP", line)
        self.assertIn("muse-mcp wake --account a", line)
        self.assertNotIn("NOT OK", line)


class CommandLineTests(WakeBase):
    def run_wake(self, argv, result):
        stdout = io.StringIO()
        with mock.patch.object(MuseClient, "wake", lambda self_, wait_seconds=45: dict(result, waited=wait_seconds)), \
                mock.patch.object(sys, "argv", ["muse-mcp"] + argv), contextlib.redirect_stdout(stdout):
            code = 0
            try:
                cli.main()
            except SystemExit as exc:
                code = exc.code or 0
        return code, stdout.getvalue()

    def test_wake_prints_the_result_and_succeeds_when_connected(self):
        code, text = self.run_wake(["wake", "--wait", "9"], {"ok": True, "state": "connected"})
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(text)["waited"], 9.0)

    def test_wake_through_the_dispatcher_runs_as_the_named_account(self):
        from muse_mcp import cli as dispatch
        seen = {}

        def fake(self_, wait_seconds=45):
            seen["account"] = accounts.current().name
            seen["wait"] = wait_seconds
            return {"ok": True, "state": "connected"}

        with mock.patch.object(MuseClient, "wake", fake), contextlib.redirect_stdout(io.StringIO()):
            dispatch.main(["wake", "--account", "b", "--wait", "5"])
        self.assertEqual(seen, {"account": "b", "wait": 5.0})

    def test_wake_with_several_accounts_must_name_one(self):
        from muse_mcp import cli as dispatch
        seen = []
        err = io.StringIO()
        with mock.patch.object(MuseClient, "wake", lambda *a, **k: seen.append(1) or {"ok": True}), \
                contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as ctx:
                dispatch.main(["wake"])
        self.assertEqual(ctx.exception.code, 2)
        self.assertEqual(seen, [])
        self.assertIn("--account NAME", err.getvalue())

    def test_wake_fails_with_a_nonzero_code_when_still_not_ready(self):
        code, text = self.run_wake(["wake"], {"ok": False, "error": {"code": "VM_NOT_READY"}})
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(text)["waited"], 60.0)


class LegacyCommandTests(WakeBase):
    """The old command-line commands (doctor, status, send ...) open their connection through the same wake logic."""

    def setUp(self):
        super().setUp()
        self.cfg = {"cookies_file": self.acct.cookies_file}
        self.err = io.StringIO()
        self.recorder = WakeRecorder()

    def patched(self, factory):
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(cli, "Gateway", factory))
        stack.enter_context(mock.patch("muse_mcp.client.wake_vm", self.recorder))
        stack.enter_context(mock.patch("muse_mcp.client.time.sleep"))
        stack.enter_context(mock.patch.object(cli, "load_config", lambda: dict(self.cfg)))
        stack.enter_context(contextlib.redirect_stderr(self.err))
        return stack

    def run_main(self, argv, factory):
        out = io.StringIO()
        code = 0
        with self.patched(factory), mock.patch.object(sys, "argv", ["muse-mcp"] + argv), contextlib.redirect_stdout(out):
            try:
                cli.main()
            except SystemExit as exc:
                code = exc.code or 0
        return code, out.getvalue(), self.err.getvalue()

    def test_connect_wakes_a_sleeping_vm_and_says_so_on_stderr(self):
        factory = Sleepy(fail=2)
        with self.patched(factory):
            gw = cli.connect(self.cfg)
        self.assertIs(gw, factory.gateways[0])
        self.assertEqual(len(self.recorder.calls), 1)
        self.assertIn("asleep or warming up", self.err.getvalue())

    def test_connect_without_waiting_raises_not_ready(self):
        from muse_mcp.client import VMNotReady
        os.environ["MUSE_WAKE_WAIT_SECONDS"] = "0"
        with self.patched(Sleepy(fail=10 ** 6)), self.assertRaises(VMNotReady):
            cli.connect(self.cfg)
        self.assertEqual(self.recorder.calls, [])

    def test_connect_refuses_a_login_that_is_a_different_account_than_the_pinned_one(self):
        self.cfg["expect_vm_id"] = "pinned-elsewhere"
        factory = Sleepy(fail=0, vm_id="vm-1")
        with self.patched(factory), self.assertRaises(accounts.AccountMismatch):
            cli.connect(self.cfg)
        self.assertTrue(all(g.closed >= 1 for g in factory.gateways))

    def test_status_on_a_sleeping_vm_wakes_it_and_prints_the_answer(self):
        code, out, err = self.run_main(["status"], Sleepy(fail=2))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["vm_id"], "vm-1")
        self.assertIn("is up", err)

    def test_status_still_asleep_ends_with_a_clear_line_and_no_traceback(self):
        os.environ["MUSE_WAKE_WAIT_SECONDS"] = "0"
        code, out, err = self.run_main(["status"], Sleepy(fail=10 ** 6))
        self.assertEqual(code, 5)
        self.assertEqual(out, "")
        self.assertIn("not ready:", err)
        self.assertIn("muse_wake", err)
        self.assertNotIn("Traceback", err)

    def test_a_pinned_mismatch_is_one_clear_line(self):
        self.cfg["expect_vm_id"] = "pinned-elsewhere"
        code, _out, err = self.run_main(["status"], Sleepy(fail=0, vm_id="vm-1"))
        self.assertEqual(code, 2)
        self.assertIn("account mismatch:", err)
        self.assertNotIn("Traceback", err)

    def test_any_other_connection_problem_is_one_line_too_and_debug_shows_the_trace(self):
        factory = Sleepy(fail=10 ** 6, error=RuntimeError("Could not resolve host: muse.ai access_token=abc123secret"))
        code, _out, err = self.run_main(["status"], factory)
        self.assertEqual(code, 1)
        self.assertIn("error: RuntimeError: Could not resolve host", err)
        self.assertNotIn("abc123secret", err)
        self.assertNotIn("Traceback", err)
        os.environ["MUSE_DEBUG"] = "1"
        try:
            with self.assertRaises(RuntimeError):
                self.run_main(["status"], Sleepy(fail=10 ** 6, error=RuntimeError("boom")))
        finally:
            os.environ.pop("MUSE_DEBUG", None)

    def test_a_missing_login_keeps_its_own_message(self):
        os.remove(self.acct.cookies_file)
        code, _out, err = self.run_main(["status"], Sleepy(fail=0))
        self.assertEqual(code, 2)
        self.assertIn("auth error:", err)


class ErrorShapeTests(unittest.TestCase):
    def test_the_error_without_wake_details_still_has_a_shape(self):
        res = _exception_error(VMNotReady("slow"))
        self.assertEqual(res["error"]["code"], "VM_NOT_READY")
        self.assertNotIn("wake_response", res["error"])
        self.assertFalse(res["error"]["wake_requested"])


if __name__ == "__main__":
    unittest.main()
