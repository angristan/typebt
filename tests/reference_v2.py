"""Offline BEP 52 and hybrid interoperability against qBittorrent/libtorrent.

dogrun --no-cache --packages qbittorrent-nox,python3 -- \\
    python3 -I -B tests/reference_v2.py build/typebt
"""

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
import v2_vectors as v2
from lab import HOST, PROTOCOL, SEED_ID, Leecher, Wire, check, connect, listen, tracker
from test_utp import endpoint

WIDTH, BLOCK = v2.WIDTH, v2.BLOCK


class Torrent:
    def __init__(self, hybrid, single):
        self.label = ("hybrid" if hybrid else "v2") + (" single" if single else " multi")
        layout = [([b"demo"], 2 * WIDTH + 7)] if single else [
            ([b"a"], WIDTH + BLOCK + 13),
            ([b"dir", b"b"], WIDTH - 17),
            ([b"z"], BLOCK + 7),
        ]
        files = [(path, hashlib.shake_256(b"/".join(path)).digest(size)) for path, size in layout]
        self.meta = v2.fixture(files, hybrid=hybrid)
        info = self.meta[b"info"]
        if single and hybrid:
            del info[b"files"]
            info[b"length"] = len(files[0][1])
        encoded = v2.encode(info)
        self.info_hash = v2.digest(encoded)[:20]
        self.ids = {self.info_hash: "v2"}
        if hybrid:
            self.info_hash = hashlib.sha1(encoded).digest()
            self.ids[self.info_hash] = "v1"

        self.files = {}
        self.spans = []
        stream = bytearray()
        for parts, content in files:
            stream.extend(bytes(-len(stream) % WIDTH))
            path = Path(*(p.decode() for p in parts))
            self.files[path if single else "demo" / path] = content
            self.spans.append((len(stream), len(content)))
            stream.extend(content)
        self.data = bytes(stream)
        self.size = sum(map(len, self.files.values()))
        count = (len(stream) + WIDTH - 1) // WIDTH
        self.bitfield = (((1 << count) - 1) << (-count % 8)).to_bytes((count + 7) // 8, "big")

    def requests(self):
        for start in range(0, len(self.data), BLOCK):
            yield *divmod(start, WIDTH), min(BLOCK, len(self.data) - start)

    def verify(self, data):
        check(data == self.data, "wrong wire payload or alignment padding")
        return self.files

    def write(self, root):
        for path, content in self.files.items():
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_bytes(content)

    def verify_disk(self, root):
        for path, content in self.files.items():
            actual = root / path
            check(actual.is_file() and not actual.is_symlink(), f"missing regular file {path}")
            check(actual.read_bytes() == content, f"wrong content or length: {path}")
        check(not (root / "demo/.pad").exists(), "unexpected physical padding files")


def verify_announces(torrent, records, port, *, recheck=False):
    """Check all identities, including late stopped events from process shutdown."""
    events = []
    started = False
    for record in records:
        identity = torrent.ids.get(record.get(b"info_hash"))
        check(identity, "missing or unknown tracker identity")
        check(record.get(b"port") == str(port).encode(), "unexpected tracker port")
        event = record.get(b"event", b"regular")
        if event == b"started":
            started = True
        if event == b"completed" or (recheck and event == b"started"):
            check(record.get(b"left") == b"0", "incomplete tracker report")
        events.append(f"{identity}:{event.decode('ascii')}")
    check(started, "missing started announce")
    return ",".join(events)


@contextmanager
def qb(base, torrent, root, seed, *, utp=False, ca=None):
    home = base / "profile"
    home.mkdir()
    with tracker() as (url, records):
        meta = base / "demo.torrent"
        meta.write_bytes(v2.encode({**torrent.meta, b"announce": url.encode()}))
        with (endpoint() if utp else listen()) as peer, listen() as control:
            port = peer.getsockname()[1]
            args = clients.client_command("qbittorrent", home, root, meta, port,
                                          control.getsockname()[1], utp=utp)
        with clients.process(args, home, ca=ca) as proc:
            def started():
                for r in records:
                    check(r[b"info_hash"] in torrent.ids, "unknown tracker identity")
                    check(int(r[b"port"]) == port, "wrong qBittorrent port")
                    if r.get(b"event") == b"started":
                        check((int(r[b"left"]) == 0) == seed, f"unexpected left={r[b'left']!r}")
                        return True
                return False

            clients.wait_for(proc, started, "qBittorrent initial verification and announce")
            yield proc, port, meta, records
        check(proc.returncode == 0, f"qBittorrent exited {proc.returncode}")
    verify_announces(torrent, records, port, recheck=seed)
    announced = {torrent.ids[r[b"info_hash"]] for r in records}
    print("  announced=" + ",".join(sorted(announced)), end="", flush=True)


def python_seed(sock, torrent):
    wire = Wire(sock, clients.LIMIT)
    wire.handshake(torrent.info_hash, SEED_ID, True)
    wire.message(b"\x05" + torrent.bitfield)
    covered = bytearray(len(torrent.data))
    while not all(all(covered[start:start + size]) for start, size in torrent.spans):
        msg = wire.receive()
        if msg == b"\x02":
            wire.message(b"\x01")
        elif msg[0] in (4, 5):
            continue
        else:
            check(len(msg) == 13 and msg[0] == 6, f"unexpected peer message {msg[0]}")
            piece, begin, size = struct.unpack("!III", msg[1:])
            start = piece * WIDTH + begin
            check(0 < size <= BLOCK and begin + size <= WIDTH and
                  start + size <= len(torrent.data), f"invalid request {piece}:{begin}+{size}")
            wire.message(b"\x07" + msg[1:9] + torrent.data[start:start + size])
            covered[start:start + size] = b"\1" * size


def observe(listener, port, torrent, seed, child, records):
    """Forward unmodified TCP bytes; validate both handshakes and delivered blocks."""
    deadline = time.monotonic() + clients.LIMIT
    covered = bytearray(len(torrent.data))
    transferred = 0
    upgrade = False
    negotiated = None
    with listener.accept()[0] as local, connect(port) as remote:
        sender = local if seed else remote
        buffers = {local: bytearray(), remote: bytearray()}
        handshakes = set()
        while True:
            if seed and clients.completed(records):
                break
            if time.monotonic() >= deadline:
                raise TimeoutError(f"peer transfer stalled after {transferred} block bytes")
            ready, _, _ = select.select([local, remote], [], [], 0.1)
            if not ready and child.poll() is not None:
                break
            for sock in ready:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buf = buffers[sock]
                buf.extend(chunk)
                if sock not in handshakes and len(buf) >= 68:
                    check(buf[:20] == PROTOCOL, "expected plaintext BitTorrent handshake")
                    identity = bytes(buf[28:48])
                    check(identity in torrent.ids, "unknown TCP ID")
                    if sock is local:
                        check(identity == torrent.info_hash, "wrong initial swarm")
                        upgrade = bool(buf[27] & 16 and torrent.ids[identity] == "v1")
                    else:
                        check(identity == torrent.info_hash or (upgrade and torrent.ids[identity] == "v2"),
                              "unoffered swarm upgrade")
                        negotiated = torrent.ids[identity]
                    handshakes.add(sock)
                    del buf[:68]
                while sock in handshakes and len(buf) >= 4:
                    length = int.from_bytes(buf[:4], "big")
                    check(length <= 65536, "oversized message")
                    if len(buf) < 4 + length:
                        break
                    msg = buf[4:4 + length]
                    del buf[:4 + length]
                    if msg[:1] != b"\x07":
                        continue
                    check(sock is sender and 9 < length <= 9 + BLOCK, "unexpected PIECE")
                    index, begin = struct.unpack("!II", msg[1:9])
                    start = index * WIDTH + begin
                    end = start + length - 9
                    check(begin + length - 9 <= WIDTH and torrent.data[start:end] == msg[9:],
                          f"wrong wire data at {index}:{begin}+{length - 9}")
                    covered[start:end] = b"\1" * (length - 9)
                    transferred += length - 9
                (remote if sock is local else local).sendall(chunk)
            else:
                continue
            break
    check(len(handshakes) == 2, "missing handshake")
    print(f"  negotiated={negotiated}", end="", flush=True)
    for start, size in torrent.spans:
        check(all(covered[start:start + size]), f"missing payload in [{start}, {start + size})")
    return transferred


def baseline(torrent, seed, port, proc, records):
    # Exercise exactly the same TCP observer as the CLI on an independent peer.
    with listen() as listener, ThreadPoolExecutor(1) as pool:
        future = pool.submit(observe, listener, port, torrent, seed, proc, records)
        with connect(listener.getsockname()[1]) as sock:
            if seed:
                python_seed(sock, torrent)
                clients.wait_for(proc, lambda: clients.completed(records), "libtorrent completion")
                # The relay also exits on completed. Keep this socket alive until
                # it stops forwarding late HAVE messages. Closing with unread
                # data can issue a reset while its select() is still in flight.
                return future.result()
            Leecher(torrent).download(sock, timeout=clients.LIMIT)
        return future.result()


def typebt(binary, role, base, meta, root, port, torrent, proc, records):
    seed = role == "seed"
    with listen() as listener:
        args = [binary, role, meta, root]
        if seed:
            args.extend(["--listen", HOST + ":0"])
        args.extend(["--connect", f"{HOST}:{listener.getsockname()[1]}"])
        with clients.process(args, base, stdout=subprocess.PIPE) as child:
            try:
                if seed:
                    clients.listening_port(child.stdout)
                transferred = observe(listener, port, torrent, seed, child, records)
                if seed:
                    clients.wait_for(proc, lambda: clients.completed(records), "libtorrent completion")
                    check(child.poll() is None, "seeder exited prematurely")
                else:
                    check(child.wait(timeout=clients.LIMIT) == 0, "download failed")
                return transferred
            except (OSError, EOFError, ValueError, subprocess.TimeoutExpired) as exc:
                raise ValueError(f"{role} status={child.poll()}: {exc}") from exc


def run(torrent, seed, binary):
    start = time.monotonic()
    role = "seed" if seed else "download"
    name = binary.name if binary else "Python"
    print(f"{name} {role} {torrent.label} tcp={torrent.ids[torrent.info_hash]}:"
          f"{torrent.info_hash.hex()}", end="", flush=True)
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        source, dest = base / "source", base / "empty"
        dest.mkdir()
        torrent.write(source)
        with qb(base, torrent, dest if seed else source, not seed) as (proc, port, meta, records):
            if binary:
                transferred = typebt(binary, role, base, meta, source if seed else dest,
                                     port, torrent, proc, records)
            else:
                transferred = baseline(torrent, seed, port, proc, records)
        if binary or seed:
            torrent.verify_disk(dest)
            # Require a fresh libtorrent session to hash the downloaded files from disk.
            recheck = base / "recheck"
            recheck.mkdir()
            with qb(recheck, torrent, dest, True):
                pass
            torrent.verify_disk(dest)
    print(f"  verified={torrent.size} wire={transferred} {time.monotonic() - start:.2f}s", flush=True)


def main():
    check(Path.cwd() == Path("/workspace") and socket.if_nameindex() == [(1, "lo")],
          "requires offline Dogrun with private loopback")
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    binary = Path(sys.argv[1]).resolve()
    failures = []
    for executable in (None, binary):
        if executable and not executable.is_file():
            failures.append(f"{binary} missing; only Python baseline attempted")
            break
        for hybrid in (False, True):
            for single in (True, False):
                for seed in (True, False):
                    try:
                        run(Torrent(hybrid, single), seed, executable)
                    except (OSError, EOFError, ValueError, KeyError) as error:
                        failures.append(f"{type(error).__name__}: {error}")
                        print(f"  FAIL {failures[-1]}", flush=True)
    if failures:
        sys.exit(f"{len(failures)} failures: " + "; ".join(failures))


if __name__ == "__main__":
    main()
