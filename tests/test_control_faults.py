"""Offline control fault injection: test_control_faults.py DAEMON CLI INDEX."""
import json
import os
import select
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lab import HOST, check
from test_control_https import HTTPSHarness
from tls_lab import build_daemon


def remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("control reply timed out")
    return left


def trace(proc, deadline):
    if not select.select([proc.stdout], [], [], remaining(deadline))[0]:
        raise TimeoutError("missing control event")
    return os.read(proc.stdout.fileno(), 128)


class ControlFaults(HTTPSHarness):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.binary = build_daemon(Path(tmp.name), "control_faults")

    def setUp(self):
        super().setUp()
        self.command_line = [self.binary, *self.args[1:], *self.flags()]
        self.env = os.environ.copy()
        self.env.pop("TYPEBT_TEST_STARTUP_CUT", None)

    def cut(self, phase):
        self.state.mkdir(mode=0o700)
        prior = b'{"version":1,"transfers":[]}'
        self.manifest.write_bytes(prior)
        self.env["TYPEBT_TEST_STARTUP_CUT"] = phase
        result = subprocess.run(self.command_line, env=self.env, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 1)
        self.assertTrue(result.stdout == phase.encode() + b"\ncleaned\n", "unexpected startup events")
        self.assertFalse((self.state / "endpoint").exists())
        self.assertFalse((self.state / "control.sock").exists())
        return prior

    def test_manifest_file_failure(self):
        prior = self.cut("file")
        self.assertEqual(self.manifest.read_bytes(), prior)
        with self.https():
            self.request(role=None, status=401)
        self.assertIs(json.loads(self.manifest.read_bytes())["https"], True)

    def test_manifest_directory_failure(self):
        self.cut("directory")
        visible = self.manifest.read_bytes()
        manifest = json.loads(visible)
        self.assertEqual(manifest["version"], 11)
        self.assertIs(manifest["https"], True)
        # Reopen the visible generation with the regular daemon.
        refused = subprocess.run(self.args, capture_output=True, timeout=4)
        self.assertEqual(refused.returncode, 1)
        self.assertFalse((self.state / "endpoint").exists())
        self.assertEqual(self.manifest.read_bytes(), visible)
        with self.https():
            self.request(role=None, status=401)

    def blocked_reader(self, stack, proc, sid, deadline):
        address = (HOST, self.port)
        raw = stack.enter_context(socket.create_connection(address, timeout=remaining(deadline)))
        raw.settimeout(remaining(deadline))
        sock = stack.enter_context(self.context.wrap_socket(
            raw, server_hostname=HOST, suppress_ragged_eofs=False))
        sock.settimeout(remaining(deadline))
        sock.sendall(f"GET /v1/snapshot HTTP/1.1\r\nHost: {HOST}:{self.port}\r\n"
                     "Authorization: Bearer ".encode() + self.tokens[sid] + b"\r\nConnection: close\r\n\r\n")
        # Only the header record can arrive. The marker requires a subsequent
        # retry exactly at the start of the blocked body record.
        sock.settimeout(remaining(deadline))
        header = sock.recv(16384)
        lines = header.splitlines()
        check(header.endswith(b"\r\n\r\n") and lines[0] == b"HTTP/1.1 200 OK", "missing 200 header")
        lengths = [line[16:] for line in lines if line.lower().startswith(b"content-length: ")]
        check(len(lengths) == 1 and lengths[0].isdigit() and len(lengths[0]) <= 7,
              "invalid reply length")
        size = int(lengths[0])
        check(0 < size <= 1024 * 1024 and b"Connection: close" in lines, "invalid response framing")
        check(trace(proc, deadline) == b"blocked\n", "missing blocked reply")
        return sock, size

    def test_tls_backpressure_revocation_preserves_same_role_session(self):
        self.context.maximum_version = ssl.TLSVersion.TLSv1_2
        with subprocess.Popen(self.command_line, env=self.env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, bufsize=0) as proc, ExitStack() as stack:
            stack.callback(proc.kill)
            deadline = time.monotonic() + 5
            authority = trace(proc, deadline)
            check(authority.startswith(b"127.0.0.1:"), "missing test listener")
            self.port = int(authority.split(b":")[1])
            first_id, second_id = self.issue_id("viewer"), self.issue_id("viewer")
            deadline = time.monotonic() + 4
            first, _ = self.blocked_reader(stack, proc, first_id, deadline)
            second, length = self.blocked_reader(stack, proc, second_id, deadline)
            self.command("revoke", first_id)
            first.settimeout(remaining(deadline))
            try:
                check(not first.recv(1), "revoked reply sent body data")
            except (ssl.SSLEOFError, ConnectionResetError):
                pass
            body = bytearray()
            while len(body) < length:
                second.settimeout(remaining(deadline))
                part = second.recv(min(16384, length - len(body)))
                check(part, "truncated surviving response")
                body.extend(part)
            second.settimeout(remaining(deadline))
            check(not second.recv(1), "extra application data")
            snapshot = json.loads(body)
            check(snapshot["read_only"] is True and snapshot["transfers"] == [], "invalid snapshot")
            self.assertEqual(proc.wait(timeout=remaining(deadline)), 0)
            check(trace(proc, deadline) == b"drained\n", "queue did not drain")
            out, err = proc.communicate(timeout=1)
            for secret in (*self.tokens.values(), *self.credentials().values()):
                check(secret not in out + err, "credential in test daemon output")


if __name__ == "__main__":
    unittest.main()
