# Browser refresh cost at 10,000 transfers

Run from a disposable checkout with the same Playwright and Chromium packages
as the web tests. This builds `build/index.html`. The probe prints four JSON
lines and writes no fixtures. It needs no daemon, credentials or network.

```sh
dogrun --no-cache --packages nodejs,playwright-browsers,playwright-driver -- bash -euo pipefail -c '
  paths=(/nix/store/*-playwright-core-*)
  [[ ${#paths[@]} == 1 && -d ${paths[0]} ]]
  export PLAYWRIGHT_PATH="${paths[0]}"
  node web/build.cjs
  timeout 90 node bench/web-refresh.cjs
'
```

## What a refresh measures

Each case opens the built app in a fresh offline Chromium context at
1280 × 800. Playwright serves the HTML from memory. An in-page fetch stub
returns precomputed JSON for one full snapshot and successive deltas.
The app runs its actual poll, JSON parsing, validation, history, list and
inspector code. The probe cancels the next timer after each poll.

The session has 10,000 single-file seeds in a deterministic permutation of
numeric titles. The list is scrolled halfway down with Activity open. The
quiet case focuses the selected row. The changing case focuses the empty
search input and replaces ten rows, including the selected one, with new
upload counters and rates. Both cases run in daemon order and title order.
After 60 warm-up deltas, the probe runs 30 refreshes paced by animation
frames. Each snapshot advances synthetic time by one second.

- `median_ms` and `p95_ms` measure elapsed time from invoking the poll
  through a layout read. They exclude the wait for the next frame and do
  not measure when pixels reach the display.
- `cpu_ms` is the change in Chromium's DevTools `ThreadTime` divided by 30.
  It includes renderer main-thread work between polls, including frame
  processing. It excludes other threads and processes, such as GPU work.
- `mean_ms` gives average elapsed time in selected app functions. The
  ordering step is `libraryRows` or, on the baseline, `visible`. The
  functions cover only part of the refresh. Timing hooks add some overhead.

The probe fails if it loses focus, scroll position, selection, running
totals, history coverage or visible rate updates. After timing, it renames
and pauses a row, filters and searches, changes sort direction and checks
keyboard navigation across another refresh.

## Local comparison

Chromium 156.0.8078.4 on Linux, baseline tree
`b4e44ce13e2bb9f312fe935753b8056650a8535e` with the same probe versus the
list changes in `web/components.js` and `web/actions.js`. Each cell is
the median of six runs per version, in milliseconds per refresh. Runs were
sequential, alternating which version ran first in each pair.

| Order | Rows replaced | Elapsed median, before → after | Main-thread CPU, before → after |
| --- | ---: | ---: | ---: |
| Daemon | 0 | 6.33 → 3.15 | 6.73 → 3.46 |
| Daemon | 10 | 7.78 → 7.93 | 8.54 → 8.76 |
| Title | 0 | 22.90 → 5.60 | 23.15 → 5.47 |
| Title | 10 | 25.38 → 7.53 | 25.95 → 8.32 |

For quiet title-sorted refreshes, the ordering step fell from 19.62 to
0.78 ms. The client reuses sorted indices when the full library is visible
and every name still matches. Search, filters, renames, direction changes
and full snapshots take the ordinary sort path. The virtual window skips
markup for unchanged rows; in quiet daemon order its time fell from 1.59
to 0.08 ms. Counting filter badges in one pass took 0.45 ms in that case,
down from 1.71 ms.

There was no clear overall gain for changing rows in daemon order. Run
medians ranged from 5.35 to 10.50 ms before and 6.10 to 11.70 ms after.
A visible replacement still triggers a window patch. Host load, CPU speed
and browser version affect these timings. This synthetic workload excludes
transport and daemon work, uses accelerated polling and keeps the selected
transfer visible. Use it for paired comparisons, not a latency threshold.
