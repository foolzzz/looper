"""Every model turn reserves through the recorder, without changing its launch."""

from __future__ import annotations

import asyncio
import ast
import json
import logging
import subprocess
from pathlib import Path
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import asyncpg
import pytest

from looper.agents import cost_guard
from looper.agents.claude_cli import ClaudeRunRecorder
from looper.db import llm_records
from tests.runtime_model_helpers import builtin_launch


@pytest.mark.parametrize("kind", ["manager", "planner", "worker", "reviewer", "processor", "leads_check",
                                  "advisor", "advice_check", "outbound_check", "consult"])
def test_each_model_turn_reserves_before_its_record_opens(monkeypatch, kind):
    reservation = SimpleNamespace(metadata=lambda: {"reservation": {"usd": 1, "currency": "equivalent_usd"}})
    events = []

    async def reserve(**kwargs):
        events.append(("reserve", kwargs))
        return reservation

    async def opened(**kwargs):
        events.append(("record", kwargs))
        return 42

    bound = AsyncMock()
    monkeypatch.setattr(cost_guard, "before_run", reserve)
    monkeypatch.setattr(cost_guard, "bind", bound)
    monkeypatch.setattr(llm_records, "start_record", opened)
    launch = builtin_launch()
    recorder = ClaudeRunRecorder(agent_id=f"{kind}-synthetic", task_id="task-synthetic", command=["claude"],
                                 cwd="/synthetic", input_text="hello", run_kind=kind,
                                 schedule_id="schedule-synthetic", launch=launch)
    asyncio.run(recorder.start())
    assert [event[0] for event in events] == ["reserve", "record"]
    assert events[0][1] == {"launch": launch, "run_kind": kind, "task_id": "task-synthetic",
                            "schedule_id": "schedule-synthetic"}
    assert events[1][1]["metadata"]["reservation"] == reservation.metadata()["reservation"]
    bound.assert_awaited_once_with(reservation, 42)
    recorder._untrack()


def test_off_keeps_the_original_stored_fields(monkeypatch):
    monkeypatch.setattr(cost_guard, "before_run", AsyncMock(return_value=None))
    bound = AsyncMock()
    monkeypatch.setattr(cost_guard, "bind", bound)
    opened = AsyncMock(return_value=42)
    monkeypatch.setattr(llm_records, "start_record", opened)
    launch = builtin_launch()
    recorder = ClaudeRunRecorder(agent_id="worker-synthetic", task_id="task-synthetic", command=["claude"],
                                 cwd="/synthetic", input_text="hello", launch=launch)
    asyncio.run(recorder.start())
    # With cost guard off, the run stores its launch snapshot and the original fields, with no reservation.
    kwargs = opened.await_args.kwargs
    assert kwargs["agent_id"] == "worker-synthetic" and kwargs["task_id"] == "task-synthetic"
    assert kwargs["input_text"] == "hello" and kwargs["session_id"] is None
    metadata = kwargs["metadata"]
    assert metadata["command"] == ["claude"] and metadata["cwd"] == "/synthetic"
    assert metadata["profile"] == launch.record()["profile"] and "reservation" not in metadata
    bound.assert_not_awaited()
    recorder._untrack()


# Not marked provenance: this is the off/observe comparison itself, not a proof of where a fixture came from.
@pytest.mark.parametrize("role", ["manager", "planner", "schedule", "processor"])
@pytest.mark.parametrize("mode", ["off", "observe"])
def test_record_payload_is_byte_identical_to_the_pinned_main_recorder(monkeypatch, tmp_path, role, mode):
    """Read the actual base implementation, then compare complete would-be stored rows without running a model."""
    from looper.agents import claude_cli, cost_guard_settings
    from looper.agents.agent_settings import AgentType
    from looper.agents.system_prompt import SystemPrompt
    from tests.runtime_model_helpers import builtin_launch

    root = Path(__file__).resolve().parents[1]
    revision = "6613380fa"
    source = subprocess.check_output(
        ["git", "show", f"{revision}:looper/agents/claude_cli.py"], cwd=root, text=True)
    original = next(node for node in ast.parse(source).body
                    if isinstance(node, ast.ClassDef) and node.name == "ClaudeRunRecorder")
    namespace = dict(vars(claude_cli))
    exec(compile("from __future__ import annotations\n" + ast.get_source_segment(source, original),
                 f"{revision}:looper/agents/claude_cli.py", "exec"), namespace)
    baseline = namespace["ClaudeRunRecorder"]
    config = cost_guard_settings.Config(mode=cost_guard_settings.Mode(mode))
    monkeypatch.setattr(cost_guard_settings, "_config", config)
    monkeypatch.setattr(cost_guard, "_guard", cost_guard.Guard(config, clock=lambda: datetime(2026,11,23,tzinfo=timezone.utc)))
    monkeypatch.setattr(cost_guard.store, "history", AsyncMock(return_value=[]))
    monkeypatch.setattr(cost_guard.store, "limits", AsyncMock(return_value={}))
    monkeypatch.setattr(cost_guard.store, "context", AsyncMock(return_value={'tasks':{},'schedules':{}}))
    from looper.agents import session_budget
    monkeypatch.setattr(session_budget, "turn_budget_usd", AsyncMock(return_value=None))
    opened = AsyncMock(return_value=42)
    monkeypatch.setattr(llm_records, "start_record", opened)
    prompt = SystemPrompt(f"Synthetic {role} system prompt", {"role": {"id": role}})
    launch = builtin_launch(role=AgentType("planner" if role == "schedule" else role))
    command = launch.runtime.run_command("claude", cwd=tmp_path, prompt_file=tmp_path / "prompt.md", launch=launch)
    kwargs = {"agent_id": f"{role}-synthetic", "task_id": None if role == "manager" else "task-synthetic",
              "command": command, "cwd": str(tmp_path), "input_text": "Synthetic user turn",
              "session_id": "synthetic-session", "system_prompt": prompt, "launch": launch, "pid": 1000,
              **({'schedule_id':'schedule-synthetic'} if role == 'schedule' else {})}

    async def recorded(recorder_type):
        recorder = recorder_type(**kwargs)
        try:
            await recorder.start()
            payload = dict(opened.await_args.kwargs)
            if mode == 'observe':
                payload['metadata'] = llm_records.normalize_record_metadata(payload['metadata'])
            return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        finally:
            recorder._untrack()

    async def compare():
        expected = await recorded(baseline)
        actual = await recorded(ClaudeRunRecorder)
        assert actual == expected

    asyncio.run(compare())


@pytest.mark.parametrize("kind", ["worker", "outbound_check"])
def test_failed_reservation_persistence_never_runs_an_outbound_classifier(monkeypatch, kind):
    reservation = SimpleNamespace(metadata=lambda: {"reservation": {"usd": 0.1}})
    monkeypatch.setattr(cost_guard, "before_run", AsyncMock(return_value=reservation))
    monkeypatch.setattr(llm_records, "start_record", AsyncMock(side_effect=OSError("synthetic database failure")))
    abandoned, bound = AsyncMock(), AsyncMock()
    monkeypatch.setattr(cost_guard, "abandon", abandoned)
    monkeypatch.setattr(cost_guard, "bind", bound)
    recorder = ClaudeRunRecorder(agent_id=f"{kind}-synthetic", task_id=None, command=["claude"], cwd="/synthetic",
                                 input_text="hello", run_kind=kind, launch=builtin_launch())
    if kind == "outbound_check":
        with pytest.raises(RuntimeError, match="reservation"):
            asyncio.run(recorder.start())
    else:
        asyncio.run(recorder.start())
    abandoned.assert_awaited_once_with(reservation)
    bound.assert_not_awaited()
    assert recorder.record_id is None
    recorder._untrack()


def test_outbound_reservation_error_is_outside_observability_error_handler(monkeypatch):
    monkeypatch.setattr(cost_guard, "before_run", AsyncMock(side_effect=RuntimeError("synthetic reservation error")))
    opened = AsyncMock()
    monkeypatch.setattr(llm_records, "start_record", opened)
    recorder = ClaudeRunRecorder(agent_id="outbound_check-synthetic", task_id=None, command=["claude"],
                                 cwd="/synthetic", input_text="hello", run_kind="outbound_check",
                                 launch=builtin_launch())
    with pytest.raises(RuntimeError, match="reservation"):
        asyncio.run(recorder.start())
    opened.assert_not_awaited()


def test_finished_record_replaces_reservation_only_after_its_cost_is_saved(monkeypatch):
    events = []

    async def saved(*args, **kwargs):
        events.append(("record", args, kwargs))

    async def settled(*args, **kwargs):
        events.append(("settle", args, kwargs))

    monkeypatch.setattr(llm_records, "finish_record", saved)
    monkeypatch.setattr(cost_guard, "finish", settled)
    recorder = ClaudeRunRecorder(agent_id="worker-synthetic", task_id=None, command=["claude"], cwd="/synthetic",
                                 input_text="hello", launch=builtin_launch())
    recorder._record_id = 42
    asyncio.run(recorder._write_end({"status": "completed", "cost_usd": 0.25, "cost_source": "runtime"}))
    assert [event[0] for event in events] == ["record", "settle"]
    from looper.agents.run_usage import Usage
    assert events[-1][1:] == ((42,), {"cost_usd": 0.25, "cost_source": "runtime", "model": None,
                                      "unknown_models": (),
                                      "usage": Usage(input_tokens=None, output_tokens=None,
                                                     cache_read_tokens=None, cache_creation_tokens=None),
                                      "price": None, "subscription": True})


@pytest.mark.parametrize('failure', ['guard', 'reservation', 'audit', 'guard_audit', None])
@pytest.mark.parametrize('verdict', ['allow', 'block'])
def test_review_allows_only_a_successful_classifier_and_a_successful_audit(monkeypatch, tmp_path, failure, verdict):
    from looper.agents import outbound
    from looper.agents.agent_settings import AgentType
    from looper.agents.cost_guard_settings import Config, Mode
    from looper.db import outbound_reviews
    from tests.runtime_model_helpers import builtin_launch

    g = cost_guard.Guard(Config(mode=Mode.OBSERVE))
    monkeypatch.setattr(cost_guard, '_guard', g)
    monkeypatch.setattr(cost_guard.store, 'history', AsyncMock(
        side_effect=OSError('synthetic guard failure') if failure in ('guard', 'guard_audit') else None, return_value=[]))
    monkeypatch.setattr(cost_guard.store, 'limits', AsyncMock(return_value={}))
    monkeypatch.setattr(llm_records, 'start_record', AsyncMock(
        side_effect=OSError('synthetic reservation failure') if failure == 'reservation' else None, return_value=42))
    audit = AsyncMock(side_effect=OSError('synthetic audit failure') if failure in ('audit', 'guard_audit') else None,
                      return_value=7)
    monkeypatch.setattr(outbound_reviews, 'insert', audit)
    classified = []

    async def classify(*args):
        recorder = ClaudeRunRecorder(agent_id='outbound_check-synthetic', task_id=None, command=['claude'],
                                     cwd=str(tmp_path), input_text='synthetic action', run_kind='outbound_check',
                                     launch=builtin_launch(role=AgentType.OUTBOUND_CHECK))
        try:
            await recorder.start()
            classified.append(verdict)
            return outbound.Decision(verdict), 'Synthetic classifier verdict.', (), None
        finally:
            recorder._untrack()

    monkeypatch.setattr(outbound, '_classify', classify)
    action = outbound.Action('synthetic_send', outbound.ActionLevel.EXTERNAL, 'chat', 'synthetic', 'Send example')
    origin = outbound.Origin('manager', outbound.Source.TOOL)
    async def check():
        # A failed first rebuild leaves day unset; later reviews must still classify rather than repeatedly block.
        for _ in range(2):
            result = await outbound.review(action, outbound.Asker(outbound.Who.OPERATOR, message='Send example'),
                                           origin, runtime_root=tmp_path)
            assert result.allowed is (verdict == 'allow' and failure in (None, 'guard'))
        assert classified == ([] if failure == 'reservation' else [verdict, verdict])
        assert audit.await_count == 2
        if failure in ('guard', 'guard_audit'):
            assert g.problem and g.day is None
            assert cost_guard.store.history.await_count == 2
    asyncio.run(check())


@pytest.mark.parametrize('mode', ['off', 'observe', 'enforce'])
@pytest.mark.parametrize('scope_cap', [None, 0, 2])
def test_subscription_reservation_adds_an_in_run_cap_only_with_an_enforced_scope_cap(monkeypatch, mode, scope_cap):
    from looper.agents.cost_guard_settings import Config, Mode
    from tests.runtime_model_helpers import builtin_launch
    launch = builtin_launch()
    assert cost_guard.currency_of(launch) is cost_guard.Currency.EQUIVALENT
    guard = cost_guard.Guard(Config(mode=Mode(mode)))
    monkeypatch.setattr(cost_guard, '_guard', guard)
    scopes = (cost_guard.Scope(cost_guard.BudgetScope.GLOBAL_DAY, 'global', scope_cap),)
    reservation = cost_guard.Reservation(.25, cost_guard.Currency.EQUIVALENT, scopes, {},
                                          datetime.now(timezone.utc))
    monkeypatch.setattr(cost_guard, 'before_run', AsyncMock(return_value=reservation if mode!='off' else None))
    monkeypatch.setattr(cost_guard, 'bind', AsyncMock())
    monkeypatch.setattr(llm_records, 'start_record', AsyncMock(return_value=42))
    recorder = ClaudeRunRecorder(agent_id='planner-synthetic',task_id='task-synthetic',command=['claude'],
        cwd='/synthetic',input_text='Synthetic',launch=launch)
    asyncio.run(recorder.start())
    try:
        if mode=='enforce' and scope_cap is not None:
            assert recorder._spend is not None and recorder._spend.cap==.25
        else:
            assert recorder._spend is None
    finally:
        recorder._untrack()


@pytest.mark.parametrize('cap_owner', ['manager', 'guard'])
@pytest.mark.parametrize('main_model', ['sonnet', 'opus'])
@pytest.mark.parametrize('root_log_level', [logging.WARNING, logging.INFO], ids=['warning', 'info'])
def test_runtime_bill_survives_an_unknown_subagent_estimate(
        agent_db, tmp_path, monkeypatch, cap_owner, main_model, caplog, root_log_level):
    from looper.agents import session_budget
    from looper.agents.agent_settings import AgentSettings, AgentType, Launch
    from looper.agents.cost_guard_settings import Config, Mode
    from looper.agents.profile_registry import builtin_resolved_profile
    from looper.agents.run_usage import Usage
    from looper.agents.runtimes import pricing
    from looper.agents.tiers import manager_budget
    from tests.runtime_model_helpers import with_model_name

    caplog.set_level(root_log_level)
    # Admission observations are INFO; only pricing/guard warnings indicate an unverifiable cap.
    cost_loggers = {pricing.__name__, cost_guard.__name__}
    launch = Launch(AgentSettings(profile=with_model_name(builtin_resolved_profile(), main_model)),
                    role=AgentType.MANAGER, use_id="manager")
    config = Config(mode=Mode.ENFORCE if cap_owner == 'guard' else Mode.OBSERVE,
                    daily_equivalent_usd=4)
    guard = cost_guard.Guard(config, clock=lambda: datetime(2026, 11, 23, tzinfo=timezone.utc))
    monkeypatch.setattr(cost_guard, '_guard', guard)
    monkeypatch.setattr(guard, '_usage_hold', AsyncMock(return_value=(None, None)))
    monkeypatch.setattr(cost_guard.store, 'history', AsyncMock(return_value=[]))
    monkeypatch.setattr(cost_guard.store, 'limits', AsyncMock(return_value={}))
    monkeypatch.setattr(cost_guard.store, 'context', AsyncMock(return_value={'tasks': {}, 'schedules': {}}))
    monkeypatch.setattr(session_budget, 'turn_budget_usd', AsyncMock(return_value=4 if cap_owner == 'manager' else None))

    async def run():
        session = SimpleNamespace(budget=None, pending_switch=None)
        options = await manager_budget.prepare(session, SimpleNamespace(), launch)
        recorder = ClaudeRunRecorder(agent_id='manager', task_id=None, command=['claude'], cwd=str(tmp_path),
                                     input_text='test', launch=launch, **options)
        await recorder.start()
        recorder.account(pricing.usage_event('claude-haiku-5-5', Usage(input_tokens=100)))
        assert recorder.cap_stop is None
        expected = 0.0002 if main_model == 'sonnet' else 0.0004
        assert recorder._spend.budget_cost_usd == pytest.approx(expected)
        assert not [r for r in caplog.records if r.name in cost_loggers and r.levelno >= logging.WARNING]
        await recorder.finish(output_text='done', result_event={
            'type': 'result', 'subtype': 'success', 'total_cost_usd': .05})

    asyncio.run(run())
    saved = agent_db.finish_record.await_args.kwargs
    assert saved['cost_source'] == 'runtime'
    assert saved['cost_usd'] == .05
    assert 'catalog_cost_status' not in saved.get('metadata', {})
    assert saved.get('metadata', {}).get('cost_status', 'known') == 'known'
    assert not saved.get('metadata', {}).get('unknown_price_models')
    counter = next(item for item in guard.snapshot()['counters'] if item['scope'] == 'global_day')
    assert counter['spent_usd'] == .05 and counter['cost_status'] == 'known'
    assert not [r for r in caplog.records if r.name in cost_loggers and r.levelno >= logging.WARNING]


def test_unpriced_subscription_event_settles_outside_dollars(monkeypatch):
    # The built-in Claude Code OAuth login: an unpriced auxiliary model on a subscription run is typed
    # subscription_unpriced, never a dollar gap that hides the scope's headroom.
    guard = cost_guard.Guard(cost_guard.settings.Config(mode=cost_guard.settings.Mode.OBSERVE))
    guard.day = guard.day_start(guard.clock())
    monkeypatch.setattr(cost_guard, '_guard', guard)
    scope = cost_guard.Scope(cost_guard.BudgetScope.GLOBAL_DAY, 'global', 4)
    reservation = guard._admit(cost_guard.RunKind.WORKER, (scope,), cost_guard.Currency.PROVIDER, .1,
                               cost_guard.EstimateSource.RUN_CAP, True, None).reservation
    guard.bind(reservation, 42)
    monkeypatch.setattr(llm_records, 'finish_record', AsyncMock())
    recorder = ClaudeRunRecorder(agent_id='worker-test', task_id=None, command=['claude'],
                                 cwd='/synthetic', input_text='test', launch=builtin_launch())
    recorder._record_id = 42
    asyncio.run(recorder._write_end({'status': 'completed', 'cost_usd': None, 'cost_source': 'provider_price',
                                     'model': 'sonnet', 'metadata': {
                                         'unknown_price_models': ['claude-haiku-5-5']}}))
    counter = guard.snapshot()['counters'][0]
    assert counter['cost_status'] == 'subscription_unpriced'
    assert counter['spent_usd'] == 0 and counter['subscription_unpriced_runs'] == 1
    assert counter['unpriced_models'] == {}


@pytest.mark.parametrize('mode', ['off', 'observe'])
def test_disabled_enforcement_keeps_terminal_write_retries_unchanged(monkeypatch, mode):
    guard = cost_guard.Guard(cost_guard.settings.Config(mode=cost_guard.settings.Mode(mode)))
    monkeypatch.setattr(cost_guard, '_guard', guard)
    monkeypatch.setattr(cost_guard.store, 'history', AsyncMock(return_value=[]))
    monkeypatch.setattr(cost_guard.store, 'limits', AsyncMock(return_value={}))
    from looper.agents import claude_cli

    monkeypatch.setattr(claude_cli, '_CLOSE_RETRY_SEC', 0)
    write = AsyncMock(side_effect=OSError('terminal write failed'))
    monkeypatch.setattr(llm_records, 'finish_record', write)
    recorder = ClaudeRunRecorder(agent_id='processor-test', task_id=None, command=['claude'],
                                 cwd='/synthetic', input_text='test')
    recorder._record_id = 42

    async def run():
        await recorder.end_left_open()
        assert write.await_count == 2
        write.side_effect = None
        await guard.rebuild()
        assert write.await_count == 2

    asyncio.run(run())


@pytest.fixture
def finish_queue(monkeypatch):
    from looper.agents import cost_holds

    guard = cost_guard.Guard(cost_guard.settings.Config(mode=cost_guard.settings.Mode.ENFORCE))
    guard.day = guard.day_start(guard.clock())
    pool = SimpleNamespace(execute=AsyncMock(return_value='UPDATE 1'))
    monkeypatch.setattr(llm_records, 'get_pool', lambda: pool)
    monkeypatch.setattr(cost_guard, '_guard', guard)
    monkeypatch.setattr(cost_guard.store, 'history', AsyncMock(return_value=[]))
    monkeypatch.setattr(cost_guard.store, 'limits', AsyncMock(return_value={}))
    monkeypatch.setattr(cost_guard, '_flush_problem', AsyncMock())
    monkeypatch.setattr(cost_guard.cost_alerts, 'rollover', AsyncMock())
    monkeypatch.setattr(cost_holds, 'expire', AsyncMock())
    return guard, pool


@pytest.mark.parametrize('failure', ['connection', 'pool', 'read_only', 'fenced', 'fenced_checkout'])
@pytest.mark.parametrize('entry', ['scheduler', 'rebuild', 'admit', 'before_run', 'schedule', 'task_gate'])
def test_terminal_retry_round_stops_on_database_outage(finish_queue, monkeypatch, failure, entry):
    from looper.db import connection

    guard, pool = finish_queue
    if failure in ('fenced', 'fenced_checkout'):
        with monkeypatch.context() as fence:
            fence.setattr(connection, '_fenced', True)
            with pytest.raises(RuntimeError) as caught:
                if failure == 'fenced':
                    connection.get_pool()
                else:
                    asyncio.run(connection._check_connection_fence(None))
        error = caught.value
    else:
        error = {'connection': asyncpg.ConnectionDoesNotExistError,
                 'pool': asyncpg.InterfaceError,
                 'read_only': asyncpg.ReadOnlySQLTransactionError}[failure]('synthetic')
    pool.execute.side_effect = [error, 'UPDATE 1']
    cost_guard.defer_finish(1, {'status': 'completed'})
    cost_guard.defer_finish(2, {'status': 'completed'})
    launch = SimpleNamespace(profile=SimpleNamespace(provider=SimpleNamespace(auth='api_key')),
                             max_budget_usd=1)
    monkeypatch.setattr(cost_guard.store, 'context', AsyncMock(return_value={'tasks': {}, 'schedules': {}}))
    monkeypatch.setattr(cost_guard, '_schedule_launch',
                        AsyncMock(return_value=(launch, cost_guard.RunKind.PROCESSOR)))
    entries = {
        'scheduler': cost_guard.refresh_day,
        'rebuild': guard.rebuild,
        'admit': lambda: guard.admit(cost_guard.RunKind.PROCESSOR, (), cost_guard.Currency.PROVIDER, 1),
        'before_run': lambda: cost_guard.before_run(launch=launch, run_kind='processor'),
        'schedule': lambda: cost_guard.observe_schedule({'id': 'example', 'kind': 'subscription'}),
        'task_gate': lambda: cost_guard.task_gate('example', 'worker', launch),
    }
    asyncio.run(entries[entry]())
    assert [call.args[1] for call in pool.execute.await_args_list] == [1]


def test_terminal_retry_round_caps_attempts(finish_queue, monkeypatch):
    _, pool = finish_queue
    monkeypatch.setattr(cost_guard, '_FINISH_RETRY_BATCH', 2, raising=False)
    for record_id in range(3):
        cost_guard.defer_finish(record_id, {'status': 'completed'})
    asyncio.run(cost_guard.refresh_day())
    assert [call.args[1] for call in pool.execute.await_args_list] == [0, 1]


@pytest.mark.parametrize('roll_day', [False, True])
def test_scheduler_rebuilds_on_rollover_or_terminal_reconciliation(finish_queue, monkeypatch, roll_day):
    guard, pool = finish_queue
    monkeypatch.setattr(cost_guard, '_FINISH_RETRY_DELAY', 0, raising=False)
    if roll_day:
        monkeypatch.setattr(guard, 'clock', lambda: datetime.now(timezone.utc) + timedelta(days=1))
    cost_guard.defer_finish(1, {'status': 'completed'})
    pool.execute.side_effect = [asyncpg.ReadOnlySQLTransactionError(), 'UPDATE 1']

    async def refresh():
        await cost_guard.refresh_day()
        assert cost_guard.store.history.await_count == int(roll_day)
        await cost_guard.refresh_day()
        await cost_guard.refresh_day()
        assert cost_guard.store.history.await_count == int(roll_day) + 1

    asyncio.run(refresh())


@pytest.mark.parametrize('error_type', [asyncpg.DataError, asyncpg.CheckViolationError])
def test_terminal_retry_drops_invalid_writes(finish_queue, caplog, error_type):
    _, pool = finish_queue
    pool.execute.side_effect = [error_type(), 'UPDATE 1']
    cost_guard.defer_finish(101, {'status': 'completed'})
    cost_guard.defer_finish(102, {'status': 'completed'})
    asyncio.run(cost_guard.refresh_day())
    asyncio.run(cost_guard.refresh_day())
    assert [call.args[1] for call in pool.execute.await_args_list] == [101, 102]
    assert sum(record.levelno == logging.WARNING and 101 in record.args for record in caplog.records) == 1


def test_terminal_retry_queue_evicts_oldest(finish_queue, caplog, monkeypatch):
    _, pool = finish_queue
    monkeypatch.setattr(cost_guard, '_FINISH_RETRY_QUEUE_LIMIT', 2, raising=False)
    for record_id in (101, 102, 102):
        cost_guard.defer_finish(record_id, {'status': 'completed'})
    assert cost_guard.current().snapshot()['pending_terminal_writes'] == 2
    cost_guard.defer_finish(103, {'status': 'completed'})
    asyncio.run(cost_guard.refresh_day())
    assert [call.args[1] for call in pool.execute.await_args_list] == [102, 103]
    assert sum(record.levelno == logging.WARNING and 101 in record.args for record in caplog.records) == 1


def test_terminal_retry_logs_warning_at_intervals_and_success_at_info(finish_queue, caplog, monkeypatch):
    _, pool = finish_queue
    monkeypatch.setattr(cost_guard, '_UNRESOLVED_LOG_SECONDS', 10, raising=False)
    pool.execute.side_effect = [RuntimeError(), RuntimeError(), 'UPDATE 1']
    cost_guard.defer_finish(101, {'status': 'completed'})

    async def refresh():
        loop = asyncio.get_running_loop()
        now = loop.time()
        monkeypatch.setattr(loop, 'time', lambda: now)
        await cost_guard.refresh_day()
        await cost_guard.refresh_day()  # still inside the retry pause: no second attempt and no log line
        now += 10
        await cost_guard.refresh_day()
        now += cost_guard._FINISH_RETRY_DELAY
        await cost_guard.refresh_day()

    with caplog.at_level(logging.INFO, logger=cost_guard.__name__):
        asyncio.run(refresh())
    assert [record.levelno for record in caplog.records if 101 in record.args] == [
        logging.WARNING, logging.WARNING, logging.INFO]


def test_unclassified_terminal_error_yields_the_head_and_backs_off(finish_queue, monkeypatch, caplog):
    # A ValueError is neither a permanent data error nor an outage. Left at the head, the next admission
    # retries it immediately and a healthy write behind a full batch never runs.
    guard, pool = finish_queue
    monkeypatch.setattr(cost_guard, '_FINISH_RETRY_BATCH', 1, raising=False)

    async def execute(_query, record_id, *_args):
        if record_id == 101:
            raise ValueError('unclassified terminal write')
        return 'UPDATE 1'

    pool.execute.side_effect = execute
    cost_guard.defer_finish(101, {'status': 'completed'})
    cost_guard.defer_finish(102, {'status': 'completed'})

    async def refresh():
        loop = asyncio.get_running_loop()
        now = loop.time()
        monkeypatch.setattr(loop, 'time', lambda: now)
        await cost_guard.refresh_day()
        assert [call.args[1] for call in pool.execute.await_args_list] == [101]
        assert list(guard._unfinished_writes) == [102, 101]
        await cost_guard.refresh_day()
        assert [call.args[1] for call in pool.execute.await_args_list] == [101]
        now += cost_guard._FINISH_RETRY_DELAY
        await cost_guard.refresh_day()
        assert [call.args[1] for call in pool.execute.await_args_list] == [101, 102]
        assert list(guard._unfinished_writes) == [101]

    with caplog.at_level(logging.WARNING, logger=cost_guard.__name__):
        asyncio.run(refresh())
    assert any(record.levelno == logging.WARNING and record.args and record.args[0] == 101
               and record.msg.startswith('could not reconcile') for record in caplog.records)


def test_terminal_retry_logs_the_next_failure_after_reconcile_or_drain(finish_queue, caplog, monkeypatch):
    # The hour throttle must not hide a later incident: reset it when a write reconciles or the queue drains,
    # and keep a debug line while one incident is still inside the hour.
    guard, pool = finish_queue
    script = [
        (101, asyncpg.ReadOnlySQLTransactionError('first outage')),
        (101, 'UPDATE 1'),
        (102, asyncpg.ReadOnlySQLTransactionError('second outage')),
        (102, asyncpg.ReadOnlySQLTransactionError('still down')),
        (102, asyncpg.DataError('invalid')),
        (303, asyncpg.ReadOnlySQLTransactionError('after the queue drained')),
    ]
    seen = []

    async def execute(_query, record_id, *_args):
        expected, result = script[len(seen)]
        seen.append(record_id)
        assert record_id == expected
        if isinstance(result, Exception):
            raise result
        return result

    pool.execute.side_effect = execute
    cost_guard.defer_finish(101, {'status': 'completed'})
    cost_guard.defer_finish(102, {'status': 'completed'})

    async def refresh():
        loop = asyncio.get_running_loop()
        now = loop.time()
        monkeypatch.setattr(loop, 'time', lambda: now)
        await cost_guard.refresh_day()
        now += cost_guard._FINISH_RETRY_DELAY
        await cost_guard.refresh_day()
        now += cost_guard._FINISH_RETRY_DELAY
        await cost_guard.refresh_day()
        now += cost_guard._FINISH_RETRY_DELAY
        await cost_guard.refresh_day()
        cost_guard.defer_finish(303, {'status': 'completed'})
        await cost_guard.refresh_day()

    with caplog.at_level(logging.DEBUG, logger=cost_guard.__name__):
        asyncio.run(refresh())
    assert [record.levelno for record in caplog.records
            if record.msg.startswith('could not reconcile') and record.args] == [
                logging.WARNING, logging.WARNING, logging.DEBUG, logging.WARNING]
    assert [record.args[0] for record in caplog.records
            if record.msg.startswith('could not reconcile') and record.args] == [101, 102, 102, 303]
    assert list(guard._unfinished_writes) == [303]


def test_terminal_retry_count_is_in_operator_snapshot(finish_queue):
    from jsonschema import Draft202012Validator

    from looper.agents.v1_domains.cost_guard import VIEW

    guard, _ = finish_queue
    cost_guard.defer_finish(101, {'status': 'completed'})
    assert guard.snapshot()['pending_terminal_writes'] == 1
    Draft202012Validator(VIEW['properties']['pending_terminal_writes']).validate(1)
    asyncio.run(cost_guard.refresh_day())
    assert guard.snapshot()['pending_terminal_writes'] == 0


def test_terminal_retry_outage_cools_down_across_entry_points(finish_queue, monkeypatch):
    guard, pool = finish_queue
    monkeypatch.setattr(cost_guard, '_FINISH_RETRY_DELAY', 3, raising=False)
    pool.execute.side_effect = [asyncpg.ReadOnlySQLTransactionError(), 'UPDATE 1']
    cost_guard.defer_finish(101, {'status': 'completed'})

    async def refresh():
        loop = asyncio.get_running_loop()
        now = loop.time()
        monkeypatch.setattr(loop, 'time', lambda: now)
        await cost_guard.refresh_day()
        await guard.rebuild()
        assert pool.execute.await_count == 1
        now += 3
        await cost_guard.refresh_day()
        assert pool.execute.await_count == 2

    asyncio.run(refresh())


def test_terminal_retry_runs_from_maintenance_rebuild(finish_queue, monkeypatch):
    # cost_manager.defer_maintenance reaches Guard._rebuild on a day change, the same retry path as admission.
    from looper.agents import cost_manager, session_budget
    from looper.agents.session_switch import SwitchReason
    from looper.agents.tiers.manager import Prepared

    guard, pool = finish_queue
    pool.execute.side_effect = [asyncpg.ReadOnlySQLTransactionError('synthetic'), 'UPDATE 1']
    cost_guard.defer_finish(1, {'status': 'completed'})
    cost_guard.defer_finish(2, {'status': 'completed'})
    guard.day = guard.day_start(guard.clock()) - timedelta(days=1)
    monkeypatch.setattr(session_budget, 'turn_budget_usd', AsyncMock(return_value=None))
    launch = SimpleNamespace(profile=SimpleNamespace(id='profile', provider=SimpleNamespace(id='provider', auth='api_key')),
                             runtime=SimpleNamespace(type='claude_code'), model='model', tool_hook=None,
                             max_budget_usd=1)
    prompt = SimpleNamespace(write_file=lambda root: 'prompt')
    manager = SimpleNamespace(launch=launch, signature='signature', system_prompt=prompt,
                              _process=SimpleNamespace(launch=launch, signature='signature', system_prompt=prompt),
                              _session_root=lambda: 'root')
    prepared = Prepared(switch=SimpleNamespace(reason=SwitchReason.SESSION_BOUND), launch=launch,
                        signature='signature', system_prompt=prompt, prompt_file='prompt')

    @cost_manager.defer_maintenance
    async def run(_manager, _token, _prepared):
        return 'kept'

    async def check():
        assert await run(manager, None, prepared) == 'kept'
        assert [call.args[1] for call in pool.execute.await_args_list] == [1]

    asyncio.run(check())


def test_scheduler_retries_history_read_after_reconciled_write(finish_queue):
    _, pool = finish_queue
    cost_guard.defer_finish(101, {'status': 'completed'})
    cost_guard.store.history.side_effect = [OSError(), []]

    async def refresh():
        await cost_guard.refresh_day()
        await cost_guard.refresh_day()
        assert pool.execute.await_count == 1
        assert cost_guard.store.history.await_count == 2

    asyncio.run(refresh())


def test_terminal_retry_tolerates_eviction_during_write(finish_queue, monkeypatch, caplog):
    _, pool = finish_queue
    monkeypatch.setattr(cost_guard, '_FINISH_RETRY_QUEUE_LIMIT', 2, raising=False)
    for record_id in (101, 102):
        cost_guard.defer_finish(record_id, {'status': 'completed'})

    async def execute(_query, record_id, *_args):
        if record_id == 101:
            for new_id in (103, 104):
                cost_guard.defer_finish(new_id, {'status': 'completed'})
        return 'UPDATE 1'

    pool.execute.side_effect = execute
    asyncio.run(cost_guard.refresh_day())
    assert [call.args[1] for call in pool.execute.await_args_list] == [101]
    assert cost_guard.store.history.await_count == 1
    assert not any(record.msg.startswith("could not reconcile") for record in caplog.records)
