"""Compare two release TypeBT senders using the native TCP receiver. See receiver.md."""
import argparse
import hashlib
import os
import signal
import socket
import statistics
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import receiver
import seed


def summarize(rows):
    # Pool transfers within one sender process before pairing.
    size = sum(row["verified_bytes"] for row in rows)
    elapsed = sum(row["elapsed_ns"] for row in rows)
    result = dict(verified_bytes=size, mib_s=size / seed.MIB * 1e9 / elapsed)
    for role in ("sender", "receiver"):
        samples = [row[role] for row in rows]
        result[role + "_cpu_s_per_gib"] = sum(s["cpu_s"] for s in samples) * (1 << 30) / size
        result[role + "_pss_kib"] = statistics.median(s["pss_kib"] for s in samples)
    return result


def passes(args, binary, image, probe, path, trial, case):
    rows = []
    size = len(image.data)
    with tempfile.TemporaryDirectory() as tmp:
        with seed.seeder("typebt", binary, image, Path(tmp)) as (child, port):
            for index in range(args.replays + 1):
                phase = "replay" if index else "fill"
                row = receiver.receive(child, port, image, phase, probe, path, args.depth,
                                       False, cpus=args.cpus)
                seed.check(row["verified_bytes"] == size, "wrong payload size")
                reads = row["sender"]["rchar"]
                seed.check(reads == (0 if index else size), f"unexpected {phase} rchar: {reads}")
                wire_bytes = size + 13 * len(image.requests)
                seed.check(row["receiver"]["rchar"] == wire_bytes + 1, "unexpected receiver rchar")
                for role in ("sender", "receiver"):
                    stats = row[role]
                    seed.check(stats["before"]["threads"] == stats["after"]["threads"] == 1
                               and stats["cpu_source"] == "schedstat" and stats["cpu_s"] > 0
                               and stats["pss_kib"] and stats["runqueue_s"] >= 0,
                               f"need single-threaded {role} with schedstat and PSS")
                receiver.emit(trial=trial, case=case, phase=phase, index=index, **row)
                rows.append(row)
    return dict(fill=summarize(rows[:1]), replay=summarize(rows[1:]))


def run(args, root):
    binaries = dict(base=args.base.resolve(strict=True), candidate=args.candidate.resolve(strict=True))
    probe = receiver.build(root)
    path = root / "expected"
    count = receiver.fixtures(probe, path)
    data = hashlib.shake_256(seed.SEED).digest(args.mib * seed.MIB)
    path.write_bytes(data)
    image = seed.Image(data, args.piece_kib * 1024, "sequential")
    total = args.trials * (1 + args.replays) * len(data)
    receiver.emit(mode="paired", seed=seed.SEED.decode(), bytes=len(data), piece=image.size,
                  order="sequential", block=seed.BLOCK, depth=args.depth, trials=args.trials,
                  replays=args.replays, cpus=args.cpus, bytes_per_case=total, fixtures_passed=count,
                  sha256={k: hashlib.sha256(v.read_bytes()).hexdigest()
                          for k, v in dict(binaries, receiver=probe).items()})
    changes = {"fill": [], "replay": []}
    for trial in range(1, args.trials + 1):
        order = list(binaries) if trial % 2 else list(reversed(binaries))
        pair = {k: passes(args, binaries[k], image, probe, path, trial, k) for k in order}
        for phase, group in changes.items():
            a, b = pair["base"][phase], pair["candidate"][phase]
            delta = {k: 100 * (b[k] / a[k] - 1) for k in a if k != "verified_bytes"}
            receiver.emit(pair=trial, phase=phase, first=order[0], base=a, candidate=b,
                          change_pct=delta)
            group.append(delta)
    for phase, group in changes.items():
        receiver.emit(summary=phase, pairs=len(group),
                      median_change_pct={k: statistics.median(d[k] for d in group) for k in group[0]})


def main():
    seed.check(Path.cwd() == Path("/workspace") and socket.if_nameindex() == [(1, "lo")],
               "requires offline Dogrun with private loopback")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--mib", type=int, choices=(8, 16, 32, 64, 128), default=32)
    parser.add_argument("--piece-kib", type=int, choices=(16, 64, 256, 1024), default=1024)
    parser.add_argument("--depth", type=int, default=32)
    parser.add_argument("--trials", type=int, default=2)
    parser.add_argument("--replays", type=int, default=3)
    parser.add_argument("--cpus", type=int, nargs=2, metavar=("SENDER", "RECEIVER"))
    args = parser.parse_args()
    if not (1 <= args.depth <= 64 and 1 <= args.trials <= 40 and 1 <= args.replays <= 10):
        parser.error("require depth 1..64, trials 1..40 and replays 1..10")
    if args.cpus and (len(set(args.cpus)) != 2 or not set(args.cpus) <= os.sched_getaffinity(0)):
        parser.error("require two distinct CPUs in the allowed affinity mask")
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        run(args, Path(tmp))


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    main()
