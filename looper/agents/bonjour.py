"""Optional zero-dependency Bonjour/mDNS LAN discovery advertiser (``_looper._tcp``).

Uses platform-native tools when available:
- macOS: ``dns-sd -R <name> _looper._tcp local <port> ...``
- Linux: ``avahi-publish-service <name> _looper._tcp <port> ...`` (or ``avahi-publish -s``)

TXT records expose only ``scheme``, ``version``, ``port``, ``host`` (clean mDNS ``.local``
hostname, never ``.local.local``), and optional ``fp`` (full 64-character lowercase hex
SHA-256 fingerprint of the TLS leaf certificate). Never includes tokens or secrets. Missing
OS utilities or spawn failures degrade silently with an info log so ``looper serve`` always
starts cleanly.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import shutil
import socket
import sys
from collections.abc import Callable

import looper
from . import direct_tls

logger = logging.getLogger(__name__)

SERVICE_TYPE = "_looper._tcp"
SERVICE_DOMAIN = "local"


def _clean_mdns_host(raw: str | None) -> str | None:
    """Return a clean ``<host>.local`` name (never ``.local.local``), or ``None`` if unavailable."""
    if raw is None:
        return direct_tls.local_mdns_hostname()
    clean = raw.strip().rstrip(".").lower()
    if not clean:
        return None
    while clean.endswith(".local.local"):
        clean = clean[: -len(".local")]
    if not clean.endswith(".local"):
        clean = f"{clean}.local"
    return clean


def build_txt_records(
    *,
    scheme: str,
    version: str | None = None,
    port: int | None = None,
    host: str | None = None,
    cert_sha256: str | None = None,
) -> list[str]:
    """Build non-secret Bonjour TXT key=value pairs."""
    clean_scheme = "https" if scheme == "https" else "http"
    ver = (version or looper.__version__ or "0").strip()
    records = [f"scheme={clean_scheme}", f"version={ver}"]
    if port is not None:
        records.append(f"port={int(port)}")
    mdns_host = _clean_mdns_host(host)
    if mdns_host:
        records.append(f"host={mdns_host}")
    if cert_sha256:
        fp = cert_sha256.strip().lower()
        if fp:
            records.append(f"fp={fp}")
    return records


def build_advertise_command(
    *,
    service_name: str,
    port: int,
    scheme: str,
    version: str | None = None,
    host: str | None = None,
    cert_sha256: str | None = None,
    platform: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> tuple[str, list[str]] | None:
    """Resolve the OS mDNS publisher command, or ``None`` when no supported tool is installed."""
    plat = platform or sys.platform
    name = (service_name or socket.gethostname() or "looper").strip()
    if len(name) > 63:
        name = name[:63]
    txt = build_txt_records(scheme=scheme, version=version, port=port, host=host, cert_sha256=cert_sha256)

    if plat == "darwin":
        tool = which("dns-sd")
        if tool:
            return "dns-sd", [tool, "-R", name, SERVICE_TYPE, SERVICE_DOMAIN, str(int(port)), *txt]
        return None

    for candidate, extra_args in (("avahi-publish-service", []), ("avahi-publish", ["-s"]), ("dns-sd", ["-R"])):
        tool = which(candidate)
        if not tool:
            continue
        if candidate == "dns-sd":
            return candidate, [tool, "-R", name, SERVICE_TYPE, SERVICE_DOMAIN, str(int(port)), *txt]
        return candidate, [tool, *extra_args, name, SERVICE_TYPE, str(int(port)), *txt]
    return None


class BonjourBroadcaster:
    """Manages a child mDNS advertiser subprocess for ``_looper._tcp``."""

    def __init__(
        self,
        *,
        platform: str | None = None,
        which: Callable[[str], str | None] = shutil.which,
    ) -> None:
        self._platform = platform
        self._which = which
        self._proc: asyncio.subprocess.Process | None = None
        self._tool: str | None = None
        self._cmd: list[str] | None = None

    @property
    def active(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    @property
    def tool(self) -> str | None:
        return self._tool if self.active else None

    async def start(
        self,
        *,
        service_name: str,
        port: int,
        scheme: str,
        version: str | None = None,
        host: str | None = None,
        cert_sha256: str | None = None,
    ) -> bool:
        """Start (or update) ``_looper._tcp`` advertising. Returns True if running."""
        resolved = build_advertise_command(
            service_name=service_name,
            port=port,
            scheme=scheme,
            version=version,
            host=host,
            cert_sha256=cert_sha256,
            platform=self._platform,
            which=self._which,
        )
        if resolved is None:
            await self.stop()
            logger.info("bonjour_unavailable reason=no_mdns_tool service_type=%s", SERVICE_TYPE)
            return False

        tool_name, cmd = resolved
        if self.active and self._cmd == cmd:
            return True

        await self.stop()
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError as exc:
            logger.info("bonjour_start_failed tool=%s error=%s", tool_name, exc)
            return False

        self._proc = proc
        self._tool = tool_name
        self._cmd = cmd
        logger.info("bonjour_started tool=%s service=%s port=%d scheme=%s", tool_name, SERVICE_TYPE, port, scheme)
        return True

    async def stop(self) -> None:
        """Stop any running mDNS advertiser subprocess without raising."""
        proc = self._proc
        self._proc = None
        self._tool = None
        self._cmd = None
        if proc is None or proc.returncode is not None:
            return
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.terminate()
        try:
            async with asyncio.timeout(2.0):
                await proc.wait()
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.kill()
            with contextlib.suppress(Exception):
                async with asyncio.timeout(1.0):
                    await proc.wait()
        except Exception:
            pass
        logger.info("bonjour_stopped")
