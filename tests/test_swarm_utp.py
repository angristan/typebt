"""Loopback µTP uploads during download: test_swarm_utp.py DAEMON CLI INDEX."""

import hashlib
import sys
import time
import unittest
from pathlib import Path
from struct import pack

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_daemon as control
import test_swarm
from lab import BLOCK, HOST, LEECH_ID, SEED_ID, Wire, bencode, check
from test_utp import DATA, STATE, SYN, endpoint, offline, packet
from v2_proof import response, tree


class Peer(Wire):
    """In-order loopback only. Keep BitTorrent framing independent of datagrams."""

    def __init__(self, sock, port):
        super().__init__(sock, 8)
        sock.connect((HOST, port))
        self.pending = bytearray()
        self.window = 65536
        self.seq, self.ack = 1, 0
        self.emit(SYN)
        kind, cid, first, ack, _ = packet(sock.recv(65535))
        check((kind, cid, ack) == (STATE, 60, 1), "missing SYN acknowledgement")
        self.ack = (first - 1) & 65535

    def emit(self, kind, body=b""):
        self.arm()
        stamp = (time.monotonic_ns() // 1000) & 0xffffffff
        self.sock.send(pack("!BBHIIIHH", kind * 16 + 1, 0, 60 if kind == SYN else 61,
                            stamp, 0, self.window, self.seq, self.ack) + body)
        if kind != STATE:
            self.seq += 1

    def send(self, data):
        for offset in range(0, len(data), 1200):
            self.emit(DATA, data[offset:offset + 1200])
        # Four 16 KiB replies plus their frame headers exceed the 64 KiB
        # receive window by 52 bytes. This in-order peer has no retransmit
        # queue, so wait for each block's cumulative ACK before the next.
        if len(data) > 1200:
            while self.receive_packet() != self.seq - 1:
                pass

    def receive_packet(self):
        self.arm()
        kind, cid, seq, ack, body = packet(self.sock.recv(65535))
        check(cid == 60 and kind in (DATA, STATE), "unexpected µTP packet")
        if kind == DATA:
            if seq == (self.ack + 1) & 65535:
                self.pending.extend(body)
                self.ack = seq
            self.emit(STATE)
        return ack

    def read(self, length):
        while len(self.pending) < length:
            self.receive_packet()
        data = bytes(self.pending[:length])
        del self.pending[:length]
        return data


class SwarmUTP(control.DaemonHarness):
    expect = test_swarm.Swarm.expect
    feed = test_swarm.Swarm.feed
    block = test_swarm.Swarm.block

    def test_waiting_tcp_proof_gets_a_turn_between_utp_proofs(self):
        # A download occupies 64 MiB. The two verified pages cannot coexist
        # in the remaining space. Keep the µTP peer (serviced before TCP)
        # busy with four proofs that each take hundreds of engine turns.
        width = 64 << 20
        data = bytes(width) + b"x" * (2 * BLOCK)
        rows = tree(data)
        root = rows[-1][0]
        info = {b"file tree": {b"image": {b"": {b"length": len(data), b"pieces root": root}}},
                b"meta version": 2, b"name": b"image", b"piece length": width}
        self.meta.write_bytes(bencode({b"info": info, b"piece layers": {root: b"".join(rows[-2])}}))
        (self.data / "image").write_bytes(data)
        digest = hashlib.sha256(bencode(info)).digest()
        self.identity, self.hash, self.serial = digest[:20], digest.hex(), 0
        large = response(rows, 0, 0, 2, 12)
        small = response(rows, 0, width // BLOCK, 2, 12)
        with self.server("--metrics", "--utp"), endpoint() as sock:
            self.add()
            self.transfer("seeding")
            with test_swarm.Swarm.full_reservation(self), test_swarm.Swarm.remote(self, present=0xc0) as tcp:
                self.expect(tcp, b"\x01")
                udp = Peer(sock, self.peer)
                udp.handshake(self.identity, LEECH_ID, True)
                self.expect(udp, b"\x05\xc0")
                udp.send(4 * (pack("!IB", 49, 21) + large[1:49]))
                while udp.receive_packet() != udp.seq - 1:
                    pass
                tcp.message(b"\x15" + small[1:49])
                self.expect(tcp, small)
                for _ in range(4):
                    self.expect(udp, large)
                # The small proof displaced the large page exactly once.
                row = self.transfer()
                self.assertEqual((row["cache_misses"], row["seed_read_bytes"]), (3, len(data) + width))

    def test_upload_queue_recovers_after_a_zero_receive_window(self):
        with self.server("--utp", "--metrics") as proc, endpoint() as sock:
            self.add()
            self.transfer("seeding")
            reader = Peer(sock, self.peer)
            reader.handshake(self.f.info_hash, LEECH_ID, True)
            self.expect(reader, b"\x05\xf0")
            reader.message(b"\x02")
            self.expect(reader, b"\x01")
            # The fourth 16 KiB block will straddle the transport buffer:
            # each wire prefix consumes another 13 bytes there.
            blocks = list(self.f.requests())[:6]
            reader.window = 0
            reader.send(b"".join(pack("!IBIII", 13, 6, *key) for key in blocks))
            control.until(lambda: self.transfer().get("io", {}).get("buffered_bytes", 0) > 0)
            row = self.transfer()
            io = row["io"]
            suffix = 4 * 13
            waiting = 2 * BLOCK + suffix
            self.assertEqual((row["pending"], io["buffered_bytes"], io["pending_bytes"]), (3, suffix, waiting))
            self.assertEqual(row["peer_list"][0]["pending_bytes"], waiting)
            self.assertEqual(row["uploaded"] + waiting, 6 * BLOCK)
            self.assert_no_payload_handles(proc)
            stats = self.request("/metrics")
            self.assertIn(b"typebt_utp_buffered_bytes 65536\n", stats)
            self.assertIn(f"typebt_upload_pending_bytes {waiting}\n".encode(), stats)
            self.assertIn(f"typebt_upload_buffered_bytes {suffix}\n".encode(), stats)
            self.assertIn("local transport", row["reason"])
            self.assertEqual(row["upload_state"], "transport")
            self.assertIn(b'typebt_upload_transfers{state="transport"} 1\n', self.request("/metrics"))
            # A positive speed sample must not mask a blocked send.
            control.until(lambda: self.transfer()["up_rate"] > 0)
            self.assertEqual(self.transfer()["upload_state"], "transport")
            self.assertIn(b'typebt_upload_transfers{state="transport"} 1\n', self.request("/metrics"))
            status = self.cli("status", "--viewer")
            self.assertIn(f"Upload queue: {waiting} B".encode(), status)
            self.assertIn(f"{suffix} B buffered".encode(), status)
            reader.window = 65536
            reader.emit(STATE)
            for index, begin, length in blocks:
                body = self.f.pieces[index][begin:begin + length]
                self.assertEqual(reader.receive(), pack("!BII", 7, index, begin) + body)
            row = self.transfer()
            self.assertEqual((row["pending"], row["io"]["buffered_bytes"], row["io"]["pending_bytes"]), (0, 0, 0))
            self.assertEqual(row["uploaded"], 6 * BLOCK)
            self.assert_no_payload_handles(proc)

    def partial(self, a, b):
        test_swarm.Swarm.start(self, "v1")
        reader, source = Peer(a, self.peer), Peer(b, self.peer)
        for peer, identity, bits in [(reader, LEECH_ID, 0), (source, SEED_ID, 0x40)]:
            peer.handshake(self.f.info_hash, identity, True)
            peer.message(bytes([5, bits]))
            self.expect(peer, b"\x05\x00")
        reader.message(b"\x02")
        control.until(lambda: self.transfer()["interested"] == 1)
        source.message(b"\x01")
        list(self.feed(source, 1))
        self.expect(reader, pack("!BI", 4, 1), b"\x01")
        return reader, source

    def test_download_requests_behind_an_upload_are_still_local(self):
        with self.server("--utp", "--metrics"), endpoint() as a, endpoint() as b:
            reader, _ = self.partial(a, b)
            reader.window = 0
            blocks = [key for key in self.f.requests() if key[0] == 1]
            reader.send(b"".join(pack("!IBIII", 13, 6, *key) for key in blocks))
            control.until(lambda: self.transfer()["io"]["buffered_bytes"] > 0)
            reader.message(pack("!BI", 4, 0))
            reader.message(b"\x01")
            control.until(lambda: self.transfer()["outstanding"] == 4)
            row = self.transfer()
            self.assertEqual((row["download_queued"], row["upload_state"]), (4, "transport"))
            self.assertIn("4 download requests are queued locally.", row["reason"])
            self.assertNotIn("Waiting for 4 requested blocks", row["reason"])
            self.assertIn(b"typebt_download_queued 4\n", self.request("/metrics"))
            reader.window = 65536
            reader.emit(STATE)
            for index, begin, length in blocks:
                body = self.f.pieces[index][begin:begin + length]
                self.assertEqual(reader.receive(), pack("!BII", 7, index, begin) + body)
            list(self.feed(reader, 0))
            control.until(lambda: self.transfer()["verified_pieces"] == 2)
            self.assertNotIn("download_queued", self.transfer())
            self.assertIn(b"typebt_download_queued 0\n", self.request("/metrics"))

    def test_upload_while_next_piece_is_in_flight(self):
        with self.server("--utp", "--metrics"), endpoint() as a, endpoint() as b:
            reader, source = self.partial(a, b)
            source.message(pack("!BI", 4, 0))
            blocks = self.feed(source, 0)
            next(blocks)
            control.until(lambda: self.transfer()["downloaded"] >= self.f.size + BLOCK)
            self.block(reader, 1, 2 * BLOCK)
            test_swarm.Swarm.totals(self, BLOCK, self.f.size + BLOCK)
            peers = self.transfer()["peer_list"]
            self.assertEqual(sorted((p["transport"], p["uploaded"]) for p in peers),
                             [("utp", 0), ("utp", BLOCK)])
            list(blocks)
            self.expect(reader, pack("!BI", 4, 0))
            self.block(reader, 0, 0)
            self.action("pause")
            row = self.transfer("paused")
            self.assertEqual((row["verified_pieces"], row["uploaded"]), (2, 2 * BLOCK))
            self.assertIn(f"typebt_uploaded_bytes_total {2 * BLOCK}\n".encode(), self.request("/metrics"))


if __name__ == "__main__":
    offline()
    unittest.main()
