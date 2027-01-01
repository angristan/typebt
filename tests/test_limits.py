"""Authenticated session caps and upload pacing on private loopback: DAEMON CLI INDEX."""

import json
import select
import subprocess
import sys
import time
import unittest
from pathlib import Path
from struct import pack

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_daemon as control
import test_swarm
import test_swarm_utp
import test_webseed
from interop import listening_port
from lab import BLOCK, LEECH_ID, PROTOCOL, Fixture, Wire, connect
from test_utp import endpoint, offline

ROUTE = "/v1/limits"
MAX = 4194304


class Limits(control.DaemonHarness):
    metrics = test_webseed.WebSeed.metrics
    expect = test_swarm.Swarm.expect

    def current(self):
        value = self.request(ROUTE)
        self.assertRegex(value["version"], r"^[0-9a-f]{16}$")
        self.assertEqual(value, self.request()["limits"])
        return value

    def set_limits(self, up=0, down=0):
        before = self.current()
        body = dict(before, upload_kib_s=up, download_kib_s=down)
        self.assertEqual(self.request(ROUTE, "POST", body), {"ok": True})
        now = self.current()
        self.assertEqual(now, dict(body, version=now["version"]))
        self.assertEqual(now["version"] == before["version"], body == before)
        return now

    def test_strict_writes_versions_roles_and_quiet_deltas(self):
        with self.server("--metrics"):
            self.request(ROUTE, role=None, status=401)
            self.add()
            row = self.transfer("seeding")
            first = self.request()
            limits = self.current()
            self.assertEqual(limits, dict(upload_kib_s=0, download_kib_s=0, version=limits["version"]))
            self.assertEqual(limits, self.request(ROUTE, role="viewer-token"))
            self.assertEqual(limits, self.request(role="viewer-token")["limits"])
            self.request(ROUTE, "POST", dict(limits, upload_kib_s=1), role="viewer-token", status=403)
            self.request(ROUTE, "POST", limits, role=None, status=401)
            for value in (None, {}, [], dict(limits, extra=True), dict(limits, version="A" * 16),
                          dict(limits, version=""), dict(limits, version=123)):
                self.request(ROUTE, "POST", value, status=400)
            for field in ("upload_kib_s", "download_kib_s"):
                partial = limits.copy()
                del partial[field]
                self.request(ROUTE, "POST", partial, status=400)
                for value in (False, None, "1", 1.1, -1, MAX + 1, 2 ** 64):
                    self.request(ROUTE, "POST", {**limits, field: value}, status=400)
            self.assertEqual(limits, self.current())
            after = self.set_limits(MAX, 1)
            self.metrics(upload_limit_bytes_per_second=2**32, download_limit_bytes_per_second=1024)
            self.assertEqual(after, self.set_limits(MAX, 1))
            self.request(ROUTE, "POST", limits, status=409)
            delta = self.request("/v1/snapshot?since=" + first["cursor"])
            self.assertEqual(delta["base_cursor"], first["cursor"])
            self.assertEqual(delta["limits"], after)
            self.assertEqual(delta["transfers"], [])
            # Session and transfer edits use independent versions.
            self.action("pause", body={"version": row["action_version"]})
            self.assertEqual(self.current(), after)

    def test_cli_partial_edit_read_only_and_conflict(self):
        with self.server():
            self.assertIn(b"unlimited", self.cli("limits", "--viewer"))
            self.assertEqual(self.cli("limits", "--upload-kib-s", "15"), b"Accepted.\n")
            first = self.current()
            self.assertEqual(json.loads(self.cli("limits", "--json", "--viewer")), first)
            self.assertIn(first["version"].encode(), self.cli("limits"))
            reply = self.cli("limits", "--version", first["version"], "--download-kib-s", "7", "--json")
            self.assertEqual(json.loads(reply), {"ok": True})
            self.cli("limits", "--upload-kib-s", "0", "--version", first["version"], status=1)
            self.assertEqual(self.current()["upload_kib_s"], 15)
            self.assertIn("Session limits: ↓ 7 KiB/s · ↑ 15 KiB/s".encode(), self.cli("status", "--viewer"))
            for flags in (("--version", first["version"]), ("--viewer", "--download-kib-s", "2"),
                          ("--upload-kib-s", "3", "--viewer"), ("--upload-kib-s", "2", "--upload-kib-s", "1")):
                self.cli("limits", *flags, status=2)
            for value in ("", "1KiB", "+1", "-1", "3.5", " 12", "1e2", str(MAX + 1)):
                self.cli("limits", "--download-kib-s", value, status=2)
            self.assertEqual(self.current()["download_kib_s"], 7)
            self.cli("limits", "--upload-kib-s", "0", "--download-kib-s", "0")
            self.assertEqual(self.current()["download_kib_s"], 0)

    def test_durable_selection_interface_migration_and_restart(self):
        manifest = self.state / "session.json"
        dest = self.data / "dst"
        dest.mkdir()
        with self.server(killed=True):
            self.request("/v1/transfers/paused", "POST",
                         dict(metadata=str(self.meta), root=str(dest), mode="download"))
            self.assertTrue(self.transfer("paused")["can_select_files"])
            self.cli("priority", self.hash, "0", "skip")
            selected = self.transfer("paused")["selection"]
            self.assertEqual(json.loads(manifest.read_bytes())["version"], 3)
            before = self.set_limits(1, MAX)
        saved = json.loads(manifest.read_bytes())
        self.assertEqual(saved["version"], 5)
        self.assertEqual(saved["limits"], dict(upload_kib_s=1, download_kib_s=MAX))
        with self.server("--interface", "lo", killed=True):
            self.assertEqual(self.transfer("paused")["selection"], selected)
            self.assertEqual(self.current()["upload_kib_s"], 1)
            self.assertEqual(self.current()["download_kib_s"], MAX)
            self.request(ROUTE, "POST", before, status=409)
        pinned = json.loads(manifest.read_bytes())
        self.assertEqual(pinned, dict(saved, version=6, interface="lo"))
        with self.server():
            self.assertEqual(self.request()["interface"], "lo")
            self.assertEqual(self.transfer("paused")["selection"], selected)
            self.set_limits()
            self.action("remove")
        empty = json.loads(manifest.read_bytes())
        self.assertEqual(empty, dict(version=6, interface="lo", transfers=[],
                                     limits=dict(upload_kib_s=0, download_kib_s=0)))

    def test_corrupt_or_downgraded_limits_stop_restore(self):
        with self.server("--interface", "lo"):
            self.set_limits(52, 33)
        path = self.state / "session.json"
        saved = json.loads(path.read_bytes())
        self.assertEqual(saved["version"], 6)
        for bad in (dict(saved, limits=None), dict(saved, limits={"upload_kib_s": 9}),
                    {k: v for k, v in saved.items() if k != "limits"},
                    {k: v for k, v in saved.items() if k != "interface"},
                    dict(saved, limits=dict(saved["limits"], download_kib_s=MAX + 1)),
                    dict(saved, version=2), dict(saved, version=4), dict(saved, version=5)):
            raw = json.dumps(bad).encode()
            path.write_bytes(raw)
            result = subprocess.run(self.args, capture_output=True, timeout=3)
            self.assertGreater(result.returncode, 0)
            self.assertEqual(result.stdout, b"")
            self.assertEqual(path.read_bytes(), raw)

    def reader(self, wire, image):
        wire.handshake(image.info_hash, LEECH_ID, True)
        self.assertEqual(wire.receive(), b"\x05" + image.bitfield)
        wire.message(b"\x02")
        self.assertEqual(wire.receive(), b"\x01")

    def packet(self, offset, length=BLOCK, command=6):
        return pack("!IBIII", 13, command, offset // self.f.size, offset % self.f.size, length)

    def reply(self, wire, offset, size=BLOCK, image=None):
        image = image or self.f
        frame = wire.receive()
        self.assertEqual(frame[:9], pack("!BII", 7, offset // image.size, offset % image.size))
        self.assertEqual(frame[9:], image.data[offset:offset + size])

    def limited(self, key=None, **expected):
        def match():
            row = self.transfer(hash_=key)
            if (row.get("upload_limited") and row["upload_state"] == "rate_limit"
                    and all(row[name] == value for name, value in expected.items())):
                return row

        row = control.until(match)
        self.assertEqual((row["heading"], row["inspect"]), ("Upload limit", "peers"))
        self.assertIn("upload limit", row["reason"])
        self.assertTrue(any(p.get("upload_limited") for p in row["peer_list"]))
        return row

    def test_cancel_releases_turn_before_read_and_partial_tail_is_charged(self):
        with self.server("--metrics"), connect(self.peer) as sock:
            self.add()
            self.transfer("seeding")
            self.set_limits(1)
            w = Wire(sock, 8)
            self.reader(w, self.f)
            w.send(self.packet(0) + self.packet(self.f.size))
            self.reply(w, 0)
            pending = self.limited()
            self.assertEqual((pending["pending"], pending["seed_read_bytes"]), (1, self.f.size))
            self.assertEqual(pending["io"]["pending_bytes"], BLOCK)
            self.metrics(upload_limited_transfers=1, upload_limit_bytes_per_second=1024)
            self.assertIn(b'typebt_upload_transfers{state="rate_limit"} 1\n', self.request("/metrics"))
            self.assertFalse(select.select([sock], [], [], 0.06)[0])
            w.send(self.packet(self.f.size, command=8) + self.packet(3, length=256))
            self.reply(w, 3, 256)
            row = self.transfer()
            self.assertEqual((row["uploaded"], row["canceled"], row["cache_misses"]), (BLOCK + 256, 1, 1))
            self.assertFalse(row.get("upload_limited"))
            self.assertFalse(row["peer_list"][0].get("upload_limited"))
            self.metrics(upload_limited_transfers=0)

    def test_aggregate_tcp_utp_fairness_and_disable(self):
        other = Fixture(single=True)
        path = other.write(self.data, "http://127.0.0.1:1/announce")
        with self.server("--utp", "--metrics"), connect(self.peer) as sock, endpoint() as udp:
            self.add()
            self.add(metadata=str(path))
            self.transfer("seeding")
            key = other.info_hash.hex()
            self.transfer("seeding", key)
            a, b = Wire(sock, 12), test_swarm_utp.Peer(udp, self.peer)
            self.reader(a, self.f)
            self.reader(b, other)
            # Keep two active slots and exhaust the initial block.
            self.set_limits(2)
            a.send(b"".join(self.packet(i * BLOCK) for i in range(4)))
            self.reply(a, 0)
            self.limited()
            b.send(self.packet(0) + self.packet(BLOCK))
            self.limited(key)
            self.metrics(upload_limited_transfers=2)
            self.assertFalse(select.select([sock], [], [], 0.08)[0])
            start = time.monotonic()
            self.set_limits(64)
            self.reply(a, BLOCK)
            self.reply(b, 0, image=other)
            self.assertGreaterEqual(time.monotonic() - start, 0.43)
            # Older TCP demand gets one block before the waiting µTP peer.
            # The latter must not wait for the TCP queue to drain.
            self.assertEqual(self.transfer()["uploaded"], 2 * BLOCK)
            self.set_limits()
            self.reply(a, 2 * BLOCK)
            self.reply(a, 3 * BLOCK)
            self.reply(b, BLOCK, image=other)
            self.metrics(upload_limit_bytes_per_second=0, upload_limited_transfers=0,
                         uploaded_bytes_total=6 * BLOCK)
            self.assertFalse(self.transfer().get("upload_limited"))

    def test_low_cap_chokes_excess_peers_and_rejects_old_fast_grants(self):
        with self.server("--metrics"), connect(self.peer) as first, connect(self.peer) as second:
            self.add()
            self.transfer("seeding")
            a, b = Wire(first, 9), Wire(second, 9)
            self.reader(a, self.f)
            b.send(PROTOCOL + bytes(7) + b"\x04" + self.f.info_hash + b"-PY0001-second000000")
            self.assertEqual(b.read(68)[27] & 4, 4)
            self.assertEqual(b.receive(), b"\x0e")
            for _ in self.f.pieces:
                self.assertEqual(b.receive()[0], 17)
            b.send(b"\x00\x00\x00\x01\x0f\x00\x00\x00\x01\x02")
            self.assertEqual(b.receive(), b"\x01")
            self.set_limits(2)
            a.send(self.packet(0) + self.packet(BLOCK))
            self.reply(a, 0)
            b.send(self.packet(0) + self.packet(BLOCK))
            self.limited(pending=3)
            self.set_limits(1)
            self.assertEqual(b.receive(), b"\x00")
            for i in (0, BLOCK):
                self.assertEqual(b.receive(), self.packet(i, command=16)[4:])
            row = self.limited(unchoked=1, pending=1)
            self.assertIn("One peer is waiting for a slot", row["reason"])
            self.assertTrue(all(peer["upload_limited"] for peer in row["peer_list"]))
            for peer in row["peer_list"]:
                self.assertIs(peer.get("waiting_for_slot", False), not peer["unchoked"])
            self.metrics(upload_slot_limit=1, upload_slot_waiters=1)
            b.send(self.packet(0))
            self.assertEqual(b.receive(), self.packet(0, command=16)[4:])
            a.message(b"\x03")
            self.assertEqual(a.receive(), b"\x00")
            self.assertEqual(b.receive(), b"\x01")
            b.send(self.packet(BLOCK))
            self.limited(unchoked=1, pending=1)
            self.set_limits()
            self.reply(b, BLOCK)
            self.metrics(upload_limited_transfers=0, uploaded_bytes_total=2 * BLOCK,
                         upload_slot_limit=64, upload_slot_waiters=0)

    def test_pipelined_cancel_is_processed_before_the_next_grant(self):
        with self.server(), connect(self.peer) as sock:
            self.add()
            self.transfer("seeding")
            self.set_limits(1)
            w = Wire(sock)
            self.reader(w, self.f)
            # A legacy peer has no negotiated request depth. Place a
            # cancellation behind the first request that exceeds our FIFO.
            w.send(b"".join(self.packet(i) for i in range(33)) + self.packet(32, command=8))
            self.reply(w, 0)
            row = self.limited(requests=33, canceled=1)
            self.assertEqual((row["requests"], row["canceled"], row["pending"]), (33, 1, 31))
            self.assertEqual(row["uploaded"], BLOCK)
            self.assertFalse(select.select([sock], [], [], 0.05)[0])

    def cancel_backlog(self, w):
        self.add()
        self.transfer("seeding")
        self.set_limits(1)
        self.reader(w, self.f)
        w.send(self.packet(0))
        self.reply(w, 0)
        # With the first grant exhausted, we have time to cancel the
        # next request before the seed can start reading its piece.
        w.send(b"".join(self.packet(i) for i in range(1, 49)))
        self.limited()
        w.send(self.packet(1, command=8) + self.packet(41, command=8) +
               self.packet(41) + self.packet(42))
        row = self.limited(requests=50, canceled=2)
        self.assertEqual((row["pending"], row["requests"], row["uploaded"]), (47, 50, BLOCK))
        self.assertEqual(row["io"]["pending_bytes"], 47 * BLOCK)
        self.assertEqual(row["peer_list"][0]["pending_bytes"], 47 * BLOCK)
        self.set_limits()
        for i in (*range(2, 41), *range(42, 49), 41):
            self.reply(w, i)
        self.assertEqual(self.transfer()["uploaded"], 48 * BLOCK)

        self.set_limits(1)
        w.send(self.packet(0))
        self.reply(w, 0)
        w.send(b"".join(self.packet(i) for i in range(1, 49)))
        self.limited()
        w.message(b"\x03")
        self.assertEqual(w.receive(), b"\x00")
        control.until(lambda: not self.transfer()["interested"])
        row = self.transfer()
        self.assertEqual((row["pending"], row["io"]["pending_bytes"]), (0, 0))
        self.assertFalse(row.get("upload_limited"))
        self.set_limits()
        w.message(b"\x02")
        self.assertEqual(w.receive(), b"\x01")
        w.send(self.packet(93))
        self.reply(w, 93)
        self.assertEqual(self.transfer()["uploaded"], 50 * BLOCK)

    def test_paced_backlog_cancels_and_interest_tcp(self):
        with self.server(), connect(self.peer) as sock:
            self.cancel_backlog(Wire(sock, 12))

    def test_paced_backlog_cancels_and_interest_utp(self):
        with self.server("--utp"), endpoint() as sock:
            self.cancel_backlog(test_swarm_utp.Peer(sock, self.peer))

    def test_paced_backlog_bounds_and_fast_rejections(self):
        requests = b"".join(self.packet(i) for i in range(1024))
        with self.server("--metrics"):
            self.add()
            self.transfer("seeding")
            self.set_limits(1)
            with connect(self.peer) as sock:
                w = Wire(sock, 10)
                self.reader(w, self.f)
                w.send(self.packet(0))
                self.reply(w, 0)
                w.send(requests)
                row = self.limited(requests=1025)
                self.assertEqual(row["pending"], 1024)
                # At the hard limit a duplicate has no cost. With no
                # explicit reject, a new over-limit request ends the link.
                w.send(self.packet(1023))
                self.assertFalse(select.select([sock], [], [], 0.05)[0])
                w.send(self.packet(1024))
                self.assertEqual(sock.recv(1), b"")
            control.until(lambda: not self.transfer()["peers"])
            with connect(self.peer) as sock:
                w = Wire(sock, 10)
                w.send(PROTOCOL + bytes(7) + b"\x04" + self.f.info_hash + LEECH_ID)
                self.assertEqual(w.read(68)[27] & 4, 4)
                self.assertEqual(w.receive(), b"\x0e")
                # Slot-limited seeds negotiate Fast, with no choked grants.
                w.message(b"\x0f")
                w.message(b"\x02")
                self.assertEqual(w.receive(), b"\x01")
                w.send(requests + self.packet(1024) + self.packet(1023) +
                       self.packet(0, command=8) + self.packet(1024))
                for i in (1024, 1023, 0):
                    self.assertEqual(w.receive(), self.packet(i, command=16)[4:])
                self.limited(requests=2050, canceled=1)
                self.metrics(upload_pending=1024, upload_pending_bytes=1024 * BLOCK)
                w.message(b"\x03")
                self.assertEqual(w.receive(), b"\x00")
                for i in range(1, 1025):
                    self.assertEqual(w.receive(), self.packet(i, command=16)[4:])
                self.metrics(upload_pending=0, upload_pending_bytes=0, upload_limited_transfers=0)
                self.assertEqual(self.transfer()["uploaded"], BLOCK)

    def duplex(self, w):
        test_swarm.Swarm.start(self, "v1")
        self.set_limits(1)
        w.handshake(self.f.info_hash, LEECH_ID, True)
        w.message(b"\x05\x80")
        self.expect(w, b"\x05\x00", b"\x02")
        w.message(b"\x01")
        list(test_swarm.Swarm.feed(self, w, 0))
        control.until(lambda: self.transfer()["verified_pieces"] == 1)
        w.message(b"\x02")
        self.expect(w, b"\x01")
        w.message(pack("!BI", 4, 1))
        self.expect(w, *(pack("!BIII", 6, 1, i, BLOCK) for i in range(0, self.f.size, BLOCK)))

        # A legacy peer can pipeline more than our advertised depth.
        # Leave a cancellation in the upload stream, between replies to
        # our requests. A low cap would take minutes to drain this queue.
        w.send(b"".join(self.packet(i) for i in range(48)))
        self.reply(w, 0)
        for offset in range(0, self.f.size, BLOCK):
            payload = self.f.pieces[1][offset:offset + BLOCK]
            frame = pack("!IBII", 9 + BLOCK, 7, 1, offset) + payload
            w.send(frame[:11])
            w.send(frame[11:])
            if offset == 0:
                w.send(self.packet(40, command=8))
        control.until(lambda: self.transfer()["verified_pieces"] == 2)
        row = self.transfer()
        self.assertEqual((row["pending"], row["uploaded"], row["outstanding"]), (46, BLOCK, 0))
        self.assertTrue(row["upload_limited"])
        self.assertEqual(row["downloaded"], 2 * self.f.size)
        self.set_limits()
        for i in range(1, 48):
            if i != 40:
                self.reply(w, i)
        row = self.transfer()
        self.assertEqual((row["requests"], row["canceled"], row["pending"]), (48, 1, 0))
        self.assertEqual(row["uploaded"], 47 * BLOCK)

    def test_paced_duplex_tcp_handles_replies_beyond_a_full_queue(self):
        with self.server(), connect(self.peer) as sock:
            self.duplex(Wire(sock, 12))

    def test_paced_duplex_utp_handles_replies_beyond_a_full_queue(self):
        with self.server("--utp"), endpoint() as sock:
            self.duplex(test_swarm_utp.Peer(sock, self.peer))

    def test_paused_or_disconnected_waiters_leave_no_charge(self):
        with self.server("--metrics"):
            self.add()
            self.transfer("seeding")
            self.set_limits(1)
            for action in ("close", "pause"):
                with connect(self.peer) as sock:
                    w = Wire(sock)
                    self.reader(w, self.f)
                    w.send(self.packet(0) + self.packet(BLOCK))
                    if action == "close":
                        self.reply(w, 0)
                    self.limited()
                    if action == "pause":
                        self.action("pause")
                        self.assertEqual(sock.recv(1), b"")
                control.until(lambda: not self.transfer()["peers"])
                self.metrics(upload_limited_transfers=0, upload_pending=0)
            self.set_limits()
            self.action("resume")
            row = self.transfer("seeding")
            self.assertEqual(row["uploaded"], BLOCK)
            self.assertFalse(row.get("upload_limited"))

    def test_standalone_seed_and_download_cli(self):
        dest = self.root / "download"
        dest.mkdir()
        seed = [control.CLI, "seed", self.meta, self.data, "--listen", "127.0.0.1:0"]
        wrong = subprocess.run([*seed, "--download-kib-s", "1"], capture_output=True, timeout=3)
        self.assertEqual(wrong.returncode, 2)
        with subprocess.Popen([*seed, "--upload-kib-s", "256"], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as sender:
            try:
                port = listening_port(sender.stdout)
                start = time.monotonic()
                result = subprocess.run([control.CLI, "download", self.meta, dest, "--download-kib-s",
                                         "128", "--upload-kib-s", "15", "--connect", f"127.0.0.1:{port}"],
                                        capture_output=True, timeout=8)
                self.assertEqual(result.returncode, 0, result.stderr[:180])
                self.assertGreaterEqual(time.monotonic() - start, (len(self.f.data) - BLOCK) / 131072 - 0.03)
                for name, content in self.f.verify(self.f.data).items():
                    self.assertEqual((dest / self.f.name / name).read_bytes(), content)
            finally:
                sender.terminate()
                try:
                    sender.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    sender.kill()
                    raise
            self.assertEqual(sender.returncode, 0)


if __name__ == "__main__":
    offline()
    unittest.main()
