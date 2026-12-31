"""Independent loopback BEP 9 fixture: python3 -I -B tests/test_magnet.py BINARY."""

import hashlib
import re
import socket
import struct
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
CLI = Path(sys.argv.pop(1)).resolve()
BLOCK = 16_384
PROTOCOL = b"\x13BitTorrent protocol"
PEER = b"-PY0001-123456789012"


def make_info(extra=0, private=False):
    return (
        b"d6:lengthi1e4:name1:x12:piece lengthi16384e6:pieces20:"
        + hashlib.sha1(b"x").digest()
        + (b"7:privatei1e" if private else b"")
        + b"1:x%d:" % extra
        + bytes(extra)
        + b"e"
    )


def frame(payload):
    return struct.pack(">I", len(payload)) + payload


def ext(number, payload):
    return frame(bytes([20, number]) + payload)


def hello(number, size, queue=4):
    return ext(0, b"d4:reqqi%de1:md11:ut_metadatai%dee13:metadata_sizei%dee" % (queue, number, size))


def read(peer, n):
    result = bytearray()
    while len(result) < n:
        chunk = peer.recv(n - len(result))
        if not chunk:
            raise EOFError("unexpected client disconnect")
        result.extend(chunk)
    return bytes(result)


def message(peer):
    size = int.from_bytes(read(peer, 4), "big")
    if not 2 <= size < 4096:
        raise AssertionError("invalid outbound message size")
    return read(peer, size)


def data(local, info, index):
    return ext(
        local,
        b"d8:msg_typei1e5:piecei%de10:total_sizei%dee" % (index, len(info))
        + info[index * BLOCK : (index + 1) * BLOCK],
    )


class Magnet(unittest.TestCase):
    @contextmanager
    def client(self, info, error=None, stdin=False, flags=0x10):
        digest = hashlib.sha1(info).digest()
        uri = "magnet:?xt=urn:btih:" + digest.hex() + "&tr=udp%3A%2F%2Ftracker.invalid%3A80"
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            listener.settimeout(4)
            endpoint = "127.0.0.1:%d" % listener.getsockname()[1]
            with subprocess.Popen(
                [CLI, "magnet", "-" if stdin else uri, "--connect", endpoint],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ) as proc:
                try:
                    if stdin:
                        proc.stdin.write(uri.encode() + b"\n")
                        proc.stdin.close()
                        proc.stdin = None
                    with listener.accept()[0] as peer:
                        peer.settimeout(5)
                        sent = read(peer, 68)
                        self.assertEqual(sent[:20], PROTOCOL)
                        self.assertTrue(sent[25] & 16)
                        self.assertEqual(sent[28:48], digest)
                        peer.sendall(PROTOCOL + b"\x01" * 5 + bytes([flags, 0, 5]) + digest + PEER)
                        local = None
                        if flags & 16:
                            handshake = message(peer)
                            self.assertEqual(handshake[:2], b"\x14\x00")
                            local = int(re.search(rb"11:ut_metadatai(\d+)e", handshake)[1])
                            self.assertTrue(1 <= local <= 255)
                        yield peer, local
                        out, err = proc.communicate(timeout=6)
                    if error is None:
                        self.assertEqual(proc.returncode, 0, err)
                        self.assertEqual(out, b"d4:info" + info + b"e")
                        self.assertEqual(err, b"")
                    else:
                        self.assertNotEqual(proc.returncode, 0)
                        self.assertEqual(out, b"")
                        self.assertIn(error, err.lower())
                    self.assertNotIn(b"tracker.invalid", err)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()

    def request(self, peer, number, index):
        self.assertEqual(message(peer), bytes([20, number]) + b"d8:msg_typei0e5:piecei%dee" % index)

    def test_pipeline_out_of_order_short_tail_and_updates(self):
        info = make_info(5 * BLOCK)
        with self.client(info, stdin=True, flags=0xFF) as (peer, local):
            peer.sendall(frame(b"") + frame(b"\x05\x80") + hello(73, len(info), 16))
            for i in range(4):
                self.request(peer, 73, i)
            peer.sendall(ext(0, b"d1:md11:ut_metadatai19eee") + data(local, info, 3))
            self.request(peer, 19, 4)
            peer.sendall(ext(0, b"d4:reqqi2ee") + data(local, info, 1) + data(local, info, 0))
            peer.sendall(data(local, info, 4))
            self.request(peer, 19, 5)
            peer.sendall(data(local, info, 5) + data(local, info, 2))

    def test_split_negotiation_fragmentation_and_unrelated_extensions(self):
        info = make_info()
        with self.client(info) as (peer, local):
            peer.sendall(ext(0, b"d1:md11:ut_metadatai255eee"))
            peer.sendall(ext(0, b"d13:metadata_sizei%dee" % len(info)))
            self.request(peer, 255, 0)
            peer.sendall(ext(255, b"unrelated") + frame(b"\x00"))
            for byte in data(local, info, 0):
                peer.sendall(bytes([byte]))

    def test_unknown_types_before_and_during_negotiated_transfer(self):
        info = make_info(BLOCK)
        with self.client(info) as (peer, local):
            peer.sendall(ext(local, b"d8:msg_typei3ee") + hello(81, len(info), 1))
            self.request(peer, 81, 0)
            peer.sendall(
                ext(local, b"d8:msg_typei77e5:piece3:bad10:total_sizei-1eeopaque")
                + ext(local, b"d8:msg_typei-1ee")
                + ext(local, b"d8:msg_typei0e5:piecei99999ee")
            )
            self.assertEqual(message(peer), b"\x14Qd8:msg_typei2e5:piecei99999ee")
            peer.sendall(data(local, info, 0))
            self.request(peer, 81, 1)
            peer.sendall(ext(local, b"d8:msg_typei8ee" + bytes(BLOCK)) + data(local, info, 1))

    def test_unknown_type_still_has_tail_limit(self):
        info = make_info()
        with self.client(info, b"unexpected extension bytes") as (peer, local):
            peer.sendall(hello(11, len(info)))
            self.request(peer, 11, 0)
            peer.sendall(ext(local, b"d8:msg_typei99ee" + bytes(BLOCK + 1)))

    def test_invalid_or_conflicting_multihash_fails_before_connect(self):
        v1 = "xt=urn:btih:" + hashlib.sha1(make_info()).hexdigest()
        v2 = "xt=urn:btmh:1220" + "00" * 32
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            endpoint = "127.0.0.1:%d" % listener.getsockname()[1]
            for fields in ((v1, v2 + "aa"), (v2, v2[:-1] + "1"), (v1, "%78t=URN%3ABTMH%3A1220")):
                proc = subprocess.run(
                    [CLI, "magnet", "magnet:?" + "&".join(fields), "--connect", endpoint],
                    capture_output=True, timeout=4,
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(proc.stdout, b"")
                self.assertIn(b"btmh", proc.stderr.lower())
            listener.setblocking(False)
            with self.assertRaises(BlockingIOError):
                listener.accept()

    def test_invalid_sizes(self):
        for size in (0, 32 * 1024 * 1024):
            with self.subTest(size=size), self.client(make_info(), b"size") as (peer, _):
                peer.sendall(hello(1, size))

    def test_increase_window_and_reject_inbound_request(self):
        info = make_info(BLOCK)
        with self.client(info) as (peer, local):
            peer.sendall(hello(10, len(info), 1))
            self.request(peer, 10, 0)
            peer.sendall(ext(0, b"d4:reqqi2ee"))
            self.request(peer, 10, 1)
            peer.sendall(ext(local, b"d8:msg_typei0e5:piecei1ee"))
            self.assertEqual(message(peer), b"\x14\x0ad8:msg_typei2e5:piecei1ee")
            peer.sendall(data(local, info, 1) + data(local, info, 0))

    def test_duplicate_response(self):
        info = make_info(BLOCK)
        with self.client(info, b"unsolicited") as (peer, local):
            peer.sendall(hello(9, len(info)))
            self.request(peer, 9, 0)
            self.request(peer, 9, 1)
            peer.sendall(data(local, info, 1) * 2)

    def test_private(self):
        info = make_info(private=True)
        with self.client(info, b"private") as (peer, local):
            peer.sendall(hello(8, len(info)))
            self.request(peer, 8, 0)
            peer.sendall(data(local, info, 0))

    def test_hash_mismatch(self):
        info = make_info()
        with self.client(info, b"hash mismatch") as (peer, local):
            peer.sendall(hello(8, len(info)))
            self.request(peer, 8, 0)
            peer.sendall(data(local, info.replace(b"1:x12:", b"1:y12:"), 0))

    def test_rejection(self):
        info = make_info()
        with self.client(info, b"reject") as (peer, local):
            peer.sendall(hello(8, len(info)))
            self.request(peer, 8, 0)
            peer.sendall(ext(local, b"d8:msg_typei2e5:piecei0ee"))

    def test_disabled_or_changed_size(self):
        info = make_info()
        for number, size, error in [(0, len(info), b"disabled"), (7, 42, b"changed")]:
            with self.subTest(number=number), self.client(info, error) as (peer, _):
                peer.sendall(hello(8, len(info)))
                self.request(peer, 8, 0)
                peer.sendall(hello(number, size))

    def test_no_extension_support(self):
        with self.client(make_info(), b"extension", flags=0xEF):
            pass

    def test_oversized_frame(self):
        with self.client(make_info(), b"oversized") as (peer, _):
            peer.sendall(b"\xff" * 4)

    def test_unsolicited(self):
        info = make_info(BLOCK)
        with self.client(info, b"unsolicited") as (peer, local):
            peer.sendall(hello(12, len(info), 1))
            self.request(peer, 12, 0)
            peer.sendall(data(local, info, 1))

    def test_truncated_block(self):
        info = make_info()
        with self.client(info, b"extent") as (peer, local):
            peer.sendall(hello(8, len(info)))
            self.request(peer, 8, 0)
            packet = data(local, info, 0)
            peer.sendall(frame(packet[4:-1]))

    def test_unrelated_frame_cap_survives_correlated_progress(self):
        info = make_info(BLOCK)
        with self.client(info, b"too many magnet frames") as (peer, local):
            peer.sendall(hello(17, len(info), 1))
            self.request(peer, 17, 0)
            peer.sendall(frame(b"") * 4096 + data(local, info, 0))
            self.request(peer, 17, 1)
            peer.sendall(frame(b"\x00") * 4097)

    def test_stalled_frame(self):
        with self.client(make_info(), b"deadline") as (peer, _):
            peer.sendall(b"\x00\x00\x00\x20\x14")

    def test_invalid_cli_and_bounded_stdin(self):
        for uri, addr, body, error in [
            ("-", "127.0.0.1:4", b"x" * 40000, b"typebt:"),
            ("-", "127.0.0.1:4", b"\xff", b"encoding"),
            ("magnet:?xt=urn:btmh:1220dead", "127.0.0.1:4", b"", b"btmh"),
            ("-", "localhost:9", b"", b"numeric"),
            ("-", "127.0.0.1:0", b"", b"loopback"),
            ("-", "192.0.2.1:9", b"", b"loopback"),
        ]:
            with self.subTest(addr=addr):
                proc = subprocess.run(
                    [CLI, "magnet", uri, "--connect", addr], input=body, capture_output=True, timeout=4
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(proc.stdout, b"")
                self.assertIn(error, proc.stderr.lower())


class MagnetV2(unittest.TestCase):
    @staticmethod
    def link(meta, topics):
        from v2_vectors import encode
        raw = encode(meta[b"info"])
        xt = {"v1": "urn:btih:" + hashlib.sha1(raw).hexdigest(),
              "v2": "urn:btmh:1220" + hashlib.sha256(raw).hexdigest()}
        return "magnet:?" + "&".join("xt=" + xt[topic] for topic in topics)

    def test_seed_to_magnet_v2_mixed_and_btih_only_hybrids(self):
        from interop import listening_port
        from v2_vectors import fixture, encode
        for hybrid, size in [(False, 1), (False, BLOCK * 513), (True, BLOCK * 513 + 1)]:
            data = hashlib.shake_256(b"layer").digest(size)
            meta = fixture([([b"a"], data), ([b"b"], data)], width=BLOCK, hybrid=hybrid)
            meta[b"info"][b"comment"] = b"u" * BLOCK  # Cross a metadata message boundary.
            with self.subTest(hybrid=hybrid, size=size), tempfile.TemporaryDirectory() as name:
                root = Path(name)
                (root / "demo").mkdir()
                for path in ("a", "b"):
                    (root / "demo" / path).write_bytes(data)
                path = root / "demo.torrent"
                path.write_bytes(encode({**meta, b"announce": b"http://invalid"}))
                with subprocess.Popen([CLI, "seed", path, root], stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE) as proc:
                    try:
                        address = f"127.0.0.1:{listening_port(proc.stdout)}"
                        combos = [("v2",)]
                        if hybrid:
                            combos += [("v1", "v2"), ("v2", "v1"), ("v1",)]
                        for topics in combos:
                            result = subprocess.run([CLI, "magnet", "-", "--connect", address],
                                                    input=self.link(meta, topics).encode(),
                                                    capture_output=True, timeout=8)
                            self.assertEqual(result.returncode, 0, (topics, result.stderr))
                            self.assertEqual(result.stdout, encode(meta))
                    finally:
                        proc.terminate()
                        proc.wait(timeout=4)

    @contextmanager
    def scripted(self, meta, topic="v2"):
        from v2_vectors import encode

        info = encode(meta[b"info"])
        with socket.create_server(("127.0.0.1", 0)) as listener:
            listener.settimeout(4)
            endpoint = "127.0.0.1:%d" % listener.getsockname()[1]
            with subprocess.Popen(
                [CLI, "magnet", self.link(meta, [topic]), "--connect", endpoint],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ) as proc:
                try:
                    with listener.accept()[0] as peer:
                        peer.settimeout(5)
                        sent = read(peer, 68)
                        digest = hashlib.sha1(info) if topic == "v1" else hashlib.sha256(info)
                        self.assertEqual(sent[28:48], digest.digest()[:20])
                        self.assertTrue(sent[25] & 16)
                        peer.sendall(sent[:48] + PEER)
                        local = int(re.search(rb"11:ut_metadatai(\d+)e", message(peer))[1])
                        yield listener, peer, local, info
                        out, err = proc.communicate(timeout=6)
                    self.assertEqual(proc.returncode, 0, err)
                    self.assertEqual(out, encode(meta))
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()

    def send_info(self, peer, local, info, remote=78):
        peer.sendall(hello(remote, len(info)))
        for i in range((len(info) + BLOCK - 1) // BLOCK):
            self.assertEqual(message(peer), bytes([20, remote]) + b"d8:msg_typei0e5:piecei%dee" % i)
            peer.sendall(data(local, info, i))

    def test_many_distinct_two_piece_layers_do_not_spend_noise_allowance(self):
        from v2_vectors import digest

        # A common first block and distinct four-byte tails keep the fixture
        # small while producing more than 8,192 independently committed roots.
        files, layers = {}, {}
        first = digest(bytes(BLOCK))
        for i in range(8200):
            layer = first + digest(struct.pack(">I", i))
            root = digest(layer)
            files[b"f%05d" % i] = {b"": {b"length": BLOCK + 4, b"pieces root": root}}
            layers[root] = layer
        meta = {b"info": {b"file tree": files, b"piece length": BLOCK, b"meta version": 2,
                          b"name": b"demo"}, b"piece layers": layers}
        with self.scripted(meta) as (_, peer, local, info):
            self.send_info(peer, local, info)
            for root in sorted(layers):
                request = message(peer)
                self.assertEqual(request, b"\x15" + root + struct.pack(">IIII", 0, 0, 2, 0))
                peer.sendall(frame(b"\x16" + request[1:] + layers[root]))

    def test_btih_hybrid_closes_before_second_handshake(self):
        from v2_vectors import fixture

        meta = fixture([([b"a"], b"a" * (BLOCK + 7))], width=BLOCK, hybrid=True)
        with self.scripted(meta, "v1") as (listener, first, local, info):
            self.send_info(first, local, info)
            # A sequential peer will not service the v2 connection until EOF.
            self.assertEqual(first.recv(1), b"")
            with listener.accept()[0] as second:
                second.settimeout(4)
                sent = read(second, 68)
                self.assertEqual(sent[28:48], hashlib.sha256(info).digest()[:20])
                self.assertFalse(sent[25] & 16)
                second.sendall(sent[:48] + PEER)
                root, layer = next(iter(meta[b"piece layers"].items()))
                request = message(second)
                self.assertEqual(request, b"\x15" + root + struct.pack(">IIII", 0, 0, 2, 0))
                second.sendall(frame(request))
                self.assertEqual(message(second), b"\x17" + request[1:])
                second.sendall(frame(b"\x16" + request[1:] + layer))

    def test_reciprocal_requests_across_negotiation_info_and_layers(self):
        from v2_vectors import fixture

        meta = fixture([([b"a"], b"a" * (BLOCK + 1))], width=BLOCK)
        root, layer = next(iter(meta[b"piece layers"].items()))
        hash_args = root + struct.pack(">IIII", 0, 0, 2, 0)
        with self.scripted(meta) as (_, peer, local, info):
            request = ext(local, b"d8:msg_typei0e5:piecei0ee")
            reject = b"d8:msg_typei2e5:piecei0ee"
            peer.sendall(ext(0, b"d1:md11:ut_metadatai41eee") + request)
            self.assertEqual(message(peer), bytes([20, 41]) + reject)
            peer.sendall(ext(0, b"d13:metadata_sizei%dee" % len(info)))
            self.assertEqual(message(peer), bytes([20, 41]) + b"d8:msg_typei0e5:piecei0ee")
            peer.sendall(frame(b"\x15" + hash_args) + request)
            self.assertEqual(message(peer), b"\x17" + hash_args)
            self.assertEqual(message(peer), bytes([20, 41]) + reject)
            peer.sendall(data(local, info, 0))
            self.assertEqual(message(peer), b"\x15" + hash_args)
            peer.sendall(request + ext(0, b"d1:md11:ut_metadatai72eee") + request)
            self.assertEqual(message(peer), bytes([20, 41]) + reject)
            self.assertEqual(message(peer), bytes([20, 72]) + reject)
            peer.sendall(hello(0, len(info)) + request + hello(203, len(info)) + request)
            self.assertEqual(message(peer), bytes([20, 203]) + reject)
            peer.sendall(frame(b"\x16" + hash_args + layer))

    def trial(self, fault=None):
        from v2_proof import response, tree
        from v2_vectors import fixture, encode
        content = b"a" * (9 * BLOCK + 1)
        meta = fixture([([b"demo"], content)])
        if fault == "private":
            meta[b"info"][b"private"] = 1
        info = encode(meta[b"info"])
        uri = self.link(meta, ["v2"])
        if fault == "hash":
            uri = uri[:-1] + ("0" if uri[-1] != "0" else "1")
        if fault == "wrong-v1":
            uri += "&xt=urn:btih:" + "00" * 20
        if fault == "not-hybrid":
            uri = self.link(meta, ["v1", "v2"])
        with socket.create_server(("127.0.0.1", 0)) as listener:
            listener.settimeout(4)
            endpoint = "127.0.0.1:%d" % listener.getsockname()[1]
            with subprocess.Popen([CLI, "magnet", uri, "--connect", endpoint],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                try:
                    with listener.accept()[0] as peer:
                        peer.settimeout(4)
                        sent = read(peer, 68)
                        self.assertEqual(sent[28:48], hashlib.sha256(info).digest()[:20])
                        peer.sendall(sent[:48] + PEER)
                        local = int(re.search(rb"11:ut_metadatai(\d+)e", message(peer))[1])
                        if fault == "collision":
                            peer.sendall(ext(0, b"d1:md11:ut_metadatai21e6:ut_pexi72ee13:metadata_sizei%dee" % len(info)))
                        else:
                            peer.sendall(hello(21, len(info)))
                        self.assertEqual(message(peer), b"\x14\x15d8:msg_typei0e5:piecei0ee")
                        peer.sendall(data(local, info, 0))
                        if fault in ("hash", "private", "wrong-v1", "not-hybrid"):
                            self.assertEqual(peer.recv(1), b"")  # No requests before authentication.
                        else:
                            answer = response(tree(content), 2, 0, 4, 1)
                            self.assertEqual(message(peer), b"\x15" + answer[1:49])
                            if fault == "reject":
                                answer = b"\x17" + answer[1:49]
                            if fault == "proof":
                                answer = answer[:51] + bytes([answer[51] ^ 1]) + answer[52:]
                            if fault == "unmatched":
                                answer = answer[:2] + bytes([answer[2] ^ 1]) + answer[3:]
                            extra = ext(0, b"d1:md11:ut_metadatai72eee") if fault == "collision" else b""
                            peer.sendall(bytes(4) + frame(b"\x05\xe0") + extra + frame(answer))
                        out, err = proc.communicate(timeout=5)
                        if fault:
                            self.assertNotEqual(proc.returncode, 0)
                            self.assertFalse(out)
                        else:
                            self.assertEqual(proc.returncode, 0, err)
                            self.assertEqual(out, encode(meta))
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()

    def test_hash_identity_and_proof_before_use(self):
        for fault in (None, "hash", "private", "wrong-v1", "not-hybrid", "proof", "unmatched", "reject", "collision"):
            with self.subTest(fault=fault):
                self.trial(fault)


class Share(unittest.TestCase):
    @contextmanager
    def seed(self, info, announce=None):
        from interop import listening_port
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            (root / "x").write_bytes(b"x")
            meta = root / "x.torrent"
            url = (announce or "http://invalid").encode()
            meta.write_bytes(b"d8:announce%d:" % len(url) + url + b"4:info" + info + b"e")
            cmd = [CLI, "seed", meta, root]
            if announce:
                cmd.append("--announce")
            with subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE) as proc:
                try:
                    endpoint = ("127.0.0.1", listening_port(proc.stdout))
                    yield meta, endpoint
                finally:
                    proc.terminate()
                    proc.wait(timeout=4)

    def handshake(self, peer, info, private=False):
        peer.sendall(PROTOCOL + bytes(5) + b"\x10\x00\x00" + hashlib.sha1(info).digest() + PEER)
        reserved = read(peer, 68)[25]
        self.assertEqual(bool(reserved & 16), not private)
        self.assertEqual(message(peer), b"\x05\x80")
        if private:
            return None
        handshake = message(peer)
        self.assertEqual(handshake[:2], b"\x14\x00")
        self.assertIn(b"13:metadata_sizei%de" % len(info), handshake)
        return int(re.search(rb"11:ut_metadatai(\d+)e", handshake)[1])

    def test_private_never_advertises_or_offers_metadata(self):
        from lab import listen, tracker

        info = make_info(extra=BLOCK, private=True)
        with listen() as server, tracker(server.getsockname()[1]) as (url, records), \
                self.seed(info, url), server.accept()[0] as peer:
            peer.settimeout(4)
            self.assertTrue(records)
            self.handshake(peer, info, private=True)
            peer.sendall(hello(22, len(info)) + ext(3, b"d8:msg_typei0e5:piecei0ee") + frame(b"\x02"))
            # The next frame must be the regular unchoke, with no extension
            # handshake, metadata response or rejection enqueued before it.
            self.assertEqual(read(peer, 5), frame(b"\x01"))
            peer.sendall(frame(b"\x06" + struct.pack(">III", 0, 0, 1)))
            self.assertEqual(message(peer), b"\x07" + bytes(8) + b"x")

    def test_unknown_types_out_of_range_disable_and_resume(self):
        info = make_info()
        with self.seed(info) as (_, endpoint), socket.create_connection(endpoint, 4) as peer:
            method = self.handshake(peer, info)
            request = ext(method, b"d8:msg_typei0e5:piecei0ee")
            peer.sendall(
                hello(41, len(info))
                + ext(method, b"d8:msg_typei4ee")
                + ext(method, b"d8:msg_typei9e5:piecele10:total_size3:fooetail")
                + ext(method, b"d8:msg_typei0e5:piecei9223372036854775807ee")
                + request
            )
            self.assertEqual(message(peer), bytes([20, 41]) + b"d8:msg_typei2e5:piecei9223372036854775807ee")
            self.assertEqual(message(peer), data(41, info, 0)[4:])
            peer.sendall(hello(0, len(info)) + request + frame(b"\x02"))
            self.assertEqual(read(peer, 5), frame(b"\x01"))
            peer.sendall(hello(255, len(info)) + ext(0, b"d4:reqqi1ee") + request)
            self.assertEqual(message(peer), data(255, info, 0)[4:])

    def test_pipeline_backpressure_and_per_connection_upload_limit(self):
        info = make_info()
        with self.seed(info) as (_, endpoint), socket.create_connection(endpoint, 4) as peer:
            method = self.handshake(peer, info)
            request = ext(method, b"d8:msg_typei0e5:piecei0ee")
            peer.sendall(hello(42, len(info)) + request * 21)
            for _ in range(18):
                self.assertEqual(message(peer), data(42, info, 0)[4:])
            for _ in range(3):
                self.assertEqual(message(peer), bytes([20, 42]) + b"d8:msg_typei2e5:piecei0ee")
            peer.sendall(frame(b"\x02"))
            self.assertEqual(read(peer, 5), frame(b"\x01"))

    def test_roundtrip_multiblock_exact_info_and_no_trackers(self):
        info = make_info(extra=18 * BLOCK + 9)
        with self.seed(info) as (_, endpoint):
            uri = b"magnet:?xt=urn:btih:" + hashlib.sha1(info).hexdigest().encode()
            result = subprocess.run([CLI, "magnet", "-", "--connect", "%s:%d" % endpoint],
                                    input=uri, capture_output=True, timeout=6)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, b"d4:info" + info + b"e")

    def test_id_updates_and_tampered_source_rejected_per_block(self):
        info = make_info(extra=BLOCK * 2)
        with self.seed(info) as (meta, endpoint), socket.create_connection(endpoint, 4) as peer:
            method = self.handshake(peer, info)
            peer.sendall(hello(90, len(info)) + ext(method, b"d8:msg_typei0e5:piecei2ee"))
            self.assertEqual(message(peer), data(90, info, 2)[4:])
            source = bytearray(meta.read_bytes())
            source[source.index(info) + 10] ^= 1
            meta.write_bytes(source)
            peer.sendall(hello(18, len(info)) + ext(method, b"d8:msg_typei0e5:piecei0ee"))
            self.assertEqual(message(peer), bytes([20, 18]) + b"d8:msg_typei2e5:piecei0ee")
            peer.sendall(ext(method, b"d8:msg_typei0e5:piecei1ee"))
            expected = data(18, info, 1)
            self.assertEqual(read(peer, len(expected)), expected)


if __name__ == "__main__":
    unittest.main()
