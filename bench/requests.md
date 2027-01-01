# Serving resident blocks

Run `python3 -I -B bench/requests.py --repeat 12` from the checkout root
in the offline Dogrun build environment with the pinned Blood compiler on
`PATH`. The script copies the session and its dependencies to a temporary
workspace. It enables standard output and the host FFI provider there,
checks and lints the probe, then builds `session.main` in frozen release
mode. Every trial starts a fresh process. The JSON lines identify the
binary, individual measurements and median elapsed nanoseconds per block.

The probe preloads 1 MiB of synthetic data into the verified-page cache,
prepares 64 request frames and runs 64 warmup passes per case. The timed
section serves 4,096 passes of those 64 requests in groups of 1, 16 or 32.
A group of 32 takes two send turns. During the first warmup pass the sink
sends the 64 reply keys over a private loopback socket. The probe compares
them with the requested piece indices and offsets in order, catching
duplicates and omissions. Each 16 KiB block goes through message
admission, queueing, page lookup, PIECE framing, a simulated complete
write and upload accounting. The sink checks header shape and the first
and last payload bytes against the encoded offset. The probe also checks
that each group drains and the aggregate request, cache hit and upload
counts match. The `heap_allocs` and `buffer_copies` deltas come from
Blood's `std.perf` counters.

This isolates one part of the sender. It excludes stream parsing, storage
access, hashing, real network I/O, backpressure and receiver verification.
Elapsed times include scheduling delays. For exact bytes on real sockets,
use [turnover](README.md#sustained-cache-turnover) and
[concurrent uploads](fanout.md).

## Paired Linux runs

Twelve rounds rotated the order of four release binaries. The intermediate
versions added the circular request queue, then reused a single borrowed
cache page across consecutive requests. The last version also built the
13-byte PIECE prefix on the stack. Each timing below is the median number
of nanoseconds per block with a queue depth of 32.

| Piece | Original | Queue | Queue + page | All three | Heap allocations, original → final |
| --- | ---: | ---: | ---: | ---: | ---: |
| 16 KiB | 84.1 | 82.7 | 78.4 | 83.9 | 287,110 → 24,966 |
| 64 KiB | 82.9 | 82.9 | 59.4 | 65.9 | 288,358 → 26,214 |
| 1 MiB | 73.4 | 75.6 | 53.2 | 60.1 | 262,144 → 0 |

The prefix saved one allocation per block in all nine cases. On its own
it increased the median elapsed time at depth 32. The combined changes
beat the original in all twelve pairs at depths 16 and 32 for 64 KiB and
1 MiB pieces. A 16 KiB piece serves just one block. At depth 32 the
combined changes won six of those twelve pairs.

At depth 1 the original and final medians were 112.4 → 115.2,
82.9 → 90.1 and 71.9 → 78.9 ns in increasing piece size order. A single
outstanding request gives the sender no opportunity to reuse the page
within a turn. Blood reported zero buffer copies in all four builds.
The counter does not measure bytes copied by the kernel.

Probe SHA-256, in table order:

- `360dc695ec2d51e5920f63c02f9d50b2b85009b3e3979c763bbbfa39296b2171`
- `6c81ba5a97d55f42c42eed69aa3e1146f69d686297fc6ccd2d9e9e6aa1e09617`
- `dee4e32100988a86415e8aac129f4ac56d72853b9db0e362bcbdd9c3c28244fc`
- `7f2c87f93709d5686c20d10ecd15f77d2d62ec60c3812f7d9b70e7168784630c`
