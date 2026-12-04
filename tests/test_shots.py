"""Tests for attachments, the job queue, the timeout sweep and the shot runner."""
import base64
import hashlib
import io
import json
import os
import re
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_v2 import (Base, BytesFile, assistant_text, dl, presentation_image, real_webp,  # noqa: E402
                     symlink_or_skip, user_event)
from muse_mcp import shots  # noqa: E402


def tiny_png():
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (10, 200, 30)).save(buf, "PNG")
    return buf.getvalue()


def video_event(seq, path):
    return {"seq": seq, "event_name": "delta.presentation", "role": "assistant", "reply_to_message_id": "",
            "payload": {"data": {"videos": [{"path": "sandbox://" + path}]}}}


class Fast(Base):
    def setUp(self):
        super().setUp()
        self._sleep = dl.time.sleep
        dl.time.sleep = lambda s: self._sleep(min(s, 0.03))
        self._settle = (shots.SETTLE_SECONDS, shots.IDLE_SECONDS)
        shots.SETTLE_SECONDS, shots.IDLE_SECONDS = 0.1, 0.3
        self._grace = shots.VERDICT_GRACE_SECONDS
        shots.VERDICT_GRACE_SECONDS = 0.4
        self._late = shots.LATE_FILE_WINDOW_SECONDS
        shots.LATE_FILE_WINDOW_SECONDS = 0.0
        self.root = os.path.join(self.tmp, "projects")
        os.makedirs(self.root)
        os.environ["MUSE_PROJECTS_ROOT"] = self.root

    def tearDown(self):
        dl.time.sleep = self._sleep
        shots.SETTLE_SECONDS, shots.IDLE_SECONDS = self._settle
        shots.VERDICT_GRACE_SECONDS = self._grace
        shots.LATE_FILE_WINDOW_SECONDS = self._late
        for key in ("MUSE_PROJECTS_ROOT", "MUSE_MAX_JOBS"):
            os.environ.pop(key, None)
        super().tearDown()

    def write(self, rel, data):
        path = os.path.join(self.root, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(data if isinstance(data, bytes) else data.encode("utf-8"))
        return path


class AttachTests(Fast):
    def test_attach_sends_image_parts_with_the_message(self):
        self.write("refs/jar.png", tiny_png())
        self.gw.script = {1: [assistant_text(1, "ok")]}
        snap = dl.tool_generate(self.client, "make it", None, 0, 1, 0.1, 0.2, False, attach=["refs/jar.png"])
        done = dl.tool_status(snap["job_id"], 30)
        self.assertEqual(done["state"], "no_files", done)
        items = self.gw.opened[0][1]["items"]
        self.assertEqual(items[0], {"type": "text", "text": "make it"})
        self.assertEqual(len(items), 2)
        part = items[1]
        self.assertEqual((part["type"], part["mime_type"], part["filename"]), ("image", "image/png", "jar.png"))
        self.assertEqual(base64.b64decode(part["data_base64"]), tiny_png())
        self.assertEqual(done["attached"][0]["name"], "jar.png")

    def test_no_attach_keeps_a_text_only_message(self):
        self.gw.script = {1: [assistant_text(1, "ok")]}
        snap = dl.tool_generate(self.client, "plain", None, 0, 1, 0.1, 0.2, False)
        dl.tool_status(snap["job_id"], 30)
        self.assertEqual(len(self.gw.opened[0][1]["items"]), 1)

    def test_pdf_goes_as_a_file_part(self):
        self.write("brief.pdf", b"%PDF-1.4 test")
        parts, info = dl.load_attachments(["brief.pdf"])
        self.assertEqual((parts[0]["type"], parts[0]["mime_type"]), ("file", "application/pdf"))

    def test_attach_rules(self):
        outside = os.path.join(self.tmp, "secret.png")
        with open(outside, "wb") as fh:
            fh.write(tiny_png())
        self.write("a/ok.png", tiny_png())
        self.write("a/tool.exe", b"MZ")
        bad = [outside, "../secret.png", "a/missing.png", "a/tool.exe", "C:/x.png", "", 5]
        for given in bad:
            with self.assertRaises(dl.MCPInputError, msg=repr(given)):
                dl.load_attachments([given])
        with self.assertRaises(dl.MCPInputError):
            dl.load_attachments(["a/ok.png"] * (dl.MAX_ATTACH_FILES + 1))
        with self.assertRaises(dl.MCPInputError):
            dl.load_attachments("a/ok.png")
        original = dl.MAX_ATTACH_BYTES
        dl.MAX_ATTACH_BYTES = 10
        try:
            with self.assertRaises(dl.MCPInputError):
                dl.load_attachments(["a/ok.png"])
        finally:
            dl.MAX_ATTACH_BYTES = original
        res = dl.tool_generate(self.client, "x", None, 0, 1, 0.1, 0.2, False, attach=["a/tool.exe"])
        self.assertFalse(res["ok"])
        self.assertEqual(self.gw.opened, [])                       # nothing was sent
        # last, because it is skipped where symlinks cannot be created: a link inside the root that leads outside
        symlink_or_skip(self, outside, os.path.join(self.root, "a", "link.png"))
        with self.assertRaises(dl.MCPInputError):
            dl.load_attachments(["a/link.png"])


class UploadSkipTests(Fast):
    REF = "workspace/user/media_library/image/ref.png"

    def script_reply_naming_the_reference(self):
        self.put(self.REF, 3000)
        self.gw.files["workspace/imagine_media/new.webp"] = BytesFile(real_webp())
        self.gw.script = {1: [assistant_text(1, f"Used the reference at {self.REF}."),
                              presentation_image(2, "workspace/imagine_media/new.webp")]}

    def test_reference_named_in_the_reply_is_not_taken_as_the_result(self):
        self.write("ref.png", tiny_png())
        self.script_reply_naming_the_reference()
        snap = dl.tool_generate(self.client, "make", None, 0, 1, 0.1, 0.3, False, save_as="result.webp", attach=["ref.png"])
        done = dl.tool_status(snap["job_id"], 60)
        self.assertEqual(done["state"], "done", done)
        self.assertEqual([os.path.basename(f["saved_to"]) for f in done["files"]], ["result.webp"])
        self.assertEqual(done["files"][0]["source"], "workspace/imagine_media/new.webp")

    def test_without_attachments_nothing_changes(self):
        self.script_reply_naming_the_reference()
        snap = dl.tool_generate(self.client, "make", None, 0, 1, 0.1, 0.3, False)
        done = dl.tool_status(snap["job_id"], 60)
        sources = [f["source"] for f in done["files"]]
        self.assertEqual(sources, [self.REF, "workspace/imagine_media/new.webp"])


class QueueTests(Fast):
    def test_default_still_refuses_a_busy_chat(self):
        dl._claim_scope("__main__", "other-job")
        try:
            self.gw.script = {1: [assistant_text(1, "hi")]}
            snap = dl.tool_generate(self.client, "x", None, 0, 1, 0.1, 0.2, False)
            done = dl.tool_status(snap["job_id"], 30)
            self.assertEqual(done["error"]["code"], "CHAT_BUSY")
            self.assertEqual(self.gw.opened, [])
        finally:
            dl._release_scope("__main__", "other-job")

    def test_queued_job_waits_then_runs(self):
        dl._claim_scope("__main__", "other-job")
        threading.Timer(0.4, dl._release_scope, ("__main__", "other-job")).start()
        self.gw.script = {1: [assistant_text(1, "hi")]}
        snap = dl.tool_generate(self.client, "x", None, 0, 1, 0.1, 0.2, False, queue_minutes=0.5)
        time.sleep(0.15)
        self.assertIn("queued", dl.tool_status(snap["job_id"], 0)["stage"])
        done = dl.tool_status(snap["job_id"], 60)
        self.assertEqual(done["state"], "no_files", done)               # it ran, Muse replied without a file
        self.assertGreater(done["queued_seconds"], 0.3)
        with open(dl.usage_log_file(), encoding="utf-8") as fh:
            rows = [json.loads(x) for x in fh]
        self.assertGreater(rows[-1]["seconds_queued"], 0.3)

    def test_queue_gives_up_after_its_time(self):
        dl._claim_scope("__main__", "other-job")
        try:
            snap = dl.tool_generate(self.client, "x", None, 0, 1, 0.1, 0.2, False, queue_minutes=0.01)
            done = dl.tool_status(snap["job_id"], 30)
            self.assertEqual(done["error"]["code"], "CHAT_BUSY")
        finally:
            dl._release_scope("__main__", "other-job")

    def test_global_cap(self):
        os.environ["MUSE_MAX_JOBS"] = "1"
        dl._claim_scope("some-other-chat", "other-job")
        try:
            snap = dl.tool_generate(self.client, "x", None, 0, 1, 0.1, 0.2, False)
            done = dl.tool_status(snap["job_id"], 30)
            self.assertEqual(done["error"]["code"], "QUEUE_FULL")
            self.assertEqual(self.gw.opened, [])
        finally:
            dl._release_scope("some-other-chat", "other-job")
        self.assertEqual(dl.max_jobs(), 1)
        os.environ["MUSE_MAX_JOBS"] = "junk"
        self.assertEqual(dl.max_jobs(), 3)

    def test_late_file_is_picked_up_by_the_last_look(self):
        self.put("workspace/imagine_media/late.webp", 5000)
        self.gw.script = {1: [assistant_text(1, "done"), presentation_image(2, "workspace/imagine_media/late.webp")]}
        job = dl._new_job("generate")
        handle = dl.GatewayHandle(self.client)
        dl._generate_job(job, handle, "x", None, 0.0001, 0.1, 0.1)      # no polling time at all: only the last look runs
        self.assertTrue(any(f.get("ok") for f in job["files"]), job["files"])
        self.assertEqual(os.path.basename(job["files"][0]["saved_to"]), "late.webp")

    def test_reply_is_read_again_after_the_files_are_in(self):
        self.put("workspace/imagine_media/r.webp", 5000)
        self.gw.script = {1: [assistant_text(1, "T3"), presentation_image(2, "workspace/imagine_media/r.webp")],
                          2: [assistant_text(3, "T3 take 1 — PASS 1152×2048")]}
        snap = dl.tool_generate(self.client, "x", None, 0, 1, 0, 0, False)     # settle 0: the job stops at the first poll that has the file
        snap = dl.tool_status(snap["job_id"], 60)
        self.assertEqual(snap["state"], "done", snap)
        self.assertEqual(snap["reply"]["text"], "T3 take 1 — PASS 1152×2048")

    def test_timeout_result_says_how_to_collect(self):
        job = dl._new_job("generate")
        handle = dl.GatewayHandle(self.client)
        dl._generate_job(job, handle, "x", None, 0.0001, 0.1, 0.1)
        dl._finish(job, job["state"]) if job["state"] == "running" else None
        self.assertEqual(job["state"], "timeout")
        self.assertEqual(job["collect"], {"thread": None, "since_seq": 0})


class ResilienceTests(Fast):
    WS_REFUSAL = "Failed to perform, curl: (22) Refused WebSocket upgrade: 400. See https://curl.se/libcurl/c/libcurl-errors.html"

    def flaky(self, error_for_call):
        """Make chat.history raise error_for_call(n) for the n-th call after the prompt was sent (None = pass)."""
        orig, state = self.gw.call_json, {"n": 0}

        def wrapper(method, *a, **k):
            if method == "chat.history" and self.gw.sent:
                state["n"] += 1
                err = error_for_call(state["n"])
                if err is not None:
                    raise err
            return orig(method, *a, **k)
        self.gw.call_json = wrapper
        return state

    def test_websocket_refusal_is_not_a_bad_request(self):
        from muse import GatewayError
        self.assertFalse(dl._is_bad_request(GatewayError(400, self.WS_REFUSAL)))
        self.assertTrue(dl._is_bad_request(GatewayError(400, "len too large")))
        self.assertFalse(dl._is_bad_request(GatewayError(429, "slow down")))

    def test_websocket_refusal_mid_job_is_retried(self):
        from muse import GatewayError
        self.put("workspace/imagine_media/a.webp", 5000)
        self.gw.script = {1: [assistant_text(1, "done"), presentation_image(2, "workspace/imagine_media/a.webp")]}
        state = self.flaky(lambda n: GatewayError(400, self.WS_REFUSAL) if n == 1 else None)
        snap = dl.tool_generate(self.client, "x", None, 0, 1, 0.1, 0.2, False)
        done = dl.tool_status(snap["job_id"], 60)
        self.assertEqual(done["state"], "done", done)
        self.assertTrue(done["files"][0]["ok"])
        self.assertGreaterEqual(state["n"], 2)

    def test_late_gateway_error_keeps_the_saved_file(self):
        self.put("workspace/imagine_media/a.webp", 5000)
        self.gw.script = {1: [assistant_text(1, "done"), presentation_image(2, "workspace/imagine_media/a.webp")]}
        self.flaky(lambda n: OSError("simulated drop") if n >= 2 else None)           # fails for good after the file is saved
        snap = dl.tool_generate(self.client, "x", None, 0, 1, 0.1, 0.2, False)
        done = dl.tool_status(snap["job_id"], 60)
        self.assertEqual(done["state"], "done", done)
        self.assertTrue(done["files"][0]["ok"])
        self.assertIn("stopped watching Muse early", done["warning"])

    def test_error_before_any_file_still_fails(self):
        self.flaky(lambda n: OSError("simulated drop"))
        snap = dl.tool_generate(self.client, "x", None, 0, 1, 0.1, 0.2, False)
        done = dl.tool_status(snap["job_id"], 60)
        self.assertEqual(done["state"], "failed", done)

    def test_parser_reads_real_muse_replies(self):
        real_clip = ("T1 take 1 — CONDITIONAL\nWhat's wrong: camera is static and there's no text/people, but the leaf doesn't just "
                     "sway gently — mid-clip it morphs, stretching into a pointed shape with a curved vein at ~1.0–2.5 s before "
                     "returning toward the keyframe oval. Verified duration: 5.0 s. Verified size: 704×1248, vertical 9:16. AAC audio "
                     "track present (very quiet, editor strips). Safe to use: 0.0–0.5 s and 4.0–5.0 s, where the shape is closest to "
                     "the keyframe; avoid the middle morph.\n\nSaved at: `workspace/imagine_media/x.mp4`")
        got = shots.parse_verdict(real_clip)
        self.assertEqual(got["verdict"], "CONDITIONAL")
        self.assertEqual(got["seconds"], 5.0)
        self.assertEqual(got["size"], "704x1248")
        self.assertEqual(got["use_windows"], [[0.0, 0.5], [4.0, 5.0]])       # the 1.0-2.5 s morph range must NOT be included
        self.assertEqual(got["use_window"], [4.0, 5.0])                        # the longest of the two
        real_key = "T1 take 2 — PASS\nNothing wrong — single green leaf. Size verified: 1152x2048, vertical 9:16."
        got = shots.parse_verdict(real_key)
        self.assertEqual((got["verdict"], got["size"]), ("PASS", "1152x2048"))
        self.assertNotIn("use_windows", got)
        old_style = shots.parse_verdict("**Y06 take 1 — PASS minor** [Certain]. 5.0 s verified, 704×1248. Use 1.5–3.0 s if needed")
        self.assertEqual((old_style["seconds"], old_style["use_windows"], old_style["minor"]), (5.0, [[1.5, 3.0]], True))
        self.assertEqual(shots.parse_verdict("no grade here")["verdict"], "UNKNOWN")

    def test_status_sums_muse_windows_unless_claude_set_one(self):
        m = {"schema": 1, "project": "p", "label": "P", "chat": "c", "stages": {"refs": {"approved": True}, "keyframes": {"approved": True}},
             "keyframes": {"K": {"id": "K", "planned_takes": 1, "takes": [{"take": 1, "state": "done", "selected": True, "muse_path": "w/k.webp"}]}},
             "clips": {"C": {"id": "C", "keyframe": "K", "planned_takes": 1, "takes": [
                 {"take": 1, "state": "done", "selected": True, "from_keyframe_take": 1,
                  "muse_verdict": {"verdict": "CONDITIONAL", "use_windows": [[0.0, 0.5], [4.0, 5.0]]}}]}},
             "audio": {}}
        os.makedirs(os.path.join(self.root, "stat"))
        shots._save(os.path.join(self.root, "stat"), m)
        self.assertEqual(shots.tool_shots_status("stat")["selected_usable_seconds"], 1.5)
        m["clips"]["C"]["takes"][0]["claude"] = {"verdict": "PASS", "usable": [4.0, 5.0]}
        shots._save(os.path.join(self.root, "stat"), m)
        self.assertEqual(shots.tool_shots_status("stat")["selected_usable_seconds"], 1.0)

    def test_message_asks_for_a_grade_and_keeps_the_aspect(self):
        m = {"label": "Proj", "project": "p"}
        kf = {"id": "K1", "prompt": "draw", "keyframe": None}
        text = shots.build_message(m, "keyframe", kf, 1, None, None, ["ref.png"], 1)
        self.assertIn("Attached reference image: ref.png", text)
        self.assertIn(shots.SIZE_LINE, text)
        self.assertIn("begin your reply with one line: 'K1 take 1 — PASS', 'CONDITIONAL' or 'FAIL'", text)
        plain = shots.build_message(m, "keyframe", kf, 1, None, None, [], 1)
        self.assertIn(shots.SIZE_LINE, plain)                      # the size is stated every time, attachment or not
        self.assertNotIn("Attached reference", plain)
        clip = shots.build_message(m, "clip", {"id": "C1", "prompt": "move", "keyframe": "K1"}, 1, None, "workspace/k.webp", [], 2)
        self.assertIn("the verified duration and size, and the part of the clip that is safe to use", clip)
        self.assertTrue(clip.rstrip().endswith("move"))


PROMPTS = """# Demo test v1 — demo ad — ALL PROMPTS

## STEP 1 — Keyframes (image, 9:16). Save as `keyframes\\K1.jpg`
### K1 — the stairs (no attachment)
```
STYLE: ink. SCENE: stairs.
```
### K2 — the knee (ATTACH `keyframes\\K1.jpg` for the same man)
```
STYLE: photo. SCENE: knee, as the attached image.
```

## STEP 2 — Clips (image to video, 9:16, 2 takes each). Start each clip from its keyframe.
### C1 (start frame `keyframes\\K1.jpg`)
```
ACTION: he breathes. AVOID: text.
```

## STEP 3 — Music (optional).
```
Calm koto.
```
"""


class ShotTests(Fast):
    def setUp(self):
        super().setUp()
        self.write("demo/PROMPTS.md", PROMPTS)
        self._seq = 100

    def run_shot(self, kind, sid, take=None, reply="**X — PASS minor** [Certain]. 5.0 s verified, 704×1248.",
                 media=None, **kw):
        """One shot run against the mock Muse; Muse replies and announces `media` (a workspace path)."""
        self._seq += 10
        s = self._seq
        self.gw.polls, self.gw.sent = 0, False
        events = [user_event(s, "request"), assistant_text(s + 1, reply)]
        if media:
            if kw.get("data") is not None:
                self.gw.files[media] = BytesFile(kw["data"])
            elif media.endswith(".mp4"):
                self.put(media, 70000)
            else:
                self.gw.files[media] = BytesFile(real_webp())
            events.append(video_event(s + 2, media) if media.endswith(".mp4") else presentation_image(s + 2, media))
        self.gw.script = {1: events}
        snap = shots.tool_shot_run(self.client, "demo", kind, sid, take, kw.get("fix"), kw.get("user_ok"), 0, 1,
                                   kw.get("queue", 0), kw.get("force", False))
        if snap.get("job_id") and snap.get("state") == "running":
            snap = dl.tool_status(snap["job_id"], 60) | {"shot": snap["shot"]}
        return snap

    def status(self):
        return shots.tool_shots_status("demo")

    def import_it(self):
        res = shots.tool_project_import("demo", "PROMPTS.md", None, None, False)
        self.assertTrue(res["ok"], res)
        return res

    def manifest(self):
        with open(os.path.join(self.root, "demo", "shots.json"), encoding="utf-8") as fh:
            return json.load(fh)

    def accept_keyframes(self):
        self.run_shot("keyframe", "K1", media="workspace/imagine_media/k1.webp")
        shots.tool_shot_review("demo", "keyframe", "K1", 1, "PASS", None, None, None, True)
        self.run_shot("keyframe", "K2", media="workspace/imagine_media/k2.webp")
        shots.tool_shot_review("demo", "keyframe", "K2", 1, "PASS", None, None, None, True)
        return shots.tool_stage_approve("demo", "keyframes", "looks good, go", True)

    # ---- import -----------------------------------------------------------------
    def test_import_reads_the_prompt_file(self):
        res = self.import_it()
        self.assertEqual(res["label"], "Demo test v1")
        self.assertEqual(res["shots"], {"refs": 0, "keyframes": 2, "clips": 1, "audio": 1})
        m = self.manifest()
        self.assertEqual(m["keyframes"]["K2"]["attach"], ["keyframes/K1.jpg"])
        self.assertEqual((m["clips"]["C1"]["keyframe"], m["clips"]["C1"]["planned_takes"]), ("K1", 2))
        self.assertEqual(m["chat"], "Demo test v1")
        for sub in ("refs", "keyframes", "clips", "voice"):
            self.assertTrue(os.path.isdir(os.path.join(self.root, "demo", sub)))
        again = shots.tool_project_import("demo", "PROMPTS.md", None, None, False)
        self.assertEqual(again["error"]["code"], "ALREADY_IMPORTED")
        self.assertTrue(shots.tool_project_import("demo", "PROMPTS.md", "Other label", "Other chat", True)["ok"])
        self.assertEqual(self.manifest()["chat"], "Other chat")

    def test_import_rejects_bad_files(self):
        self.write("demo/dup.md", "# T\n## STEP 1 — Keyframes\n### A\n```\nx\n```\n### A\n```\ny\n```\n")
        self.write("demo/empty.md", "# T\nnothing here\n")
        self.write("demo/noprompt.md", "# T\n## STEP 1 — Keyframes\n### A\ntext only\n")
        for name in ("dup.md", "empty.md", "noprompt.md", "missing.md", "../x.md"):
            res = shots.tool_project_import("demo", name, None, None, False)
            self.assertFalse(res["ok"], name)
        self.assertFalse(os.path.exists(os.path.join(self.root, "demo", "shots.json")))

    # ---- the gates ----------------------------------------------------------------
    def test_clips_wait_for_approved_keyframes(self):
        self.import_it()
        res = self.run_shot("clip", "C1", media="workspace/imagine_media/c1.mp4")
        self.assertEqual(res["error"]["code"], "STOP_KEYFRAMES")
        self.assertEqual(self.gw.opened, [])
        self.run_shot("keyframe", "K1", media="workspace/imagine_media/k1.webp")
        res = self.run_shot("clip", "C1", media="workspace/imagine_media/c1.mp4")
        self.assertEqual(res["error"]["code"], "STOP_KEYFRAMES")                 # a keyframe is made but nothing is approved
        res = shots.tool_stage_approve("demo", "keyframes", "yes", True)
        self.assertEqual(res["error"]["code"], "NOT_READY")                      # K1 not selected, K2 not made
        self.assertEqual(shots.tool_stage_approve("demo", "keyframes", "", True)["error"]["code"], "QUOTE_REQUIRED")

    def test_a_shot_attaching_a_keyframe_waits_for_it(self):
        self.import_it()
        self.run_shot("keyframe", "K1", media="workspace/imagine_media/k1.webp")
        res = self.run_shot("keyframe", "K2", media="workspace/imagine_media/k2.webp")
        self.assertEqual(res["error"]["code"], "WAITING_FOR_KEYFRAME")
        shots.tool_shot_review("demo", "keyframe", "K1", 1, "PASS", None, None, None, True)
        self.gw.opened.clear()
        res = self.run_shot("keyframe", "K2", media="workspace/imagine_media/k2.webp")
        self.assertEqual(res["state"], "done", res)
        items = self.gw.opened[0][1]["items"]
        self.assertEqual(items[1]["filename"], "K1.png")                          # the selected take's lossless file
        self.assertEqual(items[1]["type"], "image")
        self.assertIn("Attached reference image: K1.png", items[0]["text"])

    def test_refs_gate(self):
        self.write("demo/P2.md", "# R\n## STEP 1 — Keyframes\n### A — x (ATTACH `refs\\jar.png`)\n```\nuse jar\n```\n")
        self.write("demo/refs/jar.png", tiny_png())
        self.assertTrue(shots.tool_project_import("demo", "P2.md", None, None, False)["ok"])
        res = shots.tool_shot_run(self.client, "demo", "keyframe", "A", None, None, None, 0, 1, 0, False)
        self.assertEqual(res["error"]["code"], "STOP_REFS")
        self.assertTrue(shots.tool_stage_approve("demo", "refs", "refs are fine", True)["ok"])
        self.assertIn("Run keyframes", self.status()["next"])
        res = self.run_shot("keyframe", "A", media="workspace/imagine_media/a.webp")
        self.assertEqual(res["state"], "done", res)
        self.assertEqual(self.gw.opened[-1][1]["items"][1]["filename"], "jar.png")

    def test_bad_attach_paths_in_a_prompt_file(self):
        self.write("demo/P3.md", "# R\n## STEP 1 — Keyframes\n### A — x (ATTACH `..\\secret.png`)\n```\nx\n```\n")
        self.assertTrue(shots.tool_project_import("demo", "P3.md", None, None, False)["ok"])
        res = shots.tool_shot_run(self.client, "demo", "keyframe", "A", None, None, None, 0, 1, 0, False)
        self.assertEqual(res["error"]["code"], "ATTACH_BAD_PATH")

    # ---- a whole project ------------------------------------------------------------
    def test_full_flow_keyframes_clips_retake_and_status(self):
        self.import_it()
        res = self.run_shot("keyframe", "K1", media="workspace/imagine_media/k1.webp",
                            reply="**K1 — PASS** [Certain]. 704×1248 fine.")
        self.assertEqual(res["state"], "done", res)
        self.assertEqual(res["shot"]["take"], 1)
        method, body = self.gw.opened[0]
        self.assertEqual(method, "chat.stream")
        self.assertEqual(body["session_id"], "sess-1")                            # the named chat was created and used
        text = body["items"][0]["text"]
        self.assertTrue(text.startswith("Demo test v1, Step 1, keyframe K1, take 1 (image, vertical 9:16)."), text)
        self.assertIn("STYLE: ink. SCENE: stairs.", text)
        take = self.manifest()["keyframes"]["K1"]["takes"][0]
        self.assertEqual((take["state"], take["local"], take["muse_path"]),
                         ("done", "keyframes/K1.png", "workspace/imagine_media/k1.webp"))
        self.assertEqual(take["muse_verdict"]["verdict"], "PASS")
        self.assertTrue(os.path.isfile(take["original"]))                          # the byte-exact webp is kept
        self.assertTrue(take["original"].endswith("k1.webp"))
        self.assertIs(take["lossy"], False)
        self.assertGreaterEqual(take["seconds_total"], 0)

        res = self.run_shot("keyframe", "K1", take=1)
        self.assertEqual(res["error"]["code"], "TAKE_EXISTS")
        self.assertEqual(self.run_shot("keyframe", "K1")["error"]["code"], "FIX_REQUIRED")   # default take 2 is beyond the plan
        self.assertEqual(self.run_shot("keyframe", "K1", take=2)["error"]["code"], "FIX_REQUIRED")    # beyond planned = retake
        self.assertEqual(self.run_shot("keyframe", "K1", take=1, fix="x", force=True)["error"]["code"], "FIX_ONLY_FOR_RETAKES")

        rev = shots.tool_shot_review("demo", "keyframe", "K1", 1, "PASS", None, None, "frames fine", True)
        self.assertTrue(rev["selected"])
        self.assertEqual(self.run_shot("keyframe", "K2", media="workspace/imagine_media/k2.webp")["state"], "done")
        shots.tool_shot_review("demo", "keyframe", "K2", 1, "CONDITIONAL", None, None, None, True)
        appr = shots.tool_stage_approve("demo", "keyframes", "approved, go on", True)
        self.assertTrue(appr["ok"], appr)

        # clip take 1 and take 2 ------------------------------------------------------
        self.gw.opened.clear()
        res = self.run_shot("clip", "C1", media="workspace/imagine_media/c1.mp4",
                            reply="**C1 take 1 — PASS** [Certain]. 5.0 s verified, 704×1248. Use 0.0–3.0 s.")
        self.assertEqual(res["state"], "done", res)
        text = self.gw.opened[0][1]["items"][0]["text"]
        self.assertIn("Step 2, clip C1, take 1 (image to video, vertical 9:16). Start the clip from the keyframe image saved in "
                      "your workspace at workspace/imagine_media/k1.webp (this is keyframe K1).", text)
        self.assertIn("Use the shortest duration you offer (5 seconds if available).", text)
        self.assertEqual(os.path.basename(res["shot"]["planned_file"]), "C1.mp4")
        self.assertTrue(os.path.isfile(os.path.join(self.root, "demo", "clips", "C1.mp4")))
        res = self.run_shot("clip", "C1", media="workspace/imagine_media/c1b.mp4")
        self.assertEqual(res["shot"]["take"], 2)
        self.assertIn("take 2 (a fresh second take, image to video", self.gw.opened[-1][1]["items"][0]["text"])
        self.assertTrue(os.path.isfile(os.path.join(self.root, "demo", "clips", "C1_take2.mp4")))
        shots.tool_shot_review("demo", "clip", "C1", 1, "PASS", 0.0, 3.0, None, True)

        # retake rule ---------------------------------------------------------------------
        self.assertEqual(self.run_shot("clip", "C1", take=3)["error"]["code"], "FIX_REQUIRED")
        res = self.run_shot("clip", "C1", take=3, fix="keep the camera still", media="workspace/imagine_media/c1c.mp4")
        self.assertEqual(res["state"], "done", res)
        text = self.gw.opened[-1][1]["items"][0]["text"]
        self.assertIn("take 3 (a retake of take 2 with one fix", text)
        self.assertIn("FIX FOR THIS RETAKE (change only this, keep everything else as written): keep the camera still", text)
        self.assertTrue(self.manifest()["clips"]["C1"]["takes"][2]["retake"])
        res = self.run_shot("clip", "C1", take=4, fix="again")
        self.assertEqual(res["error"]["code"], "RETAKE_LIMIT")
        res = self.run_shot("clip", "C1", take=4, fix="again", user_ok="Shubh: one more try", media="workspace/imagine_media/c1d.mp4")
        self.assertEqual(res["state"], "done", res)
        self.assertEqual(self.manifest()["clips"]["C1"]["takes"][3]["user_ok"], "Shubh: one more try")

        # status ----------------------------------------------------------------------------
        st = self.status()
        self.assertTrue(st["ok"], st)
        clip = next(r for r in st["shots"] if r["kind"] == "clip")
        self.assertEqual(clip["selected_take"], 1)
        self.assertEqual(clip["retakes_used"], 2)
        self.assertEqual([t["take"] for t in clip["takes"]], [1, 2, 3, 4])
        self.assertEqual(clip["takes"][0]["muse"], "PASS")
        self.assertEqual(clip["takes"][0]["claude"], "PASS")
        self.assertEqual(clip["takes"][0]["usable"], [0.0, 3.0])
        self.assertEqual(st["selected_usable_seconds"], 3.0)
        self.assertEqual(st["next"], "All planned shots are made and selected.")
        self.assertEqual(self.run_shot("audio", "music")["error"]["code"], "NOT_SUPPORTED")

        # re-rolling the keyframe withdraws approval and marks the clip stale ----------------------
        res = self.run_shot("keyframe", "K1", take=2, fix="softer light", media="workspace/imagine_media/k1b.webp")
        self.assertEqual(res["state"], "done", res)
        rev = shots.tool_shot_review("demo", "keyframe", "K1", 2, "PASS", None, None, None, True)
        self.assertIn("keyframes_approval_revoked", rev)
        st = self.status()
        self.assertFalse(st["stages"]["keyframes"]["approved"])
        self.assertIn("stale", next(r for r in st["shots"] if r["kind"] == "clip"))
        self.assertEqual(self.run_shot("clip", "C1", take=2, force=True)["error"]["code"], "STOP_KEYFRAMES")

    def test_review_rules(self):
        self.import_it()
        self.run_shot("keyframe", "K1", media="workspace/imagine_media/k1.webp")
        bad = [("K1", 9, "PASS", None, None, None), ("K1", 1, "MAYBE", None, None, None), ("K1", 1, "PASS", 1.0, None, None),
               ("K1", 1, "PASS", 3.0, 1.0, None), ("K1", 1, "PASS", -1.0, 2.0, None), ("NOPE", 1, "PASS", None, None, None)]
        for sid, take, verdict, a, b, note in bad:
            res = shots.tool_shot_review("demo", "keyframe", sid, take, verdict, a, b, note, None)
            self.assertFalse(res["ok"], (sid, take, verdict))
        res = shots.tool_shot_review("demo", "keyframe", "K1", 1, "FAIL", None, None, "extra finger", True)
        self.assertEqual(res["error"]["code"], "CANNOT_SELECT_FAIL")
        res = shots.tool_shot_review("demo", "keyframe", "K1", 1, "fail", None, None, None, None)
        self.assertEqual(res["claude"]["verdict"], "FAIL")

    def test_busy_chat_leaves_no_take_behind(self):
        self.import_it()
        self.run_shot("keyframe", "K1", media="workspace/imagine_media/k1.webp")      # creates the chat
        dl._claim_scope("sess-1", "other-job")
        try:
            res = self.run_shot("keyframe", "K2", take=None)
        finally:
            dl._release_scope("sess-1", "other-job")
        self.assertEqual(res.get("error", {}).get("code") or res.get("state"), "WAITING_FOR_KEYFRAME")
        shots.tool_shot_review("demo", "keyframe", "K1", 1, "PASS", None, None, None, True)
        dl._claim_scope("sess-1", "other-job")
        try:
            res = self.run_shot("keyframe", "K2", media="workspace/imagine_media/k2.webp")
        finally:
            dl._release_scope("sess-1", "other-job")
        self.assertEqual(res["state"], "failed", res)
        self.assertEqual(res["error"]["code"], "CHAT_BUSY")
        self.assertEqual(self.manifest()["keyframes"]["K2"]["takes"], [])

    def test_failed_generation_is_recorded_and_can_be_repeated(self):
        self.import_it()
        res = self.run_shot("keyframe", "K1", reply="I could not make that")           # Muse replies, no file
        self.assertEqual(res["state"], "no_files", res)
        take = self.manifest()["keyframes"]["K1"]["takes"][0]
        self.assertEqual(take["state"], "no_files")
        self.assertEqual(take["muse_reply"], "I could not make that")
        again = self.run_shot("keyframe", "K1", take=1, media="workspace/imagine_media/k1.webp")   # a failed take number can be redone
        self.assertEqual(again["state"], "done", again)
        self.assertEqual(len(self.manifest()["keyframes"]["K1"]["takes"]), 1)

    def test_take_survives_a_late_gateway_error(self):
        self.import_it()
        calls = {"n": 0}
        orig = self.gw.call_json

        def wrapper(method, *a, **k):
            if method == "chat.history" and self.gw.sent:
                calls["n"] += 1
                if calls["n"] >= 2:
                    raise OSError("simulated drop")
            return orig(method, *a, **k)
        self.gw.call_json = wrapper
        res = self.run_shot("keyframe", "K1", media="workspace/imagine_media/k1.webp")
        self.assertEqual(res["state"], "done", res)
        take = self.manifest()["keyframes"]["K1"]["takes"][0]
        self.assertEqual(take["state"], "done")
        self.assertIn("stopped watching Muse early", take["warning"])
        self.assertNotIn("error", take)
        rev = shots.tool_shot_review("demo", "keyframe", "K1", 1, "PASS", None, None, None, True)
        self.assertTrue(rev["selected"], rev)                         # a take with a warning can still be reviewed and selected

    def test_tools_are_registered(self):
        class Fake:
            def __init__(self):
                self.names = []

            def tool(self):
                def deco(fn):
                    self.names.append(fn.__name__)
                    return fn
                return deco
        fake = Fake()
        shots.register_shots(fake, lambda: self.client)
        self.assertEqual(sorted(fake.names), ["muse_project_import", "muse_shot_recover", "muse_shot_review",
                                              "muse_shot_run", "muse_shots_status", "muse_stage_approve"])

MINI = """# Mini demo v9b — test — ALL PROMPTS FOR MUSE

## Before you start — attach these references
Put `refs\\jar.png` and `refs\\jar_open.png` in the project folder.

## STEP 0 — Character references (image, 9:16)
### `refs\\man.png`
```
A man in his fifties, plain light shirt, neutral wall.
```
### `refs\\woman.png`
```
A woman in her fifties, cardigan, neutral wall.
```

## STEP 1 — Keyframes (image, 9:16). Save as `keyframes\\K01.jpg` … `K04.jpg`
Every keyframe prompt already contains the phone look. Attach the refs named in each prompt.

### K01 — jar on the shelf (attach `refs\\jar.png`)
```
Jar on a shelf. Use the attached jar exactly.
```
### K02 — the man opens it (attach refs\\man.png and refs\\jar_open.png)
```
The man holds the open jar, as attached.
```
### K03 — the woman (Attach `refs\\woman.png`, `refs\\jar_open.png`)
```
The woman smiles at the open jar.
```
### K04 — end card
```
Plain end card with the price.
```

## STEP 2 — Clips (image to video, 9:16, 2 takes each). Start each from its keyframe and attach the same refs.
Save as `clips\\K01.mp4`, `K01_take2.mp4` … Every clip: footage from a handheld Android phone — small natural hand shake, NO zoom. NO speech, NO music. For every jar: it stays EXACTLY the reference jar.

### K01
```
ACTION: the jar is put down. AVOID: text.
```
### K02
```
ACTION: he tilts the jar. AVOID: text.
```
### K03
```
ACTION: she smiles. AVOID: text.
```
### K04
```
ACTION: the card holds still. AVOID: text.
```

## STEP 3 — Music (optional). Save as `voice\\music.mp3`
```
Calm koto.
```
"""

REAL_V9B = os.environ.get("MUSE_TEST_V9B_FILE", "")      # optional: path of a real ALL_PROMPTS_MUSE_vN.md; those tests skip without it


class ParserTests(unittest.TestCase):
    def test_attach_variants(self):
        text = ("# T\n## STEP 1 — Keyframes\n"
                "### A — x (ATTACH `refs\\a.png`)\n```\nx\n```\n"
                "### B — x (attach refs\\a.png)\n```\nx\n```\n"
                "### C — x (Attach `refs\\a.png` and `refs\\b.PNG`)\n```\nx\n```\n"
                "### D — x (attach refs\\a.png, refs\\b.png & keyframes\\A.jpg)\n```\nx\n```\n"
                "### E — x (attach refs\\a.png and refs\\a.png)\n```\nx\n```\n"
                "### F — nothing attached\n```\nx\n```\n")
        got = {s["id"]: s["attach"] for s in shots.parse_prompt_file(text)["shots"]}
        self.assertEqual(got["A"], ["refs/a.png"])
        self.assertEqual(got["B"], ["refs/a.png"])
        self.assertEqual(got["C"], ["refs/a.png", "refs/b.PNG"])
        self.assertEqual(got["D"], ["refs/a.png", "refs/b.png", "keyframes/A.jpg"])
        self.assertEqual(got["E"], ["refs/a.png"])
        self.assertEqual(got["F"], [])

    def test_mini_v9b(self):
        r = shots.parse_prompt_file(MINI)
        by = {(s["kind"], s["id"]): s for s in r["shots"]}
        self.assertEqual([s["id"] for s in r["shots"] if s["kind"] == "ref"], ["man", "woman"])
        self.assertEqual(by["keyframe", "K01"]["attach"], ["refs/jar.png"])
        self.assertEqual(by["keyframe", "K02"]["attach"], ["refs/man.png", "refs/jar_open.png"])
        self.assertEqual(by["keyframe", "K03"]["attach"], ["refs/woman.png", "refs/jar_open.png"])
        self.assertEqual(by["keyframe", "K04"]["attach"], [])
        # "attach the same refs": clips take their keyframe's refs, and K04 stays without any
        self.assertEqual(by["clip", "K02"]["attach"], ["refs/man.png", "refs/jar_open.png"])
        self.assertEqual(by["clip", "K04"]["attach"], [])
        self.assertEqual((by["clip", "K02"]["keyframe"], by["clip", "K02"]["planned_takes"]), ("K02", 2))
        pre = r["preambles"]["clip"]
        self.assertTrue(pre.startswith("Every clip: footage from a handheld Android phone"), pre)
        self.assertIn("NO zoom", pre)
        self.assertTrue(pre.endswith("the reference jar."), pre)
        self.assertNotIn("Save as", pre)                      # the 'Save as' sentence before the rules is not sent
        self.assertTrue(any(x.startswith("clip: Save as") for x in r["ignored_intros"]), r["ignored_intros"])
        self.assertNotIn("keyframe", r["preambles"])          # "Every keyframe prompt already contains..." is a note, not rules
        self.assertTrue(any(x.startswith("keyframe: Every keyframe prompt") for x in r["ignored_intros"]))
        self.assertEqual([s["id"] for s in r["shots"] if s["kind"] == "audio"], ["music"])

    def test_v5_style_rules_line(self):
        text = ("# T\n## STEP 2 — Clips (image to video, 9:16, 2 takes each)\nFor every clip: NO speech. Clip length: the SHORTEST.\n\n"
                "### Y00 (start frame `keyframes\\Y00.jpg`)\n```\nACTION: x\n```\n")
        r = shots.parse_prompt_file(text)
        self.assertEqual(r["preambles"]["clip"], "For every clip: NO speech. Clip length: the SHORTEST.")
        self.assertEqual(r["shots"][0]["keyframe"], "Y00")

    @unittest.skipUnless(os.path.isfile(REAL_V9B), "the real v9b prompt file is not on this machine")
    def test_real_v9b_file(self):
        with open(REAL_V9B, encoding="utf-8") as fh:
            r = shots.parse_prompt_file(fh.read())
        kinds = {}
        for s in r["shots"]:
            kinds.setdefault(s["kind"], []).append(s)
        self.assertEqual(sorted(s["id"] for s in kinds["ref"]), ["man", "woman"])
        self.assertEqual(len(kinds["keyframe"]), 16)
        self.assertEqual(len(kinds["clip"]), 16)
        no_attach = [s["id"] for s in kinds["keyframe"] if not s["attach"]]
        self.assertEqual(no_attach, ["K16"])
        by = {s["id"]: s for s in kinds["keyframe"]}
        self.assertEqual(by["K05"]["attach"], ["refs/jar.png", "refs/jar_open.png"])
        clips = {s["id"]: s for s in kinds["clip"]}
        self.assertEqual(clips["K06"]["attach"], by["K06"]["attach"])
        self.assertEqual([c["attach"] for c in kinds["clip"]], [k["attach"] for k in kinds["keyframe"]])
        pre = r["preambles"]["clip"]
        for phrase in ("handheld Android phone", "NO zoom", "stays EXACTLY the reference jar"):
            self.assertIn(phrase, pre)


class V9bFlowTests(Fast):
    """The importer and runner on a project shaped like the real v9b file (no Muse calls except the mocked ones)."""
    run_shot = ShotTests.run_shot
    status = ShotTests.status
    manifest = ShotTests.manifest

    def setUp(self):
        super().setUp()
        self.write("demo/PROMPTS.md", MINI)
        self._seq = 100

    def import_it(self):
        res = shots.tool_project_import("demo", "PROMPTS.md", None, None, False)
        self.assertTrue(res["ok"], res)
        return res

    def photos(self, *names):
        for n in names:
            self.write("demo/refs/" + n, tiny_png())

    def ready_up_to_keyframes(self):
        """Reference photos on disk, refs approved, K01-K04 made and selected."""
        self.photos("jar.png", "jar_open.png", "man.png", "woman.png")
        self.import_it()
        self.assertTrue(shots.tool_stage_approve("demo", "refs", "refs are fine", True)["ok"])
        for sid in ("K01", "K02", "K03", "K04"):
            res = self.run_shot("keyframe", sid, media=f"workspace/imagine_media/{sid.lower()}.webp")
            self.assertEqual(res["state"], "done", res)
            shots.tool_shot_review("demo", "keyframe", sid, 1, "PASS", None, None, None, True)
        return shots.tool_stage_approve("demo", "keyframes", "keyframes ok", True)

    def test_import_report(self):
        self.photos("jar.png")
        res = self.import_it()
        self.assertEqual(res["shots"], {"refs": 2, "keyframes": 4, "clips": 4, "audio": 1})
        self.assertIn("Android phone", res["shared_rules_added_to_every_shot"]["clip"])
        self.assertTrue(any("Every keyframe prompt" in x for x in res["intro_text_not_sent_to_muse"]))
        warn = " ".join(res["warnings"])
        self.assertIn("refs/jar_open.png", warn)              # not in the folder yet
        self.assertNotIn("refs/jar.png", warn)                 # present
        self.assertNotIn("refs/man.png", warn)                 # a reference this project makes itself
        self.assertIn("Step 0", res["next"])
        m = self.manifest()
        self.assertEqual(m["keyframes"]["K03"]["attach"], ["refs/woman.png", "refs/jar_open.png"])
        self.assertEqual(m["clips"]["K02"]["attach"], ["refs/man.png", "refs/jar_open.png"])
        self.assertIn("handheld Android phone", m["preamble"]["clip"])

    def test_prompts_that_mention_a_reference_but_attach_nothing_are_flagged(self):
        self.write("demo/P2.md", "# R\n## STEP 1 — Keyframes\n### A — x\n```\nMatch the reference jar.\n```\n")
        res = shots.tool_project_import("demo", "P2.md", None, None, False)
        self.assertTrue(any("keyframe A" in w for w in res["warnings"]), res)

    def test_step_zero_makes_the_refs_and_gates_everything_after(self):
        self.photos("jar.png", "jar_open.png")
        self.import_it()
        # with Step 0 in the project, no keyframe starts before the references are approved
        res = self.run_shot("keyframe", "K04", media="workspace/imagine_media/k04.webp")
        self.assertEqual(res["error"]["code"], "STOP_REFS")
        self.assertEqual(self.gw.opened, [])
        # a reference is made like any shot: Step 0 wording, size line, lossless file in refs/
        res = self.run_shot("ref", "man", media="workspace/imagine_media/man.webp")
        self.assertEqual(res["state"], "done", res)
        text = self.gw.opened[-1][1]["items"][0]["text"]
        self.assertIn("Step 0, character reference man, take 1", text)
        self.assertIn(shots.SIZE_LINE, text)
        self.assertIn("A man in his fifties", text)
        self.assertEqual(len(self.gw.opened[-1][1]["items"]), 1)            # no attachment on a Step 0 prompt
        self.assertTrue(os.path.isfile(os.path.join(self.root, "demo", "refs", "man.png")))
        self.assertEqual(self.manifest()["refs"]["man"]["takes"][0]["local"], "refs/man.png")
        self.assertIn("woman", self.status()["next"])
        # approval needs every reference reviewed and chosen
        self.assertEqual(shots.tool_stage_approve("demo", "refs", "ok", True)["error"]["code"], "NOT_READY")
        shots.tool_shot_review("demo", "ref", "man", 1, "PASS", None, None, None, True)
        self.assertEqual(self.run_shot("ref", "woman", media="workspace/imagine_media/woman.webp")["state"], "done")
        self.assertEqual(shots.tool_stage_approve("demo", "refs", "ok", True)["error"]["code"], "NOT_READY")
        self.assertIn("Review the character references", self.status()["next"])
        shots.tool_shot_review("demo", "ref", "woman", 1, "PASS", None, None, None, True)
        self.assertTrue(shots.tool_stage_approve("demo", "refs", "both refs look right", True)["ok"])
        # a keyframe that attaches the generated man gets the selected take's file
        self.gw.opened.clear()
        res = self.run_shot("keyframe", "K02", media="workspace/imagine_media/k02.webp")
        self.assertEqual(res["state"], "done", res)
        items = self.gw.opened[0][1]["items"]
        self.assertEqual([i.get("filename") for i in items[1:]], ["man.png", "jar_open.png"])
        self.assertIn("Attached reference images: man.png, jar_open.png", items[0]["text"])
        # choosing another take of a reference withdraws the approval
        res = self.run_shot("ref", "man", take=2, fix="older face", media="workspace/imagine_media/man2.webp")
        self.assertEqual(res["state"], "done", res)
        rev = shots.tool_shot_review("demo", "ref", "man", 2, "PASS", None, None, None, True)
        self.assertIn("refs_approval_revoked", rev)
        self.assertFalse(self.status()["stages"]["refs"]["approved"])
        self.assertEqual(self.run_shot("keyframe", "K01")["error"]["code"], "STOP_REFS")

    def test_a_reference_already_on_disk_stands_in(self):
        self.photos("jar.png", "jar_open.png", "man.png", "woman.png")
        res = self.import_it()
        self.assertNotIn("warnings", res)
        self.assertNotIn("Step 0", res["next"])              # the references exist, so Step 0 is not asked for
        self.assertIn("approved by the user", res["next"])
        self.assertTrue(shots.tool_stage_approve("demo", "refs", "use my files", True)["ok"])
        self.gw.opened.clear()
        self.assertEqual(self.run_shot("keyframe", "K02", media="workspace/imagine_media/k02.webp")["state"], "done")
        self.assertEqual([i.get("filename") for i in self.gw.opened[0][1]["items"][1:]], ["man.png", "jar_open.png"])

    def test_every_keyframe_message_states_the_size(self):
        self.photos("jar.png", "jar_open.png", "man.png", "woman.png")
        self.import_it()
        shots.tool_stage_approve("demo", "refs", "ok", True)
        for sid in ("K01", "K04"):                              # one with a reference, one with none
            self.assertEqual(self.run_shot("keyframe", sid, media=f"workspace/imagine_media/{sid}.webp")["state"], "done")
            self.assertIn(shots.SIZE_LINE, self.gw.opened[-1][1]["items"][0]["text"])

    def test_clip_gets_the_step_rules_and_its_keyframes_refs(self):
        res = self.ready_up_to_keyframes()
        self.assertTrue(res["ok"], res)
        self.gw.opened.clear()
        res = self.run_shot("clip", "K02", media="workspace/imagine_media/c02.mp4")
        self.assertEqual(res["state"], "done", res)
        items = self.gw.opened[0][1]["items"]
        text = items[0]["text"]
        self.assertEqual([i.get("filename") for i in items[1:]], ["man.png", "jar_open.png"])    # refs, never the keyframe image
        self.assertIn("Attached reference images: man.png, jar_open.png", text)
        rules = self.manifest()["preamble"]["clip"]
        body = text.split("\n\n", 1)[1]
        self.assertEqual(body, rules + "\n\nACTION: he tilts the jar. AVOID: text." + dl.DELIVERY_NOTE)    # rules, prompt, delivery note
        self.assertIn("NO zoom", body)
        self.assertIn("workspace/imagine_media/k02.webp", text)                                    # still starts from the keyframe
        # the keyframe step has no shared rules, so its prompts go as written
        self.gw.opened.clear()
        self.run_shot("keyframe", "K01", take=1, force=True, media="workspace/imagine_media/k01b.webp")
        self.assertTrue(self.gw.opened[0][1]["items"][0]["text"].endswith("Jar on a shelf. Use the attached jar exactly." + dl.DELIVERY_NOTE))

    def test_remaking_a_take_keeps_the_clean_name(self):
        self.ready_up_to_keyframes()
        folder = os.path.join(self.root, "demo", "keyframes")
        self.assertTrue(os.path.isfile(os.path.join(folder, "K01.png")))
        with open(os.path.join(folder, "K01.png"), "rb") as fh:
            old_bytes = fh.read()
        res = self.run_shot("keyframe", "K01", take=1, force=True, media="workspace/imagine_media/k01-again.webp")
        self.assertEqual(res["state"], "done", res)
        self.assertEqual(sorted(f for f in os.listdir(folder) if f.endswith(".png") and f.startswith("K01")), ["K01.png"])
        kept = os.listdir(os.path.join(folder, "_superseded"))
        self.assertEqual(len(kept), 1, kept)                                  # the old file is moved aside, not deleted
        self.assertTrue(kept[0].startswith("K01.") and kept[0].endswith(".png"))
        self.assertEqual(self.manifest()["keyframes"]["K01"]["takes"][0]["local"], "keyframes/K01.png")
        self.assertEqual(res["files"][0]["saved_to"], os.path.join(folder, "K01.png"))
        self.assertTrue(old_bytes)
        # a stray file left at the clean name by an earlier failed attempt is moved aside the same way
        self.run_shot("keyframe", "K03", take=2, fix="warmer", media="workspace/imagine_media/k03t2.webp")
        m = self.manifest()
        take2 = m["keyframes"]["K03"]["takes"][1]
        self.assertEqual(take2["local"], "keyframes/K03_take2.png")
        stray_take = {**take2, "state": "failed"}
        stray_take.pop("local")
        m["keyframes"]["K03"]["takes"][1] = stray_take
        shots._save(os.path.join(self.root, "demo"), m)
        res = self.run_shot("keyframe", "K03", take=2, fix="warmer", media="workspace/imagine_media/k03t2b.webp")
        self.assertEqual(res["state"], "done", res)
        self.assertEqual(sorted(f for f in os.listdir(folder) if f.startswith("K03")), ["K03.png", "K03_take2.png"])
        self.assertEqual(self.manifest()["keyframes"]["K03"]["takes"][1]["local"], "keyframes/K03_take2.png")

    def test_a_remake_that_produces_nothing_leaves_the_old_file(self):
        self.ready_up_to_keyframes()
        folder = os.path.join(self.root, "demo", "keyframes")
        res = self.run_shot("keyframe", "K01", take=1, force=True, reply="I could not make that")
        self.assertEqual(res["state"], "no_files", res)
        self.assertTrue(os.path.isfile(os.path.join(folder, "K01.png")))
        self.assertFalse(os.path.exists(os.path.join(folder, "_superseded")))



def _box(kind, payload=b""):
    return (8 + len(payload)).to_bytes(4, "big") + kind + payload


def tiny_mp4(seconds=5, width=704, height=1248, audio=True):
    """A header-only MP4 (no real frames): enough for the header probe."""
    def trak(handler):
        tkhd = bytes(4 + 4 + 4 + 4 + 4 + 4 + 8 + 2 + 2 + 2 + 2 + 36) + (width << 16).to_bytes(4, "big") + (height << 16).to_bytes(4, "big")
        hdlr = bytes(8) + handler + bytes(12) + b"x\0"
        return _box(b"trak", _box(b"tkhd", tkhd) + _box(b"mdia", _box(b"hdlr", hdlr)))
    mvhd = bytes(4 + 4 + 4) + (1000).to_bytes(4, "big") + (seconds * 1000).to_bytes(4, "big") + bytes(80)
    moov = _box(b"moov", _box(b"mvhd", mvhd) + trak(b"vide") + (trak(b"soun") if audio else b""))
    return _box(b"ftyp", b"isom" + bytes(8)) + _box(b"mdat", bytes(2000)) + moov


class FailedTakeTests(Fast):
    run_shot = ShotTests.run_shot
    status = ShotTests.status
    manifest = ShotTests.manifest
    import_it = ShotTests.import_it
    accept_keyframes = ShotTests.accept_keyframes

    def setUp(self):
        super().setUp()
        self.write("demo/PROMPTS.md", PROMPTS)
        self._seq = 100

    def test_probe_reads_length_size_and_audio(self):
        path = os.path.join(self.tmp, "a.mp4")
        with open(path, "wb") as fh:
            fh.write(tiny_mp4(5, 704, 1248, True))
        self.assertEqual(shots.probe_mp4(path), {"audio": True, "seconds": 5.0, "size": "704x1248"})
        with open(path, "wb") as fh:
            fh.write(tiny_mp4(3, 640, 360, False))
        self.assertEqual(shots.probe_mp4(path), {"audio": False, "seconds": 3.0, "size": "640x360"})
        with open(path, "wb") as fh:
            fh.write(b"not a video at all")
        self.assertIsNone(shots.probe_mp4(path))
        self.assertIsNone(shots.probe_mp4(os.path.join(self.tmp, "missing.mp4")))

    def test_clip_length_is_measured_from_the_file_and_checked_against_muse(self):
        self.import_it()
        self.accept_keyframes()
        res = self.run_shot("clip", "C1", media="workspace/imagine_media/c1.mp4", data=tiny_mp4(5),
                            reply="**C1 take 1 — PASS** 10.0 s verified, 704×1248.")
        self.assertEqual(res["state"], "done", res)
        take = self.manifest()["clips"]["C1"]["takes"][0]
        self.assertEqual(take["measured"], {"audio": True, "seconds": 5.0, "size": "704x1248"})
        self.assertIn("Muse said 10 s but the file is 5 s", take["warning"])
        row = next(r for r in self.status()["shots"] if r["kind"] == "clip")["takes"][0]
        self.assertEqual(row["measured"]["seconds"], 5.0)

    def test_a_take_with_no_file_does_not_use_up_a_take(self):
        self.import_it()
        res = self.run_shot("keyframe", "K1", reply="working on it")                      # Muse answers, no file
        self.assertEqual(res["state"], "no_files", res)
        self.assertIn("muse_shot_recover", res["note"])
        # the shot has one planned take; re-running must be take 1 again, not a retake that needs fix=
        res = self.run_shot("keyframe", "K1", media="workspace/imagine_media/k1.webp")
        self.assertEqual(res["state"], "done", res)
        self.assertEqual(res["shot"]["take"], 1)
        self.assertFalse(res["shot"]["retake"])
        takes = self.manifest()["keyframes"]["K1"]["takes"]
        self.assertEqual([t["take"] for t in takes], [1])
        self.assertEqual(takes[0]["earlier_attempts"][0]["state"], "no_files")

    def test_empty_takes_do_not_count_as_planned_takes_or_retakes(self):
        self.import_it()
        self.accept_keyframes()
        self.assertEqual(self.run_shot("clip", "C1", reply="still working")["state"], "no_files")        # take 1: nothing
        res = self.run_shot("clip", "C1", media="workspace/imagine_media/c1.mp4")
        self.assertEqual((res["state"], res["shot"]["take"]), ("done", 1), res)
        res = self.run_shot("clip", "C1", media="workspace/imagine_media/c1b.mp4")
        self.assertEqual((res["state"], res["shot"]["take"]), ("done", 2), res)
        self.assertEqual(self.run_shot("clip", "C1")["error"]["code"], "FIX_REQUIRED")                   # take 3 really is a retake
        self.assertEqual(self.run_shot("clip", "C1", take=3, fix="calmer", reply="no file")["state"], "no_files")
        self.assertEqual(self.status()["shots"][2]["retakes_used"], 0)                                   # an empty retake is not used up
        res = self.run_shot("clip", "C1", take=3, fix="calmer", media="workspace/imagine_media/c1c.mp4")
        self.assertEqual(res["state"], "done", res)
        res = self.run_shot("clip", "C1", take=4, fix="again")
        self.assertEqual(res["error"]["code"], "RETAKE_LIMIT")                                           # only the real retake counted

    def test_an_empty_retake_does_not_use_the_retake_allowance(self):
        self.import_it()
        self.assertEqual(self.run_shot("keyframe", "K1", media="workspace/imagine_media/k1.webp")["state"], "done")
        self.assertEqual(self.run_shot("keyframe", "K1", take=2, fix="warmer", reply="nothing yet")["state"], "no_files")
        res = self.run_shot("keyframe", "K1", take=3, fix="warmer", media="workspace/imagine_media/k1c.webp")
        self.assertEqual(res["state"], "done", res)                           # no RETAKE_LIMIT: the empty retake was not a real one
        res = self.run_shot("keyframe", "K1", take=4, fix="again")
        self.assertEqual(res["error"]["code"], "RETAKE_LIMIT")                # now one real retake exists

    def test_recover_pulls_in_the_late_file(self):
        self.import_it()
        res = self.run_shot("keyframe", "K1", reply="working on it")
        self.assertEqual(res["state"], "no_files", res)
        take = self.manifest()["keyframes"]["K1"]["takes"][0]
        self.assertTrue(take["session_id"] and take["baseline_seq"] is not None)
        row = self.status()["shots"][0]["takes"][0]
        self.assertIn("muse_shot_recover", row["can_recover"])
        self.assertIn("muse_shot_recover", self.status()["next"])
        # Muse finishes after the take ended
        self.gw.files["workspace/imagine_media/late.webp"] = BytesFile(real_webp())
        self.gw.events += [assistant_text(150, "**K1 take 1 — PASS** [Certain]. 1152×2048 verified."),
                           presentation_image(151, "workspace/imagine_media/late.webp")]
        res = shots.tool_shot_recover(self.client, "demo", "keyframe", "K1", None, 0)
        self.assertTrue(res.get("job_id"), res)
        res = dl.tool_status(res["job_id"], 60)
        self.assertEqual(res["state"], "done", res)
        take = self.manifest()["keyframes"]["K1"]["takes"][0]
        self.assertEqual((take["state"], take["local"], take["muse_path"]), ("done", "keyframes/K1.png", "workspace/imagine_media/late.webp"))
        self.assertTrue(os.path.isfile(os.path.join(self.root, "demo", "keyframes", "K1.png")))
        self.assertTrue(take["recovered"])
        self.assertIn("recovered", take["warning"])
        self.assertEqual(take["muse_verdict"]["verdict"], "PASS")
        self.assertEqual(take["earlier_attempts"][0]["state"], "no_files")
        self.assertGreater(take["seconds_until_recovered"], 0)
        row = self.status()["shots"][0]["takes"][0]
        self.assertEqual(row["seconds"], take["seconds_until_recovered"])        # not the stale timer from before the timeout
        self.assertIn("recovering", row["seconds_note"])
        self.assertEqual(len(self.manifest()["keyframes"]["K1"]["takes"]), 1)
        self.assertEqual(self.gw.opened.__len__(), 1)                                      # recovery sent nothing to Muse
        self.assertEqual(shots.tool_shot_recover(self.client, "demo", "keyframe", "K1", None, 0)["error"]["code"], "NOTHING_TO_RECOVER")
        self.assertEqual(shots.tool_shot_recover(self.client, "demo", "keyframe", "K1", 1, 0)["error"]["code"], "NOT_RECOVERABLE")
        self.assertTrue(shots.tool_shot_review("demo", "keyframe", "K1", 1, "PASS", None, None, None, True)["selected"])

    def test_recover_with_nothing_new_leaves_the_take_recoverable(self):
        self.import_it()
        self.run_shot("keyframe", "K1", reply="working on it")
        res = shots.tool_shot_recover(self.client, "demo", "keyframe", "K1", None, 0, 0)          # watch_minutes=0: look once
        res = dl.tool_status(res["job_id"], 60)
        self.assertEqual(res["state"], "no_files", res)
        take = self.manifest()["keyframes"]["K1"]["takes"][0]
        self.assertEqual(take["state"], "no_files")
        self.assertEqual(take["muse_reply"], "working on it")                              # an empty recovery keeps the earlier reply
        self.assertTrue(take["session_id"] and take["baseline_seq"] is not None)
        self.assertEqual(self.run_shot("keyframe", "K1", media="workspace/imagine_media/k1.webp")["state"], "done")   # and can still be re-run

    def test_recover_never_takes_another_shots_file(self):
        self.write("demo/P2.md", "# R\n## STEP 1 — Keyframes\n### A\n```\na\n```\n### B\n```\nb\n```\n")
        self.assertTrue(shots.tool_project_import("demo", "P2.md", None, None, False)["ok"])
        self.assertEqual(self.run_shot("keyframe", "A", reply="working on A")["state"], "no_files")
        self.assertEqual(self.run_shot("keyframe", "B", reply="working on B")["state"], "no_files")    # sent after A, same chat
        # B's file lands late, after B was sent
        self.gw.files["workspace/imagine_media/b-late.webp"] = BytesFile(real_webp())
        self.gw.events += [assistant_text(900, "**B take 1 — PASS** fine"), presentation_image(901, "workspace/imagine_media/b-late.webp")]
        res = dl.tool_status(shots.tool_shot_recover(self.client, "demo", "keyframe", "A", None, 0, 0)["job_id"], 60)
        self.assertEqual(res["state"], "no_files", res)                       # that file belongs to B, not A
        self.assertEqual(self.manifest()["keyframes"]["A"]["takes"][0]["state"], "no_files")
        res = dl.tool_status(shots.tool_shot_recover(self.client, "demo", "keyframe", "B", None, 0)["job_id"], 60)
        self.assertEqual(res["state"], "done", res)
        self.assertEqual(self.manifest()["keyframes"]["B"]["takes"][0]["local"], "keyframes/B.png")

    def test_recover_keeps_watching_until_the_file_appears(self):
        self.import_it()
        self.run_shot("keyframe", "K1", reply="working on it")
        self.gw.files["workspace/imagine_media/late.webp"] = BytesFile(real_webp())
        self.gw.script = {self.gw.polls + 5: [assistant_text(150, "**K1 take 1 — PASS** 1152×2048"),
                                              presentation_image(151, "workspace/imagine_media/late.webp")]}
        res = shots.tool_shot_recover(self.client, "demo", "keyframe", "K1", None, 0, 0.5)         # nothing there yet at the first look
        self.assertEqual(res["state"], "running", res)
        self.assertIn(self.manifest()["keyframes"]["K1"]["takes"][0]["state"], ("starting", "running"))
        again = shots.tool_shot_run(self.client, "demo", "keyframe", "K1", 1, None, None, 0, 1, 0, False)
        self.assertEqual(again["error"]["code"], "TAKE_EXISTS")                                  # nobody re-runs it while it is watched
        res = dl.tool_status(res["job_id"], 60)
        self.assertEqual(res["state"], "done", res)
        take = self.manifest()["keyframes"]["K1"]["takes"][0]
        self.assertEqual((take["state"], take["local"], take["muse_verdict"]["verdict"]), ("done", "keyframes/K1.png", "PASS"))

    def test_recover_gives_up_when_the_watch_time_is_over(self):
        self.import_it()
        self.run_shot("keyframe", "K1", reply="working on it")
        res = shots.tool_shot_recover(self.client, "demo", "keyframe", "K1", None, 0, 0.02)       # 1.2 s of watching
        res = dl.tool_status(res["job_id"], 60)
        self.assertEqual(res["state"], "no_files", res)
        self.assertIn("watch time", res["note"])
        self.assertEqual(self.manifest()["keyframes"]["K1"]["takes"][0]["state"], "no_files")
        self.assertEqual(self.run_shot("keyframe", "K1", media="workspace/imagine_media/k1.webp")["state"], "done")

    def test_recover_waits_for_the_verdict_line_after_the_file(self):
        self.import_it()
        shots.VERDICT_GRACE_SECONDS = 5.0
        self.run_shot("keyframe", "K1", reply="working on it")
        self.gw.files["workspace/imagine_media/late.webp"] = BytesFile(real_webp())
        base = self.gw.polls
        self.gw.script = {base + 2: [assistant_text(150, "K1"), presentation_image(151, "workspace/imagine_media/late.webp")],
                          base + 9: [assistant_text(152, "**K1 take 1 — CONDITIONAL** [Likely]. 1152×2048 verified.")]}
        res = dl.tool_status(shots.tool_shot_recover(self.client, "demo", "keyframe", "K1", None, 0, 0.5)["job_id"], 60)
        self.assertEqual(res["state"], "done", res)
        take = self.manifest()["keyframes"]["K1"]["takes"][0]
        self.assertEqual(take["muse_verdict"]["verdict"], "CONDITIONAL", take["muse_reply"])

    def test_waits_for_the_verdict_line_after_the_file(self):
        self.import_it()
        shots.VERDICT_GRACE_SECONDS = 5.0
        self.gw.polls, self.gw.sent = 0, False
        self.gw.files["workspace/imagine_media/k1.webp"] = BytesFile(real_webp())
        self.gw.script = {1: [user_event(201, "request"), assistant_text(202, "K1"),
                              presentation_image(203, "workspace/imagine_media/k1.webp")],
                          9: [assistant_text(204, "**K1 take 1 — PASS** [Certain]. 1152×2048 verified.")]}
        snap = shots.tool_shot_run(self.client, "demo", "keyframe", "K1", None, None, None, 0, 1, 0, False)
        snap = dl.tool_status(snap["job_id"], 60)
        self.assertEqual(snap["state"], "done", snap)
        take = self.manifest()["keyframes"]["K1"]["takes"][0]
        self.assertEqual(take["muse_verdict"]["verdict"], "PASS", take["muse_reply"])      # not the interim line "K1"
        self.assertIn("1152×2048", take["muse_reply"])

    def _run_scripted(self, script):
        """One keyframe take against a scripted chat; returns (finished snapshot, seconds it took, the take's manifest entry)."""
        self.gw.polls, self.gw.sent = 0, False
        self.gw.files["workspace/imagine_media/k1.webp"] = BytesFile(real_webp())
        self.gw.script = script
        started = time.monotonic()
        snap = shots.tool_shot_run(self.client, "demo", "keyframe", "K1", None, None, None, 0, 1, 0, False)
        snap = dl.tool_status(snap["job_id"], 60)
        return snap, time.monotonic() - started, self.manifest()["keyframes"]["K1"]["takes"][0]

    def test_verdict_line_before_the_file_is_kept_and_not_waited_for(self):
        """The real Muse posts the verdict first, then the file, then 'Saved to: ...'. The last line must not hide the verdict,
        and the job must not sit out the whole grace waiting for a line that has already arrived."""
        self.import_it()
        shots.VERDICT_GRACE_SECONDS = 8.0
        snap, took, take = self._run_scripted({1: [
            user_event(201, "request"),
            assistant_text(202, "**K1 take 1 — CONDITIONAL** [Likely]. Gel is too thick. 1152×2048 verified."),
            presentation_image(203, "workspace/imagine_media/k1.webp"),
            assistant_text(204, "Saved to: workspace/imagine_media/k1.webp")]})
        self.assertEqual(snap["state"], "done", snap)
        self.assertEqual(take["muse_verdict"]["verdict"], "CONDITIONAL", take["muse_reply"])
        self.assertIn("too thick", take["muse_reply"])
        self.assertLess(took, 4.0, "waited for a verdict that was already in the chat")
        self.assertIn("CONDITIONAL", snap["reply"]["text"])

    def test_a_verdict_still_being_written_when_the_file_lands_is_read_again(self):
        """Muse writes a long reply in place: the first look can hold only its first words. The verdict word is enough to end the
        wait, but the reasons and the size behind it must be the finished text, not the first words of it."""
        self.import_it()
        shots.VERDICT_GRACE_SECONDS = 8.0
        snap, took, take = self._run_scripted({
            1: [user_event(201, "request"),
                assistant_text(202, "**K1 take 1 — CONDITIONAL** [Likely]. Gel is too"),
                presentation_image(203, "workspace/imagine_media/k1.webp")],
            2: [assistant_text(202, "**K1 take 1 — CONDITIONAL** [Likely]. Gel is too thick, stays on the skin. 1152×2048 verified.")]})
        self.assertEqual(snap["state"], "done", snap)
        self.assertEqual(take["muse_verdict"]["verdict"], "CONDITIONAL", take["muse_reply"])
        self.assertIn("stays on the skin", take["muse_reply"])
        self.assertIn("1152×2048", take["muse_reply"])
        self.assertIn("stays on the skin", snap["reply"]["text"])

    def test_a_reply_that_does_not_grow_is_not_taken_twice(self):
        self.import_it()
        shots.VERDICT_GRACE_SECONDS = 8.0
        snap, took, take = self._run_scripted({
            1: [user_event(201, "request"),
                assistant_text(202, "**K1 take 1 — PASS** [Certain]. 1152×2048 verified."),
                presentation_image(203, "workspace/imagine_media/k1.webp")],
            2: [assistant_text(202, "**K1 take 1 — PASS** [Certain]. 1152×2048 verified.")]})
        self.assertEqual(snap["state"], "done", snap)
        self.assertEqual(take["muse_verdict"]["verdict"], "PASS")
        self.assertEqual(take["muse_reply"].count("1152×2048"), 1)

    def test_no_verdict_line_at_all_still_ends_after_the_grace(self):
        self.import_it()
        shots.VERDICT_GRACE_SECONDS = 1.0
        snap, took, take = self._run_scripted({1: [
            user_event(201, "request"),
            presentation_image(203, "workspace/imagine_media/k1.webp"),
            assistant_text(204, "Saved to: workspace/imagine_media/k1.webp")]})
        self.assertEqual(snap["state"], "done", snap)
        self.assertEqual(take["muse_verdict"]["verdict"], "UNKNOWN")
        self.assertGreaterEqual(took, 0.9, "should have waited the grace for a verdict that never came")

    def test_a_later_verdict_replaces_an_earlier_one_only_if_it_is_a_verdict(self):
        self.import_it()
        shots.VERDICT_GRACE_SECONDS = 8.0
        snap, took, take = self._run_scripted({1: [
            user_event(201, "request"),
            assistant_text(202, "**K1 take 1 — PASS** [Certain]. 1152×2048 verified."),
            presentation_image(203, "workspace/imagine_media/k1.webp"),
            assistant_text(204, "Saved to: workspace/imagine_media/k1.webp"),
            assistant_text(205, "Anything else you want me to change?")]})
        self.assertEqual(snap["state"], "done", snap)
        self.assertEqual(take["muse_verdict"]["verdict"], "PASS", take["muse_reply"])

    def test_old_manifests_without_session_info_say_so(self):
        self.import_it()
        m = self.manifest()
        m["keyframes"]["K1"]["takes"] = [{"take": 1, "state": "timeout"}]
        shots._save(os.path.join(self.root, "demo"), m)
        self.assertEqual(shots.tool_shot_recover(self.client, "demo", "keyframe", "K1", None, 0)["error"]["code"], "NO_RECOVERY_INFO")
        self.assertEqual(self.manifest()["keyframes"]["K1"]["takes"][0]["state"], "timeout")      # nothing changed



def _color(kind, sid, take):
    h = hashlib.md5(f"{kind}:{sid}:{take}".encode()).digest()
    return (h[0], h[1], h[2])


class MuseSimulator:
    """Answers every chat.stream like the real Muse: the verdict line first, then the file, then a "Saved to:" line. One reply
    per message, in arrival order. Records what each message carried and how many were being answered at once."""
    PATTERN = re.compile(r"(Step 0, character reference|Step 1, keyframe|Step 2, clip) (\S+), take (\d+)")
    KIND = {"Step 0, character reference": "ref", "Step 1, keyframe": "keyframe", "Step 2, clip": "clip"}

    def __init__(self, gw, base_seq=5000, step=0.03):
        self.gw, self.seq, self.step = gw, base_seq, step
        self.lock = threading.Lock()
        self.messages = []
        self.active = self.max_active = 0
        original = gw._open

        def opened(method, body=None):
            out = original(method, body)
            items = (body or {}).get("items") or [{}]
            text = items[0].get("text", "")
            hit = self.PATTERN.search(text)
            if hit:
                kind, sid, take = self.KIND[hit.group(1)], hit.group(2), int(hit.group(3))
                with self.lock:
                    self.active += 1
                    self.max_active = max(self.max_active, self.active)
                    self.seq += 1
                    gw.events.append(user_event(self.seq, "request"))
                self.messages.append({"kind": kind, "sid": sid, "take": take, "text": text,
                                      "attached": [i.get("filename") for i in items[1:]]})
                threading.Thread(target=self.answer, args=(kind, sid, take), daemon=True).start()
            return out
        gw._open = opened

    def _add(self, make):
        with self.lock:
            self.seq += 1
            self.gw.events.append(make(self.seq))

    def answer(self, kind, sid, take):
        try:
            import io as _io
            from PIL import Image
            if kind == "clip":
                path, data = f"workspace/imagine_media/{sid}_t{take}.mp4", tiny_mp4(5) + f"MARK:{sid}:{take}".encode()
                event = lambda s: video_event(s, path)
                verdict = f"**{sid} take {take} — PASS** [Certain]. 5.0 s verified, 704×1248. Safe to use: 0.0–4.0 s."
            else:
                buf = _io.BytesIO()
                Image.new("RGB", (64, 114), _color(kind, sid, take)).save(buf, "WEBP", lossless=True)
                path, data = f"workspace/imagine_media/{sid}_t{take}.webp", buf.getvalue()
                event = lambda s: presentation_image(s, path)
                verdict = f"**{sid} take {take} — PASS** [Certain]. 1152×2048 verified."
            self.gw.files[path] = BytesFile(data)
            self._add(lambda s: assistant_text(s, verdict))
            time.sleep(self.step)
            self._add(event)
            time.sleep(self.step)
            self._add(lambda s: assistant_text(s, f"Saved to: {path}"))
        finally:
            with self.lock:
                self.active -= 1


def big_prompts(keyframes=16):
    """A project shaped like v9b: 2 generated refs, N keyframes attaching jar/man/woman refs, N clips x 2 takes, music."""
    attach = ["(attach `refs\\jar.png`)", "(attach refs\\man.png and refs\\jar_open.png)", "(Attach `refs\\woman.png`, `refs\\jar_open.png`)"]
    out = ["# Load demo v9z — load test — ALL PROMPTS FOR MUSE", "",
           "## STEP 0 — Character references (image, 9:16)",
           "### `refs\\man.png`", "```", "A man in his fifties.", "```",
           "### `refs\\woman.png`", "```", "A woman in her fifties.", "```", "",
           "## STEP 1 — Keyframes (image, 9:16)", "Every keyframe prompt already contains the phone look. Attach the refs named in each prompt.", ""]
    for i in range(1, keyframes + 1):
        out += [f"### K{i:02d} — scene {i} {attach[i % 3] if i != keyframes else ''}", "```", f"SCENE {i}.", "```"]
    out += ["", "## STEP 2 — Clips (image to video, 9:16, 2 takes each). Start each from its keyframe and attach the same refs.",
            "Save as `clips\\K01.mp4` … Every clip: handheld Android phone look, NO zoom. NO speech, NO music.", ""]
    for i in range(1, keyframes + 1):
        out += [f"### K{i:02d}", "```", f"ACTION {i}.", "```"]
    out += ["", "## STEP 3 — Music (optional)", "```", "Calm koto.", "```", ""]
    return "\n".join(out)


class StaleMentionTests(unittest.TestCase):
    def test_a_text_line_naming_an_earlier_file_is_ignored_but_a_media_item_is_not(self):
        a, b = "workspace/imagine_media/A.mp4", "workspace/imagine_media/B.mp4"
        text_a = assistant_text(10, "Saved to: " + a)
        text_b = assistant_text(11, "Saved to: " + b)
        self.assertEqual(dl.extract_media_paths([text_a, text_b], 0, (), None), [a, b])               # nothing earlier: both count
        self.assertEqual(dl.extract_media_paths([text_a, text_b], 0, (), {a}), [b])                    # the earlier file's line does not
        self.assertEqual(dl.extract_media_paths([text_a, video_event(12, a)], 0, (), {a}), [a])        # but Muse making it again does


class FullProjectTests(Fast):
    """A whole ad (2 refs + 16 keyframes + 32 clip takes) through the mock Muse, with every run fired at once."""

    def setUp(self):
        super().setUp()
        self.sim = MuseSimulator(self.gw)

    def fire(self, project, specs, queue=10):
        """specs: [(kind, sid, take)] all started at the same moment, like several tool calls arriving together."""
        results = {}

        def one(spec):
            kind, sid, take = spec
            snap = shots.tool_shot_run(self.client, project, kind, sid, take, None, None, 0, 5, queue, False)
            if snap.get("job_id"):
                snap = dl.tool_status(snap["job_id"], 120)
            results[spec] = snap
        threads = [threading.Thread(target=one, args=(s,)) for s in specs]
        for th in threads:
            th.start()
        for th in threads:
            th.join(180)
        self.assertEqual(len(results), len(specs), "some runs never returned")
        return results

    def manifest_of(self, project):
        with open(os.path.join(self.root, project, "shots.json"), encoding="utf-8") as fh:
            return json.load(fh)

    def whole_project(self, prompt_text, rule_marker, project="load"):
        from PIL import Image
        self.write(f"{project}/PROMPTS.md", prompt_text)
        for name in ("jar.png", "jar_open.png"):
            self.write(f"{project}/refs/{name}", tiny_png())
        res = shots.tool_project_import(project, "PROMPTS.md", None, None, False)
        self.assertTrue(res["ok"], res)
        self.assertNotIn("warnings", res)
        m = self.manifest_of(project)
        refs, kfs, clips = list(m["refs"]), list(m["keyframes"]), list(m["clips"])
        self.assertEqual((len(refs), len(kfs), len(clips)), (2, 16, 16))
        folder = os.path.join(self.root, project)

        def check_images(kind, ids, subdir):
            got = self.manifest_of(project)[shots.KIND_KEY[kind]]
            for sid in ids:
                take = got[sid]["takes"][0]
                self.assertEqual((take["state"], take["local"]), ("done", f"{subdir}/{sid}.png"), (sid, take))
                self.assertEqual(take["muse_verdict"]["verdict"], "PASS", (sid, take["muse_reply"]))
                with Image.open(os.path.join(folder, subdir, sid + ".png")) as im:
                    self.assertEqual(im.convert("RGB").getpixel((3, 3)), _color(kind, sid, 1), f"{sid} got another shot's image")
            names = sorted(os.listdir(os.path.join(folder, subdir)))
            self.assertEqual(names, sorted(f"{sid}.png" for sid in ids) if subdir != "refs" else sorted(
                [f"{sid}.png" for sid in ids] + ["jar.png", "jar_open.png"]), names)     # no -1 names, no leftovers

        # Step 0 ---------------------------------------------------------------------------------
        done = self.fire(project, [("ref", sid, 1) for sid in refs])
        self.assertTrue(all(r["state"] == "done" for r in done.values()), done)
        check_images("ref", refs, "refs")
        for sid in refs:
            self.assertTrue(shots.tool_shot_review(project, "ref", sid, 1, "PASS", None, None, None, True)["selected"])
        self.assertTrue(shots.tool_stage_approve(project, "refs", "refs look right (test)", True)["ok"])

        # Step 1: 16 keyframes at once ------------------------------------------------------------------
        before = len(self.sim.messages)
        done = self.fire(project, [("keyframe", sid, 1) for sid in kfs])
        bad = {k: v.get("error") or v.get("state") for k, v in done.items() if v.get("state") != "done"}
        self.assertEqual(bad, {})
        check_images("keyframe", kfs, "keyframes")
        sent = {x["sid"]: x for x in self.sim.messages[before:] if x["kind"] == "keyframe"}
        self.assertEqual(len(sent), 16)
        for sid, spec in m["keyframes"].items():
            want = [os.path.basename(a) for a in spec["attach"]]
            self.assertEqual(sent[sid]["attached"], want, sid)                              # every keyframe got exactly its refs
            self.assertIn(shots.SIZE_LINE, sent[sid]["text"])
        for sid in kfs:
            self.assertTrue(shots.tool_shot_review(project, "keyframe", sid, 1, "PASS", None, None, None, True)["selected"])
        self.assertTrue(shots.tool_stage_approve(project, "keyframes", "keyframes fine (test)", True)["ok"])

        # Step 2: 32 clip takes, first all take 1, then all take 2 -------------------------------------------------
        for take in (1, 2):
            before = len(self.sim.messages)
            done = self.fire(project, [("clip", sid, take) for sid in clips])
            bad = {k: v.get("error") or v.get("state") for k, v in done.items() if v.get("state") != "done"}
            self.assertEqual(bad, {}, take)
            sent = {x["sid"]: x for x in self.sim.messages[before:] if x["kind"] == "clip"}
            self.assertEqual(len(sent), 16)
            for sid in clips:
                self.assertIn(rule_marker, sent[sid]["text"])                                       # the step's shared rules, every clip
                self.assertEqual(sent[sid]["attached"], [os.path.basename(a) for a in m["clips"][sid]["attach"]], sid)
        for sid in clips:
            self.assertEqual(shots.tool_shot_review(project, "clip", sid, 1, "PASS", None, None, None, True)["selected"], True)
        names = sorted(os.listdir(os.path.join(folder, "clips")))
        self.assertEqual(names, sorted([f"{sid}.mp4" for sid in clips] + [f"{sid}_take2.mp4" for sid in clips]), names)
        final = self.manifest_of(project)
        for sid in clips:
            for take in (1, 2):
                spec = final["clips"][sid]["takes"][take - 1]
                path = os.path.join(folder, spec["local"])
                with open(path, "rb") as fh:
                    self.assertTrue(fh.read().endswith(f"MARK:{sid}:{take}".encode()), f"{sid} take {take} holds another clip's file")
                self.assertEqual(spec["measured"]["seconds"], 5.0)
                self.assertEqual(spec["muse_verdict"]["verdict"], "PASS")

        # the whole thing -----------------------------------------------------------------------------------------------
        st = shots.tool_shots_status(project)
        self.assertEqual(st["next"], "All planned shots are made and selected.")
        self.assertEqual(st["selected_usable_seconds"], 64.0)                    # 16 clips x Muse's 0.0-4.0 s window
        self.assertEqual(len(self.gw.sessions), 1, self.gw.sessions)             # one chat for the project, under load
        self.assertEqual(self.sim.max_active, 1, "two requests were in flight in the same chat")
        self.assertEqual(len(self.sim.messages), 2 + 16 + 32)
        self.assertEqual(len({t["session_id"] for sec in ("refs", "keyframes", "clips") for s in final[sec].values() for t in s["takes"]}), 1)
        self.assertFalse(any(n.endswith((".part", ".conv")) for _, _, fs in os.walk(folder) for n in fs))

    def test_a_late_saved_to_line_is_not_taken_as_the_next_shots_file(self):
        """Muse's "Saved to:" line for one shot can land after the next shot has been sent (found when a macOS CI run saved
        K14's clip twice). The line names a file the first shot already has: the second shot must not save it as its own.
        Before 0.3.6 woman.png held the man's image."""
        from PIL import Image
        project = "late"
        original_add = self.sim._add

        def late(make):
            if "Saved to:" in json.dumps(make(0)):
                self._sleep(0.3)          # later than a take's settle time (0.1 s here): the next take is already waiting
            original_add(make)
        self.sim._add = late
        self.write(f"{project}/PROMPTS.md", big_prompts(2))
        for name in ("jar.png", "jar_open.png"):
            self.write(f"{project}/refs/{name}", tiny_png())
        self.assertTrue(shots.tool_project_import(project, "PROMPTS.md", None, None, False)["ok"])
        refs = list(self.manifest_of(project)["refs"])
        done = self.fire(project, [("ref", sid, 1) for sid in refs])
        self.assertTrue(all(r["state"] == "done" for r in done.values()), done)
        folder = os.path.join(self.root, project)
        for sid in refs:
            take = self.manifest_of(project)["refs"][sid]["takes"][0]
            self.assertEqual(take["local"], f"refs/{sid}.png")
            with Image.open(os.path.join(folder, "refs", sid + ".png")) as im:
                self.assertEqual(im.convert("RGB").getpixel((3, 3)), _color("ref", sid, 1), f"{sid} got another shot's image")
        self.assertEqual(sorted(os.listdir(os.path.join(folder, "refs"))),
                         sorted([f"{sid}.png" for sid in refs] + ["jar.png", "jar_open.png"]))      # no "_2" copies

    def test_whole_ad_synthetic(self):
        self.whole_project(big_prompts(16), "Every clip: handheld Android phone look")

    @unittest.skipUnless(os.path.isfile(REAL_V9B), "the real v9b prompt file is not on this machine")
    def test_whole_ad_real_v9b_file(self):
        with open(REAL_V9B, encoding="utf-8") as fh:
            self.whole_project(fh.read(), "Every clip: footage from a handheld Android phone")

    def test_without_queue_minutes_the_extra_calls_are_refused_and_leave_nothing_behind(self):
        self.write("busy/PROMPTS.md", big_prompts(4))
        for name in ("jar.png", "jar_open.png", "man.png", "woman.png"):
            self.write(f"busy/refs/{name}", tiny_png())
        self.assertTrue(shots.tool_project_import("busy", "PROMPTS.md", None, None, False)["ok"])
        shots.tool_stage_approve("busy", "refs", "supplied (test)", True)
        done = self.fire("busy", [("keyframe", f"K0{i}", 1) for i in range(1, 5)], queue=0)
        ok = [k for k, v in done.items() if v.get("state") == "done"]
        refused = [k for k, v in done.items() if v.get("error", {}).get("code") == "CHAT_BUSY"]
        self.assertGreaterEqual(len(ok), 1)
        self.assertEqual(len(ok) + len(refused), 4, {k: (v.get("state"), v.get("error")) for k, v in done.items()})
        m = self.manifest_of("busy")["keyframes"]
        self.assertEqual(sorted(sid for sid, s in m.items() if s["takes"]), sorted(k[1] for k in ok))       # refused runs left no take
        self.assertEqual(self.sim.max_active, 1)



class SlowSerialMuse(MuseSimulator):
    """A Muse that handles one request at a time and is slow on the first: its file arrives after the sender gave up."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.n, self.gates = 0, []

    def answer(self, kind, sid, take):
        wait = lambda s: threading.Event().wait(s)             # real time: the Fast tests cap time.sleep
        with self.lock:
            idx = self.n
            self.n += 1
            self.gates.append(threading.Event())
        try:
            if idx:
                self.gates[idx - 1].wait(30)
            delay = 0.8 if idx == 0 else 0.03
            self._add(lambda s: assistant_text(s, sid))
            wait(delay)
            import io as _io
            from PIL import Image
            buf = _io.BytesIO()
            Image.new("RGB", (64, 114), (10 + idx * 100, 20, 30)).save(buf, "WEBP", lossless=True)
            path = f"workspace/imagine_media/{sid}_attempt{idx + 1}.webp"
            self.gw.files[path] = BytesFile(buf.getvalue())
            self._add(lambda s: presentation_image(s, path))
            wait(delay)
            self._add(lambda s: assistant_text(s, f"**{sid} take {take} — PASS** [Certain]. 1152×2048 verified. Saved {path}"))
        finally:
            with self.lock:
                self.active -= 1
            self.gates[idx].set()


class LateFileGuardTests(Fast):
    run_shot = ShotTests.run_shot
    status = ShotTests.status
    manifest = ShotTests.manifest
    import_it = ShotTests.import_it

    def setUp(self):
        super().setUp()
        self.write("demo/PROMPTS.md", PROMPTS)
        self._seq = 100
        shots.LATE_FILE_WINDOW_SECONDS = 180.0

    def pixel(self, rel):
        from PIL import Image
        with Image.open(os.path.join(self.root, "demo", rel)) as im:
            return im.convert("RGB").getpixel((3, 3))

    def test_rerun_right_after_an_empty_take_is_held_back_and_sends_nothing(self):
        self.import_it()
        self.assertEqual(self.run_shot("keyframe", "K1", reply="working on it")["state"], "no_files")
        sent = len(self.gw.opened)
        before = self.manifest()
        res = self.run_shot("keyframe", "K1", media="workspace/imagine_media/k1.webp")
        self.assertEqual(res["error"]["code"], "LATE_FILE_POSSIBLE", res)
        self.assertIn("muse_shot_recover", res["error"]["message"])
        self.assertIn("force=true", res["error"]["message"])
        self.assertEqual(len(self.gw.opened), sent)                       # nothing went to Muse
        self.assertEqual(self.manifest()["keyframes"], before["keyframes"])          # and the take is still recoverable
        self.assertIn("muse_shot_recover", self.status()["next"])

    def test_force_makes_it_again_anyway(self):
        self.import_it()
        self.run_shot("keyframe", "K1", reply="working on it")
        res = self.run_shot("keyframe", "K1", media="workspace/imagine_media/k1.webp", force=True)
        self.assertEqual((res["state"], res["shot"]["take"]), ("done", 1), res)

    def test_rerun_is_allowed_once_the_window_has_passed(self):
        self.import_it()
        self.run_shot("keyframe", "K1", reply="working on it")
        shots.LATE_FILE_WINDOW_SECONDS = 0.2
        threading.Event().wait(0.3)
        res = self.run_shot("keyframe", "K1", media="workspace/imagine_media/k1.webp")
        self.assertEqual(res["state"], "done", res)

    def test_rerun_is_allowed_after_recover_watched_the_chat_and_found_nothing(self):
        self.import_it()
        self.run_shot("keyframe", "K1", reply="working on it")
        self.assertEqual(self.run_shot("keyframe", "K1")["error"]["code"], "LATE_FILE_POSSIBLE")
        res = shots.tool_shot_recover(self.client, "demo", "keyframe", "K1", None, 0, 0)
        self.assertEqual(dl.tool_status(res["job_id"], 60)["state"], "no_files")
        take = self.manifest()["keyframes"]["K1"]["takes"][0]
        self.assertTrue(take.get("recover_checked_at"), take)
        res = self.run_shot("keyframe", "K1", media="workspace/imagine_media/k1.webp")
        self.assertEqual(res["state"], "done", res)

    def test_a_take_with_no_saved_chat_position_is_not_held_back(self):
        self.import_it()
        m = self.manifest()
        m["keyframes"]["K1"]["takes"] = [{"take": 1, "state": "timeout", "finished_at": shots._now()}]
        with open(os.path.join(self.root, "demo", "shots.json"), "w", encoding="utf-8") as fh:
            json.dump(m, fh)
        res = self.run_shot("keyframe", "K1", media="workspace/imagine_media/k1.webp")
        self.assertEqual(res["state"], "done", res)

    def test_the_late_file_goes_to_its_own_take_and_the_rerun_cannot_steal_it(self):
        """The probe that found the bug: attempt 1's file arrives after the sender gave up, while Muse is still on its queue."""
        sim = SlowSerialMuse(self.gw)
        self.import_it()
        first = shots.tool_shot_run(self.client, "demo", "keyframe", "K1", None, None, None, 0, 1, 0, False)
        first = dl.tool_status(first["job_id"], 60) if first.get("state") == "running" else first
        self.assertEqual(first["state"], "no_files", first)
        self.assertIn("muse_shot_recover", first["note"])
        self.assertNotIn("free to re-run", first["note"])
        again = shots.tool_shot_run(self.client, "demo", "keyframe", "K1", None, None, None, 0, 1, 0, False)
        self.assertEqual(again["error"]["code"], "LATE_FILE_POSSIBLE", again)                # the old behaviour stole the file here
        res = shots.tool_shot_recover(self.client, "demo", "keyframe", "K1", None, 0, 0.1)    # watch 6 s: Muse delivers in ~1 s
        self.assertEqual(dl.tool_status(res["job_id"], 60)["state"], "done")
        take = self.manifest()["keyframes"]["K1"]["takes"][0]
        self.assertEqual((take["state"], take["local"], take["recovered"]), ("done", "keyframes/K1.png", True))
        self.assertEqual(take["muse_path"], "workspace/imagine_media/K1_attempt1.webp")
        self.assertEqual(self.pixel("keyframes/K1.png"), (10, 20, 30))                    # attempt 1's own file
        self.assertEqual(len(sim.messages), 1)                                               # nothing else was sent: no orphan
        self.assertEqual(sorted(os.listdir(os.path.join(self.root, "demo", "keyframes"))), ["K1.png"])



class InterruptedTakeTests(Fast):
    """A take left 'running' by a server stop used to refuse every run and every recover. It is now called interrupted."""
    run_shot = ShotTests.run_shot
    status = ShotTests.status
    manifest = ShotTests.manifest
    import_it = ShotTests.import_it

    OLD = "2026-01-01T00:00:00+00:00"

    def setUp(self):
        super().setUp()
        self.write("demo/PROMPTS.md", PROMPTS)
        self._seq = 100
        shots.LATE_FILE_WINDOW_SECONDS = 180.0

    def set_takes(self, takes):
        m = self.manifest()
        m["keyframes"]["K1"]["takes"] = takes
        with open(os.path.join(self.root, "demo", "shots.json"), "w", encoding="utf-8") as fh:
            json.dump(m, fh)

    def test_a_cut_off_take_becomes_a_timeout_and_the_shot_can_run_again(self):
        self.import_it()
        self.set_takes([{"take": 1, "state": "running", "job_id": "dead-job", "at": self.OLD}])
        row = self.status()["shots"][0]["takes"][0]
        self.assertEqual((row["state"], row.get("interrupted")), ("timeout", True), row)
        take = self.manifest()["keyframes"]["K1"]["takes"][0]
        self.assertEqual((take["state"], take["orphaned"]), ("timeout", True))
        self.assertIn("interrupted", take["error"])
        res = self.run_shot("keyframe", "K1", media="workspace/imagine_media/k1.webp")        # no force=true needed any more
        self.assertEqual((res["state"], res["shot"]["take"]), ("done", 1), res)

    def test_run_alone_clears_a_cut_off_take_without_a_status_call_first(self):
        self.import_it()
        self.set_takes([{"take": 1, "state": "running", "job_id": "dead-job", "at": self.OLD}])
        res = self.run_shot("keyframe", "K1", media="workspace/imagine_media/k1.webp")
        self.assertEqual(res["state"], "done", res)
        self.assertEqual(self.manifest()["keyframes"]["K1"]["takes"][0]["earlier_attempts"][0]["state"], "timeout")

    def test_a_take_that_just_started_is_left_alone(self):
        self.import_it()
        self.set_takes([{"take": 1, "state": "running", "job_id": "other", "at": shots._now()}])
        res = self.run_shot("keyframe", "K1", take=1, media="workspace/imagine_media/k1.webp")
        self.assertEqual(res["error"]["code"], "TAKE_EXISTS", res)
        self.assertEqual(self.run_shot("keyframe", "K1")["error"]["code"], "FIX_REQUIRED")      # by default the next number is a retake
        self.assertEqual(self.manifest()["keyframes"]["K1"]["takes"][0]["state"], "running")

    def test_a_job_that_is_still_running_here_is_never_reaped(self):
        self.import_it()
        dl._JOBS["live-job"] = {"job_id": "live-job", "state": "running", "_started": 0}
        try:
            self.set_takes([{"take": 1, "state": "running", "job_id": "live-job", "at": self.OLD}])
            res = self.run_shot("keyframe", "K1", take=1, media="workspace/imagine_media/k1.webp")
            self.assertEqual(res["error"]["code"], "TAKE_EXISTS", res)
            self.assertEqual(self.status()["shots"][0]["takes"][0]["state"], "running")
        finally:
            dl._JOBS.pop("live-job", None)

    def test_a_take_this_server_is_starting_is_never_reaped(self):
        self.import_it()
        self.set_takes([{"take": 1, "state": "starting", "at": self.OLD}])
        shots._STARTING.add((os.path.join(self.root, "demo"), "keyframe", "K1", 1))
        try:
            self.assertEqual(self.status()["shots"][0]["takes"][0]["state"], "starting")
        finally:
            shots._STARTING.clear()
        self.assertEqual(self.status()["shots"][0]["takes"][0]["state"], "timeout")      # once nothing is starting it, it is cut off

    def test_the_chat_position_is_saved_before_the_message_is_sent(self):
        self.import_it()
        seen = []
        real = shots._record_baseline

        def spy(ctx, job, baseline):
            seen.append((len(self.gw.opened), baseline))      # how many messages had gone out when the position was saved
            return real(ctx, job, baseline)
        shots._record_baseline = spy
        try:
            res = self.run_shot("keyframe", "K1", media="workspace/imagine_media/k1.webp")
        finally:
            shots._record_baseline = real
        self.assertEqual(res["state"], "done", res)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][0], 0, seen)                  # saved first, sent second
        take = self.manifest()["keyframes"]["K1"]["takes"][0]
        self.assertTrue(take["session_id"] and take["baseline_seq"] == seen[0][1])

    def test_record_baseline_only_touches_its_own_running_take(self):
        self.import_it()
        self.set_takes([{"take": 1, "state": "running", "job_id": "mine", "at": shots._now()},
                        {"take": 2, "state": "running", "job_id": "other", "at": shots._now()}])
        ctx = {"pdir": os.path.join(self.root, "demo"), "kind": "keyframe", "sid": "K1", "take": 1, "session_id": "s-1"}
        shots._record_baseline(ctx, {"job_id": "mine"}, 42)
        takes = self.manifest()["keyframes"]["K1"]["takes"]
        self.assertEqual((takes[0].get("baseline_seq"), takes[0].get("session_id")), (42, "s-1"))
        self.assertNotIn("baseline_seq", takes[1])

    def test_a_cut_off_take_with_a_saved_position_is_recovered_from_the_chat(self):
        self.import_it()
        self.assertEqual(self.run_shot("keyframe", "K1", reply="working on it")["state"], "no_files")
        take = self.manifest()["keyframes"]["K1"]["takes"][0]
        self.set_takes([{"take": 1, "state": "running", "job_id": "dead-job", "at": self.OLD,
                         "session_id": take["session_id"], "baseline_seq": take["baseline_seq"]}])
        row = self.status()["shots"][0]["takes"][0]
        self.assertEqual((row["state"], row.get("interrupted")), ("timeout", True))
        self.assertIn("muse_shot_recover", row["can_recover"])
        self.assertIn("muse_shot_recover", self.status()["next"])
        again = self.run_shot("keyframe", "K1", media="workspace/imagine_media/k1.webp")
        self.assertEqual(again["error"]["code"], "LATE_FILE_POSSIBLE", again)            # recover first: the file may be in the chat
        self.gw.files["workspace/imagine_media/late.webp"] = BytesFile(real_webp())
        self.gw.events += [assistant_text(150, "**K1 take 1 — PASS** [Certain]. 1152×2048 verified."),
                           presentation_image(151, "workspace/imagine_media/late.webp")]
        res = shots.tool_shot_recover(self.client, "demo", "keyframe", "K1", None, 0)
        self.assertTrue(res.get("job_id"), res)
        self.assertEqual(dl.tool_status(res["job_id"], 60)["state"], "done")
        take = self.manifest()["keyframes"]["K1"]["takes"][0]
        self.assertEqual((take["state"], take["local"], take["recovered"]), ("done", "keyframes/K1.png", True))
        self.assertNotIn("orphaned", take)
        self.assertNotIn("interrupted", self.status()["shots"][0]["takes"][0])

    def test_a_cut_off_take_without_a_saved_position_says_what_to_do(self):
        self.import_it()
        self.set_takes([{"take": 1, "state": "running", "job_id": "dead-job", "at": self.OLD}])
        res = shots.tool_shot_recover(self.client, "demo", "keyframe", "K1", None, 0)
        self.assertEqual(res["error"]["code"], "NO_RECOVERY_INFO", res)
        self.assertIn("muse_collect", res["error"]["message"])

    def test_finished_takes_are_never_touched(self):
        self.import_it()
        before = [{"take": 1, "state": "done", "at": self.OLD, "local": "keyframes/K1.png"},
                  {"take": 2, "state": "failed", "at": self.OLD}]
        self.set_takes(before)
        self.status()
        self.assertEqual(self.manifest()["keyframes"]["K1"]["takes"], before)


if __name__ == "__main__":
    unittest.main(verbosity=2)
