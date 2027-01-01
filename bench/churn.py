"""Exercise one local daemon under paced TCP and control churn in offline Dogrun."""
import argparse
import hashlib
import http.client
import json
import select
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import monotonic as clock, sleep

sys.path.insert(0, str(Path(__file__).resolve().parent))
import seed
from lab import BLOCK, HOST, LEECH_ID, Wire, bencode, check, connect

DEPTH = 8
BATCHES = 8
STRIDE = DEPTH * BATCHES


def emit(event, **fields):
    print(json.dumps(dict(event=event, **fields)), flush=True)


def fixture(root, name, size):
    data = hashlib.shake_256(b"typebt-churn-v1:" + name.encode()).digest(size)
    image = seed.Image(data, 4 * BLOCK, "sequential")
    folder = root / name
    folder.mkdir()
    (folder / "image.bin").write_bytes(data)
    meta = folder / "image.torrent"
    meta.write_bytes(bencode({b"info": image.info}))
    return image, dict(metadata=str(meta), root=str(folder), mode="seed", connect="")


class Control:
    def __init__(self, state, port):
        self.port = port
        self.viewer = (state / "viewer-token").read_text().strip()
        self.operator = (state / "token").read_text().strip()

    def request(self, route="/v1/snapshot", body=None):
        viewer = route == "/v1/snapshot"
        headers = {"Authorization": "Bearer " + (self.viewer if viewer else self.operator)}
        if body is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(body)
        client = http.client.HTTPConnection(HOST, self.port, timeout=4)
        try:
            client.request("GET" if viewer else "POST", route, body, headers)
            with client.getresponse() as response:
                check(response.status == 200, "control status")
                data = response.read(1 << 20)
                check(len(data) == int(response.getheader("Content-Length")), "control size")
                result = json.loads(data)
                check(result["read_only" if viewer else "ok"] is True, "control role or action")
                return result
        finally:
            client.close()

    def rows(self):
        return {r["id"]: r for r in self.request()["transfers"]}

    def add(self, spec, key):
        self.request("/v1/transfers", spec)
        deadline = clock() + 5
        while self.rows()[key]["state"] != "seeding":
            check(clock() < deadline, "seed readiness")
            sleep(0.02)

    def remove(self, key):
        self.request(f"/v1/transfers/{key}/remove")
        check(key not in self.rows(), "remove")


def upload(port, image, stop, end, counts, lock):
    start = 0
    while not stop.is_set() and clock() < end:
        requests = image.requests[start:] + image.requests[:start]
        with connect(port) as sock:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            wire = Wire(sock, timeout=5)
            wire.handshake(image.info_hash, LEECH_ID, True)
            check(wire.receive() == b"\x05" + image.bitmap, "bitfield")
            wire.message(b"\x02")
            check(wire.receive() == b"\x01", "unchoke")

            # The cancel can lose a race with TCP. Keep its unique key valid
            # exactly once for this connection, outside all required batches.
            optional, offset, frame = requests[STRIDE]
            cancel = frame[:4] + b"\x08" + frame[5:]
            delayed = (start // STRIDE) % 2 == 1
            if delayed:
                # Wait until the TCP reply has started, without draining it.
                wire.send(frame)
                check(select.select([sock], [], [], 4)[0], "late cancel deadline")
                wire.send(cancel)
            else:
                wire.send(frame + cancel)
            with lock:
                counts["connections"] += 1
                counts["cancels_sent"] += 1
                counts["late_cancels"] += int(delayed)
            for i in range(0, STRIDE, DEPTH):
                tick = clock()
                batch = requests[i:i + DEPTH]
                pending = {key: pos for key, pos, _ in batch}
                wire.send(b"".join(packet for _, _, packet in batch))
                late = 0
                while pending:
                    reply = wire.receive()
                    key = reply[1:9]
                    check(reply[:1] == b"\x07" and len(reply) == BLOCK + 9, "piece framing")
                    if key == optional:
                        pos, optional, late = offset, None, 1
                    else:
                        check(key in pending, "duplicate or unexpected block")
                        pos = pending.pop(key)
                    check(reply[9:] == image.data[pos:pos + BLOCK], "payload mismatch")
                check(not delayed or optional is None, "lost in-flight block")
                with lock:
                    counts["verified_bytes"] += (DEPTH + late) * BLOCK
                    counts["cancel_replies"] += late
                    if counts["disconnects"] and i == DEPTH:
                        counts["recoveries"] += 1
                if stop.wait(max(0, min(tick + 1 / BATCHES, end) - clock())) or clock() >= end:
                    return
            # Close without reading the tail. The next connection starts at
            # the cancelled block, then repeats the whole abandoned tail.
            wire.send(b"".join(packet for _, _, packet in requests[STRIDE + 1:STRIDE + 1 + DEPTH]))
        start = (start + STRIDE) % len(requests)
        with lock:
            counts["disconnects"] += 1


def observe(proc, api, key, phase, start, counts, lock):
    before = clock()
    row = api.rows()[key]
    latency = clock() - before
    check(row["state"] == "seeding", "main seed stopped")
    fields, _ = seed.snapshot(proc.pid)
    check(fields["pss_kib"] is not None and fields["threads"] > 0, "proc sampling")
    fields["fds"] = len(list(Path(f"/proc/{proc.pid}/fd").iterdir()))
    with lock:
        totals = counts.copy()
    pending = row["io"]["pending_bytes"] if "io" in row else 0
    if phase == "drained":
        check("io" in row and row["pending"] == 0 and row["connecting"] == 0, "peer queues")
        check(totals["verified_bytes"] <= row["uploaded"] <=
              totals["verified_bytes"] + DEPTH * BLOCK * totals["disconnects"], "upload counter")
        check(row["canceled"] + totals["cancel_replies"] == totals["cancels_sent"],
              "cancellation counter")
        check(row["seed_read_bytes"] <= 4 * seed.MIB and row["hash_failures"] == 0, "cache reads")
    emit(phase, elapsed_s=round(clock() - start, 3), viewer_ms=round(latency * 1000, 3),
         uploaded=row["uploaded"], peers=row["peers"], pending_bytes=pending,
         seed_read_bytes=row["seed_read_bytes"], cache_hits=row["cache_hits"],
         cache_misses=row["cache_misses"], canceled=row["canceled"], **fields, **totals)
    return row["peers"], pending


def exercise(proc, state, root, seconds, counts):
    control = proc.stdout.readline(128)
    listening = proc.stdout.readline(128)
    check(control.startswith(b"control http://127.0.0.1:") and
          listening.startswith(b"listening 127.0.0.1:"), "startup")
    api = Control(state, int(control.rsplit(b":", 1)[1]))
    port = int(listening.rsplit(b":", 1)[1])
    image, spec = fixture(root, "main", 4 * seed.MIB)
    side, other = fixture(root, "side", 4 * BLOCK)
    key, second = image.info_hash.hex(), side.info_hash.hex()
    api.add(spec, key)
    stop, lock = threading.Event(), threading.Lock()
    start = clock()
    observe(proc, api, key, "baseline", start, counts, lock)
    end = start + seconds
    active = False
    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(upload, port, image, stop, end, counts, lock)
        try:
            sample = start + 0.5
            change = start + 1
            while clock() < end:
                sleep(max(0, min(sample, change, end) - clock()))
                if worker.done():
                    worker.result()
                    break
                if clock() >= end:
                    break
                if clock() >= change:
                    if active:
                        api.remove(second)
                        counts["cycles"] += 1
                    else:
                        api.add(other, second)
                    active = not active
                    change = clock() + 2
                if clock() >= sample:
                    observe(proc, api, key, "sample", start, counts, lock)
                    sample = clock() + 1
        finally:
            stop.set()
        worker.result()
    if active:
        api.remove(second)
        counts["cycles"] += 1
    deadline = clock() + 4
    while api.rows()[key]["peers"]:
        check(clock() < deadline, "peer drain")
        sleep(0.05)
    check(observe(proc, api, key, "drained", start, counts, lock) == (0, 0), "queue drain")
    check(counts["cycles"] and counts["recoveries"] and
          0 < counts["late_cancels"] <= counts["cancel_replies"], "insufficient activity")


def timeout(*_):
    raise TimeoutError("deadline")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--seconds", type=int, default=15)
    args = parser.parse_args()
    if not 10 <= args.seconds <= 86400:
        parser.error("require 10..86400 seconds")
    check(Path.cwd() == Path("/workspace") and socket.if_nameindex() == [(1, "lo")],
          "requires offline Dogrun with private loopback")
    binary = args.binary.resolve(strict=True)
    emit("config", seconds=args.seconds, typebtd_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
         python=sys.version.split()[0], depth=DEPTH, block=BLOCK, batches_per_s=BATCHES)
    counts = dict(connections=0, disconnects=0, recoveries=0, verified_bytes=0, cancels_sent=0,
                  cancel_replies=0, late_cancels=0, cycles=0)
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        base = Path(tmp)
        state, root = base / "state", base / "data"
        root.mkdir()
        cmd = [binary, "--state", state, "--allow-root", root]
        with subprocess.Popen(cmd, cwd=base, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL) as proc:
            signal.alarm(args.seconds + 20)
            try:
                exercise(proc, state, root, args.seconds, counts)
            finally:
                signal.alarm(0)
                start = clock()
                premature = proc.poll() is not None
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                clean = not premature and proc.returncode == 0 and not (state / "endpoint").exists()
                emit("shutdown", clean=clean, exit_code=proc.returncode,
                     shutdown_ms=round((clock() - start) * 1000, 3))
            check(clean, "shutdown")
    emit("result", errors=0, **counts)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    signal.signal(signal.SIGALRM, timeout)
    try:
        main()
    except (Exception, KeyboardInterrupt) as exc:
        # Never echo HTTP bodies, routes, credentials, peer IDs or daemon logs.
        emit("result", errors=1, failure=type(exc).__name__,
             lines=[line for frame, line in traceback.walk_tb(exc.__traceback__)
                    if frame.f_code.co_filename == __file__])
        sys.exit(1)
