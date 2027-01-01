"""Black-box checks for a read-only rehearsal against a stopped client's files."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import v2_vectors as v2
from filewatch import FileWatch
from lab import Fixture, bencode

BINARY = Path(sys.argv.pop(1)).resolve(strict=True)


class Preview(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.meta = self.base / "BT_backup"
        self.root = self.base / "payload"
        self.meta.mkdir()
        self.root.mkdir()

    def cli(self, *args, status=0):
        result = subprocess.run([BINARY, "preview", *args], cwd=self.base, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, status, result.stderr[:300])
        self.assertNotIn(b"secret-fixture", result.stdout + result.stderr)
        return result

    def preview(self, *flags, status=0):
        result = self.cli(self.meta, self.root, *flags, "--json", status=status)
        self.assertEqual(result.stderr, b"")
        report = json.loads(result.stdout)
        self.assertEqual(report["verify"], "--verify" in flags)
        entries = report["entries"]
        self.assertEqual(report["passed"], sum(e["status"] in ("matched", "verified") for e in entries))
        self.assertEqual(report["issues"], len(entries) - report["passed"])
        names = [bytes.fromhex(e["source"][4:]) if e["status"] == "invalid_filename" else os.fsencode(e["source"])
                 for e in entries]
        self.assertEqual(names, sorted(set(names)))
        return entries

    def seed(self, source, single=False):
        f = Fixture(single)
        f.write(self.root, "http://127.0.0.1:1/secret-fixture").rename(self.meta / source)
        return f

    def watch(self, path):
        watch = FileWatch(path)
        self.addCleanup(watch.close)
        return watch

    @unittest.skipUnless(sys.platform == "linux", "requires Linux inotify")
    def test_quick_mode_does_not_open_payload_and_neither_mode_opens_resume_records(self):
        f = self.seed("test.torrent", True)
        state = self.meta / "test.fastresume"
        state.write_bytes(b"secret-fixture")
        payload = self.watch(self.root / f.name)
        resume = self.watch(state)
        self.preview()
        self.assertFalse(payload.touched())
        self.preview("--verify")
        self.assertTrue(payload.touched())
        self.assertFalse(resume.touched())

    @unittest.skipUnless(sys.platform == "linux", "requires Linux inotify")
    def test_protect_client_state_including_misleading_leaf_names_and_aliases(self):
        record = self.meta / "sample.fastresume"
        record.write_bytes(b"secret-fixture")
        data = b"secret-fixture"
        saved = self.watch(record)
        for root, source in [(self.meta, self.meta), (self.base, self.meta), (self.root, self.base)]:
            self.assertEqual(self.cli(source, root, "--verify", "--json", status=1).stdout, b"")
        (self.meta / "alias.torrent").hardlink_to(record)
        (self.root / "video").hardlink_to(record)
        for i, leaf in enumerate(["video", "case.FASTRESUME", "other.resume"]):
            if i:
                (self.root / leaf).write_bytes(data)
            metadata = {b"length": len(data), b"piece length": 16384, b"name": leaf.encode(),
                        b"pieces": hashlib.sha1(data).digest()}
            (self.meta / f"{i}.torrent").write_bytes(bencode({b"info": metadata}))
        state = [self.watch(self.root / p) for p in ["case.FASTRESUME", "other.resume"]]
        rows = self.preview("--verify", status=1)
        self.assertFalse(saved.touched() or any(w.touched() for w in state))
        self.assertEqual([r["status"] for r in rows], ["hard_link", "reserved", "reserved", "metadata_unavailable"])

    def test_bulk_verification_bounds_work_for_disproportionate_virtual_padding(self):
        root = self.root / "padded"
        root.mkdir()
        (root / "A").write_bytes(b"X")
        width = 64 * 1024 * 1024
        files = [{b"length": 1, b"path": [b"A"]}, {b"attr": b"p", b"length": width + 1, b"path": [b".pad"]}]
        info = {b"files": files, b"name": b"padded", b"piece length": width, b"pieces": bytes(40)}
        (self.meta / "large.torrent").write_bytes(bencode({b"info": info}))
        row, = self.preview()
        self.assertEqual((row["status"], row["padding_bytes"]), ("matched", width + 1))
        row, = self.preview("--verify", status=1)
        self.assertEqual(row["status"], "padding_limit")
        self.assertNotIn("verification", row)

    def test_v2_and_hybrid_duplicates_and_disagreement_between_hash_families(self):
        pure = v2.fixture([([b"demo"], b"abc")])
        hybrid = v2.fixture([([b"demo"], b"abc")])
        hybrid[b"info"].update({b"length": 3, b"pieces": hashlib.sha1(b"def").digest()})
        for i, metadata in enumerate((pure, hybrid, pure, hybrid)):
            (self.meta / f"{i}.torrent").write_bytes(bencode(metadata))
        for data, first in [(b"abc", "verified"), (b"def", "hash_mismatch")]:
            (self.root / "demo").write_bytes(data)
            rows = self.preview("--verify", status=1)
            self.assertEqual([r["status"] for r in rows], [first, "hash_mismatch", "duplicate", "duplicate"])
            self.assertEqual([r["duplicate_of"] for r in rows[2:]], ["0.torrent", "1.torrent"])

    @unittest.skipUnless(sys.platform == "linux", "requires byte-preserving directory entries")
    def test_invalid_filenames_report_exact_bytes_without_hiding_other_rows(self):
        self.seed("seed.torrent")
        raw = os.fsencode(self.meta) + b"/\xff.resume"
        with open(raw, "wb") as file:
            file.write(b"ignored")
        self.preview()
        os.rename(raw, raw + b".torrent")
        broken = self.watch(raw + b".torrent")
        (self.meta / "hex:ff.torrent").write_bytes(b"bad")
        first, valid, last = self.preview("--verify", status=1)
        self.assertEqual(first["status"], "invalid_metadata")
        self.assertEqual(valid["status"], "verified")
        self.assertEqual(last, {"source": "hex:" + b"\xff.resume.torrent".hex(), "status": "invalid_filename"})
        self.assertFalse(broken.touched())

    def test_collection_limits_fail_before_opening_candidate_metadata(self):
        self.seed("seed.torrent")
        watch = self.watch(self.meta / "seed.torrent") if sys.platform == "linux" else None
        for i in range(10000):
            (self.meta / f"{i}.torrent").touch()
        failure = self.cli(self.meta, self.root, "--json", status=1)
        self.assertIn(b"10000", failure.stderr)
        self.assertEqual(failure.stdout, b"")
        if watch:
            self.assertFalse(watch.touched())

    def test_disjoint_relative_roots_and_exact_aliases(self):
        self.seed("seed.torrent")
        payload = self.root.relative_to(self.base)
        meta = self.meta.relative_to(self.base)
        self.assertIn(b"verified", self.cli(meta, str(payload) + "/.", "--verify").stdout)
        for root in [payload / "..", payload / ".." / meta, meta]:
            self.assertEqual(self.cli(meta, root, "--json", status=1).stdout, b"")
        self.assertEqual(self.cli("./missing", payload, "--json", status=1).stdout, b"")

    def test_sizes_alone_never_prove_completion_or_trust_cached_resume_flags(self):
        f = self.seed("test.torrent")
        resume = self.meta / "test.fastresume"
        resume.write_bytes(bencode({b"save_path": b"/secret-fixture", b"pieces": bytes([1]) * len(f.pieces)}))
        path = self.root / f.name / "B"
        data = bytearray(path.read_bytes())
        data[0] ^= 128
        path.write_bytes(data)
        before = {p: p.stat() for p in self.base.rglob("*")}
        row, = self.preview()
        self.assertEqual((row["status"], row["id"], row["total_bytes"]), ("matched", f.info_hash.hex(), len(f.data)))
        self.assertNotIn("verification", row)
        checked, = self.preview("--verify", status=1)
        self.assertEqual(checked["status"], "hash_mismatch")
        report = checked["verification"]
        self.assertEqual((report["first_failed"], report["failed"], report["unchecked"], report["reused"]), (1, 1, 0, 0))
        self.assertEqual((report["bytes_read"], report["verified_bytes"]), (len(f.data), len(f.data) - f.size))
        self.assertIn(b"not verified", self.cli(self.meta, self.root).stdout)
        self.assertIn(b"piece 1", self.cli(self.meta, self.root, "--verify", status=1).stdout)
        self.assertEqual(set(self.base.rglob("*")), set(before))
        for path, old in before.items():
            new = path.stat()
            self.assertEqual((new.st_ino, new.st_mtime_ns, new.st_ctime_ns), (old.st_ino, old.st_mtime_ns, old.st_ctime_ns))

    def test_only_top_level_metadata_and_first_identical_identity_are_considered(self):
        f = self.seed("second.torrent", True)
        self.seed("third.torrent")
        info = {**f.info, b"private": 1}
        (self.meta / "0.torrent").write_bytes(bencode({b"info": info, b"announce": b"https://tracker.invalid/secret-fixture"}))
        (self.meta / "A.TORRENT").write_bytes(bencode({b"info": f.info}))
        (self.meta / "other").mkdir()
        (self.meta / "other" / "ignored.torrent").write_bytes(b"bad")
        os.mkfifo(self.meta / "old.fastresume")
        (self.meta / "old.resume").write_bytes(b"secret-fixture")
        bad = self.meta / "bad.torrent"
        bad.write_bytes(b"secret-fixture")
        oversized = self.meta / "huge.torrent"
        with oversized.open("wb") as file:
            file.truncate(32 * 1024 * 1024 + 1)
        rows = self.preview("--verify", status=1)
        self.assertEqual([r["status"] for r in rows],
                         ["verified", "verified", "invalid_metadata", "metadata_unavailable", "duplicate", "verified"])
        self.assertTrue(rows[0]["private_torrent"])
        self.assertEqual(rows[1]["id"], f.info_hash.hex())
        self.assertEqual(rows[4]["duplicate_of"], rows[1]["source"])
        self.assertNotIn("verification", rows[4])

    def test_incomplete_files_report_the_first_unusable_path(self):
        f = self.seed("sample.torrent")
        path = self.root / f.name / "C"
        path.unlink()
        for data, reason in [(None, "missing"), (b"", "wrong_size"), (bytes(f.size), "wrong_size")]:
            if data is not None:
                path.write_bytes(data)
            for mode in [[], ["--verify"]]:
                row, = self.preview(*mode, status=1)
                self.assertEqual((row["status"], row["path"]), (reason, f"{f.name}/C"))
                self.assertNotIn("verification", row)

    def test_no_follow_for_source_payload_and_directory_ancestors(self):
        f = self.seed("seed.torrent")
        (self.meta / "linked.torrent").symlink_to("seed.torrent")
        (self.meta / "folder.torrent").mkdir()
        os.mkfifo(self.meta / "pipe.torrent")
        real = self.base / "other"
        payload = self.root / f.name
        payload.rename(real)
        payload.symlink_to(real, target_is_directory=True)
        rows = self.preview("--verify", status=1)
        self.assertEqual([r["status"] for r in rows], ["metadata_unavailable"] * 3 + ["unavailable"])
        payload.unlink()
        real.rename(payload)
        leaf = payload / "A"
        leaf.rename(real)
        for link in (True, False):
            if link:
                leaf.symlink_to(real)
            else:
                os.mkfifo(leaf)
            row = self.preview("--verify", status=1)[-1]
            self.assertEqual((row["status"], row["path"]), ("unavailable", f"{f.name}/A"))
            leaf.unlink()
        alias = self.base / "shortcut"
        alias.symlink_to(self.base, target_is_directory=True)
        for source, data in [(alias / self.meta.name, self.root), (self.meta, alias / self.root.name)]:
            self.assertEqual(self.cli(source, data, "--json", status=1).stdout, b"")

    def test_pure_v2_hybrid_empty_files_and_virtual_padding(self):
        files = [([b"a"], b"A" * (v2.WIDTH + 1)), ([b"empty"], b""), ([b"x", b"b"], b"tail")]
        for parts, data in files:
            path = self.root / "demo" / Path(*(part.decode() for part in parts))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        for hybrid in (False, True):
            meta = v2.fixture(files, hybrid=hybrid)
            path = self.meta / "saved.torrent"
            path.write_bytes(bencode(meta))
            row, = self.preview("--verify")
            info = bencode(meta[b"info"])
            key = hashlib.sha1(info) if hybrid else hashlib.sha256(info)
            self.assertEqual((row["id"], row["format"]), (key.hexdigest(), "hybrid" if hybrid else "v2"))
            self.assertEqual(row["verification"]["verified_bytes"], row["total_bytes"])
            self.assertFalse((self.root / "demo/.pad").exists())
        (self.root / "demo/empty").unlink()
        row, = self.preview("--verify", status=1)
        self.assertEqual((row["status"], row["path"]), ("missing", "demo/empty"))

    def test_untrusted_filenames_cannot_forge_terminal_output_or_escape_metadata_root(self):
        source = "odd\n\x1b[2J\x7f\u202e.TORRENT"
        self.seed(source)
        row, = self.preview()
        self.assertEqual(row["source"], source)
        result = self.cli(self.meta, self.root)
        self.assertNotIn(b"\x1b", result.stdout)
        self.assertNotIn(b"\x7f", result.stdout)
        self.assertNotIn("\u202e".encode(), result.stdout)
        self.assertIn(b"odd\\n", result.stdout)
        (self.meta / "traversal.torrent").write_bytes(bencode({b"info": {
            b"name": b"../secret-fixture", b"length": 1, b"piece length": 2, b"pieces": bytes(20)}}))
        self.assertEqual(self.preview(status=1)[-1]["status"], "invalid_metadata")

    def test_arguments_and_empty_source(self):
        for args in [[], [self.meta], [self.meta, self.root, "--verify", "--verify"],
                     [self.meta, self.root, "--json", "--json"], [self.meta, self.root, "--trust-stat"],
                     [self.meta, self.root, "--checkpoint", self.base / "state"], [self.meta, self.root, "--announce"]]:
            self.assertEqual(self.cli(*args, status=2).stdout, b"")
        self.assertFalse((self.base / "state").exists())
        self.assertEqual(self.preview(status=1), [])
        self.assertIn(b"No .torrent files", self.cli(self.meta, self.root, status=1).stdout)


if __name__ == "__main__":
    unittest.main()
