"""Paced TypeBT CLI transfers with qBittorrent on isolated loopback."""

import argparse
import select
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import reference_clients as clients
from lab import BLOCK, HOST, PROTOCOL, Fixture, bencode, check, connect, listen, tracker
from reference_utp import qb
from test_utp import DATA, Relay, endpoint, offline, packet, verify_files

DEFAULT_RATE = 128  # KiB/s; the idle credit cap is one block at or below this rate.


@contextmanager
def tcp_peer(home, root, fixture, seed):
    with tracker() as (url, records):
        meta = home.with_suffix(".torrent")
        meta.write_bytes(bencode({b"announce": url.encode(), b"info": fixture.info}))
        with clients.reference("qbittorrent", home, root, meta, records, fixture, seed) as (proc, port):
            yield proc, port, records


def tcp_chunks(server, port, seed, done, timeout):
    deadline = time.monotonic() + timeout
    with server.accept()[0] as local, connect(port) as remote:
        sender = local if seed else remote
        while not done():
            check(time.monotonic() < deadline, "TCP relay deadline")
            for sock in select.select([local, remote], [], [], 0.1)[0]:
                chunk = sock.recv(65536)
                if not chunk:
                    return
                if sock is sender:
                    yield time.monotonic(), chunk
                (remote if sock is local else local).sendall(chunk)


class TimedRelay(Relay):
    def forward(self, raw, outgoing):
        kind, _, seq, _, body = packet(raw)
        if outgoing == self.seed_dials and kind == DATA and body:
            self.times.setdefault(seq, time.monotonic())
        super().forward(raw, outgoing)

    def chunks(self, done, fixture, bound, timeout):
        self.times = {}
        self.pump(done, timeout=timeout)
        check(self.dialer == (HOST, bound), "unexpected TypeBT UDP endpoint")
        self.verify(fixture)
        packets = self.streams[self.seed_dials]
        first = next(iter(packets))
        for i in range(len(packets)):
            seq = (first + i) & 65535
            if seq not in packets:
                break
            yield self.times[seq], packets[seq]


def pacing(chunks, fixture, rate):
    data = bytearray()
    times = []
    expected = set(fixture.requests())
    for when, chunk in chunks:
        data.extend(chunk)
        for piece, begin, payload in list(Relay.blocks(data))[len(times):]:
            key = piece, begin, len(payload)
            check(key in expected and fixture.pieces[piece][begin:begin + len(payload)] == payload,
                  f"unexpected PIECE {key}")
            expected.remove(key)
            times.append((when, len(payload)))
    check(data.startswith(PROTOCOL) and data[28:48] == fixture.info_hash, "wrong seed handshake")
    check(not expected, f"missing blocks {expected}")
    # Allow one full block of credit and another in flight between admission
    # and observation. Test the latter half separately to exclude a slow start.
    for window in (times, times[len(times) // 2:]):
        elapsed = window[-1][0] - window[0][0]
        minimum = (sum(n for _, n in window) - 2 * BLOCK) / (rate * 1024)
        print(f"  {len(window)} blocks: {elapsed:.3f}s (minimum {minimum:.3f}s)", flush=True)
        check(elapsed >= minimum, "payload exceeded limit")


def transfer(binary, seed, utp, rate):
    fixture = Fixture()
    timeout = 40 + len(fixture.data) / (rate * 1024)
    mode = "seed" if seed else "download"
    flag = "--upload-kib-s" if seed else "--download-kib-s"
    print(f"{mode} {'µTP' if utp else 'TCP'} {rate} KiB/s", flush=True)
    with tempfile.TemporaryDirectory() as tmp, tracker() as (url, _):
        base = Path(tmp)
        source, dest = base / "source", base / "empty"
        dest.mkdir()
        meta = fixture.write(source, url)
        peer = qb if utp else tcp_peer
        with peer(base / "profile", dest if seed else source, fixture, not seed) as (client, port, records), \
                endpoint() if utp else listen() as server:
            args = [binary, mode, meta, source if seed else dest, flag, str(rate),
                    "--listen", HOST + ":0", "--connect", f"{HOST}:{server.getsockname()[1]}"]
            if utp:
                args.append("--utp")
            with clients.process(args, base, stdout=subprocess.PIPE) as child:
                bound = clients.listening_port(child.stdout)

                def done():
                    check(client.poll() is None, "qBittorrent exited")
                    if seed:
                        check(child.poll() is None, "TypeBT seed exited")
                        return clients.completed(records)
                    return child.poll() is not None

                if utp:
                    relay = TimedRelay(server, port, seed, "clean")
                    pacing(relay.chunks(done, fixture, bound, timeout), fixture, rate)
                else:
                    pacing(tcp_chunks(server, port, seed, done, timeout), fixture, rate)
                clients.wait_for(client, done, "completion")
                if not seed:
                    check(child.returncode == 0, "TypeBT download failed")
        verify_files(dest, fixture)
        with tcp_peer(base / "recheck", dest, fixture, True):
            print(f"  verified {len(fixture.data)} bytes; fresh qBittorrent recheck OK", flush=True)


if __name__ == "__main__":
    offline()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--kib-s", type=int, default=DEFAULT_RATE)
    parser.add_argument("--transport", choices=("tcp", "utp"))
    parser.add_argument("--mode", choices=("seed", "download"))
    args = parser.parse_args()
    if not 1 <= args.kib_s <= DEFAULT_RATE:
        parser.error(f"require 1..{DEFAULT_RATE} KiB/s")
    binary = args.binary.resolve(strict=True)
    for utp in (False, True):
        if args.transport and (args.transport == "utp") != utp:
            continue
        for seed in (False, True):
            if not args.mode or (args.mode == "seed") == seed:
                transfer(binary, seed, utp, args.kib_s)
