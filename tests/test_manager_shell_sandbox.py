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
from looper.agents import (chat_settings, claude_cli, manager_shell_sandbox, server_address,
                           task_manager_readback as rb, task_manager_sandbox as sandbox)
from looper.agents.agent_settings import AgentSettings, AgentType, Launch
from looper.agents.bus import MessageBus
from looper.agents.message import MANAGER_ADDRESS, MessageEnvelope, MessageType
from looper.agents.profile_registry import builtin_resolved_profile
from looper.agents.runtimes import CLAUDE_CODE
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
    return Launch(AgentSettings(profile=builtin_resolved_profile()), role=AgentType.MANAGER, **fields)


# --- default off ---


def test_the_switch_is_off_by_default():
    assert chat_settings.manager_shell_sandbox_view() == {"enabled": False, "allowed_domains": ["*"]}
    assert not manager_shell_sandbox.applies("manager", main_session=True)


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
        "sandbox_unavailable", "launch_not_built", "settings_mismatch", "readback_unanswered"}
    for reason in reasons:
        refused = manager_shell_sandbox.SandboxRefused(reason, "synthetic")
        assert refused.reason is reason
        assert refused.error.startswith(f"shell_sandbox/{reason.value}: ")
        assert f"原因：{reason.value}" in refused.reply
    launch = _launch()

    def attach():
        return asyncio.run(manager_shell_sandbox.attach(
            launch, runtime_root=tmp_path, work_dir=tmp_path, config_file=None))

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
    assert manager_shell_sandbox.applies("manager", main_session=True)
    assert not manager_shell_sandbox.applies("manager", main_session=False)
    assert not manager_shell_sandbox.applies("another-manager", main_session=True)


def test_another_runtime_is_refused_not_run_unsandboxed():
    from looper.agents.runtimes import ADAPTERS

    class Other:
        runtime = ADAPTERS["codex"]

    assert manager_shell_sandbox.unsupported(Other())
    assert manager_shell_sandbox.unsupported(_launch()) is None


def test_a_process_without_a_sandbox_is_stale_once_the_switch_is_on(tmp_path):
    from types import SimpleNamespace
    from looper.agents.managers_api import DEFAULT_MANAGER_ID

    manager, session = SimpleNamespace(agent_id=DEFAULT_MANAGER_ID), SimpleNamespace(key="main")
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


def _converse(root: Path, steps: list) -> list[str]:
    """One reply per step; each step is a callable run before its message is sent."""

    async def run() -> list[str]:
        publication = server_address.Publication(root, "127.0.0.1", PORT)
        bus = MessageBus(runtime_root=root)
        stand_in = fake_claude(root / "stand-in", STAND_IN.format(tests=str(Path(__file__).parent)))
        manager = ManagerAgent(config=ManagerConfig(claude_bin=stand_in, work_dir=root), runtime_root=root)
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
    assert "沙箱" in answer
    assert start.await_count == 0


def _ask_without_process() -> str:
    async def run() -> str:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bus = MessageBus(runtime_root=root)
            manager = ManagerAgent(config=ManagerConfig(claude_bin="claude", work_dir=root), runtime_root=root)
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
