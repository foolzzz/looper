"""The real-mode evals' hard spending cap: one ledger, one cap function for every CLI launch, and the task Manager
real run's capability gate. Every ``claude`` here is a scripted program: nothing is paid and no real CLI runs."""

from __future__ import annotations

import dataclasses
import json
import shutil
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

SONNET = spending.overshoot_allowance(2.0, 10.0, 2.5, 4.0)

# Records its launch; with FAKE_HOLD it stays up until stdin closes; reports FAKE_COST (nothing with FAKE_SILENT) and
# exits FAKE_EXIT.
FAKE = f"""#!{sys.executable}
import json, os, sys
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write(json.dumps({{"args": sys.argv[1:], "max_output": os.environ.get("CLAUDE_CODE_MAX_OUTPUT_TOKENS")}}) + "\\n")
print(json.dumps({{"type": "system", "subtype": "init"}}), flush=True)
if os.environ.get("FAKE_HOLD"):
    sys.stdin.read()
if not os.environ.get("FAKE_SILENT"):
    print(json.dumps({{"type": "result", "total_cost_usd": float(os.environ.get("FAKE_COST", "0"))}}), flush=True)
sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
"""


@pytest.fixture
def world(tmp_path, monkeypatch):
    fake = tmp_path / "real-claude"
    fake.write_text(FAKE)
    fake.chmod(0o755)
    log = tmp_path / "launches.jsonl"
    monkeypatch.setenv("FAKE_LOG", str(log))
    for name in ("FAKE_HOLD", "FAKE_COST", "FAKE_EXIT", "FAKE_SILENT"):
        monkeypatch.delenv(name, raising=False)
    return types.SimpleNamespace(root=tmp_path, claude=fake, log=log)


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


def call(script: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([str(script), "--print", "--model", "sonnet", *args], input="", capture_output=True,
                          text=True, timeout=60)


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
    finally:
        out, _ = process.communicate(timeout=60)
    assert b'"total_cost_usd": 0.07' in out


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
    scope.settle(0.1, "error")  # an unclean case keeps what its processes reserved
    assert ledger.spent() == pytest.approx(0.07 + 0.5 + SONNET)


def test_a_process_that_fails_after_its_result_settles_one_request_above_it(world, monkeypatch):
    ledger = open_ledger(world.root / "ledger.jsonl", 3.0)
    script, _ = wrapper(world, ledger, per_call=0.5)
    monkeypatch.setenv("FAKE_COST", "0.07")
    monkeypatch.setenv("FAKE_EXIT", "1")
    assert call(script).returncode == 1
    assert ledger.spent() == pytest.approx(0.07 + SONNET)


def test_a_clean_case_releases_the_reservations_of_its_ended_processes(world, monkeypatch):
    ledger = open_ledger(world.root / "ledger.jsonl", 1.0)
    script, scope = wrapper(world, ledger, per_call=0.3)
    monkeypatch.setenv("FAKE_SILENT", "1")
    call(script)
    assert ledger.spent() == pytest.approx(0.3 + SONNET)
    scope.settle(0.05, "pass")
    assert ledger.spent() == pytest.approx(0.05)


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

    @contextmanager
    def server(**_):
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
    assert ledger.spent() == pytest.approx(0.02)  # the clean case settled at what it recorded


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
