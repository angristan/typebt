"""Measure verified TypeBT uploads to concurrent TCP peers in offline Dogrun."""
import argparse
import hashlib
import json
import selectors
import signal
import socket
import struct
import sys
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path
from time import perf_counter_ns as now

sys.path.insert(0, str(Path(__file__).resolve().parent))
import seed
from lab import BLOCK, Wire, check, connect

LIMIT = 30


def p99(samples):
    return sorted(samples)[-1 - len(samples) // 100] / 1e6


def jain(values):
    return sum(values)**2 / (len(values) * sum(v * v for v in values))


class Peer:
    def __init__(self, stack, port, image, index, blocks, length, deadline):
        self.index = index
        self.blocks = blocks
        self.length = length
        self.image = image
        self.sock = stack.enter_context(connect(port))
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.wire = Wire(self.sock, deadline - time.monotonic())
        self.wire.handshake(image.info_hash, b"-PY0001-" + f"{index:012}".encode(), True)
        check(self.wire.receive() == b"\x05" + image.bitmap, "expected full bitfield")
        self.wire.message(b"\x02")
        check(self.wire.receive() == b"\x01", "expected unchoke")

    def reset(self):
        self.sent = 0
        self.pending = {}
        self.seen = set()
        self.latencies = []
        self.buffer = bytearray()
        self.first = None
        self.finished = None

    def request(self, depth, *, until=None):
        count = depth - len(self.pending)
        batch = self.blocks[self.sent:self.sent + count]
        frames = bytearray()
        for block in batch:
            piece, begin = divmod(block * BLOCK, self.image.size)
            frames.extend(struct.pack("!IBIII", 13, 6, piece, begin, self.length))
        stamp = now()
        if until is not None and stamp >= until:
            return
        self.wire.send(frames)
        self.pending.update(dict.fromkeys(batch, stamp))
        self.sent += len(batch)

    def receive(self, depth, *, until=None):
        # At most one frame per readiness event. A fragmented TCP frame
        # must not stall receivers on other sockets.
        size = 13 + self.length
        chunk = self.sock.recv(size - len(self.buffer))
        check(chunk, f"peer {self.index} disconnected")
        self.buffer.extend(chunk)
        if len(self.buffer) >= 4:
            check(struct.unpack_from("!I", self.buffer)[0] == size - 4,
                  f"peer {self.index}: wrong frame length")
        if len(self.buffer) < size:
            return
        arrival = now()
        _, kind, piece, begin = struct.unpack_from("!IBII", self.buffer)
        check(kind == 7 and begin < self.image.size and begin % BLOCK == 0,
              f"peer {self.index}: invalid piece header")
        offset = piece * self.image.size + begin
        block = offset // BLOCK
        sent = self.pending.pop(block, None)
        check(sent is not None and block not in self.seen,
              f"peer {self.index}: duplicate or unsolicited block {block}")
        check(self.buffer[13:] == self.image.data[offset:offset + self.length],
              f"peer {self.index}: corrupt block {block}")
        self.buffer.clear()
        self.seen.add(block)
        if self.first is None:
            self.first = arrival
        self.latencies.append(arrival - sent)
        if self.sent < len(self.blocks) and len(self.pending) <= depth // 2:
            self.request(depth, until=until)
        elif not self.pending:
            self.finished = now()
        return arrival


def measure(peers, child, phase, depth, deadline, hold_ms, upload_kib_s):
    rate = upload_kib_s * 1024
    burst = min(4 * seed.MIB, max(BLOCK, rate // 20))
    minimum = None
    received = 0
    frames = sum(len(p.blocks) for p in peers)
    quarter = frames // 4
    middle = [0] * len(peers)
    early = 0
    with selectors.DefaultSelector() as selector:
        for peer in peers:
            peer.reset()
            selector.register(peer.sock, selectors.EVENT_READ, peer)
        before = seed.snapshot(child.pid)
        cpu = time.process_time_ns()
        start = now()
        for peer in peers:
            peer.request(depth)
        issued = now()
        held = peers[-1] if hold_ms else None
        if held:
            selector.unregister(held.sock)
        remaining = len(peers)
        while remaining:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"{phase}: {remaining} peers unfinished")
            if held:
                delay = (issued + hold_ms * 1_000_000 - now()) / 1e9
                if delay <= 0:
                    selector.register(held.sock, selectors.EVENT_READ, held)
                    held = None
                else:
                    left = min(left, delay)
            for key, _ in selector.select(left):
                peer = key.data
                check(peer.finished is None, f"peer {peer.index}: unexpected trailing data or EOF")
                arrival = peer.receive(depth)
                if rate and arrival is not None:
                    # Measure shares in a common window, independently
                    # of the completion-rate skew from initial credit.
                    ordinal = received // peer.length
                    if quarter <= ordinal < frames - quarter:
                        middle[peer.index] += 1
                    if peer.finished is not None and ordinal < frames // 2:
                        early += 1
                    received += peer.length
                    # Credit can already be full after setup. Socket delays
                    # cannot make a frame arrive before its admission.
                    spare = burst + rate * (arrival - start) // 1_000_000_000 - received
                    check(spare >= 0, f"{phase}: aggregate cap exceeded by {-spare} bytes")
                    minimum = spare if minimum is None else min(minimum, spare)
                if peer.finished is not None:
                    remaining -= 1
        elapsed = now() - start
        receiver_cpu = (time.process_time_ns() - cpu) / 1e9
        after = seed.snapshot(child.pid)
        check(not selector.select(0.02), "trailing data or disconnect")
        check(child.poll() is None, "seed exited")

    details = []
    for peer in peers:
        check(peer.seen == set(peer.blocks) and len(peer.latencies) == len(peer.blocks)
              and not peer.pending and not peer.buffer, f"peer {peer.index}: incomplete coverage")
        size = len(peer.seen) * peer.length
        duration = peer.finished - start
        details.append(dict(peer=peer.index, verified_bytes=size, elapsed_ns=duration,
                            first_reply_ns=peer.first - start,
                            mib_s=size / seed.MIB * 1e9 / duration, p99_ms=p99(peer.latencies)))
    rates = [row["mib_s"] for row in details]
    total = sum(row["verified_bytes"] for row in details)
    latencies = [ns for peer in peers for ns in peer.latencies]
    counters = seed.metrics(before, after, total, elapsed)
    if rate:
        check(received == total and minimum is not None, "missing paced frames")
        check(sum(middle) == frames - 2 * quarter, "missing middle frames")
        counters.update(burst_bytes=burst, min_prefix_spare_bytes=minimum,
                        middle_jain=jain(middle), early_finishers=early,
                        cap_fraction=total * 1e9 / (rate * elapsed))
    reads = None
    if before[0]["rchar"] is not None and after[0]["rchar"] is not None:
        reads = after[0]["rchar"] - before[0]["rchar"]
    expected = len(peers[0].image.data) if phase == "fill" else 0
    latest_first = max(row["first_reply_ns"] for row in details)
    return dict(phase=phase, peers=len(peers), requests=len(latencies), verified_bytes=total,
                elapsed_ns=elapsed, initial_issue_ns=issued - start, receiver_cpu_s=receiver_cpu,
                latest_first_reply_ns=latest_first,
                mib_s=total / seed.MIB * 1e9 / elapsed, p99_ms=p99(latencies),
                jain=jain(rates),
                min_mib_s=min(rates), max_mib_s=max(rates), per_peer=details,
                expected_piece_read_bytes=expected, rchar=reads, **counters)


def assignments(blocks, count, disjoint, ranges):
    if ranges:
        split = [i * len(blocks) // count for i in range(count + 1)]
        return [blocks[a:b] for a, b in zip(split, split[1:])]
    if disjoint:
        return [blocks[i::count] for i in range(count)]
    return [blocks] * count


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--peers", nargs="+", type=int, default=[1, 16, 64])
    parser.add_argument("--mib", type=int, choices=(1, 2, 4, 8, 16, 32, 64), default=4)
    parser.add_argument("--piece-kib", type=int, choices=(16, 64, 1024, 2048), default=64)
    parser.add_argument("--depth", type=int, default=16)
    parser.add_argument("--upload-kib-s", type=int, default=0,
                        help="session upload limit applied by TypeBT across all sockets")
    layout = parser.add_mutually_exclusive_group()
    layout.add_argument("--disjoint", action="store_true", help="stripe blocks across peers")
    layout.add_argument("--ranges", action="store_true", help="assign contiguous ranges to peers")
    parser.add_argument("--hold-ms", type=int, default=0, help="delay draining last peer")
    parser.add_argument("--tiny", action="store_true", help="one byte per block")
    args = parser.parse_args()
    if not (1 <= args.depth <= 32 and len(args.peers) <= 3
            and all(1 <= n <= 64 for n in args.peers)):
        parser.error("require depth 1..32 and up to three peer counts in 1..64")
    if not 0 <= args.hold_ms <= 2000:
        parser.error("require hold 0..2000 ms")
    if args.mib == 64 and not (args.disjoint or args.ranges):
        parser.error("64 MiB requires --disjoint or --ranges")
    if not 0 <= args.upload_kib_s <= 4194304:
        parser.error("require --upload-kib-s in 0..4194304")
    copies = 1 if args.disjoint or args.ranges else max(args.peers)
    size = args.mib * seed.MIB * copies // (BLOCK if args.tiny else 1)
    if args.upload_kib_s and size > args.upload_kib_s * 1024 * 10:
        parser.error("choose a fixture and cap allowing at most ten seconds per pass")
    check(Path.cwd() == Path("/workspace") and socket.if_nameindex() == [(1, "lo")],
          "requires offline Dogrun with private loopback")
    binary = args.binary.resolve(strict=True)
    data = hashlib.shake_256(seed.SEED).digest(args.mib * seed.MIB)
    image = seed.Image(data, args.piece_kib * 1024, "sequential")
    blocks = range(len(data) // BLOCK)
    length = 1 if args.tiny else BLOCK
    print(json.dumps(dict(typebt_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
                          python=sys.version.split()[0], seed=seed.SEED.decode(),
                          fixture_bytes=len(data), piece_bytes=image.size, stride=BLOCK,
                          request_bytes=length, depth=args.depth, disjoint=args.disjoint,
                          ranges=args.ranges, peer_counts=args.peers, hold_ms=args.hold_ms,
                          upload_kib_s=args.upload_kib_s)), flush=True)
    for count in args.peers:
        groups = assignments(blocks, count, args.disjoint, args.ranges)
        if args.disjoint or args.ranges:
            check(sorted(i for group in groups for i in group) == list(blocks), "block coverage")
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            child, port = stack.enter_context(seed.seeder("typebt", binary, image, Path(tmp),
                                                         upload_kib_s=args.upload_kib_s))
            deadline = time.monotonic() + LIMIT
            peers = [Peer(stack, port, image, i, group, length, deadline)
                     for i, group in enumerate(groups)]
            for phase in ("fill", "replay"):
                row = measure(peers, child, phase, args.depth, deadline, args.hold_ms, args.upload_kib_s)
                print(json.dumps(row), flush=True)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    main()
