"""Black-box checks against the release executable and independent fixtures."""

import hashlib
import json
import random
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lab import VECTOR, Fixture, bencode

BINARY = Path(sys.argv.pop(1)).resolve(strict=True)


class Scenario(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.fixture = Fixture()
        self.meta = self.fixture.write(self.root, "http://127.0.0.1:1/path?passkey=redaction-test")

    def cli(self, *args, status=0):
        proc = subprocess.run([BINARY, *args], cwd=self.root, timeout=8, capture_output=True)
        self.assertEqual(proc.returncode, status, proc)
        self.assertNotIn(b"redaction-test", proc.stdout + proc.stderr)
        return proc


class Inspect(Scenario):
    def test_exact_identity(self):
        for single in (True, False):
            f = Fixture(single)
            meta = f.write(self.root, "http://127.0.0.1:1/")
            actual = json.loads(self.cli("inspect", meta, "--json").stdout)
            raw = meta.read_bytes()[actual["info_start"]:actual["info_end"]]
            self.assertEqual(raw, bencode(f.info))
            self.assertEqual(actual["info_hash"], f.info_hash.hex())
            self.assertEqual(actual["pieces"], len(f.pieces))
            self.assertEqual(actual["total_bytes"], len(f.data))
            self.assertEqual(actual["last_piece_length"], len(f.pieces[-1]))
            self.assertEqual(actual["multi"], not single)
            self.assertEqual(actual["files"], [
                dict(path=name, offset=offset, length=size, padding=False)
                for name, offset, size, _ in f.files
            ])

    def test_unknown_fields_and_private_tiers(self):
        info = {**self.fixture.info, b"private": 1, b"x": [1, b"\xff", {b"\xfe": -10}]}
        self.meta.write_bytes(bencode({b"info": info, b"announce-list": [[b"a"], [b"b", b"c"]]}))
        actual = json.loads(self.cli("inspect", self.meta, "--json").stdout)
        self.assertEqual(actual["info_hash"], hashlib.sha1(bencode(info)).hexdigest())
        self.assertEqual((actual["tracker_tiers"], actual["trackers"], actual["private"]), (2, 3, True))

    def test_bad_layouts(self):
        for update in ({b"name": b"../oops"}, {b"name": b"\xff"}, {b"length": 1},
                       {b"piece length": -1}, {b"pieces": b""}, {b"meta version": 2},
                       {b"files": [{b"path": [b"/root"], b"length": len(self.fixture.data)}]}):
            self.meta.write_bytes(bencode({b"info": {**self.fixture.info, **update}}))
            proc = self.cli("inspect", self.meta, status=1)
            self.assertIn(b"metadata at byte", proc.stderr)

    def test_no_payload_access(self):
        (self.root / self.fixture.name / "A").unlink()
        proc = self.cli("inspect", self.meta)
        self.assertIn(VECTOR["info_hash_sha1"].encode(), proc.stdout)
        self.cli("inspect", self.root, status=1)
        self.cli("inspect", self.root / "missing", status=1)
        self.cli("inspect", self.meta, "--typo", status=2)

    def test_truncation_and_binary_noise(self):
        data = self.meta.read_bytes()
        rng = random.Random(1837)
        for sample in [data[:i] for i in range(0, len(data), 13)] + [
            rng.randbytes(n) for n in (1, 25, 45, 99, 4096)
        ] + [b"l" * 100_000, b"i1e" * 100_000, b"0:" + data]:
            self.meta.write_bytes(sample)
            self.cli("inspect", self.meta, status=1)


class Verify(Scenario):
    def setUp(self):
        super().setUp()
        self.state = self.root / "state"
        self.common = ["verify", self.meta, self.root, "--json"]
        self.checkpoint = [*self.common, "--checkpoint", self.state]
        self.fast = [*self.checkpoint, "--trust-stat"]

    def report(self, *args, status=0):
        return json.loads(self.cli(*args, status=status).stdout)

    def test_strict_verification_and_stable_resume(self):
        fresh = self.report(*self.checkpoint)
        self.assertEqual((fresh["verified"], fresh["reused"], fresh["bytes_read"]), (4, 0, len(self.fixture.data)))
        self.assertEqual(self.report(*self.checkpoint), fresh)
        resumed = self.report(*self.fast)
        self.assertEqual((resumed["verified"], resumed["reused"], resumed["bytes_read"]), (0, 4, 0))
        self.assertEqual(resumed["verified_bytes"], len(self.fixture.data))

    def test_cross_file_mutation_after_interrupt(self):
        import os
        first = self.report(*self.checkpoint, "--limit-pieces", "3", status=3)
        self.assertEqual((first["verified"], first["unchecked"], first["bytes_read"]), (3, 1, 196608))
        b = self.root / self.fixture.name / "B"
        st = b.stat()
        original = b.read_bytes()
        b.write_bytes(bytes([original[0] ^ 1]) + original[1:])
        os.utime(b, ns=(st.st_atime_ns, st.st_mtime_ns))
        changed = self.report(*self.fast, status=1)
        self.assertEqual((changed["verified"], changed["failed"], changed["reused"]), (2, 1, 1))
        self.assertEqual((changed["unchecked"], changed["first_failed"]), (0, 1))
        self.assertEqual(changed["bytes_read"], len(self.fixture.data) - 65536)
        retry = self.report(*self.fast, status=1)
        self.assertEqual((retry["failed"], retry["reused"], retry["first_failed"]), (1, 3, 1))
        b.write_bytes(original)
        self.assertEqual(self.report(*self.fast)["verified"], 2)

    def test_corrupt_or_mismatched_checkpoints_are_ignored(self):
        self.report(*self.fast)
        path, = self.state.glob("*.tbv")
        raw = path.read_bytes()
        for bad in (b"", raw[:40], raw + b"x", raw[:-1] + bytes([raw[-1] ^ 1]),
                    bytes([raw[0] ^ 1]) + raw[1:]):
            path.write_bytes(bad)
            stats = self.report(*self.fast)
            self.assertEqual((stats["verified"], stats["reused"]), (4, 0))
        self.report(*self.checkpoint, "--limit-pieces", "1", status=3)
        self.assertEqual(self.report(*self.fast)["reused"], 1)

    def test_payload_is_read_only(self):
        self.cli(*self.common, "--checkpoint", self.root / self.fixture.name / "bad", status=1)
        self.assertFalse((self.root / self.fixture.name / "bad").exists())
        self.cli(*self.common, "--trust-stat", status=2)
        self.cli(*self.common, "--limit-pieces", "0", status=2)
        b = self.root / self.fixture.name / "B"
        b.write_bytes(b"short")
        error = self.cli(*self.common, status=1)
        self.assertIn(b"B at byte 5", error.stderr)
        self.assertEqual(b.read_bytes(), b"short")

    def test_symlinks_and_special_files_are_refused(self):
        import os
        folder = self.root / self.fixture.name
        b = folder / "B"
        outside = self.root / "other"
        b.rename(outside)
        b.symlink_to(outside)
        self.cli(*self.common, status=1)
        b.unlink()
        os.mkfifo(b)
        self.cli(*self.common, status=1)
        b.unlink()
        outside.rename(b)
        other = self.root / "actual"
        folder.rename(other)
        folder.symlink_to(other, target_is_directory=True)
        self.cli(*self.common, status=1)

    def test_large_piece_padding_and_nested_paths(self):
        payload = self.root / self.fixture.name
        (payload / "dir").mkdir()
        data = b"abc" * 100_000
        (payload / "dir" / "real").write_bytes(data)
        (payload / "empty").touch()
        total = data + bytes(400_000)
        info = {
            b"name": self.fixture.name.encode(), b"piece length": 512 * 1024,
            b"pieces": b"".join(hashlib.sha1(total[i:i + 524288]).digest() for i in range(0, len(total), 524288)),
            b"files": [
                {b"length": 0, b"path": [b"empty"]},
                {b"length": len(data), b"path": [b"dir", b"real"]},
                {b"length": 400_000, b"attr": b"p", b"path": [b".pad", b"400000"]},
            ],
        }
        self.meta.write_bytes(bencode({b"info": info}))
        self.assertEqual(self.report(*self.common)["verified_bytes"], len(total))
        self.assertFalse((payload / ".pad").exists())


if __name__ == "__main__":
    unittest.main()
