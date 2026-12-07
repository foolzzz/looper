"""Read why a container's first-start install left Claude Code or agy unavailable.

``docker/install_agent_clis.py`` writes ``/var/lib/looper-agent-clis/state.json``
on the persistent volume. When that file is absent, nothing here is appended
and the existing missing-runtime messages stay as they are.

Test seam (not operator configuration): ``LOOPER_AGENT_CLI_STATE`` overrides
the state file path.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

DEFAULT_STATE = Path("/var/lib/looper-agent-clis/state.json")

_TYPES = {
    "claude-code": "claude-code",
    "claude": "claude-code",
    "agy": "agy",
}


def state_path() -> Path:
    override = os.environ.get("LOOPER_AGENT_CLI_STATE", "").strip()
    return Path(override) if override else DEFAULT_STATE


def _record(runtime_type: str) -> dict | None:
    key = _TYPES.get(runtime_type)
    if key is None:
        return None
    try:
        document = json.loads(state_path().read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    tools = document.get("tools") if isinstance(document, dict) else None
    record = tools.get(key) if isinstance(tools, dict) else None
    return record if isinstance(record, dict) else None


def install_problem(runtime_type: str) -> str | None:
    """The install state's reason when this CLI was skipped or failed, else None."""
    record = _record(runtime_type)
    if record is None or record.get("status") in (None, "installed"):
        return None
    reason = record.get("reason")
    if isinstance(reason, str) and reason.strip():
        return reason.strip()
    status = record.get("status")
    return str(status) if status else None


def manual_command(runtime_type: str) -> str | None:
    record = _record(runtime_type)
    if record is None:
        return None
    command = record.get("manual_command")
    if isinstance(command, str) and command.strip():
        return command.strip()
    return None


def unavailable_text(runtime_type: str) -> str | None:
    """Reason plus the manual install command, when the state file has a problem."""
    problem = install_problem(runtime_type)
    if not problem:
        return None
    command = manual_command(runtime_type)
    if command:
        return f"{problem}. Install manually: {command}"
    return problem


def annotate_missing(runtime_type: str, message: str) -> str:
    """Append the install problem, leaving ``message`` unchanged when there is none."""
    extra = unavailable_text(runtime_type)
    if not extra:
        return message
    return f"{message}: {extra}"
