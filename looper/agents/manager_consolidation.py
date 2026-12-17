"""Unified Digital Employee consolidation engine.

Compiles scenario Managers (``manager-*``) into on-demand Playbooks, task
templates, routing rules, chat bindings, owned triggers, active Work Ledger
items, and routing aliases on the single primary Digital Employee
(``id="manager"``), then non-destructively retires consolidated sources
(``enabled=False, routing_mode="off"``) without deleting chat history or tasks.

Zero model or provider identifiers appear here (RFC 0001).
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Mapping, Sequence
from typing import Any

import asyncpg

from ..db import (
    chat_bindings as db_chat_bindings,
    connection as db_connection,
    digital_employee_autonomy as db_autonomy,
    ledger as db_ledger,
    managers as db_managers,
    routing_rules as db_routing_rules,
)
from . import managers_api, playbooks
from .ops import ErrorCode, PublicOpError

logger = logging.getLogger(__name__)

DEFAULT_MANAGER_ID = db_managers.DEFAULT_MANAGER_ID
DEFAULT_UNIFIED_NAME = "数字员工"
DEFAULT_SECRETARY_NAME = "前台秘书"
DEFAULT_SECRETARY_DESCRIPTION = (
    "内置前台秘书：默认统一接待日常对话，轻量问题直接回复，领域工作自动委派给对应的后台数字员工跟进。"
)
DEFAULT_SECRETARY_ROUTING_HINT = "默认前台接待秘书，负责综合问答与跨领域任务分派。"
_DEFAULT_SECRETARY_ALIASES = ("秘书", "secretary", "前台")
_GENERIC_FRONTDESK_ALIASES = frozenset({"管家", "main", "default", "秘书", "secretary", "前台"})
DEFAULT_LEGACY_NAMES = frozenset({"", "管家", "manager", "manager (管家)", "manager(管家)"})
_GENERIC_SECRETARY_NAMES = DEFAULT_LEGACY_NAMES | frozenset(
    {"数字员工", "前台秘书", "front-desk secretary", "digital employee"}
)
_DELEGATION_SETTING_KEY = "manager.delegation.enabled"
_ACTIVE_WORK_BUCKETS = frozenset({"open", "blocked", "waiting_external"})
_TEMPLATE_KEY_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_HINT_PHRASE_SPLIT_RE = re.compile(r"[,，、;；|\n]+")
_HINT_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_-]{1,23}|[\u4e00-\u9fff]{2,12}")
_MAX_TRIGGER_KEYWORDS = 24


def _source_key(manager_id: str) -> str:
    raw = manager_id.removeprefix("manager-") if manager_id.startswith("manager-") else manager_id
    cleaned = re.sub(r"[^a-z0-9_-]+", "-", raw.strip().lower()).strip("-_")
    return cleaned or "scenario"


def _consolidated_playbook_slug(source_key: str) -> str:
    candidate = f"consolidated-{source_key}"
    if len(candidate) > 64:
        digest = hashlib.sha256(source_key.encode("utf-8")).hexdigest()[:6]
        stem = candidate[:57].rstrip("-_")
        candidate = f"{stem}-{digest}"
    return playbooks.normalize_slug(candidate)


def _prefixed_template_key(source_key: str, template_key: str) -> str:
    clean_src = re.sub(r"[^a-z0-9_-]+", "-", source_key.strip().lower()).strip("-_") or "m"
    if not clean_src[0].isalpha():
        clean_src = f"m-{clean_src}"
    clean_tpl = re.sub(r"[^a-z0-9_-]+", "-", template_key.strip().lower()).strip("-_") or "tpl"
    candidate = f"{clean_src}-{clean_tpl}"
    if len(candidate) <= 32 and _TEMPLATE_KEY_RE.fullmatch(candidate):
        return candidate
    digest = hashlib.sha256(f"{source_key}:{template_key}".encode("utf-8")).hexdigest()[:6]
    stem = candidate[:25].rstrip("-_")
    if not stem or not stem[0].isalpha():
        stem = f"m-{stem}"[:25].rstrip("-_")
    return f"{stem}-{digest}"


def _derive_trigger_keywords(source: Mapping[str, Any]) -> list[str]:
    """Derive deduplicated Playbook trigger keywords from routing_aliases and routing_hint."""
    keywords: list[str] = []
    seen: set[str] = set()

    def _add(raw: str) -> None:
        token = raw.strip().lstrip("#").strip()
        if not token or len(token) > 48:
            return
        folded = token.casefold()
        if folded not in seen and len(keywords) < _MAX_TRIGGER_KEYWORDS:
            seen.add(folded)
            keywords.append(token)

    for alias in source.get("routing_aliases") or ():
        if isinstance(alias, str):
            _add(alias)

    hint = str(source.get("routing_hint") or "").strip()
    if hint:
        for phrase in _HINT_PHRASE_SPLIT_RE.split(hint):
            cleaned_phrase = phrase.strip(" .。:：!！?？()（）[]【】\"'")
            if not cleaned_phrase:
                continue
            if 2 <= len(cleaned_phrase) <= 32:
                _add(cleaned_phrase)
            for match in _HINT_TOKEN_RE.findall(cleaned_phrase.lower()):
                _add(match)

    if not keywords:
        name = str(source.get("name") or "").strip()
        if name:
            _add(name)
        _add(_source_key(str(source.get("id") or "")))

    return keywords


def _compile_playbook_markdown(
    source: Mapping[str, Any],
    *,
    project_names: Mapping[str, str],
) -> str:
    """Compile a scenario Manager's prompt and scoped context into Playbook SOP markdown."""
    sections: list[str] = []
    meta_lines: list[str] = [f"- Consolidated from: `{source['id']}`"]
    description = str(source.get("description") or "").strip()
    if description:
        meta_lines.append(f"- Summary: {description}")
    routing_hint = str(source.get("routing_hint") or "").strip()
    if routing_hint:
        meta_lines.append(f"- Routing hint: {routing_hint}")
    scope_projects = [str(pid) for pid in (source.get("scope_project_ids") or ()) if str(pid).strip()]
    if scope_projects:
        rendered = [
            f"{project_names[pid]} (`{pid}`)" if pid in project_names else f"`{pid}`"
            for pid in scope_projects
        ]
        meta_lines.append(f"- Scoped projects: {', '.join(rendered)}")
    sections.append("\n".join(meta_lines))

    system_prompt = str(source.get("system_prompt") or "").strip()
    if system_prompt:
        sections.append(system_prompt)
    return "\n\n".join(sections)


def _normalize_template_payload(template: Mapping[str, Any]) -> dict[str, Any]:
    payload = {field: template.get(field) for field in db_managers._TEMPLATE_FIELDS}
    payload["role_templates"] = list(payload.get("role_templates") or [])
    payload["inputs"] = list(payload.get("inputs") or [])
    payload["description"] = payload.get("description") or ""
    payload["work_dir"] = payload.get("work_dir") or ""
    payload["requirement"] = payload.get("requirement") or ""
    payload["planner_instructions"] = payload.get("planner_instructions") or ""
    return payload


def _templates_equal(existing: Mapping[str, Any], candidate: Mapping[str, Any]) -> bool:
    left = _normalize_template_payload(existing)
    right = _normalize_template_payload(candidate)
    return left == right


def _normalize_rename_target(rename_default_to: str | None) -> str | None:
    if rename_default_to is None:
        return None
    if not isinstance(rename_default_to, str):
        raise ValueError("rename_default_to must be a string or null")
    if "\n" in rename_default_to or "\r" in rename_default_to:
        raise ValueError("rename_default_to must be a single line")
    cleaned = " ".join(rename_default_to.split())
    if not cleaned:
        return None
    if len(cleaned) > managers_api.NAME_MAX:
        raise ValueError(f"rename_default_to must be at most {managers_api.NAME_MAX} characters")
    return cleaned


def _validate_source_manager_ids(source_manager_ids: Sequence[str] | None) -> list[str] | None:
    if source_manager_ids is None:
        return None
    if isinstance(source_manager_ids, (str, bytes)):
        raise ValueError("source_manager_ids must be a list of Manager IDs")
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in source_manager_ids:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("source_manager_ids must contain non-empty Manager IDs")
        mid = raw.strip()
        if mid == DEFAULT_MANAGER_ID:
            raise ValueError("cannot consolidate the default Manager ('manager') into itself")
        if mid not in seen:
            seen.add(mid)
            cleaned.append(mid)
    return cleaned


async def _fetch_project_names(
    reader: asyncpg.Pool | asyncpg.Connection,
    project_ids: Sequence[str],
) -> dict[str, str]:
    ids = sorted({pid for pid in project_ids if pid})
    if not ids:
        return {}
    rows = await reader.fetch("SELECT id, name FROM projects WHERE id = ANY($1::text[])", ids)
    return {str(row["id"]): str(row["name"]) for row in rows}


async def _fetch_active_ledger_items(
    reader: asyncpg.Pool | asyncpg.Connection,
    source_ids: Sequence[str],
) -> list[dict[str, Any]]:
    """Fetch open/blocked/waiting_external Work Ledger items scoped to any source Manager."""
    found: dict[int, dict[str, Any]] = {}
    for source_id in source_ids:
        args: list[Any] = []
        where: list[str] = []
        scope_sql = db_ledger._manager_scope_clause(args, source_id)
        if scope_sql:
            where.append(scope_sql)
        where.append(db_ledger._status_clause("open", args))
        rows = await reader.fetch(
            db_ledger._SELECT + " WHERE " + " AND ".join(where) + " ORDER BY i.id ASC",
            *args,
        )
        for row in rows:
            item = db_ledger.item_view(row)
            bucket = db_ledger.work_bucket(item)
            if bucket not in _ACTIVE_WORK_BUCKETS:
                continue
            number = int(item["number"])
            if number not in found:
                found[number] = {
                    "item_id": item["id"],
                    "number": number,
                    "title": item["title"],
                    "bucket": bucket,
                    "source_manager_id": source_id,
                    "target_scope": db_ledger.DEFAULT_MANAGER_SCOPE,
                }
    return [found[num] for num in sorted(found)]


async def _apply_routing_rule_update(
    conn: asyncpg.Connection,
    *,
    rule_id: str,
    action: str,
    new_pool: list[str] | None,
) -> None:
    if action == db_routing_rules.RoutingRuleAction.ROUTE_TO.value:
        await conn.execute(
            "UPDATE routing_rules SET target_manager_id = $2, updated_at = now() WHERE id = $1",
            rule_id,
            DEFAULT_MANAGER_ID,
        )
    elif action == db_routing_rules.RoutingRuleAction.NARROW_POOL.value and new_pool is not None:
        await conn.execute(
            "UPDATE routing_rules SET pool_manager_ids = $2::text[], updated_at = now() WHERE id = $1",
            rule_id,
            new_pool,
        )


async def _apply_chat_binding_updates(
    conn: asyncpg.Connection,
    *,
    bindings: Sequence[Mapping[str, Any]],
    selected_ids: set[str],
) -> None:
    selected_list = sorted(selected_ids)
    for binding in bindings:
        channel_id = binding["channel_id"]
        chat_id = binding["chat_id"]
        primary_is_selected = binding["manager_id"] in selected_ids
        pool_rows = list(binding.get("pool_managers") or ())
        pool_has_selected = any(pm["manager_id"] in selected_ids for pm in pool_rows)

        if primary_is_selected:
            await conn.execute(
                "UPDATE manager_chat_bindings SET manager_id = $3 WHERE channel_id = $1 AND chat_id = $2",
                channel_id,
                chat_id,
                DEFAULT_MANAGER_ID,
            )
            # Primary is now 'manager'; remove any redundant secondary entry for 'manager' or consolidated sources.
            await conn.execute(
                "DELETE FROM chat_binding_managers "
                "WHERE channel_id = $1 AND chat_id = $2 AND manager_id = ANY($3::text[])",
                channel_id,
                chat_id,
                [DEFAULT_MANAGER_ID, *selected_list],
            )
        elif pool_has_selected:
            primary_is_default = binding["manager_id"] == DEFAULT_MANAGER_ID
            pool_has_default = any(pm["manager_id"] == DEFAULT_MANAGER_ID for pm in pool_rows)
            if primary_is_default or pool_has_default:
                await conn.execute(
                    "DELETE FROM chat_binding_managers "
                    "WHERE channel_id = $1 AND chat_id = $2 AND manager_id = ANY($3::text[])",
                    channel_id,
                    chat_id,
                    selected_list,
                )
            else:
                # Promote the highest-priority (lowest integer) consolidated pool row to 'manager', delete the rest.
                matching = [pm for pm in pool_rows if pm["manager_id"] in selected_ids]
                keeper_mid = matching[0]["manager_id"]
                extras = [pm["manager_id"] for pm in matching[1:]]
                if extras:
                    await conn.execute(
                        "DELETE FROM chat_binding_managers "
                        "WHERE channel_id = $1 AND chat_id = $2 AND manager_id = ANY($3::text[])",
                        channel_id,
                        chat_id,
                        extras,
                    )
                await conn.execute(
                    "UPDATE chat_binding_managers SET manager_id = $4 "
                    "WHERE channel_id = $1 AND chat_id = $2 AND manager_id = $3",
                    channel_id,
                    chat_id,
                    keeper_mid,
                    DEFAULT_MANAGER_ID,
                )


async def _apply_trigger_updates(
    conn: asyncpg.Connection,
    *,
    binding_ids: Sequence[str],
) -> None:
    if not binding_ids:
        return
    await conn.execute(
        "UPDATE manager_owned_triggers SET manager_id = $2 WHERE binding_id = ANY($1::text[])",
        list(binding_ids),
        DEFAULT_MANAGER_ID,
    )


async def _apply_ledger_updates(
    conn: asyncpg.Connection,
    *,
    item_numbers: Sequence[int],
    source_ids: Sequence[str],
) -> None:
    if not item_numbers or not source_ids:
        return
    numbers = list(item_numbers)
    sources = list(source_ids)
    # Re-scope owner_ref on manager-owned items to 'default', and re-point add-event manager_id to 'manager'
    # (which satisfies ledger_events.manager_id REFERENCES managers(id) and belongs to DEFAULT_MANAGER_SCOPE).
    await conn.execute(
        "UPDATE ledger_items SET owner_ref = $3, updated_at = now() "
        "WHERE id = ANY($1::bigint[]) AND owner_kind = 'manager' AND owner_ref = ANY($2::text[])",
        numbers,
        sources,
        db_ledger.DEFAULT_MANAGER_SCOPE,
    )
    await conn.execute(
        "UPDATE ledger_events SET manager_id = $3 "
        "WHERE item_id = ANY($1::bigint[]) AND action = 'add' AND manager_id = ANY($2::text[])",
        numbers,
        sources,
        DEFAULT_MANAGER_ID,
    )


async def _build_and_optionally_apply(
    reader: asyncpg.Pool | asyncpg.Connection,
    *,
    requested_ids: list[str] | None,
    include_explicit_only: bool,
    include_disabled: bool,
    target_default_name: str | None,
    dry_run: bool,
) -> tuple[dict[str, Any], list[str]]:
    if not dry_run:
        await db_managers.lock_managers(reader)

    all_managers = await db_managers.list_managers(pool=reader)
    by_id = {row["id"]: row for row in all_managers}
    default_row = by_id.get(DEFAULT_MANAGER_ID)
    if default_row is None:
        raise LookupError("default Manager 'manager' not found")

    scenario_rows = sorted(
        (row for row in all_managers if row["id"] != DEFAULT_MANAGER_ID),
        key=lambda row: str(row["id"]),
    )

    selected_rows: list[dict[str, Any]] = []
    skipped_sources: list[dict[str, Any]] = []

    if requested_ids is not None:
        for mid in requested_ids:
            if mid not in by_id:
                raise LookupError(f"Manager not found: {mid!r}")
        requested_set = set(requested_ids)
        selected_rows = [by_id[mid] for mid in requested_ids]
        for row in scenario_rows:
            if row["id"] not in requested_set:
                skipped_sources.append({
                    "manager_id": row["id"],
                    "name": row["name"],
                    "routing_mode": row.get("routing_mode") or managers_api.ManagerRoutingMode.EXPLICIT_ONLY.value,
                    "enabled": bool(row["enabled"]),
                    "reason": "not_selected",
                })
    else:
        for row in scenario_rows:
            routing_mode = row.get("routing_mode") or managers_api.ManagerRoutingMode.EXPLICIT_ONLY.value
            enabled = bool(row["enabled"])
            if not enabled and not include_disabled:
                skipped_sources.append({
                    "manager_id": row["id"],
                    "name": row["name"],
                    "routing_mode": routing_mode,
                    "enabled": enabled,
                    "reason": "disabled",
                })
            elif routing_mode == managers_api.ManagerRoutingMode.EXPLICIT_ONLY.value and not include_explicit_only:
                skipped_sources.append({
                    "manager_id": row["id"],
                    "name": row["name"],
                    "routing_mode": routing_mode,
                    "enabled": enabled,
                    "reason": "explicit_only",
                })
            else:
                selected_rows.append(row)

    selected_ids = {row["id"] for row in selected_rows}
    selected_id_list = [row["id"] for row in selected_rows]

    sources_to_consolidate = [
        {
            "manager_id": row["id"],
            "name": row["name"],
            "routing_mode": row.get("routing_mode") or managers_api.ManagerRoutingMode.EXPLICIT_ONLY.value,
            "enabled": bool(row["enabled"]),
            "already_retired": (not bool(row["enabled"]))
            and (row.get("routing_mode") == managers_api.ManagerRoutingMode.OFF.value),
        }
        for row in selected_rows
    ]

    # 1. Playbooks to compile/upsert on "manager"
    existing_playbooks = {
        pb["slug"]: pb for pb in await db_autonomy.list_playbooks(DEFAULT_MANAGER_ID, pool=reader)
    }
    all_scope_pids = [
        pid for row in selected_rows for pid in (row.get("scope_project_ids") or ()) if pid
    ]
    project_names = await _fetch_project_names(reader, all_scope_pids)

    playbooks_to_upsert: list[dict[str, Any]] = []
    for row in selected_rows:
        prompt = str(row.get("system_prompt") or "").strip()
        hint = str(row.get("routing_hint") or "").strip()
        if not prompt and not hint:
            continue
        skey = _source_key(row["id"])
        slug = _consolidated_playbook_slug(skey)
        title = str(row.get("name") or row["id"]).strip()
        derived_keywords = _derive_trigger_keywords(row)
        existing_pb = existing_playbooks.get(slug)
        if existing_pb is not None:
            # Preserve previously compiled trigger keywords (e.g. aliases moved off the retired source)
            # while appending any newly added ones, keeping repeated consolidation runs idempotent.
            keywords = list(existing_pb.get("trigger_keywords") or [])
            seen_kw = {kw.casefold() for kw in keywords}
            for kw in derived_keywords:
                if kw.casefold() not in seen_kw and len(keywords) < _MAX_TRIGGER_KEYWORDS:
                    seen_kw.add(kw.casefold())
                    keywords.append(kw)
        else:
            keywords = derived_keywords
        sop_markdown = _compile_playbook_markdown(row, project_names=project_names)
        if existing_pb is None:
            action = "create"
        elif (
            existing_pb.get("title") == title
            and list(existing_pb.get("trigger_keywords") or []) == keywords
            and str(existing_pb.get("sop_markdown") or "") == sop_markdown
            and bool(existing_pb.get("enabled", True)) is True
        ):
            action = "unchanged"
        else:
            action = "update"
        playbooks_to_upsert.append({
            "source_manager_id": row["id"],
            "slug": slug,
            "title": title,
            "trigger_keywords": keywords,
            "sop_markdown": sop_markdown,
            "action": action,
        })

    # 2. Task templates to copy onto "manager"
    existing_default_templates = {
        tpl["key"]: tpl for tpl in await db_managers.list_templates(DEFAULT_MANAGER_ID, pool=reader)
    }
    claimed_templates: dict[str, dict[str, Any]] = {
        key: _normalize_template_payload(tpl) for key, tpl in existing_default_templates.items()
    }
    templates_to_migrate: list[dict[str, Any]] = []
    template_writes: list[tuple[str, dict[str, Any]]] = []
    for row in selected_rows:
        skey = _source_key(row["id"])
        src_templates = await db_managers.list_templates(row["id"], pool=reader)
        for tpl in src_templates:
            src_key = str(tpl["key"])
            payload = _normalize_template_payload(tpl)
            if src_key not in claimed_templates:
                target_key, action = src_key, "create"
            elif _templates_equal(claimed_templates[src_key], payload):
                target_key, action = src_key, "unchanged"
            else:
                prefixed = _prefixed_template_key(skey, src_key)
                if prefixed not in claimed_templates:
                    target_key, action = prefixed, "create"
                elif _templates_equal(claimed_templates[prefixed], payload):
                    target_key, action = prefixed, "unchanged"
                else:
                    target_key, action = prefixed, "update"
            claimed_templates[target_key] = payload
            templates_to_migrate.append({
                "source_manager_id": row["id"],
                "source_key": src_key,
                "target_key": target_key,
                "name": str(tpl.get("name") or src_key),
                "action": action,
            })
            if action in ("create", "update"):
                template_writes.append((target_key, payload))

    # 3. Routing rules & chat bindings
    routing_updates: list[dict[str, Any]] = []
    rule_writes: list[tuple[str, str, list[str] | None]] = []
    affected_bindings: list[Mapping[str, Any]] = []

    if selected_ids:
        all_rules = await db_routing_rules.list_rules(pool=reader)
        for rule in all_rules:
            rule_action = rule["action"].value if hasattr(rule["action"], "value") else str(rule["action"])
            if rule_action == db_routing_rules.RoutingRuleAction.ROUTE_TO.value:
                target = rule.get("target_manager_id")
                if target in selected_ids:
                    routing_updates.append({
                        "kind": "routing_rule",
                        "ref": rule["id"],
                        "source_manager_id": target,
                        "target_manager_id": DEFAULT_MANAGER_ID,
                        "detail": f"route_to rule {rule['name']!r}",
                    })
                    rule_writes.append((rule["id"], rule_action, None))
            elif rule_action == db_routing_rules.RoutingRuleAction.NARROW_POOL.value:
                pool_ids = list(rule.get("pool_manager_ids") or ())
                matched_sources = [mid for mid in pool_ids if mid in selected_ids]
                if matched_sources:
                    new_pool: list[str] = []
                    for mid in pool_ids:
                        mapped = DEFAULT_MANAGER_ID if mid in selected_ids else mid
                        if mapped not in new_pool:
                            new_pool.append(mapped)
                    for src_mid in matched_sources:
                        routing_updates.append({
                            "kind": "routing_rule",
                            "ref": rule["id"],
                            "source_manager_id": src_mid,
                            "target_manager_id": DEFAULT_MANAGER_ID,
                            "detail": f"narrow_pool rule {rule['name']!r}",
                        })
                    rule_writes.append((rule["id"], rule_action, new_pool))

        all_bindings = await db_chat_bindings.list_bindings(pool=reader)
        for binding in all_bindings:
            ref = f"{binding['channel_id']}:{binding['chat_id']}"
            touched = False
            if binding["manager_id"] in selected_ids:
                touched = True
                routing_updates.append({
                    "kind": "chat_binding",
                    "ref": ref,
                    "source_manager_id": binding["manager_id"],
                    "target_manager_id": DEFAULT_MANAGER_ID,
                    "detail": "primary chat binding",
                })
            for pm in binding.get("pool_managers") or ():
                if pm["manager_id"] in selected_ids:
                    touched = True
                    routing_updates.append({
                        "kind": "chat_binding_pool",
                        "ref": ref,
                        "source_manager_id": pm["manager_id"],
                        "target_manager_id": DEFAULT_MANAGER_ID,
                        "detail": "secondary chat pool member",
                    })
            if touched:
                affected_bindings.append(binding)

    # 4. Owned trigger bindings (manager_owned_triggers)
    trigger_updates: list[dict[str, Any]] = []
    if selected_ids:
        all_triggers = await db_autonomy.list_owned_triggers(pool=reader)
        for trig in all_triggers:
            if trig["manager_id"] in selected_ids:
                trigger_updates.append({
                    "binding_id": trig["binding_id"],
                    "trigger_kind": trig["trigger_kind"],
                    "trigger_id": trig["trigger_id"],
                    "source_manager_id": trig["manager_id"],
                    "target_manager_id": DEFAULT_MANAGER_ID,
                })

    # 5. Active Work Ledger items (open / blocked / waiting_external)
    ledger_items_to_merge = (
        await _fetch_active_ledger_items(reader, selected_id_list) if selected_id_list else []
    )

    # 6. Merge unique routing aliases onto "manager" up to ROUTING_ALIASES_MAX without failing on overflow
    existing_default_aliases = [
        str(a).strip().lstrip("#").strip().lower()
        for a in (default_row.get("routing_aliases") or ())
        if isinstance(a, str) and str(a).strip()
    ]
    kept_other_aliases = {
        str(a).strip().lstrip("#").strip().lower()
        for row in all_managers
        if row["id"] != DEFAULT_MANAGER_ID and row["id"] not in selected_ids
        for a in (row.get("routing_aliases") or ())
        if isinstance(a, str) and str(a).strip()
    }
    seen_aliases = set(existing_default_aliases)
    aliases_to_add: list[str] = []
    aliases_overflow: list[str] = []
    for row in selected_rows:
        for raw_alias in row.get("routing_aliases") or ():
            if not isinstance(raw_alias, str):
                continue
            token = raw_alias.strip().lstrip("#").strip().lower()
            if not managers_api.ROUTING_ALIAS_PATTERN.fullmatch(token):
                continue
            if token in seen_aliases or token in kept_other_aliases:
                continue
            if len(existing_default_aliases) + len(aliases_to_add) < managers_api.ROUTING_ALIASES_MAX:
                seen_aliases.add(token)
                aliases_to_add.append(token)
            elif token not in aliases_overflow:
                aliases_overflow.append(token)
    final_default_aliases = [*existing_default_aliases, *aliases_to_add]

    # 7. Default name normalization
    current_default_name = str(default_row.get("name") or "").strip()
    rename_default: dict[str, Any] | None = None
    if (
        target_default_name is not None
        and current_default_name.casefold() in DEFAULT_LEGACY_NAMES
        and current_default_name != target_default_name
    ):
        name_collision = any(
            row["id"] != DEFAULT_MANAGER_ID
            and " ".join(str(row.get("name") or "").split()).casefold() == target_default_name.casefold()
            for row in all_managers
        )
        rename_default = {
            "from": current_default_name,
            "to": target_default_name,
            "will_rename": not name_collision,
            "skipped_reason": "name_in_use" if name_collision else None,
        }

    # 8. Sources requiring retirement (enabled=False, routing_mode="off")
    retired_manager_ids = [
        row["id"]
        for row in selected_rows
        if bool(row["enabled"]) or row.get("routing_mode") != managers_api.ManagerRoutingMode.OFF.value
    ]

    result: dict[str, Any] = {
        "dry_run": dry_run,
        "applied": not dry_run,
        "target_manager_id": DEFAULT_MANAGER_ID,
        "sources_to_consolidate": sources_to_consolidate,
        "skipped_sources": skipped_sources,
        "playbooks_to_upsert": playbooks_to_upsert,
        "templates_to_migrate": templates_to_migrate,
        "routing_updates": routing_updates,
        "trigger_updates": trigger_updates,
        "ledger_items_to_merge": ledger_items_to_merge,
        "aliases_to_add": aliases_to_add,
        "aliases_overflow": aliases_overflow,
        "rename_default": rename_default,
        "retired_manager_ids": retired_manager_ids,
    }

    if dry_run:
        return result, []

    # Execute all writes atomically on the active transaction connection.
    conn = reader
    for pb in playbooks_to_upsert:
        if pb["action"] in ("create", "update"):
            await db_autonomy.upsert_playbook(
                manager_id=DEFAULT_MANAGER_ID,
                slug=pb["slug"],
                title=pb["title"],
                trigger_keywords=pb["trigger_keywords"],
                sop_markdown=pb["sop_markdown"],
                enabled=True,
                pool=conn,
            )

    for target_key, payload in template_writes:
        await db_managers.put_template(
            DEFAULT_MANAGER_ID,
            target_key,
            payload,
            conn=conn,
            only_if_changed=True,
        )

    for rule_id, rule_action, new_pool in rule_writes:
        await _apply_routing_rule_update(conn, rule_id=rule_id, action=rule_action, new_pool=new_pool)

    if affected_bindings:
        await _apply_chat_binding_updates(conn, bindings=affected_bindings, selected_ids=selected_ids)

    if trigger_updates:
        await _apply_trigger_updates(conn, binding_ids=[t["binding_id"] for t in trigger_updates])

    if ledger_items_to_merge:
        await _apply_ledger_updates(
            conn,
            item_numbers=[item["number"] for item in ledger_items_to_merge],
            source_ids=selected_id_list,
        )

    modified_ids: list[str] = []
    retired_set = set(retired_manager_ids)
    final_alias_set = set(final_default_aliases)
    for row in selected_rows:
        src_aliases = [
            str(a).strip().lstrip("#").strip().lower()
            for a in (row.get("routing_aliases") or ())
            if isinstance(a, str) and str(a).strip()
        ]
        remaining_aliases = [a for a in src_aliases if a not in final_alias_set]
        aliases_changed = remaining_aliases != src_aliases
        if row["id"] not in retired_set and not aliases_changed:
            continue
        patch: dict[str, Any] = {
            "enabled": False,
            "routing_mode": managers_api.ManagerRoutingMode.OFF.value,
        }
        if aliases_changed:
            patch["routing_aliases"] = remaining_aliases
        updated = await db_managers.update_manager(row["id"], patch, conn=conn, only_if_changed=True)
        if updated is not None:
            modified_ids.append(row["id"])

    default_patch: dict[str, Any] = {}
    if aliases_to_add:
        default_patch["routing_aliases"] = final_default_aliases
    if rename_default and rename_default["will_rename"]:
        default_patch["name"] = rename_default["to"]
    if default_patch:
        await db_managers.update_manager(DEFAULT_MANAGER_ID, default_patch, conn=conn, only_if_changed=True)
        modified_ids.append(DEFAULT_MANAGER_ID)

    return result, modified_ids


async def consolidate_managers(
    *,
    source_manager_ids: Sequence[str] | None = None,
    include_explicit_only: bool = False,
    include_disabled: bool = True,
    rename_default_to: str | None = DEFAULT_UNIFIED_NAME,
    dry_run: bool = True,
    fleet: Any | None = None,
    pool: asyncpg.Pool | asyncpg.Connection | None = None,
) -> dict[str, Any]:
    """Preview or execute idempotent consolidation of scenario Managers into ``manager``.

    - ``dry_run=True`` performs zero database writes and returns a full typed preview.
    - ``dry_run=False`` executes all migrations atomically in a single transaction,
      retires consolidated sources non-destructively (``enabled=False, routing_mode="off"``),
      and refreshes ``fleet`` if supplied.
    """
    requested_ids = _validate_source_manager_ids(source_manager_ids)
    target_default_name = _normalize_rename_target(rename_default_to)

    db = pool or db_connection.get_pool()
    if dry_run:
        result, _ = await _build_and_optionally_apply(
            db,
            requested_ids=requested_ids,
            include_explicit_only=bool(include_explicit_only),
            include_disabled=bool(include_disabled),
            target_default_name=target_default_name,
            dry_run=True,
        )
        return result

    if hasattr(db, "acquire"):
        async with db.acquire() as conn, conn.transaction():
            result, modified_ids = await _build_and_optionally_apply(
                conn,
                requested_ids=requested_ids,
                include_explicit_only=bool(include_explicit_only),
                include_disabled=bool(include_disabled),
                target_default_name=target_default_name,
                dry_run=False,
            )
    else:
        async with db.transaction():
            result, modified_ids = await _build_and_optionally_apply(
                db,
                requested_ids=requested_ids,
                include_explicit_only=bool(include_explicit_only),
                include_disabled=bool(include_disabled),
                target_default_name=target_default_name,
                dry_run=False,
            )

    if fleet is not None:
        for mid in modified_ids:
            try:
                await fleet.apply(mid)
            except Exception:
                logger.exception("fleet.apply(%s) failed after consolidation commit", mid)

    return result


# --- Inverse operation: Split default Manager into Front-Desk Secretary + Back-Office Digital Employee ---


def _normalize_split_target_key(target_key: str) -> tuple[str, str]:
    if not isinstance(target_key, str):
        raise PublicOpError(ErrorCode.INVALID, "target_key must be a string")
    raw = target_key.strip().lower()
    if raw == DEFAULT_MANAGER_ID:
        raise PublicOpError(ErrorCode.INVALID, "target_key cannot be 'manager'")
    clean_key = raw.removeprefix("manager-") if raw.startswith("manager-") else raw
    if clean_key == DEFAULT_MANAGER_ID or not re.fullmatch(managers_api.MANAGER_KEY_PATTERN, clean_key):
        raise PublicOpError(
            ErrorCode.INVALID,
            f"target_key must be 2 to 31 lowercase letters, digits, or '-' starting with a letter "
            f"({managers_api.MANAGER_KEY_PATTERN})",
        )
    return clean_key, f"manager-{clean_key}"


def _normalize_split_name(value: str | None, *, field: str, default: str | None = None) -> str | None:
    if value is None:
        return default
    if not isinstance(value, str):
        raise PublicOpError(ErrorCode.INVALID, f"{field} must be a string")
    if "\n" in value or "\r" in value:
        raise PublicOpError(ErrorCode.INVALID, f"{field} must be a single line")
    cleaned = " ".join(value.split())
    if not cleaned:
        return default
    if len(cleaned) > managers_api.NAME_MAX:
        raise PublicOpError(ErrorCode.INVALID, f"{field} must be at most {managers_api.NAME_MAX} characters")
    return cleaned


def _normalize_keep_template_keys(keep_template_keys: Sequence[str]) -> set[str]:
    if isinstance(keep_template_keys, (str, bytes)):
        raise PublicOpError(ErrorCode.INVALID, "keep_template_keys must be a list of template keys")
    keys: set[str] = set()
    for item in keep_template_keys:
        if not isinstance(item, str):
            raise PublicOpError(ErrorCode.INVALID, "keep_template_keys entries must be strings")
        token = item.strip()
        if token:
            keys.add(token)
    return keys


async def _reactivate_deleted_manager(
    conn: asyncpg.Connection,
    manager_id: str,
    values: Mapping[str, Any],
) -> None:
    prepared = db_managers._scope_values(values)
    names = [name for name in db_managers._FIELDS if name in prepared]
    sets = ["deleted_at = NULL"] + [f"{name} = ${i}" for i, name in enumerate(names, 2)]
    sets += ["updated_at = now()", "revision = revision + 1"]
    await conn.execute(
        f"UPDATE managers SET {', '.join(sets)} WHERE id = $1",
        manager_id,
        *(prepared[name] for name in names),
    )


async def _apply_split_chat_binding_updates(
    conn: asyncpg.Connection,
    *,
    bindings: Sequence[Mapping[str, Any]],
    target_manager_id: str,
) -> None:
    for binding in bindings:
        channel_id = binding["channel_id"]
        chat_id = binding["chat_id"]
        pool_rows = list(binding.get("pool_managers") or ())
        if binding["manager_id"] == DEFAULT_MANAGER_ID:
            await conn.execute(
                "UPDATE manager_chat_bindings SET manager_id = $3 WHERE channel_id = $1 AND chat_id = $2",
                channel_id,
                chat_id,
                target_manager_id,
            )
            if any(pm["manager_id"] == target_manager_id for pm in pool_rows):
                await conn.execute(
                    "DELETE FROM chat_binding_managers "
                    "WHERE channel_id = $1 AND chat_id = $2 AND manager_id = $3",
                    channel_id,
                    chat_id,
                    target_manager_id,
                )
        elif any(pm["manager_id"] == DEFAULT_MANAGER_ID for pm in pool_rows):
            if binding["manager_id"] == target_manager_id or any(
                pm["manager_id"] == target_manager_id for pm in pool_rows
            ):
                await conn.execute(
                    "DELETE FROM chat_binding_managers "
                    "WHERE channel_id = $1 AND chat_id = $2 AND manager_id = $3",
                    channel_id,
                    chat_id,
                    DEFAULT_MANAGER_ID,
                )
            else:
                await conn.execute(
                    "UPDATE chat_binding_managers SET manager_id = $4 "
                    "WHERE channel_id = $1 AND chat_id = $2 AND manager_id = $3",
                    channel_id,
                    chat_id,
                    DEFAULT_MANAGER_ID,
                    target_manager_id,
                )


async def _apply_split_ledger_updates(
    conn: asyncpg.Connection,
    *,
    item_numbers: Sequence[int],
    target_manager_id: str,
) -> None:
    if not item_numbers:
        return
    numbers = list(item_numbers)
    await conn.execute(
        "UPDATE ledger_items SET owner_ref = $2, updated_at = now() "
        "WHERE id = ANY($1::bigint[]) AND owner_kind = 'manager' "
        "AND owner_ref = ANY($3::text[])",
        numbers,
        target_manager_id,
        [db_ledger.DEFAULT_MANAGER_SCOPE, DEFAULT_MANAGER_ID],
    )
    await conn.execute(
        "UPDATE ledger_events SET manager_id = $2 "
        "WHERE item_id = ANY($1::bigint[]) AND action = 'add' "
        "AND (manager_id IS NULL OR manager_id = $3)",
        numbers,
        target_manager_id,
        DEFAULT_MANAGER_ID,
    )


async def _split_and_optionally_apply(
    reader: asyncpg.Pool | asyncpg.Connection,
    *,
    clean_key: str,
    target_manager_id: str,
    explicit_target_name: str | None,
    resolved_secretary_name: str,
    keep_keys: set[str],
    move_templates: bool,
    move_playbooks: bool,
    move_bindings_and_rules: bool,
    enable_delegation: bool,
    dry_run: bool,
) -> dict[str, Any]:
    if not dry_run:
        await db_managers.lock_managers(reader)

    all_managers_incl_deleted = await db_managers.list_managers(include_deleted=True, pool=reader)
    all_by_id = {row["id"]: row for row in all_managers_incl_deleted}
    active_managers = [row for row in all_managers_incl_deleted if row.get("deleted_at") is None]

    default_row = all_by_id.get(DEFAULT_MANAGER_ID)
    if default_row is None or default_row.get("deleted_at") is not None:
        raise LookupError("default Manager 'manager' not found")

    existing_target = all_by_id.get(target_manager_id)
    if existing_target is not None and existing_target.get("deleted_at") is None:
        raise PublicOpError(
            ErrorCode.CONFLICT,
            f"back-office Digital Employee {target_manager_id!r} already exists",
        )
    reactivated_deleted = existing_target is not None and existing_target.get("deleted_at") is not None

    enabled_count = sum(1 for row in active_managers if row.get("enabled"))
    if enabled_count >= managers_api.MAX_ENABLED_MANAGERS:
        raise PublicOpError(
            ErrorCode.CONFLICT,
            f"at most {managers_api.MAX_ENABLED_MANAGERS} Managers can be enabled at once: disable one first",
        )

    current_name = " ".join(str(default_row.get("name") or "").split())
    if explicit_target_name:
        resolved_target_name = explicit_target_name
    elif current_name and current_name.casefold() not in _GENERIC_SECRETARY_NAMES:
        resolved_target_name = current_name
    else:
        resolved_target_name = clean_key

    if resolved_target_name.casefold() == resolved_secretary_name.casefold():
        raise PublicOpError(
            ErrorCode.CONFLICT,
            f"target_name {resolved_target_name!r} cannot match secretary_name {resolved_secretary_name!r}",
        )

    for row in active_managers:
        if row["id"] == DEFAULT_MANAGER_ID:
            continue
        other_name = " ".join(str(row.get("name") or "").split()).casefold()
        if other_name == resolved_target_name.casefold():
            raise PublicOpError(
                ErrorCode.CONFLICT,
                f"name {resolved_target_name!r} is already used by Digital Employee {row['id']!r}",
            )
        if other_name == resolved_secretary_name.casefold():
            raise PublicOpError(
                ErrorCode.CONFLICT,
                f"secretary_name {resolved_secretary_name!r} is already used by Digital Employee {row['id']!r}",
            )

    other_active_aliases = {
        str(a).strip().lstrip("#").strip().lower()
        for row in active_managers
        if row["id"] != DEFAULT_MANAGER_ID
        for a in (row.get("routing_aliases") or ())
        if isinstance(a, str) and str(a).strip()
    }
    moved_aliases: list[str] = []
    seen_moved_aliases: set[str] = set()
    for raw_alias in default_row.get("routing_aliases") or ():
        if not isinstance(raw_alias, str):
            continue
        token = raw_alias.strip().lstrip("#").strip().lower()
        if not token or token in _GENERIC_FRONTDESK_ALIASES:
            continue
        if not managers_api.ROUTING_ALIAS_PATTERN.fullmatch(token):
            continue
        if token in other_active_aliases or token in seen_moved_aliases:
            continue
        if len(moved_aliases) < managers_api.ROUTING_ALIASES_MAX:
            seen_moved_aliases.add(token)
            moved_aliases.append(token)

    secretary_aliases = [
        token
        for token in _DEFAULT_SECRETARY_ALIASES
        if token not in other_active_aliases and token not in seen_moved_aliases
    ]

    # 1. Templates to move off "manager" (excluding keep_keys)
    templates_to_move: list[dict[str, Any]] = []
    if move_templates:
        default_templates = await db_managers.list_templates(DEFAULT_MANAGER_ID, pool=reader)
        templates_to_move = [t for t in default_templates if str(t["key"]) not in keep_keys]
    moved_templates = sorted(str(t["key"]) for t in templates_to_move)

    # 2. Playbooks to move off "manager"
    playbooks_to_move: list[dict[str, Any]] = []
    if move_playbooks:
        playbooks_to_move = await db_autonomy.list_playbooks(DEFAULT_MANAGER_ID, pool=reader)
    moved_playbooks = sorted(str(pb["slug"]) for pb in playbooks_to_move)

    # 3. Chat bindings, routing rules, triggers, watches, and active Work Ledger items
    affected_bindings: list[Mapping[str, Any]] = []
    moved_chat_bindings = 0
    rule_writes: list[tuple[str, str, list[str] | None]] = []
    triggers_to_move: list[dict[str, Any]] = []
    watches_to_move: list[dict[str, Any]] = []
    ledger_items_to_move: list[dict[str, Any]] = []

    if move_bindings_and_rules:
        all_bindings = await db_chat_bindings.list_bindings(pool=reader)
        for binding in all_bindings:
            pool_rows = list(binding.get("pool_managers") or ())
            if binding["manager_id"] == DEFAULT_MANAGER_ID or any(
                pm["manager_id"] == DEFAULT_MANAGER_ID for pm in pool_rows
            ):
                affected_bindings.append(binding)
                moved_chat_bindings += 1

        all_rules = await db_routing_rules.list_rules(pool=reader)
        for rule in all_rules:
            rule_action = rule["action"].value if hasattr(rule["action"], "value") else str(rule["action"])
            if rule_action == db_routing_rules.RoutingRuleAction.ROUTE_TO.value:
                if rule.get("target_manager_id") == DEFAULT_MANAGER_ID:
                    rule_writes.append((rule["id"], rule_action, None))
            elif rule_action == db_routing_rules.RoutingRuleAction.NARROW_POOL.value:
                pool_ids = list(rule.get("pool_manager_ids") or ())
                if DEFAULT_MANAGER_ID in pool_ids:
                    new_pool: list[str] = []
                    for mid in pool_ids:
                        mapped = target_manager_id if mid == DEFAULT_MANAGER_ID else mid
                        if mapped not in new_pool:
                            new_pool.append(mapped)
                    rule_writes.append((rule["id"], rule_action, new_pool))

        triggers_to_move = await db_autonomy.list_owned_triggers(DEFAULT_MANAGER_ID, pool=reader)
        watches_to_move = await db_autonomy.list_watches(DEFAULT_MANAGER_ID, pool=reader)
        ledger_items_to_move = await _fetch_active_ledger_items(reader, [DEFAULT_MANAGER_ID])

    result: dict[str, Any] = {
        "dry_run": bool(dry_run),
        "secretary_id": DEFAULT_MANAGER_ID,
        "secretary_name": resolved_secretary_name,
        "target_manager_id": target_manager_id,
        "target_name": resolved_target_name,
        "reactivated_deleted": reactivated_deleted,
        "moved_templates": moved_templates,
        "moved_playbooks": moved_playbooks,
        "moved_chat_bindings": moved_chat_bindings,
        "moved_routing_rules": len(rule_writes),
        "moved_triggers": len(triggers_to_move),
        "moved_watches": len(watches_to_move),
        "moved_ledger_items": len(ledger_items_to_move),
        "delegation_enabled": bool(enable_delegation),
    }

    if dry_run:
        return result

    conn = reader
    current_desc = str(default_row.get("description") or "").strip()[: managers_api.DESCRIPTION_MAX]
    current_prompt = str(default_row.get("system_prompt") or "").strip()
    target_system_prompt = (
        current_prompt
        or f"你是「{resolved_target_name}」，专注于本领域任务规划、执行与跟进的后台数字员工。"
    )
    current_routing_hint = str(default_row.get("routing_hint") or "").strip()
    target_routing_hint = (current_routing_hint or current_desc)[: managers_api.ROUTING_HINT_MAX]
    raw_policy = default_row.get("task_policy")
    valid_policies = {p.value for p in managers_api.TaskPolicy}
    current_task_policy = (
        str(raw_policy) if raw_policy in valid_policies else managers_api.TaskPolicy.FREE.value
    )

    # Step 1: Reset "manager" into a clean Built-in Front-Desk Secretary FIRST so any domain
    # name currently held on "manager" is freed before inserting/reactivating target_manager_id.
    secretary_patch: dict[str, Any] = {
        "name": resolved_secretary_name,
        "description": DEFAULT_SECRETARY_DESCRIPTION,
        "system_prompt": None,
        "routing_mode": managers_api.ManagerRoutingMode.GLOBAL.value,
        "routing_aliases": secretary_aliases,
        "routing_hint": DEFAULT_SECRETARY_ROUTING_HINT,
        "enabled": True,
    }
    await db_managers.update_manager(DEFAULT_MANAGER_ID, secretary_patch, conn=conn)

    # Step 2: Insert or reactivate the dedicated back-office Digital Employee.
    target_values: dict[str, Any] = {
        "name": resolved_target_name,
        "description": current_desc,
        "system_prompt": target_system_prompt,
        "profile_id": default_row.get("profile_id"),
        "tools": managers_api.ManagerTools.ALL.value,
        "task_scope": managers_api.TaskScope.ALL.value,
        "scope_project_ids": [],
        "task_policy": current_task_policy,
        "enabled": True,
        "idle_timeout_seconds": 1800,
        "routing_mode": managers_api.ManagerRoutingMode.EXPLICIT_ONLY.value,
        "routing_aliases": moved_aliases,
        "routing_hint": target_routing_hint,
    }
    if reactivated_deleted:
        await _reactivate_deleted_manager(conn, target_manager_id, target_values)
    else:
        await db_managers.insert_manager({"id": target_manager_id, **target_values}, conn=conn)

    await managers_api._set_manager_archived(target_manager_id, False, conn=conn)

    # Step 3: Migrate templates (upsert onto target, re-point any schedules using those keys, delete from secretary).
    if templates_to_move:
        for tpl in templates_to_move:
            await db_managers.put_template(
                target_manager_id,
                str(tpl["key"]),
                _normalize_template_payload(tpl),
                conn=conn,
            )
        await conn.execute(
            "UPDATE schedules SET manager_id = $2, updated_at = now() "
            "WHERE manager_id = $1 AND template_key = ANY($3::text[])",
            DEFAULT_MANAGER_ID,
            target_manager_id,
            moved_templates,
        )
        await conn.execute(
            "DELETE FROM manager_task_templates WHERE manager_id = $1 AND key = ANY($2::text[])",
            DEFAULT_MANAGER_ID,
            moved_templates,
        )

    # Step 4: Migrate playbooks (clear any stale slug collisions on a reactivated target first).
    if playbooks_to_move:
        if reactivated_deleted:
            await conn.execute(
                "DELETE FROM manager_playbooks WHERE manager_id = $1 AND slug = ANY($2::text[])",
                target_manager_id,
                moved_playbooks,
            )
        await conn.execute(
            "UPDATE manager_playbooks SET manager_id = $2, updated_at = now() WHERE manager_id = $1",
            DEFAULT_MANAGER_ID,
            target_manager_id,
        )

    # Step 5: Migrate chat bindings, routing rules, owned triggers, entity watches, and active Work Ledger items.
    if affected_bindings:
        await _apply_split_chat_binding_updates(
            conn,
            bindings=affected_bindings,
            target_manager_id=target_manager_id,
        )

    for rule_id, rule_action, new_pool in rule_writes:
        if rule_action == db_routing_rules.RoutingRuleAction.ROUTE_TO.value:
            await conn.execute(
                "UPDATE routing_rules SET target_manager_id = $2, updated_at = now() WHERE id = $1",
                rule_id,
                target_manager_id,
            )
        elif rule_action == db_routing_rules.RoutingRuleAction.NARROW_POOL.value and new_pool is not None:
            await conn.execute(
                "UPDATE routing_rules SET pool_manager_ids = $2::text[], updated_at = now() WHERE id = $1",
                rule_id,
                new_pool,
            )

    if triggers_to_move:
        await conn.execute(
            "UPDATE manager_owned_triggers SET manager_id = $2 WHERE binding_id = ANY($1::text[])",
            [t["binding_id"] for t in triggers_to_move],
            target_manager_id,
        )

    if watches_to_move:
        if reactivated_deleted:
            existing_target_watches = await db_autonomy.list_watches(target_manager_id, pool=conn)
            moving_keys = {(w["entity_kind"], w["entity_ref"]) for w in watches_to_move}
            conflicting_watch_ids = [
                w["watch_id"]
                for w in existing_target_watches
                if (w["entity_kind"], w["entity_ref"]) in moving_keys
            ]
            if conflicting_watch_ids:
                await conn.execute(
                    "DELETE FROM entity_watches WHERE watch_id = ANY($1::text[])",
                    conflicting_watch_ids,
                )
        await conn.execute(
            "UPDATE entity_watches SET manager_id = $2, updated_at = now() WHERE watch_id = ANY($1::text[])",
            [w["watch_id"] for w in watches_to_move],
            target_manager_id,
        )

    if ledger_items_to_move:
        await _apply_split_ledger_updates(
            conn,
            item_numbers=[item["number"] for item in ledger_items_to_move],
            target_manager_id=target_manager_id,
        )

    # Step 6: Enable front-desk delegation setting if requested.
    if enable_delegation:
        await conn.execute(
            "INSERT INTO system_settings (key, value) VALUES ($1, $2) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
            _DELEGATION_SETTING_KEY,
            "true",
        )

    return result


async def split_to_backoffice(
    *,
    target_key: str,
    target_name: str | None = None,
    secretary_name: str = DEFAULT_SECRETARY_NAME,
    keep_template_keys: Sequence[str] = ("bugfix",),
    move_templates: bool = True,
    move_playbooks: bool = True,
    move_bindings_and_rules: bool = True,
    enable_delegation: bool = True,
    dry_run: bool = False,
    fleet: Any = None,
    pool: Any = None,
) -> dict[str, Any]:
    """Extract domain workload from ``manager`` into a back-office Digital Employee.

    Resets ``id = "manager"`` into a clean Built-in Front-Desk Secretary
    (``routing_mode = "global"``) while creating (or reactivating a soft-deleted)
    back-office Digital Employee (``id = "manager-<target_key>"``,
    ``routing_mode = "explicit_only"``) holding the migrated templates, playbooks,
    chat bindings, routing rules, owned triggers, entity watches, and active Work
    Ledger items.

    - ``dry_run=True`` performs zero database writes and returns exact planned counts.
    - ``dry_run=False`` executes all changes atomically in a single transaction and
      refreshes ``fleet`` if supplied.
    """
    clean_key, target_manager_id = _normalize_split_target_key(target_key)
    explicit_target_name = _normalize_split_name(target_name, field="target_name", default=None)
    resolved_secretary_name = (
        _normalize_split_name(secretary_name, field="secretary_name", default=DEFAULT_SECRETARY_NAME)
        or DEFAULT_SECRETARY_NAME
    )
    keep_keys = _normalize_keep_template_keys(keep_template_keys)

    db = pool or db_connection.get_pool()
    if dry_run:
        return await _split_and_optionally_apply(
            db,
            clean_key=clean_key,
            target_manager_id=target_manager_id,
            explicit_target_name=explicit_target_name,
            resolved_secretary_name=resolved_secretary_name,
            keep_keys=keep_keys,
            move_templates=bool(move_templates),
            move_playbooks=bool(move_playbooks),
            move_bindings_and_rules=bool(move_bindings_and_rules),
            enable_delegation=bool(enable_delegation),
            dry_run=True,
        )

    try:
        if hasattr(db, "acquire"):
            async with db.acquire() as conn, conn.transaction():
                result = await _split_and_optionally_apply(
                    conn,
                    clean_key=clean_key,
                    target_manager_id=target_manager_id,
                    explicit_target_name=explicit_target_name,
                    resolved_secretary_name=resolved_secretary_name,
                    keep_keys=keep_keys,
                    move_templates=bool(move_templates),
                    move_playbooks=bool(move_playbooks),
                    move_bindings_and_rules=bool(move_bindings_and_rules),
                    enable_delegation=bool(enable_delegation),
                    dry_run=False,
                )
        else:
            async with db.transaction():
                result = await _split_and_optionally_apply(
                    db,
                    clean_key=clean_key,
                    target_manager_id=target_manager_id,
                    explicit_target_name=explicit_target_name,
                    resolved_secretary_name=resolved_secretary_name,
                    keep_keys=keep_keys,
                    move_templates=bool(move_templates),
                    move_playbooks=bool(move_playbooks),
                    move_bindings_and_rules=bool(move_bindings_and_rules),
                    enable_delegation=bool(enable_delegation),
                    dry_run=False,
                )
    except asyncpg.UniqueViolationError:
        raise PublicOpError(
            ErrorCode.CONFLICT,
            f"back-office Digital Employee {target_manager_id!r} or name already exists",
        ) from None

    if fleet is not None:
        for mid in (DEFAULT_MANAGER_ID, target_manager_id):
            try:
                await fleet.apply(mid)
            except Exception:
                logger.exception("fleet.apply(%s) failed after split_to_backoffice commit", mid)

    return result
