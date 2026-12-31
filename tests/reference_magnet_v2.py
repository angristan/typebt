"""Real, isolated BEP 9 and BEP 52 metadata exchange with qBittorrent."""
import hashlib
import select
import socket
import struct
import subprocess
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import reference_clients as clients
from lab import HOST, check, listen, tracker
from reference_v2 import BLOCK, WIDTH, Torrent, qb
from v2_proof import response, tree
from v2_vectors import encode


def uri(torrent):
    raw = encode(torrent.meta[b"info"])
    link = "magnet:?xt=urn:btmh:1220" + hashlib.sha256(raw).hexdigest()
    if b"pieces" in torrent.meta[b"info"]:
        link += "&xt=urn:btih:" + hashlib.sha1(raw).hexdigest()
    return link


HASH = struct.Struct("!B32sIIII")
REQUEST, HASHES, REJECT = 21, 22, 23


class Trace:
    """Aggregate verified evidence. Each exchange logs session, root prefix,
    base layer/index/length/proof depth, and body size or reject.
    """

    def __init__(self, torrent):
        self.torrent = torrent
        self.info = encode(torrent.meta[b"info"])
        self.trees = {}
        for data in torrent.files.values():
            if data:
                rows = tree(data)
                self.trees[rows[-1][0]] = rows
        self.layers = {root: set() for root in torrent.meta[b"piece layers"]}
        self.last_pending = 0
        self.sessions = []
        self.metadata = set()
        self.payload = set()
        self.covered = bytearray(len(torrent.data))
        self.exchanges = []
        self.requests = self.proofs = self.rejects = self.abandoned = 0

    def summary(self):
        return (f"tcp={','.join(self.sessions)} metadata={','.join(sorted(self.metadata))}"
                f" payload={','.join(sorted(self.payload))} requests={self.requests}"
                f" proofs={self.proofs} rejects={self.rejects} abandoned={self.abandoned}"
                f" exchanges={','.join(self.exchanges)}")

    def payload_complete(self):
        # File-alignment gaps need not travel over the wire.
        return all(all(self.covered[start:start + size]) for start, size in self.torrent.spans)

    def verify(self, fetching):
        check(self.metadata, f"missing metadata: {self.summary()}")
        check(self.requests == self.proofs + self.rejects + self.abandoned,
              "unaccounted hash requests")
        check(not self.last_pending, "unanswered hash request at end of transfer")
        if not fetching:
            check(self.payload, f"missing payload: {self.summary()}")
            check(self.payload_complete(), "incomplete wire payload")
        if fetching or len(self.torrent.ids) == 1:
            for root, covered in self.layers.items():
                expected = len(self.torrent.meta[b"piece layers"][root]) // 32
                check(len(covered) == expected, f"incomplete piece layer {root.hex()[:8]}")


class Session:
    def __init__(self, trace):
        self.trace = trace
        self.buffers = {False: bytearray(), True: bytearray()}
        self.identities = {}
        self.offered = False
        self.pending = Counter()

    def feed(self, from_seed, chunk):
        buf = self.buffers[from_seed]
        buf.extend(chunk)
        if from_seed not in self.identities:
            if len(buf) < 68:
                return
            identity = self.trace.torrent.ids.get(bytes(buf[28:48]))
            check(buf[:20] == clients.PROTOCOL and identity, "bad handshake")
            self.identities[from_seed] = identity
            if from_seed:
                initial = self.identities.get(False)
                check(initial == identity or (self.offered and identity == "v2"), "unoffered upgrade")
                self.trace.sessions.append(initial + "→" + identity)
            else:
                self.offered = identity == "v1" and bool(buf[27] & 16)
            del buf[:68]
        while len(buf) >= 4:
            length = int.from_bytes(buf[:4], "big")
            check(length <= 65536, "oversize frame")
            if len(buf) < 4 + length:
                return
            msg = bytes(buf[4:4 + length])
            del buf[:4 + length]
            if msg:
                self.message(from_seed, msg)

    def message(self, from_seed, msg):
        trace = self.trace
        identity = self.identities.get(True)
        if msg[0] in (REQUEST, HASHES, REJECT):
            check(identity == "v2", "hash exchange outside v2 session")
            self.hash_message(from_seed, msg)
        elif from_seed and msg[0] == 20:
            check(len(msg) >= 2, "truncated extension message")
            if msg[1] and msg.endswith(trace.info):
                trace.metadata.add(identity)
        elif from_seed and msg[0] == 7:
            check(9 < len(msg) <= 9 + BLOCK, "bad piece length")
            index, begin = struct.unpack("!II", msg[1:9])
            start = index * WIDTH + begin
            end = start + len(msg) - 9
            check(begin + len(msg) - 9 <= WIDTH and
                  trace.torrent.data[start:end] == msg[9:], "wrong wire payload")
            trace.payload.add(identity)
            trace.covered[start:end] = b"\1" * (end - start)

    def hash_message(self, from_seed, msg):
        check(len(msg) >= HASH.size, "short hash header")
        kind, root, base, index, length, proof = HASH.unpack_from(msg)
        trace = self.trace
        key = (root, base, index, length, proof)
        label = f"#{len(trace.sessions)}:{root.hex()[:8]}:{base}/{index}/{length}/{proof}"
        if kind != HASHES:
            check(len(msg) == HASH.size, "unexpected request/reject body")
        if kind == REQUEST:
            rows = trace.trees.get(root)
            check(rows is not None, f"unknown file root {label}")
            check(base < len(rows) - 1 and proof < len(rows) - 1 - base,
                  f"invalid layer or proof depth {label}")
            check(2 <= length <= 512 and length & (length - 1) == 0 and
                  index % length == 0 and index + length <= len(rows[base]),
                  f"invalid hash range {label}")
            self.pending[from_seed, key] += 1
            trace.requests += 1
            return
        request = (not from_seed, key)
        check(self.pending[request] > 0, f"unmatched hash reply {label}")
        if kind == HASHES:
            expected = response(trace.trees[root], base, index, length, proof)
            check(len(msg) == len(expected), f"hash body length {len(msg) - HASH.size} "
                  f"expected {len(expected) - HASH.size} for {label}")
            check(msg == expected, f"bad hash or proof sibling {label}")
            if from_seed and BLOCK << base == WIDTH and root in trace.layers:
                # A layer may arrive in batches. Exclude padding and proof siblings.
                count = len(trace.torrent.meta[b"piece layers"][root]) // 32
                trace.layers[root].update(range(index, min(index + length, count)))
            trace.proofs += 1
            trace.exchanges.append(f"{label}={len(msg) - HASH.size}B")
        else:
            trace.rejects += 1
            trace.exchanges.append(f"{label}=reject")
        self.pending[request] -= 1

    def close(self):
        for buf in self.buffers.values():
            check(len(buf) < 5 or buf[4] not in (REQUEST, HASHES, REJECT), "truncated hash frame")
        self.trace.last_pending = sum(self.pending.values())
        self.trace.abandoned += self.trace.last_pending
        self.pending.clear()


def observe(peer, port, trace, deadline, finished=None):
    """Relay one connection unchanged. qBittorrent may reconnect after BEP 9."""
    session = Session(trace)
    with peer.accept()[0] as raw, socket.create_connection((HOST, port), 3) as seed:
        raw.settimeout(3)
        while time.monotonic() < deadline:
            ready, _, _ = select.select([raw, seed], [], [], 0.1)
            if not ready and finished and finished():
                session.close()
                return
            for sock in ready:
                chunk = sock.recv(65536)
                if not chunk:
                    session.close()
                    return
                session.feed(sock is seed, chunk)
                (seed if sock is raw else raw).sendall(chunk)
    raise TimeoutError(f"relay deadline: {trace.summary()}")


def fetch(binary, base, torrent, source):
    trace = Trace(torrent)
    with qb(base, torrent, source, True) as (peer, port, _meta, records), listen() as bridge:
        args = [binary, "magnet", "-", "--connect", f"{HOST}:{bridge.getsockname()[1]}"]
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(subprocess.run, args, input=uri(torrent).encode(), cwd=base,
                                 capture_output=True, timeout=clients.LIMIT)
            deadline = time.monotonic() + clients.LIMIT
            while not future.done() and time.monotonic() < deadline:
                if select.select([bridge], [], [], 0.05)[0]:
                    observe(bridge, port, trace, deadline)
            result = future.result()
        check(peer.poll() is None, "reference seed exited")
        check(result.returncode == 0, f"magnet exited {result.returncode}: {result.stderr[:160]!r}")
        check(result.stdout == encode(torrent.meta), "wrong info bytes or piece layers")
        print("  " + trace.summary(), end="", flush=True)
        trace.verify(fetching=True)
    verify_announces(torrent, records, port, recheck=True)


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


def received(trace, dest):
    if not trace.payload_complete():
        return False
    try:
        trace.torrent.verify_disk(dest)
    except (FileNotFoundError, ValueError):
        # qBittorrent may still be writing or renaming its partial files.
        return False
    return True


def serve(binary, base, torrent, source):
    path = base / "demo.torrent"
    path.write_bytes(encode(torrent.meta))
    profile, dest = base / "profile", base / "received"
    dest.mkdir()
    with clients.process([binary, "seed", path, source], base, stdout=subprocess.PIPE) as seed:
        port = clients.listening_port(seed.stdout)
        with listen() as bridge, tracker(bridge.getsockname()[1]) as (url, records):
            magnet = uri(torrent) + "&tr=" + quote(url, safe="")
            with listen() as peer, listen() as control:
                peer_port = peer.getsockname()[1]
                args = clients.client_command("qbittorrent", profile, dest, magnet,
                                              peer_port, control.getsockname()[1])
            with clients.process(args, profile) as proc:
                trace = Trace(torrent)
                deadline = time.monotonic() + clients.LIMIT

                ready_at = None

                def finished():
                    nonlocal ready_at
                    check(proc.poll() is None and seed.poll() is None, "reference process exited")
                    if not received(trace, dest):
                        return False
                    # Let libtorrent send a queued announce before terminating it.
                    if ready_at is None:
                        ready_at = time.monotonic()
                    return clients.completed(records) or time.monotonic() - ready_at >= 1

                # Small magnets can finish without a distinct completed event.
                # Require the actual data, even if a completed event does arrive.
                while not finished():
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"missing exact magnet payload: {trace.summary()}")
                    if select.select([bridge], [], [], 0.1)[0]:
                        check(len(trace.sessions) < 16, "excessive reconnects")
                        observe(bridge, port, trace, deadline, finished)
                print("  " + trace.summary(), end="", flush=True)
                trace.verify(fetching=False)
            check(proc.returncode == 0, f"qBittorrent exited {proc.returncode}")
            check(seed.poll() is None, "TypeBT seed exited")
    events = verify_announces(torrent, records, peer_port)
    print(f" tracker={events}", end="", flush=True)
    torrent.verify_disk(dest)

    # TypeBT and the original tracker are gone. The new profile has no resume
    # state, and qb() supplies a private tracker with an empty peer list.
    fresh = base / "recheck"
    fresh.mkdir()
    with qb(fresh, torrent, dest, True) as (recheck, port, _, records):
        check(recheck.poll() is None, "recheck exited before verification")
    check(recheck.returncode == 0, f"qBittorrent recheck exited {recheck.returncode}")
    verify_announces(torrent, records, port, recheck=True)
    torrent.verify_disk(dest)
    print(" recheck=ok", end="", flush=True)


def main():
    check(Path.cwd() == Path("/workspace") and socket.if_nameindex() == [(1, "lo")],
          "requires offline Dogrun with private loopback")
    binary = Path(sys.argv[1]).resolve(strict=True)
    for hybrid in (False, True):
        for single in (True, False):
            for trial in (fetch, serve):
                sample = Torrent(hybrid, single)
                print(trial.__name__, sample.label, end="", flush=True)
                with tempfile.TemporaryDirectory() as tmp:
                    base = Path(tmp)
                    source = base / "source"
                    source.mkdir()
                    sample.write(source)
                    trial(binary, base, sample, source)
                print(" OK", flush=True)


if __name__ == "__main__":
    main()
