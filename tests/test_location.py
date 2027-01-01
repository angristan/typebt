"""Offline Linux location controls: test_location.py DAEMON CLI INDEX."""
import hashlib
import json
import os
import socket
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_daemon as control
from lab import Fixture, bencode, check
from test_priority import FileHarness, PAUSED
from v2_vectors import fixture


class UnsafePath:
    """Match either path validation or a filesystem conflict in DaemonHarness."""
    def __eq__(self, status):
        return status in (400, 409)


class LocationHarness(FileHarness):
    def setUp(self):
        super().setUp()
        self.original = self.data / "original"
        self.payload(single=True)

    def payload(self, single):
        self.f = Fixture(single=single)
        self.meta = self.f.write(self.original, "http://127.0.0.1:1/announce")
        self.hash = self.f.info_hash.hex()
        self.old = self.original / self.f.name
        self.new = self.dest / self.f.name

    def path(self, key=None):
        return f"/v1/transfers/{key or self.hash}/location"

    def location(self, key=None):
        page = self.request(self.path(key))
        self.assertEqual(page["id"], key or self.hash)
        self.assertRegex(page["version"], r"^[0-9a-f]{16}\Z")
        return page

    def seed(self):
        self.add(root=str(self.original))
        self.transfer("seeding")
        self.action("pause")
        self.transfer("paused")
        page = self.location()
        self.assertEqual((page["root"], page["name"]), (str(self.original), self.old.name))
        self.assertEqual((page["ticket"], page["target"]), ("", ""))
        self.assertEqual(page["location"]["status"], "ready")
        return page

    def post(self, operation, root, version, **options):
        body = dict(operation=operation, root=str(root), version=version)
        return self.action("location", body=body, **options)

    def change_root(self, operation, *, success=True):
        before = self.location()
        reply = self.post(operation, self.dest, before["version"])
        self.assertIs(reply["ok"], True)
        ticket = reply["ticket"]
        self.assertRegex(ticket, r"^[0-9a-f]{16}\Z")
        self.assertNotEqual(ticket, before["ticket"])
        pending, done = ("moving", "moved") if operation == "move" else ("relinking", "relinked")

        def finished():
            page = self.location()
            self.assertEqual(page["ticket"], ticket)
            loc = page["location"]
            self.assertIs(type(loc["checked_bytes"]), int)
            self.assertGreaterEqual(loc["checked_bytes"], 0)
            if loc["status"] == pending:
                self.assertEqual(page["target"], str(self.dest))
                return None
            self.assertEqual(loc["status"], done if success else "failed")
            return page

        page = control.until(finished)
        self.assertEqual(page["target"], "")
        self.assertEqual(page["root"], str(self.dest) if success else before["root"])
        row = self.transfer("paused")
        if success:
            self.assertNotEqual(page["version"], before["version"])
            self.assertEqual((row["verified_bytes"], row.get("reused_bytes", 0)), (0, 0))
        return page


class Location(LocationHarness):
    def test_operator_only_strict_requests(self):
        with self.server():
            start = self.seed()
            body = dict(operation="move", root=str(self.dest), version=start["version"])
            for role, status in ((None, 401), ("viewer-token", 403)):
                for method, data in (("GET", None), ("POST", body)):
                    reply = self.request(self.path(), method, data, role=role, status=status)
                    self.assertNotIn(str(self.root), str(reply))
            missing = self.path("0" * 40)
            self.request(missing, status=404)
            self.request(missing, "POST", body, status=404)
            incomplete = [{k: v for k, v in body.items() if k != field} for field in body]
            for bad in (None, {}, [], *incomplete, dict(body, extra=True), dict(body, operation="rename"),
                        dict(body, operation=1), dict(body, root=None), dict(body, operation="cancel"),
                        dict(body, version=1), dict(body, version="A" * 16), dict(body, version="0" * 15)):
                with self.subTest(body=bad):
                    self.request(self.path(), "POST", bad, status=400)
            self.assertEqual(self.location(), start)

    def test_move_inode_and_redacted_viewer_delta(self):
        with self.server():
            start = self.seed()
            initial = self.request(role="viewer-token")
            inode = self.old.stat().st_ino
            final = self.change_root("move")
            self.assertFalse(self.old.exists())
            self.assertEqual(self.new.stat().st_ino, inode)
            self.assertEqual(self.new.read_bytes(), self.f.data)
            self.assertEqual(json.loads(self.manifest.read_bytes())["version"], 9)
            delta = self.request("/v1/snapshot?since=" + initial["cursor"], role="viewer-token")
            self.assertEqual(delta["base_cursor"], initial["cursor"])
            for snapshot, page in ((initial, start), (delta, final)):
                self.assertIs(snapshot["locations"], True)
                row, = snapshot["transfers"]
                self.assertEqual(row["id"], self.hash)
                for field, value in row["location"].items():
                    self.assertEqual(value, page["location"][field])
                self.assertEqual(set(row["location"]), {"kind", "status", "checked_bytes"})
                self.assertEqual(row["location"]["kind"], "file")
                self.assertNotIn(str(self.root), json.dumps(snapshot))
                self.assertNotIn(final["ticket"], json.dumps(snapshot))
            self.assertEqual(final["location"]["checked_bytes"], len(self.f.data))

    def test_pinned_move_restores_paused_with_policy_and_fresh_hash(self):
        checkpoint = self.state / (hashlib.sha256(self.meta.read_bytes()).hexdigest() + ".tbv")
        with self.server("--interface", "lo", "--trust-stat"):
            self.seed()
            self.cli("labels", self.hash, "--set", "archive")
            self.cli("limits", "--upload-kib-s", "42")
            self.action("resume")
            self.assertEqual(self.transfer("seeding")["reused_bytes"], len(self.f.data))
            self.action("pause")
            self.transfer("paused")
            self.assertTrue(checkpoint.is_file())
            self.change_root("move")
            self.assertFalse(checkpoint.exists())
        self.assertEqual(json.loads(self.manifest.read_bytes())["version"], 10)
        with self.server("--trust-stat"):
            snap = self.request()
            self.assertEqual((snap["interface"], snap["limits"]["upload_kib_s"]), ("lo", 42))
            self.assertEqual(self.transfer("paused")["labels"], ["archive"])
            self.assertEqual(self.location()["root"], str(self.dest))
            self.action("resume")
            row = self.transfer("seeding")
            self.assertEqual((row["reused_bytes"], row["read_bytes"]), (0, len(self.f.data)))

    def test_relink_keeps_both_files_then_resumes_from_new_one(self):
        self.new.write_bytes(self.f.data)
        with self.server("--trust-stat"):
            self.seed()
            files = [self.old, self.new]
            before = [(p.stat().st_ino, p.read_bytes()) for p in files]
            self.change_root("relink")
            self.assertEqual([(p.stat().st_ino, p.read_bytes()) for p in files], before)
            self.old.unlink()
            self.action("resume")
            row = self.transfer("seeding")
            self.assertEqual((row["verified_bytes"], row["reused_bytes"]), (len(self.f.data), 0))

    def test_folder_relink_after_external_move(self):
        self.payload(single=False)
        with self.server():
            page = self.seed()
            self.assertEqual(page["location"]["kind"], "folder")
            self.post("move", self.dest, page["version"], status=409)
            self.old.rename(self.new)
            self.change_root("relink")
            self.f.verify(b"".join((self.new / name).read_bytes() for name, *_ in self.f.files))
        with self.server():
            self.assertEqual(self.location()["root"], str(self.dest))
            self.action("resume")
            self.transfer("seeding")

    def test_v2_folder_checks_last_leaf_after_piece_gap(self):
        files = [([b"a"], b"a" * 65539), ([b"b"], b"end")]
        self.metadata(fixture(files), pure=True)
        self.old = self.original / "demo"
        self.new = self.dest / "demo"
        for folder in (self.old, self.new):
            folder.mkdir()
            for parts, data in files:
                (folder / parts[0].decode()).write_bytes(data)
        with self.server("--trust-stat"):
            self.seed()
            leaf = self.new / "b"
            leaf.write_bytes(b"bad")
            self.change_root("relink", success=False)
            leaf.write_bytes(b"end")
            self.change_root("relink")
            self.action("resume")
            self.assertEqual(self.transfer("seeding")["verified_bytes"], 65542)

    def test_trust_stat_does_not_skip_move_check(self):
        with self.server("--trust-stat"):
            self.seed()
            stamp = self.old.stat()
            bad = self.f.data[:-1] + bytes([self.f.data[-1] ^ 1])
            self.old.write_bytes(bad)
            os.utime(self.old, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            self.change_root("move", success=False)
            self.assertEqual(self.old.read_bytes(), bad)
            self.assertFalse(self.new.exists())
        with self.server("--trust-stat"):
            self.assertEqual(self.location()["root"], str(self.original))
            self.transfer("paused")

    def test_cli_waits_for_failed_check_then_success(self):
        with self.server():
            initial = self.seed()
            self.assertEqual(json.loads(self.cli("location", self.hash, "--json")), initial)
            self.assertIn(str(self.original).encode(), self.cli("location", self.hash))
            self.new.write_bytes(bytes(len(self.f.data)))
            self.cli("relink", self.hash, self.dest, "--json", status=1)
            failed = self.location()
            self.assertEqual(failed["location"]["status"], "failed")
            self.assertEqual(failed["root"], str(self.original))
            self.assertEqual(self.new.read_bytes(), bytes(len(self.f.data)))
            self.new.write_bytes(self.f.data)
            linked = json.loads(self.cli("relink", self.hash, self.dest, "--json"))
            self.assertEqual(linked, self.location())
            self.assertEqual(linked["location"]["status"], "relinked")
            self.old.unlink()
            self.cli("move", self.hash, self.original, "--version", initial["version"], status=1)
            moved = json.loads(self.cli("move", self.hash, self.original, "--json",
                                        "--version", linked["version"]))
            self.assertEqual(moved, self.location())
            self.assertEqual(moved["location"]["status"], "moved")
            self.assertEqual(self.old.read_bytes(), self.f.data)
            self.assertFalse(self.new.exists())

    def test_cli_rejects_bad_options(self):
        with self.server():
            before = self.seed()
            for op in ("move", "relink"):
                self.cli(op, self.hash, status=2)
                self.cli(op, self.hash, self.dest, "--viewer", status=2)
                self.cli(op, self.hash, self.dest, "--version", "bad", status=2)
            self.cli("location", self.hash, "--viewer", status=2)
            self.cli("location", self.hash, "--unknown", status=2)
            self.assertEqual(before, self.location())

    def unavailable(self, state, root):
        self.assertNotIn("location", self.transfer(state))
        page = self.location()
        self.assertEqual(page["location"]["status"], "unavailable")
        for op in ("move", "relink"):
            self.post(op, root, page["version"], status=409)

    def test_active_and_stale_after_cycle_and_restart(self):
        with self.server():
            before = self.seed()
            self.action("resume")
            self.unavailable("seeding", self.dest)
            self.action("pause")
            self.transfer("paused")
            self.post("move", self.dest, before["version"], status=409)
            current = self.location()
            self.assertNotEqual(current["version"], before["version"])
        with self.server():
            self.transfer("paused")
            self.post("move", self.dest, current["version"], status=409)
            self.change_root("move")

    def test_staging_and_published_selection_are_ineligible(self):
        self.payload(single=False)
        with self.server():
            self.request(PAUSED, "POST", self.body())
            self.unavailable("paused", self.original)
            for index in (0, 2):
                self.change(index, "skip")
            self.action("resume")
            self.transfer("downloading")
            with self.source() as peer:
                peer.message(b"\x01")
                for index in (1, 2):
                    self.piece(peer, index)
            self.transfer("sharing")
            self.action("pause")
            self.unavailable("paused", self.original)
            self.assertEqual(self.saved()["mode"], "selected")

    def test_no_overwrite_even_for_identical_data(self):
        with self.server():
            self.seed()
            for payload in (self.f.data, b"keep"):
                self.new.write_bytes(payload)
                inode = self.new.stat().st_ino
                self.post("move", self.dest, self.location()["version"], status=409)
                self.assertEqual(self.new.stat().st_ino, inode)
                self.assertEqual(self.new.read_bytes(), payload)
                self.assertEqual(self.old.read_bytes(), self.f.data)

    def test_denied_rename_leaves_no_indefinite_hold(self):
        # A readable, searchable directory can pass the initial walk but
        # still deny the exclusive rename. No name has changed in this case.
        with self.server("--trust-stat"):
            self.seed()
            inode = self.old.stat().st_ino
            for directory in (self.original, self.dest):
                directory.chmod(0o500)
                try:
                    failed = self.change_root("move", success=False)
                    self.assertIn("rename", failed["message"].lower())
                    self.assertEqual(self.old.stat().st_ino, inode)
                    self.assertFalse(self.new.exists())
                    self.assertFalse(json.loads(self.manifest.read_bytes()).get("pending_moves"))
                finally:
                    directory.chmod(0o700)
            self.change_root("move")
            self.assertEqual(self.new.stat().st_ino, inode)

    def test_checkpoint_removal_failure_keeps_original_version_and_paths(self):
        with self.server("--trust-stat"):
            page = self.seed()
            checkpoint = self.state / (self.saved()["digest"] + ".tbv")
            self.assertTrue(checkpoint.is_file())
            checkpoint.rename(self.state / "retained")
            checkpoint.mkdir()
            self.post("move", self.dest, page["version"], status=503)
            self.assertEqual(self.location(), page)
            self.assertTrue(checkpoint.is_dir())
            self.assertFalse(self.new.exists())
            checkpoint.rmdir()
            self.change_root("move")

    def test_single_file_v2_hybrid_and_inconsistent_commitments(self):
        data = b"sample" * 2048
        self.old = self.original / "demo"
        self.new = self.dest / "demo"
        self.old.write_bytes(data)
        with self.server():
            for family in ("v2", "hybrid", "bad-v1", "bad-v2"):
                with self.subTest(family=family):
                    meta = fixture([([b"demo"], b"z" * len(data) if family == "bad-v2" else data)])
                    if family != "v2":
                        piece = hashlib.sha1(data).digest() if family != "bad-v1" else bytes(20)
                        meta[b"info"].update({b"length": len(data), b"pieces": piece})
                    self.metadata(meta, pure=family == "v2")
                    self.add(root=str(self.original))
                    self.action("pause")
                    self.transfer("paused")
                    ok = not family.startswith("bad-")
                    self.change_root("move", success=ok)
                    self.action("remove")
                    if ok:
                        self.assertFalse(self.old.exists())
                        self.new.rename(self.old)
                    self.assertEqual(self.old.read_bytes(), data)
                    self.assertFalse(self.new.exists())

    def test_only_clean_existing_physical_parents(self):
        outside = self.root / "outside"
        outside.mkdir()
        staging = self.data / ".typebt-secret/nested"
        staging.mkdir(parents=True)
        alias = self.data / "alias"
        alias.symlink_to(self.data)
        with self.server():
            self.seed()
            for root in (outside, self.data / "missing", alias / self.dest.name, staging,
                         str(self.dest) + "/../incoming", str(self.data) + "//incoming", "incoming"):
                with self.subTest(root=root):
                    self.post("move", root, self.location()["version"], status=UnsafePath())
                    self.assertEqual(self.old.read_bytes(), self.f.data)
            self.assertFalse((self.data / "missing").exists())
            for root in (self.dest, outside, staging):
                self.assertEqual(list(root.iterdir()), [])

    def test_symlinks_hard_links_and_special_source(self):
        with self.server():
            self.seed()
            self.new.symlink_to(self.old)
            for op in ("move", "relink"):
                self.post(op, self.dest, self.location()["version"], status=UnsafePath())
            self.assertEqual(self.new.readlink(), self.old)
            self.new.unlink()
            saved = self.original / "saved"
            self.old.rename(saved)
            for create in (lambda: self.old.symlink_to(saved), lambda: self.old.hardlink_to(saved),
                           lambda: os.mkfifo(self.old)):
                create()
                try:
                    self.post("move", self.dest, self.location()["version"], status=UnsafePath())
                    self.assertFalse(self.new.exists())
                    self.assertEqual(saved.read_bytes(), self.f.data)
                finally:
                    self.old.unlink()

    def test_move_cannot_place_leaf_inside_another_seed(self):
        folder = Fixture()
        meta = folder.write(self.dest, "http://127.0.0.1:1/announce")
        parent = self.dest / folder.name
        key = folder.info_hash.hex()
        with self.server():
            self.add(metadata=str(meta), root=str(self.dest))
            self.transfer("seeding", key)
            self.action("pause", key)
            self.transfer("paused", key)
            page = self.seed()
            self.post("move", parent, page["version"], status=409)
            self.assertFalse((parent / self.old.name).exists())
            self.assertEqual(self.old.read_bytes(), self.f.data)

    def test_distinct_seeds_cannot_move_a_shared_leaf(self):
        # A different info dictionary gives a distinct identity with identical content.
        width = self.f.size // 2
        data = self.f.data
        pieces = b"".join(hashlib.sha1(data[i:i + width]).digest() for i in range(0, len(data), width))
        info = {**self.f.info, b"piece length": width, b"pieces": pieces}
        other = self.original / "other.torrent"
        other.write_bytes(bencode({b"info": info}))
        key = hashlib.sha1(bencode(info)).hexdigest()
        self.assertNotEqual(key, self.hash)
        with self.server():
            self.add(root=str(self.original))
            self.transfer("seeding")
            self.action("pause")
            self.transfer("paused")
            self.add(metadata=str(other), root=str(self.original))
            self.transfer("seeding", key)
            self.action("pause", key)
            self.transfer("paused", key)
            for identity in (self.hash, key):
                page = self.location(identity)
                self.post("move", self.dest, page["version"], hash_=identity, status=409)
            self.assertEqual(self.old.read_bytes(), self.f.data)
            self.assertFalse(self.new.exists())


if __name__ == "__main__":
    check(Path.cwd() == Path("/workspace") and socket.if_nameindex() == [(1, "lo")],
          "requires offline Dogrun with private loopback")
    unittest.main()
