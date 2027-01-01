"""Streaming validator for synthetic soak benchmark JSONL counter runs.

Usage: python3 -I -B bench/soak_check.py < run.jsonl
Reads one raw JSONL run from stdin and writes one compact JSON summary on stdout.
Check the benchmark process exit status separately: this summary only reconciles
reported counters and cannot verify payload bytes or physical disk traffic.
"""

import json
import math
import sys
from typing import Any, BinaryIO

MAX_LINE_BYTES = 1024 * 1024
MAX_U64 = (1 << 64) - 1
MAX_SECONDS = 86400
MAX_PEERS = 64
ELAPSED_TOL_S = 0.01
CAP_MIN = 0.9
CAP_TOL = 1e-6

PEAK_FIELDS = ("pss_kib", "fds", "threads")
CUMULATIVE_FIELDS = ("verified_bytes", "uploaded", "seed_read_bytes")
CHURN_RESULT_FIELDS = (
    "disconnects",
    "recoveries",
    "cancels_sent",
    "cancel_replies",
    "connections",
    "late_cancels",
    "cycles",
)
CHURN_FIELDS = ("canceled", *CHURN_RESULT_FIELDS)


class CheckError(Exception):
    def __init__(self, reason: str, line: int | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.line = line


def _no_dups(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for k, v in pairs:
        if k in obj:
            raise CheckError("duplicate key")
        obj[k] = v
    return obj


def _finite_float(token: str) -> float:
    val = float(token)
    if not math.isfinite(val):
        raise CheckError("non-finite number")
    return val


def _bad_const(_token: str) -> Any:
    raise CheckError("non-finite number")


def _parse_line(raw: bytes) -> dict[str, Any]:
    payload = raw[:-2] if raw.endswith(b"\r\n") else raw[:-1] if raw.endswith(b"\n") else raw
    if len(payload) > MAX_LINE_BYTES:
        raise CheckError("line exceeds size limit")
    if not payload:
        raise CheckError("blank line")
    try:
        val = json.loads(
            payload.decode("utf-8", errors="strict"),
            object_pairs_hook=_no_dups,
            parse_constant=_bad_const,
            parse_float=_finite_float,
        )
    except UnicodeDecodeError as exc:
        raise CheckError("invalid UTF-8") from exc
    except RecursionError as exc:
        raise CheckError("JSON nesting too deep") from exc
    except (json.JSONDecodeError, ValueError) as exc:
        raise CheckError("malformed JSON") from exc
    if not isinstance(val, dict):
        raise CheckError("line must be a JSON object")
    return val


def _int(obj: dict[str, Any], key: str, lo: int = 0, hi: int = MAX_U64) -> int:
    if key not in obj:
        raise CheckError(f"missing {key}")
    val = obj[key]
    if not isinstance(val, int) or isinstance(val, bool):
        raise CheckError(f"{key} must be an integer")
    if not (lo <= val <= hi):
        raise CheckError(f"{key} out of range")
    return val


def _num(obj: dict[str, Any], key: str) -> int | float:
    if key not in obj:
        raise CheckError(f"missing {key}")
    val = obj[key]
    if not isinstance(val, (int, float)) or isinstance(val, bool):
        raise CheckError(f"{key} must be a number")
    try:
        fval = float(val)
    except OverflowError as exc:
        raise CheckError(f"{key} out of range") from exc
    if not math.isfinite(fval) or fval < 0:
        raise CheckError(f"{key} must be nonnegative and finite")
    return val


def _event(obj: dict[str, Any]) -> str:
    ev = obj.get("event")
    if not isinstance(ev, str):
        raise CheckError("event must be a string")
    return ev


def _check_readers(
    obj: dict[str, Any], n_peers: int, verified: int, prev: list[int] | None
) -> list[int]:
    readers = obj.get("reader_bytes")
    if not isinstance(readers, list) or len(readers) != n_peers:
        raise CheckError("reader_bytes length mismatch")
    for i, val in enumerate(readers):
        if not isinstance(val, int) or isinstance(val, bool) or not (0 <= val <= MAX_U64):
            raise CheckError("reader_bytes entry invalid")
        if prev is not None and val < prev[i]:
            raise CheckError("reader_bytes decreased")
    if sum(readers) != verified:
        raise CheckError("reader_bytes sum mismatch")
    return list(readers)


def _check_obs(
    obj: dict[str, Any],
    sustained: bool,
    n_peers: int,
    expected_peers: int,
    max_inflight: int,
    prev: dict[str, Any] | None,
    peaks: dict[str, int | float],
) -> dict[str, Any]:
    elapsed = _num(obj, "elapsed_s")
    if prev is not None and elapsed < prev["elapsed_s"]:
        raise CheckError("elapsed_s decreased")
    peaks["viewer_ms"] = max(peaks["viewer_ms"], _num(obj, "viewer_ms"))
    obs: dict[str, Any] = {
        "elapsed_s": elapsed,
        "peers": _int(obj, "peers"),
        "pending_bytes": _int(obj, "pending_bytes"),
    }
    for key in PEAK_FIELDS:
        obs[key] = _int(obj, key, 1)
        peaks[key] = max(peaks[key], obs[key])
    for key in CUMULATIVE_FIELDS:
        obs[key] = _int(obj, key)
        if prev is not None and obs[key] < prev[key]:
            raise CheckError(f"{key} decreased")
    if sustained:
        if obs["peers"] != expected_peers:
            raise CheckError("peers mismatch")
        verified = obs["verified_bytes"]
        if not (verified <= obs["uploaded"] <= verified + max_inflight):
            raise CheckError("uploaded outside sustained bounds")
        prev_r = None if prev is None else prev["reader_bytes"]
        obs["reader_bytes"] = _check_readers(obj, n_peers, verified, prev_r)
    return obs


def _check_totals(row: dict[str, Any], obs: dict[str, Any], block: int) -> tuple[int, ...]:
    verified = obs["verified_bytes"]
    uploaded = obs["uploaded"]
    acc_bytes = _int(row, "accepted_bytes")
    acc_reqs = _int(row, "accepted_requests")
    reqs = _int(row, "requests")
    if obs["pending_bytes"] != 0 or _int(row, "pending") != 0:
        raise CheckError("pending state must be zero")
    if verified <= 0 or not (verified == uploaded == acc_bytes == acc_reqs * block == reqs * block):
        raise CheckError("sustained totals inconsistent")
    return (verified, uploaded, acc_bytes, acc_reqs, reqs)


def check_stream(stream: BinaryIO) -> dict[str, Any]:
    lineno = 0

    def read_row(expected: str | None = None) -> dict[str, Any]:
        nonlocal lineno
        raw = stream.readline(MAX_LINE_BYTES + 2)
        if not raw:
            raise CheckError("empty input" if lineno == 0 else "truncated run", lineno)
        lineno += 1
        row = _parse_line(raw)
        if expected is not None and _event(row) != expected:
            raise CheckError(f"expected {expected} event", lineno)
        return row

    try:
        cfg = read_row("config")
        seconds = _int(cfg, "seconds", 1, MAX_SECONDS)
        depth = _int(cfg, "depth", 1)
        block = _int(cfg, "block", 1)
        sustained = "upload_kib_s" in cfg
        upload_kib_s = _int(cfg, "upload_kib_s", 1) if sustained else 0
        n_peers = _int(cfg, "peers", 1, MAX_PEERS) if sustained else 0
        max_inflight = n_peers * depth * block
        if sustained:
            read_row("startup")

        peaks: dict[str, int | float] = {"viewer_ms": 0, "pss_kib": 0, "fds": 0, "threads": 0}
        prev = _check_obs(read_row("baseline"), sustained, n_peers, 0, max_inflight, None, peaks)
        samples, end_ev = 0, "complete" if sustained else "drained"
        while True:
            row = read_row()
            ev = _event(row)
            if ev == "sample":
                samples += 1
                if samples > seconds:
                    raise CheckError("too many samples", lineno)
                prev = _check_obs(row, sustained, n_peers, n_peers, max_inflight, prev, peaks)
            elif ev == end_ev and samples > 0:
                break
            else:
                msg = f"expected sample or {end_ev}" if samples else "expected sample"
                raise CheckError(msg, lineno)

        if sustained:
            complete = _check_obs(row, True, n_peers, n_peers, max_inflight, prev, peaks)
            totals = _check_totals(row, complete, block)
            rate = read_row("rate")
            if _int(rate, "verified_bytes") != complete["verified_bytes"]:
                raise CheckError("rate verified_bytes mismatch", lineno)
            active = _int(rate, "active_bytes", prev["verified_bytes"], complete["verified_bytes"])
            cap = _num(rate, "cap_fraction")
            expected_cap = active / (upload_kib_s * 1024 * seconds)
            if not math.isclose(cap, expected_cap, rel_tol=CAP_TOL, abs_tol=CAP_TOL):
                raise CheckError("cap_fraction invalid", lineno)
            if cap < CAP_MIN:
                raise CheckError("cap_fraction invalid", lineno)
            drow = read_row("drained")
            drained = _check_obs(drow, True, n_peers, 0, max_inflight, complete, peaks)
            if (
                _check_totals(drow, drained, block) != totals
                or drained["reader_bytes"] != complete["reader_bytes"]
            ):
                raise CheckError("drained totals mismatch", lineno)
        else:
            drained = _check_obs(row, False, 0, 0, 0, prev, peaks)
            churn = {k: _int(row, k) for k in CHURN_FIELDS}
            hi_up = drained["verified_bytes"] + depth * block * churn["disconnects"]
            if drained["verified_bytes"] <= 0 or not (
                drained["verified_bytes"] <= drained["uploaded"] <= hi_up
            ):
                raise CheckError("uploaded outside churn bounds", lineno)
            if churn["canceled"] + churn["cancel_replies"] != churn["cancels_sent"]:
                raise CheckError("cancel accounting mismatch", lineno)

        if (
            drained["elapsed_s"] < seconds - ELAPSED_TOL_S
            or drained["peers"] != 0
            or drained["pending_bytes"] != 0
        ):
            raise CheckError("run not drained", lineno)
        shutdown = read_row("shutdown")
        if shutdown.get("clean") is not True or _int(shutdown, "exit_code") != 0:
            raise CheckError("shutdown did not succeed", lineno)
        res = read_row("result")
        if _int(res, "errors") != 0 or _int(res, "verified_bytes") != drained["verified_bytes"]:
            raise CheckError("result mismatch", lineno)
        if sustained:
            readers = _check_readers(
                res, n_peers, drained["verified_bytes"], drained["reader_bytes"]
            )
            if readers != drained["reader_bytes"]:
                raise CheckError("result reader_bytes mismatch", lineno)
        elif any(_int(res, k) != churn[k] for k in CHURN_RESULT_FIELDS):
            raise CheckError("result churn mismatch", lineno)
        if stream.readline(1):
            raise CheckError("extraneous data after result", lineno + 1)
    except CheckError as exc:
        raise CheckError(exc.reason, lineno if exc.line is None else exc.line) from exc

    summary: dict[str, Any] = {
        "mode": "sustained" if sustained else "churn",
        "seconds": seconds,
        "samples": samples,
        **{k: drained[k] for k in CUMULATIVE_FIELDS},
        "max_viewer_ms": peaks["viewer_ms"],
        **{f"peak_{k}": peaks[k] for k in PEAK_FIELDS},
        **{f"drained_{k}": drained[k] for k in PEAK_FIELDS},
    }
    if sustained:
        r = drained["reader_bytes"]
        jain = (sum(r) ** 2) / (len(r) * sum(x * x for x in r))
        return {**summary, "cap_fraction": cap, "jain_index": jain}
    return {**summary, "disconnects": churn["disconnects"], "recoveries": churn["recoveries"]}


def main() -> int:
    try:
        summary = check_stream(sys.stdin.buffer)
    except CheckError as exc:
        sys.stderr.write(f"line {0 if exc.line is None else exc.line}: {exc.reason}\n")
        return 1
    sys.stdout.write(json.dumps(summary, separators=(",", ":"), allow_nan=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
