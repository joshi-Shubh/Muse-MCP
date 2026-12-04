import asyncio
import base64
import hashlib
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]      # repo root: holds muse.py, cli.py and the muse_mcp/ package
sys.path.insert(0, str(_REPO))

from muse import GatewayError  # noqa: E402
from muse_mcp import download as dl  # noqa: E402
from muse_mcp.client import MuseClient  # noqa: E402

BLOCK = os.urandom(1024 * 1024)


def symlink_or_skip(case, target, link):
    """Create a symlink for a test, or skip the test where the OS refuses (Windows needs Developer Mode or admin)."""
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError) as exc:
        case.skipTest(f"cannot create symlinks here ({type(exc).__name__}); on Windows turn on Developer Mode "
                      "or run as administrator to run this check")


class VirtualFile:
    """A file of arbitrary size made by tiling a 1 MiB random block."""

    def __init__(self, size):
        self.size = size

    def read(self, offset, length):
        end = min(self.size, offset + length)
        out, pos = bytearray(), offset
        while pos < end:
            start = pos % len(BLOCK)
            take = min(len(BLOCK) - start, end - pos)
            out += BLOCK[start:start + take]
            pos += take
        return bytes(out)

    def md5(self):
        h, pos = hashlib.md5(), 0
        while pos < self.size:
            piece = self.read(pos, 4 * 1024 * 1024)
            h.update(piece)
            pos += len(piece)
        return h.hexdigest()


def md5_file(path):
    h = hashlib.md5()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(4 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


class MockGateway:
    def __init__(self):
        self.vm_id = "vm-test"
        self.files = {}
        self.reads = 0
        self.fail_reads_at = set()      # read counts that raise OSError
        self.max_len = None              # larger len -> HTTP 400
        self.read_delay = 0.0
        self.lie_size = None
        self.opened = []
        self.closed = 0
        self.events = []
        self.script = {}                 # poll number -> list of events to append
        self.polls = 0
        self.sent = False
        self.sessions = []               # [{"session_id", "title", "archived"}]
        self.session_calls = []
        self.apply_title_on_start = True
        self.hide_new_session = False

    # --- fs ---
    def request(self, method, path_params=None, body=None, query=None, timeout=30):
        if method == "fs.stat":
            f = self.files.get(body["path"])
            if f is None:
                raise GatewayError(404, "not found")
            size = f.size if self.lie_size is None else self.lie_size
            return json.dumps({"ok": True, "result": {"kind": "file", "size": size}}).encode()
        if method == "fs.read":
            self.reads += 1
            if self.reads in self.fail_reads_at:
                raise OSError("simulated connection drop")
            if self.max_len and body["len"] > self.max_len:
                raise GatewayError(400, "len too large")
            if self.read_delay:
                time.sleep(self.read_delay)
            f = self.files[body["path"]]
            data = f.read(body["offset"], body["len"])
            eof = body["offset"] + len(data) >= f.size
            return json.dumps({"ok": True, "result": {"data_base64": base64.b64encode(data).decode(), "eof": eof}}).encode()
        raise AssertionError(method)

    # --- chat ---
    def call_json(self, method, path_params=None, body=None, query=None, timeout=30):
        if method == "sessions.list":
            return {"sessions": list(self.sessions)}
        if method == "session.start":
            self.session_calls.append((method, body))
            if not self.hide_new_session:
                title = body["params"].get("title") if self.apply_title_on_start else "Untitled"
                self.sessions.append({"session_id": f"sess-{len(self.sessions) + 1}", "title": title, "archived": False})
            return {"ok": True}
        if method == "session.rename":
            self.session_calls.append((method, body))
            for sess in self.sessions:
                if sess["session_id"] == body["session_id"]:
                    sess["title"] = body["title"]
            return {"ok": True}
        assert method == "chat.history", method
        if self.sent:
            self.polls += 1
            for ev in self.script.get(self.polls, []):
                same = [i for i, old in enumerate(self.events) if old.get("seq") == ev.get("seq")]
                if same:                       # Muse writes a long message in place: the same seq comes back with more text
                    self.events[same[0]] = ev
                else:
                    self.events.append(ev)
        limit = (body or {}).get("limit", 20)
        return {"chat_events": self.events[-limit:]}

    def _open(self, method, body=None):
        self.opened.append((method, body))
        self.sent = True
        return 17

    def close(self):
        self.closed += 1


def assistant_text(seq, text):
    return {"seq": seq, "event_name": "message.assistant", "role": "assistant", "reply_to_message_id": "",
            "payload": {"display_text": text, "content": text, "display_text_ready": True}}


def presentation_image(seq, path):
    return {"seq": seq, "event_name": "delta.presentation", "role": "assistant", "reply_to_message_id": "",
            "payload": {"data": {"images": [{"path": "sandbox://" + path,
                                             "variants": {"original": "https://x.metaaivm.com/media/raw/" + path}}]},
                        "image_path": path}}


def presentation_video(seq, path, poster):
    return {"seq": seq, "event_name": "delta.presentation", "role": "assistant", "reply_to_message_id": "",
            "payload": {"data": {"videos": [{"path": "sandbox://" + path, "poster": "sandbox://" + poster}]}}}


def user_event(seq, text):
    return {"seq": seq, "event_name": "message.user", "role": "user", "reply_to_message_id": "",
            "payload": {"display_text": text, "content": text}}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.out = os.path.join(self.tmp, "out")
        # These tests are about one account: never let a real accounts file on this PC change them.
        self._accounts_file = os.environ.get("MUSE_ACCOUNTS_FILE")
        os.environ["MUSE_ACCOUNTS_FILE"] = os.path.join(self.tmp, "no-accounts.json")
        os.environ["MUSE_DOWNLOAD_DIR"] = self.out
        os.environ.pop("MUSE_DOWNLOAD_MAX_BYTES", None)
        cookies = Path(self.tmp) / "cookies.txt"
        cookies.write_text("hatch_sess=x\n")
        self.gw = MockGateway()
        self.client = MuseClient(
            config_loader=lambda: {"cookies_file": str(cookies), "node_id": "n1", "aliases": {}},
            gateway_factory=lambda *a, **k: self.gw,
        )

    def tearDown(self):
        if self._accounts_file is None:
            os.environ.pop("MUSE_ACCOUNTS_FILE", None)
        else:
            os.environ["MUSE_ACCOUNTS_FILE"] = self._accounts_file
        shutil.rmtree(self.tmp, ignore_errors=True)

    def finish(self, snap, timeout=120):
        return dl.tool_status(snap["job_id"], timeout) if snap["state"] == "running" else snap

    def put(self, path, size):
        self.gw.files[path] = VirtualFile(size)
        return self.gw.files[path]


class PathTests(unittest.TestCase):
    def test_normalize(self):
        n = dl.normalize_path
        self.assertEqual(n("workspace/a/b.webp"), "workspace/a/b.webp")
        self.assertEqual(n("/workspace/a/b.webp"), "workspace/a/b.webp")
        self.assertEqual(n("sandbox://workspace/a/b.webp"), "workspace/a/b.webp")
        self.assertEqual(n("https://x.metaaivm.com/media/raw/workspace/a/b.mp4?t=1"), "workspace/a/b.mp4")
        self.assertEqual(n("workspace/my%20clip.mp4"), "workspace/my clip.mp4")
        for bad in ["", "   ", "/etc/passwd", "workspace/../etc/passwd", "workspace/a/./b",
                    "workspace/%2e%2e/x", "other/workspace/x.png", None]:
            with self.assertRaises(ValueError, msg=repr(bad)):
                n(bad)

    def test_extract_ignores_user_and_dedupes(self):
        events = [
            user_event(1, "see workspace/old/user_mentioned.png"),
            assistant_text(2, "done, saved to workspace/videos/clip_v1.mp4 and workspace/videos/clip_v1.mp4"),
            presentation_image(3, "workspace/imagine_media/a-b.webp"),
            presentation_video(4, "workspace/videos/clip_v1.mp4", "workspace/videos/clip_v1_poster.jpg"),
        ]
        got = dl.extract_media_paths(events, 0)
        self.assertEqual(got, ["workspace/videos/clip_v1.mp4", "workspace/imagine_media/a-b.webp",
                               "workspace/videos/clip_v1_poster.jpg"])
        self.assertEqual(dl.extract_media_paths(events, 3), ["workspace/videos/clip_v1.mp4", "workspace/videos/clip_v1_poster.jpg"][:2])


class DownloadTests(Base):
    def test_small_download_skip_and_force(self):
        f = self.put("workspace/imagine_media/leaf.webp", 187038)
        snap = dl.tool_download(self.client, "sandbox://workspace/imagine_media/leaf.webp", 30, False)
        self.assertEqual(snap["state"], "done", snap)
        self.assertEqual(md5_file(snap["saved_to"]), f.md5())
        self.assertEqual(snap["files"][0]["bytes"], 187038)
        again = dl.tool_download(self.client, "workspace/imagine_media/leaf.webp", 30, False)
        self.assertIn("skipped", again["files"][0])
        self.assertEqual(again["saved_to"], snap["saved_to"])
        forced = dl.tool_download(self.client, "workspace/imagine_media/leaf.webp", 30, True)
        self.assertNotEqual(forced["saved_to"], snap["saved_to"])
        self.assertTrue(os.path.basename(forced["saved_to"]).startswith("leaf-1"))
        self.assertEqual([x for x in os.listdir(self.out) if x.endswith(".part")], [])

    def test_transient_drops_and_chunk_fallback(self):
        f = self.put("workspace/v/big.mp4", 40 * 1024 * 1024 + 123)
        self.gw.fail_reads_at = {3, 4, 20}
        self.gw.max_len = 256 * 1024
        dl.time.sleep, orig = (lambda s: None), dl.time.sleep  # speed up backoff
        try:
            snap = self.finish(dl.tool_download(self.client, "workspace/v/big.mp4", 120, False))
        finally:
            dl.time.sleep = orig
        self.assertEqual(snap["state"], "done", snap)
        self.assertEqual(md5_file(snap["saved_to"]), f.md5())
        self.assertGreater(self.gw.closed, 1)  # reconnected after drops

    def test_background_progress(self):
        f = self.put("workspace/v/slow.mp4", 12 * 1024 * 1024)
        self.gw.read_delay = 0.15
        snap = dl.tool_download(self.client, "workspace/v/slow.mp4", 0, False)
        self.assertEqual(snap["state"], "running")
        self.assertIn("job_id", snap)
        time.sleep(0.8)
        mid = dl.tool_status(snap["job_id"], 0)
        self.assertEqual(mid["state"], "running")
        self.assertGreater(mid["bytes_done"], 0)
        self.assertGreater(mid["percent"], 0)
        listing = dl.tool_status(None, 0)
        self.assertTrue(any(j["job_id"] == snap["job_id"] for j in listing["jobs"]))
        done = dl.tool_status(snap["job_id"], 60)
        self.assertEqual(done["state"], "done", done)
        self.assertEqual(done["percent"], 100.0)
        self.assertEqual(md5_file(done["saved_to"]), f.md5())

    def test_above_old_500mb_cap_and_optional_limit(self):
        size = 520 * 1024 * 1024 + 7
        f = self.put("workspace/v/huge.mp4", size)
        snap = self.finish(dl.tool_download(self.client, "workspace/v/huge.mp4", 0, False), 300)
        self.assertEqual(snap["state"], "done", snap)
        self.assertEqual(os.path.getsize(snap["saved_to"]), size)
        self.assertEqual(md5_file(snap["saved_to"]), f.md5())
        os.remove(snap["saved_to"])
        os.environ["MUSE_DOWNLOAD_MAX_BYTES"] = "1000"
        os.remove(os.path.join(self.out, ".muse_manifest.json"))
        limited = self.finish(dl.tool_download(self.client, "workspace/v/huge.mp4", 20, False))
        self.assertEqual(limited["state"], "failed")
        self.assertIn("MUSE_DOWNLOAD_MAX_BYTES", json.dumps(limited["error"]))

    def test_disk_space_check(self):
        self.put("workspace/v/x.mp4", 5 * 1024 * 1024)
        real = shutil.disk_usage
        shutil.disk_usage = lambda p: shutil._ntuple_diskusage(100, 99, 1024)
        try:
            snap = self.finish(dl.tool_download(self.client, "workspace/v/x.mp4", 20, False))
        finally:
            shutil.disk_usage = real
        self.assertEqual(snap["state"], "failed")
        self.assertIn("free disk space", json.dumps(snap["error"]))
        self.assertEqual([x for x in os.listdir(self.out) if not x.startswith(".") and x != "muse_usage_log.jsonl"], [])

    def test_size_mismatch_leaves_nothing(self):
        self.put("workspace/v/y.mp4", 3 * 1024 * 1024)
        self.gw.lie_size = 3 * 1024 * 1024 + 5
        snap = self.finish(dl.tool_download(self.client, "workspace/v/y.mp4", 20, False))
        self.assertEqual(snap["state"], "failed")
        self.assertIn("size mismatch", json.dumps(snap["error"]))
        self.assertEqual([x for x in os.listdir(self.out) if not x.startswith(".") and x != "muse_usage_log.jsonl"], [])

    def test_bad_inputs(self):
        self.assertEqual(dl.tool_download(self.client, "/etc/passwd", 1, False)["error"]["code"], "INVALID_ARGUMENT")
        self.assertEqual(dl.tool_download(self.client, "workspace/a.png", -1, False)["error"]["code"], "INVALID_ARGUMENT")
        self.assertEqual(dl.tool_status("nope", 0)["error"]["code"], "UNKNOWN_JOB")
        missing = self.finish(dl.tool_download(self.client, "workspace/not_there.png", 20, False))
        self.assertEqual(missing["state"], "failed")


class GenerateTests(Base):
    def fast(self):
        self._sleep = dl.time.sleep
        dl.time.sleep = lambda s: self._sleep(min(s, 0.05))

    def tearDown(self):
        if hasattr(self, "_sleep"):
            dl.time.sleep = self._sleep
        super().tearDown()

    def test_image_then_video_downloaded_automatically(self):
        self.fast()
        img = self.put("workspace/imagine_media/new.webp", 300000)
        vid = self.put("workspace/videos/ad_v1.mp4", 9 * 1024 * 1024)
        poster = self.put("workspace/videos/ad_v1_poster.jpg", 40000)
        self.gw.events = [user_event(99, "old request workspace/imagine_media/old_mentioned.webp"),
                          assistant_text(100, "old reply"), presentation_image(101, "workspace/imagine_media/old.webp")]
        self.put("workspace/imagine_media/old.webp", 1000)
        self.gw.script = {
            1: [user_event(102, "make an ad")],
            2: [assistant_text(103, "Working on it")],
            3: [presentation_image(104, "workspace/imagine_media/new.webp")],
            5: [presentation_video(105, "workspace/videos/ad_v1.mp4", "workspace/videos/ad_v1_poster.jpg")],
        }
        snap = dl.tool_generate(self.client, "make an ad", None, 0, 2, 1, 5, True)
        self.assertEqual(snap["state"], "running")
        done = dl.tool_status(snap["job_id"], 60)
        self.assertEqual(done["state"], "done", done)
        method, body = self.gw.opened[0]
        self.assertEqual(method, "chat.stream")
        self.assertTrue(body["items"][0]["text"].startswith("make an ad"))
        self.assertIn("Delivery note", body["items"][0]["text"])
        names = sorted(os.path.basename(f["saved_to"]) for f in done["files"] if f["ok"])
        self.assertEqual(names, ["ad_v1.mp4", "ad_v1_poster.jpg", "new.webp"])  # old.webp (before baseline) not fetched
        by = {os.path.basename(f["saved_to"]): f["saved_to"] for f in done["files"]}
        self.assertEqual(md5_file(by["ad_v1.mp4"]), vid.md5())
        self.assertEqual(md5_file(by["new.webp"]), img.md5())
        self.assertEqual(done["reply"]["text"], "Working on it")

    def test_note_can_be_disabled(self):
        self.fast()
        self.gw.script = {1: [assistant_text(1, "hi")]}
        snap = dl.tool_generate(self.client, "just text", None, 0, 1, 1, 0.1, False)
        dl.tool_status(snap["job_id"], 30)
        self.assertEqual(self.gw.opened[0][1]["items"][0]["text"], "just text")

    def test_reply_without_files(self):
        self.fast()
        self.gw.script = {2: [assistant_text(1, "I need your approval first")]}
        snap = dl.tool_generate(self.client, "make video", None, 0, 1, 1, 0.3, True)
        done = dl.tool_status(snap["job_id"], 30)
        self.assertEqual(done["state"], "no_files", done)
        self.assertFalse(done["ok"])
        self.assertEqual(done["reply"]["text"], "I need your approval first")

    def test_timeout_when_silent(self):
        self.fast()
        snap = dl.tool_generate(self.client, "x", None, 0, 0.1, 1, 1, True)
        done = dl.tool_status(snap["job_id"], 30)
        self.assertEqual(done["state"], "timeout", done)

    def test_failed_file_does_not_stop_others(self):
        self.fast()
        self.put("workspace/imagine_media/ok.webp", 1000)
        self.gw.script = {1: [presentation_image(1, "workspace/imagine_media/missing.webp"),
                              presentation_image(2, "workspace/imagine_media/ok.webp")]}
        snap = dl.tool_generate(self.client, "x", None, 0, 1, 1, 1, True)
        done = dl.tool_status(snap["job_id"], 30)
        self.assertEqual(done["state"], "done", done)
        flags = sorted(f["ok"] for f in done["files"])
        self.assertEqual(flags, [False, True])

    def test_burst_of_events_not_lost(self):
        self.fast()
        self.put("workspace/imagine_media/late.webp", 2000)
        burst = [assistant_text(10 + i, f"chatter {i}") for i in range(60)]
        burst[3] = presentation_image(13, "workspace/imagine_media/late.webp")
        self.gw.script = {1: burst}
        snap = dl.tool_generate(self.client, "x", None, 0, 1, 1, 1, True)
        done = dl.tool_status(snap["job_id"], 30)
        self.assertEqual(done["state"], "done", done)
        self.assertEqual([os.path.basename(f["saved_to"]) for f in done["files"]], ["late.webp"])

    def test_bad_args(self):
        self.assertEqual(dl.tool_generate(self.client, "  ", None, 0, 1, 1, 1, True)["error"]["code"], "INVALID_ARGUMENT")
        self.assertEqual(dl.tool_generate(self.client, "x", None, 0, 0, 1, 1, True)["error"]["code"], "INVALID_ARGUMENT")


class CollectTests(Base):
    def test_collect_skips_known_and_ignores_user_events(self):
        self.put("workspace/imagine_media/a.webp", 1000)
        self.put("workspace/videos/b.mp4", 5000)
        self.gw.events = [user_event(1, "look at workspace/imagine_media/never.webp"),
                          presentation_image(2, "workspace/imagine_media/a.webp"),
                          presentation_video(3, "workspace/videos/b.mp4", "workspace/videos/b.mp4")]
        first = dl.tool_collect(self.client, None, 0, 50, 30, False)
        self.assertEqual(first["state"], "done", first)
        self.assertEqual(sorted(os.path.basename(f["saved_to"]) for f in first["files"]), ["a.webp", "b.mp4"])
        second = dl.tool_collect(self.client, None, 0, 50, 30, False)
        self.assertTrue(all("skipped" in f for f in second["files"]))
        self.assertEqual(sorted(os.listdir(self.out)), [".muse_manifest.json", "a.webp", "b.mp4", "muse_usage_log.jsonl"])
        later = dl.tool_collect(self.client, None, 2, 50, 30, False)
        self.assertEqual([os.path.basename(f["saved_to"]) for f in later["files"]], ["b.mp4"])
        empty = dl.tool_collect(self.client, None, 99, 50, 30, False)
        self.assertEqual(empty["state"], "no_files")


class ToolRegistrationTests(Base):
    def test_register_and_call_async_tools(self):
        registered = {}

        class StubMCP:
            def tool(self):
                def deco(fn):
                    registered[fn.__name__] = fn
                    return fn
                return deco

        dl.register_download(StubMCP(), lambda: self.client)
        self.assertEqual(sorted(registered), ["muse_collect", "muse_download", "muse_generate", "muse_job_status",
                                              "muse_new_chat", "muse_project_import", "muse_shot_recover", "muse_shot_review",
                                              "muse_shot_run", "muse_shots_status", "muse_stage_approve", "muse_usage_log"])
        self.put("workspace/imagine_media/leaf.webp", 5000)
        snap = asyncio.run(registered["muse_download"]("workspace/imagine_media/leaf.webp"))
        self.assertEqual(snap["state"], "done", snap)
        listing = asyncio.run(registered["muse_job_status"]())
        self.assertTrue(listing["ok"])


class BytesFile:
    """Real bytes (e.g. a genuine webp) behind the same read() interface as VirtualFile."""

    def __init__(self, data):
        self.data, self.size = data, len(data)

    def read(self, offset, length):
        return self.data[offset:offset + length]


def real_webp():
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (64, 96), (200, 120, 60)).save(buf, "WEBP")
    return buf.getvalue()


class FolderTests(Base):
    def setUp(self):
        super().setUp()
        self.root = os.path.join(self.tmp, "projects")
        os.makedirs(self.root)
        os.environ["MUSE_PROJECTS_ROOT"] = self.root

    def tearDown(self):
        os.environ.pop("MUSE_PROJECTS_ROOT", None)
        super().tearDown()

    def test_dest_and_save_as(self):
        self.put("workspace/imagine_media/long-auto-name-1234.mp4", 50000)
        snap = dl.tool_download(self.client, "workspace/imagine_media/long-auto-name-1234.mp4", 30, False,
                                dest="gel_v5/clips", save_as="Y06_take2")
        self.assertEqual(snap["state"], "done", snap)
        want = os.path.join(self.root, "gel_v5", "clips", "Y06_take2.mp4")
        self.assertEqual(snap["saved_to"], want)
        self.assertTrue(os.path.isfile(want))
        self.assertEqual(snap["dest"], os.path.join(self.root, "gel_v5", "clips"))
        again = dl.tool_download(self.client, "workspace/imagine_media/long-auto-name-1234.mp4", 30, False,
                                 dest="gel_v5/clips", save_as="Y06_take2")
        self.assertIn("skipped", again["files"][0])
        self.assertEqual(sorted(os.listdir(os.path.dirname(want))), ["Y06_take2.mp4"])

    def test_never_overwrites_a_different_file(self):
        self.put("workspace/a.mp4", 3000)
        self.put("workspace/b.mp4", 4000)
        one = dl.tool_download(self.client, "workspace/a.mp4", 30, False, dest="p", save_as="Y01.mp4")
        two = dl.tool_download(self.client, "workspace/b.mp4", 30, False, dest="p", save_as="Y01.mp4")
        self.assertEqual(os.path.basename(one["saved_to"]), "Y01.mp4")
        self.assertEqual(os.path.basename(two["saved_to"]), "Y01-1.mp4")
        self.assertEqual(os.path.getsize(one["saved_to"]), 3000)

    def test_reuses_local_copy_without_asking_muse_again(self):
        self.put("workspace/imagine_media/k.mp4", 200000)
        flat = dl.tool_download(self.client, "workspace/imagine_media/k.mp4", 30, False)
        reads = self.gw.reads
        placed = dl.tool_download(self.client, "workspace/imagine_media/k.mp4", 30, False, dest="proj", save_as="Y02")
        self.assertEqual(placed["state"], "done", placed)
        self.assertEqual(self.gw.reads, reads)
        self.assertIn("reused", placed["files"][0])
        self.assertEqual(md5_file(placed["saved_to"]), md5_file(flat["saved_to"]))
        self.assertTrue(os.path.isfile(flat["saved_to"]))
        replay = dl.tool_download(self.client, "workspace/imagine_media/k.mp4", 30, False, dest="proj", save_as="Y02")
        self.assertIn("skipped", replay["files"][0])
        self.assertEqual(os.listdir(os.path.join(self.root, "proj")), ["Y02.mp4"])

    def test_escapes_are_refused(self):
        self.put("workspace/a.mp4", 100)
        outside = os.path.join(self.tmp, "outside")
        os.makedirs(outside)
        bad_paths = ["..", "../outside", "a/../../outside", outside, "/etc", "C:/Windows", "D:\\x", "a\\..\\..\\x",
                     "con", "a/nul.txt", "bad<name", "x:y", "trail.", "a?b"]

        def assert_refused():
            for bad in bad_paths:
                res = dl.tool_download(self.client, "workspace/a.mp4", 5, False, dest=bad)
                self.assertFalse(res["ok"], bad)
                self.assertEqual(res["error"]["code"], "INVALID_ARGUMENT", bad)
            self.assertEqual(os.listdir(outside), [])
            self.assertEqual(self.gw.reads, 0)

        assert_refused()
        # last, because it is skipped where symlinks cannot be created: a link inside the root that leads outside
        symlink_or_skip(self, outside, os.path.join(self.root, "link"))
        bad_paths = ["link", "link/sub"]
        assert_refused()

    def test_full_path_inside_root_is_accepted(self):
        self.put("workspace/a.mp4", 100)
        inside = os.path.join(self.root, "demo", "clips")
        res = dl.tool_download(self.client, "workspace/a.mp4", 30, False, dest=inside, save_as="Y00")
        self.assertEqual(res["state"], "done", res)
        self.assertEqual(res["saved_to"], os.path.join(inside, "Y00.mp4"))

    def test_missing_projects_root_and_default_root(self):
        os.environ["MUSE_PROJECTS_ROOT"] = os.path.join(self.tmp, "does-not-exist")
        res = dl.tool_download(self.client, "workspace/a.mp4", 5, False, dest="x")
        self.assertFalse(res["ok"])
        self.assertIn("MUSE_PROJECTS_ROOT", res["error"]["message"])
        os.environ.pop("MUSE_PROJECTS_ROOT")
        self.put("workspace/a.mp4", 100)
        res = dl.tool_download(self.client, "workspace/a.mp4", 30, False, dest="sub")
        self.assertEqual(res["saved_to"], os.path.join(self.out, "sub", "a.mp4"))   # root defaults to the download folder
        bad = dl.tool_download(self.client, "workspace/a.mp4", 5, False, dest="../escape")
        self.assertFalse(bad["ok"])

    def test_save_as_rules(self):
        t = dl.target_name
        self.assertEqual(t("workspace/x/auto.mp4", "Y06_take2")["name"], "Y06_take2.mp4")
        self.assertEqual(t("workspace/x/auto.mp4", "Y06.MP4")["name"], "Y06.mp4")
        self.assertEqual(t("workspace/x/auto.webp", "Y06.jpg")["convert"], True)
        self.assertEqual(t("workspace/x/auto.webp", "Y06.jpeg")["name"], "Y06.jpg")
        self.assertEqual(t("workspace/x/auto.mp4", "Y06.jpg")["name"], "Y06.mp4")       # video cannot become an image
        self.assertIn("kept", t("workspace/x/auto.mp4", "Y06.jpg")["note"])
        self.assertEqual(t("workspace/x/auto.mp4", "Y06", 3)["name"], "Y06_3.mp4")
        self.assertEqual(t("workspace/x/auto.mp4", "take 1: a/b".replace("/", ""))["name"], "take_1__ab.mp4")
        self.assertEqual(t("workspace/x/auto.mp4", None)["name"], "auto.mp4")
        for bad in ["a/b", "a\\b", "...", "  .  "]:
            if bad.strip():
                with self.assertRaises(ValueError, msg=bad):
                    t("workspace/x/auto.mp4", bad)

    def test_webp_saved_as_jpg(self):
        from PIL import Image
        raw = real_webp()
        self.gw.files["workspace/imagine_media/k.webp"] = BytesFile(raw)
        res = dl.tool_download(self.client, "workspace/imagine_media/k.webp", 30, False, dest="proj/keyframes", save_as="Y06.jpg")
        self.assertEqual(res["state"], "done", res)
        f = res["files"][0]
        self.assertEqual(os.path.basename(f["saved_to"]), "Y06.jpg")
        self.assertEqual(f["converted"], ".webp to .jpg")
        self.assertEqual(res["percent"], 100.0)          # progress is in Muse bytes, not the converted file's size
        with Image.open(f["saved_to"]) as im:
            self.assertEqual((im.format, im.size), ("JPEG", (64, 96)))
        self.assertEqual(os.listdir(os.path.dirname(f["saved_to"])), ["Y06.jpg"])       # no .part/.conv left over
        again = dl.tool_download(self.client, "workspace/imagine_media/k.webp", 30, False, dest="proj/keyframes", save_as="Y06.jpg")
        self.assertIn("skipped", again["files"][0])                                  # size compares against Muse's size

    def _textured_webp(self):
        import io, random
        from PIL import Image
        rnd = random.Random(7)
        im = Image.new("RGB", (64, 96))
        im.putdata([(rnd.randrange(256), (x * 4) % 256, (y * 3) % 256)
                    for y in range(96) for x in range(64)])
        buf = io.BytesIO()
        im.save(buf, "WEBP", quality=80)
        return buf.getvalue()

    def test_conversion_keeps_the_byte_exact_original(self):
        import hashlib
        raw = self._textured_webp()
        self.gw.files["workspace/imagine_media/k.webp"] = BytesFile(raw)
        res = dl.tool_download(self.client, "workspace/imagine_media/k.webp", 30, False, dest="proj/kf", save_as="Y01.png")
        self.assertEqual(res["state"], "done", res)
        f = res["files"][0]
        self.assertEqual(f["converted"], ".webp to .png")
        self.assertIs(f["lossy"], False)
        orig = f["original"]
        self.assertEqual(os.path.dirname(orig), self.out)                      # the original sits in the download folder
        with open(orig, "rb") as fh:
            self.assertEqual(hashlib.sha256(fh.read()).hexdigest(), hashlib.sha256(raw).hexdigest())

    def test_png_is_pixel_exact_and_jpg_is_close(self):
        from PIL import Image, ImageChops
        import io
        raw = self._textured_webp()
        self.gw.files["workspace/imagine_media/k.webp"] = BytesFile(raw)
        png = dl.tool_download(self.client, "workspace/imagine_media/k.webp", 30, False, dest="proj/kf", save_as="Y01.png")["files"][0]
        reads_after_png = self.gw.reads
        jpg = dl.tool_download(self.client, "workspace/imagine_media/k.webp", 30, False, dest="proj/kf", save_as="Y01.jpg")["files"][0]
        self.assertEqual(self.gw.reads, reads_after_png)                       # second conversion reuses the local original
        self.assertEqual(jpg["original"], png["original"])
        self.assertIs(jpg["lossy"], True)
        self.assertIn("quality_note", jpg)
        src = Image.open(io.BytesIO(raw)).convert("RGB")
        with Image.open(png["saved_to"]) as im:
            self.assertEqual(im.mode, "RGB")
            self.assertIsNone(ImageChops.difference(src, im.convert("RGB")).getbbox())     # every pixel identical
        with Image.open(jpg["saved_to"]) as im:
            diff = ImageChops.difference(src, im.convert("RGB"))
            worst = max(diff.getextrema(), key=lambda e: e[1])[1]
            self.assertLessEqual(worst, 40)                                    # q100 4:4:4: far tighter than q95 4:2:0 on noise
        with open(jpg["saved_to"], "rb") as fh:
            head = fh.read()
        self.assertEqual(head[:2], b"\xff\xd8")

    def test_original_is_not_duplicated_when_download_dir_is_the_destination(self):
        raw = self._textured_webp()
        self.gw.files["workspace/imagine_media/k.webp"] = BytesFile(raw)
        res = dl.tool_download(self.client, "workspace/imagine_media/k.webp", 30, False, save_as="Y01.png")
        self.assertEqual(res["state"], "done", res)
        names = sorted(os.listdir(self.out))
        self.assertEqual([n for n in names if n.endswith(".webp")], ["k.webp"])
        self.assertIn("Y01.png", names)

    def test_without_pillow_image_keeps_its_format(self):
        original = dl._pillow_ok
        dl._pillow_ok = lambda: False
        try:
            self.gw.files["workspace/imagine_media/k.webp"] = BytesFile(real_webp())
            res = dl.tool_download(self.client, "workspace/imagine_media/k.webp", 30, False, dest="p", save_as="Y06.jpg")
        finally:
            dl._pillow_ok = original
        self.assertEqual(res["state"], "done", res)
        self.assertEqual(os.path.basename(res["saved_to"]), "Y06.webp")
        self.assertIn("Pillow", res["files"][0]["note"])

    def test_bad_input_starts_nothing(self):
        res = dl.tool_download(self.client, "workspace/a.mp4", 5, False, save_as="a/b")
        self.assertFalse(res["ok"])
        res = dl.tool_generate(self.client, "x", None, 0, 1, 1, 1, True, dest="..")
        self.assertFalse(res["ok"])
        res = dl.tool_collect(self.client, None, 0, 10, 0, False, dest="..")
        self.assertFalse(res["ok"])
        self.assertEqual(dl.tool_status(None, 0)["jobs"], dl.tool_status(None, 0)["jobs"])


class TimingAndLogTests(Base):
    def fast(self):
        self._sleep = dl.time.sleep
        dl.time.sleep = lambda s: self._sleep(min(s, 0.05))

    def tearDown(self):
        if hasattr(self, "_sleep"):
            dl.time.sleep = self._sleep
        super().tearDown()

    def test_finished_job_time_stops(self):
        self.put("workspace/a.webp", 1000)
        snap = dl.tool_download(self.client, "workspace/a.webp", 30, False)
        first = dl.tool_status(snap["job_id"], 0)["elapsed_seconds"]
        time.sleep(0.4)
        second = dl.tool_status(snap["job_id"], 0)["elapsed_seconds"]
        self.assertEqual(first, second)
        for key in dl.tool_status(snap["job_id"], 0):
            self.assertFalse(key.startswith("_"), key)

    def test_log_line_per_job_and_summary(self):
        self.fast()
        self.put("workspace/imagine_media/new.webp", 3000)
        self.put("workspace/videos/ad.mp4", 70000)
        self.gw.script = {2: [presentation_image(1, "workspace/imagine_media/new.webp")],
                          4: [presentation_video(2, "workspace/videos/ad.mp4", "workspace/videos/ad.mp4")]}
        snap = dl.tool_generate(self.client, "make it", None, 0, 2, 0.3, 5, False, save_as="Y01")
        done = dl.tool_status(snap["job_id"], 60)
        self.assertEqual(done["state"], "done", done)
        self.assertEqual(sorted(os.path.basename(f["saved_to"]) for f in done["files"]), ["Y01.webp", "Y01_2.mp4"])
        dl.tool_download(self.client, "workspace/imagine_media/new.webp", 30, False, dest="x")
        with open(dl.usage_log_file(), encoding="utf-8") as fh:
            lines = [json.loads(x) for x in fh]
        self.assertEqual([r["kind"] for r in lines], ["generate", "download"])
        gen = lines[0]
        self.assertEqual(gen["state"], "done")
        self.assertEqual(gen["media"], ["image", "video"])
        self.assertEqual(gen["prompt"], "make it")
        self.assertEqual(sorted(f["name"] for f in gen["files"]), ["Y01.webp", "Y01_2.mp4"])
        self.assertIsNotNone(gen["seconds_to_first_file"])
        self.assertLessEqual(gen["seconds_to_first_file"], gen["seconds_total"])
        usage = dl.tool_usage(10)
        self.assertTrue(usage["ok"])
        self.assertEqual(usage["jobs_logged"], 2)
        self.assertEqual({x["what"] for x in usage["summary"]}, {"generate image/video", "download image"})
        self.assertEqual(len(dl.tool_usage(1)["recent"]), 1)
        self.assertFalse(dl.tool_usage(0)["ok"])

    def test_log_failure_never_breaks_a_job(self):
        original = dl.usage_log_file
        dl.usage_log_file = lambda: os.path.join(self.tmp, "no", "such", "\x00bad")
        try:
            self.put("workspace/a.webp", 1000)
            snap = dl.tool_download(self.client, "workspace/a.webp", 30, False)
        finally:
            dl.usage_log_file = original
        self.assertEqual(snap["state"], "done", snap)

    def test_empty_log(self):
        usage = dl.tool_usage(5)
        self.assertEqual((usage["ok"], usage["jobs_logged"], usage["summary"], usage["recent"]), (True, 0, [], []))


class ChatTests(Base):
    def fast(self):
        self._sleep = dl.time.sleep
        dl.time.sleep = lambda s: self._sleep(min(s, 0.05))

    def tearDown(self):
        if hasattr(self, "_sleep"):
            dl.time.sleep = self._sleep
        dl._ACTIVE_SCOPES.clear()
        super().tearDown()

    def sessions(self):
        self.gw.sessions = [
            {"session_id": "s-demo", "title": "Demo Ad v5", "archived": False},
            {"session_id": "s-old", "title": "Old Chat", "archived": True},
            {"session_id": "s-dup1", "title": "Twin", "archived": False},
            {"session_id": "s-dup2", "title": "twin", "archived": False},
        ]

    def run_gen(self, thread, wait=30):
        """One generate call that ends quickly: Muse 'replies' on the first poll."""
        self._seq = getattr(self, "_seq", 100) + 1
        self.gw.polls, self.gw.sent = 0, False
        self.gw.script = {1: [assistant_text(self._seq, "hi")]}
        snap = dl.tool_generate(self.client, "hi", thread, 0 if wait == 30 else wait, 1, 0.1, 0.1, False)
        return dl.tool_status(snap["job_id"], 30) if wait == 30 else snap

    def test_thread_by_title_id_or_unknown(self):
        self.fast()
        self.sessions()
        for given, expect in [("Demo Ad v5", "s-demo"), ("demo ad V5", "s-demo"), ("s-demo", "s-demo"), ("raw-id-123", "raw-id-123")]:
            self.gw.opened.clear()
            res = self.run_gen(given)
            self.assertEqual(res["state"], "no_files", (given, res))
            self.assertEqual(self.gw.opened[0][1]["session_id"], expect, given)

    def test_archived_and_ambiguous_titles(self):
        self.fast()
        self.sessions()
        res = self.run_gen("Twin")
        self.assertEqual(res["state"], "failed")
        self.assertIn("more than one chat", res["error"]["detail"])
        self.assertEqual(self.gw.opened, [])
        res = self.run_gen("Old Chat")
        self.assertEqual(self.gw.opened[0][1]["session_id"], "Old Chat")          # archived titles are not matched

    def test_one_generate_per_chat(self):
        self.fast()
        self.sessions()
        self.assertIsNone(dl._claim_scope("s-demo", "other-job"))
        busy = self.run_gen("Demo Ad v5", wait=5)
        self.assertEqual(busy["state"], "failed", busy)
        self.assertEqual(busy["error"]["code"], "CHAT_BUSY")
        self.assertEqual(busy["error"]["running_job_id"], "other-job")
        self.assertEqual(self.gw.opened, [])                                       # nothing was sent to Muse
        self.assertEqual(self.run_gen("s-dup1")["state"], "no_files")             # another chat is fine
        self.assertEqual(self.run_gen(None)["state"], "no_files")                 # so is the main chat
        dl._release_scope("s-demo", "other-job")
        self.assertEqual(self.run_gen("Demo Ad v5")["state"], "no_files")    # free again once released

    def test_scope_released_after_every_job(self):
        self.fast()
        self.gw.script = {1: [assistant_text(1, "hi")]}
        snap = dl.tool_generate(self.client, "x", None, 0, 1, 0.1, 0.1, False)
        dl.tool_status(snap["job_id"], 30)
        self.assertEqual(dl._ACTIVE_SCOPES, {})
        self.gw.sent = False
        snap = dl.tool_generate(self.client, "x", None, 0, 0.1, 1, 0.1, False)
        dl.tool_status(snap["job_id"], 30)
        self.assertEqual(dl._ACTIVE_SCOPES, {})

    def test_new_chat_creates_then_reuses(self):
        first = dl.tool_new_chat(self.client, "  Hair Oil v6  ")
        self.assertEqual((first["ok"], first["created"], first["title"]), (True, True, "Hair Oil v6"))
        self.assertEqual(self.gw.session_calls[0][1], {"method": "/api/session/start",
                         "params": {"origin": "fresh", "lifecycle": "persistent", "title": "Hair Oil v6"}})
        again = dl.tool_new_chat(self.client, "hair oil V6")
        self.assertEqual((again["created"], again["session_id"]), (False, first["session_id"]))
        self.assertEqual(len(self.gw.sessions), 1)

    def test_new_chat_renames_when_title_not_applied(self):
        self.gw.apply_title_on_start = False
        res = dl.tool_new_chat(self.client, "Demo v6")
        self.assertTrue(res["created"])
        self.assertEqual(self.gw.sessions[0]["title"], "Demo v6")
        self.assertEqual([c[0] for c in self.gw.session_calls], ["session.start", "session.rename"])

    def test_new_chat_unidentifiable_and_bad_title(self):
        self._sleep = dl.time.sleep
        dl.time.sleep = lambda s: None
        self.gw.hide_new_session = True
        res = dl.tool_new_chat(self.client, "Ghost")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"]["code"], "CHAT_NOT_FOUND")
        for bad in ["", "   ", None, 5]:
            self.assertFalse(dl.tool_new_chat(self.client, bad)["ok"], repr(bad))

    def test_archived_chat_does_not_block_new_chat_with_same_title(self):
        self.gw.sessions = [{"session_id": "s-old", "title": "Demo v6", "archived": True}]
        res = dl.tool_new_chat(self.client, "Demo v6")
        self.assertTrue(res["created"])
        self.assertNotEqual(res["session_id"], "s-old")


if __name__ == "__main__":
    unittest.main(verbosity=2)
