# Development scorecard

The loopback tests establish correctness and expose costs to investigate.
TypeBT still misses the proposed warm throughput target. Transmission used
less CPU at the matched rate. No cold-device, VPN or production-network
result is available.

## One receiver on warm IPv4 TCP

These are medians of **three** verified trials per sender on a shared Linux
host. Each process started with a fresh profile or state directory. The
Python receiver checked every block and compared the whole result with a
deterministic SHAKE-256 image. Each run used 1 MiB pieces, 16 KiB requests
and a 32-request pipeline. The OS had the data cached. The clock started
with the first request, after connection, verification and unchoke.

| Sender | Uncapped, 128 MiB (MiB/s) | CPU at 64 MiB/s (s/GiB) | Final PSS at 64 MiB/s (KiB) |
| --- | ---: | ---: | ---: |
| TypeBT | 369.3 | 2.07 | 66,781 |
| qBittorrent 5.3.1 / libtorrent 2.1.3 | 292.2 | 2.39 | 32,563 |
| Transmission 4.1.4 | 181.2 | 1.15 | 9,342 |
| Python, preloaded and framed | 994.8 | 1.55 | 82,772 |
| Unframed TCP, preloaded | 2,526.4 | — | — |

The matched test transferred 64 MiB; all twelve trials stayed within 2%
of the target. CPU comes from Linux `schedstat`. Transmission took about
ten seconds to reach the first unchoke in this setup, outside the transfer
window. TypeBT retains verified whole pieces and rereads them on a cache
miss. Its median saturated rate here was about 15% of the bulk TCP control;
the proposed target is 95%. The controls help locate costs. They do not
perform the same storage and integrity work as a torrent client.

The same release executable served these request patterns. The logical
read ratio is process `rchar` divided by verified payload. This includes
incidental reads and can miss memory-mapped access. Physical reads are
unknown.

| Pattern | Working set | Piece | TypeBT reads / payload |
| --- | ---: | ---: | ---: |
| Sequential, uncapped | 128 MiB | 1 MiB | 1.000× |
| Striped, uncapped | 33 MiB | 256 KiB | 1.000× |
| Random, 64 MiB/s | 144 MiB | 64 KiB | 1.335× |

The random working set exceeded the 128 MiB pool. Each block was requested
once, so eviction and later requests for other blocks of the same piece
can cause redundant reads. The sequential test meets the **logical** target
of 1.05× on warm data. A cold trial with independent device counters is
still required for the proposed 1.15× device limit.

[Method and counter limitations](README.md). Blood 0.0.28 `--release`,
Clang/LLD 21.1.8, Python 3.14.10. The executable SHA-256 for this series
was `6df4ad5170972816cd9ce73c0a70e0bfad7c036334beab2372b3dc076fed4908`.
Newer builds can produce different results. A few trials on a shared host
cannot establish a ranking.

```sh
dogrun --no-cache --packages python3,qbittorrent-nox,transmission_4 -- \
  python3 -I -B bench/seed.py build/typebt --references --mib 128 --repeat 3
dogrun --no-cache --packages python3,qbittorrent-nox,transmission_4 -- \
  python3 -I -B bench/seed.py build/typebt --references --mib 64 --rate 64 --repeat 3
dogrun --no-cache --packages python3 -- python3 -I -B bench/seed.py \
  build/typebt --mib 33 --piece-kib 256 --order striped --repeat 3
dogrun --no-cache --packages python3 -- python3 -I -B bench/seed.py \
  build/typebt --mib 144 --piece-kib 64 --order random --rate 64 --repeat 3
```

## Interrupted checks

A [restart trial](resume.py) used a generated 1 GiB sparse file, 1 MiB
pieces and one v1 seed. The first trusted check was killed after the first
durable save. The driver read the saved bitmap **after** the process exited.
It counted 64 pieces. The last observation before the kill showed 68
complete pieces. The next launch read 960 MiB and completed the check.

| Phase | Payload read | Reused | Elapsed including polling |
| --- | ---: | ---: | ---: |
| Strict launch | 1,024 MiB | 0 | 620 ms |
| Restart after interruption | 960 MiB | 64 MiB | 588 ms |
| Trusted restart after completion | 0 | 1,024 MiB | 5.2 ms |
| Explicit recheck | 1,024 MiB | 0 | 626 ms |

The warm restart reported 23,924 process `rchar` bytes. Every phase
reported zero physical `read_bytes`; sparse holes make this a test of
work retained, with no evidence about device throughput. Times describe
one trial. The daemon SHA-256 was
`1d08f9a695326714e49a837ef48cef4644a6dcf019ab6459060bfc6ed22039db`.
See the [trust requirements](../docs/control.md#seed-checkpoints) before
using this mode.

```sh
dogrun --no-cache --packages python3 -- python3 -I -B bench/resume.py \
  build/typebtd --mib 1024 --piece-kib 1024
```

## Library scale

A [dense pilot](library.md) verified 10,000 synthetic 32 KiB seeds, each
with 1,024 digests, in 54.4 seconds. The daemon used 22,443 KiB PSS before
the first snapshot and 29,120 KiB afterward. The snapshot returned all
rows (6,830,073 bytes) in 20 ms. Idle CPU was 0.072% of one core over five
seconds. Small files and a short idle sample leave the full 30-minute,
tracker-enabled 1 GiB image profile unproven.

```sh
dogrun --no-cache --packages python3 -- python3 -I -B bench/library.py \
  build/typebtd --dense --counts 10000 --idle 5 --cli build/typebt
```
