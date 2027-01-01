# Daemon churn on private loopback

From a clean, disposable Linux worktree with a release `build/typebtd`, run:

```sh
dogrun --no-cache --packages python3 -- python3 -I -B bench/churn.py build/typebtd
```

The default is 15 seconds of traffic. `--seconds` accepts integers from
10 to 86400. For an explicit one-hour run, allow time for startup and
shutdown in the outer command runner and stream JSON Lines to a fresh file:

```sh
out=$(mktemp)
dogrun --no-cache --packages python3 -- python3 -I -B bench/churn.py build/typebtd \
  --seconds 3600 >"$out" && tail -3 "$out"
```

Keep Dogrun offline with its default private loopback. The harness requires
`/workspace` and only `lo`; these checks alone cannot prove isolation.
It creates temporary state, credentials, metadata and two deterministic
SHAKE-256 files under the guest's `/tmp`. It starts a fresh daemon with
only that data root allowed. No trackers, discovery, external peers or
existing sessions participate. The report includes the binary digest and
omits daemon logs, HTTP bodies, tokens, paths and transfer or peer IDs.

## What runs

- One IPv4 TCP receiver reads a 4 MiB seed in 64 KiB pieces. It sends
  eight requests for 16 KiB blocks every 125 ms at most, with no catch-up.
  Each batch must return exactly the requested keys and bytes in any order.
- On each connection the receiver first requests and cancels the block
  immediately after the 64 required blocks. Odd connections send both
  frames together; even ones wait for a readable socket before sending
  the cancellation (`late_cancels`). A reply already in flight is legal
  once and undergoes the same byte check. Each delayed cancellation must
  return its block. After eight batches the receiver requests eight more
  blocks and closes without reading them.
  The next connection starts at the cancelled block and re-requests all
  eight abandoned blocks, wrapping through the fixture. The time limit
  can end the last connection early after a complete batch.
- Concurrently, one viewer samples the full snapshot about once per second.
  The same control loop uses the operator credential to alternate adding
  and removing a separate 64 KiB seed every two seconds, starting at one
  second. It confirms seeding and removal through the viewer. Any remaining
  secondary seed is removed at the end.

Budget about 1 MiB/s of verified traffic plus cancellation and disconnect
overhead, up to 21,600 add/remove cycles and roughly 50 MiB of output per
day. The harness retains no sample history. Persistent state updates can
cause significant filesystem sync traffic on long runs. The daemon has
20 seconds of additional deadline allowance for setup and drain; bounded
peer cleanup and the five-second SIGTERM grace period can add time.

## Reading the result

Require exit zero, `drained` with zero peers and pending bytes, `shutdown`
with `clean: true` (exit zero and endpoint removed), and `result` with
`errors: 0`. The first failure ends the run; an incomplete log is
inconclusive. A pass requires a completed reconnect with repeated blocks
and at least one secondary transfer cycle.

Compare `baseline`, `sample` and `drained` rows:

- `pss_kib`, `fds` and `threads` cover only the daemon. Expect cache growth
  on the first pass, then look for continuing growth across many cycles.
  Compare drained FDs with baseline. Linux `/proc` samples are approximate.
- `verified_bytes` includes verified `cancel_replies`. `canceled` counts
  requests the daemon actually removed from its queue. At drain, those
  two cancellation counts must add up to `cancels_sent`. `disconnects`
  counts deliberate tail closes. At drain, `uploaded` may lead verified
  bytes by at most those abandoned tails. Other samples span separate
  observations. The main seed's payload reads must stay within 4 MiB
  across reconnects; the probe reports cache hits and misses separately.
- `viewer_ms` includes the snapshot round trip and JSON parsing.
  `pending_bytes` can miss short queues between samples. `cpu_ns` and
  `runqueue_ns` sum live threads' scheduler counters where available.
  Inspect trends alongside activity; no machine-specific thresholds are
  enforced.

This is a warm-cache reliability workload. It cannot establish peak
throughput, prove cancellation won a race, validate bytes discarded on
close or rule out leaks from a short run.

## Two one-hour runs

Both daemons completed the paced workload with zero errors, zero peers and
zero pending bytes at drain. Each used one thread throughout sampling and
exited cleanly. After warm-up, sampled PSS fell in the initial run and
stayed near 6,100 KiB with fair reads. Neither showed sustained growth.

| Measurement | Initial | Fair reads |
| --- | ---: | ---: |
| Verified bytes | 3,795,124,224 | 3,797,237,760 |
| Recovered disconnects / deliberate closes | 3,591 / 3,591 | 3,593 / 3,593 |
| Secondary add/remove cycles | 899 | 900 |
| Queue cancellations + verified replies = cancels sent | 1,796 + 1,796 = 3,592 | 1,797 + 1,797 = 3,594 |
| Main seed reads / cache misses | 4 MiB / 64 | 4 MiB / 64 |
| Cache hits | 239,306 | 239,112 |
| PSS, baseline / sampled peak / drain (KiB) | 2,119 / 6,124 / 5,635 | 2,124 / 6,128 / 6,091 |
| Median PSS, first / last 10 minutes (KiB) | 6,103 / 5,638 | 6,100 / 6,087 |
| FDs, baseline / sampled peak / drain | 9 / 15 / 9 | 9 / 11 / 9 |
| Viewer samples | 3,593 | 3,594 |
| Viewer median / p95 / p99 (ms) | 0.745 / 1.945 / 3.678 | 0.694 / 1.499 / 2.779 |
| SIGTERM to shutdown (ms) | 214.865 | 214.221 |

Use the hour command above with Python 3.14.10. Compute medians and
nearest-rank p95/p99 from `sample` rows only. Each wrapper's `build/typebtd`
SHA-256 matched the harness `config` row:

- Initial tree `bf8a60da58666696a3f27beb5c6256fee98abcff`:
  `082fa4f6b1f51b2b986b2feab9c2d0264c15c2960dd483d2a87bce6a6a3d01da`
- Fair reads tree `7a630f70dbb783a74b633e9c8c93b10f92ea4259` (`a75631d`):
  `7873f821af2892a58a678f58d2dd59d65591f2759ad76afcf439a258017ae74c`

For a repeat, build the initial daemon from `bc97848` (same daemon sources)
and use `a75631d`'s harness for both. The only change to `churn.py` was
the cancellation assertion, checked retrospectively on the initial drain
row. One run per binary with a single warm-cache receiver cannot establish
a scheduler effect on viewer latency or measure fairness between peers.
