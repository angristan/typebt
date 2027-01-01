"""BEP 19 over verified TLS on private Dogrun loopback: DAEMON CLI INDEX."""

import hashlib
import json
import os
import select
import socket
import ssl
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_webseed as http
from lab import BLOCK, Wire, check, listen
from test_daemon import CLI, DaemonHarness, until
from tls_lab import TLSListener, certificates

TARGET = "/files/a%2Fb%20c?key=do-not-log%2B%FF&x=1+2&x=%3d"


def https_url(listener):
    return b"https:" + http.url(listener, TARGET).removeprefix(b"http:")


class Mirror(TLSListener):
    """Expose the underlying address and readiness to the HTTP request checker."""

    @property
    def family(self):
        return self.listener.family

    def fileno(self):
        return self.listener.fileno()

    def getsockname(self):
        return self.listener.getsockname()


class WebSeedHTTPS(DaemonHarness):
    metrics = http.WebSeed.metrics

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.ca, cls.valid, cls.wrong = certificates(Path(tmp.name))

    def setUp(self):
        super().setUp()
        self.content = hashlib.shake_256(b"HTTPS web seed").digest(2 * BLOCK + 4096)
        self.dest = self.data / "example"

    @contextmanager
    def start(self, *listeners, trust=True, private=False, paced=False):
        http.WebSeed.metadata(self, listeners, size=4 * BLOCK if paced else BLOCK,
                              private=private, url_for=https_url)
        args = ["--metrics", "--interface", "lo"]
        if listeners[0].family == socket.AF_INET6:
            args.extend(["--listen", "[::1]:0"])
        with patch.dict(os.environ, SSL_CERT_FILE=str(self.ca)):
            if not trust:
                del os.environ["SSL_CERT_FILE"]
            with self.server(*args):
                if paced:
                    self.limit(1)
                self.add(400 if private else 200, mode="download", web_seed=True, announce=private)
                yield

    def limit(self, rate):
        limits = self.request("/v1/limits")
        limits["download_kib_s"] = rate
        self.assertEqual(self.request("/v1/limits", "POST", limits), {"ok": True})

    def get(self, listener):
        return http.WebSeed.accept(self, Mirror(listener, self.valid), path=TARGET)

    def complete(self, *, failures=0, extra=0):
        row = self.transfer("seeding")
        n = len(self.content)
        self.assertEqual(self.dest.read_bytes(), self.content)
        self.assertEqual(row["verified_bytes"], n)
        self.assertEqual(row["hash_failures"], 0)
        self.assertEqual(row["web_seed_failures"], failures)
        self.assertEqual(row["web_seed_https"], row["web_seed_mirrors"])
        self.assertEqual((row["downloaded"], row["web_seed_bytes"]), (n + extra, n + extra))
        self.assertNotIn("do-not-log", str(self.request(role="viewer-token")))
        self.metrics(web_seed_bytes_total=n + extra, web_seed_failures_total=failures,
                     web_seed_ranges=0, download_reserved_bytes=0, download_slots=0,
                     download_limited_transfers=0)

    def serve_range(self, listener):
        with self.get(listener) as (conn, lo, hi):
            self.assertEqual((lo, hi + 1), (0, len(self.content)))
            conn.sendall(http.response(len(self.content), lo, hi) + self.content)

    def test_inspect_counts_mixed_mirrors_without_exposing_urls(self):
        with listen() as mirror:
            urls = [https_url(mirror), http.url(mirror, TARGET), https_url(mirror)]
            http.WebSeed.metadata(self, urls, url_for=lambda value: value)
            for args in (["--json"], []):
                result = subprocess.run([CLI, "inspect", self.meta, *args], capture_output=True,
                                        check=True, timeout=3)
                self.assertNotIn(b"do-not-log", result.stdout + result.stderr)
                if args:
                    info = json.loads(result.stdout)
                    self.assertEqual((info["web_seed_mirrors"], info["web_seed_https"]), (2, 1))
                else:
                    self.assertIn(b"1 HTTPS, 1 HTTP", result.stdout)
            self.assertFalse(select.select([mirror], [], [], 0.1)[0])

    def test_ipv4_tls13_fragmented_ranges(self):
        self.content = hashlib.shake_256(b"two ranges").digest(9 * BLOCK + 93)
        n = len(self.content)
        with listen() as mirror, self.start(mirror):
            for start, end in ((0, 8 * BLOCK), (8 * BLOCK, n)):
                with self.get(mirror) as (conn, lo, hi):
                    self.assertEqual(conn.version(), "TLSv1.3")
                    self.assertEqual((lo, hi + 1), (start, end))
                    head = http.response(n, lo, hi)
                    conn.sendall(head[:-1])
                    conn.sendall(head[-1:] + self.content[start:start + 7])
                    until(lambda: self.transfer()["web_seed_bytes"] == start + 7)
                    self.assertFalse(self.dest.exists())
                    conn.sendall(self.content[start + 7:end])
            self.complete()
            self.metrics(web_seed_requests_total=2)

    def test_ipv6_tls12_paced_whole_file_drains_pending_record(self):
        self.addCleanup(setattr, self.valid, "maximum_version", self.valid.maximum_version)
        self.valid.maximum_version = ssl.TLSVersion.TLSv1_2
        with socket.create_server(("::1", 0), family=socket.AF_INET6) as mirror, \
                self.start(mirror, paced=True), self.get(mirror) as (conn, lo, hi):
            self.assertEqual(conn.version(), "TLSv1.2")
            self.assertEqual((lo, hi + 1), (0, BLOCK))
            head = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(self.content)
            # Each 16 KiB credit boundary falls inside a TLS record. Keep the
            # socket open: the final tail must drain without another write or EOF.
            conn.sendall(head + self.content[:8192])
            conn.sendall(self.content[8192:24576])
            conn.sendall(self.content[24576:])
            until(lambda: self.transfer().get("download_limited"))
            row = self.transfer()
            self.assertEqual((row["downloaded"], row["web_seed_bytes"]), (BLOCK, BLOCK))
            self.assertFalse(self.dest.exists())
            self.metrics(download_limited_transfers=1, web_seed_ranges=1, web_seed_bytes_total=BLOCK)
            self.limit(32)
            self.complete()
            self.metrics(web_seed_requests_total=1)

    def test_wrong_range_redirect_and_truncated_body_fail_over(self):
        with ExitStack() as stack:
            bad, redirect, short, good, target = [stack.enter_context(listen()) for _ in range(5)]
            stack.enter_context(self.start(bad, redirect, short, good))
            n = len(self.content)
            replies = (
                (bad, http.response(n + 1, 0, n - 1)),
                (redirect, b"HTTP/1.1 302 Found\r\nLocation: " + http.url(target)
                 + b"\r\nContent-Length: 0\r\n\r\n"),
                (short, http.response(n, 0, n - 1) + self.content[:123]),
            )
            for listener, reply in replies:
                with self.get(listener) as (conn, lo, hi):
                    self.assertEqual((lo, hi + 1), (0, n))
                    conn.sendall(reply)
            self.assertTrue(select.select([good], [], [], 3)[0])
            self.assertFalse(self.dest.exists())
            self.assertEqual(self.transfer()["verified_bytes"], 0)
            self.serve_range(good)
            self.complete(failures=3, extra=123)
            self.metrics(web_seed_requests_total=4)
            self.assertFalse(select.select([target], [], [], 0)[0])

    def test_private_refused_before_connect(self):
        with listen() as mirror, self.start(mirror, private=True):
            self.assertEqual(self.request()["transfers"], [])
            self.assertFalse(select.select([mirror], [], [], 0.1)[0])
            self.metrics(web_seed_requests_total=0, web_seed_bytes_total=0)

    def test_authenticated_close_before_content_length_fails_over(self):
        with listen() as short, listen() as good, self.start(short, good):
            # Collect both encrypted records in memory before writing. A
            # standalone body write could be counted on an earlier poll.
            short.settimeout(3)
            with short.accept()[0] as raw:
                raw.settimeout(3)
                incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
                tls = self.valid.wrap_bio(incoming, outgoing, server_side=True)
                request = bytearray()
                while b"\r\n\r\n" not in request:
                    try:
                        chunk = tls.read()
                        self.assertTrue(chunk)
                        request.extend(chunk)
                        self.assertLessEqual(len(request), 9000)
                    except ssl.SSLWantReadError:
                        raw.sendall(outgoing.read())
                        data = raw.recv(16384)
                        self.assertTrue(data)
                        incoming.write(data)
                n = len(self.content)
                self.assertIn(f"Range: bytes=0-{n - 1}\r\n".encode(), request)
                response = http.response(n, 0, n - 1) + self.content[:37]
                self.assertEqual(tls.write(response), len(response))
                with self.assertRaises(ssl.SSLWantReadError):
                    tls.unwrap()
                raw.sendall(outgoing.read())
                self.assertEqual(raw.recv(1), b"")
            self.assertFalse(self.dest.exists())
            self.serve_range(good)
            self.complete(failures=1, extra=37)

    def test_mixed_mirrors_keep_the_explicit_scheme_for_each_request(self):
        with listen() as plain, listen() as secure, patch.dict(os.environ, SSL_CERT_FILE=str(self.ca)), \
                self.server("--metrics"):
            urls = [http.url(plain, TARGET), https_url(secure)]
            http.WebSeed.metadata(self, urls, url_for=lambda value: value)
            self.add(mode="download", web_seed=True)
            with http.WebSeed.accept(self, plain, path=TARGET) as (conn, _, _):
                conn.sendall(b"HTTP/1.1 503 Busy\r\nContent-Length: 0\r\n\r\n")
            self.serve_range(secure)
            row = self.transfer("seeding")
            self.assertEqual((row["web_seed_mirrors"], row["web_seed_https"]), (2, 1))
            self.assertEqual(self.dest.read_bytes(), self.content)
            self.metrics(web_seed_failures_total=1, web_seed_bytes_total=len(self.content))

    def fail_handshake(self, listener, context):
        listener.settimeout(3)
        with listener.accept()[0] as raw:
            raw.settimeout(3)
            self.assertEqual(raw.recv(1, socket.MSG_PEEK), b"\x16")
            with self.assertRaises((ssl.SSLError, ConnectionResetError)):
                with context.wrap_socket(raw, server_side=True):
                    self.fail("unverified TLS handshake succeeded")

    def reject_certificate(self, context, trust):
        # A certificate failure cannot be fixed by retrying a smaller range.
        with listen() as mirror, self.start(mirror, trust=trust):
            self.fail_handshake(mirror, context)
            until(lambda: self.transfer()["web_seed_failures"] == 1)
            row = self.transfer()
            self.assertEqual((row["downloaded"], row["web_seed_bytes"]), (0, 0))
            self.assertIn("certificate verification failed", row["web_seed_status"])
            self.assertIn("certificate", row["reason"])
            self.assertFalse(self.dest.exists())
            self.assertFalse(select.select([mirror], [], [], 0.1)[0])
            self.metrics(web_seed_failures_total=1, web_seed_bytes_total=0, web_seed_ranges=0,
                         download_reserved_bytes=0, download_slots=0)

    def test_wrong_ip_san_before_get(self):
        self.reject_certificate(self.wrong, trust=True)

    def test_untrusted_ca_before_get(self):
        self.reject_certificate(self.valid, trust=False)

    def test_bad_certificates_skip_smaller_ranges(self):
        with listen() as first, listen() as second, self.start(first, second):
            for mirror in first, second:
                self.fail_handshake(mirror, self.wrong)
            until(lambda: self.transfer()["web_seed_failures"] >= 2)
            self.assertFalse(select.select([first, second], [], [], 0.1)[0])
            self.assertIn("certificate", self.transfer()["web_seed_status"])
            self.metrics(web_seed_requests_total=2, web_seed_ranges=0, download_reserved_bytes=0)

    def test_only_a_range_refusal_retries_the_smaller_extent(self):
        with listen() as first, listen() as second, self.start(first, second):
            self.fail_handshake(first, self.wrong)
            for size in len(self.content), BLOCK:
                self.assertEqual(select.select([first, second], [], [], 3)[0], [second])
                with self.get(second) as (conn, lo, hi):
                    self.assertEqual((lo, hi + 1), (0, size))
                    conn.sendall(b"HTTP/1.1 503 Busy\r\nContent-Length: 0\r\n\r\n")
            until(lambda: self.transfer()["web_seed_failures"] == 3)
            self.assertIn("certificate", self.transfer()["web_seed_status"])
            self.assertFalse(select.select([first, second], [], [], 0.1)[0])
            self.metrics(web_seed_requests_total=3, web_seed_bytes_total=0, download_slots=0)

    def test_cli_rejects_replaced_certificate_before_next_get(self):
        self.content = hashlib.shake_256(b"two ranges").digest(9 * BLOCK)
        with listen() as mirror:
            http.WebSeed.metadata(self, [mirror], url_for=https_url)
            args = [CLI, "download", self.meta, self.data, "--web-seed"]
            env = dict(os.environ, SSL_CERT_FILE=str(self.ca))
            with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env) as proc:
                try:
                    with self.get(mirror) as (conn, lo, hi):
                        self.assertEqual((lo, hi + 1), (0, 8 * BLOCK))
                        conn.sendall(http.response(len(self.content), lo, hi) + self.content[:hi + 1])
                    self.fail_handshake(mirror, self.wrong)
                    out, err = proc.communicate(timeout=4)
                    self.assertEqual(proc.returncode, 1)
                    self.assertIn(b"web seed certificate verification failed", err)
                    self.assertNotIn(b"do-not-log", out + err)
                    self.assertIn(f"verified {8 * BLOCK} bytes".encode(), out)
                    self.assertFalse(self.dest.exists())
                finally:
                    if proc.poll() is None:
                        proc.kill()

    def test_remove_paced_response_discards_pending_plaintext(self):
        with listen() as mirror, self.start(mirror, paced=True):
            with self.get(mirror) as (conn, lo, hi):
                self.assertEqual((lo, hi + 1), (0, BLOCK))
                head = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(self.content)
                conn.sendall(head + self.content[:8192])
                conn.sendall(self.content[8192:24576])
                until(lambda: self.transfer().get("download_limited"))
                self.action("remove")
                self.assertEqual(self.request()["transfers"], [])
                self.assertEqual(conn.recv(1), b"")
                self.metrics(web_seed_ranges=0, download_slots=0, download_reserved_bytes=0,
                             web_seed_bytes_total=BLOCK)
                self.assertFalse(self.dest.exists())
            self.limit(0)
            self.add(mode="download", web_seed=True)
            self.serve_range(mirror)
            self.assertEqual(self.transfer("seeding")["downloaded"], len(self.content))
            self.assertEqual(self.dest.read_bytes(), self.content)

    def test_pause_during_client_hello_and_resume(self):
        with listen() as mirror, self.start(mirror):
            mirror.settimeout(3)
            with mirror.accept()[0] as pending:
                wire = Wire(pending, timeout=2)
                record = wire.read(5)
                self.assertEqual(record[0], 22)
                self.assertEqual(wire.read(int.from_bytes(record[3:], "big"))[0], 1)
                self.action("pause")
                self.transfer("paused")
                pending.settimeout(2)
                self.assertEqual(pending.recv(1), b"")
                self.metrics(web_seed_ranges=0, download_slots=0, download_reserved_bytes=0,
                             web_seed_bytes_total=0, web_seed_failures_total=0)
            self.action("resume")
            self.serve_range(mirror)
            self.complete()

    def test_stalled_handshake_times_out_and_releases_capacity(self):
        with listen() as stalled, listen() as good, self.start(stalled, good):
            stalled.settimeout(3)
            with stalled.accept()[0] as pending:
                wire = Wire(pending, timeout=2)
                head = wire.read(5)
                self.assertEqual(head[0], 22)
                self.assertEqual(wire.read(int.from_bytes(head[3:], "big"))[0], 1)
                self.assertFalse(select.select([good], [], [], 0.1)[0])
                self.metrics(web_seed_ranges=1, web_seed_bytes_total=0)
                pending.settimeout(6)
                self.assertEqual(pending.recv(1), b"")
                self.serve_range(good)
                self.complete(failures=1)


if __name__ == "__main__":
    check(Path.cwd() == Path("/workspace") and socket.if_nameindex() == [(1, "lo")],
          "requires offline Dogrun with private loopback")
    unittest.main()
