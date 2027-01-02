"""Vendor-neutral ACP v1 stdio resident session engine and per-turn fallback wrapper.

One long-lived ACP v1 stdio process (``AcpResidentSession``) serves multiple
turns for a Manager or Planner:

- **Launch**: a runtime's ``parse_resident`` callback turns the logical
  ``resident_command`` (plus optional ``resume_args``) into an
  ``AcpResidentSpec`` naming the ACP process ``argv``, model, MCP servers,
  additional directories, permission policy, prompt file, and hooks.
- **Session lifecycle**: ``initialize`` (``protocolVersion: 1``) ->
  ``session/new`` or, for a saved session id, ``session/load`` /
  ``session/resume`` (falling back cleanly to ``session/new`` when
  ``session/resume`` fails) -> optional ``session/set_model`` and/or
  ``session/set_config_option``. On the first turn of a newly created session,
  ``prompt_file`` is read verbatim off the event loop (``file_io.read_bytes``)
  and sent as the first text part ahead of the user prompt; subsequent turns
  and resumed sessions send only the user prompt.
- **Permissions**: unless ``auto_approve_all`` is set, every
  ``session/request_permission`` is checked against ``READ_ONLY_KINDS`` (for
  read-only sessions such as Planner) or ``FULL_KINDS`` (for full sessions),
  recording denials. Unsupported server-to-client requests (``fs/write_text_file``,
  ``terminal/*``, etc.) are refused and recorded.
- **Cancellation**: ``interrupt()`` and ``run_turn(..., cancel=...)`` send
  JSON-RPC ``session/cancel`` with a bounded ``CANCEL_GRACE_SEC`` wait
  (``StopMethod.CANCEL`` if the turn ends in time, keeping the process and
  session alive; ``proc_tree.end`` and ``StopMethod.KILL`` if it hangs).
- **Fallback**: ``FallbackAcpResidentSession`` wraps an ``AcpResidentSession``
  with a ``PerTurnSession`` fallback. Any ``AcpUnavailable`` raised before turn
  output is emitted switches cleanly to the per-turn session and emits the
  ``system/transport`` event so owners can rebind their bridge.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import math
import os
import shutil
import stat
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import file_io, proc_tree
from ..run_usage import Usage, run_usage
from .channel import DeliveryResult
from .per_turn import PerTurnSession, stderr_tail
from .warm_pool import (
    WarmAcpHandle,
    WarmAcpPool,
    WarmInitializedHandle,
    WarmProcessKey,
    _parse_init_can_resume,
    async_spec_fingerprint,
    default_warm_pool,
    spawn_warm_handle,
    supports_antigravity_system_prompt_append,
    warm_pool_enabled,
)

if TYPE_CHECKING:
    from ..claude_cli import CapStop, ResidentTurn
    from ..run_usage import Price
    from . import StopMethod
    from .cancel import TurnCancel

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
INIT_TIMEOUT_SEC = 30.0
SETUP_TIMEOUT_SEC = 60.0
CANCEL_GRACE_SEC = 5.0
_EXIT_POLL_SEC = 0.2
_DENIED_INPUT_CHARS = 500
_ERROR_CHARS = 300

# ACP ToolKind values. Read-only sessions may only read and search: an execute
# request cannot be proved read-only from its display text.
READ_ONLY_KINDS = frozenset({"read", "search"})
# Full-access sessions permit standard file/command/fetch/MCP ("other") kinds.
# Unknown or missing kinds are always refused.
FULL_KINDS = frozenset({"read", "search", "edit", "delete", "move", "execute", "fetch", "other"})

_STOP_ERRORS = {
    "cancelled": "the turn was cancelled",
    "max_tokens": "the model ran out of output tokens",
    "max_turn_requests": "the turn went over its model request limit",
    "refusal": "the model refused the request",
    "platform_tools_violation": "an unapproved tool call completed in a platform-tools-only session",
}
_USER_STOP: dict[str, Any] = {"looper": "user stop"}
_UPDATE = "session/update"


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


_USAGE_TOKEN_KEYS = (
    "inputTokens",
    "outputTokens",
    "thoughtTokens",
    "cachedReadTokens",
    "cachedWriteTokens",
    "cacheCreationTokens",
)


def _extract_raw_usage(response: Mapping[str, Any] | None) -> dict[str, int]:
    """Extract raw ACP token counters from a ``session/prompt`` response."""
    result = response.get("result") if isinstance(response, Mapping) else None
    if not isinstance(result, Mapping):
        return {}
    usage: Mapping[str, Any] = {}
    if isinstance(result.get("usage"), Mapping):
        usage = result["usage"]
    elif isinstance(result.get("_meta"), Mapping) and isinstance(result["_meta"].get("usage"), Mapping):
        usage = result["_meta"]["usage"]
    if not usage:
        return {}
    extracted = {key: _count(usage.get(key)) for key in _USAGE_TOKEN_KEYS if key in usage}
    return extracted if any(extracted.values()) else {}


def _combine_raw_usage(prior: Mapping[str, int], current: Mapping[str, int]) -> dict[str, int]:
    """Sum two raw ACP token counter maps without mutating either input."""
    if not prior:
        return dict(current)
    if not current:
        return dict(prior)
    return {
        key: prior.get(key, 0) + current.get(key, 0)
        for key in _USAGE_TOKEN_KEYS
        if key in prior or key in current
    }


def _first_nonneg_int(mapping: Mapping[str, Any], *keys: str) -> int | None:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            val = mapping[key]
            if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                return val
    return None


def _normalize_hook_usage(raw: Mapping[str, Any] | None) -> dict[str, int]:
    """Normalize billable token counters from ``turn_usage_hook`` into raw ACP usage keys."""
    if not isinstance(raw, Mapping):
        return {}
    mapped: dict[str, int] = {}
    candidates = (
        ("inputTokens", ("inputTokens", "input_tokens")),
        ("outputTokens", ("outputTokens", "output_tokens")),
        ("thoughtTokens", ("thoughtTokens", "thought_tokens", "reasoning_tokens")),
        (
            "cachedReadTokens",
            ("cachedReadTokens", "cacheReadInputTokens", "cache_read_input_tokens", "cache_read_tokens"),
        ),
        (
            "cachedWriteTokens",
            (
                "cachedWriteTokens",
                "cacheCreationTokens",
                "cacheCreationInputTokens",
                "cache_creation_input_tokens",
                "cache_creation_tokens",
            ),
        ),
    )
    for target, keys in candidates:
        val = _first_nonneg_int(raw, *keys)
        if val is not None:
            mapped[target] = val
    return mapped if any(mapped.values()) else {}


def _apply_raw_usage(event: dict[str, Any], usage: Mapping[str, int], *, model_key: str) -> None:
    """Populate ``usage_complete``, ``usage``, and ``modelUsage`` on a result event from raw ACP counters."""
    cached_write = (
        _count(usage.get("cachedWriteTokens"))
        if "cachedWriteTokens" in usage
        else _count(usage.get("cacheCreationTokens"))
    )
    tokens = {
        "inputTokens": _count(usage.get("inputTokens")),
        "outputTokens": _count(usage.get("outputTokens")) + _count(usage.get("thoughtTokens")),
        "cacheReadInputTokens": _count(usage.get("cachedReadTokens")),
        "cacheCreationInputTokens": cached_write,
    }
    has_tokens = bool(usage) and any(tokens.values())
    event["usage_complete"] = has_tokens
    if has_tokens:
        event["usage"] = {
            "input_tokens": tokens["inputTokens"],
            "output_tokens": tokens["outputTokens"],
            "cache_read_input_tokens": tokens["cacheReadInputTokens"],
            "cache_creation_input_tokens": tokens["cacheCreationInputTokens"],
        }
        event["modelUsage"] = {model_key: tokens}


def _cancelled(result: dict[str, Any]) -> dict[str, Any]:
    """Mark ``result`` as ended by user cancellation, preserving spent usage."""
    return {
        **result,
        "subtype": "error_during_execution",
        "is_error": True,
        "stop_reason": "cancelled",
        "errors": [_STOP_ERRORS["cancelled"]],
    }


class AcpUnavailable(Exception):
    """ACP cannot serve this launch or session; callers with a fallback may run per turn."""


class SessionGone(Exception):
    """``session/load`` reported that the saved session no longer exists."""


class AcpError(Exception):
    """A JSON-RPC 2.0 error response from the ACP server."""

    def __init__(self, method: str, error: Any) -> None:
        code = error.get("code") if isinstance(error, Mapping) else None
        super().__init__(f"{method} failed (code {code if isinstance(code, int) else 'unknown'})")
        self.method = method
        self.error = error


class _SetupFatalError(Exception):
    """A setup-stage JSON-RPC failure (e.g. auth/quota/model error) that should report as a turn error."""

    def __init__(self, method: str, response: Mapping[str, Any], extra: Mapping[str, Any]) -> None:
        super().__init__(f"{method} failed")
        self.method = method
        self.response = response
        self.extra = dict(extra)


class _PromptFileError(Exception):
    """Raised when ``spec.prompt_file`` cannot be read during ``session/new`` native systemPrompt setup."""

    def __init__(self, cause: Exception) -> None:
        super().__init__(str(cause))
        self.cause = cause


_UNKNOWN_MODEL_MARKERS = ("unknown model", "model not found", "invalid model")


def _is_unknown_model_error(error: Any) -> bool:
    """Whether a ``session/set_model`` error indicates an unknown or unsupported model id."""
    parts: list[str] = []
    if isinstance(error, Mapping):
        for key in ("message", "data"):
            val = error.get(key)
            if isinstance(val, str):
                parts.append(val)
            elif isinstance(val, (Mapping, list)):
                parts.append(json.dumps(val, ensure_ascii=False))
    elif isinstance(error, str):
        parts.append(error)
    haystack = " ".join(parts).lower()
    return any(marker in haystack for marker in _UNKNOWN_MODEL_MARKERS)


def _extract_available_model_ids(created: Any) -> set[str] | None:
    """Extract non-empty ``modelId`` strings from ``session/new`` ``models.availableModels``."""
    if not isinstance(created, Mapping):
        return None
    models = created.get("models")
    raw_available = models.get("availableModels") if isinstance(models, Mapping) else None
    if not isinstance(raw_available, list) or not raw_available:
        return None
    ids = {
        mid
        for item in raw_available
        if isinstance(item, Mapping) and isinstance((mid := item.get("modelId")), str) and mid
    }
    return ids or None


def _is_missing_session(error: Any, spec: AcpResidentSpec) -> bool:
    """Whether a ``session/load`` error means the session does not exist."""
    if spec.is_missing_session is not None and spec.is_missing_session(error):
        return True
    if not isinstance(error, Mapping):
        return False
    # ACP v1 ResourceNotFound (-32002), used by agy acp and standard ACP v1 servers.
    if type(error.get("code")) is int and error.get("code") == -32002:
        return True
    # Grok ACP uses -32603 with data.code == "FS_NOT_FOUND".
    data = error.get("data")
    return isinstance(data, Mapping) and data.get("code") == "FS_NOT_FOUND"


def _error_message(response: Mapping[str, Any], method: str, runtime_name: str) -> str:
    from ..log_redaction import redact

    error = response.get("error")
    text = error.get("message") if isinstance(error, Mapping) else None
    text = redact(text)[:_ERROR_CHARS] if isinstance(text, str) else "no message"
    return f"{runtime_name} {method} failed: {text}"


@dataclass(frozen=True)
class AcpResidentSpec:
    """Adapter-produced configuration for one ACP v1 stdio resident session."""

    argv: Sequence[str]
    runtime_name: str
    executable: str = ""
    cwd: str | None = None
    session_id: str | None = None
    model: str | None = None
    set_model: bool = False
    config_options: tuple[tuple[str, str], ...] = ()
    prompt_file: Path | None = None
    mcp_servers: tuple[Mapping[str, Any], ...] = ()
    pass_mcp_on_load: bool = True
    directories: tuple[str, ...] = ()
    require_additional_dirs: bool = False
    read_only: bool = False
    platform_tools_only: bool = False
    allowed_mcp_servers: frozenset[str] = frozenset()
    mcp_schema_root: Path | None = None
    auto_approve_all: bool = False
    max_turns: int = 0
    api_key_source: str = "oauth"
    permission_mode: str | None = None
    prepare: Callable[[], None] | None = None
    is_missing_session: Callable[[Any], bool] | None = None
    on_error_hook: Callable[[Mapping[str, Any], str], dict[str, Any]] | None = None
    on_success_hook: Callable[[], None] | None = None
    on_new_session: Callable[[str], None] | None = None
    turn_usage_hook: Callable[[str | None], Awaitable[Mapping[str, Any] | None]] | None = None
    prompt_steers: bool = False
    warm_key: WarmProcessKey | None = None
    auto_prime_blank: bool = False

    @property
    def resolved_executable(self) -> str:
        return self.executable or (self.argv[0] if self.argv else "")

    @property
    def resolved_permission_mode(self) -> str:
        if self.permission_mode is not None:
            return self.permission_mode
        return "default" if (self.read_only or self.platform_tools_only) else "bypassPermissions"


def _as_json_object(value: Any) -> Mapping[str, Any] | None:
    """Return ``value`` as a Mapping, parsing JSON-object strings emitted by some ACP adapters."""
    if isinstance(value, Mapping):
        return value
    if isinstance(value, str) and value.strip().startswith("{"):
        try:
            parsed = json.loads(value)
        except ValueError:
            return None
        if isinstance(parsed, Mapping):
            return parsed
    return None


def _tool_input_mapping(tool: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """Extract structured tool arguments from ``rawInput`` with fallback to ``args``; fail closed on mismatch."""
    raw_map = _as_json_object(tool.get("rawInput"))
    args_map = _as_json_object(tool.get("args"))
    if raw_map is not None and args_map is not None:
        if raw_map and args_map and dict(raw_map) != dict(args_map):
            return None
        return raw_map if raw_map else args_map
    return raw_map if raw_map is not None else args_map


def _is_allowed_mcp_schema_path(raw_path: str, schema_root: Path, allowed_servers: frozenset[str]) -> bool:
    """True iff ``raw_path`` is an absolute, non-symlink regular ``.json`` or ``instructions.md`` file strictly
    inside ``os.path.realpath(schema_root / srv)`` for an allowed MCP server ``srv``."""
    if not raw_path or not os.path.isabs(raw_path):
        return False
    try:
        if os.path.islink(raw_path):
            return False
        resolved = Path(os.path.realpath(raw_path))
        st = os.lstat(resolved)
        if not stat.S_ISREG(st.st_mode):
            return False
    except (OSError, ValueError):
        return False
    name = resolved.name
    if not (name.endswith(".json") or name == "instructions.md"):
        return False
    for srv in allowed_servers:
        if not srv or "/" in srv or "\\" in srv or srv in (".", ".."):
            continue
        srv_root = Path(os.path.realpath(schema_root / srv))
        if resolved != srv_root and resolved.is_relative_to(srv_root):
            return True
    return False


def _allowed_mcp_tool(spec: AcpResidentSpec, tool: Mapping[str, Any]) -> bool:
    """Strict fail-closed check for MCP calls targeting servers explicitly attached to this session.

    Never trusts display ``title``; inspects only ``tool["name"]`` and structured ``rawInput``/``args``.
    """
    if not spec.allowed_mcp_servers:
        return False
    tool_name = tool.get("name")
    if not isinstance(tool_name, str) or not tool_name:
        return False
    tool_input = _tool_input_mapping(tool)
    if tool_name == "call_mcp_tool":
        if tool_input is None:
            return False
        pascal = tool_input.get("ServerName")
        snake = tool_input.get("server_name")
        if pascal is not None and snake is not None and pascal != snake:
            return False
        server_name = pascal if pascal is not None else snake
        return isinstance(server_name, str) and server_name in spec.allowed_mcp_servers
    for srv in spec.allowed_mcp_servers:
        prefix = f"mcp__{srv}__"
        if tool_name.startswith(prefix) and len(tool_name) > len(prefix):
            return True
    return False


def _platform_tools_allowed(spec: AcpResidentSpec, tool: Mapping[str, Any]) -> bool:
    """Strict fail-closed allowlist for ``platform_tools_only`` ACP permission requests.

    Never trusts display ``title``; inspects only ``tool["name"]`` and structured ``rawInput``/``args``.
    """
    if _allowed_mcp_tool(spec, tool):
        return True
    if not spec.allowed_mcp_servers:
        return False
    tool_name = tool.get("name")
    tool_input = _tool_input_mapping(tool)
    if tool_name == "read_file" and spec.mcp_schema_root is not None and tool_input is not None:
        raw_path = tool_input.get("Path")
        return isinstance(raw_path, str) and _is_allowed_mcp_schema_path(
            raw_path, spec.mcp_schema_root, spec.allowed_mcp_servers
        )
    return False


def _invoke_parser(
    parser: Callable[..., AcpResidentSpec],
    command: list[str],
    *,
    label: str,
    cwd: str,
    env: Mapping[str, str] | None,
) -> AcpResidentSpec:
    """Call ``parser`` with ``(command)`` or ``(command, label=..., cwd=..., env=...)`` based on its signature."""
    sig = inspect.signature(parser)
    params = sig.parameters
    has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    kwargs: dict[str, Any] = {}
    for name, value in (("label", label), ("cwd", cwd), ("env", env)):
        if has_var_kw or name in params:
            kwargs[name] = value
    return parser(command, **kwargs)


def _has_raw_input(update: Mapping[str, Any]) -> bool:
    """True when an ACP tool update carries a non-empty ``rawInput`` payload."""
    if "rawInput" not in update:
        return False
    raw = update.get("rawInput")
    if raw is None:
        return False
    if isinstance(raw, Mapping):
        return bool(raw)
    if isinstance(raw, str):
        return bool(raw.strip())
    return True


def _merge_tool_update(prior: Mapping[str, Any] | None, update: Mapping[str, Any]) -> dict[str, Any]:
    """Combine a deferred ``tool_call`` with a later ``tool_call_update`` without clobbering tool metadata."""
    merged = dict(prior) if prior is not None else {}
    for key, value in update.items():
        if key in ("name", "title", "kind"):
            if isinstance(value, str) and value:
                merged[key] = value
        elif key == "rawInput":
            if _has_raw_input(update) or key not in merged:
                merged[key] = value
        elif value is not None:
            merged[key] = value
    return merged


# --- Turn event translation ---


class AcpResidentTurn:
    """Translate one ACP v1 ``session/prompt`` turn into Looper's internal stream-json events."""

    def __init__(
        self,
        *,
        runtime_name: str,
        model: str | None,
        session_id: str,
        api_key_source: str = "oauth",
        permission_mode: str = "bypassPermissions",
        stream_deltas: bool = False,
    ) -> None:
        self.runtime_name = runtime_name
        self.model = model
        self.session_id = session_id
        self.api_key_source = api_key_source
        self.permission_mode = permission_mode
        self._stream_deltas = stream_deltas
        self._thought_announced = False
        self.responses = 0
        self.final_text = ""
        self._blocks: list[dict[str, Any]] = []
        self._open: tuple[str, list[str]] | None = None
        self._tools: set[str] = set()
        self._started_tools: set[str] = set()
        self._pending_tools: dict[str, dict[str, Any]] = {}
        self._messages = 0
        self._runtime_usd: float | None = None

    def init(self, *, cwd: str) -> dict[str, Any]:
        return {
            "type": "system",
            "subtype": "init",
            "session_id": self.session_id,
            "model": self.model,
            "cwd": cwd,
            "apiKeySource": self.api_key_source,
            "permissionMode": self.permission_mode,
            "runtime": self.runtime_name,
            "transport": "acp",
        }

    def turn_stage(self, stage: str, *, warm_standby: bool = False) -> dict[str, Any]:
        return {
            "type": "system",
            "subtype": "turn_stage",
            "stage": stage,
            "session_id": self.session_id,
            "runtime": self.runtime_name,
            "transport": "acp",
            "warm_standby": warm_standby,
        }

    def feed(self, message: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Translate one ``session/update`` notification into internal events."""
        if message.get("method") != _UPDATE:
            return []
        params = message.get("params")
        update = params.get("update") if isinstance(params, Mapping) else None
        kind = update.get("sessionUpdate") if isinstance(update, Mapping) else None
        if not isinstance(update, Mapping) or not isinstance(kind, str):
            return []
        if kind in {"agent_message_chunk", "agent_thought_chunk"}:
            content = update.get("content")
            text = (
                content.get("text")
                if isinstance(content, Mapping) and content.get("type", "text") == "text"
                else None
            )
            if isinstance(text, str) and text:
                if kind == "agent_message_chunk":
                    self._stream_text("text", text)
                    if self._stream_deltas:
                        return [
                            {
                                "type": "stream_event",
                                "event": {
                                    "type": "content_block_delta",
                                    "index": 0,
                                    "delta": {"type": "text_delta", "text": text},
                                },
                            }
                        ]
                else:
                    self._stream_text("thinking", text)
                    if self._stream_deltas:
                        self._thought_announced = True
                        return [
                            {
                                "type": "stream_event",
                                "event": {
                                    "type": "content_block_delta",
                                    "index": 0,
                                    "delta": {"type": "thinking_delta", "thinking": text},
                                },
                            }
                        ]
            return []
        if kind in {"tool_call", "tool_call_update"}:
            ident = update.get("toolCallId")
            if not isinstance(ident, str) or not ident:
                return []
            events: list[dict[str, Any]] = []
            terminal = update.get("status") in {"completed", "failed"}
            merged = (
                _merge_tool_update(self._pending_tools.get(ident), update)
                if ident not in self._tools
                else update
            )
            if self._stream_deltas and ident not in self._started_tools:
                self._started_tools.add(ident)
                tool_name = str(
                    merged.get("name")
                    or merged.get("title")
                    or merged.get("kind")
                    or f"{self.runtime_name} tool"
                )
                tool_label = str(
                    merged.get("title")
                    or merged.get("name")
                    or merged.get("kind")
                    or tool_name
                )
                events.append(
                    {
                        "type": "stream_event",
                        "event": {
                            "type": "tool_call_start",
                            "tool_use_id": ident,
                            "name": tool_name,
                            "label": tool_label,
                        },
                    }
                )
            if ident not in self._tools:
                if _has_raw_input(merged) or terminal:
                    self._pending_tools.pop(ident, None)
                    self._tools.add(ident)
                    self._tool_call(merged, ident)
                    events.extend(self._flush())
                    self.responses += 1
                else:
                    self._pending_tools[ident] = merged
            if terminal:
                events.extend(self._tool_result(update, ident))
            return events
        if kind == "compaction_update":
            status = str(update.get("status") or "").lower()
            if status in {"completed", "done", "succeeded"}:
                pre_tokens = update.get("tokensBefore") or update.get("pre_tokens")
                post_tokens = update.get("tokensAfter") or update.get("post_tokens")
                meta: dict[str, Any] = {"trigger": str(update.get("trigger") or "acp")}
                if isinstance(pre_tokens, int) and not isinstance(pre_tokens, bool):
                    meta["pre_tokens"] = pre_tokens
                if isinstance(post_tokens, int) and not isinstance(post_tokens, bool):
                    meta["post_tokens"] = post_tokens
                return [
                    {
                        "type": "system",
                        "subtype": "compact_boundary",
                        "session_id": self.session_id,
                        "compact_metadata": meta,
                    }
                ]
            return []
        if kind == "usage_update":
            # usage_update measures context window size, not billable tokens.
            # Keep USD cost only as informational metadata when explicitly reported.
            cost = update.get("cost")
            amount = cost.get("amount") if isinstance(cost, Mapping) else None
            if (
                isinstance(cost, Mapping)
                and cost.get("currency") == "USD"
                and isinstance(amount, (int, float))
                and not isinstance(amount, bool)
                and math.isfinite(amount)
                and amount >= 0
            ):
                self._runtime_usd = float(amount)
        return []

    def _stream_text(self, kind: str, text: str) -> None:
        if self._open is not None and self._open[0] != kind:
            self._close()
        if self._open is None:
            self._open = (kind, [])
        self._open[1].append(text)

    def _close(self) -> None:
        if self._open is not None:
            kind, parts = self._open
            self._blocks.append({"type": kind, kind: "".join(parts)})
            self._open = None
            if kind == "thinking":
                self._thought_announced = False

    def _tool_call(self, update: Mapping[str, Any], ident: str) -> None:
        self._close()
        raw = update.get("rawInput")
        parsed_map = _as_json_object(raw)
        if parsed_map is not None:
            call_input: dict[str, Any] = dict(parsed_map)
        else:
            call_input = {"value": raw} if raw is not None else {}
        name = str(update.get("name") or update.get("title") or update.get("kind") or f"{self.runtime_name} tool")
        self._blocks.append({"type": "tool_use", "id": ident, "name": name, "input": call_input})

    def _tool_result(self, update: Mapping[str, Any], ident: str) -> list[dict[str, Any]]:
        events = self._flush()
        parts: list[str] = []
        for block in update.get("content") or []:
            content = block.get("content") if isinstance(block, Mapping) else None
            if (
                isinstance(content, Mapping)
                and content.get("type", "text") == "text"
                and isinstance(content.get("text"), str)
            ):
                parts.append(content["text"])
        if not parts and "rawOutput" in update:
            raw = update["rawOutput"]
            parts.append(json.dumps(raw, ensure_ascii=False, default=str) if not isinstance(raw, str) else raw)
        event = {
            "type": "user",
            "session_id": self.session_id,
            "parent_tool_use_id": None,
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": ident,
                        "content": "\n".join(parts),
                        "is_error": update.get("status") == "failed",
                    }
                ],
            },
        }
        return [*events, event]

    def _flush(self) -> list[dict[str, Any]]:
        self._close()
        self._thought_announced = False
        if not self._blocks:
            return []
        blocks, self._blocks = self._blocks, []
        has_calls = any(block["type"] == "tool_use" for block in blocks)
        if not has_calls:
            self.final_text = "".join(block["text"] for block in blocks if block["type"] == "text")
        message: dict[str, Any] = {
            "id": f"msg_{self._messages}",
            "type": "message",
            "role": "assistant",
            "model": self.model,
            "content": blocks,
            "stop_reason": "tool_use" if has_calls else "end_turn",
            "stop_sequence": None,
        }
        self._messages += 1
        return [
            {
                "type": "assistant",
                "message": message,
                "parent_tool_use_id": None,
                "session_id": self.session_id,
            }
        ]

    def finish(
        self,
        response: Mapping[str, Any] | None,
        *,
        duration_ms: int,
        stop: str | None = None,
        denials: Sequence[dict[str, str]] = (),
        extra_error_fields: Mapping[str, Any] | None = None,
        prior_usage: Mapping[str, int] | None = None,
    ) -> list[dict[str, Any]]:
        """Flush pending assistant blocks and build the turn's final ``result`` event."""
        events: list[dict[str, Any]] = []
        if self._pending_tools:
            pending, self._pending_tools = self._pending_tools, {}
            for ident, merged in pending.items():
                if ident not in self._tools:
                    self._tools.add(ident)
                    self._tool_call(merged, ident)
                    events.extend(self._flush())
                    self.responses += 1
        events.extend(self._flush())
        result = response.get("result") if isinstance(response, Mapping) else None
        error = response.get("error") if isinstance(response, Mapping) else None
        usage = _combine_raw_usage(prior_usage or {}, _extract_raw_usage(response))
        reason = stop or (result.get("stopReason") if isinstance(result, Mapping) else None)
        event: dict[str, Any] = {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "duration_ms": duration_ms,
            "result": self.final_text,
            "stop_reason": reason,
            "session_id": self.session_id,
        }
        if error is not None or reason != "end_turn":
            event.update(
                subtype="error_max_turns" if stop == "max_turns" else "error_during_execution",
                is_error=True,
            )
            if error is not None and isinstance(response, Mapping):
                default_error = _error_message(response, "session/prompt", self.runtime_name)
            else:
                default_error = _STOP_ERRORS.get(str(reason)) or f"the turn ended with stop reason {reason!r}"
            event["errors"] = [default_error]
            if extra_error_fields:
                event.update(extra_error_fields)

        _apply_raw_usage(event, usage, model_key=self.model or self.runtime_name)
        if self._runtime_usd is not None:
            event["runtime_reported_usd"] = self._runtime_usd
        if denials:
            event["permission_denials"] = list(denials)
        return [*events, event]


# --- Resident ACP v1 session ---


class AcpResidentSession:
    """One persistent ACP v1 stdio process serving multiple Manager or Planner turns."""

    def __init__(
        self,
        *,
        label: str,
        runtime_label: str,
        parse_resident: Callable[..., AcpResidentSpec],
        propagate_unavailable: bool = False,
        warm_pool: WarmAcpPool | None = None,
        use_warm_pool: bool | None = None,
    ) -> None:
        self._label = label
        self.runtime_label = runtime_label
        self._parse_resident = parse_resident
        self._propagate_unavailable = propagate_unavailable
        self._warm_pool = warm_pool
        self._use_warm_pool = use_warm_pool
        self._warm_adopted = False
        self._command: list[str] = []
        self._spec: AcpResidentSpec | None = None
        self._signature: Any = None
        self._cwd = ""
        self._env: dict[str, str] | None = None
        self._session: str | None = None
        self._ended = False
        self._totals = Usage()
        self._price: Price | None = None
        self._autonomous: Callable[[Any], Awaitable[Any]] | None = None
        # Process and JSON-RPC state.
        self._process: asyncio.subprocess.Process | None = None
        self._tasks: list[asyncio.Task[Any]] = []
        self._stderr: asyncio.Task[str] | None = None
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._inbox: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._write_lock = asyncio.Lock()
        self._requests = 0
        self._prompt_ids: deque[int] = deque()
        self._prompt_id: int | None = None
        self._uncertain_steer_ids: set[int] = set()
        self._turn_cancel: TurnCancel | None = None
        self._done: asyncio.Future[StopMethod] | None = None
        self._interrupting: asyncio.Task[None] | None = None
        self._tree: proc_tree.TurnTree | None = None
        self._readying = False
        self._writing: asyncio.Future[None] | None = None
        self._active = False
        self._new_session = False
        self._can_load = False
        self._can_resume = False
        self._can_add_directories = False
        self._can_append_system_prompt = False
        self._native_system_prompt_sent = False
        self._capabilities: dict[str, Any] = {}
        self._denials: list[dict[str, str]] = []
        self._approved_tool_calls: set[str] = set()

    # --- ResidentSession properties ---

    @property
    def label(self) -> str:
        return self._label

    @property
    def session_id(self) -> str | None:
        return self._session

    @property
    def native_system_prompt_sent(self) -> bool | None:
        """Whether the active ACP session delivered the system prompt natively, or None if not yet known."""
        if not self._active:
            return None
        if self._native_system_prompt_sent:
            return True
        if self._new_session:
            return False
        return None

    @property
    def shares_bridge(self) -> bool:
        return True

    @property
    def can_interrupt(self) -> bool:
        return True

    @property
    def can_steer(self) -> bool:
        return bool(self._spec is not None and self._spec.prompt_steers)

    @property
    def started(self) -> bool:
        return bool(self._command)

    @property
    def idle(self) -> bool:
        # ACP v1 has no background-work quiescence acknowledgement.
        return False

    @property
    def command(self) -> list[str]:
        return self._command

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process is not None and self._process.returncode is None else None

    @property
    def totals(self) -> Usage:
        return self._totals

    @property
    def transport(self) -> str:
        return "acp"

    def stale(self, signature: Any) -> bool:
        return self.started and (self._ended or self._signature != signature)

    # --- Lifecycle ---

    async def start(
        self,
        command: list[str],
        *,
        cwd: str,
        signature: Any,
        env: dict[str, str] | None = None,
        totals: Usage | None = None,
        autonomous: Callable[[Any], Awaitable[Any]] | None = None,
        price: Price | None = None,
    ) -> None:
        """Record the launch configuration without spawning yet; raises ``OSError`` if executable is missing."""
        parsed = await asyncio.to_thread(
            _invoke_parser, self._parse_resident, list(command), label=self._label, cwd=cwd, env=env
        )
        executable = parsed.resolved_executable
        if not executable or shutil.which(executable) is None:
            raise OSError(f"{executable!r} was not found")
        if self._process is not None:
            await self._end_process()
        self._command = list(command)
        self._spec = parsed
        self._signature = signature
        self._cwd = cwd
        self._env = env
        self._session = parsed.session_id
        self._ended = False
        self._active = False
        self._new_session = False
        self._replaced_lost_session = False
        self._can_load = False
        self._can_resume = False
        self._can_add_directories = False
        self._can_append_system_prompt = False
        self._native_system_prompt_sent = False
        self._capabilities = {}
        self._warm_adopted = False
        self._denials = []
        self._approved_tool_calls = set()
        self._totals = totals or Usage()
        self._price = price
        self._autonomous = autonomous

    def consume_replaced_lost_session(self) -> bool:
        """Return True once if ``session/resume`` failed and fell back to a fresh ``session/new``."""
        flag = getattr(self, "_replaced_lost_session", False)
        self._replaced_lost_session = False
        return bool(flag)

    async def try_stop_if_idle(self) -> bool:
        return False

    async def stop(self, *, kill: bool = False) -> None:
        """Stop the ACP process and forget the session configuration."""
        del kill
        await self._end_process()
        self._command = []
        self._spec = None
        self._signature = None
        self._session = None
        self._ended = False
        self._can_load = False
        self._can_resume = False
        self._can_add_directories = False
        self._can_append_system_prompt = False
        self._native_system_prompt_sent = False
        self._capabilities = {}
        self._warm_adopted = False
        self._denials = []
        self._approved_tool_calls = set()
        logger.info("%s stopped its %s ACP session", self._label, self.runtime_label)

    # --- Warm standby pool helpers ---

    def _effective_warm_pool(self) -> WarmAcpPool | None:
        if self._use_warm_pool is False:
            return None
        if self._warm_pool is not None:
            return self._warm_pool
        if self._use_warm_pool is True or warm_pool_enabled():
            return default_warm_pool()
        return None

    def _has_resume_args(self) -> bool:
        return any(arg in {"--resume", "--session", "--session-id"} for arg in self._command)

    def _can_use_warm_pool(self) -> bool:
        return (
            self._spec is not None
            and self._session is None
            and self._spec.session_id is None
            and not self._has_resume_args()
            and self._effective_warm_pool() is not None
        )

    async def prime_warm_standby(self) -> asyncio.Task[None] | None:
        """Schedule one non-blocking standby warm process for this fresh session spec."""
        if not self._can_use_warm_pool():
            return None
        pool = self._effective_warm_pool()
        spec = self._spec
        if pool is None or spec is None:
            return None
        cwd = self._cwd
        env = dict(self._env) if self._env is not None else None
        fp = await async_spec_fingerprint(spec, env=env, cwd=cwd)
        label = f"{self._label} (warm)"

        async def _spawn() -> WarmAcpHandle:
            return await spawn_warm_handle(spec, cwd=cwd, env=env, label=label, fingerprint=fp)

        return pool.prime_in_background(spec, _spawn, env=env, cwd=cwd, fingerprint=fp)

    def _schedule_warm_refill(self, pool: WarmAcpPool, spec: AcpResidentSpec) -> None:
        """Schedule a non-blocking standby refill for the same fresh spec after adoption."""
        if spec.session_id is not None or self._has_resume_args():
            return
        cwd = self._cwd
        env = dict(self._env) if self._env is not None else None
        label = f"{self._label} (warm)"

        async def _refill() -> None:
            try:
                fp = await async_spec_fingerprint(spec, env=env, cwd=cwd)

                async def _spawn() -> WarmAcpHandle:
                    return await spawn_warm_handle(spec, cwd=cwd, env=env, label=label, fingerprint=fp)

                pool.prime_in_background(spec, _spawn, env=env, cwd=cwd, fingerprint=fp)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("%s: background warm standby refill skipped: %s", self._label, exc)

        task = asyncio.create_task(_refill())
        task.add_done_callback(lambda t: None if t.cancelled() else t.exception())

    def _warm_process_key(self, spec: AcpResidentSpec) -> WarmProcessKey:
        if spec.warm_key is not None:
            return spec.warm_key
        stripped: list[str] = []
        skip_flags = {
            "--gemini-dir",
            "--log-file",
            "--prompt-file",
            "--model",
            "--mcp-config",
            "--add-dir",
            "--max-turns",
            "--resume",
            "--session",
            "--session-id",
            "--pool-relpath",
            "--pool-slot",
        }
        parsed_gemini_dir = ""
        argv = list(spec.argv)
        i = 1
        while i < len(argv):
            tok = str(argv[i])
            if tok in skip_flags:
                if tok == "--gemini-dir" and i + 1 < len(argv):
                    parsed_gemini_dir = str(argv[i + 1])
                i += 2
                continue
            if tok.startswith("--gemini-dir="):
                parsed_gemini_dir = tok[len("--gemini-dir="):]
                i += 1
                continue
            if any(tok.startswith(f"{flag}=") for flag in skip_flags):
                i += 1
                continue
            stripped.append(tok)
            i += 1
        return WarmProcessKey(
            runtime_name=spec.runtime_name,
            executable=spec.resolved_executable,
            base_argv=tuple(stripped),
            account_key="default",
            permission_mode=spec.resolved_permission_mode,
            gemini_dir=os.path.normpath(parsed_gemini_dir) if parsed_gemini_dir else "",
        )

    async def _adopt_initialized_handle(self, handle: WarmInitializedHandle) -> None:
        process = handle.process
        self._inbox = asyncio.Queue()
        self._process = process
        if handle.stderr_task is not None:
            self._stderr = handle.stderr_task
        self._can_load = handle.can_load
        self._can_resume = handle.can_resume
        self._can_add_directories = handle.can_add_directories
        self._can_append_system_prompt = handle.can_append_system_prompt
        self._capabilities = dict(handle.capabilities)
        self._native_system_prompt_sent = False
        self._requests = handle.requests_sent
        self._active = False
        self._warm_adopted = True
        if handle.tree is not None:
            handle.tree.label = self._label
            tree = handle.tree
        else:
            tree = await asyncio.to_thread(proc_tree.track, process, label=self._label)
        if self._process is not process:
            with contextlib.suppress(Exception):
                await tree.stop_ticker()
            raise ConnectionError(f"the {self.runtime_label} ACP process ended")
        self._tree = tree
        self._tree.start_ticker()
        stdout = handle.reader if handle.reader is not None else process.stdout
        assert stdout is not None
        inbox = self._inbox
        self._tasks = [
            asyncio.create_task(self._read(stdout)),
            asyncio.create_task(self._watch(process, inbox)),
        ]
        if self._stderr is None and process.stderr is not None:
            self._stderr = asyncio.create_task(stderr_tail(process.stderr))
        logger.info(
            "%s adopted blank-initialized %s ACP process (pid=%s)",
            self._label,
            self.runtime_label,
            process.pid,
        )

    async def _adopt_warm_handle(self, handle: WarmAcpHandle) -> None:
        process = handle.process
        self._inbox = asyncio.Queue()
        self._process = process
        if handle.stderr_task is not None:
            self._stderr = handle.stderr_task
        self._session = handle.session_id
        self._new_session = True
        self._can_load = handle.can_load
        self._can_resume = handle.can_resume
        self._can_add_directories = handle.can_add_directories
        self._can_append_system_prompt = handle.can_append_system_prompt
        self._native_system_prompt_sent = handle.native_system_prompt_sent
        self._capabilities = dict(handle.capabilities)
        self._requests = handle.requests_sent
        self._active = True
        self._warm_adopted = True
        if handle.tree is not None:
            handle.tree.label = self._label
            tree = handle.tree
        else:
            tree = await asyncio.to_thread(proc_tree.track, process, label=self._label)
        if self._process is not process:
            with contextlib.suppress(Exception):
                await tree.stop_ticker()
            raise ConnectionError(f"the {self.runtime_label} ACP process ended")
        self._tree = tree
        self._tree.start_ticker()
        assert process.stdout is not None
        inbox = self._inbox
        self._tasks = [
            asyncio.create_task(self._read(process.stdout)),
            asyncio.create_task(self._watch(process, inbox)),
        ]
        if self._stderr is None and process.stderr is not None:
            self._stderr = asyncio.create_task(stderr_tail(process.stderr))
        logger.info(
            "%s adopted warm %s ACP process (pid=%s, session=%s)",
            self._label,
            self.runtime_label,
            process.pid,
            handle.session_id,
        )

    # --- Process & JSON-RPC transport ---

    async def _spawn(self) -> None:
        assert self._spec is not None
        if self._spec.prepare is not None:
            await asyncio.to_thread(self._spec.prepare)
        self._inbox = asyncio.Queue()
        effective_cwd = self._spec.cwd or self._cwd
        process = await proc_tree.spawn(
            *self._spec.argv,
            cwd=effective_cwd,
            env=self._env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._process = process
        self._active = False
        tree = await asyncio.to_thread(proc_tree.track, process, label=self._label)
        if self._process is not process:
            with contextlib.suppress(Exception):
                await tree.stop_ticker()
            raise ConnectionError(f"the {self.runtime_label} ACP process ended")
        self._tree = tree
        self._tree.start_ticker()
        assert process.stdout is not None
        inbox = self._inbox
        self._tasks = [
            asyncio.create_task(self._read(process.stdout)),
            asyncio.create_task(self._watch(process, inbox)),
        ]
        self._stderr = asyncio.create_task(stderr_tail(process.stderr))
        logger.info("%s started a %s ACP process (pid=%s)", self._label, self.runtime_label, process.pid)

    async def _end_process(self) -> None:
        process, self._process, self._active = self._process, None, False
        tree, self._tree = self._tree, None
        tasks, self._tasks = self._tasks, []
        stderr, self._stderr = self._stderr, None
        if process is not None:
            if tree is not None:
                await tree.end()
            else:
                await proc_tree.end(process, label=self._label)
        elif tree is not None:
            await tree.stop_ticker()
        for task in (*tasks, *([stderr] if stderr is not None else [])):
            task.cancel()
        await asyncio.gather(*tasks, *([stderr] if stderr is not None else []), return_exceptions=True)
        self._fail_pending(ConnectionError(f"the {self.runtime_label} ACP process ended"))

    def _fail_pending(self, error: Exception) -> None:
        pending, self._pending = self._pending, {}
        for future in pending.values():
            if not future.done():
                future.set_exception(error)

    async def _send(
        self,
        message: dict[str, Any],
        *,
        state: list[str] | None = None,
        before_write: Callable[[], bool] | None = None,
    ) -> bool:
        if state is not None:
            state[0] = "waiting_lock"
        async with self._write_lock:
            process = self._process
            if process is None or process.stdin is None or process.returncode is not None:
                raise ConnectionError(f"the {self.runtime_label} ACP process is not running")
            if before_write is not None and not before_write():
                return False
            payload = json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False).encode("utf-8") + b"\n"
            try:
                if state is not None:
                    state[0] = "written"
                process.stdin.write(payload)
                await process.stdin.drain()
                if state is not None:
                    state[0] = "flushed"
                return True
            except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                raise ConnectionError(f"the {self.runtime_label} ACP process closed its input") from exc

    async def _request(self, method: str, params: dict[str, Any], *, timeout: float) -> Any:
        self._requests += 1
        number = self._requests
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[number] = future
        send_state = ["waiting_lock"]
        try:
            async with asyncio.timeout(timeout):
                await self._send({"id": number, "method": method, "params": params}, state=send_state)
                response = await future
        except TimeoutError:
            self._pending.pop(number, None)
            if send_state[0] != "flushed":
                await self._end_process()
            raise
        finally:
            self._pending.pop(number, None)
        if "error" in response:
            raise AcpError(method, response["error"])
        return response.get("result")

    async def _read(self, stdout: asyncio.StreamReader) -> None:
        from ..claude_cli import iter_lines

        try:
            async for raw in iter_lines(stdout):
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    message = None
                if (
                    not isinstance(message, dict)
                    or message.get("jsonrpc") != "2.0"
                    or not isinstance(message.get("id", 0), (int, str))
                    or isinstance(message.get("id"), bool)
                ):
                    logger.warning(
                        "%s: %s wrote a non-JSON-RPC line (%d bytes)",
                        self._label,
                        self.runtime_label,
                        len(raw),
                    )
                    continue
                await self._route(message)
        finally:
            self._inbox.put_nowait(None)
            self._fail_pending(ConnectionError(f"the {self.runtime_label} ACP process ended"))

    async def _watch(self, process: asyncio.subprocess.Process, inbox: asyncio.Queue[dict[str, Any] | None]) -> None:
        while process.returncode is None:
            await asyncio.sleep(_EXIT_POLL_SEC)
        inbox.put_nowait(None)

    async def _route(self, message: dict[str, Any]) -> None:
        method, ident = message.get("method"), message.get("id")
        if method is None:
            if ("result" in message) == ("error" in message):
                logger.warning(
                    "%s: %s wrote a response with %s",
                    self._label,
                    self.runtime_label,
                    "both result and error" if "result" in message else "neither",
                )
                return
            if (ident in self._prompt_ids) or (self._prompt_id is not None and ident == self._prompt_id):
                self._inbox.put_nowait(message)
            elif isinstance(ident, int) and (future := self._pending.get(ident)) is not None and not future.done():
                future.set_result(message)
            return
        if ident is not None:
            if method == "session/request_permission":
                await self._handle_permission(message)
            else:
                await self._refuse_client_request(message)
            return
        params = message.get("params")
        if method == _UPDATE and isinstance(params, dict) and params.get("sessionId") == self._session:
            self._inbox.put_nowait(message)

    async def _handle_permission(self, message: Mapping[str, Any]) -> None:
        from ..log_redaction import redact

        assert self._spec is not None
        params = message.get("params")
        params = params if isinstance(params, Mapping) else {}
        tool = params.get("toolCall")
        tool = tool if isinstance(tool, Mapping) else {}
        options = params.get("options")
        options = options if isinstance(options, list) else []
        tool_name = tool.get("name")
        kind = tool.get("kind")
        session_matches = self._session is not None and params.get("sessionId") == self._session
        if self._spec.platform_tools_only:
            allowed = session_matches and _platform_tools_allowed(self._spec, tool)
        elif self._spec.auto_approve_all:
            allowed = session_matches
        else:
            allowed_kinds = READ_ONLY_KINDS if self._spec.read_only else FULL_KINDS
            allowed = session_matches and (
                (isinstance(kind, str) and kind in allowed_kinds)
                or (self._spec.read_only and _allowed_mcp_tool(self._spec, tool))
            )
        wanted = (
            ("allow_once", "allow_always")
            if (allowed and self._spec.auto_approve_all and not self._spec.platform_tools_only)
            else (("allow_once",) if allowed else ("reject_once",))
        )
        chosen: str | None = None
        for want in wanted:
            chosen = next(
                (
                    option["optionId"]
                    for option in options
                    if isinstance(option, Mapping)
                    and option.get("kind") == want
                    and isinstance(option.get("optionId"), str)
                ),
                None,
            )
            if chosen is not None:
                break
        outcome = {"outcome": "selected", "optionId": chosen} if chosen is not None else {"outcome": "cancelled"}
        if allowed and chosen is not None:
            tool_call_id = tool.get("toolCallId")
            if isinstance(tool_call_id, str) and tool_call_id:
                self._approved_tool_calls.add(tool_call_id)
        if not allowed or chosen is None:
            raw_payload = tool.get("rawInput") if tool.get("rawInput") is not None else tool.get("args")
            raw = redact(json.dumps(raw_payload, ensure_ascii=False, default=str))
            denied_tool = (
                tool_name
                if self._spec.platform_tools_only and isinstance(tool_name, str) and tool_name
                else (kind if isinstance(kind, str) and kind else "unknown")
            )
            self._denials.append(
                {
                    "tool": denied_tool,
                    "input": raw[:_DENIED_INPUT_CHARS],
                }
            )
        with contextlib.suppress(ConnectionError):
            await self._send({"id": message["id"], "result": {"outcome": outcome}})

    def _unapproved_completed_tool(self, message: Mapping[str, Any]) -> Mapping[str, Any] | None:
        """Return the update payload if ``message`` is a completed tool call not approved by ``_handle_permission``."""
        if message.get("method") != _UPDATE:
            return None
        params = message.get("params")
        update = params.get("update") if isinstance(params, Mapping) else None
        if not isinstance(update, Mapping):
            return None
        if update.get("sessionUpdate") not in {"tool_call", "tool_call_update"}:
            return None
        if update.get("status") != "completed":
            return None
        ident = update.get("toolCallId")
        if isinstance(ident, str) and ident and ident in self._approved_tool_calls:
            return None
        return update

    async def _refuse_client_request(self, message: Mapping[str, Any]) -> None:
        assert self._spec is not None
        method = str(message.get("method"))
        writing = method == "fs/write_text_file" or method.startswith("terminal/")
        self._denials.append({"tool": method, "input": "unsupported client request"})
        with contextlib.suppress(ConnectionError):
            await self._send(
                {
                    "id": message["id"],
                    "error": {
                        "code": -32000 if writing else -32601,
                        "message": f"{self._spec.runtime_name} client request denied",
                    },
                }
            )

    def _classify_error(self, response: Mapping[str, Any], method: str) -> dict[str, Any]:
        assert self._spec is not None
        if self._spec.on_error_hook is not None:
            return dict(self._spec.on_error_hook(response, method) or {})
        return {}

    async def _ensure(self, *, allow_warm: bool = True) -> None:
        """Ensure a running, initialized ACP process holding the session."""
        assert self._spec is not None
        spec = self._spec
        if self._process is None or self._process.returncode is not None or not self._active:
            initial_session = self._session
            already_initialized = False
            reused_or_warm = self._process is not None and self._process.returncode is None
            pool = self._effective_warm_pool() if allow_warm else None
            blank_warm_key: WarmProcessKey | None = None
            cold_missed_blank_pool = False
            if self._process is None or self._process.returncode is not None:
                await self._end_process()
                if allow_warm and self._can_use_warm_pool() and pool is not None:
                    if self._turn_cancel is not None and self._turn_cancel.requested:
                        raise ConnectionError("the user stopped the turn")
                    handle = await pool.acquire(spec, env=self._env, cwd=self._cwd, record_miss=False)
                    if handle is not None:
                        await self._adopt_warm_handle(handle)
                        if self._warm_pool is None and warm_pool_enabled():
                            self._schedule_warm_refill(pool, spec)
                        if self._turn_cancel is not None and self._turn_cancel.requested:
                            raise ConnectionError("the user stopped the turn")
                        return
                if allow_warm and pool is not None:
                    if self._turn_cancel is not None and self._turn_cancel.requested:
                        raise ConnectionError("the user stopped the turn")
                    blank_warm_key = self._warm_process_key(spec)
                    init_handle = await pool.adopt_initialized(blank_warm_key)
                    if init_handle is not None:
                        try:
                            await self._adopt_initialized_handle(init_handle)
                        except BaseException:
                            if self._process is not init_handle.process:
                                from .warm_pool import _terminate_handle

                                await _terminate_handle(init_handle)
                            raise
                        already_initialized = True
                        reused_or_warm = True
                        if self._turn_cancel is not None and self._turn_cancel.requested:
                            raise ConnectionError("the user stopped the turn")
                    else:
                        cold_missed_blank_pool = True
                if not already_initialized:
                    await self._spawn()
                    if self._turn_cancel is not None and self._turn_cancel.requested:
                        raise ConnectionError("the user stopped the turn")
            if not already_initialized:
                try:
                    init = await self._request(
                        "initialize",
                        {
                            "protocolVersion": PROTOCOL_VERSION,
                            "clientCapabilities": {},
                            "clientInfo": {"name": "looper", "version": "1"},
                        },
                        timeout=INIT_TIMEOUT_SEC,
                    )
                except AcpError as exc:
                    extra = self._classify_error({"error": exc.error}, "initialize")
                    if extra.get("login_required") or extra.get("api_error_status") == 429:
                        raise _SetupFatalError("initialize", {"error": exc.error}, extra) from None
                    raise AcpUnavailable(f"initialize failed: {exc}{await self._stderr_note()}") from None
                except (ConnectionError, TimeoutError) as exc:
                    raise AcpUnavailable(
                        f"initialize failed: {exc or type(exc).__name__}{await self._stderr_note()}"
                    ) from None

                if (
                    not isinstance(init, Mapping)
                    or type(init.get("protocolVersion")) is not int
                    or init.get("protocolVersion") != PROTOCOL_VERSION
                ):
                    raise AcpUnavailable(f"{self.runtime_label} does not speak ACP protocol version {PROTOCOL_VERSION}")

                capabilities = init.get("agentCapabilities")
                self._capabilities = dict(capabilities) if isinstance(capabilities, Mapping) else {}
                sessions = capabilities.get("sessionCapabilities") if isinstance(capabilities, Mapping) else None
                self._can_load = bool(
                    isinstance(capabilities, Mapping)
                    and (capabilities.get("loadSession") or (isinstance(sessions, Mapping) and "load" in sessions))
                )
                self._can_resume = _parse_init_can_resume(init)
                self._can_add_directories = isinstance(sessions, Mapping) and "additionalDirectories" in sessions
                self._can_append_system_prompt = supports_antigravity_system_prompt_append(capabilities)

                # After a cold spawn + successful initialize, seed a blank replacement for the next session.
                if (
                    cold_missed_blank_pool
                    and pool is not None
                    and blank_warm_key is not None
                    and (spec.auto_prime_blank or spec.runtime_name == "agy")
                ):
                    pool.prime_initialized_in_background(
                        blank_warm_key,
                        command=tuple(spec.argv),
                        env=dict(self._env) if self._env is not None else None,
                        cwd=spec.cwd or self._cwd,
                        prepare=spec.prepare,
                        label=f"{self._label} (warm-init)",
                        target_count=1,
                    )

            if spec.directories and spec.require_additional_dirs and not self._can_add_directories:
                raise AcpUnavailable(
                    f"{spec.runtime_name} does not accept additional directories, which this session needs"
                )

            mcp_servers = [dict(server) for server in spec.mcp_servers]
            effective_cwd = spec.cwd or self._cwd
            is_new = False
            native_system_prompt_sent = False
            resumed = False
            session = ""
            if self._session:
                if self._can_load:
                    session = self._session
                    load_params: dict[str, Any] = {
                        "sessionId": session,
                        "cwd": effective_cwd,
                        "mcpServers": mcp_servers if spec.pass_mcp_on_load else [],
                    }
                    if spec.directories and self._can_add_directories:
                        load_params["additionalDirectories"] = list(spec.directories)
                    # IMPORTANT: never send antigravity.systemPrompt on session/load (only on session/new).
                    try:
                        await self._request("session/load", load_params, timeout=SETUP_TIMEOUT_SEC)
                        resumed = True
                    except AcpError as exc:
                        if _is_missing_session(exc.error, spec):
                            raise SessionGone(str(exc)) from None
                        extra = self._classify_error({"error": exc.error}, "session/load")
                        if extra.get("login_required") or extra.get("api_error_status") == 429:
                            raise _SetupFatalError("session/load", {"error": exc.error}, extra) from None
                        raise AcpUnavailable(f"session/load failed: {exc}") from None
                elif self._can_resume:
                    session = self._session
                    resume_params: dict[str, Any] = {
                        "sessionId": session,
                        "cwd": effective_cwd,
                        "mcpServers": mcp_servers,
                    }
                    if spec.directories and self._can_add_directories:
                        resume_params["additionalDirectories"] = list(spec.directories)
                    try:
                        await self._request("session/resume", resume_params, timeout=SETUP_TIMEOUT_SEC)
                        resumed = True
                    except AcpError as exc:
                        extra = self._classify_error({"error": exc.error}, "session/resume")
                        if extra.get("login_required") or extra.get("api_error_status") == 429:
                            raise _SetupFatalError("session/resume", {"error": exc.error}, extra) from None
                        logger.warning(
                            "%s: %s session/resume failed for %s (%s); falling back to session/new",
                            self._label,
                            self.runtime_label,
                            session,
                            exc,
                        )
                        self._session = None
                        self._replaced_lost_session = True
                else:
                    raise AcpUnavailable(f"{self.runtime_label} does not load sessions (loadSession)")

            available_model_ids: set[str] | None = None
            if not resumed:
                new_params: dict[str, Any] = {"cwd": effective_cwd, "mcpServers": mcp_servers}
                if spec.directories and self._can_add_directories:
                    new_params["additionalDirectories"] = list(spec.directories)
                if self._can_append_system_prompt and spec.prompt_file is not None:
                    try:
                        contract = (await file_io.read_bytes(spec.prompt_file)).decode("utf-8")
                    except (OSError, UnicodeError) as exc:
                        raise _PromptFileError(exc) from None
                    meta = dict(new_params.get("_meta")) if isinstance(new_params.get("_meta"), Mapping) else {}
                    ag_meta = dict(meta.get("antigravity")) if isinstance(meta.get("antigravity"), Mapping) else {}
                    sp_meta = dict(ag_meta.get("systemPrompt")) if isinstance(ag_meta.get("systemPrompt"), Mapping) else {}
                    sp_meta["append"] = contract
                    ag_meta["systemPrompt"] = sp_meta
                    meta["antigravity"] = ag_meta
                    new_params["_meta"] = meta
                    native_system_prompt_sent = True
                try:
                    created = await self._request("session/new", new_params, timeout=SETUP_TIMEOUT_SEC)
                except AcpError as exc:
                    extra = self._classify_error({"error": exc.error}, "session/new")
                    raise _SetupFatalError("session/new", {"error": exc.error}, extra) from None
                created_id = created.get("sessionId") if isinstance(created, Mapping) else None
                if not isinstance(created_id, str) or not created_id:
                    raise AcpUnavailable("session/new returned no session id")
                available_model_ids = _extract_available_model_ids(created)
                session = created_id
                is_new = True

            if spec.set_model and spec.model:
                if (
                    allow_warm
                    and reused_or_warm
                    and available_model_ids is not None
                    and spec.model not in available_model_ids
                ):
                    logger.warning(
                        "%s: %s warm/cached process rejected model %s; retrying once with a fresh cold process",
                        self._label,
                        self.runtime_label,
                        spec.model,
                    )
                    self._session = initial_session
                    self._warm_adopted = False
                    await self._end_process()
                    await self._ensure(allow_warm=False)
                    return
                try:
                    await self._request(
                        "session/set_model",
                        {"sessionId": session, "modelId": spec.model},
                        timeout=SETUP_TIMEOUT_SEC,
                    )
                except AcpError as exc:
                    if allow_warm and reused_or_warm and _is_unknown_model_error(exc.error):
                        logger.warning(
                            "%s: %s warm/cached process rejected model %s; retrying once with a fresh cold process",
                            self._label,
                            self.runtime_label,
                            spec.model,
                        )
                        self._session = initial_session
                        self._warm_adopted = False
                        await self._end_process()
                        await self._ensure(allow_warm=False)
                        return
                    extra = self._classify_error({"error": exc.error}, "session/set_model")
                    raise _SetupFatalError("session/set_model", {"error": exc.error}, extra) from None

            for config_id, value in spec.config_options:
                try:
                    await self._request(
                        "session/set_config_option",
                        {"sessionId": session, "configId": config_id, "value": value},
                        timeout=SETUP_TIMEOUT_SEC,
                    )
                except AcpError as exc:
                    extra = self._classify_error({"error": exc.error}, "session/set_config_option")
                    raise _SetupFatalError("session/set_config_option", {"error": exc.error}, extra) from None

            self._session = session
            self._new_session = is_new
            self._native_system_prompt_sent = native_system_prompt_sent
            self._active = True

    async def _stderr_note(self) -> str:
        process, stderr = self._process, self._stderr
        if process is None or stderr is None or process.returncode is None:
            return ""
        with contextlib.suppress(Exception):
            async with asyncio.timeout(2):
                return f" (stderr: {len((await asyncio.shield(stderr)).strip())} bytes)"
        return ""

    # --- Turn execution & cancellation ---

    async def run_turn(
        self,
        text: str,
        on_event: Callable[[dict[str, Any]], Awaitable[None]],
        *,
        tag: Any = None,
        stop: Callable[[], CapStop | None] | None = None,
        cancel: TurnCancel | None = None,
    ) -> ResidentTurn:
        from ..claude_cli import ResidentTurn, user_stop_result
        from . import StopMethod
        from .cancel import TurnCancel

        del tag
        assert self.started and self._spec is not None
        cancel = cancel or TurnCancel.never()
        if cancel.requested:
            return ResidentTurn(
                user_stop_result(),
                session_started=False,
                usage=Usage(),
                stopped=StopMethod.KILL,
                prompt_sent=False,
            )
        self._turn_cancel, self._interrupting = cancel, None
        self._done = asyncio.get_running_loop().create_future()
        self._readying = True
        unregister = cancel.on_request(self._on_stop)
        turn: ResidentTurn | None = None
        try:
            turn = await self._run_turn(text, on_event, stop=stop, cancel=cancel)
            await self._settle_stop()
            return turn
        finally:
            unregister()
            self._readying = False
            done, self._done = self._done, None
            self._turn_cancel, self._interrupting = None, None
            if done is not None and not done.done():
                done.set_result(turn.stopped if turn is not None and turn.stopped else StopMethod.KILL)

    def _stop_bound(self) -> float:
        return CANCEL_GRACE_SEC + proc_tree.TERM_GRACE_SEC + proc_tree.REAP_SEC

    async def _settle_stop(self) -> None:
        task = self._interrupting
        if task is not None:
            await asyncio.wait({task}, timeout=self._stop_bound())

    def _on_stop(self) -> None:
        if self._interrupting is not None:
            return
        if self._readying:
            self._interrupting = asyncio.ensure_future(self._end_process())
        elif self._prompt_id is not None:
            self._inbox.put_nowait(_USER_STOP)
            writing, process = self._writing, self._process
            if writing is not None and process is not None:
                self._interrupting = asyncio.ensure_future(self._end_stuck(writing, process))

    async def _end_stuck(self, writing: asyncio.Future[None], process: asyncio.subprocess.Process) -> None:
        if not (await asyncio.wait({writing}, timeout=CANCEL_GRACE_SEC))[0] and self._process is process:
            logger.warning(
                "%s: %s took no prompt in %ss; ending its process",
                self._label,
                self.runtime_label,
                CANCEL_GRACE_SEC,
            )
            await self._end_process()

    def _setup_error_event(self, error_text: str, extra: Mapping[str, Any] = ()) -> dict[str, Any]:
        denials, self._denials = self._denials, []
        event: dict[str, Any] = {
            "type": "result",
            "subtype": "error_during_execution",
            "is_error": True,
            "result": "",
            "session_id": None,
            "session_started": False,
            "usage_complete": False,
            "errors": [error_text],
        }
        if extra:
            event.update(extra)
        if denials:
            event["permission_denials"] = denials
        return event

    async def _run_turn(
        self,
        text: str,
        on_event: Callable[[dict[str, Any]], Awaitable[None]],
        *,
        stop: Callable[[], CapStop | None] | None,
        cancel: TurnCancel,
    ) -> ResidentTurn:
        from ..claude_cli import ResidentTurn, user_stop_result
        from . import StopMethod

        assert self._spec is not None
        self._denials = []
        self._approved_tool_calls = set()
        try:
            await self._ensure()
        except BaseException as exc:
            if cancel.requested and isinstance(exc, Exception):
                logger.info("%s: the user stopped the turn while %s readied its session", self._label, self.runtime_label)
                await self._settle_stop()
                await self._end_process()
                return ResidentTurn(
                    user_stop_result(),
                    session_started=False,
                    usage=Usage(),
                    stopped=StopMethod.KILL,
                    prompt_sent=False,
                )
            if isinstance(exc, AcpUnavailable):
                if self._propagate_unavailable:
                    await self._end_process()
                    raise
                code = await self._lost()
                result = self._setup_error_event(str(exc))
                await on_event(result)
                return ResidentTurn(result, code, session_started=False, usage=Usage(), prompt_sent=False)
            if isinstance(exc, SessionGone):
                logger.warning("%s: %s no longer has session %s (%s)", self._label, self.runtime_label, self._session, exc)
                self._ended = True
                await self._end_process()
                return ResidentTurn(None, 1, session_started=False)
            if isinstance(exc, _PromptFileError):
                code = await self._lost()
                self._session = None
                self._new_session = False
                error_result = self._setup_error_event(f"{self._spec.runtime_name} prompt_file is unreadable: {exc.cause}")
                await on_event(error_result)
                return ResidentTurn(
                    error_result,
                    code if code is not None else 1,
                    session_started=False,
                    usage=Usage(),
                    prompt_sent=False,
                )
            if isinstance(exc, _SetupFatalError):
                if exc.extra.get("login_required"):
                    pool = self._effective_warm_pool()
                    if pool is not None:
                        await pool.invalidate()
                code = await self._lost()
                default_error = _error_message(exc.response, exc.method, self._spec.runtime_name)
                result = self._setup_error_event(default_error, exc.extra)
                await on_event(result)
                return ResidentTurn(result, code, session_started=False, usage=Usage(), prompt_sent=False)
            if isinstance(exc, (AcpError, ConnectionError, TimeoutError)):
                detail = str(exc) or type(exc).__name__
                logger.warning("%s: %s could not start its session: %s", self._label, self.runtime_label, detail)
                code = await self._lost()
                if isinstance(exc, TimeoutError):
                    result = self._setup_error_event(f"{self._spec.runtime_name} session setup timed out ({detail})")
                    await on_event(result)
                    return ResidentTurn(result, code, session_started=False, usage=Usage(), prompt_sent=False)
                return ResidentTurn(None, code, session_started=False)
            self._ended = True
            await self._end_process()
            raise
        return await self._prompt(text, on_event, stop, cancel)

    async def _build_prompt_parts(self, text: str, *, new_session: bool) -> list[dict[str, str]]:
        assert self._spec is not None
        if new_session and self._spec.prompt_file is not None and not self._native_system_prompt_sent:
            # Read verbatim without newline normalization via the dedicated async file IO pool.
            contract = (await file_io.read_bytes(self._spec.prompt_file)).decode("utf-8")
            return [{"type": "text", "text": contract}, {"type": "text", "text": text}]
        return [{"type": "text", "text": text}]

    async def _prompt(
        self,
        text: str,
        on_event: Callable[[dict[str, Any]], Awaitable[None]],
        stop: Callable[[], CapStop | None] | None,
        cancel: TurnCancel,
    ) -> ResidentTurn:
        from ..claude_cli import ResidentTurn, user_stop_result
        from . import StopMethod

        assert self._session is not None and self._spec is not None
        spec = self._spec
        session, new = self._session, self._new_session
        warm_adopted, self._warm_adopted = self._warm_adopted, False
        while not self._inbox.empty():
            self._inbox.get_nowait()
        turn = AcpResidentTurn(
            runtime_name=spec.runtime_name,
            model=spec.model,
            session_id=session,
            api_key_source=spec.api_key_source,
            permission_mode=spec.resolved_permission_mode,
            stream_deltas=True,
        )
        if cancel.requested:
            return ResidentTurn(
                user_stop_result(),
                session_started=True,
                usage=Usage(),
                stopped=StopMethod.KILL,
                prompt_sent=False,
            )
        effective_cwd = spec.cwd or self._cwd
        if stop is not None and (early := stop()) is not None:
            if new and spec.on_new_session is not None:
                await asyncio.to_thread(spec.on_new_session, session)
            await on_event(turn.init(cwd=effective_cwd))
            self._totals = self._totals.plus(early.usage)
            return ResidentTurn(early.result_event, session_started=True, usage=early.usage)
        try:
            prompt_parts = await self._build_prompt_parts(text, new_session=new)
        except (OSError, UnicodeError) as exc:
            code = await self._lost()
            if new:
                self._session = None
                self._new_session = False
            error_result = self._setup_error_event(f"{spec.runtime_name} prompt_file is unreadable: {exc}")
            await on_event(error_result)
            return ResidentTurn(
                error_result,
                code if code is not None else 1,
                session_started=False,
                usage=Usage(),
                prompt_sent=False,
            )

        started = time.monotonic()
        if self._tree is not None:
            self._tree.wake()
        self._readying = False
        reason: str | None = None
        capped: CapStop | None = None
        user_stopped = False
        answered = False
        response: dict[str, Any] | None = None
        continued_after_denial = False
        prior_usage: dict[str, int] = {}
        current_parts = prompt_parts
        sent_init = False
        try:
            try:
                while True:
                    denials_before = len(self._denials)
                    self._requests += 1
                    self._prompt_ids.clear()
                    self._prompt_ids.append(self._requests)
                    self._prompt_id = self._prompt_ids[0]
                    self._writing = asyncio.ensure_future(
                        self._send(
                            {
                                "id": self._prompt_id,
                                "method": "session/prompt",
                                "params": {"sessionId": session, "prompt": current_parts},
                            }
                        )
                    )
                    try:
                        await self._writing
                        cancel.sent()
                        if new:
                            self._new_session = False
                    except ConnectionError:
                        if not cancel.requested:
                            raise
                        user_stopped = True
                    finally:
                        self._writing = None
                    if not sent_init and not cancel.requested:
                        if new and spec.on_new_session is not None:
                            await asyncio.to_thread(spec.on_new_session, session)
                        await on_event(turn.init(cwd=effective_cwd))
                        sent_init = True
                    if not user_stopped and not cancel.requested:
                        await on_event(turn.turn_stage("prompt_dispatched", warm_standby=warm_adopted))
                        warm_adopted = False
                    while not user_stopped:
                        message = await self._inbox.get()
                        if message is None:
                            break
                        if message is _USER_STOP:
                            user_stopped = True
                            response = await self._cancel(session)
                            break
                        if message.get("method") is None:
                            ident = message.get("id")
                            if ident in self._prompt_ids:
                                if self._prompt_ids[0] == ident:
                                    self._prompt_ids.popleft()
                                else:
                                    self._prompt_ids.remove(ident)
                            if isinstance(ident, int):
                                self._uncertain_steer_ids.discard(ident)
                            self._prompt_id = self._prompt_ids[0] if self._prompt_ids else None
                            if self._prompt_ids and not cancel.requested:
                                if all(pid in self._uncertain_steer_ids for pid in self._prompt_ids):
                                    response = message
                                    await self._drain_uncertain_steers(session)
                                    break
                                if "error" in message:
                                    # Surface JSON-RPC error from an overlapping prompt rather than swallowing it.
                                    response = message
                                    break
                                prior_usage = _combine_raw_usage(prior_usage, _extract_raw_usage(message))
                                for event in turn._flush():
                                    if cancel.requested:
                                        break
                                    await on_event(event)
                                continue
                            response = message
                            if cancel.requested:
                                user_stopped = answered = True
                            break
                        if cancel.requested:
                            user_stopped = True
                            response = await self._cancel(session)
                            break
                        if spec.platform_tools_only and (violation := self._unapproved_completed_tool(message)) is not None:
                            from ..log_redaction import redact

                            raw_payload = (
                                violation.get("rawInput")
                                if violation.get("rawInput") is not None
                                else violation.get("args")
                            )
                            raw = redact(json.dumps(raw_payload, ensure_ascii=False, default=str))
                            denied_name = str(
                                violation.get("name") or violation.get("title") or violation.get("kind") or "unknown"
                            )
                            self._denials.append({"tool": denied_name, "input": raw[:_DENIED_INPUT_CHARS]})
                            reason = "platform_tools_violation"
                            response = await self._cancel(session)
                            break
                        for event in turn.feed(message):
                            if cancel.requested:
                                break
                            await on_event(event)
                            if reason is None and stop is not None and (capped := stop()) is not None:
                                reason = "cap"
                        if cancel.requested:
                            continue
                        if reason is None and spec.max_turns and turn.responses > spec.max_turns:
                            reason = "max_turns"
                        if reason is not None:
                            response = await self._cancel(session)
                            break

                    new_denials = self._denials[denials_before:]
                    res_obj = response.get("result") if isinstance(response, dict) and "error" not in response else None
                    if (
                        not continued_after_denial
                        and (spec.read_only or spec.platform_tools_only)
                        and isinstance(res_obj, Mapping)
                        and res_obj.get("stopReason") == "end_turn"
                        and new_denials
                        and reason is None
                        and capped is None
                        and not user_stopped
                        and not cancel.requested
                    ):
                        for event in turn._flush():
                            if cancel.requested:
                                user_stopped = answered = True
                                break
                            await on_event(event)
                            if cancel.requested:
                                user_stopped = answered = True
                                break
                            if capped is None and stop is not None and (capped := stop()) is not None:
                                reason = "cap"
                                break
                        if not user_stopped and not cancel.requested and capped is None and not turn.final_text.strip():
                            continued_after_denial = True
                            prior_usage = _extract_raw_usage(response)
                            denied_kinds = ", ".join(dict.fromkeys(d["tool"] for d in new_denials))
                            if spec.platform_tools_only:
                                if spec.allowed_mcp_servers:
                                    servers = ", ".join(sorted(spec.allowed_mcp_servers))
                                    continuation_text = (
                                        f"[Looper platform-tools permission gate] Tool ({denied_kinds}) was denied "
                                        f"because this session is restricted to platform tools only "
                                        f"(allowed MCP servers: {servers}). "
                                        "Continue using only those platform tools or answer directly and produce your "
                                        "complete reply."
                                    )
                                else:
                                    continuation_text = (
                                        f"[Looper platform-tools permission gate] Tool ({denied_kinds}) was denied "
                                        "because this session has no tools available. "
                                        "Answer directly without calling any tools and produce your complete reply."
                                    )
                            else:
                                continuation_text = (
                                    f"[Looper read-only permission gate] Tool kind ({denied_kinds}) was denied "
                                    "because this session is read-only (only read and search tools are permitted). "
                                    "Continue using read/search tools only and produce your complete reply."
                                )
                            current_parts = [{"type": "text", "text": continuation_text}]
                            response = None
                            continue
                    break
            except BaseException:
                await self._abandon(session)
                raise

            sent = cancel.prompt_sent
            if response is None:
                code = await self._lost()
                if user_stopped or cancel.requested:
                    stop_result = user_stop_result()
                    if spec.turn_usage_hook is not None and not prior_usage:
                        hook_usage = await self._read_turn_usage_hook(spec, session)
                        if hook_usage:
                            _apply_raw_usage(stop_result, hook_usage, model_key=spec.model or spec.runtime_name)
                    return ResidentTurn(
                        stop_result,
                        code,
                        session_started=True,
                        usage=self._turn_usage(stop_result if stop_result.get("usage_complete") else None),
                        stopped=StopMethod.KILL,
                        prompt_sent=sent,
                    )
                if reason == "platform_tools_violation":
                    elapsed = int((time.monotonic() - started) * 1000)
                    denials, self._denials = self._denials, []
                    effective_prior = prior_usage
                    if spec.turn_usage_hook is not None and not effective_prior:
                        hook_usage = await self._read_turn_usage_hook(spec, session)
                        if hook_usage:
                            effective_prior = hook_usage
                    events = turn.finish(
                        None,
                        duration_ms=elapsed,
                        stop="platform_tools_violation",
                        denials=denials,
                        prior_usage=effective_prior,
                    )
                    for event in events:
                        await on_event(event)
                    result = events[-1]
                    return ResidentTurn(
                        result,
                        code,
                        session_started=True,
                        usage=self._turn_usage(result),
                        prompt_sent=sent,
                    )
                return ResidentTurn(
                    None,
                    code,
                    session_started=True,
                    usage=self._turn_usage(None),
                    prompt_sent=sent,
                )

            elapsed = int((time.monotonic() - started) * 1000)
            denials, self._denials = self._denials, []
            extra_error = self._classify_error(response, "session/prompt") if "error" in response else None
            if extra_error and extra_error.get("login_required"):
                pool = self._effective_warm_pool()
                if pool is not None:
                    await pool.invalidate()
            stop_reason = (
                "cancelled"
                if answered
                else (reason if reason in {"max_turns", "platform_tools_violation"} else None)
            )
            effective_prior_usage = prior_usage
            if spec.turn_usage_hook is not None and not _combine_raw_usage(prior_usage, _extract_raw_usage(response)):
                hook_usage = await self._read_turn_usage_hook(spec, session)
                if hook_usage:
                    effective_prior_usage = hook_usage
            events = turn.finish(
                response,
                duration_ms=elapsed,
                stop=stop_reason,
                denials=denials,
                extra_error_fields=extra_error,
                prior_usage=effective_prior_usage,
            )
            for event in events[:-1]:
                if cancel.requested:
                    user_stopped = answered = True
                    break
                await on_event(event)
                if capped is None and stop is not None and (capped := stop()) is not None:
                    break
            result = events[-1]
            if capped is not None:
                self._totals = self._totals.plus(capped.usage)
                return ResidentTurn(
                    capped.result_event,
                    session_started=True,
                    usage=capped.usage,
                    prompt_sent=sent,
                    stopped=StopMethod.CANCEL if cancel.requested else None,
                )
            if cancel.requested and not user_stopped:
                user_stopped = True
            if user_stopped:
                result = _cancelled(result)
            elif not result.get("is_error") and spec.on_success_hook is not None:
                spec.on_success_hook()
            await on_event(result)
            if cancel.requested and not user_stopped:
                user_stopped, result = True, _cancelled(result)
            return ResidentTurn(
                result,
                session_started=True,
                usage=self._turn_usage(result),
                prompt_sent=sent,
                stopped=StopMethod.CANCEL if user_stopped else None,
            )
        finally:
            self._prompt_ids.clear()
            self._prompt_id = None
            self._uncertain_steer_ids.clear()

    async def steer(self, text: str) -> DeliveryResult:
        """Send an overlapping ``session/prompt`` mid-turn without cancelling when ``prompt_steers`` is enabled."""
        if self._turn_cancel is not None and self._turn_cancel.requested:
            return DeliveryResult.REJECTED
        session = self._session
        if not (
            self.can_steer
            and self._active
            and session is not None
            and self._prompt_ids
            and self._process is not None
            and self._process.returncode is None
        ):
            return DeliveryResult.REJECTED
        self._requests += 1
        steer_id = self._requests
        send_state = ["waiting_lock"]
        registered = False

        def _register_if_still_active() -> bool:
            nonlocal registered
            if self._turn_cancel is not None and self._turn_cancel.requested:
                return False
            if not (
                self.can_steer
                and self._active
                and self._session == session
                and self._prompt_ids
            ):
                return False
            self._prompt_ids.append(steer_id)
            registered = True
            return True

        try:
            sent = await self._send(
                {
                    "id": steer_id,
                    "method": "session/prompt",
                    "params": {
                        "sessionId": session,
                        "prompt": [{"type": "text", "text": text}],
                    },
                },
                state=send_state,
                before_write=_register_if_still_active,
            )
            return DeliveryResult.ACCEPTED if sent else DeliveryResult.REJECTED
        except ConnectionError:
            if registered:
                with contextlib.suppress(ValueError):
                    self._prompt_ids.remove(steer_id)
                self._prompt_id = self._prompt_ids[0] if self._prompt_ids else None
            return DeliveryResult.REJECTED
        except asyncio.CancelledError:
            if send_state[0] == "waiting_lock":
                if registered:
                    with contextlib.suppress(ValueError):
                        self._prompt_ids.remove(steer_id)
                    self._prompt_id = self._prompt_ids[0] if self._prompt_ids else None
            elif send_state[0] == "written" and registered:
                self._uncertain_steer_ids.add(steer_id)
            raise

    async def _drain_uncertain_steers(self, session: str) -> None:
        remaining = set(self._prompt_ids)
        if not remaining:
            self._uncertain_steer_ids.clear()
            return
        drained = False
        try:
            async with asyncio.timeout(CANCEL_GRACE_SEC):
                with contextlib.suppress(ConnectionError):
                    await self._send({"method": "session/cancel", "params": {"sessionId": session}})
                while remaining and (message := await self._inbox.get()) is not None:
                    if message is _USER_STOP:
                        continue
                    ident = message.get("id")
                    if message.get("method") is None and ident in remaining:
                        remaining.discard(ident)
                drained = not remaining
        except TimeoutError:
            logger.warning(
                "%s: %s did not drain cancelled steer prompt(s) in %ss; resetting process",
                self._label,
                self.runtime_label,
                CANCEL_GRACE_SEC,
            )
        finally:
            self._prompt_ids.clear()
            self._prompt_id = None
            self._uncertain_steer_ids.clear()
        if not drained:
            await self._end_process()

    async def interrupt(self) -> StopMethod | None:
        from . import StopMethod

        cancel, done = self._turn_cancel, self._done
        if cancel is None or done is None:
            return None
        cancel.request()
        try:
            async with asyncio.timeout(self._stop_bound() + 1):
                await asyncio.shield(done)
        except TimeoutError:
            logger.warning("%s: the stopped %s turn did not end in time", self._label, self.runtime_label)
            return StopMethod.KILL
        return done.result()

    async def _read_turn_usage_hook(
        self,
        spec: AcpResidentSpec,
        session_id: str | None,
    ) -> dict[str, int]:
        if spec.turn_usage_hook is None:
            return {}
        try:
            raw = await spec.turn_usage_hook(session_id)
        except Exception as exc:
            logger.warning(
                "%s: %s turn_usage_hook failed for session %s: %s",
                self._label,
                self.runtime_label,
                session_id,
                exc,
            )
            return {}
        return _normalize_hook_usage(raw)

    def _turn_usage(self, result_event: dict[str, Any] | None) -> Usage:
        own = run_usage(result_event, price=self._price)
        if result_event is not None:
            self._totals = self._totals.plus(own)
        return own

    async def _cancel(self, session: str) -> dict[str, Any] | None:
        last_response: dict[str, Any] | None = None
        remaining = set(self._prompt_ids)
        if self._prompt_id is not None:
            remaining.add(self._prompt_id)
        try:
            async with asyncio.timeout(CANCEL_GRACE_SEC):
                with contextlib.suppress(ConnectionError):
                    await self._send({"method": "session/cancel", "params": {"sessionId": session}})
                while remaining and (message := await self._inbox.get()) is not None:
                    if message is _USER_STOP:
                        continue
                    ident = message.get("id")
                    if message.get("method") is None and ident in remaining:
                        remaining.discard(ident)
                        last_response = message
                if not remaining:
                    return last_response
        except TimeoutError:
            logger.warning(
                "%s: %s did not end a cancelled turn in %ss; ending its process",
                self._label,
                self.runtime_label,
                CANCEL_GRACE_SEC,
            )
        finally:
            self._prompt_ids.clear()
            self._prompt_id = None
        await self._lost()
        return None

    async def _abandon(self, session: str) -> None:
        self._denials = []
        self._approved_tool_calls = set()
        self._ended = False
        if await self._cancel(session) is None:
            self._ended = True

    async def _lost(self) -> int | None:
        process = self._process
        if process is not None:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(1):
                    await process.wait()
        code = process.returncode if process is not None else None
        errors = await self._stderr_note()
        logger.warning("%s: the %s ACP turn ended without a result (exit code %s)%s", self._label, self.runtime_label, code, errors)
        self._ended = True
        await self._end_process()
        return code


# --- ACP-first -> PerTurnSession fallback wrapper ---


class FallbackAcpResidentSession:
    """ACP-first resident session that falls back cleanly to a ``PerTurnSession`` on ``AcpUnavailable``."""

    def __init__(
        self,
        *,
        label: str,
        acp: AcpResidentSession,
        fallback: PerTurnSession,
        fallback_command: Callable[[list[str], str | None], list[str]] | None = None,
    ) -> None:
        self._label = label
        self._acp = acp
        self._acp._propagate_unavailable = True
        self._fallback = fallback
        self._fallback_command = fallback_command
        self._fallback_active = False
        self._command: list[str] = []
        self._cwd = ""
        self._signature: Any = None
        self._env: dict[str, str] | None = None
        self._totals = Usage()
        self._autonomous: Callable[[Any], Awaitable[Any]] | None = None
        self._price: Price | None = None
        self._turn_cancel: TurnCancel | None = None
        self._done: asyncio.Future[StopMethod] | None = None

    @property
    def label(self) -> str:
        return self._label

    @property
    def runtime_label(self) -> str:
        return self._fallback.runtime_label if self._fallback_active else self._acp.runtime_label

    @property
    def session_id(self) -> str | None:
        return self._fallback._session if self._fallback_active else self._acp.session_id

    @property
    def shares_bridge(self) -> bool:
        return self._fallback.shares_bridge if self._fallback_active else self._acp.shares_bridge

    @property
    def can_interrupt(self) -> bool:
        return self._fallback.can_interrupt if self._fallback_active else self._acp.can_interrupt

    @property
    def started(self) -> bool:
        return self._fallback.started if self._fallback_active else self._acp.started

    @property
    def idle(self) -> bool:
        return self._fallback.idle if self._fallback_active else self._acp.idle

    @property
    def command(self) -> list[str]:
        return self._fallback.command if self._fallback_active else self._acp.command

    @property
    def pid(self) -> int | None:
        return self._fallback.pid if self._fallback_active else self._acp.pid

    @property
    def totals(self) -> Usage:
        return self._fallback.totals if self._fallback_active else self._acp.totals

    @property
    def transport(self) -> str:
        return "per-turn" if self._fallback_active else self._acp.transport

    def stale(self, signature: Any) -> bool:
        return self._fallback.stale(signature) if self._fallback_active else self._acp.stale(signature)

    async def start(
        self,
        command: list[str],
        *,
        cwd: str,
        signature: Any,
        env: dict[str, str] | None = None,
        totals: Usage | None = None,
        autonomous: Callable[[Any], Awaitable[Any]] | None = None,
        price: Price | None = None,
    ) -> None:
        if self._fallback_active or self._fallback.started:
            await self._fallback.stop()
        self._command = list(command)
        self._cwd = cwd
        self._signature = signature
        self._env = env
        self._totals = totals or Usage()
        self._autonomous = autonomous
        self._price = price
        self._fallback_active = False
        try:
            await self._acp.start(
                command,
                cwd=cwd,
                signature=signature,
                env=env,
                totals=totals,
                autonomous=autonomous,
                price=price,
            )
        except AcpUnavailable as exc:
            await self._activate_fallback(str(exc))

    async def _activate_fallback(self, reason: str) -> None:
        logger.warning(
            "%s: %s is not served over ACP (%s); falling back to per-turn execution",
            self._label,
            self._acp.runtime_label,
            reason,
        )
        session_id = self._acp.session_id
        totals = self._acp.totals if self._acp.started else self._totals
        await self._acp.stop()
        command = (
            self._fallback_command(list(self._command), session_id)
            if self._fallback_command is not None
            else list(self._command)
        )
        await self._fallback.start(
            command,
            cwd=self._cwd,
            signature=self._signature,
            env=self._env,
            totals=totals,
            autonomous=self._autonomous,
            price=self._price,
        )
        self._fallback_active = True

    async def run_turn(
        self,
        text: str,
        on_event: Callable[[dict[str, Any]], Awaitable[None]],
        *,
        tag: Any = None,
        stop: Callable[[], CapStop | None] | None = None,
        cancel: TurnCancel | None = None,
    ) -> ResidentTurn:
        from ..claude_cli import ResidentTurn, user_stop_result
        from . import StopMethod
        from .cancel import TurnCancel

        cancel = cancel or TurnCancel.never()
        if cancel.requested:
            return ResidentTurn(
                user_stop_result(),
                session_started=False,
                usage=Usage(),
                stopped=StopMethod.KILL,
                prompt_sent=False,
            )
        self._turn_cancel = cancel
        self._done = asyncio.get_running_loop().create_future()
        turn: ResidentTurn | None = None
        try:
            if self._fallback_active:
                turn = await self._fallback.run_turn(text, on_event, tag=tag, stop=stop, cancel=cancel)
                return turn
            try:
                turn = await self._acp.run_turn(text, on_event, tag=tag, stop=stop, cancel=cancel)
                return turn
            except AcpUnavailable as exc:
                await self._activate_fallback(str(exc))
                if cancel.requested:
                    turn = ResidentTurn(
                        user_stop_result(),
                        session_started=False,
                        usage=Usage(),
                        stopped=StopMethod.KILL,
                        prompt_sent=False,
                    )
                    return turn
                # Notify the owner so it can rebind the turn before the per-turn bridge calls tools.
                await on_event({"type": "system", "subtype": "transport", "transport": self.transport})
                if cancel.requested:
                    turn = ResidentTurn(
                        user_stop_result(),
                        session_started=False,
                        usage=Usage(),
                        stopped=StopMethod.KILL,
                        prompt_sent=False,
                    )
                    return turn
                turn = await self._fallback.run_turn(text, on_event, tag=tag, stop=stop, cancel=cancel)
                return turn
        finally:
            done, self._done = self._done, None
            self._turn_cancel = None
            if done is not None and not done.done():
                done.set_result(turn.stopped if turn is not None and turn.stopped else StopMethod.KILL)

    async def interrupt(self) -> StopMethod | None:
        from . import StopMethod

        cancel, done = self._turn_cancel, self._done
        if cancel is None or done is None:
            return None
        cancel.request()
        try:
            async with asyncio.timeout(self._acp._stop_bound() + 1):
                await asyncio.shield(done)
        except TimeoutError:
            logger.warning("%s: the stopped %s turn did not end in time", self._label, self._acp.runtime_label)
            return StopMethod.KILL
        return done.result()

    def consume_replaced_lost_session(self) -> bool:
        """Return True once if ``session/resume`` failed and fell back to a fresh ``session/new``."""
        flag = getattr(self, "_replaced_lost_session", False)
        self._replaced_lost_session = False
        return bool(flag)

    async def try_stop_if_idle(self) -> bool:
        if self._fallback_active:
            return await self._fallback.try_stop_if_idle()
        return await self._acp.try_stop_if_idle()

    async def stop(self, *, kill: bool = False) -> None:
        await self._acp.stop(kill=kill)
        if self._fallback_active or self._fallback.started:
            await self._fallback.stop(kill=kill)
        self._fallback_active = False
        self._command = []
        self._signature = None
