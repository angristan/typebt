"""Offline Linux interface policy: test_interface.py DAEMON CLI INDEX."""

import json
import select
import socket
import struct
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_daemon as control
import test_webseed as http
from interop import listening_port
from lab import HOST, Leecher, bencode, listen
from test_dht import Node
from test_trackers import exchange, reply, url
from reference_v2 import Torrent

PIN = ("--interface", "lo")
INVALID = (("--interface",), ("--interface", ""), ("--interface", "eth0"),
           ("--interface", "LO"), (*PIN, *PIN))


@unittest.skipUnless(sys.platform == "linux", "Linux interface binding")
class Interface(control.DaemonHarness):
    def setUp(self):
        self.assertEqual(socket.if_nameindex(), [(1, "lo")], "requires private loopback lab")
        super().setUp()
        self.dest = self.root / "received"
        self.dest.mkdir()
        self.uri = "magnet:?xt=urn:btih:" + self.hash

    def reject(self, *args):
        result = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=3)
        self.assertGreater(result.returncode, 0)
        self.assertFalse(result.stdout, "unexpected output before rejection")
        self.assertFalse(b"do-not-log" in result.stderr, "tracker query leaked")

    def test_control_reports_current_binding(self):
        for options in ((), PIN):
            with self.subTest(pinned=bool(options)), self.server("--metrics", *options):
                for snapshot in (self.request(), json.loads(self.cli("status", "--json"))):
                    if options:
                        self.assertEqual(snapshot["interface"], "lo")
                        self.assertEqual(snapshot["interface_status"], "bound")
                    else:
                        self.assertFalse("interface" in snapshot)
                        self.assertNotIn("interface_status", snapshot)
                samples = [line for line in self.request("/metrics").splitlines()
                           if line.startswith(b"typebt_interface_bound")]
                self.assertEqual(samples, [b"typebt_interface_bound 1" if options
                                           else b"typebt_interface_bound 0"])
                self.assertEqual(b'Swarm interface: "lo" (required)' in self.cli("status"), bool(options))
        with self.server("--metrics"):
            self.assertEqual(self.request()["interface"], "lo")
            metrics = self.request("/metrics")
            self.assertIn(b"typebt_interface_bound 1\n", metrics)
            self.assertIn(b"typebt_interface_required 1\n", metrics)
            self.assertIn(b"typebt_interface_holds_total 0\n", metrics)

    def test_pinned_session_cannot_silently_lose_its_device(self):
        manifest = self.state / "session.json"
        with listen() as peer:
            endpoint = f"{HOST}:{peer.getsockname()[1]}"
            with self.server():
                self.add()
                self.transfer("seeding")
            before = json.loads(manifest.read_bytes())
            self.assertEqual(before["version"], 1)
            with self.server(*PIN, killed=True):
                self.transfer("seeding")
            saved = json.loads(manifest.read_bytes())
            self.assertEqual(saved, dict(before, version=2, interface="lo"))
            saved["transfers"][0]["connect"] = endpoint
            missing = dict(saved)
            del missing["interface"]
            for bad in (missing, dict(saved, interface=""), dict(saved, interface="other"),
                        dict(saved, version=1), dict(saved, version=42)):
                manifest.write_text(json.dumps(bad))
                for flags in ((), PIN):
                    self.reject(*self.args, *flags)
                    self.assertFalse(select.select([peer], [], [], 0)[0])
                    self.assertEqual(json.loads(manifest.read_bytes()), bad)
            manifest.write_text(json.dumps(saved))
            with self.server():
                self.assertEqual(self.request()["interface"], "lo")
                with peer.accept()[0] as sock:
                    Leecher(self.f).download(sock, initiator=False)
                self.action("pause")
            self.assertEqual(json.loads(manifest.read_bytes())["interface"], "lo")

    def download(self, endpoint, *options):
        result = subprocess.run([control.CLI, "download", self.meta, self.dest, *PIN,
                                 "--connect", endpoint, *options], capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0)
        payload = self.dest / self.f.name
        self.f.verify(b"".join((payload / name).read_bytes() for name, *_ in self.f.files))

    def test_pinned_seed_magnet_and_download(self):
        with subprocess.Popen([control.CLI, "seed", self.meta, self.data, *PIN],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as seed:
            try:
                endpoint = f"{HOST}:{listening_port(seed.stdout)}"
                result = subprocess.run([control.CLI, "magnet", "-", "--connect", endpoint, *PIN],
                                        input=self.uri.encode(), capture_output=True, timeout=6)
                self.assertEqual(result.returncode, 0)
                self.assertTrue(result.stdout == bencode({b"info": self.f.info}),
                                "incorrect magnet metainfo")
                self.download(endpoint)
            finally:
                seed.kill()
                seed.wait(timeout=4)

    def test_pinned_utp(self):
        with self.server(*PIN, "--utp", "--metrics"):
            self.add()
            self.transfer("seeding")
            self.download(f"{HOST}:{self.peer}", "--utp")
            self.assertRegex(self.request("/metrics"), rb"(?m)^typebt_utp_sent_total [1-9]\d*$")

    def test_pinned_udp_tracker_and_outgoing_seed(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as tracker, listen() as peer:
            tracker.bind((HOST, 0))
            tracker.settimeout(4)
            self.meta = self.f.write(self.data, f"udp://{HOST}:{tracker.getsockname()[1]}/announce")
            with self.server(*PIN):
                self.add(announce=True)
                for event in (2, 3):
                    request, sender = tracker.recvfrom(1024)
                    magic, command, tx = struct.unpack("!QII", request)
                    self.assertEqual((magic, command, sender[0]), (0x41727101980, 0, HOST))
                    tracker.sendto(struct.pack("!IIQ", 0, tx, 42), sender)
                    announce, origin = tracker.recvfrom(1024)
                    self.assertEqual(origin, sender)
                    conn, command, tx = struct.unpack("!QII", announce[:16])
                    self.assertEqual((conn, command, len(announce)), (42, 1, 98))
                    self.assertEqual(announce[16:36], self.f.info_hash)
                    self.assertEqual(int.from_bytes(announce[80:84], "big"), event)
                    self.assertEqual(int.from_bytes(announce[-2:], "big"), self.peer)
                    compact = socket.inet_aton(HOST) + struct.pack("!H", peer.getsockname()[1])
                    tracker.sendto(struct.pack("!IIIII", 1, tx, 120, 1, 1) + compact, sender)
                    if event == 2:
                        with peer.accept()[0] as sock:
                            Leecher(self.f).download(sock, initiator=False)
                        self.action("pause")

    def test_daemon_btih_magnet_reconnects_for_hybrid_layers(self):
        torrent = Torrent(hybrid=True, single=False)
        source, dest = self.data / "source", self.data / "receiver"
        torrent.write(source)
        dest.mkdir()
        meta = source / "demo.torrent"
        meta.write_bytes(bencode(torrent.meta))
        self.hash = torrent.info_hash.hex()
        with self.server(*PIN), subprocess.Popen(
            [control.CLI, "seed", meta, source, *PIN], stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as seed:
            try:
                address = f"{HOST}:{listening_port(seed.stdout)}"
                uri = "magnet:?xt=urn:btih:" + self.hash
                self.request("/v1/transfers", "POST", dict(metadata=uri, root=str(dest),
                             mode="download", connect=address, announce=False, web_seed=False))
                self.assertEqual(self.transfer("seeding")["format"], "hybrid")
                torrent.verify_disk(dest)
            finally:
                seed.kill()
                seed.wait(timeout=4)

    def test_pinned_http_download(self):
        with listen() as mirror, self.server(*PIN):
            self.content = self.f.data
            http.WebSeed.metadata(self, [mirror])
            self.add(mode="download", web_seed=True)
            for start in range(0, len(self.content), 8 * 16384):
                with http.WebSeed.accept(self, mirror) as (conn, lo, hi):
                    self.assertEqual(lo, start)
                    self.assertEqual(hi, min(start + 8 * 16384, len(self.content)) - 1)
                    conn.sendall(http.response(len(self.content), lo, hi) + self.content[lo:hi + 1])
            self.assertEqual(self.transfer("seeding")["web_seed_bytes"], len(self.content))
            self.assertTrue((self.data / "example").read_bytes() == self.content)

    def test_control_startup_error_preserves_unpinned_library(self):
        manifest = self.state / "session.json"
        with self.server():
            self.add()
            self.transfer("seeding")
        before = manifest.read_bytes()
        with listen() as busy:
            self.reject(*self.args, *PIN, "--http", f"{HOST}:{busy.getsockname()[1]}")
        self.assertEqual(manifest.read_bytes(), before)
        with self.server():
            self.assertNotIn("interface", self.request())

    def test_pinned_ipv6_listener(self):
        if not socket.has_ipv6:
            self.skipTest("IPv6 unavailable")
        try:
            with socket.socket(socket.AF_INET6) as probe:
                probe.bind(("::1", 0))
        except OSError:
            self.skipTest("IPv6 loopback unavailable")
        with self.server(*PIN, "--listen", "[::1]:0"):
            self.add()
            self.transfer("seeding")
            with socket.create_connection(("::1", self.peer), timeout=4) as peer:
                Leecher(self.f).download(peer)
            self.download(f"[::1]:{self.peer}", "--listen", "[::1]:0")

    def test_invalid_cli_options_before_peer_contact(self):
        with listen() as peer:
            endpoint = f"{HOST}:{peer.getsockname()[1]}"
            for command in (("seed", self.meta, self.data), ("download", self.meta, self.dest),
                            ("magnet", self.uri)):
                for options in INVALID:
                    with self.subTest(command=command[0], options=options):
                        self.reject(control.CLI, *command, "--connect", endpoint, *options)
                        self.assertFalse(select.select([peer], [], [], 0)[0], "unexpected dial")

    def test_loopback_policy_still_applies(self):
        for host in ("localhost", "127.0.0.2"):
            endpoint = f"{host}:1"
            with self.subTest(endpoint=endpoint):
                self.reject(control.CLI, "seed", self.meta, self.data, *PIN, "--connect", endpoint)
                self.reject(control.CLI, "magnet", self.uri, *PIN, "--connect", endpoint)
                self.reject(*self.args, *PIN, "--listen", f"{host}:0")

    def test_invalid_restore_before_dial_or_discovery(self):
        with listen() as peer, Node() as node, listen() as tracker:
            self.f.write(self.data, url(tracker, "announce").decode())
            with self.server():
                self.add()
                self.transfer("seeding")
            # Arm all sources after shutdown so no previous traffic can mask a dial.
            path = self.state / "session.json"
            saved = json.loads(path.read_bytes())
            saved["transfers"][0].update(connect=f"{HOST}:{peer.getsockname()[1]}",
                                         announce=True, dht=node.endpoint)
            path.write_text(json.dumps(saved))
            for options in INVALID:
                with self.subTest(options=options):
                    self.reject(*self.args, *options)
                    self.assertFalse(select.select([peer, node.sock, tracker], [], [], 0)[0],
                                     "network contact during rejected restore")
                    self.assertFalse((self.state / "endpoint").exists())

            with self.server(*PIN):
                self.transfer("seeding")
                node.query(self.peer, self.f.info_hash)
                with exchange(tracker, self.hash) as (sock, _):
                    reply(sock, interval=3600)
                with peer.accept()[0] as sock:
                    Leecher(self.f).download(sock, initiator=False)


if __name__ == "__main__":
    unittest.main()
