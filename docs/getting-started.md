# Run TypeBT locally

[Build TypeBT](#build-and-test), then [try a transfer](#try-a-transfer)
or [open the web UI](#control-a-library). Both examples use the same
generated files. Run the commands from the repository root in an isolated
Linux environment. Use the same private loopback network for both terminals
and the browser.

TypeBT accepts only `127.0.0.1` and `::1`. It cannot join public swarms,
bind to a production VPN or securely serve a remote browser. Use disposable
files and keep existing torrent libraries and tracker credentials out of
this environment.

## Build and test

Use [Blood 0.0.28](https://github.com/anomalyco/blood/releases/tag/v0.0.28)
with its matching standard library, Clang and LLD. The CLI and daemon link
against OpenSSL 3 (`libssl` and `libcrypto`). Make both libraries available
at link time and at runtime. The examples use Python 3 and the web build
uses Node.js built-ins. The [native desktop app](../desktop/README.md#reproduce-the-offline-linux-check)
has a separate workspace and build inputs.

On NixOS, set `export BLOOD_CC="$PWD/scripts/openssl-cc"` before building
so the executables can find the libraries for the selected `openssl`.

With that toolchain on `PATH`, build the CLI, daemon and web UI:

```sh
mkdir -p build
blood --frozen build --release typebt.main -o build/typebt
blood --frozen build --release typebtd.main -o build/typebtd
node web/build.cjs
```

[Try the sample transfer](#try-a-transfer), [open the web UI](#control-a-library)
or [run the test suite](#run-the-test-suite).

## Try a transfer

The example generates a 229,383-byte payload split over three files, a trackerless torrent and a matching magnet link. Run it from the checkout root in a private loopback namespace. Choose a fresh `lab` directory: the generator refuses to replace existing data.

```sh
umask 077
mkdir lab
python3 -I -B tests/fixtures/check-vector.py --write lab/data
build/typebt inspect lab/data/sample.torrent --json
build/typebt verify lab/data/sample.torrent lab/data --json
build/typebt seed lab/data/sample.torrent lab/data --listen 127.0.0.1:49160
```

The first `verify` should report four verified pieces, zero failures and
229,383 verified bytes. The `seed` command keeps running until you stop it.

From a second terminal in the same namespace and checkout:

```sh
mkdir lab/received
build/typebt download lab/data/sample.torrent lab/received --connect 127.0.0.1:49160
build/typebt verify lab/data/sample.torrent lab/received --json
```

The second `verify` should report the same four pieces. Stop the seed with
**Ctrl+C** when you finish the demo.

`ROOT` is the directory **containing** the named file or top-level directory. The destination directory must exist and the final name must be free.

TypeBT can upload verified pieces while it downloads the rest. A piece becomes available only after its hashes match and the staged writes have synced. The standalone downloader exits after verification and publication. Run the same command after an interruption to recheck the stage and fetch missing pieces.

For outgoing seeding, start a listening downloader and specify its address with `--connect` on the seed. `--announce` enables loopback HTTP, HTTPS and UDP trackers with explicit ports. Private torrents require that option and forbid manual peers.

For a public download, `--web-seed` enables the torrent's [HTTP and HTTPS mirrors](compatibility.md#web-seeds). Check the counts with `typebt inspect FILE`. TypeBT checks each piece before sharing it, including data received over HTTPS.

[HTTPS trackers](compatibility.md#https-trackers) and mirrors need a certificate trusted by OpenSSL with the loopback IP in its subject alternative names. For a test CA, set `SSL_CERT_FILE` to the CA certificate in the environment of the daemon or standalone transfer. Restart that process after changing the trust store. The [HTTPS control listener](#optional-https-control) has a separate certificate and temporary-token policy.

For large libraries with a common public tracker, `typebtd --reuse-https-trackers` lets queued seeds share a verified HTTPS connection. **The tracker can link those seeds to the same daemon.** The option is off by default and excludes private torrents, downloads, stops and completions. See [connection reuse](compatibility.md#sharing-https-tracker-connections).

`typebt magnet - --connect IP:PORT` reads a magnet URI from standard input and writes binary metainfo to standard output. Redirect it to a fresh file and check the exit code before importing it. Tracker hints never become part of this output.

### Require the Linux loopback device

Add `--interface lo` to `typebt seed`, `typebt download`, `typebt magnet` or `typebtd` to bind swarm traffic to the loopback device as well as a numeric loopback address. TypeBT checks the kernel's binding before it connects, listens or sends. Startup fails if the binding is unavailable. If it later fails verification, the daemon closes swarm sockets and retries on the same device and port.

The daemon [remembers this requirement](control.md#required-interface) for the entire state directory, including after a crash. Older builds cannot open a pinned session. The standalone CLI applies the option to one invocation.

## Preview a saved library

`typebt preview TORRENTS_DIR ROOT` checks which saved torrents match the
files under a single data parent. The default checks names and sizes
without opening payload files. Add `--verify` to read the files and
check every piece. This command runs locally, without a daemon, tracker
connection, import or checkpoint.

Try both passes on the [generated example](#try-a-transfer) after stopping
the seed:

```sh
mkdir lab/torrents
cp lab/data/sample.torrent lab/torrents/
build/typebt preview lab/torrents lab/data
build/typebt preview lab/torrents lab/data --verify --json
```

Use separate, stable lab directories with the original torrent names.
`matched` means only that the layout fits. `verified` also confirms the
piece hashes. Review [the report and limits](preview.md) before
interpreting missing files, duplicate entries or hard links.

## Control a library

After the [build](#build-and-test), reuse `lab/data` from the [sample transfer](#try-a-transfer) or generate the sample once in a fresh checkout:

```sh
umask 077
mkdir lab
python3 -I -B tests/fixtures/check-vector.py --write lab/data
```

Keep the state directory private (0700) and separate from the allowed data root. Use absolute paths without symlinks, including every ancestor. Start the daemon:

```sh
umask 077
mkdir -p "$PWD/lab/state"
build/typebtd --state "$PWD/lab/state" --allow-root "$PWD/lab/data" \
  --web "$PWD/build/index.html" --metrics
```

The daemon prints two addresses. Open the **control** URL in a browser on
the same host. The address after `listening` is for BitTorrent peers.

Enter the contents of `lab/state/viewer-token` for read-only access or
`lab/state/token` for operator access. The browser uses tab session storage.
**Never put a token in a URL or command argument.** The CLI and desktop use
the owner-checked Unix socket by default.

### Add the sample seed

In another terminal, with the daemon running:

```sh
build/typebt add "$PWD/lab/data/sample.torrent" "$PWD/lab/data" --state "$PWD/lab/state"
build/typebt status --state "$PWD/lab/state" --viewer
build/typebt metrics --state "$PWD/lab/state" --viewer
```

The web UI should now show `typebt-v1-boundary` at 100%. Select it and
open **Activity**. With no peers connected, the **Peer discovery** message
explains why the seed is idle.

`add` defaults to checking an existing seed. Add `--download` for a new destination. The daemon shares verified pieces after publication. `pause`, `resume`, `recheck` and `remove` take the transfer ID shown by `status` and the same `--state DIR`. Removal keeps the original torrent, stage and payload. The daemon stores its own metadata copy and a durable session manifest.

### Refresh and access

Both graphical clients [refresh changed rows](control.md#refresh-a-library) once a second. If a refresh fails, the last good view stays visible offline, writes are disabled and the next request fetches the complete library.

To revoke a browser token without interrupting transfers, run `build/typebt access rotate viewer --state lab/state` or replace `viewer` with `operator`. The [local command](control.md#rotate-a-credential) replaces that role’s token file. Browsers using the old token must reconnect.

For a single client, [issue a temporary token](control.md#temporary-client-access) with `build/typebt access issue viewer --ttl 900 --state lab/state`. It expires in 15 minutes. Use `build/typebt access list --state lab/state` to find its ID, then `build/typebt access revoke ID --state lab/state` to end it early.

### Organize transfers

Select a transfer. In the web client, choose **Edit** beside **Labels** in
Activity. On desktop, open **Labels…** in the inspector. Separate labels
with commas. They stay with the transfer across restarts and never change
where TypeBT stores the files.

Search for part of a name or label, use `label:Research` for an exact
case-sensitive match, or enter `label:` to find unlabelled transfers.
For the sample above:

```sh
state="$PWD/lab/state"
id=1389a6d2d963c274884afe7a0544f71a68da8ed9
build/typebt labels "$id" --state "$state" --set "Research, North Sea"
build/typebt labels "$id" --state "$state" --viewer
build/typebt labels "$id" --state "$state" --clear
```

The first change [upgrades the session manifest](control.md#required-interface).
Clearing all labels keeps that version. See [limits and concurrent edits](control.md#transfer-labels).

### Change a seed's location

Pause a full seed and open **Location…** as an operator. Enter the
**parent directory on the daemon host**. Check the full path before
confirming. TypeBT keeps the torrent's original name.

- **Relink** verifies a file or folder already in the new location.
  TypeBT updates its reference and leaves both locations untouched.
- **Move file** verifies the original, then renames it on the same
  filesystem. The old path disappears. The destination must be free.
  This operation [upgrades the session](control.md#required-interface).

Try relinking the generated folder from the example above:

```sh
state="$PWD/lab/state"
id=1389a6d2d963c274884afe7a0544f71a68da8ed9
build/typebt pause "$id" --state "$state"
mkdir lab/data/archive
cp -R lab/data/typebt-v1-boundary lab/data/archive/
build/typebt location "$id" --state "$state"
build/typebt relink "$id" "$PWD/lab/data/archive" --state "$state"
build/typebt resume "$id" --state "$state"
```

The CLI waits for the result. Both operations leave the seed paused.
Resume verifies it again before sharing. If a move is on hold, the file
may already be at the destination. Check both paths and follow the
[recovery instructions](control.md#recover-an-interrupted-move).

### Inspect recent activity

Select a transfer and open **Activity** to see the last minute of connections, interest, upload requests and throughput. Drag across the chart or use the arrow keys to inspect an interval. A peer can request data and disconnect between observations. Its requests and bytes still count, even if the chart shows zero connected peers.

Use the ID from `status` to read [the same history](control.md#inspect-transfer-history) from the daemon. Add `--json` for the raw samples.

```sh
id=1389a6d2d963c274884afe7a0544f71a68da8ed9
build/typebt history "$id" --state "$PWD/lab/state" --viewer
```

### Limit transfer speed

Open **Speed limits** in either graphical client or use `typebt limits`. The daemon saves one upload limit and one download limit for the entire library. Values are whole KiB/s. Zero removes the limit in that direction.

```sh
state="$PWD/lab/state"
build/typebt limits --state "$state" --viewer
build/typebt limits --state "$state" --upload-kib-s 4096 --download-kib-s 16384
build/typebt limits --state "$state" --upload-kib-s 0
```

The last command leaves downloads at 16 MiB/s. Standalone `seed` and `download` accept `--upload-kib-s`; `download` also accepts `--download-kib-s`. Those values last for one invocation.

TypeBT spaces out upload blocks and new requests. Work already in progress can finish, so a short sample can exceed the limit. At low rates, interested readers take turns. **Peers** shows who is waiting for an upload slot, a download buffer or permission from the other peer to resume a partial piece. [Pacing, concurrent edits and metrics](control.md#session-speed-limits).

### Add a magnet

Run the [standalone seed](#try-a-transfer) on port 49160. If you already
generated the sample, repeat only the `seed` command. Use a separate
daemon session for the download: the web demo's session already has this
torrent ID. In a second terminal:

```sh
umask 077
mkdir lab/magnet-state lab/data/from-magnet &&
build/typebtd --state "$PWD/lab/magnet-state" --allow-root "$PWD/lab/data" \
  --web "$PWD/build/index.html"
```

In a third terminal, pass the magnet link on standard input:

```sh
state="$PWD/lab/magnet-state"
build/typebt add - "$PWD/lab/data/from-magnet" --state "$state" \
  --download --connect 127.0.0.1:49160 < lab/data/sample.magnet
build/typebt status --state "$state" --viewer
```

In the web or desktop app, paste the link in the metadata field and enter the peer address. TypeBT fetches metadata over TCP, verifies every supplied identity and saves a public torrent before starting the transfer. Choose an explicit peer you trust to see the swarm identifier. [Import options and cancellation](control.md#import-a-magnet).

### Choose files and download order

Select **Start paused** when adding a download, then open **Files**. Choose **Skip** for files you don't want. Keep at least one nonempty file. To include a file again, choose **Low**, **Normal** or **High**. The first **Resume** or **Recheck** locks which files to download. You can still change their order while downloading. A shared piece takes the highest priority among its included files.

To download just file B, run the [standalone seed](#try-a-transfer) on
port 49160. If the sample already exists, repeat only the `seed` command.
In a second terminal, start a daemon with its own state and destination
so you can keep the earlier examples:

```sh
umask 077
mkdir lab/subset-state lab/data/subset &&
build/typebtd --state "$PWD/lab/subset-state" --allow-root "$PWD/lab/data" \
  --web "$PWD/build/index.html"
```

In a third terminal, add the download paused and skip files A and C:

```sh
state="$PWD/lab/subset-state"
id=1389a6d2d963c274884afe7a0544f71a68da8ed9
build/typebt add "$PWD/lab/data/sample.torrent" "$PWD/lab/data/subset" \
  --state "$state" --download --paused --connect 127.0.0.1:49160
build/typebt files "$id" --state "$state"
build/typebt priority "$id" 0 skip --state "$state"
build/typebt priority "$id" 2 skip --state "$state"
build/typebt files "$id" --state "$state"
build/typebt resume "$id" --state "$state"
```

This publishes only `typebt-v1-boundary/B` (98,291 bytes). Verifying it requires two whole pieces (131,072 bytes). The first overlaps A. TypeBT keeps the last 32,781 bytes of A in a private `.typebt-…` directory beside the published directory. **Keep both directories together.** The daemon rechecks both on restart. It reports `sharing` and offers the two verified pieces to peers, including the bytes from A.

The CLI shows up to 128 files at a time; use `--offset 128` for the next page. [Selection, priority and version rules](control.md#file-priorities).

### Interrupted seed checks

The safe default is a full check. Start `typebtd` with `--trust-stat` only if you control the writers and the filesystem reliably changes the file generation on every edit. Keep the state directory private. The daemon then saves verified seed progress under `STATE` and reuses pieces after a restart or pause. Replacing a file invalidates every piece that touches it. Open **Files** in either graphical client to see how much of the current check came from a checkpoint.

Use **Recheck** to discard prior trust and hash the payload again. Staged downloads, published subsets and interrupted publications always rehash all required pieces. [Checkpoint details and counters](control.md#seed-checkpoints) · [Restart benchmark](../bench/scorecard.md#interrupted-checks).

## Optional HTTPS control

The [web UI example](#control-a-library) uses HTTP. For a local HTTPS API
test, stop that daemon first. Use a disposable session: **enabling HTTPS
prevents subsequent HTTP starts for that state directory**. Follow the
[certificate setup](control.md#optional-https-control) through the key
permissions step, then start the daemon with all three TLS flags and
without `--http`:

```sh
build/typebtd --state "$PWD/lab/state" --allow-root "$PWD/lab/data" \
  --https 127.0.0.1:0 --tls-cert "$PWD/lab/loopback.pem" \
  --tls-key "$PWD/lab/loopback.key" --web "$PWD/build/index.html" --metrics
```

The daemon prints `control https://127.0.0.1:PORT` with the assigned port;
`STATE/endpoint` contains that complete URL. Issue a temporary viewer or
operator token through the owner-checked Unix CLI before making an API
request. Permanent `token` and `viewer-token` credentials are refused on
TLS. Account management remains owner-only on the Unix socket.

HTTPS requires TLS 1.2 or newer, a valid leaf date, an exact loopback IP SAN,
and a matching chain and unencrypted key. Paths must be canonical and absolute
with no symlink in any ancestor or the final file. The key must be owned by
the current account, single-linked and mode 0400 or 0600. It cannot be under
the allowed data root except inside the protected state directory, and
state-owned names are reserved against accidental replacement. Keep the
trusted `--web` bundle separate from the key and outside both directories.

The first validated HTTPS startup saves manifest version 11, or 12 with
`--interface lo`, including `https: true` and the current speed limits.
After that, the daemon refuses to start that session over plaintext HTTP.
See [HTTPS control](control.md#optional-https-control) for the client
example, Host/Origin rules, cleanup and caveats, and
[manifest compatibility](control.md#required-interface) for versions
1–12. The graphical clients still use HTTP or the Unix socket.

## Integrity and resource limits

- Verification hashes every piece by default. `verify ... --checkpoint DIR --limit-pieces N` writes progress and exits 3 if work remains. For a trusted, stable filesystem only, use `--checkpoint DIR --trust-stat` to reuse pieces whose file generations still match. A checkpoint checksum detects damage; it cannot protect state from its owner.
- Downloads require exclusive ownership of the private `.typebt-` staging area. Descriptor-relative traversal, advisory locks, identity checks and a second verification pass protect publication. Keep source and staging files stable for the entire check or download. TypeBT locks and tracks cooperating writes. An external editor can change a file after its final check and before publication; there is no filesystem snapshot. Interrupted initialization can leave scratch files for inspection. Never merge them into a destination by hand.
- Each session has a 128 MiB piece pool, up to 64 MiB reserved for assembling and committing downloads, four active checks, 16 tracker exchanges and a 256 MiB estimated metadata budget. Socket buffers, control responses, hash state, filesystem cache and allocator overhead are separate. A 10,000-transfer limit also applies.
- [Control API and metrics](control.md) · [Performance results](../bench/scorecard.md) · [Seeding benchmark](../bench/README.md) · [Restored library measurements](../bench/library.md).

Benchmark results apply to the named workload. Isolated loopback and sparse fixtures cannot establish physical read amplification, production throughput or a client ranking.

## Run the test suite

The tests use the `openssl` command to generate disposable certificates.
On NixOS with Dogrun, start with an existing trusted Blood distribution and a clean, dedicated worktree. The helper copies the toolchain into a disposable directory and runs offline. The optional switches add isolated Chromium and real-client tests.

```sh
export TYPEBT_OFFLINE_TOOLCHAIN=/path/to/blood-0.0.28/libexec/blood
scripts/offline --browser --reference
```

For the core checks alone, run `scripts/offline` without switches. It runs Blood checks, lint, development and optimized native tests, builds both release binaries and the web bundle, then runs the independent fixture, network, magnet and daemon suites. Output is in `build/`.

Add `--slow` to exercise real clients at 1 KiB/s. With `--reference`, that also runs four [paced qBittorrent transfers](../bench/reference-limits.md). Allow about 40 extra minutes for both sets of slow cases in sequence.

To run the underlying `scripts/check` directly, mount the checkout at `/workspace` in an isolated Linux environment with only interface `(1, "lo")`. Put the matching `blood`, `openssl` and compiler tools on `PATH`. Make the OpenSSL 3 libraries available at link time and at runtime. In the Nix environment, `scripts/offline` sets `BLOOD_CC=/workspace/scripts/openssl-cc` to record the matching library path in each executable. Some tests check the working directory and interface list before opening sockets.

The reference tests use qBittorrent and Transmission with new profiles and generated payloads. Transmission can connect directly to a listening TypeBT seed using its own saved peer list. A separate test uses a TCP relay. See [the interoperability notes](compatibility.md) for what each test establishes.
