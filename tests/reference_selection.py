"""Offline selective downloads against qBittorrent: reference_selection.py DAEMON CLI INDEX.

A loopback relay observes the peers' original handshakes, requests and payloads.
The fresh v1 client wants everything; only two advertised pieces can arrive.
"""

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
from lab import HOST, PROTOCOL, Wire, bencode, connect, listen, tracker
from v2_vectors import digest


class ReferenceSelection(control.DaemonHarness):
    def setUp(self):
        self.assertEqual(socket.if_nameindex(), [(1, "lo")])
        super().setUp()
        self.dest = self.data / "incoming"
        self.dest.mkdir()
        # Keep the harness's complete seed outside the daemon's allowed root.
        self.seed = self.root / "seed"
        self.seed.mkdir()
        (self.data / self.f.name).rename(self.seed / self.f.name)

    def download(self, port, keep_offset, pieces, reply_hash):
        with listen() as listener:
            body = dict(metadata=str(self.meta), root=str(self.dest), mode="download",
                        connect=f"{HOST}:{listener.getsockname()[1]}")
            self.request("/v1/transfers/paused", "POST", body)
            row = self.transfer("paused")
            for index, entry in enumerate(row["files"]):
                if entry["padding"] or not entry["length"] or entry["offset"] == keep_offset:
                    continue
                edit = dict(index=index, priority="skip", version=row["priority_version"])
                self.assertTrue(self.action("priority", body=edit)["ok"])
                row = self.transfer("paused")
            self.assertEqual(row["verified_pieces"], 0)
            self.assertFalse(select.select([listener], [], [], 0)[0])
            self.action("resume")
            with listener.accept()[0] as local, connect(port) as remote:
                self.relay(local, remote, pieces, reply_hash)
                row = self.transfer("sharing")
                self.assertEqual(row["downloaded"], row["verified_bytes"])

    def relay(self, initiator, responder, pieces, reply_hash, *, uploading=False):
        """The receiver initiates in both directions. Check each block exactly once."""
        receiver, sender = Wire(initiator, clients.LIMIT), Wire(responder, clients.LIMIT)
        for src, dst, identity in ((receiver, sender, self.f.info_hash),
                                   (sender, receiver, reply_hash)):
            hello = src.read(68)
            self.assertEqual(hello[:20], PROTOCOL)
            self.assertEqual(hello[28:48], identity)
            dst.send(hello)

        wanted = {key for key in self.f.requests() if key[0] in pieces}
        pending = set()
        advertised = False
        while wanted or pending:
            receiver.arm()
            ready, _, _ = select.select([initiator, responder], [], [], 0.1)
            for sock in ready:
                src, dst = (receiver, sender) if sock is initiator else (sender, receiver)
                msg = src.receive()
                if uploading and src is sender:
                    if msg[0] == 5:
                        self.assertEqual(msg, bytes([5, sum(0x80 >> i for i in pieces)]))
                        advertised = True
                    elif msg[0] == 4:
                        self.assertIn(unpack("!I", msg[1:])[0], pieces)
                    self.assertNotEqual(msg[0], 14, "partial seed advertised HAVE_ALL")
                if msg[0] == 6:
                    self.assertIs(src, receiver)
                    key = unpack("!III", msg[1:])
                    self.assertIn(key, wanted)
                    wanted.remove(key)
                    pending.add(key)
                elif msg[0] == 7:
                    self.assertIs(src, sender)
                    index, begin = unpack("!II", msg[1:9])
                    key = index, begin, len(msg) - 9
                    self.assertIn(key, pending)
                    pending.remove(key)
                    start = index * self.width + begin
                    self.assertEqual(msg[9:], self.f.data[start:start + key[2]])
                dst.message(msg)
        if uploading:
            self.assertTrue(advertised, "missing partial bitfield")

    def sharing(self, path, content, total, required, pieces):
        row = self.transfer("sharing")
        self.assertNotIn("priority_version", row)
        self.assertEqual((row["size"], row["pieces"]), (total, 4))
        self.assertEqual((row["verified_bytes"], row["verified_pieces"]), (required, len(pieces)))
        selection = row["selection"]
        self.assertTrue(selection["id"])
        self.assertEqual(selection["selected_bytes"], len(content))
        self.assertEqual(selection["required_bytes"], required)
        self.assertEqual(selection["required_pieces"], len(pieces))
        self.assertEqual(selection["skipped_files"], 2)
        folder = self.dest / path.parent
        self.assertEqual(list(folder.iterdir()), [self.dest / path])
        self.assertFalse((self.dest / path).is_symlink())
        self.assertEqual((self.dest / path).read_bytes(), content)
        return selection

    def test_v1_restart(self):
        self.width = self.f.size
        pieces = {1, 2}
        # B starts within piece 1 and ends exactly at the end of piece 2.
        path = Path(self.f.name) / "B"
        content = self.f.verify(self.f.data)["B"]
        offset = self.f.files[1][1]
        required = 2 * self.width
        meta = self.root / "reference.torrent"
        with self.server(), tracker() as (url, records):
            meta.write_bytes(bencode({b"announce": url.encode(), b"info": self.f.info}))
            with clients.reference("qbittorrent", self.root / "source", self.seed, meta,
                                   records, self.f, True) as (_, port):
                self.download(port, offset, pieces, self.f.info_hash)
            saved = self.sharing(path, content, len(self.f.data), required, pieces)

        # The original seed is gone. Give a blank profile only the relay's address.
        target = self.root / "empty"
        target.mkdir()
        with self.server(), listen() as listener, tracker(listener.getsockname()[1]) as (url, records):
            self.assertEqual(self.sharing(path, content, len(self.f.data), required, pieces), saved)
            before = self.transfer()["uploaded"]
            meta.write_bytes(bencode({b"announce": url.encode(), b"info": self.f.info}))
            with clients.reference("qbittorrent", self.root / "sink", target, meta,
                                   records, self.f, False) as (client, _):
                with listener.accept()[0] as remote, connect(self.peer) as local:
                    self.relay(remote, local, pieces, self.f.info_hash, uploading=True)
                    # Verify libtorrent wrote the entire shared range, including A.
                    a, b = target / self.f.name / "A", target / path

                    def received():
                        return (a.is_file() and b.is_file() and b.read_bytes() == content
                                and a.read_bytes()[self.width:] == self.f.data[self.width:offset])

                    clients.wait_for(client, received, "verified v1 pieces across A/B")
                self.assertEqual(self.transfer("sharing")["uploaded"] - before, required)
            self.assertFalse(clients.completed(records))

    def download_tail(self, hybrid):
        self.f = v2.Torrent(hybrid, single=False)
        self.width = v2.WIDTH
        sha256 = digest(bencode(self.f.meta[b"info"]))
        self.hash = self.f.info_hash.hex() if hybrid else sha256.hex()
        self.meta.write_bytes(bencode(self.f.meta))
        self.f.write(self.seed)
        path = Path("demo/z")
        tail = self.f.files[path]
        with self.server(), v2.qb(self.root, self.f, self.seed, True) as (_, port, _, _):
            self.download(port, 3 * self.width, {3}, sha256[:20])
            # The hybrid torrent hashes explicit v1 padding in its layout.
            total = sum(f[b"length"] for f in self.f.meta[b"info"][b"files"]) if hybrid else self.f.size
            self.sharing(path, tail, total, len(tail), {3})

    def test_v2(self):
        self.download_tail(False)

    def test_hybrid(self):
        self.download_tail(True)


if __name__ == "__main__":
    unittest.main()
