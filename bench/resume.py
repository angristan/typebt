"""Offline Dogrun: python3 -I -B bench/resume.py build/typebtd

Sparse zero payload, independent v1 metainfo, private one-seed manifest.
Times include control polling. Process counters include metadata and control
traffic. service_s measures the startup banner or recheck acknowledgement.
The interrupted snapshot and counters precede SIGKILL. Only the bitmap
read after exit defines saved progress. No physical device speed inference.
"""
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
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from lab import bencode, check

MIB = 1 << 20
clock = time.monotonic


def emit(**row):
    print(json.dumps(row), flush=True)


def fixture(state, root, size, piece):
    state.mkdir(mode=0o700)
    root.mkdir()
    path = root / "sample.bin"
    with path.open("xb") as f:
        f.truncate(size)
    check(path.stat().st_blocks == 0, "sparse storage required")
    full, tail = divmod(size, piece)
    hashes = hashlib.sha1(bytes(piece)).digest() * full
    if tail:
        hashes += hashlib.sha1(bytes(tail)).digest()
    info = {b"name": path.name.encode(), b"length": size, b"piece length": piece, b"pieces": hashes}
    meta = bencode({b"info": info})
    digest = hashlib.sha256(meta).hexdigest()
    key = hashlib.sha1(bencode(info)).hexdigest()
    (state / (digest + ".torrent")).write_bytes(meta)
    entry = dict(id=key, digest=digest, root=str(root), mode="seed", connect="",
                 announce=False, paused=False, publishing=False)
    (state / "session.json").write_text(json.dumps(dict(version=1, transfers=[entry])))
    return key, state / (digest + ".tbv"), hashlib.sha256(bencode(info)).digest()


def saved(path, layout, count):
    data = path.read_bytes()
    check(len(data) == 104 + (count + 7) // 8 and data[:40] == b"TypeBT01" + layout
          and hashlib.sha256(data[:-32]).digest() == data[-32:], "invalid checkpoint")
    bits = data[72:-32]
    n = sum(b.bit_count() for b in bits)
    check(n <= count and int.from_bytes(bits, "big") == ((1 << n) - 1) << (8 * len(bits) - n),
          "expected contiguous MSB-first good pieces")
    return n


def request(state, action=None):
    token = (state / "token").read_text().strip()
    route = f"POST /v1/transfers/{action}/recheck" if action else "GET /v1/snapshot"
    header = (f"{route} HTTP/1.1\r\nHost: typebt\r\nAuthorization: Bearer {token}\r\n"
              "Content-Length: 0\r\nConnection: close\r\n\r\n").encode()
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(4)
        sock.connect(str(state / "control.sock"))
        sock.sendall(header)
        with http.client.HTTPResponse(sock) as response:
            response.begin()
            body = response.read()
            check(response.status == 200 and len(body) == int(response.getheader("Content-Length")),
                  "control request failed")
    if not action:
        row, = json.loads(body)["transfers"]
        return row


def counters(pid):
    proc = Path("/proc") / str(pid)
    io = dict(line.split(":") for line in (proc / "io").read_text().splitlines())
    return dict(cpu_ns=int((proc / "schedstat").read_text().split()[0]),
                rchar=int(io["rchar"]), read_bytes=int(io["read_bytes"]))


def measure(proc, state, phase, start, key, checkpoint, layout, size, piece, reuse):
    count = (size + piece - 1) // piece
    interrupted = phase == "interrupt"
    before = {}
    if phase == "recheck":
        before = counters(proc.pid)
        start = clock()
        request(state, key)
    else:
        check(select.select([proc.stdout], [], [], 5)[0]
              and proc.stdout.readline().startswith(b"control http://127.0.0.1:"), "startup failed")
    ready = clock()
    while True:
        check(clock() - start < 90 and proc.poll() is None, "verification timeout or daemon exit")
        durable = interrupted and checkpoint.exists() and saved(checkpoint, layout, count)
        row = request(state)
        end = clock()
        check(row["state"] in ("checking", "seeding"), "unexpected transfer state")
        if row["state"] == "seeding":
            check(not interrupted, "finished before interruption; increase --mib")
            break
        if durable:
            break
        time.sleep(0.003)
    after = counters(proc.pid)
    rollup = Path(f"/proc/{proc.pid}/smaps_rollup").read_text()
    pss = next(int(line.split()[1]) for line in rollup.splitlines() if line.startswith("Pss:"))
    if interrupted:
        proc.kill()
        check(proc.wait(timeout=5) == -signal.SIGKILL, "unexpected interruption")
    check(row["id"] == key and row["size"] == size and row["piece_length"] == piece
          and row["pieces"] == count and row["hash_failures"] == 0, "fixture mismatch")
    reused = min(size, reuse * piece)
    if phase == "strict":
        check(not checkpoint.exists(), "strict verification saved a checkpoint")
    else:
        check(row["reused_bytes"] == reused and row["reused_pieces"] == reuse, "wrong reuse")
    n = 0 if phase == "strict" else saved(checkpoint, layout, count)
    logical = row["read_bytes"]
    if interrupted:
        interval = min(256, (64 * MIB + piece - 1) // piece)
        check(0 < durable <= n < count and n % interval == 0, "not a partial save boundary")
        check(durable <= row["verified_pieces"] and row["verified_pieces"] * piece == row["verified_bytes"]
              <= logical < row["verified_bytes"] + piece, "invalid checking progress")
    else:
        check(row["verified_bytes"] == size and row["verified_pieces"] == count
              and logical == size - reused and (phase == "strict" or n == count),
              "incomplete verification or incorrect payload reads")
    check(after["rchar"] - before.get("rchar", 0) >= logical, "process reads below payload count")
    emit(phase=phase, state=row["state"], service_s=ready - start, elapsed_s=end - start,
         verified_bytes=row["verified_bytes"], verified_pieces=row["verified_pieces"],
         reused_bytes=reused, reused_pieces=reuse, logical_payload_bytes=logical,
         saved_pieces=n, saved_bytes=min(size, n * piece), pss_kib=pss,
         **{k: v - before.get(k, 0) for k, v in after.items()})
    return n


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--mib", type=int, default=1024)
    parser.add_argument("--piece-kib", type=int, default=1024, choices=[2**i for i in range(4, 17)])
    args = parser.parse_args()
    size, piece = args.mib * MIB, args.piece_kib * 1024
    if not 2 * min(256 * piece, 64 * MIB) <= size <= 4096 * MIB:
        parser.error("use at least two checkpoint intervals and at most 4096 MiB")
    check(Path.cwd() == Path("/workspace") and socket.if_nameindex() == [(1, "lo")],
          "requires offline Dogrun")
    binary = args.binary.resolve(strict=True)
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        state, root = base / "state", base / "data"
        sample = fixture(state, root, size, piece)
        emit(typebtd_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
             size=size, piece_bytes=piece, cpu_source="schedstat")
        command = [binary, "--metrics", "--state", state, "--allow-root", root]
        reuse = 0
        for phase in ("strict", "interrupt", "resume", "warm"):
            flags = [] if phase == "strict" else ["--trust-stat"]
            start = clock()
            with subprocess.Popen(command + flags, cwd=base, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
                try:
                    reuse = measure(proc, state, phase, start, *sample, size, piece, reuse)
                    if phase == "warm":
                        measure(proc, state, "recheck", None, *sample, size, piece, 0)
                finally:
                    if proc.poll() is None:
                        proc.terminate()
                        try:
                            proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait()
                            raise
                if phase != "interrupt":
                    check(proc.returncode == 0 and not (state / "endpoint").exists(), "unclean exit")


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    main()
