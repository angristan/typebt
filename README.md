<h1 align="center"><img src="web/ribbon.svg" width="56" height="56" alt="" align="absmiddle">TypeBT</h1>

<p align="center">
  A BitTorrent client with its own engine written in <a href="https://github.com/anomalyco/blood">Blood</a>.<br>
  <a href="docs/getting-started.md">Quick start</a> ·
  <a href="desktop/README.md">Desktop</a> ·
  <a href="#seeding-comparison">Benchmarks</a>
</p>

**Loopback only.** This build connects to `127.0.0.1` and `::1`. [Try a local transfer](docs/getting-started.md#try-a-transfer) with generated files.

<picture>
  <source media="(max-width: 560px) and (prefers-color-scheme: dark)" srcset="docs/images/web-mobile-dark.png">
  <source media="(max-width: 560px)" srcset="docs/images/web-mobile-light.png">
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/web-dark.png">
  <img src="docs/images/web-light.png" alt="TypeBT is downloading Iceland elevation tiles at 7.5 MiB/s and uploading at 5.0 MiB/s. Five charts show peer activity over the last minute.">
</picture>

*[Web UI](docs/getting-started.md#control-a-library) with sample data. At 73.4% complete, the selected transfer is already sharing verified pieces.*

## Seeding comparison

The same receiver requested a 64 MiB file twice from each client, using a
fresh TCP connection for each pass. It checked every byte after timing.
These are median upload rates from [12 trials per client](bench/receiver.md#saturated-64-mib-image)
on one Linux host, over loopback with a warm OS cache.

| Upload (MiB/s) | First | Repeat |
| :--- | ---: | ---: |
| TypeBT | 717.0 | 3879.8 |
| qBittorrent | 586.5 | 565.3 |
| Trans&shy;mission | 136.7 | 137.0 |

*TypeBT [a75631d](https://github.com/angristan/typebt/commit/a75631d52ab98140232c6b58b3dbbb74cbc6624c) · qBittorrent 5.3.1 with libtorrent 2.1.3 · Transmission 4.1.4*

TypeBT kept the whole file in its 128 MiB piece pool and served the second
pass from memory. Median logical reads on that pass were **0 B** for TypeBT
and **64 MiB** each for qBittorrent and Transmission. The Linux counter
(`rchar`) includes cached reads and can miss memory-mapped access. This test
cannot tell us how much data came from disk or predict internet speeds.

<details>
<summary>At 64 MiB/s, Transmission used the least CPU and memory</summary>

This [separate test](bench/scorecard.md#one-receiver-on-warm-ipv4-tcp) used an
earlier TypeBT build and a Python receiver. Each sender transferred 64 MiB
at the same target rate. The table shows medians of three trials. Final
proportional set size (PSS) counts private memory plus a fraction of each
page shared with other processes.

| Client | CPU s/GiB | PSS (KiB) |
| :--- | ---: | ---: |
| TypeBT | 2.07 | 66,781 |
| qBittorrent | 2.39 | 32,563 |
| Trans&shy;mission | 1.15 | 9,342 |

</details>

## Running a library

The `typebtd` daemon keeps transfers running when you close the web UI or
[native desktop app](desktop/README.md). The `typebt` CLI can control the
same daemon or run a transfer on its own.

- **Diagnose an idle seed.** [Inspect the last minute](docs/control.md#why-is-the-upload-idle)
  of peer interest, requests and throughput. See whether a peer is waiting
  for a slot, a disk read or the next block under a speed limit.
- **Choose what to download.** [Select files and priorities](docs/getting-started.md#choose-files-and-download-order)
  in v1, v2 and hybrid torrents. TypeBT verifies whole pieces, including those
  shared by two files.
- **Check a large collection.** [Preview saved torrents](docs/preview.md)
  without importing them. Track storage reads, cache hits and tracker health
  through [Prometheus](docs/control.md#prometheus).

With [10,000 idle seeds](bench/scorecard.md#sparse-images-with-tracker-ids)
announcing to a local HTTP tracker for 30 minutes, the daemon averaged
**0.43% of one CPU core**. Compared with an empty session, its final
proportional set size grew by **3.10 MiB per 1,000 seeds**.

[Control API](docs/control.md) · [Protocol support and interoperability](docs/compatibility.md) · [Full benchmark results](bench/scorecard.md)
