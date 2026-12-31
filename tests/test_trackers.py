"""Scripted HTTP tracker tiers. Run inside offline Dogrun on private loopback."""
import hashlib
import json
import select
import socket
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import unquote_to_bytes

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_daemon as control
from lab import HOST, LEECH_ID, Seeder, Wire, bencode, check, connect, listen


def url(listener, name):
    return f"http://{HOST}:{listener.getsockname()[1]}/{name}?key=do-not-log".encode()


@contextmanager
def exchange(listener, expected, event=b"started", timeout=4):
    listener.settimeout(timeout)
    with listener.accept()[0] as sock:
        sock.settimeout(3)
        data = bytearray()
        while b"\r\n\r\n" not in data:
            chunk = sock.recv(4096)
            check(chunk and len(data) < 16384, "incomplete tracker request")
            data.extend(chunk)
        method, target, _ = bytes(data).split(b"\r\n", 1)[0].split(b" ")
        check(method == b"GET", "wrong tracker method")
        path, query = target.split(b"?", 1)
        fields = {k: unquote_to_bytes(v) for k, v in
                  (part.split(b"=", 1) for part in query.split(b"&"))}
        check(fields[b"info_hash"].hex() == expected, "wrong torrent")
        check(fields.get(b"event") == event, "wrong announce event")
        check(fields[b"key"] == b"do-not-log", "tracker query changed")
        yield sock, path


def reply(sock, status=200, **extra):
    fields = {b"interval": 1, b"peers": b""}
    fields.update({key.encode(): value for key, value in extra.items()})
    data = bencode(fields)
    sock.sendall(b"HTTP/1.1 %d Reply\r\nContent-Length: %d\r\n\r\n" % (status, len(data)) + data)


class TierTests(control.DaemonHarness):
    def metadata(self, tiers, private=False, **extra):
        info = {**self.f.info, **({b"private": 1} if private else {})}
        self.hash = hashlib.sha1(bencode(info)).hexdigest()
        fields = {b"info": info, b"announce-list": tiers}
        fields.update({k.encode(): v for k, v in extra.items()})
        self.meta.write_bytes(bencode(fields))
        return self.hash

    def test_present_but_empty_list_never_uses_legacy_announce(self):
        with listen() as legacy, self.server():
            for tiers in ([], [[]], [[b""]]):
                with self.subTest(tiers=tiers):
                    self.metadata(tiers, private=True, announce=url(legacy, "ignored"))
                    self.add(announce=True, status=400)
                    self.assertFalse(self.request()["transfers"])
                    self.assertFalse(select.select([legacy], [], [], 0.05)[0])

    def test_previous_empty_announce_list_cannot_block_library_restore(self):
        with listen() as legacy:
            # Older versions used announce when an explicit list was empty.
            # Reconstruct that on-disk entry next to a healthy seed.
            with self.server():
                self.add()
                self.transfer("seeding")
            path = self.state / "session.json"
            manifest = json.loads(path.read_bytes())
            key = self.metadata([], private=True, announce=url(legacy, "ignored"))
            raw = self.meta.read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
            (self.state / f"{digest}.torrent").write_bytes(raw)
            healthy = manifest["transfers"][0]
            obsolete = dict(healthy, id=key, digest=digest, announce=True)
            manifest["transfers"].append(obsolete)
            for paused in (False, True):
                obsolete["paused"] = paused
                path.write_text(json.dumps(manifest))
                with self.subTest(paused=paused), self.server():
                    self.transfer("seeding", healthy["id"])
                    if paused:
                        self.transfer("paused")
                        self.action("resume")
                    self.assertIn("announce-list", self.transfer("error")["reason"])
                    self.action("recheck")
                    self.transfer("error")
                    self.assertFalse(select.select([legacy], [], [], 0.1)[0])
                    self.action("remove")
                    self.assertEqual(len(self.request()["transfers"]), 1)
                # Reconstruct the removed metadata for the paused variant.
                if not paused:
                    (self.state / f"{digest}.torrent").write_bytes(raw)

    def test_completion_abandons_a_partial_failover_round(self):
        dest = self.data / "received"
        dest.mkdir()
        with listen() as primary, listen() as backup, listen() as last, self.server():
            self.metadata([[url(primary, "a")], [url(backup, "b")], [url(last, "c")]])
            self.add(announce=True, mode="download", root=str(dest))
            for listener in (primary, backup, last):
                with exchange(listener, self.hash) as (sock, _):
                    reply(sock, 200 if listener is last else 503)
            with exchange(primary, self.hash, timeout=20) as (sock, _):
                reply(sock, 503)
            with exchange(backup, self.hash) as (pending, _):
                with connect(self.peer) as peer:
                    Seeder(self.f).serve(peer, initiator=True)
                self.transfer("seeding")
                with exchange(last, self.hash, b"completed") as (sock, _):
                    self.assertEqual(pending.recv(1), b"")
                    reply(sock, 403)
            # Refusal at C starts a new round excluding C. A and B both
            # get a chance, regardless of the previous interrupted round.
            self.assertEqual(select.select([primary, backup, last], [], [], 3)[0], [primary])
            with exchange(primary, self.hash) as (retry, _):
                self.action("pause")
                self.assertEqual(retry.recv(1), b"")
            self.action("resume")
            # A paused retry must forget C's failed completion slot.
            for listener in (primary, backup):
                self.assertEqual(select.select([primary, backup, last], [], [], 3)[0], [listener])
                with exchange(listener, self.hash) as (sock, _):
                    reply(sock, 503 if listener is primary else 200)
            control.until(lambda: self.transfer()["tracker_success"] == 2)
            self.action("pause")
            with exchange(backup, self.hash, b"stopped") as (sock, _):
                reply(sock)

    def test_resume_queued_behind_a_stop_restarts_on_both_outcomes(self):
        with listen() as listener, self.server():
            self.metadata([[url(listener, "announce")]])
            self.add(announce=True)
            with exchange(listener, self.hash) as (sock, _):
                reply(sock, interval=3600)
            control.until(lambda: self.transfer()["tracker_success"] == 1)
            for outcome in (200, 503):
                self.action("pause")
                with exchange(listener, self.hash, b"stopped") as (old, _):
                    self.action("resume")
                    self.transfer("seeding")
                    self.assertFalse(select.select([listener], [], [], 0.1)[0])
                    reply(old, outcome)
                with exchange(listener, self.hash) as (fresh, _):
                    reply(fresh, interval=3600)
                control.until(lambda: self.transfer()["tracker_status"].startswith("Announced"))
            row = self.transfer()
            self.assertEqual((row["tracker_success"], row["tracker_failure"]), (4, 1))
            self.action("pause")
            with exchange(listener, self.hash, b"stopped") as (sock, _):
                reply(sock)

    def test_delayed_stop_is_not_credited_to_a_readded_hash(self):
        with listen() as server, self.server("--metrics"):
            self.metadata([[url(server, "announce")]])
            self.add(announce=True)
            with exchange(server, self.hash) as (sock, _):
                reply(sock)
            control.until(lambda: self.transfer()["tracker_success"] == 1)
            self.action("remove")
            with exchange(server, self.hash, b"stopped") as (old, _):
                self.add(announce=True)
                with exchange(server, self.hash) as (new, _):
                    reply(old)
                    control.until(lambda: b"\ntypebt_tracker_success_total 2\n" in self.request("/metrics"))
                    self.assertEqual(self.transfer()["tracker_success"], 0)
                    reply(new)
            control.until(lambda: self.transfer()["tracker_success"] == 1)
            self.action("pause")
            with exchange(server, self.hash, b"stopped") as (sock, _):
                reply(sock)

    def test_promote_within_tier_then_restart_at_first_tier(self):
        with listen() as primary, listen() as backup, listen() as legacy, self.server():
            self.metadata([[url(primary, "a"), url(primary, "b")], [url(backup, "c")]],
                          announce=url(legacy, "ignored"))
            self.add(announce=True)
            with exchange(primary, self.hash) as (sock, failed):
                reply(sock, 503)
            with exchange(primary, self.hash) as (sock, winner):
                self.assertEqual({failed, winner}, {b"/a", b"/b"})
                reply(sock)
            control.until(lambda: self.transfer()["tracker_success"] == 1)
            self.action("pause")
            with exchange(primary, self.hash, b"stopped") as (sock, last):
                self.assertEqual(last, winner)
                reply(sock)
            self.action("resume")
            for name in (winner, failed):
                with exchange(primary, self.hash) as (sock, path):
                    self.assertEqual(path, name)
                    reply(sock, 503)
            with exchange(backup, self.hash) as (sock, path):
                self.assertEqual(path, b"/c")
                reply(sock)
            control.until(lambda: self.transfer()["tracker_success"] == 3)
            self.action("pause")
            with exchange(backup, self.hash, b"stopped") as (sock, _):
                reply(sock)
            self.action("resume")
            ready, _, _ = select.select([primary, backup, legacy], [], [], 4)
            self.assertEqual(ready, [primary], "backup displaced a higher tier")
            with exchange(primary, self.hash) as (sock, path):
                self.assertEqual(path, winner)
                reply(sock)
            control.until(lambda: self.transfer()["tracker_success"] == 5)
            self.assertNotIn("do-not-log", str(self.transfer()))
            self.action("pause")
            with exchange(primary, self.hash, b"stopped") as (sock, _):
                reply(sock)

    def test_public_retries_primary_while_private_preserves_working_backup(self):
        # Both sessions hit the 15 s floor together. A private tracker can
        # only change after failure and its old peers must be gone first.
        with listen() as primary, listen() as backup, listen() as last, self.server():
            tiers = [[url(primary, "top")], [url(backup, "backup")], [url(last, "last")]]
            keys = []
            for private in (False, True):
                key = self.metadata(tiers, private)
                keys.append(key)
                self.add(announce=True)
                with exchange(primary, key) as (sock, _):
                    reply(sock, 503)
                with exchange(backup, key) as (sock, _):
                    reply(sock)
                control.until(lambda: self.transfer()["tracker_success"] == 1)
            public, private = keys
            with connect(self.peer) as live:
                wire = Wire(live)
                wire.handshake(bytes.fromhex(private), LEECH_ID, True)
                self.assertEqual(wire.receive(), b"\x05" + self.f.bitfield)
                with exchange(primary, public, timeout=20) as (sock, _):
                    reply(sock)
                with exchange(backup, private, None) as (sock, _):
                    reply(sock, 503)
                ready, _, _ = select.select([primary, backup, last], [], [], 3)
                self.assertEqual(ready, [primary])
                with exchange(primary, private) as (sock, _):
                    live.settimeout(1)
                    self.assertEqual(live.recv(1), b"")
                    self.assertIn("private tracker", self.transfer()["reason"])
                    reply(sock)
            for key in keys:
                control.until(lambda: self.transfer(hash_=key)["tracker_success"] == 2)
                self.action("pause", key)
                with exchange(primary, key, b"stopped") as (sock, _):
                    reply(sock)
            self.assertFalse(select.select([backup, last], [], [], 0.1)[0])

    def test_late_stop_and_swapped_live_request_keep_separate_counters(self):
        with listen() as server, self.server("--metrics"):
            tiers = [[url(server, "announce")]]
            first = self.metadata(tiers)
            self.add(announce=True)
            with exchange(server, first) as (sock, _):
                reply(sock)
            control.until(lambda: self.transfer()["tracker_success"] == 1)
            second = self.metadata(tiers, True)
            self.add(announce=True)
            with exchange(server, second) as (started, _):
                self.action("remove", first)
                with exchange(server, first, b"stopped") as (stopped, _):
                    reply(stopped)
                control.until(lambda: b"\ntypebt_tracker_success_total 2\n" in self.request("/metrics"))
                self.assertEqual(self.transfer()["tracker_success"], 0)
                reply(started)
            control.until(lambda: self.transfer()["tracker_success"] == 1)
            self.assertIn(b"\ntypebt_tracker_success_total 3\n", self.request("/metrics"))
            self.action("pause")
            with exchange(server, second, b"stopped") as (sock, _):
                reply(sock)


if __name__ == "__main__":
    check(Path.cwd() == Path("/workspace") and socket.if_nameindex() == [(1, "lo")],
          "requires offline Dogrun with private loopback")
    unittest.main()
