"""Every model use can be set and read back, or refuses with a typed reason.

The expectation table is the ratchet: a use added to ``model_uses.REGISTRY`` without a row
fails and names this module. Rows describe current behaviour. A use that cannot be set or
read back stays as ``known_gap`` with the reason, and the test still shows that failure.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

import pytest

from looper.agents import api_v1
from looper.agents.model_uses import REGISTRY, Incompatibility, SideEffect
from looper.agents.ops import ErrorCode, OpError
from looper.agents.v1_domains import model_uses as api
from tests.db_support import run_db

_COMPATIBLE = "agent-claude-code-sonnet-5-5"
_INCOMPATIBLE = "profile-synthetic-bare"
_CLIENT = api_v1.Principal("client", "client-1", "synthetic client")
_OP = {op.operation_id: op for op in api.OPERATIONS}

# Every ``details.reason`` that ``model_uses.set`` and ``model_uses.clear`` return.
# A refusal with only a message and no one of these codes fails the tests below.


class SetRefusal(str, Enum):
    UNKNOWN_USE = "unknown_use"
    FOLLOWS_OTHER_USE = "follows_other_use"
    UNKNOWN_PROFILE = "unknown_profile"
    INCOMPATIBLE_PROFILE = "incompatible_profile"
    OPERATOR_ONLY = "operator_only"


# Every ``Incompatibility`` code a profile refusal may put in ``details.reasons``.
# ``restricted_sessions_unsupported`` is a save-time warning on the Manager entry rather than a
# ``model_uses.set`` refusal, so no expectation row lists it; it still belongs to the source enum.
INCOMPATIBILITY_REASONS = (
    "runtime_lacks_no_tools",
    "runtime_lacks_resident_session",
    "read_only_not_enforced",
    "not_claude_code",
    "gateway_translated",
    "runtime_lacks_role_capabilities",
    "runtime_excludes_role",
    "runtime_unknown",
    "binding_invalid",
    "provider_disabled",
    "api_key_missing",
    "price_blocks_cap",
    "restricted_sessions_unsupported",
    "sandbox_required_runtime_unsupported",
)

_NO_TOOLS = (
    Incompatibility.RUNTIME_LACKS_NO_TOOLS.value,
    Incompatibility.RUNTIME_LACKS_ROLE_CAPABILITIES.value,
)
_RESIDENT = (
    Incompatibility.RUNTIME_LACKS_RESIDENT_SESSION.value,
    Incompatibility.RUNTIME_LACKS_ROLE_CAPABILITIES.value,
)
_RUN = (Incompatibility.RUNTIME_LACKS_ROLE_CAPABILITIES.value,)


@dataclass(frozen=True)
class Expectation:
    """How one registry use behaves on current main.

    ``follows``: the use has no setting of its own. ``operator_only``: a non-operator
    principal is refused. ``incompatible_reasons``: the typed codes a bare runtime
    (Claude Code type, no capabilities) gets for a settable use, in refusal order.
    ``known_gap``: the use cannot be set or read back; the text says why.
    """

    follows: bool = False
    operator_only: bool = False
    incompatible_reasons: tuple[str, ...] = ()
    known_gap: str | None = None


# One row per ``REGISTRY`` id. Add a row here when a use is registered.
EXPECTATIONS: dict[str, Expectation] = {
    "manager": Expectation(incompatible_reasons=_RESIDENT),
    "manager.background": Expectation(follows=True),
    "manager.handoff": Expectation(follows=True),
    "planner": Expectation(incompatible_reasons=_RESIDENT),
    "worker": Expectation(incompatible_reasons=_RUN),
    "reviewer": Expectation(incompatible_reasons=_RUN),
    "consult": Expectation(follows=True),
    "explorer": Expectation(incompatible_reasons=_RUN),
    "task_manager": Expectation(incompatible_reasons=_RESIDENT),
    "processor.subscription": Expectation(incompatible_reasons=_NO_TOOLS),
    "processor.extraction": Expectation(incompatible_reasons=_NO_TOOLS),
    "processor.intent_recognition": Expectation(incompatible_reasons=_NO_TOOLS),
    "processor.leads_backfill": Expectation(incompatible_reasons=_NO_TOOLS),
    "leads_check": Expectation(incompatible_reasons=_NO_TOOLS),
    "advisor": Expectation(incompatible_reasons=_NO_TOOLS),
    "advice_check": Expectation(incompatible_reasons=_NO_TOOLS),
    "outbound_check": Expectation(operator_only=True, incompatible_reasons=_NO_TOOLS),
    "memory_draft": Expectation(incompatible_reasons=_NO_TOOLS),
    "memory_retro": Expectation(incompatible_reasons=_NO_TOOLS),
    "gate": Expectation(follows=True),
}


def _where(use_ids: list[str]) -> str:
    return (
        "add or update the row in EXPECTATIONS in tests/test_model_uses_settable.py: "
        + ", ".join(use_ids)
    )


def test_a_registry_use_without_an_expectation_row_names_this_table() -> None:
    registered = [use.id for use in REGISTRY]
    missing = [use_id for use_id in registered if use_id not in EXPECTATIONS]
    assert not missing, "REGISTRY has a use with no expectation row; " + _where(missing)
    extra = [use_id for use_id in EXPECTATIONS if use_id not in set(registered)]
    assert not extra, (
        "EXPECTATIONS names a use that is not in model_uses.REGISTRY; remove the row from "
        "tests/test_model_uses_settable.py: " + ", ".join(extra)
    )


def test_expectation_rows_match_registry_flags() -> None:
    for use in REGISTRY:
        row = EXPECTATIONS.get(use.id)
        assert row is not None, "REGISTRY has a use with no expectation row; " + _where(
            [use.id]
        )
        assert row.follows is (use.follows is not None), use.id
        assert row.operator_only is (SideEffect.OPERATOR_ONLY in use.side_effects), (
            use.id
        )
        if row.known_gap:
            assert row.known_gap.strip(), use.id
            continue
        if row.follows:
            assert row.incompatible_reasons == (), use.id
        else:
            assert row.incompatible_reasons, use.id
            assert set(row.incompatible_reasons) <= set(INCOMPATIBILITY_REASONS), use.id


def test_incompatibility_codes_are_listed_next_to_the_table() -> None:
    assert set(INCOMPATIBILITY_REASONS) == {item.value for item in Incompatibility}
    assert len(INCOMPATIBILITY_REASONS) == len(set(INCOMPATIBILITY_REASONS))
    assert {item.value for item in SetRefusal} == {
        "unknown_use",
        "follows_other_use",
        "unknown_profile",
        "incompatible_profile",
        "operator_only",
    }


def _assert_reason(
    refused: OpError,
    reason: SetRefusal,
    code: ErrorCode,
    *,
    incompat: tuple[str, ...] = (),
) -> None:
    """The refusal carries a listed ``details.reason``, never only a message."""
    assert refused.code is code
    assert isinstance(refused.details, dict), refused
    if reason is SetRefusal.INCOMPATIBLE_PROFILE:
        assert refused.details == {"reason": reason.value, "reasons": list(incompat)}
        assert set(incompat) <= {item.value for item in Incompatibility}
    else:
        assert refused.details == {"reason": reason.value}
    assert refused.details["reason"] in {item.value for item in SetRefusal}


async def _uses() -> dict[str, dict]:
    body = await api.run(None, _OP["model_uses.list"], {}, api_v1.OPERATOR, {})
    return {row["id"]: row for row in body["uses"]}


async def _call(name: str, arguments: dict, principal=api_v1.OPERATOR):
    await api.impact(None, _OP[name], arguments, principal, {})
    return await api.run(None, _OP[name], arguments, principal, {})


async def _refused(name: str, arguments: dict, principal=api_v1.OPERATOR) -> OpError:
    with pytest.raises(OpError) as caught:
        await _call(name, arguments, principal)
    return caught.value


async def _bare_profile(pool) -> None:
    """A Claude Code runtime with no capabilities: incompatible with every settable use."""
    await pool.execute(
        "INSERT INTO agent_runtimes (id, name, type, launcher, capabilities) VALUES "
        "('rt-synthetic-bare', 'synthetic bare', 'claude-code', 'native', $1::text[])",
        [],
    )
    await pool.execute(
        "INSERT INTO agent_profiles (id, name, runtime_id, model_id) "
        "SELECT $1, 'synthetic bare profile', 'rt-synthetic-bare', model_id "
        "FROM agent_profiles WHERE id = $2",
        _INCOMPATIBLE,
        _COMPATIBLE,
    )


async def _role_profile(pool, role: str) -> str | None:
    return await pool.fetchval(
        "SELECT profile_id FROM agent_setting_layers WHERE scope = 'role' AND role = $1",
        role,
    )


async def _known_gap(use_id: str, row: Expectation) -> None:
    before = await _uses()
    try:
        await _call("model_uses.set", {"use_id": use_id, "profile_id": _COMPATIBLE})
    except OpError as exc:
        _assert_reason_listed(exc)
        assert await _uses() == before, use_id
        return
    after = await _uses()
    stuck = (
        after[use_id]["layer"] == "role"
        and (after[use_id]["profile"] or {}).get("profile_id") == _COMPATIBLE
    )
    if stuck:
        await _call(
            "model_uses.clear", {"use_id": use_id, "acknowledge_invalidation": True}
        )
    assert not stuck, (
        f"{use_id} is a known gap ({row.known_gap}) but set now reads back; "
        + _where([use_id])
    )


def _assert_reason_listed(refused: OpError) -> None:
    assert isinstance(refused.details, dict) and refused.details.get("reason") in {
        item.value for item in SetRefusal
    }


async def _exercise(pool, use_id: str) -> None:
    row = EXPECTATIONS[use_id]
    role = next(use.role.value for use in REGISTRY if use.id == use_id)
    if row.known_gap:
        await _known_gap(use_id, row)
        return
    before = await _uses()
    assert await _role_profile(pool, role) is None
    if row.follows:
        for name, arguments in (
            ("model_uses.set", {"use_id": use_id, "profile_id": _COMPATIBLE}),
            ("model_uses.clear", {"use_id": use_id}),
        ):
            refused = await _refused(name, arguments)
            _assert_reason(refused, SetRefusal.FOLLOWS_OTHER_USE, ErrorCode.INVALID)
        assert await _uses() == before
        assert await _role_profile(pool, role) is None
        return
    refused = await _refused(
        "model_uses.set", {"use_id": use_id, "profile_id": _INCOMPATIBLE}
    )
    _assert_reason(
        refused,
        SetRefusal.INCOMPATIBLE_PROFILE,
        ErrorCode.INVALID,
        incompat=row.incompatible_reasons,
    )
    assert await _uses() == before and await _role_profile(pool, role) is None
    if row.operator_only:
        for name, arguments in (
            ("model_uses.set", {"use_id": use_id, "profile_id": _COMPATIBLE}),
            ("model_uses.clear", {"use_id": use_id}),
        ):
            refused = await _refused(name, arguments, _CLIENT)
            _assert_reason(refused, SetRefusal.OPERATOR_ONLY, ErrorCode.FORBIDDEN)
        assert await _uses() == before
    else:
        await api.impact(
            None,
            _OP["model_uses.set"],
            {"use_id": use_id, "profile_id": _COMPATIBLE},
            _CLIENT,
            {},
        )
    body = await _call("model_uses.set", {"use_id": use_id, "profile_id": _COMPATIBLE})
    assert body["status"] == "applied" and body["affected_subscriptions"] == 0
    assert (
        body["use"]["profile"]["profile_id"] == _COMPATIBLE
        and body["use"]["layer"] == "role"
    )
    listed = await _uses()
    assert listed[use_id]["profile"]["profile_id"] == _COMPATIBLE
    assert listed[use_id]["layer"] == "role"
    assert await _role_profile(pool, role) == _COMPATIBLE
    cleared = await _call("model_uses.clear", {"use_id": use_id})
    assert cleared["status"] == "applied" and cleared["affected_subscriptions"] == 0
    assert await _uses() == before
    assert await _role_profile(pool, role) is None


def test_each_use_sets_reads_back_and_clears_or_refuses(monkeypatch) -> None:
    missing = [use.id for use in REGISTRY if use.id not in EXPECTATIONS]
    assert not missing, "REGISTRY has a use with no expectation row; " + _where(missing)

    async def check(pool) -> None:
        await _bare_profile(pool)
        for use in REGISTRY:
            await _exercise(pool, use.id)

    run_db(check, monkeypatch)
