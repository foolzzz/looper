"""Operator CLI commands for ``looper provider-pool`` (Phase E1)."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from .. import ops_config
from ..db import connection
from ..db import profile_registry as db_registry
from ..db import provider_pool as db_pool
from . import account_pool, pool_quota
from .runtimes import instructions


def _resolve_runtime_root(raw: str | None) -> Path:
    return Path(raw or ops_config.default_runtime_root()).expanduser().resolve()


async def _with_db(args: argparse.Namespace, fn):
    runtime_root = await asyncio.to_thread(_resolve_runtime_root, getattr(args, "runtime_root", None))
    instructions.configure_runtime_root(runtime_root)
    loaded = ops_config.load(
        ops_config.Flags(
            runtime_root=str(runtime_root),
            config=getattr(args, "config", None),
        )
    )
    dsn = loaded.database_url
    if not dsn:
        raise RuntimeError("database.url is not configured; run `looper config init-ops` first")
    await connection.init_pool(dsn)
    try:
        return await fn(runtime_root)
    finally:
        await connection.close_pool()


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def _print_accounts(accounts: list[dict[str, Any]]) -> None:
    if not accounts:
        print("No pooled accounts configured.")
        return
    for acct in accounts:
        email = f" ({acct['email_hint']})" if acct.get("email_hint") else ""
        slot = f" [{acct['auth_slot']}]" if acct.get("auth_slot") and acct["auth_slot"] != "default" else ""
        print(
            f"- {acct['account_id']}  provider={acct['provider_id']}  label={acct['label']}{email}{slot}  "
            f"status={acct['status']}  priority={acct['priority']}"
        )
        for cd in acct.get("cooldowns") or []:
            print(f"    cooldown: group={cd['quota_group']} until={cd['cooldown_until']} reason={cd['reason']}")
        for win in acct.get("windows") or []:
            util = f"{win['utilization'] * 100:.0f}%" if isinstance(win.get("utilization"), (int, float)) else "?"
            reset = f" resets={win['resets_at']}" if win.get("resets_at") else ""
            print(f"    quota: {win['window_name']} ({win['quota_group']}) {util} [{win['status']}]{reset}")


async def _dispatch(args: argparse.Namespace, runtime_root: Path) -> int:
    sub = args.pool_command
    if sub == "list":
        accounts = await account_pool.build_account_views(provider_id=args.provider)
        if getattr(args, "json", False):
            _print_json({"accounts": accounts})
        else:
            _print_accounts(accounts)
        return 0

    if sub == "import-host":
        row, imported_from = await account_pool.import_host_credential(
            args.provider,
            label=args.label,
            priority=args.priority,
            runtime_root=runtime_root,
        )
        views = await account_pool.build_account_views(account_id=row["account_id"])
        if getattr(args, "json", False):
            _print_json({"account": views[0], "imported_from": imported_from})
        else:
            print(f"Imported host login ({imported_from}) as {row['account_id']} ({row['label']}).")
        return 0

    if sub == "login":
        provider = await db_registry.get_provider(args.provider)
        if provider is None:
            raise account_pool.AccountPoolError(f"provider {args.provider!r} not found")
        runtime_type = provider.get("oauth_runtime_type") or ""
        if runtime_type not in account_pool.SUPPORTED_RUNTIMES:
            raise account_pool.AccountPoolError(f"runtime {runtime_type!r} does not support login pooling")
        print(
            f"Starting isolated `{runtime_type}` login (your host Keychain and running sessions will not be modified)...",
            file=sys.stderr,
        )
        cred_json, install_bytes = account_pool.run_isolated_cli_login(
            runtime_type, no_browser=bool(getattr(args, "no_browser", False))
        )
        row = await account_pool.import_raw_credential(
            args.provider,
            cred_json,
            label=args.label or f"{runtime_type} pooled account",
            priority=args.priority,
            runtime_root=runtime_root,
        )
        if runtime_type == "agy" and install_bytes:
            acct_dir = account_pool.resolve_account_dir(runtime_root, row["storage_relpath"])
            account_pool._atomic_write_private(acct_dir / account_pool.AGY_INSTALLATION_ID_FILE, install_bytes)
        views = await account_pool.build_account_views(account_id=row["account_id"])
        if getattr(args, "json", False):
            _print_json({"account": views[0]})
        else:
            print(f"Enrolled isolated login as {row['account_id']} ({row['label']}).")
        return 0

    if sub == "poll":
        await pool_quota.poll_provider_accounts(
            provider_id=args.provider, account_id=args.account, runtime_root=runtime_root
        )
        accounts = await account_pool.build_account_views(provider_id=args.provider, account_id=args.account)
        if getattr(args, "json", False):
            _print_json({"accounts": accounts})
        else:
            _print_accounts(accounts)
        return 0

    if sub == "update":
        updated = await db_pool.update_account(
            args.account_id,
            label=args.label,
            priority=args.priority,
            status=args.status,
        )
        if updated is None:
            raise account_pool.AccountPoolError(f"pool account {args.account_id!r} not found")
        views = await account_pool.build_account_views(account_id=updated["account_id"])
        if getattr(args, "json", False):
            _print_json({"account": views[0]})
        else:
            _print_accounts(views)
        return 0

    if sub == "clear-cooldown":
        row = await db_pool.get_account(args.account_id)
        if row is None:
            raise account_pool.AccountPoolError(f"pool account {args.account_id!r} not found")
        cleared = await db_pool.clear_cooldowns(args.account_id, quota_group=args.quota_group)
        if getattr(args, "json", False):
            _print_json({"account_id": args.account_id, "cleared": cleared})
        else:
            print(f"Cleared {cleared} cooldown(s) for {args.account_id}.")
        return 0

    if sub == "remove":
        deleted = await account_pool.remove_account(args.account_id, runtime_root=runtime_root)
        if getattr(args, "json", False):
            _print_json({"deleted": deleted["account_id"]})
        else:
            print(f"Removed pooled account {deleted['account_id']}.")
        return 0

    raise account_pool.AccountPoolError(f"unknown subcommand: {sub}")


def run(args: argparse.Namespace) -> int:
    try:
        return asyncio.run(_with_db(args, lambda root: _dispatch(args, root)))
    except (account_pool.AccountPoolError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
