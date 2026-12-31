"""Offline qBittorrent exchange between unfinished peers: reference_swarm.py DAEMON CLI INDEX."""

import socket
import sys
import unittest
from pathlib import Path
from struct import unpack

sys.path.insert(0, str(Path(__file__).resolve().parent))
import reference_clients as clients
import test_daemon as control
from lab import HOST, SEED_ID, Wire, bencode, tracker


class ReferenceSwarm(control.DaemonHarness):
    def supply(self, port, index):
        """One connection offering exactly one piece to one recipient."""
        # libtorrent already has a connection to TypeBT at 127.0.0.1.
        source = HOST if port == self.peer else "127.0.0.2"
        with socket.create_connection((HOST, port), timeout=6, source_address=(source, 0)) as sock:
            wire = Wire(sock, 6)
            wire.handshake(self.f.info_hash, SEED_ID, True)
            wire.message(bytes([5, 0x80 >> index]))
            wire.message(b"\x01")
            pending = {key for key in self.f.requests() if key[0] == index}
            while pending:
                msg = wire.receive()
                if msg[0] != 6:
                    continue
                key = unpack("!III", msg[1:])
                self.assertIn(key, pending)
                pending.remove(key)
                _, begin, length = key
                wire.message(b"\x07" + msg[1:9] + self.f.pieces[index][begin:begin + length])

    def matches(self, root, index):
        start = index * self.f.size
        end = start + len(self.f.pieces[index])
        for name, offset, size, _ in self.f.files:
            lo, hi = max(start, offset), min(end, offset + size)
            if lo < hi:
                path = root / self.f.name / name
                if not path.is_file():
                    return False
                with path.open("rb") as stream:
                    stream.seek(lo - offset)
                    if stream.read(hi - lo) != self.f.data[lo:hi]:
                        return False
        return True

    def test_exchange(self):
        dest, qb = self.data / "incoming", self.root / "qb"
        dest.mkdir()
        qb.mkdir()
        with self.server(), tracker(self.peer) as (url, records):
            self.add(mode="download", root=str(dest))
            self.transfer("downloading")
            meta = self.root / "reference.torrent"
            meta.write_bytes(bencode({b"announce": url.encode(), b"info": self.f.info}))
            with clients.reference("qbittorrent", self.root / "profile", qb, meta,
                                   records, self.f, False) as (client, port):
                control.until(lambda: self.transfer()["peers"] == 1)
                self.supply(self.peer, 1)
                control.until(lambda: self.transfer()["verified_pieces"] == 1)
                stage, = dest.glob(".typebt-*")
                self.assertTrue(self.matches(stage, 1))
                try:
                    control.until(lambda: self.matches(qb, 1), timeout=6)
                except TimeoutError:
                    uploaded = self.transfer()["uploaded"]
                    self.fail(f"qBittorrent missing staged piece 1 across A/B; TypeBT uploaded {uploaded} bytes")
                row = self.transfer("downloading")
                self.assertEqual((row["downloaded"], row["uploaded"]), (self.f.size, self.f.size))
                self.assertFalse((dest / self.f.name).exists())

                # Only qBittorrent gets C. Neither participant can acquire pieces 0 or 2.
                self.supply(port, 3)
                control.until(lambda: self.transfer()["verified_pieces"] == 2, timeout=10)
                row = self.transfer("downloading")
                total = self.f.size + len(self.f.pieces[3])
                self.assertEqual((row["verified_bytes"], row["downloaded"]), (total, total))
                self.assertEqual(row["uploaded"], self.f.size)
                self.assertTrue(self.matches(stage, 3))
                self.assertFalse((dest / self.f.name).exists())
                self.assertIsNone(client.poll())


if __name__ == "__main__":
    unittest.main()
