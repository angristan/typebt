"""Measure resident page promotion and lookup in an offline Blood release build."""
import argparse
import hashlib
import json
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path

MAIN = """namespace typebt

pub fn main() fails { std.sys.IoError } {
    provide { std.sys.Host } {
        std.sys.Stdio.write_out(session.cache_probe(std.os.args().len() > 0)?)?
    }
}
"""
PATTERNS = ("sequential", "shuffled", "same", "mixed")
HITS = 262145


def build(base):
    for package in ("torrent", "storage", "swarmnet", "session", "control", "daemon"):
        shutil.copytree(package, base / package)
    for name in ("workspace.blood", "package.lock"):
        shutil.copy(name, base)
    shutil.copy("bench/cache_probe.blood", base / "session")
    (base / "cli").mkdir()
    shutil.copy("cli/package.blood", base / "cli")
    (base / "cli/main.blood").write_text(MAIN)
    binary = base / "probe"
    flags = ["blood", "--frozen", "build", "--release", "typebt.main", "-o", "probe"]
    for cmd in (["blood", "--frozen", "check", "session/cache_probe.blood"],
                ["blood", "--frozen", "lint", "session/cache_probe.blood"], flags):
        subprocess.run(cmd, check=True, cwd=base, stdout=sys.stderr, timeout=120)
    return binary, flags


def measure(binary, flags, repeat):
    version = subprocess.check_output(["blood", "--version"], text=True).strip()
    print(json.dumps(dict(blood=version, build=flags, repeat=repeat, page_bytes=16384,
                          hits=HITS, warmup=32768, sha256=hashlib.sha256(binary.read_bytes()).hexdigest())),
          flush=True)
    cases = {(n, pattern, mode): [] for n in (1, 16, 64, 8192)
             for pattern in PATTERNS for mode in ("borrow", "promote")}
    for trial in range(1, repeat + 1):
        cmd = [binary] if trial % 2 else [binary, "reverse"]
        pending = set(cases)
        lines = subprocess.check_output(cmd, text=True, timeout=30).splitlines()
        for i, line in enumerate(lines):
            size, pattern, touch, hits, elapsed, allocs, heap, copies = line.split()
            n = int(size)
            name = PATTERNS[int(pattern)]
            mode = {"true": "promote", "false": "borrow"}[touch]
            if (mode == "promote") != ((trial + i) % 2 == 0):
                raise RuntimeError("unexpected path order")
            key = n, name, mode
            pending.remove(key)
            ns, a, b, c = map(int, (elapsed, allocs, heap, copies))
            if int(hits) != HITS or ns <= 0 or min(a, b, c) < 0:
                raise RuntimeError("invalid counters")
            cases[key].append(ns / HITS)
            print(json.dumps(dict(trial=trial, pages=n, pattern=name, mode=mode,
                                  ns_per_hit=ns / HITS, heap_allocs=a, heap_bytes=b, buffer_copies=c)))
        if pending:
            raise RuntimeError(f"missing cases: {pending}")
    for (n, name, mode), samples in cases.items():
        print(json.dumps(dict(pages=n, pattern=name, mode=mode,
                              median_ns_per_hit=statistics.median(samples))))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=3, choices=range(1, 6))
    args = parser.parse_args()
    if Path.cwd() != Path("/workspace") or socket.if_nameindex() != [(1, "lo")]:
        parser.error("requires offline Dogrun with private loopback")
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        measure(*build(Path(tmp)), args.repeat)
