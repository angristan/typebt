"""Offline Dogrun: python3 -I -B tests/reference_utp_size.py (blood + qbittorrent-nox)."""

import os
import select
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import reference_clients as clients
from lab import HOST, Fixture, check, tracker
from reference_utp import qb
from test_utp import DATA, RESET, SYN, Relay, endpoint, offline, packet, typebt, verify_files

START = 128  # Successful DATA sends before the ceiling changes (utp_size.blood).
CAP = 626


def build(base):
    src = base / "src"
    for package in ("torrent", "storage", "swarmnet", "session", "control", "cli", "daemon"):
        shutil.copytree(package, src / package)
    for name in ("package.lock", "workspace.blood"):
        shutil.copy(name, src)
    # Blood grants Host only to main. Replace just that root in the copy.
    main = src / "cli/main.blood"
    helpers, root, _ = main.read_text().partition("pub fn main()")
    check(root, "missing CLI entry point")
    main.write_text(helpers)
    shutil.copy("tests/utp_size.blood", src / "cli")
    binary = base / "seed"
    for args in (["check", "cli/utp_size.blood"], ["lint", "cli/utp_size.blood"],
                 ["build", "--release", "typebt.main", "-o", binary]):
        subprocess.run(["blood", "--frozen", *args], cwd=src, check=True, timeout=180)
    return binary


class SizeRelay(Relay):
    def __init__(self, sock, port, stdout, loss):
        super().__init__(sock, port, True, "size")
        self.stdout = stdout
        self.loss = loss
        self.syn_seen = False
        self.sizes = []
        self.rejection = None
        self.pending = b""
        self.replacement = None

    def evidence(self):
        # The driver writes the failed offer before attempting its replacement.
        # It can run ahead of recvfrom; correlate by sequence and send ordinal.
        while select.select([self.stdout], [], [], 0)[0]:
            chunk = os.read(self.stdout.fileno(), 4096)
            check(chunk, "seed closed stdout")
            self.pending += chunk
            check(len(self.pending) <= 8192, "oversized rejection record")
            while b"\n" in self.pending:
                line, self.pending = self.pending.split(b"\n", 1)
                label, count, encoded = line.split()
                check(label == b"EMSGSIZE" and self.rejection is None, "unexpected driver event")
                raw = bytes.fromhex(encoded.decode("ascii"))
                kind, cid, seq, _, body = packet(raw)
                check(kind == DATA and cid == (self.cid + 1) % 65536, "wrong failed flow")
                check(len(raw) > CAP and int(count) >= START, "invalid send ceiling trigger")
                self.rejection = int(count), seq, body, len(raw)

    def forward(self, raw, outgoing):
        kind, _, seq, _, body = packet(raw)
        check(kind != RESET, "connection reset")
        if kind == SYN:
            check(not self.syn_seen, "second SYN")
            self.syn_seen = True
        if outgoing and kind == DATA:
            index = len(self.sizes)
            if index >= START:
                if self.rejection is None:
                    self.evidence()
                check(len(raw) <= CAP, "oversized DATA reached the relay")
            self.sizes.append(len(raw))
            if self.rejection and index == self.rejection[0]:
                _, rejected_seq, rejected, _ = self.rejection
                check(seq == rejected_seq and seq not in self.streams[True], "wrong replacement sequence")
                check(0 < len(body) < len(rejected) and rejected.startswith(body), "wrong replacement")
                self.replacement = body
                if self.loss:
                    self.lost = (outgoing, seq)
                    return
            if (outgoing, seq) == self.lost:
                check(body == self.replacement, "changed retransmission")
        super().forward(raw, outgoing)

    def verify(self, fixture):
        super().verify(fixture)
        self.evidence()
        check(self.rejection and self.replacement and not self.pending, "missing EMSGSIZE or replacement")
        count, seq, rejected, size = self.rejection
        check(max(self.sizes[:START]) > CAP and len(self.sizes) > count + 1, "missing transition")
        restored = bytearray()
        cursor = seq
        while len(restored) < len(rejected):
            part = self.streams[True].get(cursor)
            check(part, "missing replacement DATA")
            restored.extend(part)
            cursor = (cursor + 1) % 65536
        check(restored[:len(rejected)] == rejected, "resegmentation changed bytes")
        check(not self.loss or self.recovered, "lost replacement never retransmitted")
        print(f"  EMSGSIZE seq={seq} max_before={max(self.sizes[:START])} "
              f"sent_before_error={count} rejected_udp={size} replacement_udp={self.sizes[count]} "
              f"max_after={max(self.sizes[count:])} data_after={len(self.sizes) - count} "
              f"loss={self.loss}" + (" retransmitted=True" if self.loss else ""), flush=True)


def transfer(binary, loss):
    fixture = Fixture(single=True)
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

            relay = SizeRelay(udp, port, seed.stdout, loss)
            relay.pump(done)
            check(relay.dialer == (HOST, bound), "unexpected TypeBT UDP endpoint")
            relay.verify(fixture)
        verify_files(dest, fixture)
        with qb(base / "recheck", dest, fixture, True):
            print(f"  verified {len(fixture.data)} bytes; fresh qBittorrent recheck OK", flush=True)


if __name__ == "__main__":
    offline()
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        binary = build(Path(tmp))
        for loss in (False, True):
            transfer(binary, loss)
