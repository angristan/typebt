"""Selected BEP 52 leaf proofs over loopback: test_selection_proofs.py DAEMON CLI INDEX."""

import socket
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_daemon as control
import test_priority as priority
import test_swarm as swarm
from lab import BLOCK, bencode, check
from v2_proof import response, tree
from v2_vectors import digest, fixture


class SelectionProofs(priority.FileHarness):
    remote = swarm.Swarm.remote
    expect = swarm.Swarm.expect
    block = swarm.Swarm.block

    def proof(self, reader, answer, *, reject=False):
        header = answer[1:49]
        reader.message(b"\x15" + header)
        self.expect(reader, b"\x17" + header if reject else answer)

    def check_reader(self, published):
        # Both trees have eight leaves. File-relative leaves 0 and 1 map
        # to torrent piece 2 for the selection, but piece 0 for the skip.
        with self.remote(flags=self.flags, present=0x30 if published else 0x20) as reader:
            self.expect(reader, b"\x01")
            self.proof(reader, self.skipped, reject=True)
            self.proof(reader, self.first)
            hits = self.transfer()["cache_hits"]
            self.proof(reader, self.first)
            self.assertGreater(self.transfer()["cache_hits"], hits)
            self.proof(reader, self.skipped, reject=True)
            self.block(reader, 0, 0, reject=True)
            self.block(reader, 2, BLOCK)
            self.proof(reader, self.last, reject=not published)
            self.block(reader, 3, 0, reject=not published)

    def check_published(self):
        row = self.transfer("sharing")
        self.assertEqual((row["verified_pieces"], row["verified_bytes"]), (2, len(self.selected)))
        self.assertEqual(list(self.final.iterdir()), [self.final / "b"])
        self.assertEqual((self.final / "b").read_bytes(), self.selected)
        self.check_reader(True)

    def exercise(self, hybrid):
        # Split on a piece boundary so the harness's block oracle still
        # addresses the original payload, including the seven-byte tail.
        split = 2 * self.f.size
        skipped, self.selected = self.f.data[:split], self.f.data[split:]
        meta = fixture([([b"a"], skipped), ([b"b"], self.selected)], self.f.size, hybrid)
        self.metadata(meta, pure=not hybrid)
        self.identity = bytes.fromhex(self.hash)[:20]
        self.v2 = digest(bencode(meta[b"info"]))[:20]
        self.flags = 16 if hybrid else 0
        self.serial = 0
        self.final = self.dest / "demo"
        selected_tree = tree(self.selected)
        self.first = response(selected_tree, 0, 0, 2, 2)
        self.last = response(selected_tree, 0, 4, 2, 2)
        self.skipped = response(tree(skipped), 0, 0, 2, 2)
        self.assertNotEqual(self.first[1:33], self.skipped[1:33])
        self.assertEqual(self.first[33:49], self.skipped[33:49])

        with self.server():
            self.request(priority.PAUSED, "POST", self.body())
            self.change(0, "skip")
            self.action("resume")
            self.transfer("downloading")
            with self.source(flags=self.flags, offer=0x20, hello=self.v2) as source:
                source.message(b"\x01")
                self.piece(source, 2)
            control.until(lambda: self.transfer()["verified_pieces"] == 1)
            row = self.transfer("downloading")
            self.assertEqual(row["selection"]["required_pieces"], 2)
            self.assertEqual(row["verified_bytes"], self.f.size)
            self.assertFalse(self.final.exists())
            self.check_reader(False)

            with self.source(flags=self.flags, offer=0x10, hello=self.v2, present=0x20) as source:
                source.message(b"\x01")
                self.piece(source, 3)
            self.check_published()

        with self.server():
            self.check_published()
            self.assertEqual(self.transfer()["seed_read_bytes"], len(self.selected))

    def test_v2(self):
        self.exercise(False)

    def test_upgraded_hybrid(self):
        self.exercise(True)


if __name__ == "__main__":
    check(Path.cwd() == Path("/workspace") and socket.if_nameindex() == [(1, "lo")],
          "requires offline Dogrun with private loopback")
    unittest.main()
