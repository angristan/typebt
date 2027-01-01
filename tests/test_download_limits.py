"""Session download pacing over loopback TCP, µTP and HTTP: DAEMON CLI INDEX."""

import hashlib
import select
import sys
import time
import unittest
from pathlib import Path
from struct import pack

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_swarm
import test_swarm_utp
import test_webseed
from lab import BLOCK, PROTOCOL, SEED_ID, Wire, bencode, connect, listen
from pool_peer import FastSource
from test_daemon import DaemonHarness, until
from test_utp import endpoint, offline


class DownloadLimits(DaemonHarness):
    expect = test_swarm.Swarm.expect
    metadata = test_webseed.WebSeed.metadata
    accept = test_webseed.WebSeed.accept
    send = test_webseed.WebSeed.send
    metrics = test_webseed.WebSeed.metrics

    def setUp(self):
        super().setUp()
        self.content = hashlib.shake_256(b"paced").digest(2 * BLOCK + 4096)

    def limit(self, rate):
        limits = self.request("/v1/limits")
        limits["download_kib_s"] = rate
        self.assertEqual(self.request("/v1/limits", "POST", limits), {"ok": True})

    def start(self, name, server=None):
        self.metadata([server] if server else [], size=4 * BLOCK, name=name)
        self.add(mode="download", web_seed=server is not None)
        self.transfer("downloading")
        return self.hash

    def offer(self, peer, name):
        key = self.start(name)
        peer.handshake(bytes.fromhex(key), SEED_ID, True)
        peer.message(b"\x05\x80")
        self.expect(peer, b"\x05\x00", b"\x02")
        return key

    def request_block(self, peer, offset):
        length = min(BLOCK, len(self.content) - offset)
        self.expect(peer, pack("!BIII", 6, 0, offset, length))

    def reply(self, peer, offset):
        peer.message(pack("!BII", 7, 0, offset) + self.content[offset:offset + BLOCK])

    def waiting(self, key, outstanding=0, source="peers"):
        def match():
            row = self.transfer(hash_=key)
            if row.get("download_limited") and row["outstanding"] == outstanding:
                return row

        row = until(match)
        if outstanding:
            self.assertNotEqual(row["heading"], "Download limit")
        else:
            self.assertEqual((row["heading"], row["inspect"]), ("Download limit", source))
        if source == "peers":
            peer, = row["peer_list"]
            self.assertIs(peer.get("download_limited"), True)
        else:
            self.assertEqual(row["web_seed_status"], "Waiting for download credit")
        return row

    def complete(self, key, name):
        row = self.transfer("seeding", key)
        self.assertEqual(row["verified_bytes"], len(self.content))
        self.assertEqual(row["downloaded"], len(self.content))
        self.assertEqual(row["hash_failures"], 0)
        self.assertFalse(row.get("download_limited"))
        self.assertEqual((self.data / name).read_bytes(), self.content)

    def paced_peer(self, peer, name):
        self.limit(1)
        key = self.offer(peer, name)
        before = time.monotonic()
        peer.message(b"\x01")
        self.request_block(peer, 0)
        # Hold the reply: credit must already be spent at request time.
        self.waiting(key, outstanding=1)
        self.metrics(download_limit_bytes_per_second=1024, download_limited_transfers=1)
        self.limit(32)
        self.reply(peer, 0)
        self.request_block(peer, BLOCK)
        # Even at the higher rate, the second block needs half a second.
        self.assertGreaterEqual(time.monotonic() - before, 0.48)
        self.reply(peer, BLOCK)
        self.request_block(peer, 2 * BLOCK)
        self.assertGreaterEqual(time.monotonic() - before, 0.60)
        self.reply(peer, 2 * BLOCK)
        self.complete(key, name)
        self.metrics(download_limit_bytes_per_second=32768, download_limited_transfers=0)

    def test_tcp_whole_blocks(self):
        with self.server("--metrics"), connect(self.peer) as sock:
            self.paced_peer(Wire(sock), "tcp")

    def test_partial_release_reserves_room_before_the_smaller_owner_refills(self):
        half = 32 << 20
        with (self.server("--metrics"), connect(self.peer) as a, connect(self.peer) as b,
              connect(self.peer) as c):
            left, right, large = (FastSource(s, 25) for s in (a, b, c))
            first = left.start(self, "left", half)
            second = right.start(self, "right", half, pieces=2)
            left.hold_first_block()
            until(lambda: self.transfer(hash_=first)["peer_list"][0].get("waiting_for_unchoke"))
            waiting = large.start(self, "large", 2 * half)
            self.assertEqual(large.receive(), b"\x03")
            large.message(b"\x00")
            left.message(b"\x01")
            until(lambda: self.transfer(hash_=first)["outstanding"] == 16)
            right.finish(half)
            until(lambda: self.transfer(hash_=second)["verified_pieces"] == 1)
            self.assertEqual(select.select([b, c], [], [], 3)[0], [c])
            self.assertEqual(large.receive(), b"\x02")
            large.message(b"\x01")
            self.assertFalse(select.select([b, c], [], [], 0.1)[0])
            self.metrics(download_reserved_bytes=half, download_buffer_waiters=1)
            left.finish(half, start=BLOCK)
            self.transfer("seeding", first)
            self.assertEqual(select.select([b, c], [], [], 3)[0], [c])
            large.finish(2 * half)
            self.transfer("seeding", waiting)
            right.finish(half, piece=1)
            self.transfer("seeding", second)
            self.metrics(download_reserved_bytes=0, download_slots=0, download_buffer_waiters=0,
                         downloaded_bytes_total=5 * half, download_preemptions_total=0,
                         download_preempted_bytes_total=0)

    def test_choked_waiter_gets_one_chance_while_smaller_pieces_turn_over(self):
        size = 1 << 20
        with (self.server("--metrics"), connect(self.peer) as a, connect(self.peer) as b,
              connect(self.peer) as c):
            owner, small, waiting = (FastSource(s, 18) for s in (a, b, c))
            first = owner.start(self, "owner", size)
            second = small.start(self, "small", BLOCK, pieces=5)
            owner.hold_first_block()
            until(lambda: self.transfer(hash_=first)["peer_list"][0].get("waiting_for_unchoke"))
            third = waiting.start(self, "waiting", 64 * size)
            self.assertEqual(waiting.receive(), b"\x03")
            waiting.message(b"\x00")
            owner.message(b"\x01")
            until(lambda: self.transfer(hash_=first)["outstanding"] == 16)
            small.finish(BLOCK)
            self.assertEqual(waiting.receive(), b"\x02")
            # The first commit allows a bounded chance to respond. Further
            # commits must not each stall five seconds on the same choke.
            self.assertEqual(select.select([b], [], [], 8)[0], [b])
            for piece in range(1, 5):
                self.assertEqual(select.select([b], [], [], 2)[0], [b])
                small.finish(BLOCK, piece)
            self.transfer("seeding", second)
            waiting.message(b"\x01")
            until(lambda: self.transfer(hash_=third)["peer_list"][0].get("waiting_for_buffer"))
            owner.finish(size, start=BLOCK)
            self.transfer("seeding", first)
            waiting.finish(64 * size)
            self.transfer("seeding", third)
            self.metrics(download_reserved_bytes=0, download_slots=0, download_buffer_waiters=0,
                         downloaded_bytes_total=65 * size + 5 * BLOCK, download_preemptions_total=0)

    def test_choked_source_retains_turn_without_holding_credit(self):
        with (self.server("--metrics"), connect(self.peer) as a, connect(self.peer) as b,
              connect(self.peer) as c):
            self.limit(1)
            x, y, z = (Wire(sock, 6) for sock in (a, b, c))
            first = self.offer(x, "first")
            x.message(b"\x01")
            self.request_block(x, 0)
            self.waiting(first, outstanding=1)
            second = self.offer(y, "second")
            y.message(b"\x01")
            self.waiting(second)
            third = self.offer(z, "third")
            z.message(b"\x01")
            self.waiting(third)
            # Only X and Z can spend while Y is choked. X will enqueue
            # its tail and Z its second block behind Y's original turn.
            y.message(b"\x00")
            until(lambda: not self.transfer(hash_=second).get("download_limited"))
            self.metrics(download_limited_transfers=2)
            self.limit(32)
            self.request_block(x, BLOCK)
            self.request_block(z, 0)
            self.limit(1)
            y.message(b"\x01")
            self.waiting(second)
            self.limit(32)
            ready = select.select([a, b, c], [], [], 3)[0]
            self.assertEqual(ready, [b])
            self.request_block(y, 0)

    def choked_last(self, sock, web, *, blocks=2, received=(0,), corrupt=False, multi=False):
        piece = blocks * BLOCK
        self.content = hashlib.shake_256(b"reclaim").digest(9 * piece)
        if multi:
            info = {b"name": b"reclaim", b"piece length": piece,
                    b"files": [{b"path": [b"head"], b"length": 8 * piece},
                               {b"path": [b"tail"], b"length": piece}],
                    b"pieces": b"".join(hashlib.sha1(self.content[i:i + piece]).digest()
                                        for i in range(0, len(self.content), piece))}
            self.hash = hashlib.sha1(bencode(info)).hexdigest()
            self.meta.write_bytes(bencode({b"info": info, b"url-list": [test_webseed.url(web, "/")]}))
        else:
            self.metadata([web], size=piece, name="reclaim")
        self.add(mode="download", web_seed=True)
        first = self.accept(web, path="/reclaim/head") if multi else self.accept(web)
        with first as (conn, start, end):
            self.assertEqual((start, end + 1), (0, 8 * piece))
            w = Wire(sock, 8)
            w.send(PROTOCOL + bytes(7) + b"\x04" + bytes.fromhex(self.hash) + SEED_ID)
            self.assertTrue(w.read(68)[27] & 4)
            self.expect(w, b"\x0f", b"\x02")
            w.message(b"\x05\x00\x80")
            w.message(b"\x01")
            for n in range(blocks):
                self.expect(w, pack("!BIII", 6, 8, n * BLOCK, BLOCK))
            w.message(b"\x00")
            for n in reversed(range(blocks)):
                pos = 8 * piece + n * BLOCK
                if n in received:
                    data = bytes(BLOCK) if corrupt else self.content[pos:pos + BLOCK]
                    w.message(pack("!BII", 7, 8, n * BLOCK) + data)
                else:
                    w.message(pack("!BIII", 16, 8, n * BLOCK, BLOCK))
            until(lambda: self.transfer()["outstanding"] == 0)
            total = 8 * piece if multi else len(self.content)
            conn.sendall(test_webseed.response(total, start, end) + self.content[:end + 1])
        waiting = until(lambda: (r := self.transfer())["heading"] == "Waiting for unchoke" and r)
        self.assertEqual(waiting["verified_pieces"], 8)
        self.assertIs(waiting["peer_list"][0].get("waiting_for_unchoke"), True)
        self.assertNotIn("waiting_for_buffer", waiting["peer_list"][0])
        self.metrics(download_choked_partials=1, download_buffer_waiters=0)
        self.expect(w, *(pack("!BI", 4, n) for n in range(8)))
        return w, 8 * piece

    def test_ready_mirror_reclaims_last_piece_after_fast_choke(self):
        with self.server("--metrics"), connect(self.peer) as sock, listen() as web:
            _, start = self.choked_last(sock, web)
            self.assertEqual(self.send(web), (start + BLOCK, len(self.content)))
            self.complete(self.hash, "reclaim")
            self.metrics(download_reserved_bytes=0, web_seed_requests_total=2, download_choked_partials=0)

    def test_short_mirror_returns_only_missing_blocks_to_the_peer(self):
        with self.server("--metrics"), connect(self.peer) as sock, listen() as web:
            w, start = self.choked_last(sock, web, blocks=4, received=(1, 3))
            self.assertEqual(self.send(web), (start, start + BLOCK))
            with self.accept(web) as (conn, lo, hi):
                self.assertEqual((lo, hi + 1), (start + 2 * BLOCK, start + 3 * BLOCK))
                self.metrics(download_reserved_bytes=4 * BLOCK, download_slots=1)
                # The peer can resume before the HTTP failure arrives.
                w.message(b"\x01")
                conn.sendall(test_webseed.response(len(self.content), lo, hi) + self.content[lo:lo + 7])
            until(lambda: self.transfer()["web_seed_failures"] == 1)
            self.expect(w, pack("!BIII", 6, 8, 2 * BLOCK, BLOCK))
            w.message(pack("!BII", 7, 8, 2 * BLOCK) + self.content[lo:hi + 1])
            row = self.transfer("seeding")
            self.assertEqual(row["downloaded"], len(self.content) + 7)
            self.assertEqual((self.data / "reclaim").read_bytes(), self.content)
            self.metrics(download_reserved_bytes=0, download_slots=0, web_seed_requests_total=3)

    def test_mixed_mirror_failure_retries_without_blaming_the_mirror(self):
        with self.server("--metrics"), connect(self.peer) as sock, listen() as web:
            _, start = self.choked_last(sock, web, corrupt=True)
            self.assertEqual(self.send(web), (start + BLOCK, len(self.content)))
            until(lambda: self.transfer()["hash_failures"] == 1)
            self.assertFalse((self.data / "reclaim").exists())
            self.assertEqual(self.send(web), (start, len(self.content)))
            row = self.transfer("seeding")
            self.assertEqual((row["hash_failures"], row["web_seed_failures"]), (1, 0))
            self.assertEqual((self.data / "reclaim").read_bytes(), self.content)
            self.metrics(download_reserved_bytes=0, download_slots=0)

    def test_mirror_keeps_the_assembly_after_the_peer_disconnects(self):
        with self.server("--metrics"), connect(self.peer) as sock, listen() as web:
            _, start = self.choked_last(sock, web, blocks=4, received=(0, 3))
            with self.accept(web) as (conn, lo, hi):
                self.assertEqual((lo, hi + 1), (start + BLOCK, start + 3 * BLOCK))
                sock.close()
                until(lambda: self.transfer()["peers"] == 0)
                self.metrics(download_reserved_bytes=4 * BLOCK, download_slots=1)
                conn.sendall(test_webseed.response(len(self.content), lo, hi) + self.content[lo:hi + 1])
            self.complete(self.hash, "reclaim")
            self.metrics(download_reserved_bytes=0, download_slots=0)

    def test_pause_cancels_the_borrowed_buffer_and_resumes_from_disk(self):
        with self.server("--metrics"), connect(self.peer) as sock, listen() as web:
            _, start = self.choked_last(sock, web, blocks=4, received=(0, 3))
            with self.accept(web) as (conn, lo, hi):
                conn.sendall(test_webseed.response(len(self.content), lo, hi) + self.content[lo:lo + BLOCK])
                until(lambda: self.transfer()["web_seed_bytes"] == start + BLOCK)
                self.metrics(download_reserved_bytes=4 * BLOCK, download_slots=1)
                self.action("pause")
                row = self.transfer("paused")
                self.assertEqual(row["peers"], 0)
                self.metrics(download_reserved_bytes=0, download_slots=0, web_seed_ranges=0,
                             download_choked_partials=0, web_seed_failures_total=0)
                self.assertEqual(conn.recv(1), b"")
            self.assertFalse((self.data / "reclaim").exists())
            self.action("resume")
            self.assertEqual(self.send(web), (start, len(self.content)))
            row = self.transfer("seeding")
            self.assertEqual((row["verified_bytes"], row["hash_failures"]), (len(self.content), 0))
            self.assertEqual((self.data / "reclaim").read_bytes(), self.content)
            self.metrics(download_reserved_bytes=0, download_slots=0, web_seed_ranges=0)

    def test_whole_mirror_retries_from_zero_and_preserves_owned_blocks(self):
        with self.server("--metrics"), connect(self.peer) as sock, listen() as web:
            _, start = self.choked_last(sock, web, multi=True)
            self.limit(64)
            payload = self.content[start:]
            header = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(payload)
            with self.accept(web, path="/reclaim/tail") as (conn, lo, hi):
                self.assertEqual((lo, hi + 1), (BLOCK, len(payload)))
                conn.sendall(header + payload)
            with self.accept(web, path="/reclaim/tail") as (conn, lo, hi):
                self.assertEqual((lo, hi + 1), (0, BLOCK))
                self.metrics(download_slots=1, download_reserved_bytes=len(payload))
                # The duplicate prefix is deliberately wrong. Keep the
                # original block and charge for the full HTTP response.
                conn.sendall(header + bytes(BLOCK) + payload[BLOCK:])
            row = self.transfer("seeding")
            self.assertEqual((row["hash_failures"], row["web_seed_failures"]), (0, 0))
            self.assertEqual(row["downloaded"], len(self.content) + BLOCK)
            self.assertEqual((self.data / "reclaim" / "tail").read_bytes(), payload)
            self.assertEqual((self.data / "reclaim" / "head").read_bytes(), self.content[:start])
            self.metrics(download_slots=0, download_reserved_bytes=0, web_seed_requests_total=3)

    def test_whole_mirror_cannot_replace_the_unreserved_prefix(self):
        with self.server("--metrics"), connect(self.peer) as sock, listen() as web:
            w, start = self.choked_last(sock, web)
            with self.accept(web) as (conn, lo, hi):
                self.assertEqual((lo, hi + 1), (start + BLOCK, len(self.content)))
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(self.content))
            until(lambda: self.transfer()["web_seed_failures"] == 1)
            w.message(b"\x01")
            self.expect(w, pack("!BIII", 6, 8, BLOCK, BLOCK))
            w.message(pack("!BII", 7, 8, BLOCK) + self.content[lo:hi + 1])
            self.complete(self.hash, "reclaim")
            self.metrics(download_slots=0, download_reserved_bytes=0, web_seed_requests_total=2)

    def test_truncated_whole_mirror_must_leave_the_final_hole_retryable(self):
        with self.server("--metrics"), connect(self.peer) as sock, listen() as web:
            w, start = self.choked_last(sock, web, received=(1,), multi=True)
            payload = self.content[start:]
            header = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(payload)
            with self.accept(web, path="/reclaim/tail") as (conn, lo, hi):
                self.assertEqual((lo, hi + 1), (0, BLOCK))
                conn.sendall(header)
            with self.accept(web, path="/reclaim/tail") as (conn, lo, hi):
                self.assertEqual((lo, hi + 1), (0, len(payload)))
                conn.sendall(header + payload[:BLOCK])
            until(lambda: self.transfer()["web_seed_failures"] == 1)
            self.assertFalse((self.data / "reclaim").exists())
            w.message(b"\x01")
            self.expect(w, pack("!BIII", 6, 8, 0, BLOCK))
            w.message(pack("!BII", 7, 8, 0) + payload[:BLOCK])
            row = self.transfer("seeding")
            self.assertEqual((row["downloaded"], row["hash_failures"]), (len(self.content) + BLOCK, 0))
            self.assertEqual((self.data / "reclaim" / "tail").read_bytes(), payload)
            self.metrics(download_slots=0, download_reserved_bytes=0, web_seed_requests_total=3)

    def test_peer_takes_only_missing_blocks_from_a_choked_peer(self):
        with self.server("--metrics"), connect(self.peer) as a, connect(self.peer) as b:
            key = self.start("handoff")
            owner, helper = Wire(a, 8), Wire(b, 8)
            for i, peer in enumerate((owner, helper)):
                identity = SEED_ID if i == 0 else b"-PY0001-second000002"
                peer.send(PROTOCOL + bytes(7) + b"\x04" + bytes.fromhex(key) + identity)
                self.assertTrue(peer.read(68)[27] & 4)
                self.expect(peer, b"\x0f", b"\x02")
                peer.message(b"\x0e")
                peer.message(b"\x01")
                if i == 0:
                    for offset in (0, BLOCK, 2 * BLOCK):
                        self.request_block(peer, offset)
            owner.message(b"\x00")
            self.reply(owner, BLOCK)
            for offset in (0, 2 * BLOCK):
                length = min(BLOCK, len(self.content) - offset)
                owner.message(pack("!BIII", 16, 0, offset, length))
            for offset in (0, 2 * BLOCK):
                self.request_block(helper, offset)
                self.reply(helper, offset)
            self.complete(key, "handoff")
            self.metrics(download_reserved_bytes=0, download_slots=0)

    def test_utp_whole_blocks(self):
        with self.server("--metrics", "--utp"), endpoint() as sock:
            self.paced_peer(test_swarm_utp.Peer(sock, self.peer), "utp")

    def test_shared_credit_and_disable_with_requests_outstanding(self):
        with (self.server("--metrics", "--utp"), connect(self.peer) as sock,
              endpoint() as udp, listen() as web):
            self.limit(1)
            tcp = Wire(sock)
            first = self.offer(tcp, "first")
            tcp.message(b"\x01")
            self.request_block(tcp, 0)
            self.waiting(first, outstanding=1)
            utp = test_swarm_utp.Peer(udp, self.peer)
            second = self.offer(utp, "second")
            utp.message(b"\x01")
            self.waiting(second)
            third = self.start("third", web)
            self.waiting(third, source="sources")
            self.metrics(download_limited_transfers=3)
            self.assertFalse(select.select([sock, web], [], [], 0.05)[0])

            self.limit(0)
            # All three channels can issue work before any reply is sent.
            for offset in (BLOCK, 2 * BLOCK):
                self.request_block(tcp, offset)
            for offset in (0, BLOCK, 2 * BLOCK):
                self.request_block(utp, offset)
            self.assertEqual(self.send(web), (0, len(self.content)))
            for peer in (tcp, utp):
                for offset in (0, BLOCK, 2 * BLOCK):
                    self.reply(peer, offset)
            self.complete(first, "first")
            self.complete(second, "second")
            self.complete(third, "third")
            self.metrics(download_limit_bytes_per_second=0, download_limited_transfers=0)

    def test_split_ranges_with_partial_tail(self):
        with self.server("--metrics"), listen() as web:
            self.limit(1)
            key = self.start("web", web)
            self.assertEqual(self.send(web), (0, BLOCK))
            self.waiting(key, source="sources")
            self.metrics(download_limited_transfers=1, web_seed_requests_total=1)
            self.assertFalse(select.select([web], [], [], 0.05)[0])
            self.limit(32)
            self.assertEqual(self.send(web), (BLOCK, 2 * BLOCK))
            self.assertEqual(self.send(web), (2 * BLOCK, len(self.content)))
            self.complete(key, "web")
            self.metrics(web_seed_requests_total=3, download_limited_transfers=0)

    def test_a_paced_mirror_keeps_an_unanswered_peer_request_visible(self):
        with self.server("--metrics"), connect(self.peer) as sock, listen() as web:
            self.content = hashlib.shake_256(b"mixed").digest(9 * BLOCK)
            self.metadata([web], size=BLOCK, name="mixed")
            self.limit(1)
            self.add(mode="download", web_seed=True)
            # The first eight pieces belong to the HTTP batch. Hold the
            # first range open while queuing a peer for the ninth.
            with self.accept(web) as (conn, start, end):
                self.assertEqual((start, end + 1), (0, BLOCK))
                w = Wire(sock)
                w.handshake(bytes.fromhex(self.hash), SEED_ID, True)
                w.message(b"\x05\x00\x80")
                self.expect(w, b"\x05\x00\x00", b"\x02")
                w.message(b"\x01")
                until(lambda: self.transfer()["peer_list"][0].get("download_limited"))
                conn.sendall(test_webseed.response(len(self.content), start, end) + self.content[:BLOCK])
            until(lambda: self.transfer()["web_seed_status"] == "Waiting for download credit")
            self.limit(16)
            self.expect(w, pack("!BIII", 6, 8, 0, BLOCK))
            self.limit(1)
            row = self.waiting(self.hash, outstanding=1, source="sources")
            self.assertEqual((row["inspect"], row["heading"]), ("peers", "Awaiting data"))
            self.assertIn("one requested block", row["reason"])
            self.assertIn("web seed", row["reason"])
            self.assertFalse(row["peer_list"][0].get("download_limited"))
            w.message(pack("!BII", 7, 8, 0) + self.content[8 * BLOCK:])
            until(lambda: self.transfer()["verified_pieces"] == 1)
            self.limit(0)
            self.assertEqual(self.send(web), (BLOCK, 8 * BLOCK))
            self.complete(self.hash, "mixed")

    def whole(self, web):
        with self.accept(web) as (conn, start, end):
            self.assertEqual((start, end + 1), (0, BLOCK))
            header = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(self.content)
            conn.sendall(header + self.content)

    def test_whole_file_only_mirror_paces_the_existing_response(self):
        with self.server("--metrics"), listen() as web:
            self.limit(1)
            key = self.start("whole", web)
            self.whole(web)
            row = self.waiting(key, source="sources")
            self.assertEqual((row["downloaded"], row["web_seed_bytes"]), (BLOCK, BLOCK))
            self.assertFalse((self.data / "whole").exists())
            self.metrics(download_limited_transfers=1, web_seed_requests_total=1, web_seed_ranges=1)
            before = time.monotonic()
            self.limit(32)
            self.complete(key, "whole")
            self.assertGreaterEqual(time.monotonic() - before, 0.58)
            self.metrics(web_seed_requests_total=1, web_seed_failures_total=0,
                         web_seed_ranges=0, download_reserved_bytes=0, download_limited_transfers=0)
            self.assertFalse(select.select([web], [], [], 0.05)[0])

    def test_pause_discards_held_whole_file_response(self):
        with self.server("--metrics"), listen() as web:
            self.limit(1)
            key = self.start("held", web)
            self.whole(web)
            self.waiting(key, source="sources")
            self.action("pause", key)
            self.assertFalse(self.transfer("paused", key).get("download_limited"))
            self.metrics(web_seed_failures_total=0, web_seed_ranges=0,
                         download_reserved_bytes=0, download_limited_transfers=0)
            self.limit(0)
            self.action("resume", key)
            self.assertEqual(self.send(web), (0, len(self.content)))
            row = self.transfer("seeding", key)
            self.assertEqual(row["downloaded"], BLOCK + len(self.content))
            self.assertEqual((self.data / "held").read_bytes(), self.content)

    def test_ignored_range_still_requires_reservation_of_the_entire_file(self):
        with self.server("--metrics"), listen() as first, listen() as second:
            self.content = hashlib.shake_256(b"partial").digest(9 * BLOCK)
            self.metadata([first, second], size=BLOCK, name="partial")
            self.limit(1)
            self.add(mode="download", web_seed=True)
            self.whole(first)
            row = until(lambda: (t := self.transfer())["web_seed_failures"] and t)
            self.assertEqual(row["web_seed_bytes"], 0)
            self.limit(0)
            self.assertEqual(self.send(second), (0, 8 * BLOCK))
            self.assertEqual(self.send(second), (8 * BLOCK, 9 * BLOCK))
            self.complete(self.hash, "partial")
            self.metrics(web_seed_failures_total=1, web_seed_requests_total=3)

    def test_pause_cancels_wait_for_next_range(self):
        with self.server("--metrics"), listen() as web:
            self.limit(1)
            key = self.start("paused", web)
            self.assertEqual(self.send(web), (0, BLOCK))
            self.waiting(key, source="sources")
            self.action("pause", key)
            self.assertFalse(self.transfer("paused", key).get("download_limited"))
            self.metrics(download_limited_transfers=0, download_reserved_bytes=0, web_seed_ranges=0)
            self.limit(0)
            self.assertFalse(select.select([web], [], [], 0.05)[0])
            self.action("resume", key)
            self.assertEqual(self.send(web), (0, len(self.content)))
            row = self.transfer("seeding", key)
            self.assertEqual(row["verified_bytes"], len(self.content))
            self.assertEqual((self.data / "paused").read_bytes(), self.content)


if __name__ == "__main__":
    offline()
    unittest.main()
