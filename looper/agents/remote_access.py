"""Unified remote-access controller for direct LAN/public connections and optional Relay.

Persists non-secret settings to ``<runtime_root>/remote-access.json`` (mode ``0600``,
atomic write) and stores the optional Relay bearer token separately in
``<runtime_root>/relay-token`` (mode ``0600``, atomic write). Secrets are never written
to ``remote-access.json``, never logged, and never echoed by ``status_snapshot()``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import secrets
import socket
import ssl
import time
import urllib.parse
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Literal

from ..relay.client import (
    RelayClient,
    RelayClientConfig,
    RelayEnrollError,
    enroll_remote,
    normalize_relay_transport,
)
from ..relay.protocol import validate_slug
from . import direct_tls
from .bonjour import BonjourBroadcaster
from .mobile_auth import is_private_lan_ip
from .request_guard import ip_address, is_loopback

logger = logging.getLogger(__name__)

CONFIG_FILE_NAME = "remote-access.json"
RELAY_TOKEN_FILE_NAME = "relay-token"
RELAY_HEADERS_FILE_NAME = "relay-headers.json"
RELAY_DISCONNECT_WARN_SECONDS = 120.0

PairingMode = Literal["both", "direct", "relay"]
EndpointKind = Literal["direct_lan", "direct_public", "relay"]


def _write_atomic_0600(path: Path, data: bytes) -> None:
    """Atomically write ``data`` to ``path`` with ``0600`` permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}-{secrets.token_hex(12)}.tmp"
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


def _format_host_for_url(host: str) -> str:
    clean = host.strip()
    if ":" in clean and not clean.startswith("["):
        return f"[{clean}]"
    return clean


def _validate_http_url(raw: str, *, field_name: str = "public_url") -> str:
    url = raw.strip().rstrip("/")
    if not url:
        return ""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        raise ValueError(f"{field_name} must be a valid http:// or https:// URL")
    return url


def _extract_relay_base_path(raw_path: str) -> str:
    clean = (raw_path or "").rstrip("/")
    for suffix in ("/v1/tunnel", "/v1/enroll", "/tunnel", "/enroll"):
        if clean == suffix:
            return ""
        if clean.endswith(suffix):
            return clean[: -len(suffix)]
    return clean


def normalize_relay_ws_url(raw: str) -> str:
    """Normalize a user-supplied relay URL (http(s) or ws(s)) into ``ws(s)://<netloc><path>``."""
    value = raw.strip()
    if not value:
        return ""
    parsed = urllib.parse.urlsplit(value)
    scheme_map = {"wss": "wss", "ws": "ws", "https": "wss", "http": "ws"}
    scheme = scheme_map.get(parsed.scheme.lower())
    if scheme is None or not parsed.netloc or not parsed.hostname:
        raise ValueError(f"relay url must be a valid wss://, ws://, https://, or http:// URL, got {raw!r}")
    cleaned_path = parsed.path.rstrip("/") if parsed.path else ""
    if not cleaned_path:
        path = "/v1/tunnel"
    elif cleaned_path == "/v1/enroll" or cleaned_path.endswith("/v1/enroll"):
        path = cleaned_path[: -len("/v1/enroll")] + "/v1/tunnel"
    elif cleaned_path == "/enroll" or cleaned_path.endswith("/enroll"):
        path = cleaned_path[: -len("/enroll")] + "/tunnel"
    else:
        path = cleaned_path
    return urllib.parse.urlunsplit((scheme, parsed.netloc, path, "", ""))


def _validate_extra_headers(raw: Mapping[str, Any] | None) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError("extra_headers must be a mapping of header names to strings")
    cleaned: dict[str, str] = {}
    if len(raw) > 32:
        raise ValueError("extra_headers supports at most 32 headers")
    for k, v in raw.items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise ValueError("extra_headers keys and values must be strings")
        name = k.strip()
        val = v.strip()
        if not name or any(ch in name for ch in ("\r", "\n", ":", " ")):
            raise ValueError(f"invalid header name: {k!r}")
        if any(ch in val for ch in ("\r", "\n")):
            raise ValueError(f"invalid header value for {name!r}")
        cleaned[name] = val
    return cleaned


def _is_unspecified_bind(host: str) -> bool:
    clean = host.strip()
    if clean in ("", "0.0.0.0", "::", "[::]"):
        return True
    addr = ip_address(clean.strip("[]"))
    return addr is not None and addr.is_unspecified


class RemoteAccessController:
    """Owns direct-access policy, optional Bonjour advertising, and optional RelayClient lifecycle."""

    def __init__(
        self,
        *,
        runtime_root: Path | None,
        listen_host: str = "127.0.0.1",
        listen_port: int = 8767,
        tls_mode: direct_tls.TLSMode = "off",
        cert_sha256: str | None = None,
        cert_path: Path | None = None,
        server_name: str | None = None,
        dashboard_url: str | None = None,
        bonjour: BonjourBroadcaster | None = None,
        lan_ip_provider: Callable[[], list[str]] | None = None,
        relay_client_factory: Callable[[RelayClientConfig], RelayClient] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._runtime_root = runtime_root
        self._listen_host = listen_host
        self._listen_port = int(listen_port)
        self._tls_mode: direct_tls.TLSMode = tls_mode
        self._cert_sha256 = cert_sha256.lower() if cert_sha256 else None
        self._cert_path = cert_path
        self._server_name = server_name or socket.gethostname() or "looper"
        self._dashboard_url = (dashboard_url or "").strip().rstrip("/")
        self._bonjour = bonjour or BonjourBroadcaster()
        self._lan_ip_provider = lan_ip_provider or direct_tls.discover_lan_ipv4_addresses
        self._relay_client_factory = relay_client_factory or RelayClient
        self._clock = clock

        # Persisted direct settings (non-secret)
        self._direct_allow_private_lan_http: bool = False
        self._direct_public_url: str = ""
        self._direct_bonjour_enabled: bool = False

        # Persisted relay settings (non-secret; token & headers live separately in 0600 files)
        self._relay_enabled: bool = False
        self._relay_url: str = ""
        self._relay_slug: str = ""
        self._relay_public_url: str = ""
        self._relay_transport: str = "auto"
        self._relay_token: str = ""

        # Runtime relay client + optional test/dev overrides
        self._relay_client: RelayClient | None = None
        self._relay_connect_host: str | None = None
        self._relay_connect_port: int | None = None
        self._relay_verify: bool | ssl.SSLContext = True
        self._relay_extra_headers: dict[str, str] = {}
        self._relay_disconnected_since: float | None = None
        self._extra_public_hosts: set[str] = set()
        self._started: bool = False
        self._lock = asyncio.Lock()

        self._load_from_disk()

    @property
    def config_path(self) -> Path | None:
        return (self._runtime_root / CONFIG_FILE_NAME) if self._runtime_root is not None else None

    @property
    def relay_token_path(self) -> Path | None:
        return (self._runtime_root / RELAY_TOKEN_FILE_NAME) if self._runtime_root is not None else None

    @property
    def relay_headers_path(self) -> Path | None:
        return (self._runtime_root / RELAY_HEADERS_FILE_NAME) if self._runtime_root is not None else None

    @property
    def allow_private_lan_http(self) -> bool:
        return self._direct_allow_private_lan_http

    @property
    def tls_mode(self) -> direct_tls.TLSMode:
        return self._tls_mode

    @property
    def cert_sha256(self) -> str | None:
        return self._cert_sha256

    @property
    def scheme(self) -> str:
        return "https" if self._tls_mode in ("custom", "self_signed") else "http"

    @property
    def relay_client(self) -> RelayClient | None:
        return self._relay_client

    def _load_from_disk(self) -> None:
        cfg_path = self.config_path
        if cfg_path is not None and cfg_path.is_file():
            try:
                raw = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    direct = raw.get("direct")
                    if isinstance(direct, dict):
                        self._direct_allow_private_lan_http = bool(direct.get("allow_private_lan_http", False))
                        self._direct_public_url = str(direct.get("public_url") or "").strip().rstrip("/")
                        self._direct_bonjour_enabled = bool(direct.get("bonjour_enabled", False))
                    relay = raw.get("relay")
                    if isinstance(relay, dict):
                        self._relay_enabled = bool(relay.get("enabled", False))
                        self._relay_url = str(relay.get("url") or "").strip()
                        self._relay_slug = str(relay.get("slug") or "").strip().lower()
                        self._relay_public_url = str(relay.get("public_url") or "").strip().rstrip("/")
                        try:
                            self._relay_transport = normalize_relay_transport(relay.get("transport"))
                        except ValueError:
                            self._relay_transport = "auto"
            except Exception as exc:
                logger.warning("remote_access_config_load_failed path=%s error=%s", cfg_path, exc)

        tok_path = self.relay_token_path
        if tok_path is not None and tok_path.is_file():
            try:
                self._relay_token = tok_path.read_text(encoding="utf-8").strip()
            except OSError as exc:
                logger.warning("relay_token_load_failed path=%s error=%s", tok_path, exc)

        hdr_path = self.relay_headers_path
        if hdr_path is not None and hdr_path.is_file():
            try:
                raw_hdrs = json.loads(hdr_path.read_text(encoding="utf-8"))
                if isinstance(raw_hdrs, dict):
                    self._relay_extra_headers = _validate_extra_headers(raw_hdrs)
            except Exception as exc:
                logger.warning("relay_headers_load_failed path=%s error=%s", hdr_path, exc)

    def _save_config_to_disk(self) -> None:
        cfg_path = self.config_path
        if cfg_path is None:
            return
        payload = {
            "direct": {
                "allow_private_lan_http": self._direct_allow_private_lan_http,
                "public_url": self._direct_public_url,
                "bonjour_enabled": self._direct_bonjour_enabled,
            },
            "relay": {
                "enabled": self._relay_enabled,
                "url": self._relay_url,
                "slug": self._relay_slug,
                "public_url": self._relay_public_url,
                "transport": self._relay_transport,
            },
        }
        _write_atomic_0600(cfg_path, (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8"))

    def _save_relay_token_to_disk(self, token: str) -> None:
        self._relay_token = token.strip()
        tok_path = self.relay_token_path
        if tok_path is None:
            return
        _write_atomic_0600(tok_path, (self._relay_token + "\n").encode("utf-8"))

    def _save_relay_headers_to_disk(self, headers: dict[str, str]) -> None:
        self._relay_extra_headers = dict(headers)
        hdr_path = self.relay_headers_path
        if hdr_path is None:
            return
        if not headers:
            with contextlib.suppress(FileNotFoundError):
                hdr_path.unlink()
            return
        _write_atomic_0600(hdr_path, (json.dumps(headers, indent=2, sort_keys=True) + "\n").encode("utf-8"))

    def update_listener(
        self,
        listen_host: str,
        listen_port: int,
        *,
        tls_mode: direct_tls.TLSMode | None = None,
        cert_sha256: str | None = None,
        cert_path: Path | None = None,
    ) -> None:
        """Update resolved listener coordinates (e.g. after binding ephemeral port 0)."""
        self._listen_host = listen_host
        self._listen_port = int(listen_port)
        if tls_mode is not None:
            self._tls_mode = tls_mode
        if cert_sha256 is not None:
            self._cert_sha256 = cert_sha256.lower() if cert_sha256 else None
        if cert_path is not None:
            self._cert_path = cert_path

    def register_allowed_public_url(self, url: str | None) -> None:
        """Allow the hostname of a user-configured public/tunnel override URL in ``request_guard``."""
        clean = (url or "").strip()
        if not clean:
            return
        parsed = urllib.parse.urlsplit(clean)
        if parsed.scheme in ("http", "https") and parsed.hostname:
            self._extra_public_hosts.add(parsed.hostname.lower())

    def extra_allowed_hosts(self) -> tuple[str, ...]:
        """Dynamic Host-header names allowed by ``request_guard`` for configured endpoints / mDNS."""
        hosts: list[str] = []
        for candidate_url in (self._direct_public_url, self._relay_public_url):
            if candidate_url:
                parsed = urllib.parse.urlsplit(candidate_url)
                if parsed.hostname:
                    hosts.append(parsed.hostname.lower())
        hosts.extend(sorted(self._extra_public_hosts))
        if not is_loopback(self._listen_host):
            mdns = direct_tls.local_mdns_hostname()
            if mdns:
                hosts.append(mdns)
        return tuple(dict.fromkeys(hosts))

    async def start(self) -> None:
        async with self._lock:
            self._started = True
            await self._reconcile_bonjour_locked()
            await self._reconcile_relay_locked()

    async def stop(self) -> None:
        async with self._lock:
            self._started = False
            await self._stop_relay_locked()
            await self._bonjour.stop()

    async def _reconcile_bonjour_locked(self) -> None:
        should_advertise = self._direct_bonjour_enabled and not is_loopback(self._listen_host) and self._listen_port > 0
        if not should_advertise:
            await self._bonjour.stop()
            return
        await self._bonjour.start(
            service_name=self._server_name,
            port=self._listen_port,
            scheme=self.scheme,
            cert_sha256=self._cert_sha256,
        )

    def _local_forward_target(self) -> tuple[str, int, str, bool | ssl.SSLContext]:
        host = self._listen_host.strip()
        if host in ("", "0.0.0.0"):
            local_host = "127.0.0.1"
        elif host in ("::", "[::]"):
            local_host = "::1"
        else:
            local_host = host.strip("[]")
        local_scheme = self.scheme
        local_verify: bool | ssl.SSLContext = True
        if local_scheme == "https":
            if self._cert_path is not None and self._cert_path.is_file():
                ctx = ssl.create_default_context(cafile=str(self._cert_path))
                if self._tls_mode == "custom":
                    ctx.check_hostname = False
                local_verify = ctx
            else:
                local_verify = False
        return local_host, self._listen_port, local_scheme, local_verify

    async def _stop_relay_locked(self) -> None:
        client = self._relay_client
        self._relay_client = None
        self._relay_disconnected_since = None
        if client is not None:
            with contextlib.suppress(Exception):
                await client.stop()

    async def _reconcile_relay_locked(self) -> None:
        await self._stop_relay_locked()
        if not self._relay_enabled:
            return
        if not (self._relay_url and self._relay_slug and self._relay_token):
            logger.warning("relay_client_not_started reason=incomplete_config slug=%s", self._relay_slug or "-")
            return
        if self._listen_port <= 0:
            return
        local_host, local_port, local_scheme, local_verify = self._local_forward_target()
        cfg = RelayClientConfig(
            relay_url=self._relay_url,
            slug=self._relay_slug,
            token=self._relay_token,
            local_host=local_host,
            local_port=local_port,
            local_scheme=local_scheme,
            local_verify=local_verify,
            relay_verify=self._relay_verify,
            transport=self._relay_transport,
            public_url=self._relay_public_url or None,
            connect_host=self._relay_connect_host,
            connect_port=self._relay_connect_port,
            extra_headers=dict(self._relay_extra_headers),
        )
        client = self._relay_client_factory(cfg)
        self._relay_client = client
        self._relay_disconnected_since = self._clock()
        await client.start()

    def _listen_url(self) -> str:
        host = self._listen_host.strip()
        if host in ("", "0.0.0.0"):
            host = "127.0.0.1"
        elif host in ("::", "[::]"):
            host = "::1"
        return f"{self.scheme}://{_format_host_for_url(host)}:{self._listen_port}"

    def _lan_direct_urls(self) -> list[str]:
        if is_loopback(self._listen_host):
            return []
        if _is_unspecified_bind(self._listen_host):
            ips = self._lan_ip_provider()
            return [f"{self.scheme}://{_format_host_for_url(ip)}:{self._listen_port}" for ip in ips]
        return [f"{self.scheme}://{_format_host_for_url(self._listen_host)}:{self._listen_port}"]

    def advertised_direct_urls(self) -> list[str]:
        """All direct URLs this host listens on or advertises (LAN, loopback, or custom public)."""
        urls: list[str] = []
        for u in self._lan_direct_urls():
            if u not in urls:
                urls.append(u)
        if self._direct_public_url and self._direct_public_url not in urls:
            urls.append(self._direct_public_url)
        if not urls:
            urls.append(self._listen_url())
        return urls

    def _effective_relay_public_url(self) -> str:
        if self._relay_client is not None:
            snap = self._relay_client.status_snapshot()
            if snap.get("public_url"):
                return str(snap["public_url"]).rstrip("/")
        return self._relay_public_url

    def _direct_public_tls_pinned(self, url: str) -> bool:
        """True when self-signed TLS is active and ``url`` points directly to this host's TLS listener."""
        if self._tls_mode != "self_signed":
            return False
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname:
            return False
        host = parsed.hostname.lower()
        effective_port = parsed.port if parsed.port is not None else 443
        if effective_port == self._listen_port:
            return True
        mdns = direct_tls.local_mdns_hostname()
        if mdns and host == mdns:
            return True
        if is_loopback(host) or is_private_lan_ip(host):
            return True
        listen_clean = self._listen_host.strip().strip("[]").lower()
        return bool(listen_clean and not _is_unspecified_bind(listen_clean) and host == listen_clean)

    def recommended_endpoints(self) -> list[dict[str, Any]]:
        """Ordered remote endpoints: direct LAN/public first, optional Relay last."""
        endpoints: list[dict[str, Any]] = []
        seen: set[str] = set()

        def _add(url: str, kind: EndpointKind, tls_pinned: bool) -> None:
            clean = url.strip().rstrip("/")
            if not clean or clean in seen:
                return
            seen.add(clean)
            endpoints.append({"url": clean, "kind": kind, "tls_pinned": tls_pinned})

        # 1. Direct LAN endpoints (usable when native TLS is active or private LAN HTTP is allowed)
        lan_transport_usable = self._tls_mode != "off" or self._direct_allow_private_lan_http
        if lan_transport_usable:
            for lan_url in self._lan_direct_urls():
                _add(lan_url, "direct_lan", self._tls_mode == "self_signed")

        # 2. Direct Public HTTPS / reverse-proxy endpoint
        if self._direct_public_url:
            _add(self._direct_public_url, "direct_public", self._direct_public_tls_pinned(self._direct_public_url))
        elif self._dashboard_url.startswith("https://"):
            _add(self._dashboard_url, "direct_public", self._direct_public_tls_pinned(self._dashboard_url))

        # 3. Optional Relay fallback endpoint (only when enabled)
        if self._relay_enabled:
            relay_pub = self._effective_relay_public_url()
            if relay_pub:
                _add(relay_pub, "relay", False)

        # 4. Fallback to loopback listener (e.g. local dev / iOS Simulator)
        if not endpoints:
            _add(self._listen_url(), "direct_lan", self._tls_mode == "self_signed")

        return endpoints

    def _relay_status_snapshot(self) -> dict[str, Any]:
        if not self._relay_enabled:
            return {
                "enabled": False,
                "state": "disabled",
                "url": self._relay_url,
                "slug": self._relay_slug,
                "public_url": self._relay_public_url,
                "transport": self._relay_transport,
                "active_transport": None,
                "has_token": bool(self._relay_token),
                "has_extra_headers": bool(self._relay_extra_headers),
                "connected_since": None,
                "active_streams": 0,
                "reconnect_count": 0,
                "last_error": None,
            }
        if self._relay_client is None:
            return {
                "enabled": True,
                "state": "stopped",
                "url": self._relay_url,
                "slug": self._relay_slug,
                "public_url": self._relay_public_url,
                "transport": self._relay_transport,
                "active_transport": None,
                "has_token": bool(self._relay_token),
                "has_extra_headers": bool(self._relay_extra_headers),
                "connected_since": None,
                "active_streams": 0,
                "reconnect_count": 0,
                "last_error": None if self._relay_token else "missing_token",
            }
        snap = self._relay_client.status_snapshot()
        state = str(snap.get("state") or "stopped")
        if state == "connected":
            self._relay_disconnected_since = None
        elif self._relay_disconnected_since is None:
            self._relay_disconnected_since = self._clock()
        pub = str(snap.get("public_url") or self._relay_public_url or "").rstrip("/")
        if pub and pub != self._relay_public_url:
            self._relay_public_url = pub
        return {
            "enabled": True,
            "state": state,
            "url": self._relay_url,
            "slug": self._relay_slug,
            "public_url": pub,
            "transport": self._relay_transport,
            "active_transport": snap.get("active_transport"),
            "has_token": bool(self._relay_token),
            "has_extra_headers": bool(self._relay_extra_headers),
            "connected_since": snap.get("connected_since"),
            "active_streams": int(snap.get("active_streams") or 0),
            "reconnect_count": int(snap.get("reconnect_count") or 0),
            "last_error": snap.get("last_error"),
        }

    def status_snapshot(self) -> dict[str, Any]:
        """Read-only status payload for ``remote_access.status`` (never includes secrets)."""
        return {
            "direct": {
                "listen_host": self._listen_host,
                "listen_port": self._listen_port,
                "tls_mode": self._tls_mode,
                "cert_sha256": self._cert_sha256,
                "allow_private_lan_http": self._direct_allow_private_lan_http,
                "public_url": self._direct_public_url,
                "bonjour_enabled": self._direct_bonjour_enabled,
                "bonjour_active": self._bonjour.active,
                "loopback_only": is_loopback(self._listen_host),
                "advertised_urls": self.advertised_direct_urls(),
            },
            "relay": self._relay_status_snapshot(),
            "recommended_endpoints": self.recommended_endpoints(),
        }

    def health_check(self) -> dict[str, str] | None:
        """Optional ``system.status`` health check warning on Relay auth failure or prolonged disconnect."""
        if not self._relay_enabled:
            return None
        snap = self._relay_status_snapshot()
        state = snap["state"]
        if state == "auth_failed":
            return {
                "id": "remote_access_relay",
                "status": "warn",
                "label": "Remote Access Relay authentication failed",
                "detail": f"Relay tunnel for slug '{snap['slug']}' failed authentication ({snap['last_error'] or 'unauthorized'}).",
                "fix": "Re-join or update the Relay token in Settings -> Mobile Devices, or disable Relay.",
            }
        if state in ("connecting", "reconnecting") and self._relay_disconnected_since is not None:
            elapsed = self._clock() - self._relay_disconnected_since
            if elapsed >= RELAY_DISCONNECT_WARN_SECONDS:
                return {
                    "id": "remote_access_relay",
                    "status": "warn",
                    "label": "Remote Access Relay disconnected",
                    "detail": (
                        f"Relay tunnel for slug '{snap['slug']}' has been disconnected for "
                        f"{int(elapsed)}s ({snap['last_error'] or state})."
                    ),
                    "fix": "Verify Relay server reachability and logs, or disable Relay if unused.",
                }
        return None

    async def configure_direct(
        self,
        *,
        allow_private_lan_http: bool | None = None,
        public_url: str | None = None,
        bonjour_enabled: bool | None = None,
    ) -> dict[str, Any]:
        """Update direct access settings, persist to ``remote-access.json``, and reconcile Bonjour."""
        validated_public_url: str | None = None
        if public_url is not None:
            validated_public_url = _validate_http_url(public_url, field_name="public_url")

        async with self._lock:
            if allow_private_lan_http is not None:
                self._direct_allow_private_lan_http = bool(allow_private_lan_http)
            if validated_public_url is not None:
                self._direct_public_url = validated_public_url
            if bonjour_enabled is not None:
                self._direct_bonjour_enabled = bool(bonjour_enabled)
            self._save_config_to_disk()
            if self._started:
                await self._reconcile_bonjour_locked()
        return self.status_snapshot()

    async def configure_relay(
        self,
        *,
        enabled: bool | None = None,
        url: str | None = None,
        slug: str | None = None,
        token: str | None = None,
        public_url: str | None = None,
        transport: str | None = None,
        connect_host: str | None = None,
        connect_port: int | None = None,
        relay_verify: bool | ssl.SSLContext | None = None,
        extra_headers: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """Configure and hot-start/stop/reconnect the optional RelayClient without restarting ``looper serve``."""
        new_url = normalize_relay_ws_url(url) if url is not None else None
        new_slug: str | None = None
        if slug is not None:
            stripped_slug = slug.strip().lower()
            new_slug = validate_slug(stripped_slug) if stripped_slug else ""
        new_public_url = _validate_http_url(public_url, field_name="public_url") if public_url is not None else None
        new_token = token.strip() if (token is not None and token.strip()) else None
        new_transport = normalize_relay_transport(transport) if transport is not None else None
        new_headers = _validate_extra_headers(extra_headers) if extra_headers is not None else None

        async with self._lock:
            next_enabled = self._relay_enabled if enabled is None else bool(enabled)
            next_url = self._relay_url if new_url is None else new_url
            next_slug = self._relay_slug if new_slug is None else new_slug
            next_token = new_token if new_token is not None else self._relay_token
            next_public_url = self._relay_public_url if new_public_url is None else new_public_url
            next_transport = self._relay_transport if new_transport is None else new_transport

            if next_enabled:
                if not next_url:
                    raise ValueError("relay url is required when enabling relay")
                if not next_slug:
                    raise ValueError("relay slug is required when enabling relay")
                validate_slug(next_slug)
                if not next_token:
                    raise ValueError("relay token is required when enabling relay")

            self._relay_enabled = next_enabled
            self._relay_url = next_url
            self._relay_slug = next_slug
            self._relay_public_url = next_public_url
            self._relay_transport = next_transport
            if connect_host is not None:
                self._relay_connect_host = connect_host
            if connect_port is not None:
                self._relay_connect_port = connect_port
            if relay_verify is not None:
                self._relay_verify = relay_verify
            if new_headers is not None:
                self._save_relay_headers_to_disk(new_headers)
            if new_token is not None:
                self._save_relay_token_to_disk(new_token)
            self._save_config_to_disk()
            await self._reconcile_relay_locked()
        return self.status_snapshot()

    async def relay_join(
        self,
        relay_url: str,
        slug: str,
        join_secret: str,
        *,
        transport: str | None = None,
        connect_host: str | None = None,
        connect_port: int | None = None,
        relay_verify: bool | ssl.SSLContext = True,
        extra_headers: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """Self-enroll with a Relay node via ``POST [<base_path>]/v1/enroll``, save token ``0600``, and start tunnel."""
        clean_url = relay_url.strip()
        if not clean_url:
            raise ValueError("relay_url is required")
        normalized_ws = normalize_relay_ws_url(clean_url)
        validated_slug = validate_slug(slug.strip().lower())
        clean_secret = join_secret.strip()
        if not clean_secret:
            raise ValueError("join_secret is required")
        resolved_transport = normalize_relay_transport(transport) if transport is not None else self._relay_transport
        validated_headers = _validate_extra_headers(extra_headers) if extra_headers is not None else None

        enroll_target = clean_url
        if connect_host is not None and connect_port is not None:
            parsed_in = urllib.parse.urlsplit(clean_url)
            http_scheme = "https" if parsed_in.scheme.lower() in ("https", "wss") else "http"
            enroll_target = f"{http_scheme}://{_format_host_for_url(connect_host)}:{int(connect_port)}{parsed_in.path}"
            merged_headers = dict(validated_headers or {})
            if parsed_in.hostname and not any(k.lower() == "host" for k in merged_headers):
                merged_headers["Host"] = parsed_in.netloc
        else:
            merged_headers = dict(validated_headers or {})

        enrolled = await enroll_remote(
            enroll_target,
            validated_slug,
            clean_secret,
            extra_headers=merged_headers or None,
            verify=relay_verify,
        )
        token = str(enrolled["token"]).strip()
        public_url = str(enrolled.get("public_url") or "").strip().rstrip("/")

        # Choose the tunnel URL: preserve explicit ws:// / loopback port and custom base paths
        # (both when the server uses --base-path and when an outer reverse proxy strips the prefix).
        parsed_in = urllib.parse.urlsplit(clean_url)
        caller_base = _extract_relay_base_path(parsed_in.path)
        server_tunnel = str(enrolled.get("tunnel_url") or "").strip()
        if server_tunnel:
            srv_parsed = urllib.parse.urlsplit(normalize_relay_ws_url(server_tunnel))
            srv_path = srv_parsed.path or "/v1/tunnel"
        else:
            srv_parsed = None
            srv_path = f"{caller_base}/v1/tunnel" if caller_base else "/v1/tunnel"

        if caller_base and srv_path != caller_base and not srv_path.startswith(f"{caller_base}/"):
            effective_path = f"{caller_base}{srv_path}"
        else:
            effective_path = srv_path

        if parsed_in.scheme.lower() in ("ws", "http"):
            ws_scheme = "ws"
            if connect_host is None and is_loopback(parsed_in.hostname or "") and parsed_in.port is not None:
                netloc = parsed_in.netloc
            else:
                netloc = (srv_parsed.netloc if (srv_parsed and srv_parsed.netloc) else parsed_in.netloc)
        else:
            ws_scheme = "wss"
            netloc = (srv_parsed.netloc if (srv_parsed and srv_parsed.netloc) else parsed_in.netloc)
        tunnel_url = urllib.parse.urlunsplit((ws_scheme, netloc, effective_path, "", ""))

        if public_url and caller_base:
            pub_parsed = urllib.parse.urlsplit(public_url)
            if (
                pub_parsed.netloc == parsed_in.netloc
                and pub_parsed.path != caller_base
                and not pub_parsed.path.startswith(f"{caller_base}/")
            ):
                public_url = urllib.parse.urlunsplit(
                    (pub_parsed.scheme, pub_parsed.netloc, f"{caller_base}{pub_parsed.path}", "", "")
                ).rstrip("/")

        return await self.configure_relay(
            enabled=True,
            url=tunnel_url,
            slug=validated_slug,
            token=token,
            public_url=public_url,
            transport=resolved_transport,
            connect_host=connect_host,
            connect_port=connect_port,
            relay_verify=relay_verify,
            extra_headers=validated_headers,
        )

    def build_pairing_uri(
        self,
        code: str,
        *,
        public_url: str | None = None,
        mode: PairingMode = "both",
        label: str = "",
        server_name: str | None = None,
        legacy_public_url: str | None = None,
    ) -> dict[str, Any]:
        """Build a backwards-compatible multi-endpoint ``looper://pair`` URI.

        Format: ``looper://pair?url=<primary>&code=<code>&name=<name>[&alt=<ep2>...][&fp=<sha256>]``
        """
        if mode not in ("both", "direct", "relay"):
            raise ValueError(f"mode must be 'both', 'direct', or 'relay', got {mode!r}")

        resolved_name = (server_name or self._server_name or "looper").strip() or "looper"
        recommended = self.recommended_endpoints()
        explicit = _validate_http_url(public_url, field_name="public_url") if public_url is not None else ""
        legacy = _validate_http_url(legacy_public_url, field_name="public_url") if legacy_public_url else ""

        endpoints: list[dict[str, Any]] = []
        if explicit:
            matched = next((ep for ep in recommended if ep["url"] == explicit), None)
            primary = matched or {
                "url": explicit,
                "kind": "direct_public",
                "tls_pinned": self._direct_public_tls_pinned(explicit),
            }
            endpoints.append(primary)
            if mode == "both":
                for ep in recommended:
                    if ep["url"] != explicit and ep["kind"] == "relay":
                        endpoints.append(ep)
        else:
            if mode == "both":
                endpoints = list(recommended)
                # Preserve legacy saved public_url when server only has loopback fallback & no Relay.
                if (
                    legacy
                    and len(endpoints) == 1
                    and endpoints[0]["url"] == self._listen_url()
                    and is_loopback(self._listen_host)
                    and not self._direct_public_url
                    and not self._relay_enabled
                ):
                    endpoints = [
                        {
                            "url": legacy,
                            "kind": "direct_public",
                            "tls_pinned": self._direct_public_tls_pinned(legacy),
                        }
                    ]
            elif mode == "direct":
                endpoints = [ep for ep in recommended if ep["kind"] in ("direct_lan", "direct_public")]
                if not endpoints:
                    if legacy:
                        endpoints = [
                            {
                                "url": legacy,
                                "kind": "direct_public",
                                "tls_pinned": self._direct_public_tls_pinned(legacy),
                            }
                        ]
                    else:
                        endpoints = [
                            {
                                "url": self._listen_url(),
                                "kind": "direct_lan",
                                "tls_pinned": self._tls_mode == "self_signed",
                            }
                        ]
            else:  # mode == "relay"
                endpoints = [ep for ep in recommended if ep["kind"] == "relay"]
                if not endpoints:
                    raise ValueError("relay is not enabled or has no public URL")

        primary_url = endpoints[0]["url"]
        params: list[tuple[str, str]] = [
            ("url", primary_url),
            ("code", code),
            ("name", resolved_name),
        ]
        for ep in endpoints[1:]:
            params.append(("alt", ep["url"]))
        params.append(("ek", ",".join(ep["kind"] for ep in endpoints)))

        include_fp: str | None = None
        if self._tls_mode == "self_signed" and self._cert_sha256 and any(ep["tls_pinned"] for ep in endpoints):
            include_fp = self._cert_sha256
            params.append(("fp", include_fp))

        query = urllib.parse.urlencode(params, safe=",", quote_via=urllib.parse.quote)
        primary_host = urllib.parse.urlsplit(primary_url).hostname or ""
        return {
            "pairing_uri": f"looper://pair?{query}",
            "server_url": primary_url,
            "server_name": resolved_name,
            "endpoints": endpoints,
            "cert_sha256": include_fp,
            "loopback_only": is_loopback(primary_host),
            "label": label,
        }


__all__ = [
    "CONFIG_FILE_NAME",
    "EndpointKind",
    "PairingMode",
    "RELAY_HEADERS_FILE_NAME",
    "RELAY_TOKEN_FILE_NAME",
    "RemoteAccessController",
    "RelayEnrollError",
    "normalize_relay_ws_url",
]
