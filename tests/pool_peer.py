"""Scripted Fast sources for download pool and inspector regressions."""

import hashlib
from struct import pack

from lab import BLOCK, PROTOCOL, Wire, bencode, check

DATA = bytes(range(256)) * 64


def piece_hash(size):
    check(size % BLOCK == 0, "fixture expects complete blocks")
    sha = hashlib.sha1()
    for _ in range(size // BLOCK):
        sha.update(DATA)
    return sha.digest()


class FastSource(Wire):
    def offer(self, digest, bits, committed=0, identity=0):
        self.send(PROTOCOL + bytes(7) + b"\x04" + digest + b"-TB0001-fixture-000%d" % identity)
        reply = self.read(68)
        check(reply[27] & 4 and reply[28:48] == digest, "expected matching Fast handshake")
        check(self.receive() == (bytes((5, committed)) if committed else b"\x0f"), "wrong committed bits")
        check(self.receive() == b"\x02", "expected interest")
        self.message(bytes((5, bits)))
        self.message(b"\x01")

    def start(self, client, name, size, pieces=1):
        info = {b"name": name.encode(), b"piece length": size, b"length": size * pieces,
                b"pieces": piece_hash(size) * pieces}
        digest = hashlib.sha1(bencode(info)).digest()
        meta = client.data / (name + ".torrent")
        meta.write_bytes(bencode({b"info": info}))
        client.add(metadata=str(meta), mode="download")
        client.transfer("downloading", digest.hex())
        self.offer(digest, 256 - (1 << (8 - pieces)))
        return digest.hex()

    def hold_first_block(self):
        requests = [self.receive() for _ in range(16)]
        check(requests == [pack("!BIII", 6, 0, i * BLOCK, BLOCK) for i in range(16)],
              "expected first request window")
        self.message(b"\x00")
        self.message(b"\x07" + bytes(8) + DATA)
        for request in requests[1:]:
            self.message(b"\x10" + request[1:])

    def finish(self, size, piece=0, start=0):
        for offset in range(start, size, BLOCK):
            request = self.receive()
            check(request == pack("!BIII", 6, piece, offset, BLOCK),
                  f"unexpected request for {piece}:{offset}: {request[:13]!r}")
            self.message(b"\x07" + request[1:9] + DATA)
