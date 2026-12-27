"""Tests for browser telemetry, intercept rules, verification evidence, router, CLI, and v1 endpoints."""

from __future__ import annotations

import asyncio
import json
import stat
from pathlib import Path
from typing import Any

import pytest

from looper import cli
from looper.agents import api_v1, mobile_auth
from looper.agents.browser import browser_settings, cli_commands, tools as browser_tools
from looper.agents.browser.driver import FakeBrowserDriver, FakePage
from looper.agents.browser.embedded_driver import ElectronBridgeConfig, EmbeddedBrowserRouter
from looper.agents.browser.policy import ElementFacts
from looper.agents.browser.telemetry import (
    MAX_CONSOLE_BUFFER,
    MAX_NETWORK_BUFFER,
    TabTelemetryStore,
    redact_headers,
    redact_secrets_in_text,
    strip_sensitive_query,
    validate_intercept_rule,
)
from looper.agents.browser.verifier import run_verification
from looper.agents.v1_domains import browser_embedded


def test_telemetry_redaction_and_ring_buffer_caps() -> None:
    assert "[redacted]" in strip_sensitive_query("https://app.test/api?token=secret123&page=2")
    assert "secret123" not in strip_sensitive_query("https://app.test/api?token=secret123&page=2")
    assert "page=2" in strip_sensitive_query("https://app.test/api?token=secret123&page=2")

    redacted = redact_secrets_in_text("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig\nCookie: sid=abc123")
    assert "eyJhbGci" not in redacted
    assert "sid=abc123" not in redacted

    headers = redact_headers({"Authorization": "Bearer supersecret", "Accept": "application/json", "X-Api-Key": "k123"})
    assert headers["Authorization"] == "[redacted]"
    assert headers["X-Api-Key"] == "[redacted]"
    assert headers["Accept"] == "application/json"

    store = TabTelemetryStore(max_console=5, max_network=5)
    for idx in range(1, 9):
        store.record_console("tab-1", level="error" if idx % 2 == 0 else "log", message_text=f"msg-{idx}")
        store.record_network(
            "tab-1",
            method="GET",
            url=f"https://app.test/item/{idx}?api_key=leak{idx}",
            status_code=500 if idx % 2 == 0 else 200,
            response_mime="application/json",
            body_preview=f'{{"err":"fail-{idx}"}}',
        )
    c_all = store.get_console("tab-1")
    n_all = store.get_network("tab-1")
    assert len(c_all) == 5 and c_all[0].seq == 4 and c_all[-1].seq == 8
    assert len(n_all) == 5 and n_all[0].seq == 4 and n_all[-1].seq == 8
    # 200 responses must NOT retain body_preview; >= 400 text responses do.
    for entry in n_all:
        assert "leak" not in entry.url
        if entry.status_code == 200:
            assert entry.body_preview == ""
        else:
            assert "fail-" in entry.body_preview
    assert MAX_CONSOLE_BUFFER == 500 and MAX_NETWORK_BUFFER == 500


def test_intercept_validation_forbids_sso_and_non_allowlisted_hosts() -> None:
    # SSO hosts are always forbidden, even if somehow listed in allowed_hosts.
    for bad_url in (
        "https://accounts.google.com/o/oauth2/token",
        "https://sso.company.test/login",
        "https://login.example.com/auth",
    ):
        with pytest.raises(ValueError, match="(?i)forbidden"):
            validate_intercept_rule(
                tab_id="tab-1",
                url_pattern=bad_url,
                action="block",
                allowed_hosts=("accounts.google.com", "sso.company.test", "login.example.com"),
            )

    # Non-allowlisted host is rejected when enforce_allowlist=True.
    with pytest.raises(ValueError, match="allowed_hosts"):
        validate_intercept_rule(
            tab_id="tab-1",
            url_pattern="https://evil.test/api/*",
            action="block",
            allowed_hosts=("app.test",),
        )

    # Delay bounds enforced (1..10000ms).
    with pytest.raises(ValueError, match="delay_ms"):
        validate_intercept_rule(
            tab_id="tab-1",
            url_pattern="https://app.test/api/*",
            action="delay",
            delay_ms=15_000,
            allowed_hosts=("app.test",),
        )

    # Valid mock rule matches and increments hit_count; tab close clears rules.
    driver = FakeBrowserDriver({"https://app.test/": FakePage(url="https://app.test/", title="App")})

    async def _exercise() -> None:
        nav = await driver.open_tab("sess", "https://app.test/")
        rule = validate_intercept_rule(
            tab_id=nav.tab_id,
            url_pattern="https://app.test/api/*",
            action="mock",
            status_code=503,
            response_body='{"degraded":true}',
            allowed_hosts=("app.test",),
        )
        await driver.set_intercept_rule("sess", nav.tab_id, rule)
        net = driver.emit_network(nav.tab_id, method="GET", url="https://app.test/api/items")
        assert net.status_code == 503
        assert net.intercepted_by == rule.rule_id
        assert '"degraded":true' in net.body_preview
        assert (await driver.list_intercept_rules("sess", nav.tab_id))[0].hit_count == 1
        await driver.close_tab("sess", nav.tab_id)
        assert driver.telemetry.list_rules(nav.tab_id) == []

    asyncio.run(_exercise())


def test_electron_bridge_rejects_non_loopback_and_router_falls_back() -> None:
    with pytest.raises(ValueError, match="loopback"):
        ElectronBridgeConfig(base_url="http://192.168.1.50:9999", bearer_token="a" * 24)
    with pytest.raises(ValueError, match="Bearer token"):
        ElectronBridgeConfig(base_url="http://127.0.0.1:9999", bearer_token="short")

    driver = FakeBrowserDriver({"https://app.test/": FakePage(url="https://app.test/", title="App")})
    router = EmbeddedBrowserRouter(driver, electron_bridge=None)

    async def _exercise() -> None:
        opened = await router.open_embedded_tab(
            tab_id="ebt_112233445566",
            worktree_key="wt-1",
            session_key="sess-1",
            profile_id="default",
            url="https://app.test/",
        )
        assert opened["backend_kind"] == "playwright"
        frame = await router.capture_frame("ebt_112233445566")
        assert frame["media_type"] == "image/png" and frame["image_base64"]
        await router.close_embedded_tab("ebt_112233445566")
        assert router.get_route("ebt_112233445566") is None

    asyncio.run(_exercise())


def test_verifier_pass_fail_and_0o600_evidence_files(tmp_path: Path) -> None:
    page = FakePage(
        url="http://127.0.0.1:3000/home",
        title="Home",
        elements=[ElementFacts(ref="e1", role="button", tag="button", name="Save")],
    )
    driver = FakeBrowserDriver({"http://127.0.0.1:3000/home": page})

    async def _exercise() -> None:
        nav = await driver.open_tab("sess", "http://127.0.0.1:3000/home")
        # Pass case: no console errors, no 5xx
        res_pass = await run_verification(
            driver=driver,
            session_key="sess",
            tab_id=nav.tab_id,
            target_url="http://127.0.0.1:3000/home",
            runtime_root=tmp_path,
            worktree_key="wt-verify",
            allowed_hosts=("127.0.0.1",),
            full_page=True,
        )
        assert res_pass["ok"] is True
        assert res_pass["verdict"] == "pass"
        ev_dir = Path(res_pass["evidence_dir"])
        assert (ev_dir / "snapshot.txt").is_file()
        assert (ev_dir / "console.json").is_file()
        assert (ev_dir / "network.json").is_file()
        assert (ev_dir / "fullpage.png").is_file()
        assert stat.S_IMODE((ev_dir / "snapshot.txt").stat().st_mode) == 0o600
        assert stat.S_IMODE((ev_dir / "fullpage.png").stat().st_mode) == 0o600

        # Fail case: inject console error + 500 response
        driver.emit_console(nav.tab_id, level="error", message_text="Uncaught ReferenceError: x is not defined")
        driver.emit_network(nav.tab_id, method="GET", url="http://127.0.0.1:3000/api/data", status_code=500)
        res_fail = await run_verification(
            driver=driver,
            session_key="sess",
            tab_id=nav.tab_id,
            target_url="http://127.0.0.1:3000/home",
            runtime_root=tmp_path,
            worktree_key="wt-verify",
            allowed_hosts=("127.0.0.1",),
            full_page=True,
        )
        assert res_fail["ok"] is True
        assert res_fail["verdict"] == "fail"
        assert res_fail["console_error_cnt"] == 1
        assert res_fail["network_5xx_cnt"] == 1
        assert "[UNTRUSTED WEB CONTENT" in res_fail["fenced_console"]
        assert "[UNTRUSTED WEB CONTENT" in res_fail["fenced_network"]

    asyncio.run(_exercise())


def test_looper_browser_cli_parser_and_request_builder() -> None:
    parser = cli.build_parser()

    cases: list[tuple[list[str], str, dict[str, Any]]] = [
        (
            ["browser", "open", "http://127.0.0.1:3000", "--worktree", "wt-1", "--profile", "dev", "--json"],
            "/api/v1/browser/embedded_tab_open",
            {"worktree_key": "wt-1", "url": "http://127.0.0.1:3000", "profile_id": "dev"},
        ),
        (
            ["browser", "tabs", "--worktree", "wt-1"],
            "/api/v1/browser/embedded_tabs_list",
            {"worktree_key": "wt-1"},
        ),
        (
            ["browser", "click", "ebt_1234567890ab", "@e3", "--expect-url", "http://127.0.0.1:3000/*"],
            "/api/v1/browser/click",
            {"tab": "ebt_1234567890ab", "ref": "e3", "expect_url": "http://127.0.0.1:3000/*"},
        ),
        (
            ["browser", "fill", "ebt_1234567890ab", "--field", "@e1=hello", "--submit", "@e2"],
            "/api/v1/browser/fill",
            {"tab": "ebt_1234567890ab", "fields": [{"ref": "e1", "value": "hello"}], "submit": "e2"},
        ),
        (
            ["browser", "console", "ebt_1234567890ab", "--level", "error", "--since", "5"],
            "/api/v1/browser/console_list",
            {"tab_id": "ebt_1234567890ab", "level": "error", "since_seq": 5},
        ),
        (
            ["browser", "network", "ebt_1234567890ab", "--status-gte", "400", "--url-contains", "/api"],
            "/api/v1/browser/network_list",
            {"tab_id": "ebt_1234567890ab", "since_seq": 0, "status_gte": 400, "url_contains": "/api"},
        ),
        (
            ["browser", "intercept", "add", "ebt_1234567890ab", "http://127.0.0.1:3000/api/*", "--action", "block"],
            "/api/v1/browser/intercept_set",
            {
                "tab_id": "ebt_1234567890ab",
                "url_pattern": "http://127.0.0.1:3000/api/*",
                "action": "block",
                "content_type": "application/json",
                "response_body": "",
            },
        ),
        (
            ["browser", "verify", "ebt_1234567890ab", "--url", "http://127.0.0.1:3000/", "--full-page"],
            "/api/v1/browser/verify_run",
            {
                "tab_id": "ebt_1234567890ab",
                "url": "http://127.0.0.1:3000/",
                "expect_no_console_errors": True,
                "expect_no_5xx": True,
                "full_page": True,
            },
        ),
        (
            ["browser", "cookies", "import-chrome", "--profile", "staging", "--domain", "app.test"],
            "/api/v1/browser/cookie_import_chrome",
            {"profile_id": "staging", "allowed_domains": ["app.test"], "chrome_profile": None},
        ),
    ]
    for argv, expected_path, expected_payload in cases:
        ns = parser.parse_args(argv)
        path, payload = cli_commands.build_request_from_args(ns)
        assert path == expected_path
        assert payload == expected_payload


def test_v1_embedded_browser_operations_gating_and_mobile_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    # Default off: zero embedded browser operations registered in api_v1.
    monkeypatch.setattr(browser_settings, "_enabled", False)
    monkeypatch.setattr(browser_settings, "_embedded", False)
    assert api_v1.find("POST", "/api/v1/browser/embedded_tabs_list") is None
    assert api_v1.find("POST", "/api/v1/browser/verify_run") is None

    # Master on, embedded off: still zero embedded operations.
    monkeypatch.setattr(browser_settings, "_enabled", True)
    monkeypatch.setattr(browser_settings, "_embedded", False)
    assert api_v1.find("POST", "/api/v1/browser/embedded_tabs_list") is None
    assert len(browser_tools.tools_for_role("manager")) == 12

    # Both on: all 11 operations registered, read-only mobile allows reads and denies writes.
    monkeypatch.setattr(browser_settings, "_enabled", True)
    monkeypatch.setattr(browser_settings, "_embedded", True)
    assert len(browser_tools.tools_for_role("manager")) == 16
    assert len(browser_tools.tools_for_role("reviewer")) == 11

    by_id = {op.operation_id: op for op in browser_embedded.OPERATIONS}
    assert len(by_id) == 11
    for op_id, op in by_id.items():
        assert api_v1.find("POST", op.path) is not None, op_id
        if op.risk == "read":
            assert mobile_auth.is_read_only_allowed(op) is True, op_id
        else:
            assert mobile_auth.is_read_only_allowed(op) is False, op_id
    # Ensure OpenAPI document builds cleanly with embedded browser enabled.
    doc = api_v1.document()
    assert "/browser/verify_run" in doc["paths"]
    assert "202" in doc["paths"]["/browser/cookie_import_chrome"]["post"]["responses"]
    assert json.dumps(doc)  # JSON-serializable
