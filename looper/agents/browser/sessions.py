"""Managed browser Mode A session lifecycle, fail-closed audit, and bound confirmations."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import audit, browser_settings
from .driver import BrowserDriver, BrowserDriverError
from .playwright_driver import PlaywrightBrowserDriver
from .policy import (
    ALLOWED_PRESS_KEYS,
    ActionEffect,
    ElementFacts,
    PolicyOutcome,
    classify_effect,
    evaluate_policy,
    extract_host,
    resolve_href,
    url_matches_expected,
    validate_post_redirect,
    validate_ref,
    validate_url,
)
from .snapshot import (
    PageSnapshot,
    build_snapshot,
    compute_snapshot_delta,
    fence_console_entries,
    fence_network_entries,
    fence_web_content,
    redact_arguments,
)
from .telemetry import validate_intercept_rule
from .verifier import run_verification

logger = logging.getLogger(__name__)

MAX_ACTIONS_PER_SESSION = 200
MAX_READ_SCREENSHOTS_PER_SESSION = 50
MAX_DURATION_SECONDS = 3600.0  # 60 minutes
IDLE_CLOSE_SECONDS = 600.0  # 10 minutes (Mode A)
CONFIRMATION_TTL_SECONDS = 3600.0  # 1 hour (RFC D23)


@dataclass
class BrowserCaller:
    """Typed identity of the agent session invoking a browser tool."""

    owner_key: str  # stable per-session/per-run key isolating tabs and confirmations
    initiator: str  # "manager_turn" | "worker" | "planner" | "reviewer"
    task_id: str | None = None
    record_id: int | None = None
    read_only: bool = False
    supports_vision: bool = False
    query_read_hosts: tuple[str, ...] = ()


@dataclass
class _ActiveSession:
    session_id: int
    owner_key: str
    initiator: str
    task_id: str | None
    started_monotonic: float
    last_action_monotonic: float
    actions: int = 0
    read_screenshots: int = 0
    snapshot_chars: int = 0
    next_seq: int = 1
    tab_urls: dict[str, str] = field(default_factory=dict)
    tab_titles: dict[str, str] = field(default_factory=dict)
    tab_snapshots: dict[str, PageSnapshot] = field(default_factory=dict)
    tab_last_snapshot_text: dict[str, str] = field(default_factory=dict)
    tab_last_snapshot_url: dict[str, str] = field(default_factory=dict)
    generation: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass(frozen=True)
class PendingBrowserConfirmation:
    """Write confirmation bound to canonical redacted arguments, raw-args digest, and exact page state."""

    confirmation_id: str
    session_id: int
    action_id: int
    owner_key: str
    tool: str
    canonical_args_redacted: dict[str, Any]
    raw_arguments: dict[str, Any]
    raw_args_digest: str
    tab_id: str
    tab_url: str
    snapshot_hash: str
    effect: ActionEffect
    level: str
    purpose: str | None
    target: dict[str, Any] | None
    created_monotonic: float
    expires_monotonic: float
    generation: int
    summary: str


def _canonical_args_digest(arguments: Mapping[str, Any]) -> str:
    """Return a SHA-256 hex digest of the canonical JSON of raw arguments (never stored in plaintext)."""
    canonical = json.dumps(dict(arguments), sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _fence_title(title: str, url: str) -> str:
    """Wrap an untrusted page title inside the standard untrusted web content fence."""
    if not title:
        return ""
    fenced, _ = fence_web_content(title, url=url, max_chars=500)
    return fenced


def _ok(payload: Mapping[str, Any]) -> dict[str, Any]:
    return {"ok": True, **payload}


def _err(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "code": code, "message": message, **extra}


class BrowserRuntime:
    """Orchestrates Mode A managed browser sessions, policy, fail-closed audit, and confirmations."""

    def __init__(
        self,
        runtime_root: Path,
        *,
        driver: BrowserDriver | None = None,
        clock: Callable[[], float] = time.monotonic,
        max_actions: int = MAX_ACTIONS_PER_SESSION,
        max_read_screenshots: int = MAX_READ_SCREENSHOTS_PER_SESSION,
        max_duration_seconds: float = MAX_DURATION_SECONDS,
        idle_close_seconds: float = IDLE_CLOSE_SECONDS,
        confirmation_ttl_seconds: float = CONFIRMATION_TTL_SECONDS,
        pool: Any = None,
    ) -> None:
        self._runtime_root = Path(runtime_root)
        self._driver: BrowserDriver | None = driver
        self._clock = clock
        self._max_actions = max_actions
        self._max_read_screenshots = max_read_screenshots
        self._max_duration_seconds = max_duration_seconds
        self._idle_close_seconds = idle_close_seconds
        self._confirmation_ttl_seconds = confirmation_ttl_seconds
        self._pool = pool

        self._sessions: dict[str, _ActiveSession] = {}
        self._sessions_lock = asyncio.Lock()
        self._confirmations: dict[str, PendingBrowserConfirmation] = {}

    def _get_driver(self) -> BrowserDriver:
        if self._driver is None:
            self._driver = PlaywrightBrowserDriver(self._runtime_root)
        return self._driver

    def set_driver(self, driver: BrowserDriver) -> None:
        self._driver = driver

    async def close_session_for(self, owner_key: str, *, end_reason: str = "run_ended") -> None:
        session = self._sessions.pop(owner_key, None)
        if session is None:
            return
        self._drop_confirmations_for(session.session_id)
        if self._driver is not None:
            try:
                await self._driver.close_session_tabs(owner_key)
            except Exception:
                logger.debug("Ignoring tab cleanup error for %s", owner_key, exc_info=True)
        try:
            await audit.close_session(session.session_id, end_reason=end_reason, pool=self._pool)
        except Exception:
            logger.warning("Failed to close browser session %s in DB", session.session_id, exc_info=True)

    async def sweep_idle_sessions(self) -> int:
        now = self._clock()
        closed = 0
        for owner_key, session in list(self._sessions.items()):
            if now - session.last_action_monotonic >= self._idle_close_seconds:
                await self.close_session_for(owner_key, end_reason="idle")
                closed += 1
        return closed

    async def close(self) -> None:
        for owner_key in list(self._sessions):
            await self.close_session_for(owner_key, end_reason="server")
        if self._driver is not None:
            await self._driver.close()

    def _drop_confirmations_for(self, session_id: int) -> None:
        for cid in [key for key, item in self._confirmations.items() if item.session_id == session_id]:
            self._confirmations.pop(cid, None)

    async def _get_or_open_session(self, caller: BrowserCaller) -> tuple[_ActiveSession | None, dict[str, Any] | None]:
        async with self._sessions_lock:
            now = self._clock()
            current_gen = browser_settings.generation()
            session = self._sessions.get(caller.owner_key)
            if session is not None:
                if session.generation != current_gen:
                    await self.close_session_for(caller.owner_key, end_reason="operator")
                    session = None
                elif now - session.last_action_monotonic >= self._idle_close_seconds:
                    await self.close_session_for(caller.owner_key, end_reason="idle")
                    session = None
                elif now - session.started_monotonic >= self._max_duration_seconds:
                    await self.close_session_for(caller.owner_key, end_reason="limit_duration")
                    return None, _err(
                        "limit_duration", "Browser session reached the 60-minute duration limit and was closed"
                    )
                elif session.actions >= self._max_actions:
                    await self.close_session_for(caller.owner_key, end_reason="limit_actions")
                    return None, _err(
                        "limit_actions",
                        f"Browser session reached the {self._max_actions}-action limit and was closed",
                    )

            if session is None:
                try:
                    await audit.ensure_profile(pool=self._pool)
                    row = await audit.create_session(
                        mode="profile",
                        profile_id=audit.DEFAULT_PROFILE_ID,
                        initiator=caller.initiator,
                        record_id=caller.record_id,
                        task_id=caller.task_id,
                        pool=self._pool,
                    )
                except Exception as exc:
                    logger.warning("Could not create browser session audit row: %s", exc)
                    return None, _err(
                        "audit_unavailable", "Browser audit database is unavailable; action was not executed"
                    )
                session = _ActiveSession(
                    session_id=row["id"],
                    owner_key=caller.owner_key,
                    initiator=caller.initiator,
                    task_id=caller.task_id,
                    started_monotonic=now,
                    last_action_monotonic=now,
                    generation=current_gen,
                )
                self._sessions[caller.owner_key] = session
            return session, None

    async def _load_profile(self) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        try:
            profile = await audit.ensure_profile(pool=self._pool)
            return profile, None
        except Exception as exc:
            logger.warning("Could not read browser profile: %s", exc)
            return None, _err("audit_unavailable", "Browser profile/audit database is unavailable; action was not executed")

    async def _begin_audit(
        self,
        session: _ActiveSession,
        *,
        tool: str,
        arguments: Mapping[str, Any],
        url: str | None,
        target: Mapping[str, Any] | None,
        kind: str,
        effect: ActionEffect,
        purpose: str | None,
        level: str,
        decision: str,
        result: str = "pending",
        confirmation_id: str | None = None,
    ) -> tuple[int | None, int | None, dict[str, Any] | None]:
        """Insert the audit row BEFORE executing any action (fail-closed per RFC §5)."""
        seq = session.next_seq
        session.next_seq += 1
        try:
            row = await audit.insert_action(
                session_id=session.session_id,
                seq=seq,
                tool=tool,
                arguments=arguments,
                url=url,
                target=target,
                kind=kind,
                effect=effect.value,
                purpose=purpose,
                level=level,
                decision=decision,
                confirmation_id=confirmation_id,
                result=result,
                pool=self._pool,
            )
            return row["id"], seq, None
        except Exception as exc:
            session.next_seq -= 1
            logger.warning("Fail-closed: could not write browser_actions audit row: %s", exc)
            return None, None, _err("audit_unavailable", "Browser audit write failed; action was not executed")

    async def _finish_audit(
        self,
        session: _ActiveSession,
        action_id: int,
        *,
        result: str,
        decision: str | None = None,
        url: str | None = None,
        screenshots: Sequence[str] | None = None,
        started_monotonic: float,
        read_screenshot_delta: int = 0,
        snapshot_chars_delta: int = 0,
    ) -> None:
        duration_ms = max(0, int((self._clock() - started_monotonic) * 1000))
        session.actions += 1
        session.read_screenshots += read_screenshot_delta
        session.snapshot_chars += snapshot_chars_delta
        session.last_action_monotonic = self._clock()
        try:
            await audit.update_action_result(
                action_id,
                decision=decision,
                result=result,
                url=url,
                screenshots=screenshots,
                duration_ms=duration_ms,
                pool=self._pool,
            )
            await audit.update_session_counters(
                session.session_id,
                actions_delta=1,
                screenshots_delta=read_screenshot_delta,
                snapshot_chars_delta=snapshot_chars_delta,
                pool=self._pool,
            )
        except Exception:
            logger.warning("Could not finalize browser_actions row %s", action_id, exc_info=True)

    async def _check_post_redirect(
        self,
        session: _ActiveSession,
        profile: Mapping[str, Any],
        tab_id: str,
        final_url: str,
    ) -> dict[str, Any] | None:
        check = validate_post_redirect(
            final_url,
            allowed_hosts=profile["allowed_hosts"],
            external_web=bool(profile["external_web"]),
            login_url=profile.get("login_url"),
            login_hosts=profile["login_hosts"],
        )
        if check.allowed:
            return None
        if check.login_expired:
            try:
                await audit.set_login_state("login_required", pool=self._pool)
            except Exception:
                logger.warning("Could not mark browser profile login_required", exc_info=True)
            await self._get_driver().blank_or_close_tab(session.owner_key, tab_id)
            session.tab_urls.pop(tab_id, None)
            session.tab_titles.pop(tab_id, None)
            session.tab_snapshots.pop(tab_id, None)
            session.tab_last_snapshot_text.pop(tab_id, None)
            session.tab_last_snapshot_url.pop(tab_id, None)
            return _err("login_expired", check.message, final_url=final_url)
        # Redirected outside allowlist: close/blank tab and return domain_not_allowed.
        await self._get_driver().blank_or_close_tab(session.owner_key, tab_id)
        session.tab_urls.pop(tab_id, None)
        session.tab_titles.pop(tab_id, None)
        session.tab_snapshots.pop(tab_id, None)
        session.tab_last_snapshot_text.pop(tab_id, None)
        session.tab_last_snapshot_url.pop(tab_id, None)
        return _err(check.code, check.message, final_url=final_url)

    async def _ensure_fresh_snapshot(
        self,
        session: _ActiveSession,
        profile: Mapping[str, Any],
        tab_id: str,
    ) -> tuple[PageSnapshot | None, dict[str, Any] | None]:
        """Verify the tab's live URL is still allowed and return an up-to-date ``PageSnapshot``."""
        driver = self._get_driver()
        try:
            live_url = await driver.current_url(session.owner_key, tab_id)
        except BrowserDriverError as exc:
            return None, _err(exc.code, exc.message)

        redirect_err = await self._check_post_redirect(session, profile, tab_id, live_url)
        if redirect_err is not None:
            return None, redirect_err

        snap = session.tab_snapshots.get(tab_id)
        if snap is not None and snap.url == live_url:
            return snap, None

        try:
            raw = await driver.snapshot(session.owner_key, tab_id)
        except BrowserDriverError as exc:
            return None, _err(exc.code, exc.message)

        redirect_err = await self._check_post_redirect(session, profile, tab_id, raw.url)
        if redirect_err is not None:
            return None, redirect_err

        snap = build_snapshot(url=raw.url, title=raw.title, raw_elements=raw.elements)
        session.tab_snapshots[tab_id] = snap
        session.tab_urls[tab_id] = snap.url
        session.tab_titles[tab_id] = snap.title
        return snap, None

    async def call(self, caller: BrowserCaller, tool: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """Dispatch one of the 12 typed browser tools (never ``browser_confirm``)."""
        if not browser_settings.enabled():
            return _err("browser_disabled", "Managed browser capability is turned off")

        if tool == "browser_confirm":
            return _err(
                "forbidden",
                "Browser write confirmations can only be approved by the operator via /api/v1/browser/confirm",
            )

        profile, profile_err = await self._load_profile()
        if profile_err is not None or profile is None:
            return profile_err or _err("audit_unavailable", "Browser profile unavailable")

        if tool == "browser_status":
            return await self._status(caller, profile)

        # Fast-fail when login_required (RFC D5 / §4.9).
        if profile["login_state"] == "login_required":
            return _err(
                "login_expired",
                "Managed browser profile requires operator re-login before any browser action can run",
            )

        session, session_err = await self._get_or_open_session(caller)
        if session_err is not None or session is None:
            return session_err or _err("audit_unavailable", "Browser session unavailable")

        async with session.lock:
            if session.actions >= self._max_actions:
                await self.close_session_for(caller.owner_key, end_reason="limit_actions")
                return _err(
                    "limit_actions",
                    f"Browser session reached the {self._max_actions}-action limit and was closed",
                )
            if tool in ("browser_open", "browser_navigate"):
                return await self._open_or_navigate(caller, session, profile, tool, arguments)
            if tool == "browser_snapshot":
                return await self._snapshot(caller, session, profile, arguments)
            if tool == "browser_extract_text":
                return await self._extract_text(caller, session, profile, arguments)
            if tool == "browser_screenshot":
                return await self._screenshot(caller, session, profile, arguments)
            if tool == "browser_follow_link":
                return await self._follow_link(caller, session, profile, arguments)
            if tool in ("browser_click", "browser_fill", "browser_select", "browser_press"):
                return await self._interact(caller, session, profile, tool, arguments)
            if tool == "browser_close":
                return await self._close_tab(caller, session, profile, arguments)
            if tool in ("browser_console", "browser_network", "browser_intercept", "browser_verify_page"):
                if not browser_settings.embedded_enabled():
                    return _err("browser_embedded_disabled", "Embedded browser telemetry/verify capability is turned off")
                if tool == "browser_console":
                    return await self._console(caller, session, profile, arguments)
                if tool == "browser_network":
                    return await self._network(caller, session, profile, arguments)
                if tool == "browser_intercept":
                    return await self._intercept(caller, session, profile, arguments)
                return await self._verify_page(caller, session, profile, arguments)
            return _err("invalid_tool", f"Unknown browser tool: {tool!r}")

    def list_pending_confirmations(self) -> list[dict[str, Any]]:
        """Return redacted metadata for currently pending operator confirmations."""
        now = self._clock()
        items: list[dict[str, Any]] = []
        for pending in self._confirmations.values():
            if now > pending.expires_monotonic:
                continue
            items.append({
                "confirmation_id": pending.confirmation_id,
                "session_id": pending.session_id,
                "action_id": pending.action_id,
                "tool": pending.tool,
                "effect": pending.effect.value,
                "level": pending.level,
                "tab": pending.tab_id,
                "url": pending.tab_url,
                "snapshot_hash": pending.snapshot_hash,
                "canonical_args": pending.canonical_args_redacted,
                "args_digest": pending.raw_args_digest,
                "summary": pending.summary,
            })
        return items

    async def _status(self, caller: BrowserCaller, profile: Mapping[str, Any]) -> dict[str, Any]:
        session = self._sessions.get(caller.owner_key)
        raw_tabs = await self._get_driver().list_tabs(caller.owner_key) if self._driver is not None else []
        tabs = [
            {
                "tab": str(item.get("tab") or ""),
                "url": str(item.get("url") or ""),
                "title": _fence_title(str(item.get("title") or ""), str(item.get("url") or "")),
            }
            for item in raw_tabs
        ]
        remaining_actions = self._max_actions - (session.actions if session else 0)
        remaining_screenshots = self._max_read_screenshots - (session.read_screenshots if session else 0)
        return _ok({
            "mode": "profile",
            "profile_id": profile["id"],
            "login_state": profile["login_state"],
            "write_policy": profile["write_policy"],
            "allowed_hosts": profile["allowed_hosts"],
            "external_web": profile["external_web"],
            "tabs": tabs,
            "session_id": session.session_id if session else None,
            "remaining_actions": max(0, remaining_actions),
            "remaining_screenshots": max(0, remaining_screenshots),
        })

    async def _open_or_navigate(
        self,
        caller: BrowserCaller,
        session: _ActiveSession,
        profile: Mapping[str, Any],
        tool: str,
        arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        started = self._clock()
        raw_url = str(arguments.get("url") or "")
        tab_id = str(arguments.get("tab") or "") if tool == "browser_navigate" else ""
        check = validate_url(
            raw_url,
            allowed_hosts=profile["allowed_hosts"],
            external_web=bool(profile["external_web"]),
        )
        effect = classify_effect(tool, url=raw_url)
        if not check.allowed:
            action_id, _seq, audit_err = await self._begin_audit(
                session,
                tool=tool,
                arguments=redact_arguments(tool, arguments),
                url=raw_url,
                target=None,
                kind="read" if effect is ActionEffect.READ else "write",
                effect=effect,
                purpose=None,
                level="external",
                decision="refused",
                result=check.code,
            )
            if audit_err is not None:
                return audit_err
            assert action_id is not None
            await self._finish_audit(session, action_id, result=check.code, started_monotonic=started)
            return _err(check.code, check.message)

        decision = evaluate_policy(
            effect,
            write_policy=profile["write_policy"],
            host=check.host,
            allowed_hosts=profile["allowed_hosts"],
            write_hosts=profile["write_hosts"],
            query_read_hosts=caller.query_read_hosts,
            read_only_role=caller.read_only,
        )
        if decision.outcome is PolicyOutcome.REFUSE:
            action_id, _seq, audit_err = await self._begin_audit(
                session,
                tool=tool,
                arguments=redact_arguments(tool, arguments),
                url=check.normalized_url,
                target=None,
                kind=decision.kind,
                effect=decision.effect,
                purpose=None,
                level=decision.level.value,
                decision="refused",
                result=decision.code,
            )
            if audit_err is not None:
                return audit_err
            assert action_id is not None
            await self._finish_audit(session, action_id, result=decision.code, started_monotonic=started)
            return _err(decision.code, decision.reason)

        if decision.outcome is PolicyOutcome.CONFIRM:
            bound_url = check.normalized_url
            bound_hash = f"url:{check.normalized_url}"
            if tab_id:
                snap, snap_err = await self._ensure_fresh_snapshot(session, profile, tab_id)
                if snap_err is not None or snap is None:
                    return snap_err or _err("tab_not_found", f"Tab {tab_id!r} could not be snapshotted")
                bound_url = snap.url
                bound_hash = snap.snapshot_hash
            return await self._register_confirmation(
                caller=caller,
                session=session,
                tool=tool,
                arguments=arguments,
                redacted_args=redact_arguments(tool, arguments),
                tab_id=tab_id or "new",
                tab_url=bound_url,
                snapshot_hash=bound_hash,
                decision=decision,
                purpose=None,
                target={"url": check.normalized_url},
                started_monotonic=started,
            )

        action_id, seq, audit_err = await self._begin_audit(
            session,
            tool=tool,
            arguments=redact_arguments(tool, arguments),
            url=check.normalized_url,
            target=None,
            kind=decision.kind,
            effect=decision.effect,
            purpose=None,
            level=decision.level.value,
            decision="allowed",
        )
        if audit_err is not None:
            return audit_err
        assert action_id is not None and seq is not None

        screenshots: list[str] = []
        if decision.kind == "write" and tab_id:
            before_path, shot_err = await self._capture_mandatory_screenshot(session, tab_id, seq, "before")
            if shot_err is not None:
                await self._finish_audit(session, action_id, result="screenshot_unavailable", started_monotonic=started)
                return shot_err
            assert before_path is not None
            screenshots.append(before_path)

        try:
            driver = self._get_driver()
            if tool == "browser_open":
                nav = await driver.open_tab(session.owner_key, check.normalized_url)
            else:
                nav = await driver.navigate(session.owner_key, tab_id, check.normalized_url)
        except BrowserDriverError as exc:
            await self._finish_audit(session, action_id, result=exc.code, screenshots=screenshots, started_monotonic=started)
            return _err(exc.code, exc.message, action_id=action_id)

        # Always check post-redirect allowlist/login before reporting HTTP 5xx.
        redirect_err = await self._check_post_redirect(session, profile, nav.tab_id, nav.url)
        if redirect_err is not None:
            await self._finish_audit(
                session, action_id, result=redirect_err["code"], url=nav.url, screenshots=screenshots, started_monotonic=started
            )
            return {**redirect_err, "action_id": action_id}

        if nav.status_code >= 500:
            if tool == "browser_open":
                await self._get_driver().blank_or_close_tab(session.owner_key, nav.tab_id)
                session.tab_urls.pop(nav.tab_id, None)
                session.tab_titles.pop(nav.tab_id, None)
                session.tab_snapshots.pop(nav.tab_id, None)
            await self._finish_audit(
                session, action_id, result="site_error", url=nav.url, screenshots=screenshots, started_monotonic=started
            )
            return _err("site_error", f"Remote page returned HTTP {nav.status_code}", action_id=action_id)

        session.tab_urls[nav.tab_id] = nav.url
        session.tab_titles[nav.tab_id] = nav.title
        session.tab_snapshots.pop(nav.tab_id, None)

        if decision.kind == "write":
            after_path, _after_err = await self._capture_optional_screenshot(session, nav.tab_id, seq, "after")
            if after_path is not None:
                screenshots.append(after_path)

        await self._finish_audit(
            session, action_id, result="ok", url=nav.url, screenshots=screenshots, started_monotonic=started
        )
        return _ok({
            "action_id": action_id,
            "tab": nav.tab_id,
            "url": nav.url,
            "title": _fence_title(nav.title, nav.url),
            "effect": decision.effect.value,
        })

    async def _snapshot(
        self,
        caller: BrowserCaller,
        session: _ActiveSession,
        profile: Mapping[str, Any],
        arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        started = self._clock()
        tab_id = str(arguments.get("tab") or "")
        max_chars = arguments.get("max_chars")
        use_delta = bool(arguments.get("delta", False))
        url = session.tab_urls.get(tab_id)
        host = extract_host(url)
        decision = evaluate_policy(
            ActionEffect.READ,
            write_policy=profile["write_policy"],
            host=host,
            allowed_hosts=profile["allowed_hosts"],
            read_only_role=caller.read_only,
        )
        action_id, _seq, audit_err = await self._begin_audit(
            session,
            tool="browser_snapshot",
            arguments=redact_arguments("browser_snapshot", arguments),
            url=url,
            target=None,
            kind="read",
            effect=ActionEffect.READ,
            purpose=None,
            level=decision.level.value,
            decision="allowed",
        )
        if audit_err is not None:
            return audit_err
        assert action_id is not None

        try:
            raw = await self._get_driver().snapshot(session.owner_key, tab_id)
        except BrowserDriverError as exc:
            await self._finish_audit(session, action_id, result=exc.code, started_monotonic=started)
            return _err(exc.code, exc.message, action_id=action_id)

        redirect_err = await self._check_post_redirect(session, profile, tab_id, raw.url)
        if redirect_err is not None:
            await self._finish_audit(session, action_id, result=redirect_err["code"], url=raw.url, started_monotonic=started)
            return {**redirect_err, "action_id": action_id}

        prev_text = session.tab_last_snapshot_text.get(tab_id, "")
        prev_url = session.tab_last_snapshot_url.get(tab_id, "")
        snap = build_snapshot(url=raw.url, title=raw.title, raw_elements=raw.elements, max_chars=max_chars)
        session.tab_urls[tab_id] = snap.url
        session.tab_titles[tab_id] = snap.title
        session.tab_snapshots[tab_id] = snap
        session.tab_last_snapshot_text[tab_id] = snap.raw_text
        session.tab_last_snapshot_url[tab_id] = snap.url

        if use_delta:
            body_text, is_delta = compute_snapshot_delta(
                prev_text,
                snap.raw_text,
                prev_url=prev_url,
                curr_url=snap.url,
            )
            if is_delta:
                content_text, content_truncated = fence_web_content(
                    body_text,
                    url=snap.url,
                    captured_at=snap.captured_at,
                    max_chars=max_chars,
                )
            else:
                content_text, content_truncated = snap.fenced_text, snap.truncated
        else:
            is_delta = False
            content_text, content_truncated = snap.fenced_text, snap.truncated

        await self._finish_audit(
            session,
            action_id,
            result="ok",
            url=snap.url,
            started_monotonic=started,
            snapshot_chars_delta=len(content_text),
        )
        return _ok({
            "action_id": action_id,
            "tab": tab_id,
            "url": snap.url,
            "title": _fence_title(snap.title, snap.url),
            "snapshot_hash": snap.snapshot_hash,
            "truncated": content_truncated,
            "content": content_text,
            "element_count": len(snap.elements),
            "is_delta": is_delta,
        })

    async def _extract_text(
        self,
        caller: BrowserCaller,
        session: _ActiveSession,
        profile: Mapping[str, Any],
        arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        started = self._clock()
        tab_id = str(arguments.get("tab") or "")
        ref = arguments.get("ref")
        if ref is not None:
            try:
                ref = validate_ref(ref)
            except ValueError as exc:
                return _err("invalid_ref", str(exc))
        max_chars = arguments.get("max_chars")
        url = session.tab_urls.get(tab_id)
        decision = evaluate_policy(
            ActionEffect.READ,
            write_policy=profile["write_policy"],
            host=extract_host(url),
            allowed_hosts=profile["allowed_hosts"],
            read_only_role=caller.read_only,
        )
        action_id, _seq, audit_err = await self._begin_audit(
            session,
            tool="browser_extract_text",
            arguments=redact_arguments("browser_extract_text", arguments),
            url=url,
            target={"ref": ref} if ref else None,
            kind="read",
            effect=ActionEffect.READ,
            purpose=None,
            level=decision.level.value,
            decision="allowed",
        )
        if audit_err is not None:
            return audit_err
        assert action_id is not None

        driver = self._get_driver()
        try:
            live_url = await driver.current_url(session.owner_key, tab_id)
        except BrowserDriverError as exc:
            await self._finish_audit(session, action_id, result=exc.code, started_monotonic=started)
            return _err(exc.code, exc.message, action_id=action_id)

        redirect_err = await self._check_post_redirect(session, profile, tab_id, live_url)
        if redirect_err is not None:
            await self._finish_audit(
                session, action_id, result=redirect_err["code"], url=live_url, started_monotonic=started
            )
            return {**redirect_err, "action_id": action_id}

        try:
            current_url, text = await driver.extract_text(session.owner_key, tab_id, ref=ref)
        except BrowserDriverError as exc:
            await self._finish_audit(session, action_id, result=exc.code, started_monotonic=started)
            return _err(exc.code, exc.message, action_id=action_id)

        redirect_err = await self._check_post_redirect(session, profile, tab_id, current_url)
        if redirect_err is not None:
            await self._finish_audit(
                session, action_id, result=redirect_err["code"], url=current_url, started_monotonic=started
            )
            return {**redirect_err, "action_id": action_id}

        session.tab_urls[tab_id] = current_url
        fenced, truncated = fence_web_content(text, url=current_url, max_chars=max_chars)
        await self._finish_audit(
            session,
            action_id,
            result="ok",
            url=current_url,
            started_monotonic=started,
            snapshot_chars_delta=len(fenced),
        )
        return _ok({
            "action_id": action_id,
            "tab": tab_id,
            "url": current_url,
            "truncated": truncated,
            "content": fenced,
        })

    async def _screenshot(
        self,
        caller: BrowserCaller,
        session: _ActiveSession,
        profile: Mapping[str, Any],
        arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        started = self._clock()
        if session.read_screenshots >= self._max_read_screenshots:
            return _err(
                "limit_screenshots",
                f"Browser session reached the {self._max_read_screenshots}-screenshot read limit",
            )
        tab_id = str(arguments.get("tab") or "")
        ref = arguments.get("ref")
        if ref is not None:
            try:
                ref = validate_ref(ref)
            except ValueError as exc:
                return _err("invalid_ref", str(exc))
        url = session.tab_urls.get(tab_id)
        decision = evaluate_policy(
            ActionEffect.READ,
            write_policy=profile["write_policy"],
            host=extract_host(url),
            allowed_hosts=profile["allowed_hosts"],
            read_only_role=caller.read_only,
        )
        action_id, seq, audit_err = await self._begin_audit(
            session,
            tool="browser_screenshot",
            arguments=redact_arguments("browser_screenshot", arguments),
            url=url,
            target={"ref": ref} if ref else None,
            kind="read",
            effect=ActionEffect.READ,
            purpose=None,
            level=decision.level.value,
            decision="allowed",
        )
        if audit_err is not None:
            return audit_err
        assert action_id is not None and seq is not None

        driver = self._get_driver()
        try:
            live_url = await driver.current_url(session.owner_key, tab_id)
        except BrowserDriverError as exc:
            await self._finish_audit(session, action_id, result=exc.code, started_monotonic=started)
            return _err(exc.code, exc.message, action_id=action_id)

        redirect_err = await self._check_post_redirect(session, profile, tab_id, live_url)
        if redirect_err is not None:
            await self._finish_audit(
                session, action_id, result=redirect_err["code"], url=live_url, started_monotonic=started
            )
            return {**redirect_err, "action_id": action_id}
        session.tab_urls[tab_id] = live_url
        url = live_url

        full_page = bool(arguments.get("full_page", False))
        try:
            png_bytes = await driver.screenshot(session.owner_key, tab_id, ref=ref, full_page=full_page)
        except BrowserDriverError as exc:
            await self._finish_audit(session, action_id, result=exc.code, started_monotonic=started)
            return _err(exc.code, exc.message, action_id=action_id)

        screenshots: list[str] = []
        saved_path: str | None = None
        save_note: str | None = None
        try:
            saved_path = await audit.write_audit_screenshot(self._runtime_root, session.session_id, seq, "", png_bytes)
            screenshots.append(saved_path)
        except Exception as exc:
            # RFC §5: read screenshots still return even if audit screenshot storage fails.
            logger.warning("Read screenshot storage failed for session %s seq %s: %s", session.session_id, seq, exc)
            save_note = "screenshot_storage_unavailable"

        await self._finish_audit(
            session,
            action_id,
            result="ok" if save_note is None else save_note,
            url=url,
            screenshots=screenshots,
            started_monotonic=started,
            read_screenshot_delta=1,
        )
        payload: dict[str, Any] = {
            "action_id": action_id,
            "tab": tab_id,
            "url": url,
            "screenshot_path": saved_path,
            "bytes": len(png_bytes),
        }
        if save_note is not None:
            payload["warning"] = save_note
        # RFC D21: only include image payload when the active profile supports vision.
        if caller.supports_vision:
            payload["image"] = {
                "media_type": "image/png",
                "data_base64": base64.b64encode(png_bytes).decode("ascii"),
            }
        else:
            payload["note"] = (
                "Image data omitted because the active profile does not declare vision support; "
                "use browser_snapshot or browser_extract_text."
            )
        return _ok(payload)

    async def _follow_link(
        self,
        caller: BrowserCaller,
        session: _ActiveSession,
        profile: Mapping[str, Any],
        arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        tab_id = str(arguments.get("tab") or "")
        try:
            ref = validate_ref(arguments.get("ref"))
        except ValueError as exc:
            return _err("invalid_ref", str(exc))
        snap = session.tab_snapshots.get(tab_id)
        element = snap.by_ref(ref) if snap is not None else None
        if element is None:
            return _err("element_not_found", f"Element {ref!r} not found in current snapshot; call browser_snapshot first")
        if element.role.lower() != "link" and element.tag.lower() != "a":
            return _err("invalid_target", f"Element {ref!r} is a {element.role!r}, not a link")
        if not element.href:
            return _err("invalid_target", f"Link {ref!r} has no href target")
        resolved = resolve_href(snap.url if snap is not None else (session.tab_urls.get(tab_id) or ""), element.href)
        return await self._open_or_navigate(
            caller,
            session,
            profile,
            "browser_navigate",
            {"tab": tab_id, "url": resolved},
        )

    async def _interact(
        self,
        caller: BrowserCaller,
        session: _ActiveSession,
        profile: Mapping[str, Any],
        tool: str,
        arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        started = self._clock()
        tab_id = str(arguments.get("tab") or "")
        purpose = arguments.get("purpose")
        purpose_text = str(purpose).strip() if isinstance(purpose, str) and purpose.strip() else None

        if tool == "browser_press":
            key = str(arguments.get("key") or "")
            if key not in ALLOWED_PRESS_KEYS:
                return _err(
                    "invalid_key",
                    f"Key {key!r} is not in the allowed key whitelist",
                )

        # Validate and normalize every supplied element ref up front before touching the driver or audit log.
        norm_args: dict[str, Any] = dict(arguments)
        if tool in ("browser_click", "browser_select"):
            try:
                norm_args["ref"] = validate_ref(arguments.get("ref"))
            except ValueError as exc:
                return _err("invalid_ref", str(exc))
        elif tool == "browser_fill":
            raw_fields = arguments.get("fields")
            if not isinstance(raw_fields, list):
                return _err("invalid", "fields must be a list of {ref, value} objects")
            normalized_fields: list[dict[str, Any]] = []
            for item in raw_fields:
                if not isinstance(item, Mapping):
                    return _err("invalid", "Each entry in fields must be an object with ref and value")
                try:
                    clean_ref = validate_ref(item.get("ref"))
                except ValueError as exc:
                    return _err("invalid_ref", str(exc))
                normalized_fields.append({**item, "ref": clean_ref})
            norm_args["fields"] = normalized_fields
            submit_ref_raw = arguments.get("submit")
            if submit_ref_raw is not None and submit_ref_raw != "":
                try:
                    norm_args["submit"] = validate_ref(submit_ref_raw)
                except ValueError as exc:
                    return _err("invalid_ref", str(exc))
        elif tool == "browser_press":
            raw_press_ref = arguments.get("ref")
            if raw_press_ref is not None and raw_press_ref != "":
                try:
                    norm_args["ref"] = validate_ref(raw_press_ref)
                except ValueError as exc:
                    return _err("invalid_ref", str(exc))

        arguments = norm_args

        # Pre-write expect_url guard: abort before snapshot/write if the tab drifted away from expected URL.
        expect_url = arguments.get("expect_url")
        if isinstance(expect_url, str) and expect_url.strip():
            try:
                live_url = await self._get_driver().current_url(session.owner_key, tab_id)
            except BrowserDriverError as exc:
                return _err(exc.code, exc.message)
            if not url_matches_expected(live_url, expect_url):
                return _err(
                    "url_mismatch",
                    f"Refusing {tool}: current URL {live_url!r} does not match expected {expect_url!r}",
                    expected_url=expect_url,
                    actual_url=live_url,
                )

        # Always ensure a fresh, post-redirect-verified snapshot BEFORE redaction, policy, and audit.
        snap, snap_err = await self._ensure_fresh_snapshot(session, profile, tab_id)
        if snap_err is not None or snap is None:
            return snap_err or _err("tab_not_found", f"Tab {tab_id!r} could not be snapshotted")

        if isinstance(expect_url, str) and expect_url.strip() and not url_matches_expected(snap.url, expect_url):
            return _err(
                "url_mismatch",
                f"Refusing {tool}: current URL {snap.url!r} does not match expected {expect_url!r}",
                expected_url=expect_url,
                actual_url=snap.url,
            )

        elements_by_ref = snap.element_map()
        tab_url = snap.url
        policy_host = extract_host(tab_url)
        redacted_args = redact_arguments(tool, arguments, elements_by_ref)

        target_element: ElementFacts | None = None
        target_info: dict[str, Any] | None = None
        target_url: str | None = tab_url
        has_submit = False

        if tool in ("browser_click", "browser_select"):
            ref = str(arguments["ref"])
            target_element = elements_by_ref.get(ref)
            if target_element is None:
                return _err(
                    "element_not_found",
                    f"Element {ref!r} is not present in the current snapshot; call browser_snapshot first",
                )
            target_info = {"ref": target_element.ref, "role": target_element.role, "name": target_element.name}
            if tool == "browser_click" and target_element.href:
                resolved_link = resolve_href(tab_url, target_element.href)
                target_info["href"] = resolved_link
                # Validate destination URL BEFORE executing or confirming.
                link_check = validate_url(
                    resolved_link,
                    allowed_hosts=profile["allowed_hosts"],
                    external_web=bool(profile["external_web"]),
                )
                if not link_check.allowed:
                    action_id, _seq, audit_err = await self._begin_audit(
                        session,
                        tool=tool,
                        arguments=redacted_args,
                        url=resolved_link,
                        target=target_info,
                        kind="read",
                        effect=ActionEffect.READ,
                        purpose=purpose_text,
                        level="external",
                        decision="refused",
                        result=link_check.code,
                    )
                    if audit_err is not None:
                        return audit_err
                    assert action_id is not None
                    await self._finish_audit(session, action_id, result=link_check.code, started_monotonic=started)
                    return _err(link_check.code, link_check.message, action_id=action_id)
                target_url = link_check.normalized_url
                policy_host = link_check.host
        elif tool == "browser_fill":
            submit_ref = arguments.get("submit")
            has_submit = isinstance(submit_ref, str) and bool(submit_ref.strip())
            field_refs: list[str] = []
            for item in arguments.get("fields") or ():
                ref = str(item["ref"])
                if ref not in elements_by_ref:
                    return _err(
                        "element_not_found",
                        f"Field element {ref!r} is not present in the current snapshot; call browser_snapshot first",
                    )
                field_refs.append(ref)
            if has_submit and str(submit_ref) not in elements_by_ref:
                return _err(
                    "element_not_found",
                    f"Submit element {submit_ref!r} is not present in the current snapshot; call browser_snapshot first",
                )
            target_info = {"fields": field_refs, "submit": str(submit_ref) if has_submit else None}
        elif tool == "browser_press":
            press_ref = arguments.get("ref")
            if isinstance(press_ref, str) and press_ref:
                target_element = elements_by_ref.get(press_ref)
                if target_element is None:
                    return _err(
                        "element_not_found",
                        f"Element {press_ref!r} is not present in the current snapshot; call browser_snapshot first",
                    )
                target_info = {
                    "key": str(arguments.get("key") or ""),
                    "ref": press_ref,
                    "role": target_element.role,
                    "tag": target_element.tag,
                }
            else:
                # Query live document.activeElement BEFORE classifying effect.
                try:
                    target_element = await self._get_driver().active_element(session.owner_key, tab_id)
                except BrowserDriverError as exc:
                    return _err(exc.code, exc.message)
                target_info = {
                    "key": str(arguments.get("key") or ""),
                    "active_ref": target_element.ref if target_element is not None else "",
                    "active_role": target_element.role if target_element is not None else "",
                    "active_tag": target_element.tag if target_element is not None else "",
                    "active_in_form": target_element.in_form if target_element is not None else False,
                }

        # Code computes ActionEffect strictly from typed facts; purpose is NEVER passed.
        effect = classify_effect(
            tool,
            url=target_url,
            element=target_element,
            key=str(arguments.get("key") or "") if tool == "browser_press" else None,
            has_submit=has_submit,
        )
        decision = evaluate_policy(
            effect,
            write_policy=profile["write_policy"],
            host=policy_host,
            allowed_hosts=profile["allowed_hosts"],
            write_hosts=profile["write_hosts"],
            query_read_hosts=caller.query_read_hosts,
            read_only_role=caller.read_only,
        )

        if decision.outcome is PolicyOutcome.REFUSE:
            action_id, _seq, audit_err = await self._begin_audit(
                session,
                tool=tool,
                arguments=redacted_args,
                url=tab_url,
                target=target_info,
                kind=decision.kind,
                effect=decision.effect,
                purpose=purpose_text,
                level=decision.level.value,
                decision="refused",
                result=decision.code,
            )
            if audit_err is not None:
                return audit_err
            assert action_id is not None
            await self._finish_audit(session, action_id, result=decision.code, started_monotonic=started)
            return _err(decision.code, decision.reason, effect=decision.effect.value, action_id=action_id)

        if decision.outcome is PolicyOutcome.CONFIRM:
            return await self._register_confirmation(
                caller=caller,
                session=session,
                tool=tool,
                arguments=arguments,
                redacted_args=redacted_args,
                tab_id=tab_id,
                tab_url=tab_url,
                snapshot_hash=snap.snapshot_hash,
                decision=decision,
                purpose=purpose_text,
                target=target_info,
                started_monotonic=started,
            )

        return await self._execute_interaction(
            session=session,
            profile=profile,
            tool=tool,
            arguments=arguments,
            redacted_args=redacted_args,
            tab_id=tab_id,
            tab_url=tab_url,
            decision=decision,
            audit_decision="allowed",
            purpose=purpose_text,
            target=target_info,
            started_monotonic=started,
        )

    async def _register_confirmation(
        self,
        *,
        caller: BrowserCaller,
        session: _ActiveSession,
        tool: str,
        arguments: Mapping[str, Any],
        redacted_args: dict[str, Any],
        tab_id: str,
        tab_url: str,
        snapshot_hash: str,
        decision: Any,
        purpose: str | None,
        target: dict[str, Any] | None,
        started_monotonic: float,
    ) -> dict[str, Any]:
        confirmation_id = f"bc-{uuid.uuid4().hex[:12]}"
        raw_args_copy = dict(arguments)
        raw_args_digest = _canonical_args_digest(raw_args_copy)
        action_id, seq, audit_err = await self._begin_audit(
            session,
            tool=tool,
            arguments=redacted_args,
            url=tab_url,
            target=target,
            kind=decision.kind,
            effect=decision.effect,
            purpose=purpose,
            level=decision.level.value,
            decision="pending",
            result="needs_confirmation",
            confirmation_id=confirmation_id,
        )
        if audit_err is not None:
            return audit_err
        assert action_id is not None and seq is not None

        preview_path: str | None = None
        if tab_id and tab_id != "new":
            preview_path, _err_ignored = await self._capture_optional_screenshot(session, tab_id, seq, "preview")

        now = self._clock()
        title = session.tab_titles.get(tab_id, "")
        host = extract_host(tab_url)
        summary_parts = [
            f"Tool: {tool} (effect={decision.effect.value})",
            f"Page: {title or tab_url} ({host})",
            f"Args: {redacted_args}",
        ]
        if purpose:
            summary_parts.append(f"Model stated purpose (untrusted): {purpose}")
        summary = " | ".join(summary_parts)

        pending = PendingBrowserConfirmation(
            confirmation_id=confirmation_id,
            session_id=session.session_id,
            action_id=action_id,
            owner_key=caller.owner_key,
            tool=tool,
            canonical_args_redacted=redacted_args,
            raw_arguments=raw_args_copy,
            raw_args_digest=raw_args_digest,
            tab_id=tab_id,
            tab_url=tab_url,
            snapshot_hash=snapshot_hash,
            effect=decision.effect,
            level=decision.level.value,
            purpose=purpose,
            target=target,
            created_monotonic=now,
            expires_monotonic=now + self._confirmation_ttl_seconds,
            generation=browser_settings.generation(),
            summary=summary,
        )
        self._confirmations[confirmation_id] = pending
        await self._finish_audit(
            session,
            action_id,
            decision="pending",
            result="needs_confirmation",
            url=tab_url,
            screenshots=[preview_path] if preview_path else [],
            started_monotonic=started_monotonic,
        )
        return {
            "ok": False,
            "status": "needs_confirmation",
            "code": "needs_confirmation",
            "confirmation_id": confirmation_id,
            "action_id": action_id,
            "effect": decision.effect.value,
            "level": decision.level.value,
            "tab": tab_id,
            "url": tab_url,
            "snapshot_hash": snapshot_hash,
            "canonical_args": redacted_args,
            "args_digest": raw_args_digest,
            "preview_screenshot": preview_path,
            "expires_in_seconds": int(self._confirmation_ttl_seconds),
            "summary": summary,
            "message": (
                "Operator confirmation is required before this browser action can execute. "
                "The operator must approve or decline via /api/v1/browser/confirm."
            ),
        }

    async def operator_confirm(
        self,
        confirmation_id: str,
        decision_choice: str,
        *,
        expected_args_digest: str | None = None,
    ) -> dict[str, Any]:
        """Operator-only confirmation handler (called exclusively by ``POST /api/v1/browser/confirm``)."""
        if not browser_settings.enabled():
            return _err("browser_disabled", "Managed browser capability is turned off")
        if decision_choice not in ("approve", "decline"):
            return _err("invalid", "decision must be 'approve' or 'decline'")

        profile, profile_err = await self._load_profile()
        if profile_err is not None or profile is None:
            return profile_err or _err("audit_unavailable", "Browser profile unavailable")
        if profile["login_state"] == "login_required":
            return _err(
                "login_expired",
                "Managed browser profile requires operator re-login before any browser action can run",
            )

        started = self._clock()
        pending = self._confirmations.pop(confirmation_id, None)
        if pending is None:
            return _err("not_found", f"No pending browser confirmation {confirmation_id!r}")

        session = self._sessions.get(pending.owner_key)
        if session is None or session.session_id != pending.session_id:
            try:
                await audit.update_action_result(pending.action_id, decision="expired", result="expired", pool=self._pool)
            except Exception:
                pass
            return _err("expired", "The browser session for this confirmation is no longer open")

        async with session.lock:
            if pending.generation != browser_settings.generation() or self._clock() > pending.expires_monotonic:
                try:
                    await audit.update_action_result(pending.action_id, decision="expired", result="expired", pool=self._pool)
                except Exception:
                    pass
                return _err("expired", "Confirmation expired; it did not execute. Do not retry without re-reading the page.")

            # Verify raw arguments digest integrity (never exposes secrets, prevents parameter tampering).
            actual_digest = _canonical_args_digest(pending.raw_arguments)
            if not hmac.compare_digest(actual_digest, pending.raw_args_digest) or (
                expected_args_digest is not None and not hmac.compare_digest(actual_digest, expected_args_digest)
            ):
                try:
                    await audit.update_action_result(
                        pending.action_id, decision="expired", result="confirmation_invalidated", pool=self._pool
                    )
                except Exception:
                    pass
                return _err(
                    "confirmation_invalidated",
                    "Confirmation argument digest mismatch; action was not executed.",
                )

            if decision_choice == "decline":
                try:
                    await audit.update_action_result(pending.action_id, decision="declined", result="declined", pool=self._pool)
                except Exception:
                    pass
                return _err(
                    "declined",
                    "Action was declined by the operator and did not execute. Do not work around this refusal.",
                    confirmation_id=confirmation_id,
                )

            # Re-verify bound page state (URL + snapshot_hash) before executing!
            current_snap: PageSnapshot | None = None
            if pending.tab_id and pending.tab_id != "new":
                try:
                    raw = await self._get_driver().snapshot(session.owner_key, pending.tab_id)
                except BrowserDriverError as exc:
                    try:
                        await audit.update_action_result(pending.action_id, decision="expired", result=exc.code, pool=self._pool)
                    except Exception:
                        pass
                    return _err("confirmation_invalidated", f"Target tab could not be re-verified: {exc.message}")
                redirect_err = await self._check_post_redirect(session, profile, pending.tab_id, raw.url)
                if redirect_err is not None:
                    try:
                        await audit.update_action_result(
                            pending.action_id, decision="expired", result=redirect_err["code"], pool=self._pool
                        )
                    except Exception:
                        pass
                    return redirect_err
                current_snap = build_snapshot(url=raw.url, title=raw.title, raw_elements=raw.elements)
                if current_snap.url != pending.tab_url or current_snap.snapshot_hash != pending.snapshot_hash:
                    session.tab_snapshots[pending.tab_id] = current_snap
                    session.tab_urls[pending.tab_id] = current_snap.url
                    session.tab_titles[pending.tab_id] = current_snap.title
                    try:
                        await audit.update_action_result(
                            pending.action_id, decision="expired", result="confirmation_invalidated", pool=self._pool
                        )
                    except Exception:
                        pass
                    return _err(
                        "confirmation_invalidated",
                        "The page URL or state changed after confirmation was requested; re-read the page and ask again.",
                        expected_url=pending.tab_url,
                        actual_url=current_snap.url,
                        expected_snapshot_hash=pending.snapshot_hash,
                        actual_snapshot_hash=current_snap.snapshot_hash,
                    )
                session.tab_snapshots[pending.tab_id] = current_snap

                # Re-verify activeElement binding for ref-less browser_press.
                if pending.tool == "browser_press" and not pending.raw_arguments.get("ref"):
                    try:
                        live_active = await self._get_driver().active_element(session.owner_key, pending.tab_id)
                    except BrowserDriverError as exc:
                        return _err("confirmation_invalidated", f"Active element could not be re-verified: {exc.message}")
                    expected_target = pending.target or {}
                    live_sig = (
                        live_active.ref if live_active else "",
                        live_active.role if live_active else "",
                        live_active.tag if live_active else "",
                        live_active.in_form if live_active else False,
                    )
                    expected_sig = (
                        str(expected_target.get("active_ref") or ""),
                        str(expected_target.get("active_role") or ""),
                        str(expected_target.get("active_tag") or ""),
                        bool(expected_target.get("active_in_form")),
                    )
                    if live_sig != expected_sig:
                        try:
                            await audit.update_action_result(
                                pending.action_id, decision="expired", result="confirmation_invalidated", pool=self._pool
                            )
                        except Exception:
                            pass
                        return _err(
                            "confirmation_invalidated",
                            "The focused element changed after confirmation was requested; re-read the page and ask again.",
                        )

            # Re-evaluate URL safety for confirmed navigate_query calls AND link clicks.
            if pending.tool in ("browser_open", "browser_navigate"):
                target_url = str(pending.raw_arguments.get("url") or "")
                check = validate_url(
                    target_url,
                    allowed_hosts=profile["allowed_hosts"],
                    external_web=bool(profile["external_web"]),
                )
                if not check.allowed:
                    try:
                        await audit.update_action_result(
                            pending.action_id, decision="expired", result=check.code, pool=self._pool
                        )
                    except Exception:
                        pass
                    return _err(check.code, check.message)
            elif pending.tool == "browser_click" and current_snap is not None:
                ref = str(pending.raw_arguments.get("ref") or "")
                el = current_snap.by_ref(ref)
                if el is not None and el.href:
                    resolved = resolve_href(current_snap.url, el.href)
                    check = validate_url(
                        resolved,
                        allowed_hosts=profile["allowed_hosts"],
                        external_web=bool(profile["external_web"]),
                    )
                    if not check.allowed:
                        try:
                            await audit.update_action_result(
                                pending.action_id, decision="expired", result=check.code, pool=self._pool
                            )
                        except Exception:
                            pass
                        return _err(check.code, check.message)

            from .policy import PolicyDecision, PolicyOutcome as PO
            from ..action_levels import ActionLevel

            confirmed_decision = PolicyDecision(
                outcome=PO.ALLOW,
                kind="write",
                effect=pending.effect,
                level=ActionLevel(pending.level),
            )
            return await self._execute_interaction(
                session=session,
                profile=profile,
                tool=pending.tool,
                arguments=pending.raw_arguments,
                redacted_args=pending.canonical_args_redacted,
                tab_id=pending.tab_id,
                tab_url=pending.tab_url,
                decision=confirmed_decision,
                audit_decision="confirmed",
                purpose=pending.purpose,
                target=pending.target,
                started_monotonic=started,
                confirmation_id=confirmation_id,
            )

    async def _capture_mandatory_screenshot(
        self,
        session: _ActiveSession,
        tab_id: str,
        seq: int,
        phase: str,
    ) -> tuple[str | None, dict[str, Any] | None]:
        try:
            png_bytes = await self._get_driver().screenshot(session.owner_key, tab_id)
            rel_path = await audit.write_audit_screenshot(self._runtime_root, session.session_id, seq, phase, png_bytes)
            return rel_path, None
        except Exception as exc:
            logger.warning(
                "Mandatory %s screenshot failed for session %s seq %s: %s",
                phase,
                session.session_id,
                seq,
                exc,
            )
            return None, _err(
                "screenshot_unavailable",
                f"Mandatory {phase} audit screenshot failed; write action was aborted without executing",
            )

    async def _capture_optional_screenshot(
        self,
        session: _ActiveSession,
        tab_id: str,
        seq: int,
        phase: str,
    ) -> tuple[str | None, str | None]:
        try:
            png_bytes = await self._get_driver().screenshot(session.owner_key, tab_id)
            rel_path = await audit.write_audit_screenshot(self._runtime_root, session.session_id, seq, phase, png_bytes)
            return rel_path, None
        except Exception as exc:
            logger.warning("Optional %s screenshot failed for session %s seq %s: %s", phase, session.session_id, seq, exc)
            return None, str(exc)

    async def _execute_interaction(
        self,
        *,
        session: _ActiveSession,
        profile: Mapping[str, Any],
        tool: str,
        arguments: Mapping[str, Any],
        redacted_args: Mapping[str, Any],
        tab_id: str,
        tab_url: str,
        decision: Any,
        audit_decision: str,
        purpose: str | None,
        target: Mapping[str, Any] | None,
        started_monotonic: float,
        confirmation_id: str | None = None,
    ) -> dict[str, Any]:
        action_id, seq, audit_err = await self._begin_audit(
            session,
            tool=tool,
            arguments=redacted_args,
            url=tab_url,
            target=target,
            kind=decision.kind,
            effect=decision.effect,
            purpose=purpose,
            level=decision.level.value,
            decision=audit_decision,
            confirmation_id=confirmation_id,
        )
        if audit_err is not None:
            return audit_err
        assert action_id is not None and seq is not None

        screenshots: list[str] = []
        # RFC §5: mandatory before-screenshot on write actions; abort WITHOUT executing if it fails.
        if decision.kind == "write" and tab_id and tab_id != "new":
            before_path, shot_err = await self._capture_mandatory_screenshot(session, tab_id, seq, "before")
            if shot_err is not None:
                await self._finish_audit(session, action_id, result="screenshot_unavailable", started_monotonic=started_monotonic)
                return {**shot_err, "action_id": action_id}
            assert before_path is not None
            screenshots.append(before_path)

        driver = self._get_driver()
        try:
            if tool == "browser_open":
                nav = await driver.open_tab(session.owner_key, str(arguments["url"]))
            elif tool == "browser_navigate":
                nav = await driver.navigate(session.owner_key, tab_id, str(arguments["url"]))
            elif tool == "browser_click":
                nav = await driver.click(session.owner_key, tab_id, str(arguments["ref"]))
            elif tool == "browser_fill":
                pairs = [(str(item["ref"]), str(item["value"])) for item in (arguments.get("fields") or ())]
                submit_ref = arguments.get("submit")
                nav = await driver.fill(
                    session.owner_key,
                    tab_id,
                    pairs,
                    submit_ref=str(submit_ref) if isinstance(submit_ref, str) and submit_ref else None,
                )
            elif tool == "browser_select":
                nav = await driver.select(session.owner_key, tab_id, str(arguments["ref"]), str(arguments["value"]))
            elif tool == "browser_press":
                press_ref = arguments.get("ref")
                nav = await driver.press(
                    session.owner_key,
                    tab_id,
                    str(arguments["key"]),
                    ref=str(press_ref) if isinstance(press_ref, str) and press_ref else None,
                )
            else:
                await self._finish_audit(session, action_id, result="invalid_tool", started_monotonic=started_monotonic)
                return _err("invalid_tool", f"Unsupported interaction tool: {tool!r}")
        except BrowserDriverError as exc:
            await self._finish_audit(
                session, action_id, result=exc.code, screenshots=screenshots, started_monotonic=started_monotonic
            )
            return _err(exc.code, exc.message, action_id=action_id)

        # Always check post-redirect allowlist/login before reporting HTTP 5xx.
        redirect_err = await self._check_post_redirect(session, profile, nav.tab_id, nav.url)
        if redirect_err is not None:
            await self._finish_audit(
                session,
                action_id,
                result=redirect_err["code"],
                url=nav.url,
                screenshots=screenshots,
                started_monotonic=started_monotonic,
            )
            return {**redirect_err, "action_id": action_id}

        if nav.status_code >= 500:
            if tool == "browser_open":
                await driver.blank_or_close_tab(session.owner_key, nav.tab_id)
                session.tab_urls.pop(nav.tab_id, None)
                session.tab_titles.pop(nav.tab_id, None)
                session.tab_snapshots.pop(nav.tab_id, None)
            await self._finish_audit(
                session,
                action_id,
                result="site_error",
                url=nav.url,
                screenshots=screenshots,
                started_monotonic=started_monotonic,
            )
            return _err("site_error", f"Remote page returned HTTP {nav.status_code}", action_id=action_id)

        session.tab_urls[nav.tab_id] = nav.url
        session.tab_titles[nav.tab_id] = nav.title
        session.tab_snapshots.pop(nav.tab_id, None)

        if decision.kind == "write":
            after_path, _after_err = await self._capture_optional_screenshot(session, nav.tab_id, seq, "after")
            if after_path is not None:
                screenshots.append(after_path)

        await self._finish_audit(
            session,
            action_id,
            result="ok",
            url=nav.url,
            screenshots=screenshots,
            started_monotonic=started_monotonic,
        )
        return _ok({
            "action_id": action_id,
            "tab": nav.tab_id,
            "url": nav.url,
            "title": _fence_title(nav.title, nav.url),
            "effect": decision.effect.value,
            "screenshots": screenshots,
        })

    async def _console(
        self,
        caller: BrowserCaller,
        session: _ActiveSession,
        profile: Mapping[str, Any],
        arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        tab_id = str(arguments.get("tab") or "")
        level = arguments.get("level")
        since_seq = int(arguments.get("since_seq") or 0)
        limit = int(arguments.get("limit") or 200)
        try:
            entries = await self._get_driver().get_console_entries(
                session.owner_key, tab_id, level=level, since_seq=since_seq, limit=limit
            )
            url = await self._get_driver().current_url(session.owner_key, tab_id)
        except BrowserDriverError as exc:
            return _err(exc.code, exc.message)
        fenced, truncated = fence_console_entries(entries, url=url)
        return _ok({
            "tab": tab_id,
            "url": url,
            "count": len(entries),
            "truncated": truncated,
            "content": fenced,
            "entries": [e.to_dict() for e in entries],
        })

    async def _network(
        self,
        caller: BrowserCaller,
        session: _ActiveSession,
        profile: Mapping[str, Any],
        arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        tab_id = str(arguments.get("tab") or "")
        status_gte = arguments.get("status_gte")
        url_contains = arguments.get("url_contains")
        since_seq = int(arguments.get("since_seq") or 0)
        limit = int(arguments.get("limit") or 200)
        try:
            entries = await self._get_driver().get_network_entries(
                session.owner_key,
                tab_id,
                status_gte=int(status_gte) if status_gte is not None else None,
                url_contains=str(url_contains) if url_contains else None,
                since_seq=since_seq,
                limit=limit,
            )
            url = await self._get_driver().current_url(session.owner_key, tab_id)
        except BrowserDriverError as exc:
            return _err(exc.code, exc.message)
        fenced, truncated = fence_network_entries(entries, url=url)
        return _ok({
            "tab": tab_id,
            "url": url,
            "count": len(entries),
            "truncated": truncated,
            "content": fenced,
            "entries": [e.to_dict() for e in entries],
        })

    async def _intercept(
        self,
        caller: BrowserCaller,
        session: _ActiveSession,
        profile: Mapping[str, Any],
        arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        tab_id = str(arguments.get("tab") or "")
        op = str(arguments.get("operation") or "list").strip().lower()
        driver = self._get_driver()
        if op == "list":
            try:
                rules = await driver.list_intercept_rules(session.owner_key, tab_id)
            except BrowserDriverError as exc:
                return _err(exc.code, exc.message)
            return _ok({"tab": tab_id, "rules": [r.to_dict() for r in rules]})
        if caller.read_only:
            return _err("write_not_allowed", "Read-only browser role cannot modify intercept rules")
        if op == "remove":
            rule_id = arguments.get("rule_id")
            try:
                removed = await driver.remove_intercept_rule(
                    session.owner_key, tab_id, str(rule_id) if rule_id else None
                )
            except BrowserDriverError as exc:
                return _err(exc.code, exc.message)
            return _ok({"tab": tab_id, "removed": removed})
        if op == "set":
            try:
                rule = validate_intercept_rule(
                    tab_id=tab_id,
                    url_pattern=str(arguments.get("url_pattern") or ""),
                    action=str(arguments.get("action") or ""),
                    method_filter=arguments.get("method_filter"),
                    status_code=arguments.get("status_code"),
                    content_type=str(arguments.get("content_type") or "application/json"),
                    response_body=str(arguments.get("response_body") or ""),
                    delay_ms=arguments.get("delay_ms"),
                    enabled=bool(arguments.get("enabled", True)),
                    rule_id=arguments.get("rule_id"),
                    allowed_hosts=profile["allowed_hosts"],
                    login_url=profile.get("login_url"),
                    login_hosts=profile.get("login_hosts") or (),
                    enforce_allowlist=True,
                )
                saved = await driver.set_intercept_rule(session.owner_key, tab_id, rule)
            except ValueError as exc:
                return _err("invalid", str(exc))
            except BrowserDriverError as exc:
                return _err(exc.code, exc.message)
            return _ok({"tab": tab_id, "rule": saved.to_dict()})
        return _err("invalid", f"Unknown intercept operation: {op!r}")

    async def _verify_page(
        self,
        caller: BrowserCaller,
        session: _ActiveSession,
        profile: Mapping[str, Any],
        arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        tab_id = str(arguments.get("tab") or "")
        target_url = str(arguments.get("url") or session.tab_urls.get(tab_id) or "")
        if not target_url:
            return _err("invalid_url", "Target url is required for browser_verify_page")
        return await run_verification(
            driver=self._get_driver(),
            session_key=session.owner_key,
            tab_id=tab_id,
            target_url=target_url,
            runtime_root=self._runtime_root,
            worktree_key=str(arguments.get("worktree_key") or "default"),
            task_id=caller.task_id,
            allowed_hosts=profile["allowed_hosts"],
            external_web=bool(profile["external_web"]),
            expect_no_console_errors=bool(arguments.get("expect_no_console_errors", True)),
            expect_no_5xx=bool(arguments.get("expect_no_5xx", True)),
            full_page=bool(arguments.get("full_page", True)),
            persist_db=False,
        )

    async def _close_tab(
        self,
        caller: BrowserCaller,
        session: _ActiveSession,
        profile: Mapping[str, Any],
        arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        started = self._clock()
        tab_id = str(arguments.get("tab") or "")
        url = session.tab_urls.get(tab_id)
        action_id, _seq, audit_err = await self._begin_audit(
            session,
            tool="browser_close",
            arguments=redact_arguments("browser_close", arguments),
            url=url,
            target={"tab": tab_id},
            kind="read",
            effect=ActionEffect.READ,
            purpose=None,
            level="inside",
            decision="allowed",
        )
        if audit_err is not None:
            return audit_err
        assert action_id is not None

        try:
            await self._get_driver().close_tab(session.owner_key, tab_id)
        except BrowserDriverError as exc:
            await self._finish_audit(session, action_id, result=exc.code, started_monotonic=started)
            return _err(exc.code, exc.message, action_id=action_id)

        session.tab_urls.pop(tab_id, None)
        session.tab_titles.pop(tab_id, None)
        session.tab_snapshots.pop(tab_id, None)
        session.tab_last_snapshot_text.pop(tab_id, None)
        session.tab_last_snapshot_url.pop(tab_id, None)
        await self._finish_audit(session, action_id, result="ok", url=url, started_monotonic=started)
        return _ok({"action_id": action_id, "closed": tab_id})
