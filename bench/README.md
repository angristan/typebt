# Offline seeding benchmark

Run from the checkout root in offline Dogrun with a release binary. The
default smoke test runs two uncapped 8 MiB trials per sender. Use separate
invocations for saturated throughput and matched-rate CPU measurements.

```sh
# Saturated
dogrun --no-cache --packages python3 -- python3 -I -B bench/seed.py build/typebt

# Matched at 64 MiB/s
dogrun --no-cache --packages python3 -- python3 -I -B bench/seed.py \
  build/typebt --mib 64 --rate 64 --repeat 3

# Matched with reference clients
dogrun --no-cache --packages python3,qbittorrent-nox,transmission_4 -- \
  python3 -I -B bench/seed.py build/typebt --references --mib 64 --rate 32 --repeat 3

# Random blocks across a working set larger than a 128 MiB piece cache
dogrun --no-cache --packages python3 -- python3 -I -B bench/seed.py \
  build/typebt --mib 144 --piece-kib 64 --order random --rate 64 --repeat 3
```

Repeat the last command with `--order sequential` for a control. `random`
sorts block offsets by SHA-256 of the fixture seed and big-endian byte offset.
`striped` visits each piece at offset zero before moving to the next block
offset across all pieces. Each block is requested once.

## What runs

One Python receiver dials each fresh sender over private IPv4 TCP. TypeBT
runs in direct mode. References use the isolated profiles and empty local
tracker from `tests/reference_clients.py`. Each gets the same SHAKE-256 image
in a newly written file (warm OS cache).

- `framed` is a separate Python process serving a preloaded image from memory.
  It gets the same BEP 3 requests, 16 KiB block framing, order, receiver and
  pipeline as the clients. Its CPU includes Python protocol handling and
  copies. It does no timed file reads or piece hashing.
- `bulk` is the saturated-only memory-to-TCP ceiling: one unframed send,
  sequential bytes, no requests. It shares the receiver process, so sender
  counters are omitted.

The receiver refills at half of `--depth` (default 32). `--rate` sets an
average MiB/s target by delaying each block read until its cumulative deadline.
A late receiver can catch up in bursts. Socket buffers allow the sender to run
ahead. Choose a target below the slowest sustained rate, with at most 45 s
of planned transfer per trial. The handshake and transfer share a 60 s limit.
These comparisons leave TypeBT's own [session speed limits](../docs/control.md#session-speed-limits)
disabled. The receiver drives `--rate` identically for every sender.

## Reading the JSON Lines

The configuration includes the binary digest. Raw samples follow in execution
order, reversed on even repetitions. The last line reports per-sender medians.
Errors count as failed trials and cause a nonzero exit. Verified rates outside
±2% of target count as `off_target`; they remain in `all_verified_mib_s` and
the raw output, but are excluded from matched medians. Check `included`
before comparing senders. Keep raw samples outside the checkout.

- `mib_s` covers the first request through final block assembly, including
  pacing, framing and receiver copies. Replies must match outstanding requests
  and lengths. Full byte comparison follows timing. Setup, seed prechecks and
  handshake are excluded. `request_ready_s` spans connect through unchoke and
  can include worker startup and preload for `framed`.
- `cpu_s_per_gib` uses the sender's Linux task `schedstat` runtime delta per
  verified GiB. If a previously sampled thread disappears or runtime is
  unavailable, `coarse_ticks` uses process user + system ticks, which may
  round to zero. Threads born and gone between samples can escape accounting.
- `sender_runqueue_s` sums runnable time waiting for CPU across threads.
  `sender_off_cpu_s` estimates wall time minus CPU for single-threaded senders,
  including idle time and scheduler delays. Neither isolates socket stalls.
- `before` and `after` bracket the timed section. Summary `pss_kib` is final
  proportional set size; peaks may be higher. `rchar_per_byte` estimates
  logical read amplification, including unrelated read calls and excluding
  mapped access. Missing counters are `null`. Device reads remain unknown.

These single-peer diagnostics share host resources. Short trials are noisy.
Use repeated runs on a quiet host; loopback cannot establish LAN performance.

## Cache replay and interrupted verification

```sh
dogrun --no-cache --packages python3 -- python3 -I -B bench/replay.py \
  build/typebt --repeat 2 --rate 96
dogrun --no-cache --packages python3 -- python3 -I -B bench/resume.py \
  build/typebtd --mib 1024 --piece-kib 1024
```

`replay.py` makes two successive connections to the same seed. The first
pays for loading and verifying each piece. The second can use the resident
pieces. Both receivers verify every byte. `minflt` includes first touches
of anonymous memory; `syscr` counts read-like system calls. Neither
identifies the cost of hashing on its own.

`resume.py` generates a sparse zero-filled file and independently builds
its metainfo. It runs a strict check, kills a trusted check after observing
durable progress, reads the saved bitmap, then measures recovery, a second
restart and a forced recheck. The `interrupt` process counters precede the
kill; `saved_pieces` comes from the record after exit. All elapsed times
include control polling. A very small fixture can finish before the kill;
the driver reports this as a failed trial.

[Development scorecard](scorecard.md) · [Library scale](library.md) ·
[Merkle proof replay](proofs.md) · [Concurrent TCP uploads](fanout.md) ·
[Resident block costs](requests.md) · [Native TCP receiver](receiver.md) ·
[Daemon churn](churn.md) · [Sustained TCP upload](sustained.md) ·
[Paced qBittorrent transfers](reference-limits.md)

## Sustained cache turnover

```sh
dogrun --no-cache --packages python3 -- python3 -I -B bench/turnover.py \
  build/typebt --turnovers 5 --piece-kib 1024
```

`turnover.py` uses a single TCP connection and warms the OS cache by
generating the fixture and starting a verified seed. The receiver requests
a fresh 128 MiB of data per interval and then requests the final window
again. With five turnovers the file is 768 MiB; the receiver verifies
896 MiB including the replay. Use `--piece-kib 16` to exercise the full
8,192-slot limit or `--rate 96` to pace reads. Check `on_target` when
comparing matched runs.

The pipeline drains at every boundary. Times include a SHA-256 comparison
for every received block; compare CPU and read counts across phases within
this benchmark. `seed.py` checks the whole result after timing and uses a
different fixture, so the two throughput numbers are not interchangeable.
Count minor faults separately from allocations: a process can reuse
allocator pages even when the program requests a new buffer.
