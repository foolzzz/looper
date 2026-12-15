"""All-employee Work Ledger tests: default manager backward compatibility and specialist manager isolation."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from looper.agents import api_v1, ledger as ledger_service
from looper.agents.managers_api import ManagerDefinition, ManagerTools, TaskPolicy, TaskScope
from looper.agents.ops import ErrorCode, OpError
from looper.agents.ops.service import ManagerOps, Platform, scope_for
from looper.agents.v1_domains import ledger as ledger_domain
from looper.db import ledger as db_ledger


def _now() -> datetime:
    return datetime(2026, 12, 15, 8, 0, tzinfo=timezone.utc)


class _InMemoryLedger:
    """Minimal in-memory fake of db.ledger honoring manager_id isolation."""

    def __init__(self) -> None:
        self.items: dict[int, dict] = {}
        self.added_by_manager: dict[int, str | None] = {}
        self._next_id = 1
        self.is_enabled = True

    async def enabled(self, *, db=None) -> bool:
        return self.is_enabled

    def _visible(self, item: dict, manager_id: str | None) -> bool:
        scope = db_ledger.normalize_manager_id(manager_id)
        if scope == "all":
            return True
        owner = item["owner"]
        added_mgr = self.added_by_manager.get(item["number"])
        if scope == db_ledger.DEFAULT_MANAGER_SCOPE:
            specialist_owner = owner.startswith("manager:") and owner.split(":", 1)[1] not in ("default", "manager")
            specialist_added = added_mgr is not None and added_mgr not in ("default", "manager")
            return not specialist_owner and not specialist_added
        return owner == f"manager:{scope}" or added_mgr == scope

    async def apply(self, action, actor, *, item_id=None, new=None, note=None, quote=None,
                    fields=None, superseded_by=None, card_token=None, db=None):
        if action == "add":
            num = self._next_id
            self._next_id += 1
            owner = new.owner_kind if new.owner_ref is None else f"{new.owner_kind}:{new.owner_ref}"
            item = {
                "id": db_ledger.format_id(num),
                "number": num,
                "kind": new.kind,
                "status": "open",
                "title": new.title.strip(),
                "detail": new.detail,
                "assurance": actor.kind,
                "source": None,
                "owner": owner,
                "project_id": new.project_id,
                "due_at": new.due_at,
                "overdue": bool(new.due_at and new.due_at < _now()),
                "refs": list(new.refs),
                "superseded_by": None,
                "added_via": actor.via,
                "created_at": _now(),
                "updated_at": _now(),
                "closed_at": None,
                "created": True,
            }
            self.items[num] = item
            self.added_by_manager[num] = actor.manager_id
            return dict(item)
        item = self.items.get(item_id)
        if item is None:
            raise db_ledger.LedgerRefused("not_found", f"{db_ledger.format_id(item_id)} does not exist")
        if action == "close":
            item["status"] = "done"
        elif action == "cancel":
            item["status"] = "cancelled"
        elif action == "reopen":
            item["status"] = "open"
        elif action == "amend" and fields:
            item.update(fields)
        return dict(item)

    async def get_item(self, item_id, *, added_in=None, manager_id=None, db=None):
        item = self.items.get(item_id)
        if item is None:
            return None
        if manager_id is not None and not self._visible(item, manager_id):
            return None
        return dict(item)

    async def list_items(self, *, status="open", kind=None, owner=None, project_id=None,
                         limit=20, added_in=None, manager_id=None, db=None):
        found = [
            dict(item)
            for item in sorted(self.items.values(), key=lambda x: x["number"], reverse=True)
            if self._visible(item, manager_id)
            and (status is None or item["status"] == status)
            and (kind is None or item["kind"] == kind)
            and (owner is None or item["owner"] == owner)
            and (project_id is None or item["project_id"] == project_id)
        ]
        return found[:limit], max(0, len(found) - limit)

    async def counts(self, *, manager_id=None, db=None):
        result = {s: 0 for s in db_ledger.STATUSES}
        for item in self.items.values():
            if self._visible(item, manager_id) and item["status"] in result:
                result[item["status"]] += 1
        return result

    async def attention_count(self, *, manager_id=None, db=None):
        return sum(
            1 for item in self.items.values()
            if self._visible(item, manager_id) and item["status"] == "open" and item["kind"] == "pending"
        )


def test_normalize_manager_id_defaults_and_validates():
    for raw in (None, "", "  ", "default", "manager"):
        assert db_ledger.normalize_manager_id(raw) == "default"
    assert db_ledger.normalize_manager_id("all") == "all"
    assert db_ledger.normalize_manager_id("manager-ops") == "manager-ops"
    assert db_ledger.normalize_manager_id("manager-qa") == "manager-qa"
    for bad in ("has space", "a" * 65, "bad\nline"):
        with pytest.raises(db_ledger.LedgerRefused) as exc:
            db_ledger.normalize_manager_id(bad)
        assert exc.value.code == "invalid"


def test_work_bucket_classification():
    assert db_ledger.work_bucket({"status": "open", "kind": "work_item", "owner": "manager:manager-ops", "overdue": False, "source": None, "assurance": "user"}) == "open"
    assert db_ledger.work_bucket({"status": "open", "kind": "work_item", "owner": "manager:manager-ops", "overdue": True, "source": None, "assurance": "user"}) == "blocked"
    assert db_ledger.work_bucket({"status": "open", "kind": "pending", "owner": "user", "overdue": False, "source": {"kind": "gate"}, "assurance": "system"}) == "blocked"
    assert db_ledger.work_bucket({"status": "open", "kind": "pending", "owner": "user", "overdue": False, "source": None, "assurance": "user"}) == "waiting_external"
    assert db_ledger.work_bucket({"status": "open", "kind": "work_item", "owner": "chat:oc_team", "overdue": False, "source": None, "assurance": "user"}) == "waiting_external"
    assert db_ledger.work_bucket({"status": "done", "kind": "work_item", "owner": "manager:manager-ops", "overdue": False, "source": None, "assurance": "user"}) == "done"


def test_default_and_specialist_manager_ledgers_are_isolated(monkeypatch):
    fake = _InMemoryLedger()
    monkeypatch.setattr(ledger_service, "store", SimpleNamespace(
        DEFAULT_MANAGER_SCOPE=db_ledger.DEFAULT_MANAGER_SCOPE,
        WORK_BUCKETS=db_ledger.WORK_BUCKETS,
        LIST_DEFAULT=db_ledger.LIST_DEFAULT,
        LIST_MAX=db_ledger.LIST_MAX,
        Actor=db_ledger.Actor,
        NewItem=db_ledger.NewItem,
        LedgerRefused=db_ledger.LedgerRefused,
        normalize_manager_id=db_ledger.normalize_manager_id,
        summarize_work_ledger=db_ledger.summarize_work_ledger,
        parse_id=db_ledger.parse_id,
        format_id=db_ledger.format_id,
        apply=fake.apply,
        get_item=fake.get_item,
        list_items=fake.list_items,
        counts=fake.counts,
        attention_count=fake.attention_count,
    ))
    actor = db_ledger.Actor("user", "dashboard", actor_id="operator")

    async def run():
        # Default manager item (omitting manager_id defaults to "default")
        default_item = await ledger_service.add_item(kind="work_item", title="Default task", actor=actor)
        assert default_item["owner"] == "user"

        # Specialist manager-ops items covering all 4 Work Ledger buckets
        ops_open = await ledger_service.add_item(kind="work_item", title="Ops open", actor=actor, manager_id="manager-ops")
        assert ops_open["owner"] == "manager:manager-ops"
        ops_blocked = await ledger_service.add_item(
            kind="work_item", title="Ops overdue", actor=actor, manager_id="manager-ops",
            due_at=datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc),
        )
        ops_waiting = await ledger_service.add_item(kind="pending", title="Ops waiting vendor", actor=actor, manager_id="manager-ops")
        ops_done = await ledger_service.add_item(kind="work_item", title="Ops done", actor=actor, manager_id="manager-ops")
        await ledger_service.update_item("close", ops_done["id"], actor=actor, manager_id="manager-ops")

        # Specialist manager-qa item
        qa_open = await ledger_service.add_item(kind="work_item", title="QA regression suite", actor=actor, manager_id="manager-qa")

        # Default manager sees ONLY its own item
        default_items, _ = await ledger_service.list_items(status=None)
        assert [i["id"] for i in default_items] == [default_item["id"]]
        default_explicit, _ = await ledger_service.list_items(manager_id="default", status=None)
        assert [i["id"] for i in default_explicit] == [default_item["id"]]

        # Specialist manager-ops sees ONLY its 4 items
        ops_items, _ = await ledger_service.list_items(manager_id="manager-ops", status=None)
        assert {i["id"] for i in ops_items} == {ops_open["id"], ops_blocked["id"], ops_waiting["id"], ops_done["id"]}

        # Specialist manager-qa sees ONLY its 1 item and CANNOT read or mutate manager-ops items
        qa_items, _ = await ledger_service.list_items(manager_id="manager-qa", status=None)
        assert [i["id"] for i in qa_items] == [qa_open["id"]]
        assert await ledger_service.get_item(ops_open["id"], manager_id="manager-qa") is None
        with pytest.raises(db_ledger.LedgerRefused) as exc:
            await ledger_service.update_item("close", ops_open["id"], actor=actor, manager_id="manager-qa")
        assert exc.value.code == "not_found"

        # Work Ledger summary for manager-ops has exact open / blocked / waiting_external / done counts
        ops_summary = await ledger_service.summary(manager_id="manager-ops")
        assert ops_summary["manager_id"] == "manager-ops"
        assert ops_summary["work_counts"] == {"open": 1, "blocked": 1, "waiting_external": 1, "done": 1}
        assert ops_summary["total"] == 4

        # Operator "all" scope sees items across default and specialists, but cannot write to "all"
        all_items, _ = await ledger_service.list_items(manager_id="all", status=None)
        assert len(all_items) == 6
        with pytest.raises(db_ledger.LedgerRefused) as exc:
            await ledger_service.add_item(kind="work_item", title="Nope", actor=actor, manager_id="all")
        assert exc.value.code == "invalid"

    asyncio.run(run())


def test_specialist_managers_with_all_tools_receive_ledger_tools(monkeypatch):
    async def run():
        monkeypatch.setattr(db_ledger, "enabled", lambda **_: _async_true())
        default_ops = ManagerOps(Platform(bus=None, task_router=None), url="http://127.0.0.1:1")
        default_scoped = await default_ops._with_ledger_tools(default_ops._scope)
        assert {"looper_ledger_add", "looper_ledger_update"} <= set(default_scoped.tools)

        specialist = ManagerDefinition(
            id="manager-ops", name="Ops Employee", description="", system_prompt=None, profile_id=None,
            tools=ManagerTools.ALL, task_scope=TaskScope.ALL, task_policy=TaskPolicy.FREE,
            enabled=True, builtin=False, revision=-1,
        )
        specialist_ops = ManagerOps(Platform(bus=None, task_router=None), url="http://127.0.0.1:1", scope=scope_for(specialist))
        specialist_scoped = await specialist_ops._with_ledger_tools(specialist_ops._scope)
        assert {"looper_ledger_add", "looper_ledger_update"} <= set(specialist_scoped.tools)

        restricted = ManagerDefinition(
            id="manager-tasks", name="Tasks Only", description="", system_prompt=None, profile_id=None,
            tools=ManagerTools.TASKS, task_scope=TaskScope.ALL, task_policy=TaskPolicy.FREE,
            enabled=True, builtin=False, revision=-1,
        )
        restricted_ops = ManagerOps(Platform(bus=None, task_router=None), url="http://127.0.0.1:1", scope=scope_for(restricted))
        restricted_scoped = await restricted_ops._with_ledger_tools(restricted_ops._scope)
        assert not any(name.startswith("looper_ledger_") for name in restricted_scoped.tools)

    asyncio.run(run())


async def _async_true() -> bool:
    return True


def test_v1_ledger_summary_operation_and_operator_only_guard(monkeypatch):
    op = api_v1.find("POST", "/api/v1/ledger/summary")
    assert op is not None and op.operator_only and op.cli is False and op.risk == "read"

    async def fake_summary(*, manager_id=None, limit=50):
        return {
            "manager_id": db_ledger.normalize_manager_id(manager_id),
            "work_counts": {"open": 2, "blocked": 1, "waiting_external": 0, "done": 3},
            "status_counts": {"open": 3, "done": 3, "cancelled": 0, "expired": 0, "superseded": 0},
            "attention_count": 1,
            "total": 6,
        }

    monkeypatch.setattr(db_ledger, "enabled", lambda **_: _async_true())
    monkeypatch.setattr(ledger_service, "summary", fake_summary)

    async def run():
        client = api_v1.Principal("client", client_id="c1", client_name="demo")
        with pytest.raises(OpError) as exc:
            await ledger_domain.run(None, op, {}, client, {})
        assert exc.value.code is ErrorCode.FORBIDDEN

        default_res = await ledger_domain.run(None, op, {}, api_v1.OPERATOR, {})
        api_v1.validate_arguments(op.result, default_res)
        assert default_res["manager_id"] == "default"

        ops_res = await ledger_domain.run(None, op, {"manager_id": "manager-ops"}, api_v1.OPERATOR, {})
        api_v1.validate_arguments(op.result, ops_res)
        assert ops_res["manager_id"] == "manager-ops"

    asyncio.run(run())
