"""Loopback µTP uploads during download: test_swarm_utp.py DAEMON CLI INDEX."""

import sys
import time
import unittest
from pathlib import Path
from struct import pack

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_daemon as control
import test_swarm
from lab import BLOCK, HOST, LEECH_ID, SEED_ID, Wire, check
from test_utp import DATA, STATE, SYN, endpoint, offline, packet


class Peer(Wire):
    """In-order loopback only. Keep BitTorrent framing independent of datagrams."""

    def __init__(self, sock, port):
        super().__init__(sock, 8)
        sock.connect((HOST, port))
        self.pending = bytearray()
        self.seq, self.ack = 1, 0
        self.emit(SYN)
        kind, cid, first, ack, _ = packet(sock.recv(65535))
        check((kind, cid, ack) == (STATE, 60, 1), "missing SYN acknowledgement")
        self.ack = (first - 1) & 65535

    def emit(self, kind, body=b""):
        self.arm()
        stamp = (time.monotonic_ns() // 1000) & 0xffffffff
        self.sock.send(pack("!BBHIIIHH", kind * 16 + 1, 0, 60 if kind == SYN else 61,
                            stamp, 0, 65536, self.seq, self.ack) + body)
        if kind != STATE:
            self.seq += 1

    def send(self, data):
        for offset in range(0, len(data), 1200):
            self.emit(DATA, data[offset:offset + 1200])

    def read(self, length):
        while len(self.pending) < length:
            self.arm()
            kind, cid, seq, _, body = packet(self.sock.recv(65535))
            check(cid == 60 and kind in (DATA, STATE), "unexpected µTP packet")
            if kind == DATA:
                if seq == (self.ack + 1) & 65535:
                    self.pending.extend(body)
                    self.ack = seq
                self.emit(STATE)
        data = bytes(self.pending[:length])
        del self.pending[:length]
        return data


class SwarmUTP(control.DaemonHarness):
    expect = test_swarm.Swarm.expect
    feed = test_swarm.Swarm.feed
    block = test_swarm.Swarm.block

    def test_upload_while_next_piece_is_in_flight(self):
        with self.server("--utp", "--metrics"), endpoint() as a, endpoint() as b:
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
