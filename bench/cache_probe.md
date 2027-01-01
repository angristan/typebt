# Resident page promotion

Run `python3 -I -B bench/cache_probe.py --repeat 3` in the offline Dogrun
build environment with the pinned Blood compiler. The runner checks and
lints the probe, then builds `typebt.main` with `--frozen --release` in
a temporary workspace. A small CLI entry point prints the session probe's
results using the existing package permissions.

Each trial starts a fresh process. Each case fills a new pool with 1, 16,
64 or 8,192 synthetic 16 KiB pages. The two paths use identical fixtures:

- `promote` performs the resident hit operation and borrows the page as
  the sender does.
- `borrow` looks up the page without updating recency. This control would
  change eviction behavior if used in the sender.

Each path uses four cyclic traces:

- `sequential` visits ascending keys. `shuffled` repeats a fixed
  Fisher–Yates permutation (seed 42). Both promote the oldest page on
  every hit after warmup when the pool has more than one page.
- `same` repeats the newest key. This isolates redundant promotions
  across lookups. The sender already shares a borrow across consecutive
  blocks of one piece within a send turn.
- `mixed` interleaves a forward reader with requests for earlier pieces.
  Before piece `i`, visit the piece 2, 3, half a pool or 1 position behind
  it, cycling through those gaps and wrapping at the pool boundary. This
  synthetic trace exercises middle promotions and varying reuse distances.
  It models interleaved demand without simulating peer scheduling.

All four traces coincide for one page. Trials alternate which path runs
first. Warmup covers 32,768 hits, an integer number of cycles. Timing
covers 262,145 hits, one hit into the next cycle. The extra hit changes
the newest page for every rotating promotion case. Compare times per hit;
allocation totals include that extra hit.

The probe passes each key and the returned eight-byte payload tag through
`black_box` and checks equality on every hit. After warmup and again after
timing, it checks page lengths, tags, pool accounting and oldest-first
order. For rotating promotions it derives that order from each key's last
position in the final complete cycle plus any partial cycle. Borrow-only
and newest-page hits must preserve insertion order. The final check catches
a skipped final rotation, but later hits can mask an earlier missed update.

The JSON lines include the Blood version, build command, executable SHA-256,
per-trial elapsed nanoseconds per hit, Blood heap allocations, cumulative
allocated bytes and buffer copies, then median times. The counters cover
only the timed loop. Elapsed time includes scheduling delays. The probe
excludes request handling, storage, hashing and network I/O.

For a candidate cache, keep the keys, access traces, counts and checks
fixed. Adapt `probe_hit` to the sender's actual lookup path and `probe_check`
to the cache's oldest-first order if its representation changes. Keep
fixture insertion on the production insertion path. Compare the same
compiler and flags, record both binary hashes and confirm any gains with
[resident requests](requests.md) and [TCP turnover](README.md#sustained-cache-turnover).
