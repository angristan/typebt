"""Offline temporary client access: test_sessions.py DAEMON CLI INDEX."""
import http.client
import json
import re
import stat
import subprocess
import sys
import unittest
from contextlib import closing, contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_access as access
import test_daemon as control
import test_daemon_magnet as magnets
from lab import HOST

API = "/v1/access/"
ISSUE = {"role": "viewer", "ttl_seconds": 60}


class Sessions(control.DaemonHarness):
    # Borrow fixture methods without inheriting either suite's test cases.
    local = access.Access.local
    credentials = access.Access.credentials
    success = access.Access.success
    pending = magnets.DaemonMagnet.pending
    body = magnets.DaemonMagnet.body
    quiet = magnets.DaemonMagnet.quiet
    empty = magnets.DaemonMagnet.empty

    def setUp(self):
        super().setUp()
        self.tokens = {}

    def auth(self, sid):
        return {"Authorization": b"Bearer " + self.tokens[sid]}

    def path(self, sid):
        return self.state / f"access-{sid}.token"

    def unix(self, path, body=None, status=200, *, sid=None, role="operator"):
        with self.local(role) as (client, headers):
            if sid:
                headers.update(self.auth(sid))
            if isinstance(body, dict):
                body = json.dumps(body, separators=(",", ":"))
            client.request("GET" if body is None else "POST", path, body, headers)
            with client.getresponse() as response:
                self.assertEqual(response.status, status)
                data = response.read()
                if path.startswith(API):
                    self.assertFalse(bool(re.search(b"[0-9a-f]{64}", data)), "credential in response")
                if status == 200:
                    return data

    def issued(self, data, role, ttl):
        obj = json.loads(data)
        sid = obj.get("id")
        self.assertTrue(isinstance(sid, str) and re.fullmatch("[0-9a-f]{16}", sid))
        self.assertTrue(obj == dict(ok=True, id=sid, role=role, ttl_seconds=ttl)
                        and obj["ok"] is True and type(obj["ttl_seconds"]) is int)
        path = self.path(sid)
        self.assertEqual(path.lstat().st_mode, stat.S_IFREG | 0o600)
        token = path.read_bytes().strip()
        self.assertTrue(re.fullmatch(b"[0-9a-f]{64}", token) is not None, "invalid bearer format")
        self.assertTrue(token not in self.tokens.values() and token not in self.credentials().values())
        self.tokens[sid] = token
        return sid

    def issue(self, role="viewer", ttl=60):
        data = self.unix(API + "issue", dict(role=role, ttl_seconds=ttl))
        return self.issued(data, role, ttl)

    def revoke(self, sid):
        self.success(self.unix(API + "revoke", {"id": sid}))

    def listed(self, expected, data=None):
        obj = json.loads(self.unix(API + "sessions") if data is None else data)
        self.assertTrue(set(obj) == {"sessions"} and isinstance(obj["sessions"], list))
        rows = obj["sessions"]
        self.assertEqual(len(rows), len(expected))
        self.assertTrue({row["id"] for row in rows} == set(expected))
        for row in rows:
            role, ttl = expected[row["id"]]
            self.assertTrue(set(row) == {"id", "role", "remaining_seconds"} and row["role"] == role)
            self.assertTrue(type(row["remaining_seconds"]) is int and 0 < row["remaining_seconds"] <= ttl)

    def test_strict_schema(self):
        with self.server():
            for bad in [{}, {"role": "viewer"}, {"ttl_seconds": 60}, dict(ISSUE, role="Viewer"),
                        dict(ISSUE, other=1), '{"role":"viewer","ttl_seconds":1,"ttl_seconds":2}']:
                self.unix(API + "issue", bad, 400)
            for ttl in (0, -1, 86401, 1.5, True, "60", None):
                self.unix(API + "issue", dict(ISSUE, ttl_seconds=ttl), 400)
            self.listed({})
            sid = self.issue(ttl=86400)
            for bad in [{}, {"id": 1}, {"id": "A" * 16}, {"id": sid[:-1]}, {"id": sid, "extra": 0}]:
                self.unix(API + "revoke", bad, 400)
            self.listed({sid: ("viewer", 86400)})

    def test_management_requires_permanent_local_operator(self):
        with self.server():
            viewer, operator = self.issue(), self.issue("operator")
            for action, body in [("sessions", None), ("issue", ISSUE), ("revoke", {"id": viewer}),
                                 ("rotate", {"role": "operator"})]:
                path = API + action
                method = "GET" if body is None else "POST"
                self.unix(path, body, 403, role="viewer")
                for name in access.FILES.values():
                    self.request(path, method, body, role=name, status=403)
                for sid in (viewer, operator):
                    self.unix(path, body, 403, sid=sid)
                    self.request(path, method, body, headers=self.auth(sid), status=403)
            self.listed({viewer: ("viewer", 60), operator: ("operator", 60)})

    def test_scopes_and_private_cursors(self):
        with self.server():
            viewer, other, operator = self.issue(), self.issue(), self.issue("operator")
            for sid in (viewer, operator):
                local = json.loads(self.unix("/v1/snapshot", sid=sid))
                self.assertIs(local["read_only"], sid == viewer)
                self.assertIs(self.request(headers=self.auth(sid))["read_only"], sid == viewer)
            body = dict(metadata=str(self.meta), root=str(self.data), mode="seed", connect="")
            self.request("/v1/transfers", "POST", body, headers=self.auth(viewer), status=403)
            self.unix("/v1/transfers", body, sid=operator)
            self.transfer("seeding")
            cursor = self.request(headers=self.auth(viewer))["cursor"]
            path = "/v1/snapshot?since=" + cursor
            self.assertTrue("base_cursor" not in self.request(path, headers=self.auth(other)))
            self.assertTrue("base_cursor" not in self.request(path, role="viewer-token"))
            self.assertTrue(self.request(path, headers=self.auth(viewer)).get("base_cursor") == cursor)

    def test_capacity_revoke_and_role_rotation(self):
        with self.server():
            operator = self.issue("operator")
            viewers = [self.issue() for _ in range(31)]
            self.unix(API + "issue", ISSUE, 409)
            self.listed({operator: ("operator", 60), **dict.fromkeys(viewers, ("viewer", 60))})
            old = viewers.pop()
            self.revoke(old)
            self.unix(API + "revoke", {"id": old}, 404)
            self.assertFalse(self.path(old).exists())
            viewers.append(self.issue())
            self.request(headers=self.auth(old), status=401)
            self.request(headers=self.auth(viewers[0]))
            self.success(self.unix(access.ROTATE, {"role": "viewer"}))
            self.listed({operator: ("operator", 60)})
            for sid in viewers:
                self.request(headers=self.auth(sid), status=401)
            self.request(headers=self.auth(operator))
            self.success(self.unix(access.ROTATE, {"role": "operator"}))
            self.listed({})
            self.request(headers=self.auth(operator), status=401)

    def test_restart_after_shutdown_and_crash(self):
        for killed in (False, True):
            with self.server(killed=killed):
                sid = self.issue()
                self.request(headers=self.auth(sid))
            if not killed:
                self.assertFalse(self.path(sid).exists())
            with self.server():
                self.listed({})
                self.request(headers=self.auth(sid), status=401)
                self.unix("/v1/snapshot", status=401, sid=sid)

    @contextmanager
    def post(self, body):
        # pending() stops the exchange at the first peer metadata request.
        with closing(http.client.HTTPConnection(HOST, self.port, timeout=4)) as client:
            headers = {**self.auth(self.importer), "Content-Type": "application/json"}
            client.request("POST", "/v1/transfers", json.dumps(body), headers)
            yield client

    def test_deferred_import_revoked_or_expired(self):
        with self.server():
            for ttl in (60, 1):
                if ttl == 60:
                    other = self.issue("operator")
                self.importer = self.issue("operator", ttl)
                with self.pending() as (client, peer, _):
                    if ttl == 60:
                        self.revoke(other)
                        self.quiet(client.sock, peer)
                        self.revoke(self.importer)
                    peer.settimeout(4)
                    self.assertFalse(peer.recv(1))
                    self.assertFalse(client.sock.recv(1))
                self.empty()
                self.listed({})
                self.assertFalse(self.path(self.importer).exists())
                self.request(headers=self.auth(self.importer), status=401)

    def command(self, *args, status=0, json_mode=False):
        cmd = [control.CLI, "access", *args, "--state", self.state]
        if json_mode:
            cmd.append("--json")
        result = subprocess.run(cmd, capture_output=True, timeout=6)
        self.assertFalse(bool(re.search(b"[0-9a-f]{64}", result.stdout + result.stderr)), "credential in output")
        self.assertEqual(result.returncode, status)
        return result.stdout

    def test_cli(self):
        with self.server():
            for args in [("issue", "viewer"), ("issue", "admin", "--ttl", "30"),
                         ("issue", "viewer", "--ttl", "0"), ("issue", "operator", "--ttl", "86401"),
                         ("list", "viewer"), ("revoke",), ("revoke", "invalid")]:
                self.command(*args, status=2)
            self.listed({})
            data = self.command("issue", "operator", "--ttl", "60", json_mode=True)
            sid = self.issued(data, "operator", 60)
            self.listed({sid: ("operator", 60)}, self.command("list", json_mode=True))
            self.success(self.command("revoke", sid, json_mode=True))
            self.request(headers=self.auth(sid), status=401)
            self.command("issue", "viewer", "--ttl", "60")
            rows = json.loads(self.unix(API + "sessions"))["sessions"]
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertTrue(re.fullmatch("[0-9a-f]{16}", row["id"]) is not None)
            self.assertTrue(row["id"].encode() in self.command("list"))
            self.command("revoke", row["id"])
            self.listed({})


if __name__ == "__main__":
    unittest.main()
