"""Tests for several Muse accounts behind one server."""
import asyncio
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cli  # noqa: E402
from muse_mcp import accounts, accounts_cli, config, server, shots  # noqa: E402
from muse_mcp import cli as dispatch  # noqa: E402
from muse_mcp import download as dl  # noqa: E402
from muse_mcp.client import MuseClient  # noqa: E402
from test_shots import PROMPTS  # noqa: E402

_ENV = ("MUSE_ACCOUNTS_FILE", "MUSE_DOWNLOAD_DIR", "MUSE_PROJECTS_ROOT", "MUSE_VM_ID", "MUSE_NODE_ID",
        "MUSE_MAX_JOBS", "MUSE_CONFIG_DIR")


@contextlib.contextmanager
def as_account(name):
    """Run a block as one account, the way accounts.call does for a tool call."""
    token = accounts._CURRENT.set(accounts.select(name))
    try:
        yield
    finally:
        accounts._CURRENT.reset(token)


class FakeGateway:
    def __init__(self, vm_id="vm-1"):
        self.vm_id = vm_id
        self.closed = 0
        self.calls = []

    def call_json(self, method, **kw):
        self.calls.append(method)
        return {"sessions.list": {"sessions": [{"session_id": "s1"}, {"session_id": "s2"}]},
                "chat.unread_count": {"count": 3}, "identity": {"name": "Muse"},
                "vm.health": {"all_healthy": "HEALTHY"}}[method]

    def close(self):
        self.closed += 1


class AccountsBase(unittest.TestCase):
    def setUp(self):
        self._env = {k: os.environ.get(k) for k in _ENV}
        for k in _ENV:
            os.environ.pop(k, None)
        self.tmp = tempfile.mkdtemp()
        self.registry = os.path.join(self.tmp, "accounts.json")
        os.environ["MUSE_ACCOUNTS_FILE"] = self.registry
        self.write_registry()

    def tearDown(self):
        accounts.activate(None)
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def path(self, *parts):
        return os.path.join(self.tmp, *parts)

    def write_registry(self, entries=None, **top):
        if entries is None:
            entries = {
                "a": {"config_dir": self.path("login-a"), "download_dir": self.path("dl-a"),
                      "projects_root": self.path("projects")},
                "b": {"config_dir": self.path("login-b"), "download_dir": self.path("dl-b"),
                      "projects_root": self.path("projects")},
            }
        os.makedirs(self.path("projects"), exist_ok=True)
        with open(self.registry, "w", encoding="utf-8") as fh:
            json.dump(dict({"accounts": entries}, **top), fh)

    def login(self, name):
        acct = accounts.select(name)
        os.makedirs(acct.config_dir, exist_ok=True)
        with open(acct.cookies_file, "w", encoding="utf-8") as fh:
            fh.write("hatch_sess=" + name + "\n")
        return acct


class RegistryTests(AccountsBase):
    def test_without_an_accounts_file_nothing_changes(self):
        os.remove(self.registry)
        self.assertFalse(accounts.load_registry().configured)
        self.assertIsNone(accounts.select(None))
        self.assertIsNone(accounts.select("default"))
        with self.assertRaises(accounts.AccountError) as ctx:
            accounts.select("a")
        self.assertEqual(ctx.exception.code, "UNKNOWN_ACCOUNT")

    def test_an_empty_accounts_list_is_the_same_as_no_file(self):
        self.write_registry({})
        self.assertFalse(accounts.load_registry().configured)

    def test_folders_default_to_one_per_account(self):
        os.environ["MUSE_DOWNLOAD_DIR"] = self.path("base")
        self.write_registry({"x": {}, "y": {}})
        x, y = accounts.select("x"), accounts.select("y")
        self.assertEqual(x.download_dir, self.path("base", "x"))
        self.assertEqual(y.download_dir, self.path("base", "y"))
        self.assertEqual(x.config_dir, self.path("accounts", "x"))
        self.assertEqual(x.projects_root, x.download_dir)
        self.assertFalse(x.projects_root_explicit)

    def test_a_shared_projects_root_from_the_environment_is_allowed(self):
        os.environ["MUSE_PROJECTS_ROOT"] = self.path("shared")
        self.write_registry({"x": {}, "y": {}})
        self.assertEqual(accounts.select("x").projects_root, self.path("shared"))
        self.assertTrue(accounts.select("y").projects_root_explicit)

    def test_several_accounts_need_a_name(self):
        with self.assertRaises(accounts.AccountError) as ctx:
            accounts.select(None)
        self.assertEqual(ctx.exception.code, "ACCOUNT_REQUIRED")
        self.assertEqual(ctx.exception.accounts, ["a", "b"])
        self.assertIn("a, b", ctx.exception.message)
        self.assertIsNone(accounts.select(None, required=False))

    def test_a_single_account_or_a_default_needs_no_name(self):
        self.write_registry({"only": {"config_dir": self.path("o")}})
        self.assertEqual(accounts.select(None).name, "only")
        self.write_registry(default="b")
        self.assertEqual(accounts.select(None).name, "b")

    def test_names_are_matched_without_case_or_spaces(self):
        self.assertEqual(accounts.select("  A ").name, "a")
        with self.assertRaises(accounts.AccountError) as ctx:
            accounts.select("c")
        self.assertEqual(ctx.exception.code, "UNKNOWN_ACCOUNT")
        self.assertEqual(ctx.exception.accounts, ["a", "b"])

    def test_bad_files_are_refused_with_a_reason(self):
        a, b = self.path("la"), self.path("lb")
        cases = {
            "same login folder": {"x": {"config_dir": a}, "y": {"config_dir": a}},
            "same download folder": {"x": {"download_dir": a}, "y": {"download_dir": a}},
            "bad name": {"x y": {}},
            "name twice": {"X": {"config_dir": a}, "x": {"config_dir": b}},
            "not an object": {"x": 5},
            "folder not text": {"x": {"config_dir": 5}},
        }
        for label, entries in cases.items():
            self.write_registry(entries)
            with self.assertRaises(accounts.AccountError, msg=label) as ctx:
                accounts.load_registry()
            self.assertEqual(ctx.exception.code, "BAD_ACCOUNTS", label)
        self.write_registry(default="nobody")
        with self.assertRaises(accounts.AccountError):
            accounts.load_registry()
        self.write_registry(legacy_account="nobody")
        with self.assertRaises(accounts.AccountError):
            accounts.load_registry()
        with open(self.registry, "w") as fh:
            fh.write("{not json")
        with self.assertRaises(accounts.AccountError):
            accounts.load_registry()


class LoginTests(AccountsBase):
    def test_each_account_has_its_own_login_folder_and_device_id(self):
        a, b = accounts.select("a"), accounts.select("b")
        ca, cb = config.load_config(a), config.load_config(b)
        self.assertEqual(ca["cookies_file"], os.path.join(a.config_dir, "cookies.txt"))
        self.assertEqual(cb["cookies_file"], os.path.join(b.config_dir, "cookies.txt"))
        self.assertNotEqual(ca["node_id"], cb["node_id"])
        self.assertEqual(config.load_config(a)["node_id"], ca["node_id"])          # kept between calls
        self.assertEqual((ca["account"], cb["account"]), ("a", "b"))

    def test_the_running_call_decides_the_login(self):
        with as_account("b"):
            self.assertEqual(config.load_config()["account"], "b")
        with as_account("a"):
            self.assertEqual(config.load_config()["account"], "a")

    def test_a_config_file_cannot_point_one_account_at_anothers_login(self):
        a, b = accounts.select("a"), accounts.select("b")
        os.makedirs(a.config_dir)
        with open(os.path.join(a.config_dir, "config.json"), "w") as fh:
            json.dump({"cookies_file": os.path.join(b.config_dir, "cookies.txt"), "node_id": "n"}, fh)
        self.assertEqual(config.load_config(a)["cookies_file"], os.path.join(a.config_dir, "cookies.txt"))

    def test_shared_environment_ids_are_ignored_with_accounts(self):
        os.environ["MUSE_VM_ID"] = "vm-shared"
        os.environ["MUSE_NODE_ID"] = "node-shared"
        cfg = config.load_config(accounts.select("a"))
        self.assertNotIn("vm_id", cfg)
        self.assertNotEqual(cfg["node_id"], "node-shared")

    def test_single_account_mode_still_honours_the_environment(self):
        os.remove(self.registry)
        os.environ["MUSE_VM_ID"] = "vm-x"
        os.environ["MUSE_NODE_ID"] = "node-x"
        old = (config.CONFIG_DIR, config.CONFIG_FILE, config.COOKIES_FILE)
        config.CONFIG_DIR = self.path("legacy")
        config.CONFIG_FILE = self.path("legacy", "config.json")
        config.COOKIES_FILE = self.path("legacy", "cookies.txt")
        try:
            cfg = config.load_config()
        finally:
            config.CONFIG_DIR, config.CONFIG_FILE, config.COOKIES_FILE = old
        self.assertEqual((cfg["vm_id"], cfg["node_id"]), ("vm-x", "node-x"))
        self.assertEqual(cfg["cookies_file"], self.path("legacy", "cookies.txt"))

    def test_derived_settings_are_not_written_into_the_account_folder(self):
        write = accounts.select("a")
        self.write_registry({"a": {"config_dir": write.config_dir, "download_dir": write.download_dir,
                                   "expect_vm_id": "vm-a"}})
        cfg = config.load_config(accounts.select("a"))
        self.assertEqual(cfg["expect_vm_id"], "vm-a")
        with open(os.path.join(write.config_dir, "config.json")) as fh:
            saved = json.load(fh)
        self.assertEqual(list(saved), ["node_id"])


class CallTests(AccountsBase):
    def test_the_account_is_current_only_inside_the_call(self):
        seen = []
        result = asyncio.run(accounts.call("b", lambda: seen.append(accounts.current().name) or {"ok": True}))
        self.assertEqual(seen, ["b"])
        self.assertEqual(result, {"ok": True, "account": "b"})
        self.assertIsNone(accounts.current())

    def test_list_results_keep_their_shape(self):
        self.assertEqual(asyncio.run(accounts.call("a", lambda: [1, 2])), [1, 2])

    def test_a_missing_or_wrong_account_comes_back_as_data(self):
        res = asyncio.run(accounts.call(None, lambda: self.fail("must not run")))
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"]["code"], "ACCOUNT_REQUIRED")
        self.assertEqual(res["error"]["accounts"], ["a", "b"])
        res = asyncio.run(accounts.call("zzz", lambda: self.fail("must not run")))
        self.assertEqual(res["error"]["code"], "UNKNOWN_ACCOUNT")

    def test_a_broken_accounts_file_comes_back_as_data(self):
        with open(self.registry, "w") as fh:
            fh.write("nope")
        res = asyncio.run(accounts.call("a", lambda: self.fail("must not run")))
        self.assertEqual(res["error"]["code"], "BAD_ACCOUNTS")

    def test_two_calls_at_once_each_keep_their_own_account(self):
        barrier = threading.Barrier(2, timeout=10)

        def work():
            first = accounts.current().name
            barrier.wait()                       # both are inside their call at the same moment
            return {"first": first, "later": accounts.current().name}

        async def both():
            return await asyncio.gather(accounts.call("a", work), accounts.call("b", work))

        ra, rb = asyncio.run(both())
        self.assertEqual((ra["first"], ra["later"], ra["account"]), ("a", "a", "a"))
        self.assertEqual((rb["first"], rb["later"], rb["account"]), ("b", "b", "b"))

    def test_without_an_accounts_file_calls_run_as_before(self):
        os.remove(self.registry)
        res = asyncio.run(accounts.call(None, lambda: {"ok": True, "who": accounts.current()}))
        self.assertEqual(res, {"ok": True, "who": None})


class FolderIsolationTests(AccountsBase):
    def test_every_folder_is_the_accounts_own(self):
        with as_account("a"):
            da, ra, la, ma = dl.download_dir(), dl.projects_root(), dl.usage_log_file(), dl._manifest_file()
        with as_account("b"):
            db, lb, mb = dl.download_dir(), dl.usage_log_file(), dl._manifest_file()
        self.assertEqual(da, self.path("dl-a"))
        self.assertEqual(db, self.path("dl-b"))
        self.assertEqual(ra, self.path("projects"))
        self.assertNotEqual(la, lb)
        self.assertNotEqual(ma, mb)

    def test_a_download_record_is_not_shared(self):
        saved = self.path("dl-a", "clip.mp4")
        os.makedirs(os.path.dirname(saved))
        with open(saved, "wb") as fh:
            fh.write(b"x" * 10)
        with as_account("a"):
            dl._manifest_put("workspace/clip.mp4", saved, 10)
            self.assertIsNotNone(dl._manifest_get("workspace/clip.mp4", 10))
        with as_account("b"):
            self.assertIsNone(dl._manifest_get("workspace/clip.mp4", 10))        # B must download its own

    def test_a_dest_cannot_reach_into_another_accounts_folders(self):
        self.write_registry({"a": {"config_dir": self.path("la"), "download_dir": self.path("dl-a"),
                                   "projects_root": self.path("root-a")},
                             "b": {"config_dir": self.path("lb"), "download_dir": self.path("dl-b"),
                                   "projects_root": self.path("root-b")}})
        os.makedirs(self.path("root-a"))
        os.makedirs(self.path("root-b"))
        with as_account("a"):
            self.assertEqual(dl.resolve_dest("clips"), self.path("root-a", "clips"))
            with self.assertRaises(Exception):
                dl.resolve_dest(self.path("root-b", "clips"))

    def test_a_missing_projects_root_is_reported_for_the_account(self):
        self.write_registry({"a": {"config_dir": self.path("la"), "download_dir": self.path("dl-a"),
                                   "projects_root": self.path("nowhere")}})
        with as_account("a"):
            with self.assertRaises(Exception) as ctx:
                dl.resolve_dest("clips")
        self.assertIn("does not exist", str(ctx.exception))

    def test_usage_logs_are_separate(self):
        with as_account("a"):
            dl._log_job({"job_id": "j1", "kind": "generate", "state": "done", "files": [], "_started": 0.0,
                         "_ended": 1.0})
        self.assertTrue(os.path.isfile(self.path("dl-a", "muse_usage_log.jsonl")))
        self.assertFalse(os.path.exists(self.path("dl-b", "muse_usage_log.jsonl")))


class JobTests(AccountsBase):
    def test_a_background_job_keeps_the_account_it_was_started_for(self):
        seen = {}
        done = threading.Event()

        def target(job):
            seen["download_dir"] = dl.download_dir()
            seen["account"] = accounts.current().name
            done.set()

        with as_account("b"):
            job = dl._new_job("download")
            dl._spawn(job, target)
        self.assertTrue(done.wait(10))
        self.assertEqual(seen, {"download_dir": self.path("dl-b"), "account": "b"})
        self.assertEqual(job["account"], "b")
        self.assertIsNone(accounts.current())

    def test_jobs_in_single_account_mode_carry_no_account(self):
        os.remove(self.registry)
        self.assertNotIn("account", dl._new_job("download"))

    def test_the_job_limit_counts_each_account_on_its_own(self):
        os.environ["MUSE_MAX_JOBS"] = "1"
        dl._ACTIVE_SCOPES.clear()
        dl._SCOPE_ACCOUNT.clear()
        try:
            with as_account("a"):
                self.assertIsNone(dl._claim_slot("chat-1", "j1"))
                self.assertEqual(dl._claim_slot("chat-2", "j2")["reason"], "cap")
            with as_account("b"):
                self.assertIsNone(dl._claim_slot("chat-3", "j3"))                  # B has its own slot
                self.assertEqual(dl._claim_slot("chat-4", "j4")["reason"], "cap")
            with as_account("a"):
                dl._release_scope("chat-1", "j1")
                self.assertIsNone(dl._claim_slot("chat-2", "j2"))
        finally:
            dl._ACTIVE_SCOPES.clear()
            dl._SCOPE_ACCOUNT.clear()

    def test_job_status_is_filtered_and_guarded_by_account(self):
        with as_account("a"):
            ja = dl._new_job("download")
        with as_account("b"):
            jb = dl._new_job("download")
        try:
            with as_account("a"):
                rows = dl.tool_status(None, 0)["jobs"]
                self.assertEqual([r["job_id"] for r in rows if r["job_id"] in (ja["job_id"], jb["job_id"])],
                                 [ja["job_id"]])
                self.assertEqual(dl.tool_status(jb["job_id"], 0)["error"]["code"], "ACCOUNT_MISMATCH")
            everyone = {r["job_id"]: r.get("account") for r in dl.tool_status(None, 0)["jobs"]}
            self.assertEqual((everyone[ja["job_id"]], everyone[jb["job_id"]]), ("a", "b"))
        finally:
            for job in (ja, jb):
                dl._finish(job, "done")


class ProjectBindingTests(AccountsBase):
    def make_project(self, name="demo"):
        folder = self.path("projects", name)
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "PROMPTS.md"), "w", encoding="utf-8") as fh:
            fh.write(PROMPTS)
        return folder

    def import_as(self, account, replace=False):
        with as_account(account):
            return shots.tool_project_import("demo", "PROMPTS.md", None, None, replace)

    def manifest(self):
        with open(self.path("projects", "demo", "shots.json"), encoding="utf-8") as fh:
            return json.load(fh)

    def test_a_project_belongs_to_the_account_that_imported_it(self):
        self.make_project()
        self.assertTrue(self.import_as("a")["ok"])
        self.assertEqual(self.manifest()["account"], "a")
        with as_account("a"):
            self.assertTrue(shots.tool_shots_status("demo")["ok"])
        with as_account("b"):
            res = shots.tool_shots_status("demo")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"]["code"], "ACCOUNT_MISMATCH")
        self.assertIn("account='a'", res["error"]["message"])

    def test_another_account_cannot_review_approve_or_replace_it(self):
        self.make_project()
        self.import_as("a")
        with as_account("b"):
            for res in (shots.tool_shot_review("demo", "keyframe", "K1", 1, "PASS", None, None, None, True),
                        shots.tool_stage_approve("demo", "keyframes", "ok", True)):
                self.assertEqual(res["error"]["code"], "ACCOUNT_MISMATCH")
        res = self.import_as("b", replace=True)
        self.assertEqual(res["error"]["code"], "ACCOUNT_MISMATCH")
        self.assertEqual(self.manifest()["account"], "a")

    def test_a_project_made_before_accounts_with_takes_needs_to_be_claimed(self):
        self.make_project()
        os.remove(self.registry)                                  # single-account mode, the old way
        with mock.patch.dict(os.environ, {"MUSE_PROJECTS_ROOT": self.path("projects")}):
            self.assertTrue(shots.tool_project_import("demo", "PROMPTS.md", None, None, False)["ok"])
        data = self.manifest()
        self.assertNotIn("account", data)
        data["keyframes"]["K1"]["takes"].append({"take": 1, "state": "done", "session_id": "s1"})
        with open(self.path("projects", "demo", "shots.json"), "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        self.write_registry()
        with as_account("a"):
            self.assertEqual(shots.tool_shots_status("demo")["error"]["code"], "ACCOUNT_UNBOUND")
        self.write_registry(legacy_account="a")
        with as_account("b"):
            self.assertEqual(shots.tool_shots_status("demo")["error"]["code"], "ACCOUNT_MISMATCH")
        with as_account("a"):
            self.assertTrue(shots.tool_shots_status("demo")["ok"])
            res = shots.tool_stage_approve("demo", "keyframes", "x", False)
        self.assertEqual((res["ok"], res["approved"]), (True, False))
        self.assertEqual(self.manifest()["account"], "a")             # claimed, and saved with the next write

    def test_an_old_project_with_no_takes_is_taken_by_whoever_uses_it_first(self):
        self.make_project()
        os.remove(self.registry)
        with mock.patch.dict(os.environ, {"MUSE_PROJECTS_ROOT": self.path("projects")}):
            shots.tool_project_import("demo", "PROMPTS.md", None, None, False)
        self.write_registry()
        with as_account("b"):
            shots.tool_stage_approve("demo", "keyframes", "x", False)
        self.assertEqual(self.manifest()["account"], "b")
        with as_account("a"):
            self.assertEqual(shots.tool_shots_status("demo")["error"]["code"], "ACCOUNT_MISMATCH")

    def test_single_account_mode_never_checks(self):
        self.make_project()
        os.remove(self.registry)
        with mock.patch.dict(os.environ, {"MUSE_PROJECTS_ROOT": self.path("projects")}):
            self.assertTrue(shots.tool_project_import("demo", "PROMPTS.md", None, None, False)["ok"])
            self.assertTrue(shots.tool_shots_status("demo")["ok"])
        self.assertNotIn("account", self.manifest())


class LoginGuardTests(AccountsBase):
    def client(self, vm):
        self.gateway = FakeGateway(vm)
        return MuseClient(gateway_factory=lambda cookies, vm_id=None: self.gateway)

    def test_a_login_that_is_a_different_account_is_refused_before_anything_is_sent(self):
        self.login("a")
        self.write_registry({"a": {"config_dir": self.path("login-a"), "download_dir": self.path("dl-a"),
                                   "expect_vm_id": "vm-a"}})
        with as_account("a"):
            res = self.client("vm-other").status()
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"]["code"], "ACCOUNT_MISMATCH")
        self.assertIn("vm-other", res["error"]["message"])
        self.assertIn("auth export --account a", res["error"]["message"])
        self.assertEqual(self.gateway.calls, [])
        self.assertEqual(self.gateway.closed, 1)

    def test_the_matching_login_works(self):
        self.login("a")
        self.write_registry({"a": {"config_dir": self.path("login-a"), "download_dir": self.path("dl-a"),
                                   "expect_vm_id": "vm-a"}})
        with as_account("a"):
            res = self.client("vm-a").status()
        self.assertTrue(res["ok"])
        self.assertEqual((res["vm_id"], res["session_count"]), ("vm-a", 2))

    def test_an_unpinned_account_accepts_any_login(self):
        self.login("b")
        with as_account("b"):
            self.assertTrue(self.client("vm-whatever").status()["ok"])

    def test_a_missing_login_is_an_auth_error_for_that_account(self):
        with as_account("b"):
            res = self.client("vm-b").status()
        self.assertEqual(res["error"]["code"], "AUTH_REQUIRED")
        self.assertIn("auth export --account b", res["error"]["message"])

    def test_the_command_line_tells_you_which_account_to_log_in_again(self):
        with as_account("b"):
            with self.assertRaises(cli.AuthError) as ctx:
                cli.connect(config.load_config())
        self.assertIn("auth export --account b", str(ctx.exception))

    def test_single_account_wording_is_unchanged(self):
        os.remove(self.registry)
        from muse_mcp import client as client_module
        message = client_module._auth_error()["error"]["message"]
        self.assertEqual(message, "Muse authentication has expired or is missing. "
                         "Run `muse-mcp auth export` while logged into muse.ai in Chrome.")


class ToolTests(AccountsBase):
    def test_every_tool_takes_an_account_except_the_listing(self):
        tools = asyncio.run(server.mcp.list_tools())
        names = sorted(t.name for t in tools)
        self.assertEqual(len(names), 20)
        self.assertIn("muse_accounts", names)
        for tool in tools:
            props = tool.inputSchema.get("properties", {})
            if tool.name == "muse_accounts":
                self.assertNotIn("account", props)
            else:
                self.assertIn("account", props, tool.name)
                self.assertNotIn("account", tool.inputSchema.get("required", []), tool.name)

    @staticmethod
    def call_tool(name, arguments):
        """Call a tool through the MCP layer, the way a client does, and decode what it returns."""
        result = asyncio.run(server.mcp.call_tool(name, arguments))
        content = result[0] if isinstance(result, tuple) else result
        return json.loads(content[0].text)

    def test_a_tool_called_without_an_account_says_which_names_exist(self):
        calls = {
            "muse_status": {}, "muse_threads": {}, "muse_send": {"message": "hi"}, "muse_history": {},
            "muse_feed": {}, "muse_raw": {"method": "x"}, "muse_download": {"path": "workspace/a.png"},
            "muse_generate": {"prompt": "p"}, "muse_collect": {}, "muse_new_chat": {"title": "t"},
            "muse_usage_log": {}, "muse_wake": {}, "muse_project_import": {"project": "p", "prompt_file": "f.md"},
            "muse_shot_run": {"project": "p", "kind": "clip", "shot": "C1"},
            "muse_shot_recover": {"project": "p", "kind": "clip", "shot": "C1"},
            "muse_shot_review": {"project": "p", "kind": "clip", "shot": "C1", "take": 1},
            "muse_stage_approve": {"project": "p", "stage": "refs"}, "muse_shots_status": {"project": "p"},
        }
        self.assertEqual(len(calls) + 2, 20)                      # every tool but the listing and the job list
        for name, arguments in calls.items():
            res = self.call_tool(name, arguments)
            self.assertEqual(res["error"]["code"], "ACCOUNT_REQUIRED", name)
            self.assertEqual(res["error"]["accounts"], ["a", "b"], name)

    def test_the_job_list_works_without_an_account(self):
        res = self.call_tool("muse_job_status", {})
        self.assertTrue(res["ok"])
        res = self.call_tool("muse_job_status", {"account": "zzz"})
        self.assertEqual(res["error"]["code"], "UNKNOWN_ACCOUNT")

    def test_a_tool_called_with_an_account_runs_as_that_account(self):
        self.login("b")
        gateway = FakeGateway("vm-b")
        with mock.patch.object(server._client, "_gateway_factory", lambda cookies, vm_id=None: gateway):
            res = self.call_tool("muse_status", {"account": "B"})
        self.assertEqual((res["ok"], res["account"], res["vm_id"]), (True, "b", "vm-b"))

    def test_the_account_listing_shows_logins_without_secrets(self):
        self.login("a")
        res = asyncio.run(server.muse_accounts())
        self.assertTrue(res["ok"])
        self.assertEqual(res["count"], 2)
        rows = {r["name"]: r for r in res["accounts"]}
        self.assertTrue(rows["a"]["has_login"])
        self.assertFalse(rows["b"]["has_login"])
        self.assertNotIn("hatch_sess", json.dumps(res))

    def test_the_account_check_reports_each_account_and_spots_a_shared_login(self):
        self.login("a")
        self.login("b")

        def status(self_client, raw=False):
            return {"ok": True, "vm_id": "vm-shared", "session_count": 4, "unread_count": 1}

        with mock.patch.object(MuseClient, "status", status):
            res = asyncio.run(server.muse_accounts(check=True))
        self.assertEqual(res["reachable"], 2)
        rows = {r["name"]: r for r in res["accounts"]}
        self.assertNotIn("warning", rows["a"])
        self.assertIn("same Muse account as 'a'", rows["b"]["warning"])

    def test_the_account_check_reports_one_failing_account_without_hiding_the_others(self):
        self.login("a")

        def status(self_client, raw=False):
            if accounts.current().name == "a":
                return {"ok": True, "vm_id": "vm-a", "session_count": 28, "unread_count": 0}
            return {"ok": False, "error": {"code": "AUTH_REQUIRED", "message": "no login"}}

        with mock.patch.object(MuseClient, "status", status):
            res = asyncio.run(server.muse_accounts(check=True))
        rows = {r["name"]: r for r in res["accounts"]}
        self.assertEqual(res["reachable"], 1)
        self.assertEqual(rows["a"]["vm_id"], "vm-a")
        self.assertEqual(rows["b"]["error"]["code"], "AUTH_REQUIRED")

    def test_a_pinned_account_with_a_different_login_is_flagged(self):
        self.login("a")
        self.write_registry({"a": {"config_dir": self.path("login-a"), "download_dir": self.path("dl-a"),
                                   "expect_vm_id": "vm-old"}})
        with mock.patch.object(MuseClient, "status", lambda s, raw=False: {"ok": True, "vm_id": "vm-new"}):
            res = asyncio.run(server.muse_accounts(check=True))
        self.assertIn("pinned", res["accounts"][0]["warning"])

    def test_without_an_accounts_file_the_listing_shows_the_default_account(self):
        os.remove(self.registry)
        res = asyncio.run(server.muse_accounts())
        self.assertEqual([r["name"] for r in res["accounts"]], ["default"])
        self.assertIn("single account", res["mode"])


class CommandLineTests(AccountsBase):
    def run_accounts(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = accounts_cli.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_add_list_and_remove(self):
        os.remove(self.registry)
        code, out, _ = self.run_accounts("add", "main", "--config-dir", self.path("m"), "--download-dir", self.path("dm"),
                                         "--legacy")
        self.assertEqual(code, 0)
        self.assertIn("auth export --account main", out)
        code, out, _ = self.run_accounts("add", "second")
        self.assertEqual(code, 0)
        self.assertTrue(os.path.isdir(self.path("accounts", "second")))
        code, out, _ = self.run_accounts("list")
        self.assertIn("main: NO LOGIN YET", out)
        self.assertIn("second", out)
        self.assertEqual(accounts.load_registry().legacy_account, "main")
        code, out, _ = self.run_accounts("remove", "main")
        self.assertEqual(code, 0)
        self.assertNotIn("legacy_account", accounts.read_raw())
        self.assertEqual(sorted(accounts.load_registry().accounts), ["second"])
        self.assertTrue(os.path.isdir(self.path("m")))                      # files are kept

    def test_add_refuses_bad_or_clashing_accounts_and_leaves_the_file_alone(self):
        with open(self.registry, encoding="utf-8") as fh:
            before = fh.read()
        for args in (("add", "a"), ("add", "A"), ("add", "bad name"),
                     ("add", "c", "--download-dir", self.path("dl-a"))):
            code, _, err = self.run_accounts(*args)
            self.assertEqual(code, 2, args)
            self.assertIn("error:", err)
        with open(self.registry, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), before)
        self.assertEqual(self.run_accounts("remove", "zzz")[0], 2)

    def test_add_to_a_file_that_did_not_exist_is_undone_when_it_clashes(self):
        os.remove(self.registry)
        self.assertEqual(self.run_accounts("add", "x", "--config-dir", self.path("same"))[0], 0)
        self.assertEqual(self.run_accounts("add", "y", "--config-dir", self.path("same"))[0], 2)
        self.assertEqual(sorted(accounts.load_registry().accounts), ["x"])

    def test_check_pin_records_each_accounts_muse_id_once(self):
        self.login("a")
        self.login("b")

        def status(self_client, raw=False):
            return {"ok": True, "vm_id": "vm-" + accounts.current().name, "session_count": 1, "unread_count": 0}

        with mock.patch.object(MuseClient, "status", status):
            code, out, _ = self.run_accounts("check", "--pin")
            self.assertEqual(code, 0)
            self.assertIn("2 of 2 account(s) logged in", out)
            self.assertIn("pinned: a, b", out)
            self.assertEqual(accounts.select("a").expect_vm_id, "vm-a")
            self.assertEqual(accounts.select("b").expect_vm_id, "vm-b")
            self.assertIn("nothing new", self.run_accounts("check", "--pin")[1])

    def test_check_pin_skips_an_account_that_shares_a_login(self):
        self.login("a")
        self.login("b")
        with mock.patch.object(MuseClient, "status", lambda s, raw=False: {"ok": True, "vm_id": "vm-same"}):
            _, out, _ = self.run_accounts("check", "--pin")
        self.assertIn("WARNING", out)
        self.assertIsNone(accounts.select("b").expect_vm_id)
        self.assertEqual(accounts.select("a").expect_vm_id, "vm-same")

    def run_dispatch(self, *args):
        err = io.StringIO()
        seen = {}

        def legacy_main():
            seen["account"] = accounts.current().name if accounts.current() else None
            seen["argv"] = list(sys.argv[1:])

        with mock.patch.object(cli, "main", legacy_main), contextlib.redirect_stderr(err):
            try:
                dispatch.main(list(args))
                code = 0
            except SystemExit as exc:
                code = exc.code
        return code, seen, err.getvalue()

    def test_a_command_must_name_its_account_when_there_are_several(self):
        code, seen, err = self.run_dispatch("auth", "export")
        self.assertEqual(code, 2)
        self.assertEqual(seen, {})                                  # nothing ran
        self.assertIn("--account NAME", err)
        self.assertIn("a, b", err)

    def test_account_is_taken_from_anywhere_on_the_line(self):
        for args in (("doctor", "--account", "b"), ("--account", "b", "doctor"), ("doctor", "--account=B")):
            code, seen, err = self.run_dispatch(*args)
            self.assertEqual((code, seen["account"], seen["argv"]), (0, "b", ["status"]), args)
            accounts.activate(None)

    def test_an_unknown_account_is_refused(self):
        code, seen, err = self.run_dispatch("doctor", "--account", "zzz")
        self.assertEqual((code, seen), (2, {}))
        self.assertIn("No account called", err)

    def test_help_and_single_account_mode_need_no_account(self):
        code, seen, _ = self.run_dispatch("--help")
        self.assertEqual(code, 0)
        os.remove(self.registry)
        code, seen, _ = self.run_dispatch("doctor")
        self.assertEqual((code, seen["account"]), (0, None))

    def test_the_server_does_not_take_an_account(self):
        code, _, err = self.run_dispatch("server", "--account", "a")
        self.assertEqual(code, 2)
        self.assertIn("--account is not used by the server", err)

    def export(self, account, **patches):
        """Run auth export for one account with a fake Chrome."""
        jar = [{"name": "hatch_sess", "value": "new-" + account, "domain": ".muse.ai", "path": "/"}]
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli.shutil, "which", return_value="agent-browser"), \
                mock.patch.object(cli, "_browser_cookies", return_value=(jar, None)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with as_account(account):
                try:
                    cli.cmd_auth_export(None)
                    code = 0
                except SystemExit as exc:
                    code = exc.code
        return code, out.getvalue(), err.getvalue()

    def test_auth_export_writes_into_the_chosen_accounts_own_folder(self):
        other = self.login("b")
        code, out, _ = self.export("a")
        self.assertEqual(code, 0)
        self.assertIn("for account 'a'", out)
        self.assertIn("accounts check --pin", out)
        with open(accounts.select("a").cookies_file, encoding="utf-8") as fh:
            self.assertIn("new-a", fh.read())
        with open(other.cookies_file, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "hatch_sess=b\n")            # the other account's login is untouched

    def test_auth_export_keeps_the_old_login_as_a_backup(self):
        acct = self.login("a")
        self.export("a")
        with open(acct.cookies_file + ".bak", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "hatch_sess=a\n")

    def test_auth_export_puts_the_old_login_back_when_chrome_is_the_wrong_account(self):
        acct = self.login("a")
        self.write_registry({"a": {"config_dir": acct.config_dir, "download_dir": acct.download_dir,
                                   "expect_vm_id": "vm-a"}})
        mismatch = {"reachable": False, "error": {"code": "ACCOUNT_MISMATCH", "message": "different"}}
        with mock.patch.object(accounts, "_probe", return_value=mismatch):
            code, _, err = self.export("a")
        self.assertEqual(code, 1)
        self.assertIn("different Muse account", err)
        with open(acct.cookies_file, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "hatch_sess=a\n")

    def test_auth_export_removes_a_wrong_first_login(self):
        acct = accounts.select("a")
        self.write_registry({"a": {"config_dir": acct.config_dir, "download_dir": acct.download_dir,
                                   "expect_vm_id": "vm-a"}})
        mismatch = {"reachable": False, "error": {"code": "ACCOUNT_MISMATCH"}}
        with mock.patch.object(accounts, "_probe", return_value=mismatch):
            code, _, _ = self.export("a")
        self.assertEqual(code, 1)
        self.assertFalse(os.path.exists(acct.cookies_file))

    def test_auth_export_keeps_the_login_when_the_pin_matches(self):
        acct = self.login("a")
        self.write_registry({"a": {"config_dir": acct.config_dir, "download_dir": acct.download_dir,
                                   "expect_vm_id": "vm-a"}})
        with mock.patch.object(accounts, "_probe", return_value={"reachable": True, "vm_id": "vm-a"}):
            code, out, _ = self.export("a")
        self.assertEqual(code, 0)
        self.assertNotIn("tip:", out)
        with open(acct.cookies_file, encoding="utf-8") as fh:
            self.assertIn("new-a", fh.read())


if __name__ == "__main__":
    unittest.main()
