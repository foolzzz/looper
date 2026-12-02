"""A task Manager pool a test leaves behind never reaches the next test."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path

import pytest

from looper.agents.tiers.task_manager import TaskManagerPool, current_pool
from tests.conftest import own_task_manager_pool


def test_a_task_manager_pool_left_behind_is_not_the_next_tests(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def leave_one() -> None:
        pool = TaskManagerPool(tmp_path, "unused", max_resident=lambda: 1)
        pool._ticker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await pool._ticker
        assert current_pool() is pool

    asyncio.run(leave_one())
    # The pool stays registered, as one an earlier test left behind does when it never shuts down.
    # The next test's fixture drops it; no ordering between tests is assumed.
    assert current_pool() is not None
    own_task_manager_pool(monkeypatch)
    assert current_pool() is None
