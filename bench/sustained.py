"""Sustain verified rate-limited TCP uploads on private Linux loopback."""
import argparse
import hashlib
import http.client
import os
import selectors
import signal
import socket
import subprocess
import sys
import tempfile
import traceback
from contextlib import ExitStack
from pathlib import Path
from time import monotonic as clock, perf_counter_ns as now, sleep

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fanout
import seed
from churn import Control, emit, fixture, timeout
from lab import BLOCK, HOST, check

POOL = 128 * seed.MIB
DEPTH = 8
WINDOW = 256


def metrics(api):
    client = http.client.HTTPConnection(HOST, api.port, timeout=4)
    try:
        client.request("GET", "/metrics", headers={"Authorization": "Bearer " + api.viewer})
        with client.getresponse() as response:
            data = response.read(1 << 20)
            check(response.status == 200 and len(data) == int(response.getheader("Content-Length")),
                  "metrics response")
            return {key: int(value) for key, value in
                    (line.split() for line in data.splitlines()
                     if line.startswith((b"typebt_pool_bytes ", b"typebt_uploaded_bytes_total ",
                                         b"typebt_requests_total ")))}
    finally:
        client.close()


def resources(pid):
    fields, _ = seed.snapshot(pid)
    check(fields["pss_kib"] and fields["threads"] and fields["cpu_ticks"] is not None,
          "proc sampling")
    # Finish the listing before counting: /proc/self/fd includes the
    # temporary descriptor held by the directory iterator.
    entries = list(Path(f"/proc/{pid}/fd").iterdir())
    fields["fds"] = sum(fd.is_symlink() for fd in entries)
    return fields


def observe(pid, api, key, phase, args, start, totals, latencies=()):
    before = clock()
    snapshot = api.request()
    latency = clock() - before
    counters = metrics(api)
    pool = counters[b"typebt_pool_bytes"]
    accepted = counters[b"typebt_uploaded_bytes_total"]
    requests = counters[b"typebt_requests_total"]
    row, = snapshot["transfers"]
    check(snapshot["limits"]["upload_kib_s"] == args.upload_kib_s, "limit changed")
    check(row["id"] == key and row["state"] == "seeding" and not row["hash_failures"], "seed")
    check(row["peers"] == (args.peers if phase in ("sample", "complete") else 0), "peer count")
    check(row["seed_read_bytes"] <= pool <= POOL, "cache bound")
    verified = sum(totals)
    elapsed = (now() - start) / 1e9 if start else 0
    pending = row.get("io", {}).get("pending_bytes", 0)
    emit(phase, elapsed_s=round(elapsed, 4), viewer_ms=round(latency * 1000, 3),
         verified_bytes=verified, reader_bytes=totals,
         replies=len(latencies), reply_p99_ms=fanout.p99(latencies) if latencies else None,
         reply_max_ms=max(latencies) / 1e6 if latencies else None,
         jain=fanout.jain(totals) if verified else None,
         mib_s=verified / seed.MIB / elapsed if elapsed else 0, pool_bytes=pool,
         pending_bytes=pending, accepted_bytes=accepted, accepted_requests=requests,
         harness=resources(os.getpid()),
         **resources(pid), **{k: row[k] for k in ("uploaded", "requests", "peers", "pending",
                                                  "cache_hits", "cache_misses", "seed_read_bytes")})
    check(verified <= row["uploaded"] <= accepted <= verified + args.peers * DEPTH * BLOCK,
          "in-flight accounting")
    if phase in ("complete", "drained"):
        check(row["uploaded"] == accepted == verified == requests * BLOCK and
              row["requests"] == requests, "exact totals")
        if max(totals) >= POOL:
            check(pool == POOL, "full fixture coverage")
        check(not (row["pending"] or pending or row["connecting"] or row["io"]["reads"]), "queues")
        check(row["cache_hits"] and row["cache_misses"] * row["piece_length"] ==
              row["seed_read_bytes"] == pool, "cache reuse")
    return row


def rotate(peer, first, end):
    # Bound fanout's coverage set and latency list to one contiguous window.
    peer.blocks = range(first, first + WINDOW)
    peer.reset()
    peer.request(DEPTH, until=end)


def traffic(stack, pid, port, api, key, image, args):
    deadline = clock() + 10
    peers = [fanout.Peer(stack, port, image, i, (), BLOCK, deadline) for i in range(args.peers)]
    selector = stack.enter_context(selectors.DefaultSelector())
    for peer in peers:
        selector.register(peer.sock, selectors.EVENT_READ, peer)
    totals = [0] * args.peers
    rate = args.upload_kib_s * 1024
    burst = min(4 * seed.MIB, max(BLOCK, rate // 20))
    start = now()
    end = start + args.seconds * 10**9
    sample = start + 10**9
    progress = [start] * args.peers
    blocks = len(image.requests)
    for peer in peers:
        peer.wire.deadline = clock() + args.seconds + 25
        rotate(peer, peer.index * (blocks // WINDOW) // args.peers * WINDOW, end)

    verified = active = 0
    latencies = []
    draining = None
    while draining is None or draining:
        stamp = now()
        if draining is None and stamp >= end:
            check(end - min(progress) < 10 * 10**9, "reader stalled at cutoff")
            draining = {p.index for p in peers if p.pending}
            for peer in peers:
                # Finish exactly the already issued prefix, without refills.
                peer.blocks = peer.blocks[:peer.sent]
            if not draining:
                break
        if stamp >= sample:
            oldest = min(progress) if draining is None else min(progress[i] for i in draining)
            check(stamp - oldest < 10 * 10**9, "reader stalled")
            if draining is None:
                observe(pid, api, key, "sample", args, start, totals, latencies)
                latencies.clear()
            sample = now() + 10**9
            continue
        wake = sample if draining is not None else min(sample, end)
        for event, _ in selector.select((wake - stamp) / 1e9):
            if draining is None and now() >= end:
                break
            peer = event.data
            check(peer.pending, "trailing data or disconnect")
            arrival = peer.receive(DEPTH, until=end)
            if arrival is None:
                continue
            check(arrival - progress[peer.index] < 10 * 10**9, "reader stalled before reply")
            latencies.append(peer.latencies[-1])
            verified += BLOCK
            if arrival < end:
                active += BLOCK
            totals[peer.index] += BLOCK
            progress[peer.index] = arrival
            check(verified <= burst + rate * (arrival - start) // 10**9, "rate exceeded")
            if peer.finished is not None:
                if draining is not None:
                    draining.remove(peer.index)
                elif arrival < end:
                    rotate(peer, peer.blocks.stop % blocks, end)

    elapsed = (now() - start) / 1e9
    check(not selector.select(0.02), "trailing data or disconnect")
    row = observe(pid, api, key, "complete", args, start, totals, latencies)
    uploaded = {p["address"]: p["uploaded"] for p in row["peer_list"]}
    for peer in peers:
        address = f"{HOST}:{peer.sock.getsockname()[1]}"
        check(uploaded[address] == totals[peer.index] > 0, "reader accounting")
    fraction = active / (rate * args.seconds)
    emit("rate", active_bytes=active, cap_fraction=fraction, drain_s=elapsed - args.seconds,
         verified_bytes=verified, jain=fanout.jain(totals))
    check(fraction >= 0.9, "low throughput")
    return start, totals


def exercise(proc, state, root, args, launched):
    control = proc.stdout.readline(128)
    listening = proc.stdout.readline(128)
    check(control.startswith(b"control http://127.0.0.1:") and
          listening.startswith(b"listening 127.0.0.1:"), "startup")
    api = Control(state, int(control.rsplit(b":", 1)[1]))
    port = int(listening.rsplit(b":", 1)[1])
    emit("startup", startup_ms=round((clock() - launched) * 1000, 3))
    api.request("/v1/limits", dict(api.request()["limits"], upload_kib_s=args.upload_kib_s))
    image, spec = fixture(root, "sustained", POOL)
    key = image.info_hash.hex()
    api.add(spec, key)
    observe(proc.pid, api, key, "baseline", args, None, [0] * args.peers)
    with ExitStack() as stack:
        start, totals = traffic(stack, proc.pid, port, api, key, image, args)
    deadline = clock() + 5
    while api.rows()[key]["peers"]:
        check(clock() < deadline, "peer drain")
        sleep(0.05)
    observe(proc.pid, api, key, "drained", args, start, totals)
    return totals


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--seconds", type=int, default=16 * 3600)
    parser.add_argument("--peers", type=int, default=8)
    parser.add_argument("--upload-kib-s", type=int, default=8192)
    args = parser.parse_args()
    if not (10 <= args.seconds <= 86400 and 1 <= args.peers <= 64
            and 1024 <= args.upload_kib_s <= 65536):
        parser.error("require 10..86400 seconds, 1..64 peers and 1024..65536 KiB/s")
    check(Path.cwd() == Path("/workspace") and socket.if_nameindex() == [(1, "lo")],
          "requires offline Dogrun with private loopback")
    binary = args.binary.resolve(strict=True)
    emit("config", seconds=args.seconds, peers=args.peers, upload_kib_s=args.upload_kib_s,
         depth=DEPTH, window=WINDOW, block=BLOCK, fixture_bytes=POOL,
         ticks_s=os.sysconf("SC_CLK_TCK"),
         typebtd_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
         python=sys.version.split()[0])
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        base = Path(tmp)
        state, root = base / "state", base / "data"
        root.mkdir()
        launched = clock()
        cmd = [binary, "--state", state, "--allow-root", root, "--metrics"]
        with subprocess.Popen(cmd, cwd=base, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL) as proc:
            signal.alarm(args.seconds + 45)
            try:
                totals = exercise(proc, state, root, args, launched)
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
    emit("result", errors=0, verified_bytes=sum(totals), reader_bytes=totals)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    signal.signal(signal.SIGALRM, timeout)
    try:
        main()
    except (Exception, KeyboardInterrupt) as exc:
        emit("result", errors=1, failure=type(exc).__name__,
             lines=[line for frame, line in traceback.walk_tb(exc.__traceback__)
                    if frame.f_code.co_filename == __file__])
        sys.exit(1)
