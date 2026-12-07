"""A keepable run can finish after the drain snapshot and before detach."""

import asyncio
import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock

import pytest

from looper import components
from looper.agents import keeper
from looper.agents.agent_settings import AgentType
from looper.agents.bus import MessageBus
from looper.agents.drain import DrainScope, DrainState
from looper.agents.kept_run import DetachKind, KeptRun, KeptRunState
from looper.agents.message import planner_address
from looper.agents.runtimes import CLAUDE_CODE
from looper.agents.tiers.worker import RunReply, WorkerConfig, WorkerPool, WorkerProcess
from tests.runtime_model_helpers import builtin_launch


@pytest.fixture(scope='module', autouse=True)
def loaded_components():
    components.loaded_manifest()


def _handle(tmp_path, label):
    run_dir = tmp_path / label
    run_dir.mkdir()
    (run_dir / 'marker').write_text('keep')
    handle = KeptRun(CLAUDE_CODE, ['claude'], launch=builtin_launch(), cwd=tmp_path,
                     session_dir=None, label=label, run_dir=run_dir,
                     runtime_root=tmp_path, epoch=1, on_stale=lambda reason: None)
    handle.state = KeptRunState.ATTACHED
    handle._owns_dir = True
    handle._client.close = AsyncMock()
    handle._client.wait_closed = AsyncMock()
    return handle


def _pool(tmp_path, drain):
    pool = WorkerPool(config=WorkerConfig(), runtime_root=tmp_path, drain=drain)
    bus = MessageBus(runtime_root=tmp_path)
    pool._bus = bus
    return pool, bus


def _track(pool, handle, *, keepable):
    worker_id = handle._label
    process = WorkerProcess(
        worker_id=worker_id, task_id='step-1', plan_id='plan-1', handle=handle,
        role=AgentType.WORKER, parent_task_id='task-1', keepable=keepable,
        since=datetime.now(timezone.utc))
    pool._active[worker_id] = process
    pool._slots[worker_id] = (AgentType.WORKER, 'task-1')
    return process


def test_a_run_that_ends_after_the_drain_snapshot_is_recorded_before_release(tmp_path):
    """The result is stored before release deletes the directory. Events, not a sleep, close the gap."""

    async def run():
        drain = DrainState()
        pool, bus = _pool(tmp_path, drain)
        handle = _handle(tmp_path, 'window-run')
        released = asyncio.Event()
        real_release = type(handle).release

        def release():
            released.set()
            real_release(handle)

        handle.release = release
        process = _track(pool, handle, keepable=True)
        finish = asyncio.Event()

        async def execute():
            await finish.wait()
            return {'status': 'completed', 'summary': 'done'}

        reply = RunReply(planner_address('task-1'), 'window', {})
        task = asyncio.create_task(pool._finish_run(process, None, reply, execute))
        pool._tasks[process.worker_id] = task
        try:
            async with asyncio.timeout(5):
                status = drain.begin(DrainScope.TURNS)
                assert status['phase'] == 'drained'
                waiting = pool.drain_waiting()['runs']
                assert [row['worker_id'] for row in waiting] == ['window-run']
                assert waiting[0]['keepable'] is True
                parked = getattr(pool, '_handover_parked', None)
                waiters = [asyncio.create_task(released.wait())]
                if parked is not None:
                    waiters.append(asyncio.create_task(parked.wait()))
                finish.set()
                done, pending = await asyncio.wait(waiters, timeout=2, return_when=asyncio.FIRST_COMPLETED)
                for item in pending:
                    item.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                recorded = getattr(pool, '_finished_during_handover', {})
                assert 'window-run' in recorded, 'the run ended after the snapshot and its result was not recorded'
                assert recorded['window-run']['outcome'] == 'finished'
                assert recorded['window-run']['result']['summary'] == 'done'
                assert not released.is_set()
                assert (handle.run_dir / 'marker').is_file()
                assert done and parked is not None and parked.is_set()
                assert await pool.detach_kept(epoch=1, timeout=1) == {}
                census = json.loads((tmp_path / '.local' / 'kept-handover.json').read_text())
                assert census['detached'] == []
                assert census['finished'][0]['worker_id'] == 'window-run'
                assert census['finished'][0]['outcome'] == 'finished'
                assert census['finished'][0]['result'] == {'status': 'completed', 'summary': 'done'}
                await task
                assert released.is_set()
                assert not (handle.run_dir / 'marker').exists()
        finally:
            finish.set()
            snapshot_done = getattr(pool, '_snapshot_done', None)
            if snapshot_done is not None:
                snapshot_done.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await bus.shutdown()

    asyncio.run(run())


def test_a_run_still_running_is_detached_and_kept_for_adoption(tmp_path):
    async def run():
        drain = DrainState()
        pool, bus = _pool(tmp_path, drain)
        handle = _handle(tmp_path, 'live-run')
        handle._process.stdout.idle.set()
        handle._process.stdout.delivered = 7
        process = _track(pool, handle, keepable=True)
        pool._recorders[process.worker_id] = Mock()
        held = asyncio.Event()
        task = asyncio.create_task(held.wait())
        pool._tasks[process.worker_id] = task
        try:
            async with asyncio.timeout(5):
                assert drain.begin(DrainScope.TURNS)['phase'] == 'drained'
                assert pool.drain_waiting()['runs'][0]['keepable'] is True
                assert await pool.detach_kept(epoch=1, timeout=1) == {DetachKind.DETACHED: ['live-run']}
                assert handle.state is KeptRunState.DETACHED
                record = keeper.read_json(handle.run_dir / keeper.DETACH)
                assert record['epoch'] == 1 and record['consumed']['stdout'] == 7
                assert (handle.run_dir / 'marker').is_file()
                pool._recorders['live-run'].detach.assert_called_once()
        finally:
            held.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await bus.shutdown()

    asyncio.run(run())


def test_a_run_that_ended_before_the_snapshot_is_not_counted(tmp_path):
    async def run():
        drain = DrainState()
        pool, bus = _pool(tmp_path, drain)
        handle = _handle(tmp_path, 'ended-run')
        process = _track(pool, handle, keepable=True)

        async def execute():
            return {'status': 'completed', 'summary': 'already done'}

        reply = RunReply(planner_address('task-1'), 'ended', {})
        task = asyncio.create_task(pool._finish_run(process, None, reply, execute))
        pool._tasks[process.worker_id] = task
        task.add_done_callback(lambda _done: pool._cleanup_worker(process.worker_id))
        try:
            async with asyncio.timeout(5):
                await task
                assert process.worker_id not in pool._slots
                status = drain.begin(DrainScope.TURNS)
                assert status['phase'] == 'drained'
                assert pool.drain_waiting()['runs'] == []
                assert await pool.detach_kept(epoch=1, timeout=1) == {}
                assert not (handle.run_dir / 'marker').exists()
                census = tmp_path / '.local' / 'kept-handover.json'
                text = census.read_text() if census.is_file() else ''
                assert 'ended-run' not in text
        finally:
            await asyncio.gather(task, return_exceptions=True)
            await bus.shutdown()

    asyncio.run(run())
