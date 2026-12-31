"""Verify the offline TypeBT v1 example with Python's standard library. Optionally write a fresh sample."""

import argparse
import hashlib
import json
from pathlib import Path


def sha1(data):
    # BitTorrent v1 requires SHA-1 for wire interoperability.
    return hashlib.sha1(data, usedforsecurity=False).hexdigest()


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def check(actual, expected, label):
    if actual != expected:
        raise ValueError(f"{label}: expected {expected!r}, got {actual!r}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", type=Path, metavar="DIR", help="create a new sample data directory")
    args = parser.parse_args()
    vector = json.loads(Path(__file__).with_name("v1-boundary.json").read_text(encoding="utf-8"))
    data = bytes((i * 31 + i // 257) & 255 for i in range(229_383))
    check(vector["total_bytes"], len(data), "payload size")
    check(vector["piece_length"], 65_536, "piece length")
    check(vector["name"], "typebt-v1-boundary", "name")

    files = {"A": data[:98_317], "B": data[98_317:196_608], "C": data[196_608:]}
    offset = 0
    expected_files = []
    for name, content in files.items():
        expected_files.append({
            "path": name,
            "offset": offset,
            "length": len(content),
            "sha256": sha256(content),
        })
        offset += len(content)
    check(vector["files"], expected_files, "files")

    pieces = [data[i:i + 65_536] for i in range(0, len(data), 65_536)]
    expected_pieces = [
        {"index": i, "offset": i * 65_536, "length": len(chunk), "sha1": sha1(chunk)}
        for i, chunk in enumerate(pieces)
    ]
    check(vector["pieces"], expected_pieces, "pieces")

    # Literal canonical encoding, independent of the generator's dictionary encoder.
    info = (
        b"d5:filesl"
        b"d6:lengthi98317e4:pathl1:Aee"
        b"d6:lengthi98291e4:pathl1:Bee"
        b"d6:lengthi32775e4:pathl1:Cee"
        b"e4:name18:typebt-v1-boundary12:piece lengthi65536e6:pieces80:"
        + b"".join(bytes.fromhex(sha1(piece)) for piece in pieces)
        + b"e"
    )
    check(vector["info_bencode_hex"], info.hex(), "info bytes")
    check(vector["info_hash_sha1"], sha1(info), "v1 info hash")

    check(len(vector["requests"]), 2, "request count")
    for request, index, length in zip(vector["requests"], (1, 3), (16_384, 7)):
        check((request["piece"], request["begin"], request["length"]),
              (index, 32_768, length), "request")
        spans = request["spans"]
        assembled = b"".join(
            files[span["path"]][span["offset"]:span["offset"] + span["length"]]
            for span in spans
        )
        expected = pieces[index][32_768:32_768 + length]
        check(assembled, expected, "file spans")
        check(request["sha256"], sha256(expected), "request digest")
    check(vector["requests"][0]["spans"], [
        {"path": "A", "offset": 98_304, "length": 13},
        {"path": "B", "offset": 0, "length": 16_371},
    ], "cross-file request")
    check(vector["requests"][1]["spans"], [
        {"path": "C", "offset": 32_768, "length": 7},
    ], "short request")

    changed = bytearray(data)
    changed[98_317] ^= 1
    mismatches = [
        i for i in range(len(pieces))
        if sha1(changed[i * 65_536:(i + 1) * 65_536]) != expected_pieces[i]["sha1"]
    ]
    restart = vector["restart"]
    check(restart["checkpoint_verified"], [0, 1, 2], "checkpoint")
    check(restart["invalidated"], [1, 2], "pieces touching B")
    check(restart["reusable"], [0], "reusable piece")
    check(restart["unchecked"], [3], "unchecked piece")
    check(mismatches, [1], "mutation")
    check(restart["failed_after_recheck"], mismatches, "failed pieces")
    if args.write is not None:
        # Keep the example reproducible and refuse to reuse a previous lab.
        root = args.write
        root.mkdir(mode=0o700)
        payload = root / vector["name"]
        payload.mkdir(mode=0o700)
        for name, content in files.items():
            (payload / name).write_bytes(content)
        (root / "sample.torrent").write_bytes(b"d4:info" + info + b"e")
        (root / "sample.magnet").write_text(f"magnet:?xt=urn:btih:{sha1(info)}\n", encoding="ascii")
    print(f"Verified {sha1(info)}: 3 files, 4 pieces, 2 requests, 1 changed byte.")


if __name__ == "__main__":
    main()
