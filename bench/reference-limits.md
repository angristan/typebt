# Paced qBittorrent transfers

Run from the checkout root with a release CLI and private Dogrun loopback:

```sh
dogrun --no-cache --packages python3,qbittorrent-nox -- \
  python3 -I -B tests/reference_limits.py build/typebt
```

TypeBT dials qBittorrent as downloader and seed, setting only the relevant
limit to 128 KiB/s. A TCP relay or the clean µTP observer checks the seed's
handshake and all 229,383 payload bytes. After shutdown the test compares
the three files to the fixture and requires a fresh qBittorrent profile
to announce zero bytes left to an empty local tracker.

The clock runs from the first complete PIECE to the last. The test repeats
the check over the final eight of 15 blocks so setup or a slow first block
cannot satisfy both checks. Each window must take at least
`(payload bytes - 2 × 16384) / (1024 × KiB/s)` seconds, allowing one block of
credit and one for delivery lag. The seven-byte block can arrive out of order.

Three runs with qBittorrent 5.3.1 passed all 12 transfers and rechecks.
Full spans were 1.586–1.627 s; final windows took 0.750–0.876 s. In a
separate control, omitting the CLI limit flags tripped the first check in
all four cases (0.002–0.123 s). These are single-peer loopback observations.
Other delays can also lengthen a span. The test makes no minimum throughput
claim and does not measure protocol overhead, fairness or impaired paths.

## Minimum rate

Pass `--kib-s 1` for the slow version. Select one direction or transport
with `--mode seed|download` or `--transport tcp|utp`. Each transfer
needs about 3½ minutes. `scripts/offline --slow --reference` includes
all four slow cases, the default 128 KiB/s cases and the [TypeBT slot
rotation tests](../tests/slow_limits.py).

At 1 KiB/s all four transfers passed with qBittorrent 5.3.1. The complete
spans ranged from 208.008 to 208.009 seconds. The final eight blocks
took 96.007–96.048 seconds. The same three files passed the byte check
and a fresh recheck in every case. The CLI's SHA-256 was
`881549158cc620dfc235e85d5ccacefe19062f34d183ef06adda5bda4183ea10`.

With three separate TypeBT downloaders, the same upload rate initially
caused reconnects: the seed sent 114,688 bytes for 98,304 bytes of useful
payload. Rotating one slot among readers let all three finish two blocks
each in about 80 seconds on both transports. Five blocks per reader took
about 224 seconds. The seed reported exactly 98,304 and 245,760 payload
bytes respectively. This comparison checks application payload; protocol
overhead and µTP packet retransmissions can still increase wire traffic.
