"""Offline credential rotation: test_access.py DAEMON CLI INDEX."""
import http.client
import json
import socket
import stat
import subprocess
import sys
import unittest
from contextlib import closing, contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_daemon as control
import test_daemon_magnet as magnets
from lab import HOST


class _UnixHTTPConnection(http.client.HTTPConnection):
    # A daemon can reject a request after parsing its headers, before the
    # fixture's body write. Keep each small Unix request in one sendall so a
    # denial is observed as the intended HTTP status, not a client BrokenPipe.
    def _send_output(self, message_body=None, encode_chunked=False):
        if encode_chunked or message_body is None or hasattr(message_body, "read"):
            return super()._send_output(message_body, encode_chunked)
        try:
            body = memoryview(message_body).tobytes()
        except TypeError:
            return super()._send_output(message_body, encode_chunked)
        self._buffer.extend((b"", b""))
        msg = b"\r\n".join(self._buffer) + body
        del self._buffer[:]
        self.send(msg)


ROTATE = "/v1/access/rotate"
FILES = {"viewer": "viewer-token", "operator": "token"}


class Access(control.DaemonHarness):
    def credentials(self):
        return {role: (self.state / name).read_bytes().strip() for role, name in FILES.items()}

    @contextmanager
    def local(self, role="operator"):
        with closing(_UnixHTTPConnection("typebt", timeout=4)) as client:
            client.sock = socket.socket(socket.AF_UNIX)
            client.sock.settimeout(4)
            client.sock.connect(str(self.state / "control.sock"))
            headers = {"Content-Type": "application/json"}
            if role:
                headers["Authorization"] = b"Bearer " + self.credentials()[role]
            yield client, headers

    def success(self, data):
        pairs = json.loads(data, object_pairs_hook=tuple)
        self.assertTrue(pairs == (("ok", True),) and pairs[0][1] is True, "unexpected success response")

    def rotate(self, body, status=200, *, role="operator", method="POST"):
        with self.local(role) as (client, headers):
            client.request(method, ROTATE, body, headers)
            with client.getresponse() as response:
                self.assertEqual(response.status, status)
                data = response.read()
                if status == 200:
                    self.success(data)

    def test_route_and_schema(self):
        with self.server():
            before = self.credentials()
            body = '{"role":"viewer"}'
            for name in FILES.values():
                self.request(ROTATE, role=name, status=403)
                self.request(ROTATE, "POST", {"role": "viewer"}, role=name, status=403)
            self.rotate(body, 401, role=None)
            self.rotate(body, 403, role="viewer")
            self.rotate(None, 405, method="GET")
            for bad in ("", "{}", '{"role":null}', '{"role":"admin"}', '{"role":"Viewer"}',
                        '{"role":"viewer "}', '{"role":"viewer","extra":true}',
                        '{"role":"viewer","role":"operator"}'):
                with self.subTest(body=bad):
                    self.rotate(bad, 400)
            self.assertTrue(before == self.credentials())

    def test_private_replacement_survives_restart(self):
        with self.server(killed=True):
            self.add()
            self.transfer("seeding")
            original = self.credentials()
            for role, name in FILES.items():
                before = self.credentials()
                path = self.state / name
                with path.open("rb") as old:
                    self.rotate(json.dumps({"role": role}, separators=(",", ":")))
                    self.assertTrue(old.read().strip() == before[role])
                self.assertEqual(path.lstat().st_mode, stat.S_IFREG | 0o600)
                current = self.credentials()
                for key in FILES:
                    self.assertEqual(current[key] != before[key], key == role)
                self.request(headers={"Authorization": b"Bearer " + before[role]}, status=401)
                self.assertIs(self.request(role=name)["read_only"], role == "viewer")
                self.assertEqual(self.transfer()["state"], "seeding")
        with self.server():
            self.assertTrue(current == self.credentials())
            for role, name in FILES.items():
                self.request(headers={"Authorization": b"Bearer " + original[role]}, status=401)
                self.assertIs(self.request(role=name)["read_only"], role == "viewer")
            self.transfer("seeding")

    def test_cli(self):
        with self.server():
            for args, target in [((), None), (("admin",), None), (("viewer", "operator"), None),
                                 (("viewer", "--bad"), None), (("viewer",), "viewer"),
                                 (("operator",), "operator")]:
                with self.subTest(args=args):
                    before = self.credentials()
                    command = [control.CLI, "access", "rotate", *args, "--state", self.state]
                    if target == "viewer":
                        command.append("--json")
                    result = subprocess.run(command, capture_output=True, timeout=6)
                    after = self.credentials()
                    for secret in [*before.values(), *after.values()]:
                        self.assertTrue(secret not in result.stdout + result.stderr, "credential in CLI output")
                    self.assertEqual(result.returncode, 0 if target else 2)
                    if "--json" in command:
                        self.success(result.stdout)
                    for key in FILES:
                        self.assertEqual(before[key] != after[key], key == target)

    def test_only_affected_cursors_expire(self):
        with self.server():
            for role in FILES:
                cursors = {k: self.request(role=v)["cursor"] for k, v in FILES.items()}
                self.rotate(json.dumps({"role": role}))
                for k, v in FILES.items():
                    data = self.request("/v1/snapshot?since=" + cursors[k], role=v)
                    self.assertEqual("base_cursor" in data, role != k)

    def test_refuse_changed_credential_file(self):
        with self.server():
            before = self.credentials()
            path = self.state / "viewer-token"
            original = path.with_suffix(".original")
            path.rename(original)
            path.symlink_to(original)
            self.rotate('{"role":"viewer"}', 503)
            self.assertTrue(path.is_symlink() and before == self.credentials())
            path.unlink()
            original.rename(path)
            path.chmod(0o644)
            self.rotate('{"role":"viewer"}', 503)
            path.chmod(0o600)
            self.assertTrue(before == self.credentials())
            self.request(role="viewer-token")
            self.rotate('{"role":"viewer"}')

    def test_partial_import(self):
        with self.server(), socket.create_connection((HOST, self.port), timeout=3) as sock:
            body = json.dumps(dict(metadata=str(self.meta), root=str(self.data), mode="seed", connect="")).encode()
            head = (f"POST /v1/transfers HTTP/1.1\r\nHost: {HOST}:{self.port}\r\n"
                    f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
                    "Authorization: Bearer ").encode()
            sock.sendall(head + self.credentials()["operator"] + b"\r\n\r\n" + body[:-1])
            self.request()  # Let the daemon process the incomplete request.
            self.rotate('{"role":"operator"}')
            self.assertFalse(sock.recv(1))
            self.assertFalse(self.request()["transfers"])

    def test_deferred_magnet(self):
        with self.server():
            fixture = magnets.DaemonMagnet()
            fixture.state, fixture.data, fixture.f, fixture.port = self.state, self.data, self.f, self.port
            with fixture.pending() as (client, peer, _):
                self.rotate('{"role":"viewer"}')
                fixture.quiet(client.sock, peer)
                self.rotate('{"role":"operator"}')
                peer.settimeout(2)
                self.assertFalse(peer.recv(1))
                self.assertFalse(client.sock.recv(1))
            fixture.empty()
            with fixture.pending() as (client, _, reply):
                reply()
                fixture.result(client, 200)


if __name__ == "__main__":
    unittest.main()
