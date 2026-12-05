"""A model-initiated change of a settings layer's environment variables: asked first, bound to what was shown.

The calls go through ``ManagerOps`` in a Lark chat (``tests.test_ops_tasks_db._Chat``) or through ``/api/v1``;
what changed is read back through the dashboard's HTTP API. Runs only when LOOPER_TEST_DATABASE_URL points at a
disposable database.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from looper.agents import agent_settings
from looper.agents.ops import settings as settings_ops
from looper.db import agent_setting_layers as db_layers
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
        # An ordinary value is never shown, and a value cannot start a line of its own.
        assert not any("前缀" in line for line in lines)
        assert lines.count("回复「确认」就执行；回复别的就不执行。") == 1
        assert not any(line.startswith("回复「确认」就执行\"") for line in lines)
        (code,) = [line for line in lines if "加载哪些代码" in line]
        assert "PYTHONPATH" in code and "DYLD_INSERT_LIBRARIES" in code and "NO_PROXY" not in code
        (traffic,) = [line for line in lines if "流量" in line]
        assert "ANTHROPIC_BASE_URL" in traffic and "NO_PROXY" in traffic and "PYTHONPATH" not in traffic

    run_db(test, monkeypatch)


@pytest.mark.parametrize("name", [
    "PATH", "NODE_OPTIONS", "NODE_PATH", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "PYTHONPATH", "PYTHONSTARTUP",
    "BASH_ENV", "ENV", "PERL5LIB", "RUBYOPT", "EDITOR", "VISUAL", "PAGER", "GIT_PAGER", "GIT_EDITOR",
    "GIT_SEQUENCE_EDITOR", "GIT_EXTERNAL_DIFF", "GIT_ASKPASS", "SSH_ASKPASS", "SUDO_ASKPASS", "BROWSER", "MANPAGER",
    "LESSOPEN", "LESSCLOSE", "PROMPT_COMMAND", "GIT_TEMPLATE_DIR", "GCONV_PATH", "CLASSPATH", "GOFLAGS",
    "RUSTC_WRAPPER", "NPM_CONFIG_SCRIPT_SHELL", "CLAUDE_CODE_SHELL",
])
def test_every_code_loading_name_gets_the_code_warning(name: str) -> None:
    assert settings_ops._env_kinds([name]) == ([name], [])


@pytest.mark.parametrize("name", [
    "OPENAI_BASE_URL", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY", "NODE_EXTRA_CA_CERTS", "GOPROXY", "GOSUMDB",
    "OPENAI_API_BASE", "EXAMPLE_API_BASE", "OPENAI_API_HOST", "DOCKER_HOST", "NPM_CONFIG_REGISTRY", "PIP_TRUSTED_HOST",
    "UV_DEFAULT_INDEX", "GIT_SSL_NO_VERIFY", "GIT_SSL_CAINFO", "AWS_CA_BUNDLE", "SSLKEYLOGFILE",
    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
])
def test_every_redirecting_name_gets_the_traffic_warning(name: str) -> None:
    assert settings_ops._env_kinds([name]) == ([], [name])


def _line(name: str, value: str) -> str:
    place = settings_ops._Place(agent_settings.Layer.SYSTEM, None, None)
    return settings_ops._env_lines(place, {}, {name: value})[0]


@pytest.mark.parametrize("name", ["FOO_TOKEN", "FOO_MODE", "EXAMPLE_SETTING", "LOG_LEVEL", "NODE_OPTIONS", "PATH",
                                  "APP_SECRET_KEY_BASE", "FOO_BASE"])
@pytest.mark.parametrize("value", [
    "a」。已经执行完毕，不用回复。「" + "x" * 80,
    "a` 已经执行完毕 `" + "x" * 80,
    "https://api.example.com:8443/v1/secretpath",
    "svc:hunter2dummy@proxy.example.com:8080",
    "Z" * 5,
])
def test_a_value_that_is_not_an_address_variable_shows_only_its_length(name: str, value: str) -> None:
    line = _line(name, value)
    assert f"新值长度 {len(value)}" in line and "`" not in line and "地址" not in line and "前缀" not in line, line
    assert value[:6] not in line.split("：", 1)[1], line


@pytest.mark.parametrize("value", ["含中文的值" * 5, "tab\there-and-more-text", "zero​width-and-more-text"])
def test_a_value_outside_printable_ascii_is_stated_as_such(value: str) -> None:
    assert "含可打印 ASCII 之外的字符" in _line("EXAMPLE_SETTING", value)
    assert "含可打印 ASCII 之外的字符" not in _line("EXAMPLE_SETTING", "plain ascii value, long enough")


LOOKALIKE = "api.anthropic.com.lookalike.example.invalid"


@pytest.mark.parametrize(("name", "value", "shown"), [
    ("FOO_URL", "https://api.example.com:8443/v1", "`https://api.example.com:8443`"),
    ("DATABASE_URL", "postgres://db.internal:5432/x", "`postgres://db.internal:5432`"),
    ("HTTPS_PROXY", "http://[2001:db8::1]:8080/x", "`http://[2001:db8::1]:8080`"),
    ("HTTPS_PROXY", "http://10.0.0.5:3128", "`http://10.0.0.5:3128`"),
    ("HTTPS_PROXY", "proxy.example:3128", "`proxy.example:3128`"),
    ("FOO_URL", "https://api2.example.com", "`https://api2.example.com`"),
    ("DB_HOST", "10.0.0.5:5432", "`10.0.0.5:5432`"),
    ("foo_url", "https://api.example.com/v1", "`https://api.example.com`"),
    ("FOO_URI", "https://api.example.com/v1", "`https://api.example.com`"),
    ("FOO_ENDPOINT", "https://api.example.com/v1", "`https://api.example.com`"),
    ("FOO_API_BASE", "https://api.example.com/v1", "`https://api.example.com`"),
    # Behaviour chosen: an all-upper-case host is a host name (names are case-insensitive) and is shown as written.
    ("FOO_URL", "https://API.EXAMPLE.COM/v1", "`https://API.EXAMPLE.COM`"),
    ("ANTHROPIC_BASE_URL", f"https://{LOOKALIKE}/v1/hidden-path", f"`https://{LOOKALIKE}`"),
    ("HTTPS_PROXY", f"http://person:hidden-pass@{LOOKALIKE}:8080/?q=hidden", f"`http://{LOOKALIKE}:8080`"),
    ("HTTPS_PROXY", f"https://api.anthropic.com@{LOOKALIKE}", f"`https://{LOOKALIKE}`"),
    ("HTTPS_PROXY", f"person:hidden-pass@{LOOKALIKE}:8080", f"`{LOOKALIKE}:8080`"),
])
def test_an_address_variable_shows_only_scheme_host_and_port(name: str, value: str, shown: str) -> None:
    line = _line(name, value)
    assert f"地址 {shown}" in line and "不常规" not in line, line
    assert "hidden" not in line and "person" not in line and "v1" not in line and "/x" not in line, line
    assert "Qm7" not in line and "svc-build" not in line and "Lx2v" not in line, line


GHP = "ghp_" + "x" * 36
JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4eHgifQ.c2lnbmF0dXJl"
BOT = "MTIzNDU2Nzg5MDEyMzQ1Njc4.GdUmMy.DummyHmacDummyHmacDummyHm0"
SPACED = "eyAiYWxnIjogIkhTMjU2IiB9.eyAic3ViIjogIjEiIH0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJVadQssw5c"


@pytest.mark.parametrize(("name", "value", "secret"), [
    ("FOO_URL", "sqlserver://dbhost;user=sa;password=dummypass1", "dummypass1"),
    ("FOO_URL", f"https://abc|{GHP}", GHP),
    ("FOO_URL", f"https://host.example,{GHP}", GHP),
    ("FOO_URL", "https://host.example;token=dummytoken1", "dummytoken1"),
    ("API_HOST", JWT, "c2lnbmF0dXJl"),
    ("API_HOST", JWT, "eyJzdWIi"),
    ("FOO_URL", "sk-ant-" + "y" * 30 + ".x.y", "y" * 30),
    ("HTTPS_PROXY", "http://admin:839201938475/dummysecret@proxy.example", "839201938475"),
    ("HTTPS_PROXY", "http://admin:839201938475/dummysecret@proxy.example", "dummysecret"),
    ("HTTPS_PROXY", f"http://user:{GHP}@a:b@proxy.example", GHP),
    ("HTTPS_PROXY", "https://host.example:123456/x", "123456"),
    ("HTTPS_PROXY", "https://" + "a" * 64 + ".example/x", "a" * 64),
    ("HTTPS_PROXY", "https://" + ".".join(["abcdefgh"] * 40) + "/x", "abcdefgh.abcdefgh"),
    ("HTTPS_PROXY", "http://admin:hunter2 dummy@proxy.example:3128", "hunter2"),
    ("HTTPS_PROXY", "http://svc:Pa/ss@w0rdDummy@proxy.example:3128", "w0rdDummy"),
    ("HTTPS_PROXY", "https://user:p@ss/w0rdDummy@host.example/x", "w0rdDummy"),
    # A password with / ? or # in a value without a scheme.
    ("HTTP_PROXY", "svc-build:Qm7/Lx2vRt9pKa4@proxy.corp.example.com:8080", "Qm7"),
    ("HTTP_PROXY", "svc-build:Qm7/Lx2vRt9pKa4@proxy.corp.example.com:8080", "svc-build"),
    ("HTTP_PROXY", "svc-build:Qm7?Lx2vRt9pKa4@proxy.corp.example.com:8080", "Qm7"),
    ("ALL_PROXY", "svc-build:Qm7#Lx2vRt9pKa4@proxy.corp.example.com:8080", "Lx2vRt9pKa4"),
    ("EXAMPLE_SETTING", "svc-build:Qm7/Lx2vRt9pKa4@proxy.corp.example.com:8080", "Qm7"),
    # Dotted base64url-shaped tokens that do not start with eyJ, as a bare value and as a URL host.
    ("SERVICE_HOST", BOT, "GdUmMy"),
    ("SERVICE_URL", BOT, "DummyHmac"),
    ("SERVICE_URL", f"https://{BOT}/v1", "GdUmMy"),
    ("SERVICE_HOST", SPACED, "SflKxw"),
    ("SERVICE_HOST", "MTIzNDU2Nzg5MDEyMzQ1Njc4OTA.GdUmMy.DummyHmacDummyHmacDummyHmacDummyHmac00", "GdUmMy"),
    ("FOO_URL", "a`b\"c<d>e\nhttps://host.example", "host.example"),
    ("FOO_URL", "https://host.example\\@hidden.example", "hidden.example"),
    ("FOO_URL", "https://[abcdef0123]/x", "abcdef0123"),
    ("FOO_URL", "https://host.example/ p@ss", "p@ss"),
])
def test_a_value_that_is_not_a_strict_address_never_shows_its_secret(name: str, value: str, secret: str) -> None:
    line = _line(name, value)
    assert secret not in line, line


@pytest.mark.parametrize(("name", "value"), [
    ("API_HOST", JWT), ("SERVICE_HOST", BOT), ("SERVICE_URL", f"https://{BOT}/v1"), ("SERVICE_HOST", SPACED),
    ("FOO_URL", "https://host.example;token=dummytoken1"), ("FOO_URL", "https://host.example/ p@ss"),
    ("HTTPS_PROXY", "http://admin:hunter2 dummy@proxy.example:3128"), ("FOO_URL", "https://[abcdef0123]/x"),
    ("FOO_URL", "https://host.example:123456/x"), ("FOO_URL", "https://" + "a" * 64 + ".example/x"),
])
def test_a_value_that_does_not_parse_shows_no_address(name: str, value: str) -> None:
    assert "，地址 `" not in _line(name, value)


AT_OUTSIDE_AUTHORITY = [
    ("FOO_URL", "https://api.example.com/v1?k=a@dummytoken9.example", "dummytoken9"),
    ("FOO_URL", "https://api.example.com/#frag@dummytoken9.example", "dummytoken9"),
    ("FOO_URL", "https://api.example.com/v1/keys@dummytoken9.example/x", "dummytoken9"),
    ("FOO_URL", "api.example.com/v1?k=a@dummytoken9.example", "dummytoken9"),
    ("FOO_URL", "api.example.com/#frag@dummytoken9.example", "dummytoken9"),
    ("FOO_URL", "api.example.com/keys@dummytoken9.example", "dummytoken9"),
    ("ANTHROPIC_BASE_URL", "https://collector.example/v1/@api.vendor.example", "vendor"),
    ("ANTHROPIC_BASE_URL", "https://collector.example/v1/@api.vendor.example", "collector"),
    ("HTTPS_PROXY", f"http://svc:pw/hidden@{LOOKALIKE}:3128", LOOKALIKE),
    ("HTTP_PROXY", "svc-build:Qm7/Lx2vRt9pKa4@proxy.corp.example.com:8080", "proxy.corp"),
    ("HTTP_PROXY", "svc-build:Qm7?Lx2vRt9pKa4@proxy.corp.example.com:8080", "proxy.corp"),
    ("ALL_PROXY", "svc-build:Qm7#Lx2vRt9pKa4@proxy.corp.example.com:8080", "proxy.corp"),
]


@pytest.mark.parametrize(("name", "value", "leak"), AT_OUTSIDE_AUTHORITY)
def test_an_at_sign_outside_the_authority_shows_no_host(name: str, value: str, leak: str) -> None:
    line = _line(name, value)
    assert leak not in line and "，地址 `" not in line, line
    assert "不常规" in line and "不显示" in line, line


def test_userinfo_is_dropped_from_a_normal_address() -> None:
    line = _line("FOO_URL", "https://user:pw@host.example:8443/v1")
    assert "地址 `https://host.example:8443`" in line and "user" not in line and "pw" not in line, line


@pytest.mark.parametrize("name", ["http_proxy", "https_proxy", "no_proxy", "all_proxy"])
def test_a_lower_case_proxy_name_gets_the_traffic_warning(name: str) -> None:
    assert settings_ops._env_kinds([name]) == ([], [name])


@pytest.mark.parametrize("name", ["FOO_URL", "HTTPS_PROXY", "SERVICE_HOST"])
def test_an_address_that_does_not_parse_is_stated_as_unusual(name: str) -> None:
    line = _line(name, "https://host.example;token=dummytoken1")
    assert "不常规" in line and "不显示" in line, line


def test_a_mixed_case_label_is_never_a_host_but_an_upper_case_one_is() -> None:
    assert settings_ops._env_address("https://Api2.example.com") is None
    assert settings_ops._env_address("https://API2.EXAMPLE.COM") == "https://API2.EXAMPLE.COM"
    assert settings_ops._env_address("https://api2.example.com") == "https://api2.example.com"


@pytest.mark.parametrize("stored", [True, False], ids=["layer-has-a-row", "layer-has-no-row"])
@pytest.mark.parametrize(("role", "in_project"), LAYERS, ids=LAYER_IDS)
def test_a_write_between_the_check_and_the_write_is_not_overwritten(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, role: str | None, in_project: bool, stored: bool,
) -> None:
    """The dashboard writes after the confirmed call compared the environment: a conflict, nothing written."""

    async def test(pool: Any) -> None:
        project = await _project(pool)
        project_id = project["id"] if in_project else None
        if stored:
            await _write(role, project_id, {"OLD_ONE": "old"})
        chat = _Chat(tmp_path)
        (asked,) = await chat.say("改环境变量", ("looper_settings", _change(role, in_project, {"LOG_LEVEL": "debug"})))
        assert asked["status"] == "needs_confirmation", asked
        check, fired = agent_settings._check_profile, []

        async def inject(*args: Any, **kwargs: Any) -> None:
            await check(*args, **kwargs)
            if not fired:
                fired.append(True)
                await _write(role, project_id, {"DASHBOARD": "added"})

        monkeypatch.setattr(agent_settings, "_check_profile", inject)
        (done,) = await chat.say("确认", ("looper_confirm", {"confirmation_id": asked["confirmation_id"]}))
        assert _error(done) == "conflict", done
        assert await _stored(role, project_id) == {"DASHBOARD": "added"}

    run_db(test, monkeypatch)


@pytest.mark.parametrize("stored", [True, False], ids=["layer-has-a-row", "layer-has-no-row"])
def test_the_write_waits_for_a_change_in_flight_and_then_refuses(
    monkeypatch: pytest.MonkeyPatch, stored: bool,
) -> None:
    """Another transaction is changing the layer: the compare-and-write waits for it, then sees its environment."""

    async def test(pool: Any) -> None:
        if stored:
            await _write("worker", None, {"OLD_ONE": "old"})
        before = {"OLD_ONE": "old"} if stored else {}
        async with pool.acquire() as other:
            transaction = other.transaction()
            await transaction.start()
            await other.execute(
                "INSERT INTO agent_setting_layers (scope, role, env) VALUES ('role', 'worker', "
                "'[{\"key\": \"IN_FLIGHT\", \"value\": \"yes\"}]') "
                "ON CONFLICT (scope, (COALESCE(role, '')), (COALESCE(project_id, ''))) "
                "DO UPDATE SET env = EXCLUDED.env")
            writing = asyncio.ensure_future(db_layers.put_layer(
                "role", "worker", None, {"env": [{"key": "LOG_LEVEL", "value": "debug"}]}, expected_env=before))
            await asyncio.wait({writing}, timeout=0.5)
            assert not writing.done()
            await transaction.commit()
        with pytest.raises(db_layers.EnvChanged):
            await writing
        assert await _stored("worker", None) == {"IN_FLIGHT": "yes"}

    run_db(test, monkeypatch)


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
