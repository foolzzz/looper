"""Requests an API client makes that only the operator confirms, on a real PostgreSQL: a marked call is stored and never
runs, only the operator lists, confirms and declines, a confirmation applies exactly once and as the client, and the
database itself refuses a client as the decider. Only a test-only operation is marked; no real operation is. Runs only
when LOOPER_TEST_DATABASE_URL points at a disposable database."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import asyncpg
import pytest

from looper.agents import api_v1
from looper.agents.bus import MessageBus
from looper.agents.ops import OPERATOR, TOOL_CLIENT_CONFIRM, ErrorCode, OpError, Risk, Tool
from looper.agents.ops.clients import Admission, ClientOps
from looper.agents.ops.service import Platform
from looper.db import api_clients, client_requests as db_requests
from tests.db_support import DSN, run_db
from tests.test_api_v1_auth import _bearer, _send, _serving
from tests.test_operator_auth import TOKEN

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

NAME = "probe_op"
ARGUMENTS = {"target": "alpha", "note": "first line\nsecond line"}


class Probe:
    """A test-only operation: it records what ran, as whom, and with which snapshot."""

    def __init__(self) -> None:
        self.ran: list[dict[str, Any]] = []
        self.escalated = 0
        self.state = 1  # what the operation acts on; ``escalate`` snapshots it

    async def _escalate(self, call) -> str:
        self.escalated += 1
        call.confirmation["version"] = self.state
        return f"Change {call.arguments['target']} (version {self.state})"

    async def _run(self, call) -> dict[str, Any]:
        if call.confirmation and call.confirmation.get("version") != self.state:
            raise OpError(ErrorCode.CONFLICT, "the target changed after the request was made")
        self.ran.append({"arguments": dict(call.arguments), "client_id": call.turn.client_id,
                         "client_name": call.turn.client_name, "kind": call.turn.recorded_kind,
                         "confirmation": dict(call.confirmation)})
        return {"changed": call.arguments["target"]}

    @property
    def tool(self) -> Tool:
        return Tool(name=NAME, description="Change a probe target. A test-only operation.",
                    schema={"type": "object", "required": ["target"], "properties": {
                        "target": {"type": "string"}, "note": {"type": "string"}}},
                    risk=Risk.WRITE, run=self._run, escalate=self._escalate)


@pytest.fixture(autouse=True)
def marked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(TOOL_CLIENT_CONFIRM, NAME, OPERATOR())


def _ops(tmp: Path, probe: Probe) -> ClientOps:
    return ClientOps(Platform(bus=MessageBus(runtime_root=tmp), task_router=SimpleNamespace(has_planner=lambda _: False)),
                     tools=[probe.tool])


async def _client(pool: Any, name: str = "agent") -> api_v1.Principal:
    view, token = await api_clients.create(name, pool=pool)
    principal = api_v1.Principal("client", view["id"], view["name"])
    object.__setattr__(principal, "_token", token)  # the tests that go over HTTP read it
    return principal


async def _request(ops: ClientOps, client: api_v1.Principal, **arguments: Any) -> dict[str, Any]:
    answer = await ops.call(client, "s1", NAME, {**ARGUMENTS, **arguments})
    assert answer["status"] == "pending_operator", answer
    return answer


async def _resolve(ops: ClientOps):
    async def resolve(operation_id: str, principal: api_v1.Principal) -> Admission | None:
        tool = ops.tools.get(operation_id)
        return None if tool is None else Admission(tool)
    return resolve


def _states(pool: Any) -> Any:
    return pool.fetch("SELECT id, state, reason, decided_by FROM client_confirm_requests ORDER BY created_at")


@asynccontextmanager
async def _api(tmp_path: Path, probe: Probe):
    async with _serving(tmp_path, listen=True) as server:
        server._client_ops = _ops(tmp_path, probe)

        async def call(token: str, operation: str, body: dict[str, Any] | None = None, *, session: str = "s1"):
            path = f"/api/v1/{operation.replace('.', '/')}"
            headers = {**_bearer(token), "X-Looper-Session": session}
            return await _send(server, f"POST {path}", headers, json.dumps(body or {}))

        yield server, call


def test_marked_call_stores_nothing_runs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        probe = Probe()
        ops = _ops(tmp_path, probe)
        client = await _client(pool)
        answer = await _request(ops, client)
        assert answer["request_id"].startswith("cr-") and answer["expires_at"]
        assert answer["shown"][0] == "API client「agent」请求：Change a probe target"
        assert probe.ran == [] and not ops._pending  # nothing applied, nothing the client could confirm itself
        row = await db_requests.get(answer["request_id"], pool=pool)
        assert (row["state"], row["decided_at"], row["decided_by"]) == ("pending", None, None)
        assert row["arguments"] == ARGUMENTS and row["confirmation"] == {"version": 1}
        actions = await pool.fetch("SELECT status, confirmation_id, client_id FROM manager_actions")
        assert [(a["status"], a["confirmation_id"], a["client_id"]) for a in actions] == [
            ("needs_confirmation", answer["request_id"], client.client_id)]
        # The operator's own call of the same operation is not affected.
        done = await ops.call(api_v1.OPERATOR, "s1", NAME, ARGUMENTS, require_confirmation=False)
        assert done["status"] == "ok" and len(probe.ran) == 1 and probe.ran[0]["client_id"] is None
        # A call that does not match the rule's fields runs as before.
        TOOL_CLIENT_CONFIRM[NAME] = OPERATOR("note")
        # (it still asks its own confirmation, as any client's write that escalates did before)
        assert (await ops.call(client, "s1", NAME, {"target": "beta"}))["status"] == "needs_confirmation"
        assert (await ops.call(client, "s1", NAME, {"target": "beta", "note": ""}))["status"] == "pending_operator"

    run_db(test, monkeypatch)


def test_client_cannot_list_confirm_decline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        probe = Probe()
        client = await _client(pool)
        async with _api(tmp_path, probe) as (server, call):
            request_id = (await _request(server._client_ops, client))["request_id"]
            token = client._token
            for operation in ("client_requests.list", "client_requests.confirm", "client_requests.decline"):
                status, _, body = await call(token, operation, {} if operation.endswith("list")
                                             else {"request_id": request_id})
                assert (status, body["error"]["code"]) == (403, "forbidden"), operation
            assert probe.ran == []
            assert [r["state"] for r in await _states(pool)] == ["pending"]

    run_db(test, monkeypatch, timeout=30)


def test_self_confirm_endpoint_refuses_cr_id(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        probe = Probe()
        client = await _client(pool)
        async with _api(tmp_path, probe) as (server, call):
            request_id = (await _request(server._client_ops, client))["request_id"]
            status, _, body = await call(client._token, "confirm", {"confirmation_id": request_id})
            assert (status, body["error"]["code"]) == (404, "not_found")
            # not even the operator's token applies a request through the self-confirm endpoint
            status, _, body = await call(TOKEN, "confirm", {"confirmation_id": request_id})
            assert (status, body["error"]["code"]) == (404, "not_found")
            assert probe.ran == [] and [r["state"] for r in await _states(pool)] == ["pending"]

    run_db(test, monkeypatch, timeout=30)


def test_operator_confirms_over_http_in_two_steps_and_the_client_reads_the_outcome(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        probe = Probe()
        client = await _client(pool)
        async with _api(tmp_path, probe) as (server, call):
            request_id = (await _request(server._client_ops, client))["request_id"]
            status, _, listed = await call(TOKEN, "client_requests.list", {"state": "pending"})
            assert status == 200 and [r["request_id"] for r in listed["result"]["requests"]] == [request_id]
            assert listed["result"]["requests"][0]["arguments"] == ARGUMENTS
            status, _, asked = await call(TOKEN, "client_requests.confirm", {"request_id": request_id})
            assert (status, asked["status"]) == (202, "needs_confirmation") and probe.ran == []
            assert "没有核实" in asked["impact"] and "> second line" in asked["impact"]
            status, _, done = await call(TOKEN, "confirm", {"confirmation_id": asked["confirmation_id"]})
            assert status == 200 and done["result"]["state"] == "applied", done
            assert [r["client_id"] for r in probe.ran] == [client.client_id]
            status, _, outcome = await call(client._token, "client_requests.status", {"request_id": request_id})
            assert status == 200 and outcome["result"]["state"] == "applied"
            assert outcome["result"]["result"] == {"changed": "alpha"}

    run_db(test, monkeypatch, timeout=30)


def test_confirm_applies_exactly_once(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        probe = Probe()
        ops = _ops(tmp_path, probe)
        request_id = (await _request(ops, await _client(pool)))["request_id"]
        resolve = await _resolve(ops)
        results = await asyncio.gather(*(ops.apply_request(request_id, resolve) for _ in range(4)),
                                       return_exceptions=True)
        assert len(probe.ran) == 1
        assert sum(isinstance(r, dict) for r in results) == 1
        assert all(isinstance(r, OpError) and r.code is ErrorCode.CONFLICT for r in results if not isinstance(r, dict))
        with pytest.raises(OpError) as again:  # and never later
            await ops.apply_request(request_id, resolve)
        assert again.value.code is ErrorCode.CONFLICT and len(probe.ran) == 1
        assert [(r["state"], r["decided_by"]) for r in await _states(pool)] == [("applied", "operator")]

    run_db(test, monkeypatch)


def test_expired_never_applies(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        probe = Probe()
        ops = _ops(tmp_path, probe)
        request_id = (await _request(ops, await _client(pool)))["request_id"]
        await pool.execute("UPDATE client_confirm_requests SET expires_at = now() - interval '1 second'")
        with pytest.raises(OpError) as refused:
            await ops.apply_request(request_id, await _resolve(ops))
        assert refused.value.code is ErrorCode.EXPIRED and probe.ran == []
        assert [(r["state"], r["decided_by"], r["reason"]) for r in await _states(pool)] == [
            ("expired", "system", "expired")]

    run_db(test, monkeypatch)


def test_decline_then_confirm_refused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        probe = Probe()
        ops = _ops(tmp_path, probe)
        request_id = (await _request(ops, await _client(pool)))["request_id"]
        assert await db_requests.decline(request_id, "no thanks", pool=pool)
        with pytest.raises(OpError) as refused:
            await ops.apply_request(request_id, await _resolve(ops))
        assert refused.value.code is ErrorCode.CONFLICT and probe.ran == []
        assert not await db_requests.decline(request_id, None, pool=pool)  # a decided request cannot be declined
        assert [(r["state"], r["decided_by"], r["reason"]) for r in await _states(pool)] == [
            ("declined", "operator", "no thanks")]

    run_db(test, monkeypatch)


def test_restart_marks_interrupted_not_rerun(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        probe = Probe()
        first = _ops(tmp_path, probe)
        client = await _client(pool)
        request_id = (await _request(first, client))["request_id"]
        claimed = await db_requests.claim(request_id, pool=pool)  # the process stops after the claim, before the result
        assert claimed["state"] == "applying"
        second = _ops(tmp_path, probe)  # a new process: its first use settles what the old one left
        await _request(second, client, target="beta")
        states = {r["id"]: r["state"] for r in await _states(pool)}
        assert states[request_id] == "interrupted" and probe.ran == []
        with pytest.raises(OpError) as refused:
            await second.apply_request(request_id, await _resolve(second))
        assert refused.value.code is ErrorCode.CONFLICT and probe.ran == []

    run_db(test, monkeypatch)


def test_revoked_client_never_applies(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        probe = Probe()
        ops = _ops(tmp_path, probe)
        client = await _client(pool)
        request_id = (await _request(ops, client))["request_id"]
        assert await api_clients.revoke(client.client_id, pool=pool)
        with pytest.raises(OpError) as refused:
            await ops.apply_request(request_id, await _resolve(ops))
        assert refused.value.code is ErrorCode.FORBIDDEN and probe.ran == []
        assert [(r["state"], r["decided_by"], r["reason"]) for r in await _states(pool)] == [
            ("declined", "system", "client_revoked")]

    run_db(test, monkeypatch)


def test_apply_runs_as_client_principal(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        probe = Probe()
        ops = _ops(tmp_path, probe)
        client = await _client(pool)
        request_id = (await _request(ops, client))["request_id"]
        assert probe.escalated == 1
        await ops.apply_request(request_id, await _resolve(ops))
        (ran,) = probe.ran
        assert (ran["client_id"], ran["client_name"]) == (client.client_id, "agent")  # the client's identity
        assert ran["confirmation"] == {"version": 1} and ran["arguments"] == ARGUMENTS  # the stored snapshot
        assert probe.escalated == 1  # the operator's confirmation is the confirmation: no second escalate
        rows = await pool.fetch("SELECT status, confirmation_id, client_id, sender_kind, initiator_kind "
                                "FROM manager_actions ORDER BY id")
        assert [(r["status"], r["confirmation_id"], r["client_id"]) for r in rows] == [
            ("needs_confirmation", request_id, client.client_id), ("ok", request_id, client.client_id)]
        assert (rows[1]["sender_kind"], rows[1]["initiator_kind"]) == ("operator", "client")
        row = await db_requests.get(request_id, pool=pool)
        assert row["state"] == "applied" and row["action_id"] is not None

    run_db(test, monkeypatch)


def test_bound_snapshot_conflict_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        probe = Probe()
        ops = _ops(tmp_path, probe)
        request_id = (await _request(ops, await _client(pool)))["request_id"]
        probe.state = 2  # the target changed after the client asked
        with pytest.raises(OpError) as refused:
            await ops.apply_request(request_id, await _resolve(ops))
        assert refused.value.code is ErrorCode.CONFLICT and probe.ran == []
        assert [(r["state"], r["reason"]) for r in await _states(pool)] == [("failed", "conflict")]

    run_db(test, monkeypatch)


def test_operation_gone_fails_as_stale(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        probe = Probe()
        ops = _ops(tmp_path, probe)
        request_id = (await _request(ops, await _client(pool)))["request_id"]

        async def gone(operation_id: str, principal: api_v1.Principal) -> None:
            return None

        with pytest.raises(OpError) as refused:
            await ops.apply_request(request_id, gone)
        assert refused.value.code is ErrorCode.NOT_FOUND and probe.ran == []
        assert [(r["state"], r["reason"]) for r in await _states(pool)] == [("failed", "stale")]

    run_db(test, monkeypatch)


def _stale_request(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, change: Any, reason: str,
                   code: ErrorCode) -> None:
    """Store a request, change the rules, confirm: it ends failed with ``reason`` and nothing ran."""
    async def test(pool: Any) -> None:
        probe = Probe()
        ops = _ops(tmp_path, probe)
        request_id = (await _request(ops, await _client(pool)))["request_id"]
        admission = change(Admission(ops.tools[NAME]))

        async def resolve(operation_id: str, principal: api_v1.Principal) -> Admission:
            return admission

        with pytest.raises(OpError) as refused:
            await ops.apply_request(request_id, resolve)
        assert refused.value.code is code and probe.ran == []
        assert [(r["state"], r["reason"]) for r in await _states(pool)] == [("failed", reason)]
        with pytest.raises(OpError):  # and it stays settled
            await ops.apply_request(request_id, await _resolve(ops))
        assert probe.ran == []

    run_db(test, monkeypatch)


def test_confirm_revalidates_with_current_validator(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def stricter(schema: Any, arguments: Any) -> dict[str, Any]:
        raise OpError(ErrorCode.INVALID, "target must now be one of a closed set")

    _stale_request(monkeypatch, tmp_path, lambda a: replace(a, validator=stricter), "invalid", ErrorCode.INVALID)


def test_confirm_revalidates_with_current_schema(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The stored arguments met the schema when stored; the confirmation checks them against the schema it has now."""
    def tighter(admission: Admission) -> Admission:
        schema = {**admission.tool.schema, "properties": {"target": {"type": "string", "maxLength": 3}},
                  "additionalProperties": False}
        return replace(admission, tool=replace(admission.tool, schema=schema))

    _stale_request(monkeypatch, tmp_path, tighter, "invalid", ErrorCode.INVALID)


def test_confirm_refuses_operation_now_operator_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _stale_request(monkeypatch, tmp_path, lambda a: replace(a, operator_only=True), "stale", ErrorCode.FORBIDDEN)


def test_confirm_refuses_operation_no_longer_client_confirmable(monkeypatch: pytest.MonkeyPatch,
                                                                tmp_path: Path) -> None:
    from looper.agents.ops import SELF

    _stale_request(monkeypatch, tmp_path, lambda a: replace(a, client_confirm=SELF), "stale", ErrorCode.CONFLICT)


def test_confirm_runs_with_the_validated_arguments(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        probe = Probe()
        ops = _ops(tmp_path, probe)
        request_id = (await _request(ops, await _client(pool)))["request_id"]
        await ops.apply_request(request_id, await _resolve(ops))
        assert probe.ran[0]["arguments"] == ARGUMENTS

    run_db(test, monkeypatch)


def test_request_with_invisible_characters_is_refused_at_storage(monkeypatch: pytest.MonkeyPatch,
                                                                 tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        probe = Probe()
        ops = _ops(tmp_path, probe)
        client = await _client(pool)
        for arguments in ({"target": "al​pha"}, {"target": "a", "note": "x‮y"}):
            answer = await ops.call(client, "s1", NAME, arguments)
            assert (answer["status"], answer["error"]["code"]) == ("error", "invalid")
        assert await _states(pool) == [] and probe.ran == []

    run_db(test, monkeypatch)


def test_row_swept_while_running_is_not_reported_applied(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        probe = Probe()
        ops = _ops(tmp_path, probe)
        request_id = (await _request(ops, await _client(pool)))["request_id"]
        original = probe._run

        async def run_then_swept(call):
            result = await original(call)
            await db_requests.interrupt_applying()  # another process starts and sweeps the row meanwhile
            return result

        ops.tools = {NAME: replace(probe.tool, run=run_then_swept)}
        with pytest.raises(OpError) as refused:
            await ops.apply_request(request_id, await _resolve(ops))
        assert refused.value.code is ErrorCode.CONFLICT
        assert [(r["state"], r["reason"]) for r in await _states(pool)] == [("interrupted", "restarted")]

    run_db(test, monkeypatch)


def test_concurrent_first_uses_wait_for_the_sweep(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        probe = Probe()
        first = _ops(tmp_path, probe)
        request_id = (await _request(first, await _client(pool)))["request_id"]
        assert (await db_requests.claim(request_id)) is not None  # an earlier process claimed it and died
        ops = _ops(tmp_path, probe)  # a new process: its first two uses arrive together
        await asyncio.gather(ops.started(), ops.started())
        assert [(r["state"], r["reason"]) for r in await _states(pool)] == [("interrupted", "restarted")]
        # a later request is not swept by a late sweep: the sweep ran once
        second = (await _request(ops, await _client(pool, "other")))["request_id"]
        await ops.started()
        assert (await db_requests.claim(second)) is not None

    run_db(test, monkeypatch)


def test_confirm_runs_as_the_clients_current_name(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        probe = Probe()
        ops = _ops(tmp_path, probe)
        client = await _client(pool, "old-name")
        request_id = (await _request(ops, client))["request_id"]
        await pool.execute("UPDATE api_clients SET name = 'new-name' WHERE id = $1", client.client_id)
        await ops.apply_request(request_id, await _resolve(ops))
        assert probe.ran[0]["client_name"] == "new-name" and probe.ran[0]["client_id"] == client.client_id

    run_db(test, monkeypatch)


def test_caps_rate_limited(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        probe = Probe()
        ops = _ops(tmp_path, probe)
        one, two = await _client(pool, "one"), await _client(pool, "two")
        for index in range(db_requests.PER_CLIENT_PENDING):
            await _request(ops, one, target=f"t{index}")
        over = await ops.call(one, "s1", NAME, {"target": "extra"})
        assert (over["status"], over["error"]["code"]) == ("error", "rate_limited")
        await _request(ops, two)  # another client still has its own room
        monkeypatch.setattr(db_requests, "GLOBAL_PENDING", db_requests.PER_CLIENT_PENDING + 1)
        full = await ops.call(two, "s1", NAME, {"target": "extra"})
        assert (full["status"], full["error"]["code"]) == ("error", "rate_limited")
        assert len(await _states(pool)) == db_requests.PER_CLIENT_PENDING + 1 and probe.ran == []

    run_db(test, monkeypatch)


def test_status_only_own_client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        probe = Probe()
        mine, other = await _client(pool, "mine"), await _client(pool, "other")
        async with _api(tmp_path, probe) as (server, call):
            request_id = (await _request(server._client_ops, mine))["request_id"]
            status, _, body = await call(mine._token, "client_requests.status", {"request_id": request_id})
            assert (status, body["result"]["state"]) == (200, "pending")
            status, _, body = await call(other._token, "client_requests.status", {"request_id": request_id})
            assert (status, body["error"]["code"]) == (404, "not_found")
            missing = "cr-" + "0" * 24
            status, _, none = await call(other._token, "client_requests.status", {"request_id": missing})
            assert (status, none["error"]["code"]) == (404, "not_found")  # indistinguishable from another's

    run_db(test, monkeypatch, timeout=30)


def test_db_rejects_client_decider(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        ops = _ops(tmp_path, Probe())
        request_id = (await _request(ops, await _client(pool)))["request_id"]
        for decider in ("client", "agent", ""):
            with pytest.raises(asyncpg.CheckViolationError):
                await pool.execute("UPDATE client_confirm_requests SET state = 'applying', decided_at = now(), "
                                   "decided_by = $2 WHERE id = $1", request_id, decider)
        with pytest.raises(asyncpg.CheckViolationError):  # nor a decision without a decider
            await pool.execute("UPDATE client_confirm_requests SET state = 'declined', decided_at = now() "
                               "WHERE id = $1", request_id)
        assert [r["state"] for r in await _states(pool)] == ["pending"]

    run_db(test, monkeypatch)
