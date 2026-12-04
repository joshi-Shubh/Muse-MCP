import unittest
from types import SimpleNamespace
from unittest.mock import patch

import muse
from muse import Gateway, GatewayError, Keypair, VMUnavailableError


class FakeWebSocket:
    def __init__(self, events):
        self.events = events
        self.closed = False

    def connect(self, url, **kwargs):
        self.events.append(("connect", url))

    def send_bytes(self, payload):
        self.events.append(("send_bytes", payload))

    def recv(self):
        self.events.append(("recv",))
        return b"server-handshake", None

    def close(self):
        self.closed = True


class FakeNoise:
    def __init__(self, events):
        self.events = events
        self.started = False
        self.handshake_finished = True

    def set_as_initiator(self):
        self.events.append(("set_as_initiator",))

    def set_keypair_from_private_bytes(self, keypair, private_key):
        self.events.append(("set_keypair", keypair, private_key))

    def start_handshake(self):
        self.started = True
        self.events.append(("start_handshake",))

    def write_message(self, payload):
        if not self.started:
            raise AssertionError("write_message called before start_handshake")
        self.events.append(("write_message", payload))
        return b"client-handshake"

    def read_message(self, payload):
        self.events.append(("read_message", payload))


class NoiseFactory:
    def __init__(self, events):
        self.events = events
        self.instance = None

    def from_name(self, name):
        self.events.append(("from_name", name))
        self.instance = FakeNoise(self.events)
        return self.instance


class Response:
    status_code = 200

    def __init__(self, payload):
        self.payload = payload
        self.text = ""

    def json(self):
        return self.payload


class MuseTransportTests(unittest.TestCase):
    def test_noise_xx_initialization_order(self):
        events = []
        noise_factory = NoiseFactory(events)
        websocket_factory = lambda: FakeWebSocket(events)
        with patch.object(muse, "rq", object()), patch.object(muse, "WebSocket", websocket_factory), patch.object(muse, "NoiseConnection", noise_factory):
            gateway = Gateway("cookies", vm_id="vm", access_token="access", hatch_token="hatch")
            gateway.close()

        names = [event[0] for event in events]
        self.assertLess(names.index("set_as_initiator"), names.index("set_keypair"))
        self.assertLess(names.index("set_keypair"), names.index("start_handshake"))
        self.assertLess(names.index("start_handshake"), names.index("write_message"))
        self.assertEqual([name for name in names if name == "write_message"], ["write_message", "write_message"])
        key_event = next(event for event in events if event[0] == "set_keypair")
        self.assertIs(key_event[1], Keypair.STATIC)
        self.assertEqual(len(key_event[2]), 32)

    def test_known_vm_resolution_failure_is_specific(self):
        response = Response({
            "status": "unavailable",
            "vm_resolution_issue": {"kind": "retryable"},
        })
        fake_requests = SimpleNamespace(get=lambda *args, **kwargs: response)
        with patch.object(muse, "rq", fake_requests), patch.object(muse, "WebSocket", object()):
            with self.assertRaises(VMUnavailableError):
                muse.fetch_session_info("cookies")

    def test_unknown_session_shape_is_gateway_failure(self):
        response = Response({"status": "unavailable", "vm_resolution_issue": {"kind": "permanent"}})
        fake_requests = SimpleNamespace(get=lambda *args, **kwargs: response)
        with patch.object(muse, "rq", fake_requests), patch.object(muse, "WebSocket", object()):
            with self.assertRaises(GatewayError) as caught:
                muse.fetch_session_info("cookies")
        self.assertIs(type(caught.exception), GatewayError)


class StrictNoise:
    """Refuses what the real Noise library refuses: a plaintext over 65535 - 16 bytes."""

    def __init__(self):
        self.sent = []

    def encrypt(self, data):
        if len(data) > muse.NOISE_MAX_PLAINTEXT:
            raise ValueError(f"message of {len(data)} bytes is over the Noise limit")
        self.sent.append(bytes(data))
        return b"ct:" + bytes(data)


def _gateway_with(ws_events, noise):
    gw = Gateway.__new__(Gateway)
    gw.ws = SimpleNamespace(send_bytes=lambda payload: ws_events.append(payload))
    gw.noise = noise
    import threading
    gw._send_lock = threading.Lock()
    return gw


def _reassemble(plaintext_frames):
    pieces = []
    for raw in plaintext_frames:
        frame = muse.NoiseTransportFrame()
        frame.ParseFromString(raw)
        pieces.append((frame.chunk_id, frame.chunk_index, frame.total_chunks, bytes(frame.payload)))
    ids = {p[0] for p in pieces}
    assert len(ids) == 1, "pieces of one request must share a chunk_id"
    assert [p[1] for p in pieces] == list(range(len(pieces))), "pieces must be numbered 0..n-1 in order"
    assert all(p[2] == len(pieces) for p in pieces), "every piece must carry total_chunks"
    outer = muse.ServiceRequest()
    outer.ParseFromString(b"".join(p[3] for p in pieces))
    return pieces, outer


class LargeRequestTests(unittest.TestCase):
    """A chat message with an attached image is several MB; Noise carries 65535 bytes per message."""

    def test_small_request_is_one_unchanged_frame(self):
        noise, sent = StrictNoise(), []
        gw = _gateway_with(sent, noise)
        gw._send_envelope(0, b"hello")
        pieces, outer = _reassemble(noise.sent)
        self.assertEqual(len(pieces), 1)
        self.assertEqual((pieces[0][1], pieces[0][2]), (0, 1))
        self.assertEqual(bytes(outer.payload), b"hello")
        self.assertEqual(len(sent), 1)

    def test_big_request_is_split_in_order_and_fits_the_limit(self):
        body = bytes(range(256)) * (2_300_000 // 256)         # about the size of a 1152x2048 PNG
        noise, sent = StrictNoise(), []
        gw = _gateway_with(sent, noise)
        gw._send_envelope(0, body)
        pieces, outer = _reassemble(noise.sent)
        self.assertGreater(len(pieces), 30)
        self.assertEqual(bytes(outer.payload), body)
        self.assertEqual(len(sent), len(pieces))
        self.assertTrue(all(len(frame) <= muse.NOISE_MAX_PLAINTEXT for frame in noise.sent))

    def test_split_starts_exactly_where_one_frame_stops_fitting(self):
        for chunk_id in (7, -9_000_000_000_000_000_000):          # a short and a ten-byte varint
            for size in (0, 1, 60_000, 65_000, 65_400, 65_490, 65_500, 65_505, 65_510, 65_515, 65_520, 70_000,
                         130_000, 131_000):
                frames = muse._transport_frames(bytes(size), chunk_id)
                self.assertTrue(all(len(f) <= muse.NOISE_MAX_PLAINTEXT for f in frames), size)
                pieces = []
                for raw in frames:
                    frame = muse.NoiseTransportFrame()
                    frame.ParseFromString(raw)
                    pieces.append(bytes(frame.payload))
                self.assertEqual(b"".join(pieces), bytes(size), size)
                as_one = muse.NoiseTransportFrame(chunk_id=chunk_id, chunk_index=0, total_chunks=1,
                                                  payload=bytes(size)).SerializeToString()
                self.assertEqual(len(frames) == 1, len(as_one) <= muse.NOISE_MAX_PLAINTEXT, size)

    def test_pieces_of_two_requests_get_different_chunk_ids(self):
        noise = StrictNoise()
        gw = _gateway_with([], noise)
        gw._send_envelope(0, bytes(200_000))
        first = len(noise.sent)
        gw._send_envelope(0, bytes(200_000))
        ids_first = {muse.NoiseTransportFrame.FromString(f).chunk_id for f in noise.sent[:first]}
        ids_second = {muse.NoiseTransportFrame.FromString(f).chunk_id for f in noise.sent[first:]}
        self.assertEqual(len(ids_first), 1)
        self.assertEqual(len(ids_second), 1)
        self.assertNotEqual(ids_first, ids_second)

    def test_real_noise_accepts_every_piece_and_the_far_end_reads_them_back(self):
        import os
        from noise.connection import NoiseConnection
        a = NoiseConnection.from_name(b"Noise_XX_25519_AESGCM_SHA256")
        b = NoiseConnection.from_name(b"Noise_XX_25519_AESGCM_SHA256")
        a.set_as_initiator()
        b.set_as_responder()
        a.set_keypair_from_private_bytes(Keypair.STATIC, os.urandom(32))
        b.set_keypair_from_private_bytes(Keypair.STATIC, os.urandom(32))
        a.start_handshake()
        b.start_handshake()
        b.read_message(a.write_message(b""))
        a.read_message(b.write_message(b""))
        b.read_message(a.write_message(b""))
        wire = []
        gw = _gateway_with(wire, a)
        body = os.urandom(1_500_000)
        gw._send_envelope(0, body)
        self.assertTrue(all(len(c) <= 65535 for c in wire))
        pieces, outer = _reassemble([bytes(b.decrypt(c)) for c in wire])
        self.assertEqual(bytes(outer.payload), body)


if __name__ == "__main__":
    unittest.main()
