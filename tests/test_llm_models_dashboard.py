"""Disposable real-server/browser smoke for Dashboard model configuration.

Browser cases require optional Playwright and its Chromium browser; neither
is part of the test dependency extra.
Set LOOPER_TEST_DATABASE_URL to a disposable PostgreSQL server with CREATEDB.
The URL is used only to create/drop a fresh database, never as the app database.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit

import pytest

from evals.prompt_regression.runner import Api, EvalError, fresh_database, free_port
from looper import ops_config
from looper.agents import operator_auth
from tests.dashboard_sign_in import sign_in_playwright

REPO_ROOT = Path(__file__).resolve().parents[1]
SEED_NAME = "Isolated browser smoke project"


@pytest.fixture
def database_admin_url():
    url = os.environ.get("LOOPER_TEST_DATABASE_URL")
    if not url:
        pytest.skip("UNTESTED: set LOOPER_TEST_DATABASE_URL to a disposable PostgreSQL server with CREATEDB")
    return url


@dataclass
class DashboardServer:
    api: Api
    database_url: str
    home: Path
    runtime_root: Path
    env: dict[str, str]
    process: subprocess.Popen
    log_path: Path


def _database_state(url):
    async def read():
        import asyncpg

        conn = await asyncpg.connect(url, timeout=5)
        try:
            return {"database": await conn.fetchval("SELECT current_database()"),
                    "channels": [tuple(row) for row in await conn.fetch(
                        "SELECT channel_id, enabled FROM channel_configs ORDER BY channel_id")]}
        finally:
            await conn.close()

    return asyncio.run(asyncio.wait_for(read(), timeout=10))


def _seed(url, work_dir):
    async def seed():
        import asyncpg

        from looper.agents.serve import seed_channel_configs
        from looper.db.connection import ensure_schema
        from looper.db.projects import create_project

        conn = await asyncpg.connect(url, timeout=5)
        try:
            await ensure_schema(conn)
            await seed_channel_configs(conn)
            await create_project(name=SEED_NAME, work_dir=str(work_dir), pool=conn)
        finally:
            await conn.close()

    asyncio.run(asyncio.wait_for(seed(), timeout=30))


def _wait_ready(server):
    deadline = time.monotonic() + 45
    while server.process.poll() is None:
        try:
            server.api.token = operator_auth.read_token(server.runtime_root)
            if server.api.token:
                server.api.post("/api/v1/system/status", {})["result"]
                return
        except (OSError, EvalError):
            pass
        if time.monotonic() >= deadline:
            break
        time.sleep(0.1)
    raise AssertionError(f"isolated server did not start:\n{server.log_path.read_text()}")


@contextmanager
def _running_dashboard(tmp_path, admin_url, *, port=None):
    home, root, work, bin_dir = (tmp_path / name for name in ("home", "runtime", "work", "bin"))
    for directory in (home, root, work, bin_dir):
        directory.mkdir()
    # An allowlist prevents ambient credentials, channel tokens, ops settings and
    # executable runtimes from entering the server; keep the suite's root guard.
    env = {key: value for key, value in os.environ.items()
           if key in ("LANG", "LC_ALL", "SYSTEMROOT", "TMPDIR") or key.startswith("PYTEST_LOOPER_")}
    env.update(HOME=str(home), PATH=str(bin_dir),
               PYTHONPATH=os.pathsep.join((str(REPO_ROOT / "tests/runtime_root_guard"), str(REPO_ROOT))),
               CLAUDE_CONFIG_DIR=str(home / ".claude"), CODEX_HOME=str(home / ".codex"),
               GROK_HOME=str(home / ".grok"), XDG_CONFIG_HOME=str(home / ".config"))
    with fresh_database(admin_url) as (url, _):
        _seed(url, work)
        port = free_port() if port is None else port
        ops = ops_config.OpsConfig(runtime_root=root, path=root / ops_config.FILE,
                                   database_url=url, port=port, operator_notes_root=str(home / "notes"))
        ops_config.write_private(ops.path, ops_config.render(ops))
        log_path = tmp_path / "serve.log"
        with log_path.open("w") as log:
            process = subprocess.Popen(
                [sys.executable, "-m", "looper.cli", "serve", "--host", "127.0.0.1", "--port", str(port),
                 "--runtime-root", str(root), "--config", str(ops.path)],
                cwd=work, env=env, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
            server = DashboardServer(Api(f"http://127.0.0.1:{port}", timeout=2), url, home, root, env, process, log_path)
            try:
                _wait_ready(server)
                yield server
            finally:
                if process.poll() is None:
                    process.send_signal(signal.SIGINT)
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait(timeout=5)


@pytest.fixture
def dashboard_port():
    port = os.environ.get("LOOPER_DASHBOARD_SMOKE_PORT")
    return int(port) if port else None


@pytest.fixture
def dashboard_server(tmp_path, database_admin_url, staged_dashboard_dir, dashboard_port, request):
    port = dashboard_port
    if request.node.originalname == "test_disabled_provider_refuses_manager_turn_and_can_be_enabled_again":
        configured = os.environ.get("LOOPER_PROVIDER_ENABLED_SMOKE_PORT")
        port = int(configured) if configured else port
    if request.node.originalname == "test_profile_form_chooses_model_protocol_and_enabled_provider":
        configured = os.environ.get("LOOPER_PROFILE_FORM_SMOKE_PORT")
        port = int(configured) if configured else port
    with _running_dashboard(tmp_path, database_admin_url, port=port) as server:
        yield server


@pytest.fixture
def chromium_browser(dashboard_server, tmp_path, monkeypatch):
    # Keep the server outside Playwright's sync event loop: fresh_database uses
    # asyncio.run() both to create the database and to drop it on teardown.
    playwright = pytest.importorskip(
        "playwright.sync_api", reason="UNTESTED: optional Playwright package missing", exc_type=ImportError)
    # Playwright finds its installed browser before HOME is isolated. Its driver
    # and Chromium then run with a throwaway HOME and profile.
    with playwright.sync_playwright() as driver:
        executable = Path(driver.chromium.executable_path)
    if not executable.is_file():
        pytest.skip("UNTESTED: Chromium missing; run `uv run --extra test python -m playwright install chromium`")
    monkeypatch.setenv("HOME", str(tmp_path / "browser-home"))
    (tmp_path / "browser-home").mkdir()
    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch(headless=True, executable_path=str(executable), timeout=15000)
        try:
            yield browser
        finally:
            browser.close()


@pytest.fixture
def dashboard_page(chromium_browser, dashboard_server):
    context = chromium_browser.new_context(viewport={"width": 1280, "height": 800})
    try:
        page = context.new_page()
        page.set_default_timeout(30000)
        page.set_default_navigation_timeout(45000)
        sign_in_playwright(page, dashboard_server.api.base_url, dashboard_server.api.token)
        yield page
    finally:
        context.close()


def test_dashboard_server_is_isolated(dashboard_server, tmp_path, staged_dashboard_dir):
    server = dashboard_server
    assert urlsplit(server.api.base_url).port != 8767
    assert server.database_url != os.environ["LOOPER_TEST_DATABASE_URL"]
    assert server.home.is_relative_to(tmp_path)
    assert server.runtime_root.is_relative_to(tmp_path)
    assert server.home != server.runtime_root
    for key in ("HOME", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "GROK_HOME", "XDG_CONFIG_HOME"):
        assert Path(server.env[key]).is_relative_to(tmp_path)
    assert server.env["PYTEST_LOOPER_STATIC_DIR"] == str(staged_dashboard_dir)
    assert not any(key.startswith(("LOOPER_", "LOOPX_")) for key in server.env)
    assert server.env["PATH"] == str(tmp_path / "bin")
    projects = server.api.post("/api/v1/project_admin/list", {})["result"]["projects"]
    assert [project["name"] for project in projects] == [SEED_NAME]
    state = _database_state(server.database_url)
    assert state["database"].startswith("looper_eval_")
    assert state["channels"] == [
        ("channel-lark", False), ("channel-lark_bot", False), ("channel-telegram", False),
    ]


@pytest.mark.installed
def test_browser_opens_own_dashboard_and_reads_seed(dashboard_page, dashboard_server, staged_dashboard_dir):
    expect = pytest.importorskip("playwright.sync_api", reason="UNTESTED: optional Playwright package missing").expect

    # Readiness is the rendered database seed; background dashboard requests
    # must not make the smoke wait for the whole page's network to become idle.
    response = dashboard_page.goto(dashboard_server.api.base_url, wait_until="domcontentloaded")
    assert response is not None and response.status == 200
    staged = (staged_dashboard_dir / "index.html").read_text()
    assert response.text() == staged
    expect(dashboard_page).to_have_title(staged.split("<title>", 1)[1].split("</title>", 1)[0])
    assert urlsplit(dashboard_page.url).netloc == urlsplit(dashboard_server.api.base_url).netloc
    dashboard_page.get_by_role("button", name="Work 工作台").click()
    expect(dashboard_page.get_by_role("region", name="项目").get_by_text(SEED_NAME, exact=True)).to_be_visible()


@pytest.mark.parametrize("failure_at", ["startup", "test"])
def test_failed_smoke_cleans_up_server_and_database(tmp_path, database_admin_url, monkeypatch, failure_at):
    started = []
    original = _wait_ready

    def wait_ready(server):
        started.append(server)
        if failure_at == "startup":
            raise RuntimeError("injected smoke failure")
        original(server)

    monkeypatch.setattr(sys.modules[__name__], "_wait_ready", wait_ready)
    with pytest.raises(RuntimeError, match="injected smoke failure"):
        with _running_dashboard(tmp_path, database_admin_url):
            raise RuntimeError("injected smoke failure")
    [server] = started
    assert server.process.poll() is not None
    with socket.socket() as probe:
        assert probe.connect_ex(("127.0.0.1", urlsplit(server.api.base_url).port)) != 0

    async def database_exists():
        import asyncpg

        conn = await asyncpg.connect(database_admin_url, timeout=5)
        try:
            return await conn.fetchval("SELECT EXISTS (SELECT FROM pg_database WHERE datname = $1)",
                                       urlsplit(server.database_url).path.lstrip("/"))
        finally:
            await conn.close()

    assert not asyncio.run(database_exists())


ACCOUNT = "Smoke account"
MODEL_NAME = "smoke-shared-model"
SECRET = "synthetic-dashboard-key-not-a-credential"


def _registry_state(server):
    """Read persisted identities, including while Playwright owns this thread's loop."""
    async def read():
        import asyncpg

        conn = await asyncpg.connect(server.database_url, timeout=5)
        try:
            return {
                "providers": [dict(r) for r in await conn.fetch(
                    "SELECT p.id, p.name, p.vendor_type, EXISTS (SELECT FROM llm_provider_secrets s "
                    "WHERE s.provider_id = p.id) AS key_set, EXISTS (SELECT FROM llm_provider_secrets s "
                    "WHERE s.provider_id = p.id AND s.api_key = $1) AS synthetic_key "
                    "FROM llm_providers p ORDER BY p.id", SECRET)],
                "endpoints": [dict(r) for r in await conn.fetch(
                    "SELECT provider_id, protocol, base_url FROM llm_provider_endpoints ORDER BY provider_id, protocol")],
                "models": [dict(r) for r in await conn.fetch(
                    "SELECT id, provider_id, name, protocol, context_window, input_usd_per_mtok "
                    "FROM llm_models ORDER BY id")],
                "profiles": [dict(r) for r in await conn.fetch(
                    "SELECT id, name, runtime_id, model_id, effort, custom_prompt FROM agent_profiles ORDER BY id")],
                "layers": [dict(r) for r in await conn.fetch(
                    "SELECT scope, role, profile_id FROM agent_setting_layers ORDER BY scope, role")],
                "channels": [dict(r) for r in await conn.fetch(
                    "SELECT channel_id, enabled FROM channel_configs ORDER BY channel_id")],
            }
        finally:
            await conn.close()

    def run():
        return asyncio.run(asyncio.wait_for(read(), timeout=10))

    with ThreadPoolExecutor(max_workers=1) as executor:
        return executor.submit(run).result(timeout=15)


@pytest.mark.parametrize("runtime, exact_model, compatible, incompatible", [
    ("claude-code", MODEL_NAME, "anthropic-messages", "openai-responses"),
    ("pi", MODEL_NAME, "openai-responses", "anthropic-messages"),
    ("dsh", "deepseek-flash[1m]", "anthropic-messages", "openai-responses"),
])
def test_incompatible_protocol_cannot_create_profile(dashboard_server, runtime, exact_model, compatible, incompatible):
    """Negative control: the same name on a different protocol must not pair."""
    api = dashboard_server.api
    if runtime != "claude-code":
        _register_dashboard_runtimes(dashboard_server)
    provider = api.post("/api/v1/provider_accounts/create", {"name": ACCOUNT, "vendor_type": "custom", "endpoints": [
        {"protocol": protocol, "base_url": "https://example.invalid/v1"}
        for protocol in (compatible, incompatible)]})["result"]["provider"]
    models = {protocol: api.post("/api/v1/ops/models/create", {
        "provider": provider["provider_id"], "name": exact_model, "protocol": protocol,
    })["result"]["model"] for protocol in (compatible, incompatible)}
    before = _registry_state(dashboard_server)
    assert before["profiles"]  # Positive control for the DB readback.
    with pytest.raises(EvalError, match=r"answered 400:.*protocol"):
        api.post("/api/v1/profiles/create", {"name": "Rejected profile", "runtime_id": f"rt-{runtime}",
                                        "model_id": models[incompatible]["model_id"]})["result"]
    assert _registry_state(dashboard_server) == before
    profile = api.post("/api/v1/profiles/create", {"name": "Compatible profile", "runtime_id": f"rt-{runtime}",
                                              "model_id": models[compatible]["model_id"]})["result"]["profile"]
    assert profile["model_id"] == models[compatible]["model_id"]
    assert next(p for p in _registry_state(dashboard_server)["profiles"]
                if p["id"] == profile["profile_id"])["model_id"] == profile["model_id"]


def _settings(page, server, sub):
    page.goto(f"{server.api.base_url}/#settings/{sub}", wait_until="domcontentloaded")


def _row(page, name):
    return page.get_by_role("listitem").filter(has=page.get_by_text(name, exact=True))


def _finish_form(form, submit, operation):
    expect = pytest.importorskip("playwright.sync_api", reason="UNTESTED: optional Playwright package missing").expect

    with form.page.expect_response(lambda r: r.url.endswith(f"/api/v1/{operation}")
                                   and r.request.method == "POST") as response:
        form.get_by_role("button", name=submit, exact=True).click()
    assert response.value.status in (200, 201), response.value.text()
    if submit == "Add provider" and response.value.json()["result"]["provider"]["auth"] == "api_key":
        expect(form.get_by_text("could not list models:", exact=False).first).to_be_visible()
        form.get_by_role("button", name="Done", exact=True).click()
        expect(form).not_to_be_visible()
        return
    # Warning acknowledgements are part of the save flow, not evidence of failure.
    ok = form.get_by_role("button", name="OK", exact=True)
    answer = response.value.json()
    if answer.get("result", answer).get("warnings"):
        expect(ok).to_be_visible()
        ok.click()
    expect(form).not_to_be_visible()


@pytest.fixture
def listing_gateway():
    names = ("gateway-alpha", "gateway-beta", "gateway-gamma")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            authenticated = (self.headers.get("Authorization") == "Bearer test-key"
                             or self.headers.get("x-api-key") == "test-key")
            status = 200 if urlsplit(self.path).path == "/v1/models" and authenticated else 401
            body = json.dumps({"data": [{"id": name} for name in names]}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", names
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()


@pytest.mark.installed
@pytest.mark.parametrize("width", [1280, 768])
def test_custom_openai_form_and_manual_model_price_defaults(dashboard_page, dashboard_server, listing_gateway, width):
    from looper.agents.runtimes.pricing import BUILTIN_PRICES, PRICE_FIELDS

    expect = pytest.importorskip("playwright.sync_api").expect
    page, server = dashboard_page, dashboard_server
    url, names = listing_gateway
    account_name = "Custom OpenAI account"
    page.set_viewport_size({"width": width, "height": 900})
    _settings(page, server, "providers/new")
    form = page.get_by_role("form", name="Add a provider", exact=True)
    form.get_by_label("Name *", exact=True).fill(account_name)
    form.get_by_role("radio", name="OpenAI", exact=True).check()
    expect(form.get_by_label("OpenAI APIs it serves", exact=True)).to_have_value("both")
    form.get_by_label("Base URL *", exact=True).fill(url)
    form.get_by_label("API key", exact=True).fill("test-key")
    for selected, path in (("openai-responses", "responses"), ("openai-chat", "chat/completions")):
        form.get_by_label("OpenAI APIs it serves", exact=True).select_option(selected)
        expect(form.get_by_text(f"Runs call {url}/{path}; the model list is {url}/models.", exact=True)).to_be_visible()
        form.get_by_role("button", name="Set a URL per protocol instead", exact=True).click()
        form.get_by_role("button", name="Describe it by API format instead", exact=True).click()
        expect(form.get_by_label("OpenAI APIs it serves", exact=True)).to_have_value(selected)
        expect(form.get_by_label("Base URL *", exact=True)).to_have_value(url)
    form.get_by_label("OpenAI APIs it serves", exact=True).select_option("both")
    form.get_by_role("button", name="Set a URL per protocol instead", exact=True).click()
    form.get_by_label("openai-chat URL", exact=True).fill(url + "/different")
    form.get_by_role("button", name="Describe it by API format instead", exact=True).click()
    expect(form.get_by_role("alert")).to_have_text(
        "This provider uses different URLs per protocol; keep editing it per protocol.")
    form.get_by_label("openai-chat URL", exact=True).fill(url)
    form.get_by_role("button", name="Describe it by API format instead", exact=True).click()
    expect(form.get_by_label("OpenAI APIs it serves", exact=True)).to_have_value("both")
    form.get_by_role("radio", name="Anthropic", exact=True).check()
    root = url.removesuffix("/v1")
    expect(form.get_by_text(f"Runs call {root}/v1/messages; the model list is {root}/v1/models.", exact=True)).to_be_visible()
    form.get_by_role("radio", name="OpenAI", exact=True).check()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    screenshot = os.environ.get("LOOPER_DASHBOARD_SMOKE_SCREENSHOT")
    if screenshot:
        destination = Path(screenshot).resolve()
        assert destination.is_relative_to(REPO_ROOT / ".local")
        form.screenshot(path=str(destination.with_stem(f"{destination.stem}-simple-openai-{width}")))
    with page.expect_response(lambda response: response.url.endswith("/api/v1/provider_accounts/create")) as created:
        with page.expect_response(lambda response: response.url.endswith("/api/v1/provider_accounts/fetch_models")) as listing:
            form.get_by_role("button", name="Add provider", exact=True).click()
    assert created.value.status == 200
    assert listing.value.status == 200
    for name in names:
        expect(form.get_by_role("checkbox", name=name, exact=True)).to_be_visible()
    registry = server.api.post("/api/v1/registry/view", {})["result"]
    provider = next(provider for provider in registry["providers"] if provider["name"] == account_name)
    openai_format = next(format_ for format_ in registry["limits"]["api_formats"] if format_["family"] == "openai")
    expected_protocols = [entry["protocol"] for entry in openai_format["protocols"]]
    assert [endpoint["protocol"] for endpoint in created.value.request.post_data_json["endpoints"]] == expected_protocols
    assert {endpoint["protocol"] for endpoint in provider["endpoints"]} == {"openai-responses", "openai-chat"}
    assert all(endpoint["base_url"] == url for endpoint in provider["endpoints"])
    form.get_by_role("button", name="Done", exact=True).click()
    expect(form).not_to_be_visible()
    account = _row(page, account_name)
    account.get_by_role("button", name=f"Models for provider {account_name}", exact=True).click()
    builtin_name = next(name for name in BUILTIN_PRICES if name.startswith("gpt-") and BUILTIN_PRICES[name].complete)
    unknown_name = "smoke-unpriced-custom-model"
    price_labels = ("Input", "Output", "Cache read", "Cache write")
    for model_name in (unknown_name, builtin_name):
        account.get_by_role("button", name="Add model", exact=True).click()
        model_form = page.get_by_role("form", name=f"Add model to {account_name}", exact=True)
        model_form.get_by_label("Protocol *", exact=True).select_option("openai-chat")
        model_form.get_by_label("Exact model name *", exact=True).fill(model_name)
        for label in price_labels:
            expect(model_form.get_by_label(f"{label} price", exact=True)).to_have_value("")
        if screenshot and model_name == unknown_name:
            model_form.screenshot(path=str(destination.with_stem(f"{destination.stem}-add-model-{width}")))
        with page.expect_response(lambda response: response.url.endswith("/api/v1/models/add_many")) as added:
            model_form.get_by_role("button", name="Add model", exact=True).click()
        assert added.value.status == 200
        result = added.value.json()["result"]
        assert result["skipped"] == [] and result["warnings"] == []
        [model] = result["models"]
        assert model["warnings"] == []
        expect(model_form).not_to_be_visible()
        model_row = account.get_by_role("listitem").filter(has=page.get_by_text(model_name, exact=True))
        for field, label in zip(PRICE_FIELDS, price_labels, strict=True):
            price = model["prices"][field]
            if model_name == unknown_name:
                assert price["effective"] == 0
                expect(model_row).to_contain_text(f"{label}: 0 (free)")
            else:
                expected = getattr(BUILTIN_PRICES[builtin_name], field)
                assert price["effective"] == expected and price["source"] == "builtin"
                expect(model_row).to_contain_text(f"{label}: {expected:g} (builtin)")
        expect(model_row).not_to_contain_text("no full price")
    stored = server.api.post("/api/v1/registry/view", {})["result"]["models"]
    stored = {model["name"]: model for model in stored if model["provider_id"] == provider["provider_id"]}
    assert set(stored) == {unknown_name, builtin_name}
    assert all(stored[unknown_name]["prices"][field]["effective"] == 0 for field in PRICE_FIELDS)
    assert all(stored[builtin_name]["prices"][field]["source"] == "builtin" for field in PRICE_FIELDS)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@pytest.mark.installed
@pytest.mark.parametrize("width", [1280, 768])
def test_provider_model_checklist_and_stored_key_failure(dashboard_page, dashboard_server, listing_gateway, width):
    expect = pytest.importorskip("playwright.sync_api").expect
    page, server = dashboard_page, dashboard_server
    url, names = listing_gateway
    page.set_viewport_size({"width": width, "height": 900})
    _settings(page, server, "providers/new")
    form = page.get_by_role("form", name="Add a provider", exact=True)
    form.get_by_label("Name *", exact=True).fill("Gateway account")
    form.get_by_role("button", name="Set a URL per protocol instead", exact=True).click()
    form.get_by_role("checkbox", name="openai-chat", exact=True).check()
    form.get_by_label("openai-chat URL", exact=True).fill(url)
    form.get_by_label("API key", exact=True).fill("test-key")
    with page.expect_response(lambda response: response.url.endswith("/api/v1/provider_accounts/fetch_models")) as listing:
        form.get_by_role("button", name="Add provider", exact=True).click()
    assert listing.value.status == 200
    for name in names:
        expect(form.get_by_role("checkbox", name=name, exact=True)).not_to_be_checked()
    assert "test-key" not in page.content()
    provider = next(provider for provider in server.api.post("/api/v1/provider_accounts/list", {})["result"]["providers"]
                    if provider["name"] == "Gateway account")
    assert provider["model_count"] == 0
    for name in names[:2]:
        form.get_by_role("checkbox", name=name, exact=True).check()
    screenshot = os.environ.get("LOOPER_DASHBOARD_SMOKE_SCREENSHOT")
    if screenshot:
        destination = Path(screenshot).resolve()
        assert destination.is_relative_to(REPO_ROOT / ".local")
        form.screenshot(path=str(destination.with_stem(f"{destination.stem}-picker-{width}")))
    with page.expect_response(lambda response: response.url.endswith("/api/v1/models/add_many")) as added:
        form.get_by_role("button", name="Add 2 models", exact=True).click()
    assert added.value.status == 200
    expect(form.get_by_text("Added 2 models.", exact=True)).to_be_visible()
    for name in names[:2]:
        expect(form.get_by_role("checkbox", name=name, exact=True)).to_be_checked()
        expect(form.get_by_role("checkbox", name=name, exact=True)).to_be_disabled()
    form.get_by_role("button", name="Done", exact=True).click()
    account = _row(page, "Gateway account")
    account.get_by_role("button", name="Models for provider Gateway account", exact=True).click()
    for name in names[:2]:
        model_row = account.get_by_role("listitem").filter(has=page.get_by_text(name, exact=True))
        for field in ("Input", "Output", "Cache read", "Cache write"):
            expect(model_row).to_contain_text(f"{field}: 0 (free)")
    before = server.api.post("/api/v1/ops/models/list", {"provider": provider["provider_id"]})["result"]["models"]
    assert {model["name"] for model in before} == set(names[:2])
    account.get_by_role("button", name="Edit provider Gateway account", exact=True).click()
    edit = page.get_by_role("form", name="Edit provider Gateway account", exact=True)
    edit.get_by_label("API key", exact=True).fill("wrong-key")
    _finish_form(edit, "Save", "provider_accounts/update")
    with page.expect_response(lambda response: response.url.endswith("/api/v1/provider_accounts/fetch_models")) as failed:
        account.get_by_role("button", name="Fetch the models of provider Gateway account", exact=True).click()
    assert failed.value.status == 200
    expect(account.get_by_role("alert")).to_contain_text("HTTP 401")
    expect(account.get_by_role("alert")).to_contain_text("check the provider's API key")
    assert server.api.post("/api/v1/ops/models/list", {"provider": provider["provider_id"]})["result"]["models"] == before
    assert "test-key" not in page.content() and "wrong-key" not in page.content()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    if screenshot:
        account.screenshot(path=str(destination.with_stem(f"{destination.stem}-failure-{width}")))
    account.get_by_role("button", name="Done", exact=True).click()


@pytest.mark.installed
@pytest.mark.parametrize("width", [1280, 768])
def test_anthropic_provider_edits_preserve_unchanged_url(dashboard_page, dashboard_server, tmp_path, width):
    expect = pytest.importorskip("playwright.sync_api").expect
    page, server = dashboard_page, dashboard_server
    stored_url = "https://example.invalid/v1/"

    async def seed():
        import asyncpg

        conn = await asyncpg.connect(server.database_url, timeout=5)
        try:
            await conn.execute("INSERT INTO llm_providers (id, name, vendor_type, auth) "
                               "VALUES ('prov-legacy', 'Legacy account', 'custom', 'api_key'); "
                               "INSERT INTO llm_provider_endpoints (provider_id, protocol, base_url) "
                               "VALUES ('prov-legacy', 'anthropic-messages', 'https://example.invalid/v1/')")
            await conn.execute("INSERT INTO llm_provider_secrets (provider_id, api_key) VALUES ('prov-legacy', $1)",
                               SECRET + "-old")
        finally:
            await conn.close()

    with ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(asyncio.run, seed()).result(timeout=15)

    page.set_viewport_size({"width": width, "height": 900})
    _settings(page, server, "providers")
    for name, changes, expected_url in (
        ("Legacy account", {"Name *": "Renamed account"}, stored_url),
        ("Renamed account", {"API key": SECRET}, stored_url),
        ("Renamed account", {"anthropic-messages URL": "https://api.example.com/v1/"}, "https://api.example.com/v1/"),
    ):
        _row(page, name).get_by_role("button", name=f"Edit provider {name}", exact=True).click()
        form = page.get_by_role("form", name=f"Edit provider {name}", exact=True)
        expect(form.get_by_label("anthropic-messages URL", exact=True)).to_have_attribute(
            "placeholder", "https://api.example.com")
        for label, value in changes.items():
            form.get_by_label(label, exact=True).fill(value)
        _finish_form(form, "Save", "provider_accounts/update")
        endpoint = next(e for e in _registry_state(server)["endpoints"] if e["provider_id"] == "prov-legacy")
        assert endpoint["base_url"] == expected_url
    _row(page, "Renamed account").get_by_role("button", name="Edit provider Renamed account", exact=True).click()
    form = page.get_by_role("form", name="Edit provider Renamed account", exact=True)
    expect(form.get_by_label("anthropic-messages URL", exact=True)).to_have_value("https://api.example.com/v1/")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert SECRET not in page.content()
    form.screenshot(path=str(tmp_path / f"anthropic-provider-{width}.png"))


@pytest.mark.installed
@pytest.mark.parametrize("width", [1280, 768])
def test_simple_anthropic_form_normalizes_before_submit(dashboard_page, dashboard_server, listing_gateway, tmp_path, width):
    expect = pytest.importorskip("playwright.sync_api").expect
    page, server = dashboard_page, dashboard_server
    url, _ = listing_gateway
    root = url.removesuffix("/v1")
    page.set_viewport_size({"width": width, "height": 900})
    _settings(page, server, "providers")
    page.get_by_role("button", name="Add provider", exact=True).click()
    form = page.get_by_role("form", name="Add a provider")
    form.get_by_label("Name *", exact=True).fill("Anthropic gateway")
    form.get_by_label("Base URL *", exact=True).fill(url + "/")
    form.get_by_role("button", name="Set a URL per protocol instead", exact=True).click()
    for protocol in ("anthropic-messages", "openai-responses", "openai-chat"):
        expect(form.get_by_label(f"{protocol} URL", exact=True)).to_have_value(url + "/")
    for protocol in ("openai-responses", "openai-chat"):
        form.get_by_role("checkbox", name=protocol, exact=True).uncheck()
    form.get_by_role("button", name="Describe it by API format instead", exact=True).click()
    expect(form.get_by_role("radio", name="Anthropic", exact=True)).to_be_checked()
    expect(form.get_by_text(f"Looper adds /v1/messages itself, so this is saved as {root}.", exact=True)).to_be_visible()
    form.get_by_label("API key", exact=True).fill("test-key")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    form.screenshot(path=str(tmp_path / f"simple-anthropic-{width}.png"))
    with page.expect_response(lambda response: response.url.endswith("/api/v1/provider_accounts/create")) as created:
        form.get_by_role("button", name="Add provider", exact=True).click()
    assert created.value.status == 200
    assert created.value.request.post_data_json["endpoints"] == [
        {"protocol": "anthropic-messages", "base_url": root, "use_runtime_default": False}]
    provider = next(provider for provider in server.api.post("/api/v1/registry/view", {})["result"]["providers"]
                    if provider["name"] == "Anthropic gateway")
    assert provider["endpoints"][0]["base_url"] == root
    expect(form.get_by_role("checkbox", name="gateway-alpha", exact=True)).to_be_visible()


@pytest.mark.installed
@pytest.mark.parametrize("width", [1280, 768])
def test_provider_account_actions_preserve_mask_and_refresh(dashboard_page, dashboard_server, listing_gateway, width):
    expect = pytest.importorskip("playwright.sync_api").expect
    page, server = dashboard_page, dashboard_server
    page.set_viewport_size({"width": width, "height": 900})
    _settings(page, server, "providers/new")
    form = page.get_by_role("form", name="Add a provider")
    form.get_by_label("Name *", exact=True).fill(ACCOUNT)
    form.get_by_role("button", name="Set a URL per protocol instead", exact=True).click()
    form.get_by_role("checkbox", name="openai-chat", exact=True).check()
    form.get_by_label("openai-chat URL", exact=True).fill(listing_gateway[0])
    form.get_by_label("API key", exact=True).fill(SECRET)
    _finish_form(form, "Add provider", "provider_accounts/create")
    account = _row(page, ACCOUNT)
    expect(account).to_contain_text("API key: ***")
    provider = next(p for p in server.api.post("/api/v1/provider_accounts/list", {})["result"]["providers"]
                    if p["name"] == ACCOUNT)
    account.get_by_role("button", name=f"Edit provider {ACCOUNT}", exact=True).click()
    edit = page.get_by_role("form", name=f"Edit provider {ACCOUNT}")
    expect(edit.get_by_label("API key", exact=True)).to_have_value("")
    edit.get_by_label("Max concurrent runs", exact=True).fill("4")
    _finish_form(edit, "Save", "provider_accounts/update")
    saved = next(p for p in _registry_state(server)["providers"] if p["id"] == provider["provider_id"])
    assert saved["synthetic_key"]
    expect(account).to_contain_text("at most 4 runs")
    assert SECRET not in page.content()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    screenshot = os.environ.get("LOOPER_DASHBOARD_SMOKE_SCREENSHOT")
    if screenshot:
        destination = Path(screenshot).resolve()
        assert destination.is_relative_to(REPO_ROOT / ".local")
        account.screenshot(path=str(destination.with_stem(f"{destination.stem}-{width}")))
    page.once("dialog", lambda dialog: dialog.accept())
    with page.expect_response(lambda r: r.url.endswith("/api/v1/provider_accounts/delete")) as deleted:
        account.get_by_role("button", name=f"Delete provider {ACCOUNT}", exact=True).click()
    assert deleted.value.status == 200
    expect(account).to_have_count(0)

    async def record_problem():
        import asyncpg

        conn = await asyncpg.connect(server.database_url, timeout=5)
        try:
            await conn.execute("INSERT INTO system_settings (key, value) VALUES ($1, $2) "
                               "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                               "codex_login_fork", json.dumps({"detail": "Isolated login warning", "at": ""}))
        finally:
            await conn.close()

    with ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(lambda: asyncio.run(record_problem())).result(timeout=10)
    page.reload(wait_until="domcontentloaded")
    codex = _row(page, "codex-login")
    expect(codex).to_contain_text("Isolated login warning")
    page.once("dialog", lambda dialog: dialog.accept())
    with page.expect_response(lambda r: r.url.endswith("/api/v1/provider_accounts/clear_login_problem")) as cleared:
        codex.get_by_role("button", name="Use the login again", exact=True).click()
    assert cleared.value.status == 200
    expect(codex).not_to_contain_text("Isolated login warning")
    expect(codex.get_by_role("button", name="Use the login again", exact=True)).to_have_count(0)


@pytest.mark.installed
@pytest.mark.parametrize("width", [1280, 768])
def test_complete_dashboard_configuration_flow(dashboard_page, dashboard_server, listing_gateway, tmp_path, width):
    expect = pytest.importorskip("playwright.sync_api", reason="UNTESTED: optional Playwright package missing").expect

    page, server = dashboard_page, dashboard_server
    gateway_root = listing_gateway[0].removesuffix("/v1")
    page.set_viewport_size({"width": width, "height": 900})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    _settings(page, server, "providers")
    add = page.get_by_role("button", name="Add provider", exact=True)
    # Keyboard entry into the form, followed by a real Tab focus transition.
    add.focus()
    add.press("Enter")
    form = page.get_by_role("form", name="Add a provider")
    name = form.get_by_label("Name *", exact=True)
    expect(name).to_be_focused()
    name.fill(ACCOUNT)
    name.press("Tab")
    expect(form.get_by_label("Vendor", exact=True)).to_be_focused()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    form.get_by_role("button", name="Set a URL per protocol instead", exact=True).click()
    for protocol in ("anthropic-messages", "openai-chat"):
        form.get_by_role("checkbox", name=protocol, exact=True).check()
        form.get_by_label(f"{protocol} URL", exact=True).fill(f"{gateway_root}/{protocol}")
    # An invalid endpoint is surfaced by the real HTTP handler; no account is saved.
    form.get_by_label("openai-chat URL", exact=True).fill("not-a-url")
    with page.expect_response(lambda r: r.url.endswith("/api/v1/provider_accounts/create") and r.request.method == "POST") as failed:
        form.get_by_role("button", name="Add provider", exact=True).click()
    assert failed.value.status == 400
    expect(form.get_by_role("alert")).to_be_visible()
    assert not any(p["name"] == ACCOUNT for p in _registry_state(server)["providers"])
    form.get_by_label("openai-chat URL", exact=True).fill(f"{gateway_root}/openai-chat")
    _finish_form(form, "Add provider", "provider_accounts/create")
    account = _row(page, ACCOUNT)
    expect(account).to_contain_text("API key: not set")
    provider = next(p for p in server.api.post("/api/v1/provider_accounts/list", {})["result"]["providers"] if p["name"] == ACCOUNT)
    pid = provider["provider_id"]
    assert provider["api_key"] is None and provider["model_count"] == 0
    assert not next(p for p in _registry_state(server)["providers"] if p["id"] == pid)["key_set"]
    assert {(e["protocol"], e["base_url"]) for e in _registry_state(server)["endpoints"]
            if e["provider_id"] == pid} == {
                (protocol, f"{gateway_root}/{protocol}") for protocol in ("anthropic-messages", "openai-chat")}
    account.get_by_role("button", name=f"Models for provider {ACCOUNT}", exact=True).click()
    expect(account).to_contain_text("No models registered")
    assert server.api.post("/api/v1/ops/models/list", {"provider": pid})["result"]["models"] == []

    for protocol in ("anthropic-messages", "openai-chat"):
        account.get_by_role("button", name="Add model", exact=True).click()
        model_form = page.get_by_role("form", name=f"Add model to {ACCOUNT}")
        expect(model_form.get_by_label("Exact model name *", exact=True)).to_be_disabled()
        model_form.get_by_label("Protocol *", exact=True).select_option(protocol)
        model_form.get_by_label("Exact model name *", exact=True).fill(MODEL_NAME)
        model_form.get_by_label("Context window", exact=True).fill("64000")
        for label in ("Input price", "Output price", "Cache read price", "Cache write price"):
            model_form.get_by_label(label, exact=True).fill("0")
        model_form.get_by_label("Effort support", exact=True).select_option("supported")
        model_form.get_by_label("Supported efforts", exact=True).fill("low, high")
        _finish_form(model_form, "Add model", "models/add_many")
    models = server.api.post("/api/v1/ops/models/list", {"provider": pid})["result"]["models"]
    assert len(models) == 2 and {m["name"] for m in models} == {MODEL_NAME}
    by_protocol = {m["protocol"]: m for m in models}
    mid = by_protocol["anthropic-messages"]["model_id"]
    assert mid != by_protocol["openai-chat"]["model_id"]
    assert {m["protocol"] for m in _registry_state(server)["models"] if m["provider_id"] == pid} == set(by_protocol)

    _settings(page, server, "profiles/new")
    profile_form = page.get_by_role("form", name="New Agent Profile", exact=True)
    profile_form.get_by_label("Name *", exact=True).fill("Smoke profile")
    profile_form.get_by_role("button", name="Add Agent Profile", exact=True).click()
    expect(profile_form.get_by_role("alert")).to_contain_text("Choose a model, its protocol and a provider")
    # Missing CLIs are honestly unavailable, rather than supplied by fake executables.
    unavailable = profile_form.get_by_label("Runtime", exact=True).locator('option[value="rt-codex"]')
    expect(unavailable).to_be_disabled()
    profile_form.get_by_label("Model *", exact=True).fill(MODEL_NAME)
    profile_form.get_by_label("Protocol *", exact=True).select_option("anthropic-messages")
    profile_form.get_by_label("Provider *", exact=True).select_option(pid)
    expect(unavailable).to_be_disabled()
    # This smoke exercises Worker roles, which the Manager-only SDK runtime cannot run.
    profile_form.get_by_label("Runtime", exact=True).select_option("rt-claude-code")
    profile_form.get_by_label("Effort", exact=True).select_option("high")
    profile_form.get_by_label("Custom prompt", exact=True).fill("Public smoke preview marker")
    _finish_form(profile_form, "Add Agent Profile", "profiles/create")
    profile = next(p for p in server.api.post("/api/v1/registry/view", {})["result"]["profiles"] if p["name"] == "Smoke profile")
    profile_id = profile["profile_id"]
    assert profile["model_id"] == mid and profile["provider"]["provider_id"] == pid
    assert profile["runtime_id"] == "rt-claude-code"
    assert next(p for p in server.api.post("/api/v1/provider_accounts/list", {})["result"]["providers"] if p["provider_id"] == pid)["api_key"] is None
    saved = next(p for p in _registry_state(server)["profiles"] if p["id"] == profile_id)
    assert (saved["model_id"], saved["effort"], saved["custom_prompt"]) == (mid, "high", "Public smoke preview marker")
    profile_row = _row(page, "Smoke profile")
    summary = profile_row.get_by_text("Preview system prompt", exact=True)
    summary.focus()
    summary.press("Enter")
    profile_row.get_by_label("Role", exact=True).select_option("worker")
    with page.expect_response(lambda r: "/api/v1/profiles/prompt_preview" in r.url) as preview:
        profile_row.get_by_role("button", name="Load", exact=True).click()
    assert preview.value.status == 200
    blocks = preview.value.json()["result"]["blocks"]
    assert any("Public smoke preview marker" in (b["text"] or "") for b in blocks)
    expect(profile_row.get_by_role("list", name="System prompt blocks")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

    profile_row.get_by_role("button", name="Edit Agent Profile Smoke profile", exact=True).click()
    profile_edit = page.get_by_role("form", name="Edit Agent Profile Smoke profile", exact=True)
    profile_edit.get_by_label("Effort", exact=True).select_option("low")
    profile_edit.get_by_label("Custom prompt", exact=True).fill("Updated public smoke preview marker")
    _finish_form(profile_edit, "Save", "profiles/update")
    updated = next(p for p in _registry_state(server)["profiles"] if p["id"] == profile_id)
    assert (updated["effort"], updated["custom_prompt"]) == ("low", "Updated public smoke preview marker")

    _settings(page, server, "roles/worker")
    role = page.locator("#roles-worker-panel")
    selection = role.get_by_label("Agent Profile", exact=True)
    before = server.api.post("/api/v1/agent_settings/get", {})["result"]["roles"]["worker"]["values"]["profile_id"]
    selection.select_option("__new_profile__")
    nested = role.get_by_role("group", name="New Agent Profile", exact=True)
    nested.get_by_label("Name *", exact=True).fill("Embedded smoke profile")
    nested.get_by_label("Model *", exact=True).fill(MODEL_NAME)
    nested.get_by_label("Protocol *", exact=True).select_option("anthropic-messages")
    nested.get_by_label("Provider *", exact=True).select_option(pid)
    nested.get_by_label("Runtime", exact=True).select_option("rt-claude-code")
    _finish_form(nested, "Add Agent Profile", "profiles/create")
    embedded = next(p for p in server.api.post("/api/v1/registry/view", {})["result"]["profiles"]
                    if p["name"] == "Embedded smoke profile")
    expect(selection.locator(f'option[value="{embedded["profile_id"]}"]')).to_have_count(1)
    expect(selection).to_have_value(before or "")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    # Registering an embedded profile must not silently persist a role selection.
    assert server.api.post("/api/v1/agent_settings/get", {})["result"]["roles"]["worker"]["values"]["profile_id"] == before
    selection.select_option(profile_id)
    role.get_by_role("button", name="Save overrides", exact=True).click()
    expect(role.get_by_text("Saved; applies to the next run", exact=True)).to_be_visible()
    assert server.api.post("/api/v1/agent_settings/get", {})["result"]["roles"]["worker"]["values"]["profile_id"] == profile_id
    assert any(layer["scope"] == "role" and layer["role"] == "worker" and layer["profile_id"] == profile_id
               for layer in _registry_state(server)["layers"])

    _settings(page, server, "profiles")
    expect(_row(page, "Smoke profile").get_by_role("button", name=re.compile("Delete Agent Profile"))).to_be_disabled()
    page.once("dialog", lambda dialog: dialog.accept())
    with page.expect_response(lambda r: r.url.endswith("/api/v1/profiles/delete")) as deleted:
        _row(page, "Embedded smoke profile").get_by_role(
            "button", name="Delete Agent Profile Embedded smoke profile", exact=True).click()
    assert deleted.value.status == 200
    assert deleted.value.json()["result"] == {"deleted": embedded["profile_id"]}
    expect(page.get_by_role("listitem").filter(has=page.get_by_text("Embedded smoke profile", exact=True))).to_have_count(0)
    assert not any(p["id"] == embedded["profile_id"] for p in _registry_state(server)["profiles"])
    page.screenshot(path=str(tmp_path / f"profiles-{width}.png"), full_page=True)
    _settings(page, server, "providers")
    account = _row(page, ACCOUNT)
    page.on("dialog", lambda dialog: dialog.accept())
    account.get_by_role("button", name=f"Delete provider {ACCOUNT}", exact=True).click()
    expect(account.get_by_role("alert")).to_be_visible()
    account.get_by_role("button", name=f"Models for provider {ACCOUNT}", exact=True).click()
    model_row = account.get_by_role("listitem").filter(has=page.get_by_role(
        "button", name=f"Delete model {MODEL_NAME} (anthropic-messages)", exact=True))
    model_row.get_by_role("button", name=f"Delete model {MODEL_NAME} (anthropic-messages)", exact=True).click()
    expect(model_row.get_by_role("alert")).to_be_visible()
    assert next(m for m in server.api.post("/api/v1/ops/models/list", {"provider": pid})["result"]["models"] if m["model_id"] == mid)
    account.get_by_role("button", name=f"Edit provider {ACCOUNT}", exact=True).click()
    edit = page.get_by_role("form", name=f"Edit provider {ACCOUNT}", exact=True)
    edit.get_by_label("API key", exact=True).fill(SECRET)
    _finish_form(edit, "Save", "provider_accounts/update")
    assert SECRET not in page.content()
    assert next(p for p in server.api.post("/api/v1/provider_accounts/list", {})["result"]["providers"] if p["provider_id"] == pid)["api_key"] == "***"

    _settings(page, server, "transfer")
    with page.expect_download() as download:
        page.get_by_role("button", name="Export configuration", exact=True).click()
    exported = tmp_path / "smoke-config.json"
    download.value.save_as(exported)
    content = exported.read_text()
    data = json.loads(content)
    assert data["secrets"] == "omitted" and SECRET not in content
    assert len([m for m in data["models"] if m["provider"] == ACCOUNT]) == 2
    assert next(p for p in data["profiles"] if p["name"] == "Smoke profile")["model"] == {
        "provider": ACCOUNT, "name": MODEL_NAME, "protocol": "anthropic-messages"}
    page.get_by_role("switch", name="Include secrets", exact=True).click()
    with page.expect_download() as secret_download:
        page.get_by_role("button", name="Export configuration", exact=True).click()
    secret_file = tmp_path / "private-config.json"
    secret_download.value.save_as(secret_file)
    private = json.loads(secret_file.read_text())
    assert private["secrets"] == "included"
    assert next(p for p in private["providers"] if p["name"] == ACCOUNT)["api_key"] == SECRET
    page.get_by_role("switch", name="Include secrets", exact=True).click()
    assert SECRET not in page.content()
    # A real exported file with one edit proves preview/apply, rather than a no-op import.
    next(m for m in data["models"] if m["provider"] == ACCOUNT and m["protocol"] == "anthropic-messages")["context_window"] = 96000
    exported.write_text(json.dumps(data))
    before_import = _registry_state(server)
    with page.expect_file_chooser() as chooser:
        page.get_by_role("button", name="Choose file", exact=True).click()
    with page.expect_response(lambda r: r.url.endswith("/api/v1/config/import_upload") and r.request.method == "POST") as upload:
        chooser.value.set_files(exported)
    assert upload.value.status in (200, 201)
    expect(page.get_by_text(re.compile("nothing written yet"))).to_be_visible()
    assert _registry_state(server) == before_import
    with page.expect_response(lambda r: r.url.endswith("/api/v1/config/import_cancel")) as cancelled:
        page.get_by_role("button", name="Cancel", exact=True).click()
    assert cancelled.value.status == 200 and _registry_state(server) == before_import
    page.locator('input[type="file"]').set_input_files(exported)
    expect(page.get_by_text(re.compile("nothing written yet"))).to_be_visible()
    with page.expect_response(lambda r: r.url.endswith("/api/v1/config/import_apply")) as applied:
        page.get_by_role("button", name=re.compile(r"^Apply \d+ changes?$")).click()
    assert applied.value.status == 200
    expect(page.get_by_role("status").filter(has_text="Applied smoke-config.json")).to_be_visible()
    after_import = _registry_state(server)
    assert next(m for m in after_import["models"] if m["id"] == mid)["context_window"] == 96000
    assert after_import["profiles"] == before_import["profiles"]
    assert after_import["layers"] == before_import["layers"]
    assert next(p for p in after_import["providers"] if p["id"] == pid)["key_set"]
    assert next(p for p in after_import["providers"] if p["id"] == pid)["synthetic_key"]
    assert after_import["endpoints"] == before_import["endpoints"]
    assert after_import["channels"] and all(not c["enabled"] for c in after_import["channels"])
    assert SECRET not in page.content()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert not errors
    # One opt-in local artifact, containing only synthetic public UI data.
    screenshot = os.environ.get("LOOPER_DASHBOARD_SMOKE_SCREENSHOT")
    if screenshot:
        destination = Path(screenshot).resolve()
        assert destination.is_relative_to(REPO_ROOT / ".local")
        _settings(page, server, "providers")
        _row(page, "Smoke account").get_by_role("button", name="Models for provider Smoke account", exact=True).click()
        _row(page, "Smoke account").screenshot(path=str(destination.with_stem(f"{destination.stem}-{width}")))


@pytest.mark.installed
def test_vendor_suggestions_are_explicit_and_invalid_inputs_do_not_write(dashboard_page, dashboard_server, listing_gateway):
    expect = pytest.importorskip("playwright.sync_api", reason="UNTESTED: optional Playwright package missing").expect

    page, server = dashboard_page, dashboard_server
    _settings(page, server, "providers/new")
    form = page.get_by_role("form", name="Add a provider", exact=True)
    form.get_by_label("Vendor", exact=True).select_option("deepseek")
    form.get_by_label("Name *", exact=True).fill("Smoke vendor account")
    vendor = next(v for v in server.api.post("/api/v1/registry/view", {})["result"]["vendor_types"] if v["vendor_type"] == "deepseek")
    for endpoint in vendor["endpoints"]:
        expect(form.get_by_label(f'{endpoint["protocol"]} URL', exact=True)).to_have_value(endpoint["base_url"])
        # Fail the automatic listing locally, without depending on external DNS.
        form.get_by_label(f'{endpoint["protocol"]} URL', exact=True).fill(listing_gateway[0])
    _finish_form(form, "Add provider", "provider_accounts/create")
    provider = next(p for p in server.api.post("/api/v1/provider_accounts/list", {})["result"]["providers"] if p["name"] == "Smoke vendor account")
    assert provider["model_count"] == 0
    account = _row(page, "Smoke vendor account")
    account.get_by_role("button", name="Models for provider Smoke vendor account", exact=True).click()
    account.get_by_role("button", name="Add model", exact=True).click()
    form = page.get_by_role("form", name="Add model to Smoke vendor account", exact=True)
    suggestion = vendor["suggested_models"][0]
    form.get_by_label("Protocol *", exact=True).select_option(suggestion["protocol"])
    suggestions = form.get_by_label("Vendor suggestion", exact=True)
    assert suggestions.locator("option").all_text_contents()[1:] == [
        s["name"] for s in vendor["suggested_models"] if s["protocol"] == suggestion["protocol"]]
    suggestions.select_option(suggestion["name"])
    expect(form.get_by_label("Exact model name *", exact=True)).to_have_value(suggestion["name"])
    assert server.api.post("/api/v1/ops/models/list", {"provider": provider["provider_id"]})["result"]["models"] == []
    before = _registry_state(server)
    for value in ("-1", "not-a-number"):
        form.get_by_label("Context window", exact=True).fill(value)
        with page.expect_response(lambda r: r.url.endswith("/api/v1/models/add_many") and r.request.method == "POST") as invalid:
            form.get_by_role("button", name="Add model", exact=True).click()
        assert invalid.value.status == 400
        expect(form.get_by_role("alert")).to_be_visible()
        expect(form.get_by_label("Context window", exact=True)).to_have_value(value)
        assert _registry_state(server) == before
    form.get_by_label("Context window", exact=True).fill("32000")
    _finish_form(form, "Add model", "models/add_many")
    [model] = server.api.post("/api/v1/ops/models/list", {"provider": provider["provider_id"]})["result"]["models"]
    assert (model["name"], model["protocol"], model["context_window"]) == (suggestion["name"], suggestion["protocol"], 32000)
    assert next(m for m in _registry_state(server)["models"] if m["id"] == model["model_id"])["context_window"] == 32000


@pytest.mark.installed
def test_invalid_import_displays_server_error_without_writing(dashboard_page, dashboard_server):
    expect = pytest.importorskip("playwright.sync_api", reason="UNTESTED: optional Playwright package missing").expect

    page, server = dashboard_page, dashboard_server
    _settings(page, server, "transfer")
    before = _registry_state(server)
    assert before["models"] and before["profiles"]
    with page.expect_file_chooser() as chooser:
        page.get_by_role("button", name="Choose file", exact=True).click()
    with page.expect_response(lambda r: r.url.endswith("/api/v1/config/import_upload") and r.request.method == "POST") as invalid:
        chooser.value.set_files({"name": "invalid.json", "mimeType": "application/json", "buffer": b"{broken"})
    assert invalid.value.status == 400
    expect(page.get_by_role("alert").filter(has_text="invalid.json")).to_be_visible()
    expect(page.get_by_role("button", name=re.compile(r"^Apply \d+ changes?$"))).to_have_count(0)
    assert _registry_state(server) == before


def _register_dashboard_runtimes(server):
    """Persist detected-runtime rows; this UI test never probes or launches a CLI."""
    async def insert():
        import asyncpg

        from looper.agents.runtimes import ADAPTERS

        conn = await asyncpg.connect(server.database_url, timeout=5)
        try:
            for name in ("pi", "dsh"):
                adapter = ADAPTERS[name]
                await conn.execute(
                    "INSERT INTO agent_runtimes (id, name, type, executable, capabilities, builtin) "
                    "VALUES ($1, $2, $2, '', $3, true)",
                    f"rt-{name}", name, sorted(c.value for c in adapter.capabilities))
        finally:
            await conn.close()

    with ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(lambda: asyncio.run(asyncio.wait_for(insert(), timeout=10))).result(timeout=15)


@pytest.mark.installed
@pytest.mark.parametrize("width", [1280, 768])
def test_pi_and_dsh_profile_choices_match_their_typed_runtime_contract(dashboard_page, dashboard_server, width):
    expect = pytest.importorskip("playwright.sync_api", reason="UNTESTED: optional Playwright package missing").expect

    page, server = dashboard_page, dashboard_server
    page.set_viewport_size({"width": width, "height": 900})
    _register_dashboard_runtimes(server)
    provider = server.api.post("/api/v1/provider_accounts/create", {
        "name": "Runtime API account", "vendor_type": "custom", "endpoints": [
            {"protocol": protocol, "base_url": f"https://example.invalid/{protocol}"}
            for protocol in ("openai-responses", "openai-chat", "anthropic-messages")],
    })["result"]["provider"]
    pid = provider["provider_id"]
    supported = ("deepseek-flash", "deepseek-flash[1m]", "deepseek-v4-pro", "deepseek-v4-pro[1m]")
    models = [server.api.post("/api/v1/ops/models/create", {"provider": pid, "protocol": protocol, "name": name,
                                            "input_usd_per_mtok": 0, "output_usd_per_mtok": 0,
                                            "cache_read_usd_per_mtok": 0, "cache_write_usd_per_mtok": 0})["result"]["model"]
              for protocol in ("openai-responses", "openai-chat", "anthropic-messages")
              for name in (*supported, "unrestricted-model")]
    _settings(page, server, "profiles/new")
    form = page.get_by_role("form", name="New Agent Profile", exact=True)
    form.get_by_label("Name *", exact=True).fill("Typed runtime smoke")
    runtime = form.get_by_label("Runtime", exact=True)
    choice = form.get_by_label("Model *", exact=True)
    effort = form.get_by_label("Effort", exact=True)
    providers = form.get_by_label("Provider *", exact=True)
    form.get_by_role("button", name="Add Agent Profile", exact=True).click()
    expect(form.get_by_role("alert")).to_contain_text("Choose a model, its protocol and a provider")
    choice.fill(supported[-1])
    protocol = form.get_by_label("Protocol *", exact=True)
    expect(protocol).to_have_value("")
    for name, wire_protocol, efforts in (
        ("pi", "openai-responses", ("off", "minimal", "low", "medium", "high", "xhigh", "max")),
        ("dsh", "anthropic-messages", ("off", "low", "high", "max")),
    ):
        protocol.select_option(wire_protocol)
        expect(providers).to_have_value(pid)
        assert providers.locator("option").evaluate_all("nodes => nodes.map(n => n.value).filter(Boolean)") == [pid]
        runtime.select_option(f"rt-{name}")
        assert effort.locator("option").evaluate_all("nodes => nodes.map(n => n.value).filter(Boolean)") == list(efforts)
        effort.select_option("xhigh" if name == "pi" else "max")
    protocol.select_option("openai-responses")
    runtime.select_option("rt-pi")
    effort.select_option("xhigh")
    protocol.select_option("anthropic-messages")
    runtime.select_option("rt-dsh")
    expect(choice).to_have_value(supported[-1])
    expect(effort).to_have_value("")
    selected = next(m for m in models if m["protocol"] == "anthropic-messages" and m["name"] == supported[-1])
    effort.select_option("max")
    form.get_by_label("Custom prompt", exact=True).fill("Typed runtime public marker")
    _finish_form(form, "Add Agent Profile", "profiles/create")
    profile = next(p for p in server.api.post("/api/v1/registry/view", {})["result"]["profiles"] if p["name"] == "Typed runtime smoke")
    assert (profile["runtime_id"], profile["model_id"], profile["effort"], profile["agent_teams"],
            profile["custom_prompt"]) == ("rt-dsh", selected["model_id"], "max", False, "Typed runtime public marker")
    persisted = next(p for p in _registry_state(server)["profiles"] if p["id"] == profile["profile_id"])
    assert persisted["model_id"] == selected["model_id"] and persisted["effort"] == "max"
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@pytest.mark.installed
@pytest.mark.parametrize("width", [1280, 768])
def test_disabled_provider_refuses_manager_turn_and_can_be_enabled_again(dashboard_page, dashboard_server, width):
    """Use the real dashboard and Manager refusal path without starting an LLM."""
    expect = pytest.importorskip("playwright.sync_api").expect
    page, server = dashboard_page, dashboard_server
    page.set_viewport_size({"width": width, "height": 900})
    if configured := os.environ.get("LOOPER_PROVIDER_ENABLED_SMOKE_PORT"):
        assert urlsplit(server.api.base_url).port == int(configured)
    assert urlsplit(server.api.base_url).port != 8767
    requests = []

    class UnusedProvider(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append(self.path)
            self.send_error(503, "This provider must not be called")

        def log_message(self, *args):
            pass

    stub = ThreadingHTTPServer(("127.0.0.1", 0), UnusedProvider)
    thread = Thread(target=stub.serve_forever, daemon=True)
    thread.start()
    try:
        provider = server.api.post("/api/v1/provider_accounts/create", {
            "name": ACCOUNT, "vendor_type": "custom", "api_key": SECRET,
            "endpoints": [{"protocol": "anthropic-messages",
                           "base_url": f"http://127.0.0.1:{stub.server_port}"}],
        })["result"]["provider"]
        pid = provider["provider_id"]
        model = server.api.post("/api/v1/ops/models/create", {
            "provider": pid, "name": MODEL_NAME, "protocol": "anthropic-messages",
        })["result"]["model"]
        profile = server.api.post("/api/v1/profiles/create", {
            "name": "Smoke profile", "runtime_id": "rt-claude-code", "model_id": model["model_id"],
        })["result"]["profile"]

        async def select_manager_profile():
            import asyncpg
            from looper.db.agent_sessions import select_profile

            conn = await asyncpg.connect(server.database_url, timeout=5)
            try:
                await select_profile("manager", profile["profile_id"], pool=conn)
                assert await conn.fetchval(
                    "SELECT selected_profile_id FROM agent_sessions WHERE agent_id = 'manager'"
                ) == profile["profile_id"]
            finally:
                await conn.close()

        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(lambda: asyncio.run(select_manager_profile())).result(timeout=10)
        _settings(page, server, "providers")
        account = _row(page, ACCOUNT)
        switch = account.get_by_role("switch", name=f"Enable provider {ACCOUNT}", exact=True)
        expect(switch).to_be_checked()
        dialogs = []

        def disable_confirmation(dialog):
            dialogs.append(dialog.message)
            dialog.accept()

        page.once("dialog", disable_confirmation)
        with page.expect_response(lambda response: response.url.endswith("/api/v1/provider_accounts/set_enabled")) as changed:
            switch.click()
        assert changed.value.status == 200
        assert dialogs == [f'Disable provider "{ACCOUNT}"? 1 Agent Profile(s) use it. They keep their selections, '
                           'but their runs will not start until you enable it again.']
        answer = changed.value.json()["result"]
        assert answer["provider"]["enabled"] is False
        assert any("Manager" in warning and "Smoke profile" in warning for warning in answer["warnings"])
        expect(switch).not_to_be_checked()
        expect(account.get_by_text("Disabled", exact=True)).to_be_visible()
        expect(account.get_by_role("status")).to_contain_text("Disabled, with these effects:")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        screenshots = REPO_ROOT / ".local" / "provider-enabled"
        screenshots.mkdir(parents=True, exist_ok=True)
        account.screenshot(path=str(screenshots / f"providers-{width}.png"))
        _settings(page, server, "profiles")
        affected = _row(page, "Smoke profile")
        expect(affected).to_contain_text(f"Provider {ACCOUNT} is disabled: this profile's runs do not start.")
        expect(affected.get_by_role("link", name="Enable it in LLM Providers")).to_have_attribute(
            "href", f"#settings/providers/{pid}")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        affected.screenshot(path=str(screenshots / f"profiles-{width}.png"))

        page.goto(f"{server.api.base_url}/#work/manager", wait_until="domcontentloaded")
        message = page.get_by_role("textbox", name="消息", exact=True)
        message.fill("Check the disabled provider")
        message.press("Enter")
        refusal = f"provider '{ACCOUNT}' is disabled; enable it in Settings → LLM Providers"
        expect(page.get_by_text(refusal, exact=False).last).to_be_visible(timeout=30000)
        assert requests == []

        _settings(page, server, "providers")
        switch = _row(page, ACCOUNT).get_by_role("switch", name=f"Enable provider {ACCOUNT}", exact=True)
        with page.expect_response(lambda response: response.url.endswith("/api/v1/provider_accounts/set_enabled")) as enabled:
            switch.click()
        assert enabled.value.status == 200
        expect(switch).to_be_checked()
        registry = server.api.post("/api/v1/registry/view", {})["result"]
        assert next(row for row in registry["providers"] if row["provider_id"] == pid)["enabled"] is True
        assert next(row for row in registry["profiles"] if row["profile_id"] == profile["profile_id"])["provider"]["enabled"] is True
        assert requests == []
    finally:
        stub.shutdown()
        stub.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()


@pytest.mark.installed
@pytest.mark.parametrize("width", [1280, 768])
def test_profile_form_chooses_model_protocol_and_enabled_provider(dashboard_page, dashboard_server, width):
    """Real form save/readback with two accounts, protocols and a runtime that cannot take the model."""
    expect = pytest.importorskip("playwright.sync_api").expect
    page, server = dashboard_page, dashboard_server
    page.set_viewport_size({"width": width, "height": 900})
    calls = []

    class UnusedProvider(BaseHTTPRequestHandler):
        def do_POST(self):
            calls.append(self.path)
            self.send_error(503, "Profile configuration must not call a model")

        def log_message(self, *args):
            pass

    stub = ThreadingHTTPServer(("127.0.0.1", 0), UnusedProvider)
    thread = Thread(target=stub.serve_forever, daemon=True)
    thread.start()
    try:
        models = {}
        for name, protocols in (("Enabled account", ("openai-chat", "anthropic-messages")),
                                ("Disabled account", ("openai-chat",))):
            provider = server.api.post("/api/v1/provider_accounts/create", {
                "name": name, "vendor_type": "custom", "endpoints": [
                    {"protocol": protocol, "base_url": f"http://127.0.0.1:{stub.server_port}"}
                    for protocol in protocols],
            })["result"]["provider"]
            pid = provider["provider_id"]
            for protocol in protocols:
                models[name, protocol] = server.api.post("/api/v1/ops/models/create", {
                    "provider": pid, "name": MODEL_NAME, "protocol": protocol,
                    "input_usd_per_mtok": 0, "output_usd_per_mtok": 0,
                    "cache_read_usd_per_mtok": 0, "cache_write_usd_per_mtok": 0,
                })["result"]["model"]
            if name == "Disabled account":
                server.api.post("/api/v1/provider_accounts/set_enabled", {"provider_id": pid, "enabled": False})
        _settings(page, server, "profiles/new")
        form = page.get_by_role("form", name="New Agent Profile", exact=True)
        form.get_by_label("Name *", exact=True).fill("Model first smoke")
        choice = form.get_by_label("Model *", exact=True)
        datalist = page.locator("datalist").filter(has=page.locator(f'option[value="{MODEL_NAME}"]'))
        expect(datalist.locator(f'option[value="{MODEL_NAME}"]')).to_have_count(1)
        choice.fill(MODEL_NAME)
        protocol = form.get_by_label("Protocol *", exact=True)
        expect(protocol).to_have_value("")
        assert set(protocol.locator("option").evaluate_all("ns => ns.map(n => n.value).filter(Boolean)")) == {
            "openai-chat", "anthropic-messages"}
        protocol.select_option("openai-chat")
        providers = form.get_by_label("Provider *", exact=True)
        enabled = models["Enabled account", "openai-chat"]
        assert providers.locator("option").evaluate_all("ns => ns.map(n => n.value).filter(Boolean)") == [enabled["provider_id"]]
        expect(providers).to_have_value(enabled["provider_id"])
        runtime = form.get_by_label("Runtime", exact=True)
        claude = runtime.locator('option[value="rt-claude-code"]')
        # Claude Code reaches a chat model through the local gateway; the SDK runtime cannot speak Chat.
        expect(claude).to_be_enabled()
        expect(claude).to_contain_text("via local gateway")
        expect(runtime.locator('option[value="rt-api"]')).to_be_disabled()
        expect(runtime.locator('option[value="rt-api"]')).to_contain_text("Anthropic Messages")
        expect(runtime.locator('option[value="rt-api"]')).to_contain_text("OpenAI Responses")
        expect(form).to_contain_text("Runtimes that reach it through the local gateway: Claude Code")
        expect(form.get_by_role("alert")).to_have_count(0)
        screenshot = os.environ.get("LOOPER_DASHBOARD_SMOKE_SCREENSHOT")
        if screenshot:
            destination = Path(screenshot).resolve()
            assert destination.is_relative_to(REPO_ROOT / ".local")
            page.screenshot(path=str(destination.with_stem(f"{destination.stem}-runtime-{width}")))
        choice.fill("unknown-model")
        expect(form).to_contain_text("No enabled provider offers unknown-model.")
        expect(form.get_by_role("link", name="LLM Providers", exact=True)).to_have_attribute("href", "#settings/providers")
        form.get_by_role("button", name="Add Agent Profile", exact=True).click()
        expect(form.get_by_role("alert")).to_contain_text("Choose a model, its protocol and a provider")
        if screenshot:
            page.screenshot(path=str(destination.with_stem(f"{destination.stem}-unknown-{width}")))
        choice.fill(MODEL_NAME)
        protocol.select_option("anthropic-messages")
        expect(claude).to_be_enabled()
        selected = models["Enabled account", "anthropic-messages"]
        _finish_form(form, "Add Agent Profile", "profiles/create")
        profile = next(p for p in server.api.post("/api/v1/registry/view", {})["result"]["profiles"]
                       if p["name"] == "Model first smoke")
        assert (profile["model_id"], profile["runtime_id"]) == (selected["model_id"], "rt-claude-code")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert calls == []
    finally:
        stub.shutdown()
        stub.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()
