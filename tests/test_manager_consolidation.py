"""Unit, schema, authorization, dry-run, and idempotency tests for Manager consolidation."""

from __future__ import annotations

import asyncio
import copy
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import api_v1, manager_consolidation, managers_api, mobile_auth
from looper.agents.action_levels import ActionLevel
from looper.agents.ops import ErrorCode, PublicOpError
from looper.agents.v1_domains import digital_employees as de_domain
from looper.db import (
    chat_bindings as db_chat_bindings,
    connection as db_connection,
    digital_employee_autonomy as db_autonomy,
    managers as db_managers,
    routing_rules as db_routing_rules,
)


def _now() -> datetime:
    return datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)


class _InMemoryConsolidationDB:
    """Stateful in-memory stand-in covering every read and write path of consolidate_managers."""

    def __init__(
        self,
        *,
        managers: list[dict],
        playbooks: list[dict] | None = None,
        templates: dict[str, list[dict]] | None = None,
        routing_rules: list[dict] | None = None,
        chat_bindings: list[dict] | None = None,
        owned_triggers: list[dict] | None = None,
        ledger_items: list[dict] | None = None,
        projects: dict[str, str] | None = None,
    ) -> None:
        self.managers = {row["id"]: copy.deepcopy(row) for row in managers}
        self.playbooks: dict[tuple[str, str], dict] = {
            (pb["manager_id"], pb["slug"]): copy.deepcopy(pb) for pb in (playbooks or [])
        }
        self.templates: dict[str, dict[str, dict]] = {}
        for mid, items in (templates or {}).items():
            self.templates[mid] = {tpl["key"]: copy.deepcopy(tpl) for tpl in items}
        self.routing_rules = [copy.deepcopy(r) for r in (routing_rules or [])]
        self.chat_bindings = [copy.deepcopy(b) for b in (chat_bindings or [])]
        self.owned_triggers = [copy.deepcopy(t) for t in (owned_triggers or [])]
        # Each ledger item: {id, title, kind, status, owner_kind, owner_ref, add_manager_id, notes: [...]}
        self.ledger_items = [copy.deepcopy(item) for item in (ledger_items or [])]
        self.projects = dict(projects or {})
        self.write_log: list[tuple[str, tuple]] = []
        self.lock_calls = 0

    def _conn(self) -> "_FakeConn":
        return _FakeConn(self)

    @asynccontextmanager
    async def acquire(self):
        yield self._conn()

    async def fetch(self, query: str, *args):
        return await self._conn().fetch(query, *args)

    async def execute(self, query: str, *args):
        return await self._conn().execute(query, *args)


class _FakeConn:
    def __init__(self, db: _InMemoryConsolidationDB) -> None:
        self.db = db

    @asynccontextmanager
    async def transaction(self):
        yield

    async def fetch(self, query: str, *args):
        if "FROM projects WHERE id = ANY" in query:
            wanted = set(args[0])
            return [{"id": pid, "name": name} for pid, name in self.db.projects.items() if pid in wanted]
        if "FROM ledger_items i" in query:
            # First arg is source_id from _manager_scope_clause.
            source_id = args[0]
            rows = []
            for item in self.db.ledger_items:
                in_scope = (
                    (item.get("owner_kind") == "manager" and item.get("owner_ref") == source_id)
                    or item.get("add_manager_id") == source_id
                )
                if not in_scope:
                    continue
                if item.get("status") != "open":
                    continue
                rows.append({
                    "id": item["id"],
                    "kind": item.get("kind", "work_item"),
                    "title": item["title"],
                    "detail": item.get("detail", ""),
                    "source_kind": item.get("source_kind"),
                    "gate_step_id": None,
                    "action_id": None,
                    "task_id": None,
                    "status": item["status"],
                    "owner_kind": item.get("owner_kind", "manager"),
                    "owner_ref": item.get("owner_ref"),
                    "shown_project_id": item.get("project_id"),
                    "project_id": item.get("project_id"),
                    "due_at": item.get("due_at"),
                    "refs": item.get("refs", []),
                    "superseded_by": None,
                    "confirmed_event_id": None,
                    "confirmed_by": None,
                    "added_via": "dashboard",
                    "added_by": item.get("added_by", "user"),
                    "source_title": None,
                    "source_state": None,
                    "created_at": _now(),
                    "updated_at": _now(),
                    "closed_at": None,
                })
            return rows
        raise AssertionError(f"unexpected fetch query: {query}")

    async def execute(self, query: str, *args):
        self.db.write_log.append((query, args))
        if query.startswith("UPDATE routing_rules SET target_manager_id"):
            rule_id, target = args
            for rule in self.db.routing_rules:
                if rule["id"] == rule_id:
                    rule["target_manager_id"] = target
            return "UPDATE 1"
        if query.startswith("UPDATE routing_rules SET pool_manager_ids"):
            rule_id, new_pool = args
            for rule in self.db.routing_rules:
                if rule["id"] == rule_id:
                    rule["pool_manager_ids"] = list(new_pool)
            return "UPDATE 1"
        if query.startswith("UPDATE manager_chat_bindings SET manager_id"):
            ch_id, chat_id, target = args
            for b in self.db.chat_bindings:
                if b["channel_id"] == ch_id and b["chat_id"] == chat_id:
                    b["manager_id"] = target
            return "UPDATE 1"
        if query.startswith("DELETE FROM chat_binding_managers"):
            ch_id, chat_id, drop_ids = args
            drop_set = set(drop_ids)
            for b in self.db.chat_bindings:
                if b["channel_id"] == ch_id and b["chat_id"] == chat_id:
                    b["pool_managers"] = [pm for pm in b["pool_managers"] if pm["manager_id"] not in drop_set]
            return "DELETE"
        if query.startswith("UPDATE chat_binding_managers SET manager_id"):
            ch_id, chat_id, old_mid, new_mid = args
            for b in self.db.chat_bindings:
                if b["channel_id"] == ch_id and b["chat_id"] == chat_id:
                    for pm in b["pool_managers"]:
                        if pm["manager_id"] == old_mid:
                            pm["manager_id"] = new_mid
            return "UPDATE 1"
        if query.startswith("UPDATE manager_owned_triggers SET manager_id"):
            binding_ids, target = args
            bset = set(binding_ids)
            for trig in self.db.owned_triggers:
                if trig["binding_id"] in bset:
                    trig["manager_id"] = target
            return "UPDATE"
        if query.startswith("UPDATE ledger_items SET owner_ref"):
            numbers, sources, target_scope = args
            nset, sset = set(numbers), set(sources)
            for item in self.db.ledger_items:
                if item["id"] in nset and item.get("owner_kind") == "manager" and item.get("owner_ref") in sset:
                    item["owner_ref"] = target_scope
            return "UPDATE"
        if query.startswith("UPDATE ledger_events SET manager_id"):
            numbers, sources, target_mid = args
            nset, sset = set(numbers), set(sources)
            for item in self.db.ledger_items:
                if item["id"] in nset and item.get("add_manager_id") in sset:
                    item["add_manager_id"] = target_mid
            return "UPDATE"
        raise AssertionError(f"unexpected execute query: {query}")


def _patch_db(monkeypatch: pytest.MonkeyPatch, db: _InMemoryConsolidationDB) -> None:
    monkeypatch.setattr(db_connection, "get_pool", lambda: db)

    async def lock_managers(conn):
        db.lock_calls += 1

    async def list_managers(*, include_deleted=False, pool=None):
        rows = list(db.managers.values())
        rows.sort(key=lambda r: (r["id"] != "manager", r["name"].lower(), r["id"]))
        return [copy.deepcopy(r) for r in rows]

    async def update_manager(manager_id, values, *, conn, only_if_changed=False):
        row = db.managers.get(manager_id)
        if row is None:
            return None
        if only_if_changed and all(row.get(k) == v for k, v in values.items()):
            return copy.deepcopy(row)
        db.write_log.append(("update_manager", (manager_id, copy.deepcopy(dict(values)))))
        row.update(copy.deepcopy(dict(values)))
        row["revision"] = int(row.get("revision", 0)) + 1
        return copy.deepcopy(row)

    async def list_templates(manager_id, *, pool=None):
        return [copy.deepcopy(t) for _, t in sorted(db.templates.get(manager_id, {}).items())]

    async def put_template(manager_id, key, values, *, conn=None, only_if_changed=False):
        bucket = db.templates.setdefault(manager_id, {})
        current = bucket.get(key)
        stored = {"manager_id": manager_id, "key": key, **copy.deepcopy(dict(values))}
        if only_if_changed and current is not None and all(current.get(k) == stored.get(k) for k in values):
            return copy.deepcopy(current)
        db.write_log.append(("put_template", (manager_id, key)))
        bucket[key] = stored
        return copy.deepcopy(stored)

    async def list_playbooks(manager_id=None, *, enabled_only=False, pool=None):
        items = [copy.deepcopy(pb) for pb in db.playbooks.values()]
        if manager_id is not None:
            items = [pb for pb in items if pb["manager_id"] == manager_id]
        if enabled_only:
            items = [pb for pb in items if pb.get("enabled", True)]
        items.sort(key=lambda pb: (pb["manager_id"], pb["slug"]))
        return items

    async def upsert_playbook(*, manager_id, slug, title, trigger_keywords=(), sop_markdown="",
                              required_tools=(), stakes_level="medium", enabled=True, playbook_id=None, pool=None):
        db.write_log.append(("upsert_playbook", (manager_id, slug)))
        key = (manager_id, slug)
        prev = db.playbooks.get(key)
        version = (int(prev["version"]) + 1) if prev else 1
        row = {
            "playbook_id": prev["playbook_id"] if prev else (playbook_id or f"pb-{slug}"),
            "manager_id": manager_id,
            "slug": slug,
            "title": title,
            "trigger_keywords": list(trigger_keywords),
            "sop_markdown": sop_markdown,
            "required_tools": list(required_tools),
            "stakes_level": stakes_level,
            "enabled": bool(enabled),
            "version": version,
            "updated_at": _now().isoformat(),
        }
        db.playbooks[key] = row
        return copy.deepcopy(row)

    async def list_rules(*, enabled_only=False, channel_id=None, pool=None):
        return [copy.deepcopy(r) for r in db.routing_rules]

    async def list_bindings(channel_id=None, manager_id=None, *, pool=None):
        return [copy.deepcopy(b) for b in db.chat_bindings]

    async def list_owned_triggers(manager_id=None, *, trigger_kind=None, pool=None):
        items = [copy.deepcopy(t) for t in db.owned_triggers]
        if manager_id is not None:
            items = [t for t in items if t["manager_id"] == manager_id]
        return items

    monkeypatch.setattr(db_managers, "lock_managers", lock_managers)
    monkeypatch.setattr(db_managers, "list_managers", list_managers)
    monkeypatch.setattr(db_managers, "update_manager", update_manager)
    monkeypatch.setattr(db_managers, "list_templates", list_templates)
    monkeypatch.setattr(db_managers, "put_template", put_template)
    monkeypatch.setattr(db_autonomy, "list_playbooks", list_playbooks)
    monkeypatch.setattr(db_autonomy, "upsert_playbook", upsert_playbook)
    monkeypatch.setattr(db_routing_rules, "list_rules", list_rules)
    monkeypatch.setattr(db_chat_bindings, "list_bindings", list_bindings)
    monkeypatch.setattr(db_autonomy, "list_owned_triggers", list_owned_triggers)


def _sample_managers() -> list[dict]:
    return [
        {
            "id": "manager",
            "name": "管家",
            "description": "",
            "system_prompt": None,
            "enabled": True,
            "routing_mode": "global",
            "routing_aliases": ["main"],
            "routing_hint": "",
            "scope_project_ids": [],
            "revision": 1,
        },
        {
            "id": "manager-ops",
            "name": "运维专家",
            "description": "线上排障与发布巡检",
            "system_prompt": "你是运维专家，负责定位服务告警与发布回归。",
            "enabled": True,
            "routing_mode": "global",
            "routing_aliases": ["ops", "oncall"],
            "routing_hint": "告警, 排障, 线上发布",
            "scope_project_ids": ["proj-infra"],
            "revision": 2,
        },
        {
            "id": "manager-qa",
            "name": "质量守门员",
            "description": "",
            "system_prompt": "负责单测回归和代码评审检查。",
            "enabled": False,
            "routing_mode": "global",
            "routing_aliases": ["qa"],
            "routing_hint": "单测, review",
            "scope_project_ids": [],
            "revision": 3,
        },
        {
            "id": "manager-finance",
            "name": "财务专线",
            "description": "仅供显式调用的隔离助手",
            "system_prompt": "仅处理明确 #finance 指令。",
            "enabled": True,
            "routing_mode": "explicit_only",
            "routing_aliases": ["finance"],
            "routing_hint": "预算审批",
            "scope_project_ids": [],
            "revision": 4,
        },
    ]


def _sample_template(key: str, name: str, requirement: str = "Run checks") -> dict:
    return {
        "key": key,
        "name": name,
        "description": "",
        "project_id": None,
        "work_dir": "",
        "workspace_mode": None,
        "requirement": requirement,
        "planner_instructions": "",
        "planner_profile_id": None,
        "worker_profile_id": None,
        "reviewer_profile_id": None,
        "role_templates": [],
        "inputs": [],
    }


def _build_rich_db() -> _InMemoryConsolidationDB:
    return _InMemoryConsolidationDB(
        managers=_sample_managers(),
        templates={
            "manager": [_sample_template("triage", "Primary Triage", "Existing primary triage")],
            "manager-ops": [
                _sample_template("triage", "Ops Triage", "Inspect service alerts"),
                _sample_template("rollback", "Rollback Flow", "Rollback deployment"),
            ],
            "manager-qa": [
                _sample_template("smoke", "Smoke Suite", "Run smoke suite"),
            ],
            "manager-finance": [
                _sample_template("budget", "Budget Review", "Check budget"),
            ],
        },
        routing_rules=[
            {
                "id": "rule-1",
                "name": "Ops alerts",
                "enabled": True,
                "priority": 10,
                "action": db_routing_rules.RoutingRuleAction.ROUTE_TO,
                "target_manager_id": "manager-ops",
                "pool_manager_ids": [],
            },
            {
                "id": "rule-2",
                "name": "Ops and QA pool",
                "enabled": True,
                "priority": 20,
                "action": db_routing_rules.RoutingRuleAction.NARROW_POOL,
                "target_manager_id": None,
                "pool_manager_ids": ["manager-ops", "manager-qa", "manager-finance"],
            },
        ],
        chat_bindings=[
            {
                "channel_id": "channel-lark",
                "chat_id": "oc_ops_room",
                "manager_id": "manager-ops",
                "pool_managers": [
                    {"manager_id": "manager", "access_scope": "all_admitted", "priority": 50},
                    {"manager_id": "manager-qa", "access_scope": "all_admitted", "priority": 80},
                ],
            },
            {
                "channel_id": "channel-lark",
                "chat_id": "oc_finance_room",
                "manager_id": "manager-finance",
                "pool_managers": [
                    {"manager_id": "manager-ops", "access_scope": "all_admitted", "priority": 20},
                    {"manager_id": "manager-qa", "access_scope": "all_admitted", "priority": 40},
                ],
            },
        ],
        owned_triggers=[
            {
                "binding_id": "trg-1",
                "manager_id": "manager-ops",
                "trigger_kind": "schedule",
                "trigger_id": "sched-ops-daily",
            },
            {
                "binding_id": "trg-2",
                "manager_id": "manager-finance",
                "trigger_kind": "webhook",
                "trigger_id": "wh-finance",
            },
        ],
        ledger_items=[
            {
                "id": 101,
                "kind": "work_item",
                "title": "Investigate p99 latency spike",
                "status": "open",
                "owner_kind": "manager",
                "owner_ref": "manager-ops",
                "add_manager_id": "manager-ops",
                "notes": ["initial note preserved"],
            },
            {
                "id": 102,
                "kind": "pending",
                "title": "Await QA signoff",
                "status": "open",
                "owner_kind": "user",
                "owner_ref": None,
                "add_manager_id": "manager-qa",
                "notes": ["waiting note"],
            },
            {
                "id": 103,
                "kind": "work_item",
                "title": "Already finished ops task",
                "status": "done",
                "owner_kind": "manager",
                "owner_ref": "manager-ops",
                "add_manager_id": "manager-ops",
            },
            {
                "id": 104,
                "kind": "work_item",
                "title": "Finance explicit-only item",
                "status": "open",
                "owner_kind": "manager",
                "owner_ref": "manager-finance",
                "add_manager_id": "manager-finance",
            },
        ],
        projects={"proj-infra": "Infra Core"},
    )


# --- API Contract & Authorization ---


def test_consolidate_managers_api_contract_and_read_only_mobile_denial():
    op = api_v1.find("POST", "/api/v1/digital_employees/consolidate_managers")
    assert op is not None
    assert op.operation_id == "digital_employees.consolidate_managers"
    assert op.operator_only is True
    assert op.risk == "write"
    assert op.level is ActionLevel.INSIDE
    assert 0 < len(op.summary) <= 120
    assert op.description.startswith(op.summary)
    assert op.request["additionalProperties"] is False
    assert op.result["additionalProperties"] is False

    # Mobile read-only device must be denied.
    assert "digital_employees.consolidate_managers" in mobile_auth._READ_ONLY_DENIED_OPS
    assert mobile_auth.is_read_only_allowed(op) is False


def test_prefixed_template_key_stays_within_db_constraint():
    key = manager_consolidation._prefixed_template_key(
        "very-long-scenario-manager-name",
        "very-long-task-template-identifier",
    )
    assert len(key) <= 32
    assert manager_consolidation._TEMPLATE_KEY_RE.fullmatch(key)
    # Deterministic across repeated calls.
    assert key == manager_consolidation._prefixed_template_key(
        "very-long-scenario-manager-name",
        "very-long-task-template-identifier",
    )


# --- Dry-Run Zero-Write & explicit_only Preservation ---


def test_dry_run_performs_zero_writes_and_preserves_explicit_only_by_default(monkeypatch):
    db = _build_rich_db()
    _patch_db(monkeypatch, db)
    fleet = SimpleNamespace(apply=AsyncMock())

    result = asyncio.run(
        manager_consolidation.consolidate_managers(dry_run=True, fleet=fleet)
    )

    # Zero writes and zero fleet mutations in dry_run.
    assert db.write_log == []
    assert db.lock_calls == 0
    fleet.apply.assert_not_awaited()

    # Schema validation passes on dry-run output.
    op = api_v1.find("POST", "/api/v1/digital_employees/consolidate_managers")
    api_v1.validate_arguments(op.result, result)

    assert result["dry_run"] is True
    assert result["applied"] is False
    assert [s["manager_id"] for s in result["sources_to_consolidate"]] == ["manager-ops", "manager-qa"]
    assert result["skipped_sources"] == [
        {
            "manager_id": "manager-finance",
            "name": "财务专线",
            "routing_mode": "explicit_only",
            "enabled": True,
            "reason": "explicit_only",
        }
    ]
    assert [pb["slug"] for pb in result["playbooks_to_upsert"]] == ["consolidated-ops", "consolidated-qa"]
    ops_pb = result["playbooks_to_upsert"][0]
    assert ops_pb["title"] == "运维专家"
    assert "ops" in ops_pb["trigger_keywords"] and "oncall" in ops_pb["trigger_keywords"]
    assert "告警" in ops_pb["trigger_keywords"]
    assert "Infra Core (`proj-infra`)" in ops_pb["sop_markdown"]
    assert "你是运维专家" in ops_pb["sop_markdown"]

    # Template key conflict resolves with <source_key>-<template_key>, free keys kept.
    tpl_map = {(t["source_manager_id"], t["source_key"]): t["target_key"] for t in result["templates_to_migrate"]}
    assert tpl_map[("manager-ops", "triage")] == "ops-triage"
    assert tpl_map[("manager-ops", "rollback")] == "rollback"
    assert tpl_map[("manager-qa", "smoke")] == "smoke"

    # Routing rules, chat bindings, triggers, active ledger items (excludes done & explicit_only).
    assert len(result["routing_updates"]) >= 5
    assert [t["binding_id"] for t in result["trigger_updates"]] == ["trg-1"]
    assert [l["number"] for l in result["ledger_items_to_merge"]] == [101, 102]
    assert result["aliases_to_add"] == ["ops", "oncall", "qa"]
    assert result["rename_default"] == {
        "from": "管家",
        "to": "数字员工",
        "will_rename": True,
        "skipped_reason": None,
    }


def test_apply_migrates_all_assets_non_destructively_and_is_idempotent(monkeypatch):
    db = _build_rich_db()
    _patch_db(monkeypatch, db)
    fleet = SimpleNamespace(apply=AsyncMock())

    first = asyncio.run(
        manager_consolidation.consolidate_managers(dry_run=False, fleet=fleet)
    )

    assert first["dry_run"] is False
    assert first["applied"] is True
    assert db.lock_calls == 1

    # Playbooks compiled onto "manager".
    assert ("manager", "consolidated-ops") in db.playbooks
    assert ("manager", "consolidated-qa") in db.playbooks
    assert ("manager", "consolidated-finance") not in db.playbooks

    # Templates copied onto "manager" while source templates remain intact.
    assert set(db.templates["manager"]) == {"triage", "ops-triage", "rollback", "smoke"}
    assert set(db.templates["manager-ops"]) == {"triage", "rollback"}

    # Routing rules re-pointed cleanly (deduplicated pool).
    rule1 = next(r for r in db.routing_rules if r["id"] == "rule-1")
    rule2 = next(r for r in db.routing_rules if r["id"] == "rule-2")
    assert rule1["target_manager_id"] == "manager"
    assert rule2["pool_manager_ids"] == ["manager", "manager-finance"]

    # Chat bindings re-pointed without duplicate 'manager' in pool.
    ops_binding = next(b for b in db.chat_bindings if b["chat_id"] == "oc_ops_room")
    fin_binding = next(b for b in db.chat_bindings if b["chat_id"] == "oc_finance_room")
    assert ops_binding["manager_id"] == "manager"
    assert ops_binding["pool_managers"] == []
    assert fin_binding["manager_id"] == "manager-finance"
    assert [pm["manager_id"] for pm in fin_binding["pool_managers"]] == ["manager"]

    # Triggers re-pointed only for consolidated sources.
    trg1 = next(t for t in db.owned_triggers if t["binding_id"] == "trg-1")
    trg2 = next(t for t in db.owned_triggers if t["binding_id"] == "trg-2")
    assert trg1["manager_id"] == "manager"
    assert trg2["manager_id"] == "manager-finance"

    # Active Work Ledger items re-scoped to default/manager, done & explicit_only untouched, notes preserved.
    item101 = next(i for i in db.ledger_items if i["id"] == 101)
    item102 = next(i for i in db.ledger_items if i["id"] == 102)
    item103 = next(i for i in db.ledger_items if i["id"] == 103)
    item104 = next(i for i in db.ledger_items if i["id"] == 104)
    assert item101["owner_ref"] == "default"
    assert item101["add_manager_id"] == "manager"
    assert item101["notes"] == ["initial note preserved"]
    assert item102["add_manager_id"] == "manager"
    assert item103["owner_ref"] == "manager-ops"
    assert item104["owner_ref"] == "manager-finance"

    # Default Manager normalized name + merged aliases; consolidated sources retired non-destructively.
    assert db.managers["manager"]["name"] == "数字员工"
    assert db.managers["manager"]["routing_aliases"] == ["main", "ops", "oncall", "qa"]
    assert db.managers["manager-ops"]["enabled"] is False
    assert db.managers["manager-ops"]["routing_mode"] == "off"
    assert db.managers["manager-ops"]["routing_aliases"] == []
    assert db.managers["manager-qa"]["enabled"] is False
    assert db.managers["manager-qa"]["routing_mode"] == "off"
    assert db.managers["manager-finance"]["enabled"] is True
    assert db.managers["manager-finance"]["routing_mode"] == "explicit_only"
    assert fleet.apply.await_count >= 2

    # Second run is strictly idempotent: zero new writes, zero duplicate playbooks/templates, version stays 1.
    writes_before_second = len(db.write_log)
    fleet.apply.reset_mock()
    second = asyncio.run(
        manager_consolidation.consolidate_managers(dry_run=False, fleet=fleet)
    )
    assert len(db.write_log) == writes_before_second
    assert all(pb["action"] == "unchanged" for pb in second["playbooks_to_upsert"])
    assert all(t["action"] == "unchanged" for t in second["templates_to_migrate"])
    assert second["routing_updates"] == []
    assert second["trigger_updates"] == []
    assert second["ledger_items_to_merge"] == []
    assert second["aliases_to_add"] == []
    assert second["rename_default"] is None
    assert second["retired_manager_ids"] == []
    assert db.playbooks[("manager", "consolidated-ops")]["version"] == 1
    assert set(db.templates["manager"]) == {"triage", "ops-triage", "rollback", "smoke"}
    fleet.apply.assert_not_awaited()


def test_explicit_only_included_when_opted_in_or_explicitly_listed(monkeypatch):
    db = _build_rich_db()
    _patch_db(monkeypatch, db)

    with_flag = asyncio.run(
        manager_consolidation.consolidate_managers(include_explicit_only=True, dry_run=True)
    )
    assert [s["manager_id"] for s in with_flag["sources_to_consolidate"]] == [
        "manager-finance",
        "manager-ops",
        "manager-qa",
    ]
    assert with_flag["skipped_sources"] == []

    explicit_list = asyncio.run(
        manager_consolidation.consolidate_managers(source_manager_ids=["manager-finance"], dry_run=True)
    )
    assert [s["manager_id"] for s in explicit_list["sources_to_consolidate"]] == ["manager-finance"]
    assert {s["manager_id"] for s in explicit_list["skipped_sources"]} == {"manager-ops", "manager-qa"}
    assert all(s["reason"] == "not_selected" for s in explicit_list["skipped_sources"])


def test_alias_overflow_and_custom_default_name_preserved(monkeypatch):
    managers = [
        {
            "id": "manager",
            "name": "我的研发搭档",
            "description": "",
            "system_prompt": None,
            "enabled": True,
            "routing_mode": "global",
            "routing_aliases": [f"a{i}" for i in range(10)],
            "routing_hint": "",
            "scope_project_ids": [],
            "revision": 1,
        },
        {
            "id": "manager-extra",
            "name": "扩展助手",
            "description": "",
            "system_prompt": "Handle extra tasks.",
            "enabled": True,
            "routing_mode": "global",
            "routing_aliases": ["b1", "b2", "b3", "b4"],
            "routing_hint": "extra",
            "scope_project_ids": [],
            "revision": 1,
        },
    ]
    db = _InMemoryConsolidationDB(managers=managers)
    _patch_db(monkeypatch, db)

    res = asyncio.run(manager_consolidation.consolidate_managers(dry_run=False))
    # Custom default name is preserved (not overwritten).
    assert res["rename_default"] is None
    assert db.managers["manager"]["name"] == "我的研发搭档"
    # Aliases capped at ROUTING_ALIASES_MAX (12) with overflow reported cleanly without error.
    assert len(db.managers["manager"]["routing_aliases"]) == managers_api.ROUTING_ALIASES_MAX
    assert res["aliases_to_add"] == ["b1", "b2"]
    assert res["aliases_overflow"] == ["b3", "b4"]


def test_v1_domain_validation_rejects_default_manager_and_unknown_id(monkeypatch):
    db = _build_rich_db()
    _patch_db(monkeypatch, db)
    op = api_v1.find("POST", "/api/v1/digital_employees/consolidate_managers")
    assert op is not None

    async def checks():
        # Default dry_run is True when omitted.
        preview = await de_domain.run(None, op, {}, api_v1.OPERATOR, {})
        assert preview["dry_run"] is True
        assert db.write_log == []

        # Rejects "manager" in source_manager_ids -> ErrorCode.INVALID.
        with pytest.raises(PublicOpError) as bad:
            await de_domain.run(None, op, {"source_manager_ids": ["manager"]}, api_v1.OPERATOR, {})
        assert bad.value.code is ErrorCode.INVALID

        # Unknown Manager ID -> ErrorCode.NOT_FOUND.
        with pytest.raises(PublicOpError) as missing:
            await de_domain.run(None, op, {"source_manager_ids": ["manager-nope"]}, api_v1.OPERATOR, {})
        assert missing.value.code is ErrorCode.NOT_FOUND

        # Explicit rename_default_to=None skips rename.
        no_rename = await de_domain.run(None, op, {"rename_default_to": None, "dry_run": True}, api_v1.OPERATOR, {})
        assert no_rename["rename_default"] is None

    asyncio.run(checks())
