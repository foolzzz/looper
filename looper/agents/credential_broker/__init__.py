"""Host Credential Broker package facade.

Isolates real provider API keys and OAuth tokens on the host process while
issuing short-lived, scope-bound ``lcb_`` session tokens to child agent runs.
Default-off (``credential_broker.enabled = false``): when disabled or when no
broker route is attached to a launch, all runtimes keep byte-identical behavior.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any
import asyncio
import logging

from .leases import (
    BROKER_TOKEN_PREFIX,
    DEFAULT_LEASE_TTL_SECONDS,
    MAX_LEASE_TTL_SECONDS,
    MIN_LEASE_TTL_SECONDS,
    RUNTIME_PATH_ALLOWLIST,
    BrokerLease,
    IssuedLease,
    LeaseStore,
    LeaseVerificationError,
    generate_token,
    hash_token,
    is_broker_token,
    path_allowed_for_runtime,
)
from .server import (
    BROKER_DIR_REL,
    BROKER_META_NAME,
    BROKER_SOCK_NAME,
    HostCredentialBrokerServer,
)
from .upstream import (
    SSRFBlockedError,
    UpstreamCredential,
    UpstreamCredentialResolver,
    build_upstream_target,
    inject_upstream_auth_headers,
    strip_inbound_auth_headers,
    validate_upstream_url,
)

# Real credential environment variables that must be stripped from child
# processes whenever Credential Broker isolation is active.
SENSITIVE_PROVIDER_ENV_VARS: frozenset[str] = frozenset({
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "OPENAI_API_KEY",
    "CODEX_API_KEY",
    "CODEX_ACCESS_TOKEN",
    "LOOPER_PROVIDER_API_KEY",
    "DEEPSEEK_API_KEY",
    "XAI_API_KEY",
    "GROK_CODE_XAI_API_KEY",
    "GROK_AUTH",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "GOOGLE_APPLICATION_CREDENTIALS",
})


@dataclass(frozen=True)
class BrokerRoute:
    """Child-safe endpoint and short-lived ``lcb_`` token handed to a runtime adapter."""

    lease_id: str
    token: str
    base_url: str
    runtime_type: str
    provider_id: str
    protocol: str = "anthropic-messages"
    uds_path: str | None = None
    upstream_base_url: str = ""

    @property
    def routed_base_url(self) -> str:
        """Loopback URL scoped to this lease's route prefix ``/r/<lease_id>``."""
        return f"{self.base_url.rstrip('/')}/r/{self.lease_id}"


_ACTIVE_BROKER_ROUTE: ContextVar[BrokerRoute | None] = ContextVar(
    "looper_credential_broker_route",
    default=None,
)
_GLOBAL_BROKER: HostCredentialBrokerServer | None = None
_GLOBAL_BROKER_LOCK: tuple[asyncio.AbstractEventLoop, asyncio.Lock] | None = None
logger = logging.getLogger(__name__)


def _broker_lock() -> asyncio.Lock:
    global _GLOBAL_BROKER_LOCK
    loop = asyncio.get_running_loop()
    if _GLOBAL_BROKER_LOCK is None or _GLOBAL_BROKER_LOCK[0] is not loop:
        _GLOBAL_BROKER_LOCK = (loop, asyncio.Lock())
    return _GLOBAL_BROKER_LOCK[1]


def get_global_broker() -> HostCredentialBrokerServer | None:
    """Return the active in-process Host Credential Broker server, if started."""
    return _GLOBAL_BROKER


def set_global_broker(server: HostCredentialBrokerServer | None) -> None:
    """Register or clear the active Host Credential Broker server instance."""
    global _GLOBAL_BROKER
    _GLOBAL_BROKER = server


async def stop_global_broker() -> None:
    """Stop and unregister the active in-process Host Credential Broker server."""
    async with _broker_lock():
        broker = _GLOBAL_BROKER
        set_global_broker(None)
        if broker is not None:
            await broker.close()


async def sync_global_broker(
    runtime_root: str | Path,
    *,
    config: dict[str, Any] | None = None,
) -> HostCredentialBrokerServer | None:
    """Start, reconfigure, or stop the in-process Host Credential Broker from DB config."""
    from ...db import credential_broker as db_broker

    effective = config if config is not None else await db_broker.get_config()
    enabled = bool(effective.get("enabled", False))
    listen_mode = str(effective.get("listen_mode") or "both")

    async with _broker_lock():
        current = _GLOBAL_BROKER
        if not enabled:
            if current is not None:
                set_global_broker(None)
                await current.close()
            return None

        if current is not None and current.running and current.listen_mode == listen_mode:
            return current

        if current is not None:
            set_global_broker(None)
            await current.close()

        server = HostCredentialBrokerServer(
            runtime_root=runtime_root,
            listen_mode=listen_mode,
        )
        await server.start()
        set_global_broker(server)
        logger.info(
            "Host Credential Broker started (listen_mode=%s, loopback_url=%s, uds_path=%s)",
            listen_mode,
            server.loopback_url,
            server.uds_path,
        )
        return server


@contextmanager
def use_broker_route(route: BrokerRoute | None) -> Iterator[BrokerRoute | None]:
    """Bind a child-safe ``BrokerRoute`` for the duration of a launch preparation scope."""
    token = _ACTIVE_BROKER_ROUTE.set(route)
    try:
        yield route
    finally:
        _ACTIVE_BROKER_ROUTE.reset(token)


def current_broker_route() -> BrokerRoute | None:
    """Return the ``BrokerRoute`` bound to the current async context, if any."""
    return _ACTIVE_BROKER_ROUTE.get()


def resolve_route_for_launch(
    launch: Any,
    *,
    runtime_type: str | None = None,
) -> BrokerRoute | None:
    """Return the active ``BrokerRoute`` for ``launch`` (or None when Broker is off)."""
    route = getattr(launch, "credential_broker_route", None)
    if route is None:
        route = _ACTIVE_BROKER_ROUTE.get()
    if not isinstance(route, BrokerRoute):
        return None
    if runtime_type and route.runtime_type != runtime_type:
        return None
    return route


def build_runtime_broker_env(
    runtime_type: str,
    route: BrokerRoute,
    *,
    protocol: str = "",
) -> tuple[dict[str, str], tuple[str, ...]]:
    """Compute ``(env_to_set, env_to_unset)`` for a brokered child runtime.

    Guarantees 0 plaintext real API keys or OAuth tokens remain in the child
    environment; only the short-lived ``lcb_`` token and local broker route URL
    are exposed.
    """
    routed = route.routed_base_url
    eff_protocol = protocol or route.protocol
    unset = set(SENSITIVE_PROVIDER_ENV_VARS)
    to_set: dict[str, str] = {}

    if runtime_type == "claude-code":
        to_set["ANTHROPIC_BASE_URL"] = routed
        to_set["ANTHROPIC_API_KEY"] = route.token
        unset.discard("ANTHROPIC_API_KEY")
        # Prevent child from reading host/pooled Claude OAuth credentials directly.
        unset.add("CLAUDE_CONFIG_DIR")
    elif runtime_type == "codex":
        to_set["OPENAI_BASE_URL"] = f"{routed}/v1"
        to_set["OPENAI_API_KEY"] = route.token
        to_set["LOOPER_PROVIDER_API_KEY"] = route.token
        unset.discard("OPENAI_API_KEY")
        unset.discard("LOOPER_PROVIDER_API_KEY")
    elif runtime_type == "dsh":
        to_set["DEEPSEEK_API_KEY"] = route.token
        unset.discard("DEEPSEEK_API_KEY")
        if eff_protocol == "openai-chat":
            to_set["OPENAI_BASE_URL"] = f"{routed}/v1"
            unset.add("ANTHROPIC_BASE_URL")
        else:
            to_set["ANTHROPIC_BASE_URL"] = routed
            unset.add("OPENAI_BASE_URL")
    elif runtime_type == "agy":
        to_set["AGY_LLM_GATEWAY_URL"] = routed
        to_set["AGY_LLM_GATEWAY_TOKEN"] = route.token
    elif runtime_type == "grok":
        to_set["XAI_BASE_URL"] = f"{routed}/v1"
        to_set["XAI_API_KEY"] = route.token
        unset.discard("XAI_API_KEY")
    else:
        to_set["OPENAI_BASE_URL"] = f"{routed}/v1"
        to_set["OPENAI_API_KEY"] = route.token
        unset.discard("OPENAI_API_KEY")

    return to_set, tuple(sorted(unset))


def apply_broker_env(
    env: dict[str, str],
    *,
    runtime_type: str,
    route: BrokerRoute,
    protocol: str = "",
) -> dict[str, str]:
    """Return a copy of ``env`` rewritten to route through ``route`` with zero real secrets."""
    to_set, to_unset = build_runtime_broker_env(runtime_type, route, protocol=protocol)
    result = {k: v for k, v in env.items() if k not in to_unset}
    result.update(to_set)
    # Ensure loopback broker traffic bypasses ambient HTTP(S)_PROXY settings.
    no_proxy_entries = [part.strip() for part in result.get("NO_PROXY", "").split(",") if part.strip()]
    for host in ("127.0.0.1", "localhost"):
        if host not in no_proxy_entries:
            no_proxy_entries.append(host)
    joined = ",".join(no_proxy_entries)
    result["NO_PROXY"] = joined
    result["no_proxy"] = joined
    return result


__all__ = [
    "BROKER_DIR_REL",
    "BROKER_META_NAME",
    "BROKER_SOCK_NAME",
    "BROKER_TOKEN_PREFIX",
    "BrokerLease",
    "BrokerRoute",
    "DEFAULT_LEASE_TTL_SECONDS",
    "HostCredentialBrokerServer",
    "IssuedLease",
    "LeaseStore",
    "LeaseVerificationError",
    "MAX_LEASE_TTL_SECONDS",
    "MIN_LEASE_TTL_SECONDS",
    "RUNTIME_PATH_ALLOWLIST",
    "SENSITIVE_PROVIDER_ENV_VARS",
    "SSRFBlockedError",
    "UpstreamCredential",
    "UpstreamCredentialResolver",
    "apply_broker_env",
    "build_runtime_broker_env",
    "build_upstream_target",
    "current_broker_route",
    "generate_token",
    "get_global_broker",
    "hash_token",
    "inject_upstream_auth_headers",
    "is_broker_token",
    "path_allowed_for_runtime",
    "resolve_route_for_launch",
    "set_global_broker",
    "stop_global_broker",
    "strip_inbound_auth_headers",
    "sync_global_broker",
    "use_broker_route",
    "validate_upstream_url",
]
