# BEP 52 proof cost

Use this opt-in benchmark to decide whether to retain leaf hashes for verified
pieces. Run from the checkout root in offline Dogrun with a release binary:

```sh
dogrun --no-cache --packages python3 -- python3 -I -B bench/proofs.py \
  build/typebt --mib 16 --piece-kib 1024 --requests 8
```

For a controlled comparison change `--piece-kib` to 256, keeping the image,
request count and machine fixed. Use `--repeat 3` for three fresh sets of
trials. Save stdout outside the checkout. The first JSON line includes the
executable digest, generator seed, info hash and geometry. Record build flags
separately. There are no downloads, trackers or reference clients.

## What runs

Each layer/order combination starts a fresh seed on a newly written,
deterministic SHAKE-256 file. Python builds the full Merkle tree, constructs
pure v2 metadata and computes the expected replies using `tests/v2_proof.py`.
All sizes are powers of two, with complete pieces. TypeBT verifies the file
before the first request. The Python peer connects over IPv4 loopback, checks
the handshake and complete bitfield and remains choked. No payload requests
are sent. The order of the four cases reverses on even repetitions.

Each ID 21 request asks for **two aligned hashes**, the minimum supported
range, plus siblings through the file root. `piece` uses the piece layer;
`leaf` uses the 16 KiB block layer. Contiguous requests advance by two indices.
Scattered requests use bit-reversed pair numbers to spread accesses across
the file. The two orders may touch different numbers of pieces. See `indices`
and `distinct_pieces`. The request count defaults to the smaller of eight and
the number of available piece pairs. It cannot exceed 512 or that pair count.

- `first`: first proof pass after seeder startup. OS file pages can be warm.
- `replay`: repeat the identical requests on the same connection.
- `other_leaves`: flip the highest within-piece index bit to request a
  different pair in the same piece. This tests reuse beyond an exact reply
  cache. Omitted if the shifted set overlaps the first pass.

One request is outstanding at a time. Every response must match the independent
ID 22 message byte for byte, including the header, hashes and proof siblings.
A rejection, mismatch, disconnect or timeout fails the case and produces a
nonzero final exit. The connection deadline is 60 seconds per case.

## Reading the results

Each passing phase has one JSON row. Compare `cpu_us_per_proof` across
phases and geometries alongside `rchar_per_proof`:

- CPU is the Linux seed process runtime delta per verified reply. The harness
  shares `bench/seed.py`'s task `schedstat` accounting and labeled process
  tick fallback. Short-lived threads between samples can be missed. `before`
  and `after` include seed process PSS from Linux `smaps_rollup` in KiB. These
  samples exclude the Python receiver and may miss peaks.
- Logical read amplification is the change in process `rchar` divided by
  `covered_bytes` (the two requested base nodes' spans per request).
  A leaf pair covers 32 KiB; a piece pair covers two pieces.
  `rchar_per_response_byte` uses ID 22 body bytes instead, excluding the
  four-byte length. Counts can include unrelated reads, omit mapped access
  and say nothing about physical storage traffic. Missing counters are null.
- `latency_ns` runs from sending each request through receiving the full
  reply. It includes local scheduling, TCP and Python framing. The comparison
  happens afterwards, within the phase wall time. `p50_us`, nearest-rank
  `p95_us` and `max_us` summarize those samples. With fewer than 20 samples
  p95 is the maximum. Use repeated trials before drawing timing conclusions.

## Cached leaf hashes

A live v2 or hybrid cache fill with pieces wider than 16 KiB keeps the
32-byte SHA-256 digests produced by verification. Only real file bytes
contribute leaves. A partial final block contributes one digest; virtual
padding contributes none. The cache publishes hashes only after checking
the piece root, length and padding, plus the v1 commitment on hybrids.
The proof plan checks the layout and piece index before borrowing a span.
It still computes internal nodes. The payload and hashes share the same
generation key, eviction and invalidation. Ordinary startup checks, v1-only
jobs and piece layers already at leaf height allocate no leaf tables.

`potential_leaf_bytes` covers the entire synthetic image. In the engine,
128 MiB of full blocks needs at most 256 KiB of digests. Even allowing one
additional partial block per page, pending fill or download slot, the digest
bound is `32 × (128 MiB / 16 KiB + 8192 + 4 + 64) = 526464` bytes. Direct
fills reserve space by eviction before hashing. Pending fills and writes
count against the same payload budget. A committed piece can move directly
to the cache with its verified leaves. The separate index holds at most
8,192 live records, each with a generation/piece key, layout identity,
piece index and buffer handle.
It is released with the last hashed page. The digest bound excludes map
capacity, allocator overhead and temporary proof scratch; it is not a PSS
limit. There is no per-idle-seed leaf allocation.

An in-progress proof can keep using the same page across bounded steps.
The engine defers a competing read only if the two pages cannot fit
together. A stalled proof loses its turn. After a contested proof, payload
requests get a turn before the next proof. The [contention test](../tests/test_swarm.py)
checks exact bytes, response order and logical read volume with 64 MiB
already reserved for a download.

For a comparison, run the same command with both release binaries, then
reverse their order. Compare `replay` and `other_leaves` at zero logical
reads. Similar savings on both indicate reuse beyond exact replies. Also
check `first` for the verification cost on a miss, the piece-layer control
and ordinary payload seeding. To cover incremental fills, use `--mib 16
--piece-kib 2048 --requests 4`. This workload does not establish real swarm
proof frequency, contention, partial-tail performance or cold device reads.
