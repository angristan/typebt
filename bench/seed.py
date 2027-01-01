"""One warm, single-file TCP upload per fresh process. Run in offline Dogrun."""
import argparse
import hashlib
import json
import multiprocessing
import os
import socket
import statistics
import struct
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from interop import listening_port
from lab import BLOCK, HOST, LEECH_ID, Seeder, Wire, bencode, check, connect, listen, tracker
from reference_clients import CLIENTS, process, reference

MIB = 1 << 20
SEED = b"typebt-seed-bench-v1"
LIMIT = 60


class Image:
    def __init__(self, data, size, order):
        self.data = data
        self.size = size
        view = memoryview(data)
        pieces = range(0, len(data), size)
        hashes = b"".join(hashlib.sha1(view[i:i + size]).digest() for i in pieces)
        self.info = {b"length": len(data), b"name": b"image.bin",
                     b"piece length": size, b"pieces": hashes}
        self.info_hash = hashlib.sha1(bencode(self.info)).digest()
        self.bitmap = ((1 << len(pieces)) - 1) << (-len(pieces) % 8)
        self.bitmap = self.bitmap.to_bytes((len(pieces) + 7) // 8, "big")
        offsets = list(range(0, len(data), BLOCK))
        if order == "striped":
            offsets.sort(key=lambda i: i % size)
        elif order == "random":
            offsets.sort(key=lambda i: hashlib.sha256(SEED + struct.pack("!I", i)).digest())
        self.requests = []
        for offset in offsets:
            key = struct.pack("!II", *divmod(offset, size))
            frame = struct.pack("!IB", 13, 6) + key + struct.pack("!I", BLOCK)
            self.requests.append((key, offset, frame))


def snapshot(pid):
    root = Path(os.sep, "proc", str(pid))

    def fields(name):
        try:
            return dict(line.split(":", 1) for line in (root / name).read_text().splitlines()
                        if ":" in line)
        except OSError:
            return {}

    try:
        stat = (root / "stat").read_text().rsplit(")", 1)[1].split()
        ticks = int(stat[11]) + int(stat[12])
    except OSError:
        ticks = None
    io = fields("io")
    pss = fields("smaps_rollup").get("Pss")
    try:
        tasks = {p.name: tuple(map(int, (p / "schedstat").read_text().split()[:2]))
                 for p in (root / "task").iterdir()}
    except OSError:
        tasks = {}
    return {"cpu_ticks": ticks, "pss_kib": int(pss.split()[0]) if pss else None,
            "rchar": int(io["rchar"]) if "rchar" in io else None,
            "threads": len(tasks), "cpu_ns": sum(t[0] for t in tasks.values()) or None,
            "runqueue_ns": sum(t[1] for t in tasks.values()) if tasks else None}, tasks


def metrics(first, last, size, elapsed):
    before, initial = first
    after, final = last
    result = {"before": before, "after": after, "pss_kib": after["pss_kib"]}

    def delta(key):
        if before[key] is not None and after[key] is not None:
            return after[key] - before[key]

    # New threads contribute their lifetime. Departed threads would lose CPU.
    cpu = wait = None
    if initial and initial.keys() <= final.keys() and delta("cpu_ns") is not None:
        cpu = delta("cpu_ns") / 1e9
        wait = delta("runqueue_ns") / 1e9
        result["cpu_source"] = "schedstat"
    elif delta("cpu_ticks") is not None:
        cpu = delta("cpu_ticks") / os.sysconf("SC_CLK_TCK")
        result["cpu_source"] = "coarse_ticks"
    else:
        result["cpu_source"] = "unavailable"
    result["cpu_s_per_gib"] = cpu * (1 << 30) / size if cpu is not None else None
    result["sender_runqueue_s"] = wait
    # Wall minus on-CPU is meaningful only for a single-threaded sender.
    result["sender_off_cpu_s"] = (max(0, elapsed / 1e9 - cpu)
                                  if len(initial) == len(final) == 1 and wait is not None else None)
    result["cpu_s"] = cpu
    reads = delta("rchar")
    result["rchar_per_byte"] = reads / size if reads is not None else None
    return result


def serve_memory(server, path, size, info_hash, bitmap):
    data = path.read_bytes()
    view = memoryview(data)
    fixture = SimpleNamespace(data=data, info_hash=info_hash, bitfield=bitmap,
                              pieces=[view[i:i + size] for i in range(0, len(data), size)])
    with server, server.accept()[0] as sock:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        Seeder(fixture).serve(sock, timeout=LIMIT)
        sock.settimeout(10)
        sock.recv(1)  # Keep the process alive until the closing counter sample.


@contextmanager
def memory_sender(path, image):
    with listen() as server:
        args = (server, path, image.size, image.info_hash, image.bitmap)
        child = multiprocessing.get_context("spawn").Process(target=serve_memory, args=args)
        child.start()
        try:
            yield child, server.getsockname()[1]
        finally:
            child.join(1)
            if child.is_alive():
                child.kill()
                child.join()
            child.close()


@contextmanager
def seeder(name, binary, image, base, *, upload_kib_s=0):
    check(not upload_kib_s or name == "typebt", "sender-side limit requires TypeBT")
    root = base / "source"
    root.mkdir()
    (root / "image.bin").write_bytes(image.data)
    if name == "framed":
        with memory_sender(root / "image.bin", image) as pair:
            yield pair
        return
    with tracker() as (url, records):
        meta = base / "image.torrent"
        meta.write_bytes(bencode({b"announce": url.encode(), b"info": image.info}))
        if name == "typebt":
            cmd = [binary, "seed", meta, root, "--listen", HOST + ":0"]
            if upload_kib_s:
                cmd.extend(("--upload-kib-s", str(upload_kib_s)))
            with process(cmd, base, stdout=subprocess.PIPE) as child:
                yield child, listening_port(child.stdout)
                check(not records, "unexpected direct-mode announce")
        else:
            with reference(name, base / "profile", root, meta, records, image, True) as pair:
                yield pair


def pipeline(wire, requests, depth, output, rate, start):
    received = 0
    interval = BLOCK * 1e9 / (rate * MIB) if rate else 0
    pending = {}
    sent = 0
    while sent < len(requests) or pending:
        if sent < len(requests) and len(pending) <= depth // 2:
            batch = requests[sent:sent + depth - len(pending)]
            wire.send(b"".join(frame for _, _, frame in batch))
            pending.update((key, offset) for key, offset, _ in batch)
            sent += len(batch)
        if rate:
            # Pace the drain, retaining the same pipeline and request batches.
            delay = start + (received + 1) * interval - time.perf_counter_ns()
            if delay > 0:
                time.sleep(delay / 1e9)
        msg = wire.receive()
        if msg == b"\x01":
            continue
        check(len(msg) == BLOCK + 9 and msg[0] == 7, "unexpected frame or block length")
        offset = pending.pop(msg[1:9], None)
        check(offset is not None, "duplicate or unsolicited block")
        output[offset:offset + BLOCK] = memoryview(msg)[9:]
        received += 1


def transfer(name, binary, image, depth, output, rate):
    with tempfile.TemporaryDirectory() as tmp, seeder(name, binary, image, Path(tmp)) as (child, port):
        connecting = time.perf_counter()
        with connect(port) as sock:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            wire = Wire(sock, LIMIT)
            wire.handshake(image.info_hash, LEECH_ID, True)
            check(wire.receive() == b"\x05" + image.bitmap, "expected full bitfield")
            wire.message(b"\x02")
            check(wire.receive() == b"\x01", "expected unchoke")
            ready = time.perf_counter() - connecting
            before = snapshot(child.pid)
            start = time.perf_counter_ns()
            pipeline(wire, image.requests, depth, output, rate, start)
            elapsed = time.perf_counter_ns() - start
            after = snapshot(child.pid)
            alive = child.is_alive() if name == "framed" else child.poll() is None
            check(alive, "seed exited during transfer")
            counters = metrics(before, after, len(output), elapsed)
            return elapsed, dict(counters, request_ready_s=ready)


def bulk(data, output):
    # A single memory-to-TCP write, no BitTorrent framing or disk access.
    with listen() as server, connect(server.getsockname()[1]) as receiver:
        with server.accept()[0] as sender, ThreadPoolExecutor(1) as pool:
            sender.settimeout(LIMIT)
            deadline = time.monotonic() + LIMIT
            view = memoryview(output)
            pool.submit(time.monotonic).result()  # Start the worker before timing.
            start = time.perf_counter_ns()
            future = pool.submit(sender.sendall, data)
            while view:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError("bulk receive")
                receiver.settimeout(left)
                n = receiver.recv_into(view)
                check(n, "short bulk transfer")
                view = view[n:]
            elapsed = time.perf_counter_ns() - start
            future.result()
            return elapsed, {}


def summarize(name, rows, mode):
    good = [row for row in rows if "verified_bytes" in row]
    comparable = [row for row in good if row.get("on_target", True)]
    summary = {"client": name, "mode": mode, "trials": len(rows),
               "all_verified_mib_s": statistics.median(r["mib_s"] for r in good) if good else None,
               "failed": len(rows) - len(good), "off_target": len(good) - len(comparable),
               "included": len(comparable), "cpu_sources": sorted(
                   {row["cpu_source"] for row in comparable if "cpu_source" in row})}
    for key in ("mib_s", "cpu_s_per_gib", "pss_kib", "rchar_per_byte", "sender_runqueue_s",
                "sender_off_cpu_s", "request_ready_s"):
        values = [row[key] for row in comparable if row.get(key) is not None]
        summary[key] = statistics.median(values) if values else None
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--mib", type=int, default=8)
    parser.add_argument("--piece-kib", type=int, choices=(64, 256, 1024), default=1024)
    parser.add_argument("--depth", type=int, default=32)
    parser.add_argument("--order", choices=("sequential", "striped", "random"), default="sequential")
    parser.add_argument("--repeat", type=int, default=2)
    parser.add_argument("--references", action="store_true")
    parser.add_argument("--rate", type=float, metavar="MIB/S", help="pace receiver reads")
    args = parser.parse_args()
    if not (1 <= args.mib <= 256 and 1 <= args.depth <= 64 and 1 <= args.repeat <= 20):
        parser.error("require 1..256 MiB, depth 1..64, repetitions 1..20")
    if args.rate is not None and not args.mib / 45 <= args.rate <= 10000:
        parser.error("rate must be positive, <=10000 MiB/s and allow completion within 45 s")
    check(Path.cwd() == Path(os.sep, "workspace") and socket.if_nameindex() == [(1, "lo")],
          "requires offline Dogrun with private loopback")
    binary = args.binary.resolve(strict=True)
    mode = "matched" if args.rate else "saturated"
    names = ["framed", "typebt"] if args.rate else ["bulk", "framed", "typebt"]
    if args.references:
        names.extend(CLIENTS)
    image = Image(hashlib.shake_256(SEED).digest(args.mib * MIB), args.piece_kib * 1024, args.order)
    print(json.dumps({"mode": mode, "target_mib_s": args.rate,
                      "direction": "seed to Python (inbound IPv4 TCP at seed)",
                      "seed": SEED.decode(), "bytes": len(image.data), "block": BLOCK,
                      "piece": image.size, "order": args.order, "depth": args.depth,
                      "repeat": args.repeat, "clients": names, "python": sys.version.split()[0],
                      "typebt_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
                      "ticks_per_second": os.sysconf("SC_CLK_TCK")}), flush=True)
    samples = {name: [] for name in names}
    failures = 0
    for run in range(args.repeat):
        for name in (names if run % 2 == 0 else reversed(names)):
            row = {"run": run + 1, "client": name, "mode": mode}
            output = bytearray(len(image.data))
            try:
                if name == "bulk":
                    ns, counters = bulk(image.data, output)
                else:
                    ns, counters = transfer(name, binary, image, args.depth, output, args.rate)
                check(output == image.data, "payload mismatch")
                row.update(verified_bytes=len(output), elapsed_ns=ns,
                           mib_s=args.mib * 1e9 / ns, **counters)
                if args.rate:
                    row["on_target"] = abs(row["mib_s"] / args.rate - 1) <= 0.02
            except (OSError, EOFError, ValueError, subprocess.SubprocessError) as error:
                failures += 1
                row.update(error=type(error).__name__, detail=str(error))
            samples[name].append(row)
            print(json.dumps(row), flush=True)
            del output
    print(json.dumps({"medians": [summarize(n, samples[n], mode) for n in names]}), flush=True)
    return int(failures > 0)


if __name__ == "__main__":
    sys.exit(main())
