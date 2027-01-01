# TypeBT Desktop

The native Blood app connects to [your local daemon](../docs/getting-started.md#control-a-library).
You can close the window and leave your transfers running.

![Native desktop app showing ten sample transfers and a seed with earlier upload requests but no peers currently connected.](../docs/images/desktop.png)

*Linux headless capture with a sample library and simulated activity history.*

## Connect to a session

[Build the desktop app](#reproduce-the-offline-linux-check), then run one of these commands from the repository root:

```sh
desktop/.tools/typebt-desktop --state /absolute/path/to/state
desktop/.tools/typebt-desktop --viewer /absolute/path/to/state
```

Both commands use `control.sock` inside the daemon's private state directory
(0700). The path must be absolute and canonical. The client checks the Unix
peer's UID before sending the bearer from `token` or `viewer-token` (0600).
Viewer mode and `read_only` snapshots each disable writes.
The window [requests changes](../docs/control.md#refresh-a-library) once a
second when the daemon supports incremental snapshots. A failed refresh
keeps the previous data visible offline and triggers a full read. A change
of token discards the old session, including drafts and queued actions.
Check the result of any outstanding write before trying it again.

For a TCP-only daemon, pass `http://127.0.0.1:PORT /absolute/path/to/token`
instead. Use this only with a trusted listener: TCP cannot verify the peer's
account. Never pass the bearer itself on the command line.

Use **Ctrl/Cmd+F** to search and **↑/↓** to change selection.
Select a column heading to sort, then select it again to reverse the order.
Use the sidebar to switch themes for this session. The inspector
shows the daemon's reason, peer and tracker details, and files in pages of
128.

Open **Labels…** in the inspector to view or edit [transfer labels](../docs/control.md#transfer-labels).
Separate up to eight labels with commas. Press **Ctrl/Cmd+Enter** to save,
or **Escape** to discard the draft. Save an empty list to clear the labels.
The editor stays with the original transfer even if it leaves the current
filter. If another edit wins, review the draft before **Reload labels**
discards it. Close the editor to switch transfers.

Search for part of a name or label, type `label:North Sea` for an exact
case-sensitive label, or `label:` for unlabelled transfers. With an older
daemon the search covers names only.

For a paused full seed, choose **Location…** in the inspector as an
operator. Enter an existing parent folder on the daemon host.
**Relink** verifies a file or folder already there. **Move file** checks
the original single file first. Review the full destination, then choose
**Confirm move** to rename it on the same filesystem. The old path
disappears. Both actions keep the seed paused.

**Close** dismisses the inspector. Use **Cancel check** to stop pending
verification. If a move is on hold, check both paths before choosing
**Check again**. [Recovery](../docs/control.md#recover-an-interrupted-move)
never renames or deletes data. A stale draft stays read-only until you
close it or choose **Reload location**. Losing access clears private paths.

**Activity** reads [the last minute](../docs/control.md#inspect-transfer-history)
from the daemon, including time before you selected the transfer. Drag
across the lanes or focus the chart and use **←/→** to inspect a second.
**Home** moves to the oldest second and **End** returns to the latest.
The connected and interested counts share a scale. Requests count upload
requests accepted in the selected interval. The detail line shows its
duration, open slots among interested peers, queued bytes and any reads
in progress. A short mark means zero. A blank second has no observation.
Older daemons show a local chart for the current selection without a
request count.

**Add torrent**
takes an absolute torrent path or a magnet link. Use an absolute data
directory. Both paths must be under the daemon's allowed root.
Press **Ctrl/Cmd+Enter** to submit. **Escape** cancels the form before dispatch.

Choose **Speed limits** below the session rates to see both limits.
Operators can enter whole numbers from 0 to 4,194,304 KiB/s and press
**Ctrl/Cmd+Enter** to save both together. Set either value to **0** for
unlimited speed. If the limits change while you edit, **Reload limits**
discards your draft and shows the latest settings. Older daemons hide
this control.

All transfers share the limits. A **cap** beside a transfer or peer rate
means the daemon is delaying work in that direction. It spaces out the
start of whole upload blocks and new download requests, including web
seed ranges. Existing requests can finish, so short bursts are normal.
Control traffic is exempt. In **Peers**, **Slot queued** means an interested
reader is waiting for a turn under the upload limit. The download line
distinguishes a wait for buffer space from a wait for the other peer to
unchoke a partial piece.

To download part of a torrent, choose **Start paused** and open **Files**.
Choose **Skip** beside files to omit. Keep at least one nonempty payload
file. Choose **Low**, **Normal** or **High** to include a file again or
change its priority. The first **Resume** or **Recheck** locks the selection,
even if you pause again. You can still change priorities for included
files during the download. If another client edits the list before you
start, review the updated choices and try again. Older daemons may offer
priorities only.

Progress counts whole pieces needed for the selection. A piece can span
several files, so the required bytes may exceed the selected bytes.
**Sharing subset** appears under **Complete** when the selected files
are ready and the daemon can upload the verified pieces. Keep the
[private boundary files](../docs/control.md#progress-and-sharing-a-subset)
beside the download so the daemon can verify it again.

For a public magnet link, enter the peer that serves its metadata in
**Local peer**. The daemon fetches metadata over TCP for up to 12 seconds
and uses its configured transport for the payload. The client sends only
BTIH and BTMH identities from the link. Trackers and web seeds are off.
If you enable peer exchange or enter a DHT node, the daemon waits until
it verifies the metadata before using either. Closing the window cancels
a pending lookup. A transfer already saved by the daemon stays in the
session, so check the list before retrying an unconfirmed import.

All discovery options start off. For public torrents, you can enter one
local peer and one DHT bootstrap address. Each accepts `127.0.0.1:PORT` or
`[::1]:PORT` (1–65535). The DHT node and any µTP peer must match the address family of the
daemon’s listener. In download mode,
**HTTP and HTTPS web seeds** permits loopback mirrors listed in the
metadata. The daemon checks [HTTPS certificates](../docs/compatibility.md#web-seeds)
using its own trust store. Changing the file or link resets discovery
options. Switching to seed mode clears the web seed option.

For private torrents, use a torrent file, enable trackers only and leave both addresses blank.
The daemon checks the metadata when it receives the import. **Discovery**
shows tracker, peer exchange, DHT and web seed status for public transfers.
**Remove** keeps the payload. Cancel withdraws a queued request until the client dispatches it.

**Peers** shows transport and BitTorrent version for each connection.
Interest, upload slots and pending requests describe what this peer wants
from us. For µTP, RTT is the round-trip time, cwnd is the congestion
window in bytes and retries count retransmitted datagrams. A dash means
the daemon has no measurement or omitted the field.

## Reproduce the offline Linux check

Build the release daemon and CLI first (`scripts/offline` from the repository root).
For x86-64 NixOS with the `dogrun` launcher, set three paths to existing,
trusted inputs before invoking `desktop/tests/offline`:

```sh
export TYPEBT_OFFLINE_TOOLCHAIN=/path/to/blood-0.0.28/libexec/blood
export TYPEBT_OFFLINE_CACHE=/path/to/blood-package-cache
export TYPEBT_OFFLINE_HEADERS=/path/to/desktop-sdk/include
desktop/tests/offline --review
```

The toolchain directory contains `blood`, `std-store` and `share`. The helper
defaults to `.tools` in the repository root. Supply a package cache matching
`desktop/package.lock` with its hidden provenance receipts intact. The SDK
include directory contains XCB, WebGPU, xkbcommon, Wayland, Fontconfig,
FreeType and HarfBuzz headers. Stage these inputs in a disposable checkout
that contains no credentials.

The UI package is locked at `c3b7430d145ebedb7248e0b92a86780d14c8c211`
with BLAKE3 `7cda25d0f2e611193ac7998adc1b53ac2fc0fe71621ee56f2705c575b18e3605`.
The helper stages copies of the inputs in an ignored temporary directory,
removes them on exit, and runs all builds and tests inside offline Dogrun.
It uses Clang 21, wgpu-native 29, Mesa's software Vulkan driver, FreeType,
HarfBuzz, Fontconfig and DejaVu Sans. No desktop session or hardware GPU is
required for the check. Dogrun needs its private loopback interface enabled.

`desktop/build` checks and lints the nested workspace, runs native Blood
tests and builds `desktop/.tools/typebt-desktop` in release mode. On Nix the
helper supplies `TYPEBT_UI_HEADERS`, `TYPEBT_LIBC_HEADERS` and a colon-separated
`TYPEBT_UI_LIBS` to assemble a temporary Clang prefix for Blood's C header
checks. A compiler-only build on another host can use `desktop/build` with
a populated matching package cache, Clang and the Blood desktop UI system
dependencies. On macOS this requires the Apple SDK. Only Linux headless
execution has been verified.

## What the live test checks

`desktop/tests/live.py` uses Python's standard library. The helper runs it with
`--native-actions`, which compiles `tests/commands.blood` alongside a
temporary copy of the desktop sources. That test drives the desktop reducer
and transport through speed limit and label changes, relinking and
single-file moves when supported.
It checks incremental updates, viewer reads, rejection of viewer and
stale writes, and credential changes between reading and submitting labels.
The harness restores unlimited rates before the upload review. It also tests
add, pause, resume, recheck, remove and rejection of a symlinked state
directory. A second disposable daemon
seeds two generated downloads. One uses a direct peer and one discovers
the seed through a local HTTP tracker. A third download uses only HTTP byte
ranges from a generated loopback mirror. A fourth discovers its peer through
a local UDP DHT node. The harness pauses the lookup, sends a late reply and
checks for 2.2 seconds that no UDP announce or TCP connection follows.
After resume it checks the announce, counters and published bytes. A fifth
download uses a magnet link and a live CLI seed. The test compares all five
payloads byte for byte. Keep the matching CLI alongside the daemon, e.g.
`build/typebt-magnet` alongside `build/typebtd-magnet`.

The Python harness starts a fresh daemon, generates torrents and payloads,
checks viewer write denial and removal safety, and connects a local peer
that requests and verifies blocks. Ten real session rows include uploads,
waiting downloads, a paused transfer and a deliberately damaged seed. The
first row has 129 files. The test checks the daemon's counters for one full
snapshot and at least two incremental refreshes in each activity view.
It also runs a local viewer fixture with sparse samples, a delayed response,
an out-of-order history, a clock step and a credential change. The compact
fixture takes longer than the poll interval to serve every snapshot. Both
views must recover and display the latest history.
The harness checks deferred files, both pages and
the switch to session-wide deferral at 65 transfers. It stops the daemon
and removes the fixture directory on exit.

With `--review`, these 2640×1680 PNGs remain under `desktop/.tools/review/`:

- `activity.png`: operator controls and a live upload.
- `location.png`: a proposed relink on the daemon host.
- `compact-location.png` and `held-location.png` (1920×1280): move confirmation and interrupted move recovery.
- `labels.png`: a viewer filtering a scripted library by exact label.
- `compact-labels.png` and `label-conflict.png` (1920×1280): an operator draft and a concurrent edit.
- `history.png` (2640×1680) and `compact-activity.png` (1920×1280): scripted viewer history.
- `dark.png`: dark theme sorted by upload speed.
- `files.png`: read-only file inspector after fetching offset 0.
- `priorities.png`: a paused download with one skipped file and twelve visible controls at 1920×1280.
- `sharing.png`: the same selection after publication, viewed with read-only access.
- `viewer.png`: read-only activity after the peer disconnects.

For a daemon with µTP support, add `--utp-peers` to the offline command.
For example, `desktop/tests/offline --review --utp-peers --daemon /workspace/build/typebtd-magnet`
uses the specified binary inside Dogrun. A TCP reader and a second µTP
seed connect to the same transfer. The harness saves `peers.png` at
1320×840 and `compact-peers.png` at 960×640, both at 2× scale.
With speed limits available, `waiting-peers.png` and
`waiting-compact-peers.png` show two Fast peers competing for one upload
slot. One choked us mid-piece; the other needs its download buffer.

The compact renders (960×640 at 2×) include the speed limit editor (`limits.png`, with simulated limits on older daemons), the download form (`add.png`),
a simulated metadata lookup (`magnet.png`) and a fixed long private-torrent warning (`add-error.png`). The native action
test also checks a real private import rejection. With native actions enabled,
`dht.png` and `trackers.png` show Discovery for the DHT and web seed downloads.
The test waits for live observations or the requested file page. Rates,
timings and progress at pause can vary. Omit `--review` to discard new
captures. Keep the binary and PNGs out of Git.

To repeat only the live rendering with an existing build inside an
equivalent Linux sandbox, configure the same Vulkan driver and font paths
as `tests/offline` and run `python3 -I -B desktop/tests/live.py --review`.
This skips recompiling the native command test. The default daemon is
`build/typebtd`. Pass `--daemon /absolute/path/to/typebtd` to check a
different trusted release build.
