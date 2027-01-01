"""Transfer history over authenticated control sockets: DAEMON CLI INDEX."""

import json
import sys
import time
import unittest
from pathlib import Path
from struct import pack

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lab import BLOCK, LEECH_ID, Fixture, Wire, connect
from test_daemon import until
from test_priority import FileHarness, PAUSED
from v2_vectors import fixture


class History(FileHarness):
    def path(self, key=None):
        return f"/v1/transfers/{key or self.hash}/history"

    def log(self, key=None, cli=False):
        key = key or self.hash
        if cli:
            result = json.loads(self.cli("history", key, "--viewer", "--json"))
        else:
            result = self.request(self.path(key), role="viewer-token")
        self.assertEqual(set(result), {"id", "action_version", "observed_ms", "samples"})
        self.assertEqual(result["id"], key)
        self.assertRegex(result["action_version"], r"^[0-9a-f]{16}$")
        self.assertGreater(result["observed_ms"], 0)
        fields = {"age_ms", "elapsed_ms", "peers", "interested", "unchoked", "requests",
                  "uploaded", "downloaded", "up_rate", "down_rate", "pending", "pending_bytes",
                  "reads", "unread_bytes"}
        samples = result["samples"]
        self.assertLessEqual(len(samples), 60)
        last_age = None
        for s in samples:
            self.assertEqual(set(s), fields | {"upload_limited", "interface_held"})
            self.assertTrue(all(type(s[k]) is int and s[k] >= 0 for k in fields))
            self.assertIs(type(s["upload_limited"]), bool)
            self.assertIs(s["interface_held"], False)
            self.assertLess(s["age_ms"], 60000)
            self.assertGreater(s["elapsed_ms"], 0)
            if last_age is not None:
                self.assertGreaterEqual(last_age - s["age_ms"], 1000)
                self.assertEqual(last_age - s["age_ms"], s["elapsed_ms"])
            last_age = s["age_ms"]
            self.assertGreaterEqual(s["peers"], s["interested"])
            self.assertGreaterEqual(s["interested"], s["unchoked"])
            self.assertEqual(s["up_rate"], s["uploaded"] * 1000 // s["elapsed_ms"])
            self.assertEqual(s["down_rate"], s["downloaded"] * 1000 // s["elapsed_ms"])
        return result

    def test_scoped_read_only_control_and_quiet_deltas(self):
        with self.server("--metrics", "--interface", "lo"):
            path = self.path()
            self.request(path, role=None, status=401)
            self.request(path, status=404)
            self.cli("history", self.hash, status=1)
            self.cli("history", self.hash.upper(), status=2)
            self.add()
            self.transfer("seeding")
            full = self.request()
            self.assertIs(full["activity_history"], True)
            self.request(path, "POST", status=404)
            self.request(path, "POST", role="viewer-token", status=403)
            self.request(path + "?offset=0", status=404)
            self.request(path.replace(self.hash, self.hash.upper()), status=404)
            self.assertEqual(self.request(path)["id"], self.hash)
            until(lambda: self.log()["samples"])
            history = self.log(cli=True)
            self.assertEqual(history["action_version"], full["transfers"][0]["action_version"])
            self.assertTrue(all(not s["peers"] and not s["requests"] for s in history["samples"]))
            delta = self.request("/v1/snapshot?since=" + full["cursor"])
            self.assertIs(delta["activity_history"], True)
            self.assertEqual(delta["transfers"], [])
            self.assertEqual(delta["sequence"], full["sequence"] + 1)
            self.assertNotIn("samples", delta)
            metrics = self.request("/metrics")
            self.assertIn(b"typebt_history_traffic_intervals 0\n", metrics)
            self.assertRegex(metrics, rb"typebt_history_frames [1-9]\d*\n")
            text = self.cli("history", self.hash).decode()
            self.assertIn(self.hash, text)
            self.assertIn("new requests: 0", text)
            self.assertIn("0 B/s", text)

    def test_short_connection_counters_survive_disconnect_and_recheck(self):
        with self.server("--metrics"):
            self.add()
            self.transfer("seeding")
            # Start just after a tick. If a heavily loaded host crosses
            # another boundary, still check every byte before trying again.
            for attempt in range(1, 4):
                before = until(lambda: (rows if (rows := self.log()["samples"])
                                        and rows[-1]["age_ms"] < 300 else None))
                with connect(self.peer) as sock:
                    w = Wire(sock, 8)
                    w.handshake(self.f.info_hash, LEECH_ID, True)
                    self.assertEqual(w.receive(), b"\x05" + self.f.bitfield)
                    w.message(b"\x02")
                    self.assertEqual(w.receive(), b"\x01")
                    for n in (1, 257):
                        w.message(pack("!BIII", 6, 0, 0, n))
                        self.assertEqual(w.receive(), b"\x07" + bytes(8) + self.f.data[:n])
                until(lambda: not self.transfer()["peers"])
                self.action("recheck")
                self.transfer("seeding")
                finished = len(self.log()["samples"])
                rows = until(lambda: (all_rows if len(all_rows := self.log()["samples"]) > finished else None))
                self.assertEqual(sum(r["requests"] for r in rows), 2 * attempt)
                self.assertEqual(sum(r["uploaded"] for r in rows), 258 * attempt)
                if finished == len(before):
                    point = rows[finished]
                    self.assertEqual((point["peers"], point["pending"], point["reads"]), (0, 0, 0))
                    self.assertEqual((point["requests"], point["uploaded"]), (2, 258))
                    break
            else:
                self.fail("no short connection completed in one sample window")
            expected = sum(bool(r["requests"] or r["uploaded"]) for r in rows)
            self.assertIn(f"typebt_history_traffic_intervals {expected}\n".encode(), self.request("/metrics"))
            self.assertIn(b"258 B (", self.cli("history", self.hash))
            self.action("remove")
            self.assertIn(b"typebt_history_traffic_intervals 0\n", self.request("/metrics"))

    def test_upload_demand_is_retained_without_a_connected_inspector(self):
        with self.server():
            self.add()
            self.transfer("seeding")
            self.cli("limits", "--upload-kib-s", "1")
            with connect(self.peer) as sock:
                w = Wire(sock, 8)
                w.handshake(self.f.info_hash, LEECH_ID, True)
                self.assertEqual(w.receive(), b"\x05" + self.f.bitfield)
                w.message(b"\x02")
                self.assertEqual(w.receive(), b"\x01")
                w.send(b"".join(pack("!IBIII", 13, 6, i, 0, BLOCK) for i in range(2)))
                self.assertEqual(w.receive(), b"\x07" + bytes(8) + self.f.data[:BLOCK])
                # With no control reads, observe at least one full sampling
                # period with the second request waiting for upload credit.
                time.sleep(2.2)
                w.message(pack("!BIII", 8, 1, 0, BLOCK))
            until(lambda: not self.transfer()["peers"])
            rows = self.log(cli=True)["samples"]
            self.assertEqual(sum(r["requests"] for r in rows), 2)
            self.assertEqual(sum(r["uploaded"] for r in rows), BLOCK)
            self.assertTrue(any(r["upload_limited"] and r["unchoked"] == 1 and
                                r["pending"] == 1 and r["pending_bytes"] == BLOCK for r in rows))
            self.assertIn(b"upload limited", self.cli("history", self.hash, "--viewer"))
            until(lambda: self.log()["samples"][-1]["peers"] == 0)
            previous = self.log()
            self.action("pause")
            self.assertEqual(sum(r["uploaded"] for r in self.log()["samples"]), BLOCK)
            # Removing the first slot relocates the second job.
            second = Fixture(single=True)
            meta = second.write(self.data, "http://127.0.0.1:1/announce")
            other = second.info_hash.hex()
            self.add(metadata=str(meta))
            self.transfer("seeding", other)
            until(lambda: self.log(other)["samples"])
            self.action("remove")
            self.request(self.path(), status=404)
            self.assertTrue(self.log(other)["samples"])
            self.add()
            self.transfer("seeding")
            replaced = self.log()
            self.assertNotEqual(previous["action_version"], replaced["action_version"])
            self.assertFalse(any(s["requests"] or s["uploaded"] for s in replaced["samples"]))

    def test_v2_history_includes_downloads_and_resets_at_restart(self):
        meta = fixture([([b"a"], b"A"), ([b"b"], b"tail")], BLOCK)
        self.metadata(meta, pure=True)
        self.assertEqual(len(self.hash), 64)
        with self.server():
            self.request(PAUSED, "POST", self.body())
            version = self.transfer("paused")["action_version"]
            self.request(self.path(self.hash[:40]), status=404)
            self.change(0, "high")
            self.assertNotEqual(version, self.log()["action_version"])
            self.action("resume")
            self.transfer("downloading")
            with self.source(offer=0xc0) as w:
                w.message(b"\x01")
                self.piece(w, 0, b"A")
                self.piece(w, 1, b"tail")
                self.transfer("seeding")
            until(lambda: sum(r["downloaded"] for r in self.log()["samples"]) == 5)
            old = self.log(cli=True)
            self.assertFalse(any(s["requests"] for s in old["samples"]))
        with self.server():
            self.transfer("seeding")
            until(lambda: self.log()["samples"])
            fresh = self.log(cli=True)
            self.assertNotEqual(fresh["action_version"], old["action_version"])
            self.assertFalse(any(s["downloaded"] for s in fresh["samples"]))


if __name__ == "__main__":
    unittest.main()
