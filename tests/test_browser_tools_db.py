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

        # Switch ON: default Manager operator web turn sees all 12 browser tools (never browser_confirm).
        browser_settings.set_enabled(True)
        op_names = {t["name"] for t in await ops.current_listing(op_turn)}
        assert browser_tools.ALL_TOOL_NAMES <= op_names
        assert "browser_confirm" not in op_names

        # Unbound group chat turn: ZERO browser tools.
        group_turn = Turn(channel="lark", chat="oc_group", message_id="m2", sender="ou_1", group=True)
        assert all("browser" not in t["name"] for t in await ops.current_listing(group_turn))

        # Operator speaking in an explicitly bound group chat (OPERATOR_GROUP session) STILL sees ZERO browser tools
        # and receives FORBIDDEN if attempting to invoke one!
        from looper.agents import session_routing, session_visibility
        from looper.agents.message import AgentAddress, MessageEnvelope, MessageType
        from looper.agents.turn_context import SpeakerKind

        op_group_key = session_routing.parse_key_text(f"group:lark-default:oc_bound_group~{'a' * 16}")
        assert browser_tools.ALL_TOOL_NAMES <= session_visibility.denied_tools(op_group_key, manager_id="manager")
        bound_group_env = MessageEnvelope(
            message_id="m2b",
            correlation_id="corr-2b",
            timestamp="2026-12-10T00:00:00Z",
            source=AgentAddress("channel", "lark-default"),
            target=AgentAddress("manager", "manager"),
            message_type=MessageType.USER_MESSAGE,
            payload={"text": "open browser"},
            metadata={"explicitly_bound_chat": True},
        )
        bound_group_turn = Turn(
            channel="lark",
            channel_id="lark-default",
            chat="oc_bound_group",
            message_id="m2b",
            sender="ou_operator",
            group=True,
            speaker=SpeakerKind.OPERATOR,
            envelope=bound_group_env,
        )
        assert all(
            "browser" not in t["name"]
            for t in await ops.current_listing(bound_group_turn, session_key=op_group_key.text)
        )
        ops.begin_turn(bound_group_turn, "bind-group-1", session_key=op_group_key.text)
        try:
            refused = await ops.call(
                "browser_open",
                {"url": "https://docs.internal.test/"},
                binding="bind-group-1",
                session_key=op_group_key.text,
            )
            assert refused["status"] == "error" and refused["error"]["code"] == "forbidden"
        finally:
            ops.end_turn(bound_group_turn)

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
        await audit.update_browser_profile(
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

        # Planner gets READ-ONLY browser tools (RFC D18) only once runtime path-deny access is granted (fail-closed by default).
        platform = service.Platform(bus=None, task_router=None, runtime_root=tmp_path)
        pops = planner_ops.PlannerOps(platform, url="http://127.0.0.1:9/")
        ptok = pops.issue("task-op-on")
        assert all("browser" not in t["name"] for t in await pops.listing(f"Bearer {ptok}"))
        p_closed = await pops.call(f"Bearer {ptok}", "browser_status", {})
        assert p_closed["status"] == "error" and p_closed["error"]["code"] == "forbidden"
        pops.set_browser_access(ptok, allowed=True, vision=False)
        p_names = {t["name"] for t in await pops.listing(f"Bearer {ptok}")}
        assert browser_tools.READ_ONLY_TOOL_NAMES <= p_names
        assert "browser_click" not in p_names and "browser_fill" not in p_names
        # Calling a write tool as Planner is forbidden.
        p_refused = await pops.call(f"Bearer {ptok}", "browser_click", {"tab": "tab-1", "ref": "e1"})
        assert p_refused["status"] == "error" and p_refused["error"]["code"] == "forbidden"
        # Calling a read tool as Planner works.
        p_ok = await pops.call(f"Bearer {ptok}", "browser_open", {"url": "https://docs.internal.test/page"})
        assert p_ok["status"] == "ok" and p_ok["result"]["ok"] is True

        # PlannerOps forwards vision flag and enforces browser_allowed=False.
        pops.set_browser_access(ptok, allowed=True, vision=True)
        p_shot = await pops.call(f"Bearer {ptok}", "browser_screenshot", {"tab": p_ok["result"]["tab"]})
        assert p_shot["status"] == "ok" and p_shot["result"]["image"]["media_type"] == "image/png"
        pops.set_browser_access(ptok, allowed=False, vision=False)
        assert all("browser" not in t["name"] for t in await pops.listing(f"Bearer {ptok}"))
        p_denied = await pops.call(f"Bearer {ptok}", "browser_status", {})
        assert p_denied["status"] == "error" and p_denied["error"]["code"] == "forbidden"

        # Non-operator task Planner gets ZERO browser tools even if granted runtime path-deny.
        ptok_sched = pops.issue("task-sched-on")
        pops.set_browser_access(ptok_sched, allowed=True)
        assert all("browser" not in t["name"] for t in await pops.listing(f"Bearer {ptok_sched}"))

        # Worker gets all 12 tools (never browser_confirm); Reviewer gets READ-ONLY 8 tools.
        rops = room_ops.RoomOps(RoomService(), url="http://127.0.0.1:9/", runtime_root=tmp_path)
        worker_seat = Seat(key="w@s1", role="worker", kind=MemberKind.WORK, run="run-w1")
        reviewer_seat = Seat(key="r@s1", role="reviewer", kind=MemberKind.REVIEW, run="run-r1")
        wtok = rops.issue("task-op-on", worker_seat, room=False, browser=True, vision=False)
        rtok = rops.issue("task-op-on", reviewer_seat, room=False, browser=True, vision=True)
        w_names = {t["name"] for t in rops.listing(f"Bearer {wtok}")}
        r_names = {t["name"] for t in rops.listing(f"Bearer {rtok}")}
        assert browser_tools.ALL_TOOL_NAMES <= w_names and "browser_confirm" not in w_names
        assert browser_tools.READ_ONLY_TOOL_NAMES <= r_names
        assert "browser_click" not in r_names
        # Reviewer calling write tool is forbidden.
        r_refused = await rops.call(f"Bearer {rtok}", "browser_click", {"tab": "tab-1", "ref": "e1"})
        assert r_refused["status"] == "error" and r_refused["error"]["code"] == "forbidden"

        # Pending-adoption room grant cannot run browser tools until activated.
        exported = rops.export_run("run-w1")
        assert exported is not None
        rops2 = room_ops.RoomOps(RoomService(), url="http://127.0.0.1:9/", runtime_root=tmp_path)
        rops2.import_pending(exported)
        pending_res = await rops2.call(f"Bearer {wtok}", "browser_status", {})
        assert pending_res["status"] == "error" and pending_res["error"]["code"] == "unavailable"
        rops2.activate_run("run-w1")
        active_res = await rops2.call(f"Bearer {wtok}", "browser_status", {})
        assert active_res["status"] == "ok"

        # Vision gating (RFC D21): Worker (vision=False) gets metadata only; Reviewer (vision=True) gets image payload!
        w_open = await rops.call(f"Bearer {wtok}", "browser_open", {"url": "https://docs.internal.test/page"})
        w_shot = await rops.call(f"Bearer {wtok}", "browser_screenshot", {"tab": w_open["result"]["tab"]})
        assert w_shot["status"] == "ok" and "image" not in w_shot["result"] and "action_id" in w_shot["result"]

        r_open = await rops.call(f"Bearer {rtok}", "browser_open", {"url": "https://docs.internal.test/page"})
        r_shot = await rops.call(f"Bearer {rtok}", "browser_screenshot", {"tab": r_open["result"]["tab"]})
        assert r_shot["status"] == "ok" and r_shot["result"]["image"]["media_type"] == "image/png"

        # revoke_run schedules browser session cleanup for the run.
        assert "run:run-w1" in runtime._sessions
        rops.revoke_run("run-w1")
        import asyncio as _asyncio

        await _asyncio.sleep(0.05)
        assert "run:run-w1" not in runtime._sessions

        # TaskManager in direct (init) mode: fail-closed until runtime grants path-deny access (hosted runners stay closed).
        from looper.agents import task_conversations_settings

        monkeypatch.setattr(task_conversations_settings, "manager_active", lambda: True)
        await db_tasks.create_task(
            task_id="task-tm-direct", requirement="draft", project_id=proj_on["id"],
            work_dir=str(tmp_path), status="init", initiator="operator", pool=pool,
        )
        tm = tm_ops.TaskManagerOps(platform, url="http://127.0.0.1:9/")
        tmtok = tm.issue("task-tm-direct")
        # Default / hosted grant: zero browser tools and forbidden on direct call.
        assert all("browser" not in t["name"] for t in await tm.listing(f"Bearer {tmtok}"))
        tm_hosted_refused = await tm.call(f"Bearer {tmtok}", "browser_status", {})
        assert tm_hosted_refused["status"] == "error" and tm_hosted_refused["error"]["code"] == "forbidden"

        # Once native Claude Code runtime grants path-deny access: all 12 tools appear.
        tm.set_browser_access(tmtok, allowed=True, vision=False)
        tm_names = {t["name"] for t in await tm.listing(f"Bearer {tmtok}")}
        assert browser_tools.ALL_TOOL_NAMES <= tm_names
        # Browser write tools and query-bearing navigations on TaskManagerOps require grant.in_turn!
        tm_out_of_turn = await tm.call(f"Bearer {tmtok}", "browser_click", {"tab": "tab-1", "ref": "e1"})
        assert tm_out_of_turn["status"] == "error" and tm_out_of_turn["error"]["code"] == "forbidden"
        tm_query_out_of_turn = await tm.call(
            f"Bearer {tmtok}", "browser_open", {"url": "https://docs.internal.test/page?action=mutate"}
        )
        assert tm_query_out_of_turn["status"] == "ok" and tm_query_out_of_turn["result"]["ok"] is False
        assert tm_query_out_of_turn["result"]["code"] == "write_not_allowed"

    run_db(check, monkeypatch)


def test_v1_browser_domain_is_switch_gated_and_persists_profile_and_login_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def check(pool) -> None:
        # While off: ZERO browser operations in api_v1.find / operations / document.
        assert api_v1.find("POST", "/api/v1/browser/settings_get") is None
        assert api_v1.find("POST", "/api/v1/browser/profile_get") is None
        assert all("browser" not in op.operation_id for op in api_v1.operations())

        # Turn on: all 15 operations appear and execute cleanly.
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
            "browser.confirm",
            "browser.confirmations_list",
            "browser.project_get",
            "browser.project_update",
            "browser.cookie_import_validate",
            "browser.cookie_import_save",
            "browser.cookie_import_list",
            "browser.cookie_import_clear",
        }
        from looper.agents.v1_domains import browser as browser_domain

        # user_chrome=True is rejected cleanly on settings_update.
        from looper.agents.ops import OpError

        with pytest.raises(OpError, match="not implemented"):
            await browser_domain.impact(
                None, api_v1.find("POST", "/api/v1/browser/settings_update"), {"user_chrome": True}, api_v1.OPERATOR, {}
            )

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

        # browser.project_update toggles projects.browser.
        proj = await db_projects.create_project(name="BrowserProj", work_dir="/tmp/browser-proj-test", pool=pool)
        got0 = await browser_domain.run(
            None, api_v1.find("POST", "/api/v1/browser/project_get"), {"project_id": proj["id"]}, api_v1.OPERATOR, {}
        )
        assert got0 == {"project_id": proj["id"], "browser": False}
        got1 = await browser_domain.run(
            None,
            api_v1.find("POST", "/api/v1/browser/project_update"),
            {"project_id": proj["id"], "browser": True},
            api_v1.OPERATOR,
            {},
        )
        assert got1 == {"project_id": proj["id"], "browser": True}

    run_db(check, monkeypatch)


def test_http_bootstrap_settings_route_and_switch_gated_v1_404(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import json
    import urllib.error
    import urllib.request

    from looper.agents.http_server import AgentHTTPServer
    from looper.agents.ops.clients import ClientOps

    async def check(pool) -> None:
        token = "op-test-token"
        platform = service.Platform(bus=None, task_router=None, runtime_root=tmp_path)
        client_ops = ClientOps(platform)
        server = AgentHTTPServer(
            host="127.0.0.1",
            port=0,
            web_adapter=None,  # type: ignore[arg-type]
            task_router=None,  # type: ignore[arg-type]
            supervisor=None,  # type: ignore[arg-type]
            runtime_root=tmp_path,
            operator_token=token,
            client_ops=client_ops,
        )
        await server.start()
        try:
            base = f"http://127.0.0.1:{server._port}"

            def req(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
                data = json.dumps(body).encode("utf-8") if body is not None else None
                headers = {
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json",
                    "X-Looper-Session": "browser-test-sess",
                }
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

            # user_chrome=True is rejected with 400!
            code, bad_uc = await asyncio.to_thread(
                req,
                "POST",
                "/api/v1/system/capability_settings",
                {"capability": "browser", "action": "update", "changes": {"user_chrome": True}},
            )
            assert code == 400 and bad_uc["status"] == "error"

            # Update requires server-side confirmation (202 needs_confirmation -> /api/v1/confirm)!
            code, pending = await asyncio.to_thread(
                req,
                "POST",
                "/api/v1/system/capability_settings",
                {"capability": "browser", "action": "update", "changes": {"enabled": True, "retention_days": 14}},
            )
            assert code == 202 and pending["status"] == "needs_confirmation"
            assert browser_settings.enabled() is False  # NOT enabled until confirmed!

            code, updated = await asyncio.to_thread(
                req, "POST", "/api/v1/confirm", {"confirmation_id": pending["confirmation_id"]}
            )
            assert code == 200 and updated["result"]["enabled"] is True and updated["result"]["retention_days"] == 14

            # Now ON: /api/v1/browser/settings_get returns 200!
            code, v1_view = await asyncio.to_thread(req, "POST", "/api/v1/browser/settings_get", {})
            assert code == 200 and v1_view["result"]["enabled"] is True
        finally:
            await server.stop()

    run_db(check, monkeypatch)


def test_manager_outbound_check_and_turn_outside_taint_for_browser_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """External/query browser navigations trigger _outbound_check, and snapshots taint turn.outside."""
    from looper.agents import outbound, outbound_hook

    async def check(pool) -> None:
        driver = FakeBrowserDriver({
            "https://docs.internal.test/home": FakePage(
                url="https://docs.internal.test/home",
                title="Docs",
                body_text="Untrusted web text",
            ),
            "https://external.example/search?q=1": FakePage(
                url="https://external.example/search?q=1",
                title="External",
                body_text="External result",
            ),
        })
        runtime = BrowserRuntime(tmp_path, driver=driver, pool=pool)
        browser_tools.set_runtime(runtime)
        browser_settings.set_enabled(True)
        await audit.update_browser_profile(
            {"allowed_hosts": ["docs.internal.test"], "external_web": True},
            pool=pool,
        )

        platform = service.Platform(bus=None, task_router=None, runtime_root=tmp_path)
        ops = service.ManagerOps(platform, url="http://127.0.0.1:9/", token="tok")
        turn = Turn(channel="web", chat="c1", message_id="m1")
        ops.begin_turn(turn, "bind-op-1")
        try:
            # 1) Snapshot taints turn.outside with ("web", ...).
            opened = await ops.call("browser_open", {"url": "https://docs.internal.test/home"}, binding="bind-op-1")
            assert opened["status"] == "ok" and opened["result"]["ok"] is True
            assert turn.outside == []
            snapped = await ops.call("browser_snapshot", {"tab": opened["result"]["tab"]}, binding="bind-op-1")
            assert snapped["status"] == "ok" and snapped["result"]["ok"] is True
            assert any(kind == "web" and "[UNTRUSTED WEB CONTENT" in text for kind, text in turn.outside)

            # 2) External/query navigation triggers _outbound_check when outbound review is enabled.
            monkeypatch.setattr(outbound_hook, "known_enabled", lambda: True)
            reviewed_tools: list[str] = []

            async def fake_review(action, asker, origin, **kwargs):
                reviewed_tools.append(action.tool)
                return outbound.Review(decision=outbound.Decision.BLOCK, reason="blocked external web query")

            monkeypatch.setattr(outbound, "review", fake_review)
            blocked = await ops.call(
                "browser_open", {"url": "https://external.example/search?q=1"}, binding="bind-op-1"
            )
            assert blocked["status"] == "error" and blocked["error"]["code"] == "blocked"
            assert reviewed_tools == ["browser_open"]
        finally:
            ops.end_turn(turn)

    run_db(check, monkeypatch)
