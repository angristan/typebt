"""Selection, publication, restart, exact wire coverage: test_selection.py DAEMON CLI INDEX."""

import hashlib
import json
import select
import socket
import subprocess
import sys
import unittest
from pathlib import Path
from struct import pack

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_daemon as control
import test_daemon_magnet as magnet
import test_priority as priority
import test_swarm as swarm
import test_swarm_utp as utp
import test_webseed as http
from lab import BLOCK, LEECH_ID, PROTOCOL, SEED_ID, Wire, bencode, check, connect, listen
from v2_vectors import fixture


class Selection(priority.FileHarness):
    expect = swarm.Swarm.expect
    block = swarm.Swarm.block
    remote = swarm.Swarm.remote

    def setUp(self):
        super().setUp()
        self.identity = self.f.info_hash
        self.serial = 0
        self.content = self.f.verify(self.f.data)
        self.final = self.dest / self.f.name

    def choose(self, omit=(0, 2), **changes):
        self.request(priority.PAUSED, "POST", self.body(**changes))
        self.assertTrue(self.transfer("paused")["can_select_files"])
        for index in omit:
            self.change(index, "skip")
        row = self.transfer("paused")
        self.assertEqual(self.page()["selection"], row["selection"])
        return row

    def stage(self):
        stage, = self.dest.glob(".typebt-*")
        return stage

    def manifest_data(self):
        return json.loads(self.manifest.read_bytes())

    def assert_b(self):
        row = self.transfer("sharing")
        self.assertEqual((row["size"], row["pieces"]), (len(self.f.data), 4))
        self.assertEqual((row["verified_bytes"], row["verified_pieces"]), (2 * self.f.size, 2))
        info = row["selection"]
        self.assertRegex(info["id"], "^[a-f0-9]{64}$")
        self.assertEqual(info, dict(id=info["id"], selected_bytes=len(self.content["B"]),
                                    required_bytes=2 * self.f.size, required_pieces=2, skipped_files=2))
        self.assertEqual(row["files"], self.page()["files"])
        self.assertEqual(self.page()["selection"], info)
        for obj in (row, self.page()):
            self.assertNotIn("priority_version", obj)
            self.assertNotIn("can_select_files", obj)
            self.assertEqual([x.get("skipped", False) for x in obj["files"]], [True, False, True])
            self.assertFalse(any("priority" in x for x in obj["files"]))
        self.assertEqual(self.saved()["mode"], "selected")
        self.assertEqual(self.saved()["selection_id"], info["id"])
        self.assertFalse(self.saved()["publishing"])
        self.assertEqual(list(self.final.iterdir()), [self.final / "B"])
        self.assertEqual((self.final / "B").read_bytes(), self.content["B"])
        stage = self.stage()
        self.assertEqual({f.name for f in stage.iterdir()}, {".owner", ".typebt-edge-0"})
        self.assertEqual((stage / ".typebt-edge-0").read_bytes(), self.content["A"][self.f.size:])
        return row

    def finish_b(self):
        self.action("resume")
        self.transfer("downloading")
        with self.source() as source:
            source.message(b"\x01")
            for i in (1, 2):
                self.piece(source, i)
        return self.assert_b()

    def test_skip_restore_all_skipped_and_edit_rollback(self):
        with self.server(killed=True):
            self.cli("add", self.meta, self.dest, "--download", "--paused")
            row = self.transfer("paused")
            self.assertTrue(row["can_select_files"])
            self.assertNotIn("selection", row)
            self.assertIn(b"Resume or recheck locks", self.cli("files", self.hash))
            original = self.page()["priority_version"]
            self.change(0, "skip", role="viewer-token", status=403)
            self.cli("priority", self.hash, "0", "skip", "--version", original)
            self.change(0, "low", version=original, status=409)
            self.change(0, "skip")
            self.assertIn(b'0\tskip\t98317\t"A"', self.cli("files", self.hash, "--viewer"))
            self.change(0, "normal")
            self.assertNotIn("selection", self.page())
            self.assertNotIn("selection_id", self.saved())
            self.assertNotIn("priorities", self.saved())
            self.change(0, "skip")
            self.change(2, "skip")
            chosen = self.page()
            self.assertEqual(self.saved()["priorities"], [4, 2, 4])
            self.assertEqual(chosen["selection"]["id"], self.saved()["selection_id"])
            self.change(1, "skip", status=400)
            self.assertEqual(chosen, self.page())
            old = self.manifest.rename(self.state / "before")
            self.manifest.mkdir()
            try:
                self.change(2, "high", status=503)
                for action in ("resume", "recheck"):
                    self.action(action, status=503)
                self.assertEqual(self.page(), chosen)
                self.assertTrue(self.transfer("paused")["can_select_files"])
            finally:
                self.manifest.rmdir()
                old.rename(self.manifest)
            self.change(1, "low")
            self.assertEqual(self.saved()["selection_id"], chosen["selection"]["id"])
            self.assertEqual(self.saved()["priorities"], [4, 1, 4])
            self.assertFalse(list(self.dest.iterdir()))
        with self.server(killed=True):
            row = self.transfer("paused")
            self.assertEqual(row["selection"], chosen["selection"])
            self.assertTrue(self.page()["can_select_files"])
            self.assertFalse(list(self.dest.iterdir()))
            self.action("recheck")
            locked = self.transfer("paused")
            self.assertNotIn("can_select_files", locked)
            self.assertNotEqual(row["priority_version"], locked["priority_version"])
            self.change(1, "normal", version=row["priority_version"], status=409)
            self.assertTrue(self.saved()["paused"])
            self.assertNotIn("choosing", self.saved())
            self.assertFalse(self.final.exists())
            self.assertTrue(self.stage().is_dir())
        with self.server():
            row = self.transfer("paused")
            self.assertNotIn("can_select_files", self.page())
            self.change(2, "low", status=409)
            self.change(1, "skip", status=409)
            self.change(1, "normal")
            self.assertEqual(self.page()["selection"], row["selection"])
            self.assertEqual(self.saved()["priorities"], [4, 2, 4])

    def test_conditional_activation_cannot_commit_a_stale_or_reimported_choice(self):
        with self.server():
            first = self.choose()["priority_version"]
            self.change(0, "normal")
            edited = self.page()["priority_version"]
            for action in ("resume", "recheck", "pause", "remove"):
                for bad in ({}, {"version": ""}, {"version": "A" * 16}, {"version": 1}):
                    self.action(action, body=bad, status=400)
                self.action(action, body={"version": edited}, role="viewer-token", status=403)
                self.action(action, body={"version": first}, status=409)
                self.cli(action, self.hash, "--version", first, status=1)
            self.assertTrue(self.saved()["choosing"])
            self.assertFalse(list(self.dest.iterdir()))
            self.action("remove")
            fresh = self.choose(omit=(2,))["priority_version"]
            self.action("recheck", body={"version": edited}, status=409)
            self.assertTrue(self.transfer("paused")["can_select_files"])
            self.assertFalse(list(self.dest.iterdir()))
            self.cli("recheck", self.hash, "--version", fresh)
            locked = self.transfer("paused")
            self.assertNotIn("can_select_files", locked)
            self.action("resume", body={"version": fresh}, status=409)
            self.cli("resume", self.hash, "--version", locked["priority_version"])
            self.transfer("downloading")

    def test_old_seed_and_locked_download_cannot_activate_a_replacement_import(self):
        with self.server():
            self.add()
            seed = self.transfer("seeding")
            self.assertNotIn("priority_version", seed)
            self.cli("pause", self.hash, "--version", seed["action_version"])
            self.cli("remove", self.hash, "--version", self.transfer("paused")["action_version"])
            self.choose()
            self.action("recheck")
            old = self.transfer("paused")
            self.assertNotIn("can_select_files", old)
            self.assertEqual(old["action_version"], old["priority_version"])
            self.action("remove")
            fresh = self.dest / "new"
            fresh.mkdir()
            row = self.choose((0,), root=str(fresh))
            for stale in (seed, old):
                for action in ("resume", "recheck", "remove", "pause"):
                    self.action(action, body={"version": stale["action_version"]}, status=409)
            self.assertTrue(self.saved()["choosing"])
            self.assertEqual(row["selection"], self.transfer("paused")["selection"])
            self.assertFalse(list(fresh.iterdir()))

    def test_skipped_grants_cannot_displace_the_only_usable_allowed_fast_piece(self):
        info = {b"files": [{b"length": 32, b"path": [b"unused"]}, {b"length": 1, b"path": [b"tail"]}],
                b"name": b"grant", b"piece length": 1,
                b"pieces": hashlib.sha1(b"a").digest() * 32 + hashlib.sha1(b"z").digest()}
        with self.server():
            self.metadata({b"info": info})
            row = self.choose((0,))
            self.action("resume", body={"version": row["priority_version"]})
            self.transfer("downloading")
            with connect(self.peer) as sock:
                w = Wire(sock, timeout=4)
                w.send(PROTOCOL + bytes(7) + b"\x04" + bytes.fromhex(self.hash) + SEED_ID)
                self.assertEqual(w.read(68)[28:48], bytes.fromhex(self.hash))
                w.message(b"\x0e")
                self.assertEqual(w.receive(), b"\x0f")
                self.assertEqual(w.receive(), b"\x02")
                for index in range(33):
                    w.message(pack("!BI", 13, index))
                    w.message(pack("!BI", 17, index))
                self.piece(w, 32, b"z")
            self.assertEqual(self.transfer("sharing")["verified_bytes"], 1)

    def test_fast_uploads_and_exact_bits_across_crash_and_publication(self):
        with self.server("--metrics", killed=True):
            row = self.choose()
            self.action("resume")
            live = self.transfer("downloading")
            self.assertNotEqual(row["priority_version"], live["priority_version"])
            self.change(2, "low", status=409)
            self.change(1, "low")
            with self.source(flags=4) as source:
                # The two unneeded pieces stay ineligible even as legal
                # suggestions and grants from a Fast peer while choked.
                for i in (0, 3):
                    source.message(pack("!BI", 13, i))
                    source.message(pack("!BI", 17, i))
                self.assertFalse(select.select([source.sock], [], [], 0.1)[0])
                source.message(pack("!BI", 17, 1))
                self.piece(source, 1)
                control.until(lambda: self.transfer()["verified_pieces"] == 1)
            self.assertFalse(self.final.exists())
            self.assertEqual(self.transfer()["downloaded"], self.f.size)
        with self.server("--metrics", "--trust-stat") as proc:
            row = self.transfer("downloading")
            self.assertEqual(row["verified_pieces"], 1)
            self.assertNotIn("can_select_files", row)
            self.change(1, "high")
            self.assertEqual(self.page()["selection"], row["selection"])
            with self.remote(flags=4, present=0x40) as reader:
                self.expect(reader, b"\x01")
                self.block(reader, 0, 0, reject=True)
                self.block(reader, 1, 0)
                self.block(reader, 2, 0, reject=True)
                with self.source(present=0x40) as source:
                    source.message(b"\x01")
                    self.piece(source, 2)
                    self.expect(reader, pack("!BI", 4, 2), b"\x03")
                    self.assertEqual(source.sock.recv(1), b"")
                post = self.assert_b()
                self.assertEqual(post["peers"], 1)
                self.assertEqual(post["downloaded"], self.f.size)
                self.block(reader, 2, 0)
                self.block(reader, 1, BLOCK)
                self.block(reader, 3, 0, reject=True)
            self.assert_no_payload_handles(proc)
            metrics = self.request("/metrics")
            self.assertIn(b'typebt_transfers{state="sharing"} 1\n', metrics)
            self.assertIn(b'typebt_transfers{state="seeding"} 0\n', metrics)
            self.assertIn(b"typebt_download_reserved_bytes 0\n", metrics)
            self.assertIn(b"131072/131072 required bytes", self.cli("status", "--viewer"))
            self.assertIn(b"98291 of 229383 bytes selected", self.cli("status"))
            self.assertIn(b'0\tskip\t98317\t"A"', self.cli("files", self.hash))
            self.cli("priority", self.hash, "1", "high", status=1)
            self.action("pause")
            self.action("resume")
            self.assert_b()
            self.assertFalse(list(self.state.glob("*.tbv")))
        with self.server("--trust-stat"):
            row = self.assert_b()
            self.assertNotIn("reused_bytes", row)
            self.assertEqual(row["read_bytes"], 2 * self.f.size)
            with self.remote(flags=4, present=0x60) as reader:
                self.expect(reader, b"\x01")
                self.block(reader, 0, 0, reject=True)
                self.block(reader, 1, 0)
                self.block(reader, 2, 0)
            self.assertEqual(self.transfer()["seed_read_bytes"], 2 * self.f.size)
            self.action("remove")
            self.assertTrue((self.final / "B").is_file())
            self.assertTrue((self.stage() / ".typebt-edge-0").is_file())

    def test_interrupted_rename_verifies_both_roots_and_never_adopts_another_destination(self):
        with self.server(killed=True):
            self.choose()
            self.finish_b()
        saved = self.manifest_data()
        saved["transfers"][0].update(mode="download", publishing=True)
        stage = self.stage()
        # Reconstruct the durable manifest on either side of the exclusive rename.
        self.manifest.write_text(json.dumps(saved))
        with self.server("--trust-stat", killed=True):
            row = self.assert_b()
            self.assertEqual(row["read_bytes"], 2 * self.f.size)
            self.assertFalse(list(self.state.glob("*.tbv")))
        self.final.rename(stage / self.f.name)
        self.manifest.write_text(json.dumps(saved))
        self.final.mkdir()
        (self.final / "B").write_bytes(self.content["B"])
        with self.server("--trust-stat"):
            row = self.transfer("error")
            self.assertIn("recover publication", row["reason"])
            self.assertTrue(self.saved()["publishing"])
            self.assertTrue((stage / self.f.name).is_dir())
            self.assertEqual((self.final / "B").read_bytes(), self.content["B"])
            self.final.rename(self.dest / "foreign")
            self.action("recheck")
            row = self.assert_b()
            self.assertGreaterEqual(row["read_bytes"], 4 * self.f.size)
            self.assertEqual((self.dest / "foreign/B").read_bytes(), self.content["B"])

    def test_corrupt_boundary_never_reuses_a_checkpoint_or_overwrites_a_published_leaf(self):
        with self.server():
            self.choose()
            self.finish_b()
        stage = self.stage()
        edge = stage / ".typebt-edge-0"
        original = edge.read_bytes()
        with edge.open("r+b") as f:
            f.write(b"!")
        with self.server("--trust-stat"):
            row = self.transfer("error")
            self.assertNotIn("priority_version", row)
            self.assertNotIn("can_select_files", row)
            self.assertFalse(list(self.state.glob("*.tbv")))
            self.assertEqual((self.final / "B").read_bytes(), self.content["B"])
            self.assertEqual(self.saved()["mode"], "selected")
            with edge.open("r+b") as f:
                f.write(original)
            self.action("recheck")
            self.assert_b()
            self.action("pause")
            (self.final / "C").write_bytes(b"untouched")
            self.action("resume")
            self.transfer("error")
            self.assertEqual((self.final / "C").read_bytes(), b"untouched")
            self.action("remove")
            self.assertTrue((self.final / "C").exists())

    def test_marker_and_stage_must_match_an_existing_selection(self):
        with self.server(killed=True):
            self.choose()
            self.action("resume")
            self.transfer("downloading")
            self.action("pause")
            self.action("remove")
            original = {p.name: p.read_bytes() for p in self.stage().iterdir() if p.is_file()}
            self.choose(omit=(1,))
            self.action("resume")
            self.assertIn("same file selection", self.transfer("error")["reason"])
            self.assertEqual(original, {p.name: p.read_bytes() for p in self.stage().iterdir() if p.is_file()})
            self.assertFalse(self.final.exists())
            self.action("remove")
            self.choose()
            self.finish_b()

    def test_legacy_paused_is_locked_and_invalid_manifests_stop_before_network(self):
        with self.server():
            self.request(priority.PAUSED, "POST", self.body())
        saved = self.manifest_data()
        self.assertEqual(saved["version"], 3)
        legacy = self.saved()
        legacy.pop("choosing")
        legacy["priorities"] = [1, 2, 3]
        self.manifest.write_text(json.dumps(dict(version=1, transfers=[legacy])))
        with self.server():
            row = self.transfer("paused")
            self.assertNotIn("can_select_files", row)
            self.change(1, "skip", status=409)
            self.change(2, "normal")
            self.assertEqual(self.manifest_data()["version"], 1)
        self.manifest.write_text(json.dumps(saved))
        with self.server():
            self.change(0, "skip")
        entry = self.saved()
        forged = [dict(entry, selection_id="0" * 64), dict(entry, selection_id=""),
                  dict(entry, priorities=[4, 4, 4]), dict(entry, priorities=[2, 4, 2]),
                  dict(entry, choosing=True, paused=False), dict(entry, publishing=True),
                  dict(entry, mode="selected", choosing=True), dict(entry, mode="seed", choosing=False),
                  dict(entry, mode="selected", priorities=[], choosing=False, selection_id="")]
        with listen() as listener:
            for version, bad in [(3, x) for x in forged] + [(1, entry), (4, entry)]:
                with self.subTest(version=version, policy=bad):
                    record = dict(bad, connect=magnet.endpoint(listener))
                    raw = json.dumps(dict(version=version, transfers=[record]))
                    self.manifest.write_text(raw)
                    result = subprocess.run(self.args, capture_output=True, timeout=4)
                    self.assertEqual(result.returncode, 1)
                    self.assertFalse(result.stdout)
                    self.assertEqual(self.manifest.read_text(), raw)
                    self.assertFalse(select.select([listener], [], [], 0)[0])
                    self.assertFalse(list(self.dest.iterdir()))

    @unittest.skipUnless(sys.platform == "linux", "Linux interface binding")
    def test_selection_preserves_the_pin_in_both_upgrade_orders(self):
        for first in (True, False):
            with self.subTest(pin_first=first):
                if self.manifest.exists():
                    self.manifest.unlink()
                with self.server(*(["--interface", "lo"] if first else [])):
                    self.choose()
                    self.assertEqual(self.manifest_data()["version"], 4 if first else 3)
                with self.server("--interface", "lo"):
                    self.assertTrue(self.transfer("paused")["can_select_files"])
                    self.assertEqual(self.manifest_data()["version"], 4)
                with self.server():
                    self.assertEqual(self.request()["interface_status"], "bound")
                    self.assertEqual(self.page()["selection"]["skipped_files"], 2)
                    self.action("remove")
                    self.assertEqual(self.manifest_data()["version"], 4)

    def test_web_seed_uses_only_required_ranges(self):
        with listen() as server, self.server():
            self.metadata({b"info": self.f.info, b"url-list": http.url(server, "/")})
            self.choose(web_seed=True)
            self.action("resume")
            split = 2 * self.f.size - len(self.content["A"])
            for name, lo, end in (("A", self.f.size, len(self.content["A"])),
                                  ("B", 0, split), ("B", split, len(self.content["B"]))):
                with http.WebSeed.accept(self, server, path=f"/{self.f.name}/{name}") as (sock, start, hi):
                    self.assertEqual((start, hi + 1), (lo, end))
                    sock.sendall(http.response(len(self.content[name]), lo, hi) + self.content[name][lo:end])
            row = self.assert_b()
            self.assertEqual(row["web_seed_bytes"], row["verified_bytes"])
            self.assertEqual(row["web_seed_requests"], 3)
            self.assertFalse(self.saved()["web_seed"])
            self.assertFalse(select.select([server], [], [], 0.1)[0])

    def test_paused_magnet_then_selected_download(self):
        with magnet.seed(self.meta, self.data) as peer, self.server():
            self.choose(metadata=magnet.magnet(self.f.info), connect=peer)
            self.assertFalse(list(self.dest.iterdir()))
            self.action("resume")
            self.assertEqual(self.assert_b()["downloaded"], 2 * self.f.size)

    def test_v2_and_hybrid_skip_aligned_files_but_keep_empty_leaves(self):
        for hybrid in (False, True):
            with self.subTest(hybrid=hybrid):
                base = self.dest / str(hybrid)
                base.mkdir()
                meta = fixture([([b"a"], b"A"), ([b"b"], b""), ([b"c"], b"tail")], BLOCK, hybrid)
                self.metadata(meta, pure=not hybrid)
                with self.server(killed=True):
                    row = self.choose(omit=(0,), root=str(base))
                    for i in range(1, len(row["files"]) - 1):
                        self.change(i, "skip", status=400)
                    self.assertEqual(row["selection"]["required_bytes"], 4)
                    self.action("resume")
                    self.transfer("downloading")
                    key = hashlib.sha256(bencode(meta[b"info"])).digest()[:20]
                    with self.source(flags=16 if hybrid else 0, offer=0xc0, hello=key) as w:
                        w.message(b"\x01")
                        self.piece(w, 1, b"tail")
                    self.transfer("sharing")
                with self.server("--trust-stat"):
                    row = self.transfer("sharing")
                    self.assertEqual(row["verified_bytes"], 4)
                    self.assertEqual({f.name: f.read_bytes() for f in (base / "demo").iterdir()},
                                     {"b": b"", "c": b"tail"})
                    stage, = base.glob(".typebt-*")
                    self.assertEqual(list(stage.iterdir()), [stage / ".owner"])
                    self.action("remove")

    def test_paged_verification_skips_a_long_gap_after_restart(self):
        info = {b"files": [{b"length": 32768, b"path": [b"unused"]}, {b"length": 1, b"path": [b"tail"]}],
                b"name": b"gap", b"piece length": 1,
                b"pieces": hashlib.sha1(b"a").digest() * 32768 + hashlib.sha1(b"z").digest()}
        with listen() as mirror, self.server(killed=True):
            self.metadata({b"info": info, b"url-list": http.url(mirror, "/")})
            self.choose((0,), web_seed=True)
            self.action("resume")
            with http.WebSeed.accept(self, mirror, path="/gap/tail") as (sock, start, end):
                self.assertEqual((start, end), (0, 0))
                sock.sendall(http.response(1, 0, 0) + b"z")
            self.transfer("sharing")
        with self.server("--trust-stat"):
            row = self.transfer("sharing")
            self.assertEqual((row["verified_bytes"], row["read_bytes"], row["verified_pieces"]), (1, 1, 1))
            self.assertEqual((row["pieces"], row["selection"]["required_pieces"]), (32769, 1))
            self.assertEqual(list((self.dest / "gap").iterdir()), [self.dest / "gap/tail"])
            with connect(self.peer) as sock:
                wire = Wire(sock)
                wire.handshake(bytes.fromhex(self.hash), LEECH_ID, True)
                self.assertEqual(wire.receive(), b"\x05" + bytes(4096) + b"\x80")
                wire.message(b"\x02")
                self.assertEqual(wire.receive(), b"\x01")
                wire.message(pack("!BIII", 6, 32768, 0, 1))
                self.assertEqual(wire.receive(), pack("!BII", 7, 32768, 0) + b"z")

    def test_utp_selection_preserves_partial_bits_and_boundary_uploads(self):
        with self.server("--utp", killed=True), utp.endpoint() as sock:
            self.choose()
            self.action("resume")
            self.transfer("downloading")
            peer = utp.Peer(sock, self.peer)
            peer.handshake(self.f.info_hash, SEED_ID, True)
            peer.message(b"\x05\xf0")
            self.assertEqual(peer.receive(), b"\x05\x00")
            self.assertEqual(peer.receive(), b"\x02")
            peer.message(b"\x01")
            self.piece(peer, 1)
            self.piece(peer, 2)
            self.assert_b()
        with self.server("--utp"), utp.endpoint() as sock:
            self.assert_b()
            reader = utp.Peer(sock, self.peer)
            reader.handshake(self.f.info_hash, LEECH_ID, True)
            self.assertEqual(reader.receive(), b"\x05\x60")
            reader.message(b"\x02")
            self.expect(reader, b"\x01")
            self.block(reader, 1, 0)
            self.block(reader, 2, BLOCK)


if __name__ == "__main__":
    check(Path.cwd() == Path("/workspace") and socket.if_nameindex() == [(1, "lo")],
          "requires offline Dogrun with private loopback")
    unittest.main()
