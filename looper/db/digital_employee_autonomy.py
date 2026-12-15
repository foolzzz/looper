"""Database storage helpers for Digital Employee Core Engine (migration 2710).

Pure DB layer (never imports ``looper.agents``). Persists on-demand Playbooks,
Manager-owned trigger bindings, durable EntityWatch state machines, L0-L3 trust
policies, and bounded ephemeral working-scratchpad entries.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from .connection import get_pool

VALID_STAKES_LEVELS = frozenset({"low", "medium", "high", "critical"})
VALID_TRIGGER_KINDS = frozenset({"schedule", "webhook"})
VALID_WATCH_STATES = frozenset({
    "watching",
    "triaging",
    "waiting_gate",
    "acting",
    "human_takeover_paused",
    "circuit_broken",
    "resolved",
})
VALID_AUTONOMY_LEVELS = frozenset({"L0_suggest", "L1_confirm", "L2_act_notify", "L3_silent"})

_PLAYBOOK_COLUMNS = (
    "playbook_id, manager_id, slug, title, trigger_keywords_json, sop_markdown, "
    "required_tools_json, stakes_level, enabled, version, updated_at"
)
_TRIGGER_COLUMNS = "binding_id, manager_id, trigger_kind, trigger_id, created_at"
_WATCH_COLUMNS = (
    "watch_id, manager_id, entity_kind, entity_ref, state, last_fingerprint, "
    "attempt_count, max_attempts, human_takeover, bot_allowlist_json, "
    "metadata_json, updated_at, created_at"
)
_TRUST_COLUMNS = (
    "policy_id, manager_id, action_class, stakes_level, autonomy_level, "
    "consecutive_successes, consecutive_rejections, auto_demote_threshold, updated_at"
)
_SCRATCHPAD_COLUMNS = (
    "entry_id, manager_id, key, content, pinned, archived, tidy_batch_id, updated_at, created_at"
)


def _decode_json(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return default
    return value


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _playbook_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    data = dict(row)
    keywords = _decode_json(data.pop("trigger_keywords_json", None), [])
    tools = _decode_json(data.pop("required_tools_json", None), [])
    data["trigger_keywords"] = [str(item) for item in keywords] if isinstance(keywords, list) else []
    data["required_tools"] = [str(item) for item in tools] if isinstance(tools, list) else []
    data["enabled"] = bool(data.get("enabled", True))
    data["version"] = int(data.get("version", 1))
    data["updated_at"] = _iso(data.get("updated_at"))
    return data


def _trigger_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    data = dict(row)
    data["created_at"] = _iso(data.get("created_at"))
    return data


def _watch_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    data = dict(row)
    allowlist = _decode_json(data.pop("bot_allowlist_json", None), [])
    metadata = _decode_json(data.pop("metadata_json", None), {})
    data["bot_allowlist"] = [str(item) for item in allowlist] if isinstance(allowlist, list) else []
    data["metadata"] = metadata if isinstance(metadata, dict) else {}
    data["attempt_count"] = int(data.get("attempt_count", 0))
    data["max_attempts"] = int(data.get("max_attempts", 3))
    data["human_takeover"] = bool(data.get("human_takeover", False))
    data["updated_at"] = _iso(data.get("updated_at"))
    data["created_at"] = _iso(data.get("created_at"))
    return data


def _trust_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    data = dict(row)
    data["consecutive_successes"] = int(data.get("consecutive_successes", 0))
    data["consecutive_rejections"] = int(data.get("consecutive_rejections", 0))
    data["auto_demote_threshold"] = int(data.get("auto_demote_threshold", 2))
    data["updated_at"] = _iso(data.get("updated_at"))
    return data


def _scratchpad_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    data = dict(row)
    data["pinned"] = bool(data.get("pinned", False))
    data["archived"] = bool(data.get("archived", False))
    data["updated_at"] = _iso(data.get("updated_at"))
    data["created_at"] = _iso(data.get("created_at"))
    return data


# --- Playbooks ---


async def list_playbooks(
    manager_id: str | None = None,
    *,
    enabled_only: bool = False,
    pool=None,
) -> list[dict[str, Any]]:
    pool = pool or get_pool()
    clauses: list[str] = []
    params: list[Any] = []
    if manager_id is not None:
        params.append(manager_id)
        clauses.append(f"manager_id = ${len(params)}")
    if enabled_only:
        clauses.append("enabled = true")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = await pool.fetch(
        f"SELECT {_PLAYBOOK_COLUMNS} FROM manager_playbooks {where} ORDER BY manager_id ASC, slug ASC",
        *params,
    )
    return [_playbook_dict(row) for row in rows]


async def get_playbook(playbook_id: str, *, pool=None) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"SELECT {_PLAYBOOK_COLUMNS} FROM manager_playbooks WHERE playbook_id = $1",
        playbook_id,
    )
    return _playbook_dict(row) if row is not None else None


async def upsert_playbook(
    *,
    manager_id: str,
    slug: str,
    title: str,
    trigger_keywords: Sequence[str] = (),
    sop_markdown: str = "",
    required_tools: Sequence[str] = (),
    stakes_level: str = "medium",
    enabled: bool = True,
    playbook_id: str | None = None,
    pool=None,
) -> dict[str, Any]:
    if stakes_level not in VALID_STAKES_LEVELS:
        raise ValueError(f"unsupported stakes_level: {stakes_level!r}")
    pool = pool or get_pool()
    pid = playbook_id or f"pb-{uuid.uuid4().hex[:12]}"
    kw_json = json.dumps([str(k).strip() for k in trigger_keywords if str(k).strip()], ensure_ascii=False)
    tools_json = json.dumps([str(t).strip() for t in required_tools if str(t).strip()], ensure_ascii=False)
    row = await pool.fetchrow(
        f"""
        INSERT INTO manager_playbooks (
            playbook_id, manager_id, slug, title, trigger_keywords_json,
            sop_markdown, required_tools_json, stakes_level, enabled, version
        )
        VALUES ($1, $2, $3, $4, $5::jsonb, $6, $7::jsonb, $8, $9, 1)
        ON CONFLICT (manager_id, slug) DO UPDATE SET
            title = EXCLUDED.title,
            trigger_keywords_json = EXCLUDED.trigger_keywords_json,
            sop_markdown = EXCLUDED.sop_markdown,
            required_tools_json = EXCLUDED.required_tools_json,
            stakes_level = EXCLUDED.stakes_level,
            enabled = EXCLUDED.enabled,
            version = manager_playbooks.version + 1,
            updated_at = now()
        RETURNING {_PLAYBOOK_COLUMNS}
        """,
        pid,
        manager_id,
        slug,
        title,
        kw_json,
        sop_markdown,
        tools_json,
        stakes_level,
        bool(enabled),
    )
    return _playbook_dict(row)


async def delete_playbook(playbook_id: str, *, pool=None) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"DELETE FROM manager_playbooks WHERE playbook_id = $1 RETURNING {_PLAYBOOK_COLUMNS}",
        playbook_id,
    )
    return _playbook_dict(row) if row is not None else None


# --- Owned Triggers ---


async def list_owned_triggers(
    manager_id: str | None = None,
    *,
    trigger_kind: str | None = None,
    pool=None,
) -> list[dict[str, Any]]:
    pool = pool or get_pool()
    clauses: list[str] = []
    params: list[Any] = []
    if manager_id is not None:
        params.append(manager_id)
        clauses.append(f"manager_id = ${len(params)}")
    if trigger_kind is not None:
        if trigger_kind not in VALID_TRIGGER_KINDS:
            raise ValueError(f"unsupported trigger_kind: {trigger_kind!r}")
        params.append(trigger_kind)
        clauses.append(f"trigger_kind = ${len(params)}")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = await pool.fetch(
        f"SELECT {_TRIGGER_COLUMNS} FROM manager_owned_triggers {where} "
        "ORDER BY created_at DESC, binding_id ASC",
        *params,
    )
    return [_trigger_dict(row) for row in rows]


async def get_owned_trigger_by_ref(
    trigger_kind: str,
    trigger_id: str,
    *,
    pool=None,
) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"SELECT {_TRIGGER_COLUMNS} FROM manager_owned_triggers "
        "WHERE trigger_kind = $1 AND trigger_id = $2",
        trigger_kind,
        trigger_id,
    )
    return _trigger_dict(row) if row is not None else None


async def bind_owned_trigger(
    *,
    manager_id: str,
    trigger_kind: str,
    trigger_id: str,
    binding_id: str | None = None,
    pool=None,
) -> dict[str, Any]:
    if trigger_kind not in VALID_TRIGGER_KINDS:
        raise ValueError(f"unsupported trigger_kind: {trigger_kind!r}")
    pool = pool or get_pool()
    existing = await get_owned_trigger_by_ref(trigger_kind, trigger_id, pool=pool)
    if existing is not None:
        if existing["manager_id"] == manager_id:
            return existing
        raise PermissionError(
            f"{trigger_kind} {trigger_id!r} is already owned by manager {existing['manager_id']!r}"
        )
    bid = binding_id or f"trg-{uuid.uuid4().hex[:12]}"
    row = await pool.fetchrow(
        f"""
        INSERT INTO manager_owned_triggers (binding_id, manager_id, trigger_kind, trigger_id)
        VALUES ($1, $2, $3, $4)
        RETURNING {_TRIGGER_COLUMNS}
        """,
        bid,
        manager_id,
        trigger_kind,
        trigger_id,
    )
    return _trigger_dict(row)


async def unbind_owned_trigger(
    *,
    binding_id: str | None = None,
    manager_id: str | None = None,
    trigger_kind: str | None = None,
    trigger_id: str | None = None,
    pool=None,
) -> dict[str, Any] | None:
    pool = pool or get_pool()
    if binding_id:
        row = await pool.fetchrow(
            f"DELETE FROM manager_owned_triggers WHERE binding_id = $1 RETURNING {_TRIGGER_COLUMNS}",
            binding_id,
        )
        return _trigger_dict(row) if row is not None else None
    if trigger_kind and trigger_id:
        if manager_id:
            row = await pool.fetchrow(
                f"DELETE FROM manager_owned_triggers "
                "WHERE manager_id = $1 AND trigger_kind = $2 AND trigger_id = $3 "
                f"RETURNING {_TRIGGER_COLUMNS}",
                manager_id,
                trigger_kind,
                trigger_id,
            )
        else:
            row = await pool.fetchrow(
                f"DELETE FROM manager_owned_triggers "
                "WHERE trigger_kind = $1 AND trigger_id = $2 "
                f"RETURNING {_TRIGGER_COLUMNS}",
                trigger_kind,
                trigger_id,
            )
        return _trigger_dict(row) if row is not None else None
    raise ValueError("provide binding_id or (trigger_kind, trigger_id)")


# --- Entity Watches ---


async def list_watches(
    manager_id: str | None = None,
    *,
    state: str | None = None,
    entity_kind: str | None = None,
    pool=None,
) -> list[dict[str, Any]]:
    pool = pool or get_pool()
    clauses: list[str] = []
    params: list[Any] = []
    if manager_id is not None:
        params.append(manager_id)
        clauses.append(f"manager_id = ${len(params)}")
    if state is not None:
        if state not in VALID_WATCH_STATES:
            raise ValueError(f"unsupported watch state: {state!r}")
        params.append(state)
        clauses.append(f"state = ${len(params)}")
    if entity_kind is not None:
        params.append(entity_kind)
        clauses.append(f"entity_kind = ${len(params)}")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = await pool.fetch(
        f"SELECT {_WATCH_COLUMNS} FROM entity_watches {where} ORDER BY updated_at DESC, watch_id ASC",
        *params,
    )
    return [_watch_dict(row) for row in rows]


async def get_watch(watch_id: str, *, pool=None) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"SELECT {_WATCH_COLUMNS} FROM entity_watches WHERE watch_id = $1",
        watch_id,
    )
    return _watch_dict(row) if row is not None else None


async def upsert_watch(
    *,
    manager_id: str,
    entity_kind: str,
    entity_ref: str,
    state: str = "watching",
    last_fingerprint: str = "",
    attempt_count: int = 0,
    max_attempts: int = 3,
    human_takeover: bool = False,
    bot_allowlist: Sequence[str] = (),
    metadata: Mapping[str, Any] | None = None,
    watch_id: str | None = None,
    pool=None,
) -> dict[str, Any]:
    if state not in VALID_WATCH_STATES:
        raise ValueError(f"unsupported watch state: {state!r}")
    if attempt_count < 0:
        raise ValueError("attempt_count must be >= 0")
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1")
    pool = pool or get_pool()
    wid = watch_id or f"ew-{uuid.uuid4().hex[:12]}"
    allowlist_json = json.dumps([str(b).strip() for b in bot_allowlist if str(b).strip()], ensure_ascii=False)
    meta_json = json.dumps(dict(metadata or {}), ensure_ascii=False)
    row = await pool.fetchrow(
        f"""
        INSERT INTO entity_watches (
            watch_id, manager_id, entity_kind, entity_ref, state, last_fingerprint,
            attempt_count, max_attempts, human_takeover, bot_allowlist_json, metadata_json
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10::jsonb, $11::jsonb)
        ON CONFLICT (manager_id, entity_kind, entity_ref) DO UPDATE SET
            state = EXCLUDED.state,
            last_fingerprint = EXCLUDED.last_fingerprint,
            attempt_count = EXCLUDED.attempt_count,
            max_attempts = EXCLUDED.max_attempts,
            human_takeover = EXCLUDED.human_takeover,
            bot_allowlist_json = EXCLUDED.bot_allowlist_json,
            metadata_json = EXCLUDED.metadata_json,
            updated_at = now()
        RETURNING {_WATCH_COLUMNS}
        """,
        wid,
        manager_id,
        entity_kind,
        entity_ref,
        state,
        last_fingerprint,
        int(attempt_count),
        int(max_attempts),
        bool(human_takeover),
        allowlist_json,
        meta_json,
    )
    return _watch_dict(row)


async def update_watch(
    watch_id: str,
    *,
    state: str,
    last_fingerprint: str | None = None,
    attempt_count: int | None = None,
    max_attempts: int | None = None,
    human_takeover: bool | None = None,
    bot_allowlist: Sequence[str] | None = None,
    metadata: Mapping[str, Any] | None = None,
    pool=None,
) -> dict[str, Any] | None:
    if state not in VALID_WATCH_STATES:
        raise ValueError(f"unsupported watch state: {state!r}")
    sets: list[str] = ["state = $2", "updated_at = now()"]
    params: list[Any] = [watch_id, state]

    def _add(column: str, value: Any, *, cast: str = "") -> None:
        params.append(value)
        sets.append(f"{column} = ${len(params)}{cast}")

    if last_fingerprint is not None:
        _add("last_fingerprint", last_fingerprint)
    if attempt_count is not None:
        _add("attempt_count", int(attempt_count))
    if max_attempts is not None:
        _add("max_attempts", int(max_attempts))
    if human_takeover is not None:
        _add("human_takeover", bool(human_takeover))
    if bot_allowlist is not None:
        _add(
            "bot_allowlist_json",
            json.dumps([str(b).strip() for b in bot_allowlist if str(b).strip()], ensure_ascii=False),
            cast="::jsonb",
        )
    if metadata is not None:
        _add("metadata_json", json.dumps(dict(metadata), ensure_ascii=False), cast="::jsonb")

    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"""
        UPDATE entity_watches
        SET {", ".join(sets)}
        WHERE watch_id = $1
        RETURNING {_WATCH_COLUMNS}
        """,
        *params,
    )
    return _watch_dict(row) if row is not None else None


# --- Trust Policies ---


async def list_trust_policies(
    manager_id: str | None = None,
    *,
    pool=None,
) -> list[dict[str, Any]]:
    pool = pool or get_pool()
    if manager_id is not None:
        rows = await pool.fetch(
            f"SELECT {_TRUST_COLUMNS} FROM manager_trust_policies "
            "WHERE manager_id = $1 ORDER BY action_class ASC",
            manager_id,
        )
    else:
        rows = await pool.fetch(
            f"SELECT {_TRUST_COLUMNS} FROM manager_trust_policies "
            "ORDER BY manager_id ASC, action_class ASC"
        )
    return [_trust_dict(row) for row in rows]


async def get_trust_policy(
    manager_id: str,
    action_class: str,
    *,
    pool=None,
) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"SELECT {_TRUST_COLUMNS} FROM manager_trust_policies "
        "WHERE manager_id = $1 AND action_class = $2",
        manager_id,
        action_class,
    )
    return _trust_dict(row) if row is not None else None


async def upsert_trust_policy(
    *,
    manager_id: str,
    action_class: str,
    stakes_level: str = "medium",
    autonomy_level: str = "L1_confirm",
    consecutive_successes: int = 0,
    consecutive_rejections: int = 0,
    auto_demote_threshold: int = 2,
    policy_id: str | None = None,
    pool=None,
) -> dict[str, Any]:
    if stakes_level not in VALID_STAKES_LEVELS:
        raise ValueError(f"unsupported stakes_level: {stakes_level!r}")
    if autonomy_level not in VALID_AUTONOMY_LEVELS:
        raise ValueError(f"unsupported autonomy_level: {autonomy_level!r}")
    if auto_demote_threshold < 1:
        raise ValueError("auto_demote_threshold must be >= 1")
    pool = pool or get_pool()
    pid = policy_id or f"tp-{uuid.uuid4().hex[:12]}"
    row = await pool.fetchrow(
        f"""
        INSERT INTO manager_trust_policies (
            policy_id, manager_id, action_class, stakes_level, autonomy_level,
            consecutive_successes, consecutive_rejections, auto_demote_threshold
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
        ON CONFLICT (manager_id, action_class) DO UPDATE SET
            stakes_level = EXCLUDED.stakes_level,
            autonomy_level = EXCLUDED.autonomy_level,
            consecutive_successes = EXCLUDED.consecutive_successes,
            consecutive_rejections = EXCLUDED.consecutive_rejections,
            auto_demote_threshold = EXCLUDED.auto_demote_threshold,
            updated_at = now()
        RETURNING {_TRUST_COLUMNS}
        """,
        pid,
        manager_id,
        action_class,
        stakes_level,
        autonomy_level,
        max(0, int(consecutive_successes)),
        max(0, int(consecutive_rejections)),
        int(auto_demote_threshold),
    )
    return _trust_dict(row)


# --- Working Scratchpad ---


async def list_scratchpad_entries(
    manager_id: str,
    *,
    include_archived: bool = False,
    pool=None,
) -> list[dict[str, Any]]:
    pool = pool or get_pool()
    if include_archived:
        rows = await pool.fetch(
            f"SELECT {_SCRATCHPAD_COLUMNS} FROM manager_scratchpad_entries "
            "WHERE manager_id = $1 ORDER BY updated_at DESC, entry_id ASC",
            manager_id,
        )
    else:
        rows = await pool.fetch(
            f"SELECT {_SCRATCHPAD_COLUMNS} FROM manager_scratchpad_entries "
            "WHERE manager_id = $1 AND archived = false ORDER BY updated_at DESC, entry_id ASC",
            manager_id,
        )
    return [_scratchpad_dict(row) for row in rows]


async def upsert_scratchpad_entry(
    *,
    manager_id: str,
    key: str,
    content: str = "",
    pinned: bool = False,
    archived: bool = False,
    tidy_batch_id: str | None = None,
    entry_id: str | None = None,
    pool=None,
) -> dict[str, Any]:
    pool = pool or get_pool()
    eid = entry_id or f"sp-{uuid.uuid4().hex[:12]}"
    row = await pool.fetchrow(
        f"""
        INSERT INTO manager_scratchpad_entries (
            entry_id, manager_id, key, content, pinned, archived, tidy_batch_id
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7)
        ON CONFLICT (entry_id) DO UPDATE SET
            key = EXCLUDED.key,
            content = EXCLUDED.content,
            pinned = EXCLUDED.pinned,
            archived = EXCLUDED.archived,
            tidy_batch_id = EXCLUDED.tidy_batch_id,
            updated_at = now()
        RETURNING {_SCRATCHPAD_COLUMNS}
        """,
        eid,
        manager_id,
        key,
        content,
        bool(pinned),
        bool(archived),
        tidy_batch_id,
    )
    return _scratchpad_dict(row)


async def apply_scratchpad_tidy_batch(
    manager_id: str,
    entry_ids: Sequence[str],
    tidy_batch_id: str,
    *,
    pool=None,
) -> list[dict[str, Any]]:
    if not entry_ids:
        return []
    pool = pool or get_pool()
    rows = await pool.fetch(
        f"""
        UPDATE manager_scratchpad_entries
        SET archived = true, tidy_batch_id = $3, updated_at = now()
        WHERE manager_id = $1 AND entry_id = ANY($2::text[]) AND pinned = false AND archived = false
        RETURNING {_SCRATCHPAD_COLUMNS}
        """,
        manager_id,
        list(entry_ids),
        tidy_batch_id,
    )
    return [_scratchpad_dict(row) for row in rows]


async def undo_scratchpad_tidy_batch(
    tidy_batch_id: str,
    *,
    manager_id: str | None = None,
    pool=None,
) -> list[dict[str, Any]]:
    pool = pool or get_pool()
    if manager_id is not None:
        rows = await pool.fetch(
            f"""
            UPDATE manager_scratchpad_entries
            SET archived = false, tidy_batch_id = NULL, updated_at = now()
            WHERE manager_id = $1 AND tidy_batch_id = $2 AND archived = true
            RETURNING {_SCRATCHPAD_COLUMNS}
            """,
            manager_id,
            tidy_batch_id,
        )
    else:
        rows = await pool.fetch(
            f"""
            UPDATE manager_scratchpad_entries
            SET archived = false, tidy_batch_id = NULL, updated_at = now()
            WHERE tidy_batch_id = $1 AND archived = true
            RETURNING {_SCRATCHPAD_COLUMNS}
            """,
            tidy_batch_id,
        )
    return [_scratchpad_dict(row) for row in rows]
