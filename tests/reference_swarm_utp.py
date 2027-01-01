"""Offline µTP exchange between unfinished peers: reference_swarm_utp.py DAEMON CLI INDEX."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import reference_clients as clients
import reference_swarm
import test_daemon as control
from lab import HOST
from reference_utp import qb
from test_utp import offline


class ReferenceSwarmUTP(control.DaemonHarness):
    supply = reference_swarm.ReferenceSwarm.supply
    matches = reference_swarm.ReferenceSwarm.matches

    def test_exchange(self):
        dest, remote = self.data / "incoming", self.root / "qb"
        dest.mkdir()
        (remote / self.f.name).mkdir(parents=True)
        # C is exactly the short last piece. Neither peer can obtain pieces 0 or 2.
        tail = self.f.pieces[3]
        (remote / self.f.name / "C").write_bytes(tail)
        with self.server("--utp"):
            self.add(mode="download", root=str(dest))
            self.transfer("downloading")
            self.supply(self.peer, 1)
            control.until(lambda: self.transfer()["verified_pieces"] == 1)
            control.until(lambda: self.transfer()["peers"] == 0)
            stage, = dest.glob(".typebt-*")
            self.assertTrue(self.matches(stage, 1))
            self.assertFalse(self.matches(stage, 3))
            self.assertFalse(self.matches(remote, 1))

            with qb(self.root / "profile", remote, self.f, False, self.peer) as (client, port, records):
                control.until(lambda: self.transfer()["verified_pieces"] == 2, timeout=12)
                control.until(lambda: self.matches(remote, 1), timeout=8)
                row = self.transfer("downloading")
                peer, = row["peer_list"]
                self.assertEqual((peer["transport"], peer["address"]), ("utp", f"{HOST}:{port}"))
                self.assertEqual((peer["uploaded"], peer["downloaded"]), (self.f.size, len(tail)))
                total = self.f.size + len(tail)
                self.assertEqual((row["verified_bytes"], row["downloaded"], row["uploaded"]),
                                 (total, total, self.f.size))
                for root in (stage, remote):
                    self.assertTrue(self.matches(root, 1))
                    self.assertTrue(self.matches(root, 3))
                self.assertFalse((dest / self.f.name).exists())
                self.assertIsNone(client.poll())
                self.assertFalse(clients.completed(records))


if __name__ == "__main__":
    offline()
    unittest.main()
