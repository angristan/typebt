"""Offline BEP 5 probe: tests/reference_dht.py baseline | build/typebt.

qBittorrent loads no torrent. Its only configured DHT bootstrap is a silent
local UDP socket. The publisher and reader talk directly to libtorrent.
Python sets ro=1 on every query. The candidate runs without a proxy: these
tests verify observable discovery, not the contents of its UDP packets.
"""
import argparse
import hashlib
import select
import socket
import struct
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import reference_clients as clients
from lab import HOST, Fixture, Leecher, Seeder, bencode, check, connect, listen
from reference_pex import compact, decode


@contextmanager
def udp(port=0):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind((HOST, port))
        yield sock


@contextmanager
def node(base):
    """Start a fresh torrent-free DHT node and require local bootstrap evidence."""
    home = base / "node"
    home.mkdir()
    with udp() as bootstrap:
        with listen() as web, listen() as peer, udp(peer.getsockname()[1]):
            port = peer.getsockname()[1]
            args = clients.client_command("qbittorrent", home, base, None, port,
                                          web.getsockname()[1])
            args = [arg for arg in args if arg and not arg.startswith(
                ("--save-path=", "--add-", "--skip-"))]
            conf = home / "qBittorrent/config/qBittorrent.conf"
            settings = conf.read_text()
            key = "Session\\DHTEnabled="
            check(key + "false" in settings, "reference defaults changed")
            address = f"{HOST}:{bootstrap.getsockname()[1]}"
            enabled = key + "true\nSession\\DHTBootstrapNodes=" + address
            conf.write_text(settings.replace(key + "false", enabled))
        with clients.process(args, home) as proc:
            check(select.select([bootstrap], [], [], 6)[0], "no local DHT bootstrap")
            raw, source = bootstrap.recvfrom(65535)
            query = decode(raw)
            check(source == (HOST, port) and query.get(b"y") == b"q",
                  "unexpected bootstrap packet or source")
            check(query.get(b"q") in (b"get_peers", b"find_node", b"ping"),
                  "unexpected bootstrap method")
            node_id = query[b"a"][b"id"]
            check(isinstance(node_id, bytes) and len(node_id) == 20, "bad bootstrap node ID")
            print(f"  local bootstrap={query[b'q'].decode()} from configured UDP port", flush=True)
            yield port, node_id
            check(proc.poll() is None, "reference node exited")


class Client:
    """One read-only BEP 43 identity and one UDP source port per client."""

    def __init__(self, sock, remote):
        self.sock = sock
        port, self.expected_id = remote
        self.remote = (HOST, port)
        self.node_id = hashlib.sha1(compact(sock.getsockname()[1])).digest()
        self.serial = 0

    def query(self, method, args, expected_error=None):
        self.serial += 1
        tx = struct.pack("!H", self.serial)
        fields = {b"id": self.node_id, **args}
        body = bencode({b"y": b"q", b"ro": 1, b"t": tx, b"q": method, b"a": fields})
        self.sock.sendto(body, self.remote)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            self.sock.settimeout(max(0.01, deadline - time.monotonic()))
            raw, sender = self.sock.recvfrom(65535)
            check(sender == self.remote, "unexpected UDP source")
            msg = decode(raw)
            if msg.get(b"y") == b"q":
                continue
            check(msg.get(b"t") == tx, "wrong transaction")
            if expected_error is not None:
                check(msg[b"y"] == b"e" and msg[b"e"][0] == expected_error,
                      f"expected KRPC error {expected_error}")
                return
            check(msg.get(b"y") == b"r", f"no successful {method!r} reply")
            answer = msg[b"r"]
            check(answer[b"id"] == self.expected_id, "DHT node identity changed")
            return answer
        raise TimeoutError("no correlated response")

    def lookup(self, digest):
        reply = self.query(b"get_peers", {b"info_hash": digest})
        token = reply.get(b"token")
        check(isinstance(token, bytes) and token, "missing opaque write token")
        nodes = reply.get(b"nodes", b"")
        check(isinstance(nodes, bytes) and len(nodes) % 26 == 0, "bad compact IPv4 node list")
        check(b"nodes" in reply or b"values" in reply, "incomplete get_peers reply")
        values = reply.get(b"values", [])
        check(isinstance(values, list), "invalid peer list")
        ports = []
        for value in values:
            check(isinstance(value, bytes) and len(value) == 6 and
                  value[:4] == socket.inet_aton(HOST), "unexpected compact peer")
            ports.append(int.from_bytes(value[4:], "big"))
        return token, ports

    def announce(self, digest, port, token, expected_error=None):
        self.query(b"announce_peer", {b"info_hash": digest, b"port": port, b"token": token},
                   expected_error)


def publish(publisher, reader, digest, port):
    token, peers = publisher.lookup(digest)
    check(not peers, "fixture already present before publish")
    changed = bytes([token[0] ^ 1]) + token[1:]
    publisher.announce(digest, port, changed, expected_error=203)
    check(not reader.lookup(digest)[1], "rejected announce published a peer")
    publisher.announce(digest, port, token)
    _, peers = reader.lookup(digest)
    check(peers == [port], "second client did not find exactly the advertised endpoint")
    print(f"  token={len(token)} bytes; mutated=203, empty; echoed=OK, one peer", flush=True)
    return peers[0]


def serve(listener, fixture):
    with listener.accept()[0] as peer:
        seeder = Seeder(fixture)
        seeder.serve(peer)
        check(seeder.uploaded == len(fixture.data), "incomplete transfer")


def fetch(port, fixture):
    # All callers first compare the discovered port with the known local listener.
    with connect(port) as peer:
        Leecher(fixture).download(peer)


def baseline(_base, remote, fixture, _binary):
    with listen() as seed, udp() as one, udp() as two:
        port = seed.getsockname()[1]
        check(one.getsockname()[1] != port, "need a distinct advertised TCP port")
        discovered = publish(Client(one, remote), Client(two, remote), fixture.info_hash, port)
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(serve, seed, fixture)
            fetch(discovered, fixture)
            future.result()


@contextmanager
def typebt(base, remote, fixture, binary, role):
    root, meta = base / "files", base / "fixture.torrent"
    root.mkdir()
    meta.write_bytes(bencode({b"info": fixture.info}))
    if role == "seed":
        directory = root / fixture.name
        directory.mkdir()
        for name, data in fixture.verify(fixture.data).items():
            (directory / name).write_bytes(data)
    args = [binary, role, meta, root, "--dht", f"{HOST}:{remote[0]}"]
    with clients.process(args, base, stdout=subprocess.PIPE) as proc:
        yield proc, clients.listening_port(proc.stdout), root


def candidate_seed(base, remote, fixture, binary):
    with udp() as observer:
        reader = Client(observer, remote)
        check(not reader.lookup(fixture.info_hash)[1], "unexpected preexisting peer")
        with typebt(base, remote, fixture, binary, "seed") as (proc, port, _):
            # Limit queries to one per second while the seeder verifies and announces.
            for _ in range(10):
                try:
                    proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    pass
                else:
                    raise RuntimeError("TypeBT seed exited before publication")
                _, peers = reader.lookup(fixture.info_hash)
                if peers:
                    check(peers == [port], "wrong TypeBT peer port")
                    fetch(peers[0], fixture)
                    return
            raise TimeoutError("TypeBT did not publish its listener to libtorrent")


def candidate_download(base, remote, fixture, binary):
    with listen() as seed, udp() as one, udp() as two:
        publish(Client(one, remote), Client(two, remote), fixture.info_hash, seed.getsockname()[1])
        with typebt(base, remote, fixture, binary, "download") as (proc, _, root):
            serve(seed, fixture)
            check(proc.wait(timeout=clients.LIMIT) == 0, "TypeBT download failed")
        data = clients.read_files(root, fixture)
        check(data is not None, "missing downloaded files")
        fixture.verify(data)


def main():
    check(Path.cwd() == Path("/workspace") and socket.if_nameindex() == [(1, "lo")],
          "requires offline Dogrun with private loopback")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", help="baseline or path to TypeBT")
    args = parser.parse_args()
    binary = None if args.binary == "baseline" else Path(args.binary).resolve(strict=True)
    fixture = Fixture()
    for test in ([candidate_seed, candidate_download] if binary else [baseline]):
        print(test.__name__, flush=True)
        with tempfile.TemporaryDirectory() as tmp, node(Path(tmp)) as remote:
            test(Path(tmp), remote, fixture, binary)
        print(f"  verified {len(fixture.data)} bytes", flush=True)


if __name__ == "__main__":
    main()
