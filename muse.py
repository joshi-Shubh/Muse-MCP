"""Muse gateway client: HTTPS auth + WebSocket/Noise-XX transport + protobuf envelopes.

Derived from the muse.ai web app's own protocol (route table + framing observed
in its client bundle). Talks to the user's personal VM gateway directly.
No browser needed after the initial cookie export.
"""
import json
import os
import re
import struct
import threading
import time
import urllib.parse
import uuid
import queue as queue_mod
import sys

try:
    from curl_cffi import requests as rq
    from curl_cffi.requests import WebSocket
except (ImportError, OSError) as _curl_error:
    # Keep command/schema imports usable so callers receive a structured
    # authentication/gateway error instead of an import-time crash.
    rq = None
    WebSocket = None
    _CURL_IMPORT_ERROR = _curl_error
from noise.connection import NoiseConnection, Keypair
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

_HERE = os.path.dirname(os.path.abspath(__file__))
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36")
GATEWAY_HOST = "hatch.metaaivm.com"

def _asset_path(name):
    for base in (_HERE, sys.prefix, sys.base_prefix, os.getcwd()):
        candidate = os.path.join(base, name)
        if os.path.isfile(candidate):
            return candidate
    raise FileNotFoundError(f"Muse protocol asset not found: {name}")

_pool = descriptor_pool.DescriptorPool()
for _i in (0, 1):
    _fd = descriptor_pb2.FileDescriptorProto()
    with open(_asset_path(f"desc{_i}.bin"), "rb") as fh:
        _fd.ParseFromString(fh.read())
    _pool.Add(_fd)


def _msg(name):
    return message_factory.GetMessageClass(_pool.FindMessageTypeByName(name))


NoiseTransportFrame = _msg("ingress_rev_proxy.NoiseTransportFrame")
ServiceRequest = _msg("hatch.noise.ServiceRequest")
ServiceResponse = _msg("hatch.noise.ServiceResponse")
ServiceFrame = _msg("hatch.noise.ServiceFrame")
ApplicationRequest = _msg("hatch.noise.ApplicationRequest")

with open(_asset_path("routes.json"), encoding="utf-8") as fh:
    ROUTES = {e["method"]: e for e in json.load(fh)}

SERVICE_IDS = {"daemon": 0, "sentinel": 1, "vault": 2, "authd": 3}

# Noise allows 65535 bytes per transport message, 16 of them the AES-GCM tag. A request bigger than that (a chat message
# with an attached image is base64 inside it) must be cut into numbered NoiseTransportFrames that share one chunk_id.
NOISE_MAX_PLAINTEXT = 65535 - 16
FRAME_PAYLOAD_BYTES = 60000          # payload per piece; the protobuf fields around it add under 30 bytes


def _transport_frames(payload, chunk_id, piece_size=FRAME_PAYLOAD_BYTES):
    """Serialized NoiseTransportFrames that carry `payload`.

    A payload that fits goes out as one frame, byte for byte what was always sent. A bigger one is split into pieces
    numbered 0..n-1, every piece carrying the same chunk_id and total_chunks=n.
    """
    single = NoiseTransportFrame(chunk_id=chunk_id, chunk_index=0, total_chunks=1, payload=payload).SerializeToString()
    if len(single) <= NOISE_MAX_PLAINTEXT:
        return [single]
    pieces = [payload[i:i + piece_size] for i in range(0, len(payload), piece_size)]
    return [NoiseTransportFrame(chunk_id=chunk_id, chunk_index=i, total_chunks=len(pieces),
                                payload=piece).SerializeToString()
            for i, piece in enumerate(pieces)]


class AuthError(RuntimeError):
    pass


class GatewayError(RuntimeError):
    def __init__(self, status, payload):
        super().__init__(f"gateway status={status} payload={payload!r}")
        self.status = status
        self.payload = payload

class VMUnavailableError(GatewayError):
    """Muse explicitly reported that VM resolution is temporarily unavailable."""

    pass


def _hatch_headers(cookies, access_token=None):
    h = {
        "User-Agent": UA,
        "Referer": "https://muse.ai/",
        "Origin": "https://muse.ai",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
        "Accept": "application/json",
        "Content-Type": "application/json",

        "Cookie": cookies,
    }
    if access_token:
        h["Authorization"] = f"Bearer {access_token}"
    return h
def _require_http():
    if rq is None or WebSocket is None:
        raise AuthError("curl_cffi is unavailable; reinstall the project dependencies")
    return rq


def fetch_access_token(cookies):
    r = _require_http().post("https://muse.ai/api/auth/check", headers=_hatch_headers(cookies),
                data=b"", impersonate="chrome", timeout=20)
    if r.status_code != 200:
        raise AuthError(f"auth/check -> {r.status_code} {r.text[:120]} (cookies expired? re-export)")
    return r.json()["access_token"]


def fetch_hatch_token(cookies, access_token, vm_id):
    r = _require_http().post(
        "https://muse.ai/api/hatch/token",
        headers=_hatch_headers(cookies, access_token),
        json={"vmAddress": f"wss://{vm_id}.metaaivm.com/", "vmName": vm_id},
        impersonate="chrome", timeout=20,
    )
    if r.status_code != 200:
        raise AuthError(f"hatch/token -> {r.status_code} {r.text[:160]}")
    return r.json()["token"]


def load_cookies(path):
    """Accept a curl-style 'a=b; c=d' file or {"cookies": {...}} JSON."""
    with open(path, encoding="utf-8") as fh:
        raw = fh.read().strip()
    if raw.startswith("{"):
        try:
            d = json.loads(raw)
            if isinstance(d, dict) and "cookies" in d and isinstance(d["cookies"], dict):
                return "; ".join(f"{k}={v}" for k, v in d["cookies"].items())
            return "; ".join(f"{k}={v}" for k, v in d.items())
        except json.JSONDecodeError:
            pass
    if "hatch_sess=" in raw or "datr=" in raw:
        for line in raw.splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line and ";" in line:
                return line
        return " ".join(raw.split())
    # Netscape cookie-jar format
    parts = []
    for line in raw.splitlines():
        if not line or line.startswith("#"):
            continue
        cols = line.split("\t")
        if len(cols) >= 7:
            parts.append(f"{cols[5]}={cols[6]}")
    if not parts:
        raise AuthError(f"could not parse cookies file {path}")
    return "; ".join(parts)


def fetch_session_info(cookies):
    """Discover the user's assigned personal VM (id + gateway URL)."""
    r = _require_http().get("https://muse.ai/api/session", headers=_hatch_headers(cookies),
                            impersonate="chrome", timeout=20)
    if r.status_code != 200:
        raise AuthError(f"api/session -> {r.status_code} (cookies expired? re-export)")
    try:
        info = r.json()
    except ValueError:
        raise AuthError(f"api/session returned non-JSON ({r.text[:80]!r})")
    if (
        info.get("status") == "unavailable"
        and isinstance(info.get("vm_resolution_issue"), dict)
        and info["vm_resolution_issue"].get("kind") == "retryable"
    ):
        raise VMUnavailableError(-1, "Muse VM resolution is temporarily unavailable")
    if "vm_id" not in info:
        raise GatewayError(-1, "session response did not include vm_id")
    return info


# A Muse VM that is asleep (or still warming up) does not answer the gateway: the WebSocket upgrade is refused with
# a 502 (seen live: "curl: (22) Refused WebSocket upgrade: 502"). 503/504 are the same "not ready yet" family.
_NOT_READY = re.compile(r"(?<!\w)(?<!\d\.)50[234](?!\w)(?!\.\d)")


def vm_not_ready(exc):
    """True when `exc` looks like the VM refusing connections because it is asleep or warming up (HTTP 502/503/504).

    Deliberately about the message and the status only, so it matches curl_cffi's CurlError, our own GatewayError and
    AuthError texts alike, and never matches a bad login (401/403) or a bad request (4xx).
    """
    status = getattr(exc, "status", None)
    if isinstance(status, int) and status in (502, 503, 504):
        return True
    if isinstance(exc, AuthError):
        # Only an HTTP answer from Muse's own endpoints ("auth/check -> 502 ..."), never a stray number in a path.
        return bool(re.search(r"->\s*50[234]\b", str(exc)))
    return bool(_NOT_READY.search(str(exc)))


def wake_vm(cookies, vm_id=None, retry_count=0, access_token=None, timeout=15):
    """Ask Muse to wake the account's VM. Returns {"vm_id", "status", "body"}; never raises for an HTTP status.

    Same request the web app sends when you open Muse while it sleeps. The answer is only reported, not interpreted:
    callers find out whether it worked by trying to connect.
    """
    if vm_id is None:
        vm_id = fetch_session_info(cookies)["vm_id"]
    token = access_token or fetch_access_token(cookies)
    resp = _require_http().post(
        "https://muse.ai/api/hatch/vm/wake",
        headers=_hatch_headers(cookies, token),
        json={"vm_id": vm_id, "retry_count": int(retry_count)},
        impersonate="chrome", timeout=timeout,
    )
    try:
        body = resp.json() if resp.text else None
    except ValueError:
        body = (resp.text or "")[:200]
    return {"vm_id": vm_id, "status": resp.status_code, "body": body}



class Gateway:
    """One authenticated connection to the personal VM gateway."""

    def __init__(self, cookies, vm_id=None, access_token=None, hatch_token=None):
        if vm_id is None:
            vm_id = fetch_session_info(cookies)["vm_id"]
        self.vm_id = vm_id
        access_token = access_token or fetch_access_token(cookies)
        hatch_token = hatch_token or fetch_hatch_token(cookies, access_token, vm_id)
        url = (f"wss://{GATEWAY_HOST}/v1/noise?vm_id={vm_id}"
               f"&auth_token={urllib.parse.quote(hatch_token, safe='')}")
        _require_http()
        self.ws = WebSocket()
        self.ws.connect(url, impersonate="chrome", timeout=20)
        noise = NoiseConnection.from_name(b"Noise_XX_25519_AESGCM_SHA256")
        noise.set_as_initiator()
        noise.set_keypair_from_private_bytes(Keypair.STATIC, os.urandom(32))
        noise.start_handshake()
        self.ws.send_bytes(bytes(noise.write_message(b"")))
        m2, _ = self.ws.recv()
        noise.read_message(bytes(m2))
        self.ws.send_bytes(bytes(noise.write_message(b"")))
        assert noise.handshake_finished
        self.noise = noise
        self.stream = 1
        self._send_lock = threading.Lock()
        self._recv_lock = threading.Lock()

    # -- low-level framing -------------------------------------------------
    def _send_envelope(self, service_id, frame_bytes):
        outer = ServiceRequest(service=service_id, payload=frame_bytes)
        chunk_id = struct.unpack("<q", os.urandom(8))[0]
        frames = _transport_frames(outer.SerializeToString(), chunk_id)
        with self._send_lock:                      # all pieces of one request go out together, in order
            for frame in frames:
                self.ws.send_bytes(bytes(self.noise.encrypt(frame)))

    def _read_frame(self):
        # Serialized so two threads can never interleave ws.recv / Noise
        # decrypt (which corrupts the transport state -> BAD_DECRYPT).
        # Callers must still avoid *logical* races: only one thread should
        # be consuming frames at a time, or responses get misrouted.
        with self._recv_lock:
            data, _flags = self.ws.recv()
            pt = bytes(self.noise.decrypt(bytes(data)))
        ntf = NoiseTransportFrame()
        ntf.ParseFromString(pt)
        sr = ServiceResponse()
        sr.ParseFromString(ntf.payload)
        sf = ServiceFrame()
        sf.ParseFromString(sr.payload)
        return sf

    def _open(self, method, path_params=None, body=None, query=None):
        route = ROUTES[method]
        path = route["path"]
        for k, v in (path_params or {}).items():
            path = path.replace("{" + k + "}", urllib.parse.quote(str(v), safe=""))
        if query:
            qs = urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
            if qs:
                path = path + ("&" if "?" in path else "?") + qs
        raw = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        req = ApplicationRequest(verb=route["http"], path=path, body=raw, end_body=True)
        h = req.headers.add()
        h.key = "x-request-id"
        h.value = str(uuid.uuid4())
        if raw:
            h2 = req.headers.add()
            h2.key = "content-type"
            h2.value = "application/json"
        frame = ServiceFrame(stream_id=self.stream)
        frame.request.CopyFrom(req)
        sid = self.stream
        self.stream += 1
        self._send_envelope(SERVICE_IDS.get(route.get("service", "daemon"), 0),
                            frame.SerializeToString())
        return sid

    # -- unary request/response --------------------------------------------
    def request(self, method, path_params=None, body=None, query=None, timeout=30):
        route = ROUTES[method]
        if route["http"] == "GET" and body is not None and query is None:
            query, body = body, None
        sid = self._open(method, path_params, body, query)
        status, chunks, deadline = None, [], time.time() + timeout
        while time.time() < deadline:
            sf = self._read_frame()
            if sf.stream_id != sid:
                continue
            kind = sf.WhichOneof("kind")
            if kind == "response":
                status = sf.response.status
                if sf.response.body:
                    chunks.append(bytes(sf.response.body))
                if sf.response.end_body:
                    break
            elif kind == "body_chunk":
                chunks.append(bytes(sf.body_chunk.data))
                if sf.body_chunk.end_body:
                    break
            elif kind == "reset":
                raise GatewayError(-1, f"stream reset {sf.reset.code}: {sf.reset.reason}")
        if status is None:
            raise TimeoutError(f"no response for {method}")
        payload = b"".join(chunks)
        if status < 200 or status >= 300:
            raise GatewayError(status, payload[:500].decode("utf-8", "replace"))
        return payload

    def call_json(self, method, path_params=None, body=None, query=None, timeout=30):
        raw = self.request(method, path_params, body, query, timeout)
        try:
            d = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            raise GatewayError(-1, f"non-JSON response: {raw[:200]!r}")
        if isinstance(d, dict) and d.get("ok") is False:
            raise GatewayError(-1, f"api error: {d.get('error')}")
        return d.get("result", d) if isinstance(d, dict) else d

    # -- subscriptions (ndjson event streams) -------------------------------
    def subscribe_raw(self, method, path_params=None, body=None, query=None,
                      max_records=100, idle_timeout=10, overall_timeout=120):
        """Open a subscription; returns list of raw record bytes."""
        sid = self._open(method, path_params, body, query)
        buf, records = b"", []
        q: queue_mod.Queue = queue_mod.Queue()
        stop = False

        def reader():
            try:
                while not stop:
                    q.put(self._read_frame())
            except Exception as e:  # noqa: BLE001
                q.put(e)

        threading.Thread(target=reader, daemon=True).start()
        deadline = time.time() + overall_timeout
        idle = time.time() + idle_timeout
        try:
            while time.time() < deadline and len(records) < max_records:
                try:
                    sf = q.get(timeout=2)
                except queue_mod.Empty:
                    if time.time() > idle:
                        break
                    continue
                if isinstance(sf, Exception):
                    raise sf
                if sf.stream_id != sid:
                    continue
                idle = time.time() + idle_timeout
                kind = sf.WhichOneof("kind")
                if kind == "response":
                    if sf.response.body:
                        buf += bytes(sf.response.body)
                    if sf.response.end_body and not buf:
                        break
                elif kind == "body_chunk":
                    buf += bytes(sf.body_chunk.data)
                    if sf.body_chunk.end_body:
                        break
                elif kind == "reset":
                    break
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if line.strip():
                        records.append(line)
                        if len(records) >= max_records:
                            break
        finally:
            nonlocal_stop = True
            stop = nonlocal_stop
        if buf.strip():
            records.append(buf)
        return records

    def subscribe_json(self, *a, **kw):
        out = []
        for line in self.subscribe_raw(*a, **kw):
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out

    def close(self):
        try:
            self.ws.close()
        except Exception:  # noqa: BLE001
            pass
