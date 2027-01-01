"""Silent size filter on a private UDP path: DAEMON CLI INDEX."""

import hashlib
import select
import socket
import sys
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from struct import pack

sys.path.insert(0, str(Path(__file__).resolve().parent))
import reference_clients as clients
import reference_ipv6 as ipv6
import test_daemon as control
import test_trackers as trackers
from lab import BLOCK, HOST, LEECH_ID, PROTOCOL, bencode, check, listen, tracker
from reference_utp import qb
from test_utp import DATA, RESET, STATE, SYN, Relay, endpoint, offline, packet, typebt, verify_files


class Attempt(Relay):
    """Keep the original DATA for *every* sequence, even if it never passes."""

    def __init__(self, sock, port, seed_dials, cap, change_after, temporary):
        super().__init__(sock, port, seed_dials, "silent")
        self.cap = cap
        self.change_after = change_after
        self.temporary = temporary
        self.offered = {}
        self.sent = self.maximum_after = 0
        self.failed = {}
        self.reset = False
        self.payload_limit = None

    def forward(self, raw, outgoing):
        kind, _, seq, _, body = packet(raw)
        if kind == RESET and outgoing == self.seed_dials:
            self.reset = True
        if kind == DATA and outgoing == self.seed_dials:
            if seq in self.offered:
                check(self.offered[seq] == body, f"changed committed bytes on retry {seq}")
            else:
                self.offered[seq] = body
                self.sent += len(body)
        if self.sent >= self.change_after:
            if outgoing == self.seed_dials:
                self.maximum_after = max(self.maximum_after, len(raw))
            if len(raw) > self.cap:
                check(outgoing == self.seed_dials and kind == DATA, "unexpected size filter loss")
                if self.temporary and self.failed:
                    lost, = self.failed
                    if seq != lost or self.failed[lost] >= 3:
                        return super().forward(raw, outgoing)
                self.failed[seq] = self.failed.get(seq, 0) + 1
                return
        super().forward(raw, outgoing)


def recover(sock, dialer, listener, seed_dials, fixture, done, snapshot, *, cap, attempts, timeout):
    """Drop three copies of one DATA, or keep the smaller cap across fresh SYNs."""
    host = sock.getsockname()[0]
    flows = {}
    start = time.monotonic()
    deadline = start + timeout
    before = 0
    try:
        while not done():
            if time.monotonic() >= deadline:
                raise TimeoutError("µTP recovery deadline")
            if not select.select([sock], [], [], 0.02)[0]:
                continue
            raw, sender = sock.recvfrom(65535)
            kind, cid, _, _, body = packet(raw)
            outgoing = sender[:2] == (host, dialer)
            check(outgoing or sender[:2] == (host, listener), "unknown peer")
            key = (cid - int(outgoing and kind != SYN)) & 65535
            if kind == SYN and key not in flows:
                check(outgoing and len(flows) < attempts, "unexpected dial")
                change = 0 if flows else len(fixture.data) // 3
                flows[key] = Attempt(sock, listener, seed_dials, cap, change, attempts == 1)
                before = snapshot()["uploaded"]
            check(key in flows, "unknown connection id")
            flow = flows[key]
            if outgoing == seed_dials and kind == DATA and len(body) >= 150:
                if flow.payload_limit is None:
                    peer, = snapshot()["peer_list"]
                    check(peer["transport"] == "utp", "left µTP")
                    flow.payload_limit = peer["utp_payload_limit"]
                check(len(body) <= flow.payload_limit, "exceeded the reported DATA ceiling")
            flow.route(raw, sender)
    finally:
        summary = [(p.maximum_after, sum(p.failed.values()), max(p.failed.values(), default=0),
                    p.reset) for p in flows.values()]
        print(f"  UDP cap={cap} elapsed={time.monotonic() - start:.3f}s "
              f"(max, drops, same seq, reset)={summary}", flush=True)

    check(len(flows) == attempts, "missing fresh connection")
    covered = bytearray(len(fixture.data))
    for i, peer in enumerate(flows.values()):
        delivered = 0
        check(peer.accepted, "missing SYN acknowledgement")
        check(peer.payload_limit is not None and 150 <= peer.payload_limit <= 1200 >> i,
              "wrong DATA ceiling")
        if peer.temporary:
            check(list(peer.failed.values()) == [3] and not peer.reset, "expected transient loss")
            seq, = peer.failed
            check(peer.streams[seed_dials].get(seq) == peer.offered[seq], "missing original DATA")
        elif i < attempts - 1:
            check(peer.reset and max(peer.failed.values(), default=0) >= 4,
                  "missing repeated loss and reset")
        else:
            check(peer.maximum_after <= cap and not peer.failed, "failed to reduce DATA")
        for outgoing in (False, True):
            stream = peer.stream(outgoing)
            check(stream[28:48] == fixture.info_hash, "wrong torrent after reconnect")
            if outgoing != seed_dials:
                continue
            for index, begin, payload in Relay.blocks(stream):
                offset = index * fixture.size + begin
                end = offset + len(payload)
                check(begin + len(payload) <= fixture.size and fixture.data[offset:end] == payload,
                      "wrong PIECE bytes")
                covered[offset:end] = b"\1" * len(payload)
                delivered += len(payload)
    check(all(covered), f"wire proof missing {len(covered) - sum(covered)} payload bytes")
    # Bytes already admitted by the old stream remain charged. Only new
    # PIECE payload from the final connection may increase this counter.
    check((before > 0) == (attempts > 1) and delivered > 0 and snapshot()["uploaded"] == before + delivered,
          "upload accounting changed across reconnect")


class PathHarness(control.DaemonHarness):
    def run_path(self, outbound, cap=626, attempts=2, *, reference=False, v6=False, private=False):
        dest = self.root / "download"
        dest.mkdir()
        host, bind = (ipv6.HOST, ipv6.BIND) if v6 else (HOST, f"{HOST}:0")
        with ExitStack() as stack:
            sock = stack.enter_context(endpoint(host))
            seed = stack.enter_context(self.server("--metrics", "--utp", "--interface", "lo",
                                                   "--listen", bind))
            relay = sock.getsockname()[1]
            if private:
                url, reports = stack.enter_context(tracker(relay))
                self.f.info[b"private"] = 1
                self.f.info_hash = hashlib.sha1(bencode(self.f.info)).digest()
                self.hash = self.f.info_hash.hex()
                self.meta = self.f.write(self.data, url)
                self.add(announce=True)
            else:
                self.add(connect=bind[:-1] + str(relay) if outbound else "")
            self.transfer("seeding")
            if v6:
                client = ipv6.qb(self.root / "receiver", dest, self.f, download=True, utp=True)
            elif reference:
                client = qb(self.root / "receiver", dest, self.f, False, None if outbound else relay)
            else:
                client = typebt(control.CLI, self.root, self.meta, dest, False,
                                None if outbound else relay)
            with client as (receiver, remote, *records):
                def done():
                    check(seed.poll() is None, "seed exited")
                    if reference:
                        check(receiver.poll() is None, "qBittorrent exited")
                        return clients.completed(records[0])
                    return receiver.poll() is not None

                dialer, listener = (self.peer, remote) if outbound else (remote, self.peer)
                timeout = 180 if reference and not outbound else 16 * max(attempts - 1, 1) + 4
                recover(sock, dialer, listener, outbound, self.f, done, self.transfer,
                        cap=cap, attempts=attempts, timeout=timeout)
                if not reference:
                    self.assertEqual(receiver.returncode, 0)
            if private:
                self.assertEqual([r.get(b"event") for r in reports], [b"started"])
                self.assertTrue(self.transfer()["private_torrent"])
            self.assertEqual(self.request()["interface_status"], "bound")
            self.action("pause")
            metrics = self.request("/metrics")
            self.assertIn(b"typebt_utp_size_errors_total 0\n", metrics)
            self.assertIn(b"typebt_utp_timeouts_total 0\n", metrics)
            self.assertIn(b"typebt_utp_buffered_bytes 0\n", metrics)
            self.assertIn(f"typebt_utp_path_fallbacks_total {attempts - 1}\n".encode(), metrics)
            self.assertIn(f"typebt_utp_path_reconnects_total {attempts - 1}\n".encode(), metrics)
        verify_files(dest, self.f)
        if v6:
            ipv6.recheck(control.CLI, self.root, self.meta, dest, self.f, utp=True)
        elif reference:
            with qb(self.root / "recheck", dest, self.f, True):
                print("  fresh qBittorrent recheck OK", flush=True)


class Recovery(PathHarness):
    def test_temporary_loss(self):
        self.run_path(True, attempts=1)

    def test_outbound_seed(self):
        self.run_path(True)

    def test_inbound_seed(self):
        self.run_path(False)


class ExtendedRecovery(PathHarness):
    def test_floor(self):
        self.run_path(True, cap=176, attempts=4)

    def test_qbittorrent(self):
        self.run_path(True, reference=True)

    def test_qbittorrent_dials(self):
        self.run_path(False, reference=True)

    def test_tracker_private(self):
        self.run_path(True, reference=True, private=True)

    def test_ipv6(self):
        self.run_path(True, reference=True, v6=True)

    def test_tracker_revocation(self):
        # Advertise a real UDP endpoint. Let the tracker authorize one
        # connection, then revoke access while its replacement is live.
        with listen() as listener, endpoint() as sock, self.server("--metrics", "--utp"):
            trackers.TierTests.metadata(self, [[trackers.url(listener, "announce")]], private=True)
            self.add(announce=True)
            sock.connect((HOST, self.peer))
            sock.settimeout(12)
            with trackers.exchange(listener, self.hash) as (request, _):
                compact = socket.inet_aton(HOST) + pack("!H", sock.getsockname()[1])
                trackers.reply(request, peers=compact)

            def receive_hello(window):
                kind, cid, seq, _, _ = packet(sock.recv(65535))
                self.assertEqual((kind, seq), (SYN, 1))
                sock.send(pack("!BBHIIIHH", 33, 0, cid, 1, 0, 65536, 17, 1))
                kind, reply, seq, _, body = packet(sock.recv(65535))
                self.assertEqual((kind, reply, seq), (DATA, (cid + 1) & 65535, 2))
                self.assertEqual(body[28:48].hex(), self.hash)
                hello = PROTOCOL + bytes(8) + bytes.fromhex(self.hash) + LEECH_ID
                block = pack("!IBIBIII", 1, 2, 13, 6, 0, 0, BLOCK)
                sock.send(pack("!BBHIIIHH", 1, 0, cid, 2, 0, window, 17, 2) + hello + block)
                return cid, body

            old, _ = receive_hello(65536)
            seen = {}
            for _ in range(32):
                kind, cid, seq, _, body = packet(sock.recv(65535))
                self.assertEqual(cid, (old + 1) & 65535)
                if kind == RESET:
                    break
                self.assertIn(kind, (STATE, DATA))
                if kind == DATA:
                    seen[seq] = seen.get(seq, 0) + 1
            else:
                self.fail("no RESET before reconnect")
            self.assertGreaterEqual(max(seen.values()), 4)
            fresh, original = receive_hello(0)
            self.assertNotEqual(fresh, old)
            control.until(lambda: self.transfer()["peers"] == 1)
            peer, = self.transfer()["peer_list"]
            self.assertEqual((peer["source"], peer["utp_payload_limit"]), ("tracker", 600))
            with trackers.exchange(listener, self.hash, None, timeout=16) as (request, _):
                # The zero window permits persist probes. Drain these
                # before the refusal and verify they repeat the handshake.
                while select.select([sock], [], [], 0)[0]:
                    kind, cid, seq, _, body = packet(sock.recv(65535))
                    self.assertEqual(cid, (fresh + 1) & 65535)
                    if kind == DATA:
                        self.assertEqual((seq, body), (2, original))
                    else:
                        self.assertEqual(kind, STATE)
                trackers.reply(request, **{"failure reason": b"do-not-log"})
            control.until(lambda: self.transfer()["tracker_failure"] == 1)
            row = self.transfer()
            self.assertEqual((row["peers"], row["connecting"]), (0, 0))
            self.assertIn("rejected", row["tracker_status"])
            # Reopen credit on the obsolete channel. No peer work can
            # resume and no new SYN can come from the retained hint.
            sock.send(pack("!BBHIIIHH", 33, 0, fresh, 3, 0, 65536, 18, 2))
            end = time.monotonic() + 2
            while time.monotonic() < end and select.select([sock], [], [], max(0, end - time.monotonic()))[0]:
                self.assertEqual(packet(sock.recv(65535))[0], STATE)
            self.assertIn(b"typebt_utp_path_reconnects_total 1\n", self.request("/metrics"))
            self.assertEqual(self.transfer()["uploaded"], row["uploaded"])


if __name__ == "__main__":
    offline()
    unittest.main(defaultTest="Recovery")
