# CPU cost of a verified v1 cache miss

Run `python3 -I -B bench/fill.py` from the checkout root inside the offline
Linux Dogrun build environment with the pinned Blood toolchain on `PATH`.
The runner copies `torrent` and `storage` into a temporary workspace, grants
the driver argument and standard I/O access there, checks and lints it, then
builds `storage.main` with `--frozen --release`. This gives the driver access
to private storage helpers without changing the project's packages.

Each fresh process verifies the entire 32 MiB synthetic `turnover.py` image
before timing eight sequential passes at one piece size (16, 64 or 1024 KiB).
The OS cache is warm. The driver skips the session cache, so every `full`
iteration loads a piece from storage. All expected hashes are resident.
The runner rejects samples with physical reads charged to the process or
unexpected logical read volume (including one sync byte).

| Probe | Work per piece |
| --- | --- |
| `root` | `open_root` and close for `/tmp/<temporary directory>/source`, including no-follow traversal |
| `reopen` | Open `image.bin` under an existing root, check file type and length, compare both stats, close |
| `read` | `read_into` on an existing descriptor with a reusable buffer |
| `verify` | `Meta.verify_piece` on a memory slice, including SHA-1 and digest comparison |
| `range` | Fresh root and `append_range` into a reusable buffer, including both file checks |
| `reuse` | Fresh root and verified `load_cache` into a reusable buffer |
| `full` | Fresh buffer and root, verified `load_cache`, then release the buffer |

JSON lines report Linux `schedstat` CPU seconds per logical GiB, run queue
delay and read counters. Compare medians across three rotated trials. The
probes overlap; adding or subtracting them gives only an estimate. Small
open-only samples are especially sensitive to shared host load. `full`
excludes cache insertion, eviction, peer handling and network I/O. Use
`turnover.py` to check effects on actual uploads.
