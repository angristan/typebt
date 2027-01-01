"""Compare native and optional Python TCP drains in offline Dogrun. See receiver.md."""
import argparse
import hashlib
import json
import os
import re
import select
import shutil
import signal
import socket
import statistics
import struct
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import seed
from fill import barrier
from turnover import sample

BLOCK = seed.BLOCK
PIPE = subprocess.PIPE


def build(base):
    shutil.copy("bench/receiver.blood", base)
    shutil.copy("package.lock", base)
    (base / "package.blood").write_text('Package { name: "receiver", ffi: Ffi {} }\n')
    binary = base / "probe"
    for args in (["check"], ["lint"], ["build", "--release", "receiver.main", "-o", binary]):
        subprocess.run(["blood", "--frozen", *args], cwd=base, check=True,
                       stdout=sys.stderr, timeout=120)
    return binary


def python_receiver(fd, path, piece, depth):
    image = seed.Image(Path(path).read_bytes(), int(piece), "sequential")
    output = bytearray(len(image.data))
    with socket.socket(fileno=int(fd)) as sock:
        print("ready", flush=True)
        seed.check(sys.stdin.buffer.read(1), "missing start")
        wire = seed.Wire(sock, seed.LIMIT)
        start = time.perf_counter_ns()
        seed.pipeline(wire, image.requests, int(depth), output, None, start)
        elapsed = time.perf_counter_ns() - start
        print("done", flush=True)
        seed.check(sys.stdin.buffer.read(1), "missing finish")
        seed.check(output == image.data, "payload mismatch")
        print(elapsed)


@contextmanager
def worker(probe, sock, path, piece, depth, python=False, capture=False, framed=False):
    sock.setblocking(True)
    fd = sock.fileno()
    cmd = [sys.executable, "-I", "-B", __file__, "--worker"] if python else [probe]
    cmd.extend([str(fd), path, str(piece), str(depth)])
    if framed:
        cmd.append("framed")
    with subprocess.Popen(cmd, pass_fds=(fd,),
                          stdin=PIPE, stdout=PIPE, stderr=PIPE if capture else None) as child:
        try:
            barrier(child, b"ready\n")
            yield child
        finally:
            if child.poll() is None:
                child.kill()


def release(child):
    child.stdin.write(b"1")
    child.stdin.flush()


def finish(child):
    release(child)
    seed.check(child.wait(timeout=10) == 0, "worker failed")
    return child.stdout.read()


def counters(before, after, size, elapsed):
    result = seed.metrics(before, after, size, elapsed)
    for field in ("minflt", "syscr", "rchar"):
        result[field] = after[0][field] - before[0][field]
    for field in ("runqueue_s", "off_cpu_s"):
        result[field] = result.pop("sender_" + field)
    return result


def measure(sender, receiver, size, memory=False):
    first = sample(sender.pid)
    before = sample(receiver.pid)
    release(receiver)
    barrier(receiver, b"done\n", seed.LIMIT)
    if memory:
        barrier(sender, b"done\n", 5)
    after = sample(receiver.pid)
    last = sample(sender.pid)
    seed.check(sender.poll() is None, "sender exited")
    elapsed = int(finish(receiver))
    seed.check(elapsed > 0, "invalid elapsed time")
    if memory:
        finish(sender)
    return dict(verified_bytes=size, elapsed_ns=elapsed, mib_s=size / seed.MIB * 1e9 / elapsed,
                sender=counters(first, last, size, elapsed),
                receiver=counters(before, after, size, elapsed))


def memory(probe, path, size, piece, depth):
    with seed.listen() as server, seed.connect(server.getsockname()[1]) as sock:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        with server.accept()[0] as peer:
            peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with worker(probe, peer, path, piece or "send", depth, framed=bool(piece)) as sender:
                with worker(probe, sock, path, piece, depth) as receiver:
                    return measure(sender, receiver, size, memory=True)


def receive(sender, port, image, phase, probe, path, depth, python, *, cpus=None):
    with seed.connect(port) as sock:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        wire = seed.Wire(sock, seed.LIMIT)
        identity = seed.LEECH_ID[:-1] + (b"1" if phase == "fill" else b"2")
        wire.handshake(image.info_hash, identity, True)
        seed.check(wire.receive() == b"\x05" + image.bitmap, "incomplete seed")
        wire.message(b"\x02")
        seed.check(wire.receive() == b"\x01", "expected unchoke")
        with worker(probe, sock, path, image.size, depth, python) as receiver:
            if cpus:
                for child, cpu in zip((sender, receiver), cpus, strict=True):
                    os.sched_setaffinity(child.pid, {cpu})
                    seed.check(os.sched_getaffinity(child.pid) == {cpu}, "affinity mismatch")
            sample = measure(sender, receiver, len(image.data))
            seed.check(not select.select([sock], [], [], 0.02)[0], "trailing data or EOF")
            return sample


def fixtures(probe, path):
    # Two pieces, two blocks each. Depth two makes block 2 initially unsolicited.
    data = hashlib.shake_256(seed.SEED).digest(4 * BLOCK)
    path.write_bytes(data)
    image = seed.Image(data, 2 * BLOCK, "sequential")

    def frame(i, length=BLOCK + 9, tag=7, begin=None):
        pos = i * BLOCK
        offset = pos % image.size if begin is None else begin
        header = struct.pack("!IBII", length, tag, pos // image.size, offset)
        return header + data[pos:pos + BLOCK].ljust(BLOCK, b"\0")

    valid = frame(1) + frame(0) + frame(3) + frame(2)
    unchoke = struct.pack("!IB", 1, 1)
    cases = [
        (frame(0, length=BLOCK + 8), b"piece header"),
        (frame(0, tag=6), b"piece header"),
        (frame(4), b"piece range"),
        (frame(0, begin=1), b"piece range"),
        (frame(0, begin=image.size), b"piece range"),
        (frame(2), b"not pending"),
        # After the first reply there is room for request 2 only.
        (frame(1) + frame(3), b"not pending"),
        (frame(0) * 2, b"not pending"),
        (frame(0)[:-1], b"short frame"),
        (unchoke * 65 + frame(1), b"excess controls"),
        (struct.pack("!IB", 1, 0) + frame(1), b"piece header"),
        (valid[:-1] + bytes([valid[-1] ^ 1]), b"payload"),
        (valid, None),
    ]
    for payload, reason in cases:
        with seed.listen() as server, seed.connect(server.getsockname()[1]) as sock:
            with server.accept()[0] as peer, worker(probe, sock, path, image.size, 2,
                                                    capture=True) as child:
                wire = seed.Wire(peer)
                release(child)
                for i in (0, 1):
                    seed.check(wire.read(17) == image.requests[i][2], "wrong initial request")
                if len(payload) == len(valid):
                    # Check the half-depth refill before releasing another
                    # response. Both the good and the corrupt case reorder.
                    stride = BLOCK + 13
                    for i in (0, 1):
                        wire.send(unchoke + payload[i * stride:(i + 1) * stride])
                        seed.check(wire.read(17) == image.requests[i + 2][2], "wrong refill")
                    wire.send(payload[2 * stride:])
                    barrier(child, b"done\n")
                    release(child)
                else:
                    wire.send(payload)
                    peer.shutdown(socket.SHUT_WR)
                out, err = child.communicate(timeout=5)
                if reason:
                    seed.check(child.returncode > 0 and reason in err, f"expected {reason}: {err}")
                else:
                    seed.check(child.returncode == 0 and int(out) > 0, f"reordering failed: {err}")
    with seed.listen() as server, seed.connect(server.getsockname()[1]) as sock:
        with server.accept()[0] as peer, worker(probe, sock, path, image.size, 2,
                                                capture=True, framed=True) as child:
            seed.Wire(peer).send(image.requests[0][2] * 2)
            _, err = child.communicate(timeout=5)
            seed.check(child.returncode > 0 and b"request" in err, "accepted duplicate request")
    return len(cases) + 1


def emit(**row):
    print(json.dumps(row), flush=True)


def reference_versions():
    return {name: subprocess.check_output([exe, "--version"], text=True,
                                          stderr=subprocess.STDOUT, timeout=5).strip()
            for name, exe in (("qbittorrent", "qbittorrent-nox"),
                              ("transmission", "transmission-daemon"))}


def libtorrent_version(pid):
    # Identify the library in this running qBittorrent, even through a wrapper.
    maps = Path(f"/proc/{pid}/maps").read_text()
    versions = set(re.findall(r"-libtorrent-rasterbar-([0-9.]+)/lib/libtorrent-rasterbar\.so", maps))
    return versions.pop() if len(versions) == 1 else None


def summarize(group):
    summary = dict(mib_s=statistics.median(r["mib_s"] for r in group))
    for role in ("sender", "receiver"):
        sources = {r[role]["cpu_source"] for r in group}
        values = [r[role]["cpu_s_per_gib"] for r in group]
        summary[role + "_cpu_source"] = next(iter(sources)) if len(sources) == 1 else "mixed"
        summary[role + "_cpu_s_per_gib"] = (
            statistics.median(values) if len(sources) == 1 and None not in values else None)
    return summary


def run(args, base):
    probe = build(base)
    path = base / "expected"
    count = fixtures(probe, path)
    binary = args.binary.resolve(strict=True)
    data = hashlib.shake_256(seed.SEED).digest(args.mib * seed.MIB)
    path.write_bytes(data)
    image = seed.Image(data, args.piece_kib * 1024, "sequential")
    cases = ["bulk", "framed", "native"] + (["python"] if args.python else [])
    if args.references:
        cases.extend(seed.CLIENTS)
    emit(mode="saturated", seed=seed.SEED.decode(), bytes=len(data), piece=image.size,
         order="sequential", block=BLOCK, depth=args.depth, repeat=args.repeat, cases=cases,
         references=reference_versions() if args.references else {},
         fixtures_passed=count, python=sys.version.split()[0], ticks_per_second=os.sysconf("SC_CLK_TCK"),
         typebt_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
         receiver_sha256=hashlib.sha256(probe.read_bytes()).hexdigest())
    rows = {}
    for trial in range(1, args.repeat + 1):
        for case in (cases if trial % 2 else reversed(cases)):
            if case in ("bulk", "framed"):
                piece = image.size if case == "framed" else 0
                samples = {case: memory(probe, path, len(data), piece, args.depth)}
            else:
                with tempfile.TemporaryDirectory() as tmp:
                    name = case if case in seed.CLIENTS else "typebt"
                    with seed.seeder(name, binary, image, Path(tmp)) as (child, port):
                        if case == "qbittorrent":
                            emit(reference=case, repetition=trial, libtorrent=libtorrent_version(child.pid))
                        samples = {phase: receive(child, port, image, phase, probe, path,
                                                  args.depth, case == "python")
                                   for phase in ("fill", "replay")}
            for phase, row in samples.items():
                reads = row["sender"]["rchar"]
                if case in ("python", "native"):
                    expected = len(data) if phase == "fill" else 0
                    seed.check(expected <= reads < expected + BLOCK, f"unexpected {phase} reads: {reads}")
                emit(trial=trial, case=case, phase=phase, **row)
                rows.setdefault((case, phase), []).append(row)
    for (case, phase), group in rows.items():
        emit(summary=case, phase=phase, included=len(group), **summarize(group))


def main():
    seed.check(Path.cwd() == Path("/workspace") and socket.if_nameindex() == [(1, "lo")],
               "requires offline Dogrun with private loopback")
    if sys.argv[1:2] == ["--worker"]:
        return python_receiver(*sys.argv[2:])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--mib", type=int, choices=(8, 16, 32, 64, 128), default=32)
    parser.add_argument("--piece-kib", type=int, choices=(16, 64, 256, 1024), default=1024)
    parser.add_argument("--depth", type=int, default=32)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--python", action="store_true", help="also run seed.pipeline")
    parser.add_argument("--references", action="store_true", help="also serve from qBittorrent and Transmission")
    args = parser.parse_args()
    if not (1 <= args.depth <= 64 and 1 <= args.repeat <= 20):
        parser.error("require depth 1..64 and repetitions 1..20")
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        run(args, Path(tmp))


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    main()
