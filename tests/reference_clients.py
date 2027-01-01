r"""Offline BEP 3 checks. Run only in Dogrun with its private loopback.

dogrun --no-cache --packages qbittorrent-nox,transmission_4,python3 -- \
    python3 -I -B tests/reference_clients.py baseline
Replace baseline with inbound, outbound, download, relay or all followed by ./typebt.
Directions refer to the TCP connection made by TypeBT when seeding.
Inbound strictly requires the client to dial the seed from a compact announce.
Transmission 4.1.4 filters loopback addresses from tracker replies. For a
direct Transmission-initiated transfer via its own saved peer cache, run
tests/reference_transmission.py ./typebt. Here baseline and all use the
explicitly labeled relay case in place of inbound for Transmission.
Use inbound ./typebt --client transmission to retest native discovery. The relay
opens both sockets and checks the seed's advertised handshake flags.
"""

import argparse
import os
import select
import socket
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from interop import listening_port
from lab import HOST, PROTOCOL, Fixture, Leecher, Seeder, Wire, bencode, check, connect, listen, tracker

CLIENTS = ("qbittorrent", "transmission")
MODES = ("inbound", "outbound", "download")
LIMIT = 25


@contextmanager
def process(args, home, *, stdout=subprocess.DEVNULL, ca=None):
    # No inherited client settings, proxy variables, credentials or profile.
    env = {"HOME": str(home), "PATH": os.environ["PATH"], "TMPDIR": str(home)}
    if ca is not None:
        env["SSL_CERT_FILE"] = str(ca)
    with subprocess.Popen(args, cwd=home, env=env, stdin=subprocess.DEVNULL,
                          stdout=stdout, stderr=subprocess.DEVNULL) as child:
        try:
            yield child
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()


def wait_for(child, ready, description):
    deadline = time.monotonic() + LIMIT
    while time.monotonic() < deadline:
        check(child.poll() is None, f"{child.args[0]} exited ({child.returncode}) during {description}")
        if ready():
            return
        time.sleep(0.1)
    raise TimeoutError(f"{child.args[0]}: timed out waiting for {description}")


def client_command(name, home, root, meta, port, rpc, *, utp=False, peer_host=HOST):
    check(peer_host in (HOST, "::1"), "peer bind must be loopback")
    if name == "qbittorrent":
        protocol = "UTP" if utp else "TCP"
        config = home / "qBittorrent/config/qBittorrent.conf"
        config.parent.mkdir(parents=True)
        config.write_text(rf"""[BitTorrent]
Session\DHTEnabled=false
Session\PeXEnabled=false
Session\LSDEnabled=false
Session\Encryption=2
Session\BTProtocol={protocol}
Session\Interface=lo
Session\InterfaceAddress={peer_host}
Session\InterfaceName=lo
[Network]
PortForwardingEnabled=false
[WebUI]
Address=127.0.0.1
""")
        return ["qbittorrent-nox", "--confirm-legal-notice", f"--profile={home}",
                f"--webui-port={rpc}", f"--torrenting-port={port}", f"--save-path={root}",
                "--add-stopped=false", "--skip-dialog=true", meta]
    check(not utp and peer_host == HOST, "custom transport or bind requires qBittorrent")
    watch = home / "watch"
    watch.mkdir()
    (home / "config").mkdir()
    (home / "config/settings.json").write_text('{"pex_enabled":false,"utp_enabled":false}')
    (watch / "fixture.torrent").write_bytes(meta.read_bytes())
    return ["transmission-daemon", "-f", "-g", home / "config", "-w", root,
            "--watch-dir", watch, "--no-dht", "--no-lpd", "--no-portmap",
            "--preferred-transports", "tcp", "--encryption-tolerated",
            "-i", HOST, "-I", "::1", "-r", HOST, "-p", str(rpc), "-P", str(port)]


@contextmanager
def reference(name, home, root, meta, records, fixture, seed):
    home.mkdir()
    with listen() as peer, listen() as control:
        port, rpc = peer.getsockname()[1], control.getsockname()[1]
        args = client_command(name, home, root, meta, port, rpc)
    with process(args, home) as child:
        def announced():
            return any(r.get(b"info_hash") == fixture.info_hash
                       and r.get(b"port") == str(port).encode()
                       and (not seed or r.get(b"left") == b"0") for r in records)

        wait_for(child, announced, f"fixture announce on peer port {port}")
        yield child, port


def read_files(root, fixture):
    directory = root if fixture.single else root / fixture.name
    parts = []
    for name, _, size, _ in fixture.files:
        path = directory / name
        if not path.is_file() or path.stat().st_size != size:
            return None
        parts.append(path.read_bytes())
    return b"".join(parts)


def bridge(client, seed_port, peer_port, fixture, records, *, extensions=False):
    """Both listeners are passive. Supply the seed's known BEP 3 prefix to
    Transmission, then verify it against the actual seed handshake. Both IDs
    and all subsequent frames come directly from the two peers.
    """
    with connect(peer_port) as peer, connect(seed_port) as seed:
        remote, local = Wire(peer, LIMIT), Wire(seed, LIMIT)
        # Mirror only capabilities the specific seed is known to advertise;
        # verify the actual handshake before relaying the first peer ID.
        reserved = bytes(5) + b"\x10\x00\x04" if extensions else bytes(8)
        prefix = PROTOCOL + reserved + fixture.info_hash
        remote.send(prefix)
        local.send(remote.read(68))
        hello = local.read(68)
        check(hello[:48] == prefix, "unexpected relay seed prefix or extension flags")
        remote.send(hello[48:])
        # This transfer is bounded to one small fixture, with no disk access here.
        while not completed(records):
            check(client.poll() is None, "Transmission exited during relay")
            remote.arm()
            ready, _, _ = select.select([peer, seed], [], [], 0.2)
            for sock in ready:
                chunk = sock.recv(65536)
                if not chunk:
                    return
                (local if sock is peer else remote).send(chunk)


def completed(records):
    return any(r.get(b"event") == b"completed" for r in records)


def transfer(name, fixture, mode, binary):
    print(f"{name} {fixture.name} {mode} ({binary.name if binary else 'Python'})", flush=True)
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        base = Path(tmp)
        source, dest = base / "source", base / "empty"
        dest.mkdir()
        upload = mode != "download"
        # Separate announce URLs keep the seed's own announce out of discovery.
        url, _ = stack.enter_context(tracker())
        meta = fixture.write(source, url)
        target = None
        if mode in ("inbound", "relay"):
            if binary:
                seed = stack.enter_context(process(
                    [binary, "seed", meta, source, "--listen", HOST + ":0"], base,
                    stdout=subprocess.PIPE))
                target = listening_port(seed.stdout)
            else:
                server = stack.enter_context(listen())
                target = server.getsockname()[1]

        announce, records = stack.enter_context(tracker(target))
        remote_meta = base / "reference.torrent"
        remote_meta.write_bytes(bencode({b"announce": announce.encode(), b"info": fixture.info}))
        with reference(name, base / "profile", dest if upload else source,
                       remote_meta, records, fixture, not upload) as (client, port):
            if mode == "relay":
                if binary:
                    bridge(client, target, port, fixture, records, extensions=True)
                else:
                    # Run the same bridge against the Python listener in baseline mode.
                    with ThreadPoolExecutor(1) as pool:
                        relay = pool.submit(bridge, client, target, port, fixture, records)
                        with server.accept()[0] as sock:
                            Seeder(fixture).serve(sock, timeout=LIMIT)
                            relay.result()
            elif binary:
                if mode == "outbound":
                    seed = stack.enter_context(process(
                        [binary, "seed", meta, source, "--listen", HOST + ":0",
                         "--connect", f"{HOST}:{port}"], base, stdout=subprocess.PIPE))
                    listening_port(seed.stdout)
                elif mode == "download":
                    with process([binary, "download", meta, dest, "--connect", f"{HOST}:{port}"],
                                 base) as downloader:
                        status = downloader.wait(timeout=LIMIT)
                        check(status == 0, f"TypeBT download exited {status}")
            else:
                with server.accept()[0] if mode == "inbound" else connect(port) as sock:
                    if upload:
                        Seeder(fixture).serve(sock, initiator=mode == "outbound", timeout=LIMIT)
                        # Avoid resetting the final queued block by closing with unread HAVEs.
                        wait_for(client, lambda: completed(records), "completed announce")
                    else:
                        files = Leecher(fixture).download(sock, timeout=LIMIT)
                        directory = dest if fixture.single else dest / fixture.name
                        directory.mkdir(exist_ok=True)
                        for filename, content in files.items():
                            (directory / filename).write_bytes(content)
            if upload:
                def received():
                    if binary:
                        check(seed.poll() is None, "TypeBT seed exited during transfer")
                    return read_files(dest, fixture) == fixture.data

                wait_for(client, received, f"{mode} transfer after tracker announce")
        payload = read_files(dest, fixture)
        check(payload is not None, "missing or wrongly sized output file")
        fixture.verify(payload)
        print(f"  verified {len(payload)} bytes", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mode", choices=("baseline", *MODES, "relay", "all"))
    parser.add_argument("typebt", nargs="?", type=Path)
    parser.add_argument("--client", choices=CLIENTS)
    parser.add_argument("--fixture", choices=("multi", "single"))
    args = parser.parse_args()
    if (args.mode == "baseline") != (args.typebt is None):
        parser.error("supply PATH_TO_TYPEBT for every mode except baseline")
    if args.mode == "relay":
        if args.client == "qbittorrent":
            parser.error("relay is specific to Transmission")
        args.client = "transmission"
    check(Path.cwd() == Path("/workspace") and socket.if_nameindex() == [(1, "lo")],
          "requires offline Dogrun with private loopback")
    binary = args.typebt.resolve(strict=True) if args.typebt else None
    for name in ([args.client] if args.client else CLIENTS):
        for kind in ([args.fixture] if args.fixture else ("multi", "single")):
            fixture = Fixture(kind == "single")
            for mode in (MODES if args.mode in ("baseline", "all") else [args.mode]):
                if args.mode in ("baseline", "all") and mode == "inbound" and name == "transmission":
                    print("  Transmission: substituting relay for direct tracker discovery", flush=True)
                    mode = "relay"
                transfer(name, fixture, mode, binary)


if __name__ == "__main__":
    main()
