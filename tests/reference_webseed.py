"""Offline BEP 19 comparison: tests/reference_webseed.py baseline | build/typebt [--https].

The only source of payload bytes is the loopback HTTP(S) server. The local
tracker supplies no peers. Recheck with a new profile and no web seed.
"""

import argparse
import hashlib
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import reference_clients as clients
from lab import HOST, Fixture, bencode, check
from reference_v2 import Torrent, qb
from tls_lab import TLSListener, certificates

PREFIX = "/seed%20files/"


class Sample:
    def __init__(self, kind, single, direct):
        if kind == "v1":
            fixture = Fixture(single)
            info = fixture.info
            self.meta = {b"info": info}
            if direct:
                # Cross libtorrent’s 16 MiB request boundary with a short tail.
                size = 16 * 1024 * 1024 + 37
                data = hashlib.shake_256(b"direct web seed").digest(size)
                self.files = {Path("direct.bin"): data}
                info[b"name"] = b"direct.bin"
                info[b"length"] = size
                info[b"pieces"] = b"".join(
                    hashlib.sha1(data[i:i + fixture.size]).digest()
                    for i in range(0, size, fixture.size)
                )
            elif single:
                self.files = {Path("single #1.bin"): fixture.data}
                info[b"name"] = b"single #1.bin"
            else:
                info[b"name"] = b"boundary set"
                names = ["A #1.bin", "B dir/B %.bin", "Café.bin"]
                self.files = {}
                contents = fixture.verify(fixture.data).values()
                for spec, name, data in zip(info[b"files"], names, contents, strict=True):
                    spec[b"path"] = [part.encode() for part in name.split("/")]
                    self.files[Path("boundary set", name)] = data
            self.ids = {hashlib.sha1(bencode(info)).digest(): "v1"}
        else:
            sample = Torrent(hybrid=kind == "hybrid", single=single)
            self.meta, self.files, self.ids = sample.meta, sample.files, sample.ids

    def received(self, root):
        for path, content in self.files.items():
            actual = root / path
            try:
                if (actual.is_symlink() or not actual.is_file()
                        or actual.stat().st_size != len(content) or actual.read_bytes() != content):
                    return False
            except FileNotFoundError:  # finishing an in-progress file rename
                return False
        return True

    def verify(self, root):
        for path, content in self.files.items():
            actual = root / path
            check(actual.is_file() and not actual.is_symlink(), f"missing regular file {path}")
            check(actual.read_bytes() == content, f"wrong content or length: {path}")
        check(not any(root.rglob(".pad")), "unexpected physical padding")


def normalize(path):
    # Hex case in a URL escape is insignificant. Keep component boundaries,
    # encoded percent signs and escaped spaces distinct from their raw forms.
    return re.sub(r"%[0-9A-Fa-f]{2}", lambda m: m[0].upper(), path)


class Origin(ThreadingHTTPServer):
    daemon_threads = False

    def server_bind(self):
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address

    def __init__(self, sample, direct, context):
        super().__init__((HOST, 0), Handler)
        self.paths = {(PREFIX + ("object%20one" if direct else quote(path.as_posix()))): data
                      for path, data in sample.files.items()}
        target = next(iter(self.paths)) if direct else PREFIX
        self.listener = TLSListener(self.socket, context) if context else self.socket
        scheme = "https" if context else "http"
        self.url = f"{scheme}://{HOST}:{self.server_port}{target}"
        self.delivered = []
        self.errors = []

    def get_request(self):
        try:
            return self.listener.accept()
        except OSError as exc:
            self.errors.append(f"accept failed: {exc}")
            raise

    def handle_error(self, request, client_address):
        self.errors.append("HTTP handler error: " + type(sys.exc_info()[1]).__name__)

    def healthy(self):
        check(not self.errors, "; ".join(self.errors[:3]))

    def verify(self):
        self.healthy()
        for path, data in self.paths.items():
            ranges = [(lo, hi) for url, lo, hi in self.delivered if url == path]
            end = 0
            for lo, hi in sorted(ranges):
                check(lo <= end, f"unserved gap at {path}:{end}")
                end = max(end, hi + 1)
            check(end == len(data), f"served through {end} of {len(data)} bytes at {path}")
            spans = [f"{a}-{b}" for a, b in ranges]
            if len(spans) > 8:
                spans = spans[:3] + ["..."] + spans[-3:]
            print(f"  GET {path} 206 x{len(ranges)} " + ", ".join(spans), flush=True)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 5
    disable_nagle_algorithm = True

    def log_message(self, *args):
        pass

    def send_error(self, code, message=None, explain=None):
        self.server.errors.append(f"HTTP {code} {self.command} {getattr(self, 'path', '')[:160]}")
        super().send_error(code)

    def do_GET(self):
        origin = self.server
        # BaseHTTPRequestHandler normalizes a leading double slash. Inspect
        # the original request target so an incorrect join cannot go unnoticed.
        path = normalize(self.requestline.split()[1])
        authority = f"{HOST}:{origin.server_port}"
        if self.client_address[0] != HOST or self.headers.get_all("Host") != [authority]:
            self.send_error(400)
            return
        if path not in origin.paths:
            self.send_error(404)
            return
        data = origin.paths[path]
        ranges = self.headers.get_all("Range", [])
        span = re.fullmatch(r"bytes=([0-9]+)-([0-9]*)", ranges[0]) if len(ranges) == 1 else None
        if not span:
            origin.errors.append("expected a single bytes range")
            self.send_error(416)
            return
        start = int(span[1])
        end = int(span[2]) if span[2] else len(data) - 1
        if not 0 <= start <= end < len(data):
            origin.errors.append(f"range {start}-{end} outside {len(data)} bytes")
            self.send_error(416)
            return
        self.send_response(206)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        self.wfile.write(data[start:end + 1])
        origin.delivered.append((path, start, end))


@contextmanager
def webseed(sample, direct, context):
    with Origin(sample, direct, context) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def run(binary, kind, single, direct=False, *, https=False):
    sample = Sample(kind, single, direct)
    label = "direct" if direct else ("single" if single else "multi")
    print(f"{kind} {label}", flush=True)
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        dest = base / "empty"
        dest.mkdir()
        ca, context, _ = certificates(base) if https else (None, None, None)
        with webseed(sample, direct, context) as origin:
            url = origin.url.encode()
            sample.meta[b"url-list"] = url if single else [url]
            if binary:
                meta = base / "web.torrent"
                meta.write_bytes(bencode(sample.meta))
                with clients.process([binary, "download", meta, dest, "--web-seed"], base, ca=ca) as proc:
                    status = proc.wait(timeout=clients.LIMIT)
                    origin.healthy()
                    check(status == 0, f"TypeBT exited {status} after {len(origin.delivered)} GETs")
            else:
                with qb(base, sample, dest, False, ca=ca) as (proc, _, _, records):
                    # A small transfer can finish without a distinct completed
                    # announce. Require the exact payload and a separate rehash.
                    def received():
                        origin.healthy()
                        return sample.received(dest)

                    clients.wait_for(proc, received, "byte-exact web seed payload")
                print(f"  completed event={clients.completed(records)}", end="", flush=True)
        origin.verify()
        sample.verify(dest)
        del sample.meta[b"url-list"]
        fresh = base / "recheck"
        fresh.mkdir()
        with qb(fresh, sample, dest, True):
            pass
        sample.verify(dest)
        print(f"  {sum(map(len, sample.files.values()))} bytes, fresh recheck OK", flush=True)


def main():
    check(Path.cwd() == Path("/workspace") and socket.if_nameindex() == [(1, "lo")],
          "requires offline Dogrun with private loopback")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", help="baseline or path to TypeBT")
    parser.add_argument("--kind", choices=("v1", "v2", "hybrid"))
    parser.add_argument("--https", action="store_true", help="serve web seeds with ephemeral TLS")
    args = parser.parse_args()
    binary = None if args.binary == "baseline" else Path(args.binary).resolve(strict=True)
    failures = 0
    start = time.monotonic()
    for kind in ([args.kind] if args.kind else ["v1", "v2", "hybrid"]):
        cases = [(True, False), (False, False)]
        if kind == "v1":
            cases.append((True, True))
        for single, direct in cases:
            try:
                run(binary, kind, single, direct, https=args.https)
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                print(f"  FAIL: {exc}", flush=True)
                failures += 1
    print(f"{failures} failures in {time.monotonic() - start:.2f}s")
    if failures:
        sys.exit(1)


if __name__ == "__main__":
    main()
