"""Named, checked assignments of Agent Profiles to the global model uses."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from uuid import uuid4

import asyncpg
from types import MappingProxyType
from typing import Any

from ..db.connection import get_pool
from ..db import agent_setting_layers, llm_records, model_use_profiles, profile_registry as db
from . import agent_settings, task_manager_runtime
from .model_use_settings import APPLIED, NEEDS_ACKNOWLEDGEMENT, affected_subscriptions
from .model_uses import (
    REGISTRY, Follows, _parse_profile, _stored_overrides, count_overrides, counted_roles, incompatibilities, restricted_session_warning,
)
from .runtimes import ADAPTERS
from .runtimes.pricing import model_price
from .ops import ErrorCode, OpError
from .profile_registry import ModelSpec, RegistryError, ResolvedAgentProfile, entry_name, selection_lock

SETTABLE = {use.id: use for use in REGISTRY if use.follows is None}
_SONNET = "agent-claude-code-sonnet-5-5"
_OPUS = "agent-claude-code-opus"
_CLAUDE_BY_ROLE = {
    "explorer": _SONNET,
    "task_manager": _SONNET,
    "leads_check": "agent-claude-code-haiku-5-5",
    "advisor": "agent-claude-code-fable-5-2",
    "advice_check": _SONNET,
    "outbound_check": _SONNET,
    "memory_draft": _SONNET,
    "memory_retro": _SONNET,
    "chat_router": "agent-claude-code-haiku-5-5",
}
CLAUDE = MappingProxyType({key: _CLAUDE_BY_ROLE.get(use.role.value, _OPUS) for key, use in SETTABLE.items()})
DEEPSEEK_PROFILE_NAME = "dsh/deepseek-flash"
DEEPSEEK = MappingProxyType({key: DEEPSEEK_PROFILE_NAME for key in SETTABLE})
_DEEPSEEK_FLASH_NAMES = frozenset({"deepseek-flash[1m]", "deepseek-flash"})
_DEEPSEEK_BACKGROUND_NAMES = frozenset({None, "deepseek-flash", "deepseek-flash[1m]"})
_DEEPSEEK_ENDPOINT = "https://api.deepseek.com/anthropic"


@dataclass(frozen=True)
class Assignment:
    profile_id: str | None
    profile_name: str = ""


@dataclass(frozen=True)
class _DeepSeekCandidate:
    runtime_id: str
    model_id: str
    profile: ResolvedAgentProfile


@dataclass(frozen=True)
class Mode:
    key: str
    name: str
    assignments: dict[str, Assignment]

    @property
    def builtin(self) -> bool:
        return self.key in ("claude", "deepseek")


def _deepseek_reasons(profile: ResolvedAgentProfile, name: str) -> list[str]:
    resolved = profile.resolved_model
    model = resolved.model
    reasons = []
    if (name != DEEPSEEK_PROFILE_NAME
            or profile.runtime.type != "dsh"
            or model.protocol.value != "anthropic-messages"
            or resolved.endpoint.base_url.rstrip("/") != _DEEPSEEK_ENDPOINT
            or model.name not in _DEEPSEEK_FLASH_NAMES
            or model.background_model not in _DEEPSEEK_BACKGROUND_NAMES
            or profile.effort not in (None, "high")
            or profile.agent_teams):
        reasons.append("binding_invalid")
    try:
        priced = model_price(profile.provider, profile.model).complete
    except RegistryError:
        priced = model_price(resolved, model.name).complete
    if not priced:
        reasons.append("prices_incomplete")
    return reasons


def _deepseek_materialization_candidate(
    runtimes: Sequence[Mapping[str, Any]],
    models: Sequence[Mapping[str, Any]],
    present: frozenset[str],
) -> _DeepSeekCandidate | None:
    native_dsh = [
        row for row in runtimes
        if row.get("type") == "dsh" and (row.get("launcher") or "native") == "native"
    ]
    runtime_row = next((row for row in native_dsh if row.get("id") == "rt-dsh"), None)
    if runtime_row is None and len(native_dsh) == 1:
        runtime_row = native_dsh[0]
    if runtime_row is None:
        return None
    candidates: list[tuple[Mapping[str, Any], ResolvedAgentProfile]] = []
    for row in models:
        provider = row.get("provider") or {}
        endpoint = row.get("endpoint") or {}
        if (row.get("protocol") != "anthropic-messages"
                or row.get("name") not in _DEEPSEEK_FLASH_NAMES
                or row.get("background_model") not in _DEEPSEEK_BACKGROUND_NAMES
                or provider.get("enabled") is not True
                or provider.get("auth") != "api_key"
                or provider.get("id") not in present
                or str(endpoint.get("base_url") or "").rstrip("/") != _DEEPSEEK_ENDPOINT):
            continue
        synthetic_row = {
            "id": "virtual:dsh/deepseek-flash",
            "name": DEEPSEEK_PROFILE_NAME,
            "model_id": row["id"],
            "effort": None,
            "builtin": False,
            "agent_teams": False,
            "web_search": True,
            "custom_prompt": "",
            "engine_options": {},
            "fallback_profile_id": None,
            "runtime_id": runtime_row["id"],
            "runtime_name": runtime_row["name"],
            "runtime_type": runtime_row["type"],
            "runtime_executable": runtime_row.get("executable") or "",
            "runtime_launcher": runtime_row.get("launcher") or "native",
            "runtime_version": runtime_row.get("version"),
            "runtime_capabilities": runtime_row.get("capabilities") or [],
            "provider_id": provider["id"],
            "provider_name": provider["name"],
            "provider": provider,
            "model": {field: row[field] for field in ModelSpec.__dataclass_fields__ if field in row},
            "endpoint": endpoint,
        }
        parsed = _parse_profile(synthetic_row)
        if not isinstance(parsed, ResolvedAgentProfile):
            continue
        if not model_price(parsed.resolved_model, parsed.resolved_model.model.name).complete:
            continue
        candidates.append((row, parsed))
    if len(candidates) != 1:
        return None
    model_row, parsed_profile = candidates[0]
    return _DeepSeekCandidate(runtime_row["id"], model_row["id"], parsed_profile)


class Snapshot:
    def __init__(self, rows, layers, present, overrides, *, runtimes=(), models=(), pins: Mapping[str, str] = ()):
        self.names = {row["id"]: row["name"] for row in rows}
        self.profiles = {row["id"]: _parse_profile(row) for row in rows}
        self.present = present
        self.overrides = overrides
        self.pins = dict(pins)
        self.active: str | None = None
        self.strict: set[str] = set()
        resolved_by_role = {use.role: agent_settings.resolve(use.role, layers) for use in SETTABLE.values()}
        self.current: dict[str, str | None] = {}
        for key, use in SETTABLE.items():
            if use.independent and key in self.pins:
                self.current[key] = self.pins[key]
                continue
            resolved = resolved_by_role[use.role]
            self.current[key] = (None if use.no_default and resolved.profile_source is agent_settings.Layer.BUILTIN
                                 else resolved.profile.id)
        ids_by_name: dict[str, list[str]] = {}
        for profile_id, name in self.names.items():
            ids_by_name.setdefault(name, []).append(profile_id)
        self.deepseek_ids = ids_by_name
        self.deepseek_candidate = (
            _deepseek_materialization_candidate(runtimes, models, present)
            if not ids_by_name.get(DEEPSEEK_PROFILE_NAME) else None
        )
        deepseek = {}
        for key, name in DEEPSEEK.items():
            ids = ids_by_name.get(name, [])
            deepseek[key] = Assignment(ids[0] if len(ids) == 1 else None, name)
        self.modes = {
            "claude": Mode("claude", "claude", {
                key: Assignment(value, self.names.get(value, "")) for key, value in CLAUDE.items()
            }),
            "deepseek": Mode("deepseek", "deepseek", deepseek),
        }

    def profile_for(self, assignment: Assignment, *, mode_key: str = ""):
        if assignment.profile_id is not None:
            return self.profiles.get(assignment.profile_id)
        if mode_key == "deepseek" and self.deepseek_candidate is not None:
            return self.deepseek_candidate.profile
        return None

    def mode(self, key: str) -> Mode:
        if key not in self.modes:
            raise OpError(ErrorCode.NOT_FOUND, f"Unknown model mode {key!r}")
        return self.modes[key]

    def deviations(self, mode: Mode) -> list[dict]:
        return [
            {"use_id": key, "current_profile_id": self.current[key],
             "current_profile_name": self.names.get(self.current[key], ""),
             "assigned_profile_id": assignment.profile_id, "assigned_profile_name": assignment.profile_name}
            for key, assignment in mode.assignments.items()
            if key in self.current and self.current[key] != assignment.profile_id
        ]

    def matching(self) -> list[str]:
        return [mode.key for mode in self.modes.values()
                if mode.assignments.keys() == SETTABLE.keys() and not self.deviations(mode)
                and all(item.profile_id is not None or SETTABLE[key].no_default and not item.profile_name
                        for key, item in mode.assignments.items())]

    def current_key(self) -> str | None:
        if self.active in self.modes:
            return self.active
        matches = self.matching()
        if "claude" in matches:
            return "claude"
        return matches[0] if len(matches) == 1 else None

    async def view(self, mode: Mode, *, pool=None) -> dict:
        items = []
        by_role: dict[agent_settings.AgentType, set[str | None]] = {}
        for key, use in SETTABLE.items():
            if key in mode.assignments and not use.independent:
                by_role.setdefault(use.role, set()).add(mode.assignments[key].profile_id)
        for use in REGISTRY:
            key = use.id
            reasons = []
            source = key
            if use.follows is Follows.SEAT:
                source = "worker"
                if mode.assignments.get(source) != mode.assignments.get("reviewer"):
                    reasons.append("seat_profiles_differ")
            elif use.follows is not None:
                source = use.role.value
            assignment = mode.assignments.get(source)
            profile = None
            if assignment is None:
                reasons.append("unknown_use")
                assignment = Assignment(None)
            elif assignment.profile_id is None:
                if mode.key == "deepseek":
                    if self.deepseek_candidate is not None:
                        profile = self.deepseek_candidate.profile
                    else:
                        choices = self.deepseek_ids.get(assignment.profile_name, [])
                        reasons.append("profile_name_ambiguous" if choices else "profile_missing")
                elif not use.no_default:
                    reasons.append("unknown_profile")
            elif assignment.profile_id not in self.profiles:
                reasons.append("profile_missing")
            elif (profile := self.profiles[assignment.profile_id]) is None:
                reasons.append("binding_invalid")
            if profile is not None:
                reasons.extend(reason.value for reason in incompatibilities(use, profile, present=self.present))
                if key == "task_manager" and assignment.profile_id is not None:
                    try:
                        await agent_settings.check_task_manager_choice(profile.id, operator=True, pool=pool)
                    except agent_settings.SettingsError as exc:
                        reasons.append(exc.details["reason"])
                if isinstance(profile, ResolvedAgentProfile):
                    try:
                        profile.resolved_model.check_runtime(profile.runtime, profile.effort)
                    except RegistryError:
                        reasons.append("binding_invalid")
                if mode.key == "deepseek":
                    if isinstance(profile, ResolvedAgentProfile):
                        reasons.extend(_deepseek_reasons(profile, assignment.profile_name))
                    else:
                        reasons.append("binding_invalid")
                if (isinstance(profile, ResolvedAgentProfile) and profile.runtime.type == "dsh"
                        and ADAPTERS["dsh"].task_manager_launch and profile.resolved_model.provider.env):
                    reasons.append("provider_env_unsupported")
            if use.follows is None and not use.independent and len(by_role.get(use.role, ())) > 1:
                reasons.append("shared_role_layer")
            items.append({
                "use_id": key, "profile_id": assignment.profile_id,
                "profile_name": self.names.get(assignment.profile_id, assignment.profile_name),
                "follows": use.follows.value if use.follows else None,
                "reasons": list(dict.fromkeys(reasons)),
                "overrides": count_overrides(counted_roles(use), self.overrides),
            })
        return {
            "key": mode.key, "name": mode.name, "builtin": mode.builtin,
            "usable": not any(item["reasons"] for item in items), "items": items,
            "current": self.current_key() == mode.key,
            "strict": mode.key in self.strict,
            "deviations": self.deviations(mode),
        }


async def snapshot(*, pool=None) -> Snapshot:
    pool = pool or get_pool()
    rows = await db.list_profiles(pool=pool)
    runtimes = await db.list_runtimes(pool=pool)
    models = await db.list_models(pool=pool)
    layers = agent_settings.index_layers(await agent_setting_layers.list_layers(pool=pool), None)
    pins = await model_use_profiles.selections(conn=pool)
    state = Snapshot(rows, layers, await db.api_keys_set(pool=pool), await _stored_overrides(pool=pool),
                     runtimes=runtimes, models=models, pins=pins)
    state.active = await pool.fetchval("SELECT active_key FROM model_mode_state WHERE singleton")
    state.strict = {row["mode_id"] for row in await pool.fetch("SELECT mode_id FROM model_mode_strict")}
    state.modes.update({mode.key: mode for mode in await stored_modes(pool)})
    return state


async def list_modes() -> dict:
    async with get_pool().acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        state = await snapshot(pool=conn)
        return {
            "modes": [await state.view(mode, pool=conn) for mode in state.modes.values()],
            "current_key": state.current_key(),
            "active_key": state.active,
            "matching_keys": state.matching(),
            "assignments": state.current,
        }


async def get_mode(key: str) -> dict:
    async with get_pool().acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        state = await snapshot(pool=conn)
        return await state.view(state.mode(key), pool=conn)


def _invalid(reason: str, items: list[dict[str, Any]] | None = None) -> OpError:
    return OpError(ErrorCode.INVALID, reason.replace("_", " "),
                   details={"reason": reason, **({"items": items} if items is not None else {})})


def _custom_name(name: str) -> str:
    try:
        name = entry_name(name, "Model mode")
    except RegistryError as exc:
        raise OpError(ErrorCode.INVALID, str(exc), details={"reason": "invalid_name"}) from None
    if name.lower() in ("claude", "deepseek"):
        raise _invalid("name_conflict")
    return name


def _editable(mode: Mode) -> None:
    if mode.builtin:
        raise _invalid("builtin_readonly")


def _assignments(state: Snapshot, values: dict, source: Mode | None) -> dict[str, Assignment]:
    errors = {}
    found = {}
    for key in SETTABLE.keys() - values.keys():
        errors[key] = "unknown_use"
    for key, value in values.items():
        if key not in SETTABLE:
            errors[key] = "follows_derived" if any(use.id == key for use in REGISTRY) else "unknown_use"
        elif value is None:
            inherited = source is not None and source.assignments.get(key) == Assignment(None)
            if not SETTABLE[key].no_default or not inherited:
                errors[key] = "unknown_profile"
            else:
                found[key] = Assignment(None)
        elif value not in state.names:
            errors[key] = "unknown_profile"
        else:
            found[key] = Assignment(value, state.names[value])
    if errors:
        raise _invalid("mode_unusable", [{"use_id": key, "reasons": [reason]} for key, reason in errors.items()])
    return found


async def _store(conn, mode: Mode, *, existing=False) -> None:
    try:
        async with conn.transaction():
            if existing:
                await conn.execute("UPDATE model_modes SET name=$2, updated_at=now() WHERE id=$1",
                                   mode.key, mode.name)
                await conn.execute("DELETE FROM model_mode_assignments WHERE mode_id=$1", mode.key)
            else:
                await conn.execute("INSERT INTO model_modes(id, name) VALUES ($1, $2)", mode.key, mode.name)
            await conn.executemany(
                "INSERT INTO model_mode_assignments(mode_id, use_id, profile_id, profile_name) VALUES ($1,$2,$3,$4)",
                [(mode.key, key, item.profile_id, item.profile_name) for key, item in mode.assignments.items()],
            )
    except asyncpg.UniqueViolationError:
        raise _invalid("name_conflict") from None


async def _create(conn, state: Snapshot, name: str, values: dict, source: Mode) -> dict:
    mode = Mode(f"mode-{uuid4()}", _custom_name(name), _assignments(state, values, source))
    view = await state.view(mode, pool=conn)
    await _store(conn, mode)
    return view


async def create_mode(name: str, assignments: dict, *, source_key: str | None = None) -> dict:
    async with selection_lock() as conn:
        state = await snapshot(pool=conn)
        source = state.mode(source_key) if source_key else state.mode("claude")
        return await _create(conn, state, name, assignments, source)


async def copy_mode(key: str, name: str) -> dict:
    async with selection_lock() as conn:
        state = await snapshot(pool=conn)
        source = state.mode(key)
        return await _create(conn, state, name,
                             {key: item.profile_id for key, item in source.assignments.items()}, source)


async def _apply_mode_assignments(conn, assignments: Mapping[str, str | None]) -> None:
    roles: dict[agent_settings.AgentType, str | None] = {}
    independent_by_role: dict[agent_settings.AgentType, dict[str, str | None]] = {}
    for use_id, use in SETTABLE.items():
        profile_id = assignments[use_id]
        if use.independent:
            independent_by_role.setdefault(use.role, {})[use_id] = profile_id
        else:
            roles[use.role] = profile_id
    for role, use_map in independent_by_role.items():
        distinct = set(use_map.values())
        if len(distinct) == 1:
            roles[role] = next(iter(distinct))
            for use_id in use_map:
                await model_use_profiles.clear_profile(use_id, conn=conn)
        else:
            for use_id, profile_id in use_map.items():
                if profile_id is None:
                    await model_use_profiles.clear_profile(use_id, conn=conn)
                else:
                    await model_use_profiles.set_profile(use_id, profile_id, conn=conn)
    for role, profile_id in roles.items():
        await agent_setting_layers.put_layer("role", role.value, None, {"profile_id": profile_id}, pool=conn)


async def update_mode(key: str, *, name: str | None = None, assignments: dict | None = None,
                      strict: bool | None = None, acknowledge: bool = False) -> dict:
    async with selection_lock() as conn:
        state = await snapshot(pool=conn)
        old = state.mode(key)
        mode = old
        reapply = False
        if name is not None or assignments is not None or strict is None:
            _editable(old)
            mode = Mode(key, old.name if name is None else _custom_name(name),
                        old.assignments if assignments is None else _assignments(state, assignments, old))
            if assignments is not None and state.active == key:
                ids = {item.profile_id for item in mode.assignments.values() if item.profile_id is not None}
                locked = await conn.fetch(
                    "SELECT id FROM agent_profiles WHERE id = ANY($1::text[]) ORDER BY id FOR KEY SHARE",
                    sorted(ids))
                if {row["id"] for row in locked} != ids:
                    state = await snapshot(pool=conn)
                    old = state.mode(key)
                    mode = Mode(key, mode.name, _assignments(state, assignments, old))
                view = await state.view(mode, pool=conn)
                _require_usable(view)
                impact = await _impact(conn, state, mode, view)
                if not acknowledge and _needs_acknowledgement(impact):
                    return {"status": NEEDS_ACKNOWLEDGEMENT, **impact, "mode": view}
                reapply = True
            await _store(conn, mode, existing=True)
            if reapply:
                await _apply_mode_assignments(
                    conn, {use_id: mode.assignments[use_id].profile_id for use_id in SETTABLE})
        if strict is True:
            await conn.execute("INSERT INTO model_mode_strict(mode_id) VALUES ($1) ON CONFLICT DO NOTHING", key)
            state.strict.add(key)
        elif strict is False:
            await conn.execute("DELETE FROM model_mode_strict WHERE mode_id=$1", key)
            state.strict.discard(key)
        if reapply:
            updated = await snapshot(pool=conn)
            return await updated.view(updated.mode(key), pool=conn)
        return await state.view(mode, pool=conn)


async def delete_mode(key: str) -> dict:
    async with selection_lock() as conn:
        state = await snapshot(pool=conn)
        _editable(state.mode(key))
        if state.active == key or (state.active is None and state.matching() == [key]):
            raise _invalid("mode_in_use")
        await conn.execute("DELETE FROM model_mode_strict WHERE mode_id=$1", key)
        await conn.execute("DELETE FROM model_modes WHERE id=$1", key)
        return {"key": key}


def _require_usable(view: dict) -> None:
    if not view["usable"]:
        raise _invalid("mode_unusable", [
            {"use_id": item["use_id"], "reasons": item["reasons"]}
            for item in view["items"] if item["reasons"]
        ])


async def _set_active(conn, key: str | None) -> None:
    await conn.execute(
        "INSERT INTO model_mode_state (singleton, active_key) VALUES (true, $1) "
        "ON CONFLICT (singleton) DO UPDATE SET active_key = EXCLUDED.active_key", key)


async def _impact(conn, state: Snapshot, mode: Mode, view: dict) -> dict:
    changed_uses = {item["use_id"] for item in view["deviations"]}
    changed = {SETTABLE[use_id].role for use_id in changed_uses}
    counts = count_overrides((use.role for use in SETTABLE.values()), state.overrides)
    counts["total"] = sum(counts.values())
    subscriptions = 0
    for key in ("processor.subscription", "processor.extraction", "leads_check"):
        use = SETTABLE[key]
        if key in changed_uses:
            subscriptions += await affected_subscriptions(
                use.role, state.profile_for(mode.assignments[key], mode_key=mode.key),
                pool=conn, use_id=key if use.independent else None)
    steps = {"worker": 0, "reviewer": 0}
    seats = [role.value for role in changed if role.value in steps]
    if seats:
        for row in await conn.fetch(
            f"SELECT {llm_records.RUN_KIND} AS seat, count(*) AS total FROM llm_records "
            f"WHERE status = 'running' AND {llm_records.RUN_KIND} = ANY($1::text[]) GROUP BY 1", seats
        ):
            steps[row["seat"]] = row["total"]
    warnings = []
    manager = state.profile_for(mode.assignments["manager"], mode_key=mode.key)
    task_manager = state.profile_for(mode.assignments["task_manager"], mode_key=mode.key)
    if warning := restricted_session_warning(manager):
        warnings.append(warning)
    if warning := task_manager_runtime.notice(task_manager.runtime.type):
        warnings.append(warning)
    return {"affected_subscriptions": subscriptions, "running_steps": steps,
            "unchanged_overrides": counts, "warnings": warnings}


def _needs_acknowledgement(impact: dict) -> bool:
    return bool(impact["affected_subscriptions"] or sum(impact["running_steps"].values())
                or impact["unchanged_overrides"]["total"])


async def switch_mode(key: str, *, acknowledge: bool = False) -> dict:
    _require_usable(await get_mode(key))
    async with selection_lock() as conn:
        state = await snapshot(pool=conn)
        mode = state.mode(key)
        materialize = (key == "deepseek" and state.deepseek_candidate is not None
                       and all(item.profile_id is None for item in mode.assignments.values()))
        if materialize:
            candidate = state.deepseek_candidate
            model_locked = await db.lock_model(conn, candidate.model_id)
            runtime_locked = await conn.fetchval(
                "SELECT id FROM agent_runtimes WHERE id = $1 FOR KEY SHARE", candidate.runtime_id)
            # Re-read under lock_model/runtime lock: a concurrent profile creation (which does not hold
            # selection_lock) or model/provider edit may have landed before our locks were acquired.
            await conn.fetchval(
                "SELECT id FROM agent_profiles WHERE name = $1 FOR KEY SHARE", DEEPSEEK_PROFILE_NAME)
            state = await snapshot(pool=conn)
            mode = state.mode(key)
            materialize = (
                model_locked is not None
                and runtime_locked is not None
                and state.deepseek_candidate is not None
                and all(item.profile_id is None for item in mode.assignments.values())
                and state.deepseek_candidate.model_id == candidate.model_id
                and state.deepseek_candidate.runtime_id == candidate.runtime_id
            )
            if (not materialize and state.deepseek_candidate is not None
                    and any(item.profile_id is None for item in mode.assignments.values())):
                raise OpError(
                    ErrorCode.CONFLICT,
                    "the DeepSeek model changed concurrently; retry switching modes",
                )
        else:
            # Deleting a profile takes a row lock independently of the registry selection lock.
            ids = {item.profile_id for item in mode.assignments.values() if item.profile_id is not None}
            locked = await conn.fetch(
                "SELECT id FROM agent_profiles WHERE id = ANY($1::text[]) ORDER BY id FOR KEY SHARE", sorted(ids))
            if {row["id"] for row in locked} != ids:
                state = await snapshot(pool=conn)
                mode = state.mode(key)
        view = await state.view(mode, pool=conn)
        _require_usable(view)
        impact = await _impact(conn, state, mode, view)
        if not acknowledge and _needs_acknowledgement(impact):
            return {"status": NEEDS_ACKNOWLEDGEMENT, **impact, "mode": view}
        if materialize and state.deepseek_candidate is not None:
            try:
                profile_id = await db.insert_profile({
                    "name": DEEPSEEK_PROFILE_NAME,
                    "runtime_id": state.deepseek_candidate.runtime_id,
                    "model_id": state.deepseek_candidate.model_id,
                    "effort": None,
                    "agent_teams": False,
                    "web_search": True,
                }, pool=conn)
            except asyncpg.UniqueViolationError:
                # A concurrent profile creation won the name race after our check: lock and re-read the winner.
                winner_id = await conn.fetchval(
                    "SELECT id FROM agent_profiles WHERE name = $1 FOR KEY SHARE", DEEPSEEK_PROFILE_NAME)
                if winner_id is None:
                    raise OpError(
                        ErrorCode.CONFLICT,
                        "the DeepSeek profile changed concurrently; retry switching modes",
                    ) from None
                state = await snapshot(pool=conn)
                mode = state.mode(key)
                if any(item.profile_id is None for item in mode.assignments.values()):
                    raise OpError(
                        ErrorCode.CONFLICT,
                        "the DeepSeek profile changed concurrently; retry switching modes",
                    ) from None
                _require_usable(await state.view(mode, pool=conn))
                assignments = {use_id: mode.assignments[use_id].profile_id for use_id in SETTABLE}
            else:
                assignments = {use_id: profile_id for use_id in SETTABLE}
        else:
            assignments = {use_id: mode.assignments[use_id].profile_id for use_id in SETTABLE}
        if key == "deepseek" and any(pid is None for pid in assignments.values()):
            raise OpError(ErrorCode.CONFLICT, "the DeepSeek model changed concurrently; retry switching modes")
        await _apply_mode_assignments(conn, assignments)
        await _set_active(conn, key)
        updated = await snapshot(pool=conn)
        return {"status": APPLIED, **impact, "mode": await updated.view(updated.mode(key), pool=conn)}


async def save_current(name: str, *, use: bool = False, acknowledge: bool = False) -> dict:
    name = _custom_name(name)
    async with selection_lock() as conn:
        state = await snapshot(pool=conn)
        mode = Mode(f"mode-{uuid4()}", name, _assignments(state, state.current, state.mode("claude")))
        view = await state.view(mode, pool=conn)
        impact = await _impact(conn, state, mode, view) if use and view["usable"] else None
        if use:
            _require_usable(view)
            if not acknowledge and _needs_acknowledgement(impact):
                return {"status": NEEDS_ACKNOWLEDGEMENT, **impact, "mode": view}
        await _store(conn, mode)
        if use:
            await _set_active(conn, mode.key)
            state.active = mode.key
        state.modes[mode.key] = mode
        return {"status": APPLIED, **(impact or {}), "mode": await state.view(mode, pool=conn)}


async def stored_modes(conn) -> list[Mode]:
    assignments: dict[str, dict[str, Assignment]] = {}
    for row in await conn.fetch("SELECT * FROM model_mode_assignments ORDER BY use_id"):
        assignments.setdefault(row["mode_id"], {})[row["use_id"]] = Assignment(
            row["profile_id"], row["profile_name"])
    return [Mode(row["id"], row["name"], assignments.get(row["id"], {}))
            for row in await conn.fetch("SELECT id, name FROM model_modes ORDER BY lower(name), id")]


async def export_modes(conn, profile_names: dict[str, str]) -> dict:
    modes = await stored_modes(conn)
    active = await conn.fetchval("SELECT active_key FROM model_mode_state WHERE singleton")
    names = {mode.key: mode.name for mode in modes}
    return {
        "active": active if active in ("claude", "deepseek") else names.get(active),
        "custom": [{
            "name": mode.name,
            "assignments": {key: profile_names.get(item.profile_id, item.profile_name)
                            if item.profile_id is not None else None
                            for key, item in mode.assignments.items()},
        } for mode in modes],
    }


def imported_mode(entry: dict, profiles: dict[str, tuple], existing: Mode | None) -> Mode:
    name = _custom_name(entry["name"])
    assignments = entry["assignments"]
    if assignments.keys() != SETTABLE.keys():
        raise _invalid("invalid_assignments")
    found = {}
    for key, profile_name in assignments.items():
        if profile_name is None and SETTABLE[key].no_default:
            found[key] = Assignment(None)
        elif profile_name not in profiles:
            raise OpError(ErrorCode.INVALID, f"{key}: unknown Agent Profile {profile_name!r}",
                          details={"reason": "unknown_profile"})
        else:
            found[key] = Assignment(profiles[profile_name][0], profile_name)
    return Mode(existing.key if existing else f"mode-{uuid4()}", name, found)
