"""A recorder can finish between the detach snapshot and recorder lookup."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from looper import components
from looper.agents import keeper
from looper.agents.tiers import worker
from looper.agents.kept_run import DetachKind, KeptRun, KeptRunState
from looper.agents.runtimes import CLAUDE_CODE
from looper.agents.tiers.worker import WorkerConfig, WorkerPool
from tests.runtime_model_helpers import builtin_launch


@pytest.fixture(scope='module', autouse=True)
def loaded_components():
    # The first snapshot probes contracts in a subprocess; it is setup, not detach time.
    components.loaded_manifest()


def test_a_recorder_removed_during_the_detach_snapshot_is_finishing(tmp_path):
    async def run():
        pool = WorkerPool(config=WorkerConfig(), runtime_root=tmp_path)
        handle = KeptRun(CLAUDE_CODE, ['claude'], launch=builtin_launch(), cwd=tmp_path,
                         session_dir=None, label='finished-run', run_dir=tmp_path / 'run',
                         runtime_root=tmp_path, epoch=1, on_stale=lambda reason: None)
        handle.state = KeptRunState.ATTACHED
        handle.detach = AsyncMock(side_effect=AssertionError('a finished recorder must not detach'))
        release = asyncio.Event()
        finishing = asyncio.create_task(release.wait())
        pool._tasks['finished-run'] = finishing
        pool._active['finished-run'] = SimpleNamespace(handle=handle)

        class FinishingRecorders(dict):
            def get(self, key, default=None):
                self.pop(key, None)
                release.set()
                return super().get(key, default)

        pool._recorders = FinishingRecorders({'finished-run': object()})
        try:
            assert await pool.detach_kept(epoch=1, timeout=1) == {DetachKind.FINISHING: ['finished-run']}
            assert finishing.done()
            handle.detach.assert_not_called()
            assert not (handle.run_dir / 'detach.json').exists()
        finally:
            release.set()
            await asyncio.gather(finishing, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 3))


@pytest.mark.parametrize('blocked', ['transport', 'consumer', 'finishing'])
def test_detach_has_one_budget_including_transport_and_consumer_cleanup(tmp_path, monkeypatch, caplog, blocked):
    monkeypatch.setattr(worker, 'KEPT_DETACH_BUDGET_SEC', 0.05, raising=False)
    caplog.set_level(logging.INFO, logger=worker.__name__)

    async def run():
        pool = WorkerPool(config=WorkerConfig(), runtime_root=tmp_path)
        handle = KeptRun(CLAUDE_CODE, ['claude'], launch=builtin_launch(), cwd=tmp_path,
                         session_dir=None, label='slow-run', run_dir=tmp_path / 'run',
                         runtime_root=tmp_path, epoch=1, on_stale=lambda reason: None)
        handle.run_dir.mkdir()
        handle.state = KeptRunState.ATTACHED
        handle._process.stdout.idle.set()
        handle._process.stdout.delivered = 42
        release = asyncio.Event()
        transport_tasks = []

        async def stuck():
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()

        async def wait_closed():
            transport_tasks.append(asyncio.current_task())
            await stuck()

        handle._client.close = AsyncMock()
        handle._client.wait_closed = wait_closed if blocked == 'transport' else AsyncMock()
        consumer = asyncio.create_task(stuck() if blocked == 'consumer' else release.wait())
        await asyncio.sleep(0)
        pool._tasks['slow-run'] = consumer
        pool._active['slow-run'] = SimpleNamespace(handle=handle)
        recorder = Mock()
        if blocked != 'finishing':
            pool._recorders['slow-run'] = recorder
        detaching = asyncio.create_task(pool.detach_kept(epoch=1))
        try:
            done, _ = await asyncio.wait([detaching], timeout=0.5)
            assert detaching in done, 'detach exceeded its total budget'
            expected = DetachKind.FINISHING if blocked == 'finishing' else DetachKind.DETACHED
            assert detaching.result() == {expected: ['slow-run']}
            assert 'detach outcomes=' in caplog.text
            if blocked != 'finishing':
                assert keeper.read_json(handle.run_dir / keeper.DETACH)['consumed']['stdout'] == 42
                recorder.detach.assert_called_once()
        finally:
            release.set()
            await asyncio.gather(detaching, consumer, *transport_tasks, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 3))


def test_detach_kept_writes_handoff_summary_and_scan_releases_completed_clean_exit(tmp_path, monkeypatch):
    from looper.agents import kept_dirs
    from looper.agents.keeper import EndReason, KeeperState
    from looper.db import plans

    async def run():
        # 1) detach_kept persists handoff.json distinguishing detached vs finishing runs.
        pool = WorkerPool(config=WorkerConfig(), runtime_root=tmp_path)
        handle = KeptRun(CLAUDE_CODE, ['claude'], launch=builtin_launch(), cwd=tmp_path,
                         session_dir=None, label='finishing-run', run_dir=tmp_path / 'run',
                         runtime_root=tmp_path, epoch=1, on_stale=lambda reason: None)
        handle.state = KeptRunState.ATTACHED
        done = asyncio.create_task(asyncio.sleep(0))
        await done
        pool._tasks['finishing-run'] = done
        pool._active['finishing-run'] = SimpleNamespace(handle=handle)
        await pool.detach_kept(epoch=1, timeout=1)
        handoff = kept_dirs.read_handoff(tmp_path)
        assert handoff is not None
        assert handoff["detached"] == []
        assert handoff["finishing"] == ["finishing-run"]
        assert handoff["other"] == {}

        # 2) scan_at_start treats a cleanly exited keeper whose DB record is already 'completed' as
        # finished_before_start (Verdict.RELEASE), not an error in scan.ended.
        run_dir = tmp_path / keeper.RUNS_DIR / "run-clean-done"
        run_dir.mkdir(parents=True)
        keeper.write_json(run_dir / keeper.STATE, {
            "format": keeper.STATE_FORMAT,
            "keeper_pid": 999999,
            "keeper_started": "2026-01-01T00:00:00Z",
            "child_pid": None,
            "child_started": None,
            "state": KeeperState.EXITED.value,
            "end_reason": EndReason.EXITED.value,
            "controller_epoch": 1,
            "socket": None,
        })
        keeper.write_json(run_dir / keeper.MANIFEST, {
            "manifest_version": 1,
            "record_id": 77,
        })
        monkeypatch.setattr(kept_dirs, "live", lambda records: {name: False for name in records})
        monkeypatch.setattr(plans, "run_holds", AsyncMock(return_value={}))
        fake_pool = SimpleNamespace(fetch=AsyncMock(return_value=[{"id": 77, "status": "completed"}]))
        scan = await kept_dirs.scan_at_start(tmp_path, epoch=2, resumable=(), pool=fake_pool)
        assert scan.finished_before_start == 1
        assert dict(scan.ended) == {}
        assert scan.candidates == []
        assert not run_dir.exists()

        # 3) A detach exception records the run in handoff["other"]["error"] (never misclassified as finished).
        err_root = tmp_path / "err_root"
        err_pool = WorkerPool(config=WorkerConfig(), runtime_root=err_root)
        err_handle = KeptRun(CLAUDE_CODE, ['claude'], launch=builtin_launch(), cwd=tmp_path,
                             session_dir=None, label='boom-run', run_dir=err_root / 'run',
                             runtime_root=err_root, epoch=1, on_stale=lambda reason: None)
        err_handle.state = KeptRunState.ATTACHED
        err_handle.detach = AsyncMock(side_effect=RuntimeError("socket boom"))
        err_task = asyncio.create_task(asyncio.sleep(10))
        err_pool._tasks['boom-run'] = err_task
        err_pool._active['boom-run'] = SimpleNamespace(handle=err_handle)
        err_pool._recorders['boom-run'] = Mock()
        try:
            await err_pool.detach_kept(epoch=1, timeout=1)
        finally:
            err_task.cancel()
            await asyncio.gather(err_task, return_exceptions=True)
        err_handoff = kept_dirs.read_handoff(err_root)
        assert err_handoff is not None
        assert err_handoff["detached"] == []
        assert err_handoff["finishing"] == []
        assert err_handoff["other"] == {"error": ["boom-run"]}

        # 4) A completed run directory with controller_epoch >= epoch is NOT counted in finished_before_start.
        same_epoch_dir = tmp_path / keeper.RUNS_DIR / "run-same-epoch"
        same_epoch_dir.mkdir(parents=True)
        keeper.write_json(same_epoch_dir / keeper.STATE, {
            "format": keeper.STATE_FORMAT,
            "keeper_pid": 999998,
            "keeper_started": "2026-01-01T00:00:00Z",
            "child_pid": None,
            "child_started": None,
            "state": KeeperState.EXITED.value,
            "end_reason": EndReason.EXITED.value,
            "controller_epoch": 2,
            "socket": None,
        })
        keeper.write_json(same_epoch_dir / keeper.MANIFEST, {
            "manifest_version": 1,
            "record_id": 78,
        })
        fake_pool2 = SimpleNamespace(fetch=AsyncMock(return_value=[{"id": 78, "status": "completed"}]))
        scan2 = await kept_dirs.scan_at_start(tmp_path, epoch=2, resumable=(), pool=fake_pool2)
        assert scan2.finished_before_start == 0
        assert dict(scan2.ended) == {kept_dirs.Reason.NO_DETACH: 1}

    asyncio.run(asyncio.wait_for(run(), 5))
