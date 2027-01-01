# Local control API

`typebtd` owns the session. A client can disconnect without interrupting
transfers. The CLI and native desktop use HTTP over `STATE/control.sock`;
the web app uses the loopback HTTP address printed after `control` by
default. Optional HTTPS control is described below. The peer listener
printed after `listening` speaks BitTorrent.

## Access

Start the daemon with a private state directory and an existing data root
as shown in the [quick start](getting-started.md#control-a-library). The HTTP
listener defaults to `127.0.0.1:0`, where the OS picks a port. Use
`--http 127.0.0.1:49161` to keep the port stable between runs. Read the
actual `host:port` from `STATE/endpoint` while the daemon is running.
The optional HTTPS listener instead stores a complete `https://` URL there;
see [Optional HTTPS control](#optional-https-control).

- The bundled clients verify the daemon's Unix peer account before sending
  credentials on the local socket. Use `Host: typebt` on that socket.
- Over default HTTP TCP, use the exact numeric host and port in `Host`. An
  `Origin` header, if present, must equal `http://` followed by that
  authority. Keep plaintext control inside the isolated lab. HTTPS uses
  the corresponding `https://` origin and the default-port rule below.
- Every API or metrics request needs `Authorization: Bearer <token>`.
  On default HTTP, the operator token is in `STATE/token` and the viewer
  token is in `STATE/viewer-token`. Both are generated on first use and
  survive restart. HTTPS refuses these permanent files and accepts only
  temporary sessions. The viewer can see file names and peer addresses.
  Only the operator can change the session.
- `GET /` returns the bundled app without a token when `--web` is supplied,
  including on the optional HTTPS listener. API and metrics routes still
  require authentication. The app stores the selected credential in session
  storage for this origin.
  Choose **Forget token** when finished. Keep tokens out of URLs,
  command arguments, logs and screenshots.

Use `typebt status --state DIR --viewer --json` for a complete snapshot.
`typebt metrics --state DIR --viewer` reads the metrics endpoint. Both
commands load credentials from files.

### Temporary client access

Use a separate session for each client that may need to lose access
independently. Run these commands on the daemon host:

```sh
typebt access issue viewer --ttl 900 --state lab/state
typebt access list --state lab/state
typebt access revoke ID --state lab/state
```

Replace `ID` with the 16-digit hexadecimal ID from the first or second
command. The ID is public. The bearer is in `STATE/access-ID.token`
(0600). Keep the file private. The commands never print the bearer.
Use `operator` to permit transfer changes. Both roles can read file names
and peer addresses. Neither temporary role can manage credentials.

Choose a lifetime of 1–86,400 whole seconds. The daemon accepts up to
32 temporary sessions. A session expires when either the elapsed time
or the wall clock reaches its deadline. Requests do not extend it.
Revocation and expiry cancel that session's pending requests and queued
replies, including unresolved magnet imports. Other sessions keep working.
A command already accepted can finish. Bytes already sent can still arrive.

The daemon keeps the active list in memory. All temporary credentials
expire on restart. The daemon tries to remove its token files at expiry,
revocation and clean shutdown. Removing a file yourself does not revoke
access. A crash or cleanup failure can leave an inactive file behind;
the daemon never reads it back to restore access.

All three endpoints require the permanent operator credential and the
owner-checked Unix socket. `--json` emits the same success fields:

| Request | Reply |
| --- | --- |
| `POST /v1/access/issue` with `{"role":"viewer","ttl_seconds":900}` | `{"ok":true,"id":"0123456789abcdef","role":"viewer","ttl_seconds":900}` |
| `GET /v1/access/sessions` | `{"sessions":[{"id":"0123456789abcdef","role":"viewer","remaining_seconds":863}]}` |
| `POST /v1/access/revoke` with `{"id":"0123456789abcdef"}` | `{"ok":true}` |

Issuing a session at capacity returns 409. Revoking an absent or expired
ID returns 404. After a lost reply, check the list before issuing another
session. Use the same credential for all pages and snapshot cursors.

### Rotate a credential

```sh
typebt access rotate viewer --state lab/state
typebt access rotate operator --state lab/state
```

Run the command for the affected role on the daemon host. It creates a new
random credential, replaces that role's private token file and syncs the
directory before confirming success. Neither command prints a credential.
`--json` returns `{"ok":true}`. The CLI and local desktop read the current
file on each request. Reconnect any browsers or other clients using the old
token and refresh their snapshots.

Rotation revokes every temporary session for that role. It also closes
that role's queued replies, invalidates its snapshot cursors
and cancels incomplete requests, including pending operator magnet lookups.
Bytes already sent can still arrive. Accepted changes and ongoing transfers
continue. The other role keeps its access.

Only the owner-checked Unix socket accepts `POST /v1/access/rotate` with
the current operator token and `{"role":"viewer"}` or `{"role":"operator"}`.
TCP callers cannot rotate credentials. Keep the state directory private
and let the daemon manage both files. After a lost reply, check the daemon
and reload the file before retrying. If the replacement became visible but
the directory sync failed, the daemon stops; restart it to load the visible
credentials and rotate the affected role again to confirm durability.

## Optional HTTPS control

Use `--https IP:PORT --tls-cert CHAIN.pem --tls-key KEY.pem` together, each
exactly once, instead of `--http`. The address must be canonical numeric
`127.0.0.1:PORT` or `[::1]:PORT`; port zero asks the OS for a free port.
Names, other loopback addresses, wildcards and external listeners are
rejected. The first output line is `control https://AUTHORITY` with the
actual port, the second remains the BitTorrent `listening` line, and
`STATE/endpoint` contains the complete `https://AUTHORITY` URL. The legacy
HTTP output and `host:port` endpoint encoding are unchanged.

### Generate a disposable identity and start

Run these commands from the checkout in a disposable lab. They create a new
CA and a leaf valid for one day; they do not contact a network service.

```sh
umask 077
mkdir -p "$PWD/lab/state" "$PWD/lab/data"
chmod 700 "$PWD/lab/state"
openssl req -new -x509 -days 1 -newkey ec \
  -pkeyopt ec_paramgen_curve:prime256v1 -noenc \
  -keyout "$PWD/lab/ca.key" -out "$PWD/lab/ca.pem" \
  -subj "/CN=TypeBT loopback CA" \
  -addext "basicConstraints=critical,CA:TRUE" \
  -addext "keyUsage=critical,keyCertSign,cRLSign"
openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -noenc \
  -keyout "$PWD/lab/loopback.key" -out "$PWD/lab/loopback.csr" \
  -subj "/CN=127.0.0.1"
printf '%s\n' 'basicConstraints=critical,CA:FALSE' \
  'keyUsage=critical,digitalSignature' 'extendedKeyUsage=serverAuth' \
  'subjectAltName=IP:127.0.0.1,IP:::1' > "$PWD/lab/loopback.ext"
openssl x509 -req -days 1 -in "$PWD/lab/loopback.csr" \
  -CA "$PWD/lab/ca.pem" -CAkey "$PWD/lab/ca.key" -CAcreateserial \
  -out "$PWD/lab/loopback.pem" -extfile "$PWD/lab/loopback.ext"
chmod 600 "$PWD/lab/ca.key" "$PWD/lab/loopback.key"

build/typebtd --state "$PWD/lab/state" --allow-root "$PWD/lab/data" \
  --https 127.0.0.1:0 --tls-cert "$PWD/lab/loopback.pem" \
  --tls-key "$PWD/lab/loopback.key" \
  --web "$PWD/build/index.html" --metrics
```

The certificate file contains the leaf first, followed by any required
intermediates. At most eight certificates and 48 KiB of chain data are
accepted. The unencrypted PKCS#8, RSA or EC key is at most 32 KiB. Encrypted
keys are refused rather than prompting. Startup checks TLS 1.2 or newer, the
leaf's current validity interval, an exact IP subject alternative name for
the listener, and the chain/key match before serving work. There is no DNS
lookup, password callback or plaintext fallback.

Every identity and HTTPS web path must be canonical and absolute. Every
ancestor and the final file are opened descriptor-relative with no-follow;
the file is bounded, checked as regular and read from that same checked
descriptor. Symlinks are rejected. The key must be owned by the current
account, have one link and mode 0400 or 0600. It cannot be below
`--allow-root`, except below the separately verified owner-only 0700 state
directory. Direct state children named for the manifest, permanent or
temporary credentials, endpoint, socket, saved metadata or checkpoints are
reserved so routine state writes cannot replace an identity.

For HTTPS, keep the trusted `--web` bundle outside both `STATE` and
`--allow-root`, separate from the private key. This keeps downloaded HTML
and private state files off the control origin. The daemon erases the key
input buffer after use, including on errors. It logs no credentials or keys.
Identity files are read at startup, not reloaded on each connection; replace
them only while the daemon is stopped and restart to validate the new pair.

### Issue a token and make a request

While the daemon is running, use the owner-checked Unix socket to issue a
short-lived credential. This example uses a viewer; substitute `operator`
for transfer changes. The command prints only the public session ID.

```sh
build/typebt access issue viewer --ttl 900 --state "$PWD/lab/state"
```

Replace the example ID below with that issued ID. The Python process reads
the bearer from its 0600 file; the bearer is not an argument and is not
printed. The CA file is the generated `ca.pem`, not the private CA key.

```sh
ACCESS_ID=0123456789abcdef
python3 -I -B - "$PWD/lab/state" "$ACCESS_ID" "$PWD/lab/ca.pem" <<'PY'
import http.client
import ssl
import sys
from pathlib import Path
from urllib.parse import urlsplit

state, session_id, ca = sys.argv[1:]
url = (Path(state) / "endpoint").read_text().strip()
parts = urlsplit(url)
assert parts.scheme == "https" and parts.hostname in {"127.0.0.1", "::1"}
assert parts.username is None and parts.password is None and parts.port
token = (Path(state) / f"access-{session_id}.token").read_text().strip()
context = ssl.create_default_context(cafile=ca)
context.minimum_version = ssl.TLSVersion.TLSv1_2
connection = http.client.HTTPSConnection(parts.hostname, parts.port,
                                         context=context, timeout=4)
connection.request("GET", "/v1/snapshot", headers={
    "Authorization": f"Bearer {token}", "Origin": url,
})
with connection.getresponse() as response:
    response.read()
    assert response.status == 200
    print(response.status)
connection.close()
PY
```

Permanent `STATE/token` and `STATE/viewer-token` credentials are refused on
HTTPS, even though they continue to work on legacy HTTP and the Unix socket.
Temporary viewers are read-only and temporary operators can use the ordinary
transfer API. Issuing, listing, revoking and rotating credentials always
requires the permanent operator on the owner-checked Unix socket; HTTPS
cannot manage credentials. Expiry, revocation and role rotation cancel that
session's pending TLS requests and replies.

Host and Origin must match the numeric listener authority and `https`
scheme. When the actual port is 443, the standard omitted-port forms are also
accepted: `Host: 127.0.0.1` or `Host: [::1]`, and `Origin: https://127.0.0.1`
or `Origin: https://[::1]`. Other ports require the explicit port. Names,
userinfo, a different scheme and a trailing slash on Origin are rejected.
There are no redirects, CORS grants or proxy targets.

Each connection carries one request. A complete reply ends with a TLS
`close_notify`. Cancellation can close the socket immediately, even after
the response headers. Reject an incomplete reply and check the current
state before repeating a change. Handshakes, headers, bodies and queued replies
are bounded, and socket operation is nonblocking so stalled handshakes and
slow readers do not stop other clients or the owner socket. Plain HTTP to the
TLS port is not answered. `GET /` remains a public loopback app route when
`--web` is set; API and metrics routes require a temporary bearer.

### Persistence and scope

After saved entries and all listeners validate, the first HTTPS startup
upgrades the manifest before the first poll turn or swarm handshake. Version
11 is unpinned; version 12 requires `interface: "lo"`. Both require
`https: true` and an explicit limits object, including when both rates are
zero. Limit, label, selection, move-journal and recovery writes preserve
those requirements. Once version 11 or 12 is saved, starting without HTTPS,
or with `--http`, fails; there is no downgrade. Versions 1–10 keep their old
encodings and reject any `https` field. See
[Required interface](#required-interface) for the complete version table.

Wait for the daemon's startup lines before connecting. It publishes the
endpoint before saving the upgraded manifest. If startup fails, it closes
the listeners, removes its new endpoint and tries to sync the directory.
A failed sync can leave a visible HTTPS requirement. Restart with HTTPS
and check the saved state. After a crash, an endpoint file alone cannot
tell you whether the daemon is running.

This option does not make a remote deployment safe. It binds only numeric
loopback, and the bundled graphical clients have not been migrated to HTTPS
in this change; they retain their existing HTTP/Unix behavior. The CLI still
uses the owner-checked Unix socket. Tests use generated identities and
loopback fixtures only, with no remote or public-internet availability claim.

## Requests

Use one HTTP/1.1 request per connection. Send request bodies as UTF-8
JSON with `Content-Type: application/json` and `Content-Length` in bytes.
Imports and changes to priorities, labels, locations or speed limits require a body.
Pause, resume, recheck and remove accept an optional version.
The server closes each connection. Chunked requests,
upgrades and compressed bodies are unsupported.

| Request | Successful response |
| --- | --- |
| `GET /v1/snapshot` | Current session, observation time and access mode |
| `GET /v1/snapshot?since=CURSOR` | Updated transfer rows, or a full snapshot if the cursor is no longer usable |
| `GET /v1/limits` | Both session speed limits and their current version |
| `POST /v1/limits` | `{"ok":true}` after accepting both limits together |
| `GET /v1/transfers/ID/files?offset=N` | Up to 128 files starting at zero-based index N |
| `GET /v1/transfers/ID/history` | Up to 60 observations of demand, payload and queues, oldest first |
| `GET /v1/transfers/ID/labels` | The transfer ID, ordered labels and current transfer version |
| `GET /v1/transfers/ID/location` | Operator only: current or original parent, proposed parent and check result |
| `GET /metrics` | Prometheus text when `--metrics` is enabled |
| `POST /v1/transfers` | `{"ok":true}` after saving and admitting the transfer |
| `POST /v1/transfers/paused` | Imports a download in the paused state |
| `POST /v1/transfers/ID/priority` | Saves a file's inclusion or request priority |
| `POST /v1/transfers/ID/labels` | Replaces the transfer's labels at the supplied version |
| `POST /v1/transfers/ID/location` | Accepts a move, relink, cancellation or recovery request and returns its ticket |
| `POST /v1/transfers/ID/pause` | Stops transfer activity and records the paused state |
| `POST /v1/transfers/ID/resume` | Resumes through a check of local data |
| `POST /v1/transfers/ID/recheck` | Discards current piece trust and schedules verification |
| `POST /v1/transfers/ID/remove` | Removes the job and its private metadata copy; keeps the original torrent, stage and payload |

Use the row's `id` verbatim. It is the lowercase 40-digit v1 hash for
v1 and hybrid transfers, or the full 64-digit v2 hash for pure v2.
A hybrid's alternate swarm key does not identify a second control row.

### Import a torrent

```json
{
  "metadata": "/lab/data/sample.torrent",
  "root": "/lab/data/received",
  "mode": "download",
  "connect": "127.0.0.1:49160",
  "announce": false,
  "pex": false,
  "web_seed": false,
  "dht": ""
}
```

The first three fields are required. For a file import, paths refer to the **daemon's**
filesystem, must be absolute and normalized under `--allow-root`, and must
avoid symlinks. `root` must exist. Use `seed` to check existing content or
`download` to stage a new payload under a free final name. Verification
runs after acceptance unless you start paused. After publication the
daemon reports `seeding` for the full torrent or `sharing` for a subset.

When the snapshot advertises `paused_import: true`, send the same download
body to **`POST /v1/transfers/paused`** to choose files before fetching
payload. The daemon saves the paused state with the import. Resume or
recheck can create the stage. Discovery and payload exchange wait for
resume. A magnet still requires contacting its explicit peer to fetch
and verify metadata. Use the separate
route so an older daemon can reject the request safely. Never fall back
to an active import without the operator's agreement.

All discovery settings are opt-in. The defaults are empty strings for
endpoints and `false` for switches:

- `connect` names a numeric loopback peer. It works for outgoing seeding
  too. With `--utp`, the peer must use the address family of `--listen`.
- `announce` enables the torrent's HTTP, HTTPS and UDP trackers. Use a
  canonical numeric loopback address and explicit port. The daemon checks
  [HTTPS tracker certificates](compatibility.md#https-trackers) itself.
  Configure its trust store on the daemon host.
- `pex` negotiates public peer exchange with connected peers. It needs a
  first peer from another source.
- `web_seed` enables eligible HTTP and HTTPS `url-list` mirrors for a public
  download. It requires at least one usable URL. The daemon checks
  [mirror certificates and ranges](compatibility.md#web-seeds).
- `dht` names a single bootstrap node, for example `127.0.0.1:6881` or
  `[::1]:6881`. It must be in the peer listener's address family and
  distinct from that listener. Lookups and announcements use UDP on the
  advertised peer port. `--utp` separately selects outbound peer transport.

Private torrents require `announce: true` and prohibit all four other
options. The [compatibility notes](compatibility.md) describe protocol
and address restrictions.

### Import a magnet

Use the same `POST /v1/transfers` with a magnet URI in `metadata`:

```json
{
  "metadata": "magnet:?xt=urn:btih:1389a6d2d963c274884afe7a0544f71a68da8ed9",
  "root": "/lab/data/downloads",
  "mode": "download",
  "connect": "127.0.0.1:49160"
}
```

The URI above names the [generated sample](getting-started.md#try-a-transfer).
For the CLI, supply the URI on standard input with `typebt add - ROOT
--state DIR --connect IP:PORT --download`. Omit `--download` to verify an
existing seed. The web and native import forms also accept a pasted link.

- Supply exactly one canonical numeric loopback `connect` endpoint distinct
  from the daemon's listener. It must support TCP for metadata even when
  `--utp` selects µTP for subsequent data connections to the same port.
  The peer sees the swarm key before it can prove what the torrent contains.
  Use only a trusted peer for a known public torrent.
- A BTIH can be 40 hex or 32 base32 digits. A BTMH uses `1220` followed by
  the 64 hex digits of a SHA-256 digest. If both are present the initial
  handshake uses the first 20 bytes of the v2 hash. TypeBT verifies both
  full identities. For a BTIH-only hybrid it can reconnect to the same peer
  to fetch and verify v2 piece layers.
- Private metadata is refused. A raw URI with malformed, empty, oversized
  or excessive tracker hints can fail validation. Accepted hints and display
  names are discarded. TypeBT never contacts or saves those trackers.
  Leave `announce` and `web_seed` off. Explicit `pex` and `dht` settings
  apply only after authentication and admission. The daemon saves the
  verified metainfo and configured peer, and discards the original URI.
- Keep the connection open until the response. The POST waits for durable
  admission. No pending row appears in the snapshot. Closing the connection,
  including a write-side half-close, can cancel a pending lookup. A disconnect
  can race with admission: check a fresh snapshot before retrying.

Up to two lookups run concurrently. Each uses up to four outstanding
metadata requests, a two-second I/O deadline and a twelve-second overall
deadline across connections. Invalid, private, mismatched or refused
metadata returns 400. A timeout or two occupied lookup slots returns 503.
The 32 KiB request limit covers the entire encoded JSON body.

### File priorities

A download with at least two nonempty payload files can have a custom
order. While editing is available, the transfer and its file pages have a
`priority_version` of 16 lowercase hex digits. Each eligible file includes
`priority`: `high`, `normal` (the default), `low` or `skip`. Empty files
and padding keep their positions and have no setting. Viewers can inspect
the choices. Only operators can change them.

**Choose files before starting.** Only a new, explicitly paused download
can advertise `can_select_files: true`. While present, set `skip` to omit
a nonempty payload file, or another priority to include it again. Keep at
least one nonempty file; skipping the last returns 400. TypeBT preserves
empty files and never creates padding files. The first resume or recheck
durably locks inclusion, even if a recheck leaves the transfer paused.
Pausing later does not reopen selection. Attempts to change a locked
selection return 409. Included files remain reorderable while downloading.

For `POST /v1/transfers/ID/priority`, use the version from the file list
and its **zero-based** index across the whole torrent. For example, the
second file on the page at offset 128 has index 129:

```json
{"index":129,"priority":"skip","version":"e37bc647fe09a243"}
```

The daemon saves the policy before acknowledging a change. A change to
file choices or labels, first lock, restart or reimport gives the download
a fresh version. Repeating
the current choice with the current version succeeds without a write.
A stale edit returns 409. Refresh the snapshot and page before deciding
whether to try again. A 409 can also mean editing is unavailable or the
session has no memory budget for a custom order. Discard pages whose
version, selection or edit capability differs from the current row.
When the version is absent, show the files without edit controls.

Every row also carries `action_version`. It equals `priority_version` when
that field is present and remains available for seeds and locked subsets.
For pause, resume, recheck or remove, send the value you reviewed, for
example `{"version":"e37bc647fe09a243"}`. This checks the admission,
file choices and labels. For full seeds, an effective pause, resume,
recheck or location transition also changes the version. An ordinary
download keeps its file-plan version across pause and resume unless the
operation locks selection. Rates can change independently.
A stale version returns 409 before the daemon locks selection or starts
work. The web and desktop
clients send this condition when supported. An empty body applies to the
current transfer unconditionally.

`typebt files ID --state DIR [--offset N] [--viewer] [--json]` reads a
single page. `typebt priority ID INDEX high --state DIR` reads the current
version first. Supply `--version HEX` to `priority`, `pause`, `resume`,
`recheck` or `remove` to require the exact version you reviewed. The CLI
never retries a failed edit.

```sh
typebt files "$id" --state "$state"
typebt priority "$id" 129 skip --state "$state" --version "$version"
# Read the new version after a successful change.
typebt files "$id" --state "$state"
typebt resume "$id" --state "$state" --version "$new_version"
```

Each peer or web seed picks the highest priority among pieces it can
serve that are still missing and unreserved. A piece shared by several
files uses the highest priority among included files. Fast suggestions
break ties. An unavailable high-priority file cannot stall the others.
An edit preserves active pieces, HTTP ranges, writes and verified data.

### Progress and sharing a subset

The row and file pages include `selection` when at least one file is
skipped. A skipped file carries `skipped: true` even after publication.
Indices and offsets always refer to the original torrent.

| `selection` field | Meaning |
| --- | --- |
| `id` | 64 lowercase hex digits identifying the torrent layout and skipped files. Reordering included files preserves this value. |
| `selected_bytes` | Sum of the included payload file lengths. |
| `required_bytes`, `required_pieces` | Size and count of the whole pieces touching those files, counting each piece once. |
| `skipped_files` | Number of omitted payload files. |

Use `verified_bytes / selection.required_bytes` for progress, or
`verified_bytes / size` without a selection. `size` and `pieces` always
describe the whole torrent. Both graphical clients show the selected
payload size in the Size column. A shared boundary can require bytes from a
skipped file, even every byte of a small file. TypeBT downloads, verifies
and can **upload** those bytes. It stores them in private `.typebt-edge-N`
files inside `.typebt-<layout digest>` beside the published payload.
Keep that directory and its ownership marker intact, even if the subset
needs no boundary bytes. Reusing an unfinished stage requires the same
selection. To start over with another selection use a fresh destination.

At `sharing`, the daemon has published the selected files and can serve
the verified pieces. Peers see their actual bitfield. Tracker `left`
counts all missing torrent bytes. Reaching 100% of a selection only
qualifies for `completed` if every torrent piece was verified. Removal
preserves the published files and private directory.

### Transfer labels

Viewers and operators can read `GET /v1/transfers/ID/labels`:

```json
{"id":"1389a6d2d963c274884afe7a0544f71a68da8ed9","labels":["Research","North Sea"],"version":"e37bc647fe09a243"}
```

`version` is the row's `action_version`. To replace the entire list, send
the version you reviewed and the desired labels as an operator to
`POST /v1/transfers/ID/labels`:

```json
{"version":"e37bc647fe09a243","labels":["Research","Été"]}
```

Use `[]` to clear the list. Both fields are required. Duplicate or
unknown fields fail the request. The daemon accepts up to eight distinct,
case-sensitive strings of 1–48 UTF-8 bytes each. It preserves order,
spelling, case and interior spaces. Commas and surrounding Unicode
whitespace are invalid. The following code points are forbidden anywhere:
U+0000–001F, U+007F–009F, U+061C, U+200E–200F, U+2028–202E,
U+2066–2069 and U+FEFF.

The daemon checks the version before comparing lists. A stale request
returns 409 even when the requested labels already match. With the
current version an unchanged list succeeds without writing or upgrading
the manifest. An effective change, including a reorder, saves the
manifest and rotates `action_version` and any `priority_version` before
returning HTTP 200 with `{"ok":true}`. Refresh the row and any open file
page before further edits. Labels survive verification, publication and
restart. Removing the transfer drops its labels. They never enter peer
messages, tracker requests or Prometheus metrics.

`typebt labels ID --state DIR [--viewer] [--json]` reads a list.
Use `--set "Research, North Sea"` or `--clear` to write. The CLI reads
the current version first unless you pass `--version HEX`. For a first
label beginning with two hyphens, use `--set="--archive, Work"`.
The CLI and both editors accept ordinary spaces around interior commas
and up to 398 UTF-8 bytes in the comma-separated input. Leave the editor
empty to clear all labels.

Graphical search includes label substrings. The lowercase prefix
`label:` selects an exact case-sensitive label (`label:North Sea`).
With no name, it selects transfers with an empty list. Older daemons
omit the capability and labels; clients hide the editor and search
transfer names literally, including the prefix.

### Change a seed's location

Pause the full seed first. A transfer with unpublished data, a selected
subset or an unresolved listener conflict cannot start a location change.
Use the operator credential. Both methods on `/v1/transfers/ID/location`
return 403 to viewers.

| Action | Data to supply | Effect on files |
| --- | --- | --- |
| `relink` | An existing copy of the complete file or folder under the new parent | Reads and verifies the copy. The old data can already be missing. |
| `move` | A single file at its original path and a free destination on the same filesystem | Verifies the source and renames it exclusively. No overwrite, copy or delete fallback. |

Use existing absolute parent directories under `--allow-root` on the
daemon host. Append the **unchanged** torrent name to each parent to
see the affected paths. The complete paths must fit in 4,095 UTF-8 bytes.
Avoid symlinks, `.` or `..` segments, repeated or trailing slashes, control
characters, `.typebt-` directories and the daemon's private state.
The destination cannot overlap another transfer's payload or the original.
A move also requires exclusive use of the original path. Both immediate
parents and the single-linked regular file must belong to the daemon
account and disallow writes by group and others.

Use stable, trusted directories. Keep other writers, mount aliases and
access grants that allow outside changes out of the lab. The daemon
checks the source file and parent identities again before the rename.
The OS cannot make that rename conditional on the source inode.

```sh
typebt location ID --state DIR [--json]
typebt relink ID PARENT --state DIR [--version HEX] [--json]
typebt move ID PARENT --state DIR [--version HEX] [--json]
typebt location ID --state DIR --cancel [--version HEX] [--json]
typebt location ID --state DIR --recover [--version HEX] [--json]
```

The CLI reads the latest version before submitting. Pass `--version` to
require the exact one you reviewed. It waits for the result and never
repeats the write. Closing the CLI or inspector does not cancel a check.
Use **Cancel check** or `--cancel` while verification is in progress.
Once the daemon starts the rename, cancellation is too late.

Full and incremental snapshots advertise `locations: true`. Participating
rows include `location` with `kind` (`file` or `folder`), `status` and
`checked_bytes`. This progress counts data verified for the change.
It grants no upload availability. Paths and tickets stay out of snapshots.
Older daemons omit the capability; clients hide the controls.

For private details use `GET /v1/transfers/ID/location`. For example:

```json
{
  "id": "1389a6d2d963c274884afe7a0544f71a68da8ed9",
  "version": "e37bc647fe09a243",
  "root": "/lab/data",
  "name": "typebt-v1-boundary",
  "location": {"kind":"folder","status":"ready","checked_bytes":0},
  "ticket": "",
  "target": "",
  "message": ""
}
```

Send exactly these three fields to `POST /v1/transfers/ID/location`:

```json
{"operation":"relink","root":"/lab/data/archive","version":"e37bc647fe09a243"}
```

`version` is the current `action_version`. Use `root: ""` for `cancel`
and `recover`. HTTP 200 with `{"ok":true,"ticket":"79abcdef76543210"}`
acknowledges acceptance. Check the same transfer again and match the
ticket and final path before reporting success. Cancellation and recovery
retain the original ticket. A lost reply or a new ticket calls for a
fresh inspection. Do not retry the write automatically.

| Status | Meaning |
| --- | --- |
| `ready` / `unavailable` | Ready for review / ineligible. `unavailable` appears only in private details. |
| `moving` / `relinking` | Checking the original / proposed data. `target` holds the proposed parent. |
| `moved` / `relinked` | The daemon saved the new `root`. Resume rechecks the data before sharing. |
| `cancelled` / `failed` | The original parent remains selected. Read `message` for the outcome. |
| `held` | The file may already have moved. `root` and `target` identify the original and destination parents. |

The daemon clears prior checkpoint trust before queueing work, even
with `--trust-stat`. It checks every required hash from scratch, including
both families for hybrids. One location check at a time shares the four
verification slots with normal work. During a check or hold, changes to
that transfer, including labels and removal, return 409. Overlapping
imports are also blocked. An unrelated transfer can continue serving data.
`409` with `code: "location_busy"` means another check is active or all
32 move records are occupied. A stale version, path conflict or
ineligible operation can also return 409. Inspect before resubmitting.

#### Recover an interrupted move

1. Read `typebt location ID --state DIR`. Check **both complete paths**
   on the daemon host, including their parent directories and permissions.
   Preserve both copies if there is any ambiguity.
2. Restore access to the original directories. With exactly the expected
   file at one of the two names, choose **Check again** or use `--recover`.
   Recovery only observes the layout. It never performs or reverses a rename.
3. Expect `cancelled` at the original or `moved` at the destination.
   If both names exist, both are missing, or identity checks fail, the
   move stays `held`. Other transfers keep their own reservations.
   Resolve any separate listener error before resuming.

An interrupted check alone leaves no instruction to move data. After a
successful check, a physical move saves a durable intent, syncs and
revalidates the file, renames it, then syncs the destination and original
parents in that order. A final manifest write records the new root and
removes the intent. If a manifest replacement is visible but its directory
sync fails, the daemon stops writing. Restart to reload the visible state.
Startup checks outstanding intents before serving peers. Recovery syncs
both parents, starting with the one that contains the file. It checks
both paths again before clearing the intent. Completed results are
temporary; the chosen parent and paused state survive restart.

### Session speed limits

`GET /v1/limits` returns the same object as `limits` in every full and
incremental snapshot. Both roles can read it. If an older daemon omits
this field, the graphical clients hide the editor.

```json
{
  "upload_kib_s": 4096,
  "download_kib_s": 16384,
  "version": "0123456789abcdef"
}
```

An operator can change either or both values and send the entire object
to `POST /v1/limits`. Use integers from 0 to 4,194,304 KiB/s. Zero means
unlimited. All three fields are required. Duplicate or unknown fields
return 400. The daemon saves a change before applying it.

Use the **limits** version you read, a string of 16 lowercase hex digits.
It changes on edit or restart, independently of transfer versions and
snapshot cursors. A matching write of unchanged values leaves it intact.
A stale write returns 409. Fetch the latest limits and review both values
before resubmitting. Never retry a conflict automatically.

The CLI reads the latest pair before an edit and keeps any direction
you omit. Add `--version HEX` to require the version you saw earlier:

```sh
typebt limits --state DIR --viewer --json
typebt limits --state DIR --upload-kib-s 1024 --version 0123456789abcdef
```

Replace the example version with the value from the first command. The
second command uses the operator credential. `--viewer` is read-only.

All transfers share two independent allowances. Each starts at 16 KiB
when enabled and accrues up to 50 ms of payload at the configured rate,
with a 16 KiB minimum and a 4 MiB maximum. When several connected peers
resume after all upload queues empty, the first reader can spend at most
16 KiB of accumulated credit. Waiting channels take turns in order.
A whole 16 KiB block can take 16 seconds to earn at 1 KiB/s.

- Uploads spend credit when a block enters the read scheduler. A cache
  miss, partial send or transport retransmission retains that admission.
  Cancellation before admission costs nothing. An admitted request keeps
  its charge even if canceled.
- Downloads spend credit on new peer requests, including retries and
  endgame duplicates, and HTTP ranges. A mirror that ignores `Range`
  can supply a whole file only if the batch reserves every byte of it.
  TypeBT then paces reads from that response using the same allowance.
- Existing requests can finish after a rate change. Transport buffers can
  absorb a burst or delay delivery. The limits govern application payload;
  headers, control traffic, discovery and retransmissions can consume
  additional network bandwidth. The rate samples use **bytes/s**.

Below 64 KiB/s, the session gives one upload slot per KiB/s to interested
readers. At 1 KiB/s, for example, three readers sharing each block round
could wait 48 seconds between replies. Giving one reader the slot lets
it receive a block every 16 seconds while the others stay choked. Under
contention, a busy slot rotates after 48 seconds. A reader with no work
yields after three seconds. If it missed that opportunity, its next idle
turn can last 18 seconds to accommodate a download limit at the other end.
With slot limits active, choked requests cannot use Allowed Fast grants.
TypeBT finishes any partially sent frame and explicitly rejects the
remaining queued requests for peers supporting BEP 6 or BEP 52.

On download, a Fast or v2 peer that chokes us still owes a reply to each
request it received. The 30-second progress timeout covers unanswered
requests. When none remain, TypeBT can keep a partial piece and hand its
buffer to another compatible peer or a web seed. The mirror requests
missing ranges. If it returns a whole file, a retry from offset zero
requires room for that entire file within the reservation. The retry
keeps blocks already received, even where the response overlaps them.
If a mixed piece fails verification, TypeBT retries from a single source
before assigning blame.

When another piece needs the same space, TypeBT can temporarily withdraw
interest so the source can offer its slot elsewhere. A peer waiting for a
comparable piece can ask again once it has waited 66 seconds and the
choked owner has gone that long without receiving data. To displace the
partial, the peer must have permission to send and the owner must still
be stuck. After losing a partial, that connection's own wait to displace
a competitor doubles, up to 3,072 seconds. A successful piece commit
resets it. This gives independent upload schedules time to rotate. It
cannot guarantee progress through arbitrarily long chokes. Smaller jobs
and higher-priority pieces can get space sooner.

Free space is usable immediately. When active pieces start finishing,
the oldest deferred peer can have up to five seconds to regain permission,
even if more space must still drain. For example, two 32 MiB pieces
could otherwise refill in turn and indefinitely delay a 64 MiB one.
If the peer misses that opportunity, smaller pieces can keep flowing.
A later unchoke lets the peer compete again.

### Required interface

On Linux, start `typebtd` with `--interface lo` to require device binding.
This lab accepts only `lo`, `127.0.0.1` and `::1`. The control HTTP or
HTTPS listener and Unix socket keep their separate access rules.

The daemon records `interface: "lo"` before servicing peers or starting
discovery. It restores the requirement even if the next invocation omits
`--interface`. There is no command to remove the requirement. Use a
separate state directory for an unpinned experiment.

| Session manifest | Unpinned | Requires `lo` |
| --- | --- | --- |
| Original file order or priority changes only | 1 | 2 |
| Supports file selection | 3 | 4 |
| Supports file selection and requires saved speed limits | 5 | 6 |
| Also supports transfer labels | 7 | 8 |
| Also supports interrupted file moves | 9 | 10 |
| Also requires HTTPS control and explicit saved limits | 11 | 12 |

The first import that allows selection upgrades 1 to 3 or 2 to 4.
The first speed limit change upgrades versions 1–4 to 5 or 6.
The first effective label edit upgrades versions 1–6 to 7 or 8 and
saves both current rates. The first durable move intent upgrades older
versions to 9 or 10, even if the rename later fails. Relinking alone
keeps the existing version. The first validated HTTPS startup upgrades
older versions to 11 or 12 after all listeners are ready and before any
poll turn or swarm handshake. Adding a pin upgrades an odd version to the
next even version. A missing or unrecognized interface in an even
version stops startup. Versions 5–12 require both saved rates, including
when both are zero. Versions 1–4 default to unlimited. Versions 11–12
also require `https: true` and refuse startup without the HTTPS listener;
versions 1–10 reject any `https` field, including false or null. Versions
1–6 reject nonempty labels. An omitted label list means no labels. Versions
1–8 reject pending moves. The optional `pending_moves` object in 9–12
maps at most 32 paused seed IDs to independent recovery records.

**Older binaries reject unsupported versions, including 11 and 12.**
Clearing labels, removing transfers or returning both rates to zero keeps
the upgraded version, its interface pin and its HTTPS requirement.
Legacy paused transfers remain locked. Published subsets use the internal
manifest mode `selected`; only `seed` and `download` are valid imports.

The session snapshot includes `"interface":"lo"` and
`"interface_status":"bound"` or `"held"` when pinned. It omits both by
default. `typebt status`, the web client and desktop show the requirement.

Startup fails if the initial listeners cannot bind. After startup, the
daemon checks the device identity, flags and listener bindings on its
one-second maintenance cycle. The kernel applies the device restriction
between checks. If a check fails, the daemon closes swarm sockets, drops
pending peer requests and cancels magnet imports. A canceled magnet
returns 503; submit it again after recovery. Verified pieces and local
verification work survive. Control sockets remain separate. The Unix
socket is the local control path if the loopback control listener is unavailable.

The daemon retries once a second. It resolves the device index again and
requires the original address and port for TCP and, with `--utp`, UDP.
Both listeners must be ready before transfers resume. Private transfers
must obtain tracker authorization again. TypeBT retries an interrupted
`completed` event only when it can prove that no announce bytes left the
client. A TLS handshake alone leaves the event pending. The first
encrypted request byte sent to the socket counts as a possible delivery.
If the tracker might have received it, TypeBT avoids a duplicate
and sends a fresh `started` announce instead. Restore the device and free
the original port if the hold persists. Standalone commands exit on a
failed binding check.

`typebt_interface_required` and `typebt_interface_bound` are 0 by default
and 1 when pinned and active. During a hold they read 1 and 0. The counter
`typebt_interface_holds_total` counts interruptions, including one for a
hold that takes several attempts to recover.

### Restarting with a different listener

A saved peer can become incompatible when switching from TCP to µTP.
A DHT bootstrap can also conflict with a new listener address or port.
The affected transfer stays in `error` with a reason, even if it was
paused. The daemon keeps its saved settings and runs the rest of the
library. Pause, resume and recheck return 409 while the conflict exists.
Restart with compatible options to recover the prior pause state, or
remove the entry and import it again with new endpoints. A malformed
manifest, unsafe address or invalid private discovery policy still
prevents startup.

### Refresh a library

Start with `GET /v1/snapshot`. It always returns the full list. The web
and desktop clients poll once a second while connected. The CLI asks for
a full list each time you run `status`.

A snapshot contains `sequence`, `observed_ms` (Unix milliseconds),
`read_only`, `paused_import`, `activity_history`, `transfer_labels`, `locations`,
`limits`, `transfers`, `transfer_count` and `cursor`. With
`transfer_labels: true`, every returned row includes `labels`, even when
empty. The capability is the same in a delta and its base snapshot.
The sequence advances across all clients and resets on restart. Gaps are
normal. `transfer_count` is the size of the whole library, up to 10,000.
The cursor is an opaque string of 16 lowercase hex digits. Older daemons
omit both the cursor and count. Keep requesting full lists in that case.

To refresh, send the most recent accepted cursor in
`GET /v1/snapshot?since=0123456789abcdef` with the same credentials.
The cursor confers no access. Each successful response supplies a new
cursor and current session fields, even if the transfer list is unchanged.

- **No `base_cursor`:** replace the entire list. An unknown or expired
  cursor, daemon restart, change of access, import, removal or change
  between held and bound returns a full snapshot. This also covers
  removing a transfer and adding the same hash between two polls.
- **`base_cursor` present:** it must match the cursor you sent. Require a
  higher sequence, the same access and count, and unique, known transfer
  IDs. Each returned row replaces the **whole** previous row for that ID;
  fields absent in the replacement disappear. Keep all other rows in
  place. Every row in a cursor-bearing response requires a valid
  `action_version`. Active or time-dependent rows can repeat.

Each incremental reply includes `elapsed_ms`, the nonnegative number
of monotonic millisecond ticks since **your** base observation. For each
row **omitted** from the reply, add that interval to any non-null
`io.request_age_ms`, `io.upload_age_ms` and `io.read_age_ms`. Even an
empty `transfers` list advances those ages. Replacement rows already
contain current ages. Avoid subtracting `observed_ms` values: wall time
can change independently. A change to the displayed age in `reason`
always produces a replacement row.

Validate the entire response before applying changes. On a failed or
inconsistent read, show the last good data as offline, disable writes and
request a full snapshot. After changing credentials, discard the previous
session and any outstanding replies. Never replay a write automatically.

The daemon keeps the latest 64 snapshot cursors across clients and one
change record per transfer. A client can miss a response or reuse a
recent cursor. Updates report current state; intermediate changes
between observations can be absent. [Measurement procedure](../bench/library.md).

### Inspect transfer history

When a snapshot advertises `activity_history: true`, both viewer and
operator can read `GET /v1/transfers/ID/history`. Use the transfer's full
control ID. The CLI reads the same endpoint:

```sh
typebt history "$id" --state DIR --viewer
typebt history "$id" --state DIR --viewer --json
```

The daemon records activity even with no clients connected. It retains
observations in memory for 60 seconds. A pause or recheck preserves
history. Removing the transfer or restarting the daemon clears it. An
empty `samples` array means no retained observations, which is normal
just after adding a transfer. An unknown ID returns 404.

The response contains `id`, the **current** `action_version`, `observed_ms`
(Unix milliseconds at the read) and `samples` in chronological order.
The history request does not advance the snapshot sequence. Each sample
contains:

| Fields | Meaning |
| --- | --- |
| `age_ms`, `elapsed_ms` | Age of the interval end at the read (0–59,999 ms) and duration of the interval. Both use a monotonic clock. |
| `requests` | Upload block requests accepted during the interval, including requests later canceled. |
| `uploaded`, `downloaded` | Payload bytes sent to the local transport or received during the interval. Short-lived connections count. |
| `up_rate`, `down_rate` | Bytes per second over this interval, rounded down. One byte in 1,100 ms gives `0` B/s. |
| `peers`, `interested`, `unchoked` | Connected peers, the subset interested in our pieces, and the interested peers with an upload slot, all at the end of the interval. |
| `pending`, `pending_bytes` | Unfinished upload requests and the payload bytes awaiting local transport at the end of the interval. |
| `reads`, `unread_bytes` | In-progress cache fills and their remaining logical bytes at the end of the interval. |
| `upload_limited`, `interface_held` | Whether upload work was waiting for session credit or a rate-limited slot, and whether the session was on interface hold, at the end of the interval. |

The daemon samples on the first engine turn at least a second after the
preceding observation. A transfer's first interval can be shorter. If a
turn takes three seconds, one sample reports the counters for those
three seconds. It gives no intermediate peer counts. For successive
samples `older` and `newer`, any positive difference
`older.age_ms - newer.age_ms - newer.elapsed_ms` is time without counter
coverage. A negative result indicates overlapping intervals. Never fill
missing observations with zeros or use wall time to position samples.

The graphical clients read only the selected transfer while Activity is
open. They check the ID and action version against the current selection.
The connected and interested lanes use the same vertical scale. Requests
show counts per interval, while download and upload show rates. A short
baseline mark means measured zero. Blank space means no observation in
that second. History read failures leave the library controls available
while the session snapshot is healthy. Older daemons omit the capability;
the clients then build a local four-lane chart from snapshots.

### Interpret an observation

- `state` describes the transfer lifecycle. `heading` summarizes the current
  observation and `reason` explains it. `inspect` suggests a local view:
  `peers`, `sources` (Discovery on desktop) or `files`. Older daemons
  provide only `reason`. Treat the text as display content. Use `state`
  and `upload_state` for automation.
- `verified_bytes` and `verified_pieces` track trusted work.
  Verification can restart. `size` excludes implicit alignment gaps in
  pure v2 and includes explicit padding in a v1 layout.
- `uploaded` and `downloaded` are application payload bytes in this process.
  Received bytes include HTTP bodies and data awaiting verification.
  Rates are bytes per second. Transfer and peer samples have independent
  time windows. A zero rate immediately after connecting is inconclusive.
- `upload_limited` and `download_limited` appear as `true` on a transfer
  or peer while work is waiting for session credit in that direction.
  `upload_limited` also includes waits for a rate-limited upload slot.
  Both can appear together. Web seed waits appear on the transfer and set
  `web_seed_status` to `Waiting for download credit`. Other peers may
  still be moving data. A configured limit alone sets neither flag.
- `peers` counts handshaken peers; `connecting` counts unfinished handshakes
  and connections. `interested` counts demand for our data. `unchoked`
  counts interested peers with an upload slot. `pending` counts unfinished
  upload requests; `outstanding` counts our requests for download blocks.
  The subset `download_queued` still has request bytes awaiting acceptance
  by the local transport. It is omitted when zero.
- `peer_list` includes the address, direction, source (`inbound`, `direct`,
  `tracker`, `pex` or `dht`), transport (`tcp` or `utp`), negotiated protocol
  (`v1` or `v2`), rates, totals, interest, slot and queue state. µTP adds
  retransmissions, `utp_rtt_us`, the congestion window `utp_window`
  and `utp_payload_limit`. The latter two are in bytes. The payload
  limit applies to new DATA on that connection, excluding headers.
  Retransmissions keep the original bytes even if the limit has since
  fallen. Ignore µTP fields for TCP and treat a zero RTT as unavailable.
- A peer can report `waiting_for_slot: true` when queued for an upload
  slot. `waiting_for_buffer: true` means a missing piece cannot fit in
  the download pool. `waiting_for_unchoke: true` means TypeBT is holding
  a partial piece and the peer owes no replies and forbids new requests
  for it. The daemon omits these flags when false.
- Tracker fields report counts, outcomes and a short status. Enabled
  discovery methods add `pex_*`, `web_seed_*` or `dht_*` observations.
  A DHT reply can be a protocol error. A confirmed announce means a node
  accepted the endpoint; it says nothing about peer demand. Snapshots omit
  mirror URLs, tracker URLs, bootstrap addresses and DHT tokens.
- With `web_seed: true`, `web_seed_mirrors` counts all eligible mirrors and
  `web_seed_https` counts the HTTPS subset. Older daemons omit the subset.
  These counts describe the available sources. A mixed list can deliver
  data over either protocol. `web_seed_bytes` counts accepted body bytes
  before piece verification, including partial responses and retries.
  It excludes headers, TLS traffic and virtual padding.
- Small sessions include file details inline for torrents with at most
  eight entries. For more than 64 transfers, or for a longer file list,
  `files_deferred: true` accompanies `files: []`. Request offset zero,
  then add the number of entries returned until reaching `file_count`.
  Each file gives `path`, byte `offset`, `length` and `padding`. A padding
  entry represents virtual zeros. Stop if the transfer disappears.

### Why is the upload idle?

Start with `upload_state`. Each seeding, sharing or downloading transfer reports
one value, even during simultaneous downloads. Other states omit the
field. The first matching condition below wins. Check `io` and `peer_list`
for overlapping work: one peer can be waiting on disk while another
uploads from cache.

| `upload_state` | What the daemon observed |
| --- | --- |
| `interface` | The required device or listener binding failed verification. Swarm traffic is on hold until the daemon can bind again. |
| `private_tracker` | A private tracker has yet to authorize peer connections, or authorization has lapsed. Local writes and publication can still proceed. |
| `connecting` | No handshake has finished yet. At least one connection or handshake is in progress. |
| `no_peers` | No handshaken peers or connections in progress. Demand is unknown. |
| `reading` | A verified cache fill is in progress for an upload or proof. |
| `transport` | A partially sent block still has payload awaiting local transport capacity. |
| `rate_limit` | At least one peer is waiting for session upload credit or a rate-limited slot. |
| `sending` | The local transport accepted payload less than one second ago for a connected peer with interest or an Allowed Fast grant. |
| `pending` | At least one upload request is unfinished. |
| `proofs` | A peer is waiting for a Merkle proof. |
| `no_pieces` | No piece has finished verification and storage yet. |
| `no_interest` | No connected peer currently wants our pieces. |
| `waiting_slot` | Interested peers have no upload slot. Normally the daemon offers a slot immediately once it has verified pieces. |
| `waiting_request` | An interested peer has a slot and there are no outstanding upload requests. |

During a download, `heading` can describe a write, an HTTP range or
final verification while `upload_state` describes peer activity. The
daemon reports incoming peer progress only if a connected peer with
a fully sent outstanding request delivered data in the last second. A transfer's
sampled rate can still include HTTP traffic or a peer that disconnected.

The optional `io` object reports current work and recent events. It appears
when a peer is connected, work is pending or the daemon has an upload
observation for this transfer. Older daemons omit it. Ages are elapsed
milliseconds on the daemon's monotonic clock at the time of the snapshot.
Zero means less than a millisecond. A missing or null age means there is
no observation. These times reset on restart.

| `io` field | What it measures |
| --- | --- |
| `pending_bytes` | Requested payload still waiting for the local TCP or µTP transport. Each connected peer has its own `pending_bytes` too. |
| `buffered_bytes` | The part of `pending_bytes` in partially sent frames. Headers and control messages are excluded. |
| `pending_proofs` | Queued requests for v2 Merkle proofs. These can need reads even without a block request. |
| `reads`, `unread_bytes`, `oldest_read_ms` | In-progress cache fills, logical bytes left to read, and age of the oldest fill. Several peers may share one fill. |
| `writes`, `uncommitted_bytes`, `oldest_write_ms` | Received pieces queued for verification and storage, their full payload, and the oldest queue age. A write retains its buffer until sync completes. |
| `request_age_ms` | Time since the daemon accepted an upload block request, even if the peer later canceled it. |
| `upload_age_ms` | Time since the local transport last accepted upload payload. The remote peer may still be awaiting delivery. |
| `read_age_ms` | Time since a verified cache fill completed. Cache hits and direct handoffs from a successful download commit do not reset this age. |

For example, growing `oldest_read_ms` with `unread_bytes` unchanged
indicates that an upload read has made no observable progress. If the
reads finish but `buffered_bytes` stays positive, a payload frame is
waiting on transport capacity. A µTP stream can also hold accepted bytes
for retransmission. Those bytes are already included in `uploaded`.

### Interrupted downloads

If a piece write or sync fails, the transfer stops with an error. Check
the storage device, permissions and available space, then choose
**Recheck**. If the transfer stays paused, choose **Resume**. Keep the
private `.typebt-…` directory and the destination together. A partially
written piece can be readable in the OS cache.
The daemon syncs existing staged files, including skipped-file boundary
fragments, before hashing the required pieces. It advertises nothing
until the check finishes and the staging directory entry is synced.
With an intact stage, valid pieces survive the retry and the downloader
requests pieces that fail verification. A missing, truncated or replaced
staged file stops the check. The payload counter includes bytes received
on the failed attempt until the daemon restarts.

Publication has a separate recovery path. The daemon records `publishing`
before the final check and exclusive rename. After an interruption it
rehashes the required pieces wherever the rename left them. If the
destination exists, the daemon confirms the destination directory and
any remaining source directory with a sync before recording success.
It preserves leftover files. A missing or incomplete stage with no
destination requires inspection; the daemon won't create a new stage
over an unresolved publication. These guarantees rely on the filesystem
and device honoring successful syncs.

### Seed checkpoints

`--trust-stat` is a daemon startup option. It applies to all ordinary seed
checks in that process, including checks after resuming. It requires stable
file identities, reliable modification and change timestamps, trusted
writers and a private state directory. Keep it off on filesystems where
content can change without a change to the recorded generation. A checksum
can detect a torn record. A writer with access to the state directory can
replace both the record and its checksum.

Each eligible job uses `STATE/<metadata digest>.tbv`. The file contains
the exact info dictionary's SHA-256 digest, per-file generations, a bitmap
of verified pieces and a checksum. The generation covers the device, inode,
length, modification time and change time. A changed or unreliable
generation invalidates every piece spanning that file. A missing, malformed
or mismatched record triggers fresh hashing. Other I/O errors can stop the
check. Nothing is advertised while a seed is being checked.

The daemon saves complete pieces after 64 MiB of new reads, or sooner
after 256 newly verified pieces if the payload read covers at least 32
times the checkpoint size. This limits repeated writes for large file
lists. It also saves the final verified tail. A pause can lose the work
since the last save. `recheck` removes the record and syncs its directory
before acknowledging the action, even in strict mode. The fresh check can
save new progress. `remove` clears the record, and a new import discards
any orphan. Staging, published subsets and interrupted publication always
rehash the required pieces and never trust a seed checkpoint.

- `reused_pieces` and `reused_bytes` describe the current pass. They are
  included in `verified_pieces` and `verified_bytes`. Missing fields mean
  the daemon is not reporting checkpoint use for this row.
- `read_bytes` accumulates logical reads since the transfer entered this
  process. Skipping a verified piece contributes no read bytes.
- `typebt_reused_bytes_total` counts all reused bytes in this process,
  including earlier passes and transfers that have since been removed.

### Limits and failures

The server bounds request headers to 16 KiB, bodies to 32 KiB, snapshots
to 32 MiB and queued replies to 48 MiB. It accepts up to 16 concurrent
control clients, reserving one slot for local socket access. The usual
deadline is five seconds. A pending magnet
lookup has a fifteen-second control deadline, followed by five seconds
to deliver its reply. Slow or excess clients can be disconnected.

Successful writes return HTTP 200 and `{"ok":true}`. Errors normally
return `{"ok":false,"error":"…"}`. Check status before decoding. Common
statuses are 400 for invalid options or paths, 401 for a missing or invalid
credential, 403 for denied access or origin, 404 for an unknown route or
job, 409 for a stale version, duplicate, occupied destination, full session or exhausted
metadata budget, and 503 for temporary overload, magnet timeout or
persistence problems. After a lost reply or a failed persistence operation,
read a fresh snapshot before deciding whether to repeat the operation.
Removal can report a cleanup error after committing the change.

## Prometheus

Enable `--metrics` explicitly. Scrape `/metrics` with a viewer credential
from a protected file in the same isolated namespace. This example assumes
the fixed HTTP port above and an existing, trusted local Prometheus process.

```yaml
scrape_configs:
  - job_name: typebt
    authorization:
      type: Bearer
      credentials_file: /lab/state/viewer-token
    static_configs:
      - targets: ["127.0.0.1:49161"]
```

`# HELP` and `# TYPE` describe the complete surface. Counters survive
removing a transfer and reset on process restart. Gauges describe current
work. Labels cover bounded state, snapshot kind and direction values. Per-transfer and
per-peer observations stay in the authenticated API.

`typebt_upload_transfers{state="…"}` counts transfers by the 14
`upload_state` values above. Every scrape includes zero counts. The
sum equals the combined `typebt_transfers` counts for `seeding`,
`sharing` and `downloading` in that scrape.

`typebt_snapshots_total`, `typebt_snapshot_rows_total` and
`typebt_snapshot_bytes_total` count completed JSON responses, serialized
transfer rows and JSON body bytes, grouped by `kind="full"` or
`kind="delta"`. A fallback counts as full. These counters measure
generation on the daemon; the client may disconnect before delivery.

| Question | Measurements |
| --- | --- |
| Are peers requesting data? | `typebt_peers`, `typebt_interested_peers`, `typebt_requests_total`, `typebt_upload_pending`, `typebt_proofs_pending` |
| How much activity is retained? | `typebt_history_frames` counts shared observations in memory. `typebt_history_traffic_intervals` counts transfer intervals with at least one request or payload byte. Neither gauge counts inspector reads. |
| What limits apply? | `typebt_upload_limit_bytes_per_second` and `typebt_download_limit_bytes_per_second` show the configured rates in bytes/s, zero when unlimited. |
| How many transfers are waiting on a limit? | `typebt_upload_limited_transfers` and `typebt_download_limited_transfers` count waits even when another condition takes precedence in `upload_state`. |
| How many readers can send requests? | `typebt_upload_slot_limit` gives the session maximum (64 with unlimited speed). `typebt_upload_slot_waiters` counts interested readers queued by that limit. |
| Which downloads need room or a new turn? | `typebt_download_buffer_waiters` counts peer connections waiting for memory or an assembly slot. `typebt_download_choked_partials` counts partial pieces held while waiting for permission to continue. |
| Did another download displace a choked piece? | `typebt_download_preemptions_total` counts discarded partial pieces. `typebt_download_preempted_bytes_total` counts the payload they had received. Handing the same buffer to another source increments neither counter. |
| Have we sent our download requests? | `typebt_download_pending` includes `typebt_download_queued`. Subtract the latter to count requests fully accepted by the local transport. |
| How much payload is waiting for transport capacity? | `typebt_upload_pending_bytes` includes `typebt_upload_buffered_bytes`. `typebt_utp_buffered_bytes` counts data already accepted by µTP, including framing. |
| Did the kernel reject a µTP packet as too large? | `typebt_utp_size_errors_total` counts `EMSGSIZE` in the stream send loop. `typebt_utp_size_reductions_total` counts retries scheduled with smaller, previously unsent DATA. Neither measures silent drops or path MTU. |
| Did TypeBT change connections after repeated loss? | `typebt_utp_path_fallbacks_total` counts streams retired after missed acknowledgements or `EMSGSIZE` on outstanding DATA. `typebt_utp_path_reconnects_total` counts fresh peer handshakes adopting a smaller payload limit. An inbound peer decides when to return. |
| Are reads keeping up? | `typebt_storage_reads_pending`, `typebt_storage_unread_bytes`, `typebt_storage_oldest_read_seconds`, `typebt_seed_read_bytes_total`, `typebt_cache_hits_total`, `typebt_cache_misses_total` |
| How much verification work did restarts save? | `typebt_reused_bytes_total`, `typebt_read_bytes_total` |
| How much payload memory is in use? | `typebt_pool_bytes`, `typebt_pool_limit_bytes`, `typebt_download_reserved_bytes`, `typebt_download_slots` |
| Is the download waiting for storage? | `typebt_download_pending`, `typebt_storage_writes_pending`, `typebt_storage_uncommitted_bytes`, `typebt_storage_oldest_write_seconds`, `typebt_corrupt_pieces_total` |
| Are DHT peers waiting for a dial? | `typebt_dht_dial_batches` counts deferred lists; `typebt_dht_lookups` counts active lookups |
| Are discovery attempts succeeding? | `typebt_tracker_success_total`, `typebt_tracker_failures_total`, `typebt_dht_replies_total`, `typebt_dht_timeouts_total`, `typebt_pex_dials_total` |
| Did another public seed use a verified tracker connection? | `typebt_tracker_https_reused_total` counts subsequent requests started with [connection sharing](compatibility.md#sharing-https-tracker-connections). Check successes and failures separately. |

Compare `utp_payload_limit` and the peer's retransmissions in the Peers
tab. A lower limit can reflect [loss recovery](compatibility.md#transport-recovery)
or a local size error. Congestion and peer failure can also cause missing
acknowledgements. The counters alone cannot identify a change in VPN MTU.

The two `oldest` gauges are zero for an empty queue. The histograms
`typebt_storage_read_duration_seconds` and
`typebt_storage_commit_duration_seconds` count successful operations.
The first spans admission of an upload cache miss through verified
insertion. The second runs from admission of a complete piece to the
write queue through verification and sync. Both include queueing and
time spent on other transfers. Compare these with the current queue
ages: work that stalls indefinitely never enters a completion histogram.

For example, to estimate the 95th percentile of successful cache fill
times by daemon over five minutes, use:

```promql
histogram_quantile(0.95,
  sum by (instance, le) (rate(typebt_storage_read_duration_seconds_bucket[5m])))
```

For a steady seeding workload, divide the increase in
`typebt_seed_read_bytes_total` by the increase in `typebt_uploaded_bytes_total`
over the same interval. Suppress the ratio when no upload occurred.
The numerator counts logical piece loads, including padding. Measure
physical reads separately. `typebt_read_bytes_total` also includes
verification and should not be used for this ratio.
