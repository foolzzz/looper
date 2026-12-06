"""Operator recording status and Manager recording limits."""

import asyncio
from datetime import datetime, timezone
import os

import httpx

from looper.agents import proc_tree
from looper.agents.keeper import write_json
from looper.agents.llmrec import ROUTES_DIR, STATE_FILE, RouteFile, control
from looper.agents.llmrec.proxy import Proxy
from looper.agents.llmrec.writer import DbSink
from looper.db import system_settings
from tests.db_support import run_db, v1_api
from tests.test_manager_schedule_tools_db import _confirm
from tests.test_ops_tasks_db import _Chat


def test_operator_status_reconciles_mixed_proxy_traffic(tmp_path, monkeypatch):
    async def upstream(reader, writer):
        try:
            head = await reader.readuntil(b'\r\n\r\n')
            for line in head.split(b'\r\n')[1:]:
                name, _, value = line.partition(b':')
                if name.lower() == b'content-length':
                    await reader.readexactly(int(value))
                    break
            writer.write(b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n'
                         b'Content-Length: 2\r\nConnection: close\r\n\r\n{}')
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def check(pool):
        async with await asyncio.start_server(upstream, '127.0.0.1', 0) as server:
            route = RouteFile(id='a' * 22, upstream=f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}',
                              agent_id='worker-test', created_at=datetime.now(timezone.utc).isoformat())
            route.write(tmp_path / ROUTES_DIR / f'{route.id}.json')
            sink = DbSink(pool)
            proxy = Proxy(tmp_path, sink=sink)
            await proxy.start()
            writer = asyncio.create_task(sink.run())
            owner = control.ProxyControl(tmp_path, '', enabled=True)
            monkeypatch.setattr(control, '_control', owner)
            try:
                write_json(tmp_path / STATE_FILE, {
                    'instance': proxy.instance, 'pid': os.getpid(), 'port': proxy.port,
                    'start_time': await asyncio.to_thread(proc_tree._start_time, os.getpid()),
                })
                async with httpx.AsyncClient(base_url=f'http://127.0.0.1:{proxy.port}', trust_env=False) as client:
                    routed = f'/r/{route.id}'
                    assert (await client.post(routed + '/v1/messages', json={'messages': []})).status_code == 200
                    assert (await client.get(routed + '/api/hello')).status_code == 200
                    assert (await client.post(routed + '/v1/messages', content=b'{')).status_code == 200
                    # Wait for both captures to reach PostgreSQL before forcing the next sink offer to fail.
                    async with asyncio.timeout(5):
                        while sink.recorded + sink.gaps < 2:
                            await asyncio.sleep(0.01)
                    sink.max_pending_bytes = 0
                    assert (await client.post(routed + '/v1/messages', json={'messages': []})).status_code == 200
                    async with asyncio.timeout(3):
                        while True:
                            response = await client.get('/llmrec/health')
                            assert response.status_code == 200
                            health = response.json()
                            if health['dropped'] and health['skipped']:
                                break
                            await asyncio.sleep(0.01)
                async with v1_api(tmp_path, pool) as call:
                    code, status = await call('/api/v1/llmrec_settings/get')
                    assert code == 200, status
                    assert status['result']['request_count'] == 2
                for counters in (health, status['result']['proxy']):
                    categories = ('recorded', 'gaps', 'dropped', 'skipped')
                    assert counters['requests'] == sum(counters[key] for key in categories) == 4
                    assert [counters[key] for key in categories] == [1, 1, 1, 1]
                    assert counters['gap_reasons'] == {'unparsable_request': 1}
                    assert counters['skip_reasons'] == {'non_model_no_body': 1}
            finally:
                owner.release_state_file()
                await proxy.close(grace_s=0)
                await sink.close(timeout=1)
                await writer

    run_db(check, monkeypatch, timeout=15)


def test_manager_reads_and_changes_recording_limits_after_confirmation(tmp_path, monkeypatch):
    async def check(pool):
        monkeypatch.setattr(control, '_control', None)
        chat = _Chat(tmp_path)
        (view,) = await chat.say('查看录制保留限制', ('looper_settings', {'action': 'view'}))
        limits = view['result']['llmrec']
        assert limits['retention_days'] == {
            'value': 7, 'source': 'built-in', 'built_in': 7, 'minimum': 1, 'maximum': 90}
        assert limits['max_total_mb'] == {
            'value': 2048, 'source': 'built-in', 'built_in': 2048, 'minimum': 256, 'maximum': 65536}
        (asked,) = await chat.say('保留90天，容量256MiB', ('looper_settings', {
            'action': 'llmrec', 'llmrec': {'retention_days': 90, 'max_total_mb': 256}}))
        assert asked['status'] == 'needs_confirmation', asked
        assert await system_settings.get_settings(['llmrec.retention_days', 'llmrec.max_total_mb']) == {}
        done = await _confirm(chat, asked)
        assert done['status'] == 'ok', done
        async with v1_api(tmp_path, pool) as call:
            code, saved = await call('llmrec_settings.get')
            assert code == 200, saved
            assert saved['result']['proxy']['skipped'] == 0
            assert saved['result']['proxy']['skip_reasons'] == {}
            assert saved['result']['retention_days']['value'] == 90
            assert saved['result']['max_total_mb']['value'] == 256
        (asked,) = await chat.say('恢复内置限制', ('looper_settings', {
            'action': 'llmrec', 'llmrec': {'retention_days': None, 'max_total_mb': None}}))
        assert asked['status'] == 'needs_confirmation', asked
        done = await _confirm(chat, asked)
        assert done['status'] == 'ok', done
        (view,) = await chat.say('查看限制', ('looper_settings', {'action': 'view'}))
        assert view['result']['llmrec'] == limits

    run_db(check, monkeypatch, timeout=30)


def test_manager_refuses_invalid_limits_and_recording_controls(tmp_path, monkeypatch):
    async def check(pool):
        chat = _Chat(tmp_path)
        for values in ({}, {'retention_days': 91}, {'max_total_mb': 255}, {'max_total_mb': 65537},
                       {'retention_days': True}, {'enabled': False}, {'purge': True}):
            (reply,) = await chat.say('修改限制', ('looper_settings', {'action': 'llmrec', 'llmrec': values}))
            assert reply['status'] == 'error' and reply['error']['code'] == 'invalid', reply
        assert await system_settings.get_settings(['llmrec.enabled', 'llmrec.retention_days', 'llmrec.max_total_mb']) == {}
        names = {tool['name'] for tool in chat.ops.listing()}
        assert not any('llm_requests' in name or 'llmrec_settings' in name for name in names)

    run_db(check, monkeypatch, timeout=30)
