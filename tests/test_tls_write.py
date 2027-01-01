"""Offline Dogrun: python3 -I -B tests/test_tls_write.py (blood + openssl)."""

import os
import select
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lab import check, listen
from tls_lab import TLSListener, certificates

# test_daemon consumes three paths on import. Supply the test daemon in setUp;
# these tests never invoke the CLI or serve the web UI.
sys.argv[1:1] = [__file__] * 3
import test_daemon as control
import test_tracker_reuse as reuse
import test_webseed_https as web


def build(base):
    src = base / "src"
    for package in ("torrent", "storage", "swarmnet", "session", "control", "cli", "daemon"):
        shutil.copytree(package, src / package)
    for name in ("package.lock", "workspace.blood"):
        shutil.copy(name, src)
    main = src / "daemon/main.blood"
    helpers, root, _ = main.read_text().partition("pub fn main()")
    check(root, "missing daemon entry point")
    main.write_text(helpers)
    shutil.copy("tests/tls_write.blood", src / "daemon")
    binary = base / "daemon"
    for args in (["check", "daemon/tls_write.blood"], ["lint", "daemon/tls_write.blood"],
                 ["build", "--dev", "typebtd.main", "-o", binary]):
        subprocess.run(["blood", "--frozen", *args], cwd=src, check=True, timeout=180)
    return binary


class TLSWrite(control.DaemonHarness):
    queued = reuse.ReuseHTTPS.queued
    seed = reuse.ReuseHTTPS.seed
    read = reuse.ReuseHTTPS.read
    successes = reuse.ReuseHTTPS.successes
    get = web.WebSeedHTTPS.get
    metrics = web.WebSeedHTTPS.metrics

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.binary = build(Path(tmp.name))
        cls.ca, cls.valid, _ = certificates(Path(tmp.name))
        cls.valid.maximum_version = ssl.TLSVersion.TLSv1_2

    def setUp(self):
        super().setUp()
        self.args = [self.binary, "--state", self.state, "--allow-root", self.data]
        self.env = dict(os.environ, SSL_CERT_FILE=str(self.ca))
        self.env.pop("TYPEBT_TEST_SUCCESSOR", None)
        # queued() sets SSL_CERT_FILE. Give it only the child's environment.
        self.enterContext(patch.object(reuse, "os", SimpleNamespace(environ=self.env)))

    @contextmanager
    def server(self, *args):
        launch = partial(subprocess.Popen, env=self.env)
        with patch.object(subprocess, "Popen", launch), super().server(*args, killed=True) as proc:
            self.trace = proc.stdout
            yield proc

    def evidence(self, expected):
        # The response has already been processed. Ignore unrelated poll turns,
        # but require writable readiness between each short/blocked send and retry.
        self.assertTrue(select.select([self.trace], [], [], 1)[0], "missing write events")
        events = os.read(self.trace.fileno(), 4096).splitlines()
        check([e for e in events if e != b"writable"] == expected.split(), "unexpected TLS write sequence")
        for i, event in enumerate(events):
            if event in (b"blocked", b"short"):
                check(events[i + 1:i + 2] == [b"writable"], "retry without a writable poll event")

    def test_range(self):
        self.content = bytes(range(256)) * 100
        with listen() as mirror, self.server("--metrics", "--interface", "lo"):
            web.http.WebSeed.metadata(self, [mirror], url_for=web.https_url)
            self.add(mode="download", web_seed=True)
            with self.get(mirror) as (conn, lo, hi):
                self.assertEqual((lo, hi + 1), (0, len(self.content)))
                conn.sendall(web.http.response(len(self.content), lo, hi) + self.content)
                check(conn.recv(1) == b"", "extra range data")
            row = self.transfer("seeding")
            check((self.data / "example").read_bytes() == self.content, "incorrect range bytes")
            self.assertEqual((row["verified_bytes"], row["hash_failures"], row["web_seed_failures"]),
                             (len(self.content), 0, 0))
            self.metrics(web_seed_requests_total=1)
            self.evidence(b"blocked short blocked complete")

    def test_tracker(self):
        with listen() as listener, self.server("--metrics", "--interface", "lo"):
            key = self.seed(listener, 0)
            with TLSListener(listener, self.valid).accept()[0] as sock:
                self.read(sock, key, keep=False)
                sock.sendall(reuse.response())
                check(sock.recv(1) == b"", "extra tracker data")
            self.successes([key], 0)
            self.assertFalse(select.select([listener], [], [], 0)[0])
            self.evidence(b"blocked short blocked complete")

    def test_short_successor(self):
        with self.queued() as (sock, tls, ids, _):
            sock.sendall(reuse.response())
            self.read(sock, ids[1])
            sock.sendall(reuse.response())
            check(sock.recv(1) == b"", "extra tracker data")
            self.successes(ids, 1)
            self.assertFalse(select.select([tls.listener], [], [], 0)[0])
            self.evidence(b"blocked short blocked complete short blocked complete")

    def fallback(self, fault):
        self.env["TYPEBT_TEST_SUCCESSOR"] = fault
        with self.queued() as (sock, tls, ids, _):
            sock.sendall(reuse.response())
            check(sock.recv(1) == b"", "extra tracker data")
            with tls.accept()[0] as fresh:
                self.read(fresh, ids[1])
                fresh.sendall(reuse.response())
                check(fresh.recv(1) == b"", "extra tracker data")
            self.successes(ids, 0)
            self.evidence(b"blocked short blocked complete " + fault.encode() + b" short blocked complete")

    def test_blocked_successor(self):
        self.fallback("blocked")

    def test_expired_before_first_successor_byte(self):
        self.fallback("late")

    def test_extra_byte_before_successor(self):
        self.fallback("pending")

    def test_closed_before_successor(self):
        self.fallback("eof")

    def test_poll_registration_before_successor(self):
        self.fallback("register")

    def test_partial_successor_is_not_replayed(self):
        self.env["TYPEBT_TEST_SUCCESSOR"] = "partial"
        with self.queued() as (sock, tls, ids, _):
            sock.sendall(reuse.response())
            check(sock.recv(1) == b"", "unexpected complete successor")
            self.successes(ids[:1], 1)
            row = self.transfer("seeding", ids[1])
            self.assertEqual((row["tracker_success"], row["tracker_failure"]), (0, 1))
            self.assertFalse(select.select([tls.listener], [], [], 0.05)[0])
            self.evidence(b"blocked short blocked complete short blocked partial")


if __name__ == "__main__":
    check(Path.cwd() == Path("/workspace") and socket.if_nameindex() == [(1, "lo")],
          "requires offline Dogrun with private loopback")
    unittest.main()
