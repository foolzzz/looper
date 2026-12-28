"""Switch-gated operator-only ``/api/v1/browser/*`` operations for M2 embedded browser control plane.

Gated by ``optional_capabilities.embedded_browser_v1_enabled`` (both ``browser.enabled`` and
``browser.embedded.enabled`` must be true). All console/network output returned to callers
includes escape-safe untrusted web fencing.
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from typing import Any

from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _OBJ, _STR, _array, _object
from ..ops import ErrorCode, OpError, optional_capabilities

_NULL_INT: dict[str, Any] = {"type": ["integer", "null"]}

ENABLED_BY = optional_capabilities.embedded_browser_v1_enabled

EMBEDDED_TAB = _object(
    {
        "tab_id": _STR,
        "worktree_key": _STR,
        "session_key": _NULL_STR,
        "task_id": _NULL_STR,
        "profile_id": _STR,
        "partition_name": _STR,
        "backend_kind": {**_STR, "enum": ["electron_view", "playwright"]},
        "current_url": _STR,
        "page_title": _STR,
        "state": {**_STR, "enum": ["open", "closed"]},
        "human_control": _BOOL,
        "last_snapshot_url": _NULL_STR,
        "last_snapshot_at": _NULL_STR,
        "created_by": _STR,
        "created_at": _NULL_STR,
        "updated_at": _NULL_STR,
        "closed_at": _NULL_STR,
    },
    closed=True,
)

CONSOLE_ENTRY = _object(
    {
        "entry_id": _STR,
        "tab_id": _STR,
        "seq": _INT,
        "level": {**_STR, "enum": ["debug", "log", "info", "warn", "error", "pageerror"]},
        "message_text": _STR,
        "source_url": _STR,
        "line_number": _NULL_INT,
        "created_at": _NULL_STR,
    },
    closed=True,
)

NETWORK_ENTRY = _object(
    {
        "entry_id": _STR,
        "tab_id": _STR,
        "seq": _INT,
        "method": _STR,
        "url": _STR,
        "resource_type": _STR,
        "status_code": _NULL_INT,
        "duration_ms": _NULL_INT,
        "error_text": _STR,
        "response_mime": _STR,
        "body_preview": _STR,
        "intercepted_by": _NULL_STR,
        "created_at": _NULL_STR,
    },
    closed=True,
)

INTERCEPT_RULE = _object(
    {
        "rule_id": _STR,
        "tab_id": _STR,
        "url_pattern": _STR,
        "method_filter": _NULL_STR,
        "action": {**_STR, "enum": ["mock", "block", "delay"]},
        "status_code": _NULL_INT,
        "content_type": _STR,
        "response_body": _STR,
        "delay_ms": _NULL_INT,
        "enabled": _BOOL,
        "hit_count": _INT,
        "created_at": _NULL_STR,
    },
    closed=True,
)

VERIFICATION_RUN = _object(
    {
        "run_id": _STR,
        "tab_id": _STR,
        "worktree_key": _STR,
        "task_id": _NULL_STR,
        "target_url": _STR,
        "final_url": _STR,
        "verdict": {**_STR, "enum": ["pass", "fail", "error"]},
        "console_error_cnt": _INT,
        "network_error_cnt": _INT,
        "expect_no_console": _BOOL,
        "expect_no_5xx": _BOOL,
        "evidence_dir": _STR,
        "screenshot_path": _STR,
        "summary_json": _OBJ,
        "duration_ms": _NULL_INT,
        "created_at": _NULL_STR,
    },
    closed=True,
)

VERIFICATION_ASSERTION = _object(
    {
        "kind": {
            **_STR,
            "enum": [
                "text_present",
                "text_absent",
                "role_name_present",
                "url_matches",
                "element_count_gte",
            ],
        },
        "value": _STR,
        "role": _STR,
        "name": _STR,
        "min_count": {"type": "integer", "minimum": 0},
        "case_sensitive": _BOOL,
    },
    ["kind"],
    closed=True,
)

BROWSER_VERIFICATION_EVIDENCE = _object(
    {
        "schema_version": _INT,
        "run_id": _STR,
        "tab_id": _STR,
        "worktree_key": _STR,
        "target_url": _STR,
        "final_url": _STR,
        "verdict": {**_STR, "enum": ["pass", "fail", "error"]},
        "console_error_cnt": _INT,
        "network_error_cnt": _INT,
        "network_5xx_cnt": _INT,
        "assertions_total": _INT,
        "assertions_passed": _INT,
        "failed_reasons": _array(_STR),
        "screenshot_path": _STR,
        "evidence_dir": _STR,
        "duration_ms": _NULL_INT,
        "verified_at": _STR,
    },
    closed=True,
)

SCHEMAS = {
    "EmbeddedBrowserTab": EMBEDDED_TAB,
    "BrowserConsoleEntry": CONSOLE_ENTRY,
    "BrowserNetworkEntry": NETWORK_ENTRY,
    "BrowserInterceptRule": INTERCEPT_RULE,
    "BrowserVerificationRun": VERIFICATION_RUN,
    "BrowserVerificationEvidence": BROWSER_VERIFICATION_EVIDENCE,
}
RESULTS: dict[str, Any] = {}


def _op(
    action: str,
    summary: str,
    description: str,
    request: dict[str, Any],
    result: dict[str, Any],
    *,
    risk: str = "read",
    confirms: bool = False,
    credential_write: bool = False,
    level: ActionLevel = ActionLevel.INSIDE,
) -> Operation:
    return Operation(
        f"browser.{action}",
        "POST",
        f"/api/v1/browser/{action}",
        summary,
        description,
        request,
        result,
        risk=risk,
        confirms=confirms,
        operator_only=True,
        credential_write=credential_write,
        level=level,
    )


OPERATIONS = (
    _op(
        "embedded_tabs_list",
        "List embedded shared browser tabs bound to worktrees or sessions.",
        "List embedded shared browser tabs bound to worktrees or sessions, optionally filtered by worktree_key, session_key, or state.",
        _object(
            {
                "worktree_key": _NULL_STR,
                "session_key": _NULL_STR,
                "state": {"type": ["string", "null"], "enum": ["open", "closed", None]},
                "limit": {"type": "integer", "minimum": 1, "maximum": 500},
            },
            [],
            closed=True,
        ),
        _object({"tabs": _array(EMBEDDED_TAB)}, closed=True),
        risk="read",
    ),
    _op(
        "embedded_tab_open",
        "Open and bind a new embedded shared browser tab.",
        "Open and bind a new embedded shared browser tab after validating URL allowlist and browser profile.",
        _object(
            {
                "worktree_key": {**_STR, "minLength": 1, "maxLength": 256},
                "url": {**_STR, "minLength": 1, "maxLength": 4096},
                "session_key": _NULL_STR,
                "task_id": _NULL_STR,
                "profile_id": {**_STR, "minLength": 1, "maxLength": 64},
                "backend_kind": {**_STR, "enum": ["electron_view", "playwright"]},
            },
            ["worktree_key", "url"],
            closed=True,
        ),
        _object({"tab": EMBEDDED_TAB}, closed=True),
        risk="write",
    ),
    _op(
        "embedded_tab_close",
        "Close an embedded shared browser tab and clean up its intercept rules.",
        "Close an embedded shared browser tab and clean up its intercept rules and active backend handle.",
        _object(
            {
                "tab_id": {**_STR, "minLength": 1, "maxLength": 64},
            },
            ["tab_id"],
            closed=True,
        ),
        _object({"closed": _BOOL, "tab": EMBEDDED_TAB}, ["closed"], closed=True),
        risk="write",
    ),
    _op(
        "embedded_frame",
        "Fetch the latest redacted viewport frame for Web fallback display.",
        "Fetch the latest redacted viewport frame for Web fallback display of an active embedded browser tab.",
        _object(
            {
                "tab_id": {**_STR, "minLength": 1, "maxLength": 64},
                "full_page": _BOOL,
            },
            ["tab_id"],
            closed=True,
        ),
        _object(
            {
                "tab_id": _STR,
                "url": _STR,
                "title": _STR,
                "media_type": _STR,
                "image_base64": _STR,
            },
            closed=True,
        ),
        risk="read",
    ),
    _op(
        "console_list",
        "List captured browser console entries for an embedded tab.",
        "List captured browser console entries for an embedded tab with escape-safe untrusted web fencing.",
        _object(
            {
                "tab_id": {**_STR, "minLength": 1, "maxLength": 64},
                "level": {**_STR, "enum": ["all", "debug", "log", "info", "warn", "error", "pageerror"]},
                "since_seq": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 500},
            },
            ["tab_id"],
            closed=True,
        ),
        _object(
            {
                "tab_id": _STR,
                "count": _INT,
                "fenced_content": _STR,
                "entries": _array(CONSOLE_ENTRY),
            },
            closed=True,
        ),
        risk="read",
    ),
    _op(
        "network_list",
        "List captured browser network entries for an embedded tab.",
        "List captured browser network entries for an embedded tab with redacted headers and untrusted web fencing.",
        _object(
            {
                "tab_id": {**_STR, "minLength": 1, "maxLength": 64},
                "status_gte": {"type": ["integer", "null"], "minimum": 100, "maximum": 599},
                "url_contains": _NULL_STR,
                "since_seq": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 500},
            },
            ["tab_id"],
            closed=True,
        ),
        _object(
            {
                "tab_id": _STR,
                "count": _INT,
                "fenced_content": _STR,
                "entries": _array(NETWORK_ENTRY),
            },
            closed=True,
        ),
        risk="read",
    ),
    _op(
        "intercept_set",
        "Add or update a tab-scoped network intercept rule.",
        "Add or update a tab-scoped network intercept rule (mock, block, or delay) on an allowlisted non-SSO host.",
        _object(
            {
                "tab_id": {**_STR, "minLength": 1, "maxLength": 64},
                "rule_id": _NULL_STR,
                "url_pattern": {**_STR, "minLength": 1, "maxLength": 512},
                "method_filter": _NULL_STR,
                "action": {**_STR, "enum": ["mock", "block", "delay"]},
                "status_code": {"type": ["integer", "null"], "minimum": 100, "maximum": 599},
                "content_type": _STR,
                "response_body": _STR,
                "delay_ms": {"type": ["integer", "null"], "minimum": 1, "maximum": 10000},
                "enabled": _BOOL,
            },
            ["tab_id", "url_pattern", "action"],
            closed=True,
        ),
        _object({"rule": INTERCEPT_RULE}, closed=True),
        risk="write",
    ),
    _op(
        "intercept_remove",
        "Remove one or all network intercept rules on a tab.",
        "Remove one or all network intercept rules on an embedded browser tab.",
        _object(
            {
                "tab_id": {**_STR, "minLength": 1, "maxLength": 64},
                "rule_id": _NULL_STR,
            },
            ["tab_id"],
            closed=True,
        ),
        _object({"tab_id": _STR, "removed": _INT}, closed=True),
        risk="write",
    ),
    _op(
        "verify_run",
        "Run full-stack browser self-verification and persist evidence.",
        "Run full-stack browser self-verification (AX snapshot, console errors, network 5xx, declarative assertions, full-page screenshot) and persist evidence.",
        _object(
            {
                "tab_id": {**_STR, "minLength": 1, "maxLength": 64},
                "url": {**_STR, "minLength": 1, "maxLength": 4096},
                "worktree_key": _NULL_STR,
                "task_id": _NULL_STR,
                "expect_no_console_errors": _BOOL,
                "expect_no_5xx": _BOOL,
                "assertions": _array(VERIFICATION_ASSERTION),
                "attach_package_id": _NULL_STR,
                "full_page": _BOOL,
            },
            ["tab_id", "url"],
            closed=True,
        ),
        _object(
            {
                "ok": _BOOL,
                "run_id": _STR,
                "tab_id": _STR,
                "worktree_key": _STR,
                "target_url": _STR,
                "final_url": _STR,
                "verdict": {**_STR, "enum": ["pass", "fail", "error"]},
                "failed_reasons": _array(_STR),
                "console_error_cnt": _INT,
                "network_error_cnt": _INT,
                "network_5xx_cnt": _INT,
                "assertions_total": _INT,
                "assertions_passed": _INT,
                "evidence_dir": _STR,
                "screenshot_path": _STR,
                "duration_ms": _NULL_INT,
                "verified_at": _STR,
                "fenced_snapshot": _STR,
                "fenced_console": _STR,
                "fenced_network": _STR,
                "browser_verification_evidence": BROWSER_VERIFICATION_EVIDENCE,
                "attached_package_id": _NULL_STR,
            },
            ["ok", "run_id", "verdict"],
            closed=False,
        ),
        risk="write",
    ),
    _op(
        "verify_get",
        "Fetch a single browser verification run and its structured evidence.",
        "Fetch a single historical browser verification run by run_id together with its machine-readable browser_verification_evidence.",
        _object(
            {
                "run_id": {**_STR, "minLength": 1, "maxLength": 64},
            },
            ["run_id"],
            closed=True,
        ),
        _object(
            {
                "run": VERIFICATION_RUN,
                "browser_verification_evidence": BROWSER_VERIFICATION_EVIDENCE,
            },
            closed=True,
        ),
        risk="read",
    ),
    _op(
        "verify_list",
        "List historical full-stack browser verification runs.",
        "List historical full-stack browser verification runs and evidence summaries by worktree or tab.",
        _object(
            {
                "worktree_key": _NULL_STR,
                "tab_id": _NULL_STR,
                "limit": {"type": "integer", "minimum": 1, "maximum": 500},
            },
            [],
            closed=True,
        ),
        _object({"runs": _array(VERIFICATION_RUN)}, closed=True),
        risk="read",
    ),
    _op(
        "cookie_import_chrome",
        "Import domain-scoped cookies from a read-only copy of local Chrome.",
        "Import domain-scoped cookies from a read-only copy of local Chrome into an isolated browser profile without returning raw values.",
        _object(
            {
                "profile_id": {**_STR, "minLength": 1, "maxLength": 64},
                "allowed_domains": {**_array(_STR), "minItems": 1, "maxItems": 20},
                "chrome_profile": _NULL_STR,
            },
            ["allowed_domains"],
            closed=True,
        ),
        _object(
            {
                "profile_id": _STR,
                "domains": _array(
                    _object(
                        {
                            "domain": _STR,
                            "count": _INT,
                            "cookie_names": _array(_STR),
                        },
                        closed=True,
                    )
                ),
                "total_cookies": _INT,
            },
            closed=True,
        ),
        risk="high",
        confirms=True,
        credential_write=True,
        level=ActionLevel.MACHINE,
    ),
)

_router_singleton: Any = None


def set_router(router: Any) -> None:
    """Install or clear the active ``EmbeddedBrowserRouter`` (used by server startup and tests)."""
    global _router_singleton
    _router_singleton = router


def get_router(runtime_root: Path | None = None) -> Any:
    global _router_singleton
    if _router_singleton is not None:
        return _router_singleton
    from ..browser import tools as browser_tools
    from ..browser.embedded_driver import EmbeddedBrowserRouter

    runtime = browser_tools.get_runtime(runtime_root)
    _router_singleton = EmbeddedBrowserRouter(runtime._get_driver())
    return _router_singleton


async def impact(server, operation, arguments, principal, headers):
    del server, principal, headers
    if operation.operation_id == "browser.cookie_import_chrome":
        domains = ", ".join(str(d) for d in arguments.get("allowed_domains", ()))
        profile = str(arguments.get("profile_id") or "default")
        return f"Import Chrome cookies for domains [{domains}] into isolated browser profile {profile!r}?"
    return None


async def run(server, operation, arguments, principal, headers):
    del principal, headers
    from ...db import contract_gates as db_contract_gates
    from ...db import embedded_browser as db_embedded
    from ..browser import audit, policy
    from ..browser.driver import BrowserDriverError
    from ..browser.snapshot import fence_console_entries, fence_network_entries
    from ..browser.verifier import build_browser_verification_evidence, run_verification

    name = operation.operation_id
    runtime_root = getattr(server, "_runtime_root", None) if server is not None else None
    root = Path(runtime_root) if runtime_root else Path(tempfile.gettempdir()) / "looper-browser-runtime"

    if name == "browser.embedded_tabs_list":
        tabs = await db_embedded.list_tabs(
            worktree_key=arguments.get("worktree_key"),
            session_key=arguments.get("session_key"),
            state=arguments.get("state"),
            limit=arguments.get("limit", 100),
        )
        return {"tabs": tabs}

    if name == "browser.embedded_tab_open":
        profile = await audit.ensure_profile()
        url = str(arguments["url"])
        url_check = policy.validate_url(
            url,
            allowed_hosts=profile["allowed_hosts"],
            external_web=bool(profile["external_web"]),
        )
        if not url_check.allowed:
            raise OpError(ErrorCode.FORBIDDEN, url_check.message)
        tab_id = db_embedded.new_tab_id()
        worktree_key = str(arguments["worktree_key"]).strip()
        profile_id = str(arguments.get("profile_id") or "default")
        session_key = arguments.get("session_key") or f"embedded:{worktree_key}"
        router = get_router(root)
        prefer_electron = arguments.get("backend_kind", "electron_view") != "playwright"
        try:
            opened = await router.open_embedded_tab(
                tab_id=tab_id,
                worktree_key=worktree_key,
                session_key=session_key,
                profile_id=profile_id,
                url=url_check.normalized_url,
                prefer_electron=prefer_electron,
            )
        except BrowserDriverError as exc:
            raise OpError(ErrorCode.UNAVAILABLE, exc.message) from None
        tab = await db_embedded.create_tab(
            tab_id=tab_id,
            worktree_key=worktree_key,
            session_key=arguments.get("session_key"),
            task_id=arguments.get("task_id"),
            profile_id=profile_id,
            backend_kind=str(opened.get("backend_kind") or "playwright"),
            current_url=str(opened.get("url") or url_check.normalized_url),
            page_title=str(opened.get("title") or ""),
        )
        return {"tab": tab}

    if name == "browser.embedded_tab_close":
        tab_id = str(arguments["tab_id"])
        router = get_router(root)
        await router.close_embedded_tab(tab_id)
        closed_tab = await db_embedded.close_tab(tab_id)
        if closed_tab is None:
            raise OpError(ErrorCode.NOT_FOUND, f"embedded tab {tab_id!r} not found")
        return {"closed": True, "tab": closed_tab}

    if name == "browser.embedded_frame":
        tab_id = str(arguments["tab_id"])
        router = get_router(root)
        try:
            return await router.capture_frame(tab_id, full_page=bool(arguments.get("full_page", False)))
        except BrowserDriverError as exc:
            code = ErrorCode.NOT_FOUND if exc.code == "tab_not_found" else ErrorCode.UNAVAILABLE
            raise OpError(code, exc.message) from None

    if name == "browser.console_list":
        tab_id = str(arguments["tab_id"])
        level = arguments.get("level")
        since_seq = int(arguments.get("since_seq") or 0)
        limit = int(arguments.get("limit") or 200)
        tab = await db_embedded.get_tab(tab_id)
        tab_url = tab["current_url"] if tab is not None else "about:blank"
        router = get_router(root)
        live = await router.get_console(tab_id, level=level, since_seq=since_seq, limit=limit)
        if live:
            entries = [e.to_dict() for e in live]
            if tab is not None:
                await db_embedded.append_console_entries(tab_id, entries)
        else:
            entries = await db_embedded.list_console_entries(tab_id, level=level, since_seq=since_seq, limit=limit)
        fenced, _ = fence_console_entries(entries, url=tab_url)
        return {
            "tab_id": tab_id,
            "count": len(entries),
            "fenced_content": fenced,
            "entries": entries,
        }

    if name == "browser.network_list":
        tab_id = str(arguments["tab_id"])
        status_gte = arguments.get("status_gte")
        url_contains = arguments.get("url_contains")
        since_seq = int(arguments.get("since_seq") or 0)
        limit = int(arguments.get("limit") or 200)
        tab = await db_embedded.get_tab(tab_id)
        tab_url = tab["current_url"] if tab is not None else "about:blank"
        router = get_router(root)
        live = await router.get_network(
            tab_id,
            status_gte=status_gte,
            url_contains=url_contains,
            since_seq=since_seq,
            limit=limit,
        )
        if live:
            entries = [
                {k: v for k, v in e.to_dict().items() if k != "request_headers_redacted"}
                for e in live
            ]
            if tab is not None:
                await db_embedded.append_network_entries(tab_id, entries)
        else:
            entries = await db_embedded.list_network_entries(
                tab_id,
                status_gte=status_gte,
                url_contains=url_contains,
                since_seq=since_seq,
                limit=limit,
            )
        fenced, _ = fence_network_entries(entries, url=tab_url)
        return {
            "tab_id": tab_id,
            "count": len(entries),
            "fenced_content": fenced,
            "entries": entries,
        }

    if name == "browser.intercept_set":
        tab_id = str(arguments["tab_id"])
        tab = await db_embedded.get_tab(tab_id)
        if tab is None:
            raise OpError(ErrorCode.NOT_FOUND, f"embedded tab {tab_id!r} not found")
        profile = await audit.ensure_profile()
        router = get_router(root)
        try:
            rule = await router.set_intercept(
                tab_id,
                url_pattern=str(arguments["url_pattern"]),
                action=str(arguments["action"]),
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
        except ValueError as exc:
            raise OpError(ErrorCode.INVALID, str(exc)) from None
        except BrowserDriverError as exc:
            raise OpError(ErrorCode.UNAVAILABLE, exc.message) from None
        persisted = await db_embedded.upsert_intercept_rule(
            rule_id=rule.rule_id,
            tab_id=tab_id,
            url_pattern=rule.url_pattern,
            action=rule.action,
            method_filter=rule.method_filter,
            status_code=rule.status_code,
            content_type=rule.content_type,
            response_body=rule.response_body,
            delay_ms=rule.delay_ms,
            enabled=rule.enabled,
        )
        return {"rule": persisted}

    if name == "browser.intercept_remove":
        tab_id = str(arguments["tab_id"])
        rule_id = arguments.get("rule_id")
        router = get_router(root)
        await router.remove_intercept(tab_id, rule_id=rule_id)
        removed = await db_embedded.remove_intercept_rule(tab_id, rule_id=rule_id)
        return {"tab_id": tab_id, "removed": removed}

    if name == "browser.verify_run":
        tab_id = str(arguments["tab_id"])
        tab = await db_embedded.get_tab(tab_id)
        if tab is None:
            raise OpError(ErrorCode.NOT_FOUND, f"embedded tab {tab_id!r} not found")
        profile = await audit.ensure_profile()
        router = get_router(root)
        route = router.get_route(tab_id)
        if route is None:
            raise OpError(ErrorCode.CONFLICT, f"embedded tab {tab_id!r} has no active driver session")
        result = await run_verification(
            driver=router.fallback_driver,
            session_key=route["session_key"],
            tab_id=route["driver_tab_id"],
            target_url=str(arguments["url"]),
            runtime_root=root,
            worktree_key=str(arguments.get("worktree_key") or tab["worktree_key"]),
            task_id=arguments.get("task_id") or tab.get("task_id"),
            allowed_hosts=profile["allowed_hosts"],
            external_web=bool(profile["external_web"]),
            expect_no_console_errors=bool(arguments.get("expect_no_console_errors", True)),
            expect_no_5xx=bool(arguments.get("expect_no_5xx", True)),
            assertions=arguments.get("assertions") or (),
            full_page=bool(arguments.get("full_page", True)),
            persist_db=True,
            db_tab_id=tab_id,
        )
        attach_pkg_id = arguments.get("attach_package_id")
        if attach_pkg_id and result.get("ok") and isinstance(result.get("browser_verification_evidence"), dict):
            attached = await db_contract_gates.attach_browser_verification_evidence(
                str(attach_pkg_id),
                browser_verification_run_id=str(result["run_id"]),
                browser_verification_evidence=result["browser_verification_evidence"],
            )
            if attached is None:
                raise OpError(ErrorCode.NOT_FOUND, f"change package {attach_pkg_id!r} not found")
            result["attached_package_id"] = attached["package_id"]
        return result

    if name == "browser.verify_get":
        run_id = str(arguments["run_id"]).strip()
        run_row = await db_embedded.get_verification_run(run_id)
        if run_row is None:
            raise OpError(ErrorCode.NOT_FOUND, f"browser verification run {run_id!r} not found")
        return {
            "run": run_row,
            "browser_verification_evidence": build_browser_verification_evidence(run_row),
        }

    if name == "browser.verify_list":
        runs = await db_embedded.list_verification_runs(
            worktree_key=arguments.get("worktree_key"),
            tab_id=arguments.get("tab_id"),
            limit=arguments.get("limit", 50),
        )
        return {"runs": runs}

    if name == "browser.cookie_import_chrome":
        try:
            from .. import browser_chrome_cookie_reader
        except ImportError:
            raise OpError(
                ErrorCode.UNAVAILABLE,
                "Chrome cookie reader module is not installed in this build; use browser.cookie_import_save instead.",
            ) from None
        profile_id = str(arguments.get("profile_id") or "default")
        allowed_domains = list(arguments["allowed_domains"])
        chrome_profile = arguments.get("chrome_profile")
        try:
            imported = await browser_chrome_cookie_reader.import_chrome_cookies_async(
                allowed_domains,
                profile_id=profile_id,
                chrome_profile=chrome_profile or "Default",
                runtime_root=root,
            )
            return {
                "profile_id": str(imported.get("profile_id") or profile_id),
                "domains": [
                    {
                        "domain": str(item["domain"]),
                        "count": int(item["count"]),
                        "cookie_names": list(item.get("cookie_names", ())),
                    }
                    for item in imported.get("domains", ())
                ],
                "total_cookies": int(imported.get("total_cookies") or 0),
            }
        except ValueError as exc:
            raise OpError(ErrorCode.INVALID, str(exc)) from None
        except Exception as exc:
            raise OpError(ErrorCode.UNAVAILABLE, f"Chrome cookie import failed: {exc}") from None

    raise OpError(ErrorCode.NOT_FOUND, f"unknown embedded browser operation: {name}")
