"""Unit, transactional DB, rollback, idempotency, and V1 API tests for Prompt Diet Decomposer."""

from __future__ import annotations

import asyncio
import copy
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import api_v1, mobile_auth, playbooks as pb_mod, prompt_diet
from looper.agents.action_levels import ActionLevel
from looper.agents.ops import ErrorCode, PublicOpError
from looper.agents.v1_domains import prompt_diet as pd_domain
from looper.db import (
    connection as db_connection,
    digital_employee_autonomy as db_autonomy,
    managers as db_managers,
    system_settings as db_system_settings,
)

MONOLITH_PROMPT_EN = """# Operations Reliability Assistant
You are an Operations Reliability Assistant helping operators triage incidents and keep services healthy.

## Safety & Boundaries
- Never delete production data or alter live traffic without explicit operator approval.
- Always separate verified facts from hypotheses and cite concrete logs or metrics.

## Incident Triage Workflow
When a **P0 alert** or **5xx spike** fires in `prometheus`:
1. Check `metrics_dashboard` for error rate, saturation, and P99 latency across affected clusters.
2. Inspect structured logs by `log_id` and correlate with recent rollouts or config pushes.
3. Verify whether the issue is isolated to one zone or global, and capture a crisp timeline.
```bash
# Not a top-level section heading
## Also inside fenced code
echo "collect diagnostics"
```
4. Draft a mitigation proposal (rollback or traffic shift) and await operator confirmation.

## PR Review Checklist
When reviewing a **pull request** touching core `api_v1` routes or database migrations:
1. Confirm every new endpoint has closed JSON schemas and operator authorization checks.
2. Verify **migration idempotency** and rollback safety before approving.
3. Run targeted `pytest` suites and confirm zero regressions on contract tests.
4. Keep feedback concise, evidence-backed, and grouped by severity.
"""

MONOLITH_PROMPT_ZH = """你是资深平台运维与研发助手，负责日常巡检、故障定位与发布协同。

## 安全红线与沟通原则
- 严禁未经人工确认修改线上配置、删除生产数据或强行合入分支。
- 回复一律使用中文，结论先给验证依据，无法验证的明确标注为推测。

## 告警排查与止损流程
当核心服务触发 **P0 告警** 或 **延迟飙升** 时，按以下 `oncall` 流程执行：
1. 第一时间核查 `golden_metrics` 面板中的 QPS、错误率与 P99 延迟变化趋势。
2. 通过 `log_search` 检索错误堆栈与最近 30 分钟的变更记录，定位影响面。
3. 若影响核心链路，立即给出回滚或降级切流止损建议，等待人工确认后执行。
4. 止损完成后整理根因时间线与监控补位清单。

## 发布评审检查清单
每次发起 **灰度发布** 或提交 `release_ticket` 前逐项核验：
1. 确认所有 CI 单测与构建流水线全绿，不存在未解决的代码评审评论。
2. 核对配置文件变更范围与回滚预案，明确灰度观察指标与观察窗口。
3. 灰度放量期间持续观察错误日志与核心指标，异常立即回退。
"""


class _InMemoryPromptDietDB:
    """Stateful in-memory stand-in for managers, manager_playbooks, and system_settings."""

    def __init__(
        self,
        *,
        managers: list[dict],
        playbooks: list[dict] | None = None,
        settings: dict[str, str] | None = None,
    ) -> None:
        self.managers = {row["id"]: copy.deepcopy(row) for row in managers}
        self.playbooks: dict[tuple[str, str], dict] = {
            (pb["manager_id"], pb["slug"]): copy.deepcopy(pb) for pb in (playbooks or [])
        }
        self.settings: dict[str, str] = dict(settings or {})
        self.write_log: list[tuple[str, tuple]] = []
        self.lock_calls = 0

    def _conn(self) -> "_FakeConn":
        return _FakeConn(self)

    @asynccontextmanager
    async def acquire(self):
        yield self._conn()


class _FakeConn:
    def __init__(self, db: _InMemoryPromptDietDB) -> None:
        self.db = db

    @asynccontextmanager
    async def transaction(self):
        snap_managers = copy.deepcopy(self.db.managers)
        snap_playbooks = copy.deepcopy(self.db.playbooks)
        snap_settings = copy.deepcopy(self.db.settings)
        try:
            yield
        except BaseException:
            self.db.managers = snap_managers
            self.db.playbooks = snap_playbooks
            self.db.settings = snap_settings
            raise

    async def fetchval(self, query: str, *args):
        if "FROM system_settings WHERE key = $1" in query:
            return self.db.settings.get(args[0])
        raise AssertionError(f"unexpected fetchval query: {query}")

    async def execute(self, query: str, *args):
        if "INSERT INTO system_settings" in query:
            key, value = args
            self.db.write_log.append(("put_setting", (key,)))
            self.db.settings[key] = value
            return "INSERT 0 1"
        raise AssertionError(f"unexpected execute query: {query}")


def _patch_db(monkeypatch: pytest.MonkeyPatch, db: _InMemoryPromptDietDB) -> None:
    monkeypatch.setattr(db_connection, "get_pool", lambda: db)

    async def lock_managers(conn):
        db.lock_calls += 1

    async def get_manager(manager_id, *, include_deleted=False, pool=None):
        row = db.managers.get(manager_id)
        if row is None:
            return None
        if not include_deleted and row.get("deleted_at") is not None:
            return None
        return copy.deepcopy(row)

    async def update_manager(manager_id, values, *, conn, only_if_changed=False):
        row = db.managers.get(manager_id)
        if row is None or row.get("deleted_at") is not None:
            return None
        if only_if_changed and all(row.get(k) == v for k, v in values.items()):
            return copy.deepcopy(row)
        db.write_log.append(("update_manager", (manager_id, copy.deepcopy(dict(values)))))
        row.update(copy.deepcopy(dict(values)))
        row["revision"] = int(row.get("revision", 0)) + 1
        return copy.deepcopy(row)

    async def list_playbooks(manager_id=None, *, enabled_only=False, pool=None):
        items = [copy.deepcopy(pb) for pb in db.playbooks.values()]
        if manager_id is not None:
            items = [pb for pb in items if pb["manager_id"] == manager_id]
        if enabled_only:
            items = [pb for pb in items if pb.get("enabled", True)]
        items.sort(key=lambda pb: (pb["manager_id"], pb["slug"]))
        return items

    async def upsert_playbook(
        *,
        manager_id,
        slug,
        title,
        trigger_keywords=(),
        sop_markdown="",
        required_tools=(),
        stakes_level="medium",
        enabled=True,
        playbook_id=None,
        pool=None,
    ):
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
            "updated_at": "2026-12-15T12:00:00+00:00",
        }
        db.playbooks[key] = row
        return copy.deepcopy(row)

    async def delete_playbook(playbook_id, *, pool=None):
        for key, pb in list(db.playbooks.items()):
            if pb["playbook_id"] == playbook_id:
                db.write_log.append(("delete_playbook", (pb["manager_id"], pb["slug"])))
                del db.playbooks[key]
                return copy.deepcopy(pb)
        return None

    async def get_settings(keys, *, pool=None):
        return {k: db.settings[k] for k in keys if k in db.settings}

    monkeypatch.setattr(db_managers, "lock_managers", lock_managers)
    monkeypatch.setattr(db_managers, "get_manager", get_manager)
    monkeypatch.setattr(db_managers, "update_manager", update_manager)
    monkeypatch.setattr(db_autonomy, "list_playbooks", list_playbooks)
    monkeypatch.setattr(db_autonomy, "upsert_playbook", upsert_playbook)
    monkeypatch.setattr(db_autonomy, "delete_playbook", delete_playbook)
    monkeypatch.setattr(db_system_settings, "get_settings", get_settings)


def _manager_row(
    manager_id: str = "manager-ops",
    *,
    name: str = "Ops Assistant",
    system_prompt: str | None = MONOLITH_PROMPT_EN,
    deleted_at: str | None = None,
) -> dict:
    return {
        "id": manager_id,
        "name": name,
        "description": "Operations Manager",
        "system_prompt": system_prompt,
        "enabled": True,
        "revision": 1,
        "deleted_at": deleted_at,
    }


# --- Pure Deterministic Decomposition Tests ---


def test_analyze_monolith_english_prompt_extracts_playbooks_and_ignores_code_fences():
    res = prompt_diet.analyze_system_prompt(
        MONOLITH_PROMPT_EN,
        manager_id="manager-ops",
        manager_name="Ops Assistant",
        max_soul_chars=800,
    )

    assert res["already_lean"] is False
    assert res["before_chars"] == len(MONOLITH_PROMPT_EN.strip())
    assert res["after_soul_chars"] == len(res["soul_prompt"])
    assert res["after_soul_chars"] <= 800
    assert res["saved_chars"] == res["before_chars"] - res["after_soul_chars"]
    assert res["saved_chars"] > 400
    assert res["saved_ratio"] == round(res["saved_chars"] / res["before_chars"], 4)
    assert res["estimated_tokens_saved_per_turn"] == max(0, round(res["saved_chars"] / 2.5))

    # Core identity, safety boundaries, and Playbook pointer remain in SOUL.
    assert "Operations Reliability Assistant" in res["soul_prompt"]
    assert "Safety & Boundaries" in res["soul_prompt"]
    assert "Playbooks" in res["soul_prompt"]

    # Exactly the two domain sections are extracted; fenced code headings are NOT split.
    slugs = [pb["slug"] for pb in res["playbooks"]]
    assert slugs == ["diet-incident-triage-workflow", "diet-pr-review-checklist"]
    for pb in res["playbooks"]:
        assert pb["slug"].startswith("diet-")
        assert len(pb["slug"]) <= 64
        assert pb_mod.normalize_slug(pb["slug"]) == pb["slug"]
        assert pb["action"] == "create"
        # Trigger keywords are deduplicated (case-insensitive).
        lowered = [kw.casefold() for kw in pb["trigger_keywords"]]
        assert len(lowered) == len(set(lowered))

    incident_pb = res["playbooks"][0]
    assert "# Not a top-level section heading" in incident_pb["sop_markdown"]
    assert "## Also inside fenced code" in incident_pb["sop_markdown"]
    assert "P0 alert" in incident_pb["trigger_keywords"]
    assert "prometheus" in incident_pb["trigger_keywords"]

    pr_pb = res["playbooks"][1]
    assert "pull request" in pr_pb["trigger_keywords"]
    assert "api_v1" in pr_pb["trigger_keywords"]


def test_analyze_monolith_chinese_prompt_produces_valid_slugs_and_zh_pointer():
    res = prompt_diet.analyze_system_prompt(
        MONOLITH_PROMPT_ZH,
        manager_id="manager-zh",
        manager_name="运维助手",
        max_soul_chars=600,
    )

    assert res["already_lean"] is False
    assert res["after_soul_chars"] <= 600
    assert "安全红线与沟通原则" in res["soul_prompt"]
    assert "按需加载的 Playbooks" in res["soul_prompt"]
    assert len(res["playbooks"]) == 2
    for pb in res["playbooks"]:
        assert pb["slug"].startswith("diet-")
        assert len(pb["slug"]) <= 64
        assert pb_mod.normalize_slug(pb["slug"]) == pb["slug"]

    titles = [pb["title"] for pb in res["playbooks"]]
    assert titles == ["告警排查与止损流程", "发布评审检查清单"]
    assert "P0 告警" in res["playbooks"][0]["trigger_keywords"]
    assert "oncall" in res["playbooks"][0]["trigger_keywords"]

    # Deterministic across repeated calls.
    res_again = prompt_diet.analyze_system_prompt(
        MONOLITH_PROMPT_ZH,
        manager_id="manager-zh",
        manager_name="运维助手",
        max_soul_chars=600,
    )
    assert res_again == res


@pytest.mark.parametrize("limit", [150, 260, 450, 800])
def test_analyze_strictly_respects_max_soul_chars_bound(limit: int):
    res = prompt_diet.analyze_system_prompt(
        MONOLITH_PROMPT_EN,
        manager_id="manager-ops",
        manager_name="Ops",
        max_soul_chars=limit,
    )
    assert len(res["soul_prompt"]) <= limit
    assert res["after_soul_chars"] == len(res["soul_prompt"])
    # Never ends with an orphan heading line.
    last_line = res["soul_prompt"].splitlines()[-1].strip()
    assert not last_line.startswith("#")


def test_analyze_already_lean_short_prompt_returns_no_changes():
    lean_prompt = (
        "You are a concise code reviewer.\n\n"
        "## Safety\n"
        "- Never merge pull requests without explicit approval."
    )
    res = prompt_diet.analyze_system_prompt(
        lean_prompt,
        manager_id="manager-lean",
        manager_name="Lean",
        max_soul_chars=800,
    )
    assert res["already_lean"] is True
    assert res["playbooks"] == []
    assert res["soul_prompt"] == lean_prompt
    assert res["saved_chars"] == 0
    assert res["saved_ratio"] == 0.0
    assert res["estimated_tokens_saved_per_turn"] == 0


def test_analyze_short_prompt_with_large_domain_section_still_extracts():
    short_with_large_domain = (
        "You are an ops helper.\n\n"
        "## Incident Runbook\n"
        + "1. Inspect **error_rate** spikes and collect `trace_id` from gateway logs.\n" * 6
    )
    assert len(short_with_large_domain) < 800
    res = prompt_diet.analyze_system_prompt(
        short_with_large_domain,
        manager_id="manager-ops",
        manager_name="Ops",
        max_soul_chars=800,
    )
    assert res["already_lean"] is False
    assert len(res["playbooks"]) == 1
    assert res["playbooks"][0]["slug"] == "diet-incident-runbook"
    assert res["saved_chars"] > 0


def test_analyze_unstructured_monolith_without_headings_falls_back_cleanly():
    prose = "\n\n".join(
        [
            "You are a dedicated release coordinator responsible for safe rollouts.",
            "Always verify **canary health** and `service_slo` before advancing traffic. " * 12,
            "When rollback triggers fire, execute `revert_deploy` and post an incident note. " * 12,
        ]
    )
    res = prompt_diet.analyze_system_prompt(
        prose,
        manager_id="manager-prose",
        manager_name="Release",
        max_soul_chars=400,
    )
    assert res["already_lean"] is False
    assert len(res["soul_prompt"]) <= 400
    assert len(res["playbooks"]) == 1
    assert res["playbooks"][0]["slug"] == "diet-detailed-procedures"
    assert "canary health" in res["playbooks"][0]["sop_markdown"]


def test_analyze_classifies_existing_playbooks_as_unchanged_or_update():
    first = prompt_diet.analyze_system_prompt(
        MONOLITH_PROMPT_EN,
        manager_id="manager-ops",
        manager_name="Ops",
        max_soul_chars=800,
    )
    existing = [
        {
            "slug": first["playbooks"][0]["slug"],
            "title": first["playbooks"][0]["title"],
            "trigger_keywords": list(first["playbooks"][0]["trigger_keywords"]),
            "sop_markdown": first["playbooks"][0]["sop_markdown"],
            "required_tools": [],
            "stakes_level": "medium",
            "enabled": True,
        },
        {
            "slug": first["playbooks"][1]["slug"],
            "title": "Old PR Title",
            "trigger_keywords": ["old"],
            "sop_markdown": "Old body",
            "required_tools": [],
            "stakes_level": "medium",
            "enabled": True,
        },
    ]
    second = prompt_diet.analyze_system_prompt(
        MONOLITH_PROMPT_EN,
        manager_id="manager-ops",
        manager_name="Ops",
        max_soul_chars=800,
        existing_playbooks=existing,
    )
    actions = {pb["slug"]: pb["action"] for pb in second["playbooks"]}
    assert actions[first["playbooks"][0]["slug"]] == "unchanged"
    assert actions[first["playbooks"][1]["slug"]] == "update"


# --- Transactional Preview, Dry-Run, Apply, Snapshots, and Rollback Tests ---


def test_apply_dry_run_default_guarantees_strict_zero_writes(monkeypatch: pytest.MonkeyPatch):
    db = _InMemoryPromptDietDB(managers=[_manager_row()])
    _patch_db(monkeypatch, db)
    fleet = SimpleNamespace(apply=AsyncMock())

    res = asyncio.run(prompt_diet.apply_prompt_diet("manager-ops", fleet=fleet))

    assert res["dry_run"] is True
    assert res["applied"] is False
    assert res["changed"] is True
    assert res["snapshot_id"] is None
    assert len(res["playbooks"]) == 2
    assert db.write_log == []
    assert db.lock_calls == 0
    assert db.playbooks == {}
    assert db.settings == {}
    assert db.managers["manager-ops"]["system_prompt"] == MONOLITH_PROMPT_EN
    fleet.apply.assert_not_awaited()


def test_apply_stores_snapshot_updates_db_is_idempotent_and_refreshes_fleet(monkeypatch: pytest.MonkeyPatch):
    db = _InMemoryPromptDietDB(managers=[_manager_row()])
    _patch_db(monkeypatch, db)
    fleet = SimpleNamespace(apply=AsyncMock())

    applied = asyncio.run(prompt_diet.apply_prompt_diet("manager-ops", dry_run=False, fleet=fleet))

    assert applied["dry_run"] is False
    assert applied["applied"] is True
    assert applied["changed"] is True
    assert applied["snapshot_id"] is not None
    assert applied["snapshot_id"].startswith("pd-")
    assert db.lock_calls == 1
    assert db.managers["manager-ops"]["system_prompt"] == applied["soul_prompt"]
    assert len(db.managers["manager-ops"]["system_prompt"]) <= 800
    assert set(db.playbooks) == {
        ("manager-ops", "diet-incident-triage-workflow"),
        ("manager-ops", "diet-pr-review-checklist"),
    }
    fleet.apply.assert_awaited_once_with("manager-ops")

    # Verify stored snapshot payload structure in system_settings.
    setting_key = prompt_diet.snapshot_setting_key("manager-ops")
    raw_snaps = json.loads(db.settings[setting_key])
    assert len(raw_snaps) == 1
    assert raw_snaps[0]["snapshot_id"] == applied["snapshot_id"]
    assert raw_snaps[0]["previous_system_prompt"] == MONOLITH_PROMPT_EN
    assert raw_snaps[0]["previous_playbooks"] == []

    # Second apply without overrides is a clean idempotent no-op.
    writes_after_first = len(db.write_log)
    second = asyncio.run(prompt_diet.apply_prompt_diet("manager-ops", dry_run=False, fleet=fleet))
    assert second["already_lean"] is True
    assert second["changed"] is False
    assert second["applied"] is False
    assert second["snapshot_id"] is None
    assert len(db.write_log) == writes_after_first
    assert fleet.apply.await_count == 1


def test_apply_accepts_edited_overrides_and_is_idempotent_on_repeat(monkeypatch: pytest.MonkeyPatch):
    db = _InMemoryPromptDietDB(managers=[_manager_row()])
    _patch_db(monkeypatch, db)
    fleet = SimpleNamespace(apply=AsyncMock())

    custom_soul = "You are a sharp Ops Assistant.\nKeep every answer verified."
    custom_playbooks = [
        {
            "slug": "diet-custom-triage",
            "title": "Custom Triage",
            "trigger_keywords": ["alert", "5xx"],
            "sop_markdown": "1. Check error budget.\n2. Escalate if burning fast.",
            "stakes_level": "low",
        }
    ]
    res1 = asyncio.run(
        prompt_diet.apply_prompt_diet(
            "manager-ops",
            dry_run=False,
            soul_prompt=custom_soul,
            playbooks=custom_playbooks,
            fleet=fleet,
        )
    )
    assert res1["applied"] is True
    assert res1["soul_prompt"] == custom_soul
    assert db.managers["manager-ops"]["system_prompt"] == custom_soul
    assert ("manager-ops", "diet-custom-triage") in db.playbooks
    assert db.playbooks[("manager-ops", "diet-custom-triage")]["stakes_level"] == "low"

    # Repeating the exact same override produces zero new writes or snapshots.
    writes = len(db.write_log)
    res2 = asyncio.run(
        prompt_diet.apply_prompt_diet(
            "manager-ops",
            dry_run=False,
            soul_prompt=custom_soul,
            playbooks=custom_playbooks,
            fleet=fleet,
        )
    )
    assert res2["changed"] is False
    assert res2["applied"] is False
    assert res2["snapshot_id"] is None
    assert res2["playbooks"][0]["action"] == "unchanged"
    assert len(db.write_log) == writes


def test_snapshot_list_enforces_five_snapshot_cap(monkeypatch: pytest.MonkeyPatch):
    db = _InMemoryPromptDietDB(managers=[_manager_row()])
    _patch_db(monkeypatch, db)

    created_ids: list[str] = []
    for i in range(7):
        res = asyncio.run(
            prompt_diet.apply_prompt_diet(
                "manager-ops",
                dry_run=False,
                soul_prompt=f"Concise SOUL revision {i}.",
                playbooks=[],
            )
        )
        assert res["applied"] is True
        assert res["snapshot_id"] is not None
        created_ids.append(res["snapshot_id"])

    listing = asyncio.run(prompt_diet.list_prompt_diet_snapshots("manager-ops"))
    assert listing["manager_id"] == "manager-ops"
    assert len(listing["snapshots"]) == 5
    # Newest 5 snapshots are retained in newest-first order.
    assert [snap["snapshot_id"] for snap in listing["snapshots"]] == list(reversed(created_ids[-5:]))


def test_rollback_atomically_restores_exact_prompt_and_playbooks(monkeypatch: pytest.MonkeyPatch):
    existing_pb = {
        "playbook_id": "pb-orig-1",
        "manager_id": "manager-ops",
        "slug": "existing-ops-sop",
        "title": "Existing Ops SOP",
        "trigger_keywords": ["ops", "oncall"],
        "sop_markdown": "Original SOP body.",
        "required_tools": ["read_logs"],
        "stakes_level": "low",
        "enabled": True,
        "version": 3,
        "updated_at": "2026-12-15T10:00:00+00:00",
    }
    db = _InMemoryPromptDietDB(managers=[_manager_row()], playbooks=[existing_pb])
    _patch_db(monkeypatch, db)
    fleet = SimpleNamespace(apply=AsyncMock())

    # Apply diet which shortens prompt, creates two new playbooks, and modifies the existing one.
    applied = asyncio.run(
        prompt_diet.apply_prompt_diet(
            "manager-ops",
            dry_run=False,
            soul_prompt="Lean SOUL only.",
            playbooks=[
                {
                    "slug": "existing-ops-sop",
                    "title": "Mutated Ops SOP",
                    "trigger_keywords": ["mutated"],
                    "sop_markdown": "Mutated body.",
                    "required_tools": [],
                    "stakes_level": "high",
                    "enabled": False,
                },
                {
                    "slug": "diet-brand-new",
                    "title": "Brand New",
                    "trigger_keywords": ["new"],
                    "sop_markdown": "New SOP.",
                },
            ],
            fleet=fleet,
        )
    )
    snap_id = applied["snapshot_id"]
    assert snap_id is not None
    assert db.managers["manager-ops"]["system_prompt"] == "Lean SOUL only."
    assert set(db.playbooks) == {
        ("manager-ops", "existing-ops-sop"),
        ("manager-ops", "diet-brand-new"),
    }

    # Roll back to snap_id.
    rolled = asyncio.run(prompt_diet.rollback_prompt_diet("manager-ops", snap_id, fleet=fleet))
    assert rolled == {
        "manager_id": "manager-ops",
        "snapshot_id": snap_id,
        "restored": True,
        "restored_system_prompt_chars": len(MONOLITH_PROMPT_EN),
        "restored_playbooks": ["existing-ops-sop"],
        "deleted_playbooks": ["diet-brand-new"],
    }
    assert db.managers["manager-ops"]["system_prompt"] == MONOLITH_PROMPT_EN
    assert set(db.playbooks) == {("manager-ops", "existing-ops-sop")}
    restored_pb = db.playbooks[("manager-ops", "existing-ops-sop")]
    assert restored_pb["title"] == "Existing Ops SOP"
    assert restored_pb["trigger_keywords"] == ["ops", "oncall"]
    assert restored_pb["sop_markdown"] == "Original SOP body."
    assert restored_pb["required_tools"] == ["read_logs"]
    assert restored_pb["stakes_level"] == "low"
    assert restored_pb["enabled"] is True
    assert fleet.apply.await_count == 2


# --- V1 API Contract, Validation, Authorization & 404 Tests ---


def test_v1_operations_contract_and_read_only_mobile_denial(monkeypatch: pytest.MonkeyPatch):
    db = _InMemoryPromptDietDB(managers=[_manager_row()])
    _patch_db(monkeypatch, db)
    server = SimpleNamespace(_managers=SimpleNamespace(apply=AsyncMock()))

    expected_ops = {
        "prompt_diet.preview": ("/api/v1/prompt_diet/preview", "read"),
        "prompt_diet.apply": ("/api/v1/prompt_diet/apply", "write"),
        "prompt_diet.snapshots": ("/api/v1/prompt_diet/snapshots", "read"),
        "prompt_diet.rollback": ("/api/v1/prompt_diet/rollback", "write"),
    }
    for op_id, (path, risk) in expected_ops.items():
        op = api_v1.find("POST", path)
        assert op is not None
        assert op.operation_id == op_id
        assert op.operator_only is True
        assert op.risk == risk
        assert op.level is ActionLevel.INSIDE
        assert op.description.startswith(op.summary.rstrip("…"))

    assert "prompt_diet.apply" in mobile_auth._READ_ONLY_DENIED_OPS
    assert "prompt_diet.rollback" in mobile_auth._READ_ONLY_DENIED_OPS

    # Validate end-to-end V1 responses against their published OpenAPI result schemas.
    op_preview = api_v1.find("POST", "/api/v1/prompt_diet/preview")
    preview_res = asyncio.run(
        pd_domain.run(server, op_preview, {"manager_id": "manager-ops"}, api_v1.OPERATOR, {})
    )
    assert api_v1.validate_arguments(op_preview.result, preview_res) == preview_res

    op_apply = api_v1.find("POST", "/api/v1/prompt_diet/apply")
    apply_res = asyncio.run(
        pd_domain.run(
            server, op_apply, {"manager_id": "manager-ops", "dry_run": False}, api_v1.OPERATOR, {}
        )
    )
    assert api_v1.validate_arguments(op_apply.result, apply_res) == apply_res
    assert apply_res["applied"] is True

    op_snaps = api_v1.find("POST", "/api/v1/prompt_diet/snapshots")
    snaps_res = asyncio.run(
        pd_domain.run(server, op_snaps, {"manager_id": "manager-ops"}, api_v1.OPERATOR, {})
    )
    assert api_v1.validate_arguments(op_snaps.result, snaps_res) == snaps_res
    assert len(snaps_res["snapshots"]) == 1

    op_rollback = api_v1.find("POST", "/api/v1/prompt_diet/rollback")
    rollback_res = asyncio.run(
        pd_domain.run(
            server,
            op_rollback,
            {"manager_id": "manager-ops", "snapshot_id": apply_res["snapshot_id"]},
            api_v1.OPERATOR,
            {},
        )
    )
    assert api_v1.validate_arguments(op_rollback.result, rollback_res) == rollback_res
    assert rollback_res["restored"] is True


def test_v1_unknown_manager_and_snapshot_return_404_not_found(monkeypatch: pytest.MonkeyPatch):
    db = _InMemoryPromptDietDB(managers=[_manager_row()])
    _patch_db(monkeypatch, db)
    server = SimpleNamespace(_managers=None)

    for path, payload in (
        ("/api/v1/prompt_diet/preview", {"manager_id": "manager-missing"}),
        ("/api/v1/prompt_diet/apply", {"manager_id": "manager-missing", "dry_run": True}),
        ("/api/v1/prompt_diet/snapshots", {"manager_id": "manager-missing"}),
        ("/api/v1/prompt_diet/rollback", {"manager_id": "manager-missing", "snapshot_id": "pd-123"}),
        ("/api/v1/prompt_diet/rollback", {"manager_id": "manager-ops", "snapshot_id": "pd-nope"}),
    ):
        op = api_v1.find("POST", path)
        with pytest.raises(PublicOpError) as exc_info:
            asyncio.run(pd_domain.run(server, op, payload, api_v1.OPERATOR, {}))
        assert exc_info.value.code is ErrorCode.NOT_FOUND
        assert api_v1.STATUS[exc_info.value.code] == "404 Not Found"


def test_v1_invalid_overrides_return_invalid_error(monkeypatch: pytest.MonkeyPatch):
    db = _InMemoryPromptDietDB(managers=[_manager_row()])
    _patch_db(monkeypatch, db)
    server = SimpleNamespace(_managers=None)
    op_apply = api_v1.find("POST", "/api/v1/prompt_diet/apply")

    for bad_payload in (
        {"manager_id": "manager-ops", "soul_prompt": "   "},
        {
            "manager_id": "manager-ops",
            "playbooks": [
                {"slug": "Bad Slug!!", "title": "Oops", "sop_markdown": "body"},
            ],
        },
        {
            "manager_id": "manager-ops",
            "playbooks": [
                {"slug": "diet-dup", "title": "A", "sop_markdown": "1"},
                {"slug": "diet-dup", "title": "B", "sop_markdown": "2"},
            ],
        },
    ):
        with pytest.raises(PublicOpError) as exc_info:
            asyncio.run(pd_domain.run(server, op_apply, bad_payload, api_v1.OPERATOR, {}))
        assert exc_info.value.code is ErrorCode.INVALID
