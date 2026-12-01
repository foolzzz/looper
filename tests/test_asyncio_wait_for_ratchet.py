"""New asyncio.wait_for calls under looper/ fail, and the baseline cannot rot."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.asyncio_wait_for_sites import (
    REPLACEMENT,
    BaselineEntry,
    CallSite,
    direct_wait_for_calls,
    load_baseline,
    scan_package,
    violations,
)

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "looper"
BASELINE = ROOT / "tests" / "fixtures" / "asyncio_wait_for_baseline.txt"

# The baseline file is the only count. These forms must be named, not only counted.
MODULE_FORMS = [
    (
        "import asyncio\nasync def chained():\n    await asyncio.tasks.wait_for(pending, 1)\n",
        "chained",
    ),
    (
        "import asyncio.tasks as t\nasync def aliased_tasks():\n    await t.wait_for(pending, 1)\n",
        "aliased_tasks",
    ),
    (
        "from asyncio import tasks\nasync def imported_tasks():\n    await tasks.wait_for(pending, 1)\n",
        "imported_tasks",
    ),
    (
        "import asyncio.futures\nasync def parent_from_submodule():\n    await asyncio.wait_for(pending, 1)\n",
        "parent_from_submodule",
    ),
    (
        "import asyncio.tasks\nasync def dotted_import():\n    await asyncio.tasks.wait_for(pending, 1)\n",
        "dotted_import",
    ),
    (
        "from asyncio import tasks as taskmod\nasync def from_as():\n    await taskmod.wait_for(pending, 1)\n",
        "from_as",
    ),
    (
        "import asyncio as aio\nasync def renamed_chain():\n    await aio.tasks.wait_for(pending, 1)\n",
        "renamed_chain",
    ),
    (
        "import asyncio\nsub = asyncio.tasks\nasync def assigned_tasks():\n    await sub.wait_for(pending, 1)\n",
        "assigned_tasks",
    ),
]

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


def test_current_calls_match_the_baseline() -> None:
    # scan_package caches this package for the process, so the other checks do not walk it again.
    sites = scan_package(PACKAGE, root=ROOT)
    entries = load_baseline(BASELINE)
    assert violations(sites, entries) == []
    assert len(sites) == len(entries)
    # The tree has no other spelling today, so the scanner's total is the direct calls.
    assert len(sites) == direct_wait_for_calls(PACKAGE, root=ROOT)


@pytest.mark.parametrize("source, function", MODULE_FORMS, ids=[item[1] for item in MODULE_FORMS])
def test_a_module_qualified_wait_for_call_is_named(tmp_path: Path, source: str, function: str) -> None:
    package = tmp_path / "looper"
    package.mkdir()
    (package / "added.py").write_text(source, encoding="utf-8")
    problems = violations(scan_package(package, root=tmp_path), [])
    assert problems == [f"looper/added.py:{function}:0: new asyncio.wait_for call; use {REPLACEMENT}"]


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
