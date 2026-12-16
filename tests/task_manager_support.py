"""Scripted native CLI and collecting sink for task Manager lifecycle checks."""
from __future__ import annotations

import json
import subprocess
import sys
import time
from dataclasses import replace
from unittest.mock import AsyncMock

from looper.agents import outbound_hook, task_conversations_settings, task_manager_safety, task_manager_sandbox
from looper.agents import task_manager_edit, task_manager_settings
from looper.agents.agent_settings import AgentSettings
from looper.agents.profile_registry import builtin_resolved_profile
from looper.db import projects, tasks
from tests.db_support import until
from evals.prompt_regression.fake_readback import SOURCE as READBACK_SOURCE
from looper.agents import claude_cli
from tests.fake_claude import fake_claude


class Sink:
    def __init__(self):
        self.deltas, self.tools, self.events, self.finals = [], [], [], []

    async def delta(self, text):
        self.deltas.append(text)

    async def tool(self, record):
        self.tools.append(record)

    async def event(self, kind, payload):
        self.events.append((kind.value, dict(payload)))

    async def final(self, text, outcome):
        self.finals.append((text, outcome))

    async def done(self):
        await until(lambda: bool(self.finals), "the task Manager's final reply")


class NativeTaskManager:
    def __init__(self, monkeypatch, tmp_path):
        self.root, self.transcript = tmp_path, tmp_path / "native-transcript.jsonl"
        self.settings = AgentSettings(profile=builtin_resolved_profile())
        monkeypatch.setattr(task_conversations_settings, "_enabled", True)
        monkeypatch.setattr(task_conversations_settings, "_manager_answers", True)
        monkeypatch.setattr(task_conversations_settings, "_manager_mcp", ())
        monkeypatch.setattr(outbound_hook, "known_enabled", lambda: False)
        monkeypatch.setattr(task_manager_safety, "gate", AsyncMock(return_value=None))
        # The direct session runs on macOS only; these lifecycle tests use a scripted CLI on any platform.
        monkeypatch.setattr(task_manager_sandbox, "SUPPORTED_PLATFORM", sys.platform)
        # A direct launch puts a private looper-edit directory on PATH; these lifecycle tests keep it out of the
        # operator's cache. ``test_task_manager_edit_wiring_db`` restores ``real_edit_bin``.
        self.real_edit_bin, self.edit_dir = task_manager_edit.edit_bin, tmp_path / "stub-edit-bin"
        monkeypatch.setattr(task_manager_edit, "edit_bin", lambda environment, *, forbidden: self.edit_dir)

        async def read_settings(task, **_):
            return self.settings

        monkeypatch.setattr(task_manager_settings, "load_task_manager_settings", read_settings)
        self.executable = fake_claude(tmp_path / "scripted-claude", f'''
import sys, json, os, uuid, subprocess
from pathlib import Path
log = Path({str(self.transcript)!r})
def record(value):
    with log.open('a') as stream:
        stream.write(json.dumps(value) + '\\n')
def emit(value):
    print(json.dumps(value), flush=True)
if '--version' in sys.argv:
    print('2.1.332 (Claude Code)'); sys.exit()
exec({READBACK_SOURCE!r})
resuming = '--resume' in sys.argv
record({{'kind':'launch', 'command':sys.argv[1:], 'cwd':os.getcwd(), 'path':os.environ.get('PATH'),
         'tmpdir':os.environ.get('CLAUDE_CODE_TMPDIR'), 'tmpdir_exists':os.path.isdir(os.environ.get('CLAUDE_CODE_TMPDIR') or ''),
         'environment':{{key:os.environ.get(key) for key in ('LOOPER_TASK_MANAGER','LOOPER_AGENT_RUN','SERVER_PRIVATE')}}}})
session = sys.argv[sys.argv.index('--resume')+1] if resuming else uuid.uuid4().hex
if resuming and Path('reject-resume').exists():
    print('Synthetic missing session', file=sys.stderr); sys.exit(2)
if resuming and Path('wrong-resume').exists():
    session = 'wrong-session'
total = .1 if resuming else 0
measurement_config = {{}}
def finish(text):
    global total
    total += .1
    emit({{'type':'result','subtype':'success','result':text,'session_id':session,
           'total_cost_usd':total,'usage':{{'input_tokens':10,'output_tokens':5}},
           **({{'usage_complete':False}} if measurement_config.get('unknown_cost') else {{}})}})
for line in sys.stdin:
    data = json.loads(line)
    if data.get('type') == 'control_request' and data['request']['subtype'] in READBACK_SUBTYPES:
        record({{'kind':'control', 'subtype':data['request']['subtype']}})
        answer = readback_answer(data['request'], str(log.with_name('readback-override.json')))
        if answer is not None:
            kind, body = answer
            emit({{'type':'control_response','response':{{'subtype':kind,'request_id':data['request_id'],
                  **({{'response':body}} if kind == 'success' else {{'error':body}})}}}})
        continue
    if data.get('type') == 'control_request':
        emit({{'type':'control_response','response':{{'subtype':'success','request_id':data['request_id']}}}})
        finish('stopped')
        continue
    text = data.get('message',{{}}).get('content','')
    config_path = Path('context-probe.json')
    measurement_config = json.loads(config_path.read_text()) if config_path.exists() else {{}}
    record({{'kind':'input','text':text,'session':session}})
    override_file = str(log.with_name('readback-override.json'))
    mode = init_mode(override_file)
    init_event = {{'type':'system','subtype':'init','session_id':session, **init_fields(override_file)}}
    if mode == 'normal':
        import time as _time
        _time.sleep(init_delay(override_file))
        emit(init_event)
    if text == 'wait':
        continue
    if text == '/compact':
        behavior = measurement_config.get('compaction', 'success')
        if behavior == 'wait':
            continue
        if behavior == 'failure':
            emit({{'type':'result','subtype':'error','is_error':True,'session_id':session}})
            continue
        if behavior != 'missing':
            post = measurement_config.get('post_tokens', 20)
            metadata = {{'trigger':'manual', 'pre_tokens':measurement_config.get('context_tokens', 120)}}
            if post is not None:
                metadata['post_tokens'] = post
            emit({{'type':'system','subtype':'compact_boundary','compact_metadata':metadata}})
            if post is not None:
                emit({{'type':'assistant','message':{{'content':[], 'usage':{{'input_tokens':post}}}}}})
        finish('compacted')
        continue
    if measurement_config.get('context_tokens') is not None:
        emit({{'type':'assistant','message':{{'content':[], 'usage':{{'input_tokens':measurement_config['context_tokens']}}}}}})
    if text == 'write':
        Path('changed.txt').write_text('changed')
    if text.startswith(('mv:', 'gitmv:')):
        old, new = text.split(':', 1)[1].rstrip('!').split('>')
        if text.startswith('gitmv:'):
            subprocess.run(['git', 'mv', old, new], check=True)
        else:
            os.rename(old, new)
        if text.endswith('!'):
            Path(new).write_text('moved and edited by the turn\\n')
    if text.startswith('sh:'):
        subprocess.run(text[3:], shell=True, check=True)
    if text.startswith('revert:'):
        subprocess.run(['git', 'checkout', '--', text[7:]], check=True)
    if text.startswith('edit:'):
        for name in text[5:].split(','):
            Path(name).write_text('changed by the turn\\n')
    if mode != 'bare':
        if partial_tool(override_file):
            emit({{'type':'stream_event','event':{{'type':'content_block_start','content_block':{{'type':'tool_use','id':'p','name':partial_tool(override_file)}}}}}})
        emit({{'type':'stream_event','event':{{'delta':{{'type':'text_delta','text':'one'}}}}}})
        emit({{'type':'stream_event','event':{{'delta':{{'type':'text_delta','text':'two'}}}}}})
        emit({{'type':'assistant','message':{{'content':[{{'type':'tool_use','id':'tool-call','name':tool_name(override_file),'input':{{'command':'cat sample'}}}}]}}}})
        emit({{'type':'user','message':{{'content':[{{'type':'tool_result','tool_use_id':'tool-call','content':'contents'}}]}}}})
    if mode == 'late':
        emit(init_event)
    finish('onetwo')
''')

    def records(self, kind):
        if not self.transcript.exists():
            return []
        return [row for line in self.transcript.read_text().splitlines() if (row := json.loads(line))["kind"] == kind]

    async def create(self, db, task_id="task-one", *, status="draft", workspace_mode="in_place", path=None, git=True):
        directory = path or self.root / task_id
        directory.mkdir(parents=True, exist_ok=True)
        # A direct session starts only at a non-bare repository root and records its branch.
        # Callers that need a subdirectory or a plain directory pass git=False.
        if git and not (directory / ".git").exists():
            subprocess.run(["git", "init", "-q", "-b", "main", str(directory)], check=True, capture_output=True)
        project = await projects.create_project(name=f"Synthetic project {task_id}", work_dir=str(directory), pool=db)
        await tasks.create_task(task_id=task_id, requirement="Implement the synthetic feature", project_id=project["id"],
            status=status, work_dir=str(directory), workspace_mode=workspace_mode, workspace_dir=str(directory), pool=db)
        return task_id, project["id"], directory

    def switch_model(self, name):
        profile = self.settings.profile
        resolved = replace(profile.resolved_model, model=replace(profile.resolved_model.model, name=name))
        self.settings = replace(self.settings, profile=replace(profile, resolved_model=resolved))


async def submit_and_wait(pool, task_id, text="reply", *, message_id="message-one", history=()):
    sink = Sink()
    result = await pool.submit(task_id, text, message_id=message_id, sink=sink, history=history)
    assert result.state == "started"
    await sink.done()
    await until(lambda: not pool.in_turn(task_id), "the task Manager's turn cleanup")
    return sink


def resume_dies_before_its_first_readback_write(monkeypatch) -> list[int]:
    """Kill the resumed process just before the readback's first request, and block the loop until it is dead.

    Its stdin then fails on the first write while the loop has not reaped the exit: the window a real resume that
    exits at once can hit. Returns the killed pids (empty until it happened)."""
    real_control, killed = claude_cli.ResidentClaude.control, []

    async def control(self, request, **kwargs):
        if "--resume" in self.command and not killed:
            killed.append(self.pid)
            self._process.kill()
            time.sleep(0.3)  # blocks the loop: the process is dead, but the loop has not seen the exit yet
        return await real_control(self, request, **kwargs)

    monkeypatch.setattr(claude_cli.ResidentClaude, "control", control)
    return killed
