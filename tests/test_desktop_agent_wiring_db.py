"""End-to-end PostgreSQL + real DesktopService tests for Mode C desktop runtime wiring."""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from looper.agents import (
    api_v1,
    session_routing,
    session_visibility,
    task_conversations_settings,
)
from looper.agents.action_levels import ActionLevel
from looper.agents.browser import browser_settings
from looper.agents.browser.desktop import runtime as desktop_runtime
from looper.agents.browser.desktop.fake_driver import SimulatedDesktopDriver
from looper.agents.browser.desktop.service import ACTIVE_INDICATOR, DesktopService
from looper.agents.browser.desktop.tools import DESKTOP_TOOL_NAMES
from looper.agents.http_server import AgentHTTPServer
from looper.agents.managers_api import (
    ManagerDefinition,
    ManagerTools,
    TaskPolicy,
    TaskScope,
)
from looper.agents.message import AgentAddress, MessageEnvelope, MessageType
from looper.agents.ops import (
    Turn,
    optional_capabilities,
    service,
)
from looper.agents.ops import clients as client_ops_mod
from looper.agents.ops import levels as ops_levels
from looper.agents.ops import planner as planner_ops
from looper.agents.ops import room as room_ops
from looper.agents.ops import task_manager as tm_ops
from looper.agents.room import MemberKind, RoomService, Seat
from looper.agents.turn_context import SpeakerKind
from looper.agents.v1_domains import browser as browser_domain
from looper.db import api_clients as db_clients
from looper.db import channel_configs as db_channel_configs
from looper.db import projects as db_projects
from looper.db import tasks as db_tasks
from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")


def _short_runtime_root() -> Path:
    """Create a short temp directory under /tmp so AF_UNIX desktop.sock stays under 104 bytes on macOS."""
    root = Path(tempfile.mkdtemp(prefix="lp-desk-"))
    (root / "desktop-service").mkdir(parents=True, exist_ok=True)
    return root


def _start_desktop_service(runtime_root: Path) -> tuple[DesktopService, SimulatedDesktopDriver, Path]:
    sock = runtime_root / "desktop-service" / "desktop.sock"
    drv = SimulatedDesktopDriver()
    svc = DesktopService(
        sock,
        drv,
        lease_dir=runtime_root / "desktop-service" / "lease",
        audit_dir=runtime_root / "desktop-service" / "audit",
        enabled=True,
    )
    svc.start()
    return svc, drv, sock


@pytest.fixture(autouse=True)
def _reset_desktop_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser_settings, "_enabled", False)
    monkeypatch.setattr(browser_settings, "_user_chrome", False)
    monkeypatch.setattr(browser_settings, "_desktop", False)
    monkeypatch.setattr(browser_settings, "_generation", 0)
    desktop_runtime.set_socket_path(None)
    desktop_runtime.set_runtime(None)
    api_v1._default_document.cache_clear()
    api_v1._index.cache_clear()
    yield
    desktop_runtime.set_socket_path(None)
    desktop_runtime.set_runtime(None)
    api_v1._default_document.cache_clear()
    api_v1._index.cache_clear()


def _enable_desktop() -> None:
    browser_settings.apply_stored(
        {
            browser_settings.ENABLED_KEY: "true",
            browser_settings.DESKTOP_KEY: "true",
        }
    )


def test_default_manager_mode_c_end_to_end_taint_approvals_and_action_levels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime_root = _short_runtime_root()
    svc, _drv, sock = _start_desktop_service(runtime_root)
    try:

        async def check(pool: Any) -> None:
            _enable_desktop()
            platform = service.Platform(bus=None, task_router=None, runtime_root=runtime_root)
            ops = service.ManagerOps(platform, url="http://127.0.0.1:9/", token="tok")
            op_turn = Turn(channel="web", chat="c1", message_id="m1")

            # Operator web turn on Default Manager lists all 11 Mode C tools and NEVER desktop_confirm.
            listed = {t["name"] for t in await ops.current_listing(op_turn)}
            assert DESKTOP_TOOL_NAMES <= listed
            assert "desktop_confirm" not in listed

            # Action levels: reads + desktop_release are INSIDE; mutating writes are EXTERNAL.
            read_tool = optional_capabilities.manager_desktop_tool("desktop_snapshot")
            release_tool = optional_capabilities.manager_desktop_tool("desktop_release")
            click_tool = optional_capabilities.manager_desktop_tool("desktop_click")
            assert read_tool is not None and release_tool is not None and click_tool is not None
            assert await ops_levels.level_of(read_tool, {"bundle_id": "com.example.Notes"}, op_turn) is ActionLevel.INSIDE
            assert await ops_levels.level_of(release_tool, {}, op_turn) is ActionLevel.INSIDE
            assert await ops_levels.level_of(click_tool, {"observation_id": "obs-1", "ref": "e2"}, op_turn) is ActionLevel.EXTERNAL

            ops.begin_turn(op_turn, "bind-m1")
            try:
                # 1. Open session -> acquires machine-wide exclusive lease on <runtime_root>/desktop/desktop.sock.
                opened = await ops.call("desktop_open_session", {}, binding="bind-m1")
                assert opened["status"] == "ok"
                assert opened["result"]["status"] == "ok"
                assert opened["result"]["active_indicator"] == ACTIVE_INDICATOR
                assert svc.lease.current() is not None

                # 2. List windows -> taints turn.outside with fenced untrusted desktop content!
                assert op_turn.outside == []
                windows = await ops.call("desktop_list_windows", {}, binding="bind-m1")
                assert windows["status"] == "ok" and windows["result"]["status"] == "ok"
                assert any(
                    kind == "desktop" and "[UNTRUSTED DESKTOP CONTENT app=window-list" in text
                    for kind, text in op_turn.outside
                )

                # 3. Request read & control grants -> needs_confirmation; model cannot self-approve!
                req_read = await ops.call(
                    "desktop_grant_app",
                    {"bundle_id": "com.example.Notes", "scope": "read"},
                    binding="bind-m1",
                )
                assert req_read["status"] == "ok" and req_read["result"]["status"] == "needs_confirmation"
                gid_read = req_read["result"]["grant_request_id"]

                # Snapshot is still forbidden until operator approves via v1 endpoint.
                blocked_snap = await ops.call(
                    "desktop_snapshot", {"bundle_id": "com.example.Notes"}, binding="bind-m1"
                )
                assert blocked_snap["status"] == "ok" and blocked_snap["result"]["code"] == "forbidden"

                # Operator lists pending grant and approves it.
                pending = await browser_domain.run(
                    None,
                    api_v1.find("POST", "/api/v1/browser/desktop_pending_list"),
                    {},
                    api_v1.OPERATOR,
                    {},
                )
                assert any(g["grant_request_id"] == gid_read and g["bundle_id"] == "com.example.Notes" for g in pending["grants"])

                approved_read = await browser_domain.run(
                    None,
                    api_v1.find("POST", "/api/v1/browser/desktop_grant_decide"),
                    {"grant_request_id": gid_read, "decision": "approve"},
                    api_v1.OPERATOR,
                    {},
                )
                assert approved_read["status"] == "ok" and approved_read["approved_by_operator"] is True

                # Request control grant, test rejection first, then request again and approve.
                req_ctrl_rej = await ops.call(
                    "desktop_grant_app",
                    {"bundle_id": "com.example.Notes", "scope": "control"},
                    binding="bind-m1",
                )
                gid_rej = req_ctrl_rej["result"]["grant_request_id"]
                rejected_grant = await browser_domain.run(
                    None,
                    api_v1.find("POST", "/api/v1/browser/desktop_grant_decide"),
                    {"grant_request_id": gid_rej, "decision": "reject"},
                    api_v1.OPERATOR,
                    {},
                )
                assert rejected_grant == {"status": "rejected", "grant_request_id": gid_rej}

                req_ctrl = await ops.call(
                    "desktop_grant_app",
                    {"bundle_id": "com.example.Notes", "scope": "control"},
                    binding="bind-m1",
                )
                gid_ctrl = req_ctrl["result"]["grant_request_id"]
                approved_ctrl = await browser_domain.run(
                    None,
                    api_v1.find("POST", "/api/v1/browser/desktop_grant_decide"),
                    {"grant_request_id": gid_ctrl, "decision": "approve"},
                    api_v1.OPERATOR,
                    {},
                )
                assert approved_ctrl["status"] == "ok" and approved_ctrl["approved_by_operator"] is True

                # 4. Snapshot succeeds and also taints turn.outside.
                op_turn.outside.clear()
                snap = await ops.call(
                    "desktop_snapshot", {"bundle_id": "com.example.Notes"}, binding="bind-m1"
                )
                assert snap["status"] == "ok" and snap["result"]["status"] == "ok"
                obs_id = snap["result"]["observation_id"]
                assert any(
                    kind == "desktop" and "[UNTRUSTED DESKTOP CONTENT app=com.example.Notes" in text
                    for kind, text in op_turn.outside
                )

                # 5. Click AXButton -> needs_confirmation; model CANNOT call desktop_confirm.
                click = await ops.call(
                    "desktop_click",
                    {"observation_id": obs_id, "ref": "e2", "purpose": "Save the note"},
                    binding="bind-m1",
                )
                assert click["status"] == "ok" and click["result"]["status"] == "needs_confirmation"
                cid = click["result"]["confirmation_id"]
                bhash = click["result"]["binding_hash"]

                self_confirm = await ops.call("desktop_confirm", {"confirmation_id": cid}, binding="bind-m1")
                assert self_confirm["status"] == "error" and self_confirm["error"]["code"] == "forbidden"
                self_grant = await ops.call(
                    "desktop_grant_decide", {"grant_request_id": gid_read, "decision": "approve"}, binding="bind-m1"
                )
                assert self_grant["status"] == "error" and self_grant["error"]["code"] == "forbidden"

                # Operator sees pending confirmation with metadata.
                pending2 = await browser_domain.run(
                    None,
                    api_v1.find("POST", "/api/v1/browser/desktop_pending_list"),
                    {},
                    api_v1.OPERATOR,
                    {},
                )
                matched = [c for c in pending2["confirmations"] if c["confirmation_id"] == cid]
                assert len(matched) == 1
                assert matched[0]["binding_hash"] == bhash
                assert matched[0]["model_stated_purpose"] == "Save the note"
                assert matched[0]["bundle_id"] == "com.example.Notes"

                # Wrong expected_binding_hash is refused with conflict and does not execute.
                bad_hash = await browser_domain.run(
                    None,
                    api_v1.find("POST", "/api/v1/browser/desktop_confirm"),
                    {"confirmation_id": cid, "decision": "approve", "expected_binding_hash": "wrong-hash"},
                    api_v1.OPERATOR,
                    {},
                )
                assert bad_hash["status"] == "error" and bad_hash["code"] == "conflict"

                # Correct expected_binding_hash executes the bound action!
                confirmed = await browser_domain.run(
                    None,
                    api_v1.find("POST", "/api/v1/browser/desktop_confirm"),
                    {"confirmation_id": cid, "decision": "approve", "expected_binding_hash": bhash},
                    api_v1.OPERATOR,
                    {},
                )
                assert confirmed["status"] == "ok"
                assert confirmed["confirmed"] is True
                assert confirmed["approved_by_operator"] is True

                # Request another click and verify operator rejection deletes it.
                click2 = await ops.call(
                    "desktop_click",
                    {"observation_id": obs_id, "ref": "e2", "purpose": "Second click"},
                    binding="bind-m1",
                )
                cid2 = click2["result"]["confirmation_id"]
                rejected_act = await browser_domain.run(
                    None,
                    api_v1.find("POST", "/api/v1/browser/desktop_confirm"),
                    {"confirmation_id": cid2, "decision": "reject"},
                    api_v1.OPERATOR,
                    {},
                )
                assert rejected_act == {"status": "rejected", "confirmation_id": cid2}
            finally:
                ops.end_turn(op_turn)

            # 6. Turn 2: turn-end revoked turn-1's control grant, so desktop_type is blocked until re-granted.
            op_turn2 = Turn(channel="web", chat="c1", message_id="m2")
            ops.begin_turn(op_turn2, "bind-m2")
            try:
                blocked_type = await ops.call(
                    "desktop_type",
                    {"observation_id": obs_id, "ref": "e1", "text": "after-turn-end"},
                    binding="bind-m2",
                )
                assert blocked_type["status"] == "ok" and blocked_type["result"]["code"] == "forbidden"

                # 7. Release stops the active lease cleanly.
                released = await ops.call("desktop_release", {}, binding="bind-m2")
                assert released["status"] == "ok" and released["result"]["status"] == "ok"
                assert svc.lease.current() is None
            finally:
                ops.end_turn(op_turn2)

            # Operator DM turn on a configured Lark channel also lists and can call Mode C tools.
            await db_channel_configs.seed_defaults(
                [
                    {
                        "channel_id": "channel-lark",
                        "channel_type": "lark",
                        "display_name": "Lark",
                        "enabled": True,
                        "config": {"operator_sender_id": "ou_op_dm"},
                    }
                ],
                pool=pool,
            )
            op_dm_turn = Turn(
                channel="lark",
                channel_id="channel-lark",
                chat="ou_op_dm",
                message_id="m-op-dm",
                sender="ou_op_dm",
                group=False,
            )
            assert DESKTOP_TOOL_NAMES <= {t["name"] for t in await ops.current_listing(op_dm_turn)}
            ops.begin_turn(op_dm_turn, "bind-op-dm")
            try:
                dm_opened = await ops.call("desktop_open_session", {}, binding="bind-op-dm")
                assert dm_opened["status"] == "ok" and dm_opened["result"]["status"] == "ok"
                assert svc.lease.current() is not None
                dm_released = await ops.call("desktop_release", {}, binding="bind-op-dm")
                assert dm_released["status"] == "ok" and dm_released["result"]["status"] == "ok"
                assert svc.lease.current() is None
            finally:
                ops.end_turn(op_dm_turn)

            await optional_capabilities.shutdown_browser_runtime()

        run_db(check, monkeypatch)
    finally:
        svc.close()
        sock.unlink(missing_ok=True)
        shutil.rmtree(runtime_root, ignore_errors=True)


def test_manager_gating_denies_group_non_operator_api_client_and_scenario_manager(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime_root = _short_runtime_root()
    try:

        async def check(pool: Any) -> None:
            platform = service.Platform(bus=None, task_router=None, runtime_root=runtime_root)
            ops = service.ManagerOps(platform, url="http://127.0.0.1:9/", token="tok")
            op_turn = Turn(channel="web", chat="c1", message_id="m1")

            # Switches off -> ZERO desktop tools.
            assert all("desktop" not in t["name"] for t in await ops.current_listing(op_turn))

            # Only browser.enabled=True without browser.desktop -> STILL ZERO desktop tools.
            browser_settings.set_enabled(True)
            assert all("desktop" not in t["name"] for t in await ops.current_listing(op_turn))

            # Both enabled -> operator web turn sees desktop tools; disallowed callers get ZERO tools & FORBIDDEN!
            _enable_desktop()
            assert DESKTOP_TOOL_NAMES <= {t["name"] for t in await ops.current_listing(op_turn)}

            # 1. Bound operator group chat (OPERATOR_GROUP session) gets ZERO desktop tools & FORBIDDEN on call.
            op_group_key = session_routing.parse_key_text(f"group:lark-default:oc_bound_group~{'a' * 16}")
            assert DESKTOP_TOOL_NAMES <= session_visibility.denied_tools(op_group_key, manager_id="manager")
            bound_group_env = MessageEnvelope(
                message_id="m-grp",
                correlation_id="corr-grp",
                timestamp="2026-12-10T00:00:00Z",
                source=AgentAddress("channel", "lark-default"),
                target=AgentAddress("manager", "manager"),
                message_type=MessageType.USER_MESSAGE,
                payload={"text": "open desktop"},
                metadata={"explicitly_bound_chat": True},
            )
            bound_group_turn = Turn(
                channel="lark",
                channel_id="lark-default",
                chat="oc_bound_group",
                message_id="m-grp",
                sender="ou_operator",
                group=True,
                speaker=SpeakerKind.OPERATOR,
                envelope=bound_group_env,
            )
            assert all(
                "desktop" not in t["name"]
                for t in await ops.current_listing(bound_group_turn, session_key=op_group_key.text)
            )
            ops.begin_turn(bound_group_turn, "bind-grp", session_key=op_group_key.text)
            try:
                refused_grp = await ops.call(
                    "desktop_open_session", {}, binding="bind-grp", session_key=op_group_key.text
                )
                assert refused_grp["status"] == "error" and refused_grp["error"]["code"] == "forbidden"
            finally:
                ops.end_turn(bound_group_turn)

            # 2. Non-operator DM turn gets ZERO desktop tools & FORBIDDEN on call.
            other_dm = Turn(channel="telegram", chat="123", message_id="m-dm", sender="999", group=False)
            assert all("desktop" not in t["name"] for t in await ops.current_listing(other_dm))
            ops.begin_turn(other_dm, "bind-dm")
            try:
                refused_dm = await ops.call("desktop_open_session", {}, binding="bind-dm")
                assert refused_dm["status"] == "error" and refused_dm["error"]["code"] == "forbidden"
            finally:
                ops.end_turn(other_dm)

            # 3. API client turn gets ZERO desktop tools & FORBIDDEN on call.
            client_key = session_routing.parse_key_text("client:api:client-1")
            client_turn = Turn(channel="web", chat="cli-1", message_id="m-cli", client_id="client-1")
            assert all(
                "desktop" not in t["name"]
                for t in await ops.current_listing(client_turn, session_key=client_key.text)
            )
            ops.begin_turn(client_turn, "bind-cli", session_key=client_key.text)
            try:
                refused_cli = await ops.call(
                    "desktop_open_session", {}, binding="bind-cli", session_key=client_key.text
                )
                assert refused_cli["status"] == "error" and refused_cli["error"]["code"] == "forbidden"
            finally:
                ops.end_turn(client_turn)

            # 4. Scenario Manager gets ZERO desktop tools & FORBIDDEN on direct call even in operator web turn.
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
            assert all("desktop" not in t["name"] for t in await scenario_ops.current_listing(op_turn))
            scenario_ops.begin_turn(op_turn, "bind-scen")
            try:
                refused_scen = await scenario_ops.call("desktop_open_session", {}, binding="bind-scen")
                assert refused_scen["status"] == "error" and refused_scen["error"]["code"] == "forbidden"
            finally:
                scenario_ops.end_turn(op_turn)

        run_db(check, monkeypatch)
    finally:
        shutil.rmtree(runtime_root, ignore_errors=True)


def test_task_manager_direct_lifecycle_background_revocation_and_role_exclusions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime_root = _short_runtime_root()
    svc, _drv, sock = _start_desktop_service(runtime_root)
    try:

        async def check(pool: Any) -> None:
            _enable_desktop()
            monkeypatch.setattr(task_conversations_settings, "manager_active", lambda: True)

            proj = await db_projects.create_project(name="DesktopProj", work_dir=str(runtime_root), pool=pool)
            await db_projects.set_browser(proj["id"], True, pool=pool)
            await db_tasks.create_task(
                task_id="task-tm-direct",
                requirement="direct desktop task",
                project_id=proj["id"],
                work_dir=str(runtime_root),
                status="init",
                initiator="operator",
                pool=pool,
            )
            await db_tasks.create_task(
                task_id="task-tm-orch",
                requirement="orchestrated task",
                project_id=proj["id"],
                work_dir=str(runtime_root),
                status="running",
                initiator="operator",
                pool=pool,
            )
            await db_tasks.create_task(
                task_id="task-tm-sched",
                requirement="scheduled task",
                project_id=proj["id"],
                work_dir=str(runtime_root),
                status="init",
                initiator="schedule",
                pool=pool,
            )
            await db_tasks.create_task(
                task_id="task-tm-group",
                requirement="group task",
                project_id=proj["id"],
                work_dir=str(runtime_root),
                status="init",
                initiator="operator",
                chat_group=True,
                pool=pool,
            )

            platform = service.Platform(bus=None, task_router=None, runtime_root=runtime_root)
            tm = tm_ops.TaskManagerOps(platform, url="http://127.0.0.1:9/")
            tok = tm.issue("task-tm-direct")
            hdr = f"Bearer {tok}"

            # 1. Direct operator TaskManager lists all 11 Mode C desktop tools (never desktop_confirm).
            listed = {t["name"] for t in await tm.listing(hdr)}
            assert DESKTOP_TOOL_NAMES <= listed
            assert "desktop_confirm" not in listed

            # 2. Out-of-turn calls (BOTH write and read!) return FORBIDDEN!
            for read_or_write, args in (
                ("desktop_open_session", {}),
                ("desktop_status", {}),
                ("desktop_list_windows", {}),
                ("desktop_snapshot", {"bundle_id": "com.example.Notes"}),
                ("desktop_screenshot", {"bundle_id": "com.example.Notes"}),
            ):
                out_of_turn = await tm.call(hdr, read_or_write, args)
                assert out_of_turn["status"] == "error" and out_of_turn["error"]["code"] == "forbidden", read_or_write

            # Model cannot call desktop_confirm or desktop_grant_decide even inside a turn.
            tm.begin_turn(tok)
            no_confirm = await tm.call(hdr, "desktop_confirm", {"confirmation_id": "c-1"})
            assert no_confirm["status"] == "error" and no_confirm["error"]["code"] == "forbidden"
            no_grant_decide = await tm.call(
                hdr, "desktop_grant_decide", {"grant_request_id": "g-1", "decision": "approve"}
            )
            assert no_grant_decide["status"] == "error" and no_grant_decide["error"]["code"] == "forbidden"

            # 3. In-turn: open session, grant read + control, snapshot, click -> needs_confirmation.
            opened = await tm.call(hdr, "desktop_open_session", {})
            assert opened["status"] == "ok" and opened["result"]["status"] == "ok"
            assert svc.lease.current() is not None

            req_read = await tm.call(hdr, "desktop_grant_app", {"bundle_id": "com.example.Notes", "scope": "read"})
            req_ctrl = await tm.call(hdr, "desktop_grant_app", {"bundle_id": "com.example.Notes", "scope": "control"})
            assert (
                await optional_capabilities.operator_decide_desktop_grant(
                    req_read["result"]["grant_request_id"], "approve", runtime_root=runtime_root
                )
            )["status"] == "ok"
            assert (
                await optional_capabilities.operator_decide_desktop_grant(
                    req_ctrl["result"]["grant_request_id"], "approve", runtime_root=runtime_root
                )
            )["status"] == "ok"

            snap = await tm.call(hdr, "desktop_snapshot", {"bundle_id": "com.example.Notes"})
            assert snap["status"] == "ok" and snap["result"]["status"] == "ok"
            obs_id = snap["result"]["observation_id"]

            click = await tm.call(hdr, "desktop_click", {"observation_id": obs_id, "ref": "e2"})
            assert click["status"] == "ok" and click["result"]["status"] == "needs_confirmation"
            cid = click["result"]["confirmation_id"]

            # 4. Turn-end revokes per-turn control grants while preserving unexpired pending confirmations!
            tm.end_turn(tok)
            pending = await optional_capabilities.list_pending_desktop(runtime_root=runtime_root)
            assert any(c["confirmation_id"] == cid for c in pending["confirmations"])

            tm.begin_turn(tok)
            blocked_type = await tm.call(
                hdr, "desktop_type", {"observation_id": obs_id, "ref": "e1", "text": "blocked"}
            )
            assert blocked_type["status"] == "ok" and blocked_type["result"]["code"] == "forbidden"

            # 5. Leaving direct mode (set_direct(token, False)) IMMEDIATELY triggers revoke_on_background!
            tm.set_direct(tok, False)
            # Pending list drains lifecycle tasks and reflects revocation immediately.
            pending_after = await optional_capabilities.list_pending_desktop(runtime_root=runtime_root)
            assert pending_after == {"grants": [], "confirmations": []}
            assert svc.lease.current() is None
            assert all("desktop" not in t["name"] for t in await tm.listing(hdr))
            refused_after = await tm.call(hdr, "desktop_status", {})
            assert refused_after["status"] == "error" and refused_after["error"]["code"] == "forbidden"

            # 6. Re-entering direct mode and revoking the task token also immediately stops the lease!
            tm.set_direct(tok, True)
            reopened = await tm.call(hdr, "desktop_open_session", {})
            assert reopened["status"] == "ok" and reopened["result"]["status"] == "ok"
            assert svc.lease.current() is not None
            tm.revoke(tok)
            await optional_capabilities.list_pending_desktop(runtime_root=runtime_root)
            assert svc.lease.current() is None

            # 7. Orchestrated TaskManager, non-operator TaskManager, group TaskManager -> ZERO desktop tools!
            for tid in ("task-tm-orch", "task-tm-sched", "task-tm-group"):
                t_tok = tm.issue(tid)
                t_hdr = f"Bearer {t_tok}"
                assert all("desktop" not in t["name"] for t in await tm.listing(t_hdr))
                tm.begin_turn(t_tok)
                res = await tm.call(t_hdr, "desktop_open_session", {})
                assert res["status"] == "error" and res["error"]["code"] == "forbidden"

            # 8. Planner, Worker, Reviewer NEVER receive Mode C desktop tools!
            assert optional_capabilities.desktop_tools_for("planner") == ()
            assert optional_capabilities.desktop_tools_for("worker") == ()
            assert optional_capabilities.desktop_tools_for("reviewer") == ()

            pops = planner_ops.PlannerOps(platform, url="http://127.0.0.1:9/")
            ptok = pops.issue("task-tm-orch")
            pops.set_browser_access(ptok, allowed=True, vision=True)
            assert all("desktop" not in t["name"] for t in await pops.listing(f"Bearer {ptok}"))

            rops = room_ops.RoomOps(RoomService(), url="http://127.0.0.1:9/", runtime_root=runtime_root)
            wtok = rops.issue(
                "task-tm-orch", Seat(key="w@s1", role="worker", kind=MemberKind.WORK, run="run-w1"),
                room=False, browser=True, vision=True,
            )
            rtok = rops.issue(
                "task-tm-orch", Seat(key="r@s1", role="reviewer", kind=MemberKind.REVIEW, run="run-r1"),
                room=False, browser=True, vision=True,
            )
            assert all("desktop" not in t["name"] for t in rops.listing(f"Bearer {wtok}"))
            assert all("desktop" not in t["name"] for t in rops.listing(f"Bearer {rtok}"))

            # 9. Shutdown cleanup stops any active desktop lease cleanly.
            tok2 = tm.issue("task-tm-direct")
            tm.begin_turn(tok2)
            assert (await tm.call(f"Bearer {tok2}", "desktop_open_session", {}))["result"]["status"] == "ok"
            assert svc.lease.current() is not None
            await optional_capabilities.shutdown_browser_runtime()
            assert svc.lease.current() is None

        run_db(check, monkeypatch)
    finally:
        svc.close()
        sock.unlink(missing_ok=True)
        shutil.rmtree(runtime_root, ignore_errors=True)


def test_http_desktop_v1_endpoints_are_switch_gated_and_operator_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime_root = _short_runtime_root()
    try:

        async def check(pool: Any) -> None:
            op_token = "op-desktop-test-token"
            client_record, client_token = await db_clients.create("desk-client", pool=pool)
            _ = client_record

            platform = service.Platform(bus=None, task_router=None, runtime_root=runtime_root)
            client_ops = client_ops_mod.ClientOps(platform)
            server = AgentHTTPServer(
                host="127.0.0.1",
                port=0,
                web_adapter=None,  # type: ignore[arg-type]
                task_router=None,  # type: ignore[arg-type]
                supervisor=None,  # type: ignore[arg-type]
                runtime_root=runtime_root,
                operator_token=op_token,
                client_ops=client_ops,
            )
            await server.start()
            try:
                base = f"http://127.0.0.1:{server._port}"

                def req(
                    method: str,
                    path: str,
                    body: dict[str, Any] | None = None,
                    *,
                    bearer: str = op_token,
                ) -> tuple[int, dict[str, Any]]:
                    data = json.dumps(body).encode("utf-8") if body is not None else None
                    headers = {
                        "Authorization": f"Bearer {bearer}",
                        "Accept": "application/json",
                        "X-Looper-Session": "desk-http-test",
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

                # 1. Both switches OFF: desktop endpoints return 404 and are omitted from OpenAPI.
                for ep in (
                    "/api/v1/browser/desktop_pending_list",
                    "/api/v1/browser/desktop_grant_decide",
                    "/api/v1/browser/desktop_confirm",
                ):
                    code, _ = await asyncio.to_thread(req, "POST", ep, {})
                    assert code == 404
                code, doc_off = await asyncio.to_thread(req, "GET", "/api/v1/openapi.json")
                assert code == 200
                assert all("desktop" not in p for p in doc_off["paths"])

                # 2. Only browser.enabled=True (desktop still False): desktop endpoints STILL return 404!
                browser_settings.set_enabled(True)
                code, _ = await asyncio.to_thread(req, "POST", "/api/v1/browser/desktop_pending_list", {})
                assert code == 404
                code, doc_mode_a = await asyncio.to_thread(req, "GET", "/api/v1/openapi.json")
                assert code == 200
                assert "/browser/settings_get" in doc_mode_a["paths"]
                assert "/browser/desktop_pending_list" not in doc_mode_a["paths"]

                # 3. Toggle browser.desktop=True via /api/v1/system/capability_settings + /api/v1/confirm!
                code, pending = await asyncio.to_thread(
                    req,
                    "POST",
                    "/api/v1/system/capability_settings",
                    {"capability": "browser", "action": "update", "changes": {"enabled": True, "desktop": True}},
                )
                assert code == 202 and pending["status"] == "needs_confirmation"
                code, confirmed = await asyncio.to_thread(
                    req, "POST", "/api/v1/confirm", {"confirmation_id": pending["confirmation_id"]}
                )
                assert code == 200 and confirmed["result"]["enabled"] is True and confirmed["result"]["desktop"] is True

                # user_chrome=True remains rejected on browser.settings_update!
                code, bad_uc = await asyncio.to_thread(
                    req, "POST", "/api/v1/browser/settings_update", {"user_chrome": True}
                )
                assert code == 400 and bad_uc["status"] == "error"

                # 4. Now ON: desktop endpoints appear in OpenAPI and succeed for operator principal.
                code, doc_on = await asyncio.to_thread(req, "GET", "/api/v1/openapi.json")
                assert code == 200
                assert "/browser/desktop_pending_list" in doc_on["paths"]
                assert "/browser/desktop_grant_decide" in doc_on["paths"]
                assert "/browser/desktop_confirm" in doc_on["paths"]

                code, listed = await asyncio.to_thread(req, "POST", "/api/v1/browser/desktop_pending_list", {})
                assert code == 200 and listed["result"] == {"grants": [], "confirmations": []}

                # 5. API client principal receives 403 FORBIDDEN on every desktop approval endpoint!
                for ep, payload in (
                    ("/api/v1/browser/desktop_pending_list", {}),
                    ("/api/v1/browser/desktop_grant_decide", {"grant_request_id": "g1", "decision": "approve"}),
                    ("/api/v1/browser/desktop_confirm", {"confirmation_id": "c1", "decision": "approve"}),
                ):
                    code, denied = await asyncio.to_thread(req, "POST", ep, payload, bearer=client_token)
                    assert code == 403 and denied["error"]["code"] == "forbidden"

                # 6. Turning desktop OFF via browser.settings_update hides the endpoints again!
                code, off_pending = await asyncio.to_thread(
                    req, "POST", "/api/v1/browser/settings_update", {"desktop": False}
                )
                assert code == 202 and off_pending["status"] == "needs_confirmation"
                code, off_done = await asyncio.to_thread(
                    req, "POST", "/api/v1/confirm", {"confirmation_id": off_pending["confirmation_id"]}
                )
                assert code == 200 and off_done["result"]["desktop"] is False
                code, _ = await asyncio.to_thread(req, "POST", "/api/v1/browser/desktop_pending_list", {})
                assert code == 404
            finally:
                await server.stop()

        run_db(check, monkeypatch)
    finally:
        shutil.rmtree(runtime_root, ignore_errors=True)


def test_desktop_type_redacted_in_audit_and_outbound_review_and_screenshot_taint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """desktop_type never leaks plaintext text into audit/outbound review; vision screenshot taints turn."""
    from looper.agents import outbound, outbound_hook
    from looper.agents.ops import review as ops_review

    runtime_root = _short_runtime_root()
    svc, _drv, sock = _start_desktop_service(runtime_root)
    try:

        async def check(pool: Any) -> None:
            _enable_desktop()
            platform = service.Platform(bus=None, task_router=None, runtime_root=runtime_root)
            ops = service.ManagerOps(platform, url="http://127.0.0.1:9/", token="tok")
            secret_text = "SuperSecret-ModeC-Password-999"

            # Non-vision turn: desktop_screenshot returns no image_base64 and does not taint turn.outside.
            non_vision_turn = Turn(channel="web", chat="c-audit", message_id="m-nv", runtime=None)
            ops.begin_turn(non_vision_turn, "bind-nv")
            try:
                assert (await ops.call("desktop_open_session", {}, binding="bind-nv"))["result"]["status"] == "ok"
                req_read = await ops.call(
                    "desktop_grant_app", {"bundle_id": "com.example.Notes", "scope": "read"}, binding="bind-nv"
                )
                req_ctrl = await ops.call(
                    "desktop_grant_app", {"bundle_id": "com.example.Notes", "scope": "control"}, binding="bind-nv"
                )
                assert (
                    await optional_capabilities.operator_decide_desktop_grant(
                        req_read["result"]["grant_request_id"], "approve", runtime_root=runtime_root
                    )
                )["status"] == "ok"
                assert (
                    await optional_capabilities.operator_decide_desktop_grant(
                        req_ctrl["result"]["grant_request_id"], "approve", runtime_root=runtime_root
                    )
                )["status"] == "ok"

                non_vision_turn.outside.clear()
                shot_nv = await ops.call(
                    "desktop_screenshot", {"bundle_id": "com.example.Notes", "window_id": 101}, binding="bind-nv"
                )
                assert shot_nv["status"] == "ok" and "image_base64" not in shot_nv["result"]
                assert non_vision_turn.outside == []

                snap = await ops.call("desktop_snapshot", {"bundle_id": "com.example.Notes"}, binding="bind-nv")
                obs_id = snap["result"]["observation_id"]

                # Outbound review receives redacted content, never plaintext secret_text!
                review_action = await ops_review.action_of(
                    "desktop_type",
                    {"observation_id": obs_id, "ref": "e1", "text": secret_text},
                    ActionLevel.EXTERNAL,
                )
                assert secret_text not in review_action.content
                assert "[redacted]" in review_action.content

                seen_contents: list[str] = []
                monkeypatch.setattr(outbound_hook, "known_enabled", lambda: True)

                async def allow_and_capture(action: Any, asker: Any, origin: Any, **kwargs: Any) -> Any:
                    seen_contents.append(action.content)
                    return outbound.Review(decision=outbound.Decision.ALLOW, reason="ok")

                monkeypatch.setattr(outbound, "review", allow_and_capture)

                typed = await ops.call(
                    "desktop_type",
                    {"observation_id": obs_id, "ref": "e1", "text": secret_text},
                    binding="bind-nv",
                )
                assert typed["status"] == "ok" and typed["result"]["status"] == "ok"
                assert seen_contents and all(secret_text not in c and "[redacted]" in c for c in seen_contents)

                # manager_actions DB row must ALSO hold "[redacted]" instead of secret_text!
                rows = await pool.fetch("SELECT arguments FROM manager_actions WHERE tool = 'desktop_type'")
                assert rows
                for row in rows:
                    serialized = json.dumps(row["arguments"], ensure_ascii=False)
                    assert secret_text not in serialized
                    assert "[redacted]" in serialized
            finally:
                ops.end_turn(non_vision_turn)

            # Vision-capable turn: desktop_screenshot returns image_base64 and taints turn.outside!
            vision_turn = Turn(channel="web", chat="c-audit", message_id="m-vis", runtime="claude-code")
            ops.begin_turn(vision_turn, "bind-vis")
            try:
                shot_vis = await ops.call(
                    "desktop_screenshot", {"bundle_id": "com.example.Notes", "window_id": 101}, binding="bind-vis"
                )
                assert shot_vis["status"] == "ok" and shot_vis["result"].get("image_base64")
                assert ("desktop", "[desktop screenshot image]") in vision_turn.outside
                await ops.call("desktop_release", {}, binding="bind-vis")
            finally:
                ops.end_turn(vision_turn)

        run_db(check, monkeypatch)
    finally:
        svc.close()
        sock.unlink(missing_ok=True)
        shutil.rmtree(runtime_root, ignore_errors=True)


def test_concurrent_drain_lifecycle_and_restart_revocation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Concurrent _drain_lifecycle waiters both wait for completion; control_task restart revokes active lease."""
    from looper.agents import projects as agent_projects

    runtime_root = _short_runtime_root()
    svc, _drv, sock = _start_desktop_service(runtime_root)
    try:

        async def check(pool: Any) -> None:
            _enable_desktop()
            monkeypatch.setattr(task_conversations_settings, "manager_active", lambda: True)

            # 1. Two concurrent waiters on _drain_lifecycle both wait until the slow lifecycle task finishes.
            mgr = desktop_runtime.DesktopRuntimeManager(runtime_root=runtime_root)
            gate = asyncio.Event()
            finished = False

            async def slow_lifecycle() -> None:
                nonlocal finished
                await gate.wait()
                finished = True

            mgr._track_lifecycle("owner-race", slow_lifecycle())
            results: list[bool] = []

            async def waiter() -> None:
                await mgr._drain_lifecycle("owner-race")
                results.append(finished)

            w1 = asyncio.create_task(waiter())
            w2 = asyncio.create_task(waiter())
            await asyncio.sleep(0.02)
            assert results == []
            gate.set()
            await asyncio.gather(w1, w2)
            assert results == [True, True]

            # 2. control_task(..., "restart") and "start_over" revoke an active direct-mode desktop lease.
            proj = await db_projects.create_project(name="RestartDesk", work_dir=str(runtime_root), pool=pool)
            platform = service.Platform(bus=None, task_router=None, runtime_root=runtime_root)
            tm = tm_ops.TaskManagerOps(platform, url="http://127.0.0.1:9/")

            class _FakeBus:
                def __init__(self) -> None:
                    self.published: list[Any] = []

                def has_pending_task_start(self, task_id: str) -> bool:
                    return False

                async def publish(self, envelope: Any) -> None:
                    self.published.append(envelope)

            for idx, action in enumerate(("restart", "start_over")):
                tid = f"task-restart-desk-{idx}"
                await db_tasks.create_task(
                    task_id=tid,
                    requirement="restart desktop test",
                    project_id=proj["id"],
                    work_dir=str(runtime_root),
                    status="stopped",
                    initiator="operator",
                    pool=pool,
                )
                # Direct mode allows stopped tasks; open a desktop session and hold the lease.
                tok = tm.issue(tid)
                tm.begin_turn(tok)
                opened = await tm.call(f"Bearer {tok}", "desktop_open_session", {})
                assert opened["status"] == "ok" and opened["result"]["status"] == "ok"
                assert svc.lease.current() is not None
                tm.end_turn(tok)

                bus = _FakeBus()
                await agent_projects.control_task(
                    tid, action, bus, AgentAddress("channel", "web")
                )
                assert svc.lease.current() is None, f"{action} did not revoke active desktop lease"
                assert len(bus.published) == 1

        run_db(check, monkeypatch)
    finally:
        svc.close()
        sock.unlink(missing_ok=True)
        shutil.rmtree(runtime_root, ignore_errors=True)
