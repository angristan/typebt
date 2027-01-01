"""Measure resident upload request handling with a release in-process sink."""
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


def build(base):
    # Only the disposable package gets a program entry point and stdio.
    for package in ("torrent", "storage", "swarmnet", "session"):
        shutil.copytree(package, base / package)
    shutil.copy("package.lock", base)
    shutil.copy("bench/requests.blood", base / "session")
    workspace = Path("workspace.blood").read_text()
    original = ', "control", "cli", "daemon"'
    if workspace.count(original) != 1:
        raise RuntimeError("update the benchmark workspace members")
    (base / "workspace.blood").write_text(workspace.replace(original, ""))
    package = base / "session/package.blood"
    text = package.read_text()
    if text.count('name: "session"') != 1 or text.count(".Random, .Scheduler]") != 1:
        raise RuntimeError("update the benchmark package capabilities")
    text = text.replace('name: "session"', 'name: "session"\n    ffi: Ffi {}')
    package.write_text(text.replace(".Random, .Scheduler]", ".Random, .Scheduler, .Stdio]"))
    binary = base / "probe"
    for args in (["check", "session/requests.blood"], ["lint", "session/requests.blood"],
                 ["build", "--release", "session.main", "-o", binary]):
        subprocess.run(["blood", "--frozen", *args], cwd=base, check=True, stdout=sys.stderr)
    return binary


def measure(binary, repeat):
    print(json.dumps(dict(sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
                          repeat=repeat, fixture_bytes=1 << 20, block=16384)), flush=True)
    cases = {(size, depth): [] for size in (16384, 65536, 1048576) for depth in (1, 16, 32)}
    for trial in range(1, repeat + 1):
        output = subprocess.run([binary], check=True, text=True, stdout=subprocess.PIPE, timeout=60)
        pending = set(cases)
        for line in output.stdout.splitlines():
            size, depth, count, elapsed, heap, copies = map(int, line.split())
            pending.remove((size, depth))
            if count != 262144 or elapsed <= 0 or min(heap, copies) < 0:
                raise RuntimeError("invalid probe output")
            cases[size, depth].append(elapsed / count)
            print(json.dumps(dict(trial=trial, piece_bytes=size, depth=depth, blocks=count,
                                  elapsed_ns=elapsed, ns_per_block=elapsed / count,
                                  heap_allocs=heap, buffer_copies=copies)), flush=True)
        if pending:
            raise RuntimeError(f"incomplete probe: {pending}")
    for (size, depth), samples in cases.items():
        print(json.dumps(dict(piece_bytes=size, depth=depth,
                              median_ns_per_block=statistics.median(samples))))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=3, choices=range(1, 33))
    args = parser.parse_args()
    if Path.cwd() != Path("/workspace") or socket.if_nameindex() != [(1, "lo")]:
        parser.error("requires offline Dogrun with private loopback")
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        measure(build(Path(tmp)), args.repeat)
