"""Offline partial qBittorrent exchange: reference_swarm_v2.py DAEMON CLI INDEX."""

import select
import socket
import sys
import unittest
from pathlib import Path
from struct import unpack

sys.path.insert(0, str(Path(__file__).resolve().parent))
import reference_clients as clients
import reference_v2 as v2
import test_daemon as control
from lab import HOST, PROTOCOL, SEED_ID, Wire, bencode, connect, listen
from v2_vectors import WIDTH, digest


class ReferenceSwarmV2(control.DaemonHarness):
    def supply(self, port, index):
        """Give just one peer one unpadded piece, on a separate connection."""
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
                start = index * WIDTH + begin
                wire.message(b"\x07" + msg[1:9] + self.f.data[start:start + length])

    def relay(self, sender, recipient, index, received):
        """Forward both ways on the original sockets until the recipient commits."""
        pending = {key for key in self.f.requests() if key[0] == index}
        while pending or not received():
            sender.arm()
            ready, _, _ = select.select([sender.sock, recipient.sock], [], [], 0.05)
            for sock in ready:
                src, dst = (sender, recipient) if sock is sender.sock else (recipient, sender)
                msg = src.receive()
                if msg[0] == 7:
                    self.assertIs(src, sender)
                    piece, begin = unpack("!II", msg[1:9])
                    key = piece, begin, len(msg) - 9
                    self.assertIn(key, pending)
                    pending.remove(key)
                    start = piece * WIDTH + begin
                    self.assertEqual(msg[9:], self.f.data[start:start + key[2]])
                dst.message(msg)

    def exchange(self, hybrid):
        self.assertEqual(socket.if_nameindex(), [(1, "lo")])
        self.f = v2.Torrent(hybrid, single=False)
        sha256 = digest(bencode(self.f.meta[b"info"]))
        self.hash = self.f.info_hash.hex() if hybrid else sha256.hex()
        self.meta.write_bytes(bencode(self.f.meta))
        dest, qb = self.data / "incoming", self.root / "qb"
        dest.mkdir()
        qb.mkdir()
        with self.server(), listen() as listener, v2.qb(self.root, self.f, qb, False) as peer:
            client, port, _, records = peer
            self.add(mode="download", root=str(dest), connect=f"{HOST}:{listener.getsockname()[1]}")
            with listener.accept()[0] as local, connect(port) as remote:
                daemon, reference = Wire(local, 20), Wire(remote, 20)
                hello = daemon.read(68)
                self.assertEqual(hello[:20], PROTOCOL)
                self.assertEqual(hello[28:48], self.f.info_hash)
                if hybrid:
                    self.assertTrue(hello[27] & 16, "missing BEP 52 upgrade offer")
                reference.send(hello)
                reply = reference.read(68)
                self.assertEqual(reply[:20], PROTOCOL)
                self.assertEqual(reply[28:48], sha256[:20])
                daemon.send(reply)
                self.transfer("downloading")

                # TypeBT gets the first full piece of a. Only qBittorrent gets z.
                # Pieces 1 and 2, including their alignment gaps, stay unavailable.
                first = self.f.data[:WIDTH]
                tail = self.f.data[3 * WIDTH:]
                self.supply(self.peer, 0)
                path = qb / "demo/a"
                self.relay(daemon, reference, 0,
                           lambda: path.is_file() and path.read_bytes()[:WIDTH] == first)
                row = self.transfer("downloading")
                self.assertEqual((row["verified_pieces"], row["uploaded"]), (1, WIDTH))
                self.supply(port, 3)
                self.relay(reference, daemon, 3, lambda: self.transfer()["verified_pieces"] == 2)
                row = self.transfer("downloading")
                total = WIDTH + len(tail)
                self.assertEqual((row["downloaded"], row["verified_bytes"], row["uploaded"]),
                                 (total, total, WIDTH))
                stage, = dest.glob(".typebt-*")
                self.assertEqual((stage / "demo/a").read_bytes()[:WIDTH], first)
                self.assertEqual((stage / "demo/z").read_bytes(), tail)
                self.assertFalse((dest / "demo").exists())
                self.assertIsNone(client.poll())
                self.assertFalse(clients.completed(records))
                print(f"{self.f.label}: negotiated=v2 uploaded={len(first)} received={len(tail)}",
                      flush=True)

    def test_v2(self):
        self.exchange(False)

    def test_hybrid(self):
        self.exchange(True)


if __name__ == "__main__":
    unittest.main()
