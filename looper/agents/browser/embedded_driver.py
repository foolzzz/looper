"""Dual-backend embedded browser router (Electron loopback bridge + Playwright fallback).

Security boundaries:
- The Electron desktop host bridge is strictly restricted to loopback (``127.0.0.1`` / ``::1``)
  and requires a per-session Bearer token; non-loopback bridge URLs are rejected fail-closed.
- When no desktop host is registered or reachable, all operations transparently fall back to
  Mode A ``PlaywrightBrowserDriver`` (or an injected ``FakeBrowserDriver`` in tests) with the
  exact same telemetry, intercept, ``expect_url``, and untrusted-fence guarantees.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .driver import BrowserDriver, BrowserDriverError
from .telemetry import ConsoleEntry, InterceptRule, NetworkEntry, validate_intercept_rule

logger = logging.getLogger(__name__)

BRIDGE_TIMEOUT_SECONDS = 10.0
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


@dataclass(frozen=True)
class ElectronBridgeConfig:
    """Loopback-only authenticated control channel to Electron ``EmbeddedBrowserManager``."""

    base_url: str
    bearer_token: str

    def __post_init__(self) -> None:
        parsed = urllib.parse.urlsplit(self.base_url.strip())
        if parsed.scheme not in ("http", "https"):
            raise ValueError("Electron bridge URL must use http or https")
        host = (parsed.hostname or "").strip().lower()
        if host not in _LOOPBACK_HOSTS:
            raise ValueError(f"Electron bridge must bind loopback only (got host {host!r})")
        if not self.bearer_token or len(self.bearer_token.strip()) < 16:
            raise ValueError("Electron bridge requires a non-empty Bearer token (>= 16 chars)")


def _sync_bridge_post(config: ElectronBridgeConfig, path: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    url = config.base_url.rstrip("/") + "/" + path.lstrip("/")
    body = json.dumps(dict(payload), ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {config.bearer_token}",
        },
    )
    with urllib.request.urlopen(req, timeout=BRIDGE_TIMEOUT_SECONDS) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    parsed = json.loads(raw) if raw else {}
    if not isinstance(parsed, dict):
        raise BrowserDriverError("bridge_invalid_response", "Electron bridge returned non-object payload")
    return parsed


class EmbeddedBrowserRouter:
    """Transparent router between Electron ``WebContentsView`` bridge and Mode A ``BrowserDriver``."""

    def __init__(
        self,
        fallback_driver: BrowserDriver,
        *,
        electron_bridge: ElectronBridgeConfig | None = None,
    ) -> None:
        self._fallback = fallback_driver
        self._bridge = electron_bridge
        # Maps embedded tab_id -> (backend_kind, session_key, driver_tab_id, worktree_key, profile_id)
        self._tab_routes: dict[str, dict[str, Any]] = {}

    @property
    def fallback_driver(self) -> BrowserDriver:
        return self._fallback

    @property
    def has_electron_bridge(self) -> bool:
        return self._bridge is not None

    def set_electron_bridge(self, config: ElectronBridgeConfig | None) -> None:
        self._bridge = config

    def register_route(
        self,
        *,
        tab_id: str,
        backend_kind: str,
        session_key: str,
        driver_tab_id: str,
        worktree_key: str,
        profile_id: str = "default",
    ) -> None:
        self._tab_routes[tab_id] = {
            "tab_id": tab_id,
            "backend_kind": backend_kind,
            "session_key": session_key,
            "driver_tab_id": driver_tab_id,
            "worktree_key": worktree_key,
            "profile_id": profile_id,
        }

    def get_route(self, tab_id: str) -> dict[str, Any] | None:
        route = self._tab_routes.get(tab_id)
        return dict(route) if route is not None else None

    def unregister_route(self, tab_id: str) -> None:
        self._tab_routes.pop(tab_id, None)

    async def _call_bridge(self, path: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        if self._bridge is None:
            raise BrowserDriverError("bridge_unavailable", "Electron embedded browser host is not connected")
        try:
            async with asyncio.timeout(BRIDGE_TIMEOUT_SECONDS):
                return await asyncio.to_thread(_sync_bridge_post, self._bridge, path, payload)
        except TimeoutError:
            raise BrowserDriverError("timeout", "Electron embedded browser bridge timed out") from None
        except BrowserDriverError:
            raise
        except Exception as exc:
            raise BrowserDriverError("bridge_unavailable", f"Electron bridge call failed: {exc}") from None

    async def open_embedded_tab(
        self,
        *,
        tab_id: str,
        worktree_key: str,
        session_key: str,
        profile_id: str,
        url: str,
        prefer_electron: bool = True,
    ) -> dict[str, Any]:
        if prefer_electron and self._bridge is not None:
            try:
                res = await self._call_bridge(
                    "/tabs/open",
                    {
                        "tab_id": tab_id,
                        "worktree_key": worktree_key,
                        "session_key": session_key,
                        "profile_id": profile_id,
                        "url": url,
                    },
                )
                if res.get("ok"):
                    self.register_route(
                        tab_id=tab_id,
                        backend_kind="electron_view",
                        session_key=session_key,
                        driver_tab_id=str(res.get("driver_tab_id") or tab_id),
                        worktree_key=worktree_key,
                        profile_id=profile_id,
                    )
                    return {
                        "tab_id": tab_id,
                        "backend_kind": "electron_view",
                        "url": str(res.get("url") or url),
                        "title": str(res.get("title") or ""),
                    }
            except BrowserDriverError:
                logger.warning("Electron bridge unavailable; falling back to Playwright driver", exc_info=True)

        nav = await self._fallback.open_tab(session_key, url)
        self.register_route(
            tab_id=tab_id,
            backend_kind="playwright",
            session_key=session_key,
            driver_tab_id=nav.tab_id,
            worktree_key=worktree_key,
            profile_id=profile_id,
        )
        return {
            "tab_id": tab_id,
            "backend_kind": "playwright",
            "driver_tab_id": nav.tab_id,
            "url": nav.url,
            "title": nav.title,
        }

    async def close_embedded_tab(self, tab_id: str) -> None:
        route = self._tab_routes.pop(tab_id, None)
        if route is None:
            return
        if route["backend_kind"] == "electron_view" and self._bridge is not None:
            try:
                await self._call_bridge("/tabs/close", {"tab_id": tab_id})
            except BrowserDriverError:
                logger.debug("Ignoring Electron bridge close error for %s", tab_id, exc_info=True)
            return
        try:
            await self._fallback.remove_intercept_rule(route["session_key"], route["driver_tab_id"], None)
        except Exception:
            pass
        try:
            await self._fallback.close_tab(route["session_key"], route["driver_tab_id"])
        except BrowserDriverError:
            pass

    async def capture_frame(self, tab_id: str, *, full_page: bool = False) -> dict[str, Any]:
        """Return a redacted viewport (or full-page) PNG frame encoded as base64 for Web fallback view."""
        route = self._tab_routes.get(tab_id)
        if route is None:
            raise BrowserDriverError("tab_not_found", f"Embedded tab {tab_id!r} is not active")
        if route["backend_kind"] == "electron_view" and self._bridge is not None:
            res = await self._call_bridge("/tabs/frame", {"tab_id": tab_id, "full_page": bool(full_page)})
            return {
                "tab_id": tab_id,
                "url": str(res.get("url") or ""),
                "title": str(res.get("title") or ""),
                "media_type": "image/png",
                "image_base64": str(res.get("image_base64") or ""),
            }
        driver_tab_id = route["driver_tab_id"]
        session_key = route["session_key"]
        png = await self._fallback.screenshot(session_key, driver_tab_id, full_page=full_page)
        url = await self._fallback.current_url(session_key, driver_tab_id)
        return {
            "tab_id": tab_id,
            "url": url,
            "title": "",
            "media_type": "image/png",
            "image_base64": base64.b64encode(png).decode("ascii"),
        }

    async def get_console(
        self,
        tab_id: str,
        *,
        level: str | None = None,
        since_seq: int = 0,
        limit: int = 200,
    ) -> list[ConsoleEntry]:
        route = self._tab_routes.get(tab_id)
        if route is None:
            return []
        if route["backend_kind"] == "electron_view" and self._bridge is not None:
            res = await self._call_bridge(
                "/tabs/console",
                {"tab_id": tab_id, "level": level, "since_seq": since_seq, "limit": limit},
            )
            return [
                ConsoleEntry(
                    entry_id=str(item.get("entry_id") or ""),
                    tab_id=tab_id,
                    seq=int(item.get("seq") or 0),
                    level=str(item.get("level") or "log"),
                    message_text=str(item.get("message_text") or ""),
                    source_url=str(item.get("source_url") or ""),
                    line_number=item.get("line_number"),
                    created_at=str(item.get("created_at") or ""),
                )
                for item in res.get("entries", ())
                if isinstance(item, Mapping)
            ]
        return await self._fallback.get_console_entries(
            route["session_key"],
            route["driver_tab_id"],
            level=level,
            since_seq=since_seq,
            limit=limit,
        )

    async def get_network(
        self,
        tab_id: str,
        *,
        status_gte: int | None = None,
        url_contains: str | None = None,
        since_seq: int = 0,
        limit: int = 200,
    ) -> list[NetworkEntry]:
        route = self._tab_routes.get(tab_id)
        if route is None:
            return []
        if route["backend_kind"] == "electron_view" and self._bridge is not None:
            res = await self._call_bridge(
                "/tabs/network",
                {
                    "tab_id": tab_id,
                    "status_gte": status_gte,
                    "url_contains": url_contains,
                    "since_seq": since_seq,
                    "limit": limit,
                },
            )
            return [
                NetworkEntry(
                    entry_id=str(item.get("entry_id") or ""),
                    tab_id=tab_id,
                    seq=int(item.get("seq") or 0),
                    method=str(item.get("method") or "GET"),
                    url=str(item.get("url") or ""),
                    resource_type=str(item.get("resource_type") or "fetch"),
                    status_code=item.get("status_code"),
                    duration_ms=item.get("duration_ms"),
                    error_text=str(item.get("error_text") or ""),
                    response_mime=str(item.get("response_mime") or ""),
                    body_preview=str(item.get("body_preview") or ""),
                    intercepted_by=item.get("intercepted_by"),
                    created_at=str(item.get("created_at") or ""),
                )
                for item in res.get("entries", ())
                if isinstance(item, Mapping)
            ]
        return await self._fallback.get_network_entries(
            route["session_key"],
            route["driver_tab_id"],
            status_gte=status_gte,
            url_contains=url_contains,
            since_seq=since_seq,
            limit=limit,
        )

    async def set_intercept(
        self,
        tab_id: str,
        *,
        url_pattern: str,
        action: str,
        method_filter: str | None = None,
        status_code: int | None = None,
        content_type: str = "application/json",
        response_body: str = "",
        delay_ms: int | None = None,
        enabled: bool = True,
        rule_id: str | None = None,
        allowed_hosts: Sequence[str] = (),
        login_url: str | None = None,
        login_hosts: Sequence[str] = (),
        enforce_allowlist: bool = True,
    ) -> InterceptRule:
        rule = validate_intercept_rule(
            tab_id=tab_id,
            url_pattern=url_pattern,
            action=action,
            method_filter=method_filter,
            status_code=status_code,
            content_type=content_type,
            response_body=response_body,
            delay_ms=delay_ms,
            enabled=enabled,
            rule_id=rule_id,
            allowed_hosts=allowed_hosts,
            login_url=login_url,
            login_hosts=login_hosts,
            enforce_allowlist=enforce_allowlist,
        )
        route = self._tab_routes.get(tab_id)
        if route is not None:
            if route["backend_kind"] == "electron_view" and self._bridge is not None:
                await self._call_bridge("/tabs/intercept/set", rule.to_dict())
            else:
                await self._fallback.set_intercept_rule(route["session_key"], route["driver_tab_id"], rule)
        return rule

    async def remove_intercept(self, tab_id: str, *, rule_id: str | None = None) -> int:
        route = self._tab_routes.get(tab_id)
        if route is None:
            return 0
        if route["backend_kind"] == "electron_view" and self._bridge is not None:
            res = await self._call_bridge("/tabs/intercept/remove", {"tab_id": tab_id, "rule_id": rule_id})
            return int(res.get("removed") or 0)
        return await self._fallback.remove_intercept_rule(route["session_key"], route["driver_tab_id"], rule_id)
