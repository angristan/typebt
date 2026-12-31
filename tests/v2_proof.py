"""Regenerate the independent BEP 52 expected bytes in torrent/v2_proof_tests.blood."""

from hashlib import sha256
from pathlib import Path
from struct import pack

BLOCK = 16_384
MARKER = "// End of independent proof vectors."


def tree(payload):
    row = [sha256(payload[i:i + BLOCK]).digest() for i in range(0, len(payload), BLOCK)]
    row += [bytes(32)] * ((1 << (len(row) - 1).bit_length()) - len(row))
    rows = [row]
    while len(row) > 1:
        row = [sha256(a + b).digest() for a, b in zip(row[::2], row[1::2])]
        rows.append(row)
    return rows


def response(rows, base, index, length, proof):
    header = b"\x16" + rows[-1][0] + pack(">IIII", base, index, length, proof)
    hashes = rows[base][index:index + length]
    # Walk upwards one layer at a time, adding only unknown siblings.
    lo, hi = index, index + length
    for level in range(1, proof + 1):
        lo, hi = lo // 2, (hi + 1) // 2
        if hi - lo == 1:
            hashes.append(rows[base + level][lo ^ 1])
    return header + b"".join(hashes)


def vectors():
    rows = tree(b"".join(bytes([n]) * (4 * BLOCK) for n in range(1, 5)) + b"\x05" * (BLOCK + 1))
    yield "PIECES", response(rows, 2, 4, 2, 2)
    yield "OMITTED", response(rows, 2, 0, 4, 2)
    yield "PARTIAL", response(rows, 0, 2, 2, 1)
    yield "TAIL", response(rows, 0, 16, 2, 4)
    yield "VIRTUAL", response(rows, 0, 18, 2, 4)
    yield "MULTI", response(rows, 0, 8, 8, 4)
    yield "SMALL", response(tree(b"q" * (BLOCK + 7)), 0, 0, 2, 0)
    yield "LEAF", response(tree(b"x" * (2 * BLOCK + 1)), 0, 2, 2, 1)
    large = tree(b"z" * (BLOCK * 513))
    yield "Z", large[0][0]
    yield "CACHED", response(large, 0, 512, 2, 9)
    yield "CACHED_LEFT", response(large, 0, 0, 2, 9)
    yield "MAX", sha256(response(large, 0, 0, 512, 9)).digest()
    upper = tree(b"".join(bytes([n]) * (4 * BLOCK) for n in range(35)))
    yield "UPPER_LAYER", b"".join(upper[2][:35])
    yield "UPPER", response(upper, 2, 0, 2, 5)
    yield "UPPER_RIGHT", response(upper, 2, 34, 2, 5)
    wide = tree(b"a" * (BLOCK * 130 + 7))
    yield "WIDE", response(wide, 0, 128, 2, 7)


if __name__ == "__main__":
    path = Path("torrent/v2_proof_tests.blood")
    tests = path.read_text().split(MARKER, 1)[-1] if path.exists() else "\n"
    text = "namespace torrent\n\n// Generated with tests/v2_proof.py.\n"
    for name, value in vectors():
        literal = "".join(f"\\x{b:02x}" for b in value)
        text += f'priv const PROOF_{name}: [u8; {len(value)}] = b"{literal}"\n'
    path.write_text(text + MARKER + tests)
