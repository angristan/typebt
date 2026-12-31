"""Measure release storage primitives on a warm synthetic v1 payload in offline Dogrun."""
import json
import os
import select
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import turnover
from seed import MIB, bencode, check

SIZE = 32 * MIB
PASSES = 8
MODES = ("root", "reopen", "read", "verify", "range", "reuse", "full")


def build(base):
    # The driver needs private helpers and a program root. Keep the workspace untouched.
    src = base / "src"
    shutil.copytree("torrent", src / "torrent")
    shutil.copytree("storage", src / "storage")
    shutil.copy("package.lock", src)
    shutil.copy("bench/fill.blood", src / "storage")
    workspace = Path("workspace.blood").read_text()
    members = next(line for line in workspace.splitlines() if "members:" in line)
    (src / "workspace.blood").write_text(workspace.replace(members, '    members: ["torrent", "storage"]'))
    package = src / "storage/package.blood"
    package.write_text(package.read_text().replace("caps: [.Fs]", "caps: [.Fs, .Env, .Stdio]"))
    binary = base / "fill"
    for args in (["check", "storage/fill.blood"], ["lint", "storage/fill.blood"],
                 ["build", "--release", "storage.main", "-o", binary]):
        subprocess.run(["blood", "--frozen", *args], cwd=src, check=True, stdout=sys.stderr)
    return binary


def disk_bytes(pid):
    fields = dict(line.split(":") for line in Path(f"/proc/{pid}/io").read_text().splitlines())
    return int(fields["read_bytes"])


def barrier(child, expected, timeout=30):
    deadline = time.monotonic() + timeout
    data = b""
    while len(data) < len(expected):
        remaining = max(0, deadline - time.monotonic())
        if not select.select([child.stdout], [], [], remaining)[0]:
            raise TimeoutError(f"driver did not signal {expected!r}")
        chunk = os.read(child.stdout.fileno(), len(expected) - len(data))
        check(chunk, f"driver exited before {expected!r}")
        data += chunk
    check(data == expected, f"expected {expected!r}, got {data!r}")


def sample(binary, meta, root, mode):
    with subprocess.Popen([binary, meta, root, mode], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE) as child:
        try:
            barrier(child, b"ready\n")
            before, tasks = turnover.sample(child.pid)
            disk = disk_bytes(child.pid)
            child.stdin.write(b"1")
            child.stdin.flush()
            barrier(child, b"done\n")
            after, final = turnover.sample(child.pid)
            check(disk_bytes(child.pid) == disk, "unexpected physical read")
            child.stdin.write(b"1")
            child.stdin.flush()
            check(child.wait(timeout=5) == 0, "driver exited unsuccessfully")
        finally:
            if child.poll() is None:
                child.kill()
    check(tasks and tasks.keys() == final.keys(), "need stable Linux schedstat counters")
    cpu = after["cpu_ns"] - before["cpu_ns"]
    check(cpu > 0, "missing CPU accounting")
    payload = SIZE * PASSES if mode in ("read", "range", "reuse", "full") else 0
    check(after["rchar"] - before["rchar"] == payload + 1, "unexpected read volume")
    return dict(cpu_s_per_gib=cpu / 1e9 * (1 << 30) / (SIZE * PASSES),
                runqueue_ns=after["runqueue_ns"] - before["runqueue_ns"],
                rchar=after["rchar"] - before["rchar"],
                syscr=after["syscr"] - before["syscr"])


def run(binary, base):
    root = base / "source"
    root.mkdir()
    meta = base / "image.torrent"
    for kib in (16, 64, 1024):
        info = turnover.Verifier().fixture(root / "image.bin", SIZE, kib * 1024)
        meta.write_bytes(bencode({b"info": info}))
        rows = {mode: [] for mode in MODES}
        for trial in range(3):
            for mode in MODES[2 * trial:] + MODES[:2 * trial]:
                result = sample(binary, meta, root, mode)
                rows[mode].append(result["cpu_s_per_gib"])
                print(json.dumps(dict(piece_kib=kib, trial=trial, mode=mode, **result)), flush=True)
        print(json.dumps(dict(piece_kib=kib, loadavg=os.getloadavg(),
                              median_cpu_s_per_gib={k: statistics.median(v) for k, v in rows.items()})))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        run(build(Path(tmp)), Path(tmp))
