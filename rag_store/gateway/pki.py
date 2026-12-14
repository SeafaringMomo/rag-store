"""A private CA the gateway runs itself, for single-host intranet deployments.

Why this exists
---------------
The gateway terminates bearer tokens and an unencrypted consent form, so it
cannot run in the clear on a network interface. The documented answer used to be
"put a reverse proxy in front"; that is still supported, but it is a real
burden for a single machine on an intranet, and it leaves one thing unsolved:
`mcp`'s issuer validation only permits plaintext HTTP on loopback, so an OAuth
deployment that is *not* on localhost has no working authorization server.

This module closes that: a self-signed root, a server certificate carrying the
host's IP as a SAN, and `uvicorn.run(ssl_certfile=..., ssl_keyfile=...)`.

What it does not do
-------------------
It does not authenticate clients. A certificate proves the *server* to the
browser; anyone who has `ca.crt` can still connect and must still pass the
consent page. Mutual TLS would be a different feature.

The root key is the crown jewel
-------------------------------
`ca.key` can sign a certificate for any name. It stays on this machine with 0600
permissions, is never copied into an image, and signs nothing but this gateway's
own server certificate.
"""
from __future__ import annotations

import datetime as dt
import ipaddress
import os
import socket
from dataclasses import dataclass
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

ROOT_DAYS = 5 * 365
SERVER_DAYS = 365
#: Renew well before expiry: an operator who waits for the error is already
#: locked out, because the client rejects an expired certificate.
RENEW_BEFORE_DAYS = 30


@dataclass(frozen=True)
class Paths:
    directory: Path

    @property
    def ca_key(self) -> Path:
        return self.directory / "ca.key"

    @property
    def ca_cert(self) -> Path:
        return self.directory / "ca.crt"

    @property
    def server_key(self) -> Path:
        return self.directory / "server.key"

    @property
    def server_cert(self) -> Path:
        return self.directory / "server.crt"


def paths_for(directory: Path) -> Paths:
    return Paths(Path(directory))


def _write(path: Path, data: bytes, *, secret: bool = False) -> None:
    """Write atomically with the right mode.

    A private key that is briefly world-readable is still leaked; `open` with a
    mode is not enough because the file exists before the mode is applied, so
    the key is written to a temp file and renamed into place.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data)
    os.chmod(tmp, 0o600 if secret else 0o644)
    tmp.replace(path)
    if secret:
        os.chmod(path, 0o600)


def _key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _key_pem(key: rsa.RSAPrivateKey) -> bytes:
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption())


def _cert_pem(cert: x509.Certificate) -> bytes:
    return cert.public_bytes(serialization.Encoding.PEM)


def create_root(paths: Paths, *, common_name: str = "rag-store local CA") -> x509.Certificate:
    """Create the root. Refuses to overwrite: an existing root is trust that
    clients have already installed, and replacing it silently breaks all of
    them."""
    if paths.ca_key.exists() or paths.ca_cert.exists():
        raise FileExistsError(f"a root already exists at {paths.directory}; "
                              "remove it deliberately or use renew")

    key = _key()
    now = dt.datetime.now(dt.timezone.utc)
    name = x509.Name([
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "rag-store"),
        x509.NameAttribute(NameOID.COMMON_NAME, common_name),
    ])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=ROOT_DAYS))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(digital_signature=False, content_commitment=False,
                          key_encipherment=False, data_encipherment=False,
                          key_agreement=False, key_cert_sign=True, crl_sign=True,
                          encipher_only=False, decipher_only=False),
            critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
                       critical=False)
        .sign(key, hashes.SHA256())
    )
    _write(paths.ca_key, _key_pem(key), secret=True)
    _write(paths.ca_cert, _cert_pem(cert))
    return cert


def _load_root(paths: Paths) -> tuple[rsa.RSAPrivateKey, x509.Certificate]:
    key = serialization.load_pem_private_key(paths.ca_key.read_bytes(), password=None)
    cert = x509.load_pem_x509_certificate(paths.ca_cert.read_bytes())
    return key, cert  # type: ignore[return-value]


def _san_names(hosts: list[str]) -> list[x509.GeneralName]:
    """IP addresses must land in `IPAddress`, not `DNSName`.

    This is the most common way a hand-rolled certificate fails: it is valid for
    the name `192.168.137.96` as a *DNS label*, browsers compare against the IP
    SAN, find none, and refuse. The host is an address, not a name.
    """
    names: list[x509.GeneralName] = []
    for host in hosts:
        try:
            names.append(x509.IPAddress(ipaddress.ip_address(host)))
        except ValueError:
            names.append(x509.DNSName(host))
    return names


def _local_hosts(extra: list[str]) -> list[str]:
    """The names and addresses this server is reachable at."""
    hosts = list(extra) + ["127.0.0.1", "localhost"]
    for name in (socket.gethostname(), socket.getfqdn()):
        if name and name not in hosts and not name.endswith(".localdomain"):
            hosts.append(name)
    # Every non-loopback IPv4 the host owns, so a LAN address works without
    # being enumerated by hand. A `docker run` bridge address lands here too;
    # harmless, since it is only a SAN the server already answers on.
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addr = info[4][0]
            if addr not in hosts and not addr.startswith("127."):
                hosts.append(addr)
    except OSError:
        pass
    return hosts


def issue_server(paths: Paths, hosts: list[str]) -> tuple[x509.Certificate, list[str]]:
    """Sign (or re-sign) the server certificate. Returns it and the SAN list."""
    ca_key, ca_cert = _load_root(paths)
    key = _key()
    san = _local_hosts(hosts)
    now = dt.datetime.now(dt.timezone.utc)
    primary = next((h for h in hosts if h), san[0] if san else "localhost")
    name = x509.Name([
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "rag-store"),
        x509.NameAttribute(NameOID.COMMON_NAME, primary),
    ])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=SERVER_DAYS))
        .add_extension(x509.SubjectAlternativeName(_san_names(san)), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None),
                       critical=True)
        .add_extension(
            x509.KeyUsage(digital_signature=True, content_commitment=False,
                          key_encipherment=True, data_encipherment=False,
                          key_agreement=False, key_cert_sign=False, crl_sign=False,
                          encipher_only=False, decipher_only=False),
            critical=True)
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    _write(paths.server_key, _key_pem(key), secret=True)
    _write(paths.server_cert, _cert_pem(cert))
    return cert, san


def ensure(paths: Paths, hosts: list[str]) -> tuple[Path, Path]:
    """Create whatever is missing and return `(cert, key)` for uvicorn.

    Idempotent, because it runs at every start: the common case must not
    regenerate anything, or clients would have to re-trust on each restart.
    """
    if not (paths.ca_key.exists() and paths.ca_cert.exists()):
        create_root(paths)
    if not (paths.server_key.exists() and paths.server_cert.exists()):
        issue_server(paths, hosts)
    return paths.server_cert, paths.server_key


def days_left(paths: Paths) -> int:
    cert = x509.load_pem_x509_certificate(paths.server_cert.read_bytes())
    expiry = cert.not_valid_after_utc
    return (expiry - dt.datetime.now(dt.timezone.utc)).days


def needs_renewal(paths: Paths) -> bool:
    return not paths.server_cert.exists() or days_left(paths) <= RENEW_BEFORE_DAYS
