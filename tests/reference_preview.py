r"""Preview disposable, stopped reference clients' saved torrents in offline Dogrun.

dogrun --no-cache --packages python3,qbittorrent-nox,transmission_4 -- \
    python3 -I -B tests/reference_preview.py build/typebt
"""

import argparse
import json
import socket
import stat
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import reference_clients as clients
from filewatch import FileWatch
from lab import Fixture, bencode, check, listen, tracker


def seed(name, profile, data, fixtures):
    profile.mkdir()
    with tracker() as (url, records):
        # Keep the original .torrent inputs outside the payload tree.
        first, second = [fixture.write(data, url).rename(data.parent / (fixture.name + ".torrent"))
                         for fixture in fixtures]
        with listen() as peer, listen() as control:
            port = peer.getsockname()[1]
            args = clients.client_command(name, profile, data, first, port, control.getsockname()[1])
        if name == "qbittorrent":
            args.append(second)
        else:
            (profile / "watch/second.torrent").write_bytes(second.read_bytes())

        hashes = {fixture.info_hash for fixture in fixtures}

        def seeding():
            return {r.get(b"info_hash") for r in records
                    if r.get(b"port") == str(port).encode() and r.get(b"left") == b"0"} == hashes

        with clients.process(args, profile) as child:
            clients.wait_for(child, seeding, "both seed announces")
        check(child.returncode == 0, f"{name} shutdown failed")
    for fixture in fixtures:
        check(clients.read_files(data, fixture) == fixture.data, "seed payload changed")


def snapshot(root):
    # Include the directories themselves to catch even short-lived file creation.
    state = {}
    for path in (root, *root.rglob("*")):
        s = path.lstat()
        check(stat.S_ISREG(s.st_mode) or stat.S_ISDIR(s.st_mode), "unexpected profile file type")
        content = path.read_bytes() if stat.S_ISREG(s.st_mode) else None
        state[path] = (s.st_dev, s.st_ino, s.st_mode, s.st_mtime_ns, s.st_ctime_ns, content)
    return state


def run(binary, name, base):
    profile, data = base / "profile", base / "data"
    fixtures = [Fixture(True), Fixture(False)]
    seed(name, profile, data, fixtures)
    if name == "qbittorrent":
        torrents = resume = profile / "qBittorrent/data/BT_backup"
        suffix = ".fastresume"
    else:
        torrents, resume = profile / "config/torrents", profile / "config/resume"
        suffix = ".resume"

    expected = {}
    for meta in torrents.glob("*.torrent"):
        saved = meta.read_bytes()
        fixture, = [f for f in fixtures if bencode(f.info) in saved]
        saved_resume = resume / (meta.stem + suffix)
        check(saved_resume.is_file() and saved_resume.stat().st_size > 0, "missing or empty resume")
        expected[meta.name] = (fixture.info_hash.hex(), fixture.name, len(fixture.data))
    check(len(expected) == len(fixtures) and len(set(expected.values())) == len(fixtures),
          "expected both saved torrents")

    before = snapshot(base)
    for flags, status in [([], "matched"), (["--verify"], "verified")]:
        args = [binary, "preview", torrents, data, *flags, "--json"]
        with closing(FileWatch(*resume.glob("*" + suffix))) as records, \
                closing(FileWatch(*(p for p in data.rglob("*") if p.is_file()))) as payload:
            with clients.process(args, base, stdout=subprocess.PIPE) as child:
                output, _ = child.communicate(timeout=clients.LIMIT)
            check(not records.touched(), f"{name} preview opened resume data")
            check(payload.touched() == bool(flags), f"{name} wrong payload access for {status}")
        check(snapshot(base) == before, f"{name} preview changed files or directories")
        check(child.returncode == 0, f"{name} preview exited {child.returncode}")
        entries = json.loads(output)["entries"]
        check(isinstance(entries, list) and len(entries) == len(expected), "wrong entry count")
        actual = {row["source"]: (row["id"], row["name"], row["total_bytes"]) for row in entries}
        check(actual == expected and all(row["status"] == status for row in entries),
              f"{name} expected both seeds {status}")
    print(f"{name}: {len(expected)} matched, {len(expected)} verified, no resume opens, profile and data unchanged")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("typebt", type=Path)
    args = parser.parse_args()
    check(sys.platform == "linux" and Path.cwd() == Path("/workspace") and socket.if_nameindex() == [(1, "lo")],
          "requires offline Dogrun with private loopback")
    binary = args.typebt.resolve(strict=True)
    for name in clients.CLIENTS:
        with tempfile.TemporaryDirectory() as tmp:
            run(binary, name, Path(tmp))


if __name__ == "__main__":
    main()
