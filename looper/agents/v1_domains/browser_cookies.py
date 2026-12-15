"""Operator-only Mode A domain-scoped cookie import validation and 0o600 store."""

from __future__ import annotations

import asyncio

from .. import browser_cookie_import
from ..action_levels import ActionLevel
from ..api_v1 import Operation, _BOOL, _INT, _NULL_STR, _STR, _array, _object
from ..ops import optional_capabilities

ENABLED_BY = optional_capabilities.browser_v1_enabled

_NUM = {"type": "number"}

_COOKIE_INPUT = _object(
    {
        "name": {**_STR, "minLength": 1, "maxLength": browser_cookie_import.MAX_COOKIE_NAME_LEN},
        "value": {**_STR, "maxLength": browser_cookie_import.MAX_COOKIE_VALUE_LEN},
        "domain": {**_STR, "minLength": 1, "maxLength": 254},
        "path": {**_STR, "minLength": 1, "maxLength": browser_cookie_import.MAX_COOKIE_PATH_LEN},
        "expires": _NUM,
        "httpOnly": _BOOL,
        "secure": _BOOL,
        "sameSite": {**_STR, "enum": ["Strict", "Lax", "None"]},
    },
    ["name", "value", "domain"],
    closed=True,
)

_ORIGIN_STORAGE_ITEM = _object(
    {
        "name": _STR,
        "value": _STR,
    },
    ["name", "value"],
    closed=True,
)

_ORIGIN_INPUT = _object(
    {
        "origin": {**_STR, "minLength": 1},
        "localStorage": {
            **_array(_ORIGIN_STORAGE_ITEM),
            "maxItems": browser_cookie_import.MAX_STORAGE_ITEMS_PER_ORIGIN,
        },
    },
    ["origin"],
    closed=True,
)

_IMPORT_REQUEST = _object(
    {
        "allowed_domains": {
            **_array(_STR),
            "maxItems": browser_cookie_import.MAX_ALLOWED_DOMAINS,
        },
        "cookies": {
            **_array(_COOKIE_INPUT),
            "maxItems": browser_cookie_import.MAX_COOKIES_PER_IMPORT,
        },
        "origins": {
            **_array(_ORIGIN_INPUT),
            "maxItems": browser_cookie_import.MAX_ORIGINS_PER_IMPORT,
        },
    },
    ["allowed_domains", "cookies"],
    closed=True,
)

_VALIDATE_DOMAIN_SUMMARY = _object(
    {
        "domain": _STR,
        "count": _INT,
        "cookie_names": _array(_STR),
        "origin_count": _INT,
    },
    closed=True,
)

_STORED_DOMAIN_SUMMARY = _object(
    {
        "domain": _STR,
        "count": _INT,
        "cookie_names": _array(_STR),
        "origin_count": _INT,
        "updated_at": _STR,
    },
    closed=True,
)

RESULTS = {}
OPERATIONS = (
    Operation(
        "browser.cookie_import_validate",
        "POST",
        "/api/v1/browser/cookie_import_validate",
        "Validate a domain-scoped Mode A cookie import payload.",
        "Validate a domain-scoped Mode A cookie import payload. Refuses wildcards, empty domains, "
        "and cookies outside allowed_domains without persisting or echoing raw cookie values.",
        _IMPORT_REQUEST,
        _object(
            {
                "valid": _BOOL,
                "allowed_domains": _array(_STR),
                "domains": _array(_VALIDATE_DOMAIN_SUMMARY),
                "total_cookies": _INT,
                "errors": _array(_STR),
            },
            closed=True,
        ),
        risk="read",
        operator_only=True,
        credential_write=True,
        # Validates operator-supplied cookie credentials for Mode A browser verification on this machine.
        level=ActionLevel.MACHINE,
    ),
    Operation(
        "browser.cookie_import_save",
        "POST",
        "/api/v1/browser/cookie_import_save",
        "Save validated domain-scoped cookies for Mode A browser verification.",
        "Save validated domain-scoped cookies for Mode A browser verification. Persists per-domain "
        "cookie sets with 0o600 permissions under the runtime data directory and returns redacted metadata only.",
        _IMPORT_REQUEST,
        _object(
            {
                "saved": _BOOL,
                "allowed_domains": _array(_STR),
                "domains": _array(_STORED_DOMAIN_SUMMARY),
                "total_cookies": _INT,
            },
            closed=True,
        ),
        risk="write",
        operator_only=True,
        credential_write=True,
        # Persists 0o600 per-domain cookie sets under the runtime data directory.
        level=ActionLevel.MACHINE,
    ),
    Operation(
        "browser.cookie_import_list",
        "POST",
        "/api/v1/browser/cookie_import_list",
        "List stored Mode A browser cookie domains without raw values.",
        "List stored Mode A browser cookie domains without raw values. Returns only domain, cookie count, "
        "cookie names, origin count, and updated timestamp.",
        _object({}, closed=True),
        _object(
            {
                "domains": _array(_STORED_DOMAIN_SUMMARY),
            },
            closed=True,
        ),
        risk="read",
        operator_only=True,
        # Lists redacted per-domain cookie metadata from the local runtime data directory.
        level=ActionLevel.MACHINE,
    ),
    Operation(
        "browser.cookie_import_clear",
        "POST",
        "/api/v1/browser/cookie_import_clear",
        "Clear stored Mode A browser cookie sets.",
        "Clear stored Mode A browser cookie sets. Deletes one explicit domain's cookie store or all "
        "stored domains when domain is omitted.",
        _object(
            {
                "domain": _NULL_STR,
            },
            [],
            closed=True,
        ),
        _object(
            {
                "cleared_domains": _array(_STR),
            },
            closed=True,
        ),
        risk="write",
        operator_only=True,
        # Deletes stored Mode A cookie files from the local runtime data directory.
        level=ActionLevel.MACHINE,
    ),
)


async def run(server, operation, arguments, principal, headers):
    op_id = operation.operation_id
    runtime_root = getattr(server, "_runtime_root", None) if server is not None else None
    if op_id == "browser.cookie_import_validate":
        return browser_cookie_import.validate_cookie_import(
            arguments["allowed_domains"],
            arguments["cookies"],
            origins=arguments.get("origins", ()),
        )
    if op_id == "browser.cookie_import_save":
        return await asyncio.to_thread(
            browser_cookie_import.save_cookie_import,
            arguments["allowed_domains"],
            arguments["cookies"],
            origins=arguments.get("origins", ()),
            runtime_root=runtime_root,
        )
    if op_id == "browser.cookie_import_list":
        return await asyncio.to_thread(
            browser_cookie_import.list_imported_cookies,
            runtime_root=runtime_root,
        )
    if op_id == "browser.cookie_import_clear":
        return await asyncio.to_thread(
            browser_cookie_import.clear_imported_cookies,
            domain=arguments.get("domain"),
            runtime_root=runtime_root,
        )
    raise ValueError(f"unknown operation: {op_id}")
