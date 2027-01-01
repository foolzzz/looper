"""Host Credential Broker package facade.

Isolates real provider API keys and OAuth tokens on the host process while
issuing short-lived, scope-bound ``lcb_`` session tokens to child agent runs.
Default-off (``credential_broker.enabled = false``): when disabled or when no
broker route is attached to a launch, all runtimes keep byte-identical behavior.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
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
    from ...db.connection import PoolNotInitializedError, get_pool

    effective = config if config is not None else await db_broker.get_config()
    enabled = bool(effective.get("enabled", False))
    listen_mode = str(effective.get("listen_mode") or "both")
    default_ttl = int(effective.get("default_ttl_seconds") or DEFAULT_LEASE_TTL_SECONDS)

    async with _broker_lock():
        current = _GLOBAL_BROKER
        if not enabled:
            if current is not None:
                set_global_broker(None)
                await current.close()
            return None

        if current is not None and current.running and current.listen_mode == listen_mode:
            setattr(current, "default_ttl_seconds", default_ttl)
            return current

        if current is not None:
            set_global_broker(None)
            await current.close()

        try:
            pool = get_pool()
        except PoolNotInitializedError:
            pool = None

        server = HostCredentialBrokerServer(
            runtime_root=runtime_root,
            lease_store=LeaseStore(pool=pool),
            listen_mode=listen_mode,
        )
        setattr(server, "default_ttl_seconds", default_ttl)
        await server.start()
        set_global_broker(server)
        logger.info(
            "Host Credential Broker started (listen_mode=%s, loopback_url=%s, uds_path=%s, db_backed=%s)",
            listen_mode,
            server.loopback_url,
            server.uds_path,
            pool is not None,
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


_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})


async def attach_broker_route(
    launch: Any,
    *,
    run_id: str,
    session_key: str = "",
    is_alive: Callable[[], bool] | None = None,
    max_lifetime_seconds: float | None = None,
    auto_renew: bool = True,
) -> Any:
    """Attach a short-lived Host Credential Broker route to ``launch`` when eligible.

    Default-off / fail-open: returns ``launch`` unchanged when the global broker
    is not running, when the launch uses host OAuth without an upstream base URL,
    when the runtime is outside ``RUNTIME_PATH_ALLOWLIST``, or when ``llmrec``
    translation owns the route.
    """
    from dataclasses import replace
    from urllib.parse import urlsplit

    if getattr(launch, "credential_broker_route", None) is not None:
        return launch
    broker = get_global_broker()
    if broker is None or not broker.running or not broker.loopback_url:
        return launch

    # Avoid colliding with llmrec active translation routes (which hold their own
    # local token and resolve upstream API keys on the host).
    from ..llmrec import LlmrecRoute, RouteKind
    from ..llmrec.gateway import translated

    llmrec = getattr(launch, "llmrec", None)
    if llmrec is not None and getattr(llmrec, "local_token", None):
        return launch
    try:
        if getattr(launch, "runtime", None) is not None and translated(launch):
            return launch
    except AttributeError:
        pass

    profile = getattr(launch, "profile", None)
    runtime_spec = getattr(profile, "runtime", None)
    provider = getattr(profile, "provider", None)
    runtime_type = str(getattr(runtime_spec, "type", "") or "")
    if runtime_type not in RUNTIME_PATH_ALLOWLIST or provider is None:
        return launch

    # Only broker API-key providers with an explicit upstream base URL so host
    # OAuth runtimes (such as host-mode agy/codex/claude-subscription) keep
    # their native authentication untouched.
    auth_raw = getattr(provider, "auth", None)
    auth_kind = str(getattr(auth_raw, "value", auth_raw) or "").strip().lower()
    if auth_kind != "api_key":
        return launch

    api_key = str(getattr(provider, "api_key", "") or "").strip()
    resolved_model = getattr(getattr(launch, "settings", None), "resolved_model", None)
    endpoint = getattr(resolved_model, "endpoint", None) if resolved_model is not None else None
    upstream_base_url = str(
        getattr(endpoint, "base_url", "") or getattr(provider, "base_url", "") or ""
    ).strip().rstrip("/")
    if not upstream_base_url:
        return launch

    parsed = urlsplit(upstream_base_url)
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return launch
    is_loopback = host in _LOOPBACK_HOSTS
    if parsed.scheme.lower() not in ("https", "http"):
        return launch
    if parsed.scheme.lower() == "http" and not is_loopback:
        return launch

    protocol_raw = getattr(getattr(resolved_model, "model", None), "protocol", None) if resolved_model is not None else None
    if protocol_raw is None:
        protocol_raw = getattr(endpoint, "protocol", None) if endpoint is not None else None
    protocol = str(getattr(protocol_raw, "value", protocol_raw) or "anthropic-messages").strip() or "anthropic-messages"
    provider_id = str(getattr(provider, "id", "") or "").strip()
    if not provider_id:
        return launch

    ttl_seconds = int(getattr(broker, "default_ttl_seconds", DEFAULT_LEASE_TTL_SECONDS) or DEFAULT_LEASE_TTL_SECONDS)
    try:
        if api_key:
            broker.resolver.register_credential(
                UpstreamCredential(
                    auth_kind="api_key",
                    secret=api_key,
                    provider_id=provider_id,
                    runtime_type=runtime_type,
                )
            )
        issued = await broker.lease_store.issue_lease(
            run_id=run_id,
            session_key=session_key,
            provider_id=provider_id,
            runtime_type=runtime_type,
            allowed_upstream_host=host,
            upstream_base_url=upstream_base_url,
            protocol=protocol,
            auth_kind="api_key",
            allow_loopback_upstream=is_loopback,
            ttl_seconds=ttl_seconds,
        )
    except Exception:
        logger.warning(
            "credential_broker: failed to issue lease for run=%s provider=%s runtime=%s; falling back to direct",
            run_id,
            provider_id,
            runtime_type,
            exc_info=True,
        )
        return launch

    if auto_renew:
        broker.start_lease_renewal(
            issued.lease.lease_id,
            ttl_seconds=ttl_seconds,
            max_lifetime_seconds=max_lifetime_seconds,
            is_alive=is_alive,
        )

    route = BrokerRoute(
        lease_id=issued.lease.lease_id,
        token=issued.token,
        base_url=broker.loopback_url,
        runtime_type=runtime_type,
        provider_id=provider_id,
        protocol=protocol,
        uds_path=str(broker.uds_path) if broker.uds_path is not None else None,
        upstream_base_url=upstream_base_url,
    )
    updated = replace(launch, credential_broker_route=route)
    if isinstance(llmrec, LlmrecRoute) and llmrec.kind is RouteKind.RECORD:
        from ..llmrec import control as llmrec_control

        chained_upstream = broker_upstream_url(route, protocol=protocol)
        if llmrec_control.retarget_upstream(llmrec.id, chained_upstream):
            updated = replace(updated, llmrec=replace(llmrec, upstream=chained_upstream))
    return updated


async def release_broker_route(launch: Any, *, reason: str = "run_finished") -> bool:
    """Revoke the broker lease bound to ``launch``, if any. Fail-open and idempotent."""
    route = getattr(launch, "credential_broker_route", None)
    if not isinstance(route, BrokerRoute):
        return False
    broker = get_global_broker()
    if broker is None:
        return False
    broker.stop_lease_renewal(route.lease_id)
    try:
        return (await broker.lease_store.revoke_lease(route.lease_id, reason=reason)) is not None
    except Exception:
        logger.debug("credential_broker: failed to revoke lease %s", route.lease_id, exc_info=True)
        return False


def broker_upstream_url(route: BrokerRoute, *, protocol: str = "") -> str:
    """Return the broker loopback URL that a recording proxy should forward to."""
    eff_protocol = protocol or route.protocol
    routed = route.routed_base_url
    if route.runtime_type in ("claude-code", "agy"):
        return routed
    if route.runtime_type == "dsh" and eff_protocol != "openai-chat":
        return routed
    return f"{routed}/v1"


def build_runtime_broker_env(
    runtime_type: str,
    route: BrokerRoute,
    *,
    protocol: str = "",
    base_url_override: str | None = None,
) -> tuple[dict[str, str], tuple[str, ...]]:
    """Compute ``(env_to_set, env_to_unset)`` for a brokered child runtime.

    Guarantees 0 plaintext real API keys or OAuth tokens remain in the child
    environment; only the short-lived ``lcb_`` token and local proxy route URL
    are exposed. When ``base_url_override`` is provided (for example, an active
    ``llmrec`` recording route chained in front of the broker), the child's
    base URL points at ``base_url_override`` while keeping the ``lcb_`` token.
    """
    eff_protocol = protocol or route.protocol
    target_base = (
        base_url_override.rstrip("/")
        if base_url_override
        else broker_upstream_url(route, protocol=eff_protocol)
    )
    unset = set(SENSITIVE_PROVIDER_ENV_VARS)
    to_set: dict[str, str] = {}

    if runtime_type == "claude-code":
        to_set["ANTHROPIC_BASE_URL"] = target_base
        to_set["ANTHROPIC_API_KEY"] = route.token
        unset.discard("ANTHROPIC_API_KEY")
        # Prevent child from reading host/pooled Claude OAuth credentials directly.
        unset.add("CLAUDE_CONFIG_DIR")
    elif runtime_type == "codex":
        to_set["OPENAI_BASE_URL"] = target_base
        to_set["OPENAI_API_KEY"] = route.token
        to_set["LOOPER_PROVIDER_API_KEY"] = route.token
        unset.discard("OPENAI_API_KEY")
        unset.discard("LOOPER_PROVIDER_API_KEY")
    elif runtime_type == "dsh":
        to_set["DEEPSEEK_API_KEY"] = route.token
        unset.discard("DEEPSEEK_API_KEY")
        if eff_protocol == "openai-chat":
            to_set["OPENAI_BASE_URL"] = target_base
            unset.add("ANTHROPIC_BASE_URL")
        else:
            to_set["ANTHROPIC_BASE_URL"] = target_base
            unset.add("OPENAI_BASE_URL")
    elif runtime_type == "agy":
        to_set["AGY_LLM_GATEWAY_URL"] = target_base
        to_set["AGY_LLM_GATEWAY_TOKEN"] = route.token
    elif runtime_type == "grok":
        to_set["XAI_BASE_URL"] = target_base
        to_set["XAI_API_KEY"] = route.token
        unset.discard("XAI_API_KEY")
    else:
        to_set["OPENAI_BASE_URL"] = target_base
        to_set["OPENAI_API_KEY"] = route.token
        unset.discard("OPENAI_API_KEY")

    return to_set, tuple(sorted(unset))


def apply_broker_env(
    env: dict[str, str],
    *,
    runtime_type: str,
    route: BrokerRoute,
    protocol: str = "",
    base_url_override: str | None = None,
) -> dict[str, str]:
    """Return a copy of ``env`` rewritten to route through ``route`` with zero real secrets."""
    to_set, to_unset = build_runtime_broker_env(
        runtime_type,
        route,
        protocol=protocol,
        base_url_override=base_url_override,
    )
    result = {k: v for k, v in env.items() if k not in to_unset}
    result.update(to_set)
    # Ensure loopback broker/llmrec traffic bypasses ambient HTTP(S)_PROXY settings.
    no_proxy_entries = [part.strip() for part in result.get("NO_PROXY", "").split(",") if part.strip()]
    if no_proxy_entries != ["*"]:
        for host in ("127.0.0.1", "localhost", "::1"):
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
    "attach_broker_route",
    "broker_upstream_url",
    "build_runtime_broker_env",
    "build_upstream_target",
    "current_broker_route",
    "generate_token",
    "get_global_broker",
    "hash_token",
    "inject_upstream_auth_headers",
    "is_broker_token",
    "path_allowed_for_runtime",
    "release_broker_route",
    "resolve_route_for_launch",
    "set_global_broker",
    "stop_global_broker",
    "strip_inbound_auth_headers",
    "sync_global_broker",
    "use_broker_route",
    "validate_upstream_url",
]
