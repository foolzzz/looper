"""An agent Looper launches loads no MCP server from the operator's own CLI configuration, and no vault variable.

The operator configures each local agent CLI with an MCP server that talks to the knowledge vault with that CLI's
own key. An agent Looper starts would inherit it: its vault writes would skip Looper's write proposal and be recorded
under the CLI's own identity. Every runtime keeps its user-level configuration out of a launch (its own home, a flag
or a refusal), and no launch carries an ``OBS_*`` variable. The operator's configuration here is a fixture with an
``obs`` server and a fake key; no test reads the machine's own.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from looper.agents.agent_settings import Access, AgentType, Launch
from looper.agents.library import AgentLibrary
from looper.agents.runtimes import ADAPTERS, RuntimeUnsupported, cursor_agent
from looper.agents.runtimes.claude_code import ClaudeCodeRuntime  # noqa: F401  (registers the type)
from looper.agents.system_prompt import SystemPrompt

FAKE_KEY = "fake-vault-key-0123456789"
SERVER = "obs"
# What a vault client's own configuration puts in an agent CLI's environment.
VAULT_ENV = (("OBS_PROFILE", "agent-profile"), ("OBS_URL", "http://127.0.0.1:1"), ("OBS_API_KEY", FAKE_KEY))


def _operator_home(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The operator's own configuration of every CLI, each with the vault's MCP server, as HOME and the CLIs'
    own directory variables name it."""
    home = root / "operator"
    server = {"command": "/usr/bin/true", "args": ["serve"], "env": {"OBS_API_KEY": FAKE_KEY}}
    toml = (f'[mcp_servers.{SERVER}]\ncommand = "/usr/bin/true"\nargs = ["serve"]\n'
            f'[mcp_servers.{SERVER}.env]\nOBS_API_KEY = "{FAKE_KEY}"\n')
    for directory, name in ((".codex", "config.toml"), (".grok", "config.toml"), (".trae", "traecli.toml")):
        (home / directory).mkdir(parents=True)
        (home / directory / name).write_text(toml)
    for directory, name in ((".cursor", "mcp.json"), (".omp/agent", "mcp.json"), (".claude", "mcp.json"),
                            (".pi/agent", "mcp.json")):
        (home / directory).mkdir(parents=True, exist_ok=True)
        (home / directory / name).write_text(json.dumps({"mcpServers": {SERVER: server}}))
    (home / ".claude.json").write_text(json.dumps({"mcpServers": {SERVER: server}}))
    (home / ".mcp.json").write_text(json.dumps({"mcpServers": {SERVER: server}}))
    for name, value in {"HOME": home, "CODEX_HOME": home / ".codex", "GROK_HOME": home / ".grok",
                        "TRAE_HOME": home / ".trae", "CLAUDE_CONFIG_DIR": home / ".claude"}.items():
        monkeypatch.setenv(name, str(value))
    return home


def _prompt(root: Path) -> Path:
    return SystemPrompt("LOOPER PROMPT").write_file(root)


def _assignments(command: list[str]) -> dict[str, str]:
    """The ``env NAME=value ...`` words a command starts with."""
    found: dict[str, str] = {}
    for word in command[1:] if command[:1] == ["env"] else []:
        name, equal, value = word.partition("=")
        if not equal or not name.replace("_", "").isalnum():
            break
        found[name] = value
    return found


def _tree_text(directory: Path) -> str:
    """Everything a CLI could read under ``directory``, without following a link out of it."""
    parts = []
    for path in sorted(directory.rglob("*")):
        if path.is_file() and not path.is_symlink():
            parts.append(path.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(parts)


def _outside(path: str | Path, operator: Path) -> bool:
    return not Path(path).resolve().is_relative_to(operator.resolve())


def _clean(text: str) -> bool:
    """Nothing in ``text`` names the vault's server (as a word of its own) or holds its key."""
    return not re.search(rf"(?<![a-z0-9]){SERVER}(?![a-z0-9])", text.lower()) and FAKE_KEY not in text


def _private_homes(command: list[str], operator: Path, variables: tuple[str, ...]) -> list[Path]:
    """The home variables the command sets: each one is a directory of Looper's, outside the operator's home, and
    nothing in it names the vault's server or key."""
    assigned = _assignments(command)
    homes = []
    for name in variables:
        assert name in assigned, f"the command sets no {name}: the runtime would read the operator's own"
        path = Path(assigned[name])
        assert _outside(path, operator), f"{name} points into the operator's home"
        assert _clean(_tree_text(path)), f"{name}'s home holds the vault's server or key"
        homes.append(path)
    assert _clean(" ".join(command))
    return homes


# --- One launch per runtime ---


def _codex(settings_env: tuple[tuple[str, str], ...] = (), root: Path | None = None) -> Launch:
    from test_codex_runtime import _launch

    return _launch(env=settings_env)


def _grok(settings_env: tuple[tuple[str, str], ...] = (), root: Path | None = None) -> Launch:
    from test_grok_runtime import _launch

    return _launch(env=settings_env)


def _omp(settings_env: tuple[tuple[str, str], ...] = (), root: Path | None = None) -> Launch:
    from test_omp_runtime import _launch

    return _launch(env=settings_env)


def _coco(settings_env: tuple[tuple[str, str], ...] = (), root: Path | None = None) -> Launch:
    from test_coco_runtime import _launch

    return _launch(env=settings_env)


def _cursor(settings_env: tuple[tuple[str, str], ...] = (), root: Path | None = None) -> Launch:
    from test_cursor_agent import _launch

    return _launch(env=settings_env)


def _pi(settings_env: tuple[tuple[str, str], ...] = (), root: Path | None = None) -> Launch:
    from tests.pi_runtime_support import launch, provider

    base = launch(provider())
    return dataclasses.replace(base, settings=dataclasses.replace(base.settings, env=settings_env))


def _dsh(settings_env: tuple[tuple[str, str], ...] = (), root: Path | None = None) -> Launch:
    from test_dsh_runtime import _run_launch

    base = _run_launch(root)
    return dataclasses.replace(base, settings=dataclasses.replace(base.settings, env=settings_env))


def _claude(settings_env: tuple[tuple[str, str], ...] = (), root: Path | None = None) -> Launch:
    from tests.runtime_model_helpers import builtin_launch

    launch = builtin_launch(role=AgentType.WORKER)
    return dataclasses.replace(launch, settings=dataclasses.replace(launch.settings, env=settings_env))


def _agy(settings_env: tuple[tuple[str, str], ...] = (), root: Path | None = None) -> Launch:
    from tests.test_agy_runtime import _launch

    return _launch(env=settings_env)


LAUNCHES: dict[str, Callable[..., Launch]] = {
    "claude-code": _claude, "codex": _codex, "grok": _grok, "omp": _omp, "coco": _coco, "cursor-agent": _cursor,
    "pi": _pi, "dsh": _dsh, "agy": _agy,
}


def test_every_runtime_type_is_covered_or_has_no_process() -> None:
    """A runtime added later needs a row here (its launch and its isolation), or it runs inside ``looper serve``
    and starts no CLI that could read an operator's configuration (``api``), or it is the ACP reviewer, whose
    command runs in the operator's separate minimal config directory (``acp_policy.WritePolicy.environment``)."""
    assert set(ADAPTERS) - set(LAUNCHES) == {"api", "acp"}
    assert ADAPTERS["api"].in_process


# --- No OBS_* variable ---


@pytest.mark.parametrize("runtime", sorted(LAUNCHES))
def test_no_launch_carries_a_vault_variable(runtime: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The server's environment is not inherited (an allowlist), and a variable that the Agent settings give is
    dropped: the vault's variables never reach a CLI, whichever layer sets them."""
    for name, value in VAULT_ENV:
        monkeypatch.setenv(name, value)
    launch = LAUNCHES[runtime](settings_env=(*VAULT_ENV, ("LC_ALL", "C")), root=tmp_path)
    environment = launch.environment()
    assert not [name for name in environment if name.upper().startswith("OBS_")]
    assert FAKE_KEY not in json.dumps(environment)
    assert environment.get("LC_ALL") == "C" or runtime in {"dsh", "pi"}  # the other settings still pass


def test_a_provider_variable_named_like_the_vault_is_dropped_too(monkeypatch: pytest.MonkeyPatch) -> None:
    from test_codex_runtime import _launch, _provider

    resolved = _provider()
    provider = dataclasses.replace(resolved.provider, env=(("OBS_URL", "http://127.0.0.1:1"), ("KEEP_ME", "1")))
    launch = _launch(provider=dataclasses.replace(resolved, provider=provider))
    environment = launch.environment()
    assert "OBS_URL" not in environment and environment["KEEP_ME"] == "1"


def test_the_adapter_hook_covers_a_runtime_added_later() -> None:
    from looper.agents.runtimes import RuntimeAdapter

    class Added(ADAPTERS["codex"].__class__):
        def environment(self, launch: Launch) -> dict[str, str]:
            return {"OBS_PROFILE": "x", "PATH": "/bin"}

    assert Added().environment(None) == {"PATH": "/bin"}  # type: ignore[arg-type]
    assert RuntimeAdapter.__init_subclass__ is not object.__init_subclass__


def test_the_hook_is_what_drops_the_variable_for_a_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mutation guard: an adapter whose ``environment`` returns the settings' variables unfiltered keeps them
    without the hook."""
    class Plain:
        def environment(self, launch: Launch) -> dict[str, str]:
            return dict(launch.env)

    launch = _codex(settings_env=VAULT_ENV)
    assert "OBS_PROFILE" in Plain().environment(launch)
    assert "OBS_PROFILE" not in ADAPTERS["codex"].environment(launch)


# --- The runtimes that run in a home of Looper's own ---


@pytest.mark.parametrize("runtime,launch,variables", [
    ("codex", _codex, ("CODEX_HOME",)),
    ("coco", _coco, ("TRAE_HOME",)),
    ("grok", _grok, ("GROK_HOME", "HOME")),
    ("omp", _omp, ("HOME",)),
])
@pytest.mark.parametrize("resident", [False, True])
def test_a_private_home_runtime_reads_none_of_the_operators_configuration(
    runtime: str, launch: Callable[..., Launch], variables: tuple[str, ...], resident: bool, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    operator = _operator_home(tmp_path, monkeypatch)
    adapter = ADAPTERS[runtime]
    prompt = _prompt(tmp_path / "runtime")
    make = adapter.resident_command if resident else adapter.run_command
    command = make(runtime, cwd=tmp_path, prompt_file=prompt, launch=launch())
    _private_homes(command, operator, variables)


def test_grok_turns_off_the_scans_of_other_tools_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    """Grok also reads the MCP servers of Claude Code's and Cursor's user directories unless told not to."""
    environment = _grok().environment()
    assert [environment[f"GROK_{vendor}_MCPS_ENABLED"] for vendor in ("CLAUDE", "CURSOR")] == ["false", "false"]


def test_the_catalog_still_reaches_the_runtime_through_looper_servers(tmp_path: Path,
                                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    """Only what Looper installs for the run is in the generated configuration: its own server."""
    operator = _operator_home(tmp_path, monkeypatch)
    config = tmp_path / "mcp.json"
    config.write_text(json.dumps({"mcpServers": {"looper": {"type": "stdio", "command": "/usr/bin/true",
                                                            "args": [], "env": {}}}}))
    launch = dataclasses.replace(_codex(), library=AgentLibrary(mcp_config=str(config), role=AgentType.WORKER))
    command = ADAPTERS["codex"].run_command("codex", cwd=tmp_path, prompt_file=_prompt(tmp_path / "runtime"),
                                            launch=launch)
    home, = _private_homes(command, operator, ("CODEX_HOME",))
    assert "[mcp_servers.looper]" in (home / "config.toml").read_text()


# --- pi and dsh ---


def test_pi_loads_no_mcp_extension_and_runs_in_a_home_of_its_own(tmp_path: Path,
                                                                monkeypatch: pytest.MonkeyPatch) -> None:
    operator = _operator_home(tmp_path, monkeypatch)
    adapter = ADAPTERS["pi"]
    command = adapter.run_command("pi", cwd=tmp_path, prompt_file=_prompt(tmp_path / "runtime"), launch=_pi())
    assert "--no-mcp" in command and "--no-extensions" in command
    assert _clean(" ".join(command))
    assigned = _assignments(command)
    assert _outside(assigned["HOME"], operator)
    assert _clean(_tree_text(Path(assigned["HOME"])))


def test_dsh_runs_in_a_home_of_its_own(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from test_dsh_runtime import _headless_stand_in, _run_launch

    operator = _operator_home(tmp_path, monkeypatch)
    launch = _run_launch(tmp_path)
    command = ADAPTERS["dsh"].run_command(_headless_stand_in(tmp_path), cwd=tmp_path,
                                          prompt_file=_prompt(tmp_path / "runtime"), launch=launch)
    _private_homes(command, operator, ("HOME",))


# --- Claude Code ---


def _claude_commands(tmp_path: Path) -> dict[str, list[str]]:
    from tests.runtime_model_helpers import builtin_launch

    adapter = ADAPTERS["claude-code"]
    prompt = _prompt(tmp_path / "runtime")
    commands: dict[str, list[str]] = {}
    for role in (AgentType.MANAGER, AgentType.PLANNER, AgentType.WORKER, AgentType.REVIEWER):
        launch = builtin_launch(role=role)
        commands[f"{role.value}/run"] = adapter.run_command("claude", cwd=tmp_path, prompt_file=prompt, launch=launch)
        commands[f"{role.value}/resident"] = adapter.resident_command("claude", cwd=tmp_path, prompt_file=prompt,
                                                                      launch=launch)
    for access in Access:  # every level: full, read-only, consult, explore, advisor (no tools), platform tools
        launch = builtin_launch(role=AgentType.WORKER, access=access)
        commands[access.value] = adapter.run_command("claude", cwd=tmp_path, prompt_file=prompt, launch=launch)
    commands["processor"] = adapter.run_command("claude", cwd=tmp_path, prompt_file=prompt,
                                                launch=builtin_launch(role=AgentType.PROCESSOR))
    return commands


def test_every_claude_code_launch_loads_only_the_generated_mcp_config(tmp_path: Path,
                                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    """``--strict-mcp-config`` leaves out the user and local scopes of ``~/.claude.json``, claude.ai connectors
    and plugins' own servers; ``--mcp-config`` is Looper's file or absent."""
    _operator_home(tmp_path, monkeypatch)
    for name, command in _claude_commands(tmp_path).items():
        assert "--strict-mcp-config" in command, name
        assert _clean(" ".join(command)), name
        if "--mcp-config" in command:
            assert _clean(Path(command[command.index("--mcp-config") + 1]).read_text()), name
        assert command[command.index("--setting-sources") + 1] in ("project", ""), name  # never ``user``


def test_the_task_managers_direct_session_loads_only_the_allowed_names(tmp_path: Path,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    """The operator's own session of a task Manager is the one place a user-scope server can load, by a name the
    operator allows for it (``tasks.conversations.manager_mcp``): strict mode still leaves out every other."""
    from tests.runtime_model_helpers import builtin_launch

    _operator_home(tmp_path, monkeypatch)
    launch = builtin_launch(role=AgentType.MANAGER)
    command = ADAPTERS["claude-code"].operator_resident_command(
        "claude", cwd=tmp_path, prompt_file=_prompt(tmp_path / "runtime"), launch=launch,
        settings_dir=tmp_path / "settings")
    assert "--strict-mcp-config" in command and "--mcp-config" not in command


# --- Cursor Agent ---


def _real_cursor_file(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cursor_agent.cursor_login, "USER_MCP_FILE", ".cursor/mcp.json")


def test_cursor_refuses_while_the_operators_cursor_configures_a_server(tmp_path: Path,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    _real_cursor_file(monkeypatch)
    _operator_home(tmp_path, monkeypatch)
    adapter = ADAPTERS["cursor-agent"]
    for make in (adapter.run_command, adapter.resident_command):
        with pytest.raises(RuntimeUnsupported, match=r"Cursor Agent.*\.cursor/mcp\.json: obs"):
            make("cursor-agent", cwd=tmp_path, prompt_file=_prompt(tmp_path / "runtime"), launch=_cursor())
    assert not list((tmp_path / "runtime").rglob(cursor_agent.PLUGIN_DIR))  # refused before anything was written


@pytest.mark.parametrize("content", [None, "{}", '{"mcpServers": {}}', "not json", '{"mcpServers": []}'])
def test_cursor_starts_when_the_operators_cursor_configures_no_server(
    content: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _real_cursor_file(monkeypatch)
    home = tmp_path / "operator"
    (home / ".cursor").mkdir(parents=True)
    if content is not None:
        (home / ".cursor" / "mcp.json").write_text(content)
    monkeypatch.setenv("HOME", str(home))
    command = ADAPTERS["cursor-agent"].run_command("cursor-agent", cwd=tmp_path,
                                                   prompt_file=_prompt(tmp_path / "runtime"), launch=_cursor())
    assert "--plugin-dir" in command


def test_cursor_other_files_do_not_load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verified with the CLI: HOME's ``.claude.json`` and ``.mcp.json`` configure no Cursor server, so only
    ``.cursor/mcp.json`` is checked."""
    _real_cursor_file(monkeypatch)
    home = tmp_path / "operator"
    home.mkdir()
    for name in (".claude.json", ".mcp.json"):
        (home / name).write_text(json.dumps({"mcpServers": {SERVER: {"command": "/usr/bin/true"}}}))
    assert cursor_agent.user_mcp_servers(home) == ()


# --- Cursor Agent: a private HOME that links only the login ---


@pytest.fixture
def private_cursor_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The operator's HOME (with the vault's server in ``.cursor/mcp.json`` and a login keychain) and the layout
    where a run gets a private HOME (the macOS one)."""
    _real_cursor_file(monkeypatch)
    monkeypatch.setattr(cursor_agent.cursor_login, "isolates_home", lambda: True)
    operator = _operator_home(tmp_path, monkeypatch)
    (operator / "Library" / "Keychains").mkdir(parents=True)
    (operator / "Library" / "Keychains" / "login.keychain-db").write_text("fake keychain")
    (operator / ".ttadk").mkdir()
    for name in ("auth.json", "setting.json"):
        (operator / ".ttadk" / name).write_text("{}")
    return operator


def _cursor_run_home(command: list[str], operator: Path) -> Path:
    assigned = _assignments(command)
    home = Path(assigned["HOME"])
    assert home != operator and operator not in home.parents
    assert Path(assigned["CURSOR_CONFIG_DIR"]).parent == home.parent  # beside the run's config and data
    return home


def _visible_from(home: Path) -> list[str]:
    """Every path a Cursor process with this HOME finds: the files and links (not what a link leads to)."""
    return sorted(str(path.relative_to(home)) for path in home.rglob("*") if path.is_file() or path.is_symlink())


@pytest.mark.parametrize("make", ["run_command", "resident_command"])
def test_cursor_run_home_links_only_the_login(private_cursor_home: Path, tmp_path: Path, make: str) -> None:
    command = getattr(ADAPTERS["cursor-agent"], make)("cursor-agent", cwd=tmp_path,
                                                      prompt_file=_prompt(tmp_path / "runtime"), launch=_cursor())
    home = _cursor_run_home(command, private_cursor_home)
    assert _visible_from(home) == ["Library/Keychains"]
    assert (home / "Library" / "Keychains").resolve() == (private_cursor_home / "Library" / "Keychains").resolve()
    assert not (home / ".cursor").exists() and not (home / ".claude.json").exists()
    assert _clean(_tree_text(home.parent)) and not any(str(private_cursor_home) in word for word in command
                                                       if word.startswith("HOME="))


def test_cursor_refusal_applies_only_where_the_operators_home_is_kept(private_cursor_home: Path, tmp_path: Path,
                                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    """Control: the same operator home refuses without the private HOME, so the launch above proves the isolation."""
    adapter = ADAPTERS["cursor-agent"]
    assert adapter.run_command("cursor-agent", cwd=tmp_path, prompt_file=_prompt(tmp_path / "r1"), launch=_cursor())
    monkeypatch.setattr(cursor_agent.cursor_login, "isolates_home", lambda: False)
    with pytest.raises(RuntimeUnsupported, match=r"\.cursor/mcp\.json: obs.*remove the servers from that file"):
        adapter.run_command("cursor-agent", cwd=tmp_path, prompt_file=_prompt(tmp_path / "r2"), launch=_cursor())


def test_cursor_private_home_is_a_different_layout_with_its_own_record(private_cursor_home: Path,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = ADAPTERS["cursor-agent"]
    assert adapter.loads_operator_config is False and adapter.isolation_id == cursor_agent.PRIVATE_LAYOUT_ID
    assert adapter.launch_record(_cursor())["personal_config"] == []
    assert "Operator configuration" not in [block.name for block in adapter.prompt_blocks(_cursor(), "x")]
    monkeypatch.setattr(cursor_agent.cursor_login, "isolates_home", lambda: False)
    assert adapter.loads_operator_config is True and adapter.isolation_id == cursor_agent.HOME_LAYOUT_ID
    assert adapter.launch_record(_cursor())["personal_config"] == list(cursor_agent.PERSONAL_CONFIG)


def test_cursor_resident_turns_keep_the_private_home(private_cursor_home: Path, tmp_path: Path) -> None:
    adapter = ADAPTERS["cursor-agent"]
    command = adapter.resident_command("cursor-agent", cwd=tmp_path, prompt_file=_prompt(tmp_path / "runtime"),
                                       launch=_cursor())
    session = cursor_agent.ResidentCursor(label="label")
    session._base, _, _ = session._split(command)
    argv = session._turn_argv()
    session_home = Path(_assignments(argv)["HOME"])
    assert session_home != private_cursor_home and session_home.parent == Path(_assignments(argv)["CURSOR_DATA_DIR"]).parent
    assert argv.count(f"HOME={session_home}") == 1 and [w for w in argv if w.startswith("HOME=")] == [f"HOME={session_home}"]
    assert _visible_from(session_home) == ["Library/Keychains"]


def test_ttadk_cursor_run_home_also_links_ttadks_sign_in_files(private_cursor_home: Path, tmp_path: Path) -> None:
    from test_ttadk_cursor_agent import _launch as ttadk_launch

    command = ADAPTERS["cursor-agent"].run_command("ttadk", cwd=tmp_path, prompt_file=_prompt(tmp_path / "runtime"),
                                                   launch=ttadk_launch())
    home = _cursor_run_home(command, private_cursor_home)
    assert _visible_from(home) == [".ttadk/auth.json", ".ttadk/setting.json", "Library/Keychains"]
    assert (home / ".ttadk" / "auth.json").resolve() == (private_cursor_home / ".ttadk" / "auth.json").resolve()


def test_cursor_status_probe_asks_with_the_private_home(private_cursor_home: Path,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    """The sign-in the operator sees is the one a run has: the probe's HOME links the keychain, not the operator's."""
    import subprocess

    seen: dict[str, str] = {}

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.update(kwargs["env"])
        seen["links"] = ",".join(_visible_from(Path(kwargs["env"]["HOME"])))
        return subprocess.CompletedProcess(argv, 0, '{"status": "authenticated", "isAuthenticated": true}', "")

    monkeypatch.setattr(cursor_agent.cursor_login.subprocess, "run", run)
    assert cursor_agent.cursor_login.probe_login("cursor-agent").state is cursor_agent.cursor_login.LoginState.LOGGED_IN
    assert seen["HOME"] != str(private_cursor_home) and seen["links"] == "Library/Keychains"


def test_cursor_login_links_skip_what_the_operator_does_not_have(tmp_path: Path) -> None:
    home = cursor_agent.cursor_login.link_login(tmp_path / "home", ttadk=True, source=tmp_path / "nobody")
    assert home.is_dir() and _visible_from(home) == []


# --- Cursor Agent: the private HOME stays out of what Cursor starts for the agent ---


def _stdio_config(tmp_path: Path) -> AgentLibrary:
    config = tmp_path / "mcp.json"
    config.write_text(json.dumps({"mcpServers": {
        "looper": {"command": "python", "args": ["-m", "looper_mcp"]},
        "own-home": {"command": "tool", "env": {"HOME": "/set/by/the/server", "KEEP": "1"}},
        "remote": {"type": "http", "url": "https://mcp.invalid"}}}))
    return AgentLibrary(mcp_config=str(config))


def test_cursor_stdio_servers_get_the_operators_home_back(private_cursor_home: Path, tmp_path: Path) -> None:
    """Cursor starts a stdio server with its own environment, whose HOME is the run's private one: the server
    must see the operator's (its configuration, credentials), unless it sets HOME itself."""
    servers, _ = cursor_agent.mcp_servers(_stdio_config(tmp_path))
    assert servers["looper"]["env"]["HOME"] == str(private_cursor_home)
    assert servers["own-home"]["env"] == {"HOME": "/set/by/the/server", "KEEP": "1"}
    assert "env" not in servers["remote"]
    # What the run's plugin file carries is what Cursor starts.
    launch = dataclasses.replace(_cursor(), library=_stdio_config(tmp_path))
    command = ADAPTERS["cursor-agent"].run_command("cursor-agent", cwd=tmp_path,
                                                   prompt_file=_prompt(tmp_path / "runtime"), launch=launch)
    plugin = json.loads((_cursor_run_home(command, private_cursor_home).parent / cursor_agent.PLUGIN_DIR
                         / ".mcp.json").read_text())
    assert plugin["mcpServers"]["looper"]["env"]["HOME"] == str(private_cursor_home)


def test_cursor_stdio_servers_are_unchanged_where_the_home_is_the_operators(tmp_path: Path,
                                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cursor_agent.cursor_login, "isolates_home", lambda: False)
    servers, _ = cursor_agent.mcp_servers(_stdio_config(tmp_path))
    assert "env" not in servers["looper"] or "HOME" not in servers["looper"]["env"]


def test_cursor_runtime_notes_say_the_shell_has_a_private_home(private_cursor_home: Path,
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    """Measured with the real CLI: the agent's shell commands run with the run's private HOME, and no flag or
    variable gives the real one back."""
    assert "private HOME" in cursor_agent.runtime_notes([]) and "~/.gitconfig" in cursor_agent.runtime_notes([])
    monkeypatch.setattr(cursor_agent.cursor_login, "isolates_home", lambda: False)
    assert "private HOME" not in cursor_agent.runtime_notes([])


@pytest.mark.parametrize("first", ["native", "ttadk"])
def test_a_run_directory_shared_by_ttadk_and_native_keeps_each_homes_own_links(
    first: str, private_cursor_home: Path, tmp_path: Path,
) -> None:
    from test_ttadk_cursor_agent import _launch as ttadk_launch

    adapter = ADAPTERS["cursor-agent"]
    homes: dict[str, Path] = {}
    for kind in (first, "ttadk" if first == "native" else "native"):
        launch = ttadk_launch() if kind == "ttadk" else _cursor()
        command = adapter.run_command("ttadk" if kind == "ttadk" else "cursor-agent", cwd=tmp_path,
                                      prompt_file=_prompt(tmp_path / "runtime"), launch=launch)
        homes[kind] = _cursor_run_home(command, private_cursor_home)
    assert _visible_from(homes["native"]) == ["Library/Keychains"]
    assert _visible_from(homes["ttadk"]) == [".ttadk/auth.json", ".ttadk/setting.json", "Library/Keychains"]
    assert homes["native"] != homes["ttadk"]


def test_a_ttadk_copy_of_the_sign_in_is_replaced_by_the_link_and_reported(private_cursor_home: Path,
                                                                         tmp_path: Path) -> None:
    import asyncio

    from test_ttadk_cursor_agent import _launch as ttadk_launch

    adapter = ADAPTERS["cursor-agent"]
    launch = ttadk_launch()
    command = adapter.run_command("ttadk", cwd=tmp_path, prompt_file=_prompt(tmp_path / "runtime"), launch=launch)
    home = _cursor_run_home(command, private_cursor_home)
    assert asyncio.run(adapter.after_run(launch, command)) == []  # intact: nothing to say
    link = home / ".ttadk" / "auth.json"
    link.unlink()
    link.write_text("a copy of the tokens")  # what an atomic save that did not follow the link leaves
    notes = asyncio.run(adapter.after_run(launch, command))
    assert len(notes) == 1 and "copy" in notes[0] and "TTADK" in notes[0]
    assert link.is_symlink() and link.resolve() == (private_cursor_home / ".ttadk" / "auth.json").resolve()
    assert asyncio.run(adapter.after_run(launch, command)) == []  # reported once


def test_a_native_run_is_not_inspected_for_the_ttadk_sign_in(private_cursor_home: Path, tmp_path: Path) -> None:
    import asyncio

    adapter = ADAPTERS["cursor-agent"]
    launch = _cursor()
    command = adapter.run_command("cursor-agent", cwd=tmp_path, prompt_file=_prompt(tmp_path / "runtime"),
                                  launch=launch)
    assert asyncio.run(adapter.after_run(launch, command)) == []


# --- Cursor Agent: where the operator's HOME is kept, the refusal shows before a task starts ---


@pytest.fixture
def kept_home_with_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _real_cursor_file(monkeypatch)
    operator = _operator_home(tmp_path, monkeypatch)
    monkeypatch.setattr(cursor_agent.cursor_login, "isolates_home", lambda: False)
    return operator


def test_cursor_runtime_probe_reports_the_refusal(kept_home_with_server: Path, tmp_path: Path,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    executable = tmp_path / "cursor-agent"
    executable.write_text("#!/bin/sh\necho 2026.12.02-test\n")
    executable.chmod(0o700)
    probe = ADAPTERS["cursor-agent"].probe(str(executable))
    assert probe.version == "2026.12.02-test"
    assert probe.error and ".cursor/mcp.json: obs" in probe.error and "another runtime" in probe.error
    monkeypatch.setattr(cursor_agent.cursor_login, "isolates_home", lambda: True)
    assert ADAPTERS["cursor-agent"].probe(str(executable)).error is None  # the control


def test_cursor_login_check_fails_with_a_typed_reason_for_the_refusal(kept_home_with_server: Path) -> None:
    from looper.agents import attention, self_check

    refusal = cursor_agent.cursor_login.user_mcp_refusal()
    assert refusal
    probe = lambda: cursor_agent.cursor_login.LoginStatus(cursor_agent.cursor_login.LoginState.LOGGED_IN, "signed in")  # noqa: E731
    check = self_check.check_cursor_login(1, probe, refusal)
    assert check.id in attention.LOGIN_CHECKS and check.status == self_check.FAIL
    assert "Cursor Agent unavailable" in check.detail and ".cursor/mcp.json" in check.detail
    assert "~/.cursor/mcp.json" in check.fix
    # Controls: no refusal -> the login's own state; no profile uses it -> not checked.
    assert self_check.check_cursor_login(1, probe, None).status == self_check.OK
    assert self_check.check_cursor_login(0, probe, refusal).status == self_check.SKIP


# --- ACP ---


def test_the_acp_reviewer_command_runs_in_its_checked_config_directory(tmp_path: Path) -> None:
    """Its HOME and GROK_HOME are the separate minimal directory the policy checked, never the operator's; only
    the MCP servers written there load (stdio children), and Looper injects none (``looper_mcp_injected``)."""
    from looper.agents.runtimes.acp_policy import WritePolicy

    policy = WritePolicy(command=["grok"], scratch=tmp_path / "scratch", config_dir=tmp_path / "config",
                         protected=(), profile="", sandbox_executable="/usr/bin/sandbox-exec",
                         _temporary=None, proxy_environment={})  # type: ignore[arg-type]
    environment = policy.environment({"HOME": "/operator", "GROK_HOME": "/operator/.grok"})
    assert environment["HOME"] == environment["GROK_HOME"] == str(tmp_path / "config")
    assert policy.record["looper_mcp_injected"] is False



# --- Opt-in: the real CLIs (no model call) ---

_REAL = {"codex": ("LOOPER_REAL_CODEX", ("CODEX_HOME",), _codex), "grok": ("LOOPER_REAL_GROK", ("GROK_HOME", "HOME"), _grok)}


@pytest.mark.parametrize("runtime", sorted(_REAL))
def test_real_cli_lists_no_obs_server_in_a_looper_launch(runtime: str, tmp_path: Path,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    """Set ``LOOPER_REAL_CODEX`` / ``LOOPER_REAL_GROK`` to the real executable. The CLI's own ``mcp list`` (it starts
    no model turn and sends no request) runs in the home and environment of a launch built the way Looper builds
    it, beside a control in the operator's own home, which must list the server (else the check proves nothing)."""
    import os
    import subprocess

    variable, names, make = _REAL[runtime]
    executable = os.environ.get(variable)
    if not executable:
        pytest.skip(f"set {variable} to the real {runtime} executable to run this check")
    operator = _operator_home(tmp_path, monkeypatch)
    (operator / f".{runtime}" / "auth.json").write_text(json.dumps({"fake": "login"}))
    launch = make()
    command = ADAPTERS[runtime].run_command(executable, cwd=tmp_path, prompt_file=_prompt(tmp_path / "runtime"),
                                            launch=launch)
    assigned = _assignments(command)
    base = {key: value for key, value in launch.environment().items() if key != "LOOPER_AGENT_RUN"}

    def listed(variables: dict[str, str]) -> str:
        done = subprocess.run([executable, "mcp", "list"], env={**base, **variables}, capture_output=True,
                              text=True, timeout=60, cwd=tmp_path, check=False)
        return done.stdout + done.stderr

    assert re.search(r"(?<![a-z0-9])obs(?![a-z0-9])", listed({"HOME": str(operator)}).lower()), "control"
    assert _clean(listed({name: assigned[name] for name in names}))


@pytest.mark.skipif(not os.environ.get("LOOPER_REAL_CURSOR"), reason="set LOOPER_REAL_CURSOR to the real cursor-agent")
def test_real_cursor_lists_no_obs_server_and_stays_signed_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The real CLI (``mcp list`` and ``status`` start no model turn). The control, in the operator's own home, must
    list the server; the home of a launch built the way Looper builds it must not, and the real login must still
    count as signed in there (skipped when the machine is not signed in at all)."""
    import subprocess

    executable = os.environ["LOOPER_REAL_CURSOR"]
    real_home = os.environ["HOME"]
    monkeypatch.setattr(cursor_agent.cursor_login, "isolates_home", lambda: True)
    _real_cursor_file(monkeypatch)
    operator = _operator_home(tmp_path, monkeypatch)
    command = ADAPTERS["cursor-agent"].run_command(executable, cwd=tmp_path, prompt_file=_prompt(tmp_path / "runtime"),
                                                   launch=_cursor())
    assigned = _assignments(command)

    def mcp_list(variables: dict[str, str]) -> str:
        done = subprocess.run([executable, "mcp", "list"], env={**os.environ, **variables, "NO_OPEN_BROWSER": "1"},
                              capture_output=True, text=True, timeout=60, cwd=tmp_path, check=False,
                              stdin=subprocess.DEVNULL)
        return done.stdout + done.stderr

    own = {"CURSOR_CONFIG_DIR": str(tmp_path / "control-config"), "CURSOR_DATA_DIR": str(tmp_path / "control-data")}
    for directory in own.values():
        Path(directory).mkdir()
    assert re.search(r"(?<![a-z0-9])obs(?![a-z0-9])", mcp_list({"HOME": str(operator), **own}).lower()), "control"
    assert _clean(mcp_list({name: assigned[name] for name in ("HOME", "CURSOR_CONFIG_DIR", "CURSOR_DATA_DIR")}))
    monkeypatch.setenv("HOME", real_home)
    cursor_login = cursor_agent.cursor_login
    monkeypatch.setattr(cursor_login, "isolates_home", lambda: False)
    if cursor_login.probe_login(executable).state is not cursor_login.LoginState.LOGGED_IN:
        pytest.skip("this machine's Cursor is not signed in")
    monkeypatch.setattr(cursor_login, "isolates_home", lambda: True)
    assert cursor_login.probe_login(executable).state is cursor_login.LoginState.LOGGED_IN
