"""Every model use can be set and read back, or refuses with a typed reason.

The expectation table is the ratchet: a use added to ``model_uses.REGISTRY`` without a row
fails and names this module. Rows describe current behaviour. A use that cannot be set or
read back stays as ``known_gap`` with the reason, and the test still shows that failure.

Readback is not only the list payload. The advisor row is also launched to the model call
(``advisor._ask``), and ``CatalogModel.background_model`` is read at each launch site that
copies it into a runtime binding.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

import pytest

from looper.agents import api_v1
from looper.agents.model_uses import REGISTRY, EditReason, Incompatibility, SideEffect
from looper.agents.ops import ErrorCode, OpError
from looper.agents.v1_domains import model_uses as api
from tests.db_support import run_db

# A clone of the built-in sonnet profile. Its id is not any role's built-in default, so a
# readback of profile_id cannot pass by falling through to that default. The model name is
# still the catalog name of the cloned row.
_COMPATIBLE = "agent-claude-code-sonnet-5-5"
_DISTINCT = "profile-synthetic-distinct"
_INCOMPATIBLE = "profile-synthetic-bare"
_CLIENT = api_v1.Principal("client", "client-1", "synthetic client")
_OP = {op.operation_id: op for op in api.OPERATIONS}
_PROCESSOR = (
    "processor.subscription",
    "processor.extraction",
    "processor.intent_recognition",
    "processor.leads_backfill",
)

# Every ``details.reason`` that ``model_uses.set`` and ``model_uses.clear`` return.
# A refusal with only a message and no one of these codes fails the tests below.


class SetRefusal(str, Enum):
    UNKNOWN_USE = "unknown_use"
    FOLLOWS_OTHER_USE = "follows_other_use"
    REQUIRES_PREVIOUS_SESSION_AUTHOR = "requires_previous_session_author"
    UNKNOWN_PROFILE = "unknown_profile"
    INCOMPATIBLE_PROFILE = "incompatible_profile"
    OPERATOR_ONLY = "operator_only"


# Every ``Incompatibility`` code. The bare Claude Code profile below does not emit
# ``runtime_lacks_resume`` (agy only), ``runtime_lacks_cli_command`` (a runtime with no tool
# command), ``consult_fork_unsupported`` or ``side_run_unsupported``; they still belong to the
# source enum. ``restricted_sessions_unsupported`` is a save-time warning on the Manager entry,
# not a ``model_uses.set`` refusal.
INCOMPATIBILITY_REASONS = (
    "runtime_lacks_no_tools",
    "runtime_lacks_resident_session",
    "runtime_lacks_resume",
    "read_only_not_enforced",
    "runtime_lacks_cli_command",
    "not_claude_code",
    "sandbox_required_runtime_unsupported",
    "gateway_translated",
    "runtime_lacks_role_capabilities",
    "runtime_excludes_role",
    "runtime_unknown",
    "binding_invalid",
    "provider_disabled",
    "api_key_missing",
    "price_blocks_cap",
    "restricted_sessions_unsupported",
    "consult_fork_unsupported",
    "side_run_unsupported",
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

    ``follows``: the registry names a profile this use inherits when it has no pin.
    ``independent``: the selection is a per-use pin, not the shared role layer.
    ``operator_only``: a non-operator principal is refused. ``refusal``: set and clear
    are refused with this typed reason (the handoff has no setting of its own).
    ``incompatible_reasons``: the typed codes a bare runtime (Claude Code type, no
    capabilities) gets for a settable use, in refusal order. ``known_gap``: the use
    cannot be set or read back; the text says why.
    """

    follows: bool = False
    independent: bool = False
    operator_only: bool = False
    refusal: str | None = None
    incompatible_reasons: tuple[str, ...] = ()
    known_gap: str | None = None


# One row per ``REGISTRY`` id. Add a row here when a use is registered.
# ``manager.background``, ``consult`` and ``gate`` pin their own profile and, with no pin,
# read back the profile they follow. ``background`` is its own pin (the runtime side channel).
# ``manager.handoff`` cannot: it runs inside the outgoing session, so set and clear refuse
# with ``requires_previous_session_author``. Each processor purpose pins its own profile.
EXPECTATIONS: dict[str, Expectation] = {
    "manager": Expectation(incompatible_reasons=_RESIDENT),
    "manager.background": Expectation(
        follows=True, independent=True, operator_only=True, incompatible_reasons=_RESIDENT,
    ),
    "manager.handoff": Expectation(
        follows=True, refusal=SetRefusal.REQUIRES_PREVIOUS_SESSION_AUTHOR.value,
    ),
    "background": Expectation(
        independent=True, operator_only=True,
        incompatible_reasons=(
            Incompatibility.RUNTIME_LACKS_RESIDENT_SESSION.value,
            Incompatibility.RUNTIME_LACKS_ROLE_CAPABILITIES.value,
            Incompatibility.RUNTIME_LACKS_NO_TOOLS.value,
        ),
    ),
    "planner": Expectation(incompatible_reasons=_RESIDENT),
    "worker": Expectation(incompatible_reasons=_RUN),
    "reviewer": Expectation(incompatible_reasons=_RUN),
    "consult": Expectation(
        follows=True, independent=True, operator_only=True, incompatible_reasons=_RUN,
    ),
    "explorer": Expectation(incompatible_reasons=_RUN),
    "task_manager": Expectation(incompatible_reasons=_RESIDENT),
    "processor.subscription": Expectation(independent=True, incompatible_reasons=_NO_TOOLS),
    "processor.extraction": Expectation(independent=True, incompatible_reasons=_NO_TOOLS),
    "processor.intent_recognition": Expectation(independent=True, incompatible_reasons=_NO_TOOLS),
    "processor.leads_backfill": Expectation(independent=True, incompatible_reasons=_NO_TOOLS),
    "leads_check": Expectation(incompatible_reasons=_NO_TOOLS),
    "advisor": Expectation(incompatible_reasons=_NO_TOOLS),
    "advice_check": Expectation(incompatible_reasons=_NO_TOOLS),
    "outbound_check": Expectation(operator_only=True, incompatible_reasons=_NO_TOOLS),
    "memory_draft": Expectation(incompatible_reasons=_NO_TOOLS),
    "memory_retro": Expectation(incompatible_reasons=_NO_TOOLS),
    "gate": Expectation(
        follows=True, independent=True, operator_only=True, incompatible_reasons=_RESIDENT,
    ),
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
        assert row.independent is use.independent, use.id
        assert row.operator_only is (SideEffect.OPERATOR_ONLY in use.side_effects), (
            use.id
        )
        assert row.refusal == (None if use.edit_reason is None else use.edit_reason.value), (
            use.id
        )
        if row.known_gap:
            assert row.known_gap.strip(), use.id
            continue
        if row.refusal is not None:
            assert row.incompatible_reasons == (), use.id
        else:
            assert row.incompatible_reasons, use.id
            assert set(row.incompatible_reasons) <= set(INCOMPATIBILITY_REASONS), use.id


def test_incompatibility_codes_are_listed_next_to_the_table() -> None:
    assert set(INCOMPATIBILITY_REASONS) == {item.value for item in Incompatibility}
    assert len(INCOMPATIBILITY_REASONS) == len(set(INCOMPATIBILITY_REASONS))
    # ``EditReason`` is the source enum for the two follow refusals. The other codes are
    # string literals at the write path; ``test_unknown_use_and_unknown_profile_are_typed_refusals``
    # and the row exercise call each of them.
    assert {item.value for item in EditReason} <= {item.value for item in SetRefusal}
    assert {item.value for item in SetRefusal} == {
        "unknown_use",
        "follows_other_use",
        "requires_previous_session_author",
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


async def _distinct_profile(pool) -> None:
    """The same runtime and catalog model as the built-in sonnet profile, under a new id."""
    await pool.execute(
        "INSERT INTO agent_profiles (id, name, runtime_id, model_id) "
        "SELECT $1, 'synthetic distinct', runtime_id, model_id "
        "FROM agent_profiles WHERE id = $2",
        _DISTINCT,
        _COMPATIBLE,
    )


async def _catalog_model(pool, profile_id: str) -> str:
    name = await pool.fetchval(
        "SELECT llm_models.name FROM agent_profiles "
        "JOIN llm_models ON llm_models.id = agent_profiles.model_id "
        "WHERE agent_profiles.id = $1",
        profile_id,
    )
    assert isinstance(name, str) and name, profile_id
    return name


async def _pin(pool, use_id: str) -> str | None:
    return await pool.fetchval(
        "SELECT profile_id FROM model_use_profile_overrides WHERE use_id = $1",
        use_id,
    )


async def _role_profile(pool, role: str) -> str | None:
    return await pool.fetchval(
        "SELECT profile_id FROM agent_setting_layers WHERE scope = 'role' AND role = $1",
        role,
    )


async def _known_gap(use_id: str, row: Expectation) -> None:
    before = await _uses()
    try:
        await _call("model_uses.set", {"use_id": use_id, "profile_id": _DISTINCT})
    except OpError as exc:
        _assert_reason_listed(exc)
        assert await _uses() == before, use_id
        return
    after = await _uses()
    stuck = (
        after[use_id]["layer"] == "role"
        and (after[use_id]["profile"] or {}).get("profile_id") == _DISTINCT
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


def _assert_applied(use_row: dict, model_name: str, *, independent: bool) -> None:
    """The set profile, including its catalog model, is what the list reads back."""
    profile = use_row["profile"]
    assert profile["profile_id"] == _DISTINCT
    assert profile["model"] == model_name
    if independent:
        assert use_row["override_profile_id"] == _DISTINCT
        assert use_row["layer"] is None
    else:
        assert use_row["override_profile_id"] is None
        assert use_row["layer"] == "role"


def _assert_follows(listed: dict[str, dict], use_id: str) -> None:
    """With no pin, a use that follows another reads that use's profile back."""
    if use_id == "manager.background":
        assert listed[use_id]["override_profile_id"] is None
        assert listed[use_id]["profile"]["profile_id"] == listed["manager"]["profile"]["profile_id"]
        assert listed[use_id]["profile"]["model"] == listed["manager"]["profile"]["model"]
    elif use_id == "gate":
        assert listed[use_id]["override_profile_id"] is None
        assert listed[use_id]["profile"]["profile_id"] == listed["planner"]["profile"]["profile_id"]
        assert listed[use_id]["profile"]["model"] == listed["planner"]["profile"]["model"]
    elif use_id == "consult":
        assert listed[use_id]["override_profile_id"] is None
        assert listed["worker"]["profile"]["profile_id"] == listed["reviewer"]["profile"]["profile_id"]
        assert listed[use_id]["profile"]["profile_id"] == listed["worker"]["profile"]["profile_id"]
        assert listed[use_id]["profile"]["model"] == listed["worker"]["profile"]["model"]
    elif use_id == "manager.handoff":
        assert listed[use_id]["edit_reason"] == SetRefusal.REQUIRES_PREVIOUS_SESSION_AUTHOR.value
        assert listed[use_id]["profile"]["profile_id"] == listed["manager"]["profile"]["profile_id"]
        assert listed[use_id]["profile"]["model"] == listed["manager"]["profile"]["model"]


async def _exercise(pool, use_id: str) -> None:
    row = EXPECTATIONS[use_id]
    role = next(use.role.value for use in REGISTRY if use.id == use_id)
    if row.known_gap:
        await _known_gap(use_id, row)
        return
    before = await _uses()
    assert await _role_profile(pool, role) is None
    _assert_follows(before, use_id)
    if row.refusal is not None:
        for name, arguments in (
            ("model_uses.set", {"use_id": use_id, "profile_id": _DISTINCT}),
            ("model_uses.clear", {"use_id": use_id}),
        ):
            refused = await _refused(name, arguments)
            _assert_reason(refused, SetRefusal(row.refusal), ErrorCode.INVALID)
        assert await _uses() == before
        assert await _role_profile(pool, role) is None
        assert await _pin(pool, use_id) is None
        return
    model_name = await _catalog_model(pool, _DISTINCT)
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
            ("model_uses.set", {"use_id": use_id, "profile_id": _DISTINCT}),
            ("model_uses.clear", {"use_id": use_id}),
        ):
            refused = await _refused(name, arguments, _CLIENT)
            _assert_reason(refused, SetRefusal.OPERATOR_ONLY, ErrorCode.FORBIDDEN)
        # ``impact`` checks the same rule. Call ``run`` on its own so deleting the check
        # there still fails this row.
        with pytest.raises(OpError) as caught:
            await api.run(
                None, _OP["model_uses.set"],
                {"use_id": use_id, "profile_id": _DISTINCT}, _CLIENT, {},
            )
        _assert_reason(caught.value, SetRefusal.OPERATOR_ONLY, ErrorCode.FORBIDDEN)
        assert await _uses() == before
    else:
        await api.impact(
            None,
            _OP["model_uses.set"],
            {"use_id": use_id, "profile_id": _DISTINCT},
            _CLIENT,
            {},
        )
    body = await _call("model_uses.set", {"use_id": use_id, "profile_id": _DISTINCT})
    assert body["status"] == "applied" and body["affected_subscriptions"] == 0
    _assert_applied(body["use"], model_name, independent=row.independent)
    listed = await _uses()
    _assert_applied(listed[use_id], model_name, independent=row.independent)
    if row.independent:
        assert await _pin(pool, use_id) == _DISTINCT
        assert await _role_profile(pool, role) is None
    else:
        assert await _role_profile(pool, role) == _DISTINCT
        assert await _pin(pool, use_id) is None
        if role == "processor":
            for sibling in _PROCESSOR:
                _assert_applied(listed[sibling], model_name, independent=False)
    cleared = await _call("model_uses.clear", {"use_id": use_id})
    assert cleared["status"] == "applied" and cleared["affected_subscriptions"] == 0
    assert await _uses() == before
    assert await _role_profile(pool, role) is None
    assert await _pin(pool, use_id) is None
    _assert_follows(await _uses(), use_id)


def test_each_use_sets_reads_back_and_clears_or_refuses(monkeypatch) -> None:
    missing = [use.id for use in REGISTRY if use.id not in EXPECTATIONS]
    assert not missing, "REGISTRY has a use with no expectation row; " + _where(missing)

    async def check(pool) -> None:
        await _bare_profile(pool)
        await _distinct_profile(pool)
        for use in REGISTRY:
            await _exercise(pool, use.id)

    run_db(check, monkeypatch)


def test_unknown_use_and_unknown_profile_are_typed_refusals(monkeypatch) -> None:
    async def check(pool) -> None:
        unknown_use = await _refused(
            "model_uses.set", {"use_id": "not-a-use", "profile_id": _COMPATIBLE},
        )
        _assert_reason(unknown_use, SetRefusal.UNKNOWN_USE, ErrorCode.NOT_FOUND)
        unknown_profile = await _refused(
            "model_uses.set", {"use_id": "worker", "profile_id": "missing-profile"},
        )
        _assert_reason(unknown_profile, SetRefusal.UNKNOWN_PROFILE, ErrorCode.NOT_FOUND)
        assert await _role_profile(pool, "worker") is None

    run_db(check, monkeypatch)


class _Bound(Exception):
    """The advisor reached its model call; the test stops before a runtime starts."""


def test_the_advisor_call_uses_the_profile_and_model_that_were_set(monkeypatch) -> None:
    """Hardcoding the profile id at the advisor call, or ``AgentSettings.model``, fails here."""
    from looper.agents import advisor
    from looper.agents.advice import parse_request
    from looper.agents.agent_settings import AgentType, Launch

    captured: list = []

    async def stop(request, *, parse):
        captured.append(request)
        raise _Bound

    monkeypatch.setattr(advisor, "call", stop)

    async def check(pool) -> None:
        await _distinct_profile(pool)
        model_name = await _catalog_model(pool, _DISTINCT)
        await _call("model_uses.set", {"use_id": "advisor", "profile_id": _DISTINCT})
        request = parse_request({
            "v": "advice_request/1",
            "kind": "unblock",
            "problem": "synthetic problem for the model-use ratchet",
            "goal": "prove the call uses the set profile",
            "questions": [{"id": "q", "text": "which profile ran"}],
            "attempts": [{"approach": "read the set profile back from the call", "signal": "unchecked"}],
        })
        brief = advisor.Brief("task-synthetic", None, 1, advisor.Source.OPTIONAL)
        row = {"id": 1, "budget_usd": 5.0, "spent_usd": 0.0}
        try:
            await advisor._ask(
                row, brief, request, runtime_root=Path("."), claude_bin="claude", timeout_s=30,
            )
        except _Bound:
            pass
        else:
            raise AssertionError("advisor._ask did not reach the model call")
        settings = captured[0].settings
        assert settings.profile.id == _DISTINCT
        assert settings.model == model_name
        launch = Launch(settings, role=AgentType.ADVISOR, use_id="advisor")
        assert launch.model == model_name
        assert launch.profile.id == _DISTINCT

    run_db(check, monkeypatch)


def test_background_model_is_the_catalog_entry_at_each_launch_site(tmp_path, monkeypatch) -> None:
    """Each site that copies ``CatalogModel.background_model`` into a launch uses that value."""
    from unittest.mock import AsyncMock

    from looper.agents.agent_settings import AgentSettings, Launch
    from looper.agents.llmrec import ROUTE_FORMAT, ROUTES_DIR, RouteFile
    from looper.agents.llmrec import control
    from looper.agents.profile_registry import CatalogModel, LegacyProviderSpec, RuntimeSpec
    from looper.agents.runtimes import ADAPTERS, ApiProtocol, AuthKind
    from looper.agents.runtimes.claude_code import BACKGROUND_MODEL_VARS
    from tests.runtime_model_helpers import resolved_profile

    runtime = RuntimeSpec("rt-synthetic", "Claude Code", "claude-code")
    adapter = ADAPTERS["claude-code"]

    def binding_for(protocol, model_name: str, background: str, base_url: str):
        provider = LegacyProviderSpec(
            "synthetic-provider", "Synthetic", AuthKind.API_KEY, frozenset({protocol}),
            base_url=base_url, api_key="synthetic-key",
            catalog=(CatalogModel(model_name, background_model=background),),
        )
        profile = resolved_profile(
            "synthetic-profile", "Synthetic", runtime, provider, model_name,
        )
        return adapter.bind_provider(profile.provider, profile.model, profile.effort or "")

    direct = binding_for(
        ApiProtocol.ANTHROPIC_MESSAGES, "main-model", "side-model", "https://example.invalid/v1",
    )
    assert all(dict(direct.env)[name] == "side-model" for name in BACKGROUND_MODEL_VARS)
    translated = binding_for(
        ApiProtocol.OPENAI_CHAT, "chat-main", "chat-small", "https://chat.example.invalid/v1",
    )
    assert all(dict(translated.env)[name] == "chat-small" for name in BACKGROUND_MODEL_VARS)

    provider = LegacyProviderSpec(
        "synthetic-provider", "Synthetic", AuthKind.API_KEY, frozenset({ApiProtocol.OPENAI_CHAT}),
        base_url="https://chat.example.invalid/v1", api_key="synthetic-key",
        catalog=(CatalogModel("chat-main", background_model="chat-small"),),
    )
    profile = resolved_profile("synthetic-profile", "Synthetic", runtime, provider, "chat-main")
    launch = Launch(AgentSettings(profile=profile), use_id="task_manager")
    owner = control.ProxyControl(tmp_path, "", enabled=False)
    monkeypatch.setattr(owner, "_health", AsyncMock(return_value={
        "route_format": ROUTE_FORMAT, "features": {"translate": 1},
    }))
    monkeypatch.setattr(owner, "_state", lambda: {"port": 12345})
    attached = asyncio.run(owner.attach(launch, agent_id="worker-test", task_id=None))
    route = RouteFile.read(tmp_path / ROUTES_DIR / f"{attached.llmrec.id}.json")
    assert route.models["chat-main"] == "chat-main"
    assert route.models["chat-small"] == "chat-small"
