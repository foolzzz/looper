"""Tests for Multi-Model Brainstorm Room (migration 2740, engine, v1 API & security boundaries)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from looper.agents import api_v1, brainstorm, mobile_auth, model_call, profile_registry, projects
from looper.agents.action_levels import ActionLevel
from looper.agents.agent_settings import AgentType
from looper.agents.ops import ErrorCode, OpError
from looper.agents.v1_domains import brainstorm as v1_brainstorm
from looper.db import brainstorm_rooms as db_rooms
from looper.db import migrations
from looper.db import projects as db_projects
from looper.db.migrations import brainstorm_rooms as migration_2740

ROOT = Path(__file__).resolve().parents[1]


class _InMemoryBrainstormStore:
    """In-memory replacement for ``looper.db.brainstorm_rooms`` so engine tests stay deterministic."""

    VALID_ROOM_STATUSES = db_rooms.VALID_ROOM_STATUSES
    VALID_AUTHOR_KINDS = db_rooms.VALID_AUTHOR_KINDS
    VALID_MESSAGE_STATUSES = db_rooms.VALID_MESSAGE_STATUSES

    def __init__(self) -> None:
        self.rooms: dict[str, dict[str, Any]] = {}
        self.messages: list[dict[str, Any]] = []
        self._room_seq = 0
        self._msg_seq = 0

    async def create_room(
        self,
        *,
        title: str,
        topic: str,
        seats: list[dict[str, Any]],
        project_id: str | None = None,
        moderator_profile_id: str | None = None,
        max_hops: int = 2,
        budget_cap_usd: float = 2.0,
        status: str = "draft",
        room_id: str | None = None,
        pool=None,
    ) -> dict[str, Any]:
        self._room_seq += 1
        rid = room_id or f"bsr-{self._room_seq:012d}"
        now = datetime.now(timezone.utc).isoformat()
        row = {
            "room_id": rid,
            "title": title,
            "topic": topic,
            "project_id": project_id,
            "status": status,
            "seats": [dict(s) for s in seats],
            "moderator_profile_id": moderator_profile_id,
            "max_hops": int(max_hops),
            "budget_cap_usd": round(float(budget_cap_usd), 6),
            "spent_usd": 0.0,
            "consensus_markdown": "",
            "converted_task_id": None,
            "created_at": now,
            "updated_at": now,
        }
        self.rooms[rid] = row
        return dict(row)

    async def get_room(self, room_id: str, *, pool=None) -> dict[str, Any] | None:
        row = self.rooms.get(room_id)
        return dict(row) if row is not None else None

    async def list_rooms(
        self,
        *,
        project_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
        pool=None,
    ) -> list[dict[str, Any]]:
        rows = list(self.rooms.values())
        if project_id is not None:
            rows = [r for r in rows if r["project_id"] == project_id]
        if status is not None:
            rows = [r for r in rows if r["status"] == status]
        rows.sort(key=lambda r: (r["updated_at"], r["room_id"]), reverse=True)
        return [dict(r) for r in rows[:limit]]

    async def update_room(
        self,
        room_id: str,
        *,
        status: Any = db_rooms._UNSET,
        spent_usd_delta: float | None = None,
        consensus_markdown: Any = db_rooms._UNSET,
        converted_task_id: Any = db_rooms._UNSET,
        moderator_profile_id: Any = db_rooms._UNSET,
        pool=None,
    ) -> dict[str, Any] | None:
        row = self.rooms.get(room_id)
        if row is None:
            return None
        if status is not db_rooms._UNSET:
            row["status"] = status
        if spent_usd_delta is not None:
            row["spent_usd"] = round(row["spent_usd"] + max(0.0, float(spent_usd_delta)), 6)
        if consensus_markdown is not db_rooms._UNSET:
            row["consensus_markdown"] = str(consensus_markdown)
        if converted_task_id is not db_rooms._UNSET:
            row["converted_task_id"] = converted_task_id
        if moderator_profile_id is not db_rooms._UNSET:
            row["moderator_profile_id"] = moderator_profile_id
        row["updated_at"] = datetime.now(timezone.utc).isoformat()
        return dict(row)

    async def add_message(
        self,
        *,
        room_id: str,
        round_no: int,
        author_kind: str,
        content: str,
        seat_id: str | None = None,
        profile_id: str | None = None,
        hop: int = 0,
        blind: bool = False,
        cost_usd: float = 0.0,
        record_id: int | None = None,
        status: str = "completed",
        message_id: str | None = None,
        pool=None,
    ) -> dict[str, Any]:
        self._msg_seq += 1
        mid = message_id or f"bsm-{self._msg_seq:012d}"
        row = {
            "message_id": mid,
            "room_id": room_id,
            "round_no": int(round_no),
            "author_kind": author_kind,
            "seat_id": seat_id,
            "profile_id": profile_id,
            "hop": int(hop),
            "blind": bool(blind),
            "content": content,
            "cost_usd": round(max(0.0, float(cost_usd)), 6),
            "record_id": record_id,
            "status": status,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        self.messages.append(row)
        return dict(row)

    async def list_messages(
        self,
        room_id: str,
        *,
        round_no: int | None = None,
        author_kind: str | None = None,
        pool=None,
    ) -> list[dict[str, Any]]:
        rows = [m for m in self.messages if m["room_id"] == room_id]
        if round_no is not None:
            rows = [m for m in rows if m["round_no"] == int(round_no)]
        if author_kind is not None:
            rows = [m for m in rows if m["author_kind"] == author_kind]
        return [dict(m) for m in rows]


@pytest.fixture
def mem_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    store = _InMemoryBrainstormStore()
    monkeypatch.setattr(brainstorm, "db_rooms", store)

    valid_profiles = {"prof-alpha", "prof-beta", "prof-gamma", "prof-delta", "prof-mod", "prof-mgr-default"}

    async def fake_check_selection(pid: str, roles, *, pool=None):
        if pid not in valid_profiles:
            raise profile_registry.RegistryError(f"no Agent Profile {pid!r}")
        return SimpleNamespace(id=pid, name=f"Profile {pid}")

    monkeypatch.setattr(profile_registry, "check_selection", fake_check_selection)

    work_dir = tmp_path / "sample-project"
    work_dir.mkdir(parents=True, exist_ok=True)
    fake_projects = {
        "proj-1": {"id": "proj-1", "name": "Sample Project", "work_dir": str(work_dir)},
    }

    async def fake_get_project(project_id: str, *, pool=None):
        return fake_projects.get(project_id)

    monkeypatch.setattr(db_projects, "get_project", fake_get_project)

    async def fake_default_mod() -> str:
        return "prof-mgr-default"

    monkeypatch.setattr(brainstorm, "_default_moderator_profile_id", fake_default_mod)

    return SimpleNamespace(store=store, work_dir=work_dir, projects=fake_projects)


# --- Migration & DB Purity ---


def test_migration_2740_discovered_and_idempotent():
    discovered = migrations.discover()
    by_name = {m.name: m for m in discovered}
    assert "brainstorm_rooms" in by_name
    mig = by_name["brainstorm_rooms"]
    assert (mig.order, mig.pending_order) == (2740, 2740)
    assert "CREATE TABLE IF NOT EXISTS brainstorm_rooms" in mig.fresh_ddl
    assert "CREATE TABLE IF NOT EXISTS brainstorm_messages" in mig.fresh_ddl
    assert "DROP TABLE IF EXISTS brainstorm_messages" in mig.rollback_ddl
    assert "DROP TABLE IF EXISTS brainstorm_rooms" in mig.rollback_ddl

    class _FakeConn:
        def __init__(self) -> None:
            self.tables: set[str] = set()
            self.markers: set[str] = set()

        async def fetchval(self, query: str, arg: str):
            if "schema_migrations" in query:
                return arg in self.markers
            if "to_regclass" in query:
                return arg in self.tables
            raise AssertionError(query)

        async def execute(self, sql: str, *args):
            if "CREATE TABLE IF NOT EXISTS brainstorm_rooms" in sql:
                self.tables.add("brainstorm_rooms")
            if "CREATE TABLE IF NOT EXISTS brainstorm_messages" in sql:
                self.tables.add("brainstorm_messages")
            if "INSERT INTO schema_migrations" in sql:
                self.markers.add(args[0])

    conn = _FakeConn()
    assert asyncio.run(migration_2740.pending(conn)) is True
    assert asyncio.run(migration_2740.apply(conn, sql="", state="")) is True
    assert conn.tables == {"brainstorm_rooms", "brainstorm_messages"}
    assert "brainstorm_rooms" in conn.markers
    assert asyncio.run(migration_2740.pending(conn)) is False
    assert asyncio.run(migration_2740.apply(conn, sql="", state="")) is False


def test_db_brainstorm_modules_never_reference_agents():
    for rel in (
        "looper/db/brainstorm_rooms.py",
        "looper/db/migrations/brainstorm_rooms.py",
    ):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "looper.agents" not in text, rel


# --- Validation & Room Creation ---


def test_create_room_validation_boundaries(mem_env):
    seats_2 = [
        {"seat_id": "arch", "label": "架构权衡", "profile_id": "prof-alpha", "lens": "Architecture"},
        {"seat_id": "risk", "label": "风险对抗", "profile_id": "prof-beta", "lens": "Risk"},
    ]

    # Too few seats
    with pytest.raises(OpError) as exc:
        asyncio.run(brainstorm.create_room(title="T", topic="Topic", seats=seats_2[:1]))
    assert exc.value.code is ErrorCode.INVALID

    # Too many seats
    seats_5 = [{"seat_id": f"s{i}", "label": f"S{i}", "profile_id": "prof-alpha"} for i in range(5)]
    with pytest.raises(OpError) as exc:
        asyncio.run(brainstorm.create_room(title="T", topic="Topic", seats=seats_5))
    assert exc.value.code is ErrorCode.INVALID

    # Duplicate seat_id
    with pytest.raises(OpError, match="duplicate seat_id"):
        asyncio.run(brainstorm.create_room(
            title="T",
            topic="Topic",
            seats=[
                {"seat_id": "arch", "label": "A", "profile_id": "prof-alpha"},
                {"seat_id": "ARCH", "label": "B", "profile_id": "prof-beta"},
            ],
        ))

    # Unknown profile_id
    with pytest.raises(OpError, match="profile_id"):
        asyncio.run(brainstorm.create_room(
            title="T",
            topic="Topic",
            seats=[
                {"seat_id": "a", "label": "A", "profile_id": "prof-alpha"},
                {"seat_id": "b", "label": "B", "profile_id": "prof-nonexistent"},
            ],
        ))

    # Invalid max_hops & budget_cap_usd
    with pytest.raises(OpError, match="max_hops"):
        asyncio.run(brainstorm.create_room(title="T", topic="Topic", seats=seats_2, max_hops=3))
    with pytest.raises(OpError, match="budget_cap_usd"):
        asyncio.run(brainstorm.create_room(title="T", topic="Topic", seats=seats_2, budget_cap_usd=0.01))
    with pytest.raises(OpError, match="budget_cap_usd"):
        asyncio.run(brainstorm.create_room(title="T", topic="Topic", seats=seats_2, budget_cap_usd=100.0))

    # Unknown project_id
    with pytest.raises(OpError) as exc:
        asyncio.run(brainstorm.create_room(title="T", topic="Topic", seats=seats_2, project_id="proj-missing"))
    assert exc.value.code is ErrorCode.NOT_FOUND

    # Happy path
    created = asyncio.run(brainstorm.create_room(
        title="Cache Invalidation Strategy",
        topic="Evaluate write-through vs event-driven invalidation under 50k QPS.",
        project_id="proj-1",
        seats=seats_2,
        max_hops=2,
        budget_cap_usd=2.0,
    ))
    assert created["room"]["status"] == "draft"
    assert created["remaining_budget_usd"] == 2.0
    assert created["current_hop"] == 0


# --- Blind Parallel Round 1, Cross-Critique, @mention Follow-up & Synthesis ---


def test_full_brainstorm_lifecycle_blind_critique_ask_and_synthesis(mem_env):
    created = asyncio.run(brainstorm.create_room(
        title="Idempotent Queue Design",
        topic="Design a deduplicated async event consumer with strict P99 < 50ms.",
        project_id="proj-1",
        seats=[
            {"seat_id": "arch", "label": "架构权衡", "profile_id": "prof-alpha", "lens": "LENS_ALPHA_ONLY"},
            {"seat_id": "perf", "label": "性能成本", "profile_id": "prof-beta", "lens": "LENS_BETA_ONLY"},
            {"seat_id": "risk", "label": "风险对抗", "profile_id": "prof-gamma", "lens": "LENS_GAMMA_ONLY"},
        ],
        max_hops=2,
        budget_cap_usd=2.0,
    ))
    room_id = created["room"]["room_id"]

    # Round 2 before Round 1 is refused
    with pytest.raises(OpError, match="run_round1"):
        asyncio.run(brainstorm.run_critique(room_id))

    # Round 1: verify parallel execution and strict blind isolation
    round1_prompts: dict[str, str] = {}
    active_calls = 0
    max_parallel = 0

    async def round1_runner(req: brainstorm.TurnRequest) -> brainstorm.TurnResult:
        nonlocal active_calls, max_parallel
        active_calls += 1
        max_parallel = max(max_parallel, active_calls)
        await asyncio.sleep(0.02)
        active_calls -= 1
        assert req.blind is True
        assert req.round_no == 1
        assert req.seat_id is not None
        round1_prompts[req.seat_id] = req.prompt
        return brainstorm.TurnResult(
            content=f"PROPOSAL_FROM_{req.seat_id}: use partitioned dedupe table.",
            cost_usd=0.15,
            record_id=100 + len(round1_prompts),
            status="completed",
            profile_id=req.profile_id,
        )

    r1 = asyncio.run(brainstorm.run_round1(room_id, turn_runner=round1_runner))
    assert max_parallel >= 2, "Round 1 seats must execute concurrently"
    assert r1["room"]["status"] == "round1_ready"
    assert r1["room"]["spent_usd"] == pytest.approx(0.45)
    assert len(r1["new_messages"]) == 3
    assert all(m["blind"] is True and m["round_no"] == 1 for m in r1["new_messages"])

    # Blind isolation: each seat saw ONLY its own lens and NEVER sibling lenses or proposals
    assert "LENS_ALPHA_ONLY" in round1_prompts["arch"]
    assert "LENS_BETA_ONLY" not in round1_prompts["arch"]
    assert "PROPOSAL_FROM_perf" not in round1_prompts["arch"]
    assert "LENS_BETA_ONLY" in round1_prompts["perf"]
    assert "LENS_ALPHA_ONLY" not in round1_prompts["perf"]

    # Round 2 Cross-Critique: every seat sees ALL Round 1 proposals
    critique_prompts: dict[str, str] = {}

    async def critique_runner(req: brainstorm.TurnRequest) -> brainstorm.TurnResult:
        assert req.blind is False
        assert req.round_no == 2
        assert req.seat_id is not None
        critique_prompts[req.seat_id] = req.prompt
        return brainstorm.TurnResult(
            content=f"CRITIQUE_FROM_{req.seat_id}: watch hot partition skew.",
            cost_usd=0.10,
            record_id=200 + len(critique_prompts),
            status="completed",
            profile_id=req.profile_id,
        )

    r2 = asyncio.run(brainstorm.run_critique(room_id, turn_runner=critique_runner))
    assert r2["room"]["status"] == "critiqued"
    assert r2["room"]["spent_usd"] == pytest.approx(0.75)
    for sid in ("arch", "perf", "risk"):
        assert "PROPOSAL_FROM_arch" in critique_prompts[sid]
        assert "PROPOSAL_FROM_perf" in critique_prompts[sid]
        assert "PROPOSAL_FROM_risk" in critique_prompts[sid]

    # Targeted @seat follow-up (Hop 1): only @perf runs
    hop1_seats: list[str] = []

    async def ask_runner(req: brainstorm.TurnRequest) -> brainstorm.TurnResult:
        assert req.seat_id is not None
        hop1_seats.append(req.seat_id)
        return brainstorm.TurnResult(
            content=f"FOLLOWUP_FROM_{req.seat_id}: shard key by tenant+event_id.",
            cost_usd=0.08,
            record_id=300 + len(hop1_seats),
            status="completed",
            profile_id=req.profile_id,
        )

    a1 = asyncio.run(brainstorm.ask_room(room_id, "@perf how do we avoid hot keys?", turn_runner=ask_runner))
    assert a1["targeted_seat_ids"] == ["perf"]
    assert hop1_seats == ["perf"]
    assert a1["hop"] == 1
    assert a1["current_hop"] == 1
    assert a1["room"]["status"] == "discussing"

    # Hop 2: @all targets all 3 seats
    hop2_seats: list[str] = []

    async def ask_all_runner(req: brainstorm.TurnRequest) -> brainstorm.TurnResult:
        assert req.seat_id is not None
        hop2_seats.append(req.seat_id)
        return brainstorm.TurnResult(
            content=f"ALL_REPLY_{req.seat_id}: agreed on bounded TTL.",
            cost_usd=0.05,
            record_id=400 + len(hop2_seats),
            status="completed",
            profile_id=req.profile_id,
        )

    a2 = asyncio.run(brainstorm.ask_room(room_id, "@all confirm TTL window", turn_runner=ask_all_runner))
    assert set(a2["targeted_seat_ids"]) == {"arch", "perf", "risk"}
    assert a2["hop"] == 2

    # Hop 3 exceeds max_hops=2 -> clear hop_limit_reached error
    with pytest.raises(OpError) as hop_err:
        asyncio.run(brainstorm.ask_room(room_id, "@arch one more question", turn_runner=ask_runner))
    assert hop_err.value.code is ErrorCode.CONFLICT
    assert "hop_limit_reached" in str(hop_err.value)
    assert hop_err.value.details.get("reason") == "hop_limit_reached"

    # Moderator Synthesis (moderator_profile_id was None -> falls back to default manager profile)
    synth_captured: list[brainstorm.TurnRequest] = []

    async def synth_runner(req: brainstorm.TurnRequest) -> brainstorm.TurnResult:
        synth_captured.append(req)
        return brainstorm.TurnResult(
            content=(
                "## 共识结论\n\n采用分片幂等表 + 有界 TTL。\n\n"
                "## 核心分歧与取舍\n\n热分片打散 vs 查询局部性。\n\n"
                "## 推荐方案\n\n按 tenant+event_id 哈希分片并设 24h TTL。\n\n"
                "## 风险与验收项\n\n压测 50k QPS 验证 P99 < 50ms。"
            ),
            cost_usd=0.12,
            record_id=501,
            status="completed",
            profile_id=req.profile_id,
        )

    syn = asyncio.run(brainstorm.synthesize(room_id, turn_runner=synth_runner))
    assert len(synth_captured) == 1
    assert synth_captured[0].role_kind == "moderator"
    assert synth_captured[0].profile_id == "prof-mgr-default"
    assert syn["room"]["status"] == "completed"
    assert "## 共识结论" in syn["consensus_markdown"]
    assert "## 核心分歧与取舍" in syn["consensus_markdown"]
    assert "## 推荐方案" in syn["consensus_markdown"]
    assert "## 风险与验收项" in syn["consensus_markdown"]


def test_budget_cap_blocks_subsequent_turns(mem_env):
    created = asyncio.run(brainstorm.create_room(
        title="Tight Budget",
        topic="Test budget cap enforcement.",
        seats=[
            {"seat_id": "a", "label": "A", "profile_id": "prof-alpha"},
            {"seat_id": "b", "label": "B", "profile_id": "prof-beta"},
        ],
        budget_cap_usd=0.20,
    ))
    room_id = created["room"]["room_id"]

    async def expensive_runner(req: brainstorm.TurnRequest) -> brainstorm.TurnResult:
        return brainstorm.TurnResult(content="done", cost_usd=0.15, status="completed", profile_id=req.profile_id)

    r1 = asyncio.run(brainstorm.run_round1(room_id, turn_runner=expensive_runner))
    assert r1["room"]["spent_usd"] == pytest.approx(0.30)
    assert r1["remaining_budget_usd"] == 0.0

    with pytest.raises(OpError) as exc:
        asyncio.run(brainstorm.run_critique(room_id, turn_runner=expensive_runner))
    assert exc.value.code is ErrorCode.CONFLICT
    assert exc.value.details.get("reason") == "budget_exceeded"

    with pytest.raises(OpError) as exc:
        asyncio.run(brainstorm.ask_room(room_id, "@a follow up", turn_runner=expensive_runner))
    assert exc.value.details.get("reason") == "budget_exceeded"

    with pytest.raises(OpError) as exc:
        asyncio.run(brainstorm.synthesize(room_id, turn_runner=expensive_runner))
    assert exc.value.details.get("reason") == "budget_exceeded"


# --- ERD Export Confinement & Task Conversion ---


def test_export_erd_writes_atomically_and_rejects_traversal_and_symlinks(mem_env, tmp_path: Path):
    created = asyncio.run(brainstorm.create_room(
        title="Auth Gateway ERD",
        topic="Design token validation.",
        project_id="proj-1",
        seats=[
            {"seat_id": "a", "label": "A", "profile_id": "prof-alpha"},
            {"seat_id": "b", "label": "B", "profile_id": "prof-beta"},
        ],
    ))
    room_id = created["room"]["room_id"]
    asyncio.run(mem_env.store.update_room(room_id, consensus_markdown="## 共识结论\n\nAdopt JWT verification."))

    # Normal export writes under <work_dir>/docs/<safe_slug>.md
    exported = asyncio.run(brainstorm.export_erd(room_id, filename="auth-gateway-erd.md"))
    saved = Path(exported["saved_path"])
    assert saved.exists()
    assert saved.parent == (mem_env.work_dir / "docs").resolve()
    assert "Adopt JWT verification." in saved.read_text(encoding="utf-8")

    # Reject traversal, absolute paths, separators, hidden files
    for bad in ("../escape.md", "/etc/passwd", "sub/nested.md", "..", ".hidden.md", "foo\\bar.md"):
        with pytest.raises(OpError) as exc:
            asyncio.run(brainstorm.export_erd(room_id, filename=bad))
        assert exc.value.code is ErrorCode.INVALID, bad

    # Reject symlink target file inside docs/
    outside = tmp_path / "outside.md"
    outside.write_text("original", encoding="utf-8")
    link_target = mem_env.work_dir / "docs" / "symlinked.md"
    link_target.symlink_to(outside)
    with pytest.raises(OpError, match="symlink"):
        asyncio.run(brainstorm.export_erd(room_id, filename="symlinked.md"))
    assert outside.read_text(encoding="utf-8") == "original"

    # Reject symlinked docs directory
    link_proj_dir = tmp_path / "symlink-proj"
    link_proj_dir.mkdir()
    outside_dir = tmp_path / "outside-docs"
    outside_dir.mkdir()
    (link_proj_dir / "docs").symlink_to(outside_dir)
    mem_env.projects["proj-symlink"] = {"id": "proj-symlink", "name": "Sym", "work_dir": str(link_proj_dir)}
    sym_room = asyncio.run(brainstorm.create_room(
        title="Sym Room",
        topic="Test symlink docs dir.",
        project_id="proj-symlink",
        seats=[
            {"seat_id": "a", "label": "A", "profile_id": "prof-alpha"},
            {"seat_id": "b", "label": "B", "profile_id": "prof-beta"},
        ],
    ))
    with pytest.raises(OpError, match="symlink"):
        asyncio.run(brainstorm.export_erd(sym_room["room"]["room_id"]))

    # Unbound room returns markdown without writing to disk
    unbound = asyncio.run(brainstorm.create_room(
        title="Unbound Room",
        topic="No project bound.",
        seats=[
            {"seat_id": "a", "label": "A", "profile_id": "prof-alpha"},
            {"seat_id": "b", "label": "B", "profile_id": "prof-beta"},
        ],
    ))
    unbound_erd = asyncio.run(brainstorm.export_erd(unbound["room"]["room_id"]))
    assert unbound_erd["saved_path"] is None
    assert "# ERD: Unbound Room" in unbound_erd["markdown"]


def test_convert_to_task_creates_governed_task_and_saves_link(mem_env, monkeypatch: pytest.MonkeyPatch):
    created = asyncio.run(brainstorm.create_room(
        title="Rate Limiter Rollout",
        topic="Token bucket vs sliding window.",
        project_id="proj-1",
        seats=[
            {"seat_id": "a", "label": "A", "profile_id": "prof-alpha"},
            {"seat_id": "b", "label": "B", "profile_id": "prof-beta"},
        ],
    ))
    room_id = created["room"]["room_id"]
    asyncio.run(mem_env.store.update_room(room_id, consensus_markdown="## 共识结论\n\nUse sliding window counter."))

    captured: list[dict[str, Any]] = []

    async def fake_create_task_core(data, *, draft=False, task_fields=None, **kwargs):
        captured.append({"data": data, "draft": draft, "task_fields": task_fields})
        return {
            "task_id": "task-bs-001",
            "status": "draft" if draft else "init",
            "project_id": data["project_id"],
            "created_at": "2026-12-15T00:00:00+00:00",
        }

    monkeypatch.setattr(projects, "create_task_core", fake_create_task_core)

    converted = asyncio.run(brainstorm.convert_to_task(room_id, start=False))
    assert converted["task_id"] == "task-bs-001"
    assert converted["status"] == "draft"
    assert converted["room"]["converted_task_id"] == "task-bs-001"
    assert captured[0]["draft"] is True
    assert "Use sliding window counter." in captured[0]["data"]["requirement"]


# --- Production Model Seam (RFC 0001) ---


def test_production_turn_uses_sanctioned_advisor_seam(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    loaded: list[tuple[Any, str | None]] = []
    called_requests: list[model_call.ChildCall] = []

    fake_profile = SimpleNamespace(id="prof-alpha", custom_prompt="")
    fake_settings = SimpleNamespace(profile=fake_profile)

    async def fake_load(role, *args, profile_id=None, **kwargs):
        loaded.append((role, profile_id))
        return fake_settings

    async def fake_call(request, *, parse, backend=None):
        called_requests.append(request)
        return model_call.CallOk(
            execution=model_call.Execution(output="ok", record_id=77, cost_usd=0.04),
            value=parse("Synthesized answer."),
        )

    monkeypatch.setattr(brainstorm, "load_agent_settings", fake_load)
    monkeypatch.setattr(model_call, "call", fake_call)

    res = asyncio.run(brainstorm._run_model_turn(
        brainstorm.TurnRequest(
            room_id="bsr-1",
            role_kind="seat",
            seat_id="arch",
            seat_label="Arch",
            profile_id="prof-alpha",
            system_prompt="Be concise.",
            prompt="Analyze topic.",
            budget_usd=0.5,
            round_no=1,
            blind=True,
        ),
        runtime_root=tmp_path,
    ))
    assert res.status == "completed"
    assert res.content == "Synthesized answer."
    assert res.cost_usd == pytest.approx(0.04)
    assert res.record_id == 77
    assert loaded == [(AgentType.ADVISOR, "prof-alpha")]
    assert len(called_requests) == 1
    assert called_requests[0].child.use_id == "advisor"
    assert called_requests[0].child.role is AgentType.ADVISOR


# --- v1 API Registration & Mobile Read-Only Boundaries ---


def test_v1_operations_levels_and_mobile_auth_boundaries(mem_env):
    ops = {op.operation_id: op for op in v1_brainstorm.OPERATIONS}
    expected = {
        "brainstorm.list": ("read", ActionLevel.INSIDE),
        "brainstorm.get": ("read", ActionLevel.INSIDE),
        "brainstorm.create": ("write", ActionLevel.INSIDE),
        "brainstorm.run_round1": ("write", ActionLevel.INSIDE),
        "brainstorm.run_critique": ("write", ActionLevel.INSIDE),
        "brainstorm.ask": ("write", ActionLevel.INSIDE),
        "brainstorm.synthesize": ("write", ActionLevel.INSIDE),
        "brainstorm.export_erd": ("write", ActionLevel.MACHINE),
        "brainstorm.convert_task": ("write", ActionLevel.INSIDE),
    }
    assert set(ops) == set(expected)
    for op_id, (risk, level) in expected.items():
        op = ops[op_id]
        assert op.operator_only is True
        assert op.risk == risk
        assert op.level is level
        if risk == "read":
            assert mobile_auth.is_read_only_allowed(op) is True
        else:
            assert mobile_auth.is_read_only_allowed(op) is False

    # Smoke test v1 dispatch for create -> list -> get
    created = asyncio.run(v1_brainstorm.run(
        None,
        ops["brainstorm.create"],
        {
            "title": "API Dispatch Room",
            "topic": "Check v1 dispatch",
            "seats": [
                {"seat_id": "a", "label": "A", "profile_id": "prof-alpha"},
                {"seat_id": "b", "label": "B", "profile_id": "prof-beta"},
            ],
        },
        api_v1.OPERATOR,
        {},
    ))
    rid = created["room"]["room_id"]
    listed = asyncio.run(v1_brainstorm.run(None, ops["brainstorm.list"], {}, api_v1.OPERATOR, {}))
    assert any(r["room_id"] == rid for r in listed["rooms"])
    fetched = asyncio.run(v1_brainstorm.run(None, ops["brainstorm.get"], {"room_id": rid}, api_v1.OPERATOR, {}))
    assert fetched["room"]["room_id"] == rid
