"""Loopback BEP 9 interoperability. Run in offline Dogrun with qBittorrent.

Fetch from qBittorrent, then resolve the same magnet in a fresh qBittorrent
profile against a second qBittorrent instance (or TypeBT with --serve).

python3 -I -B tests/reference_magnet.py build/typebt
python3 -I -B tests/reference_magnet.py build/typebt --serve
"""

import argparse
import hashlib
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import reference_clients as clients
from lab import BLOCK, HOST, bencode, check, tracker


class PublicTorrent:
    """Cross two metadata block boundaries using actual piece hashes."""

    def __init__(self, large):
        self.name = "large.bin" if large else "small.bin"
        size = (1640 if large else 4) * BLOCK + 37
        self.payload = hashlib.shake_256(self.name.encode()).digest(size)
        pieces = b"".join(hashlib.sha1(self.payload[i:i + BLOCK]).digest()
                          for i in range(0, size, BLOCK))
        self.info = bencode({b"length": size, b"name": self.name.encode(),
                             b"piece length": BLOCK, b"pieces": pieces})
        self.info_hash = hashlib.sha1(self.info).digest()
        self.uri = "magnet:?xt=urn:btih:" + self.info_hash.hex()
        self.blocks = (len(self.info) + BLOCK - 1) // BLOCK
        check(self.blocks == (3 if large else 1), "fixture metadata block count")

    def write(self, base, url):
        source = base / "source"
        source.mkdir()
        (source / self.name).write_bytes(self.payload)
        meta = base / "seed.torrent"
        meta.write_bytes(b"d8:announce" + bencode(url.encode()) + b"4:info" + self.info + b"e")
        return source, meta


def fetch(binary, base, torrent, source, meta, records):
    with clients.reference("qbittorrent", base / "seed-profile", source, meta,
                           records, torrent, True) as (peer, port):
        home = base / "receiver"
        home.mkdir()
        result = subprocess.run(
            [binary, "magnet", "-", "--connect", f"{HOST}:{port}"],
            cwd=home, env={"HOME": str(home), "TMPDIR": str(home), "PATH": os.environ["PATH"]},
            input=(torrent.uri + "\n").encode(), capture_output=True, timeout=clients.LIMIT,
        )
        check(peer.poll() is None, "reference seed exited")
        check(result.returncode == 0, f"magnet exited {result.returncode}: {result.stderr[:160]!r}")
        check(not result.stderr, "unexpected magnet stderr")
        check(result.stdout.startswith(b"d4:info") and result.stdout.endswith(b"e"),
              "expected a binary info-only torrent")
        raw = result.stdout[7:-1]
        check(hashlib.sha1(raw).digest() == torrent.info_hash, "wrong SHA-1 of returned raw info")
        check(raw == torrent.info, "returned info dictionary differs")


def receive_magnet(base, torrent, port):
    # This profile receives only a BTIH and an isolated compact tracker URL.
    dest = base / "empty"
    dest.mkdir()
    profile = base / "magnet-profile"
    with tracker(port) as (url, records):
        uri = torrent.uri + "&tr=" + quote(url, safe="")
        with clients.reference("qbittorrent", profile, dest, uri,
                               records, torrent, False) as (peer, _):
            def saved_metadata():
                for path in profile.rglob(torrent.info_hash.hex() + ".torrent"):
                    if b"4:info" + torrent.info in path.read_bytes():
                        return True
                return False

            clients.wait_for(peer, saved_metadata, "qBittorrent to save the exact raw info")
            # With small magnets, libtorrent can finish without a distinct
            # completed announce. Verify data here and require another fresh
            # profile to rehash it with no seed advertised to that profile.
            payload = dest / torrent.name

            def received():
                return (payload.is_file() and not payload.is_symlink() and
                        payload.stat().st_size == len(torrent.payload) and
                        payload.read_bytes() == torrent.payload)

            clients.wait_for(peer, received, "verified magnet payload")
        check(received(), "wrong downloaded payload after shutdown")
        events = [r.get(b"event", b"regular").decode("ascii") for r in records]
        print(f" tracker={','.join(events)}", end="", flush=True)
    with tracker() as (url, records):
        meta = base / "recheck.torrent"
        meta.write_bytes(b"d8:announce" + bencode(url.encode()) + b"4:info" + torrent.info + b"e")
        with clients.reference("qbittorrent", base / "recheck-profile", dest, meta,
                               records, torrent, True):
            check(any(r[b"info_hash"] == torrent.info_hash and r.get(b"left") == b"0"
                      and r.get(b"event") == b"started" for r in records),
                  "fresh libtorrent profile did not recheck the complete file")
        print(" recheck=ok", end="", flush=True)


def serve(binary, base, torrent, source, meta, _records):
    with clients.process([binary, "seed", meta, source, "--listen", HOST + ":0"],
                         base, stdout=subprocess.PIPE) as child:
        port = clients.listening_port(child.stdout)
        receive_magnet(base, torrent, port)
        check(child.poll() is None, "TypeBT seed exited")


def baseline(_binary, base, torrent, source, meta, records):
    with clients.reference("qbittorrent", base / "seed-profile", source, meta,
                           records, torrent, True) as (_, port):
        receive_magnet(base, torrent, port)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--serve", action="store_true", help="use TypeBT as the seed for the reverse test")
    args = parser.parse_args()
    check(Path.cwd() == Path("/workspace") and socket.if_nameindex() == [(1, "lo")],
          "requires offline Dogrun with private loopback")
    binary = args.binary.resolve(strict=True)
    failed = 0
    for large in (False, True):
        torrent = PublicTorrent(large)
        for test in ([fetch, serve] if args.serve else [fetch, baseline]):
            start = time.monotonic()
            print(f"{test.__name__} {torrent.info_hash.hex()} info={len(torrent.info)} "
                  f"blocks={torrent.blocks}", end="", flush=True)
            try:
                with tempfile.TemporaryDirectory() as tmp, tracker() as (url, records):
                    base = Path(tmp)
                    source, meta = torrent.write(base, url)
                    test(binary, base, torrent, source, meta, records)
                print(f" OK {time.monotonic() - start:.2f}s", flush=True)
            except (OSError, EOFError, ValueError, subprocess.TimeoutExpired) as exc:
                print(f" FAIL {exc}", flush=True)
                failed += 1
    if failed:
        sys.exit(f"{failed} magnet cases failed")


if __name__ == "__main__":
    main()
