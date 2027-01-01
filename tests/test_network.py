"""Adverse TCP/UDP scenarios. Use a private loopback network and synthetic data."""

import concurrent.futures
import hashlib
import select
import socket
import struct
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from interop import listening_port
from lab import (
    BLOCK, HOST, LEECH_ID, PROTOCOL, SEED_ID, Fixture, Leecher,
    Wire, bencode, connect, listen, tracker,
)

BINARY = Path(sys.argv.pop(1)).resolve(strict=True)


def frame(body):
    return struct.pack("!I", len(body)) + body


def request(index=1, begin=32768, length=BLOCK, command=6):
    return frame(struct.pack("!BIII", command, index, begin, length))


@contextmanager
def process(*args):
    with subprocess.Popen([BINARY, *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        try:
            yield proc, listening_port(proc.stdout)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                raise


def begin(sock, fixture):
    w = Wire(sock)
    w.handshake(fixture.info_hash, LEECH_ID, True)
    if w.receive() != b"\x05" + fixture.bitfield:
        raise ValueError("unexpected bitfield")
    w.message(b"\x02")
    if w.receive() != b"\x01":
        raise ValueError("expected unchoke")
    return w


def seed_peer(sock, fixture):
    wire = Wire(sock)
    wire.handshake(fixture.info_hash, SEED_ID, False)
    wire.message(b"\x05" + fixture.bitfield)
    bits = wire.receive()
    if not bits.startswith(b"\x05") or wire.receive() != b"\x02":
        raise ValueError("expected bitfield and interested")
    wire.message(b"\x01")
    return wire, bits[1:]


def serve_piece(wire, fixture, index, *, corrupt=False, reverse=False):
    data = fixture.pieces[index]
    blocks = []
    for _ in range(0, len(data), BLOCK):
        kind, piece, begin, length = struct.unpack("!BIII", wire.receive())
        if kind != 6 or piece != index or length != min(BLOCK, len(data) - begin):
            raise ValueError(f"request: {kind}, {piece}, {begin}, {length}")
        content = data[begin:begin + length]
        if corrupt and not begin:
            content = bytes([content[0] ^ 1]) + content[1:]
        blocks.append(b"\x07" + struct.pack("!II", piece, begin) + content)
    for block in (reversed(blocks) if reverse else blocks):
        wire.message(block)


class TransferFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.f = Fixture()
        self.meta = self.f.write(self.root, "http://127.0.0.1:1/announce")
        self.dest = self.root / "download"
        self.dest.mkdir()

    def payload(self):
        path = self.dest / self.f.name
        return b"".join((path / name).read_bytes() for name, *_ in self.f.files)


class Fast(TransferFixture):
    @staticmethod
    def indexed(kind, index):
        return frame(struct.pack("!BI", kind, index))

    def hello(self, sock, *, initiator=True, flags=4, identity=None, expected=None):
        wire = Wire(sock, 6)
        key = identity or self.f.info_hash
        local = PROTOCOL + bytes(7) + bytes([flags]) + key + (LEECH_ID if initiator else SEED_ID)
        if initiator:
            wire.send(local)
        reply = wire.read(68)
        self.assertEqual(reply[:20], PROTOCOL)
        self.assertEqual(reply[28:48], expected or key)
        self.assertEqual(reply[27] & 4, 4)
        if not initiator:
            wire.send(local)
        return wire

    @staticmethod
    def grants(identity, count):
        seed = b"\x7f\0\0\0" + identity
        chosen = []
        while len(chosen) < min(10, count):
            seed = hashlib.sha1(seed).digest()
            for word in struct.unpack("!5I", seed):
                index = word % count
                if index not in chosen:
                    chosen.append(index)
                if len(chosen) == min(10, count):
                    break
        return chosen

    def seed_preamble(self, wire, identity, count):
        self.assertEqual(wire.receive(), b"\x0e")
        grants = self.grants(identity, count)
        for i in grants:
            self.assertEqual(wire.receive(), self.indexed(17, i)[4:])
        return grants

    def test_fast_sender_grants_choked_replies_cancel_and_exact_rejects(self):
        content = bytes(range(37))
        info = {b"length": len(content), b"name": b"demo", b"piece length": 1,
                b"pieces": b"".join(hashlib.sha1(bytes([v])).digest() for v in content)}
        (self.root / "demo").write_bytes(content)
        identity = hashlib.sha1(bencode(info)).digest()
        self.meta.write_bytes(bencode({b"info": info}))
        with process("seed", self.meta, self.root) as (_, port), connect(port) as sock:
            w = self.hello(sock, identity=identity)
            grants = self.seed_preamble(w, identity, len(content))
            yes = grants[0]
            no = next(i for i in range(len(content)) if i not in grants)
            w.send(frame(b"\x0f") + request(no, 0, 1) + request(yes, 0, 1))
            self.assertEqual(w.receive(), request(no, 0, 1, 16)[4:])
            self.assertEqual(w.receive(), b"\x07" + struct.pack("!II", yes, 0) + bytes([yes]))
            w.send(frame(b"\x02") + request(no, 0, 1) + request(no, 0, 1, 8))
            self.assertEqual(w.receive(), b"\x01")
            # TCP may split adjacent frames. Once a response is in flight,
            # completing it is legal. Check one answer for every request.
            response = b"\x07" + struct.pack("!II", no, 0) + bytes([no])
            self.assertIn(w.receive(), [request(no, 0, 1, 16)[4:], response])
            w.send(request(yes, 0, 1) * 2 + request(no, 0, 2))
            replies = [w.receive() for _ in range(3)]
            replies.remove(request(no, 0, 2, 16)[4:])
            ok = b"\x07" + struct.pack("!II", yes, 0) + bytes([yes])
            replies.remove(ok)
            self.assertIn(replies[0], [ok, request(yes, 0, 1, 16)[4:]])
            w.send(request(no, 0, 1) + frame(b"\x03"))
            self.assertIn(w.receive(), [request(no, 0, 1, 16)[4:], response])
            w.message(b"\x02")
            w.send(request(no, 0, 2))
            self.assertEqual(w.receive(), request(no, 0, 2, 16)[4:])

    def test_negotiation_order_ranges_and_unsolicited_replies(self):
        index = self.indexed
        with process("seed", self.meta, self.root) as (proc, port):
            for bad in (index(13, 1), frame(b"\x0e"), frame(b"\x0f"), request(command=16), index(17, 1)):
                with self.subTest(unnegotiated=bad), connect(port) as sock:
                    w = self.hello(sock, flags=0)
                    self.assertEqual(w.receive(), b"\x05" + self.f.bitfield)
                    w.send(bad)
                    self.assertEqual(sock.recv(1), b"")
            none = frame(b"\x0f")
            for bad in (frame(b"\x02"), index(17, 1), none + frame(b"\x0e"), none + none,
                        none + frame(b"\x05" + self.f.bitfield), none + index(13, len(self.f.pieces)),
                        none + index(17, 0xffffffff), none + frame(b"\x0d"),
                        none + request(command=16), none + frame(b"\x07" + bytes(8) + b"x")):
                with self.subTest(negotiated=bad), connect(port) as sock:
                    w = self.hello(sock)
                    self.seed_preamble(w, self.f.info_hash, len(self.f.pieces))
                    w.send(bad)
                    self.assertEqual(sock.recv(1), b"")
            self.assertIsNone(proc.poll())

    def test_choked_grant_is_not_availability_and_rejection_stops_requests(self):
        with listen() as server, process("download", self.meta, self.dest, "--connect",
                                         f"{HOST}:{server.getsockname()[1]}") as (proc, _), \
                server.accept()[0] as sock:
            w = self.hello(sock, initiator=False)
            self.assertEqual(w.receive(), b"\x0f")
            self.assertEqual(w.receive(), b"\x02")
            w.send(frame(b"\x0f") + self.indexed(17, 1) + self.indexed(13, 3) + self.indexed(4, 3))
            self.assertFalse(select.select([sock], [], [], 0.1)[0])
            w.send(self.indexed(4, 1))
            blocks = [w.receive() for _ in range(4)]
            self.assertEqual(blocks, [request(1, n * BLOCK)[4:] for n in range(4)])
            w.send(b"".join(frame(b"\x10" + b[1:]) for b in blocks))
            self.assertFalse(select.select([sock], [], [], 0.15)[0])
            w.send(self.indexed(4, 0) + self.indexed(4, 2) + frame(b"\x01"))
            for i in (3, 0, 1, 2):
                serve_piece(w, self.f, i)
            self.assertEqual(proc.wait(timeout=4), 0)
            self.f.verify(self.payload())

    def test_choke_keeps_correlated_pieces_and_only_retries_rejected_block(self):
        with listen() as server, process("download", self.meta, self.dest, "--connect",
                                         f"{HOST}:{server.getsockname()[1]}") as (proc, _), \
                server.accept()[0] as sock:
            w = self.hello(sock, initiator=False)
            self.assertEqual(w.receive(), b"\x0f")
            self.assertEqual(w.receive(), b"\x02")
            w.send(frame(b"\x0e") + self.indexed(13, 2) + frame(b"\x01"))
            blocks = [w.receive() for _ in range(4)]
            self.assertEqual(blocks, [request(2, n * BLOCK)[4:] for n in range(4)])

            def piece(n):
                return frame(b"\x07" + blocks[n][1:9] + self.f.pieces[2][n * BLOCK:(n + 1) * BLOCK])

            # One request is rejected after choke. The other three remain
            # outstanding, including the last response after unchoke.
            w.send(frame(b"\x00") + piece(3) + frame(b"\x10" + blocks[1][1:]) + piece(0))
            self.assertFalse(select.select([sock], [], [], 0.1)[0])
            w.send(frame(b"\x01") + piece(2))
            self.assertEqual(w.receive(), blocks[1])
            w.send(piece(1))
            for i in (3, 0, 1):
                serve_piece(w, self.f, i)
            self.assertEqual(proc.wait(timeout=4), 0)
            self.f.verify(self.payload())

    def test_fast_choke_before_last_reject_keeps_every_received_block(self):
        with listen() as server, process("download", self.meta, self.dest, "--connect",
                                         f"{HOST}:{server.getsockname()[1]}") as (proc, _), \
                server.accept()[0] as sock:
            w = self.hello(sock, initiator=False)
            self.assertEqual((w.receive(), w.receive()), (b"\x0f", b"\x02"))
            w.send(frame(b"\x0e") + frame(b"\x01"))
            blocks = [w.receive() for _ in range(4)]
            self.assertEqual(blocks, [request(0, n * BLOCK)[4:] for n in range(4)])
            for n, block in enumerate(blocks):
                w.message(b"\x07" + block[1:9] + self.f.pieces[0][n * BLOCK:(n + 1) * BLOCK])
                if n == 3:
                    break
                # Every pending request is explicitly answered before the
                # next unchoke. Each round should need one fewer block.
                rest = blocks[n + 1:]
                w.send(frame(b"\x00") + b"".join(frame(b"\x10" + b[1:]) for b in rest))
                self.assertFalse(select.select([sock], [], [], 0.1)[0])
                w.message(b"\x01")
                self.assertEqual([w.receive() for _ in rest], rest)
            for i in (1, 2, 3):
                serve_piece(w, self.f, i)
            self.assertEqual(proc.wait(timeout=4), 0)
            self.f.verify(self.payload())

    def test_fast_choked_partial_yields_to_another_ready_peer(self):
        with process("download", self.meta, self.dest) as (proc, port), \
                connect(port) as first, connect(port) as other:
            a = self.hello(first)
            b = self.hello(other)
            for w in (a, b):
                self.assertEqual((w.receive(), w.receive()), (b"\x0f", b"\x02"))
            a.send(frame(b"\x05\x80") + frame(b"\x01"))
            requests = [a.receive() for _ in range(4)]
            a.message(b"\x07" + requests[0][1:9] + self.f.pieces[0][:BLOCK])
            a.send(frame(b"\x00") + b"".join(frame(b"\x10" + block[1:]) for block in requests[1:]))
            b.send(frame(b"\x05\x80") + frame(b"\x01"))
            for n in range(1, 4):
                begin = n * BLOCK
                self.assertEqual(b.receive(), struct.pack("!BIII", 6, 0, begin, BLOCK))
                b.message(struct.pack("!BII", 7, 0, begin) + self.f.pieces[0][begin:begin + BLOCK])
            b.send(b"".join(self.indexed(4, i) for i in (1, 2, 3)))
            for i in (1, 2, 3):
                serve_piece(b, self.f, i)
            self.assertEqual(proc.wait(timeout=4), 0)
            self.f.verify(self.payload())

    def test_hybrid_grants_use_upgraded_identity(self):
        from v2_vectors import fixture
        content = b"abc" * (5 * BLOCK)
        meta = fixture([([b"demo"], content)], hybrid=True)
        del meta[b"info"][b"files"]
        meta[b"info"][b"length"] = len(content)
        info = bencode(meta[b"info"])
        v1 = hashlib.sha1(info).digest()
        v2 = hashlib.sha256(info).digest()[:20]
        (self.root / "demo").write_bytes(content)
        self.meta.write_bytes(bencode(meta))
        with process("seed", self.meta, self.root) as (_, port), connect(port) as sock:
            w = self.hello(sock, flags=20, identity=v1, expected=v2)
            self.seed_preamble(w, v2, len(meta[b"info"][b"pieces"]) // 20)
            w.send(frame(b"\x0f") + request(0, 0, BLOCK))
            self.assertEqual(w.receive(), b"\x07" + bytes(8) + content[:BLOCK])


class Network(TransferFixture):
    def test_outbound_pex_omits_listener_on_another_address_family(self):
        from reference_pex import handshake
        with socket.create_server(("::1", 0), family=socket.AF_INET6) as listener:
            listener.settimeout(4)
            port = listener.getsockname()[1]
            with process("seed", self.meta, self.root, "--pex", "--listen", "127.0.0.1:0",
                         "--connect", f"[::1]:{port}"), listener.accept()[0] as peer:
                _, remote, advertised = handshake(peer, self.f, port, typebt=True)
                self.assertEqual(remote, 1)
                self.assertIsNone(advertised)

    def test_fragmented_handshake_and_pipelined_cancel(self):
        with process("seed", self.meta, self.root) as (proc, port), connect(port) as sock:
            hello = PROTOCOL + b"\x01" * 8 + self.f.info_hash + LEECH_ID
            for i in range(0, 68, 3):
                sock.sendall(hello[i:i + 3])
            wire = Wire(sock)
            self.assertEqual(wire.read(68)[28:48], self.f.info_hash)
            self.assertEqual(wire.receive(), b"\x05" + self.f.bitfield)
            wire.send(frame(b"\x02") + bytes(4) + request() + request(command=8) + request(3, 32768, 7))
            self.assertEqual(wire.receive(), b"\x01")
            # TCP may have delivered the request before the cancel. A
            # response already on the stream is legal; reject duplicates
            # or an uncorrelated block either way.
            reply = wire.receive()
            if reply[:9] == b"\x07" + struct.pack("!II", 1, 32768):
                self.assertEqual(reply[9:], self.f.data[98304:98304 + BLOCK])
                reply = wire.receive()
            self.assertEqual(reply, b"\x07" + struct.pack("!II", 3, 32768) + self.f.data[-7:])
            wire.send(request())
            reply = wire.receive()
            self.assertEqual(reply[9:], self.f.data[98304:98304 + BLOCK])
            self.assertIsNone(proc.poll())

    def test_corruption_after_start_never_leaves_socket(self):
        with process("seed", self.meta, self.root) as (proc, port), connect(port) as sock:
            w = begin(sock, self.f)
            b = self.root / self.f.name / "B"
            old = b.read_bytes()
            b.write_bytes(bytes([old[0] ^ 1]) + old[1:])
            w.send(request())
            self.assertEqual(sock.recv(1), b"")
            self.assertEqual(proc.wait(timeout=3), 1)
            self.assertIn(b"piece 1", proc.stderr.read())

    def test_seed_reopens_ancestors_between_batches(self):
        # A symlink to the original tree still has exactly the right data.
        # A retained descriptor or a follow-on-open would serve that data.
        fixture = Fixture(single=True)
        parent = self.root / "source"
        root = parent / "payload"
        meta = fixture.write(root, "http://127.0.0.1:1/announce")
        self.meta.write_bytes(meta.read_bytes())
        with process("seed", self.meta, root) as (proc, port), connect(port) as sock:
            w = begin(sock, fixture)
            w.send(b"".join(request(i, 0) for i in range(6)))
            for i in range(6):
                self.assertEqual(w.receive(), struct.pack("!BII", 7, i, 0) + fixture.pieces[i][:BLOCK])
            moved = parent.rename(self.root / "old")
            parent.symlink_to(moved, target_is_directory=True)
            w.send(request(6, 0))
            self.assertEqual(sock.recv(1), b"")
            self.assertEqual(proc.wait(timeout=3), 1)
            self.assertIn(b"piece 6", proc.stderr.read())

    def test_pipelined_miss_verifies_unrequested_tail_of_every_piece(self):
        fixture = Fixture(single=True)
        meta = fixture.write(self.root, "http://127.0.0.1:1/announce")
        with process("seed", meta, self.root) as (proc, port), connect(port) as sock:
            w = begin(sock, fixture)
            with (self.root / fixture.name).open("r+b") as payload:
                payload.seek(5 * fixture.size - 1)
                payload.write(bytes([fixture.pieces[4][-1] ^ 1]))
            w.send(b"".join(request(i, 0) for i in range(5)))
            for i in range(4):
                self.assertEqual(w.receive(), struct.pack("!BII", 7, i, 0) + fixture.pieces[i][:BLOCK])
            self.assertEqual(sock.recv(1), b"")
            self.assertEqual(proc.wait(timeout=3), 1)
            self.assertIn(b"piece 4", proc.stderr.read())

    def test_wrong_torrent_invalid_ranges_and_unknown_messages(self):
        with process("seed", self.meta, self.root) as (proc, port):
            with connect(port) as sock:
                sock.sendall(PROTOCOL + bytes(48))
                self.assertEqual(sock.recv(1), b"")
            for bad in (b"\xff" * 4, request(4), request(1, 0, BLOCK + 1),
                        request(1, 0, 0), request(3, 32768, 8), frame(b"\x05\xff")):
                with connect(port) as sock:
                    begin(sock, self.f).send(bad)
                    self.assertEqual(sock.recv(1), b"")
            with connect(port) as sock:
                w = begin(sock, self.f)
                w.send(frame(b"\x63unknown") + request(0, 3, 43))
                self.assertEqual(w.receive()[9:], self.f.data[3:46])
            self.assertIsNone(proc.poll())

    def test_multiple_receivers_survive_idle_peer(self):
        def receive(_):
            with connect(port) as sock:
                Leecher(self.f).download(sock)
        with process("seed", self.meta, self.root) as (proc, port), connect(port) as idle:
            idle.sendall(PROTOCOL[:8])
            with concurrent.futures.ThreadPoolExecutor(8) as pool:
                list(pool.map(receive, range(16)))
            self.assertIsNone(proc.poll())
            proc.terminate()
            self.assertEqual(proc.wait(timeout=4), 0)
            self.assertIn(f"uploaded {16 * len(self.f.data)} bytes".encode(), proc.stdout.read())

    def test_fail_closed_policy_and_no_network_during_failed_verify(self):
        for args in (["--connect", "192.0.2.1:1234"], ["--listen", "0.0.0.0:0"], ["--connect", "localhost:1"]):
            result = subprocess.run([BINARY, "seed", self.meta, self.root, *args], capture_output=True, timeout=3)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, b"")
        with tracker() as (url, records):
            self.meta = self.f.write(self.root, url)
            (self.root / self.f.name / "A").write_bytes(bytes(98317))
            result = subprocess.run([BINARY, "seed", self.meta, self.root, "--announce"], capture_output=True, timeout=3)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, b"")
            self.assertFalse(records)

    def test_private_transfer_rejects_manual_discovery(self):
        with tracker() as (url, records):
            self.meta.write_bytes(bencode({b"announce": url.encode(), b"info": {**self.f.info, b"private": 1}}))
            for options in ([], ["--connect", HOST + ":1", "--announce"]):
                result = subprocess.run([BINARY, "seed", self.meta, self.root, *options], capture_output=True, timeout=3)
                self.assertEqual(result.returncode, 1)
                self.assertFalse(records)

    def test_udp_tracker_checks_sender_transaction_and_event(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp, listen() as listener:
            udp.bind((HOST, 0))
            udp.settimeout(4)
            self.meta = self.f.write(self.root, f"udp://{HOST}:{udp.getsockname()[1]}/announce")
            with process("seed", self.meta, self.root, "--announce") as (proc, port):
                keys = []
                for event, total in ((2, 0), (3, len(self.f.data))):
                    req, sender = udp.recvfrom(1024)
                    magic, command, tx = struct.unpack("!QII", req)
                    self.assertEqual((magic, command), (0x41727101980, 0))
                    udp.sendto(struct.pack("!IIQ", 0, tx ^ 1, 0), sender)
                    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as other:
                        other.sendto(struct.pack("!IIQ", 0, tx, 0), sender)
                    udp.sendto(struct.pack("!IIQ", 0, tx, 42), sender)
                    announce, origin = udp.recvfrom(1024)
                    self.assertEqual(origin, sender)
                    conn, command, tx = struct.unpack("!QII", announce[:16])
                    self.assertEqual((conn, command, len(announce)), (42, 1, 98))
                    self.assertEqual(announce[16:36], self.f.info_hash)
                    keys.append(announce[88:92])
                    self.assertEqual(struct.unpack("!QQQI", announce[56:84]), (0, 0, total, event))
                    self.assertEqual(struct.unpack("!H", announce[-2:]), (port,))
                    peer = socket.inet_aton(HOST) + struct.pack("!H", listener.getsockname()[1])
                    udp.sendto(struct.pack("!IIIII", 1, tx, 120, 1, 1) + peer, sender)
                    if event == 2:
                        with listener.accept()[0] as sock:
                            Leecher(self.f).download(sock, initiator=False)
                        proc.terminate()
                self.assertEqual(proc.wait(timeout=3), 0)
                self.assertEqual(keys[0], keys[1])

    def test_download_reorders_blocks_and_announces_completion_once(self):
        with listen() as server, tracker(server.getsockname()[1]) as (url, records):
            self.meta = self.f.write(self.root, url)
            with process("download", self.meta, self.dest, "--announce") as (proc, _):
                with server.accept()[0] as sock:
                    wire, bits = seed_peer(sock, self.f)
                    self.assertEqual(bits, b"\x00")
                    for i in range(len(self.f.pieces)):
                        serve_piece(wire, self.f, i, reverse=True)
                self.assertEqual(proc.wait(timeout=4), 0)
            self.assertEqual([r[b"event"] for r in records], [b"started", b"completed", b"stopped"])
            self.assertRegex(records[0][b"key"], rb"^[0-9A-F]{8}$")
            self.assertEqual(len({r[b"key"] for r in records}), 1)
            self.assertEqual(int(records[0][b"left"]), len(self.f.data))
            self.assertEqual(int(records[-1][b"left"]), 0)
            self.assertEqual(int(records[-1][b"downloaded"]), len(self.f.data))
            self.f.verify(self.payload())

    def test_cli_completion_while_initial_announce_remains_in_flight(self):
        # Split one verified piece over many files, so publication must
        # yield to peer and tracker work between filesystem batches.
        data = b"x" * 2048
        info = {b"files": [{b"path": [str(i).encode()], b"length": 1}
                           for i in range(len(data))], b"name": b"split",
                b"piece length": BLOCK, b"pieces": hashlib.sha1(data).digest()}
        digest = hashlib.sha1(bencode(info)).digest()
        reply = bencode({b"interval": 60, b"peers": b""})
        answer = b"HTTP/1.0 200 OK\r\nContent-Length: %d\r\n\r\n" % len(reply) + reply

        def expect(sock, event):
            sock.settimeout(3)
            data = b""
            while b"\r\n\r\n" not in data:
                part = sock.recv(4096)
                self.assertTrue(part)
                data += part
            self.assertIn(b"event=" + event, data)
            return data

        with listen() as source, listen() as announce:
            url = f"http://{HOST}:{announce.getsockname()[1]}/announce"
            self.meta.write_bytes(bencode({b"announce": url.encode(), b"info": info}))
            args = ["download", self.meta, self.dest, "--connect",
                    f"{HOST}:{source.getsockname()[1]}", "--announce"]
            with process(*args) as (proc, _):
                with announce.accept()[0] as start, source.accept()[0] as sock:
                    self.assertIn(b"left=2048", expect(start, b"started"))
                    wire = Wire(sock)
                    wire.handshake(digest, SEED_ID, False)
                    wire.send(frame(b"\x05\x80") + frame(b"\x01"))
                    self.assertEqual(wire.receive(), b"\x05\x00")
                    self.assertEqual(wire.receive(), b"\x02")
                    self.assertEqual(wire.receive(), request(0, 0, len(data))[4:])
                    wire.message(b"\x07" + bytes(8) + data)
                    start.sendall(answer)
                for event in (b"completed", b"stopped"):
                    with announce.accept()[0] as ack:
                        self.assertIn(b"left=0", expect(ack, event))
                        ack.sendall(answer)
                self.assertEqual(proc.wait(timeout=4), 0)
                self.assertEqual(len(list((self.dest / "split").iterdir())), len(data))
                self.assertEqual((self.dest / "split" / "2047").read_bytes(), b"x")

    def test_restart_rehashes_staging_and_keeps_final_name_hidden(self):
        with listen() as server:
            args = ["download", self.meta, self.dest, "--connect", f"{HOST}:{server.getsockname()[1]}"]
            with process(*args) as (proc, _), server.accept()[0] as sock:
                wire, _ = seed_peer(sock, self.f)
                serve_piece(wire, self.f, 0)
                self.assertEqual(wire.receive()[1:5], struct.pack("!I", 1))
                self.assertFalse((self.dest / self.f.name).exists())
                proc.kill()
                proc.wait(timeout=3)
            with process(*args) as (proc, _), server.accept()[0] as sock:
                wire, bits = seed_peer(sock, self.f)
                self.assertEqual(bits, b"\x80")
                for i in range(1, len(self.f.pieces)):
                    serve_piece(wire, self.f, i)
                self.assertEqual(proc.wait(timeout=4), 0)
            self.f.verify(self.payload())
            self.assertEqual(list(self.dest.iterdir()), [self.dest / self.f.name])

    def test_choke_late_block_and_new_requests_remain_framed(self):
        with listen() as server:
            args = ["download", self.meta, self.dest, "--connect", f"{HOST}:{server.getsockname()[1]}"]
            with process(*args) as (proc, _), server.accept()[0] as sock:
                wire, _ = seed_peer(sock, self.f)
                pending = [wire.receive() for _ in range(4)]
                self.assertEqual(pending[0], request(0, 0)[4:])
                late = b"\x07" + pending[0][1:9] + self.f.pieces[0][:BLOCK]
                wire.send(frame(b"\x00") + frame(late) + frame(b"\x01"))
                # The abandoned piece is available again after the other three.
                for i in (1, 2, 3, 0):
                    serve_piece(wire, self.f, i)
                self.assertEqual(proc.wait(timeout=4), 0)
            self.f.verify(self.payload())

    def test_corrupt_peer_retried_without_publishing(self):
        with listen() as server:
            address = f"{HOST}:{server.getsockname()[1]}"
            with process("download", self.meta, self.dest, "--connect", address) as (proc, _):
                with server.accept()[0] as sock:
                    wire, _ = seed_peer(sock, self.f)
                    serve_piece(wire, self.f, 0, corrupt=True)
                    self.assertEqual(sock.recv(1), b"")
                self.assertFalse((self.dest / self.f.name).exists())
                with server.accept()[0] as sock:
                    wire, bits = seed_peer(sock, self.f)
                    self.assertEqual(bits, b"\x00")
                    for i in (1, 2, 3, 0):
                        serve_piece(wire, self.f, i)
                self.assertEqual(proc.wait(timeout=4), 0)
            self.f.verify(self.payload())

    def test_v2_choked_cancel_duplicate_and_short_range_rejections(self):
        from v2_vectors import fixture
        content = b"abc"
        meta = fixture([([b"demo"], content)])
        (self.root / "demo").write_bytes(content)
        self.meta.write_bytes(bencode(meta))
        with process("seed", self.meta, self.root) as (_, port), connect(port) as sock:
            w = Wire(sock)
            w.handshake(hashlib.sha256(bencode(meta[b"info"])).digest()[:20], LEECH_ID, True)
            self.assertEqual(w.receive(), b"\x05\x80")
            valid = request(0, 0, 3)
            reject = request(0, 0, 3, 16)[4:]
            w.send(valid)
            self.assertEqual(w.receive(), reject)
            w.send(frame(b"\x02") + valid + request(0, 0, 3, 8))
            self.assertEqual(w.receive(), b"\x01")
            piece = b"\x07" + bytes(8) + content
            self.assertIn(w.receive(), [reject, piece])
            w.send(request(0, 0, 4))
            self.assertEqual(w.receive(), request(0, 0, 4, 16)[4:])
            w.send(valid + valid)
            responses = [w.receive(), w.receive()]
            responses.remove(piece)
            self.assertIn(responses[0], [reject, piece])
            w.send(valid + frame(b"\x03"))
            self.assertIn(w.receive(), [reject, piece])
            w.send(frame(reject))  # unsolicited rejection
            self.assertEqual(sock.recv(1), b"")

    def test_v2_retry_one_rejected_block_and_resume_with_verified_leaves(self):
        from v2_vectors import fixture
        from v2_proof import response, tree
        content = b"a" * (5 * BLOCK) + b"x"
        meta = fixture([([b"demo"], content)])
        digest = hashlib.sha256(bencode(meta[b"info"])).digest()[:20]
        self.meta.write_bytes(bencode(meta))

        def peer(sock, present):
            w = Wire(sock, 4)
            w.handshake(digest, SEED_ID, False)
            w.send(frame(b"\x05\xc0") + frame(b"\x01"))
            self.assertEqual(w.receive(), bytes([5, present]))
            self.assertEqual(w.receive(), b"\x02")
            return w

        with listen() as source:
            args = ["download", self.meta, self.dest, "--connect", f"{HOST}:{source.getsockname()[1]}"]
            with process(*args) as (proc, _), source.accept()[0] as sock:
                w = peer(sock, 0)
                for n in range(4):
                    self.assertEqual(w.receive(), request(0, n * BLOCK)[4:])
                w.send(request(0, BLOCK, BLOCK, 16))
                for n in (0, 2, 3):
                    w.message(b"\x07" + struct.pack("!II", 0, n * BLOCK) + b"a" * BLOCK)
                self.assertEqual(w.receive(), request(0, BLOCK)[4:])
                w.message(b"\x07" + struct.pack("!II", 0, BLOCK) + b"a" * BLOCK)
                self.assertEqual(w.receive(), request(1, 0)[4:])
                proc.kill()
                proc.wait(timeout=3)
            with process(*args) as (proc, _), source.accept()[0] as sock:
                w = peer(sock, 0x80)
                self.assertEqual(w.receive(), request(1, 0)[4:])
                self.assertEqual(w.receive(), request(1, BLOCK, 1)[4:])
                proof = response(tree(content), 0, 0, 2, 2)
                w.message(b"\x15" + proof[1:49])
                self.assertEqual(w.receive(), proof)
                missing = response(tree(content), 0, 4, 2, 2)
                w.message(b"\x15" + missing[1:49])
                self.assertEqual(w.receive(), b"\x17" + missing[1:49])
                w.message(b"\x07" + struct.pack("!II", 1, 0) + b"a" * BLOCK)
                w.message(b"\x07" + struct.pack("!II", 1, BLOCK) + b"x")
                self.assertEqual(proc.wait(timeout=4), 0)
                self.assertEqual((self.dest / "demo").read_bytes(), content)

    def test_v2_two_tiny_files_use_payload_byte_counts_across_alignment_gaps(self):
        from v2_vectors import fixture
        meta = fixture([([b"a"], b"a"), ([b"b"], b"b")], width=64 * 1024 * 1024)
        digest = hashlib.sha256(bencode(meta[b"info"])).digest()[:20]
        with listen() as source, tracker(source.getsockname()[1]) as (url, records):
            meta[b"announce"] = url.encode()
            self.meta.write_bytes(bencode(meta))
            with process("download", self.meta, self.dest, "--announce") as (proc, _):
                with source.accept()[0] as sock:
                    w = Wire(sock)
                    w.handshake(digest, SEED_ID, False)
                    w.send(frame(b"\x05\xc0") + frame(b"\x01"))
                    self.assertEqual(w.receive(), b"\x05\x00")
                    self.assertEqual(w.receive(), b"\x02")
                    for i, data in enumerate((b"a", b"b")):
                        self.assertEqual(w.receive(), request(i, 0, 1)[4:])
                        w.message(b"\x07" + struct.pack("!II", i, 0) + data)
                self.assertEqual(proc.wait(timeout=4), 0)
                self.assertIn(b"downloaded 2 bytes; verified 2 bytes", proc.stdout.read())
            self.assertEqual([(x[b"left"], x[b"downloaded"]) for x in records],
                             [(b"2", b"0"), (b"0", b"2"), (b"0", b"2")])
            for name in ("a", "b"):
                self.assertEqual((self.dest / "demo" / name).read_bytes(), name.encode())

    def test_v2_hash_requests_while_choked_and_hybrid_inbound_selection(self):
        from v2_proof import response, tree
        from v2_vectors import fixture
        content = b"".join(bytes([n]) * BLOCK for n in range(17)) + b"!"
        layers = tree(content)
        (self.root / "demo").write_bytes(content)
        for hybrid in (False, True):
            meta = fixture([([b"demo"], content)])
            if hybrid:
                meta[b"info"].update({
                    b"length": len(content),
                    b"pieces": b"".join(hashlib.sha1(content[i:i + BLOCK * 4]).digest()
                                        for i in range(0, len(content), BLOCK * 4)),
                })
            self.meta.write_bytes(bencode(meta))
            with process("seed", self.meta, self.root) as (proc, port), connect(port) as sock:
                wire = Wire(sock)
                wire.handshake(hashlib.sha256(bencode(meta[b"info"])).digest()[:20], LEECH_ID, True)
                self.assertEqual(wire.receive(), b"\x05\xf8")
                wanted = [response(layers, *args) for args in
                          [(2, 0, 4, 2), (0, 8, 8, 4), (0, 16, 2, 4), (0, 14, 2, 4)]]
                for answer in wanted:
                    wire.message(b"\x15" + answer[1:49])
                for answer in wanted:
                    self.assertEqual(wire.receive(), answer)
                invalid = bytes(32) + struct.pack("!IIII", 0, 0, 2, 4)
                wire.message(b"\x15" + invalid)
                self.assertEqual(wire.receive(), b"\x17" + invalid)
                wire.message(b"\x02")
                self.assertEqual(wire.receive(), b"\x01")
                wire.send(request(4, BLOCK, 1))
                self.assertEqual(wire.receive(), b"\x07" + struct.pack("!II", 4, BLOCK) + b"!")
                self.assertIsNone(proc.poll())

    def test_hybrid_upgrade_is_offered_and_verified(self):
        from v2_proof import response, tree
        from v2_vectors import fixture
        content = b"abc" * (3 * BLOCK)
        meta = fixture([([b"demo"], content)], hybrid=True)
        del meta[b"info"][b"files"]
        meta[b"info"][b"length"] = len(content)
        info = bencode(meta[b"info"])
        v1 = hashlib.sha1(info).digest()
        v2 = hashlib.sha256(info).digest()[:20]
        (self.root / "demo").write_bytes(content)
        self.meta.write_bytes(bencode(meta))
        with process("seed", self.meta, self.root) as (_, port):
            for flag, expected in ((0, v1), (16, v2)):
                with connect(port) as sock:
                    w = Wire(sock)
                    w.send(PROTOCOL + bytes(7) + bytes([flag]) + v1 + LEECH_ID)
                    self.assertEqual(w.read(68)[28:48], expected)
                    self.assertEqual(w.receive(), b"\x05\xe0")
                    if flag:
                        answer = response(tree(content), 2, 0, 4, 1)
                        w.message(b"\x15" + answer[1:49])
                        self.assertEqual(w.receive(), answer)
        for key in (v1, v2, bytes(20)):
            with listen() as listener, process("seed", self.meta, self.root, "--connect",
                                               f"{HOST}:{listener.getsockname()[1]}"), listener.accept()[0] as sock:
                w = Wire(sock)
                hello = w.read(68)
                self.assertEqual(hello[28:48], v1)
                self.assertTrue(hello[27] & 16)
                w.send(PROTOCOL + bytes(8) + key + LEECH_ID)
                if key == bytes(20):
                    sock.settimeout(3)
                    self.assertEqual(sock.recv(1), b"")
                    continue
                self.assertEqual(w.receive(), b"\x05\xe0")
                if key == v2:
                    answer = response(tree(content), 2, 0, 4, 1)
                    w.message(b"\x15" + answer[1:49])
                    self.assertEqual(w.receive(), answer)

    def test_upgraded_hybrid_can_request_an_authenticated_padded_block(self):
        from v2_vectors import fixture
        files = [([b"a"], b"a" * (BLOCK + 13)), ([b"b"], b"b")]
        (self.root / "demo").mkdir()
        for parts, content in files:
            (self.root / "demo" / parts[0].decode()).write_bytes(content)
        for hybrid in (True, False):
            meta = fixture(files, hybrid=hybrid)
            info = bencode(meta[b"info"])
            v2 = hashlib.sha256(info).digest()[:20]
            key = hashlib.sha1(info).digest() if hybrid else v2
            self.meta.write_bytes(bencode(meta))
            with process("seed", self.meta, self.root) as (_, port), connect(port) as sock:
                w = Wire(sock)
                w.send(PROTOCOL + bytes(7) + bytes([16]) + key + LEECH_ID)
                self.assertEqual(w.read(68)[28:48], v2)
                self.assertEqual(w.receive(), b"\x05\xc0")
                w.message(b"\x02")
                self.assertEqual(w.receive(), b"\x01")
                w.send(request(0, BLOCK, BLOCK))
                if hybrid:
                    self.assertEqual(w.receive(), b"\x07" + struct.pack("!II", 0, BLOCK) +
                                     b"a" * 13 + bytes(BLOCK - 13))
                else:
                    self.assertEqual(w.receive(), request(0, BLOCK, BLOCK, 16)[4:])
                w.send(request(1, 0, 2))
                self.assertEqual(w.receive(), request(1, 0, 2, 16)[4:])

    def test_v2_large_unaligned_leaf_proof_and_reject(self):
        from v2_proof import response, tree
        from v2_vectors import fixture
        content = b"a" * (130 * BLOCK + 7)
        meta = fixture([([b"demo"], content)], width=256 * BLOCK)
        (self.root / "demo").write_bytes(content)
        self.meta.write_bytes(bencode(meta))
        with process("seed", self.meta, self.root) as (_, port), connect(port) as sock:
            wire = Wire(sock)
            wire.handshake(hashlib.sha256(bencode(meta[b"info"])).digest()[:20], LEECH_ID, True)
            self.assertEqual(wire.receive(), b"\x05\x80")
            answer = response(tree(content), 0, 128, 2, 7)
            wire.message(b"\x15" + answer[1:49])
            self.assertEqual(wire.receive(), answer)
            bad = answer[1:33] + struct.pack("!IIII", 0, 1, 2, 7)
            wire.message(b"\x15" + bad)
            self.assertEqual(wire.receive(), b"\x17" + bad)

    def test_ipv6_direct_seed(self):
        with subprocess.Popen([BINARY, "seed", self.meta, self.root, "--listen", "[::1]:0"],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                line = proc.stdout.readline()
                self.assertTrue(line.startswith(b"listening [::1]:"), line)
                with socket.create_connection(("::1", int(line.rsplit(b":", 1)[1])), 3) as sock:
                    Leecher(self.f).download(sock)
            finally:
                proc.terminate()
                proc.wait(timeout=3)


if __name__ == "__main__":
    unittest.main()
