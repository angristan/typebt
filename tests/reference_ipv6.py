"""Direct TCP over ::1 in offline Dogrun: reference_ipv6.py build/typebt.

Only the dialer learns a peer address. Exercise both seeding directions
via peers6 and download from an explicit peer. There is no payload relay.
"""

import json
import os
import re
import select
import socket
import struct
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer

sys.path.insert(0, str(Path(__file__).resolve().parent))
import reference_clients as clients
from lab import Fixture, bencode, check, listen, parse_query

HOST = "::1"
BIND = "[::1]:0"


@contextmanager
def tracker(target):
    peers = b"" if target is None else socket.inet_pton(socket.AF_INET6, HOST) + struct.pack("!H", target)
    body = bencode({b"interval": 60, b"peers": b"", b"peers6": peers})
    records = []

    class Server(ThreadingHTTPServer):
        address_family = socket.AF_INET6
        daemon_threads = False
        server_bind = TCPServer.server_bind  # No reverse DNS.

    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        def log_message(self, *args):
            pass

        def do_GET(self):
            path, _, query = self.path.partition("?")
            if path != "/announce" or self.client_address[0] != HOST:
                self.send_error(400)
                return
            try:
                records.append(parse_query(query))
            except ValueError:
                self.send_error(400)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            try:
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True

    with Server((HOST, 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        try:
            yield f"http://[::1]:{server.server_address[1]}/announce", records
        finally:
            server.shutdown()
            thread.join()


@contextmanager
def qb(home, root, fixture, *, download=False, target=None, utp=False):
    home.mkdir()
    with tracker(target) as (url, records):
        meta = home / "fixture.torrent"
        meta.write_bytes(bencode({b"announce": url.encode(), b"info": fixture.info}))
        with socket.create_server((HOST, 0), family=socket.AF_INET6) as peer, listen() as web:
            port = peer.getsockname()[1]
            args = clients.client_command("qbittorrent", home, root, meta, port,
                                          web.getsockname()[1], peer_host=HOST, utp=utp)
        with clients.process(args, home) as proc:
            clients.wait_for(proc, lambda: records, "IPv6 tracker announce")
            first = records[0]
            check(first[b"info_hash"] == fixture.info_hash and int(first[b"port"]) == port
                  and first.get(b"event") == b"started", "unexpected initial announce")
            expected = len(fixture.data) if download else 0
            check(int(first[b"left"]) == expected, "wrong initial bytes left")
            yield proc, port, records
        check(proc.returncode == 0, f"qBittorrent exited {proc.returncode}")


def connections(port):
    # Linux prints IPv6 addresses as four native-endian words. A fast local
    # transfer may already be closing or in TIME_WAIT when sampled.
    words = struct.unpack("=4I", socket.inet_pton(socket.AF_INET6, HOST))
    addr = "".join(f"{word:08X}" for word in words) + ":"
    listener = addr + f"{port:04X}"
    for row in Path("/proc/net/tcp6").read_text().splitlines()[1:]:
        local, remote, state = row.split()[1:4]
        if state in ("01", "04", "05", "06", "08", "09", "0B") and listener in (local, remote):
            other = remote if local == listener else local
            if other.startswith(addr):
                yield int(other.split(":")[1], 16)


@contextmanager
def observe(port):
    # Keep tuples seen during the transfer too: a reset leaves no TIME_WAIT.
    prior = set(connections(port))
    stop = threading.Event()
    seen = set()

    def sample():
        while True:
            seen.update(connections(port))
            if stop.wait(0.01):
                break

    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(sample)
        try:
            yield seen
        finally:
            stop.set()
            worker.result()
    seen.update(connections(port))
    seen.difference_update(prior)


def seed_port(seed):
    check(select.select([seed.stdout], [], [], clients.LIMIT)[0], "seed startup timeout")
    line = os.read(seed.stdout.fileno(), 4096)
    match = re.match(rb"listening \[::1\]:(\d+)\n", line)
    check(match, "expected IPv6 seed listener")
    return int(match[1])


def recheck(binary, base, meta, dest, fixture, *, utp=False):
    data = clients.read_files(dest, fixture)
    check(data is not None, "missing or wrongly sized file")
    fixture.verify(data)
    with clients.process([binary, "verify", meta, dest, "--json"], base,
                         stdout=subprocess.PIPE) as verify:
        report = json.loads(verify.communicate(timeout=clients.LIMIT)[0])
        check(verify.returncode == 0 and report["bytes_read"] == report["verified_bytes"] == len(data),
              "TypeBT disk recheck failed")
    with qb(base / "recheck", dest, fixture, utp=utp):
        pass
    print(f"  {len(data)} bytes verified; fresh TypeBT and qBittorrent rechecks OK", flush=True)


def transfer(binary, mode):
    fixture = Fixture()
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        source, dest = base / "source", base / "empty"
        dest.mkdir()
        meta = fixture.write(source, "")
        meta.write_bytes(bencode({b"info": fixture.info}))
        home = base / "profile"
        bind = ["--listen", BIND, "--interface", "lo"]
        seeder = [binary, "seed", meta, source, *bind]

        def received():
            return clients.read_files(dest, fixture) == fixture.data

        if mode == "inbound":
            with clients.process(seeder, base, stdout=subprocess.PIPE) as seed:
                port = seed_port(seed)
                with observe(port) as dials, qb(home, dest, fixture, download=True, target=port) as (client, _, _):
                    clients.wait_for(client, received, "qBittorrent download")
                    check(seed.poll() is None, "TypeBT seed exited")
            check(seed.returncode == 0, "TypeBT seed shutdown failed")
            roles = "qBittorrent -> TypeBT"
        elif mode == "outbound":
            # The downloader receives an empty list. A separate tracker
            # gives only the seed the address it needs to make the dial.
            with qb(home, dest, fixture, download=True) as (client, port, _):
                with observe(port) as dials, tracker(port) as (url, records):
                    meta.write_bytes(bencode({b"announce": url.encode(), b"info": fixture.info}))
                    with clients.process([*seeder, "--announce"], base, stdout=subprocess.PIPE) as seed:
                        local = seed_port(seed)
                        clients.wait_for(seed, lambda: records, "TypeBT IPv6 tracker announce")
                        start = records[0]
                        check(start[b"info_hash"] == fixture.info_hash and int(start[b"port"]) == local
                              and start.get(b"event") == b"started" and start[b"left"] == b"0",
                              "wrong seed announce")
                        clients.wait_for(client, received, "outbound seeding")
                        check(seed.poll() is None, "TypeBT seed exited")
                    check(seed.returncode == 0, "TypeBT seed shutdown failed")
                check(not clients.completed(records), "seed announced completion")
            roles = "TypeBT -> qBittorrent"
        else:
            with qb(home, source, fixture) as (client, port, _), observe(port) as dials:
                maps = Path(f"/proc/{client.pid}/maps").read_text().splitlines()
                libs = {Path(line.split()[-1]).name for line in maps if "/libtorrent-rasterbar.so" in line}
                print(" ".join(sorted(libs)), flush=True)
                with clients.process([binary, "download", meta, dest, *bind,
                                      "--connect", f"[::1]:{port}"], base) as child:
                    check(child.wait(timeout=clients.LIMIT) == 0, "TypeBT download failed")
            roles = "TypeBT -> qBittorrent"
        check(len(dials) == 1, f"expected one new IPv6 TCP connection, got {dials}")
        dial = dials.pop()
        print(f"{mode}: dial {roles}: [::1]:{dial} -> [::1]:{port}", flush=True)
        recheck(binary, base, meta, dest, fixture)


if __name__ == "__main__":
    check(Path.cwd() == Path("/workspace") and socket.if_nameindex() == [(1, "lo")],
          "requires offline Dogrun with private loopback")
    binary = Path(sys.argv[1]).resolve(strict=True)
    with tempfile.TemporaryDirectory() as tmp:
        with clients.process(["qbittorrent-nox", "--version"], Path(tmp), stdout=subprocess.PIPE) as proc:
            print(proc.communicate(timeout=5)[0].decode().strip(), flush=True)
    for mode in ("download", "inbound", "outbound"):
        transfer(binary, mode)
