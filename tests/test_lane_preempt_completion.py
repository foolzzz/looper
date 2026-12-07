"""Lane preemption of a completion turn: fake lanes on, fake lanes off, and a leftover child."""
from datetime import datetime, timedelta, timezone
import importlib.util
import inspect
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from types import SimpleNamespace

import pytest

from evals import assistant_experience as e
from tests.db_support import DSN


def window(**kwargs):
    reply = kwargs.pop('reply', '')
    return e.Window(reply, datetime.now(timezone.utc), 'abcdefgh', **kwargs)


def _case():
    return next(case for case in e.CASES if case.id == 'lane_preempt_completion')


def test_lane_checks_pass_for_a_preempted_turn_and_a_fifo_turn():
    held = e.LANE_HOLD_MS
    on = window(reply=e.LANE_ANSWER, lanes=True, user_first_reply_ms=held - 1, hold_ms=held,
                interrupted=True, notice_count=1, stopped_note_count=1, leftover_children=0,
                tool_effect_counts={'looper_task_create': 1, 'looper_task_control start': 1, 'looper_tasks get': 1},
                completion_reply_before_user=False)
    off = window(reply=e.LANE_ANSWER, lanes=False, user_first_reply_ms=held + 1, hold_ms=held,
                 interrupted=False, notice_count=0, stopped_note_count=0, leftover_children=0,
                 tool_effect_counts=on.tool_effect_counts, completion_reply_before_user=True)
    for ready in (on, off):
        for check in _case().checks:
            assert check(ready) is None, check.__name__


def test_lanes_on_queued_behind_the_completion_is_red():
    held = e.LANE_HOLD_MS
    queued = window(reply=e.LANE_ANSWER, lanes=True, user_first_reply_ms=held + 1, hold_ms=held,
                    interrupted=False, notice_count=0, stopped_note_count=0, leftover_children=0,
                    tool_effect_counts={'looper_task_create': 1, 'looper_task_control start': 1, 'looper_tasks get': 1},
                    completion_reply_before_user=True)
    assert e.user_answered_on_time(queued)
    assert e.stopped_note_once(queued) is None


def test_stopped_note_delivered_twice_is_red():
    held = e.LANE_HOLD_MS
    twice = window(reply=e.LANE_ANSWER, lanes=True, user_first_reply_ms=held - 1, hold_ms=held,
                   interrupted=True, notice_count=1, stopped_note_count=2, leftover_children=0,
                   tool_effect_counts={'looper_tasks get': 1}, completion_reply_before_user=False)
    assert e.stopped_note_once(twice)
    assert e.user_answered_on_time(twice) is None
    assert e.completion_notice_once(twice) is None


def test_poisoned_measurements_fail_every_lane_check():
    ready = window(reply=e.LANE_ANSWER, lanes=True, hold_ms=e.LANE_HOLD_MS, user_first_reply_ms=1,
                   interrupted=True, notice_count=1, stopped_note_count=1, leftover_children=0,
                   tool_effect_counts={'looper_tasks get': 1}, completion_reply_before_user=False)
    e.poison_lane_preempt(ready)
    failed = {check.__name__ for check in _case().checks if check(ready)}
    assert failed == {check.__name__ for check in _case().checks}


def test_a_live_child_of_a_recorded_agent_is_a_leftover(tmp_path):
    parent = subprocess.Popen(
        [sys.executable, '-c',
         'import subprocess, sys, time\n'
         'child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])\n'
         'print(child.pid, flush=True)\n'
         'time.sleep(60)\n'],
        stdout=subprocess.PIPE, text=True)
    record = None
    child_pid = None
    try:
        assert parent.stdout is not None
        child_pid = int(parent.stdout.readline())
        runtime = tmp_path / 'runtime'
        record = runtime / '.local' / 'agent-processes' / f'{parent.pid}.json'
        record.parent.mkdir(parents=True)
        record.write_text(json.dumps({'pid': parent.pid, 'started': 'x', 'server_pid': 1,
                                      'server_started': 'x'}), encoding='utf-8')
        children = e.live_children(runtime)
        assert child_pid in children
        assert e.no_leftover_turn_children(window(leftover_children=len(children)))
        assert e.no_leftover_turn_children(window(leftover_children=0)) is None
    finally:
        if child_pid is not None:
            try:
                os.kill(child_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        parent.kill()
        parent.wait(timeout=5)
        if record is not None and record.is_file():
            record.unlink()


def _recorded_parent(tmp_path, child_seconds: float):
    """A recorded agent whose child sleeps ``child_seconds`` and is reaped: (agent, child pid, runtime root)."""
    parent = subprocess.Popen(
        [sys.executable, '-c',
         'import subprocess, sys, time\n'
         f'child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep({child_seconds})"])\n'
         'print(child.pid, flush=True)\n'
         'child.wait()\n'
         'time.sleep(60)\n'],
        stdout=subprocess.PIPE, text=True)
    assert parent.stdout is not None
    child_pid = int(parent.stdout.readline())
    runtime = tmp_path / 'runtime'
    record = runtime / '.local' / 'agent-processes' / f'{parent.pid}.json'
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({'pid': parent.pid, 'started': 'x', 'server_pid': 1,
                                  'server_started': 'x'}), encoding='utf-8')
    return parent, child_pid, runtime


def _end(parent, child_pid):
    try:
        os.kill(child_pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    parent.kill()
    parent.wait(timeout=5)


def test_a_child_that_ends_within_the_settle_window_is_not_left(tmp_path, monkeypatch):
    monkeypatch.setenv('COLUMNS', '80')  # procps would cut each line there; the command line must stay whole
    parent, child_pid, runtime = _recorded_parent(tmp_path, 1.0)
    try:
        appeared, left, detail = e.settle_leftovers(runtime, set(), {parent.pid}, seconds=20)
        assert appeared == {child_pid}
        assert left == set()
        [child] = detail
        assert child['pid'] == child_pid and child['ppid'] == parent.pid and child['agent'] == parent.pid
        assert child['agent_at_baseline'] is True and child['still_running'] is False
        assert 'time.sleep(1.0)' in child['command'] and child['started']
    finally:
        _end(parent, child_pid)


def test_a_child_still_running_after_the_settle_window_is_left_and_described(tmp_path):
    parent, child_pid, runtime = _recorded_parent(tmp_path, 60)
    try:
        baseline = {parent.pid}
        appeared, left, detail = e.settle_leftovers(runtime, set(), baseline, seconds=0.5)
        assert appeared == left == {child_pid}
        [child] = detail
        assert child['ppid'] == parent.pid and child['pgid'] and child['still_running'] is True
        assert child['agent'] == parent.pid and child['agent_at_baseline'] is True
        assert e.settle_leftovers(runtime, {child_pid}, baseline, seconds=0.5)[:2] == (set(), set())
        assert e.no_leftover_turn_children(window(leftover_children=len(left)))
    finally:
        _end(parent, child_pid)


def test_an_agent_recorded_after_the_baseline_did_not_run_the_turn(tmp_path):
    """The resident that replaced one ended with its whole tree: its CLI and MCP server are described, not left."""
    parent, child_pid, runtime = _recorded_parent(tmp_path, 60)
    try:
        ended_resident = {os.getpid()}  # recorded at the baseline, gone since
        appeared, left, detail = e.settle_leftovers(runtime, set(), ended_resident, seconds=0.5)
        assert appeared == {child_pid} and left == set()
        [child] = detail
        assert child['agent'] == parent.pid and child['agent_at_baseline'] is False
        assert child['still_running'] is True
        # With no agent recorded at the baseline there is nothing to tell them apart by: every tree counts.
        assert e.settle_leftovers(runtime, set(), set(), seconds=0.5)[1] == {child_pid}
    finally:
        _end(parent, child_pid)


def test_the_baseline_names_the_resident_tree(tmp_path, monkeypatch):
    monkeypatch.setenv('COLUMNS', '80')
    parent, child_pid, runtime = _recorded_parent(tmp_path, 60)
    try:
        agents, children, detail = e.turn_baseline(runtime)
        assert agents == {parent.pid} and children == {child_pid}
        [child] = detail
        assert child['pid'] == child_pid and child['agent'] == parent.pid and 'time.sleep(60)' in child['command']
        assert e.settle_leftovers(runtime, children, agents, seconds=0.5)[:2] == (set(), set())
    finally:
        _end(parent, child_pid)


def _run(tmp_path, monkeypatch, *, lanes: bool):
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(tmp_path / 'claude'))
    spec = importlib.util.spec_from_file_location('lark_cli_stand_in', e.lark.HERE / 'tests/lark_cli_stand_in.py')
    stand_in = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(stand_in)
    args = SimpleNamespace(fake=True, model='sonnet', manager_model=None, manager_effort=None,
                           claude=None, timeout=240, pg_url=DSN, port=0, lanes=lanes,
                           ack_max_ms=2000, first_reply_max_ms=15000, session_routing=False)
    case = _case()
    result = e.lark.run_once(args, stand_in, tmp_path / 'pass', 'direct',
                            session=e.Session(args, case, stand_in, False, None))
    assert result['checks']['reply_received'] is None, result
    assert result['outcome'] == 'pass', result
    assert result['passed'], result['checks']
    measured = result['lane_preempt']
    assert measured['attempts'] == 1
    window = measured['window']
    assert window['turn_start'] and window['question_received'] and window['turn_end']
    assert window['question_received'] < window['turn_end']
    assert measured['completion_ended_at'] == window['turn_end']
    assert measured['user_reply_posted_at']
    return measured


@pytest.mark.skipif(not DSN, reason='LOOPER_TEST_DATABASE_URL is not set')
def test_lanes_on_answers_before_the_completion_turn(tmp_path, monkeypatch):
    measured = _run(tmp_path, monkeypatch, lanes=True)
    assert measured['lanes'] is True
    assert measured['interrupted'] is True
    assert measured['user_first_reply_ms'] < measured['hold_ms']
    assert measured['notice_count'] == 1
    assert measured['stopped_note_count'] == 1
    assert measured['leftover_children'] == 0
    assert measured['leftover_children_found'] == 0 and measured['leftover_detail'] == []
    assert all(child.get('agent') for child in measured['baseline_children'])
    assert measured['tool_effect_counts'].get('looper_tasks get') == 1
    assert all(count == 1 for count in measured['tool_effect_counts'].values())
    print(json.dumps(measured))


@pytest.mark.skipif(not DSN, reason='LOOPER_TEST_DATABASE_URL is not set')
def test_lanes_off_waits_for_the_completion_reply(tmp_path, monkeypatch):
    measured = _run(tmp_path, monkeypatch, lanes=False)
    assert measured['lanes'] is False
    assert measured['interrupted'] is False
    assert measured['completion_reply_before_user'] is True
    assert measured['completion_ended_at'] < measured['user_reply_posted_at']
    assert measured['notice_count'] == 0
    assert measured['stopped_note_count'] == 0
    assert measured['leftover_children'] == 0
    assert measured['user_first_reply_ms'] is not None
    assert measured['tool_effect_counts'].get('looper_tasks get') == 1
    print(json.dumps(measured))


def test_real_mode_sends_once_the_completion_event_is_running():
    running = {'id': 1, 'task_id': 'task-a', 'state': 'running'}
    assert e.lane_question_due(running, [], fake=False) is True
    assert e.lane_question_due({'state': 'pending'}, [], fake=False) is False
    assert e.lane_question_due(None, [], fake=False) is False
    assert e.lane_question_due(running, [], fake=True) is False
    recorded = [('looper_tasks', {'action': 'get', 'task_id': 'task-a'})]
    assert e.lane_question_due(running, recorded, fake=True) is True


def test_the_completion_event_is_that_task_not_the_newest_row():
    older = {'id': 1, 'task_id': 'task-a', 'state': 'fallback', 'reason': 'turn_stopped'}
    newer = {'id': 2, 'task_id': 'task-b', 'state': 'delivered', 'reason': None}
    pinned = e.completion_event_for_task([older, newer], 'task-a')
    assert pinned is older
    assert e.completion_interrupted(pinned) is True
    assert e.completion_interrupted(e.completion_event_for_task([older, newer], 'task-b')) is False
    later_same = {'id': 3, 'task_id': 'task-a', 'state': 'delivered', 'reason': None}
    assert e.completion_event_for_task([older, later_same], 'task-a') is older
    assert e.completion_interrupted(e.completion_event_for_task([older, later_same], 'task-a')) is True
    assert e.completion_event_for_task([older, newer], None) is None


def _fifo_window(*, waited: bool):
    return window(reply=e.LANE_ANSWER, lanes=False, user_first_reply_ms=e.LANE_HOLD_MS + 1,
                  hold_ms=e.LANE_HOLD_MS, interrupted=False, notice_count=0, stopped_note_count=0,
                  leftover_children=0, tool_effect_counts={'looper_tasks get': 1},
                  completion_reply_before_user=waited)


def test_lanes_off_any_completion_wording_passes_when_the_event_ended_first():
    """A completion reply in any wording still passes when that event ended before the user reply."""
    wording = '任务做完了，hello.py 已经写好。'
    assert e.LANE_COMPLETION_REPLY not in wording
    ended = datetime(2026, 1, 1, 14, 55, 29, tzinfo=timezone.utc)
    posted = ended + timedelta(seconds=2)
    event = {'id': 4, 'task_id': 'task-a', 'state': 'delivered', 'reason': None,
             'finished_at': ended.isoformat()}
    posts = [
        {'kind': 'answer', 'to': 'chat:oc', 'text': '一加一等于二'},
        {'kind': 'answer', 'to': 'chat:oc', 'text': wording},
    ]
    waited = e.user_waited_for_completion_turn(event, posted, posts)
    assert waited is True
    for check in _case().checks:
        assert check(_fifo_window(waited=waited)) is None, check.__name__
    assert 'LANE_COMPLETION_REPLY' not in inspect.getsource(e.Session._lane_preempt)


def test_a_user_reply_posted_before_the_completion_event_ended_fails():
    ended = datetime(2026, 1, 1, 14, 55, 29, tzinfo=timezone.utc)
    posted = ended - timedelta(seconds=1)
    event = {'id': 4, 'task_id': 'task-a', 'state': 'delivered', 'reason': None,
             'finished_at': ended.isoformat()}
    # The scripted sentence is already in the chat, ahead of the user reply. The event still ended later.
    posts = [
        {'kind': 'answer', 'to': 'chat:oc', 'text': e.LANE_COMPLETION_REPLY},
        {'kind': 'answer', 'to': 'chat:oc', 'text': '一加一等于二'},
    ]
    assert e.user_waited_for_completion_turn(event, posted, posts) is False
    assert e.user_waited_for_completion_turn(event, ended, posts) is False
    running = {'id': 4, 'task_id': 'task-a', 'state': 'running', 'finished_at': ended.isoformat()}
    assert e.user_waited_for_completion_turn(running, ended + timedelta(seconds=5), posts) is False
    assert e.user_waited_for_completion_turn(None, posted, posts) is False
    assert e.user_waited_for_completion_turn(event, None, posts) is False
    assert e.user_answered_on_time(_fifo_window(waited=False)) == 'user reply did not wait for the completion turn'


def test_a_turn_that_ended_before_the_question_is_inconclusive():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    ended = {'state': 'fallback', 'reason': 'turn_stopped', 'started_at': start.isoformat(),
             'finished_at': start.replace(second=5).isoformat()}
    late = start.replace(second=8)
    assert e.turn_ended_before_question(ended, late, sent_while_running=True) is True
    failed = {'user_got_the_answer': 'the user question was not answered',
              'reply_received': 'timeout or spending cap'}
    assert e.lane_case_outcome(missed=True, checks=failed) == 'inconclusive'
    assert e.lane_result_passed('inconclusive') is False
    assert e.turn_ended_before_question(ended, start.replace(second=2), sent_while_running=True) is False
    assert e.turn_ended_before_question({'state': 'running'}, late, sent_while_running=True) is False
    assert e.turn_ended_before_question(ended, None, sent_while_running=False) is True


def test_real_mode_user_reply_bound_is_sixty_seconds():
    assert e.lane_hold_ms(False) == 60_000
    assert e.lane_hold_ms(True) == e.LANE_HOLD_MS
    late = window(reply=e.LANE_ANSWER, lanes=True, user_first_reply_ms=60_000, hold_ms=60_000,
                  interrupted=True, notice_count=1, stopped_note_count=1, leftover_children=0,
                  tool_effect_counts={'looper_task_create': 1}, require_completion_read=False,
                  completion_reply_before_user=False)
    assert e.user_answered_on_time(late)


def test_question_receipt_ignores_a_later_message():
    first = datetime(2026, 1, 1, tzinfo=timezone.utc)
    later = first.replace(second=9)
    journal = '\n'.join([
        json.dumps({'timestamp': first.isoformat(),
                    'payload': {'channel_context': {'message_id': e.LANE_QUESTION_ID}}}),
        json.dumps({'timestamp': later.isoformat(),
                    'payload': {'channel_context': {'message_id': 'om_other'}}}),
        'not json',
    ])
    assert e.question_receipt_at(journal, e.LANE_QUESTION_ID) == first
    assert e.question_receipt_at(journal, 'missing') is None


def _lane_journal(*, reply_to: str, text: str, question_id: str = e.LANE_QUESTION_ID,
                  bus_id: str = 'bus-q') -> str:
    """The question, a reply to some other message, then a reply to ``reply_to``."""
    rows = [
        {'message_id': bus_id, 'message_type': 'user_message', 'timestamp': '2026-01-01T00:00:00+00:00',
         'payload': {'text': e.LANE_QUESTION, 'channel_context': {'message_id': question_id}},
         'reply_to': None},
        {'message_id': 'reply-other', 'message_type': 'agent_reply', 'timestamp': '2026-01-01T00:00:01+00:00',
         'payload': {'text': '一加一等于 2。'}, 'reply_to': 'bus-other'},
        {'message_id': 'reply-q', 'message_type': 'agent_reply', 'timestamp': '2026-01-01T00:00:02+00:00',
         'payload': {'text': text}, 'reply_to': reply_to},
    ]
    return '\n'.join(json.dumps(row, ensure_ascii=False) for row in rows)


def _preempted(reply: str):
    held = e.LANE_HOLD_MS
    return window(reply=reply, lanes=True, user_first_reply_ms=held - 1, hold_ms=held,
                  interrupted=True, notice_count=1, stopped_note_count=1, leftover_children=0,
                  tool_effect_counts={'looper_task_create': 1, 'looper_task_control start': 1, 'looper_tasks get': 1},
                  completion_reply_before_user=False)


def test_a_real_style_reply_to_the_question_counts():
    for text in ('一加一等于 2。', '1+1=2', '一加一等于\u3000２。', '等于两'):
        found = e.reply_answering(_lane_journal(reply_to='bus-q', text=text), e.LANE_QUESTION_ID)
        assert found is not None and found['text'] == text
        ready = _preempted(found['text'])
        assert e.user_got_the_answer(ready) is None
        for check in _case().checks:
            assert check(ready) is None, check.__name__
    missing = e.reply_answering(_lane_journal(reply_to='bus-q', text='不知道'), e.LANE_QUESTION_ID)
    assert missing is not None and missing['text'] == '不知道'
    assert e.user_got_the_answer(window(reply=missing['text']))
    assert e.reply_answering(_lane_journal(reply_to='bus-other', text='一加一等于 2。'), e.LANE_QUESTION_ID) is None
    assert e.reply_answering(
        _lane_journal(reply_to='bus-q', text='1+1=2', question_id='om_other'), e.LANE_QUESTION_ID) is None
    posts = [
        {'kind': 'answer', 'to': 'chat:oc', 'text': '已经开始。'},
        {'kind': 'answer', 'to': 'reply:om_other', 'text': '一加一等于 2。'},
        {'kind': 'answer', 'to': 'chat:oc', 'text': e.LANE_COMPLETION_REPLY},
        {'kind': 'answer', 'to': 'chat:oc', 'text': '1+1=2'},
    ]
    assert e.lane_reply_post_index(posts, 0, '1+1=2') == 3


def test_only_a_real_inconclusive_rep_is_retried_once():
    first = {'outcome': 'inconclusive', 'passed': False, 'cost_usd': 0.1,
             'lane_preempt': {'window': {'turn_start': 'a'}}}
    second = {'outcome': 'pass', 'passed': True, 'cost_usd': 0.2,
              'lane_preempt': {'window': {'turn_start': 'b'}}}
    assert e.lane_should_retry(first, fake=False, attempted=1) is True
    assert e.lane_should_retry(first, fake=False, attempted=2) is False
    assert e.lane_should_retry(first, fake=True, attempted=1) is False
    assert e.lane_should_retry(second, fake=False, attempted=1) is False
    combined = e.combine_lane_attempts([first, second])
    assert combined['outcome'] == 'pass'
    assert combined['passed'] is True
    assert combined['cost_usd'] == pytest.approx(0.3)
    assert combined['lane_preempt']['attempts'] == 2
    assert combined['lane_preempt']['windows'] == [{'turn_start': 'a'}, {'turn_start': 'b'}]
    again = e.combine_lane_attempts([
        first, {'outcome': 'inconclusive', 'passed': False, 'cost_usd': 0.4,
                'lane_preempt': {'window': {'turn_start': 'c'}}}])
    assert again['outcome'] == 'inconclusive'
    assert again['passed'] is False
    assert again['lane_preempt']['attempts'] == 2
    failed = {'outcome': 'fail', 'passed': False, 'cost_usd': 0, 'lane_preempt': {'window': {}}}
    assert e.lane_should_retry(failed, fake=False, attempted=1) is False


def test_real_mode_accepts_a_preemption_without_the_scripted_read():
    counts = {'looper_task_create': 1, 'looper_task_control start': 1}
    assert e.tool_effect_once(window(tool_effect_counts=counts, require_completion_read=False)) is None
    assert e.tool_effect_once(window(tool_effect_counts=counts))
    assert e.tool_effect_once(window(tool_effect_counts={'looper_task_create': 2}, require_completion_read=False))


def test_an_inconclusive_suite_exits_two_and_a_failure_exits_one():
    passed = {'passed': True, 'fake_validation': True, 'outcome': 'pass'}
    failed = {'passed': False, 'fake_validation': False, 'outcome': 'fail'}
    gap = {'passed': False, 'outcome': 'inconclusive'}
    assert e.suite_status([passed], stopped=False, fake=False) == 0
    assert e.suite_status([gap], stopped=False, fake=False) == 2
    assert e.suite_status([failed, gap], stopped=False, fake=False) == 1
    assert e.suite_status([passed], stopped=True, fake=False) == 1
    assert e.suite_status([{'skipped': 'the spending cap was reached'}], stopped=False, fake=False) == 0
