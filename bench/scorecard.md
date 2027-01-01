# Development scorecard

The loopback tests establish correctness and expose costs to investigate.
TypeBT still misses the proposed warm throughput target. Transmission used
less CPU at the matched rate. No cold-device, VPN or production-network
result is available.

## One receiver on warm IPv4 TCP

These are medians of **three** verified trials per sender on a shared Linux
host. Each process started with a fresh profile or state directory. The
Python receiver checked every block and compared the whole result with a
deterministic SHAKE-256 image. Each run used 1 MiB pieces, 16 KiB requests
and a 32-request pipeline. The OS had the data cached. The clock started
with the first request, after connection, verification and unchoke.

| Sender | Uncapped, 128 MiB (MiB/s) | CPU at 64 MiB/s (s/GiB) | Final PSS at 64 MiB/s (KiB) |
| --- | ---: | ---: | ---: |
| TypeBT | 369.3 | 2.07 | 66,781 |
| qBittorrent 5.3.1 / libtorrent 2.1.3 | 292.2 | 2.39 | 32,563 |
| Transmission 4.1.4 | 181.2 | 1.15 | 9,342 |
| Python, preloaded and framed | 994.8 | 1.55 | 82,772 |
| Unframed TCP, preloaded | 2,526.4 | — | — |

The matched test transferred 64 MiB; all twelve trials stayed within 2%
of the target. CPU comes from Linux `schedstat`. Transmission took about
ten seconds to reach the first unchoke in this setup, outside the transfer
window. TypeBT retains verified whole pieces and rereads them on a cache
miss. Its median saturated rate here was about 15% of the bulk TCP control;
the proposed target is 95%. The controls help locate costs. They do not
perform the same storage and integrity work as a torrent client.

The same release executable served these request patterns. The logical
read ratio is process `rchar` divided by verified payload. This includes
incidental reads and can miss memory-mapped access. Physical reads are
unknown.

| Pattern | Working set | Piece | TypeBT reads / payload |
| --- | ---: | ---: | ---: |
| Sequential, uncapped | 128 MiB | 1 MiB | 1.000× |
| Striped, uncapped | 33 MiB | 256 KiB | 1.000× |
| Random, 64 MiB/s | 144 MiB | 64 KiB | 1.335× |

The random working set exceeded the 128 MiB pool. Each block was requested
once, so eviction and later requests for other blocks of the same piece
can cause redundant reads. The sequential test meets the **logical** target
of 1.05× on warm data. A cold trial with independent device counters is
still required for the proposed 1.15× device limit.

[Method and counter limitations](README.md). Blood 0.0.28 `--release`,
Clang/LLD 21.1.8, Python 3.14.10. The executable SHA-256 for this series
was `6df4ad5170972816cd9ce73c0a70e0bfad7c036334beab2372b3dc076fed4908`.
Newer builds can produce different results. A few trials on a shared host
cannot establish a ranking.

```sh
dogrun --no-cache --packages python3,qbittorrent-nox,transmission_4 -- \
  python3 -I -B bench/seed.py build/typebt --references --mib 128 --repeat 3
dogrun --no-cache --packages python3,qbittorrent-nox,transmission_4 -- \
  python3 -I -B bench/seed.py build/typebt --references --mib 64 --rate 64 --repeat 3
dogrun --no-cache --packages python3 -- python3 -I -B bench/seed.py \
  build/typebt --mib 33 --piece-kib 256 --order striped --repeat 3
dogrun --no-cache --packages python3 -- python3 -I -B bench/seed.py \
  build/typebt --mib 144 --piece-kib 64 --order random --rate 64 --repeat 3
```

## Interrupted checks

A [restart trial](resume.py) used a generated 1 GiB sparse file, 1 MiB
pieces and one v1 seed. The first trusted check was killed after the first
durable save. The driver read the saved bitmap **after** the process exited.
It counted 64 pieces. The last observation before the kill showed 68
complete pieces. The next launch read 960 MiB and completed the check.

| Phase | Payload read | Reused | Elapsed including polling |
| --- | ---: | ---: | ---: |
| Strict launch | 1,024 MiB | 0 | 620 ms |
| Restart after interruption | 960 MiB | 64 MiB | 588 ms |
| Trusted restart after completion | 0 | 1,024 MiB | 5.2 ms |
| Explicit recheck | 1,024 MiB | 0 | 626 ms |

The warm restart reported 23,924 process `rchar` bytes. Every phase
reported zero physical `read_bytes`; sparse holes make this a test of
work retained, with no evidence about device throughput. Times describe
one trial. The daemon SHA-256 was
`1d08f9a695326714e49a837ef48cef4644a6dcf019ab6459060bfc6ed22039db`.
See the [trust requirements](../docs/control.md#seed-checkpoints) before
using this mode.

```sh
dogrun --no-cache --packages python3 -- python3 -I -B bench/resume.py \
  build/typebtd --mib 1024 --piece-kib 1024
```

## Library scale

The first full [image profile](library.md#full-image-profile) met the
memory target and narrowly exceeded the idle CPU target. The daemon
verified 10,000 single-file v1 torrents (1 GiB each, 1 MiB pieces).
It accounted for all **9.77 TiB** in 6,624 seconds, including startup
and initial HTTP announces. The sparse payloads occupied just 39 MiB.
This workload measures verification and session overhead; device
throughput remains unknown.

| After verification, before the first snapshot | Observed | Target |
| --- | ---: | ---: |
| Additional PSS per 1,000 seeds over an empty process | 1.88 MiB | ≤8 MiB |
| Average daemon CPU over 30 minutes, one core | 0.5042% | ≤0.5% |
| Unique seeds that reannounced | 10,000 | 10,000 |

The tracker observed 208,381 regular announcements during the idle
window. No peer connected. PSS ranged from 20,434 to 21,690 KiB in
one-minute samples. The final reading was 20,436 KiB against 1,233 KiB
empty. Two 10,000-row API snapshots took 52 and 13 ms and raised PSS
to 28,028 KiB. The CLI returned the same row count. The daemon SHA-256
was `422d86ce52a88e90d8db5797afb9904e890d7001e181afda52b985d1d1f30013`.
This run predates the tracker scheduler and adjacent verification reads.

### Repeat with the tracker scheduler

The later build met both idle budgets on the same sparse image profile.
It verified **9.77 TiB** in 5,900.65 s (5,858.25 CPU s), including startup
and initial announces. During the next 1,800 s it used 8.001 CPU seconds,
or **0.4445%** of one core. All 10,000 seeds reannounced, with 209,521
regular announces and no peer traffic.

The 31 PSS readings ranged from 28,603 to 28,704 KiB. The final reading
was 28,605 KiB against 1,736 KiB empty: **2.62 MiB per 1,000 seeds**.
Memory increased relative to the first run. A pair of single runs on a
shared host cannot isolate the cause of the timing or memory changes.
The 1 MiB pieces exceed the adjacent-read batch limit.

Two full 10,000-row snapshots took 28.7 and 19.1 ms, each returning
7,460,558 bytes. PSS after the second was 35,805 KiB. The CLI returned
all rows in 25.7 ms. Release binary SHA-256:

- Daemon: `6fc8d4320894253f2588aae284771538c5bb65bd250df60f257f419069281c76`
- CLI: `9856227c63b57c57e1f83d5a52d9683e7ba5a37ed9748878929071138b5ffefd`

```sh
dogrun --no-cache --packages python3 -- python3 -I -B bench/library.py \
  build/typebtd --images --counts 10000 --announce --idle 1800 \
  --deadline 21600 --cli build/typebt
```

### Sparse images with tracker IDs

The [binary ID workload](#per-transfer-tracker-identity) also passed
with 10,000 sparse 1 GiB images. The release daemon verified all
10,737,418,240,000 logical bytes and completed initial announces in
6,005.77 s (5,926.00 CPU s). Only 40,960,000 payload bytes occupied
filesystem blocks. The run measures hashing and scheduling on sparse
data; physical read amplification remains unmeasured.

All 10,000 seeds returned the right tracker ID during the following
30 minutes. The tracker saw 209,383 regular announces. The daemon used
7.824 CPU seconds, **0.4347%** of one core. All 31 samples showed nine
descriptors. PSS ranged from 33,723 to 33,732 KiB and ended at 33,725
against 1,969 KiB empty: **3.10 MiB per 1,000 seeds**. Both idle
budgets held. The earlier run without IDs reached readiness 105 s
sooner and used 2.62 MiB per 1,000 seeds. The builds differ, so this
comparison cannot attribute either change to the tracker IDs alone.

Two 8,550,769-byte snapshots took 34.9 and 24.7 ms. PSS after the
second reached 45,917 KiB. CLI status returned all rows in 37.4 ms.
Release SHA-256:

- Daemon: `2bf22ec190fd95d098a5272f31084520dd9016248fd36461b1d74852a9e1344b`
- CLI: `c71824dbed453e1bb660342cdc2c7f411bf144bb5720868011a403829d81e083`

```sh
dogrun --no-cache --packages python3 -- python3 -I -B bench/library.py \
  build/typebtd --images --counts 10000 --announce --tracker-ids \
  --idle 1800 --deadline 21600 --cli build/typebt
```

### Small files with regular tracker traffic

After both changes, a separate 30-minute test used 10,000 single-file
seeds of 32 KiB each with the same 60–119 second tracker intervals.
Verification and initial announces took 0.524 s (0.459 CPU s). The tracker
saw **203,820** regular announces and heard again from every seed.
No peer connected. The daemon used **0.3794%** of one core and
**3.14 MiB per 1,000 seeds** above the empty process (33,803 vs 1,653 KiB).
Both figures met the proposed limits for this workload.

The first two snapshots after idle took 23.9 and 23.7 ms. The CLI
returned all 10,000 rows in 32.9 ms. Daemon SHA-256:
`6fc8d4320894253f2588aae284771538c5bb65bd250df60f257f419069281c76`.
The smaller hash tables and shorter verification phase make this a
different workload from the 1 GiB images.

```sh
dogrun --no-cache --packages python3 -- python3 -I -B bench/library.py \
  build/typebtd --counts 10000 --announce --idle 1800 --cli build/typebt
```

### Per-transfer tracker identity

A loopback HTTP tracker assigned each of 10,000 small seeds a distinct
26-byte binary ID at startup and omitted it in all subsequent replies.
Every regular announce returned the right ID, peer ID and session key.
Both 125-second runs used the same release daemon and 32 KiB payloads.

| Tracker reply | Idle time (s) | Regular announces | CPU (% of one core) | Final PSS (KiB) | Extra MiB per 1,000 seeds |
|---|---:|---:|---:|---:|---:|
| No ID | 125 | 10,516 | 0.3860 | 39,973 | 3.72 |
| Binary ID | 125 | 10,515 | 0.3540 | 41,286 | 3.84 |
| Binary ID | 250 | 24,534 | 0.4204 | 41,287 | 3.84 |

The matched pair differed by 1,313 KiB of final daemon PSS across the
library. Each run ended with nine descriptors. The longer run covers at
least two reannounces per seed. The short windows on a shared host do
not isolate a CPU effect. PSS reflects the actual IDs in this fixture;
the metadata budget reserves room for a 512-byte replacement per saved ID.
Release daemon SHA-256:
`2bf22ec190fd95d098a5272f31084520dd9016248fd36461b1d74852a9e1344b`.

```sh
dogrun --no-cache --packages python3 -- python3 -I -B bench/library.py \
  build/typebtd --counts 10000 --announce --idle 125
for seconds in 125 250; do
  dogrun --no-cache --packages python3 -- python3 -I -B bench/library.py \
    build/typebtd --counts 10000 --announce --tracker-ids --idle "$seconds"
done
```

### HTTPS with a fresh connection per announce

The [library test](library.md#tracker-and-verification) used 10,000
32 KiB seeds, binary tracker IDs and 60–119 s intervals. Each row is
one run, in order. **The HTTPS daemon spent 5.51–5.84% of a core on a
library with no peers**, above the proposed 0.5% budget. It opened a
new TLS connection for every regular announce.

| Transport | Ready wall / CPU (s) | Regular announces in 250 s | CPU (% of one core) | Extra MiB per 1,000 seeds | Confirmed replies through final check |
|---|---:|---:|---:|---:|---:|
| HTTPS | 4.839 / 4.595 | 24,542 | 5.8386 | 3.925 | 35,021 |
| HTTP | 0.651 / 0.524 | 24,534 | 0.4304 | 3.869 | 34,864 |
| HTTP | 0.646 / 0.542 | 24,534 | 0.3612 | 3.874 | 34,863 |
| HTTPS | 4.779 / 4.544 | 24,571 | 5.5150 | 3.924 | 35,033 |

Ready includes verification and the first successful announce for
every seed. The next 250 s measure daemon CPU during regular tracker
traffic. PSS is the increase over an empty process at the end of that
window. All four windows ended with nine descriptors. Every seed
returned its own tracker ID. The final counts include startup, snapshots
and a second, five-second window; the harness checked responses per
seed. Both viewer snapshots and CLI status returned all 10,000 rows.

The tracker shared the host with the daemon. HTTP ran serially; HTTPS
used 16 workers with `TCP_NODELAY` and a temporary CA. The comparison
includes the different server behavior. A separate 125 s pilot on an
earlier build measured 0.3361% over HTTP and 4.9550% over HTTPS, with
10,516 and 10,583 regular announces. The shorter window captured fewer
announces per second.

Release daemon SHA-256:
`9712554f9bdb3ded91332a7e9383a4d05e0e16026864f5afbcd8eaa299eebd61`
(250 s) and
`21b51bee2b7411fbbaf4cdf161daf18ea119941fa71fe5349fded93926e67460`
(125 s). Both used Blood 0.0.28 and OpenSSL 3.5.9.

```sh
for transport in https http http https; do
  flags=()
  if [[ $transport == https ]]; then flags+=(--https); fi
  dogrun --no-cache --packages python3,openssl -- python3 -I -B bench/library.py \
    build/typebtd --counts 10000 --announce --tracker-ids "${flags[@]}" \
    --idle 250 --cli build/typebt
done
```

### Startup experiments

A separate series uses 10,000 small 32 KiB files. Readiness includes
full verification and, where enabled, a successful start for each seed.
Daemon CPU is cumulative at readiness. The first two comparisons are
medians of three trials before and after queueing tracker wakeups.

| Workload | Before, wall / CPU (s) | After, wall / CPU (s) |
| --- | ---: | ---: |
| Two pieces per seed, HTTP tracker | 1.098 / 0.894 | 0.624 / 0.523 |
| Two pieces per seed, discovery off | 0.937 / 0.885 | 0.424 / 0.421 |

A second change batches up to 256 adjacent v1 pieces per read and still
checks each digest. On a dense fixture with 1,024 32-byte pieces per
seed and discovery off, one trial went from 51.458 to 1.392 seconds
(51.309 to 1.373 CPU seconds) for 10,240,000 pieces. At 1,000 seeds the
same comparison went from 5.441 to 0.148 seconds. Tiny pieces expose
per-read overhead. Typical 1 MiB pieces already exceed the 256 KiB batch
limit.

Daemon SHA-256, in order:

- Before queueing: `7eacfc13c7c9a16f960b34b033feaff007127ddeb67151416641a2d771c4058e`
- After queueing: `d6f3b96c9c03b8ce3ae486dc748a594834285c28c06f9536f298d1930f890878`
- After batching: `0d70c62b7ab1278f1158d45687ca9ef2eb0aeddc41b219c25d6ba74d29038c84`

```sh
dogrun --no-cache --packages python3 -- python3 -I -B bench/library.py \
  build/typebtd --counts 10000 --announce --idle 2 --cli build/typebt
dogrun --no-cache --packages python3 -- python3 -I -B bench/library.py \
  build/typebtd --counts 10000 --idle 2 --cli build/typebt
dogrun --no-cache --packages python3 -- python3 -I -B bench/library.py \
  build/typebtd --dense --counts 1000 10000 --idle 2 --cli build/typebt
```

## Refreshing an open library

The [library probe](library.md) alternated the order of two authenticated
readers on the same Unix socket. One always requested a full snapshot;
the other followed its own cursor. Each cell gives the median **full →
incremental** result. The interval ends at body receipt, before Python
decoding. Daemon CPU includes any other work between `schedstat` samples.

| Library | Pairs | Body (bytes) | Elapsed (ms) | Daemon CPU (ms) |
| --- | ---: | ---: | ---: | ---: |
| 1,000 quiet seeds | 24 | 815,145 → 194 | 1.16 → 0.23 | 0.82 → 0.11 |
| 10,000 quiet seeds | 24 | 8,150,146 → 195.5 | 9.87 → 1.42 | 7.71 → 1.13 |
| 10,000 seeds after initial announces | 12 | 8,310,146 → 196 | 18.50 → 1.95 | 12.68 → 1.65 |
| 1,189 paused transfers, 128 files each | 12 | 910,919 → 194 | 1.78 → 0.57 | 1.44 → 0.30 |
| 10,000 seeds, 3 s after uploads | 12 | 10,820,146 → 911,239.5 | 16.51 → 2.51 | 9.60 → 1.72 |
| 10,000 seeds, 65 s after uploads | 24 | 10,870,146 → 197 | 16.55 → 1.27 | 9.89 → 1.00 |

The last two runs each used 10,000 separate TCP connections and verified
one 16 KiB block from every seed (156.25 MiB). Each omitted row's three
event ages advanced by the response interval. The probe checked them
against full reads and required replacements for changes in the displayed
reason. During the first minute, “last upload request” changes once per
second. The 3 s run returned 174–2,793 rows per incremental read (median
842); a client polling once a second could receive **every row** while
these events are recent. The 65 s run stayed inside one displayed minute
and returned zero rows on every incremental read, as did the other four
workloads. The tracker case ended before the first regular announce.

At 10,000 quiet seeds, incremental PSS over the empty process went from
2.25 to 3.37 MiB per 1,000 seeds after two full observations. The upload
cases also retain payload in the bounded cache. These are back-to-back
requests on a shared Linux host, one run per case. They exclude UI work
and do not establish sustained CPU use at the normal polling interval.
Release daemon SHA-256:
`5b9f9da234105415f053c358af2c037daac5daff7ba7f27c129a9a26e6824d97`.

```sh
dogrun --no-cache --packages python3 -- python3 -I -B bench/library.py \
  build/typebtd --counts 1000 10000 --idle 2 --refresh 24
dogrun --no-cache --packages python3 -- python3 -I -B bench/library.py \
  build/typebtd --counts 10000 --announce --many 1189 --idle 1 --refresh 12
dogrun --no-cache --packages python3 -- python3 -I -B bench/library.py \
  build/typebtd --counts 10000 --idle 1 --refresh 12 --after-upload 3
dogrun --no-cache --packages python3 -- python3 -I -B bench/library.py \
  build/typebtd --counts 10000 --idle 2 --refresh 24 --after-upload 65
```

### Last-minute activity on 10,000 seeds

The [history probe](library.md) connected once to each seed, checked one
block of a different length per transfer, disconnected and left the daemon
alone for three seconds. All three runs recovered exactly **10,000 requests
and 113,845,000 uploaded bytes**, including the individual totals for every
ID. Each history held 59 or 60 observations. The byte counts also matched
the session counters. The seed read 163,840,000 logical bytes per run because
it verified each complete 16 KiB piece before serving part of it.

| Run | Idle CPU (% of one core) | Extra PSS per 1,000 (MiB) | History GET p50 / p99 (ms) | All histories (s) | Daemon CPU during sweep (s) |
| --- | ---: | ---: | ---: | ---: | ---: |
| 1 | 0.129 | 2.336 | 0.126 / 0.393 | 3.628 | 0.495 |
| 2 | 0.110 | 2.330 | 0.101 / 0.408 | 3.266 | 0.425 |
| 3 | 0.116 | 2.338 | 0.097 / 0.356 | 2.986 | 0.403 |

Idle CPU covers 120 seconds before the snapshot and upload workloads.
PSS compares the populated daemon after 120 seconds with an empty
one after five seconds.
The history request timer stops at body receipt over a local Unix socket.
The full sweep includes Python decoding and validation. Each client
normally reads only its selected transfer. These runs used a shared Linux
host, 32 KiB files and no trackers. A separate pair of sweeps using
`--idle 2 --refresh 4` checked both 1,000 and 10,000 seeds. Three seconds
after the burst, the histories contained every request and byte. With
`--after-upload 65`, all traffic had expired from the histories and the
retained interval gauge was zero. Lifetime counters still matched every
upload. Release daemon SHA-256:
`0d7d3cba0d30665ca2de5256d7b855ba095835230f202763a739d51f4df4617f`.

```sh
dogrun --no-cache --packages python3 -- python3 -I -B bench/library.py \
  build/typebtd --counts 10000 --idle 120 --refresh 16 --after-upload 3 --history
```

### Transfer labels on 10,000 seeds

The [label audit](library.md#transfer-labels) restored 10,000 single-file
32 KiB seeds, with either no labels or eight distinct 48-byte labels on
every seed. These are medians of three runs per profile on a shared
Linux host. Each run measured 45 seconds of idle time, 18 pairs of
viewer refreshes and one durable operator edit. Refresh columns use
the median within each run first.

| Labels per seed | Ready (s) | Idle CPU (% of a core) | Extra MiB per 1,000 seeds | Full reply (bytes) | Full / quiet delta (ms) | Edit (ms) |
|---|---:|---:|---:|---:|---:|---:|
| 0 | 0.452 | 0.114 | 2.39 | 8,270,269 | 18.69 / 2.54 | 3.72 |
| 8 | 0.465 | 0.111 | 3.43 | 12,340,269 | 24.71 / 2.65 | 8.87 |

The 80,000 labels added 10,633 KiB of median resident PSS. Each run
ended the idle window with nine descriptors. The small CPU difference
is within the spread of these short measurements.

All six edits produced one replacement row in a 1,552–1,553-byte
response. The viewer's next full snapshot agreed with the replacement
and every persisted label. Rewriting the whole manifest grew from
2,730,493 bytes after the first eight labels to 6,920,074 bytes in the
fully labelled library. The edit times include this synchronous save.
Release daemon SHA-256:
`447ad3db67fe1e0a8c4a4bbdb6b70b965399bd9e9c0edfa964e2b901dd3bc530`.

```sh
for profile in max empty empty max max empty; do
  dogrun --no-cache --packages python3 -- python3 -I -B bench/library.py \
    build/typebtd --counts 10000 --idle 45 --refresh 18 --labels "$profile"
done
```

### Previewing a stopped library

The [flat collection test](library.md#preview-a-flat-collection) ran
12 alternating pairs of fresh release CLI processes against 10,000
32 KiB v1 seeds and 10,000 ignored resume sidecars. These are medians,
including startup and writing the complete JSON report.

| Pass | Wall (ms) | CPU (ms) | Logical bytes read | Output (bytes) | Write calls |
|---|---:|---:|---:|---:|---:|
| Match sizes | 84.71 | 84.23 | 1,232,715 | 2,500,055 | 39 |
| Verify contents | 324.13 | 323.16 | 328,912,715 | 3,790,054 | 58 |

Every verification read exactly 327,680,000 more bytes than its paired
size check, equal to one logical pass over the generated files. All
20,000 pieces passed in each run, with zero reused pieces. The fixtures
were freshly written on a shared Linux host; device reads were not
measured. Separate [stopped-profile tests](../tests/reference_preview.py)
watched for opens on qBittorrent and Transmission resume records.
Release CLI SHA-256:
`40e4c85e3b024d8f5d3ac8104eeb8b1519cdf1e6d10e895414053f54d55f466d`.

## Sustained replacement and replay

One [turnover trial](README.md#sustained-cache-turnover) per piece size
filled 128 MiB, replaced that working set five times, then replayed the
last 128 MiB. The receiver checked all 896 MiB during the timed intervals.
Each cell reports **MiB/s · sender CPU seconds/GiB · minor page faults**.

| Piece | First fill | Five replacements | Resident replay |
| --- | ---: | ---: | ---: |
| 1 MiB | 343 · 1.849 · 32,727 | 412 · 1.364 · 0 | 743 · 0.356 · 0 |
| 16 KiB | 174 · 2.842 · 32,750 | 249 · 1.964 · 82 | 659 · 0.346 · 0 |

Logical reads equaled payload in the fill and replacement phases.
Replay recorded zero reads. The sharp drop in faults after the initial
fill suggests that the allocator already reuses resident pages. Faults
do not count allocations. The release executable's SHA-256 was
`d22676d17b55a88cdd82ebe408b2b3ee1012809cc8dd5148098214c79e6c76e5`.

The [storage probes](fill.md) measured three rotated trials per probe
on warm data. At 16 KiB, median root traversal alone cost 0.197 CPU s/GiB
and the complete verified fill cost 1.006. With a reusable buffer the
verified path cost 1.017. At 1 MiB those numbers were 0.003, 0.739 and
0.726. The probes overlap and exclude cache management and networking.
The next experiment measures traversal in the end-to-end turnover test.

```sh
dogrun --no-cache --packages python3 -- python3 -I -B bench/turnover.py \
  build/typebt --turnovers 5 --piece-kib 1024
dogrun --no-cache --packages python3 -- python3 -I -B bench/turnover.py \
  build/typebt --turnovers 5 --piece-kib 16
```

### Keeping a directory open for one send turn

The seed now opens the payload root on the first direct cache miss in a
peer's send turn. It can reuse that directory for up to 16 block requests
and a proof step. It closes the directory before returning to the poller,
including on backpressure or errors. Each miss still opens the payload
file, checks its identity before and after the read and verifies the piece.
If an ancestor moves, that turn can finish against the original directory.
The next turn resolves the path again without following symlinks.

Twelve paired trials per piece size alternated the order of the two
release builds and rotated the piece sizes. Each trial filled 128 MiB,
replaced it three times and replayed the last 128 MiB. The table shows
the medians across trials. CPU change is the median of the **paired**
percentage changes, calculated before rounding. Replacement rates use
the total time to serve all three windows.

| Piece | Replacement CPU s/GiB, before → after | Paired CPU change | Replacement MiB/s, before → after | Pairs with lower CPU |
| --- | ---: | ---: | ---: | ---: |
| 16 KiB | 1.361 → 1.083 | −21.0% | 691 → 824 | 12/12 |
| 64 KiB | 0.993 → 0.974 | −3.3% | 918 → 917 | 9/12 |
| 1 MiB | 1.059 → 1.076 | +1.0% | 587 → 570 | 5/12 |

First-fill CPU changed by −16.4%, −3.2% and +0.9%, respectively. Replay
never opened the root and was noisy: +2.5%, −2.7% and +9.6% paired CPU.
For 1 MiB replay, median throughput fell from 971 to 930 MiB/s and the
sender's median wait on the run queue rose from 0.3 to 6.6 ms. These
results support a gain on small pieces. There is no clear gain on 1 MiB
pieces. The host was shared and another library check ran concurrently.
In all 360 intervals, logical reads equaled payload on fill and
replacement and were zero on replay. The receiver checked every block.

Release CLI SHA-256:

- Before: `787d29c405e7f5cc11fc22b672f003a0b1236383d46ae51c26a96d242e571166`
- After: `da564b9cb45a3d1643f8034f08b1220921f54c816e980429af96356c9762856d`

```sh
dogrun --no-cache --packages python3 -- python3 -I -B bench/turnover.py \
  build/typebt --turnovers 3 --piece-kib 16
```

Repeat with `--piece-kib 64` and `--piece-kib 1024` on both revisions.

### Serving resident requests

The [in-process probe](requests.md) found that a circular queue, borrowing
one verified page across adjacent requests and a fixed-size PIECE prefix
eliminated one allocation per request. At depth 32 with 64 KiB pieces,
median time per block fell from 82.9 to 65.9 ns. With one request in
flight it rose from 82.9 to 90.1 ns. On real TCP, the results are mixed.

Twelve paired trials alternated two release CLIs and rotated four workloads.
Each turnover trial used `--turnovers 2` and a 32-request pipeline. All
288 timed intervals verified every block. Logical reads equaled payload
on fill and replacement and were zero on replay. The table shows medians
and the median percentage change calculated **within** each pair.

| Piece | Replay CPU s/GiB, before → after | Paired CPU change | Pairs with lower CPU | Replay MiB/s, before → after |
| --- | ---: | ---: | ---: | ---: |
| 16 KiB | 0.440 → 0.421 | −0.9% | 6/12 | 901 → 881 |
| 64 KiB | 0.406 → 0.408 | −9.8% | 8/12 | 900 → 883 |
| 1 MiB | 0.406 → 0.390 | +0.3% | 6/12 | 916 → 897 |

Paired replacement CPU changed by −1.9%, +1.3% and +5.9% respectively.
For 1 MiB pieces, median replacement throughput fell from 533 to 485 MiB/s
as median time waiting for CPU rose from 21 to 55 ms. Other tests ran on
the same host. These runs show no consistent gain in full-block TCP speed.

The fourth workload used `fanout.py --peers 4 --depth 32 --mib 32
--piece-kib 1024 --tiny`. All 48 phases delivered 8,192 verified bytes
one byte at a time across four sockets. Each fill read 32 MiB and each
replay read zero. Paired sender CPU fell by 3.6% on fill and 4.8% on
replay, with lower CPU in 10 of 12 pairs for both phases.

Release CLI SHA-256:

- Before: `14087544d3a9664bddc6944046d429d4a9b054cdb55f07f162c7ae183e8a7f8b`
- After: `ccd4c0672f6d526defdb41fd53e8e8d4453a057d76243aedefee8111de7389b9`

### Sharing cold reads across peers

In [twelve paired rounds](fanout.md#sharing-the-first-read-batch), 64
peers requested disjoint blocks of a 32 MiB file. With 16 KiB pieces,
the median time until every peer had a reply fell from 45.16 to 3.49 ms.
The paired cost was 2.9% more sender CPU and 2.6% less throughput.
With 64 KiB pieces that time fell from 39.44 to 9.38 ms at 3.5% more
CPU and 4.8% less throughput. Distinct large pieces still make the last
peer wait for most of the file to be read.

The same executables repeated the four workloads in
[Serving resident requests](#serving-resident-requests). All 288 turnover
intervals and 48 tiny-request phases verified the payload and read counts.
For 16 KiB, 64 KiB and 1 MiB pieces, paired replacement CPU changed by
−0.3%, −0.4% and −1.1%, using the mean of the two replacement intervals
per trial. Paired replay CPU changed by −9.8%, +5.7% and +3.4% respectively.
For the tiny replay workload throughput fell 12.6% and CPU rose 7.0%.
Time waiting on the run queue varied substantially, including a median
1.7 → 14.5 ms on that workload. These trials support the improvement in
initial service for small pieces. They do not establish a general speedup.

### Receiver cost on a warm seed

Switching the receiver from Python to Blood increased TypeBT's median
replay throughput from 1,833 to 3,880 MiB/s in [12 repetitions with
1 MiB pieces](receiver.md#saturated-64-mib-image). Replay receiver CPU
fell from 0.512 to 0.204 seconds/GiB. Sender CPU changed little. With
the native receiver, TypeBT delivered 97.2% of the preloaded framed
sender's throughput in the median pair. That ratio fell to 92.5% with
64 KiB pieces and 89.3% with 16 KiB pieces. The bulk control was slower
than framed memory. The sustained TCP ceiling remains open.

The same native receiver measured 717 MiB/s on TypeBT's first pass,
587 MiB/s from qBittorrent 5.3.1 and 137 MiB/s from Transmission 4.1.4.
Both references used less sender CPU per byte than TypeBT on that pass.
See the linked experiment for timing, cache differences and limitations.

## Sharing a speed limit

Both [paced fanout previews](fanout.md#sharing-a-paced-upload-after-idle-time)
passed all 240 phases of payload, read and rate checks. With several peers
resuming after idle time, limiting accumulated credit to one block reduced
early finishes from 60 to zero. At 64 peers sharing 4 MiB at 8 MiB/s,
median fill fairness (Jain's index) rose from 0.0344 to 0.9859. The last
peer received its first block about 5 ms later. Multi-peer phases delivered
99.89–100.37% of the cap with this change. Sender CPU varied too much to
isolate the cost of the new rule.

[qBittorrent transfers](reference-limits.md) passed both ways over TCP
and µTP at 128 KiB/s and 1 KiB/s. Three TypeBT downloaders sharing a
1 KiB/s seed also completed without duplicate payload after upload slots
started rotating. These short tests cover only private loopback.

## Reconnects and control activity

In [two one-hour runs](churn.md#two-one-hour-runs), the viewer stayed
responsive while a receiver reconnected about once a second and the
operator added and removed a second seed. Both daemons drained to nine
file descriptors, one thread and zero queued bytes. Peak sampled PSS
stayed below 6 MiB. The 24-hour sustained and 72-hour churn and idle
workloads remain open.
