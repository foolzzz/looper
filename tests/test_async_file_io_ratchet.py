"""New synchronous file IO in an ``async def`` under looper/ fails, and the allowlist cannot rot.

How to add an exception: there is no inline marker. The only way in is a reviewed change to
``tests/fixtures/async_file_io_allowlist.txt`` that adds a row with a reason a reviewer accepts.
Prefer fixing the call (``await asyncio.to_thread(...)``); fix changes delete rows.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.async_file_io_sites import (
    REPLACEMENT,
    AllowEntry,
    IoSite,
    load_allowlist,
    scan_package,
    violations,
)

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "looper"
ALLOWLIST = ROOT / "tests" / "fixtures" / "async_file_io_allowlist.txt"


def _scan_source(tmp_path: Path, source: str) -> list[IoSite]:
    package = tmp_path / "looper"
    package.mkdir(exist_ok=True)
    (package / "added.py").write_text(source, encoding="utf-8")
    return scan_package(package, root=tmp_path)


def test_current_sites_match_the_allowlist() -> None:
    sites = scan_package(PACKAGE, root=ROOT)
    entries = load_allowlist(ALLOWLIST)
    assert violations(sites, entries) == []
    assert len(sites) == len(entries)


def test_a_new_synchronous_open_in_an_async_def_is_refused(tmp_path: Path) -> None:
    sites = _scan_source(
        tmp_path,
        "async def added(path):\n    with open(path) as handle:\n        return handle.read()\n",
    )
    assert violations(sites, []) == [
        f"looper/added.py:added:open:0: new synchronous IO in async code; use {REPLACEMENT}"
    ]


def test_a_new_site_beside_the_real_allowlist_is_refused() -> None:
    sites = scan_package(PACKAGE, root=ROOT)
    entries = load_allowlist(ALLOWLIST)
    extra = [*sites, IoSite("looper/agents/new_module.py", "fresh", "open", 0)]
    assert violations(extra, entries) == [
        f"looper/agents/new_module.py:fresh:open:0: new synchronous IO in async code; use {REPLACEMENT}"
    ]


def test_an_allowlist_row_whose_call_is_gone_fails() -> None:
    sites = scan_package(PACKAGE, root=ROOT)
    entries = load_allowlist(ALLOWLIST)
    gone = entries[0]
    problems = violations([site for site in sites if site.key != gone.key], entries)
    assert problems == [f"{gone.label()}: allowlisted call is gone; remove it from the allowlist"]
    missing = AllowEntry("looper/agents/missing.py", "missing", "open", 0, "existing")
    assert violations(sites, [*entries, missing]) == [
        f"{missing.label()}: allowlisted call is gone; remove it from the allowlist"
    ]


FLAGGED = """\
import json
import os
import os as operating
import shutil
import subprocess
import tempfile
from os import replace
from pathlib import Path

async def every_form(path: Path, other):
    open(path)
    path.open()
    path.read_text()
    path.write_text("x")
    path.read_bytes()
    path.write_bytes(b"x")
    json.load(other)
    json.dump({}, other)
    os.open("p", 0)
    os.replace("a", "b")
    os.rename("a", "b")
    os.unlink("a")
    os.remove("a")
    operating.unlink("a")
    replace("a", "b")
    shutil.rmtree("a")
    shutil.copyfile("a", "b")
    subprocess.run(["true"])
    subprocess.check_output(["true"])
    subprocess.call(["true"])
    tempfile.mkdtemp()
    path.unlink()
    path.mkdir()
    list(path.iterdir())
    list(path.glob("*"))

class Holder:
    async def method(self, path: Path):
        path.read_text()
        os.unlink("a")
        os.unlink("b")
"""

EXPECTED_FLAGGED = [
    ("every_form", "open", 0),
    ("every_form", ".open", 0),
    ("every_form", ".read_text", 0),
    ("every_form", ".write_text", 0),
    ("every_form", ".read_bytes", 0),
    ("every_form", ".write_bytes", 0),
    ("every_form", "json.load", 0),
    ("every_form", "json.dump", 0),
    ("every_form", "os.open", 0),
    ("every_form", "os.replace", 0),
    ("every_form", "os.rename", 0),
    ("every_form", "os.unlink", 0),
    ("every_form", "os.remove", 0),
    ("every_form", "os.unlink", 1),
    ("every_form", "os.replace", 1),
    ("every_form", "shutil.rmtree", 0),
    ("every_form", "shutil.copyfile", 0),
    ("every_form", "subprocess.run", 0),
    ("every_form", "subprocess.check_output", 0),
    ("every_form", "subprocess.call", 0),
    ("every_form", "tempfile.mkdtemp", 0),
    ("every_form", ".unlink", 0),
    ("every_form", ".mkdir", 0),
    ("every_form", ".iterdir", 0),
    ("every_form", ".glob", 0),
    ("Holder.method", ".read_text", 0),
    ("Holder.method", "os.unlink", 0),
    ("Holder.method", "os.unlink", 1),
]


def test_every_listed_form_is_found_with_a_stable_index(tmp_path: Path) -> None:
    sites = _scan_source(tmp_path, FLAGGED)
    assert [(site.function, site.call, site.index) for site in sites] == EXPECTED_FLAGGED


SAFE = """\
import asyncio
import functools
import os
from pathlib import Path

def sync_helper(path: Path):
    path.read_text()
    open(path)
    os.unlink("a")

async def hops_to_a_thread(path: Path):
    await asyncio.to_thread(path.read_text)
    await asyncio.to_thread(lambda: path.write_text("x"))
    await asyncio.to_thread(os.replace, "a", "b")
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, functools.partial(open, path))

    def nested_sync():
        return open(path).read()

    await asyncio.to_thread(nested_sync)

async def spawns_a_child():
    return await asyncio.create_subprocess_exec("true")

async def mentions_only():
    note = "open(path) and os.unlink are strings here"  # open(path)
    return note, os.path.join("a", "b"), os.getcwd()

async def dict_get(mapping):
    return mapping.get("open")

def sync_outer():
    async def inner_async(path: Path):
        path.read_text()
    return inner_async
"""


def test_thread_hops_sync_helpers_and_non_io_calls_are_not_sites(tmp_path: Path) -> None:
    sites = _scan_source(tmp_path, SAFE)
    # The only hit is the async def nested in a sync def: it is a coroutine again.
    assert [(site.function, site.call) for site in sites] == [("sync_outer.inner_async", ".read_text")]


def test_a_nested_async_def_owns_its_calls(tmp_path: Path) -> None:
    sites = _scan_source(
        tmp_path,
        "async def outer(path):\n"
        "    async def inner():\n"
        "        path.read_text()\n"
        "    def sync():\n"
        "        async def deep():\n"
        "            path.read_bytes()\n"
        "        return deep\n"
        "    return inner, sync\n",
    )
    assert [(site.function, site.call) for site in sites] == [
        ("outer.inner", ".read_text"),
        ("outer.sync.deep", ".read_bytes"),
    ]


@pytest.mark.parametrize(
    "line, message",
    [
        ("a.py\tfn\topen\n", "expected path, function, call, index and reason"),
        ("a.py\tfn\topen\tx\texisting\n", "index must be an integer"),
        ("a.py\tfn\topen\t-1\texisting\n", "index must be >= 0"),
        ("a.py\tfn\topen\t0\t \n", "must not be empty"),
        ("a.py\tfn\topen\t0\texisting\na.py\tfn\topen\t0\texisting\n", "duplicate"),
    ],
)
def test_a_bad_allowlist_row_is_refused(tmp_path: Path, line: str, message: str) -> None:
    path = tmp_path / "allowlist.txt"
    path.write_text(line, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        load_allowlist(path)
