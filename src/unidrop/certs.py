# SPDX-License-Identifier: GPL-2.0-only
"""A self-signed certificate for the HTTPS listener, made without OpenSSL.

LocalSend's reference implementation serves HTTPS with a self-signed
certificate and the peers do not verify it (the fingerprint is shown to the
user instead of being trusted). That needs a certificate, and requiring the
`openssl` binary or the `cryptography` package for one would add a dependency
to a protocol that is otherwise pure standard library.

So: if `cryptography` is importable, use it; if not, fall back to running
`openssl req`; if neither is available, say so clearly rather than crashing
with an import error.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

CERT_NAME = "certificate.pem"
KEY_NAME = "key.pem"


def _via_cryptography(directory: Path) -> tuple[Path, Path] | None:
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
    except ImportError:
        return None
    import datetime

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "unidrop")])
    now = datetime.datetime.now(datetime.timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=3650))
        .sign(key, hashes.SHA256())
    )
    cert_path = directory / CERT_NAME
    key_path = directory / KEY_NAME
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption()))
    os.chmod(key_path, 0o600)
    return cert_path, key_path


def _via_openssl(directory: Path) -> tuple[Path, Path] | None:
    import shutil

    openssl = shutil.which("openssl")
    if openssl is None:
        return None
    cert_path = directory / CERT_NAME
    key_path = directory / KEY_NAME
    done = subprocess.run(
        [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
         "-keyout", str(key_path), "-out", str(cert_path),
         "-days", "3650", "-subj", "/CN=unidrop"],
        capture_output=True, text=True)
    if done.returncode != 0:
        return None
    os.chmod(key_path, 0o600)
    return cert_path, key_path


def ensure(directory: Path) -> tuple[Path, Path]:
    """Return (certificate, key), creating them on first use."""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    cert_path = directory / CERT_NAME
    key_path = directory / KEY_NAME
    if cert_path.is_file() and key_path.is_file():
        return cert_path, key_path
    for backend in (_via_cryptography, _via_openssl):
        made = backend(directory)
        if made is not None:
            return made
    raise RuntimeError(
        "no way to make a self-signed certificate: install python3-cryptography "
        "or openssl")
