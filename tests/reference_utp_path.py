"""Offline TypeBT seed → qBittorrent, changing the UDP ceiling mid-connection.

Model IPv6 + UDP overhead on private IPv4 loopback. This is a silent size
filter without ICMP feedback. A conservative sender can avoid every MTU drop.
"""

import argparse
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import reference_clients as clients
from lab import HOST, Fixture, check, tracker
from reference_utp import qb
from test_utp import DATA, RESET, SYN, Relay, endpoint, offline, packet, typebt, verify_files


@dataclass
class Segment:
    ip: int
    start: float
    packets: int = 0
    maximum: int = 0
    sender_max: int = 0
    new_bytes: int = 0
    retries: int = 0
    mtu_drops: int = 0
    loss: int = 0

    @property
    def cap(self):
        return self.ip - 40 - 8

    def report(self, end):
        print(f"  ip={self.ip} cap={self.cap} packets={self.packets} max_udp={self.maximum} "
              f"sender_max={self.sender_max} new_sender_data={self.new_bytes} "
              f"sender_retries={self.retries} mtu_drops={self.mtu_drops} "
              f"injected_loss={self.loss} elapsed={end - self.start:.4f}s", flush=True)


class PathRelay(Relay):
    def __init__(self, sock, port, length, loss):
        super().__init__(sock, port, True, "path")
        self.length = length
        self.loss = loss
        self.sent = {}
        self.progress = 0
        self.segments = []

    def forward(self, raw, outgoing):
        kind, _, seq, _, body = packet(raw)
        check(kind != RESET, "connection reset")
        if kind == SYN:
            check(not self.segments, "second SYN during path test")
            self.segments.append(Segment(1500, time.monotonic()))

        # Switch on unique stream bytes, so retries cannot end the restriction.
        n = len(self.segments)
        if n < 3 and self.progress >= n * self.length // 3:
            self.segments.append(Segment(1280 if n == 1 else 1500, time.monotonic()))
        phase = self.segments[-1]
        phase.packets += 1
        phase.maximum = max(phase.maximum, len(raw))
        if outgoing:
            phase.sender_max = max(phase.sender_max, len(raw))
        if len(raw) > phase.cap:
            phase.mtu_drops += 1
            return

        if outgoing and kind == DATA and body:
            if seq in self.sent:
                check(self.sent[seq] == body, f"changed DATA on retry seq={seq}")
                phase.retries += 1
            else:
                self.sent[seq] = body
                self.progress += len(body)
                phase.new_bytes += len(body)
                if self.loss and phase.ip == 1280 and self.lost is None and len(body) >= 256:
                    self.lost = (outgoing, seq)
                    phase.loss += 1
                    return
        super().forward(raw, outgoing)

    def verify(self, fixture):
        super().verify(fixture)
        check([s.cap for s in self.segments] == [1452, 1232, 1452], "wrong UDP ceiling sequence")
        check(all(s.new_bytes for s in self.segments),
              "missing sender DATA in a path segment")
        check(all(s.sender_max <= s.cap for s in self.segments),
              "TypeBT exceeded the UDP payload ceiling")
        if self.loss:
            check(self.recovered, "missing retransmission of injected loss")

    def report(self):
        ends = [s.start for s in self.segments[1:]] + [time.monotonic()]
        for phase, end in zip(self.segments, ends):
            phase.report(end)
        if self.loss:
            print(f"  dropped={self.lost} retransmitted={self.recovered}", flush=True)
        if not any(s.mtu_drops for s in self.segments):
            print("  No oversized datagrams; MTU recovery untested.", flush=True)


def transfer(binary, loss):
    fixture = Fixture(single=True)
    print("TypeBT µTP path" + (" + transition loss" if loss else ""), flush=True)
    with tempfile.TemporaryDirectory() as tmp, tracker() as (url, _), endpoint() as udp:
        base = Path(tmp)
        source, dest = base / "source", base / "empty"
        dest.mkdir()
        meta = fixture.write(source, url)
        with qb(base / "receiver", dest, fixture, False) as (receiver, port, records), \
                typebt(binary, base, meta, source, True, udp.getsockname()[1]) as (seed, bound):
            def done():
                check(seed.poll() is None and receiver.poll() is None, "peer exited")
                return clients.completed(records)

            relay = PathRelay(udp, port, len(fixture.data), loss)
            try:
                relay.pump(done)
            finally:
                relay.report()
            check(relay.dialer == (HOST, bound), "unexpected TypeBT UDP endpoint")
            relay.verify(fixture)
        verify_files(dest, fixture)
        with qb(base / "recheck", dest, fixture, True):
            print(f"  verified {len(fixture.data)} bytes; fresh qBittorrent recheck OK", flush=True)


if __name__ == "__main__":
    offline()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    binary = parser.parse_args().binary.resolve(strict=True)
    for loss in (False, True):
        transfer(binary, loss)
