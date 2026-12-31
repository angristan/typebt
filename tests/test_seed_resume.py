"""Offline seed restart tests: tests/test_seed_resume.py DAEMON CLI INDEX."""

import hashlib
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_daemon as control
from lab import LEECH_ID, Wire, bencode, connect


def signed(body):
    return body + hashlib.sha256(body).digest()


class SeedResume(control.DaemonHarness):
    @property
    def checkpoint(self):
        digest = hashlib.sha256(self.meta.read_bytes()).hexdigest()
        return self.state / f"{digest}.tbv"

    def seed(self):
        with self.server("--trust-stat"):
            self.add()
            self.assert_pass(0, 0)
        self.assertEqual(self.checkpoint.stat().st_mode & 0o077, 0)
        raw = self.checkpoint.read_bytes()
        self.assertEqual(raw[:40], b"TypeBT01" + hashlib.sha256(bencode(self.f.info)).digest())
        self.assertEqual(raw[40 + 32 * len(self.f.files):-32], b"\xf0")
        self.assertEqual(raw, signed(raw[:-32]))
        return raw

    def assert_pass(self, pieces, reused, previous=0):
        row = self.transfer("seeding")
        size = len(self.f.data)
        self.assertEqual((row["verified_pieces"], row["verified_bytes"]), (4, size))
        self.assertEqual((row["reused_pieces"], row["reused_bytes"]), (pieces, reused))
        self.assertEqual(row["read_bytes"], previous + size - reused)

    def test_stable_restart_and_explicit_recheck(self):
        self.seed()
        with self.server("--trust-stat"):
            self.assert_pass(4, len(self.f.data))
            self.action("recheck")
            self.assert_pass(0, 0)
            self.action("recheck")
            self.assert_pass(0, 0, previous=len(self.f.data))

    def test_default_rehashes_after_trusted_run(self):
        self.seed()
        with self.server():
            self.assertEqual(self.transfer("seeding")["read_bytes"], len(self.f.data))

    def test_metrics_keep_reused_bytes_across_rechecks_and_removal(self):
        self.seed()
        size = len(self.f.data)
        with self.server("--metrics", "--trust-stat"):
            def total(expected):
                self.assertIn(f"\ntypebt_reused_bytes_total {expected}\n".encode(),
                              self.request("/metrics", role="viewer-token"))
            self.assert_pass(4, size)
            total(size)
            self.action("pause")
            self.action("resume")
            self.assert_pass(4, size)
            total(2 * size)
            self.action("recheck")
            self.assert_pass(0, 0)
            total(2 * size)
            self.action("remove")
            total(2 * size)

    def test_holes_in_saved_bitmap_cross_incremental_and_page_boundaries(self):
        count = 20_001
        data = bytes(i % 239 for i in range(count))
        hashes = b"".join(hashlib.sha1(bytes([value])).digest() for value in data)
        info = {b"length": count, b"piece length": 1, b"name": b"scattered", b"pieces": hashes}
        (self.data / "scattered").write_bytes(data)
        self.meta.write_bytes(bencode({b"info": info}))
        self.hash = hashlib.sha1(bencode(info)).hexdigest()
        with self.server("--trust-stat"):
            self.add()
            self.assertEqual(self.transfer("seeding")["read_bytes"], count)
        raw = bytearray(self.checkpoint.read_bytes()[:-32])
        for i in (0, 1024, 17_701, count - 1):
            raw[72 + i // 8] &= ~(128 >> (i % 8))
        self.checkpoint.write_bytes(signed(raw))
        with self.server("--trust-stat", "--metrics"):
            row = self.transfer("seeding")
            self.assertEqual(row["read_bytes"], 4)
            self.assertEqual(row["reused_bytes"], count - 4)
            self.assertEqual(row["reused_pieces"], count - 4)
            self.assertEqual(row["verified_pieces"], count)
            # Pages 0, 1, 17 and a partial page 19. Skip all other hashes.
            read = (3 * 1024 + count % 1024) * 20
            self.assertIn(f"\ntypebt_metadata_read_bytes_total {read}\n".encode(),
                          self.request("/metrics"))

    def test_v2_and_hybrid_reuse_count_only_their_own_logical_bytes(self):
        from v2_vectors import fixture
        files = [([b"a"], b"z" * 65539), ([b"b"], b""), ([b"c"], b"end")]
        folder = self.data / "demo"
        folder.mkdir()
        for path, content in files:
            (folder / path[0].decode()).write_bytes(content)
        for hybrid in (False, True):
            with self.subTest(hybrid=hybrid):
                meta = fixture(files, width=65536, hybrid=hybrid)
                encoded = bencode(meta[b"info"])
                self.meta.write_bytes(bencode(meta))
                self.hash = (hashlib.sha1 if hybrid else hashlib.sha256)(encoded).hexdigest()
                first = 131072 if hybrid else 65539
                with self.server("--trust-stat"):
                    self.add()
                    self.assertEqual(self.transfer("seeding")["read_bytes"], first + 3)
                # Replacing C leaves two pieces of A reusable, including the
                # explicit padding in a hybrid and excluding pure v2 gaps.
                replacement = folder / "new"
                replacement.write_bytes(b"end")
                replacement.replace(folder / "c")
                with self.server("--trust-stat"):
                    row = self.transfer("seeding")
                    self.assertEqual((row["reused_pieces"], row["reused_bytes"]), (2, first))
                    self.assertEqual(row["read_bytes"], 3)
                    self.assertEqual((row["verified_pieces"], row["verified_bytes"]), (3, first + 3))
                    self.action("remove")

    def test_recheck_does_not_acknowledge_an_unremovable_checkpoint(self):
        self.seed()
        with self.server("--trust-stat"):
            self.assert_pass(4, len(self.f.data))
            self.checkpoint.unlink()
            self.checkpoint.mkdir()
            self.action("recheck", status=503)
            self.assert_pass(4, len(self.f.data))
            self.checkpoint.rmdir()
            self.action("recheck")
            self.assert_pass(0, 0)

    def test_remove_forgets_checkpoint(self):
        self.seed()
        with self.server("--trust-stat"):
            self.assert_pass(4, len(self.f.data))
            self.action("remove")
            self.assertFalse(self.checkpoint.exists())
            self.add()
            self.assert_pass(0, 0)

    def test_restored_mtime_invalidates_both_pieces_touching_b(self):
        self.seed()
        # B starts inside piece 1 and ends at the end of piece 2. Replace
        # its inode with identical content so verification runs to completion.
        path = self.data / self.f.name / "B"
        before = path.stat()
        original = path.read_bytes()
        replacement = path.with_suffix(".new")
        replacement.write_bytes(original)
        os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
        replacement.replace(path)
        with self.server("--trust-stat"):
            self.assert_pass(2, len(self.f.pieces[0]) + len(self.f.pieces[3]))

        with path.open("r+b") as stream:
            stream.write(bytes([original[0] ^ 1]))
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        with self.server("--trust-stat"):
            self.assertIn("Piece 1", self.transfer("error")["reason"])

    def test_bad_checksum_and_valid_checksum_for_wrong_identity(self):
        raw = self.seed()
        wrong = signed(raw[:8] + bytes(32) + raw[40:-32])
        spare_bits = signed(raw[:-33] + b"\xff")
        for bad in (raw[:40], raw[:-1] + bytes([raw[-1] ^ 1]), wrong, spare_bits):
            with self.subTest(length=len(bad), identity=bad[8:40].hex()):
                self.checkpoint.write_bytes(bad)
                with self.server("--trust-stat"):
                    self.assert_pass(0, 0)

    def publishing(self):
        manifest = self.state / "session.json"
        saved = json.loads(manifest.read_bytes())
        saved["transfers"][0].update(mode="download", publishing=True)
        manifest.write_text(json.dumps(saved))

    def test_visible_publication_requires_full_check(self):
        self.seed()
        self.publishing()
        with self.server("--trust-stat"):
            self.assertEqual(self.transfer("seeding")["read_bytes"], len(self.f.data))

    def test_incomplete_stage_ignores_matching_seed_record(self):
        dest = self.data / "receiver"
        dest.mkdir()
        with self.server("--trust-stat"):
            self.add(mode="download", root=str(dest))
            self.transfer("downloading")
        stage, = dest.glob(".typebt-*")
        # Use the real stage generations, then falsely mark every piece good.
        # A checkpoint from the original seed would fail the inode check alone.
        directory = self.root / "verify"
        result = subprocess.run([control.CLI, "verify", self.meta, stage, "--checkpoint", directory],
                                capture_output=True, timeout=6)
        self.assertEqual(result.returncode, 1)
        record, = directory.glob("*.tbv")
        raw = record.read_bytes()
        self.assertEqual(raw[-33], 0)
        forged = signed(raw[:-33] + b"\xf0")
        for publishing in (False, True):
            with self.subTest(publishing=publishing):
                if publishing:
                    self.publishing()
                self.checkpoint.write_bytes(forged)
                self.checkpoint.chmod(0o600)
                with self.server("--trust-stat"):
                    row = self.transfer("error" if publishing else "downloading")
                    if publishing:
                        self.assertIn("publication", row["reason"])
                    self.assertEqual(row["verified_pieces"], 0)
                    self.assertEqual(row["read_bytes"], len(self.f.data))
                    self.assertFalse((dest / self.f.name).exists())

    def test_partial_restore_is_not_advertised_and_cancels_cleanly(self):
        size = 16384
        count = 16384
        digest = hashlib.sha1(bytes(size)).digest()
        info = {b"name": b"long", b"length": count * size, b"piece length": size, b"pieces": digest * count}
        with (self.data / "long").open("xb") as stream:
            stream.truncate(count * size)
        self.meta.write_bytes(bencode({b"info": info}))
        self.hash = hashlib.sha1(bencode(info)).hexdigest()
        with self.server("--trust-stat", killed=True):
            self.add()
            control.until(lambda: self.checkpoint.exists())
        with self.server("--trust-stat"):
            row = control.until(lambda: (t := self.transfer())["reused_pieces"] > 0 and t)
            self.assertEqual(row["state"], "checking")
            self.assertLess(row["verified_pieces"], count)
            with connect(self.peer) as peer:
                with self.assertRaises((EOFError, ConnectionResetError, BrokenPipeError)):
                    Wire(peer).handshake(bytes.fromhex(self.hash), LEECH_ID, True)
            self.action("pause")
            self.assertLess(self.transfer("paused")["verified_pieces"], count)
            before = self.checkpoint.read_bytes()
            self.assertTrue(before.startswith(b"TypeBT01"))
            self.assertEqual(before, signed(before[:-32]))
            self.action("resume")
            control.until(lambda: self.transfer()["reused_pieces"] > 0)
            self.assertEqual(self.transfer()["state"], "checking")
            self.action("remove")
            self.assertFalse(self.request()["transfers"])
            self.assertFalse(self.checkpoint.exists())
            self.assertEqual((self.data / "long").stat().st_size, count * size)
        self.assertFalse(self.checkpoint.exists())

    def test_killed_check_resumes_durable_prefix_across_hash_pages(self):
        # Distinct markers on each 1024-hash page expose incorrect page
        # selection after the saved prefix. Leave all other blocks sparse.
        size = 8192
        count = 8193
        total = (count - 1) * size + 17
        hashes = [hashlib.sha1(bytes(size)).digest()] * count
        with (self.data / "paged").open("wb") as stream:
            stream.truncate(total)
            for i in range(0, count, 1024):
                marker = (i + 1).to_bytes(4, "big")
                stream.seek(i * size)
                stream.write(marker)
                hashes[i] = hashlib.sha1(marker.ljust(min(size, total - i * size), b"\0")).digest()
        info = {b"name": b"paged", b"length": total, b"piece length": size, b"pieces": b"".join(hashes)}
        self.meta.write_bytes(bencode({b"info": info}))
        self.hash = hashlib.sha1(bencode(info)).hexdigest()
        path = self.checkpoint

        def saved_count():
            try:
                raw = path.read_bytes()
            except FileNotFoundError:
                return 0
            self.assertEqual(raw, signed(raw[:-32]))
            return sum(byte.bit_count() for byte in raw[72:-32])

        with self.server("--trust-stat", killed=True):
            self.add()
            control.until(lambda: saved_count() >= 1024, timeout=10)
        # Another batch could have committed between observation and SIGKILL.
        saved = saved_count()
        self.assertGreaterEqual(saved, 1024)
        self.assertLess(saved, count)
        with self.server("--trust-stat", killed=True):
            row = self.transfer("seeding")
            self.assertEqual((row["verified_pieces"], row["verified_bytes"]), (count, total))
            self.assertEqual((row["reused_pieces"], row["reused_bytes"]), (saved, saved * size))
            self.assertEqual(row["read_bytes"], total - saved * size)
            self.assertEqual(saved_count(), count)
        # Strict mode cannot write a new checkpoint before SIGKILL, even on
        # a very fast host. Recheck must also clear an earlier trusted pass
        # when this particular daemon started in strict mode.
        with self.server(killed=True):
            self.action("recheck")
        self.assertFalse(path.exists())
        with self.server("--trust-stat"):
            row = self.transfer("seeding")
            self.assertEqual((row["reused_pieces"], row["reused_bytes"]), (0, 0))
            self.assertEqual(row["read_bytes"], total)


if __name__ == "__main__":
    unittest.main()
