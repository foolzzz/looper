"""``--stable-context`` turns the Manager state block on in the run's own database."""

import asyncio
import importlib.util
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from evals import assistant_experience as e
from looper.agents.tiers.state_view import STABLE_CONTEXT_CONTRACT
from tests.db_support import DSN


def _stand_in():
    spec = importlib.util.spec_from_file_location('lark_cli_stand_in', e.lark.HERE / 'tests/lark_cli_stand_in.py')
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _manager_prompts(database_url: str) -> list[str]:
    """System prompts the Manager recorded, in turn order, while the disposable database still exists."""
    import asyncpg

    async def read() -> list[str]:
        conn = await asyncpg.connect(database_url)
        try:
            rows = await conn.fetch(
                "SELECT metadata->>'system_prompt' AS prompt FROM llm_records "
                "WHERE agent_id = 'manager' ORDER BY id")
            return [row['prompt'] or '' for row in rows]
        finally:
            await conn.close()

    return asyncio.run(read())


class _Capture(e.Session):
    def run(self, api, database_url, world_file, log, world, work):
        result = super().run(api, database_url, world_file, log, world, work)
        self.prompts = _manager_prompts(database_url)
        return result


@pytest.mark.parametrize('stable', [False, True])
def test_cli_records_stable_context_in_the_run_metadata(tmp_path, monkeypatch, stable):
    argv = ['assistant_experience', '--fake', '--cases', 'time_now',
            '--pg-url', 'postgresql://localhost:54331/stable_context_eval',
            '--out-dir', str(tmp_path)]
    if stable:
        argv.append('--stable-context')
    monkeypatch.setattr('sys.argv', argv)
    seen = []

    def scripted_run(args, stand_in, root, conversation, *, session):
        seen.append(args.stable_context)
        return {'passed': not session.failing, 'cost_usd': 0,
                'checks': {**{check.__name__: 'synthetic failure' if session.failing else None
                              for check in session.case.checks}, 'reply_received': None}}

    monkeypatch.setattr(e.lark, 'run_once', scripted_run)
    monkeypatch.setattr(e.runner, '_git', lambda: {'commit': 'synthetic'})
    assert e.main() == 0
    assert seen == [stable, stable]
    run = json.loads(next(tmp_path.glob('*-assistant-fake.json')).read_text())
    assert run['stable_context'] is stable
    assert run['mode'] == 'fake'


@pytest.mark.parametrize('stable', [False, True])
def test_stable_context_is_written_in_the_run_database_before_messages(tmp_path, monkeypatch, stable):
    import asyncpg

    executed = []

    async def execute(sql, *args):
        executed.append((sql, args))

    conn = SimpleNamespace(execute=AsyncMock(side_effect=execute), fetch=AsyncMock(return_value=[]),
                           fetchval=AsyncMock(return_value=0), close=AsyncMock())
    monkeypatch.setattr(asyncpg, 'connect', AsyncMock(return_value=conn))
    monkeypatch.setattr(e.runner, 'select_agent', lambda *args, **kwargs: None)

    class SettingsRead(Exception):
        pass

    class Api:
        def __init__(self):
            self.calls = []

        def post(self, path, body):
            self.calls.append((path, body))
            if path.endswith('/get'):
                raise SettingsRead
            return {'result': {}}

    args = SimpleNamespace(model='sonnet', manager_model=None, stable_context=stable)
    session = e.Session(args, e.CASES[0], None, False, None)
    api = Api()
    with pytest.raises(SettingsRead):
        session.run(api, 'unused', tmp_path / 'world', tmp_path / 'log', {}, tmp_path)
    writes = [item for item in executed if item[1] and item[1][0] == 'manager.stable_context']
    if stable:
        assert writes == [("INSERT INTO system_settings (key, value) VALUES ($1, $2) "
                           "ON CONFLICT (key) DO UPDATE SET value = $2", ('manager.stable_context', 'true'))]
    else:
        assert writes == []
    assert all('stable_context' not in path for path, _body in api.calls)


@pytest.mark.skipif(not DSN, reason='LOOPER_TEST_DATABASE_URL is not set')
@pytest.mark.parametrize('stable', [False, True])
def test_fake_run_prompt_contains_the_stable_contract_only_when_asked(tmp_path, monkeypatch, stable):
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(tmp_path / 'claude'))
    stand_in = _stand_in()
    args = SimpleNamespace(fake=True, model='sonnet', manager_model=None, manager_effort=None,
                           claude=None, timeout=120, pg_url=DSN, port=0, stable_context=stable)
    case = next(item for item in e.CASES if item.id == 'time_now')
    session = _Capture(args, case, stand_in, False, None)
    if not stable:
        # A missing row is on. This case asks for the contract off, so store false before the turn reads it.
        real_run = session.run

        def run(api, database_url, world_file, log, world, work):
            from evals.prompt_regression.dialogs import _turn_on
            _turn_on(database_url, 'manager.stable_context', 'false')
            return real_run(api, database_url, world_file, log, world, work)

        session.run = run
    result = e.lark.run_once(args, stand_in, tmp_path / 'run', 'direct', session=session)
    assert result['checks']['reply_received'] is None, result
    assert session.prompts, 'the Manager recorded no system prompt'
    assert [STABLE_CONTEXT_CONTRACT in prompt for prompt in session.prompts] == [stable] * len(session.prompts)


@pytest.mark.skipif(not DSN, reason='LOOPER_TEST_DATABASE_URL is not set')
def test_fake_run_prompt_contains_the_stable_contract_when_no_row_is_stored(tmp_path, monkeypatch):
    """No ``manager.stable_context`` row: the shipped default puts the contract in the prompt."""
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(tmp_path / 'claude'))
    stand_in = _stand_in()
    args = SimpleNamespace(fake=True, model='sonnet', manager_model=None, manager_effort=None,
                           claude=None, timeout=120, pg_url=DSN, port=0, stable_context=False)
    case = next(item for item in e.CASES if item.id == 'time_now')
    session = _Capture(args, case, stand_in, False, None)
    result = e.lark.run_once(args, stand_in, tmp_path / 'run', 'direct', session=session)
    assert result['checks']['reply_received'] is None, result
    assert session.prompts, 'the Manager recorded no system prompt'
    assert [STABLE_CONTEXT_CONTRACT in prompt for prompt in session.prompts] == [True] * len(session.prompts)
