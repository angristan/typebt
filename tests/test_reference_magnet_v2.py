"""Synthetic wire regressions for the BEP 52 observer, including reconnects."""
import hashlib
import struct
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lab import PROTOCOL
from reference_magnet_v2 import BLOCK, WIDTH, Session, Torrent, Trace, received, verify_announces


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


class VerdictTests(unittest.TestCase):
    def setUp(self):
        self.torrent = Torrent(hybrid=True, single=False)
        self.trace = Trace(self.torrent)
        self.port = 4242
        self.started = {b"info_hash": self.torrent.info_hash, b"event": b"started", b"port": b"4242"}
        self.v2 = digest(self.trace.info)[:20]

    def test_completed_optional_but_started_and_all_identities_required(self):
        stopped = {**self.started, b"info_hash": self.v2, b"event": b"stopped"}
        self.assertEqual(verify_announces(self.torrent, [self.started, stopped], self.port),
                         "v1:started,v2:stopped")
        for records in ([], [stopped]):
            with self.assertRaisesRegex(ValueError, "missing started"):
                verify_announces(self.torrent, records, self.port)
        for event in (b"started", b"completed", b"stopped", b""):
            bad = {**stopped, b"info_hash": bytes(20), b"event": event}
            with self.subTest(event=event), self.assertRaisesRegex(ValueError, "identity"):
                verify_announces(self.torrent, [self.started, bad], self.port)
        with self.assertRaisesRegex(ValueError, "port"):
            verify_announces(self.torrent, [self.started], self.port + 1)

    def test_incomplete_completed_or_recheck_rejected(self):
        for left in (None, b"1"):
            record = dict(self.started)
            if left is not None:
                record[b"left"] = left
            with self.assertRaisesRegex(ValueError, "incomplete"):
                verify_announces(self.torrent, [record], self.port, recheck=True)
            record[b"event"] = b"completed"
            with self.assertRaisesRegex(ValueError, "incomplete"):
                verify_announces(self.torrent, [self.started, record], self.port)
        verify_announces(self.torrent, [{**self.started, b"left": b"0"}], self.port, recheck=True)

    def session(self):
        session = Session(self.trace)
        hello = PROTOCOL + bytes(8) + self.v2 + bytes(20)
        session.feed(False, hello)
        session.feed(True, hello + frame(b"\x14\x01" + self.trace.info))
        return session

    def blocks(self):
        for start, length in self.torrent.spans:
            for offset in range(start, start + length, BLOCK):
                data = self.torrent.data[offset:min(offset + BLOCK, start + length)]
                yield frame(struct.pack("!BII", 7, *divmod(offset, WIDTH)) + data)

    def test_duplicates_cannot_cover_missing_tail_after_reconnect(self):
        frames = list(self.blocks())
        first = self.session()
        first.feed(True, b"".join(frames[:-1]) + frames[0])
        first.close()
        with self.assertRaisesRegex(ValueError, "incomplete wire"):
            self.trace.verify(fetching=False)
        second = self.session()
        second.feed(True, frames[-1])
        second.close()
        # Real bytes are complete; the alignment gaps were never sent.
        self.trace.verify(fetching=False)
        self.assertLess(sum(self.trace.covered), len(self.trace.covered))

    def test_corrupt_wire_block_rejected(self):
        block = bytearray(next(self.blocks()))
        block[-1] ^= 1
        with self.assertRaisesRegex(ValueError, "wrong wire payload"):
            self.session().feed(True, block)
        self.assertFalse(any(self.trace.covered))

    def test_disk_verification_and_wire_coverage_are_both_required(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.torrent.write(root)
            self.assertFalse(received(self.trace, root))
            self.session().feed(True, b"".join(self.blocks()))
            self.assertTrue(received(self.trace, root))
            path, data = next(iter(self.torrent.files.items()))
            file = root / path
            for bad in (data[:-1], data + b"x", bytes([data[0] ^ 1]) + data[1:], None):
                if bad is None:
                    file.unlink()
                else:
                    file.write_bytes(bad)
                self.assertFalse(received(self.trace, root))
                with self.assertRaises(ValueError):
                    self.torrent.verify_disk(root)


if __name__ == "__main__":
    unittest.main()
