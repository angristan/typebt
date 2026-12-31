"""Offline BEP 52 proof cost by layer, request locality and reuse. See proofs.md."""
import argparse
import hashlib
import json
import math
import os
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "tests")]
from interop import listening_port
from lab import HOST, LEECH_ID, Wire, bencode, check, connect
from reference_clients import process
from seed import metrics, snapshot
from v2_proof import BLOCK, response, tree

MIB = 1 << 20
SEED = b"typebt-proof-v1"
PAIR = 2  # Smallest aligned request allowed by BEP 52.


def fixture(payload, width):
    rows = tree(payload)
    root = rows[-1][0]
    level = (width // BLOCK).bit_length() - 1
    layer = b"".join(rows[level])
    props = {b"length": len(payload), b"pieces root": root}
    info = {b"file tree": {b"sample.bin": {b"": props}}, b"name": b"sample.bin",
            b"meta version": 2, b"piece length": width}
    meta = bencode({b"info": info, b"piece layers": {root: layer}})
    identity = hashlib.sha256(bencode(info)).digest()
    return rows, level, meta, identity


def plans(rows, level, layer, order, count):
    base = level if layer == "piece" else 0
    slots = len(rows[base]) // PAIR
    # Bit reversal spreads early pairs across opposite halves of the tree.
    bits = (slots - 1).bit_length()
    pairs = range(count)
    if order == "scattered" and bits:
        pairs = [int(f"{i:0{bits}b}"[::-1], 2) for i in pairs]
    indices = [i * PAIR for i in pairs]
    proof = len(rows) - base - 2  # Include siblings up to the file root.

    def messages(positions):
        result = []
        for index in positions:
            answer = response(rows, base, index, PAIR, proof)
            result.append((index, b"\x15" + answer[1:49], answer))
        return result

    first = messages(indices)
    yield "first", first
    yield "replay", first
    if layer == "leaf":
        # Flip the top in-piece bit. No response is reused in this phase.
        other = [i ^ (1 << (level - 1)) for i in indices]
        if set(indices).isdisjoint(other):
            yield "other_leaves", messages(other)


def measure(pid, wire, requests, unit, width):
    latency = []
    before = snapshot(pid)
    start = time.perf_counter_ns()
    for index, request, expected in requests:
        sent = time.perf_counter_ns()
        wire.message(request)
        actual = wire.receive()
        latency.append(time.perf_counter_ns() - sent)
        check(actual == expected, f"invalid proof at index {index}")
    elapsed = time.perf_counter_ns() - start
    after = snapshot(pid)
    count = len(requests)
    covered = PAIR * unit * count
    replies = sum(len(expected) for _, _, expected in requests)
    touched = {i * unit // width for index, _, _ in requests for i in range(index, index + PAIR)}
    counters = metrics(before, after, covered, elapsed)
    cpu = counters["cpu_s"]
    reads = counters["rchar_per_byte"]
    ordered = sorted(latency)
    return dict(verified_proofs=count, elapsed_ns=elapsed, response_bytes=replies,
                indices=[i for i, _, _ in requests], distinct_pieces=len(touched),
                covered_bytes=covered, cpu_source=counters["cpu_source"],
                cpu_us_per_proof=None if cpu is None else cpu * 1e6 / count,
                rchar_per_covered_byte=reads,
                rchar_per_proof=None if reads is None else reads * covered / count,
                rchar_per_response_byte=None if reads is None else reads * covered / replies,
                before=counters["before"], after=counters["after"],
                latency_ns=latency, p50_us=statistics.median(latency) / 1000,
                p95_us=ordered[math.ceil(0.95 * count) - 1] / 1000, max_us=ordered[-1] / 1000)


def trial(binary, payload, meta, identity, width, unit, phases):
    pieces = len(payload) // width
    bitmap = ((1 << pieces) - 1) << (-pieces % 8)
    expected = b"\x05" + bitmap.to_bytes((pieces + 7) // 8, "big")
    with tempfile.TemporaryDirectory(dir=Path(os.sep, "tmp")) as tmp:
        root = Path(tmp)
        (root / "sample.bin").write_bytes(payload)
        torrent = root / "sample.torrent"
        torrent.write_bytes(meta)
        cmd = [binary, "seed", torrent, root, "--listen", HOST + ":0"]
        with process(cmd, root, stdout=subprocess.PIPE) as child:
            with connect(listening_port(child.stdout)) as sock:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                wire = Wire(sock, timeout=60)
                wire.handshake(identity[:20], LEECH_ID, True)
                check(wire.receive() == expected, "seed not fully verified")
                for phase, requests in phases:
                    yield phase, measure(child.pid, wire, requests, unit, width)
                check(child.poll() is None, "seed exited during trial")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--mib", type=int, choices=(4, 8, 16, 32, 64, 128, 256), default=16)
    parser.add_argument("--piece-kib", type=int, choices=(64, 256, 1024, 2048), default=1024)
    parser.add_argument("--requests", type=int, help="distinct pairs per pass (default up to 8)")
    parser.add_argument("--repeat", type=int, default=1, help="fresh sets of trials")
    args = parser.parse_args()
    width = args.piece_kib * 1024
    size = args.mib * MIB
    maximum = min(512, size // width // PAIR)
    if args.requests is None:
        args.requests = min(8, maximum)
    if not (1 <= args.requests <= maximum and 1 <= args.repeat <= 10):
        parser.error(f"choose 1..{maximum} requests for this geometry and 1..10 repetitions")
    check(sys.platform == "linux" and Path.cwd() == Path(os.sep, "workspace")
          and socket.if_nameindex() == [(1, "lo")], "requires offline Dogrun")
    binary = args.binary.resolve(strict=True)
    payload = hashlib.shake_256(SEED).digest(size)
    rows, level, meta, identity = fixture(payload, width)
    print(json.dumps(dict(seed=SEED.decode(), payload_bytes=size, piece_bytes=width,
                          leaf_bytes=BLOCK, potential_leaf_bytes=len(rows[0]) * 32,
                          info_hash=identity.hex(),
                          typebt_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
                          requests=args.requests, repeat=args.repeat, python=sys.version.split()[0],
                          ticks_per_second=os.sysconf("SC_CLK_TCK"))), flush=True)
    cases = [(layer, order) for layer in ("piece", "leaf") for order in ("contiguous", "scattered")]
    failures = 0
    for run in range(args.repeat):
        for layer, order in (cases if run % 2 == 0 else reversed(cases)):
            labels = dict(run=run + 1, layer=layer, order=order)
            phases = list(plans(rows, level, layer, order, args.requests))
            try:
                unit = width if layer == "piece" else BLOCK
                with closing(trial(binary, payload, meta, identity, width, unit, phases)) as results:
                    for phase, result in results:
                        print(json.dumps(dict(labels, phase=phase, **result)), flush=True)
            except (OSError, EOFError, ValueError, subprocess.SubprocessError) as error:
                print(json.dumps(dict(labels, error=type(error).__name__, detail=str(error))), flush=True)
                failures += 1
    return int(failures > 0)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
