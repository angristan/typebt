"""Offline self-test, including a process double for the pending seed CLI."""

import hashlib
import http.client
import re
import signal
import struct
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlencode, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import interop
from lab import (
    HOST, SEED_ID, VECTOR, Fixture, Leecher, Seeder, Wire, bencode, check,
    connect, listen, tracker,
)


def announce(url, fields):
    parts = urlsplit(url)
    check(parts.hostname == HOST, "loopback only")
    client = http.client.HTTPConnection(HOST, parts.port, timeout=3)
    try:
        client.request("GET", "/announce?" + urlencode(fields))
        response = client.getresponse()
        check(response.status == 200, "announce error")
        return response.read()
    finally:
        client.close()


def mock_seed(args):
    command, meta, root, flag, address, *options = args
    check((command, flag, address) == ("seed", "--listen", HOST + ":0"), "seed CLI")
    f = Fixture((Path(root) / "single.bin").exists())
    encoded = Path(meta).read_bytes()
    check(encoded.endswith(b"4:info" + bencode(f.info) + b"e"), "wrong metadata")
    with listen() as server:
        port = server.getsockname()[1]
        print(f"listening {HOST}:{port}", flush=True)
        if options == ["--announce"]:
            url = re.search(rb"http://127\.0\.0\.1:\d+/announce", encoded)[0].decode()
            reply = announce(url, dict(info_hash=f.info_hash, peer_id=SEED_ID, port=port,
                                       compact=1, uploaded=0, downloaded=0, left=0, event="started"))
            check(reply[:-3] == b"d8:intervali60e5:peers6:\x7f\0\0\1", "compact reply")
            sock = connect(int.from_bytes(reply[-3:-1], "big"))
        elif options:
            check(options[0] == "--connect" and options[1].startswith(HOST + ":"), "target")
            sock = connect(int(options[1].split(":")[1]))
        else:
            sock, _ = server.accept()
        with sock:
            Seeder(f).serve(sock, initiator=bool(options))
        signal.pause()


class Fragmented:
    def __init__(self, sock):
        self.sock = sock

    def recv(self, size):
        return self.sock.recv(min(size, 97 if size > 100 else 1))

    def settimeout(self, timeout):
        self.sock.settimeout(timeout)

    def sendall(self, data):
        self.sock.sendall(data[:1])
        self.sock.sendall(data[1:])


class LabTests(unittest.TestCase):
    def test_bencode(self):
        self.assertEqual(bencode({b"z": -5, b"a": [b"\0\xff", 0]}),
                         b"d1:al2:\0\xffi0ee1:zi-5ee")
        with self.assertRaises(TypeError):
            bencode({"text": 1})

    def test_tracker_exit_waits_for_an_accepted_announce(self):
        parsing, release = threading.Event(), threading.Event()

        def held(query):
            parsing.set()
            check(release.wait(3), "late announce blocked")
            return {b"event": query.encode()}

        def serve(pool):
            with tracker() as (url, records):
                response = pool.submit(announce, url, {"event": "stopped"})
                self.assertTrue(parsing.wait(2))
            return records.copy(), response

        with patch("lab.parse_query", held), ThreadPoolExecutor(2) as pool:
            closed = pool.submit(serve, pool)
            try:
                self.assertTrue(parsing.wait(2))
                with self.assertRaises(TimeoutError):
                    closed.result(timeout=0.15)
            finally:
                release.set()
            records, response = closed.result(timeout=2)
            self.assertEqual(records, [{b"event": b"event=stopped"}])
            self.assertTrue(response.result(timeout=2))

    def test_vector(self):
        f = Fixture()
        self.assertEqual(f.info_hash.hex(), "1389a6d2d963c274884afe7a0544f71a68da8ed9")
        self.assertEqual(f.bitfield, b"\xf0")
        self.assertEqual(Fixture(True).bitfield, b"\xff\x80")
        for r in VECTOR["requests"]:
            index, begin, length = r["piece"], r["begin"], r["length"]
            self.assertIn((index, begin, length), list(f.requests()))
            block = f.pieces[index][begin:begin + length]
            self.assertEqual(hashlib.sha256(block).hexdigest(), r["sha256"])

    def test_disk_layout(self):
        for single in (True, False):
            f = Fixture(single)
            with tempfile.TemporaryDirectory() as root:
                f.write(root, "http://127.0.0.1:0/announce")
                directory = Path(root) if single else Path(root) / f.name
                for name, content in f.verify(f.data).items():
                    self.assertEqual((directory / name).read_bytes(), content)

    def test_corruption(self):
        f = Fixture()
        data = bytearray(f.data)
        data[98317] ^= 1
        with self.assertRaisesRegex(ValueError, "piece 1"):
            f.verify(data)
        f.hashes[1] = hashlib.sha1(data[f.size:2 * f.size]).digest()
        with self.assertRaisesRegex(ValueError, "B SHA-256"):
            f.verify(data)

    def test_fragmented_transfer(self):
        f = Fixture()
        seed = Seeder(f)
        with listen() as server, ThreadPoolExecutor(1) as pool:
            with connect(server.getsockname()[1]) as client, server.accept()[0] as peer:
                future = pool.submit(seed.serve, peer)
                files = Leecher(f).download(Fragmented(client))
                future.result()
        self.assertEqual(files, f.verify(f.data))
        self.assertEqual(seed.uploaded, len(f.data))

    def test_frames(self):
        with listen() as server, connect(server.getsockname()[1]) as client:
            with server.accept()[0] as peer:
                with self.assertRaises(TimeoutError):
                    Wire(client, 0.02).receive()
                peer.sendall(bytes(4) + struct.pack("!I", 1) + b"\x01" + b"\xff" * 4 + b"\0")
                wire = Wire(client)
                self.assertEqual(wire.receive(), b"\x01")
                with self.assertRaisesRegex(ValueError, "oversized"):
                    wire.receive()
            with self.assertRaises(EOFError):
                wire.receive()

    def test_bad_peer(self):
        f = Fixture()
        hello = b"\x13BitTorrent protocol" + bytes(8) + f.info_hash + SEED_ID
        for response, error in [
            (bytes(68), "protocol"),
            (hello[:28] + bytes(40), "info hash"),
            (hello + b"\0\0\0\2\5\xf1", "bitfield"),
            (hello + b"\0\0\0\2\5\xf0\0\0\0\1\1\0\0\0\11\7" + bytes(8), "block length"),
        ]:
            with listen() as server, connect(server.getsockname()[1]) as client:
                with server.accept()[0] as peer:
                    peer.sendall(response)
                    with self.assertRaisesRegex(ValueError, error):
                        Leecher(f).download(client)

    def test_tracker(self):
        fields = dict(info_hash=bytes(range(20)), peer_id=b"+ &=%\xff\x80" + bytes(13),
                      event="stopped", uploaded=229383, downloaded=0, left=0)
        with tracker() as (url, records):
            self.assertEqual(announce(url, fields), b"d8:intervali60e5:peers0:e")
        self.assertEqual(records[0][b"peer_id"], fields["peer_id"])
        self.assertEqual(records[0][b"info_hash"], fields["info_hash"])
        self.assertEqual(records[0][b"event"], b"stopped")
        self.assertEqual(records[0][b"uploaded"], b"229383")

    def test_seed_accounting(self):
        f = Fixture()
        peer = Leecher(f)
        peer.received = len(f.data)
        peer.peer_id = SEED_ID
        start = {b"info_hash": f.info_hash, b"peer_id": SEED_ID, b"port": b"45678",
                 b"compact": b"1", b"event": b"started", b"uploaded": b"0",
                 b"left": b"0", b"downloaded": b"0"}
        stop = {**start, b"event": b"stopped", b"uploaded": str(peer.received).encode()}
        interop.validate_announces([start, stop], f, 45678, peer)
        for override in ({b"event": b"completed"}, {b"uploaded": b"1"}):
            with self.assertRaises(ValueError):
                interop.validate_announces([start, {**stop, **override}], f, 45678, peer)

    def test_runner(self):
        command = [sys.executable, "-I", "-B", Path(__file__).resolve(), "--mock"]
        for single in (False, True):
            f = Fixture(single)
            for mode in ("inbound", "outbound", "tracker"):
                with self.subTest(single=single, mode=mode):
                    count, records = interop.run(command, f, mode)
                    self.assertEqual(count, len(f.data))
                    self.assertEqual(len(records), int(mode == "tracker"))


if __name__ == "__main__":
    if sys.argv[1:2] == ["--mock"]:
        mock_seed(sys.argv[2:])
    else:
        unittest.main()
