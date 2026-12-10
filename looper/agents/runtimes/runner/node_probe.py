"""Probe the local Node.js runtime once and share the result across concurrent runner enables."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import re
import shutil
import subprocess
from typing import Any

_NODE_VERSION = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")


@dataclass(frozen=True)
class NodeProbe:
    """Result of locating ``node`` on PATH and checking its version."""

    path: str | None
    ok: bool = False
    raw_version: str = ""
    too_old: bool = False
    unsupported_23: bool = False
    timed_out: bool = False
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
        return NodeProbe(path=None)
    try:
        result = execute([node, "--version"], capture_output=True, text=True, timeout=2, check=True)
    except subprocess.TimeoutExpired:
        return NodeProbe(path=node, timed_out=True)
    except (OSError, subprocess.SubprocessError) as exc:
        return NodeProbe(path=node, error=str(exc))
    raw = (result.stdout or "").strip()
    match = _NODE_VERSION.fullmatch(raw)
    if match is None or tuple(map(int, match.groups())) < (22, 19, 0):
        return NodeProbe(path=node, raw_version=raw, too_old=True)
    if (23, 0, 0) <= tuple(map(int, match.groups())) < (23, 6, 0):
        return NodeProbe(path=node, raw_version=raw, unsupported_23=True)
    return NodeProbe(path=node, ok=True, raw_version=raw)


async def probe_node_async(
    *,
    which: Callable[[str], str | None] | None = None,
    run: Callable[..., Any] | None = None,
) -> NodeProbe:
    """Run ``probe_node`` off the asyncio event loop."""
    return await asyncio.to_thread(probe_node, which=which, run=run)
