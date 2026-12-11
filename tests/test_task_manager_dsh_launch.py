"""The DSH runner path's description of a task Manager session: roles, tools, roots, instructions and shapes."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from looper.agents import runtimes
from looper.agents.agent_settings import Access, AgentType, Launch
from looper.agents.knowledge import AgentKnowledge
from looper.agents.library import EMPTY_LIBRARY
from looper.agents.model_uses import _role_reasons
from looper.agents.profile_registry import RegistryError, check_roles
from looper.agents.runtimes import dsh
from looper.agents.runtimes.dsh_runner import READ_ONLY_TOOLS, RUN_TOOLS, DshRunnerRuntime, _prompt_text
from looper.agents.runtimes.runner import protocol
from looper.agents.runtimes.runner.session import Descriptor
from looper.agents.task_manager_brief import DSH_BUILTIN_TOOLS
from tests.test_dsh_runner_opt_in import launch, runtime  # noqa: F401  (the fixture)
from tests.test_runtime_role_table import _profile

MARKER = "PROJECT-INSTRUCTION-MARKER-3f9a"


def _task_manager(access: Access, add_dirs: tuple[str, ...] = (), **fields) -> Launch:
    base = launch(AgentType.TASK_MANAGER)
    return Launch(base.settings, EMPTY_LIBRARY, role=AgentType.TASK_MANAGER, access=access,
                  knowledge=AgentKnowledge(add_dirs=add_dirs), **fields, use_id="task_manager")


def _prompt(tmp_path: Path) -> Path:
    prompt = tmp_path / ".local" / "prompts" / "input.md"
    prompt.parent.mkdir(parents=True, exist_ok=True)
    prompt.write_text("LOOPER_PROMPT")
    return prompt


def _work(tmp_path: Path) -> Path:
    cwd = tmp_path / "work"
    cwd.mkdir(exist_ok=True)
    (cwd / "AGENTS.md").write_text(MARKER)
    return cwd


def _describe(adapter, executable, tmp_path, subject: Launch) -> Descriptor:
    return Descriptor.parse(adapter.resident_command(executable, cwd=_work(tmp_path), prompt_file=_prompt(tmp_path),
                                                     launch=subject))


def test_the_brief_names_the_tools_the_runner_hands_out() -> None:
    assert DSH_BUILTIN_TOOLS == RUN_TOOLS


def test_a_direct_session_has_the_run_tools_and_no_directory_beside_its_own(runtime, tmp_path) -> None:
    adapter, executable = runtime
    description = _describe(adapter, executable, tmp_path, _task_manager(Access.FULL))
    assert description.role == "task_manager"
    assert description.builtin == RUN_TOOLS and description.read_only is False
    assert description.add_dirs == ()
    assert Descriptor.parse(description.to_argv()) == description


def test_a_background_session_has_the_read_tools_only(runtime, tmp_path) -> None:
    adapter, executable = runtime
    description = _describe(adapter, executable, tmp_path, _task_manager(Access.READ_ONLY))
    assert description.builtin == READ_ONLY_TOOLS and description.read_only is True and description.add_dirs == ()


def test_no_knowledge_or_read_directory_reaches_the_roots(runtime, tmp_path) -> None:
    adapter, executable = runtime
    subject = _task_manager(Access.FULL, (str(tmp_path / "one"),), read_dirs=(str(tmp_path / "extra"),))
    assert _describe(adapter, executable, tmp_path, subject).add_dirs == ()
    # The control: the Planner's description does carry them, so the empty tuple above is the role's rule.
    other = replace(launch(AgentType.PLANNER), knowledge=AgentKnowledge(add_dirs=(str(tmp_path / "one"),)),
                    read_dirs=(str(tmp_path / "extra"),))
    assert _describe(adapter, executable, tmp_path, other).add_dirs == (str(tmp_path / "one"), str(tmp_path / "extra"))


def test_the_task_manager_prompt_carries_no_unfenced_instruction_file(runtime, tmp_path) -> None:
    adapter, executable = runtime
    cwd = _work(tmp_path)
    subject = _task_manager(Access.FULL)
    assert MARKER not in _prompt_text("LOOPER_PROMPT", subject, cwd=cwd)
    assert not any(MARKER in (block.text or "") for block in adapter.prompt_blocks(subject, "LOOPER_PROMPT", cwd=cwd))
    command = adapter.resident_command(executable, cwd=cwd, prompt_file=_prompt(tmp_path), launch=subject)
    assert adapter.given_instructions(cwd, command) == []
    # The control: the same directory's file does reach another role's prompt, so the check above can fail.
    planner = launch(AgentType.PLANNER)
    assert MARKER in _prompt_text("LOOPER_PROMPT", planner, cwd=cwd)
    planner_command = adapter.resident_command(executable, cwd=cwd, prompt_file=_prompt(tmp_path), launch=planner)
    assert adapter.given_instructions(cwd, planner_command) != []


def test_only_the_runner_path_serves_and_launches_the_task_manager(runtime) -> None:
    adapter, _ = runtime
    cli = dsh.DshRuntime()
    assert runtimes.serves_role(adapter, "task_manager") and not runtimes.serves_role(cli, "task_manager")
    assert adapter.task_manager_launch and not cli.task_manager_launch
    assert adapter.shell_sandbox is False and cli.shell_sandbox is False
    assert [r.value for r in _role_reasons(_profile("dsh"), AgentType.TASK_MANAGER)] == []


def test_the_cli_adapter_refuses_the_role_in_the_role_check(monkeypatch) -> None:
    monkeypatch.setitem(runtimes.ADAPTERS, "dsh", dsh.DshRuntime())
    assert any(r.value == "runtime_excludes_role" for r in _role_reasons(_profile("dsh"), AgentType.TASK_MANAGER))
    with pytest.raises(RegistryError):
        check_roles(_profile("dsh"), ["task_manager"])


def test_an_unknown_role_or_a_task_manager_without_report_shape_is_not_in_the_protocol() -> None:
    params = protocol.NewSessionParams.__annotations__["role"]
    assert "task_manager" in str(params)
    decoded = protocol.decode_result("session/new", {"session_id": "s", "report": {"tools": ["read"], "roots": ["/w"]}},
                                     {})
    assert decoded["report"] == {"tools": ["read"], "roots": ["/w"]}
    assert "report" not in protocol.decode_result("session/new", {"session_id": "s"}, {})
    accepted = protocol.decode_result("session/prompt", {"session_id": "s", "trace_id": "t", "accepted": True,
                                                         "tools": ["read", "task_status"]}, {"session_id": "s", "trace_id": "t"})
    assert accepted["tools"] == ["read", "task_status"]
