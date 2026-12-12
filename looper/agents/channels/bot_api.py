"""Add, change and remove a Manager's bots for the versioned channel settings API.

A bot's token (the Telegram bot token or the Lark app secret) is registered with ``log_redaction`` as soon as it is
read, and no error text is built from the request body."""

from __future__ import annotations

from collections.abc import Mapping
from enum import Enum
from typing import Any

import asyncpg

from ...db import channel_configs as db_channel_configs
from ...db.channel_configs import BUILTIN_CHANNEL_IDS
from .. import log_redaction, projects
from ..profile_registry import SECRET_MASK
from .allowlist import AllowlistError, channel_view, normalized_config, sender_ids
from .bots import BOT_TYPES, SAME_BOT_TYPES, bot_keys, builtin_env_token, builtin_lark_pair, lark_app_id

HTTP_500 = "500 Internal Server Error"
TYPE_WORDS = {"telegram": "Telegram", "lark": "Lark (lark-cli)", "lark_bot": "Lark (bot token)"}
DISPLAY_NAME_MAX = 60
TOKEN_MAX = 4096
_POST_KEYS = {"channel_type", "manager_id", "display_name", "enabled", "config", "bot_token",
              "routing_mode", "default_admit_mode", "reply_attribution", "handoff_context_turns"}
_VALID_ROUTING_MODES = frozenset({"legacy_bot", "global_router"})
_VALID_ADMIT_MODES = frozenset({"off", "mention_only", "ambient"})
_VALID_REPLY_ATTRIBUTIONS = frozenset({"prefix", "explicit_only", "hidden"})
_LOCK = "SELECT pg_advisory_xact_lock(hashtext('looper.channel_bots'))"


class BotValidationReason(Enum):
    """Public validation messages selected by the service, never built from input."""

    TELEGRAM_TOKEN = "a new Telegram bot needs its token: paste it from BotFather"
    LARK_APP_ID = "a new Lark bot needs its app_id"
    LARK_APP_SECRET = "a new Lark bot needs its app secret"
    LARK_PROFILE = ("name the lark-cli profile of this bot: the active profile belongs to the built-in Lark "
                    "channel")
    MANAGER_REASSIGNMENT = ("a bot's Manager cannot change: add a new bot for the other Manager and remove "
                            "this one")


class BotValidationRefusal(projects.RequestError):
    """Only a fixed validation reason may cross the credential-write boundary."""

    def __init__(self, reason: BotValidationReason) -> None:
        self.reason = reason
        super().__init__(projects.HTTP_400, reason.value)


def _bad(message: str) -> projects.RequestError:
    return projects.RequestError(projects.HTTP_400, message)


class BotIdentityUnavailable(projects.RequestError):
    """A fixed, public refusal; never includes CLI output or submitted values."""

    def __init__(self) -> None:
        super().__init__(projects.HTTP_409, "cannot verify Lark app identity; check the configured "
                         "lark-cli profiles and authentication, then retry saving or importing")


async def _bound(channel_type: str, current: Mapping[str, Any], config: Any) -> dict[str, Any]:
    """``config`` as stored: allowlist checked, and for the Lark types bound to its app. ``AllowlistError`` for a
    bad one."""
    stored = normalized_config(channel_type, config)
    try:
        if channel_type == "lark":
            from . import lark_settings
            return await lark_settings.bound_config(current, stored)
        if channel_type == "lark_bot":
            from . import lark_bot_settings
            return await lark_bot_settings.bound_config(current, stored)
    except ValueError as exc:
        raise AllowlistError(str(exc)) from None
    return stored


async def _admission_app_id(channel_type: str, config: Mapping[str, Any]) -> str | None:
    app_id = await lark_app_id(channel_type, config)
    if channel_type == "lark" and not app_id:
        # Never include a CLI error or profile value: either may contain credentials or machine paths.
        raise BotIdentityUnavailable()
    return app_id


async def refuse_same_bot(conn: asyncpg.Connection, channel_type: str, config: Mapping[str, Any],
                          secret: str | None, *, env_token: str = "", exclude: str | None = None,
                          configs: Mapping[str, Mapping[str, Any]] | None = None) -> None:
    """Under the bots lock: ``RequestError`` 409 when a bot other than ``exclude`` is the same bot as the one
    described (``bots.bot_keys``: for Lark, the app each row acts as, across both Lark types). ``configs`` holds
    the config other rows will have once a transaction not yet written (a config import's preview) is: by
    channel_id, in place of the stored one. ``exclude`` is the row described, when it is stored (an update, an
    import): a built-in Lark row is not the same bot as the other built-in one. An unresolved candidate or competing
    lark-cli identity refuses admission: different profile names cannot prove uniqueness. Never names a token."""
    await conn.execute(_LOCK)
    keys = bot_keys(channel_type, config, secret, env_token=env_token,
                    app_id=await _admission_app_id(channel_type, config), channel_id=exclude)
    if not keys:
        return
    for other_type in SAME_BOT_TYPES[channel_type]:
        for row in await db_channel_configs.bot_keys(other_type, conn=conn):
            if row["channel_id"] == exclude or builtin_lark_pair(exclude, row["channel_id"]):
                continue
            stored = row["secret"]
            other = (configs or {}).get(row["channel_id"], row["config"] or {})
            env = builtin_env_token(other) if (
                other_type == "telegram" and row["channel_id"] in BUILTIN_CHANNEL_IDS and not stored) else ""
            if keys & bot_keys(other_type, other, stored, env_token=env,
                               app_id=await _admission_app_id(other_type, other), channel_id=row["channel_id"]):
                name = await conn.fetchval(
                    "SELECT display_name FROM channel_configs WHERE channel_id = $1", row["channel_id"])
                raise projects.RequestError(
                    projects.HTTP_409,
                    f"this bot is already added as {name or row['channel_id']} ({row['channel_id']})")


async def add_bot(data: dict[str, Any]) -> dict[str, Any]:
    """Add a bot for a Manager: the new ``channel_configs`` row as ``channel_view`` shows it."""
    token = data.get("bot_token")
    if isinstance(token, str):
        log_redaction.add_secret(token)
    unknown = set(data) - _POST_KEYS
    if unknown:
        raise _bad(f"unknown keys: {', '.join(sorted(map(str, unknown)))}")
    channel_type = data.get("channel_type")
    if channel_type not in BOT_TYPES:
        raise _bad(f"channel_type must be one of {', '.join(BOT_TYPES)}")
    manager_id = data.get("manager_id")
    if not isinstance(manager_id, str) or not manager_id:
        raise _bad("manager_id must be the id of a Manager")
    enabled = data.get("enabled", False)
    if not isinstance(enabled, bool):
        raise _bad("enabled must be true or false")
    routing_mode = data.get("routing_mode", "legacy_bot")
    if routing_mode not in _VALID_ROUTING_MODES:
        raise _bad("routing_mode must be 'legacy_bot' or 'global_router'")
    default_admit_mode = data.get("default_admit_mode", "mention_only")
    if default_admit_mode not in _VALID_ADMIT_MODES:
        raise _bad("default_admit_mode must be 'off', 'mention_only', or 'ambient'")
    reply_attribution = data.get("reply_attribution", "prefix")
    if reply_attribution not in _VALID_REPLY_ATTRIBUTIONS:
        raise _bad("reply_attribution must be 'prefix', 'explicit_only', or 'hidden'")
    handoff_context_turns = data.get("handoff_context_turns", 0)
    if isinstance(handoff_context_turns, bool) or not isinstance(handoff_context_turns, int) or not 0 <= handoff_context_turns <= 4:
        raise _bad("handoff_context_turns must be an integer between 0 and 4")
    display_name = data.get("display_name")
    if display_name is not None:
        if not isinstance(display_name, str) or len(display_name.strip()) > DISPLAY_NAME_MAX:
            raise _bad(f"display_name must be a string of at most {DISPLAY_NAME_MAX} characters")
        display_name = display_name.strip() or None
    try:
        config = await _bound(channel_type, {}, data.get("config", {}))
    except AllowlistError as exc:
        raise _bad(str(exc)) from None

    if channel_type == "telegram":
        if not isinstance(token, str) or not token or len(token) > TOKEN_MAX:
            raise BotValidationRefusal(BotValidationReason.TELEGRAM_TOKEN)
        if config.get("bot_token_env"):
            raise _bad("a new bot's token is entered here, not read from the environment")
    elif channel_type == "lark":
        if not config.get("profile"):
            raise BotValidationRefusal(BotValidationReason.LARK_PROFILE)
        if token is not None:
            raise _bad("a lark-cli bot has no token: its credentials are in its lark-cli profile")
    else:
        if not config.get("app_id"):
            raise BotValidationRefusal(BotValidationReason.LARK_APP_ID)
        if not isinstance(token, str) or not token or len(token) > TOKEN_MAX:
            raise BotValidationRefusal(BotValidationReason.LARK_APP_SECRET)

    try:
        from ...db.connection import get_pool
        async with get_pool().acquire() as conn, conn.transaction():
            await refuse_same_bot(conn, channel_type, config, token)
            manager_name = await conn.fetchval(
                "SELECT name FROM managers WHERE id = $1 AND deleted_at IS NULL", manager_id)
            if manager_name is None:
                raise LookupError(f"Manager {manager_id} not found")
            row = await db_channel_configs.create_bot(
                channel_type, manager_id,
                display_name=display_name or f"{TYPE_WORDS[channel_type]} · {manager_name}"[:DISPLAY_NAME_MAX],
                enabled=enabled, config=config, secret=token, conn=conn,
                routing_mode=routing_mode, default_admit_mode=default_admit_mode,
                reply_attribution=reply_attribution, handoff_context_turns=handoff_context_turns)
    except LookupError as exc:
        raise projects.RequestError(projects.HTTP_404, str(exc)) from None
    except projects.RequestError:
        raise
    except Exception as exc:
        raise projects.RequestError(HTTP_500, str(exc)) from None
    return channel_view(row)


async def update_bot(channel_id: str, data: dict[str, Any]) -> dict[str, Any]:
    """Change a channel row (display name, enabled, config, token); a bot's Manager never changes."""
    # The token is a secret kept out of config: SECRET_MASK (or absent) keeps the stored token, "" / null removes
    # it, anything else stores it. It is never returned.
    token = data.pop("bot_token", SECRET_MASK)
    if isinstance(token, str):
        log_redaction.add_secret(token)
    if token != SECRET_MASK and token is not None and (not isinstance(token, str) or len(token) > TOKEN_MAX):
        raise _bad("bot_token must be a string (<=4096 chars) or null")
    removing = token is None or token == ""
    changing_token = token != SECRET_MASK and not removing

    try:
        current = await db_channel_configs.get_config(channel_id)
        if current is None:
            raise projects.RequestError(projects.HTTP_404, f"channel '{channel_id}' not found")
        kind = str(current.get("channel_type") or "")
        if "manager_id" in data:
            if data.pop("manager_id") != current.get("manager_id"):
                raise BotValidationRefusal(BotValidationReason.MANAGER_REASSIGNMENT)
        if "routing_mode" in data and data["routing_mode"] not in _VALID_ROUTING_MODES:
            raise _bad("routing_mode must be 'legacy_bot' or 'global_router'")
        if "default_admit_mode" in data and data["default_admit_mode"] not in _VALID_ADMIT_MODES:
            raise _bad("default_admit_mode must be 'off', 'mention_only', or 'ambient'")
        if "reply_attribution" in data and data["reply_attribution"] not in _VALID_REPLY_ATTRIBUTIONS:
            raise _bad("reply_attribution must be 'prefix', 'explicit_only', or 'hidden'")
        if "handoff_context_turns" in data:
            turns = data["handoff_context_turns"]
            if isinstance(turns, bool) or not isinstance(turns, int) or not 0 <= turns <= 4:
                raise _bad("handoff_context_turns must be an integer between 0 and 4")
        before = current.get("config") or {}
        config = before
        if "config" in data:
            # Validated before anything is written: a rejected request must not change the stored token or config.
            config = await _bound(kind, before, data["config"])
            if kind == "telegram" and channel_id not in BUILTIN_CHANNEL_IDS and config.get("bot_token_env"):
                raise _bad("a bot's token is entered here, not read from the environment")
            if kind == "lark" and channel_id not in BUILTIN_CHANNEL_IDS and not config.get("profile"):
                raise BotValidationRefusal(BotValidationReason.LARK_PROFILE)
            data = {**data, "config": config}

        from ...db.connection import get_pool
        async with get_pool().acquire() as conn, conn.transaction():
            if kind in ("lark", "lark_bot") or token != SECRET_MASK or "config" in data:
                # Under the bots lock, against the row as it is now: a concurrent change of its token or config may
                # have landed since it was read above, and this write keeps the other half of what says which bot
                # it is (its token, or with none the built-in Telegram row's bot_token_env; its lark-cli profile,
                # its app_id).
                await conn.execute(_LOCK)
                now = await db_channel_configs.get_config(channel_id, pool=conn)
                if now is None:
                    raise projects.RequestError(projects.HTTP_404, f"channel '{channel_id}' not found")
                stored = await db_channel_configs.get_bot_token(channel_id, pool=conn)
                now_config = now.get("config") or {}
                final = config if "config" in data else now_config
                secret = None if removing else token if changing_token else stored
                same_identity = secret == stored and all(
                    (final.get(key) or "") == (now_config.get(key) or "")
                    for key in ("profile", "app_id", "bot_token_env")) and (
                        final.get("domain", "feishu") == now_config.get("domain", "feishu"))
                same_allowlist = kind != "lark" or "config" not in data or (
                    set(sender_ids("lark", final.get("allowed_open_ids"))) ==
                    set(sender_ids("lark", now_config.get("allowed_open_ids"))) and
                    (final.get("allowlist_app_id") or "") == (now_config.get("allowlist_app_id") or ""))
                # Explicit disable can work while authentication is broken, including full-config saves.
                # A changed sender set or dropped app binding still needs admission against the locked row.
                # Every other Lark save revalidates: profiles can change identity outside Looper.
                disabling_unchanged = data.get("enabled") is False and same_identity and same_allowlist
                if (kind in ("lark", "lark_bot") and not disabling_unchanged) or not same_identity:
                    env = builtin_env_token(final) if (
                        kind == "telegram" and channel_id in BUILTIN_CHANNEL_IDS and not secret) else ""
                    await refuse_same_bot(conn, kind, final, secret, env_token=env, exclude=channel_id)
            if token != SECRET_MASK:
                await db_channel_configs.set_bot_token(channel_id, None if removing else token, pool=conn)
            updated = await db_channel_configs.set_config(channel_id, data, pool=conn)
    except AllowlistError as exc:
        raise _bad(str(exc)) from None
    except projects.RequestError:
        raise
    except Exception as exc:
        raise projects.RequestError(HTTP_500, str(exc)) from None
    if updated is None:
        raise projects.RequestError(projects.HTTP_404, f"channel '{channel_id}' not found")
    return channel_view(updated)
