"""Throwaway TLS material for the GFS TLS tests, minted in ``tmp_path``.

No key file is ever committed: every test writes its own self-signed
certificate for ``localhost`` / ``127.0.0.1``.
"""

from __future__ import annotations

import datetime
import ipaddress
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID


def _key() -> ec.EllipticCurvePrivateKey:
    return ec.generate_private_key(ec.SECP256R1())


def _key_pem(key: ec.EllipticCurvePrivateKey, password: bytes | None = None) -> bytes:
    encryption: serialization.KeySerializationEncryption = (
        serialization.BestAvailableEncryption(password)
        if password
        else serialization.NoEncryption()
    )
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, encryption
    )


def write_self_signed(directory: Path, stem: str = "gfs") -> tuple[Path, Path]:
    """A self-signed certificate for ``localhost`` / ``127.0.0.1`` and its
    key, as ``<stem>.crt`` / ``<stem>.key``."""
    key = _key()
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName("localhost"),
                    x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                ]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = directory / f"{stem}.crt"
    key_path = directory / f"{stem}.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(_key_pem(key))
    return cert_path, key_path


def write_other_key(directory: Path, name: str = "other.key") -> Path:
    """A valid key that matches no certificate written here."""
    path = directory / name
    path.write_bytes(_key_pem(_key()))
    return path


def write_encrypted_key(directory: Path, name: str = "locked.key") -> Path:
    """A password-protected key (the GFS has no password to open it)."""
    path = directory / name
    path.write_bytes(_key_pem(_key(), b"secret"))
    return path
