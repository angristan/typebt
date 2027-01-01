# Does the receiver limit warm TCP uploads?

Run from the checkout root in offline Dogrun with the pinned Blood toolchain,
Clang, LLD and OpenSSL 3 on `PATH`, private loopback and an existing `build/`
directory:

```sh
blood --version
export BLOOD_CC=/workspace/scripts/openssl-cc
blood --frozen build --release typebt.main -o build/typebt
python3 -I -B bench/receiver.py build/typebt --mib 64 --piece-kib 1024 --depth 32 --repeat 6 --python
```

The driver checks, lints and builds `receiver.blood` as a temporary,
standalone release package using only Blood's standard library. Run once
without flags for a 32 MiB smoke test. `--python` adds the original
[seed.py](seed.py) pipeline in a separate process. To test independent
senders, include `qbittorrent-nox,transmission_4` in the same Dogrun
package list and pass `--references`. All runs are saturated.
Use [seed.py](README.md) for rate-matched comparisons. Keep JSON Lines
outside the checkout and record the source tree and toolchain with them.

## Compare two TypeBT releases

Build each revision with the same pinned toolchain and release command
above. Place the resulting CLIs at `build/base` and `build/candidate`
in the same offline Dogrun workspace. Run:

```sh
python3 -I -B bench/paired.py build/base build/candidate \
  --mib 64 --piece-kib 1024 --depth 32 --trials 6 --replays 3
```

For affinity, list allowed logical CPUs with
`python3 -I -c 'import os; print(sorted(os.sched_getaffinity(0)))'`.
Append `--cpus SENDER RECEIVER` with two distinct IDs. The driver sets
and reads back both masks before each timed transfer. Choose CPUs with
the host topology in mind. Pinning leaves other workloads free to run
on those CPUs. Omit the option to inherit the current mask.

Each trial runs both binaries serially, base first on odd trials and
candidate first on even trials. Use an even count to balance order.
Each binary starts a fresh seed, fills once and replays sequentially
on that same process with a fresh native receiver per pass. The example
verifies 1,536 MiB per binary. Any mismatch aborts: sender `rchar` must
equal the image size on fill and zero on every replay. Receiver `rchar`
must cover exactly one start byte and one 13-byte header per block plus
the payload. These checks assume the current Linux read paths and no
extra control frames.

JSON Lines include binary hashes, settings, raw passes (`index` zero
for fill), then paired results per trial and final medians by phase.
Inspect both endpoints' `runqueue_s` and `off_cpu_s` for scheduling
noise. Each trial contributes one change per phase, `100 × (candidate /
base − 1)`. Within each sender's warm passes, throughput uses total
verified bytes over total timed seconds, CPU uses total CPU seconds
per verified GiB and PSS uses the median end snapshot in KiB. PSS
misses transient peaks. Both endpoints must be single-threaded at the
sampling barriers and expose Linux `schedstat` and PSS. Short saturated
loopback transfers can vary with receiver speed and host load; the
paired medians describe this run without estimating uncertainty.

## What changes between cases

- `native` and `python` each start a fresh direct TypeBT seed per trial.
  Python generates the same SHAKE-256 image, writes it to warm the OS
  cache, dials private IPv4 TCP, checks the handshake and full bitfield,
  then passes the unchoked socket to the receiver. `fill` requests each
  block once; `replay` uses a new connection to the same process. The
  largest fixture fits 128 MiB and 8,192 cache slots. The driver requires
  one image of sender logical reads on fill and zero on replay, allowing
  less than a block of additional reads for incidental work.
- `qbittorrent` and `transmission` run the native receiver against
  [new profiles](../tests/reference_clients.py) on the same isolated
  loopback. `fill` and `replay` mean first and second pass, each on a new
  connection. The reference clients choose their own caches, access
  methods and I/O threads. Their page residency is unknown. The clock
  excludes verification, connection setup and the wait for unchoke.
- `bulk` uses the same native receiver and image. A separate Blood process
  preloads the bytes and sends them in one `send_all` after a one-byte
  trigger. All native paths read one 16 KiB block at a time into reusable
  scratch space and copy into a prefilled output image. Bulk omits the
  13-byte PIECE headers, request stream and sender file work. It measures
  this particular drain and TCP write pattern; framed transfers can beat it.
- `framed` preloads the image too. The Blood sender checks the sequential
  requests and uses a vectored write for each PIECE frame. Both memory
  controls use blocking sockets and set `TCP_NODELAY` at both ends.
  Real seed processes choose their own socket options. The receiver
  sets `TCP_NODELAY` in every case.
- Repetitions reverse case order on even trials. Fill always precedes replay.
  Compare replay across receivers, checking both endpoints' CPU and queue
  delays. A faster native replay indicates sensitivity to receiver work,
  including socket calls and batching. It cannot establish a sender ceiling
  or predict LAN performance.

Timing starts inside the receiver before the first request batch or bulk
trigger and ends after final assembly. Both framed receivers request
sequentially and refill at half depth. Blood builds requests during timing;
Python joins prebuilt frames. Blood checks fixed frame length, tag, piece
bounds, aligned in-piece offset and outstanding status, allowing reordering
and up to 64 repeated UNCHOKE messages. We observed an extra UNCHOKE
with qBittorrent. Both receivers compare the entire image after timing.
After each real seed transfer the driver
rejects extra bytes or EOF during a 20 ms quiet check outside timing.
Later duplicates can escape this check.

Before sampling, 14 loopback fixtures check exact outgoing requests,
half-depth refill and out-of-order completion. They require specific failures
for a wrong length or tag, invalid piece, unaligned or overflowing offset,
unsolicited or duplicate reply, truncation, last-byte corruption, a choke,
excess UNCHOKE messages and duplicate requests at the framed sender. Any error aborts the
run. The parent allows 60 seconds for each timed transfer and kills unfinished
workers on cleanup.

## Reading the `receiver.py` output

The first line identifies both binaries, the workload and any reference
client versions. Each qBittorrent repetition also reports the libtorrent
version from the running process's Nix store mapping, or `null` when the
package version cannot be identified. Raw samples
include elapsed nanoseconds, verified MiB/s and separate `sender` and
`receiver` snapshots. The last lines give medians by case and phase.
The summary identifies the CPU source separately for each endpoint and
omits the CPU median (`null`) for mixed or missing sources. Linux
`schedstat` deltas include time spent in the kernel; `coarse_ticks` can
round to zero. `runqueue_s` sums runnable wait. `off_cpu_s` also includes
idle time and is estimated only for single-threaded samples. Counters
bracket the timing barriers, including small synchronization costs and
excluding final byte comparison. `minflt` includes first touches. `rchar`
and `syscr` count read-like operations, including the receiver's start
token; socket `recv` and `read` can appear differently. Logical reads
cannot establish physical I/O. See [counter caveats](README.md#reading-the-json-lines).

## Saturated 64 MiB image

On a shared Linux host, the native receiver completed every TypeBT replay
faster than Python across 24 matched repetitions. The difference was
largest on replay, when the sender could serve every request from verified
memory. The first pass still paid for reading and hashing every piece.

The table reports medians of 12 repetitions with 1 MiB pieces, 16 KiB
blocks and depth 32. The CPU columns are seconds per verified GiB from
Linux `schedstat`. Wait is the sum of runnable delays on the sender's
threads in milliseconds per transfer. All 120 transfers verified exactly
67,108,864 bytes. Each reference used the native receiver.

| Sender / receiver | Pass | MiB/s | Sender CPU | Receiver CPU | Sender wait (ms) |
| --- | --- | ---: | ---: | ---: | ---: |
| TypeBT / Blood | Fill | 717.0 | 1.340 | 0.251 | 0.008 |
| TypeBT / Blood | Replay | 3,879.8 | 0.214 | 0.204 | <0.001 |
| TypeBT / Python | Fill | 560.2 | 1.370 | 0.697 | 0.111 |
| TypeBT / Python | Replay | 1,832.9 | 0.207 | 0.512 | <0.001 |
| qBittorrent / Blood | First | 586.5 | 1.235 | 0.258 | 1.271 |
| qBittorrent / Blood | Second | 565.3 | 1.204 | 0.264 | 0.359 |
| Transmission / Blood | First | 136.7 | 0.537 | 0.192 | 0.009 |
| Transmission / Blood | Second | 137.0 | 0.564 | 0.200 | 0.011 |
| Framed memory / Blood | Single | 3,949.7 | 0.203 | 0.205 | <0.001 |
| Bulk memory / Blood | Single | 2,302.2 | 0.275 | 0.273 | <0.001 |

Both references read another 64 MiB by median `rchar` on their second
pass. TypeBT read zero. Transmission used the least sender CPU among
the three real clients on first pass. Their delivered rates differed.
The measurements do not rank CPU at equal speed.

The next table adds six repetitions each at 64 and 16 KiB, omitting the
reference clients. The ratio is the median of native TypeBT replay
throughput divided by framed memory throughput within each repetition.

| Piece | Native replay MiB/s | Python replay MiB/s | Framed memory MiB/s | Paired ratio |
| --- | ---: | ---: | ---: | ---: |
| 1 MiB | 3,879.8 | 1,832.9 | 3,949.7 | 97.2% |
| 64 KiB | 4,357.3 | 1,842.1 | 4,688.6 | 92.5% |
| 16 KiB | 2,753.2 | 1,489.7 | 3,109.9 | 89.3% |

Median replay receiver wait was under 0.1 ms for Blood and under 0.01 ms
for Python in each row. Absolute rates varied between runs on the same
host. The shortest 64 MiB transfer lasted 12.6 ms.
The framed sender also processes requests, and its speed can vary with
TCP write size. A ratio above 95% here does not establish 95% of the
machine's sustained TCP ceiling.

Run the command above with `--repeat 12 --references` for the first row
and `--repeat 6` at each smaller piece size for the next two. The driver
also passed 8 MiB smoke tests at depths 1, 7 and 64. Versions: Blood 0.0.28,
Clang 21.1.8, Python 3.14.10, qBittorrent 5.3.1 with libtorrent 2.1.3 and
Transmission 4.1.4. Release SHA-256:

- TypeBT (`a75631d`): `e7a12ddb69759aa4cb3e4a89b2b68d4e4ca0b3f1b738e40b3919cd0a1d4dfe73`
- Native probe: `5c9ef8e8f97e1db9cfebb343235dc4ea4b2a866d86132aa6a66c393e724bfb12`

## Cache experiment: stable page slots

We kept the ordered map. In an isolated [cache probe](cache_probe.md),
replacing it with an index and a circular list of reusable slots cut
the median cost of promoting one of 8,192 pages in the mixed trace
from 38.04 to 9.05 ns. With 16 KiB pieces and depth 32, the resident
request probe fell from 89.86 to 64.96 ns per block. Timed allocations
fell from 24,966 to zero per 262,144 requests. At 16 KiB per block the
saving amounts to about 1.63 ms per GiB. Live TCP results varied in
both directions.

| Piece (KiB) | Depth | Warm MiB/s change | 11th to 22nd of 32 | Faster pairs | Sender CPU/GiB change | Sender PSS change (KiB) |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 16 | 32 | +1.93% | −1.20 to +6.99% | 17 | −1.50% | +119 |
| 64 | 32 | +2.67% | −1.69 to +5.91% | 21 | −0.31% | +93.5 |
| 1,024 | 32 | −1.42% | −14.56 to +2.84% | 15 | +0.70% | +1 |
| 16 | 1 | −1.33% | −18.45 to +16.83% | 14 | +1.47% | +132.5 |
| 16 | 64 | −2.37% | −6.25 to +12.91% | 15 | +1.69% | +122.5 |

This pilot used the [paired comparison](#compare-two-typebt-releases)
method above, with 128 MiB images, alternating executable order, one
fill and three warm passes per seed. All **1,280 transfers** matched
the image. Raw counters showed exactly one image read per fill, zero
reads per replay and the expected bytes at the receiver. Each row
summarizes 32 pairs of processes. The table gives median paired changes
after pooling all three warm passes per process. Memory uses the
difference of the two within-process median PSS samples. The 16 KiB
cases also used 408–418.5 KiB more PSS at the end of fill.

The two middle bounds are ordered throughput changes. They would give
about 95% coverage for the median with independent, identically
distributed continuous pairs. The shared host had substantial scheduling
variation. We switched CPU pairs (2/3 and 6/7) after every two trials.
For example, at 1 MiB the two groups' median changes were −10.41% and
+2.06%. Every pooled interval includes zero. A faster isolated lookup
alone does not justify the extra memory and implementation complexity.

Blood 0.0.28, Clang 21.1.8, release builds, native probe as above. The
candidate was an experimental build. CLI SHA-256:

- Ordered map: `8cebd6d9a219c137e3015e51e6b7bcfbf4737300a12a23d630f8377590443ed5`
- Stable slots: `34a4e652b3ca10a4f134e1571ab5e291b14f91d7a4725c90b307289b53af1eb5`
