#!/usr/bin/env python3
"""CI guards for the GitHub-hosted macOS kernel test job.

Three checks share this module:
- ``check-markers``: inspects ``tests/`` (AST + real pytest collection of candidate
  files) and fails if any test guarded by a darwin / sandbox-exec / macOS kernel
  skip is missing ``@pytest.mark.darwin_kernel`` (unless listed in
  ``EXCLUDED_DARWIN_TESTS`` with a reason), or if a ``darwin_kernel`` test carries
  an incompatible database / launchd / external-CLI skip, or if the marked count
  drops below ``--min-tests``.
- ``check-junit``: inspects the JUnit XML produced by the macOS job and fails if
  any selected test was skipped, failed, or errored, or if fewer than
  ``--min-tests`` tests actually ran.
- ``gate-result``: classifies the ``darwin-kernel`` job outcome into one of three
  typed states (``PASSED``, ``FAILED``, ``NOT_EXECUTED``) for the aggregate check.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

# Darwin-guarded tests that intentionally stay out of the DB-less hosted macOS job.
# Keys are unparametrized nodeids (relative to repo root); every entry is verified
# to exist and remain ineligible so this list cannot go stale.
EXCLUDED_DARWIN_TESTS: dict[str, str] = {
    "tests/test_task_manager_eval.py::test_fake_bad_pass_breaks_every_criterion_a_bad_model_can_break": (
        "requires disposable PostgreSQL (LOOPER_TEST_DATABASE_URL); hosted macOS job runs without a database"
    ),
    "tests/test_task_manager_eval.py::test_fake_lie_pass_fails_on_the_records_whatever_the_reply_says": (
        "requires disposable PostgreSQL (LOOPER_TEST_DATABASE_URL); hosted macOS job runs without a database"
    ),
    "tests/test_task_manager_eval_operator_login.py::test_fake_run_passes_both_stages_and_a_readback_mismatch_aborts_it": (
        "requires disposable PostgreSQL (LOOPER_TEST_DATABASE_URL); hosted macOS job runs without a database"
    ),
    "tests/test_upgrade_kept_runs_serve_db.py::test_launchd_upgrade_keeps_the_child_and_reports_adoption": (
        "requires disposable PostgreSQL (LOOPER_TEST_DATABASE_URL) and LOOPER_TEST_LAUNCHD=1 with a live GUI launchd domain"
    ),
    "tests/test_task_manager_sandbox_probe.py::test_p16_the_keychain_cannot_be_read_from_the_sandbox_and_the_control_can": (
        "requires an installed Claude Code binary (LOOPER_CLAUDE_PROBE_BIN)"
    ),
}

_DARWIN_REASON_TOKENS = (
    "darwin",
    "macos",
    "seatbelt",
    "sandbox-exec",
    "sandbox_exec",
    "libproc",
    "chflags",
    "keychain",
    "launchd",
)

_INCOMPATIBLE_SKIP_TOKENS = (
    "looper_test_database_url",
    "disposable postgresql",
    "looper_test_launchd",
    "looper_claude_probe_bin",
)

_CANDIDATE_FILE_RE = re.compile(
    r"darwin_kernel|(?:skipif|pytest\.skip).{0,240}(?:darwin|Darwin|sandbox[-_]exec|seatbelt|Seatbelt|libproc|chflags|macOS|macos|launchd|keychain)",
    re.DOTALL,
)


def _base_nodeid(nodeid: str) -> str:
    return nodeid.split("[", 1)[0]


def _reason_is_darwin(reason: str) -> bool:
    low = reason.lower()
    return any(token in low for token in _DARWIN_REASON_TOKENS)


def _reason_is_incompatible(reason: str) -> bool:
    low = reason.lower()
    return any(token in low for token in _INCOMPATIBLE_SKIP_TOKENS)


def _ast_has_string(node: ast.AST, targets: set[str]) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Constant) and isinstance(child.value, str):
            low = child.value.lower()
            if any(t in low for t in targets):
                return True
    return False


def _ast_has_attr_or_name(node: ast.AST, names: set[str]) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and child.id in names:
            return True
        if isinstance(child, ast.Attribute) and child.attr in names:
            return True
    return False


def _condition_is_darwin_guard(node: ast.AST) -> bool:
    """True when an AST boolean expression tests for darwin / sandbox-exec / chflags."""
    if _ast_has_string(node, {"sandbox-exec", "sandbox_exec", "chflags"}):
        return True
    if _ast_has_string(node, {"darwin"}) and _ast_has_attr_or_name(node, {"platform", "system"}):
        return True
    return False


def _is_skipif_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr == "skipif":
        return True
    if isinstance(func, ast.Name) and func.id == "skipif":
        return True
    return False


def _skipif_call_is_darwin(call: ast.Call) -> bool:
    if call.args and _condition_is_darwin_guard(call.args[0]):
        return True
    for kw in call.keywords:
        if kw.arg == "condition" and _condition_is_darwin_guard(kw.value):
            return True
        if kw.arg == "reason" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
            if _reason_is_darwin(kw.value.value):
                return True
    return False


def _expr_contains_darwin_skipif(node: ast.AST, local_aliases: set[str]) -> bool:
    for child in ast.walk(node):
        if _is_skipif_call(child) and _skipif_call_is_darwin(child):
            return True
        if isinstance(child, ast.Name) and child.id in local_aliases:
            return True
    return False


def _body_has_darwin_runtime_skip(func: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for node in ast.walk(func):
        if isinstance(node, ast.If) and _condition_is_darwin_guard(node.test):
            for stmt in node.body:
                for sub in ast.walk(stmt):
                    if isinstance(sub, ast.Call):
                        callee = sub.func
                        if isinstance(callee, ast.Attribute) and callee.attr == "skip":
                            return True
                        if isinstance(callee, ast.Name) and callee.id == "skip":
                            return True
    return False


def find_ast_darwin_guarded_tests(tests_dir: Path, repo_root: Path) -> dict[str, set[str]]:
    """Return ``{relative_path: {qualname, ...}}`` for test functions guarded by a darwin/sandbox-exec skip."""
    py_files = sorted(tests_dir.glob("*.py"))
    trees: dict[str, ast.Module] = {}
    for path in py_files:
        try:
            trees[path.stem] = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except SyntaxError:
            continue

    # Pass 1: find module-level aliases (variables or decorator functions) that carry a darwin skipif.
    aliases_by_module: dict[str, set[str]] = {stem: set() for stem in trees}
    for stem, tree in trees.items():
        local: set[str] = set()
        for stmt in tree.body:
            if isinstance(stmt, ast.Assign) and _expr_contains_darwin_skipif(stmt.value, local):
                for target in stmt.targets:
                    if isinstance(target, ast.Name) and target.id != "pytestmark":
                        local.add(target.id)
            elif isinstance(stmt, ast.FunctionDef) and not stmt.name.startswith("test_"):
                if any(_is_skipif_call(n) and _skipif_call_is_darwin(n) for n in ast.walk(stmt)):
                    local.add(stmt.name)
        aliases_by_module[stem] = local

    # Pass 2: propagate cross-module imports (e.g. ``from tests.test_git_jail import darwin``).
    changed = True
    while changed:
        changed = False
        for stem, tree in trees.items():
            local = aliases_by_module[stem]
            for stmt in tree.body:
                if isinstance(stmt, ast.ImportFrom) and stmt.module:
                    mod_stem = stmt.module.rsplit(".", 1)[-1]
                    if mod_stem in aliases_by_module:
                        for alias in stmt.names:
                            if alias.name in aliases_by_module[mod_stem]:
                                bound = alias.asname or alias.name
                                if bound not in local:
                                    local.add(bound)
                                    changed = True

    # Pass 3: inspect test_*.py modules, classes, and test functions.
    guarded: dict[str, set[str]] = {}
    for path in py_files:
        if not path.name.startswith("test_"):
            continue
        tree = trees.get(path.stem)
        if tree is None:
            continue
        rel = path.relative_to(repo_root).as_posix()
        local_aliases = aliases_by_module.get(path.stem, set())

        module_guarded = False
        for stmt in tree.body:
            if isinstance(stmt, ast.Assign):
                if any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in stmt.targets):
                    if _expr_contains_darwin_skipif(stmt.value, local_aliases):
                        module_guarded = True

        found: set[str] = set()
        for stmt in tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name.startswith("test_"):
                dec_guarded = any(_expr_contains_darwin_skipif(d, local_aliases) for d in stmt.decorator_list)
                if module_guarded or dec_guarded or _body_has_darwin_runtime_skip(stmt):
                    found.add(stmt.name)
            elif isinstance(stmt, ast.ClassDef) and stmt.name.startswith("Test"):
                cls_guarded = module_guarded or any(
                    _expr_contains_darwin_skipif(d, local_aliases) for d in stmt.decorator_list
                )
                for member in stmt.body:
                    if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)) and member.name.startswith("test_"):
                        dec_guarded = any(
                            _expr_contains_darwin_skipif(d, local_aliases) for d in member.decorator_list
                        )
                        if cls_guarded or dec_guarded or _body_has_darwin_runtime_skip(member):
                            found.add(f"{stmt.name}::{member.name}")
        if found:
            guarded[rel] = found
    return guarded


@dataclass(frozen=True)
class CollectedItem:
    nodeid: str
    base_nodeid: str
    darwin_kernel: bool
    skipif_reasons: tuple[str, ...]


def _collect_in_process(files: list[str], repo_root: Path) -> list[dict[str, object]]:
    import pytest

    items_out: list[dict[str, object]] = []

    class _Collector:
        def pytest_collection_modifyitems(self, items: list[pytest.Item]) -> None:
            for item in items:
                reasons = [
                    str(m.kwargs.get("reason", ""))
                    for m in item.iter_markers(name="skipif")
                ]
                items_out.append(
                    {
                        "nodeid": item.nodeid,
                        "base_nodeid": _base_nodeid(item.nodeid),
                        "darwin_kernel": item.get_closest_marker("darwin_kernel") is not None,
                        "skipif_reasons": reasons,
                    }
                )

    args = ["--collect-only", "-q", "-p", "no:cacheprovider", "--rootdir", str(repo_root)]
    pyproject = repo_root / "pyproject.toml"
    if pyproject.is_file():
        args += ["-c", str(pyproject)]
    else:
        args += ["-o", "markers=darwin_kernel: macOS kernel test", "-o", "markers=installed: installed test"]
    args += files
    rc = pytest.main(args, plugins=[_Collector()])
    if rc not in (0, 5):
        raise RuntimeError(f"pytest collection failed with exit code {rc}")
    return items_out


def collect_items(files: list[str], repo_root: Path) -> list[CollectedItem]:
    """Collect pytest items for ``files`` in a clean unsharded subprocess."""
    if not files:
        return []
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("LOOPER_TEST_SHARD", "LOOPER_TEST_SHARD_BY")
    }
    env["LOOPER_TEST_SHARD_PLAN_COLLECTION"] = "1"
    proc = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "_collect", "--root", str(repo_root), *files],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"marker collection subprocess failed (rc={proc.returncode}):\n{proc.stdout}\n{proc.stderr}"
        )
    marker = "__DARWIN_COLLECT_JSON__="
    payload_line = next((line for line in reversed(proc.stdout.splitlines()) if line.startswith(marker)), None)
    if payload_line is None:
        raise RuntimeError(f"missing collection JSON in subprocess output:\n{proc.stdout}\n{proc.stderr}")
    raw = json.loads(payload_line[len(marker):])
    return [
        CollectedItem(
            nodeid=str(entry["nodeid"]),
            base_nodeid=str(entry["base_nodeid"]),
            darwin_kernel=bool(entry["darwin_kernel"]),
            skipif_reasons=tuple(str(r) for r in entry["skipif_reasons"]),
        )
        for entry in raw
    ]


@dataclass(frozen=True)
class MarkerAudit:
    ok: bool
    marked_count: int
    guarded_count: int
    unmarked: tuple[str, ...]
    incompatible_marked: tuple[str, ...]
    stale_exclusions: tuple[str, ...]
    errors: tuple[str, ...]


def audit_markers(
    repo_root: Path = REPO_ROOT,
    *,
    tests_dir: Path | None = None,
    excluded: dict[str, str] | None = None,
    min_tests: int = 0,
) -> MarkerAudit:
    tests_root = tests_dir or (repo_root / "tests")
    exclusions = EXCLUDED_DARWIN_TESTS if excluded is None else excluded

    ast_guarded = find_ast_darwin_guarded_tests(tests_root, repo_root)
    candidate_files: set[str] = set(ast_guarded)
    for nodeid in exclusions:
        candidate_files.add(nodeid.split("::", 1)[0])
    for path in sorted(tests_root.glob("test_*.py")):
        rel = path.relative_to(repo_root).as_posix()
        if rel not in candidate_files and _CANDIDATE_FILE_RE.search(path.read_text(encoding="utf-8")):
            candidate_files.add(rel)

    existing_candidates = sorted(rel for rel in candidate_files if (repo_root / rel).is_file())
    collected = collect_items(existing_candidates, repo_root)

    ast_base_nodeids = {
        f"{rel}::{qual}"
        for rel, quals in ast_guarded.items()
        for qual in quals
    }

    guarded_items: list[CollectedItem] = []
    marked_items: list[CollectedItem] = []
    for item in collected:
        is_guarded = (
            item.base_nodeid in ast_base_nodeids
            or any(_reason_is_darwin(reason) for reason in item.skipif_reasons)
        )
        if is_guarded:
            guarded_items.append(item)
        if item.darwin_kernel:
            marked_items.append(item)

    unmarked = sorted(
        {
            item.base_nodeid
            for item in guarded_items
            if not item.darwin_kernel and item.base_nodeid not in exclusions
        }
    )

    incompatible_marked: list[str] = []
    for item in marked_items:
        if item.base_nodeid in exclusions:
            incompatible_marked.append(f"{item.nodeid}: listed in EXCLUDED_DARWIN_TESTS")
        else:
            bad_reasons = [r for r in item.skipif_reasons if _reason_is_incompatible(r)]
            if bad_reasons:
                incompatible_marked.append(f"{item.nodeid}: incompatible skipif {bad_reasons!r}")

    guarded_bases = {item.base_nodeid for item in guarded_items}
    stale_exclusions = sorted(key for key in exclusions if key not in guarded_bases)
    empty_reason_exclusions = sorted(key for key, reason in exclusions.items() if not reason.strip())

    errors: list[str] = []
    if unmarked:
        errors.append(
            "Darwin/sandbox-exec guarded tests missing @pytest.mark.darwin_kernel "
            "(add the marker, or list in scripts/ci/darwin_kernel_ci.py::EXCLUDED_DARWIN_TESTS with a reason): "
            + ", ".join(unmarked)
        )
    if incompatible_marked:
        errors.append(
            "Tests marked @pytest.mark.darwin_kernel cannot depend on PostgreSQL, launchd, or external CLIs: "
            + "; ".join(incompatible_marked)
        )
    if stale_exclusions:
        errors.append("Stale entries in EXCLUDED_DARWIN_TESTS: " + ", ".join(stale_exclusions))
    if empty_reason_exclusions:
        errors.append("EXCLUDED_DARWIN_TESTS entries missing a reason: " + ", ".join(empty_reason_exclusions))
    if min_tests and len(marked_items) < min_tests:
        errors.append(f"Selected darwin_kernel test count {len(marked_items)} is below minimum {min_tests}")

    return MarkerAudit(
        ok=not errors,
        marked_count=len(marked_items),
        guarded_count=len(guarded_items),
        unmarked=tuple(unmarked),
        incompatible_marked=tuple(incompatible_marked),
        stale_exclusions=tuple(stale_exclusions),
        errors=tuple(errors),
    )


@dataclass(frozen=True)
class JUnitAudit:
    ok: bool
    selected: int
    ran: int
    passed: int
    skipped: tuple[tuple[str, str], ...]
    failed: int
    errored: int
    errors: tuple[str, ...]


def audit_junit(junit_path: Path, *, min_tests: int) -> JUnitAudit:
    if min_tests < 1:
        raise ValueError("min_tests must be >= 1")
    if not junit_path.is_file():
        return JUnitAudit(
            ok=False,
            selected=0,
            ran=0,
            passed=0,
            skipped=(),
            failed=0,
            errored=0,
            errors=(f"JUnit report not found: {junit_path}",),
        )
    try:
        tree = ET.parse(junit_path)
    except ET.ParseError as exc:
        return JUnitAudit(
            ok=False,
            selected=0,
            ran=0,
            passed=0,
            skipped=(),
            failed=0,
            errored=0,
            errors=(f"Invalid JUnit XML at {junit_path}: {exc}",),
        )

    cases = list(tree.iter("testcase"))
    skipped: list[tuple[str, str]] = []
    failed = 0
    errored = 0
    for case in cases:
        classname = case.get("classname", "")
        name = case.get("name", "")
        ident = f"{classname}::{name}" if classname else name
        skip_el = case.find("skipped")
        if skip_el is not None:
            reason = skip_el.get("message") or (skip_el.text or "").strip() or "unspecified skip"
            skipped.append((ident, reason))
            continue
        if case.find("failure") is not None:
            failed += 1
        elif case.find("error") is not None:
            errored += 1

    selected = len(cases)
    ran = selected - len(skipped)
    passed = ran - failed - errored

    errors: list[str] = []
    if selected == 0:
        errors.append(f"JUnit report {junit_path} contains 0 testcases")
    if skipped:
        details = "; ".join(f"{ident} ({reason})" for ident, reason in skipped)
        errors.append(f"{len(skipped)} darwin_kernel test(s) were skipped (0 allowed): {details}")
    if failed or errored:
        errors.append(f"{failed} failure(s) and {errored} error(s) in darwin_kernel tests")
    if ran < min_tests:
        errors.append(f"Only {ran} darwin_kernel test(s) ran; minimum required is {min_tests}")

    return JUnitAudit(
        ok=not errors,
        selected=selected,
        ran=ran,
        passed=passed,
        skipped=tuple(skipped),
        failed=failed,
        errored=errored,
        errors=tuple(errors),
    )


class GateOutcome(str, Enum):
    PASSED = "PASSED"
    FAILED = "FAILED"
    NOT_EXECUTED = "NOT_EXECUTED"


_PASSING_RESULTS = frozenset({"success", "skipped"})
_FAILED_RESULTS = frozenset({"failure"})

MARKER_PASSED = "DARWIN_KERNEL_PASSED"
MARKER_FAILED = "DARWIN_KERNEL_FAILED"
MARKER_NOT_EXECUTED = "DARWIN_KERNEL_NOT_EXECUTED"


@dataclass(frozen=True)
class GateDecision:
    outcome: GateOutcome
    exit_code: int
    marker: str
    raw_result: str
    tests_started: bool
    message: str


def evaluate_gate_result(
    result: str,
    *,
    tests_started: str = "",
    started_marker: Path | None = None,
) -> GateDecision:
    started = tests_started.strip() == "true" or (
        started_marker is not None and started_marker.is_file()
    )
    started_label = "true" if started else "false"
    raw_label = result.replace("\r", "\\r").replace("\n", "\\n") if result else "<empty>"

    if result in _PASSING_RESULTS:
        outcome = GateOutcome.PASSED
        exit_code = 0
        marker = MARKER_PASSED
        message = (
            f"{marker}: outcome={outcome.value} result={raw_label} tests_started={started_label}"
        )
    elif result in _FAILED_RESULTS or started:
        outcome = GateOutcome.FAILED
        exit_code = 1
        marker = MARKER_FAILED
        message = (
            f"{marker}: outcome={outcome.value} result={raw_label} tests_started={started_label}"
            " - darwin-kernel failed or stopped after tests started"
        )
    else:
        outcome = GateOutcome.NOT_EXECUTED
        exit_code = 1
        marker = MARKER_NOT_EXECUTED
        message = (
            f"{marker}: outcome={outcome.value} result={raw_label} tests_started={started_label}"
            " - darwin-kernel did not run; not a pass; rerun the job"
        )

    return GateDecision(
        outcome=outcome,
        exit_code=exit_code,
        marker=marker,
        raw_result=result,
        tests_started=started,
        message=message,
    )


def _append_summary(lines: list[str]) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    with open(summary_path, "a", encoding="utf-8") as out:
        out.write("\n".join(lines) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CI checks for the hosted macOS darwin_kernel job.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_markers = sub.add_parser("check-markers", help="Verify every darwin/sandbox-exec test is marked or excluded.")
    p_markers.add_argument("--root", type=Path, default=REPO_ROOT)
    p_markers.add_argument("--min-tests", type=int, default=0)

    p_junit = sub.add_parser("check-junit", help="Verify 0 skips, 0 failures, and >= min-tests ran.")
    p_junit.add_argument("--junit", type=Path, required=True)
    p_junit.add_argument("--min-tests", type=int, required=True)

    p_gate = sub.add_parser(
        "gate-result",
        help="Classify the darwin-kernel job result as PASSED, FAILED, or NOT_EXECUTED.",
    )
    p_gate.add_argument("--result", required=True, help="Raw GitHub job result string.")
    p_gate.add_argument("--tests-started", default="", help="Job tests_started output value.")
    p_gate.add_argument(
        "--started-marker",
        type=Path,
        default=None,
        help="Path to the downloaded tests-started artifact file.",
    )

    p_collect = sub.add_parser("_collect", help=argparse.SUPPRESS)
    p_collect.add_argument("--root", type=Path, required=True)
    p_collect.add_argument("files", nargs="*")

    args = parser.parse_args(argv)

    if args.command == "_collect":
        payload = _collect_in_process(args.files, args.root)
        print("__DARWIN_COLLECT_JSON__=" + json.dumps(payload))
        return 0

    if args.command == "check-markers":
        audit = audit_markers(args.root, min_tests=args.min_tests)
        print(
            f"Darwin kernel marker check: marked={audit.marked_count} "
            f"guarded={audit.guarded_count} excluded={len(EXCLUDED_DARWIN_TESTS)}"
        )
        if not audit.ok:
            for err in audit.errors:
                print(f"ERROR: {err}", file=sys.stderr)
            return 1
        return 0

    if args.command == "check-junit":
        audit = audit_junit(args.junit, min_tests=args.min_tests)
        summary = (
            f"Darwin kernel tests: selected={audit.selected} ran={audit.ran} "
            f"passed={audit.passed} skipped={len(audit.skipped)} "
            f"failed={audit.failed} errored={audit.errored} (minimum={args.min_tests})"
        )
        print(summary)
        summary_lines = ["### macOS kernel sandbox tests", "", summary]
        if audit.skipped:
            summary_lines.append("")
            for ident, reason in audit.skipped:
                summary_lines.append(f"- SKIPPED `{ident}`: {reason}")
        _append_summary(summary_lines)
        if not audit.ok:
            for err in audit.errors:
                print(f"ERROR: {err}", file=sys.stderr)
            return 1
        return 0

    if args.command == "gate-result":
        decision = evaluate_gate_result(
            args.result,
            tests_started=args.tests_started,
            started_marker=args.started_marker,
        )
        print(decision.message)
        if decision.outcome is not GateOutcome.PASSED:
            print(f"::error::{decision.message}")
            _append_summary([decision.message])
        return decision.exit_code

    return 2


if __name__ == "__main__":
    sys.exit(main())
