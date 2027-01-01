"""Local control-plane tests with real daemon sockets and disposable credentials."""

import hashlib
import http.client
import json
import os
import select
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager, ExitStack
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lab import HOST, LEECH_ID, PROTOCOL, Fixture, Leecher, Seeder, Wire, bencode, connect, listen, tracker

DAEMON = Path(sys.argv.pop(1)).resolve(strict=True)
CLI = Path(sys.argv.pop(1)).resolve(strict=True)
WEB = Path(sys.argv.pop(1)).resolve(strict=True)


def until(condition, timeout=4):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = condition()
        if value:
            return value
        time.sleep(0.01)
    raise TimeoutError("daemon did not reach expected state")


class DaemonHarness(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "state"
        self.data = self.root / "data"
        self.f = Fixture()
        self.meta = self.f.write(self.data, "http://127.0.0.1:1/announce?private=do-not-log")
        self.args = [DAEMON, "--state", self.state, "--allow-root", self.data, "--web", WEB]
        self.hash = self.f.info_hash.hex()

    @contextmanager
    def server(self, *args, killed=False, restore_signals=True):
        with subprocess.Popen([*self.args, *args], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, bufsize=0, restore_signals=restore_signals) as proc:
            try:
                if not select.select([proc.stdout], [], [], 5)[0]:
                    raise TimeoutError("daemon startup blocked")
                line = proc.stdout.readline()
                if not line.startswith(b"control http://127.0.0.1:"):
                    raise AssertionError(f"daemon startup failed: {proc.stderr.read(500)!r}")
                self.port = int(line.rsplit(b":", 1)[1])
                self.peer = int(proc.stdout.readline().rsplit(b":", 1)[1])
                self.assertEqual((self.state / "endpoint").read_text().strip(), f"{HOST}:{self.port}")
                yield proc
            finally:
                if proc.poll() is None:
                    proc.kill() if killed else proc.terminate()
                try:
                    code = proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                    raise
                logs = proc.stdout.read() + proc.stderr.read()
                for key in ["token", "viewer-token"]:
                    if (self.state / key).exists():
                        self.assertTrue((self.state / key).read_bytes().strip() not in logs, "secret in logs")
                self.assertNotIn(b"do-not-log", logs)
                if not killed:
                    self.assertEqual(code, 0)
                    self.assertFalse((self.state / "endpoint").exists())

    def assert_no_payload_handles(self, proc):
        # Sample only at a control round trip after the peer turn. Other
        # descriptors (such as the control socket) may close during the walk.
        if sys.platform != "linux":
            return
        for fd in Path(f"/proc/{proc.pid}/fd").iterdir():
            try:
                target = fd.readlink()
            except FileNotFoundError:
                continue
            self.assertFalse(target.is_relative_to(self.data), "payload descriptor outlived its turn")

    def request(self, path="/v1/snapshot", method="GET", body=None, *,
                role="token", headers=None, status=200):
        h = {}
        if role:
            h["Authorization"] = "Bearer " + (self.state / role).read_text().strip()
        if body is not None:
            h["Content-Type"] = "application/json"
            body = json.dumps(body)
        h.update(headers or {})
        c = http.client.HTTPConnection(HOST, self.port, timeout=4)
        try:
            c.request(method, path, body=body, headers=h)
            response = c.getresponse()
            data = response.read()
            self.assertEqual(response.status, status, f"{method} {path}")
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertIsNone(response.headers.get("Access-Control-Allow-Origin"))
            self.assertEqual(int(response.headers["Content-Length"]), len(data))
            if response.headers["Content-Type"].startswith("application/json"):
                return json.loads(data)
            return data
        finally:
            c.close()

    def add(self, status=200, **changes):
        args = dict(metadata=str(self.meta), root=str(self.data), mode="seed", connect="")
        args.update(changes)
        result = self.request("/v1/transfers", "POST", args, status=status)
        self.assertEqual(result["ok"], status == 200)
        return result

    def action(self, action, hash_=None, **options):
        return self.request(f"/v1/transfers/{hash_ or self.hash}/{action}", "POST", **options)

    def transfer(self, state=None, hash_=None):
        def match():
            for t in self.request()["transfers"]:
                if t["id"] == (hash_ or self.hash) and (not state or t["state"] == state):
                    return t
        return until(match)

    def cli(self, *args, status=0):
        result = subprocess.run([CLI, *args, "--state", self.state], capture_output=True, timeout=6)
        self.assertEqual(result.returncode, status, result.stderr[:250])
        return result.stdout


class Daemon(DaemonHarness):
    def test_authentication_scope_origin_and_token_files(self):
        with self.server():
            self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
            for name in ("token", "viewer-token", "endpoint"):
                self.assertEqual(stat.S_IMODE((self.state / name).stat().st_mode), 0o600)
            self.assertEqual(self.request("/", role=None), WEB.read_bytes())
            self.request(role=None, status=401)
            self.request(role=None, headers={"Authorization": "Bearer " + "0" * 64}, status=401)
            self.request(headers={"Host": "invalid.example"}, status=403)
            self.request(headers={"Origin": "http://127.0.0.1:1"}, status=403)
            self.request(headers={"Origin": "null"}, status=403)
            self.assertTrue(self.request(role="viewer-token")["read_only"])
            self.assertFalse(self.request()["read_only"])
            self.request("/metrics", status=404)
            self.request("/v1/transfers", "POST", {}, role="viewer-token", status=403)
            self.add()
            for action in ("pause", "resume", "remove", "recheck"):
                self.action(action, role="viewer-token", status=403)
            self.transfer("seeding")
        os.chmod(self.state / "token", 0o644)
        result = subprocess.run(self.args, capture_output=True, timeout=3)
        self.assertEqual(result.returncode, 1)
        self.assertFalse(result.stdout)

    def test_cli_uses_private_socket_after_unclean_exit(self):
        with self.server(killed=True):
            path = self.state / "control.sock"
            self.assertTrue(path.is_socket())
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        # Replacing the obsolete browser endpoint cannot redirect a local CLI command.
        with listen() as unrelated:
            (self.state / "endpoint").write_text(f"{HOST}:{unrelated.getsockname()[1]}\n")
            self.cli("status", status=1)
            self.assertEqual(select.select([unrelated], [], [], 0)[0], [])
        with self.server():
            self.assertIn(b"No transfers", self.cli("status"))
        self.assertFalse(path.exists())
        path.write_text("unrelated file")
        result = subprocess.run(self.args, capture_output=True, timeout=3)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(path.read_text(), "unrelated file")

    def test_recover_published_download_then_restart_with_missing_payload(self):
        with self.server():
            self.add()
            self.transfer("seeding")
        # Reconstruct the durable manifest immediately after the final rename
        # and before the transition from download to seed has been recorded.
        manifest = self.state / "session.json"
        saved = json.loads(manifest.read_bytes())
        saved["transfers"][0].update(mode="download", publishing=True)
        manifest.write_text(json.dumps(saved))
        with self.server():
            self.transfer("seeding")
            item = json.loads(manifest.read_bytes())["transfers"][0]
            self.assertEqual((item["mode"], item["publishing"]), ("seed", False))
        (self.data / self.f.name).rename(self.data / "unavailable")
        with self.server():
            self.transfer("error")
            self.assertFalse(list(self.data.glob(".typebt-*")))

    def test_full_publication_recovery_requires_physical_rename_directories(self):
        with self.server():
            self.add()
            self.transfer("seeding")
        manifest = self.state / "session.json"
        saved = json.loads(manifest.read_bytes())
        saved["transfers"][0].update(mode="download", publishing=True)
        manifest.write_text(json.dumps(saved))
        stage = self.data / (".typebt-" + hashlib.sha256(bencode(self.f.info)).hexdigest())
        stage.symlink_to(self.data)
        with self.server("--trust-stat"):
            row = self.transfer("error")
            self.assertIn("publication", row["reason"])
            self.assertTrue(json.loads(manifest.read_bytes())["transfers"][0]["publishing"])
            self.assertEqual(stage.readlink(), self.data)
            stage.unlink()
            stage.mkdir(mode=0o700)
            leftover = stage / "keep"
            leftover.write_bytes(b"untouched")
            self.action("recheck")
            self.assertEqual(self.transfer("seeding")["reused_bytes"], 0)
            item = json.loads(manifest.read_bytes())["transfers"][0]
            self.assertEqual((item["mode"], item["publishing"]), ("seed", False))
            self.assertEqual(leftover.read_bytes(), b"untouched")

    def test_publishing_never_replaces_missing_or_incomplete_stage(self):
        dest = self.data / "receiver"
        dest.mkdir()
        with self.server():
            self.add(mode="download", root=str(dest))
            self.transfer("downloading")
        stage, = dest.glob(".typebt-*")
        manifest = self.state / "session.json"
        saved = json.loads(manifest.read_bytes())
        saved["transfers"][0]["publishing"] = True
        manifest.write_text(json.dumps(saved))
        with self.server():
            self.assertIn("publication", self.transfer("error")["reason"])
            self.assertFalse((dest / self.f.name).exists())
        stage.rename(dest / "offline")
        with self.server():
            self.assertIn("publication", self.transfer("error")["reason"])
            self.action("recheck")
            self.transfer("error")
            self.assertFalse(list(dest.glob(".typebt-*")))

    def test_paused_initialization_reuses_its_own_scratch_directory(self):
        dest = self.data / "receiver"
        dest.mkdir()
        count = 2048
        info = {b"name": b"many", b"piece length": count,
                b"pieces": hashlib.sha1(b"x" * count).digest(),
                b"files": [{b"length": 1, b"path": [str(i).encode()]} for i in range(count)]}
        self.meta.write_bytes(bencode({b"info": info}))
        self.hash = hashlib.sha1(bencode(info)).hexdigest()
        with self.server():
            self.add(mode="download", root=str(dest))
            until(lambda: any(dest.glob(".typebt-*/many/*")))
            self.action("pause")
            self.transfer("paused")
            path, = dest.glob(".typebt-*")
            inode = path.stat().st_ino
            self.action("resume")
            self.transfer("downloading")
            result, = dest.glob(".typebt-*")
            self.assertEqual(result.stat().st_ino, inode)
            self.assertEqual(len(list((result / "many").iterdir())), count)

    def test_full_v2_identity_survives_actions_and_restart(self):
        from v2_vectors import fixture
        content = b"v2 verification" * 2048
        meta = fixture([([b"demo"], content)])
        self.meta.write_bytes(bencode(meta))
        (self.data / "demo").write_bytes(content)
        self.hash = hashlib.sha256(bencode(meta[b"info"])).hexdigest()
        with self.server():
            self.add()
            row = self.transfer("seeding")
            self.assertEqual((row["format"], row["info_hash_v2"]), ("v2", self.hash))
            self.action("pause", self.hash[:40], status=404)
            self.cli("pause", self.hash)
            self.transfer("paused")
        with self.server():
            self.transfer("paused")
            self.cli("resume", self.hash)
            self.transfer("seeding")
            self.action("remove")
        self.assertEqual((self.data / "demo").read_bytes(), content)

    def test_recover_complete_stage_before_publish_without_discovery(self):
        dest = self.data / "receiver"
        dest.mkdir()
        with self.server():
            self.add(mode="download", root=str(dest))
            self.transfer("downloading")
        stage, = dest.glob(".typebt-*")
        for name, content in self.f.verify(self.f.data).items():
            (stage / self.f.name / name).write_bytes(content)
        manifest = self.state / "session.json"
        saved = json.loads(manifest.read_bytes())
        saved["transfers"][0]["publishing"] = True
        manifest.write_text(json.dumps(saved))
        with self.server():
            self.transfer("seeding")
            self.assertFalse(stage.exists())
            row = json.loads(manifest.read_bytes())["transfers"][0]
            self.assertEqual((row["mode"], row["publishing"]), ("seed", False))
            self.f.verify(b"".join((dest / self.f.name / f[0]).read_bytes() for f in self.f.files))

    def test_completion_waits_for_inflight_started_announce(self):
        dest = self.data / "received"
        dest.mkdir()
        reply = bencode({b"interval": 120, b"peers": b""})
        answer = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(reply) + reply

        def expect(sock, event):
            sock.settimeout(2)
            payload = b""
            while b"\r\n\r\n" not in payload:
                chunk = sock.recv(4096)
                self.assertTrue(chunk)
                payload += chunk
            self.assertIn(b"event=" + event, payload)
            return payload

        with listen() as slow, listen() as source, self.server():
            self.f.write(self.data, f"http://{HOST}:{slow.getsockname()[1]}/announce")
            self.add(mode="download", announce=True, root=str(dest),
                     connect=f"{HOST}:{source.getsockname()[1]}")
            slow.settimeout(3)
            with slow.accept()[0] as starting:
                self.assertIn(b"left=229383", expect(starting, b"started"))
                with source.accept()[0] as peer:
                    Seeder(self.f).serve(peer)
                self.transfer("seeding")
                starting.sendall(answer)
            with slow.accept()[0] as complete:
                self.assertIn(b"left=0", expect(complete, b"completed"))
                complete.sendall(answer)
            until(lambda: self.transfer()["tracker_success"] == 2)
            self.action("pause")
            with slow.accept()[0] as stopped:
                expect(stopped, b"stopped")
                stopped.sendall(answer)

    def test_explicit_private_tracker_refusal_revokes_live_and_new_peers(self):
        def answer(sock, body):
            sock.settimeout(3)
            raw = b""
            while b"\r\n\r\n" not in raw:
                part = sock.recv(4096)
                self.assertTrue(part)
                raw += part
            encoded = bencode(body)
            sock.sendall(b"HTTP/1.0 200 OK\r\nContent-Length: %d\r\n\r\n" % len(encoded) + encoded)
            return raw

        # Use the real minimum reannounce interval. No test-only clock or
        # configuration can accidentally alter private tracker policy.
        with listen() as endpoint, self.server():
            url = f"http://{HOST}:{endpoint.getsockname()[1]}/announce"
            info = {**self.f.info, b"private": 1}
            self.meta.write_bytes(bencode({b"announce": url.encode(), b"info": info}))
            digest = hashlib.sha1(bencode(info)).digest()
            self.hash = digest.hex()
            self.add(announce=True)
            with endpoint.accept()[0] as first:
                raw = answer(first, {b"interval": 1, b"peers": b""})
                self.assertIn(b"event=started", raw)
            until(lambda: self.transfer()["tracker_success"] == 1)
            with connect(self.peer) as live:
                wire = Wire(live)
                wire.handshake(digest, LEECH_ID, True)
                self.assertEqual(wire.receive(), b"\x05" + self.f.bitfield)
                wire.message(b"\x02")
                self.assertEqual(wire.receive(), b"\x01")
                endpoint.settimeout(20)
                with endpoint.accept()[0] as second:
                    raw = answer(second, {b"failure reason": b"do-not-log"})
                    self.assertNotIn(b"event=", raw)
                self.assertEqual(live.recv(1), b"")
            row = self.transfer()
            self.assertEqual(row["tracker_failure"], 1)
            self.assertIn("rejected", row["tracker_status"])
            self.assertNotIn("do-not-log", str(row))
            self.assertIn("private tracker", row["reason"])
            self.assertEqual((row["upload_state"], row["inspect"]), ("private_tracker", "sources"))
            with connect(self.peer) as later:
                later.sendall(b"\x13BitTorrent protocol" + bytes(8) + digest + LEECH_ID)
                self.assertEqual(later.recv(1), b"")

    def test_tracker_timeout_keeps_peers_and_controls_responsive(self):
        with listen() as silent, self.server("--metrics"):
            url = f"http://{HOST}:{silent.getsockname()[1]}/announce"
            self.f.write(self.data, url)
            self.add(announce=True)
            with silent.accept()[0] as tracking:
                tracking.settimeout(1)
                self.assertIn(b"event=started", tracking.recv(4096))
                start = time.monotonic()
                self.assertEqual(self.transfer("seeding")["tracker_status"], "Announcing")
                with connect(self.peer) as peer:
                    Leecher(self.f).download(peer, timeout=1)
                self.assertLess(time.monotonic() - start, 1.25)
                until(lambda: b"typebt_tracker_timeouts_total 1\n" in self.request("/metrics"))
                self.assertEqual(self.transfer()["tracker_failure"], 1)
                self.assertEqual(tracking.recv(1), b"")

    def test_pause_cancels_pending_tracker_and_rejects_late_work(self):
        with listen() as silent, self.server():
            self.f.write(self.data, f"http://{HOST}:{silent.getsockname()[1]}/announce")
            self.add(announce=True)
            with silent.accept()[0] as tracking:
                tracking.settimeout(1)
                self.assertIn(b"event=started", tracking.recv(4096))
                start = time.monotonic()
                self.action("pause")
                self.assertEqual(tracking.recv(1), b"")
                self.assertLess(time.monotonic() - start, 1)
                self.assertEqual(self.transfer("paused")["tracker_success"], 0)

    def test_tracker_failover_reaches_fourth_destination_in_later_tier(self):
        with ExitStack() as stack, tracker() as (good, records), self.server():
            blocked = []
            for _ in range(3):
                # Reserve a port without listening. Each connection must
                # fail regardless of other activity in this namespace.
                reserved = stack.enter_context(socket.socket())
                reserved.bind((HOST, 0))
                blocked.append(f"https://{HOST}:{reserved.getsockname()[1]}/announce".encode())
            self.meta.write_bytes(bencode({b"info": self.f.info,
                                           b"announce-list": [blocked, [good.encode()]]}))
            self.add(announce=True)
            until(lambda: self.transfer()["tracker_success"] == 1)
            self.assertEqual(self.transfer()["tracker_failure"], 3)
            self.assertEqual([r[b"event"] for r in records], [b"started"])
            self.action("pause")
            until(lambda: len(records) == 2)
            self.assertEqual(records[1][b"event"], b"stopped")

    def test_idle_seed_reloads_only_authenticated_hash_pages(self):
        # The last digest lives alone on the second page.
        count = 1025
        data = bytes(n % 239 for n in range(count))
        hashes = b"".join(hashlib.sha1(bytes([value])).digest() for value in data)
        info = {b"length": count, b"piece length": 1, b"name": b"paged", b"pieces": hashes}
        (self.data / "paged").write_bytes(data)
        self.meta.write_bytes(bencode({b"info": info}))
        self.hash = hashlib.sha1(bencode(info)).hexdigest()

        def request(index):
            with connect(self.peer) as sock:
                wire = Wire(sock)
                wire.handshake(bytes.fromhex(self.hash), LEECH_ID, True)
                self.assertEqual(wire.receive(), b"\x05" + b"\xff" * 128 + b"\x80")
                wire.message(b"\x02")
                self.assertEqual(wire.receive(), b"\x01")
                wire.message(struct.pack("!BIII", 6, index, 0, 1))
                if index == 1024:
                    self.assertEqual(wire.receive()[9:], data[-1:])
                else:
                    self.assertEqual(sock.recv(1), b"")

        with self.server("--metrics"):
            self.add()
            self.transfer("seeding")
            request(1024)
            self.assertIn(b"typebt_metadata_read_bytes_total 20520\n", self.request("/metrics"))
            metadata, = self.state.glob("*.torrent")
            value = bytearray(metadata.read_bytes())
            value[value.index(hashes) + 10] ^= 1
            metadata.write_bytes(value)
            request(0)
            self.assertEqual(self.transfer("error")["uploaded"], 1)

    def test_small_job_finishes_during_long_check(self):
        # Adjacent tiny pieces share reads. Use a sparse file so even a
        # batched verifier needs thousands of turns, with no large fixture.
        count, piece = 32768, 16384
        digest = hashlib.sha1(bytes(piece)).digest()
        big = {b"length": count * piece, b"piece length": piece,
               b"name": b"long", b"pieces": digest * count}
        path = self.data / "long.torrent"
        path.write_bytes(bencode({b"info": big}))
        with (self.data / "long").open("xb") as file:
            file.truncate(count * piece)
        with self.server():
            self.add(metadata=str(path))
            self.add()
            self.transfer("seeding")
            running = self.transfer(hash_=hashlib.sha1(bencode(big)).hexdigest())
            self.assertEqual(running["state"], "checking")
            self.assertGreater(running["verified_pieces"], 0)
            self.assertLess(running["verified_pieces"], count)
            self.action("remove", running["id"])
            self.assertEqual(self.transfer()["state"], "seeding")

    def test_summary_skips_large_file_lists_and_supports_offset_zero(self):
        files = [{b"length": 1, b"path": [f"{i:04d}".encode()]} for i in range(130)]
        info = {b"files": files, b"name": b"many", b"piece length": 1024,
                b"pieces": hashlib.sha1(b"z" * len(files)).digest()}
        (self.data / "many").mkdir()
        for f in files:
            (self.data / "many" / f[b"path"][0].decode()).write_bytes(b"z")
        self.meta.write_bytes(bencode({b"info": info}))
        self.hash = hashlib.sha1(bencode(info)).hexdigest()
        with self.server():
            self.add()
            row = self.transfer("seeding")
            self.assertTrue(row["files_deferred"])
            self.assertEqual((row["file_count"], row["files"]), (130, []))
            route = f"/v1/transfers/{self.hash}/files?offset="
            for offset, size in [(0, 128), (128, 2), (129, 1)]:
                page = self.request(route + str(offset), role="viewer-token")
                self.assertEqual((page["offset"], len(page["files"])), (offset, size))
                self.assertEqual(page["files"][0]["path"], f"{offset:04d}")
            self.request(route + "130", status=400)

    def test_single_writer_and_invalid_startup(self):
        with self.server():
            result = subprocess.run(self.args, capture_output=True, timeout=3)
            self.assertEqual(result.returncode, 1)
            self.assertFalse(result.stdout)
            self.assertEqual(self.request()["transfers"], [])
        for extra in (["--http", "0.0.0.0:0"], ["--listen", "[::]:0"], ["--allow-root", "/"]):
            result = subprocess.run([*self.args, *extra], capture_output=True, timeout=3)
            self.assertEqual(result.returncode, 1)
        os.chmod(self.state, 0o755)
        self.assertEqual(subprocess.run(self.args, capture_output=True, timeout=3).returncode, 1)

    def test_partial_fast_download_only_yields_to_an_actual_waiting_piece(self):
        from lab import BLOCK, PROTOCOL
        size = 64 * 1024 * 1024
        large = {b"name": b"large", b"length": size, b"piece length": size, b"pieces": b"x" * 20}
        tiny = {b"name": b"tiny", b"length": 2, b"piece length": 1,
                b"pieces": hashlib.sha1(b"a").digest() + hashlib.sha1(b"b").digest()}

        def register(info, sock):
            meta = self.data / (info[b"name"].decode() + ".torrent")
            meta.write_bytes(bencode({b"info": info}))
            digest = hashlib.sha1(bencode(info)).digest()
            self.add(metadata=str(meta), mode="download")
            self.transfer("downloading", digest.hex())
            w = Wire(sock, 15)
            w.send(PROTOCOL + bytes(7) + b"\x04" + digest + LEECH_ID)
            self.assertTrue(w.read(68)[27] & 4)
            self.assertEqual((w.receive(), w.receive()), (b"\x0f", b"\x02"))
            w.message(b"\x05\x80")
            w.message(b"\x01")
            return digest.hex(), w

        def choke(w, pending):
            w.message(b"\x00")
            for block in pending:
                w.message(b"\x10" + block[1:])

        with self.server("--metrics"), connect(self.peer) as second:
            small_id, small = register(tiny, second)
            self.assertEqual(small.receive(), struct.pack("!BIII", 6, 0, 0, 1))
            small.message(b"\x07" + bytes(8) + b"a")
            until(lambda: self.transfer(hash_=small_id)["verified_pieces"] == 1)
            with connect(self.peer) as first:
                big_id, big = register(large, first)
                blocks = [big.receive() for _ in range(16)]
                self.assertEqual(blocks[0], struct.pack("!BIII", 6, 0, 0, BLOCK))
                big.message(b"\x00")
                big.message(b"\x07" + bytes(8) + bytes(BLOCK))
                for block in blocks[1:]:
                    big.message(b"\x10" + block[1:])
                until(lambda: self.transfer(hash_=big_id)["outstanding"] == 0)
                # Cross more than two maintenance ticks. The other peer
                # only has a piece we already verified.
                self.assertFalse(select.select([first, second], [], [], 3.2)[0])
                self.assertIn(b"typebt_download_reserved_bytes 67108864\n", self.request("/metrics"))
                big.message(b"\x01")
                again = [big.receive() for _ in range(16)]
                self.assertEqual(again[:15], blocks[1:])
                self.assertEqual(again[-1], struct.pack("!BIII", 6, 0, 16 * BLOCK, BLOCK))
                choke(big, again)
                small.message(struct.pack("!BI", 4, 1))
                self.assertEqual(small.receive(), struct.pack("!BIII", 6, 1, 0, 1))
                small.message(b"\x07" + struct.pack("!II", 1, 0) + b"b")
                self.transfer("seeding", small_id)
                self.assertEqual((self.data / "tiny").read_bytes(), b"ab")
                self.assertIn(b"typebt_download_reserved_bytes 0\n", self.request("/metrics"))
                self.action("remove", big_id)

    @contextmanager
    def endgame(self, corrupt=False):
        from lab import BLOCK, PROTOCOL
        content = b"x" * BLOCK + b"abcdefg"
        info = {b"name": b"finish", b"length": len(content), b"piece length": 2 * BLOCK,
                b"pieces": hashlib.sha1(content).digest()}
        self.meta.write_bytes(bencode({b"info": info}))
        self.hash = hashlib.sha1(bencode(info)).hexdigest()

        def hello(sock, peer):
            w = Wire(sock, 8)
            w.send(PROTOCOL + bytes(7) + b"\x04" + bytes.fromhex(self.hash) + peer)
            self.assertTrue(w.read(68)[27] & 4)
            self.assertEqual((w.receive(), w.receive()), (b"\x0f", b"\x02"))
            w.message(b"\x0e")
            w.message(b"\x01")
            return w

        with self.server("--metrics"):
            self.add(mode="download")
            self.transfer("downloading")
            with connect(self.peer) as first, connect(self.peer) as second:
                owner = hello(first, LEECH_ID)
                self.assertEqual(owner.receive(), struct.pack("!BIII", 6, 0, 0, BLOCK))
                last = owner.receive()
                self.assertEqual(last, struct.pack("!BIII", 6, 0, BLOCK, 7))
                first_block = bytes(BLOCK) if corrupt else content[:BLOCK]
                owner.message(b"\x07" + bytes(8) + first_block)
                helper = hello(second, b"-PY0001-second000002")
                self.assertEqual(helper.receive(), last)
                stats = self.request("/metrics")
                for name, value in (("download_slots", 1), ("download_reserved_bytes", len(content)),
                                    ("endgame_active", 1), ("endgame_started_total", 1)):
                    self.assertIn(f"typebt_{name} {value}\n".encode(), stats)
                yield owner, helper, last, content
                stats = self.request("/metrics")
                for name in ("download_slots", "download_reserved_bytes", "endgame_active"):
                    self.assertIn(f"typebt_{name} 0\n".encode(), stats)

    def test_endgame_helper_wins_and_cancels_only_the_missing_block(self):
        with self.endgame() as (owner, helper, last, content):
            helper.message(b"\x07" + last[1:9] + content[-7:])
            self.assertEqual(owner.receive(), b"\x08" + last[1:])
            row = self.transfer("seeding")
            self.assertEqual((row["downloaded"], row["verified_bytes"]), (len(content), len(content)))
            self.assertEqual((self.data / "finish").read_bytes(), content)
            stats = self.request("/metrics")
            self.assertIn(b"typebt_endgame_helped_total 1\n", stats)
            self.assertIn(b"typebt_endgame_cancels_total 1\n", stats)

    def test_endgame_owner_disconnect_transfers_assembly_to_helper(self):
        with self.endgame() as (owner, helper, last, content):
            owner.sock.close()
            until(lambda: self.transfer()["peers"] == 1)
            helper.message(b"\x07" + last[1:9] + content[-7:])
            self.transfer("seeding")
            self.assertEqual((self.data / "finish").read_bytes(), content)

    def test_endgame_reject_leaves_original_request_live(self):
        with self.endgame() as (owner, helper, last, content):
            helper.message(b"\x10" + last[1:])
            until(lambda: self.transfer()["outstanding"] == 1)
            owner.message(b"\x07" + last[1:9] + content[-7:])
            self.transfer("seeding")
            self.assertEqual((self.data / "finish").read_bytes(), content)
            self.assertIn(b"typebt_endgame_helped_total 0\n", self.request("/metrics"))

    def test_endgame_corrupt_earlier_bytes_do_not_disqualify_the_helper(self):
        from lab import BLOCK
        with self.endgame(corrupt=True) as (owner, helper, last, content):
            helper.message(b"\x07" + last[1:9] + content[-7:])
            self.assertEqual(owner.receive(), b"\x08" + last[1:])
            until(lambda: self.transfer()["hash_failures"] == 1)
            self.assertFalse((self.data / "finish").exists())
            self.assertEqual(self.transfer()["peers"], 2)
            owner.sock.close()
            # No trustworthy attribution. Retry the whole piece from one
            # peer, keeping the helper available even when it replied last.
            self.assertEqual(helper.receive(), struct.pack("!BIII", 6, 0, 0, BLOCK))
            self.assertEqual(helper.receive(), last)
            helper.message(b"\x07" + bytes(8) + content[:BLOCK])
            helper.message(b"\x07" + last[1:9] + content[-7:])
            self.assertEqual(self.transfer("seeding")["hash_failures"], 1)
            self.assertEqual((self.data / "finish").read_bytes(), content)

    def test_endgame_two_rejects_retry_only_the_tail(self):
        with self.endgame() as (owner, helper, last, content):
            owner.message(b"\x10" + last[1:])
            helper.message(b"\x10" + last[1:])
            ready = select.select([owner.sock, helper.sock], [], [], 3)[0]
            self.assertEqual(len(ready), 1)
            sender = owner if owner.sock in ready else helper
            self.assertEqual(sender.receive(), last)
            sender.message(b"\x07" + last[1:9] + content[-7:])
            self.assertEqual(self.transfer("seeding")["downloaded"], len(content))
            self.assertEqual((self.data / "finish").read_bytes(), content)

    def test_lost_large_waiter_unblocks_smaller_downloads(self):
        from lab import BLOCK

        def register(name, size, sock):
            info = {b"name": name, b"length": size, b"piece length": size, b"pieces": b"x" * 20}
            meta = self.data / (name.decode() + ".torrent")
            meta.write_bytes(bencode({b"info": info}))
            digest = hashlib.sha1(bencode(info)).digest()
            self.add(metadata=str(meta), mode="download")
            self.transfer("downloading", digest.hex())
            w = Wire(sock, 8)
            w.handshake(digest, LEECH_ID, True)
            self.assertEqual((w.receive(), w.receive()), (b"\x05\x00", b"\x02"))
            w.message(b"\x05\x80")
            w.message(b"\x01")
            return w

        for action in ("choke", "disconnect"):
            with self.subTest(action=action), self.server("--metrics"), connect(self.peer) as first, \
                    connect(self.peer) as waiting, connect(self.peer) as last:
                a = register(b"active", 32 << 20, first)
                self.assertEqual(a.receive(), struct.pack("!BIII", 6, 0, 0, BLOCK))
                b = register(b"waiting", 64 << 20, waiting)
                c = register(b"small", 1 << 20, last)
                self.assertFalse(select.select([waiting, last], [], [], 0.15)[0])
                if action == "choke":
                    b.message(b"\x00")
                else:
                    waiting.close()
                self.assertTrue(select.select([last], [], [], 2)[0])
                self.assertEqual(c.receive(), struct.pack("!BIII", 6, 0, 0, BLOCK))
                self.assertIn(b"typebt_download_reserved_bytes 34603008\n", self.request("/metrics"))
                for row in self.request()["transfers"]:
                    self.action("remove", row["id"])

    def test_endgame_pause_releases_both_peers_and_one_buffer(self):
        with self.endgame() as (owner, helper, _, _):
            self.action("pause")
            self.assertEqual(owner.sock.recv(1), b"")
            self.assertEqual(helper.sock.recv(1), b"")
            self.assertEqual(self.transfer("paused")["outstanding"], 0)
            self.assertFalse((self.data / "finish").exists())
            self.action("resume")
            self.assertEqual(self.transfer("downloading")["verified_pieces"], 0)

    def test_maximum_piece_returns_budget_to_waiting_transfer(self):
        # The first peer has two 64 MiB pieces; its first commit releases the
        # whole download budget. The second peer must get the next turn.
        size = 64 * 1024 * 1024
        block = b"q" * 16384
        h = hashlib.sha1()
        for _ in range(size // len(block)):
            h.update(block)
        large = {b"name": b"large", b"length": 2 * size, b"piece length": size, b"pieces": h.digest() * 2}
        tiny = {b"name": b"tiny", b"length": 1, b"piece length": 1, b"pieces": hashlib.sha1(b"z").digest()}

        def register(info):
            path = self.data / (info[b"name"].decode() + ".torrent")
            path.write_bytes(bencode({b"info": info}))
            self.add(metadata=str(path), mode="download")
            digest = hashlib.sha1(bencode(info)).digest()
            self.transfer("downloading", digest.hex())
            return digest

        def offer(sock, digest, bits):
            w = Wire(sock, 30)
            w.handshake(digest, LEECH_ID, True)
            self.assertEqual(w.receive(), b"\x05\x00")
            self.assertEqual(w.receive(), b"\x02")
            w.message(b"\x05" + bits)
            w.message(b"\x01")
            return w

        with self.server("--metrics"):
            big_id, small_id = register(large), register(tiny)
            with connect(self.peer) as first, connect(self.peer) as second:
                big = offer(first, big_id, b"\xc0")
                self.assertEqual(big.receive(), struct.pack("!BIII", 6, 0, 0, len(block)))
                small = offer(second, small_id, b"\x80")
                waiting = until(lambda: (r := self.transfer(hash_=small_id.hex()))["heading"] ==
                                "Waiting for a download buffer" and r)
                self.assertIs(waiting["peer_list"][0].get("waiting_for_buffer"), True)
                self.assertFalse(waiting.get("download_limited"))
                self.assertIn(b"typebt_download_buffer_waiters 1\n", self.request("/metrics"))
                self.assertIn(b"typebt_download_reserved_bytes 67108864\n", self.request("/metrics"))
                for at in range(0, size, len(block)):
                    if at:
                        self.assertEqual(big.receive(), struct.pack("!BIII", 6, 0, at, len(block)))
                    big.message(struct.pack("!BII", 7, 0, at) + block)
                self.assertEqual(select.select([first, second], [], [], 5)[0], [second])
                self.assertEqual(small.receive(), struct.pack("!BIII", 6, 0, 0, 1))
                small.message(b"\x07" + bytes(8) + b"z")
                self.assertEqual(big.receive(), struct.pack("!BIII", 6, 1, 0, len(block)))
                self.transfer("seeding", small_id.hex())
                self.assertEqual((self.data / "tiny").read_bytes(), b"z")
                self.action("pause", big_id.hex())
                stats = self.request("/metrics")
                self.assertIn(b"typebt_download_slots 0\n", stats)
                self.assertIn(b"typebt_download_buffer_waiters 0\n", stats)
                self.assertIn(b"typebt_download_reserved_bytes 0\n", stats)
                self.assertFalse((self.data / "large").exists())

    def test_many_file_live_io_keeps_controls_responsive_after_peer_close(self):
        # A complete piece arrives just before EOF. Its write must proceed
        # without the peer; publication and later cache fills share the loop.
        count = 2048
        data = bytes(n % 239 for n in range(count))
        info = {b"name": b"spans", b"piece length": count,
                b"pieces": hashlib.sha1(data).digest(),
                b"files": [{b"length": 1, b"path": [str(i).encode()]} for i in range(count)]}
        self.meta.write_bytes(bencode({b"info": info}))
        self.hash = hashlib.sha1(bencode(info)).hexdigest()

        def during(metric):
            for _ in range(60):
                row = self.transfer()
                io = row.get("io", {})
                if io.get(metric) != 1:
                    continue
                self.assertIsInstance(io[f"oldest_{metric[:-1]}_ms"], int)
                if metric == "writes":
                    self.assertEqual(io["uncommitted_bytes"], count)
                    self.assertIn("saving", row["reason"])
                else:
                    self.assertGreater(io["unread_bytes"], 0)
                    self.assertEqual(row["upload_state"], "reading")
                    self.assertLessEqual(io["unread_bytes"], count)
                    self.assertIn("checking data for upload", row["reason"])
                    self.assertEqual(io["pending_bytes"], count)
                    self.assertEqual(row["peer_list"][0]["pending_bytes"], count)
                    self.assertEqual(io["buffered_bytes"], 0)
                    self.assertIsNone(io.get("read_age_ms"))
                stats = self.request("/metrics")
                # The operation can finish between these independent samples.
                if f"typebt_storage_{metric}_pending 1\n".encode() not in stats:
                    operation = "commit" if metric == "writes" else "read"
                    self.assertIn(f"typebt_storage_{operation}_duration_seconds_count 1\n".encode(), stats)
                    return
                if metric == "writes":
                    self.assertIn(f"typebt_storage_uncommitted_bytes {count}\n".encode(), stats)
                else:
                    self.assertIn(f"typebt_upload_pending_bytes {count}\n".encode(), stats)
                return
            self.fail(f"control was unable to observe an in-progress {metric} batch")

        with self.server("--metrics"):
            self.add(mode="download")
            self.transfer("downloading")
            with connect(self.peer) as sock:
                wire = Wire(sock)
                wire.handshake(bytes.fromhex(self.hash), LEECH_ID, True)
                self.assertEqual(wire.receive(), b"\x05\x00")
                self.assertEqual(wire.receive(), b"\x02")
                wire.message(b"\x05\x80")
                wire.message(b"\x01")
                self.assertEqual(wire.receive(), struct.pack("!BIII", 6, 0, 0, count))
                wire.message(b"\x07" + bytes(8) + data)
            during("writes")
            self.assertEqual(self.transfer("seeding")["verified_bytes"], count)
            with connect(self.peer) as sock:
                wire = Wire(sock)
                wire.handshake(bytes.fromhex(self.hash), LEECH_ID, True)
                self.assertEqual(wire.receive(), b"\x05\x80")
                wire.message(b"\x02")
                self.assertEqual(wire.receive(), b"\x01")
                wire.message(struct.pack("!BIII", 6, 0, 0, count))
                during("reads")
                self.assertEqual(wire.receive(), b"\x07" + bytes(8) + data)
            self.assertEqual(self.transfer()["seed_read_bytes"], count)
            self.action("pause")
            stats = self.request("/metrics")
            for name in ("pool_bytes", "storage_unread_bytes", "storage_uncommitted_bytes",
                         "upload_pending_bytes", "upload_buffered_bytes"):
                self.assertIn(f"typebt_{name} 0\n".encode(), stats)
            for operation in ("commit", "read"):
                self.assertIn(f"typebt_storage_{operation}_duration_seconds_count 1\n".encode(), stats)

    def test_utp_fin_releases_partial_work_and_excludes_new_assignments(self):
        from test_utp import DATA, FIN, STATE, SYN, packet

        # A seed can close as soon as it has sent its last block. Its final
        # ACK is deliberately withheld so it remains in transport teardown.
        payload = b"xy"
        info = {b"length": 2, b"name": b"two", b"piece length": 1,
                b"pieces": b"".join(hashlib.sha1(bytes([v])).digest() for v in payload)}
        digest = hashlib.sha1(bencode(info)).digest()
        self.hash = digest.hex()
        self.meta.write_bytes(bencode({b"info": info}))
        seed_data = self.data / "source"
        seed_data.mkdir()
        (seed_data / "two").write_bytes(payload)
        with self.server("--metrics", "--utp"), socket.socket(type=socket.SOCK_DGRAM) as sock:
            self.add(mode="download")
            self.transfer("downloading")
            sock.settimeout(3)
            sock.connect((HOST, self.peer))

            def send(kind, seq, ack, body=b""):
                sock.send(struct.pack("!BBHIIIHH", (kind << 4) + 1, 0, 60 if kind == SYN else 61,
                                      1, 0, 65536, seq, ack & 65535) + body)

            send(SYN, 1, 0)
            kind, cid, seq, ack, _ = packet(sock.recv(65535))
            self.assertEqual((kind, cid, ack), (STATE, 60, 1))
            hello = b"\x13BitTorrent protocol" + bytes(8) + digest + LEECH_ID
            send(DATA, 2, seq - 1, hello + struct.pack("!IBBIB", 2, 5, 192, 1, 1))
            stream = bytearray()
            request = struct.pack("!IBIII", 13, 6, 0, 0, 1)
            for _ in range(6):
                kind, cid, seq, ack, body = packet(sock.recv(65535))
                if kind != DATA:
                    continue
                stream.extend(body)
                if request in stream[68:]:
                    break
            self.assertIn(request, stream[68:])
            send(FIN, 3, seq, struct.pack("!IBII", 10, 7, 0, 0) + b"x")
            kind, _, _, ack, _ = packet(sock.recv(65535))
            self.assertEqual((kind, ack), (FIN, 3))
            until(lambda: self.transfer()["verified_pieces"] == 1)
            observed = self.request("/metrics")
            self.assertIn(b"typebt_download_reserved_bytes 0\n", observed)
            self.assertIn(b"typebt_utp_closing 1\n", observed)
            self.assertEqual(self.transfer()["peers"], 0)
            with subprocess.Popen([CLI, "seed", self.meta, seed_data, "--utp", "--connect",
                                   f"{HOST}:{self.peer}"], stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE) as second:
                try:
                    row = self.transfer("seeding")
                    self.assertEqual(row["verified_pieces"], 2)
                    self.assertEqual((self.data / "two").read_bytes(), payload)
                    self.assertEqual(row["downloaded"], 2)
                finally:
                    second.terminate()
                    second.wait(timeout=4)
            self.action("pause")
            self.assertIn(b"typebt_utp_closing 0\n", self.request("/metrics"))

    def test_utp_success_closes_both_ends_beyond_global_capacity(self):
        # Sequential downloads must not build up idle peer slots on the
        # long-running seed after the short-lived CLI exits.
        info = {b"length": 1, b"piece length": 16384, b"name": b"tiny",
                b"pieces": hashlib.sha1(b"x").digest()}
        self.meta.write_bytes(bencode({b"info": info}))
        (self.data / "tiny").write_bytes(b"x")
        self.hash = hashlib.sha1(bencode(info)).hexdigest()
        with self.server("--metrics", "--utp"):
            self.add()
            self.transfer("seeding")
            for i in range(66):
                dest = self.data / f"dest-{i}"
                dest.mkdir()
                result = subprocess.run([CLI, "download", self.meta, dest, "--utp", "--connect",
                                         f"{HOST}:{self.peer}"], capture_output=True, timeout=4)
                self.assertEqual(result.returncode, 0, result.stderr[:180])
                self.assertEqual((dest / "tiny").read_bytes(), b"x")
            until(lambda: self.transfer()["peers"] == 0)
            until(lambda: b"typebt_utp_closing 0\n" in self.request("/metrics"))
            metrics = self.request("/metrics")
            self.assertIn(b"typebt_utp_timeouts_total 0\n", metrics)
            self.assertIn(b"typebt_utp_size_errors_total 0\n", metrics)
            self.assertIn(b"typebt_utp_size_reductions_total 0\n", metrics)
            self.assertIn(b"typebt_uploaded_bytes_total 66\n", metrics)

    def test_udp_requests_share_listener_with_tcp_and_account_once(self):
        from test_utp import DATA, FIN, RESET, STATE, SYN, packet

        # Use a separate implementation of the minimum BEP 29 exchange.
        # Both endpoints wrap the connection or packet ID during setup.
        syn_id = 65535
        conn = 0

        def encode(kind, cid, seq, ack, payload=b""):
            timestamp = (time.monotonic_ns() // 1000) & 0xFFFFFFFF
            return struct.pack("!BBHIIIHH", (kind << 4) + 1, 0, cid, timestamp, 0, 65536,
                               seq & 65535, ack & 65535) + payload

        def receive(sock, expect):
            for _ in range(8):
                kind, cid, seq, ack, payload = packet(sock.recv(65535))
                self.assertEqual(cid, syn_id)
                if kind == expect:
                    return seq, ack, payload
                self.assertEqual(kind, STATE)
            self.fail(f"missing µTP packet type {expect}")

        with (self.server("--metrics", "--utp"), socket.socket(type=socket.SOCK_DGRAM) as sock,
              socket.socket(type=socket.SOCK_DGRAM) as other):
            self.add()
            self.transfer("seeding")
            for endpoint in (sock, other):
                endpoint.connect((HOST, self.peer))
                endpoint.settimeout(2)
            sock.send(encode(SYN, syn_id, 65535, 0))
            initial, ack, _ = receive(sock, STATE)
            self.assertEqual(ack, 65535)
            sock.send(encode(SYN, syn_id, 65535, 0))
            self.assertEqual(receive(sock, STATE)[:2], (initial, 65535))
            hello = b"\x13BitTorrent protocol" + bytes(8) + self.f.info_hash + LEECH_ID
            sock.send(encode(DATA, conn, 0, initial - 1, hello))
            seq, ack, handshake = receive(sock, DATA)
            self.assertEqual((seq, ack), (initial, 0))
            self.assertEqual(handshake[28:48], self.f.info_hash)
            self.assertEqual(handshake[68:], struct.pack("!IB", 1 + len(self.f.bitfield), 5) + self.f.bitfield)
            # Lose an ACK: retransmission must preserve packet boundaries.
            again, _, retransmission = receive(sock, DATA)
            self.assertEqual((again, retransmission), (seq, handshake))
            sock.send(encode(STATE, conn, 1, seq))
            sock.send(encode(RESET, 1, 1, seq))
            other.send(encode(RESET, conn, 1, seq))
            sock.send(encode(DATA, conn, 1, seq, struct.pack("!IB", 1, 2)))
            seq, ack, reply = receive(sock, DATA)
            self.assertEqual((ack, reply), (1, struct.pack("!IB", 1, 1)))
            sock.send(encode(DATA, conn, 2, seq, struct.pack("!IBIII", 13, 6, 0, 0, 11)))
            seq, ack, payload = receive(sock, DATA)
            self.assertEqual(ack, 2)
            self.assertEqual(payload, struct.pack("!IBII", 20, 7, 0, 0) + self.f.data[:11])
            sock.send(encode(STATE, conn, 3, seq))
            with connect(self.peer) as tcp:
                Wire(tcp).handshake(self.f.info_hash, LEECH_ID, True)
                until(lambda: self.transfer()["peers"] == 2)
                row = self.transfer()
                self.assertEqual(row["uploaded"], 11)
                peers = {p["transport"]: p for p in row["peer_list"]}
                self.assertEqual(set(peers), {"tcp", "utp"})
                self.assertEqual(peers["utp"]["protocol"], "v1")
                self.assertEqual(peers["utp"]["uploaded"], 11)
                self.assertEqual(peers["utp"]["direction"], "inbound")
                self.assertGreater(peers["utp"]["retransmissions"], 0)
                self.assertGreater(peers["utp"]["utp_window"], 0)
                self.assertGreater(peers["utp"]["utp_rtt_us"], 0)
                metrics = self.request("/metrics")
                self.assertIn(b"typebt_utp_peers 1\n", metrics)
                self.assertIn(b"typebt_utp_ignored_total 2\n", metrics)
                self.assertIn(b"typebt_uploaded_bytes_total 11\n", metrics)
            finish = encode(FIN, conn, 3, seq)
            sock.send(finish)
            last, ack, _ = receive(sock, FIN)
            self.assertEqual(ack, 3)
            sock.send(encode(STATE, conn, 4, last))
            until(lambda: self.transfer()["peers"] == 0)
            sock.send(finish)
            self.assertEqual(receive(sock, STATE)[1], 3)
            self.assertIn(b"typebt_utp_peers 0\n", self.request("/metrics"))
            self.assertNotIn(b"typebt_utp_retransmissions_total 0\n", self.request("/metrics"))
            self.action("pause")
            self.assertEqual(self.transfer("paused")["peers"], 0)

    def test_utp_outgoing_seed_and_download_publication(self):
        with self.server("--metrics", "--utp"):
            dest = self.data / "received"
            dest.mkdir()
            with subprocess.Popen([CLI, "download", self.meta, dest, "--utp"], stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE) as child:
                try:
                    from interop import listening_port
                    port = listening_port(child.stdout)
                    self.add(connect=f"{HOST}:{port}")
                    self.assertEqual(child.wait(timeout=8), 0)
                    self.assertEqual(self.transfer("seeding")["uploaded"], len(self.f.data))
                    self.assertNotIn(b"typebt_utp_sent_total 0\n", self.request("/metrics"))
                finally:
                    if child.poll() is None:
                        child.kill()
                        child.wait()
            self.action("remove")
            dest = self.data / "another"
            dest.mkdir()
            with subprocess.Popen([CLI, "seed", self.meta, self.data, "--utp"], stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE) as child:
                try:
                    port = listening_port(child.stdout)
                    self.add(root=str(dest), mode="download", connect=f"{HOST}:{port}")
                    row = self.transfer("seeding")
                    self.assertEqual(row["downloaded"], len(self.f.data))
                    self.assertEqual(row["verified_bytes"], len(self.f.data))
                    self.assertEqual(row["hash_failures"], 0)
                    self.assertIn(b"typebt_download_reserved_bytes 0\n", self.request("/metrics"))
                finally:
                    child.terminate()
                    child.wait(timeout=5)
            result = subprocess.run([CLI, "verify", self.meta, dest, "--json"], capture_output=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr[:240])

    def test_choked_allowed_fast_reader_counts_without_explicit_interest(self):
        with self.server("--metrics"):
            self.add()
            self.transfer("seeding")
            with connect(self.peer) as sock:
                wire = Wire(sock)
                wire.send(PROTOCOL + bytes(7) + b"\x04" + self.f.info_hash + LEECH_ID)
                self.assertEqual(wire.read(68)[27] & 4, 4)
                self.assertEqual(wire.receive(), b"\x0e")
                grants = [struct.unpack("!BI", wire.receive()) for _ in self.f.pieces]
                self.assertEqual(sorted(grants), [(17, i) for i in range(len(self.f.pieces))])
                wire.message(b"\x0f")
                wire.message(struct.pack("!BIII", 6, 0, 0, 16384))
                self.assertEqual(wire.receive()[9:], self.f.pieces[0][:16384])
                row = self.transfer()
                self.assertEqual((row["interested"], row["unchoked"], row["upload_state"]), (0, 0, "sending"))
                self.assertIn(b'typebt_upload_transfers{state="sending"} 1\n', self.request("/metrics"))
                until(lambda: self.transfer()["upload_state"] == "no_interest")

    def test_real_peer_snapshot_metrics_cache_and_remove(self):
        with self.server("--metrics"):
            self.request("/metrics", role=None, status=401)
            self.add()
            self.add(status=409)
            row = self.transfer("seeding")
            self.assertEqual((row["peers"], row["verified_bytes"], row["seed_read_bytes"]), (0, len(self.f.data), 0))
            self.assertEqual(row["file_count"], 3)
            self.assertIn("unknown", row["reason"])
            self.assertEqual((row["heading"], row["inspect"], row["upload_state"]),
                             ("Peer discovery", "sources", "no_peers"))
            self.assertNotIn("io", row)
            with connect(self.peer) as sock:
                wire = Wire(sock)
                wire.handshake(self.f.info_hash, LEECH_ID, True)
                self.assertEqual(wire.receive(), b"\x05" + self.f.bitfield)
                self.assertIn("currently wants", self.transfer()["reason"])
                wire.message(b"\x02")
                self.assertEqual(wire.receive(), b"\x01")
                row = self.transfer()
                self.assertEqual((row["peers"], row["interested"], row["unchoked"]), (1, 1, 1))
                self.assertEqual(row["peer_list"][0]["direction"], "inbound")
                self.assertIn("no upload requests", row["reason"])
                self.assertEqual((row["heading"], row["inspect"], row["upload_state"]),
                                 ("Waiting for requests", "peers", "waiting_request"))
                self.assertIsNone(row["io"].get("request_age_ms"))
                self.assertIsNone(row["io"].get("upload_age_ms"))
                self.assertIsNone(row["io"].get("read_age_ms"))
                self.assertNotIn("Last upload request", row["reason"])
                for begin in (0, 16384, 0):
                    wire.message(struct.pack("!BIII", 6, 0, begin, 16384))
                    self.assertEqual(wire.receive()[9:], self.f.data[begin:begin + 16384])
                row = self.transfer()
                self.assertEqual((row["cache_misses"], row["cache_hits"]), (1, 2))
                self.assertEqual(row["seed_read_bytes"], len(self.f.pieces[0]))
                self.assertEqual(row["uploaded"], 49152)
                self.assertEqual(row["peer_list"][0]["uploaded"], 49152)
                self.assertEqual(row["io"]["pending_bytes"], 0)
                self.assertEqual(row["peer_list"][0]["pending_bytes"], 0)
                for key in ("request_age_ms", "upload_age_ms", "read_age_ms"):
                    self.assertGreaterEqual(row["io"][key], 0)
                self.assertGreaterEqual(row["io"]["read_age_ms"], row["io"]["upload_age_ms"])
                # The connection and torrent have different sample start
                # times. Their first full second can fall on adjacent ticks.
                until(lambda: self.transfer()["up_rate"] > 0)
                until(lambda: self.transfer()["peer_list"][0]["up_rate"] > 0)
                wire.message(b"\x03")
                until(lambda: not self.transfer()["interested"])
                self.assertEqual(self.transfer()["upload_state"], "no_interest")
                until(lambda: (row := self.transfer())["up_rate"] == 0 and not row["interested"])
                row = self.transfer()
                self.assertIn("Last upload request", row["reason"])
                self.assertIn("currently wants", row["reason"])
                self.assertGreaterEqual(row["io"]["request_age_ms"], 1000)
                report = self.cli("status", "--viewer")
                self.assertIn(b"No interested peers: ", report)
                self.assertIn(b"Last upload request", report)
                self.assertIn(b"Snapshot ages: upload ", report)
                self.assertIn(b"verified read ", report)
                self.action("pause")
                self.assertEqual(sock.recv(1), b"")
            self.assertEqual(self.transfer("paused")["peers"], 0)
            self.assertNotIn("upload_state", self.transfer("paused"))
            self.action("remove")
            self.assertEqual(self.request()["transfers"], [])
            text = self.request("/metrics", role="viewer-token").decode()
            self.assertIn("typebt_uploaded_bytes_total 49152\n", text)
            self.assertIn("typebt_cache_hits_total 2\n", text)
            self.assertIn("# TYPE typebt_storage_read_duration_seconds histogram\n", text)
            self.assertIn("typebt_storage_read_duration_seconds_count 1\n", text)
            self.assertIn("typebt_storage_commit_duration_seconds_count 0\n", text)
            samples = [line.rsplit(" ", 1) for line in text.splitlines() if not line.startswith("#")]
            self.assertEqual(len(samples), len(dict(samples)), "duplicate metric series")
            values = [int(value) for name, value in samples if name.startswith("typebt_storage_read_duration_seconds_bucket{")]
            self.assertEqual(len(values), 7)
            self.assertEqual(values, sorted(values))
            self.assertEqual(values[-1], 1)
            self.assertGreater(float(dict(samples)["typebt_storage_read_duration_seconds_sum"]), 0)
            self.assertIn("typebt_pool_bytes 0\n", text)
            for private in [self.hash, self.f.name, "127.0.0.1", "do-not-log", str(self.data)]:
                self.assertNotIn(private, text)
            self.assertTrue(self.meta.exists())
            self.assertFalse(list(self.state.glob("*.torrent")))
            self.f.verify(b"".join((self.data / self.f.name / f[0]).read_bytes() for f in self.f.files))

    def test_cli_and_durable_non_destructive_commands(self):
        with self.server("--metrics", killed=True):
            self.assertIn(b"No transfers", self.cli("status"))
            self.cli("add", self.meta, self.data)
            self.transfer("seeding")
            self.assertIn(self.hash.encode(), self.cli("status"))
            self.assertTrue(json.loads(self.cli("status", "--json", "--viewer"))["read_only"])
            self.assertIn(b"typebt_transfers", self.cli("metrics", "--viewer"))
            self.cli("pause", self.hash)
            self.cli("pause", self.hash)
            self.assertEqual(self.transfer()["state"], "paused")
            self.meta.unlink()
        with self.server():
            self.assertEqual(self.transfer()["state"], "paused")
            self.cli("recheck", self.hash)
            self.assertEqual(self.transfer("paused")["verified_pieces"], len(self.f.pieces))
            self.cli("resume", self.hash)
            self.transfer("seeding")
            with connect(self.peer) as sock:
                Leecher(self.f).download(sock)
            bad = self.data / self.f.name / "B"
            bad.write_bytes(b"!" * bad.stat().st_size)
            self.cli("recheck", self.hash)
            self.assertIn("Piece 1", self.transfer("error")["reason"])
            self.f.write(self.data, "http://127.0.0.1:1/announce")
            self.cli("recheck", self.hash)
            self.transfer("seeding")
            self.cli("remove", self.hash)
            self.cli("resume", self.hash, status=1)
            self.assertTrue(bad.exists())
        with self.server():
            self.assertFalse(self.request()["transfers"])

    def test_restore_peer_after_transport_change(self):
        other = Fixture(True)
        path = other.write(self.data, "http://127.0.0.1:1/announce")
        other_id = other.info_hash.hex()
        peer = "[::1]:1"
        with self.server():
            self.add(connect=peer, pex=True)
            self.action("pause")
            self.add(metadata=str(path))
        with self.server("--utp"):
            self.transfer("seeding", other_id)
            self.assertIn("peer", self.transfer("error")["reason"])
            for action in ("resume", "recheck", "pause"):
                self.action(action, status=409)
            self.action("pause", other_id)
        with self.server():
            self.assertTrue(self.transfer("paused")["pex"])
            self.action("resume")
            self.transfer("seeding")
        with self.server("--utp"):
            self.transfer("error")
            self.action("remove")
            self.action("resume", other_id)
            self.transfer("seeding", other_id)
            self.assertEqual(len(self.request()["transfers"]), 1)
        # Now move a held entry into the free slot, then reuse the slot.
        with self.server():
            self.add(connect=peer)
        with self.server("--utp"):
            self.transfer("error")
            self.action("remove", other_id)
            self.action("resume", status=409)
            self.add(metadata=str(path))
            self.transfer("seeding", other_id)
            self.action("pause", other_id)
            self.action("remove")
            self.action("resume", other_id)
            self.transfer("seeding", other_id)

    def test_import_wrong_peer_family(self):
        with self.server("--utp"):
            error = self.add(connect="[::1]:1", status=400)["error"]
            self.assertIn("family", error)
            self.assertFalse(self.request()["transfers"])

    def test_restore_dht_after_listener_change(self):
        with socket.socket(type=socket.SOCK_DGRAM) as node, tracker() as (url, records):
            node.bind((HOST, 0))
            node.settimeout(4)
            endpoint = f"{HOST}:{node.getsockname()[1]}"
            self.f.write(self.data, url)
            with self.server():
                self.add(dht=endpoint, announce=True)
                self.assertIn(self.f.info_hash, node.recv(1500))
                until(lambda: records)
            records.clear()
            for bind in ("[::1]:0", endpoint):
                with self.subTest(bind=bind), self.server("--listen", bind):
                    row = self.transfer("error")
                    self.assertIn("DHT", row["reason"])
                    self.assertTrue(row["dht"])
                    self.assertEqual(row["dht_queries"], 0)
                    self.action("recheck", status=409)
                    self.action("resume", status=409)
                    self.assertFalse(select.select([node], [], [], 0.3)[0])
                    self.assertEqual(self.transfer()["state"], "error")
                self.assertFalse(records)
            with self.server():
                self.transfer("seeding")
                self.assertIn(self.f.info_hash, node.recv(1500))
                until(lambda: records)

    def test_restore_rejects_unsafe_sources_even_with_incompatible_peer(self):
        with self.server():
            self.add(connect="[::1]:1")
        manifest = self.state / "session.json"
        data = json.loads(manifest.read_bytes())
        for address in ("192.0.2.1:1", "[::1]:0", "[0:0:0:0:0:0:0:1]:1"):
            with self.subTest(address=address):
                data["transfers"][0]["dht"] = address
                manifest.write_text(json.dumps(data))
                result = subprocess.run([*self.args, "--utp"], capture_output=True, timeout=3)
                self.assertEqual(result.returncode, 1)
                self.assertFalse(result.stdout)

    def test_two_transfers_remove_keeps_second_peer_and_job(self):
        other = Fixture(True)
        path = other.write(self.data, "http://127.0.0.1:1/announce")
        with self.server("--metrics"):
            self.add()
            self.add(metadata=str(path))
            self.transfer("seeding", other.info_hash.hex())
            with connect(self.peer) as sock, connect(self.peer) as first:
                reader = Wire(first)
                reader.handshake(self.f.info_hash, LEECH_ID, True)
                self.assertEqual(reader.receive(), b"\x05" + self.f.bitfield)
                reader.message(b"\x02")
                self.assertEqual(reader.receive(), b"\x01")
                wire = Wire(sock)
                wire.handshake(other.info_hash, LEECH_ID, True)
                self.assertEqual(wire.receive(), b"\x05" + other.bitfield)
                rows = {r["id"]: r for r in self.request()["transfers"]}
                self.assertEqual(rows[self.hash]["upload_state"], "waiting_request")
                self.assertEqual(rows[other.info_hash.hex()]["upload_state"], "no_interest")
                metrics = self.request("/metrics")
                self.assertIn(b'typebt_upload_transfers{state="waiting_request"} 1\n', metrics)
                self.assertIn(b'typebt_upload_transfers{state="no_interest"} 1\n', metrics)
                labels = [line.split() for line in metrics.splitlines() if line.startswith(b"typebt_upload_transfers{")]
                self.assertEqual(len(labels), 14)
                self.assertEqual(len({name for name, value in labels}), 14)
                self.assertEqual(sum(int(value) for name, value in labels), 2)
                self.action("remove")
                self.assertEqual(first.recv(1), b"")
                metrics = self.request("/metrics")
                self.assertIn(b'typebt_upload_transfers{state="waiting_request"} 0\n', metrics)
                self.assertIn(b'typebt_upload_transfers{state="no_interest"} 1\n', metrics)
                wire.message(b"\x02")
                self.assertEqual(wire.receive(), b"\x01")
                wire.message(struct.pack("!BIII", 6, 2, 0, 4096))
                self.assertEqual(wire.receive()[9:], other.pieces[2][:4096])
                self.assertEqual(self.transfer("seeding", other.info_hash.hex())["uploaded"], 4096)
                self.add()
                fresh = self.transfer("seeding")
                self.assertEqual(fresh["upload_state"], "no_peers")
                self.assertNotIn("io", fresh)
                self.action("remove")
        with self.server():
            self.assertEqual(self.request()["transfers"][0]["id"], other.info_hash.hex())

    def test_download_publish_then_seed_and_restart(self):
        dest = self.data / "received"
        dest.mkdir()
        with self.server(), listen() as listener:
            self.add(mode="download", root=str(dest), connect=f"{HOST}:{listener.getsockname()[1]}")
            with listener.accept()[0] as sock:
                Seeder(self.f).serve(sock)
            row = self.transfer("seeding")
            self.assertEqual(row["downloaded"], len(self.f.data))
            self.assertEqual(row["verified_pieces"], len(self.f.pieces))
            self.assertFalse(list(dest.glob(".typebt-*")))
            self.f.verify(b"".join((dest / self.f.name / f[0]).read_bytes() for f in self.f.files))
        with self.server():
            self.transfer("seeding")
            with connect(self.peer) as sock:
                Leecher(self.f).download(sock)

    def test_peer_exchange_opt_in_persists_and_private_imports_fail_closed(self):
        from reference_pex import compact, decode
        from lab import PROTOCOL

        def negotiate(sock, digest):
            wire = Wire(sock, 6)
            wire.send(PROTOCOL + bytes(5) + b"\x10\0\0" + digest + LEECH_ID)
            return wire, wire.read(68)

        with self.server("--metrics"):
            self.add()
            self.assertFalse(self.transfer("seeding")["pex"])
            with connect(self.peer) as sock:
                wire, hello = negotiate(sock, self.f.info_hash)
                self.assertTrue(hello[25] & 16)  # metadata is independent of PEX
                self.assertEqual(wire.receive(), b"\x05" + self.f.bitfield)
                self.assertNotIn(b"ut_pex", decode(wire.receive()[2:])[b"m"])
            self.action("remove")
            self.cli("add", self.meta, self.data, "--pex")
            self.assertTrue(self.transfer("seeding")["pex"])
        with self.server("--metrics"), listen() as hidden, listen() as extra:
            self.assertTrue(self.transfer("seeding")["pex"])
            with connect(self.peer) as source:
                wire, _ = negotiate(source, self.f.info_hash)
                self.assertEqual(wire.receive(), b"\x05" + self.f.bitfield)
                hello = decode(wire.receive()[2:])
                self.assertEqual(hello[b"p"], self.peer)
                self.assertEqual(hello[b"m"][b"ut_pex"], 1)
                # Our listen port can legitimately come first. Limit a
                # same-address list to one dial after policy filtering.
                ports = [self.peer, hidden.getsockname()[1], extra.getsockname()[1]]
                wire.message(b"\x14\0" + bencode({b"m": {b"ut_pex": 44}}))
                wire.message(b"\x14\x01" + bencode({b"added": b"".join(map(compact, ports))}))
                wire.message(b"\x14\x01" + bencode({b"added": compact(ports[-1])}))
                with hidden.accept()[0] as peer:
                    link = Wire(peer, 6)
                    self.assertEqual(link.read(68)[28:48], self.f.info_hash)
                    link.send(PROTOCOL + bytes(8) + self.f.info_hash + b"-PX0001-123456789012")
                    self.assertEqual(link.receive(), b"\x05" + self.f.bitfield)
                    response = wire.receive()
                    self.assertEqual(response[:2], b"\x14\x2c")
                    self.assertEqual(decode(response[2:]), {b"added": compact(ports[1]), b"added.f": b"\x10"})
                    self.assertFalse(select.select([extra], [], [], 0.1)[0])
                    row = self.transfer()
                    self.assertEqual([row[k] for k in ("pex_received", "pex_sent", "pex_dials")], [1, 1, 1])
                    self.action("remove")
                    self.assertEqual(source.recv(1), b"")
                    self.assertEqual(peer.recv(1), b"")
            stats = self.request("/metrics")
            for key in ("received", "sent", "dials"):
                self.assertIn(f"typebt_pex_{key}_total 1\n".encode(), stats)
            with tracker() as (url, records):
                info = {**self.f.info, b"private": 1}
                self.hash = hashlib.sha1(bencode(info)).hexdigest()
                self.meta.write_bytes(bencode({b"announce": url.encode(), b"info": info}))
                self.add(pex=True, announce=True, status=400)
                self.assertFalse(records)
                self.add(announce=True)
                until(lambda: self.transfer("seeding")["tracker_success"] == 1)
                with connect(self.peer) as sock:
                    wire, hello = negotiate(sock, bytes.fromhex(self.hash))
                    self.assertFalse(hello[25] & 16)
                    self.assertEqual(wire.receive(), b"\x05" + self.f.bitfield)
                    wire.message(b"\x14\0" + bencode({b"m": {b"ut_pex": 44}}))
                    wire.message(b"\x14\x01" + bencode({b"added": compact(extra.getsockname()[1])}))
                    wire.message(b"\x02")
                    self.assertEqual(wire.receive(), b"\x01")
                    self.assertFalse(select.select([extra], [], [], 1.2)[0])
                self.action("remove")

    def test_peer_exchange_only_advertises_live_contacts_for_the_same_torrent(self):
        from reference_pex import compact, decode, handshake
        other = Fixture(single=True)
        other_meta = other.write(self.data, "http://127.0.0.1:1/announce")
        with self.server(), listen() as unrelated, listen() as local, listen() as recipient:
            self.add(pex=True)
            self.add(pex=True, metadata=str(other_meta))
            self.transfer("seeding")
            self.transfer("seeding", other.info_hash.hex())
            with connect(self.peer) as a, connect(self.peer) as b, connect(self.peer) as c:
                handshake(a, other, unrelated.getsockname()[1], outgoing=True)
                handshake(b, self.f, local.getsockname()[1], outgoing=True)
                w, _, _ = handshake(c, self.f, recipient.getsockname()[1], outgoing=True)
                msg = w.receive()
                self.assertEqual(msg[:2], bytes([20, 73]))
                self.assertEqual(decode(msg[2:])[b"added"], compact(local.getsockname()[1]))
                self.assertEqual(self.transfer(hash_=other.info_hash.hex())["pex_sent"], 0)

    def test_disabled_pex_clears_unsent_contacts_and_session_rejects_private_pex(self):
        from reference_pex import compact, handshake
        with self.server(), listen() as source, listen() as hidden:
            self.add(pex=True)
            self.transfer("seeding")
            with connect(self.peer) as sock:
                w, _, _ = handshake(sock, self.f, source.getsockname()[1], outgoing=True)
                w.message(b"\x14\0" + bencode({b"m": {b"ut_pex": 0}}))
                w.message(b"\x14\x01" + bencode({b"added": compact(hidden.getsockname()[1])}))
                w.message(b"\x02")
                self.assertEqual(w.receive(), b"\x01")
                self.assertFalse(select.select([hidden], [], [], 1.2)[0])
                self.assertEqual(self.transfer()["pex_received"], 0)
            self.action("remove")
            info = {**self.f.info, b"private": 1}
            self.meta.write_bytes(bencode({b"announce": b"http://127.0.0.1:1/announce", b"info": info}))
            self.add(announce=True)
        manifest = self.state / "session.json"
        data = json.loads(manifest.read_bytes())
        data["transfers"][0]["pex"] = True
        manifest.write_text(json.dumps(data))
        result = subprocess.run(self.args, capture_output=True, timeout=4)
        self.assertEqual(result.returncode, 1)
        self.assertFalse(result.stdout)

    def test_no_discovery_until_opted_in_and_verified(self):
        with tracker() as (url, records), self.server("--metrics"):
            self.f.write(self.data, url)
            self.add()
            self.transfer("seeding")
            self.assertFalse(records)
            self.action("remove")
            self.add(announce=True)
            until(lambda: len(records) == 1)
            self.assertEqual(records[0][b"event"], b"started")
            self.assertEqual(records[0][b"left"], b"0")
            self.assertEqual(self.transfer()["tracker_success"], 1)
            self.action("pause")
            until(lambda: len(records) == 2)
            self.assertEqual([r[b"event"] for r in records], [b"started", b"stopped"])
            until(lambda: b"typebt_tracker_success_total 2\n" in self.request("/metrics"))

    def test_scope_and_malformed_requests_fail_closed(self):
        elsewhere = self.root / "outside"
        other = self.f.write(elsewhere, "http://127.0.0.1:1/announce")
        link = self.data / "link"
        link.symlink_to(elsewhere, target_is_directory=True)
        (elsewhere / "nested").mkdir()
        with self.server():
            for changes in (dict(metadata=str(other)), dict(metadata=str(link / other.name)),
                            dict(root=str(self.state)), dict(root=str(link / "nested")),
                            dict(root=str(self.data) + "/../data"), dict(root="."),
                            dict(metadata=str(self.data / "missing")), dict(mode="bogus"),
                            dict(connect="192.0.2.1:6881"), dict(mode="download", root=str(link))):
                self.add(status=400, **changes)
            self.add(mode="download", status=409)
            self.request("/v1/transfers", "POST", {}, status=400)
            self.assertFalse(self.request()["transfers"])
            for header, code in [(b"Content-Length: 1\r\nContent-Length: 2", 400),
                                 (b"Host: invalid", 403), (b"Transfer-Encoding: chunked", 400),
                                 (b"Content-Length: 9999999", 413), (b"X-Test: " + b"a" * 17000, 431)]:
                with connect(self.port) as sock:
                    sock.sendall(f"POST /v1/transfers HTTP/1.1\r\nHost: {HOST}:{self.port}\r\n".encode() + header + b"\r\n\r\n")
                    self.assertTrue(sock.recv(128).startswith(f"HTTP/1.1 {code} ".encode()))
            self.assertFalse(self.request()["transfers"])

    def test_slow_control_clients_do_not_block_peers(self):
        with self.server(), ExitStack() as stack:
            self.add()
            self.transfer("seeding")
            for _ in range(10):
                sock = stack.enter_context(connect(self.port))
                sock.sendall(b"POST /v1/transfers HTTP/1.1\r\nHost: ")
            with connect(self.peer) as peer:
                Leecher(self.f).download(peer, timeout=2)
            self.assertEqual(self.transfer()["uploaded"], len(self.f.data))

    def test_corrupt_session_or_metadata_rejected_before_serving(self):
        with self.server():
            self.add()
        metadata, = self.state.glob("*.torrent")
        metadata.write_bytes(self.meta.read_bytes() + b"x")
        result = subprocess.run(self.args, capture_output=True, timeout=3)
        self.assertEqual(result.returncode, 1)
        self.assertFalse(result.stdout)
        data = self.state / "session.json"
        data.write_bytes(b'{"version":1,"transfers":[')
        result = subprocess.run(self.args, capture_output=True, timeout=3)
        self.assertEqual(result.returncode, 1)
        self.assertFalse(result.stdout)
        self.assertEqual(data.read_bytes(), b'{"version":1,"transfers":[')


if __name__ == "__main__":
    unittest.main()
