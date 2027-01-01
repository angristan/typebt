"""Local file ordering, admission and durable policy: test_priority.py DAEMON CLI INDEX."""

import hashlib
import json
import select
import subprocess
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from struct import pack, unpack

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_daemon as control
import test_daemon_magnet as magnets
import test_webseed as http
from lab import BLOCK, PROTOCOL, SEED_ID, Fixture, Wire, bencode, connect, listen
from test_dht import Node
from v2_vectors import fixture

PAUSED = "/v1/transfers/paused"


class FileHarness(control.DaemonHarness):
    def setUp(self):
        super().setUp()
        self.dest = self.data / "incoming"
        self.dest.mkdir()
        self.manifest = self.state / "session.json"

    def body(self, **args):
        return dict(metadata=str(self.meta), root=str(self.dest), mode="download") | args

    def saved(self):
        row, = json.loads(self.manifest.read_bytes())["transfers"]
        return row

    def page(self, offset=0):
        return self.request(f"/v1/transfers/{self.hash}/files?offset={offset}", role="viewer-token")

    def change(self, index, level, *, version=None, status=200, **kw):
        if version is None:
            version = self.transfer()["priority_version"]
        body = dict(index=index, priority=level, version=version)
        reply = self.action("priority", body=body, status=status, **kw)
        self.assertIs(reply["ok"], status == 200)

    def metadata(self, meta, pure=False):
        self.hash = (hashlib.sha256 if pure else hashlib.sha1)(bencode(meta[b"info"])).hexdigest()
        self.meta.write_bytes(bencode(meta))

    @contextmanager
    def source(self, *, flags=0, offer=0xf0, hello=None, present=0):
        # Advertise availability before unchoking so order is deterministic.
        with connect(self.peer) as sock:
            w = Wire(sock, timeout=7)
            w.send(PROTOCOL + bytes(7) + bytes([flags]) + bytes.fromhex(self.hash)[:20] + SEED_ID)
            response = w.read(68)
            self.assertEqual(response[:20], PROTOCOL)
            self.assertEqual(response[28:48], hello or bytes.fromhex(self.hash)[:20])
            w.message(bytes([5, offer]))
            self.assertEqual(w.receive(), b"\x0f" if flags & 4 and not present else bytes([5, present]))
            self.assertEqual(w.receive(), b"\x02")
            yield w

    def piece(self, w, index, payload=None, *, first_block=None):
        data = self.f.pieces[index] if payload is None else payload
        remaining = set(range(0, len(data), BLOCK))
        while remaining:
            msg = w.receive()
            self.assertEqual(msg[0], 6)
            i, start, size = unpack("!III", msg[1:])
            self.assertEqual(i, index)
            self.assertIn(start, remaining)
            self.assertEqual(size, min(BLOCK, len(data) - start))
            remaining.remove(start)
            w.message(pack("!BII", 7, index, start) + data[start:start + size])
            if first_block:
                first_block()
                first_block = None


class Priority(FileHarness):
    def published(self):
        row = self.transfer("seeding")
        self.assertEqual((row["verified_bytes"], row["verified_pieces"]), (len(self.f.data), len(self.f.pieces)))
        self.assertNotIn("priority_version", row)
        self.assertNotIn("priority_version", self.page())
        self.assertTrue(all("priority" not in f for f in row["files"]))
        self.assertNotIn("priorities", self.saved())
        self.assertEqual(self.saved()["mode"], "seed")
        self.f.verify(b"".join((self.dest / self.f.name / p).read_bytes() for p, *_ in self.f.files))

    def test_paused_import_is_quiet_before_and_after_restart(self):
        with listen() as peer, listen() as tracker, listen() as mirror, Node() as node:
            self.meta.write_bytes(bencode({b"info": self.f.info, b"announce": http.url(tracker, "/announce"),
                                           b"url-list": http.url(mirror, "/")}))
            with self.server(killed=True):
                self.assertIs(self.request()["paused_import"], True)
                self.cli("add", self.meta, self.dest, "--download", "--paused", "--connect",
                         magnets.endpoint(peer), "--announce", "--pex", "--web-seed", "--dht", node.endpoint)
                row = self.transfer("paused")
                self.assertEqual(row["dht_status"], "Discovery paused")
                self.assertEqual(row["files"], self.page()["files"])
                self.assertTrue(self.saved()["paused"])
                self.assertNotIn("priorities", self.saved())
                self.assertFalse(list(self.dest.iterdir()))
                self.assertEqual([x["priority"] for x in row["files"]], ["normal"] * 3)
                version = row["priority_version"]
                self.assertRegex(version, "^[0-9a-f]{16}$")
                self.change(1, "high", version=version)
                self.assertEqual(self.saved()["priorities"], [2, 3, 2])
                version = self.transfer()["priority_version"]
                with connect(self.peer) as sock:
                    sock.sendall(PROTOCOL + bytes(8) + self.f.info_hash + SEED_ID)
                    try:
                        self.assertEqual(sock.recv(1), b"")
                    except ConnectionResetError:
                        pass
                self.assertFalse(select.select([peer, tracker, mirror, node.sock], [], [], 1.1)[0])
            self.meta.unlink()
            with self.server():
                row = self.transfer("paused")
                self.assertNotEqual(row["priority_version"], version)
                self.assertEqual(row["dht_status"], "Discovery paused")
                self.assertEqual(self.page()["files"][1]["priority"], "high")
                self.change(1, "normal", version=version, status=409)
                self.assertFalse(select.select([peer, tracker, mirror, node.sock], [], [], 1.1)[0])
                self.assertFalse(list(self.dest.iterdir()))
                self.action("resume")
                self.transfer("downloading")
                node.query(self.peer, self.f.info_hash)
                with peer.accept()[0], tracker.accept()[0], mirror.accept()[0]:
                    self.assertTrue(list(self.dest.glob(".typebt-*")))

    def test_api_permission_validation_noops_and_failed_save(self):
        with self.server(), listen() as peer:
            self.request(PAUSED, "POST", self.body(), role="viewer-token", status=403)
            self.request(PAUSED, "POST", self.body(mode="seed", metadata=magnets.magnet(self.f.info),
                                                   connect=magnets.endpoint(peer)), status=400)
            self.assertFalse(select.select([peer], [], [], 0.1)[0])
            self.request(PAUSED, "POST", self.body())
            original = self.transfer("paused")["priority_version"]
            self.change(0, "high", role="viewer-token", status=403)
            self.change(0, "high", role=None, status=401)
            self.change(0, "normal")
            self.change(0, "unknown", status=400)
            self.change(0, "SKIP", status=400)
            self.change(0, "low", version="FFFFFFFFFFFFFFFF", status=400)
            self.change(3, "high", status=400)
            self.change(-1, "high", status=400)
            self.change(1.7, "low", status=400)
            self.change(True, "low", status=400)
            self.change(2**64 - 1, "low", status=400)
            for data in ({}, {"index": 1, "priority": "low"}, {"priority": "low", "version": original}):
                self.action("priority", body=data, status=400)
            self.assertEqual(self.transfer()["priority_version"], original)
            self.assertNotIn("priorities", self.saved())
            self.change(2, "high")
            current = self.transfer()["priority_version"]
            self.assertNotEqual(current, original)
            self.change(2, "high", version=original, status=409)
            self.change(0, "low", version=original, status=409)
            self.change(2, "high")
            self.assertEqual(self.transfer()["priority_version"], current)
            # Make the final rename fail, then force a different manifest write.
            # Both live state and the next durable save must retain the old plan.
            old = self.manifest.rename(self.state / "prior")
            self.manifest.mkdir()
            try:
                self.change(1, "low", status=503)
                self.assertEqual(self.page()["priority_version"], current)
                self.assertEqual(self.page()["files"][1]["priority"], "normal")
            finally:
                self.manifest.rmdir()
                old.rename(self.manifest)
            self.action("resume")
            active = self.transfer("downloading")["priority_version"]
            self.assertNotEqual(active, current)
            self.assertEqual(self.saved()["priorities"], [2, 2, 3])
            self.action("pause")
            self.action("recheck")
            self.assertEqual(self.transfer("paused")["priority_version"], active)
            self.change(2, "normal")
            self.assertNotIn("priorities", self.saved())
            self.assertFalse((self.dest / self.f.name).exists())
            stale = self.transfer()["priority_version"]
            self.action("remove")
            self.request(PAUSED, "POST", self.body())
            self.change(2, "low", version=stale, status=409)
            self.assertEqual(self.transfer()["files"][2]["priority"], "normal")

    def test_cli_deferred_list_boundaries_and_stale_edits(self):
        count = 65536
        info = {b"files": [{b"length": 1, b"path": [f"{i:05d}".encode()]} for i in range(count)],
                b"name": b"many", b"piece length": count, b"pieces": hashlib.sha1(b"x" * count).digest()}
        self.metadata({b"info": info})
        with self.server(killed=True):
            self.cli("add", self.meta, self.dest, "--paused", status=2)
            self.cli("add", self.meta, self.dest, "--download", "--paused")
            row = self.transfer("paused")
            self.assertEqual((row["files"], row["file_count"], row["files_deferred"]), ([], count, True))
            first = self.cli("files", self.hash, "--viewer")
            self.assertIn(b'0\tnormal\t1\t"00000"\n', first)
            self.assertIn(b'127\tnormal\t1\t"00127"\n', first)
            self.assertIn(b"Next page: --offset 128", first)
            self.assertNotIn(b'"00128"', first)
            last = json.loads(self.cli("files", self.hash, "--offset", "65534", "--viewer", "--json"))
            self.assertEqual(last["priority_version"], row["priority_version"])
            self.assertEqual([f["path"] for f in last["files"]], ["65534", "65535"])
            self.assertEqual(json.loads(self.cli("priority", self.hash, "65535", "high", "--json",
                                                  "--version", last["priority_version"])), {"ok": True})
            self.cli("priority", self.hash, "0", "low", "--version", last["priority_version"], status=1)
            self.cli("priority", self.hash, "0", "low")
            for args in (("files", self.hash, "--offset", "65536"), ("files", self.hash, "--offset", "-1"),
                         ("priority", self.hash, "0", "SKIP"), ("priority", self.hash, "0", "high", "--viewer"),
                         ("priority", self.hash, "65536", "low"), ("priority", self.hash, "0", "low", "--version", "1")):
                self.cli(*args, status=2)
            self.assertFalse(list(self.dest.iterdir()))
        with self.server():
            row = self.transfer("paused")
            self.assertEqual(self.page(0)["files"][0]["priority"], "low")
            self.assertIn(b'65535\thigh\t1\t"65535"', self.cli("files", self.hash, "--offset", "65535"))
            self.assertFalse(list(self.dest.iterdir()))
            self.action("remove")

    def test_seed_single_payload_and_empty_files_have_no_control(self):
        with self.server():
            self.add()
            self.assertNotIn("priority_version", self.transfer("seeding"))
            self.assertNotIn("priority", self.page()["files"][1])
            self.change(1, "low", version="1" * 16, status=409)
            self.cli("priority", self.hash, "0", "low", status=1)
            self.assertIn(b'1\t-\t98291\t"B"', self.cli("files", self.hash, "--viewer"))
            self.action("remove")
            for info in (Fixture(single=True).info,
                         {b"files": [{b"length": 0, b"path": [b"blank"]}, {b"length": 1, b"path": [b"only"]}],
                          b"name": b"pair", b"piece length": 4, b"pieces": hashlib.sha1(b"A").digest()}):
                self.metadata({b"info": info})
                self.request(PAUSED, "POST", self.body())
                self.assertNotIn("priority_version", self.transfer("paused"))
                self.assertNotIn("priority_version", self.page())
                self.action("remove")

    def test_file_boundaries_fast_suggestion_and_active_edit(self):
        # A has 0 and shares 1 with B; B also has 2; C has 3. Elevating B
        # must win over the peer's suggestion of piece 0. Elevating A while
        # piece 1 is active must finish 1 and make 0 the next admission.
        with self.server():
            self.request(PAUSED, "POST", self.body())
            self.change(0, "low")
            self.change(1, "high")
            self.action("resume")
            self.transfer("downloading")
            with self.source(flags=4) as w:
                w.message(pack("!BI", 13, 0))
                w.message(b"\x01")

                def edit():
                    self.change(0, "high")
                    self.change(1, "low")
                    self.assertEqual(self.transfer()["peers"], 1)

                self.piece(w, 1, first_block=edit)
                for i in (0, 3, 2):
                    self.piece(w, i)
                self.published()
                self.change(0, "high", version="f" * 16, status=409)
        with self.server():
            self.published()

    def test_verified_piece_survives_kill_and_new_priority(self):
        with self.server(killed=True):
            self.request(PAUSED, "POST", self.body())
            self.change(2, "high")
            self.action("resume")
            self.transfer("downloading")
            with self.source(offer=0x10) as w:
                w.message(b"\x01")
                self.piece(w, 3)
                control.until(lambda: self.transfer()["verified_pieces"] == 1)
                self.change(0, "low")
                self.assertFalse((self.dest / self.f.name).exists())
        with self.server():
            row = self.transfer("downloading")
            self.assertEqual(row["verified_pieces"], 1)
            self.assertEqual([f["priority"] for f in row["files"]], ["low", "normal", "high"])
            with self.source(present=0x10) as w:
                w.message(b"\x01")
                for i in (1, 2, 0):
                    self.piece(w, i)
                self.published()

    def test_v2_alignment_and_hybrid_padding(self):
        for hybrid in (False, True):
            with self.subTest(hybrid=hybrid), self.server():
                dest = self.dest / str(hybrid)
                dest.mkdir()
                meta = fixture([([b"a"], b"A"), ([b"b"], b""), ([b"c"], b"tail")], 16384, hybrid)
                self.metadata(meta, pure=not hybrid)
                self.request(PAUSED, "POST", self.body(root=str(dest)))
                files = self.transfer("paused")["files"]
                self.assertEqual(files[-1]["offset"], 16384)
                self.assertEqual(files[0]["priority"], "normal")
                for i, f in enumerate(files[1:-1], 1):
                    self.assertTrue(f["length"] == 0 or f["padding"])
                    self.assertNotIn("priority", f)
                    self.change(i, "high", status=400)
                self.change(len(files) - 1, "high")
                self.action("resume")
                self.transfer("downloading")
                key = hashlib.sha256(bencode(meta[b"info"])).digest()[:20]
                with self.source(flags=16 if hybrid else 0, offer=0xc0, hello=key) as w:
                    w.message(b"\x01")
                    self.piece(w, 1, b"tail")
                    self.piece(w, 0, b"A")
                    self.assertNotIn("priority_version", self.transfer("seeding"))
                self.assertEqual({f.name: f.read_bytes() for f in (dest / "demo").iterdir()},
                                 {"a": b"A", "b": b"", "c": b"tail"})
                self.action("remove")

    def test_paused_magnet_authenticates_metadata_and_waits_for_resume(self):
        with magnets.seed(self.meta, self.data) as peer, self.server():
            result = subprocess.run([control.CLI, "add", "-", self.dest, "--state", self.state, "--connect",
                                     peer, "--download", "--paused"], input=magnets.magnet(self.f.info).encode(),
                                    capture_output=True, timeout=6)
            self.assertEqual(result.returncode, 0, result.stderr)
            row = self.transfer("paused")
            self.assertEqual((row["downloaded"], row["peers"], row["verified_bytes"]), (0, 0, 0))
            self.assertFalse(list(self.dest.iterdir()))
            self.assertEqual(len(list(self.state.glob("*.torrent"))), 1)
            self.cli("priority", self.hash, "1", "high")
            self.cli("resume", self.hash)
            self.published()

    def test_mirror_ranges_follow_priority_and_keep_active_batch(self):
        with listen() as mirror, self.server("--metrics"):
            self.meta.write_bytes(bencode({b"info": self.f.info, b"url-list": http.url(mirror, "/")}))
            self.request(PAUSED, "POST", self.body(web_seed=True))
            self.change(1, "high")
            self.change(0, "low")
            self.action("resume")
            content = self.f.verify(self.f.data)
            # B's leading boundary piece must be fetched in full from A
            # and B. Elevating C during that GET must keep both spans.
            boundary = 2 * self.f.size - len(content["A"])
            ranges = [("A", self.f.size, len(content["A"])), ("B", 0, boundary), ("C", 0, len(content["C"])),
                      ("A", 0, self.f.size), ("B", boundary, len(content["B"]))]
            for k, (name, lo, end) in enumerate(ranges):
                path = f"/{self.f.name}/{name}"
                with http.WebSeed.accept(self, mirror, path=path) as (conn, start, hi):
                    self.assertEqual((start, hi + 1), (lo, end))
                    if k == 0:
                        self.change(2, "high")
                        self.change(1, "low")
                    conn.sendall(http.response(len(content[name]), lo, hi) + content[name][lo:end])
            self.published()
            self.assertEqual(self.transfer()["web_seed_requests"], len(ranges))

    def test_recovery_after_rename_discards_old_policy(self):
        with self.server():
            self.add()
            self.transfer("seeding")
        saved = json.loads(self.manifest.read_bytes())
        saved["transfers"][0].update(mode="download", publishing=True, priorities=[3, 2, 1])
        self.manifest.write_text(json.dumps(saved))
        with self.server():
            self.assertNotIn("priority_version", self.transfer("seeding"))
            self.assertNotIn("priorities", self.saved())

    def test_invalid_saved_policies_never_start(self):
        with self.server():
            self.request(PAUSED, "POST", self.body())
        saved = json.loads(self.manifest.read_bytes())
        for values in ([3], [3, 1, 3, 1], [1, 0, 3], [7, 2, 3], [-1, 2, 3]):
            with self.subTest(values=values):
                saved["transfers"][0]["priorities"] = values
                self.manifest.write_text(json.dumps(saved))
                result = subprocess.run(self.args, capture_output=True, timeout=4)
                self.assertEqual(result.returncode, 1)
                self.assertFalse(result.stdout)
                self.assertFalse(list(self.dest.iterdir()))


if __name__ == "__main__":
    unittest.main()
