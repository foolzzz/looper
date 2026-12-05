"""An API client's turn never confirms what waits for a confirmation, whichever Manager session it runs in. A write
the client policy lets it make (cancelling a task of its own) reaches the confirmation step in the default Manager's
client session and runs only after the user's confirmation; a write the policy never allows is refused before any
confirmation exists. Runs only when LOOPER_TEST_DATABASE_URL points at a disposable database."""

from dataclasses import replace

import pytest

from looper.agents.ops import Risk, Tool, Turn
from looper.agents.ops.client_policy import MESSAGE, Never, never_message
from looper.agents.ops.service import DEFAULT_SCOPE, ManagerOps, Platform
from looper.agents.turn_context import SpeakerKind
from looper.db import connection
from tests.client_confirm_support import CLIENT_ID, OWN_TASK, cancel_tool, seed_own_task
from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

CANCEL = {"task_id": OWN_TASK, "action": "cancel"}


def _client_turn(message_id: str) -> Turn:
    return Turn(channel="web", chat="cli-synthetic", message_id=message_id, client_id=CLIENT_ID,
                client_name="agent", speaker=SpeakerKind.CLIENT)


def _ops(tools, **scope) -> ManagerOps:
    return ManagerOps(Platform(bus=None, task_router=None), url="http://127.0.0.1:1", token="test-token",
                      **({"scope": replace(DEFAULT_SCOPE, tools={t.name: t for t in tools}, **scope)} if scope
                         else {"tools": tuple(tools)}))


def test_a_client_turn_cannot_confirm_even_where_the_confirm_tool_is_listed(monkeypatch):
    async def check(pool):
        monkeypatch.setattr(connection, "_pool", pool)
        await seed_own_task(pool)
        ran: list = []
        # Main's path (no session allowlist): only the turn's principal stands between the client and the confirm.
        ops = _ops((cancel_tool(ran),))
        asking = _client_turn("m1")
        ops.begin_turn(asking)
        asked = await ops.call("looper_task_control", CANCEL)
        ops.end_turn(asking)
        confirming = _client_turn("m2")
        ops.begin_turn(confirming)
        answer = await ops.call("looper_confirm", {"confirmation_id": asked.get("confirmation_id")})
        ops.end_turn(confirming)
        assert asked["status"] == "needs_confirmation", asked
        assert answer["status"] == "error" and answer["error"]["code"] == "forbidden", answer
        assert ran == []

    run_db(check, monkeypatch)


def test_the_default_managers_client_session_waits_for_confirmation_before_a_write_the_policy_allows(monkeypatch):
    async def check(pool):
        monkeypatch.setattr(connection, "_pool", pool)
        await seed_own_task(pool)
        ran: list = []
        ops = _ops((cancel_tool(ran),))
        turn = _client_turn("m1")
        ops.begin_turn(turn)
        asked = await ops.call("looper_task_control", CANCEL)
        assert asked["status"] == "needs_confirmation" and asked["confirmation_id"], asked
        assert ran == []  # not executed before the confirmation
        assert (await ops.call("looper_task_control", {**CANCEL, "action": "stop"}))["status"] == "ok"
        assert ran == [("m1", "stop", OWN_TASK)]  # a write that needs no confirmation runs at once
        ops.end_turn(turn)

    run_db(check, monkeypatch)


def test_a_write_the_policy_never_allows_is_refused_before_any_confirmation(monkeypatch):
    async def check(pool):
        monkeypatch.setattr(connection, "_pool", pool)
        await seed_own_task(pool)
        await seed_own_task(pool, client_id="client-other", task_id="task-foreign-synthetic")
        ran: list = []
        asked_about: list = []

        async def run(call):
            ran.append(call.arguments)
            return {"done": True}

        async def escalate(call):
            asked_about.append(call.arguments)
            return "Change the synthetic setting?"

        settings = Tool("looper_settings", "settings",
                        {"type": "object", "required": ["action"],
                         "properties": {"action": {"type": "string"}, "values": {"type": "object"}}},
                        Risk.WRITE, run, escalate=escalate)
        ops = _ops((cancel_tool(ran), settings))
        turn = _client_turn("m1")
        ops.begin_turn(turn)
        never = await ops.call("looper_settings", {"action": "set", "values": {"env": {"A": "b"}}})
        foreign = await ops.call("looper_task_control", {"task_id": "task-foreign-synthetic", "action": "cancel"})
        later = await ops.call("looper_settings", {"action": "set", "values": {"max_wait": 3}})
        ops.end_turn(turn)
        assert never["status"] == "error" and never["error"]["code"] == "forbidden", never
        assert never["error"]["message"] == never_message(Never.ENVIRONMENT)
        assert foreign["status"] == "error" and foreign["error"]["code"] == "forbidden", foreign
        assert foreign["error"]["message"] == MESSAGE
        assert later["status"] == "error" and later["error"]["message"] == MESSAGE, later
        assert ran == [] and asked_about == [] and not ops._pending

    run_db(check, monkeypatch)


def test_a_scenario_managers_client_turn_is_refused_plainly_while_the_default_managers_waits(monkeypatch):
    async def check(pool):
        monkeypatch.setattr(connection, "_pool", pool)
        await seed_own_task(pool)
        ran: list = []
        tool = cancel_tool(ran)
        default = _ops((tool,))
        scenario = _ops((tool,), manager_id="manager-scenario")
        answers = {}
        for name, ops in (("default", default), ("scenario", scenario)):
            turn = _client_turn(f"m-{name}")
            ops.begin_turn(turn)
            answers[name] = await ops.call("looper_task_control", CANCEL)
            ops.end_turn(turn)
        # The default Manager's client session keeps waiting for the user's confirmation; a scenario Manager's
        # refuses outright, and nothing runs in either.
        assert answers["default"]["status"] == "needs_confirmation", answers["default"]
        assert answers["scenario"]["status"] == "error" and answers["scenario"]["error"]["code"] == "forbidden"
        assert "only the operator can authorize this" in answers["scenario"]["error"]["message"]
        assert ran == []

    run_db(check, monkeypatch)
