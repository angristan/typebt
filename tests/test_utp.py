"""Loopback BEP 29 observer and TypeBT-to-TypeBT regression tests.

python3 -I -B tests/test_utp.py [build/typebt-utp]
Without a binary, run just the observer's synthetic tests.
"""

import select
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import reference_clients as clients
from lab import HOST, PROTOCOL, Fixture, check, tracker

DATA, FIN, STATE, RESET, SYN = range(5)
MTU = 1280 - 40 - 8
LIMIT = 40
BINARY = None


def offline():
    check(Path.cwd() == Path("/workspace") and socket.if_nameindex() == [(1, "lo")],
          "requires offline Dogrun with private loopback")


def listening(protocol, port):
    # Check only the synthetic port in the private Dogrun network namespace.
    for row in Path("/proc/net/" + protocol).read_text().splitlines()[1:]:
        fields = row.split()
        if int(fields[1].split(":")[1], 16) == port and fields[3] in ("07", "0A"):
            return True
    return False


def packet(raw):
    check(len(raw) >= 20, "truncated µTP header")
    version, extension, cid, seq, ack = struct.unpack_from("!BBH12xHH", raw)
    kind = version >> 4
    check(version & 15 == 1 and kind <= SYN, "not a µTP v1 packet")
    offset = 20
    while extension:
        check(offset + 2 <= len(raw), "truncated extension header")
        extension, size = raw[offset:offset + 2]
        offset += size + 2
        check(offset <= len(raw), "truncated extension body")
    return kind, cid, seq, ack, raw[offset:]


@contextmanager
def endpoint(host=HOST):
    # Keep the same-numbered TCP port bound but never listening. No TCP relay.
    check(host in (HOST, "::1"), "relay requires numeric loopback")
    family = socket.AF_INET6 if host == "::1" else socket.AF_INET
    with socket.socket(family) as guard, socket.socket(family, socket.SOCK_DGRAM) as udp:
        guard.bind((host, 0))
        udp.bind(guard.getsockname())
        udp.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
        yield udp


class Relay:
    """One dialer, one listener, no packet rewriting. True denotes dialer -> listener."""

    def __init__(self, sock, target, seed_dials, profile):
        self.sock = sock
        host = sock.getsockname()[0] if sock is not None else HOST
        check(host in (HOST, "::1"), "relay requires numeric loopback")
        self.target = (host, target)
        self.dialer = None
        self.seed_dials = seed_dials
        self.profile = profile
        self.cid = self.syn = None
        self.accepted = False
        self.streams = {True: {}, False: {}}
        self.big = self.maximum = self.oversize = self.duplicates = self.reorders = 0
        self.lost = self.held = None
        self.drops = []
        self.recovered = False

    def summary(self):
        return (f"syn={self.syn is not None} state={self.accepted} "
                f"data={sum(map(len, self.streams.values()))} max_udp={self.maximum} "
                f"mtu_drops={self.oversize} loss={int(self.lost is not None)} "
                f"recovered={self.recovered} dup={self.duplicates} reorder={self.reorders}"
                + (f" dropped(seq,size)={self.drops}" if self.drops else ""))

    def forward(self, raw, outgoing):
        kind, _, seq, _, body = packet(raw)
        if kind == DATA and body:
            previous = self.streams[outgoing].setdefault(seq, body)
            check(previous == body, f"conflicting retransmission seq={seq}")
            if (outgoing, seq) == self.lost:
                self.recovered = True
        if self.profile == "mtu":
            check(len(raw) <= MTU, "oversize packet escaped MTU filter")
        self.sock.sendto(raw, self.target if outgoing else self.dialer)

    def receive(self):
        raw, sender = self.sock.recvfrom(65535)
        self.route(raw, sender)

    def route(self, raw, sender):
        sender = sender[:2]  # Omit IPv6 flow information and scope ID on ::1.
        check(sender[0] == self.target[0], "unexpected datagram address")
        kind, cid, seq, ack, body = packet(raw)
        outgoing = sender != self.target
        if self.dialer is None:
            check(outgoing and kind == SYN, "expected dialer's µTP SYN")
            self.dialer, self.cid, self.syn = sender, cid, seq
        if kind == SYN:
            check(outgoing and seq == self.syn, "unexpected µTP SYN")
        check(not outgoing or sender == self.dialer, "unexpected UDP source")
        if kind != RESET:
            expected = (self.cid + int(outgoing and kind != SYN)) & 65535
            check(cid == expected, f"µTP connection id {cid}, expected {expected}")
        if not outgoing and kind == STATE and ack == self.syn:
            self.accepted = True
        self.maximum = max(self.maximum, len(raw))
        if self.profile == "mtu" and len(raw) > MTU:
            self.oversize += 1
            if len(self.drops) < 8:
                self.drops.append((seq, len(raw)))
            return
        if self.profile == "loss" and outgoing == self.seed_dials and kind == DATA and body:
            if self.held and seq != self.held[1]:
                self.forward(raw, outgoing)
                self.forward(self.held[0], outgoing)
                self.held = None
                self.reorders += 1
                return
            if len(body) >= 256:
                self.big += 1
                if self.big == 3:
                    self.duplicates += 1
                    self.forward(raw, outgoing)
                elif self.big == 8:
                    self.lost = (outgoing, seq)
                    return
                elif self.big >= 18 and not self.reorders and not self.held:
                    self.held = (raw, seq, time.monotonic())
                    return
        self.forward(raw, outgoing)

    def pump(self, done, *, timeout=LIMIT):
        deadline = time.monotonic() + timeout
        while not done():
            if time.monotonic() >= deadline:
                raise TimeoutError("µTP transfer deadline")
            if self.held and time.monotonic() - self.held[2] > 0.05:
                self.forward(self.held[0], self.seed_dials)
                self.held = None
            if select.select([self.sock], [], [], 0.01)[0]:
                self.receive()

    def stream(self, outgoing):
        """Return the contiguous bytes observed on one side of the handshake."""
        packets = self.streams[outgoing]
        check(packets, "no µTP data in one direction")
        first = next(iter(packets))
        data = bytearray()
        for i in range(len(packets)):
            part = packets.get((first + i) & 65535)
            if part is None:
                break
            data.extend(part)
        check(len(data) >= 68 and data[:20] == PROTOCOL, "missing BitTorrent handshake over µTP")
        return data

    @staticmethod
    def blocks(data):
        """Parse complete frames, ignoring any trailing partial message."""
        offset = 68
        while offset + 4 <= len(data):
            size = int.from_bytes(data[offset:offset + 4], "big")
            offset += 4
            if offset + size > len(data):
                break
            msg = data[offset:offset + size]
            offset += size
            if msg[:1] == b"\x07":
                check(9 < size <= 16393, "invalid PIECE length")
                piece, begin = struct.unpack_from("!II", msg, 1)
                yield piece, begin, msg[9:]

    def verify(self, fixture):
        check(self.accepted, "missing SYN acknowledgement")
        if self.profile == "loss":
            check(self.recovered and self.duplicates and self.reorders,
                  "impairments not exercised")
        for outgoing in self.streams:
            data = self.stream(outgoing)
            check(data[28:48] == fixture.info_hash, "wrong BitTorrent handshake over µTP")
            if outgoing != self.seed_dials:
                continue
            covered = bytearray(len(fixture.data))
            for piece, begin, payload in self.blocks(data):
                start = piece * fixture.size + begin
                end = start + len(payload)
                check(begin + len(payload) <= fixture.size and fixture.data[start:end] == payload,
                      f"wrong PIECE {piece}:{begin}")
                covered[start:end] = b"\1" * len(payload)
            check(all(covered), f"only {sum(covered)} payload bytes proved over µTP")


@contextmanager
def typebt(binary, base, meta, root, seed, target=None):
    args = [binary, "seed" if seed else "download", meta, root, "--utp", "--listen", HOST + ":0"]
    if target:
        args.extend(["--connect", f"{HOST}:{target}"])
    with clients.process(args, base, stdout=subprocess.PIPE) as proc:
        port = clients.listening_port(proc.stdout)
        if seed:
            check(listening("tcp", port) and listening("udp", port),
                  "seed did not bind TCP and UDP at the advertised port")
        yield proc, port


def verify_files(root, fixture):
    payload = clients.read_files(root, fixture)
    check(payload is not None, "missing or wrongly sized files")
    fixture.verify(payload)


class ObserverTests(unittest.TestCase):
    def test_ipv6_relay_requires_the_same_dialer_and_syn(self):
        with endpoint("::1") as sender, endpoint("::1") as relay, endpoint("::1") as receiver:
            observer = Relay(relay, receiver.getsockname()[1], True, "clean")
            relay.settimeout(1)
            receiver.settimeout(1)
            syn = struct.pack("!BBH12xHH", SYN * 16 + 1, 0, 9, 15, 0)
            sender.sendto(syn, relay.getsockname())
            observer.receive()
            self.assertEqual(receiver.recv(65535), syn)
            self.assertEqual(observer.dialer, sender.getsockname()[:2])
            receiver.sendto(syn, relay.getsockname())
            with self.assertRaisesRegex(ValueError, "unexpected µTP SYN"):
                observer.receive()
            sender.sendto(syn[:-4] + struct.pack("!HH", 16, 0), relay.getsockname())
            with self.assertRaisesRegex(ValueError, "unexpected µTP SYN"):
                observer.receive()

    def test_only_complete_piece_frames_are_evidence(self):
        frame = struct.pack("!IBII", 12, 7, 3, 10) + b"abc"
        other = struct.pack("!IB", 1 + len(frame), 20) + frame
        stream = bytes(68) + other + frame + frame[:-1]
        self.assertEqual(list(Relay.blocks(stream)), [(3, 10, b"abc")])

    def test_extensions(self):
        raw = struct.pack("!BBH12xHH", 1, 1, 7, 65535, 3) + b"\2\4abcd\0\2ab"
        self.assertEqual(packet(raw + b"body"), (DATA, 7, 65535, 3, b"body"))
        for bad in (raw[:19], raw[:-1], b"\x02" + raw[1:]):
            with self.assertRaises(ValueError):
                packet(bad)

    def test_wire_proof(self):
        fixture = Fixture()
        relay = Relay(None, 1, True, "clean")
        relay.accepted = True
        hello = PROTOCOL + bytes(8) + fixture.info_hash + bytes(20)
        relay.streams[False][12] = hello
        stream = bytearray(hello)
        for index, begin, length in reversed(list(fixture.requests())):
            data = fixture.pieces[index][begin:begin + length]
            stream.extend(struct.pack("!IBII", 9 + length, 7, index, begin) + data)
        # Cross sequence zero and split messages at arbitrary offsets.
        for i in range(0, len(stream), 1000):
            relay.streams[True][(65534 + i // 1000) & 65535] = stream[i:i + 1000]
        relay.verify(fixture)
        del relay.streams[True][0]
        with self.assertRaisesRegex(ValueError, "payload bytes"):
            relay.verify(fixture)

    def test_impairments(self):
        for profile in ("loss", "mtu"):
            with endpoint() as sender, endpoint() as relay, endpoint() as receiver:
                observer = Relay(relay, receiver.getsockname()[1], True, profile)
                receiver.settimeout(1)

                def send(kind, seq, body=b""):
                    raw = struct.pack("!BBH12xHH", kind * 16 + 1, 0, int(kind == SYN) * 65535,
                                      seq, 0) + body
                    sender.sendto(raw, relay.getsockname())
                    observer.receive()
                    return raw

                relay.settimeout(1)
                syn = send(SYN, 65535)
                self.assertEqual(receiver.recv(65535), syn)
                if profile == "mtu":
                    send(DATA, 0, bytes(MTU - 19))
                    exact = send(DATA, 1, bytes(MTU - 20))
                    self.assertEqual(receiver.recv(65535), exact)
                    self.assertEqual(observer.oversize, 1)
                else:
                    packets = [send(DATA, i, bytes(300)) for i in range(20)]
                    send(DATA, 7, bytes(300))
                    order = [0, 1, 2, 2, 3, 4, 5, 6, *range(8, 17), 18, 17, 19, 7]
                    self.assertEqual([receiver.recv(65535) for _ in order],
                                     [packets[i] for i in order])
                    self.assertTrue(observer.recovered)


class TypeBTTests(unittest.TestCase):
    def test_utp_ipv6_and_mixed_family_refusal(self):
        if BINARY is None:
            self.skipTest("pass the TypeBT binary for integration tests")
        fixture = Fixture()
        with tempfile.TemporaryDirectory() as tmp, tracker() as (url, _):
            base = Path(tmp)
            source, dest = base / "source", base / "dest"
            dest.mkdir()
            meta = fixture.write(source, url)
            with clients.process([BINARY, "seed", meta, source, "--utp", "--listen", "[::1]:0"],
                                 base, stdout=subprocess.PIPE) as seed:
                line = seed.stdout.readline()
                self.assertTrue(line.startswith(b"listening [::1]:"))
                target = line.strip().split()[1].decode()
                result = subprocess.run([BINARY, "download", meta, dest, "--utp", "--connect", target],
                                        capture_output=True, timeout=5)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b"address family", result.stderr)
                result = subprocess.run([BINARY, "download", meta, dest, "--utp", "--listen", "[::1]:0",
                                         "--connect", target], capture_output=True, timeout=8)
                self.assertEqual(result.returncode, 0, result.stderr[:200])
            verify_files(dest, fixture)

    def test_transfer(self):
        if BINARY is None:
            self.skipTest("pass the TypeBT binary for integration tests")
        for profile in ("direct", "clean", "loss", "mtu"):
            with (self.subTest(profile=profile), tempfile.TemporaryDirectory() as tmp,
                  tracker() as (url, _)):
                base = Path(tmp)
                fixture = Fixture()
                source, dest = base / "source", base / "dest"
                dest.mkdir()
                meta = fixture.write(source, url)
                with typebt(BINARY, base, meta, source, True) as (seed, port), endpoint() as udp:
                    direct = profile == "direct"
                    target = port if direct else udp.getsockname()[1]
                    with typebt(BINARY, base, meta, dest, False, target) as (download, bound):
                        if not direct:
                            relay = Relay(udp, port, False, profile)
                            try:
                                relay.pump(lambda: download.poll() is not None)
                                self.assertEqual(download.returncode, 0)
                                self.assertEqual(relay.dialer, (HOST, bound))
                                relay.verify(fixture)
                            finally:
                                print(profile, relay.summary(), flush=True)
                        self.assertEqual(download.wait(timeout=LIMIT), 0)
                        self.assertIsNone(seed.poll())
                verify_files(dest, fixture)


if __name__ == "__main__":
    offline()
    if len(sys.argv) > 1:
        BINARY = Path(sys.argv.pop(1)).resolve(strict=True)
    unittest.main()
