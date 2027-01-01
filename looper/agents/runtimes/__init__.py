"""Agent runtimes: the layer that runs an agent's loop and tools (RFC decision 10).

A runtime type is code: one adapter per type, here. A runtime instance is a
registered row (``agent_runtimes``) of a type: the executable it runs and what
its last probe found. Every agent run goes through its runtime's adapter, so
the four tiers (Manager, Planner, Worker, Reviewer) never build a runtime's
command themselves. An adapter says:

- **what it can do** (``capabilities``, ``protocols``, ``auth_kinds``):
  which roles it can run (``ROLE_CAPABILITIES``), which LLM API protocols it
  speaks and which kinds of provider it can be started with;
- **how a provider is bound** (``bind_provider``): what points the run at
  its agent's LLM provider and model, beside the runtime's own flags;
- **how a run starts** (``resident_command``, ``run_command``,
  ``launch_args``, ``environment``): the argv, the environment, and the files
  it names (the system prompt file, the installed plugin directories, the MCP
  configuration), with the runtime's own **isolation** from the operator's
  personal configuration (``isolation_args``);
- **its stream** (``parse``, ``write_turn``, ``tool_summary``): its output as
  Looper's internal events, one user turn written to it, and a tool call in
  words for the task's activity. The internal event is Claude Code's
  stream-json event (``type`` ``system``/``assistant``/``user``/``result``...),
  which the recorder, the usage and context readings (``run_usage``) and the
  tiers read; another runtime's adapter translates its own events into it;
- **resident sessions** (``resident_session``, ``resume_args``): a process
  that stays up and takes one user turn at a time, and the arguments that make
  a new process resume a saved session;
- **cost** (``cost_source``, ``cost``, ``budget_error``): where a run's
  spend figure comes from with a provider (``CostSource``), the run's spend,
  and why a run stopped at its spend cap. Tokens priced at a provider's prices
  (``pricing.price_cost``) and the per-run soft cap Looper enforces itself
  (``pricing.cap_exceeded``, fed by internal ``usage`` events) are shared by
  every adapter;
- **its own login** (``login_problem``, ``after_run``, ``login_models``):
  why a run with the runtime's login cannot start now, what a run left wrong
  with the login, and the models the form suggests for it (Codex:
  ``codex_login``; Grok: ``grok_login``; both share ``linked_login``);
- **the project's instruction files** (``instruction_files``): which of the
  repository's ``CLAUDE.md`` and ``AGENTS.md`` a run is given, read by the
  runtime itself or put in its system prompt by Looper (``instructions``).

What the catalog and the project knowledge put in a run (plugin directories,
the MCP configuration, knowledge directories) is materialized by
``library.load_installed`` and ``knowledge.load_knowledge`` in Claude Code's
plugin format; ``launch_args`` turns it into flags. A runtime of another
format translates it at launch (Codex: ``codex.materialize``,
``codex.config_toml``; OMP: ``omp.overlay``, ``omp.mcp_config``; Grok:
``grok.config_toml``) and says in the run's record what it left out
(``launch_record``).

A runtime whose CLI runs one turn per process keeps the Manager's and a
Planner's session by resuming it on every turn (``per_turn.PerTurnSession``);
Grok keeps one process for it over ACP (``grok_acp``), per turn when it cannot.

The runtime types are declared by ``ADAPTERS``. Agy runs a single Worker or
Reviewer prompt through its ACP channel.
"""

from __future__ import annotations

import asyncio
import functools
import json
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from urllib.parse import urlsplit
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Protocol, runtime_checkable

from ... import child_env
from ..chat_scopes import LaunchMode
from ..system_prompt_mode import SystemPromptMode as SystemPromptMode
from .channel import RunChannel as RunChannel, StreamChannel as StreamChannel
from .channel import Fork, RunHandle

if TYPE_CHECKING:
    from ..profile_registry import LegacyProviderSpec as ProviderSpec
    from ..agent_settings import Launch
    from ..claude_cli import CapStop, ResidentTurn
    from ..failures import Evidence, Failure
    from ..run_usage import Price, Usage
    from .cancel import TurnCancel
    from .instructions import InstructionFile
    from .api.loop import TurnTools
    from .runner.turn import TurnLimits
    from .ttadk import TtadkProblem


class ApiFamily(str, Enum):
    """The wire format shared by protocols that use one provider model list."""

    ANTHROPIC = "anthropic"
    OPENAI = "openai"

    @property
    def label(self) -> str:
        return {self.ANTHROPIC: "Anthropic", self.OPENAI: "OpenAI"}[self]


def anthropic_root(base_url: str) -> str:
    """The endpoint root without a trailing ``/v1``: the form Claude Code and the presets save.

    Only the exact last path segment ``v1`` is dropped; ``/v1beta`` and ``/api/v1x`` stay.
    """
    root = base_url.rstrip("/")
    return root[:-3].rstrip("/") if root.rsplit("/", 1)[-1] == "v1" and urlsplit(root).path else root


def anthropic_url(base_url: str, resource: str) -> str:
    """``<root>/v1/<resource>`` for an anthropic-messages endpoint, whether or not the saved base_url ends in /v1."""
    return f"{anthropic_root(base_url)}/v1/{resource}"


class ApiProtocol(str, Enum):
    """The LLM API an agent's requests speak; a runtime speaks some, a provider serves some."""

    ANTHROPIC_MESSAGES = "anthropic-messages"
    OPENAI_RESPONSES = "openai-responses"
    OPENAI_CHAT = "openai-chat"

    @property
    def family(self) -> ApiFamily:
        return ApiFamily.ANTHROPIC if self is self.ANTHROPIC_MESSAGES else ApiFamily.OPENAI

    @property
    def label(self) -> str:
        return {self.ANTHROPIC_MESSAGES: "Anthropic Messages", self.OPENAI_RESPONSES: "OpenAI Responses",
                self.OPENAI_CHAT: "OpenAI Chat Completions"}[self]


class ModelPath(str, Enum):
    """How a runtime reaches a model's protocol."""

    DIRECT = "direct"
    TRANSLATED = "translated"


def model_path(adapter: RuntimeAdapter, protocol: ApiProtocol) -> ModelPath | None:
    if protocol in adapter.protocols:
        return ModelPath.DIRECT
    if protocol in adapter.translated_protocols:
        return ModelPath.TRANSLATED
    return None


class AuthKind(str, Enum):
    """How a provider authenticates: a runtime type's own login, or an API key Looper stores."""

    OAUTH = "oauth"
    API_KEY = "api_key"


class Launcher(str, Enum):
    """How a registered runtime starts its tool."""

    NATIVE = "native"
    TTADK = "ttadk"


class VendorType(str, Enum):
    """An account's vendor, independent of its display name and endpoint URLs."""

    GLM_BIGMODEL = "glm-bigmodel"
    GLM_ZAI = "glm-zai"
    DEEPSEEK = "deepseek"
    KIMI_MOONSHOT_CN = "kimi-moonshot-cn"
    KIMI_MOONSHOT = "kimi-moonshot"
    CPA = "cpa"
    OPENCODE = "opencode"
    SUB2API = "sub2api"
    CLAUDE_SUBSCRIPTION = "claude-subscription"
    CODEX_LOGIN = "codex-login"
    GROK_LOGIN = "grok-login"
    CURSOR_LOGIN = "cursor-login"
    COCO_LOGIN = "coco-login"
    AGY_LOGIN = "agy-login"
    ACP_COMMAND = "acp-command"
    CUSTOM = "custom"

    @property
    def oauth_runtime_type(self) -> str | None:
        return _LOGIN_VENDORS.get(self, (None, None))[0]

    @property
    def login_protocol(self) -> ApiProtocol | None:
        return _LOGIN_VENDORS.get(self, (None, None))[1]

    @property
    def auth_kind(self) -> AuthKind:
        return AuthKind.OAUTH if self.oauth_runtime_type else AuthKind.API_KEY


_LOGIN_VENDORS = {
    VendorType.CLAUDE_SUBSCRIPTION: ("claude-code", ApiProtocol.ANTHROPIC_MESSAGES),
    VendorType.CODEX_LOGIN: ("codex", ApiProtocol.OPENAI_RESPONSES),
    VendorType.GROK_LOGIN: ("grok", ApiProtocol.OPENAI_RESPONSES),
    # As for Grok login, this protocol is used only for pairing, not for requests.
    VendorType.CURSOR_LOGIN: ("cursor-agent", ApiProtocol.OPENAI_RESPONSES),
    # This protocol is used only for pairing, not for requests.
    VendorType.COCO_LOGIN: ("coco", ApiProtocol.OPENAI_RESPONSES),
    # This protocol is used only for pairing, not for requests.
    VendorType.AGY_LOGIN: ("agy", ApiProtocol.OPENAI_RESPONSES),
    VendorType.ACP_COMMAND: ("acp", ApiProtocol.OPENAI_RESPONSES),
}


class Capability(str, Enum):
    """What a runtime can do; ``ROLE_CAPABILITIES`` says which of these each role needs.

    MID_TURN_INPUT is verified only for the non-hosted ResidentClaude stream-json
    session: queued input joins the running turn after its current tool returns.
    Wiring must check the session kind as well as this capability; keeper- and
    runner-hosted sessions are unverified.
    """

    RUN = "run"  # one run of a prompt, which takes more user turns while it runs (a Worker, a Reviewer)
    STEER = "steer"  # a Worker or Reviewer run takes the Planner's messages while it works, through the runtime's own protocol (RunChannel)
    RESIDENT_SESSION = "resident_session"  # a process that stays up between user turns (the Manager, a Planner)
    RESUME = "resume"  # a new process continues a saved session (the Manager, a Planner)
    STRUCTURED_OUTPUT = "structured_output"  # the runtime enforces a reply schema itself
    CLAUDE_PLUGINS = "claude_plugins"  # it loads Claude Code plugins and skills from a directory
    MCP = "mcp"  # it loads the MCP servers Looper gives it
    ADD_DIRS = "add_dirs"  # it reads extra directories (project knowledge)
    COMPACTION_EVENTS = "compaction_events"  # it reports context compactions
    MID_TURN_INPUT = "mid_turn_input"  # queued input joins the running resident turn after its current tool returns
    HEADLESS_COMPACTION = "headless_compaction"  # /compact on a resumed resident session reports compact_boundary
    AUTONOMOUS_TURNS = "autonomous_turns"  # it runs a turn of its own when background work ends, and says so
    READ_TOOLS = "read_tools"  # it can run with only the tools that read (OMP's --tools), keeping its MCP tools
    COST_REPORT = "cost_report"  # it reports what a run cost
    # It can run with no tool at all: no built-in tool, MCP server, plugin, skill or command (the processor's runs),
    # as checked on a real run (its init lists no tool and no MCP server).
    NO_TOOLS = "no_tools"


class ImageInput(str, Enum):
    """How a runtime's model looks at an image file (a chat attachment)."""

    NONE = "none"
    READ_TOOL = "read_tool"


class ReadOnly(str, Enum):
    """How a run that must not change files (``Launch.read_only``, a Planner's) is kept from changing them."""

    PERMISSIONS = "permissions"  # the runtime refuses the tools and commands that would, and reports each refusal
    SANDBOX = "sandbox"  # its sandbox fails the commands and edits that would; nothing is reported as refused
    TOOLS = "tools"  # it runs with reading tools only (no shell, no write tool); nothing is refused, so nothing is reported
    CHECK = "check"  # it cannot: the Planner compares the task directory before and after each turn


class RoomPush(str, Enum):
    """How a running Worker or Reviewer gets its room messages while it runs."""

    NONE = "none"
    USER_TURN = "user_turn"  # run_input; folded in at a tool result
    STEER = "steer"  # Launch.steers; steered into the run's turn and acknowledged by the runtime
    RUNNER = "runner"  # hosted steer; steer_applied/steer_dropped receipts name the delivery's message_id


class ResidentTransport(str, Enum):
    """How a runtime serves the Manager's and a Planner's session (``RuntimeAdapter.resident_transport``)."""

    PER_TURN = "per_turn"  # one process per turn, resuming the session (``per_turn.PerTurnSession``)
    ACP = "acp"  # one process for the session, speaking the Agent Client Protocol (``grok_acp.AcpGrok``)


class CostSource(str, Enum):
    """Where a run's cost comes from: what the runtime reported, or its tokens at the provider's prices."""

    RUNTIME = "runtime"
    PROVIDER_PRICE = "provider_price"


# What each role needs of its runtime. The Manager and a Planner keep one process per session and resume it
# after a restart; a Worker or Reviewer runs once, taking the Planner's steering while it runs; the processor runs
# once with no tools, over messages other people wrote.
ROLE_CAPABILITIES: Mapping[str, frozenset[Capability]] = {
    "manager": frozenset({Capability.RESIDENT_SESSION, Capability.RESUME}),
    "planner": frozenset({Capability.RESIDENT_SESSION, Capability.RESUME}),
    "worker": frozenset({Capability.RUN}),
    "explorer": frozenset({Capability.RUN}),
    "reviewer": frozenset({Capability.RUN}),
    "processor": frozenset({Capability.RUN, Capability.NO_TOOLS}),
    # The advisor and its judge run once with no tools, over a request another run wrote (the advisor RFC).
    "advisor": frozenset({Capability.RUN, Capability.NO_TOOLS}),
    "advice_check": frozenset({Capability.RUN, Capability.NO_TOOLS}),
    # The leads check runs once with no tools, over what an extraction found and its messages.
    "leads_check": frozenset({Capability.RUN, Capability.NO_TOOLS}),
    # The outbound review runs once with no tools, over an action another run proposed (the outbound-review RFC).
    "outbound_check": frozenset({Capability.RUN, Capability.NO_TOOLS}),
    # Vault text is read only in a private run with no tool.
    "memory_draft": frozenset({Capability.RUN, Capability.NO_TOOLS}),
    "memory_retro": frozenset({Capability.RUN, Capability.NO_TOOLS}),
    "chat_router": frozenset({Capability.RUN, Capability.NO_TOOLS}),
}


class ResultShape(str, Enum):
    """What a role hands back, which a runtime must have been verified to deliver (``result_shapes``).

    A capability says what a runtime can do; a shape says which of the ways Looper reads a run's result it has
    been checked against. A role needs one shape (``ROLE_RESULT_SHAPES``).
    """

    MANAGER_TURNS = "manager_turns"  # the Manager's resident session
    TASK_MANAGER_TURNS = "task_manager_turns"  # a task's own Manager session
    PLANNER_TURNS = "planner_turns"  # a Planner's resident session
    WORK_RUN = "work_run"  # one run that works with tools and ends with its report (a Worker, an Explorer)
    REVIEW_RUN = "review_run"  # one run that ends with a review verdict (a Reviewer)
    REPLY_TEXT = "reply_text"  # a spawned run's one final text reply, which the role's own parser reads
    EXTRACTION = "extraction"  # the processor's run over a batch of messages, read as extracted items


ROLE_RESULT_SHAPES: Mapping[str, ResultShape] = {
    "manager": ResultShape.MANAGER_TURNS,
    "task_manager": ResultShape.TASK_MANAGER_TURNS,
    "planner": ResultShape.PLANNER_TURNS,
    "worker": ResultShape.WORK_RUN,
    "explorer": ResultShape.WORK_RUN,
    "reviewer": ResultShape.REVIEW_RUN,
    "processor": ResultShape.EXTRACTION,
    "leads_check": ResultShape.EXTRACTION,
    "advisor": ResultShape.REPLY_TEXT,
    "advice_check": ResultShape.REPLY_TEXT,
    "outbound_check": ResultShape.REPLY_TEXT,
    "memory_draft": ResultShape.REPLY_TEXT,
    "memory_retro": ResultShape.REPLY_TEXT,
    "chat_router": ResultShape.REPLY_TEXT,
}


def serves_role(adapter: "RuntimeAdapter", role: str) -> bool:
    """False when ``adapter`` declares the shapes it was verified for and ``role``'s shape is not among them.

    Capabilities (``ROLE_CAPABILITIES``) are checked separately, against the stored runtime."""
    return adapter.result_shapes is None or ROLE_RESULT_SHAPES[role] in adapter.result_shapes


def served_roles(adapter: "RuntimeAdapter") -> tuple[str, ...] | None:
    """The roles ``adapter``'s shapes allow, in role order; None when it declares no limit."""
    if adapter.result_shapes is None:
        return None
    return tuple(role for role in ROLE_RESULT_SHAPES if serves_role(adapter, role))


# The roles whose runs have tools: every role but the processor. A profile chosen for all of them at once (the
# shared defaults) or as another profile's fallback is checked against these; a profile is checked for the processor
# where it is chosen for it (its role, in a project, by a schedule) and again when the processor launches.
TOOL_ROLES = ("manager", "planner", "worker", "reviewer")


@dataclass(frozen=True)
class ManagedHooks:
    """Hooks the machine's administrator set for a runtime (its managed settings), which no launch flag turns off: they
    run in every run, a processor's too, and see what it is given (a UserPromptSubmit hook gets the prompt)."""

    source: str  # the managed settings file
    events: tuple[str, ...]  # the hook events it sets; () when the file could not be read
    readable: bool = True

    def view(self) -> dict[str, Any]:
        return {"source": self.source, "events": list(self.events), "readable": self.readable}


@dataclass(frozen=True)
class RunCost:
    """A run's tokens and dollars, and where the dollars come from."""

    usage: Usage
    source: CostSource


@dataclass(frozen=True)
class ProviderBinding:
    """What points a run at its agent's provider and model, beside the runtime's own flags: arguments, variables
    set in its environment and variables removed from the environment it inherits (``unset``). ``env`` may hold
    the provider's API key: it goes into the subprocess environment only, never into a record or a log."""

    args: tuple[str, ...] = ()
    env: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    unset: tuple[str, ...] = ()


@dataclass(frozen=True)
class Probe:
    """What probing a runtime found: its version and capabilities, or why it could not be probed."""

    version: str | None
    capabilities: frozenset[Capability]
    error: str | None = None


class StopMethod(str, Enum):
    """How a user's stop ended a running turn: a runtime's control request, its cancel, or killing the process."""

    CONTROL = "control"
    CANCEL = "cancel"
    KILL = "kill"


@runtime_checkable
class InProcessTools(Protocol):
    """A session whose next turn calls platform tools inside the service process."""

    def set_turn_tools(self, tools: Any) -> None: ...


@runtime_checkable
class ReportsContext(Protocol):
    """A resident session that asks its owner to hand over its full context."""

    @property
    def context_tokens(self) -> int | None: ...
    @property
    def context_limit(self) -> int: ...
    @property
    def context_full(self) -> bool: ...


@runtime_checkable
class MidTurnInput(Protocol):
    """A verified resident transport that can admit input to its running user turn.

    Check ``Capability.MID_TURN_INPUT`` too. True confirms consumption by the
    current turn. False leaves the normal queue in charge. A written input can
    reserve its native next turn by ``message_id``; that caller must claim it
    without writing a second prompt. Otherwise withdraw or isolate it before
    retrying. Write failures propagate.
    Keeper- and runner-hosted sessions have not verified this contract.
    """

    async def write_mid_turn(self, text: str, *, message_id: str | None = None) -> bool: ...


class ResidentSession(Protocol):
    """The Manager's or a Planner's session on a runtime, as the tiers drive it (``RuntimeAdapter.resident_session``):
    ``start`` with a command, then one ``run_turn`` per user turn, ``stop``; ``stale`` when it must start over.
    Claude Code keeps one process for it (``claude_cli.ResidentClaude``), Grok one over ACP (``grok_acp.AcpGrok``),
    Codex and OMP one process per turn (``per_turn.PerTurnSession``: ``codex.ResidentCodex``, ``omp.ResidentOmp``;
    ``grok.ResidentGrok`` is Grok's fallback)."""

    @property
    def label(self) -> str: ...
    @property
    def started(self) -> bool: ...
    @property
    def idle(self) -> bool:
        """Whether the runtime can prove that no turn or background work remains."""
        return False
    @property
    def command(self) -> list[str]: ...
    @property
    def pid(self) -> int | None: ...
    @property
    def totals(self) -> Usage: ...
    @property
    def shares_bridge(self) -> bool: ...  # False unless the runtime's turns share one bridge process with the owner
    @property
    def can_interrupt(self) -> bool: ...  # Whether the runtime ends a turn on request (a user's stop is offered)
    def stale(self, signature: Any) -> bool: ...
    async def start(self, command: list[str], *, cwd: str, signature: Any, env: dict[str, str] | None = None,
                    totals: Usage | None = None, autonomous: Callable[[Any], Awaitable[Any]] | None = None,
                    price: Price | None = None) -> None: ...
    async def run_turn(self, text: str, on_event: Callable[[dict[str, Any]], Awaitable[None]], *,
                       tag: Any = None, stop: Callable[[], CapStop | None] | None = None,
                       cancel: TurnCancel | None = None) -> ResidentTurn: ...
    async def stop(self, *, kill: bool = False) -> None: ...
    async def try_stop_if_idle(self) -> bool:
        """Close only a provably quiescent resident, claiming it before the first await.

        Owners serialize this with admission, start and reset. Unknown runtimes
        retain their process; per-turn adapters have no resident to reclaim.
        """
        return False
    # A wrapper over the running turn's ``cancel`` (request it, await the turn's end); None: no turn running
    async def interrupt(self) -> StopMethod | None: ...


class RuntimeUnsupported(ValueError):
    """The runtime cannot do what was asked of it (yet)."""

    def __init__(self, message: str, *, field: str | None = None) -> None:
        super().__init__(message)
        self.field = field


class ReadOnlyNotEnforced(RuntimeUnsupported):
    """The runtime cannot enforce the read-only boundary."""

    reason = "read_only_not_enforced"


@dataclass(frozen=True)
class PromptBlock:
    """One ordered prompt input: Looper's full text, or a runtime-owned part's explanation."""

    name: str
    owner: Literal["looper", "runtime"]
    text: str | None
    note: str


def runtime_prompt_text(launch: Launch, looper_prompt: str, *prefixes: str, keep_empty: bool = True) -> str:
    """Keep adapter notes before the harness, while a profile's custom text stays first.

    Empty custom text preserves the existing files byte for byte. A recorded
    prompt which does not start with this profile's text is left intact (consults).
    """
    custom = launch.profile.custom_prompt.strip()
    first = ""
    if custom and (looper_prompt == custom or looper_prompt.startswith(custom + "\n\n")):
        first, looper_prompt = custom + "\n\n", looper_prompt[len(custom):].removeprefix("\n\n")
    parts = [part for part in prefixes if part]
    if looper_prompt or keep_empty:
        parts.append(looper_prompt)
    return first + "\n\n---\n\n".join(parts)


@dataclass(frozen=True)
class LoadedSources:
    """What a launch's agent can use from the catalog, as its runtime really loads it: MCP servers by name (Looper's
    own included when given) and skills by name. Nothing a runtime leaves out or was not checked to load."""

    mcp_servers: tuple[str, ...] = ()
    skills: tuple[str, ...] = ()


def library_mcp_servers(library: Any) -> dict[str, dict[str, Any]]:
    """The MCP servers of a run's ``--mcp-config`` file (``mcp.write_config``), by name, in Claude Code's shape."""
    if not library.mcp_config:
        return {}
    return dict(json.loads(Path(library.mcp_config).read_text(encoding="utf-8")).get("mcpServers") or {})


def plugin_skills(directories: Sequence[str | Path]) -> tuple[str, ...]:
    """The skills of plugin directories: each ``skills/<name>/SKILL.md``, named ``<name>``."""
    return tuple(sorted({skill.name for directory in map(Path, directories)
                         for skill in ((Path(directory) / "skills").iterdir()
                                       if (Path(directory) / "skills").is_dir() else ())
                         if (skill / "SKILL.md").is_file()}))


class RuntimeAdapter(ABC):
    """One runtime type. Instances are stateless; ``ADAPTERS`` holds one per type."""

    type: ClassVar[str]
    label: ClassVar[str]  # how the dashboard names the type
    default_executable: ClassVar[str]
    capabilities: ClassVar[frozenset[Capability]]
    image_input: ClassVar[ImageInput] = ImageInput.NONE
    # The result shapes it was verified for (a role needs one, ``ROLE_RESULT_SHAPES``); None leaves
    # ROLE_CAPABILITIES to decide.
    result_shapes: ClassVar[frozenset[ResultShape] | None] = None
    # Runs and calls tools inside looper serve, with no executable to find or probe.
    in_process: ClassVar[bool] = False
    # A resident session whose model requests per turn are limited by the role's max_turns (``turn_request_cap``):
    # the runner runtimes and the API runtime. The others pass max_turns on as a CLI flag, or ignore it.
    caps_turn_requests: ClassVar[bool] = False
    platform_tools_in_process: ClassVar[bool] = False
    # Verified launch modes; narrower modes must be declared explicitly by each runtime.
    launch_modes: ClassVar[frozenset[LaunchMode]] = frozenset({LaunchMode.FULL})
    # Worker, Reviewer and consult runs use hosted_run instead of their own process. Their platform tools
    # are passed in process by the caller, without an MCP entry.
    hosts_runs: ClassVar[bool] = False
    can_fork_consult: ClassVar[bool] = False
    # Whether this adapter can build a bridge-free, read-only resident side-run launch (EMPTY_LIBRARY,
    # Access.READ_ONLY) for independent manager.background and gate overrides.
    can_side_run: ClassVar[bool] = True
    # Whether a standalone, tool-bearing child can start through run_command.
    tool_run_command: ClassVar[bool] = True
    # Whether an explorer child specifically can start through run_command when tool_run_command is False.
    explorer_run_command: ClassVar[bool] = False
    # Its usage events come while a run goes on (each model request, message or step), so the dashboard shows the
    # run's tokens per minute; False: they come only when a turn ends (Codex, Coco, Cursor), or it is not known.
    streams_usage: ClassVar[bool] = False
    # Its resident stream reports request-local input context via request_context. Turn/session token totals
    # (including Codex's codex_usage) cannot measure this. Unknown size must preserve resume without this signal.
    reports_request_context: ClassVar[bool] = False
    # Its resident session's stream reports every compaction of the session's context (``system`` /
    # ``compact_boundary``), so the Manager knows when the session lost what its earlier turns showed. Not a
    # ``Capability``: those are stored with each runtime row (``agent_runtimes.capabilities``, whose CHECK lists them)
    # and stand for a run's stream, as Grok's COMPACTION_EVENTS does while its ACP resident session reports none.
    resident_compaction_events: ClassVar[bool] = False
    # It runs a hook Looper gives it before each tool call and does not run a call the hook denies
    # (``Launch.tool_hook``, the outbound review). Not a ``Capability``, like the flag above.
    tool_hook: ClassVar[bool] = False
    # Its shell can run inside an OS-level sandbox that Looper configures and reads back (the task Manager's direct
    # session). Not a ``Capability``, like the flag above.
    shell_sandbox: ClassVar[bool] = False
    # Looper can start a task's own Manager session on it (the launch path, as opposed to a profile that merely
    # passes the role's capability check). Only Claude Code has that path today.
    task_manager_launch: ClassVar[bool] = False
    protocols: ClassVar[frozenset[ApiProtocol]]
    # Reachable only through Looper's local translating gateway.
    translated_protocols: ClassVar[frozenset[ApiProtocol]] = frozenset()
    # The provider auth kinds it can be started with now; OAUTH is the type's own login.
    auth_kinds: ClassVar[frozenset[AuthKind]]
    launchers: ClassVar[frozenset[Launcher]] = frozenset({Launcher.NATIVE})
    ttadk_tool: ClassVar[str | None] = None
    ttadk_runtime_name: ClassVar[str | None] = None
    # Exact model ids when this runtime restricts them; None leaves the provider's catalog authoritative.
    supported_models: ClassVar[frozenset[str] | None] = None
    # None uses the registry's shared effort levels; a tuple is this adapter's exact choices.
    effort_levels: ClassVar[tuple[str, ...] | None] = None
    # Loads the local DSH plugins an Agent Profile's engine options name (``engine_options``): only the DSH runtime,
    # and only on its sdk entry.
    supports_plugins: ClassVar[bool] = False
    isolation_id: ClassVar[str]  # names its isolation flags in each run's record
    # The environment variables its provider binding owns: a provider's own variables (``ProviderSpec.env``)
    # cannot set them.
    provider_env_owned: ClassVar[frozenset[str]] = frozenset()
    # Whether a run reads more user turns while it runs (``write_turn`` after the prompt): a forwarded message, a
    # Planner's nudge, an agent room reminder. A runtime that reads only its prompt has False.
    run_input: ClassVar[bool] = False
    room_push: ClassVar[RoomPush] = RoomPush.NONE
    # Whether an accepted room delivery may be confirmed without a runtime receipt after a bounded wait.
    room_receipt_fallback: ClassVar[bool] = True
    keepable: ClassVar[bool] = False  # a keeper may hold its run across a control-plane restart
    # Enable only when recorded CLI samples and stand-in streams pin down its first model event.
    first_event_known: ClassVar[bool] = False
    # How it keeps a run that must not change files from changing them (``Launch.read_only``).
    read_only: ClassVar[ReadOnly] = ReadOnly.CHECK
    # Whether a research launch can be started without the checkout's own configuration (skills, rules, hooks,
    # instruction files). A runtime that always loads that configuration cannot run a research task.
    research_ignores_project: ClassVar[bool] = True
    # Whether a run priced by the runtime's own figure (``CostSource.RUNTIME``) stops at its per-run spend cap:
    # Claude Code's does (``--max-budget-usd``); a runtime that reports its cost only when a run ends has no cap.
    runtime_cost_capped: ClassVar[bool] = True
    can_replace_system_prompt: ClassVar[bool] = False
    # Whether its usage never splits cache writes by duration and its writes have one price (DSH): a cost at its
    # provider's prices is then exact without the split. False for every other runtime.
    cache_writes_untimed: ClassVar[bool] = False
    # Whether a launch with no tool (``Launch.no_tools``) replaces the system prompt although a launch with tools
    # cannot: the runtime's own prompt describes tools the run does not have. A narrower claim than
    # ``can_replace_system_prompt``, which also decides a Manager's, Planner's or Worker's mode (``can_replace_for``).
    replaces_prompt_without_tools: ClassVar[bool] = False
    # Its runs load the operator's personal configuration (they keep the operator's HOME), and nothing turns that off.
    loads_operator_config: ClassVar[bool] = False
    # How its resident sessions run. A runtime with ACP falls back to a process per turn when it cannot serve one.
    resident_transport: ClassVar[ResidentTransport] = ResidentTransport.PER_TURN
    # Whether its resident session ends a turn on request (Claude Code's control interrupt, Grok's ACP cancel), so
    # the user can stop the Manager's reply. A session run per turn has no such channel: a stop is refused, never
    # turned into a kill (``ResidentSession.can_interrupt`` says it of a running session).
    can_interrupt: ClassVar[bool] = False
    # Connectivity-probe defaults when a launch's provider sets no explicit base_url (network_pause.endpoint).
    probe_env_vars: ClassVar[tuple[str, ...]] = ("OPENAI_BASE_URL", "ANTHROPIC_BASE_URL")
    default_probe_url: ClassVar[str | None] = None
    oauth_probe_url: ClassVar[str | None] = None

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Every adapter's ``environment`` comes out without the knowledge vault's variables (``OBS_*``), whichever
        layer set them (Agent settings, a provider's variables). Wrapped here once, so a runtime added later has it
        too; an adapter that extends another one (Coco, the DSH and pi runners) is wrapped again, which is harmless."""
        super().__init_subclass__(**kwargs)
        own = cls.__dict__.get("environment")
        if own is None or getattr(own, "vault_free", False):
            return

        @functools.wraps(own)
        def environment(self: RuntimeAdapter, launch: Launch) -> dict[str, str]:
            env = child_env.without_vault(own(self, launch))
            from .. import credential_broker
            from ..llmrec import LlmrecRoute, RouteKind, no_proxy

            llmrec_route = getattr(launch, "llmrec", None)
            if isinstance(llmrec_route, LlmrecRoute):
                no_proxy(env)
            broker_route = credential_broker.resolve_route_for_launch(launch, runtime_type=self.type)
            if broker_route is not None:
                if self.type == "dsh":
                    env.pop("NODE_OPTIONS", None)
                elif self.type == "agy":
                    env.pop("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", None)
                base_url_override = (
                    llmrec_route.url
                    if isinstance(llmrec_route, LlmrecRoute) and llmrec_route.kind is RouteKind.RECORD
                    else None
                )
                return credential_broker.apply_broker_env(
                    env,
                    runtime_type=self.type,
                    route=broker_route,
                    protocol=broker_route.protocol,
                    base_url_override=base_url_override,
                )
            return env

        environment.vault_free = True  # type: ignore[attr-defined]
        cls.environment = environment  # type: ignore[method-assign]

    def is_model_event(self, event: Mapping[str, Any]) -> bool:
        """A response or nonzero token usage; launcher initialization alone is not evidence."""
        if event.get("type") == "result":
            from ..run_usage import reported_totals

            usage = reported_totals(dict(event)).to_dict()
            return any(value and value > 0 for name, value in usage.items() if name != "cost_usd")
        if event.get("type") == "usage":
            from ..run_usage import Usage

            return any(value > 0 for name, value in Usage.from_dict(event.get("usage")).to_dict().items()
                       if name != "cost_usd")
        if event.get("is_error") or event.get("error"):
            return False
        kind = event.get("type")
        if kind == "assistant":
            message = event.get("message")
            if isinstance(message, Mapping):
                if message.get("model") == "<synthetic>":
                    return False
                model, content = message.get("model"), message.get("content")
                return (isinstance(model, str) and bool(model.strip())) or (
                    isinstance(content, list) and any(isinstance(block, Mapping) and
                        block.get("type") in {"text", "thinking", "tool_use"} for block in content))
        return False

    def reported_model(self, event: Mapping[str, Any]) -> str | None:
        """Only model identifiers actually reported by the runtime; normalized requested models are unknown."""
        return None

    # --- Registration ---

    @abstractmethod
    def probe(self, executable: str) -> Probe:
        """The version and capabilities of ``executable``; never a model call."""

    def auth_kinds_for(self, launcher: Launcher) -> frozenset[AuthKind]:
        return self.auth_kinds

    def ttadk_problem(self) -> TtadkProblem | None:
        """A local TTADK configuration problem to reject before starting a process."""
        return None

    def probe_for(self, executable: str, launcher: Launcher) -> Probe:
        if launcher is Launcher.NATIVE:
            return self.probe(executable)
        return Probe(None, self.capabilities, f"{self.label} cannot be launched through {launcher.value}")

    def read_only_for(self, capabilities: frozenset[Capability]) -> ReadOnly:
        """How a read-only run is kept read-only with a runtime of these (probed) ``capabilities``."""
        return self.read_only

    def capabilities_for(self, version: str | None) -> frozenset[Capability]:
        """What a probed version can do; every version of the type, unless the adapter says otherwise."""
        return self.capabilities

    # --- The launch ---

    def llmrec_upstream(self, launch: Launch) -> str | None:
        """The real model base URL; None means this launch is not covered by request recording."""
        return None

    def probe_url(self, launch: Launch) -> str | None:
        """Model API URL to probe for reachability (TCP/TLS only; never sends a request or credentials)."""
        profile = getattr(launch, "profile", None)
        provider = getattr(profile, "provider", None)
        url = getattr(provider, "base_url", None) or ""
        if url:
            return url
        resolved = getattr(profile, "resolved_model", None)
        endpoint = getattr(resolved, "endpoint", None)
        if endpoint is not None and getattr(endpoint, "base_url", None):
            return endpoint.base_url
        settings = getattr(launch, "settings", None)
        raw_env = getattr(settings, "env", None) or ()
        env = dict(raw_env) if raw_env else {}
        provider_env = dict(getattr(provider, "env", None) or ())
        merged_env = {**provider_env, **env}
        protocols = getattr(provider, "protocols", None) or self.protocols
        model = getattr(resolved, "model", None)
        model_protocol = getattr(model, "protocol", None)
        is_anthropic = model_protocol is ApiProtocol.ANTHROPIC_MESSAGES or (
            model_protocol is None and ApiProtocol.ANTHROPIC_MESSAGES in protocols
        )
        env_vars = self.probe_env_vars
        if env_vars == RuntimeAdapter.probe_env_vars and is_anthropic:
            env_vars = ("ANTHROPIC_BASE_URL", "OPENAI_BASE_URL")
        for variable in env_vars:
            if merged_env.get(variable):
                return merged_env[variable]
        auth = getattr(provider, "auth", None)
        if auth is AuthKind.OAUTH:
            return self.oauth_probe_url
        if self.default_probe_url:
            return self.default_probe_url
        if is_anthropic:
            return "https://api.anthropic.com"
        if model_protocol is not None or protocols:
            return "https://api.openai.com"
        return None

    def api_model(self, model: str) -> str:
        """The model name this runtime sends to the provider's API for ``model``; verbatim by default."""
        return model

    def check_pairing(self, provider: ProviderSpec, model: str, effort: str | None = None, *,
                      executable: str | None = None, launcher: Launcher = Launcher.NATIVE) -> None:
        """Additional configuration rules, without requiring or reading a provider key; none by default."""
        return None

    @abstractmethod
    def prompt_blocks(self, launch: Launch, looper_prompt: str, *, cwd: str | Path | None = None) -> list[PromptBlock]:
        """The ordered system inputs, including injected project files when ``cwd`` is known, using the same
        text layout as the real command's files."""

    @abstractmethod
    def isolation_args(self, cwd: str | Path) -> list[str]:
        """The flags that keep the operator's personal configuration out of a run in ``cwd``."""

    @abstractmethod
    def bind_provider(self, provider: ProviderSpec, model: str, effort: str) -> ProviderBinding:
        """Bind the loader's exact endpoint and singleton model catalog, with its launch-only key.

        ``ResolvedModel`` checks runtime compatibility before producing this input; adapters never select
        another endpoint or model from the account. Raises ``RuntimeUnsupported`` when it cannot bind.
        """

    @abstractmethod
    def launch_args(self, launch: Launch) -> list[str]:
        """The flags of an agent's settings, installed items, knowledge and provider binding."""

    @abstractmethod
    def environment(self, launch: Launch) -> dict[str, str]:
        """The subprocess environment: ``child_env.inherited()`` with the run's own variables; never the server's whole
        environment."""

    @abstractmethod
    def resident_command(self, executable: str, *, cwd: str | Path, prompt_file: Path, launch: Launch,
                         max_turns: int = 0) -> list[str]:
        """A resident process's command, without resuming a session (``resume_args``)."""

    @abstractmethod
    def resume_args(self, session_id: str) -> list[str]:
        """What makes a resident process continue ``session_id``."""

    @abstractmethod
    def run_command(self, executable: str, *, cwd: str | Path, prompt_file: Path, launch: Launch,
                    max_turns: int = 0, session_dir: Path | None = None) -> list[str]:
        """A one-off run's command; its prompt and later user turns come on stdin. With ``session_dir`` a runtime
        that keeps no session for a run (``--ephemeral``, ``--no-session``) keeps it there, so it can be resumed
        later (the agent room's consults); Claude Code keeps every run's session in its own place."""

    def steer_command(self, executable: str, *, cwd: str | Path, prompt_file: Path, launch: Launch,
                      max_turns: int = 0, session_dir: Path | None = None) -> list[str]:
        """The command of a run that can be steered; arguments have the same meaning as ``run_command``."""
        raise RuntimeUnsupported(f"a {self.label} run cannot be steered")

    def hosted_run(self, executable: str, *, cwd: str | Path, prompt_file: Path, launch: Launch,
                   max_turns: int, timeout_s: int, session_dir: Path | None, tools: TurnTools | None,
                   limits: Callable[[], Awaitable[TurnLimits]], fork: Fork | None = None) -> RunHandle:
        """The run as a hosted session, only when hosts_runs; never falls back to a process.

        Raises RuntimeUnsupported when this launch cannot be hosted.
        """
        raise RuntimeUnsupported(f"a {self.label} run cannot be hosted in a runner session")

    def run_channel(self, process: asyncio.subprocess.Process, *, launch: Launch, cwd: str | Path,
                    session_dir: Path | None = None, prompt_file: Path | None = None, max_turns: int = 0) -> RunChannel:
        """How the Worker talks to ``process``, started from ``run_command`` (or ``steer_command`` when
        ``launch.steers``). ``prompt_file`` is the immutable Looper instruction prompt for runtimes
        that deliver instructions on stdin. ``max_turns`` bounds model responses on transports that emulate it."""
        return StreamChannel(self, process, model=launch.model)

    def kept_session_dir(self, command: Sequence[str]) -> Path | None:
        """Where a finished run started with ``command`` kept its session itself, for a runtime that keeps it in a
        place the command names (``consult_command``'s ``session_dir``); None for the others."""
        return None

    def consult_command(self, executable: str, *, cwd: str | Path, prompt_file: Path, launch: Launch,
                        session_id: str, session_dir: Path | None, fork_dir: Path, max_turns: int = 0) -> list[str]:
        """A run (a ``read_only`` launch) that resumes a fork of a finished run's session ``session_id``, which the
        run kept in ``session_dir`` (a runtime that keeps sessions itself has none), into ``fork_dir``, so the
        original stays as it was; its prompt comes on stdin. Raises ``RuntimeUnsupported`` when it cannot."""
        raise RuntimeUnsupported(f"a {self.label} run cannot resume another run's session")

    # --- Sessions and the stream ---

    def instructions_changed(self, command: list[str], *, label: str, session_id: str) -> bool:
        """Whether this saved session needs a handoff because its instructions cannot be replaced on resume."""
        return False

    @abstractmethod
    def resident_session(self, label: str) -> ResidentSession:
        """A resident session, not started yet: ``start``, then one ``run_turn`` per user turn, ``stop``."""

    @abstractmethod
    async def write_turn(self, stdin: asyncio.StreamWriter, text: str, *, uuid: str | None = None) -> None:
        """Write one user turn to a running process."""

    @abstractmethod
    def parse(self, stdout: asyncio.StreamReader, *, model: str | None = None) -> AsyncIterator[dict[str, Any]]:
        """The process's output as internal events, in order; ``model`` is the one the run was started with, for a
        runtime whose output does not name it."""

    def parse_process(self, process: asyncio.subprocess.Process, *, model: str | None = None, launch: Launch | None = None
                      ) -> AsyncIterator[dict[str, Any]]:
        """Read a managed run, verifying exit and applying its launch's accounting policy when needed."""
        assert process.stdout is not None
        return self.parse(process.stdout, model=model)

    @abstractmethod
    def tool_summary(self, tool_name: str, tool_input: dict[str, Any]) -> str:
        """One of its tool calls in a few words, for the task's activity."""

    # --- Cost ---

    def cost_source(self, provider: ProviderSpec) -> CostSource:
        """Where a run's spend figure comes from with ``provider``: Looper prices its tokens at the provider's
        prices unless the adapter says the runtime's own report is right for it."""
        return CostSource.PROVIDER_PRICE

    @abstractmethod
    def cost(self, usage: Usage, provider: ProviderSpec) -> RunCost:
        """A run's cost with ``provider``, from its ``usage`` (its tokens and what the runtime reported)."""

    @abstractmethod
    def budget_error(self, result_event: dict[str, Any] | None) -> str | None:
        """Why a run stopped at its spend cap; None when it did not."""

    def permission_denials(self, result_event: dict[str, Any] | None) -> list[dict[str, str]]:
        """The tool calls the runtime refused in a run, as its result reports them (``{tool, input}``); none unless
        the adapter says otherwise."""
        return []

    def managed_hooks(self) -> ManagedHooks | None:
        """The hooks the machine's administrator set for this runtime, which run whatever a launch says; None when
        it sets none (or the adapter cannot tell)."""
        return None

    def result_notes(self, result_event: dict[str, Any] | None) -> dict[str, Any]:
        """Runtime-specific metadata to retain with the finished run's record."""
        return {}

    def failure_detail(self, result_event: dict[str, Any] | None, *, launch: Launch,
                       command: list[str], pid: int | None = None) -> str | None:
        """A safe, bounded explanation of a failed run, when the runtime provides one."""
        return None

    def failure_signal(self, result_event: dict[str, Any] | None, evidence: Evidence) -> Failure | None:
        """Why a run failed, from what its runtime reported (``failures``); None when it does not say."""
        return None

    # --- Reading a finished run's result (the defaults are Claude Code's result shape) ---

    def refused(self, result: Mapping[str, Any]) -> bool:
        """Whether the model refused to answer, as the result says."""
        return result.get("stop_reason") == "refusal"

    def rate_limited(self, result: Mapping[str, Any]) -> bool:
        """Whether the model's rate limit or quota stopped the run, as the result says."""
        return result.get("api_error_status") == 429

    def answered_models(self, result: Mapping[str, Any]) -> tuple[str, ...] | None:
        """The models that answered, sorted, as the result's usage names them; None when the runtime does not
        report which model answered (the check that another model answered cannot be made)."""
        return tuple(sorted(str(name) for name in (result.get("modelUsage") or {})))

    # --- Its own login ---

    # The models the Agent Profile form suggests with the runtime's own login (any model is taken).
    login_models: ClassVar[tuple[str, ...]] = ()

    async def login_problem(self, provider: ProviderSpec, *, executable: str | None = None,
                            launcher: Launcher = Launcher.NATIVE, wait: bool = True) -> str | None:
        """Why a run with ``provider`` (the runtime's own login) cannot start now; None when it can, or when the
        adapter cannot tell."""
        return None

    async def after_run(self, launch: Launch, command: list[str]) -> list[str]:
        """Checked when a run (or a resident turn) of ``command`` ends: what it left wrong in the runtime's own
        state that the operator must hear of (the run's task activity and the server log carry it); nothing
        unless the adapter says otherwise."""
        return []

    # --- The project's instruction files ---

    @abstractmethod
    def instruction_files(self, cwd: str | Path) -> tuple[InstructionFile, ...]:
        """Which of its project's own instruction files (``CLAUDE.md``, ``AGENTS.md``) a run in ``cwd`` is given,
        and how (``instructions``)."""

    def given_instructions(self, cwd: str | Path, command: Sequence[str]) -> list[dict[str, Any]]:
        """What the record of a run of ``command`` in ``cwd`` says of the project's instruction files
        (``instructions.record``): those that run is given."""
        from .instructions import record

        return record(self.instruction_files(cwd), cwd)

    # --- The record ---

    def launch_record(self, launch: Launch) -> dict[str, Any]:
        """What the runtime adds to a run's record, such as the installed items it could not load; nothing
        unless the adapter says otherwise."""
        return {}

    def loaded_sources(self, launch: Launch) -> LoadedSources:
        """The catalog's MCP servers and skills this launch's agent really gets; none unless the adapter shows
        which it loads (a runtime not checked claims nothing)."""
        return LoadedSources()

    def web_tools(self, launch: Launch) -> bool:
        """Whether this launch's agent can search the web and read pages with tools of its own; False unless the
        adapter shows it has them with this launch's configuration."""
        return False


def room_push(launch: Launch) -> RoomPush:
    """How ``launch``'s run gets room messages while it runs."""
    runtime = launch.runtime
    if runtime.room_push is RoomPush.RUNNER and runtime.hosts_runs:
        return RoomPush.RUNNER
    if runtime.room_push is RoomPush.STEER and launch.steers:
        return RoomPush.STEER
    return RoomPush.USER_TURN if runtime.room_push is RoomPush.USER_TURN and runtime.run_input else RoomPush.NONE


def waits_without_turns(runtime: RuntimeAdapter) -> bool:
    """Whether a run can stay idle between turns and wake on input or background work."""
    return runtime.run_input and Capability.AUTONOMOUS_TURNS in runtime.capabilities


def can_replace_for(adapter: RuntimeAdapter, launch: Launch) -> bool:
    """Whether ``launch`` replaces ``adapter``'s default system prompt: the runtime can in every launch, or only in
    one without tools (``replaces_prompt_without_tools``)."""
    return adapter.can_replace_system_prompt or (launch.no_tools and adapter.replaces_prompt_without_tools)


def replace_refusal(adapter: RuntimeAdapter) -> str | None:
    """The shared API and dashboard reason a runtime cannot replace its default prompt."""
    if not adapter.can_replace_system_prompt:
        return f"the {adapter.label} runtime cannot replace its default system prompt"
    return None


def _adapters() -> dict[str, RuntimeAdapter]:
    from .acp import AcpRuntime
    from .agy import AgyRuntime
    from .api import ApiRuntime
    from .claude_code import ClaudeCodeRuntime
    from .coco import CocoRuntime
    from .codex import CodexRuntime
    from .cursor_agent import CursorAgentRuntime
    from .dsh import DshRuntime
    from .grok import GrokRuntime
    from .omp import OmpRuntime
    from .pi import PiRuntime

    found = (ClaudeCodeRuntime(), CocoRuntime(), CodexRuntime(), OmpRuntime(), GrokRuntime(), CursorAgentRuntime(),
             DshRuntime(), PiRuntime(), ApiRuntime(), AcpRuntime(), AgyRuntime())
    return {adapter.type: adapter for adapter in found}


# The runtime types, by type id. Code owns this set: a registered runtime of a type missing here cannot run.
ADAPTERS: dict[str, RuntimeAdapter] = _adapters()
CLAUDE_CODE: RuntimeAdapter = ADAPTERS["claude-code"]


def can_resume(session_runtime_type: str | None, session_provider_id: str | None, runtime: RuntimeAdapter,
               provider_id: str) -> bool:
    """Whether a process of ``runtime`` with provider ``provider_id`` can resume a session saved by
    ``session_runtime_type`` with ``session_provider_id``: only when both are unchanged (RFC P5). A provider's
    protocol fields (thinking signatures, tool_use ids, reasoning items) mean nothing to another provider, so
    every change of provider, in any direction, starts a new session; a change of model alone does not.
    """
    # Claude Code sessions saved before provider persistence used its subscription login.
    if session_runtime_type == "claude-code" and session_provider_id is None:
        session_provider_id = "prov-claude-subscription"
    return session_runtime_type == runtime.type and session_provider_id == provider_id


def adapter(runtime_type: str) -> RuntimeAdapter:
    """The adapter of ``runtime_type``; raises ``RuntimeUnsupported`` for a type this code does not have."""
    try:
        return ADAPTERS[runtime_type]
    except KeyError:
        raise RuntimeUnsupported(f"no runtime type {runtime_type!r}; the types are {', '.join(sorted(ADAPTERS))}") \
            from None



# The shared pricing helpers every adapter uses, here beside the adapters (``pricing``).
from .pricing import cap_exceeded, price_cost  # noqa: E402, F401
