"""Choosing a profile for the task Manager and moving a profile to another runtime serialise on one lock.

Each selection decides on the profile's runtime and then writes; a profile edit decides on the roles that select the
profile and then writes. Without a shared lock both decisions can pass on the state the other one is about to change,
and the task Manager can end on a runtime without a shell sandbox. The selection is operator-only: the client policy
refuses an API client before the call reaches the registry lock, so the selection side acts as the operator. The move
is the profile-edit dispatch path with ``operator=False`` (the default of ``update_profile``): no client policy stands
in front of an in-process edit, and with the direct sandbox not required its only guard is the typed ``operator_only``
refusal once the profile is selected for the task Manager. The selection is paused after its decision and before its
write (the first ``check_selection`` for the task Manager) while the move waits for the same lock; once the pause ends,
the two cannot both land and nothing selects the profile on the no-sandbox runtime.

The profile is a copy of the built-in Claude Code one that nothing selects yet, so the move is not guarded by the
roles that select it at the time it starts.
"""
from __future__ import annotations

import asyncio

import pytest

from looper.agents import profile_registry as registry
from looper.agents import task_manager_settings as settings
from looper.agents.ops import OpError
from tests.db_support import run_db, v1_api
from tests.test_task_manager_dsh_entries_db import DSH_RUNTIME, _dsh_profile, isolated  # noqa: F401  (autouse fixture)
from tests.test_task_manager_profile_db import create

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

        async def non_operator_move():
            # A non-operator profile edit the client policy does not gate: update_profile's default operator=False,
            # and the sandbox is not required, so only the operator_only guard of a used profile can stop it.
            try:
                await registry.update_profile(RACE, {"runtime_id": DSH_RUNTIME, "model_id": model_id})
            except OpError as exc:
                return "refused", exc.details
            return "applied", None

        async with v1_api(tmp_path, db) as call:
            select = asyncio.create_task(call(operation, body))
            await asyncio.wait_for(reached.wait(), 20)
            move = asyncio.create_task(non_operator_move())
            # An unserialised move commits inside this pause; a serialised one is still waiting for the lock.
            await asyncio.sleep(0.5)
            gate.set()
            status_select, answer_select = await asyncio.wait_for(select, 20)
            outcome_move, details_move = await asyncio.wait_for(move, 20)
        assert (status_select, outcome_move) != (200, "applied"), (answer_select, details_move)
        # The serialised move loses the race after the selection lands, and is refused by the typed operator guard.
        assert status_select == 200 and details_move == {"reason": "operator_only"}, (
            status_select, answer_select, outcome_move, details_move)
        assert await db.fetchval(SELECTED_ON_DSH, DSH_RUNTIME) == 0, (status_select, outcome_move)
    run_db(check, monkeypatch)
