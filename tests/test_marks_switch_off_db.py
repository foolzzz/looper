"""The server-side marking is not behind ``manager.create_and_start.enabled``: with the switch off, a stored prompt
text keeps its marks, a running task's next Planner turn and Worker run take them, and a Manager session counts what
went into its own prompt. Each piece is also tested with the switch on (``test_prompt_marks_at_use_db``,
``test_task_provenance_db``); these run the same checks with it off, so putting one piece behind the switch turns
one of them red.

Runs only when LOOPER_TEST_DATABASE_URL points at a disposable database.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import chat_settings
from looper.agents.ops.service import ManagerOps, Platform
from tests import test_prompt_marks_at_use_db as at_use
from tests.db_support import DSN, run_db
from tests.manager_budget_support import manager as resident_manager
from tests.test_ops_tasks_db import _PLAIN_CREATE, _in_turn, _manager_ops, _project
from tests.test_task_provenance_db import PLACES, TEXT, _marks, _own_profile, _prepare, _written_by_model

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")


@pytest.fixture(autouse=True)
def _switch_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(chat_settings, "_create_and_start_enabled", False)


# --- The merge where a text is used ---


@pytest.mark.parametrize("place", at_use.PLACES_AFTER_START)
def test_with_the_switch_off_a_running_tasks_next_planner_turn_takes_a_later_edits_marks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, place: str,
) -> None:
    at_use.test_a_running_tasks_next_planner_turn_takes_a_later_edits_marks(monkeypatch, tmp_path, place)


@pytest.mark.parametrize("place", at_use.PLACES_AFTER_START)
def test_with_the_switch_off_a_running_tasks_next_worker_run_takes_a_later_edits_marks_and_is_checked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, place: str,
) -> None:
    at_use.test_a_running_tasks_next_worker_run_takes_a_later_edits_marks_and_is_checked(monkeypatch, tmp_path, place)


# --- The marks stored with a prompt text ---


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("read", [True, False], ids=["written-after-a-read", "written-clean"])
def test_with_the_switch_off_a_prompt_text_keeps_the_marks_of_what_its_writer_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, place: str, read: bool,
) -> None:
    async def test(pool: Any) -> None:
        await _project(pool)
        await _prepare(place)
        manager, ops, _ = _manager_ops(tmp_path)
        await _written_by_model(manager, ops, place, TEXT, read=read, message_id="m-write")
        manager._session_now().session_id = "sess-m-later"
        _, (later,) = await _in_turn(ops, ("looper_task_create", _PLAIN_CREATE), message_id="m-later")
        assert later["status"] == "ok", later
        assert await _marks(pool, later["result"]["task_id"]) == (("chat_content",) if read else ())

    run_db(test, monkeypatch)


# --- The Manager's own session ---


@pytest.mark.parametrize("read", [True, False], ids=["written-after-a-read", "written-clean"])
def test_with_the_switch_off_a_manager_session_takes_what_went_into_its_own_prompt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, read: bool,
) -> None:
    from looper.agents import agent_settings

    async def test(pool: Any) -> None:
        await _project(pool)
        await agent_settings.update_role("manager", {"profile_id": await _own_profile("synthetic-manager")})
        writer, ops, _ = _manager_ops(tmp_path)
        await _written_by_model_profile(writer, ops, read)
        async with resident_manager(pool, tmp_path, monkeypatch, context=100) as chat:
            chat.manager.ops = ManagerOps(Platform(
                bus=chat.bus, task_router=SimpleNamespace(has_planner=lambda task_id: False), manager=chat.manager),
                url="http://127.0.0.1:9", token="tok")
            monkeypatch.setattr(chat.manager.ops, "tools_problem", AsyncMock(return_value=None))
            assert await chat.ask() == ["answer"]
            from looper.db import agent_sessions

            session = chat.manager._session_now().session_id
            assert tuple(sorted(await agent_sessions.untrusted_reads("manager", session))) == (
                ("chat_content",) if read else ())
            _, (later,) = await _in_turn(chat.manager.ops, ("looper_task_create", _PLAIN_CREATE), message_id="m-later")
            assert await _marks(pool, later["result"]["task_id"]) == (("chat_content",) if read else ())

    run_db(test, monkeypatch, timeout=60)


async def _written_by_model_profile(manager: Any, ops: Any, read: bool) -> None:
    manager._session_now().session_id = "sess-writer"
    if read:
        ops.note_input(None, "chat_content")
        await ops.keep_untrusted()
    call = ("looper_agent_profiles", {"action": "update", "profile": "synthetic-manager", "custom_prompt": TEXT})
    _, (written,) = await _in_turn(ops, call, message_id="m-write")
    if written["status"] == "needs_confirmation":
        from tests.test_task_provenance_db import _press

        pending = next(iter(ops._pending.values()))
        await ops._run_confirmed(pending, _press(pending))
    else:
        assert written["status"] == "ok", written

