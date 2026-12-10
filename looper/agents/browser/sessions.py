"""Managed browser Mode A session lifecycle, fail-closed audit, and bound confirmations."""

from __future__ import annotations

import base64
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
    validate_post_redirect,
    validate_url,
)
from .snapshot import PageSnapshot, build_snapshot, fence_web_content, redact_arguments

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
    generation: int = 0


@dataclass(frozen=True)
class PendingBrowserConfirmation:
    """Write confirmation bound to canonical redacted arguments and exact page state."""

    confirmation_id: str
    session_id: int
    action_id: int
    owner_key: str
    tool: str
    canonical_args_redacted: dict[str, Any]
    raw_arguments: dict[str, Any]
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
                return None, _err("limit_duration", "Browser session reached the 60-minute duration limit and was closed")
            elif session.actions >= self._max_actions:
                await self.close_session_for(caller.owner_key, end_reason="limit_actions")
                return None, _err("limit_actions", f"Browser session reached the {self._max_actions}-action limit and was closed")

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
                return None, _err("audit_unavailable", "Browser audit database is unavailable; action was not executed")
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
            return _err("login_expired", check.message, final_url=final_url)
        # Redirected outside allowlist: close/blank tab and return domain_not_allowed.
        await self._get_driver().blank_or_close_tab(session.owner_key, tab_id)
        session.tab_urls.pop(tab_id, None)
        session.tab_titles.pop(tab_id, None)
        session.tab_snapshots.pop(tab_id, None)
        return _err(check.code, check.message, final_url=final_url)

    async def call(self, caller: BrowserCaller, tool: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """Dispatch one of the 12 typed browser tools or ``browser_confirm``."""
        if not browser_settings.enabled():
            return _err("browser_disabled", "Managed browser capability is turned off")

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

        if tool == "browser_confirm":
            return await self._confirm(caller, profile, arguments)

        session, session_err = await self._get_or_open_session(caller)
        if session_err is not None or session is None:
            return session_err or _err("audit_unavailable", "Browser session unavailable")

        if tool == "browser_open":
            return await self._open_or_navigate(caller, session, profile, tool, arguments)
        if tool == "browser_navigate":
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
        return _err("invalid_tool", f"Unknown browser tool: {tool!r}")

    async def _status(self, caller: BrowserCaller, profile: Mapping[str, Any]) -> dict[str, Any]:
        session = self._sessions.get(caller.owner_key)
        tabs = await self._get_driver().list_tabs(caller.owner_key) if self._driver is not None else []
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
            return await self._register_confirmation(
                caller=caller,
                session=session,
                tool=tool,
                arguments=arguments,
                redacted_args=redact_arguments(tool, arguments),
                tab_id=tab_id or "new",
                tab_url=session.tab_urls.get(tab_id, check.normalized_url),
                snapshot_hash=(
                    session.tab_snapshots[tab_id].snapshot_hash
                    if tab_id in session.tab_snapshots
                    else f"url:{check.normalized_url}"
                ),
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

        redirect_err = await self._check_post_redirect(session, profile, nav.tab_id, nav.url)
        if redirect_err is not None:
            await self._finish_audit(
                session, action_id, result=redirect_err["code"], url=nav.url, screenshots=screenshots, started_monotonic=started
            )
            return {**redirect_err, "action_id": action_id}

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
            "title": nav.title,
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

        snap = build_snapshot(url=raw.url, title=raw.title, raw_elements=raw.elements, max_chars=max_chars)
        session.tab_urls[tab_id] = snap.url
        session.tab_titles[tab_id] = snap.title
        session.tab_snapshots[tab_id] = snap
        await self._finish_audit(
            session,
            action_id,
            result="ok",
            url=snap.url,
            started_monotonic=started,
            snapshot_chars_delta=len(snap.fenced_text),
        )
        return _ok({
            "action_id": action_id,
            "tab": tab_id,
            "url": snap.url,
            "title": snap.title,
            "snapshot_hash": snap.snapshot_hash,
            "truncated": snap.truncated,
            "content": snap.fenced_text,
            "element_count": len(snap.elements),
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

        try:
            current_url, text = await self._get_driver().extract_text(session.owner_key, tab_id, ref=ref)
        except BrowserDriverError as exc:
            await self._finish_audit(session, action_id, result=exc.code, started_monotonic=started)
            return _err(exc.code, exc.message, action_id=action_id)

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

        try:
            png_bytes = await self._get_driver().screenshot(session.owner_key, tab_id, ref=ref)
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
        ref = str(arguments.get("ref") or "")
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

        snap = session.tab_snapshots.get(tab_id)
        elements_by_ref = snap.element_map() if snap is not None else {}
        tab_url = snap.url if snap is not None else (session.tab_urls.get(tab_id) or "")
        host = extract_host(tab_url)

        target_element: ElementFacts | None = None
        target_info: dict[str, Any] | None = None
        target_url: str | None = tab_url
        has_submit = False

        if tool in ("browser_click", "browser_select"):
            ref = str(arguments.get("ref") or "")
            target_element = elements_by_ref.get(ref)
            if target_element is not None:
                target_info = {"ref": target_element.ref, "role": target_element.role, "name": target_element.name}
                if target_element.href:
                    target_url = resolve_href(tab_url, target_element.href)
            else:
                target_info = {"ref": ref}
        elif tool == "browser_fill":
            submit_ref = arguments.get("submit")
            has_submit = isinstance(submit_ref, str) and bool(submit_ref.strip())
            field_refs = [str(item.get("ref") or "") for item in (arguments.get("fields") or ()) if isinstance(item, Mapping)]
            target_info = {"fields": field_refs, "submit": submit_ref if has_submit else None}
        elif tool == "browser_press":
            ref = arguments.get("ref")
            if isinstance(ref, str) and ref:
                target_element = elements_by_ref.get(ref)
            target_info = {"key": str(arguments.get("key") or "")}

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
            host=host,
            allowed_hosts=profile["allowed_hosts"],
            write_hosts=profile["write_hosts"],
            query_read_hosts=caller.query_read_hosts,
            read_only_role=caller.read_only,
        )
        redacted_args = redact_arguments(tool, arguments, elements_by_ref)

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
            # Ensure we have a current snapshot hash to bind confirmation to page state.
            if snap is None:
                try:
                    raw = await self._get_driver().snapshot(session.owner_key, tab_id)
                except BrowserDriverError as exc:
                    return _err(exc.code, exc.message)
                snap = build_snapshot(url=raw.url, title=raw.title, raw_elements=raw.elements)
                session.tab_snapshots[tab_id] = snap
                session.tab_urls[tab_id] = snap.url
                session.tab_titles[tab_id] = snap.title
                tab_url = snap.url
                redacted_args = redact_arguments(tool, arguments, snap.element_map())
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
            raw_arguments=dict(arguments),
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
            "preview_screenshot": preview_path,
            "expires_in_seconds": int(self._confirmation_ttl_seconds),
            "summary": summary,
            "message": "Operator confirmation is required before this browser action can execute.",
        }

    async def _confirm(
        self,
        caller: BrowserCaller,
        profile: Mapping[str, Any],
        arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        started = self._clock()
        confirmation_id = str(arguments.get("confirmation_id") or "")
        decision_choice = str(arguments.get("decision") or "")
        if decision_choice not in ("approve", "decline"):
            return _err("invalid", "decision must be 'approve' or 'decline'")

        pending = self._confirmations.pop(confirmation_id, None)
        if pending is None:
            return _err("not_found", f"No pending browser confirmation {confirmation_id!r}")
        if pending.owner_key != caller.owner_key:
            self._confirmations[confirmation_id] = pending
            return _err("forbidden", "Cannot confirm another session's pending browser action")

        session = self._sessions.get(caller.owner_key)
        if session is None or session.session_id != pending.session_id:
            try:
                await audit.update_action_result(pending.action_id, decision="expired", result="expired", pool=self._pool)
            except Exception:
                pass
            return _err("expired", "The browser session for this confirmation is no longer open")

        if pending.generation != browser_settings.generation() or self._clock() > pending.expires_monotonic:
            try:
                await audit.update_action_result(pending.action_id, decision="expired", result="expired", pool=self._pool)
            except Exception:
                pass
            return _err("expired", "Confirmation expired; it did not execute. Do not retry without re-reading the page.")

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
        if pending.tab_id and pending.tab_id != "new":
            try:
                raw = await self._get_driver().snapshot(session.owner_key, pending.tab_id)
            except BrowserDriverError as exc:
                try:
                    await audit.update_action_result(pending.action_id, decision="expired", result=exc.code, pool=self._pool)
                except Exception:
                    pass
                return _err("confirmation_invalidated", f"Target tab could not be re-verified: {exc.message}")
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

        # Re-evaluate URL safety for confirmed navigate_query calls as well.
        if pending.tool in ("browser_open", "browser_navigate"):
            target_url = str(pending.raw_arguments.get("url") or "")
            check = validate_url(
                target_url,
                allowed_hosts=profile["allowed_hosts"],
                external_web=bool(profile["external_web"]),
            )
            if not check.allowed:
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
                nav = await driver.press(session.owner_key, tab_id, str(arguments["key"]))
            else:
                await self._finish_audit(session, action_id, result="invalid_tool", started_monotonic=started_monotonic)
                return _err("invalid_tool", f"Unsupported interaction tool: {tool!r}")
        except BrowserDriverError as exc:
            await self._finish_audit(
                session, action_id, result=exc.code, screenshots=screenshots, started_monotonic=started_monotonic
            )
            return _err(exc.code, exc.message, action_id=action_id)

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
            "title": nav.title,
            "effect": decision.effect.value,
            "screenshots": screenshots,
        })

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
        await self._finish_audit(session, action_id, result="ok", url=url, started_monotonic=started)
        return _ok({"action_id": action_id, "closed": tab_id})
