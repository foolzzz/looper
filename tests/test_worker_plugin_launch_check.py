"""The Worker's launch-time re-check of an Agent Profile that loads DSH plugins (``WorkerPool._prepare``).

Saving refuses most bad combinations, but old data, imports and settings read at launch can still reach a Worker
launch, so the launch repeats the checks: switch, agent room, sdk entry, runtime and role. These tests drive the real
launch path (``WorkerPool._dispatch``) and assert that the run is refused before the launch object is built.
Each test names the mutation that turns it red: removing the ``plugins_checked`` call before the fallback loop in
``_prepare`` (the first four tests), or the one inside the loop (the fallback tests).
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest

from looper.agents import dsh_plugin_switch
from looper.agents.engine_options import EngineOptions
from looper.agents.message import MessageType
from looper.agents.profile_registry import RuntimeSpec
from looper.agents.runtimes import dsh_sdk_launch
from looper.agents.tiers import worker
from tests.runtime_model_helpers import builtin_launch
from tests.test_worker_run_handles import _events, _item, _pool
from tests.run_handle_support import ScriptedRun

ENTRY = {"id": "ro", "name": "@synthetic/ro", "version": "1.0.0", "fingerprint": "a" * 64, "config": {}}


class Reached(Exception):
    """Raised by the stand-in launch: the run got past every check."""


def plugin_settings(*, name="plugin-profile", profile_id="plug", runtime_type="dsh", fallback=None, options=None):
    base = builtin_launch().settings
    options = EngineOptions.parse({"dsh_plugins": [ENTRY]}) if options is None else options
    profile = replace(base.profile, id=profile_id, name=name, engine_options=options,
                      runtime=RuntimeSpec("rt-" + runtime_type, runtime_type, runtime_type),
                      fallback_profile_id=fallback, agent_teams=False)
    return replace(base, profile=profile)


@pytest.fixture
def stand_ins(monkeypatch):
    """Switch on, sdk entry on, project room off: the state in which a plugin Worker may launch."""
    state = {"switch": True, "entry": True, "room": "off"}
    monkeypatch.setattr(dsh_plugin_switch, "enabled", AsyncMock(side_effect=lambda: state["switch"]))
    monkeypatch.setattr(dsh_sdk_launch, "sdk_entry_enabled", lambda: state["entry"])
    monkeypatch.setattr(worker.db_projects, "get_task_project",
                        AsyncMock(side_effect=lambda task_id: {"id": "p1", "agent_room": state["room"]}))
    launch = Mock(side_effect=Reached("the launch was built"))
    monkeypatch.setattr(worker, "Launch", launch)
    state["launch"] = launch
    return state


async def _run(pool, results, tmp_path, *, review=False):
    item = _item(tmp_path)
    if review:
        item = replace(item, message_type=MessageType.VERIFY_REQUEST)
        pool._bus.subscribe_topic(MessageType.VERIFY_RESULT, results.append)
    await pool._dispatch(item)
    try:
        await pool._tasks["w1"]
    except Reached:
        pass
    return results


def _scenario(tmp_path, monkeypatch, agent_db, settings, *, review=False, fallback=None):
    async def scenario():
        async with _pool(tmp_path, monkeypatch, ScriptedRun(_events())) as (pool, _, results):
            monkeypatch.setattr(worker, "load_agent_settings", AsyncMock(return_value=settings))
            if fallback is not None:
                monkeypatch.setattr(worker, "fallback_settings", fallback)
            await _run(pool, results, tmp_path, review=review)
            return list(results)

    return asyncio.run(asyncio.wait_for(scenario(), 10))


def test_a_plugin_profile_that_passes_every_check_reaches_the_launch(tmp_path, monkeypatch, agent_db, stand_ins):
    """Positive control: the refusals below are the checks, not a launch that fails for another reason."""
    _scenario(tmp_path, monkeypatch, agent_db, plugin_settings())
    stand_ins["launch"].assert_called_once()


@pytest.mark.parametrize("change, expected", [
    ({"switch": False}, "off: an operator turns them on"),
    ({"room": "on"}, "this task has it on"),
    ({"entry": False}, "entry is not enabled"),
])
def test_a_worker_launch_refuses_a_plugin_profile_when_the_switch_is_off_the_room_is_on_or_the_entry_is_missing(
        tmp_path, monkeypatch, agent_db, stand_ins, change, expected):
    stand_ins.update(change)
    results = _scenario(tmp_path, monkeypatch, agent_db, plugin_settings())
    assert results and results[0].payload["status"] == "failed" and expected in results[0].payload["error"]
    stand_ins["launch"].assert_not_called()


def test_a_worker_launch_refuses_a_plugin_profile_whose_runtime_takes_no_plugins(
        tmp_path, monkeypatch, agent_db, stand_ins):
    results = _scenario(tmp_path, monkeypatch, agent_db, plugin_settings(runtime_type="claude-code"))
    assert results and "only by the DSH runtime" in results[0].payload["error"]
    stand_ins["launch"].assert_not_called()


def test_a_worker_launch_refuses_a_profile_whose_stored_options_cannot_be_read(
        tmp_path, monkeypatch, agent_db, stand_ins):
    broken = EngineOptions.stored('{"dsh_plugins": "not a list"}')
    results = _scenario(tmp_path, monkeypatch, agent_db, plugin_settings(options=broken))
    assert results and "cannot be read" in results[0].payload["error"]
    stand_ins["launch"].assert_not_called()


def test_a_reviewer_launch_refuses_a_plugin_profile_bound_to_its_role(tmp_path, monkeypatch, agent_db, stand_ins):
    results = _scenario(tmp_path, monkeypatch, agent_db, plugin_settings(), review=True)
    assert results and results[0].payload["passed"] is False
    assert "only a Worker may run" in " ".join(results[0].payload["findings"])
    stand_ins["launch"].assert_not_called()


def _failed(profile_id="dev", fallback="plug"):
    """A profile whose own load failed and names ``fallback``."""
    base = builtin_launch().settings
    return replace(base, profile=replace(base.profile, id=profile_id, fallback_profile_id=fallback),
                   profile_error="profile unavailable")


@pytest.mark.parametrize("change, expected", [
    ({"switch": False}, "off: an operator turns them on"),
    ({"room": "on"}, "this task has it on"),
    ({"entry": False}, "entry is not enabled"),
])
def test_a_fallback_to_a_plugin_profile_is_checked_like_the_profile_it_replaces(
        tmp_path, monkeypatch, agent_db, stand_ins, change, expected):
    stand_ins.update(change)
    results = _scenario(tmp_path, monkeypatch, agent_db, _failed(),
                        fallback=AsyncMock(return_value=plugin_settings()))
    assert results and results[0].payload["status"] == "failed" and expected in results[0].payload["error"]
    stand_ins["launch"].assert_not_called()


def test_a_fallback_to_a_plugin_profile_that_passes_the_checks_launches_it(tmp_path, monkeypatch, agent_db, stand_ins):
    """Control for the fallback tests: the same fallback launches when the checks pass."""
    _scenario(tmp_path, monkeypatch, agent_db, _failed(), fallback=AsyncMock(return_value=plugin_settings()))
    stand_ins["launch"].assert_called_once()


def test_a_refused_fallback_moves_on_to_the_next_fallback_and_checks_that_one_too(
        tmp_path, monkeypatch, agent_db, stand_ins):
    stand_ins["room"] = "on"
    second = plugin_settings(name="second", profile_id="plug2")
    first = plugin_settings(name="first", profile_id="plug", fallback="plug2")
    answers = iter([first, second])
    results = _scenario(tmp_path, monkeypatch, agent_db, _failed(),
                        fallback=AsyncMock(side_effect=lambda *a, **k: next(answers)))
    assert results and "'second'" in results[0].payload["error"]
    stand_ins["launch"].assert_not_called()
