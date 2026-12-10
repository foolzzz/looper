"""Tests for the CI shard budget diagnostics."""

import sys

import pytest

from scripts.ci.test_budget_ci import budget_lines, exhaustion_line, main


@pytest.mark.parametrize(
    ("status", "remaining", "elapsed", "exhausted"),
    [(124, 12, 12, True), (130, 11, 12, True), (124, 13, 12, False), (130, 13, 12, False),
     (124, 0, 12, False), (1, 12, 12, False), (0, 12, 12, False)],
)
def test_exhaustion_status(status, remaining, elapsed, exhausted):
    line = exhaustion_line(status, remaining, elapsed, "2/4")
    expected = f"TESTS_BUDGET_EXHAUSTED: remaining={remaining}s elapsed={elapsed}s shard=2/4"
    assert line == (expected if exhausted else None)


@pytest.mark.parametrize(("shard", "label"), [("2\n4", r"2\n4"), ("2\r4", r"2\r4")])
def test_exhaustion_label_stays_on_one_line(shard, label):
    assert exhaustion_line(124, 12, 12, shard) == (
        f"TESTS_BUDGET_EXHAUSTED: remaining=12s elapsed=12s shard={label}"
    )


def test_exhaustion_annotation_escapes_workflow_commands(monkeypatch, capsys, tmp_path):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setattr(sys, "argv", ["test_budget_ci.py", "after", "124", "12", "12", "2%0A4"])
    assert main() == 0
    marker = "TESTS_BUDGET_EXHAUSTED: remaining=12s elapsed=12s shard=2"
    assert capsys.readouterr().out.splitlines() == [
        marker + "%0A4",
        "::error::" + marker + "%250A4",
    ]
    assert summary.read_text() == marker + "%0A4\n"


@pytest.mark.parametrize(("remaining", "short"), [(959, True), (960, False)])
def test_budget_floor(remaining, short):
    lines = [f"Test budget: remaining={remaining}s setup=902s"]
    if short:
        lines.append(f"TESTS_BUDGET_SHORT: remaining={remaining}s floor=960s setup=902s")
    assert budget_lines(remaining, 960, 902) == lines
