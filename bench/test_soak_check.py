"""Unit tests for bench/soak_check.py."""

import io
import json
import os
import subprocess
import sys
import unittest

BENCH_DIR = os.path.dirname(os.path.abspath(__file__))
if BENCH_DIR not in sys.path:
    sys.path.insert(0, BENCH_DIR)

import soak_check


def _jsonl(events: list[dict]) -> bytes:
    return "".join(json.dumps(ev) + "\n" for ev in events).encode("utf-8")


def _obs(
    event: str, elapsed: float, verified: int, uploaded: int, seed: int, **extra: object
) -> dict:
    row: dict[str, object] = {
        "event": event,
        "elapsed_s": elapsed,
        "viewer_ms": 2.0,
        "pss_kib": 1000,
        "fds": 12,
        "threads": 3,
        "peers": 2,
        "pending_bytes": 0,
        "verified_bytes": verified,
        "uploaded": uploaded,
        "seed_read_bytes": seed,
    }
    row.update(extra)
    return row


def _churn() -> list[dict]:
    shared = {
        "disconnects": 2,
        "recoveries": 2,
        "cancels_sent": 3,
        "cancel_replies": 2,
        "connections": 4,
        "late_cancels": 1,
        "cycles": 5,
    }
    return [
        {"event": "config", "seconds": 10, "depth": 4, "block": 1024, "extra": "ok"},
        _obs("baseline", 0.0, 0, 0, 0, viewer_ms=1.5),
        _obs(
            "sample", 4.0, 4096, 2048, 6144,
            viewer_ms=9.25, pss_kib=1500, fds=20, threads=5, pending_bytes=2048,
        ),
        _obs("sample", 8.0, 6144, 16384, 8192, peers=1, pending_bytes=1024),
        _obs("drained", 9.99, 8192, 16384, 16384, peers=0, pss_kib=1100, fds=13, canceled=1, **shared),
        {"event": "shutdown", "clean": True, "exit_code": 0},
        {"event": "result", "errors": 0, "verified_bytes": 8192, **shared},
    ]


def _sustained(
    active: int | None = None,
    cap: float | None = None,
    readers: tuple[int, int] = (5120, 5120),
    sample_verified: int = 5120,
    sample_uploaded: int = 6144,
    sample_readers: tuple[int, int] = (3072, 2048),
) -> list[dict]:
    total = sum(readers)
    reqs = total // 1024
    act = total if active is None else active
    frac = act / (1 * 1024 * 10) if cap is None else cap
    totals = {
        "pending": 0,
        "accepted_bytes": total,
        "accepted_requests": reqs,
        "requests": reqs,
        "reader_bytes": list(readers),
    }
    return [
        {"event": "config", "seconds": 10, "depth": 2, "block": 1024, "upload_kib_s": 1, "peers": 2},
        {"event": "startup", "version": 1},
        _obs("baseline", 0.0, 0, 0, 0, peers=0, reader_bytes=[0, 0], pss_kib=800, fds=10, threads=2),
        _obs(
            "sample", 5.0, sample_verified, sample_uploaded, max(sample_uploaded, 6144),
            viewer_ms=12.0, pss_kib=1200, fds=16, threads=4,
            pending_bytes=1024, reader_bytes=list(sample_readers),
        ),
        _obs("complete", 10.0, total, total, total, **totals),
        {"event": "rate", "verified_bytes": total, "active_bytes": act, "cap_fraction": frac},
        _obs("drained", 10.2, total, total, total, peers=0, pss_kib=900, fds=11, threads=2, **totals),
        {"event": "shutdown", "clean": True, "exit_code": 0},
        # Minimal terminal record: only event, errors, verified_bytes, reader_bytes.
        {"event": "result", "errors": 0, "verified_bytes": total, "reader_bytes": list(readers)},
    ]


def _mut(events: list[dict], idx: int, **changes: object) -> list[dict]:
    events[idx].update(changes)
    return events


def _too_many_samples() -> list[dict]:
    rows = _churn()
    rows[0]["seconds"] = 2
    rows.insert(4, _obs("sample", 9.0, 7168, 16384, 12288, peers=1))
    return rows


class SoakCheckTests(unittest.TestCase):
    def _cli(self, data: bytes) -> subprocess.CompletedProcess[bytes]:
        cmd = [sys.executable, "-I", "-B", "-O", os.path.join(BENCH_DIR, "soak_check.py")]
        return subprocess.run(cmd, input=data, capture_output=True, check=False)

    def test_churn_success(self) -> None:
        summary = soak_check.check_stream(io.BytesIO(_jsonl(_churn())))
        self.assertEqual(
            summary,
            {
                "mode": "churn", "seconds": 10, "samples": 2, "verified_bytes": 8192,
                "uploaded": 16384, "seed_read_bytes": 16384, "max_viewer_ms": 9.25,
                "peak_pss_kib": 1500, "peak_fds": 20, "peak_threads": 5,
                "drained_pss_kib": 1100, "drained_fds": 13, "drained_threads": 3,
                "disconnects": 2, "recoveries": 2,
            },
        )

    def test_sustained_minimal_result_and_no_upper_cap(self) -> None:
        data = _jsonl(_sustained(active=11264, readers=(8192, 3072)))
        summary = soak_check.check_stream(io.BytesIO(data))
        self.assertEqual(
            (summary["mode"], summary["samples"], summary["verified_bytes"]),
            ("sustained", 1, 11264),
        )
        self.assertEqual(
            (summary["peak_pss_kib"], summary["drained_pss_kib"], summary["max_viewer_ms"]),
            (1200, 900, 12.0),
        )
        self.assertAlmostEqual(summary["cap_fraction"], 1.1)
        self.assertAlmostEqual(summary["jain_index"], (11264**2) / (2 * (8192**2 + 3072**2)))

    def test_invalid_runs(self) -> None:
        cases: list[tuple[str, bytes, int]] = [
            ("empty", b"", 0),
            ("truncated_churn", _jsonl(_churn()[:-1]), 6),
            ("truncated_sustained", _jsonl(_sustained()[:4]), 4),
            ("extra_row", _jsonl(_churn() + [_churn()[-1]]), 8),
            ("trailing_blank", _jsonl(_churn()) + b"\n", 8),
            ("missing_sample", _jsonl([_churn()[0], _churn()[1], _churn()[4]]), 3),
            ("seconds_over_max", _jsonl(_mut(_churn(), 0, seconds=86401)), 1),
            ("too_many_samples", _jsonl(_too_many_samples()), 5),
            ("churn_uploaded_high", _jsonl(_mut(_churn(), 4, uploaded=16385)), 5),
            ("churn_cancel_mismatch", _jsonl(_mut(_churn(), 4, canceled=0)), 5),
            ("churn_result_mismatch", _jsonl(_mut(_churn(), 6, recoveries=1)), 7),
            ("churn_connections_mismatch", _jsonl(_mut(_churn(), 6, connections=3)), 7),
            ("churn_late_cancels_mismatch", _jsonl(_mut(_churn(), 6, late_cancels=0)), 7),
            ("churn_cycles_mismatch", _jsonl(_mut(_churn(), 6, cycles=6)), 7),
            ("seed_decreased", _jsonl(_mut(_churn(), 3, seed_read_bytes=4096)), 4),
            ("elapsed_decreased", _jsonl(_mut(_churn(), 3, elapsed_s=3.0)), 4),
            ("drained_short", _jsonl(_mut(_churn(), 4, elapsed_s=9.98)), 5),
            ("shutdown_unclean", _jsonl(_mut(_churn(), 5, clean=False)), 6),
            ("shutdown_exit_nonzero", _jsonl(_mut(_churn(), 5, exit_code=1)), 6),
            ("result_errors", _jsonl(_mut(_churn(), 6, errors=1)), 7),
            ("bool_seconds", _jsonl(_mut(_churn(), 0, seconds=True)), 1),
            ("float_pss", _jsonl(_mut(_churn(), 1, pss_kib=1000.0)), 2),
            ("zero_threads", _jsonl(_mut(_churn(), 1, threads=0)), 2),
            ("bool_exit_code", _jsonl(_mut(_churn(), 5, exit_code=False)), 6),
            ("bool_errors", _jsonl(_mut(_churn(), 6, errors=False)), 7),
            ("u64_overflow_seconds", _jsonl(_mut(_churn(), 0, seconds=1 << 64)), 1),
            ("huge_elapsed", _jsonl(_mut(_churn(), 1, elapsed_s=10**400)), 2),
            ("huge_viewer", _jsonl(_mut(_churn(), 1, viewer_ms=10**400)), 2),
            ("peers_over_64", _jsonl(_mut(_sustained(), 0, peers=65)), 1),
            ("sus_baseline_peers", _jsonl(_mut(_sustained(), 2, peers=1)), 3),
            ("sus_sample_peers", _jsonl(_mut(_sustained(), 3, peers=1)), 4),
            ("sus_complete_peers", _jsonl(_mut(_sustained(), 4, peers=1)), 5),
            ("sus_sample_uploaded_low", _jsonl(_sustained(sample_uploaded=4096)), 4),
            ("sus_sample_uploaded_high", _jsonl(_sustained(sample_uploaded=9217)), 4),
            (
                "sus_active_below_sample",
                _jsonl(
                    _sustained(
                        active=9216,
                        cap=0.9,
                        sample_verified=9728,
                        sample_uploaded=9728,
                        sample_readers=(5120, 4608),
                    )
                ),
                6,
            ),
            ("reader_decreased", _jsonl(_mut(_sustained(), 4, reader_bytes=[2048, 8192])), 5),
            ("reader_sum_mismatch", _jsonl(_mut(_sustained(), 3, reader_bytes=[3072, 1024])), 4),
            ("result_reader_mismatch", _jsonl(_mut(_sustained(), 8, reader_bytes=[6144, 4096])), 9),
            ("pending_bool", _jsonl(_mut(_sustained(), 4, pending=False)), 5),
            ("requests_mismatch", _jsonl(_mut(_sustained(), 4, requests=11)), 5),
            ("cap_low", _jsonl(_sustained(active=8192, cap=0.8)), 6),
            ("cap_mismatch", _jsonl(_sustained(active=10240, cap=0.95)), 6),
            ("dup_key", b'{"event":"config","event":"config"}\n', 1),
            ("nested_dup_key", b'{"event":"config","x":{"a":1,"a":2}}\n', 1),
            ("nan", b'{"event":"config","x":NaN}\n', 1),
            ("infinity", b'{"event":"config","x":Infinity}\n', 1),
            ("float_overflow", b'{"event":"config","x":1e400}\n', 1),
            ("not_object", b"[]\n", 1),
            ("bad_json", b"{bad\n", 1),
            ("bad_utf8", b"\xff\xfe\n", 1),
            ("oversized", b'{"event":"config","p":"' + b"x" * soak_check.MAX_LINE_BYTES + b'"}\n', 1),
            ("deep_nesting", (b"[" * 2000) + b"0" + (b"]" * 2000) + b"\n", 1),
        ]
        for name, data, line in cases:
            with self.subTest(name=name):
                with self.assertRaises(soak_check.CheckError) as ctx:
                    soak_check.check_stream(io.BytesIO(data))
                self.assertEqual(ctx.exception.line, line)

    def test_cli_under_optimize_no_echo_or_traceback(self) -> None:
        ok = self._cli(_jsonl(_sustained()))
        self.assertEqual((ok.returncode, ok.stderr), (0, b""))
        lines = ok.stdout.decode("utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0], json.dumps(json.loads(lines[0]), separators=(",", ":")))

        secret = "DO_NOT_ECHO_TOKEN_98765"
        denials = [
            f'{{"event":"{secret}","seconds":10}}\n'.encode("utf-8"),
            b'{"event":"config","seconds":' + str(10**400).encode("ascii") + b',"depth":1,"block":1}\n',
            (b'{"a":' * 2000) + b"1" + (b"}" * 2000) + b"\n",
        ]
        for bad_input in denials:
            with self.subTest(size=len(bad_input)):
                res = self._cli(bad_input)
                err = res.stderr.decode("utf-8")
                self.assertNotEqual(res.returncode, 0)
                self.assertEqual(res.stdout, b"")
                self.assertTrue(err.startswith("line 1: "))
                self.assertNotIn("Traceback", err)
                self.assertNotIn(secret, err)

        distinct_total = 987654 * 1024
        half = distinct_total // 2
        bad_active = _sustained(active=distinct_total + 1, readers=(half, half))
        res = self._cli(_jsonl(bad_active))
        err = res.stderr.decode("utf-8")
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(res.stdout, b"")
        self.assertTrue(err.startswith("line 6: "))
        self.assertNotIn("Traceback", err)
        self.assertNotIn(str(distinct_total), err)


if __name__ == "__main__":
    unittest.main()
