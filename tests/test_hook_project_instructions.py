"""A Claude Code run with the outbound review's hook reads no settings file, so Looper puts the project's instruction
files in its system prompt itself; a run's record names exactly the files that run is given."""

from __future__ import annotations

from tests.launch_test_support import launch_use_id

import hashlib
from pathlib import Path
from typing import Any

import pytest

from looper.agents import outbound_hook
from looper.agents.agent_settings import Access, AgentSettings, AgentType, Launch
from looper.agents.profile_registry import BUILTIN_PROVIDER, BUILTIN_RUNTIME
from looper.agents.runtimes.claude_code import ClaudeCodeRuntime
from looper.agents.runtimes.instructions import record
from tests.runtime_model_helpers import resolved_profile

RUNTIME = ClaudeCodeRuntime()
HOOK = outbound_hook.ToolHook("echo hi")
FLAG = "--append-system-prompt-file"
BASE = "Looper's own prompt."
COMMANDS = ("run_command", "resident_command")


def _launch(**kwargs: Any) -> Launch:
    profile = resolved_profile("agent-claude-code-opus", "claude-code/opus", BUILTIN_RUNTIME, BUILTIN_PROVIDER, "opus")
    return Launch(AgentSettings(profile=profile), **{"role": AgentType.WORKER, **kwargs}, use_id=launch_use_id({'role': AgentType.WORKER, **kwargs}.get("role")))


def _project(tmp_path: Path, files: dict[str, str]) -> tuple[Path, Path]:
    work = tmp_path / "repo"
    (work / ".git").mkdir(parents=True)
    for name, text in files.items():
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text(text, encoding="utf-8")
    prompt = tmp_path / "rt" / ".local" / "prompts" / "looper.md"
    prompt.parent.mkdir(parents=True)
    prompt.write_text(BASE, encoding="utf-8")
    return work, prompt


def _command(kind: str, work: Path, prompt: Path, launch: Launch) -> list[str]:
    return getattr(RUNTIME, kind)("claude", cwd=work, prompt_file=prompt, launch=launch)


def _given(command: list[str]) -> str:
    return Path(command[command.index(FLAG) + 1]).read_text(encoding="utf-8")


@pytest.mark.parametrize("kind", COMMANDS)
def test_a_hooked_run_is_given_the_projects_instructions_and_its_record_says_so(tmp_path: Path, kind: str) -> None:
    work, prompt = _project(tmp_path, {"CLAUDE.md": "Root rule.\n", "pkg/CLAUDE.md": "Package rule.\n",
                                       "AGENTS.md": "Not given: the project has a CLAUDE.md.\n"})
    command = _command(kind, work / "pkg", prompt, _launch(tool_hook=HOOK))
    assert command[command.index("--setting-sources") + 1] == ""
    text = _given(command)
    assert "Root rule." in text and "Package rule." in text and "Not given" not in text
    assert text.index("Root rule.") < text.index("Package rule.") < text.index(BASE)
    assert prompt.read_text(encoding="utf-8") == BASE  # the run's own prompt file is not rewritten
    entries = RUNTIME.given_instructions(work / "pkg", command)
    assert [(entry["path"], entry["delivery"]) for entry in entries] == [("../CLAUDE.md", "injected"),
                                                                        ("CLAUDE.md", "injected")]
    assert entries[0]["sha256"] == hashlib.sha256(b"Root rule.").hexdigest()


def test_the_record_is_of_what_the_command_carries_not_of_what_the_directory_holds_later(tmp_path: Path) -> None:
    work, prompt = _project(tmp_path, {"CLAUDE.md": "First.\n"})
    command = _command("resident_command", work, prompt, _launch(tool_hook=HOOK))
    before = RUNTIME.given_instructions(work, command)
    (work / "CLAUDE.md").write_text("Second.\n", encoding="utf-8")
    assert RUNTIME.given_instructions(work, command) == before and "First." in _given(command)
    later = _command("resident_command", work, prompt, _launch(tool_hook=HOOK))
    assert later != command and "Second." in _given(later) and RUNTIME.given_instructions(work, later) != before


def test_a_file_looper_leaves_out_is_neither_given_nor_recorded(tmp_path: Path) -> None:
    (tmp_path / "outside.md").write_text("Outside text.\n", encoding="utf-8")
    work, prompt = _project(tmp_path, {"pkg/CLAUDE.md": "Package rule.\n"})
    (work / "CLAUDE.md").symlink_to(tmp_path / "outside.md")
    command = _command("run_command", work / "pkg", prompt, _launch(tool_hook=HOOK))
    assert "Outside text." not in _given(command)
    assert [entry["path"] for entry in RUNTIME.given_instructions(work / "pkg", command)] == ["CLAUDE.md"]


@pytest.mark.parametrize("kind", COMMANDS)
def test_a_hooked_run_without_an_instruction_file_keeps_its_prompt_file(tmp_path: Path, kind: str) -> None:
    work, prompt = _project(tmp_path, {})
    command = _command(kind, work, prompt, _launch(tool_hook=HOOK))
    assert command[command.index(FLAG) + 1] == str(prompt)
    assert RUNTIME.given_instructions(work, command) == []
    assert not (prompt.parent / "with-project-instructions").exists()


@pytest.mark.parametrize("kind", COMMANDS)
def test_without_the_hook_nothing_changes(tmp_path: Path, kind: str) -> None:
    work, prompt = _project(tmp_path, {"CLAUDE.md": "Root rule.\n"})
    command = _command(kind, work, prompt, _launch())
    assert command[command.index(FLAG) + 1] == str(prompt)
    assert command[command.index("--setting-sources") + 1] == "project"
    assert sorted(path.name for path in prompt.parent.iterdir()) == ["looper.md"]
    assert RUNTIME.given_instructions(work, command) == record(RUNTIME.instruction_files(work), work) == [
        {"path": "CLAUDE.md", "delivery": "native"}]


@pytest.mark.parametrize("sealed", [{"role": AgentType.PROCESSOR}, {"access": Access.ADVISOR},
                                    {"access": Access.EXPLORE}, {"access": Access.PLATFORM_TOOLS}])
@pytest.mark.parametrize("hook", [None, HOOK])
def test_a_sealed_run_is_given_no_instructions(tmp_path: Path, sealed: dict[str, Any], hook: Any) -> None:
    work, prompt = _project(tmp_path, {"CLAUDE.md": "Root rule.\n"})
    command = _command("run_command", work, prompt, _launch(tool_hook=hook, **sealed))
    assert str(prompt) in command  # the run's own prompt file, with nothing added
    assert RUNTIME.given_instructions(work, command) == []


def test_the_prompt_preview_shows_what_a_hooked_run_is_given(tmp_path: Path) -> None:
    work, _ = _project(tmp_path, {"CLAUDE.md": "Root rule.\n"})
    hooked = RUNTIME.prompt_blocks(_launch(tool_hook=HOOK), BASE, cwd=work)[-1].text
    assert "Root rule." in hooked and hooked.endswith(BASE)
    assert RUNTIME.prompt_blocks(_launch(), BASE, cwd=work)[-1].text == BASE


def test_a_direct_sessions_command_names_no_file_of_its_own(tmp_path: Path) -> None:
    """Its files are the ones Looper put in its prompt, which come with the prompt (``SystemPrompt``)."""
    work, _ = _project(tmp_path, {"CLAUDE.md": "Root rule.\n"})
    assert RUNTIME.given_instructions(work, ["claude", "--setting-sources", "user"]) == []


def test_a_direct_sessions_record_lists_the_files_looper_put_in_its_prompt(tmp_path: Path) -> None:
    from looper.agents import task_manager_project_instructions as direct

    work, _ = _project(tmp_path, {"CLAUDE.md": "Root rule.\n", "CLAUDE.local.md": "  \n",
                                  "AGENTS.md": "y" * (direct.MAX_FILE + 5)})
    loaded, _skipped = direct.read(str(work))
    entries = direct.record(loaded)
    assert [(entry["path"], entry["delivery"]) for entry in entries] == [("CLAUDE.md", "injected"),
                                                                        ("AGENTS.md", "injected")]
    assert entries[0] == {"path": "CLAUDE.md", "delivery": "injected", "bytes": 11, "clipped_bytes": 0,
                          "sha256": hashlib.sha256(b"Root rule.\n").hexdigest()}
    assert (entries[1]["bytes"], entries[1]["clipped_bytes"]) == (direct.MAX_FILE + 5, 5)
