"""CLI handlers for ``looper relay`` subcommands."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import ssl
import sys
from pathlib import Path

from .protocol import (
    DEFAULT_MAX_BODY_BYTES,
    DEFAULT_MAX_STREAMS_PER_TUNNEL,
    DEFAULT_STREAM_WINDOW_BYTES,
    generate_relay_token,
    hash_secret,
    normalize_base_path,
    normalize_endpoint_path,
    validate_slug,
)
from .server import RelayServer, RelayServerConfig
from .state import ReadOnlyStateError, RelayStateError, RelayStateStore, SlugNotFoundError


def _parse_listen(spec: str) -> tuple[str, int]:
    raw = spec.strip()
    if raw.startswith("["):
        host_part, sep, port_part = raw[1:].partition("]:")
        if not sep:
            raise ValueError(f"invalid --listen address {spec!r}; expected [host]:port")
        host = host_part
    else:
        host, sep, port_part = raw.rpartition(":")
        if not sep or not host:
            raise ValueError(f"invalid --listen address {spec!r}; expected host:port")
    try:
        port = int(port_part)
    except ValueError:
        raise ValueError(f"invalid port in --listen {spec!r}") from None
    if not (0 <= port <= 65535):
        raise ValueError(f"port out of range in --listen {spec!r}")
    return host, port


def _default_data_dir() -> Path:
    env_dir = os.environ.get("RELAY_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return Path.home() / ".looper" / "relay"


def _format_join_command(
    *,
    domain: str | None,
    control_host: str | None,
    slug: str,
    join_secret: str,
    base_path: str = "",
    tunnel_path: str | None = None,
) -> str:
    host = control_host or (f"relay.{domain}" if domain else "relay.<your-domain>")
    norm_base = normalize_base_path(base_path)
    t_path = normalize_endpoint_path(tunnel_path, default=f"{norm_base}/v1/tunnel")
    return (
        f"loopercli remote-access relay-join wss://{host}{t_path} "
        f"--slug {slug} --join-secret {join_secret}"
    )


def _build_relay_ssl_context(
    *,
    tls_cert: str | None,
    tls_key: str | None,
    tls_self_signed: bool,
    state_root: Path,
) -> ssl.SSLContext | None:
    if tls_self_signed and (tls_cert or tls_key):
        raise ValueError("--tls-self-signed cannot be combined with --tls-cert / --tls-key")
    if bool(tls_cert) != bool(tls_key):
        raise ValueError("--tls-cert and --tls-key must be provided together")
    if tls_cert and tls_key:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        try:
            ctx.load_cert_chain(certfile=tls_cert, keyfile=tls_key)
        except (OSError, ssl.SSLError) as exc:
            raise ValueError(f"failed to load relay TLS certificate/key: {exc}") from None
        return ctx
    if tls_self_signed:
        from ..agents import direct_tls

        tls_cfg = direct_tls.prepare_tls(runtime_root=state_root, tls_self_signed=True)
        return tls_cfg.ssl_context
    return None


def _open_store_for_admin(args: argparse.Namespace, *, create_if_missing: bool = False) -> RelayStateStore:
    config_path = getattr(args, "config", None)
    data_dir = getattr(args, "data_dir", None)
    if config_path and data_dir:
        raise RelayStateError("--config and --data-dir are mutually exclusive")
    if config_path:
        return RelayStateStore.open_static_yaml(config_path)
    return RelayStateStore.open_volume(
        data_dir or _default_data_dir(),
        initial_join_secret_env=os.environ.get("RELAY_JOIN_SECRET"),
        create_if_missing=create_if_missing,
    )


def _cmd_serve(args: argparse.Namespace) -> int:
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    if args.config and args.data_dir:
        print("error: --config and --data-dir cannot be used together", file=sys.stderr)
        return 2

    try:
        if args.config:
            state = RelayStateStore.open_static_yaml(args.config)
            static_cfg = state.static_config
        else:
            state = RelayStateStore.open_volume(
                args.data_dir or _default_data_dir(),
                initial_join_secret_env=os.environ.get("RELAY_JOIN_SECRET"),
                create_if_missing=True,
            )
            static_cfg = None

        control_host = args.control_host or (static_cfg.control_host if static_cfg else None) or ""
        domain = (
            args.domain
            or os.environ.get("RELAY_DOMAIN", "").strip()
            or (static_cfg.domain if static_cfg else None)
            or control_host
        )
        if not domain:
            print("error: --domain (or --control-host / RELAY_DOMAIN env / relay.yaml domain) is required", file=sys.stderr)
            return 2

        base_path_raw = (
            getattr(args, "base_path", None)
            or os.environ.get("RELAY_BASE_PATH", "").strip()
            or (static_cfg.base_path if static_cfg else "")
        )
        base_path = normalize_base_path(base_path_raw)
        tunnel_path = getattr(args, "tunnel_path", None) or (static_cfg.tunnel_path if static_cfg else None) or ""
        enroll_path = getattr(args, "enroll_path", None) or (static_cfg.enroll_path if static_cfg else None) or ""
        default_slug = (
            getattr(args, "default_slug", None)
            or os.environ.get("RELAY_DEFAULT_SLUG", "").strip()
            or (static_cfg.default_slug if static_cfg else None)
            or None
        )
        tls_cert = getattr(args, "tls_cert", None) or (static_cfg.tls_cert if static_cfg else None)
        tls_key = getattr(args, "tls_key", None) or (static_cfg.tls_key if static_cfg else None)
        tls_self_signed = bool(getattr(args, "tls_self_signed", False) or (static_cfg.tls_self_signed if static_cfg else False))
        state_root = Path(args.data_dir) if args.data_dir else (Path(args.config).parent if args.config else _default_data_dir())
        ssl_context = _build_relay_ssl_context(
            tls_cert=tls_cert,
            tls_key=tls_key,
            tls_self_signed=tls_self_signed,
            state_root=state_root,
        )

        listen_spec = args.listen or (static_cfg.listen if static_cfg else None) or "127.0.0.1:8080"
        listen_host, listen_port = _parse_listen(listen_spec)

        trust_proxy = (
            False
            if args.no_trust_proxy_headers
            else (static_cfg.trust_proxy_headers if static_cfg and static_cfg.trust_proxy_headers is not None else True)
        )
        max_streams = args.max_streams or (static_cfg.max_streams_per_tunnel if static_cfg else DEFAULT_MAX_STREAMS_PER_TUNNEL)
        max_body = args.max_body_bytes or (static_cfg.max_body_bytes if static_cfg else DEFAULT_MAX_BODY_BYTES)
        window_bytes = args.stream_window_bytes or (static_cfg.stream_window_bytes if static_cfg else DEFAULT_STREAM_WINDOW_BYTES)

        cfg = RelayServerConfig(
            domain=domain,
            control_host=control_host,
            listen_host=listen_host,
            listen_port=listen_port,
            base_path=base_path,
            tunnel_path=tunnel_path,
            enroll_path=enroll_path,
            default_slug=default_slug,
            ssl_context=ssl_context,
            trust_proxy_headers=trust_proxy,
            allow_insecure_http=bool(args.allow_insecure_http),
            max_streams_per_tunnel=max_streams,
            max_body_bytes=max_body,
            stream_window_bytes=window_bytes,
        )
    except (RelayStateError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    initial_secret = state.consume_initial_join_secret()
    if initial_secret is not None:
        cmd = _format_join_command(
            domain=cfg.domain,
            control_host=cfg.control_host,
            slug="<your-slug>",
            join_secret=initial_secret,
            base_path=cfg.base_path,
            tunnel_path=cfg.tunnel_path,
        )
        print(
            "\n".join([
                "=== Looper Relay initialized (shown once; only the SHA-256 hash is stored) ===",
                f"Join secret: {initial_secret}",
                f"Join command:\n  {cmd}",
                "================================================================================",
            ]),
            flush=True,
        )

    server = RelayServer(cfg, state)
    try:
        asyncio.run(server.serve_forever())
    except KeyboardInterrupt:
        pass
    return 0


def _cmd_token_create(args: argparse.Namespace) -> int:
    try:
        slug = validate_slug(args.slug.strip().lower())
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    token = generate_relay_token()
    digest = hash_secret(token)
    snippet = f"tunnels:\n  {slug}:\n    token_sha256: \"{digest}\"\n    enabled: true\n"
    if args.json:
        print(json.dumps({"slug": slug, "token": token, "token_sha256": digest, "yaml_snippet": snippet}, indent=2))
    else:
        print(f"slug: {slug}")
        print(f"token: {token}")
        print(f"token_sha256: {digest}")
        print("\nrelay.yaml snippet:")
        print(snippet, end="")
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    try:
        state = _open_store_for_admin(args, create_if_missing=False)
    except RelayStateError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    records = state.list_tunnels()
    if args.json:
        print(json.dumps({"mode": state.mode, "tunnels": [r.to_public_dict() for r in records]}, indent=2))
        return 0
    if not records:
        print(f"No tunnels registered (mode={state.mode}).")
        return 0
    print(f"{'SLUG':<24} {'ENABLED':<9} {'CREATED_AT':<26} {'LAST_SEEN_AT'}")
    for rec in records:
        print(f"{rec.slug:<24} {str(rec.enabled).lower():<9} {rec.created_at or '-':<26} {rec.last_seen_at or '-'}")
    return 0


def _cmd_revoke(args: argparse.Namespace) -> int:
    try:
        state = _open_store_for_admin(args, create_if_missing=False)
        record = state.revoke(args.slug.strip().lower())
    except (RelayStateError, ReadOnlyStateError, SlugNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({"ok": True, "tunnel": record.to_public_dict()}, indent=2))
    else:
        print(f"Revoked tunnel {record.slug!r} (enabled=false).")
    return 0


def _cmd_rotate_join_secret(args: argparse.Namespace) -> int:
    try:
        state = _open_store_for_admin(args, create_if_missing=False)
        new_secret = state.rotate_join_secret()
    except (RelayStateError, ReadOnlyStateError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    domain = args.domain or os.environ.get("RELAY_DOMAIN", "").strip() or None
    base_path = getattr(args, "base_path", None) or os.environ.get("RELAY_BASE_PATH", "").strip() or ""
    tunnel_path = getattr(args, "tunnel_path", None)
    cmd = _format_join_command(
        domain=domain,
        control_host=None,
        slug="<your-slug>",
        join_secret=new_secret,
        base_path=base_path,
        tunnel_path=tunnel_path,
    )
    if args.json:
        print(json.dumps({"ok": True, "join_secret": new_secret, "join_command": cmd}, indent=2))
    else:
        print("Rotated join secret (shown once; existing tunnels remain connected):")
        print(f"  join_secret: {new_secret}")
        print(f"  join_command: {cmd}")
    return 0


def _cmd_join_command(args: argparse.Namespace) -> int:
    try:
        state = _open_store_for_admin(args, create_if_missing=False)
    except RelayStateError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if state.read_only:
        print("error: dynamic enrollment is disabled in static YAML mode; use `looper relay token-create`", file=sys.stderr)
        return 1

    domain = args.domain or os.environ.get("RELAY_DOMAIN", "").strip() or None
    control_host = getattr(args, "control_host", None)
    base_path = getattr(args, "base_path", None) or os.environ.get("RELAY_BASE_PATH", "").strip() or ""
    tunnel_path = getattr(args, "tunnel_path", None)
    slug = (args.slug or "<your-slug>").strip()
    if args.rotate:
        secret = state.rotate_join_secret()
        secret_source = "rotated"
    else:
        env_secret = os.environ.get("RELAY_JOIN_SECRET", "").strip()
        if env_secret and state.verify_join_secret(env_secret):
            secret = env_secret
            secret_source = "env"
        else:
            secret = "<JOIN_SECRET>"
            secret_source = "placeholder"

    cmd = _format_join_command(
        domain=domain,
        control_host=control_host,
        slug=slug,
        join_secret=secret,
        base_path=base_path,
        tunnel_path=tunnel_path,
    )
    if args.json:
        print(json.dumps({"join_command": cmd, "secret_source": secret_source}, indent=2))
    else:
        print(cmd)
        if secret_source == "placeholder":
            print(
                "note: the join secret is stored only as a SHA-256 hash; pass --rotate to issue a new secret "
                "(existing tunnels stay connected).",
                file=sys.stderr,
            )
    return 0


def run(args: argparse.Namespace) -> int:
    sub = args.relay_command
    if sub == "serve":
        return _cmd_serve(args)
    if sub == "token-create":
        return _cmd_token_create(args)
    if sub == "list":
        return _cmd_list(args)
    if sub == "revoke":
        return _cmd_revoke(args)
    if sub == "rotate-join-secret":
        return _cmd_rotate_join_secret(args)
    if sub == "join-command":
        return _cmd_join_command(args)
    print(f"error: unknown relay subcommand {sub!r}", file=sys.stderr)
    return 2
