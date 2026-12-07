"""The default Manager's optional shell sandbox: off by default, its settings, its readback and the refusals."""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import os
import tempfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from fake_claude import fake_claude
from looper import loopercli
from looper.agents import (chat_settings, claude_cli, manager_shell_sandbox, server_address, vault,
                           task_manager_readback as rb, task_manager_sandbox as sandbox)
from looper.agents.agent_settings import AgentSettings, AgentType, Launch
from looper.agents.bus import MessageBus
from looper.agents.message import MANAGER_ADDRESS, MessageEnvelope, MessageType
from looper.agents.profile_registry import builtin_resolved_profile
from looper.agents.runtimes import CLAUDE_CODE
from looper.agents.session_routing import MAIN_KEY, SessionKey, SessionKind
from looper.agents.tiers.manager import ManagerAgent, ManagerConfig
from tests.manager_shell_sandbox_support import bodies
from tests.test_manager_reply import WEB, _ask, _result, _tool_use

PORT = 43123


@pytest.fixture(autouse=True)
def _restore_switch():
    before = chat_settings.manager_shell_sandbox_view()
    yield
    chat_settings.set_manager_shell_sandbox(before["enabled"], tuple(before["allowed_domains"]))


def _box(tmp_path: Path, **changes) -> sandbox.ShellSandbox:
    home, work, runtime = tmp_path / "home", tmp_path / "work", tmp_path / "runtime"
    for directory in (home, work, runtime):
        directory.mkdir(exist_ok=True)
    values = {"environments": ({"HOME": str(home)},), "runtime_root": runtime, "config_file": None,
              "service": ("127.0.0.1", PORT), "allowed_domains": ("*",), "mcp_rules": ("mcp__looper",)}
    return sandbox.shell_sandbox(work, **{**values, **changes})


def _launch(**fields) -> Launch:
    return Launch(AgentSettings(profile=builtin_resolved_profile()), role=AgentType.MANAGER, **fields, use_id="manager")


# --- default off ---


def test_the_switch_is_off_by_default():
    assert chat_settings.manager_shell_sandbox_view() == {"enabled": False, "allowed_domains": ["*"]}
    assert not manager_shell_sandbox.applies("manager", key=MAIN_KEY)


def test_default_manager_command_matches_main(monkeypatch, agent_db):
    """No switch is patched here: a default that turns the sandbox on changes this command."""
    monkeypatch.setattr(claude_cli, "_outside_memory", lambda *_, **__: [
        "/outside/CLAUDE.md", "/outside/.claude/rules/**", "/user/.claude/CLAUDE.md"])
    script = (
        "for line in sys.stdin:\n"
        "    print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 'synthetic-session'}), flush=True)\n"
        + "".join("    " + line + "\n" for line in (_tool_use() * 18 + _result(None)).splitlines())
    )
    answer = _ask(script)
    root = agent_db.start_record.await_args.kwargs["metadata"]["cwd"]
    command = [argument.replace(root, "<runtime-root>") for argument in answer["argv"]]
    digest = hashlib.sha256(json.dumps(command, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    # The digest main's Manager command has with this fixture (tests/test_delivery_guard_default_off.py).
    assert digest == "7edb2cf2ddfca62297eed3bb2831b8800c19478ef4c63ead868a3c480b1e8206"


def test_a_launch_without_a_sandbox_adds_nothing(tmp_path):
    launch = _launch()
    command = CLAUDE_CODE.resident_command("claude", cwd=tmp_path, prompt_file=tmp_path / "p.md", launch=launch)
    assert "--dangerously-skip-permissions" in command and "--permission-mode" not in command
    assert command[command.index("--setting-sources") + 1] == "project"
    settings = json.loads(command[command.index("--settings") + 1])
    assert "sandbox" not in settings and "permissions" not in settings
    assert manager_shell_sandbox.start_options(launch) == {}


# --- the launch's settings: one assertion per item ---


def _settings(command: list[str]) -> dict:
    return json.loads(Path(command[command.index("--settings") + 1]).read_text())


def test_sandboxed_launch_carries_every_item(tmp_path):
    box = _box(tmp_path)
    launch = _launch(shell_sandbox=box)
    command = CLAUDE_CODE.resident_command("claude", cwd=tmp_path / "work", prompt_file=tmp_path / "p.md",
                                           launch=launch)
    settings = _settings(command)
    block, files, network = (settings["sandbox"], settings["sandbox"]["filesystem"], settings["sandbox"]["network"])
    home, work = os.path.realpath(tmp_path / "home"), os.path.realpath(tmp_path / "work")
    assert block["enabled"] is True
    assert block["failIfUnavailable"] is True
    assert block["allowUnsandboxedCommands"] is False
    assert network["allowLocalBinding"] is False
    assert block["autoAllowBashIfSandboxed"] is True
    assert block["excludedCommands"] == []
    assert files["allowWrite"] == []
    env = {"HOME": str(tmp_path / "home")}
    assert set(sandbox.read_deny_paths(env, tmp_path / "runtime")) <= set(files["denyRead"])
    assert os.path.realpath(tmp_path / "runtime") in files["denyRead"]
    assert f"{home}/.config/looper" in files["denyRead"]
    assert f"{home}/.config/looper/client.json" in files["denyRead"]
    assert network["allowedDomains"] == ["*"]
    assert set(sandbox.service_denied_domains("127.0.0.1", PORT)) <= set(network["deniedDomains"])
    assert command[command.index("--setting-sources") + 1] == ""
    assert "disableAllHooks" not in settings
    assert command[command.index("--permission-mode") + 1] == "acceptEdits"
    assert command[command.index("--permission-prompts") + 1] == "none"
    assert "--dangerously-skip-permissions" not in command
    assert "--strict-mcp-config" in command
    permissions = settings["permissions"]
    assert permissions["allow"] == ["Read", "Skill", "WebFetch", "WebSearch", "mcp__looper"]
    assert permissions["additionalDirectories"] == []
    deny = set(permissions["deny"])
    for tool in ("Edit", "Write"):
        assert f"{tool}(/{work}/.claude/**)" in deny
        assert f"{tool}(/{work}/**/.claude/**)" in deny
        assert f"{tool}(/{home}/.claude/settings*.json)" in deny
    assert f"{work}/.claude" in files["denyWrite"]
    for name in (".zshrc", ".zprofile", ".bashrc", ".bash_profile", ".profile", ".zshenv", ".zlogin"):
        assert f"Edit(/{home}/{name})" in deny, name
        assert f"Write(/{home}/{name})" in deny, name
        assert f"{home}/{name}" in files["denyWrite"], name
    for path in files["denyRead"]:
        assert f"Read(/{path})" in deny and f"Read(/{path}/**)" in deny, path
        assert f"Edit(/{path}/**)" in deny, path
    assert not any(rule.startswith("WebFetch") for rule in deny)  # it would deny every port of the host


def test_instruction_files_at_the_work_root_are_not_writable(tmp_path):
    """A file a later, unsandboxed Claude Code start loads as project instructions: refused to the Write and Edit
    tools and to a sandboxed command, under both spellings of the work directory."""
    box = _box(tmp_path)
    settings = box.settings()
    deny, denied = set(settings["permissions"]["deny"]), settings["sandbox"]["filesystem"]["denyWrite"]
    spellings = {os.path.abspath(tmp_path / "work"), os.path.realpath(tmp_path / "work")}
    for directory in spellings:
        for name in ("CLAUDE.md", "AGENTS.md", "CLAUDE.local.md"):
            assert f"{directory}/{name}" in denied, name
            for tool in ("Edit", "Write"):
                assert f"{tool}(/{directory}/{name})" in deny, (tool, name)
    assert not any(path.endswith("/README.md") for path in denied)


def _checkout(tmp_path: Path) -> tuple[Path, list[str]]:
    """A synthetic service checkout that is also the work directory: its package, its environment and its ``.git``."""
    checkout = tmp_path / "checkout"
    for name in ("looper", ".venv/lib/python3.11/site-packages", ".git/info"):
        (checkout / name).mkdir(parents=True)
    (checkout / "README.md").write_text("project file\n")
    return checkout, [str(checkout / ".venv"), str(checkout / "looper")]


def test_the_services_own_code_is_not_writable_from_a_work_dir_that_holds_it(tmp_path):
    checkout, installation = _checkout(tmp_path)
    home, runtime = tmp_path / "home", tmp_path / "runtime"
    for directory in (home, runtime):
        directory.mkdir()
    box = sandbox.shell_sandbox(
        checkout, environments=({"HOME": str(home)},), runtime_root=runtime, config_file=None,
        service=("127.0.0.1", PORT), allowed_domains=("*",), mcp_rules=(), installation=installation,
        checkout=str(checkout))
    settings = box.settings()
    denied, deny = settings["sandbox"]["filesystem"]["denyWrite"], set(settings["permissions"]["deny"])
    real = os.path.realpath(checkout)
    for path in (f"{real}/.venv", f"{real}/looper", f"{real}/.git/info", f"{real}/.git/hooks", f"{real}/.git/config",
                 f"{real}/.git/modules", f"{real}/.git/objects/info", *sandbox.shared_write_roots({"HOME": str(home)})):
        assert path in denied, path
    for path in (f"{real}/.venv", f"{real}/looper", f"{real}/.git/info"):
        for tool in ("Edit", "Write"):
            assert f"{tool}(/{path}/**)" in deny, (tool, path)
    # Ordinary project files stay writable: nothing denied is the work directory itself or a parent of README.md.
    assert f"{real}/README.md" not in denied and real not in denied
    assert not any(entry in (f"{real}/src", f"{real}/tests") for entry in denied)


def test_the_running_installation_is_found_from_the_interpreter(tmp_path):
    import sys

    import looper

    found = set(sandbox.installation_paths())
    assert os.path.realpath(sys.prefix) in found
    assert os.path.realpath(os.path.dirname(looper.__file__)) in found
    denied = set(_box(tmp_path).settings()["sandbox"]["filesystem"]["denyWrite"])
    assert found <= denied


def test_the_outbound_review_hook_stays_in_a_sandboxed_launch(tmp_path):
    from looper.agents.outbound_hook import ToolHook

    hook = ToolHook(**{name: value for name, value in _hook_fields(ToolHook).items()})
    launch = _launch(shell_sandbox=_box(tmp_path), tool_hook=hook)
    command = CLAUDE_CODE.resident_command("claude", cwd=tmp_path / "work", prompt_file=tmp_path / "p.md",
                                           launch=launch)
    settings = _settings(command)
    assert settings["hooks"] == hook.settings() and settings["sandbox"]["enabled"] is True


def _hook_fields(cls) -> dict:
    import dataclasses

    return {field.name: (5 if "timeout" in field.name else "synthetic") for field in dataclasses.fields(cls)}


@pytest.mark.parametrize("spelling", ["127.0.0.1", "localhost", "0.0.0.0", "0", "[::]", "[::1]", "::1", "127.1",
                                      "[::ffff:127.0.0.1]", "[::ffff:0.0.0.0]"])
def test_every_spelling_of_the_service_port_is_denied(spelling):
    assert f"{spelling}:{PORT}" in sandbox.service_denied_domains("127.0.0.1", PORT)


@pytest.mark.parametrize("host, expected", [("192.0.2.7", "192.0.2.7"), ("2001:db8::1", "[2001:db8::1]"),
                                            ("looper.example.com", "looper.example.com")])
def test_the_bound_host_is_denied(host, expected):
    assert f"{expected}:{PORT}" in sandbox.service_denied_domains(host, PORT)


# --- where the client file is ---


def test_the_client_file_resolver_is_shared_with_the_command_line_client(tmp_path, monkeypatch):
    monkeypatch.setenv("LOOPER_CLIENT_FILE", str(tmp_path / "process" / "c.json"))
    assert loopercli.client_file() == tmp_path / "process" / "c.json"
    assert loopercli.client_file(environment={"HOME": "/h"}) == Path("/h/.config/looper/client.json")
    assert loopercli.client_file(environment={"HOME": "/h", "XDG_CONFIG_HOME": "/x"}) == Path("/x/looper/client.json")
    assert loopercli.client_file(environment={"LOOPER_CLIENT_FILE": "/y/c.json"}) == Path("/y/c.json")
    assert loopercli.client_file("/z.json", {"LOOPER_CLIENT_FILE": "/y/c.json"}) == Path("/z.json")


def test_client_paths_cover_the_override_the_xdg_directory_and_the_default(tmp_path):
    root = Path(os.path.realpath(tmp_path))
    environment = {"HOME": str(root / "home"), "XDG_CONFIG_HOME": str(root / "xdg"),
                   "LOOPER_CLIENT_FILE": str(root / "elsewhere" / "client.json")}
    found = set(sandbox.client_deny_paths((environment,), root / "work"))
    for directory in ("elsewhere", "xdg/looper", "home/.config/looper"):
        assert str(root / directory) in found, directory
        assert str(root / directory / "client.json") in found, directory


@pytest.mark.parametrize("parent", ["home", "work", ""])
def test_a_client_file_beside_home_or_the_work_directory_denies_only_the_file(tmp_path, parent):
    root = Path(os.path.realpath(tmp_path))
    file = root / parent / "client.json"
    environment = {"HOME": str(root / "home"), "LOOPER_CLIENT_FILE": str(file)}
    found = set(sandbox.client_deny_paths((environment,), root / "work"))
    assert str(file) in found and str(file.parent) not in found


# --- readback ---


def _compare(box: sandbox.ShellSandbox, answers: dict, mode: str | None = "acceptEdits") -> list[rb.Mismatch]:
    readback = rb.ShellReadback(mode, answers["get_settings"], answers["get_sandbox_dialog"],
                                answers["get_hooks_listing"], answers["list_permission_rules"])
    return rb.compare_shell(readback, box, rb.writes_allowed("/h", os.getuid()))


def test_a_readback_that_matches_the_launch_passes(tmp_path):
    box = _box(tmp_path)
    assert _compare(box, bodies(box.settings())) == []


def _row(answers: dict, name: str) -> dict:
    return next(row for row in answers["get_sandbox_dialog"]["lists"]["rows"] if row["id"] == name)


def _drop(answers: dict, name: str) -> None:
    row = _row(answers, name)
    row["entries"], row["total"] = row["entries"][1:], row["total"] - 1


def _effective(answers: dict) -> dict:
    return answers["get_settings"]["effective"]


LOOSENED = {
    "disabled": lambda a: _effective(a)["sandbox"].update(enabled=False),
    "fallback": lambda a: _effective(a)["sandbox"].update(failIfUnavailable=False),
    "unsandboxed": lambda a: _effective(a)["sandbox"].update(allowUnsandboxedCommands=True),
    "local_binding": lambda a: _effective(a)["sandbox"]["network"].update(allowLocalBinding=True),
    "excluded": lambda a: _effective(a)["sandbox"].update(excludedCommands=["curl *"]),
    "write_added": lambda a: _effective(a)["sandbox"]["filesystem"].update(allowWrite=["/"]),
    "read_setting": lambda a: _effective(a)["sandbox"]["filesystem"].update(denyRead=[]),
    "port_setting": lambda a: _effective(a)["sandbox"]["network"].update(deniedDomains=[]),
    "unknown_key": lambda a: _effective(a)["sandbox"].update(newLoosening=True),
    "allow_rule": lambda a: _effective(a)["permissions"]["allow"].append("Bash"),
    "runtime_reads": lambda a: _drop(a, "reads_denied"),
    "runtime_writes": lambda a: _drop(a, "writes_denied"),
    "runtime_hosts": lambda a: _drop(a, "hosts_denied"),
    "runtime_allowed": lambda a: _row(a, "writes_allowed").update(entries=[".", "/"], total=2),
    "runtime_off": lambda a: a["get_sandbox_dialog"].update(enabled=False),
    "runtime_fallback": lambda a: a["get_sandbox_dialog"].update(unsandboxed_fallback=True),
    "unsupported": lambda a: a["get_sandbox_dialog"].update(supported=False),
    "dependency": lambda a: a["get_sandbox_dialog"]["dependencies"].update(errors=["missing"]),
    "project_layer": lambda a: a["get_settings"]["sources"].append({"source": "projectSettings", "settings": {}}),
    "project_hook": lambda a: a["get_hooks_listing"]["hooks"].append({"source": "projectSettings"}),
    "rule_added": lambda a: a["list_permission_rules"]["state"]["rules"].append(
        {"behavior": "allow", "source": "localSettings", "rule": "Bash"}),
    "rule_missing": lambda a: a["list_permission_rules"]["state"]["rules"].pop(),
}


@pytest.mark.parametrize("change", sorted(LOOSENED))
def test_anything_wider_than_the_launch_is_a_mismatch(tmp_path, change):
    box = _box(tmp_path)
    answers = bodies(box.settings())
    LOOSENED[change](answers)
    assert _compare(box, answers)


def test_a_launch_in_another_permission_mode_is_a_mismatch(tmp_path):
    box = _box(tmp_path)
    assert [m.item for m in _compare(box, bodies(box.settings()), "bypassPermissions")] == ["permissions.defaultMode"]


class _Resident:
    label = "manager"

    def __init__(self, answers: dict, exited: bool = False) -> None:
        self.answers, self._exited, self.asked = answers, exited, []

    async def control(self, request: dict, *, timeout: float = 5.0) -> dict:
        self.asked.append(request["subtype"])
        if request["subtype"] not in self.answers:
            raise claude_cli.ControlUnavailable(request["subtype"], "no answer")
        return copy.deepcopy(self.answers[request["subtype"]])

    async def exited(self, timeout: float) -> bool:
        return self._exited


def test_the_guard_reads_back_at_launch_and_before_later_turns_and_refuses(tmp_path, caplog):
    box = _box(tmp_path)
    check = manager_shell_sandbox.guard(box, {"HOME": "/h"})
    resident = _Resident(bodies(box.settings()))
    asyncio.run(check(resident, "launch"))
    assert resident.asked == ["initialize", *rb.SHELL_REQUESTS]
    resident.asked.clear()
    asyncio.run(check(resident, "turn"))
    assert resident.asked == list(rb.SHELL_REQUESTS)
    resident.answers["get_sandbox_dialog"]["enabled"] = False
    with pytest.raises(manager_shell_sandbox.SandboxRefused, match="dialog.enabled"):
        asyncio.run(check(resident, "turn"))
    assert "dialog.enabled: expected true, found false" in caplog.text


def test_every_refusal_carries_its_own_typed_reason(tmp_path, monkeypatch):
    reasons = manager_shell_sandbox.RefusalReason
    assert {reason.value for reason in reasons} == {
        "sandbox_unavailable", "launch_not_built", "settings_mismatch", "readback_unanswered",
        "runtime_unsupported", "work_dir_not_isolated", "vault_setting_unreadable"}
    for reason in reasons:
        refused = manager_shell_sandbox.SandboxRefused(reason, "synthetic")
        assert refused.reason is reason
        assert refused.error.startswith(f"shell_sandbox/{reason.value}: ")
        assert f"原因：{reason.value}" in refused.reply
    launch = _launch()

    (tmp_path / "work").mkdir()
    (tmp_path / "runtime").mkdir()

    def attach():
        return asyncio.run(manager_shell_sandbox.attach(
            launch, runtime_root=tmp_path / "runtime", work_dir=tmp_path / "work", config_file=None))

    async def no_vault():
        return vault.SandboxDenials()

    monkeypatch.setattr(vault, "sandbox_denials", no_vault)
    monkeypatch.setattr(sandbox, "SUPPORTED_PLATFORM", "no-such-platform")
    with pytest.raises(manager_shell_sandbox.SandboxRefused) as unavailable:
        attach()
    assert unavailable.value.reason is reasons.SANDBOX_UNAVAILABLE
    monkeypatch.setattr(sandbox, "SUPPORTED_PLATFORM", __import__("sys").platform)

    def unreadable(*_args):
        raise OSError("synthetic")

    monkeypatch.setattr(manager_shell_sandbox, "_build", unreadable)
    with pytest.raises(manager_shell_sandbox.SandboxRefused) as not_built:
        attach()
    assert not_built.value.reason is reasons.LAUNCH_NOT_BUILT


def test_a_mismatch_and_an_unanswered_readback_have_different_reasons(tmp_path):
    check = manager_shell_sandbox.guard(_box(tmp_path), {"HOME": "/h"})
    with pytest.raises(manager_shell_sandbox.SandboxRefused) as unanswered:
        asyncio.run(check(_Resident({}), "launch"))
    assert unanswered.value.reason is manager_shell_sandbox.RefusalReason.READBACK_UNANSWERED
    resident = _Resident(bodies(_box(tmp_path).settings()))
    resident.answers["get_sandbox_dialog"]["enabled"] = False
    with pytest.raises(manager_shell_sandbox.SandboxRefused) as mismatch:
        asyncio.run(check(resident, "launch"))
    assert mismatch.value.reason is manager_shell_sandbox.RefusalReason.SETTINGS_MISMATCH


@pytest.mark.parametrize("phase, exited, refused", [("launch", True, True), ("turn", True, True),
                                                    ("resume", False, True), ("resume", True, False)])
def test_an_unanswered_readback_refuses_unless_a_resume_already_exited(tmp_path, phase, exited, refused):
    check = manager_shell_sandbox.guard(_box(tmp_path), {"HOME": "/h"})
    run = check(_Resident({}, exited), phase)
    if refused:
        with pytest.raises(manager_shell_sandbox.SandboxRefused):
            asyncio.run(run)
    else:
        asyncio.run(run)


# --- the switch ---


def test_the_switch_persists_and_restores_its_default(monkeypatch):
    stored: dict = {}

    async def put(values):
        stored.update(values)

    monkeypatch.setattr(chat_settings.db_settings, "put_settings", put)
    view = asyncio.run(chat_settings.update_manager_shell_sandbox({"enabled": True}))
    assert view == {"enabled": True, "allowed_domains": ["*"]}
    view = asyncio.run(chat_settings.update_manager_shell_sandbox({"allowed_domains": ["API.example.com"]}))
    assert view == {"enabled": True, "allowed_domains": ["api.example.com"]}
    assert stored == {"manager.shell_sandbox.enabled": "true",
                      "manager.shell_sandbox.allowed_domains": '["api.example.com"]'}
    view = asyncio.run(chat_settings.update_manager_shell_sandbox({"enabled": None, "allowed_domains": None}))
    assert view == {"enabled": False, "allowed_domains": ["*"]}


@pytest.mark.parametrize("domain", ["127.0.0.1", "localhost", "a.example.com:80", ""])
def test_a_local_or_malformed_domain_is_refused(domain):
    with pytest.raises(ValueError):
        chat_settings.checked_shell_sandbox_domains(["*", domain])


def test_an_unreadable_stored_domain_list_allows_none():
    assert chat_settings._stored_shell_sandbox_domains("not json") == ()
    assert chat_settings._stored_shell_sandbox_domains(None) == ("*",)


def test_only_the_operator_reaches_the_switch_and_chat_settings_do_not_carry_it():
    from looper.agents.v1_domains import manager_shell_sandbox as domain

    assert all(operation.operator_only for operation in domain.OPERATIONS)
    with pytest.raises(ValueError):
        chat_settings.checked({"manager_shell_sandbox_enabled": True})


def test_it_covers_only_the_default_managers_own_session():
    chat_settings.set_manager_shell_sandbox(True)
    assert manager_shell_sandbox.applies("manager", key=MAIN_KEY)
    assert not manager_shell_sandbox.applies("manager", key=SessionKey(SessionKind.GROUP, "channel-lark", "synthetic-group"))
    assert not manager_shell_sandbox.applies("another-manager", key=MAIN_KEY)


def test_another_runtime_is_refused_not_run_unsandboxed():
    from looper.agents.runtimes import ADAPTERS

    class Other:
        runtime = ADAPTERS["codex"]

    assert manager_shell_sandbox.unsupported(Other())
    assert manager_shell_sandbox.unsupported(_launch()) is None


def test_a_process_without_a_sandbox_is_stale_once_the_switch_is_on(tmp_path):
    from types import SimpleNamespace
    from looper.agents.managers_api import DEFAULT_MANAGER_ID

    manager, session = SimpleNamespace(agent_id=DEFAULT_MANAGER_ID), SimpleNamespace(key="main", route=MAIN_KEY)
    plain = _launch()
    assert not manager_shell_sandbox.stale_process(manager, plain, session)
    chat_settings.set_manager_shell_sandbox(True)
    assert manager_shell_sandbox.stale_process(manager, plain, session)
    assert not manager_shell_sandbox.stale_process(
        manager, replace(plain, shell_sandbox=_box(tmp_path)), session)


# --- the Manager, with a stand-in CLI ---

STAND_IN = r'''
import json, os, sys
sys.path.insert(0, {tests!r})
from manager_shell_sandbox_support import bodies
settings = json.load(open(sys.argv[sys.argv.index('--settings') + 1]))
answers = bodies(settings)
open('argv.json', 'w').write(json.dumps(sys.argv[1:]))
prompt = sys.argv[next(i for i, arg in enumerate(sys.argv) if arg.endswith('system-prompt-file')) + 1]
open('prompt.txt', 'w').write(open(prompt, encoding='utf-8').read())
for line in sys.stdin:
    data = json.loads(line)
    if data.get('type') == 'control_request':
        subtype = data['request']['subtype']
        open('asked.log', 'a').write(subtype + '\n')
        body = answers.get(subtype, {{}})
        if os.path.exists('loosen') and subtype == 'get_sandbox_dialog':
            body = dict(body, enabled=False)
        print(json.dumps({{'type': 'control_response', 'response': {{'subtype': 'success',
              'request_id': data['request_id'], 'response': body}}}}), flush=True)
        continue
    open('inputs.log', 'a').write('input\n')
    print(json.dumps({{'type': 'system', 'subtype': 'init', 'session_id': 'synthetic-session'}}), flush=True)
    print(json.dumps({{'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'done',
                      'session_id': 'synthetic-session'}}), flush=True)
'''


def _converse(root: Path, steps: list, payloads: list | None = None) -> list[str]:
    """One reply per step; each step is a callable run before its message is sent. ``root`` is the Manager's work
    directory; the runtime root is a separate directory (the sandbox refuses a work directory that holds it)."""

    async def run() -> list[str]:
        runtime = Path(os.path.realpath(tempfile.mkdtemp(prefix="runtime-")))
        publication = server_address.Publication(runtime, "127.0.0.1", PORT)
        bus = MessageBus(runtime_root=runtime)
        stand_in = fake_claude(runtime / "stand-in", STAND_IN.format(tests=str(Path(__file__).parent)))
        manager = ManagerAgent(config=ManagerConfig(claude_bin=stand_in, work_dir=root), runtime_root=runtime)
        manager._bus = bus
        replies = []
        try:
            for step in steps:
                step()
                await manager._handle(MessageEnvelope.create(
                    source=WEB, target=MANAGER_ADDRESS, message_type=MessageType.USER_MESSAGE,
                    payload={"text": "hello"}))
                queue = bus.get_queue(WEB.agent_id)
                while not queue.empty():
                    envelope = queue.get_nowait()
                    if envelope.message_type == MessageType.AGENT_REPLY:
                        replies.append(envelope.payload["text"])
                        if payloads is not None:
                            payloads.append(envelope.payload)
        finally:
            await manager.stop()
            await bus.shutdown()
            publication.close()
        return replies

    return asyncio.run(run())


@pytest.fixture
def on_macos(monkeypatch):
    monkeypatch.setattr(sandbox, "SUPPORTED_PLATFORM", __import__("sys").platform)


def test_the_sandboxed_manager_checks_every_turn_and_stops_at_a_mismatch(agent_db, on_macos):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(os.path.realpath(tmp))
        (root / "CLAUDE.md").write_text("SYNTHETIC-PROJECT-RULE\n")
        replies = _converse(root, [lambda: chat_settings.set_manager_shell_sandbox(True), lambda: None,
                                   lambda: (root / "loosen").write_text("")])
        argv = json.loads((root / "argv.json").read_text())
        assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"
        assert argv[argv.index("--setting-sources") + 1] == ""
        assert "SYNTHETIC-PROJECT-RULE" in (root / "prompt.txt").read_text()
        assert replies[:2] == ["done", "done"]
        assert "沙箱" in replies[2] and "dialog.enabled" in replies[2]
        assert (root / "inputs.log").read_text().splitlines() == ["input", "input"]  # the third was never written
        assert (root / "asked.log").read_text().splitlines().count("get_sandbox_dialog") == 3
        assert agent_db.finish_record.await_args.kwargs["error"].startswith(
            "shell_sandbox/settings_mismatch: the Manager's shell sandbox refused the turn")
        assert "settings_mismatch" in replies[2]


def test_a_manager_that_fails_the_first_check_writes_nothing(agent_db, on_macos):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(os.path.realpath(tmp))
        (root / "loosen").write_text("")
        (reply,) = _converse(root, [lambda: chat_settings.set_manager_shell_sandbox(True)])
        assert "dialog.enabled" in reply
        assert not (root / "inputs.log").exists()


def test_without_a_published_address_the_turn_is_refused(agent_db, on_macos, monkeypatch):
    chat_settings.set_manager_shell_sandbox(True)

    def missing(root):
        raise ValueError("synthetic: no address")

    monkeypatch.setattr(server_address, "read", missing)
    start = AsyncMock(side_effect=AssertionError("must not start"))
    monkeypatch.setattr(claude_cli.ResidentClaude, "start", start)
    answer = _ask_without_process()
    assert "沙箱" in answer and "launch_not_built" in answer
    assert start.await_count == 0


def _ask_without_process() -> str:
    async def run() -> str:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(os.path.realpath(tmp))
            work = root / "work"
            work.mkdir()
            (root / "runtime").mkdir()
            bus = MessageBus(runtime_root=root / "runtime")
            manager = ManagerAgent(config=ManagerConfig(claude_bin="claude", work_dir=work),
                                   runtime_root=root / "runtime")
            manager._bus = bus
            await manager._handle(MessageEnvelope.create(
                source=WEB, target=MANAGER_ADDRESS, message_type=MessageType.USER_MESSAGE, payload={"text": "hello"}))
            await manager.stop()
            queue = bus.get_queue(WEB.agent_id)
            replies = []
            while not queue.empty():
                envelope = queue.get_nowait()
                if envelope.message_type == MessageType.AGENT_REPLY:
                    replies.append(envelope.payload["text"])
            await bus.shutdown()
            (reply,) = replies
            return reply

    return asyncio.run(run())


# --- the boundary: the work directory must be isolated ---

Condition = manager_shell_sandbox.Condition


def _isolated(tmp_path: Path) -> tuple[Path, Path]:
    work, runtime = tmp_path / "work", tmp_path / "runtime"
    work.mkdir()
    runtime.mkdir()
    return work, runtime


def test_an_isolated_work_directory_passes(tmp_path):
    work, runtime = _isolated(tmp_path)
    (work / "src").mkdir()
    assert manager_shell_sandbox.isolation_problem(work, runtime) is None


def _service_places(tmp_path, monkeypatch) -> dict[str, Path]:
    import sys

    import looper

    static = tmp_path / "served" / "dist"
    static.mkdir(parents=True)
    (static / "index.html").write_text("synthetic")
    monkeypatch.setenv("PYTEST_LOOPER_STATIC_DIR", str(static))
    package = Path(looper.__file__).parent
    return {"package": package, "package subdirectory": package / "agents", "checkout": package.parent,
            "above the checkout": package.parent.parent, "environment prefix": Path(sys.prefix),
            "served dashboard": static, "inside the served dashboard": static / "assets",
            "above the served dashboard": static.parent}


@pytest.mark.parametrize("place", ["package", "package subdirectory", "checkout", "above the checkout",
                                   "environment prefix", "served dashboard", "inside the served dashboard",
                                   "above the served dashboard"])
def test_a_work_directory_that_is_or_holds_the_services_own_tree_is_not_isolated(tmp_path, monkeypatch, place):
    _, runtime = _isolated(tmp_path)
    places = _service_places(tmp_path, monkeypatch)
    problem = manager_shell_sandbox.isolation_problem(places[place], runtime)
    assert problem is not None and problem[0] is Condition.INSIDE_SERVICE, (place, problem)


@pytest.mark.parametrize("where", ["same", "inside", "holds"])
def test_a_work_directory_that_is_or_holds_the_runtime_root_is_not_isolated(tmp_path, where):
    work, runtime = _isolated(tmp_path)
    (runtime / "sub").mkdir()
    chosen = {"same": runtime, "inside": runtime / "sub", "holds": tmp_path}[where]
    problem = manager_shell_sandbox.isolation_problem(chosen, runtime)
    assert problem is not None and problem[0] is Condition.INSIDE_RUNTIME_ROOT


@pytest.mark.parametrize("name, condition, kind", [(".git", Condition.HAS_GIT, "dir"), (".git", Condition.HAS_GIT, "file"),
                                                   (".git", Condition.HAS_GIT, "link"), (".venv", Condition.HAS_VENV, "dir"),
                                                   (".venv", Condition.HAS_VENV, "link")])
def test_a_work_directory_with_its_own_git_or_venv_is_not_isolated(tmp_path, name, condition, kind):
    work, runtime = _isolated(tmp_path)
    entry = work / name
    if kind == "dir":
        entry.mkdir()
    elif kind == "file":
        entry.write_text("gitdir: elsewhere")
    else:
        entry.symlink_to(tmp_path / "nowhere")  # a dangling link counts
    problem = manager_shell_sandbox.isolation_problem(work, runtime)
    assert problem is not None and problem[0] is condition


def _case_variant(path: Path) -> Path | None:
    """``path`` with its last component's case swapped when that reaches the same directory (a case-insensitive
    volume), else None."""
    variant = path.parent / path.name.swapcase()
    return variant if variant != path and variant.exists() and os.path.samefile(variant, path) else None


def test_a_case_variant_spelling_of_the_checkout_is_not_isolated(tmp_path, monkeypatch):
    import looper

    _, runtime = _isolated(tmp_path)
    variant = _case_variant(Path(looper.__file__).resolve().parent.parent)
    if variant is None:
        pytest.skip("the checkout's volume is case-sensitive: a case variant is another path")
    problem = manager_shell_sandbox.isolation_problem(variant, runtime)
    assert problem is not None and problem[0] is Condition.INSIDE_SERVICE


@pytest.mark.parametrize("where", ["same", "inside"])
def test_a_case_variant_spelling_of_the_runtime_root_is_not_isolated(tmp_path, where):
    _, runtime = _isolated(tmp_path)
    (runtime / "sub").mkdir()
    variant = _case_variant(Path(os.path.realpath(runtime)))
    if variant is None:
        pytest.skip("the temporary volume is case-sensitive: a case variant is another path")
    problem = manager_shell_sandbox.isolation_problem(variant / "sub" if where == "inside" else variant, runtime)
    assert problem is not None and problem[0] is Condition.INSIDE_RUNTIME_ROOT


def _fake_stat(tree: dict[str, int]):
    """A stat over a pretend volume: each path spelled in ``tree`` has the given inode, case ignored; others do not
    exist. Two spellings that differ only in case are one directory."""
    def stat(path: str) -> os.stat_result:
        key = path.lower()
        if key not in {name.lower() for name in tree}:
            raise FileNotFoundError(path)
        inode = next(number for name, number in tree.items() if name.lower() == key)
        return os.stat_result((0o40755, inode, 7, 1, 0, 0, 0, 0, 0, 0))
    return stat


def test_directory_identity_sees_through_a_spelling_that_a_string_comparison_misses():
    stat = _fake_stat({"/srv": 1, "/srv/Checkout": 2, "/srv/Checkout/pkg": 3, "/srv/other": 4})
    assert manager_shell_sandbox._related("/srv/CHECKOUT", "/srv/Checkout", stat)
    assert manager_shell_sandbox._related("/srv/CHECKOUT/PKG", "/srv/Checkout", stat)  # inside
    assert manager_shell_sandbox._related("/SRV", "/srv/Checkout", stat)  # holds
    assert not manager_shell_sandbox._related("/srv/OTHER", "/srv/Checkout", stat)
    assert not manager_shell_sandbox._related("/srv/Checkout2", "/srv/Checkout", stat)  # not on the volume


def test_a_root_that_cannot_be_read_is_compared_as_a_string():
    stat = _fake_stat({})
    assert manager_shell_sandbox._related("/gone/inner", "/gone", stat)
    assert not manager_shell_sandbox._related("/gone2", "/gone", stat)


def test_a_work_directory_that_is_a_link_into_the_service_is_not_isolated(tmp_path):
    import looper

    _, runtime = _isolated(tmp_path)
    link = tmp_path / "link"
    link.symlink_to(Path(looper.__file__).parent)
    problem = manager_shell_sandbox.isolation_problem(link, runtime)
    assert problem is not None and problem[0] is Condition.INSIDE_SERVICE


@pytest.mark.parametrize("condition", [Condition.INSIDE_SERVICE, Condition.INSIDE_RUNTIME_ROOT, Condition.HAS_GIT,
                                       Condition.HAS_VENV])
def test_a_launch_in_a_work_directory_that_is_not_isolated_is_refused_with_its_condition(
        tmp_path, monkeypatch, on_macos, condition):
    import looper

    work, runtime = _isolated(tmp_path)
    chosen = {Condition.INSIDE_SERVICE: Path(looper.__file__).parent, Condition.INSIDE_RUNTIME_ROOT: runtime,
              Condition.HAS_GIT: work, Condition.HAS_VENV: work}[condition]
    if condition in (Condition.HAS_GIT, Condition.HAS_VENV):
        (work / (".git" if condition is Condition.HAS_GIT else ".venv")).mkdir()
    monkeypatch.setattr(manager_shell_sandbox, "_build", lambda *_: pytest.fail("a box must not be built"))
    with pytest.raises(manager_shell_sandbox.SandboxRefused) as refused:
        asyncio.run(manager_shell_sandbox.attach(_launch(), runtime_root=runtime, work_dir=chosen, config_file=None))
    assert refused.value.reason is manager_shell_sandbox.RefusalReason.WORK_DIR_NOT_ISOLATED
    assert condition.value in refused.value.reply and condition.value in refused.value.error
    assert refused.value.error.startswith("shell_sandbox/work_dir_not_isolated: ")


def test_a_manager_in_a_work_directory_that_is_not_isolated_does_not_run_and_records_the_refusal(agent_db, on_macos):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(os.path.realpath(tmp))
        (root / ".git").mkdir()
        payloads: list = []
        (reply,) = _converse(root, [lambda: chat_settings.set_manager_shell_sandbox(True)], payloads)
        assert "work_dir_not_isolated" in reply and "has_git" in reply
        assert not (root / "inputs.log").exists() and not (root / "argv.json").exists()  # no process was started
        # The reply the chat keeps carries the typed error and the failed outcome.
        assert payloads[0]["error"].startswith(
            "shell_sandbox/work_dir_not_isolated: the Manager's shell sandbox refused the turn")
        assert payloads[0]["outcome"] == "failed"


def test_the_settings_view_says_whether_the_precondition_holds_and_why_not(tmp_path):
    work, runtime = _isolated(tmp_path)
    before = manager_shell_sandbox._configured
    try:
        manager_shell_sandbox._configured = None
        assert manager_shell_sandbox.view() == {"enabled": False, "allowed_domains": ["*"],
                                                "work_dir_isolated": None, "work_dir_problem": None}
        manager_shell_sandbox.configure(work, runtime)
        assert manager_shell_sandbox.view()["work_dir_isolated"] is True
        assert manager_shell_sandbox.view()["work_dir_problem"] is None
        (work / ".venv").mkdir()
        view = manager_shell_sandbox.view()
        assert view["work_dir_isolated"] is False and view["work_dir_problem"].startswith("has_venv: ")
    finally:
        manager_shell_sandbox._configured = before


def test_the_operation_returns_the_precondition_with_the_switch(tmp_path):
    from looper.agents.v1_domains import manager_shell_sandbox as domain

    work, runtime = _isolated(tmp_path)
    before = manager_shell_sandbox._configured
    try:
        manager_shell_sandbox.configure(work, runtime)
        view = asyncio.run(domain.run(None, domain.OPERATIONS[0], {}, None, {}))
        assert view["work_dir_isolated"] is True and set(view) == set(domain.VIEW["properties"])
    finally:
        manager_shell_sandbox._configured = before


def test_another_runtime_is_a_typed_refusal_that_reaches_the_turn_record(agent_db, on_macos, monkeypatch):
    monkeypatch.setattr(manager_shell_sandbox, "unsupported", lambda launch: "沙箱只支持 Claude Code（synthetic）")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(os.path.realpath(tmp))
        payloads: list = []
        (reply,) = _converse(root, [lambda: chat_settings.set_manager_shell_sandbox(True)], payloads)
        assert "runtime_unsupported" in reply
        assert not (root / "argv.json").exists()
        assert payloads[0]["error"].startswith(
            "shell_sandbox/runtime_unsupported: the Manager's shell sandbox refused the turn")
        assert payloads[0]["outcome"] == "failed"


# --- inside the isolated directory: only what each runtime loads by itself is denied ---

# One entry per runtime: written out here on purpose, so that dropping a row of the table in code turns its test red.
EXPECTED_AUTO_LOAD = {
    "claude-code": (("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", ".mcp.json"), (".claude",)),
    "codex": (("AGENTS.override.md", "AGENTS.md", "CLAUDE.md"), (".codex",)),
    "omp": (("AGENTS.md", "CLAUDE.md", ".mcp.json"), (".omp",)),
    "grok": (("Agents.md", "Claude.md", "CLAUDE.md", "CLAUDE.local.md", "AGENT.md", "AGENTS.md", ".mcp.json"), (".grok",)),
    "cursor-agent": (("AGENTS.md", "CLAUDE.md", "CLAUDE.local.md", ".mcp.json"), (".cursor",)),
    "pi": (("AGENTS.md", "CLAUDE.md"), (".pi",)),
    "dsh": (("AGENTS.md", "CLAUDE.md", ".mcp.json"), (".dsh",)),
    "coco": (("AGENTS.md", "CLAUDE.md"), (".coco", ".trae")),
    "acp": (("AGENTS.md", "CLAUDE.md"), ()),
    "agy": (("AGENTS.md",), (".agents",)),
}


def test_the_table_has_one_row_per_runtime_that_loads_workspace_configuration():
    from looper.agents.runtimes import ADAPTERS

    # ``api`` calls a model API and has no project directory to load from.
    assert {row.runtime for row in sandbox.AUTO_LOAD_TABLE} == set(ADAPTERS) - {"api"}
    assert {row.runtime: (row.files, row.directories) for row in sandbox.AUTO_LOAD_TABLE} == EXPECTED_AUTO_LOAD
    assert all(row.nested for row in sandbox.AUTO_LOAD_TABLE)


def test_the_table_covers_the_names_the_adapters_declare():
    from looper.agents.runtimes import codex, cursor_agent, grok

    names = {row.runtime: set(row.files) for row in sandbox.AUTO_LOAD_TABLE}
    assert set(grok.INSTRUCTION_NAMES) <= names["grok"]
    assert set(cursor_agent.INSTRUCTION_NAMES) <= names["cursor-agent"]
    assert set(codex.FALLBACK_NAMES) <= names["codex"]
    from looper.agents.runtimes import instructions

    assert set(instructions.NAMES) <= names["claude-code"] & names["codex"] & names["omp"]


def _denials(tmp_path) -> tuple[str, set[str], set[str]]:
    box = _box(tmp_path)
    real = os.path.realpath(tmp_path / "work")
    return real, set(box.settings()["sandbox"]["filesystem"]["denyWrite"]), set(box.settings()["permissions"]["deny"])


@pytest.mark.parametrize("runtime", sorted(EXPECTED_AUTO_LOAD))
def test_each_runtimes_auto_loaded_names_are_denied_at_the_root_and_in_subdirectories(tmp_path, runtime):
    real, write_deny, rules = _denials(tmp_path)
    files, directories = EXPECTED_AUTO_LOAD[runtime]
    for name in (*files, *directories):
        assert f"{real}/{name}" in write_deny, (runtime, name)
        assert f"{real}/**/{name}" in write_deny, (runtime, name, "nested")
        for tool in ("Edit", "Write"):
            assert f"{tool}(/{real}/{name})" in rules, (runtime, name, tool)
            assert f"{tool}(/{real}/**/{name})" in rules, (runtime, name, tool, "nested")
    for name in directories:
        for tool in ("Edit", "Write"):
            assert f"{tool}(/{real}/{name}/**)" in rules and f"{tool}(/{real}/**/{name}/**)" in rules, (runtime, name)


@pytest.mark.parametrize("name", [".venv", ".git"])
def test_a_command_cannot_create_the_git_or_venv_the_precondition_refuses(tmp_path, name):
    real, write_deny, rules = _denials(tmp_path)
    assert f"{real}/{name}" in write_deny
    for tool in ("Edit", "Write"):
        assert f"{tool}(/{real}/{name})" in rules and f"{tool}(/{real}/{name}/**)" in rules, (name, tool)


def test_nothing_else_in_the_isolated_work_directory_is_denied(tmp_path):
    real, write_deny, rules = _denials(tmp_path)
    table = {name for files, directories in EXPECTED_AUTO_LOAD.values() for name in (*files, *directories)}
    inside = {entry for entry in write_deny if entry.startswith(f"{real}/")}
    # The second layer for a checkout (package directories, ``.venv``, ``.git`` parts) is absent here: no checkout.
    allowed = {f"{real}/{name}" for name in table} | {f"{real}/**/{name}" for name in table}
    allowed |= {f"{real}/{name}" for name in sandbox.WORK_DIR_ROOT_NAMES}
    git = {entry for entry in inside if entry.startswith(f"{real}/.git/")}
    assert inside - allowed - git == set(), inside - allowed - git
    assert f"{real}/README.md" not in write_deny and real not in write_deny


# --- the knowledge-vault client's credentials and the vault server's address ---


def _denied_reads(box: sandbox.ShellSandbox) -> set[str]:
    return set(box.read_deny)


def test_the_vault_client_directory_is_denied_for_reading_in_both_spellings(tmp_path):
    home, xdg = tmp_path / "home", tmp_path / "xdg"
    real = os.path.realpath
    plain = _box(tmp_path)
    assert real(home / ".config/obs-cli") in _denied_reads(plain)
    moved = _box(tmp_path, environments=({"HOME": str(home), "XDG_CONFIG_HOME": str(xdg)},))
    assert real(xdg / "obs-cli") in _denied_reads(moved) and real(home / ".config/obs-cli") in _denied_reads(moved)
    # A file inside it (the key) is under a denied directory, and the settings carry both Read rules.
    assert f"Read(/{real(home / '.config/obs-cli')}/**)" in plain.deny_rules
    # Cursor's XDG form too.
    assert real(xdg / "cursor") in _denied_reads(moved) and real(home / ".config/cursor") in _denied_reads(plain)
    # Not the whole configuration directory.
    assert real(home / ".config") not in _denied_reads(plain)


@pytest.mark.parametrize("url, expected", [
    ("http://127.0.0.1:8080", {f"{name}:8080" for name in sandbox.SERVICE_HOST_SPELLINGS}),
    ("http://localhost:9191/base", {f"{name}:9191" for name in sandbox.SERVICE_HOST_SPELLINGS}),
    ("http://[::1]:8080", {f"{name}:8080" for name in sandbox.SERVICE_HOST_SPELLINGS}),
    ("http://0.0.0.0:8080", {f"{name}:8080" for name in sandbox.SERVICE_HOST_SPELLINGS}),
    ("http://localhost", {f"{name}:80" for name in sandbox.SERVICE_HOST_SPELLINGS}),
    ("https://vault.example.com", {"vault.example.com:443"}),
    ("http://192.0.2.7:7000", {"192.0.2.7:7000"}),
    ("http://[2001:db8::1]:7000", {"[2001:db8::1]:7000"}),
])
def test_the_vault_servers_address_is_denied_under_every_spelling(url, expected):
    assert set(sandbox.vault_denied_domains(url)) == expected


@pytest.mark.parametrize("url", [None, "", "not a url", "http://", "http://127.0.0.1:notaport", "ftp://host"])
def test_no_or_unusable_vault_address_denies_nothing(url):
    assert sandbox.vault_denied_domains(url) == ()


def test_the_vault_address_joins_the_denied_domains_and_nothing_changes_without_one(tmp_path):
    without = _box(tmp_path)
    assert without.denied_domains == sandbox.service_denied_domains("127.0.0.1", PORT)
    # Unset or other than obs-srv: another local service on the conventional port stays reachable.
    assert not any(entry.endswith(":8080") for entry in without.denied_domains)
    with_vault = _box(tmp_path, vault_url="http://127.0.0.1:8080")
    assert set(without.denied_domains) < set(with_vault.denied_domains)
    assert {f"{name}:8080" for name in sandbox.SERVICE_HOST_SPELLINGS} <= set(with_vault.denied_domains)
    assert set(with_vault.settings()["sandbox"]["network"]["deniedDomains"]) == set(with_vault.denied_domains)
    # The admin address is read back the same way from the settings the sandbox is given.
    with_admin = _box(tmp_path, vault_url="http://127.0.0.1:8080", vault_admin_url="http://127.0.0.1:19090")
    read_back = set(with_admin.settings()["sandbox"]["network"]["deniedDomains"])
    assert {f"{name}:19090" for name in sandbox.SERVICE_HOST_SPELLINGS} <= read_back


def _stored(monkeypatch, value) -> None:
    """The knowledge vault setting as stored (a JSON text, or None for none)."""
    async def get_settings(keys):
        return {} if value is None else {vault.SETTING_KEY: value}

    monkeypatch.setattr(vault.system_settings, "get_settings", get_settings)


def _obs(**changes) -> str:
    return json.dumps({"backend": "obs-srv", "obs_srv_url": "http://127.0.0.1:18080",
                       "obs_srv_token_file": "/synthetic/token", **changes})


@pytest.mark.parametrize("stored, expected", [
    (None, vault.SandboxDenials()),
    (json.dumps({"path": "/synthetic/vault"}), vault.SandboxDenials()),
    (_obs(), vault.SandboxDenials("http://127.0.0.1:18080", None, "/synthetic/token")),
    (_obs(obs_srv_admin_url="http://127.0.0.1:19090/"),
     vault.SandboxDenials("http://127.0.0.1:18080", "http://127.0.0.1:19090", "/synthetic/token")),
    # Raw values: a token file that is not readable now (the full check would fail) is still named.
    (_obs(obs_srv_token="stored-token", obs_srv_token_file=""),
     vault.SandboxDenials("http://127.0.0.1:18080", None, None)),
])
def test_the_vault_denials_come_from_the_raw_stored_setting(monkeypatch, stored, expected):
    _stored(monkeypatch, stored)
    assert asyncio.run(vault.sandbox_denials()) == expected


@pytest.mark.parametrize("stored", ["{not json", "[1]", _obs(obs_srv_url=""), _obs(obs_srv_url="ftp://host"),
                                    _obs(obs_srv_admin_url="not a url"), _obs(obs_srv_token_file="a\0b")])
def test_an_unreadable_vault_setting_is_an_error_not_no_denial(monkeypatch, stored):
    _stored(monkeypatch, stored)
    with pytest.raises(ValueError):
        asyncio.run(vault.sandbox_denials())


def test_the_admin_address_is_a_checked_setting(monkeypatch):
    base = {"backend": "obs-srv", "obs_srv_url": "http://127.0.0.1:18080", "obs_srv_token": "tok",
            "obs_srv_scope": "whole_vault"}
    assert vault.check_config({**base, "obs_srv_admin_url": "http://127.0.0.1:19090/"}).admin_url == "http://127.0.0.1:19090"
    assert vault.check_config({**base, "obs_srv_admin_url": ""}).admin_url is None
    with pytest.raises(ValueError, match="obs_srv_admin_url"):
        vault.check_config({**base, "obs_srv_admin_url": "nope"})
    with pytest.raises(ValueError, match="unknown knowledge vault key"):
        vault.check_config({"path": "/synthetic/vault", "obs_srv_admin_url": "http://127.0.0.1:19090"})


def test_the_admin_address_and_the_token_file_are_denied(tmp_path):
    token = tmp_path / "elsewhere" / "vault.token"
    link = tmp_path / "link.token"
    token.parent.mkdir()
    token.write_text("synthetic")
    link.symlink_to(token)
    box = _box(tmp_path, vault_url="http://127.0.0.1:18080", vault_admin_url="http://127.0.0.1:19090",
               vault_token_file=str(link))
    assert {f"{name}:19090" for name in sandbox.SERVICE_HOST_SPELLINGS} <= set(box.denied_domains)
    assert {f"{name}:18080" for name in sandbox.SERVICE_HOST_SPELLINGS} <= set(box.denied_domains)
    assert os.path.realpath(token) in box.read_deny and str(link) in box.read_deny
    assert f"Read(/{os.path.realpath(token)})" in box.deny_rules
    plain = _box(tmp_path)
    assert os.path.realpath(token) not in plain.read_deny and not any(d.endswith(":19090") for d in plain.denied_domains)


def test_the_container_engine_sockets_are_denied_and_unix_sockets_stay_unallowed(tmp_path):
    home, real = tmp_path / "home", os.path.realpath
    (home / ".docker" / "run").mkdir(parents=True)
    (home / ".docker" / "run" / "docker.sock").write_text("")
    box = _box(tmp_path)
    for path in (home / ".docker" / "run" / "docker.sock", "/var/run/docker.sock", "/run/docker.sock"):
        assert real(path) in box.read_deny
        assert f"Read(/{real(path)})" in box.deny_rules
    network = sandbox.settings_content(tmp_path / "work", write_deny=(), read_deny=box.read_deny)["sandbox"]["network"]
    assert network["allowUnixSockets"] == [] and network["allowAllUnixSockets"] is False


@pytest.mark.parametrize("name, variable, suffix", [
    (".cursor", "CURSOR_CONFIG_DIR", ""), (".gemini", "GEMINI_CLI_HOME", ".gemini"), (".omp", "PI_CODING_AGENT_DIR", "")])
def test_other_agent_clis_homes_are_denied_for_reading(tmp_path, name, variable, suffix):
    home, moved = tmp_path / "home", tmp_path / "moved"
    real = os.path.realpath
    assert real(home / name) in _denied_reads(_box(tmp_path))
    box = _box(tmp_path, environments=({"HOME": str(home), variable: str(moved)},))
    assert real(moved / suffix) in _denied_reads(box) and real(home / name) in _denied_reads(box)
    assert f"Read(/{real(home / name)}/**)" in box.deny_rules
    entries = sandbox.read_deny_entries({"HOME": str(home)}, tmp_path / "runtime")
    assert {entry.path: entry.deny_class for entry in entries}[home / name] is sandbox.DenyClass.AGENT_STATE


@pytest.mark.parametrize("config, denied", [
    (vault.SandboxDenials("http://127.0.0.1:18080", "http://127.0.0.1:19090", "/synthetic/token"), True),
    (vault.SandboxDenials(), False),
])
def test_attach_denies_the_configured_vault_server_only_for_the_obs_srv_backend(
        tmp_path, monkeypatch, on_macos, config, denied):
    work, runtime = tmp_path / "work", tmp_path / "runtime"
    work.mkdir(), runtime.mkdir()
    seen: list = []

    async def loaded():
        return config

    def build(launch, runtime_root, work_dir, config_file, denials):
        seen.append(denials)
        return _box(tmp_path, vault_url=denials.url, vault_admin_url=denials.admin_url,
                    vault_token_file=denials.token_file)

    monkeypatch.setattr(vault, "sandbox_denials", loaded)
    monkeypatch.setattr(manager_shell_sandbox, "_build", build)
    box = asyncio.run(manager_shell_sandbox.attach(_launch(), runtime_root=runtime, work_dir=work, config_file=None)
                      ).shell_sandbox
    assert seen == [config]
    assert ("127.0.0.1:18080" in box.denied_domains) is denied and ("127.0.0.1:19090" in box.denied_domains) is denied
    assert ("/synthetic/token" in box.read_deny) is denied


@pytest.mark.parametrize("failure", [ValueError("not json"), OSError("db down")])
def test_a_vault_setting_that_cannot_be_read_stops_the_shell_from_starting(tmp_path, monkeypatch, on_macos, failure):
    work, runtime = tmp_path / "work", tmp_path / "runtime"
    work.mkdir(), runtime.mkdir()

    async def broken():
        raise failure

    def never(*_args, **_kwargs):
        raise AssertionError("a sandbox was built without the vault denial")

    monkeypatch.setattr(vault, "sandbox_denials", broken)
    monkeypatch.setattr(manager_shell_sandbox, "_build", never)
    with pytest.raises(manager_shell_sandbox.SandboxRefused) as refused:
        asyncio.run(manager_shell_sandbox.attach(_launch(), runtime_root=runtime, work_dir=work, config_file=None))
    assert refused.value.reason is manager_shell_sandbox.RefusalReason.VAULT_SETTING_UNREADABLE
    assert "vault_setting_unreadable" in refused.value.error
