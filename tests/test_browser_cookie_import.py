"""Tests for Mode A controlled domain-scoped cookie import validation and 0o600 storage."""

from __future__ import annotations

import asyncio
import json
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from looper.agents import api_v1, browser_cookie_import, mobile_auth
from looper.agents.browser import browser_settings
from looper.agents.ops import ErrorCode, PublicOpError


@pytest.fixture(autouse=True)
def _enable_browser_v1(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(browser_settings, "_enabled", True)
    api_v1._default_document.cache_clear()
    api_v1._index.cache_clear()
    try:
        yield
    finally:
        api_v1._default_document.cache_clear()
        api_v1._index.cache_clear()


def _sample_cookies() -> list[dict]:
    return [
        {
            "name": "session_id",
            "value": "SUPER_SECRET_TOKEN_ALPHA_999",
            "domain": ".app.example.com",
            "path": "/",
            "httpOnly": True,
            "secure": True,
            "sameSite": "Lax",
        },
        {
            "name": "csrf_token",
            "value": "SUPER_SECRET_CSRF_BETA_888",
            "domain": "app.example.com",
            "path": "/",
            "httpOnly": False,
            "secure": True,
            "sameSite": "Strict",
        },
    ]


@pytest.mark.parametrize(
    "bad_allowlist",
    [
        [],
        [""],
        ["   "],
        ["*"],
        ["*.example.com"],
        ["app.*.example.com"],
        [".example.com"],
        ["example.com."],
        ["https://app.example.com"],
        ["app.example.com:8443"],
        ["app.example.com/path"],
        ["intranet"],
        ["bad host.com"],
    ],
)
def test_validate_and_save_refuse_wildcards_empty_and_malformed_allowlists(
    tmp_path: Path, bad_allowlist: list[str],
) -> None:
    cookies = _sample_cookies()
    res = browser_cookie_import.validate_cookie_import(bad_allowlist, cookies)
    assert res["valid"] is False
    assert len(res["errors"]) >= 1
    serialized = json.dumps(res)
    assert "SUPER_SECRET_TOKEN_ALPHA_999" not in serialized
    assert "SUPER_SECRET_CSRF_BETA_888" not in serialized

    with pytest.raises(PublicOpError) as exc_info:
        browser_cookie_import.save_cookie_import(bad_allowlist, cookies, runtime_root=tmp_path)
    assert exc_info.value.code is ErrorCode.INVALID
    assert "SUPER_SECRET_TOKEN_ALPHA_999" not in str(exc_info.value)


def test_validate_and_save_refuse_cookies_outside_allowlist_and_never_echo_values(tmp_path: Path) -> None:
    cookies = [
        {
            "name": "ok_cookie",
            "value": "SECRET_VAL_ONE",
            "domain": "app.example.com",
        },
        {
            "name": "rogue_cookie",
            "value": "SECRET_VAL_ROGUE",
            "domain": "evil.example.net",
        },
        {
            "name": "parent_cookie",
            "value": "SECRET_VAL_PARENT",
            "domain": ".example.com",
        },
        {
            "name": "wild_cookie",
            "value": "SECRET_VAL_WILD",
            "domain": "*.app.example.com",
        },
    ]
    res = browser_cookie_import.validate_cookie_import(["app.example.com"], cookies)
    assert res["valid"] is False
    assert len(res["errors"]) == 3
    joined = json.dumps(res)
    for secret in ("SECRET_VAL_ONE", "SECRET_VAL_ROGUE", "SECRET_VAL_PARENT", "SECRET_VAL_WILD"):
        assert secret not in joined

    with pytest.raises(PublicOpError) as exc_info:
        browser_cookie_import.save_cookie_import(["app.example.com"], cookies, runtime_root=tmp_path)
    assert exc_info.value.code is ErrorCode.INVALID
    for secret in ("SECRET_VAL_ONE", "SECRET_VAL_ROGUE", "SECRET_VAL_PARENT", "SECRET_VAL_WILD"):
        assert secret not in str(exc_info.value)

    # Nothing persisted on failed save.
    assert browser_cookie_import.list_imported_cookies(runtime_root=tmp_path) == {"domains": []}


def test_save_list_clear_0600_permissions_and_redacted_responses(tmp_path: Path) -> None:
    cookies = [
        *_sample_cookies(),
        {
            "name": "api_sid",
            "value": "SUPER_SECRET_API_GAMMA_777",
            "domain": "api.example.com",
            "path": "/v1",
            "httpOnly": True,
            "secure": True,
            "sameSite": "Strict",
        },
    ]
    origins = [
        {
            "origin": "https://app.example.com",
            "localStorage": [{"name": "auth_state", "value": "SUPER_SECRET_LOCAL_STORAGE_555"}],
        }
    ]

    val = browser_cookie_import.validate_cookie_import(
        ["app.example.com", "api.example.com"],
        cookies,
        origins=origins,
    )
    assert val["valid"] is True
    assert val["total_cookies"] == 3
    assert val["errors"] == []
    api_v1.validate_arguments(api_v1.find("POST", "/api/v1/browser/cookie_import_validate").result, val)

    saved = browser_cookie_import.save_cookie_import(
        ["app.example.com", "api.example.com"],
        cookies,
        origins=origins,
        runtime_root=tmp_path,
    )
    api_v1.validate_arguments(api_v1.find("POST", "/api/v1/browser/cookie_import_save").result, saved)
    assert saved["saved"] is True
    assert saved["total_cookies"] == 3
    assert [d["domain"] for d in saved["domains"]] == ["api.example.com", "app.example.com"]

    # Check 0o700 directory and 0o600 per-domain file modes.
    store_dir = tmp_path / "browser" / "cookies"
    assert stat.S_IMODE(store_dir.stat().st_mode) == 0o700
    for domain in ("app.example.com", "api.example.com"):
        path = store_dir / f"{domain}.json"
        assert path.is_file()
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    # List returns metadata only; raw values never appear anywhere.
    listed = browser_cookie_import.list_imported_cookies(runtime_root=tmp_path)
    api_v1.validate_arguments(api_v1.find("POST", "/api/v1/browser/cookie_import_list").result, listed)
    assert len(listed["domains"]) == 2
    by_domain = {d["domain"]: d for d in listed["domains"]}
    assert by_domain["app.example.com"]["count"] == 2
    assert by_domain["app.example.com"]["cookie_names"] == ["csrf_token", "session_id"]
    assert by_domain["app.example.com"]["origin_count"] == 1
    assert by_domain["app.example.com"]["updated_at"]
    assert by_domain["api.example.com"]["count"] == 1
    assert by_domain["api.example.com"]["cookie_names"] == ["api_sid"]

    for payload in (val, saved, listed):
        dumped = json.dumps(payload)
        assert "SUPER_SECRET_TOKEN_ALPHA_999" not in dumped
        assert "SUPER_SECRET_CSRF_BETA_888" not in dumped
        assert "SUPER_SECRET_API_GAMMA_777" not in dumped
        assert "SUPER_SECRET_LOCAL_STORAGE_555" not in dumped

    # Internal Mode A loader retrieves full storage state for one domain.
    state = browser_cookie_import.load_domain_storage_state("app.example.com", runtime_root=tmp_path)
    assert state is not None
    assert len(state["cookies"]) == 2
    assert len(state["origins"]) == 1

    # Clear single domain.
    cleared_one = browser_cookie_import.clear_imported_cookies(domain="api.example.com", runtime_root=tmp_path)
    api_v1.validate_arguments(api_v1.find("POST", "/api/v1/browser/cookie_import_clear").result, cleared_one)
    assert cleared_one == {"cleared_domains": ["api.example.com"]}
    assert [d["domain"] for d in browser_cookie_import.list_imported_cookies(runtime_root=tmp_path)["domains"]] == [
        "app.example.com"
    ]

    # Clear all remaining domains.
    cleared_all = browser_cookie_import.clear_imported_cookies(runtime_root=tmp_path)
    assert cleared_all == {"cleared_domains": ["app.example.com"]}
    assert browser_cookie_import.list_imported_cookies(runtime_root=tmp_path) == {"domains": []}


def test_refuses_symlinked_cookie_store_and_origin_outside_allowlist(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    browser_dir = tmp_path / "browser"
    browser_dir.mkdir()
    (browser_dir / "cookies").symlink_to(outside)

    with pytest.raises(PublicOpError) as sym_exc:
        browser_cookie_import.save_cookie_import(["app.example.com"], _sample_cookies(), runtime_root=tmp_path)
    assert sym_exc.value.code is ErrorCode.INVALID
    assert list(outside.iterdir()) == []

    # Origin host not in allowlist must be refused.
    bad_origin = browser_cookie_import.validate_cookie_import(
        ["app.example.com"],
        [],
        origins=[{"origin": "https://other.example.com", "localStorage": [{"name": "k", "value": "SECRET_LS"}]}],
    )
    assert bad_origin["valid"] is False
    assert "SECRET_LS" not in json.dumps(bad_origin)


def test_v1_domain_dispatch_credential_write_and_mobile_read_only_denial(tmp_path: Path) -> None:
    val_op = api_v1.find("POST", "/api/v1/browser/cookie_import_validate")
    save_op = api_v1.find("POST", "/api/v1/browser/cookie_import_save")
    list_op = api_v1.find("POST", "/api/v1/browser/cookie_import_list")
    clear_op = api_v1.find("POST", "/api/v1/browser/cookie_import_clear")
    assert all(op is not None for op in (val_op, save_op, list_op, clear_op))
    assert val_op.operator_only and val_op.credential_write
    assert save_op.operator_only and save_op.credential_write
    assert list_op.operator_only and not list_op.credential_write
    assert clear_op.operator_only and not clear_op.credential_write

    assert mobile_auth.is_read_only_allowed(val_op) is False
    assert mobile_auth.is_read_only_allowed(save_op) is False
    assert mobile_auth.is_read_only_allowed(clear_op) is False
    assert mobile_auth.is_read_only_allowed(list_op) is True

    server = SimpleNamespace(_runtime_root=tmp_path)
    domain = api_v1.domain_for(save_op)
    args = {"allowed_domains": ["app.example.com"], "cookies": _sample_cookies()}

    v = asyncio.run(domain.run(server, val_op, args, api_v1.OPERATOR, {}))
    assert v["valid"] is True
    s = asyncio.run(domain.run(server, save_op, args, api_v1.OPERATOR, {}))
    assert s["saved"] is True
    listed = asyncio.run(domain.run(server, list_op, {}, api_v1.OPERATOR, {}))
    assert len(listed["domains"]) == 1 and listed["domains"][0]["domain"] == "app.example.com"
    cleared = asyncio.run(domain.run(server, clear_op, {"domain": "app.example.com"}, api_v1.OPERATOR, {}))
    assert cleared == {"cleared_domains": ["app.example.com"]}


def test_cookie_import_v1_operations_hidden_when_browser_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser_settings, "_enabled", False)
    api_v1._default_document.cache_clear()
    api_v1._index.cache_clear()
    try:
        assert api_v1.find("POST", "/api/v1/browser/cookie_import_validate") is None
        assert api_v1.find("POST", "/api/v1/browser/cookie_import_save") is None
        assert api_v1.find("POST", "/api/v1/browser/cookie_import_list") is None
        assert api_v1.find("POST", "/api/v1/browser/cookie_import_clear") is None
        assert all("cookie_import" not in op.operation_id for op in api_v1.operations())
    finally:
        api_v1._default_document.cache_clear()
        api_v1._index.cache_clear()
