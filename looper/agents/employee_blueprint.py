"""Portable Digital Employee Blueprint (``looper-employee-blueprint/v1``).

Exports and imports a Digital Employee's portable definition (SOUL/role,
Playbooks, Trust Graduation policies, Watch templates, portable schedule
templates, and routing hints) as ``.looper-employee.json`` with:
- strict redaction of secrets, tokens, API keys, local absolute paths,
  personal emails, and private/internal URLs;
- canonical SHA-256 integrity digest verification;
- safe ``dry_run=True`` default field-by-field diff preview;
- pre-import rollback snapshot persisted in ``system_settings`` (bounded FIFO)
  plus deterministic rollback support.

Zero model or provider identifiers appear here (RFC 0001).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from ..db import (
    connection as db_connection,
    digital_employee_autonomy as db_autonomy,
    managers as db_managers,
    schedules as db_schedules,
    system_settings as db_system_settings,
)
from . import playbooks as playbook_mod, trust_graduation
from .log_redaction import redact_diagnostic

SCHEMA_VERSION = "looper-employee-blueprint/v1"
ROLLBACK_SETTINGS_KEY = "digital_employees.blueprint_rollback_snapshots"
MAX_ROLLBACK_SNAPSHOTS = 20

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SLUG_SANITIZE_RE = re.compile(r"[^a-z0-9_-]+")

# Extra secret patterns beyond log_redaction.redact_diagnostic.
_PRIVATE_KEY_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.MULTILINE,
)
_EXTRA_TOKEN_RE = re.compile(
    r"\b(?:whsec|lpc|looper_dev|glpat|npm|pypi|hf|xai|AIza)[_-][A-Za-z0-9_\-]{6,}\b",
    re.ASCII,
)
_URL_CREDS_RE = re.compile(r"(https?://)([^/\s:@]+):([^/\s@]+)@", re.IGNORECASE | re.ASCII)

# Absolute local filesystem paths (macOS / Linux / Windows).
_UNIX_USER_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:/Users/|/home/|/root/|/private/(?:var|tmp)/)[^\s\"'`<>|),;]+",
    re.ASCII,
)
_WIN_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:\\(?:[^\s\"'`<>|),;]+)", re.ASCII)

# Personal emails & private/internal URLs.
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b", re.ASCII)
_PRIVATE_URL_RE = re.compile(
    r"https?://(?:[^\s\"'`<>|/@]+@)?(?:"
    r"localhost|127\.\d+\.\d+\.\d+|0\.0\.0\.0|"
    r"10\.\d+\.\d+\.\d+|192\.168\.\d+\.\d+|172\.(?:1[6-9]|2\d|3[01])\.\d+\.\d+|"
    r"[A-Za-z0-9.-]+\.(?:internal|local|corp|lan|intranet|home\.arpa)"
    r")(?::\d+)?(?:/[^\s\"'`<>|),;]*)?",
    re.IGNORECASE | re.ASCII,
)
_SECRET_KEY_NAME_RE = re.compile(
    r"(?:secret|token|api[_-]?key|password|passwd|private[_-]?key|credential|authorization|cookie|access[_-]?key)",
    re.IGNORECASE | re.ASCII,
)

_REDACT_SECRET = "[redacted]"
_REDACT_PATH = "[local-path]"
_REDACT_EMAIL = "[redacted-email]"
_REDACT_URL = "[redacted-url]"


class BlueprintError(ValueError):
    """Base error for invalid Digital Employee blueprints."""


class BlueprintIntegrityError(BlueprintError):
    """Raised when schema version or SHA-256 digest verification fails."""


class BlueprintHygieneError(BlueprintError):
    """Raised when an imported blueprint contains unredacted secrets/credentials."""


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    return now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)


def compute_payload_sha256(payload: Mapping[str, Any]) -> str:
    """Deterministic SHA-256 hex digest over canonical JSON encoding of ``payload``."""
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _redact_string(text: str, tracker: dict[str, int]) -> str:
    if not text:
        return text
    out = text

    def _apply(pattern: re.Pattern[str], replacement: str, category: str) -> None:
        nonlocal out
        new_out, count = pattern.subn(replacement, out)
        if count:
            tracker[category] = tracker.get(category, 0) + count
            out = new_out

    _apply(_PRIVATE_KEY_BLOCK_RE, _REDACT_SECRET, "secret")
    _apply(_URL_CREDS_RE, r"\1[redacted]@", "secret")
    _apply(_EXTRA_TOKEN_RE, _REDACT_SECRET, "secret")

    diag_redacted = redact_diagnostic(out)
    if diag_redacted != out:
        tracker["secret"] = tracker.get("secret", 0) + 1
        out = diag_redacted

    _apply(_UNIX_USER_PATH_RE, _REDACT_PATH, "local_path")
    _apply(_WIN_PATH_RE, _REDACT_PATH, "local_path")
    _apply(_EMAIL_RE, _REDACT_EMAIL, "email")
    _apply(_PRIVATE_URL_RE, _REDACT_URL, "private_url")
    return out


def sanitize_value(value: Any, *, _tracker: dict[str, int] | None = None) -> tuple[Any, dict[str, int]]:
    """Recursively redact secrets, local paths, personal emails, and private URLs."""
    tracker = _tracker if _tracker is not None else {}
    if isinstance(value, str):
        return _redact_string(value, tracker), tracker
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if _SECRET_KEY_NAME_RE.search(key_str):
                tracker["secret_key"] = tracker.get("secret_key", 0) + 1
                cleaned[key_str] = _REDACT_SECRET
            else:
                cleaned_val, _ = sanitize_value(v, _tracker=tracker)
                cleaned[key_str] = cleaned_val
        return cleaned, tracker
    if isinstance(value, (list, tuple)):
        return [sanitize_value(item, _tracker=tracker)[0] for item in value], tracker
    return value, tracker


def inspect_hygiene(payload: Mapping[str, Any]) -> dict[str, list[str]]:
    """Scan ``payload`` for unredacted secrets vs. local-path/PII hygiene warnings."""
    secret_hits: list[str] = []
    warnings: list[str] = []

    def _walk(node: Any, path: str) -> None:
        if isinstance(node, Mapping):
            for k, v in node.items():
                key_str = str(k)
                child_path = f"{path}.{key_str}" if path else key_str
                if _SECRET_KEY_NAME_RE.search(key_str) and v not in ("", None, _REDACT_SECRET):
                    secret_hits.append(f"secret-bearing key '{child_path}' is not redacted")
                else:
                    _walk(v, child_path)
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                _walk(item, f"{path}[{idx}]")
        elif isinstance(node, str) and node:
            if (
                _PRIVATE_KEY_BLOCK_RE.search(node)
                or _URL_CREDS_RE.search(node)
                or _EXTRA_TOKEN_RE.search(node)
                or redact_diagnostic(node) != node
            ):
                secret_hits.append(f"unredacted credential/token detected at '{path}'")
            if _UNIX_USER_PATH_RE.search(node) or _WIN_PATH_RE.search(node):
                warnings.append(f"absolute local path detected at '{path}' (will be redacted)")
            if _EMAIL_RE.search(node):
                warnings.append(f"personal email detected at '{path}' (will be redacted)")
            if _PRIVATE_URL_RE.search(node):
                warnings.append(f"private/internal URL detected at '{path}' (will be redacted)")

    _walk(payload, "payload")
    return {"secrets": secret_hits, "warnings": warnings}


def _safe_filename_slug(raw: str) -> str:
    cleaned = _SLUG_SANITIZE_RE.sub("-", (raw or "").strip().lower()).strip("-_")
    return cleaned or "digital-employee"


async def _update_manager_fields(manager_id: str, fields: Mapping[str, Any]) -> dict[str, Any] | None:
    if not fields:
        return await db_managers.get_manager(manager_id)
    pool = db_connection.get_pool()
    async with pool.acquire() as conn, conn.transaction():
        return await db_managers.update_manager(manager_id, fields, conn=conn, only_if_changed=True)


async def _list_manager_schedules(employee_id: str, owned_schedule_ids: set[str]) -> list[dict[str, Any]]:
    try:
        all_schedules = await db_schedules.list_schedules()
    except Exception:
        return []
    matched: list[dict[str, Any]] = []
    for sched in all_schedules:
        if sched.get("manager_id") == employee_id or sched.get("id") in owned_schedule_ids:
            matched.append({
                "name": str(sched.get("name") or ""),
                "cron": str(sched.get("cron") or ""),
                "timezone": str(sched.get("timezone") or "UTC"),
                "kind": str(sched.get("kind") or "agent"),
                "requirement": str(sched.get("requirement") or ""),
                "enabled": bool(sched.get("enabled", True)),
            })
    matched.sort(key=lambda s: (s["name"].lower(), s["cron"]))
    return matched


async def blueprint_export(
    *,
    employee_id: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Export a sanitized, SHA-256-signed ``looper-employee-blueprint/v1`` bundle."""
    emp_id = (employee_id or "").strip()
    if not emp_id:
        raise ValueError("employee_id must not be empty")

    manager = await db_managers.get_manager(emp_id)
    if manager is None:
        raise LookupError(f"digital employee {emp_id!r} not found")

    playbooks_rows = await db_autonomy.list_playbooks(emp_id)
    trust_rows = await db_autonomy.list_trust_policies(emp_id)
    watch_rows = await db_autonomy.list_watches(emp_id)
    trigger_rows = await db_autonomy.list_owned_triggers(emp_id)

    owned_schedule_ids = {
        str(t.get("trigger_id") or "")
        for t in trigger_rows
        if t.get("trigger_kind") == "schedule" and t.get("trigger_id")
    }
    portable_schedules = await _list_manager_schedules(emp_id, owned_schedule_ids)

    raw_payload: dict[str, Any] = {
        "employee": {
            "source_id": emp_id,
            "name": str(manager.get("name") or emp_id),
            "description": str(manager.get("description") or ""),
            "soul_markdown": str(manager.get("system_prompt") or ""),
            "tools": [str(t) for t in (manager.get("tools") or [])],
            "task_scope": str(manager.get("task_scope") or ""),
            "task_policy": str(manager.get("task_policy") or ""),
        },
        "playbooks": [
            {
                "slug": str(pb.get("slug") or ""),
                "title": str(pb.get("title") or ""),
                "trigger_keywords": [str(k) for k in (pb.get("trigger_keywords") or [])],
                "sop_markdown": str(pb.get("sop_markdown") or ""),
                "required_tools": [str(t) for t in (pb.get("required_tools") or [])],
                "stakes_level": str(pb.get("stakes_level") or "medium"),
                "enabled": bool(pb.get("enabled", True)),
            }
            for pb in sorted(playbooks_rows, key=lambda r: str(r.get("slug") or ""))
        ],
        "trust_policies": [
            {
                "action_class": str(tp.get("action_class") or ""),
                "stakes_level": str(tp.get("stakes_level") or "medium"),
                "autonomy_level": str(tp.get("autonomy_level") or "L1_confirm"),
                "auto_demote_threshold": int(tp.get("auto_demote_threshold") or 2),
            }
            for tp in sorted(trust_rows, key=lambda r: str(r.get("action_class") or ""))
        ],
        "watch_templates": [
            {
                "entity_kind": str(w.get("entity_kind") or ""),
                "entity_ref_pattern": str(w.get("entity_ref") or ""),
                "max_attempts": int(w.get("max_attempts") or 3),
                "bot_allowlist": [str(b) for b in (w.get("bot_allowlist") or [])],
            }
            for w in sorted(
                watch_rows,
                key=lambda r: (str(r.get("entity_kind") or ""), str(r.get("entity_ref") or "")),
            )
        ],
        "schedules": portable_schedules,
        "routing_hints": {
            "routing_mode": str(manager.get("routing_mode") or ""),
            "routing_aliases": [str(a) for a in (manager.get("routing_aliases") or [])],
            "routing_hint": str(manager.get("routing_hint") or ""),
            "routing_priority": int(manager.get("routing_priority") or 0),
        },
    }

    sanitized_payload, tracker = sanitize_value(raw_payload)
    digest = compute_payload_sha256(sanitized_payload)
    ts_now = _utc_now(now)
    redaction_summary = {
        "redacted_count": sum(tracker.values()),
        "categories": sorted(tracker.keys()),
    }

    blueprint = {
        "schema_version": SCHEMA_VERSION,
        "exported_at": ts_now.isoformat(),
        "sha256": digest,
        "redaction_summary": redaction_summary,
        "payload": sanitized_payload,
    }
    filename = f"{_safe_filename_slug(emp_id)}.looper-employee.json"
    return {
        "blueprint": blueprint,
        "filename": filename,
        "sha256": digest,
        "redaction_summary": redaction_summary,
    }


def _parse_and_verify_blueprint(blueprint_json: str | Mapping[str, Any]) -> tuple[dict[str, Any], str]:
    if isinstance(blueprint_json, str):
        text = blueprint_json.strip()
        if not text:
            raise BlueprintIntegrityError("blueprint_json must not be empty")
        try:
            doc = json.loads(text)
        except ValueError as exc:
            raise BlueprintIntegrityError(f"invalid blueprint JSON: {exc}") from None
    elif isinstance(blueprint_json, Mapping):
        doc = dict(blueprint_json)
    else:
        raise BlueprintIntegrityError("blueprint_json must be a JSON string or object")

    if not isinstance(doc, dict):
        raise BlueprintIntegrityError("blueprint root must be a JSON object")

    schema = doc.get("schema_version")
    if schema != SCHEMA_VERSION:
        raise BlueprintIntegrityError(
            f"unsupported schema_version: expected {SCHEMA_VERSION!r}, got {schema!r}"
        )

    payload = doc.get("payload")
    if not isinstance(payload, dict):
        raise BlueprintIntegrityError("blueprint payload must be a JSON object")

    declared_sha = str(doc.get("sha256") or "").strip().lower()
    if not _SHA256_RE.fullmatch(declared_sha):
        raise BlueprintIntegrityError("blueprint sha256 must be a 64-character lowercase hex digest")

    computed_sha = compute_payload_sha256(payload)
    if not hmac.compare_digest(declared_sha, computed_sha):
        raise BlueprintIntegrityError(
            f"blueprint sha256 digest mismatch (declared={declared_sha[:12]}…, computed={computed_sha[:12]}…)"
        )

    return doc, computed_sha


def _validate_normalized_payload(payload: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    hygiene = inspect_hygiene(payload)
    if hygiene["secrets"]:
        raise BlueprintHygieneError(
            "blueprint failed secret hygiene check: " + "; ".join(hygiene["secrets"][:5])
        )
    warnings = list(hygiene["warnings"])
    sanitized, _ = sanitize_value(payload)

    employee = sanitized.get("employee") if isinstance(sanitized.get("employee"), Mapping) else {}
    routing_hints = (
        sanitized.get("routing_hints") if isinstance(sanitized.get("routing_hints"), Mapping) else {}
    )
    playbooks_in = sanitized.get("playbooks")
    if playbooks_in is None:
        playbooks_in = []
    if not isinstance(playbooks_in, list):
        raise BlueprintError("payload.playbooks must be an array")

    normalized_playbooks: list[dict[str, Any]] = []
    seen_slugs: set[str] = set()
    for pb in playbooks_in:
        if not isinstance(pb, Mapping):
            raise BlueprintError("each playbook entry must be an object")
        slug = playbook_mod.normalize_slug(str(pb.get("slug") or ""))
        if slug in seen_slugs:
            raise BlueprintError(f"duplicate playbook slug in blueprint: {slug!r}")
        seen_slugs.add(slug)
        title = str(pb.get("title") or "").strip()
        if not title:
            raise BlueprintError(f"playbook {slug!r} must have a non-empty title")
        stakes = str(pb.get("stakes_level") or "medium").strip().lower()
        if stakes not in db_autonomy.VALID_STAKES_LEVELS:
            raise BlueprintError(f"playbook {slug!r} has unsupported stakes_level: {stakes!r}")
        normalized_playbooks.append({
            "slug": slug,
            "title": title,
            "trigger_keywords": [str(k).strip() for k in (pb.get("trigger_keywords") or []) if str(k).strip()],
            "sop_markdown": str(pb.get("sop_markdown") or ""),
            "required_tools": [str(t).strip() for t in (pb.get("required_tools") or []) if str(t).strip()],
            "stakes_level": stakes,
            "enabled": bool(pb.get("enabled", True)),
        })

    trust_in = sanitized.get("trust_policies")
    if trust_in is None:
        trust_in = []
    if not isinstance(trust_in, list):
        raise BlueprintError("payload.trust_policies must be an array")

    normalized_trust: list[dict[str, Any]] = []
    seen_classes: set[str] = set()
    for tp in trust_in:
        if not isinstance(tp, Mapping):
            raise BlueprintError("each trust_policy entry must be an object")
        action_class = str(tp.get("action_class") or "").strip()
        if not action_class:
            raise BlueprintError("trust_policy action_class must not be empty")
        if action_class in seen_classes:
            raise BlueprintError(f"duplicate trust_policy action_class in blueprint: {action_class!r}")
        seen_classes.add(action_class)
        stakes = str(tp.get("stakes_level") or "medium").strip().lower()
        autonomy = str(tp.get("autonomy_level") or "L1_confirm").strip()
        threshold = int(tp.get("auto_demote_threshold") or 2)
        if stakes not in db_autonomy.VALID_STAKES_LEVELS:
            raise BlueprintError(f"trust_policy {action_class!r} has unsupported stakes_level: {stakes!r}")
        if autonomy not in db_autonomy.VALID_AUTONOMY_LEVELS:
            raise BlueprintError(f"trust_policy {action_class!r} has unsupported autonomy_level: {autonomy!r}")
        if threshold < 1 or threshold > 20:
            raise BlueprintError(f"trust_policy {action_class!r} auto_demote_threshold must be 1..20")
        decision = trust_graduation.evaluate_autonomy({"stakes_level": stakes, "autonomy_level": autonomy})
        if decision.clamped_by_stakes:
            warnings.append(
                f"trust_policy '{action_class}' ({stakes}) requests {autonomy} and will remain clamped to {decision.effective_autonomy.value}"
            )
        normalized_trust.append({
            "action_class": action_class,
            "stakes_level": stakes,
            "autonomy_level": autonomy,
            "auto_demote_threshold": threshold,
        })

    watches_in = sanitized.get("watch_templates") or []
    if not isinstance(watches_in, list):
        raise BlueprintError("payload.watch_templates must be an array")
    normalized_watches: list[dict[str, Any]] = []
    for wt in watches_in:
        if not isinstance(wt, Mapping):
            raise BlueprintError("each watch_template entry must be an object")
        ek = str(wt.get("entity_kind") or "").strip()
        er = str(wt.get("entity_ref_pattern") or wt.get("entity_ref") or "").strip()
        if not ek or not er:
            continue
        max_att = max(1, min(int(wt.get("max_attempts") or 3), 20))
        normalized_watches.append({
            "entity_kind": ek,
            "entity_ref_pattern": er,
            "max_attempts": max_att,
            "bot_allowlist": [str(b).strip() for b in (wt.get("bot_allowlist") or []) if str(b).strip()],
        })

    schedules_in = sanitized.get("schedules") or []
    if isinstance(schedules_in, list) and schedules_in:
        warnings.append(
            f"blueprint includes {len(schedules_in)} portable schedule template(s); schedules require explicit project binding and are not auto-created"
        )

    normalized = {
        "employee": {
            "source_id": str(employee.get("source_id") or "").strip(),
            "name": str(employee.get("name") or "").strip(),
            "description": str(employee.get("description") or ""),
            "soul_markdown": str(employee.get("soul_markdown") or ""),
        },
        "routing_hints": {
            "routing_aliases": [
                str(a).strip() for a in (routing_hints.get("routing_aliases") or []) if str(a).strip()
            ],
            "routing_hint": str(routing_hints.get("routing_hint") or ""),
        },
        "playbooks": normalized_playbooks,
        "trust_policies": normalized_trust,
        "watch_templates": normalized_watches,
        "schedules": list(schedules_in) if isinstance(schedules_in, list) else [],
    }
    return normalized, warnings


def _load_snapshots_list(raw: str | None) -> list[dict[str, Any]]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [item for item in parsed if isinstance(item, dict)]
    except ValueError:
        pass
    return []


async def _persist_rollback_snapshot(snapshot: dict[str, Any]) -> None:
    def _updater(current: str | None) -> str:
        items = _load_snapshots_list(current)
        items.append(snapshot)
        bounded = items[-MAX_ROLLBACK_SNAPSHOTS:]
        return json.dumps(bounded, ensure_ascii=False)

    await db_system_settings.update_setting(ROLLBACK_SETTINGS_KEY, _updater)


async def list_rollback_snapshots(employee_id: str | None = None) -> list[dict[str, Any]]:
    settings = await db_system_settings.get_settings([ROLLBACK_SETTINGS_KEY])
    items = _load_snapshots_list(settings.get(ROLLBACK_SETTINGS_KEY))
    if employee_id:
        items = [s for s in items if s.get("employee_id") == employee_id]
    return list(reversed(items))


async def blueprint_import(
    *,
    blueprint_json: str | Mapping[str, Any],
    target_employee_id: str | None = None,
    dry_run: bool = True,
    apply_watch_templates: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Validate, preview (``dry_run=True`` default), or apply a Digital Employee blueprint."""
    _doc, verified_sha = _parse_and_verify_blueprint(blueprint_json)
    normalized, warnings = _validate_normalized_payload(_doc["payload"])

    emp_id = (target_employee_id or "").strip() or normalized["employee"]["source_id"] or db_managers.DEFAULT_MANAGER_ID
    manager = await db_managers.get_manager(emp_id)
    if manager is None:
        raise LookupError(f"target digital employee {emp_id!r} not found")

    existing_playbooks = await db_autonomy.list_playbooks(emp_id)
    existing_trust = await db_autonomy.list_trust_policies(emp_id)
    existing_watches = await db_autonomy.list_watches(emp_id)

    pb_by_slug = {str(pb["slug"]): pb for pb in existing_playbooks}
    tp_by_class = {str(tp["action_class"]): tp for tp in existing_trust}
    watch_by_key = {(str(w["entity_kind"]), str(w["entity_ref"])): w for w in existing_watches}

    added: list[dict[str, Any]] = []
    updated: list[dict[str, Any]] = []
    unchanged: list[dict[str, Any]] = []

    # 1. Manager portable profile fields diff
    emp_updates: dict[str, Any] = {}
    field_specs = (
        ("description", normalized["employee"]["description"], str(manager.get("description") or "")),
        ("system_prompt", normalized["employee"]["soul_markdown"], str(manager.get("system_prompt") or "")),
        ("routing_hint", normalized["routing_hints"]["routing_hint"], str(manager.get("routing_hint") or "")),
        (
            "routing_aliases",
            normalized["routing_hints"]["routing_aliases"],
            [str(a) for a in (manager.get("routing_aliases") or [])],
        ),
    )
    for col, incoming_val, current_val in field_specs:
        # Preserve existing non-empty field if incoming is empty/unset.
        if incoming_val in ("", []) and current_val not in ("", []):
            unchanged.append({"kind": "employee_field", "key": col, "summary": f"keep existing {col}"})
            continue
        if incoming_val == current_val:
            unchanged.append({"kind": "employee_field", "key": col, "summary": f"{col} unchanged"})
        else:
            emp_updates[col] = incoming_val
            updated.append({
                "kind": "employee_field",
                "key": col,
                "summary": f"update employee {col}",
                "before": current_val,
                "after": incoming_val,
            })

    # 2. Playbooks diff
    for pb in normalized["playbooks"]:
        existing = pb_by_slug.get(pb["slug"])
        if existing is None:
            added.append({
                "kind": "playbook",
                "key": pb["slug"],
                "summary": f"add playbook '{pb['title']}' ({pb['stakes_level']})",
                "after": pb,
            })
        else:
            current_cmp = {
                "slug": existing["slug"],
                "title": existing["title"],
                "trigger_keywords": list(existing.get("trigger_keywords") or []),
                "sop_markdown": str(existing.get("sop_markdown") or ""),
                "required_tools": list(existing.get("required_tools") or []),
                "stakes_level": existing["stakes_level"],
                "enabled": bool(existing.get("enabled", True)),
            }
            if current_cmp == pb:
                unchanged.append({"kind": "playbook", "key": pb["slug"], "summary": f"playbook '{pb['slug']}' unchanged"})
            else:
                updated.append({
                    "kind": "playbook",
                    "key": pb["slug"],
                    "summary": f"update playbook '{pb['title']}'",
                    "before": current_cmp,
                    "after": pb,
                })

    # 3. Trust policies diff
    for tp in normalized["trust_policies"]:
        existing = tp_by_class.get(tp["action_class"])
        if existing is None:
            added.append({
                "kind": "trust_policy",
                "key": tp["action_class"],
                "summary": f"add trust policy '{tp['action_class']}' ({tp['stakes_level']} -> {tp['autonomy_level']})",
                "after": tp,
            })
        else:
            current_cmp = {
                "action_class": existing["action_class"],
                "stakes_level": existing["stakes_level"],
                "autonomy_level": existing["autonomy_level"],
                "auto_demote_threshold": int(existing.get("auto_demote_threshold") or 2),
            }
            if current_cmp == tp:
                unchanged.append({
                    "kind": "trust_policy",
                    "key": tp["action_class"],
                    "summary": f"trust policy '{tp['action_class']}' unchanged",
                })
            else:
                updated.append({
                    "kind": "trust_policy",
                    "key": tp["action_class"],
                    "summary": f"update trust policy '{tp['action_class']}'",
                    "before": current_cmp,
                    "after": tp,
                })

    # 4. Watch templates diff (optional apply; always shown in preview when enabled)
    if apply_watch_templates:
        for wt in normalized["watch_templates"]:
            key = (wt["entity_kind"], wt["entity_ref_pattern"])
            label = f"{wt['entity_kind']}:{wt['entity_ref_pattern']}"
            existing = watch_by_key.get(key)
            if existing is None:
                added.append({
                    "kind": "watch_template",
                    "key": label,
                    "summary": f"add watch template {label}",
                    "after": wt,
                })
            else:
                current_cmp = {
                    "entity_kind": existing["entity_kind"],
                    "entity_ref_pattern": existing["entity_ref"],
                    "max_attempts": int(existing.get("max_attempts") or 3),
                    "bot_allowlist": list(existing.get("bot_allowlist") or []),
                }
                if current_cmp == wt:
                    unchanged.append({"kind": "watch_template", "key": label, "summary": f"watch {label} unchanged"})
                else:
                    updated.append({
                        "kind": "watch_template",
                        "key": label,
                        "summary": f"update watch {label}",
                        "before": current_cmp,
                        "after": wt,
                    })

    diff = {
        "added": added,
        "updated": updated,
        "unchanged": unchanged,
    }

    if dry_run:
        return {
            "dry_run": True,
            "applied": False,
            "target_employee_id": emp_id,
            "schema_version": SCHEMA_VERSION,
            "sha256": verified_sha,
            "diff": diff,
            "warnings": warnings,
            "rollback_snapshot_id": None,
        }

    # --- Apply path: ALWAYS persist pre-import rollback snapshot BEFORE mutating ---
    ts_now = _utc_now(now)
    snapshot_id = f"bpsnap-{uuid.uuid4().hex[:12]}"
    snapshot = {
        "snapshot_id": snapshot_id,
        "created_at": ts_now.isoformat(),
        "employee_id": emp_id,
        "imported_sha256": verified_sha,
        "employee_fields": {
            "description": str(manager.get("description") or ""),
            "system_prompt": str(manager.get("system_prompt") or ""),
            "routing_hint": str(manager.get("routing_hint") or ""),
            "routing_aliases": [str(a) for a in (manager.get("routing_aliases") or [])],
        },
        "playbooks": [
            {
                "playbook_id": pb["playbook_id"],
                "slug": pb["slug"],
                "title": pb["title"],
                "trigger_keywords": list(pb.get("trigger_keywords") or []),
                "sop_markdown": str(pb.get("sop_markdown") or ""),
                "required_tools": list(pb.get("required_tools") or []),
                "stakes_level": pb["stakes_level"],
                "enabled": bool(pb.get("enabled", True)),
            }
            for pb in existing_playbooks
        ],
        "trust_policies": [
            {
                "policy_id": tp["policy_id"],
                "action_class": tp["action_class"],
                "stakes_level": tp["stakes_level"],
                "autonomy_level": tp["autonomy_level"],
                "consecutive_successes": int(tp.get("consecutive_successes") or 0),
                "consecutive_rejections": int(tp.get("consecutive_rejections") or 0),
                "auto_demote_threshold": int(tp.get("auto_demote_threshold") or 2),
            }
            for tp in existing_trust
        ],
    }
    await _persist_rollback_snapshot(snapshot)

    if emp_updates:
        await _update_manager_fields(emp_id, emp_updates)

    for pb in normalized["playbooks"]:
        await db_autonomy.upsert_playbook(
            manager_id=emp_id,
            slug=pb["slug"],
            title=pb["title"],
            trigger_keywords=pb["trigger_keywords"],
            sop_markdown=pb["sop_markdown"],
            required_tools=pb["required_tools"],
            stakes_level=pb["stakes_level"],
            enabled=pb["enabled"],
        )

    for tp in normalized["trust_policies"]:
        existing_tp = tp_by_class.get(tp["action_class"])
        await db_autonomy.upsert_trust_policy(
            policy_id=existing_tp["policy_id"] if existing_tp else None,
            manager_id=emp_id,
            action_class=tp["action_class"],
            stakes_level=tp["stakes_level"],
            autonomy_level=tp["autonomy_level"],
            consecutive_successes=int(existing_tp.get("consecutive_successes", 0)) if existing_tp else 0,
            consecutive_rejections=int(existing_tp.get("consecutive_rejections", 0)) if existing_tp else 0,
            auto_demote_threshold=tp["auto_demote_threshold"],
        )

    if apply_watch_templates:
        for wt in normalized["watch_templates"]:
            await db_autonomy.upsert_watch(
                manager_id=emp_id,
                entity_kind=wt["entity_kind"],
                entity_ref=wt["entity_ref_pattern"],
                state="watching",
                last_fingerprint="",
                max_attempts=wt["max_attempts"],
                bot_allowlist=wt["bot_allowlist"],
            )

    return {
        "dry_run": False,
        "applied": True,
        "target_employee_id": emp_id,
        "schema_version": SCHEMA_VERSION,
        "sha256": verified_sha,
        "diff": diff,
        "warnings": warnings,
        "rollback_snapshot_id": snapshot_id,
    }


async def blueprint_rollback(*, snapshot_id: str) -> dict[str, Any]:
    """Restore a Digital Employee's profile, playbooks, and trust policies from a rollback snapshot."""
    sid = (snapshot_id or "").strip()
    if not sid:
        raise ValueError("snapshot_id must not be empty")

    settings = await db_system_settings.get_settings([ROLLBACK_SETTINGS_KEY])
    snapshots = _load_snapshots_list(settings.get(ROLLBACK_SETTINGS_KEY))
    target = next((s for s in snapshots if s.get("snapshot_id") == sid), None)
    if target is None:
        raise LookupError(f"blueprint rollback snapshot {sid!r} not found")

    emp_id = str(target["employee_id"])
    emp_fields = target.get("employee_fields") or {}
    if isinstance(emp_fields, Mapping) and emp_fields:
        await _update_manager_fields(emp_id, emp_fields)

    snap_playbooks = list(target.get("playbooks") or [])
    snap_slugs = {str(pb["slug"]) for pb in snap_playbooks}
    current_playbooks = await db_autonomy.list_playbooks(emp_id)

    removed_playbooks: list[str] = []
    for cur_pb in current_playbooks:
        if str(cur_pb["slug"]) not in snap_slugs:
            await db_autonomy.delete_playbook(cur_pb["playbook_id"])
            removed_playbooks.append(str(cur_pb["slug"]))

    restored_playbooks: list[str] = []
    for pb in snap_playbooks:
        await db_autonomy.upsert_playbook(
            playbook_id=pb.get("playbook_id"),
            manager_id=emp_id,
            slug=pb["slug"],
            title=pb["title"],
            trigger_keywords=pb.get("trigger_keywords") or (),
            sop_markdown=pb.get("sop_markdown") or "",
            required_tools=pb.get("required_tools") or (),
            stakes_level=pb.get("stakes_level") or "medium",
            enabled=bool(pb.get("enabled", True)),
        )
        restored_playbooks.append(str(pb["slug"]))

    restored_trust: list[str] = []
    for tp in target.get("trust_policies") or []:
        await db_autonomy.upsert_trust_policy(
            policy_id=tp.get("policy_id"),
            manager_id=emp_id,
            action_class=tp["action_class"],
            stakes_level=tp.get("stakes_level") or "medium",
            autonomy_level=tp.get("autonomy_level") or "L1_confirm",
            consecutive_successes=int(tp.get("consecutive_successes") or 0),
            consecutive_rejections=int(tp.get("consecutive_rejections") or 0),
            auto_demote_threshold=int(tp.get("auto_demote_threshold") or 2),
        )
        restored_trust.append(str(tp["action_class"]))

    return {
        "snapshot_id": sid,
        "employee_id": emp_id,
        "restored_playbooks": restored_playbooks,
        "removed_playbooks": removed_playbooks,
        "restored_trust_policies": restored_trust,
        "restored_employee_fields": sorted(emp_fields.keys()) if isinstance(emp_fields, Mapping) else [],
    }
