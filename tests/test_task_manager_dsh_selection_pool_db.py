"""Waiting for the profile registry lock must not starve the connection pool of the choice that holds it.

A task Manager selection decides and writes under the registry lock a runtime move of the profile takes. Every
request waiting for that lock holds a pool connection, so a selection that needs a second pool connection while it
holds the lock can never get one once enough requests wait: the pool stops for everyone and only a restart helps.
Here the pool has ``POOL`` connections, the selection is paused inside the lock, and ``POOL - 1`` profile edits wait
for the lock; the paused selection must still finish, and so must an unrelated read and every edit.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import pytest

from looper.agents import agent_settings, profile_registry as registry
from looper.agents import task_manager_settings as settings
from looper.agents.v1_domains import task_create
from tests.db_support import run_db, v1_api
from tests.test_task_manager_dsh_entries_db import isolated  # noqa: F401  (autouse fixture)
from tests.test_task_manager_dsh_selection_race_db import RACE, SELECTIONS
from tests.test_task_manager_profile_db import create

POOL = 6
COPY = ("INSERT INTO agent_profiles(id,name,runtime_id,model_id) SELECT $1,$2,runtime_id,model_id "
        "FROM agent_profiles WHERE id='agent-claude-code-opus'")


@pytest.mark.parametrize(("name", "operation", "arguments"), SELECTIONS, ids=[s[0] for s in SELECTIONS])
def test_a_selection_holding_the_lock_finishes_while_the_pool_waits_for_it(
        monkeypatch, tmp_path, name, operation, arguments) -> None:
    out: dict = {}

    async def check(db):
        owner = await create(db, tmp_path)
        await db.execute(COPY, RACE, "Race Claude")
        for i in range(POOL - 1):
            await db.execute(COPY, f"tm-w{i}", f"W{i}")
        body = {**arguments, **({"project_id": owner["id"]} if operation == "tasks.create_draft" else {})}
        held, reached, gate = [], asyncio.Event(), asyncio.Event()
        real_lock, real_check = registry.selection_lock, registry.check_selection

        @asynccontextmanager
        async def tracked():
            async with real_lock() as conn:
                held.append(conn)
                try:
                    yield conn
                finally:
                    held.pop()

        async def paused(profile_id, roles, *args, **kwargs):
            # Only the decision made while the lock is held: the pause is where a second connection would be needed.
            if held and "task_manager" in list(roles) and not reached.is_set():
                reached.set()
                await gate.wait()
            return await real_check(profile_id, roles, *args, **kwargs)

        # each entry binds the lock and the check where it imports them
        for module in (registry, settings, task_create):
            if hasattr(module, "selection_lock"):
                monkeypatch.setattr(module, "selection_lock", tracked)
        monkeypatch.setattr(registry, "check_selection", paused)
        monkeypatch.setattr(settings, "check_selection", paused)
        async with v1_api(tmp_path, db) as call:
            # The selection is operator-only (a client is refused before the lock); act as the operator so it reaches
            # the registry lock and proves the pool does not starve while it holds it.
            select = asyncio.create_task(call(operation, body))
            await asyncio.wait_for(reached.wait(), 20)
            edits = [asyncio.create_task(registry.update_profile(f"tm-w{i}", {"custom_prompt": f"p{i}"}))
                     for i in range(POOL - 1)]
            await asyncio.sleep(1.5)  # every edit is on its way to, or waiting for, the lock
            out["idle_while_waiting"] = db.get_idle_size()
            gate.set()
            done, _ = await asyncio.wait([select], timeout=10)
            out["selection_finished"] = select in done
            try:
                await asyncio.wait_for(db.fetchval("SELECT 1"), 5)
                out["unrelated_read"] = "ok"
            except TimeoutError:
                out["unrelated_read"] = "blocked"
            if not out["selection_finished"]:
                select.cancel()  # unwedge the pool so the edits and the schema can be cleaned up
                await asyncio.gather(select, return_exceptions=True)
            results = await asyncio.wait_for(asyncio.gather(*edits, return_exceptions=True), 30)
            out["edits_done"] = sum(1 for r in results if not isinstance(r, BaseException))
            if out["selection_finished"]:
                out["status"] = select.result()[0]
    run_db(check, monkeypatch, max_size=POOL, timeout=120)
    assert out["selection_finished"] is True, out
    assert out["status"] == 200, out
    assert out["unrelated_read"] == "ok", out
    assert out["edits_done"] == POOL - 1, out
    # the edits really were holding the pool while they waited
    assert out["idle_while_waiting"] == 0, out


def test_the_role_layer_selection_alone_is_decided_on_the_lock_connection(monkeypatch, tmp_path) -> None:
    """The decision of ``update_role`` reads on the connection that holds the lock, whatever else is running."""
    seen: list = []

    async def check(db):
        await create(db, tmp_path)
        await db.execute(COPY, RACE, "Race Claude")
        real_lock, real_choice = registry.selection_lock, agent_settings.check_task_manager_choice
        locked: list = []

        @asynccontextmanager
        async def tracked():
            async with real_lock() as conn:
                locked.append(conn)
                yield conn

        async def choice(profile_id, *, operator, pool=None):
            seen.append(pool is not None and pool is locked[0])
            return await real_choice(profile_id, operator=operator, **({} if pool is None else {"pool": pool}))

        monkeypatch.setattr(registry, "selection_lock", tracked)
        monkeypatch.setattr(agent_settings, "check_task_manager_choice", choice)
        await agent_settings.update_role("task_manager", {"profile_id": RACE}, operator=True)
    run_db(check, monkeypatch, max_size=POOL, timeout=60)
    assert seen == [True]
