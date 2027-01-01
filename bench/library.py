"""Measure restored TypeBT libraries in offline Dogrun; see library.md."""
import argparse
import hashlib
import http.client
import json
import os
import re
import select
import signal
import socket
import statistics
import struct
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from socketserver import BaseRequestHandler, TCPServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from lab import BLOCK, LEECH_ID, Wire, bencode, connect, parse_query
from tls_lab import certificates

PIECE = 16384
SIZE = 2 * PIECE
FILES = 128
MIB = 1 << 20
clock = time.monotonic


def check(condition, message):
    if not condition:
        raise AssertionError(message)


class Announcer(BaseRequestHandler):
    def handle(self):
        try:
            self.request.settimeout(1)
            with self.request.makefile("rb") as stream:
                line = stream.readline(4096)
                check(line.startswith(b"GET /announce?") and
                      line.endswith((b" HTTP/1.0\r\n", b" HTTP/1.1\r\n")),
                      "unexpected announce request")
                remaining = 4096
                while remaining > 0:
                    header = stream.readline(remaining)
                    if header == b"\r\n":
                        break
                    check(header, "missing headers")
                    remaining -= len(header)
                check(remaining > 0, "oversize headers")
            fields = parse_query(line.split(b"?", 1)[1].split(b" ", 1)[0].decode("ascii"))
            interval = self.server.record(fields)
            reply = {b"interval": interval, b"peers": b""}
            if self.server.tracker_ids and fields.get(b"event") == b"started":
                reply[b"tracker id"] = self.server.tag(fields[b"info_hash"])
            body = bencode(reply)
            self.request.sendall(b"HTTP/1.0 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
        except Exception:
            self.server.failed.set()  # Never log a request or its query string.


class Tracker(TCPServer):
    protocol = "http"
    request_queue_size = 64

    def __init__(self, tracker_ids):
        super().__init__(("127.0.0.1", 0), Announcer)
        self.url = f"{self.protocol}://127.0.0.1:{self.server_address[1]}/announce".encode()
        self.lock = threading.Lock()
        self.failed = threading.Event()
        self.expected = set()
        self.tracker_ids = tracker_ids
        self.sessions = {}
        self.confirmed = set()
        self.last = {}
        self.requests = {}
        self.total = 0
        self.late = 0
        self.closing = False

    @staticmethod
    def interval(key):
        return 60 + int.from_bytes(key[:4], "big") % 60

    @staticmethod
    def tag(key):
        return b"\x00&+=%\xff" + key

    def record(self, fields):
        key = fields[b"info_hash"]
        check(key in self.expected and len(fields[b"peer_id"]) == 20
              and 0 < int(fields[b"port"]) <= 65535 and fields[b"compact"] == b"1"
              and fields[b"uploaded"] == fields[b"downloaded"] == fields[b"left"] == b"0",
              "invalid seed announce")
        event = fields.get(b"event", b"")
        interval = self.interval(key)
        with self.lock:
            now = clock()
            if self.closing and event == b"stopped":
                return interval
            if self.tracker_ids:
                session = fields[b"peer_id"], fields.get(b"key", b"")
                check(re.fullmatch(rb"[0-9A-F]{8}", session[1]), "bad session key")
                if key in self.sessions:
                    check(self.sessions[key] == session and fields.get(b"trackerid") == self.tag(key),
                          "session or tracker ID changed")
                    self.confirmed.add(key)
                else:
                    check(b"trackerid" not in fields, "unexpected initial tracker ID")
                    self.sessions[key] = session
            if key in self.last:
                gap = now - self.last[key]
                check(event == b"" and gap >= interval - 0.1, "unexpected reannounce")
                self.late += int(gap > interval + 5)
            else:
                check(event == b"started", "missing started event")
            self.last[key] = now
            self.requests[key] = self.requests.get(key, 0) + 1
            self.total += 1
        return interval

    def counts(self):
        check(not self.failed.is_set(), "tracker rejected request or failed to reply")
        with self.lock:
            return len(self.last), self.total

    def report(self, start, end, initial):
        check(not self.failed.is_set(), "tracker failed during idle")
        with self.lock:
            unique, total = len(self.last), self.total
            repeated = sum(t >= start for t in self.last.values())
            overdue = sum(end - t > self.interval(k) + 5 for k, t in self.last.items())
            check(unique == len(self.expected) and not overdue and not self.late,
                  "missing or late tracker activity")
            confirmed = len(self.confirmed)
            if self.tracker_ids and end - start >= 125:
                check(repeated == confirmed == unique, "incomplete tracker ID coverage")
        return dict(protocol=self.protocol, started=unique, announces=total, idle_announces=total - initial,
                    idle_unique=repeated, all_reannounced=bool(unique and repeated == unique),
                    ids_confirmed=confirmed if self.tracker_ids else None,
                    id_coverage=("full" if unique and confirmed == repeated == unique else "partial")
                    if self.tracker_ids else None)


class HTTPSTracker(Tracker):
    protocol = "https"

    def __init__(self, tracker_ids, base):
        self.ca, self.context, _ = certificates(base)
        super().__init__(tracker_ids)
        # Match the daemon's exchange limit. Never handshake on the accept loop.
        self.workers = ThreadPoolExecutor(max_workers=16)
        self.connections = self.active = 0

    def process_request(self, request, address):
        with self.lock:
            self.connections += 1
            self.active += 1
        self.workers.submit(self.serve_tls, request, address)

    def serve_tls(self, request, address):
        try:
            with request:
                request.settimeout(3)
                # TLS 1.3 tickets can otherwise hold the small reply behind a delayed ACK.
                request.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                with self.context.wrap_socket(request, server_side=True) as tls:
                    self.finish_request(tls, address)
        except Exception:
            self.failed.set()
        finally:
            with self.lock:
                self.active -= 1

    def server_close(self):
        super().server_close()
        if hasattr(self, "workers"):
            self.workers.shutdown()


@contextmanager
def local_tracker(enabled, tracker_ids, https, base):
    if not enabled:
        yield None
        return
    with (HTTPSTracker(tracker_ids, base) if https else Tracker(tracker_ids)) as tracker:
        thread = threading.Thread(target=tracker.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield tracker
        finally:
            tracker.shutdown()
            thread.join()


def labels_for(key, profile):
    # The 40-character info hash and eight ASCII suffix bytes fill each slot.
    return [f"{key}-label-{i}" for i in range(8)] if profile == "max" else []


def fixture(state, root, count, many, images, tracker, labels):
    zero = hashlib.sha1(bytes(PIECE)).digest() if images else None
    state.mkdir(mode=0o700)
    root.mkdir()
    entries = []
    paths = [f"segment-{i:03d}-".ljust(156, "x") + ".bin" for i in range(FILES)]
    files = [{b"length": SIZE // FILES, b"path": [p.encode()]} for p in paths]
    for i in range(count):
        name = f"sample-{i:05d}.bin"
        prefix = hashlib.shake_256(b"typebt-library-v1:" + name.encode())
        if images:
            data = prefix.digest(4096)
            first = hashlib.sha1(data + bytes(PIECE - len(data))).digest()
            pieces = first + zero * (SIZE // PIECE - 1)
            path = root / name
            with path.open("xb") as output:
                output.write(data)
                output.truncate(SIZE)
            check(path.stat().st_blocks * 512 <= MIB, "sparse storage required")
        else:
            data = prefix.digest(SIZE)
            pieces = b"".join(hashlib.sha1(data[j:j + PIECE]).digest() for j in range(0, SIZE, PIECE))
        info = {b"name": name.encode(), b"piece length": PIECE, b"pieces": pieces}
        if many:
            info[b"files"] = files
        else:
            info[b"length"] = SIZE
            if not images:
                (root / name).write_bytes(data)
        meta = bencode({b"info": info, b"announce": tracker.url} if tracker else {b"info": info})
        digest = hashlib.sha256(meta).hexdigest()
        (state / (digest + ".torrent")).write_bytes(meta)
        entries.append(dict(id=hashlib.sha1(bencode(info)).hexdigest(), digest=digest,
                            root=str(root), mode="seed", connect="", announce=bool(tracker),
                            paused=many, publishing=False))
    manifest = dict(version=1, transfers=entries)
    if labels:
        manifest.update(version=7, limits=dict(upload_kib_s=0, download_kib_s=0))
        for entry in entries:
            entry["labels"] = labels_for(entry["id"], labels)
    (state / "session.json").write_text(json.dumps(manifest))
    ids = [entry["id"] for entry in entries]
    check(len(set(ids)) == count, "duplicate fixture ID")
    if tracker:
        tracker.expected = {bytes.fromhex(key) for key in ids}
    return ids


def get(state, route):
    return request(state, route)


def request(state, route, edit=None):
    key = (state / ("viewer-token" if edit is None else "token")).read_text().strip()
    method = "GET" if edit is None else "POST"
    headers = "" if edit is None else f"Content-Type: application/json\r\nContent-Length: {len(edit)}\r\n"
    wire = (f"{method} {route} HTTP/1.1\r\nHost: typebt\r\nAuthorization: Bearer {key}\r\n"
            f"{headers}Connection: close\r\n\r\n").encode() + (edit or b"")
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(10)
        start = clock()
        sock.connect(str(state / "control.sock"))
        sock.sendall(wire)
        with http.client.HTTPResponse(sock) as response:
            response.begin()
            length = int(response.getheader("Content-Length"))
            check(0 <= length <= 64 * MIB, "unexpected response size")
            body = response.read()
            elapsed = clock() - start
            check(len(body) == length, "incomplete response")
            return response.status, body, elapsed


def ready(state, count, many, tracker):
    seen = tracker.counts()[1] if tracker else 0
    status, body, _ = get(state, "/metrics")
    check(status == 200, "metrics unavailable")
    values = {}
    for line in body.decode().splitlines():
        if line.startswith("typebt_"):
            key, value = line.split()
            # Durations use decimal seconds. Keep byte counters exact.
            values[key] = Decimal(value)
    for field in ("uploaded_bytes_total", "downloaded_bytes_total", "requests_total",
                  'peers{direction="inbound"}', 'peers{direction="outbound"}'):
        check(values["typebt_" + field] == 0, "unexpected peer activity")
    states = {k: v for k, v in values.items() if k.startswith("typebt_transfers{")}
    check(sum(states.values()) == count and states['typebt_transfers{state="error"}'] == 0,
          "restored library count or verification failure")
    if tracker:
        check(values["typebt_tracker_failures_total"] == values["typebt_tracker_timeouts_total"] == 0,
              "daemon tracker failure")
        unique, total = tracker.counts()
        successes = values["typebt_tracker_success_total"]
        # Up to 16 simultaneous tracker exchanges can be awaiting a reply.
        check(seen - 16 <= successes <= total, "tracker and daemon counts disagree")
        if unique != count or successes < count:
            return False
    target = "paused" if many else "seeding"
    if states[f'typebt_transfers{{state="{target}"}}'] != count:
        return False
    check(values["typebt_read_bytes_total"] == (0 if many else SIZE * count),
          "unexpected logical verification bytes")
    return True


def pss(pid):
    with (Path(os.sep, "proc", str(pid)) / "smaps_rollup").open() as rollup:
        for line in rollup:
            if line.startswith("Pss:"):
                return int(line.split()[1])
    raise ValueError("PSS unavailable")


def cpu(pid):
    # The daemon is single-threaded today. Sum live threads for schedstat.
    tasks = Path(os.sep, "proc", str(pid), "task")
    runtime = sum(int(p.read_text().split()[0]) for p in tasks.glob("*/schedstat"))
    check(runtime > 0, "daemon scheduler counters unavailable")
    return runtime


def idle(proc, seconds, tracker=None):
    pid = proc.pid
    fd_path = Path(os.sep, "proc", str(pid), "fd")
    samples = []
    initial = tracker.counts()[1] if tracker else 0
    if isinstance(tracker, HTTPSTracker):
        with tracker.lock:
            connections, active = tracker.connections, tracker.active
    before = cpu(pid)
    start = clock()
    for at in [*range(0, seconds, 60), seconds]:
        delay = start + at - clock()
        if delay > 0:
            try:
                proc.wait(timeout=delay)
            except subprocess.TimeoutExpired:
                pass
            else:
                raise AssertionError("daemon exited during idle")
        elapsed = clock() - start
        delta = cpu(pid) - before
        sample = dict(seconds=elapsed, cpu_ns=delta, pss_kib=pss(pid),
                      fds=len(list(fd_path.iterdir())))
        if tracker:
            sample["announces"] = tracker.counts()[1] - initial
        samples.append(sample)
    result = dict(sample, core_pct=delta / 1e7 / elapsed, samples=samples)
    if tracker:
        if isinstance(tracker, HTTPSTracker):
            with tracker.lock:
                accepted = tracker.connections - connections
        result["tracker"] = tracker.report(start, start + elapsed, initial)
        if isinstance(tracker, HTTPSTracker):
            result["tracker"].update(tls_active_at_start=active, tls_accepted=accepted)
    return result


def verify(data, ids, many, announce, uploads=None):
    rows = data["transfers"]
    check(data["read_only"] and len(rows) == len(ids), "wrong snapshot scope or count")
    for row, expected in zip(rows, ids):
        check(row["id"] == expected and row["size"] == SIZE and row["pieces"] == SIZE // PIECE,
              "snapshot identity or geometry mismatch")
        check(row["state"] == ("paused" if many else "seeding")
              and row["verified_bytes"] == (0 if many else SIZE)
              and row["verified_pieces"] == (0 if many else SIZE // PIECE),
              "unexpected verification state")
        if announce:
            check(row["tracker_success"] > 0 and row["tracker_failure"] == 0,
                  "unhealthy tracker in snapshot")
        check(row["file_count"] == (FILES if many else 1) and row["peers"] == row["downloaded"] == 0
              and row["uploaded"] == (uploads[expected] if uploads else 0),
              "unexpected file count or peer activity")
        if uploads:
            check(row["requests"] == 1 and row["up_rate"] == row["down_rate"] == 0
                  and row["seed_read_bytes"] == PIECE
                  and all(type(row["io"][k]) is int for k in AGES), "wrong post-upload state")
            check(row["reason"] == reason(row["io"]["request_age_ms"]), "wrong last-request age")
    return dict(rows=len(rows), first_id=rows[0]["id"] if rows else None,
                last_id=rows[-1]["id"] if rows else None)


def snapshot(pid, state, ids, many, announce):
    status, body, elapsed = get(state, "/v1/snapshot")
    result = dict(status=status, bytes=len(body), seconds=elapsed, pss_kib=pss(pid))
    if status == 200:
        result.update(verify(json.loads(body), ids, many, announce))
    else:
        check(many and status == 503 and json.loads(body).get("error") == "Snapshot size limit exceeded.",
              "unexpected snapshot failure")
        result["size_limit"] = True
        # The library is still addressable even when the full view fails.
        for key in (ids[0], ids[-1]):
            code, page, _ = get(state, f"/v1/transfers/{key}/files?offset=0")
            check(code == 200 and json.loads(page)["file_count"] == FILES, "file page unavailable")
        result.update(first_id=ids[0], last_id=ids[-1], id_source="file pages")
    return result


AGES = ("request_age_ms", "upload_age_ms", "read_age_ms")


def reason(ms):
    for divisor, unit in ((86400000, "d"), (3600000, "h"), (60000, "min"), (1000, "s")):
        if ms >= divisor:
            return f"No connected peers. Demand is unknown. Last upload request {ms // divisor} {unit} ago."
    raise AssertionError("upload still active")


def serve_all(state, uploads):
    """Request and verify a single real block from each default fixture."""
    status, body, _ = get(state, "/v1/snapshot")
    check(status == 200, "missing listener")
    port = json.loads(body)["transfers"][0]["listen_port"]
    start = clock()
    for i, (key, length) in enumerate(uploads.items()):
        prefix = hashlib.shake_256(f"typebt-library-v1:sample-{i:05d}.bin".encode()).digest(length)
        with connect(port) as sock:
            wire = Wire(sock)
            wire.handshake(bytes.fromhex(key), LEECH_ID, True)
            check(wire.receive() == b"\x05\xc0", "incomplete seed")
            wire.message(b"\x02")
            check(wire.receive() == b"\x01", "missing unchoke")
            wire.message(struct.pack("!BIII", 6, 0, 0, length))
            check(wire.receive() == b"\x07" + bytes(8) + prefix, "wrong upload")
    return dict(seconds=clock() - start, bytes=sum(uploads.values()))


def check_history(pid, state, uploads, ready_at, started, expired):
    """Reconcile lifetime counters with a retained or fully expired upload burst."""
    status, body, _ = get(state, "/v1/snapshot")
    check(status == 200, "post-upload snapshot unavailable")
    data = json.loads(body)
    check(data["activity_history"] is True, "no history capability")
    verify(data, uploads.keys(), False, False, uploads)
    status, body, _ = get(state, "/metrics")
    check(status == 200, "post-upload counters unavailable")
    metrics = dict(line.split() for line in body.decode().splitlines() if line.startswith("typebt_"))
    total = sum(uploads.values())
    check(int(metrics["typebt_requests_total"]) == len(uploads)
          and int(metrics["typebt_uploaded_bytes_total"]) == total
          and int(metrics["typebt_downloaded_bytes_total"]) == 0
          and int(metrics["typebt_seed_read_bytes_total"]) == PIECE * len(uploads),
          "aggregate request or payload mismatch")
    retained = int(metrics["typebt_history_traffic_intervals"])
    frames = int(metrics["typebt_history_frames"])
    check(1 <= frames <= 60, "history frame count outside bounds")
    intervals = 0
    sizes, latencies, counts = [], [], []
    before = cpu(pid)
    start = clock()
    for row in data["transfers"]:
        length = uploads[row["id"]]
        # A retained interval starts at the preceding frame, even if that
        # frame expired during the sweep. Allow for millisecond truncation.
        coverage = min(60000, int((clock() - ready_at) * 1000))
        status, body, elapsed = get(state, f"/v1/transfers/{row['id']}/history")
        check(status == 200 and len(body) <= 65536, "history unavailable or over budget")
        history = json.loads(body)
        check(history["id"] == row["id"] and history["action_version"] == row["action_version"],
              "wrong generation")
        samples = history["samples"]
        check(2 <= len(samples) <= 60 and samples[0]["age_ms"] + samples[0]["elapsed_ms"] >= coverage,
              "incomplete or oversized history")
        latest = samples[-1]
        check(latest["age_ms"] < 2000 and latest["requests"] == latest["uploaded"] == 0
              and latest["peers"] == latest["pending"] == latest["reads"] == 0,
              "missing recent quiet interval")
        previous = None
        requests = uploaded = 0
        for sample in samples:
            age, window = sample["age_ms"], sample["elapsed_ms"]
            check(0 <= age < 60000 and window > 0, "invalid observation time")
            if previous is not None:
                check(previous - age == window >= 1000, "missing or overlapping interval")
            previous = age
            check(0 <= sample["requests"] <= 1 and 0 <= sample["uploaded"] <= length
                  and sample["up_rate"] == sample["uploaded"] * 1000 // window
                  and sample["downloaded"] == sample["down_rate"] == 0, "invalid activity")
            requests += sample["requests"]
            uploaded += sample["uploaded"]
            intervals += bool(sample["requests"] or sample["uploaded"])
        if expired:
            check(requests == uploaded == 0, "expired traffic still visible")
            check(all(s["peers"] == s["pending"] == s["reads"] == 0 for s in samples),
                  "expired peer or read still visible")
        else:
            check(clock() - started < 60, "history expired during measurement")
            check(requests == 1 and uploaded == length, "missing or repeated traffic")
        sizes.append(len(body))
        latencies.append(elapsed)
        counts.append(len(samples))
    seconds = clock() - start
    runtime = cpu(pid) - before
    check(intervals == retained, "retained interval count disagrees with histories")
    latencies.sort()
    return dict(transfers=len(uploads), requests=0 if expired else len(uploads),
                bytes=0 if expired else total, intervals=intervals,
                frames_before=frames, min_samples=min(counts), max_samples=max(counts),
                median_bytes=statistics.median(sizes), p50_s=statistics.median(latencies),
                p99_s=latencies[(len(uploads) * 99 - 1) // 100], max_s=latencies[-1],
                cpu_s=runtime / 1e9, seconds=seconds)


def advance(rows, elapsed, replacements):
    """The only changing fields after serving are idle ages and the reason."""
    for row in rows:
        for field in AGES:
            row["io"][field] += elapsed
        text = reason(row["io"]["request_age_ms"])
        if text != row["reason"]:
            check(row["id"] in replacements, "missing reason change")
            row["reason"] = text


def refresh(pid, state, ids, many, announce, pairs, uploads=None):
    """Interleave a full reader and an incremental reader in the same process."""
    status, body, _ = get(state, "/v1/snapshot")
    check(status == 200, "initial snapshot failure")
    seed = json.loads(body)
    verify(seed, ids, many, announce, uploads)
    cursor, sequence = seed["cursor"], seed["sequence"]
    expected = {key: i for i, key in enumerate(ids)}
    rows = seed["transfers"]
    trials = {"full": [], "delta": []}
    for pair in range(pairs):
        for mode in (("delta", "full") if pair % 2 else ("full", "delta")):
            path = "/v1/snapshot" + (f"?since={cursor}" if mode == "delta" else "")
            before = cpu(pid)
            status, body, elapsed = get(state, path)
            runtime = cpu(pid) - before
            check(status == 200, "refresh failed")
            data = json.loads(body)
            check(data["read_only"] and data["transfer_count"] == len(ids)
                  and data["sequence"] > sequence and data["cursor"] != cursor,
                  "invalid snapshot revision")
            sequence = data["sequence"]
            updates = data["transfers"]
            if mode == "full":
                check("base_cursor" not in data and "elapsed_ms" not in data, "expected full snapshot")
                verify(data, ids, many, announce, uploads)
                if uploads:
                    gap = updates[0]["io"]["request_age_ms"] - rows[0]["io"]["request_age_ms"]
                    check(gap >= 0 and all(row["io"][k] + gap == update["io"][k]
                                           for row, update in zip(rows, updates) for k in AGES),
                          "inconsistent full and incremental event ages")
                elif not announce:
                    check(rows == updates, "quiet library changed")
            else:
                check(data["base_cursor"] == cursor, "incremental reader lost its place")
                check(type(data["elapsed_ms"]) is int and data["elapsed_ms"] >= 0, "bad interval")
                check(announce or uploads or not updates, "unexpected quiet update")
                if uploads:
                    advance(rows, data["elapsed_ms"], {row["id"] for row in updates})
                seen = set()
                for row in updates:
                    key = row["id"]
                    check(key in expected and key not in seen, "wrong replacement")
                    seen.add(key)
                    pos = expected[key]
                    if uploads:
                        check(row == rows[pos], "unexpected post-upload change")
                    check(row["tracker_success"] >= rows[pos]["tracker_success"], "announce count fell")
                    rows[pos] = row
                cursor = data["cursor"]
            trials[mode].append(dict(seconds=elapsed, bytes=len(body), rows=len(updates), cpu_ns=runtime))
    verify(seed, ids, many, announce, uploads)
    return {mode: dict(median={k: statistics.median(r[k] for r in results) for k in results[0]},
                       samples=results) for mode, results in trials.items()}


def audit_labels(pid, state, ids, profile):
    """Time one synchronous save after quiet measurements, then check both readers."""
    manifest = state / "session.json"
    initial_bytes = manifest.stat().st_size
    status, body, _ = get(state, "/v1/snapshot")
    check(status == 200, "label snapshot unavailable")
    seed = json.loads(body)
    verify(seed, ids, False, False)
    rows = seed["transfers"]
    check(seed["transfer_labels"] and all(row["labels"] == labels_for(key, profile)
                                          for row, key in zip(rows, ids)), "incorrect restored labels")

    key = ids[-1]
    version = rows[-1]["action_version"]
    labels = labels_for(key, "max")
    if profile == "max":
        labels[-1] = key + "-label-8"
    edit = json.dumps(dict(version=version, labels=labels)).encode()
    before = cpu(pid)
    status, body, elapsed = request(state, f"/v1/transfers/{key}/labels", edit)
    runtime = cpu(pid) - before
    check(status == 200 and json.loads(body) == {"ok": True}, "label edit failed")
    result = dict(profile=profile, restored_rows=len(rows), restored_labels=sum(len(r["labels"]) for r in rows),
                  manifest_bytes=initial_bytes, edit=dict(seconds=elapsed, bytes=len(body), cpu_ns=runtime))

    cursor = seed["cursor"]
    for mode, suffix in (("delta", f"?since={cursor}"), ("full", "")):
        status, body, elapsed = get(state, "/v1/snapshot" + suffix)
        check(status == 200, "post-edit snapshot unavailable")
        data = json.loads(body)
        updates = data["transfers"]
        check(data["read_only"] and data["transfer_labels"] and data["transfer_count"] == len(ids),
              "wrong post-edit scope")
        if mode == "delta":
            check(data["base_cursor"] == cursor and len(updates) == 1 and updates[0]["id"] == key
                  and updates[0]["labels"] == labels and updates[0]["action_version"] != version,
                  "incorrect label replacement")
            rows[-1] = updates[0]
        else:
            verify(data, ids, False, False)
            check("base_cursor" not in data and updates == rows, "label readers disagree")
        result[mode] = dict(seconds=elapsed, bytes=len(body), rows=len(updates))

    saved = manifest.read_bytes()
    data = json.loads(saved)
    entries = data["transfers"]
    check(data["version"] == 7 and len(entries) == len(rows)
          and all(entry["id"] == row["id"] and entry.get("labels", []) == row["labels"]
                  for entry, row in zip(entries, rows)), "incorrect persisted labels")
    result.update(saved_bytes=len(saved), saved_rows=len(entries),
                  saved_labels=sum(len(entry.get("labels", [])) for entry in entries))
    return result


def measure(proc, start, state, ids, many, options, tracker, seconds):
    check(select.select([proc.stdout], [], [], options.deadline)[0], "startup deadline")
    check(proc.stdout.readline().startswith(b"control http://127.0.0.1:"), "startup failed")
    listening = clock()
    while not ready(state, len(ids), many, tracker):
        time.sleep(1 if options.images and len(ids) > 10 else 0.05)
    checked = clock()
    signal.alarm(seconds + 90)
    result = dict(logical_bytes=0 if many else SIZE * len(ids),
                  listen_s=listening - start, check_wait_s=checked - listening,
                  ready_s=checked - start, ready_cpu_s=cpu(proc.pid) / 1e9,
                  ready_pss_kib=pss(proc.pid),
                  before=idle(proc, seconds, tracker))
    result["snapshots"] = [snapshot(proc.pid, state, ids, many, bool(tracker)) for _ in range(2)]
    result["after"] = idle(proc, min(seconds, 5), tracker)
    if tracker:
        with tracker.lock:
            required = tracker.requests.copy()
    if options.refresh and result["snapshots"][-1]["status"] == 200:
        signal.alarm(90 + 5 * options.refresh)
        result["refresh"] = refresh(proc.pid, state, ids, many, bool(tracker), options.refresh)
    check(ready(state, len(ids), many, tracker), "library changed")
    if options.cli and result["snapshots"][-1]["status"] == 200:
        start = clock()
        cmd = [options.cli, "status", "--json", "--viewer", "--state", state]
        cli = subprocess.run(cmd, cwd=state.parent, capture_output=True, timeout=15)
        elapsed = clock() - start
        check(cli.returncode == 0, "CLI status failed")
        result["cli"] = dict(seconds=elapsed, bytes=len(cli.stdout),
                             **verify(json.loads(cli.stdout), ids, many, bool(tracker)))
    if tracker:
        # The timed snapshots already require one success per seed. With
        # repeats, a later success on another seed could mask a pending reply
        # in aggregate metrics. Reconcile each seed outside all timed reads.
        if any(n > 1 for n in required.values()):
            until = clock() + 5
            while True:
                status, body, _ = get(state, "/v1/snapshot")
                check(status == 200, "tracker snapshot unavailable")
                data = json.loads(body)
                verify(data, ids, many, True)
                if all(row["tracker_success"] >= required[bytes.fromhex(row["id"])]
                       for row in data["transfers"]):
                    break
                check(clock() < until, "incomplete tracker responses")
                time.sleep(0.05)
            check(ready(state, len(ids), many, tracker), "library changed")
        result["confirmed_responses"] = sum(required.values())
    if options.labels and ids:
        result["labels"] = audit_labels(proc.pid, state, ids, options.labels)
    if options.after_upload and ids:
        signal.alarm(options.deadline + options.after_upload + 5 * options.refresh)
        uploads = {key: BLOCK - i if options.history else BLOCK for i, key in enumerate(ids)}
        started = clock()
        result["uploads"] = serve_all(state, uploads)
        result["cooldown"] = idle(proc, options.after_upload, None)
        if options.history:
            result["history"] = check_history(proc.pid, state, uploads, checked, started,
                                              expired=options.after_upload >= 65)
        result["post_refresh"] = refresh(proc.pid, state, ids, False, False, options.refresh, uploads)
    return result


def timeout(*_):
    raise TimeoutError("case deadline")


def trial(options, count, many):
    seconds = options.idle if count else min(options.idle, 5)
    with (tempfile.TemporaryDirectory(dir=Path(os.sep, "tmp")) as tmp,
          local_tracker(options.announce and not many, options.tracker_ids, options.https, Path(tmp)) as tracker):
        base = Path(tmp)
        state, root = base / "state", base / "data"
        signal.alarm(options.deadline)
        try:
            ids = fixture(state, root, count, many, options.images, tracker, options.labels)
            command = [options.binary, "--state", state, "--allow-root", root, "--metrics"]
            env = None
            if isinstance(tracker, HTTPSTracker):
                env = dict(os.environ, SSL_CERT_FILE=str(tracker.ca))
            start = clock()
            with subprocess.Popen(command, cwd=base, env=env, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
                try:
                    result = measure(proc, start, state, ids, many, options, tracker, seconds)
                finally:
                    signal.alarm(0)
                    if tracker:
                        tracker.closing = True
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                        raise
                check(proc.returncode == 0, "abnormal daemon exit")
            if options.images:
                result["allocated_payload_bytes"] = sum(p.stat().st_blocks * 512 for p in root.iterdir())
            return result
        finally:
            signal.alarm(0)


def main():
    global PIECE, SIZE
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--cli", type=Path)
    profile = parser.add_mutually_exclusive_group()
    profile.add_argument("--dense", action="store_true", help="1,024 digests per 32 KiB payload")
    profile.add_argument("--images", action="store_true", help="sparse 1 GiB seeds, 1 MiB pieces")
    profile.add_argument("--labels", choices=("empty", "max"),
                         help="audit one persisted label edit after idle with empty or eight 48-byte labels per seed")
    parser.add_argument("--announce", action="store_true", help="use a private loopback tracker")
    parser.add_argument("--https", action="store_true", help="use TLS for the loopback tracker")
    parser.add_argument("--tracker-ids", action="store_true",
                        help="check regular announces for stable keys and tracker IDs; use --idle 125 for full coverage")
    parser.add_argument("--counts", nargs="+", type=int)
    parser.add_argument("--idle", type=int, default=5, help="pre-snapshot seconds per populated case")
    parser.add_argument("--refresh", type=int, default=0, help="paired full and incremental reads after idle")
    parser.add_argument("--after-upload", type=int, metavar="SECONDS",
                        help="also measure refreshes this long after serving one block per seed")
    parser.add_argument("--history", action="store_true",
                        help="check every seed's history before or after uploads expire")
    parser.add_argument("--deadline", type=int, help="fixture and readiness deadline per case (seconds)")
    parser.add_argument("--many", nargs="+", type=int, default=[])
    options = parser.parse_args()
    if not 0 <= options.refresh <= 64:
        parser.error("--refresh expects 0..64 pairs")
    if options.after_upload is not None and (not 3 <= options.after_upload <= 180 or not options.refresh
                                              or options.many or options.images or options.dense or options.announce):
        parser.error("--after-upload needs 3..180 seconds, --refresh and small seeds with discovery off")
    if options.images:
        if options.many or not options.counts:
            parser.error("--images requires explicit --counts and excludes --many")
        SIZE, PIECE = 1 << 30, MIB
    elif options.dense:
        PIECE = 32
    if options.counts is None:
        options.counts = [1000, 10000]
    if options.labels and (options.many or options.announce or options.after_upload or not any(options.counts)):
        parser.error("--labels needs populated small seeds without announcements or uploads")
    if options.https and not options.announce:
        parser.error("--https needs --announce")
    if options.tracker_ids and (not options.announce or not any(options.counts)):
        parser.error("--tracker-ids needs --announce and a populated active case")
    if options.history and (not options.after_upload or 30 < options.after_upload < 65 or not any(options.counts)):
        parser.error("--history needs a populated case and --after-upload 3..30 or 65..180")
    if options.deadline is None:
        options.deadline = 600 if options.dense else 180
        if options.images:
            options.deadline += 5 * max(options.counts)
    if not (1 <= options.idle <= 1800 and 1 <= options.deadline <= 86400
            and len(options.counts) + len(options.many) <= 10
            and all(0 <= n <= 10000 for n in options.counts)
            and all(1 <= n <= 1600 for n in options.many)):
        parser.error("up to ten counts: 0..10000 active, 1..1600 paused; idle 1..1800 s, deadline 1..86400 s")
    if options.idle > 60 and len(set(options.counts) - {0}) + len(options.many) != 1:
        parser.error("select exactly one populated case for a long idle window")
    check(Path.cwd() == Path(os.sep, "workspace") and socket.if_nameindex() == [(1, "lo")],
          "requires offline Dogrun")
    options.binary = options.binary.resolve(strict=True)
    if options.cli:
        options.cli = options.cli.resolve(strict=True)
    signal.signal(signal.SIGALRM, timeout)
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    os.umask(0o077)
    print(json.dumps(dict(daemon_sha256=hashlib.sha256(options.binary.read_bytes()).hexdigest(),
                          announce=options.announce, tracker_ids=options.tracker_ids, https=options.https,
                          images=options.images, deadline_s=options.deadline,
                          piece_bytes=PIECE, bytes_per_transfer=SIZE, idle_s=options.idle,
                          refresh_pairs=options.refresh, after_upload_s=options.after_upload,
                          history=options.history)), flush=True)
    cases = [(n, False) for n in dict.fromkeys([0, *options.counts])]
    cases.extend((n, True) for n in options.many)
    for count, many in cases:
        row = dict(count=count, state="paused" if many else "seeding", files=FILES if many else 1)
        try:
            row.update(trial(options, count, many))
        except Exception as error:
            # Never include response data, request headers or subprocess output.
            row["error"] = type(error).__name__
            if type(error) is AssertionError:
                row["detail"] = str(error)
            print(json.dumps(row), flush=True)
            return 1
        if not count:
            baseline = row
        for phase in ("before", "after"):
            delta = row[phase]["pss_kib"] - baseline[phase]["pss_kib"]
            row[phase]["increment_kib"] = delta
            row[phase]["mib_per_1000"] = delta * 1000 / count / 1024 if count else None
        print(json.dumps(row), flush=True)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
