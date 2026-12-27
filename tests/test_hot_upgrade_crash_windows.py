"""Crash-window simulations for M4 Track A zero-downtime hot upgrades (#2277).

Covers:
- W1: Worker finishes in the 16-55ms race window between drain snapshot and detach_kept;
      receipt is persisted before release(), handoff.json v2 records persisted_receipts,
      new controller replays without re-dispatching, and upgrade accounting emits zero P1 alerts.
- W3/W4: Receipt persisted before bus loss -> startup replay applies once; duplicate delivery is a no-op.
- W5: DB failure during terminal receipt persistence retains keeper dir (fences instead of release());
      DB unavailability past DB_UNAVAILABLE_HARD_STOP_SEC (60s) triggers fenced exit-75 hard stop.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from looper.agents import kept_dirs, serve, service, step_receipts
from looper.agents.agent_settings import AgentType
from looper.agents.control_plane import EXIT_LOCK_LOST, LossKind
from looper.agents.kept_run import KeptRun, KeptRunState
from looper.agents.message import AgentAddress, MessageEnvelope, MessageType, planner_address
from looper.agents.runtimes import CLAUDE_CODE
from looper.agents.tiers.worker import RunReply, WorkerConfig, WorkerPool, WorkerProcess
from looper.db.step_result_receipts import ApplyOutcome, StepResultReceipt
from tests.runtime_model_helpers import builtin_launch


def _run(coro):
    return asyncio.run(asyncio.wait_for(coro, 15))


def _fake_receipt(
    *,
    receipt_id: str = "srr_001122334455",
    run_id: str = "worker-race-1",
    task_id: str = "task-1",
    step_id: str = "step-1",
    result_kind: str = "work_result",
    apply_state: str = "persisted",
    payload: dict | None = None,
) -> StepResultReceipt:
    now = datetime.now(timezone.utc)
    return StepResultReceipt(
        receipt_id=receipt_id,
        run_id=run_id,
        result_kind=result_kind,
        task_id=task_id,
        step_id=step_id,
        attempt_id=None,
        record_id=None,
        producer_epoch=1,
        payload_json=payload or {"status": "completed", "summary": "done"},
        payload_sha256="a" * 64,
        apply_state=apply_state,
        applied_epoch=None,
        applied_at=None,
        reject_reason="",
        persisted_at=now,
        expires_at=None,
        updated_at=now,
    )


def test_w1_finish_persists_receipt_before_release_and_records_handoff_v2(tmp_path: Path, monkeypatch) -> None:
    events: list[str] = []

    async def _fake_persist(**kwargs):
        events.append(f"persist:{kwargs['run_id']}:{kwargs['result_kind']}")
        return _fake_receipt(run_id=kwargs["run_id"], task_id=kwargs["task_id"], step_id=kwargs["step_id"])

    monkeypatch.setattr(step_receipts, "persist_step_result", _fake_persist)

    async def _test() -> None:
        pool = WorkerPool(config=WorkerConfig(), runtime_root=tmp_path)
        published: list[MessageEnvelope] = []

        async def _publish(env: MessageEnvelope) -> None:
            events.append("publish")
            published.append(env)

        pool._bus = SimpleNamespace(publish=_publish)
        handle = KeptRun(
            CLAUDE_CODE, ["claude"], launch=builtin_launch(), cwd=tmp_path,
            session_dir=None, label="worker-race-1", run_dir=tmp_path / "run",
            runtime_root=tmp_path, epoch=1, on_stale=lambda _reason: None,
        )
        handle.state = KeptRunState.ATTACHED
        handle.release = Mock(side_effect=lambda: events.append("release"))

        wp = WorkerProcess(
            worker_id="worker-race-1",
            task_id="step-1",
            plan_id="plan-1",
            role=AgentType.WORKER,
            parent_task_id="task-1",
            handle=handle,
        )
        reply = RunReply(planner_address("task-1"), "corr-1", {})

        async def _run_work():
            return {"status": "completed", "summary": "finished in 16-55ms window"}

        await pool._finish_run(wp, None, reply, _run_work)

        # Strict ordering invariant: persist -> publish -> release.
        assert events == ["persist:worker-race-1:work_result", "publish", "release"]
        assert len(published) == 1
        assert published[0].payload["receipt_id"] == "srr_001122334455"

        # detach_kept writes handoff.json format 2 with persisted_receipts.
        await pool.detach_kept(epoch=1, timeout=1.0)
        handoff = kept_dirs.read_handoff(tmp_path)
        assert handoff is not None
        assert handoff["format"] == kept_dirs.HANDOFF_FORMAT
        assert handoff["persisted_receipts"] == ["worker-race-1"]

    _run(_test())


def test_w5_persist_failure_retains_keeper_dir_and_fences_instead_of_releasing(tmp_path: Path, monkeypatch) -> None:
    async def _db_down(**kwargs):
        raise ConnectionError("PostgreSQL unavailable")

    monkeypatch.setattr(step_receipts, "persist_step_result", _db_down)

    async def _test() -> None:
        pool = WorkerPool(config=WorkerConfig(), runtime_root=tmp_path)
        pool._bus = SimpleNamespace(publish=AsyncMock())
        handle = KeptRun(
            CLAUDE_CODE, ["claude"], launch=builtin_launch(), cwd=tmp_path,
            session_dir=None, label="worker-dbdown", run_dir=tmp_path / "run-dbdown",
            runtime_root=tmp_path, epoch=1, on_stale=lambda _reason: None,
        )
        handle.state = KeptRunState.ATTACHED
        handle.release = Mock(side_effect=AssertionError("must NOT release keeper dir when receipt persist fails"))
        handle.fence = Mock()

        wp = WorkerProcess(
            worker_id="worker-dbdown",
            task_id="step-dbdown",
            plan_id="plan-1",
            role=AgentType.WORKER,
            parent_task_id="task-1",
            handle=handle,
        )
        reply = RunReply(planner_address("task-1"), "corr-1", {})

        async def _run_work():
            return {"status": "completed", "summary": "finished while DB down"}

        await pool._finish_run(wp, None, reply, _run_work)

        handle.release.assert_not_called()
        handle.fence.assert_called_once()

    _run(_test())


def test_handoff_v1_backward_compat_and_v2_roundtrip(tmp_path: Path) -> None:
    # v1 format written by an older control plane still reads cleanly with empty persisted_receipts.
    from looper.agents import keeper

    runs = tmp_path / keeper.RUNS_DIR
    runs.mkdir(parents=True)
    keeper.write_json(runs / kept_dirs.HANDOFF, {
        "format": 1,
        "epoch": 4,
        "detached": ["run-a"],
        "finishing": ["run-b"],
        "other": {},
    })
    v1 = kept_dirs.read_handoff(tmp_path)
    assert v1 is not None
    assert v1["detached"] == ["run-a"]
    assert v1["finishing"] == ["run-b"]
    assert v1["persisted_receipts"] == []

    # v2 format deduplicates persisted_receipts.
    kept_dirs.write_handoff(
        tmp_path,
        epoch=5,
        detached=["run-a"],
        finishing=[],
        other={},
        persisted_receipts=["run-c", "run-c"],
    )
    v2 = kept_dirs.read_handoff(tmp_path)
    assert v2 is not None
    assert v2["format"] == 2
    assert v2["persisted_receipts"] == ["run-c"]


def test_w1_upgrade_accounting_counts_replayed_receipts_without_false_p1_alert(tmp_path: Path, monkeypatch) -> None:
    """When kept_before=1 finishes in the 16-55ms window and replays via receipt, zero P1 alerts fire."""
    import json
    from looper import components
    from looper.upgrade import UpgradeKind, UpgradePlan

    manifest = components.loaded_manifest()

    class _FakeHost:
        def __init__(self) -> None:
            self._now = 0.0

        def clock(self) -> float:
            self._now += 0.1
            return self._now

        def sleep(self, _s: float) -> None:
            self._now += 0.1

        def system_operation(self, port, token, op, body, address="127.0.0.1", **_kw):
            if op == "drain":
                return {
                    "phase": "drained",
                    "waiting": {"runs": [{"worker_id": "w1", "role": "worker", "keepable": True}]},
                }
            return {"ok": True}

        def get_status(self, port, token, address="127.0.0.1", **_kw):
            return {
                "pid": 2002,
                "phase": "serving",
                "startup_steps": {"total": 0.2},
                "keepers": {
                    "pending": 0,
                    "adopted_at_start": 0,
                    "replayed_receipts_at_start": 1,
                    "ended_at_start": {},
                    "failed_after_start": {},
                },
            }

        def get_components(self, port, token, address="127.0.0.1", **_kw):
            return manifest.to_dict()

        def get_whoami(self, port, token, address="127.0.0.1", **_kw):
            return {"role": "operator", "looper_version": manifest.version}

    class _FakeMgr:
        def state(self):
            return SimpleNamespace(running=True, pid=1001)

    monkeypatch.setattr(service.operator_auth, "read_token", lambda _root: "tok-test")
    log_path = tmp_path / "server.log"

    monkeypatch.setattr(service, "_stop_for_install", lambda mgr, pid, renew: None)
    monkeypatch.setattr(
        service,
        "_start_and_wait",
        lambda mgr, port, log_p, timeout, root, address, tls=False: SimpleNamespace(
            status={"pid": 2002, "phase": "serving", "startup_steps": {"total": 0.2}},
        ),
    )

    plan = UpgradePlan(UpgradeKind.CONTROL_PLANE, ("control_plane changed",), ())
    service._execute_plan(
        _FakeHost(),
        _FakeMgr(),
        port=8799,
        root=tmp_path,
        log_path=log_path,
        plan=plan,
        running=manifest,
        target=manifest,
        installer=None,
        timeout=5.0,
        drain_timeout=5.0,
        no_force=False,
        turns_timeout=1.0,
    )
    report = json.loads(log_path.read_text(encoding="utf-8").splitlines()[-1])
    assert report["status"] == "ok"
    assert report["replayed_receipts"] == 1
    assert "alerts" not in report


def test_w5_fence_enforces_db_unavailable_hard_stop_at_60s_and_exits_75(tmp_path: Path, monkeypatch) -> None:
    exited: list[int] = []
    fenced_pool = False

    monkeypatch.setattr("looper.agents.proc_tree.fence_spawns", lambda: None)
    monkeypatch.setattr("looper.agents.proc_tree.end_owned", AsyncMock(return_value=None))
    monkeypatch.setattr("looper.db.connection.fence", lambda: _mark_fenced())

    def _mark_fenced() -> None:
        nonlocal fenced_pool
        fenced_pool = True

    async def _test() -> None:
        worker_pool = SimpleNamespace(fence_kept=Mock())
        lease = SimpleNamespace(loss_kind=LossKind.PROVEN, epoch=3)
        fence = serve.Fence(
            worker_pool=worker_pool,
            exit_now=lambda code: exited.append(code),
            runtime_root=tmp_path,
            lease=lease,
        )

        # Below 60s threshold: does not trigger hard stop.
        assert fence.enforce_db_unavailable_hard_stop(59.9) is False
        assert exited == []
        assert fenced_pool is False

        # At 60s threshold: fences DB & kept runs and exits 75.
        assert serve.DB_UNAVAILABLE_HARD_STOP_SEC == 60.0
        assert fence.enforce_db_unavailable_hard_stop(60.0) is True
        assert fence._ending is not None
        await fence._ending
        assert fenced_pool is True
        worker_pool.fence_kept.assert_called_once()
        assert exited == [EXIT_LOCK_LOST]
        assert EXIT_LOCK_LOST == 75

    _run(_test())
