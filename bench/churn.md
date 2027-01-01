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
