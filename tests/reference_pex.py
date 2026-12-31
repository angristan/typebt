"""Loopback BEP 11 probes for isolated qBittorrent and TypeBT.

Run tests/reference_pex.py baseline or tests/reference_pex.py build/typebt.
Arrows denote PEX direction. Both clients start empty. In the exchange cases
an explicitly labeled TCP relay observes the unmodified bootstrap stream.
A separate Python seed supplies the payload directly after the PEX dial.
"""
import argparse
import select
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import reference_clients as clients
from lab import HOST, PROTOCOL, Fixture, Seeder, Wire, bencode, check, connect, listen, tracker

PEX = 73
LIMIT = 20


def decode(raw):
    """Read binary BEP 10 dictionaries without converting contacts to text."""
    def value(i, depth):
        check(i < len(raw) and depth <= 8, "truncated or deeply nested bencode")
        kind = raw[i:i + 1]
        if kind == b"i":
            end = raw.index(b"e", i + 1)
            return int(raw[i + 1:end]), end + 1
        if kind in (b"d", b"l"):
            obj = {} if kind == b"d" else []
            i += 1
            while raw[i:i + 1] != b"e":
                item, i = value(i, depth + 1)
                if kind == b"d":
                    check(isinstance(item, bytes) and item not in obj, "bad dictionary key")
                    obj[item], i = value(i, depth + 1)
                else:
                    obj.append(item)
            return obj, i + 1
        start = raw.index(b":", i) + 1
        size = int(raw[i:start - 1])
        check(0 <= size <= len(raw) - start, "invalid string size")
        return raw[start:start + size], start + size

    obj, end = value(0, 0)
    check(end == len(raw) and isinstance(obj, dict), "expected one dictionary")
    return obj


def compact(port):
    return socket.inet_aton(HOST) + struct.pack("!H", port)


def extension(msg, typebt=False):
    obj = decode(msg)
    mapping = obj.get(b"m")
    check(isinstance(mapping, dict), "missing extension map")
    pex = mapping.get(b"ut_pex")
    if typebt:
        check(pex == 1 and mapping.get(b"ut_metadata") == 3, "wrong TypeBT extension map")
    check(isinstance(pex, int) and 1 <= pex <= 255, "no enabled ut_pex")
    return pex, obj.get(b"p")


def contacts(msg):
    obj = decode(msg)
    added = obj.get(b"added", b"")
    check(isinstance(added, bytes) and len(added) % 6 == 0, "malformed compact peers")
    flags = obj.get(b"added.f", bytes(len(added) // 6))
    check(isinstance(flags, bytes) and len(flags) == len(added) // 6, "wrong flag count")
    return {added[6*i:6*i+6]: flag for i, flag in enumerate(flags)}


def handshake(sock, f, local_port, outgoing=False, have=False, typebt=False):
    wire = Wire(sock, LIMIT)
    identity = b"-PX0001-" + f"{local_port:012d}".encode()
    hello = PROTOCOL + bytes(5) + b"\x10\0\0" + f.info_hash + identity
    if outgoing:
        wire.send(hello)
    peer = wire.read(68)
    check(peer[:20] == PROTOCOL and peer[25] & 16 and peer[28:48] == f.info_hash,
          "wrong handshake or BEP 10 disabled")
    if not outgoing:
        wire.send(hello)
    wire.message(b"\x05" + (f.bitfield if have else bytes(len(f.bitfield))))
    wire.message(b"\x14\0" + bencode({b"m": {b"ut_pex": PEX}, b"p": local_port}))
    while True:
        msg = wire.receive()
        if msg[:2] == b"\x14\0":
            remote, advertised = extension(msg[2:], typebt)
            print(f"  ut_pex remote={remote} probe={PEX} p={advertised}", flush=True)
            return wire, remote, advertised


@contextmanager
def qb(base, f, first):
    home = base / "qb"
    home.mkdir()
    dest = base / "empty"
    dest.mkdir()
    with tracker(first) as (url, records):
        meta = base / "qb.torrent"
        meta.write_bytes(bencode({b"announce": url.encode(), b"info": f.info}))
        with listen() as peer, listen() as web:
            port = peer.getsockname()[1]
            args = clients.client_command("qbittorrent", home, dest, meta, port,
                                          web.getsockname()[1])
            conf = home / "qBittorrent/config/qBittorrent.conf"
            key = "Session\\PeXEnabled="
            text = conf.read_text()
            check(key + "false" in text, "reference defaults changed")
            # Every synthetic peer has the same IPv4 address.
            enabled = key + "true\nSession\\MultiConnectionsPerIp=true"
            conf.write_text(text.replace(key + "false", enabled))
        with clients.process(args, home) as proc:
            clients.wait_for(proc, lambda: any(r[b"info_hash"] == f.info_hash and
                             int(r[b"port"]) == port and int(r[b"left"]) == len(f.data)
                             for r in records), "fresh download announce")
            yield proc, port, records


def receive(base, f):
    with listen() as bootstrap, listen() as hidden:
        first, target = bootstrap.getsockname()[1], hidden.getsockname()[1]
        with qb(base, f, first) as (proc, port, records), bootstrap.accept()[0] as raw:
            wire, remote, advertised = handshake(raw, f, first)
            check(advertised == port, "wrong qBittorrent listening port")
            check(not select.select([hidden], [], [], 0.2)[0], "early contact")
            update = bencode({b"added": compact(target), b"added.f": b"\x02"})
            wire.message(bytes([20, remote]) + update)
            with hidden.accept()[0] as peer:
                Seeder(f).serve(peer, timeout=LIMIT)
                clients.wait_for(proc, lambda: clients.completed(records), "qBittorrent completion")
        data = clients.read_files(base / "empty", f)
        check(data is not None, "missing probe output")
        f.verify(data)


def expect_contact(wire, port, forbidden=None):
    while True:
        msg = wire.receive()
        if msg[:2] == bytes([20, PEX]):
            added = contacts(msg[2:])
            if forbidden is not None:
                check(compact(forbidden) not in added, "shared ephemeral source port instead of p")
            if compact(port) in added:
                print(f"  wire={PEX} added={len(added)} expected contact found", flush=True)
                return


def announce(base, f):
    with listen() as bootstrap, listen() as other:
        first = bootstrap.getsockname()[1]
        with qb(base, f, first) as (_, port, _), bootstrap.accept()[0] as raw:
            handshake(raw, f, first, have=True)
            with connect(port) as sock:
                wire, _, _ = handshake(sock, f, other.getsockname()[1], outgoing=True)
                expect_contact(wire, first)


def seed_probe(base, f, binary):
    """Two incoming probes. Only the extended handshake reveals the listen port."""
    with tracker() as (url, _), listen() as contact, listen() as other:
        source = base / "source"
        meta = f.write(source, url)
        args = [binary, "seed", meta, source, "--pex"]
        with clients.process(args, base, stdout=subprocess.PIPE) as proc:
            port = clients.listening_port(proc.stdout)
            first = contact.getsockname()[1]
            with connect(port) as raw:
                handshake(raw, f, first, outgoing=True, typebt=True)
                with connect(port) as sock:
                    wire, _, _ = handshake(sock, f, other.getsockname()[1], outgoing=True,
                                           typebt=True)
                    expect_contact(wire, first, forbidden=raw.getsockname()[1])


@contextmanager
def downloader(base, f, first, binary):
    base.mkdir()
    if not binary:
        with qb(base, f, first) as client:
            yield client
        return
    root = base / "empty"
    root.mkdir()
    meta = base / "public.torrent"
    meta.write_bytes(bencode({b"info": f.info}))
    args = [binary, "download", meta, root, "--pex", "--connect", f"{HOST}:{first}"]
    with clients.process(args, base, stdout=subprocess.PIPE) as proc:
        yield proc, clients.listening_port(proc.stdout), None


def observe(incoming, upstream, hidden, f, typebt_sender, typebt_receiver):
    """Relay only the bootstrap connection through the direct dial, unchanged."""
    down, up = Wire(incoming, LIMIT), Wire(upstream, LIMIT)
    for src, dst in ((down, up), (up, down)):
        hello = src.read(68)
        check(hello[:20] == PROTOCOL and hello[25] & 16 and hello[28:48] == f.info_hash,
              "bad bootstrap handshake")
        dst.send(hello)
    ids = {}
    target = compact(hidden.getsockname()[1])
    reported = False
    while True:
        down.arm()
        ready, _, _ = select.select([incoming, upstream, hidden], [], [], 0.1)
        if hidden in ready:
            check(reported, "hidden seed dialed before observed PEX")
            check(len(ids) == 2, "missing extension handshake")
            return hidden.accept()[0]
        for src, dst in ((down, up), (up, down)):
            if src.sock not in ready:
                continue
            prefix = src.read(4)
            size = int.from_bytes(prefix, "big")
            check(size <= 65536, "oversize bootstrap message")
            msg = src.read(size)
            check(msg[:1] != b"\x07", "bootstrap peer supplied payload")
            if msg[:2] == b"\x14\0":
                is_typebt = typebt_sender if src is up else typebt_receiver
                ids[src], _ = extension(msg[2:], is_typebt)
            elif (src is up and len(msg) >= 2 and msg[0] == 20
                  and msg[1] == ids.get(down)):
                added = contacts(msg[2:])
                if target in added:
                    check(not select.select([hidden], [], [], 0)[0], "premature seed connection")
                    check(up in ids, "missing sender extension map")
                    print(f"  observed ut_pex sender={ids[up]} receiver={ids[down]} "
                          f"wire={msg[1]} added={len(added)} flags={added[target]:#04x}", flush=True)
                    reported = True
            dst.send(prefix + msg)


def recheck(base, f):
    root = base / "receiver/empty"
    data = clients.read_files(root, f)
    check(data is not None, "missing output files")
    f.verify(data)
    with tracker() as (url, records):
        meta = base / "recheck.torrent"
        meta.write_bytes(bencode({b"announce": url.encode(), b"info": f.info}))
        with clients.reference("qbittorrent", base / "recheck", root, meta, records, f, True):
            pass
    print(f"  {len(data)} bytes verified, fresh qBittorrent recheck OK", flush=True)


def exchange(base, f, sender=None, receiver=None):
    """Each client starts empty with one different, isolated bootstrap contact.

    Only the advertiser knows the seed port. Its original connection to that
    seed remains choked. The receiver must dial the seed itself after PEX.
    """
    with listen() as hidden, listen() as bridge:
        seed_port = hidden.getsockname()[1]
        with downloader(base / "sender", f, seed_port, sender) as (adv, port, _):
            with hidden.accept()[0] as choked:
                _, _, advertised = handshake(choked, f, seed_port, have=True, typebt=sender)
                check(advertised == port, "advertiser did not expose its listen port")
                first = bridge.getsockname()[1]
                with downloader(base / "receiver", f, first, receiver) as (proc, _, records):
                    with bridge.accept()[0] as incoming, connect(port) as upstream:
                        direct = observe(incoming, upstream, hidden, f, sender, receiver)
                    with direct:
                        check(adv.poll() is None, "advertiser exited")
                        seed = Seeder(f)
                        seed.serve(direct, timeout=LIMIT)
                        check(seed.uploaded == len(f.data), "incomplete direct upload")
                        if receiver:
                            check(proc.wait(timeout=LIMIT) == 0, "TypeBT download failed")
                        else:
                            clients.wait_for(proc, lambda: clients.completed(records),
                                             "qBittorrent download completion")
    recheck(base, f)


def deadline(_signal, _frame):
    raise TimeoutError("PEX case exceeded 95 seconds")


def main():
    check(Path.cwd() == Path("/workspace") and socket.if_nameindex() == [(1, "lo")],
          "requires offline Dogrun with private loopback")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", help="baseline or path to TypeBT")
    args = parser.parse_args()
    f = Fixture()
    if args.binary == "baseline":
        cases = [("probe → qBittorrent", receive),
                 ("qBittorrent → probe", announce),
                 ("qBittorrent → qBittorrent (observed bootstrap relay)", exchange)]
    else:
        binary = Path(args.binary).resolve(strict=True)
        cases = [("TypeBT seed → probe (incoming listen port)",
                  lambda b, f: seed_probe(b, f, binary)),
                 ("qBittorrent → TypeBT (observed bootstrap relay)",
                  lambda b, f: exchange(b, f, receiver=binary)),
                 ("TypeBT → qBittorrent (observed bootstrap relay)",
                  lambda b, f: exchange(b, f, sender=binary))]
    signal.signal(signal.SIGALRM, deadline)
    failures = 0
    for name, test in cases:
        print(name, flush=True)
        start = time.monotonic()
        signal.alarm(95)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                test(Path(tmp), f)
            print(f"  OK {time.monotonic() - start:.2f}s", flush=True)
        except (ValueError, OSError, EOFError, subprocess.TimeoutExpired) as e:
            print("  FAIL", repr(e), flush=True)
            failures += 1
        finally:
            signal.alarm(0)
    if failures:
        sys.exit(f"{failures} PEX cases failed")


if __name__ == "__main__":
    main()
