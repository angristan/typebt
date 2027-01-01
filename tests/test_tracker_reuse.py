"""Serialized HTTPS announces on saturated, private Dogrun loopback."""
import hashlib
import os
import select
import socket
import sys
import tempfile
import unittest
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_daemon as control
from lab import HOST, Wire, bencode, check, listen, parse_query
from tls_lab import TLSListener, certificates

TARGET = b"/announce?pass=do-not-log%2b"
KEEP = b"Connection: keep-alive\r\n"


def response(tag=b"", connection=KEEP):
    body = {b"interval": 3600, b"peers": b""}
    if tag:
        body[b"tracker id"] = tag
    data = bencode(body)
    return b"HTTP/1.1 200 OK\r\n" + connection + b"Content-Length: %d\r\n\r\n" % len(data) + data


class ReuseHTTPS(control.DaemonHarness):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.ca, cls.valid, cls.wrong = certificates(Path(tmp.name))

    def seed(self, listener, n, kind="public"):
        name = f"seed-{n}"
        info = {b"length": 1, b"name": name.encode(), b"piece length": 1,
                b"pieces": hashlib.sha1(b"x").digest()}
        if kind == "private":
            info[b"private"] = 1
        if kind != "download":
            (self.data / name).write_bytes(b"x")
        target = TARGET.replace(b"%2b", b"%2B") if kind == "query" else TARGET
        url = f"https://{HOST}:{listener.getsockname()[1]}".encode() + target
        self.meta.write_bytes(bencode({b"info": info, b"announce": url}))
        self.add(mode="download" if kind == "download" else "seed", announce=True)
        return hashlib.sha1(bencode(info)).hexdigest()

    def read(self, sock, expected, keep=True, event=b"started", identity=None, target=TARGET):
        sock.settimeout(1.5)
        data = bytearray()
        while b"\r\n\r\n" not in data:
            block = sock.recv(4096)
            check(block and len(data) < 16384, "incomplete announce")
            data.extend(block)
        check(data.endswith(b"\r\n\r\n") and data.count(b"\r\n\r\n") == 1, "pipelined requests")
        first, rest = bytes(data).split(b"\r\n", 1)
        check(first.startswith(b"GET " + target + b"&") and first.endswith(b" HTTP/1.1"),
              "request URL changed")
        self.assertEqual(rest.lower().count(b"connection:"), 1)
        check((KEEP if keep else b"Connection: close\r\n") in rest, "unexpected persistence policy")
        fields = parse_query(first.split(b"?", 1)[1].split(b" ", 1)[0].decode("ascii"))
        check(fields[b"info_hash"].hex() == expected, "wrong torrent")
        check(fields.get(b"event") == event, "wrong event")
        check(fields.get(b"trackerid") == identity, "tracker ID crossed transfers")
        return fields[b"peer_id"], fields[b"key"]

    @contextmanager
    def queued(self, *, reuse=True, first="public", following=("public",)):
        # Hold fifteen handshakes. The next connection has an eligible
        # successor in the queue when its response arrives, even on a fast host.
        args = ["--reuse-https-trackers"] if reuse else []
        with patch.dict(os.environ, SSL_CERT_FILE=str(self.ca)), \
                self.server("--metrics", "--interface", "lo", *args), listen() as listener, ExitStack() as stack:
            tls = TLSListener(listener, self.valid)
            listener.settimeout(1)
            for i in range(15):
                self.seed(listener, i)
                pending = stack.enter_context(listener.accept()[0])
                wire = Wire(pending, timeout=1)
                header = wire.read(5)
                self.assertEqual(header[0], 22)
                self.assertEqual(wire.read(int.from_bytes(header[3:], "big"))[0], 1)
            ids = [self.seed(listener, 15, first)]
            sock = stack.enter_context(tls.accept()[0])
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            session = self.read(sock, ids[0], keep=reuse and first == "public")
            for n, kind in enumerate(following, 16):
                ids.append(self.seed(listener, n, kind))
            self.transfer("downloading" if kind == "download" else "seeding", ids[-1])
            self.assertFalse(select.select([listener], [], [], 0)[0])
            yield sock, tls, ids, session

    def successes(self, ids, reused):
        def counts():
            rows = {r["id"]: r for r in self.request()["transfers"]}
            return all(rows[k]["tracker_success"] == 1 and not rows[k]["tracker_failure"] for k in ids)
        control.until(counts)
        self.assertIn(f"typebt_tracker_https_reused_total {reused}\n".encode(), self.request("/metrics"))

    def test_separate_keys_ids_and_fresh_stops(self):
        with self.queued() as (sock, tls, ids, first):
            tags = [b"\x00&do-not-log", b"\xff=do-not-log"]
            sock.sendall(response(tags[0]))
            second = self.read(sock, ids[1])
            self.assertNotEqual(first[0], second[0])
            sock.sendall(response(tags[1]))
            self.assertEqual(sock.recv(1), b"")
            self.successes(ids, 1)
            for key, session, tag in zip(ids, [first, second], tags):
                self.action("pause", key)
                with tls.accept()[0] as stop:
                    observed = self.read(stop, key, False, b"stopped", tag)
                    check(session == observed, "tracker session changed")
                    stop.sendall(response())
                    self.assertEqual(stop.recv(1), b"")
                control.until(lambda: self.transfer("paused", key)["tracker_success"] == 2)

    def test_chain_has_a_hard_request_bound(self):
        with self.queued(following=("public",) * 32) as (sock, tls, ids, _):
            for i in range(1, 32):
                sock.sendall(response())
                self.read(sock, ids[i], keep=i != 31)
            sock.sendall(response())
            self.assertEqual(sock.recv(1), b"")
            with tls.accept()[0] as last:
                self.read(last, ids[32])
                last.sendall(response())
            self.successes(ids, 31)

    def fresh(self, *, reply=None, **options):
        with self.queued(**options) as (sock, tls, ids, _):
            sock.sendall(reply or response())
            self.assertEqual(sock.recv(1), b"")
            next_kind = options.get("following", ("public",))[0]
            with tls.accept()[0] as fresh:
                self.read(fresh, ids[1], keep=options.get("reuse", True) and next_kind in ("public", "query"),
                          target=TARGET.replace(b"%2b", b"%2B") if next_kind == "query" else TARGET)
                fresh.sendall(response())
            self.successes(ids, 0)

    def test_disabled_by_default(self):
        self.fresh(reuse=False)

    def test_private_request_never_offers_reuse(self):
        self.fresh(first="private")

    def test_private_never_inherits_a_public_socket(self):
        self.fresh(following=("private",))

    def test_query_spelling_must_match_exactly(self):
        self.fresh(following=("query",))

    def test_download_never_inherits_a_seed_socket(self):
        self.fresh(following=("download",))

    def test_server_must_explicitly_accept(self):
        self.fresh(reply=response(connection=b""))

    def test_interim_reply_prevents_reuse(self):
        self.fresh(reply=b"HTTP/1.1 103 Early Hints\r\n\r\n" + response())

    def test_pause_cancels_the_new_generation_only(self):
        with self.queued() as (sock, _, ids, _):
            sock.sendall(response())
            self.read(sock, ids[1])
            self.action("pause", ids[1])
            self.assertEqual(sock.recv(1), b"")
            self.successes(ids[:1], 1)
            row = self.transfer("paused", ids[1])
            self.assertEqual((row["tracker_failure"], row["tracker_success"]), (0, 0))

    def test_refusal_applies_to_the_new_request_only(self):
        with self.queued() as (sock, _, ids, _):
            sock.sendall(response())
            self.read(sock, ids[1])
            sock.sendall(b"HTTP/1.1 403 Forbidden\r\n" + KEEP + b"Content-Length: 0\r\n\r\n")
            self.assertEqual(sock.recv(1), b"")
            self.successes(ids[:1], 1)
            row = self.transfer("seeding", ids[1])
            self.assertEqual((row["tracker_failure"], row["tracker_success"]), (1, 0))
            self.assertIn("rejected", row["tracker_status"])


if __name__ == "__main__":
    check(Path.cwd() == Path("/workspace") and socket.if_nameindex() == [(1, "lo")],
          "requires offline Dogrun with private loopback")
    unittest.main()
