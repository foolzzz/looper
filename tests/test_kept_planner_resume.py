"""A resumed Planner adopts held runs before considering a new dispatch."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.db.activity import ActivityCategory
from looper.agents.agent_settings import AgentType
from looper.agents.kept_run import AdoptFailure, AdoptOutcome, AdoptResult, RunHold
from looper.agents.message import MessageEnvelope, MessageType, planner_address, worker_address
from looper.agents.tiers.planner import PlanStep, PlannerAgent, ReviewStage, StepReviewRole, TaskPlan


def test_restart_after_finished_delivery_before_handover_removal(tmp_path, monkeypatch):
    from looper.agents.tiers import planner as planner_module
    from looper.agents.tiers.worker import WorkerConfig, WorkerPool, adopt_finished, kept_handover_path, write_kept_handover

    record = {'worker_id': 'worker-original', 'outcome': 'finished', 'role': 'worker',
              'task_id': 'step-resume', 'plan_id': 'plan-1', 'parent_task_id': 'task-resume',
              'message_type': 'work_result', 'result': {'status': 'completed', 'summary': 'done'}}
    write_kept_handover(tmp_path, 7, [], [record])
    destination = AsyncMock()

    class ProcessDied(Exception):
        pass

    def die_before_removal(*args):
        raise ProcessDied

    async def start():
        pool = WorkerPool(config=WorkerConfig(), runtime_root=tmp_path)
        pool.load_kept_handover()

        async def adopt(run_id, hold):
            return adopt_finished(pool, run_id, hold)

        planner = PlannerAgent(task_id='task-resume', runtime_root=tmp_path, adopter=adopt)
        planner._bus = SimpleNamespace()
        planner._activity = AsyncMock()
        planner._handle_work_result = destination
        planner._dispatch_ready = AsyncMock()
        planner._report_progress = AsyncMock()
        step = PlanStep(step_id='step-resume', index=0, instruction='finish held work', status='dispatched',
                        worker_id='worker-original')
        planner._plan = TaskPlan('plan-1', 'goal-resume', 'resume work', str(tmp_path),
                                 steps=[step], status='executing')
        await planner._resume(MessageEnvelope.create(source=planner_address('old'), target=planner.agent_address,
                                                     message_type=MessageType.TASK_RESUME, payload={}))

    with monkeypatch.context() as patch:
        patch.setattr(planner_module, 'acknowledge_kept_result', die_before_removal)
        with pytest.raises(ProcessDied):
            asyncio.run(start())
    assert kept_handover_path(tmp_path).exists()
    asyncio.run(start())
    assert destination.await_count == 1
    assert not kept_handover_path(tmp_path).exists()


def test_a_run_that_finished_before_detach_delivers_its_result(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger='looper.agents.tiers.planner')

    async def run():
        handover = {'worker_id': 'worker-original', 'outcome': 'finished', 'role': 'worker',
                    'task_id': 'step-resume', 'plan_id': 'plan-1', 'parent_task_id': 'task-resume',
                    'message_type': 'work_result', 'result': {'status': 'completed', 'summary': 'done'}}
        adopter = AsyncMock(return_value=AdoptResult(AdoptOutcome.FINISHED, handover=handover))
        planner = PlannerAgent(task_id='task-resume', runtime_root=tmp_path, adopter=adopter)
        planner._bus = SimpleNamespace()
        planner._activity = AsyncMock()
        planner._handle_work_result = AsyncMock()
        planner._dispatch_step = AsyncMock()
        planner._dispatch_ready = AsyncMock()
        planner._report_progress = AsyncMock()
        step = PlanStep(step_id='step-resume', index=0, instruction='finish the held work', status='dispatched',
                        worker_id='worker-original')
        planner._plan = SimpleNamespace(status='executing', steps=[step], has_failed=False, is_complete=False,
                                        progress_summary=lambda: 'running')
        await planner._resume(MessageEnvelope.create(
            source=planner_address('old'), target=planner.agent_address,
            message_type=MessageType.TASK_RESUME, payload={}))
        planner._dispatch_step.assert_not_awaited()
        delivered = planner._handle_work_result.await_args.args[0]
        assert delivered.message_type is MessageType.WORK_RESULT
        assert delivered.source.agent_id == 'worker-original'
        assert delivered.payload['task_id'] == 'step-resume'
        assert delivered.payload['summary'] == 'done'
        planner._activity.assert_any_await(
            'phase', 'Worker worker-original finished before detach; delivering its result',
            worker='worker-original', category=ActivityCategory.PROGRESS)

    asyncio.run(run())
    assert any('run worker-original finished before detach; delivering its result' in record.message
               for record in caplog.records)


def test_resume_logs_the_actions_taken_from_the_saved_plan(tmp_path, agent_db, caplog):
    from looper.agents.tiers.planner_protocol import Decision, DecisionReply

    caplog.set_level(logging.INFO, logger='looper.agents.tiers.planner')

    async def run():
        async def adopt(run_id, hold):
            return AdoptResult(AdoptOutcome.ADOPTED if run_id.endswith('held') else AdoptOutcome.NOT_CANDIDATE)

        planner = PlannerAgent(task_id='task-resume', runtime_root=tmp_path, adopter=adopt)
        planner._bus = SimpleNamespace(publish=AsyncMock())
        planner._ask = AsyncMock(return_value=DecisionReply(Decision.ACCEPT, '', '', (), 'accepted'))
        steps = [PlanStep(step_id=f'step-{i}', index=i, instruction='finish the change', status=status,
                          worker_id=f'worker-{suffix}', reviewer_id=f'reviewer-{suffix}',
                          result={'status': 'completed'})
                 for i, (status, suffix) in enumerate([
                     ('dispatched', 'repeat'), ('completed', 'repeat'),
                     ('dispatched', 'held'), ('completed', 'held'), ('deciding', 'decide')])]
        planner._plan = TaskPlan('plan-resume', 'goal-resume', 'finish the change', str(tmp_path),
                                 steps=steps, status='executing')
        await planner._resume(MessageEnvelope.create(
            source=planner_address('old'), target=planner.agent_address,
            message_type=MessageType.TASK_RESUME, payload={}))
        messages = [call.args[0] for call in planner._bus.publish.await_args_list]
        assert sum(message.message_type is MessageType.WORK_ITEM for message in messages) == 1
        assert sum(message.message_type is MessageType.VERIFY_REQUEST for message in messages) == 1
        assert planner._adopted_runs == {'worker-held', 'reviewer-held'}
        assert steps[-1].status == 'verified'

    asyncio.run(asyncio.wait_for(run(), 5))
    summaries = [record.message for record in caplog.records if 'resumed from its saved plan:' in record.message]
    assert summaries == ['planner task-resume resumed from its saved plan: 2 step(s) re-dispatched, '
                         '2 run(s) adopted, 1 decision(s) resumed']


@pytest.mark.parametrize('review', [False, True])
@pytest.mark.parametrize('outcome', list(AdoptOutcome) + [None])
def test_resume_adopts_or_repeats_the_same_attempt(tmp_path, caplog, review, outcome):
    caplog.set_level(logging.INFO, logger='looper.agents.tiers.planner')
    async def run():
        failure = AdoptFailure.LOG_SHORT if outcome is AdoptOutcome.FAILED else None
        adopter = AsyncMock(return_value=AdoptResult(outcome, failure)) if outcome is not None else None
        planner = PlannerAgent(task_id='task-resume', runtime_root=tmp_path, adopter=adopter)
        planner._bus = SimpleNamespace()
        step = PlanStep(step_id='step-resume', index=0, instruction='finish the held work',
                        status='completed' if review else 'dispatched',
                        worker_id='worker-original', reviewer_id='reviewer-original')
        planner._plan = SimpleNamespace(status='executing', steps=[step], has_failed=False, is_complete=False,
                                        progress_summary=lambda: 'running')
        planner._activity = AsyncMock()
        planner._dispatch_step = AsyncMock()
        planner._spawn_reviewer = AsyncMock()
        planner._dispatch_ready = AsyncMock()
        planner._report_progress = AsyncMock()
        envelope = MessageEnvelope.create(source=planner_address('old'), target=planner.agent_address,
                                          message_type=MessageType.TASK_RESUME, payload={})
        await planner._resume(envelope)
        run_id = 'reviewer-original' if review else 'worker-original'
        if adopter is not None:
            adopter.assert_awaited_once_with(run_id, RunHold('task-resume', 'step-resume',
                                                   AgentType.REVIEWER if review else AgentType.WORKER))
        dispatch = planner._spawn_reviewer if review else planner._dispatch_step
        role = 'Reviewer' if review else 'Worker'
        if outcome is AdoptOutcome.ADOPTED:
            dispatch.assert_not_awaited()
            planner._activity.assert_any_await('phase', f'{role} {run_id} carried on across the restart', worker=run_id,
                                              category=ActivityCategory.PROGRESS)
            # Expiring a different run can send TASK_RESUME again without restarting this one.
            await planner._resume(envelope)
            adopter.assert_awaited_once()
            dispatch.assert_not_awaited()
            summaries = [record.message for record in caplog.records if 'resumed from its saved plan:' in record.message]
            assert summaries == [
                'planner task-resume resumed from its saved plan: 0 step(s) re-dispatched, '
                f'{adopted} run(s) adopted, 0 decision(s) resumed' for adopted in (1, 0)]
        elif outcome is AdoptOutcome.END_PENDING:
            dispatch.assert_not_awaited()
            assert run_id in planner._ending_runs
            # Cleanup releases only this run; another step can already be running or awaiting a decision.
            planner._plan.steps.extend([
                PlanStep(step_id='step-other', index=1, instruction='finish independent work',
                         status='dispatched', worker_id='worker-other'),
                PlanStep(step_id='step-deciding', index=2, instruction='decide on saved work', status='deciding'),
            ])
            planner._decide_again = AsyncMock()
            adopter.return_value = AdoptResult(AdoptOutcome.NOT_CANDIDATE)
            await planner._resume(MessageEnvelope.create(
                source=worker_address('pool'), target=planner.agent_address,
                message_type=MessageType.TASK_RESUME, payload={'ended_run_id': run_id}))
            dispatch.assert_awaited_once_with(planner._plan, step, same_attempt=True)
            other_dispatch = planner._dispatch_step if review else planner._spawn_reviewer
            other_dispatch.assert_not_awaited()
            planner._decide_again.assert_not_awaited()
            assert run_id not in planner._ending_runs
        else:
            dispatch.assert_awaited_once_with(planner._plan, step, same_attempt=True)
            if outcome is AdoptOutcome.FAILED:
                planner._activity.assert_any_await('phase', f'{role} {run_id} could not carry on across the restart '
                                                  '(log_short); running the step again', worker=run_id,
                                                  category=ActivityCategory.PROGRESS)

    asyncio.run(run())


@pytest.mark.parametrize('stage', [ReviewStage.BUILTIN, ReviewStage.ROLE])
@pytest.mark.parametrize('review_first', [False, True])
def test_parallel_adopted_results_enforce_the_task_cap_after_the_last_run(
    tmp_path, monkeypatch, agent_db, stage, review_first,
):
    from looper.agents.project_execution import ProjectExecution
    from looper.agents.tiers.planner_protocol import Decision, DecisionReply
    from looper.db import llm_records

    async def run():
        planner = PlannerAgent(task_id='task-resume', runtime_root=tmp_path,
                               adopter=AsyncMock(return_value=AdoptResult(AdoptOutcome.ADOPTED)))
        planner._bus = SimpleNamespace(publish=AsyncMock(), request=AsyncMock(
            return_value=SimpleNamespace(payload={'killed': False})))
        planner._execution = ProjectExecution(task_budget_usd=1)
        planner._ask = AsyncMock(return_value=DecisionReply(Decision.ACCEPT, '', '', (), 'accepted'))
        reviewing = PlanStep(
            step_id='step-review', index=0, instruction='review the change', status='completed',
            worker_id='worker-review', reviewer_id='reviewer-original', review=True,
            result={'status': 'completed'}, review_stage=stage,
            review_position=0 if stage is ReviewStage.ROLE else None,
            review_roles=[StepReviewRole('security'), StepReviewRole('style')])
        working = PlanStep(step_id='step-work', index=1, instruction='finish independent work',
                           status='dispatched', worker_id='worker-original')
        plan = planner._plan = TaskPlan('plan-resume', 'goal-resume', 'check the change', str(tmp_path),
                                        steps=[reviewing, working], status='executing')
        monkeypatch.setattr(llm_records, 'task_costs', AsyncMock(return_value={'task-resume': {'cost_usd': 1}}))
        await planner._handle(MessageEnvelope.create(
            source=planner_address('old'), target=planner.agent_address,
            message_type=MessageType.TASK_RESUME, payload={}))
        assert planner._adopted_runs == {'reviewer-original', 'worker-original'}

        review_result = MessageEnvelope.create(
            source=worker_address('reviewer-original'), target=planner.agent_address,
            message_type=MessageType.VERIFY_RESULT,
            payload={'task_id': reviewing.step_id, 'passed': True, 'summary': 'checks passed'})
        work_result = MessageEnvelope.create(
            source=worker_address('worker-original'), target=planner.agent_address,
            message_type=MessageType.WORK_RESULT,
            payload={'task_id': working.step_id, 'status': 'completed', 'summary': 'work completed'})
        first, last = (review_result, work_result) if review_first else (work_result, review_result)
        await planner._handle(first)
        assert plan.status == 'executing'  # The other adopted run must be allowed to finish.
        await planner._handle(last)

        assert working.status == 'verified'
        verdict = reviewing.result['verify_passed'] if stage is ReviewStage.BUILTIN else \
            reviewing.result['role_reviews'][0]['passed']
        assert verdict is True
        assert plan.status == 'failed'
        assert agent_db.store.plans['task-resume']['status'] == 'failed'
        assert agent_db.store.steps['task-resume'][working.step_id]['status'] == 'verified'
        messages = [call.args[0] for call in planner._bus.publish.await_args_list]
        assert not any(message.message_type is MessageType.VERIFY_REQUEST for message in messages)
        assert messages[-1].payload['fail_kind'] == 'task_budget'

    asyncio.run(run())


@pytest.mark.parametrize('enabled', [False, True])
@pytest.mark.parametrize('status', ['deciding', 'dispatched'])
def test_resume_checks_the_budget_before_any_new_decision_or_dispatch(
    tmp_path, monkeypatch, agent_db, caplog, enabled, status,
):
    from looper.agents.project_execution import ProjectExecution
    from looper.db import llm_records

    caplog.set_level(logging.INFO, logger='looper.agents.tiers.planner')

    async def run():
        adopter = AsyncMock(return_value=AdoptResult(AdoptOutcome.NOT_CANDIDATE)) if enabled else None
        planner = PlannerAgent(task_id='task-resume', runtime_root=tmp_path, adopter=adopter)
        planner._bus = SimpleNamespace(publish=AsyncMock(), request=AsyncMock(
            return_value=SimpleNamespace(payload={'killed': False})))
        planner._execution = ProjectExecution(task_budget_usd=1)
        step = PlanStep(step_id='step-resume', index=0, instruction='finish the change', status=status,
                        worker_id='worker-original', result={'status': 'completed'})
        plan = planner._plan = TaskPlan('plan-resume', 'goal-resume', 'finish the change', str(tmp_path),
                                        steps=[step], status='executing')
        costs = AsyncMock(return_value={'task-resume': {'cost_usd': 2}})
        monkeypatch.setattr(llm_records, 'task_costs', costs)
        planner._decide_again = AsyncMock()
        planner._dispatch_step = AsyncMock()
        await planner._handle(MessageEnvelope.create(
            source=planner_address('old'), target=planner.agent_address,
            message_type=MessageType.TASK_RESUME, payload={}))
        costs.assert_awaited()
        planner._decide_again.assert_not_awaited()
        planner._dispatch_step.assert_not_awaited()
        assert plan.status == 'failed'
        assert agent_db.store.plans['task-resume']['status'] == 'failed'
        if adopter is not None:
            assert adopter.await_count == (1 if status == 'dispatched' else 0)

    asyncio.run(run())
    assert any(record.message == 'planner task-resume resumed from its saved plan: 0 step(s) re-dispatched, '
               '0 run(s) adopted, 0 decision(s) resumed' for record in caplog.records)


@pytest.mark.parametrize('review', [False, True])
def test_the_task_cap_blocks_new_work_without_ending_an_adopted_run(tmp_path, monkeypatch, review):
    from looper.agents.project_execution import ProjectExecution
    from looper.db import llm_records

    async def run():
        planner = PlannerAgent(task_id='task-resume', runtime_root=tmp_path)
        planner._execution = ProjectExecution(task_budget_usd=1)
        running = SimpleNamespace(status='completed' if review else 'dispatched',
                                  worker_id='worker-original', reviewer_id='reviewer-original')
        plan = SimpleNamespace(status='executing', steps=[running])
        planner._adopted_runs.add('reviewer-original' if review else 'worker-original')
        planner._stop_at_budget = AsyncMock()
        monkeypatch.setattr(llm_records, 'task_costs', AsyncMock(return_value={'task-resume': {'cost_usd': 2}}))
        assert not await planner._within_budget(plan)
        planner._stop_at_budget.assert_not_awaited()
        # Once the carried-on result has been accepted, ordinary task-cap stopping applies again.
        running.status = 'verified'
        assert not await planner._within_budget(plan)
        planner._stop_at_budget.assert_awaited_once_with(plan, 2, 1)

    asyncio.run(run())


@pytest.mark.parametrize('stage', [ReviewStage.BUILTIN, ReviewStage.ROLE])
def test_an_adopted_review_reaching_the_task_cap_stops_before_the_next_review(
    tmp_path, monkeypatch, agent_db, stage,
):
    from looper.agents.project_execution import ProjectExecution
    from looper.db import llm_records

    async def run():
        planner = PlannerAgent(task_id='task-resume', runtime_root=tmp_path,
                               adopter=AsyncMock(return_value=AdoptResult(AdoptOutcome.ADOPTED)))
        planner._bus = SimpleNamespace(publish=AsyncMock(), request=AsyncMock(
            return_value=SimpleNamespace(payload={'killed': False})))
        planner._execution = ProjectExecution(task_budget_usd=1)
        step = PlanStep(step_id='step-resume', index=0, instruction='check the change', status='completed',
                        worker_id='worker-original', reviewer_id='reviewer-original', review=True,
                        result={'status': 'completed'}, review_stage=stage,
                        review_position=0 if stage is ReviewStage.ROLE else None,
                        review_roles=[StepReviewRole('security'), StepReviewRole('style')])
        plan = planner._plan = TaskPlan('plan-resume', 'goal-resume', 'check the change', str(tmp_path),
                                        steps=[step], status='executing')
        monkeypatch.setattr(llm_records, 'task_costs', AsyncMock(return_value={'task-resume': {'cost_usd': 1}}))
        await planner._handle(MessageEnvelope.create(
            source=planner_address('old'), target=planner.agent_address,
            message_type=MessageType.TASK_RESUME, payload={}))
        assert step.reviewer_id in planner._adopted_runs

        # A stale result must not retire the Reviewer still running across the restart.
        for source in ('reviewer-stale', 'reviewer-original'):
            await planner._handle(MessageEnvelope.create(
                source=worker_address(source), target=planner.agent_address,
                message_type=MessageType.VERIFY_RESULT,
                payload={'task_id': step.step_id, 'passed': True, 'summary': 'checks passed'}))
            if source == 'reviewer-stale':
                assert plan.status == 'executing'
                assert step.reviewer_id in planner._adopted_runs

        assert plan.status == 'failed'
        assert step.reviewer_id not in planner._adopted_runs
        verdict = step.result['verify_passed'] if stage is ReviewStage.BUILTIN else step.result['role_reviews'][0]['passed']
        assert verdict is True
        messages = [call.args[0] for call in planner._bus.publish.await_args_list]
        assert not any(message.message_type is MessageType.VERIFY_REQUEST for message in messages)
        assert messages[-1].payload['fail_kind'] == 'task_budget'
        assert agent_db.store.plans['task-resume']['status'] == 'failed'

    asyncio.run(run())


def test_a_finished_review_delivers_verify_result_for_a_panel(tmp_path):
    async def run():
        handover = {'worker_id': 'reviewer-1', 'outcome': 'finished', 'role': 'reviewer',
                    'task_id': 'step-panel', 'plan_id': 'plan-1', 'parent_task_id': 'task-resume',
                    'message_type': 'verify_result',
                    'result': {'passed': True, 'summary': 'panel accepted', 'reviews': 'security panel'}}
        adopter = AsyncMock(return_value=AdoptResult(AdoptOutcome.FINISHED, handover=handover))
        planner = PlannerAgent(task_id='task-resume', runtime_root=tmp_path, adopter=adopter)
        planner._bus = SimpleNamespace()
        planner._activity = AsyncMock()
        planner._handle_verify_result = AsyncMock()
        planner._handle_work_result = AsyncMock()
        planner._dispatch_step = AsyncMock()
        planner._spawn_reviewer = AsyncMock()
        planner._dispatch_review = AsyncMock()
        planner._dispatch_ready = AsyncMock()
        planner._report_progress = AsyncMock()
        planner._blocked_conditions = AsyncMock()
        step = PlanStep(step_id='step-panel', index=0, instruction='review the change', status='completed',
                        worker_id='worker-1', reviewer_id='reviewer-1', reviews='security panel', review=True)
        planner._plan = SimpleNamespace(status='executing', steps=[step], has_failed=False, is_complete=False,
                                        progress_summary=lambda: 'running')
        await planner._resume(MessageEnvelope.create(
            source=planner_address('old'), target=planner.agent_address,
            message_type=MessageType.TASK_RESUME, payload={}))
        adopter.assert_awaited_once_with('reviewer-1', RunHold('task-resume', 'step-panel', AgentType.REVIEWER))
        planner._handle_work_result.assert_not_awaited()
        planner._dispatch_step.assert_not_awaited()
        planner._spawn_reviewer.assert_not_awaited()
        planner._dispatch_review.assert_not_awaited()
        delivered = planner._handle_verify_result.await_args.args[0]
        assert delivered.message_type is MessageType.VERIFY_RESULT
        assert delivered.payload['reviews'] == step.reviews
        assert delivered.payload['summary'] == 'panel accepted'

    asyncio.run(run())


def test_a_finished_result_is_delivered_only_after_the_live_sibling_is_adopted(
        tmp_path, monkeypatch, agent_db):
    from looper.agents.project_execution import ProjectExecution
    from looper.db import llm_records

    async def run():
        order = []
        handover = {'worker_id': 'finished-run', 'outcome': 'finished', 'role': 'worker',
                    'task_id': 'step-finished', 'plan_id': 'plan-resume', 'parent_task_id': 'task-resume',
                    'message_type': 'work_result', 'result': {'status': 'completed', 'summary': 'done'}}

        async def adopt(run_id, hold):
            order.append(('adopt', run_id))
            if run_id == 'finished-run':
                return AdoptResult(AdoptOutcome.FINISHED, handover=handover)
            return AdoptResult(AdoptOutcome.ADOPTED)

        planner = PlannerAgent(task_id='task-resume', runtime_root=tmp_path, adopter=adopt)
        planner._bus = SimpleNamespace()
        planner._activity = AsyncMock()
        planner._execution = ProjectExecution(task_budget_usd=1)
        stopped = []

        async def stop(plan, spent, cap):
            stopped.append((spent, cap))
            plan.status = 'failed'

        planner._stop_at_budget = stop
        finished_step = PlanStep(step_id='step-finished', index=0, instruction='finished work',
                                 status='dispatched', worker_id='finished-run')
        live_step = PlanStep(step_id='step-live', index=1, instruction='live work',
                             status='dispatched', worker_id='live-run')
        plan = planner._plan = TaskPlan('plan-resume', 'goal-resume', 'check the cap', str(tmp_path),
                                        steps=[finished_step, live_step], status='executing')

        async def handle(envelope):
            order.append('deliver')
            await planner._within_budget(plan)

        planner._handle_work_result = handle
        monkeypatch.setattr(llm_records, 'task_costs', AsyncMock(return_value={'task-resume': {'cost_usd': 1}}))
        await planner._resume(MessageEnvelope.create(
            source=planner_address('old'), target=planner.agent_address,
            message_type=MessageType.TASK_RESUME, payload={}))
        assert order == [('adopt', 'finished-run'), ('adopt', 'live-run'), 'deliver']
        assert planner._adopted_runs == {'live-run'}
        assert plan.status == 'executing'
        assert stopped == []

    asyncio.run(run())
