"""Database storage helpers for Embedded Browser Control Plane (migration 2875).

Pure DB layer (never imports ``looper.agents``). Persists embedded browser tabs,
captured console/network telemetry entries, tab-scoped intercept rules, and
full-stack self-verification run records.
"""

from __future__ import annotations

import json
import re
import secrets
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from .connection import get_pool

VALID_BACKENDS = frozenset({"electron_view", "playwright"})
VALID_TAB_STATES = frozenset({"open", "closed"})
VALID_CONSOLE_LEVELS = frozenset({"debug", "log", "info", "warn", "error", "pageerror"})
VALID_INTERCEPT_ACTIONS = frozenset({"mock", "block", "delay"})
VALID_VERDICTS = frozenset({"pass", "fail", "error"})

MAX_LIST_LIMIT = 500
MAX_CONSOLE_TEXT_LEN = 4096
MAX_BODY_PREVIEW_LEN = 1024
MAX_DELAY_MS = 10_000

_PROFILE_SAFE_RE = re.compile(r"[^a-zA-Z0-9._-]+")

_TAB_COLUMNS = (
    "tab_id, worktree_key, session_key, task_id, profile_id, partition_name, "
    "backend_kind, current_url, page_title, state, human_control, "
    "last_snapshot_url, last_snapshot_at, created_by, created_at, updated_at, closed_at"
)
_CONSOLE_COLUMNS = (
    "entry_id, tab_id, seq, level, message_text, source_url, line_number, created_at"
)
_NETWORK_COLUMNS = (
    "entry_id, tab_id, seq, method, url, resource_type, status_code, duration_ms, "
    "error_text, response_mime, body_preview, intercepted_by, created_at"
)
_INTERCEPT_COLUMNS = (
    "rule_id, tab_id, url_pattern, method_filter, action, status_code, "
    "content_type, response_body, delay_ms, enabled, hit_count, created_at"
)
_VERIFY_COLUMNS = (
    "run_id, tab_id, worktree_key, task_id, target_url, final_url, verdict, "
    "console_error_cnt, network_error_cnt, expect_no_console, expect_no_5xx, "
    "evidence_dir, screenshot_path, summary_json, duration_ms, created_at"
)


def new_tab_id() -> str:
    return f"ebt_{secrets.token_hex(6)}"


def new_console_entry_id() -> str:
    return f"bce_{secrets.token_hex(8)}"


def new_network_entry_id() -> str:
    return f"bne_{secrets.token_hex(8)}"


def new_intercept_rule_id() -> str:
    return f"bir_{secrets.token_hex(6)}"


def new_verification_run_id() -> str:
    return f"bvr_{secrets.token_hex(6)}"


def sanitize_profile_id(profile_id: str | None) -> str:
    raw = (profile_id or "default").strip()
    cleaned = _PROFILE_SAFE_RE.sub("-", raw).strip("-")[:64]
    return cleaned or "default"


def partition_name_for_profile(profile_id: str | None) -> str:
    return f"persist:looper-browser-{sanitize_profile_id(profile_id)}"


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _decode_json_obj(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    return {}


def _tab_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "tab_id": str(row["tab_id"]),
        "worktree_key": str(row["worktree_key"]),
        "session_key": row["session_key"],
        "task_id": row["task_id"],
        "profile_id": str(row["profile_id"]),
        "partition_name": str(row["partition_name"]),
        "backend_kind": str(row["backend_kind"]),
        "current_url": str(row["current_url"]),
        "page_title": str(row["page_title"]),
        "state": str(row["state"]),
        "human_control": bool(row["human_control"]),
        "last_snapshot_url": row["last_snapshot_url"],
        "last_snapshot_at": _iso(row["last_snapshot_at"]),
        "created_by": str(row["created_by"]),
        "created_at": _iso(row["created_at"]),
        "updated_at": _iso(row["updated_at"]),
        "closed_at": _iso(row["closed_at"]),
    }


def _console_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "entry_id": str(row["entry_id"]),
        "tab_id": str(row["tab_id"]),
        "seq": int(row["seq"]),
        "level": str(row["level"]),
        "message_text": str(row["message_text"]),
        "source_url": str(row["source_url"]),
        "line_number": int(row["line_number"]) if row["line_number"] is not None else None,
        "created_at": _iso(row["created_at"]),
    }


def _network_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "entry_id": str(row["entry_id"]),
        "tab_id": str(row["tab_id"]),
        "seq": int(row["seq"]),
        "method": str(row["method"]),
        "url": str(row["url"]),
        "resource_type": str(row["resource_type"]),
        "status_code": int(row["status_code"]) if row["status_code"] is not None else None,
        "duration_ms": int(row["duration_ms"]) if row["duration_ms"] is not None else None,
        "error_text": str(row["error_text"]),
        "response_mime": str(row["response_mime"]),
        "body_preview": str(row["body_preview"]),
        "intercepted_by": row["intercepted_by"],
        "created_at": _iso(row["created_at"]),
    }


def _intercept_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "rule_id": str(row["rule_id"]),
        "tab_id": str(row["tab_id"]),
        "url_pattern": str(row["url_pattern"]),
        "method_filter": row["method_filter"],
        "action": str(row["action"]),
        "status_code": int(row["status_code"]) if row["status_code"] is not None else None,
        "content_type": str(row["content_type"]),
        "response_body": str(row["response_body"]),
        "delay_ms": int(row["delay_ms"]) if row["delay_ms"] is not None else None,
        "enabled": bool(row["enabled"]),
        "hit_count": int(row["hit_count"]),
        "created_at": _iso(row["created_at"]),
    }


def _verify_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "run_id": str(row["run_id"]),
        "tab_id": str(row["tab_id"]),
        "worktree_key": str(row["worktree_key"]),
        "task_id": row["task_id"],
        "target_url": str(row["target_url"]),
        "final_url": str(row["final_url"]),
        "verdict": str(row["verdict"]),
        "console_error_cnt": int(row["console_error_cnt"]),
        "network_error_cnt": int(row["network_error_cnt"]),
        "expect_no_console": bool(row["expect_no_console"]),
        "expect_no_5xx": bool(row["expect_no_5xx"]),
        "evidence_dir": str(row["evidence_dir"]),
        "screenshot_path": str(row["screenshot_path"]),
        "summary_json": _decode_json_obj(row["summary_json"]),
        "duration_ms": int(row["duration_ms"]) if row["duration_ms"] is not None else None,
        "created_at": _iso(row["created_at"]),
    }


# --- Tabs ---


async def create_tab(
    *,
    worktree_key: str,
    current_url: str = "about:blank",
    page_title: str = "",
    session_key: str | None = None,
    task_id: str | None = None,
    profile_id: str = "default",
    backend_kind: str = "playwright",
    created_by: str = "operator",
    tab_id: str | None = None,
    pool: Any = None,
) -> dict[str, Any]:
    wt = worktree_key.strip()
    if not wt or len(wt) > 256:
        raise ValueError("worktree_key must be 1..256 non-empty characters")
    if backend_kind not in VALID_BACKENDS:
        raise ValueError(f"backend_kind must be one of {sorted(VALID_BACKENDS)}")
    clean_profile = sanitize_profile_id(profile_id)
    partition = partition_name_for_profile(clean_profile)
    tid = tab_id or new_tab_id()
    db = pool or get_pool()
    row = await db.fetchrow(
        f"""
        INSERT INTO embedded_browser_tabs (
            tab_id, worktree_key, session_key, task_id, profile_id,
            partition_name, backend_kind, current_url, page_title, created_by
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
        RETURNING {_TAB_COLUMNS}
        """,
        tid,
        wt,
        session_key,
        task_id,
        clean_profile,
        partition,
        backend_kind,
        current_url,
        page_title,
        created_by or "operator",
    )
    return _tab_dict(row)


async def get_tab(tab_id: str, *, pool: Any = None) -> dict[str, Any] | None:
    db = pool or get_pool()
    row = await db.fetchrow(
        f"SELECT {_TAB_COLUMNS} FROM embedded_browser_tabs WHERE tab_id = $1",
        tab_id,
    )
    return _tab_dict(row) if row is not None else None


async def list_tabs(
    *,
    worktree_key: str | None = None,
    session_key: str | None = None,
    state: str | None = None,
    limit: int = 100,
    pool: Any = None,
) -> list[dict[str, Any]]:
    capped = max(1, min(int(limit), MAX_LIST_LIMIT))
    clauses: list[str] = []
    params: list[Any] = []
    if worktree_key is not None:
        params.append(worktree_key.strip())
        clauses.append(f"worktree_key = ${len(params)}")
    if session_key is not None:
        params.append(session_key)
        clauses.append(f"session_key = ${len(params)}")
    if state is not None:
        if state not in VALID_TAB_STATES:
            raise ValueError(f"state must be one of {sorted(VALID_TAB_STATES)}")
        params.append(state)
        clauses.append(f"state = ${len(params)}")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(capped)
    db = pool or get_pool()
    rows = await db.fetch(
        f"""
        SELECT {_TAB_COLUMNS}
        FROM embedded_browser_tabs
        {where}
        ORDER BY updated_at DESC, tab_id DESC
        LIMIT ${len(params)}
        """,
        *params,
    )
    return [_tab_dict(row) for row in rows]


async def update_tab_navigation(
    tab_id: str,
    *,
    current_url: str,
    page_title: str = "",
    mark_snapshot: bool = False,
    pool: Any = None,
) -> dict[str, Any] | None:
    db = pool or get_pool()
    if mark_snapshot:
        row = await db.fetchrow(
            f"""
            UPDATE embedded_browser_tabs
            SET current_url = $2,
                page_title = $3,
                last_snapshot_url = $2,
                last_snapshot_at = now(),
                updated_at = now()
            WHERE tab_id = $1 AND state = 'open'
            RETURNING {_TAB_COLUMNS}
            """,
            tab_id,
            current_url,
            page_title,
        )
    else:
        row = await db.fetchrow(
            f"""
            UPDATE embedded_browser_tabs
            SET current_url = $2,
                page_title = $3,
                updated_at = now()
            WHERE tab_id = $1 AND state = 'open'
            RETURNING {_TAB_COLUMNS}
            """,
            tab_id,
            current_url,
            page_title,
        )
    return _tab_dict(row) if row is not None else None


async def set_tab_human_control(
    tab_id: str,
    *,
    human_control: bool,
    pool: Any = None,
) -> dict[str, Any] | None:
    db = pool or get_pool()
    row = await db.fetchrow(
        f"""
        UPDATE embedded_browser_tabs
        SET human_control = $2, updated_at = now()
        WHERE tab_id = $1 AND state = 'open'
        RETURNING {_TAB_COLUMNS}
        """,
        tab_id,
        bool(human_control),
    )
    return _tab_dict(row) if row is not None else None


async def close_tab(tab_id: str, *, pool: Any = None) -> dict[str, Any] | None:
    db = pool or get_pool()
    async with db.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                f"""
                UPDATE embedded_browser_tabs
                SET state = 'closed',
                    closed_at = COALESCE(closed_at, now()),
                    updated_at = now()
                WHERE tab_id = $1
                RETURNING {_TAB_COLUMNS}
                """,
                tab_id,
            )
            if row is not None:
                await conn.execute(
                    "DELETE FROM browser_intercept_rules WHERE tab_id = $1",
                    tab_id,
                )
    return _tab_dict(row) if row is not None else None


# --- Console & Network telemetry ---


async def append_console_entries(
    tab_id: str,
    entries: Sequence[Mapping[str, Any]],
    *,
    pool: Any = None,
) -> int:
    if not entries:
        return 0
    db = pool or get_pool()
    inserted = 0
    async with db.acquire() as conn:
        async with conn.transaction():
            for item in entries:
                level = str(item.get("level") or "log").lower()
                if level not in VALID_CONSOLE_LEVELS:
                    level = "log"
                seq = int(item["seq"])
                if seq < 1:
                    raise ValueError("console entry seq must be >= 1")
                msg = str(item.get("message_text") or "")[:MAX_CONSOLE_TEXT_LEN]
                source_url = str(item.get("source_url") or "")
                line_num = item.get("line_number")
                eid = str(item.get("entry_id") or new_console_entry_id())
                result = await conn.execute(
                    """
                    INSERT INTO browser_console_entries (
                        entry_id, tab_id, seq, level, message_text, source_url, line_number
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7)
                    ON CONFLICT (tab_id, seq) DO NOTHING
                    """,
                    eid,
                    tab_id,
                    seq,
                    level,
                    msg,
                    source_url,
                    int(line_num) if line_num is not None else None,
                )
                if result.endswith("1"):
                    inserted += 1
    return inserted


async def list_console_entries(
    tab_id: str,
    *,
    level: str | None = None,
    since_seq: int = 0,
    limit: int = 200,
    pool: Any = None,
) -> list[dict[str, Any]]:
    capped = max(1, min(int(limit), MAX_LIST_LIMIT))
    clauses = ["tab_id = $1", "seq > $2"]
    params: list[Any] = [tab_id, max(0, int(since_seq))]
    if level is not None and level != "all":
        if level == "error":
            clauses.append("level IN ('error', 'pageerror')")
        elif level == "warn":
            clauses.append("level IN ('warn', 'error', 'pageerror')")
        elif level in VALID_CONSOLE_LEVELS:
            params.append(level)
            clauses.append(f"level = ${len(params)}")
        else:
            raise ValueError(f"invalid console level filter: {level!r}")
    params.append(capped)
    db = pool or get_pool()
    rows = await db.fetch(
        f"""
        SELECT {_CONSOLE_COLUMNS}
        FROM browser_console_entries
        WHERE {' AND '.join(clauses)}
        ORDER BY seq ASC
        LIMIT ${len(params)}
        """,
        *params,
    )
    return [_console_dict(row) for row in rows]


async def append_network_entries(
    tab_id: str,
    entries: Sequence[Mapping[str, Any]],
    *,
    pool: Any = None,
) -> int:
    if not entries:
        return 0
    db = pool or get_pool()
    inserted = 0
    async with db.acquire() as conn:
        async with conn.transaction():
            for item in entries:
                seq = int(item["seq"])
                if seq < 1:
                    raise ValueError("network entry seq must be >= 1")
                method = str(item.get("method") or "GET").strip().upper()[:16] or "GET"
                url = str(item.get("url") or "")
                resource_type = str(item.get("resource_type") or "fetch")
                status_code = item.get("status_code")
                if status_code is not None:
                    status_code = int(status_code)
                    if not (100 <= status_code <= 599):
                        status_code = None
                duration_ms = item.get("duration_ms")
                if duration_ms is not None:
                    duration_ms = max(0, int(duration_ms))
                error_text = str(item.get("error_text") or "")
                response_mime = str(item.get("response_mime") or "")
                body_preview = str(item.get("body_preview") or "")[:MAX_BODY_PREVIEW_LEN]
                intercepted_by = item.get("intercepted_by")
                eid = str(item.get("entry_id") or new_network_entry_id())
                result = await conn.execute(
                    """
                    INSERT INTO browser_network_entries (
                        entry_id, tab_id, seq, method, url, resource_type,
                        status_code, duration_ms, error_text, response_mime,
                        body_preview, intercepted_by
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
                    ON CONFLICT (tab_id, seq) DO NOTHING
                    """,
                    eid,
                    tab_id,
                    seq,
                    method,
                    url,
                    resource_type,
                    status_code,
                    duration_ms,
                    error_text,
                    response_mime,
                    body_preview,
                    intercepted_by,
                )
                if result.endswith("1"):
                    inserted += 1
    return inserted


async def list_network_entries(
    tab_id: str,
    *,
    status_gte: int | None = None,
    url_contains: str | None = None,
    since_seq: int = 0,
    limit: int = 200,
    pool: Any = None,
) -> list[dict[str, Any]]:
    capped = max(1, min(int(limit), MAX_LIST_LIMIT))
    clauses = ["tab_id = $1", "seq > $2"]
    params: list[Any] = [tab_id, max(0, int(since_seq))]
    if status_gte is not None:
        params.append(int(status_gte))
        clauses.append(f"(status_code >= ${len(params)} OR error_text <> '')")
    if url_contains:
        params.append(f"%{url_contains}%")
        clauses.append(f"url ILIKE ${len(params)}")
    params.append(capped)
    db = pool or get_pool()
    rows = await db.fetch(
        f"""
        SELECT {_NETWORK_COLUMNS}
        FROM browser_network_entries
        WHERE {' AND '.join(clauses)}
        ORDER BY seq ASC
        LIMIT ${len(params)}
        """,
        *params,
    )
    return [_network_dict(row) for row in rows]


# --- Intercept rules ---


async def upsert_intercept_rule(
    *,
    tab_id: str,
    url_pattern: str,
    action: str,
    method_filter: str | None = None,
    status_code: int | None = None,
    content_type: str = "application/json",
    response_body: str = "",
    delay_ms: int | None = None,
    enabled: bool = True,
    rule_id: str | None = None,
    pool: Any = None,
) -> dict[str, Any]:
    pattern = url_pattern.strip()
    if not pattern or len(pattern) > 512:
        raise ValueError("url_pattern must be 1..512 non-empty characters")
    if action not in VALID_INTERCEPT_ACTIONS:
        raise ValueError(f"action must be one of {sorted(VALID_INTERCEPT_ACTIONS)}")
    if action == "mock":
        if status_code is None or not (100 <= int(status_code) <= 599):
            raise ValueError("mock intercept requires status_code between 100 and 599")
    if action == "delay":
        if delay_ms is None or not (1 <= int(delay_ms) <= MAX_DELAY_MS):
            raise ValueError(f"delay intercept requires delay_ms between 1 and {MAX_DELAY_MS}")
    clean_method = method_filter.strip().upper()[:16] if method_filter and method_filter.strip() else None
    rid = rule_id or new_intercept_rule_id()
    db = pool or get_pool()
    row = await db.fetchrow(
        f"""
        INSERT INTO browser_intercept_rules (
            rule_id, tab_id, url_pattern, method_filter, action,
            status_code, content_type, response_body, delay_ms, enabled
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
        ON CONFLICT (rule_id) DO UPDATE SET
            url_pattern = EXCLUDED.url_pattern,
            method_filter = EXCLUDED.method_filter,
            action = EXCLUDED.action,
            status_code = EXCLUDED.status_code,
            content_type = EXCLUDED.content_type,
            response_body = EXCLUDED.response_body,
            delay_ms = EXCLUDED.delay_ms,
            enabled = EXCLUDED.enabled
        RETURNING {_INTERCEPT_COLUMNS}
        """,
        rid,
        tab_id,
        pattern,
        clean_method,
        action,
        int(status_code) if status_code is not None else None,
        content_type or "application/json",
        response_body,
        int(delay_ms) if delay_ms is not None else None,
        bool(enabled),
    )
    return _intercept_dict(row)


async def list_intercept_rules(
    tab_id: str,
    *,
    enabled_only: bool = False,
    pool: Any = None,
) -> list[dict[str, Any]]:
    db = pool or get_pool()
    where = "tab_id = $1 AND enabled = true" if enabled_only else "tab_id = $1"
    rows = await db.fetch(
        f"""
        SELECT {_INTERCEPT_COLUMNS}
        FROM browser_intercept_rules
        WHERE {where}
        ORDER BY created_at ASC, rule_id ASC
        """,
        tab_id,
    )
    return [_intercept_dict(row) for row in rows]


async def remove_intercept_rule(
    tab_id: str,
    *,
    rule_id: str | None = None,
    pool: Any = None,
) -> int:
    db = pool or get_pool()
    if rule_id:
        res = await db.execute(
            "DELETE FROM browser_intercept_rules WHERE tab_id = $1 AND rule_id = $2",
            tab_id,
            rule_id,
        )
    else:
        res = await db.execute(
            "DELETE FROM browser_intercept_rules WHERE tab_id = $1",
            tab_id,
        )
    try:
        return int(res.split()[-1])
    except (ValueError, IndexError):
        return 0


async def increment_intercept_hit(rule_id: str, *, pool: Any = None) -> None:
    db = pool or get_pool()
    await db.execute(
        "UPDATE browser_intercept_rules SET hit_count = hit_count + 1 WHERE rule_id = $1",
        rule_id,
    )


# --- Verification runs ---


async def create_verification_run(
    *,
    tab_id: str,
    worktree_key: str,
    target_url: str,
    final_url: str,
    verdict: str,
    console_error_cnt: int = 0,
    network_error_cnt: int = 0,
    expect_no_console: bool = True,
    expect_no_5xx: bool = True,
    evidence_dir: str = "",
    screenshot_path: str = "",
    summary_json: Mapping[str, Any] | None = None,
    duration_ms: int | None = None,
    task_id: str | None = None,
    run_id: str | None = None,
    pool: Any = None,
) -> dict[str, Any]:
    if verdict not in VALID_VERDICTS:
        raise ValueError(f"verdict must be one of {sorted(VALID_VERDICTS)}")
    rid = run_id or new_verification_run_id()
    db = pool or get_pool()
    row = await db.fetchrow(
        f"""
        INSERT INTO browser_verification_runs (
            run_id, tab_id, worktree_key, task_id, target_url, final_url,
            verdict, console_error_cnt, network_error_cnt,
            expect_no_console, expect_no_5xx, evidence_dir, screenshot_path,
            summary_json, duration_ms
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14::jsonb, $15)
        RETURNING {_VERIFY_COLUMNS}
        """,
        rid,
        tab_id,
        worktree_key,
        task_id,
        target_url,
        final_url,
        verdict,
        max(0, int(console_error_cnt)),
        max(0, int(network_error_cnt)),
        bool(expect_no_console),
        bool(expect_no_5xx),
        evidence_dir,
        screenshot_path,
        json.dumps(dict(summary_json or {}), ensure_ascii=False),
        max(0, int(duration_ms)) if duration_ms is not None else None,
    )
    return _verify_dict(row)


async def get_verification_run(
    run_id: str,
    *,
    pool: Any = None,
) -> dict[str, Any] | None:
    db = pool or get_pool()
    row = await db.fetchrow(
        f"SELECT {_VERIFY_COLUMNS} FROM browser_verification_runs WHERE run_id = $1",
        run_id,
    )
    return _verify_dict(row) if row is not None else None


async def list_verification_runs(
    *,
    worktree_key: str | None = None,
    tab_id: str | None = None,
    task_id: str | None = None,
    limit: int = 50,
    pool: Any = None,
) -> list[dict[str, Any]]:
    capped = max(1, min(int(limit), MAX_LIST_LIMIT))
    clauses: list[str] = []
    params: list[Any] = []
    if worktree_key is not None:
        params.append(worktree_key.strip())
        clauses.append(f"worktree_key = ${len(params)}")
    if tab_id is not None:
        params.append(tab_id)
        clauses.append(f"tab_id = ${len(params)}")
    if task_id is not None:
        params.append(task_id)
        clauses.append(f"task_id = ${len(params)}")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(capped)
    db = pool or get_pool()
    rows = await db.fetch(
        f"""
        SELECT {_VERIFY_COLUMNS}
        FROM browser_verification_runs
        {where}
        ORDER BY created_at DESC, run_id DESC
        LIMIT ${len(params)}
        """,
        *params,
    )
    return [_verify_dict(row) for row in rows]
