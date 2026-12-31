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
    def test_quick_start_writes_a_new_trackerless_lab_once(self):
        data = self.root / "data"
        script = Path(__file__).resolve().parent / "fixtures" / "check-vector.py"
        command = [sys.executable, "-I", "-B", script, "--write", data]
        subprocess.run(command, capture_output=True, check=True, timeout=4)
        sample = data / "sample.torrent"
        row = json.loads(self.cli("inspect", sample, "--json").stdout)
        self.assertEqual((row["info_hash"], row["trackers"]), (VECTOR["info_hash_sha1"], 0))
        self.assertEqual((data / "sample.magnet").read_text().strip(),
                         "magnet:?xt=urn:btih:" + row["info_hash"])
        report = json.loads(self.cli("verify", sample, data, "--json").stdout)
        self.assertEqual(report["verified_bytes"], VECTOR["total_bytes"])
        sample.write_bytes(b"keep")
        retry = subprocess.run(command, capture_output=True, timeout=4)
        self.assertNotEqual(retry.returncode, 0)
        self.assertEqual(sample.read_bytes(), b"keep")

    def test_adjacent_verification_honors_piece_limits_failures_and_partial_tails(self):
        width = 17
        data = hashlib.shake_256(b"small pieces").digest(width * 1030 + 1)
        pieces = b"".join(hashlib.sha1(data[i:i + width]).digest() for i in range(0, len(data), width))
        metadata = {b"length": len(data), b"piece length": width, b"name": b"adjacent", b"pieces": pieces}
        self.meta.write_bytes(bencode({b"info": metadata}))
        payload = self.root / "adjacent"
        payload.write_bytes(data)
        args = ["verify", self.meta, self.root, "--json", "--checkpoint", self.root / "state"]
        for limit in (1, 255, 256, 257, 1023, 1024, 1027):
            with self.subTest(limit=limit):
                part = json.loads(self.cli(*args, "--limit-pieces", str(limit), status=3).stdout)
                self.assertEqual((part["verified"], part["bytes_read"]), (limit, limit * width))
                rest = json.loads(self.cli(*args, "--trust-stat").stdout)
                self.assertEqual((rest["verified"], rest["reused"]), (1031 - limit, limit))
                self.assertEqual(rest["bytes_read"], len(data) - limit * width)
        damaged = bytearray(data)
        for i in (27, 154, 258, 1030):
            damaged[i * width] ^= 0x80
        payload.write_bytes(damaged)
        row = json.loads(self.cli(*args, "--trust-stat", status=1).stdout)
        self.assertEqual((row["first_failed"], row["failed"], row["verified"]), (27, 4, 1027))
        self.assertEqual((row["bytes_read"], row["verified_bytes"]), (len(data), len(data) - 3 * width - 1))
        second = json.loads(self.cli(*args, "--trust-stat", status=1).stdout)
        self.assertEqual((second["failed"], second["reused"], second["bytes_read"]), (4, 1027, 3 * width + 1))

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


class Versions(Scenario):
    def test_pure_v2_counts_only_file_data_at_aligned_offsets(self):
        from v2_vectors import fixture
        files = [([b"a"], b"a"), ([b"b"], b"b")]
        self.meta.write_bytes(bencode(fixture(files)))
        payload = self.root / "demo"
        payload.mkdir()
        (payload / "a").write_bytes(b"a")
        (payload / "b").write_bytes(b"b")
        row = json.loads(self.cli("inspect", self.meta, "--json").stdout)
        self.assertEqual((row["total_bytes"], row["address_bytes"], row["pieces"]), (2, 65537, 2))
        self.assertEqual(row["files"], [
            dict(path="a", offset=0, length=1, padding=False),
            dict(path="b", offset=65536, length=1, padding=False),
        ])
        self.assertIn(b"2/2 bytes verified; 2 bytes hashed", self.cli("verify", self.meta, self.root).stdout)
        args = ["verify", self.meta, self.root, "--checkpoint", self.root / "state", "--json"]
        first = json.loads(self.cli(*args, "--limit-pieces", "1", status=3).stdout)
        self.assertEqual((first["verified_bytes"], first["bytes_read"]), (1, 1))
        second = json.loads(self.cli(*args, "--trust-stat").stdout)
        self.assertEqual((second["verified_bytes"], second["reused"], second["bytes_read"]), (2, 1, 1))
        (payload / "b").write_bytes(b"x")
        changed = json.loads(self.cli(*args, "--trust-stat", status=1).stdout)
        self.assertEqual((changed["first_failed"], changed["verified_bytes"], changed["bytes_read"]), (1, 1, 1))

    def test_v2_and_hybrid_alignment_checkpoints_and_corruption(self):
        from v2_vectors import fixture
        files = [([b"a"], b"z" * 524291), ([b"b"], b""), ([b"folder", b"tail"], b"abc")]
        for path, content in files:
            dest = (self.root / "demo").joinpath(*(x.decode() for x in path))
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
        state = self.root / "checkpoints"
        for hybrid in (False, True):
            with self.subTest(hybrid=hybrid):
                meta = fixture(files, width=524288, hybrid=hybrid)
                encoded = bencode(meta[b"info"])
                self.meta.write_bytes(bencode(meta))
                result = json.loads(self.cli("inspect", self.meta, "--json").stdout)
                key = hashlib.sha1(encoded).hexdigest() if hybrid else hashlib.sha256(encoded).hexdigest()
                self.assertEqual(result["info_hash"], key)
                self.assertEqual(result["info_hash_v2"], hashlib.sha256(encoded).hexdigest())
                self.assertEqual(result["format"], "hybrid" if hybrid else "v2")
                self.assertEqual((result["pieces"], result["last_piece_length"]), (3, 3))
                args = ["verify", self.meta, self.root, "--json", "--checkpoint", state]
                partial = self.cli(*args, "--limit-pieces", "2", status=3)
                progress = json.loads(partial.stdout)
                first_bytes = 1048576 if hybrid else 524291
                self.assertEqual(result["total_bytes"], first_bytes + 3)
                self.assertEqual((progress["verified"], progress["bytes_read"]), (2, first_bytes))
                self.assertTrue((state / f"{key}.tbv").is_file())
                final = json.loads(self.cli(*args, "--trust-stat").stdout)
                self.assertEqual((final["reused"], final["verified"], final["failed"]), (2, 1, 0))
                dest.write_bytes(b"bad")
                broken = json.loads(self.cli(*args, "--trust-stat", status=1).stdout)
                self.assertEqual((broken["first_failed"], broken["failed"]), (2, 1))
                dest.write_bytes(b"abc")

    def test_hybrid_never_accepts_a_single_valid_hash_family(self):
        from v2_vectors import fixture
        data = b"abc"
        meta = fixture([([b"demo"], data)])
        meta[b"info"].update({b"length": 3, b"pieces": hashlib.sha1(b"def").digest()})
        self.meta.write_bytes(bencode(meta))
        for payload in (b"abc", b"def"):
            (self.root / "demo").write_bytes(payload)
            report = self.cli("verify", self.meta, self.root, "--json", status=1)
            self.assertEqual(json.loads(report.stdout)["failed"], 1)
            self.assertEqual(self.cli("seed", self.meta, self.root, status=1).stdout, b"")

    def test_v2_small_and_empty_files(self):
        from v2_vectors import fixture
        for data in (b"", b"ok"):
            self.meta.write_bytes(bencode(fixture([([b"demo"], data)])))
            (self.root / "demo").write_bytes(data)
            row = json.loads(self.cli("inspect", self.meta, "--json").stdout)
            self.assertEqual(row["last_piece_length"], len(data))
            self.assertEqual(row["pieces"], int(bool(data)))
            self.cli("verify", self.meta, self.root)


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
