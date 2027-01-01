# Preview a saved library

Use a stopped, disposable client profile to find out which torrents TypeBT
can read and which payloads still have their original layout.

```sh
build/typebt preview TORRENTS_DIR DATA_PARENT [--verify] [--json]
```

Point `TORRENTS_DIR` at the directory containing the `.torrent` files,
such as qBittorrent's `BT_backup` or Transmission's `torrents` directory.
For a torrent named `Atlas` with a file at `maps/sea.tif`, TypeBT expects
`DATA_PARENT/Atlas/maps/sea.tif`. For a single file named `Atlas.iso`,
it expects `DATA_PARENT/Atlas.iso`.

The command never connects to a daemon, peer or tracker. It reads no
resume settings, creates no checkpoint and makes no changes to the
profile or payload. Normal filesystem access-time updates can occur.
It cannot infer client-specific renames, multiple save locations,
skipped files or the progress of a partial download. Run separate
previews for different data parents.

## Read the result

The default pass checks the type and exact length of each expected
file, including empty files. It does not open payload leaves. A
same-size edit can still yield `matched`. With `--verify`, TypeBT reads
the files and checks every piece from scratch. A hybrid must pass both
v1 and v2 verification. Large libraries can take a long time. Output
starts after the scan and final metadata checks; interrupting the
command leaves no partial import to clean up.

`--json` returns `verify`, counts `passed` and `issues`, and an `entries`
array sorted by raw filename bytes. Each row has `source` and `status`.
Parsed torrents also include `id`, `name`, `format`, `total_bytes`,
`private_torrent` and a `trackers` count. Tracker URLs stay private.
The report contains filenames and torrent identities; treat it as
private too.

| Status | Meaning |
|---|---|
| `matched` | All physical file sizes match. Contents remain unchecked. |
| `verified` | All pieces passed and the files passed the final generation checks. |
| `hash_mismatch` | One or more pieces failed. See `verification.first_failed` for the first zero-based piece number. |
| `missing`, `wrong_size`, `unavailable` | `path` is the first missing, incorrectly sized or inaccessible entry. Links and non-regular leaves are unavailable. |
| `reserved`, `hard_link` | A path ends in `.fastresume` or `.resume` (case insensitive), or verification would have to open a multiply linked payload. Size checks alone allow hard-linked data. |
| `duplicate` | The same original info dictionary was already seen. `duplicate_of` names the first entry, even if its payload failed. |
| `identity_conflict` | A 20-byte swarm key conflicts with a different identity. Both hybrid keys participate. |
| `invalid_filename` | The name is not UTF-8. `source` is `hex:` followed by the exact filename bytes in hexadecimal. The file stays unopened. |
| `metadata_unavailable`, `invalid_metadata` | TypeBT could not safely read the metadata, or the parser rejected its contents. |
| `padding_limit` | Explicit virtual padding exceeds both 64 MiB and the physical payload length. Bulk verification skips this layout. |
| `check_failed` | Verification encountered an I/O error or a file changed while being checked. |

`total_bytes` and `verification.bytes_read` include explicit virtual
padding, reported separately as `padding_bytes` when present. TypeBT
generates those zero bytes in memory. Implicit v2 alignment gaps do not
count. A completed check reports zero `unchecked` and `reused` pieces.

Exit status is **0** for a nonempty collection with every row passing,
**1** for an empty collection, any issue or a scan failure, and **2**
for invalid arguments. A collection-level failure such as an inaccessible
root produces a diagnostic on standard error in place of a report.

## Scope and precautions

- Use separate, non-nested directories with no symlink ancestors or
  mount aliases. Keep both trees stable for the whole run. TypeBT pins
  the two open roots and checks file generations, but sequential reads
  cannot provide an atomic snapshot of a changing filesystem.
- TypeBT examines direct `.torrent` children, ignoring ASCII case. It
  scans up to 65,536 directory entries and accepts up to 10,000 candidates,
  each at most 32 MiB. It refuses to open metadata with multiple hard
  links. Keep unrelated files and client state out of the data tree.
- A successful preview does not authorize an import or change swarm
  policy. A later `typebt add` checks the daemon's path, privacy, session
  and resource limits independently.

The [reference test](../tests/reference_preview.py) creates stopped Linux
profiles for qBittorrent and Transmission. The [scale test](../bench/library.md#preview-a-flat-collection)
measures the two passes on the same generated files.
