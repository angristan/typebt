"""Measure sequential fill, replacement and replay on one warm IPv4 TCP seed.

Run in offline Dogrun. Each interval drains the entire pipeline before sampling
the sender. Timings include receiver-side block verification and optional pacing.
rchar includes non-payload reads; minor faults are not allocation counts.
"""
import argparse
import hashlib
import json
import os
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import seed

WINDOW = 128 * seed.MIB
DEPTH = 32
LABEL = b"typebt-turnover-v1"


class Verifier:
    """Slice-write target for seed.pipeline; retain only a digest per block."""

    def __init__(self):
        self.blocks = []

    def fixture(self, path, length, piece):
        hashes = bytearray()
        with path.open("wb") as stream:
            for index in range(length // seed.MIB):
                chunk = memoryview(hashlib.shake_256(LABEL + struct.pack("!I", index)).digest(seed.MIB))
                stream.write(chunk)
                for pos in range(0, seed.MIB, piece):
                    hashes.extend(hashlib.sha1(chunk[pos:pos + piece]).digest())
                for pos in range(0, seed.MIB, seed.BLOCK):
                    self.blocks.append(hashlib.sha256(chunk[pos:pos + seed.BLOCK]).digest())
        return {b"name": path.name.encode(), b"length": length,
                b"piece length": piece, b"pieces": bytes(hashes)}

    def __setitem__(self, key, data):
        expected = self.blocks[key.start // seed.BLOCK]
        seed.check(hashlib.sha256(data).digest() == expected, f"bad block at {key.start}")


def requests(start, piece):
    batch = []
    for offset in range(start, start + WINDOW, seed.BLOCK):
        key = struct.pack("!II", *divmod(offset, piece))
        frame = struct.pack("!IB", 13, 6) + key + struct.pack("!I", seed.BLOCK)
        batch.append((key, offset, frame))
    return batch


def sample(pid):
    fields, tasks = seed.snapshot(pid)
    root = Path("/proc") / str(pid)
    stat = (root / "stat").read_text().rsplit(")", 1)[1].split()
    fields["minflt"] = int(stat[7])
    io = dict(line.split(":") for line in (root / "io").read_text().splitlines())
    fields["syscr"] = int(io["syscr"])
    return fields, tasks


def measure(child, wire, verifier, args, index):
    replay = index == args.turnovers + 1
    phase = "replay" if replay else ("fill" if index == 0 else "replacement")
    offset = (index - int(replay)) * WINDOW
    batch = requests(offset, args.piece_kib * 1024)
    before = sample(child.pid)
    start = time.perf_counter_ns()
    # No requests for the next window until every response here has verified.
    seed.pipeline(wire, batch, DEPTH, verifier, args.rate, start)
    elapsed = time.perf_counter_ns() - start
    after = sample(child.pid)
    seed.check(child.poll() is None, "seed exited")
    result = seed.metrics(before, after, WINDOW, elapsed)
    for name in ("minflt", "syscr", "rchar"):
        result[name] = after[0][name] - before[0][name]
    speed = WINDOW / seed.MIB * 1e9 / elapsed
    if args.rate:
        result["on_target"] = abs(speed / args.rate - 1) <= 0.02
    print(json.dumps(dict(interval=index, phase=phase, offset=offset, verified_bytes=WINDOW,
                          elapsed_ns=elapsed, mib_s=speed, **result)), flush=True)


def run(args, base, length, piece):
    root = base / "source"
    root.mkdir()
    verifier = Verifier()
    info = verifier.fixture(root / "image.bin", length, piece)
    info_hash = hashlib.sha1(seed.bencode(info)).digest()
    bitmap = b"\xff" * (length // piece // 8)  # Whole windows always have a multiple of 8 pieces.
    with seed.tracker() as (url, records):
        meta = base / "image.torrent"
        meta.write_bytes(seed.bencode({b"announce": url.encode(), b"info": info}))
        cmd = [args.binary, "seed", meta, root, "--listen", seed.HOST + ":0"]
        with seed.process(cmd, base, stdout=subprocess.PIPE) as child:
            with seed.connect(seed.listening_port(child.stdout)) as sock:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                wire = seed.Wire(sock, timeout=30 + 30 * (args.turnovers + 2))
                wire.handshake(info_hash, seed.LEECH_ID, True)
                seed.check(wire.receive() == b"\x05" + bitmap, "expected full bitfield")
                wire.message(b"\x02")
                seed.check(wire.receive() == b"\x01", "expected unchoke")
                for index in range(args.turnovers + 2):
                    measure(child, wire, verifier, args, index)
            seed.check(not records, "unexpected direct-mode announce")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--turnovers", type=int, default=3, help="128 MiB replacements after fill")
    parser.add_argument("--piece-kib", type=int, choices=(16, 64, 256, 1024), default=1024)
    parser.add_argument("--rate", type=float, metavar="MIB/S", help="pace receiver reads")
    args = parser.parse_args()
    if not 1 <= args.turnovers <= 7:
        parser.error("require 1..7 turnovers")
    if args.rate is not None and not 8 <= args.rate <= 4096:
        parser.error("rate must be 8..4096 MiB/s")
    seed.check(Path.cwd() == Path("/workspace") and socket.if_nameindex() == [(1, "lo")],
               "requires offline Dogrun with private loopback")
    args.binary = args.binary.resolve(strict=True)
    length = WINDOW * (args.turnovers + 1)
    piece = args.piece_kib * 1024
    print(json.dumps(dict(typebt_sha256=hashlib.sha256(args.binary.read_bytes()).hexdigest(),
                          python=sys.version.split()[0], ticks_per_second=os.sysconf("SC_CLK_TCK"),
                          seed=LABEL.decode(), transport="IPv4 TCP", order="sequential",
                          payload_bytes=length, window_bytes=WINDOW, turnovers=args.turnovers,
                          piece_kib=args.piece_kib, block=seed.BLOCK, depth=DEPTH,
                          target_mib_s=args.rate)), flush=True)
    with tempfile.TemporaryDirectory() as tmp:
        run(args, Path(tmp), length, piece)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    main()
