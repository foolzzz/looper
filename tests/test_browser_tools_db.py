"""PostgreSQL tests for RFC §4.2 entry-point gating, vision gating, and switch-gated /api/v1/browser/*."""

from __future__ import annotations

from pathlib import Path

import pytest

from looper.agents import api_v1
from looper.agents.browser import audit, browser_settings, tools as browser_tools
from looper.agents.browser.driver import FakeBrowserDriver, FakePage
from looper.agents.browser.policy import ElementFacts
from looper.agents.browser.sessions import BrowserCaller, BrowserRuntime
from looper.agents.managers_api import ManagerDefinition, ManagerTools, TaskPolicy, TaskScope
from looper.agents.ops import Turn, optional_capabilities, planner as planner_ops, room as room_ops, service, task_manager as tm_ops
from looper.agents.room import MemberKind, RoomService, Seat
from looper.db import projects as db_projects, tasks as db_tasks
from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")


@pytest.fixture(autouse=True)
def _reset_browser_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser_settings, "_enabled", False)
    monkeypatch.setattr(browser_settings, "_user_chrome", False)
    monkeypatch.setattr(browser_settings, "_desktop", False)
    monkeypatch.setattr(browser_settings, "_generation", 0)
    browser_tools.set_runtime(None)
    yield
    browser_tools.set_runtime(None)


def test_manager_entry_point_gating_operator_only_and_never_group_scenario_or_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check(pool) -> None:
        platform = service.Platform(bus=None, task_router=None, runtime_root=tmp_path)
        ops = service.ManagerOps(platform, url="http://127.0.0.1:9/", token="tok")

        # Switch OFF: even an operator web turn sees ZERO browser tools.
        op_turn = Turn(channel="web", chat="c1", message_id="m1")
        assert all("browser" not in t["name"] for t in await ops.current_listing(op_turn))

        # Switch ON: default Manager operator web turn sees all 13 browser tools.
        browser_settings.set_enabled(True)
        op_names = {t["name"] for t in await ops.current_listing(op_turn)}
        assert browser_tools.ALL_TOOL_NAMES <= op_names

        # Group chat turn: ZERO browser tools.
        group_turn = Turn(channel="lark", chat="oc_group", message_id="m2", sender="ou_1", group=True)
        assert all("browser" not in t["name"] for t in await ops.current_listing(group_turn))

        # Non-operator DM turn: ZERO browser tools.
        other_dm = Turn(channel="telegram", chat="123", message_id="m3", sender="999", group=False)
        assert all("browser" not in t["name"] for t in await ops.current_listing(other_dm))

        # API client turn on web channel: ZERO browser tools.
        client_turn = Turn(channel="web", chat="cli-1", message_id="m4", client_id="client-1")
        assert all("browser" not in t["name"] for t in await ops.current_listing(client_turn))

        # Scenario Manager: ZERO browser tools even in operator web turn.
        scenario = ManagerDefinition(
            id="manager-ops",
            name="Scenario",
            description="Scoped",
            system_prompt="Prompt",
            profile_id=None,
            tools=ManagerTools.ALL,
            task_scope=TaskScope.OWN,
            scope_project_ids=(),
            task_policy=TaskPolicy.FREE,
            idle_timeout_seconds=0,
            enabled=True,
            builtin=False,
            revision=-1,
        )
        scenario_ops = service.ManagerOps(
            platform,
            url="http://127.0.0.1:9/",
            token="tok2",
            scope=service.scope_for(scenario, (), ()),
        )
        assert all("browser" not in t["name"] for t in await scenario_ops.current_listing(op_turn))

    run_db(check, monkeypatch)


def test_task_gating_requires_project_browser_and_operator_initiator_and_enforces_readonly_roles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def check(pool) -> None:
        driver = FakeBrowserDriver({
            "https://docs.internal.test/page": FakePage(
                url="https://docs.internal.test/page",
                title="Docs",
                elements=[
                    ElementFacts(ref="e1", role="button", tag="button", name="Delete"),
                ],
            ),
        })
        runtime = BrowserRuntime(tmp_path, driver=driver, pool=pool)
        browser_tools.set_runtime(runtime)
        browser_settings.set_enabled(True)
        await audit.update_profile(
            {"allowed_hosts": ["docs.internal.test"], "write_policy": "confirm_each"},
            pool=pool,
        )

        proj_on = await db_projects.create_project(name="BrowserEnabled", work_dir=str(tmp_path), pool=pool)
        await db_projects.set_browser(proj_on["id"], True, pool=pool)
        proj_off = await db_projects.create_project(name="BrowserDisabled", work_dir=str(tmp_path), pool=pool)

        await db_tasks.create_task(
            task_id="task-op-on", requirement="check page", project_id=proj_on["id"],
            work_dir=str(tmp_path), status="running", initiator="operator", pool=pool,
        )
        await db_tasks.create_task(
            task_id="task-sched-on", requirement="scheduled", project_id=proj_on["id"],
            work_dir=str(tmp_path), status="running", initiator="schedule", pool=pool,
        )
        await db_tasks.create_task(
            task_id="task-colleague-on", requirement="group", project_id=proj_on["id"],
            work_dir=str(tmp_path), status="running", initiator="colleague", pool=pool,
        )
        await db_tasks.create_task(
            task_id="task-op-off", requirement="disabled proj", project_id=proj_off["id"],
            work_dir=str(tmp_path), status="running", initiator="operator", pool=pool,
        )
        await db_tasks.create_task(
            task_id="task-null-on", requirement="legacy null", project_id=proj_on["id"],
            work_dir=str(tmp_path), status="running", pool=pool,
        )

        # Admission checks.
        assert await optional_capabilities.task_browser_allowed("task-op-on", pool=pool) is True
        assert await optional_capabilities.task_browser_allowed("task-sched-on", pool=pool) is False
        assert await optional_capabilities.task_browser_allowed("task-colleague-on", pool=pool) is False
        assert await optional_capabilities.task_browser_allowed("task-op-off", pool=pool) is False
        assert await optional_capabilities.task_browser_allowed("task-null-on", pool=pool) is False

        # Planner gets READ-ONLY browser tools (RFC D18).
        platform = service.Platform(bus=None, task_router=None, runtime_root=tmp_path)
        pops = planner_ops.PlannerOps(platform, url="http://127.0.0.1:9/")
        ptok = pops.issue("task-op-on")
        p_names = {t["name"] for t in await pops.listing(f"Bearer {ptok}")}
        assert browser_tools.READ_ONLY_TOOL_NAMES <= p_names
        assert "browser_click" not in p_names and "browser_fill" not in p_names
        # Calling a write tool as Planner is forbidden.
        p_refused = await pops.call(f"Bearer {ptok}", "browser_click", {"tab": "tab-1", "ref": "e1"})
        assert p_refused["status"] == "error" and p_refused["error"]["code"] == "forbidden"
        # Calling a read tool as Planner works.
        p_ok = await pops.call(f"Bearer {ptok}", "browser_open", {"url": "https://docs.internal.test/page"})
        assert p_ok["status"] == "ok" and p_ok["result"]["ok"] is True

        # Non-operator task Planner gets ZERO browser tools.
        ptok_sched = pops.issue("task-sched-on")
        assert all("browser" not in t["name"] for t in await pops.listing(f"Bearer {ptok_sched}"))

        # Worker gets all 13 tools; Reviewer gets READ-ONLY 8 tools.
        rops = room_ops.RoomOps(RoomService(), url="http://127.0.0.1:9/", runtime_root=tmp_path)
        worker_seat = Seat(key="w@s1", role="worker", kind=MemberKind.WORK, run="run-w1")
        reviewer_seat = Seat(key="r@s1", role="reviewer", kind=MemberKind.REVIEW, run="run-r1")
        wtok = rops.issue("task-op-on", worker_seat, room=False, browser=True, vision=False)
        rtok = rops.issue("task-op-on", reviewer_seat, room=False, browser=True, vision=True)
        w_names = {t["name"] for t in rops.listing(f"Bearer {wtok}")}
        r_names = {t["name"] for t in rops.listing(f"Bearer {rtok}")}
        assert browser_tools.ALL_TOOL_NAMES <= w_names
        assert browser_tools.READ_ONLY_TOOL_NAMES <= r_names
        assert "browser_click" not in r_names
        # Reviewer calling write tool is forbidden.
        r_refused = await rops.call(f"Bearer {rtok}", "browser_click", {"tab": "tab-1", "ref": "e1"})
        assert r_refused["status"] == "error" and r_refused["error"]["code"] == "forbidden"

        # Vision gating (RFC D21): Worker (vision=False) gets metadata only; Reviewer (vision=True) gets image payload!
        w_open = await rops.call(f"Bearer {wtok}", "browser_open", {"url": "https://docs.internal.test/page"})
        w_shot = await rops.call(f"Bearer {wtok}", "browser_screenshot", {"tab": w_open["result"]["tab"]})
        assert w_shot["status"] == "ok" and "image" not in w_shot["result"] and "action_id" in w_shot["result"]

        r_open = await rops.call(f"Bearer {rtok}", "browser_open", {"url": "https://docs.internal.test/page"})
        r_shot = await rops.call(f"Bearer {rtok}", "browser_screenshot", {"tab": r_open["result"]["tab"]})
        assert r_shot["status"] == "ok" and r_shot["result"]["image"]["media_type"] == "image/png"

        # TaskManager in direct (init) mode gets browser tools for operator task in browser-enabled project.
        from looper.agents import task_conversations_settings

        monkeypatch.setattr(task_conversations_settings, "manager_active", lambda: True)
        await db_tasks.create_task(
            task_id="task-tm-direct", requirement="draft", project_id=proj_on["id"],
            work_dir=str(tmp_path), status="init", initiator="operator", pool=pool,
        )
        tm = tm_ops.TaskManagerOps(platform, url="http://127.0.0.1:9/")
        tmtok = tm.issue("task-tm-direct")
        tm_names = {t["name"] for t in await tm.listing(f"Bearer {tmtok}")}
        assert browser_tools.ALL_TOOL_NAMES <= tm_names

    run_db(check, monkeypatch)


def test_v1_browser_domain_is_switch_gated_and_persists_profile_and_login_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def check(pool) -> None:
        # While off: ZERO browser operations in api_v1.find / operations / document.
        assert api_v1.find("POST", "/api/v1/browser/settings_get") is None
        assert api_v1.find("POST", "/api/v1/browser/profile_get") is None
        assert all("browser" not in op.operation_id for op in api_v1.operations())

        # Turn on: all 7 operations appear and execute cleanly.
        browser_settings.set_enabled(True)
        op_ids = {op.operation_id for op in api_v1.operations() if op.operation_id.startswith("browser.")}
        assert op_ids == {
            "browser.settings_get",
            "browser.settings_update",
            "browser.profile_get",
            "browser.profile_update",
            "browser.sessions_list",
            "browser.actions_list",
            "browser.login_complete",
        }
        from looper.agents.v1_domains import browser as browser_domain

        prof = await browser_domain.run(None, api_v1.find("POST", "/api/v1/browser/profile_get"), {}, api_v1.OPERATOR, {})
        assert prof["id"] == "profile-a" and prof["login_state"] == "never"

        updated = await browser_domain.run(
            None,
            api_v1.find("POST", "/api/v1/browser/profile_update"),
            {"allowed_hosts": ["docs.internal.test"], "write_policy": "confirm_each"},
            api_v1.OPERATOR,
            {},
        )
        assert updated["allowed_hosts"] == ["docs.internal.test"]
        assert updated["write_policy"] == "confirm_each"

        logged = await browser_domain.run(
            None,
            api_v1.find("POST", "/api/v1/browser/login_complete"),
            {},
            api_v1.OPERATOR,
            {},
        )
        assert logged["login_state"] == "logged_in" and logged["logged_in_at"] is not None

    run_db(check, monkeypatch)


def test_http_bootstrap_settings_route_and_switch_gated_v1_404(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import json
    import urllib.error
    import urllib.request

    from looper.agents.http_server import AgentHTTPServer

    async def check(pool) -> None:
        token = "op-test-token"
        server = AgentHTTPServer(
            host="127.0.0.1",
            port=0,
            web_adapter=None,  # type: ignore[arg-type]
            task_router=None,  # type: ignore[arg-type]
            supervisor=None,  # type: ignore[arg-type]
            runtime_root=tmp_path,
            operator_token=token,
        )
        await server.start()
        try:
            base = f"http://127.0.0.1:{server._port}"

            def req(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
                data = json.dumps(body).encode("utf-8") if body is not None else None
                headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
                if data is not None:
                    headers["Content-Type"] = "application/json"
                r = urllib.request.Request(base + path, data=data, headers=headers, method=method)
                try:
                    with urllib.request.urlopen(r, timeout=5) as resp:
                        return resp.status, json.loads(resp.read())
                except urllib.error.HTTPError as exc:
                    with exc:
                        return exc.code, json.loads(exc.read())

            # Off: /api/v1/browser/* returns 404, while operator bootstrap /api/v1/system/capability_settings works!
            code, _ = await asyncio.to_thread(req, "POST", "/api/v1/browser/settings_get", {})
            assert code == 404

            code, view = await asyncio.to_thread(
                req, "POST", "/api/v1/system/capability_settings", {"capability": "browser", "action": "get"}
            )
            assert code == 200 and view["result"]["enabled"] is False

            code, updated = await asyncio.to_thread(
                req,
                "POST",
                "/api/v1/system/capability_settings",
                {"capability": "browser", "action": "update", "changes": {"enabled": True, "retention_days": 14}},
            )
            assert code == 200 and updated["result"]["enabled"] is True and updated["result"]["retention_days"] == 14

            # Now ON: /api/v1/browser/settings_get returns 200!
            code, v1_view = await asyncio.to_thread(req, "POST", "/api/v1/browser/settings_get", {})
            assert code == 200 and v1_view["result"]["enabled"] is True
        finally:
            await server.stop()

    run_db(check, monkeypatch)
