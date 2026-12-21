"""Runtimes, LLM providers and Agent Profiles: what they are, how they are checked, and their API (RFC decision 10).

A ``ProviderSpec`` is an account: its typed vendor, authentication, environment
and concurrency limit. ``Endpoint`` holds one account/protocol URL; ``ModelSpec``
holds an immutable provider/name/protocol identity and its model settings.
``ResolvedModel`` joins that model to its exact endpoint and account and checks
runtime compatibility. ``AgentProfile`` references a model id and runtime,
with effort, agent teams, web search and custom prompt as runtime options.

Registry reads and account/profile writes use the normalized account,
endpoint and model tables. ``ResolvedAgentProfile`` snapshots that explicit
binding for a launch; adapters receive a ``LegacyProviderSpec`` projection
containing only its endpoint and model. ``CatalogModel`` also adapts saved model settings for the existing cost calculation. API keys
remain separate from stored account metadata and are omitted from reprs.

The built-ins exist on every installation and are read-only: the
``claude-code`` runtime (the server's configured ``claude``), the
``claude-subscription`` provider (Claude Code's own login), the
``codex-login`` provider (Codex's own ChatGPT login, ``runtimes.codex_login``:
its view carries the login's state and the models to suggest), the
``grok-login`` provider (Grok's own login, ``runtimes.grok_login``, likewise)
and the ``claude-code/opus`` profile, which every role runs when no layer
selects another (``BUILTIN_PROFILE``). A runtime of another type is built in
too once ``looper serve`` finds its executable on PATH
(``register_found_runtimes``), or Re-detect does (``probe_runtime``):
``codex`` for Codex, ``omp`` for OMP, ``grok`` for Grok.

A legacy profile is checked when it is created or changed, and again when a provider
it uses changes (``check_pairing``):

- its runtime's type is one this version can run;
- the runtime speaks a protocol the provider serves;
- an OAuth provider pairs only with runtimes of the type whose login it is;
- the runtime can be started with that kind of provider now
  (``RuntimeAdapter.auth_kinds``);
- the model is one the provider lists, when it lists any;
- agent teams are on only with a Claude Code runtime (``check_agent_teams``);

Where a profile is selected (a layer, or a task's choice for one of its roles),
its runtime must have what each of those roles needs (``check_roles``,
``runtimes.ROLE_CAPABILITIES``): a resident session and resume for the
Manager and the Planner, a run for the Workers and Reviewers. An adapter may
further restrict its roles; a profile that cannot run a role is refused with the reason.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import MISSING, dataclass, field, fields, replace
from types import MappingProxyType
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from . import runtimes
from .model_names import parse_model_name
from . import engine_options
from .engine_options import NONE as NO_ENGINE_OPTIONS, EngineOptions, PluginRefusal
from .runtimes import (ApiFamily, ApiProtocol, AuthKind, Capability, Launcher, ModelPath, RuntimeUnsupported,
                       VendorType, model_path)

NAME_MAX_CHARS = 240
EXECUTABLE_MAX_CHARS = 1_000
BASE_URL_MAX_CHARS = 2_000
API_KEY_MAX_CHARS = 4_000
MODELS_MAX = 100
PRICE_MAX_USD = 10_000
PRICE_FIELDS = ("input_usd_per_mtok", "output_usd_per_mtok", "cache_read_usd_per_mtok", "cache_write_usd_per_mtok")
MODEL_FIELDS = ("name", "context_window", *PRICE_FIELDS, "efforts", "background_model", "chat_dialect")
CONTEXT_WINDOW_MAX = 100_000_000
EFFORTS_MAX = 10
CONCURRENCY_MAX = 1_000
# What the API shows, and takes back unchanged, in place of a stored API key.
SECRET_MASK = "***"


class RegistryError(ValueError):
    """A request the registry refuses (answered with 400)."""

    def __init__(self, message: str, *, field: str | None = None, code: str | None = None) -> None:
        super().__init__(message)
        self.field = field
        self.code = code  # a typed refusal's reason (``engine_options.PluginRefusal``), else None


class RegistryNotFound(LookupError):
    """No such runtime, provider or Agent Profile (404)."""


class RegistryConflict(Exception):
    """A name in use, or a row still referred to (409)."""


# --- What an Agent Profile is made of ---


@dataclass(frozen=True)
class RuntimeSpec:
    id: str
    name: str
    type: str
    executable: str = ""  # '' = the type's default (for Claude Code, the server's configured claude)
    capabilities: frozenset[Capability] = frozenset()
    launcher: Launcher = Launcher.NATIVE
    version: str | None = None


@dataclass(frozen=True)
class CatalogModel:
    """One model of a provider's catalog; every field but the name None when unknown. The background model is
    the one a runtime's side requests (titles, summaries, quick subagents) use with this model; None: the model
    itself."""

    name: str
    context_window: int | None = None
    input_usd_per_mtok: float | None = None
    output_usd_per_mtok: float | None = None
    cache_read_usd_per_mtok: float | None = None
    cache_write_usd_per_mtok: float | None = None
    efforts: tuple[str, ...] | None = None
    background_model: str | None = None
    chat_dialect: str | None = None

    @classmethod
    def from_entry(cls, entry: Mapping[str, Any]) -> CatalogModel:
        """A stored catalog entry (``_models``), as read back."""
        known = {item.name for item in fields(cls)}
        values = {name: entry.get(name) for name in known if entry.get(name) is not None}
        if values.get("efforts") is not None:
            values["efforts"] = tuple(values["efforts"])
        return cls(**{"name": str(entry.get("name")), **{k: v for k, v in values.items() if k != "name"}})


@dataclass(frozen=True)
class LegacyProviderSpec:
    """The runtime adapter projection of an explicitly resolved provider and model."""

    id: str
    name: str
    auth: AuthKind
    protocols: frozenset[ApiProtocol]
    oauth_runtime_type: str | None = None
    base_url: str = ""
    catalog: tuple[CatalogModel, ...] = ()  # the models it lists; () = any
    env: tuple[tuple[str, str], ...] = ()  # its own environment variables, for the runs that use it
    # Its API key: set only on the launch path (agent_settings.load_agent_settings), for the runtime's binding.
    # Never shown: not in the repr, not compared, never in a record, a view or an export.
    api_key: str | None = field(default=None, repr=False, compare=False)

    @property
    def models(self) -> tuple[str, ...]:
        """The names of the models it lists; () = any."""
        return tuple(model.name for model in self.catalog)

    def catalog_model(self, name: str) -> CatalogModel | None:
        return next((model for model in self.catalog if model.name == name), None)


@dataclass(frozen=True)
class LegacyAgentProfile:
    """The resolved runtime projection used by bindings, accounting and warnings."""

    id: str
    name: str
    runtime: RuntimeSpec
    provider: LegacyProviderSpec
    model: str
    effort: str | None = None  # its default effort
    agent_teams: bool = False  # Claude Code's agent teams in its runs (runtimes.claude_code)
    custom_prompt: str = ""
    engine_options: EngineOptions = field(default=NO_ENGINE_OPTIONS, kw_only=True)  # a built-in has none

    def record(self) -> dict[str, Any]:
        """Its entry in a run's record: what it is made of, by id and name."""
        return {
            "id": self.id, "name": self.name, "model": self.model, "custom_prompt": self.custom_prompt,
            "runtime": {"id": self.runtime.id, "name": self.runtime.name, "type": self.runtime.type},
            "provider": {"id": self.provider.id, "name": self.provider.name, "auth": self.provider.auth.value},
        }


def _catalog(raw: Any) -> tuple[CatalogModel, ...]:
    return tuple(CatalogModel.from_entry(m) for m in raw or () if isinstance(m, Mapping))


def _env(raw: Any) -> tuple[tuple[str, str], ...]:
    return tuple((str(e["key"]), str(e["value"])) for e in raw or () if isinstance(e, Mapping))


BUILTIN_RUNTIME = RuntimeSpec("rt-claude-code", "claude-code", "claude-code", "", runtimes.CLAUDE_CODE.capabilities)
BUILTIN_PROVIDER = LegacyProviderSpec("prov-claude-subscription", "claude-subscription", AuthKind.OAUTH,
                                frozenset({ApiProtocol.ANTHROPIC_MESSAGES}), "claude-code")
BUILTIN_PROFILE = LegacyAgentProfile("agent-claude-code-opus", "claude-code/opus", BUILTIN_RUNTIME, BUILTIN_PROVIDER,
                               "opus", agent_teams=True)
# The built-in Agent Profile of each role whose runs another run starts (the advisor RFC, section 8), seeded with the
# schema (seeds.sql) like BUILTIN_PROFILE, which every other role runs when no layer chooses one; Settings → Roles
# changes it. The advisor's names its model in full, never the alias: an alias maps to another model with another
# provider, or in another release.
BUILTIN_ROLE_PROFILES: Mapping[str, LegacyAgentProfile] = MappingProxyType({
    "task_manager": LegacyAgentProfile("agent-claude-code-sonnet-5-5", "claude-code/sonnet-5-5", BUILTIN_RUNTIME,
                                       BUILTIN_PROVIDER, "claude-sonnet-5-5"),
    "advisor": LegacyAgentProfile("agent-claude-code-fable-5-2", "claude-code/fable-5-2", BUILTIN_RUNTIME,
                                  BUILTIN_PROVIDER, "claude-fable-5-2", effort="high"),
    "advice_check": LegacyAgentProfile("agent-claude-code-sonnet-5-5", "claude-code/sonnet-5-5", BUILTIN_RUNTIME,
                                       BUILTIN_PROVIDER, "claude-sonnet-5-5"),
    # The second model that checks what an extraction found (message-leads-intents RFC, section 10.1): another model
    # than the extraction's, the cheapest that met the targets on the checker eval.
    "leads_check": LegacyAgentProfile("agent-claude-code-haiku-5-5", "claude-code/haiku-5-5", BUILTIN_RUNTIME,
                                      BUILTIN_PROVIDER, "claude-haiku-5-5"),
    "memory_draft": LegacyAgentProfile("agent-claude-code-sonnet-5-5", "claude-code/sonnet-5-5", BUILTIN_RUNTIME,
                                       BUILTIN_PROVIDER, "claude-sonnet-5-5"),
    "memory_retro": LegacyAgentProfile("agent-claude-code-sonnet-5-5", "claude-code/sonnet-5-5", BUILTIN_RUNTIME,
                                       BUILTIN_PROVIDER, "claude-sonnet-5-5"),
    "explorer": LegacyAgentProfile("agent-claude-code-sonnet-5-5", "claude-code/sonnet-5-5", BUILTIN_RUNTIME,
                                   BUILTIN_PROVIDER, "claude-sonnet-5-5"),
    "outbound_check": LegacyAgentProfile("agent-claude-code-sonnet-5-5", "claude-code/sonnet-5-5", BUILTIN_RUNTIME,
                                         BUILTIN_PROVIDER, "claude-sonnet-5-5"),
    "chat_router": LegacyAgentProfile("agent-claude-code-haiku-5-5", "claude-code/haiku-5-5", BUILTIN_RUNTIME,
                                      BUILTIN_PROVIDER, "claude-haiku-5-5"),
})


def builtin_profile(role: str | None) -> LegacyAgentProfile:
    """The Agent Profile ``role`` runs when no layer chooses one."""
    return BUILTIN_ROLE_PROFILES.get(role or "", BUILTIN_PROFILE)


# The normalized declarations keep account metadata, endpoint identity and model settings separate.


def _entry_values(cls: type, entry: Mapping[str, Any]) -> dict[str, Any]:
    values = _fields(dict(entry) if isinstance(entry, Mapping) else entry,
                     (item.name for item in fields(cls)))
    for item in fields(cls):
        if item.default is MISSING and item.default_factory is MISSING and item.name not in values:
            raise RegistryError(f"missing required field {item.name!r}")
    return values


def _typed_enum(enum: type, raw: Any, what: str) -> Any:
    try:
        return enum(raw)
    except (ValueError, TypeError):
        raise RegistryError(f"{what} must be one of {', '.join(value.value for value in enum)}") from None


@dataclass(frozen=True)
class ProviderSpec:
    """One account. Endpoints and models have their own identities and lifetimes."""

    id: str
    name: str
    vendor_type: VendorType
    auth: AuthKind
    oauth_runtime_type: str | None = None
    env: tuple[tuple[str, str], ...] = ()
    max_concurrency: int | None = None
    api_key: str | None = field(default=None, repr=False, compare=False)
    builtin: bool = False
    enabled: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise RegistryError("enabled must be true or false")
        vendor = _typed_enum(VendorType, self.vendor_type, "vendor_type")
        auth = _typed_enum(AuthKind, self.auth, "auth")
        if auth is not vendor.auth_kind or self.oauth_runtime_type != vendor.oauth_runtime_type:
            raise RegistryError("auth and oauth_runtime_type must match vendor_type")
        if auth is AuthKind.OAUTH and self.api_key is not None:
            raise RegistryError("a login provider cannot store an API key")
        object.__setattr__(self, "vendor_type", vendor)
        object.__setattr__(self, "auth", auth)
        object.__setattr__(self, "name", entry_name(self.name, "provider"))
        object.__setattr__(self, "max_concurrency", _max_concurrency(self.max_concurrency))
        if self.api_key is not None:
            object.__setattr__(self, "api_key", _api_key(self.api_key))
        if not isinstance(self.env, (tuple, list)) or any(
                not isinstance(entry, (tuple, list)) or len(entry) != 2 for entry in self.env):
            raise RegistryError("env must contain key/value pairs")
        env = _provider_env([{"key": key, "value": value} for key, value in self.env])
        object.__setattr__(self, "env", _env(env))

    @classmethod
    def from_entry(cls, entry: Mapping[str, Any]) -> ProviderSpec:
        values = _entry_values(cls, entry)
        if "env" in values:
            values = {**values, "env": _env(_provider_env(values["env"]))}
        return cls(**values)

    def updated(self, **changes: Any) -> ProviderSpec:
        _fields(changes, ("name", "env", "max_concurrency", "api_key"))
        return replace(self, **changes)


@dataclass(frozen=True)
class Endpoint:
    """One provider's URL for exactly one API. An empty URL needs account context."""

    provider_id: str
    protocol: ApiProtocol
    base_url: str
    use_runtime_default: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "protocol", _typed_enum(ApiProtocol, self.protocol, "protocol"))
        if not isinstance(self.base_url, str):
            raise RegistryError("base_url must be a string")
        object.__setattr__(self, "base_url", _base_url(self.base_url))
        if not isinstance(self.use_runtime_default, bool) or self.use_runtime_default and self.base_url:
            raise RegistryError("use_runtime_default must be boolean and requires an empty base_url")

    @classmethod
    def from_entry(cls, entry: Mapping[str, Any]) -> Endpoint:
        return cls(**_entry_values(cls, entry))

    def check_provider(self, provider: ProviderSpec) -> None:
        if self.provider_id != provider.id:
            raise RegistryError("endpoint and provider must belong to the same account")
        if provider.auth is AuthKind.OAUTH:
            if self.protocol is not provider.vendor_type.login_protocol or self.base_url or self.use_runtime_default:
                raise RegistryError("a login endpoint must use its runtime's protocol and CLI-managed URL")
        elif not self.base_url and not self.use_runtime_default:
            raise RegistryError("an API-key endpoint needs an explicit base_url")


@dataclass(frozen=True)
class ModelSpec:
    """A single, exact callable model; the provider/name/protocol identity is immutable."""

    id: str
    provider_id: str
    name: str
    protocol: ApiProtocol
    context_window: int | None = None
    input_usd_per_mtok: float | None = None
    output_usd_per_mtok: float | None = None
    cache_read_usd_per_mtok: float | None = None
    cache_write_usd_per_mtok: float | None = None
    efforts: tuple[str, ...] | None = None
    background_model: str | None = None
    chat_dialect: str | None = None
    catalog_order: int = 0
    builtin: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "protocol", _typed_enum(ApiProtocol, self.protocol, "protocol"))
        if self.chat_dialect is not None and self.protocol is not ApiProtocol.OPENAI_CHAT:
            raise RegistryError("chat_dialect applies only to openai-chat models")
        values = {name: getattr(self, name) for name in MODEL_FIELDS}
        if isinstance(values["efforts"], tuple):
            values["efforts"] = list(values["efforts"])
        checked = _models([values])[0]
        for name, value in checked.items():
            object.__setattr__(self, name, tuple(value) if name == "efforts" and value is not None else value)
        if isinstance(self.catalog_order, bool) or not isinstance(self.catalog_order, int) or self.catalog_order < 0:
            raise RegistryError("catalog_order must be a non-negative integer")

    @classmethod
    def from_entry(cls, entry: Mapping[str, Any]) -> ModelSpec:
        return cls(**_entry_values(cls, entry))

    def updated(self, **changes: Any) -> ModelSpec:
        _fields(changes, (*MODEL_FIELDS[1:], "catalog_order"))
        return replace(self, **changes)


@dataclass(frozen=True)
class ResolvedModel:
    """A model joined to its own account and exact protocol endpoint, without fallback."""

    model: ModelSpec
    provider: ProviderSpec
    endpoint: Endpoint

    def __post_init__(self) -> None:
        if self.model.provider_id != self.provider.id or self.model.protocol is not self.endpoint.protocol:
            raise RegistryError("model, provider and endpoint references must match")
        self.endpoint.check_provider(self.provider)

    def check_runtime(self, runtime: RuntimeSpec, effort: str | None = None) -> None:
        adapter = _runtime_type(runtime.type)
        path = model_path(adapter, self.model.protocol)
        if path is None:
            raise RegistryError(f"runtime speaks {_listed(adapter.protocols)} and does not support the model's "
                                f"exact protocol {self.model.protocol.value}; local gateway protocols: "
                                f"{_listed(adapter.translated_protocols) or 'none'}")
        if path is ModelPath.TRANSLATED:
            _check_translated_pairing(runtime, self.provider.auth, self.provider.name, adapter)
        if self.provider.auth is AuthKind.OAUTH and self.provider.oauth_runtime_type != runtime.type:
            raise RegistryError("a login provider can only use its own runtime")
        if self.provider.auth not in adapter.auth_kinds_for(runtime.launcher):
            if runtime.launcher is Launcher.TTADK:
                raise RegistryError(_ttadk_pairing_problem(runtime, self.provider.name, adapter))
            raise RegistryError("runtime does not support the provider's auth kind")
        try:
            adapter.check_pairing(self.binding_provider(), self.model.name, effort,
                                  executable=runtime.executable, launcher=runtime.launcher)
        except RuntimeUnsupported as exc:
            raise RegistryError(str(exc), field=exc.field) from None

    def binding_provider(self) -> LegacyProviderSpec:
        """The adapter input: exactly this endpoint and model, never an account catalog."""
        model = CatalogModel(**{name: getattr(self.model, name) for name in MODEL_FIELDS})
        return LegacyProviderSpec(
            self.provider.id, self.provider.name, self.provider.auth, frozenset({self.model.protocol}),
            self.provider.oauth_runtime_type, self.endpoint.base_url, (model,), self.provider.env,
            self.provider.api_key,
        )

    async def check_available_runtime(self, runtime: RuntimeSpec, effort: str | None = None) -> None:
        """Save-time pairing check; reads use only the structural ``check_runtime`` rules."""
        self.check_runtime(runtime, effort)
        if runtime.type == "acp":
            await check_acp_pairing(runtime, self.binding_provider(), self.model.name, effort)
        if runtime.type == "coco":
            from .runtimes.coco import model_problem, native_executable

            problem = await asyncio.to_thread(model_problem, self.model.name,
                                             native_executable(runtime.executable, runtime.launcher))
            if problem:
                raise RegistryError(problem, field="model")


@dataclass(frozen=True)
class AgentProfile:
    """A runtime and model reference, its runtime options and optional fallback."""

    id: str
    name: str
    runtime: RuntimeSpec
    model_id: str
    effort: str | None = None
    agent_teams: bool = False
    custom_prompt: str = ""
    fallback_profile_id: str | None = None
    web_search: bool = field(default=True, kw_only=True)
    engine_options: EngineOptions = field(default=NO_ENGINE_OPTIONS, kw_only=True)

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", entry_name(self.name, "Agent Profile"))
        if not isinstance(self.model_id, str) or not self.model_id or _CONTROL.search(self.model_id):
            raise RegistryError("an Agent Profile needs a model_id")
        object.__setattr__(self, "effort", _effort(self.effort, self.runtime))
        if self.fallback_profile_id is not None and (not isinstance(self.fallback_profile_id, str)
                or not self.fallback_profile_id or _CONTROL.search(self.fallback_profile_id)):
            raise RegistryError("fallback_profile_id must be a registered profile id or null")
        _agent_teams(self.agent_teams)
        check_agent_teams(self.runtime, self.agent_teams)
        check_web_search(self.runtime, self.web_search)
        object.__setattr__(self, "custom_prompt", _custom_prompt(self.custom_prompt))

    @classmethod
    def from_entry(cls, entry: Mapping[str, Any]) -> AgentProfile:
        return cls(**_entry_values(cls, entry))

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> AgentProfile:
        known = {c.value for c in Capability}
        runtime = RuntimeSpec(row["runtime_id"], row["runtime_name"], row["runtime_type"],
                              row.get("runtime_executable") or "",
                              frozenset(Capability(c) for c in row.get("runtime_capabilities") or () if c in known),
                              Launcher(row.get("runtime_launcher") or "native"), row.get("runtime_version"))
        return cls(row["id"], row["name"], runtime, row.get("model_id"), row.get("effort"),
                   row.get("agent_teams", False), row.get("custom_prompt", ""), row.get("fallback_profile_id"),
                   web_search=row.get("web_search", True),
                   # A row without the field (an old one) has no options; a damaged one reads as unreadable.
                   engine_options=EngineOptions.stored(row.get("engine_options")))

    def record(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "model_id": self.model_id, "custom_prompt": self.custom_prompt,
                "runtime": {"id": self.runtime.id, "name": self.runtime.name, "type": self.runtime.type,
                            **({"launcher": self.runtime.launcher.value}
                               if self.runtime.launcher is Launcher.TTADK else {})}}


@dataclass(frozen=True, kw_only=True)
class ResolvedAgentProfile(AgentProfile):
    """A launch snapshot of the profile and its single explicit model binding."""

    resolved_model: ResolvedModel

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.model_id != self.resolved_model.model.id:
            raise RegistryError("profile and resolved model references must match")

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> ResolvedAgentProfile:
        profile = AgentProfile.from_row(row)
        model = ModelSpec.from_entry({name: row["model"][name] for name in ModelSpec.__dataclass_fields__})
        resolved = ResolvedModel(model, provider_spec(row["provider"]), Endpoint.from_entry(row["endpoint"]))
        return cls(profile.id, profile.name, profile.runtime, profile.model_id, profile.effort,
                   profile.agent_teams, profile.custom_prompt, profile.fallback_profile_id,
                   web_search=profile.web_search, engine_options=profile.engine_options, resolved_model=resolved)

    @property
    def model(self) -> str:
        return self.resolved_model.model.name

    @property
    def provider(self) -> LegacyProviderSpec:
        self.resolved_model.check_runtime(self.runtime, self.effort)
        return self.resolved_model.binding_provider()

    def record(self) -> dict[str, Any]:
        provider = self.resolved_model.provider
        return {**super().record(), "model": self.model,
                "provider": {"id": provider.id, "name": provider.name, "auth": provider.auth.value}}


def builtin_resolved_profile() -> ResolvedAgentProfile:
    """The offline fallback; normal loads read the built-in's current model settings from the DB."""
    provider = ProviderSpec(BUILTIN_PROVIDER.id, BUILTIN_PROVIDER.name, VendorType.CLAUDE_SUBSCRIPTION,
                            AuthKind.OAUTH, "claude-code", builtin=True)
    model = ModelSpec("model-84f4b69e-12a7-5fd7-b665-a9b7d01568eb", provider.id, "opus",
                      ApiProtocol.ANTHROPIC_MESSAGES, builtin=True)
    return ResolvedAgentProfile(BUILTIN_PROFILE.id, BUILTIN_PROFILE.name, BUILTIN_RUNTIME, model.id,
                                agent_teams=True,
                                resolved_model=ResolvedModel(model, provider, Endpoint(provider.id, model.protocol, "")))


# --- Validation: each raises RegistryError ---

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def _fields(data: Any, allowed: Iterable[str]) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise RegistryError("body must be a JSON object")
    allowed = tuple(allowed)
    unknown = sorted(set(data) - set(allowed))
    if unknown:
        raise RegistryError(f"unknown field {unknown[0]!r}; the fields are {', '.join(allowed)}")
    return data


# The label a new or renamed Agent Profile's name is checked under; the early check in a confirmation turn uses it too.
PROFILE_NAME_LABEL = "profile"


def entry_name(raw: Any, what: str) -> str:
    """A name: trimmed, 1 to ``NAME_MAX_CHARS`` characters, no control characters, not starting with ``-``."""
    name = raw.strip() if isinstance(raw, str) else ""
    if not name:
        raise RegistryError(f"a {what} needs a name")
    if len(name) > NAME_MAX_CHARS or _CONTROL.search(name) or name.startswith("-"):
        raise RegistryError(f"a {what} name has 1 to {NAME_MAX_CHARS} characters, no control characters, and does "
                            "not start with -")
    return name


def _executable(raw: Any) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str) or _CONTROL.search(raw) or len(raw.strip()) > EXECUTABLE_MAX_CHARS:
        raise RegistryError(f"executable must be a path or command of at most {EXECUTABLE_MAX_CHARS} characters, "
                            "or empty for the type's default")
    executable = raw.strip()
    if executable.startswith("-"):
        raise RegistryError("executable must be a path or a command, not a flag")
    return executable


def _runtime_type(raw: Any) -> runtimes.RuntimeAdapter:
    try:
        return runtimes.adapter(raw if isinstance(raw, str) else "")
    except RuntimeUnsupported as exc:
        raise RegistryError(str(exc)) from None


def _protocols(raw: Any) -> list[str]:
    known = [p.value for p in ApiProtocol]
    if not isinstance(raw, list) or not raw or any(p not in known for p in raw) or len(set(raw)) != len(raw):
        raise RegistryError(f"protocols must be a non-empty list of distinct values from {', '.join(known)}")
    return [p for p in known if p in raw]  # in a fixed order


def _base_url(raw: Any) -> str:
    if raw is None:
        return ""
    url = raw.strip() if isinstance(raw, str) else None
    if url is None or len(url) > BASE_URL_MAX_CHARS or _CONTROL.search(raw) \
            or (url and re.search(r"\s", url)):
        raise RegistryError(f"base_url must be an http:// or https:// URL of at most {BASE_URL_MAX_CHARS} "
                            "characters, or empty for the protocol's own endpoint")
    if not url:
        return url
    try:
        parsed = urlsplit(url)
        valid = parsed.scheme in {"http", "https"} and bool(parsed.hostname)
        parsed.port  # Validate numeric port and range; urlsplit does not do it eagerly.
    except ValueError:
        valid = False
    if not valid:
        raise RegistryError("base_url must be a valid http:// or https:// URL")
    credential_fields = {"key", "apikey", "token", "apitoken", "accesstoken", "refreshtoken", "authtoken",
                         "sessiontoken", "authorization", "auth", "secret", "secretkey", "clientsecret",
                         "password", "credential", "credentials", "signature", "sig", "xapikey", "xgoogapikey",
                         "xamzcredential", "xamzsignature", "xamzsecuritytoken"}
    if parsed.username is not None or parsed.password is not None or parsed.fragment \
            or any(re.sub(r"[-_.]", "", name).lower() in credential_fields
                   for name, _ in parse_qsl(parsed.query, keep_blank_values=True)):
        raise RegistryError("base_url must not contain credentials or fragments; use the separate api_key field")
    return url


def _price(raw: Any, field: str) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not 0 <= raw <= PRICE_MAX_USD \
            or not math.isfinite(raw):
        raise RegistryError(f"{field} must be US dollars per million tokens, from 0 to {PRICE_MAX_USD}, or null")
    return float(raw)


def _context_window(raw: Any) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) or not 0 < raw <= CONTEXT_WINDOW_MAX:
        raise RegistryError(f"context_window must be a number of tokens from 1 to {CONTEXT_WINDOW_MAX}, or null")
    return raw


def _efforts(raw: Any) -> list[str] | None:
    """The effort levels a model takes, in the provider's own words (``low``, ``minimal``...); null: unknown."""
    if raw is None:
        return None
    if not isinstance(raw, list) or len(raw) > EFFORTS_MAX or len(set(map(str, raw))) != len(raw) \
            or not all(isinstance(e, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", e) for e in raw):
        raise RegistryError(f"efforts must be a list of at most {EFFORTS_MAX} distinct effort level names "
                            "(such as low, medium, high), or null")
    return list(raw)


def _max_concurrency(raw: Any) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) or not 0 < raw <= CONCURRENCY_MAX:
        raise RegistryError(f"max_concurrency must be a number of runs from 1 to {CONCURRENCY_MAX}, or null for "
                            "no limit")
    return raw


def _models(raw: Any) -> list[dict[str, Any]]:
    """The model catalog; every field but the name may be null (unknown)."""
    from .agent_settings import SettingsError, model_name

    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MODELS_MAX:
        raise RegistryError(f"models must be a list of at most {MODELS_MAX} entries")
    models: list[dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, dict) or not set(entry) <= set(MODEL_FIELDS):
            raise RegistryError(f"each model is {{{', '.join(MODEL_FIELDS)}}}, all but the name optional")
        try:
            name = model_name(entry.get("name"), field="a model name")
        except SettingsError as exc:
            raise RegistryError(str(exc)) from None
        if not name:
            raise RegistryError("each model needs a name")
        if any(m["name"] == name for m in models):
            raise RegistryError(f"model {name!r} is listed twice")
        try:
            background_raw = entry.get("background_model")
            background = model_name(None if background_raw == "" else background_raw, field="background_model") or None
        except SettingsError as exc:
            raise RegistryError(str(exc)) from None
        dialect = entry.get("chat_dialect")
        if dialect is not None:
            from .llmrec.dialects import ChatDialect

            if not isinstance(dialect, str):
                raise RegistryError("chat_dialect must be a string or null")
            dialect = _typed_enum(ChatDialect, dialect, "chat_dialect").value
        models.append({"name": name, "context_window": _context_window(entry.get("context_window")),
                       **{f: _price(entry.get(f), f) for f in PRICE_FIELDS}, "efforts": _efforts(entry.get("efforts")),
                       "background_model": background, "chat_dialect": dialect})
    return models


def _provider_env(raw: Any) -> list[dict[str, str]]:
    """A provider's own environment variables, ``[{"key", "value"}]``: like the settings' (no credentials, which
    belong in ``api_key``), and none that a runtime's provider binding owns (``provider_env_owned``)."""
    from .agent_settings import SettingsError, agent_teams_env, environment

    if raw is None:
        return []
    try:
        env = environment(raw)
        agent_teams_env(env)
    except SettingsError as exc:
        raise RegistryError(f"env: {exc}") from None
    for adapter in runtimes.ADAPTERS.values():
        if owned := sorted(set(env) & adapter.provider_env_owned):
            raise RegistryError(
                f"env: {owned[0]} is set by the {adapter.label} binding from the provider's base_url, api_key and "
                "model catalog (a model and its background_model); set it there")
    return [{"key": key, "value": str(value)} for key, value in env.items()]


def _model(raw: Any) -> str:
    from .agent_settings import SettingsError, model_name

    try:
        model = model_name(raw)
    except SettingsError as exc:
        raise RegistryError(str(exc)) from None
    if not model:
        raise RegistryError("an Agent Profile needs a model")
    return model


def _effort(raw: Any, runtime: RuntimeSpec | None = None) -> str | None:
    from .agent_settings import SettingsError, effort_level

    # Profiles can use adapter-specific choices beyond the shared settings levels.
    adapter = runtimes.ADAPTERS.get(runtime.type) if runtime is not None else None
    levels = (adapter.effort_levels if adapter is not None else
              tuple(level for adapter in runtimes.ADAPTERS.values() for level in adapter.effort_levels or ()))
    if adapter is not None and levels is not None and raw not in (None, "") and raw not in levels:
        if not levels:
            raise RegistryError(f"{adapter.label} takes no effort level; leave effort empty", field="effort")
        raise RegistryError(
            f"{adapter.label} effort must be one of {', '.join(levels)}, or empty for the runtime's own",
            field="effort",
        )
    if levels is not None and isinstance(raw, str) and raw in levels:
        return raw
    try:
        return effort_level(raw) or None
    except SettingsError as exc:
        raise RegistryError(str(exc), field="effort") from None


def _api_key(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip() or _CONTROL.search(raw) or len(raw) > API_KEY_MAX_CHARS:
        raise RegistryError(f"api_key must be the key, at most {API_KEY_MAX_CHARS} characters, or null for none")
    return raw.strip()


def _listed(values: Iterable[Any]) -> str:
    return ", ".join(sorted(getattr(v, "value", str(v)) for v in values))


def _ttadk_pairing_problem(runtime: RuntimeSpec, provider_name: str, adapter: runtimes.RuntimeAdapter) -> str:
    if runtime.type == "coco":
        return (f"runtime {runtime.name} launches {adapter.label} through TTADK with coco's own login: "
                f"provider {provider_name}'s key would not be used. Use the coco-login provider")
    return (f"runtime {runtime.name} launches {adapter.label} through TTADK, which replaces the provider with "
            f"TTADK's gateway: provider {provider_name}'s key would not be used. "
            f"Use the {runtime.type}-login provider, or the {runtime.type} runtime")


def _check_translated_pairing(runtime: RuntimeSpec, auth: AuthKind, provider_name: str,
                              adapter: runtimes.RuntimeAdapter) -> None:
    if auth is not AuthKind.API_KEY:
        raise RegistryError("login providers cannot be translated; use an API-key provider")
    if runtime.launcher is not Launcher.NATIVE:
        raise RegistryError(_ttadk_pairing_problem(runtime, provider_name, adapter))


def check_pairing(runtime: RuntimeSpec, provider: LegacyProviderSpec, model: str, effort: str | None = None) -> None:
    """Refuse a profile of ``runtime``, ``provider`` and ``model`` that could not run (the module's rules)."""
    try:
        adapter = runtimes.adapter(runtime.type)
    except RuntimeUnsupported:
        raise RegistryError(f"runtime {runtime.name!r} is of type {runtime.type!r}, which this version cannot run") \
            from None
    if not (adapter.protocols | adapter.translated_protocols) & provider.protocols:
        raise RegistryError(
            f"runtime {runtime.name!r} ({adapter.label}) speaks {_listed(adapter.protocols)} and provider "
            f"{provider.name!r} serves {_listed(provider.protocols)}: they share no protocol")
    if not adapter.protocols & provider.protocols:
        _check_translated_pairing(runtime, provider.auth, provider.name, adapter)
    if provider.auth is AuthKind.OAUTH and provider.oauth_runtime_type != runtime.type:
        raise RegistryError(
            f"provider {provider.name!r} is the login of {provider.oauth_runtime_type} runtimes: it pairs only with "
            f"them, not with runtime {runtime.name!r} ({runtime.type})")
    if provider.auth not in adapter.auth_kinds_for(runtime.launcher):
        if runtime.launcher is Launcher.TTADK:
            raise RegistryError(_ttadk_pairing_problem(runtime, provider.name, adapter))
        raise RegistryError(
            f"runtime {runtime.name!r} ({adapter.label}) cannot be started with an {provider.auth.value} provider yet; "
            f"it takes {_listed(adapter.auth_kinds_for(runtime.launcher))} providers")
    if provider.models and model not in provider.models:
        raise RegistryError(f"provider {provider.name!r} lists the models {', '.join(provider.models)}; "
                            f"{model!r} is not one of them")
    try:
        adapter.check_pairing(provider, model, effort, executable=runtime.executable, launcher=runtime.launcher)
    except RuntimeUnsupported as exc:
        raise RegistryError(str(exc), field=exc.field) from None


async def check_acp_pairing(runtime: RuntimeSpec, provider: LegacyProviderSpec, model: str,
                            effort: str | None = None, *, pool: Any = None) -> None:
    """Check the operator's current command identity at asynchronous selection boundaries."""
    if runtime.type != "acp":
        return
    from . import acp_reviewer_settings

    try:
        acp_reviewer_settings.check_pairing(await acp_reviewer_settings.read(pool=pool), provider, model, effort)
    except ValueError as exc:
        raise RegistryError(str(exc)) from None


def default_agent_teams(runtime: RuntimeSpec) -> bool:
    """Whether a profile of ``runtime`` that does not say has agent teams: on for Claude Code, whose feature they are,
    off for any other runtime."""
    return runtime.type == runtimes.CLAUDE_CODE.type


def check_agent_teams(runtime: RuntimeSpec, agent_teams: bool) -> None:
    """Refuse agent teams on a runtime other than Claude Code's, whose feature they are."""
    if agent_teams and runtime.type != runtimes.CLAUDE_CODE.type:
        raise RegistryError(f"agent teams are a Claude Code feature: runtime {runtime.name!r} is of type "
                            f"{runtime.type!r}; turn agent_teams off or choose a Claude Code runtime")


def check_web_search(runtime: RuntimeSpec, web_search: bool) -> None:
    """Only Grok can disable its web search and web fetch tools."""
    if not isinstance(web_search, bool):
        raise RegistryError("web_search must be true or false", field="web_search")
    if not web_search and runtime.type != "grok":
        raise RegistryError(f"web_search: false is supported only by Grok (grok); runtime {runtime.type!r} "
                            "cannot disable web search and web fetch; set web_search to true or choose a Grok runtime",
                            field="web_search")


def _agent_teams(raw: Any) -> bool:
    if not isinstance(raw, bool):
        raise RegistryError("agent_teams must be true or false")
    return raw


def _custom_prompt(raw: Any) -> str:
    from .agent_settings import HARNESS_MAX_CHARS

    if not isinstance(raw, str):
        raise RegistryError("custom_prompt must be a string")
    if "\x00" in raw:
        raise RegistryError("custom_prompt cannot contain NUL characters")
    text = raw.strip()
    if len(text) > HARNESS_MAX_CHARS:
        raise RegistryError(f"custom_prompt has at most {HARNESS_MAX_CHARS} characters, got {len(text)}")
    return text


def _plugin_refusal(exc: PluginRefusal) -> RegistryError:
    return RegistryError(str(exc), field="engine_options", code=exc.code)


def check_engine_options(profile: AgentProfile | LegacyAgentProfile) -> None:
    """Refuse engine options the profile's runtime does not take (DSH plugins on any other runtime)."""
    options = getattr(profile, "engine_options", NO_ENGINE_OPTIONS)
    try:
        engine_options.check_runtime(options, profile.runtime.type, profile.runtime.name)
    except PluginRefusal as exc:
        raise _plugin_refusal(exc) from None


def check_roles(profile: AgentProfile | LegacyAgentProfile, roles: Iterable[str]) -> None:
    """Refuse ``profile`` for a role its runtime lacks capabilities for or explicitly excludes, and, for a profile
    that loads DSH plugins, any role but the Worker (the explorer's launch drops the plugins instead)."""
    adapter = runtimes.ADAPTERS.get(profile.runtime.type)
    options = getattr(profile, "engine_options", NO_ENGINE_OPTIONS)
    roles = list(roles)
    if options.unreadable is not None and roles:
        raise RegistryError(f"Agent Profile {profile.name!r} cannot run: {options.unreadable}; save its engine "
                            "options again", field="engine_options", code="unreadable")
    for role in roles:
        try:
            engine_options.check_role(options, profile.name, role)
        except PluginRefusal as exc:
            raise _plugin_refusal(exc) from None
        # The task Manager is selected separately, never part of shared defaults or role discovery.
        needs = runtimes.ROLE_CAPABILITIES["manager" if role == "task_manager" else role]
        missing = needs - profile.runtime.capabilities
        label = adapter.label if adapter else profile.runtime.type
        if adapter is not None and not runtimes.serves_role(adapter, role):
            raise RegistryError(f"Agent Profile {profile.name!r} cannot run the {role}: the {label} runtime "
                                f"runs only the {', '.join(sorted(runtimes.served_roles(adapter)))}")
        if missing:
            raise RegistryError(
                f"Agent Profile {profile.name!r} cannot run the {role}: its runtime {profile.runtime.name!r} "
                f"({label}) lacks {_listed(missing)}, which a {role} needs ({_listed(needs)})")
        if role == "explorer" and (adapter is None or
                adapter.read_only_for(profile.runtime.capabilities) is runtimes.ReadOnly.CHECK):
            raise RegistryError(f"Agent Profile {profile.name!r} cannot run the explorer: "
                                "its runtime cannot enforce read-only exploration")


# The roles a layer of each scope, or a task's choice, selects a profile for.
_SCOPE_ROLES = {"system": runtimes.TOOL_ROLES, "project": ("planner", "worker", "reviewer")}


async def check_selection(profile_id: str, roles: Iterable[str], *, pool: Any = None) -> AgentProfile:
    """The Agent Profile ``profile_id``, refused when it cannot run one of ``roles``."""
    from ..db import profile_registry as db

    row = await db.get_profile(profile_id, pool=pool) if isinstance(profile_id, str) else None
    if row is None:
        raise RegistryError(f"no Agent Profile {profile_id!r}: give the profile_id of a registered one")
    profile = AgentProfile.from_row(row)
    if profile.runtime.type not in runtimes.ADAPTERS:
        raise RegistryError(f"Agent Profile {profile.name!r} runs on a {profile.runtime.type!r} runtime, which this "
                            "version cannot run")
    if profile.runtime.type == "acp":
        resolved = ResolvedAgentProfile.from_row(row)
        await check_acp_pairing(profile.runtime, resolved.provider, resolved.model, profile.effort, pool=pool)
    check_roles(profile, roles)
    return profile


async def check_plugin_room(profile_id: str | None, room_on: bool, *, pool: Any = None) -> None:
    """Refuse ``profile_id`` as the Worker of a scope whose agent room is on when it loads DSH plugins: the sdk entry
    they run on has no room (``RegistryError``, code ``room``). Nothing is refused when the room is off or the
    profile has no plugins."""
    if profile_id is None or not room_on:
        return
    from ..db import profile_registry as db

    row = await db.get_profile(profile_id, pool=pool)
    if row is None:
        return
    try:
        engine_options.check_room(EngineOptions.stored(row.get("engine_options")), str(row["name"]), True)
    except PluginRefusal as exc:
        raise _plugin_refusal(exc) from None


@asynccontextmanager
async def selection_lock() -> AsyncIterator[Any]:
    """Hold the registry lock that profile edits and configuration imports take, until the block ends.

    A write that selects a profile for the task Manager decides on the profile's runtime and then stores the choice;
    an edit decides on the roles that select the profile and then moves its runtime. Run in one block under this lock,
    either the edit commits first (the selection sees the new runtime) or the selection commits first (the edit sees
    the role), so both decisions are made on the other's committed state.

    The block yields the connection that holds the lock, in its transaction: every read and write inside it runs on
    that connection (``pool=conn``) and commits when the block ends. A block that borrowed a second pool connection
    while holding the lock could never get one once enough requests waiting for the lock hold the rest of the pool.
    """
    from ..db.connection import transaction

    async with transaction() as conn:
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext('looper.profile_fallbacks'))")
        yield conn


async def _selected_roles(profile_id: str, conn: Any = None, *, role_definitions: bool = False) -> list[str]:
    """Every role ``profile_id`` is selected for, by a layer or a task; with ``role_definitions``, also by a task
    role or a project role template (asked for a profile that loads plugins, so an ordinary profile's checks stay
    as they were)."""
    from ..db import agent_sessions, agent_setting_layers, managers as db_managers, profile_registry as db

    roles: set[str] = set()
    for scope, role in await agent_setting_layers.selected_roles(profile_id, pool=conn):
        roles.update(_SCOPE_ROLES.get(scope, (role,)))
    if await agent_sessions.manager_sessions_selecting(profile_id, pool=conn):
        roles.add("manager")
    roles |= await db_managers.template_profile_roles(profile_id, pool=conn)
    if role_definitions:
        # A role a task's Planner defined, or a project's role template, runs as the Worker or the Reviewer.
        roles |= await db.role_definition_agents(profile_id, pool=conn)
    return [role for role in (*runtimes.ROLE_CAPABILITIES, "task_manager") if role in roles]


# --- Views ---


def runtime_spec(row: Mapping[str, Any]) -> RuntimeSpec:
    """A runtime row (``agent_runtimes``) as what a profile is checked with."""
    known = {c.value for c in Capability}
    return RuntimeSpec(row["id"], row["name"], row["type"], row["executable"],
                       frozenset(Capability(c) for c in row["capabilities"] or () if c in known),
                       Launcher(row.get("launcher") or "native"), row.get("version"))


def provider_spec(row: Mapping[str, Any]) -> ProviderSpec:
    """An account's public fields, never its separately stored API key."""
    return ProviderSpec(row["id"], row["name"], VendorType(row["vendor_type"]), AuthKind(row["auth"]),
                        row.get("oauth_runtime_type"), _env(row.get("env")), row.get("max_concurrency"),
                        builtin=bool(row.get("builtin")), enabled=bool(row.get("enabled", True)))


def disabled_problem(provider: ProviderSpec) -> str | None:
    """Why ``provider``'s models cannot be used now; None while it is enabled."""
    if provider.enabled:
        return None
    return f"provider {provider.name!r} is disabled; enable it in Settings → LLM Providers"


def check_profile_model(model: ResolvedModel, current_model_id: str | None = None) -> None:
    """Refuse new bindings to disabled providers; an existing exact model stays editable."""
    if model.model.id != current_model_id:
        if problem := disabled_problem(model.provider):
            raise RegistryError(f"{problem}, or choose a model of another provider")


def servable_roles(capabilities: Iterable[Any], runtime_type: str | None = None) -> list[str]:
    """The roles a runtime with ``capabilities`` (``Capability`` members or their values) can run, in order."""
    have = {getattr(c, "value", c) for c in capabilities}
    roles = [role for role, needs in runtimes.ROLE_CAPABILITIES.items() if {c.value for c in needs} <= have]
    adapter = runtimes.ADAPTERS.get(runtime_type)
    if adapter is not None:
        roles = [role for role in roles if runtimes.serves_role(adapter, role)]
    return roles


def type_view(adapter: runtimes.RuntimeAdapter) -> dict[str, Any]:
    return {"type": adapter.type, "label": adapter.label, "default_executable": adapter.default_executable,
            "runtime_id": builtin_runtime_id(adapter),
            "protocols": sorted(p.value for p in adapter.protocols),
            "translated_protocols": sorted(p.value for p in adapter.translated_protocols),
            "capabilities": sorted(c.value for c in adapter.capabilities),
            "roles": servable_roles(adapter.capabilities, adapter.type), "in_process": adapter.in_process,
            "supported_models": sorted(adapter.supported_models) if adapter.supported_models is not None else None,
            "effort_levels": list(adapter.effort_levels) if adapter.effort_levels is not None else None,
            "can_replace_system_prompt": adapter.can_replace_system_prompt,
            "replaces_prompt_without_tools": adapter.replaces_prompt_without_tools,
            "loads_operator_config": adapter.loads_operator_config,
            "can_interrupt": adapter.can_interrupt,
            "replace_system_prompt_refusal": runtimes.replace_refusal(adapter),
            "auth_kinds": sorted(a.value for a in adapter.auth_kinds)}


def builtin_runtime_id(adapter: runtimes.RuntimeAdapter, launcher: Launcher = Launcher.NATIVE) -> str:
    """The id of a built-in runtime for this adapter and launcher."""
    return f"rt-{'ttadk-' if launcher is Launcher.TTADK else ''}{adapter.type}"


def runtime_path(runtime_type: str, executable: str, server_claude: str,
                 launcher: Launcher = Launcher.NATIVE) -> str | None:
    """Where the runtime's executable is on the server's PATH (or the absolute path it names); None when it is
    not found."""
    import shutil

    try:
        command = _probe_executable(runtime_type, executable, server_claude, launcher)
    except RuntimeUnsupported:
        command = executable
    return shutil.which(command) if command else None


def runtime_view(row: Mapping[str, Any], *, server_claude: str = "claude") -> dict[str, Any]:
    adapter = runtimes.ADAPTERS.get(row["type"])
    launcher = Launcher(row.get("launcher") or "native")
    return {
        "runtime_id": row["id"], "name": row["name"], "type": row["type"], "launcher": launcher.value,
        "type_label": adapter.label if adapter else row["type"], "executable": row["executable"],
        "default_executable": "ttadk" if launcher is Launcher.TTADK else adapter.default_executable if adapter else None,
        "path": None if adapter and adapter.in_process else runtime_path(row["type"], row["executable"], server_claude, launcher),
        "in_process": adapter.in_process if adapter else False,
        "protocols": sorted(p.value for p in adapter.protocols) if adapter else [],
        "auth_kinds": sorted(a.value for a in adapter.auth_kinds_for(launcher)) if adapter else [],
        "version": row["version"], "capabilities": list(row["capabilities"] or ()),
        "roles": servable_roles(row["capabilities"] or (), row["type"]), "probed_at": row["probed_at"],
        "probe_error": row["probe_error"], "builtin": row["builtin"], "profile_count": row.get("profile_count", 0),
        "created_at": row["created_at"], "updated_at": row["updated_at"],
    }


def provider_view(row: Mapping[str, Any], logins: Mapping[str, Mapping[str, str]] | None = None) -> dict[str, Any]:
    """A provider; an OAuth one with the models its runtime suggests for the login (``suggested_models``) and the
    login's state when it is known (``login``, from ``logins`` by runtime type: ``{"state", "detail"}``)."""
    adapter = runtimes.ADAPTERS.get(row["oauth_runtime_type"] or "")
    oauth = row["auth"] == AuthKind.OAUTH.value
    return {
        "provider_id": row["id"], "name": row["name"], "vendor_type": row["vendor_type"], "auth": row["auth"],
        "oauth_runtime_type": row["oauth_runtime_type"], "endpoints": [dict(e) for e in row["endpoints"]],
        "suggested_models": list(adapter.login_models) if oauth and adapter else [],
        "login": dict(logins[row["oauth_runtime_type"]]) if oauth and row["oauth_runtime_type"] in (logins or {}) else None,
        "env": list(row.get("env") or []), "max_concurrency": row["max_concurrency"],
        "api_key": SECRET_MASK if row.get("api_key_set") else None, "builtin": row["builtin"],
        "enabled": row.get("enabled", True),
        "endpoint_count": len(row["endpoints"]),
        "model_count": row.get("model_count", 0), "profile_count": row.get("profile_count", 0),
        "created_at": row["created_at"], "updated_at": row["updated_at"],
    }


def model_view(row: Mapping[str, Any]) -> dict[str, Any]:
    """A callable model's identity, settings and usage, without account secrets."""
    from .runtimes.pricing import model_price
    from .llmrec.dialects import ChatDialect, default_dialect

    account = row["provider"]
    provider = LegacyProviderSpec(
        account["id"], account["name"], AuthKind(account["auth"]),
        frozenset({ApiProtocol(row["protocol"])}), account.get("oauth_runtime_type"),
        row["endpoint"]["base_url"], (CatalogModel.from_entry(row),))
    effective = model_price(provider, row["name"])
    prices = {name: {"override": row[name], "effective": getattr(effective, name),
                     "source": "override" if row[name] is not None else
                     "builtin" if getattr(effective, name) is not None else "unknown"}
              for name in PRICE_FIELDS}
    warnings = []
    if not effective.complete:
        warnings.append("This model has no full price: runs record tokens only; configured per-run caps stop on unpriced usage, and cumulative caps report the gap.")
    if row["protocol"] != ApiProtocol.ANTHROPIC_MESSAGES.value:
        warnings += _context_suffix_warnings(name for name in (row["name"], row["background_model"]) if name)
    return {
        "model_id": row["id"], "provider_id": row["provider_id"], "provider_name": row["provider_name"],
        "provider_enabled": account.get("enabled", True),
        "protocol": row["protocol"], **{name: row.get(name) for name in MODEL_FIELDS},
        "effective_chat_dialect": (ChatDialect(row["chat_dialect"]) if row.get("chat_dialect") else
                                   default_dialect(VendorType(account["vendor_type"]))).value
        if row["protocol"] == ApiProtocol.OPENAI_CHAT.value else None,
        "catalog_order": row["catalog_order"], "builtin": row["builtin"],
        "profile_count": row["profile_count"], "endpoint": dict(row["endpoint"]),
        "prices": prices, "warnings": warnings,
        "created_at": row["created_at"], "updated_at": row["updated_at"],
    }


def vendor_types_view(*, include_acp: bool = False) -> list[dict[str, Any]]:
    """Creation suggestions only: no saved model or account is resolved from presets."""
    from .provider_presets import vendor_defaults

    result = []
    for vendor in VendorType:
        if vendor is VendorType.ACP_COMMAND and not include_acp:
            continue
        defaults = vendor_defaults(vendor, provider_id="draft")
        adapter = runtimes.ADAPTERS.get(vendor.oauth_runtime_type or "")
        models = [{"name": m.name, "protocol": m.protocol.value,
                   **{name: getattr(m, name) for name in MODEL_FIELDS[1:]}} for m in defaults.models]
        if adapter is not None and vendor.login_protocol is not None:
            models = [{"name": name, "protocol": vendor.login_protocol.value} for name in adapter.login_models]
        result.append({
            "vendor_type": vendor.value, "auth": vendor.auth_kind.value,
            "oauth_runtime_type": vendor.oauth_runtime_type,
            "endpoints": [{"protocol": e.protocol.value, "base_url": e.base_url,
                           "use_runtime_default": e.use_runtime_default}
                          for e in sorted(defaults.endpoints, key=lambda e: e.protocol.value)],
            "suggested_models": models,
            "env": [{"key": key, "value": value} for key, value in defaults.env],
            "requires_url_confirmation": defaults.requires_url_confirmation,
        })
    return result


# Logins whose link can fork in a run and stay unavailable until the operator clears the problem.
LINKED_LOGINS = frozenset({"codex", "grok", "coco"})


def _login_modules() -> dict[str, Any]:
    """The runtimes whose own login the provider views report, by type (each module's ``login_view``)."""
    from .runtimes import agy_login, coco_login, codex_login, cursor_login, grok_login

    return {"codex": codex_login, "grok": grok_login, "cursor-agent": cursor_login,
            "coco": coco_login, "agy": agy_login}


_LOGIN_CACHE_TTL_SECONDS = 10.0
_login_view_cache: dict[tuple[str, Any], tuple[float, dict[str, str | bool]]] = {}


def clear_login_cache() -> None:
    """Clear the short-lived in-process OAuth ``login_view`` cache."""
    _login_view_cache.clear()


async def _logins(providers: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, str | bool]]:
    """Read the login state for each listed OAuth provider from its runtime's ``login_view`` concurrently with a short TTL cache."""
    import asyncio
    import time

    types = {row["oauth_runtime_type"] for row in providers if row["auth"] == AuthKind.OAUTH.value}
    if not types:
        return {}
    modules = _login_modules()
    now = time.monotonic()
    result: dict[str, dict[str, str | bool]] = {}
    pending: list[tuple[str, Any]] = []
    for kind, module in modules.items():
        if kind not in types:
            continue
        fn = module.login_view
        cached = _login_view_cache.get((kind, fn))
        if cached is not None and (now - cached[0]) < _LOGIN_CACHE_TTL_SECONDS:
            result[kind] = dict(cached[1])
        else:
            pending.append((kind, fn))
    if pending:
        fetched = await asyncio.gather(*(fn() for _, fn in pending))
        ts = time.monotonic()
        for (kind, fn), value in zip(pending, fetched):
            _login_view_cache[(kind, fn)] = (ts, dict(value))
            result[kind] = dict(value)
    return result


def unset_price_defaults(provider: ProviderSpec, name: str) -> dict[str, float | None]:
    """A new model's prices the dashboard left unset: None where Looper's built-in table prices ``name``
    (that price applies), else 0.0 (its runs count as free)."""
    from .runtimes.pricing import model_price

    price = model_price(provider, name)
    return {field: None if getattr(price, field) is not None else 0.0 for field in PRICE_FIELDS}


def cost_basis(profile: LegacyAgentProfile) -> dict[str, Any]:
    """How a profile's runs are priced: by its runtime (``runtime``), or by Looper at its provider's prices
    (``provider_price``), with the models of its runs that have no full price (``unpriced``: those runs record
    tokens only and capped runs stop on unpriced usage); ``equivalent`` when the figure is what a subscription's usage
    would cost at API prices, not money spent."""
    from .runtimes.pricing import model_price

    adapter = runtimes.ADAPTERS.get(profile.runtime.type)
    if adapter is None:
        return {"source": None, "equivalent": False, "unpriced": []}
    source = adapter.cost_source(profile.provider)
    unpriced: list[str] = []
    if source is runtimes.CostSource.PROVIDER_PRICE:
        entry = profile.provider.catalog_model(profile.model)
        for model in dict.fromkeys([profile.model, *([entry.background_model] if entry and entry.background_model
                                                     else [])]):
            if not model_price(profile.provider, model).complete:
                unpriced.append(model)
    return {"source": source.value, "equivalent": profile.provider.auth is AuthKind.OAUTH, "unpriced": unpriced}


def cost_warnings(profile: LegacyAgentProfile) -> list[str]:
    """What registering ``profile`` should warn about: models it would run without a full price, and a runtime
    whose own cost figure no per-run cap can stop (``RuntimeAdapter.runtime_cost_capped``)."""
    warnings = [f"model {model!r} has no full price with provider {profile.provider.name!r} (input, output, cache "
                "read and cache write): its runs record tokens only; capped runs stop on unpriced usage and cumulative caps report the gap; add its "
                "prices to the provider's model catalog" for model in cost_basis(profile)["unpriced"]]
    adapter = runtimes.ADAPTERS.get(profile.runtime.type)
    if adapter is not None and adapter.cost_source(profile.provider) is runtimes.CostSource.RUNTIME \
            and not adapter.runtime_cost_capped:
        warnings.append(f"{adapter.label} reports a run's cost only when the run ends and has no spend cap of its "
                        "own: per-run spend caps do not stop its runs; task spend caps count what they cost")
    return warnings


def _context_suffix_warnings(models: Iterable[str]) -> list[str]:
    names = [name for name in dict.fromkeys(models) if parse_model_name(name).context_suffix is not None]
    if not names:
        return []
    return [f"models {_listed(names)} carry a context suffix: this is a Claude Code convention; other runtimes "
            "send these names verbatim to the API, which may reject them. Use suffix-free model names and set "
            "context_window in the provider's catalog"]


def provider_warnings(provider: LegacyProviderSpec) -> list[str]:
    """An API without Anthropic messages cannot rely on Claude Code interpreting its catalog's suffixes."""
    if ApiProtocol.ANTHROPIC_MESSAGES in provider.protocols:
        return []
    return _context_suffix_warnings(name for model in provider.catalog
                                    for name in (model.name, model.background_model) if name)


def profile_warnings(profile: LegacyAgentProfile) -> list[str]:
    """Warnings about this profile's prices and the model names its runtime sends."""
    warnings = cost_warnings(profile)
    adapter = runtimes.ADAPTERS.get(profile.runtime.type)
    entry = profile.provider.catalog_model(profile.model)
    sent = {name: adapter.api_model(name) if adapter is not None else name
            for name in [profile.model, *([entry.background_model] if entry and entry.background_model else [])]}
    # Warn only about the names that reach the API still carrying a suffix, as the adapter maps them.
    return warnings + _context_suffix_warnings(name for name, api in sent.items()
                                               if parse_model_name(api).context_suffix is not None)


# Where nothing selects a profile.
NOT_USED: Mapping[str, Any] = {"layers": [], "task_count": 0, "schedule_count": 0, "allowed_in": [],
                                "manager_session": False, "manager_sessions": [], "managers": [],
                                "manager_templates": [], "workflows": []}


def _cost_profile(row: Mapping[str, Any], models: Iterable[Mapping[str, Any]] = ()) -> LegacyAgentProfile:
    """Adapt the exact normalized model to the existing cost/warning calculation.

    Like a launch (``agent_settings``), prices come from the models of the selected model's account and protocol
    (``models``, any model rows; others are ignored), so a background model with its own price is priced.
    """
    profile = AgentProfile.from_row(row)
    model, account, endpoint = row["model"], row["provider"], row["endpoint"]
    provider = LegacyProviderSpec(
        account["id"], account["name"], AuthKind(account["auth"]),
        frozenset({ApiProtocol(model["protocol"])}), account.get("oauth_runtime_type"),
        endpoint["base_url"], tuple(CatalogModel.from_entry(entry) for entry in sorted(
            [model, *(other for other in models if other["id"] != model["id"]
                      and other["provider_id"] == model["provider_id"] and other["protocol"] == model["protocol"])],
            key=lambda entry: (entry["catalog_order"], entry["name"], entry["id"]))),
        _env(account.get("env")))
    return LegacyAgentProfile(profile.id, profile.name, profile.runtime, provider, model["name"],
                              profile.effort, profile.agent_teams, profile.custom_prompt)


def profile_view(row: Mapping[str, Any], used_by: Mapping[str, Any] = NOT_USED,
                 models: Iterable[Mapping[str, Any]] = ()) -> dict[str, Any]:
    """An Agent Profile's saved model and derived account, roles, usage and cost warnings; ``models`` are the
    model rows its prices may come from (see ``_cost_profile``)."""
    spec = AgentProfile.from_row(row)
    cost_profile = _cost_profile(row, models)
    model, provider = row["model"], row["provider"]
    return {
        "profile_id": row["id"], "name": row["name"], "model_id": row["model_id"], "effort": row.get("effort"),
        "model": {"model_id": model["id"], "name": model["name"], "protocol": model["protocol"],
                  "provider_id": model["provider_id"]},
        "runtime_id": row["runtime_id"], "runtime_name": row["runtime_name"], "runtime_type": row["runtime_type"],
        "model_path": model_path(_runtime_type(spec.runtime.type), ApiProtocol(model["protocol"])),
        "provider_id": provider["id"], "provider_name": provider["name"], "builtin": row["builtin"],
        "provider": {"provider_id": provider["id"], "name": provider["name"],
                     "vendor_type": provider["vendor_type"], "auth": provider["auth"],
                     "enabled": provider.get("enabled", True)},
        "agent_teams": spec.agent_teams, "web_search": spec.web_search, "custom_prompt": spec.custom_prompt,
        "fallback_profile_id": spec.fallback_profile_id, "engine_options": spec.engine_options.view(),
        "roles": servable_roles(spec.runtime.capabilities, spec.runtime.type), "used_by": dict(used_by),
        "cost": cost_basis(cost_profile), "warnings": profile_warnings(cost_profile),
    }


def usage_text(used_by: Mapping[str, Any]) -> str:
    """Where a profile is selected, in words: "the defaults of every role, the worker role, 2 tasks"."""
    scopes = {"system": lambda u: "the defaults of every role", "role": lambda u: f"the {u['role']} role",
              "project": lambda u: f"project {u['project_name']!r}",
              "role_project": lambda u: f"the {u['role']} in project {u['project_name']!r}"}
    parts = [scopes[u["scope"]](u) for u in used_by["layers"]]
    if count := used_by["task_count"]:
        parts.append(f"{count} {'task' if count == 1 else 'tasks'}")
    if count := used_by.get("schedule_count"):
        parts.append(f"{count} {'schedule' if count == 1 else 'schedules'}")
    parts += [f"the profiles the Planners of project {name!r} may choose" for name in used_by.get("allowed_in") or ()]
    if used_by.get("manager_session"):
        ids = used_by.get("manager_sessions") or ["manager"]
        parts.append("the Manager's current session" if ids == ["manager"]
                     else f"the current session of Manager(s) {', '.join(ids)}")
    parts += [f"Manager {name}" for name in used_by.get("managers") or ()]
    parts += [f"template {label.replace(' of ', ' of Manager ', 1)}" for label in used_by.get("manager_templates") or ()]
    parts += [f"workflow {name!r}" for name in used_by.get("workflows") or ()]
    parts += [f"model use {use_id!r}" for use_id in used_by.get("model_uses") or ()]
    return ", ".join(parts)


def _limits() -> dict[str, Any]:
    from .agent_settings import EFFORT_LEVELS

    return {
        "name_max_chars": NAME_MAX_CHARS, "models_max": MODELS_MAX, "price_fields": list(PRICE_FIELDS),
        "model_fields": list(MODEL_FIELDS),
        "provider_env_owned": sorted(set().union(*(a.provider_env_owned for a in runtimes.ADAPTERS.values()))),
        "protocols": [p.value for p in ApiProtocol], "auth_kinds": [a.value for a in AuthKind],
        "api_formats": [{"family": f.value, "label": f.label,
                         "protocols": [{"protocol": p.value, "label": p.label}
                                       for p in ApiProtocol if p.family is f]} for f in ApiFamily],
        "effort_levels": list(EFFORT_LEVELS),
        "role_capabilities": {role: sorted(c.value for c in needs) for role, needs in runtimes.ROLE_CAPABILITIES.items()},
        "secret_mask": SECRET_MASK,
    }


async def _registry_view(
    *,
    server_claude: str = "claude",
    manager_id: str | None = None,
    include_logins: bool = True,
) -> dict[str, Any]:
    """Runtime/vendor types and saved runtimes, accounts, models and profiles, with usage counts; with
    ``manager_id``, the usage only of that Manager's own tasks, session, profile and templates."""
    from ..db import profile_registry as db

    from .runtimes.pricing import BUILTIN_PRICES, PRICE_SOURCES, PRICES_AS_OF

    from . import acp_reviewer_settings

    acp = await acp_reviewer_settings.read()
    await acp_reviewer_settings.ensure_registered(acp)
    uses = await db.profile_usage(manager_id=manager_id)
    providers = await db.list_providers()
    logins = await _logins(providers) if include_logins else {}
    models = await db.list_models()
    runtime_rows = [row for row in await db.list_runtimes() if row["type"] != "acp" or acp.ready]
    runtime_types = [type_view(a) for a in runtimes.ADAPTERS.values() if a.type != "acp" or acp.ready]
    for view in runtime_types:
        if view["in_process"] and not any(r["id"] == view["runtime_id"] for r in runtime_rows):
            # Failed package detection leaves no registered runtime; keep its diagnosis visible to the operator.
            probe = await _probe(view["type"], "", server_claude)
            view["probe_error"] = probe["probe_error"]
    profiles = []
    for row in await db.list_profiles():
        profile = profile_view(row, uses.get(row["id"], NOT_USED), models)
        if row["runtime_type"] == "acp" and not acp.ready:
            profile["roles"] = []
            profile["warnings"].append("acp_reviewer.enabled is off; this pilot Profile cannot be selected")
        profiles.append(profile)
    return {
        "runtime_types": runtime_types,
        "runtimes": [runtime_view(r, server_claude=server_claude) for r in runtime_rows],
        "providers": [provider_view(r, logins) for r in providers],
        "profiles": profiles,
        "models": [model_view(r) for r in models],
        "vendor_types": vendor_types_view(include_acp=acp.ready),
        "prices": {"as_of": PRICES_AS_OF, "sources": list(PRICE_SOURCES),
                   "models": {name: price.view() for name, price in BUILTIN_PRICES.items()}},
        "limits": _limits(),
    }


async def registry_view(*, server_claude: str = "claude", manager_id: str | None = None) -> dict[str, Any]:
    """Runtime/vendor types and saved runtimes, accounts, models and profiles, with usage counts; with
    ``manager_id``, the usage only of that Manager's own tasks, session, profile and templates."""
    return await _registry_view(server_claude=server_claude, manager_id=manager_id, include_logins=True)


_DEFAULT_REGISTRY_VIEW = registry_view


# --- Runtimes ---


def _probe_executable(runtime_type: str, executable: str, server_claude: str,
                      launcher: Launcher = Launcher.NATIVE) -> str:
    """What a probe runs: the runtime's executable, else its type's default (the server's for Claude Code)."""
    if launcher is Launcher.TTADK:
        return executable or "ttadk"
    adapter = runtimes.ADAPTERS.get(runtime_type)
    if adapter is not None and adapter.in_process:
        return ""
    if executable:
        return executable
    adapter = runtimes.adapter(runtime_type)
    return server_claude if adapter is runtimes.CLAUDE_CODE else adapter.default_executable


async def _warm_coco_models(executable: str, launcher: Launcher = Launcher.NATIVE) -> None:
    from .runtimes import coco_login
    from .runtimes.coco import native_executable

    executable = native_executable(executable, launcher)
    if await coco_login.launch_problem(executable) is None:
        await asyncio.to_thread(coco_login.available_models, executable)


async def _probe(runtime_type: str, executable: str, server_claude: str,
                 launcher: Launcher = Launcher.NATIVE) -> dict[str, Any]:
    adapter = runtimes.adapter(runtime_type)
    executable = _probe_executable(runtime_type, executable, server_claude, launcher)
    started = time.monotonic()
    try:
        # Adapters bound their subprocesses. An outer timeout also counts executor queue time and
        # abandons the thread's real result, which is the only probe the registry should persist.
        probe = await asyncio.to_thread(adapter.probe_for, executable, launcher)
        if runtime_type == "coco":
            await _warm_coco_models(executable, launcher)
    finally:
        name = adapter.ttadk_runtime_name if launcher is Launcher.TTADK else adapter.type
        logging.getLogger(__name__).info("probed runtime %s in %.3f s", name, time.monotonic() - started)
    return {"version": probe.version, "capabilities": sorted(c.value for c in probe.capabilities),
            "probe_error": probe.error}


async def _detected_runtime(adapter: runtimes.RuntimeAdapter,
                            launcher: Launcher = Launcher.NATIVE, *,
                            defer_warm: list[tuple[str, Launcher]] | None = None) -> dict[str, Any] | None:
    """Probe an available, unregistered pair without writing, so startup can gather then write in order."""
    import shutil

    from ..db import profile_registry as db

    executable = "ttadk" if launcher is Launcher.TTADK else adapter.default_executable
    if not adapter.in_process and shutil.which(executable) is None:
        return None
    if current := await db.get_runtime(builtin_runtime_id(adapter, launcher)):
        # Startup skips saved probes, but the process-local model catalog is cold after a restart.
        if adapter.type == "coco":
            target = _probe_executable(adapter.type, current["executable"], adapter.default_executable, launcher)
            if defer_warm is not None:
                defer_warm.append((target, launcher))
            else:
                await _warm_coco_models(target, launcher)
        return None
    probe = await _probe(adapter.type, "", adapter.default_executable, launcher)
    if adapter.in_process and probe["probe_error"]:
        logging.getLogger(__name__).info("%s not registered: %s", adapter.label, probe["probe_error"])
        return None
    return {
        "name": adapter.ttadk_runtime_name if launcher is Launcher.TTADK else adapter.type,
        "type": adapter.type, "executable": "", "launcher": launcher.value, **probe}


async def _detect(adapter: runtimes.RuntimeAdapter, launcher: Launcher = Launcher.NATIVE) -> bool:
    """Register this adapter/launcher pair if its executable is available and its id and name are free."""
    from ..db import profile_registry as db

    row = await _detected_runtime(adapter, launcher)
    return row is not None and await db.insert_builtin_runtime(builtin_runtime_id(adapter, launcher), row)


async def warm_deferred_runtimes(targets: Sequence[tuple[str, Launcher]]) -> None:
    """Warm process-local runtime caches (such as coco's model catalog) off the startup critical path."""
    from .runtimes.coco import native_executable

    seen: set[str] = set()
    unique: list[tuple[str, Launcher]] = []
    for executable, launcher in targets:
        resolved = native_executable(executable, launcher)
        if resolved not in seen:
            seen.add(resolved)
            unique.append((executable, launcher))

    async def _warm_one(executable: str, launcher: Launcher) -> None:
        try:
            await _warm_coco_models(executable, launcher)
        except Exception:
            logging.getLogger(__name__).warning(
                "could not warm model catalog for coco (%s, %s)",
                executable, launcher.value, exc_info=True,
            )

    await asyncio.gather(*(_warm_one(executable, launcher) for executable, launcher in unique))


async def register_found_runtimes(*, defer_warm: list[tuple[str, Launcher]] | None = None) -> list[str]:
    """Register a built-in runtime for each runtime type other than Claude Code whose default executable is on
    PATH; existing rows retain their operator fields. Cursor's and Claude Code's built-in capabilities are refreshed
    from their adapters, DSH's when its row was probed at the supported version (Claude Code's built-in runtime comes with the schema, and an installation from before one of
    its capabilities gets it here). Probe concurrently, then write in adapter/launcher order. Returns the names
    registered."""
    from ..db import profile_registry as db

    started = time.monotonic()
    for owned in (runtimes.adapter("cursor-agent"), runtimes.CLAUDE_CODE):
        await db.refresh_builtin_capabilities(builtin_runtime_id(owned), sorted(c.value for c in owned.capabilities))
    # DSH's depend on the installed version: refresh them only for a row probed at the version they are verified for
    # (an unsupported one keeps its empty capabilities until it is probed again).
    dsh = runtimes.ADAPTERS.get("dsh")
    stored = await db.get_runtime(builtin_runtime_id(dsh)) if dsh is not None else None
    if stored is not None and (found := dsh.capabilities_for(stored["version"])):
        await db.refresh_builtin_capabilities(builtin_runtime_id(dsh), sorted(c.value for c in found))
    pairs = [(adapter, launcher) for adapter in runtimes.ADAPTERS.values()
             for launcher in sorted(adapter.launchers, key=lambda item: item.value)
             if adapter.type != "acp" and not (adapter is runtimes.CLAUDE_CODE and launcher is Launcher.NATIVE)]
    rows = await asyncio.gather(*(
        _detected_runtime(adapter, launcher) if defer_warm is None
        else _detected_runtime(adapter, launcher, defer_warm=defer_warm)
        for adapter, launcher in pairs
    ))
    found = []
    for (adapter, launcher), row in zip(pairs, rows):
        if row is not None and await db.insert_builtin_runtime(builtin_runtime_id(adapter, launcher), row):
            found.append(row["name"])
    logging.getLogger(__name__).info("probed runtimes in %.3f s total", time.monotonic() - started)
    return found


async def _existing_runtime(runtime_id: str) -> dict[str, Any]:
    from ..db import profile_registry as db

    row = await db.get_runtime(runtime_id)
    if row is None:
        raise RegistryNotFound(f"no runtime {runtime_id!r}")
    return row


def _not_builtin(row: Mapping[str, Any], what: str) -> None:
    if row["builtin"]:
        raise RegistryError(f"the built-in {what} {row['name']!r} cannot be changed or removed; register another one")


async def _runtime_answer(runtime_id: str, server_claude: str) -> dict[str, Any]:
    from ..db import profile_registry as db

    rows = {r["id"]: r for r in await db.list_runtimes()}
    return {"runtime": runtime_view(rows[runtime_id], server_claude=server_claude)}


async def probe_runtime(runtime_id: str, *, server_claude: str = "claude") -> dict[str, Any]:
    """Re-detect a runtime: run ``<executable> --version`` again and record what it found. The built-in runtime
    of a type not found yet (``rt-<type>``) is registered when its executable is on PATH now (``_detect``)."""
    from ..db import profile_registry as db

    match = next(((a, launcher) for a in runtimes.ADAPTERS.values() for launcher in a.launchers
                  if builtin_runtime_id(a, launcher) == runtime_id), None)
    if await db.get_runtime(runtime_id) is None and match is not None:
        adapter, launcher = match
        name = adapter.ttadk_runtime_name if launcher is Launcher.TTADK else adapter.type
        executable = _probe_executable(adapter.type, "", server_claude, launcher)
        if not await _detect(adapter, launcher):
            import shutil

            if adapter.in_process:
                probe = await _probe(adapter.type, "", server_claude)
                if probe["probe_error"]:
                    raise RegistryNotFound(probe["probe_error"])
            elif shutil.which(executable) is None:
                missing = "is not installed" if adapter.type == "agy" else "is not on the server's PATH"
                raise RegistryNotFound(f"{adapter.label} ({executable}) {missing}")
            raise RegistryConflict(f"a runtime named {name!r} exists already, so the built-in "
                                   f"{adapter.label} runtime cannot be added")
        return await _runtime_answer(runtime_id, server_claude)
    row = await _existing_runtime(runtime_id)
    try:
        probe = await _probe(row["type"], row["executable"], server_claude, Launcher(row.get("launcher") or "native"))
    except RuntimeUnsupported as exc:
        raise RegistryError(str(exc)) from None
    await db.update_runtime(runtime_id, probe)
    return await _runtime_answer(runtime_id, server_claude)


# --- Providers ---

_PROVIDER_FIELDS = ("name", "vendor_type", "endpoints", "env", "max_concurrency", "api_key")


async def _existing_provider(provider_id: str, conn: Any = None) -> dict[str, Any]:
    from ..db import profile_registry as db

    row = await db.get_provider(provider_id, pool=conn)
    if row is None:
        raise RegistryNotFound(f"no provider {provider_id!r}")
    return row


async def list_providers() -> dict[str, Any]:
    """Saved accounts with login state and usage counts, using the registry's public view."""
    from ..db import profile_registry as db

    providers = await db.list_providers()
    logins = await _logins(providers)
    return {"providers": [provider_view(row, logins) for row in providers]}


def _provider_fields(data: Mapping[str, Any], current: Mapping[str, Any] | None) -> tuple[dict[str, Any], Any]:
    """The provider's columns after the request, validated, and what to do with its key: ``...`` keep it, None
    remove it, or the new key."""
    from .provider_presets import vendor_defaults

    _fields(data, _PROVIDER_FIELDS)
    vendor = _typed_enum(VendorType, data.get("vendor_type", (current or {}).get("vendor_type")), "vendor_type")
    if current is not None and vendor.value != current["vendor_type"]:
        raise RegistryError("vendor_type is immutable: create another provider instead")
    provider_id = current["id"] if current else "draft"
    # Defaults belong only to creation, never re-applied during an update.
    if current is None:
        defaults = vendor_defaults(vendor, provider_id=provider_id)
        initial = {"endpoints": [{"protocol": e.protocol.value, "base_url": e.base_url,
                                  "use_runtime_default": e.use_runtime_default} for e in defaults.endpoints],
                   "env": [{"key": key, "value": value} for key, value in defaults.env]}
        if defaults.requires_url_confirmation and "endpoints" not in data:
            raise RegistryError("this vendor requires explicit endpoint URL confirmation")
    else:
        initial = dict(current)
    merged = {**initial, **data}
    fields: dict[str, Any] = {
        "name": entry_name(merged.get("name"), "provider"), "vendor_type": vendor.value,
        "auth": vendor.auth_kind.value, "oauth_runtime_type": vendor.oauth_runtime_type,
        "env": _provider_env(merged.get("env")),
        "max_concurrency": _max_concurrency(merged.get("max_concurrency")),
    }
    spec = provider_spec({**fields, "id": provider_id})
    raw = merged.get("endpoints")
    if not isinstance(raw, list) or (current is None and not raw) or len(raw) > len(ApiProtocol):
        raise RegistryError("endpoints must be a list with distinct protocols; a new account needs an endpoint")
    old = {e["protocol"]: e for e in (current or {}).get("endpoints", [])}
    endpoints: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in raw:
        entry = _fields(entry, ("provider_id", "protocol", "base_url", "use_runtime_default"))
        if "provider_id" in entry and entry["provider_id"] != provider_id:
            raise RegistryError("endpoint belongs to a different provider")
        protocol = _typed_enum(ApiProtocol, entry.get("protocol"), "protocol").value
        if protocol in seen:
            raise RegistryError("endpoints must contain distinct protocols")
        seen.add(protocol)
        url = _base_url(entry.get("base_url"))
        previous = old.get(protocol, {})
        marker = entry.get("use_runtime_default", previous.get("use_runtime_default", False))
        if not isinstance(marker, bool):
            raise RegistryError("use_runtime_default must be boolean")
        if url != previous.get("base_url"):
            # Explicit URLs end migration compatibility, even on a read-modify-write body.
            if url:
                marker = False
            elif marker:
                raise RegistryError("use_runtime_default is reserved for migrated endpoints")
        if marker and not previous.get("use_runtime_default"):
            raise RegistryError("use_runtime_default is reserved for migrated endpoints")
        endpoint = Endpoint(provider_id, ApiProtocol(protocol), url, marker)
        endpoint.check_provider(spec)
        endpoints.append({"protocol": protocol, "base_url": endpoint.base_url, "use_runtime_default": marker})
    fields["endpoints"] = endpoints
    key: Any = ...
    if spec.auth is AuthKind.OAUTH:
        if data.get("api_key") not in (None, SECRET_MASK):
            raise RegistryError("a login provider takes no api_key")
        key = None if current is not None and current.get("api_key_set") else ...
    elif "api_key" in data and data["api_key"] != SECRET_MASK:
        key = None if data["api_key"] in (None, "") else _api_key(data["api_key"])
    return fields, key


async def _check_provider_profiles(conn: Any, provider: Mapping[str, Any]) -> None:
    """Refuse a provider change that would leave one of its Agent Profiles unable to run."""
    from ..db import profile_registry as db

    spec = provider_spec(provider)
    for row in await db.list_profiles(pool=conn, provider_id=provider["id"]):
        profile = AgentProfile.from_row(row)
        try:
            model = ModelSpec.from_entry({k: row["model"][k] for k in ModelSpec.__dataclass_fields__})
            await ResolvedModel(model, spec, Endpoint.from_entry(row["endpoint"])).check_available_runtime(
                profile.runtime, profile.effort)
            check_agent_teams(profile.runtime, profile.agent_teams)
        except RegistryError as exc:
            raise RegistryError(f"Agent Profile {profile.name!r} uses this provider: {exc}") from None


async def _provider_answer(provider_id: str) -> dict[str, Any]:
    from ..db import profile_registry as db

    row = await _existing_provider(provider_id)
    warnings: list[str] = []
    if not any(e["protocol"] == ApiProtocol.ANTHROPIC_MESSAGES.value for e in row["endpoints"]):
        models = await db.list_models(provider_id=provider_id)
        warnings = _context_suffix_warnings(name for model in models
                                            for name in (model["name"], model["background_model"]) if name)
    return {"provider": provider_view(row, await _logins([row])), "warnings": warnings}


async def create_provider(data: Any) -> dict[str, Any]:
    """Register an account and its endpoints. Vendor suggestions never register models implicitly."""
    import asyncpg

    from ..db import profile_registry as db
    from ..db.connection import transaction

    data = _fields(data, _PROVIDER_FIELDS)
    fields, key = _provider_fields(data, None)
    try:
        async with transaction() as conn:
            provider_id = await db.insert_provider(conn, fields, None if key is ... else key)
    except asyncpg.UniqueViolationError:
        raise RegistryConflict(f"a provider named {fields['name']!r} already exists") from None
    return await _provider_answer(provider_id)


class _Preview(Exception):
    """Rolls a provider change back once every check passed, carrying the columns it would write."""

    def __init__(self, fields: dict[str, Any]) -> None:
        super().__init__("preview")
        self.fields = fields


async def _change_provider(provider_id: str, data: Any, *, preview: bool) -> dict[str, Any]:
    """Write a provider change and check it (its endpoints' models, its profiles); the columns written. A preview
    makes the same writes and checks, then rolls them back."""
    import asyncpg

    from ..db import profile_registry as db
    from ..db.connection import transaction

    data = _fields(data, _PROVIDER_FIELDS)
    if not data:
        raise RegistryError(f"give at least one of {', '.join(_PROVIDER_FIELDS)}")
    try:
        async with transaction() as conn:
            await conn.execute("SELECT 1 FROM llm_providers WHERE id = $1 FOR UPDATE", provider_id)
            current = await _existing_provider(provider_id, conn)
            _not_builtin(current, "provider")
            fields, key = _provider_fields(data, current)
            await db.update_provider(conn, provider_id, fields, api_key=None if key is ... else key,
                                     keep_key=key is ...)
            await _check_provider_profiles(conn, {**fields, "id": provider_id})
            if preview:
                raise _Preview(fields)
    except _Preview as done:
        return done.fields
    except asyncpg.UniqueViolationError:
        raise RegistryConflict(f"a provider named {data.get('name')!r} already exists") from None
    except asyncpg.ForeignKeyViolationError:
        raise RegistryConflict("an endpoint still serves models: remove those models first") from None
    return fields


async def preview_provider_create(data: Any) -> dict[str, Any]:
    """The columns ``create_provider`` would write, checked the same way (it inserts and rolls back); raises what it
    would raise."""
    import asyncpg

    from ..db import profile_registry as db
    from ..db.connection import transaction

    fields, key = _provider_fields(_fields(data, _PROVIDER_FIELDS), None)
    try:
        async with transaction() as conn:
            await db.insert_provider(conn, fields, None if key is ... else key)
            raise _Preview(fields)
    except _Preview as done:
        return done.fields
    except asyncpg.UniqueViolationError:
        raise RegistryConflict(f"a provider named {fields['name']!r} already exists") from None


async def read_provider(provider_id: str) -> dict[str, Any]:
    """A provider as a change of it answers."""
    return await _provider_answer(provider_id)


async def preview_provider_update(provider_id: str, data: Any) -> dict[str, Any]:
    """The provider's columns ``update_provider`` would write, checked the same way (it runs and rolls back);
    raises what it would raise. For asking the user before a change of where its runs connect."""
    return await _change_provider(provider_id, data, preview=True)


async def update_provider(provider_id: str, data: Any) -> dict[str, Any]:
    """Change a provider; ``api_key`` ``***`` keeps the stored key, null removes it. Its profiles must still run."""
    await _change_provider(provider_id, data, preview=False)
    return await _provider_answer(provider_id)


async def clear_login_problem(provider_id: str) -> dict[str, Any]:
    """Make a runtime's own login (Codex's, Grok's or coco's) available to runs again after a run found it forked: the
    operator has checked it on the machine (its module's ``clear_problem``). The provider is one of that login."""
    row = await _existing_provider(provider_id)
    module = _login_modules().get(row["oauth_runtime_type"] or "") if row["auth"] == AuthKind.OAUTH.value else None
    if module is None or row["oauth_runtime_type"] not in LINKED_LOGINS:
        raise RegistryError(f"provider {row['name']!r} is not a linked runtime login")
    await module.clear_problem()
    return await _provider_answer(provider_id)


async def set_provider_enabled(provider_id: str, enabled: Any, *, manager_id: str | None = None) -> dict[str, Any]:
    """Enable or disable a provider, built-in ones too. Disabled, it keeps its endpoints, key, models and
    Agent Profiles, and their selections; runs of those profiles are refused at launch. Never refused;
    disabling warns where its profiles are selected, limited to ``manager_id``'s own usage when given."""
    from ..db import profile_registry as db
    from ..db.connection import transaction

    if not isinstance(enabled, bool):
        raise RegistryError("enabled must be true or false")
    warnings: list[str] = []
    async with transaction() as conn:
        if not await db.lock_provider(conn, provider_id):
            raise RegistryNotFound(f"no provider {provider_id!r}")
        await db.set_provider_enabled(conn, provider_id, enabled)
        row = await _existing_provider(provider_id, conn)
        if not enabled:
            usage = await db.profile_usage(pool=conn, manager_id=manager_id)
            for profile in sorted(await db.list_profiles(pool=conn, provider_id=provider_id),
                                  key=lambda p: (p["name"], p["id"])):
                messages: list[str] = []
                if profile["id"] == BUILTIN_PROFILE.id:
                    messages.append("Agent Profile 'claude-code/opus' is what a role runs when nothing "
                                    "selects another profile: those runs will not start")
                if used := usage.get(profile["id"]):
                    messages.append(f"Agent Profile {profile['name']!r} is selected by {usage_text(used)}: "
                                    "its runs will not start")
                if messages:
                    warnings.append(". ".join(messages))
            if len(warnings) > 10:
                warnings = [*warnings[:10], f"and {len(warnings) - 10} more Agent Profiles"]
    return {"provider": provider_view(row, await _logins([row])), "warnings": warnings}


async def delete_provider(provider_id: str) -> dict[str, Any]:
    import asyncpg

    from ..db import profile_registry as db
    from ..db.connection import transaction

    try:
        async with transaction() as conn:
            await db.lock_provider(conn, provider_id)
            row = await _existing_provider(provider_id, conn)
            _not_builtin(row, "provider")
            await db.delete_provider(provider_id, pool=conn)
    except asyncpg.ForeignKeyViolationError:
        raise RegistryConflict(f"provider {row['name']!r} still serves models: remove them first") \
            from None
    return {"deleted": provider_id}


# --- Models ---

_MODEL_SETTINGS = MODEL_FIELDS[1:]
_MODEL_FIELDS = ("provider_id", "name", "protocol", *_MODEL_SETTINGS)


def _resolved_model(row: Mapping[str, Any]) -> ResolvedModel:
    model = ModelSpec.from_entry({name: row[name] for name in ModelSpec.__dataclass_fields__})
    return ResolvedModel(model, provider_spec(row["provider"]), Endpoint.from_entry(row["endpoint"]))


async def _existing_model(model_id: str, conn: Any = None) -> dict[str, Any]:
    from ..db import profile_registry as db

    row = await db.get_model(model_id, pool=conn)
    if row is None:
        raise RegistryNotFound(f"no model {model_id!r}")
    return row


async def list_models(*, provider_id: str | None = None, runtime_id: str | None = None) -> dict[str, Any]:
    """List exact saved models, optionally restricted to pairings a runtime can run."""
    from ..db import profile_registry as db

    runtime = runtime_spec(await _existing_runtime(runtime_id)) if runtime_id is not None else None
    acp = None
    if runtime is not None and runtime.type == "acp":
        from . import acp_reviewer_settings

        try:
            acp = await acp_reviewer_settings.read()
            acp.require_ready()
        except ValueError as exc:
            raise RegistryError(str(exc)) from None
    models = []
    for row in await db.list_models(provider_id=provider_id):
        if runtime is not None:
            try:
                resolved = _resolved_model(row)
                resolved.check_runtime(runtime)
                if acp is not None:
                    acp_reviewer_settings.check_pairing(acp, resolved.binding_provider(), resolved.model.name)
            except (RegistryError, ValueError):
                continue
        models.append(model_view(row))
    return {"models": models}


async def get_model(model_id: str) -> dict[str, Any]:
    model = model_view(await _existing_model(model_id))
    return {"model": model, "warnings": model["warnings"]}


async def create_model(data: Any) -> dict[str, Any]:
    """Register one exact account/name/protocol triple with explicit endpoint validation."""
    import asyncpg

    from ..db import profile_registry as db
    from ..db.connection import transaction

    data = _fields(data, _MODEL_FIELDS)
    provider_id = data.get("provider_id")
    if not isinstance(provider_id, str) or not provider_id:
        raise RegistryError("a model needs a provider_id")
    model = ModelSpec.from_entry({"id": "draft", **data})
    fields = {name: getattr(model, name) for name in _MODEL_FIELDS}
    try:
        async with transaction() as conn:
            await db.lock_provider(conn, provider_id)
            provider = await _existing_provider(provider_id, conn)
            endpoint = next((e for e in provider["endpoints"] if e["protocol"] == model.protocol.value), None)
            if endpoint is None:
                available = _listed(e["protocol"] for e in provider["endpoints"])
                raise RegistryError(f"protocol {model.protocol.value!r} needs an endpoint on this provider; "
                                    f"available protocols: {available}")
            ResolvedModel(model, provider_spec(provider), Endpoint.from_entry(endpoint))
            model_id = await db.insert_model(conn, fields)
            answer = model_view(await _existing_model(model_id, conn))
    except asyncpg.UniqueViolationError:
        raise RegistryConflict("a model with this provider, exact name and protocol already exists") from None
    return {"model": answer, "warnings": answer["warnings"]}


ADD_MODELS_MAX = 200


async def add_models(provider_id: str, entries: Any) -> dict[str, Any]:
    """Add a confirmed checklist atomically, skipping existing exact name/protocol pairs.

    Only this bulk action defaults omitted price fields: built-in-priced fields stay null so that table applies,
    other fields become 0.0. Explicit prices (including null) are preserved; ``create_model`` is unchanged.
    """
    from .agent_settings import SettingsError, model_name
    from ..db import profile_registry as db
    from ..db.connection import transaction

    if not isinstance(entries, list) or not 1 <= len(entries) <= ADD_MODELS_MAX:
        raise RegistryError(f"models must list 1 to {ADD_MODELS_MAX} models")
    added, skipped = [], []
    async with transaction() as conn:
        if not await db.lock_provider(conn, provider_id):
            raise RegistryNotFound(f"no provider {provider_id!r}")
        provider = await _existing_provider(provider_id, conn)
        spec = provider_spec(provider)
        existing = {(row["name"], row["protocol"]) for row in await db.list_models(provider_id=provider_id, pool=conn)}
        for entry in entries:
            entry = _fields(entry, ("name", "protocol", *_MODEL_SETTINGS))
            try:
                name = model_name(entry.get("name"))
            except SettingsError as exc:
                raise RegistryError(str(exc)) from None
            if not name:
                raise RegistryError("a model needs a name")
            values = {**unset_price_defaults(spec, name), **entry, "name": name}
            model = ModelSpec.from_entry({"id": "draft", "provider_id": provider_id, **values})
            pair = (model.name, model.protocol.value)
            if pair in existing:
                skipped.append({"name": model.name, "protocol": model.protocol.value, "reason": "already registered"})
                continue
            endpoint = next((e for e in provider["endpoints"] if e["protocol"] == model.protocol.value), None)
            if endpoint is None:
                available = _listed(e["protocol"] for e in provider["endpoints"])
                raise RegistryError(f"protocol {model.protocol.value!r} needs an endpoint on this provider; "
                                    f"available protocols: {available}")
            ResolvedModel(model, spec, Endpoint.from_entry(endpoint))
            model_id = await db.insert_model(conn, {field: getattr(model, field) for field in _MODEL_FIELDS})
            added.append(model_view(await _existing_model(model_id, conn)))
            existing.add(pair)
    return {"models": added, "skipped": skipped,
            "warnings": sorted({warning for model in added for warning in model["warnings"]})}


async def update_model(model_id: str, data: Any) -> dict[str, Any]:
    """Change settings under the account lock and revalidate every referring profile before committing."""
    from ..db import profile_registry as db
    from ..db.connection import transaction

    data = _fields(data, _MODEL_SETTINGS)
    if not data:
        raise RegistryError(f"give at least one of {', '.join(_MODEL_SETTINGS)}")
    async with transaction() as conn:
        row = await db.lock_model(conn, model_id)
        if row is None:
            raise RegistryNotFound(f"no model {model_id!r}")
        _not_builtin(row, "model")
        checked = _resolved_model(row).model.updated(**data)
        await db.update_model(conn, model_id, {name: getattr(checked, name) for name in data})
        resolved = _resolved_model(await _existing_model(model_id, conn))
        for profile_row in await db.list_profiles(pool=conn, provider_id=row["provider_id"]):
            if profile_row["model_id"] != model_id:
                continue
            try:
                profile = AgentProfile.from_row(profile_row)
                await resolved.check_available_runtime(profile.runtime, profile.effort)
                check_roles(profile, await _selected_roles(profile.id, conn, role_definitions=bool(profile.engine_options)))
            except RegistryError as exc:
                raise RegistryError(f"Agent Profile {profile_row['name']!r} uses this model: {exc}") from None
        answer = model_view(await _existing_model(model_id, conn))
    return {"model": answer, "warnings": answer["warnings"]}


async def delete_model(model_id: str) -> dict[str, Any]:
    import asyncpg

    from ..db import profile_registry as db
    from ..db.connection import transaction

    try:
        async with transaction() as conn:
            row = await db.lock_model(conn, model_id)
            if row is None:
                raise RegistryNotFound(f"no model {model_id!r}")
            _not_builtin(row, "model")
            await db.delete_model(model_id, pool=conn)
    except asyncpg.ForeignKeyViolationError:
        raise RegistryConflict("this model still has Agent Profile references: remove or repoint them first") from None
    return {"deleted": model_id}


# --- Agent Profiles ---

_PROFILE_FIELDS = ("name", "runtime_id", "model_id", "effort", "agent_teams", "web_search", "custom_prompt",
                   "fallback_profile_id", "engine_options")


async def _existing_profile(profile_id: str, conn: Any = None) -> dict[str, Any]:
    from ..db import profile_registry as db

    row = await db.get_profile(profile_id, pool=conn)
    if row is None:
        raise RegistryNotFound(f"no Agent Profile {profile_id!r}")
    return row


async def profile_result(profile_id: str) -> dict[str, Any]:
    """The profile and its warnings, as a create or an update answers."""
    return await _profile_answer(profile_id)


async def profile_row(profile_id: str) -> dict[str, Any]:
    """The stored Agent Profile ``profile_id``; ``RegistryNotFound`` when there is none."""
    return await _existing_profile(profile_id)


async def _parts(runtime_id: Any, model_id: Any, conn: Any) -> tuple[RuntimeSpec, ResolvedModel]:
    from ..db import profile_registry as db

    runtime = await db.get_runtime(runtime_id, pool=conn) if isinstance(runtime_id, str) else None
    if runtime is None:
        raise RegistryError(f"no runtime {runtime_id!r}: give the runtime_id of a registered runtime")
    if runtime["type"] == "acp":
        from . import acp_reviewer_settings

        try:
            (await acp_reviewer_settings.read(pool=conn)).require_ready()
        except ValueError as exc:
            raise RegistryError(str(exc)) from None
    row = await db.lock_model(conn, model_id) if isinstance(model_id, str) else None
    if row is None:
        raise RegistryError(f"no model {model_id!r}: give the model_id of a registered model")
    return runtime_spec(runtime), _resolved_model(row)


async def _check_fallbacks(conn: Any, candidate: AgentProfile) -> None:
    """Check incoming and outgoing chains, including edits to a target's roles."""
    from ..db import profile_registry as db

    profiles = {row["id"]: AgentProfile.from_row(row) for row in await db.list_profiles(pool=conn)}
    profiles[candidate.id] = candidate
    for source in profiles.values():
        seen = {source.id}
        current = source
        hops = 0
        while target_id := current.fallback_profile_id:
            if target_id in seen:
                raise RegistryError("Profile fallback chains cannot contain a cycle")
            hops += 1
            if hops > 3:
                raise RegistryError("Profile fallback chains allow at most 3 hops")
            target = profiles.get(target_id)
            if target is None:
                raise RegistryError(f"no fallback Agent Profile {target_id!r}")
            if "acp" in (current.runtime.type, target.runtime.type):
                raise RegistryError("ACP Reviewer pilot cannot enter or leave a Profile fallback")
            # The processor checks its fallback when it launches, as it does an inherited profile.
            check_roles(target, [role for role in servable_roles(current.runtime.capabilities, current.runtime.type)
                                 if role in runtimes.TOOL_ROLES])
            seen.add(target_id)
            current = target


def _engine_options(raw: Any) -> EngineOptions:
    try:
        return EngineOptions.parse(raw)
    except PluginRefusal as exc:
        raise _plugin_refusal(exc) from None


async def _require_plugin_switch(options: EngineOptions) -> None:
    """New plugins are saved only while the experimental switch is on (``dsh_plugin_switch``)."""
    if options.dsh_plugins:
        from . import dsh_plugin_switch

        if not await dsh_plugin_switch.enabled():
            raise RegistryError("DSH plugins on an Agent Profile are experimental and off: an operator turns them on "
                                "with the dsh_plugins switch first", field="engine_options", code="switch_off")


async def create_profile(data: Any, *, manager_id: str | None = None) -> dict[str, Any]:
    """Register a profile (agent teams on for Claude Code); refuse settings
    its runtime cannot run. ``manager_id``: the answer's usage as ``registry_view``'s."""
    import asyncpg

    from ..db import profile_registry as db
    from ..db.connection import transaction

    data = _fields(data, _PROFILE_FIELDS)
    fields = {"name": entry_name(data.get("name"), PROFILE_NAME_LABEL), "runtime_id": data.get("runtime_id"),
              "model_id": data.get("model_id"),
              "effort": _effort(data.get("effort")),
              "web_search": data.get("web_search", True),
              "custom_prompt": _custom_prompt(data.get("custom_prompt", "")),
              "fallback_profile_id": data.get("fallback_profile_id")}
    options = _engine_options(data.get("engine_options"))
    fields["engine_options"] = options.to_dict()
    await _require_plugin_switch(options)
    try:
        async with transaction() as conn:
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext('looper.profile_fallbacks'))")
            runtime, model = await _parts(fields["runtime_id"], fields["model_id"], conn)
            check_profile_model(model)
            fields["agent_teams"] = (_agent_teams(data["agent_teams"]) if "agent_teams" in data
                                     else default_agent_teams(runtime))
            await model.check_available_runtime(runtime, fields["effort"])
            checked = AgentProfile("draft", fields["name"], runtime, model.model.id, fields["effort"],
                                   fields["agent_teams"], fields["custom_prompt"], fields["fallback_profile_id"],
                                   web_search=fields["web_search"], engine_options=options)
            check_engine_options(checked)
            await _check_fallbacks(conn, checked)
            profile_id = await db.insert_profile(fields, pool=conn)
    except asyncpg.UniqueViolationError:
        raise RegistryConflict(f"an Agent Profile named {fields['name']!r} already exists") from None
    return await _profile_answer(profile_id, manager_id=manager_id)


async def _profile_answer(profile_id: str, *, manager_id: str | None = None) -> dict[str, Any]:
    """The profile, and what registering it as it is should warn about (``profile_warnings``); with
    ``manager_id``, its usage only of that Manager's own (``registry_view``)."""
    from ..db import profile_registry as db

    row = await _existing_profile(profile_id)
    uses = await db.profile_usage(profile_id, manager_id=manager_id)
    models = await db.list_models(provider_id=row["provider"]["id"])
    return {"profile": profile_view(row, uses.get(profile_id, NOT_USED), models),
            "warnings": profile_warnings(_cost_profile(row, models))}


async def profile_views(rows: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """``profile_view`` of each profile row, keyed as given, priced like a launch."""
    from ..db import profile_registry as db

    models = await db.list_models() if rows else []
    return {key: profile_view(row, models=models) for key, row in rows.items()}


async def update_profile(profile_id: str, data: Any, *, manager_id: str | None = None,
                         operator: bool = False) -> dict[str, Any]:
    """Change an Agent Profile; the result is checked like a new one. ``manager_id``: as ``create_profile``'s.

    ``operator``: the caller is the operator. Only the operator moves a profile the task Manager uses onto a runtime
    without a shell sandbox (``task_manager_runtime.check_edit``, an ``OpError``)."""
    import asyncpg

    from ..db import profile_registry as db
    from ..db.connection import transaction

    data = _fields(data, _PROFILE_FIELDS)
    if not data:
        raise RegistryError(f"give at least one of {', '.join(_PROFILE_FIELDS)}")
    row = await _existing_profile(profile_id)
    _not_builtin(row, "profile")
    fields: dict[str, Any] = {}
    if "name" in data:
        fields["name"] = entry_name(data["name"], PROFILE_NAME_LABEL)
    if "effort" in data:
        fields["effort"] = _effort(data["effort"])
    if "agent_teams" in data:
        fields["agent_teams"] = _agent_teams(data["agent_teams"])
    if "web_search" in data:
        fields["web_search"] = data["web_search"]
    if "custom_prompt" in data:
        fields["custom_prompt"] = _custom_prompt(data["custom_prompt"])
    stored_options = EngineOptions.stored(row.get("engine_options"))
    options = stored_options
    if "engine_options" in data:
        options = _engine_options(data["engine_options"])
        fields["engine_options"] = options.to_dict()
        if options.dsh_plugins != stored_options.dsh_plugins:
            await _require_plugin_switch(options)
    for name in ("runtime_id", "model_id", "fallback_profile_id"):
        if name in data:
            fields[name] = data[name]
    try:
        async with transaction() as conn:
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext('looper.profile_fallbacks'))")
            runtime, model = await _parts(fields.get("runtime_id", row["runtime_id"]),
                                           fields.get("model_id", row["model_id"]), conn)
            await conn.execute("SELECT 1 FROM agent_profiles WHERE id = $1 FOR UPDATE", profile_id)
            current = await _existing_profile(profile_id, conn)
            if "model_id" in fields:
                check_profile_model(model, current["model_id"])
            if current["model_id"] != row["model_id"] or current["runtime_id"] != row["runtime_id"]:
                raise RegistryConflict("Agent Profile changed concurrently: reload it before updating")
            if "agent_teams" not in fields and runtime.type != current["runtime_type"]:
                fields["agent_teams"] = default_agent_teams(runtime)
            await model.check_available_runtime(runtime, fields.get("effort", current["effort"]))
            checked = AgentProfile(profile_id, fields.get("name", current["name"]), runtime,
                                   model.model.id, fields.get("effort", current["effort"]),
                                   fields.get("agent_teams", current["agent_teams"]),
                                   fields.get("custom_prompt", current["custom_prompt"]),
                                   fields.get("fallback_profile_id", current.get("fallback_profile_id")),
                                   web_search=fields.get("web_search", current.get("web_search", True)),
                                   engine_options=(options if "engine_options" in fields
                                                   else EngineOptions.stored(current.get("engine_options"))))
            if "engine_options" in fields or "runtime_id" in fields:
                check_engine_options(checked)
            await _check_fallbacks(conn, checked)
            roles = await _selected_roles(profile_id, conn, role_definitions=bool(checked.engine_options))
            check_roles(checked, roles)
            if "task_manager" in roles and runtime.id != current["runtime_id"]:
                from . import task_manager_runtime

                task_manager_runtime.check_edit(checked.name, runtime.type, operator=operator)
            await db.update_profile(profile_id, fields, pool=conn)
    except asyncpg.UniqueViolationError:
        raise RegistryConflict(f"an Agent Profile named {fields['name']!r} already exists") from None
    return await _profile_answer(profile_id, manager_id=manager_id)


async def deletable_profile(profile_id: str) -> dict[str, Any]:
    """The profile, when nothing keeps it from being deleted: selected nowhere
    (``RegistryConflict`` says where it is). Built-in profiles may be deleted once unused."""
    from ..db import profile_registry as db

    row = await _existing_profile(profile_id)
    if any(row.get("fallback_profile_id") == profile_id for row in await db.list_profiles()):
        raise RegistryConflict("this Agent Profile is a fallback target: remove those references first")
    used_by = (await db.profile_usage(profile_id)).get(profile_id)
    if used_by:
        how = ("; switch the Manager's session with /profile or start a new one with /new"
               if used_by.get("manager_session") else "")
        raise RegistryConflict(f"Agent Profile {row['name']!r} is selected by {usage_text(used_by)}: select "
                               f"another profile there first{how}")
    return row


async def delete_profile(profile_id: str) -> dict[str, Any]:
    import asyncpg

    from ..db import profile_registry as db, tasks as db_tasks

    row = await deletable_profile(profile_id)
    try:
        # A Planner's choice under a project without a list is on no list; one of a task that has not ended blocks
        # the deletion, one of an ended task goes with the profile. Checked and deleted under one lock.
        chosen = await db.delete_profile_unchosen(profile_id, [db_tasks.READY, *db_tasks.ACTIVE_STATUSES])
        if chosen:
            named = ", ".join(f"{t['title']!r} ({t['id']})" for t in chosen[:5])
            raise RegistryConflict(f"Agent Profile {row['name']!r} is chosen by the Planner of {len(chosen)} "
                                   f"task(s) that have not ended: {named}; clear the choice (looper_task_profile_set "
                                   "with a null profile_id, or define the role again without it) or wait for the "
                                   "task to end")
    except asyncpg.ForeignKeyViolationError as exc:  # referenced since it was checked
        if exc.constraint_name == "agent_profiles_fallback_profile_id_fkey":
            raise RegistryConflict("this Agent Profile is a fallback target: remove those references first") from None
        raise RegistryConflict(f"Agent Profile {row['name']!r} is still selected: select another profile there "
                               "first") from None
    return {"deleted": profile_id}
