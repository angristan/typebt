"""IPv6 µTP in offline Dogrun: reference_ipv6_utp.py build/typebt.

Only the dialer learns the UDP relay address. Check the real endpoints,
both handshakes and every PIECE byte. Exercise loss in all three roles
and change the UDP ceiling during a TypeBT upload.
"""

import argparse
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import reference_clients as clients
from lab import Fixture, bencode, check
from reference_ipv6 import BIND, HOST, qb, recheck, seed_port
from reference_utp_path import PathRelay
from test_utp import Relay, endpoint, offline

PROFILES = ("clean", "loss", "path", "path-loss")


def transfer(binary, mode, profile):
    changing = profile in ("path", "path-loss")
    fixture = Fixture(single=changing)
    download = mode == "download"
    inbound = mode == "inbound"
    print(f"{mode}: IPv6 µTP via UDP relay, {profile}", flush=True)
    with tempfile.TemporaryDirectory() as tmp, endpoint(HOST) as udp:
        base = Path(tmp)
        source, dest = base / "source", base / "empty"
        dest.mkdir()
        meta = fixture.write(source, "")
        meta.write_bytes(bencode({b"info": fixture.info}))
        port = udp.getsockname()[1]
        args = [binary, "download" if download else "seed", meta, dest if download else source,
                "--utp", "--interface", "lo", "--listen", BIND]
        if not inbound:
            args.extend(["--connect", f"[::1]:{port}"])
        # The relay can queue the initial SYN until both ports are known.
        with (qb(base / "profile", source if download else dest, fixture, download=not download,
                 target=port if inbound else None, utp=True) as (client, remote, records),
              clients.process(args, base, stdout=subprocess.PIPE) as child):
            local = seed_port(child)
            dialer, listener = (remote, local) if inbound else (local, remote)
            check(dialer != listener, "identical µTP endpoints")
            if changing:
                relay = PathRelay(udp, listener, len(fixture.data), profile == "path-loss")
            else:
                relay = Relay(udp, listener, mode == "outbound", profile)

            def done():
                check(client.poll() is None, "qBittorrent exited during transfer")
                if download:
                    return child.poll() is not None
                check(child.poll() is None, "TypeBT seed exited during transfer")
                return clients.completed(records)

            roles = "qBittorrent -> TypeBT" if inbound else "TypeBT -> qBittorrent"
            try:
                relay.pump(done)
                if download:
                    check(child.returncode == 0, f"TypeBT download exited {child.returncode}")
                check(relay.dialer == (HOST, dialer), "unexpected IPv6 UDP dialer")
                relay.verify(fixture)
            finally:
                print(f"  dial {roles}: [::1]:{dialer} -> relay [::1]:{port} -> [::1]:{listener}",
                      relay.summary(), flush=True)
                if changing:
                    relay.report()
        check(child.returncode == 0, "TypeBT shutdown failed")
        recheck(binary, base, meta, dest, fixture, utp=True)


if __name__ == "__main__":
    offline()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--profile", choices=PROFILES)
    args = parser.parse_args()
    binary = args.binary.resolve(strict=True)
    for profile in (args.profile,) if args.profile else PROFILES:
        modes = ("outbound",) if profile.startswith("path") else ("download", "inbound", "outbound")
        for mode in modes:
            transfer(binary, mode, profile)
