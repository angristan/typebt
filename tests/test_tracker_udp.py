"""BEP 41 announce requests from the real daemon on private Dogrun loopback."""
import select
import socket
import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_trackers as trackers
from lab import HOST, LEECH_ID, Wire, check, connect


class TrackerUDP(trackers.control.DaemonHarness):
    metadata = trackers.TierTests.metadata

    def start(self, sock, *paths):
        host = "::1" if sock.family == socket.AF_INET6 else HOST
        sock.bind((host, 0))
        sock.settimeout(4)
        authority = "[::1]" if host == "::1" else host
        base = f"udp://{authority}:{sock.getsockname()[1]}".encode()
        self.metadata([[base + path] for path in paths], private=True)
        self.add(announce=True)

    def announce(self, sock, target, event=2):
        packet, sender = sock.recvfrom(65535)
        magic, action, tx = struct.unpack("!QII", packet)
        self.assertEqual((magic, action), (0x41727101980, 0))
        sock.sendto(struct.pack("!IIQ", 0, tx, 42), sender)
        packet, origin = sock.recvfrom(65535)
        self.assertEqual(origin, sender)
        connection, action, tx = struct.unpack_from("!QII", packet)
        self.assertEqual((connection, action), (42, 1))
        self.assertEqual(packet[16:36].hex(), self.hash)
        self.assertEqual(struct.unpack_from("!I", packet, 80)[0], event)
        self.assertEqual(struct.unpack_from("!H", packet, 96)[0], self.peer)
        options = bytearray()
        for i in range(0, len(target), 255):
            part = target[i:i + 255]
            options.extend((2, len(part)))
            options.extend(part)
        check(packet[98:] == options, "unexpected UDP tracker options")
        return sender, tx

    def accept(self, sock, target, event=2):
        sender, tx = self.announce(sock, target, event)
        if event == 2:
            self.assertIn("private tracker", self.transfer()["reason"])
        sock.sendto(struct.pack("!IIIII", 1, tx, 3600, 0, 0), sender)
        trackers.control.until(lambda: self.transfer()["tracker_success"] == (1 if event == 2 else 2))

    def test_private_multichunk_start_and_stop(self):
        # The first option ends with the '%' of an escaped slash.
        target = b"/" + b"x" * 253 + b"%2f" + b"y" * 255 + b"?key=do-not-log&x=a+b%FF"
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock, self.server("--metrics"):
            self.start(sock, target)
            self.accept(sock, target)
            with connect(self.peer) as live:
                wire = Wire(live)
                wire.handshake(bytes.fromhex(self.hash), LEECH_ID, True)
                self.assertEqual(wire.receive(), b"\x05" + self.f.bitfield)
            self.action("pause")
            self.accept(sock, target, 3)
            check("do-not-log" not in str(self.request()), "tracker data in snapshot")
            check(b"do-not-log" not in self.request("/metrics"), "tracker data in metrics")

    def test_ipv6_refusal_keeps_private_transfer_closed(self):
        target = b"?key=do-not-log&target=/foo"
        with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as sock, self.server("--listen", "[::1]:0"):
            self.start(sock, target)
            sender, tx = self.announce(sock, target)
            sock.sendto(struct.pack("!II", 3, tx) + target, sender)
            trackers.control.until(lambda: self.transfer()["tracker_failure"] == 1)
            row = self.transfer()
            self.assertIn("rejected", row["tracker_status"])
            self.assertIn("private tracker", row["reason"])
            check("do-not-log" not in str(row), "tracker data in refusal")

    def test_invalid_targets_fail_before_connect(self):
        paths = [b"/do-not-log?x=%gf", b"/a#fragment", b"//alias", b"/" + b"x" * 1124]
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock, self.server():
            self.start(sock, *paths)
            trackers.control.until(lambda: self.transfer()["tracker_failure"] == len(paths))
            self.assertFalse(select.select([sock], [], [], 0.1)[0])
            self.assertIn("private tracker", self.transfer()["reason"])
            check("do-not-log" not in str(self.request()), "tracker data in failure")


if __name__ == "__main__":
    check(Path.cwd() == Path("/workspace") and socket.if_nameindex() == [(1, "lo")],
          "requires offline Dogrun with private loopback")
    unittest.main()
