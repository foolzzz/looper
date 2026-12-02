"""Lane preemption of a completion turn: fake lanes on, fake lanes off, and a leftover child."""
from datetime import datetime, timezone
import importlib.util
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
    assert result['passed'], result['checks']
    return result['lane_preempt']


@pytest.mark.skipif(not DSN, reason='LOOPER_TEST_DATABASE_URL is not set')
def test_lanes_on_answers_before_the_completion_turn(tmp_path, monkeypatch):
    measured = _run(tmp_path, monkeypatch, lanes=True)
    assert measured['lanes'] is True
    assert measured['interrupted'] is True
    assert measured['user_first_reply_ms'] < measured['hold_ms']
    assert measured['notice_count'] == 1
    assert measured['stopped_note_count'] == 1
    assert measured['leftover_children'] == 0
    assert measured['tool_effect_counts'].get('looper_tasks get') == 1
    assert all(count == 1 for count in measured['tool_effect_counts'].values())
    print(json.dumps(measured))


@pytest.mark.skipif(not DSN, reason='LOOPER_TEST_DATABASE_URL is not set')
def test_lanes_off_waits_for_the_completion_reply(tmp_path, monkeypatch):
    measured = _run(tmp_path, monkeypatch, lanes=False)
    assert measured['lanes'] is False
    assert measured['interrupted'] is False
    assert measured['completion_reply_before_user'] is True
    assert measured['notice_count'] == 0
    assert measured['stopped_note_count'] == 0
    assert measured['leftover_children'] == 0
    assert measured['user_first_reply_ms'] is not None
    assert measured['tool_effect_counts'].get('looper_tasks get') == 1
    print(json.dumps(measured))
