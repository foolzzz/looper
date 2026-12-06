"""A routed Manager session on DSH runs with Looper's platform tools only.

The DSH runner hosts a Manager's session. With ``Access.PLATFORM_TOOLS`` its description carries no built-in tool and
no readable directory, and its prompt carries no project instruction file; every other launch is unchanged. The
runner's own enforcement of an empty built-in set is in tests/test_dsh_runner_platform_tools.py (installed DSH).
"""
from __future__ import annotations

from tests.launch_test_support import launch_use_id

from pathlib import Path

import pytest

from looper.agents.agent_settings import Access, AgentType, Launch
from looper.agents.chat_scopes import LaunchMode
from looper.agents.library import EMPTY_LIBRARY
from looper.agents.runtimes import RuntimeUnsupported, dsh
from looper.agents.runtimes.dsh_runner import READ_ONLY_TOOLS, RUN_TOOLS
from looper.agents.runtimes.runner.session import Descriptor
from tests.test_dsh_runner_opt_in import launch, runtime  # noqa: F401  (the fixture)

PROJECT_MARKER = "PROJECT-INSTRUCTION-MARKER-7c1e"


def _platform(role: AgentType = AgentType.MANAGER) -> Launch:
    base = launch(role)
    return Launch(base.settings, EMPTY_LIBRARY, role=role, access=Access.PLATFORM_TOOLS, use_id=launch_use_id(role))


def _cwd(tmp_path: Path) -> Path:
    cwd = tmp_path / "work"
    cwd.mkdir()
    (cwd / "AGENTS.md").write_text(PROJECT_MARKER)
    return cwd


def prompt_file(tmp_path: Path) -> Path:
    prompt = tmp_path / ".local" / "prompts" / "input.md"
    prompt.parent.mkdir(parents=True, exist_ok=True)
    prompt.write_text("LOOPER_PROMPT")
    return prompt


def _description(adapter, executable, tmp_path, subject: Launch) -> Descriptor:
    cwd = tmp_path / "work"
    if not cwd.exists():
        _cwd(tmp_path)
    return Descriptor.parse(adapter.resident_command(executable, cwd=cwd, prompt_file=prompt_file(tmp_path),
                                                     launch=subject))


def test_the_runner_declares_the_mode_and_the_cli_path_does_not() -> None:
    from looper.agents.runtimes.dsh_runner import DshRunnerRuntime

    assert LaunchMode.PLATFORM_TOOLS in DshRunnerRuntime.launch_modes and LaunchMode.FULL in DshRunnerRuntime.launch_modes
    # The CLI path is not narrowed, so it stays refused (the generic refusal of a launch it cannot restrict).
    assert dsh.DshRuntime.launch_modes == frozenset({LaunchMode.FULL})
    with pytest.raises(RuntimeUnsupported, match="cannot restrict a routed Manager session"):
        _platform().args()  # the default adapter of the test run is the CLI one


def test_a_platform_tools_session_has_no_builtin_tool_and_no_directory(runtime, tmp_path) -> None:
    adapter, executable = runtime
    # The narrowing is about this session's tools, not about what the provider or knowledge would add.
    subject = _platform()
    description = _description(adapter, executable, tmp_path, subject)
    assert description.builtin == () and description.add_dirs == () and description.read_only is False
    assert description.role == "manager"


def test_other_launches_keep_their_builtin_tools(runtime, tmp_path) -> None:
    adapter, executable = runtime
    assert _description(adapter, executable, tmp_path, launch(AgentType.MANAGER)).builtin == RUN_TOOLS
    assert _description(adapter, executable, tmp_path, launch(AgentType.PLANNER)).builtin == READ_ONLY_TOOLS


@pytest.mark.parametrize("role", [AgentType.PLANNER, AgentType.WORKER, AgentType.REVIEWER])
def test_only_a_manager_session_can_be_narrowed(runtime, tmp_path, role) -> None:
    adapter, executable = runtime
    subject = _platform(role)
    # The description is the one place that decides the built-in tools, whichever path reaches it.
    with pytest.raises(RuntimeUnsupported, match="only a Manager session"):
        adapter._descriptor(subject, prompt_file(tmp_path))
    with pytest.raises(RuntimeUnsupported):
        adapter.resident_command(executable, cwd=_cwd(tmp_path), prompt_file=prompt_file(tmp_path), launch=subject)


def test_a_platform_tools_prompt_carries_no_project_instruction_file(runtime, tmp_path) -> None:
    adapter, _ = runtime
    cwd = _cwd(tmp_path)
    full = adapter.prompt_blocks(launch(AgentType.MANAGER), "LOOPER_PROMPT", cwd=cwd)
    assert any(PROJECT_MARKER in (block.text or "") for block in full), "positive control: a full run is given it"
    narrowed = adapter.prompt_blocks(_platform(), "LOOPER_PROMPT", cwd=cwd)
    assert not any(PROJECT_MARKER in (block.text or "") for block in narrowed)
    # The file the model is sent is the same text (the descriptor names the prompt file the session reads).
    argv = adapter.resident_command(str(adapter.dsh), cwd=cwd, prompt_file=prompt_file(tmp_path),
                                    launch=_platform())
    assert PROJECT_MARKER not in Path(Descriptor.parse(argv).system_prompt_file).read_text()


def test_a_platform_tools_session_is_recorded_as_given_no_instruction_file(runtime, tmp_path) -> None:
    adapter, executable = runtime
    cwd = _cwd(tmp_path)
    full = adapter.resident_command(executable, cwd=cwd, prompt_file=prompt_file(tmp_path), launch=launch())
    assert adapter.given_instructions(cwd, full), "positive control: a full run is given the file"
    narrowed = adapter.resident_command(executable, cwd=cwd, prompt_file=prompt_file(tmp_path), launch=_platform())
    assert adapter.given_instructions(cwd, narrowed) == []
