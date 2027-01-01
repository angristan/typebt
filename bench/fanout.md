# Concurrent TCP uploads

Run from the root of a disposable worktree containing the release CLI:

```sh
dogrun --no-cache --packages python3 -- python3 -I -B bench/fanout.py build/typebt
dogrun --no-cache --packages python3 -- python3 -I -B bench/fanout.py build/typebt --disjoint
dogrun --no-cache --packages python3 -- python3 -I -B bench/fanout.py build/typebt --peers 64 --mib 64 --piece-kib 1024 --ranges
dogrun --no-cache --packages python3 -- python3 -I -B bench/fanout.py build/typebt --tiny
dogrun --no-cache --packages python3 -- python3 -I -B bench/fanout.py build/typebt --peers 16 --hold-ms 100
```

The default starts a fresh direct seed for each of 1, 16 and 64 IPv4
loopback peers. Each connection has its own identity, outstanding requests
and coverage check. All peers handshake, check the full bitfield and get
unchoked before timing. The driver issues the first batch to every peer
before draining any responses. `initial_issue_ns` measures the start skew
including batch construction. Each peer refills at half depth (default 16
outstanding, maximum 32).

`fill` requests the freshly generated, startup-verified file with warm OS
pages. `replay` repeats the same requests over the same connections after
all peers finish. Every peer normally reads the entire file in 16 KiB
blocks. `--disjoint` assigns block *i* to peer *i* modulo the peer count;
peers can still share a piece. `--ranges` divides the file into contiguous
ranges, one per peer. Use 64 peers and 64 MiB with 1 MiB pieces for a
distinct direct read per peer. With 32 peers and 2 MiB pieces each peer
needs a separate incremental read. `--tiny` takes only the first byte of each
assigned block. `--hold-ms` pauses reads from the last socket after initial
issue in each phase (maximum 2 seconds). Kernel buffers may absorb that
batch; a delayed reader does not guarantee sender backpressure.

The reference bytes come from `seed.py`'s deterministic SHAKE256 stream.
The driver checks frame length, type, canonical piece and offset, pending
membership, exact bytes and final block set per peer. It rejects trailing
data or EOF during a 20 ms quiet check outside timing. Later duplicates
could escape detection across identical passes. Overlapping peers cannot
distinguish identical replies swapped between sockets. Use disjoint full
blocks to expose wrong socket or offset aliases; individual bytes can
coincide. A failure exits nonzero.

The temporary source is 4 MiB by default, at most 32 MiB plus metainfo
for overlap or 64 MiB with `--disjoint` or `--ranges`. Choose 16, 64
(default), 1024 or 2048 KiB pieces with `--piece-kib`. At most
three counts per invocation, 64 sockets per count and 30 seconds per
count for connections and both passes after startup. The receiver retains
one partial frame per peer plus coverage and timing for up to 131,072
requests per phase. It stores no downloaded files.

## Reading the JSON lines

The header identifies the binary and workload. Each phase reports:

- `mib_s`: aggregate verified payload divided by wall time through the
  last byte comparison. `per_peer` uses each completion time from the
  common start. `jain` is the squared sum of those rates divided by the
  peer count times the sum of squared rates (1 means equal rates).
  Short or unequal assignments and deliberate holds affect this score.
- `first_reply_ns` measures the time from the common start through the
  first complete frame received on that socket. `latest_first_reply_ns`
  is the maximum across sockets. This captures delayed starts that can
  disappear from a comparison of completion rates. Check `initial_issue_ns`
  for time spent issuing the first batch to all peers.
- `p99_ms`: nearest-rank request latency, pooled and per peer, from just
  before the batch send through receipt of the complete frame. This
  includes queuing, receiver scheduling and any hold. The Python selector
  drains up to one frame per ready socket per turn. Compare `receiver_cpu_s`
  with wall time: a busy receiver can limit throughput and inflate latency.
- `cpu_s`, `cpu_s_per_gib`, `cpu_source` and `rchar` use the sender's
  [process counters](README.md). Missing values are null. Compare `rchar`
  with `expected_piece_read_bytes`: one whole fixture across all peers
  on fill, zero on resident replay. Logical reads can include other work
  and miss mapped access. They cannot establish disk traffic, hash counts
  or whether simultaneous misses coalesced.

## Concurrent reads on Linux

Three runs used 64 KiB pieces and depth 32. The first three cases each
ran with 1, 16 and 64 peers. The last case used 16. **All 60 intervals**
delivered the exact requested bytes. Logical reads equaled one copy of
the fixture on each fill and zero on each replay. The table shows medians
at the largest peer count for each case. Times are **fill → replay**; the
last column measures how long it took for every peer to see one reply.

| Case | Peers | Verified per pass | Fill reads | Elapsed (ms) | Last first reply (ms) |
| --- | ---: | ---: | ---: | ---: | ---: |
| Overlap | 64 | 512 MiB | 8 MiB | 425.6 → 412.1 | 10.0 → 9.3 |
| Disjoint | 64 | 32 MiB | 32 MiB | 58.2 → 34.9 | 53.5 → 16.1 |
| One byte per block | 64 | 32 KiB | 8 MiB | 190.3 → 180.7 | 3.7 → 5.3 |
| Overlap, one reader held for 100 ms | 16 | 128 MiB | 8 MiB | 109.0 → 107.5 | 101.4 → 101.0 |

In the 64-peer disjoint run, each peer requested just 32 blocks, all in
the first batch. Some peers waited almost the entire fill for their first
reply even though initial issue took a median 1.3 ms. The median fairness
index was 0.512 on fill and 0.963 on replay. This short burst exposes
uneven service; it cannot measure long-term starvation. On overlapping
replay, the receiver used 376 ms of CPU in 412 ms elapsed. Shared host
load and receiver speed limit comparisons of sender capacity.

Release CLI SHA-256:
`14087544d3a9664bddc6944046d429d4a9b054cdb55f07f162c7ae183e8a7f8b`.
Inside the same isolated environment, repeat these four commands three times:

```sh
python3 -I -B bench/fanout.py build/typebt --depth 32 --mib 8
python3 -I -B bench/fanout.py build/typebt --depth 32 --mib 32 --disjoint
python3 -I -B bench/fanout.py build/typebt --depth 32 --mib 8 --tiny
python3 -I -B bench/fanout.py build/typebt --depth 32 --mib 8 --peers 16 --hold-ms 100
```

## Sharing the first read batch

A fixed poll order used to let four peers consume all 64 reads before a
fifth peer could start. The engine now divides cold reads among peers that
needed new pages on the previous turn. Newly ready sockets count toward an
initial estimate. Cache hits spend no allowance. The global limits remain
64 operations and 4 MiB of direct reads per turn, with up to four concurrent
incremental fills. A single upload batch can reuse the open directory across
peers of the same transfer. The leaf is still opened and verified separately.

When whole pieces do not divide evenly, spare reads rotate by local socket
token. The planner uses actual small-reader demand to leave space for
larger pieces. An older blocked group can reserve its next turn against
new arrivals, including across TCP and µTP. A missed turn expires the
claim. A proof can hold a page while the same peer advances through it;
when the proof finishes, the oldest group gets a chance to displace it.

Twelve paired rounds compared the previous release build with the new
scheduler. The order of the two executables alternated by round and the
first workload rotated. All **384 phases** verified the requested bytes.
Logical reads matched one fixture on fill and zero on replay. The table
shows fill medians before → after. The last two columns are medians of
the changes within pairs. CPU is for the sender.

| Assignment | Piece | Peers | Last first reply (ms) | Jain index | MiB/s change | CPU change |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Disjoint | 16 KiB | 64 | 45.16 → 3.49 | 0.319 → 0.968 | −2.6% | +2.9% |
| Disjoint | 64 KiB | 64 | 39.44 → 9.38 | 0.533 → 0.946 | −4.8% | +3.5% |
| Disjoint | 1 MiB | 64 | 11.60 → 12.49 | 1.000 → 1.000 | +5.8% | −4.3% |
| Overlap | 64 KiB | 64 | 8.02 → 6.73 | 1.000 → 1.000 | +2.4% | +1.3% |
| Contiguous | 1 MiB | 64 | 84.25 → 83.08 | 0.720 → 0.712 | +2.9% | −0.6% |
| Contiguous | 2 MiB | 32 | 84.38 → 86.06 | 0.648 → 0.655 | −1.3% | +0.04% |
| Contiguous | 16 KiB | 16 | 34.94 → 3.22 | 0.747 → 1.000 | −1.9% | +1.9% |
| Disjoint, one byte | 64 KiB | 16 | 5.87 → 4.68 | 0.997 → 0.999 | −3.1% | +3.5% |

All twelve pairs improved the last first reply for the two smallest
disjoint piece sizes and for the 16 KiB contiguous case. In the latter,
p99 request latency also fell from 37.10 to 12.37 ms. For disjoint 16 KiB
blocks it rose from 45.22 to 47.13 ms. Spreading the work can improve
starts even when the last replies take longer. For contiguous 1 and 2 MiB
pieces every peer needed a different large read before it could receive
anything. The scheduler did little for that workload.

Replay avoids the cold-read scheduler. Paired replay throughput changes
ranged from −18.2% to +11.8% across these cases, with the Python receiver
often using nearly an entire core. These are short bursts on a shared
Linux host. They show no consistent throughput improvement.

Both binaries used Blood 0.0.28 `--release` and Clang 21.1.8. The baseline
was rebuilt from commit `bc97848`. Release CLI SHA-256:

- Before: `ccd4c0672f6d526defdb41fd53e8e8d4453a057d76243aedefee8111de7389b9`
- After: `e7a12ddb69759aa4cb3e4a89b2b68d4e4ca0b3f1b738e40b3919cd0a1d4dfe73`

Use the same driver for both executables in private loopback. Run the
following cases with `python3 -I -B bench/fanout.py build/typebt --depth 32`
followed by the arguments on each line:

```text
--peers 64 --mib 32 --disjoint --piece-kib 16
--peers 64 --mib 32 --disjoint --piece-kib 64
--peers 64 --mib 32 --disjoint --piece-kib 1024
--peers 64 --mib 4 --piece-kib 64
--peers 64 --mib 64 --piece-kib 1024 --ranges
--peers 32 --mib 64 --piece-kib 2048 --ranges
--peers 16 --mib 32 --piece-kib 16 --ranges
--peers 16 --mib 32 --piece-kib 64 --disjoint --tiny
```
