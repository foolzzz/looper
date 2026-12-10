"""A research task's access (``agents.research``, ``Access.RESEARCH``): what each role of one may do, and what each
runtime then starts. Ordinary tasks are untouched: their command lines are frozen in ``test_launch_access.py``."""
from __future__ import annotations

import json
import stat
import tomllib
from dataclasses import replace

import pytest

from looper.agents import research
from looper.agents.agent_settings import Access, AgentType, Launch
from looper.agents.library import AgentLibrary, ItemKind, LoadedItem
from looper.agents.project_execution import ProjectExecution
from looper.agents.runtimes import Capability, Launcher, RuntimeUnsupported
from tests.runtime_model_helpers import builtin_launch
from tests.test_explorer_launch import flag, launch_for

MARKER = research.marker(source_kind="intent", source_id="I-0001", budget_usd=3, created_via="test")
ORDINARY = {"id": "t1", "research": None}
RESEARCH = {"id": "t2", "research": MARKER}


def _research_launch(kind: str = "claude-code", **fields):
    launch = builtin_launch() if kind == "claude-code" else launch_for(kind)
    return replace(launch, role=AgentType.PLANNER, access=Access.RESEARCH, use_id="planner", **fields)


# --- The one function that decides ---


@pytest.mark.parametrize("role,expected", [
    (AgentType.PLANNER, Access.RESEARCH),
    (AgentType.TASK_MANAGER, Access.RESEARCH),
    (AgentType.WORKER, Access.EXPLORE),
    (AgentType.REVIEWER, Access.EXPLORE),
    (AgentType.EXPLORER, Access.EXPLORE),
    (AgentType.MEMORY_RETRO, Access.EXPLORE),
    (None, Access.EXPLORE),
])
def test_every_role_of_a_research_task_is_lowered(role, expected):
    assert research.task_access(RESEARCH, role) is expected


@pytest.mark.parametrize("task", [None, ORDINARY, {"id": "t"}])
def test_an_ordinary_task_keeps_its_launch_access(task):
    assert all(research.task_access(task, role) is None for role in AgentType)


def test_the_marker_takes_a_source_and_a_cap_only():
    assert MARKER == {"source": {"kind": "intent", "id": "I-0001"}, "budget_usd": 3.0, "created_via": "test"}
    for kwargs in ({"source_kind": "chat"}, {"source_id": ""}, {"budget_usd": 0}, {"budget_usd": 21}):
        with pytest.raises(ValueError):
            research.marker(**{"source_kind": "intent", "source_id": "I-1", "budget_usd": 1, "created_via": "x",
                               **kwargs})


# --- What a research Planner starts with ---


def test_a_research_planner_is_read_only_without_web():
    launch = _research_launch()
    assert launch.read_only and launch.no_web and not launch.explore
    assert not launch.agent_teams and not launch.runtime.web_tools(launch)


def test_a_research_planner_command_has_no_web_tool_and_no_shell(tmp_path):
    launch = _research_launch()
    prompt = tmp_path / "prompt.md"
    prompt.write_text("Research")
    args = launch.runtime.run_command("claude", cwd=tmp_path, prompt_file=prompt, launch=launch)
    denied = flag(args, "--disallowedTools").split(",")
    allowed = flag(args, "--allowedTools").split(",")
    assert {"Bash", "Edit", "Write", "WebFetch", "WebSearch"} <= set(denied)
    assert "WebFetch" not in allowed and "WebSearch" not in allowed
    assert "--dangerously-skip-permissions" not in args and "--strict-mcp-config" in args


def test_an_ordinary_planner_keeps_its_web_tools(tmp_path):
    launch = replace(builtin_launch(), role=AgentType.PLANNER, use_id="planner")
    prompt = tmp_path / "prompt.md"
    prompt.write_text("Plan")
    args = launch.runtime.run_command("claude", cwd=tmp_path, prompt_file=prompt, launch=launch)
    assert "WebFetch" in flag(args, "--allowedTools").split(",")
    assert "WebFetch" not in flag(args, "--disallowedTools").split(",")


def _item(kind: ItemKind, name: str) -> LoadedItem:
    return LoadedItem(kind, name, "0" * 64, plugin="", scope="builtin")


def test_a_research_launch_takes_looper_s_own_server_only(tmp_path):
    own = AgentLibrary(items=(_item(ItemKind.MCP, "looper"),), mcp_config=str(tmp_path / "mcp.json"))
    assert _research_launch(library=own).library == own
    for library in (AgentLibrary(items=(_item(ItemKind.MCP, "other"),)),
                    AgentLibrary(items=(_item(ItemKind.MCP, "looper"), _item(ItemKind.SKILL, "s"))),
                    AgentLibrary(plugin_dirs=("p",))):
        with pytest.raises(RuntimeUnsupported, match="Looper's own server only"):
            _research_launch(library=library)


@pytest.mark.parametrize("kind,capabilities", [
    ("agy", None), ("cursor-agent", None), ("api", None), ("omp", frozenset({Capability.RUN})),
])
def test_a_runtime_that_only_checks_afterwards_refuses_a_research_planner(kind, capabilities):
    from looper.agents.profile_registry import RuntimeSpec
    from looper.agents.runtimes import adapter

    base = launch_for("codex")
    spec = RuntimeSpec("runtime", kind, kind, launcher=Launcher.NATIVE,
                       capabilities=adapter(kind).capabilities if capabilities is None else capabilities)
    with pytest.raises(RuntimeUnsupported, match="research"):
        Launch(replace(base.settings, profile=replace(base.settings.profile, runtime=spec)),
               role=AgentType.PLANNER, access=Access.RESEARCH, use_id="planner")


def test_a_worker_of_a_research_task_has_local_reading_only(tmp_path):
    config = tmp_path / "mcp.json"
    config.write_text(json.dumps({"mcpServers": {"external": {"command": "never-start"}}}))
    launch = Launch(builtin_launch().settings, AgentLibrary(plugin_dirs=("p",), mcp_config=str(config)),
                    role=AgentType.WORKER, use_id="worker",
                    access=research.task_access(RESEARCH, AgentType.WORKER))
    assert launch.explore and launch.library == AgentLibrary()
    assert flag(launch.args(), "--tools") == "Read,Glob,Grep"


# --- The other runtimes ---


@pytest.mark.parametrize("kind", ["codex", "coco"])
def test_codex_style_research_planner_has_a_read_only_sandbox_without_web(kind, tmp_path):
    from looper.agents.runtimes.codex import CODEX, config_toml
    from looper.agents.runtimes.coco import COCO

    launch = _research_launch(kind)
    args = launch.args()
    assert 'sandbox_mode="read-only"' in args and 'web_search="disabled"' in args
    config = tomllib.loads(config_toml(launch, shell_home=tmp_path / "shell", home=COCO if kind == "coco" else CODEX))
    assert config["web_search"] == "disabled"


def test_grok_research_planner_has_reading_tools_and_no_web_search():
    launch = _research_launch("grok")
    args = launch.args()
    assert "--disable-web-search" in args and flag(args, "--tools") == "read_file,grep,list_dir"
    assert not launch.runtime.web_tools(launch)


def test_dsh_research_planner_has_no_web_fetch_or_search(tmp_path):
    from looper.agents.runtimes.dsh import _launch_patch

    launch = _research_launch("dsh")
    config = {item["id"]: item for item in _launch_patch(launch, tmp_path)}
    assert config["tool-web"]["config"]["fetch"] is False and config["tool-web"]["config"]["search"] is False


# --- What the project's settings no longer give it ---


def test_a_research_task_has_no_room_vault_advisor_explorers_or_commands():
    row = {"agent_room": "on", "vault": "on", "advisor": "on", "subagents": "on", "distill_lessons": "write",
           "planner_roles": "on", "wait_commands": "on", "acceptance_checks": "local",
           "step_workspaces": "worktree", "workspace_links": ["vendor"]}
    plain = ProjectExecution.from_row(row)
    assert plain.room_on and plain.vault_on and plain.advisor_on and plain.subagents_on and plain.lessons_on
    assert plain.roles_on and plain.wait_commands_on and plain.isolate_steps and plain.link_paths == ("vendor",)
    for lowered in (ProjectExecution.from_row({**row, "task_research": MARKER}),
                    ProjectExecution.for_task(row, RESEARCH), plain.researched()):
        assert not (lowered.room_on or lowered.vault_on or lowered.advisor_on or lowered.subagents_on
                    or lowered.lessons_on or lowered.roles_on or lowered.wait_commands_on or lowered.notes_on)
        assert lowered.acceptance_checks.value == "off"
        assert not lowered.isolate_steps and lowered.link_paths == ()
    assert ProjectExecution.for_task(row, ORDINARY) == plain


# --- The result is a file Looper writes ---


def test_the_result_is_written_owner_only(tmp_path):
    path = research.write_result(tmp_path, "t2", "## Delivered\nx")
    assert path == tmp_path / "research" / "t2.md" and path.read_text() == "## Delivered\nx"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    research.write_result(tmp_path, "t2", "again")
    assert path.read_text() == "again"
