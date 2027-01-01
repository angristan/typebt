"""Private v1 selection announces over isolated loopback: DAEMON CLI INDEX."""

import socket
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from struct import pack

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_daemon as control
import test_priority as priority
import test_trackers as trackers
from lab import HOST, LEECH_ID, PROTOCOL, SEED_ID, Seeder, Wire, check, connect, listen, parse_query


class SelectionTracker(control.DaemonHarness):
    change = priority.FileHarness.change
    piece = priority.FileHarness.piece
    metadata = trackers.TierTests.metadata

    def start(self, tracker, skipped):
        self.metadata([[trackers.url(tracker, "announce")]], private=True)
        self.f.info_hash = bytes.fromhex(self.hash)
        dest = self.data / "incoming"
        dest.mkdir()
        self.request(priority.PAUSED, "POST", dict(metadata=str(self.meta), root=str(dest),
                                                   mode="download", announce=True))
        self.transfer("paused")
        for index in skipped:
            self.change(index, "skip")
        self.action("resume")

    @contextmanager
    def announce(self, tracker, event, left):
        # Regular announces observe the daemon's real 15-second interval floor.
        tracker.settimeout(20 if event is None else 5)
        with tracker.accept()[0] as sock:
            sock.settimeout(3)
            with sock.makefile("rb") as stream:
                method, target, _ = stream.readline(16384).split()
                self.assertEqual(method, b"GET")
                for _ in range(64):
                    line = stream.readline(16384)
                    self.assertTrue(line.endswith(b"\r\n"))
                    if line == b"\r\n":
                        break
                else:
                    self.fail("too many tracker headers")
                fields = parse_query(target.decode("ascii").split("?", 1)[1])
                self.assertEqual(fields[b"info_hash"], self.f.info_hash)
                self.assertEqual(fields.get(b"event"), event)
                self.assertEqual(fields[b"left"], str(left).encode())
                yield sock

    def stop(self, tracker, left):
        self.action("pause")
        with self.announce(tracker, b"stopped", left) as sock:
            trackers.reply(sock)

    def test_partial_selection_needs_fresh_private_authorization(self):
        # B occupies pieces 1 and 2, including the end of skipped A.
        verified = len(self.f.pieces[1]) + len(self.f.pieces[2])
        left = len(self.f.pieces[0]) + len(self.f.pieces[3])
        with listen() as tracker, listen() as seed:
            with self.server(killed=True):
                self.start(tracker, [0, 2])
                with self.announce(tracker, b"started", len(self.f.data)) as sock:
                    contact = socket.inet_aton(HOST) + pack("!H", seed.getsockname()[1])
                    trackers.reply(sock, peers=contact)
                with seed.accept()[0] as peer:
                    wire = Wire(peer)
                    wire.handshake(self.f.info_hash, SEED_ID, False)
                    wire.message(b"\x05" + self.f.bitfield)
                    self.assertEqual(wire.receive(), b"\x05\x00")
                    self.assertEqual(wire.receive(), b"\x02")
                    wire.message(b"\x01")
                    self.piece(wire, 1)
                    self.piece(wire, 2)
                row = self.transfer("sharing")
                self.assertEqual((row["verified_pieces"], row["verified_bytes"]), (2, verified))
                with self.announce(tracker, None, left) as sock:
                    trackers.reply(sock, interval=3600)
                control.until(lambda: self.transfer()["tracker_success"] == 2)

            with self.server():
                with self.announce(tracker, b"started", left) as sock:
                    with connect(self.peer) as peer:
                        peer.settimeout(2)
                        peer.sendall(PROTOCOL + bytes(8) + self.f.info_hash + LEECH_ID)
                        self.assertEqual(peer.recv(1), b"")
                    trackers.reply(sock, interval=3600)
                control.until(lambda: self.transfer("sharing")["tracker_success"] == 1)
                with connect(self.peer) as peer:
                    wire = Wire(peer)
                    wire.handshake(self.f.info_hash, LEECH_ID, True)
                    self.assertEqual(wire.receive(), b"\x05\x60")
                    wire.message(b"\x02")
                    self.assertEqual(wire.receive(), b"\x01")
                    # The verified prefix of piece 1 belongs to skipped A.
                    key = pack("!II", 1, 0)
                    wire.message(b"\x06" + key + pack("!I", 32))
                    self.assertEqual(wire.receive(), b"\x07" + key + self.f.pieces[1][:32])
                self.stop(tracker, left)

    def test_skipped_file_inside_selected_piece_completes_once(self):
        # Move the A/B boundary without changing the payload or piece hashes.
        a, b, _ = self.f.info[b"files"]
        b[b"length"] += a[b"length"] - 1
        a[b"length"] = 1
        with listen() as tracker, self.server():
            self.start(tracker, [0])
            with self.announce(tracker, b"started", len(self.f.data)) as sock:
                trackers.reply(sock)
            control.until(lambda: self.transfer()["tracker_success"] == 1)
            with connect(self.peer) as peer:
                Seeder(self.f).serve(peer, initiator=True)
            row = self.transfer("sharing")
            self.assertEqual((row["verified_pieces"], row["verified_bytes"]),
                             (len(self.f.pieces), len(self.f.data)))
            with self.announce(tracker, b"completed", 0) as sock:
                trackers.reply(sock)
            with self.announce(tracker, None, 0) as sock:
                trackers.reply(sock, interval=3600)
            control.until(lambda: self.transfer()["tracker_success"] == 3)
            self.stop(tracker, 0)


if __name__ == "__main__":
    check(Path.cwd() == Path("/workspace") and socket.if_nameindex() == [(1, "lo")],
          "requires offline Dogrun with private loopback")
    unittest.main()
