"""The processor's runs and the leads check on a DSH profile, through the real ``processor.run`` path, on a real
PostgreSQL: a DSH stand-in is started as the one-shot tool-less CLI launch.

Every processor use (a subscription's text, extraction, intent recognition, leads backfill) and the leads check
share one launch; what differs is the reply their code parses. A run that fails, answers nothing or answers
something unreadable behaves as it does on the current runtime: a failed run keeps its window, an empty reply is a
success whose parser decides. Runs only when LOOPER_TEST_DATABASE_URL points at a disposable database.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest

from tests.db_support import DSN, run_db
from tests.test_dsh_outbound_check_db import _dsh_settings, _seen
from tests.test_outbound_db import _setup

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

BATCH = "[10:02]《ops-room》 alice: the canary deploy failed twice"
QUIET = "SKIP"
FOUND = json.dumps({"kind": "leads", "items": []})


async def _run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str = "answer", reply: str = "ok", *,
               role: str = "processor", timeout_s: float = 20, budget_usd: float = 0.5, contract: str | None = None,
               settings: Any = None) -> Any:
    from looper.agents import processor
    from looper.agents.agent_settings import AgentType

    settings = settings if settings is not None else _dsh_settings(tmp_path, mode, reply)

    async def load(role: Any, *args: Any, **kwargs: Any) -> Any:
        return settings

    monkeypatch.setattr(processor, "load_agent_settings", load)
    return await processor.run(
        owner="sched-1", instructions="Report incidents.", input_text=BATCH,
        input_ref={"from_seq": 3, "to_seq": 9, "render": "lines_v1"}, quiet_word=QUIET, budget_usd=budget_usd,
        timeout_s=timeout_s, runtime_root=tmp_path / "rt", contract=contract, role=AgentType(role))


ROLES = ["processor", "leads_check"]


@pytest.mark.parametrize("role", ROLES)
def test_a_dsh_reply_is_the_runs_reply_for_both_roles(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                                      role: str) -> None:
    async def test(pool: Any) -> None:
        done = await _run(tmp_path, monkeypatch, reply=FOUND, role=role, contract="Reply with one JSON object.")
        assert done.failure is None and done.reply == FOUND and done.record_id is not None
        assert done.cost_usd is not None and done.profile is not None
        [seen] = _seen(tmp_path)
        # One tool-less launch: its patch (read by the stand-in when it started) switches off the tool plugins, which
        # a launch with tools does not.
        from looper.agents.runtimes import dsh

        disabled = {row["id"] for row in seen["patch"] if row.get("disabled")}
        assert set(dsh.NO_TOOLS_DISABLED) <= disabled and "processor" in seen["cwd"]

    run_db(test, monkeypatch, setup=_setup)


@pytest.mark.parametrize("role", ROLES)
def test_an_empty_final_answer_is_a_success_with_an_empty_reply_as_on_every_runtime(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, role: str,
) -> None:
    async def test(pool: Any) -> None:
        done = await _run(tmp_path, monkeypatch, reply="", role=role)
        assert done.failure is None and done.reply == ""  # the parser of the caller decides what that means

    run_db(test, monkeypatch, setup=_setup)


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("mode", ["empty", "crash", "no_turn_end", "no_audit"])
def test_a_dsh_run_that_does_not_complete_is_a_failed_run_with_no_reply(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, role: str, mode: str,
) -> None:
    from looper.agents.processor import ProcessorFailure

    async def test(pool: Any) -> None:
        done = await _run(tmp_path, monkeypatch, mode, FOUND, role=role)
        assert done.reply is None and done.failure is ProcessorFailure.FAILED
        assert len(_seen(tmp_path)) == 1  # never run again by the processor itself

    run_db(test, monkeypatch, setup=_setup)


@pytest.mark.parametrize("role", ROLES)
def test_a_dsh_run_that_does_not_answer_in_time_is_a_timeout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                                             role: str) -> None:
    from looper.agents.processor import ProcessorFailure

    async def test(pool: Any) -> None:
        done = await _run(tmp_path, monkeypatch, "hang", role=role, timeout_s=1)
        assert done.reply is None and done.failure is ProcessorFailure.TIMEOUT

    run_db(test, monkeypatch, setup=_setup)


@pytest.mark.parametrize("role", ROLES)
def test_a_dsh_run_with_no_price_to_hold_its_cap_is_refused_before_it_starts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, role: str,
) -> None:
    """The cost path is the processor's own (``unrecorded_run_problem``), not the runtime's."""
    from looper.agents.llmrec import gateway
    from looper.agents.processor import ProcessorFailure

    async def test(pool: Any) -> None:
        monkeypatch.setattr(gateway, "price_blocks_cap", lambda profile: True)
        done = await _run(tmp_path, monkeypatch, role=role)
        assert done.failure is ProcessorFailure.REFUSED and done.reply is None and "no full price" in done.detail
        assert _seen(tmp_path) == []

    run_db(test, monkeypatch, setup=_setup)


def test_a_reply_the_extraction_parser_cannot_read_is_asked_for_once_more_then_skipped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from looper.agents import extraction

    async def test(pool: Any) -> None:
        calls: list[str] = []

        async def run(reminder: str, budget: float, timeout: float) -> Any:
            calls.append(reminder)
            return await _run(tmp_path, monkeypatch, reply="this is not JSON")

        asked = await extraction.ask(run, lambda reply: extraction.Parsed("invalid", reason="unreadable"),
                                     budget_usd=0.5, timeout_s=20)
        assert asked.skipped is extraction.SkipReason.INVALID_REPLY
        assert calls == ["", extraction.REFORMAT_REMINDER] and len(_seen(tmp_path)) == 2

    run_db(test, monkeypatch, setup=_setup)


# --- Only a DSH profile chosen for the processor runs it: an inherited default still refuses ---

PROJECT = "proj-a"
REFUSED = "runs only the "


async def _run_with_layer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scope: str, role: str | None,
                          project_id: str | None = None) -> Any:
    """``processor.run`` (in a project) with the stand-in DSH profile stored on one layer only, through the real layer loading."""
    from looper.agents import agent_settings, processor
    from looper.agents.agent_settings import AgentType
    from looper.db import agent_setting_layers
    from tests.test_agent_settings import _row

    profile = _dsh_settings(tmp_path).profile
    rows = [{"scope": scope, "role": role, "project_id": project_id, "profile": _row(profile)}]

    async def list_layers(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return rows

    async def unchecked(settings: Any, role: Any, *, wait: bool = True) -> Any:
        # The login check is not what this tests; the key the real check injects is replaced by a fake one.
        resolved = settings.profile.resolved_model
        provider = dataclasses.replace(resolved.provider, api_key="fake-key")
        return dataclasses.replace(settings, profile=dataclasses.replace(
            settings.profile, resolved_model=dataclasses.replace(resolved, provider=provider)))

    monkeypatch.setattr(agent_setting_layers, "list_layers", list_layers)
    monkeypatch.setattr(agent_settings, "_check_profile_settings", unchecked)
    return await processor.run(
        owner="sched-1", instructions="Report incidents.", input_text=BATCH,
        input_ref={"from_seq": 3, "to_seq": 9, "render": "lines_v1"}, quiet_word=QUIET, budget_usd=0.5,
        timeout_s=20, runtime_root=tmp_path / "rt", project_id=PROJECT, schedule_id="sched-1",
        role=AgentType.PROCESSOR)


@pytest.mark.parametrize("scope,role,project_id", [
    ("system", None, None),  # the shared default
    ("project", None, PROJECT),  # a project's default
])
def test_an_inherited_dsh_default_still_refuses_the_processor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, scope: str, role: str | None, project_id: str | None,
) -> None:
    """The shared and the project default are not checked for the processor when saved, so a DSH profile there must
    not start running chat messages on another provider: the run is refused as on the runtime's earlier shape."""
    from looper.agents.processor import ProcessorFailure

    async def test(pool: Any) -> None:
        done = await _run_with_layer(tmp_path, monkeypatch, scope, role, project_id)
        assert done.failure is ProcessorFailure.REFUSED and done.reply is None
        assert REFUSED in done.detail and "processor" in done.detail and "extraction" not in done.detail
        assert "leads_check" not in done.detail  # the same text as before the shape was served
        assert _seen(tmp_path) == []

    run_db(test, monkeypatch, setup=_setup)


@pytest.mark.parametrize("scope,role,project_id", [
    ("role", "processor", None),
    ("role_project", "processor", PROJECT),
    ("schedule", "processor", None),
])
def test_a_dsh_profile_chosen_for_the_processor_itself_runs_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, scope: str, role: str | None, project_id: str | None,
) -> None:
    async def test(pool: Any) -> None:
        done = await _run_with_layer(tmp_path, monkeypatch, scope, role, project_id)
        assert done.failure is None, done.detail
        assert len(_seen(tmp_path)) == 1

    run_db(test, monkeypatch, setup=_setup)

