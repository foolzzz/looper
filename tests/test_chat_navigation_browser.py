"""Work workbench navigation and retired #chat / #todo routes through the built dashboard."""
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import json
from threading import Thread

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.installed


@pytest.fixture(scope="module")
def dashboard_url(staged_dashboard_dir):
    class QuietHandler(SimpleHTTPRequestHandler):
        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(staged_dashboard_dir)))
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()


@pytest.fixture
def dashboard(dashboard_url):
    from playwright.sync_api import Error, sync_playwright

    with sync_playwright() as driver:
        browser = driver.chromium.launch(headless=True, timeout=15000)
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page.set_default_timeout(5000)
        page.add_init_script("""if (localStorage.getItem('looper-chat-session-id') === null) {
            localStorage.setItem('looper-chat-session-id', 'session-b');
        }""")
        calls, held = [], []
        state = {"calls": calls, "held": held, "work_switch": "off"}

        def api(route):
            path = route.request.url.split("/api/v1/")[-1]
            body = route.request.post_data_json or {}
            calls.append((path, body))
            if path == "task_conversations/get":
                if state["work_switch"] == "404":
                    route.fulfill(status=404, json={"status": "error", "error": {"code": "not_found", "message": "not found"}})
                    return
                result = {"enabled": False}
            elif path == "operator_chat/targets":
                result = {"targets": [
                    {"kind": "manager", "id": "manager", "can_send": True},
                    {"kind": "planner", "id": "planner-task-a", "task_id": "task-a", "name": "Task A", "status": "running", "can_send": True},
                ]}
            elif path == "operator_chat/messages":
                sid = body.get("session_id", "")
                result = {"messages": [
                    {"message_id": f"{sid}-old", "role": "user", "content": f"History of {sid}", "created_at": "2026-01-01T00:00:00Z"}
                ]}
            elif path == "operator_chat/turn":
                result = {"turn": None}
            elif path == "chat_settings/get":
                result = {"stop_enabled": False}
            elif path == "attention/settings_get":
                result = {"enabled": True}
            elif path == "attention/summary":
                result = {"read_at": "2026-01-01T00:00:00Z", "total": 0, "sections": []}
            elif path == "tasks/work_list":
                items = [{
                    "task_id": "task-a", "title": "Task A", "project_id": "p1", "project_name": "Alpha",
                    "status": "running", "group": "in_progress", "last_activity_at": "2026-01-01T00:00:00Z",
                    "last_seq": 1, "waiting_gates": 0, "needs_you": False, "unseen": False,
                }] if body.get("section") == "open" else []
                result = {"items": items, "schedules": [], "next_cursor": None}
            elif path == "tasks/detail":
                result = {
                    "task_id": "task-a", "name": "Task A", "title": "Task A", "project_id": "p1",
                    "project_name": "Alpha", "status": "running", "phase": "executing", "group": "in_progress",
                    "created_at": "2026-01-01T00:00:00Z", "steps": [], "gates": [], "waits": [], "progress": [],
                }
            elif path == "tasks/activity":
                result = {"activity": []}
            elif path == "tasks/mark_seen":
                result = {}
            elif path == "project_admin/list":
                result = {"projects": [], "projects_root": ""}
            elif path == "ops/gates/list":
                result = {"gates": [], "total": 0, "limit": 1, "offset": 0, "next_cursor": None, "has_more": False,
                          "counts": {"open": 0, "waiting_user": 0, "waiting_planner": 0, "closed": 0, "all": 0}}
            elif path == "intents/settings_get":
                result = {"enabled": False, "subscriptions": []}
            elif path == "system/overview":
                result = {
                    "tasks": {"total": 0, "other_statuses": {}},
                    "agents": {"manager": None, "planners": [], "workers": [], "reviewers": []},
                    "projects": [], "idle_projects": 0, "health": {"unhealthy": []},
                    "schedules": {"total": 0, "enabled": 0, "next": [], "failing": [], "skipped_today": {}},
                    "spend_today": {"since": "", "provider_priced_usd": 0, "equivalent_usd": 0, "runs": 0, "running": 0, "unpriced_runs": 0},
                    "processes": [],
                }
            elif path == "system/status":
                result = {"status": "running", "agents": {}, "channels": {}, "tasks": {"total": 0, "running": 0, "completed": 0}, "checks": []}
            elif path == "operator_chat/send":
                result = {"correlation_id": "reply-work"}
            elif path == "operator_chat/reply_events":
                events = [
                    ("agent.phase", {"label": "Working"}),
                    ("answer.delta", {"text": "Manager reply from Work"}),
                    ("turn.completed", {}),
                    ("answer.final", {"text": "Manager reply from Work", "outcome": "answered"}),
                ]
                route.fulfill(content_type="text/event-stream", body="".join(
                    f"event: {kind}\ndata: {json.dumps(data)}\n\n" for kind, data in events))
                return
            elif path == "operator_chat/thread_events":
                held.append(route)
                return
            else:
                route.fulfill(status=503, json={"status": "error", "error": {"code": "unavailable", "message": "Outside fixture"}})
                return
            route.fulfill(json={"status": "ok", "result": result})

        page.route("**/api/**", api)
        try:
            yield page, dashboard_url, state
        finally:
            for route in held:
                try:
                    route.abort()
                except Error:
                    pass
            context.close()
            browser.close()


@pytest.mark.parametrize("work_switch", ["off", "404"])
def test_sidebar_always_shows_work_and_omits_chat_and_needs_you(dashboard, work_switch):
    from playwright.sync_api import expect

    page, base, state = dashboard
    state["work_switch"] = work_switch
    page.goto(f"{base}/#dashboard")
    nav = page.get_by_role("complementary", name="Navigation")
    expect(nav.get_by_role("button", name="Work 工作台", exact=True)).to_be_visible()
    expect(nav.get_by_role("button", name="Chat", exact=True)).to_have_count(0)
    expect(nav.get_by_role("button", name="Needs you", exact=True)).to_have_count(0)
    nav.get_by_role("button", name="Work 工作台", exact=True).click()
    expect(page).to_have_url(f"{base}/#work")
    expect(page.get_by_text("History of session-b", exact=True)).to_be_visible()


@pytest.mark.parametrize("legacy,expected", [
    ("#chat", "#work/manager"),
    ("#chat?conversation=session-b", "#work/manager"),
    ("#chat?target=planner-task-a", "#work/task/task-a"),
    ("#todo", "#work/manager"),
])
def test_retired_chat_and_todo_routes_redirect_to_work(dashboard, legacy, expected):
    from playwright.sync_api import expect

    page, base, _ = dashboard
    page.goto(f"{base}/{legacy}")
    expect(page).to_have_url(f"{base}/{expected}")


def test_work_manager_sends_and_streams_reply(dashboard):
    from playwright.sync_api import expect

    page, base, _ = dashboard
    page.goto(f"{base}/#work/manager")
    box = page.get_by_role("textbox", name="消息", exact=True)
    expect(box).to_be_visible()
    box.fill("Hello from Work")
    box.press("Enter")
    expect(page.get_by_text("Manager reply from Work", exact=True)).to_be_visible()
