# Sustained TCP upload on Linux

Run in a disposable worktree containing a release `build/typebtd`. Keep
Dogrun offline with private loopback. The harness checks `/workspace`
and the interface list; those checks alone cannot prove isolation.

```sh
# Short check, including a second pass over cached pieces
dogrun --no-cache --packages python3 -- \
  python3 -I -B bench/sustained.py build/typebtd --seconds 40 --peers 64

# Default: 16 hours, eight readers, 8 MiB/s across the session
out=$(mktemp)
dogrun --no-cache --packages python3 -- \
  python3 -I -B bench/sustained.py build/typebtd >"$out" && tail -4 "$out"
```

Allow the outer runner at least a minute beyond the traffic duration.
Use separate worktrees and default private network namespaces for concurrent
[churn](churn.md) and sustained runs. CPU and filesystem contention can
still affect both. Options are integer `--seconds` (10–86400), `--peers`
(1–64) and `--upload-kib-s` (1024–65536, default 8192).

## Workload

The daemon starts with fresh state and metrics enabled. The harness sets
the session limit once and adds one trackerless seed with the operator
credential. It then uses only the viewer credential. Temporary state and
the 128 MiB SHAKE-256 fixture live under the guest's `/tmp`. There are
no external peers, discovery services or existing data roots.

Each TCP reader stays connected and rotates through the entire file,
starting at a staggered 4 MiB boundary (32 possible starting positions).
It keeps up to eight 16 KiB requests in flight, checks reply keys and
compares every payload byte with the original. Each 256-block window
finishes before the next starts. The harness retains one fixture and a
bounded window per peer. The default transfers about 450 GiB over loopback
without saving received payloads. Budget roughly 60 MiB for streamed JSONL
at eight peers, more at 64. No sample history accumulates in memory.

## Reading the JSON Lines

Require exit zero, `drained` with empty queues and zero peers, `shutdown`
with `clean: true` and `result` with `errors: 0`. An interrupted log is
inconclusive. Failure reports contain exception types and source lines;
the harness omits credentials, HTTP bodies, peer addresses and daemon logs.

- `config` identifies the executable and workload. `startup` measures time
  to both listeners. `baseline` follows seed verification. `sample` runs
  about once a second during traffic. `viewer_ms` times the authenticated
  snapshot including parsing. The subsequent metrics scrape and Linux
  process samples run synchronously, so observation can delay readers.
- `replies`, `reply_p99_ms` and `reply_max_ms` cover responses since the
  previous sample, including the final drain at `complete`. Each duration
  runs from sending a request batch through receiving a full block. It
  includes time waiting for upload credit. These are interval percentiles;
  averaging them cannot recover a percentile for the full run.
- Top-level `pss_kib`, `fds`, `threads`, `cpu_ticks` and `cpu_ns` describe
  the daemon. `harness` has the same fields for Python. Divide tick deltas
  by `ticks_s` for CPU seconds. `cpu_ns` sums live threads' schedstat
  values. Compare PSS after warmup and FDs before and after the run;
  these samples expose trends without imposing a process memory limit.
- `pool_bytes` must stay within 128 MiB at every scrape. After requests
  finish, each cache miss must account for one 64 KiB piece, total seed
  reads must equal resident bytes and hits must be positive. Once any
  reader traverses the file, the entire fixture must be resident. This
  exercises reuse at capacity; it does not test eviction.
- `reader_bytes` gives cumulative verified bytes in connection order.
  Compare successive rows for short-term progress. `jain` measures
  cumulative fairness (1 means equal shares). Ten seconds without a reply
  fails the run. The harness checks gaps on every reply, at the end of
  the active interval and about once a second while work is outstanding.
- The receiver checks every aggregate payload prefix against monotonic
  elapsed time at the configured cap plus up to 50 ms initial credit.
  `rate.cap_fraction` counts verified replies whose last byte was read
  before the cutoff. The request sender checks the same deadline before
  each new batch. Below 90% fails the run; check host contention too.
  `drain_s` covers the tail after issuance stops.
- `complete` precedes socket closure. Each reader must match its daemon
  peer counter. At `complete` and `drained`, snapshot `uploaded` and
  metrics `accepted_bytes` must equal `verified_bytes`; both request
  counters must equal the verified block count. Live samples can differ
  by outstanding work. Clean shutdown requires exit zero after SIGTERM
  and removal of the control endpoint.
