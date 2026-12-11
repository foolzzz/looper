"""Every launch of an agent of a research task is lowered by ``research.task_access`` (the Planner, the Worker, the
Reviewer, and the runner-hosted task Manager), or does not start. The tests drive the real launch paths and read the
access the launch is built with; the mutation that turns each red is building that launch without its ``access``
argument."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest

from looper.agents import research
from looper.agents.agent_settings import Access, AgentSettings
from looper.agents.library import AgentLibrary
from looper.agents.message import MessageType
from looper.agents.profile_registry import RuntimeSpec, builtin_resolved_profile
from looper.agents.runtimes import Capability, Launcher
from looper.agents.tiers import planner as planner_module, worker
from tests.run_handle_support import ScriptedRun
from tests.runtime_model_helpers import builtin_launch
from tests.test_worker_run_handles import _events, _item, _pool

MARKER = research.marker(source_kind="intent", source_id="I-0001", budget_usd=3, created_via="test")
RESEARCH_TASK = {"id": "r1", "research": MARKER}
ORDINARY_TASK = {"id": "r1", "research": None}


def check_only_settings() -> AgentSettings:
    """A profile on a runtime that can only check afterwards that a read-only run changed nothing."""
    profile = builtin_resolved_profile()
    spec = RuntimeSpec("rt-omp", "omp", "omp", launcher=Launcher.NATIVE, capabilities=frozenset({Capability.RUN}))
    return AgentSettings(profile=replace(profile, runtime=spec, agent_teams=False))


# --- The Planner ---


class Reached(Exception):
    """Raised by the stand-in that ends a launch path once the launch is built."""


def _planner(monkeypatch, tmp_path, task, settings=None):
    """Run one Planner turn up to its launch; the launch it was built with and the installed-items stand-in."""
    async def run():
        agent = planner_module.PlannerAgent(task_id="r1", runtime_root=tmp_path)
        agent._plan = planner_module.TaskPlan("plan", "goal", "Inspect", str(tmp_path))
        monkeypatch.setattr(planner_module.db_tasks, "get_task", AsyncMock(return_value=task))
        monkeypatch.setattr(planner_module.db_tasks, "others_active_in", AsyncMock(return_value=True))
        monkeypatch.setattr(agent, "_load_agent_settings",
                            AsyncMock(return_value=settings or AgentSettings(profile=builtin_resolved_profile())))
        installed = AsyncMock(return_value=AgentLibrary(plugin_dirs=("an-installed-plugin",)))
        monkeypatch.setattr(agent, "_load_installed", installed)
        attached = []

        async def attach(launch, **kwargs):
            attached.append(launch)
            raise Reached

        monkeypatch.setattr(planner_module.llmrec, "attach", attach)
        try:
            await agent._turn("Inspect")
        except Reached:
            return attached[0], installed
        raise AssertionError("the launch was not reached")

    return asyncio.run(run())


def test_the_planner_of_a_research_task_launches_with_research_access_and_no_installed_item(
        agent_db, monkeypatch, tmp_path):
    launch, installed = _planner(monkeypatch, tmp_path, RESEARCH_TASK)
    assert launch.access_level is Access.RESEARCH and launch.no_web and launch.read_only
    assert launch.library == AgentLibrary()
    installed.assert_not_called()


def test_the_planner_of_an_ordinary_task_is_as_before(agent_db, monkeypatch, tmp_path):
    """Positive control: the research tests above are about the marker, not about this launch path failing."""
    launch, installed = _planner(monkeypatch, tmp_path, ORDINARY_TASK)
    assert launch.access_level is Access.READ_ONLY and not launch.no_web
    assert launch.library.plugin_dirs == ("an-installed-plugin",)
    installed.assert_called_once()


def test_a_research_planner_does_not_start_on_a_runtime_that_only_checks(agent_db, monkeypatch, tmp_path):
    async def run():
        agent = planner_module.PlannerAgent(task_id="r1", runtime_root=tmp_path)
        agent._plan = planner_module.TaskPlan("plan", "goal", "Inspect", str(tmp_path))
        monkeypatch.setattr(planner_module.db_tasks, "get_task", AsyncMock(return_value=RESEARCH_TASK))
        monkeypatch.setattr(planner_module.db_tasks, "others_active_in", AsyncMock(return_value=True))
        monkeypatch.setattr(agent, "_load_agent_settings", AsyncMock(return_value=check_only_settings()))
        with pytest.raises(planner_module.PlannerTurnError, match="research task's Planner"):
            await agent._turn("Inspect")

    asyncio.run(run())


# --- The Worker and the Reviewer ---


@pytest.fixture
def stand_in_launch(monkeypatch):
    """Stands in for ``Launch``: the first call (the access check) builds a real launch, the second ends the run, so
    both launch points of a run are recorded."""
    real = worker.Launch

    def build(*args, **kwargs):
        if launch.call_count == 1:
            return real(*args, **kwargs)
        raise Reached("the launch was built")

    launch = Mock(side_effect=build)
    monkeypatch.setattr(worker, "Launch", launch)
    return launch


def _run_worker(tmp_path, monkeypatch, task, *, review=False, settings=None):
    async def scenario():
        async with _pool(tmp_path, monkeypatch, ScriptedRun(_events())) as (pool, _, results):
            monkeypatch.setattr(research.db_tasks, "get_task", AsyncMock(return_value=task))
            if settings is not None:
                monkeypatch.setattr(worker, "load_agent_settings", AsyncMock(return_value=settings))
            item = _item(tmp_path)
            if review:
                item = replace(item, message_type=MessageType.VERIFY_REQUEST)
                pool._bus.subscribe_topic(MessageType.VERIFY_RESULT, results.append)
            await pool._dispatch(item)
            try:
                await pool._tasks["w1"]
            except Reached:
                pass
            return list(results)

    return asyncio.run(asyncio.wait_for(scenario(), 10))


@pytest.mark.parametrize("review", [False, True], ids=["worker", "reviewer"])
def test_the_run_of_a_research_task_launches_with_local_reading_only(
        tmp_path, monkeypatch, agent_db, stand_in_launch, review):
    _run_worker(tmp_path, monkeypatch, RESEARCH_TASK, review=review)
    assert len(stand_in_launch.call_args_list) == 2 and all(
        call.kwargs["access"] is Access.EXPLORE for call in stand_in_launch.call_args_list)


@pytest.mark.parametrize("review", [False, True], ids=["worker", "reviewer"])
def test_the_run_of_an_ordinary_task_keeps_its_role_access(tmp_path, monkeypatch, agent_db, stand_in_launch, review):
    _run_worker(tmp_path, monkeypatch, ORDINARY_TASK, review=review)
    assert stand_in_launch.call_args_list and all(
        call.kwargs["access"] is None for call in stand_in_launch.call_args_list)


@pytest.mark.parametrize("review", [False, True], ids=["worker", "reviewer"])
def test_a_research_run_does_not_start_on_a_runtime_that_only_checks(tmp_path, monkeypatch, agent_db, review):
    results = _run_worker(tmp_path, monkeypatch, RESEARCH_TASK, review=review, settings=check_only_settings())
    assert results
    payload = results[0].payload
    text = " ".join(payload.get("findings") or []) if review else payload["error"]
    assert "research task" in text and (payload.get("passed") is False if review else payload["status"] == "failed")


# --- The runner-hosted task Manager ---


def _hosted_manager(monkeypatch, task):
    """The launch ``_configure_hosted`` builds. The token is already issued, so no server is required."""
    from types import SimpleNamespace

    from looper.agents.tiers import task_manager as task_manager_module
    from tests.runtime_model_helpers import builtin_launch

    async def get_task(_task_id):
        return task

    monkeypatch.setattr(task_manager_module.tasks, "get_task", get_task)
    agent = task_manager_module.TaskManagerAgent.__new__(task_manager_module.TaskManagerAgent)
    agent.pool = SimpleNamespace(ops=object())
    agent.task_id = "r1"
    agent.token = "tok"
    agent.mcp_fingerprints = {}
    return asyncio.run(agent._configure_hosted(builtin_launch().settings, False))


def test_a_hosted_research_task_manager_launches_without_web(monkeypatch):
    """A runner-hosted session is a second launch. Research access is what takes the web off it."""
    launch = _hosted_manager(monkeypatch, RESEARCH_TASK)
    assert launch.access_level is Access.RESEARCH and launch.no_web and launch.read_only


def test_a_hosted_ordinary_task_manager_keeps_web_on_the_read_only_session(monkeypatch):
    """Positive control: an ordinary orchestrated session stays read-only and keeps its web tools."""
    launch = _hosted_manager(monkeypatch, ORDINARY_TASK)
    assert launch.access_level is Access.READ_ONLY and launch.read_only and not launch.no_web
