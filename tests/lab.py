"""Small, strict BEP 3 peers and a loopback-only compact tracker."""

import hashlib
import json
import socket
import struct
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from urllib.parse import unquote_to_bytes

HOST = "127.0.0.1"
TIMEOUT = 10
BLOCK = 16 * 1024
PROTOCOL = b"\x13BitTorrent protocol"
LEECH_ID = b"-PY0001-leecher00001"
SEED_ID = b"-PY0001-seeder000001"
VECTOR = json.loads(Path(__file__).with_name("fixtures").joinpath("v1-boundary.json").read_bytes())


def check(condition, message):
    if not condition:
        raise ValueError(message)


def bencode(value):
    if isinstance(value, bytes):
        return str(len(value)).encode() + b":" + value
    if type(value) is int:
        return b"i%de" % value
    if isinstance(value, list):
        return b"l" + b"".join(map(bencode, value)) + b"e"
    if isinstance(value, dict) and all(isinstance(k, bytes) for k in value):
        return b"d" + b"".join(bencode(k) + bencode(value[k]) for k in sorted(value)) + b"e"
    raise TypeError("expected bytes, integer, list or bytes-keyed dictionary")


class Fixture:
    def __init__(self, single=False):
        self.single = single
        self.name = "single.bin" if single else VECTOR["name"]
        self.size = VECTOR["piece_length"]
        # Nine pieces in single-file mode exercise bitfield byte order and padding.
        length = 8 * self.size + 37 if single else VECTOR["total_bytes"]
        self.data = bytes((31 * i + i // 257) % 256 for i in range(length))
        self.pieces = [self.data[i:i + self.size] for i in range(0, length, self.size)]
        self.hashes = [hashlib.sha1(piece).digest() for piece in self.pieces]
        self.info = {b"name": self.name.encode(), b"piece length": self.size,
                     b"pieces": b"".join(self.hashes)}
        if single:
            self.info[b"length"] = length
            self.files = [(self.name, 0, length, hashlib.sha256(self.data).hexdigest())]
        else:
            self.info[b"files"] = [{b"length": f["length"], b"path": [f["path"].encode()]}
                                   for f in VECTOR["files"]]
            self.files = [(f["path"], f["offset"], f["length"], f["sha256"])
                          for f in VECTOR["files"]]
        self.info_hash = hashlib.sha1(bencode(self.info)).digest()
        if not single:
            check(bencode(self.info).hex() == VECTOR["info_bencode_hex"], "info bytes")
            check(self.info_hash.hex() == VECTOR["info_hash_sha1"], "info hash")
        count = len(self.pieces)
        self.bitfield = b"\xff" * (count // 8)
        if count % 8:
            self.bitfield += bytes([256 - (1 << (8 - count % 8))])

    def verify(self, data):
        check(len(data) == len(self.data), "wrong torrent length")
        for i, digest in enumerate(self.hashes):
            piece = data[i * self.size:(i + 1) * self.size]
            check(hashlib.sha1(piece).digest() == digest, f"piece {i} SHA-1")
        files = {}
        for name, offset, length, digest in self.files:
            content = data[offset:offset + length]
            check(hashlib.sha256(content).hexdigest() == digest, f"{name} SHA-256")
            files[name] = content
        check(data == self.data, "payload differs")
        return files

    def write(self, root, announce):
        root = Path(root)
        directory = root if self.single else root / self.name
        directory.mkdir(parents=True, exist_ok=True)
        for name, content in self.verify(self.data).items():
            (directory / name).write_bytes(content)
        meta = root / (self.name + ".torrent")
        meta.write_bytes(bencode({b"announce": announce.encode(), b"info": self.info}))
        return meta

    def requests(self):
        for index, piece in enumerate(self.pieces):
            for begin in range(0, len(piece), BLOCK):
                yield index, begin, min(BLOCK, len(piece) - begin)


def listen():
    server = socket.create_server((HOST, 0))
    server.settimeout(TIMEOUT)
    return server


def connect(port):
    check(0 < port <= 65535, "invalid target port")
    return socket.create_connection((HOST, port), TIMEOUT)


class Wire:
    def __init__(self, sock, timeout=TIMEOUT):
        self.sock = sock
        self.deadline = time.monotonic() + timeout

    def arm(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("peer deadline exceeded")
        self.sock.settimeout(remaining)

    def read(self, length):
        data = bytearray()
        while len(data) < length:
            self.arm()
            part = self.sock.recv(length - len(data))
            if not part:
                raise EOFError(f"peer disconnected after {len(data)}/{length} bytes")
            data.extend(part)
        return bytes(data)

    def send(self, data):
        self.arm()
        self.sock.sendall(data)

    def handshake(self, info_hash, identity, initiator):
        hello = PROTOCOL + bytes(8) + info_hash + identity
        if initiator:
            self.send(hello)
        peer = self.read(68)
        check(peer[:20] == PROTOCOL, "protocol name")
        check(peer[28:48] == info_hash, "wrong handshake info hash")
        check(peer[48:] != identity, "self connection")
        if not initiator:
            self.send(hello)
        return peer[48:]

    def message(self, payload):
        self.send(struct.pack("!I", len(payload)) + payload)

    def receive(self):
        while True:
            length, = struct.unpack("!I", self.read(4))
            check(length <= BLOCK + 9, f"oversized peer message: {length}")
            if length:
                return self.read(length)


class Leecher:
    def __init__(self, fixture):
        self.fixture = fixture
        self.received = 0

    def download(self, sock, initiator=True, timeout=TIMEOUT):
        f = self.fixture
        wire = Wire(sock, timeout)
        self.peer_id = wire.handshake(f.info_hash, LEECH_ID, initiator)
        check(wire.receive() == b"\x05" + f.bitfield, "expected full bitfield")
        wire.message(b"\x02")
        check(wire.receive() == b"\x01", "expected unchoke")
        data = bytearray()
        for index, begin, length in f.requests():
            key = struct.pack("!II", index, begin)
            wire.message(b"\x06" + key + struct.pack("!I", length))
            reply = wire.receive()
            while reply == b"\x01":  # libtorrent may repeat unchoke.
                reply = wire.receive()
            check(reply[:9] == b"\x07" + key, f"wrong block at {index}:{begin}")
            check(len(reply) == 9 + length, f"wrong block length at {index}:{begin}")
            data.extend(reply[9:])
            self.received = len(data)
        return f.verify(bytes(data))


class Seeder:
    """Serve one synthetic transfer on a connected socket."""

    def __init__(self, fixture):
        self.fixture = fixture
        self.uploaded = 0

    def serve(self, sock, initiator=False, timeout=TIMEOUT):
        f = self.fixture
        wire = Wire(sock, timeout)
        wire.handshake(f.info_hash, SEED_ID, initiator)
        wire.message(b"\x05" + f.bitfield)
        msg = wire.receive()
        if msg == b"\x05" + bytes(len(f.bitfield)):
            msg = wire.receive()
        check(msg == b"\x02", "expected interested")
        wire.message(b"\x01")
        while self.uploaded < len(f.data):
            msg = wire.receive()
            if msg[:1] == b"\x04" and len(msg) == 5:
                continue
            check(len(msg) == 13 and msg[0] == 6, "expected request")
            index, begin, length = struct.unpack("!III", msg[1:])
            check(index < len(f.pieces) and 0 < length <= BLOCK and
                  begin + length <= len(f.pieces[index]), "invalid request range")
            wire.message(b"\x07" + msg[1:9] + f.pieces[index][begin:begin + length])
            self.uploaded += length


def parse_query(query):
    # parse_qs decodes through Unicode, losing arbitrary info_hash / peer_id bytes.
    fields = {}
    for pair in query.split("&"):
        key, value = pair.split("=", 1)
        key = unquote_to_bytes(key.replace("+", " "))
        check(key not in fields, "duplicate tracker parameter")
        fields[key] = unquote_to_bytes(value.replace("+", " "))
    return fields


@contextmanager
def tracker(peer_port=None):
    peers = b"" if peer_port is None else socket.inet_aton(HOST) + struct.pack("!H", peer_port)
    body = bencode({b"interval": 60, b"peers": peers})
    records = []

    class Handler(BaseHTTPRequestHandler):
        timeout = TIMEOUT

        def log_message(self, *args):
            pass

        def do_GET(self):
            path, _, query = self.path.partition("?")
            if path != "/announce":
                self.send_error(404)
                return
            try:
                fields = parse_query(query)
            except ValueError:
                self.send_error(400)
                return
            records.append(fields)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            try:
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                # Some clients close immediately after a stopped announce.
                # Preserve the event; only the response went unread.
                self.close_connection = True

    class Server(ThreadingHTTPServer):
        # server_close must join requests accepted just before shutdown.
        # The observer validates even late stopped events after context exit.
        daemon_threads = False

        # HTTPServer normally does a reverse hostname lookup at bind time.
        def server_bind(self):
            TCPServer.server_bind(self)
            self.server_name, self.server_port = self.server_address

    with Server((HOST, 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        try:
            yield f"http://{HOST}:{server.server_port}/announce", records
        finally:
            server.shutdown()
            thread.join()
