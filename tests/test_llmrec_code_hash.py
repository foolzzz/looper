"""The controller fingerprints code once without stalling health checks."""

import asyncio
from collections import Counter
import os
from pathlib import Path
import threading
import time
from unittest.mock import AsyncMock

import httpx
import pytest

from looper.agents.llmrec import ROUTE_FORMAT
from looper.agents.llmrec import control
from looper.db import system_settings
from tests.time_scale_support import time_scale


@pytest.fixture
def healthy_proxy(monkeypatch):
    code = control.code_sha256()
    state = {'pid': 1234, 'instance': 'owned', 'start_time': 'owned-start', 'port': 12345,
             'code_sha256': code, 'config_sha256': control.config_sha256(code, '')}
    health = {**state, 'route_format': ROUTE_FORMAT, 'features': {'translate': 1}}
    monkeypatch.setattr(control, '_code_hash', None, raising=False)
    monkeypatch.setattr(control.ProxyControl, '_state', lambda self: state)
    monkeypatch.setattr(control.ProxyControl, '_running', AsyncMock(return_value=True))
    monkeypatch.setattr(system_settings, 'get_settings', AsyncMock(return_value={}))
    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kwargs: client(**kwargs,
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=health))))
    return health


def test_startup_and_repeated_health_checks_read_code_once_per_process(tmp_path, monkeypatch, healthy_proxy):
    reads = Counter()
    read_bytes = Path.read_bytes

    def counted_read(path):
        reads[path] += 1
        return read_bytes(path)

    monkeypatch.setattr(Path, 'read_bytes', counted_read)

    async def run():
        owners = [control.ProxyControl(tmp_path, '', enabled=True) for _ in range(2)]
        await asyncio.gather(*(owner.at_start([]) for owner in owners))
        startup_reads = reads.copy()
        for owner in owners:
            for _ in range(3):
                assert await owner._health() == healthy_proxy
                assert not owner._outdated
        assert reads == startup_reads

    asyncio.run(run())
    root = Path(control.__file__).resolve().parents[2]
    files = set((root / 'agents' / 'llmrec').glob('*.py')) | {
        root / 'db' / 'llm_requests.py', root / 'db' / 'gateway.py'}
    assert reads == Counter({path: 1 for path in files})


def loop_tick_attempts(env=None):
    """Attempts for the loop-tick measurement: 1 unless the self-hosted pool sets LOOPER_TEST_LOOP_TICK_ATTEMPTS.

    The pool shards share CPUs between workers, so one scheduling stall of the event loop (measured 0.40 s and 0.74 s
    against the 0.25 s bound) can fail a run that passes alone and on hosted runners. A code read that really blocks
    the loop stalls it for the whole 0.5 s read in every attempt, so a retry cannot hide that regression.
    """
    raw = (os.environ if env is None else env).get('LOOPER_TEST_LOOP_TICK_ATTEMPTS')
    if raw is None:
        return 1
    # Strict: a set but invalid or out-of-range value is a CI configuration error, never a silent default.
    if not raw.isdigit() or not 1 <= int(raw) <= 3:
        raise ValueError(f'LOOPER_TEST_LOOP_TICK_ATTEMPTS must be 1, 2 or 3, got {raw!r}')
    return int(raw)


@pytest.mark.parametrize('raw, expected', [(None, 1), ('1', 1), ('2', 2), ('3', 3)])
def test_loop_tick_attempts_parsing(raw, expected):
    assert loop_tick_attempts({} if raw is None else {'LOOPER_TEST_LOOP_TICK_ATTEMPTS': raw}) == expected


@pytest.mark.parametrize('raw', ['', 'x', '0', '-2', '4', '9', ' 2', '2.0'])
def test_loop_tick_attempts_refuses_invalid_values(raw):
    with pytest.raises(ValueError, match='LOOPER_TEST_LOOP_TICK_ATTEMPTS'):
        loop_tick_attempts({'LOOPER_TEST_LOOP_TICK_ATTEMPTS': raw})


def test_slow_code_reads_leave_loop_ticking_during_startup_and_health(tmp_path, monkeypatch, healthy_proxy):
    # A blocked loop shows a gap as long as one read (.5 s); .25 s is that bound at half. Scaling the read and the
    # allowed gap together keeps the ratio, so a slower runner's scheduling jitter is not mistaken for a stall.
    scale = time_scale()
    read_bytes = Path.read_bytes
    read_threads = set()

    def slow_read(path):
        read_threads.add(threading.get_ident())
        time.sleep(.5 * scale)
        return read_bytes(path)

    monkeypatch.setattr(Path, 'read_bytes', slow_read)

    async def run():
        ticks = []
        done = asyncio.Event()

        async def ticker():
            while not done.is_set():
                ticks.append(time.monotonic())
                await asyncio.sleep(.05)
            ticks.append(time.monotonic())

        task = asyncio.create_task(ticker())
        await asyncio.sleep(0)
        try:
            owner = control.ProxyControl(tmp_path, '', enabled=True)
            await owner.at_start([])
            for _ in range(3):
                assert await owner._health() == healthy_proxy
        finally:
            done.set()
            await task
        assert len(ticks) >= 5
        return max(b - a for a, b in zip(ticks, ticks[1:]))

    attempts = loop_tick_attempts()
    for attempt in range(1, attempts + 1):
        # Each attempt must read the code again, or the retry would measure nothing.
        monkeypatch.setattr(control, '_code_hash', None, raising=False)
        gap = asyncio.run(asyncio.wait_for(run(), 30 * scale))
        if gap < .25 * scale:
            break
        print(f'loop tick gap {gap:.3f}s >= {.25 * scale:.3f}s on attempt {attempt}/{attempts}')
    assert gap < .25 * scale
    assert read_threads and threading.get_ident() not in read_threads


def test_different_proxy_hash_is_outdated_and_replaced(tmp_path, monkeypatch, healthy_proxy):
    async def run():
        owner = control.ProxyControl(tmp_path, '', enabled=True)
        await owner.at_start([])
        healthy_proxy['code_sha256'] = 'different-code'
        assert await owner._health() == healthy_proxy
        assert owner._outdated
        stopped = AsyncMock()
        monkeypatch.setattr(owner, '_stop', stopped)
        monkeypatch.setattr(asyncio, 'create_subprocess_exec', AsyncMock(side_effect=OSError('no spawn')))
        with pytest.raises(OSError, match='no spawn'):
            await owner._start()
        stopped.assert_awaited_once_with(owner._state())

    asyncio.run(run())
