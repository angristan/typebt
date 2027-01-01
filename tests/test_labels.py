"""Transfer labels through the daemon, viewer and CLI in offline Dogrun."""
import json
import os
import socket
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_daemon as control
from lab import Fixture, Seeder, check, connect


class Labels(control.DaemonHarness):
    def path(self, key=None):
        return f"/v1/transfers/{key or self.hash}/labels"

    def read(self, key=None, **options):
        page = self.request(self.path(key), **options)
        row = self.transfer(hash_=key)
        self.assertEqual(page, dict(id=key or self.hash, labels=row["labels"], version=row["action_version"]))
        return page

    def put(self, labels, *, version=None, key=None, status=200, **options):
        body = dict(labels=labels, version=version or self.read(key)["version"])
        reply = self.request(self.path(key), "POST", body, status=status, **options)
        if status == 200:
            self.assertEqual(reply, {"ok": True})

    def test_strict_writes_viewer_and_incremental_snapshot(self):
        with self.server("--metrics"):
            self.add()
            self.transfer("seeding")
            initial = self.request(role="viewer-token")
            self.assertTrue(initial["transfer_labels"])
            start = self.read(role="viewer-token")
            self.assertEqual(start["labels"], [])
            version = start["version"]
            self.request(self.path(), role=None, status=401)
            self.request(self.path("0" * 40), status=404)
            self.put(["foo"], role=None, status=401)
            self.put(["foo"], role="viewer-token", status=403)
            self.put([], version=version, key="0" * 40, status=404)
            for body in (None, {}, {"labels": []}, {"version": version}, start,
                         dict(labels=[], version=version, extra=True),
                         dict(labels=[], version="A" * 16), dict(labels=[], version="")):
                self.request(self.path(), "POST", body, status=400)
            for labels in ("a", 0, None, [None], [False], [2], [{}], [""], ["a", "a"], ["a,b"],
                           ["\0private"], ["x\n"], ["\u0085x"], ["a\u202eb"], ["\ufefftag"],
                           ["a\u2028b"], [" a"], ["a\u3000"], ["a" * 49], ["é" * 25],
                           [str(i) for i in range(9)]):
                self.put(labels, version=version, status=400)
            self.assertEqual(start, self.read())
            labels = ["do-not-log", "Linux images", "linux images", "資料", "é" * 24,
                      'a"\\b', "<svg>", "🗂️"]
            self.put(labels, version=version)
            changed = self.read(role="viewer-token")
            self.assertEqual(changed["labels"], labels)
            self.assertNotEqual(changed["version"], version)
            self.assertNotIn(b"do-not-log", self.request("/metrics"))
            delta = self.request("/v1/snapshot?since=" + initial["cursor"], role="viewer-token")
            self.assertTrue(delta["transfer_labels"])
            self.assertEqual(delta["base_cursor"], initial["cursor"])
            self.assertEqual(len(delta["transfers"]), 1)
            self.assertEqual(delta["transfers"][0]["labels"], labels)
            self.assertEqual(delta["transfers"][0]["action_version"], changed["version"])
            self.put([], version=version, status=409)
            self.put(labels, version=version, status=409)
            conflict = self.action("remove", body={"version": version}, status=409)
            self.assertIn("Transfer changed", conflict["error"])
            self.put(labels)
            self.assertEqual(changed, self.read())
            quiet = self.request("/v1/snapshot?since=" + delta["cursor"], role="viewer-token")
            self.assertEqual(quiet["transfers"], [])
            self.put(labels[::-1])
            self.assertEqual(self.read()["labels"], labels[::-1])
            self.put([])
            self.assertEqual(self.read()["labels"], [])

    def test_cli_and_swap_removal_never_reuse_an_old_label_edit(self):
        with self.server():
            self.add()
            self.transfer("seeding")
            old = self.read()
            other = Fixture(single=True)
            meta = other.write(self.data, "http://127.0.0.1:1/announce")
            key = other.info_hash.hex()
            self.add(metadata=str(meta))
            self.put(["keep"], key=key)
            self.assertEqual(self.cli("labels", self.hash, "--set", "Linux, à vérifier"), b"Accepted.\n")
            current = self.read()
            self.assertEqual(current["labels"], ["Linux", "à vérifier"])
            self.assertEqual(json.loads(self.cli("labels", self.hash, "--json", "--viewer")), current)
            self.assertIn("à vérifier".encode(), self.cli("status", "--viewer"))
            self.assertIn(current["version"].encode(), self.cli("labels", self.hash))
            self.cli("labels", self.hash, "--version", old["version"], "--clear", status=1)
            for flags in (("--clear", "--viewer"), ("--viewer", "--set", "x"), ("--set", ""),
                          ("--clear", "--clear"), ("--set", "x", "--set", "y"), ("--set", "x", "--clear"),
                          ("--version", current["version"]), ("--set", "x, x"), ("--set", "x,"),
                          ("--set", "x,,y"), ("--set", "x" * 49), ("--set", "\x1b[0m"),
                          ("--set", "--viewer"), ("--set=",), ("--set=x", "--clear"), ("--viewer", "--set=x")):
                self.cli("labels", self.hash, *flags, status=2)
            self.assertEqual(self.read(), current)
            self.assertEqual(json.loads(self.cli("labels", self.hash, "--clear", "--version",
                                                 current["version"], "--json")), {"ok": True})
            self.assertEqual(self.read()["labels"], [])
            self.cli("labels", self.hash, "--set=--archive, Work")
            self.assertEqual(self.read()["labels"], ["--archive", "Work"])
            self.put(["departing"])
            removed = self.read()
            self.action("remove")
            self.assertEqual(self.read(key)["labels"], ["keep"])
            self.add()
            self.put(["stale"], version=removed["version"], status=409)
            self.assertEqual(self.read()["labels"], [])
        with self.server():
            self.assertEqual(self.read(key)["labels"], ["keep"])
            self.assertEqual(self.read()["labels"], [])

    def test_selection_revisions_publication_restart_and_binding(self):
        dest = self.data / "dst"
        dest.mkdir()
        path = self.state / "session.json"
        with self.server(killed=True):
            self.request("/v1/transfers/paused", "POST",
                         dict(metadata=str(self.meta), root=str(dest), mode="download"))
            before = self.transfer("paused")
            self.put(["offline"])
            row = self.transfer()
            self.assertTrue(row["can_select_files"])
            self.assertEqual(row["priority_version"], row["action_version"])
            self.assertNotEqual(row["priority_version"], before["priority_version"])
            self.action("resume", body={"version": before["action_version"]}, status=409)
            conflict = self.action("priority", body=dict(index=0, priority="skip", version=before["priority_version"]),
                                   status=409)
            self.assertIn("Transfer changed", conflict["error"])
            self.action("priority", body=dict(index=1, priority="high", version=row["priority_version"]))
            self.put(["stale"], version=row["action_version"], status=409)
            self.cli("limits", "--upload-kib-s", "42")
            self.assertEqual(json.loads(path.read_bytes())["version"], 7)
            old = self.read()
        with self.server("--interface", "lo"):
            self.assertEqual(self.request()["limits"]["upload_kib_s"], 42)
            self.assertEqual(self.read()["labels"], ["offline"])
            self.put(["stale"], version=old["version"], status=409)
            self.action("resume")
            self.transfer("downloading")
            self.put(["live"])
            with connect(self.peer) as peer:
                Seeder(self.f).serve(peer, initiator=True)
            self.transfer("seeding")
            self.assertEqual(self.read()["labels"], ["live"])
            self.action("recheck")
            self.transfer("seeding")
            self.cli("limits", "--download-kib-s", "100")
            self.assertEqual(self.read()["labels"], ["live"])
        saved = json.loads(path.read_bytes())
        self.assertEqual((saved["version"], saved["interface"]), (8, "lo"))
        with self.server():
            self.assertEqual(self.request()["interface"], "lo")
            self.assertEqual(self.read()["labels"], ["live"])
            self.assertEqual(self.request()["limits"]["download_kib_s"], 100)
            self.action("remove")
        self.f.verify(b"".join((dest / self.f.name / f[0]).read_bytes() for f in self.f.files))

    def test_corrupt_labels_and_incompatible_manifest_versions_stop_restore(self):
        with self.server("--interface", "lo"):
            self.add()
            self.cli("limits", "--upload-kib-s", "15")
            self.put(["keep"])
        path = self.state / "session.json"
        saved = json.loads(path.read_bytes())
        self.assertEqual(saved["version"], 8)
        entry = saved["transfers"][0]
        for bad in (dict(saved, version=6), dict(saved, version=7), dict(saved, interface=""),
                    dict(saved, limits=None),
                    *(dict(saved, transfers=[dict(entry, labels=value)])
                      for value in (None, "x", ["a,a"], ["x", "x"], ["x "], ["a" * 49]))):
            raw = json.dumps(bad).encode()
            path.write_bytes(raw)
            result = subprocess.run(self.args, capture_output=True, timeout=5)
            self.assertGreater(result.returncode, 0)
            self.assertEqual(result.stdout, b"")
            self.assertEqual(path.read_bytes(), raw)

    def test_failed_manifest_write_keeps_previous_labels_and_revision(self):
        with self.server():
            self.add()
            before = self.read()
            path = self.state / "session.json"
            original = path.read_bytes()
            os.chmod(self.state, 0o500)
            try:
                self.put(["failed"], version=before["version"], status=503)
            finally:
                os.chmod(self.state, 0o700)
            self.assertEqual(self.read(), before)
            self.assertEqual(path.read_bytes(), original)
            self.action("pause")
            self.assertEqual(json.loads(path.read_bytes())["version"], 1)
            paused = self.read()
            self.assertEqual(paused["labels"], before["labels"])
            self.assertNotEqual(paused["version"], before["version"])
            self.put(["saved"], version=before["version"], status=409)
            self.put(["saved"], version=paused["version"])
            self.cli("limits", "--download-kib-s", "42")
            saved = self.read()
            limits = self.request()["limits"]
            original = path.read_bytes()
            os.chmod(self.state, 0o500)
            try:
                self.put([], version=saved["version"], status=503)
                self.put(["saved"], version=saved["version"])
            finally:
                os.chmod(self.state, 0o700)
            self.assertEqual(self.read(), saved)
            self.assertEqual(self.request()["limits"], limits)
            self.assertEqual(path.read_bytes(), original)
        with self.server():
            self.assertEqual(self.read()["labels"], ["saved"])
            self.assertEqual(self.request()["limits"]["download_kib_s"], 42)


if __name__ == "__main__":
    check(Path.cwd() == Path("/workspace") and socket.if_nameindex() == [(1, "lo")],
          "requires offline Dogrun with private loopback")
    unittest.main()
