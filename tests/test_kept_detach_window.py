"""A keepable run can finish after the drain snapshot and before detach."""

import asyncio
import json
import logging
import threading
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


def test_cancel_during_detach_clears_pins_and_finished_before_next_drain(tmp_path):
    from looper.agents.kept_run import DetachOutcome
    from looper.agents.tiers.worker import kept_handover_path

    async def run():
        drain = DrainState()
        pool, _ = _pool(tmp_path, drain)
        finished = _track(pool, _handle(tmp_path, 'old-finished'), keepable=True)
        active = _handle(tmp_path, 'old-active')
        _track(pool, active, keepable=True)
        entered, release = asyncio.Event(), asyncio.Event()

        async def detach(**_kwargs):
            entered.set()
            await release.wait()
            return DetachOutcome(DetachKind.DETACHED)

        active.detach = detach
        pool._recorders['old-active'] = Mock()
        held = asyncio.create_task(asyncio.Event().wait())
        pool._tasks['old-active'] = held
        drain.begin(DrainScope.TURNS)
        finished.result = {'status': 'completed'}
        pool._remember_finished(finished)
        detaching = asyncio.create_task(pool.detach_kept(epoch=1))
        try:
            async with asyncio.timeout(5):
                await entered.wait()
                drain.cancel()
                assert pool._handover_pins == set()
                assert pool._finished_during_handover == {}
                pool._active.clear()
                drain.begin(DrainScope.TURNS)
                assert pool._handover_pins == set()
                assert pool._finished_during_handover == {}
                _track(pool, _handle(tmp_path, 'new-run'), keepable=True)
                drain.snapshot()
                release.set()
                await detaching
                assert not kept_handover_path(tmp_path).exists()
                assert not pool._snapshot_done.is_set()
                assert pool._handover_census([]) == ([], [{'worker_id': 'new-run', 'outcome': 'no_result'}])
        finally:
            release.set()
            held.cancel()
            await asyncio.gather(detaching, held, return_exceptions=True)

    asyncio.run(run())


def test_unpinned_old_outcome_does_not_count_in_kept_before(tmp_path):
    from looper.agents.tiers.worker import HandoverOutcome

    drain = DrainState()
    pool, _ = _pool(tmp_path, drain)
    _track(pool, _handle(tmp_path, 'new-run'), keepable=True)
    drain.begin(DrainScope.TURNS)
    pool._unresolved_during_handover['old-run'] = HandoverOutcome.NO_RESULT
    pool._write_kept_handover(['new-run'])
    census = json.loads((tmp_path / '.local' / 'kept-handover.json').read_text())
    assert len(census['detached']) + len(census['unresolved']) == 1


@pytest.mark.parametrize('change', ['cancel', 'replace'])
def test_restart_delivers_finished_result_after_drain_changes(tmp_path, change):
    from looper.agents.kept_run import AdoptOutcome, AdoptResult
    from looper.agents.message import MessageEnvelope, MessageType
    from looper.agents.tiers.planner import PlanStep, PlannerAgent, TaskPlan
    from looper.agents.tiers.worker import adopt_finished, kept_handover_path, read_kept_handover

    async def run():
        drain = DrainState()
        pool, bus = _pool(tmp_path, drain)
        finished = _track(pool, _handle(tmp_path, 'finished-run'), keepable=True)
        live = _handle(tmp_path, 'live-run')
        _track(pool, live, keepable=True)
        busy = _handle(tmp_path, 'busy-run')
        busy._ending = True
        _track(pool, busy, keepable=True)
        live._process.stdout.idle.set()
        entered, release, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def close_transport():
            entered.set()
            await release.wait()

        live._client.close = close_transport
        pool._recorders['live-run'] = Mock()
        held = asyncio.create_task(asyncio.Event().wait())
        pool._tasks['live-run'] = held
        busy_task = asyncio.create_task(asyncio.Event().wait())
        pool._tasks['busy-run'] = busy_task
        pool._recorders['busy-run'] = Mock()

        async def execute():
            await finish.wait()
            return {'status': 'completed', 'summary': 'done'}

        reply = RunReply(planner_address('task-1'), 'window', {})
        worker = asyncio.create_task(pool._finish_run(finished, None, reply, execute))
        pool._tasks['finished-run'] = worker
        detaching = None
        try:
            async with asyncio.timeout(5):
                assert drain.begin(DrainScope.TURNS)['phase'] == 'drained'
                finish.set()
                await pool._handover_parked.wait()
                detaching = asyncio.create_task(pool.detach_kept(epoch=1))
                await entered.wait()
                assert (live.run_dir / keeper.DETACH).is_file()
                pool._slots.pop('busy-run')
                if change == 'cancel':
                    drain.cancel()
                else:
                    drain.begin(DrainScope.TURNS)
                release.set()
                grouped = await detaching
                assert grouped[DetachKind.DETACHED] == ['live-run']
                assert grouped[DetachKind.BUSY] == ['busy-run']
                assert pool._unresolved_during_handover == {}
                await worker
                if change == 'replace':
                    # Publishing the replacement's own census must preserve undelivered results.
                    await pool.detach_kept(epoch=1)
                path = kept_handover_path(tmp_path)
                record = read_kept_handover(path)
                assert record is not None
                assert record['unresolved'] == []

                delivered, redispatched = AsyncMock(), AsyncMock()

                async def restart():
                    new_pool = WorkerPool(config=WorkerConfig(), runtime_root=tmp_path)
                    new_pool.load_kept_handover()

                    async def adopt(run_id, hold):
                        return adopt_finished(new_pool, run_id, hold) or AdoptResult(AdoptOutcome.NOT_CANDIDATE)

                    planner = PlannerAgent(task_id='task-1', runtime_root=tmp_path, adopter=adopt)
                    planner._bus = bus
                    planner._activity = AsyncMock()
                    planner._handle_work_result = delivered
                    planner._dispatch_step = redispatched
                    planner._dispatch_ready = AsyncMock()
                    planner._report_progress = AsyncMock()
                    step = PlanStep(step_id='step-1', index=0, instruction='finish held work',
                                    status='dispatched', worker_id='finished-run')
                    planner._plan = TaskPlan('plan-1', 'goal', 'resume', str(tmp_path),
                                             steps=[step], status='executing')
                    await planner._resume(MessageEnvelope.create(
                        source=planner_address('old'), target=planner.agent_address,
                        message_type=MessageType.TASK_RESUME, payload={}))

                await restart()
                delivered.assert_awaited_once()
                assert delivered.await_args.args[0].payload['summary'] == 'done'
                redispatched.assert_not_awaited()
                assert not path.exists()
        finally:
            release.set()
            finish.set()
            pool._snapshot_done.set()
            tasks = [held, busy_task, worker] + ([detaching] if detaching is not None else [])
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await bus.shutdown()

    asyncio.run(run())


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


def _handover_record(worker_id):
    return {'worker_id': worker_id, 'outcome': 'finished', 'role': 'worker', 'task_id': 'step-1',
            'plan_id': 'plan-1', 'parent_task_id': 'task-1', 'message_type': 'work_result',
            'result': {'status': 'completed', 'summary': 'done'}}


def test_every_pinned_run_lands_in_one_typed_bucket(tmp_path):
    """Detached, busy and a failed detach are three outcomes. The return value stays DetachKind groups."""
    from looper.agents.kept_run import DetachOutcome

    async def run():
        drain = DrainState()
        pool, bus = _pool(tmp_path, drain)
        busy = _handle(tmp_path, 'busy-run')
        failed = _handle(tmp_path, 'failed-run')
        live = _handle(tmp_path, 'live-run')
        busy.detach = AsyncMock(return_value=DetachOutcome(DetachKind.BUSY))
        failed.detach = AsyncMock(side_effect=RuntimeError('boom'))
        live._process.stdout.idle.set()
        live._process.stdout.delivered = 3
        tasks = []
        for handle in (busy, failed, live):
            process = _track(pool, handle, keepable=True)
            pool._recorders[process.worker_id] = Mock()
            held = asyncio.Event()
            task = asyncio.create_task(held.wait())
            pool._tasks[process.worker_id] = task
            tasks.append((held, task))
        try:
            async with asyncio.timeout(5):
                assert drain.begin(DrainScope.TURNS)['phase'] == 'drained'
                grouped = await pool.detach_kept(epoch=1, timeout=1)
                assert grouped == {DetachKind.DETACHED: ['live-run'], DetachKind.BUSY: ['busy-run']}
                census = json.loads((tmp_path / '.local' / 'kept-handover.json').read_text())
                unresolved = {item['worker_id']: item['outcome'] for item in census['unresolved']}
                assert unresolved == {'busy-run': 'busy', 'failed-run': 'detach_failed'}
                assert census['detached'] == ['live-run'] and census['finished'] == []
                names = set(census['detached']) | {item['worker_id'] for item in census['finished']} | set(unresolved)
                assert names == {'busy-run', 'failed-run', 'live-run'}
        finally:
            for held, task in tasks:
                held.set()
                task.cancel()
            await asyncio.gather(*(task for _, task in tasks), return_exceptions=True)
            await bus.shutdown()

    asyncio.run(run())


def test_a_pinned_run_that_ends_without_a_result_is_no_result(tmp_path):
    async def run():
        drain = DrainState()
        pool, bus = _pool(tmp_path, drain)
        handle = _handle(tmp_path, 'empty-run')
        process = _track(pool, handle, keepable=True)
        started = asyncio.Event()

        async def execute():
            started.set()
            await asyncio.Event().wait()
            return {'status': 'completed', 'summary': 'should not be stored'}

        reply = RunReply(planner_address('task-1'), 'empty', {})
        task = asyncio.create_task(pool._finish_run(process, None, reply, execute))
        pool._tasks[process.worker_id] = task
        try:
            async with asyncio.timeout(5):
                await started.wait()
                assert drain.begin(DrainScope.TURNS)['phase'] == 'drained'
                task.cancel()
                await pool._handover_parked.wait()
                assert pool._unresolved_during_handover['empty-run'].value == 'no_result'
                assert 'empty-run' not in pool._finished_during_handover
                assert await pool.detach_kept(epoch=1, timeout=1) == {}
                census = json.loads((tmp_path / '.local' / 'kept-handover.json').read_text())
                assert census['unresolved'] == [{'worker_id': 'empty-run', 'outcome': 'no_result'}]
                assert census['detached'] == [] and census['finished'] == []
        finally:
            pool._snapshot_done.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await bus.shutdown()

    asyncio.run(run())


def test_finishing_cleanup_that_exceeds_the_budget_is_unresolved(tmp_path, monkeypatch):
    from looper.agents.tiers import worker as worker_mod

    monkeypatch.setattr(worker_mod, 'KEPT_DETACH_BUDGET_SEC', 0.05)

    async def run():
        drain = DrainState()
        pool, bus = _pool(tmp_path, drain)
        handle = _handle(tmp_path, 'finishing-run')
        process = _track(pool, handle, keepable=True)
        held = asyncio.Event()
        task = asyncio.create_task(held.wait())
        pool._tasks[process.worker_id] = task
        try:
            async with asyncio.timeout(5):
                assert drain.begin(DrainScope.TURNS)['phase'] == 'drained'
                grouped = await pool.detach_kept(epoch=1, timeout=1)
                assert grouped.get(DetachKind.FINISHING) == ['finishing-run']
                census = json.loads((tmp_path / '.local' / 'kept-handover.json').read_text())
                assert census['unresolved'] == [{'worker_id': 'finishing-run', 'outcome': 'finishing'}]
                assert census['detached'] == [] and census['finished'] == []
        finally:
            held.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await bus.shutdown()

    asyncio.run(run())


def test_ended_and_lost_handles_are_not_keepable_or_pinned(tmp_path):
    async def run():
        drain = DrainState()
        pool, bus = _pool(tmp_path, drain)
        ended = _handle(tmp_path, 'ended-handle')
        ended.state = KeptRunState.ENDED
        lost = _handle(tmp_path, 'lost-handle')
        lost.state = KeptRunState.LOST
        attached = _handle(tmp_path, 'attached-handle')
        for handle in (ended, lost, attached):
            _track(pool, handle, keepable=True)
        held = asyncio.Event()
        task = asyncio.create_task(held.wait())
        pool._tasks['attached-handle'] = task
        try:
            async with asyncio.timeout(5):
                status = drain.begin(DrainScope.TURNS)
                waiting = {row['worker_id']: row['keepable'] for row in pool.drain_waiting()['runs']}
                assert waiting == {'ended-handle': False, 'lost-handle': False, 'attached-handle': True}
                assert status['phase'] == 'draining'
                assert pool._handover_pins == set()
                assert drain.poll(pin_keepable=True)['phase'] == 'draining'
                assert pool._handover_pins == {'attached-handle'}
        finally:
            held.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await bus.shutdown()

    asyncio.run(run())


def test_cancelling_the_snapshot_wait_still_releases_the_directory(tmp_path):
    async def run():
        drain = DrainState()
        pool, bus = _pool(tmp_path, drain)
        handle = _handle(tmp_path, 'cancel-run')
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

        reply = RunReply(planner_address('task-1'), 'cancel', {})
        task = asyncio.create_task(pool._finish_run(process, None, reply, execute))
        pool._tasks[process.worker_id] = task
        try:
            async with asyncio.timeout(5):
                assert drain.begin(DrainScope.TURNS)['phase'] == 'drained'
                finish.set()
                await pool._handover_parked.wait()
                assert not released.is_set()
                assert (handle.run_dir / 'marker').is_file()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                assert released.is_set()
                assert not (handle.run_dir / 'marker').exists()
        finally:
            finish.set()
            pool._snapshot_done.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await bus.shutdown()

    asyncio.run(run())


def test_detach_waits_for_a_parked_release(tmp_path):
    async def run():
        drain = DrainState()
        pool, bus = _pool(tmp_path, drain)
        handle = _handle(tmp_path, 'parked-run')
        started = asyncio.Event()
        gate = threading.Event()
        loop = asyncio.get_running_loop()
        real_release = type(handle).release

        def release():
            loop.call_soon_threadsafe(started.set)
            assert gate.wait(5)
            real_release(handle)

        handle.release = release
        process = _track(pool, handle, keepable=True)
        finish = asyncio.Event()

        async def execute():
            await finish.wait()
            return {'status': 'completed', 'summary': 'done'}

        reply = RunReply(planner_address('task-1'), 'parked', {})
        task = asyncio.create_task(pool._finish_run(process, None, reply, execute))
        pool._tasks[process.worker_id] = task
        detach_task = None
        try:
            async with asyncio.timeout(5):
                assert drain.begin(DrainScope.TURNS)['phase'] == 'drained'
                finish.set()
                await pool._handover_parked.wait()
                detach_task = asyncio.create_task(pool.detach_kept(epoch=1, timeout=1))
                await started.wait()
                assert not detach_task.done()
                gate.set()
                await detach_task
                assert not (handle.run_dir / 'marker').exists()
        finally:
            gate.set()
            finish.set()
            pool._snapshot_done.set()
            task.cancel()
            if detach_task is not None:
                detach_task.cancel()
            await asyncio.gather(task, *( [detach_task] if detach_task is not None else []), return_exceptions=True)
            await bus.shutdown()

    asyncio.run(run())


def test_a_parked_release_that_exceeds_the_budget_is_logged(tmp_path, monkeypatch, caplog):
    from looper.agents.tiers import worker as worker_mod

    monkeypatch.setattr(worker_mod, 'KEPT_DETACH_BUDGET_SEC', 0.05)
    caplog.set_level(logging.WARNING, logger='looper.agents.tiers.worker')

    async def run():
        drain = DrainState()
        pool, bus = _pool(tmp_path, drain)
        handle = _handle(tmp_path, 'slow-release')
        gate = threading.Event()
        real_release = type(handle).release

        def release():
            gate.wait(5)
            real_release(handle)

        handle.release = release
        process = _track(pool, handle, keepable=True)
        finish = asyncio.Event()

        async def execute():
            await finish.wait()
            return {'status': 'completed', 'summary': 'done'}

        reply = RunReply(planner_address('task-1'), 'slow', {})
        task = asyncio.create_task(pool._finish_run(process, None, reply, execute))
        pool._tasks[process.worker_id] = task
        try:
            async with asyncio.timeout(5):
                assert drain.begin(DrainScope.TURNS)['phase'] == 'drained'
                finish.set()
                await pool._handover_parked.wait()
                await pool.detach_kept(epoch=1, timeout=1)
        finally:
            gate.set()
            finish.set()
            pool._snapshot_done.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await bus.shutdown()

    asyncio.run(run())
    assert any('exceeded the' in record.message and 'no_detach' in record.message for record in caplog.records)


def test_finished_handover_is_removed_only_after_delivery(tmp_path):
    from looper.agents.tiers.worker import acknowledge_kept_result, kept_handover_path, write_kept_handover

    finished = _handover_record('ended-in-window')
    write_kept_handover(tmp_path, 7, ['live-run'], [finished], [])
    pool = WorkerPool(config=WorkerConfig(), runtime_root=tmp_path)
    pool.load_kept_handover()
    path = kept_handover_path(tmp_path)
    assert path.is_file()
    assert pool.peek_finished('ended-in-window')['result']['summary'] == 'done'
    acknowledge_kept_result(tmp_path, 'ended-in-window')
    assert not path.exists()


def test_adopt_finished_checks_the_step_hold(tmp_path):
    from looper.agents.kept_run import AdoptFailure, AdoptOutcome, RunHold
    from looper.agents.tiers.worker import adopt_finished

    pool = WorkerPool(config=WorkerConfig(), runtime_root=tmp_path)
    pool._handover_results['ended-in-window'] = _handover_record('ended-in-window')
    mismatch = adopt_finished(pool, 'ended-in-window', RunHold('other-task', 'step-1', AgentType.WORKER))
    assert mismatch is not None
    assert mismatch.outcome is AdoptOutcome.FAILED
    assert mismatch.failure is AdoptFailure.HOLD_MISMATCH
    assert pool.peek_finished('ended-in-window') is not None
    matched = adopt_finished(pool, 'ended-in-window', RunHold('task-1', 'step-1', AgentType.WORKER))
    assert matched is not None and matched.outcome is AdoptOutcome.FINISHED
    assert pool.peek_finished('ended-in-window') is None
