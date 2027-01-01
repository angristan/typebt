"""Loopback BEP 19 tests with scripted, independently framed HTTP ranges."""

import hashlib
import json
import re
import select
import socket
import struct
import subprocess
import sys
import unittest
from contextlib import ExitStack, contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lab import HOST, LEECH_ID, Wire, bencode, connect, listen
from test_daemon import CLI, DaemonHarness, until


def url(server, path="/files?key=do-not-log"):
    host = "[::1]" if server.family == socket.AF_INET6 else HOST
    return f"http://{host}:{server.getsockname()[1]}{path}".encode()


def response(total, lo, hi, *, status=b"206 Partial Content", extra=b""):
    return (b"HTTP/1.1 " + status + b"\r\nContent-Length: %d\r\n" % (hi - lo + 1)
            + b"Content-Range: bytes %d-%d/%d\r\n" % (lo, hi, total)
            + extra + b"Connection: close\r\n\r\n")


class WebSeed(DaemonHarness):
    def setUp(self):
        super().setUp()
        self.content = hashlib.shake_256(b"webseed").digest(5 * 16384 + 93)
        self.dest = self.data / "example"

    def metadata(self, servers, *, content=None, size=16384, private=False, name="example", url_for=url):
        payload = self.content if content is None else content
        info = {b"name": name.encode(), b"piece length": size, b"length": len(payload),
                b"pieces": b"".join(hashlib.sha1(payload[i:i + size]).digest()
                                    for i in range(0, len(payload), size))}
        if private:
            info[b"private"] = 1
        self.hash = hashlib.sha1(bencode(info)).hexdigest()
        self.meta.write_bytes(bencode({b"info": info, b"announce": b"http://127.0.0.1:1/announce",
                                      b"url-list": [url_for(server) for server in servers]}))

    @contextmanager
    def accept(self, server, *, path="/files?key=do-not-log", timeout=4):
        self.assertTrue(select.select([server], [], [], timeout)[0], "no HTTP request")
        sock, _ = server.accept()
        with sock:
            sock.settimeout(3)
            raw = b""
            while b"\r\n\r\n" not in raw:
                chunk = sock.recv(16384)
                self.assertTrue(chunk)
                raw += chunk
                self.assertLessEqual(len(raw), 9000)
            first, *headers = raw[:-4].decode("ascii").split("\r\n")
            self.assertEqual(first, f"GET {path} HTTP/1.1")
            fields = dict(line.split(": ", 1) for line in headers)
            self.assertEqual(len(fields), len(headers))
            self.assertEqual(set(fields), {"Range", "Host", "Accept-Encoding", "Connection"})
            self.assertEqual(fields["Host"], url(server, "").decode()[7:])
            self.assertEqual(fields["Accept-Encoding"], "identity")
            self.assertEqual(fields["Connection"], "close")
            match = re.fullmatch(r"bytes=(\d+)-(\d+)", fields["Range"])
            self.assertIsNotNone(match)
            lo, hi = map(int, match.groups())
            self.assertLessEqual(lo, hi)
            yield sock, lo, hi

    def send(self, server, payload=None):
        data = self.content if payload is None else payload
        with self.accept(server) as (conn, lo, hi):
            self.assertLess(hi, len(data))
            conn.sendall(response(len(data), lo, hi) + data[lo:hi + 1])
            return lo, hi + 1

    def metrics(self, **expected):
        body = self.request("/metrics")
        self.assertNotIn(b"do-not-log", body)
        for key, value in expected.items():
            self.assertIn(f"\ntypebt_{key} {value}\n".encode(), body)

    def test_explicit_download_only_public_opt_in(self):
        with listen() as server, self.server():
            self.metadata([server], private=True)
            self.add(400, mode="download", announce=True, web_seed=True)
            self.metadata([])
            self.add(400, mode="download", web_seed=True)
            self.metadata([server])
            self.add(400, web_seed=True)
            self.add(mode="download")
            self.assertFalse(self.transfer("downloading").get("web_seed"))
            self.assertFalse(select.select([server], [], [], 0.2)[0])
            self.action("remove")
            self.assertEqual(self.request()["transfers"], [])

    def test_wrong_range_redirect_short_body_and_oversized_head_fail_over(self):
        with ExitStack() as stack:
            servers = [stack.enter_context(listen()) for _ in range(5)]
            redirect = stack.enter_context(listen())
            stack.enter_context(self.server("--metrics"))
            self.metadata(servers)
            self.add(mode="download", web_seed=True)
            n = len(self.content)
            failures = [
                response(n + 1, 0, n - 1),
                b"HTTP/1.1 302 Found\r\nLocation: " + url(redirect) + b"\r\nContent-Length: 0\r\n\r\n",
                response(n, 0, n - 1) + self.content[:123],
                b"HTTP/1.1 206 Partial Content\r\nX: " + b"a" * 16385,
            ]
            for bad, reply in zip(servers[:-1], failures, strict=True):
                with self.accept(bad) as (conn, lo, hi):
                    self.assertEqual((lo, hi), (0, n - 1))
                    conn.sendall(reply)
                self.assertFalse(self.dest.exists())
            self.assertEqual(self.send(servers[-1]), (0, n))
            t = self.transfer("seeding")
            self.assertEqual(t["web_seed_mirrors"], 5)
            self.assertEqual(t["web_seed_https"], 0)
            self.assertEqual(t["web_seed_status"], "Download complete")
            self.assertEqual(t["web_seed_failures"], 4)
            self.assertEqual(t["hash_failures"], 0)
            self.assertEqual(t["web_seed_bytes"], n + 123)
            self.assertEqual(t["downloaded"], n + 123)
            self.assertEqual(self.dest.read_bytes(), self.content)
            self.assertNotIn("do-not-log", json.dumps(self.request(role="viewer-token")))
            self.assertFalse(select.select([redirect], [], [], 0)[0])
            self.action("remove")
            self.metrics(web_seed_ranges=0, web_seed_requests_total=5, web_seed_failures_total=4,
                         web_seed_bytes_total=n + 123, download_reserved_bytes=0, download_slots=0)

    def test_corrupt_mirror_only_missing_pieces_are_retried(self):
        with listen() as corrupt, listen() as good, self.server("--metrics"):
            self.metadata([corrupt, good])
            self.add(mode="download", web_seed=True)
            broken = bytearray(self.content)
            broken[1] ^= 1
            broken[3 * 16384] ^= 1
            self.send(corrupt, broken)
            self.assertEqual(self.send(good), (0, 16384))
            self.assertFalse(self.dest.exists())
            self.assertEqual(self.send(good), (3 * 16384, 4 * 16384))
            t = self.transfer("seeding")
            self.assertEqual(t["hash_failures"], 2)
            self.assertEqual(t["web_seed_failures"], 1)
            self.assertEqual(t["verified_bytes"], len(self.content))
            self.assertEqual(t["web_seed_bytes"], len(self.content) + 2 * 16384)
            self.assertEqual(self.dest.read_bytes(), self.content)
            self.metrics(corrupt_pieces_total=2, web_seed_failures_total=1, download_slots=0)

    def test_committed_web_pieces_are_shared_while_the_next_range_is_pending(self):
        size = 16384
        self.content = hashlib.shake_256(b"web to swarm").digest(9 * size)
        with listen() as server, self.server("--metrics"):
            self.metadata([server])
            self.add(mode="download", web_seed=True)
            with self.accept(server) as (conn, lo, hi), connect(self.peer) as peer:
                self.assertEqual((lo, hi + 1), (0, 8 * size))
                wire = Wire(peer, 6)
                wire.handshake(bytes.fromhex(self.hash), LEECH_ID, True)
                self.assertEqual((wire.receive(), wire.receive()), (b"\x05\x00\x00", b"\x02"))
                wire.message(b"\x02")
                until(lambda: self.transfer()["interested"] == 1)
                conn.sendall(response(len(self.content), lo, hi) + self.content[:hi + 1])
                expected = [struct.pack("!BI", 4, i) for i in range(8)] + [b"\x01"]
                self.assertCountEqual([wire.receive() for _ in expected], expected)
                with self.accept(server) as (_, start, _):
                    self.assertEqual(start, 8 * size)
                    wire.message(struct.pack("!BIII", 6, 4, 0, size))
                    self.assertEqual(wire.receive(), struct.pack("!BII", 7, 4, 0) + self.content[4 * size:5 * size])
                    row = self.transfer("downloading")
                    self.assertEqual((row["uploaded"], row["seed_read_bytes"]), (size, 0))
                    self.assertFalse(self.dest.exists())
                    self.action("pause")
            self.metrics(download_slots=0, pool_bytes=0)

    def test_full_mirror_failure_is_recoverable_without_publication(self):
        with listen() as server, self.server("--metrics"):
            self.metadata([server])
            self.add(mode="download", web_seed=True)
            self.send(server, bytes(len(self.content)))
            until(lambda: self.transfer()["web_seed_status"] == "All mirrors failed verification")
            until(lambda: self.transfer()["hash_failures"] == 6)
            self.assertFalse(self.dest.exists())
            self.assertEqual(self.transfer()["verified_bytes"], 0)
            self.metrics(web_seed_ranges=0, web_seed_failures_total=1, download_reserved_bytes=0)
            self.assertFalse(select.select([server], [], [], 0.15)[0])
            self.action("recheck")
            self.send(server)
            self.transfer("seeding")
            self.assertEqual(self.dest.read_bytes(), self.content)

    def test_pause_resume_and_crash_with_partial_body_keep_verified_ranges(self):
        with listen() as server:
            self.content += hashlib.shake_256(b"tail").digest(73000)
            self.metadata([server])
            with self.server("--metrics", killed=True) as proc:
                self.cli("add", self.meta, self.data, "--download", "--web-seed")
                self.assertEqual(self.send(server), (0, 8 * 16384))
                with self.accept(server) as (conn, lo, hi):
                    self.assertEqual(lo, 8 * 16384)
                    conn.sendall(response(len(self.content), lo, hi) + self.content[lo:lo + 7])
                    until(lambda: self.transfer()["web_seed_bytes"] == lo + 7)
                    self.metrics(download_reserved_bytes=hi + 1 - lo, web_seed_ranges=1)
                    self.action("pause")
                    self.transfer("paused")
                    self.assertEqual(conn.recv(1), b"")
                    self.metrics(download_reserved_bytes=0, web_seed_ranges=0, download_slots=0)
                self.assertFalse(self.dest.exists())
                self.action("resume")
                with self.accept(server) as (conn, lo, hi):
                    self.assertEqual(lo, 8 * 16384)
                    conn.sendall(response(len(self.content), lo, hi)[:12])
                    # Crash with the socket still open. Closing it first
                    # can trigger a real retry on the old listener.
                    proc.kill()
                    proc.wait(timeout=5)
            self.assertFalse(self.dest.exists())
            self.meta.unlink()
            with self.server():
                self.assertEqual(self.send(server), (8 * 16384, len(self.content)))
                t = self.transfer("seeding")
                self.assertEqual(t["downloaded"], len(self.content) - 8 * 16384)
                self.assertEqual(self.dest.read_bytes(), self.content)
                entry, = json.loads((self.state / "session.json").read_bytes())["transfers"]
                self.assertEqual((entry["mode"], entry["web_seed"]), ("seed", False))
            with self.server():
                self.assertFalse(self.transfer("seeding").get("web_seed"))
                self.assertFalse(select.select([server], [], [], 0.1)[0])

    def test_complementary_mirrors_retry_the_same_range(self):
        with listen() as first, listen() as second, self.server("--metrics"):
            block = 1 << 20
            self.content = hashlib.shake_256(b"complementary").digest(block * 2)
            self.metadata([first, second], size=block)
            self.add(mode="download", web_seed=True)
            for i, (unavailable, available) in enumerate(((first, second), (second, first))):
                with self.accept(unavailable) as (conn, lo, hi):
                    self.assertEqual((lo, hi + 1), (i * block, (i + 1) * block))
                    conn.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
                self.assertEqual(self.send(available), (i * block, (i + 1) * block))
            self.transfer("seeding")
            self.assertEqual(self.dest.read_bytes(), self.content)
            self.metrics(web_seed_requests_total=4, web_seed_failures_total=2)

    def test_complementary_files_in_one_coalescing_window(self):
        size = 16384
        with listen() as a, listen() as b, self.server("--metrics"):
            payload = self.content[:2 * size]
            info = {b"name": b"pair", b"piece length": size,
                    b"files": [{b"path": [name], b"length": size} for name in (b"one", b"two")],
                    b"pieces": b"".join(hashlib.sha1(payload[i:i + size]).digest() for i in (0, size))}
            self.hash = hashlib.sha1(bencode(info)).hexdigest()
            self.meta.write_bytes(bencode({b"info": info, b"url-list": [url(s, "/") for s in (a, b)]}))
            self.add(mode="download", web_seed=True)
            with self.accept(a, path="/pair/one") as (conn, lo, hi):
                self.assertEqual((lo, hi + 1), (0, size))
                conn.sendall(response(size, lo, hi) + payload[:size])
            with self.accept(a, path="/pair/two") as (conn, _, _):
                conn.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
            with self.accept(b, path="/pair/two") as (conn, lo, hi):
                self.assertEqual((lo, hi + 1), (0, size))
                conn.sendall(response(size, lo, hi) + payload[size:])
            self.transfer("seeding")
            for i, name in enumerate(("one", "two")):
                self.assertEqual((self.data / "pair" / name).read_bytes(), payload[i * size:(i + 1) * size])
            self.metrics(download_slots=0, web_seed_requests_total=3, web_seed_failures_total=1)

    def test_whole_file_only_mirror_recovers_after_one_piece_retry_cycle(self):
        size = 16384
        self.content = self.content[:2 * size]
        whole = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(self.content) + self.content
        with listen() as mirror, self.server("--metrics"):
            self.metadata([mirror])
            self.add(mode="download", web_seed=True)
            with self.accept(mirror) as (conn, lo, hi):
                self.assertEqual((lo, hi + 1), (0, len(self.content)))
                conn.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n")
            with self.accept(mirror) as (conn, lo, hi):
                self.assertEqual((lo, hi + 1), (0, size))
                conn.sendall(whole)
            until(lambda: self.transfer()["web_seed_status"] == "Waiting to retry")
            self.metrics(download_slots=0, web_seed_requests_total=2, web_seed_failures_total=2)
            with self.accept(mirror, timeout=20) as (conn, lo, hi):
                self.assertEqual((lo, hi + 1), (0, len(self.content)))
                conn.sendall(whole)
            self.transfer("seeding")
            self.assertEqual(self.dest.read_bytes(), self.content)
            self.metrics(download_slots=0, web_seed_requests_total=3, web_seed_failures_total=2)

    def test_complementary_ranges_fall_back_to_individual_pieces(self):
        size = 16384
        self.content = self.content[:2 * size]
        with listen() as left, listen() as right, self.server("--metrics"):
            self.metadata([left, right])
            self.add(mode="download", web_seed=True)

            def refuse(server, start, end):
                with self.accept(server, timeout=2) as (conn, lo, hi):
                    self.assertEqual((lo, hi + 1), (start, end))
                    conn.sendall(b"HTTP/1.1 416 Range Not Satisfiable\r\nContent-Length: 0\r\n\r\n")

            for server in (left, right):
                refuse(server, 0, 2 * size)
            self.assertEqual(self.send(left), (0, size))
            refuse(left, size, 2 * size)
            self.assertEqual(self.send(right), (size, 2 * size))
            self.transfer("seeding")
            self.assertEqual(self.dest.read_bytes(), self.content)
            self.metrics(download_slots=0, web_seed_requests_total=5, web_seed_failures_total=3)

    def test_peer_reservation_changes_which_mirrors_can_be_tried(self):
        size = 1 << 20
        self.content = hashlib.shake_256(b"mirror and peer").digest(size * 2)
        with listen() as a, listen() as b, self.server("--metrics"):
            self.metadata([a, b], size=size)
            self.add(mode="download", web_seed=True)
            with self.accept(a) as (conn, lo, hi), connect(self.peer) as peer:
                self.assertEqual((lo, hi + 1), (0, size))
                wire = Wire(peer, 6)
                wire.handshake(bytes.fromhex(self.hash), LEECH_ID, True)
                self.assertEqual((wire.receive(), wire.receive()), (b"\x05\x00", b"\x02"))
                wire.message(b"\x05\x80")
                wire.message(b"\x01")
                # Confirm that the daemon has processed availability.
                wire.message(b"\x02")
                until(lambda: self.transfer()["interested"] == 1)
                conn.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
                with self.accept(b) as (next_conn, lo, hi):
                    self.assertEqual((lo, hi + 1), (size, 2 * size))
                    for _ in range(size // 16384):
                        kind, index, offset, length = struct.unpack("!BIII", wire.receive())
                        self.assertEqual((kind, index, length), (6, 0, 16384))
                        wire.message(struct.pack("!BII", 7, index, offset) + self.content[offset:offset + length])
                    until(lambda: self.transfer()["verified_pieces"] == 1)
                    next_conn.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
            self.assertEqual(self.send(a), (size, 2 * size))
            self.transfer("seeding")
            self.assertEqual(self.dest.read_bytes(), self.content)
            self.metrics(download_slots=0, web_seed_requests_total=3, web_seed_failures_total=2)

    def test_new_extent_retries_a_mirror_after_mixed_verification(self):
        size = 16384
        self.content = self.content[:2 * size]
        with listen() as partial, listen() as corrupt, self.server("--metrics"):
            self.metadata([partial, corrupt])
            self.add(mode="download", web_seed=True)
            with self.accept(partial) as (conn, lo, hi):
                self.assertEqual((lo, hi + 1), (0, 2 * size))
                conn.sendall(b"HTTP/1.1 416 Range Not Satisfiable\r\nContent-Length: 0\r\n\r\n")
            self.send(corrupt, self.content[:size] + bytes(size))
            self.assertEqual(self.send(partial), (size, 2 * size))
            self.transfer("seeding")
            self.assertEqual(self.dest.read_bytes(), self.content)
            self.metrics(download_slots=0, web_seed_requests_total=3, web_seed_failures_total=2,
                         corrupt_pieces_total=1)

    def test_bad_first_piece_then_verified_tail_reopens_other_mirrors(self):
        size = 16384
        self.content = self.content[:2 * size]
        with listen() as partial, listen() as corrupt, self.server("--metrics"):
            self.metadata([partial, corrupt])
            self.add(mode="download", web_seed=True)
            with self.accept(partial) as (conn, _, _):
                conn.sendall(b"HTTP/1.1 416 Range Not Satisfiable\r\nContent-Length: 0\r\n\r\n")
            self.send(corrupt, bytes(size) + self.content[size:])
            self.assertEqual(self.send(partial), (0, size))
            self.transfer("seeding")
            self.assertEqual(self.dest.read_bytes(), self.content)
            self.metrics(download_slots=0, web_seed_requests_total=3, web_seed_failures_total=2,
                         corrupt_pieces_total=1)

    def test_cli_drains_disconnected_inbound_peer_after_web_seed_failure(self):
        size = 1 << 20
        self.content = hashlib.shake_256(b"inbound").digest(size)
        with listen() as http:
            self.metadata([http], size=size)
            args = [CLI, "download", self.meta, self.data, "--web-seed"]
            with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                try:
                    with self.accept(http) as (conn, _, _):
                        port = int(proc.stdout.readline().rsplit(b":", 1)[1])
                        with connect(port) as sock:
                            wire = Wire(sock, 6)
                            wire.handshake(bytes.fromhex(self.hash), LEECH_ID, True)
                            self.assertEqual((wire.receive(), wire.receive()), (b"\x05\x00", b"\x02"))
                            wire.message(b"\x05\x80")
                            wire.message(b"\x01")
                            conn.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
                            offsets = set()
                            while len(offsets) < size // 16384:
                                kind, index, offset, length = struct.unpack("!BIII", wire.receive())
                                self.assertEqual((kind, index, length), (6, 0, 16384))
                                self.assertNotIn(offset, offsets)
                                offsets.add(offset)
                                wire.message(struct.pack("!BII", 7, index, offset) + self.content[offset:offset + length])
                    _, err = proc.communicate(timeout=6)
                    self.assertEqual(proc.returncode, 0, err)
                    self.assertEqual(self.dest.read_bytes(), self.content)
                finally:
                    if proc.poll() is None:
                        proc.kill()

    def test_cli_drains_verified_siblings_after_corrupt_first_piece(self):
        with listen() as server:
            self.metadata([server])
            args = [CLI, "download", self.meta, self.data, "--web-seed"]
            for good in (False, True):
                with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                    try:
                        if not good:
                            data = bytearray(self.content)
                            data[0] ^= 1
                            self.send(server, data)
                        else:
                            self.assertEqual(self.send(server), (0, 16384))
                        proc.communicate(timeout=6)
                        self.assertEqual(proc.returncode, 0 if good else 1)
                        self.assertEqual(self.dest.exists(), good)
                    finally:
                        if proc.poll() is None:
                            proc.kill()
            self.assertEqual(self.dest.read_bytes(), self.content)

    def test_inactive_mirrors_do_not_consume_the_library_budget(self):
        with listen() as server:
            self.metadata([server])
            # Full list with distinct long paths. The original info bytes
            # stay unchanged. Only the daemon-owned disk copy needs the URLs.
            old = bencode([url(server)])
            mirrors = [url(server, "/" + "x" * 4000 + str(i)) for i in range(64)]
            self.meta.write_bytes(self.meta.read_bytes().replace(old, bencode(mirrors)))
            with self.server("--metrics"):
                self.add(mode="download")
                self.transfer("downloading")
                self.assertLess(self.budget(), 8192)
            with self.server("--metrics"):
                self.transfer("downloading")
                self.assertLess(self.budget(), 8192)
                self.action("remove")
                self.add(mode="download", web_seed=True)
                with self.accept(server, path="/" + "x" * 4000 + "0") as (conn, lo, hi):
                    self.assertGreater(self.budget(), 256000)
                    conn.sendall(response(len(self.content), lo, hi) + self.content)
                self.transfer("seeding")
                self.assertLess(self.budget(), 8192)
                self.assertEqual(self.transfer()["web_seed_mirrors"], 64)

    def budget(self):
        return int(re.search(rb"^typebt_metadata_budget_used_bytes (\d+)$",
                             self.request("/metrics"), re.M)[1])

    def big_waiter(self, server):
        size = 64 << 20
        info = {b"name": b"large", b"piece length": size, b"length": size, b"pieces": b"x" * 20}
        self.meta.write_bytes(bencode({b"info": info, b"url-list": url(server)}))
        self.hash = hashlib.sha1(bencode(info)).hexdigest()
        self.add(mode="download", web_seed=True)
        self.transfer("downloading")
        self.assertFalse(select.select([server], [], [], 0.1)[0])
        return self.hash

    def test_large_http_waiter_can_drain_two_busy_mirrors(self):
        with listen() as left, listen() as right, listen() as big, self.server("--metrics"):
            payload = self.content * 3
            length = 8 * 16384
            for i, server in enumerate((left, right)):
                self.metadata([server], name=f"small-{i}", content=payload)
                self.add(mode="download", web_seed=True)
                self.assertTrue(select.select([server], [], [], 2)[0])
            digest = self.big_waiter(big)
            self.assertEqual(self.send(left, payload), (0, length))
            self.assertFalse(select.select([left], [], [], 0.15)[0])
            self.assertEqual(self.send(right, payload), (0, length))
            with self.accept(big, timeout=2) as (conn, lo, hi):
                self.assertEqual((lo, hi + 1), (0, 64 << 20))
                self.metrics(download_reserved_bytes=64 << 20, download_slots=1)
                self.action("pause", digest)
                self.assertEqual(conn.recv(1), b"")
            self.assertEqual(self.send(left, payload), (length, len(payload)))
            self.assertEqual(self.send(right, payload), (length, len(payload)))
            until(lambda: sum(t["state"] == "seeding" for t in self.request()["transfers"]) == 2)
            self.metrics(download_reserved_bytes=0, download_slots=0)

    def test_large_http_waiter_runs_between_successive_peer_pieces(self):
        piece = 16384
        with listen() as large, self.server("--metrics"), connect(self.peer) as peer:
            self.metadata([], name="small")
            digest = self.hash
            self.add(mode="download")
            self.transfer("downloading")
            w = Wire(peer, 8)
            w.handshake(bytes.fromhex(digest), LEECH_ID, True)
            self.assertEqual((w.receive(), w.receive()), (b"\x05\x00", b"\x02"))
            w.message(b"\x05\xfc")
            w.message(b"\x01")
            self.assertEqual(w.receive(), struct.pack("!BIII", 6, 0, 0, piece))
            waiting = self.big_waiter(large)
            w.message(b"\x07" + bytes(8) + self.content[:piece])
            with self.accept(large, timeout=2) as (conn, lo, hi):
                self.assertEqual((lo, hi + 1), (0, 64 << 20))
                self.metrics(download_reserved_bytes=64 << 20, download_slots=1)
                self.assertFalse(select.select([peer], [], [], 0.05)[0])
                self.action("remove", waiting)
                self.assertEqual(conn.recv(1), b"")
            self.assertEqual(w.receive(), struct.pack("!BIII", 6, 1, 0, piece))

    def test_stalled_seed_times_out_without_blocking_a_different_job(self):
        with listen() as slow, listen() as good, self.server("--metrics"):
            self.metadata([slow, good])
            self.add(mode="download", web_seed=True)
            with self.accept(slow) as (conn, _, _):
                conn.sendall(b"HTTP/1.1 206")
                initial = self.hash
                self.metadata([good], name="other")
                self.add(mode="download", web_seed=True)
                self.send(good)
                self.transfer("seeding")
                self.assertFalse(self.dest.exists())
                self.action("remove")
                self.assertTrue(select.select([good], [], [], 6)[0])
                self.send(good)
                self.transfer("seeding", initial)
                self.assertEqual(conn.recv(1), b"")
                self.assertEqual(self.dest.read_bytes(), self.content)
                self.metrics(web_seed_failures_total=1, download_slots=0)

    def test_bounded_parallel_sockets_removal_and_slot_reuse(self):
        with ExitStack() as stack:
            servers = [stack.enter_context(listen()) for _ in range(9)]
            stack.enter_context(self.server("--metrics"))
            hashes = []
            for i, server in enumerate(servers):
                self.metadata([server], name=f"sample-{i}")
                self.add(mode="download", web_seed=True)
                hashes.append(self.hash)
                self.transfer("downloading")
                if i < 8:
                    stack.enter_context(self.accept(server))
            self.metrics(web_seed_ranges=8, download_slots=48, download_reserved_bytes=8 * len(self.content))
            self.assertFalse(select.select([servers[-1]], [], [], 0.1)[0])
            self.action("remove", hashes[1])
            self.send(servers[-1])
            self.transfer("seeding", hashes[-1])
            self.assertEqual((self.data / "sample-8").read_bytes(), self.content)
            for i in (0, 2, 3, 4, 5, 6, 7):
                self.action("remove", hashes[i])
            self.metrics(web_seed_ranges=0, download_slots=0, download_reserved_bytes=0)

    def test_standalone_ipv6_whole_file_and_corrupt_exit(self):
        with socket.create_server(("::1", 0), family=socket.AF_INET6) as server:
            self.metadata([server])
            args = [CLI, "download", self.meta, self.data, "--web-seed"]
            for good in (False, True):
                with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                    try:
                        with self.accept(server) as (conn, lo, hi):
                            self.assertEqual((lo, hi), (0, len(self.content) - 1))
                            head = b"HTTP/1.0 200 OK\r\nContent-Length: %d\r\n\r\n" % len(self.content)
                            conn.sendall(head[:-1])
                            conn.sendall(head[-1:] + (self.content if good else bytes(len(self.content))))
                        out, err = proc.communicate(timeout=6)
                        self.assertNotIn(b"do-not-log", out + err)
                        self.assertEqual(proc.returncode, 0 if good else 1)
                        self.assertEqual(self.dest.exists(), good)
                    finally:
                        if proc.poll() is None:
                            proc.kill()
            self.assertEqual(self.dest.read_bytes(), self.content)


if __name__ == "__main__":
    unittest.main()
