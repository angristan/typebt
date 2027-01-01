"""Slot rotation between real TypeBT clients. Run in offline Dogrun."""

from contextlib import ExitStack
from pathlib import Path
import subprocess
import sys
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_daemon as control
import test_webseed
from lab import BLOCK, Wire, connect
from pool_peer import FastSource
from test_utp import offline


def stop(child):
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=4)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


class SlowSeed(control.DaemonHarness):
    def test_independent_rotations_cannot_trade_the_same_buffer_every_minute(self):
        # A and B have different upload schedulers. B can obtain a second
        # turn before A is unchoked. Then their roles reverse. Losing both
        # pieces every cycle makes it impossible to finish either one.
        size = 64 << 20
        with self.server("--metrics"), connect(self.peer) as a, connect(self.peer) as b:
            left, right = FastSource(a, 200), FastSource(b, 200)
            first = left.start(self, "left", size)
            left.hold_first_block()
            control.until(lambda: self.transfer(hash_=first)["peer_list"][0].get("waiting_for_unchoke"))
            second = right.start(self, "right", size)
            self.assertEqual(right.receive(), b"\x03")
            right.message(b"\x00")
            # A is still unavailable when B's renewed turn arrives.
            self.assertEqual(Wire(b, 72).receive(), b"\x02")
            right.message(b"\x01")
            right.hold_first_block()
            control.until(lambda: self.transfer(hash_=second)["peer_list"][0].get("waiting_for_unchoke"))
            left.message(b"\x01")
            self.assertEqual(left.receive(), b"\x03")
            left.message(b"\x00")
            # B will be able to resume in 72s. A must not immediately take
            # the buffer back at 66s. Wire.receive skips TCP keepalives.
            attempt = Wire(a, 72)
            try:
                self.assertEqual(attempt.receive(), b"\x02")
            except TimeoutError:
                pass
            else:
                attempt.message(b"\x01")
                self.assertEqual(attempt.receive(), b"\x03", "the second partial was also evicted")
                left.message(b"\x00")
            right.message(b"\x01")
            right.finish(size, start=BLOCK)
            self.transfer("seeding", second)
            self.assertEqual(left.receive(), b"\x02")
            left.message(b"\x01")
            left.finish(size)
            self.transfer("seeding", first)
            self.assertEqual(self.transfer(hash_=first)["downloaded"], size + BLOCK)
            self.assertEqual(self.transfer(hash_=second)["downloaded"], size)
            test_webseed.WebSeed.metrics(self, download_reserved_bytes=0, download_preemptions_total=1,
                                         download_preempted_bytes_total=BLOCK)

    def readers(self, utp, blocks=2):
        # A 16 KiB block takes 16 seconds at this rate. Three simultaneous
        # queues can exceed the downloader's 30-second progress deadline.
        self.content = self.f.data[:blocks * BLOCK]
        test_webseed.WebSeed.metadata(self, [], size=8 * BLOCK, name="slow.bin")
        (self.data / "slow.bin").write_bytes(self.content)
        with self.server("--metrics", *(["--utp"] if utp else [])), ExitStack() as stack:
            body = {**self.request("/v1/limits"), "upload_kib_s": 1}
            self.request("/v1/limits", "POST", body)
            self.add()
            self.transfer("seeding")
            start = time.monotonic()
            children = []
            for i in range(3):
                dest = self.root / str(i)
                dest.mkdir()
                cmd = [control.CLI, "download", self.meta, dest, "--connect", f"127.0.0.1:{self.peer}"]
                if utp:
                    cmd.append("--utp")
                child = stack.enter_context(subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                                             stderr=subprocess.PIPE))
                stack.callback(stop, child)
                children.append((child, dest))
            control.until(lambda: self.transfer()["peers"] == 3)
            last = None

            def done():
                nonlocal last
                finished = sum(child.poll() is not None for child, _ in children)
                row = self.transfer()
                sample = tuple(row[k] for k in ("peers", "unchoked", "pending", "requests", "uploaded"))
                if sample != last:
                    print(f"{time.monotonic() - start:.2f}s: peers slots pending requests bytes = {sample}", flush=True)
                    last = sample
                self.assertLessEqual(row["unchoked"], 1)
                self.assertGreaterEqual(row["uploaded"], finished * len(self.content))
                self.assertLessEqual(row["uploaded"], len(children) * len(self.content))
                return finished == len(children)

            minimum = (blocks * len(children) - 1) * 16
            deadline = start + minimum + 40
            while not done():
                left = deadline - time.monotonic()
                self.assertGreater(left, 0, "slow transfers did not finish")
                try:
                    next(child for child, _ in children if child.poll() is None).wait(timeout=min(1, left))
                except (StopIteration, subprocess.TimeoutExpired):
                    pass
            self.assertGreaterEqual(time.monotonic() - start, minimum - 0.1)
            for child, dest in children:
                self.assertEqual(child.returncode, 0)
                self.assertEqual((dest / "slow.bin").read_bytes(), self.content)
                size = len(self.content)
                self.assertIn(f"downloaded {size} bytes; verified {size} bytes".encode(), child.stdout.read())
            self.assertEqual(self.transfer()["uploaded"], 3 * len(self.content))

    def test_tcp(self):
        self.readers(False)

    def test_utp(self):
        self.readers(True)

    def test_tcp_rotate(self):
        self.readers(False, 5)

    def test_utp_rotate(self):
        self.readers(True, 5)

    def test_pool_contention(self):
        self.contention(2, 5)

    def test_pool_contention_many(self):
        # After the first rotation, four idle 18 s opportunities can
        # outlast the 66 s grace period for the original assembly.
        self.contention(5, 14)

    def test_pool_with_two_other_busy_readers(self):
        # Two independent readers can occupy the seed for 96 seconds.
        # A choked deferred peer cannot use the assembly even after 66 s.
        self.contention(2, 5, busy=2)

    def test_pool_with_staggered_busy_readers(self):
        # A, C, D, B, E, F: the two jobs sharing the buffer are never
        # adjacent. B's first usable turn is over 66 seconds after A.
        self.contention(2, 5, busy=4, stagger=True)

    def contention(self, count, blocks, busy=0, stagger=False):
        # Every piece needs the entire download pool. Keep the cap until
        # the first job crosses the expected rotation(s), then verify all
        # files and account for every byte after removing the cap.
        client = control.DaemonHarness()
        client.setUp()
        self.addCleanup(client.doCleanups)
        size = 64 * 1024 * 1024
        names = [f"{i}.bin" for i in range(count)]
        keys = []
        with self.server("--metrics"), client.server("--metrics"), ExitStack() as stack:
            self.request("/v1/limits", "POST", {**self.request("/v1/limits"), "upload_kib_s": 1})
            extra = []
            if busy:
                busy_data = self.f.data[:10 * BLOCK]
                test_webseed.WebSeed.metadata(self, [], content=busy_data, size=16 * BLOCK, name="busy.bin")
                (self.data / "busy.bin").write_bytes(busy_data)
                self.add()
                self.transfer("seeding")
                busy_key = self.hash
                busy_meta = self.data / "busy.torrent"
                busy_meta.write_bytes(self.meta.read_bytes())

            def other_readers(n):
                for _ in range(n):
                    dest = self.root / str(len(extra))
                    dest.mkdir()
                    cmd = [control.CLI, "download", busy_meta, dest, "--connect", f"127.0.0.1:{self.peer}"]
                    child = stack.enter_context(subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                                                 stderr=subprocess.PIPE))
                    stack.callback(stop, child)
                    extra.append((child, dest))
                control.until(lambda: self.transfer(hash_=busy_key)["interested"] == len(extra))

            for name in names:
                self.content = name[:1].encode() * size
                test_webseed.WebSeed.metadata(self, [], size=size, name=name)
                keys.append(self.hash)
                (self.data / name).write_bytes(self.content)
                self.add()
                self.transfer("seeding")
                client.meta.write_bytes(self.meta.read_bytes())
                client.add(mode="download", connect=f"127.0.0.1:{self.peer}")
                client.transfer("downloading", self.hash)
                if len(keys) == 1:
                    control.until(lambda: client.transfer(hash_=keys[0])["downloaded"] == BLOCK)
                    if stagger:
                        other_readers(busy // 2)
            control.until(lambda: sum(t["interested"] for t in self.request()["transfers"]) == count + len(extra))
            if busy:
                other_readers(busy - len(extra))
            start = time.monotonic()
            last = None

            def rotated():
                nonlocal last
                rows = {r["id"]: r for r in self.request()["transfers"]}
                sample = [(rows[k]["interested"], rows[k]["unchoked"], rows[k]["requests"],
                           rows[k]["uploaded"]) for k in keys]
                if sample != last:
                    print(f"{time.monotonic() - start:.2f}s: interest, slots, requests, bytes = {sample}", flush=True)
                    last = sample
                self.assertLessEqual(sum(s[1] for s in sample), 1)
                self.assertFalse(any(s[2] for s in sample[1:]), "a rotating slot evicted the prior assembly")
                if busy and 120 <= time.monotonic() - start <= 135:
                    self.assertIn(b"typebt_download_reserved_bytes 67108864\n", client.request("/metrics"))
                return sample[0][3] >= blocks * BLOCK

            control.until(rotated, timeout=blocks * 16 + 48 * busy + 40)
            if busy:
                self.assertGreaterEqual(self.transfer(hash_=busy_key)["uploaded"], 2 * busy * BLOCK)
                self.assertEqual(last[1][0], 1, "interest never resumed")
            else:
                self.assertTrue(all(not s[0] for s in last[1:]), "unusable slots still have interest")
                self.assertIn(f"typebt_download_buffer_waiters {count - 1}\n".encode(), client.request("/metrics"))
                for key in keys[1:]:
                    row = client.transfer(hash_=key)
                    self.assertEqual(row["heading"], "Waiting for a download buffer")
                    self.assertIs(row["peer_list"][0].get("waiting_for_buffer"), True)
            self.assertIn(b"typebt_download_reserved_bytes 67108864\n", client.request("/metrics"))
            self.request("/v1/limits", "POST", {**self.request("/v1/limits"), "upload_kib_s": 0})
            for key, name in zip(keys, names):
                row = control.until(lambda: (r := client.transfer(hash_=key))["state"] == "seeding" and r, timeout=20)
                self.assertEqual((row["downloaded"], row["verified_bytes"]), (size, size))
                self.assertEqual(self.transfer(hash_=key)["uploaded"], size)
                self.assertEqual((client.data / name).read_bytes(), (self.data / name).read_bytes())
            self.assertIn(b"typebt_download_reserved_bytes 0\n", client.request("/metrics"))
            self.assertIn(b"typebt_download_buffer_waiters 0\n", client.request("/metrics"))
            for child, dest in extra:
                self.assertEqual(child.wait(timeout=10), 0)
                self.assertEqual((dest / "busy.bin").read_bytes(), busy_data)


if __name__ == "__main__":
    offline()
    unittest.main()
