"""Offline HTTPS control tests: test_control_https.py DAEMON CLI INDEX."""
import http.client
import json
import select
import socket
import ssl
import subprocess
import sys
import unittest
from contextlib import closing, contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_daemon as control
import test_sessions as sessions
from lab import HOST, Leecher, connect
from tls_lab import certificates


class HTTPSHarness(control.DaemonHarness):
    command = sessions.Sessions.command
    issued = sessions.Sessions.issued
    path = sessions.Sessions.path
    credentials = sessions.Sessions.credentials
    auth = sessions.Sessions.auth
    body = sessions.Sessions.body
    pending = sessions.Sessions.pending
    quiet = sessions.Sessions.quiet
    empty = sessions.Sessions.empty

    def setUp(self):
        super().setUp()
        ca, _, _ = certificates(self.root)
        self.context = ssl.create_default_context(cafile=str(ca))
        self.context.minimum_version = ssl.TLSVersion.TLSv1_2
        self.cert, self.key = self.root / "loopback.pem", self.root / "loopback.key"
        self.key.chmod(0o600)
        self.manifest = self.state / "session.json"
        self.tokens = {}

    def flags(self, address="127.0.0.1:0", key=None):
        return ["--https", address, "--tls-cert", self.cert, "--tls-key", key or self.key]

    @contextmanager
    def https(self, *extra, host=HOST, key=None):
        authority = f"[{host}]" if ":" in host else host
        self.host = host
        with subprocess.Popen([*self.args, *self.flags(authority + ":0", key=key), *extra],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0) as proc:
            try:
                def line():
                    if not select.select([proc.stdout], [], [], 5)[0]:
                        raise TimeoutError("daemon startup blocked")
                    return proc.stdout.readline().decode().strip()

                first = line()
                self.assertTrue(first.startswith(f"control https://{authority}:"))
                self.port = int(first.rsplit(":", 1)[1])
                self.peer = int(line().rsplit(":", 1)[1])
                self.url = f"https://{authority}:{self.port}"
                self.assertTrue((self.state / "endpoint").read_text().strip() == self.url)
                yield
            finally:
                if proc.poll() is None:
                    proc.terminate()
                try:
                    out, err = proc.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                    raise
            self.assertEqual(proc.returncode, 0)
            self.assertFalse((self.state / "endpoint").exists())
            for secret in (*self.tokens.values(), *self.credentials().values()):
                self.assertTrue(secret not in out + err, "credential in daemon output")

    def issue_id(self, role, ttl=60):
        data = self.command("issue", role, "--ttl", str(ttl), json_mode=True)
        return self.issued(data, role, ttl)

    def issue(self, role, ttl=60):
        return self.tokens[self.issue_id(role, ttl)]

    @contextmanager
    def post(self, body):
        # Keep the encrypted response unread while the fixture drives the peer.
        with closing(self.client()) as client:
            headers = {**self.auth(self.importer), "Content-Type": "application/json"}
            client.request("POST", "/v1/transfers", json.dumps(body), headers)
            yield client

    def client(self):
        return http.client.HTTPSConnection(self.host, self.port, context=self.context, timeout=4)

    def request(self, path="/v1/snapshot", method="GET", body=None, *,
                role="operator", headers=None, status=200):
        h = dict(headers or {})
        if role:
            h["Authorization"] = b"Bearer " + (self.operator if role == "operator" else role)
        if body is not None:
            h["Content-Type"] = "application/json"
            body = json.dumps(body)
        with closing(self.client()) as client:
            client.request(method, path, body, h)
            with client.getresponse() as response:
                self.assertEqual(response.status, status)
                self.assertIsNone(response.getheader("Location"))
                data = response.read()
                self.assertEqual(len(data), int(response.getheader("Content-Length")))
                return json.loads(data) if path.startswith("/v1/") else data


class ControlHTTPS(HTTPSHarness):
    def test_scope_and_transfer(self):
        with self.https("--metrics"):
            self.operator = self.issue("operator")
            viewer = self.issue("viewer")
            self.request(role=None, status=401)
            for token in self.credentials().values():
                self.request(role=token, status=401)
            self.assertIs(self.request(role=viewer)["read_only"], True)
            self.assertIs(self.request(headers={"Origin": self.url})["read_only"], False)
            for h in ({"Host": f"localhost:{self.port}"}, {"Host": HOST},
                      {"Origin": self.url.replace("https:", "http:")}, {"Origin": self.url + "/"}):
                self.request(headers=h, status=403)
            self.request("/v1/access/sessions", status=403)
            # A bodyless POST cannot race an early authorization response.
            self.request("/v1/transfers", "POST", None, role=viewer, status=403)
            self.add(status=400, root=str(self.root))
            self.add()
            self.transfer("seeding")
            self.action("pause", role=viewer, status=403)
            with connect(self.peer) as peer:
                Leecher(self.f).download(peer)
            self.assertTrue(b"typebt_" in self.request("/metrics", role=viewer))
            self.assertTrue(self.hash.encode() in self.cli("status"))
            self.command("rotate", "viewer")
            self.request(role=viewer, status=401)
            self.request()
            self.command("rotate", "operator")
            self.request(status=401)

    def test_expiry(self):
        with self.https():
            token = self.issue("viewer", ttl=1)
            self.request(role=token)
            sid, = self.tokens
            control.until(lambda: not self.path(sid).exists())
            self.request(role=token, status=401)

    def test_transport(self):
        with self.https():
            with socket.create_connection((HOST, self.port), timeout=3) as plain:
                plain.sendall(f"GET / HTTP/1.1\r\nHost: {HOST}:{self.port}\r\n\r\n".encode())
                try:
                    self.assertIn(plain.recv(1), (b"", b"\x15"))
                except ConnectionResetError:
                    pass
            with socket.create_connection((HOST, self.port), timeout=3) as raw:
                with self.assertRaises(ssl.SSLCertVerificationError):
                    self.context.wrap_socket(raw, server_hostname="wrong.invalid")
            with socket.create_connection((HOST, self.port), timeout=4) as stalled, \
                    closing(self.client()) as reader:
                stalled.sendall(b"\x16")
                reader.connect()
                reader.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 32768)
                reader.request("GET", "/")
                with reader.getresponse() as response:
                    self.assertEqual(response.status, 200)
                    self.request(role=None, status=401)
                    self.assertTrue(response.read() == control.WEB.read_bytes())

    def test_ipv6(self):
        try:
            with socket.socket(socket.AF_INET6) as probe:
                probe.bind(("::1", 0))
        except OSError:
            self.skipTest("IPv6 loopback unavailable")
        with self.https(host="::1"):
            self.operator = self.issue("operator")
            self.request(headers={"Origin": self.url})

    def reject(self, *flags, endpoint=True):
        result = subprocess.run([*self.args, *flags], cwd=self.root, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=4)
        self.assertIn(result.returncode, (1, 2))
        self.assertTrue(not result.stdout, "unexpected daemon stdout")
        if endpoint:
            self.assertFalse((self.state / "endpoint").exists())

    def test_configuration(self):
        flags = self.flags()
        for i in range(0, len(flags), 2):
            with self.subTest(missing=flags[i]):
                self.reject(*flags[:i], *flags[i + 2:])
        self.reject(*flags, "--http", "127.0.0.1:0")
        for address in ("localhost:0", "127.0.0.2:0", "0.0.0.0:0", "[::]:0"):
            with self.subTest(address=address):
                self.reject(*self.flags(address))
        encrypted = self.root / "encrypted.key"
        subprocess.run(["openssl", "pkey", "-in", self.key, "-aes256", "-passout", "stdin",
                        "-out", encrypted], input=b"fixture\n", capture_output=True, check=True, timeout=4)
        encrypted.chmod(0o600)
        malformed = self.root / "malformed.key"
        malformed.write_bytes(b"invalid PEM\n")
        malformed.chmod(0o600)
        link = self.root / "link.key"
        link.symlink_to(self.key)
        exposed = self.data / "exposed.key"
        exposed.write_bytes(self.key.read_bytes())
        exposed.chmod(0o600)
        for key in (self.root / "wrong.key", encrypted, malformed, link, exposed):
            with self.subTest(key=key.name):
                self.reject(*self.flags(key=key))
        self.reject(*self.flags(key=self.key.name))
        self.key.chmod(0o644)
        self.reject(*flags)
        self.assertFalse(self.manifest.exists() and json.loads(self.manifest.read_bytes()).get("https"))

    def test_upgrade_and_downgrade(self):
        with self.server():
            self.cli("add", self.meta, self.data)
        before = self.manifest.read_bytes()
        self.reject(*self.flags(key=self.root / "wrong.key"))
        self.assertTrue(self.manifest.read_bytes() == before)
        with self.https():
            self.operator = self.issue("operator")
            self.transfer("seeding")
        saved = json.loads(self.manifest.read_bytes())
        self.assertIn(saved["version"], (11, 12))
        self.assertIs(saved["https"], True)
        self.reject()
        self.reject("--http", "127.0.0.1:0")
        with self.https():
            self.operator = self.issue("operator")
            self.transfer("seeding")

    def test_interface_limits_and_labels_survive_https_restart(self):
        if sys.platform != "linux":
            self.skipTest("loopback device binding is Linux-specific")
        with self.server():
            self.cli("add", self.meta, self.data)
        with self.https("--interface", "lo"):
            self.operator = self.issue("operator")
            self.transfer("seeding")
            self.cli("limits", "--upload-kib-s", "123")
            self.cli("labels", self.hash, "--set", "archive")
        saved = json.loads(self.manifest.read_bytes())
        self.assertEqual(saved["version"], 12)
        self.assertEqual(saved["interface"], "lo")
        self.assertIs(saved["https"], True)
        self.assertEqual(saved["limits"]["upload_kib_s"], 123)
        self.assertEqual(saved["transfers"][0]["labels"], ["archive"])
        with self.https():
            self.operator = self.issue("operator")
            self.assertEqual(self.request()["transfers"][0]["labels"], ["archive"])
        saved = json.loads(self.manifest.read_bytes())
        self.assertEqual(saved["version"], 12)
        self.assertEqual(saved["interface"], "lo")
        self.assertIs(saved["https"], True)
        self.reject()

    def test_identity_path_hardening(self):
        self.state.mkdir(mode=0o700)
        state_web = self.state / "index.html"
        state_web.write_text("private state")
        payload_web = self.data / "downloaded-index.html"
        payload_web.write_text("untrusted payload")
        hard = self.root / "hard.key"
        hard.hardlink_to(self.key)
        ancestor = self.root / "ancestor"
        ancestor.symlink_to(self.root, target_is_directory=True)
        for key in (hard, ancestor / "loopback.key"):
            with self.subTest(key=key.name):
                self.reject(*self.flags(key=key))
        hard.unlink()
        self.reject(*self.flags(key=self.key), "--web", str(self.key))
        self.reject(*self.flags(), "--web", str(state_web))
        self.reject(*self.flags(), "--web", str(payload_web))

        self.key.chmod(0o400)
        with self.https():
            self.request(role=None, status=401)
        self.key.chmod(0o600)

        private = self.state / "identity.key"
        private.write_bytes(self.key.read_bytes())
        private.chmod(0o600)
        with self.https(key=private):
            self.request(role=None, status=401)
        private.unlink()

    def test_reserved_state_identity_names(self):
        self.state.mkdir(mode=0o700, exist_ok=True)
        digest = "0" * 64
        names = ("session.json", "token", "viewer-token", "endpoint", "control.sock",
                 "access-0000000000000000.token", digest + ".torrent", digest + ".tbv")
        for name in names:
            path = self.state / name
            path.write_bytes(self.key.read_bytes())
            path.chmod(0o600)
            with self.subTest(name=name):
                self.reject(*self.flags(key=path), endpoint=False)
                self.assertTrue(path.read_bytes() == self.key.read_bytes())
            path.unlink()

    def test_manifest_schema_is_fail_closed(self):
        self.state.mkdir(mode=0o700, exist_ok=True)
        manifest = self.state / "session.json"
        valid = {"version": 11, "https": True,
                 "limits": {"upload_kib_s": 0, "download_kib_s": 0}, "transfers": []}
        cases = []
        for change in ({"https": False}, {"https": None}, {"https": "true"},
                       {"limits": None}, {"version": 10}, {"version": 12},
                       {"interface": "lo"}, {"unknown": True}):
            value = dict(valid)
            value.update(change)
            if change == {"limits": None}:
                del value["limits"]
            cases.append(json.dumps(value).encode())
        value = dict(valid)
        del value["https"]
        cases.append(json.dumps(value).encode())
        cases.append(b'{"version":11,"https":true,"https":false,"limits":{"upload_kib_s":0,"download_kib_s":0},"transfers":[]}')
        for raw in cases:
            with self.subTest(raw=raw):
                manifest.write_bytes(raw)
                self.reject(*self.flags())
                self.assertEqual(manifest.read_bytes(), raw)
        legacy = b'{"version":1,"https":false,"transfers":[]}'
        manifest.write_bytes(legacy)
        self.reject()
        self.assertEqual(manifest.read_bytes(), legacy)
        manifest.unlink()

    def test_tls_deferred_import_revoked_or_expired(self):
        with self.https():
            self.operator = self.issue("operator")
            for ttl in (60, 1):
                other = self.issue_id("operator") if ttl == 60 else None
                self.importer = self.issue_id("operator", ttl)
                with self.pending() as (client, peer, _):
                    if other is not None:
                        self.command("revoke", other)
                        self.quiet(client.sock, peer)
                        self.command("revoke", self.importer)
                    peer.settimeout(4)
                    self.assertFalse(peer.recv(1))
                    self.assertFalse(client.sock.recv(1))
                self.empty()
                self.assertFalse(self.path(self.importer).exists())
                self.request(role=self.tokens[self.importer], status=401)

    def test_close_notify_and_multi_record_body(self):
        with self.https():
            with socket.create_connection((HOST, self.port), timeout=4) as raw:
                with self.context.wrap_socket(raw, server_hostname=HOST) as tls:
                    tls.suppress_ragged_eofs = False
                    tls.sendall(f"GET / HTTP/1.1\r\nHost: {HOST}:{self.port}\r\nConnection: close\r\n\r\n".encode())
                    received = bytearray()
                    while True:
                        chunk = tls.recv(65536)
                        if not chunk:
                            break
                        received.extend(chunk)
            head, body = bytes(received).split(b"\r\n\r\n", 1)
            self.assertIn(b"HTTP/1.1 200", head)
            self.assertIn(f"Content-Length: {len(body)}".encode(), head)
            self.assertEqual(body, control.WEB.read_bytes())

if __name__ == "__main__":
    unittest.main()
