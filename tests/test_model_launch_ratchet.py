"""New model-launch calls under looper/ fail, and the baseline cannot rot."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.model_launch_sites import (
    BASELINE_PATH,
    REGISTRY_IDS,
    BaselineEntry,
    CallSite,
    load_baseline,
    scan_package,
    violations,
)

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "looper"
BASELINE = ROOT / BASELINE_PATH

# Each source lives at looper/agents/added.py so its relative imports resolve like the real package.
IMPORT_FORMS = [
    (
        "from looper.agents.processor import run\n"
        "async def added():\n    await run(owner='o')\n",
        "added",
        "processor.run",
    ),
    (
        "from looper.agents.processor import run as launch_run\n"
        "async def added():\n    await launch_run(owner='o')\n",
        "added",
        "processor.run",
    ),
    (
        "from looper.agents import processor\n"
        "async def added():\n    await processor.run(owner='o')\n",
        "added",
        "processor.run",
    ),
    (
        "import looper.agents.processor as processor_mod\n"
        "async def added():\n    await processor_mod.run(owner='o')\n",
        "added",
        "processor.run",
    ),
    (
        "from .processor import run\nasync def added():\n    await run(owner='o')\n",
        "added",
        "processor.run",
    ),
    (
        "from . import processor\n"
        "async def added():\n    await processor.run(owner='o')\n",
        "added",
        "processor.run",
    ),
    (
        "from .spawn import run_child\n"
        "async def added():\n    await run_child(child, parent=p)\n",
        "added",
        "run_child",
    ),
    (
        "from . import spawn\n"
        "async def added():\n    await spawn.run_child(child, parent=p)\n",
        "added",
        "run_child",
    ),
    (
        "from . import processor\n"
        "async def added():\n"
        "    bound = processor.run\n"
        "    await bound(owner='o')\n",
        "added",
        "processor.run",
    ),
    (
        "from . import processor\n"
        "async def added():\n    await getattr(processor, 'run')(owner='o')\n",
        "added",
        "processor.run",
    ),
    (
        "from .model_call import *\n"
        "async def added():\n    await call(request, parse=str)\n",
        "added",
        "model_call.call",
    ),
    (
        "async def added():\n"
        "    from .processor import run\n"
        "    await run(owner='o')\n",
        "added",
        "processor.run",
    ),
    (
        "class Launcher:\n"
        "    async def added(self):\n"
        "        from ..agents.agent_settings import load_agent_settings\n"
        "        await load_agent_settings(role)\n",
        "Launcher.added",
        "load_agent_settings",
    ),
]

NOT_A_LAUNCH = """\
from . import proc_tree

# await processor.run(owner='o')
NOTE = "processor.run"


async def spawn(*argv):
    return argv


async def added():
    await proc_tree.spawn(*argv)
    await spawn(*argv)
"""


def test_current_calls_match_the_baseline() -> None:
    # scan_package caches this package for the process, so the other checks do not walk it again.
    sites = scan_package(PACKAGE, root=ROOT)
    entries = load_baseline(BASELINE)
    assert violations(sites, entries) == []
    assert len(sites) == len(entries)


def test_every_registry_use_is_mapped_by_a_call_site_outside_the_registry() -> None:
    # The registry's own read-only listing must not be the only row that names a use: every Python-launched
    # use starts a model through a real launch site that the baseline maps. Catalog-bound runtime side-channels
    # (``background_model``, RFC 0001 §4) are dispatched inside runtime adapters from ``CatalogModel.background_model``.
    from looper.agents.model_uses import REGISTRY, Follows

    catalog_bound = frozenset(use.id for use in REGISTRY if use.follows is Follows.ACTIVE_PROFILE_CATALOG)
    assert catalog_bound == frozenset({"background_model"})
    entries = load_baseline(BASELINE)
    mapped = {
        use
        for entry in entries
        if entry.path != "looper/agents/model_uses.py"
        for use in entry.uses
    }
    assert mapped == REGISTRY_IDS - catalog_bound


@pytest.mark.parametrize(
    "source, function, entry",
    IMPORT_FORMS,
    ids=[item[2] + f"-{i}" for i, item in enumerate(IMPORT_FORMS)],
)
def test_each_import_spelling_of_a_launch_entry_is_named(
    tmp_path: Path, source: str, function: str, entry: str
) -> None:
    package = tmp_path / "looper" / "agents"
    package.mkdir(parents=True)
    (package / "added.py").write_text(source, encoding="utf-8")
    sites = scan_package(tmp_path / "looper", root=tmp_path)
    assert sites == [CallSite("looper/agents/added.py", function, 0, entry)]
    problems = violations(sites, [])
    assert problems == [
        f"looper/agents/added.py:{function}:0: new {entry} call; map it to a model use in {BASELINE_PATH} "
        "(register the use in looper/agents/model_uses.py first if it is new)"
    ]


def test_subprocess_spawn_and_plain_mentions_are_not_launch_calls(
    tmp_path: Path,
) -> None:
    package = tmp_path / "looper" / "agents"
    package.mkdir(parents=True)
    (package / "added.py").write_text(NOT_A_LAUNCH, encoding="utf-8")
    assert scan_package(tmp_path / "looper", root=tmp_path) == []


def test_a_new_call_beside_the_baseline_is_refused() -> None:
    sites = scan_package(PACKAGE, root=ROOT)
    entries = load_baseline(BASELINE)
    extra = [
        *sites,
        CallSite("looper/agents/new_launch.py", "fresh", 0, "processor.run"),
    ]
    assert violations(extra, entries) == [
        f"looper/agents/new_launch.py:fresh:0: new processor.run call; map it to a model use in {BASELINE_PATH} "
        "(register the use in looper/agents/model_uses.py first if it is new)"
    ]


def test_a_baseline_entry_whose_call_is_gone_fails() -> None:
    sites = scan_package(PACKAGE, root=ROOT)
    entries = load_baseline(BASELINE)
    gone = entries[0]
    missing = BaselineEntry(
        "looper/agents/missing.py", "missing", 0, "spawn", ("explorer",)
    )
    assert violations(sites, [*entries, missing]) == [
        "looper/agents/missing.py:missing:0: baseline spawn call (explorer) is gone"
    ]
    assert violations([site for site in sites if site.key != gone.key], entries) == [
        f"{gone.path}:{gone.function}:{gone.index}: baseline {gone.entry} call "
        f"({', '.join(gone.uses)}) is gone"
    ]


def test_a_bad_baseline_row_is_refused(tmp_path: Path) -> None:
    def write(row: str) -> Path:
        path = tmp_path / "baseline.txt"
        path.write_text(row + "\n", encoding="utf-8")
        return path

    good = "looper/a.py\tfn\t0\tprocessor.run\tprocessor.subscription"
    with pytest.raises(
        ValueError, match="expected path, function, index, entry and model uses"
    ):
        load_baseline(write("looper/a.py\tfn\t0\tprocessor.run"))
    with pytest.raises(ValueError, match="unknown entry"):
        load_baseline(write("looper/a.py\tfn\t0\tnot-an-entry\tprocessor.subscription"))
    with pytest.raises(ValueError, match="at least one model use id is required"):
        load_baseline(write("looper/a.py\tfn\t0\tprocessor.run\t"))
    with pytest.raises(ValueError, match="unknown model use id"):
        load_baseline(write("looper/a.py\tfn\t0\tprocessor.run\tnot.a.use"))
    with pytest.raises(ValueError, match="index must be an integer"):
        load_baseline(
            write("looper/a.py\tfn\tx\tprocessor.run\tprocessor.subscription")
        )
    with pytest.raises(ValueError, match="duplicate"):
        load_baseline(write(good + "\n" + good))
