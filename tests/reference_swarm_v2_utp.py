"""Offline v2 and hybrid µTP exchanges: reference_swarm_v2_utp.py DAEMON CLI INDEX."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import reference_clients as clients
import reference_swarm_v2
import reference_v2 as v2
import test_daemon as control
from lab import HOST, bencode
from test_utp import Relay, endpoint, offline
from v2_vectors import BLOCK, WIDTH, digest


class ReferenceSwarmV2UTP(control.DaemonHarness):
    supply = reference_swarm_v2.ReferenceSwarmV2.supply

    def exchange(self, hybrid):
        self.f = v2.Torrent(hybrid, single=False)
        sha256 = digest(bencode(self.f.meta[b"info"]))
        self.hash = self.f.info_hash.hex() if hybrid else sha256.hex()
        self.meta.write_bytes(bencode(self.f.meta))
        dest, remote = self.data / "incoming", self.root / "qb"
        dest.mkdir()
        (remote / "demo").mkdir(parents=True)
        first, tail = self.f.data[:WIDTH], self.f.data[3 * WIDTH:]
        (remote / "demo/z").write_bytes(tail)
        with (self.server("--utp"), endpoint() as udp,
              v2.qb(self.root, self.f, remote, False, utp=True) as (client, port, _, records)):
            relay = Relay(udp, port, False, "clean")
            target = f"{HOST}:{udp.getsockname()[1]}"
            self.add(mode="download", root=str(dest), connect=target)
            self.transfer("downloading")
            # Hold the SYN until TypeBT owns piece 0. Only qBittorrent has piece 3.
            self.supply(self.peer, 0)
            control.until(lambda: self.transfer()["verified_pieces"] == 1)
            stage, = dest.glob(".typebt-*")
            self.assertEqual((stage / "demo/a").read_bytes()[:WIDTH], first)

            def exchanged():
                self.assertIsNone(client.poll())
                path = remote / "demo/a"
                return (path.is_file() and path.read_bytes()[:WIDTH] == first
                        and self.transfer()["verified_pieces"] == 2)

            relay.pump(exchanged)
            self.assertTrue(relay.accepted)
            self.assertEqual(relay.dialer, (HOST, self.peer))
            for outgoing in relay.streams:
                stream = relay.stream(outgoing)
                self.assertEqual(stream[28:48], self.f.info_hash if outgoing else sha256[:20])
                if hybrid and outgoing:
                    self.assertTrue(stream[27] & 16, "missing BEP 52 upgrade offer")
                # Match complete PIECE frames across datagram and sequence boundaries.
                index, data = (0, first) if outgoing else (3, tail)
                expected = [(index, begin, data[begin:begin + BLOCK])
                            for begin in range(0, len(data), BLOCK)]
                self.assertEqual(sorted(relay.blocks(stream)), expected)

            row = self.transfer("downloading")
            peer, = row["peer_list"]
            self.assertEqual((peer["transport"], peer["protocol"], peer["address"]),
                             ("utp", "v2", target))
            self.assertEqual((peer["uploaded"], peer["downloaded"]), (WIDTH, len(tail)))
            total = WIDTH + len(tail)
            self.assertEqual((row["verified_bytes"], row["downloaded"], row["uploaded"]),
                             (total, total, WIDTH))
            self.assertEqual((stage / "demo/z").read_bytes(), tail)
            self.assertFalse((dest / "demo").exists())
        self.assertFalse(clients.completed(records))

    def test_v2(self):
        self.exchange(False)

    def test_hybrid_upgrade(self):
        self.exchange(True)


if __name__ == "__main__":
    offline()
    unittest.main()
