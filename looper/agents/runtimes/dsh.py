"""DSH headless runs, provider policy, private owner homes and literal prompts."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import ipaddress
import json
import math
import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from concurrent.futures import Future
from dataclasses import dataclass, field
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import urlsplit
from uuid import uuid4

from ... import child_env
from ..run_usage import Usage
from . import (
    ApiProtocol, AuthKind, Capability, Launcher, Probe, PromptBlock, ProviderBinding, ResidentTransport, RunCost,
    ReadOnly, ResultShape, RuntimeAdapter, RuntimeUnsupported, instructions, runtime_prompt_text,
)
from .instructions import Delivery, InstructionFile
from .per_turn import PerTurnSession
from .pricing import RunSpend, usage_event

if TYPE_CHECKING:
    from ..claude_cli import CapStop, ResidentTurn
    from ..failures import Evidence, Failure
    from .cancel import TurnCancel
    from . import StopMethod
    from ..agent_settings import Launch
    from ..library import AgentLibrary
    from ..profile_registry import LegacyProviderSpec as ProviderSpec


PROVIDER_ID = "deepseek-official"
OPENAI_PROVIDER_ID = "looper-openai"
KEY_ENV = "DEEPSEEK_API_KEY"
DEFAULT_BASE_URL = "https://api.deepseek.com/anthropic"
DEFAULT_OPENAI_BASE_URL = "https://api.deepseek.com/v1"
# ``off`` turns the model's reasoning off; empty keeps the default, ``high``.
EFFORT_LEVELS = ("off", "low", "high", "max")
# Catalog aliases whose wire id differs. Any other model id is sent unchanged:
# DSH passes ids through, so a gateway's own models need no entry here.
MODEL_MAP = {
    "deepseek-flash[1m]": "deepseek-flash",
    "deepseek-v4-pro[1m]": "deepseek-v4-pro",
    "deepseek-v4.1-flash": "deepseek-flash",
    "deepseek-v4.1-flash[1m]": "deepseek-flash",
    "deepseek-v4-flash": "deepseek-flash",
    "deepseek-v4-flash[1m]": "deepseek-flash",
    "deepseek-v4.1-pro": "deepseek-v4-pro",
    "deepseek-v4.1-pro[1m]": "deepseek-v4-pro",
}


def wire_model_for(
    model: str,
    *,
    protocol: ApiProtocol = ApiProtocol.ANTHROPIC_MESSAGES,
    base_url: str = "",
) -> str:
    """Normalize a configured model id for DSH's wire request.

    Anthropic Messages and official ``api.deepseek.com`` endpoints rewrite known
    DeepSeek catalog aliases via ``MODEL_MAP``. Third-party OpenAI-compatible
    gateways (such as Ark) receive the configured model id verbatim, stripping
    only Looper's trailing ``[1m]`` context-window tag if present.
    """
    raw = model.strip()
    host = (urlsplit(base_url).hostname or "").lower() if base_url else ""
    if protocol is ApiProtocol.ANTHROPIC_MESSAGES or host == "api.deepseek.com":
        return MODEL_MAP.get(raw, raw)
    return raw[:-4] if raw.endswith("[1m]") else raw


def openai_pi_ai_model_entry(
    model_id: str,
    *,
    context_window: int | None = None,
    max_tokens: int | None = None,
) -> dict[str, Any]:
    """Build one ``llm-pi-ai`` OpenAI Chat Completions model descriptor."""
    entry: dict[str, Any] = {
        "id": model_id,
        "input": ["text", "image"],
        "reasoningEfforts": {"off": None, "low": "low", "high": "high", "max": "max"},
        "compat": {"supportsReasoningEffort": True, "thinkingFormat": "openai"},
    }
    if context_window is not None:
        entry["contextWindow"] = context_window
    if max_tokens is not None:
        entry["maxTokens"] = max_tokens
    return entry

HOME_LAYOUT_ID = "dsh-home/v1"
SUPPORTED_VERSION = "0.3.0-rc.4"
READ_ONLY_DENIAL = "Error: LOOPER_READ_ONLY: tool is not allowed in a read-only run"
_PROBE_TIMEOUT_SEC = 10.0
_PACKAGE = "@deepseek-ai/dsh"
# A tool-less launch (``Launch.no_tools``) is configured for exactly this version: the plugin ids below are its.
# Every model-facing tool package of the headless composition, then the services and out-of-band model calls behind
# them (compaction, titles, goals, subagents, web). The model cannot reach what no plugin registers.
NO_TOOLS_DISABLED = (
    "tool-bash", "tool-pwsh", "bash-sandbox", "pwsh-sandbox", "tool-jobs", "tool-fs", "tool-fs-search", "tool-skill",
    "working-directory-context", "upstream-skills", "cli-account", "agent-preset-registry", "permission",
    "tool-agent-team", "tool-subagent", "tool-subagent-fork", "tool-subagent-control", "tool-workflow",
    "tool-todo", "tool-goal", "tool-web", "mcp-resources", "plan-mode",
    "skill", "skill-filesystem", "subagent", "agent-team", "subagent-spawn-in-process", "subagent-fork-in-process",
    "workflow-ptc", "ptc-runtime", "web", "web-search-deepseek", "web-deepseek-api", "web-fetch-http",
    "compaction-basic", "command-compact", "goal", "goal-round-driver", "command-goal", "session-title",
    "repeat-tool-reminder",
)
# Nothing of the run is persisted: no session log, checkpoint or projection cache, and no working-directory block
# in the user turn. DSH's own request retry goes too: a rate limit is Looper's to retry, not six requests.
NO_TOOLS_EPHEMERAL = ("session-persistence-jsonl", "session-checkpoint-policy", "session-projection-cache",
                      "working-directory", "llm-retry")
# Configuration of plugins the tool-less launch disables: dropped, so a disabled plugin has no enabled-looking row.
_NO_TOOLS_DROPPED_CONFIG = frozenset({"compaction-basic", "tool-web", "skill-filesystem"})
# The one request of a tool-less run may carry only these top-level fields. The bootstrap checks every request before
# it is sent (a field outside this set, or `tools`, stops it unsent) and reports it with ``NO_TOOLS_AUDIT``.
NO_TOOLS_REQUEST_KEYS = ("max_tokens", "messages", "model", "output_config", "stream", "system", "thinking")
NO_TOOLS_OPENAI_REQUEST_KEYS = (
    "max_completion_tokens",
    "max_tokens",
    "messages",
    "model",
    "prompt_cache_key",
    "reasoning_effort",
    "store",
    "stream",
    "stream_options",
)
NO_TOOLS_AUDIT = "looper_request_audit"
# Variables of the service process a tool-less run does not need: they reach an agent socket, a command or a module
# path of whatever the checked installation starts.
_TOOL_LESS_UNSET_ENV = ("SSH_AUTH_SOCK", "GIT_SSH_COMMAND", "PYTHONPATH")
DSH_MAX_OUTPUT_TOKENS = 256_000  # DSH's own per-request output default
DSH_SESSION_MAX_OUTPUT_TOKENS = 32_000  # fallback ceiling when context_window is unknown
NO_TOOLS_MIN_OUTPUT_TOKENS = 1024


def session_max_output_tokens(context_window: int | None) -> int:
    """Output token ceiling for multi-turn DSH sessions so ``compaction-basic`` keeps a positive message budget.

    Only caps below ``DSH_MAX_OUTPUT_TOKENS`` when ``context_window`` requires headroom; models with
    a 1M+ context window preserve the full ``DSH_MAX_OUTPUT_TOKENS`` output ceiling.
    """
    if not context_window:
        return DSH_SESSION_MAX_OUTPUT_TOKENS
    if context_window >= 1_000_000:
        return DSH_MAX_OUTPUT_TOKENS
    return max(NO_TOOLS_MIN_OUTPUT_TOKENS, min(DSH_MAX_OUTPUT_TOKENS, context_window // 4))
# The private paths and provider overlay are authoritative, even over explicit settings/provider env.
_DIRECTORY_VARS = frozenset({
    "HOME", *child_env.RUNTIMES,
    "OMP_PROFILE", "PI_PROFILE", "PI_CODING_AGENT_DIR", "PI_CODING_AGENT_SESSION_DIR", "PI_CONFIG_DIR",
    "PI_CONFIG_FILES", "AGENTS_HOME", "AGENT_HOME", "AGENT_DIR", "AGENT_DIRS",
})
_OWNED_PREFIXES = ("DSH_", "XDG_", "DEEPSEEK_", "ANTHROPIC_", "OPENAI_")
_USAGE_FIELDS = {"input_tokens": "inputTokens", "output_tokens": "outputTokens",
                 "cache_read_tokens": "cacheReadTokens", "cache_creation_tokens": "cacheWriteTokens"}


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _no_tools_secrets(launch: Launch | None) -> tuple[str, ...]:
    """The provider key a tool-less stream must scrub. A launch with tools is left alone."""
    if launch is None or not launch.no_tools:
        return ()
    key = launch.profile.provider.api_key
    return (key,) if isinstance(key, str) and key else ()


def _tool_less_node_options() -> str:
    """The only Node option of a tool-less run: read the inherited key before the application loads."""
    preload = Path(__file__).with_name("dsh_key_fd.cjs").resolve()
    return "--require " + shlex.quote(str(preload))


@dataclass
class DshStream:
    """Project headless JSONL, withholding the result until EOF and a verified process exit.

    Fields follow the installed ``dsh-headless/json-stream`` projection, not Session's durable log.
    ``final`` is lossless answer text, even on failure. It is never itself success evidence.
    The caller owns process cleanup, timeout and stderr draining; without ``process`` this parser
    fails closed. The executable channel supplies its process handle.
    Consumers must keep an empty result empty; ``answer_text``'s generic fallback would reuse progress.
    """

    model: str | None = None
    session_id: str | None = None
    process: asyncio.subprocess.Process | None = field(default=None, repr=False)
    require_session: bool = False
    root_only: bool = False  # Only for a consult or tool-less run launched with auxiliary model calls disabled.
    no_tools: bool = False  # A tool-less run: any tool call is an error, whatever the configuration did.
    secrets: tuple[str, ...] = ()  # Tool-less provider keys. Empty leaves every event byte-identical.
    protocol: ApiProtocol = ApiProtocol.ANTHROPIC_MESSAGES
    usage: Usage = field(default_factory=Usage, init=False)
    _steps: set[tuple[int, int]] = field(default_factory=set, init=False)
    _open_steps: set[tuple[int, int] | None] = field(default_factory=set, init=False)
    _root_usage_complete: bool = field(default=True, init=False)
    _final: str | None = field(default=None, init=False)
    _reason: dict[str, Any] | None = field(default=None, init=False)
    _errors: list[str] = field(default_factory=list, init=False)
    _diagnostics: int = field(default=0, init=False)
    _cancelled: bool = field(default=False, init=False)
    _execution_seen: bool = field(default=False, init=False)
    _startup_rejected: bool = field(default=False, init=False)
    _tool_calls: dict[str, dict[str, Any]] = field(default_factory=dict, init=False)
    _permission_denials: list[dict[str, str]] = field(default_factory=list, init=False)
    _audits: list[Mapping[str, Any]] = field(default_factory=list, init=False)

    _DIAGNOSTIC_LIMIT: ClassVar[int] = 8
    _DIAGNOSTIC_BYTES: ClassVar[int] = 2048

    def cancel(self) -> None:
        """Latch a caller's stop before terminating the process; a late final cannot clear it."""
        self._cancelled = True

    async def events(self, stdout: asyncio.StreamReader, *,
                     process: asyncio.subprocess.Process | None = None) -> AsyncIterator[dict[str, Any]]:
        from ..claude_cli import iter_lines

        process = process or self.process

        def invalid_constant(value: str) -> None:
            raise ValueError(f"Invalid JSON constant: {value}")

        try:
            # stream_events skips malformed JSON; headless must instead report it as a failed run.
            # iter_lines also handles the unbounded final, beyond StreamReader's line limit.
            async for line in iter_lines(stdout):
                if not line.strip():
                    continue
                try:
                    raw = json.loads(line, parse_constant=invalid_constant)
                    if not isinstance(raw, dict) or not isinstance(raw.get("type"), str):
                        raise ValueError("expected an event object")
                except (ValueError, UnicodeError):
                    self._error("Invalid DSH JSON event")
                    continue
                for event in self.translate(raw):
                    yield event
            returncode = await process.wait() if process is not None else None
        except asyncio.CancelledError:
            self.cancel()
            raise
        if self._open_steps or not self._steps or self._errors:
            # A missing step_end (including EOF mid-request) must invalidate the budget too.
            # This is an unknown increment, never another copy of the result's totals.
            self._root_usage_complete = False
            yield usage_event(self.model, Usage(), **self._base(), usage_complete=False,
                              root_usage_complete=False, cost_basis="observed", raw_usage=None)
        yield self._result(returncode)

    def _base(self) -> dict[str, Any]:
        return {"session_id": self.session_id} if self.session_id else {}

    def _bounded(self, text: str) -> str:
        return text.encode("utf-8", errors="replace")[:self._DIAGNOSTIC_BYTES].decode("utf-8", errors="ignore")

    def _redact(self, text: str) -> str:
        """Scrub before the text is stored or yielded. No secret leaves the text unchanged."""
        if not self.secrets or not text:
            return text
        from ..secret_text import scrub_text

        return scrub_text(text, self.secrets)

    def _redact_value(self, value: dict[str, Any]) -> dict[str, Any]:
        if not self.secrets:
            return value
        from ..secret_text import scrub_value

        scrubbed = scrub_value(value, self.secrets)
        return scrubbed if isinstance(scrubbed, dict) else value

    def _error(self, message: str) -> None:
        self._startup_rejected = False
        if len(self._errors) < self._DIAGNOSTIC_LIMIT:
            self._errors.append(self._bounded(self._redact(message)))

    def _diagnostic(self, raw: Mapping[str, Any], *, limited: bool = False) -> list[dict[str, Any]]:
        if limited:
            if self._diagnostics >= self._DIAGNOSTIC_LIMIT:
                return []
            self._diagnostics += 1
        # No secret: the historical dumps-then-bound path, byte for byte. A secret is removed from the
        # structured value, including object keys, and only then serialized and truncated.
        if self.secrets:
            body = self._redact_value(dict(raw))
            text = json.dumps(body, ensure_ascii=False)
            event_type = self._redact(str(raw.get("type")))[:64]
        else:
            text = json.dumps(raw, ensure_ascii=False)
            event_type = str(raw.get("type"))[:64]
        preview = self._bounded(text)
        return [{"type": "system", "subtype": "dsh_event", **self._base(),
                 "event_type": event_type, "event": preview,
                 "truncated": raw.get("truncated") is True or preview != text}]

    def _assistant(self, block: dict[str, Any], flags: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"type": "assistant", **self._base(), **flags, "parent_tool_use_id": None,
                 "message": {"role": "assistant", "model": self.model, "content": [{**block, **flags}]}}]

    @staticmethod
    def _step_key(raw: Mapping[str, Any]) -> tuple[int, int] | None:
        turn, step = _count(raw.get("turn")), _count(raw.get("step"))
        return (turn, step) if turn is not None and step is not None else None

    def usage_so_far(self) -> Usage:
        return self.usage

    def _step_usage(self, raw: Mapping[str, Any]) -> list[dict[str, Any]]:
        key = self._step_key(raw)
        if key is not None and key in self._steps:
            return []
        if key is not None:
            self._steps.add(key)
        self._open_steps.discard(key)
        reported = raw.get("usage")
        values = reported if isinstance(reported, Mapping) else {}
        if self.protocol is ApiProtocol.OPENAI_CHAT:
            # OpenAI Chat Completions reports no separate cache-write bucket and omits
            # cacheReadTokens when cached_tokens is 0. Treat absent cache keys as 0 while
            # still rejecting non-integer values when present.
            parsed: dict[str, int | None] = {}
            for name, wire in _USAGE_FIELDS.items():
                if wire in values:
                    parsed[name] = _count(values.get(wire))
                elif name in ("cache_read_tokens", "cache_creation_tokens"):
                    parsed[name] = 0
                else:
                    parsed[name] = None
            tokens = Usage(**parsed)
            complete = (
                key is not None
                and raw.get("truncated") is not True
                and all(getattr(tokens, name) is not None for name in _USAGE_FIELDS)
            )
        else:
            tokens = Usage(**{name: _count(values.get(wire)) for name, wire in _USAGE_FIELDS.items()})
            complete = (key is not None and raw.get("truncated") is not True
                        and all(getattr(tokens, name) is not None for name in _USAGE_FIELDS))
        # Optional counters remain metadata: reasoning is already in output, retries in step usage.
        if any(name in values and _count(values[name]) is None for name in ("totalTokens", "reasoningTokens")):
            complete = False
        self._root_usage_complete = self._root_usage_complete and complete
        self.usage = self.usage.plus(tokens)
        # Ordinary runs may also spend on compaction, children and search. Only a tool-free
        # consult or tool-less run whose launch disables those paths can treat complete root usage as its total.
        return [usage_event(self.model, tokens, **self._base(), turn=raw.get("turn"), step=raw.get("step"),
                            raw_usage=reported, usage_complete=self.root_only and complete, root_usage_complete=complete,
                            cost_basis="observed", **({"truncated": True} if raw.get("truncated") is True else {}))]

    def translate(self, raw: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Project one committed record. Only ``events`` publishes a terminal result."""
        kind = raw.get("type")
        if kind in ("text", "thinking", "tool_call", "tool_result", "final") or (
                kind == "status" and raw.get("phase") in ("turn_start", "step_start", "step_end", "turn_end")):
            self._execution_seen = True
        flags = {"truncated": True} if raw.get("truncated") is True else {}
        if kind == "final":
            if not isinstance(raw.get("text"), str):
                self._error("Invalid DSH final text")
            elif self._final is not None:
                self._error("Duplicate DSH final")
            else:
                self._final = raw["text"]
            if flags:
                self._error("DSH final is truncated")
            return []
        if kind == "error":
            rejected = self.session_id is None and not self._execution_seen and not self._errors and not flags
            self._error(str(raw.get("message") or "DSH error event without a message"))
            self._startup_rejected = rejected
            return self._diagnostic(raw, limited=True)
        if kind == "status":
            phase = raw.get("phase")
            if phase == "turn_start":
                self._reason = None
            elif phase == "turn_end":
                reason = raw.get("reason")
                copied = dict(reason) if isinstance(reason, Mapping) else None
                self._reason = self._redact_value(copied) if copied is not None else None
            elif phase == "step_start":
                key = self._step_key(raw)
                if key not in self._steps:
                    self._open_steps.add(key)
            elif phase == "step_end":
                return [*self._diagnostic(raw), *self._step_usage(raw)]
            return self._diagnostic(raw, limited=phase not in ("turn_start", "step_start", "step_end", "turn_end"))
        if kind == "session" and isinstance(raw.get("sessionId"), str) and raw["sessionId"]:
            self.session_id = raw["sessionId"]
            return [{"type": "system", "subtype": "init", **self._base(), **flags, "runtime": "dsh",
                     "model": self.model, "cwd": raw.get("cwd")}]
        if kind in ("text", "thinking") and isinstance(raw.get("text"), str):
            return self._assistant({"type": kind, "thinking" if kind == "thinking" else "text": raw["text"]}, flags)
        if kind == NO_TOOLS_AUDIT and self.no_tools:
            # The bootstrap's own line, never part of the model's text: it is a top-level record of the stream.
            self._audits.append(raw)
            return []
        if kind == "tool_call" and self.no_tools:
            self._error("DSH reported a tool call in a tool-less run")
        if kind == "tool_call" and isinstance(raw.get("callId"), str) and isinstance(raw.get("tool"), str):
            if "input" in raw or flags:
                self._tool_calls[raw["callId"]] = {"tool_name": raw["tool"], "tool_use_id": raw["callId"],
                                                  "tool_input": raw.get("input")}
                # Invalid JSON arguments remain a string in headless; a bounded event can omit input.
                return self._assistant({"type": "tool_use", "id": raw["callId"], "name": raw["tool"],
                                        "input": raw.get("input")}, flags)
        if kind == "tool_result" and isinstance(raw.get("callId"), str) and raw.get("status") in ("completed", "error"):
            if isinstance(raw.get("result"), str) or flags:
                call = self._tool_calls.pop(raw["callId"], None)
                if call and raw["status"] == "error" and raw.get("result") == READ_ONLY_DENIAL and not flags:
                    from ..claude_cli import permission_denials

                    self._permission_denials.extend(permission_denials({"permission_denials": [call]}))
                return [{"type": "user", **self._base(), **flags, "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": raw["callId"], "content": raw.get("result"),
                     "is_error": raw["status"] == "error", **flags}]}}]
        if kind in ("session", "text", "thinking", "tool_call", "tool_result") and not flags:
            self._error(f"Invalid DSH {kind} event")
        # Unknown types are diagnostic only; never infer a compaction boundary from them.
        # Bounded ordinary records may legitimately retain only their type and truncated flag.
        return self._diagnostic(raw, limited=kind not in ("session", "text", "thinking", "tool_call", "tool_result"))

    def _audit_error(self) -> str | None:
        """Why a tool-less run's request audit is not exactly the one expected line, or None."""
        if len(self._audits) != 1:
            return f"a tool-less DSH run must send exactly one audited request, not {len(self._audits)}"
        audit = self._audits[0]
        keys = audit.get("keys")
        allowed_keys = (
            NO_TOOLS_OPENAI_REQUEST_KEYS
            if self.protocol is ApiProtocol.OPENAI_CHAT
            else NO_TOOLS_REQUEST_KEYS
        )
        if (set(audit) != {"type", "seq", "path", "keys", "model"} or audit["seq"] != 1
                or not isinstance(audit["path"], str) or not isinstance(audit["model"], str)
                or not isinstance(keys, list) or not set(keys) <= set(allowed_keys)):
            return "a tool-less DSH run's request audit is not the expected one"
        return None

    def _result(self, returncode: int | None) -> dict[str, Any]:
        errors = list(self._errors)
        if self.no_tools and (problem := self._audit_error()):
            errors.append(problem)
        if self._cancelled:
            errors.append("DSH run was cancelled")
        if returncode is None:
            errors.append("DSH process exit was not verified")
        elif returncode != 0:
            errors.append(f"DSH process failed with exit code {returncode}")
        if self._final is None:
            errors.append("DSH stream ended without final")
        if self.require_session and self.session_id is None:
            errors.append("DSH stream ended without an opening session")
        if not self._reason or self._reason.get("kind") != "completed":
            errors.append("DSH turn did not complete: " + self._bounded(json.dumps(self._reason, ensure_ascii=False)))
        return {"type": "result", "subtype": "error_during_execution" if errors else "success",
                "is_error": bool(errors), "result": self._final if self._final is not None else "",
                **self._base(), "stop_reason": self._reason, **({"errors": errors} if errors else {}),
                "permission_denials": list(self._permission_denials),
                "modelUsage": {self.model or "dsh": {
                    wire: value for name, wire in zip(_USAGE_FIELDS, (
                        "inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens"))
                    if (value := getattr(self.usage, name)) is not None}},
                "usage_complete": self.root_only and bool(self._steps) and self._root_usage_complete,
                "root_usage_complete": bool(self._steps) and self._root_usage_complete,
                "cost_basis": "observed"}


class DshRuntime(RuntimeAdapter):
    """One process per turn, with isolated, resumable owner Sessions."""

    type = "dsh"
    label = "DSH"
    streams_usage = True
    resident_compaction_events = True
    default_executable = "dsh"
    capabilities = frozenset({Capability.RUN, Capability.MCP, Capability.RESIDENT_SESSION, Capability.RESUME,
                              Capability.NO_TOOLS})
    # What it serves: every shape it served before its tool-less launch, then the final text reply of a spawned
    # tool-less run (the advisor, its judge, the outbound check and the memory roles) and the processor's run over a
    # batch of messages (its uses and the leads check): every role whose launch has no tool. TASK_MANAGER_TURNS is
    # not declared: the task Manager needs a Claude Code sandbox and DSH was not verified for that result shape.
    result_shapes = frozenset({ResultShape.MANAGER_TURNS, ResultShape.PLANNER_TURNS,
                               ResultShape.WORK_RUN, ResultShape.REVIEW_RUN, ResultShape.REPLY_TEXT,
                               ResultShape.EXTRACTION})
    protocols = frozenset({ApiProtocol.ANTHROPIC_MESSAGES, ApiProtocol.OPENAI_CHAT})
    auth_kinds = frozenset({AuthKind.API_KEY})
    effort_levels = EFFORT_LEVELS
    default_probe_url = DEFAULT_BASE_URL
    supports_plugins = True
    isolation_id = HOME_LAYOUT_ID
    provider_env_owned = frozenset({KEY_ENV, *_DIRECTORY_VARS})
    run_input = False
    resident_transport = ResidentTransport.PER_TURN
    can_replace_system_prompt = False
    # Only a launch with no tool replaces the prompt (Looper's text is then the whole system prompt); a launch with
    # tools appends to DSH's own, as before.
    replaces_prompt_without_tools = True
    cache_writes_untimed = True
    read_only = ReadOnly.PERMISSIONS
    can_fork_consult = True
    # CLI mode requires the Looper stdio MCP bridge for manager/planner roles, so it cannot build
    # bridge-free side runs (EMPTY_LIBRARY); DshRunnerRuntime overrides this to True.
    can_side_run = False

    def capabilities_for(self, version: str | None) -> frozenset[Capability]:
        return self.capabilities if version == SUPPORTED_VERSION else frozenset()

    def probe(self, executable: str) -> Probe:
        """Check only CLI availability, without booting plugins or making a model request."""
        with tempfile.TemporaryDirectory(prefix="looper-dsh-probe-") as temporary:
            # getcwd() reports the physical path. A /var temporary is /private/var
            # on macOS, so the child must see that same spelling in HOME and DSH_HOME.
            root = Path(temporary).resolve()
            paths = {name: str(root / name.lower()) for name in (
                "HOME", "DSH_HOME", "DSH_AGENTS_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
                "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR", "XDG_CONFIG_DIRS", "XDG_DATA_DIRS")}
            for path in paths.values():
                Path(path).mkdir(mode=0o700)
            env = {**_external_environment(child_env.inherited()), **paths}
            version = None
            for flag in ("--version", "--help"):
                try:
                    done = subprocess.run([executable, flag], capture_output=True, text=True, check=False,
                                          env=env, cwd=root, timeout=_PROBE_TIMEOUT_SEC)
                except FileNotFoundError:
                    return Probe(None, frozenset(), f"{executable!r} was not found")
                except (OSError, subprocess.TimeoutExpired, UnicodeError) as exc:
                    return Probe(version, frozenset(), f"DSH {flag} did not run: {type(exc).__name__}")
                output = (done.stdout or done.stderr).strip()
                if done.returncode != 0 or not output:
                    return Probe(version, frozenset(), f"DSH {flag} failed (exit code {done.returncode})")
                if flag == "--version":
                    first = output.splitlines()[0].strip()
                    match = re.fullmatch(r"(?:(?:@deepseek-ai/)?dsh\s+)?v?(\d+\.\d+\.\d+(?:-[\w.]+)?)", first)
                    version = match[1] if match else first[:200]
                    if version != SUPPORTED_VERSION:
                        return Probe(version, frozenset(), f"Unsupported DSH version; expected {SUPPORTED_VERSION}")
            return Probe(version, self.capabilities)

    def api_model(self, model: str) -> str:
        return MODEL_MAP.get(model, model)

    def check_pairing(self, provider: ProviderSpec, model: str, effort: str | None = None, *,
                      executable: str | None = None, launcher: Launcher = Launcher.NATIVE) -> None:
        validate_provider(provider, model, effort)

    def bind_provider(self, provider: ProviderSpec, model: str, effort: str) -> ProviderBinding:
        return bind_provider(provider, model, effort)

    def isolation_args(self, cwd: str | Path) -> list[str]:
        return []  # Isolation is the command's private paths and immutable patch.

    def launch_args(self, launch: Launch) -> list[str]:
        self.bind_provider(launch.profile.provider, launch.model, launch.effort)
        return ["--profile", "headless"]

    def environment(self, launch: Launch) -> dict[str, str]:
        # The command's env wrapper supplies owner paths, as with OMP. Never cache mutable run state here.
        return _launch_environment(launch)

    def run_command(self, executable: str, *, cwd: str | Path, prompt_file: Path, launch: Launch,
                    max_turns: int = 0, session_dir: Path | None = None) -> list[str]:
        if launch.no_tools:
            # The run's home lives inside its private working directory, which its caller removes; no session
            # directory is kept. Every check precedes any file this launch writes.
            if session_dir is not None:
                raise RuntimeUnsupported("a tool-less DSH run keeps no session directory")
            _require_tool_less_environment(launch)
            # Resolve the executable once: the version checked, the bootstrap anchor and the argv are this one file,
            # never a name another PATH could resolve differently.
            anchor = _require_supported_installation(executable)
            cwd = _private_workspace(cwd)
            directory = cwd / _WORKSPACE_HOME
            return self._command(str(anchor), cwd=cwd, prompt_file=prompt_file, launch=launch,
                                 owner=str(directory), directory=directory)
        owner = str(Path(session_dir).absolute()) if session_dir is not None else uuid4().hex
        return self._command(executable, cwd=cwd, prompt_file=prompt_file, launch=launch, owner=owner,
                             directory=session_dir)

    def _command(self, executable: str, *, cwd: str | Path, prompt_file: Path, launch: Launch,
                 owner: str, directory: Path | None = None) -> list[str]:
        self.bind_provider(launch.profile.provider, launch.model, launch.effort)
        if launch.read_only and launch.read_only_mode is ReadOnly.CHECK:
            raise RuntimeUnsupported("DSH read-only runs require the execution guard")
        _require_role_matches_tools(launch)
        if launch.no_tools and not Path(owner).is_relative_to(Path(cwd).absolute() / _WORKSPACE_HOME):
            # Only run_command prepares a tool-less launch; a resident or consult path has no such home.
            raise RuntimeUnsupported("a tool-less DSH run is launched only as a one-shot run")
        local = Path(prompt_file).absolute().parent.parent
        text = _prompt_text(Path(prompt_file).read_text(encoding="utf-8"), launch, cwd=cwd)
        files = _bootstrap_files(executable, text, launch)
        # Resolve the required runner from an already-published immutable bundle. The final patch includes
        # its absolute module URI and policy, so either change selects a new bundle under the same owner.
        bootstrap = write_home(local, files, owner=owner, directory=directory)
        runner = {**bootstrap_entry(bootstrap), "inject": ["headlessStartup"],
                  "config": {name: {"__jsExpr": f"ctx.headlessStartup.{name}"}
                             for name in ("task", "sessionId", "json")}}
        # In rc.2 a patch's name is a match guard, not a replacement. Inserting the same stable id
        # selects its last definition in EntryGroup.update; only this required runner is activated.
        patch = [*_launch_patch(launch, cwd), {"insert": [runner]}]
        patch_text = json.dumps(patch, ensure_ascii=False)
        record = {**self.launch_record(launch), "runtime_config_sha256": _sha256(patch_text),
                  "runtime_prompt_sha256": _sha256(text)}
        home = write_home(local, {**files, "looper.yml": patch_text,
                                 "launch-record.json": json.dumps(record, ensure_ascii=False)}, owner=owner,
                          directory=directory)
        paths = {**home.paths, **({"TMPDIR": _private_tmp(home)} if launch.no_tools else {})}
        return ["env", *(f"{name}={value}" for name, value in paths.items()), executable,
                *self.launch_args(launch), "--patch", str(home.config / "looper.yml"), "--json", "-"]

    def kept_session_dir(self, command: Sequence[str]) -> Path | None:
        """Read only the controlled env/patch layout, never a path mentioned in a prompt or app argument."""
        if not command or command[0] != "env":
            return None
        paths: dict[str, str] = {}
        index = 1
        while index < len(command) and "=" in command[index]:
            name, value = command[index].split("=", 1)
            if name in paths:
                return None
            paths[name] = value
            index += 1
        args = list(command[index + 1:])
        try:
            owner = Path(paths["DSH_HOME"]).parent
            if not owner.is_absolute() or ".." in owner.parts:
                return None
            if any(paths.get(name) != value for name, value in DshHome(owner, owner).paths.items()):
                return None
            if args[:3] != ["--profile", "headless", "--patch"] or args[-1:] != ["-"]:
                return None
            patch = Path(args[3])
            if patch.parent.parent != owner / "configs" or patch.name != "looper.yml":
                return None
            return owner
        except (KeyError, IndexError):
            return None

    def consult_command(self, executable: str, *, cwd: str | Path, prompt_file: Path, launch: Launch,
                        session_id: str, session_dir: Path | None, fork_dir: Path, max_turns: int = 0) -> list[str]:
        """Adopt the ended root Session only inside an opaque copy; never rewrite its id or durable log."""
        if launch.no_tools or not launch.consult or not launch.read_only:
            raise RuntimeUnsupported("DSH session consult requires a read-only consult launch")
        if not session_id or session_dir is None:
            raise RuntimeUnsupported("the run kept no DSH snapshot to resume")
        source, fork = Path(session_dir).absolute(), Path(fork_dir).absolute()
        _snapshot_tree(source)
        if not (source / "dsh").is_dir() or not any((source / "dsh").iterdir()):
            raise RuntimeUnsupported("the run kept no DSH snapshot to resume")
        if source == fork or source in fork.parents or fork in source.parents:
            raise RuntimeUnsupported("DSH consult fork must be separate from its source")
        if not (source / ".session.lock").is_file():
            raise RuntimeUnsupported("the run kept no managed DSH snapshot to resume")
        # A managed channel holds this inode locked until the process exits. Reading it changes no owner bytes.
        with (source / ".session.lock").open("rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeUnsupported("cannot snapshot an active DSH session") from None
            _snapshot_parent(fork.parent)
            fork.mkdir(mode=0o700)  # Claim only a fresh destination; never clean somebody else's fork.
            try:
                # Preserve links long enough to reject them in the copy too; never dereference a newly added link.
                shutil.copytree(source / "dsh", fork / "dsh", symlinks=True)
                _snapshot_tree(fork / "dsh")
                command = self._command(executable, cwd=cwd, prompt_file=prompt_file, launch=launch,
                                        owner=str(fork), directory=fork)
                return [*command[:-1], *self.resume_args(session_id), "-"]
            except BaseException as exc:
                shutil.rmtree(fork)
                if isinstance(exc, OSError):
                    raise RuntimeUnsupported("cannot copy or prepare the DSH snapshot") from None
                raise

    def resident_command(self, executable: str, *, cwd: str | Path, prompt_file: Path, launch: Launch,
                         max_turns: int = 0) -> list[str]:
        # Immutable launch inputs are shared; ResidentDsh materializes them under its full owner label.
        return self._command(executable, cwd=cwd, prompt_file=prompt_file, launch=launch, owner="resident-launch")

    def resume_args(self, session_id: str) -> list[str]:
        return ["--session-id", session_id]

    def resident_session(self, label: str) -> ResidentDsh:
        return ResidentDsh(label=label)

    def run_channel(self, process: asyncio.subprocess.Process, *, launch: Launch, cwd: str | Path,
                    session_dir: Path | None = None, prompt_file: Path | None = None, max_turns: int = 0) -> DshChannel:
        channel = DshChannel(self, process, launch=launch)
        if session_dir is not None:
            channel.keep_session(session_dir)
        return channel

    async def write_turn(self, stdin: asyncio.StreamWriter, text: str, *, uuid: str | None = None) -> None:
        if stdin.is_closing():
            raise RuntimeError("DSH reads one prompt per run; it cannot accept another turn")
        stdin.write((text if text.endswith("\n") else text + "\n").encode("utf-8"))
        await stdin.drain()
        stdin.close()

    def parse(self, stdout: asyncio.StreamReader, *, model: str | None = None) -> AsyncIterator[dict[str, Any]]:
        # Without a process handle parsing deliberately cannot certify a successful exit.
        return DshStream(model=model).events(stdout)

    def parse_process(self, process: asyncio.subprocess.Process, *, model: str | None = None, launch: Launch | None = None
                      ) -> AsyncIterator[dict[str, Any]]:
        assert process.stdout is not None
        protocol = (
            validate_provider(launch.profile.provider, launch.model, launch.effort).protocol
            if launch is not None
            else ApiProtocol.ANTHROPIC_MESSAGES
        )
        return DshStream(model=model, process=process, require_session=True,
                         root_only=launch is not None and _root_only(launch),
                         no_tools=launch is not None and launch.no_tools,
                         secrets=_no_tools_secrets(launch),
                         protocol=protocol).events(process.stdout)

    def tool_summary(self, tool_name: str, tool_input: dict[str, Any]) -> str:
        # Headless may report malformed tool input as a string; never let activity rendering kill the run.
        if not isinstance(tool_input, dict):
            return f"Tool: {tool_name}"
        if tool_name in ("bash", "shell"):
            return f"Running: {str(tool_input.get('command') or '')[:80]}"
        if tool_name in ("read", "write", "edit", "glob", "grep"):
            return f"{tool_name}: {str(tool_input.get('path') or tool_input.get('pattern') or '')[:80]}"
        if tool_name == "apply_patch":
            patch_input = str(tool_input.get("input") or "")
            target = str(tool_input.get("path") or "") or next(
                (line.split(":", 1)[1].strip() for line in patch_input.splitlines()
                 if line.startswith(("*** Update File:", "*** Add File:", "*** Delete File:"))),
                "",
            )
            return f"apply_patch: {target[:80]}" if target else "Tool: apply_patch"
        return f"Tool: {tool_name}"

    def permission_denials(self, result_event: dict[str, Any] | None) -> list[dict[str, str]]:
        return list((result_event or {}).get("permission_denials") or [])

    def cost(self, usage: Usage, provider: ProviderSpec) -> RunCost:
        return RunCost(usage, self.cost_source(provider))

    # --- A finished run's result: the turn's end reason is ``stop_reason`` (``{"kind": "error", "error": {...}}``) ---

    @staticmethod
    def _stop_error(result: Mapping[str, Any]) -> Mapping[str, Any]:
        reason = result.get("stop_reason")
        error = reason.get("error") if isinstance(reason, Mapping) and reason.get("kind") == "error" else None
        return error if isinstance(error, Mapping) else {}

    def refused(self, result: Mapping[str, Any]) -> bool:
        return self._stop_error(result).get("code") == "CONTENT_REFUSED"

    def rate_limited(self, result: Mapping[str, Any]) -> bool:
        error = self._stop_error(result)
        return error.get("status") == 429 or error.get("code") == "RATE_LIMIT"

    def answered_models(self, result: Mapping[str, Any]) -> tuple[str, ...] | None:
        """DSH names the model it asked for, never the one the provider answered with."""
        return None

    def failure_signal(self, result_event: dict[str, Any] | None, evidence: Evidence) -> Failure | None:
        from ..failures import CONTEXT_OVERFLOW_RE, Failure, FailureCause, Signal

        if result_event is None or result_event.get("is_error") is not True:
            return None
        runner = result_event.get("runner")
        if isinstance(runner, dict) and runner.get("error_kind") == "CONTEXT_OVERFLOW":
            return Failure(FailureCause.CONTEXT)
        stop_error = self._stop_error(result_event)
        if stop_error.get("code") == "CONTEXT_WINDOW_EXCEEDED":
            return Failure(FailureCause.CONTEXT)
        if self.rate_limited(result_event):
            return Failure(FailureCause.RATE_LIMIT)
        texts = [*(str(e) for e in result_event.get("errors") or () if e)]
        if isinstance(stop_error.get("message"), str) and stop_error["message"]:
            texts.append(stop_error["message"])
        if any(CONTEXT_OVERFLOW_RE.search(text) for text in texts):
            return Failure(FailureCause.CONTEXT, Signal.TEXT)
        return None

    def budget_error(self, result_event: dict[str, Any] | None) -> str | None:
        from ..claude_cli import SOFT_CAP, budget_error

        return budget_error(result_event) if (result_event or {}).get(SOFT_CAP) else None

    def web_tools(self, launch: Launch) -> bool:
        """DSH searches the web only when its environment allows it (``DSH_ALLOW_WEB_SEARCH``, off by default)."""
        return _web_search(launch)

    def launch_record(self, launch: Launch) -> dict[str, Any]:
        if launch.no_tools:
            return {"model": launch.model,
                    "runtime_limits": {"max_turns": "one model request: a second step is rejected before it is sent"},
                    "usage_complete": True, "cost_basis": "observed", "isolation": HOME_LAYOUT_ID,
                    "system_prompt_mode": "replace", "web_search": False,
                    "usage_limits": "Tool-less run: one root step, no auxiliary model calls",
                    "runtime_catalog": {"runtime": self.type, "skill_dirs": [], "loaded": [], "skipped": []}}
        mcp = _mcp(launch)
        catalog = materialize(launch.library, launch.profile.runtime.executable or self.default_executable)
        # The configured model, kept verbatim: the patch carries only the normalized API model, and usage is priced
        # by the configured one (``deepseek-v4-pro[1m]`` can cost differently from ``deepseek-v4-pro``).
        return {"model": launch.model, "runtime_limits": {"max_turns": "unsupported: DSH has no native model-call limit"},
                "usage_complete": _root_only_consult(launch), "cost_basis": "observed", "isolation": HOME_LAYOUT_ID,
                "system_prompt_mode": "append", "web_search": _web_search(launch) and not _root_only_consult(launch),
                "usage_limits": ("Tool-free consult: compaction disabled; execution guard denies auxiliary model tools"
                                 if _root_only_consult(launch) else
                                 "Root steps only; compaction, search and child Session usage may be missing"),
                "runtime_catalog": {"runtime": self.type, "skill_dirs": list(catalog.skill_dirs),
                                    "loaded": list(catalog.loaded),
                                    "skipped": [*catalog.skipped, *(mcp.omissions if mcp else ())]}}

    def prompt_blocks(self, launch: Launch, looper_prompt: str, *, cwd: str | Path | None = None) -> list[PromptBlock]:
        if launch.no_tools:
            return [PromptBlock("Looper instructions", "looper", looper_prompt,
                                "the complete system prompt: DSH adds no section of its own")]
        return [PromptBlock("Default prompt", "runtime", None, "DSH's default prompt (not shown; append only)"),
                PromptBlock("Looper instructions", "looper", _prompt_text(looper_prompt, launch, cwd=cwd),
                            "literal system prompt section (order 20000)")]

    def instruction_files(self, cwd: str | Path) -> tuple[InstructionFile, ...]:
        # Native agent-instructions discovery is disabled by the managed overlay.
        return tuple(InstructionFile(path, Delivery.INJECTED) for path in instructions.first_per_directory(
            cwd, instructions.NAMES))


def _unpriced(model: str, usage: Any) -> None:
    return None


@dataclass
class _ResidentStream(DshStream):
    """A turn's stream whose result carries the root spend observed at the provider's prices, as a run's does
    (``DshChannel.events``); None while no root step could be priced."""

    spend: RunSpend | None = None

    async def events(self, stdout: asyncio.StreamReader, *,
                     process: asyncio.subprocess.Process | None = None) -> AsyncIterator[dict[str, Any]]:
        async for event in super().events(stdout, process=process):
            self.spend.add(event)
            if event.get("type") == "result":
                event["observed_cost_usd"] = self.spend.observed_cost_usd
            yield event


class ResidentDsh(PerTurnSession):
    """Each owner resumes only the id emitted by DSH, using fresh immutable launch inputs each turn."""

    runtime_label = "DSH"

    @property
    def command(self) -> list[str]:
        return self._turn_argv() if self.started else []

    def _split(self, command: list[str]) -> tuple[list[str], str | None, str]:
        index = 1
        while index < len(command) and "=" in command[index]:
            index += 1
        paths = dict(arg.split("=", 1) for arg in command[1:index])
        if command[:1] != ["env"] or "DSH_HOME" not in paths or "HOME" not in paths or index == len(command):
            raise ValueError("a resident DSH command requires env and private HOME/DSH_HOME paths")
        session = None
        if "--session-id" in command[index + 1:]:
            resume_index = command.index("--session-id", index + 1)
            if resume_index + 1 >= len(command) or not command[resume_index + 1]:
                raise ValueError("DSH resume requires an existing session id")
            session = command[resume_index + 1]
            command = command[:resume_index] + command[resume_index + 2:]
        if command[-1:] != ["-"] or "--patch" not in command[index + 1:]:
            raise ValueError("a resident DSH command requires a patch and stdin task")
        patch_index = command.index("--patch", index + 1) + 1
        source = Path(command[patch_index])
        files = {"looper-bootstrap.mjs": (source.parent / "looper-bootstrap.mjs").read_text(encoding="utf-8")}
        local = Path(paths["DSH_HOME"]).parent.parents[2]
        patch = json.loads(source.read_text(encoding="utf-8"))
        cwd = next(item["config"]["workspaceRoot"] for item in patch if item.get("id") == "sandbox-policy")
        # A saved Session can carry its original cwd. Keep another workspace's logs unreachable on resume.
        owner = json.dumps([self._label, cwd], ensure_ascii=False)
        bootstrap = write_home(local, files, owner=owner)
        patch[-1]["insert"][0]["name"] = bootstrap_entry(bootstrap)["name"]
        patch_text = json.dumps(patch, ensure_ascii=False)
        record_path = source.with_name("launch-record.json")
        if record_path.is_file():
            record = json.loads(record_path.read_text(encoding="utf-8"))
            record["runtime_config_sha256"] = _sha256(patch_text)
            files["launch-record.json"] = json.dumps(record, ensure_ascii=False)
        home = write_home(local, {**files, "looper.yml": patch_text}, owner=owner)
        base = ["env", *(f"{name}={home.paths.get(name, value)}" for name, value in paths.items()), *command[index:]]
        base[patch_index] = str(home.config / "looper.yml")
        return base, session, command[index]

    def _turn_argv(self) -> list[str]:
        # --session-id adopts an existing Session; it cannot allocate a new one.
        return [*self._base[:-1], *(["--session-id", self._session] if self._session else []), "-"]

    def _stream(self) -> DshStream:
        source = Path(self._base[self._base.index("--patch") + 1])
        patch = json.loads(source.read_text(encoding="utf-8"))
        model = next(item["config"]["model"] for item in patch if item.get("id") == "agent-default-model")
        protocol = (
            ApiProtocol.OPENAI_CHAT
            if any(item.get("id") == "llm-pi-ai" and "config" in item for item in patch)
            else ApiProtocol.ANTHROPIC_MESSAGES
        )
        record = source.with_name("launch-record.json")
        if record.is_file():
            model = json.loads(record.read_text(encoding="utf-8")).get("model") or model
        self._turn_stream = _ResidentStream(model=model, spend=RunSpend(self._price or _unpriced, model, None),
                                            process=self._process, require_session=True, protocol=protocol)
        return self._turn_stream

    def turn_usage(self, result_event: dict[str, Any] | None) -> Usage:
        from ..run_usage import run_usage

        own = run_usage(result_event, price=self._price)
        self._totals = self._totals.plus(own)
        return own

    def _turn_ended(self, *, new_session: bool) -> None:
        stream = self._turn_stream
        self._ended = stream._result(stream.process.returncode)["is_error"] if stream.process is not None else True

    async def run_turn(self, text: str, on_event: Callable[[dict[str, Any]], Awaitable[None]], *,
                       tag: Any = None, stop: Callable[[], CapStop | None] | None = None,
                       cancel: TurnCancel | None = None) -> ResidentTurn:
        turn = await super().run_turn(text, on_event, tag=tag, stop=stop, cancel=cancel)
        # Missing opening metadata does not prove a turn was safe to replay after model/tool execution.
        if turn.stopped is None and not turn.session_started and (self._turn_stream._execution_seen or not self._turn_stream._startup_rejected):
            raise RuntimeError("DSH turn ended without an opening session; input cannot be safely replayed")
        return turn

    async def interrupt(self) -> StopMethod | None:
        if self._process is not None and hasattr(self, "_turn_stream"):
            self._turn_stream.cancel()
        return await super().interrupt()

    async def stop(self, *, kill: bool = False) -> None:
        if self._process is not None and hasattr(self, "_turn_stream"):
            self._turn_stream.cancel()
        await super().stop(kill=kill)


class DshChannel:
    """A headless run publishes success only after EOF and exit; its owner can still timeout or cancel it."""

    send_timeout = 0.0  # Active runs reject further input immediately.

    def __init__(self, runtime: DshRuntime, process: asyncio.subprocess.Process, *, launch: Launch) -> None:
        self._runtime, self._process = runtime, process
        protocol = validate_provider(launch.profile.provider, launch.model, launch.effort).protocol
        self._stream = DshStream(model=launch.model, root_only=_root_only(launch), no_tools=launch.no_tools,
                                 secrets=_no_tools_secrets(launch), protocol=protocol)
        self._spend = RunSpend(launch.price, launch.model, launch.max_budget_usd)
        self._session_lock = None

    def keep_session(self, directory: Path) -> None:
        """Hold the owner's lock through process exit, including when nobody drains its events."""
        lock = (directory / ".session.lock").open("rb")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock.close()
            raise RuntimeUnsupported("DSH session owner is active") from None
        self._session_lock = lock

        async def release() -> None:
            try:
                await self._process.wait()
            finally:
                lock.close()

        self._release_lock = asyncio.create_task(release())

    async def start(self, prompt: str) -> None:
        assert self._process.stdin is not None
        await self._runtime.write_turn(self._process.stdin, prompt)

    async def send(self, text: str, *, uuid: str | None = None) -> None:
        raise RuntimeError("DSH cannot accept a user turn while a run is active")

    async def wait_input_ready(self) -> None:
        raise RuntimeError("DSH cannot accept a user turn while a run is active")

    def end_input(self) -> None:
        if self._process.stdin is not None and not self._process.stdin.is_closing():
            self._process.stdin.close()

    async def events(self) -> AsyncIterator[dict[str, Any]]:
        from .. import proc_tree
        from ..claude_cli import soft_cap_result
        from .per_turn import stderr_tail

        assert self._process.stdout is not None
        stderr = asyncio.create_task(stderr_tail(self._process.stderr))
        try:
            async for event in self._stream.events(self._process.stdout, process=self._process):
                self._spend.add(event)
                if event.get("type") == "result":
                    event["observed_cost_usd"] = self._spend.observed_cost_usd
                yield event
                if self._spend.cap is not None and (self._spend.exceeded or not self._spend.budget_verifiable):
                    self._stream.cancel()
                    await proc_tree.end(self._process, label="DSH budget stop")
                    result = {**self._stream._result(self._process.returncode),
                              **soft_cap_result(self._spend.observed_cost_usd or 0, self._spend.cap),
                              "observed_cost_usd": self._spend.observed_cost_usd}
                    if not self._spend.budget_verifiable:
                        result["errors"] = ["Cannot verify the configured budget: DSH root step usage is missing or unpriced"]
                    yield result
                    return
            await stderr
        except BaseException:
            self._stream.cancel()
            await proc_tree.end(self._process, label="DSH stopped")
            raise
        finally:
            stderr.cancel()
            await asyncio.gather(stderr, return_exceptions=True)
            if self._session_lock is not None:
                await self._release_lock


def _web_search(launch: Launch) -> bool:
    if launch.no_web:
        return False
    search = dict(launch.env).get("DSH_ALLOW_WEB_SEARCH", "false")
    if search not in ("true", "false"):
        raise RuntimeUnsupported("DSH_ALLOW_WEB_SEARCH must be true or false")
    return search == "true"


def _root_only_consult(launch: Launch) -> bool:
    from ..library import EMPTY_LIBRARY

    return (launch.consult or launch.explore) and launch.library == EMPTY_LIBRARY


def _root_only(launch: Launch) -> bool:
    """Whether the root steps are the run's whole bill: no compaction, child or search model call can happen."""
    return launch.no_tools or _root_only_consult(launch)


def _mcp(launch: Launch) -> DshMcpConfig | None:
    """The run's MCP configuration; a tool-less run has none, whatever its library holds."""
    if launch.no_tools:
        return DshMcpConfig((), {})
    return mcp_config(launch.library, role=launch.role.value if launch.role else None,
                      read_only=launch.read_only, consult=launch.consult or launch.explore)


_WORKSPACE_HOME = ".dsh"


def _workspace_refusal(chain: Sequence[tuple[Path, int, int]], uid: int) -> str | None:
    """Why a directory chain (the filesystem root first, the working directory last, each as path, owner and mode)
    cannot hold a private tool-less run, or None. The leaf must be the user's and closed to everyone else. Every
    ancestor must belong to root or the user and must not be writable by others, because whoever can write a parent
    can swap the leaf for a link after it was checked. A sticky directory (a system temporary directory) is allowed
    only when the entry just below it is the user's: stickiness stops others renaming or removing that entry."""
    *parents, (leaf, leaf_uid, leaf_mode) = chain
    if leaf_uid != uid or leaf_mode & 0o077:
        return f"{leaf} is not private to this user"
    for index, (path, owner, mode) in enumerate(parents):
        if owner not in (0, uid):
            return f"{path} belongs to another user"
        if mode & 0o022:
            below = chain[index + 1][1]
            if not (mode & stat.S_ISVTX and below == uid):
                return f"{path} can be changed by other users"
    return None


def _private_workspace(cwd: str | Path) -> Path:
    """The tool-less run's working directory, resolved once and private (``_workspace_refusal``), holding nothing
    but this run's home. Everything later uses the resolved path, so a symlinked spelling of a private directory (a
    system temporary root often is one) works and a path through a link another user controls does not."""
    try:
        root = Path(cwd).resolve(strict=True)
        chain = [(path, (info := path.stat()).st_uid, info.st_mode) for path in (*reversed(root.parents), root)]
    except OSError:
        raise RuntimeUnsupported("a tool-less DSH run needs its own private working directory") from None
    if not stat.S_ISDIR(chain[-1][2]):
        raise RuntimeUnsupported("a tool-less DSH run needs its own private working directory")
    if reason := _workspace_refusal(chain, os.getuid()):
        raise RuntimeUnsupported(f"a tool-less DSH run needs its own private working directory: {reason}")
    if any(entry.name != _WORKSPACE_HOME for entry in root.iterdir()):
        raise RuntimeUnsupported("a tool-less DSH run needs an empty private working directory")
    return root


def _private_tmp(home: DshHome) -> str:
    """A temporary directory inside the run's home: DSH's spill storage would otherwise create one in the shared
    system temporary directory, outside what Looper removes."""
    path = home.root / "home" / ".tmp"
    _private_dir(path, root=home.root)
    return str(path)


# A tool-less launch takes from its settings and its provider only these variables: locale and time zone and colour
# (how text is rendered, never what runs or loads), and the web-search switch DSH launches already read, which a
# tool-less run forces off. Everything else is refused by name: a variable that selects a program, a library path, a
# crypto configuration, a certificate store or a proxy changes what the checked installation does, and the
# installation's own environment (the service process's, which includes any proxy it sets) stays the operator's.
_TOOL_LESS_ENV = frozenset({"LANG", "LC_ALL", "LC_CTYPE", "LC_MESSAGES", "TZ", "NO_COLOR", "DSH_ALLOW_WEB_SEARCH"})
_FOREIGN_RUNTIME_ENV_PREFIXES = ("CLAUDE_CODE_",)


def effective_provider_env(env: Any) -> dict[str, str]:
    """Provider env entries applicable to DSH (omits foreign Claude-Code-only preset knobs)."""
    return {
        str(k): str(v)
        for k, v in dict(env or ()).items()
        if not str(k).startswith(_FOREIGN_RUNTIME_ENV_PREFIXES)
    }


def _require_tool_less_environment(launch: Launch) -> None:
    names = {*(name for name, _ in launch.env), *effective_provider_env(launch.profile.provider.env)}
    refused = sorted(names - _TOOL_LESS_ENV)
    if refused:
        raise RuntimeUnsupported("a tool-less DSH run takes only these settings and provider variables: "
                                 f"{', '.join(sorted(_TOOL_LESS_ENV))}; refused: {', '.join(refused)}")


def _require_role_matches_tools(launch: Launch) -> None:
    """A role that reads other people's content never gets a tool-bearing DSH launch, whatever its access level."""
    from ..agent_settings import NO_HARNESS_ROLES

    if launch.role in NO_HARNESS_ROLES and not launch.no_tools:
        raise RuntimeUnsupported(f"the {launch.role.value} role runs only without tools")


def _require_supported_installation(executable: str) -> Path:
    """The one resolved executable of a tool-less launch, or a refusal unless it is provably the pinned version
    (the tool-less plugin list is that version's), with the packages the configuration relies on.

    Unlike the runner's gate, a missing or unreadable package is a refusal here, never a skip."""
    try:
        anchor = Path(shutil.which(executable) or executable).resolve(strict=True)
    except OSError:
        raise RuntimeUnsupported("a tool-less DSH run requires an installed DSH executable") from None
    refusal = RuntimeUnsupported(f"a tool-less DSH run requires {_PACKAGE} {SUPPORTED_VERSION} and its "
                                 "dsh-base and dsh-headless packages")

    def version(root: Path, name: str) -> Any:
        try:
            data = json.loads((root / "package.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data.get("version") if isinstance(data, dict) and data.get("name") == name else None

    root = anchor.parent
    for _depth in range(9):
        if version(root, _PACKAGE) is not None:
            break
        if root.parent == root:
            raise refusal
        root = root.parent
    else:
        raise refusal
    if version(root, _PACKAGE) != SUPPORTED_VERSION:
        raise refusal
    for name in ("dsh-base", "dsh-headless"):
        package = f"@deepseek-ai/{name}"
        for base in (root, *root.parents):
            if (found := version(base / "node_modules" / package, package)) is not None:
                if found != SUPPORTED_VERSION:
                    raise refusal
                break
        else:
            raise refusal
    return anchor


def _launch_patch(launch: Launch, cwd: str | Path) -> list[dict[str, Any]]:
    """Complete 0.2.2 configs: a patch replaces each config, rather than merging its fields."""
    policy = validate_provider(launch.profile.provider, launch.model, launch.effort)
    search = _web_search(launch) and not _root_only_consult(launch)
    # Without a saved window DSH assumes 1,000,000 tokens, too large for many gateway models.
    window = launch.settings.resolved_model.model.context_window
    # A tool-less run installs no skill.
    catalog = (DshCatalog() if launch.no_tools
               else materialize(launch.library, launch.profile.runtime.executable or "dsh"))
    disabled = (
        "hmr", "settings", "config-editor", "plugin-manager", "tool-plugin-manager", "credentials",
        "authorization", "deepseek-account", "llm-deepseek-account",
        "llm-deepseek" if policy.protocol is ApiProtocol.OPENAI_CHAT else "llm-pi-ai",
        "otel", "session-log-deepseek", "plugin-package-inventory-deepseek", "session-title-llm",
        "agent-instructions",
    )
    if policy.protocol is ApiProtocol.OPENAI_CHAT:
        model_row = (
            "llm-pi-ai",
            {
                "providers": {
                    policy.route: {
                        "api": "openai-completions",
                        "apiKeyEnv": KEY_ENV,
                        "baseURL": policy.base_url,
                        "displayName": "Looper OpenAI",
                        "reasoning": policy.effort,
                        "models": [
                            openai_pi_ai_model_entry(
                                policy.model,
                                context_window=window or None,
                                max_tokens=None if launch.no_tools else session_max_output_tokens(window),
                            )
                        ],
                    }
                }
            },
        )
        default_model_cfg: dict[str, Any] = {
            "provider": policy.route,
            "model": policy.model,
            "reasoningEffort": policy.effort,
        }
    else:
        model_row = (
            "llm-deepseek",
            {
                "apiKeyEnv": KEY_ENV,
                "baseURL": policy.base_url,
                "reasoningEffort": policy.effort,
                "models": [
                    {
                        "id": policy.model,
                        **({"contextWindow": window} if window else {}),
                        **({} if launch.no_tools else {"maxTokens": session_max_output_tokens(window)}),
                    }
                ],
            },
        )
        default_model_cfg = {"provider": policy.route, "model": policy.model}
    config = {
        "agent-default-model": default_model_cfg,
        model_row[0]: model_row[1],
        "sandbox-policy": {"mode": "danger-full-access", "workspaceRoot": str(Path(cwd).absolute())},
        "approval": {"policy": "never"},
        "skill-filesystem": {"includeDefaultRoots": False, "customSkillDirs": list(catalog.skill_dirs), "watch": False},
        "session-telemetry-otel": {"mode": "DISABLED"},
        "tool-web": {"fetch": not launch.no_web, "search": search, "searchTimeoutMs": 60000, "fetchTimeoutMs": 30000,
                     "fetchMaxOutputChars": 200000, "searchMaxQueries": 4, "searchMaxResults": 8},
        "compaction-basic": {"auto": True, "thresholdRatio": .8, "headroomTokens": 65536,
                             "retainRatio": .16, "maxTokens": 65536, "compactionRetries": 1,
                             "maxOverflowRetries": 1, "summarizationProvider": policy.route,
                             "summarizationModel": policy.model, "modelPolicies": []},
    }
    rows = [*({"id": name, "disabled": True} for name in disabled),
            *({"id": name, "config": value} for name, value in config.items()),
            {"id": "session-telemetry-otel", "disabled": True},
            *({"id": name, "disabled": not search} for name in ("web-search-deepseek", "web-deepseek-api")),
            # The read-only guard already refuses subagent/workflow/web execution. Disable the
            # remaining out-of-band LLM path so this consult can satisfy the strict cost gate.
            *({"id": name, "disabled": True} for name in
              (("compaction-basic", "command-compact") if _root_only_consult(launch) else ()))]
    return _tool_less_patch(rows, launch) if launch.no_tools else rows


def _tool_less_patch(rows: list[dict[str, Any]], launch: Launch) -> list[dict[str, Any]]:
    """The one configuration of a tool-less launch: no tool plugin, side model call or stored session, and a
    system prompt that is exactly Looper's text. There is no other branch; a launch that cannot have all of it fails
    before this point."""
    rows = [row for row in rows if not ("config" in row and row["id"] in _NO_TOOLS_DROPPED_CONFIG)]
    limit = _output_limit(launch)
    if limit is not None:
        for row in rows:
            if row["id"] == "llm-deepseek" and "config" in row:
                row["config"]["models"][0]["maxTokens"] = limit
            elif row["id"] == "llm-pi-ai" and "config" in row:
                for prov_cfg in row["config"].get("providers", {}).values():
                    if prov_cfg.get("models"):
                        prov_cfg["models"][0]["maxTokens"] = limit
    return [*rows, *({"id": name, "disabled": True} for name in (*NO_TOOLS_DISABLED, *NO_TOOLS_EPHEMERAL)),
            {"id": "system-prompt", "config": {"includeHarnessIdentity": False, "includeRuntimeContext": False,
                                               "personaPrefix": "", "personaSuffix": ""}}]


def _output_limit(launch: Launch) -> int | None:
    """One request is the whole run. Cap its output at what the spend cap buys (at least 1,024 tokens); without a
    cap or a price DSH's default stays. The input is not deducted, because the turn is not known at launch: the most
    a run can cost is therefore its one request's input plus this output, which can pass the cap by the input's
    cost. The recorder's soft cap sees the real usage afterwards."""
    cap, price = launch.max_budget_usd, launch.price
    output = price.model_price(launch.model).output_usd_per_mtok if price is not None else None
    if not cap or not output:
        return None
    affordable = math.floor(Decimal(str(cap)) * 1_000_000 / Decimal(str(output)))
    return min(DSH_MAX_OUTPUT_TOKENS, max(NO_TOOLS_MIN_OUTPUT_TOKENS, affordable))


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class DshCatalog:
    skill_dirs: tuple[str, ...] = ()
    loaded: tuple[dict[str, str], ...] = ()
    skipped: tuple[dict[str, str], ...] = ()


@dataclass
class _CatalogMaterialization:
    lock: Lock = field(default_factory=Lock)
    catalog: DshCatalog | None = None
    future: Future[DshCatalog] | None = None


@lru_cache(maxsize=64)
def _catalog_materialization(library: AgentLibrary, executable: str) -> _CatalogMaterialization:
    return _CatalogMaterialization()


def materialize(library: AgentLibrary, executable: str = "dsh") -> DshCatalog:
    """Cache successful catalogs and share only in-flight validation, allowing immediate retries."""
    state = _catalog_materialization(library, executable)
    with state.lock:
        if state.catalog is not None:
            return state.catalog
        future = state.future
        owner = future is None
        if future is None:
            state.future = future = Future()
    if not owner:
        return future.result()
    try:
        catalog = _materialize(library, executable)
    except BaseException as exc:
        # Release every waiter even on interruption; later launches must validate again.
        with state.lock:
            state.future = None
        future.set_exception(exc)
        raise
    with state.lock:
        state.catalog, state.future = catalog, None
    future.set_result(catalog)
    return catalog


def _materialize(library: AgentLibrary, executable: str) -> DshCatalog:
    """Validate with the installed provider, then copy only supported, installed skill bundles.

    No Claude plugin is mounted. The immutable copies live under the managed DSH root, so catalog GC cannot
    remove resources underneath a live or resumable Session. Owner retirement is a separate lifecycle.
    """
    from ..library import ItemKind, write_once

    skipped = ([{"name": "catalog", "reason": library.error}] if library.error else [])
    roots = []
    paths: dict[Path, str] = {}
    for directory in map(Path, library.plugin_dirs):
        items = [item for item in library.items if item.plugin == directory.name]
        if not items:
            continue
        for part in ("hooks", "commands", "agents", "output-styles", ".mcp.json"):
            if (directory / part).exists():
                skipped.append({"name": f"{directory.name}/{part}",
                                "reason": "Claude plugin component is not translated; MCP uses the catalog only"})
        root = directory / "skills"
        if not root.is_dir():
            skipped.extend({"name": item.name, "reason": "no skill directory in the managed snapshot"}
                           for item in items if item.kind is not ItemKind.MCP)
            continue
        roots.append(str(root))
        for skill in sorted(root.iterdir()):
            if not any(item.kind is ItemKind.PLUGIN or item.name == skill.name for item in items):
                continue
            path = skill / "SKILL.md" if skill.is_dir() else skill
            if path.is_file() and (path.name == "SKILL.md" or path.suffix == ".md"):
                paths[path.resolve()] = f"{directory.name}/{skill.name}"
    if not paths:
        return DshCatalog(skipped=tuple(skipped))
    # Reuse the official YAML and invocation parser instead of maintaining a second interpretation.
    script = '''
import {createRequire} from 'node:module';
import {realpathSync} from 'node:fs';
import {pathToFileURL} from 'node:url';
const require = createRequire(realpathSync(process.argv[1]));
const {apply} = await import(pathToFileURL(require.resolve('@deepseek-ai/dsh-skill-filesystem')));
let provider;
const ctx = {skills: {registerProvider(make) {
  provider = make({signal: new AbortController().signal, invalidate() {}});
}}, get() {}, on() {}, effect() {}, inject() {}, logger: {warn() {}}};
apply(ctx, {includeDefaultRoots: false, customSkillDirs: JSON.parse(process.argv[2]), watch: false});
try {console.log(JSON.stringify(await provider.list({})));} finally {await provider.dispose();}
'''
    try:
        anchor = shutil.which(executable) or executable
        done = subprocess.run(["node", "--input-type=module", "-e", script, anchor, json.dumps(roots)],
                              capture_output=True, text=True, timeout=20,
                              env=_external_environment(child_env.inherited()))
        candidates = json.loads(done.stdout) if done.returncode == 0 else None
        if not isinstance(candidates, list):
            raise ValueError
    except (OSError, subprocess.SubprocessError, ValueError):
        raise RuntimeUnsupported("cannot validate DSH catalog with the installed skill provider") from None
    by_path = {Path(candidate["path"]).resolve(): candidate for candidate in candidates}
    selected = {}
    for path, label in paths.items():
        candidate = by_path.get(path)
        if candidate is None:
            # The source label remains visible even when the native parser silently drops an invalid file.
            from ..catalog_sources import split_skill_md

            fields, _ = split_skill_md(path.read_text(encoding="utf-8"))
            skipped.append({"name": fields.get("name") or label, "reason": "incompatible DSH skill frontmatter"})
        elif not candidate["invocation"]["modelInvocable"]:
            skipped.append({"name": candidate["name"], "reason": "model invocation disabled by skill frontmatter"})
        elif candidate["name"] in selected:
            skipped.append({"name": label, "reason": "duplicate DSH skill name"})
        else:
            selected[candidate["name"]] = path
    if not selected:
        return DshCatalog(skipped=tuple(skipped))
    # The library's content-addressed tree identifies the runtime root; never scan user/default roots.
    local = Path(library.plugin_dirs[0]).parent.parent.parent
    key = _sha256(json.dumps([SUPPORTED_VERSION, library.sha256,
                             sorted((name, str(path)) for name, path in selected.items())], ensure_ascii=False))
    target = local / "dsh" / "catalog" / key
    _private_dir(target.parent, root=local)
    if target.is_symlink():
        raise RuntimeUnsupported("DSH catalog directory cannot be a symlink")

    def build(directory: Path) -> None:
        for name, source in selected.items():
            destination = directory / "skills" / name
            if source.name == "SKILL.md":
                _snapshot_tree(source.parent)
                shutil.copytree(source.parent, destination)
            else:
                destination.mkdir(parents=True)
                shutil.copyfile(source, destination / "SKILL.md")

    write_once(target, build)
    return DshCatalog((str(target / "skills"),),
                      tuple({"name": name, "kind": "skill"} for name in sorted(selected)), tuple(skipped))


def runtime_notes() -> str:
    return ("# Runtime notes (DSH)\n\n"
            "Looper runs you through DSH. Put the complete reply or report requested by Looper's instructions "
            "in your final message; Looper reads only that final message.\n\n"
            "Worker and Reviewer lifecycle: your final report releases the next review or decision. "
            "Once your assigned work is complete, return that report and end the run. Never wait in the room "
            "for a future Reviewer or a question about your finished work; Looper can ask that finished "
            "session through a separate read-only consult.")


def _prompt_text(looper_prompt: str, launch: Launch, *, cwd: str | Path | None = None) -> str:
    if launch.no_tools:
        return looper_prompt  # no runtime notes, no project instruction files: the model sees Looper's text only
    project = (instructions.injected_section(launch.runtime.instruction_files(cwd), launch.runtime.label, cwd)
               if cwd is not None else "")
    return runtime_prompt_text(launch, looper_prompt, runtime_notes(), project, keep_empty=False)


def bootstrap_files(executable: str, looper_prompt: str, launch: Launch, *,
                    cwd: str | Path | None = None) -> dict[str, str]:
    """An immutable entry module, resolved from the detected installation, never the private home's npm tree.

    Config and launcher-provided task/session/json values stay owned by the official headless runner.
    Both launch materialization and preview use ``_prompt_text``; JSON encodes text without interpolation.
    """
    return _bootstrap_files(executable, _prompt_text(looper_prompt, launch, cwd=cwd), launch)


def _bootstrap_files(executable: str, text: str, launch: Launch) -> dict[str, str]:
    try:
        anchor = Path(shutil.which(executable) or executable).resolve(strict=True)
        if not anchor.is_file():
            raise OSError
    except OSError:
        raise RuntimeUnsupported("DSH bootstrap requires an installed executable") from None
    module = Path(__file__).with_name("dsh_bootstrap.mjs").resolve().as_uri()
    mcp = _mcp(launch)
    no_tools_opts: dict[str, Any] = {}
    if launch.no_tools:
        policy = validate_provider(launch.profile.provider, launch.model, launch.effort)
        is_openai = policy.protocol is ApiProtocol.OPENAI_CHAT
        no_tools_opts = {
            "noTools": True,
            "messagesUrl": _messages_url(launch),
            "model": policy.model,
            "requestKeys": list(NO_TOOLS_OPENAI_REQUEST_KEYS if is_openai else NO_TOOLS_REQUEST_KEYS),
            "connect": _connect_places(launch),
            "maxTokens": _output_limit(launch),
            **({"protocol": ApiProtocol.OPENAI_CHAT.value} if is_openai else {}),
        }
    options = json.dumps({"executable": str(anchor), "text": text,
                          "mcp": mcp.servers if mcp else [], "readOnly": launch.read_only,
                          "omissions": mcp.omissions if mcp else [],
                          **no_tools_opts},
                         ensure_ascii=False)
    return {"looper-bootstrap.mjs": f"import {{ createBootstrap }} from {json.dumps(module)};\n"
            f"export const {{ name, Config, inject, apply, platformTools, diagnostics }} = "
            f"await createBootstrap({options});\n"}


def _messages_url(launch: Launch) -> str:
    """The one URL a tool-less run's request goes to: DSH's Messages or Chat Completions path under the configured
    base URL."""
    policy = validate_provider(launch.profile.provider, launch.model, launch.effort)
    base = policy.base_url.rstrip("/")
    if policy.protocol is ApiProtocol.OPENAI_CHAT:
        return f"{base}/chat/completions"
    return f"{base if urlsplit(base).path.endswith('/v1') else base + '/v1'}/messages"


def _connect_places(launch: Launch) -> list[str]:
    """The only ``host:port`` a tool-less run may connect to: its base URL's, and the proxy of the environment it runs
    in, if one is set (a connection then goes to the proxy, not the endpoint)."""
    def place(url: str) -> str | None:
        parts = urlsplit(url if "://" in url else f"http://{url}")
        host = parts.hostname
        if not host:
            return None
        if "%" in host:
            raise RuntimeUnsupported("a tool-less DSH run cannot connect to an address with a zone id")
        try:  # Node names an IPv6 address in its short form, without brackets
            host = ipaddress.ip_address(host).compressed
        except ValueError:
            pass
        return f"{host.lower()}:{parts.port or (443 if parts.scheme == 'https' else 80)}"

    policy = validate_provider(launch.profile.provider, launch.model, launch.effort)
    environment = {**child_env.inherited(), **dict(launch.env)}
    proxies = (environment.get(name) for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
                                                  "ALL_PROXY", "all_proxy"))
    return sorted({found for url in (policy.base_url, *proxies) if url and (found := place(url))})


def bootstrap_entry(home: DshHome) -> dict[str, str]:
    """The required runner's identity and module; the command restates its startup config and dependency."""
    return {"id": "headless-runner", "name": (home.config / "looper-bootstrap.mjs").as_uri()}


def _external_environment(values: Mapping[str, str]) -> dict[str, str]:
    return {k: v for k, v in values.items() if k not in _DIRECTORY_VARS and not k.startswith(_OWNED_PREFIXES)}


@dataclass(frozen=True)
class DshMcpConfig:
    """Secret-free bootstrap inputs and values supplied only to this run's child environment."""

    servers: tuple[dict[str, Any], ...]
    env: dict[str, str] = field(repr=False)
    omissions: tuple[dict[str, str], ...] = ()


def _platform_tools(role: str, manager_tools: Sequence[str] | None = None) -> dict[str, Any]:
    from ..ops import planner, room, service, vault
    from ..room import MemberKind

    if role == "manager":
        required = allowed = set(manager_tools) if manager_tools is not None else {
            tool.name for tool in service.MANAGER_TOOLS}
        groups = []
    elif role == "planner":
        required = {tool.name for tool in planner.TOOLS}
        allowed = required | {tool.name for tool in planner.ROLE_TOOLS}
    elif role in ("worker", "reviewer"):
        required = set()
        allowed = set()
    else:
        raise RuntimeUnsupported("DSH platform MCP requires a known agent role")
    if role != "manager":
        # Room and vault are independently enabled. A partially published group must fail startup too.
        room_names = {tool.name for tool in room.tools_for(MemberKind.WORK if role == "worker" else MemberKind.REVIEW)}
        allowed |= room_names | vault.TOOL_NAMES
        groups = [{"any": sorted(room_names), "all": sorted(room_names)},
                  {"any": sorted(vault.TOOL_NAMES), "all": [vault.SEARCH, vault.READ]}]
    return {"requiredTools": sorted(required), "expectedTools": sorted(allowed), "toolGroups": groups}


def mcp_config(library: AgentLibrary, *, role: str | None = None, read_only: bool = False,
               consult: bool = False) -> DshMcpConfig:
    """Translate the catalog's MCP map without persisting env/header values or mistaking the agent API for MCP.

    References are stable across token rotation; every child gets freshly read run values, including on resume.
    The required runner owns all entries, so there is no second, optional platform MCP activation.
    """
    role = role or library.role
    bridge_required = role not in (None, "worker", "reviewer", "explorer")
    if not library.mcp_config:
        # ConsultService intentionally resumes with no library or expired source-run token.
        # Workers and reviewers have no platform tools when both room and vault are off.
        # Without a role, no platform authority is granted implicitly.
        if consult or not bridge_required:
            return DshMcpConfig((), {})
        raise RuntimeUnsupported("DSH MCP configuration requires the Looper stdio bridge")

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise RuntimeUnsupported("DSH MCP configuration contains a duplicate name")
            result[key] = value
        return result

    try:
        raw = json.loads(Path(library.mcp_config).read_text(encoding="utf-8"), object_pairs_hook=unique)
        servers = raw["mcpServers"]
        if not isinstance(servers, dict) or (bridge_required and "looper" not in servers):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError):
        raise RuntimeUnsupported("DSH MCP configuration requires the Looper stdio bridge") from None
    values: dict[str, str] = {}
    translated = []
    omissions = []
    platform = _platform_tools(role, library.manager_tools) if role is not None else None
    for index, (name, server) in enumerate(sorted(servers.items(), key=lambda item: item[0] != "looper")):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", name) or not isinstance(server, dict):
            raise RuntimeUnsupported("DSH MCP server has an invalid name or configuration")
        own = name == "looper"
        if own and platform is None:
            omissions.append({"name": name, "reason": "platform MCP omitted without an agent role"})
            continue
        if read_only and not own:
            omissions.append({"name": name, "reason": "external MCP omitted in a read-only run"})
            continue
        transport = server.get("type", "stdio" if server.get("command") else "http")
        config: dict[str, Any] = {"serverName": name}
        if transport == "stdio" and isinstance(server.get("command"), str) and server["command"]:
            args = server.get("args", [])
            if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
                raise RuntimeUnsupported("DSH MCP stdio args must be strings")
            config.update(transport="stdio", command=server["command"], args=args)
            if server.get("cwd"):
                config["cwd"] = server["cwd"]
            secret_field, reference_field = "env", "envRefs"
        elif not own and transport in ("http", "sse") and isinstance(server.get("url"), str):
            # DSH has no legacy SSE transport; its schema rejects that optional entry with a diagnostic.
            config.update(transport="streamable-http" if transport == "http" else "sse", url=server["url"])
            secret_field, reference_field = "headers", "headerRefs"
        else:
            raise RuntimeUnsupported("DSH Looper MCP requires stdio; catalog MCP requires a command or HTTP URL")
        secrets = server.get(secret_field) or {}
        if not isinstance(secrets, dict) or not all(isinstance(k, str) and isinstance(v, str)
                                                   for k, v in secrets.items()):
            raise RuntimeUnsupported("DSH MCP env and headers must contain string values")
        if own and any(not secrets.get(key, "").strip() for key in ("LOOPER_AGENT_URL", "LOOPER_AGENT_TOKEN")):
            raise RuntimeUnsupported("DSH Looper MCP needs this run's LOOPER_AGENT_URL and LOOPER_AGENT_TOKEN")
        refs = {}
        for number, (key, value) in enumerate(sorted(secrets.items())):
            reference = f"LOOPER_DSH_MCP_SECRET_{index}_{secret_field.upper()}_{number}"
            refs[key] = reference
            values[reference] = value
        config[reference_field] = refs
        if own:
            config.update(platform)
        translated.append(config)
    return DshMcpConfig(tuple(translated), values, tuple(omissions))


@dataclass(frozen=True)
class DshHome:
    """One owner's mutable Session root and one immutable configuration bundle. Neither holds secrets."""

    root: Path
    config: Path

    @property
    def paths(self) -> dict[str, str]:
        home = self.root / "home"
        return {"HOME": str(home), "DSH_HOME": str(self.root / "dsh"), "DSH_AGENTS_HOME": str(self.root / "agents"),
                "XDG_CONFIG_HOME": str(home / ".config"), "XDG_DATA_HOME": str(home / ".local" / "share"),
                "XDG_STATE_HOME": str(home / ".local" / "state"), "XDG_CACHE_HOME": str(home / ".cache"),
                "XDG_RUNTIME_DIR": str(home / ".run"), "XDG_CONFIG_DIRS": str(home / ".config-dirs"),
                "XDG_DATA_DIRS": str(home / ".data-dirs")}


def environment(launch: Launch, home: DshHome) -> dict[str, str]:
    """Allowed inheritance, explicit settings, binding, then locked paths. The overlay must also explicitly set
    the validated ``baseURL`` and policy: dsh's launcher reads project .env independently of this environment."""
    return {**_launch_environment(launch), **home.paths}


def _launch_environment(launch: Launch) -> dict[str, str]:
    if launch.no_tools:
        _require_tool_less_environment(launch)
    _web_search(launch)
    binding = bind_provider(launch.profile.provider, launch.model, launch.effort)
    visible = _external_environment({**child_env.inherited(), **dict(launch.env)})
    binding_env = dict(binding.env)
    if launch.no_tools:
        # One guard for every tool-less launch, CLI and runner. The key is not an environment variable;
        # Node's own options cannot name anything except the preload that reads the inherited descriptor.
        visible = {name: value for name, value in visible.items()
                   if name not in _TOOL_LESS_UNSET_ENV and name not in (KEY_ENV, "NODE_OPTIONS")}
        binding_env.pop(KEY_ENV, None)
        binding_env.pop("NODE_OPTIONS", None)
    mcp = _mcp(launch)
    env = {**{name: value for name, value in visible.items() if name not in binding.unset}, **binding_env,
           **(mcp.env if mcp else {})}
    if launch.no_tools:
        env.pop(KEY_ENV, None)
        env.pop("NODE_OPTIONS", None)
        env["NODE_OPTIONS"] = _tool_less_node_options()
    from .. import credential_broker

    broker_route = credential_broker.resolve_route_for_launch(launch, runtime_type="dsh")
    if broker_route is not None:
        policy = validate_provider(launch.profile.provider, launch.model, launch.effort)
        env.pop("NODE_OPTIONS", None)
        return credential_broker.apply_broker_env(
            env,
            runtime_type="dsh",
            route=broker_route,
            protocol=policy.protocol.value,
        )
    return env


def _private_dir(directory: Path, *, root: Path) -> None:
    """Create managed directories without an intermediate world-readable parent or following a symlink."""
    if directory.is_symlink():
        raise RuntimeUnsupported("DSH private directory cannot be a symlink")
    if directory != root:
        _private_dir(directory.parent, root=root)
    directory.mkdir(mode=0o700, exist_ok=True)
    directory.chmod(0o700)


def _write_private(path: Path, text: str) -> None:
    """Publish a 0600 file by replacement; exceptions never include the supplied content."""
    fd, building = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(text)
        os.replace(building, path)
    finally:
        Path(building).unlink(missing_ok=True)


def _snapshot_parent(path: Path) -> None:
    """Create private parents without changing permissions on an existing ancestor."""
    if path.is_symlink() or ".." in path.parts:
        raise RuntimeUnsupported("DSH snapshot path cannot contain a symlink or parent traversal")
    if path.parent != path:
        _snapshot_parent(path.parent)
    path.mkdir(mode=0o700, exist_ok=True)


def _snapshot_tree(path: Path) -> None:
    """Fail closed on missing, linked or special files without interpreting Session's durable format."""
    if any(part.is_symlink() for part in (path, *path.parents)) or not path.is_dir():
        raise RuntimeUnsupported("DSH snapshot is missing or contains a symlink")
    for parent, directories, files in os.walk(path, followlinks=False):
        for name in (*directories, *files):
            mode = (Path(parent) / name).lstat().st_mode
            if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                raise RuntimeUnsupported("DSH snapshot contains a symlink or special file")


def write_home(local: Path, files: Mapping[str, str], *, owner: str | None = None,
               directory: Path | None = None) -> DshHome:
    """Materialize secret-free overlay/modules in a private owner, or directly in a managed run directory.

    Pass the complete resident owner label (or the kept run's session_dir identity); omit it only for a new run.
    Content changes select a new configs bundle, never a new Session root. Secrets must be environment references.
    A bundle becomes visible only after every file is written, including when several callers materialize it.
    """
    for name in files:
        path = Path(name)
        if path.is_absolute() or not path.parts or ".." in path.parts:
            raise ValueError("DSH configuration filename must stay within its bundle")
    owner_key = hashlib.sha256((owner if owner is not None else uuid4().hex).encode("utf-8")).hexdigest()
    content_key = hashlib.sha256(json.dumps([HOME_LAYOUT_ID, dict(files)], ensure_ascii=False,
                                          sort_keys=True).encode("utf-8")).hexdigest()
    local = Path(local).absolute()
    root = Path(directory).absolute() if directory is not None else local / "dsh" / "owners" / owner_key
    if directory is not None:
        _snapshot_parent(root.parent)
    boundary = root if directory is not None else local
    config = root / "configs" / content_key
    home = DshHome(root, config)
    directories = (root, config.parent) if directory is not None else (local, local / "dsh", root.parent, root, config.parent)
    for path in directories:
        _private_dir(path, root=boundary)
    for path in home.paths.values():
        _private_dir(Path(path), root=boundary)
    # The file is immutable; its advisory lock belongs to a running channel, never to a copied home.
    lock = root / ".session.lock"
    if lock.is_symlink():
        raise RuntimeUnsupported("DSH session lock cannot be a symlink")
    fd = os.open(lock, os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW, 0o600)
    os.close(fd)
    if config.is_symlink():
        raise RuntimeUnsupported("DSH configuration bundle cannot be a symlink")
    if config.is_dir():
        return home
    building = Path(tempfile.mkdtemp(prefix=".building.", dir=config.parent))
    try:
        for name, text in files.items():
            _private_dir((building / name).parent, root=building)
            _write_private(building / name, text)
        try:
            os.rename(building, config)
        except OSError:
            if not config.is_dir():
                raise
    finally:
        if building.exists():
            shutil.rmtree(building)
    return home


@dataclass(frozen=True)
class DshProviderPolicy:
    """Validated overlay inputs; no credentials and no inference of a provider's vendor."""

    model: str
    effort: str
    base_url: str
    protocol: ApiProtocol = ApiProtocol.ANTHROPIC_MESSAGES
    route: str = PROVIDER_ID


def validate_provider(provider: ProviderSpec, model: str, effort: str | None = None) -> DshProviderPolicy:
    """Check configuration without reading a key; also used at the launch boundary."""
    from ..profile_registry import RegistryError, _base_url

    if provider.auth is not AuthKind.API_KEY:
        raise RuntimeUnsupported("DSH requires an API key provider")
    if ApiProtocol.ANTHROPIC_MESSAGES in provider.protocols:
        protocol = ApiProtocol.ANTHROPIC_MESSAGES
    elif ApiProtocol.OPENAI_CHAT in provider.protocols:
        protocol = ApiProtocol.OPENAI_CHAT
    else:
        raise RuntimeUnsupported("DSH requires an anthropic-messages or openai-chat provider")
    # Check the original catalog name before normalizing: an alias does not
    # grant membership to the corresponding raw model (or vice versa).
    if provider.models and model not in provider.models:
        raise RuntimeUnsupported(f"model {model!r} is not in provider {provider.name!r}'s catalog")
    if not model.strip():
        raise RuntimeUnsupported("DSH requires a model id")
    if effort not in (None, "", *EFFORT_LEVELS):
        raise RuntimeUnsupported(
            "DSH effort must be off, low, high or max, or empty for high "
            "(max is the highest tier; medium and xhigh are not supported)",
            field="effort",
        )
    try:
        _base_url(provider.base_url)
    except RegistryError as exc:
        raise RuntimeUnsupported(str(exc)) from None
    default_url = DEFAULT_BASE_URL if protocol is ApiProtocol.ANTHROPIC_MESSAGES else DEFAULT_OPENAI_BASE_URL
    base_url = provider.base_url or default_url
    route = PROVIDER_ID if protocol is ApiProtocol.ANTHROPIC_MESSAGES else OPENAI_PROVIDER_ID
    wire_model = wire_model_for(model, protocol=protocol, base_url=base_url)
    # DSH appends the protocol path itself. Preserve explicit gateway roots,
    # including /v1 and trailing slashes, rather than rewriting endpoints.
    return DshProviderPolicy(wire_model, effort or "high", base_url, protocol=protocol, route=route)


def bind_provider(provider: ProviderSpec, model: str, effort: str | None = None) -> ProviderBinding:
    """Validate a launch and inject its explicit key, never an ambient login or key."""
    validate_provider(provider, model, effort)
    if not provider.api_key or not provider.api_key.strip():
        raise RuntimeUnsupported(f"provider {provider.name!r} has no API key: set one in Settings")
    return ProviderBinding(env=(*_external_environment(effective_provider_env(provider.env)).items(), (KEY_ENV, provider.api_key)))
