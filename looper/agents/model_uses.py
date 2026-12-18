"""Where Looper calls a model, and the Agent Profile that applies there.

The registry is the list. ``layers`` is derived from ``agent_settings._chain`` so it cannot drift from
resolution. Explorer and task_manager report that chain, including layers ``resolve`` ignores; override
counts use the subset ``resolve`` applies. This module only reads: it does not change a profile, a setting,
or the order those layers resolve in. ``problem`` is set only by checks the launch path itself calls:
``profile_problem``, ``api_key_missing`` (a stored key is present; the value is not read),
``unrecorded_run_problem`` for a processor run, the leads check, a spawned run and explorer, and
``price_blocks_cap`` for consult. A null problem does not mean a launch will succeed. Not evaluated:
login, whether the runtime is available on this machine, whether the role is turned off, and coco's
consult refusal (``consult_command`` raises; there is no separate predicate to call).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType, SimpleNamespace
from typing import Any

from .agent_settings import (
    SPAWN_ROLES, AgentSettings, AgentType, Launch, Layer, _chain, load_agent_settings,
)
from .profile_registry import AgentProfile, RegistryError, ResolvedAgentProfile
from .runtimes import ReadOnlyNotEnforced

# Every current AgentType calls a model. Morning brief, the status card, reminders, skill proposals,
# acceptance and command schedules do not, and they are not agent types. An idle check is a manager turn
# (``manager.background``), not a separate type.
DOES_NOT_CALL_MODEL: Mapping[AgentType, str] = MappingProxyType({})


class Group(str, Enum):
    """The page group a use belongs to."""

    CONVERSATION = "conversation"
    TASK_EXECUTION = "task_execution"
    MESSAGE_PROCESSING = "message_processing"
    PLATFORM_FEATURE = "platform_feature"
    REVIEW_ADVICE = "review_advice"
    MEMORY = "memory"


class Requirement(str, Enum):
    """A constraint the profile for this use has to meet, beyond the role's stored capabilities."""

    NO_TOOLS = "NO_TOOLS"
    RESIDENT_SESSION = "RESIDENT_SESSION"
    READ_ONLY_ENFORCED = "READ_ONLY_ENFORCED"
    CLI_COMMAND = "CLI_COMMAND"
    CLAUDE_CODE_SANDBOX = "CLAUDE_CODE_SANDBOX"
    NOT_GATEWAY_TRANSLATED = "NOT_GATEWAY_TRANSLATED"
    # Conditional, and only for the Manager entry: listed while restricted sessions can occur
    # (see ``restricted_sessions_possible``); it is never part of a use's static ``requires``.
    PLATFORM_TOOLS = "PLATFORM_TOOLS"


class Follows(str, Enum):
    """Whose profile a use inherits by default."""

    MANAGER = "manager"
    PREVIOUS_SESSION = "previous_session"
    SEAT = "seat"
    PLANNER = "planner"
    ACTIVE_PROFILE_CATALOG = "active_profile_catalog"


class SettingScope(str, Enum):
    ROLE = "role"
    USE = "use"
    FOLLOW = "follow"


class EditReason(str, Enum):
    FOLLOWS_OTHER_USE = "follows_other_use"
    REQUIRES_PREVIOUS_SESSION_AUTHOR = "requires_previous_session_author"
    CATALOG_BOUND = "catalog_bound"


class SideEffect(str, Enum):
    """What changing this use's profile is already known to do."""

    INVALIDATES_SUBSCRIPTIONS = "INVALIDATES_SUBSCRIPTIONS"
    OPERATOR_ONLY = "OPERATOR_ONLY"
    RUNNING_STEPS_KEEP_OLD = "RUNNING_STEPS_KEEP_OLD"


class Incompatibility(str, Enum):
    """Why a profile cannot be chosen for a use. These are codes, not parsed error text."""

    RUNTIME_LACKS_NO_TOOLS = "runtime_lacks_no_tools"
    RUNTIME_LACKS_RESIDENT_SESSION = "runtime_lacks_resident_session"
    RUNTIME_LACKS_RESUME = "runtime_lacks_resume"
    READ_ONLY_NOT_ENFORCED = ReadOnlyNotEnforced.reason
    RUNTIME_LACKS_CLI_COMMAND = "runtime_lacks_cli_command"
    NOT_CLAUDE_CODE = "not_claude_code"
    SANDBOX_REQUIRED_RUNTIME_UNSUPPORTED = "sandbox_required_runtime_unsupported"
    GATEWAY_TRANSLATED = "gateway_translated"
    RUNTIME_LACKS_ROLE_CAPABILITIES = "runtime_lacks_role_capabilities"
    RUNTIME_EXCLUDES_ROLE = "runtime_excludes_role"
    RUNTIME_UNKNOWN = "runtime_unknown"
    BINDING_INVALID = "binding_invalid"
    PROVIDER_DISABLED = "provider_disabled"
    API_KEY_MISSING = "api_key_missing"
    PRICE_BLOCKS_CAP = "price_blocks_cap"
    RESTRICTED_SESSIONS_UNSUPPORTED = "restricted_sessions_unsupported"
    CONSULT_FORK_UNSUPPORTED = "consult_fork_unsupported"
    SIDE_RUN_UNSUPPORTED = "side_run_unsupported"


@dataclass(frozen=True)
class ModelUse:
    """One place Looper calls a model."""

    id: str
    role: AgentType
    group: Group
    purpose: str
    requires: frozenset[Requirement] = frozenset()
    follows: Follows | None = None
    side_effects: frozenset[SideEffect] = frozenset()
    no_default: bool = False
    independent: bool = False

    @property
    def setting_scope(self) -> SettingScope:
        if self.independent:
            return SettingScope.USE
        return SettingScope.ROLE if self.follows is None else SettingScope.FOLLOW

    @property
    def edit_reason(self) -> EditReason | None:
        if self.follows is Follows.PREVIOUS_SESSION:
            return EditReason.REQUIRES_PREVIOUS_SESSION_AUTHOR
        if self.follows is Follows.ACTIVE_PROFILE_CATALOG:
            return EditReason.CATALOG_BOUND
        if self.setting_scope is SettingScope.FOLLOW:
            return EditReason.FOLLOWS_OTHER_USE
        return None

    @property
    def layers(self) -> tuple[Layer, ...]:
        """The layers ``_chain`` names for this use's role, including a project's layers.

        Explorer and task_manager include layers ``resolve`` ignores. Override counts use
        ``profile_override_layers``, the subset ``resolve`` applies.
        """
        return chain_layers(self.role)


def _use(
    use_id: str, role: AgentType, group: Group, purpose: str, *requires: Requirement,
    follows: Follows | None = None, side_effects: tuple[SideEffect, ...] = (), no_default: bool = False,
    independent: bool = False,
) -> ModelUse:
    return ModelUse(use_id, role, group, purpose, frozenset(requires), follows, frozenset(side_effects),
                    no_default, independent)


# The initial entries. Each processor purpose supports an independent per-use pin (falling back to the processor
# role layer when unset). ``consult`` uses the worker's layer sequence (the same sequence a reviewer has) and shows a
# profile only when the worker and reviewer global profiles are the same. ``manager.handoff`` shows the manager's
# global profile, which a session starts from, and says that it follows the previous session. ``background_model``
# surfaces the active profile's ``CatalogModel.background_model`` used for runtime-internal side requests.
CONSULT = _use(
    "consult", AgentType.WORKER, Group.TASK_EXECUTION,
    "A read-only question answered as the worker or reviewer seat it follows.",
    Requirement.READ_ONLY_ENFORCED, follows=Follows.SEAT, side_effects=(SideEffect.OPERATOR_ONLY,),
    independent=True,
)

REGISTRY: tuple[ModelUse, ...] = (
    _use("manager", AgentType.MANAGER, Group.CONVERSATION,
         "The resident session that talks with the operator.", Requirement.RESIDENT_SESSION),
    _use("manager.background", AgentType.MANAGER, Group.CONVERSATION,
         "A manager turn that runs while the session is idle.",
         Requirement.RESIDENT_SESSION,
         follows=Follows.MANAGER, side_effects=(SideEffect.OPERATOR_ONLY,), independent=True),
    _use("manager.handoff", AgentType.MANAGER, Group.CONVERSATION,
         "The turn the current manager session writes before it switches to another profile.",
         Requirement.RESIDENT_SESSION, follows=Follows.PREVIOUS_SESSION),
    _use("background_model", AgentType.MANAGER, Group.CONVERSATION,
         "Runtime-internal side requests (titles, summaries, quick subagents), bound to the active profile's CatalogModel.background_model.",
         follows=Follows.ACTIVE_PROFILE_CATALOG),
    _use("chat_router", AgentType.CHAT_ROUTER, Group.CONVERSATION,
         "Routes an ambiguous multi-manager chat message with no tools.",
         Requirement.NO_TOOLS, Requirement.NOT_GATEWAY_TRANSLATED,
         side_effects=(SideEffect.OPERATOR_ONLY,)),
    _use("planner", AgentType.PLANNER, Group.TASK_EXECUTION,
         "Plans a task and keeps its resident session.", Requirement.RESIDENT_SESSION),
    _use("worker", AgentType.WORKER, Group.TASK_EXECUTION,
         "Runs one step of a task.", side_effects=(SideEffect.RUNNING_STEPS_KEEP_OLD,)),
    _use("reviewer", AgentType.REVIEWER, Group.TASK_EXECUTION,
         "Reviews one step of a task.", side_effects=(SideEffect.RUNNING_STEPS_KEEP_OLD,)),
    CONSULT,
    _use("explorer", AgentType.EXPLORER, Group.TASK_EXECUTION,
         "Reads a project without changing it.",
         Requirement.READ_ONLY_ENFORCED, Requirement.NOT_GATEWAY_TRANSLATED, Requirement.CLI_COMMAND),
    _use("task_manager", AgentType.TASK_MANAGER, Group.TASK_EXECUTION,
         "The operator's task manager, in a Claude Code sandbox.", Requirement.CLAUDE_CODE_SANDBOX),
    _use("processor.subscription", AgentType.PROCESSOR, Group.MESSAGE_PROCESSING,
         "Reads a subscription's new messages with no tools.",
         Requirement.NO_TOOLS, Requirement.NOT_GATEWAY_TRANSLATED,
         side_effects=(SideEffect.INVALIDATES_SUBSCRIPTIONS,), independent=True),
    _use("processor.extraction", AgentType.PROCESSOR, Group.MESSAGE_PROCESSING,
         "Extracts leads from messages with no tools.",
         Requirement.NO_TOOLS, Requirement.NOT_GATEWAY_TRANSLATED,
         side_effects=(SideEffect.INVALIDATES_SUBSCRIPTIONS,), independent=True),
    _use("processor.intent_recognition", AgentType.PROCESSOR, Group.MESSAGE_PROCESSING,
         "Classifies intent in messages with no tools.",
         Requirement.NO_TOOLS, Requirement.NOT_GATEWAY_TRANSLATED,
         independent=True),
    _use("processor.leads_backfill", AgentType.PROCESSOR, Group.MESSAGE_PROCESSING,
         "Backfills leads from older messages with no tools.",
         Requirement.NO_TOOLS, Requirement.NOT_GATEWAY_TRANSLATED,
         independent=True),
    _use("leads_check", AgentType.LEADS_CHECK, Group.MESSAGE_PROCESSING,
         "Checks what an extraction found, with no tools.",
         Requirement.NO_TOOLS, Requirement.NOT_GATEWAY_TRANSLATED,
         side_effects=(SideEffect.INVALIDATES_SUBSCRIPTIONS,)),
    _use("advisor", AgentType.ADVISOR, Group.PLATFORM_FEATURE,
         "Platform feature configured per task (Planner-initialized, user-overridable); this row is the global default.",
         Requirement.NO_TOOLS, Requirement.NOT_GATEWAY_TRANSLATED),
    _use("advice_check", AgentType.ADVICE_CHECK, Group.PLATFORM_FEATURE,
         "Platform feature check for advisor requests (user-overridable per task, not Planner-initialized); this row is the global default.",
         Requirement.NO_TOOLS, Requirement.NOT_GATEWAY_TRANSLATED),
    _use("outbound_check", AgentType.OUTBOUND_CHECK, Group.REVIEW_ADVICE,
         "Checks an outbound action before it is sent.",
         Requirement.NO_TOOLS, Requirement.NOT_GATEWAY_TRANSLATED,
         side_effects=(SideEffect.OPERATOR_ONLY,)),
    _use("memory_draft", AgentType.MEMORY_DRAFT, Group.MEMORY,
         "Drafts a memory note in a private run, with no tools.",
         Requirement.NO_TOOLS, Requirement.NOT_GATEWAY_TRANSLATED),
    _use("memory_retro", AgentType.MEMORY_RETRO, Group.MEMORY,
         "Reviews memories in a private run, with no tools.",
         Requirement.NO_TOOLS, Requirement.NOT_GATEWAY_TRANSLATED),
    _use("specialist_memory_distill", AgentType.MEMORY_RETRO, Group.MEMORY,
         "Distills bounded 4-section module memory for a resident specialist in a private run, with no tools.",
         Requirement.NO_TOOLS, Requirement.NOT_GATEWAY_TRANSLATED,
         independent=True),
    _use("gate", AgentType.PLANNER, Group.TASK_EXECUTION,
         "The planner turn that answers a gate.",
         Requirement.RESIDENT_SESSION,
         follows=Follows.PLANNER, side_effects=(SideEffect.OPERATOR_ONLY,), independent=True),
)

SIDE_RUN_USES = frozenset({"manager.background", "gate"})
PROCESSOR_USES = frozenset({
    "processor.subscription",
    "processor.extraction",
    "processor.intent_recognition",
    "processor.leads_backfill",
})


def chain_layers(role: AgentType) -> tuple[Layer, ...]:
    """The layers ``_chain`` returns for ``role`` when a project is in scope."""
    return tuple(layer for layer, _role in _chain(role, "project"))


def profile_override_layers(role: AgentType) -> frozenset[Layer]:
    """Layers whose stored profile ``resolve`` actually applies for ``role``, except system and role.

    The condition matches ``resolve``: an explorer ignores a project layer that names no role, and a task
    manager applies only its role layer and its task override. System and role are the global profile, not
    an override count.
    """
    found: list[Layer] = []
    for layer, layer_role in _chain(role, "project"):
        own_role_layer = role not in (AgentType.EXPLORER, AgentType.TASK_MANAGER) or layer_role is role
        own_profile_layer = layer in (Layer.ROLE, Layer.TASK) if role is AgentType.TASK_MANAGER else own_role_layer
        if own_profile_layer and layer not in (Layer.SYSTEM, Layer.ROLE):
            found.append(layer)
    return frozenset(found)


def counted_roles(use: ModelUse) -> tuple[AgentType, ...]:
    """Roles whose stored overrides count for ``use``. A seat follows both the worker and the reviewer."""
    if use.follows is Follows.SEAT:
        return (AgentType.WORKER, AgentType.REVIEWER)
    return (use.role,)


LAUNCH_ROLES: Mapping[str, frozenset[AgentType]] = MappingProxyType({
    **{use.id: frozenset(counted_roles(use)) for use in REGISTRY},
    # Diagnostics and prompt preview never execute these launches.
    "processor.profile_check": frozenset(use.role for use in REGISTRY if use.group is Group.MESSAGE_PROCESSING),
    "prompt_preview": frozenset(use.role for use in REGISTRY),
})


@dataclass(frozen=True)
class StoredOverride:
    """One stored profile selection outside the global system and role layers."""

    layer: Layer
    role: str | None
    place_id: str


_BUCKET = {
    Layer.PROJECT: "project",
    Layer.ROLE_PROJECT: "project",
    Layer.TASK: "task",
    Layer.PLANNER_TASK: "task",
    Layer.PLANNER_STEP: "task",
    Layer.TASK_ROLE: "task",
    Layer.SCHEDULE: "schedule",
    Layer.MANAGER: "manager",
    Layer.SESSION: "conversation",
}


def _matches(role: AgentType, row: StoredOverride) -> bool:
    # A schedule stores a profile for planner, worker and reviewer and copies it onto the task. Resolution
    # applies that layer only for the processor, so the count is not ``profile_override_layers``.
    if row.layer is Layer.SCHEDULE:
        return row.role == role.value
    # Platform-feature task and project defaults live on tasks/projects without adding them to legacy ``_chain``.
    if role is AgentType.ADVISOR and row.layer in (Layer.TASK, Layer.ROLE_PROJECT):
        return row.role == role.value
    if role is AgentType.ADVICE_CHECK and row.layer is Layer.TASK:
        return row.role == role.value
    if row.layer not in profile_override_layers(role):
        return False
    if row.layer is Layer.PROJECT:
        return row.role is None
    if row.layer in (Layer.MANAGER, Layer.SESSION):
        return role is AgentType.MANAGER
    return row.role == role.value


def count_overrides(roles: Iterable[AgentType], rows: Iterable[StoredOverride]) -> dict[str, int]:
    """How many distinct places override ``roles``. A place shared by two roles counts once."""
    places = {name: set() for name in ("project", "task", "schedule", "manager", "conversation")}
    for role in roles:
        for row in rows:
            if _matches(role, row):
                places[_BUCKET[row.layer]].add(row.place_id)
    return {name: len(found) for name, found in places.items()}


def _dedupe(reasons: Iterable[Incompatibility]) -> tuple[Incompatibility, ...]:
    return tuple(dict.fromkeys(reasons))


def _role_reasons(profile: AgentProfile, role: AgentType) -> tuple[Incompatibility, ...]:
    """The same capability checks as ``check_roles``, as codes instead of ``RegistryError`` text."""
    from .runtimes import ADAPTERS, ROLE_CAPABILITIES, Capability, ReadOnly, serves_role

    reasons: list[Incompatibility] = []
    adapter = ADAPTERS.get(profile.runtime.type)
    if adapter is None:
        reasons.append(Incompatibility.RUNTIME_UNKNOWN)
        return tuple(reasons)
    if not serves_role(adapter, role.value):
        reasons.append(Incompatibility.RUNTIME_EXCLUDES_ROLE)
    key = "manager" if role is AgentType.TASK_MANAGER else role.value
    needs = ROLE_CAPABILITIES.get(key)
    if needs is None:
        reasons.append(Incompatibility.RUNTIME_LACKS_ROLE_CAPABILITIES)
    else:
        missing = needs - profile.runtime.capabilities
        if Capability.NO_TOOLS in missing:
            reasons.append(Incompatibility.RUNTIME_LACKS_NO_TOOLS)
        if Capability.RESIDENT_SESSION in missing:
            reasons.append(Incompatibility.RUNTIME_LACKS_RESIDENT_SESSION)
        unreported = missing - {Capability.NO_TOOLS, Capability.RESIDENT_SESSION}
        if profile.runtime.type == "agy" and Capability.RESUME in unreported:
            reasons.append(Incompatibility.RUNTIME_LACKS_RESUME)
            unreported -= {Capability.RESUME}
        if unreported:
            reasons.append(Incompatibility.RUNTIME_LACKS_ROLE_CAPABILITIES)
    if (role is AgentType.EXPLORER
            and adapter.read_only_for(profile.runtime.capabilities) is ReadOnly.CHECK):
        reasons.append(Incompatibility.READ_ONLY_NOT_ENFORCED)
    return tuple(reasons)


def _is_translated(profile: AgentProfile) -> bool:
    from .llmrec.gateway import translated
    from .runtimes import ADAPTERS

    adapter = ADAPTERS.get(profile.runtime.type)
    if adapter is None:
        return False
    resolved = getattr(profile, "resolved_model", None)
    probe_profile = SimpleNamespace(resolved_model=resolved) if resolved is not None else profile
    return translated(SimpleNamespace(runtime=adapter, profile=probe_profile))


def cli_command_problem(profile: AgentProfile, use: ModelUse | None = None) -> Incompatibility | None:
    from .runtimes import ADAPTERS

    adapter = ADAPTERS.get(profile.runtime.type)
    if adapter is None or adapter.tool_run_command:
        return None
    if (use is None or use.role is AgentType.EXPLORER) and adapter.explorer_run_command:
        return None
    return Incompatibility.RUNTIME_LACKS_CLI_COMMAND


def _requirement_reasons(profile: AgentProfile, requires: frozenset[Requirement], *,
                         use: ModelUse | None = None) -> tuple[Incompatibility, ...]:
    from .runtimes import ADAPTERS, Capability, ReadOnly

    reasons: list[Incompatibility] = []
    adapter = ADAPTERS.get(profile.runtime.type)
    capabilities = profile.runtime.capabilities
    if Requirement.RESIDENT_SESSION in requires and Capability.RESIDENT_SESSION not in capabilities:
        reasons.append(Incompatibility.RUNTIME_LACKS_RESIDENT_SESSION)
    if Requirement.NO_TOOLS in requires and (
            adapter is None or Capability.NO_TOOLS not in capabilities
            or Capability.NO_TOOLS not in adapter.capabilities):
        reasons.append(Incompatibility.RUNTIME_LACKS_NO_TOOLS)
    if Requirement.READ_ONLY_ENFORCED in requires and (
            adapter is None or adapter.read_only_for(capabilities) is ReadOnly.CHECK):
        reasons.append(Incompatibility.READ_ONLY_NOT_ENFORCED)
    if Requirement.CLI_COMMAND in requires and (problem := cli_command_problem(profile, use)):
        reasons.append(problem)
    if Requirement.CLAUDE_CODE_SANDBOX in requires:
        from . import task_manager_runtime

        found = task_manager_runtime.problem(profile.runtime.type)
        if found is task_manager_runtime.Problem.UNSUPPORTED:
            reasons.append(Incompatibility.NOT_CLAUDE_CODE)
        elif found is task_manager_runtime.Problem.SANDBOX_REQUIRED:
            reasons.append(Incompatibility.SANDBOX_REQUIRED_RUNTIME_UNSUPPORTED)
    if Requirement.NOT_GATEWAY_TRANSLATED in requires and _is_translated(profile):
        reasons.append(Incompatibility.GATEWAY_TRANSLATED)
    return tuple(reasons)


def _price_checked(use: ModelUse) -> bool:
    """Uses whose launch calls ``price_blocks_cap``, directly or through ``unrecorded_run_problem``."""
    return (use.role in (AgentType.PROCESSOR, AgentType.LEADS_CHECK, AgentType.EXPLORER)
            or use.role in SPAWN_ROLES or use.id == "consult")


def incompatibilities(use: ModelUse, profile: AgentProfile, *,
                      present: frozenset[str] | None = None) -> tuple[Incompatibility, ...]:
    """Why ``profile`` cannot run ``use``. A seat is compatible when either seat role can run it.

    ``present`` is the set of provider ids that have a stored key. None means that check was not loaded.
    """
    from .agent_settings import api_key_missing
    from .llmrec.gateway import price_blocks_cap
    from .profile_registry import RegistryError, disabled_problem

    if use.follows is Follows.SEAT:
        worker = _role_reasons(profile, AgentType.WORKER)
        reviewer = _role_reasons(profile, AgentType.REVIEWER)
        role_reasons = worker if worker and reviewer else ()
    else:
        role_reasons = _role_reasons(profile, use.role)
    disabled = ()
    if isinstance(profile, ResolvedAgentProfile) and disabled_problem(profile.resolved_model.provider):
        disabled = (Incompatibility.PROVIDER_DISABLED,)
    extra: list[Incompatibility] = []
    if present is not None and api_key_missing(profile, present):
        extra.append(Incompatibility.API_KEY_MISSING)
    if _price_checked(use):
        try:
            blocked = price_blocks_cap(profile)
        except (RegistryError, AttributeError, TypeError, ValueError):
            blocked = False
        if blocked:
            extra.append(Incompatibility.PRICE_BLOCKS_CAP)
    return _dedupe((*role_reasons, *_requirement_reasons(profile, use.requires, use=use), *disabled, *extra))


def consult_fork_supported(profile: AgentProfile) -> bool:
    from .runtimes import ADAPTERS

    runtime = ADAPTERS.get(profile.runtime.type)
    return runtime is not None and runtime.can_fork_consult


def side_run_supported(profile: AgentProfile) -> bool:
    from .runtimes import ADAPTERS

    runtime = ADAPTERS.get(profile.runtime.type)
    return runtime is not None and runtime.can_side_run


def selection_incompatibilities(use: ModelUse, profile: AgentProfile, *,
                                present: frozenset[str] | None = None) -> tuple[Incompatibility, ...]:
    """Check a selectable profile, including the additional requirements of an explicit per-use choice."""
    reasons = list(incompatibilities(use, profile, present=present))
    if use is CONSULT:
        from .agent_settings import profile_problem

        if not consult_fork_supported(profile):
            reasons.append(Incompatibility.CONSULT_FORK_UNSUPPORTED)
        elif not reasons and all(profile_problem(profile, role) for role in counted_roles(use)):
            reasons.append(Incompatibility.BINDING_INVALID)
    elif use.id in SIDE_RUN_USES:
        reasons.extend(_requirement_reasons(profile, frozenset({Requirement.READ_ONLY_ENFORCED})))
        if not side_run_supported(profile):
            reasons.append(Incompatibility.SIDE_RUN_UNSUPPORTED)
    return _dedupe(reasons)


def restricted_sessions_possible() -> bool:
    """Whether the default Manager can now run a session outside ``main``.

    Session routing, or the operator profile (on, or still held by main's current session), moves group
    turns and other senders' chats into sessions restricted to platform tools (``tiers.manager``). Until
    one of those is on, every turn runs in ``main`` and no platform-tools requirement applies.
    """
    from . import session_routing
    from .managers_api import DEFAULT_MANAGER_ID

    return session_routing.isolation_reason(DEFAULT_MANAGER_ID) is not None


def _runtime_supports_platform_tools(profile: AgentProfile) -> bool:
    """Whether ``profile``'s adapter declares the platform-tools launch mode. The adapter is the only source."""
    from .chat_scopes import LaunchMode
    from .runtimes import ADAPTERS

    adapter = ADAPTERS.get(profile.runtime.type)
    return adapter is not None and LaunchMode.PLATFORM_TOOLS in adapter.launch_modes


def restricted_session_reason(use: ModelUse, profile: AgentProfile) -> Incompatibility | None:
    """The restricted-session incompatibility for the Manager entry, only while such sessions can occur.

    It stays out of ``incompatibilities`` on purpose: saving a Manager profile is warned, never refused, on
    this check. The launch path keeps the only hard stop and reads the same adapter declaration.
    """
    if use.id != "manager" or not restricted_sessions_possible():
        return None
    if _runtime_supports_platform_tools(profile):
        return None
    return Incompatibility.RESTRICTED_SESSIONS_UNSUPPORTED


_WARNING_MESSAGE = (
    "Restricted sessions (routed chats and isolated group turns) can occur now, but this Agent Profile's "
    "runtime does not declare the platform-tools launch mode, so those sessions refuse to start."
)
_WARNING_FIXES = (
    "Set the bot's operator id in Settings → Channels (My ID): your own group messages then run in a "
    "full-capability session, while other senders still need the mode below.",
    "Choose an Agent Profile whose runtime declares the platform-tools launch mode.",
)


def restricted_session_warning(profile: AgentProfile) -> dict[str, Any] | None:
    """The typed save-time warning for a Manager profile, or None. A warning never refuses or changes the save."""
    if not restricted_sessions_possible() or _runtime_supports_platform_tools(profile):
        return None
    return {"reason": Incompatibility.RESTRICTED_SESSIONS_UNSUPPORTED.value,
            "message": _WARNING_MESSAGE, "fixes": [*_WARNING_FIXES]}


async def manager_restricted_session_warning() -> dict[str, Any] | None:
    """The warning against the default Manager's profile as it resolves now (read-only, static settings load)."""
    from .agent_settings import AgentType, load_agent_settings

    settings = await load_agent_settings(
        AgentType.MANAGER, manager_session=False, manager_id="manager", wait=False, static=True)
    return restricted_session_warning(settings.profile)


_UNREADABLE_ENGINE_OPTIONS = "the stored engine options cannot be read"


def _engine_options_view(profile: AgentProfile) -> dict[str, Any] | None:
    """Read-only engine options when a profile carries DSH plugins or an unreadable stored value."""
    options = getattr(profile, "engine_options", None)
    if not options:
        return None
    if options.dsh_plugins:
        return {"dsh_plugins": [ref.view() for ref in options.dsh_plugins]}
    if options.unreadable is not None:
        return {"dsh_plugins": [], "unreadable": _UNREADABLE_ENGINE_OPTIONS}
    return None


def _profile_view(settings: AgentSettings) -> dict[str, Any]:
    profile = settings.profile
    model = profile.model
    view: dict[str, Any] = {
        "profile_id": profile.id,
        "name": profile.name,
        "runtime": profile.runtime.name,
        "model": model if isinstance(model, str) else str(model),
        "effort": profile.effort,
    }
    if (options := _engine_options_view(profile)) is not None:
        view["engine_options"] = options
    return view


def _identity(settings: AgentSettings) -> tuple[Any, ...]:
    view = _profile_view(settings)
    return (view["name"], view["runtime"], view["model"], view["effort"])


def _global_layer(settings: AgentSettings) -> str | None:
    if settings.profile_source in (Layer.BUILTIN, Layer.SYSTEM, Layer.ROLE):
        return settings.profile_source.value
    return None


def _settings_problem(settings: AgentSettings) -> str | None:
    return settings.profile_error or settings.error


def _launch_stop(use: ModelUse, settings: AgentSettings) -> str | None:
    """Preflight the profile for ``use`` and return a refusal without starting a run, or None.

    Processor runs and the leads check share ``unrecorded_run_problem`` with ``processor._run_once`` (the leads
    check launches through ``processor.run``). Spawned roles and explorer share it with ``spawn._problem``.
    Consult refuses only a missing full price, through ``price_blocks_cap``, the predicate consult itself uses.
    The list has no caller budget, so a processor cap is named without a number. Login, a runtime on this
    machine, a role turned off, and coco's consult refusal are not these checks.
    """
    from .llmrec.gateway import price_blocks_cap, unrecorded_run_problem
    from .processor import _named

    if use.role in (AgentType.PROCESSOR, AgentType.LEADS_CHECK):
        return unrecorded_run_problem(
            Launch(settings, role=use.role, use_id=use.id), subject=_named(use.role), cap_clause="the run's cap cannot hold")
    if use.role in SPAWN_ROLES or use.role is AgentType.EXPLORER:
        return unrecorded_run_problem(
            Launch(settings, role=use.role, use_id=use.id), subject="a spawned run", cap_clause="no spend cap can hold")
    if use.id == "consult" and price_blocks_cap(settings.profile):
        return ("its model has no full price with its provider, so room_consult_budget_usd cannot hold")
    return None


def _incompatibility_problem(use: ModelUse, settings: AgentSettings, *,
                            present: frozenset[str] | None = None) -> str | None:
    reasons = incompatibilities(use, settings.profile, present=present)
    if not reasons:
        return None
    return "the profile is incompatible with this use: " + ", ".join(reason.value for reason in reasons)


def _key_problem(present: frozenset[str] | None, *loaded: AgentSettings) -> str | None:
    """``api_key_missing`` when a loaded profile's provider has no stored key. None when presence was not loaded."""
    from .agent_settings import api_key_missing

    if present is None:
        return None
    for settings in loaded:
        if api_key_missing(settings.profile, present):
            return Incompatibility.API_KEY_MISSING.value
    return None


def _stated_problem(use: ModelUse, *loaded: AgentSettings,
                    present: frozenset[str] | None = None) -> str | None:
    """Why ``use`` cannot run. Settings errors, then a missing key, then the launch refusal, then a code."""
    for settings in loaded:
        if found := _settings_problem(settings):
            return found
    if found := _key_problem(present, *loaded):
        return found
    if found := _launch_stop(use, loaded[0]):
        return found
    return _incompatibility_problem(use, loaded[0], present=present)


def _catalog_background_model(profile: AgentProfile) -> str:
    """The runtime side-request model bound to ``profile``'s catalog row, or ``profile.model`` when unset."""
    if isinstance(profile, ResolvedAgentProfile) and profile.resolved_model.model.background_model:
        return profile.resolved_model.model.background_model
    entry = profile.provider.catalog_model(profile.model)
    if entry is not None and entry.background_model:
        return entry.background_model
    return profile.model if isinstance(profile.model, str) else str(profile.model)


def _effective(use: ModelUse, settings: Mapping[AgentType, AgentSettings], *,
               present: frozenset[str] | None = None,
               ) -> tuple[dict[str, Any] | None, str | None, str | None]:
    if use.follows is Follows.SEAT:
        worker = settings[AgentType.WORKER]
        reviewer = settings[AgentType.REVIEWER]
        if _identity(worker) != _identity(reviewer):
            return None, None, None
        layer = _global_layer(worker) if worker.profile_source == reviewer.profile_source else None
        problem = _stated_problem(use, worker, reviewer, present=present)
        return _profile_view(worker), layer, problem
    if use.follows is Follows.ACTIVE_PROFILE_CATALOG:
        chosen = settings[use.role]
        view = {**_profile_view(chosen), "model": _catalog_background_model(chosen.profile)}
        problem = _stated_problem(use, chosen, present=present)
        return view, _global_layer(chosen), problem
    chosen = settings[use.role]
    problem = _stated_problem(use, chosen, present=present)
    return _profile_view(chosen), _global_layer(chosen), problem


def _compatible(use: ModelUse, catalog: Sequence[tuple[str, str, AgentProfile | None]], *,
                present: frozenset[str] | None = None) -> list[dict[str, Any]]:
    rows = []
    for profile_id, name, profile in catalog:
        if profile is None:
            reasons = (Incompatibility.BINDING_INVALID,)
        else:
            reasons = selection_incompatibilities(use, profile, present=present)
        rows.append({
            "profile_id": profile_id,
            "name": name,
            "compatible": not reasons,
            "reasons": [reason.value for reason in reasons],
        })
    rows.sort(key=lambda row: (row["name"], row["profile_id"]))
    return rows


# A role's max_turns below this, on a runtime that limits model requests with it, is flagged: it was likely set as a
# Claude Code turn limit and now stops a DSH, Pi or API turn after that few model requests.
SMALL_MAX_TURNS = 100
_REQUEST_LIMITED_ROLES = frozenset({AgentType.MANAGER, AgentType.PLANNER, AgentType.WORKER, AgentType.REVIEWER})


def request_limit_notes(use: ModelUse, settings: AgentSettings | None, max_turns: int | None) -> list[str]:
    """What an operator should know about the role's ``max_turns`` on this use's runtime: a small value is also its
    per-turn model-request limit on a runtime that applies it (``turn_request_cap``). Empty otherwise."""
    if (settings is None or not max_turns or not 0 < max_turns < SMALL_MAX_TURNS or use.follows is not None
            or use.role not in _REQUEST_LIMITED_ROLES):
        return []
    from .runtimes import ADAPTERS

    adapter = ADAPTERS.get(settings.profile.runtime.type)
    if adapter is None or not adapter.caps_turn_requests:
        return []
    return [f"max_turns is {max_turns} for the {use.role.value} role: on {adapter.label} it limits the model "
            f"requests of one turn (or one-shot run) to {max_turns}, and a turn that reaches it stops. Raise it, or "
            "set 0 for the default of 10000."]


def _fallback_view(use: ModelUse, settings: Mapping[AgentType, AgentSettings],
                   catalog: Sequence[tuple[str, str, AgentProfile | None]]) -> dict[str, Any] | None:
    """The fallback chain a launch of ``use`` walks, or None for a use whose launch has no fallback.

    The chain starts at the profile the use resolves to and follows ``fallback_profile_id`` the way
    ``fallback_settings`` does (at most three hops, never back to a profile already in the chain). Each step
    names its runtime; ``code`` is ``cross_runtime_fallback`` when a step changes the runtime.
    """
    from . import fallback_policy

    if use.id not in fallback_policy.FALLBACK_USES:
        return None
    profiles = {profile_id: profile for profile_id, _name, profile in catalog if profile is not None}
    return fallback_policy.describe(settings[use.role].profile, profiles)


def assemble_use(
    use: ModelUse, settings: Mapping[AgentType, AgentSettings],
    catalog: Sequence[tuple[str, str, AgentProfile | None]], overrides: Sequence[StoredOverride],
    *, present: frozenset[str] | None = None, max_turns: Mapping[AgentType, int] | None = None,
    override_profile_id: str | None = None,
) -> dict[str, Any]:
    """One use as ``model_uses.list`` returns it, from settings already loaded.

    ``present`` is the set of provider ids that have a stored key. None skips that check.
    """
    if override_profile_id is None:
        profile, layer, problem = _effective(use, settings, present=present)
    else:
        selected = next((profile for pid, _, profile in catalog if pid == override_profile_id), None)
        profile, layer = None, None
        if selected is None:
            problem = Incompatibility.BINDING_INVALID.value
        else:
            profile = _profile_view(AgentSettings(profile=selected))
            reasons = selection_incompatibilities(use, selected, present=present)
            problem = ", ".join(reason.value for reason in reasons) or None
    requires = sorted(item.value for item in use.requires)
    if override_profile_id is not None and use.id in SIDE_RUN_USES:
        requires = sorted({*requires, Requirement.READ_ONLY_ENFORCED.value})
    notices: list[dict[str, Any]] = []
    if Requirement.CLAUDE_CODE_SANDBOX in use.requires:
        from . import chat_settings, task_manager_runtime

        # The sandbox is a requirement of the use only while ``task_manager_direct_sandbox`` is required; without
        # it a runtime that has none is marked with a factual notice instead.
        if chat_settings.task_manager_direct_sandbox() != "required":
            requires.remove(Requirement.CLAUDE_CODE_SANDBOX.value)
        if (notice := task_manager_runtime.notice(settings[use.role].profile.runtime.type)) is not None:
            notices.append(notice)
    # The Manager entry only needs platform tools while a session outside main can actually be started.
    restricted_reason: Incompatibility | None = None
    if use.id == "manager":
        restricted_reason = restricted_session_reason(use, settings[use.role].profile)
        if restricted_reason is not None:
            requires = sorted([*requires, Requirement.PLATFORM_TOOLS.value])
            code = restricted_reason.value
            if problem is None:
                problem = f"the profile is incompatible with this use: {code}"
            elif code not in problem:
                problem = f"{problem}, {code}"
    return {
        "id": use.id,
        "role": use.role.value,
        "group": use.group.value,
        "purpose": use.purpose,
        "layers": [item.value for item in use.layers],
        "requires": requires,
        "follows": None if use.follows is None else use.follows.value,
        "setting_scope": use.setting_scope.value,
        "edit_reason": use.edit_reason.value if use.edit_reason is not None else None,
        "override_profile_id": override_profile_id,
        "requires_source_binding": use is CONSULT,
        "side_effects": sorted(item.value for item in use.side_effects),
        "no_default": use.no_default,
        "profile": profile,
        "layer": layer,
        "problem": problem,
        "notes": request_limit_notes(use, settings.get(use.role), (max_turns or {}).get(use.role)),
        "fallback": _fallback_view(use, settings, catalog),
        "compatible_profiles": _compatible(use, catalog, present=present),
        "overrides": count_overrides(counted_roles(use), overrides),
        **({"warnings": notices} if notices else {}),
    }


def _parse_profile(row: Mapping[str, Any]) -> AgentProfile | None:
    try:
        return ResolvedAgentProfile.from_row(row)
    except (KeyError, TypeError, ValueError, AttributeError, RegistryError):
        try:
            return AgentProfile.from_row(row)
        except (KeyError, TypeError, ValueError, AttributeError, RegistryError):
            return None


async def _catalog() -> tuple[tuple[str, str, AgentProfile | None], ...]:
    from ..db import profile_registry as db

    found = []
    for row in await db.list_profiles():
        profile = _parse_profile(row)
        if profile is None:
            found.append((str(row.get("id") or ""), str(row.get("name") or ""), None))
        else:
            found.append((profile.id, profile.name, profile))
    return tuple(found)


async def _stored_overrides(*, pool=None) -> tuple[StoredOverride, ...]:
    """Stored selections, including planner choices a project's allow-list would drop at launch."""
    from ..db.connection import get_pool

    pool = pool or get_pool()
    rows: list[StoredOverride] = []
    for record in await pool.fetch(
            "SELECT scope, role, project_id FROM agent_setting_layers "
            "WHERE scope IN ('project', 'role_project') AND profile_id IS NOT NULL"):
        rows.append(StoredOverride(Layer(record["scope"]), record["role"], record["project_id"]))
    for record in await pool.fetch("SELECT role, task_id FROM task_profile_overrides"):
        rows.append(StoredOverride(Layer.TASK, record["role"], record["task_id"]))
    for record in await pool.fetch("SELECT role, task_id, step_id FROM task_planner_profiles"):
        layer = Layer.PLANNER_TASK if record["step_id"] is None else Layer.PLANNER_STEP
        rows.append(StoredOverride(layer, record["role"], record["task_id"]))
    for record in await pool.fetch("SELECT task_id, kind FROM task_roles WHERE profile_id IS NOT NULL"):
        role = "worker" if record["kind"] == "work" else "reviewer"
        rows.append(StoredOverride(Layer.TASK_ROLE, role, record["task_id"]))
    for record in await pool.fetch("SELECT schedule_id, role FROM schedule_profile_overrides"):
        rows.append(StoredOverride(Layer.SCHEDULE, record["role"], record["schedule_id"]))
    for record in await pool.fetch(
            "SELECT id FROM managers WHERE profile_id IS NOT NULL AND id <> 'manager'"):
        rows.append(StoredOverride(Layer.MANAGER, AgentType.MANAGER.value, record["id"]))
    for record in await pool.fetch(
            "SELECT agent_id FROM agent_sessions WHERE selected_profile_id IS NOT NULL"):
        rows.append(StoredOverride(Layer.SESSION, AgentType.MANAGER.value, record["agent_id"]))
    for record in await pool.fetch(
            "SELECT id FROM tasks WHERE advisor_profile_state IN ('planner', 'user') AND advisor_profile_id IS NOT NULL"):
        rows.append(StoredOverride(Layer.TASK, AgentType.ADVISOR.value, record["id"]))
    for record in await pool.fetch(
            "SELECT id FROM tasks WHERE advice_check_profile_id IS NOT NULL"):
        rows.append(StoredOverride(Layer.TASK, AgentType.ADVICE_CHECK.value, record["id"]))
    for record in await pool.fetch(
            "SELECT id FROM projects WHERE advisor_default_profile_id IS NOT NULL"):
        rows.append(StoredOverride(Layer.ROLE_PROJECT, AgentType.ADVISOR.value, record["id"]))
    return tuple(rows)


async def list_uses() -> dict[str, Any]:
    """Every registered use with the global profile that applies now. Read only.

    The settings load is static: ``profile_problem`` only. The list then calls ``api_keys_set`` (presence, not
    the key), ``unrecorded_run_problem`` and ``price_blocks_cap``. It does not start a login check or read a key.
    """
    from ..db import model_use_profiles, profile_registry as db

    loaded: dict[AgentType, AgentSettings] = {}
    for role in dict.fromkeys(use.role for use in REGISTRY):
        loaded[role] = await load_agent_settings(
            role, manager_session=False, manager_id="manager", wait=False, static=True)
    pins = await model_use_profiles.selections()
    catalog = await _catalog()
    overrides = await _stored_overrides()
    present = await db.api_keys_set()
    max_turns = await _stored_max_turns()
    from . import fallback_policy

    return {"uses": [assemble_use(use, loaded, catalog, overrides, present=present, max_turns=max_turns,
                                  override_profile_id=pins.get(use.id) if use.independent else None)
                     for use in REGISTRY],
            "cross_runtime_fallback": (await fallback_policy.load()).value}


async def _stored_max_turns() -> dict[AgentType, int]:
    """Each limited role's stored ``max_turns`` (0: not set); empty when the roles cannot be read."""
    from ..db import role_configs

    try:
        return {AgentType(row["role"]): int(row["max_turns"] or 0) for row in await role_configs.list_configs()
                if row["role"] in {role.value for role in _REQUEST_LIMITED_ROLES}}
    except Exception:
        return {}
