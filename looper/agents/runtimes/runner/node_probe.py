"""Probe the local Node.js runtime once and share the result across concurrent runner enables."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
import re
import shutil
import subprocess
from typing import Any

_NODE_VERSION = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")


class NodeProbeStatus(StrEnum):
    """Typed outcome of probing ``node`` on PATH and checking its version."""

    OK = "ok"
    MISSING = "missing"
    TOO_OLD = "too_old"
    UNSUPPORTED_23 = "unsupported_23"
    TIMED_OUT = "timed_out"
    ERROR = "error"


@dataclass(frozen=True)
class NodeProbe:
    """Result of locating ``node`` on PATH and checking its version."""

    status: NodeProbeStatus
    path: str | None = None
    raw_version: str = ""
    error: str | None = None


def probe_node(
    *,
    which: Callable[[str], str | None] | None = None,
    run: Callable[..., Any] | None = None,
) -> NodeProbe:
    """Locate ``node`` on PATH and verify it is 22.19+ (excluding 23.0–23.5)."""
    resolve = shutil.which if which is None else which
    execute = subprocess.run if run is None else run
    node = resolve("node")
    if not node:
        return NodeProbe(status=NodeProbeStatus.MISSING)
    try:
        result = execute([node, "--version"], capture_output=True, text=True, timeout=2, check=True)
    except subprocess.TimeoutExpired:
        return NodeProbe(status=NodeProbeStatus.TIMED_OUT, path=node)
    except (OSError, subprocess.SubprocessError) as exc:
        return NodeProbe(status=NodeProbeStatus.ERROR, path=node, error=str(exc))
    raw = (result.stdout or "").strip()
    match = _NODE_VERSION.fullmatch(raw)
    if match is None or tuple(map(int, match.groups())) < (22, 19, 0):
        return NodeProbe(status=NodeProbeStatus.TOO_OLD, path=node, raw_version=raw)
    if (23, 0, 0) <= tuple(map(int, match.groups())) < (23, 6, 0):
        return NodeProbe(status=NodeProbeStatus.UNSUPPORTED_23, path=node, raw_version=raw)
    return NodeProbe(status=NodeProbeStatus.OK, path=node, raw_version=raw)


async def probe_node_async(
    *,
    which: Callable[[str], str | None] | None = None,
    run: Callable[..., Any] | None = None,
) -> NodeProbe:
    """Run ``probe_node`` off the asyncio event loop."""
    return await asyncio.to_thread(probe_node, which=which, run=run)
