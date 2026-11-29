"""New asyncio.wait_for calls under looper/ fail, and the baseline cannot rot."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests.asyncio_wait_for_sites import (
    REPLACEMENT,
    BaselineEntry,
    CallSite,
    load_baseline,
    scan_package,
    violations,
)

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "looper"
BASELINE = ROOT / "tests" / "fixtures" / "asyncio_wait_for_baseline.txt"

# A change to either number is a new call or a reclassification.
STOP_OR_CANCEL = 84
PLAIN_TIMEOUT = 45

ALIASES = """\
import asyncio
import asyncio as aio
from asyncio import wait_for
from asyncio import wait_for as wf
from asyncio.tasks import wait_for as tasks_wait

async def direct():
    await asyncio.wait_for(pending, 1)

async def renamed_module():
    await aio.wait_for(pending, 1)

async def imported():
    await wait_for(pending, 1)

async def imported_alias():
    await wf(pending, 1)

async def submodule_alias():
    await tasks_wait(pending, 1)

async def assigned():
    bound = asyncio.wait_for
    await bound(pending, 1)

async def rebound_module():
    module = asyncio
    await module.wait_for(pending, 1)

async def getattr_form():
    await getattr(asyncio, "wait_for")(pending, 1)

async def imported_inside():
    from asyncio import wait_for as local_wait
    await local_wait(pending, 1)

async def uses_wait():
    await asyncio.wait({pending})
"""

STARRED = """\
from asyncio import *

async def starred():
    await wait_for(pending, 1)
"""

NOT_A_CALL = """\
# await asyncio.wait_for(pending, 1)
NOTE = "asyncio.wait_for"

async def mentioned():
    return NOTE
"""


def _direct_wait_for_calls(package: Path) -> int:
    """Calls written as ``asyncio.wait_for(...)``, ignoring aliases and strings."""
    found = 0
    for path in package.rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            func = getattr(node, "func", None)
            if (isinstance(node, ast.Call) and isinstance(func, ast.Attribute) and func.attr == "wait_for"
                    and isinstance(func.value, ast.Name) and func.value.id == "asyncio"):
                found += 1
    return found


def test_current_calls_match_the_baseline() -> None:
    sites = scan_package(PACKAGE, root=ROOT)
    entries = load_baseline(BASELINE)
    assert violations(sites, entries) == []
    assert len(sites) == len(entries) == STOP_OR_CANCEL + PLAIN_TIMEOUT
    assert sum(entry.kind == "stop-or-cancel-path" for entry in entries) == STOP_OR_CANCEL
    assert sum(entry.kind == "plain-timeout" for entry in entries) == PLAIN_TIMEOUT
    # The tree has no alias today, so the scanner's total is exactly the direct calls.
    assert len(sites) == _direct_wait_for_calls(PACKAGE)


def test_a_new_wait_for_call_is_refused(tmp_path: Path) -> None:
    package = tmp_path / "looper"
    package.mkdir()
    (package / "added.py").write_text(
        "import asyncio\nasync def added():\n    await asyncio.wait_for(pending, 1)\n",
        encoding="utf-8",
    )
    problems = violations(scan_package(package, root=tmp_path), [])
    assert problems == [f"looper/added.py:added:0: new asyncio.wait_for call; use {REPLACEMENT}"]


def test_import_aliases_of_wait_for_are_refused(tmp_path: Path) -> None:
    package = tmp_path / "looper"
    package.mkdir()
    (package / "aliases.py").write_text(ALIASES, encoding="utf-8")
    (package / "starred.py").write_text(STARRED, encoding="utf-8")
    (package / "not_a_call.py").write_text(NOT_A_CALL, encoding="utf-8")
    sites = scan_package(package, root=tmp_path)
    assert {site.function for site in sites} == {
        "direct", "renamed_module", "imported", "imported_alias", "submodule_alias",
        "assigned", "rebound_module", "getattr_form", "imported_inside", "starred",
    }
    problems = violations(sites, [])
    assert len(problems) == len(sites)
    assert all(REPLACEMENT in problem for problem in problems)
    assert all(site.path != "looper/not_a_call.py" for site in sites)


def test_an_extra_call_beside_the_baseline_is_refused() -> None:
    sites = scan_package(PACKAGE, root=ROOT)
    entries = load_baseline(BASELINE)
    extra = [*sites, CallSite("looper/agents/new_call.py", "fresh", 0)]
    problems = violations(extra, entries)
    assert problems == [f"looper/agents/new_call.py:fresh:0: new asyncio.wait_for call; use {REPLACEMENT}"]


def test_a_baseline_entry_whose_call_is_gone_fails() -> None:
    sites = scan_package(PACKAGE, root=ROOT)
    entries = load_baseline(BASELINE)
    gone = entries[0]
    missing = BaselineEntry("looper/agents/missing.py", "missing", 0, "plain-timeout")
    problems = violations(sites, [*entries, missing])
    assert problems == [f"{missing.path}:{missing.function}:{missing.index}: baseline {missing.kind} call is gone"]
    problems = violations([site for site in sites if site.key != gone.key], entries)
    assert f"{gone.path}:{gone.function}:{gone.index}: baseline {gone.kind} call is gone" in problems


def test_a_bad_baseline_row_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "baseline.txt"
    path.write_text("looper/a.py\tfn\t0\tnot-a-class\n", encoding="utf-8")
    with pytest.raises(ValueError, match="bad path, function or class"):
        load_baseline(path)
    path.write_text("looper/a.py\tfn\t0\tplain-timeout\nlooper/a.py\tfn\t0\tplain-timeout\n", encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        load_baseline(path)
