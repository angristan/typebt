"""Direct Transmission-initiated TCP using its own saved peer, no tracker peers.

dogrun --no-cache --packages python3,transmission_4 -- python3 -I -B tests/reference_transmission.py build/typebt

Transmission 4.1.4 filters loopback peers from trackers but accepts them from
incoming connections and resume data:
https://github.com/transmission/transmission/blob/4.1.4/libtransmission/net.cc#L452-L457
https://github.com/transmission/transmission/blob/4.1.4/libtransmission/resume.cc#L100-L128
"""

import json
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import reference_clients as clients
from lab import HOST, Fixture, bencode, check, listen, tracker
from reference_pex import compact, decode


def interested_peer(profile, rpc_port, fixture):
    # RPC reports the incoming TCP source port. The advertised listening
    # port is observable separately in the resume file after shutdown.
    args = ["transmission-remote", f"{HOST}:{rpc_port}", "--json",
            "--torrent", fixture.info_hash.hex(), "--info-peers"]
    with clients.process(args, profile, stdout=subprocess.PIPE) as remote:
        output, _ = remote.communicate(timeout=5)
        check(remote.returncode == 0, f"peer query exited {remote.returncode}")
    torrent, = json.loads(output)["result"]["torrents"]
    peers = torrent["peers"]
    if not peers:
        return False
    peer, = peers
    check(peer["address"] == HOST and peer["is_incoming"] and not peer["is_utp"],
          "expected one incoming loopback TCP peer")
    return peer["peer_is_interested"]


def check_resume(profile, seed_port):
    resume, = profile.rglob("*.resume")
    saved = decode(resume.read_bytes())
    # Transmission 4.1.4 stores a list of dictionaries, each with a compact
    # binary socket_address (IPv4 followed by a network-order port).
    peers = saved.get(b"peers2", [])
    check(len(peers) == 1 and peers[0][b"socket_address"] == compact(seed_port),
          f"expected only {HOST}:{seed_port} in peers2")
    check(not any(saved[k] for k in saved if k.startswith(b"peers") and k != b"peers2"),
          "unexpected additional peer cache")
    settings = json.loads((profile / "config/settings.json").read_bytes())
    for key in ("dht-enabled", "lpd-enabled", "pex-enabled", "utp-enabled"):
        check(settings[key] is False, f"unexpected {key}")
    check(settings["preferred_transports"] == ["tcp"], "expected TCP only")


def transfer(binary, fixture):
    started = time.monotonic()
    with tempfile.TemporaryDirectory() as tmp, tracker() as (url, records):
        base = Path(tmp)
        profile, dest, empty = base / "profile", base / "received", base / "empty"
        for path in (profile, dest, empty):
            path.mkdir()
        meta = base / "fixture.torrent"
        meta.write_bytes(bencode({b"announce": url.encode(), b"info": fixture.info}))
        with listen() as peer, listen() as rpc:
            port = peer.getsockname()[1]
            rpc_port = rpc.getsockname()[1]
            args = clients.client_command("transmission", profile, dest, meta, port, rpc_port)

        def fresh_announce():
            return any(r.get(b"event") == b"started" and r[b"info_hash"] == fixture.info_hash
                       and int(r[b"port"]) == port and int(r[b"left"]) == len(fixture.data)
                       for r in records)

        # Both peers start empty. Transmission learns the listening port from
        # TypeBT's BEP 10 handshake. There is no payload on disk in this phase.
        with clients.process(args, profile) as receiver:
            clients.wait_for(receiver, fresh_announce, "initial empty torrent")
            learn = [binary, "download", meta, empty, "--pex", "--connect", f"{HOST}:{port}"]
            with clients.process(learn, base, stdout=subprocess.PIPE) as sender:
                seed_port = clients.listening_port(sender.stdout)
                clients.wait_for(sender, lambda: interested_peer(profile, rpc_port, fixture),
                                 "Transmission observing TypeBT interest")
                check(receiver.poll() is None, "Transmission exited during learning")
            # TypeBT reports cancellation for an unfinished download.
            check(sender.returncode == 130, f"TypeBT learner exited {sender.returncode}")
        check(receiver.returncode == 0, f"Transmission learning exited {receiver.returncode}")
        check(not clients.completed(records), "unexpected completion before resume")
        check_resume(profile, seed_port)
        records.clear()

        # Keep Transmission's profile untouched. Disable the watch directory:
        # only Transmission's own persisted torrent and peer cache are used.
        watch = args.index("--watch-dir")
        restart = args[:watch] + ["--no-watch-dir"] + args[watch + 2:]
        source = base / "source"
        seed_meta = fixture.write(source, url)
        # Private loopback, empty tracker replies and no discovery. Only this
        # passive seed has the payload; it has no --connect target. Verified
        # completion therefore proves the dial even after the socket closes.
        serve = [binary, "seed", seed_meta, source, "--listen", f"{HOST}:{seed_port}"]
        with clients.process(serve, base, stdout=subprocess.PIPE) as seed:
            check(clients.listening_port(seed.stdout) == seed_port, "seed port changed")
            with clients.process(restart, profile) as receiver:
                clients.wait_for(receiver, fresh_announce, "empty torrent after resume")

                def completed():
                    return any(r.get(b"event") == b"completed" and r[b"left"] == b"0"
                               and r[b"info_hash"] == fixture.info_hash and int(r[b"port"]) == port
                               for r in records)

                clients.wait_for(receiver, completed, "direct download")
                check(seed.poll() is None, "TypeBT seed exited")
            check(receiver.returncode == 0, f"Transmission download exited {receiver.returncode}")
        check(seed.returncode == 0, f"TypeBT seed exited {seed.returncode}")
        payload = clients.read_files(dest, fixture)
        check(payload is not None, "missing or wrongly sized files")
        fixture.verify(payload)
        print(f"{fixture.name}: Transmission dialed TypeBT via resume; "
              f"verified {len(payload)} bytes in {time.monotonic() - started:.2f}s", flush=True)


if __name__ == "__main__":
    check(Path.cwd() == Path("/workspace") and socket.if_nameindex() == [(1, "lo")],
          "requires offline Dogrun with private loopback")
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    executable = Path(sys.argv[1]).resolve(strict=True)
    for single in (False, True):
        transfer(executable, Fixture(single))
