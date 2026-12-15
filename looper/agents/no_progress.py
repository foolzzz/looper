"""Worker no-progress loop circuit breaker.

Detects deterministic tool-use stalls during a Worker run:
1. Consecutive identical tool calls (same tool name + canonical JSON input hash).
2. Consecutive identical normalized error outputs from tool results.

Any successful file-mutation tool (``Edit``, ``Write``, ``NotebookEdit``,
``apply_patch``) resets all stall counters; a non-error shell command whose
call signature changed resets the consecutive-error counter while keeping the
call-signature streak anchored at 1 so repeated identical shell commands are
still caught.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

DEFAULT_MAX_IDENTICAL_CALLS = 8
DEFAULT_MAX_IDENTICAL_ERRORS = 10

_ERROR_HASH_MAX_CHARS = 2000
_SUMMARY_SNIPPET_CHARS = 160
_WHITESPACE_RE = re.compile(r"\s+")

FILE_MUTATION_TOOLS = frozenset({
    "edit",
    "write",
    "notebookedit",
    "apply_patch",
    "multiedit",
})

SHELL_TOOLS = frozenset({
    "bash",
    "shell",
    "exec_command",
    "run_command",
    "terminal",
})


@dataclass(frozen=True)
class NoProgressTripped:
    """Structured signal returned when a deterministic no-progress loop is detected."""

    reason: str
    signature: str
    count: int
    summary: str

    def to_metadata(self) -> dict[str, Any]:
        return {
            "reason": self.reason,
            "signature": self.signature,
            "count": self.count,
            "summary": self.summary,
        }


def canonical_json_hash(value: Any) -> str:
    """Return a stable short SHA-256 digest of ``value`` in canonical JSON form."""
    encoded = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


def tool_call_signature(tool_name: str, tool_input: Any) -> str:
    """Return the normalized signature ``<tool_name>:<canonical_input_hash>``."""
    name = (tool_name or "unknown").strip() or "unknown"
    return f"{name}:{canonical_json_hash(tool_input)}"


def normalize_error_output(output_text: str | None) -> str:
    """Normalize tool error text by collapsing whitespace and bounding length."""
    if not output_text:
        return ""
    collapsed = _WHITESPACE_RE.sub(" ", str(output_text)).strip()
    if len(collapsed) > _ERROR_HASH_MAX_CHARS:
        return collapsed[:_ERROR_HASH_MAX_CHARS]
    return collapsed


def error_output_signature(tool_name: str, output_text: str | None) -> str:
    """Return a stable hash for a normalized tool error output."""
    normalized = normalize_error_output(output_text)
    if not normalized:
        name = (tool_name or "unknown").strip().lower() or "unknown"
        payload = f"{name}:<empty_error>"
    else:
        payload = normalized
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
    return f"error:{digest}"


def extract_tool_result_text(content: Any) -> str:
    """Extract plain text from a normalized ``tool_result`` ``content`` field."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, Mapping):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
                elif item.get("content") is not None:
                    parts.append(str(item.get("content")))
            elif item is not None:
                parts.append(str(item))
        return "\n".join(parts)
    return str(content)


def _is_file_mutation_tool(tool_name: str) -> bool:
    return (tool_name or "").strip().lower() in FILE_MUTATION_TOOLS


def _is_shell_tool(tool_name: str) -> bool:
    return (tool_name or "").strip().lower() in SHELL_TOOLS


def _validate_positive_int(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer, got {value!r}")
    return value


class NoProgressDetector:
    """Track consecutive identical tool calls and identical tool errors for one Worker run."""

    def __init__(
        self,
        max_identical_calls: int = DEFAULT_MAX_IDENTICAL_CALLS,
        max_identical_errors: int = DEFAULT_MAX_IDENTICAL_ERRORS,
    ) -> None:
        self.max_identical_calls = _validate_positive_int(max_identical_calls, "max_identical_calls")
        self.max_identical_errors = _validate_positive_int(max_identical_errors, "max_identical_errors")
        self._last_call_sig: str | None = None
        self._identical_call_streak: int = 0
        self._last_call_changed: bool = False
        self._last_error_sig: str | None = None
        self._identical_error_streak: int = 0

    @property
    def identical_call_streak(self) -> int:
        return self._identical_call_streak

    @property
    def identical_error_streak(self) -> int:
        return self._identical_error_streak

    def reset(self) -> None:
        """Reset all stall counters."""
        self._last_call_sig = None
        self._identical_call_streak = 0
        self._last_call_changed = False
        self._last_error_sig = None
        self._identical_error_streak = 0

    def observe_tool_call(self, tool_name: str, tool_input: Any) -> NoProgressTripped | None:
        """Record a ``tool_use`` invocation and return ``NoProgressTripped`` if stalled."""
        name = (tool_name or "unknown").strip() or "unknown"
        sig = tool_call_signature(name, tool_input)
        if sig == self._last_call_sig:
            self._identical_call_streak += 1
            self._last_call_changed = False
        else:
            self._last_call_sig = sig
            self._identical_call_streak = 1
            self._last_call_changed = True
        if self._identical_call_streak >= self.max_identical_calls:
            return NoProgressTripped(
                reason="identical_tool_calls",
                signature=sig,
                count=self._identical_call_streak,
                summary=(
                    f"Tool {name!r} was called {self._identical_call_streak} consecutive times "
                    f"with identical input (limit {self.max_identical_calls})"
                ),
            )
        return None

    def observe_tool_result(
        self,
        tool_name: str,
        is_error: bool,
        output_text: str | None,
    ) -> NoProgressTripped | None:
        """Record a ``tool_result`` outcome and return ``NoProgressTripped`` if stalled."""
        name = (tool_name or "unknown").strip() or "unknown"
        if is_error:
            sig = error_output_signature(name, output_text)
            if sig == self._last_error_sig:
                self._identical_error_streak += 1
            else:
                self._last_error_sig = sig
                self._identical_error_streak = 1
            if self._identical_error_streak >= self.max_identical_errors:
                snippet = normalize_error_output(output_text)[:_SUMMARY_SNIPPET_CHARS]
                detail = f": {snippet}" if snippet else ""
                return NoProgressTripped(
                    reason="identical_tool_errors",
                    signature=sig,
                    count=self._identical_error_streak,
                    summary=(
                        f"Tool results repeated the same error {self._identical_error_streak} "
                        f"consecutive times (limit {self.max_identical_errors}){detail}"
                    ),
                )
            return None

        if _is_file_mutation_tool(name):
            self.reset()
        elif _is_shell_tool(name) and self._last_call_changed:
            # A shell command with a new signature succeeded: clear error stall
            # state while keeping _last_call_sig anchored at streak=1 so repeating
            # this exact shell command max_identical_calls times still trips.
            self._last_error_sig = None
            self._identical_error_streak = 0
            self._last_call_changed = False
        return None
