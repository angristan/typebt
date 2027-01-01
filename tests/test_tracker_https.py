"""Verified HTTPS tracker lifecycle on private Dogrun loopback."""
import hashlib
import os
import select
import socket
import ssl
import struct
import sys
import tempfile
import unittest
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_trackers as trackers
from lab import HOST, LEECH_ID, PROTOCOL, Seeder, Wire, bencode, check, connect, listen
from tls_lab import TLSListener, certificates

IDENTITY = b"\x00&=+%/\xffdo-not-log\r\n"


class TrackerHTTPS(trackers.control.DaemonHarness):
    metadata = trackers.TierTests.metadata
    check_redaction = trackers.TierTests.check_redaction

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.certs = Path(tmp.name)
        cls.ca, cls.valid, cls.wrong = certificates(cls.certs)

    @contextmanager
    def start(self, listener, *args, trust=True, backup=None, **options):
        host = "[::1]" if listener.family == socket.AF_INET6 else HOST
        url = f"https://{host}:{listener.getsockname()[1]}/announce?pass=do-not-log%2B%FF"
        tiers = [[url.encode()]]
        if backup:
            tiers.append([f"https://{HOST}:{backup.getsockname()[1]}/backup".encode()])
        self.metadata(tiers, private=True)
        self.f.info_hash = bytes.fromhex(self.hash)
        listener.settimeout(3)
        with patch.dict(os.environ, SSL_CERT_FILE=str(self.ca)):
            if not trust:
                del os.environ["SSL_CERT_FILE"]
            with self.server("--metrics", *args):
                self.add(announce=True, **options)
                # Distinguish an unsupported URL from a failed TLS exchange.
                trackers.control.until(lambda: select.select([listener], [], [], 0)[0]
                                       or self.transfer()["tracker_failure"])
                self.assertTrue(select.select([listener], [], [], 0)[0], "no HTTPS connection")
                yield TLSListener(listener, self.valid)

    @contextmanager
    def announce(self, tls, event, identity=None):
        with trackers.announce(tls, self.hash, event) as (sock, path, fields):
            self.assertIn(sock.version(), ("TLSv1.2", "TLSv1.3"))
            self.assertEqual(path, b"/announce")
            check(fields.get(b"pass") == b"do-not-log+\xff", "tracker query changed")
            check(fields.get(b"trackerid") == identity, "wrong opaque tracker ID")
            self.assertEqual(int(fields[b"port"]), self.peer)
            yield sock, fields

    def test_fragmented_private_download_and_stop(self):
        dest = self.data / "received"
        dest.mkdir()
        with listen() as listener, listen() as source, listen() as proxy:
            endpoint = f"http://{HOST}:{proxy.getsockname()[1]}"
            with patch.dict(os.environ, HTTPS_PROXY=endpoint, https_proxy=endpoint,
                            NO_PROXY="", no_proxy=""), self.start(
                    listener, mode="download", root=str(dest)) as tls:
                with self.announce(tls, b"started") as (sock, fields):
                    key = fields[b"key"]
                    self.assertEqual(int(fields[b"left"]), len(self.f.data))
                    peers = socket.inet_aton(HOST) + struct.pack("!H", source.getsockname()[1])
                    body = bencode({b"interval": 3600, b"peers": peers, b"tracker id": IDENTITY})
                    head = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body)
                    for part in (head[:-1], head[-1:] + body[:3], body[3:-1]):
                        sock.sendall(part)
                        self.assertIn("private tracker", self.transfer()["reason"])
                        self.assertFalse(select.select([source], [], [], 0)[0])
                    sock.sendall(body[-1:])
                    # Content-Length must finish the exchange without TLS EOF.
                    source.settimeout(3)
                    with source.accept()[0] as peer:
                        Seeder(self.f).serve(peer, timeout=3)
                with self.announce(tls, b"completed", IDENTITY) as (sock, fields):
                    self.assertEqual(fields[b"left"], b"0")
                    trackers.reply(sock, interval=3600)
                trackers.control.until(lambda: self.transfer("seeding")["tracker_success"] == 2)
                self.f.verify(b"".join((dest / self.f.name / name).read_bytes()
                                       for name, *_ in self.f.files))
                self.check_redaction(key)
                self.action("pause")
                with self.announce(tls, b"stopped", IDENTITY) as (sock, fields):
                    check(fields[b"key"] == key, "tracker session changed")
                    trackers.reply(sock)
                trackers.control.until(lambda: self.transfer()["tracker_success"] == 3)
                self.assertFalse(select.select([proxy], [], [], 0)[0])

    def test_pinned_ipv6_tls12(self):
        with socket.create_server(("::1", 0), family=socket.AF_INET6) as listener, \
                self.start(listener, "--interface", "lo", "--listen", "[::1]:0") as tls:
            maximum = self.valid.maximum_version
            self.valid.maximum_version = ssl.TLSVersion.TLSv1_2
            try:
                with self.announce(tls, b"started") as (sock, _):
                    self.assertEqual(sock.version(), "TLSv1.2")
                    trackers.reply(sock, interval=3600)
            finally:
                self.valid.maximum_version = maximum
            trackers.control.until(lambda: self.transfer()["tracker_success"] == 1)
            self.action("pause")
            with self.announce(tls, b"stopped") as (sock, _):
                trackers.reply(sock)
            trackers.control.until(lambda: self.transfer()["tracker_success"] == 2)

    def test_chunked_across_records_then_authenticated_close(self):
        names = []
        self.valid.set_servername_callback(lambda sock, name, ctx: names.append(name))
        self.addCleanup(self.valid.set_servername_callback, None)
        with listen() as listener, self.start(listener) as tls:
            with self.announce(tls, b"started") as (sock, _):
                body = bencode({b"interval": 3600, b"padding": bytes(189_000), b"peers": b""})
                head = (b"HTTP/1.1 103 Early Hints\r\n\r\nHTTP/1.1 200 OK\r\n"
                        b"Transfer-Encoding: chunked\r\n\r\n%X\r\n" % len(body))
                sock.sendall(head + body + b"\r\n0\r\nX-Note: done\r\n\r")
                self.assertEqual(self.transfer()["tracker_success"], 0)
                sock.sendall(b"\n")
                trackers.control.until(lambda: self.transfer()["tracker_success"] == 1)
            self.action("pause")
            with self.announce(tls, b"stopped") as (sock, _):
                body = bencode({b"interval": 3600, b"peers": b""})
                sock.sendall(b"HTTP/1.0 200 OK\r\n\r\n" + body)
                self.assertEqual(self.transfer()["tracker_success"], 1)
                # unwrap sends close_notify. The client can finish the
                # one-shot exchange before replying with its own alert.
                with suppress(ssl.SSLEOFError, ConnectionResetError):
                    sock.unwrap().close()
            trackers.control.until(lambda: self.transfer()["tracker_success"] == 2)
            self.assertEqual(names, [None, None])

    def test_bare_tcp_eof_cannot_finish_a_close_delimited_response(self):
        with listen() as listener, self.start(listener) as tls:
            with self.announce(tls, b"started") as (sock, _):
                body = bencode({b"interval": 3600, b"peers": b""})
                sock.sendall(b"HTTP/1.0 200 OK\r\n\r\n" + body)
                os.close(sock.detach())
            self.assert_closed(listener)

    def assert_closed(self, *listeners):
        trackers.control.until(lambda: self.transfer()["tracker_failure"] == 1)
        row = self.transfer()
        self.assertEqual(row["tracker_success"], 0)
        self.assertIn("private tracker", row["reason"])
        with connect(self.peer) as peer:
            peer.sendall(PROTOCOL + bytes(8) + self.f.info_hash + LEECH_ID)
            self.assertEqual(peer.recv(1), b"")
        self.assertFalse(select.select(listeners, [], [], 0.1)[0], "unexpected retry or redirect")
        check("do-not-log" not in str(self.request()), "tracker data in failure")

    def reject_certificate(self, context, trust):
        with listen() as listener, self.start(listener, trust=trust):
            with listener.accept()[0] as raw:
                raw.settimeout(3)
                self.assertEqual(raw.recv(1, socket.MSG_PEEK), b"\x16")
                with self.assertRaises((ssl.SSLError, ConnectionResetError)):
                    with context.wrap_socket(raw, server_side=True):
                        self.fail("unverified TLS handshake succeeded")
            self.assert_closed(listener)
            self.assertIn("certificate", self.transfer()["tracker_status"])

    def test_untrusted_ca_with_default_store(self):
        self.reject_certificate(self.valid, trust=False)

    def test_trusted_wrong_ip_san(self):
        self.reject_certificate(self.wrong, trust=True)

    def test_bounded_certificate_list(self):
        chain = self.certs / "large.pem"
        # A normal leaf, followed by enough redundant certificates to
        # exceed 64 KiB but stay below OpenSSL's default 100 KiB.
        ca = self.ca.read_bytes()
        der = ssl.PEM_cert_to_DER_cert(ca.decode("ascii"))
        chain.write_bytes((self.certs / "loopback.pem").read_bytes() + ca * (72 * 1024 // len(der)))
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(chain, self.certs / "loopback.key")
        with listen() as listener, self.start(listener):
            with listener.accept()[0] as raw:
                raw.settimeout(3)
                with self.assertRaises((ssl.SSLError, ConnectionResetError, BrokenPipeError)):
                    with context.wrap_socket(raw, server_side=True):
                        self.fail("oversized certificate message accepted")
            self.assert_closed(listener)

    def test_handshake_timeout_releases_exchange_and_keeps_control(self):
        with listen() as listener, self.start(listener):
            with listener.accept()[0] as raw:
                wire = Wire(raw, timeout=1)
                record = wire.read(5)
                self.assertEqual(record[0], 22)
                self.assertEqual(wire.read(int.from_bytes(record[3:], "big"))[0], 1)
                self.assertEqual(self.transfer("seeding")["tracker_status"], "Announcing")
                trackers.control.until(lambda: b"typebt_tracker_timeouts_total 1\n" in self.request("/metrics"))
                self.assertEqual(raw.recv(1), b"")
            self.assert_closed(listener)

    def test_saturated_handshakes_release_slots_and_sockets_on_pause(self):
        with socket.create_server((HOST, 0), backlog=32) as listener, \
                patch.dict(os.environ, SSL_CERT_FILE=str(self.ca)), \
                self.server("--metrics") as daemon, ExitStack() as stack:
            url = f"https://{HOST}:{listener.getsockname()[1]}/announce".encode()
            listener.settimeout(1)
            descriptors = Path(f"/proc/{daemon.pid}/fd")
            baseline = len(list(descriptors.iterdir()))
            ids = []
            for n in range(17):
                name = f"seed-{n}"
                (self.data / name).write_bytes(b"x")
                info = {b"length": 1, b"name": name.encode(), b"piece length": 1,
                        b"pieces": hashlib.sha1(b"x").digest(), b"private": 1}
                ids.append(hashlib.sha1(bencode(info)).hexdigest())
                self.meta.write_bytes(bencode({b"info": info, b"announce": url}))
                self.add(announce=True)

            def hello():
                sock = stack.enter_context(listener.accept()[0])
                wire = Wire(sock, timeout=1)
                head = wire.read(5)
                self.assertEqual(head[0], 22)
                self.assertEqual(wire.read(int.from_bytes(head[3:], "big"))[0], 1)
                return sock

            pending = [hello() for _ in range(16)]
            self.assertFalse(select.select([listener], [], [], 0.05)[0])
            self.action("pause", ids[0])
            pending.append(hello())
            for identity in ids[1:]:
                self.action("pause", identity)
            for sock in pending:
                sock.settimeout(1)
                self.assertEqual(sock.recv(1), b"")
            for row in self.request()["transfers"]:
                self.assertEqual((row["state"], row["tracker_success"], row["tracker_failure"]),
                                 ("paused", 0, 0))
            trackers.control.until(lambda: len(list(descriptors.iterdir())) == baseline)

    def test_private_completion_requires_a_new_authorization_after_bad_certificate(self):
        dest = self.data / "received"
        dest.mkdir()
        with listen() as primary, listen() as backup, self.start(
                primary, backup=backup, mode="download", root=str(dest)) as tls:
            with self.announce(tls, b"started") as (sock, fields):
                self.assertGreater(int(fields[b"left"]), 0)
                key = fields[b"key"]
                trackers.reply(sock, interval=3600, **{"tracker id": IDENTITY})
            trackers.control.until(lambda: self.transfer()["tracker_success"] == 1)
            with connect(self.peer) as source:
                Seeder(self.f).serve(source, initiator=True)
            self.transfer("seeding")
            with primary.accept()[0] as raw, connect(self.peer) as live:
                wire = Wire(live)
                wire.handshake(self.f.info_hash, LEECH_ID, True)
                self.assertEqual(wire.receive(), b"\x05" + self.f.bitfield)
                wire.message(b"\x02")
                self.assertEqual(wire.receive(), b"\x01")
                raw.settimeout(2)
                with self.assertRaises((ssl.SSLError, ConnectionResetError)):
                    with self.wrong.wrap_socket(raw, server_side=True):
                        self.fail("completion used an untrusted tracker")
                # Disconnect before the backup authorizes anyone.
                live.settimeout(1)
                self.assertEqual(live.recv(1), b"")
            with trackers.announce(TLSListener(backup, self.valid), self.hash) as (sock, path, fields):
                self.assertIn("private tracker", self.transfer()["reason"])
                self.assertEqual(path, b"/backup")
                self.assertEqual(fields[b"left"], b"0")
                self.assertNotIn(b"trackerid", fields)
                check(fields[b"key"] == key, "transfer key changed during failover")
                trackers.reply(sock, interval=3600)
            trackers.control.until(lambda: self.transfer()["tracker_success"] == 2)
            self.assertEqual(self.transfer()["tracker_failure"], 1)
            self.assertFalse(select.select([primary, backup], [], [], 0.1)[0])

    def test_private_reannounce_loses_trust_when_certificate_changes(self):
        with listen() as listener, self.start(listener) as tls:
            with self.announce(tls, b"started") as (sock, _):
                trackers.reply(sock, interval=1)
            trackers.control.until(lambda: self.transfer()["tracker_success"] == 1)
            with connect(self.peer) as live:
                wire = Wire(live)
                wire.handshake(self.f.info_hash, LEECH_ID, True)
                self.assertEqual(wire.receive(), b"\x05" + self.f.bitfield)
                wire.message(b"\x02")
                self.assertEqual(wire.receive(), b"\x01")
                # Wait for the real 15-second minimum announce interval.
                listener.settimeout(21)
                with listener.accept()[0] as raw:
                    raw.settimeout(3)
                    with self.assertRaises((ssl.SSLError, ConnectionResetError)):
                        with self.wrong.wrap_socket(raw, server_side=True):
                            self.fail("unverified reannounce succeeded")
                live.settimeout(2)
                self.assertEqual(live.recv(1), b"")
            row = self.transfer()
            self.assertEqual((row["tracker_success"], row["tracker_failure"]), (1, 1))
            self.assertIn("certificate", row["tracker_status"])
            self.assertIn("private tracker", row["reason"])
            with connect(self.peer) as later:
                later.sendall(PROTOCOL + bytes(8) + self.f.info_hash + LEECH_ID)
                self.assertEqual(later.recv(1), b"")

    def test_hostname_never_dials_loopback(self):
        with listen() as ipv4, self.server():
            port = ipv4.getsockname()[1]
            with socket.create_server(("::1", port), family=socket.AF_INET6) as ipv6:
                url = f"https://localhost:{port}/announce?pass=do-not-log"
                self.metadata([[url.encode()]], private=True)
                self.f.info_hash = bytes.fromhex(self.hash)
                self.add(announce=True)
                self.assert_closed(ipv4, ipv6)

    def test_no_plaintext_redirect(self):
        with listen() as listener, listen() as target, self.start(listener) as tls:
            with self.announce(tls, b"started") as (sock, _):
                sock.sendall(b"HTTP/1.1 302 Found\r\nLocation: " + trackers.url(target, "other")
                             + b"\r\nContent-Length: 0\r\n\r\n")
            self.assert_closed(listener, target)

    def test_pause_during_client_hello_then_resume(self):
        with listen() as listener, self.start(listener) as tls:
            with listener.accept()[0] as pending:
                wire = Wire(pending, timeout=1)
                record = wire.read(5)
                self.assertEqual(record[0], 22)  # TLS handshake
                self.assertEqual(wire.read(int.from_bytes(record[3:], "big"))[0], 1)  # ClientHello
                self.action("pause")
                pending.settimeout(1)
                self.assertEqual(pending.recv(1), b"")
                row = self.transfer("paused")
                self.assertEqual((row["tracker_success"], row["tracker_failure"]), (0, 0))
            self.action("resume")
            with self.announce(tls, b"started") as (sock, _):
                trackers.reply(sock, 403)
            self.assert_closed(listener)
            self.assertIn("rejected", self.transfer()["tracker_status"])


if __name__ == "__main__":
    check(Path.cwd() == Path("/workspace") and socket.if_nameindex() == [(1, "lo")],
          "requires offline Dogrun with private loopback")
    unittest.main()
