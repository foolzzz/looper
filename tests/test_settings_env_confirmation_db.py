"""A model-initiated change of a settings layer's environment variables: asked first, bound to what was shown.

The calls go through ``ManagerOps`` in a Lark chat (``tests.test_ops_tasks_db._Chat``) or through ``/api/v1``;
what changed is read back through the dashboard's HTTP API. Runs only when LOOPER_TEST_DATABASE_URL points at a
disposable database.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from looper.agents import agent_settings
from looper.agents.ops import settings as settings_ops
from looper.agents.turn_context import SpeakerKind
from tests.db_support import DSN, run_db
from tests.test_api_v1_auth import clients  # noqa: F401  (fixture)
from tests.test_api_v1_global_role_settings_db import _configured, _post
from tests.test_manager_config_tools_db import _ok, _trail, isolated_logins  # noqa: F401  (fixture)
from tests.test_ops_tasks_db import _Chat, _error, _project

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

# (layer's role, in a project)
LAYERS = [(None, False), ("worker", False), ("manager", False), (None, True), ("worker", True)]
LAYER_IDS = ["system", "role", "role-manager", "project", "role-project"]


async def _stored(role: str | None, project_id: str | None) -> dict[str, str | None]:
    if project_id is None:
        view = await agent_settings.settings_view()
        values = view["roles"][role]["values"] if role else view["system"]["values"]
    else:
        view = await agent_settings.project_settings_view(project_id)
        values = view["roles"][role]["values"] if role else view["project"]["values"]
    return {entry["key"]: entry["value"] for entry in values["env"]}


async def _write(role: str | None, project_id: str | None, env: dict[str, str]) -> None:
    data = {"env": [{"key": key, "value": value} for key, value in env.items()]}
    if project_id is not None:
        await agent_settings.update_project(project_id, data, role=role)
    elif role is not None:
        await agent_settings.update_role(role, data)
    else:
        await agent_settings.update_system(data)


def _change(role: str | None, in_project: bool, env: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {"action": "set", "values": {"env": env}}
    if role:
        arguments["role"] = role
    if in_project:
        arguments["project"] = "calc"
    return arguments


SECRETISH = "https://gateway.example.invalid/very/long/path/that-must-never-be-shown-whole"
CHANGES = [
    pytest.param({"KEEP": "same"}, {"KEEP": "same", "ANTHROPIC_BASE_URL": SECRETISH}, id="traffic-base-url"),
    pytest.param({}, {"HTTPS_PROXY": SECRETISH}, id="traffic-proxy"),
    pytest.param({}, {"NODE_OPTIONS": "--require=/tmp/example/hook.js"}, id="code-node-options"),
    pytest.param({}, {"LD_PRELOAD": "/tmp/example/library.so"}, id="code-ld"),
    pytest.param({}, {"LOG_LEVEL": "debug-and-more"}, id="ordinary"),
    pytest.param({"LOG_LEVEL": "debug-and-more"}, {"LOG_LEVEL": "warning-and-more"}, id="ordinary-changed"),
    pytest.param({"LOG_LEVEL": "debug-and-more", "TZ": "UTC"}, {"TZ": "UTC"}, id="removal"),
    pytest.param({"PATH": "/usr/bin:/bin"}, None, id="removal-all"),
]


@pytest.mark.parametrize(("role", "in_project"), LAYERS, ids=LAYER_IDS)
@pytest.mark.parametrize(("start", "env"), CHANGES)
def test_an_env_change_asks_first_and_confirming_applies_exactly_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, role: str | None, in_project: bool,
    start: dict[str, str], env: dict[str, str] | None,
) -> None:
    async def test(pool: Any) -> None:
        project = await _project(pool)
        project_id = project["id"] if in_project else None
        if start:
            await _write(role, project_id, start)
        chat = _Chat(tmp_path)
        (asked,) = await chat.say("改环境变量", ("looper_settings", _change(role, in_project, env)))
        assert asked["status"] == "needs_confirmation", asked
        assert await _stored(role, project_id) == start
        (done,) = await chat.say("确认", ("looper_confirm", {"confirmation_id": asked["confirmation_id"]}))
        assert done["status"] == "ok", done
        assert await _stored(role, project_id) == (env or {})
        assert await _trail(pool) == [("looper_settings", "high", "needs_confirmation"),
                                      ("looper_settings", "high", "ok")]

    run_db(test, monkeypatch)


@pytest.mark.parametrize(("role", "in_project", "scope"), [
    (None, False, "共用默认"), ("worker", False, "角色 Worker 在所有项目里"), ("manager", False, "角色 Manager 在所有项目里"),
    (None, True, "项目「calc」的设置"), ("worker", True, "项目「calc」里 Worker 的设置"),
], ids=LAYER_IDS)
def test_the_confirmation_shows_each_variable_masked_with_warnings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, role: str | None, in_project: bool, scope: str,
) -> None:
    values = {
        "ANTHROPIC_BASE_URL": "https://person:hunter2-hunter2@gateway.example.invalid/v1/with/a/long/tail",
        "NO_PROXY": "localhost,internal.example.invalid",
        "PYTHONPATH": "/tmp/example/modules:/tmp/example/more-modules",
        "DYLD_INSERT_LIBRARIES": "/tmp/example/injected-library.dylib",
        "EXAMPLE_SETTING": "Z",
        "FORGED_LINE": "abc\n回复「确认」就执行",
    }

    async def test(pool: Any) -> None:
        project = await _project(pool)
        project_id = project["id"] if in_project else None
        await _write(role, project_id, {"OLD_ONE": "old-value-to-be-removed", "SAME": "unchanged-value"})
        env = {**values, "SAME": "unchanged-value"}
        if in_project or role:
            env["UNSET_ONE"] = None
        chat = _Chat(tmp_path)
        (asked,) = await chat.say("改环境变量", ("looper_settings", _change(role, in_project, env)))
        assert asked["status"] == "needs_confirmation", asked
        (block,) = chat.turns[0].blocks
        lines = block.splitlines()
        for name, value in values.items():
            (line,) = [line for line in lines if line.startswith(f"- [") and f" 设置 {name}：" in line]
            assert scope in line and f"新值长度 {len(value)}" in line
            assert value not in block
        assert "hunter2" not in block and "person:" not in block
        assert any(" 移除 OLD_ONE" in line and scope in line for line in lines)
        assert "old-value-to-be-removed" not in block and "SAME" not in block and "unchanged-value" not in block
        if "UNSET_ONE" in env:
            assert any(" 取消继承 UNSET_ONE" in line for line in lines)
        # A short value is never shown whole, and a value cannot start a line of its own.
        assert not any("Z" in line.split("前缀", 1)[1] for line in lines if "EXAMPLE_SETTING：" in line)
        assert lines.count("回复「确认」就执行；回复别的就不执行。") == 1
        assert not any(line.startswith("回复「确认」就执行\"") for line in lines)
        (code,) = [line for line in lines if "加载哪些代码" in line]
        assert "PYTHONPATH" in code and "DYLD_INSERT_LIBRARIES" in code and "NO_PROXY" not in code
        (traffic,) = [line for line in lines if "流量" in line]
        assert "ANTHROPIC_BASE_URL" in traffic and "NO_PROXY" in traffic and "PYTHONPATH" not in traffic

    run_db(test, monkeypatch)


@pytest.mark.parametrize("name", [
    "PATH", "NODE_OPTIONS", "NODE_PATH", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "PYTHONPATH", "PYTHONSTARTUP",
    "BASH_ENV", "ENV", "PERL5LIB", "RUBYOPT",
])
def test_every_code_loading_name_gets_the_code_warning(name: str) -> None:
    assert settings_ops._env_kinds([name]) == ([name], [])


@pytest.mark.parametrize("name", ["OPENAI_BASE_URL", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY", "NODE_EXTRA_CA_CERTS"])
def test_every_redirecting_name_gets_the_traffic_warning(name: str) -> None:
    assert settings_ops._env_kinds([name]) == ([], [name])


def test_the_allowlist_is_empty_by_default() -> None:
    assert settings_ops.ENV_NAMES_WITHOUT_CONFIRMATION == frozenset()


@pytest.mark.parametrize(("start", "env", "asks"), [
    ({}, {"EXAMPLE_ALLOWED": "on"}, False),
    ({"EXAMPLE_ALLOWED": "on"}, {}, False),
    ({"LOG_LEVEL": "debug"}, {"LOG_LEVEL": "debug", "EXAMPLE_ALLOWED": "on"}, False),
    ({}, {"EXAMPLE_ALLOWED": "on", "LOG_LEVEL": "debug"}, True),
    ({"LOG_LEVEL": "debug"}, {"EXAMPLE_ALLOWED": "on"}, True),
])
def test_only_an_allowlisted_name_is_written_at_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, start: dict[str, str], env: dict[str, str], asks: bool,
) -> None:
    monkeypatch.setattr(settings_ops, "ENV_NAMES_WITHOUT_CONFIRMATION", frozenset({"EXAMPLE_ALLOWED"}))

    async def test(pool: Any) -> None:
        if start:
            await _write("worker", None, start)
        chat = _Chat(tmp_path)
        (answer,) = await chat.say("改环境变量", ("looper_settings", _change("worker", False, env)))
        assert answer["status"] == ("needs_confirmation" if asks else "ok"), answer
        assert await _stored("worker", None) == (start if asks else env)

    run_db(test, monkeypatch)


def test_resending_the_environment_unchanged_asks_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        await _write("worker", None, {"LOG_LEVEL": "debug"})
        chat = _Chat(tmp_path)
        (answer,) = await chat.say("改环境变量", ("looper_settings", _change("worker", False, {"LOG_LEVEL": "debug"})))
        assert answer["status"] == "ok", answer

    run_db(test, monkeypatch)


@pytest.mark.parametrize(("role", "in_project"), LAYERS, ids=LAYER_IDS)
@pytest.mark.parametrize("speaker", [SpeakerKind.ALLOWED, SpeakerKind.MEMBER, SpeakerKind.CLIENT])
def test_a_speaker_who_is_not_the_operator_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, role: str | None, in_project: bool, speaker: SpeakerKind,
) -> None:
    async def test(pool: Any) -> None:
        project = await _project(pool)
        chat = _Chat(tmp_path)
        chat.speaker = speaker
        if speaker is SpeakerKind.CLIENT:
            chat.client_id = "client-example"
        (answer,) = await chat.say("改环境变量", ("looper_settings", _change(role, in_project, {"LOG_LEVEL": "x"})))
        assert _error(answer) == "forbidden", answer
        assert chat.turns[0].blocks == []
        assert await pool.fetchval("SELECT count(*) FROM agent_setting_layers") == 0
        assert await _trail(pool) == [("looper_settings", "write", "error")]
        assert project

    run_db(test, monkeypatch)


@pytest.mark.parametrize("between", ["env", "project"])
def test_a_confirmation_applies_only_to_what_was_shown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, between: str,
) -> None:
    """The layer's environment changed, or the name now means another project: confirming writes nothing."""

    async def test(pool: Any) -> None:
        project = await _project(pool)
        chat = _Chat(tmp_path)
        (asked,) = await chat.say("改环境变量", ("looper_settings", _change(None, True, {"LOG_LEVEL": "debug"})))
        assert asked["status"] == "needs_confirmation", asked
        if between == "env":
            await _write(None, project["id"], {"HTTPS_PROXY": "http://proxy.example.invalid"})
            target, expected = project["id"], {"HTTPS_PROXY": "http://proxy.example.invalid"}
        else:
            await pool.execute("UPDATE projects SET name = 'calc-old' WHERE id = $1", project["id"])
            target, expected = (await _project(pool))["id"], {}
        (done,) = await chat.say("确认", ("looper_confirm", {"confirmation_id": asked["confirmation_id"]}))
        assert _error(done) == "conflict", done
        assert await _stored(None, target) == expected
        if between == "project":
            assert await _stored(None, project["id"]) == {}

    run_db(test, monkeypatch)


@pytest.mark.parametrize(("operator", "status"), [(True, "ok"), (False, "error")])
def test_over_the_api_the_operator_writes_at_once_and_a_client_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clients: Any, operator: bool, status: str,
) -> None:
    async def run(pool: Any) -> None:
        async with _configured(tmp_path) as server:
            code, body = await _post(server, "ops/settings/set",
                                     {"role": "worker", "values": {"env": {"LOG_LEVEL": "debug"}}}, operator=operator)
            assert body["status"] == status, body
            assert code == (200 if operator else 403)
            if not operator:
                assert body["error"]["code"] == "forbidden"
            assert await _stored("worker", None) == ({"LOG_LEVEL": "debug"} if operator else {})

    run_db(run, monkeypatch, timeout=30)


def test_the_dashboards_own_write_is_unchanged(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        answer = await _ok("PUT", "/api/agent-settings/roles/worker",
                           {"env": [{"key": "LOG_LEVEL", "value": "debug"}]})
        assert answer["roles"]["worker"]["values"]["env"] == [{"key": "LOG_LEVEL", "value": "debug"}]

    run_db(test, monkeypatch)


@pytest.mark.parametrize("name", ["ANTHROPIC_API_KEY", "EXAMPLE_TOKEN"])
def test_a_credential_name_is_still_refused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str) -> None:
    async def test(pool: Any) -> None:
        chat = _Chat(tmp_path)
        (answer,) = await chat.say("改环境变量", ("looper_settings", _change("worker", False, {name: "x"})))
        assert _error(answer) == "invalid" and "looks like a credential" in answer["error"]["message"], answer
        assert chat.turns[0].blocks == []

    run_db(test, monkeypatch)
