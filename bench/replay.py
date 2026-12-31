"""Separate verified cache fills from resident sends on private loopback.

dogrun --no-cache --packages python3 -- python3 -I -B bench/replay.py build/typebt
Add --rate 64 to pace reads in MiB/s. Use --repeat 2 to reverse case order.

Each TypeBT process serves a new receiver twice: first after startup, then
with the same pieces resident. Both peers request every byte once. The
framed Python control preloads its copy before timing. Use the raw JSON
rows to check achieved rate, CPU source and run-queue delays. syscr counts
read-like calls, minflt includes anonymous allocations, and rchar includes
non-payload reads. No hardware counters, cold I/O or isolated hash timings.
"""
import argparse
import hashlib
import json
import os
import signal
import socket
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import seed


def counters(pid):
    root = Path(os.sep, "proc", str(pid))
    try:
        stat = (root / "stat").read_text().rsplit(")", 1)[1].split()
        io = dict(line.split(":") for line in (root / "io").read_text().splitlines())
        return {"minflt": int(stat[7]), "syscr": int(io["syscr"])}
    except (OSError, KeyError):
        return {}


def receive(child, port, image, phase, rate):
    output = bytearray(len(image.data))
    with seed.connect(port) as sock:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        wire = seed.Wire(sock, timeout=15)
        identity = seed.LEECH_ID[:-1] + (b"2" if phase == "replay" else b"1")
        wire.handshake(image.info_hash, identity, True)
        seed.check(wire.receive() == b"\x05" + image.bitmap, "incomplete seed")
        wire.message(b"\x02")
        seed.check(wire.receive() == b"\x01", "expected unchoke")
        first = counters(child.pid)
        before = seed.snapshot(child.pid)
        start = time.perf_counter_ns()
        seed.pipeline(wire, image.requests, 32, output, rate, start)
        elapsed = time.perf_counter_ns() - start
        after = seed.snapshot(child.pid)
        last = counters(child.pid)
    seed.check(output == image.data, "incorrect payload")
    result = seed.metrics(before, after, len(output), elapsed)
    result.update({k: last[k] - first[k] for k in first.keys() & last.keys()})
    return dict(phase=phase, verified_bytes=len(output), elapsed_ns=elapsed,
                mib_s=len(output) / seed.MIB * 1e9 / elapsed, **result)


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--mib", type=int, choices=(8, 16, 32), default=16)
    parser.add_argument("--repeat", type=int, choices=(1, 2, 3), default=1)
    parser.add_argument("--rate", type=float)
    args = parser.parse_args()
    if args.rate is not None and not 8 <= args.rate <= 4096:
        parser.error("rate must be 8..4096 MiB/s")
    seed.check(Path.cwd() == Path(os.sep, "workspace") and socket.if_nameindex() == [(1, "lo")],
               "requires offline Dogrun")
    binary = args.binary.resolve(strict=True)
    data = hashlib.shake_256(seed.SEED).digest(args.mib * seed.MIB)
    print(json.dumps(dict(typebt_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
                          seed=seed.SEED.decode(), mib=args.mib, block=seed.BLOCK,
                          depth=32, target_mib_s=args.rate)), flush=True)
    # The control receives the same block framing. Only TypeBT reads pieces.
    cases = [("framed", 1024), ("typebt", 1024), ("typebt", 64), ("typebt", 16)]
    for run in range(args.repeat):
        for name, kib in (cases if run % 2 == 0 else reversed(cases)):
            image = seed.Image(data, kib * 1024, "sequential")
            phases = ["preloaded"] if name == "framed" else ["fill", "replay"]
            with tempfile.TemporaryDirectory() as tmp:
                with seed.seeder(name, binary, image, Path(tmp)) as (child, port):
                    for phase in phases:
                        row = receive(child, port, image, phase, args.rate)
                        if name == "typebt":
                            seed.check(child.poll() is None, "seed exited")
                        sample = dict(run=run + 1, client=name, piece_kib=kib, **row)
                        print(json.dumps(sample), flush=True)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    main()
