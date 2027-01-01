"""Ephemeral OpenSSL loopback certificates for offline integration tests."""
import ssl
import subprocess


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
