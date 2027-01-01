# Restored library scale

Run from the checkout root in offline Dogrun with release binaries. Use
`--cli build/typebt` to verify the CLI view as well as the daemon API. Keep
the JSON Lines output outside the checkout and record the release flags
alongside the reported binary digest.

```sh
# Default: 0, 1,000 and 10,000 small single-file seeds
dogrun --no-cache --packages python3 -- python3 -I -B bench/library.py \
  build/typebtd --idle 5 --cli build/typebt

# Independent tracker pilot, then a sparse image pilot
dogrun --no-cache --packages python3 -- python3 -I -B bench/library.py \
  build/typebtd --counts 25 --announce --idle 1
dogrun --no-cache --packages python3 -- python3 -I -B bench/library.py \
  build/typebtd --images --counts 2 --announce --idle 1 --cli build/typebt

# Give each seed a distinct binary ID. Wait for every seed to return it.
dogrun --no-cache --packages python3 -- python3 -I -B bench/library.py \
  build/typebtd --counts 10000 --announce --tracker-ids --idle 125

# Compare HTTP and HTTPS with full tracker ID coverage (Bash)
for protocol in http https; do
  extra=()
  if [[ $protocol == https ]]; then extra=(--https); fi
  dogrun --no-cache --packages python3,openssl -- python3 -I -B bench/library.py \
    build/typebtd --counts 10000 --announce --tracker-ids "${extra[@]}" \
    --idle 125 --cli build/typebt
done

# Control: persistent-capable tracker, default daemon behavior
dogrun --no-cache --packages python3,openssl -- python3 -I -B bench/library.py \
  build/typebtd --counts 10000 --announce --tracker-ids --https \
  --keep-alive --idle 125 --cli build/typebt

# Candidate: same tracker and workload, daemon sharing enabled
dogrun --no-cache --packages python3,openssl -- python3 -I -B bench/library.py \
  build/typebtd --counts 10000 --announce --tracker-ids --https \
  --keep-alive --reuse-https-trackers --require-reuse --idle 125 --cli build/typebt

# Compare unlabelled and fully labelled libraries with a durable edit
for profile in empty max; do
  dogrun --no-cache --packages python3 -- python3 -I -B bench/library.py \
    build/typebtd --counts 10000 --idle 30 --refresh 6 --labels "$profile"
done

# Paused many-file stress test
dogrun --no-cache --packages python3 -- python3 -I -B bench/library.py \
  build/typebtd --counts 0 --many 1187 1189 --idle 5

# Two independent readers, 24 observations per reader after warm-up
dogrun --no-cache --packages python3 -- python3 -I -B bench/library.py \
  build/typebtd --counts 1000 10000 --idle 2 --refresh 24

# Give each seed a real upload history before the second measurement
dogrun --no-cache --packages python3 -- python3 -I -B bench/library.py \
  build/typebtd --counts 10000 --idle 2 --refresh 24 --after-upload 65

# Close each connection after one block, then read all 10,000 histories
dogrun --no-cache --packages python3 -- python3 -I -B bench/library.py \
  build/typebtd --counts 10000 --idle 60 --refresh 4 --after-upload 3 --history

# After expiry, the lifetime counters must still include all 10,000 uploads
dogrun --no-cache --packages python3 -- python3 -I -B bench/library.py \
  build/typebtd --counts 10000 --idle 2 --refresh 4 --after-upload 65 --history
```

## Full image profile

This is a **multi-hour** job. Use a quiet host, a sparse-capable disposable
filesystem and an outer timeout longer than startup plus measurement and
cleanup. Run a small pilot first. The example allows six hours for fixture
creation, restore, verification and initial announces, then a single
30-minute idle measurement on the populated daemon.

```sh
dogrun --no-cache --packages python3 -- python3 -I -B bench/library.py \
  build/typebtd --images --counts 10000 --announce --idle 1800 \
  --deadline 21600 --cli build/typebt
```

`--images` requires explicit counts. Each seed has a unique deterministic
4 KiB prefix followed by holes up to 1 GiB. Python hashes the first 1 MiB
piece including its zero tail and repeats the independently computed zero
piece digest for the other 1,023 pieces. The daemon must verify every piece
and report the full logical byte count. The harness checks initial sparse
allocation and reports payload `st_blocks` in bytes after shutdown.

At 10,000 seeds this means **9.77 TiB of logical verification**, roughly
39 MiB of prefixes and 195 MiB of v1 hashes before filesystem overhead.
Allow additional space for the manifest, about 20,000 files, daemon memory,
tracker state, Python and transient snapshots. Check sandbox quotas. Sparse
zero reads do not model physical device traffic or cold storage performance.

`--deadline` accepts 1–86,400 seconds per case. Defaults: 180 s for ordinary
cases, 600 s for dense, or 180 s plus 5 s per image at the largest requested
count. After readiness the limit resets to the measured idle duration plus
90 s. SIGINT or SIGTERM interrupts the driver, which terminates the child,
allows up to five seconds for shutdown, closes the tracker and removes the
temporary session. Forced termination of the driver can bypass cleanup.

## Tracker and verification

`--announce` enables a private IPv4 loopback HTTP tracker for active cases.
It returns no peers. Each info hash selects a stable 60–119 s interval;
initial announces follow verification. HTTP serves requests serially.
At 10,000 seeds expect roughly 116 regular announces per second on
average, with bursts. The tracker shares host resources with the daemon.

`--https` requires `--announce`. Use the pinned OpenSSL 3.5.9 package.
Before launch, `tests/tls_lab.py` creates a temporary CA and certificates
in the case's private directory. Only the daemon gets the CA path via
`SSL_CERT_FILE`. The tracker uses one loopback listener with up to 16
workers so a pending handshake cannot block other connections. It uses
`TCP_NODELAY` to avoid delaying short replies behind TLS session tickets.
The comparison includes this change in server concurrency.

`--keep-alive` requires `--https`. All generated public torrents share
one tracker URL. The fixture sends HTTP/1.1 with an exact `Content-Length`
and keeps a connection open only for HTTP/1.1 requests with a single
explicit `Connection: keep-alive`. It sends `Connection: close` otherwise,
including on an explicit close, at 1,024 requests or during shutdown.
The tracker allows 32 outstanding connections including the 16 workers.
Workers accept an idle disconnect and close idle sockets after one second.
Overload or a timeout partway through a request fails the case.
Before measurement a separate tracker serves three generated
announces over one CA-verified TLS connection, checking reuse twice and
an explicit close. Its counters never enter the results.

In this mode each window also reports cumulative `tls_accepted_total`,
`completed_total` (replies sent), `reused_total` (second and subsequent
replies on each connection) and `max_requests_per_connection` since
launch. `idle_reused` counts those reused replies sent during that
window. A reply can cross a sample boundary after its request arrives.
After both windows `reuse_check` waits up to five seconds for a quiet
scrape. The daemon must confirm every reply, the server must count
exactly one TLS accept or reuse per reply and the two reuse counters
must agree. The default control requires zero reuse. An older daemon
can omit its counter in a fresh-only run.

`--keep-alive` alone changes only the fixture and works with older
daemons. Add `--reuse-https-trackers` to pass that flag to the daemon.
It requires `--keep-alive`. Even with thousands of seeds, slow
verification can leave no other job ready to share a connection.

`--require-reuse` checks for a reused reply by the end of `before` in
every populated active case. It does not enable sharing. At `--idle 125` or longer
this explicit check also requires reuse during `before` itself. Short
pilots can show startup reuse with no regular announces. Compare
`idle_reused` with `idle_announces` before drawing conclusions about
regular traffic. Check `confirmed_responses` and ID coverage alongside
the server counts.

The tracker checks expected unique hashes, start and regular events, compact
mode, zero bytes left and zero traffic. It rejects early repeats beyond 0.1 s
and flags missed intervals after 5 s of grace, including the final outstanding
interval. The harness checks aggregate daemon successes against requests
observed around each metrics read, allowing 16 in-flight exchanges. It also
checks zero failures and timeouts and per-seed success in snapshots.

After both windows the driver records the number of requests per seed.
When any seed has reannounced, an untimed snapshot must show at least
that many daemon successes for each seed, allowing five seconds for
pending replies. `confirmed_responses` counts the verified requests
through this cutoff, which can include a few arrivals just after idle.

`before.tracker.protocol` and `after.tracker.protocol` identify the
listener (`http` or `https`). For HTTPS, check `tls_active_at_start` and
`tls_accepted` (new connections during the window) alongside
`idle_announces`. Nonzero values mean the sample can include TLS work.
A short quiet window after startup cannot estimate reannounce CPU.
These counters bracket the CPU sample approximately; daemon processing
can extend past a tracker reply.

`before.tracker` reports cumulative starts and announces plus the number of
requests and unique hashes observed during idle. Require `all_reannounced`
for the 30-minute profile. A short pilot may only exercise initial starts.
Shutdown announces are outside the measured interval.

With `--tracker-ids`, the tracker returns a 26-byte binary ID on each
`started` reply and omits the field on every later reply. Every regular
request must include the same eight-digit uppercase hexadecimal key,
peer ID and correct binary `trackerid` for that info hash. `ids_confirmed`
counts unique seeds that have echoed their ID since startup. At 125 s
or longer the harness requires a regular request from every seed during
idle. `id_coverage` reports `partial` until every seed in a populated case
has reannounced during idle. The tracker stores identities in memory and
never includes their values in output.
Run with and without the option to measure the cost of retaining IDs.

## Transfer labels

`--labels empty` and `--labels max` use a version-7 manifest with
unlimited rates and 32 KiB seeds. `max` gives each transfer eight unique
48-byte ASCII labels. Use an explicit populated count. Keep tracker,
upload and other payload profiles separate.

After the idle and optional refresh measurements, the driver checks every
restored label. It then changes the last transfer using the version a viewer
observed. The operator adds eight labels to an empty list or replaces the
last of eight. `labels.edit.seconds` times the local HTTP exchange, including
one synchronous durable save. `labels.edit.cpu_ns` measures daemon runtime
around that exchange. Each case checks a single replacement in the viewer
delta against a subsequent full snapshot and reads back the manifest.
Use the [label integration tests](../tests/test_labels.py) for restart and
failed-write coverage.

## Preview a flat collection

```sh
dogrun --no-cache --packages python3 -- python3 -I -B bench/preview.py \
  build/typebt --count 10000 --trials 12
```

This Linux test creates 10,000 single-file v1 torrents, a `.fastresume`
sidecar per torrent and 312.5 MiB of payload. Each trial starts two
fresh CLI processes, alternating which runs first: size matching or full
verification. Both write JSON to a temporary file. `wall_ns` includes
process startup through exit; `cpu_ns` comes from `/proc/PID/schedstat`.
The driver checks every name, identity, size and result after timing.
Each pair must differ in `rchar` by exactly the logical payload size.
The files were just generated and may already be cached. This measures
logical reads and CLI cost; it cannot measure physical drive throughput.

## Other profiles

The remaining cases use fresh temporary version-1 manifests and digest-named torrent
copies written without per-entry sync. Startup excludes fixture generation
and import durability. The default payload is a unique 32 KiB SHAKE-256 file
with two 16 KiB pieces. Allow about 313 MiB of payload at 10,000 seeds.

`--dense` divides each 32 KiB file into 1,024 small pieces. It exercises
the image-sized hash table and quiet hash page eviction with much less
verification work. `--many` creates paused metadata with 128 files per torrent,
160-byte path components and no payload. It excludes tracker activity. The
example counts bracket 32 MiB with the original 128-file preview. Deferred
previews can make both snapshots succeed. A size-limit 503 records the error
body size and triggers independent first and last ID file-page checks.

## Reading the measurements

- `listen_s` runs from launch to the daemon's control announcement.
  `check_wait_s` continues until viewer metrics confirm readiness, logical
  verification bytes, tracker health if enabled and zero peer activity.
  `ready_s` includes both. `ready_cpu_s` reports cumulative daemon CPU at
  readiness, including restore, verification, tracker and metrics work.
  Poll spacing is 50 ms, or one second above ten
  images, plus request latency.
- `before` measures `--idle` seconds (1–1,800) after metrics and before any
  snapshots. An empty baseline always runs. Its idle and every `after`
  follow-up are capped at five seconds. Above 60 s select exactly one
  populated case. The driver takes no snapshots or metrics during idle.
- `samples` show elapsed time, cumulative daemon CPU nanoseconds, proportional
  set size, open file descriptors (including sockets) and optional cumulative
  idle announces at start, every minute and end. `core_pct` uses the full
  window's Linux task `schedstat` runtime delta as a percentage of one core.
  It assumes a stable thread set. Short samples are noisy.
- `pss_kib` comes from daemon `smaps_rollup`, including shared-page charges.
  It excludes the driver, tracker, CLI and unmapped page cache. `increment_kib`
  subtracts the empty endpoint for that phase; `mib_per_1000` normalizes this
  difference. Inspect the time series for drift. Tiny cases amplify fixed
  overhead and shared-page noise. Samples can miss transient peaks.
- Two Unix socket snapshots follow the main window. Timing ends at HTTP
  body receipt. Python then checks every ID in order, state, geometry,
  verified counts, file count and zero traffic. Optional CLI timing includes
  process startup and stdout capture after the follow-up window.
- `--refresh N` adds up to 64 paired reads after the two idle windows.
  One reader always requests the full list; the other follows its own
  cursor. The order alternates. The harness checks every full response
  and applies updates by ID. With discovery off it also requires exact
  equality across observations and zero replacement rows. `refresh` reports
  individual samples and medians for elapsed seconds to body receipt, body
  bytes, returned rows and daemon CPU nanoseconds. CPU includes any other
  daemon work between scheduler samples. These back-to-back requests omit
  Python decoding time and client rendering; they measure refresh cost,
  not sustained idle CPU with an open window.
- `--after-upload SECONDS` adds a second set of pairs after the quiet
  run. Use `--refresh` and the default 32 KiB seeds with discovery off.
  An isolated TCP peer connects to every seed in turn and checks the
  requested prefix against the generator. The default request covers
  the entire first piece (16 KiB). `uploads` includes
  connection setup. `cooldown` measures the 3–180 seconds after the last
  peer disconnects. The payload pool can retain data throughout this
  window. `post_refresh` checks all three event ages against full reads
  and requires a replacement whenever the displayed reason changes.
  During the first minute that reason can change every second. A 65 s
  wait measures older events; longer runs can cross minute boundaries.
- `--history` requires a populated case and `--after-upload 3..30` or
  `65..180`.
  Seed `i` (starting at zero) serves `16384 - i` bytes so a swap between
  IDs changes both expected totals. Each cache miss still reads a full
  16 KiB piece. The driver checks one request per ID, bytes sent and
  bytes read in snapshots and aggregate metrics, then repeats the
  per-ID checks during `post_refresh`.
  Between cooldown and `post_refresh` it reads each history once in
  upload order, checks the ID and action version, and recomputes rates
  from each interval's bytes and duration. Contiguous intervals must
  reach back to readiness or the rolling 60-second cutoff, whichever
  is later, and end with a quiet interval less than two seconds old
  (two nominal sampling periods). Older idle frames can expire
  during the sweep. At 3–30 seconds all uploads must remain in the
  window. At 65–180 seconds the window must contain only quiet samples,
  even though the snapshot and lifetime metrics still include all uploads.
  Both cases check the interval count against the aggregate gauge.
  `p50_s`, `p99_s` (nearest rank)
  and `max_s` cover each Unix socket request through body receipt.
  `seconds` includes client decoding and validation. `cpu_s` measures
  daemon CPU during the whole sweep. Normal inspectors read a single
  selected transfer per refresh.
