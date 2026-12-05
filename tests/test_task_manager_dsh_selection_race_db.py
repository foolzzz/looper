"""Choosing a profile for the task Manager and moving a profile to another runtime serialise on one lock.

Each selection decides on the profile's runtime and then writes; a profile edit decides on the roles that select the
profile and then writes. Without a shared lock both decisions can pass on the state the other one is about to change,
and the task Manager can end on a runtime without a shell sandbox. Choosing the profile and moving its runtime are
operator-only changes: the client policy refuses an API client before either reaches the lock, so both sides act as
the operator here, and with the direct sandbox required the operator's move onto the no-sandbox DSH runner is refused.
The selection is paused after its decision and before its write (the first ``check_selection`` for the task Manager)
while the move waits for the same lock; once the pause ends, the two cannot both land and nothing selects the profile
on the no-sandbox runtime.

The profile is a copy of the built-in Claude Code one that nothing selects yet, so the move is not guarded by the
roles that select it at the time it starts.
"""
from __future__ import annotations

import asyncio

import pytest

from looper.agents import chat_settings, profile_registry as registry
from looper.agents import task_manager_settings as settings
from tests.db_support import run_db, v1_api
from tests.test_task_manager_dsh_entries_db import DSH_RUNTIME, _dsh_profile, isolated  # noqa: F401  (autouse fixture)
from tests.test_task_manager_profile_db import create
from tests.test_task_manager_sandbox_notice_db import UPDATE

RACE = "tm-race"
# Every place a task Manager selection is stored: the role layer, and a task's own choice (a draft's included).
SELECTED_ON_DSH = (
    "SELECT count(*) FROM (SELECT profile_id FROM agent_setting_layers WHERE scope = 'role' AND role = 'task_manager' "
    "UNION ALL SELECT profile_id FROM task_profile_overrides WHERE role = 'task_manager') s "
    "JOIN agent_profiles p ON p.id = s.profile_id WHERE p.runtime_id = $1")

# (name, operation, arguments): the operator-only operations the selection side is made of. The client policy refuses
# an API client before any of them reaches the registry lock, so every selection here acts as the operator.
SELECTIONS = [
    ("role layer", "agent_settings.update_role", {"role": "task_manager", "values": {"profile_id": RACE}}),
    ("model use", "model_uses.set", {"use_id": "task_manager", "profile_id": RACE}),
    ("task level", "tasks.task_manager_profile_set", {"task_id": "task-profile", "profile_id": RACE}),
    ("draft", "tasks.create_draft", {"task_manager_profile_id": RACE}),
]


@pytest.mark.parametrize(("name", "operation", "arguments"), SELECTIONS, ids=[s[0] for s in SELECTIONS])
def test_a_selection_and_a_runtime_move_of_its_profile_cannot_both_land(
        monkeypatch, tmp_path, name, operation, arguments) -> None:
    async def check(db):
        owner = await create(db, tmp_path)
        model_id, _ = await _dsh_profile(db)
        await db.execute("INSERT INTO agent_profiles(id,name,runtime_id,model_id) SELECT $1,'Race Claude',"
                         "runtime_id,model_id FROM agent_profiles WHERE id='agent-claude-code-opus'", RACE)
        body = {**arguments, **({"project_id": owner["id"]} if operation == "tasks.create_draft" else {})}
        # Both sides are operator-only by design, so they act as the operator. With the sandbox required the
        # operator's move onto the no-sandbox DSH runner is the side that must be refused, keeping the serialisation
        # guarantee the test proves.
        monkeypatch.setattr(chat_settings, "_task_manager_direct_sandbox", "required")
        reached, gate = asyncio.Event(), asyncio.Event()
        real = registry.check_selection

        async def paused(profile_id, roles, *args, **kwargs):
            # the decision made under the lock (it reads on the lock's connection); a draft's early check is not it
            if kwargs.get("pool") is not None and "task_manager" in list(roles) and not reached.is_set():
                reached.set()
                await gate.wait()
            return await real(profile_id, roles, *args, **kwargs)

        # the role layer imports it from the registry when it runs; the task-level and draft checks bound it already
        monkeypatch.setattr(registry, "check_selection", paused)
        monkeypatch.setattr(settings, "check_selection", paused)
        async with v1_api(tmp_path, db) as call:
            select = asyncio.create_task(call(operation, body))
            await asyncio.wait_for(reached.wait(), 20)
            move = asyncio.create_task(call(UPDATE, {"profile_id": RACE, "fields": {
                "runtime_id": DSH_RUNTIME, "model_id": model_id}}))
            # An unserialised move commits inside this pause; a serialised one is still waiting for the lock.
            await asyncio.sleep(0.5)
            gate.set()
            status_select, answer_select = await asyncio.wait_for(select, 20)
            status_move, answer_move = await asyncio.wait_for(move, 20)
        assert (status_select, status_move) != (200, 200), (answer_select, answer_move)
        assert await db.fetchval(SELECTED_ON_DSH, DSH_RUNTIME) == 0, (status_select, status_move)
    run_db(check, monkeypatch)
