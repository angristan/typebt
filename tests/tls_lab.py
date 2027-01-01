"""Ephemeral OpenSSL loopback certificates for offline integration tests."""
import shutil
import ssl
import subprocess


def build_daemon(base, entry):
    src = base / "src"
    for package in ("torrent", "storage", "swarmnet", "session", "control", "cli", "daemon"):
        shutil.copytree(package, src / package)
    for name in ("package.lock", "workspace.blood"):
        shutil.copy(name, src)
    main = src / "daemon/main.blood"
    helpers, root, _ = main.read_text().partition("pub fn main()")
    if not root:
        raise RuntimeError("missing daemon entry point")
    main.write_text(helpers)
    shutil.copy(f"tests/{entry}.blood", src / "daemon")
    binary = base / "daemon"
    for args in (["check", f"daemon/{entry}.blood"], ["lint", f"daemon/{entry}.blood"],
                 ["build", "--dev", "typebtd.main", "-o", binary]):
        subprocess.run(["blood", "--frozen", *args], cwd=src, check=True, timeout=180)
    return binary


def certificates(root):
    def issue(name, subject, *extensions, issuer=()):
        key, cert = root / f"{name}.key", root / f"{name}.pem"
        subprocess.run(["openssl", "req", "-new", "-x509", "-days", "1",
                        "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                        "-noenc", "-keyout", key, "-out", cert, "-subj", f"/CN={subject}",
                        *issuer, *(arg for ext in extensions for arg in ("-addext", ext))],
                       check=True, capture_output=True, timeout=5)
        return cert, key

    ca, signing_key = issue("ca", "Loopback test CA", "basicConstraints=critical,CA:TRUE",
                            "keyUsage=critical,keyCertSign,cRLSign")

    def server(name, san):
        cert, key = issue(name, "127.0.0.1", "basicConstraints=critical,CA:FALSE",
                          "keyUsage=critical,digitalSignature", "extendedKeyUsage=serverAuth",
                          f"subjectAltName={san}", issuer=("-CA", ca, "-CAkey", signing_key))
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(cert, key)
        return context

    # A matching common name and DNS SAN cannot substitute for an IP SAN.
    return ca, server("loopback", "IP:127.0.0.1,IP:::1"), server("wrong", "DNS:127.0.0.1,IP:127.0.0.2")


class TLSListener:
    """Adapt an existing TCP listener to the scripted HTTP fixtures."""

    def __init__(self, listener, context):
        self.listener = listener
        self.context = context

    def settimeout(self, timeout):
        self.listener.settimeout(timeout)

    def accept(self):
        sock, address = self.listener.accept()
        with sock:
            sock.settimeout(3)
            return self.context.wrap_socket(sock, server_side=True), address
