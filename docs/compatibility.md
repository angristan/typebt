# Compatibility lab

These are development results on Linux with private loopback, generated
payloads and disposable profiles. Network policy permits only numeric
`127.0.0.1` and `::1`. No public tracker, user library or VPN participates.

The real-client checks use qBittorrent **5.3.1** linked to libtorrent
**2.1.3** and Transmission **4.1.4**. A Python peer independently builds
messages and validates the data. A relay or observer is identified below
whenever the harness establishes the TCP legs or forwards datagrams.

## Tested combinations

| Feature | Evidence | Limits |
| --- | --- | --- |
| Saved library preview | [Stopped client profiles](../tests/reference_preview.py) from qBittorrent and Transmission: size matching and full rehashing of single- and multi-file v1 torrents. Linux inotify detected no resume opens. Contents, identity, modes and modification and change times stayed intact. | One data parent with original names. [Separate fixtures](../tests/test_preview.py) cover pure v2, hybrids, mismatches and unsafe paths. No resume import. |
| [v1](https://www.bittorrent.org/beps/bep_0003.html) over TCP | [Single- and multi-file transfers](../tests/reference_clients.py) in both payload directions with qBittorrent and Transmission. A TypeBT seed can dial the downloader. A qBittorrent downloader also connects to a listening TypeBT seed via a compact tracker reply. | Transmission initiates a direct connection using a saved peer. Its tracker-only loopback case still fails. |
| [v2 and hybrid](https://www.bittorrent.org/beps/bep_0052.html) | [TCP observer](../tests/reference_v2.py) checks identities, negotiated upgrades, piece data and coverage with qBittorrent. [Independent vectors](../tests/v2_proof.py) check Merkle replies. Hybrid payloads must pass both hash checks. | The observer forwards the stream between two sockets. A hybrid can negotiate v1. The transfer ID alone cannot establish the negotiated protocol. |
| Uploads during download | Two unfinished peers exchange v1 pieces over [TCP](../tests/reference_swarm.py) and [µTP](../tests/reference_swarm_utp.py). On each transport qBittorrent receives 65,536 bytes spanning files A and B and sends 32,775 bytes from C. [TCP](../tests/reference_swarm_v2.py) and [UDP](../tests/reference_swarm_v2_utp.py) relays verify both directions on one pure v2 or upgraded hybrid connection (65,536 bytes out of TypeBT, 16,391 back). | Only verified, synced pieces become available. The v2 and hybrid cases exchange two unpadded pieces. [Scripted peers](../tests/test_swarm.py) also request padding and proofs. |
| [Fast Extension](https://www.bittorrent.org/beps/bep_0006.html) | [Scripted peers](../tests/test_network.py) exercise bilateral negotiation, initial availability, chokes, requests, cancellation, rejection and Allowed Fast. [Daemon tests](../tests/test_daemon.py) exercise endgame races. | Local Allowed Fast generation covers complete seeds over IPv4. |
| [Metadata exchange](https://www.bittorrent.org/beps/bep_0009.html) and [extension negotiation](https://www.bittorrent.org/beps/bep_0010.html) | [v1](../tests/reference_magnet.py) and [v2/hybrid](../tests/reference_magnet_v2.py) magnet tests fetch from and serve to qBittorrent. A two-socket Python observer relays the v2/hybrid comparisons. [Scripted messages](../tests/test_magnet.py) cover remapping, out-of-order replies and missing layers. | [Daemon imports](../tests/test_daemon_magnet.py) and standalone resolution require an explicit TCP peer. Private metadata serving and implicit tracker or DHT discovery from magnets are disabled. |
| [Trackers](https://www.bittorrent.org/beps/bep_0015.html) | Local [HTTP and UDP exchanges](../tests/test_network.py) check sender, transaction and lifecycle events. [Tracker tiers](../tests/test_trackers.py) cover failover, minimum intervals and pause. [HTTP](../tests/test_tracker_http.py) and [HTTPS](../tests/test_tracker_https.py) cover chunked bodies, interim responses and private authorization. [UDP tests](../tests/test_tracker_udp.py) check escaped paths and queries over IPv4 and IPv6. | HTTP bodies up to 256 KiB with Content-Length, connection close or HTTP/1.1 chunked framing. [HTTPS requires a trusted IP certificate](#https-trackers). Explicit ports only. No DNS, redirects or compression. |
| [Private torrents](https://www.bittorrent.org/beps/bep_0027.html) | Import, restoration, tracker authorization and refusal tests in [the daemon suite](../tests/test_daemon.py). Private transfers require tracker opt-in. Tracker switches drop peers. | Manual peers, DHT, PEX and all web seeds are prohibited. No live private tracker has been contacted. |
| [Peer exchange](https://www.bittorrent.org/beps/bep_0011.html) | [Observed bootstrap connection](../tests/reference_pex.py) in both directions with qBittorrent, independent payload check and fresh disk recheck. | Public transfers, explicit opt-in, bounded contacts, existing peer required. A hybrid offers the v2 upgrade using its v1 identity. |
| [DHT](https://www.bittorrent.org/beps/bep_0005.html) | [Scripted IPv4 and IPv6 nodes](../tests/test_dht.py) and [a real libtorrent node](../tests/reference_dht.py) test lookup, token exchange, announcement and direct peer connections. Hybrid lookups separate the two swarm hashes. | [Read-only mode](https://www.bittorrent.org/beps/bep_0043.html): TypeBT sends queries and announces to other nodes. It does not answer queries or maintain a public routing table. One explicit same-family bootstrap per job. |
| [Web seeds](https://www.bittorrent.org/beps/bep_0019.html) | [qBittorrent and TypeBT](../tests/reference_webseed.py) use the same HTTP and HTTPS fixtures for v1, v2 and hybrid, including escaped paths and a 16 MiB plus 37-byte object. [HTTP](../tests/test_webseed.py) and [HTTPS](../tests/test_webseed_https.py) tests cover failure and recovery. | [Numeric loopback mirrors](#web-seeds) only. One mirror per active batch. A mirror can finish a choked peer's partial piece. No redirects or compressed bodies. |
| [µTP](https://www.bittorrent.org/beps/bep_0029.html) | [Controlled UDP relay](../tests/reference_utp.py) verifies qBittorrent transfers in both directions under clean and loss profiles. [Local tests](../tests/test_utp.py) cover sequencing, delayed traffic and constrained delivery. | The 1,232-byte UDP payload cap is verified with TypeBT sending. In the libtorrent-sender baseline an oversized 1,241-byte datagram was retransmitted. The reverse capped case remains unresolved. |

[Direct IPv6 TCP tests](../tests/reference_ipv6.py) pair TypeBT with
qBittorrent over `::1` using the 229,383-byte multi-file v1 fixture.
TypeBT requires `--interface lo` in all three cases. It downloads from
an explicit peer, then seeds over inbound and outbound connections.
In each seeding test a local HTTP tracker gives only the dialer the
other peer's address via compact `peers6`. The test checks the new
IPv6 endpoint pair in Linux `/proc/net/tcp6` and infers who dialed from
the known listener and one-sided discovery. It compares all files with
the source, then rechecks them with TypeBT and a fresh qBittorrent
profile. This covers loopback TCP; VPN routing needs a separate lab.

The [IPv6 µTP test](../tests/reference_ipv6_utp.py) exercises the same
three roles through a UDP-only relay on `::1`. It records the initial SYN,
its acknowledgement and the two real endpoints. It reconstructs both
BitTorrent handshakes and checks every payload byte in PIECE frames.
Each role runs clean and with loss, duplication and reordering. The
outbound seed also sends a 524,325-byte single file while the relay
changes the UDP ceiling from 1,452 to 1,232 bytes and back, once with
an intentional loss at the transition. Six repetitions of all eight
cases passed, including rechecks by both clients. TypeBT stayed at or
below 1,220 bytes during those changes. The test exercises recovery from
the lost packet; the ceiling alone dropped no datagrams. The relay
changes its filter while the actual loopback interface MTU stays fixed.

[Direct Transmission downloads](../tests/reference_transmission.py) use
a peer learned from an earlier handshake between two empty downloaders.
The test inspects Transmission's saved endpoint, leaves its resume file
untouched, then restarts it against a passive TypeBT seed. This works for
229,383-byte multi-file and 524,325-byte single-file payloads. Transmission
4.1.4 [filters loopback addresses](https://github.com/transmission/transmission/blob/4.1.4/libtransmission/net.cc#L452-L457)
learned through trackers and [retains peers in its resume data](https://github.com/transmission/transmission/blob/4.1.4/libtransmission/resume.cc#L100-L128).
The separate two-listener relay validates payload exchange only.

A successful short transfer can omit a `completed` tracker event. Where the
receiver supports it, the harness checks the exact files and asks a fresh
client profile to verify them from disk. Event-specific tests separately
assert the lifecycle events TypeBT sends.

## Scope of the implementation

- **Linux interface binding:** `--interface lo` checks `IFF_UP`,
  `IFF_RUNNING` and `IFF_LOOPBACK` and sets `SO_BINDTOIFINDEX` before use.
  [Native tests](../daemon/interface_tests.blood) read the option back on
  TCP, accepted streams and UDP for both address families. They inject
  device loss and option failures. [Recovery tests](../daemon/interface_recovery_tests.blood)
  inject missing device and UDP binding observations while keeping the
  real sockets and poller. They check TCP closure, ongoing control, an
  occupied UDP port and recovery with the original port. [Transfer
  tests](../daemon/interface_transfer_tests.blood) interrupt two TCP
  peers during piece assembly and a pending µTP connection. [Event
  tests](../daemon/interface_events_tests.blood) check private tracker
  refusal, completion delivery and canceled magnet imports.
  [Loopback tests](../tests/test_interface.py) cover peers, µTP, hybrid
  magnet reconnects, HTTP and UDP trackers, web seeds, DHT and
  [persistent policy](control.md#required-interface). The [HTTPS tracker
  suite](../tests/test_tracker_https.py) also checks pinned IPv6.
  Device removal, independent egress filtering, VPNs and macOS binding
  still need separate tests.
- **Metainfo:** 32 MiB maximum, bounded canonical bencode, at most 65,536
  files and 64 MiB per piece. Symlink records and conflicting paths are
  rejected. [Padding](https://www.bittorrent.org/beps/bep_0047.html) is
  virtual. A hybrid must have the same aligned file layout in each format.
- **Session speed limits:** [TCP and µTP tests](../tests/test_limits.py)
  cover competing readers, live edits, cancellation and simultaneous
  transfers with a backlog of upload requests. [Download tests](../tests/test_download_limits.py)
  exercise shared credit across peer requests and HTTP, including a
  whole-file HTTP 200 response when the first request asks for a prefix
  or a hole in a peer's partial piece. They also cover cancellation
  during handoff, short responses and failed mixed-source verification.
  [Slow rotation tests](../tests/slow_limits.py) use real TypeBT clients
  with one upload slot, plus two or five jobs competing for 64 MiB.
  Scripted Fast peers exercise independent upload schedules, alternating
  32 MiB pieces with a 64 MiB waiter and an unresponsive source during
  repeated small commits. [Virtual-clock tests](../session/interest_tests.blood)
  cover the grace periods, preemption backoff and expiration of a
  returning peer's turn.
  Scripted and same-engine handoffs do not establish interoperability
  with other clients in those cases.
  [Limits apply to payload admissions](control.md#session-speed-limits).
  Existing work, control traffic and socket buffers affect instantaneous
  wire rates. [Paced qBittorrent transfers](../bench/reference-limits.md)
  cover both payload directions over TCP and µTP through a local relay
  at 128 KiB/s and 1 KiB/s.
- **Peer requests:** TypeBT advertises `reqq=32` when negotiating BEP 10.
  It keeps the first 32 requests inline. A peer can have up to 1,024
  distinct requests queued before transport. Only the block at the front
  can start a read. A full queue rejects further requests with BEP 6 or
  BEP 52. A legacy peer that exceeds the bound is disconnected. This
  keeps cancellations and download replies moving on the same connection.
- **Download order:** [scripted peers and an HTTP mirror](../tests/test_priority.py)
  check request order across shared v1 pieces, v2 alignment and hybrid
  padding. Changing a priority preserves admitted work.
- **Selected files:** [qBittorrent over a TCP relay](../tests/reference_selection.py)
  supplies v1, pure v2 and upgraded hybrid subsets. After restart a fresh
  qBittorrent profile receives both verified v1 pieces, including part of
  a skipped file. [TCP, µTP and HTTP tests](../tests/test_selection.py)
  check request ranges, Fast grants, publication recovery and exact availability.
  [Scripted v2 and hybrid readers](../tests/test_selection_proofs.py)
  verify leaf proofs before and after publication and restart.
  [Private tracker tests](../tests/test_selection_tracker.py) check
  authorization, remaining bytes and completion. Choose files on a
  [paused daemon import](control.md#file-priorities) before its first
  resume or recheck. Standalone downloads always fetch the entire payload.
- **Sharing incomplete downloads:** a completed piece must pass its hashes
  and every staged write and sync before a peer sees its availability.
  An interested reader can use the verified buffer immediately. On a
  cache miss TypeBT checks staged file identities and rehashes the whole
  piece before serving any block. Leaf proofs can use any verified copy
  of an identical v2 file. On publication the daemon keeps readers
  connected, drops idle complete sources and updates its PEX upload flag.
  The standalone downloader exits after publication.
- **Seed locations:** [Linux CLI and API tests](../tests/test_location.py)
  cover single-file moves, relinking existing files and folders, v1, pure
  v2 and hybrid checks, and refusal to overwrite or move a shared file.
  [Recovery tests](../tests/test_location_recovery.py) reconstruct interrupted
  moves, restart with conflicting or missing data, exercise 32 concurrent
  holds and cancel a check during an unrelated upload. [Storage tests](../storage/move_tests.blood)
  exercise separate filesystems and failed directory barriers.
  [Daemon tests](../daemon/location_fault_tests.blood) inject file and
  manifest sync errors. See [path requirements and recovery](control.md#change-a-seeds-location).
  Physical moves cover single files on one filesystem. Concurrent outside
  writers and mount aliases are outside the tested contract.
- **Storage failures:** [native tests](../storage/failure_tests.blood)
  interrupt writes and syncs on real staged files, including the two ends
  of a skipped file. They inject an error at each directory sync after
  a rename and check the next recovery attempt. A [Linux daemon test](../tests/test_swarm.py)
  uses a file-size limit to force a kernel short write and `EFBIG`. The
  reader sees no new `HAVE`; the download resumes from the first committed
  piece and finishes with the expected bytes. These tests cover
  [process recovery](control.md#interrupted-downloads). They do not
  simulate a power cut or test a drive's persistent write cache.
- **Trackers:** [BEP 12](https://www.bittorrent.org/beps/bep_0012.html)
  tiers shuffle once at admission. A working endpoint moves to the front
  of its tier. Public rounds start at the highest-priority tier. Private
  jobs keep using their working tracker until failure, then disconnect
  its peers before switching. HTTP replies can extend the next regular
  interval with `min interval`. An explicit empty `announce-list`
  suppresses `announce`. An older session entry that depended on this
  fallback can be removed without contacting the legacy tracker.
  Each transfer gets a fresh 32-bit [session key](https://www.bittorrent.org/beps/bep_0007.html).
  It stays fixed through pause, resume, failover and stop. HTTP sends
  eight uppercase hexadecimal digits. [UDP](https://www.bittorrent.org/beps/bep_0015.html)
  sends the same value in network order and draws fresh transaction IDs.
  [Loopback tests](../tests/test_tracker_udp.py) cover an IPv4 HTTP
  failure followed by an IPv6 UDP start and stop.

  A successful HTTP or HTTPS `tracker id` reply can set or replace an opaque ID
  for that transfer and exact URL. Later requests echo it as a
  percent-encoded `trackerid`. Empty, missing, non-string or oversized
  IDs and failed replies leave the previous ID intact. Each ID is
  limited to 512 bytes. If the metadata budget is full, TypeBT skips
  learning new IDs. [Tracker tests](../tests/test_trackers.py) exercise
  promotion, completion, removal and late replies. Session keys and
  learned IDs stay out of manifests, snapshots and metrics. Restart or
  re-import starts a new session. Existing `key` and `trackerid` query
  fields take precedence in HTTP URLs, including escaped or mixed-case
  field names. The original query stays byte-for-byte intact.

  UDP trackers with no target, `/` or `/announce` use the 98-byte BEP 15
  request. Other targets use [BEP 41 URLData](https://www.bittorrent.org/beps/bep_0041.html).
  TypeBT preserves the escaped path and query, including a query with
  no path, in chunks of up to 255 bytes. Targets over 1,124 bytes,
  fragments and malformed escapes fail before the first datagram.
  The complete request fits in a 1,232-byte UDP payload.
- **Discovery:** all discovery options default to off. A session admits
  16 active DHT lookups. Each queries at most 16 nodes, with three probes
  in flight, up to eight announcement targets and four peer dials per
  lookup. Up to 64 contact lists can wait for dial capacity outside the
  lookup slots. The session allows eight dial attempts and 64 KRPC
  sends per second. The DHT listener
  shares the µTP UDP port when enabled. The TCP listener stays available.
- **Web seeds:** a job retains up to 64 eligible URLs from at most 256
  entries. Eight transfers can each hold one batch. The scheduler normally
  combines at most eight pieces and 1 MiB in one file. Larger pieces are
  handled individually. The session permits 128 mirror requests per second.
  Exhausting a combined range triggers smaller requests. A corrupt mirror
  stays excluded for that attempt. The daemon backs off and retries
  transient failures. A CLI download relying on mirrors can fail once it has
  exhausted its sources and drained outstanding writes.
- **Transport:** TCP is the default. `--utp` selects µTP for outbound peer
  connections and enables a UDP listener. TypeBT currently uses at most
  1,200 payload bytes per µTP packet to fit IPv6 MTU 1,280 with SACK.
  TypeBT emits a four-byte selective ACK mask. The decoder also accepts
  [libtorrent's byte-sized masks](https://github.com/arvidn/libtorrent/blob/87b77c039e98200e0e7625ddc5bdc55b44c7f2c1/src/utp_stream.cpp#L1519-L1523).
  A captured one-byte mask acknowledged all packets through 12 and packet
  14. Discarding it caused repeated retransmission of 9 while 13 was lost.
  A zero-window probe before the first DATA packet depends on peer
  behavior. A [changing path test](../tests/reference_utp_path.py) lowers
  the UDP payload cap from 1,452 to 1,232 bytes and restores it during
  one TypeBT upload. A second run drops a DATA packet at the transition.
  qBittorrent receives and rechecks the 524,325-byte file in both cases.
  TypeBT's datagrams already fit the lower limit. This tests loss recovery
  while the cap changes.
- **Local size errors:** if the kernel rejects new DATA with `EMSGSIZE`,
  the sender halves the offered payload, down to 150 bytes. Only an
  accepted datagram consumes a new DATA sequence. A blocked offer uses
  current window credit and selective ACKs when the socket becomes writable.
  A [loopback test](../session/datagrams_tests.blood) forces Linux to
  return `EMSGSIZE` above a simulated 626-byte UDP ceiling, then checks
  the complete PIECE frame and upload count. [Scheduler tests](../daemon/utp_scheduler_tests.blood)
  cover two streams sharing a blocked socket and a RESET before a retry.
  The [qBittorrent test](../tests/reference_utp_size.py) builds a disposable
  CLI with a [test network layer](../tests/utp_size.blood). After 128 DATA
  sends, it enforces the same ceiling by asking Linux to send an impossible
  IPv4 datagram in place of each oversized attempt. A relay checks that
  smaller packets carry the rejected bytes on the same connection. It drops
  the first replacement in a second run and checks the retransmission.
  qBittorrent receives and rechecks all 524,325 bytes in both runs.
  The ceiling stays reduced for that connection. For outstanding DATA,
  see [transport recovery](#transport-recovery).
- **Interfaces:** the web app runs against the daemon in Chromium.
  The native Blood client has [Linux headless checks](../desktop/README.md).
  Interactive desktop behavior, macOS integration, packaging and remote
  operation remain unverified.

### HTTPS control listener

The optional `typebtd --https 127.0.0.1:0 --tls-cert CHAIN.pem --tls-key
KEY.pem` listener is separate from HTTPS tracker and web-seed clients. It
requires all three flags exactly once, forbids `--http`, and accepts only
canonical numeric IPv4 or IPv6 loopback. The daemon prints and stores the
actual `https://` authority. [The control guide](control.md#optional-https-control)
has the complete disposable CA/leaf setup and a Python client example.

The server requires TLS 1.2 or newer, a currently valid leaf with an exact IP
SAN and a matching chain/key. It reads bounded regular files through
no-follow descriptor walks, enforces key ownership, one link and mode 0400 or
0600, rejects keys in the payload root outside protected state, and reserves
state-owned filenames. The HTTPS app bundle must be outside private state
and the payload root, separate from the key. Temporary tokens are issued and
revoked through the owner-only Unix CLI. Management endpoints remain
Unix-only. HTTPS refuses permanent credentials. One request is served per
connection with bounded nonblocking I/O. Complete replies end with an
authenticated close alert. Cancellation can close a partial reply immediately.

[Loopback integration tests](../tests/test_control_https.py) cover real TLS
responses, multi-record bodies, slow readers, authenticated close, IPv4 and
IPv6, authentication and cancellation, identity/path refusal, and restart
behavior. [Fault tests](../tests/test_control_faults.py) pause two encrypted
replies during revocation and interrupt the first HTTPS manifest save
before and after publication. [Native tests](../daemon/https_tests.blood) cover canonical
addresses, strict manifest fields and version upgrades. Existing HTTP,
temporary-session, tracker and mirror suites remain separate regression
checks. These are loopback results, not a remote or public-internet claim.
The bundled graphical clients have not been migrated to HTTPS here.

| Session manifest | Compatibility rule |
| --- | --- |
| 1–10 | Existing encodings remain valid; any `https` field is rejected. |
| 11 | Requires `https: true`, explicit saved limits and no interface pin. |
| 12 | Requires `https: true`, explicit saved limits and `interface: "lo"`. |

A validated HTTPS upgrade is saved only after the listeners are ready and
before swarm work starts. Versions 11 and 12 cannot be opened without HTTPS
or downgraded to HTTP. Interface, limit, label, selection, move-journal and
recovery writes preserve the version and requirement. See
[manifest compatibility](control.md#required-interface) for the full paired
version table.

### HTTPS trackers

Use `--announce` with `https://127.0.0.1:PORT/announce` or
`https://[::1]:PORT/announce`. By default each request opens a fresh TCP connection
through the same interface policy as HTTP. [OpenSSL 3](../session/tlsio/openssl.blood)
handles TLS 1.2 or newer over memory buffers. TypeBT verifies the chain
and requires an exact IP subject alternative name before sending the
request. A matching common name or DNS name is insufficient. The client
omits SNI for IP literals, ignores proxy variables and never follows
redirects. It never rewrites an HTTPS URL to HTTP. Explicit HTTP or UDP
entries in the torrent are still eligible for tracker failover.

OpenSSL loads its default trust paths synchronously on first use in
each engine. Use local, trusted CA files; a slow filesystem can delay the
engine on this first exchange. The offline tests set `SSL_CERT_FILE` to
an ephemeral CA and use generated server certificates. Each request
has a two-second tracker deadline, including any handshake. The client
limits the certificate message to 64 KiB and total incoming handshake
traffic to 256 KiB. Close-delimited replies require an authenticated
TLS close alert. Length and chunk framing can finish without waiting
for the server to close.

A failed certificate check revokes a private tracker's authorization
and drops its peers. The next tracker must authorize the transfer again.
[Tests](../tests/test_tracker_https.py) exercise a certificate change
during regular and completion announces. [Transport tests](../session/transport_tests.blood)
and [short writes](../session/tlsio/stream_tests.blood) check which
interrupted completions are eligible for retry. This coverage applies
to tracker traffic only and is independent of the optional HTTPS control
listener above. The default local control listener remains HTTP.

#### Sharing HTTPS tracker connections

`typebtd --reuse-https-trackers` lets a tracker associate different
public seeds with the same client. Use it only when that is acceptable.
This optional setting lasts until the daemon exits. It leaves the
per-transfer `announce` setting and separate session keys, peer IDs and
tracker IDs intact.

Only full public seeds sending a start or a regular announce can share.
The tracker URL must match byte for byte, including the escaped query.
TypeBT requires a verified connection, an explicit `Connection: keep-alive`
on both sides and one successful HTTP/1.1 response with an exact
`Content-Length`. Interim responses, chunked framing, surplus bytes,
readable sockets between requests and authenticated closes prevent reuse.
Requests run one at a time. Private torrents, downloads, partial shares,
completions, stops and web seeds always use separate connections.

The daemon keeps at most 16 active and spare tracker connections combined.
It gives each connection up to 32 requests and starts a new request only
within one second of opening the connection. Between busy turns, a seed
finishing verification can use a spare connection. The daemon drops
unused connections when it runs out of tracker and verification work,
before waiting for work, on an interface hold and during shutdown. See
the [loopback checks](../tests/test_tracker_reuse.py) and
[comparison commands](../bench/library.md#tracker-and-verification).

### Web seeds

`--web-seed` permits public downloads from the torrent's `url-list`.
Use `127.0.0.1` or `[::1]`, with an optional port (HTTP defaults to 80,
HTTPS to 443). Multi-file URLs need a trailing slash before the query.
TypeBT appends escaped path components and preserves the original
escaped query. `typebt inspect FILE --json` reports `web_seed_mirrors`
and, when at least one is eligible, `web_seed_https`. Inspecting metadata
does not contact a mirror.

Each HTTPS range starts a fresh verified connection under the
[tracker TLS policy](#https-trackers), including the IP certificate and
handshake size checks. A failed check sends no GET. A separately listed
HTTP mirror remains eligible for failover. Each request has a 60-second
deadline and a four-second stall timeout. While the session download
limit holds a response, both clocks pause. Decrypted data left in a TLS
record can resume as soon as the session grants credit.

TypeBT requires a matching `Content-Length` and an exact `Content-Range`
for a 206 response. It accepts a 200 response from offset zero only when
it owns the whole file range. A short body fails even with a clean TLS
close. Piece verification and publication follow the same rules as peer
downloads.

## Transport recovery

[BEP 29](https://www.bittorrent.org/beps/bep_0029.html) requires a
retransmission to carry the same payload. If an outstanding DATA packet
larger than 150 bytes fails with `EMSGSIZE`, TypeBT retires that stream
and tries smaller packets on a new one. It also does this if the oldest
DATA remains unacknowledged through three timer retries and one more full
timeout. It polls once for a late ACK or FIN before acting. Fast retries
do not count. A cumulative ACK or a closed receive window clears the count.
Small packets, persist probes, SYN and closing streams have no such fallback.

The replacement uses at most half the failed payload, with a 150-byte
floor, and keeps any lower ceiling already reached by new offers. TypeBT
remembers up to 64 limits for ten minutes, each for one transfer generation
and peer IP and port. Losing the required interface clears them. There is
also room for 64 recently closed receive IDs, held for up to 32 seconds to
discard late traffic or acknowledge a duplicate FIN.

TypeBT attempts an immediate outgoing µTP connection only for the current
direct target or an authorized tracker peer. An inbound connection,
PEX or DHT cannot itself prompt a return dial. A hint grants no tracker
permission. A reset is best effort. The other peer controls whether and
when it retries. Already accepted upload bytes remain counted; a new
request after reconnect can cost another upload.

The [UDP relay](../tests/test_utp_recovery.py) cuts the datagram ceiling
to 626 bytes partway through a 229,383-byte multi-file upload. It records
the SYNs and DATA, checks repeated sequences for identical content and
compares complete PIECE frames and files with the source. On loopback:

- Dropping just three copies of a single DATA allowed the original stream
  to finish. A permanent cut required a new connection. TypeBT peers
  recovered in about eight seconds in either initiation direction.
- With a 176-byte ceiling, the observed maxima fell from 1,220 to 620,
  320 and finally 170 bytes across four connections.
- With TypeBT dialing, qBittorrent received and rechecked the data over
  IPv4, IPv6 and an authorized private IPv4 connection. In the reverse
  initiation case qBittorrent reconnected after about a minute. A
  separate tracker refusal test revokes a live replacement.

Use `scripts/offline --reference --slow` to include all of these cases.
The [native scheduler tests](../daemon/utp_path_tests.blood) also inject
a size error on an earlier committed sequence after fresh sends reached
the floor. The relay simulates loss on an unchanged interface. These tests
leave real VPN path changes, filtered ICMP feedback and qBittorrent
**sending** over a constrained path unverified.

## Reproduce

Use the [offline build](getting-started.md#run-the-test-suite) with `--browser
--reference`. The test suites create isolated profiles and synthetic
torrents. Run a specific case inside the same private loopback environment
with an existing release binary, for example:

```sh
dogrun --no-cache --packages python3,qbittorrent-nox -- \
  python3 -I -B tests/reference_dht.py baseline
dogrun --no-cache --packages python3,qbittorrent-nox -- \
  python3 -I -B tests/reference_dht.py build/typebt
```

Run the IPv6 and direct Transmission cases, then investigate the tracker-only and
reverse-MTU gaps:

```sh
dogrun --no-cache --packages python3,qbittorrent-nox -- \
  python3 -I -B tests/reference_ipv6.py build/typebt
dogrun --no-cache --packages python3,qbittorrent-nox -- \
  python3 -I -B tests/reference_ipv6_utp.py build/typebt
dogrun --no-cache --packages python3,transmission_4 -- \
  python3 -I -B tests/reference_transmission.py build/typebt
dogrun --no-cache --packages python3,transmission_4 -- \
  python3 -I -B tests/reference_clients.py inbound build/typebt --client transmission
dogrun --no-cache --packages python3,qbittorrent-nox -- \
  python3 -I -B tests/reference_utp.py build/typebt --profile mtu
```

These are diagnostic runs. Keep direct and relayed results separate.
Public networking, VPN/interface-loss handling, local multicast discovery,
hole punching, NAT traversal, proxy negotiation and protocol encryption
remain outside this lab. Do not use this build with real tracker credentials
or an existing library.
