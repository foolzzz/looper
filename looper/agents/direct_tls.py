"""Native TLS configuration, auto self-signed ECDSA P-256 certificates and SHA-256 fingerprints.

Supports two native HTTPS modes on ``looper serve`` (RFC ``looper-remote-access-v0`` §3.2):
- ``custom``: operator supplies ``--tls-cert`` and ``--tls-key`` (CA-signed or internal PKI).
- ``self_signed``: ``--tls-self-signed`` generates and reuses a local ECDSA P-256 key and
  X.509 leaf certificate under ``<runtime_root>/tls/`` with mode ``0600``, covering
  ``127.0.0.1``, ``::1``, ``localhost``, discovered private LAN IPv4 addresses, and
  ``<hostname>.local``. The leaf DER SHA-256 fingerprint (64-char lowercase hex) is embedded
  in ``looper://pair?...&fp=<sha256>`` for iOS ``PinnedCertSession`` verification.
"""

from __future__ import annotations

import datetime as dt
import ipaddress
import logging
import os
import re
import secrets
import socket
import ssl
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from .mobile_auth import is_private_lan_ip

logger = logging.getLogger(__name__)

TLSMode = Literal["off", "custom", "self_signed"]

TLS_DIR_NAME = "tls"
CERT_FILE_NAME = "cert.pem"
KEY_FILE_NAME = "key.pem"
SELF_SIGNED_VALIDITY_DAYS = 825
SELF_SIGNED_RENEW_BEFORE_DAYS = 7

_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


class DirectTLSError(RuntimeError):
    """Raised when native TLS configuration or certificate material is invalid."""


@dataclass(frozen=True)
class TLSConfig:
    """Resolved native TLS configuration for ``AgentHTTPServer``."""

    mode: TLSMode = "off"
    cert_path: Path | None = None
    key_path: Path | None = None
    cert_sha256: str | None = None
    ssl_context: ssl.SSLContext | None = None


def _write_atomic_0600(path: Path, data: bytes) -> None:
    """Atomically write ``data`` to ``path`` with strict ``0600`` permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    tmp_name = f".{path.name}-{secrets.token_hex(12)}.tmp"
    tmp_path = path.parent / tmp_name
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        try:
            view = memoryview(data)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
            os.fchmod(fd, 0o600)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_path, path)
    finally:
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            pass


def discover_lan_ipv4_addresses() -> list[str]:
    """Best-effort discovery of local private LAN IPv4 addresses without sending packets."""
    found: list[str] = []

    def _add(candidate: str) -> None:
        if not candidate or candidate in found:
            return
        if is_private_lan_ip(candidate):
            try:
                addr = ipaddress.ip_address(candidate)
            except ValueError:
                return
            if addr.version == 4:
                found.append(str(addr))

    # Route-table probe via unconnected UDP socket (no traffic is sent on the wire).
    for probe_target in (("10.255.255.255", 1), ("192.0.2.1", 80), ("100.64.0.1", 80)):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(probe_target)
            _add(sock.getsockname()[0])
        except OSError:
            pass
        finally:
            sock.close()

    # Fallback: host address resolution.
    try:
        hostname = socket.gethostname()
        for family, _socktype, _proto, _canon, sockaddr in socket.getaddrinfo(hostname, None, socket.AF_INET):
            if family == socket.AF_INET and sockaddr:
                _add(str(sockaddr[0]))
    except OSError:
        pass

    return found


def local_mdns_hostname() -> str | None:
    """Return ``<short-hostname>.local`` when the host has a valid DNS label, else ``None``."""
    raw = (socket.gethostname() or "").strip().rstrip(".").lower()
    if not raw:
        return None
    if raw.endswith(".local"):
        base = raw[: -len(".local")]
    else:
        base = raw.split(".", 1)[0]
    if not _DNS_LABEL_RE.fullmatch(base):
        return None
    return f"{base}.local"


def _cert_and_key_reusable(cert_path: Path, key_path: Path) -> bool:
    """True when existing self-signed cert and key match and have sufficient remaining validity."""
    if not cert_path.is_file() or not key_path.is_file():
        return False
    try:
        cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
        key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    except Exception:
        return False
    now = dt.datetime.now(dt.timezone.utc)
    renew_threshold = now + dt.timedelta(days=SELF_SIGNED_RENEW_BEFORE_DAYS)
    if cert.not_valid_after_utc <= renew_threshold or cert.not_valid_before_utc > now:
        return False
    try:
        cert_pub = cert.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        key_pub = key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    except Exception:
        return False
    return cert_pub == key_pub


def ensure_self_signed_cert(
    runtime_root: Path,
    *,
    extra_ips: Iterable[str] = (),
    extra_dns: Iterable[str] = (),
) -> tuple[Path, Path]:
    """Ensure ``<runtime_root>/tls/cert.pem`` and ``key.pem`` exist with mode ``0600``.

    Reuses an existing valid ECDSA P-256 certificate/key pair; generates a fresh one when
    missing, mismatched, or nearing expiration.
    """
    tls_dir = runtime_root / TLS_DIR_NAME
    cert_path = tls_dir / CERT_FILE_NAME
    key_path = tls_dir / KEY_FILE_NAME

    if _cert_and_key_reusable(cert_path, key_path):
        try:
            os.chmod(key_path, 0o600)
            os.chmod(cert_path, 0o600)
        except OSError:
            pass
        return cert_path, key_path

    private_key = ec.generate_private_key(ec.SECP256R1())

    san_entries: list[x509.GeneralName] = []
    seen_ips: set[ipaddress.IPv4Address | ipaddress.IPv6Address] = set()
    seen_dns: set[str] = set()

    def _add_ip(raw_ip: str) -> None:
        try:
            addr = ipaddress.ip_address(raw_ip.strip().partition("%")[0])
        except ValueError:
            return
        if addr not in seen_ips:
            seen_ips.add(addr)
            san_entries.append(x509.IPAddress(addr))

    def _add_dns(raw_name: str) -> None:
        name = raw_name.strip().rstrip(".").lower()
        if name and name not in seen_dns:
            seen_dns.add(name)
            san_entries.append(x509.DNSName(name))

    _add_ip("127.0.0.1")
    _add_ip("::1")
    _add_dns("localhost")
    for lan_ip in discover_lan_ipv4_addresses():
        _add_ip(lan_ip)
    mdns = local_mdns_hostname()
    if mdns:
        _add_dns(mdns)
    for raw_ip in extra_ips:
        _add_ip(raw_ip)
    for raw_name in extra_dns:
        _add_dns(raw_name)

    now = dt.datetime.now(dt.timezone.utc)
    cn = mdns or "looper.local"
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])

    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=SELF_SIGNED_VALIDITY_DAYS))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=True,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
        .sign(private_key, hashes.SHA256())
    )

    key_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)

    try:
        _write_atomic_0600(key_path, key_pem)
        _write_atomic_0600(cert_path, cert_pem)
    except OSError as exc:
        raise DirectTLSError(f"cannot write self-signed TLS files under {tls_dir}: {exc}") from None

    return cert_path, key_path


def cert_sha256_fingerprint(cert_pem_path: Path | str) -> str:
    """Return the lowercase 64-character hex SHA-256 fingerprint of the leaf certificate DER."""
    path = Path(cert_pem_path)
    try:
        pem_bytes = path.read_bytes()
        cert = x509.load_pem_x509_certificate(pem_bytes)
    except (OSError, ValueError) as exc:
        raise DirectTLSError(f"cannot read TLS certificate {path}: {exc}") from None
    return cert.fingerprint(hashes.SHA256()).hex().lower()


def build_server_ssl_context(cert_pem_path: Path | str, key_pem_path: Path | str) -> ssl.SSLContext:
    """Build a TLS 1.2+ server ``ssl.SSLContext`` from PEM cert chain and private key paths."""
    cert_path = Path(cert_pem_path)
    key_path = Path(key_pem_path)
    if not cert_path.is_file():
        raise DirectTLSError(f"TLS certificate file not found: {cert_path}")
    if not key_path.is_file():
        raise DirectTLSError(f"TLS private key file not found: {key_path}")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    except (OSError, ssl.SSLError) as exc:
        raise DirectTLSError(f"cannot load TLS certificate/key ({cert_path}, {key_path}): {exc}") from None
    return ctx


def prepare_tls(
    *,
    runtime_root: Path | None,
    tls_cert: Path | str | None = None,
    tls_key: Path | str | None = None,
    tls_self_signed: bool = False,
) -> TLSConfig:
    """Validate TLS flags and return a ready ``TLSConfig`` (mode ``off`` when none are set)."""
    has_cert = bool(tls_cert)
    has_key = bool(tls_key)
    if tls_self_signed and (has_cert or has_key):
        raise DirectTLSError("--tls-self-signed cannot be combined with --tls-cert / --tls-key")
    if has_cert != has_key:
        raise DirectTLSError("--tls-cert and --tls-key must be provided together")

    if not tls_self_signed and not has_cert:
        return TLSConfig(mode="off")

    if tls_self_signed:
        if runtime_root is None:
            raise DirectTLSError("--tls-self-signed requires a runtime_root directory")
        cert_path, key_path = ensure_self_signed_cert(runtime_root)
        mode: TLSMode = "self_signed"
    else:
        assert tls_cert is not None and tls_key is not None
        cert_path = Path(tls_cert).expanduser()
        key_path = Path(tls_key).expanduser()
        mode = "custom"

    ssl_context = build_server_ssl_context(cert_path, key_path)
    fingerprint = cert_sha256_fingerprint(cert_path)
    logger.info("direct_tls_ready mode=%s cert_sha256_prefix=%s", mode, fingerprint[:16])
    return TLSConfig(
        mode=mode,
        cert_path=cert_path,
        key_path=key_path,
        cert_sha256=fingerprint,
        ssl_context=ssl_context,
    )
