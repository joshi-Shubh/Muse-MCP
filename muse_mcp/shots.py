"""Project shot runner for the Muse MCP (plan items 3, 4, 6 and 7).

One `shots.json` per project folder records every shot and every take: the prompt, the
Muse workspace path, the local file, Muse's own verdict, Claude's frame-check verdict, the
usable seconds, and how long it took. On top of that:

* the prompt sender builds the message for each shot and take with the wording that is
  already proven in Muse's history (and attaches reference images),
* the QA gate reads Muse's PASS / CONDITIONAL / FAIL, records Claude's own verdict, and
  refuses to run clips before the keyframes are approved,
* the retake rule: a take beyond the planned ones needs a fix line, and after one retake
  the next one needs the user's own words (user_ok).

Nothing here talks to Muse except through the existing generate job, so every Muse request
still goes through the same chat guard, queue, timing log and download code.
"""
from __future__ import annotations

import copy
import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import accounts
from . import download as dl
from .client import MCPInputError, _error

SCHEMA = 1
KIND_DIR = {"ref": "refs", "keyframe": "keyframes", "clip": "clips", "audio": "voice"}
KIND_KEY = {"ref": "refs", "keyframe": "keyframes", "clip": "clips", "audio": "audio"}
KIND_EXT = {"ref": ".png", "keyframe": ".png", "clip": ".mp4"}
IMAGE_KINDS = ("ref", "keyframe")        # kinds Muse answers with an image (saved as lossless PNG)
VERDICTS = ("PASS", "CONDITIONAL", "FAIL")
RETAKE_LIMIT = 1
SETTLE_SECONDS = 25.0     # a take ends this long after its last file
IDLE_SECONDS = 240.0      # ... or this long after Muse replies without any file
STAGES = ("refs", "keyframes")
LIVE_STATES = ("done", "running", "starting")           # takes that use up a take number
RECOVERABLE = ("timeout", "no_files", "failed")         # takes with no file: the number is free again, the file may still come
VERDICT_GRACE_SECONDS = 120.0                           # after the file arrives, wait this long (at most) for Muse's verdict line
LATE_FILE_WINDOW_SECONDS = 180.0                        # a take that ended with no file may still be delivered by Muse this long after; a rerun inside it can receive that file
ORPHAN_GRACE_SECONDS = 60.0                             # a take marked running/starting with no live job here is called interrupted after this long
_LOCK = threading.RLock()
_STARTING: set = set()                                  # (project folder, kind, shot id, take) of takes this server is just starting


class ShotError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _fail(exc: BaseException) -> Dict[str, Any]:
    if isinstance(exc, ShotError):
        return _error(exc.code, exc.message)
    return dl._tool_failure(exc)


# --------------------------------------------------------------------------
# prompt file parser
# --------------------------------------------------------------------------

_STEP_RE = re.compile(r"^##\s+STEP\s+\d+\b(.*)$", re.I)
_SHOT_RE = re.compile(r"^###\s+(.+?)\s*$")
_HEAD_TOKEN = re.compile(r"^`?([A-Za-z0-9][\w.\\/-]*)`?(?=$|[\s(—–-])(.*)$")
_PATH_TOKEN = re.compile(r"(?:[A-Za-z0-9_.-]+[\\/])+[A-Za-z0-9_.-]+\.(?:png|jpe?g|webp|gif|pdf|txt|md|json|csv)", re.I)
_TAKES_EACH = re.compile(r"(\d+)\s*takes?\s*each", re.I)
# "Every clip: ..." / "For every keyframe: ..." in a step's intro starts rules that apply to each shot of that step
_SHARED_RE = re.compile(r"\b(?:for\s+)?every\s+(?:clip|keyframe|shot|image|reference|ref|prompt)\s*:", re.I)
_SAME_REFS = re.compile(r"attach\s+the\s+same\s+refs?\b", re.I)
_SID_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


def _norm_rel(text: str) -> str:
    out = text.strip().replace("\\", "/")
    while out.startswith("./"):          # only a literal "./" prefix; a leading ".." must survive for the path check
        out = out[2:]
    return out


def _stem(path: str) -> str:
    return os.path.splitext(path.replace("\\", "/").rstrip("/").split("/")[-1])[0]


def _step_kind(head: str) -> Optional[str]:
    if "keyframe" in head:
        return "keyframe"
    if "clip" in head:
        return "clip"
    if "reference" in head or "character" in head or head.strip() in ("refs", "ref"):
        return "ref"
    if "music" in head or "audio" in head:
        return "audio"
    return None


def parse_prompt_file(text: str) -> Dict[str, Any]:
    """Turn an ALL_PROMPTS_MUSE_vN.md style file into shots.

    Layout: `# Title`, then `## STEP n — Character references|Keyframes|Clips|Music ...` sections, each shot a
    `### ID — title (attach `refs\\a.png` and `refs\\b.png`)` heading (any case, several paths joined by 'and', commas
    or '&'; character references are `### `refs\\man.png``) followed by the prompt in a ``` fenced block.
    A step intro line "Every clip: ..." (or "For every clip: ...") is shared rules: it is put in front of every
    shot of that step. "attach the same refs" in a clips step makes each clip attach its keyframe's refs.
    """
    label_full = ""
    kind: Optional[str] = None
    planned, same_refs = 1, False
    shots: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None
    in_fence = False
    fence: List[str] = []
    problems: List[str] = []
    seen = set()
    intro: Optional[List[str]] = None        # step intro lines, collected until the first shot / fence / rule
    preambles: Dict[str, str] = {}
    ignored_intros: List[str] = []
    same_refs_kinds: set = set()

    def close_shot() -> None:
        nonlocal current
        if current is not None and not current.get("prompt"):
            problems.append(f"{current['kind']} {current['id']} has no prompt block")
        current = None

    def close_intro() -> None:
        nonlocal intro
        if intro is None:
            return
        block = " ".join(" ".join(intro).split())
        intro = None
        if not block or kind is None:
            return
        hit = _SHARED_RE.search(block)
        if hit:
            preambles[kind] = block[hit.start():]
            if hit.start() > 0 and block[:hit.start()].strip():
                ignored_intros.append(f"{kind}: {block[:hit.start()].strip()[:100]}")
        else:
            ignored_intros.append(f"{kind}: {block[:100]}")
        if _SAME_REFS.search(block):
            same_refs_kinds.add(kind)

    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            close_intro()
            if in_fence:
                body = "\n".join(fence).strip()
                if current is None and kind == "audio" and body:
                    current = {"kind": "audio", "id": "music", "title": "music", "attach": [], "keyframe": None,
                               "planned_takes": 1}
                    shots.append(current)
                if current is not None and not current.get("prompt") and body:
                    current["prompt"] = body
                in_fence, fence = False, []
            else:
                in_fence, fence = True, []
            continue
        if in_fence:
            fence.append(line)
            continue
        if line.startswith("# ") and not label_full:
            label_full = line[2:].strip()
            continue
        m = _STEP_RE.match(line)
        if m:
            close_intro()
            close_shot()
            head = re.split(r"[(.:]", re.sub(r"^[\s—–-]+", "", m.group(1)), maxsplit=1)[0].lower()   # the section's own name only
            kind = _step_kind(head)
            each = _TAKES_EACH.search(m.group(1))
            planned = int(each.group(1)) if each else 1
            if kind and _SAME_REFS.search(m.group(1)):
                same_refs_kinds.add(kind)
            intro = [] if kind else None
            continue
        if line.startswith("## "):
            close_intro()
            close_shot()
            kind = None
            continue
        m = _SHOT_RE.match(line)
        if m and kind in ("ref", "keyframe", "clip", "audio"):
            close_intro()
            close_shot()
            tok = _HEAD_TOKEN.match(m.group(1).strip())
            if not tok:
                problems.append(f"cannot read the shot name in heading: {line.strip()[:60]}")
                continue
            sid, rest = _stem(tok.group(1)), tok.group(2)
            if not _SID_OK.match(sid):
                problems.append(f"shot name {sid!r} has characters other than letters, digits, - and _")
                continue
            key = (kind, sid)
            if key in seen:
                problems.append(f"{kind} {sid} appears twice")
            seen.add(key)
            cut = rest.lower().rfind("attach")
            before, after = (rest, "") if cut < 0 else (rest[:cut], rest[cut:])
            attach: List[str] = []
            for token in _PATH_TOKEN.findall(after):
                norm = _norm_rel(token)
                if norm not in attach:
                    attach.append(norm)
            keyframe = None
            if kind == "clip":
                starts = _PATH_TOKEN.findall(before) if re.search(r"start frame", before, re.I) else []
                keyframe = _stem(starts[0]) if starts else sid
            title = re.sub(r"^[—–-]\s*", "", rest).split("(")[0].strip() or sid
            current = {"kind": kind, "id": sid, "title": title, "attach": attach, "keyframe": keyframe,
                       "planned_takes": planned if kind == "clip" else 1}
            shots.append(current)
            continue
        if intro is not None and not stripped.startswith("---") and not stripped.startswith("#"):
            intro.append(line)
        elif stripped.startswith("---"):
            close_intro()
    close_intro()
    close_shot()
    if problems:
        raise MCPInputError("prompt file problems: " + "; ".join(problems))
    if not shots:
        raise MCPInputError("no shots found: expected '### ID' headings under '## STEP n' sections, each with a ``` prompt block")

    # clips that "attach the same refs" attach what their keyframe attaches (never another keyframe image)
    by_id = {sh["id"]: sh for sh in shots if sh["kind"] == "keyframe"}
    if "clip" in same_refs_kinds:
        for sh in shots:
            if sh["kind"] == "clip" and not sh["attach"]:
                kf = by_id.get(sh["keyframe"])
                sh["attach"] = [a for a in (kf["attach"] if kf else []) if not _norm_rel(a).lower().startswith("keyframes/")]
    label = re.split(r"\s[—–-]\s", label_full)[0].strip() if label_full else ""
    return {"label": label_full, "short_label": label, "shots": shots, "preambles": preambles,
            "ignored_intros": ignored_intros}


# --------------------------------------------------------------------------
# manifest
# --------------------------------------------------------------------------

def _project_dir(project: Any) -> str:
    if not isinstance(project, str) or not project.strip():
        raise MCPInputError("project must be a folder name (inside MUSE_PROJECTS_ROOT) or a full path inside it")
    return dl.resolve_dest(project)


def _manifest_path(pdir: str) -> str:
    return os.path.join(pdir, "shots.json")


def _has_takes(data: Dict[str, Any]) -> bool:
    return any(shot.get("takes") for key in ("refs", "keyframes", "clips", "audio")
               for shot in (data.get(key) or {}).values() if isinstance(shot, dict))


def _check_account(data: Dict[str, Any]) -> None:
    """A project belongs to the Muse account that first used it: its takes live in that account's chats, so another
    account must never run, review or approve it. Projects made before accounts existed are bound on first use,
    unless they already have takes: then the accounts file must say which account they came from (legacy_account)."""
    acct = accounts.current()
    if acct is None:
        return
    bound = data.get("account")
    if bound == acct.name:
        return
    if bound:
        raise ShotError("ACCOUNT_MISMATCH", f"This project belongs to Muse account {bound!r}, not {acct.name!r}. "
                        f"Call it with account={bound!r}.")
    legacy = accounts.load_registry().legacy_account
    if legacy and legacy != acct.name:
        raise ShotError("ACCOUNT_MISMATCH", f"This project was made before accounts were set up and the accounts file says "
                        f"it belongs to {legacy!r}, not {acct.name!r}. Call it with account={legacy!r}.")
    if not legacy and _has_takes(data):
        raise ShotError("ACCOUNT_UNBOUND", "This project already has takes but is not tied to a Muse account. Add "
                        '"legacy_account": "<name>" to the accounts file (the account these projects were made with) '
                        "and call again.")
    data["account"] = acct.name            # saved with the next write


def _load(pdir: str) -> Dict[str, Any]:
    try:
        with open(_manifest_path(pdir), encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        raise ShotError("NO_MANIFEST", "This project has no shots.json yet. Call muse_project_import first.")
    except (OSError, ValueError) as exc:
        raise ShotError("BAD_MANIFEST", f"shots.json cannot be read: {exc}")
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        raise ShotError("BAD_MANIFEST", "shots.json has an unexpected format")
    _check_account(data)
    data.setdefault("refs", {})            # manifests written before character refs existed
    data.setdefault("preamble", {})
    return data


def _save(pdir: str, data: Dict[str, Any]) -> None:
    tmp = _manifest_path(pdir) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1, ensure_ascii=False)
    os.replace(tmp, _manifest_path(pdir))


def _mutate(pdir: str, fn: Callable[[Dict[str, Any]], Any]) -> Any:
    with _LOCK:
        data = _load(pdir)
        out = fn(data)
        _save(pdir, data)
        return out


def _job_is_live(job_id: Any) -> bool:
    """True while this server is running that generate/recover job."""
    if not job_id:
        return False
    with dl._JOBS_LOCK:
        job = dl._JOBS.get(str(job_id))
        return bool(job) and job.get("state") == "running"


def _reap_orphans(pdir: str, m: Dict[str, Any]) -> bool:
    """A take marked running (or starting) that no job in this server is working on was cut off: the server was stopped
    or restarted, or the client closed, while it ran. Mark it timeout so it can be recovered or made again, instead of
    leaving it 'running' for ever (which refused every run and every recover). Returns True if anything changed."""
    now, changed = datetime.now(timezone.utc), False
    for kind in ("ref", "keyframe", "clip"):
        for sid, shot in m[KIND_KEY[kind]].items():
            for t in shot.get("takes", []):
                if t.get("state") not in ("starting", "running"):
                    continue
                if _job_is_live(t.get("job_id")) or (pdir, kind, sid, t["take"]) in _STARTING:
                    continue
                try:
                    age = (now - datetime.fromisoformat(t.get("at") or "")).total_seconds()
                except (TypeError, ValueError):
                    age = ORPHAN_GRACE_SECONDS            # no readable start time: treat it as old enough
                if age < ORPHAN_GRACE_SECONDS:
                    continue
                t.update(state="timeout", finished_at=_now(), orphaned=True,
                         error="interrupted: the server stopped (or lost the job) while this take was running")
                changed = True
    return changed


def _load_reaped(pdir: str) -> Dict[str, Any]:
    """Load shots.json after turning any cut-off running takes into timeouts (saved if something changed)."""
    with _LOCK:
        m = _load(pdir)
        if _reap_orphans(pdir, m):
            m["updated"] = _now()
            _save(pdir, m)
        return m


def _next_take_number(takes: List[Dict[str, Any]]) -> int:
    """The lowest take number that has no take with a file (or one in progress). A timed-out or empty take does not use
    up a planned take or a retake: its number is simply made again."""
    taken = {t["take"] for t in takes if t.get("state") in LIVE_STATES}
    n = 1
    while n in taken:
        n += 1
    return n


def _attempt_summary(t: Dict[str, Any]) -> Dict[str, Any]:
    return {k: t[k] for k in ("state", "job_id", "at", "error", "warning", "local") if t.get(k)}


def _kind(value: Any) -> str:
    if value not in KIND_KEY:
        raise MCPInputError("kind must be 'ref', 'keyframe', 'clip' or 'audio'")
    return value


def _shot(m: Dict[str, Any], kind: str, sid: Any) -> Dict[str, Any]:
    shot = m[KIND_KEY[kind]].get(sid) if isinstance(sid, str) else None
    if shot is None:
        known = ", ".join(m[KIND_KEY[kind]]) or "none"
        raise ShotError("UNKNOWN_SHOT", f"No {kind} shot {sid!r} in shots.json (known: {known}).")
    return shot


def _selected(shot: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    for take in shot.get("takes", []):
        if take.get("selected") and take.get("state") == "done":
            return take
    return None


def _rel(pdir: str, path: str) -> str:
    try:
        return os.path.relpath(path, pdir).replace("\\", "/")
    except ValueError:
        return path


def tool_project_import(project: Any, prompt_file: Any, label: Any, chat: Any, replace: bool) -> Dict[str, Any]:
    try:
        pdir = _project_dir(project)
        if not isinstance(prompt_file, str) or not prompt_file.strip():
            raise MCPInputError("prompt_file must be a file name inside the project folder (or a full path inside MUSE_PROJECTS_ROOT)")
        raw = prompt_file.strip().replace("\\", "/")
        candidate = os.path.normpath(raw) if os.path.isabs(raw) else os.path.join(pdir, *[x for x in raw.split("/") if x not in ("", ".")])
        real = os.path.realpath(candidate)
        if ".." in raw.split("/") or not dl._inside(dl.projects_root(), real):
            raise MCPInputError("prompt_file must be inside MUSE_PROJECTS_ROOT")
        if not os.path.isfile(real):
            raise MCPInputError("prompt_file not found: " + os.path.basename(candidate))
        if os.path.getsize(real) > 1024 * 1024:
            raise MCPInputError("prompt_file is over 1 MB")
        with open(real, encoding="utf-8") as fh:
            parsed = parse_prompt_file(fh.read())
        if label is not None and (not isinstance(label, str) or not label.strip()):
            raise MCPInputError("label must be text")
        if chat is not None and (not isinstance(chat, str) or not chat.strip()):
            raise MCPInputError("chat must be text")
        short = (label or parsed["short_label"] or os.path.basename(pdir)).strip()
        for sub in ("refs", "keyframes", "clips", "voice"):
            os.makedirs(os.path.join(pdir, sub), exist_ok=True)

        with _LOCK:
            exists = os.path.isfile(_manifest_path(pdir))
            if exists and not replace:
                raise ShotError("ALREADY_IMPORTED", "shots.json already exists. Pass replace=true to re-read the prompt file "
                                "(takes already made are kept).")
            old = _load(pdir) if exists else None
            data: Dict[str, Any] = {
                "schema": SCHEMA, "project": os.path.basename(pdir), "label": short,
                "chat": (chat or (old or {}).get("chat") or short).strip(),
                "source": os.path.basename(real), "created": (old or {}).get("created") or _now(), "updated": _now(),
                "stages": (old or {}).get("stages") or {s: {"approved": False} for s in STAGES},
                "refs": {}, "keyframes": {}, "clips": {}, "audio": {},
                "preamble": parsed["preambles"],
            }
            acct = accounts.current()
            if acct is not None:
                data["account"] = acct.name
            for shot in parsed["shots"]:
                entry = {"id": shot["id"], "title": shot["title"], "prompt": shot["prompt"], "attach": shot["attach"],
                         "keyframe": shot["keyframe"], "planned_takes": shot["planned_takes"], "takes": []}
                prev = ((old or {}).get(KIND_KEY[shot["kind"]]) or {}).get(shot["id"])
                if prev:
                    entry["takes"] = prev.get("takes", [])
                data[KIND_KEY[shot["kind"]]][shot["id"]] = entry
            _save(pdir, data)
        counts = {k: len(data[k]) for k in ("refs", "keyframes", "clips", "audio")}
        out: Dict[str, Any] = {"ok": True, "project_dir": pdir, "manifest": _manifest_path(pdir), "label": short,
                               "chat": data["chat"], "shots": counts, "next": _next_step(data, pdir)}
        if parsed["preambles"]:
            out["shared_rules_added_to_every_shot"] = {k: (v if len(v) <= 160 else v[:157] + "...") for k, v in parsed["preambles"].items()}
        if parsed["ignored_intros"]:
            out["intro_text_not_sent_to_muse"] = parsed["ignored_intros"]
        warnings = _import_checks(pdir, data)
        if warnings:
            out["warnings"] = warnings
        return out
    except Exception as exc:
        return _fail(exc)


def _attach_problems(pdir: str, data: Dict[str, Any]) -> Tuple[List[str], List[str], List[str]]:
    """(missing files, oversize files, prompts that mention a reference but attach nothing)."""
    missing: List[str] = []
    oversize: List[str] = []
    mention: List[str] = []
    seen = set()
    for kind in ("ref", "keyframe", "clip"):
        for sid, sh in data[KIND_KEY[kind]].items():
            for rel in sh.get("attach", []):
                norm = _norm_rel(rel)
                if norm.lower() in seen:
                    continue
                seen.add(norm.lower())
                top, stem = norm.split("/")[0].lower(), _stem(norm)
                if (top == "refs" and stem in data["refs"]) or (top == "keyframes" and stem in data["keyframes"]):
                    continue                    # made by a shot of this project
                path = os.path.join(pdir, *norm.split("/"))
                if not os.path.isfile(path):
                    missing.append(norm)
                elif os.path.getsize(path) > dl.MAX_ATTACH_BYTES:
                    oversize.append(f"{norm} ({os.path.getsize(path)} bytes)")
            if not sh.get("attach") and re.search(r"\breference\b", sh.get("prompt", ""), re.I):
                mention.append(f"{kind} {sid}")
    return missing, oversize, mention


def _import_checks(pdir: str, data: Dict[str, Any]) -> List[str]:
    """Things that would make Muse invent a reference instead of using yours: report them at import, not mid-run."""
    missing, oversize, mention = _attach_problems(pdir, data)
    out: List[str] = []
    if missing:
        out.append("Put these files in the project folder before running the shots that attach them: " + ", ".join(missing))
    if oversize:
        out.append(f"Too big to attach (limit {dl.MAX_ATTACH_BYTES} bytes each): " + ", ".join(oversize))
    if mention:
        out.append("These prompts talk about a reference image but attach nothing, so Muse would invent it: " + ", ".join(mention))
    return out


# --------------------------------------------------------------------------
# prompt sender
# --------------------------------------------------------------------------

QA_ASK = ("When it is saved, check it against the prompt and begin your reply with one line: '{sid} take {take} — PASS', "
          "'CONDITIONAL' or 'FAIL', then what is wrong (if anything){extra}.")


SIZE_LINE = "Output size must be 1152×2048 pixels, vertical 9:16, even if a reference image has a different shape."


def build_message(m: Dict[str, Any], kind: str, shot: Dict[str, Any], take: int, fix: Optional[str],
                  keyframe_path: Optional[str], attach_names: List[str], planned: int) -> str:
    label = m.get("label") or m.get("project") or "Project"
    sid = shot["id"]
    attached = ""
    if attach_names:
        attached = (" Attached reference image" + ("s" if len(attach_names) > 1 else "") + ": " + ", ".join(attach_names)
                    + " (the prompt says how to use " + ("them" if len(attach_names) > 1 else "it") + ").")
    if kind == "clip":
        how = ("(a fresh second take, image to video, vertical 9:16)" if 1 < take <= planned and not fix else
               f"(a retake of take {max(1, take - 1)} with one fix, image to video, vertical 9:16)" if fix else
               "(image to video, vertical 9:16)")
        head = (f"{label}, Step 2, clip {sid}, take {take} {how}. Start the clip from the keyframe image saved in your "
                f"workspace at {keyframe_path} (this is keyframe {shot.get('keyframe') or sid})." + attached + " Use the prompt below exactly "
                "as written. Make only this one clip. Use the shortest duration you offer (5 seconds if available). "
                "No speech, no narration, no singing, no music. "
                + QA_ASK.format(sid=sid, take=take, extra=", the verified duration and size, and the part of the clip that is safe to use"))
    else:
        step, noun = ("Step 0, character reference", "ref") if kind == "ref" else ("Step 1, keyframe", "keyframe")
        how = ("(a retake with one fix, image, vertical 9:16)" if fix else
               "(a fresh new version, image, vertical 9:16)" if take > 1 else "(image, vertical 9:16)")
        head = (f"{label}, {step} {sid}, take {take} {how}. Use the prompt below exactly as written. "
                "Make only this one image." + attached + " " + SIZE_LINE
                + " " + QA_ASK.format(sid=sid, take=take, extra=" and the size you verified"))
    body = shot["prompt"].strip()
    shared = (m.get("preamble") or {}).get(kind)
    if shared:
        body = shared.strip() + "\n\n" + body
    if fix:
        body += f"\n\nFIX FOR THIS RETAKE (change only this, keep everything else as written): {fix.strip()}"
    return head + "\n\n" + body


_VERDICT_RE = re.compile(r"\b(PASS|CONDITIONAL|FAIL)\b(?:\s+(minor))?")
_SECS_RE = re.compile(r"verified\s+duration:?\s*(\d+(?:\.\d+)?)\s*s|(\d+(?:\.\d+)?)\s*s\s+verified", re.I)
_SIZE_RE = re.compile(r"\b(\d{3,4})\s*[×x]\s*(\d{3,4})\b")
_USE_RE = re.compile(r"\b(?:safe\s+to\s+use|usable(?:\s+window)?|use)\b\s*:?\s*([^;\n]*)", re.I)
_RANGE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*[–-]\s*(\d+(?:\.\d+)?)\s*s\b")


def parse_verdict(text: Optional[str]) -> Dict[str, Any]:
    """Best-effort read of Muse's own grade. Seen in real replies:
    '**Y06 take 1 — PASS minor** [Certain]. 5.0 s verified, 704×1248. Use 1.5–3.0 s'  and
    'T1 take 1 — CONDITIONAL ... Verified duration: 5.0 s. Verified size: 704×1248 ... Safe to use: 0.0–0.5 s and 4.0–5.0 s, where ...'
    use_windows lists every safe range Muse named; use_window is the longest of them."""
    out: Dict[str, Any] = {"verdict": "UNKNOWN"}
    if not text:
        return out
    hit = _VERDICT_RE.search(text)
    if hit:
        out["verdict"] = hit.group(1)
        if hit.group(2):
            out["minor"] = True
    secs = _SECS_RE.search(text)
    if secs:
        out["seconds"] = float(secs.group(1) or secs.group(2))
    size = _SIZE_RE.search(text)
    if size:
        out["size"] = f"{size.group(1)}x{size.group(2)}"
    windows: List[List[float]] = []
    for use in _USE_RE.finditer(text):
        segment = re.split(r"\bavoid\b|\bbut\b", use.group(1), maxsplit=1, flags=re.I)[0]
        for lo, hi in _RANGE_RE.findall(segment):
            pair = [float(lo), float(hi)]
            if pair[1] > pair[0] and pair not in windows:
                windows.append(pair)
    if windows:
        out["use_windows"] = windows
        out["use_window"] = max(windows, key=lambda w: w[1] - w[0])
    return out


def _boxes(data: bytes):
    pos = 0
    while pos + 8 <= len(data):
        n, kind = int.from_bytes(data[pos:pos + 4], "big"), data[pos + 4:pos + 8]
        head = 8
        if n == 1:
            n, head = int.from_bytes(data[pos + 8:pos + 16], "big"), 16
        elif n == 0:
            n = len(data) - pos
        if n < head or pos + n > len(data):
            return
        yield kind, data[pos + head:pos + n]
        pos += n


def probe_mp4(path: str) -> Optional[Dict[str, Any]]:
    """Length, picture size and audio presence read straight from the MP4 header (no ffprobe needed). Read-only; None if unreadable."""
    try:
        total = os.path.getsize(path)
        with open(path, "rb") as fh:
            pos = 0
            while pos + 8 <= total:
                fh.seek(pos)
                head = fh.read(16)
                n, kind, hdr = int.from_bytes(head[:4], "big"), head[4:8], 8
                if n == 1:
                    n, hdr = int.from_bytes(head[8:16], "big"), 16
                elif n == 0:
                    n = total - pos
                if n < hdr:
                    return None
                if kind == b"moov":
                    if n > 32 * 1024 * 1024:
                        return None
                    fh.seek(pos + hdr)
                    moov = fh.read(n - hdr)
                    break
                pos += n
            else:
                return None
        out: Dict[str, Any] = {"audio": False}
        for kind, body in _boxes(moov):
            if kind == b"mvhd" and body:
                if body[0] == 1:
                    scale, dur = int.from_bytes(body[20:24], "big"), int.from_bytes(body[24:32], "big")
                else:
                    scale, dur = int.from_bytes(body[12:16], "big"), int.from_bytes(body[16:20], "big")
                if scale:
                    out["seconds"] = round(dur / scale, 2)
            elif kind == b"trak":
                handler, width, height = None, 0, 0
                for k2, b2 in _boxes(body):
                    if k2 == b"tkhd" and len(b2) >= 8:
                        width, height = int.from_bytes(b2[-8:-4], "big") >> 16, int.from_bytes(b2[-4:], "big") >> 16
                    elif k2 == b"mdia":
                        for k3, b3 in _boxes(b2):
                            if k3 == b"hdlr" and len(b3) >= 12:
                                handler = b3[8:12]
                if handler == b"soun":
                    out["audio"] = True
                elif handler == b"vide" and width and height and "size" not in out:
                    out["size"] = f"{width}x{height}"
        return out if "seconds" in out else None
    except Exception:
        return None


def _ref_on_disk(pdir: str, sid: str, shot: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """A character reference already sitting in refs/ (made earlier or supplied by the user): it stands in for a generated
    take, but only while this tool has not generated any take of it. Once a take exists, only a selected take counts."""
    if shot is not None and shot.get("takes"):
        return None
    for ext in (".png", ".jpg", ".jpeg", ".webp"):
        path = os.path.join(pdir, "refs", sid + ext)
        if os.path.isfile(path):
            return path
    return None


def _attach_files(pdir: str, m: Dict[str, Any], shot: Dict[str, Any]) -> List[str]:
    """Absolute paths to attach, after the approval gates. Raises ShotError when a gate is closed.
    A refs/ or keyframes/ file that a shot of this project makes is replaced by that shot's selected take."""
    stages = m["stages"]
    out: List[str] = []
    for rel in shot.get("attach", []):
        norm = _norm_rel(rel)
        if ".." in norm.split("/") or os.path.isabs(norm) or re.match(r"^[A-Za-z]:", norm):
            raise ShotError("ATTACH_BAD_PATH", f"Reference path must stay inside the project folder: {rel}")
        top, stem = norm.split("/")[0].lower(), _stem(norm)
        if top == "refs" and not stages["refs"]["approved"]:
            raise ShotError("STOP_REFS", "Hard stop: the reference images are not approved yet. Show them to the user, then call "
                            "muse_stage_approve(project, 'refs', their words).")
        path = os.path.join(pdir, *norm.split("/"))
        if top in ("keyframes", "refs"):
            other = m["keyframes" if top == "keyframes" else "refs"].get(stem)
            pick = _selected(other) if other else None
            if other is not None and not pick and not (top == "refs" and _ref_on_disk(pdir, stem, other)):
                code, what = ("WAITING_FOR_KEYFRAME", "keyframe") if top == "keyframes" else ("WAITING_FOR_REF", "character reference")
                raise ShotError(code, f"{shot['id']} waits until {what} {stem} is approved: it has no selected take. "
                                "Review it with muse_shot_review(..., selected=true) once the user accepts it.")
            if pick and pick.get("local"):
                path = os.path.join(pdir, *pick["local"].split("/"))
            elif top == "refs" and other is not None:
                path = _ref_on_disk(pdir, stem, other) or path
        if not os.path.isfile(path):
            raise ShotError("ATTACH_MISSING", f"Reference file not found: {norm}")
        out.append(path)
    return out


def _late_file_wait(take: Dict[str, Any]) -> float:
    """Seconds left in which Muse may still deliver the file of a take that ended with none (0 = safe to make it again).
    A take that muse_shot_recover has already watched, or one with no chat position saved, is not held back."""
    if take.get("recover_checked_at") or take.get("baseline_seq") is None:
        return 0.0
    try:
        ended = datetime.fromisoformat(take.get("finished_at") or "")
    except ValueError:
        return 0.0
    left = LATE_FILE_WINDOW_SECONDS - (datetime.now(timezone.utc) - ended).total_seconds()
    return max(0.0, left)


def tool_shot_run(client: Any, project: Any, kind: Any, shot_id: Any, take: Any, fix: Any, user_ok: Any,
                  wait_seconds: Any, max_wait_minutes: Any, queue_minutes: Any, force: bool) -> Dict[str, Any]:
    try:
        pdir = _project_dir(project)
        kind = _kind(kind)
        if kind == "audio":
            raise ShotError("NOT_SUPPORTED", "Audio shots are read from the prompt file but not run by the shot runner yet.")
        dl._number(wait_seconds, "wait_seconds")
        max_wait = dl._number(max_wait_minutes, "max_wait_minutes", 0.1) * 60.0
        queue = dl._number(queue_minutes, "queue_minutes") * 60.0
        if take is not None and (isinstance(take, bool) or not isinstance(take, int) or not 1 <= take <= 20):
            raise MCPInputError("take must be a whole number from 1 to 20")
        if fix is not None and (not isinstance(fix, str) or len(fix) > 600):
            raise MCPInputError("fix must be text of at most 600 characters")
        if user_ok is not None and (not isinstance(user_ok, str) or len(user_ok) > 400):
            raise MCPInputError("user_ok must be text of at most 400 characters")
        fix = fix.strip() if isinstance(fix, str) and fix.strip() else None
        user_ok = user_ok.strip() if isinstance(user_ok, str) and user_ok.strip() else None

        with _LOCK:
            m = _load_reaped(pdir)
            shot = _shot(m, kind, shot_id)
            planned = int(shot.get("planned_takes") or 1)
            takes = shot.get("takes", [])
            number = take or _next_take_number(takes)

            # --- gates ---------------------------------------------------------------
            keyframe_path: Optional[str] = None
            kf_take: Optional[int] = None
            if kind == "clip":
                if not m["stages"]["keyframes"]["approved"]:
                    raise ShotError("STOP_KEYFRAMES", "Hard stop: the keyframes are not approved yet. Show them to the user, then call "
                                    "muse_stage_approve(project, 'keyframes', their words).")
                kf_id = shot.get("keyframe") or shot["id"]
                kf = m["keyframes"].get(kf_id)
                pick = _selected(kf) if kf else None
                if not pick or not pick.get("muse_path"):
                    raise ShotError("NO_KEYFRAME", f"Clip {shot['id']} starts from keyframe {kf_id}, which has no selected take.")
                keyframe_path, kf_take = pick["muse_path"], pick["take"]
            elif kind == "keyframe" and m["refs"] and not m["stages"]["refs"]["approved"]:
                raise ShotError("STOP_REFS", "Hard stop: Step 0 (the character references) must be reviewed and approved before "
                                "any keyframe. Show them to the user, then call muse_stage_approve(project, 'refs', their words).")
            files = _attach_files(pdir, m, shot)

            existing = next((t for t in takes if t["take"] == number), None)
            if existing and existing.get("state") in ("done", "running", "starting") and not force:
                raise ShotError("TAKE_EXISTS", f"{kind} {shot['id']} take {number} already exists ({existing.get('state')}). "
                                "Use the next take number, or force=true to make it again.")
            if existing and existing.get("state") in RECOVERABLE and not force:
                wait_left = _late_file_wait(existing)
                if wait_left > 0:
                    raise ShotError("LATE_FILE_POSSIBLE", f"{kind} {shot['id']} take {number} ended {int(LATE_FILE_WINDOW_SECONDS - wait_left)} s ago "
                                    "with no file, and Muse may still be generating it. Making it again now can hand this take that late file "
                                    "and leave the new file orphaned in the chat. Run muse_shot_recover first (it watches Muse's chat), "
                                    f"or wait about {int(wait_left) + 1} s, or force=true if the user wants it made again anyway.")
            is_retake = number > planned
            if is_retake:
                if not fix:
                    raise ShotError("FIX_REQUIRED", f"Take {number} is beyond the {planned} planned take(s), so it is a retake: "
                                    "pass fix= with the one thing to change.")
                used = len([t for t in takes if t["take"] > planned and t.get("state") in LIVE_STATES and t["take"] != number])
                if used >= RETAKE_LIMIT and not user_ok:
                    raise ShotError("RETAKE_LIMIT", f"{kind} {shot['id']} already had {used} retake(s). After one retake it is "
                                    "the user's call: ask them, then pass their own words as user_ok.")
            elif fix:
                raise ShotError("FIX_ONLY_FOR_RETAKES", f"Take {number} is one of the {planned} planned take(s); fix= is only for retakes.")

            # Register the take now, so a second call cannot pass the same gates while this one is starting.
            placeholder: Dict[str, Any] = {"take": number, "state": "starting", "at": _now(), "retake": is_retake}
            earlier = (list(existing.get("earlier_attempts") or []) + [_attempt_summary(existing)]) if existing else []
            shot["takes"] = sorted([t for t in takes if t["take"] != number] + [placeholder], key=lambda t: t["take"])
            m["updated"] = _now()
            _save(pdir, m)
            starting_key = (pdir, kind, shot["id"], number)
            _STARTING.add(starting_key)
            snapshot = (copy.deepcopy(m), copy.deepcopy(shot))
            replaced = copy.deepcopy(existing) if existing else None
            earlier_attempts = earlier

        started = False
        try:
            # --- chat (network, so outside the manifest lock) -------------------------
            m, shot = snapshot
            chat = dl.tool_new_chat(client, m["chat"])
            if not chat.get("ok"):
                return chat
            names = [os.path.basename(p) for p in files]
            message = build_message(m, kind, shot, number, fix, keyframe_path, names, planned) + dl.DELIVERY_NOTE
            parts, attached = dl.load_attachments(files)
            folder = os.path.join(pdir, KIND_DIR[kind])
            os.makedirs(folder, exist_ok=True)
            save_as = f"{shot['id']}{'' if number == 1 else f'_take{number}'}{KIND_EXT[kind]}"
            dl.target_name("workspace/x.webp" if kind in IMAGE_KINDS else "workspace/x.mp4", save_as)
            ctx = {"pdir": pdir, "kind": kind, "sid": shot["id"], "take": number, "retake": is_retake, "fix": fix,
                   "user_ok": user_ok if is_retake else None, "kf_take": kf_take,
                   "attached": [a["name"] for a in attached], "replaced": replaced, "save_as": save_as,
                   "session_id": chat["session_id"], "earlier": earlier_attempts}

            extra: Dict[str, Any] = {"prompt": f"{kind} {shot['id']} take {number}", "dest": folder,
                                     "shot": f"{kind}:{shot['id']}:{number}"}
            if attached:
                extra["attached"] = attached
            snap = dl._start(client, "generate", _shot_job, extra, ctx, message, chat["session_id"], max_wait,
                             SETTLE_SECONDS, IDLE_SECONDS, folder, save_as, parts, queue, wait_seconds=wait_seconds)
            started = bool(snap.get("job_id"))
            snap["shot"] = {"project": os.path.basename(pdir), "kind": kind, "id": shot["id"], "take": number,
                            "retake": is_retake, "planned_file": os.path.join(folder, save_as)}   # the saved name can differ: see files[0].saved_to
            return snap
        finally:
            _STARTING.discard(starting_key)
            if not started:
                _drop_take(pdir, kind, shot["id"], number, None, replaced)
    except Exception as exc:
        return _fail(exc)


def _drop_take(pdir: str, kind: str, sid: str, number: int, job_id: Optional[str], replaced: Optional[Dict[str, Any]]) -> None:
    """Remove a take that never reached Muse (and put back the one it was replacing, if any). Never raises."""
    def put(m: Dict[str, Any]) -> None:
        shot = m[KIND_KEY[kind]][sid]
        keep = [t for t in shot["takes"] if not (t["take"] == number and (job_id is None or t.get("job_id") in (None, job_id))
                                                 and t.get("state") in ("starting", "running"))]
        if replaced and not any(t["take"] == number for t in keep):
            keep.append(replaced)
        shot["takes"] = sorted(keep, key=lambda t: t["take"])
        m["updated"] = _now()
    try:
        _mutate(pdir, put)
    except Exception:
        pass


def _shot_job(job: Dict[str, Any], handle: Any, ctx: Dict[str, Any], message: str, thread: str, max_wait: float,
              settle: float, idle: float, folder: str, save_as: str, parts: List[Dict[str, Any]], queue: float) -> None:
    _record_start(ctx, job)
    dl._touch(job, _on_baseline=lambda baseline: _record_baseline(ctx, job, baseline))     # chat position saved before the message goes out
    dl._touch(job, _on_finish=lambda final: _record_end(ctx, final))     # runs inside _finish, before "done" is visible
    asked = _verdict_line(ctx["sid"], ctx["take"])
    try:
        dl._generate_job(job, handle, message, thread, max_wait, settle, idle, folder, save_as, parts, queue,
                         reply_ok=lambda text: bool(asked.search(text or "")), reply_grace=VERDICT_GRACE_SECONDS,
                         skip_earlier_mentions=True)
    finally:
        _replace_old_file(ctx, job)     # on the normal path _finish("done") comes after this, so the manifest sees the clean name
    if job.get("state") in ("timeout", "no_files"):
        dl._touch(job, note=("No file came back in time. Muse may still be generating it: try muse_shot_recover("
                             f"project, '{ctx['kind']}', '{ctx['sid']}', take={ctx['take']}) before making it again; "
                             "if nothing comes, re-run it (same take number) once muse_shot_recover has looked or about 3 minutes have passed."))


def _replace_old_file(ctx: Dict[str, Any], job: Dict[str, Any]) -> None:
    """Re-making a take: the previous attempt's file moves to _superseded/ next to it (nothing is deleted) and the new file
    takes the clean name, so a discarded take never leaves a stray T1_take2.png beside T1_take2-1.png. Never raises."""
    try:
        replaced = ctx.get("replaced")
        if not replaced:
            return
        with dl._JOBS_LOCK:
            good = [f for f in job["files"] if f.get("ok") and f.get("saved_to")]
        if not good:
            return                                     # the new attempt produced nothing: leave the old file where it is
        entry = next((f for f in good if ctx["kind"] != "clip" or f["saved_to"].lower().endswith(".mp4")), good[0])
        new = entry["saved_to"]
        clean = os.path.join(os.path.dirname(new), ctx["save_as"])

        def key(path: str) -> str:
            return os.path.normcase(os.path.abspath(path))
        candidates: List[str] = []
        if replaced.get("local"):
            candidates.append(os.path.join(ctx["pdir"], *replaced["local"].split("/")))
        candidates.append(clean)                       # a file left at the clean name by an earlier attempt of this take
        done = {key(new)}
        for old in candidates:
            if key(old) in done or not os.path.isfile(old):
                continue
            done.add(key(old))
            keep = os.path.join(os.path.dirname(old), "_superseded")
            os.makedirs(keep, exist_ok=True)
            stem, ext = os.path.splitext(os.path.basename(old))
            stamp = time.strftime("%Y%m%d-%H%M%S")
            target, n = os.path.join(keep, f"{stem}.{stamp}{ext}"), 1
            while os.path.exists(target):
                target, n = os.path.join(keep, f"{stem}.{stamp}-{n}{ext}"), n + 1
            os.replace(old, target)
        if key(clean) != key(new) and not os.path.exists(clean):
            os.replace(new, clean)
            with dl._JOBS_LOCK:
                entry["saved_to"] = clean
    except Exception:
        pass


def _record_start(ctx: Dict[str, Any], job: Dict[str, Any]) -> None:
    def put(m: Dict[str, Any]) -> None:
        shot = m[KIND_KEY[ctx["kind"]]][ctx["sid"]]
        shot["takes"] = [t for t in shot["takes"] if t["take"] != ctx["take"]]
        take = {"take": ctx["take"], "state": "running", "job_id": job["job_id"], "at": _now(), "retake": ctx["retake"]}
        if ctx.get("fix"):
            take["fix"] = ctx["fix"]
        if ctx.get("user_ok"):
            take["user_ok"] = ctx["user_ok"]
        if ctx.get("kf_take") is not None:
            take["from_keyframe_take"] = ctx["kf_take"]
        if ctx.get("attached"):
            take["attached"] = ctx["attached"]
        if ctx.get("earlier"):
            take["earlier_attempts"] = ctx["earlier"]
        shot["takes"].append(take)
        shot["takes"].sort(key=lambda t: t["take"])
    try:
        _mutate(ctx["pdir"], put)
    except Exception:
        pass


def _record_baseline(ctx: Dict[str, Any], job: Dict[str, Any], baseline: Any) -> None:
    """Save the chat and the position in it at which this take begins, as soon as it is known. Without this a take cut off
    by a server stop has no chat position, and muse_shot_recover cannot look for its file."""
    def put(m: Dict[str, Any]) -> None:
        for take in m[KIND_KEY[ctx["kind"]]][ctx["sid"]]["takes"]:
            if take["take"] == ctx["take"] and take.get("job_id") == job["job_id"] and take.get("state") == "running":
                take["baseline_seq"] = baseline
                if ctx.get("session_id"):
                    take["session_id"] = ctx["session_id"]
    try:
        _mutate(ctx["pdir"], put)
    except Exception:
        pass


def _record_end(ctx: Dict[str, Any], job: Dict[str, Any]) -> None:
    """Write the outcome of a take into shots.json. Never raises: a manifest problem must not lose the file."""
    try:
        snap = dl._snapshot(job)
        first, started = job.get("_first_file"), job.get("_sent") or job.get("_started")
        refused = (snap.get("error") or {}).get("code") in ("CHAT_BUSY", "QUEUE_FULL")
        if refused:
            _drop_take(ctx["pdir"], ctx["kind"], ctx["sid"], ctx["take"], job["job_id"], ctx.get("replaced"))
            return
        good = [f for f in snap["files"] if f.get("ok") and f.get("saved_to")]
        want = ".mp4" if ctx["kind"] == "clip" else None
        main = next((f for f in good if want and f["saved_to"].lower().endswith(want)), None) or (good[0] if good else None)
        state = snap["state"]
        warning = snap.get("warning")
        if state == "running":
            state = "done" if good else "failed"
        elif state == "failed" and good:
            state = "done"                       # the file is saved and intact: keep the take, flag the late error
            warning = warning or (snap.get("error") or {}).get("message") or "late error after the file was saved"
        reply = (snap.get("reply") or {}).get("text")
        recover = bool(ctx.get("recover"))
        verdict = parse_verdict(reply)
        measured = probe_mp4(main["saved_to"]) if main and ctx["kind"] == "clip" else None
        if measured and isinstance(verdict.get("seconds"), (int, float)) and abs(measured["seconds"] - verdict["seconds"]) > 0.6:
            warning = (warning + " | " if warning else "") + (f"Muse said {verdict['seconds']:g} s but the file is "
                                                              f"{measured['seconds']:g} s: trust the file.")
        if recover and main:
            warning = (warning + " | " if warning else "") + "file recovered from Muse's chat after the take had timed out"

        def put(m: Dict[str, Any]) -> None:
            shot = m[KIND_KEY[ctx["kind"]]][ctx["sid"]]
            for take in shot["takes"]:
                if take["take"] == ctx["take"] and take.get("job_id") == job["job_id"]:
                    take.update(state=state, finished_at=_now())
                    if snap.get("baseline_seq") is not None and not recover:
                        take["baseline_seq"] = snap["baseline_seq"]
                    if ctx.get("session_id") and not recover:
                        take["session_id"] = ctx["session_id"]
                    if not recover:
                        take["seconds_total"] = snap["elapsed_seconds"]
                    if reply or not recover:
                        take.update(muse_reply=(reply or "")[:1500], muse_verdict=verdict)
                    if recover and not main:
                        take["recover_checked_at"] = _now()                  # Muse's chat was watched and nothing came: safe to re-run
                    if recover and main:
                        take["recovered"] = True
                        take.pop("error", None)
                        take.pop("orphaned", None)
                        try:
                            sent = datetime.fromisoformat(ctx["before"]["at"])
                            take["seconds_until_recovered"] = round((datetime.now(timezone.utc) - sent).total_seconds(), 1)
                        except Exception:
                            pass
                    if measured:
                        take["measured"] = measured
                    if snap.get("queued_seconds") is not None and not recover:
                        take["seconds_queued"] = snap["queued_seconds"]
                    if first and started and not recover:
                        take["seconds_to_first_file"] = round(first - started, 1)
                    if main:
                        take.update(local=_rel(ctx["pdir"], main["saved_to"]), bytes=main.get("bytes"),
                                    muse_path=main.get("source"))
                        if main.get("original"):
                            take["original"] = main["original"]
                        if main.get("lossy") is not None:
                            take["lossy"] = main["lossy"]
                    if warning:
                        take["warning"] = warning
                    elif snap.get("error"):
                        take["error"] = snap["error"].get("message") or snap["error"].get("code")
            m["updated"] = _now()
        _mutate(ctx["pdir"], put)
    except Exception:
        pass


def _verdict_line(sid: Any, take: Any) -> "re.Pattern[str]":
    """The line the sender asks Muse to start its reply with: 'K05 take 1 — PASS'."""
    return re.compile(rf"{re.escape(str(sid))}\s+take\s+{int(take)}\**\s*[—–:\-]*\s*\**\s*(PASS|CONDITIONAL|FAIL)", re.I)


def _recover_job(job: Dict[str, Any], handle: Any, ctx: Dict[str, Any], folder: str, save_as: str, skip: Any) -> None:
    """Watch the take's chat after the point it was sent, and save the file Muse finishes (or finished late) into the project.
    Polls until a file shows up or the watch time (ctx['watch_seconds']) runs out, then waits briefly for Muse's verdict line."""
    _record_recover_start(ctx, job)
    dl._touch(job, _on_finish=lambda final: _record_end(ctx, final))
    asked = _verdict_line(ctx["sid"], ctx["take"])
    wanted = (".mp4", ".mov", ".webm", ".m4v") if ctx["kind"] == "clip" else (".webp", ".png", ".jpg", ".jpeg")
    used = set(ctx.get("used_paths") or ())
    scope = {"session_id": ctx["session_id"]}
    started = time.monotonic()
    watch_until = started + float(ctx.get("watch_seconds") or 0)
    picked: Optional[str] = None
    grace_until = 0.0
    reply_text = ""
    try:
        dl._touch(job, thread=ctx["session_id"], baseline_seq=ctx["baseline_seq"],
                  stage=f"watching Muse's chat for this take's file (up to {int(float(ctx.get('watch_seconds') or 0))} s)")
        while True:
            events = dl._retry(handle, lambda gw: dl._new_events(gw, scope, ctx["baseline_seq"]))
            if ctx.get("until_seq") is not None:
                events = [e for e in events if (e.get("seq") or 0) <= ctx["until_seq"]]
            replies = [e for e in events if dl.is_reply(e, ctx["baseline_seq"])]
            if replies:
                best = next((e for e in reversed(replies) if asked.search(dl._event_row(e)["text"] or "")), replies[-1])
                row = dl._event_row(best)
                if row["text"] != reply_text:
                    reply_text = row["text"]
                    dl._touch(job, reply={"seq": row["seq"], "text": row["text"]})
            now = time.monotonic()
            if picked is None:
                paths = [p for p in dl.extract_media_paths(events, ctx["baseline_seq"], skip)
                         if p.lower().endswith(wanted) and p not in used]
                if paths:
                    picked = paths[0]
                    dl._touch(job, stage="downloading the file Muse finished")
                    dl._fetch_into_job(job, handle, picked, False, folder, save_as)
                    if len(paths) > 1:
                        dl._touch(job, note=f"{len(paths) - 1} more file(s) in that part of the chat were left alone: {', '.join(paths[1:4])}")
                    grace_until = time.monotonic() + VERDICT_GRACE_SECONDS
                    continue                                        # look once more right away for the verdict line
            if picked is not None:
                if asked.search(reply_text or "") or now >= grace_until:
                    break
                dl._touch(job, stage="file saved; waiting for Muse's verdict line")
            elif now >= watch_until:
                break
            else:
                dl._touch(job, stage=f"watching Muse's chat ({int(now - started)} s so far, no file yet)")
            time.sleep(min(5.0, max(0.05, (grace_until if picked is not None else watch_until) - time.monotonic())))
    finally:
        handle.close()
    if not any(f.get("ok") for f in job["files"]):
        dl._finish(job, "failed" if picked else "no_files", stage="nothing recovered",
                   note=("Muse announced no file for this take in the chat within the watch time (it may still be generating, "
                         "or it came after another shot was sent in the same chat). Call muse_shot_recover again later, "
                         "or make the take again."))


def _record_recover_start(ctx: Dict[str, Any], job: Dict[str, Any]) -> None:
    def put(m: Dict[str, Any]) -> None:
        shot = m[KIND_KEY[ctx["kind"]]][ctx["sid"]]
        for take in shot["takes"]:
            if take["take"] == ctx["take"]:
                take.setdefault("earlier_attempts", []).append(_attempt_summary(ctx["before"]))
                take.update(state="running", job_id=job["job_id"], recovering_at=_now())
        m["updated"] = _now()
    try:
        _mutate(ctx["pdir"], put)
    except Exception:
        pass


def tool_shot_recover(client: Any, project: Any, kind: Any, shot_id: Any, take: Any, wait_seconds: Any,
                      watch_minutes: Any = 3.0) -> Dict[str, Any]:
    try:
        pdir = _project_dir(project)
        kind = _kind(kind)
        if kind == "audio":
            raise ShotError("NOT_SUPPORTED", "Audio shots are not run by the shot runner yet.")
        dl._number(wait_seconds, "wait_seconds")
        watch = dl._number(watch_minutes, "watch_minutes") * 60.0
        if watch > 30 * 60:
            raise MCPInputError("watch_minutes must be at most 30")
        if take is not None and (isinstance(take, bool) or not isinstance(take, int) or not 1 <= take <= 20):
            raise MCPInputError("take must be a whole number from 1 to 20")
        with _LOCK:
            m = _load_reaped(pdir)
            shot = _shot(m, kind, shot_id)
            takes = shot.get("takes", [])
            if take is None:
                free = [t for t in takes if t.get("state") in RECOVERABLE]
                if not free:
                    raise ShotError("NOTHING_TO_RECOVER", f"{kind} {shot['id']} has no take that timed out or came back empty.")
                entry = free[-1]
            else:
                entry = next((t for t in takes if t["take"] == take), None)
                if entry is None:
                    raise ShotError("NO_SUCH_TAKE", f"{kind} {shot['id']} has no take {take}.")
            if entry.get("state") not in RECOVERABLE:
                raise ShotError("NOT_RECOVERABLE", f"{kind} {shot['id']} take {entry['take']} is {entry.get('state')}; only a take that "
                                "timed out, failed or came back empty can be recovered.")
            if not entry.get("session_id") or entry.get("baseline_seq") is None:
                raise ShotError("NO_RECOVERY_INFO", "This take was made before recovery was possible (no chat position saved). "
                                "Use muse_collect on the project's chat, or make the take again.")
            number = entry["take"]
            same_chat = [t2 for kind2 in ("ref", "keyframe", "clip") for sh2 in m[KIND_KEY[kind2]].values() for t2 in sh2.get("takes", [])
                         if t2.get("session_id") == entry["session_id"]]
            later = [t2["baseline_seq"] for t2 in same_chat if isinstance(t2.get("baseline_seq"), int) and t2["baseline_seq"] > entry["baseline_seq"]]
            before = copy.deepcopy(entry)
            entry["state"] = "starting"                       # holds the take while the job starts, like a run does
            entry["at"] = _now()
            m["updated"] = _now()
            _save(pdir, m)
            starting_key = (pdir, kind, shot["id"], number)
            _STARTING.add(starting_key)
            ctx = {"pdir": pdir, "kind": kind, "sid": shot["id"], "take": number, "retake": bool(entry.get("retake")), "recover": True,
                   "session_id": entry["session_id"], "baseline_seq": entry["baseline_seq"],
                   "until_seq": min(later) if later else None, "before": before, "watch_seconds": watch,
                   "used_paths": [t2["muse_path"] for t2 in same_chat if t2.get("muse_path")]}
        started = False
        try:
            folder = os.path.join(pdir, KIND_DIR[kind])
            os.makedirs(folder, exist_ok=True)
            save_as = f"{shot['id']}{'' if number == 1 else f'_take{number}'}{KIND_EXT[kind]}"
            dl.target_name("workspace/x.webp" if kind in IMAGE_KINDS else "workspace/x.mp4", save_as)
            skip = dl.UPLOAD_PREFIXES if before.get("attached") else ()
            snap = dl._start(client, "recover", _recover_job, {"prompt": f"recover {kind} {shot['id']} take {number}", "dest": folder,
                                                               "shot": f"{kind}:{shot['id']}:{number}"},
                             ctx, folder, save_as, skip, wait_seconds=wait_seconds)
            started = bool(snap.get("job_id"))
            snap["shot"] = {"project": os.path.basename(pdir), "kind": kind, "id": shot["id"], "take": number,
                            "planned_file": os.path.join(folder, save_as)}
            return snap
        finally:
            _STARTING.discard(starting_key)
            if not started:
                def undo(m2: Dict[str, Any]) -> None:
                    for t in m2[KIND_KEY[kind]][shot["id"]]["takes"]:
                        if t["take"] == number and t.get("state") == "starting":
                            t.clear()
                            t.update(before)
                _mutate(pdir, undo)
    except Exception as exc:
        return _fail(exc)


# --------------------------------------------------------------------------
# QA gate: review, approval, status
# --------------------------------------------------------------------------

def tool_shot_review(project: Any, kind: Any, shot_id: Any, take: Any, verdict: Any, usable_from: Any, usable_to: Any,
                     note: Any, selected: Any) -> Dict[str, Any]:
    try:
        pdir = _project_dir(project)
        kind = _kind(kind)
        if isinstance(take, bool) or not isinstance(take, int) or take < 1:
            raise MCPInputError("take must be a whole number >= 1")
        v = verdict.strip().upper() if isinstance(verdict, str) else None
        if v is not None and v not in VERDICTS:
            raise MCPInputError("verdict must be PASS, CONDITIONAL or FAIL")
        if (usable_from is None) != (usable_to is None):
            raise MCPInputError("give both usable_from and usable_to, or neither")
        window = None
        if usable_from is not None:
            for name, val in (("usable_from", usable_from), ("usable_to", usable_to)):
                if isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0:
                    raise MCPInputError(f"{name} must be a number of seconds >= 0")
            if usable_to <= usable_from:
                raise MCPInputError("usable_to must be greater than usable_from")
            window = [float(usable_from), float(usable_to)]
        if note is not None and (not isinstance(note, str) or len(note) > 800):
            raise MCPInputError("note must be text of at most 800 characters")
        if selected is not None and not isinstance(selected, bool):
            raise MCPInputError("selected must be true or false")

        def put(m: Dict[str, Any]) -> Dict[str, Any]:
            shot = _shot(m, kind, shot_id)
            entry = next((t for t in shot["takes"] if t["take"] == take), None)
            if entry is None or entry.get("state") != "done":
                raise ShotError("NO_SUCH_TAKE", f"{kind} {shot_id} take {take} is not a finished take.")
            claude = dict(entry.get("claude") or {})
            if v is not None:
                claude["verdict"] = v
            if window is not None:
                claude["usable"] = window
            if note:
                claude["note"] = note.strip()
            claude["at"] = _now()
            entry["claude"] = claude
            revoked = False
            if selected is True:
                if claude.get("verdict") == "FAIL":
                    raise ShotError("CANNOT_SELECT_FAIL", "A take reviewed as FAIL cannot be the selected one.")
                before = _selected(shot)
                for other in shot["takes"]:
                    other["selected"] = other["take"] == take
                stage = "refs" if kind == "ref" else "keyframes"
                if kind in IMAGE_KINDS and before and before["take"] != take and m["stages"][stage].get("approved"):
                    m["stages"][stage] = {"approved": False, "at": _now(), "quote": "",
                                          "revoked_because": f"{kind} {shot['id']} selection changed to take {take}"}
                    revoked = stage
            elif selected is False:
                entry["selected"] = False
            m["updated"] = _now()
            out = {"ok": True, "kind": kind, "shot": shot["id"], "take": take, "claude": claude,
                   "muse_verdict": entry.get("muse_verdict"), "selected": bool(entry.get("selected"))}
            if revoked == "keyframes":
                out["keyframes_approval_revoked"] = ("The keyframe selection changed, so the user's keyframe approval was withdrawn; "
                                                     "clips made from the old keyframe are marked stale.")
            elif revoked == "refs":
                out["refs_approval_revoked"] = ("The reference selection changed, so the user's reference approval was withdrawn; "
                                                "keyframes made with the old reference need their review again.")
            return out
        return _mutate(pdir, put)
    except Exception as exc:
        return _fail(exc)


def tool_stage_approve(project: Any, stage: Any, user_quote: Any, approved: bool) -> Dict[str, Any]:
    try:
        pdir = _project_dir(project)
        if stage not in STAGES:
            raise MCPInputError("stage must be 'refs' or 'keyframes'")
        quote = user_quote.strip() if isinstance(user_quote, str) else ""
        if approved and len(quote) < 2:
            raise ShotError("QUOTE_REQUIRED", "Approval is the user's call: pass their own words (user_quote) so the record shows they said yes.")
        if len(quote) > 300:
            raise MCPInputError("user_quote must be at most 300 characters")

        def put(m: Dict[str, Any]) -> Dict[str, Any]:
            if approved and stage == "refs":
                waiting = [sid for sid, s in m["refs"].items() if not _selected(s) and not _ref_on_disk(pdir, sid, s)]
                if waiting:
                    raise ShotError("NOT_READY", "These character references have no selected take yet: " + ", ".join(waiting)
                                    + ". Generate and review them first (muse_shot_run kind='ref').")
                absent = _attach_problems(pdir, m)[0]
                if absent:
                    raise ShotError("NOT_READY", "These reference files are not in the project folder yet: " + ", ".join(absent))
            if approved and stage == "keyframes":
                missing = [sid for sid, s in m["keyframes"].items() if not _selected(s)]
                if missing:
                    raise ShotError("NOT_READY", "These keyframes have no selected take yet: " + ", ".join(missing)
                                    + ". Generate and review them first.")
            m["stages"][stage] = {"approved": bool(approved), "at": _now(), "quote": quote}
            m["updated"] = _now()
            return {"ok": True, "stage": stage, "approved": bool(approved), "quote": quote}
        return _mutate(pdir, put)
    except Exception as exc:
        return _fail(exc)


def _take_row(t: Dict[str, Any]) -> Dict[str, Any]:
    mv, cl = t.get("muse_verdict") or {}, t.get("claude") or {}
    row = {"take": t["take"], "state": t.get("state"), "muse": mv.get("verdict"), "claude": cl.get("verdict"),
           "selected": bool(t.get("selected")), "seconds": t.get("seconds_total"), "file": t.get("local")}
    if t.get("seconds_until_recovered") is not None:
        row["seconds"] = t["seconds_until_recovered"]            # a recovered take's own timer stopped at the timeout
        row["seconds_note"] = "from sending to recovering the file (Muse's own generation time is shorter)"
    if mv.get("use_windows"):
        row["muse_windows"] = mv["use_windows"]
    elif mv.get("use_window"):
        row["muse_windows"] = [mv["use_window"]]
    if cl.get("usable"):
        row["usable"] = cl["usable"]
    if t.get("retake"):
        row["retake"] = True
    if t.get("measured"):
        row["measured"] = t["measured"]
    if t.get("recovered"):
        row["recovered"] = True
    if t.get("orphaned"):
        row["interrupted"] = True
    if t.get("state") in RECOVERABLE and t.get("baseline_seq") is not None and t.get("session_id"):
        row["can_recover"] = "muse_shot_recover may still fetch this take's file from Muse's chat"
    if t.get("warning"):
        row["warning"] = t["warning"]
    if (mv.get("verdict") in ("PASS", "CONDITIONAL") and cl.get("verdict") == "FAIL") or \
       (mv.get("verdict") == "FAIL" and cl.get("verdict") == "PASS"):
        row["disagree"] = True
    return row


def tool_shots_status(project: Any) -> Dict[str, Any]:
    try:
        pdir = _project_dir(project)
        m = _load_reaped(pdir)
        rows: List[Dict[str, Any]] = []
        selected_seconds = 0.0
        total_seconds = 0.0
        for kind in ("ref", "keyframe", "clip"):
            for sid, shot in m[KIND_KEY[kind]].items():
                takes = shot.get("takes", [])
                pick = _selected(shot)
                retakes = len([t for t in takes if t["take"] > int(shot.get("planned_takes") or 1) and t.get("state") in LIVE_STATES])
                row: Dict[str, Any] = {"kind": kind, "id": sid, "planned_takes": shot.get("planned_takes"),
                                       "takes": [_take_row(t) for t in takes], "selected_take": pick["take"] if pick else None,
                                       "retakes_used": retakes}
                if kind == "clip" and pick:
                    kf = m["keyframes"].get(shot.get("keyframe") or sid)
                    kpick = _selected(kf) if kf else None
                    if kpick and pick.get("from_keyframe_take") not in (None, kpick["take"]):
                        row["stale"] = "the selected keyframe take changed after this clip was made"
                    mine = (pick.get("claude") or {}).get("usable")
                    mv = pick.get("muse_verdict") or {}
                    windows = [mine] if mine else (mv.get("use_windows") or ([mv["use_window"]] if mv.get("use_window") else []))
                    selected_seconds += sum(w[1] - w[0] for w in windows)
                rows.append(row)
                total_seconds += sum(t.get("seconds_total") or 0 for t in takes)
        return {"ok": True, "project": m["project"], "label": m["label"], "chat": m["chat"], "stages": m["stages"],
                "shots": rows, "selected_usable_seconds": round(selected_seconds, 1),
                "muse_seconds_spent": round(total_seconds, 1), "next": _next_step(m, pdir)}
    except Exception as exc:
        return _fail(exc)


def _recover_hint(shot: Dict[str, Any]) -> str:
    stuck = [t["take"] for t in shot.get("takes", []) if t.get("state") in RECOVERABLE and t.get("baseline_seq") is not None]
    return f" [take {stuck[-1]} had no file: try muse_shot_recover first]" if stuck else ""


def _next_step(m: Dict[str, Any], pdir: Optional[str] = None) -> str:
    refs, kfs, stages = m.get("refs", {}), m["keyframes"], m["stages"]

    def have(sid: str) -> bool:                 # a reference file already in refs/ (never generated here) counts as made
        return bool(pdir and _ref_on_disk(pdir, sid, refs[sid]))
    todo_refs = [sid for sid, s in refs.items() if not any(t.get("state") == "done" for t in s["takes"]) and not have(sid)]
    if todo_refs:
        return "Step 0: make the character references with muse_shot_run kind='ref': " + ", ".join(todo_refs)
    unselected_refs = [sid for sid, s in refs.items() if not _selected(s) and not have(sid)]
    if unselected_refs:
        return "Review the character references (muse_shot_review, selected=true on the one the user accepts): " + ", ".join(unselected_refs)
    todo = [sid for sid, s in kfs.items() if not any(t.get("state") == "done" for t in s["takes"])]
    if todo:
        needs_refs = [sid for sid in todo if refs or any(_norm_rel(a).lower().startswith("refs/") for a in kfs[sid].get("attach", []))]
        if needs_refs and not stages["refs"]["approved"]:
            return "STOP: reference images must be approved by the user first (muse_stage_approve 'refs'). Shots waiting: " + ", ".join(needs_refs)
        return "Run keyframes with muse_shot_run: " + ", ".join(sid + _recover_hint(kfs[sid]) for sid in todo)
    unselected = [sid for sid, s in kfs.items() if not _selected(s)]
    if unselected:
        return "Review the keyframes (muse_shot_review, selected=true on the one the user accepts): " + ", ".join(unselected)
    if not stages["keyframes"]["approved"]:
        return "STOP: ask the user to approve the keyframes, then call muse_stage_approve 'keyframes' with their words."
    clips = m["clips"]
    need = []
    for sid, s in clips.items():
        done = len([t for t in s["takes"] if t.get("state") == "done" and t["take"] <= int(s.get("planned_takes") or 1)])
        if done < int(s.get("planned_takes") or 1):
            need.append(f"{sid} ({done}/{s.get('planned_takes')})" + _recover_hint(s))
    if need:
        return "Run clips with muse_shot_run: " + ", ".join(need)
    unrated = [sid for sid, s in clips.items() if s["takes"] and not _selected(s)]
    if unrated:
        return "Review the clips and select the best take: " + ", ".join(unrated)
    return "All planned shots are made and selected."


# --------------------------------------------------------------------------
# MCP tools
# --------------------------------------------------------------------------

def register_shots(mcp: Any, get_client: Any) -> None:
    @mcp.tool()
    async def muse_project_import(project: str, prompt_file: str, label: Optional[str] = None,
                                  chat: Optional[str] = None, replace: bool = False,
                                  account: Optional[str] = None) -> Dict[str, Any]:
        """Read a project's prompt file (ALL_PROMPTS_MUSE_vN.md layout) into shots.json. Local only, nothing is sent to Muse.

        project: folder name inside MUSE_PROJECTS_ROOT (created with refs/ keyframes/ clips/ voice/).
        prompt_file: the .md inside that folder. Shots come from '### ID' headings under '## STEP n'
        sections (character references, keyframes, clips, music), each with its prompt in a ``` block.
        '(attach `a.png` and `b.png`)' lists reference images (any case; 'and', commas or '&' between
        paths); a '### `refs\\man.png`' heading under a references step is a reference Muse makes;
        '(start frame `path`)' names a clip's keyframe. A step intro line 'Every clip: ...' (or 'For every
        clip: ...') is added in front of every shot of that step; 'attach the same refs' in a clips step
        makes each clip attach its keyframe's refs. The result lists the shared rules it found, intro text
        it did not send, and warnings (missing reference files, prompts that mention a reference but
        attach nothing). label is the project name used in messages to Muse (default: the title before
        the first ' — '); chat is the Muse chat title (default: label).
        replace=true re-reads the file and keeps takes already made.
        A project is tied to the account that imports it; another account cannot run or change it.
        account: which Muse account the project belongs to; needed when several are set up (see muse_accounts).
        """
        return await accounts.call(account, lambda: tool_project_import(project, prompt_file, label, chat, replace))

    @mcp.tool()
    async def muse_shot_run(project: str, kind: str, shot: str, take: Optional[int] = None, fix: Optional[str] = None,
                            user_ok: Optional[str] = None, wait_seconds: float = 60, max_wait_minutes: float = 30,
                            queue_minutes: float = 10, force: bool = False,
                            account: Optional[str] = None) -> Dict[str, Any]:
        """Make one take of one shot in the project's own Muse chat, save it into the project folder, and record it in shots.json.

        kind: 'ref' (a character reference from Step 0, saved as refs/ID.png), 'keyframe' (keyframes/ID.png) or
        'clip' (clips/ID.mp4, then ID_take2.mp4 ...). Images are saved lossless; the untouched Muse original stays
        in the download folder. take defaults to the next number; re-making a take moves its old file to
        _superseded/ (nothing is deleted). Sends the proven wording, the step's shared rules, the shot's prompt and
        its reference images (images always carry the 1152x2048 size line); clips start from the selected
        keyframe's Muse path.
        Gates: keyframes need the Step 0 references approved when the project has any, clips need the keyframes
        approved (muse_stage_approve); a shot attaching refs/ needs the refs approved; a shot attaching a ref or
        keyframe that this project makes waits until that one has a selected take (and uses it).
        Retakes: a take beyond the planned ones needs fix= (one thing to change); after one retake the next needs
        the user's own words in user_ok. Returns the running job; poll muse_job_status, then muse_shots_status.
        account: which Muse account the project belongs to; needed when several are set up (see muse_accounts).
        """
        return await accounts.call(account, lambda: tool_shot_run(
            get_client(), project, kind, shot, take, fix, user_ok, wait_seconds, max_wait_minutes, queue_minutes, force))

    @mcp.tool()
    async def muse_shot_recover(project: str, kind: str, shot: str, take: Optional[int] = None,
                                wait_seconds: float = 60, watch_minutes: float = 3,
                                account: Optional[str] = None) -> Dict[str, Any]:
        """Fetch the file Muse finished AFTER a take timed out (or came back empty), into the project, and finish the take.

        Reads the project's chat from where that take was sent, saves the first matching new file as the take's normal
        file name (clips/ID.mp4, keyframes/ID.png ...), takes Muse's verdict from its reply, measures the clip, and marks
        the take done. take defaults to the latest take with no file. Nothing is sent to Muse. Only files announced before
        the next shot was sent in the same chat can be attributed to this take; a file already used by another take is
        never reused. Without this, a timed-out take wastes the generation. A take with no file never uses up a planned
        take or a retake: its number is simply free to run again.

        If Muse has not finished yet, the job keeps watching the chat for up to watch_minutes (default 3, 0 = look once)
        and then waits a little for Muse's verdict line. wait_seconds is only how long this call blocks before returning
        the running job; poll it with muse_job_status. While it runs, that take number cannot be run again.
        account: which Muse account the project belongs to; needed when several are set up (see muse_accounts).
        """
        return await accounts.call(account, lambda: tool_shot_recover(
            get_client(), project, kind, shot, take, wait_seconds, watch_minutes))

    @mcp.tool()
    async def muse_shot_review(project: str, kind: str, shot: str, take: int, verdict: Optional[str] = None,
                               usable_from: Optional[float] = None, usable_to: Optional[float] = None,
                               note: Optional[str] = None, selected: Optional[bool] = None,
                               account: Optional[str] = None) -> Dict[str, Any]:
        """Record Claude's own check of a finished take (after looking at the frames) and pick the selected take.

        verdict: PASS, CONDITIONAL or FAIL (Muse's own grade is stored automatically next to it).
        usable_from/usable_to: seconds of the clip that are safe to use. selected=true makes this the one take
        used downstream (others of the same shot are unselected); a FAIL take cannot be selected.
        account: which Muse account the project belongs to; needed when several are set up (see muse_accounts).
        """
        return await accounts.call(account, lambda: tool_shot_review(
            project, kind, shot, take, verdict, usable_from, usable_to, note, selected))

    @mcp.tool()
    async def muse_stage_approve(project: str, stage: str, user_quote: str = "", approved: bool = True,
                                 account: Optional[str] = None) -> Dict[str, Any]:
        """Record that the user approved a stage ('refs' or 'keyframes'), opening the next gate.

        Only call this after the user has said yes in chat, and pass their words as user_quote. 'refs' needs every
        character reference to have a selected take and the reference photos you supply to be in refs/;
        'keyframes' needs every keyframe to have a selected take. approved=false closes the gate again
        (for example after a keyframe is re-rolled).
        account: which Muse account the project belongs to; needed when several are set up (see muse_accounts).
        """
        return await accounts.call(account, lambda: tool_stage_approve(project, stage, user_quote, approved))

    @mcp.tool()
    async def muse_shots_status(project: str, account: Optional[str] = None) -> Dict[str, Any]:
        """Show a project's shots.json at a glance: stages, every take with Muse's and Claude's verdicts, the selected
        takes, usable seconds, time spent, stale clips, and the next step.
        account: which Muse account the project belongs to; needed when several are set up (see muse_accounts).
        """
        return await accounts.call(account, lambda: tool_shots_status(project))
