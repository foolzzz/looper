"""The real-mode evals' hard spending cap: one ledger, one cap function for every CLI launch, and the task Manager
real run's capability gate. Every ``claude`` here is a scripted program: nothing is paid and no real CLI runs."""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import types
from contextlib import contextmanager
from pathlib import Path

import pytest

from evals.prompt_regression import __main__ as cli
from evals.prompt_regression import dialogs, runner
from evals.prompt_regression import spend as spending
from evals.prompt_regression import task_manager_eval as evaluation
from tests.db_support import DSN

SONNET = spending.overshoot_allowance(2.0, 10.0, 2.5, 4.0)

# Records its launch; with FAKE_HOLD it stays up until stdin closes; reports FAKE_COST (nothing with FAKE_SILENT),
# prints the FAKE_AFTER event lines, with FAKE_STAY reads stdin to its end, and exits FAKE_EXIT.
FAKE = f"""#!{sys.executable}
import json, os, sys
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write(json.dumps({{"args": sys.argv[1:], "max_output": os.environ.get("CLAUDE_CODE_MAX_OUTPUT_TOKENS")}}) + "\\n")
print(json.dumps({{"type": "system", "subtype": "init"}}), flush=True)
if os.environ.get("FAKE_HOLD"):
    sys.stdin.read()
if not os.environ.get("FAKE_SILENT"):
    print(json.dumps({{"type": "result", "total_cost_usd": float(os.environ.get("FAKE_COST", "0"))}}), flush=True)
for event in json.loads(os.environ.get("FAKE_AFTER", "[]")):
    print(json.dumps(event), flush=True)
if os.environ.get("FAKE_STAY"):
    sys.stdin.read()
sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
"""


@pytest.fixture
def world(tmp_path, monkeypatch):
    fake = tmp_path / "real-claude"
    fake.write_text(FAKE)
    fake.chmod(0o755)
    log = tmp_path / "launches.jsonl"
    monkeypatch.setenv("FAKE_LOG", str(log))
    for name in ("FAKE_HOLD", "FAKE_COST", "FAKE_EXIT", "FAKE_SILENT", "FAKE_AFTER", "FAKE_STAY"):
        monkeypatch.delenv(name, raising=False)
    # Every source of a launch's environment is the test's own: nothing of this machine's is read.
    for name in [name for name in os.environ if name.startswith(("ANTHROPIC_", "CLAUDE_", "DISABLE_"))]:
        monkeypatch.delenv(name)
    home, work = tmp_path / "home", tmp_path / "work"
    home.mkdir()
    work.mkdir()
    monkeypatch.setenv("HOME", str(home))
    managed = tmp_path / "managed" / "managed-settings.json"
    monkeypatch.setattr(spending, "MANAGED_SETTINGS", (managed,), raising=False)
    monkeypatch.chdir(work)
    return types.SimpleNamespace(root=tmp_path, claude=fake, log=log, home=home, work=work, managed=managed)


def open_ledger(path: Path, total: float) -> spending.SpendLedger:
    ledger = spending.SpendLedger(path, total_cap=total)
    ledger.approve()
    return ledger


def spent_before(ledger: spending.SpendLedger, usd: float) -> None:
    ledger.settle(ledger.reserve("earlier", 1, "sonnet"), usd, "pass")


def wrapper(world, ledger, *, per_call=1.0, name="bin", case="case") -> tuple[Path, spending.SpendScope]:
    scope = spending.SpendScope.open(ledger, case, 1, "sonnet")
    script = runner.install_claude(world.root / name, mode="real", real_claude=str(world.claude),
                                   max_budget_usd=per_call, spend=scope)
    return script, scope


def launches(world) -> list[dict]:
    return [json.loads(line) for line in world.log.read_text().splitlines()] if world.log.exists() else []


def cap_of(launch: dict) -> float:
    assert launch["args"].count("--max-budget-usd") == 1
    return float(launch["args"][launch["args"].index("--max-budget-usd") + 1])


# The leading flags of a one-shot ``ClaudeCodeRuntime.run_command`` (the resident commands carry the same
# ``--input-format stream-json``). Settlement must not read them: a one-shot is not a long-lived session.
ONE_SHOT_ARGV = (
    "--verbose", "--output-format", "stream-json", "--include-partial-messages",
    "--input-format", "stream-json", "--replay-user-messages",
)


def call(script: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([str(script), "--print", "--model", "sonnet", *ONE_SHOT_ARGV, *args], input="",
                          capture_output=True, text=True, timeout=60)


# --- The formula ----------------------------------------------------------------------------------------------------


def test_the_allowance_is_one_request_of_the_models_prices():
    expected = (spending.MAX_OUTPUT_TOKENS * 10.0 + spending.ASSUMED_PROMPT_TOKENS * 4.0) / 1e6
    assert SONNET == pytest.approx(expected)
    table, default = spending.allowance_table()
    assert table["sonnet"] == table["claude-sonnet-5-5"] == pytest.approx(SONNET)
    assert table["opus"] == pytest.approx(spending.overshoot_allowance(4.0, 20.0, 5.0, 8.0))
    assert table["haiku"] >= table["claude-haiku-4-5"] and default == max(table.values())
    assert spending.model_allowance("claude-opus-5-5[1m]", table, default) == table["opus"]
    assert spending.model_allowance("claude-haiku-4-5-20251001", table, default) == table["claude-haiku-4-5"]
    assert spending.model_allowance("some-other-model", table, default) == default
    assert spending.model_allowance(None, table, default) == default


@pytest.mark.parametrize("requested, remaining, ceiling, cap", [
    (0.25, 10.0, None, 0.25),
    (1.0, 0.5, None, 0.2),
    (None, 0.5, None, 0.2),
    (1.0, 10.0, 0.5, 0.2),
    (1.0, 0.3, None, 0.0),
    (1.0, 0.1, None, -0.2),
])
def test_the_cap_is_the_least_of_the_call_the_ledger_and_the_case(requested, remaining, ceiling, cap):
    assert spending.launch_cap(requested, remaining, 0.3, ceiling) == pytest.approx(cap)


# --- Launches ---------------------------------------------------------------------------------------------------------


def test_a_nearly_spent_total_gives_a_new_process_the_remainder_less_the_allowance(world, monkeypatch):
    ledger = open_ledger(world.root / "ledger.jsonl", 1.0)
    spent_before(ledger, 0.5)
    script, scope = wrapper(world, ledger)
    monkeypatch.setenv("FAKE_SILENT", "1")  # no result: it keeps its reservation
    assert call(script).returncode == 0
    (first,) = launches(world)
    assert cap_of(first) == pytest.approx(0.5 - SONNET, abs=1e-4)
    assert first["max_output"] == str(spending.MAX_OUTPUT_TOKENS)
    assert 0.5 + cap_of(first) + SONNET <= 1.0 + 1e-9  # the worst case
    refused = call(script)
    assert refused.returncode == spending.REFUSED_EXIT and "eval spending cap" in refused.stderr
    assert len(launches(world)) == 1 and scope.refusal()
    assert ledger.spent() <= 1.0 + 1e-9


def test_nothing_starts_when_the_remainder_is_within_the_allowance(world):
    ledger = open_ledger(world.root / "ledger.jsonl", 1.0)
    spent_before(ledger, 1.0 - SONNET)
    script, scope = wrapper(world, ledger)
    assert call(script).returncode == spending.REFUSED_EXIT
    assert launches(world) == [] and "not started" in scope.refusal()
    with pytest.raises(spending.BudgetRefusal):  # the typed refusal
        ledger.reserve_launch(scope.run, 1.0, "sonnet", SONNET, 1)


def test_a_calls_own_larger_cap_is_cut_to_what_is_left_and_unmodelled_calls_pay_the_dearest_allowance(world):
    ledger = open_ledger(world.root / "ledger.jsonl", 2.5)
    script, _ = wrapper(world, ledger, per_call=0.25)
    assert call(script, "--max-budget-usd", "5", "--max-budget-usd=9").returncode == 0
    assert cap_of(launches(world)[-1]) == pytest.approx(2.5 - SONNET, abs=1e-4)
    done = subprocess.run([str(script), "--print"], input="", capture_output=True, text=True, timeout=60)
    assert done.returncode == 0
    assert cap_of(launches(world)[-1]) == pytest.approx(min(0.25, 2.5 - spending.allowance_table()[1]), abs=1e-4)


def test_version_and_help_spend_nothing_and_only_exactly(world):
    ledger = open_ledger(world.root / "ledger.jsonl", 0.01)  # no room for any model call
    script, _ = wrapper(world, ledger)
    for args in (["--version"], ["--help"], ["auth", "--help"], ["auth", "status", "--json"]):  # the server's own
        assert subprocess.run([str(script), *args], input="", capture_output=True, timeout=60).returncode == 0
        assert "--max-budget-usd" not in launches(world)[-1]["args"]
    for args in (["--version", "--print"], ["--print", "--help"]):
        assert subprocess.run([str(script), *args], input="", capture_output=True,
                              timeout=60).returncode == spending.REFUSED_EXIT
    assert len(launches(world)) == 4


def test_the_sum_of_a_cases_session_processes_never_exceeds_what_is_left(world, monkeypatch):
    total, before = 2.0, 0.4
    ledger = open_ledger(world.root / "ledger.jsonl", total)
    spent_before(ledger, before)
    script, scope = wrapper(world, ledger, per_call=0.4)
    monkeypatch.setenv("FAKE_HOLD", "1")
    running = [subprocess.Popen([str(script), "--print", "--model", "sonnet"], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(5)]
    try:
        deadline = time.monotonic() + 60
        while len(launches(world)) + len(ledger.refusals()) < 5 and time.monotonic() < deadline:
            time.sleep(0.05)
        caps = [cap_of(launch) for launch in launches(world)]
        assert caps and ledger.refusals(scope.run)
        assert before + sum(cap + SONNET for cap in caps) <= total + 1e-3
        assert before + sum(cap + SONNET for cap in caps) == pytest.approx(ledger.spent(), abs=1e-3)
        assert ledger.spent() <= total + 1e-9
    finally:
        for process in running:
            process.communicate(timeout=60)


def test_an_unsettled_process_counts_at_its_reservation_until_it_ends_cleanly(world, monkeypatch):
    ledger = open_ledger(world.root / "ledger.jsonl", 1.5)
    script, scope = wrapper(world, ledger, per_call=0.5)
    monkeypatch.setenv("FAKE_HOLD", "1")
    monkeypatch.setenv("FAKE_COST", "0.07")
    process = subprocess.Popen([str(script), "--print", "--model", "sonnet"], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE)
    try:
        assert process.stdout.readline().startswith(b'{"type": "system"')  # output is passed through as it comes
        assert ledger.spent() == pytest.approx(0.5 + SONNET)
        scope.settle(0.01, "pass")  # the case ends while its process lives: the reservation stays
        assert ledger.spent() == pytest.approx(0.01 + 0.5 + SONNET)
        (launch,) = launch_rows(ledger)
        assert launch["state"] == "open" and launch["spent_usd"] == pytest.approx(0.5 + SONNET)
        assert launch["open_because"] == {"process_state": "running"}
    finally:
        out, _ = process.communicate(timeout=60)
    assert b'"total_cost_usd": 0.07' in out
    (launch,) = launch_rows(ledger)
    assert launch["state"] == "done" and "open_because" not in launch


def test_a_clean_process_settles_at_its_reported_cost_and_a_killed_one_does_not(world, monkeypatch):
    ledger = open_ledger(world.root / "ledger.jsonl", 3.0)
    script, scope = wrapper(world, ledger, per_call=0.5)
    monkeypatch.setenv("FAKE_COST", "0.07")
    assert call(script).returncode == 0
    assert ledger.spent() == pytest.approx(0.07)
    monkeypatch.setenv("FAKE_HOLD", "1")
    process = subprocess.Popen([str(script), "--print", "--model", "sonnet"], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE)
    process.stdout.readline()
    process.terminate()
    assert process.wait(timeout=60) != 0  # killed with its turn in flight
    process.communicate(timeout=60)
    assert ledger.spent() == pytest.approx(0.07 + 0.5 + SONNET)
    scope.settle(0.1, "error")  # what the case recorded, and what the killed process reserved
    assert ledger.spent() == pytest.approx(0.1 + 0.5 + SONNET)


def test_a_process_that_fails_after_its_result_settles_one_request_above_it(world, monkeypatch):
    ledger = open_ledger(world.root / "ledger.jsonl", 3.0)
    script, _ = wrapper(world, ledger, per_call=0.5)
    monkeypatch.setenv("FAKE_COST", "0.07")
    monkeypatch.setenv("FAKE_EXIT", "1")
    assert call(script).returncode == 1
    assert ledger.spent() == pytest.approx(0.07 + SONNET)


@pytest.mark.parametrize("verdict", ["pass", "fail", "unparsed"])
def test_a_verdict_never_releases_an_unsettled_processs_reservation(world, monkeypatch, verdict):
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    script, scope = wrapper(world, ledger, per_call=0.3)
    monkeypatch.setenv("FAKE_SILENT", "1")  # ended without a result: dead and unsettled
    call(script)
    monkeypatch.delenv("FAKE_SILENT")
    monkeypatch.setenv("FAKE_COST", "0.02")
    call(script)
    scope.settle(0.05, verdict)
    assert ledger.spent() == pytest.approx(0.05 + 0.3 + SONNET)


def test_killed_processes_in_clean_cases_cannot_spend_the_approval_twice(world, monkeypatch):
    ledger = open_ledger(world.root / "ledger.jsonl", 1.0)
    monkeypatch.setenv("FAKE_SILENT", "1")
    for index in range(6):
        script, scope = wrapper(world, ledger, per_call=0.1, name=f"bin{index}", case=f"case{index}")
        if call(script).returncode == spending.REFUSED_EXIT:
            break
        scope.settle(0.01, "pass")
    assert len(launches(world)) == 2 and ledger.spent() <= 1.0 + 1e-9


@pytest.mark.parametrize("after", [
    [{"type": "user", "message": {"role": "user", "content": "next"}}],
    [{"type": "system", "subtype": "init"}],
    [{"type": "stream_event", "event": {"type": "message_start"}}],
    [{"type": "assistant"}],
    [{"type": "something_new"}],
])
def test_a_turn_after_a_result_keeps_the_reservation_even_on_a_clean_exit(world, monkeypatch, after):
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    script, scope = wrapper(world, ledger, per_call=0.3)
    monkeypatch.setenv("FAKE_COST", "0.01")
    monkeypatch.setenv("FAKE_AFTER", json.dumps(after))
    assert call(script).returncode == 0
    assert ledger.spent() == pytest.approx(0.3 + SONNET)


def test_a_second_turn_with_its_own_result_settles_at_it(world, monkeypatch):
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    script, _ = wrapper(world, ledger, per_call=0.3)
    monkeypatch.setenv("FAKE_COST", "0.01")
    monkeypatch.setenv("FAKE_AFTER", json.dumps([{"type": "system", "subtype": "init"},
                                                 {"type": "result", "total_cost_usd": 0.03},
                                                 {"type": "rate_limit_event"}]))
    assert call(script).returncode == 0
    assert ledger.spent() == pytest.approx(0.03)


def launch_rows(ledger: spending.SpendLedger) -> list[dict]:
    latest: dict[str, dict] = {}
    for row in ledger.rows:
        if row.get("kind") == "launch":
            merged = {**latest.get(row["launch"], {}), **row}
            if merged.get("state") == "done":
                merged.pop("open_because", None)
            latest[row["launch"]] = merged
    return list(latest.values())


def test_a_resident_session_that_ends_after_its_last_result_settles_and_the_next_case_starts(world, monkeypatch):
    """The process exited after its last turn's result: the launch is done at the cost it reported.

    A between-turns line may follow that result. The runner closing the case does not change the figure.
    """
    ledger = open_ledger(world.root / "ledger.jsonl", 1.0)
    script, scope = wrapper(world, ledger, per_call=0.5)
    monkeypatch.setenv("FAKE_COST", "0.04")
    monkeypatch.setenv("FAKE_AFTER", json.dumps([{"type": "rate_limit_event"}]))
    assert call(script).returncode == 0
    (launch,) = launch_rows(ledger)
    assert launch["state"] == "done" and launch.get("resident") is not True
    assert "open_because" not in launch
    assert launch["spent_usd"] == pytest.approx(0.04)
    scope.settle_closed_resident(0.04)  # the server stopped; this is not a second settlement
    scope.settle(0.04, "pass")
    assert ledger.spent() == pytest.approx(0.04)
    script2, scope2 = wrapper(world, ledger, per_call=0.5, name="bin-next", case="next")
    monkeypatch.setenv("FAKE_COST", "0.03")
    assert call(script2).returncode == 0
    scope2.settle(0.03, "pass")
    assert ledger.spent() == pytest.approx(0.07)
    assert ledger.spent() <= 1.0 + 1e-9


@pytest.mark.parametrize("how, ending", [
    ("event", "exit0"),
    ("event", "exit1"),
    ("event", "sigterm"),
    ("input", "exit0"),
])
def test_a_resident_turn_in_flight_when_the_process_ends_keeps_the_reservation(world, monkeypatch, how, ending):
    """Turn 2 has started after turn 1's 0.04. Exit 0, a non-zero exit and SIGTERM all keep the 0.86 reservation."""
    ledger = open_ledger(world.root / "ledger.jsonl", 1.0)
    script, scope = wrapper(world, ledger, per_call=0.5)
    monkeypatch.setenv("FAKE_COST", "0.04")
    if how == "event":
        monkeypatch.setenv("FAKE_AFTER", json.dumps([{"type": "assistant"}]))
    if ending == "sigterm":
        monkeypatch.setenv("FAKE_STAY", "1")
        process = subprocess.Popen([str(script), "--print", "--model", "sonnet", *ONE_SHOT_ARGV],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        try:
            seen = b""
            while b'"assistant"' not in seen:
                line = process.stdout.readline()
                assert line, seen
                seen += line
            process.send_signal(signal.SIGTERM)
            assert process.wait(timeout=60) != 0
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=60)
    elif how == "input":
        monkeypatch.setenv("FAKE_STAY", "1")
        process = held_open(script)
        process.communicate(b'{"type": "user"}\n', timeout=60)
        assert process.returncode == 0
    else:
        if ending == "exit1":
            monkeypatch.setenv("FAKE_EXIT", "1")
        done = call(script)
        assert done.returncode == (1 if ending == "exit1" else 0), done.stderr
    scope.settle_closed_resident(0.04)  # the runner must not replace the reservation with turn 1's cost
    (launch,) = launch_rows(ledger)
    assert launch["state"] == "open" and launch.get("resident") is not True
    assert launch["spent_usd"] == pytest.approx(0.5 + SONNET)
    assert ledger.spent() == pytest.approx(0.5 + SONNET)
    reason = launch["open_because"]
    if how == "event":
        assert reason["tail_types"] == ["assistant"]
        assert reason["input_after_result"] is False
    else:
        assert reason["tail_types"] == []
        assert reason["input_after_result"] is True
        assert b'{"type": "user"}' not in (world.root / "ledger.jsonl").read_bytes()
    if ending == "sigterm":
        assert reason["exit_code"] is None and reason["signal"] == signal.SIGTERM
    else:
        assert reason["exit_code"] == (1 if ending == "exit1" else 0) and reason["signal"] is None


@pytest.mark.parametrize("extra", [
    (),
    ("--input-format", "stream-json"),
    ("--input-format=stream-json",),
])
def test_a_one_shot_with_the_real_argv_settles_by_the_one_shot_rule(world, monkeypatch, extra):
    """``run_command`` carries ``--input-format stream-json``. A non-zero exit still adds one allowance.

    Repeating the flag, or passing it as ``--input-format=stream-json``, does not make the launch resident.
    """
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    script, _ = wrapper(world, ledger, per_call=0.5)
    monkeypatch.setenv("FAKE_COST", "0.04")
    monkeypatch.setenv("FAKE_EXIT", "1")
    assert call(script, *extra).returncode == 1
    (launch,) = launch_rows(ledger)
    assert launch.get("resident") is not True and launch["state"] == "done"
    assert launch["spent_usd"] == pytest.approx(0.04 + SONNET)
    assert ledger.spent() == pytest.approx(0.04 + SONNET)


def test_killing_only_the_wrapper_while_its_child_lives_keeps_the_reservation(world, monkeypatch):
    """The runner must not settle a launch whose child is still alive, even when the wrapper is gone."""
    ledger = open_ledger(world.root / "ledger.jsonl", 1.0)
    script, scope = wrapper(world, ledger, per_call=0.5)
    gate, pidfile = world.root / "child-go", world.root / "child.pid"
    world.claude.write_text(f"""#!{sys.executable}
import json, os, sys, time
print(json.dumps({{"type": "system", "subtype": "init"}}), flush=True)
open(os.environ["FAKE_PID"], "w").write(str(os.getpid()))
print(json.dumps({{"type": "result", "total_cost_usd": 0.04}}), flush=True)
while not os.path.exists(os.environ["FAKE_GATE"]):
    time.sleep(0.05)
""")
    world.claude.chmod(0o755)
    monkeypatch.setenv("FAKE_GATE", str(gate))
    monkeypatch.setenv("FAKE_PID", str(pidfile))
    process = subprocess.Popen([str(script), "--print", "--model", "sonnet", *ONE_SHOT_ARGV],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    child = 0
    try:
        while b'"result"' not in (line := process.stdout.readline()):
            assert line
        deadline = time.monotonic() + 10
        while not pidfile.exists():
            assert time.monotonic() < deadline and process.poll() is None
            time.sleep(0.05)
        child = int(pidfile.read_text())
        os.kill(child, 0)  # the child is up
        os.kill(process.pid, signal.SIGKILL)  # the wrapper only
        assert process.wait(timeout=60) != 0
        os.kill(child, 0)  # still up: the runner has no verified exit of this process
        scope.settle_closed_resident(0.04)
        (launch,) = launch_rows(ledger)
        assert launch["state"] == "open"
        assert launch["spent_usd"] == pytest.approx(0.5 + SONNET)
        assert ledger.spent() == pytest.approx(0.5 + SONNET)
        assert launch["open_because"] == {"process_state": "wrapper_gone"}
    finally:
        gate.touch()
        if process.poll() is None:
            process.kill()
            process.wait(timeout=60)
        if child:
            for _ in range(50):
                try:
                    os.kill(child, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            else:
                os.kill(child, signal.SIGKILL)


def test_the_runner_does_not_settle_an_unreported_launch_from_the_case_total(world):
    """A case total a millionth above an already settled launch must not close the next open launch at 0.000001."""
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    scope = spending.SpendScope.open(ledger, "case", 1, "sonnet")
    first, _ = ledger.reserve_launch(scope.run, 0.5, "sonnet", SONNET, os.getpid())
    ledger.settle_launch(scope.run, first, 0.04)
    second, _ = ledger.reserve_launch(scope.run, 0.5, "sonnet", SONNET, os.getpid())
    scope.settle_closed_resident(0.040001)
    rows = {row["launch"]: row for row in launch_rows(ledger)}
    assert rows[first]["state"] == "done" and rows[first]["spent_usd"] == pytest.approx(0.04)
    assert rows[second]["state"] == "open"
    assert rows[second]["spent_usd"] == pytest.approx(0.5 + SONNET)
    assert ledger.spent() == pytest.approx(0.04 + 0.5 + SONNET)


def test_a_resident_session_killed_without_a_result_keeps_its_reservation(world, monkeypatch):
    ledger = open_ledger(world.root / "ledger.jsonl", 1.5)
    script, scope = wrapper(world, ledger, per_call=0.5)
    monkeypatch.setenv("FAKE_HOLD", "1")  # no result until stdin closes
    monkeypatch.setenv("FAKE_COST", "0.04")
    process = subprocess.Popen([str(script), "--print", "--model", "sonnet", *ONE_SHOT_ARGV],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        assert process.stdout.readline().startswith(b'{"type": "system"')
        process.terminate()  # killed with the turn in flight, before any result
        assert process.wait(timeout=60) != 0
    finally:
        process.communicate(timeout=60)
    scope.settle_closed_resident(0.0)  # the runner closed it; it reported nothing
    scope.settle(0.0, "error")
    (launch,) = launch_rows(ledger)
    assert launch["state"] == "open"
    reason = launch["open_because"]
    assert reason["tail_types"] == [] and reason["input_after_result"] is False
    assert reason["exit_code"] is None and reason["signal"] == signal.SIGTERM
    assert ledger.spent() == pytest.approx(0.5 + SONNET)


def test_a_one_shot_that_exits_nonzero_after_its_result_settles_with_the_allowance(world, monkeypatch):
    """A stale resident flag on the wrapper does not drop the allowance.

    A one-shot that exits non-zero after its result settles at the reported cost plus one allowance.
    """
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    script, _ = wrapper(world, ledger, per_call=0.5)
    config_path = world.root / "bin" / "claude-spend.json"
    config = json.loads(config_path.read_text())
    config["resident"] = True
    config_path.write_text(json.dumps(config))
    monkeypatch.setenv("FAKE_COST", "0.04")
    monkeypatch.setenv("FAKE_EXIT", "1")
    done = call(script)
    assert done.returncode == 1, done.stderr
    (launch,) = launch_rows(ledger)
    assert launch["state"] == "done" and launch.get("resident") is not True
    assert "open_because" not in launch
    assert launch["spent_usd"] == pytest.approx(0.04 + SONNET)
    assert ledger.spent() == pytest.approx(0.04 + SONNET)


def test_a_trailing_event_keeps_the_reservation_and_records_its_type(world, monkeypatch):
    """A turn event after the result keeps cap plus allowance, and the launch records that event's type only."""
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    script, scope = wrapper(world, ledger, per_call=0.5)
    monkeypatch.setenv("FAKE_COST", "0.04")
    monkeypatch.setenv("FAKE_AFTER", json.dumps([
        {"type": "assistant", "message": {"content": "secret-tail-text"}},
        {"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"text": "secret-delta"}}},
    ]))
    done = call(script)
    assert done.returncode == 0, done.stderr
    scope.settle(0.04, "pass")
    (launch,) = launch_rows(ledger)
    assert launch["state"] == "open"
    assert launch["spent_usd"] == pytest.approx(0.5 + SONNET)
    reason = launch["open_because"]
    assert reason["tail_types"] == ["assistant", "stream_event"]
    assert reason["input_after_result"] is False
    assert reason["exit_code"] == 0 and reason["signal"] is None
    blob = (world.root / "ledger.jsonl").read_text()
    assert "secret-tail-text" not in blob and "secret-delta" not in blob
    assert ledger.spent() == pytest.approx(0.04 + 0.5 + SONNET)


def _program(world, *lines: str) -> None:
    text = "#!" + sys.executable + "\nimport json, os, signal, sys\n" + "\n".join(lines) + "\n"
    world.claude.write_text(text)
    world.claude.chmod(0o755)


def _run_user(script: Path, text: str) -> subprocess.CompletedProcess:
    return subprocess.run([str(script), "--print", "--model", "sonnet", *ONE_SHOT_ARGV], input=text,
                          capture_output=True, text=True, timeout=60)


def _write_after_lifecycle(script: Path, first: str, extra: bytes) -> subprocess.CompletedProcess:
    process = subprocess.Popen([str(script), "--print", "--model", "sonnet", *ONE_SHOT_ARGV],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert process.stdin is not None and process.stdout is not None
    process.stdin.write(first.encode())
    process.stdin.flush()
    seen = b""
    while b"command_lifecycle" not in seen:
        line = process.stdout.readline()
        if not line:
            break
        seen += line
    out, err = process.communicate(extra, timeout=60)
    code = process.returncode if process.returncode is not None else 1
    return subprocess.CompletedProcess(process.args, code, seen + out, err)


_USER = json.dumps({"type": "user", "uuid": "turn-1"}) + "\n"
_READ = "message = json.loads(sys.stdin.readline())"
_ECHO = 'print(json.dumps({"type": "user", "uuid": message["uuid"]}), flush=True)'
_COST = 'print(json.dumps({"type": "result", "total_cost_usd": 0.08}), flush=True)'
_BARE = 'print(json.dumps({"type": "result"}), flush=True)'
_LIFE = 'print(json.dumps({"type": "command_lifecycle", "state": "completed"}), flush=True)'
_QUEUED = 'print(json.dumps({"type": "command_lifecycle", "state": "queued"}), flush=True)'
_ASSIST = 'print(json.dumps({"type": "assistant"}), flush=True)'
_PREFIX = 'print(json.dumps({"type": "command_lifecycle_extra"}), flush=True)'


def _lifecycle_reason(**over: object) -> dict:
    base: dict = {"tail_types": ["command_lifecycle"], "result_seen": True,
                  "inputs_written": 1, "inputs_echoed": 1}
    base.update(over)
    return _open_reason(**base)


def test_a_command_lifecycle_tail_settles_at_the_reported_cost(world, monkeypatch):
    """One echoed input, a usable result, then only command_lifecycle, exit 0.

    The launch settles at the reported cost, with no allowance, so a later launch of the same case can start.
    """
    ledger = open_ledger(world.root / "ledger.jsonl", 0.5 + SONNET + 0.2)
    script, _ = wrapper(world, ledger, per_call=0.5)
    _program(world, _READ, _ECHO, _COST, _LIFE)
    done = _run_user(script, _USER)
    assert done.returncode == 0, done.stderr
    world.claude.write_text(FAKE)
    world.claude.chmod(0o755)
    monkeypatch.setenv("FAKE_COST", "0.01")
    done = call(script)
    assert done.returncode == 0, done.stderr
    first, second = launch_rows(ledger)
    assert first["state"] == "done" and "open_because" not in first
    assert first["spent_usd"] == pytest.approx(0.08)
    assert second["state"] == "done" and second["spent_usd"] == pytest.approx(0.01)
    assert ledger.spent() == pytest.approx(0.09)


def test_two_command_lifecycle_events_settle_at_the_reported_cost(world):
    """One or more, and the event's own state is not read: completed then queued is still that type alone."""
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    script, _ = wrapper(world, ledger, per_call=0.5)
    _program(world, _READ, _ECHO, _COST, _LIFE, _QUEUED)
    done = _run_user(script, _USER)
    assert done.returncode == 0, done.stderr
    (launch,) = launch_rows(ledger)
    assert launch["state"] == "done" and "open_because" not in launch
    assert launch["spent_usd"] == pytest.approx(0.08)
    assert ledger.spent() == pytest.approx(0.08)


def test_command_lifecycle_before_the_result_still_settles_at_the_reported_cost(world):
    """An event of that type before the result is not a tail. The clean result settles as it does today."""
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    script, _ = wrapper(world, ledger, per_call=0.5)
    _program(world, _READ, _ECHO, _LIFE, _COST)
    done = _run_user(script, _USER)
    assert done.returncode == 0, done.stderr
    (launch,) = launch_rows(ledger)
    assert launch["state"] == "done" and "open_because" not in launch
    assert launch["spent_usd"] == pytest.approx(0.08)


@pytest.mark.parametrize("variant", [
    "input_after", "unechoed", "nonzero", "signal", "other_type", "mixed_type", "prefix", "no_cost", "stale_cost",
])
def test_a_lifecycle_tail_stays_open_at_the_reservation(world, variant):
    """The same stream with one condition broken keeps cap plus allowance and the open record."""
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    script, _ = wrapper(world, ledger, per_call=0.5)
    lines = {
        "input_after": (_READ, _ECHO, _COST, _LIFE, "sys.stdin.read()"),
        "unechoed": (_READ, _COST, _LIFE),
        "nonzero": (_READ, _ECHO, _COST, _LIFE, "sys.exit(1)"),
        "signal": (_READ, _ECHO, _COST, _LIFE, "os.kill(os.getpid(), signal.SIGKILL)"),
        "other_type": (_READ, _ECHO, _COST, _ASSIST),
        "mixed_type": (_READ, _ECHO, _COST, _LIFE, _ASSIST),
        "prefix": (_READ, _ECHO, _COST, _PREFIX),
        "no_cost": (_READ, _ECHO, _BARE, _LIFE),
        "stale_cost": (_READ, _ECHO, _COST, _BARE, _LIFE),
    }[variant]
    _program(world, *lines)
    if variant == "input_after":
        done = _write_after_lifecycle(script, _USER, b'{"type": "control_request"}\n')
        assert done.returncode == 0, done.stderr
    else:
        done = _run_user(script, _USER)
        if variant == "signal":
            assert done.returncode == 128 + signal.SIGKILL, done.stderr
        elif variant == "nonzero":
            assert done.returncode == 1, done.stderr
        else:
            assert done.returncode == 0, done.stderr
    (launch,) = launch_rows(ledger)
    assert launch["state"] == "open"
    assert launch["spent_usd"] == pytest.approx(0.5 + SONNET)
    assert ledger.spent() == pytest.approx(0.5 + SONNET)
    reasons = {
        "input_after": _lifecycle_reason(input_after_result=True),
        "unechoed": _lifecycle_reason(inputs_echoed=0),
        "nonzero": _lifecycle_reason(exit_code=1),
        "signal": _lifecycle_reason(exit_code=None, signal=signal.SIGKILL),
        "other_type": _lifecycle_reason(tail_types=["assistant"]),
        "mixed_type": _lifecycle_reason(tail_types=["command_lifecycle", "assistant"]),
        "prefix": _lifecycle_reason(tail_types=["command_lifecycle_extra"]),
        "no_cost": _open_reason(result_seen=True, inputs_written=1, inputs_echoed=1),
        "stale_cost": _lifecycle_reason(tail_types=["result", "command_lifecycle"]),
    }
    assert launch["open_because"] == reasons[variant]



def test_a_child_sigkill_after_its_result_settles_with_the_allowance(world, monkeypatch):
    """SIGKILL cannot be handled. The wrapper still settles a finished non-zero exit and returns."""
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    script, _ = wrapper(world, ledger, per_call=0.5)
    world.claude.write_text(f"""#!{sys.executable}
import json, os, signal
print(json.dumps({{"type": "result", "total_cost_usd": 0.04}}), flush=True)
os.kill(os.getpid(), signal.SIGKILL)
""")
    world.claude.chmod(0o755)
    done = call(script)
    assert done.returncode == 128 + signal.SIGKILL, done.stderr
    (launch,) = launch_rows(ledger)
    assert launch["state"] == "done" and "open_because" not in launch
    assert launch["spent_usd"] == pytest.approx(0.04 + SONNET)


_KILL = "os.kill(os.getpid(), signal.SIGTERM)"


@pytest.mark.parametrize("lines, expected", [
    (
        (
            'print(json.dumps({"type": "result", "total_cost_usd": 0.094}), flush=True)',
            'print(json.dumps({"type": "system", "subtype": "task_notification"}), flush=True)',
            _KILL,
        ),
        0.094,
    ),
    (
        (
            'print(json.dumps({"type": "result", "modelUsage": {"sonnet": {"costUSD": 0.05}, '
            '"opus": {"costUSD": 0.044}}}), flush=True)',
            'print(json.dumps({"type": "system", "subtype": "task_started"}), flush=True)',
            _KILL,
        ),
        0.094,
    ),
    (
        (
            'print(json.dumps({"type": "result", "total_cost_usd": 0.01, "modelUsage": '
            '{"sonnet": {"costUSD": 0.094}}}), flush=True)',
            'print(json.dumps({"type": "system", "subtype": "background_tasks_changed"}), flush=True)',
            _KILL,
        ),
        0.094,
    ),
    (
        (
            'print(json.dumps({"type": "result", "modelUsage": {"sonnet": {"costUSD": 0.2}}}), flush=True)',
            'print(json.dumps({"type": "result", "total_cost_usd": 0.094}), flush=True)',
            'print(json.dumps({"type": "system", "subtype": "task_updated"}), flush=True)',
            _KILL,
        ),
        0.2,
    ),
])
def test_a_signaled_launch_settles_at_the_usage_it_printed(world, lines, expected):
    """A process ended by a signal settles at the dollars on its structured events.

    A background task notice is not a new model request. The charge is that usage, not the reservation and not
    the usage plus an allowance, and never above the reservation. A later lower total does not replace a higher one.
    """
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    script, _ = wrapper(world, ledger, per_call=0.5)
    _program(world, *lines)
    done = call(script)
    assert done.returncode != 0, done.stderr
    (launch,) = launch_rows(ledger)
    assert launch["state"] == "done" and "open_because" not in launch
    assert launch["settlement"] == "settled-from-records"
    assert launch["spent_usd"] == pytest.approx(expected)
    assert launch["spent_usd"] <= 0.5 + SONNET
    assert ledger.spent() == pytest.approx(expected)


def test_a_plain_text_cost_after_model_events_keeps_the_reservation(world):
    """Two model events, then a whole line that only names a cost, then a signal. The line is not a structured
    cost, so the reservation stays."""
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    script, _ = wrapper(world, ledger, per_call=0.5)
    _program(world,
             'print(json.dumps({"type": "assistant"}), flush=True)',
             'print(json.dumps({"type": "assistant"}), flush=True)',
             'print("cost: 0", flush=True)',
             _KILL)
    assert call(script).returncode != 0
    (launch,) = launch_rows(ledger)
    assert launch["state"] == "open" and launch["settlement"] == "unknown-cost"
    assert launch["spent_usd"] == pytest.approx(0.5 + SONNET)
    assert ledger.spent() == pytest.approx(0.5 + SONNET)
    assert "cost: 0" not in ledger.path.read_text()


def test_a_printed_total_cost_line_keeps_the_reservation(world):
    """A whole line that only names a total is not a structured cost. The reservation stays."""
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    script, _ = wrapper(world, ledger, per_call=0.5)
    _program(world, 'print("Total cost: $0.001", flush=True)', _KILL)
    assert call(script).returncode != 0
    (launch,) = launch_rows(ledger)
    assert launch["state"] == "open" and launch["settlement"] == "unknown-cost"
    assert launch["spent_usd"] == pytest.approx(0.5 + SONNET)
    assert ledger.spent() == pytest.approx(0.5 + SONNET)
    blob = ledger.path.read_text()
    assert "0.001" not in blob and "Total cost" not in blob


def test_a_structured_result_above_the_reservation_settles_at_the_reservation(world):
    """A priced result can lower the reservation, never raise it."""
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    script, _ = wrapper(world, ledger, per_call=0.5)
    _program(world, 'print(json.dumps({"type": "result", "total_cost_usd": 5}), flush=True)',
             'print(json.dumps({"type": "system", "subtype": "task_notification"}), flush=True)', _KILL)
    assert call(script).returncode != 0
    (launch,) = launch_rows(ledger)
    assert launch["state"] == "done" and launch["settlement"] == "settled-from-records"
    assert launch["spent_usd"] == pytest.approx(0.5 + SONNET)
    assert launch["spent_usd"] < 5
    assert ledger.spent() == pytest.approx(0.5 + SONNET)


def test_background_notices_after_a_result_settle_without_the_allowance(world):
    """Exit 0 with only a background task notice after the result settles at the reported cost."""
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    script, _ = wrapper(world, ledger, per_call=0.5)
    _program(world, 'print(json.dumps({"type": "result", "total_cost_usd": 0.094}), flush=True)',
             'print(json.dumps({"type": "system", "subtype": "task_notification"}), flush=True)')
    done = call(script)
    assert done.returncode == 0, done.stderr
    (launch,) = launch_rows(ledger)
    assert launch["state"] == "done" and "open_because" not in launch
    assert launch["settlement"] == "settled-from-records"
    assert launch["spent_usd"] == pytest.approx(0.094)
    assert ledger.spent() == pytest.approx(0.094)


def test_a_signaled_launch_without_usage_stays_reserved_until_its_session_records_match(world):
    """No dollar figure: the reservation stays, marked unknown-cost, until this session's records all have a cost."""
    from decimal import Decimal

    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    script, scope = wrapper(world, ledger, per_call=0.5)
    _program(world, 'print(json.dumps({"type": "system", "subtype": "init", "session_id": "sess-1"}), flush=True)',
             _KILL)
    done = call(script)
    assert done.returncode != 0, done.stderr
    (launch,) = launch_rows(ledger)
    assert launch["state"] == "open"
    assert launch["settlement"] == "unknown-cost"
    assert launch["spent_usd"] == pytest.approx(0.5 + SONNET)
    assert launch["open_because"] == _open_reason(exit_code=None, signal=signal.SIGTERM, session_id="sess-1")
    assert ledger.spent() == pytest.approx(0.5 + SONNET)
    records = [
        [{"session_id": "other", "cost_usd": 0.094}],
        [{"session_id": "sess-1", "cost_usd": None}, {"session_id": "sess-1", "cost_usd": 0.094}],
        [{"session_id": "sess-1", "cost_usd": True}],
        [{"session_id": "sess-1", "cost_usd": Decimal("0.094")}],
    ]
    for rows in records:
        assert ledger.settle_open_from_records(scope.run, rows) == []
        assert ledger.spent() == pytest.approx(0.5 + SONNET)
    released = ledger.settle_open_from_records(scope.run, [
        {"session_id": "sess-1", "cost_usd": 0.04}, {"session_id": "sess-1", "cost_usd": 0.054}])
    assert released == [launch["launch"]]
    (launch,) = launch_rows(ledger)
    assert launch["state"] == "done" and "open_because" not in launch
    assert launch["settlement"] == "settled-from-records"
    assert launch["spent_usd"] == pytest.approx(0.094)
    assert ledger.settle_open_from_records(scope.run, [{"session_id": "sess-1", "cost_usd": 0.01}]) == []
    assert ledger.spent() == pytest.approx(0.094)


@pytest.mark.parametrize("tail", [
    'print(json.dumps({"type": "assistant", "message": {"content": "secret-turn-text"}}), flush=True)',
    'print(json.dumps({"type": "system", "subtype": "init"}), flush=True)',
])
def test_records_cannot_release_an_in_flight_turn(world, tail):
    """A model turn after a printed cost keeps the reservation, and session records do not release it."""
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    script, scope = wrapper(world, ledger, per_call=0.5)
    _program(world, 'print(json.dumps({"type": "result", "total_cost_usd": 0.094, "session_id": "sess-1"}), flush=True)',
             tail, _KILL)
    done = call(script)
    assert done.returncode != 0, done.stderr
    (launch,) = launch_rows(ledger)
    assert launch["state"] == "open" and launch["settlement"] == "unknown-cost"
    assert launch["spent_usd"] == pytest.approx(0.5 + SONNET)
    assert "secret-turn-text" not in ledger.path.read_text()
    assert ledger.settle_open_from_records(scope.run, [{"session_id": "sess-1", "cost_usd": 0.094}]) == []
    assert ledger.spent() == pytest.approx(0.5 + SONNET)


def test_a_lifecycle_signal_is_not_settled_from_session_records(world):
    """command_lifecycle after a result, then a signal, keeps the reservation even when records name the session."""
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    script, scope = wrapper(world, ledger, per_call=0.5)
    _program(world, _READ, _ECHO,
             'print(json.dumps({"type": "result", "total_cost_usd": 0.08, "session_id": "sess-1"}), flush=True)',
             _LIFE, "os.kill(os.getpid(), signal.SIGKILL)")
    done = _run_user(script, _USER)
    assert done.returncode == 128 + signal.SIGKILL, done.stderr
    (launch,) = launch_rows(ledger)
    assert launch["state"] == "open" and launch["settlement"] == "unknown-cost"
    assert launch["spent_usd"] == pytest.approx(0.5 + SONNET)
    assert launch["open_because"]["tail_types"] == ["command_lifecycle"]
    assert launch["open_because"]["signal"] == signal.SIGKILL
    assert launch["open_because"]["session_id"] == "sess-1"
    assert ledger.settle_open_from_records(scope.run, [{"session_id": "sess-1", "cost_usd": 0.08}]) == []
    assert ledger.spent() == pytest.approx(0.5 + SONNET)


def test_session_records_above_the_reservation_settle_at_the_reservation(world):
    """Recorded dollars can lower a reservation, never raise it."""
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    script, scope = wrapper(world, ledger, per_call=0.5)
    _program(world, 'print(json.dumps({"type": "system", "subtype": "init", "session_id": "sess-1"}), flush=True)',
             _KILL)
    assert call(script).returncode != 0
    (launch,) = launch_rows(ledger)
    reservation = launch["spent_usd"]
    released = ledger.settle_open_from_records(scope.run, [{"session_id": "sess-1", "cost_usd": 10.0}])
    assert released == [launch["launch"]]
    (launch,) = launch_rows(ledger)
    assert launch["state"] == "done" and launch["settlement"] == "settled-from-records"
    assert launch["spent_usd"] == pytest.approx(reservation)
    assert ledger.spent() == pytest.approx(reservation)


def test_a_cost_mentioned_inside_another_line_is_not_usage(world):
    """Plain text is not a cost. Text around an amount is not stored and does not release the reservation."""
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    script, _ = wrapper(world, ledger, per_call=0.5)
    _program(world, 'print("note Total cost: $0.094 extra", flush=True)', _KILL)
    assert call(script).returncode != 0
    (launch,) = launch_rows(ledger)
    assert launch["state"] == "open" and launch["settlement"] == "unknown-cost"
    assert launch["spent_usd"] == pytest.approx(0.5 + SONNET)
    blob = ledger.path.read_text()
    assert "0.094" not in blob and "note Total cost" not in blob


def test_records_do_not_release_a_launch_the_runner_only_annotated(world):
    """Still running, a dead wrapper, or a row with no unknown-cost mark stays reserved."""
    ledger = open_ledger(world.root / "ledger.jsonl", 5.0)
    scope = spending.SpendScope.open(ledger, "case", 1, "sonnet")

    def leave(process_state: str, *, settlement: str | None) -> None:
        launch, _ = ledger.reserve_launch(scope.run, 0.5, "sonnet", SONNET, os.getpid())
        ledger.note_open_launch(scope.run, launch, tail_types=[], input_after_result=False, code=-15,
                                result_seen=False, tail_unparsed=0, tail_truncated=False, inputs_written=0,
                                inputs_echoed=0, process_state=process_state, settlement=settlement,
                                session_id="sess-1")

    leave("running", settlement="unknown-cost")
    leave("wrapper_gone", settlement="unknown-cost")
    leave("exited", settlement=None)
    held = ledger.spent()
    assert ledger.settle_open_from_records(scope.run, [{"session_id": "sess-1", "cost_usd": 0.02}]) == []
    assert ledger.spent() == pytest.approx(held)
    assert all(row["state"] == "open" for row in launch_rows(ledger))


def test_reading_spend_after_the_server_settles_exited_unknown_launches(world, monkeypatch, capsys):
    """The post-stop read settles an exited unknown-cost launch; a failed read releases nothing."""
    ledger = open_ledger(world.root / "ledger.jsonl", 5.0)
    scope = spending.SpendScope.open(ledger, "case", 1, "sonnet")
    launch, _ = ledger.reserve_launch(scope.run, 0.5, "sonnet", SONNET, 1)
    ledger.note_open_launch(scope.run, launch, tail_types=[], input_after_result=False, code=-15,
                            result_seen=False, tail_unparsed=0, tail_truncated=False, inputs_written=0,
                            inputs_echoed=0, process_state="exited", settlement="unknown-cost", session_id="sess-1")
    monkeypatch.setattr(runner, "recorded_spend", lambda url: 0.02)
    monkeypatch.setattr(runner, "recorded_session_costs", lambda url: [
        {"session_id": "sess-1", "cost_usd": 0.02}])
    into: list[float] = []
    with runner._read_spend_after("postgresql://nobody@127.0.0.1:1/never", into, scope):
        pass
    assert into == [pytest.approx(0.02)]
    (row,) = launch_rows(ledger)
    assert row["state"] == "done" and row["settlement"] == "settled-from-records"
    assert row["spent_usd"] == pytest.approx(0.02)

    def boom(_url: str) -> list[dict]:
        raise RuntimeError("db down")

    monkeypatch.setattr(runner, "recorded_session_costs", boom)
    second, _ = ledger.reserve_launch(scope.run, 0.5, "sonnet", SONNET, 1)
    ledger.note_open_launch(scope.run, second, tail_types=[], input_after_result=False, code=-15,
                            result_seen=False, tail_unparsed=0, tail_truncated=False, inputs_written=0,
                            inputs_echoed=0, process_state="exited", settlement="unknown-cost", session_id="sess-2")
    held = ledger.spent()
    with runner._read_spend_after("postgresql://nobody@127.0.0.1:1/never", [], scope):
        pass
    assert ledger.spent() == pytest.approx(held)
    assert "RuntimeError" in capsys.readouterr().err


def _open_unknown(ledger, scope, **over):
    launch, _ = ledger.reserve_launch(scope.run, 0.5, "sonnet", SONNET, 1)
    fields = dict(tail_types=["system:task_notification"], input_after_result=False, code=-15,
                  result_seen=True, tail_unparsed=0, tail_truncated=False, inputs_written=1,
                  inputs_echoed=1, process_state="exited", settlement="unknown-cost", session_id="sess-1")
    fields.update(over)
    ledger.note_open_launch(scope.run, launch, **fields)
    return launch


@pytest.mark.parametrize("blocked", [
    {"input_after_result": True},
    {"tail_unparsed": 1},
    {"tail_truncated": True},
])
def test_records_do_not_release_when_the_tail_may_still_be_a_request(world, blocked):
    """Session records stay held when input followed the result, the tail did not parse, or it was cut off.

    The rest of the row would settle: the inputs match and the only tail name is a background notice.
    """
    ledger = open_ledger(world.root / "ledger.jsonl", 5.0)
    scope = spending.SpendScope.open(ledger, "case", 1, "sonnet")
    _open_unknown(ledger, scope, **blocked)
    held = ledger.spent()
    assert ledger.settle_open_from_records(scope.run, [{"session_id": "sess-1", "cost_usd": 0.02}]) == []
    assert ledger.spent() == pytest.approx(held)
    (row,) = launch_rows(ledger)
    assert row["state"] == "open" and row["settlement"] == "unknown-cost"


def test_records_release_a_background_tail_when_nothing_is_still_in_flight(world):
    """The same row without an in-flight tail settles, so the hold above is that guard."""
    ledger = open_ledger(world.root / "ledger.jsonl", 5.0)
    scope = spending.SpendScope.open(ledger, "case", 1, "sonnet")
    launch = _open_unknown(ledger, scope)
    assert ledger.settle_open_from_records(scope.run, [{"session_id": "sess-1", "cost_usd": 0.02}]) == [launch]
    (row,) = launch_rows(ledger)
    assert row["state"] == "done" and row["settlement"] == "settled-from-records"
    assert row["spent_usd"] == pytest.approx(0.02)


@pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
def test_recorded_session_costs_settle_a_real_scope_from_sql(world):
    """The post-stop read uses the real session-cost query and a real scope, not a stand-in.

    The rows sit in the disposable database's ``llm_records``, which has ``session_id``. The query is the one
    ``recorded_session_costs`` runs, with no stand-in for that read.
    """
    import asyncio

    import asyncpg

    from looper.db.connection import ensure_schema

    ledger = open_ledger(world.root / "ledger.jsonl", 5.0)
    scope = spending.SpendScope.open(ledger, "case", 1, "sonnet")
    launch, _ = ledger.reserve_launch(scope.run, 0.5, "sonnet", SONNET, 1)
    ledger.note_open_launch(scope.run, launch, tail_types=["system:task_notification"],
                            input_after_result=False, code=-15, result_seen=False, tail_unparsed=0,
                            tail_truncated=False, inputs_written=1, inputs_echoed=1, process_state="exited",
                            settlement="unknown-cost", session_id="sess-sql")

    async def write_rows() -> None:
        conn = await asyncpg.connect(DSN, timeout=10, command_timeout=30)
        try:
            await ensure_schema(conn)
            await conn.execute("DELETE FROM llm_records WHERE agent_id = 'worker-eval-sql'")
            await conn.execute(
                "INSERT INTO llm_records (agent_id, session_id, cost_usd) VALUES "
                "('worker-eval-sql', 'sess-sql', 0.25), ('worker-eval-sql', NULL, 0.5)")
        finally:
            await conn.close()

    async def remove_rows() -> None:
        conn = await asyncpg.connect(DSN, timeout=10, command_timeout=30)
        try:
            await conn.execute("DELETE FROM llm_records WHERE agent_id = 'worker-eval-sql'")
        finally:
            await conn.close()

    asyncio.run(write_rows())
    into: list[float] = []
    try:
        found = runner.recorded_session_costs(DSN)
        assert found == [{"session_id": "sess-sql", "cost_usd": 0.25}]
        with runner._read_spend_after(DSN, into, scope):
            pass
    finally:
        asyncio.run(remove_rows())
    assert into == [pytest.approx(0.75)]
    (row,) = launch_rows(ledger)
    assert row["launch"] == launch and row["state"] == "done"
    assert row["settlement"] == "settled-from-records"
    assert row["spent_usd"] == pytest.approx(0.25)


def test_settling_signaled_usage_does_not_let_later_launches_pass_the_cap(world, monkeypatch):
    """Releasing a signaled launch at its printed cost still refuses a launch the approval cannot hold."""
    ledger = open_ledger(world.root / "ledger.jsonl", 0.50)
    script, _ = wrapper(world, ledger, per_call=0.5)
    _program(world, 'print(json.dumps({"type": "result", "total_cost_usd": 0.094}), flush=True)',
             'print(json.dumps({"type": "system", "subtype": "task_notification"}), flush=True)', _KILL)
    assert call(script).returncode != 0
    assert ledger.spent() == pytest.approx(0.094)
    world.claude.write_text(FAKE)
    world.claude.chmod(0o755)
    monkeypatch.setenv("FAKE_COST", "0.04")
    started = call(script, "--max-budget-usd", "0.2")
    assert started.returncode == 0, started.stderr
    assert ledger.spent() == pytest.approx(0.134)
    refused = call(script, "--max-budget-usd", "0.2")
    assert refused.returncode == spending.REFUSED_EXIT, refused.stderr
    assert ledger.spent() == pytest.approx(0.134)
    assert ledger.spent() <= 0.50


def held_open(script: Path, *args: str) -> subprocess.Popen:
    process = subprocess.Popen([str(script), "--print", "--model", "sonnet", *ONE_SHOT_ARGV, *args],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    while b'"result"' not in (line := process.stdout.readline()):
        assert line
    return process


@pytest.mark.parametrize("written, settled", [(b"", True), (b'{"type": "user"}\n', False),
                                              (b'{"type": "control_request"}\n', False), (b"x", False)])
def test_input_written_after_a_result_keeps_the_reservation(world, monkeypatch, written, settled):
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    script, _ = wrapper(world, ledger, per_call=0.3)
    monkeypatch.setenv("FAKE_COST", "0.01")
    monkeypatch.setenv("FAKE_STAY", "1")
    process = held_open(script)
    process.communicate(written, timeout=60)
    assert process.returncode == 0
    assert ledger.spent() == pytest.approx(0.01 if settled else 0.3 + SONNET)
    (launch,) = launch_rows(ledger)
    if settled:
        assert "open_because" not in launch
    else:
        assert launch["state"] == "open"
        reason = launch["open_because"]
        assert reason["input_after_result"] is True
        assert reason["exit_code"] == 0 and reason["signal"] is None
        if len(written) > 1:
            assert written.decode() not in (world.root / "ledger.jsonl").read_text()


def test_input_the_process_never_read_keeps_the_reservation(world, monkeypatch):
    """Written just before it exits: the launcher may not have passed it on yet."""
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    script, _ = wrapper(world, ledger, per_call=0.3)
    monkeypatch.setenv("FAKE_COST", "0.01")
    gate = world.root / "go"
    script_text = world.claude.read_text().replace(
        'if os.environ.get("FAKE_STAY"):',
        'while os.environ.get("FAKE_GATE") and not os.path.exists(os.environ["FAKE_GATE"]):\n'
        '    __import__("time").sleep(0.02)\nif os.environ.get("FAKE_STAY"):')
    world.claude.write_text(script_text)
    monkeypatch.setenv("FAKE_GATE", str(gate))
    process = held_open(script)
    process.stdin.write(b'{"type": "user"}\n')
    process.stdin.flush()
    gate.touch()
    process.communicate(timeout=60)
    assert ledger.spent() == pytest.approx(0.3 + SONNET)


@pytest.mark.parametrize("echoed, settled", [(True, True), (False, False)])
def test_a_queued_message_that_never_started_keeps_the_reservation(world, monkeypatch, echoed, settled):
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    script, _ = wrapper(world, ledger, per_call=0.3)
    world.claude.write_text(f"""#!{sys.executable}
import json, os, sys
first = json.loads(sys.stdin.readline())
second = json.loads(sys.stdin.readline())
for message in (first, second)[:{2 if echoed else 1}]:
    print(json.dumps({{"type": "user", "uuid": message["uuid"]}}), flush=True)
print(json.dumps({{"type": "result", "total_cost_usd": 0.01}}), flush=True)
sys.stdin.read()
""")
    turns = "".join(json.dumps({"type": "user", "uuid": uuid}) + "\n" for uuid in ("one", "two"))
    done = subprocess.run([str(script), "--print", "--model", "sonnet", *ONE_SHOT_ARGV], input=turns,
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0
    assert ledger.spent() == pytest.approx(0.01 if settled else 0.3 + SONNET)


def _open_reason(**over: object) -> dict:
    reason: dict = {"tail_types": [], "input_after_result": False, "exit_code": 0, "signal": None,
                    "result_seen": False, "tail_unparsed": 0, "tail_truncated": False,
                    "inputs_written": 0, "inputs_echoed": 0, "process_state": "exited"}
    reason.update(over)
    return reason


def test_no_result_unparsed_tail_and_an_unechoed_input_record_different_facts(world, monkeypatch):
    """Three launches that used to share one empty record now differ, and none of them keeps stream text."""
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    script, _ = wrapper(world, ledger, per_call=0.5)
    monkeypatch.setenv("FAKE_SILENT", "1")
    assert call(script).returncode == 0
    (quiet,) = launch_rows(ledger)
    assert quiet["state"] == "open" and quiet["spent_usd"] == pytest.approx(0.5 + SONNET)
    assert quiet["open_because"] == _open_reason()

    ledger = open_ledger(world.root / "unparsed.jsonl", 2.0)
    script, _ = wrapper(world, ledger, per_call=0.5, name="bin-unparsed")
    world.claude.write_text(f"""#!{sys.executable}
import json
print(json.dumps({{"type": "result", "total_cost_usd": 0.04}}), flush=True)
print("not json", flush=True)
print(json.dumps({{"nope": 1}}), flush=True)
print(json.dumps({{"type": None}}), flush=True)
print(json.dumps({{"type": 5}}), flush=True)
""")
    done = call(script)
    assert done.returncode == 0, done.stderr
    (bad,) = launch_rows(ledger)
    assert bad["open_because"] == _open_reason(result_seen=True, tail_unparsed=4)
    assert bad["spent_usd"] == pytest.approx(0.5 + SONNET)
    blob = ledger.path.read_text()
    assert "not json" not in blob and "nope" not in blob

    ledger = open_ledger(world.root / "queued.jsonl", 2.0)
    script, _ = wrapper(world, ledger, per_call=0.3, name="bin-queued")
    world.claude.write_text(f"""#!{sys.executable}
import json, sys
first = json.loads(sys.stdin.readline())
second = json.loads(sys.stdin.readline())
print(json.dumps({{"type": "user", "uuid": first["uuid"]}}), flush=True)
print(json.dumps({{"type": "result", "total_cost_usd": 0.01}}), flush=True)
sys.stdin.read()
""")
    turns = "".join(json.dumps({"type": "user", "uuid": uuid}) + "\n" for uuid in ("queued-aaa", "queued-bbb"))
    done = subprocess.run([str(script), "--print", "--model", "sonnet", *ONE_SHOT_ARGV], input=turns,
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    (waiting,) = launch_rows(ledger)
    assert waiting["open_because"] == _open_reason(result_seen=True, inputs_written=2, inputs_echoed=1)
    assert waiting["spent_usd"] == pytest.approx(0.3 + SONNET)
    assert "queued-aaa" not in ledger.path.read_text() and "queued-bbb" not in ledger.path.read_text()
    assert quiet["open_because"] != bad["open_because"]
    assert bad["open_because"] != waiting["open_because"]
    assert quiet["open_because"] != waiting["open_because"]


def test_a_system_event_after_a_result_records_its_subtype(world, monkeypatch):
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    script, _ = wrapper(world, ledger, per_call=0.5)
    monkeypatch.setenv("FAKE_COST", "0.04")
    monkeypatch.setenv("FAKE_AFTER", json.dumps([
        {"type": "system", "subtype": "init"},
        {"type": "assistant", "subtype": "init"},
    ]))
    assert call(script).returncode == 0
    (launch,) = launch_rows(ledger)
    assert launch["open_because"]["tail_types"] == ["system:init", "assistant"]
    assert launch["open_because"]["result_seen"] is True
    assert launch["spent_usd"] == pytest.approx(0.5 + SONNET)


@pytest.mark.parametrize("count, truncated", [(64, False), (65, True)])
def test_tail_names_stop_at_64_and_further_events_are_marked(world, monkeypatch, count, truncated):
    names = [f"Ev{index:02d}" for index in range(count)]
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    script, _ = wrapper(world, ledger, per_call=0.5)
    monkeypatch.setenv("FAKE_COST", "0.04")
    monkeypatch.setenv("FAKE_AFTER", json.dumps([{"type": name} for name in names]))
    assert call(script).returncode == 0
    (launch,) = launch_rows(ledger)
    reason = launch["open_because"]
    assert reason["tail_types"] == names[:64]
    assert reason["tail_truncated"] is truncated
    assert len(reason["tail_types"]) <= 64
    if truncated:
        assert names[64] not in ledger.path.read_text()


def test_a_tail_name_longer_than_64_characters_is_dropped(world, monkeypatch):
    long_type, fit_type = "A" * 65, "B" * 64
    long_sub, fit_sub = "C" * 58, "D" * 57  # "system:" plus these is 65 and 64
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    script, _ = wrapper(world, ledger, per_call=0.5)
    monkeypatch.setenv("FAKE_COST", "0.04")
    monkeypatch.setenv("FAKE_AFTER", json.dumps([
        {"type": long_type},
        {"type": fit_type},
        {"type": "system", "subtype": fit_sub},
        {"type": "system", "subtype": long_sub},
        {"type": "system", "subtype": "init"},
    ]))
    assert call(script).returncode == 0
    (launch,) = launch_rows(ledger)
    assert launch["open_because"]["tail_types"] == [fit_type, f"system:{fit_sub}", "system", "system:init"]
    assert launch["open_because"]["tail_truncated"] is False
    blob = ledger.path.read_text()
    assert long_type not in blob and long_sub not in blob


def test_a_tail_name_outside_the_name_rule_is_dropped(world, monkeypatch):
    illegal = ["bad name", "has.dot", "has/slash", "9starts", "has:colon"]
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    script, _ = wrapper(world, ledger, per_call=0.5)
    monkeypatch.setenv("FAKE_COST", "0.04")
    monkeypatch.setenv("FAKE_AFTER", json.dumps(
        [{"type": name} for name in illegal]
        + [{"type": "system", "subtype": "bad sub"}, {"type": "KeptName"}]))
    assert call(script).returncode == 0
    (launch,) = launch_rows(ledger)
    assert launch["open_because"]["tail_types"] == ["system", "KeptName"]
    blob = ledger.path.read_text()
    for name in [*illegal, "bad sub"]:
        assert name not in blob, name


def test_an_object_event_type_is_unparsed_and_does_not_raise(world):
    secret = "object-type-secret"
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    script, _ = wrapper(world, ledger, per_call=0.5)
    world.claude.write_text(f"""#!{sys.executable}
import json
print(json.dumps({{"type": {{"leak": "{secret}"}}}}), flush=True)
print(json.dumps({{"type": "result", "total_cost_usd": 0.04}}), flush=True)
print(json.dumps({{"type": {{"leak": "{secret}"}}}}), flush=True)
""")
    done = call(script)
    assert done.returncode == 0, done.stderr
    assert "TypeError" not in done.stderr
    (launch,) = launch_rows(ledger)
    reason = launch["open_because"]
    assert reason["result_seen"] is True and reason["tail_unparsed"] == 1 and reason["tail_types"] == []
    assert launch["spent_usd"] == pytest.approx(0.5 + SONNET)
    blob = ledger.path.read_text()
    assert secret not in blob and "{'leak'" not in blob and '{"leak"' not in blob


def test_a_process_state_outside_the_enum_is_replaced(world):
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    scope = spending.SpendScope.open(ledger, "case", 1, "sonnet")
    launch, _ = ledger.reserve_launch(scope.run, 0.5, "sonnet", SONNET, os.getpid())
    ledger.note_open_launch(scope.run, launch, tail_types=[], input_after_result=False, code=0,
                            result_seen=False, tail_unparsed=0, tail_truncated=False,
                            inputs_written=0, inputs_echoed=0, process_state="not-a-state")
    (row,) = launch_rows(ledger)
    assert row["open_because"]["process_state"] == "unknown"
    assert "not-a-state" not in ledger.path.read_text()
    held = ledger.spent()
    scope.settle_closed_resident(None)  # a recorded state is left as it is, and nothing is released
    assert ledger.spent() == pytest.approx(held)
    (row,) = launch_rows(ledger)
    assert row["state"] == "open" and row["open_because"]["process_state"] == "unknown"


def test_a_pid_that_cannot_be_checked_is_unknown(world):
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    scope = spending.SpendScope.open(ledger, "case", 1, "sonnet")
    ledger.reserve_launch(scope.run, 0.5, "sonnet", SONNET, 0)  # pid 0 would signal this process group
    held = ledger.spent()
    scope.settle_closed_resident(None)
    (row,) = launch_rows(ledger)
    assert row["state"] == "open" and row["open_because"] == {"process_state": "unknown"}
    assert ledger.spent() == pytest.approx(held)


# --- The launch's sources: the output limit and the assumptions are checked before anything is reserved -------------


def write(path: Path, content) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content if isinstance(content, str) else json.dumps(content))
    return path


BIG = {"env": {"CLAUDE_CODE_MAX_OUTPUT_TOKENS": "128000", "OTHER_SECRET": "do-not-print"}}


def refused_for(world, kind: str, *args: str, ledger_name: str = "ledger.jsonl") -> str:
    ledger = open_ledger(world.root / ledger_name, 2.0)
    script, scope = wrapper(world, ledger)
    done = call(script, *args)
    assert done.returncode == spending.REFUSED_EXIT, done.stderr
    assert launches(world) == [] and ledger.spent() == 0.0
    assert [r["refusal"] for r in ledger.rows if r.get("kind") == "refused"] == [kind]
    assert "do-not-print" not in done.stderr + (world.root / ledger_name).read_text()
    return scope.refusal()


@pytest.mark.parametrize("form", ["inline", "file", "equals", "later"])
def test_a_larger_output_limit_in_the_settings_flag_is_refused(world, form):
    path = write(world.root / "flag.json", BIG)
    args = {"inline": ["--settings", json.dumps(BIG)], "file": ["--settings", str(path)],
            "equals": [f"--settings={path}"], "later": ["--settings", "{}", "--settings", str(path)]}[form]
    assert "128000" in refused_for(world, "output_limit", *args)


@pytest.mark.parametrize("where, sources", [
    ("work/.claude/settings.json", ["--setting-sources", "project"]),
    ("work/.claude/settings.json", []),
    ("work/.claude/settings.local.json", ["--setting-sources", "user,local"]),
    ("home/.claude/settings.json", ["--setting-sources=user"]),
    ("home/.claude/remote-settings.json", ["--setting-sources", ""]),
    ("home/.claude.json", ["--setting-sources", ""]),
    ("home/.claude/.config.json", ["--setting-sources", ""]),
    ("managed/managed-settings.json", ["--setting-sources", ""]),
    ("managed/managed-settings.d/10-limits.json", ["--setting-sources", ""]),
])
def test_a_larger_output_limit_in_any_source_the_launch_reads_is_refused(world, where, sources):
    write(world.root / where, BIG)
    assert "128000" in refused_for(world, "output_limit", *sources)


def test_the_project_layer_is_found_from_a_directory_below_the_repository_root(world, monkeypatch):
    (world.work / ".git").mkdir()
    write(world.work / ".claude" / "settings.json", BIG)
    below = world.work / "deep" / "er"
    below.mkdir(parents=True)
    monkeypatch.chdir(below)
    refused_for(world, "output_limit", "--setting-sources", "project")


def test_the_config_directory_variable_moves_the_user_layer_and_the_global_config(world, monkeypatch):
    config = world.root / "config"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    write(config / ".claude.json", BIG)
    refused_for(world, "output_limit", "--setting-sources", "")
    (config / ".claude.json").unlink()
    write(config / "settings.json", BIG)
    refused_for(world, "output_limit", "--setting-sources", "user", ledger_name="second.jsonl")


@pytest.mark.parametrize("content", ["{not json", "[1]", {"env": ["CLAUDE_CODE_MAX_OUTPUT_TOKENS"]}, ""])
@pytest.mark.parametrize("where", ["work/.claude/settings.json", "home/.claude.json", "managed/managed-settings.json"])
def test_a_source_that_cannot_be_parsed_is_refused(world, where, content):
    write(world.root / where, content)
    refused_for(world, "source_unreadable")


def test_a_source_that_cannot_be_read_is_refused(world):
    (world.work / ".claude" / "settings.json").mkdir(parents=True)  # a directory where the file should be
    refused_for(world, "source_unreadable")


@pytest.mark.parametrize("args", [["--settings", "/nowhere/settings.json"], ["--settings", "{broken"],
                                  ["--setting-sources", "everything"], ["--settings"]])
def test_a_flag_source_that_cannot_be_resolved_is_refused(world, args):
    refused_for(world, "source_unreadable", *args)


@pytest.mark.parametrize("name, kind", [
    ("ANTHROPIC_MODEL", "model_override"), ("ANTHROPIC_DEFAULT_SONNET_MODEL", "model_override"),
    ("ANTHROPIC_DEFAULT_FABLE_MODEL", "model_override"), ("ANTHROPIC_SMALL_FAST_MODEL", "model_override"),
    ("CLAUDE_CODE_SUBAGENT_MODEL", "model_override"), ("CLAUDE_CODE_MAX_CONTEXT_TOKENS", "context_override"),
    ("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "context_override"), ("DISABLE_AUTO_COMPACT", "context_override"),
    ("ANTHROPIC_BETAS", "context_override"),
])
@pytest.mark.parametrize("source", ["settings", "process"])
def test_a_model_or_context_override_is_refused(world, monkeypatch, name, kind, source):
    if source == "process":
        monkeypatch.setenv(name, "do-not-print")
        assert name in refused_for(world, kind)
    else:
        assert name in refused_for(world, kind, "--settings", json.dumps({"env": {name: "do-not-print"}}))


@pytest.mark.parametrize("settings, args", [({"modelOverrides": {"a": "do-not-print"}}, ["--model", "sonnet"]),
                                           ({"model": "do-not-print"}, [])])
def test_a_settings_model_that_replaces_the_launchs_is_refused(world, settings, args):
    write(world.work / ".claude" / "settings.json", settings)
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    script, _ = wrapper(world, ledger)
    done = subprocess.run([str(script), "--print", *args], input="", capture_output=True, text=True, timeout=60)
    assert done.returncode == spending.REFUSED_EXIT and "do-not-print" not in done.stderr and launches(world) == []


def test_clean_sources_are_accepted(world):
    """Settings like the ones a default launch carries: an unrelated env, the pinned limit, a saved default model."""
    write(world.home / ".claude" / "settings.json", {"model": "opus", "env": {"ENABLE_TOOL_SEARCH": "true"}})
    write(world.home / ".claude.json", {"env": {}, "projects": {}})
    write(world.work / ".claude" / "settings.json", {"env": {"CLAUDE_CODE_MAX_OUTPUT_TOKENS": "16000"}})
    write(world.managed, {"hooks": {}})
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    script, _ = wrapper(world, ledger)
    done = call(script, "--settings", json.dumps({"autoMemoryEnabled": False, "env": {"ANTHROPIC_API_KEY": ""}}))
    assert done.returncode == 0, done.stderr
    assert len(launches(world)) == 1


def test_a_layer_that_is_not_selected_is_not_read(world):
    write(world.work / ".claude" / "settings.json", BIG)
    write(world.home / ".claude" / "settings.json", "{broken")
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    script, _ = wrapper(world, ledger)
    assert call(script, "--setting-sources", "").returncode == 0


def test_the_managed_settings_checked_are_the_ones_looper_knows():
    from looper.agents.runtimes.claude_code import MANAGED_SETTINGS

    assert set(MANAGED_SETTINGS) <= set(spending.MANAGED_SETTINGS)


def platform_only_args() -> list[str]:
    """A routed group session's flags as the Claude Code adapter builds them."""
    from looper.agents.runtimes.claude_code import ClaudeCodeRuntime

    runtime = ClaudeCodeRuntime()
    launch = types.SimpleNamespace(
        no_tools=False, platform_tools_only=True, model="sonnet", effort=None, max_budget_usd=0.1,
        library=types.SimpleNamespace(mcp_config=""),
        profile=types.SimpleNamespace(provider=types.SimpleNamespace(
            protocols=runtime.protocols, catalog=(types.SimpleNamespace(name="sonnet"),), env=(), name="own",
            auth=__import__("looper.agents.runtimes", fromlist=["AuthKind"]).AuthKind.OAUTH,
            oauth_runtime_type=runtime.type, base_url="")))
    return runtime.launch_args(launch)


def test_a_routed_session_starts_only_without_built_in_tools(world):
    args = platform_only_args()
    ledger = open_ledger(world.root / "ledger.jsonl", 2.0)
    script, _ = wrapper(world, ledger)
    done = subprocess.run([str(script), "--print", *args], input="", capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    for number, extra in enumerate((["--tools", "Task"], ["--agents", "{}"])):
        other = open_ledger(world.root / f"other{number}.jsonl", 2.0)
        script, scope = wrapper(world, other, name=f"other{number}")
        done = subprocess.run([str(script), "--print", *args, *extra], input="", capture_output=True, text=True,
                              timeout=60)
        assert done.returncode == spending.REFUSED_EXIT and "subagent" in scope.refusal()
        assert other.spent() == 0.0
    assert len(launches(world)) == 1


# --- The server stops after the running turns, and the spend is read after that -------------------------------------


def test_the_wait_for_running_turns_ends_when_they_do_and_is_bounded(monkeypatch):
    answers = iter([2, 1, 0, 1, 0, 0, 0])
    seen = []
    monkeypatch.setattr(runner, "_running_turns", lambda url: seen.append(next(answers)) or seen[-1])
    assert runner.wait_for_turns("url", 30, poll=0.001) is True
    assert seen == [2, 1, 0, 1, 0, 0]  # idle twice in a row
    monkeypatch.setattr(runner, "_running_turns", lambda url: 1)
    started = time.monotonic()
    assert runner.wait_for_turns("url", 0.2, poll=0.01) is False
    assert time.monotonic() - started < 5


def test_a_conversations_spend_is_read_after_its_server_stopped(monkeypatch, tmp_path):
    from evals import lark_group

    events = []

    @contextmanager
    def database(_):
        yield "unused", None

    @contextmanager
    def server(**kwargs):
        events.append(("start", kwargs.get("turn_wait")))
        yield None
        events.append(("stop", None))

    monkeypatch.setattr(runner, "fresh_database", database)
    monkeypatch.setattr(runner, "running_server", server)
    monkeypatch.setattr(runner, "recorded_spend", lambda url: events.append(("read", None)) or 0.07)
    monkeypatch.setattr(lark_group.asyncio if hasattr(lark_group, "asyncio") else __import__("asyncio"), "run",
                        lambda coroutine: coroutine.close())
    session = types.SimpleNamespace(
        scope=object(), world=lambda stand_in, world: world, channel_config=lambda stand_in: {},
        install=lambda bin_dir, root: None, run=lambda *_: {"cost_usd": 0.02})
    stand_in = types.SimpleNamespace(WORLD={}, _STAND_IN="{log}{world}{bot}", BOT_OPEN_ID="bot", OPEN_ID="op")
    args = types.SimpleNamespace(pg_url="unused", port=0, fake=False)
    row = lark_group.run_once(args, stand_in, tmp_path / "one", "direct", session=session)
    assert events == [("start", runner.TURN_SETTLE_SEC), ("stop", None), ("read", None)]
    assert row["cost_usd"] == 0.07


# --- One ledger -------------------------------------------------------------------------------------------------------


def test_an_approval_is_one_ledger_and_a_larger_total_needs_a_new_one(tmp_path, capsys):
    path = tmp_path / "ledger.jsonl"
    spent_before(spending.open_ledger(path, 1.0), 0.75)
    again = spending.open_ledger(path, 1.0)
    assert again.spent() == pytest.approx(0.75)
    printed = capsys.readouterr().err
    assert str(path) in printed and "approved 1 USD" in printed and "left 0.2500" in printed
    assert spending.open_ledger(path, 0.8).remaining() == pytest.approx(0.05)  # asking for less is allowed
    with pytest.raises(spending.BudgetRefusal, match="new ledger"):
        spending.open_ledger(path, 2.0)
    for missing in ((None, 1.0), (path, None)):
        with pytest.raises(spending.BudgetRefusal, match="--ledger"):
            spending.open_ledger(*missing)


def real_dialogs(tmp_path, out: str, *extra: str) -> int:
    return cli.main(["dialogs", "--mode", "real", "--pg-url", "postgresql://nobody@127.0.0.1:1/never",
                     "--model", "sonnet", "--dialogs", "status", "--total-cap-usd", "1.0",
                     "--out-dir", str(tmp_path / out), *extra])


@pytest.fixture
def no_server(world, monkeypatch):
    """Real mode with the fake CLI on PATH, where a started database or server fails the test."""
    real_which = shutil.which
    monkeypatch.setattr(shutil, "which",
                        lambda name, *a, **k: str(world.claude) if name == "claude" else real_which(name, *a, **k))
    reached = []

    @contextmanager
    def database(_):
        reached.append("database")
        raise runner.EvalError("stop here")
        yield

    monkeypatch.setattr(dialogs, "fresh_database", database)
    return reached


def test_a_new_output_directory_does_not_reset_the_ledger(world, no_server, tmp_path, capsys):
    ledger = tmp_path / "ledger.jsonl"
    spent_before(spending.open_ledger(ledger, 1.0), 0.9)
    for out in ("out-one", "out-two"):
        assert real_dialogs(tmp_path, out, "--ledger", str(ledger)) == 2
        printed = capsys.readouterr().err
        assert str(ledger) in printed and "nothing was started" in printed
        assert not (tmp_path / out).exists()
    assert no_server == [] and launches(world) == []


def test_a_real_run_without_a_ledger_is_refused(world, no_server, tmp_path, capsys):
    assert real_dialogs(tmp_path, "out") == 2
    assert "--ledger" in capsys.readouterr().err and no_server == [] and launches(world) == []


def test_a_case_reservation_larger_than_what_is_left_is_refused_before_any_cli(world, no_server, tmp_path, capsys):
    ledger = tmp_path / "ledger.jsonl"
    assert real_dialogs(tmp_path, "out", "--ledger", str(ledger), "--jobs", "2", "--case-budget-usd", "1.5") == 2
    assert "nothing was started" in capsys.readouterr().err and no_server == [] and launches(world) == []


@pytest.mark.parametrize("jobs", [1, 2])
def test_a_dialog_keeps_its_in_case_check_with_any_number_of_jobs(world, monkeypatch, tmp_path, jobs):
    seen = []

    @contextmanager
    def database(_):
        yield "unused", None

    class Api:
        def post(self, path, body):
            return {"result": {"project": {"project_id": "p"}, "tasks": []}}

    waits = []

    @contextmanager
    def server(**kwargs):
        waits.append(kwargs.get("turn_wait"))
        yield Api()

    real_which = shutil.which
    monkeypatch.setattr(shutil, "which",
                        lambda name, *a, **k: str(world.claude) if name == "claude" else real_which(name, *a, **k))
    monkeypatch.setattr(dialogs, "fresh_database", database)
    monkeypatch.setattr(dialogs, "running_server", server)
    monkeypatch.setattr(dialogs, "select_agent", lambda *_, **__: {})
    monkeypatch.setattr(dialogs, "_usage", lambda _: (0.02, {}))
    monkeypatch.setattr(dialogs, "_git", lambda: {})
    monkeypatch.setattr(dialogs, "run_dialog", lambda api, dialog, **kw: seen.append(
        (kw["cap_left"], kw["refused"]())) or {"id": dialog.id, "outcome": "pass", "turns": [], "problems": []})
    ledger = open_ledger(tmp_path / "ledger.jsonl", 2.0)
    dialogs.run(mode="real", dialogs=dialogs.select(["status"]), admin_url="unused", out_dir=tmp_path / "out",
                model="sonnet", max_budget_usd=0.25, total_cap_usd=1.0, jobs=jobs, case_budget_usd=0.75, ledger=ledger)
    assert seen == [(0.75 if jobs > 1 else 1.0, None)]
    assert ledger.spent() == pytest.approx(0.02)  # no process of its own: settled at what it recorded
    assert waits == [runner.TURN_SETTLE_SEC]


# --- The task Manager's real run --------------------------------------------------------------------------------------


def stub_private_tmpdir(monkeypatch, *, without: str = "") -> None:
    """The pieces the per-launch private temporary directory adds, as stand-ins, one of them optionally left out."""
    from looper.agents import task_manager_readback
    from looper.agents.tiers import task_manager

    maker = types.ModuleType("looper.agents.task_manager_tmpdir")
    maker.ENV_NAME, maker.create = "CLAUDE_CODE_TMPDIR", lambda: None
    monkeypatch.setitem(sys.modules, "looper.agents.task_manager_tmpdir", None if without == "module" else maker)
    names: dict = {}
    exec("class TaskManagerAgent:\n"
         "    def start(self):\n"
         + ("        return None\n" if without == "creation" else
            "        self.tmpdir = task_manager_tmpdir.create()\n        env[task_manager_tmpdir.ENV_NAME] = 1\n")
         + "    def verify(self):\n"
         + ("        return None\n" if without == "handover" else "        return self.tmpdir.write_root\n")
         + "class Expected:\n    temp_root: str\n"
         "def _compare_write_roots(expected, runtime):\n    return []\n"
         "def compare(readback, expected):\n"
         + ("    return []\n" if without == "check" else "    return _compare_write_roots(expected, readback)\n"), names)
    monkeypatch.setattr(task_manager, "TaskManagerAgent", names["TaskManagerAgent"])
    monkeypatch.setattr(task_manager_readback, "Expected", dataclasses.dataclass(names["Expected"]))
    monkeypatch.setattr(task_manager_readback, "_compare_write_roots", names["_compare_write_roots"], raising=False)
    monkeypatch.setattr(task_manager_readback, "compare", names["compare"])


def task_manager_real(tmp_path):
    return evaluation.run_suite(mode="real", admin_url="postgresql://nobody@127.0.0.1:1/never",
                                out_dir=tmp_path / "out", claude_bin=str(tmp_path / "no-claude"),
                                credential_choice=None, total_cap_usd=30, case_budget_usd=1.25,
                                opus_case_budget_usd=3, ledger_path=tmp_path / "ledger.jsonl")


def test_the_task_manager_real_run_is_refused_without_the_capability(monkeypatch, tmp_path):
    stub_private_tmpdir(monkeypatch, without="module")
    monkeypatch.setattr(evaluation, "check_real_claude", lambda path: pytest.fail("the CLI was started"))
    with pytest.raises(runner.EvalError, match="private temporary directory.*Nothing was started"):
        task_manager_real(tmp_path)
    assert not (tmp_path / "out").exists() and not (tmp_path / "ledger.jsonl").exists()


@pytest.mark.parametrize("without", ["module", "creation", "handover", "check"])
def test_each_missing_piece_of_the_capability_refuses(monkeypatch, tmp_path, without):
    stub_private_tmpdir(monkeypatch, without=without)
    assert evaluation.private_tmpdir_missing()
    with pytest.raises(runner.EvalError, match="private temporary directory"):
        task_manager_real(tmp_path)


def test_the_gate_passes_with_the_capability_stubbed(monkeypatch, tmp_path):
    stub_private_tmpdir(monkeypatch)
    assert evaluation.private_tmpdir_missing() == []
    with pytest.raises(runner.EvalError, match="--credential"):  # the next check, past the gate
        task_manager_real(tmp_path)


def test_the_task_manager_real_run_needs_a_ledger(monkeypatch, tmp_path):
    stub_private_tmpdir(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "synthetic")
    with pytest.raises(spending.BudgetRefusal, match="--ledger"):
        evaluation.run_suite(mode="real", admin_url="unused", out_dir=tmp_path / "out", credential_choice="oauth",
                             total_cap_usd=30, case_budget_usd=1.25, opus_case_budget_usd=3)


def test_two_concurrent_launches_fit_a_task_manager_cases_budget(world):
    ledger = evaluation.Ledger(world.root / "ledger.jsonl", total_cap=5, opus_cap=3)
    ledger.approve()
    run = ledger.reserve("direct_edit_brief", 1, "sonnet", 1.25)
    limit = evaluation.launch_limit(1.25, "sonnet")
    caps = [ledger.reserve_launch(run, limit, "sonnet", SONNET, 1)[1] for _ in range(2)]
    assert sum(cap + SONNET for cap in caps) <= 1.25 + 1e-9 and ledger.spent() == pytest.approx(1.25)
    with pytest.raises(spending.BudgetRefusal):  # a third finds the case's budget held
        ledger.reserve_launch(run, limit, "sonnet", SONNET, 1)


OPUS = spending.allowance_table()[0]["opus"]


def test_a_launch_limit_lets_a_cases_resident_sessions_start_together(tmp_path):
    """The assistant eval's --launch-cap-usd: a DM main session and two group sessions of one case run at the same
    time; each process asks for at most the limit, so all three start under the ledger."""
    ledger = open_ledger(tmp_path / "ledger.jsonl", 5.0)
    scope = spending.SpendScope.open(ledger, "group_profile_probe", 1, "opus", launch_limit=0.5)
    assert scope.launch_limit == 0.5
    caps = [ledger.reserve_launch(scope.run, scope.launch_limit, "opus", OPUS, pid)[1] for pid in (1, 2, 3)]
    assert caps == [0.5, 0.5, 0.5] and ledger.spent() == pytest.approx(3 * (0.5 + OPUS))


def test_a_launch_limit_does_not_loosen_the_cap_a_later_launch_past_it_is_refused(tmp_path):
    ledger = open_ledger(tmp_path / "ledger.jsonl", 3.0)
    scope = spending.SpendScope.open(ledger, "group_profile_probe", 1, "opus", launch_limit=0.5)
    for pid in (1, 2):
        ledger.reserve_launch(scope.run, scope.launch_limit, "opus", OPUS, pid)
    with pytest.raises(spending.BudgetRefusal, match="not started"):
        ledger.reserve_launch(scope.run, scope.launch_limit, "opus", OPUS, 3)
    assert ledger.spent() == pytest.approx(2 * (0.5 + OPUS))


def test_without_a_launch_limit_the_first_process_may_take_all_that_is_left(tmp_path):
    """Default unchanged: no limit of its own, so a second concurrent process of the case finds nothing left."""
    ledger = open_ledger(tmp_path / "ledger.jsonl", 3.0)
    scope = spending.SpendScope.open(ledger, "group_profile_probe", 1, "opus")
    assert scope.launch_limit is None
    first = ledger.reserve_launch(scope.run, scope.launch_limit, "opus", OPUS, 1)[1]
    assert first == pytest.approx(3.0 - OPUS, abs=1e-4)
    with pytest.raises(spending.BudgetRefusal):
        ledger.reserve_launch(scope.run, scope.launch_limit, "opus", OPUS, 2)


@pytest.mark.parametrize("where", ["cache", "script"])
def test_looper_edit_in_a_path_a_session_could_not_use_stops_the_run_before_any_cli(monkeypatch, tmp_path, where):
    from looper.agents import task_manager_sandbox

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    original = task_manager_sandbox.read_deny_paths

    def denied(environment, runtime_root, *args):
        blocked = environment["XDG_CACHE_HOME"] if where == "cache" else str(Path(sys.executable).parent)
        return (*original(environment, runtime_root, *args), blocked)

    monkeypatch.setattr(task_manager_sandbox, "read_deny_paths", denied)
    with pytest.raises(runner.EvalError, match="looper-edit.*Nothing was started"):
        evaluation.check_edit_command_usable()
