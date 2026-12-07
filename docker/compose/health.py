"""Authenticated readiness check for the installed service."""

import json
import math
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener

from looper.agents.probe import TICK_STALE_SECONDS


def ready(*, require_gate=True):
    token = Path("/var/lib/looper/operator-token").read_text().strip()
    request = Request(
        "http://127.0.0.1:8767/api/v1/system/health",
        data=b"{}",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    with build_opener(ProxyHandler({})).open(request, timeout=3) as response:
        health = json.load(response)
    if health["status"] != "ok":
        return False
    result = health["result"]
    gate = result.get("outbound_startup_gate", {})
    scheduler = result["scheduler"]
    age = scheduler["last_ok_tick_age_seconds"]
    return (
        result["status"] == "ok"
        and (not require_gate or (gate.get("open") is True and gate.get("fallback_count") == 0))
        and scheduler["running"] is True
        and type(age) in (int, float)
        and math.isfinite(age)
        and 0 <= age <= TICK_STALE_SECONDS
    )


def check(*, require_gate=True):
    try:
        healthy = ready(require_gate=require_gate)
    except (OSError, ValueError, TypeError, KeyError):
        healthy = False
    raise SystemExit(0 if healthy else 1)


if __name__ == "__main__":
    check()
