"""The gateway's private CA: what it signs, and what it refuses to sign.

The failure this file is built around is a certificate that is *valid* but
useless — right name, wrong SAN type — because it looks fine until a browser
refuses to connect and the error blames the network.
"""
from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest
from cryptography import x509


def _paths(tmp_path: Path):
    from rag_store.gateway import pki

    return pki.paths_for(tmp_path / "pki")


def test_an_ip_lands_in_the_ip_san_not_a_dns_name(tmp_path) -> None:
    """A hand-rolled cert usually fails here: `192.168.137.96` as a DNS label
    is not what a client compares against its address."""
    from rag_store.gateway import pki

    paths = _paths(tmp_path)
    pki.create_root(paths)
    pki.issue_server(paths, ["192.168.137.96"])

    cert = x509.load_pem_x509_certificate(paths.server_cert.read_bytes())
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    addresses = {str(name.value) for name in san if isinstance(name, x509.IPAddress)}
    dns = {str(name.value) for name in san if isinstance(name, x509.DNSName)}

    assert "192.168.137.96" in addresses
    assert "192.168.137.96" not in dns
    # 127.0.0.1 and localhost are always included so the server also works locally.
    assert "127.0.0.1" in addresses
    assert "localhost" in dns


def test_the_server_cert_is_signed_by_the_root_and_is_not_a_ca(tmp_path) -> None:
    from rag_store.gateway import pki

    paths = _paths(tmp_path)
    root = pki.create_root(paths)
    pki.issue_server(paths, ["192.168.137.96"])

    server = x509.load_pem_x509_certificate(paths.server_cert.read_bytes())
    assert server.issuer == root.subject
    constraints = server.extensions.get_extension_for_class(
        x509.BasicConstraints).value
    assert constraints.ca is False, "a server cert must not be able to sign"


def test_private_keys_are_not_world_readable(tmp_path) -> None:
    """A root key readable by another local user is a key that already leaked."""
    from rag_store.gateway import pki

    paths = _paths(tmp_path)
    pki.create_root(paths)
    pki.issue_server(paths, ["127.0.0.1"])

    assert paths.ca_key.stat().st_mode & 0o777 == 0o600
    assert paths.server_key.stat().st_mode & 0o777 == 0o600


def test_an_existing_root_is_never_silently_replaced(tmp_path) -> None:
    """Replacing the root would invalidate every client that installed it."""
    from rag_store.gateway import pki

    paths = _paths(tmp_path)
    first = pki.create_root(paths)

    with pytest.raises(FileExistsError):
        pki.create_root(paths)

    # The bytes on disk are still the first root.
    assert paths.ca_cert.read_bytes() == first.public_bytes(
        __import__("cryptography.hazmat.primitives.serialization",
                   fromlist=["Encoding"]).Encoding.PEM)


def test_ensure_is_idempotent_so_a_restart_does_not_re_trust(tmp_path) -> None:
    from rag_store.gateway import pki

    paths = _paths(tmp_path)
    cert_a, _ = pki.ensure(paths, ["127.0.0.1"])
    before = Path(cert_a).read_bytes()

    cert_b, _ = pki.ensure(paths, ["127.0.0.1"])

    assert Path(cert_b).read_bytes() == before, "restart must not re-issue"


def test_renewal_keeps_the_root_and_only_replaces_the_server_cert(tmp_path) -> None:
    from rag_store.gateway import pki

    paths = _paths(tmp_path)
    root_before = pki.create_root(paths)
    pki.issue_server(paths, ["127.0.0.1"])
    server_before = paths.server_cert.read_bytes()

    pki.issue_server(paths, ["127.0.0.1"])

    assert paths.ca_cert.read_bytes() == root_before.public_bytes(
        __import__("cryptography.hazmat.primitives.serialization",
                   fromlist=["Encoding"]).Encoding.PEM)
    assert paths.server_cert.read_bytes() != server_before


def test_a_certificate_near_expiry_is_flagged_for_renewal(tmp_path, monkeypatch) -> None:
    from rag_store.gateway import pki

    paths = _paths(tmp_path)
    pki.create_root(paths)
    pki.issue_server(paths, ["127.0.0.1"])

    assert pki.needs_renewal(paths) is False

    # Pretend 340 days have passed: 25 days left, inside the 30-day window.
    real_now = dt.datetime.now

    class Shifted(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return real_now(tz) + dt.timedelta(days=340)

    monkeypatch.setattr(pki.dt, "datetime", Shifted)
    assert pki.needs_renewal(paths) is True
