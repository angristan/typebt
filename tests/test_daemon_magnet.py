"""Offline daemon magnet admission: test_daemon_magnet.py DAEMON CLI INDEX."""
import hashlib
import http.client
import json
import select
import socket
import subprocess
import sys
import time
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_daemon as control
from interop import listening_port
from lab import BLOCK, HOST, PROTOCOL, SEED_ID, Fixture, Wire, bencode, listen, tracker
from reference_pex import decode
from reference_v2 import Torrent
from test_dht import Node


def endpoint(listener):
    return f"{HOST}:{listener.getsockname()[1]}"


def magnet(info):
    raw = bencode(info)
    topics = []
    if b"meta version" in info:
        topics.append("urn:btmh:1220" + hashlib.sha256(raw).hexdigest())
    if b"pieces" in info:
        topics.append("urn:btih:" + hashlib.sha1(raw).hexdigest())
    return "magnet:?xt=" + "&xt=".join(topics)


@contextmanager
def seed(meta, source):
    with subprocess.Popen([control.CLI, "seed", meta, source, "--listen", HOST + ":0"],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        try:
            yield f"{HOST}:{listening_port(proc.stdout)}"
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=4)


class DaemonMagnet(control.DaemonHarness):
    def body(self, listener, **changes):
        body = dict(metadata=magnet(self.f.info), root=str(self.data), mode="seed",
                    connect=endpoint(listener), announce=False, web_seed=False)
        body.update(changes)
        return body

    @contextmanager
    def post(self, body):
        # Keep the HTTP response unread while the test drives the peer socket.
        with closing(http.client.HTTPConnection(HOST, self.port, timeout=5)) as client:
            client.request("POST", "/v1/transfers", json.dumps(body), {
                "Authorization": "Bearer " + (self.state / "token").read_text().strip(),
                "Content-Type": "application/json",
            })
            yield client

    def result(self, client, status):
        with client.getresponse() as response:
            self.assertEqual(response.status, status)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(response.headers.get_content_type(), "application/json")
            raw = response.read()
            self.assertEqual(len(raw), int(response.headers["Content-Length"]))
            self.assertNotIn(b"do-not-log", raw)
            value = json.loads(raw)
            if status == 200:
                self.assertEqual(value, {"ok": True})
            else:
                self.assertIs(value["ok"], False)
                self.assertIsInstance(value["error"], str)
                self.assertTrue(value["error"].strip())

    def quiet(self, *sockets):
        self.assertFalse(select.select(sockets, [], [], 0)[0])

    def empty(self):
        self.assertEqual(self.request()["transfers"], [])
        self.assertFalse(list(self.state.glob("*.torrent")))
        manifest = self.state / "session.json"
        if manifest.exists():
            self.assertEqual(json.loads(manifest.read_bytes())["transfers"], [])

    @contextmanager
    def pending(self, info=None, *, offered=None, **changes):
        """Stop at a BEP 9 request. The caller controls the reply."""
        info = self.f.info if info is None else info
        raw = bencode(info if offered is None else offered)
        changes.setdefault("metadata", magnet(info))
        with listen() as listener, self.post(self.body(listener, **changes)) as client:
            listener.settimeout(4)
            with listener.accept()[0] as peer:
                wire = Wire(peer, timeout=16)
                hello = wire.read(68)
                self.assertEqual(hello[:20], PROTOCOL)
                self.assertEqual(hello[28:48], hashlib.sha1(bencode(info)).digest())
                self.assertTrue(hello[25] & 16)
                self.assertFalse(hello[27] & 1, "DHT advertised before authentication")
                wire.send(PROTOCOL + bytes(5) + b"\x10\0\0" + hello[28:48] + SEED_ID)
                greeting = wire.receive()
                self.assertEqual(greeting[:2], b"\x14\0")
                mapping = decode(greeting[2:])[b"m"]
                self.assertNotIn(b"ut_pex", mapping)
                local = bytes([20, mapping[b"ut_metadata"]])
                offer = {b"m": {b"ut_metadata": 73}, b"metadata_size": len(raw), b"reqq": 1}
                wire.message(b"\x14\0" + bencode(offer))

                def expect(index):
                    request = wire.receive()
                    self.assertEqual(request[:2], bytes([20, 73]))
                    self.assertEqual(decode(request[2:]), {b"msg_type": 0, b"piece": index})
                    self.quiet(client.sock)

                expect(0)

                def reply(reject=False, index=0):
                    if reject:
                        wire.message(local + bencode({b"msg_type": 2, b"piece": index}))
                    else:
                        header = {b"msg_type": 1, b"piece": index, b"total_size": len(raw)}
                        start = index * BLOCK
                        wire.message(local + bencode(header) + raw[start:start + BLOCK])
                        if start + BLOCK < len(raw):
                            expect(index + 1)

                yield client, peer, reply

    def test_known_private_transfer_and_hybrid_alias_never_dial(self):
        # A known private identity must not be sent over a manual handshake.
        # Cover both hybrid aliases and a second topic masked by a BTMH.
        sample = Torrent(hybrid=True, single=False)
        sample.write(self.data)
        info = {**sample.meta[b"info"], b"private": 1}
        raw = bencode(info)
        btih = "urn:btih:" + hashlib.sha1(raw).hexdigest()
        btmh = "urn:btmh:1220" + hashlib.sha256(raw).hexdigest()
        with tracker() as (url, _), listen() as listener, self.server():
            self.meta.write_bytes(bencode({**sample.meta, b"info": info, b"announce": url.encode()}))
            self.add(announce=True)
            self.hash = hashlib.sha1(raw).hexdigest()
            self.transfer("seeding")
            for topic in (btih, btmh, btmh + "&xt=" + btih, "urn:btmh:1220" + "0" * 64 + "&xt=" + btih):
                with self.subTest(topic=topic), self.post(self.body(listener, metadata="magnet:?xt=" + topic)) as client:
                    self.result(client, 409)
                    self.quiet(listener)
            self.assertTrue(self.transfer()["private_torrent"])

    def test_shutdown_drops_magnet_before_waiting_for_tracker(self):
        from test_trackers import exchange, reply, url

        with listen() as listener, self.server() as proc:
            self.meta.write_bytes(bencode({b"info": self.f.info, b"announce": url(listener, "announce")}))
            self.add(announce=True)
            with exchange(listener, self.hash) as (sock, _):
                reply(sock, interval=3600)
            control.until(lambda: self.transfer()["tracker_success"] == 1)
            with self.pending(Fixture(single=True).info) as (client, peer, _):
                proc.terminate()
                with exchange(listener, self.hash, b"stopped") as (sock, _):
                    # The stop request is still in flight, so the daemon is alive.
                    peer.settimeout(0.75)
                    client.sock.settimeout(0.75)
                    self.assertEqual(peer.recv(1), b"")
                    self.assertEqual(client.sock.recv(1), b"")
                    self.assertIsNone(proc.poll())
                    reply(sock)
                self.assertEqual(proc.wait(timeout=2), 0)

    def test_invalid_requests_and_viewer_never_dial(self):
        with self.server(), listen() as listener:
            body = self.body(listener)
            self.request("/v1/transfers", "POST", body, role="viewer-token", status=403)
            for changes in (dict(metadata="magnet:?xt=urn:btih:bad"),
                            dict(metadata="magnet:?xt=urn:unknown:123"),
                            dict(connect=""), dict(connect="localhost:1"),
                            dict(connect=HOST + ":0"), dict(mode="invalid"),
                            dict(root=str(self.state)), dict(announce=True), dict(web_seed=True)):
                with self.subTest(**changes), self.post({**body, **changes}) as client:
                    self.result(client, 400)
            self.quiet(listener)
            # Bound but not listening: no port reuse race on connection refusal.
            with socket.socket() as refused:
                refused.bind((HOST, 0))
                with self.post(self.body(refused)) as client:
                    self.result(client, 400)
            self.empty()

    def test_refusal_mismatch_and_private_never_discover(self):
        private = {**self.f.info, b"private": 1}
        other = {**self.f.info, b"name": b"other"}
        with Node() as node, listen() as tracker, self.server():
            hint = quote(f"http://{endpoint(tracker)}/announce?key=do-not-log", safe="")
            with self.pending(private) as (client, _, reply):
                reply()
                self.result(client, 400)
                self.empty()
            for case, info, offered in (("reject", self.f.info, None),
                                        ("mismatch", self.f.info, other),
                                        ("private", private, None)):
                with self.subTest(case=case), self.pending(
                    info, offered=offered, metadata=magnet(info) + "&tr=" + hint,
                    pex=True, dht=node.endpoint,
                ) as (client, _, reply):
                    self.empty()
                    self.quiet(node.sock, tracker)
                    reply(reject=case == "reject")
                    self.result(client, 400)
                    self.empty()
                    self.quiet(node.sock, tracker)

    def test_authenticated_seed_durable_before_ack_and_discovery(self):
        with Node() as node, listen() as tracker, self.server(killed=True):
            hint = quote(f"http://{endpoint(tracker)}/announce?key=do-not-log", safe="")
            uri = magnet(self.f.info) + "&tr=" + hint
            with self.pending(metadata=uri, pex=True, dht=node.endpoint) as (client, _, reply):
                self.empty()
                self.quiet(client.sock, node.sock, tracker)
                reply()
                self.result(client, 200)
                manifest = (self.state / "session.json").read_bytes()
                self.assertNotIn(b"magnet:", manifest)
                self.assertNotIn(b"do-not-log", manifest)
                entry, = json.loads(manifest)["transfers"]
                self.assertEqual(entry["id"], self.hash)
                saved, = self.state.glob("*.torrent")
                self.assertEqual(saved.read_bytes(), bencode({b"info": self.f.info}))
                node.query(self.peer, self.f.info_hash)
                row = self.transfer("seeding")
                self.assertTrue(row["pex"] and row["dht"])
                self.assertEqual(row["tracker_count"], 0)
                self.quiet(tracker)
        self.meta.unlink()
        with self.server():
            self.assertEqual(self.transfer("seeding")["tracker_count"], 0)

    def test_busy_slots_keep_control_live_and_recheck_duplicate_at_admission(self):
        other = Fixture(single=True)
        third = {**other.info, b"name": b"third"}
        with (self.server("--metrics"), self.pending() as (first, _, finish),
              self.pending(other.info) as (second, _, reject), listen() as unused):
            self.empty()
            self.assertIn(b'typebt_transfers{state="checking"} 0\n', self.request("/metrics"))
            with self.post(self.body(unused, metadata=magnet(third))) as busy:
                self.result(busy, 503)
            self.quiet(unused)
            self.add()
            self.transfer("seeding")
            self.quiet(first.sock, second.sock)
            finish()
            self.result(first, 409)
            reject(reject=True)
            self.result(second, 400)
            row, = self.request()["transfers"]
            self.assertEqual(row["id"], self.hash)
            saved, = self.state.glob("*.torrent")
            self.assertEqual(saved.read_bytes(), self.meta.read_bytes())

    def test_destination_created_during_negotiation_is_preserved(self):
        dest = self.data / "receiver"
        dest.mkdir()
        with self.server(), self.pending(mode="download", root=str(dest)) as (client, _, reply):
            self.assertFalse(list(dest.iterdir()))
            existing = dest / self.f.name
            existing.write_bytes(b"keep")
            reply()
            self.result(client, 409)
            self.empty()
            self.assertEqual(existing.read_bytes(), b"keep")
            self.assertEqual(list(dest.iterdir()), [existing])

    def test_control_disconnect_cancels_peer_and_allows_retry(self):
        with self.server():
            with self.pending() as (client, peer, _):
                client.close()
                peer.settimeout(1.5)
                self.assertEqual(peer.recv(1), b"")
            self.empty()
            with self.pending() as (client, _, reply):
                reply()
                self.result(client, 200)
                self.transfer("seeding")

    def test_termination_cancels_negotiation(self):
        with self.server() as proc, self.pending() as (_, peer, _):
            proc.terminate()
            self.assertEqual(proc.wait(timeout=1.5), 0)
            peer.settimeout(1)
            self.assertEqual(peer.recv(1), b"")
        with self.server():
            self.empty()

    def test_silent_peer_times_out_and_releases_capacity(self):
        with self.server(), listen() as listener, self.post(self.body(listener)) as client:
            start = time.monotonic()
            listener.settimeout(4)
            with listener.accept()[0] as peer:
                Wire(peer, timeout=3).read(68)
                self.result(client, 503)
                self.assertGreaterEqual(time.monotonic() - start, 1.5)
                peer.settimeout(1)
                self.assertEqual(peer.recv(1), b"")
            self.empty()
            with self.pending(), self.pending(Fixture(single=True).info):
                self.empty()

    def test_progress_does_not_extend_overall_deadline(self):
        info = {**self.f.info, b"extra": bytes(20 * BLOCK)}
        with self.server(), self.pending(info) as (client, _, reply):
            # Keep each request well inside the two-second inactivity timeout.
            # The next request confirms progress before another delay starts.
            start = time.monotonic()
            for index in range(13):
                if select.select([client.sock], [], [], 0.87)[0]:
                    break
                if time.monotonic() - start > 11.5:
                    break
                reply(index=index)
            self.result(client, 503)
            elapsed = time.monotonic() - start
            self.assertGreater(elapsed, 10.5)
            self.assertLess(elapsed, 13)
            self.empty()

    def test_seed_through_cli_stdin(self):
        with self.server(), seed(self.meta, self.data) as address:
            result = subprocess.run([control.CLI, "add", "-", self.data, "--state", self.state,
                                     "--connect", address], input=(magnet(self.f.info) + "\n").encode(),
                                    capture_output=True, timeout=16)
            self.assertEqual(result.returncode, 0)
            self.transfer("seeding")
            saved, = self.state.glob("*.torrent")
            self.assertEqual(saved.read_bytes(), bencode({b"info": self.f.info}))

    def test_download_v1_through_cli_stdin(self):
        dest = self.data / "receiver"
        dest.mkdir()
        with self.server(), seed(self.meta, self.data) as address:
            uri = magnet(self.f.info) + "&tr=http%3A%2F%2F127.0.0.1%3A1%2Fdo-not-log"
            result = subprocess.run([control.CLI, "add", "-", dest, "--state", self.state,
                                     "--connect", address, "--download"],
                                    input=(uri + "\n").encode(), capture_output=True, timeout=16)
            self.assertEqual(result.returncode, 0)
            self.assertNotIn(b"do-not-log", result.stdout + result.stderr)
            self.assertEqual(self.transfer("seeding")["format"], "v1")
            for name, content in self.f.verify(self.f.data).items():
                self.assertEqual((dest / self.f.name / name).read_bytes(), content)

    def download_v2(self, hybrid, *, btih_only=False):
        torrent = Torrent(hybrid=hybrid, single=False)
        source, dest = self.data / "source", self.data / "receiver"
        torrent.write(source)
        dest.mkdir()
        meta = source / "demo.torrent"
        meta.write_bytes(bencode(torrent.meta))
        info = torrent.meta[b"info"]
        digest = hashlib.sha256(bencode(info)).hexdigest()
        self.hash = torrent.info_hash.hex() if hybrid else digest
        with self.server(), seed(meta, source) as address:
            uri = "magnet:?xt=urn:btih:" + self.hash if btih_only else magnet(info)
            with self.post(dict(metadata=uri, root=str(dest), mode="download",
                                connect=address, announce=False, web_seed=False)) as client:
                self.result(client, 200)
            row = self.transfer("seeding")
            self.assertEqual(row["format"], "hybrid" if hybrid else "v2")
            self.assertEqual(row["info_hash_v2"], digest)
            torrent.verify_disk(dest)
            saved, = self.state.glob("*.torrent")
            self.assertEqual(decode(saved.read_bytes()), torrent.meta)

    def test_v2_download_with_piece_layers(self):
        self.download_v2(False)

    def test_hybrid_download_with_both_identities(self):
        self.download_v2(True)

    def test_hybrid_btih_only_reconnects_for_v2_layers(self):
        self.download_v2(True, btih_only=True)


if __name__ == "__main__":
    unittest.main()
