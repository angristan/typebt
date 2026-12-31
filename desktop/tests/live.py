"""Exercise a disposable TypeBT daemon and the Linux Blood window in isolation."""

import argparse
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import selectors
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager

DESKTOP = Path(__file__).resolve().parents[1]
BLOCK = 16 * 1024
DATA = bytes(range(256)) * 64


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
            folder.mkdir()
            info["files"] = []
            for i in range(blocks):
                filename = f"Survey sheet {i + 1:03}.bin"
                info["files"].append({"length": BLOCK, "path": [filename]})
                (folder / filename).write_bytes(DATA)
        else:
            info["length"] = blocks * BLOCK
            if mode == "seed":
                (self.data / name).write_bytes((bytes(BLOCK) if corrupt else DATA) * blocks)
        metadata = self.data / (name + ".torrent")
        metadata.write_bytes(encode({"info": info}))
        if stage_only:
            return
        self.request("transfers", post=True, body={
            "metadata": str(metadata), "root": str(self.data), "mode": mode, "connect": "",
        })
        return hashlib.sha1(encode(info)).hexdigest()

    def snapshot(self, viewer=False):
        snap = self.request("snapshot", viewer=viewer)
        check(snap["read_only"] is viewer, "incorrect session access")
        return snap["transfers"]

    def wait(self, predicate):
        end = time.monotonic() + 10
        while time.monotonic() < end:
            rows = self.snapshot()
            if predicate(rows):
                return rows
            time.sleep(0.05)
        raise TimeoutError("daemon did not reach expected transfer state")


@contextmanager
def daemon(binary, lab, *, utp=False):
    process = subprocess.Popen(
        [binary, "--state", lab.state, "--allow-root", lab.data] + (["--utp"] if utp else []),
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


def render(client, lab, directory, name):
    viewer = name in ("viewer", "files", "trackers")
    role = "--viewer" if viewer else "--state"
    png = directory / (name + ".png")
    args = [client, role, lab.state, "--headless-render", png]
    if name not in ("activity", "viewer"):
        args.append("--" + name)
    result = subprocess.run(args, timeout=20, stderr=subprocess.PIPE, text=True)
    summary = f"captured transfers=10 read_only={str(viewer).lower()}"
    if name in ("peers", "compact-peers"):
        summary += " peers=2"
    if name == "files":
        summary += " offset=0 files=128"
    check(result.returncode == 0 and summary in result.stderr.splitlines(),
          f"{name}: native client did not confirm the requested live view (exit {result.returncode})")
    with png.open("rb") as stream:
        check(stream.read(8) == b"\x89PNG\r\n\x1a\n", "invalid PNG")
        stream.seek(16)
        size = (1920, 1280) if name in ("compact-peers", "trackers", "add") else (2640, 1680)
        check(struct.unpack("!II", stream.read(8)) == size, "unexpected viewport")
    print(name + ": " + summary)


def discovery(binary, lab, directory):
    # Two distinct hashes and two independent discovery paths. Only the
    # loopback tracker gives the downloader the endpoint for Tracked.bin.
    source = directory / "source"
    source.mkdir()
    seed = Lab(source)
    with daemon(binary, seed) as port:
        manual = seed.add("Manual.bin", 4)
        tracked = seed.add("Tracked.bin", 4)
        seed.wait(lambda rows: len(rows) == 2 and all(r["state"] == "seeding" for r in rows))
        shutil.copyfile(seed.data / "Manual.bin.torrent", lab.data / "Manual.bin.torrent")
        peers = socket.inet_aton("127.0.0.1") + struct.pack("!H", port)

        class Tracker(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                body = encode({"interval": 60, "peers": peers})
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        with HTTPServer(("127.0.0.1", 0), Tracker) as server:
            url = f"http://127.0.0.1:{server.server_port}/announce"
            raw = (seed.data / "Tracked.bin.torrent").read_bytes()
            (lab.data / "Tracked.bin.torrent").write_bytes(b"d8:announce" + encode(url) + raw[1:])
            thread = threading.Thread(target=server.serve_forever, args=(0.05,))
            thread.start()
            try:
                native_actions(lab, directory, port)
                rows = lab.wait(lambda rows: len(rows) == 2 and all(r["state"] == "seeding" for r in rows))
                check({r["id"] for r in rows} == {manual, tracked}, "unexpected download hashes")
                for row in rows:
                    check(row["verified_bytes"] == row["downloaded"] == 4 * BLOCK, "incomplete download")
                    check((row["tracker_success"] > 0) == (row["id"] == tracked), "wrong discovery path")
                    check((lab.data / row["name"]).read_bytes() == DATA * 4, "published data mismatch")
                    lab.request(f"transfers/{row['id']}/remove", post=True)
                print("Desktop imports: direct peer and tracker downloads verified and published")
            finally:
                server.shutdown()
                thread.join()

def native_actions(lab, directory, port):
    # Compile a test-only entry alongside the real reducer and HTTP transport.
    (directory / "state-alias").symlink_to(lab.state, target_is_directory=True)
    lab.add("Operator controls.bin", 2, stage_only=True)
    workspace = directory / "check"
    shutil.copytree(DESKTOP / "app", workspace / "app")
    for name in ("package.lock", "workspace.blood"):
        shutil.copyfile(DESKTOP / name, workspace / name)
    shutil.copyfile(DESKTOP / "tests/commands.blood", workspace / "app/commands_tests.blood")
    subprocess.run(
        ["blood", "--frozen", "test", "--engine", "native", "-k", "disposable Unix daemon"],
        cwd=workspace, check=True, timeout=90,
        env={**os.environ, "TYPEBT_TEST_DIR": str(directory), "TYPEBT_TEST_PEER": f"127.0.0.1:{port}", "BLOOD_DB": str(directory / "db")},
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
        lab.wait(lambda rows: any(p["transport"] == "tcp" and p["up_rate"] > 0
                                  for p in rows[0]["peer_list"]))
        render(client, lab, directory, "peers")
        render(client, lab, directory, "compact-peers")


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
    check(row["files_deferred"] and row["files"] == [] and row["file_count"] == 129, "expected deferred files")
    for offset, size in ((0, 128), (128, 1)):
        page = lab.request(f"transfers/{first}/files?offset={offset}", viewer=True)
        check(page["offset"] == offset and len(page["files"]) == size and page["file_count"] == 129,
              "wrong file page")
    with reader(port, first):
        lab.wait(lambda rows: rows[0]["up_rate"] > 0 and rows[0]["interested"] == 1)
        for name in ("activity", "dark", "files"):
            render(client, lab, directory, name)
    lab.wait(lambda rows: not rows[0]["peer_list"])
    render(client, lab, directory, "viewer")
    render(client, lab, directory, "add")
    render(client, lab, directory, "trackers")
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
                discovery(binary, lab, directory)
        with daemon(binary, lab, utp=args.utp_peers) as port:
            exercise(args.client.resolve(), lab, port, directory, binary if args.utp_peers else None)
        if args.review:
            review = DESKTOP / ".tools/review"
            review.mkdir(exist_ok=True)
            names = ["activity", "dark", "files", "viewer"]
            if args.utp_peers:
                names.extend(["peers", "compact-peers"])
            for name in names:
                image = directory / (name + ".png")
                (review / image.name).write_bytes(image.read_bytes())


if __name__ == "__main__":
    main()
