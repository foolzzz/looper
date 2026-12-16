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
import shutil
import socket
import ssl
import subprocess
import sys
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


_PHYSICAL_IFACE_PREFIXES = ("en", "eth", "wlan", "wlp")
_IGNORED_IFACE_PREFIXES = ("awdl", "llw", "lo")
_TUNNEL_IFACE_PREFIXES = ("utun", "tun", "tap", "ppp", "ipsec")
_IFCONFIG_IFACE_RE = re.compile(r"^([A-Za-z0-9_.:-]+):\s*flags=\d+<([^>]*)>")
_IFCONFIG_INET_RE = re.compile(r"^\s+inet\s+(\d+\.\d+\.\d+\.\d+)\b")
_IP_ADDR_INET_RE = re.compile(r"^\d+:\s+([^\s:@]+)(?:@[^\s:]+)?\s+inet\s+(\d+\.\d+\.\d+\.\d+)/")


def _parse_ifconfig_ipv4(output: str) -> list[tuple[str, str]]:
    """Extract ``(interface, ipv4)`` pairs for active (UP) interfaces from BSD/macOS ``ifconfig`` output."""
    pairs: list[tuple[str, str]] = []
    current_iface: str | None = None
    current_up = False
    for line in output.splitlines():
        header = _IFCONFIG_IFACE_RE.match(line)
        if header:
            current_iface = header.group(1)
            flags = {f.strip().upper() for f in header.group(2).split(",") if f.strip()}
            current_up = "UP" in flags and "LOOPBACK" not in flags
            continue
        if not line.startswith((" ", "\t")):
            current_iface = None
            current_up = False
            continue
        if current_iface and current_up:
            inet = _IFCONFIG_INET_RE.match(line)
            if inet:
                pairs.append((current_iface, inet.group(1)))
    return pairs


def _parse_ip_addr_ipv4(output: str) -> list[tuple[str, str]]:
    """Extract ``(interface, ipv4)`` pairs from Linux ``ip -4 -o addr show up`` output."""
    pairs: list[tuple[str, str]] = []
    for line in output.splitlines():
        match = _IP_ADDR_INET_RE.match(line.strip())
        if match:
            pairs.append((match.group(1), match.group(2)))
    return pairs


def _discover_interface_ipv4s() -> list[tuple[str, str]]:
    """Best-effort OS interface enumeration returning ``(interface_name, ipv4)`` pairs."""
    commands: list[tuple[list[str], str]] = []
    if sys.platform == "darwin":
        if ifconfig := shutil.which("ifconfig"):
            commands.append(([ifconfig], "ifconfig"))
        if ip_bin := shutil.which("ip"):
            commands.append(([ip_bin, "-4", "-o", "addr", "show", "up"], "ip"))
    else:
        if ip_bin := shutil.which("ip"):
            commands.append(([ip_bin, "-4", "-o", "addr", "show", "up"], "ip"))
        if ifconfig := shutil.which("ifconfig"):
            commands.append(([ifconfig], "ifconfig"))
    for argv, kind in commands:
        try:
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=1.5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if proc.returncode != 0 or not proc.stdout:
            continue
        parsed = _parse_ifconfig_ipv4(proc.stdout) if kind == "ifconfig" else _parse_ip_addr_ipv4(proc.stdout)
        if parsed:
            return parsed
    return []


def _valid_private_ipv4(candidate: str) -> str | None:
    if not candidate or not is_private_lan_ip(candidate):
        return None
    try:
        addr = ipaddress.ip_address(candidate)
    except ValueError:
        return None
    return str(addr) if addr.version == 4 else None


def discover_lan_ipv4_addresses() -> list[str]:
    """Best-effort discovery of local private LAN IPv4 addresses without sending packets.

    Ranks physical LAN interfaces (``en*``, ``eth*``, ``wlan*``, ``wlp*``) ahead of
    tunnel/VPN interfaces (``utun*``, ``tun*``, ``ppp*``) and excludes internal link-local
    interfaces (``awdl*``, ``llw*``), gracefully falling back to UDP route-table probes.
    """
    physical: list[str] = []
    other_non_tunnel: list[str] = []
    tunnel_list: list[str] = []
    ignored_ips: set[str] = set()
    tunnel_ips: set[str] = set()

    for raw_iface, raw_ip in _discover_interface_ipv4s():
        iface = raw_iface.lower()
        ip_str = _valid_private_ipv4(raw_ip)
        if ip_str is None:
            continue
        if iface.startswith(_IGNORED_IFACE_PREFIXES):
            ignored_ips.add(ip_str)
            continue
        if iface.startswith(_TUNNEL_IFACE_PREFIXES):
            tunnel_ips.add(ip_str)
            if ip_str not in tunnel_list:
                tunnel_list.append(ip_str)
        elif iface.startswith(_PHYSICAL_IFACE_PREFIXES):
            if ip_str not in physical:
                physical.append(ip_str)
        else:
            if ip_str not in other_non_tunnel:
                other_non_tunnel.append(ip_str)

    # Route-table probe via unconnected UDP socket (no traffic is sent on the wire).
    # Probe the public default route (192.0.2.1) BEFORE 10.255.255.255 so a corporate
    # VPN 10/8 route does not outrank the host's primary Wi-Fi / Ethernet interface.
    probed: list[str] = []
    default_route_ip: str | None = None
    for idx, probe_target in enumerate((("192.0.2.1", 80), ("10.255.255.255", 1), ("100.64.0.1", 80))):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(probe_target)
            ip_str = _valid_private_ipv4(sock.getsockname()[0])
            if ip_str is not None:
                if idx == 0:
                    default_route_ip = ip_str
                if ip_str not in probed:
                    probed.append(ip_str)
        except OSError:
            pass
        finally:
            sock.close()

    # If the public default route uses a physical LAN NIC, promote that NIC to first place.
    if default_route_ip and default_route_ip in physical:
        physical.remove(default_route_ip)
        physical.insert(0, default_route_ip)

    found: list[str] = []

    def _add(candidate: str) -> None:
        ip_str = _valid_private_ipv4(candidate)
        if ip_str is None or ip_str in found or ip_str in ignored_ips:
            return
        found.append(ip_str)

    for ip_str in physical:
        _add(ip_str)
    for ip_str in probed:
        if ip_str not in tunnel_ips:
            _add(ip_str)
    for ip_str in other_non_tunnel:
        _add(ip_str)

    # Fallback: host address resolution.
    try:
        hostname = socket.gethostname()
        for family, _socktype, _proto, _canon, sockaddr in socket.getaddrinfo(hostname, None, socket.AF_INET):
            if family == socket.AF_INET and sockaddr:
                ip_str = str(sockaddr[0])
                if ip_str not in tunnel_ips:
                    _add(ip_str)
    except OSError:
        pass

    # Deprioritized tunnel / VPN IPs stay at the very end so physical LAN IPs always win.
    for ip_str in tunnel_list:
        _add(ip_str)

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


def _cert_and_key_reusable(
    cert_path: Path,
    key_path: Path,
    *,
    required_ips: Iterable[str] | None = None,
) -> bool:
    """True when existing self-signed cert and key match, cover current LAN IPs, and have sufficient validity."""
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
    if cert_pub != key_pub:
        return False

    check_ips = list(discover_lan_ipv4_addresses()) if required_ips is None else list(required_ips)
    if check_ips:
        try:
            san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            cert_ips = set(san.get_values_for_type(x509.IPAddress))
        except Exception:
            return False
        for raw_ip in check_ips:
            try:
                addr = ipaddress.ip_address(raw_ip.strip().partition("%")[0])
            except ValueError:
                continue
            if addr not in cert_ips:
                return False
    return True


def ensure_self_signed_cert(
    runtime_root: Path,
    *,
    extra_ips: Iterable[str] = (),
    extra_dns: Iterable[str] = (),
) -> tuple[Path, Path]:
    """Ensure ``<runtime_root>/tls/cert.pem`` and ``key.pem`` exist with mode ``0600``.

    Reuses an existing valid ECDSA P-256 certificate/key pair when it covers the host's
    current LAN IPv4 addresses; generates a fresh one when missing, mismatched, missing a
    new subnet IP in its SAN, or nearing expiration.
    """
    tls_dir = runtime_root / TLS_DIR_NAME
    cert_path = tls_dir / CERT_FILE_NAME
    key_path = tls_dir / KEY_FILE_NAME
    lan_ips = discover_lan_ipv4_addresses()
    extra_ip_list = list(extra_ips)

    if _cert_and_key_reusable(cert_path, key_path, required_ips=(*lan_ips, *extra_ip_list)):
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
    for lan_ip in lan_ips:
        _add_ip(lan_ip)
    mdns = local_mdns_hostname()
    if mdns:
        _add_dns(mdns)
    for raw_ip in extra_ip_list:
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
