"""Unit and real-PostgreSQL integration tests for runtime hardening, live worker pricing/fencing,
workspace cleanup, and cross-task/PR-reference search."""

from __future__ import annotations

import asyncio
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper import loopercli
from looper.agents import (
    api_v1,
    live_workers as live_workers_mod,
    profile_registry,
    task_search,
    task_workspaces,
    workspace_cleanup,
)
from looper.agents.live_workers import LiveWorkerPool
from looper.agents.ops import ErrorCode, OpError, client_policy, config as ops_config
from looper.agents.runtimes import AuthKind, CostSource
from looper.agents.runtimes.live_session import LiveTurnResult
from looper.agents.runtimes.pricing import BUILTIN_PRICES, ModelPrice, PriceSnapshot
from looper.db import (
    digital_employee_autonomy as db_autonomy,
    live_workers as db_live_workers,
    llm_records as db_llm_records,
    projects as db_projects,
    room as db_room,
    task_archive as db_task_archive,
    task_worktrees as db_task_worktrees,
    tasks as db_tasks,
)
from tests.db_support import DSN, run_db

pytestmark_db = pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")


class _StubBroadcaster:
    def publish(self, topic: str, data: dict, **kwargs) -> None:
        return None

    def publish_topic(self, topic: str, data: dict, **kwargs) -> None:
        return None


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()


# ---------------------------------------------------------------------------
# 1. Profile registry login concurrency, TTL cache & agent_profiles.list skip
# ---------------------------------------------------------------------------


def test_agent_profiles_list_skips_oauth_login_probes(monkeypatch) -> None:
    calls: list[bool] = []

    async def _fake_registry_view(*, server_claude: str = "claude", manager_id: str | None = None,
                                  include_logins: bool = True):
        calls.append(include_logins)
        return {"profiles": [], "runtimes": [], "runtime_types": [], "models": [], "providers": []}

    monkeypatch.setattr(profile_registry, "_registry_view", _fake_registry_view)
    call = SimpleNamespace(arguments={"action": "list"}, scoped=False, manager_id="manager")
    res = asyncio.run(ops_config._profiles(call))
    assert res == {"profiles": [], "runtimes": [], "runtime_types": [], "models": []}
    assert calls == [False]


def test_logins_runs_oauth_login_views_concurrently(monkeypatch) -> None:
    started = 0
    release = asyncio.Event()

    async def _slow_login_a():
        nonlocal started
        started += 1
        if started == 2:
            release.set()
        await asyncio.wait_for(release.wait(), timeout=2.0)
        return {"signed_in": True, "kind": "a"}

    async def _slow_login_b():
        nonlocal started
        started += 1
        if started == 2:
            release.set()
        await asyncio.wait_for(release.wait(), timeout=2.0)
        return {"signed_in": True, "kind": "b"}

    mod_a = SimpleNamespace(login_view=_slow_login_a)
    mod_b = SimpleNamespace(login_view=_slow_login_b)
    monkeypatch.setattr(profile_registry, "_login_modules", lambda: {"codex": mod_a, "grok": mod_b})

    providers = [
        {"auth": AuthKind.OAUTH.value, "oauth_runtime_type": "codex"},
        {"auth": AuthKind.OAUTH.value, "oauth_runtime_type": "grok"},
    ]

    async def _run() -> tuple[dict, dict, int]:
        first = await profile_registry._logins(providers)
        after_first = started
        mod_a.login_view = AsyncMock(return_value={"signed_in": False, "kind": "a2"})
        second = await profile_registry._logins(providers)
        return first, second, after_first

    first, second, after_first = asyncio.run(_run())
    assert after_first == 2 and started == 3
    assert first["codex"]["signed_in"] is True and first["grok"]["signed_in"] is True
    assert second["codex"]["signed_in"] is False


def test_agy_remove_idle_homes_short_circuits_fresh_homes_and_preserves_nested_activity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import time
    from looper.agents.runtimes import agy

    runs = tmp_path / "agy" / "runs"
    runs.mkdir(parents=True)

    fresh_home = runs / ("a" * 32)
    (fresh_home / "nested" / "deep").mkdir(parents=True)
    (fresh_home / "nested" / "deep" / "file.txt").write_text("fresh", encoding="utf-8")

    stale_home = runs / ("b" * 32)
    (stale_home / "nested").mkdir(parents=True)
    (stale_home / "nested" / "old.txt").write_text("stale", encoding="utf-8")

    mixed_home = runs / ("c" * 32)
    (mixed_home / "nested").mkdir(parents=True)
    fresh_leaf = mixed_home / "nested" / "active.log"
    fresh_leaf.write_text("still active", encoding="utf-8")

    now = time.time()
    stale_ts = now - agy.RUN_HOME_IDLE_SEC - 120
    for target in (stale_home / "nested" / "old.txt", stale_home / "nested", stale_home):
        os.utime(target, (stale_ts, stale_ts), follow_symlinks=False)
    for target in (mixed_home / "nested", mixed_home):
        os.utime(target, (stale_ts, stale_ts), follow_symlinks=False)
    os.utime(fresh_leaf, (now, now), follow_symlinks=False)

    scanned_dirs: list[str] = []
    real_scandir = os.scandir

    def _spy_scandir(path="."):
        scanned_dirs.append(str(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", _spy_scandir)
    agy._remove_idle_homes(runs, now)

    assert fresh_home.is_dir()
    assert not stale_home.exists()
    assert mixed_home.is_dir()
    # Fresh home must short-circuit on its own lstat without ever calling scandir inside it.
    assert not any(str(fresh_home) in d for d in scanned_dirs)


# ---------------------------------------------------------------------------
# 2. client_policy.refusal_with_reason & loopercli task-create --start fallback
# ---------------------------------------------------------------------------


def test_client_policy_refusal_with_reason_preserves_messages() -> None:
    async def _run() -> None:
        pair = await client_policy.refusal_with_reason(
            "task_create",
            {"requirement": "r", "title": "t", "project": "Example", "start": True},
            client_id="client-a",
            write=True,
        )
        assert pair == (client_policy.MESSAGE, "disallowed_fields:start")

        pair_never = await client_policy.refusal_with_reason(
            "profiles.update",
            {"profile_id": "p", "fields": {"model_id": "m"}},
            client_id="client-a",
            write=True,
        )
        assert pair_never == (
            client_policy.never_message(client_policy.Never.MODEL_ROUTING),
            "never_field:model_routing",
        )

    asyncio.run(_run())


def test_loopercli_task_create_start_falls_back_on_client_403(monkeypatch, capsys) -> None:
    calls: list[tuple[str, str, dict | None]] = []

    class _FakeApi:
        url = "http://127.0.0.1:8767"

        def call(self, method: str, path: str, body=None, **_kwargs):
            calls.append((method, path, body))
            if path.endswith("/task_create") and isinstance(body, dict) and body.get("start") is True:
                return 403, {"status": "error", "error": {"code": "forbidden", "message": client_policy.MESSAGE}}
            if path.endswith("/task_create"):
                return 200, {"status": "ok", "result": {"task_id": "task-abc123", "status": "ready"}}
            if path.endswith("/task_control/start") or path.endswith("/tools/task_control"):
                return 200, {"status": "ok", "result": {"task_id": "task-abc123", "status": "running"}}
            raise AssertionError(f"unexpected call: {method} {path} {body}")

    doc = api_v1.document()
    parser = loopercli.build_parser(doc)
    args = parser.parse_args(["task-create", "--project", "Demo", "--title", "T", "--requirement", "Do it", "--start"])
    ctx = loopercli.Context(Path("/tmp/unused-client.json"), None, as_json=True)
    ctx._api = _FakeApi()
    ctx.operator = False

    rc = args._run(args, ctx)
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["status"] == "ok"
    assert out["result"]["task_id"] == "task-abc123"
    assert out["result"]["status"] == "running"
    assert calls[0][2] == {"project": "Demo", "title": "T", "requirement": "Do it", "start": True}
    assert calls[1][2] == {"project": "Demo", "title": "T", "requirement": "Do it"}
    assert calls[2][2] == {"task_id": "task-abc123"}

    # Disallowed extra field (work_dir) must NOT trigger fallback.
    calls.clear()
    args2 = parser.parse_args([
        "task-create", "--project", "Demo", "--title", "T", "--requirement", "Do it", "--work-dir", "/tmp", "--start",
    ])
    rc2 = args2._run(args2, ctx)
    assert rc2 == 1
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# 3. LiveWorker pricing attribution & dispatch fencing (abandon)
# ---------------------------------------------------------------------------


class _FakePricedSession:
    runtime_type = "codex"
    transport_mode = "duplex_chat"
    session_id = "sid-codex-1"

    def __init__(self, *, turn_result: LiveTurnResult, hang_on_stop: bool = False,
                 gate_event: asyncio.Event | None = None) -> None:
        self._result = turn_result
        self._hang_on_stop = hang_on_stop
        self._gate_event = gate_event

    async def run_turn(self, prompt: str, on_event) -> LiveTurnResult:
        if self._gate_event is not None:
            await self._gate_event.wait()
        return self._result

    async def steer(self, text: str):
        from looper.agents.runtimes.channel import DeliveryResult
        return DeliveryResult.ACCEPTED

    async def interrupt(self) -> bool:
        return True

    async def stop(self) -> None:
        if self._hang_on_stop:
            await asyncio.sleep(30)


def _fake_launch(*, model: str, auth: AuthKind, price_snapshot: PriceSnapshot | None,
                 cost_source: CostSource = CostSource.PROVIDER_PRICE):
    provider = SimpleNamespace(id="prov-1", name="test-login", auth=auth, oauth_runtime_type="codex")
    profile = SimpleNamespace(
        id="prof-1",
        name=f"codex/{model}",
        model=model,
        effort="high",
        provider=provider,
        runtime=SimpleNamespace(type="codex", name="codex"),
        record=lambda: {
            "id": "prof-1",
            "name": f"codex/{model}",
            "runtime": {"type": "codex", "name": "codex"},
            "provider": {"id": "prov-1", "name": "test-login", "auth": auth.value},
        },
    )
    return SimpleNamespace(
        model=model,
        profile=profile,
        cost_source=cost_source,
        price=price_snapshot,
        record=lambda: {
            "profile": profile.record(),
            "model_choice": {"model": model, "source": "profile", "effort": "high"},
            "pricing": {"cost_source": cost_source.value},
        },
    )


@pytestmark_db
def test_live_worker_pricing_codex_zero_and_coco_unpriced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _body(db) -> None:
        project = await db_projects.create_project(name="pricing-proj", work_dir=str(tmp_path), pool=db)
        task_id = "task-pricing-1"
        await db_tasks.create_task(
            task_id=task_id,
            requirement="pricing task",
            title="pricing task",
            project_id=project["id"],
            work_dir=str(tmp_path),
            status="executing",
            pool=db,
        )

        codex_snapshot = PriceSnapshot(
            exact={}, normalized={}, builtin=dict(BUILTIN_PRICES), aliases={},
        )
        zero_snapshot = PriceSnapshot(
            exact={"zero-model": ModelPrice(0.0, 0.0, 0.0, 0.0)}, normalized={}, builtin={}, aliases={},
        )
        unpriced_snapshot = PriceSnapshot(exact={}, normalized={}, builtin={}, aliases={})

        launches = {
            "seat_codex": _fake_launch(model="gpt-6.1-sol", auth=AuthKind.OAUTH, price_snapshot=codex_snapshot),
            "seat_zero": _fake_launch(model="zero-model", auth=AuthKind.OAUTH, price_snapshot=zero_snapshot),
            "seat_coco": _fake_launch(model="gpt-6.1-sol", auth=AuthKind.OAUTH, price_snapshot=unpriced_snapshot),
        }

        def _factory(spec):
            seat = spec.seat_key
            sess = _FakePricedSession(
                turn_result=LiveTurnResult(
                    outcome="succeeded",
                    summary=f"done {seat}",
                    session_id=f"sid-{seat}",
                    input_tokens=1_000_000,
                    output_tokens=100_000,
                    cache_read_tokens=500_000,
                    cached_input_tokens=500_000,
                    total_input_tokens=1_500_000,
                    cost_usd=0.0,
                    model=launches[seat].model,
                )
            )
            setattr(sess, "_looper_launch", launches[seat])
            return sess

        pool = LiveWorkerPool(
            runtime_root=tmp_path / "rt",
            broadcaster=_StubBroadcaster(),
            session_factory=_factory,
        )
        await pool.start_workers(
            task_id=task_id,
            manager_id="manager",
            work_dir=str(tmp_path),
            workers=[
                {"seat_key": "seat_codex", "title": "Codex", "spec": "work", "owned_paths": ["codex/"]},
                {"seat_key": "seat_zero", "title": "Zero", "spec": "work", "owned_paths": ["zero/"]},
                {"seat_key": "seat_coco", "title": "Coco", "spec": "work", "owned_paths": ["coco/"]},
            ],
            review_enabled=False,
        )
        for handle in list(pool._handles.values()):
            if handle.turn_task is not None:
                await asyncio.wait_for(handle.turn_task, timeout=5.0)

        rows = await db_llm_records.list_records(task_id=task_id, limit=10)
        by_seat = {r["metadata"]["seat_key"]: r for r in rows}
        # gpt-6.1-sol: 1M * 2.00 + 0.1M * 10.00 + 0.5M * 0.10 = $3.05
        assert by_seat["seat_codex"]["cost_usd"] == pytest.approx(3.05, rel=1e-4)
        assert by_seat["seat_codex"]["cost_source"] == "provider_price"
        assert by_seat["seat_codex"]["metadata"]["accounting_basis"] == "subscription_equivalent"
        # Zero-priced catalog model must stay 0.0 (known), NOT None (unpriced)
        assert by_seat["seat_zero"]["cost_usd"] == pytest.approx(0.0)
        assert by_seat["seat_zero"]["cost_usd"] is not None
        # Hosted coco/acp without catalog price stays None (unpriced)
        assert by_seat["seat_coco"]["cost_usd"] is None

        costs = await db_llm_records.task_costs([task_id])
        assert costs[task_id]["equivalent_runs"] == 2
        assert costs[task_id]["unpriced_runs"] == 1
        assert costs[task_id]["cost_usd"] == pytest.approx(3.05, rel=1e-4)

        for did in list(pool._handles):
            await pool._release_handle(did, persist=False)

    run_db(_body, monkeypatch=monkeypatch)


@pytestmark_db
def test_live_worker_abandon_fences_hung_worker_and_allows_replacement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _body(db) -> None:
        project = await db_projects.create_project(name="fence-proj", work_dir=str(tmp_path), pool=db)
        task_id = "task-fence-1"
        await db_tasks.create_task(
            task_id=task_id,
            requirement="fence task",
            title="fence task",
            project_id=project["id"],
            work_dir=str(tmp_path),
            status="executing",
            pool=db,
        )

        hung_gate = asyncio.Event()
        created_sessions: list[_FakePricedSession] = []

        def _factory(spec):
            if len(created_sessions) == 0:
                sess = _FakePricedSession(
                    turn_result=LiveTurnResult(outcome="succeeded", summary="stale zombie output"),
                    hang_on_stop=True,
                    gate_event=hung_gate,
                )
            else:
                sess = _FakePricedSession(
                    turn_result=LiveTurnResult(outcome="succeeded", summary="healthy replacement output"),
                )
            created_sessions.append(sess)
            return sess

        pool = LiveWorkerPool(
            runtime_root=tmp_path / "rt",
            broadcaster=_StubBroadcaster(),
            session_factory=_factory,
        )
        started = await pool.start_workers(
            task_id=task_id,
            manager_id="manager",
            work_dir=str(tmp_path),
            workers=[{"seat_key": "worker_a", "title": "W1", "spec": "initial"}],
            review_enabled=False,
        )
        old_dispatch_id = started["workers"][0]["dispatch_id"]
        await asyncio.sleep(0.05)

        # Abandon must return immediately without waiting for the 30s hung stop().
        t0 = asyncio.get_running_loop().time()
        res = await pool.stop_workers(
            task_id=task_id,
            dispatch_id=old_dispatch_id,
            action="abandon",
            reason="subprocess wedged",
        )
        elapsed = asyncio.get_running_loop().time() - t0
        assert elapsed < 2.0
        assert res["stopped"][0]["fenced"] is True
        assert res["stopped"][0]["state"] == "failed"
        assert pool.is_dispatch_fenced(old_dispatch_id)

        # Late worker_done from abandoned seat is rejected with CONFLICT.
        with pytest.raises(OpError) as exc_info:
            await pool.record_worker_done(task_id=task_id, seat_key="worker_a", summary="late")
        assert exc_info.value.code is ErrorCode.CONFLICT

        # Unblock the zombie turn; it must NOT overwrite the abandoned DB row.
        hung_gate.set()
        await asyncio.sleep(0.1)
        old_row = await db_live_workers.get_dispatch(old_dispatch_id)
        assert old_row is not None
        assert old_row["state"] == "failed"
        assert old_row["last_outcome"] == "failed"
        assert "[abandoned]" in (old_row["last_summary"] or "")
        assert "subprocess wedged" in (old_row["last_summary"] or "")

        # Seat is immediately free for a replacement dispatch (clears seat fence while old handle stays fenced).
        replaced = await pool.start_workers(
            task_id=task_id,
            manager_id="manager",
            work_dir=str(tmp_path),
            workers=[{"seat_key": "worker_a", "title": "W1-v2", "spec": "retry"}],
            review_enabled=False,
        )
        new_dispatch_id = replaced["workers"][0]["dispatch_id"]
        assert not pool.is_dispatch_fenced(new_dispatch_id)
        new_handle = pool._handles[new_dispatch_id]
        assert not new_handle.fenced
        if new_handle.turn_task is not None:
            await asyncio.wait_for(new_handle.turn_task, timeout=5.0)
        new_row = await db_live_workers.get_dispatch(new_dispatch_id)
        assert new_row is not None and new_row["last_summary"] == "healthy replacement output"

        for did in list(pool._handles):
            await pool._release_handle(did, persist=False)
        for t in list(pool._abandon_tasks):
            t.cancel()

    run_db(_body, monkeypatch=monkeypatch)


# ---------------------------------------------------------------------------
# 4. Workspace cleanup preview/run & unified cross-task/PR-reference search
# ---------------------------------------------------------------------------


@pytestmark_db
def test_workspace_cleanup_preview_and_run_real_pg_and_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _body(db) -> None:
        repo = tmp_path / "repo"
        rt = tmp_path / "rt"
        _init_git_repo(repo)
        project = await db_projects.create_project(name="cleanup-proj", work_dir=str(repo), pool=db)
        await db.execute(
            "INSERT INTO managers (id, name, system_prompt, enabled) VALUES ($1, $2, $3, FALSE)",
            "manager-gone", "Gone Manager", "disabled manager",
        )

        # 1. Stale stopped task with real git worktree + uncommitted file
        stale_id = "task-stale-cleanup-1"
        await db_tasks.create_task(
            task_id=stale_id,
            requirement="stale stopped task",
            title="stale stopped task",
            project_id=project["id"],
            work_dir=str(repo),
            workspace_mode="worktree",
            manager_id="manager-gone",
            status="init",
            pool=db,
        )
        stale_task = await db_tasks.get_task(stale_id, pool=db)
        wt_dir = await task_workspaces.prepare(stale_task, runtime_root=rt, links=(), note=AsyncMock())
        (Path(wt_dir) / "saved.txt").write_text("must be committed before cleanup\n", encoding="utf-8")
        await db_tasks.update_task_status(stale_id, "stopped", pool=db)

        # 2. Running task with active worktree (MUST NOT be touched)
        active_id = "task-active-cleanup-2"
        await db_tasks.create_task(
            task_id=active_id,
            requirement="running task",
            title="running task",
            project_id=project["id"],
            work_dir=str(repo),
            workspace_mode="worktree",
            status="init",
            pool=db,
        )
        active_task = await db_tasks.get_task(active_id, pool=db)
        active_wt = await task_workspaces.prepare(active_task, runtime_root=rt, links=(), note=AsyncMock())
        await db_tasks.update_task_status(active_id, "running", pool=db)

        # Backdate stale task to 10 days ago
        old_ts = datetime.now(timezone.utc) - timedelta(days=10)
        await db.execute(
            "UPDATE tasks SET created_at = $2, updated_at = $2 WHERE id = $1", stale_id, old_ts,
        )

        preview = await workspace_cleanup.cleanup_workspaces(runtime_root=rt, older_than_days=7, dry_run=True)
        assert preview["dry_run"] is True
        assert preview["worktrees_matched"] == 1
        assert preview["stale_tasks_matched"] == 1
        assert preview["orphaned_manager_tasks_matched"] == 1
        assert preview["worktrees_cleaned"] == 0
        assert Path(wt_dir).is_dir()

        ran = await workspace_cleanup.cleanup_workspaces(runtime_root=rt, older_than_days=7, dry_run=False)
        assert ran["dry_run"] is False
        assert ran["worktrees_cleaned"] == 1
        assert ran["tasks_archived"] == 1
        assert ran["tasks_reattributed"] == 1
        assert not Path(wt_dir).exists()
        assert Path(active_wt).is_dir()

        # Verify uncommitted file was committed to the task's git branch before removing worktree!
        branch = task_workspaces.task_branch(stale_id)
        committed = subprocess.run(
            ["git", "show", f"{branch}:saved.txt"], cwd=repo, check=True, capture_output=True, text=True,
        ).stdout
        assert "must be committed before cleanup" in committed

        assert stale_id in await db_task_archive.archived_ids()
        refreshed_stale = await db_tasks.get_task(stale_id)
        assert refreshed_stale is not None and refreshed_stale["manager_id"] == "manager"

    run_db(_body, monkeypatch=monkeypatch)


@pytestmark_db
def test_tasks_search_finds_pr_url_branch_worker_and_room_with_ilike_escape(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _body(db) -> None:
        project = await db_projects.create_project(name="search-proj", work_dir=str(tmp_path), pool=db)
        tid = "task-search-42"
        await db_tasks.create_task(
            task_id=tid,
            requirement="Fix 100%_latency regression",
            title="Latency regression investigation",
            project_id=project["id"],
            work_dir=str(tmp_path),
            status="executing",
            pool=db,
        )
        await db_autonomy.upsert_watch(
            manager_id="manager",
            entity_kind="github_pr",
            entity_ref="acme/widget#42",
            metadata={"task_id": tid, "pr_url": "https://github.com/acme/widget/pull/42"},
            pool=db,
        )
        await db_task_worktrees.save({
            "task_id": tid,
            "repo_dir": str(tmp_path),
            "subdir": "",
            "path": str(tmp_path / "wt"),
            "branch": "codex/fix-widget-42",
            "base_commit": "abc123",
            "links": [],
            "state": "active",
            "result_commit": None,
            "removed_at": None,
        }, pool=db)
        await db_live_workers.upsert_dispatch({
            "id": "lw-search-1",
            "task_id": tid,
            "manager_id": "manager",
            "coordinator_session_key": f"task:web:{tid}",
            "seat_key": "backend_seat",
            "role_kind": "work",
            "role_key": "backend",
            "title": "Profile cache",
            "spec": "check redis pool",
            "work_dir": str(tmp_path),
            "state": "idle",
            "last_summary": "Found unique_token_xyz in cache pool",
        }, pool=db)
        await db_room.add(
            tid,
            sender_seat="backend_seat",
            sender_kind="work",
            audience_all=True,
            kind="info",
            body="Confirmed root_cause_marker_99 on shard 3",
            pool=db,
        )

        # 1. Full GitHub PR URL matches entity_watch owner/repo#number
        pr_res = await task_search.search_tasks_and_references(query="https://github.com/acme/widget/pull/42")
        assert any(h["kind"] == "reference" and h["task_id"] == tid and h["matched_ref"] == "acme/widget#42"
                   for h in pr_res["hits"])

        # 2. Branch reference match
        br_res = await task_search.search_tasks_and_references(query="fix-widget-42")
        assert any(h["kind"] == "reference" and h["task_id"] == tid for h in br_res["hits"])

        # 3. Live worker summary match
        lw_res = await task_search.search_tasks_and_references(query="unique_token_xyz")
        assert any(h["kind"] == "live_worker" and h["seat_key"] == "backend_seat" for h in lw_res["hits"])

        # 4. Task room message match
        rm_res = await task_search.search_tasks_and_references(query="root_cause_marker_99")
        assert any(h["kind"] == "room_message" and h["task_id"] == tid for h in rm_res["hits"])

        # 5. ILIKE metacharacter escaping: literal '%' must NOT match unrelated rows
        lit_res = await task_search.search_tasks_and_references(query="100%_latency")
        assert any(h["kind"] == "task" and h["task_id"] == tid for h in lit_res["hits"])
        miss_res = await task_search.search_tasks_and_references(query="100%_NO_MATCH")
        assert miss_res["count"] == 0

    run_db(_body, monkeypatch=monkeypatch)
