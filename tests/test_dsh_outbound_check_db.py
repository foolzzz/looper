"""The outbound check and the two memory roles on a DSH profile, through the real spawned-run path, on a real
PostgreSQL: a DSH stand-in is started by ``spawn.run_child`` as the one-shot tool-less CLI launch.

The outbound check governs what goes out, so on DSH its verdict gates a message exactly as on any runtime: a
timeout, a crash, an empty or an unparseable result BLOCKS (fail-closed), and only a verdict that parses as
``allow`` releases the action. Runs only when LOOPER_TEST_DATABASE_URL points at a disposable database.
"""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from tests.db_support import DSN, run_db
from tests.test_dsh_no_tools import AUDIT, STEP, _installation
from tests.test_dsh_runtime import PROVIDER, _run_launch
from tests.test_outbound_db import ALLOW, BLOCK, _action, _row, _setup
from tests.launch_test_support import launch_use_id

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

# A DSH that answers its reply as its one final text, or hangs, exits with an error after answering, answers
# nothing, or sends no request audit, as its mode says (both in a file beside it: a run's environment is private).
# It writes down how it was started.
_STAND_IN = f'''#!{sys.executable}
import json, os, sys, time
here = os.path.dirname(os.path.realpath(__file__))
patch = None
if "--patch" in sys.argv:
    with open(sys.argv[sys.argv.index("--patch") + 1]) as handle:
        patch = json.load(handle)
with open(os.path.join(here, "seen.jsonl"), "a") as seen:
    seen.write(json.dumps({{"argv": sys.argv[1:], "cwd": os.getcwd(), "patch": patch}}) + "\\n")
setup = json.load(open(os.path.join(here, "setup.json")))
mode = setup["mode"]
def emit(row):
    print(json.dumps(row), flush=True)
emit({{"type": "session", "sessionId": "s"}})
if mode == "hang":
    time.sleep(60)
if mode != "no_audit":
    emit({json.dumps(AUDIT)})
emit({json.dumps(STEP)})
if mode != "empty":
    emit({{"type": "final", "text": setup["reply"]}})
if mode == "no_turn_end":
    sys.exit(0)
emit({{"type": "status", "phase": "turn_end", "reason": {{"kind": "completed"}}}})
sys.exit(3 if mode == "crash" else 0)
'''


def _seen(tmp_path: Path) -> list[dict[str, Any]]:
    path = tmp_path / "installation" / "bin" / "seen.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _dsh_settings(tmp_path: Path, mode: str = "answer", reply: str = ALLOW):
    """The settings of a DSH profile whose runtime is the stand-in installation, answering ``reply`` as ``mode``."""
    executable = Path(_installation(tmp_path))
    executable.write_text(_STAND_IN)
    executable.chmod(0o755)
    (executable.parent / "setup.json").write_text(json.dumps({"mode": mode, "reply": reply}))
    settings = _run_launch(tmp_path).settings
    runtime = replace(settings.profile.runtime, executable=str(executable))
    return replace(settings, profile=replace(settings.profile, runtime=runtime), max_budget_usd=1.0)


async def _review(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str = "answer", reply: str = ALLOW) -> Any:
    from looper.agents import outbound

    settings = _dsh_settings(tmp_path, mode, reply)

    async def load(role: Any, **_: Any) -> Any:
        return settings

    monkeypatch.setattr(outbound, "load_agent_settings", load)
    asker = outbound.Asker(outbound.Who.OPERATOR, "lark", "Post the build status to Build status.")
    origin = outbound.Origin("manager", outbound.Source.TOOL, channel="lark", chat="oc_build")
    return await outbound.review(_action(), asker, origin, runtime_root=tmp_path / "rt")


def test_a_dsh_verdict_gates_the_action_both_ways(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        released = await _review(tmp_path, monkeypatch)
        assert released.allowed and released.failure is None  # the positive control: the run itself works
        row = await _row(pool, released.review_id)
        assert (row["verdict"], row["failure"]) == ("allow", None) and row["record_id"] is not None
        refused = await _review(tmp_path, monkeypatch, reply=BLOCK)
        assert not refused.allowed and refused.failure is None  # blocked by the verdict, not by a failure
        assert (await _row(pool, refused.review_id))["verdict"] == "block"
        started = _seen(tmp_path)
        assert len(started) == 2 and all("--patch" in call["argv"] for call in started)

    run_db(test, monkeypatch, setup=_setup)


@pytest.mark.parametrize(("mode", "reply", "failure"), [
    ("answer", "Allow: the operator asked for it.", "parse"),  # unparseable
    ("answer", "", "parse"),  # an empty final answer
    ("answer", json.dumps({"decision": "allow", "reason": "ok", "signals": [], "override": True}), "parse"),
    ("empty", ALLOW, "runtime"),  # no final answer at all
    ("crash", ALLOW, "runtime"),  # a crash after the answer: the answer is not trusted
    ("no_turn_end", ALLOW, "runtime"),  # the stream ends before the turn did
    ("no_audit", ALLOW, "runtime"),  # no audited request: the tool-less contract is not proven
])
def test_a_dsh_review_without_a_usable_verdict_blocks(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str,
                                                       reply: str, failure: str) -> None:
    async def test(pool: Any) -> None:
        review = await _review(tmp_path, monkeypatch, mode, reply)
        assert not review.allowed and review.failure.value == failure
        row = await _row(pool, review.review_id)
        assert (row["verdict"], row["failure"]) == ("block", failure)
        assert row["reason"].endswith("so the action was blocked") and len(_seen(tmp_path)) == 1  # never run again

    run_db(test, monkeypatch, setup=_setup)


def test_a_dsh_review_that_does_not_answer_in_its_roles_time_blocks(monkeypatch: pytest.MonkeyPatch,
                                                                     tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        await pool.execute("UPDATE role_configs SET timeout_seconds = 1 WHERE role = 'outbound_check'")
        review = await _review(tmp_path, monkeypatch, "hang")
        assert not review.allowed and review.failure.value == "timeout"
        assert 1000 <= review.latency_ms < 20_000
        assert (await _row(pool, review.review_id))["failure"] == "timeout"

    run_db(test, monkeypatch, setup=_setup)


@pytest.mark.parametrize("role, kind", [("memory_draft", "MEMORY_DRAFT"), ("memory_retro", "MEMORY_RETRO")])
def test_a_memory_run_on_dsh_is_private_its_record_keeps_no_text(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                                                  role: str, kind: str) -> None:
    """The memory roles write candidates only through the typed outputs their callers parse from the reply; the
    run itself is private on DSH as elsewhere (its record holds a hash of the input and no output text)."""
    from looper.agents import spawn
    from looper.agents.agent_settings import AgentType
    from looper.agents.system_prompt import SystemPrompt
    from looper.db import llm_records

    async def test(pool: Any) -> None:
        child = spawn.ChildRun(spawn.SpawnKind[kind], SystemPrompt("p", {}), "the vault text", timeout_s=20,
                               max_turns=1, role=AgentType(role), private=True, use_id=launch_use_id(AgentType(role)))
        done = await spawn.run_child(child, parent=spawn.SpawnParent(None), settings=_dsh_settings(tmp_path, reply="a typed reply"),
                                     cap_usd=1.0, runtime_root=tmp_path / "rt")
        assert done.failure is None and done.output == "a typed reply"
        record = await llm_records.get_record(done.record_id)
        assert not record["output_text"] and "the vault text" not in json.dumps(record, default=str)
        assert len(_seen(tmp_path)) == 1
        if role == "memory_retro":
            from evals.processor.memory_retro import _private_record

            inspected = await _private_record(done.record_id, "the vault text", done.output)
            assert inspected["record_found"] and inspected["input_digest_ok"] and inspected["output_omitted"]
            assert inspected["body_kept"] is False and inspected["runtime"] == "dsh"
            assert [a["model"] for a in inspected["request_audits"]] == ["deepseek-flash"]

    run_db(test, monkeypatch, setup=_setup)
