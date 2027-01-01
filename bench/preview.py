"""Time a flat library preview in offline Linux Dogrun. See library.md."""
import argparse
import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import library
from library import check


def audit(binary, source, data, expected, verify, trial):
    flags = ["--verify"] if verify else []
    with tempfile.TemporaryFile() as output:
        start = time.monotonic_ns()
        with subprocess.Popen([binary, "preview", source, data, *flags, "--json"],
                              stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL) as child:
            try:
                # Retain /proc counters after the last byte, before reaping the child.
                os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
                elapsed = time.monotonic_ns() - start
                proc = Path("/proc") / str(child.pid)
                io = dict(line.split(":") for line in (proc / "io").read_text().splitlines())
                cpu = int((proc / "schedstat").read_text().split()[0])
            except BaseException:
                child.kill()
                raise
            check(child.wait() == 0, "preview failed")
        output.seek(0)
        body = output.read()
    report = json.loads(body)
    rows = report["entries"]
    check(report["verify"] is verify and report["passed"] == len(rows) == len(expected)
          and report["issues"] == 0, "incorrect summary")
    for row, name in zip(rows, sorted(expected)):
        key, payload = expected[name]
        check(row["source"] == name and row["name"] == payload and row["id"] == key
              and row["total_bytes"] == library.SIZE, "incorrect preview identity")
        if verify:
            check(row["status"] == "verified" and row["verification"] == dict(
                verified=2, verified_bytes=library.SIZE, bytes_read=library.SIZE,
                failed=0, reused=0, unchecked=0, first_failed=None), "incomplete verification")
        else:
            check(row["status"] == "matched" and "verification" not in row, "unexpected verification")
    check(int(io["wchar"]) == len(body) and cpu > 0, "missing or unexpected process counters")
    row = dict(trial=trial, verify=verify, wall_ns=elapsed, cpu_ns=cpu, rchar=int(io["rchar"]),
               response_bytes=len(body), write_calls=int(io["syscw"]), count=len(rows))
    print(json.dumps(row), flush=True)
    return row


def run(binary, base, count, trials):
    source, data = base / "metadata", base / "data"
    ids = library.fixture(source, data, count, False, False, None, None)
    entries = json.loads((source / "session.json").read_bytes())["transfers"]
    expected = {}
    for i, (entry, key) in enumerate(zip(entries, ids)):
        name = entry["digest"]
        expected[name + ".torrent"] = (key, f"sample-{i:05d}.bin")
        (source / (name + ".fastresume")).write_bytes(b"ignored")
    check(len(expected) == count, "incorrect fixture count")
    size = count * library.SIZE
    print(json.dumps(dict(cli_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
                          trials=trials, count=count, payload_bytes=size)), flush=True)
    for i in range(trials):
        order = (True, False) if i % 2 else (False, True)
        pair = {v: audit(binary, source, data, expected, v, i + 1) for v in order}
        check(pair[True]["rchar"] - pair[False]["rchar"] == size, "payload read delta differs from fixture size")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--count", type=int, default=10000)
    parser.add_argument("--trials", type=int, default=6)
    args = parser.parse_args()
    if not 1 <= args.count <= 10000 or not 1 <= args.trials <= 30:
        parser.error("require --count 1..10000 and --trials 1..30")
    check(Path.cwd() == Path("/workspace") and socket.if_nameindex() == [(1, "lo")],
          "requires offline Dogrun with private loopback")

    def timeout(*_):
        raise TimeoutError("preview deadline")

    signal.signal(signal.SIGALRM, timeout)
    with tempfile.TemporaryDirectory() as tmp:
        signal.alarm(120 + 60 * args.trials)
        try:
            run(args.binary.resolve(strict=True), Path(tmp), args.count, args.trials)
        finally:
            signal.alarm(0)


if __name__ == "__main__":
    main()
