"""Loopback uploads from incomplete downloads: test_swarm.py DAEMON CLI INDEX."""

import hashlib
import resource
import signal
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from struct import pack, unpack

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_daemon as control
from lab import BLOCK, LEECH_ID, PROTOCOL, Wire, bencode, connect, listen
from test_trackers import exchange, reply, url
from v2_proof import response, tree
from v2_vectors import fixture


class Swarm(control.DaemonHarness):
    def start(self, kind, *, files=None, pex=False):
        dest = self.data / "incoming"
        dest.mkdir()
        self.identity = self.f.info_hash
        self.final = dest / self.f.name
        self.serial = 0
        if kind != "v1":
            hybrid = kind == "hybrid"
            meta = fixture(files or [([b"demo"], self.f.data)], self.f.size, hybrid=hybrid)
            if hybrid and files is None:
                del meta[b"info"][b"files"]
                meta[b"info"][b"length"] = len(self.f.data)
            info = bencode(meta[b"info"])
            self.meta.write_bytes(bencode(meta))
            digest = hashlib.sha256(info).digest()
            self.v2 = digest[:20]
            self.identity = hashlib.sha1(info).digest() if hybrid else self.v2
            self.hash = self.identity.hex() if hybrid else digest.hex()
            self.final = dest / "demo"
            self.rows = tree(self.f.data)
        self.add(mode="download", root=str(dest), pex=pex)
        self.transfer("downloading")

    def expect(self, wire, *messages):
        # Interest and Allowed Fast grants may be interleaved with replies.
        pending = set(messages)
        while pending:
            try:
                msg = wire.receive()
            except TimeoutError:
                self.fail(f"timed out waiting for {[m[:9] for m in pending]}")
            if msg[0] in (2, 3, 17) and msg not in pending:
                continue
            self.assertTrue(msg in pending, f"unexpected frame {msg[:49]!r}, length {len(msg)}; "
                            f"waiting for {[m[:9] for m in pending]}")
            pending.remove(msg)

    @contextmanager
    def remote(self, *, flags=0, present=0, offer=0, pex=False):
        with connect(self.peer) as sock:
            wire = Wire(sock, 8)
            self.serial += 1
            identity = f"-PY0001-{self.serial:012d}".encode()
            wire.send(PROTOCOL + bytes(5) + bytes([16 if pex else 0, 0, flags]) + self.identity + identity)
            hello = wire.read(68)
            self.assertEqual(hello[:20], PROTOCOL)
            self.assertEqual(hello[28:48], self.v2 if flags & 16 else self.identity)
            if flags & 4:
                self.assertTrue(hello[27] & 4)

            def availability(bits):
                if isinstance(bits, bytes):
                    return b"\x05" + bits
                return b"\x0f" if flags & 4 and not bits else bytes([5, bits])

            wire.message(availability(offer))
            self.expect(wire, availability(present))
            if pex:
                from reference_pex import decode
                initial = wire.receive()
                self.assertEqual(initial[:2], b"\x14\0")
                self.assertEqual(decode(initial[2:])[b"upload_only"], 0)
                wire.message(b"\x14\0" + bencode({b"m": {b"ut_pex": 44}}))
            wire.message(b"\x01" if (any(offer) if isinstance(offer, bytes) else offer) else b"\x02")
            yield wire

    def feed(self, source, index, corrupt=False, *, content=None):
        """Yield after each requested block so the caller can hold back the rest."""
        piece = self.f.pieces[index] if content is None else content
        remaining = set(range(0, len(piece), BLOCK))
        while remaining:
            msg = source.receive()
            if msg[0] in (2, 3, 17):
                continue
            # This peer already owns every piece it offered. A redundant
            # HAVE is observable here before the next piece's requests.
            self.assertEqual(msg[0], 6)
            i, begin, length = unpack("!III", msg[1:])
            self.assertEqual(i, index)
            self.assertIn(begin, remaining)
            remaining.remove(begin)
            data = piece[begin:begin + BLOCK]
            self.assertEqual(length, len(data))
            if corrupt and not remaining:
                data = bytes([data[0] ^ 1]) + data[1:]
            source.message(b"\x07" + msg[1:9] + data)
            yield begin

    def block(self, wire, index, begin, *, reject=False):
        key = pack("!III", index, begin, BLOCK)
        wire.message(b"\x06" + key)
        data = self.f.pieces[index][begin:begin + BLOCK]
        self.expect(wire, b"\x10" + key if reject else b"\x07" + key[:8] + data)

    def proof(self, wire, index, *, reject=False):
        answer = response(self.rows, 0, index * 4, 2, 3)
        header = answer[1:49]
        wire.message(b"\x15" + header)
        self.expect(wire, b"\x17" + header if reject else answer)

    def totals(self, uploaded, downloaded):
        row = self.transfer("downloading")
        self.assertEqual((row["verified_pieces"], row["verified_bytes"]), (1, self.f.size))
        self.assertEqual((row["uploaded"], row["downloaded"]), (uploaded, downloaded))
        self.assertFalse(self.final.exists())

    def exercise(self, kind, flags):
        proofs = kind == "v2" or flags & 16
        rejects = proofs or flags & 4
        with self.server("--metrics"):
            self.start(kind)
            with self.remote(flags=flags) as reader, self.remote(offer=0x40) as source:
                control.until(lambda: self.transfer()["interested"] > 0)
                blocks = self.feed(source, 1)
                first = next(blocks)
                control.until(lambda: self.transfer()["downloaded"] >= BLOCK)
                row = self.transfer()
                self.assertEqual((row["verified_bytes"], row["unchoked"]), (0, 0))
                self.assertEqual(row["upload_state"], "no_pieces")
                self.assertIn("ready to upload", row["reason"])
                self.assertIn(b'typebt_upload_transfers{state="no_pieces"} 1\n', self.request("/metrics"))
                if rejects:
                    self.block(reader, 1, first, reject=True)
                if proofs:
                    self.proof(reader, 1, reject=True)
                list(blocks)
                self.expect(reader, pack("!BI", 4, 1), b"\x01")
                # Piece 1, block 2 straddles the A/B boundary in the v1 fixture.
                self.block(reader, 1, 2 * BLOCK)
                row = self.transfer()
                self.assertEqual((row["seed_read_bytes"], row["cache_hits"]), (0, 1))
                self.assertIsNone(row["io"].get("read_age_ms"), "handoff must not masquerade as a disk read")
                self.assertGreaterEqual(row["io"]["upload_age_ms"], 0)
                self.assertGreaterEqual(row["io"]["request_age_ms"], 0)
                self.assertIn(b"typebt_storage_commit_duration_seconds_count 1\n", self.request("/metrics"))
                self.assertIn(b"typebt_storage_read_duration_seconds_count 0\n", self.request("/metrics"))
                self.assertIn(f"typebt_pool_bytes {self.f.size}\n".encode(), self.request("/metrics"))
                self.assertIn(b"typebt_download_reserved_bytes 0\n", self.request("/metrics"))
                if proofs:
                    self.proof(reader, 1)
                    self.proof(reader, 0, reject=True)
                self.totals(BLOCK, self.f.size)

                # While unchoked, request bytes already in the download buffer.
                # A valid request afterwards also catches unexpected HAVE/data.
                source.message(pack("!BI", 4, 0))
                bad = self.feed(source, 0, corrupt=True)
                offset = next(bad)
                control.until(lambda: self.transfer()["downloaded"] >= self.f.size + BLOCK)
                if rejects:
                    self.block(reader, 0, offset, reject=True)
                self.block(reader, 1, 0)
                list(bad)
                control.until(lambda: self.transfer()["hash_failures"] > 0)
                if rejects:
                    self.block(reader, 0, offset, reject=True)
                self.block(reader, 1, BLOCK)
                self.totals(3 * BLOCK, 2 * self.f.size)
                with self.remote(flags=flags, present=0x40) as late:
                    self.expect(late, b"\x01")
                    self.block(late, 1, 3 * BLOCK)
                self.totals(4 * BLOCK, 2 * self.f.size)

            self.action("pause")
            self.transfer("paused")
            self.assertIn(b"typebt_pool_bytes 0\n", self.request("/metrics"))
            self.action("resume")
            self.transfer("downloading")
            with self.remote(flags=flags, present=0x40) as resumed:
                self.expect(resumed, b"\x01")
                self.block(resumed, 1, 2 * BLOCK)
                if proofs:
                    self.proof(resumed, 1)
                self.assertEqual(self.transfer()["seed_read_bytes"], self.f.size)
                self.assertIsNotNone(self.transfer()["io"]["read_age_ms"])
                self.assertIn(b"typebt_storage_read_duration_seconds_count 1\n", self.request("/metrics"))
                self.assertFalse(self.final.exists())

    def test_reader_keeps_the_same_connection_through_publication(self):
        with self.server():
            self.start("v1", pex=True)
            with self.remote(flags=4, pex=True) as reader, self.remote(offer=0xf0) as source:
                control.until(lambda: self.transfer()["interested"] == 1)
                for index in range(4):
                    list(self.feed(source, index))
                    frames = [pack("!BI", 4, index)]
                    if not index:
                        frames.append(b"\x01")
                    self.expect(reader, *frames)
                self.expect(reader, b"\x03")
                self.expect(reader, b"\x14\0" + bencode({b"m": {}, b"upload_only": 1}))
                self.assertEqual(self.transfer("seeding")["peers"], 1)
                self.assertEqual(source.sock.recv(1), b"")
                self.assertEqual(b"".join((self.final / name).read_bytes() for name, *_ in self.f.files),
                                 self.f.data)
                self.block(reader, 3, 0)
                self.block(reader, 1, 2 * BLOCK)
                self.assertEqual(self.transfer()["uploaded"], 2 * BLOCK)

    def test_complete_source_is_released_once_it_stops_reading(self):
        with self.server():
            self.start("v1")
            with self.remote(offer=0xf0) as source:
                # This source still wants data at the instant we publish.
                for index in range(3):
                    list(self.feed(source, index))
                tail = self.feed(source, 3)
                next(tail)
                source.message(b"\x02")
                self.expect(source, b"\x01", *[
                    pack("!BIII", 6, 3, at, min(BLOCK, len(self.f.pieces[3]) - at))
                    for at in range(BLOCK, len(self.f.pieces[3]), BLOCK)
                ])
                for at in range(BLOCK, len(self.f.pieces[3]), BLOCK):
                    source.message(pack("!BII", 7, 3, at) + self.f.pieces[3][at:at + BLOCK])
                self.expect(source, b"\x03")
                self.assertEqual(self.transfer("seeding")["peers"], 1)
                self.block(source, 1, 0)
                source.message(b"\x03")
                control.until(lambda: self.transfer()["peers"] == 0)
                self.assertEqual(source.sock.recv(1), b"")

    def test_proof_can_switch_copies_when_crossing_a_piece_boundary(self):
        data = self.f.data[:2 * self.f.size]
        files = [([b"a"], data), ([b"b"], data)]
        answer = response(tree(data), 0, 0, 8, 2)
        with self.server():
            self.start("v2", files=files)
            # Only the second piece of A and the first piece of B exist.
            with self.remote(offer=0x60) as source:
                list(self.feed(source, 1))
                list(self.feed(source, 2, content=self.f.pieces[0]))
            control.until(lambda: self.transfer()["verified_pieces"] == 2)
            with self.remote(present=0x60) as reader:
                self.expect(reader, b"\x01")
                for _ in range(2):
                    reader.message(b"\x15" + answer[1:49])
                    self.expect(reader, answer)
                self.block(reader, 0, 0, reject=True)
                self.block(reader, 3, 0, reject=True)
                row = self.transfer()
                self.assertEqual((row["cache_misses"], row["seed_read_bytes"]), (2, len(data)))

    def test_proof_can_use_a_late_copy_without_exposing_other_files(self):
        # A root identifies the file contents, not its first path. The copy
        # lookup must span more than one scheduler turn and a cold cache fill.
        data = self.f.data[:BLOCK + 13]
        files = [([f"f{i:02}".encode()], data) for i in range(66)]
        mask = bytes(8) + b"\x40"
        answer = response(tree(data), 0, 0, 2, 0)
        with self.server("--metrics"):
            self.start("v2", files=files)
            with self.remote(offer=mask, present=bytes(9)) as source:
                list(self.feed(source, 65, content=data))
            control.until(lambda: self.transfer()["verified_pieces"] == 1)
            self.assertIn(b"typebt_pool_bytes 0\n", self.request("/metrics"))
            with self.remote(present=mask, offer=bytes(9)) as reader:
                self.expect(reader, b"\x01")
                reader.message(b"\x15" + answer[1:49])
                self.expect(reader, answer)
                self.block(reader, 0, 0, reject=True)
                reader.message(pack("!BIII", 6, 65, 0, BLOCK))
                self.expect(reader, pack("!BII", 7, 65, 0) + data[:BLOCK])
                self.assertEqual(self.transfer()["seed_read_bytes"], len(data))

    def test_authenticated_hybrid_padding_on_a_cold_stage(self):
        data = self.f.data[:BLOCK + 13]
        files = [([b"a"], data), ([b"b"], b"end")]
        answer = response(tree(data), 0, 0, 2, 0)
        with self.server():
            self.start("hybrid", files=files)
            with self.remote(flags=16, offer=0x80) as source:
                list(self.feed(source, 0, content=data))
            control.until(lambda: self.transfer()["verified_pieces"] == 1)
            with self.remote(flags=16, present=0x80) as reader:
                self.expect(reader, b"\x01")
                reader.message(pack("!BIII", 6, 0, BLOCK, BLOCK))
                self.expect(reader, pack("!BII", 7, 0, BLOCK) + data[BLOCK:] + bytes(BLOCK - 13))
                reader.message(b"\x15" + answer[1:49])
                self.expect(reader, answer)
                self.assertEqual(self.transfer()["downloaded"], len(data))

    @contextmanager
    def full_reservation(self):
        size = 64 << 20
        info = {b"name": b"large", b"length": size, b"piece length": size, b"pieces": b"x" * 20}
        other = self.data / "large.torrent"
        other.write_bytes(bencode({b"info": info}))
        digest = hashlib.sha1(bencode(info)).digest()
        self.add(metadata=str(other), mode="download")
        self.transfer("downloading", digest.hex())
        with connect(self.peer) as sock:
            busy = Wire(sock, 8)
            busy.handshake(digest, LEECH_ID, True)
            self.expect(busy, b"\x05\x00", b"\x02")
            busy.message(b"\x05\x80")
            busy.message(b"\x01")
            self.assertEqual(busy.receive(), pack("!BIII", 6, 0, 0, BLOCK))
            yield
            self.assertIn(f"typebt_download_reserved_bytes {size}\n".encode(), self.request("/metrics"))
            self.action("pause", digest.hex())
            self.assertIn(b"typebt_download_reserved_bytes 0\n", self.request("/metrics"))

    def test_direct_proof_and_payload_drop_descriptors_after_success_and_error(self):
        width = self.f.size
        data = self.f.data
        meta = fixture([([b"demo"], data)], width)
        self.meta.write_bytes(bencode(meta))
        payload = self.data / "demo"
        payload.write_bytes(data)
        digest = hashlib.sha256(bencode(meta[b"info"])).digest()
        self.identity, self.hash, self.serial = digest[:20], digest.hex(), 0
        rows = tree(data)
        with self.server() as proc:
            self.add()
            self.transfer("seeding")
            with self.remote(present=0xf0) as reader:
                self.expect(reader, b"\x01")
                for i in (0, 1):
                    answer = response(rows, 0, i * 4, 2, 3)
                    proof = b"\x15" + answer[1:49]
                    block = pack("!BIII", 6, 2, i * BLOCK, BLOCK)
                    reader.send(pack("!I", len(proof)) + proof + pack("!I", len(block)) + block)
                    start = 2 * width + i * BLOCK
                    self.expect(reader, answer, pack("!BII", 7, 2, i * BLOCK) + data[start:start + BLOCK])
                    self.assertEqual(self.transfer()["seed_read_bytes"], (i + 2) * width)
                    self.assert_no_payload_handles(proc)
                with payload.open("r+b") as out:
                    out.seek(-1, 2)
                    out.write(bytes([data[-1] ^ 1]))
                reader.message(pack("!BIII", 6, 3, 0, BLOCK))
                self.assertEqual(reader.sock.recv(1), b"")
                self.assertIn("piece 3", self.transfer("error")["reason"])
                self.assert_no_payload_handles(proc)

    def test_different_proof_and_block_pieces_each_load_once_under_contention(self):
        # A 64 MiB proof piece exactly fills the space left by a busy
        # download. A request for the final 16 KiB must not evict each
        # incremental step of the Merkle proof.
        width = 64 << 20
        data = bytes(width) + b"x" * BLOCK
        rows = tree(data)
        info = {b"file tree": {b"image": {b"": {b"length": len(data), b"pieces root": rows[-1][0]}}},
                b"meta version": 2, b"name": b"image", b"piece length": width}
        self.meta.write_bytes(bencode({b"info": info, b"piece layers": {rows[-1][0]: b"".join(rows[-2])}}))
        (self.data / "image").write_bytes(data)
        digest = hashlib.sha256(bencode(info)).digest()
        self.identity, self.hash, self.serial = digest[:20], digest.hex(), 0
        answer = response(rows, 0, 0, 2, 12)
        proof, block = b"\x15" + answer[1:49], pack("!BIII", 6, 1, 0, BLOCK)
        with self.server("--metrics"):
            self.add()
            self.transfer("seeding")
            with self.full_reservation(), self.remote(present=0xc0) as reader:
                self.expect(reader, b"\x01")
                reader.send(pack("!I", len(proof)) + proof + pack("!I", len(block)) + block)
                self.expect(reader, answer, pack("!BII", 7, 1, 0) + data[width:])
                row = self.transfer()
                self.assertEqual((row["cache_misses"], row["seed_read_bytes"]), (2, len(data)))

                # Even under a stream of proofs, admit a conflicting block
                # between proofs. Every response is still byte-exact.
                reader.send(2 * (pack("!I", len(proof)) + proof) + pack("!I", len(block)) + block)
                self.expect(reader, answer)
                self.expect(reader, pack("!BII", 7, 1, 0) + data[width:])
                self.expect(reader, answer)
                self.assertEqual(self.transfer()["seed_read_bytes"], 2 * len(data) + width)

    def test_proof_and_block_share_one_fill_with_a_full_download_reservation(self):
        with self.server("--metrics"):
            self.start("v2")
            with self.remote(offer=0x40) as source:
                list(self.feed(source, 1))
            control.until(lambda: self.transfer()["verified_pieces"] == 1)
            with self.full_reservation(), self.remote(present=0x40) as reader:
                self.expect(reader, b"\x01")
                answer = response(self.rows, 0, 4, 2, 3)
                reader.message(b"\x15" + answer[1:49])
                reader.message(pack("!BIII", 6, 1, 0, BLOCK))
                self.expect(reader, answer, pack("!BII", 7, 1, 0) + self.f.pieces[1][:BLOCK])
                row = self.transfer()
                self.assertEqual((row["cache_misses"], row["seed_read_bytes"]), (1, self.f.size))

    @unittest.skipUnless(sys.platform == "linux", "requires Linux prlimit")
    def test_short_piece_write_preserves_committed_data_and_can_resume(self):
        # Inherit Python's ignored SIGXFSZ so the daemon observes the
        # kernel's short write followed by EFBIG. No disk is filled.
        self.assertEqual(signal.getsignal(signal.SIGXFSZ), signal.SIG_IGN)
        with self.server("--metrics", restore_signals=False) as proc:
            self.start("v1")
            stage, = self.final.parent.glob(".typebt-*")
            with self.remote(flags=4) as reader, self.remote(offer=0xc0) as source:
                list(self.feed(source, 0))
                self.expect(reader, pack("!BI", 4, 0), b"\x01")
                self.block(reader, 0, BLOCK)
                ceiling = self.f.size + 13
                old = resource.prlimit(proc.pid, resource.RLIMIT_FSIZE)
                resource.prlimit(proc.pid, resource.RLIMIT_FSIZE, (ceiling, old[1]))
                try:
                    list(self.feed(source, 1))
                    row = self.transfer("error")
                    self.assertEqual((row["verified_pieces"], row["verified_bytes"]), (1, self.f.size))
                    self.assertEqual(row["hash_failures"], 0)
                    self.assertIn("piece 1", row["reason"])
                    self.assertIn("file too large", row["reason"].lower())
                    self.assertEqual(reader.sock.recv(1), b"", "a failed write must never generate HAVE")
                finally:
                    if proc.poll() is None:
                        resource.prlimit(proc.pid, resource.RLIMIT_FSIZE, old)
            self.assert_no_payload_handles(proc)
            self.assertFalse(self.final.exists())
            actual = (stage / self.f.name / "A").read_bytes()
            self.assertEqual(actual, self.f.data[:ceiling] + bytes(len(actual) - ceiling))
            self.assertIn(b"typebt_download_reserved_bytes 0\n", self.request("/metrics"))
            self.assertIn(b"typebt_storage_commit_duration_seconds_count 1\n", self.request("/metrics"))
            self.action("resume")
            self.assertEqual(self.transfer("downloading")["verified_pieces"], 1)
            with self.remote(present=0x80, offer=0x70) as source:
                for piece in (1, 2, 3):
                    list(self.feed(source, piece))
            row = self.transfer("seeding")
            self.assertEqual(row["verified_bytes"], len(self.f.data))
            self.assertEqual(row["downloaded"], len(self.f.data) + self.f.size)
            self.f.verify(b"".join((self.final / f[0]).read_bytes() for f in self.f.files))
            self.assertFalse(stage.exists())

    def test_cold_upload_rechecks_the_whole_staged_piece(self):
        with self.server("--metrics"):
            self.start("v1")
            with self.remote(offer=0x40) as source:
                list(self.feed(source, 1))
            control.until(lambda: self.transfer()["verified_pieces"] == 1)
            self.assertIn(b"typebt_pool_bytes 0\n", self.request("/metrics"))
            stage, = self.final.parent.glob(".typebt-*")
            # Request a block entirely in A after changing the B end of the piece.
            with (stage / self.f.name / "B").open("r+b") as file:
                file.write(bytes([self.f.data[self.f.files[1][1]] ^ 1]))
            with self.remote(present=0x40) as reader:
                self.expect(reader, b"\x01")
                reader.message(pack("!BIII", 6, 1, 0, BLOCK))
                self.assertEqual(reader.sock.recv(1), b"")
            row = self.transfer("error")
            self.assertIn("piece 1", row["reason"])
            self.assertEqual(row["uploaded"], 0)
            self.assertFalse(self.final.exists())
            self.assertIn(b"typebt_pool_bytes 0\n", self.request("/metrics"))
            self.action("recheck")
            self.assertEqual(self.transfer("downloading")["verified_pieces"], 0)

    def test_private_stage_needs_current_tracker_authorization(self):
        with listen() as tracker, self.server():
            self.serial = 0
            info = {**self.f.info, b"private": 1}
            self.identity = hashlib.sha1(bencode(info)).digest()
            self.hash = self.identity.hex()
            self.meta.write_bytes(bencode({b"announce": url(tracker, "private"), b"info": info}))
            dest = self.data / "private"
            dest.mkdir()
            self.add(mode="download", announce=True, root=str(dest))
            with exchange(tracker, self.hash) as (conn, _):
                reply(conn, interval=3600)
            control.until(lambda: self.transfer()["tracker_success"] == 1)
            with self.remote() as reader, self.remote(offer=0x40) as source:
                list(self.feed(source, 1))
                self.expect(reader, pack("!BI", 4, 1), b"\x01")
                self.block(reader, 1, 0)
                self.action("pause")
                self.assertEqual(reader.sock.recv(1), b"")
            with exchange(tracker, self.hash, b"stopped") as (conn, _):
                reply(conn)
            self.action("resume")
            with exchange(tracker, self.hash) as (conn, _):
                self.assertEqual(self.transfer("downloading")["verified_pieces"], 1)
                with connect(self.peer) as denied:
                    denied.sendall(PROTOCOL + bytes(8) + self.identity + bytes(20))
                    self.assertEqual(denied.recv(1), b"")
                reply(conn, 403)
            control.until(lambda: self.transfer()["tracker_failure"] == 1)
            self.assertIn("private tracker", self.transfer()["reason"])
            self.assertEqual(self.transfer()["uploaded"], BLOCK)

    def test_v1_cross_file(self):
        self.exercise("v1", 0)

    def test_fast_cross_file(self):
        self.exercise("v1", 4)

    def test_v2(self):
        self.exercise("v2", 0)

    def test_hybrid_v1(self):
        self.exercise("hybrid", 0)

    def test_hybrid_upgrade(self):
        self.exercise("hybrid", 16)


if __name__ == "__main__":
    unittest.main()
