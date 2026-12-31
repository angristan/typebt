"""Synthetic wire regressions for the BEP 52 observer, including reconnects."""
import hashlib
import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lab import PROTOCOL
from reference_magnet_v2 import BLOCK, Session, Torrent, Trace


def frame(body):
    return struct.pack("!I", len(body)) + body


def header(kind, key):
    return struct.pack("!B32sIIII", kind, *key)


def digest(data):
    return hashlib.sha256(data).digest()


class ObserverTests(unittest.TestCase):
    def setUp(self):
        self.torrent = Torrent(hybrid=True, single=True)
        self.trace = Trace(self.torrent)
        self.root, self.layer = next(iter(self.torrent.meta[b"piece layers"].items()))
        self.key = (self.root, 2, 0, 4, 1)
        # Three real pieces, then one virtual piece built from four zero leaves.
        empty_pair = digest(bytes(64))
        self.body = self.layer + digest(empty_pair * 2)
        self.request = frame(header(21, self.key))
        self.reply = frame(header(22, self.key) + self.body)
        self.reject = frame(header(23, self.key))

    def connect(self, upgrade=True):
        session = Session(self.trace)
        v1 = self.torrent.info_hash
        v2 = digest(self.trace.info)[:20]
        flags = bytes(7) + bytes([16 if upgrade else 0])
        session.feed(False, PROTOCOL + flags + v1 + bytes(20))
        session.feed(True, PROTOCOL + bytes(8) + (v2 if upgrade else v1) + bytes(20))
        return session

    def test_fragmented_pipeline_and_out_of_order_reject(self):
        session = self.connect()
        other = (self.root, 2, 2, 2, 1)
        session.feed(False, self.request + frame(header(21, other)))
        for byte in frame(header(23, other)) + self.reply:
            session.feed(True, bytes([byte]))
        session.close()
        self.assertEqual((self.trace.requests, self.trace.proofs, self.trace.rejects), (2, 1, 1))
        self.assertEqual(self.trace.abandoned, 0)

    def test_all_reply_fields_must_match(self):
        changes = [bytes(32), 1, 2, 2, 0]
        for kind in (22, 23):
            for i, change in enumerate(changes):
                with self.subTest(kind=kind, field=i):
                    session = self.connect()
                    session.feed(False, self.request)
                    wrong = list(self.key)
                    wrong[i] = change
                    body = self.body if kind == 22 else b""
                    with self.assertRaisesRegex(ValueError, "unmatched"):
                        session.feed(True, frame(header(kind, wrong) + body))

    def test_bad_request_geometry(self):
        for args in [(32, 0, 2, 0), (2, 0, 2, 2), (2, 0, 0, 1),
                     (2, 0, 3, 1), (2, 1, 2, 1), (2, 4, 2, 1)]:
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, "invalid"):
                self.connect().feed(False, frame(header(21, (self.root, *args))))
        with self.assertRaisesRegex(ValueError, "unknown file root"):
            self.connect().feed(False, frame(header(21, (bytes(32), *self.key[1:]))))

    def test_bad_lengths_and_hashes(self):
        for body in [header(21, self.key) + b"x", header(23, self.key) + b"x",
                     header(22, self.key)[:-1], header(22, self.key) + self.body[:-1],
                     header(22, self.key) + self.body + bytes(32),
                     header(22, self.key) + self.layer + bytes(32)]:
            with self.subTest(kind=body[0], size=len(body)):
                session = self.connect()
                session.feed(False, self.request)
                with self.assertRaises(ValueError):
                    session.feed(body[0] != 21, frame(body))
        self.assertEqual(self.trace.proofs, 0)

    def test_leaf_pair_with_two_proof_siblings(self):
        key = (self.root, 0, 2, 2, 2)
        payload = self.torrent.data
        leaves = [digest(payload[i:i + BLOCK]) for i in range(0, 4 * BLOCK, BLOCK)]
        body = leaves[2] + leaves[3] + digest(leaves[0] + leaves[1]) + self.layer[32:64]
        for index in (None, 0, 64, 96):
            with self.subTest(corrupt=index):
                session = self.connect()
                session.feed(False, frame(header(21, key)))
                if index is None:
                    session.feed(True, frame(header(22, key) + body))
                else:
                    bad = bytearray(body)
                    bad[index] ^= 1
                    with self.assertRaisesRegex(ValueError, "bad hash"):
                        session.feed(True, frame(header(22, key) + bad))
        self.assertEqual(self.trace.proofs, 1)

    def test_reply_direction_and_single_consumption(self):
        for first in (self.reply, self.reject):
            session = self.connect()
            session.feed(False, self.request)
            with self.assertRaisesRegex(ValueError, "unmatched"):
                session.feed(False, first)
            session.feed(True, first)
            for stale in (self.reply, self.reject):
                with self.assertRaisesRegex(ValueError, "unmatched"):
                    session.feed(True, stale)

    def test_reconnect_discards_previous_pending_request(self):
        first = self.connect()
        first.feed(False, self.request)
        first.close()
        second = self.connect()
        with self.assertRaisesRegex(ValueError, "unmatched"):
            second.feed(True, self.reply)
        second.feed(False, self.request)
        second.feed(True, self.reply)
        second.close()
        self.assertEqual(self.trace.sessions, ["v1→v2", "v1→v2"])
        self.assertEqual((self.trace.abandoned, self.trace.proofs), (1, 1))

    def test_reconnect_does_not_inherit_v2_upgrade(self):
        self.connect().close()
        with self.assertRaisesRegex(ValueError, "outside v2"):
            self.connect(upgrade=False).feed(False, self.request)

    def test_partial_layer_coverage_and_final_unanswered_request(self):
        session = self.connect()
        session.feed(True, frame(b"\x14\x01" + self.trace.info))
        # Two independent batches; the last slot of the second batch is padding.
        for index in (2, 0):
            key = (self.root, 2, index, 2, 0)
            session.feed(False, frame(header(21, key)))
            offset = 32 * index
            session.feed(True, frame(header(22, key) + self.body[offset:offset + 64]))
            if index == 2:
                with self.assertRaisesRegex(ValueError, "incomplete piece layer"):
                    self.trace.verify(fetching=True)
        self.trace.verify(fetching=True)
        session.feed(False, self.request)
        session.close()
        with self.assertRaisesRegex(ValueError, "unanswered"):
            self.trace.verify(fetching=True)

    def test_disconnect_mid_response(self):
        session = self.connect()
        session.feed(False, self.request)
        session.feed(True, self.reply[:-1])
        with self.assertRaisesRegex(ValueError, "truncated hash frame"):
            session.close()


if __name__ == "__main__":
    unittest.main()
