"""Offline BEP 5/32 checks: tests/test_dht.py DAEMON CLI INDEX [unittest selectors].

All discovery nodes, TCP peers, and trackers live on private Dogrun loopback.
"""
import hashlib
import select
import socket
import subprocess
import struct
import sys
import time
import unittest
from contextlib import ExitStack
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_daemon as control  # consumes DAEMON, CLI and INDEX, guarded unittest.main()
from lab import HOST, PROTOCOL, Leecher, Seeder, Wire, bencode, check, connect, listen, tracker
from reference_pex import decode
from reference_v2 import Torrent

TOKEN = b"\xff\x00dht:\x80"
WAIT = 6


def compact(address):
    host, port = address[:2]
    family = socket.AF_INET6 if host == "::1" else socket.AF_INET
    check(host in (HOST, "::1"), "non-loopback contact")
    return socket.inet_pton(family, host) + struct.pack("!H", port)


class Node:
    """One explicit, scripted DHT node. Never resolve or follow received addresses."""

    def __init__(self, ipv6=False):
        self.family = socket.AF_INET6 if ipv6 else socket.AF_INET
        self.host = "::1" if ipv6 else HOST
        self.sock = socket.socket(self.family, socket.SOCK_DGRAM)
        self.sock.bind((self.host, 0))
        self.sock.settimeout(WAIT)
        self.address = self.sock.getsockname()[:2]
        self.endpoint = ("[::1]" if ipv6 else HOST) + ":" + str(self.address[1])
        self.id = hashlib.sha1(compact(self.address)).digest()
        self.node_key = b"nodes6" if ipv6 else b"nodes"

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.sock.close()

    def metainfo(self):
        return [self.host.encode(), self.address[1]]

    def contact(self):
        return self.id + compact(self.address)

    def query(self, port, digest, method=b"get_peers"):
        raw, sender = self.sock.recvfrom(65535)
        check(sender[:2] == (self.host, port), "query did not use the listening socket")
        check(len(raw) <= 1500, "oversized local KRPC query")
        msg = decode(raw)
        check(msg.get(b"y") == b"q" and msg.get(b"q") == method, f"expected {method!r}")
        check(msg.get(b"ro") == 1, "read-only client missing ro flag")
        tx, args = msg[b"t"], msg[b"a"]
        check(isinstance(tx, bytes) and tx, "missing binary transaction ID")
        check(isinstance(args[b"id"], bytes) and len(args[b"id"]) == 20, "bad node ID")
        check(args[b"info_hash"] == digest and len(digest) == 20, "wrong discovery identity")
        if method == b"get_peers" and b"want" in args:
            want = b"n6" if self.family == socket.AF_INET6 else b"n4"
            check(isinstance(args[b"want"], list) and want in args[b"want"], "wrong want family")
        if method == b"announce_peer":
            check(args[b"token"] == TOKEN, "wrong announce token")
            check(args[b"port"] == port, "wrong advertised peer port")
        return tx, args[b"id"]

    def reply(self, port, tx, fields, source=None):
        body = {b"t": tx, b"y": b"r", b"r": {b"id": self.id, **fields}}
        (source or self).sock.sendto(bencode(body), (self.host, port))


class FixtureTests(unittest.TestCase):
    def test_krpc_round_trip_and_compact_contacts(self):
        for ipv6 in (False, True):
            with self.subTest(ipv6=ipv6), Node(ipv6) as node, Node(ipv6) as peer:
                packed = bytes(15) + b"\1" if ipv6 else b"\x7f\0\0\1"
                expected = node.id + packed + struct.pack("!H", node.address[1])
                self.assertEqual(node.contact(), expected)
                digest = bytes(range(20))
                args = {b"id": peer.id, b"info_hash": digest, b"want": [b"n6" if ipv6 else b"n4"]}
                for method, tx in ((b"get_peers", b"\0\xff"), (b"announce_peer", b"\x80B")):
                    if method == b"announce_peer":
                        args = {b"id": peer.id, b"info_hash": digest,
                                b"port": peer.address[1], b"token": TOKEN}
                    raw = bencode({b"t": tx, b"y": b"q", b"q": method, b"a": args, b"ro": 1})
                    peer.sock.sendto(raw, node.address)
                    self.assertEqual(node.query(peer.address[1], digest, method), (tx, peer.id))
                    node.reply(peer.address[1], tx, {b"token": TOKEN})
                    reply, addr = peer.sock.recvfrom(1500)
                    self.assertEqual(addr[:2], node.address)
                    self.assertEqual(decode(reply), {b"t": tx, b"y": b"r",
                                                      b"r": {b"id": node.id, b"token": TOKEN}})

    def test_bad_wire_identity_token_and_advertised_port(self):
        with Node() as node, Node() as peer:
            port = peer.address[1]
            args = {b"id": peer.id, b"info_hash": bytes(20), b"port": port, b"token": TOKEN}
            for override, error in (({b"info_hash": bytes(32)}, "identity"),
                                    ({b"port": 0}, "advertised"), ({b"token": b"x"}, "token")):
                raw = bencode({b"t": b"x", b"y": b"q", b"q": b"announce_peer", b"ro": 1,
                               b"a": {**args, **override}})
                peer.sock.sendto(raw, node.address)
                with self.assertRaisesRegex(ValueError, error):
                    node.query(port, bytes(20), b"announce_peer")


class Discovery(control.DaemonHarness):
    def quiet(self, *sockets, seconds=1.2):
        ready, _, _ = select.select(sockets, [], [], seconds)
        self.assertFalse(ready, "unexpected discovery traffic")

    def snapshot(self, state=None):
        row = self.transfer(state)
        self.assertIs(row["dht"], True)
        self.assertIsInstance(row["dht_status"], str)
        for key in ("dht_queries", "dht_replies", "dht_dials"):
            self.assertIs(type(row[key]), int)
            self.assertGreaterEqual(row[key], 0)
        return row

    def test_default_off_ignores_metainfo_nodes(self):
        with Node() as node, self.server():
            self.meta.write_bytes(bencode({b"info": self.f.info, b"nodes": [node.metainfo()]}))
            self.add()
            self.assertNotIn("dht", self.transfer("seeding"))
            self.quiet(node.sock)
            self.action("remove")

    def test_explicit_empty_is_off(self):
        with Node(True) as node, self.server("--listen", "[::1]:0"):
            self.meta.write_bytes(bencode({b"info": self.f.info, b"nodes": [node.metainfo()]}))
            self.add(dht="")
            self.assertNotIn("dht", self.transfer("seeding"))
            self.quiet(node.sock)

    def private(self, node, url):
        info = {**self.f.info, b"private": 1}
        self.hash = hashlib.sha1(bencode(info)).hexdigest()
        self.meta.write_bytes(bencode({b"info": info, b"announce": url.encode(),
                                       b"nodes": [node.metainfo()]}))

    def test_private_transfer_never_bootstraps(self):
        with Node() as node, tracker() as (url, records), self.server():
            self.private(node, url)
            self.add(announce=True)
            self.assertNotIn("dht", self.transfer("seeding"))
            control.until(lambda: records)
            self.quiet(node.sock)

    def test_reject_private_opt_in_before_tracker_or_dht(self):
        with Node() as node, tracker() as (url, records), self.server():
            self.private(node, url)
            self.add(announce=True, dht=node.endpoint, status=400)
            self.assertEqual(len(self.request()["transfers"]), 0)
            self.quiet(node.sock, seconds=0.3)
            self.assertFalse(records)

    def test_reject_invalid_or_wrong_family(self):
        with Node() as node, Node(True) as other, self.server():
            for value in (True, 7, [node.endpoint], "localhost:1234", "127.0.0.1:0",
                          "127.0.0.1:65536", "127.0.0.2:1234", "127.0.0.1:01234",
                          other.endpoint, " " + node.endpoint,
                          node.endpoint + "," + node.endpoint):
                with self.subTest(value=value):
                    self.add(dht=value, status=400)
                # If an invalid add succeeded, avoid testing duplicate-transfer
                # conflicts instead of the remaining validation cases.
                if self.request()["transfers"]:
                    self.action("remove")
            self.quiet(node.sock, other.sock, seconds=0.3)
        with Node() as node, self.server("--listen", "[::1]:0"):
            self.add(dht=node.endpoint, status=400)
            self.assertEqual(len(self.request()["transfers"]), 0)
            self.quiet(node.sock, seconds=0.3)

    def test_download_ignores_unmatched_replies_and_filters_self(self):
        dest = self.data / "received"
        dest.mkdir()
        with Node() as node, Node() as other, listen() as trap, listen() as seed, self.server():
            self.add(mode="download", root=str(dest), dht=node.endpoint)
            tx, client_id = node.query(self.peer, self.f.info_hash)
            poison = {b"values": [compact(trap.getsockname())], b"token": TOKEN}
            node.reply(self.peer, tx, poison, source=other)
            node.reply(self.peer, bytes([tx[0] ^ 1]) + tx[1:], poison)
            self.quiet(trap, node.sock, other.sock, seconds=0.2)
            row = self.snapshot()
            self.assertEqual((row["dht_replies"], row["dht_dials"]), (0, 0))
            peers = [compact((HOST, self.peer)), compact(seed.getsockname())]
            node.reply(self.peer, tx, {b"values": peers, b"token": TOKEN})
            announce, identity = node.query(self.peer, self.f.info_hash, b"announce_peer")
            self.assertEqual(identity, client_id)
            node.reply(self.peer, announce, {})
            with seed.accept()[0] as sock:
                Seeder(self.f).serve(sock)
            row = self.snapshot("seeding")
            self.assertGreaterEqual(row["dht_queries"], 1)
            self.assertGreaterEqual(row["dht_replies"], 1)
            self.assertEqual(row["dht_dials"], 1)
            self.quiet(trap, seconds=0.2)
            parts = [(dest / self.f.name / name).read_bytes() for name, *_ in self.f.files]
            self.f.verify(b"".join(parts))

    def follow(self, fixture, ipv6=False):
        with Node(ipv6) as first, Node(ipv6) as second, \
                socket.create_server((first.host, 0), family=first.family) as remote, \
                self.server("--listen", "[::1]:0" if ipv6 else HOST + ":0"):
            remote.settimeout(WAIT)
            self.add(dht=first.endpoint)
            tx, identity = first.query(self.peer, fixture.info_hash)
            first.reply(self.peer, tx, {first.node_key: second.contact(), b"token": TOKEN})
            query, next_id = second.query(self.peer, fixture.info_hash)
            self.assertEqual(identity, next_id)
            peer = compact(remote.getsockname())
            second.reply(self.peer, query, {b"token": TOKEN, b"values": [peer]})
            announce, next_id = second.query(self.peer, fixture.info_hash, b"announce_peer")
            self.assertEqual(identity, next_id)
            second.reply(self.peer, announce, {})
            announce, _ = first.query(self.peer, fixture.info_hash, b"announce_peer")
            first.reply(self.peer, announce, {})
            with remote.accept()[0] as sock:
                Leecher(fixture).download(sock, initiator=False)
            row = self.snapshot("seeding")
            self.assertGreaterEqual(row["dht_queries"], 2)
            self.assertGreaterEqual(row["dht_replies"], 2)
            self.assertEqual(row["dht_dials"], 1)

    def test_bep32_ipv6_node_and_peer(self):
        self.follow(self.f, ipv6=True)

    def v2(self, hybrid):
        sample = Torrent(hybrid=hybrid, single=True)
        sample.write(self.data)
        self.meta.write_bytes(bencode(sample.meta))
        info = bencode(sample.meta[b"info"])
        digest = (hashlib.sha1 if hybrid else hashlib.sha256)(info).digest()
        self.assertEqual(sample.info_hash, digest[:20])
        self.hash = digest.hex()
        return sample

    def test_pure_v2_truncated_sha256(self):
        self.follow(self.v2(False))

    def test_hybrid_primary_sha1(self):
        self.follow(self.v2(True))

    def test_hybrid_dials_the_v2_swarm_advertised_by_the_node(self):
        sample = self.v2(True)
        alt = hashlib.sha256(bencode(sample.meta[b"info"])).digest()[:20]
        with Node() as node, listen() as remote, self.server("--metrics"):
            self.add(dht=node.endpoint)
            for identity in (sample.info_hash, alt):
                tx, _ = node.query(self.peer, identity)
                peers = [compact(remote.getsockname())] if identity == alt else []
                node.reply(self.peer, tx, {b"nodes": b"", b"token": TOKEN, b"values": peers})
                announce, _ = node.query(self.peer, identity, b"announce_peer")
                node.reply(self.peer, announce, {})
            sample.info_hash = alt
            with remote.accept()[0] as sock:
                Leecher(sample).download(sock, initiator=False)
                row = self.snapshot("seeding")
                self.assertEqual(row["peer_list"][0]["protocol"], "v2")
                self.assertEqual(row["peer_list"][0]["source"], "dht")
                self.assertEqual(row["dht_status"], "Announce confirmed")
                self.assertEqual((row["dht_queries"], row["dht_replies"], row["dht_dials"]), (4, 4, 1))

    def test_hybrid_pex_keeps_upgrade_optional_regardless_of_referrer(self):
        sample = self.v2(True)
        alt = hashlib.sha256(bencode(sample.meta[b"info"])).digest()[:20]
        with self.server("--metrics"):
            self.add(pex=True)
            self.transfer("seeding")
            for referrer, answer, flags in ((alt, sample.info_hash, b"\x80"), (sample.info_hash, alt, b"\x00")):
                with self.subTest(flags=flags), listen() as other, connect(self.peer) as upstream:
                    source = Wire(upstream, WAIT)
                    source.send(PROTOCOL + bytes(5) + b"\x10\0\0" + referrer + b"-PX0001-123456789012")
                    self.assertEqual(source.read(68)[28:48], referrer)
                    self.assertEqual(source.receive(), b"\x05" + sample.bitfield)
                    self.assertEqual(decode(source.receive()[2:])[b"m"][b"ut_pex"], 1)
                    source.message(b"\x14\0" + bencode({b"m": {b"ut_pex": 44}}))
                    source.message(b"\x14\x01" + bencode({b"added": compact(other.getsockname()), b"added.f": flags}))
                    with other.accept()[0] as peer:
                        wire = Wire(peer, WAIT)
                        hello = wire.read(68)
                        self.assertEqual(hello[28:48], sample.info_hash)
                        self.assertTrue(hello[27] & 16)
                        wire.send(PROTOCOL + bytes(8) + answer + b"-PX0002-123456789012")
                        self.assertEqual(wire.receive(), b"\x05" + sample.bitfield)
                        row = self.transfer()
                        remote = next(p for p in row["peer_list"] if p["source"] == "pex")
                        self.assertEqual(remote["protocol"], sample.ids[answer])
                        msg = source.receive()
                        self.assertEqual(msg[:2], b"\x14\x2c")
                        self.assertEqual(decode(msg[2:]), {b"added": compact(other.getsockname()), b"added.f": b"\x10"})
                control.until(lambda: not self.transfer()["peers"])

    def test_usable_contacts_do_not_wait_for_unrelated_referrals(self):
        with Node() as first, Node() as slow, listen() as remote, self.server():
            self.add(dht=first.endpoint)
            tx, _ = first.query(self.peer, self.f.info_hash)
            peer = compact(remote.getsockname())
            first.reply(self.peer, tx, {b"values": [peer], b"nodes": slow.contact(), b"token": TOKEN})
            q, _ = slow.query(self.peer, self.f.info_hash)
            self.assertTrue(select.select([remote], [], [], 1)[0], "waiting for an unrelated node")
            with remote.accept()[0] as sock:
                Leecher(self.f).download(sock, initiator=False)
            # Even a now-disconnected peer must not spend two attempts in this lookup.
            control.until(lambda: not self.snapshot()["peers"])
            slow.reply(self.peer, q, {b"values": [peer], b"token": TOKEN})
            for node in (first, slow):
                announce, _ = node.query(self.peer, self.f.info_hash, b"announce_peer")
                node.reply(self.peer, announce, {})
            control.until(lambda: self.snapshot()["dht_status"] == "Announce confirmed")
            self.assertEqual(self.snapshot()["dht_dials"], 1)
            self.quiet(remote, seconds=0.1)

    def test_contact_after_four_failed_dials_gets_the_next_turn(self):
        dest = self.data / "received"
        dest.mkdir()
        with Node() as node, listen() as seed, self.server(), ExitStack() as ports:
            # Reserve four ports without listening, so they always refuse TCP.
            unavailable = []
            for _ in range(4):
                sock = ports.enter_context(socket.socket())
                sock.bind((HOST, 0))
                unavailable.append(compact(sock.getsockname()))
            contacts = unavailable + [compact(seed.getsockname())]
            self.add(mode="download", root=str(dest), dht=node.endpoint)
            for turn in range(2):
                if turn:
                    self.assertTrue(select.select([node.sock], [], [], 20)[0], "no retry of untried contacts")
                tx, _ = node.query(self.peer, self.f.info_hash)
                with Node() as referral, Node() as slow:
                    node.reply(self.peer, tx, {b"values": contacts[:3], b"nodes": referral.contact(),
                                               b"token": TOKEN})
                    query, _ = referral.query(self.peer, self.f.info_hash)
                    if not turn:
                        control.until(lambda: self.snapshot()["dht_dials"] == 3)
                    else:
                        self.assertEqual(self.snapshot()["dht_dials"], 4)
                    # A duplicate in the second response must not consume
                    # another dial or shift the cursor into the wrong suffix.
                    referral.reply(self.peer, query, {b"values": contacts[2:], b"token": TOKEN,
                                                     b"nodes": slow.contact()})
                    # No unrelated query can hold up the next untried seed.
                    pending, _ = slow.query(self.peer, self.f.info_hash)
                    if turn:
                        self.assertTrue(select.select([seed], [], [], 1)[0], "suffix blocked by referral")
                    slow.reply(self.peer, pending, {b"nodes": b"", b"token": TOKEN})
                    for responder in (node, referral, slow):
                        announce, _ = responder.query(self.peer, self.f.info_hash, b"announce_peer")
                        responder.reply(self.peer, announce, {})
                if not turn:
                    control.until(lambda: self.snapshot()["dht_status"] == "Announce confirmed")
                    self.assertEqual(self.snapshot()["dht_dials"], 4)
                    self.quiet(seed, seconds=0.15)
            with seed.accept()[0] as peer:
                Seeder(self.f).serve(peer, initiator=False)
            self.assertEqual(self.snapshot("seeding")["dht_dials"], 5)
            self.f.verify(b"".join((dest / self.f.name / name).read_bytes() for name, *_ in self.f.files))

    def test_peer_slot_pressure_retains_a_contact_until_capacity_returns(self):
        with Node() as node, listen() as target, self.server("--metrics"), ExitStack() as connected:
            for i in range(4):
                name = f"busy-{i}"
                info = {b"name": name.encode(), b"piece length": 16384, b"length": 1,
                        b"pieces": hashlib.sha1(b"a").digest()}
                (self.data / name).write_bytes(b"a")
                self.meta.write_bytes(bencode({b"info": info}))
                self.hash = hashlib.sha1(bencode(info)).hexdigest()
                self.add(dht=node.endpoint)
                key = bytes.fromhex(self.hash)
                tx, _ = node.query(self.peer, key)
                with ExitStack() as group:
                    listeners = [group.enter_context(listen()) for _ in range(4)]
                    node.reply(self.peer, tx, {b"values": [compact(s.getsockname()) for s in listeners],
                                               b"token": TOKEN})
                    ack, _ = node.query(self.peer, key, b"announce_peer")
                    node.reply(self.peer, ack, {})
                    for j, server in enumerate(listeners):
                        sock = connected.enter_context(server.accept()[0])
                        wire = Wire(sock, WAIT)
                        self.assertEqual(wire.read(68)[28:48], key)
                        wire.send(PROTOCOL + bytes(8) + key + f"-PX0001-{4*i+j:012d}".encode())
                        self.assertEqual(wire.receive(), b"\x05\x80")
            self.meta = self.f.write(self.data, "http://127.0.0.1:1/announce")
            self.hash = self.f.info_hash.hex()
            self.add(dht=node.endpoint)
            tx, _ = node.query(self.peer, self.f.info_hash)
            node.reply(self.peer, tx, {b"values": [compact(target.getsockname())], b"token": TOKEN})
            ack, _ = node.query(self.peer, self.f.info_hash, b"announce_peer")
            node.reply(self.peer, ack, {})
            control.until(lambda: self.snapshot()["dht_replies"] == 2)
            self.assertEqual(self.snapshot()["dht_dials"], 0)
            self.quiet(target, seconds=0.15)
            # Waiting for a peer slot must not consume a KRPC lookup slot.
            # Fill the other 15 with distinct torrents, then announce one more.
            wanted = self.hash
            with listen() as other:
                for i in range(16):
                    name = f"waiting-{i}"
                    info = {b"name": name.encode(), b"piece length": 16384, b"length": 1,
                            b"pieces": hashlib.sha1(b"a").digest()}
                    (self.data / name).write_bytes(b"a")
                    self.meta.write_bytes(bencode({b"info": info}))
                    key = hashlib.sha1(bencode(info)).digest()
                    # A hint duplicating a configured endpoint needs no queue
                    # slot or retry, even while every DHT peer slot is busy.
                    if i < 15:
                        self.add(dht=node.endpoint)
                        contacts = [compact(other.getsockname())]
                    else:
                        self.add(dht=node.endpoint, connect=f"{HOST}:{target.getsockname()[1]}")
                        contacts = [compact(target.getsockname())]
                        direct = connected.enter_context(target.accept()[0])
                        wire = Wire(direct, WAIT)
                        self.assertEqual(wire.read(68)[28:48], key)
                        wire.send(PROTOCOL + bytes(8) + key + b"-PX0001-111111111111")
                        self.assertEqual(wire.receive(), b"\x05\x80")
                    tx, _ = node.query(self.peer, key)
                    node.reply(self.peer, tx, {b"values": contacts, b"token": TOKEN})
                    ack, _ = node.query(self.peer, key, b"announce_peer")
                    node.reply(self.peer, ack, {})
                    if not i:
                        pause = key.hex()
                    elif i == 1:
                        remove = key.hex()
                control.until(lambda: self.transfer(hash_=key.hex())["dht_replies"] == 2)
                self.assertIn(b"\ntypebt_dht_lookups 0\n", self.request("/metrics"))
                self.assertIn(b"\ntypebt_dht_dial_batches 16\n", self.request("/metrics"))
                self.action("pause", pause)
                self.action("remove", remove)
                self.assertIn(b"\ntypebt_dht_dial_batches 14\n", self.request("/metrics"))
                self.quiet(other, seconds=0.1)
            self.hash = wanted
            sock.close()
            self.assertTrue(select.select([target], [], [], 3)[0], "available slot left unused")
            with target.accept()[0] as peer:
                Leecher(self.f).download(peer, initiator=False)
            self.assertEqual(self.snapshot()["dht_dials"], 1)

    def test_cli_reports_a_busy_udp_port_once_and_keeps_tcp_available(self):
        with Node() as busy, Node() as node, subprocess.Popen(
                [control.CLI, "seed", self.meta, self.data, "--listen", busy.endpoint, "--dht", node.endpoint],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
            try:
                self.assertTrue(select.select([child.stdout], [], [], 4)[0])
                self.assertEqual(child.stdout.readline(), f"listening {busy.endpoint}\n".encode())
                self.assertTrue(select.select([child.stderr], [], [], 2)[0], "missing DHT diagnostic")
                self.assertIn(b"UDP port", child.stderr.readline())
                with connect(busy.address[1]) as sock:
                    Leecher(self.f).download(sock)
                self.quiet(node.sock, child.stderr, seconds=0.3)
            finally:
                child.terminate()
                child.wait(timeout=5)

    def test_cli_and_shared_utp_discovery_socket(self):
        dest = self.data / "received"
        dest.mkdir()
        with Node() as node, self.server("--metrics", "--utp"), subprocess.Popen(
                [control.CLI, "download", self.meta, dest, "--utp"], stdout=subprocess.PIPE,
                stderr=subprocess.PIPE) as child:
            try:
                from interop import listening_port
                port = listening_port(child.stdout)
                self.cli("add", self.meta, self.data, "--dht", node.endpoint)
                tx, _ = node.query(self.peer, self.f.info_hash)
                node.reply(self.peer, tx, {b"values": [compact((HOST, port))], b"token": TOKEN})
                announce, _ = node.query(self.peer, self.f.info_hash, b"announce_peer")
                node.reply(self.peer, announce, {})
                self.assertEqual(child.wait(timeout=8), 0)
                data = b"".join((dest / self.f.name / name).read_bytes() for name, *_ in self.f.files)
                self.f.verify(data)
                row = self.snapshot("seeding")
                self.assertEqual(row["uploaded"], len(data))
                self.assertEqual((row["dht_queries"], row["dht_replies"], row["dht_dials"]), (2, 2, 1))
                self.assertNotIn(b"typebt_utp_sent_total 0\n", self.request("/metrics"))
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait()

    def test_invalid_referral_identity_missing_token_and_duplicate_reply(self):
        with Node() as a, Node() as b, listen() as trap, self.server("--metrics"):
            self.add(dht=a.endpoint)
            tx, local = a.query(self.peer, self.f.info_hash)
            poison = {b"values": [compact(trap.getsockname())]}
            a.reply(self.peer, tx, poison)  # no token
            a.reply(self.peer, tx, {**poison, b"token": TOKEN, b"id": local})
            a.reply(self.peer, tx, {b"token": TOKEN, b"nodes": b.contact()})
            a.reply(self.peer, tx, {**poison, b"token": TOKEN})
            q, _ = b.query(self.peer, self.f.info_hash)
            b.reply(self.peer, q, {**poison, b"token": TOKEN, b"id": a.id})
            self.quiet(trap, a.sock, b.sock, seconds=0.15)
            b.reply(self.peer, q, {b"token": TOKEN, b"nodes": b""})
            for node in (a, b):
                ack, _ = node.query(self.peer, self.f.info_hash, b"announce_peer")
                node.reply(self.peer, ack, {})
            control.until(lambda: self.snapshot()["dht_status"] == "Announce confirmed")
            self.action("remove")
            metrics = self.request("/metrics")
            for name, total in (("queries", 4), ("replies", 4), ("ignored", 4), ("dials", 0), ("timeouts", 0)):
                self.assertIn(f"\ntypebt_dht_{name}_total {total}\n".encode(), metrics)
            self.assertIn(b"\ntypebt_dht_lookups 0\n", metrics)
            self.assertNotIn(a.endpoint.encode(), metrics)
            self.assertNotIn(self.hash.encode(), metrics)

    def test_udp_port_unavailable_does_not_change_transport_or_fallback(self):
        with Node() as busy, Node() as node, listen() as remote, self.server("--listen", busy.endpoint):
            self.add(dht=node.endpoint, connect=f"{HOST}:{remote.getsockname()[1]}")
            with remote.accept()[0] as sock:
                Leecher(self.f).download(sock, initiator=False)
            row = self.snapshot("seeding")
            self.assertEqual(row["dht_queries"], 0)
            self.assertIn("UDP port", row["dht_status"])
            self.quiet(node.sock, seconds=0.2)

    def test_swap_removal_keeps_correct_active_transaction_and_pauses_release_udp(self):
        with Node() as node, self.server("--metrics"):
            self.add(dht=node.endpoint)
            first, primary = self.hash, self.f.info_hash
            a, _ = node.query(self.peer, primary)
            sample = self.v2(False)
            self.add(dht=node.endpoint)
            b, _ = node.query(self.peer, sample.info_hash)
            self.assertNotEqual(a, b)
            self.action("remove", first)
            node.reply(self.peer, a, {b"nodes": b"", b"token": TOKEN})
            node.reply(self.peer, b, {b"nodes": b"", b"token": TOKEN})
            ack, _ = node.query(self.peer, sample.info_hash, b"announce_peer")
            node.reply(self.peer, ack, {})
            control.until(lambda: self.snapshot()["dht_status"] == "Announce confirmed")
            row = self.snapshot("seeding")
            self.assertEqual((row["dht_queries"], row["dht_replies"]), (2, 2))
            self.action("pause")
            self.assertEqual(self.snapshot("paused")["dht_status"], "Discovery paused")
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.bind((HOST, self.peer))

    def test_shared_bootstrap_keeps_concurrent_transfers_and_slots_distinct(self):
        with Node() as node, self.server("--metrics"):
            requests = {}
            for i in range(17):
                name = f"small-{i}"
                info = {b"name": name.encode(), b"piece length": 16384, b"length": 1,
                        b"pieces": hashlib.sha1(b"a").digest()}
                (self.data / name).write_bytes(b"a")
                self.meta.write_bytes(bencode({b"info": info}))
                self.hash = hashlib.sha1(bencode(info)).hexdigest()
                self.add(dht=node.endpoint)
                if i < 16:
                    tx, _ = node.query(self.peer, bytes.fromhex(self.hash))
                    self.assertNotIn(tx, requests.values())
                    requests[self.hash] = tx
            self.snapshot("seeding")
            self.quiet(node.sock, seconds=0.1)
            self.assertIn(b"\ntypebt_dht_lookups 16\n", self.request("/metrics"))
            self.action("pause", next(iter(requests)))
            tx, _ = node.query(self.peer, bytes.fromhex(self.hash))
            node.reply(self.peer, tx, {b"nodes": b"", b"token": TOKEN})
            announce, _ = node.query(self.peer, bytes.fromhex(self.hash), b"announce_peer")
            node.reply(self.peer, announce, {})
            control.until(lambda: self.snapshot()["dht_replies"] == 2)
            for row in self.request()["transfers"]:
                if row["id"] != self.hash:
                    self.assertEqual(row["dht_replies"], 0)

    def test_explicit_tcp_peers_do_not_enable_dht(self):
        # Exercise the same wire oracle without a node or enabled DHT. This
        # distinguishes handshake/identity failures from lookup failures.
        with self.server():
            for hybrid in (False, True):
                with self.subTest(hybrid=hybrid), listen() as remote:
                    sample = self.v2(hybrid)
                    self.add(connect=f"{HOST}:{remote.getsockname()[1]}")
                    with remote.accept()[0] as sock:
                        Leecher(sample).download(sock, initiator=False)
                    self.assertNotIn("dht", self.transfer("seeding"))
                    self.action("remove")

    def test_pause_resume_restart_remove_and_late_replies(self):
        with Node() as node, listen() as trap:
            late = {b"values": [compact(trap.getsockname())], b"token": TOKEN}
            with self.server():
                self.add(dht=node.endpoint)
                tx, _ = node.query(self.peer, self.f.info_hash)
                self.snapshot("seeding")
                self.action("pause")
                self.transfer("paused")
                node.reply(self.peer, tx, late)
                self.quiet(node.sock, trap)
            self.meta.unlink()
            with self.server():
                self.transfer("paused")
                self.quiet(node.sock, trap)
                self.action("resume")
                node.query(self.peer, self.f.info_hash)
                self.snapshot("seeding")
            with self.server():
                tx, _ = node.query(self.peer, self.f.info_hash)
                self.snapshot("seeding")
                self.action("remove")
                node.reply(self.peer, tx, late)
                self.assertFalse(self.request()["transfers"])
                self.quiet(node.sock, trap)
            with self.server():
                self.assertFalse(self.request()["transfers"])
                self.quiet(node.sock, trap, seconds=0.3)

    def test_silent_node_retries_stay_bounded(self):
        with Node() as node, self.server():
            self.add(dht=node.endpoint)
            node.query(self.peer, self.f.info_hash)
            queries = 1
            deadline = time.monotonic() + 2.5
            while (remaining := deadline - time.monotonic()) > 0:
                if select.select([node.sock], [], [], remaining)[0]:
                    node.query(self.peer, self.f.info_hash)
                    queries += 1
                    self.assertLessEqual(queries, 8, "runaway bootstrap retries")
            row = self.snapshot("seeding")
            self.assertGreaterEqual(row["dht_queries"], 1)
            self.assertLessEqual(row["dht_queries"], 8)
            self.assertEqual((row["dht_replies"], row["dht_dials"]), (0, 0))

    def test_duplicate_node_cycle_is_bounded(self):
        with Node() as first, Node() as second, self.server():
            self.add(dht=first.endpoint)
            tx, _ = first.query(self.peer, self.f.info_hash)
            first.reply(self.peer, tx, {b"nodes": second.contact() * 8, b"token": TOKEN})
            query, _ = second.query(self.peer, self.f.info_hash)
            second.reply(self.peer, query, {b"nodes": first.contact() * 8, b"token": TOKEN})
            # Each node receives at most one lookup and one announcement.
            for node in (first, second):
                announce, _ = node.query(self.peer, self.f.info_hash, b"announce_peer")
                node.reply(self.peer, announce, {})
            self.quiet(first.sock, second.sock, seconds=0.3)
            row = self.snapshot("seeding")
            self.assertEqual((row["dht_queries"], row["dht_replies"]), (4, 4))
            self.assertEqual(row["dht_dials"], 0)


if __name__ == "__main__":
    check(Path.cwd() == Path("/workspace") and socket.if_nameindex() == [(1, "lo")],
          "requires offline Dogrun with private loopback")
    unittest.main()
