"""Operator-only registration of local DSH plugins over /api/v1: the confirmation is the server's, clients are refused."""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper import loopercli
from looper.agents import api_v1, dsh_plugins as plugins
from looper.agents.ops.clients import ClientOps
from looper.agents.v1_domains import dsh_plugins as domain
from tests.test_api_v1_auth import CLIENT_TOKEN, _bearer, _send, _serving, clients  # noqa: F401
from tests.test_dsh_plugins import FIXTURES, FakeEngine, Recorder, fresh_baseline, pnpm_on_path  # noqa: F401
from tests.test_operator_auth import TOKEN

OPERATIONS = ("list", "register", "select", "unregister")
BODIES = {"list": {}, "register": {"source": "/nowhere"}, "select": {"name": "@synthetic/ro", "fingerprint": "0" * 64},
          "unregister": {"name": "@synthetic/ro"}}


@pytest.fixture
def world(tmp_path, tmp_path_factory, monkeypatch, pnpm_on_path):  # noqa: F811
    from looper.db import manager_actions

    source = tmp_path_factory.mktemp("plugin-src") / "ro"  # the server's runtime root is tmp_path: keep outside it
    shutil.copytree(FIXTURES / "ro", source)
    engine = FakeEngine()
    work_dirs: list[str] = []
    users: dict[str, list[str]] = {}

    async def known() -> list[str]:
        return list(work_dirs)

    async def referencing(name: str) -> list[str]:
        return users.get(name, [])

    monkeypatch.setattr(manager_actions, "record", AsyncMock(return_value=1))
    monkeypatch.setattr(domain, "engine_factory", lambda: engine)
    monkeypatch.setattr(domain, "installer", Recorder())
    monkeypatch.setattr(domain, "known_work_dirs", known)
    monkeypatch.setattr(domain, "profile_references", referencing)
    return SimpleNamespace(source=source, engine=engine, work_dirs=work_dirs, users=users,
                           root=tmp_path / "runtime")


async def call(server, action, body, token=TOKEN, session="s1"):
    status, _, answer = await _send(server, f"POST /api/v1/dsh_plugins/{action}",
                                    {**_bearer(token), "X-Looper-Session": session}, json.dumps(body))
    return status, answer


async def register(server, world, session="s1"):
    status, answer = await call(server, "register", {"source": str(world.source)}, session=session)
    assert status == 202 and answer["status"] == "needs_confirmation", answer
    return answer


async def confirm(server, answer, session="s1", token=TOKEN):
    status, _, done = await _send(server, "POST /api/v1/confirm", {**_bearer(token), "X-Looper-Session": session},
                                  json.dumps({"confirmation_id": answer["confirmation_id"]}))
    return status, done


def operator_server(tmp_path):
    return _serving(tmp_path)


def test_operations_are_operator_only_declared_and_not_manager_tools():
    from looper.agents.ops.service import MANAGER_TOOLS

    for action in OPERATIONS:
        operation = api_v1.find("POST", f"/api/v1/dsh_plugins/{action}")
        assert operation is not None and operation.operator_only and operation.tool is None
        assert not operation.operation_id.startswith("looper_")
    assert api_v1.find("POST", "/api/v1/dsh_plugins/register").risk == "high"
    assert api_v1.find("POST", "/api/v1/dsh_plugins/register").confirms
    assert not any("dsh_plugins" in tool.name or "dsh_plugin" in json.dumps(tool.schema) for tool in MANAGER_TOOLS)


def test_command_line_entry_is_generated_for_each_operation():
    found = {(head, tail) for head, tail, *_ in loopercli.generated_operations(api_v1.document())}
    assert {("dsh-plugins", action) for action in OPERATIONS} <= found


@pytest.mark.parametrize("action", OPERATIONS)
@pytest.mark.usefixtures("clients")
def test_an_api_client_is_refused_before_anything_runs(tmp_path, monkeypatch, world, action):
    operation = api_v1.find("POST", f"/api/v1/dsh_plugins/{action}")
    ran = AsyncMock(side_effect=AssertionError("an API client reached plugin registration"))
    monkeypatch.setattr(domain, "run", ran)
    monkeypatch.setattr(domain, "impact", ran)

    async def check():
        async with operator_server(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            status, answer = await call(server, action, BODIES[action], token=CLIENT_TOKEN)
            assert status == 403 and answer["error"]["code"] == "forbidden", answer
        ran.assert_not_awaited()
        assert world.engine.smokes == []
        assert not (tmp_path / "dsh-plugins").exists()
        assert operation.operator_only

    asyncio.run(check())


@pytest.mark.usefixtures("clients")
def test_a_client_cannot_confirm_the_operators_pending_registration(tmp_path, world):
    async def check():
        async with operator_server(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            pending = await register(server, world)
            status, done = await confirm(server, pending, token=CLIENT_TOKEN)
            assert status in (403, 404) and done["status"] == "error"
            assert (await call(server, "list", {}))[1]["result"]["plugins"] == []

    asyncio.run(check())


def test_register_answers_with_the_files_the_fingerprint_and_the_warnings_and_registers_nothing(tmp_path, world):
    async def check():
        async with operator_server(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            pending = await register(server, world)
            text = pending["impact"]
            assert "插件工具不受 DSH 沙箱约束，在进程内以操作者身份执行。" in text
            assert "在准入网关上线之前，插件还能读到这个 Profile 的模型 API key。" in text
            assert "index.js" in text and "package.json" in text and "sha256" in text
            fingerprint = text.split("指纹（整棵已安装插件目录的 sha256）：")[1].splitlines()[0]
            assert len(fingerprint) == 64
            assert world.engine.smokes == []  # no plugin code ran before the operator agreed
            assert (await call(server, "list", {}))[1]["result"]["plugins"] == []
            assert not list((tmp_path / "dsh-plugins" / "store").glob("*/dsh")) if (tmp_path / "dsh-plugins" / "store").exists() else True

            status, done = await confirm(server, pending)
            assert status == 200 and done["status"] == "ok", done
            version = done["result"]["version"]
            assert version["fingerprint"] == fingerprint and version["tools"] == ["synthetic_ro"]
            assert world.engine.smokes == [None, "@synthetic/ro"]  # the baseline launch, then the plugin
            listing = (await call(server, "list", {}))[1]["result"]
            assert [p["name"] for p in listing["plugins"]] == ["@synthetic/ro"]
            assert listing["plugins"][0]["selected"] == fingerprint
            assert "@deepseek-ai/dsh-tool-str-replace-editor" in listing["builtin_allowlist"]
            assert not any("hooks" in name or "mcp" in name for name in listing["builtin_allowlist"])

    asyncio.run(check())


def test_the_confirmation_belongs_to_the_session_that_asked_and_is_single_use(tmp_path, world):
    async def check():
        async with operator_server(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            pending = await register(server, world, session="alpha")
            status, done = await confirm(server, pending, session="beta")
            assert status == 404 and done["error"]["code"] == "not_found"
            assert (await confirm(server, pending, session="alpha"))[0] == 200
            status, done = await confirm(server, pending, session="alpha")
            assert status == 404  # used up

    asyncio.run(check())


def test_run_without_the_confirmation_staging_is_refused(tmp_path, world):
    operation = api_v1.find("POST", "/api/v1/dsh_plugins/register")
    server = SimpleNamespace(_runtime_root=tmp_path)

    async def check():
        for confirmation in (None, {}, {"staged": "forged"}):
            with pytest.raises(Exception, match="only after its confirmation"):
                await domain.run(server, operation, {"source": str(world.source)}, api_v1.OPERATOR, {}, confirmation)
        assert world.engine.smokes == []

    asyncio.run(check())


def test_a_tree_changed_after_it_was_shown_is_refused_at_confirmation(tmp_path, world):
    async def check():
        async with operator_server(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            pending = await register(server, world)
            (staging,) = list((tmp_path / "dsh-plugins" / "staging").iterdir())
            (staging / plugins.TREE_DIR / plugins.PLUGIN_DIR / "index.js").write_text("// swapped\n")
            status, done = await confirm(server, pending)
            assert status == 409 and done["error"]["details"] == {"reason": "fingerprint_mismatch"}
            assert (await call(server, "list", {}))[1]["result"]["plugins"] == []
            assert world.engine.smokes == []

    asyncio.run(check())


@pytest.mark.parametrize("where,reason", [("work", "path_in_work_dir"), ("root", "path_in_runtime_root"),
                                          ("relative", "path_not_absolute"), ("missing", "source_missing")])
def test_refused_sources_answer_a_typed_reason_and_stage_nothing(tmp_path, world, where, reason):
    async def check():
        async with operator_server(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            source = {"work": str(world.source), "root": str(tmp_path / "inside"), "relative": "plugins/x",
                      "missing": str(world.source.parent / "nope")}[where]
            if where == "work":
                world.work_dirs.append(str(world.source.parent))
            if where == "root":
                shutil.copytree(FIXTURES / "ro", tmp_path / "inside")
            status, answer = await call(server, "register", {"source": source})
            assert status == 400 and answer["error"]["code"] == "invalid", answer
            assert answer["error"]["details"] == {"reason": reason}
            assert not list((tmp_path / "dsh-plugins" / "staging").glob("*")) if (tmp_path / "dsh-plugins" / "staging").exists() else True

    asyncio.run(check())


def test_symlinks_in_the_source_answer_a_typed_refusal_over_the_api(tmp_path, world):
    import os

    os.symlink("/etc/hosts", world.source / "hosts")

    async def check():
        async with operator_server(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            status, answer = await call(server, "register", {"source": str(world.source)})
            assert status == 400 and answer["error"]["details"] == {"reason": "symlink"}

    asyncio.run(check())


def test_unregister_names_the_profiles_that_use_the_plugin_then_deletes_the_versions(tmp_path, world):
    async def check():
        async with operator_server(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            await confirm(server, await register(server, world))
            world.users["@synthetic/ro"] = ["Worker experiment"]
            status, answer = await call(server, "unregister", {"name": "@synthetic/ro"})
            assert status == 409 and "Worker experiment" in answer["error"]["message"]
            assert answer["error"]["details"] == {"reason": "referenced"}
            assert len((await call(server, "list", {}))[1]["result"]["plugins"]) == 1

            world.users.clear()
            pending = (await call(server, "unregister", {"name": "@synthetic/ro"}))[1]
            assert pending["status"] == "needs_confirmation" and "1 个版本" in pending["impact"]
            world.users["@synthetic/ro"] = ["Late binder"]  # bound between the question and the answer
            status, done = await confirm(server, pending)
            assert status == 409 and "Late binder" in done["error"]["message"]
            world.users.clear()
            status, done = await confirm(server, (await call(server, "unregister", {"name": "@synthetic/ro"}))[1])
            assert status == 200 and done["result"] == {"name": "@synthetic/ro", "removed_versions": 1}
            assert (await call(server, "list", {}))[1]["result"]["plugins"] == []

    asyncio.run(check())


def test_select_rolls_back_to_the_previous_version(tmp_path, world):
    async def check():
        async with operator_server(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            first = (await confirm(server, await register(server, world)))[1]["result"]["version"]["fingerprint"]
            (world.source / "index.js").write_text((world.source / "index.js").read_text() + "\n// v2\n")
            second = (await confirm(server, await register(server, world)))[1]["result"]["version"]["fingerprint"]
            plugin = (await call(server, "list", {}))[1]["result"]["plugins"][0]
            assert plugin["selected"] == second and [v["fingerprint"] for v in plugin["versions"]] == [first, second]
            status, answer = await call(server, "select", {"name": "@synthetic/ro", "fingerprint": first})
            assert status == 200 and answer["result"] == {"name": "@synthetic/ro", "selected": first}
            assert (await call(server, "list", {}))[1]["result"]["plugins"][0]["selected"] == first
            status, answer = await call(server, "select", {"name": "@synthetic/ro", "fingerprint": "f" * 64})
            assert status == 404

    asyncio.run(check())


def test_the_profile_reference_default_is_the_stored_profile_query():
    assert domain.profile_references is domain.stored_profile_references
    assert Path(domain.__file__).name == "dsh_plugins.py"


async def _no_references(name):
    return []


def test_unregister_while_no_profile_references_the_plugin_leaves_a_launch_failing_closed(tmp_path, world, monkeypatch):
    """With no Profile referencing the plugin an unregister goes through. A launch still verifies the version first
    and refuses a deleted one. (The stored query is tested with a database in test_profile_engine_options_db.py.)"""
    monkeypatch.setattr(domain, "profile_references", _no_references)

    async def check():
        async with operator_server(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            fingerprint = (await confirm(server, await register(server, world)))[1]["result"]["version"]["fingerprint"]
            root = Path(server._runtime_root)
            assert plugins.verify_registered(root, "@synthetic/ro", fingerprint)
            status, done = await confirm(server, (await call(server, "unregister", {"name": "@synthetic/ro"}))[1])
            assert status == 200 and done["result"]["removed_versions"] == 1
            with pytest.raises(plugins.PluginError) as caught:
                plugins.verify_registered(root, "@synthetic/ro", fingerprint)
            assert caught.value.code == "not_found"

    asyncio.run(check())


def test_the_switch_operations_carry_the_key_warning_and_are_operator_only():
    from looper.agents.v1_domains import dsh_plugins as domain

    ops = {op.operation_id: op for op in domain.OPERATIONS if op.operation_id.startswith("dsh_plugins.switch")}
    assert set(ops) == {"dsh_plugins.switch_get", "dsh_plugins.switch_update"}
    for op in ops.values():
        assert "在准入网关上线之前，插件还能读到这个 Profile 的模型 API key。" in op.description
        assert len(op.summary) <= 120 and op.description.startswith(op.summary) and op.operator_only
