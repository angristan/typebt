"""HTTP tracker framing over private Dogrun loopback, with the real daemon."""
import socket
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_trackers as trackers
from lab import LEECH_ID, Wire, bencode, check, connect, listen

HINTS = b"HTTP/1.1 103 Early Hints\r\nLink: </ignored>; rel=preload\r\n\r\n"
HEAD = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: ChUnKeD\r\n\r\n"
BODY = bencode({b"interval": 3600, b"peers": b""})


def chunk(body):
    return b"%X\r\n" % len(body) + body + b"\r\n"


class TrackerHTTP(trackers.control.DaemonHarness):
    metadata = trackers.TierTests.metadata

    def start_private(self, listener, *paths):
        self.metadata([[trackers.url(listener, path)] for path in paths], private=True)
        self.add(announce=True)

    def test_fragmented_trailers_complete_before_eof(self):
        with listen() as listener, self.server():
            self.start_private(listener, "announce")
            with trackers.exchange(listener, self.hash) as (sock, _):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                for fragment in (HINTS[:-2], b"\r", b"\nHTTP/1.1 102 Processing\r\n\r\n" + HEAD[:-1],
                                 b"\nA;tag=\"a", b";b\"\r", b"\n" + BODY[:10],
                                 b"\r", b"\n" + chunk(BODY[10:]), b"0\r\nX-Note: ok\r\n\r"):
                    sock.sendall(fragment)
                    row = self.transfer()
                    self.assertIn("private tracker", row["reason"])
                    self.assertEqual((row["tracker_success"], row["tracker_failure"]), (0, 0))
                sock.sendall(b"\n")
                self.assertEqual(sock.recv(1), b"")
            trackers.control.until(lambda: self.transfer()["tracker_success"] == 1)
            self.action("pause")
            with trackers.exchange(listener, self.hash, b"stopped") as (sock, _):
                sock.sendall(b"HTTP/1.0 200 OK\r\n\r\n" + BODY)
            trackers.control.until(lambda: self.transfer()["tracker_success"] == 2)

    def test_invalid_framing_keeps_private_transfer_closed_until_valid_tier(self):
        complete = chunk(BODY) + b"0\r\n\r\n"
        bad = {
            "switch": b"HTTP/1.1 101 Switching Protocols\r\n\r\n" + HEAD + complete,
            "framed": b"HTTP/1.1 103 Early Hints\r\nContent-Length: 0\r\n\r\n" + HEAD + complete,
            "interim-only": HINTS,
            "many": b"HTTP/1.1 103 \r\n\r\n" * 964 + HEAD + complete,
            "ambiguous": HEAD[:-2] + b"Content-Length: 1\r\n\r\n" + complete,
            "coding": HEAD.replace(b"ChUnKeD", b"gzip, chunked") + complete,
            "truncated": HEAD + complete[:-1],
            "delimiter": HEAD + chunk(BODY)[:-2] + b"!!0\r\n\r\n",
            "trailer": HEAD + chunk(BODY) + b"0\r\nContent-Length: 0\r\n\r\n",
            "overflow": HEAD + b"10000000000000000\r\n\r\n",
            "body": HEAD + chunk(b"x" * 262144) + b"1\r\nx\r\n0\r\n\r\n",
            "overhead": HEAD + chunk(BODY) + b"0\r\n" + (b"X: " + b"a" * 1019 + b"\r\n") * 16 + b"\r\n",
            "long": HEAD + chunk(BODY) + b"0" * 1025 + b"\r\n\r\n",
        }
        with listen() as listener, self.server():
            self.start_private(listener, *bad, "backup")
            for i, (name, response) in enumerate(bad.items()):
                with self.subTest(name=name), trackers.exchange(listener, self.hash) as (sock, path):
                    self.assertEqual(path, b"/" + name.encode())
                    row = self.transfer()
                    self.assertEqual((row["tracker_success"], row["tracker_failure"]), (0, i))
                    self.assertIn("private tracker", row["reason"])
                    sock.sendall(response)
            with trackers.exchange(listener, self.hash) as (sock, path):
                self.assertEqual(path, b"/backup")
                sock.sendall(HEAD + complete)
            trackers.control.until(lambda: self.transfer()["tracker_success"] == 1)
            self.assertEqual(self.transfer()["tracker_failure"], len(bad))
            self.action("pause")
            with trackers.exchange(listener, self.hash, b"stopped") as (sock, path):
                self.assertEqual(path, b"/backup")
                trackers.reply(sock)

    def test_oversized_declaration_fails_without_waiting_for_payload(self):
        with listen() as listener, self.server():
            self.start_private(listener, "oversize", "backup")
            with trackers.exchange(listener, self.hash) as (sock, _):
                sock.sendall(HEAD + chunk(BODY) + b"40000\r\n")
                sock.settimeout(1)
                self.assertEqual(sock.recv(1), b"")
            with trackers.exchange(listener, self.hash) as (sock, path):
                self.assertEqual(path, b"/backup")
                trackers.reply(sock)
            trackers.control.until(lambda: self.transfer()["tracker_success"] == 1)
            self.assertEqual(self.transfer()["tracker_failure"], 1)
            self.action("pause")
            with trackers.exchange(listener, self.hash, b"stopped") as (sock, _):
                trackers.reply(sock)

    def test_early_hints_then_forbidden_revokes_single_private_tracker_peers(self):
        with listen() as listener, self.server():
            self.start_private(listener, "announce")
            with trackers.exchange(listener, self.hash) as (sock, _):
                trackers.reply(sock, interval=1)
            trackers.control.until(lambda: self.transfer()["tracker_success"] == 1)
            digest = bytes.fromhex(self.hash)
            with connect(self.peer) as live:
                wire = Wire(live)
                wire.handshake(digest, LEECH_ID, True)
                self.assertEqual(wire.receive(), b"\x05" + self.f.bitfield)
                wire.message(b"\x02")
                self.assertEqual(wire.receive(), b"\x01")
                # Exercise the real 15-second minimum reannounce interval.
                with trackers.exchange(listener, self.hash, None, timeout=20) as (sock, _):
                    sock.sendall(HINTS + b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                self.assertEqual(live.recv(1), b"")
            row = self.transfer()
            self.assertEqual((row["tracker_success"], row["tracker_failure"]), (1, 1))
            self.assertIn("rejected", row["tracker_status"])
            self.assertIn("private tracker", row["reason"])
            with connect(self.peer) as later:
                later.sendall(b"\x13BitTorrent protocol" + bytes(8) + digest + LEECH_ID)
                self.assertEqual(later.recv(1), b"")

    def assert_refused(self, response):
        with listen() as listener, self.server():
            self.start_private(listener, "announce")
            with trackers.exchange(listener, self.hash) as (sock, _):
                sock.sendall(response)
            trackers.control.until(lambda: self.transfer()["tracker_failure"] == 1)
            row = self.transfer()
            self.assertIn("rejected", row["tracker_status"])
            self.assertIn("private tracker", row["reason"])
            self.assertEqual(row["tracker_success"], 0)

    def test_chunked_failure_reason_is_a_refusal(self):
        self.assert_refused(HEAD + chunk(bencode({b"failure reason": b"do-not-log"})) + b"0\r\n\r\n")

    def test_http_refusal_precedes_framing(self):
        self.assert_refused(b"HTTP/1.1 401 Unauthorized\r\nTransfer-Encoding: gzip\r\n\r\n")


if __name__ == "__main__":
    check(Path.cwd() == Path("/workspace") and socket.if_nameindex() == [(1, "lo")],
          "requires offline Dogrun with private loopback")
    unittest.main()
