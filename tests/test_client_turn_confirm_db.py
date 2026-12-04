"""An API client's turn never confirms what waits for a confirmation, whichever Manager session it runs in: a
high-risk call it asked for waits for the operator. Runs only when LOOPER_TEST_DATABASE_URL points at a disposable
database."""

import pytest

from looper.agents.ops import Risk, Tool, Turn
from looper.agents.ops.service import ManagerOps, Platform
from looper.agents.turn_context import SpeakerKind
from looper.db import connection
from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")


def _client_turn(message_id: str) -> Turn:
    return Turn(channel="web", chat="cli-synthetic", message_id=message_id, client_id="client-1",
                client_name="agent", speaker=SpeakerKind.CLIENT)


def test_a_client_turn_cannot_confirm_even_where_the_confirm_tool_is_listed(monkeypatch):
    async def check(pool):
        monkeypatch.setattr(connection, "_pool", pool)
        ran: list[str | None] = []

        async def run(call):
            ran.append(call.turn.client_id)
            return {"done": True}

        async def escalate(call):
            return "Delete the synthetic item?"

        # Main's path (no session allowlist): only the turn's principal stands between the client and the confirm.
        ops = ManagerOps(Platform(bus=None, task_router=None), url="http://127.0.0.1:1", token="test-token", tools=(
            Tool("t_delete", "delete", {"type": "object", "properties": {}}, Risk.WRITE, run, escalate=escalate),))
        asking = _client_turn("m1")
        ops.begin_turn(asking)
        asked = await ops.call("t_delete", {})
        ops.end_turn(asking)
        confirming = _client_turn("m2")
        ops.begin_turn(confirming)
        answer = await ops.call("looper_confirm", {"confirmation_id": asked.get("confirmation_id")})
        ops.end_turn(confirming)
        assert asked["status"] == "needs_confirmation", asked
        assert answer["status"] == "error" and answer["error"]["code"] == "forbidden", answer
        assert ran == []

    run_db(check, monkeypatch)
