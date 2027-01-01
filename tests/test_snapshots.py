"""Authenticated incremental snapshots with real daemon sockets on isolated loopback."""

import json
import sys
import time
import unittest
from pathlib import Path
from struct import pack

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lab import BLOCK, Fixture, LEECH_ID, Wire, connect, listen
from test_daemon import until
from test_priority import FileHarness, PAUSED
from test_trackers import exchange, reply, url

ROUTE = "/v1/snapshot?since="


class Snapshots(FileHarness):
    def poll(self, previous=None, *, full=False, viewer=False):
        role = "viewer-token" if viewer else "token"
        path = ROUTE + previous["cursor"] if previous else "/v1/snapshot"
        data = self.request(path, role=role)
        self.assertRegex(data["cursor"], r"^[0-9a-f]{16}$")
        self.assertIs(data["read_only"], viewer)
        self.assertIs(data["paused_import"], True)
        self.assertGreater(data["observed_ms"], 0)
        self.assertGreater(data["sequence"], 0)
        ids = [row["id"] for row in data["transfers"]]
        self.assertEqual(len(ids), len(set(ids)))
        for row in data["transfers"]:
            self.assertRegex(row["action_version"], r"^[0-9a-f]{16}$")
        if previous:
            self.assertNotEqual(data["cursor"], previous["cursor"])
        if previous and not full:
            self.assertEqual(data["base_cursor"], previous["cursor"])
            self.assertEqual(data["transfer_count"], previous["transfer_count"])
            self.assertGreater(data["sequence"], previous["sequence"])
            self.assertIs(type(data["elapsed_ms"]), int)
            self.assertGreaterEqual(data["elapsed_ms"], 0)
        else:
            self.assertNotIn("base_cursor", data)
            self.assertNotIn("elapsed_ms", data)
            self.assertEqual(data["transfer_count"], len(ids))
        return data

    def second_seed(self):
        other = Fixture(single=True)
        meta = other.write(self.data, "http://127.0.0.1:1/announce")
        self.add(metadata=str(meta))
        return self.transfer("seeding", other.info_hash.hex())

    def test_authentication_scope_syntax_and_unknown_cursor(self):
        with self.server("--interface", "lo"):
            start = self.poll()
            self.assertEqual(start["transfer_count"], 0)
            self.assertEqual(self.poll(start)["interface_status"], "bound")
            self.request(ROUTE + start["cursor"], role=None, status=401)
            self.request(ROUTE + start["cursor"], method="POST", status=404)
            for bad in ("", "b" * 15, "c" * 17, "G" * 16, "F" * 16, "b" * 16 + "&x=1", "%20"):
                self.request(ROUTE + bad, status=400)
            self.add()
            self.transfer("seeding")
            first = self.poll(start, full=True)
            self.assertEqual(first["transfer_count"], 1)
            other = self.poll(first, full=True, viewer=True)
            self.assertEqual(other["transfers"], first["transfers"])
            self.poll(other, full=True)
            self.assertEqual(self.poll(first)["transfers"], [])
            self.assertEqual(self.poll(other, viewer=True)["transfers"], [])
            self.assertEqual(self.poll({"cursor": "0" * 16}, full=True)["transfers"], first["transfers"])
            self.assertEqual(json.loads(self.cli("status", "--json"))["transfers"], first["transfers"])

    def test_snapshot_metrics_count_generated_rows_and_body_bytes(self):
        def metrics():
            lines = self.request("/metrics", role="viewer-token").decode().splitlines()
            return {k: int(v) for k, v in (s.split() for s in lines if s.startswith("typebt_snapshot"))}

        with self.server("--metrics"):
            self.assertEqual(list(metrics().values()), [0] * 6)
            self.request(PAUSED, "POST", self.body())
            full = self.poll()
            quiet = self.poll(full)
            self.change(0, "low", version=full["transfers"][0]["priority_version"])
            changed = self.poll(quiet)
            fallback = self.poll(changed, full=True, viewer=True)
            counters = metrics()
            for kind, samples, rows in (("full", [full, fallback], 2), ("delta", [quiet, changed], 1)):
                suffix = f'{{kind="{kind}"}}'
                self.assertEqual(counters["typebt_snapshots_total" + suffix], 2)
                self.assertEqual(counters["typebt_snapshot_rows_total" + suffix], rows)
                size = sum(len(json.dumps(d, separators=(",", ":"), ensure_ascii=False).encode()) for d in samples)
                self.assertEqual(counters["typebt_snapshot_bytes_total" + suffix], size)

    def test_full_refresh_after_eviction_and_restart(self):
        with self.server():
            self.add()
            self.transfer("seeding")
            first = current = self.poll()
            for _ in range(63):
                current = self.poll(current)
                self.assertEqual(current["transfers"], [])
            # The oldest of 64 issued cursors is valid for one more request.
            self.assertEqual(self.poll(first)["transfers"], [])
            stale = self.poll(first, full=True)
            self.assertEqual(first["transfers"], stale["transfers"])
        with self.server():
            self.transfer("seeding")
            fresh = self.poll(stale, full=True)
            self.assertLess(fresh["sequence"], stale["sequence"])
            self.assertNotEqual(fresh["transfers"][0]["action_version"], first["transfers"][0]["action_version"])
            self.assertEqual(self.poll(fresh)["transfers"], [])

    def test_swap_removal_and_same_identity_replacement_force_full(self):
        with self.server():
            self.add()
            self.transfer("seeding")
            other = self.second_seed()
            both = self.poll()
            self.action("remove")
            one = self.poll(both, full=True)
            self.assertEqual(one["transfers"], [other])
            self.add()
            self.transfer("seeding")
            again = self.poll(one, full=True)
            self.assertEqual(again["transfers"][0], other)
            version = again["transfers"][1]["action_version"]
            self.action("remove")
            self.add()
            self.transfer("seeding")
            replaced = self.poll(again, full=True)
            self.assertNotEqual(replaced["transfers"][1]["action_version"], version)
            self.action("pause", body={"version": version}, status=409)
            self.assertEqual(self.poll(replaced)["transfers"], [])

    def test_missed_edits_and_reversed_change_across_pollers(self):
        with self.server():
            other = self.second_seed()
            self.request(PAUSED, "POST", self.body())
            first = self.poll()
            slow = self.poll(viewer=True)
            self.change(0, "skip")
            middle = self.poll(first)
            edit, = middle["transfers"]
            self.assertEqual(edit["selection"]["required_pieces"], 3)
            self.assertTrue(edit["files"][0]["skipped"])
            self.assertNotEqual(edit["action_version"], first["transfers"][1]["action_version"])
            self.assertEqual(self.poll(middle)["transfers"], [])
            self.change(0, "normal")
            self.action("pause", other["id"])
            second = self.poll(middle)
            self.assertEqual(second["transfers"][0]["state"], "paused")
            self.assertNotIn("selection", second["transfers"][1])
            self.assertEqual(self.poll(slow, viewer=True)["transfers"], second["transfers"])
            self.action("resume", other["id"])
            self.transfer("seeding", other["id"])
            restored, = self.poll(second)["transfers"]
            self.assertEqual(restored["state"], "seeding")
            # A lagging client must still see both edits, even after a
            # second client has observed the reversal.
            self.assertEqual(self.poll(first)["transfers"], self.poll()["transfers"])
            self.action("resume")
            self.transfer("downloading")
            locked, = self.poll(second)["transfers"][1:]
            self.assertNotIn("can_select_files", locked)
            self.assertNotEqual(locked["action_version"], second["transfers"][1]["action_version"])

    def test_peer_queue_disconnect_and_elapsed_io_ages(self):
        with self.server():
            self.second_seed()
            self.add()
            self.transfer("seeding")
            before = self.poll()
            with connect(self.peer) as sock:
                wire = Wire(sock)
                wire.handshake(self.f.info_hash, LEECH_ID, True)
                self.assertEqual(wire.receive(), b"\x05" + self.f.bitfield)
                wire.message(b"\x02")
                self.assertEqual(wire.receive(), b"\x01")
                live = self.poll(before)
                peer, = live["transfers"]
                self.assertEqual(peer["upload_state"], "waiting_request")
                wire.message(pack("!BIII", 6, 0, 0, BLOCK))
                self.assertEqual(wire.receive()[9:], self.f.data[:BLOCK])
                sent = self.poll(live)
                uploaded, = sent["transfers"]
                self.assertEqual(uploaded["peer_list"][0]["uploaded"], BLOCK)
                self.assertEqual(uploaded["requests"], 1)
            until(lambda: self.transfer()["peers"] == 0)
            gone = self.poll(sent)
            row, = gone["transfers"]
            self.assertFalse(row["peer_list"])
            self.assertEqual(row["uploaded"], BLOCK)
            ages = ("request_age_ms", "upload_age_ms", "read_age_ms")
            for key in ages:
                self.assertIsInstance(row["io"][key], int)
            # Wait out the rate sample and choose two observations within
            # the same displayed second. No I/O row should be sent.
            def same_second():
                full = self.poll()
                old = full["transfers"][1]
                if old["up_rate"] or old["io"]["request_age_ms"] < 2100:
                    return None
                time.sleep(0.01)
                delta = self.poll(full)
                return (full, delta) if not delta["transfers"] else None

            full, delta = until(same_second, timeout=6)
            self.assertGreater(delta["elapsed_ms"], 0)
            initial = full["transfers"][1]
            self.assertIn("Last upload request", initial["reason"])
            # A change in the human-readable reason must still produce a
            # replacement. Its three ages must agree exactly with the clock
            # ticks accumulated from the two cursors, without rounding drift.
            time.sleep(1.05)
            after = self.poll(delta)
            older, = after["transfers"]
            self.assertNotEqual(initial["reason"], older["reason"])
            for key in ages:
                self.assertEqual(older["io"][key], initial["io"][key] + delta["elapsed_ms"] + after["elapsed_ms"])
            slow = self.poll(full)
            lagging, = slow["transfers"]
            for key in ages:
                self.assertEqual(lagging["io"][key], initial["io"][key] + slow["elapsed_ms"])

    def test_tracker_authorization_without_transfer_state_change(self):
        with listen() as listener, self.server():
            self.second_seed()
            self.metadata({b"info": {**self.f.info, b"private": 1}, b"announce": url(listener, "announce")})
            self.add(announce=True)
            with exchange(listener, self.hash) as (sock, _):
                first = self.poll()
                row = first["transfers"][1]
                self.assertEqual(row["upload_state"], "private_tracker")
                reply(sock, interval=3600)
            until(lambda: self.transfer()["tracker_success"])
            after = self.poll(first)
            current, = after["transfers"]
            self.assertEqual(current["state"], row["state"])
            self.assertEqual(current["upload_state"], "no_peers")
            self.assertEqual(current["tracker_success"], 1)
            self.assertEqual(self.poll(after)["transfers"], [])
            self.action("pause")
            self.assertEqual(self.poll(after)["transfers"][0]["state"], "paused")


if __name__ == "__main__":
    unittest.main()
