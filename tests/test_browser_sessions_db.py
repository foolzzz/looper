"""PostgreSQL tests for Mode A sessions, quotas, fail-closed audit, bound confirmations, and retention."""

from __future__ import annotations

import asyncio
import os
import stat
import time
from pathlib import Path

import pytest

from looper.agents.browser import audit, browser_settings
from looper.agents.browser.driver import FakeBrowserDriver, FakePage
from looper.agents.browser.policy import ElementFacts
from looper.agents.browser.sessions import BrowserCaller, BrowserRuntime
from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")


@pytest.fixture(autouse=True)
def _enable_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser_settings, "_enabled", True)
    monkeypatch.setattr(browser_settings, "_generation", 0)


def _caller(owner: str = "mgr-1", *, supports_vision: bool = False, read_only: bool = False) -> BrowserCaller:
    return BrowserCaller(
        owner_key=owner,
        initiator="manager_turn",
        supports_vision=supports_vision,
        read_only=read_only,
    )


def test_profile_autoseed_and_read_audit_trail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def check(pool) -> None:
        driver = FakeBrowserDriver({
            "https://docs.internal.test/home": FakePage(
                url="https://docs.internal.test/home",
                title="Docs Home",
                body_text="Welcome to internal docs.",
                elements=[
                    ElementFacts(ref="e1", role="link", tag="a", name="Guide", href="https://docs.internal.test/guide"),
                    ElementFacts(ref="e2", role="textbox", tag="input", name="Password", input_type="password", value="s3cr3t"),
                ],
            ),
            "https://docs.internal.test/guide": FakePage(
                url="https://docs.internal.test/guide",
                title="Guide",
                body_text="Step 1: verify.",
            ),
        })
        runtime = BrowserRuntime(tmp_path, driver=driver, pool=pool)
        caller = _caller()

        # First call auto-seeds profile-a with empty allowlist; opening a host is refused until allowlisted.
        refused = await runtime.call(caller, "browser_open", {"url": "https://docs.internal.test/home"})
        assert refused["ok"] is False and refused["code"] == "domain_not_allowed"

        prof = await audit.update_profile({"allowed_hosts": ["docs.internal.test"]}, pool=pool)
        assert prof["id"] == "profile-a" and prof["write_policy"] == "read_only"

        opened = await runtime.call(caller, "browser_open", {"url": "https://docs.internal.test/home"})
        assert opened["ok"] is True
        tab = opened["tab"]

        snap = await runtime.call(caller, "browser_snapshot", {"tab": tab})
        assert snap["ok"] is True
        assert "s3cr3t" not in snap["content"]
        assert "[redacted]" in snap["content"]
        assert "[UNTRUSTED WEB CONTENT" in snap["content"]

        followed = await runtime.call(caller, "browser_follow_link", {"tab": tab, "ref": "e1"})
        assert followed["ok"] is True and followed["url"] == "https://docs.internal.test/guide"

        sessions = await audit.list_sessions(pool=pool)
        assert len(sessions) == 1 and sessions[0]["actions"] >= 4
        actions = await audit.list_actions(session_id=sessions[0]["id"], pool=pool)
        assert [a["tool"] for a in actions] == [
            "browser_open",
            "browser_open",
            "browser_snapshot",
            "browser_navigate",
        ]
        assert actions[0]["decision"] == "refused" and actions[0]["result"] == "domain_not_allowed"
        assert actions[1]["decision"] == "allowed" and actions[1]["result"] == "ok"

    run_db(check, monkeypatch)


def test_fail_closed_audit_blocks_execution_when_db_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def check(pool) -> None:
        driver = FakeBrowserDriver({
            "https://app.internal.test/": FakePage(url="https://app.internal.test/", title="App"),
        })
        await audit.update_profile({"allowed_hosts": ["app.internal.test"]}, pool=pool)
        runtime = BrowserRuntime(tmp_path, driver=driver, pool=pool)
        caller = _caller()
        assert (await runtime.call(caller, "browser_open", {"url": "https://app.internal.test/"}))["ok"] is True

        async def broken_insert(*args, **kwargs):
            raise RuntimeError("db write failure")

        monkeypatch.setattr(audit, "insert_action", broken_insert)
        res = await runtime.call(caller, "browser_navigate", {"tab": "tab-1", "url": "https://app.internal.test/"})
        assert res["ok"] is False and res["code"] == "audit_unavailable"

    run_db(check, monkeypatch)


def test_bound_confirmation_write_screenshots_and_page_change_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check(pool) -> None:
        now = [1000.0]
        form_page = FakePage(
            url="https://app.internal.test/form",
            title="Approve Request",
            elements=[
                ElementFacts(ref="e1", role="textbox", tag="input", name="Comment", input_type="text", in_form=True),
                ElementFacts(ref="e2", role="textbox", tag="input", name="API Token", input_type="password", in_form=True),
                ElementFacts(ref="e3", role="button", tag="button", name="Submit", input_type="submit", in_form=True),
            ],
        )
        driver = FakeBrowserDriver({form_page.url: form_page})
        await audit.update_profile(
            {"allowed_hosts": ["app.internal.test"], "write_policy": "allowlist", "write_hosts": ["app.internal.test"]},
            pool=pool,
        )
        runtime = BrowserRuntime(tmp_path, driver=driver, clock=lambda: now[0], pool=pool)
        caller = _caller()
        opened = await runtime.call(caller, "browser_open", {"url": form_page.url})
        tab = opened["tab"]
        await runtime.call(caller, "browser_snapshot", {"tab": tab})

        # Submit ALWAYS requires confirmation even under allowlist + write_hosts!
        ask = await runtime.call(
            caller,
            "browser_fill",
            {
                "tab": tab,
                "fields": [{"ref": "e1", "value": "LGTM"}, {"ref": "e2", "value": "secret-tok-99"}],
                "submit": "e3",
                "purpose": "Submit review",
            },
        )
        assert ask["ok"] is False and ask["code"] == "needs_confirmation"
        assert driver.executed_writes == []
        assert ask["canonical_args"]["fields"] == [{"ref": "e1", "value": "LGTM"}, {"ref": "e2", "value": "[redacted]"}]

        # Approve while page state is unchanged -> executes with 0o600 before & after screenshots!
        done = await runtime.call(caller, "browser_confirm", {"confirmation_id": ask["confirmation_id"], "decision": "approve"})
        assert done["ok"] is True
        assert len(driver.executed_writes) == 1
        assert len(done["screenshots"]) == 2
        for rel in done["screenshots"]:
            full = tmp_path / rel
            assert full.exists()
            assert stat.S_IMODE(full.stat().st_mode) == 0o600

        # Request another confirmation, then mutate the page before approval -> invalidated!
        await runtime.call(caller, "browser_snapshot", {"tab": tab})
        ask2 = await runtime.call(caller, "browser_click", {"tab": tab, "ref": "e3", "purpose": "Click submit"})
        assert ask2["code"] == "needs_confirmation"
        # Simulate DOM change on page.
        driver._tabs[tab].elements.append(ElementFacts(ref="e4", role="button", tag="button", name="Injected"))
        invalidated = await runtime.call(caller, "browser_confirm", {"confirmation_id": ask2["confirmation_id"], "decision": "approve"})
        assert invalidated["ok"] is False and invalidated["code"] == "confirmation_invalidated"
        assert len(driver.executed_writes) == 1  # did NOT execute!

        # Request confirmation, advance clock past 1 hour -> expired!
        await runtime.call(caller, "browser_snapshot", {"tab": tab})
        ask3 = await runtime.call(caller, "browser_click", {"tab": tab, "ref": "e3"})
        now[0] += 3601.0
        expired = await runtime.call(caller, "browser_confirm", {"confirmation_id": ask3["confirmation_id"], "decision": "approve"})
        assert expired["ok"] is False and expired["code"] == "expired"
        assert len(driver.executed_writes) == 1

    run_db(check, monkeypatch)


def test_mandatory_write_screenshot_failure_aborts_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def check(pool) -> None:
        form_page = FakePage(
            url="https://app.internal.test/edit",
            title="Edit",
            elements=[ElementFacts(ref="e1", role="textbox", tag="input", name="Note", input_type="text", in_form=True)],
        )
        driver = FakeBrowserDriver({form_page.url: form_page}, fail_screenshots=True)
        await audit.update_profile(
            {"allowed_hosts": ["app.internal.test"], "write_policy": "allowlist", "write_hosts": ["app.internal.test"]},
            pool=pool,
        )
        runtime = BrowserRuntime(tmp_path, driver=driver, pool=pool)
        caller = _caller()
        tab = (await runtime.call(caller, "browser_open", {"url": form_page.url}))["tab"]
        await runtime.call(caller, "browser_snapshot", {"tab": tab})

        # Input on write_hosts is allowed without confirmation, but mandatory before-screenshot fails -> MUST abort!
        res = await runtime.call(caller, "browser_fill", {"tab": tab, "fields": [{"ref": "e1", "value": "hi"}]})
        assert res["ok"] is False and res["code"] == "screenshot_unavailable"
        assert driver.executed_writes == []

    run_db(check, monkeypatch)


def test_login_expiry_fast_fails_until_relogin_and_quotas_enforce_caps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check(pool) -> None:
        driver = FakeBrowserDriver({
            "https://app.internal.test/dashboard": FakePage(
                url="https://app.internal.test/dashboard",
                title="Dashboard",
                redirect_to="https://sso.internal.test/login?next=/dashboard",
            ),
            "https://app.internal.test/ok": FakePage(url="https://app.internal.test/ok", title="OK"),
        })
        await audit.update_profile(
            {"allowed_hosts": ["app.internal.test"], "login_hosts": ["sso.internal.test"]},
            pool=pool,
        )
        runtime = BrowserRuntime(tmp_path, driver=driver, max_actions=4, max_read_screenshots=1, pool=pool)
        caller = _caller()

        expired = await runtime.call(caller, "browser_open", {"url": "https://app.internal.test/dashboard"})
        assert expired["ok"] is False and expired["code"] == "login_expired"
        prof = await audit.get_profile(pool=pool)
        assert prof is not None and prof["login_state"] == "login_required"

        # Subsequent actions fast-fail until operator marks login complete.
        fast_fail = await runtime.call(caller, "browser_open", {"url": "https://app.internal.test/ok"})
        assert fast_fail["ok"] is False and fast_fail["code"] == "login_expired"

        await audit.set_login_state("logged_in", pool=pool)
        opened = await runtime.call(caller, "browser_open", {"url": "https://app.internal.test/ok"})
        assert opened["ok"] is True
        tab = opened["tab"]
        # Read screenshot cap = 1 (action 3)
        assert (await runtime.call(caller, "browser_screenshot", {"tab": tab}))["ok"] is True
        shot2 = await runtime.call(caller, "browser_screenshot", {"tab": tab})
        assert shot2["ok"] is False and shot2["code"] == "limit_screenshots"
        # Action 4 succeeds, then action 5 hits limit_actions.
        assert (await runtime.call(caller, "browser_snapshot", {"tab": tab}))["ok"] is True
        over = await runtime.call(caller, "browser_snapshot", {"tab": tab})
        assert over["ok"] is False and over["code"] == "limit_actions"

    run_db(check, monkeypatch)


def test_retention_cleanup_deletes_old_and_over_cap_files(tmp_path: Path) -> None:
    async def check() -> None:
        old_rel = await audit.write_audit_screenshot(tmp_path, 1, 1, "before", b"x" * 100)
        new1_rel = await audit.write_audit_screenshot(tmp_path, 2, 1, "before", b"y" * 600)
        new2_rel = await audit.write_audit_screenshot(tmp_path, 2, 2, "after", b"z" * 600)
        now = time.time()
        os.utime(tmp_path / old_rel, (now - 10 * 86400, now - 10 * 86400))
        os.utime(tmp_path / new1_rel, (now - 100, now - 100))
        os.utime(tmp_path / new2_rel, (now - 10, now - 10))

        summary = await audit.cleanup_retention(tmp_path, retention_days=7, max_bytes=700, now=now)
        assert summary["deleted_files"] == 2  # old_rel (age) + new1_rel (size cap)
        assert not (tmp_path / old_rel).exists()
        assert not (tmp_path / new1_rel).exists()
        assert (tmp_path / new2_rel).exists()

    asyncio.run(check())
