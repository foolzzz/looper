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
# The allowlist only shrinks: lower this number in the change that deletes rows. Raising it is
# the same reviewed decision as adding a row.
MAX_ALLOWLIST_ROWS = 247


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


def test_the_allowlist_never_grows() -> None:
    assert len(load_allowlist(ALLOWLIST)) <= MAX_ALLOWLIST_ROWS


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


def test_an_awaited_call_is_not_a_site_but_its_arguments_are(tmp_path: Path) -> None:
    sites = _scan_source(
        tmp_path,
        "async def read(io, path):\n"
        "    await io.read_bytes(path)\n"
        "    await io.write(path, path.read_text())\n"
        "    path.read_bytes()\n",
    )
    # An awaited coroutine does not block the loop; a sync call in its arguments, or bare, does.
    assert [(site.function, site.call) for site in sites] == [("read", ".read_text"), ("read", ".read_bytes")]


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


MISSED_FORMS = """\
import glob
import gzip
import os
import os.path as osp
import subprocess
import tarfile
import zipfile
from os import path as ospath
from pathlib import Path

async def stat_forms(path: Path):
    os.path.exists("a")
    os.path.isfile("a")
    os.path.isdir("a")
    os.path.getsize("a")
    osp.exists("a")
    ospath.lexists("a")
    os.path.realpath("a")
    path.exists()
    path.is_file()
    path.is_dir()
    path.stat()
    path.lstat()
    path.chmod(0o600)
    path.resolve()
    path.is_symlink()
    path.rename("b")
    path.replace("b")

async def spawn_forms():
    os.system("true")
    os.popen("true")
    subprocess.Popen(["true"])
    subprocess.getoutput("true")
    os.access("a", 0)
    glob.glob("*")
    tarfile.open("a")
    zipfile.ZipFile("a")
    gzip.open("a")
"""

EXPECTED_MISSED = [
    ("stat_forms", "os.path.exists", 0),
    ("stat_forms", "os.path.isfile", 0),
    ("stat_forms", "os.path.isdir", 0),
    ("stat_forms", "os.path.getsize", 0),
    ("stat_forms", "os.path.exists", 1),
    ("stat_forms", "os.path.lexists", 0),
    ("stat_forms", "os.path.realpath", 0),
    ("stat_forms", ".exists", 0),
    ("stat_forms", ".is_file", 0),
    ("stat_forms", ".is_dir", 0),
    ("stat_forms", ".stat", 0),
    ("stat_forms", ".lstat", 0),
    ("stat_forms", ".chmod", 0),
    ("stat_forms", ".resolve", 0),
    ("stat_forms", ".is_symlink", 0),
    ("stat_forms", ".rename", 0),
    ("stat_forms", ".replace", 0),
    ("spawn_forms", "os.system", 0),
    ("spawn_forms", "os.popen", 0),
    ("spawn_forms", "subprocess.Popen", 0),
    ("spawn_forms", "subprocess.getoutput", 0),
    ("spawn_forms", "os.access", 0),
    ("spawn_forms", "glob.glob", 0),
    ("spawn_forms", "tarfile.open", 0),
    ("spawn_forms", "zipfile.ZipFile", 0),
    ("spawn_forms", "gzip.open", 0),
]


def test_os_path_pathlib_stat_and_spawn_forms_are_found(tmp_path: Path) -> None:
    sites = _scan_source(tmp_path, MISSED_FORMS)
    assert [(site.function, site.call, site.index) for site in sites] == EXPECTED_MISSED


STRING_ONLY = """\
import os
from pathlib import Path

async def not_io(text: str, path: Path):
    os.path.join("a", "b")
    os.path.dirname("a/b")
    os.path.basename("a/b")
    os.path.splitext("a.b")
    os.path.expanduser("~")
    os.path.abspath("a")
    text.replace("a", "b")
    text.replace("a", "b", 1)
    return path.name, path.suffix, path.parent, path / "x", path.with_name("y")
"""


def test_string_only_os_path_helpers_and_str_replace_are_not_sites(tmp_path: Path) -> None:
    assert _scan_source(tmp_path, STRING_ONLY) == []


def test_a_nested_sync_def_called_inline_is_checked(tmp_path: Path) -> None:
    sites = _scan_source(
        tmp_path,
        "async def outer(path):\n"
        "    def helper():\n"
        "        return open(path).read()\n"
        "    return helper()\n",
    )
    assert [(site.function, site.call) for site in sites] == [("outer.helper", "open")]


def test_a_nested_sync_def_that_is_never_handed_to_a_thread_is_checked(tmp_path: Path) -> None:
    sites = _scan_source(
        tmp_path,
        "import asyncio\n"
        "async def outer(path, callbacks):\n"
        "    def kept():\n"
        "        path.exists()\n"
        "    def handed():\n"
        "        path.exists()\n"
        "    callbacks.append(kept)\n"
        "    await asyncio.to_thread(handed)\n",
    )
    assert [(site.function, site.call) for site in sites] == [("outer.kept", ".exists")]


def test_a_lambda_is_exempt_only_as_a_thread_hop_argument(tmp_path: Path) -> None:
    sites = _scan_source(
        tmp_path,
        "import asyncio\n"
        "import functools\n"
        "async def outer(paths, loop):\n"
        "    newest = max(paths, key=lambda p: p.stat().st_mtime)\n"
        "    await asyncio.to_thread(lambda: paths[0].exists())\n"
        "    await loop.run_in_executor(None, lambda: paths[1].exists())\n"
        "    await asyncio.to_thread(functools.partial(lambda p: p.is_dir(), paths[2]))\n"
        "    return newest\n",
    )
    assert [(site.function, site.call) for site in sites] == [("outer", ".stat")]


def test_a_handed_nested_def_may_contain_a_nested_def_without_a_new_site(tmp_path: Path) -> None:
    sites = _scan_source(
        tmp_path,
        "import asyncio\n"
        "async def outer(path):\n"
        "    def handed():\n"
        "        def inner():\n"
        "            return path.exists()\n"
        "        return inner()\n"
        "    return await asyncio.to_thread(handed)\n",
    )
    assert sites == []
