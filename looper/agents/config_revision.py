"""Process-wide monotonic revision counter for Manager-visible configuration state.

Bump on any mutation that can change Manager prompts, Agent Profiles, model uses/modes,
providers/models, skills/catalog items, workflows, system settings, or outbound review
settings. Hot turns compare ``current()`` against their cached prepared snapshot to
skip redundant config DB reads and disk scans when nothing has changed.
"""

from __future__ import annotations

import threading

_lock = threading.Lock()
_revision: int = 1
_last_reason: str = "init"


def current() -> int:
    """Return the current monotonic configuration revision."""
    return _revision


def last_reason() -> str:
    """Return the reason string from the most recent ``bump``."""
    return _last_reason


def bump(reason: str = "") -> int:
    """Increment and return the monotonic configuration revision."""
    global _revision, _last_reason
    with _lock:
        _revision += 1
        if reason:
            _last_reason = reason
        return _revision
