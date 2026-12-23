"""Operator-only multi-account OAuth login pool management (``/api/v1/provider_pool/*``)."""

from __future__ import annotations

from .. import account_pool, admission, pool_quota
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _array, _object, _BOOL, _INT, _NULL_STR, _STR
from ..ops import ErrorCode, PublicOpError
from ...db import provider_pool as db_pool

_NUMBER = {"type": ["number", "null"]}
_NULL_INT = {"type": ["integer", "null"]}
_QUOTA_GROUP = {"type": "string", "enum": ["all", "gemini", "3p"]}
_STATUS = {"type": "string", "enum": ["active", "paused", "signed_out"]}
_MUTABLE_STATUS = {"type": "string", "enum": ["active", "paused"]}
_AUTH_SLOT = {"type": "string", "enum": ["default", "legacy", "unified"]}
_OAUTH_STATE = {"type": "string", "enum": ["pending", "awaiting_auth", "completed", "failed"]}
_OAUTH_MODE = {"type": "string", "enum": ["browser", "code"]}
_PROVIDER_AUTH_MODE = {"type": "string", "enum": ["pool", "host"]}
_NON_EMPTY_STR = {"type": "string", "minLength": 1}

_OAUTH_POLL_RESULT = _object(
    {
        "job_id": _STR,
        "state": _OAUTH_STATE,
        "auth_url": _NULL_STR,
        "device_code": _NULL_STR,
        "account_id": _NULL_STR,
        "message": _STR,
        "error": _NULL_STR,
        "needs_code": _BOOL,
    },
    ["job_id", "state", "auth_url", "account_id", "message", "error"],
    closed=True,
)

POOL_COOLDOWN = _object(
    {
        "quota_group": _QUOTA_GROUP,
        "reason": _STR,
        "cooldown_until": _NULL_STR,
        "until_known": _BOOL,
        "backoff_step": _INT,
    },
    closed=True,
)
POOL_WINDOW = _object(
    {
        "window_name": _STR,
        "quota_group": _QUOTA_GROUP,
        "status": {"type": "string", "enum": ["allowed", "warning", "rejected"]},
        "utilization": _NUMBER,
        "resets_at": _NULL_STR,
        "window_minutes": _NULL_INT,
        "source": _STR,
        "observed_at": _NULL_STR,
    },
    closed=True,
)
POOL_ACCOUNT = _object(
    {
        "account_id": _STR,
        "provider_id": _STR,
        "runtime_type": {"type": "string", "enum": ["agy", "claude-code", "codex", "grok"]},
        "label": _STR,
        "email_hint": _STR,
        "auth_slot": _AUTH_SLOT,
        "status": _STATUS,
        "priority": _INT,
        "last_used_at": _NULL_STR,
        "last_quota_polled_at": _NULL_STR,
        "last_error": _STR,
        "created_at": _NULL_STR,
        "cooldowns": _array(POOL_COOLDOWN),
        "windows": _array(POOL_WINDOW),
    },
    closed=True,
)

SCHEMAS = {
    "ProviderPoolCooldown": POOL_COOLDOWN,
    "ProviderPoolWindow": POOL_WINDOW,
    "ProviderPoolAccount": POOL_ACCOUNT,
}
RESULTS: dict[str, dict] = {}


def _op(action, summary, request, result, *, risk="write", credential_write=False, level=ActionLevel.INSIDE):
    return Operation(
        "provider_pool." + action,
        "POST",
        "/api/v1/provider_pool/" + action,
        summary,
        summary,
        request,
        result,
        risk=risk,
        operator_only=True,
        credential_write=credential_write,
        level=level,
    )


OPERATIONS = (
    _op(
        "list",
        "List pooled OAuth login accounts with quota windows and cooldowns; operator only.",
        _object({"provider_id": _STR}, [], closed=True),
        _object(
            {
                "accounts": _array(POOL_ACCOUNT),
                "modes": {"type": "object", "additionalProperties": _PROVIDER_AUTH_MODE},
            },
            ["accounts"],
            closed=True,
        ),
        risk="read",
        credential_write=False,
        level=ActionLevel.INSIDE,
    ),
    _op(
        "import_host",
        "Import the host machine's currently logged-in OAuth credential into the provider pool; operator only.",
        _object(
            {"provider_id": _STR, "label": _NULL_STR, "priority": _INT},
            ["provider_id"],
            closed=True,
        ),
        _object({"account": POOL_ACCOUNT, "imported_from": _STR}, closed=True),
        risk="write",
        credential_write=True,
        level=ActionLevel.INSIDE,
    ),
    _op(
        "import_credential",
        "Enroll a pooled OAuth account from an explicit credential JSON payload; operator only.",
        _object(
            {
                "provider_id": _STR,
                "label": _STR,
                "priority": _INT,
                "credential_json": {**_STR, "writeOnly": True},
            },
            ["provider_id", "label", "credential_json"],
            closed=True,
        ),
        _object({"account": POOL_ACCOUNT}, closed=True),
        risk="write",
        credential_write=True,
        level=ActionLevel.INSIDE,
    ),
    _op(
        "update",
        "Update a pooled account's label, priority or active/paused status; operator only.",
        _object(
            {
                "account_id": _STR,
                "label": _STR,
                "priority": _INT,
                "status": _MUTABLE_STATUS,
            },
            ["account_id"],
            closed=True,
        ),
        _object({"account": POOL_ACCOUNT}, closed=True),
        risk="write",
        credential_write=True,
        level=ActionLevel.INSIDE,
    ),
    _op(
        "remove",
        "Remove a pooled OAuth account and wipe its isolated credential files; operator only.",
        _object({"account_id": _STR}, ["account_id"], closed=True),
        _object({"deleted": _STR}, closed=True),
        risk="high",
        credential_write=True,
        level=ActionLevel.INSIDE,
    ),
    _op(
        "poll_usage",
        "Immediately poll quota windows and login health for one account or a provider's pool; operator only.",
        _object({"provider_id": _STR, "account_id": _STR}, [], closed=True),
        _object({"accounts": _array(POOL_ACCOUNT)}, closed=True),
        risk="write",
        credential_write=False,
        level=ActionLevel.INSIDE,
    ),
    _op(
        "clear_cooldown",
        "Clear active rate-limit cooldowns for a pooled account; operator only.",
        _object({"account_id": _STR, "quota_group": _QUOTA_GROUP}, ["account_id"], closed=True),
        _object({"account": POOL_ACCOUNT}, closed=True),
        risk="write",
        credential_write=False,
        level=ActionLevel.INSIDE,
    ),
    _op(
        "oauth_start",
        "Start an isolated background OAuth login flow for a provider pool; operator only.",
        _object(
            {"provider_id": _NON_EMPTY_STR, "label": _NULL_STR, "priority": _INT, "mode": _OAUTH_MODE},
            ["provider_id"],
            closed=True,
        ),
        _object(
            {
                "job_id": _STR,
                "provider_id": _STR,
                "runtime_type": {"type": "string", "enum": ["agy", "claude-code", "codex", "grok"]},
                "state": _OAUTH_STATE,
                "auth_url": _NULL_STR,
                "device_code": _NULL_STR,
                "message": _STR,
                "needs_code": _BOOL,
            },
            ["job_id", "provider_id", "runtime_type", "state", "auth_url", "message"],
            closed=True,
        ),
        risk="write",
        credential_write=True,
        level=ActionLevel.MACHINE,
    ),
    _op(
        "oauth_poll",
        "Poll status of a background isolated OAuth login job; operator only.",
        _object({"job_id": _NON_EMPTY_STR}, ["job_id"], closed=True),
        _OAUTH_POLL_RESULT,
        risk="read",
        credential_write=False,
        level=ActionLevel.INSIDE,
    ),
    _op(
        "oauth_submit_code",
        "Submit an OAuth authorization code to a waiting code-mode isolated login job; operator only.",
        _object(
            {"job_id": _NON_EMPTY_STR, "code": {**_NON_EMPTY_STR, "writeOnly": True}},
            ["job_id", "code"],
            closed=True,
        ),
        _OAUTH_POLL_RESULT,
        risk="write",
        credential_write=True,
        level=ActionLevel.INSIDE,
    ),
    _op(
        "pin_session_account",
        "Pin or clear a preferred pooled OAuth account for a session; operator only.",
        _object({"session_key": _NON_EMPTY_STR, "account_id": _NULL_STR}, ["session_key"], closed=True),
        _object({"session_key": _STR, "account_id": _NULL_STR}, closed=True),
        risk="write",
        credential_write=False,
        level=ActionLevel.INSIDE,
    ),
    _op(
        "get_session_account",
        "Get the pinned pooled OAuth account for a session; operator only.",
        _object({"session_key": _NON_EMPTY_STR}, ["session_key"], closed=True),
        _object({"session_key": _STR, "account_id": _NULL_STR}, closed=True),
        risk="read",
        credential_write=False,
        level=ActionLevel.INSIDE,
    ),
    _op(
        "bind_profile_account",
        "Bind or clear a preferred pooled OAuth account for an Agent Profile; operator only.",
        _object({"profile_id": _NON_EMPTY_STR, "account_id": _NULL_STR}, ["profile_id"], closed=True),
        _object({"profile_id": _STR, "account_id": _NULL_STR}, closed=True),
        risk="write",
        credential_write=False,
        level=ActionLevel.INSIDE,
    ),
    _op(
        "profile_bindings",
        "List preferred pooled OAuth account bindings for Agent Profiles; operator only.",
        _object({}, [], closed=True),
        _object({"bindings": {"type": "object", "additionalProperties": _STR}}, closed=True),
        risk="read",
        credential_write=False,
        level=ActionLevel.INSIDE,
    ),
    _op(
        "modes",
        "List per-provider OAuth credential modes ('host' to reuse host CLI login vs 'pool' for isolated accounts); operator only.",
        _object({}, [], closed=True),
        _object({"modes": {"type": "object", "additionalProperties": _PROVIDER_AUTH_MODE}}, closed=True),
        risk="read",
        credential_write=False,
        level=ActionLevel.INSIDE,
    ),
    _op(
        "set_mode",
        "Set whether an OAuth CLI provider reuses the host machine's default OAuth CLI login ('host') or uses the isolated account pool ('pool'); operator only.",
        _object({"provider_id": _NON_EMPTY_STR, "mode": _PROVIDER_AUTH_MODE}, ["provider_id", "mode"], closed=True),
        _object(
            {
                "provider_id": _STR,
                "mode": _PROVIDER_AUTH_MODE,
                "modes": {"type": "object", "additionalProperties": _PROVIDER_AUTH_MODE},
            },
            closed=True,
        ),
        risk="write",
        credential_write=False,
        level=ActionLevel.INSIDE,
    ),
)


async def impact(server, operation, arguments, principal, headers):
    return "Remove the selected pooled login account and delete its isolated credential files?"


async def run(server, operation, arguments, principal, headers):
    action = operation.operation_id.rsplit(".", 1)[1]
    runtime_root = getattr(server, "_runtime_root", None)
    try:
        if action == "list":
            accounts = await account_pool.build_account_views(provider_id=arguments.get("provider_id"))
            modes = await account_pool.load_provider_auth_modes()
            return {"accounts": accounts, "modes": modes}

        if action == "import_host":
            row, imported_from = await account_pool.import_host_credential(
                arguments["provider_id"],
                label=arguments.get("label"),
                priority=int(arguments.get("priority", 100)),
                runtime_root=runtime_root,
            )
            pool_quota.schedule_poll_account(row["account_id"], runtime_root=runtime_root, force=True)
            views = await account_pool.build_account_views(account_id=row["account_id"])
            return {"account": views[0], "imported_from": imported_from}

        if action == "import_credential":
            row = await account_pool.import_raw_credential(
                arguments["provider_id"],
                arguments["credential_json"],
                label=arguments["label"],
                priority=int(arguments.get("priority", 100)),
                runtime_root=runtime_root,
            )
            pool_quota.schedule_poll_account(row["account_id"], runtime_root=runtime_root, force=True)
            views = await account_pool.build_account_views(account_id=row["account_id"])
            return {"account": views[0]}

        if action == "update":
            updated = await db_pool.update_account(
                arguments["account_id"],
                label=arguments.get("label"),
                priority=arguments.get("priority"),
                status=arguments.get("status"),
            )
            if updated is None:
                raise PublicOpError(ErrorCode.NOT_FOUND, "pool account not found")
            views = await account_pool.build_account_views(account_id=updated["account_id"])
            return {"account": views[0]}

        if action == "remove":
            deleted = await account_pool.remove_account(arguments["account_id"], runtime_root=runtime_root)
            return {"deleted": deleted["account_id"]}

        if action == "poll_usage":
            await pool_quota.poll_provider_accounts(
                provider_id=arguments.get("provider_id"),
                account_id=arguments.get("account_id"),
                runtime_root=runtime_root,
            )
            accounts = await account_pool.build_account_views(
                provider_id=arguments.get("provider_id"),
                account_id=arguments.get("account_id"),
            )
            return {"accounts": accounts}

        if action == "oauth_start":
            return await account_pool.start_oauth_login(
                arguments["provider_id"],
                label=arguments.get("label"),
                priority=int(arguments.get("priority", 100)),
                mode=arguments.get("mode") or "browser",
                runtime_root=runtime_root,
            )

        if action == "oauth_poll":
            return account_pool.poll_oauth_login(arguments["job_id"])

        if action == "oauth_submit_code":
            return await account_pool.submit_oauth_code(
                arguments["job_id"],
                arguments["code"],
            )

        if action == "pin_session_account":
            session_key = arguments["session_key"].strip()
            raw_account_id = arguments.get("account_id")
            account_id = raw_account_id.strip() if isinstance(raw_account_id, str) and raw_account_id.strip() else None
            if account_id is not None and account_id != account_pool.HOST_LOGIN_ACCOUNT_ID:
                row = await db_pool.get_account(account_id)
                if row is None:
                    raise PublicOpError(ErrorCode.NOT_FOUND, "pool account not found")
            pinned = await account_pool.pin_session_account(session_key, account_id)
            managers = getattr(server, "_managers", None)
            if managers is not None and hasattr(managers, "rotate_session_account"):
                try:
                    await managers.rotate_session_account(session_key)
                except Exception:
                    pass
            return {"session_key": session_key, "account_id": pinned}

        if action == "get_session_account":
            session_key = arguments["session_key"].strip()
            return {"session_key": session_key, "account_id": await account_pool.load_pinned_account(session_key)}

        if action == "bind_profile_account":
            profile_id = arguments["profile_id"].strip()
            raw_account_id = arguments.get("account_id")
            account_id = raw_account_id.strip() if isinstance(raw_account_id, str) and raw_account_id.strip() else None
            if account_id is not None and account_id != account_pool.HOST_LOGIN_ACCOUNT_ID:
                row = await db_pool.get_account(account_id)
                if row is None:
                    raise PublicOpError(ErrorCode.NOT_FOUND, "pool account not found")
            bound = await account_pool.bind_profile_account(profile_id, account_id)
            managers = getattr(server, "_managers", None)
            if managers is not None and hasattr(managers, "rotate_provider_accounts"):
                try:
                    await managers.rotate_provider_accounts("")
                except Exception:
                    pass
            return {"profile_id": profile_id, "account_id": bound}

        if action == "profile_bindings":
            return {"bindings": await account_pool.load_profile_bindings()}

        if action == "modes":
            return {"modes": await account_pool.load_provider_auth_modes()}

        if action == "set_mode":
            provider_id = arguments["provider_id"].strip()
            mode = await account_pool.set_provider_auth_mode(provider_id, arguments["mode"])
            managers = getattr(server, "_managers", None)
            if managers is not None and hasattr(managers, "rotate_provider_accounts"):
                try:
                    await managers.rotate_provider_accounts(provider_id)
                except Exception:
                    pass
            return {
                "provider_id": provider_id,
                "mode": mode,
                "modes": await account_pool.load_provider_auth_modes(),
            }

        # clear_cooldown
        account_id = arguments["account_id"]
        row = await db_pool.get_account(account_id)
        if row is None:
            raise PublicOpError(ErrorCode.NOT_FOUND, "pool account not found")
        await db_pool.clear_cooldowns(account_id, quota_group=arguments.get("quota_group"))
        if admission.enabled():
            try:
                await admission.transition(row["provider_id"], admission.OperatorClear())
            except Exception:
                pass
        views = await account_pool.build_account_views(account_id=account_id)
        return {"account": views[0]}
    except PublicOpError:
        raise
    except account_pool.AccountPoolError as exc:
        msg = str(exc)
        if "not found" in msg:
            raise PublicOpError(ErrorCode.NOT_FOUND, msg) from None
        raise PublicOpError(ErrorCode.INVALID, msg) from None
    except ValueError:
        raise PublicOpError(ErrorCode.INVALID, "invalid provider pool request") from None
