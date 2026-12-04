"""Muse media tools: download any file, generate-and-fetch, collect, job status,
named chats and a timing log.

All file access on the Muse VM is read-only (fs.stat and fs.read). Files land
in MUSE_DOWNLOAD_DIR (default ~/muse-downloads). A call may pass `dest` to put
files in a sub-folder instead, but only inside MUSE_PROJECTS_ROOT (default:
the download folder itself); anything that resolves outside that root is
refused. `save_as` renames the saved file (never overwrites: a taken name gets
a -1, -2 suffix).

Heavy work runs in background threads inside this MCP server process, so a
multi-GB video never has to fit inside one tool call. Tools return a job
snapshot; poll muse_job_status for progress. Jobs live as long as the server
process (Claude Desktop) stays open. Every finished job also appends one line
to muse_usage_log.jsonl in the download folder.
"""

import base64
import contextvars
import copy
import json
import os
import re
import shutil
import statistics
import threading
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Collection, Dict, List, Optional, Tuple

from cli import is_reply
from muse import AuthError, GatewayError

from . import accounts
from .client import MCPInputError, _error, _event_row, _exception_error, redact
from .config import resolve_thread

CHUNK_SIZES = (1024 * 1024, 256 * 1024, 64 * 1024)
MAX_RETRIES = 6
MIN_FREE_MARGIN = 64 * 1024 * 1024
MEDIA_EXT = r"(?:webp|png|jpe?g|gif|mp4|mov|webm|mkv|m4v|mp3|wav|m4a|aac|ogg|flac)"
_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_-])workspace/[^\s\"'<>()\[\]\\|]+\." + MEDIA_EXT + r"(?![A-Za-z0-9])",
    re.IGNORECASE,
)
DELIVERY_NOTE = (
    "\n\n[Delivery note: save every generated file in your workspace, show each one "
    "in this chat as a normal media item, and name its workspace/ path in your reply. "
    "Do not create public share links.]"
)


# --------------------------------------------------------------------------
# settings and paths
# --------------------------------------------------------------------------

def download_dir() -> str:
    """The download folder: the current account's own when accounts are set up, else MUSE_DOWNLOAD_DIR."""
    acct = accounts.current()
    if acct is not None:
        return acct.download_dir
    return os.path.expanduser(os.environ.get("MUSE_DOWNLOAD_DIR", "~/muse-downloads"))


def max_bytes() -> int:
    """0 means no size limit (default). Set MUSE_DOWNLOAD_MAX_BYTES to add one."""
    try:
        return max(0, int(os.environ.get("MUSE_DOWNLOAD_MAX_BYTES", "0")))
    except ValueError:
        return 0


def projects_root() -> str:
    """Folders chosen with `dest` must stay inside this root (default: the download folder)."""
    acct = accounts.current()
    if acct is not None:
        return acct.projects_root
    raw = os.environ.get("MUSE_PROJECTS_ROOT", "").strip()
    return os.path.expanduser(raw) if raw else download_dir()


def projects_root_is_set() -> bool:
    """True when the projects root was chosen (for the account, or with MUSE_PROJECTS_ROOT) and not just the download folder."""
    acct = accounts.current()
    if acct is not None:
        return acct.projects_root_explicit
    return bool(os.environ.get("MUSE_PROJECTS_ROOT", "").strip())


def usage_log_file() -> str:
    return os.path.join(download_dir(), "muse_usage_log.jsonl")


_MEDIA_EXTS = {".webp", ".png", ".jpg", ".jpeg", ".gif", ".mp4", ".mov", ".webm", ".mkv",
               ".m4v", ".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"}
_RESERVED_NAME = re.compile(r"(?i)^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\..*)?$")
_BAD_CHARS = re.compile(r'[<>"|?*\x00-\x1f]')
_IMAGE_CONVERT = {".webp": {".jpg", ".png"}, ".png": {".jpg"}, ".jpg": {".png"}}


def _inside(root: str, path: str) -> bool:
    r = os.path.normcase(os.path.realpath(root)).rstrip(os.sep)
    p = os.path.normcase(os.path.realpath(path))
    return p == r or p.startswith(r + os.sep)


def resolve_dest(dest: Optional[str]) -> str:
    """Folder to save into (created if needed). None means the download folder.

    A relative dest is placed under MUSE_PROJECTS_ROOT. A full path is accepted
    only if it resolves (symlinks included) to somewhere inside that root.
    """
    if dest is None or (isinstance(dest, str) and not dest.strip()):
        return download_dir()
    if not isinstance(dest, str):
        raise MCPInputError("dest must be a folder path as text")
    root = projects_root()
    if projects_root_is_set() and not os.path.isdir(root):
        raise MCPInputError("MUSE_PROJECTS_ROOT does not exist: " + root)
    text = dest.strip().replace("\\", "/")
    if _BAD_CHARS.search(text):
        raise MCPInputError("dest contains a character that is not allowed in a folder name")
    if os.path.isabs(text):
        candidate = os.path.normpath(text)
    else:
        if re.match(r"^[A-Za-z]:", text) or text.startswith("/"):
            raise MCPInputError("dest must be a relative folder or a full path inside MUSE_PROJECTS_ROOT")
        parts = [x for x in text.split("/") if x and x != "."]
        if any(x == ".." or x.endswith((".", " ")) or ":" in x or _RESERVED_NAME.match(x) for x in parts):
            raise MCPInputError("dest has a folder name that is not allowed")
        candidate = os.path.join(root, *parts)
    if not _inside(root, candidate):
        raise MCPInputError("dest must stay inside MUSE_PROJECTS_ROOT (" + root + ")")
    try:
        os.makedirs(candidate, exist_ok=True)
    except OSError as exc:
        raise MCPInputError("cannot create dest folder: " + (exc.strerror or "error")) from exc
    return candidate


def _norm_ext(ext: str) -> str:
    ext = ext.lower()
    return ".jpg" if ext == ".jpeg" else ext


def _pillow_ok() -> bool:
    try:
        import PIL.Image  # noqa: F401
        return True
    except Exception:
        return False


def _safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", name) or "muse-file"


def target_name(muse_path: str, save_as: Optional[str], index: int = 1) -> Dict[str, Any]:
    """Final file name for a download, whether an image conversion is wanted, and a note.

    save_as is a file name only. Without a media extension the Muse file's own
    extension is added. An image may be converted (webp to jpg/png, png to jpg,
    jpg to png) when Pillow is installed; anything else keeps its extension.
    index > 1 adds _2, _3 ... so several files from one call do not collide.
    """
    src = os.path.basename(muse_path)
    src_ext = _norm_ext(os.path.splitext(src)[1])
    if save_as is None or (isinstance(save_as, str) and not save_as.strip()):
        return {"name": src, "convert": False, "note": None}
    if not isinstance(save_as, str):
        raise MCPInputError("save_as must be text")
    text = save_as.strip()
    if "/" in text or "\\" in text:
        raise MCPInputError("save_as is a file name only; use dest for folders")
    stem, ext = os.path.splitext(text)
    ext = _norm_ext(ext)
    if ext in {_norm_ext(e) for e in _MEDIA_EXTS}:
        want = ext
    else:
        stem, want = text, src_ext
    if index > 1:
        stem = f"{stem}_{index}"
    stem = re.sub(r"[^A-Za-z0-9._-]", "_", stem).strip(". ")
    if not stem:
        raise MCPInputError("save_as has no usable file name")
    convert, note = False, None
    if want != src_ext:
        if want in _IMAGE_CONVERT.get(src_ext, ()):
            if _pillow_ok():
                convert = True
            else:
                want, note = src_ext, "Pillow is not installed on this PC, so the image kept its original format"
        else:
            note = f"cannot change {src_ext or 'this file'} to {want}; kept {src_ext or 'the original'}"
            want = src_ext
    return {"name": stem + want, "convert": convert, "note": note}


def _convert_image(src: str, dst: str, ext: str) -> Dict[str, Any]:
    """Write a converted copy of src. src (the byte-exact Muse original) is never touched.

    PNG keeps every decoded pixel exactly (lossless). JPEG is always a lossy re-encode;
    it uses the highest quality, no chroma subsampling, and keeps any ICC profile/EXIF.
    Returns a dict describing what was done, for the tool result.
    """
    from PIL import Image
    with Image.open(src) as im:
        im.load()
        icc = im.info.get("icc_profile")
        exif = im.info.get("exif")
        if ext == ".jpg":
            opts: Dict[str, Any] = {"quality": 100, "subsampling": 0, "optimize": True}
            if icc:
                opts["icc_profile"] = icc
            if exif:
                opts["exif"] = exif
            im.convert("RGB").save(dst, "JPEG", **opts)
            return {"lossy": True, "encoder": "JPEG quality 100, 4:4:4"}
        opts = {"compress_level": 6}
        if icc:
            opts["icc_profile"] = icc
        mode = im.mode if im.mode in ("RGB", "RGBA", "L", "LA") else "RGBA" if "A" in im.mode else "RGB"
        im.convert(mode).save(dst, "PNG", **opts)
        return {"lossy": False, "encoder": "PNG (lossless copy of the decoded pixels)"}


def normalize_path(value: str) -> str:
    """Accept workspace/..., /workspace/..., sandbox://workspace/... or a /media/raw/ link."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("path must be a non-empty string")
    p = value.strip().split("?", 1)[0].split("#", 1)[0].replace("\\", "/")
    if "/media/raw/" in p:
        p = p.split("/media/raw/", 1)[1]
    p = urllib.parse.unquote(p)
    if p.startswith("sandbox://"):
        p = p[len("sandbox://"):]
    parts = [x for x in p.split("/") if x]
    if not parts or parts[0] != "workspace" or ".." in parts or "." in parts:
        raise ValueError("path must point inside workspace/ on the Muse VM")
    if any("\x00" in x for x in parts):
        raise ValueError("path contains an invalid character")
    return "/".join(parts)


_DEST_LOCK = threading.Lock()


def _reserve_dest(folder: str, name: str) -> str:
    """Pick a name that is free (final and .part) and reserve it with an empty .part file."""
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", name) or "muse-file"
    stem, ext = os.path.splitext(safe)
    with _DEST_LOCK:
        dest, n = os.path.join(folder, safe), 1
        while os.path.exists(dest) or os.path.exists(dest + ".part"):
            dest = os.path.join(folder, f"{stem}-{n}{ext}")
            n += 1
        open(dest + ".part", "wb").close()
        return dest


# --------------------------------------------------------------------------
# local manifest: remembers what was already downloaded
# --------------------------------------------------------------------------

_MANIFEST_LOCK = threading.Lock()


def _manifest_file() -> str:
    return os.path.join(download_dir(), ".muse_manifest.json")


def _manifest_load() -> Dict[str, Any]:
    try:
        with open(_manifest_file(), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _manifest_get(muse_path: str, size: Optional[int]) -> Optional[Dict[str, Any]]:
    entry = _manifest_load().get(muse_path)
    if not isinstance(entry, dict):
        return None
    saved = entry.get("saved_to")
    if not saved or not os.path.isfile(saved):
        return None
    if size:
        recorded = entry.get("muse_bytes")
        if recorded is not None:
            if recorded != size:
                return None
        elif os.path.getsize(saved) != size:
            return None
    return entry


def _manifest_places(entry: Dict[str, Any]) -> List[str]:
    """Every local file known for one Muse file: the first save plus later copies."""
    places = [entry.get("saved_to")] + list(entry.get("copies") or [])
    return [p for p in places if isinstance(p, str) and os.path.isfile(p)]


def _manifest_put(muse_path: str, saved_to: str, muse_bytes: int) -> None:
    """Record a local file for muse_path. muse_bytes is the size on Muse (not the local size)."""
    with _MANIFEST_LOCK:
        data = _manifest_load()
        entry = data.get(muse_path)
        if (isinstance(entry, dict) and entry.get("muse_bytes", muse_bytes) == muse_bytes
                and entry.get("saved_to") and os.path.isfile(entry["saved_to"])):
            copies = [c for c in (entry.get("copies") or []) if c != saved_to]
            if saved_to != entry["saved_to"]:
                copies.append(saved_to)
            entry["copies"] = copies
            entry["muse_bytes"] = muse_bytes
        else:
            entry = {"saved_to": saved_to, "muse_bytes": muse_bytes, "at": int(time.time())}
        data[muse_path] = entry
        tmp = _manifest_file() + ".tmp"
        os.makedirs(os.path.dirname(tmp), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1)
        os.replace(tmp, _manifest_file())


def _same_path(a: str, b: str) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


# --------------------------------------------------------------------------
# gateway access with reconnect
# --------------------------------------------------------------------------

class GatewayHandle:
    """Owns one Gateway at a time and can drop it so the next call reconnects."""

    def __init__(self, client: Any) -> None:
        self._client = client
        self.config = client._config_loader()
        self._cm: Any = None
        self.gateway: Any = None

    def get(self) -> Any:
        if self.gateway is None:
            self._cm = self._client._gateway(self.config)
            self.gateway = self._cm.__enter__()
        return self.gateway

    def reset(self) -> None:
        cm, self._cm, self.gateway = self._cm, None, None
        if cm is not None:
            try:
                cm.__exit__(None, None, None)
            except Exception:
                pass

    close = reset


def _is_bad_request(exc: BaseException) -> bool:
    # "Refused WebSocket upgrade: 400" is the gateway refusing a connection (seen live, mid-job), not a bad request
    # of ours: it must be retried on a fresh connection.
    if "websocket upgrade" in str(exc).lower():
        return False
    status = getattr(exc, "status", None)
    return (
        isinstance(exc, GatewayError)
        and isinstance(status, int)
        and 400 <= status < 500
        and status not in (408, 429)
    )


def _retry(handle: GatewayHandle, operation: Callable[[Any], Any]) -> Any:
    """Run operation(gateway); on transient failures reconnect and try again."""
    delay = 1.0
    for attempt in range(MAX_RETRIES + 1):
        try:
            return operation(handle.get())
        except AuthError:
            raise
        except (TimeoutError, OSError, ConnectionError, GatewayError) as exc:
            if _is_bad_request(exc) or attempt >= MAX_RETRIES:
                raise
            handle.reset()
            time.sleep(delay)
            delay = min(delay * 2, 15.0)
    raise RuntimeError("unreachable")


def _call(handle: GatewayHandle, method: str, body: Dict[str, Any], timeout: float = 120) -> Dict[str, Any]:
    raw = _retry(handle, lambda gw: gw.request(method, body=body, timeout=timeout))
    doc = json.loads(raw) if raw else {}
    if not isinstance(doc, dict):
        raise RuntimeError(f"{method} returned an unexpected response")
    if doc.get("ok") is False:
        raise RuntimeError(f"{method} failed: {str(doc.get('error'))[:200]}")
    result = doc.get("result")
    return result if isinstance(result, dict) else {}


# --------------------------------------------------------------------------
# the downloader
# --------------------------------------------------------------------------

def download_file(
    handle: GatewayHandle,
    muse_path: str,
    progress: Optional[Callable[[int, int], None]] = None,
    force: bool = False,
    folder: Optional[str] = None,
    save_as: Optional[str] = None,
    index: int = 1,
) -> Dict[str, Any]:
    info = _call(handle, "fs.stat", {"path": muse_path})
    if info.get("kind") != "file":
        raise ValueError("path is not a file")
    size = int(info.get("size") or 0)
    limit = max_bytes()
    if limit and size > limit:
        raise ValueError(f"file is {size} bytes; MUSE_DOWNLOAD_MAX_BYTES limit is {limit}")

    folder = folder or download_dir()
    os.makedirs(folder, exist_ok=True)
    plan = target_name(muse_path, save_as, index)
    name = _safe_name(plan["name"])
    target = os.path.join(folder, name)

    def finish_record(dest: str, **extra: Any) -> Dict[str, Any]:
        rec: Dict[str, Any] = {"ok": True, "saved_to": dest, "bytes": os.path.getsize(dest), "source": muse_path}
        if plan.get("note"):
            rec["note"] = plan["note"]
        rec.update(extra)
        return rec

    if not force:
        known = _manifest_get(muse_path, size)
        if known:
            places = _manifest_places(known)
            for place in places:
                if _same_path(place, target):
                    return finish_record(place, skipped="already downloaded (use force=true to fetch again)")
            if not plan["convert"]:
                want = _norm_ext(os.path.splitext(name)[1])
                for place in places:
                    if _norm_ext(os.path.splitext(place)[1]) == want:
                        free = shutil.disk_usage(folder).free
                        if free < os.path.getsize(place) + MIN_FREE_MARGIN:
                            raise OSError(f"not enough free disk space in {folder}")
                        dest = _reserve_dest(folder, name)
                        part = dest + ".part"
                        try:
                            shutil.copyfile(place, part)
                            os.replace(part, dest)
                        finally:
                            if os.path.exists(part):
                                os.remove(part)
                        _manifest_put(muse_path, dest, size)
                        return finish_record(dest, reused="copied from a file already downloaded: " + place)
    if plan["convert"]:
        # Keep the byte-exact Muse original first (in the download folder), then derive the
        # converted copy from it, so a conversion never replaces the original.
        orig = download_file(handle, muse_path, progress, force, download_dir(), None, 1)
        original = orig["saved_to"]
        free = shutil.disk_usage(folder).free
        if free < os.path.getsize(original) * 4 + MIN_FREE_MARGIN:
            raise OSError(f"not enough free disk space in {folder}")
        dest = _reserve_dest(folder, name)
        part = dest + ".part"
        conv = dest + ".conv"
        try:
            detail = _convert_image(original, conv, _norm_ext(os.path.splitext(dest)[1]))
            os.replace(conv, dest)
        finally:
            for leftover in (part, conv):
                if os.path.exists(leftover):
                    os.remove(leftover)
        _manifest_put(muse_path, dest, size or os.path.getsize(original))
        extra = {
            "converted": f"{_norm_ext(os.path.splitext(muse_path)[1])} to {_norm_ext(os.path.splitext(dest)[1])}",
            "original": original,
            "lossy": detail["lossy"],
            "encoder": detail["encoder"],
        }
        if detail["lossy"]:
            extra["quality_note"] = ("JPEG is a lossy re-encode of Muse's lossy original; "
                                     "use the original or a .png for full quality")
        return finish_record(dest, **extra)
    free = shutil.disk_usage(folder).free
    if size and free < size + MIN_FREE_MARGIN:
        raise OSError(f"not enough free disk space in {folder}: need {size} bytes, have {free}")

    dest = _reserve_dest(folder, name)
    part = dest + ".part"
    conv = dest + ".conv"
    total = offset = chunk_i = 0
    try:
        with open(part, "wb") as fh:
            while True:
                try:
                    res = _call(handle, "fs.read", {"path": muse_path, "offset": offset, "len": CHUNK_SIZES[chunk_i]})
                except (GatewayError, RuntimeError) as exc:
                    smaller_may_help = _is_bad_request(exc) or not isinstance(exc, GatewayError)
                    if smaller_may_help and chunk_i + 1 < len(CHUNK_SIZES):
                        chunk_i += 1
                        continue
                    raise
                data = base64.b64decode(res.get("data_base64") or "")
                if data:
                    fh.write(data)
                    total += len(data)
                    offset += len(data)
                if limit and total > limit:
                    raise ValueError("file grew past MUSE_DOWNLOAD_MAX_BYTES")
                if progress:
                    progress(total, size)
                if res.get("eof") or not data:
                    break
        if size and total != size:
            raise RuntimeError(f"size mismatch: expected {size} bytes, saved {total}")
        os.replace(part, dest)
    finally:
        for leftover in (part, conv):
            if os.path.exists(leftover):
                os.remove(leftover)
    _manifest_put(muse_path, dest, total)
    return finish_record(dest)


# --------------------------------------------------------------------------
# finding media paths in chat events
# --------------------------------------------------------------------------

# Where Muse keeps what the person uploaded. A job that attached files ignores these paths, so a reply that merely
# names the reference ("saved at workspace/user/media_library/image/ref.png") is never mistaken for the new result.
UPLOAD_PREFIXES = ("workspace/user/", "workspace/user_files/")


def extract_media_paths(events: List[Dict[str, Any]], min_seq: int = 0, skip_prefixes: Tuple[str, ...] = (),
                        stale: Optional[Collection[str]] = None) -> List[str]:
    """Ordered, de-duplicated workspace media paths mentioned in non-user events.

    stale: paths an earlier request in this chat already received. A text line that only names one of them (Muse's
    "Saved to: ..." line for the previous shot, landing after the next request went out) is not a new file. A media
    item (delta.presentation) with that path still counts, so a file Muse makes again under the same name is not lost."""
    found: List[str] = []
    for ev in sorted((e for e in events if isinstance(e, dict)), key=lambda e: e.get("seq") or 0):
        if (ev.get("seq") or 0) <= min_seq:
            continue
        if ev.get("role") == "user" or ev.get("event_name") == "message.user":
            continue
        is_media_item = ev.get("event_name") == "delta.presentation"
        blob = json.dumps(ev, ensure_ascii=False)
        for match in _PATH_RE.findall(blob):
            try:
                path = normalize_path(match)
            except ValueError:
                continue
            if skip_prefixes and path.startswith(skip_prefixes):
                continue
            if stale and path in stale and not is_media_item:
                continue
            if path not in found:
                found.append(path)
    return found


# --------------------------------------------------------------------------
# background jobs
# --------------------------------------------------------------------------

_JOBS: Dict[str, Dict[str, Any]] = {}
_DONE: Dict[str, threading.Event] = {}
_JOBS_LOCK = threading.Lock()


def _new_job(kind: str, **fields: Any) -> Dict[str, Any]:
    job = {
        "job_id": uuid.uuid4().hex[:8],
        "kind": kind,
        "state": "running",
        "stage": "starting",
        "files": [],
        "_started": time.time(),
        "_ended": None,
        "_first_file": None,
        **fields,
    }
    acct = accounts.current()
    if acct is not None:
        job["account"] = acct.name
    with _JOBS_LOCK:
        _JOBS[job["job_id"]] = job
        _DONE[job["job_id"]] = threading.Event()
        finished = [j for j in _JOBS.values() if j["state"] != "running"]
        for old in sorted(finished, key=lambda j: j["_started"])[: max(0, len(finished) - 40)]:
            _JOBS.pop(old["job_id"], None)
            _DONE.pop(old["job_id"], None)
    return job


def _touch(job: Dict[str, Any], **fields: Any) -> None:
    with _JOBS_LOCK:
        job.update(fields)


def _finish(job: Dict[str, Any], state: str, **fields: Any) -> None:
    # An optional "_on_finish" hook sees the final state BEFORE the job is visible as finished, so anything
    # that records the outcome (the shot manifest) is already written when a poller sees "done".
    with _JOBS_LOCK:
        hook = job.pop("_on_finish", None)
        final = None
        if hook:
            final = copy.deepcopy(job)
            final.update(state=state, **fields)
            final["_ended"] = time.time()
    if hook:
        try:
            hook(final)
        except Exception:
            pass
    with _JOBS_LOCK:
        job.update(state=state, **fields)
        job["_ended"] = time.time()
        event = _DONE.get(job["job_id"])
    _log_job(job)
    if event:
        event.set()


def _snapshot(job: Dict[str, Any]) -> Dict[str, Any]:
    with _JOBS_LOCK:
        snap = copy.deepcopy(job)
    ended = snap.get("_ended") or time.time()   # a finished job's time stops at its end
    snap["elapsed_seconds"] = round(ended - snap["_started"], 1)
    for key in [k for k in snap if k.startswith("_")]:
        snap.pop(key)
    snap["ok"] = snap["state"] not in ("failed", "timeout", "no_files")
    done, total = snap.get("bytes_done"), snap.get("total_bytes")
    if isinstance(done, int) and isinstance(total, int) and total > 0:
        snap["percent"] = round(100.0 * done / total, 1)
    good = [f for f in snap["files"] if f.get("ok") and f.get("saved_to")]
    if len(good) == 1:
        snap["saved_to"] = good[0]["saved_to"]
    if snap["state"] == "running":
        snap["next"] = f"still working: call muse_job_status with job_id {snap['job_id']} to check progress"
    return snap


def _error_info(exc: BaseException) -> Dict[str, Any]:
    info = dict(_exception_error(exc).get("error", {}))
    info["detail"] = redact(str(exc))[:300]
    return info


def _spawn(job: Dict[str, Any], target: Callable[..., None], *args: Any) -> None:
    def runner() -> None:
        try:
            target(job, *args)
        except Exception as exc:
            _finish(job, "failed", stage="failed", error=_error_info(exc))
        else:
            if job["state"] == "running":
                _finish(job, "done", stage="done")

    ctx = contextvars.copy_context()      # the job keeps the account it was started for
    threading.Thread(target=ctx.run, args=(runner,), daemon=True, name=f"muse-{job['kind']}-{job['job_id']}").start()


def _wait(job: Dict[str, Any], wait_seconds: Any) -> Dict[str, Any]:
    try:
        wait = max(0.0, min(float(wait_seconds or 0), 120.0))
    except (TypeError, ValueError):
        wait = 0.0
    event = _DONE.get(job["job_id"])
    if event and wait:
        event.wait(wait)
    return _snapshot(job)


def _fetch_into_job(
    job: Dict[str, Any],
    handle: GatewayHandle,
    muse_path: str,
    force: bool = False,
    folder: Optional[str] = None,
    save_as: Optional[str] = None,
) -> None:
    name = os.path.basename(muse_path)
    _touch(job, stage=f"downloading {name}", bytes_done=0, total_bytes=None)

    def progress(done: int, total: int) -> None:
        _touch(job, bytes_done=done, total_bytes=total or None)

    with _JOBS_LOCK:
        index = len(job["files"]) + 1
    try:
        record = download_file(handle, muse_path, progress, force=force, folder=folder, save_as=save_as, index=index)
    except Exception as exc:
        record = {"ok": False, "source": muse_path, "error": _error_info(exc)}
    with _JOBS_LOCK:
        job["files"].append(record)
        if record.get("ok") and job.get("_first_file") is None:
            job["_first_file"] = time.time()


# ---- job bodies ----------------------------------------------------------

def _download_job(job: Dict[str, Any], handle: GatewayHandle, muse_path: str, force: bool,
                  folder: Optional[str] = None, save_as: Optional[str] = None) -> None:
    try:
        _fetch_into_job(job, handle, muse_path, force, folder, save_as)
    finally:
        handle.close()
    record = job["files"][-1] if job["files"] else {}
    if record.get("ok"):
        # progress counts bytes read from Muse; a converted file's own size would overshoot 100%
        _touch(job, stage="done", bytes_done=job.get("total_bytes") or record.get("bytes"))
    else:
        _finish(job, "failed", stage="failed", error=record.get("error"))


def _history_events(gw: Any, scope: Dict[str, Any], limit: int) -> List[Dict[str, Any]]:
    data = gw.call_json("chat.history", body={"limit": limit, **scope})
    events = data.get("chat_events", []) if isinstance(data, dict) else []
    return [e for e in events if isinstance(e, dict)]


def _new_events(gw: Any, scope: Dict[str, Any], baseline: int) -> List[Dict[str, Any]]:
    limit = 40
    while True:
        events = _history_events(gw, scope, limit)
        newer = [e for e in events if (e.get("seq") or 0) > baseline]
        # If every returned event is new, older new events may have been cut off.
        if len(events) >= limit and len(newer) == len(events) and limit < 400:
            limit *= 3
            continue
        return sorted(newer, key=lambda e: e.get("seq") or 0)


def _list_sessions(handle: GatewayHandle) -> List[Dict[str, Any]]:
    data = _retry(handle, lambda gw: gw.call_json("sessions.list"))
    rows = data.get("sessions", []) if isinstance(data, dict) else []
    return [r for r in rows if isinstance(r, dict)]


def _title_matches(session: Dict[str, Any], title: str) -> bool:
    value = session.get("title")
    return (not session.get("archived") and isinstance(value, str)
            and value.strip().casefold() == title.strip().casefold())


def resolve_chat(handle: GatewayHandle, thread: Optional[str]) -> Optional[str]:
    """None -> main chat. Otherwise an alias, a session id, or the exact title of one chat."""
    resolved = resolve_thread(handle.config, thread)
    if resolved is None:
        return None
    try:
        sessions = _list_sessions(handle)
    except AuthError:
        raise
    except Exception:
        return resolved          # cannot look chats up: use the value as given
    if any(s.get("session_id") == resolved for s in sessions):
        return resolved
    matches = [s for s in sessions if _title_matches(s, resolved)]
    if len(matches) == 1:
        return matches[0].get("session_id")
    if len(matches) > 1:
        raise MCPInputError(f"more than one chat is titled {resolved!r}; pass its session_id (see muse_threads)")
    return resolved


# One generate job per chat at a time: the job tells new files from old by a
# sequence baseline, so two jobs in one chat would mix each other's files.
_SCOPE_LOCK = threading.Lock()
_ACTIVE_SCOPES: Dict[str, str] = {}
_SCOPE_ACCOUNT: Dict[str, Optional[str]] = {}      # which account holds each active chat (None: single-account mode)
_DELIVERED: Dict[str, List[str]] = {}       # per chat: workspace paths finished generate jobs already saw (newest last)
_DELIVERED_KEEP = 300


def _remember_delivered(key: str, paths: Collection[str]) -> None:
    """Called before the chat slot is released, so the next request in the chat starts with this one's paths on record."""
    if not paths:
        return
    with _SCOPE_LOCK:
        mine = _DELIVERED.setdefault(key, [])
        mine.extend(p for p in paths if p not in mine)
        del mine[:-_DELIVERED_KEEP]


def _delivered_in(key: str) -> frozenset:
    with _SCOPE_LOCK:
        return frozenset(_DELIVERED.get(key, ()))


def _account_name() -> Optional[str]:
    acct = accounts.current()
    return acct.name if acct is not None else None


def _claim_scope(key: str, job_id: str) -> Optional[str]:
    with _SCOPE_LOCK:
        other = _ACTIVE_SCOPES.get(key)
        if other and other != job_id:
            return other
        _ACTIVE_SCOPES[key] = job_id
        _SCOPE_ACCOUNT[key] = _account_name()
        return None


def _claim_slot(key: str, job_id: str) -> Optional[Dict[str, Any]]:
    """Claim this chat and a slot for this account (MUSE_MAX_JOBS applies to each account on its own).
    None = claimed; otherwise why not."""
    name = _account_name()
    with _SCOPE_LOCK:
        other = _ACTIVE_SCOPES.get(key)
        if other and other != job_id:
            return {"reason": "chat", "other": other}
        if key not in _ACTIVE_SCOPES:
            running = sum(1 for k in _ACTIVE_SCOPES if _SCOPE_ACCOUNT.get(k) == name)
            if running >= max_jobs():
                return {"reason": "cap", "other": None}
        _ACTIVE_SCOPES[key] = job_id
        _SCOPE_ACCOUNT[key] = name
        return None


def _release_scope(key: str, job_id: str) -> None:
    with _SCOPE_LOCK:
        if _ACTIVE_SCOPES.get(key) == job_id:
            del _ACTIVE_SCOPES[key]
            _SCOPE_ACCOUNT.pop(key, None)


# ---- attachments (reference images sent with a prompt) -----------------------
# Muse's own web app attaches files as extra parts in the chat message: inline
# {"type": "image"|"file", "mime_type", "data_base64", "filename"}. This does the same.

_ATTACH_IMAGE = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif"}
_ATTACH_FILE = {".pdf": "application/pdf", ".txt": "text/plain", ".md": "text/markdown",
                ".json": "application/json", ".csv": "text/csv"}
MAX_ATTACH_FILES = 6
MAX_ATTACH_BYTES = 8 * 1024 * 1024
MAX_ATTACH_TOTAL = 20 * 1024 * 1024


def load_attachments(paths: Any) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Read local files to attach. Only files inside MUSE_PROJECTS_ROOT or the download folder
    (symlinks resolved), only images/pdf/text types, size-capped. Returns (message parts, summary)."""
    if paths is None or (isinstance(paths, (list, tuple)) and not paths):
        return [], []
    if not isinstance(paths, (list, tuple)) or not all(isinstance(x, str) and x.strip() for x in paths):
        raise MCPInputError("attach must be a list of file paths (as text)")
    if len(paths) > MAX_ATTACH_FILES:
        raise MCPInputError(f"attach takes at most {MAX_ATTACH_FILES} files")
    roots = [projects_root(), download_dir()]
    parts: List[Dict[str, Any]] = []
    info: List[Dict[str, Any]] = []
    total = 0
    for raw in paths:
        text = raw.strip().replace("\\", "/")
        if _BAD_CHARS.search(text):
            raise MCPInputError("attach path contains a character that is not allowed")
        if os.path.isabs(text):
            candidate = os.path.normpath(text)
        else:
            if re.match(r"^[A-Za-z]:", text) or any(x == ".." for x in text.split("/")):
                raise MCPInputError("attach paths must be full paths or relative to MUSE_PROJECTS_ROOT, without ..")
            candidate = os.path.join(projects_root(), *[x for x in text.split("/") if x and x != "."])
        real = os.path.realpath(candidate)
        if not any(_inside(root, real) for root in roots):
            raise MCPInputError("attach files must be inside MUSE_PROJECTS_ROOT or the download folder")
        if not os.path.isfile(real):
            raise MCPInputError("attach file not found: " + os.path.basename(candidate))
        ext = _norm_ext(os.path.splitext(real)[1])
        kind = "image" if ext in _ATTACH_IMAGE else "file" if ext in _ATTACH_FILE else None
        if kind is None:
            raise MCPInputError(f"attach does not accept {ext or 'this'} files (images, pdf, txt, md, json, csv only)")
        size = os.path.getsize(real)
        if size > MAX_ATTACH_BYTES:
            raise MCPInputError(f"{os.path.basename(real)} is {size} bytes; the attach limit is {MAX_ATTACH_BYTES} per file")
        total += size
        if total > MAX_ATTACH_TOTAL:
            raise MCPInputError(f"attachments are over the {MAX_ATTACH_TOTAL} byte total limit")
        with open(real, "rb") as fh:
            data = fh.read()
        mime = _ATTACH_IMAGE.get(ext) or _ATTACH_FILE[ext]
        name = _safe_name(os.path.basename(real))
        parts.append({"type": kind, "mime_type": mime, "data_base64": base64.b64encode(data).decode("ascii"),
                      "filename": name})
        info.append({"name": name, "bytes": size, "type": kind})
    return parts, info


def _build_items(message: str, parts: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    return [{"type": "text", "text": message}] + list(parts or [])


# ---- job slots (queue) --------------------------------------------------------

def max_jobs() -> int:
    """How many generate jobs may run at once (each in its own chat). MUSE_MAX_JOBS, default 3."""
    try:
        return max(1, int(os.environ.get("MUSE_MAX_JOBS", "3")))
    except ValueError:
        return 3


# ---- usage log -------------------------------------------------------------

_LOG_LOCK = threading.Lock()
_MEDIA_KIND = {".mp4": "video", ".mov": "video", ".webm": "video", ".mkv": "video", ".m4v": "video",
               ".mp3": "audio", ".wav": "audio", ".m4a": "audio", ".aac": "audio", ".ogg": "audio",
               ".flac": "audio"}


def _log_job(job: Dict[str, Any]) -> None:
    """Append one JSON line per finished job. Never lets a logging problem break a job."""
    try:
        snap = _snapshot(job)
        with _JOBS_LOCK:
            first = job.get("_first_file")
            started = job.get("_sent") or job.get("_started")      # time from sending, not from queueing
        files = [{"name": os.path.basename(f["saved_to"]), "bytes": f.get("bytes")}
                 for f in snap["files"] if f.get("ok") and f.get("saved_to")]
        media = sorted({_MEDIA_KIND.get(_norm_ext(os.path.splitext(f["name"])[1]), "image") for f in files})
        row = {
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "job_id": snap["job_id"],
            "kind": snap["kind"],
            "state": snap["state"],
            "thread": snap.get("thread"),
            "prompt": (snap.get("prompt") or "")[:120],
            "dest": snap.get("dest"),
            "seconds_total": snap["elapsed_seconds"],
            "seconds_queued": snap.get("queued_seconds"),
            "seconds_to_first_file": round(first - started, 1) if first and started else None,
            "media": media,
            "files": files,
        }
        path = usage_log_file()
        with _LOG_LOCK:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _reply_satisfies(reply_ok: Callable[[str], bool], text: str) -> bool:
    """True when `text` is the reply the caller was waiting for. A checker that fails counts as satisfied, so a bug in
    it can never make a job wait out its whole grace."""
    try:
        return bool(reply_ok(text or ""))
    except Exception:
        return True


def _generate_job(
    job: Dict[str, Any],
    handle: GatewayHandle,
    message: str,
    thread: Optional[str],
    max_wait: float,
    settle: float,
    idle: float,
    folder: Optional[str] = None,
    save_as: Optional[str] = None,
    attach_parts: Optional[List[Dict[str, Any]]] = None,
    queue_seconds: float = 0.0,
    reply_ok: Optional[Callable[[str], bool]] = None,
    reply_grace: float = 0.0,
    skip_earlier_mentions: bool = False,
) -> None:
    """reply_ok/reply_grace: after the first file arrives, keep watching (at most reply_grace seconds) until Muse's reply
    satisfies reply_ok. Muse often posts a short interim line and writes its verdict only after checking the saved file.
    skip_earlier_mentions: for one-shot-per-request callers (the shot runner): a text line that only names a file an earlier
    request in this chat already received is not this request's file (see extract_media_paths, stale)."""
    claimed: Optional[str] = None
    seen: set = set()
    stale: Collection[str] = ()
    try:
        config = handle.config
        resolved = resolve_chat(handle, thread)
        key = resolved or "__main__"
        waited_from = time.monotonic()
        was_queued = False
        while True:
            busy = _claim_slot(key, job["job_id"])
            if busy is None:
                break
            was_queued = True
            waited = time.monotonic() - waited_from
            if waited >= queue_seconds:
                if busy["reason"] == "chat":
                    _finish(job, "failed", stage="refused: chat busy", error={
                        "code": "CHAT_BUSY",
                        "message": f"Another generate job ({busy['other']}) is still running in this chat, so this one was not sent. "
                                   "Wait for it (muse_job_status), use queue_minutes to line up behind it, or use a different chat, "
                                   "otherwise their files would mix.",
                        "running_job_id": busy["other"],
                    })
                else:
                    _finish(job, "failed", stage="refused: too many jobs", error={
                        "code": "QUEUE_FULL",
                        "message": f"{max_jobs()} generate jobs are already running (MUSE_MAX_JOBS). Wait for one to finish, "
                                   "or use queue_minutes to line up.",
                    })
                return
            _touch(job, stage=(f"queued behind job {busy['other']} in this chat" if busy["reason"] == "chat"
                               else f"queued: {max_jobs()} jobs already running"))
            time.sleep(min(2.0, max(0.05, queue_seconds - waited)))
        claimed = key
        if skip_earlier_mentions:
            stale = _delivered_in(key)      # taken after the claim: every earlier request in this chat has recorded its paths
        queued = time.monotonic() - waited_from
        if was_queued:
            _touch(job, queued_seconds=round(queued, 1))
        _touch(job, thread=resolved or "main chat")
        scope = {"session_id": resolved} if resolved else {}
        events = _retry(handle, lambda gw: _history_events(gw, scope, 1))
        baseline = max([e.get("seq") or 0 for e in events] or [0])
        params: Dict[str, Any] = {
            "items": _build_items(message, attach_parts),
            "node_id": config["node_id"],
            "capabilities": {},
        }
        if resolved:
            params["session_id"] = resolved
        _touch(job, stage="sending to Muse", baseline_seq=baseline, _sent=time.time())
        hook = job.get("_on_baseline")        # lets the shot runner save the chat position BEFORE the message goes out
        if hook:
            try:
                hook(baseline)
            except Exception:
                pass
        handle.get()._open("chat.stream", body=params)
        _touch(job, stage="waiting for Muse")

        deadline = time.monotonic() + max_wait
        skip = UPLOAD_PREFIXES if attach_parts else ()
        reply_seq = -1
        reply_len = 0
        last_relevant: Optional[float] = None
        media_found = False
        media_first: Optional[float] = None

        def reply_is_good() -> bool:
            if reply_ok is None:
                return True
            with _JOBS_LOCK:
                text = (job.get("reply") or {}).get("text") or ""
            return _reply_satisfies(reply_ok, text)

        verdict_row: Dict[str, Any] = {}      # the reply that satisfied reply_ok; a later line ("Saved to: ...") must not hide it

        def is_new_reply(ev: Dict[str, Any]) -> bool:
            """A reply we have not seen, or one we have seen that Muse has written further since (a long message is streamed:
            the first look can hold only its first words, with the same seq as the finished text)."""
            seq = ev.get("seq") or 0
            if seq != reply_seq:
                return seq > reply_seq
            return len(_event_row(ev)["text"]) > reply_len

        def note_reply(ev: Dict[str, Any]) -> None:
            nonlocal reply_seq, reply_len
            reply_seq = ev.get("seq") or 0
            row = _event_row(ev)
            reply_len = len(row["text"])
            if reply_ok is not None and _reply_satisfies(reply_ok, row["text"]):
                verdict_row.clear()
                verdict_row.update(seq=row["seq"], text=row["text"])
            shown = verdict_row or row
            _touch(job, reply={"seq": shown["seq"], "text": shown["text"]})
        try:
            while time.monotonic() < deadline:
                new = _retry(handle, lambda gw: _new_events(gw, scope, baseline))
                now = time.monotonic()
                for ev in new:
                    if is_reply(ev, baseline) and is_new_reply(ev):
                        note_reply(ev)
                        last_relevant = now
                for path in extract_media_paths(new, baseline, skip, stale):
                    if path in seen:
                        continue
                    seen.add(path)
                    media_found = True
                    if media_first is None:
                        media_first = time.monotonic()
                    _fetch_into_job(job, handle, path, False, folder, save_as)
                    now = time.monotonic()
                    last_relevant = now
                if media_found and last_relevant is not None and now - last_relevant >= settle:
                    waiting = (reply_ok is not None and media_first is not None and now - media_first < reply_grace
                               and not reply_is_good())
                    if not waiting:
                        break
                if not media_found and last_relevant is not None and now - last_relevant >= idle:
                    break
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    time.sleep(min(4.0, remaining))
        except AuthError:
            raise
        except Exception as exc:
            if not any(f.get("ok") for f in job["files"]):
                raise
            # A file is already saved: a later gateway hiccup must not turn a good take into a failed one.
            _touch(job, warning="stopped watching Muse early after a gateway error (" + redact(str(exc))[:160] +
                                "); files already saved are intact. Use muse_collect to check for more.")
        try:        # re-read the reply once more now that the files are in: the first reply seen can be an interim line
            for ev in _retry(handle, lambda gw: _new_events(gw, scope, baseline)):
                if is_reply(ev, baseline) and is_new_reply(ev):
                    note_reply(ev)
        except Exception:
            pass
        if not media_found:
            try:        # last look before giving up: a file announced just after the final poll
                for path in extract_media_paths(_retry(handle, lambda gw: _history_events(gw, scope, 60)), baseline, skip, stale):
                    if path not in seen:
                        seen.add(path)
                        media_found = True
                        _fetch_into_job(job, handle, path, False, folder, save_as)
            except Exception:
                pass
    finally:
        if claimed:
            _remember_delivered(claimed, seen)       # before the release: the next request in this chat must see these
            _release_scope(claimed, job["job_id"])
        handle.close()

    ok_files = [f for f in job["files"] if f.get("ok")]
    if ok_files:
        _touch(job, stage="done")
    elif media_found:
        _finish(job, "failed", stage="failed", error={"message": "Muse produced files but none could be downloaded", "files": job["files"]})
    elif reply_seq >= 0:
        _finish(job, "no_files", stage="finished without files",
                note="Muse replied but announced no media file. Read the reply; if files appear later, call muse_collect.",
                collect={"thread": thread, "since_seq": baseline})
    else:
        _finish(job, "timeout", stage="timed out",
                note="Request was sent, but nothing came back in time. Call muse_collect later to pick up any files.",
                collect={"thread": thread, "since_seq": baseline})


def _collect_job(job: Dict[str, Any], handle: GatewayHandle, thread: Optional[str], since_seq: int, limit: int, force: bool,
                 folder: Optional[str] = None) -> None:
    try:
        resolved = resolve_chat(handle, thread)
        _touch(job, thread=resolved or "main chat")
        scope = {"session_id": resolved} if resolved else {}
        _touch(job, stage="reading chat history")
        events = _retry(handle, lambda gw: _history_events(gw, scope, limit))
        paths = extract_media_paths(events, since_seq)
        _touch(job, found=len(paths))
        for path in paths:
            _fetch_into_job(job, handle, path, force, folder)
    finally:
        handle.close()
    if not job["files"]:
        _finish(job, "no_files", stage="nothing found", note="No media files found in the scanned history window.")
    elif not any(f.get("ok") for f in job["files"]):
        _finish(job, "failed", stage="failed", error={"message": "no file could be downloaded", "files": job["files"]})


# --------------------------------------------------------------------------
# MCP tools
# --------------------------------------------------------------------------

def _tool_failure(exc: BaseException) -> Dict[str, Any]:
    result = _exception_error(exc)
    if isinstance(result, dict) and isinstance(result.get("error"), dict):
        result["error"]["detail"] = redact(str(exc))[:300]
    return result


def _start(client: Any, kind: str, target: Callable[..., None], extra: Dict[str, Any], *args: Any, wait_seconds: Any = 0) -> Dict[str, Any]:
    try:
        handle = GatewayHandle(client)
    except Exception as exc:
        return _tool_failure(exc)
    job = _new_job(kind, **extra)
    _spawn(job, target, handle, *args)
    return _wait(job, wait_seconds)


def _number(value: Any, name: str, minimum: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < minimum:
        raise MCPInputError(f"{name} must be a number >= {minimum:g}")
    return float(value)


def _folder_for(dest: Optional[str]) -> Optional[str]:
    """Validated destination folder, or None for the default download folder."""
    if dest is None or (isinstance(dest, str) and not dest.strip()):
        return None
    return resolve_dest(dest)


def tool_download(client: Any, path: str, wait_seconds: Any, force: bool,
                  dest: Optional[str] = None, save_as: Optional[str] = None) -> Dict[str, Any]:
    try:
        muse_path = normalize_path(path)
        _number(wait_seconds, "wait_seconds")
        folder = _folder_for(dest)
        target_name(muse_path, save_as)          # validate save_as before starting
    except Exception as exc:
        return _tool_failure(exc)
    return _start(client, "download", _download_job, {"source": muse_path, "dest": folder or download_dir()},
                  muse_path, bool(force), folder, save_as, wait_seconds=wait_seconds)


def tool_generate(
    client: Any,
    prompt: str,
    thread: Optional[str],
    wait_seconds: Any,
    max_wait_minutes: Any,
    settle_seconds: Any,
    idle_seconds: Any,
    add_delivery_note: bool,
    dest: Optional[str] = None,
    save_as: Optional[str] = None,
    attach: Optional[List[str]] = None,
    queue_minutes: Any = 0,
) -> Dict[str, Any]:
    try:
        if not isinstance(prompt, str) or not prompt.strip():
            raise MCPInputError("prompt must be a non-empty string")
        _number(wait_seconds, "wait_seconds")
        max_wait = _number(max_wait_minutes, "max_wait_minutes", 0.1) * 60.0
        settle = _number(settle_seconds, "settle_seconds")
        idle = _number(idle_seconds, "idle_seconds")
        queue = _number(queue_minutes, "queue_minutes") * 60.0
        folder = _folder_for(dest)
        target_name("workspace/x.webp", save_as)  # validate save_as before starting
        parts, attached = load_attachments(attach)
    except Exception as exc:
        return _tool_failure(exc)
    message = prompt.strip() + (DELIVERY_NOTE if add_delivery_note else "")
    extra: Dict[str, Any] = {"prompt": prompt.strip()[:200], "dest": folder or download_dir()}
    if attached:
        extra["attached"] = attached
    return _start(client, "generate", _generate_job, extra,
                  message, thread, max_wait, settle, idle, folder, save_as, parts, queue, wait_seconds=wait_seconds)


def tool_collect(client: Any, thread: Optional[str], since_seq: Any, limit: Any, wait_seconds: Any, force: bool,
                 dest: Optional[str] = None) -> Dict[str, Any]:
    try:
        _number(wait_seconds, "wait_seconds")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise MCPInputError("limit must be an integer from 1 to 500")
        if isinstance(since_seq, bool) or not isinstance(since_seq, int) or since_seq < 0:
            raise MCPInputError("since_seq must be an integer >= 0")
        folder = _folder_for(dest)
    except Exception as exc:
        return _tool_failure(exc)
    return _start(client, "collect", _collect_job, {"dest": folder or download_dir()},
                  thread, since_seq, limit, bool(force), folder, wait_seconds=wait_seconds)


_CHAT_LOCK = threading.Lock()


def tool_new_chat(client: Any, title: str) -> Dict[str, Any]:
    """Return the chat with this exact title, creating it first if it does not exist."""
    try:
        if not isinstance(title, str) or not title.strip():
            raise MCPInputError("title must be a non-empty string")
        clean = re.sub(r"[\x00-\x1f]", " ", title).strip()[:100]
        handle = GatewayHandle(client)
    except Exception as exc:
        return _tool_failure(exc)
    try:
        with _CHAT_LOCK:
            before = _list_sessions(handle)
            for session in before:
                if _title_matches(session, clean):
                    return {"ok": True, "created": False, "session_id": session.get("session_id"),
                            "title": session.get("title")}
            known = {x.get("session_id") for x in before}
            # One attempt only: a blind retry could create the chat twice.
            handle.get().call_json("session.start", body={
                "method": "/api/session/start",
                "params": {"origin": "fresh", "lifecycle": "persistent", "title": clean},
            })
            fresh: List[Dict[str, Any]] = []
            for attempt in range(4):
                fresh = [x for x in _list_sessions(handle) if x.get("session_id") not in known]
                if fresh:
                    break
                time.sleep(1.0 + attempt)
            if len(fresh) != 1:
                return _error("CHAT_NOT_FOUND", "Muse accepted the request but the new chat could not be identified "
                              "in the chat list. Check muse_threads and use the session_id from there.")
            sid = fresh[0].get("session_id")
            if not _title_matches(fresh[0], clean):
                handle.get().call_json("session.rename", body={"session_id": sid, "title": clean})
            return {"ok": True, "created": True, "session_id": sid, "title": clean}
    except Exception as exc:
        return _tool_failure(exc)
    finally:
        handle.close()


def tool_usage(limit: Any) -> Dict[str, Any]:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
        return _tool_failure(MCPInputError("limit must be an integer from 1 to 200"))
    path = usage_log_file()
    rows: List[Dict[str, Any]] = []
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.readlines()[-5000:]
    except OSError:
        lines = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        if row.get("state") == "done" and isinstance(row.get("seconds_to_first_file"), (int, float)):
            label = f"{row.get('kind')} {'/'.join(row.get('media') or ['unknown'])}"
            groups.setdefault(label, []).append(row)
    summary = []
    for label, items in sorted(groups.items()):
        secs = [float(r["seconds_to_first_file"]) for r in items]
        nbytes = sum(int(f.get("bytes") or 0) for r in items for f in r.get("files", []))
        summary.append({"what": label, "jobs": len(items), "median_seconds_to_first_file": round(statistics.median(secs), 1),
                        "max_seconds_to_first_file": round(max(secs), 1), "total_mb": round(nbytes / 1048576, 1)})
    return {"ok": True, "log_file": path, "jobs_logged": len(rows), "summary": summary, "recent": rows[-limit:]}


def tool_status(job_id: Optional[str], wait_seconds: Any) -> Dict[str, Any]:
    current = accounts.current()          # set when the caller named an account: then only that account's jobs show
    if job_id is None:
        with _JOBS_LOCK:
            jobs = sorted(_JOBS.values(), key=lambda j: j["_started"], reverse=True)
            if current is not None:
                jobs = [j for j in jobs if j.get("account") == current.name]
            rows = []
            for j in jobs:
                row = {"job_id": j["job_id"], "kind": j["kind"], "state": j["state"], "stage": j.get("stage"),
                       "files": len([f for f in j["files"] if f.get("ok")])}
                if j.get("account"):
                    row["account"] = j["account"]
                rows.append(row)
        return {"ok": True, "jobs": rows}
    with _JOBS_LOCK:
        job = _JOBS.get(str(job_id))
    if job is None:
        return _error("UNKNOWN_JOB", "No such job. Jobs are kept only while the Muse MCP server process runs.")
    if current is not None and job.get("account") not in (None, current.name):
        return _error("ACCOUNT_MISMATCH", f"Job {job_id} belongs to account {job.get('account')!r}, not {current.name!r}.")
    try:
        _number(wait_seconds, "wait_seconds")
    except Exception as exc:
        return _tool_failure(exc)
    return _wait(job, wait_seconds)


def register_download(mcp: Any, get_client: Any) -> None:
    @mcp.tool()
    async def muse_download(path: str, wait_seconds: float = 60, force: bool = False,
                            dest: Optional[str] = None, save_as: Optional[str] = None,
                            account: Optional[str] = None) -> Dict[str, Any]:
        """Save one Muse VM file (image, video, audio, any size) onto this PC.

        Pass the path Muse reported, e.g. workspace/imagine_media/NAME.webp (a
        sandbox://workspace/... path or a /media/raw/ link also works). Runs in the
        background: small files finish within wait_seconds and return saved_to;
        large files return a job_id, then call muse_job_status. Already-downloaded
        files are skipped (or copied locally if they are saved elsewhere) unless
        force is true. Read-only on Muse.
        dest: sub-folder to save into, relative to MUSE_PROJECTS_ROOT (or a full path
        inside it); default is the download folder. save_as: new file name only;
        a missing extension is added, and a webp image can be saved as .jpg or .png
        when Pillow is installed. Existing files are never overwritten.
        account: which Muse account to use; needed when several are set up (see muse_accounts).
        """
        return await accounts.call(account, lambda: tool_download(get_client(), path, wait_seconds, force, dest, save_as))

    @mcp.tool()
    async def muse_generate(
        prompt: str,
        thread: Optional[str] = None,
        wait_seconds: float = 60,
        max_wait_minutes: float = 30,
        settle_seconds: float = 25,
        idle_seconds: float = 240,
        add_delivery_note: bool = True,
        dest: Optional[str] = None,
        save_as: Optional[str] = None,
        attach: Optional[List[str]] = None,
        queue_minutes: float = 0,
        account: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Ask Muse to create images/video/audio, then download every finished file automatically.

        Sends the prompt to Muse, watches the chat for announced media files, and saves
        each one onto this PC. Quick images usually finish inside wait_seconds; videos
        return a running job_id, so call muse_job_status until state is done. The job
        ends settle_seconds after the last file, or after idle_seconds if Muse replies
        without any file, or after max_wait_minutes. add_delivery_note appends a short
        instruction asking Muse to save files in its workspace, show them in chat and
        not create public links.
        thread: a session id, alias, or the exact title of a chat (see muse_new_chat).
        Only one generate job runs per chat at a time, and at most MUSE_MAX_JOBS (default 3)
        overall. A job that cannot start is refused (CHAT_BUSY / QUEUE_FULL) unless
        queue_minutes > 0: then it waits in line (stage "queued ...") for that long.
        dest / save_as: as for muse_download. With several files, save_as names the
        first and the rest get _2, _3 ...
        attach: up to 6 local files (png/jpg/webp/gif images, pdf, txt, md, json, csv; 8 MB
        each) inside MUSE_PROJECTS_ROOT or the download folder, sent with the prompt as
        reference images the way Muse's own Attach button does. Say in the prompt what
        each is for.
        account: which Muse account to use; needed when several are set up (see muse_accounts).
        """
        return await accounts.call(account, lambda: tool_generate(
            get_client(), prompt, thread, wait_seconds, max_wait_minutes,
            settle_seconds, idle_seconds, add_delivery_note, dest, save_as, attach, queue_minutes,
        ))

    @mcp.tool()
    async def muse_collect(
        thread: Optional[str] = None,
        since_seq: int = 0,
        limit: int = 100,
        wait_seconds: float = 60,
        force: bool = False,
        dest: Optional[str] = None,
        account: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Download media files Muse announced in recent chat history that are not saved yet.

        Use this for files made by long Muse tasks, or when muse_generate timed out.
        Scans the last `limit` events (after since_seq) and skips files already saved.
        dest: as for muse_download.
        account: which Muse account to use; needed when several are set up (see muse_accounts).
        """
        return await accounts.call(account, lambda: tool_collect(get_client(), thread, since_seq, limit, wait_seconds, force, dest))

    @mcp.tool()
    async def muse_job_status(job_id: Optional[str] = None, wait_seconds: float = 0,
                              account: Optional[str] = None) -> Dict[str, Any]:
        """Check a background download/generate/collect job; without job_id, list all jobs.

        wait_seconds (max 120) waits for the job to finish before answering. A finished
        job lists each file with saved_to, bytes and any per-file error. elapsed_seconds
        stops at the moment the job finished.
        account: optional; with it, only that account's jobs are listed (and a job from another account is refused).
        """
        return await accounts.call(account, lambda: tool_status(job_id, wait_seconds), required=False)

    @mcp.tool()
    async def muse_new_chat(title: str, account: Optional[str] = None) -> Dict[str, Any]:
        """Get (or create) a separate Muse chat with this exact title and return its session_id.

        Use one chat per project so takes and files never mix. If a non-archived chat
        with the same title exists it is reused, so calling this twice is safe. Pass the
        title or the session_id as `thread` to muse_generate.
        account: which Muse account to use; needed when several are set up (see muse_accounts).
        """
        return await accounts.call(account, lambda: tool_new_chat(get_client(), title))

    @mcp.tool()
    async def muse_usage_log(limit: int = 20, account: Optional[str] = None) -> Dict[str, Any]:
        """Show how long Muse jobs took: per-kind timing summary plus the most recent jobs.

        Every finished job is logged to muse_usage_log.jsonl in the download folder with
        seconds_to_first_file (the real generation time) and seconds_total. Each account keeps its own log.
        account: which Muse account to use; needed when several are set up (see muse_accounts).
        """
        return await accounts.call(account, lambda: tool_usage(limit))

    try:        # the shot runner is optional: a problem there must never take the download tools down
        from .shots import register_shots
        register_shots(mcp, get_client)
    except Exception as exc:                                     # pragma: no cover
        import sys
        print(f"muse-mcp: shot runner not loaded: {exc}", file=sys.stderr)
