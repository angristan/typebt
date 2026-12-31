"""Offline µTP checks. Supply baseline or a TypeBT binary.

Clean and loss run both ways. By default the 1232-byte cap runs only with
TypeBT sending. Force --profile mtu to test qBittorrent as sender too;
libtorrent has retransmitted the same oversized datagram on this path.
"""

import argparse
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import reference_clients as clients
from lab import HOST, Fixture, bencode, check, listen, tracker
from test_utp import Relay, endpoint, listening, offline, typebt, verify_files

PROFILES = ("clean", "loss", "mtu")


@contextmanager
def qb(base, root, fixture, seed, target=None):
    base.mkdir()
    with tracker(target) as (url, records):
        meta = base / "fixture.torrent"
        meta.write_bytes(bencode({b"announce": url.encode(), b"info": fixture.info}))
        with endpoint() as udp, listen() as web:
            port = udp.getsockname()[1]
            args = clients.client_command("qbittorrent", base, root, meta, port,
                                          web.getsockname()[1])
            conf = base / "qBittorrent/config/qBittorrent.conf"
            key = "Session\\BTProtocol="
            check(key + "TCP" in conf.read_text(), "qBittorrent settings changed")
            conf.write_text(conf.read_text().replace(key + "TCP", key + "UTP"))
        with clients.process(args, base) as proc:
            def started():
                return any(r[b"info_hash"] == fixture.info_hash and int(r[b"port"]) == port and
                           (int(r[b"left"]) == 0) == seed for r in records)

            clients.wait_for(proc, started, "qBittorrent fixture announce")
            check(listening("udp", port), "qBittorrent has no UDP peer socket")
            # libtorrent may leave the TCP listener bound while rejecting
            # incoming TCP peers immediately in µTP-only mode.
            if listening("tcp", port):
                try:
                    with socket.create_connection((HOST, port), 1) as tcp:
                        check(not tcp.recv(1), "qBittorrent unexpectedly accepted TCP")
                except (ConnectionResetError, ConnectionRefusedError):
                    pass
            yield proc, port, records


def transfer(binary, direction, profile):
    fixture = Fixture()
    start = time.monotonic()
    label = binary.name if binary else "qBittorrent"
    print(f"{label} {direction} {profile}", flush=True)
    seed_dials = direction == "seed"
    with tempfile.TemporaryDirectory() as tmp, tracker() as (url, _), endpoint() as udp:
        base = Path(tmp)
        source, dest = base / "source", base / "empty"
        dest.mkdir()
        meta = fixture.write(source, url)
        target = udp.getsockname()[1]
        with ExitStack() as stack:
            if direction == "inbound":
                seed, port = stack.enter_context(typebt(binary, base, meta, source, True))
            else:
                listener, port, records = stack.enter_context(
                    qb(base / "listener", dest if seed_dials else source, fixture, not seed_dials))
                if seed_dials:
                    download = listener
                else:
                    seed = listener

            if direction in ("baseline", "inbound"):
                download, bound, records = stack.enter_context(
                    qb(base / "dialer", dest, fixture, False, target))
            else:
                child, bound = stack.enter_context(
                    typebt(binary, base, meta, source if seed_dials else dest, seed_dials, target))
                if seed_dials:
                    seed = child
                else:
                    download = child

            def done():
                check(seed.poll() is None, "seed exited")
                if direction == "download":
                    return download.poll() is not None
                check(download.poll() is None, "qBittorrent exited")
                return clients.completed(records)

            relay = Relay(udp, port, seed_dials, profile)
            try:
                relay.pump(done)
                if direction == "download":
                    check(download.returncode == 0, f"download exited {download.returncode}")
                check(relay.dialer == (HOST, bound), "unexpected dialer UDP endpoint")
                relay.verify(fixture)
            finally:
                print(" ", relay.summary(), flush=True)
        verify_files(dest, fixture)
    print(f"  verified {len(fixture.data)} bytes in {time.monotonic() - start:.2f}s", flush=True)


def main():
    offline()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", help="baseline or path to TypeBT")
    parser.add_argument("--profile", choices=PROFILES)
    parser.add_argument("--direction", choices=("seed", "download", "inbound"),
                        help="TypeBT dials as seed/download, or accepts qBittorrent as seed")
    args = parser.parse_args()
    binary = None if args.binary == "baseline" else Path(args.binary).resolve(strict=True)
    if not binary and args.direction:
        parser.error("--direction needs a TypeBT binary")
    directions = ("download", "seed", "inbound") if binary else ("baseline",)
    failures = 0
    for profile in ([args.profile] if args.profile else PROFILES):
        for direction in ([args.direction] if args.direction else directions):
            if not args.profile and profile == "mtu" and direction in ("download", "baseline"):
                print("SKIP qBittorrent sending under MTU cap (opt in with --profile mtu)")
                continue
            try:
                transfer(binary, direction, profile)
            except (OSError, EOFError, ValueError, subprocess.TimeoutExpired) as exc:
                print(f"  FAIL: {exc}", flush=True)
                failures += 1
    if failures:
        sys.exit(f"{failures} µTP cases failed")


if __name__ == "__main__":
    main()
