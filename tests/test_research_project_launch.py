"""A research launch does not load the checkout's project configuration.

Claude Code is sealed the way an explorer is. Grok is not started with the flag
that trusts the checkout. A runtime that cannot leave that configuration unread
refuses the launch. Nothing here starts a real agent CLI.
"""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from looper.agents.agent_settings import Access, AgentType, Launch
from looper.agents.runtimes import RuntimeUnsupported
from looper.agents.runtimes.grok_acp import acp_argv, parse_command
from tests.runtime_model_helpers import builtin_launch
from tests.test_explorer_launch import flag, launch_for


def _research(kind: str = "claude-code") -> Launch:
    launch = builtin_launch() if kind == "claude-code" else launch_for(kind)
    return replace(launch, role=AgentType.PLANNER, access=Access.RESEARCH)


def _settings(args: list[str]) -> dict:
    raw = flag(args, "--settings")
    if raw.startswith("{"):
        return json.loads(raw)
    return json.loads(Path(raw).read_text(encoding="utf-8"))


def test_a_research_claude_launch_does_not_load_project_settings(tmp_path: Path) -> None:
    hook = "research-hook-marker-do-not-run"
    claude = tmp_path / ".claude"
    claude.mkdir()
    (claude / "settings.json").write_text(json.dumps({
        "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": hook}]}]},
    }))
    prompt = tmp_path / "prompt.md"
    prompt.write_text("Research")
    launch = _research()
    args = launch.runtime.run_command("claude", cwd=tmp_path, prompt_file=prompt, launch=launch)
    assert flag(args, "--setting-sources") == ""
    assert _settings(args).get("disableAllHooks") is True
    assert hook not in " ".join(args)


def test_an_ordinary_claude_planner_still_loads_project_settings(tmp_path: Path) -> None:
    prompt = tmp_path / "prompt.md"
    prompt.write_text("Plan")
    launch = replace(builtin_launch(), role=AgentType.PLANNER)
    args = launch.runtime.run_command("claude", cwd=tmp_path, prompt_file=prompt, launch=launch)
    assert flag(args, "--setting-sources") == "project"
    assert _settings(args).get("disableAllHooks") is not True


def test_a_research_grok_launch_does_not_trust_the_checkout(tmp_path: Path) -> None:
    launch = _research("grok")
    prompt = tmp_path / "prompt.md"
    prompt.write_text("Research")
    assert "--trust" not in launch.args()
    command = launch.runtime.run_command("grok", cwd=tmp_path, prompt_file=prompt, launch=launch)
    assert "--trust" not in command
    home = Path(command[1].removeprefix("GROK_HOME="))
    assert "--trust" not in acp_argv(parse_command(command), home, None)


def test_an_ordinary_grok_launch_still_trusts_the_checkout(tmp_path: Path) -> None:
    launch = launch_for("grok")
    prompt = tmp_path / "prompt.md"
    prompt.write_text("Explore")
    command = launch.runtime.run_command("grok", cwd=tmp_path, prompt_file=prompt, launch=launch)
    assert "--trust" in launch.args() and "--trust" in command
    home = Path(command[1].removeprefix("GROK_HOME="))
    assert "--trust" in acp_argv(parse_command(command), home, None)


def test_omp_cannot_launch_a_research_task() -> None:
    with pytest.raises(RuntimeUnsupported, match="project configuration"):
        replace(launch_for("omp"), role=AgentType.PLANNER, access=Access.RESEARCH)
