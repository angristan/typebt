"""Exercise a disposable TypeBT daemon and the Linux Blood window in isolation."""

import argparse
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager

DESKTOP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DESKTOP.parent / "tests"))
from lab import BLOCK, connect
from pool_peer import DATA, FastSource, piece_hash


def check(ok, message):
    if not ok:
        raise RuntimeError(message)


def encode(value):
    if isinstance(value, int):
        return b"i%d" % value + b"e"
    if isinstance(value, str):
        return encode(value.encode())
    if isinstance(value, bytes):
        return b"%d:" % len(value) + value
    if isinstance(value, list):
        return b"l" + b"".join(map(encode, value)) + b"e"
    return b"d" + b"".join(encode(k) + encode(value[k]) for k in sorted(value)) + b"e"


class Local(http.client.HTTPConnection):
    def __init__(self, state):
        super().__init__("typebt", timeout=5)
        self.path = state / "control.sock"

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(str(self.path))


class Lab:
    def __init__(self, directory):
        self.state = directory / "state"
        self.data = directory / "data"
        self.data.mkdir()

    def request(self, route, *, post=False, body=None, viewer=False, expected=200):
        token = self.state / ("viewer-token" if viewer else "token")
        check(token.stat().st_mode & 0o777 == 0o600, "unexpected token permissions")
        headers = {"Authorization": "Bearer " + token.read_text().strip()}
        if body is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(body)
        conn = Local(self.state)
        try:
            conn.request("POST" if post else "GET", "/v1/" + route, body, headers)
            reply = conn.getresponse()
            check(reply.status == expected, f"{route}: HTTP {reply.status}")
            result = json.loads(reply.read())
            if post:
                check(result["ok"] == (expected == 200), "wrong acknowledgement")
            return result
        finally:
            conn.close()

    def add(self, name, blocks, mode="seed", *, many=False, corrupt=False, stage_only=False):
        info = {"name": name, "piece length": BLOCK, "pieces": hashlib.sha1(DATA).digest() * blocks}
        if many:
            folder = self.data / name
            if mode == "seed":
                folder.mkdir()
            info["files"] = []
            for i in range(blocks):
                filename = f"Survey sheet {i + 1:03}.bin"
                info["files"].append({"length": BLOCK, "path": [filename]})
                if mode == "seed":
                    (folder / filename).write_bytes(DATA)
        else:
            info["length"] = blocks * BLOCK
            if mode == "seed":
                (self.data / name).write_bytes((bytes(BLOCK) if corrupt else DATA) * blocks)
        metadata = self.data / (name + ".torrent")
        metadata.write_bytes(encode({"info": info}))
        if stage_only:
            return hashlib.sha1(encode(info)).hexdigest()
        self.request("transfers", post=True, body={
            "metadata": str(metadata), "root": str(self.data), "mode": mode, "connect": "",
        })
        return hashlib.sha1(encode(info)).hexdigest()

    def snapshot(self, viewer=False):
        snap = self.request("snapshot", viewer=viewer)
        check(snap["read_only"] is viewer, "incorrect session access")
        return snap["transfers"]

    def snapshots_built(self):
        conn = Local(self.state)
        try:
            headers = {"Authorization": "Bearer " + (self.state / "viewer-token").read_text().strip()}
            conn.request("GET", "/metrics", headers=headers)
            response = conn.getresponse()
            check(response.status == 200, "snapshot metrics unavailable")
            counters = dict(line.split() for line in response.read().decode().splitlines()
                            if line.startswith("typebt_snapshots_total{"))
            return tuple(int(counters[f'typebt_snapshots_total{{kind="{k}"}}']) for k in ("full", "delta"))
        finally:
            conn.close()

    def wait(self, predicate):
        end = time.monotonic() + 10
        while time.monotonic() < end:
            rows = self.snapshot()
            if predicate(rows):
                return rows
            time.sleep(0.05)
        raise TimeoutError("daemon did not reach expected transfer state")


@contextmanager
def daemon(binary, lab, *, utp=False, pinned=False):
    command = [binary, "--state", lab.state, "--allow-root", lab.data, "--trust-stat", "--metrics"]
    if utp:
        command.append("--utp")
    if pinned:
        command.extend(["--interface", "lo"])
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
    )
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            check(selector.select(5), "daemon startup timed out")
        check(process.stdout.readline().startswith(b"control http://127.0.0.1:"), "daemon failed")
        address = process.stdout.readline().strip().split(b":")
        check(address[0] == b"listening 127.0.0.1", "expected loopback peer listener")
        yield int(address[1])
    finally:
        process.terminate()
        try:
            process.wait(5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        process.stdout.close()


@contextmanager
def reader(port, info_hash):
    # A real, rate-limited local peer gives the selected seed live traffic.
    with socket.create_connection(("127.0.0.1", port), timeout=3) as sock:
        with sock.makefile("rb") as stream:
            def message():
                size, = struct.unpack("!I", stream.read(4))
                check(size <= BLOCK + 9, "oversized peer message")
                return stream.read(size)

            hello = b"\x13BitTorrent protocol" + bytes(8) + bytes.fromhex(info_hash)
            sock.sendall(hello + b"-TB0001-fixture-0001")
            check(stream.read(68)[28:48] == bytes.fromhex(info_hash), "wrong peer hash")
            check(message().startswith(b"\x05"), "missing bitfield")
            sock.sendall(b"\x00\x00\x00\x01\x02")
            check(message() == b"\x01", "expected unchoke")
            stop = threading.Event()
            errors = []

            def transfer():
                try:
                    for i in range(129):
                        sock.sendall(struct.pack("!IBIII", 13, 6, i, 0, BLOCK))
                        check(message() == struct.pack("!BII", 7, i, 0) + DATA, "wrong piece")
                        if stop.wait(0.075):
                            break
                except Exception as exc:
                    errors.append(exc)

            thread = threading.Thread(target=transfer)
            thread.start()
            try:
                yield
            finally:
                stop.set()
                thread.join()
            if errors:
                raise errors[0]


def render(client, lab, directory, name, count=10, *, capture=None):
    viewer = name in ("viewer", "files", "trackers")
    role = "--viewer" if viewer else "--state"
    png = directory / ((capture or name) + ".png")
    args = [client, role, lab.state, "--headless-render", png]
    if name not in ("activity", "viewer"):
        args.append("--" + name)
    result = subprocess.run(args, timeout=20, stderr=subprocess.PIPE, text=True)
    summary = f"captured transfers={count} read_only={str(viewer).lower()}"
    if name in ("peers", "compact-peers"):
        summary += " peers=2"
    if name in ("files", "priorities"):
        summary += " offset=0 files=128"
    if name == "priorities":
        summary += " priorities=high,low,skip controls=12"
    check(result.returncode == 0 and summary in result.stderr.splitlines(),
          f"{name}: native client did not confirm the requested live view (exit {result.returncode})")
    with png.open("rb") as stream:
        check(stream.read(8) == b"\x89PNG\r\n\x1a\n", "invalid PNG")
        stream.seek(16)
        size = (1920, 1280) if name in ("compact-peers", "trackers", "add", "add-error", "magnet", "limits", "priorities") else (2640, 1680)
        check(struct.unpack("!II", stream.read(8)) == size, "unexpected viewport")
    print(name + ": " + summary)


def history_recovery(client, lab, directory):
    """Serve a real viewer snapshot with a scripted, sparse history on loopback."""
    snapshot = lab.request("snapshot", viewer=True)
    snapshot["activity_history"] = True
    row = snapshot["transfers"][0]
    route = f"/v1/transfers/{row['id']}/history"
    samples = []
    for i in range(37):
        if 19 <= i < 24:
            continue
        requests = (i * 3) % 7 if i < 35 else 0
        elapsed = 7200 if i == 24 else 1200
        samples.append(dict(
            age_ms=(36 - i) * 1200 + 420, elapsed_ms=elapsed,
            peers=4 + i % 4 if i < 36 else 0, interested=i % 4, unchoked=i % 4, requests=requests,
            uploaded=requests * BLOCK, downloaded=0, up_rate=requests * BLOCK * 1000 // elapsed,
            down_rate=0, pending=0, pending_bytes=0, reads=0, unread_bytes=0,
            upload_limited=False, interface_held=False,
        ))
    history = dict(id=row["id"], action_version=row["action_version"], samples=samples)
    token = directory / "history-token"
    token.write_text(os.urandom(32).hex())
    paths = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.headers.get("Authorization") != "Bearer " + token.read_text():
                return self.send_error(403)
            paths.append(self.path)
            now = time.time_ns() // 1_000_000
            if self.path.startswith("/v1/snapshot"):
                if name == "compact-activity":
                    # Every successful poll returns after the next one is due.
                    # The history request must still reach the worker.
                    time.sleep(1.05)
                payload = dict(snapshot, observed_ms=now, cursor=f"{len(paths):016x}")
                if name == "label-conflict" and len(paths) == 2:
                    replacement = dict(row, labels=["Archive", "Reviewed"],
                                       action_version=f"{int(row['action_version'], 16) ^ 1:016x}")
                    if "priority_version" in replacement:
                        replacement["priority_version"] = replacement["action_version"]
                    payload.update(transfers=[replacement] + snapshot["transfers"][1:])
            elif name in ("location", "compact-location", "held-location") and self.path == location_route:
                payload = detail
            elif self.path == route:
                if paths.count(route) == 1:
                    # No headers: the history deadline must release the worker.
                    self.connection.settimeout(2)
                    self.rfile.read(1)
                    return
                # The wall clock may step back after the matching snapshot.
                payload = dict(history, observed_ms=now - 10000)
                if paths.count(route) == 2:
                    payload["samples"] = samples[1:]
                if paths.count(route) == 3:
                    if name == "compact-activity":
                        # A valid response authenticated with the previous token
                        # must not populate the chart after rotation.
                        token.write_text(os.urandom(32).hex())
                    else:
                        payload["samples"] = samples[::-1]
            else:
                return self.send_error(404)
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.05,))
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            for name in ("history", "compact-activity"):
                png = directory / (name + ".png")
                args = [client, url, token, "--headless-render", png]
                if name == "compact-activity":
                    args.append("--compact-activity")
                paths.clear()
                result = subprocess.run(args, timeout=15, stderr=subprocess.PIPE, text=True)
                check(result.returncode == 0 and "daemon samples=32" in result.stderr.splitlines(),
                      f"{name}: history did not recover")
                check(len(paths) == 8 and paths[1::2] == [route] * 4 and
                      all(p.startswith("/v1/snapshot") for p in paths[::2]),
                      "expected one selected history request per snapshot")
                check(png.is_file(), f"missing {name} capture")
            # Script both roles against the same snapshot, including on daemons
            # that predate labels. These captures must never submit a write.
            snapshot["transfer_labels"] = True
            for i, transfer in enumerate(snapshot["transfers"]):
                transfer["labels"] = ["Research", "North Sea", "Été"] if i == 0 else []
            for name in ("labels", "compact-labels", "label-conflict"):
                snapshot["read_only"] = name == "labels"
                png = directory / (name + ".png")
                paths.clear()
                args = [client, url, token, "--headless-render", png, "--" + name]
                result = subprocess.run(args, timeout=15, stderr=subprocess.PIPE, text=True)
                summary = f"captured transfers={len(snapshot['transfers'])} read_only={str(snapshot['read_only']).lower()}"
                expected = ["/v1/snapshot"]
                if name == "label-conflict":
                    expected.append("/v1/snapshot?since=0000000000000001")
                check(result.returncode == 0 and summary in result.stderr.splitlines() and paths == expected,
                      f"{name}: expected label inspector without writes")
                with png.open("rb") as stream:
                    stream.seek(16)
                    size = (2640, 1680) if name == "labels" else (1920, 1280)
                    check(struct.unpack("!II", stream.read(8)) == size, "unexpected labels viewport")
            snapshot["locations"] = True
            snapshot["read_only"] = False
            transfers = snapshot["transfers"]
            sample = next(t for t in transfers if t["name"] == "Transit network.osm")
            sample["location"] = dict(kind="file", status="ready", checked_bytes=0)
            snapshot["transfers"] = [sample] + [t for t in transfers if t is not sample]
            location_route = f"/v1/transfers/{sample['id']}/location"
            detail = dict(id=sample["id"], name=sample["name"], version=sample["action_version"],
                          root="/data/Field recordings/Originals", location=sample["location"],
                          target="", ticket="", message="")
            for name in ("location", "compact-location", "held-location"):
                if name == "held-location":
                    sample["location"]["status"] = "held"
                    sample["state"] = "error"
                    detail.update(target="/data/Archive/Coastal survey/Verified copies", ticket="cccccccccccccccc")
                paths.clear()
                png = directory / (name + ".png")
                args = [client, url, token, "--headless-render", png, "--" + name]
                result = subprocess.run(args, timeout=15, stderr=subprocess.PIPE, text=True)
                check(result.returncode == 0 and paths == ["/v1/snapshot", location_route]
                      and "/data/" not in result.stderr, f"{name}: expected a private read-only preview")
                with png.open("rb") as stream:
                    stream.seek(16)
                    size = (2640, 1680) if name == "location" else (1920, 1280)
                    check(struct.unpack("!II", stream.read(8)) == size, "unexpected location viewport")
        finally:
            server.shutdown()
            thread.join()
    print("Desktop Activity: timeout, token rotation, invalid order and recovery with 32 daemon samples")


def dht_download(node, lab, digest):
    """Script the daemon's read-only KRPC exchange on private loopback."""
    route = f"transfers/{digest}"
    target = bytes.fromhex(digest)
    token = b"desktop"
    node_id = hashlib.sha1(b"desktop fixture").digest()
    node.settimeout(5)

    def transfer(rows):
        return next(r for r in rows if r["id"] == digest)

    def query(method):
        raw, sender = node.recvfrom(1501)
        # Match the entire bencoded query, leaving only the binary IDs variable.
        ids = re.fullmatch(rb"d1:ad2:id20:(.{20}).*1:t12:(.{12})1:y1:qe", raw, re.S)
        check(ids and sender == ("127.0.0.1", transfer(lab.snapshot())["listen_port"]),
              "unexpected DHT query or sender")
        identity, tx = ids.groups()
        args = {"id": identity, "info_hash": target}
        if method == "get_peers":
            args["want"] = ["n4"]
        else:
            args.update(port=sender[1], token=token)
        check(raw == encode({"a": args, "q": method, "ro": 1, "t": tx, "y": "q"}),
              f"invalid {method} query")
        return tx, sender

    def reply(request, **fields):
        tx, sender = request
        node.sendto(encode({"t": tx, "y": "r", "r": {"id": node_id, **fields}}), sender)

    pending = query("get_peers")
    lab.request(route + "/pause", post=True)
    paused = transfer(lab.wait(lambda rows: transfer(rows)["state"] == "paused"))
    check(paused["dht_status"] == "Discovery paused", "DHT did not pause")
    # A late reply must trigger neither an announce nor a peer connection.
    with socket.create_server(("127.0.0.1", 0)) as listener, selectors.DefaultSelector() as events:
        events.register(listener, selectors.EVENT_READ)
        events.register(node, selectors.EVENT_READ)
        contact = socket.inet_aton("127.0.0.1") + struct.pack("!H", listener.getsockname()[1])
        reply(pending, token=token, values=[contact])
        check(not events.select(2.2), "DHT contact while paused")
    keys = ("dht_queries", "dht_replies", "dht_dials", "dht_timeouts")
    after = transfer(lab.snapshot(viewer=True))
    check(after["state"] == "paused" and all(after.get(k) == paused.get(k) for k in keys),
          "DHT counters changed while paused")
    lab.request(route + "/resume", post=True)
    # Hold the peer handshake until the daemon has processed the announce.
    # A fast loopback download can otherwise finish during the lookup.
    with socket.create_server(("127.0.0.1", 0)) as source:
        source.settimeout(5)
        contact = socket.inet_aton("127.0.0.1") + struct.pack("!H", source.getsockname()[1])
        reply(query("get_peers"), token=token, values=[contact])
        reply(query("announce_peer"))
        lab.wait(lambda rows: transfer(rows)["dht_status"] == "Announce confirmed")
        with source.accept()[0] as peer, peer.makefile("rb") as stream:
            peer.settimeout(5)
            hello = b"\x13BitTorrent protocol" + bytes(8) + target
            check(stream.read(68)[28:48] == target, "DHT peer requested another torrent")
            peer.sendall(hello + b"-TB0001-dht-seed-001" + struct.pack("!IBBIB", 2, 5, 0xf0, 1, 1))
            served = set()
            while len(served) < 4:
                size, = struct.unpack("!I", stream.read(4))
                check(size <= 64, "unexpected DHT peer message")
                message = stream.read(size)
                if message[:1] != b"\x06":
                    continue
                index, offset, length = struct.unpack("!III", message[1:])
                check(index < 4 and offset == 0 and length == BLOCK, "unexpected block request")
                peer.sendall(struct.pack("!IBII", 9 + BLOCK, 7, index, offset) + DATA)
                served.add(index)
            row = transfer(lab.wait(lambda rows: transfer(rows)["state"] == "seeding"))
    check(row["dht"] and row["dht_status"] == "Announce confirmed"
          and [row[k] for k in keys[:3]] == [3, 2, 1]
          and row.get("dht_timeouts", 0) == 0, "unexpected DHT accounting")
    print(f"DHT: {row['dht_status']}, 3 queries, 2 replies, 1 dial, "
          f"timeouts={row.get('dht_timeouts', 'unreported')}; paused UDP/TCP quiet for 2.2 s")


@contextmanager
def magnet_seed(binary, source):
    name = "Magnet.bin"
    digest = source.add(name, 4, stage_only=True)
    args = [binary, "seed", source.data / (name + ".torrent"), source.data]
    with subprocess.Popen(args, stdout=subprocess.PIPE, bufsize=0) as process:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                deadline = time.monotonic() + 5
                while selector.select(max(0, deadline - time.monotonic())):
                    line = process.stdout.readline()
                    check(line, "magnet seed exited before listening")
                    match = re.fullmatch(rb"listening (127\.0\.0\.1:\d+)", line.strip())
                    if match:
                        yield digest, match[1].decode()
                        return
                raise TimeoutError("magnet seed startup timed out")
        finally:
            process.terminate()
            try:
                process.wait(5)
            except subprocess.TimeoutExpired:
                process.kill()


def discovery(binary, lab, directory, client):
    # Independent sources: manual peer, tracker, HTTP mirror and UDP DHT.
    source = directory / "source"
    source.mkdir()
    seed = Lab(source)
    with daemon(binary, seed) as port:
        manual = seed.add("Manual.bin", 4)
        tracked = seed.add("Tracked.bin", 4)
        digest = lab.add("DHT.bin", 4, mode="download", stage_only=True)
        seed.wait(lambda rows: len(rows) == 2 and all(r["state"] == "seeding" for r in rows))
        shutil.copyfile(seed.data / "Manual.bin.torrent", lab.data / "Manual.bin.torrent")
        peers = socket.inet_aton("127.0.0.1") + struct.pack("!H", port)

        class Tracker(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            protocol_version = "HTTP/1.1"
            timeout = 5

            def do_GET(self):
                if self.path == "/Web.bin":
                    chunk = self.headers.get("Range", "")
                    match = re.fullmatch(r"bytes=(\d+)-(\d+)", chunk)
                    if not match:
                        self.send_error(416)
                        return
                    start, end = map(int, match.groups())
                    data = DATA * 4
                    if not 0 <= start <= end < len(data):
                        self.send_error(416)
                        return
                    body = data[start:end + 1]
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
                elif self.path.startswith("/announce?"):
                    body = encode({"interval": 60, "peers": peers})
                    self.send_response(200)
                else:
                    self.send_error(404)
                    return
                self.send_header("Connection", "close")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        with HTTPServer(("127.0.0.1", 0), Tracker) as server:
            url = f"http://127.0.0.1:{server.server_port}/announce"
            raw = (seed.data / "Tracked.bin.torrent").read_bytes()
            (lab.data / "Tracked.bin.torrent").write_bytes(b"d8:announce" + encode(url) + raw[1:])
            info = {"name": "Web.bin", "length": 4 * BLOCK, "piece length": BLOCK,
                    "pieces": hashlib.sha1(DATA).digest() * 4}
            web = hashlib.sha1(encode(info)).hexdigest()
            mirror = f"http://127.0.0.1:{server.server_port}/Web.bin"
            (lab.data / "Web.bin.torrent").write_bytes(encode({"info": info, "url-list": mirror}))
            thread = threading.Thread(target=server.serve_forever, args=(0.05,))
            thread.start()
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as node:
                    node.bind(("127.0.0.1", 0))
                    cli = binary.with_name(binary.name.replace("typebtd", "typebt", 1))
                    with magnet_seed(cli, seed) as (magnet, address):
                        native_actions(lab, directory, port, node.getsockname()[1], magnet, address)
                        dht_download(node, lab, digest)
                        rows = lab.wait(lambda rows: any(r["id"] == magnet and r["state"] == "seeding"
                                                         for r in rows))
                        row = next(r for r in rows if r["id"] == magnet)
                        check(row["pex"] and not row.get("dht") and not row.get("web_seed") and not row["tracker_count"]
                              and row["verified_bytes"] == row["downloaded"] == 4 * BLOCK
                              and (lab.data / "Magnet.bin").read_bytes() == DATA * 4, "magnet import mismatch")
                        lab.request(f"transfers/{magnet}/remove", post=True)
                        print("Desktop magnet: public metadata and 64 KiB from a real TCP seed verified")
                rows = lab.wait(lambda rows: len(rows) == 4 and all(r["state"] == "seeding" for r in rows))
                check({r["id"] for r in rows} == {manual, tracked, web, digest}, "unexpected download hashes")
                for row in rows:
                    check(row["verified_bytes"] == row["downloaded"] == 4 * BLOCK, "incomplete download")
                    check((row["tracker_success"] > 0) == (row["id"] == tracked), "wrong discovery path")
                    check((lab.data / row["name"]).read_bytes() == DATA * 4, "published data mismatch")
                    if row["id"] == web:
                        check(row["web_seed_bytes"] == 4 * BLOCK and row["web_seed_requests"] > 0
                              and row["web_seed_failures"] == 0 and row["web_seed_mirrors"] == 1
                              and row.get("web_seed_https", 0) == 0, "web seed accounting mismatch")
                    elif row["id"] != digest:
                        lab.request(f"transfers/{row['id']}/remove", post=True)
                check(lab.snapshot(viewer=True)[0]["id"] == digest, "unexpected Discovery selection")
                render(client, lab, directory, "trackers", count=2)
                (directory / "trackers.png").rename(directory / "dht.png")
                lab.request(f"transfers/{digest}/remove", post=True)
                lab.wait(lambda rows: len(rows) == 1 and rows[0]["id"] == web)
                render(client, lab, directory, "trackers", count=1)
                lab.request(f"transfers/{web}/remove", post=True)
                print("Desktop imports: direct peer, tracker, HTTP web seed and DHT (64 KiB each) verified and published")
            finally:
                server.shutdown()
                thread.join()


def native_actions(lab, directory, port, node_port, magnet, address):
    # Compile a test-only entry alongside the real reducer and HTTP transport.
    (directory / "state-alias").symlink_to(lab.state, target_is_directory=True)
    lab.add("Operator controls.bin", 2, stage_only=True)
    for folder in ("copy", "moved"):
        (lab.data / folder).mkdir()
    shutil.copyfile(lab.data / "Operator controls.bin", lab.data / "copy/Operator controls.bin")
    private_info = {"name": "Private.bin", "length": BLOCK, "piece length": BLOCK,
                    "pieces": hashlib.sha1(DATA).digest(), "private": 1}
    (lab.data / "Private.bin.torrent").write_bytes(encode({
        "info": private_info, "announce": "http://127.0.0.1:1/announce",
    }))
    workspace = directory / "check"
    shutil.copytree(DESKTOP / "app", workspace / "app")
    for name in ("package.lock", "workspace.blood"):
        shutil.copyfile(DESKTOP / name, workspace / name)
    shutil.copyfile(DESKTOP / "tests/commands.blood", workspace / "app/commands_tests.blood")
    subprocess.run(
        ["blood", "--frozen", "test", "--engine", "native", "-k", "disposable Unix daemon"],
        cwd=workspace, check=True, timeout=90,
        env={**os.environ, "TYPEBT_TEST_DIR": str(directory), "TYPEBT_TEST_PEER": f"127.0.0.1:{port}",
             "TYPEBT_TEST_HASH": magnet, "TYPEBT_TEST_SOURCE": address,
             "TYPEBT_TEST_DHT": f"127.0.0.1:{node_port}", "BLOOD_DB": str(directory / "db")},
    )
    check((lab.data / "Operator controls.bin").read_bytes() == DATA * 2, "native removal changed payload")


def peer_review(client, lab, directory, port, binary):
    # Keep one TCP reader active while a second daemon connects over µTP.
    # Both seeds have the same generated metadata, so their connection can
    # stay idle without racing a small download to completion.
    target = directory / "utp"
    target.mkdir()
    other = Lab(target)
    with daemon(binary, other, utp=True):
        name = "Coastal survey · Atlas"
        other.add(name, 129, many=True, stage_only=True)
        other.request("transfers", post=True, body={
            "metadata": str(other.data / (name + ".torrent")), "root": str(other.data),
            "mode": "seed", "connect": f"127.0.0.1:{port}",
        })
        rows = lab.wait(lambda rows: {p.get("transport") for p in rows[0]["peer_list"]} == {"tcp", "utp"})
        peers = rows[0]["peer_list"]
        check(all(p["protocol"] == "v1" for p in peers), "expected generated v1 peers")
        check(any(p["transport"] == "utp" and p["utp_window"] > 0 for p in peers), "missing µTP window")
        for peer in peers:
            expected = 1200 if peer["transport"] == "utp" else None
            check(peer.get("utp_payload_limit") == expected, "wrong µTP payload ceiling")
        lab.wait(lambda rows: any(p["transport"] == "tcp" and p["up_rate"] > 0
                                  for p in rows[0]["peer_list"]))
        render(client, lab, directory, "peers")
        render(client, lab, directory, "compact-peers")


def peer_waits(client, lab, directory, port):
    # Two equal pieces each need the whole pool. Commit a short tail so
    # both sources can also compete for a real upload slot.
    size = 64 * 1024 * 1024
    info = {"name": "Acoustic survey.flac", "length": 2 * size + BLOCK, "piece length": size,
            "pieces": piece_hash(size) * 2 + hashlib.sha1(DATA).digest()}
    digest = hashlib.sha1(encode(info)).digest()
    meta = lab.data / "survey.torrent"
    meta.write_bytes(encode({"info": info}))
    lab.request("limits", post=True, body={**lab.request("limits"), "upload_kib_s": 1})
    lab.request("transfers", post=True, body={
        "metadata": str(meta), "root": str(lab.data), "mode": "download", "connect": "",
    })
    lab.wait(lambda rows: rows and rows[0]["state"] == "downloading")

    with connect(port) as tail:
        seed = FastSource(tail)
        seed.offer(digest, 32, identity=2)
        seed.finish(BLOCK, piece=2)
        lab.wait(lambda rows: rows[0]["verified_pieces"] == 1)
    lab.wait(lambda rows: rows[0]["peers"] == 0)
    with connect(port) as a, connect(port) as b:
        first, second = FastSource(a), FastSource(b)
        first.offer(digest, 128, committed=32)
        first.hold_first_block()
        lab.wait(lambda rows: rows[0]["peer_list"][0].get("waiting_for_unchoke"))
        second.offer(digest, 64, committed=32, identity=1)
        check(second.receive() == b"\x03", "full pool should yield the second turn")
        first.message(b"\x02")
        check(first.receive() == b"\x01", "expected first upload slot")
        second.message(b"\x02")
        rows = lab.wait(lambda rows: any(p.get("waiting_for_slot") and p.get("waiting_for_buffer")
                                         for p in rows[0]["peer_list"]))
        check(rows[0]["outstanding"] == 0 and rows[0]["unchoked"] == 1, "wrong slot or request count")
        for name in ("peers", "compact-peers"):
            render(client, lab, directory, name, count=1, capture="waiting-" + name)


def priority_review(client, lab, directory, source_port):
    name = "Coastal survey · Field notes"
    digest = lab.add(name, 129, "download", many=True, stage_only=True)
    lab.request("transfers/paused", post=True, body={
        "metadata": str(lab.data / (name + ".torrent")), "root": str(lab.data), "mode": "download",
        "connect": f"127.0.0.1:{source_port}",
    })
    route = f"transfers/{digest}/"
    row = lab.wait(lambda rows: rows and rows[0]["id"] == digest and rows[0]["state"] == "paused")[0]
    check(row["files_deferred"] and not row["files"], "expected paused import with deferred files")
    version = row["priority_version"]
    check(row.get("can_select_files"), "paused download should allow file selection")
    for index, value in ((128, "high"), (1, "low"), (0, "high"), (2, "skip")):
        offset = index // 128 * 128
        page = lab.request(route + f"files?offset={offset}")
        check(page.get("can_select_files") and page["priority_version"] == version
              and page["files"][index - offset]["priority"] == "normal",
              "unexpected priority before edit")
        body = {"index": index, "version": version, "priority": value}
        lab.request(route + "priority", post=True, body=body)
        lab.request(route + "priority", post=True, body={**body, "priority": "normal"}, expected=409)
        updated = lab.wait(lambda rows: rows[0]["priority_version"] != version)[0]
        version = updated["priority_version"]
        page = lab.request(route + f"files?offset={offset}", viewer=True)
        check(updated["state"] == "paused" and page["priority_version"] == version
              and page["files"][index - offset]["priority"] == value, "priority not visible to viewer")
    selection = updated["selection"]
    check(page["selection"] == selection and page["files"][2]["skipped"] and selection["skipped_files"] == 1
          and selection["selected_bytes"] == selection["required_bytes"] == 128 * BLOCK
          and selection["required_pieces"] == 128, "unexpected file selection")
    render(client, lab, directory, "priorities", count=1)
    lab.request(route + "resume", post=True, body={"version": version})
    shared = lab.wait(lambda rows: rows[0]["state"] == "sharing")[0]
    check(shared["selection"] == selection and not shared.get("can_select_files") and "priority_version" not in shared
          and shared["verified_bytes"] == 128 * BLOCK and shared["verified_pieces"] == 128,
          "published selection should share only the required pieces")
    page = lab.request(route + "files?offset=0", viewer=True)
    check(page["selection"] == selection and page["files"][2]["skipped"] and "priority" not in page["files"][2],
          "skipped file must remain visible after publication")
    for i in range(129):
        path = lab.data / name / f"Survey sheet {i + 1:03}.bin"
        check(not path.exists() if i == 2 else path.read_bytes() == DATA, "unexpected selected payload")
    render(client, lab, directory, "files", count=1, capture="sharing")
    lab.request(route + "remove", post=True)
    lab.wait(lambda rows: not rows)


def exercise(client, lab, port, directory, peer_binary):
    first = lab.add("Coastal survey · Atlas", 129, many=True)
    test = lab.add("Operator controls.bin", 2)
    route = f"transfers/{test}/"
    lab.request(route + "pause", post=True, viewer=True, expected=403)
    for action in ("pause", "resume", "recheck", "remove"):
        lab.request(route + action, post=True)
    check((lab.data / "Operator controls.bin").read_bytes() == DATA * 2, "removal changed payload")
    lab.add("Field recordings · Winter", 1536, "download")
    paused = lab.add("Transit network.osm", 128)
    lab.request(f"transfers/{paused}/pause", post=True)
    lab.add("Survey archive.tar", 48, corrupt=True)
    lab.add("Observatory logs.csv", 192)
    lab.add("Elevation model.tif", 2048, "download")
    lab.add("Weather stations.json", 7)
    lab.add("Bathymetry · North Atlantic · 2026 edition · Complete collection", 512)
    lab.add("Estuary samples.zip", 56)
    lab.add("Rivers and watersheds.gpkg", 684, "download")
    lab.wait(lambda rows: len(rows) == 10 and rows[0]["id"] == first and
             {"paused", "error", "downloading", "seeding"} <= {r["state"] for r in rows}
             and not any(r["state"] == "checking" for r in rows))
    row = lab.snapshot(viewer=True)[0]
    check(row["reused_pieces"] == row["reused_bytes"] == 0, "unexpected fresh checkpoint")
    for action in ("pause", "resume"):
        lab.request(f"transfers/{first}/{action}", post=True)
    lab.wait(lambda rows: rows[0]["state"] == "seeding")
    row = lab.snapshot(viewer=True)[0]
    check((row["reused_pieces"], row["reused_bytes"]) == (129, 129 * BLOCK),
          "private seed checkpoint did not restore")
    check(row["files_deferred"] and row["files"] == [] and row["file_count"] == 129, "expected deferred files")
    for offset, size in ((0, 128), (128, 1)):
        page = lab.request(f"transfers/{first}/files?offset={offset}", viewer=True)
        check(page["offset"] == offset and len(page["files"]) == size and page["file_count"] == 129,
              "wrong file page")
    with reader(port, first):
        rows = lab.wait(lambda rows: rows[0]["up_rate"] > 0 and rows[0]["interested"] == 1
                        and rows[0]["upload_state"] == "sending")
        check((rows[0]["heading"], rows[0]["inspect"], rows[0]["upload_state"]) ==
              ("Uploading", "peers", "sending"), "unexpected upload diagnosis")
        io = rows[0]["io"]
        check(all(isinstance(io.get(key), int) and io[key] >= 0
                  for key in ("request_age_ms", "upload_age_ms", "read_age_ms")),
              "incomplete live upload timing")
        check(io["pending_bytes"] == rows[0]["peer_list"][0]["pending_bytes"],
              "peer upload queue differs from transfer")
        for name in ("activity", "dark"):
            full, delta = lab.snapshots_built()
            render(client, lab, directory, name)
            after_full, after_delta = lab.snapshots_built()
            check(after_full == full + 1 and after_delta >= delta + 2, "native client did not follow its cursor")
        render(client, lab, directory, "files")
    lab.wait(lambda rows: not rows[0]["peer_list"])
    render(client, lab, directory, "viewer")
    history_recovery(client, lab, directory)
    saved = lab.request("snapshot").get("limits")
    if saved:
        # Match the usual capture draft. The preview must still show an
        # editable change, without submitting anything to the daemon.
        lab.request("limits", post=True, body={**saved, "download_kib_s": 8192, "upload_kib_s": 1024})
        current = lab.request("limits")
    render(client, lab, directory, "limits")
    if saved:
        check(lab.request("limits") == current, "limits preview mutated the daemon")
        lab.request("limits", post=True, body={**saved, "version": current["version"]})
    render(client, lab, directory, "add")
    render(client, lab, directory, "add-error")
    render(client, lab, directory, "magnet")
    if peer_binary:
        with reader(port, first):
            peer_review(client, lab, directory, port, peer_binary)
    for i in range(55):
        lab.add(f"Map tile {i:02}.bin", 1)
    rows = lab.snapshot()
    check(len(rows) == 65 and all(r["files_deferred"] and not r["files"] for r in rows),
          "large sessions must defer even single-file rows")
    print("Unix socket, control actions, local peer and both deferred-file thresholds passed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--daemon", type=Path, default=DESKTOP.parent / "build/typebtd")
    parser.add_argument("--client", type=Path, default=DESKTOP / ".tools/typebt-desktop")
    parser.add_argument("--native-actions", action="store_true", help="also compile and run the Blood command test")
    parser.add_argument("--utp-peers", action="store_true", help="exercise a dual TCP/µTP listener")
    parser.add_argument("--review", action="store_true", help="keep PNGs in desktop/.tools/review/")
    args = parser.parse_args()
    check(socket.if_nameindex() == [(1, "lo")], "use an isolated network with loopback only")
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="typebt-") as temp:
        directory = Path(temp).resolve()
        lab = Lab(directory)
        binary = args.daemon.resolve()
        if args.native_actions:
            with daemon(binary, lab):
                capabilities = lab.request("snapshot")
                discovery(binary, lab, directory, args.client.resolve())
                if capabilities.get("locations"):
                    check((lab.data / "moved/Operator controls.bin").read_bytes() == DATA * 2,
                          "native move changed the verified copy")
                    print("Desktop location: operator relink and move, viewer denial and stale retry verified")
                if capabilities.get("transfer_labels"):
                    print("Desktop labels: operator edits, rotation, delta, viewer read, 403 and stale 409 verified")
                if "limits" in capabilities:
                    saved = lab.request("snapshot", viewer=True)["limits"]
                    check((saved["upload_kib_s"], saved["download_kib_s"]) == (4096, 16384),
                          "desktop limits did not survive the transfer actions")
                    lab.request("limits", post=True, body={**saved, "upload_kib_s": 0, "download_kib_s": 0})
                    reset = lab.request("snapshot")["limits"]
                    check(reset["version"] != saved["version"] and reset["upload_kib_s"] == reset["download_kib_s"] == 0,
                          "could not restore unlimited rates before the upload review")
                    print("Desktop limits: operator save, delta, viewer read, 403 and stale 409 verified")
        target = directory / "priority"
        target.mkdir()
        pinned = Lab(target)
        source = directory / "priority-source"
        source.mkdir()
        seed = Lab(source)
        with daemon(binary, pinned, pinned=True) as pinned_port, daemon(binary, seed) as source_port:
            snap = pinned.request("snapshot")
            check(snap.get("interface") == "lo" and snap.get("interface_status") == "bound",
                  "expected swarm bound to loopback")
            check(snap.get("paused_import") is True, "daemon does not advertise paused imports")
            seed.add("Coastal survey · Field notes", 129, many=True)
            seed.wait(lambda rows: rows and rows[0]["state"] == "seeding")
            priority_review(args.client.resolve(), pinned, directory, source_port)
            if "limits" in snap:
                peer_waits(args.client.resolve(), pinned, directory, pinned_port)
        with daemon(binary, lab, utp=args.utp_peers) as port:
            exercise(args.client.resolve(), lab, port, directory, binary if args.utp_peers else None)
        if args.review:
            review = DESKTOP / ".tools/review"
            review.mkdir(exist_ok=True)
            names = ["location", "compact-location", "held-location", "labels", "compact-labels", "label-conflict", "history", "compact-activity",
                     "activity", "dark", "files", "viewer", "add", "add-error", "magnet", "limits",
                     "priorities", "sharing"]
            if args.native_actions:
                names.extend(["trackers", "dht"])
            if args.utp_peers:
                names.extend(["peers", "compact-peers"])
            if "limits" in snap:
                names.extend(["waiting-peers", "waiting-compact-peers"])
            for name in names:
                image = directory / (name + ".png")
                (review / image.name).write_bytes(image.read_bytes())


if __name__ == "__main__":
    main()
