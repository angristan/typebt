"""Run inside offline Dogrun: python3 -I -B tests/interop.py PATH_TO_TYPEBT."""

import os
import re
import select
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lab import HOST, TIMEOUT, Fixture, Leecher, check, connect, listen, tracker


def listening_port(stdout):
    deadline = time.monotonic() + TIMEOUT
    pending = b""
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([stdout], [], [], remaining)[0]:
            raise TimeoutError("waiting for listening line on stdout")
        chunk = os.read(stdout.fileno(), 4096)
        check(chunk, "seeder exited before listening")
        pending += chunk
        while b"\n" in pending:
            line, pending = pending.split(b"\n", 1)
            match = re.fullmatch(rb"listening 127\.0\.0\.1:([0-9]{1,5})", line.strip())
            if match:
                port = int(match[1])
                check(0 < port <= 65535, "invalid listen port")
                return port
        check(len(pending) <= 8192, "oversized startup line")


def validate_announces(records, fixture, port, leecher):
    check(records and records[0].get(b"event") == b"started", "missing started announce")
    uploaded = 0
    for i, record in enumerate(records):
        check(record[b"info_hash"] == fixture.info_hash, "tracker info_hash")
        check(record[b"peer_id"] == leecher.peer_id, "tracker peer_id differs from handshake")
        check(record[b"port"] == str(port).encode(), "tracker port")
        check(record[b"compact"] == b"1", "expected compact=1")
        check(record[b"left"] == record[b"downloaded"] == b"0", "seed counters")
        event = record.get(b"event", b"")
        if i:
            check(event in (b"", b"stopped"), f"unexpected event: {event!r}")
        current = int(record[b"uploaded"])
        check(uploaded <= current <= leecher.received, "uploaded outside observed range")
        if not i:
            check(current == 0, "nonzero initial upload")
        if event == b"stopped":
            check(i == len(records) - 1 and current == leecher.received, "stopped accounting")
        uploaded = current


def run(command, fixture, mode):
    check(mode in ("inbound", "outbound", "tracker"), "unknown mode")
    leecher = Leecher(fixture)
    with tempfile.TemporaryDirectory() as root, listen() as listener:
        target = listener.getsockname()[1]
        with tracker(target if mode == "tracker" else None) as (url, records):
            meta = fixture.write(root, url)
            args = [*command, "seed", meta, root, "--listen", f"{HOST}:0"]
            if mode == "outbound":
                args.extend(["--connect", f"{HOST}:{target}"])
            if mode == "tracker":
                args.append("--announce")
            with subprocess.Popen(args, cwd=root, stdout=subprocess.PIPE) as proc:
                try:
                    port = listening_port(proc.stdout)
                    with connect(port) if mode == "inbound" else listener.accept()[0] as sock:
                        leecher.download(sock, initiator=mode == "inbound")
                    check(proc.poll() is None, "seeder exited during transfer")
                finally:
                    proc.terminate()
                    try:
                        proc.communicate(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.communicate()
                        raise
        if mode == "tracker":
            validate_announces(records, fixture, port, leecher)
        else:
            check(not records, "unexpected announce in direct mode")
    return leecher.received, records


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    executable = Path(sys.argv[1]).resolve(strict=True)
    for single in (False, True):
        fixture = Fixture(single)
        for mode in ("inbound", "outbound", "tracker"):
            print(f"{fixture.name} {mode}", flush=True)
            count, records = run([executable], fixture, mode)
            print(f"verified {count} bytes; announces (event, uploaded):",
                  [(r.get(b"event"), r[b"uploaded"]) for r in records])
