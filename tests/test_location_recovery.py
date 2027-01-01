"""Paused seed crash states and concurrent controls in private Linux loopback."""
import hashlib
import json
import os
import socket
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_daemon as control
from lab import Fixture, LEECH_ID, Leecher, Wire, bencode, check, connect
from test_location import LocationHarness


def move_intent(info, old, target, digest, ticket):
    st = old.stat()
    layout = hashlib.sha256(bencode(info)).hexdigest()
    commitment = hashlib.sha256(f"{layout}:{old.name}".encode()).hexdigest()
    identity = dict(dev=st.st_dev, source=old.parent.stat().st_ino, source_hi=0,
                    target=target.stat().st_ino, target_hi=0, leaf=st.st_ino,
                    leaf_hi=0, length=st.st_size, modified=st.st_mtime_ns, commitment=commitment)
    return dict(digest=digest, ticket=ticket, identity=identity, source=str(old.parent), target=str(target))


class Recovery(LocationHarness):
    def prepare(self):
        # Reconstruct the durable intent independently, as on disk after
        # the first session-directory barrier. Real failed syncs are tested
        # separately in daemon/location_fault_tests.blood and storage/.
        with self.server("--trust-stat"):
            self.seed()
            self.cli("labels", self.hash, "--set", "archive")
        saved = json.loads(self.manifest.read_bytes())
        entry, = saved["transfers"]
        self.checkpoint = self.state / (entry["digest"] + ".tbv")
        self.assertTrue(self.checkpoint.is_file())
        self.inode = self.old.stat().st_ino
        self.ticket = "79abcdef76543210"
        self.intent = move_intent(self.f.info, self.old, self.dest, entry["digest"], self.ticket)
        saved.update(version=9, pending_moves={self.hash: self.intent})
        self.manifest.write_text(json.dumps(saved))
        return saved

    def resolved(self, moved):
        page = self.location()
        parent = self.dest if moved else self.original
        self.assertEqual((page["root"], page["ticket"], page["target"]), (str(parent), self.ticket, ""))
        self.assertEqual(page["location"]["status"], "moved" if moved else "cancelled")
        row = self.transfer("paused")
        self.assertEqual((row["verified_bytes"], row["reused_bytes"], row["read_bytes"]), (0, 0, 0))
        self.assertEqual(row["labels"], ["archive"])
        self.assertFalse(self.checkpoint.exists())
        self.assertEqual((self.old.exists(), self.new.exists()), (not moved, moved))
        self.assertEqual((self.new if moved else self.old).stat().st_ino, self.inode)
        saved = json.loads(self.manifest.read_bytes())
        self.assertNotIn(self.hash, saved.get("pending_moves", {}))
        transfer = next(t for t in saved["transfers"] if t["id"] == self.hash)
        self.assertEqual((transfer["root"], transfer["paused"]), (str(parent), True))
        self.action("resume", body={"version": page["version"]})
        row = self.transfer("seeding")
        self.assertEqual((row["reused_bytes"], row["read_bytes"]), (0, len(self.f.data)))
        with connect(self.peer) as sock:
            Leecher(self.f).download(sock)

    def held(self):
        page = self.location()
        self.assertEqual(page["location"]["status"], "held")
        self.assertEqual((page["root"], page["target"], page["ticket"]),
                         (str(self.original), str(self.dest), self.ticket))
        snapshot = self.request(role="viewer-token")
        row = next(t for t in snapshot["transfers"] if t["id"] == self.hash)
        self.assertEqual((row["state"], row["location"]["status"], row["verified_bytes"]), ("paused", "held", 0))
        self.assertNotIn(str(self.root), json.dumps(snapshot))
        self.assertNotIn(self.ticket, json.dumps(snapshot))
        self.assertEqual(json.loads(self.manifest.read_bytes())["pending_moves"][self.hash], self.intent)
        display = self.cli("location", self.hash)
        self.assertIn(b"Original", display)
        self.assertIn(b"Destination", display)
        self.assertIn(b"may already have moved", display)
        self.assertNotIn(b"Current ", display)
        for action in ("resume", "pause", "recheck", "remove"):
            self.action(action, status=409)
        self.action("labels", body=dict(version=page["version"], labels=[]), status=409)
        self.post("cancel", "", page["version"], status=409)
        self.post("move", self.dest, page["version"], status=409)
        self.post("relink", self.dest, page["version"], status=409)
        return page

    def test_restart_before_rename_never_executes_it(self):
        self.prepare()
        with self.server("--trust-stat"):
            self.resolved(False)

    def test_restart_after_rename_repeats_barriers_and_invalidates_old_record(self):
        self.prepare()
        self.old.rename(self.new)
        # The daemon can also pin the existing move session on this restart.
        with self.server("--trust-stat", "--interface", "lo"):
            self.resolved(True)
        self.assertEqual(json.loads(self.manifest.read_bytes())["version"], 10)
        with self.server("--trust-stat"):
            self.assertEqual(self.request()["interface"], "lo")
            self.assertEqual(self.transfer("seeding")["reused_bytes"], len(self.f.data))
            self.assertEqual(self.location()["root"], str(self.dest))

    def test_listener_conflict_preserves_both_recovery_outcomes_without_enabling_edits(self):
        saved = self.prepare()
        saved["transfers"][0]["connect"] = "[::1]:1"
        for moved in (False, True):
            self.manifest.write_text(json.dumps(saved))
            self.new.write_bytes(b"other")
            with self.server("--utp"):
                page = self.location()
                self.assertEqual(page["location"]["status"], "held")
                before = self.request()
                self.assertEqual(before["transfers"][0]["state"], "error")
                self.new.rename(self.dest / f"preserved-{moved}")
                if moved:
                    self.old.rename(self.new)
                result = json.loads(self.cli("location", self.hash, "--recover", "--version", page["version"], "--json"))
                self.assertEqual(result["location"]["status"], "moved" if moved else "cancelled")
                self.assertEqual(result["root"], str(self.dest if moved else self.original))
                self.assertIn("listener", result["message"])
                self.assertEqual(result["ticket"], page["ticket"])
                self.assertNotEqual(result["version"], page["version"])
                delta = self.request("/v1/snapshot?since=" + before["cursor"])
                row, = delta["transfers"]
                self.assertEqual((row["state"], row["location"]), ("error", result["location"]))
                self.assertIn("peer", row["reason"])
                self.assertNotIn(str(self.root), json.dumps(delta))
                self.action("resume", status=409)
                self.post("relink", self.data, result["version"], status=409)
                self.assertEqual(self.location(), result)
            with self.server():
                self.assertEqual(self.location()["location"]["status"], "ready")
                self.transfer("paused")

    def test_both_names_hold_only_one_seed_across_other_writes_and_retry(self):
        self.prepare()
        self.new.write_bytes(self.f.data)
        conflict = self.new.stat()
        other = Fixture()
        meta = other.write(self.data, "http://127.0.0.1:1/announce")
        key = other.info_hash.hex()
        with self.server("--trust-stat", killed=True):
            held = self.held()
            self.add(metadata=str(meta))
            self.transfer("seeding", key)
            self.cli("labels", key, "--set", "extra")
            self.cli("limits", "--download-kib-s", "42")
            self.assertEqual(json.loads(self.manifest.read_bytes())["version"], 9)
            with connect(self.peer) as sock:
                Leecher(other).download(sock)
            self.action("remove", key)
            reply = self.post("recover", "", held["version"])
            self.assertEqual(reply, dict(ok=True, ticket=self.ticket))
            self.assertNotEqual(self.held()["version"], held["version"])
            self.post("recover", "", held["version"], status=409)
            self.assertEqual(self.new.stat().st_ino, conflict.st_ino)
            self.assertEqual(self.old.stat().st_ino, self.inode)
        with self.server("--trust-stat"):
            page = self.held()
            self.cli("location", self.hash, "--recover", status=1)
            self.new.rename(self.dest / "preserved")
            self.cli("location", self.hash, "--recover", "--version", page["version"], status=1)
            result = json.loads(self.cli("location", self.hash, "--recover", "--json"))
            self.assertEqual(result["location"]["status"], "cancelled")
            self.assertEqual((self.dest / "preserved").stat().st_ino, conflict.st_ino)
            self.resolved(False)

    def test_missing_and_replaced_leaf_stay_held_until_original_inode_returns(self):
        self.prepare()
        moved = self.old.rename(self.data / "elsewhere")
        with self.server("--trust-stat"):
            self.held()
            self.new.write_bytes(self.f.data)
            st = moved.stat()
            os.utime(self.new, ns=(st.st_atime_ns, st.st_mtime_ns))
            self.cli("location", self.hash, "--recover", status=1)
            self.held()
            self.assertNotEqual(self.new.stat().st_ino, self.inode)
            self.new.rename(self.dest / "impostor")
            moved.rename(self.new)
            self.cli("location", self.hash, "--recover")
            self.resolved(True)

    def test_replaced_parent_cannot_authorize_identical_payload(self):
        self.prepare()
        self.old.rename(self.new)
        original_dir = self.dest.rename(self.data / "retained")
        self.dest.mkdir()
        (original_dir / self.f.name).rename(self.new)
        with self.server("--trust-stat"):
            self.held()
            self.assertEqual(self.new.stat().st_ino, self.inode)
            self.new.rename(original_dir / self.f.name)
            self.dest.rmdir()
            original_dir.rename(self.dest)
            self.cli("location", self.hash, "--recover")
            self.resolved(True)

    def test_unavailable_directory_and_changed_leaf_metadata_hold_only_this_move(self):
        self.prepare()
        self.old.rename(self.new)
        old_times = self.new.stat()
        self.original.chmod(0)
        try:
            with self.server("--trust-stat"):
                self.held()
                self.original.chmod(0o700)
                os.utime(self.new, ns=(old_times.st_atime_ns, old_times.st_mtime_ns - 1_000_000_000))
                self.cli("location", self.hash, "--recover", status=1)
                self.held()
                self.new.chmod(0o666)
                os.utime(self.new, ns=(old_times.st_atime_ns, old_times.st_mtime_ns))
                self.cli("location", self.hash, "--recover", status=1)
                self.held()
                self.new.chmod(0o600)
                self.cli("location", self.hash, "--recover")
                self.resolved(True)
        finally:
            self.original.chmod(0o700)

    def test_held_move_does_not_block_relink_or_move_elsewhere(self):
        self.prepare()
        self.new.write_bytes(self.f.data)
        # Different torrent, same name. Neither the original nor proposed
        # payload of the held move may be selected by the second transfer.
        prior = self.data / "prior"
        copy = self.data / "copy"
        final = self.data / "final"
        for path in (prior, copy, final):
            path.mkdir()
        for path in (prior, copy):
            (path / self.old.name).write_bytes(self.f.data)
        info = {**self.f.info, b"source": b"unrelated"}
        key = hashlib.sha1(bencode(info)).hexdigest()
        meta = prior / "other.torrent"
        meta.write_bytes(bencode({b"info": info}))
        with self.server("--trust-stat", killed=True):
            self.held()
            for parent in (self.original, self.dest):
                self.add(metadata=str(meta), root=str(parent), status=409)
            self.add(metadata=str(meta), root=str(prior))
            self.transfer("seeding", key)
            self.action("pause", key)
            page = self.location(key)
            for parent in (self.original, self.dest):
                self.post("relink", parent, page["version"], hash_=key, status=409)
            self.cli("relink", key, copy)
            self.held()
        with self.server("--trust-stat"):
            self.held()
            self.assertEqual(self.location(key)["root"], str(copy))
            self.cli("move", key, final)
            self.assertFalse((copy / self.old.name).exists())
            self.assertEqual((final / self.old.name).read_bytes(), self.f.data)
            self.action("resume", key)
            self.transfer("seeding", key)
            self.held()
            self.new.rename(self.dest / "preserved")
            self.cli("location", self.hash, "--recover")
            self.resolved(False)
            self.assertEqual(self.location(key)["root"], str(final))

    def test_damaged_journal_never_executes_a_rename_or_unpauses(self):
        saved = self.prepare()
        entry, = saved["transfers"]
        for bad in (dict(saved, version=7), dict(saved, version=10),
                    dict(saved, transfers=[dict(entry, paused=False)]),
                    dict(saved, transfers=[dict(entry, mode="download")]),
                    dict(saved, transfers=[dict(entry, publishing=True)]),
                    dict(saved, pending_moves={"f" * 40: self.intent}),
                    dict(saved, pending_move=self.intent), dict(saved, pending_moves=None),
                    *(dict(saved, pending_moves={self.hash: dict(self.intent, **change)})
                      for change in (dict(ticket="wrong"), dict(digest="0" * 64),
                                     dict(source=str(self.data)), dict(target=str(self.original)),
                                     dict(target="../foo"), dict(extra="x"), dict(identity={}),
                                     dict(identity=dict(self.intent["identity"], target=0))))):
            raw = json.dumps(bad).encode()
            self.manifest.write_bytes(raw)
            result = subprocess.run(self.args, capture_output=True, timeout=5)
            self.assertGreater(result.returncode, 0)
            self.assertEqual(result.stdout, b"")
            self.assertEqual(self.manifest.read_bytes(), raw)
            self.assertEqual(self.old.stat().st_ino, self.inode)
            self.assertFalse(self.new.exists())


class Journal(LocationHarness):
    def interrupted(self, count):
        # Use the daemon's own paused entries. Reconstruct only the intents
        # at the durable boundary before rename, all with the same parents.
        journal = {}
        self.paths = {}
        with self.server("--trust-stat"):
            for n in range(1, count + 1):
                name = f"item-{n}.bin"
                old, new = self.original / name, self.dest / name
                old.write_bytes(self.f.data)
                info = {**self.f.info, b"name": name.encode()}
                meta = bencode({b"info": info})
                path = self.original / (name + ".torrent")
                path.write_bytes(meta)
                key = hashlib.sha1(bencode(info)).hexdigest()
                self.add(metadata=str(path), root=str(self.original))
                self.action("pause", key)
                journal[key] = move_intent(info, old, self.dest, hashlib.sha256(meta).hexdigest(), f"{n:016x}")
                self.paths[key] = old, new
        saved = json.loads(self.manifest.read_bytes())
        saved.update(version=9, pending_moves=journal, limits=dict(upload_kib_s=0, download_kib_s=0))
        self.manifest.write_text(json.dumps(saved))
        return journal

    def test_independent_intents_survive_restart_swap_removal_and_partial_resolution(self):
        moves = self.interrupted(4)
        first, second, third, fourth = moves
        old, new = self.paths[third]
        old.rename(new)
        for key in (second, fourth):
            self.paths[key][1].write_bytes(b"conflict")
        with self.server("--trust-stat", killed=True):
            for key, status in zip(moves, ("cancelled", "held", "moved", "held")):
                page = self.location(key)
                self.assertEqual(page["ticket"], moves[key]["ticket"])
                self.assertEqual(page["location"]["status"], status)
                self.assertEqual(page["root"], str(self.dest if key == third else self.original))
            self.action("remove", first)
            self.action("remove", fourth, status=409)
            self.cli("labels", third, "--set", "moved")
            self.assertEqual(json.loads(self.manifest.read_bytes())["pending_moves"],
                             {key: moves[key] for key in (second, fourth)})
            self.paths[second][1].rename(self.dest / "conflict-2")
            self.cli("location", second, "--recover")
            self.assertEqual(self.location(second)["location"]["status"], "cancelled")
            self.assertEqual(json.loads(self.manifest.read_bytes())["pending_moves"], {fourth: moves[fourth]})
        with self.server("--trust-stat"):
            self.assertEqual(self.location(fourth)["location"]["status"], "held")
            self.assertEqual(self.transfer("paused", third)["labels"], ["moved"])
            self.assertEqual(self.location(third)["root"], str(self.dest))
            old, new = self.paths[fourth]
            new.rename(self.dest / "conflict-4")
            old.rename(new)
            self.cli("location", fourth, "--recover")
            self.assertEqual(self.location(fourth)["location"]["status"], "moved")
            self.assertNotIn("pending_moves", json.loads(self.manifest.read_bytes()))
            self.assertEqual(new.stat().st_ino, moves[fourth]["identity"]["leaf"])
            for i in (2, 4):
                self.assertEqual((self.dest / f"conflict-{i}").read_bytes(), b"conflict")

    def test_journal_limit_reserves_recovery_space_and_allows_relinks(self):
        moves = self.interrupted(33)
        saved = json.loads(self.manifest.read_bytes())
        raw = self.manifest.read_bytes()
        result = subprocess.run(self.args, capture_output=True, timeout=5)
        self.assertGreater(result.returncode, 0)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(self.manifest.read_bytes(), raw)
        spare, _ = moves.popitem()
        saved["pending_moves"] = moves
        self.manifest.write_text(json.dumps(saved))
        for key in moves:
            self.paths[key][1].write_bytes(b"conflict")
        with self.server("--trust-stat") as proc:
            self.assertEqual(sum(row["location"]["status"] == "held" for row in self.request()["transfers"]), 32)
            before = self.location(spare)
            blocked = self.post("move", self.dest, before["version"], hash_=spare, status=409)
            self.assertEqual(blocked.get("code"), "location_busy")
            self.assertEqual(self.location(spare), before)
            old, new = self.paths[spare]
            new.write_bytes(self.f.data)
            self.cli("relink", spare, self.dest)
            self.assertEqual(old.read_bytes(), new.read_bytes())
            self.assertEqual(json.loads(self.manifest.read_bytes())["pending_moves"], moves)
            key = next(iter(moves))
            self.paths[key][1].rename(self.dest / "retained")
            self.cli("location", key, "--recover")
            self.assertEqual(self.location(key)["location"]["status"], "cancelled")
            del moves[key]
            target = self.data / "third"
            target.mkdir()
            self.cli("move", spare, target)
            self.assertEqual((target / new.name).read_bytes(), self.f.data)
            self.assertFalse(new.exists())
            self.assertEqual(json.loads(self.manifest.read_bytes())["pending_moves"], moves)
            self.assert_no_payload_handles(proc)


class Concurrent(LocationHarness):
    def queue(self, operation="move"):
        # A fresh sparse 4 GiB payload gives time to issue independent
        # requests mid-check. Stop early; no full 4 GiB pass is required.
        width, count = 64 * 1024, 65536
        name = "long.bin"
        self.old = self.original / name
        self.new = self.dest / name
        for path in ([self.old, self.new] if operation == "relink" else [self.old]):
            with path.open("xb") as stream:
                stream.truncate(width * count)
        info = {b"length": width * count, b"piece length": width, b"name": name.encode(),
                b"pieces": hashlib.sha1(bytes(width)).digest() * count}
        self.metadata({b"info": info})
        self.add(root=str(self.original))
        self.action("pause")
        start = self.location()
        initial = self.request(role="viewer-token")
        reply = self.post(operation, self.dest, start["version"])
        expected = "moving" if operation == "move" else "relinking"
        busy = control.until(lambda: (p := self.location())["location"]["checked_bytes"] and p)
        self.assertEqual(busy["location"]["status"], expected)
        self.assertEqual(busy["ticket"], reply["ticket"])
        self.assertEqual(busy["target"], str(self.dest))
        self.assertNotIn(busy["ticket"], (busy["version"], start["version"]))
        self.assertNotEqual(busy["version"], start["version"])
        delta = self.request("/v1/snapshot?since=" + initial["cursor"], role="viewer-token")
        row = next(t for t in delta["transfers"] if t["id"] == self.hash)
        self.assertEqual(row["location"]["status"], expected)
        self.assertGreaterEqual(row["location"]["checked_bytes"], busy["location"]["checked_bytes"])
        self.assertEqual((row["verified_bytes"], row["verified_pieces"], row["state"]), (0, 0, "paused"))
        self.assertNotIn(busy["ticket"], json.dumps(delta))
        self.assertNotIn(str(self.root), json.dumps(delta))
        self.post("cancel", "", start["version"], status=409)
        return busy

    def test_cancel_after_dense_removal_keeps_an_unrelated_seed_available(self):
        other = Fixture()
        meta = other.write(self.data, "http://127.0.0.1:1/announce")
        key = other.info_hash.hex()
        with self.server("--trust-stat") as proc:
            # Removing the first slot moves the verification owner into it.
            self.add(root=str(self.original))
            remove = self.hash
            self.add(metadata=str(meta))
            self.transfer("seeding", key)
            busy = self.queue()
            self.action("remove", remove)
            for name in ("pause", "resume", "remove", "recheck"):
                self.action(name, status=409)
            self.action("labels", body=dict(labels=["x"], version=busy["version"]), status=409)
            self.post("recover", "", busy["version"], status=409)
            self.post("relink", self.dest, busy["version"], status=409)
            self.action("pause", key)
            blocked = self.post("relink", self.dest, self.location(key)["version"], hash_=key, status=409)
            self.assertEqual(blocked.get("code"), "location_busy")
            self.action("resume", key)
            self.transfer("seeding", key)
            with connect(self.peer) as sock:
                Leecher(other).download(sock)
            with connect(self.peer) as sock, self.assertRaises((BrokenPipeError, ConnectionResetError, EOFError)):
                Wire(sock).handshake(bytes.fromhex(self.hash), LEECH_ID, True)
            alias = self.original / "different.torrent"
            alias.write_bytes(bencode({b"info": {b"name": self.old.name.encode(), b"piece length": 1,
                                                b"length": 1, b"pieces": hashlib.sha1(b"a").digest()}}))
            for root in (self.dest, self.original):
                self.add(metadata=str(alias), root=str(root), status=409)
            latest = self.location()
            self.assertEqual(latest["version"], busy["version"])
            self.assertGreater(latest["location"]["checked_bytes"], busy["location"]["checked_bytes"])
            done = json.loads(self.cli("location", self.hash, "--cancel", "--version", busy["version"], "--json"))
            self.assertEqual((done["location"]["status"], done["ticket"]), ("cancelled", busy["ticket"]))
            self.assertNotEqual(done["version"], busy["version"])
            self.assertEqual(self.location(), done)
            self.assert_no_payload_handles(proc)
            self.assertFalse(self.new.exists())
            self.assertTrue(self.old.is_file())
            self.post("cancel", "", done["version"], status=409)
            self.action("remove")
            self.assertTrue(self.old.is_file())
            self.add(metadata=str(alias), root=str(self.dest), mode="download")
            self.action("remove", hashlib.sha1(alias.read_bytes()[7:-1]).hexdigest())

    def test_killing_a_check_does_not_leave_an_executable_request(self):
        for operation in ("relink", "move"):
            with self.server("--trust-stat", killed=True):
                busy = self.queue(operation)
                self.assertNotIn("pending_moves", json.loads(self.manifest.read_bytes()))
            with self.server("--trust-stat"):
                page = self.location()
                self.assertEqual((page["ticket"], page["location"]["status"], page["root"]), ("", "ready", str(self.original)))
                self.assertEqual(self.transfer("paused")["read_bytes"], 0)
                self.post("cancel", "", busy["version"], status=409)
                self.assertTrue(self.old.is_file())
                self.assertEqual(self.new.exists(), operation == "relink")
                self.action("remove")
            self.old.unlink()
            self.new.unlink(missing_ok=True)

    def test_recovering_an_independent_intent_preserves_the_active_check(self):
        with self.server("--trust-stat"):
            self.seed()
        held = self.hash
        saved = json.loads(self.manifest.read_bytes())
        intent = move_intent(self.f.info, self.old, self.dest, self.saved()["digest"], "0123456789abcdef")
        saved.update(version=9, pending_moves={held: intent}, limits=dict(upload_kib_s=0, download_kib_s=0))
        self.manifest.write_text(json.dumps(saved))
        conflict = self.new
        conflict.write_bytes(b"retain me")
        with self.server("--trust-stat"):
            self.assertEqual(self.location(held)["location"]["status"], "held")
            active = self.queue()
            conflict.rename(self.dest / "retained")
            self.cli("location", held, "--recover")
            self.assertEqual(self.location(held)["location"]["status"], "cancelled")
            latest = self.location()
            self.assertEqual((latest["ticket"], latest["version"]), (active["ticket"], active["version"]))
            self.assertEqual(latest["location"]["status"], "moving")
            self.cli("location", self.hash, "--cancel")
            self.assertTrue(self.old.exists())
            self.assertFalse(self.new.exists())
            self.assertNotIn("pending_moves", json.loads(self.manifest.read_bytes()))


if __name__ == "__main__":
    check(Path.cwd() == Path("/workspace") and socket.if_nameindex() == [(1, "lo")],
          "requires offline Dogrun with private loopback")
    unittest.main()
