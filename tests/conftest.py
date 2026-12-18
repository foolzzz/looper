from __future__ import annotations

import contextlib
import copy
import json
import logging
import math
import os
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from importlib import import_module
from pathlib import Path
from statistics import median
from types import SimpleNamespace
from typing import Any

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

_RUNTIME_ROOT_GUARD_DIR = Path(__file__).resolve().parent / "runtime_root_guard"
sys.path.insert(0, str(_RUNTIME_ROOT_GUARD_DIR))

# Importing the plugin starts the real-runtime-root guard before any test runs;
# re-exporting its fixture and hooks registers them for this suite.
from real_runtime_root_guard_plugin import (  # noqa: E402,F401
    _refuse_real_looper_runtime_root,
    pytest_sessionfinish,
    pytest_terminal_summary,
    pytest_testnodedown,
)
from fake_claude import fake_claude  # noqa: E402
from lark_cli_stand_in import lark_cli_stand_in  # noqa: E402,F401 (a fixture for every test)
import worker_database  # noqa: E402
from tests.time_scale_support import time_scale  # noqa: E402,F401 (kept importable from conftest)


_TEST_SHARD = pytest.StashKey[tuple[int, int]]()
_SHARD_DURATIONS = pytest.StashKey[dict[str, float]]()
_SHARD_TEST_DURATIONS = pytest.StashKey[dict[str, dict[str, float]]]()
# Opt-in whole-file sharding strategy selected by LOOPER_TEST_SHARD_BY. An empty
# string keeps the default weighted assignment that may split heavy files.
_SHARD_BY = pytest.StashKey[str]()
SHARD_BY_COUNT = "count"
SHARD_BY_DURATIONS = "durations"
_SHARD_BY_CHOICES = (SHARD_BY_COUNT, SHARD_BY_DURATIONS)
# The full, unsharded collection plan an xdist controller hands to each worker:
# {"strategy", "counts": {path: item count}, "nodes": {path: [node ids]}}.
_SHARD_PLAN = pytest.StashKey[dict[str, object]]()
# Node id -> 1-based shard, derived from the full plan with the same assignment
# math as a non-xdist run, so the selected tests are identical.
_SHARD_NODEID_SHARD = pytest.StashKey[dict[str, int]]()
# Test files whose node ids include at least one test owned by this shard.
_SHARD_OWNED_PATHS = pytest.StashKey[set[str]]()
# Set in the nested planning session so its conftest does not re-enable sharding.
_PLAN_COLLECTION_ENV = "LOOPER_TEST_SHARD_PLAN_COLLECTION"
# workerinput key carrying the controller's plan to each xdist worker.
_WORKER_SHARD_PLAN = "looper_shard_plan"
_STAGED_DASHBOARD_DIR = REPO_ROOT / "looper" / "web" / "dashboard"


@pytest.fixture
def fixed_clock(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest):
    """Opt in to one mutable wall clock; seed SQL timestamps explicitly with ``fixed_clock()``.

    Select an aware ISO instant through ``LOOPER_TEST_NOW`` or an indirect
    ``fixed_clock`` parameter (a datetime or ISO string). Pass the returned
    clock to services with a ``clock=`` constructor: default arguments may
    already hold the original callable. Advance it with ``fixed_clock.now``.
    PostgreSQL's clock and event-loop/monotonic clocks remain real.
    """
    from datetime import date, datetime as real_datetime
    from tests.schedule_support import Clock

    clock = Clock()
    instant = getattr(request, "param", os.environ.get("LOOPER_TEST_NOW", "2026-01-15T19:00:00+00:00"))
    clock.now = datetime.fromisoformat(instant) if isinstance(instant, str) else instant
    if clock.now.tzinfo is None or clock.now.utcoffset() is None:
        raise ValueError("fixed_clock requires a timezone-aware instant")
    clock.now = clock.now.astimezone(timezone.utc)

    # Database timestamps must still pass attention's isinstance(datetime) checks.
    class FrozenDateTimeMeta(type):
        def __instancecheck__(cls, value):
            return isinstance(value, real_datetime)

    class FrozenDateTime(real_datetime, metaclass=FrozenDateTimeMeta):
        @classmethod
        def now(cls, tz=None):
            return clock().astimezone(tz) if tz is not None else clock().astimezone().replace(tzinfo=None)

    class FrozenDate(date):
        @classmethod
        def today(cls):
            return clock().astimezone().date()

    # Patch module attributes, including date.today() inside local_midnight,
    # so callers that imported that function before fixture setup also agree.
    for name in (
        "looper.agents.overview", "looper.agents.schedules", "looper.agents.scheduler",
        "looper.agents.memory_draft_service", "looper.agents.intents",
        "looper.agents.proactive_delivery", "looper.agents.morning_brief", "looper.agents.attention",
        "looper.agents.config_transfer", "looper.agents.ops.schedules",
        "looper.agents.manager_turn_context", "looper.agents.v1_domains.status_card",
        "looper.agents.v1_domains.schedule_writes", "looper.agents.v1_domains.runs",
        "looper.db.llm_records",
    ):
        monkeypatch.setattr(import_module(name), "datetime", FrozenDateTime)
    monkeypatch.setattr("looper.agents.overview.date", FrozenDate)
    monkeypatch.setattr("looper.agents.schedules._utcnow", clock)
    monkeypatch.setattr("looper.agents.scheduler._utcnow", clock)
    monkeypatch.setattr("looper.agents.intents._now", clock)
    return clock


@pytest.fixture(scope="session", autouse=True)
def _no_real_cursor_agent(tmp_path_factory: pytest.TempPathFactory):
    """Keep provider listings and probes away from the operator's Cursor login."""
    directory = tmp_path_factory.mktemp("cursor-agent-guard")
    executable = directory / "cursor-agent"
    executable.write_text(
        "#!/bin/sh\n"
        "echo '{\"status\":\"error\",\"message\":\"cursor-agent is not available in tests\"}'\n"
        "exit 2\n"
    )
    executable.chmod(0o755)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("PATH", str(directory) + os.pathsep + os.environ.get("PATH", ""))
        yield


@pytest.fixture(scope="session", autouse=True)
def _no_real_coco(tmp_path_factory: pytest.TempPathFactory):
    """Keep every coco probe away from the operator's installed CLI and login."""
    directory = tmp_path_factory.mktemp("coco-guard")
    executable = directory / "coco"
    executable.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        '  "login status") echo "Not logged in"; exit 1 ;;\n'
        '  "models --json") echo "[]"; exit 0 ;;\n'
        '  *) exit 3 ;;\n'
        "esac\n"
    )
    executable.chmod(0o755)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("PATH", str(directory) + os.pathsep + os.environ.get("PATH", ""))
        yield


@pytest.fixture(scope="session", autouse=True)
def _default_legacy_coordinator_mode():
    """Pin legacy test fixtures to ``planner`` unless explicitly overridden so existing Planner/Scheduler tests stay isolated."""
    if os.environ.get("LOOPER_DEFAULT_COORDINATOR_MODE"):
        yield
        return
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("LOOPER_DEFAULT_COORDINATOR_MODE", "planner")
        yield


@pytest.fixture(scope="session", autouse=True)
def _staged_dashboard_environment():
    # All serve subprocesses must inherit this, including independent installed smokes.
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("PYTEST_LOOPER_STATIC_DIR", str(_STAGED_DASHBOARD_DIR))
        yield


def _require_staged_dashboard(directory: Path) -> Path:
    if not (directory / "index.html").is_file():
        if os.environ.get("CI") or os.environ.get("GITHUB_ACTIONS"):
            # A skip would leave the job green even though no browser/serve test ran.
            pytest.fail(
                "staged dashboard missing at "
                f"{directory / 'index.html'}; the 'Build the dashboard' step "
                "(scripts/stage-dashboard.sh) must produce it before pytest"
            )
        pytest.skip("UNTESTED: staged dashboard missing; run scripts/stage-dashboard.sh")
    return directory


@pytest.fixture(scope="session")
def staged_dashboard_dir() -> Path:
    """Use the wheel's dashboard, built once before pytest, never rebuild it in workers."""
    return _require_staged_dashboard(_STAGED_DASHBOARD_DIR)


def pytest_sessionstart(session: pytest.Session) -> None:
    """Reap keepers and launchd jobs that an aborted earlier run left behind."""
    from tests.leak_guard import sweep
    sweep()


def pytest_configure(config: pytest.Config) -> None:
    # The nested planning session collects the whole tree unsharded, so it must
    # not read LOOPER_TEST_SHARD again (that would recurse into another plan).
    if os.environ.get(_PLAN_COLLECTION_ENV):
        return
    if (shard := os.environ.get("LOOPER_TEST_SHARD")) is not None:
        match = re.fullmatch(r"([1-9][0-9]*)/([1-9][0-9]*)", shard)
        if match is None or int(match[1]) > int(match[2]):
            raise pytest.UsageError("LOOPER_TEST_SHARD must be N/TOTAL with 1 <= N <= TOTAL")
        config.stash[_TEST_SHARD] = (int(match[1]), int(match[2]))
        strategy = os.environ.get("LOOPER_TEST_SHARD_BY", "").strip()
        if strategy and strategy not in _SHARD_BY_CHOICES:
            raise pytest.UsageError(
                "LOOPER_TEST_SHARD_BY must be one of " + ", ".join(_SHARD_BY_CHOICES))
        config.stash[_SHARD_BY] = strategy
        # Count balancing needs no timing table, so it still works without one.
        if strategy != SHARD_BY_COUNT:
            config.stash[_SHARD_DURATIONS] = _load_shard_durations(REPO_ROOT / "tests/shard_durations.json")
            config.stash[_SHARD_TEST_DURATIONS] = _load_shard_test_durations(
                REPO_ROOT / "tests/shard_test_durations.json")
        # An xdist worker receives the plan the controller collected once; without it
        # (a non-xdist shard run) the full tree is collected and selection stays as before.
        worker_input = getattr(config, "workerinput", None)
        if isinstance(worker_input, dict) and _WORKER_SHARD_PLAN in worker_input:
            _adopt_shard_plan(config, worker_input[_WORKER_SHARD_PLAN])
    # Before any test module is imported (several read the URL at import): an xdist worker gets a database of its own.
    worker_database.start(getattr(config, "workerinput", {}).get("workerid"))


def _load_shard_durations(path: Path) -> dict[str, float]:
    try:
        durations = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(durations, dict) or not durations or any(
            not isinstance(name, str) or not name.startswith("tests/") or not name.endswith(".py")
            or isinstance(seconds, bool) or not isinstance(seconds, (int, float))
            or not math.isfinite(seconds) or seconds < 0
            for name, seconds in durations.items()
        ):
            raise ValueError("expected a nonempty mapping of test file paths to finite, nonnegative seconds")
        return durations
    except (OSError, ValueError) as exc:
        raise pytest.UsageError(f"Cannot load shard durations from {path}: {exc}") from exc


def _load_shard_test_durations(path: Path) -> dict[str, dict[str, float]]:
    """Per-test seconds for files that are split. Missing file means every test weighs the same."""
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("expected a mapping of test file paths to per-test seconds")
        parsed: dict[str, dict[str, float]] = {}
        for name, tests in payload.items():
            if (not isinstance(name, str) or not name.startswith("tests/") or not name.endswith(".py")
                    or not isinstance(tests, dict)):
                raise ValueError("expected a mapping of test file paths to per-test seconds")
            parsed[name] = {}
            for nodeid, seconds in tests.items():
                if (not isinstance(nodeid, str) or not nodeid.startswith(f"{name}::")
                        or isinstance(seconds, bool) or not isinstance(seconds, (int, float))
                        or not math.isfinite(float(seconds)) or seconds < 0):
                    raise ValueError(f"invalid per-test duration for {name}")
                parsed[name][nodeid] = float(seconds)
        return parsed
    except (OSError, ValueError) as exc:
        raise pytest.UsageError(f"Cannot load per-test shard durations from {path}: {exc}") from exc


# A file heavier than this is split into consecutive chunks so one file cannot
# fill a shard. 300s sits above every other file in the duration table. The
# shard replay clears its headroom bars at the smallest shard count with this
# split; leaving the heavy file in only two chunks does not. A file at or under
# this weight stays one unit.
HEAVY_FILE_SPLIT_SECONDS = 300.0


def _item_weights(counts: dict[str, int], durations: dict[str, float]) -> dict[str, float]:
    rates = [durations[path] / count for path, count in counts.items() if path in durations and count]
    # A selection containing only new files has no measured item counts; estimate one item per recorded file.
    seconds_per_item = median(rates) if rates else median(durations.values())
    return {path: durations.get(path, count * seconds_per_item) for path, count in counts.items()}


def _chunk_count(weight: float, count: int, threshold: float) -> int:
    """How many consecutive chunks a file becomes. One, when it is at or under the threshold."""
    if count <= 1 or weight <= threshold:
        return 1
    return min(count, math.ceil(weight / threshold))


def _chunk_spans(count: int, chunks: int) -> list[tuple[int, int]]:
    """Half-open item indexes in collection order. Chunks differ in length by at most one."""
    return [(index * count // chunks, (index + 1) * count // chunks) for index in range(chunks)]


def _uniform(weights: list[float]) -> bool:
    return all(math.isclose(weight, weights[0], rel_tol=0.0, abs_tol=1e-9) for weight in weights)


def _per_test_seconds(
    path: str, nodeids: list[str], test_durations: dict[str, dict[str, float]] | None,
) -> list[float] | None:
    """Seconds for each collected node, or None when this file has no per-test map.

    A node missing from the map (a test added since the last refresh) weighs the
    median of the recorded tests in the same file.
    """
    recorded = (test_durations or {}).get(path)
    if not recorded:
        return None
    fallback = float(median(recorded.values()))
    return [float(recorded[nodeid]) if nodeid in recorded else fallback for nodeid in nodeids]


def _ordered_seconds(
    path: str, count: int, nodes: dict[str, list[str]] | None,
    test_durations: dict[str, dict[str, float]] | None,
) -> list[float] | None:
    if not nodes or path not in nodes:
        return None
    nodeids = nodes[path]
    if len(nodeids) != count:
        raise ValueError(f"{path} collected {count} tests but {len(nodeids)} node ids were given")
    return _per_test_seconds(path, nodeids, test_durations)


def _time_spans(weights: list[float], chunks: int) -> list[tuple[int, int]]:
    """Contiguous chunks whose seconds stay near an equal share of the file.

    Equal weights use the historical item split, so the same inputs keep the
    same node ids. Otherwise each cut is the boundary closest to the cumulative
    target, and a tie takes the earlier item. Every chunk stays non-empty.
    """
    count = len(weights)
    chunks = max(1, min(chunks, count))
    if chunks == 1 or count == 0:
        return [(0, count)]
    if _uniform(weights):
        return _chunk_spans(count, chunks)
    prefix = [0.0]
    for weight in weights:
        prefix.append(prefix[-1] + float(weight))
    total = prefix[-1]
    if total <= 0:
        return _chunk_spans(count, chunks)
    spans: list[tuple[int, int]] = []
    start = 0
    for index in range(chunks - 1):
        target = total * (index + 1) / chunks
        # One item must remain for each chunk that is still empty.
        limit = count - (chunks - index - 1)
        end = start + 1
        while end < limit and prefix[end] < target:
            end += 1
        if prefix[end] >= target and end > start + 1:
            if abs(target - prefix[end - 1]) <= abs(prefix[end] - target):
                end -= 1
        end = min(max(end, start + 1), limit)
        spans.append((start, end))
        start = end
    spans.append((start, count))
    return spans


def _chunk_plan(
    path: str, count: int, file_weight: float, threshold: float,
    nodes: dict[str, list[str]] | None, test_durations: dict[str, dict[str, float]] | None,
) -> list[tuple[int, int, float]]:
    """Half-open spans and the scheduling weight of each chunk. One chunk when the file is light."""
    chunks = _chunk_count(file_weight, count, threshold)
    if chunks == 1:
        return [(0, count, file_weight)]
    seconds = _ordered_seconds(path, count, nodes, test_durations)
    spans = _chunk_spans(count, chunks) if seconds is None else _time_spans(seconds, chunks)
    # Uniform (or unknown) tests keep the historical item share, so scheduling ties do not move.
    if seconds is None or _uniform(seconds) or sum(seconds) <= 0:
        parts = [file_weight * (end - start) / count for start, end in spans]
    else:
        total = sum(seconds)
        parts = [file_weight * sum(seconds[start:end]) / total for start, end in spans]
    return [(start, end, part) for (start, end), part in zip(spans, parts, strict=True)]


def _file_spans(
    counts: dict[str, int], durations: dict[str, float], threshold: float = HEAVY_FILE_SPLIT_SECONDS,
    *, nodes: dict[str, list[str]] | None = None,
    test_durations: dict[str, dict[str, float]] | None = None,
) -> dict[str, list[tuple[int, int]]]:
    weights = _item_weights(counts, durations)
    return {
        path: [(start, end) for start, end, _part in _chunk_plan(
            path, count, weights[path], threshold, nodes, test_durations)]
        for path, count in counts.items()
    }


def _assign_shard_units(
    counts: dict[str, int],
    durations: dict[str, float],
    total: int,
    threshold: float = HEAVY_FILE_SPLIT_SECONDS,
    *,
    nodes: dict[str, list[str]] | None = None,
    test_durations: dict[str, dict[str, float]] | None = None,
) -> dict[tuple[str, int], int]:
    """Map ``(path, chunk index)`` to a 1-based shard.

    A file heavier than ``threshold`` becomes ``ceil(weight / threshold)`` consecutive
    chunks of its collected items (never more chunks than items). Chunk edges follow
    recorded per-test seconds when that file has them; each chunk then weighs the file
    weight times its share of those seconds. A test missing from the map weighs the
    file's median per-test time. Without a map, chunks keep an equal item share.
    Every other file is one chunk. Largest chunks are placed first. Equal weights
    break ties by path, then chunk index, then the lower shard index, so every
    worker selects the same node ids.
    """
    weights = _item_weights(counts, durations)
    units: list[tuple[tuple[str, int], float]] = []
    for path, count in counts.items():
        for index, (_start, _end, part) in enumerate(_chunk_plan(
            path, count, weights[path], threshold, nodes, test_durations,
        )):
            units.append(((path, index), part))
    loads = [0.0] * total
    assigned: dict[tuple[str, int], int] = {}
    # Largest chunks first. The key (path, chunk index) makes ties identical on every worker.
    for key, weight in sorted(units, key=lambda item: (-item[1], item[0])):
        group = min(range(total), key=loads.__getitem__)
        assigned[key] = group + 1
        loads[group] += weight
    return assigned


def _assign_test_shards(counts: dict[str, int], durations: dict[str, float], total: int) -> dict[str, int]:
    """Whole-file assignment, for callers that pass only files at or under the split threshold."""
    assigned = _assign_shard_units(counts, durations, total, threshold=math.inf)
    return {path: shard for (path, _index), shard in assigned.items()}


def _assign_test_shards_by_count(counts: dict[str, int], total: int) -> dict[str, int]:
    """Whole-file assignment that balances collected-test counts without a timing table.

    Largest files are placed first onto the currently least-loaded shard. Equal
    counts break ties by path and then the lower shard index, so every worker
    selects the same files. Each file always lands in exactly one shard.
    """
    loads = [0] * total
    assigned: dict[str, int] = {}
    for path in sorted(counts, key=lambda name: (-counts[name], name)):
        group = min(range(total), key=loads.__getitem__)
        assigned[path] = group + 1
        loads[group] += counts[path]
    return assigned


class _CollectionIds:
    """Records the node ids of a nested, collection-only session."""

    def __init__(self) -> None:
        self.ids: list[str] = []

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        self.ids = [item.nodeid for item in session.items]


def _collect_all_nodeids(config: pytest.Config) -> list[str]:
    """Collect the same paths, ignores and marker/keyword selection once, without shard filtering.

    This hook is trylast and pytest's mark/keyword hooks run before it, so the shard math
    counts only the selected tests. The planning session must apply the same ``-m``/``-k``
    selection, or its counts (and therefore every assignment) would differ. Marker names and
    values are forwarded verbatim; the nested session never sees LOOPER_TEST_SHARD.
    """
    args = [str(arg) for arg in config.args]
    # no:terminal keeps the nested planning collection's node ids and summary out of the real run's output;
    # it also owns the -q option, so quiet flags are not forwarded.
    args += ["--collect-only", "-p", "no:cacheprovider", "-p", "no:xdist", "-p", "no:terminal"]
    if config.getoption("pyargs"):
        args.append("--pyargs")
    for ignored in config.getoption("ignore") or []:
        args += ["--ignore", str(ignored)]
    for ignored in config.getoption("ignore_glob") or []:
        args += ["--ignore-glob", str(ignored)]
    for deselected in config.getoption("deselect") or []:
        args += ["--deselect", str(deselected)]
    if (markexpr := config.getoption("markexpr")):
        args += ["-m", markexpr]
    if (keyword := config.getoption("keyword")):
        args += ["-k", keyword]
    recorder = _CollectionIds()
    os.environ[_PLAN_COLLECTION_ENV] = "1"
    try:
        exit_code = pytest.main(args, plugins=[recorder])
    finally:
        os.environ.pop(_PLAN_COLLECTION_ENV, None)
    if exit_code != pytest.ExitCode.OK:
        raise pytest.UsageError(
            f"shard planning collection failed with exit status {exit_code}; refusing to guess the shard files")
    if not recorder.ids:
        raise pytest.UsageError("shard planning collection found no tests; refusing an empty shard plan")
    return recorder.ids


def _build_shard_plan(config: pytest.Config) -> dict[str, object]:
    """Full-tree counts and collection-order node ids, the inputs of the existing assignment math."""
    counts: dict[str, int] = {}
    nodes: dict[str, list[str]] = {}
    for nodeid in _collect_all_nodeids(config):
        path = nodeid.split("::", 1)[0]
        counts[path] = counts.get(path, 0) + 1
        nodes.setdefault(path, []).append(nodeid)
    return {"strategy": config.stash[_SHARD_BY], "counts": counts, "nodes": nodes}


def _nodeid_shards(
    counts: dict[str, int],
    nodes: dict[str, list[str]],
    config: pytest.Config,
) -> dict[str, int]:
    """Map every node id of a fully collected tree to its 1-based shard, using the existing assignment math."""
    _shard, total = config.stash[_TEST_SHARD]
    strategy = config.stash[_SHARD_BY]
    node_shard: dict[str, int] = {}
    if strategy in _SHARD_BY_CHOICES:
        if strategy == SHARD_BY_DURATIONS:
            file_shards = _assign_test_shards(counts, config.stash[_SHARD_DURATIONS], total)
        else:
            file_shards = _assign_test_shards_by_count(counts, total)
        for path, owner in file_shards.items():
            for nodeid in nodes[path]:
                node_shard[nodeid] = owner
        return node_shard
    durations = config.stash[_SHARD_DURATIONS]
    test_durations = config.stash[_SHARD_TEST_DURATIONS]
    assigned = _assign_shard_units(counts, durations, total, nodes=nodes, test_durations=test_durations)
    spans = _file_spans(counts, durations, nodes=nodes, test_durations=test_durations)
    for path in counts:
        for chunk, (start, end) in enumerate(spans[path]):
            owner = assigned[(path, chunk)]
            for nodeid in nodes[path][start:end]:
                node_shard[nodeid] = owner
    return node_shard


def _adopt_shard_plan(config: pytest.Config, plan: dict[str, object]) -> None:
    """Turn the controller's full-tree plan into this worker's node ownership and ignore set."""
    if plan.get("strategy") != config.stash[_SHARD_BY]:
        raise pytest.UsageError("shard plan strategy does not match LOOPER_TEST_SHARD_BY")
    counts = plan["counts"]
    nodes = plan["nodes"]
    if set(counts) != set(nodes) or any(len(nodes[path]) != counts[path] for path in counts):
        raise pytest.UsageError("shard plan counts and node ids disagree")
    config.stash[_SHARD_PLAN] = plan
    node_shard = _nodeid_shards(counts, nodes, config)
    config.stash[_SHARD_NODEID_SHARD] = node_shard
    shard = config.stash[_TEST_SHARD][0]
    config.stash[_SHARD_OWNED_PATHS] = {
        path for path, nodeids in nodes.items() if any(node_shard[nodeid] == shard for nodeid in nodeids)
    }


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node: Any) -> None:
    """xdist controller hook: collect the full tree once and ship the plan to every worker.

    optionalhook because the nested planning session runs with xdist disabled.
    """
    config = node.config
    if _TEST_SHARD not in config.stash:
        return
    plan = config.stash.get(_SHARD_PLAN, None)
    if plan is None:
        plan = _build_shard_plan(config)
        config.stash[_SHARD_PLAN] = plan
    node.workerinput[_WORKER_SHARD_PLAN] = plan


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    """Skip files this shard never owns before pytest imports them.

    Only xdist workers hold a plan. A non-xdist shard run collects everything and
    deselects in pytest_collection_modifyitems, exactly as before. A file split across
    shards stays collected here and is partially deselected afterwards.
    """
    owned = config.stash.get(_SHARD_OWNED_PATHS, None)
    if owned is None:
        return None
    try:
        relative = collection_path.relative_to(config.rootpath).as_posix()
    except ValueError:
        return None
    if relative not in config.stash[_SHARD_PLAN]["counts"]:
        return None
    return relative not in owned


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if _TEST_SHARD not in config.stash:
        return
    shard, total = config.stash[_TEST_SHARD]
    node_shard = config.stash.get(_SHARD_NODEID_SHARD, None)
    if node_shard is not None:
        # xdist worker: the plan already applied pytest_ignore_collect; split files keep their foreign nodes here.
        selected, deselected = [], []
        for item in items:
            owner = node_shard.get(item.nodeid)
            if owner is None:
                raise pytest.UsageError(
                    f"collected {item.nodeid} but the shard plan does not mention it; refusing to guess its shard")
            (selected if owner == shard else deselected).append(item)
        items[:] = selected
        config.hook.pytest_deselected(items=deselected)
        return
    paths = [item.path.relative_to(config.rootpath).as_posix() for item in items]
    counts = Counter(paths)
    strategy = config.stash[_SHARD_BY]
    if strategy in _SHARD_BY_CHOICES:
        # Whole-file strategies never split a file: every collected test in it shares one shard.
        if strategy == SHARD_BY_DURATIONS:
            file_shards = _assign_test_shards(counts, config.stash[_SHARD_DURATIONS], total)
        else:
            file_shards = _assign_test_shards_by_count(counts, total)
        selected = [item for item, path in zip(items, paths) if file_shards[path] == shard]
        deselected = [item for item, path in zip(items, paths) if file_shards[path] != shard]
        items[:] = selected
        config.hook.pytest_deselected(items=deselected)
        return
    durations = config.stash[_SHARD_DURATIONS]
    test_durations = config.stash[_SHARD_TEST_DURATIONS]
    nodes: dict[str, list[str]] = {}
    for item, path in zip(items, paths):
        nodes.setdefault(path, []).append(item.nodeid)
    assigned = _assign_shard_units(counts, durations, total, nodes=nodes, test_durations=test_durations)
    spans = _file_spans(counts, durations, nodes=nodes, test_durations=test_durations)
    seen: Counter[str] = Counter()
    selected, deselected = [], []
    for item, path in zip(items, paths):
        index = seen[path]
        seen[path] += 1
        chunk = next(number for number, (start, end) in enumerate(spans[path]) if start <= index < end)
        (selected if assigned[(path, chunk)] == shard else deselected).append(item)
    items[:] = selected
    config.hook.pytest_deselected(items=deselected)


def pytest_unconfigure(config: pytest.Config) -> None:
    from tests import schema_template

    schema_template.discard_reused()
    worker_database.finish()


# PostgreSQL writes made by the agent tiers (Manager, Planner, TaskRouter, WorkerPool).
_AGENT_DB_WRITES = (
    ("projects", "create_project"),
    ("tasks", "update_task_status"),
    ("tasks", "update_task_phase"),
    ("activity", "insert_activity"),
    ("llm_records", "start_record"),
    ("llm_records", "append_events"),
    ("llm_records", "finish_record"),
    ("llm_records", "add_metadata"),
    ("llm_records", "touch_record"),
    ("llm_records", "update_event"),
    ("manager_events", "recover"),
)

# The default Manager's row, what every read of a Manager answers in a unit test (its definition has no prompt, no
# profile, every tool and every task).
_DEFAULT_MANAGER = {
    "id": "manager", "name": "Manager", "description": "", "system_prompt": None, "profile_id": None,
    "profile_name": None, "tools": "all", "task_scope": "all", "task_policy": "free", "enabled": True,
    "revision": 0, "deleted_at": None,
}

# Reads the agents make, answered as a database that holds no projects and no settings yet.
_AGENT_DB_READS = (
    ("llm_records", "process_record_runs", []),
    ("managers", "get_manager", _DEFAULT_MANAGER),
    ("managers", "list_managers", [_DEFAULT_MANAGER]),
    ("managers", "revision_of", (0, True)),
    ("managers", "list_templates", []),
    ("workflows", "list_workflows", []),
    # A task is created only while its Manager is enabled; the default one always is.
    ("managers", "lock_for_task", True),
    ("projects", "list_projects", []),
    ("projects", "find_project_by_name", None),
    ("projects", "get_project", None),
    ("projects", "get_task_project", None),
    ("tasks", "list_tasks", []),
    ("tasks", "get_task_run_no", 1),
    ("tasks", "active_workspaces", []),
    ("task_worktrees", "get", None),
    ("tasks", "others_active_in", False),
    ("activity", "list_activity", []),
    ("system_settings", "get_settings", {}),
    ("agent_setting_layers", "list_layers", []),
    # No stored built-in binding: the settings fall to the code's own built-in profile.
    ("profile_registry", "get_profile", None),
    ("library", "list_installed", []),
    ("manager_installs", "list_installed", []),
    ("library", "get_item_files", []),
    ("project_documents", "list_documents", []),
    ("project_documents", "get_content", None),
    ("chat", "recent_conversations", []),
    ("user_gates", "open_gates", []),
    ("user_gates", "find_reference", None),
    ("role_templates", "list_templates", []),
    ("model_use_profiles", "selected", None),
    ("model_use_profiles", "selections", {}),
)

# Columns the wait loop writes. A Planner save leaves them as they are.
_WAIT_LOOP_COLUMNS = ("baseline", "checks", "last_checked_at", "last_result", "last_output", "last_error", "notice")


@pytest.fixture
def no_workflows(monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty workflow store for isolated Manager tools; database tests keep the real store."""
    from unittest.mock import AsyncMock

    from looper.db import workflows

    monkeypatch.setattr(workflows, "list_workflows", AsyncMock(return_value=[]))


class _PlanStore:
    """The Planner's and Manager's saved state, kept in memory the way ``plans`` and ``agent_sessions`` keep it.

    ``tasks`` holds the task rows a plan is read back with (``requirement``,
    ``goal_id``, ``work_dir``, ``project_id``); a test that restarts a Planner
    sets its task there. ``ready`` holds the tasks created ready
    (``create_task``) until one is started (``start_ready_task``). Every
    journal entry gets an id; a supplement (``add_supplement``) is pending
    until ``mark_delivered``, and ``requirements`` holds a task's requirement
    edit not delivered yet (``task_changes.RequirementEdit``), as
    ``task_changes.pending`` reads them. ``gates`` holds each task's user gates
    by step id and ``gate_messages`` their discussions, written and read the
    way ``user_gates`` writes and reads them. ``waits`` holds each task's waits
    by step id, the same way ``waits`` writes and reads them.
    """

    def __init__(self) -> None:
        self.plans: dict[str, dict[str, Any]] = {}
        self.steps: dict[str, dict[str, dict[str, Any]]] = {}
        self.sessions: dict[str, dict[str, Any]] = {}
        self.selected_profile_id: dict[str, str] = {}
        self.planner_session_labels: dict[str, str] = {}
        self.tasks: dict[str, dict[str, Any]] = {}
        self.journal: dict[str, list[dict[str, Any]]] = {}
        self.ready: dict[str, dict[str, Any]] = {}
        self.workspaces: dict[int, dict[str, Any]] = {}  # step_workspaces rows by id
        self.workspace_ids = 0
        self.requirements: dict[str, Any] = {}
        self.gates: dict[str, dict[str, dict[str, Any]]] = {}
        self.gate_messages: list[dict[str, Any]] = []
        self.waits: dict[str, dict[str, dict[str, Any]]] = {}
        self._ids = iter(range(1, 1_000_000))

    async def add_supplement(self, task_id: str, text: str, *, via: str, **_: object) -> int:
        entry_id = next(self._ids)
        self.journal.setdefault(task_id, []).append({"id": entry_id, "step_id": "", "kind": "supplement",
                                                     "summary": text, "learnings": [], "via": via,
                                                     "delivered": False})
        return entry_id

    async def pending(self, task_id: str, **_: object) -> Any:
        from looper.db.task_changes import Supplement, TaskChanges

        return TaskChanges(
            tuple(Supplement(e["id"], e["summary"], e["via"]) for e in self.journal.get(task_id, [])
                  if e["kind"] == "supplement" and not e["delivered"]),
            self.requirements.get(task_id))

    async def mark_delivered(self, task_id: str, changes: Any, **_: object) -> None:
        delivered = {supplement.id for supplement in changes.supplements}
        for entry in self.journal.get(task_id, []):
            if entry.get("id") in delivered:
                entry["delivered"] = True
        if changes.requirement is not None:
            self.requirements.pop(task_id, None)

    async def versions(self, task_id: str, **_: object) -> tuple[int, int]:
        edit = self.requirements.get(task_id)
        return (edit.version if edit is not None else 0,
                max((e["id"] for e in self.journal.get(task_id, []) if e["kind"] == "supplement"), default=0))

    async def list_entries(self, task_id: str, **_: object) -> list[dict[str, Any]]:
        keys = {step["id"]: step["key"] for step in self.steps.get(task_id, {}).values()}
        return [{**entry, "step_key": keys.get(entry["step_id"], "")} for entry in self.journal.get(task_id, [])]

    async def create_task(self, *, task_id: str, status: str = "pending", **row: Any) -> dict[str, Any]:
        if status == "init":
            self.ready[task_id] = {"id": task_id, "run_no": 1, **{k: v for k, v in row.items() if k != "pool"}, "status": "pending"}
        return {"task_id": task_id, "created_at": datetime.now(timezone.utc).isoformat()}

    async def start_ready_task(self, task_id: str, **_: object) -> dict[str, Any] | None:
        return self.ready.pop(task_id, None)

    async def get_task(self, task_id: str, **_: object) -> dict[str, Any] | None:
        if task_id in self.ready:
            return {**copy.deepcopy(self.ready[task_id]), "status": "init"}
        row = self.tasks.get(task_id)
        return copy.deepcopy(row) if row is not None else None

    async def settle_completion(self, task_id: str, *, expected_run_no: int, result_summary: str,
                                plan: Any = None, **_: object) -> bool:
        if plan is not None:
            self.plans[task_id] = json.loads(json.dumps(
                {**dict(plan), "status": "completed", "run_no": expected_run_no}))
        return True

    async def save(self, task_id: str, *, plan: Any = None, steps: Any = (), journal: Any = (), gates: Any = (),
                   gate_messages: Any = (), waits: Any = (), **_: object) -> None:
        if plan is not None:
            plan_row = dict(plan)
            if plan_row.get("run_no") is None:
                task_row = self.tasks.get(task_id) or self.ready.get(task_id) or {}
                plan_row["run_no"] = task_row.get("run_no", 1)
            self.plans[task_id] = json.loads(json.dumps(plan_row))
        for step in steps:
            kept = self.steps.setdefault(task_id, {}).get(step["id"], {}).get("started_at")
            row = json.loads(json.dumps({k: v for k, v in dict(step).items() if k != "started_at"}))
            # As task_steps keeps it: the run's first start, a datetime; none for a step not started (again).
            row["started_at"] = None if row.get("status") == "pending" else kept or step.get("started_at")
            self.steps[task_id][step["id"]] = row
        for entry in journal:
            self.journal.setdefault(task_id, []).append({"id": next(self._ids), "delivered": True,
                                                         **json.loads(json.dumps(dict(entry), default=str))})
        for gate in gates:
            stored = self.gates.setdefault(task_id, {}).get(gate["step_id"])
            if stored is not None and stored["state"] in ("passed", "cancelled", "skipped"):
                continue  # a closed gate stays as it closed
            row = {"task_id": task_id, "first_reply_at": None, "reminders": 0, **(stored or {}), **dict(gate)}
            if stored is not None:
                if "gate_id" in stored:
                    row["gate_id"] = stored["gate_id"]
                if gate["state"] == "open" and stored["state"] == "discussing":
                    row["state"] = "discussing"
                row["delivered_through"] = max(stored["delivered_through"], gate["delivered_through"])
                row["turns"] = max(stored.get("turns") or 0, gate.get("turns") or 0)
                row["opened_at"] = stored["opened_at"] or gate["opened_at"]
                row["closed_at"] = stored.get("closed_at") or gate.get("closed_at")
            elif "gate_id" not in row:
                row["gate_id"] = next(self._ids)
            self.gates[task_id][gate["step_id"]] = row
        for message in gate_messages:
            self.gate_messages.append({"id": next(self._ids), "task_id": task_id, "author": None, "via": "",
                                       "agenda_item": None, "option": None, "created_at": None, **dict(message)})
        for gate in gates:
            row = self.gates[task_id][gate["step_id"]]
            late = [m for m in self.gate_messages if m["step_id"] == row["step_id"] and m["role"] == "user"
                    and m["id"] > row["delivered_through"]]
            if row["state"] in ("passed", "cancelled", "skipped") and late:
                # As ``user_gates._keep_late``: what reached the gate as it closed becomes a supplement.
                from looper.db.user_gates import LATE_VIA, late_text

                label = self.steps.get(task_id, {}).get(row["step_id"], {}).get("key", "")
                texts = [text for m in late if (text := late_text(label, m))]
                for text in texts:
                    self.journal.setdefault(task_id, []).append({
                        "id": next(self._ids), "step_id": row["step_id"], "kind": "supplement", "summary": text,
                        "learnings": [], "via": LATE_VIA, "delivered": False})
                if texts:
                    self.gate_messages.append({
                        "id": next(self._ids), "task_id": task_id, "step_id": row["step_id"], "role": "looper",
                        "kind": "late", "text": f"{len(texts)} message(s) reached this gate as it closed",
                        "author": None, "via": "", "agenda_item": None, "option": None, "created_at": None})
                row["delivered_through"] = max(m["id"] for m in late)
        kept = self.waits.setdefault(task_id, {})
        for wait in waits:
            current = kept.get(wait["step_id"])
            expect = wait["expect"] if "expect" in wait else None
            # An update names the states it still expects; a row moved first is left alone. Inserts always land.
            if current is not None and expect is not None and current.get("state") not in list(expect):
                continue
            row = {key: copy.deepcopy(value) for key, value in wait.items() if key != "expect"}
            if current is not None:
                for name in _WAIT_LOOP_COLUMNS:
                    if name in current:
                        row[name] = copy.deepcopy(current[name])
            kept[wait["step_id"]] = row

    def _gate_row(self, task_id: str, row: dict[str, Any]) -> dict[str, Any]:
        step = self.steps.get(task_id, {}).get(row["step_id"], {})
        undelivered = [m["id"] for m in self.gate_messages if m["step_id"] == row["step_id"] and m["role"] == "user"
                       and m["id"] > row["delivered_through"]]
        failed_through = row.get("failed_through") or 0
        return {**row, "step_key": step.get("key", ""), "step_index": step.get("index", 0),
                "depends_on": list(step.get("depends_on") or []),
                "waiting_for_planner": any(i > failed_through for i in undelivered),
                "not_delivered": sum(1 for i in undelivered if i <= failed_through)}

    async def list_gates(self, task_id: str, **_: object) -> list[dict[str, Any]]:
        rows = [self._gate_row(task_id, row) for row in self.gates.get(task_id, {}).values()]
        return sorted(rows, key=lambda row: row["step_index"])

    async def get_gate(self, task_id: str, label: str, **_: object) -> dict[str, Any] | None:
        return next((row for row in await self.list_gates(task_id) if row["step_key"] == label), None)

    async def pending_gate_messages(self, task_id: str, **_: object) -> list[dict[str, Any]]:
        gates = self.gates.get(task_id, {})
        return [dict(m) for m in self.gate_messages if m["role"] == "user" and m["step_id"] in gates
                and gates[m["step_id"]]["state"] in ("open", "discussing")
                and m["id"] > gates[m["step_id"]]["delivered_through"]]

    async def gate_thread(self, step_id: str, **_: object) -> list[dict[str, Any]]:
        return [dict(m) for m in self.gate_messages if m["step_id"] == step_id]

    async def record_gate_failure(
        self, step_id: str, task_id: str, *, failed_through: int, failed_at: Any,
        build_message: Any, **_: object,
    ) -> dict[str, Any] | None:
        stored = self.gates.get(task_id, {}).get(step_id)
        if stored is None or stored["state"] not in ("open", "discussing"):
            return None
        if stored["state"] == "open":
            stored["state"] = "discussing"
        prev_through = int(stored.get("failed_through") or 0)
        stored["failures"] = int(stored.get("failures") or 0) + 1 if int(failed_through) <= prev_through else 1
        stored["failed_through"] = max(prev_through, int(failed_through))
        prev_at = stored.get("failed_at")
        stored["failed_at"] = failed_at if prev_at is None else max(prev_at, failed_at)
        updated = self._gate_row(task_id, stored)
        message = build_message(updated)
        self.gate_messages.append({
            "id": next(self._ids), "task_id": task_id, "author": None, "via": "",
            "agenda_item": None, "option": None, "created_at": None, **dict(message),
        })
        return updated

    async def waits_for_planner(self, task_id: str, **_: object) -> list[dict[str, Any]]:
        """Ready, timed-out and cancel-requested waits, as ``db.waits.for_planner`` lists them, in plan order."""
        steps = self.steps.get(task_id, {})
        rows = []
        for step_id, row in self.waits.get(task_id, {}).items():
            if row.get("state") not in ("ready", "timed_out", "cancel_requested"):
                continue
            step = steps.get(step_id, {})
            rows.append({**copy.deepcopy(row), "step_key": step.get("key", ""), "step_index": step.get("index", 0),
                         "depends_on": list(step.get("depends_on") or [])})
        return sorted(rows, key=lambda row: (row["step_index"], row["step_id"]))

    async def add_gate_message(self, task_id: str, label: str, message: Any, **_: object) -> tuple[Any, Any]:
        """The user writes ``message`` in the task's gate ``label``, as ``user_gates.add_user_message`` adds it."""
        gate = await self.get_gate(task_id, label)
        if gate is None:
            return None, None
        row = self.gates[task_id][gate["step_id"]]
        if row["state"] not in ("open", "discussing"):
            return gate, None
        row["state"] = "discussing"
        row["first_reply_at"] = row.get("first_reply_at") or "2026-10-17T00:00:00+00:00"
        added = {"id": next(self._ids), "step_id": gate["step_id"], "task_id": task_id, "role": "user",
                 "kind": "message", "author": None, "via": "dashboard", "agenda_item": None, "option": None,
                 "created_at": None, **dict(message)}
        self.gate_messages.append(added)
        return await self.get_gate(task_id, label), dict(added)

    async def load(self, task_id: str, **_: object) -> dict[str, Any] | None:
        if task_id not in self.plans:
            return None
        task = self.tasks.get(task_id, {})
        rows = []
        for step in sorted(self.steps.get(task_id, {}).values(), key=lambda s: s["index"]):
            row = {k: v for k, v in step.items() if k not in ("index", "key")}
            rows.append({**row, "step_index": step["index"], "step_key": step["key"]})
        plan = {"task_id": task_id, **self.plans[task_id],
                **{k: task.get(k, "") for k in ("requirement", "goal_id", "work_dir", "project_id")}}
        keys = {step["id"]: step["key"] for step in self.steps.get(task_id, {}).values()}
        journal = [{**entry, "step_key": keys.get(entry["step_id"], "")} for entry in self.journal.get(task_id, [])]
        gates = {row["step_id"]: row for row in await self.list_gates(task_id)}
        waits = {step_id: copy.deepcopy(row) for step_id, row in self.waits.get(task_id, {}).items()}
        return {"plan": plan, "steps": rows, "journal": journal, "gates": gates, "waits": waits}

    async def next_workspace_id(self, **_: object) -> int:
        self.workspace_ids += 1
        return self.workspace_ids

    async def save_workspace(self, row: Any, **_: object) -> None:
        self.workspaces[int(row["id"])] = dict(row)

    async def list_workspaces(self, task_id: str, **_: object) -> list[dict[str, Any]]:
        return [dict(row) for _, row in sorted(self.workspaces.items()) if row["task_id"] == task_id]

    async def list_kept_workspaces(self, **_: object) -> list[dict[str, Any]]:
        return [{**row, "task_status": self.tasks.get(row["task_id"], {}).get("status", "running")}
                for _, row in sorted(self.workspaces.items()) if row.get("removed_at") is None]

    async def save_session(self, agent_id: str, session_id: str | None, totals: Any, *,
                           runtime_type: str | None = None, profile_id: str | None = None,
                           provider_id: str | None = None, clean_start: bool = False, **_: object) -> None:
        self.sessions[agent_id] = {"session_id": session_id, "session_totals": dict(totals),
                                   "runtime_type": runtime_type, "profile_id": profile_id, "provider_id": provider_id,
                                   "clean_start": clean_start,
                                   "selected_profile_id": self.selected_profile_id.get(agent_id)}

    async def select_profile(self, agent_id: str, profile_id: str | None, **_: object) -> None:
        if profile_id is None:
            self.selected_profile_id.pop(agent_id, None)
        else:
            self.selected_profile_id[agent_id] = profile_id
        if agent_id in self.sessions:
            self.sessions[agent_id]["selected_profile_id"] = profile_id
        else:
            self.sessions[agent_id] = {"session_id": None, "session_totals": {}, "runtime_type": None,
                                       "profile_id": None, "clean_start": False,
                                       "selected_profile_id": profile_id}

    async def get_session(self, agent_id: str, **_: object) -> dict[str, Any] | None:
        saved = self.sessions.get(agent_id)
        return None if saved is None else {**saved, "session_totals": dict(saved["session_totals"])}

    async def other_live_task_has_session(self, session_id: str, task_id: str, **_: object) -> bool:
        """The in-memory form of ``agent_sessions.other_live_task_has_session``."""
        from looper.db.tasks import ACTIVE_STATUSES

        if not session_id:
            return False
        for other_id, task in self.tasks.items():
            if other_id == task_id or task.get("status") not in ACTIVE_STATUSES:
                continue
            saved = self.sessions.get(f"planner-{other_id}")
            if saved and saved.get("session_id") == session_id:
                return True
        return False

    async def set_planner_session_label(self, task_id: str, label: str, **_: object) -> None:
        """The in-memory form of ``tasks.set_planner_session_label``."""
        self.planner_session_labels[task_id] = label


async def _created_project(
    *, name: str, description: str = "", work_dir: str = "", background: str = "", **_: object,
) -> dict:
    return {"id": "proj-000000000000", "name": name, "description": description, "work_dir": work_dir,
            "background": background}


@pytest.fixture(autouse=True)
def _fallback_switch_without_a_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    """A launch test with no database pool has unreadable settings, and an unreadable cross-runtime fallback
    switch counts as refuse (a security switch fails closed), which would stop every such launch. Those tests
    are about something else, so the switch reads as its default (no row, allow) while no pool exists. A test
    with a pool reads the real row; a test of the fail-closed read replaces ``get_settings`` itself."""
    from looper.agents import fallback_policy
    from looper.db.connection import PoolNotInitializedError

    real = fallback_policy.system_settings.get_settings

    async def get_settings(keys, pool=None):
        try:
            return await real(keys, pool=pool)
        except PoolNotInitializedError:
            return {}

    monkeypatch.setattr(fallback_policy.system_settings, "get_settings", get_settings)


@pytest.fixture(autouse=True)
def _root_log_level() -> Iterator[None]:
    """Every test starts with the root logger at WARNING, Python's default. serve, mcp-server and the claude-code
    MCP entry set it to INFO in-process (log_redaction.log_to_stderr); without this, caplog in a later test of the
    same worker sees INFO records or not depending on which tests ran before it."""
    root = logging.getLogger()
    root.setLevel(logging.WARNING)
    yield
    root.setLevel(logging.WARNING)


@pytest.fixture(autouse=True)
def _run_output_gate_open() -> Iterator[None]:
    """A test that degrades a lease pauses the process-wide run-output gate; no later test in this worker may
    start with it closed (its run readers would wait for ever)."""
    yield
    output_gate = sys.modules.get("looper.agents.output_gate")
    if output_gate is not None:
        output_gate.reset()


@pytest.fixture(autouse=True)
def _gate_command_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Gate lists belong to one server lifetime, not to earlier tests in this worker."""
    # An unimported module has no state to reset; do not load the agent stack for CLI-only tests.
    gate_commands = sys.modules.get("looper.agents.gate_commands")
    if gate_commands is None:
        return

    monkeypatch.setattr(gate_commands, "_snapshots", {})
    monkeypatch.setattr(gate_commands, "_pending", {})


@pytest.fixture(autouse=True)
def _no_cost_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """The process-wide cost guard is created lazily from the cached settings; a test that enforces a budget must not
    leave that guard behind for later tests in the same worker."""
    cost_guard = sys.modules.get("looper.agents.cost_guard")
    if cost_guard is None:
        return

    monkeypatch.setattr(cost_guard, "_guard", None)


@pytest.fixture(autouse=True)
def _own_task_end_listeners(monkeypatch: pytest.MonkeyPatch) -> None:
    """Task-end listeners live in a module-level list that the server fills once at startup. A test that starts the
    server in-process and does not reach its shutdown leaves a listener bound to a closed loop and pool; every task end
    in a later test of the same worker then logged "a task-end listener failed". Each test gets its own empty list."""
    task_rows = sys.modules.get("looper.db.tasks")
    if task_rows is None:
        return

    monkeypatch.setattr(task_rows, "task_ended_listeners", [])


@pytest.fixture(autouse=True)
def _own_profile_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Whether the operator profile keeps group turns out of main (its switch, and the flag that main's session holds
    it) is process-wide state that a turn or a settings update sets; no test inherits it from an earlier one."""
    session_routing = sys.modules.get("looper.agents.session_routing")
    if session_routing is None:
        return

    monkeypatch.setattr(session_routing, "_profile_isolation", False)
    monkeypatch.setattr(session_routing, "_main_holds_profile", False)


@pytest.fixture(autouse=True)
def _no_live_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    """The runs going on now and their token windows belong to one test, not to earlier recorders in this worker."""
    live_runs = sys.modules.get("looper.agents.live_runs")
    if live_runs is None:
        return

    import weakref

    monkeypatch.setattr(live_runs, "_live", weakref.WeakSet())
    monkeypatch.setattr(live_runs, "_ended", [])


def own_resident_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give the process-wide resident pool a new, empty one (the autouse fixture below, and the test that checks it)."""
    manager_routing = sys.modules.get("looper.agents.tiers.manager_routing")
    if manager_routing is None:
        return

    monkeypatch.setattr(manager_routing, "pool", manager_routing.ResidentPool())


@pytest.fixture(autouse=True)
def _own_resident_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    """The resident pool lists the routers of the Managers alive in this process. A Manager an earlier test built with
    a stand-in session stays in the process-wide pool until the garbage collector frees it, and the metrics API's
    resident count then failed on the stand-in (503) in whichever test ran next in that worker. Each test gets its own."""
    own_resident_pool(monkeypatch)


def own_task_manager_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop a task Manager pool an earlier test left in this process (the autouse fixture below, and the test that
    checks it)."""
    task_manager = sys.modules.get("looper.agents.tiers.task_manager")
    if task_manager is None:
        return

    monkeypatch.setattr(task_manager, "_pool", None)


@pytest.fixture(autouse=True)
def _own_task_manager_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    """The task Manager pool is one per process. A test that builds one and does not shut it down leaves it for the
    next test on that worker; deleting a task then forgets a manager session through a database pool that test never
    opened. Each test starts without that leftover."""
    own_task_manager_pool(monkeypatch)


def clear_dsh_key_handoff() -> None:
    """Drop armed DSH key handoffs and cancel their expiry timers (the autouse fixture below, and the test that
    checks it)."""
    handoff = sys.modules.get("looper.agents.dsh_key_handoff")
    if handoff is None:
        return
    with handoff._lock:
        handoff._keys.clear()
        for token in list(handoff._timers):
            handoff._cancel_timer(token)


@pytest.fixture(autouse=True)
def _clean_dsh_key_handoff() -> Iterator[None]:
    """Tool-less DSH ``Launch.environment()`` arms a process-wide handoff token and a 30-second expiry timer. A test
    that inspects the environment without spawning leaves both behind for later tests in the same worker; clear the
    registry and cancel any leftover timers around each test."""
    clear_dsh_key_handoff()
    yield
    clear_dsh_key_handoff()


def _assert_dsh_handoff_cleared_after_teardown(item: pytest.Item) -> None:
    """The check on the other side of ``_clean_dsh_key_handoff``'s yield.

    A test stashes the handoff it left armed. This runs after fixture teardown, so removing that fixture's
    ``autouse`` leaves the handoff in place and fails the test. Nothing here prints a key, a token or an environment.
    """
    state = getattr(item, "_dsh_handoff_leftover", None)
    if not state:
        return
    del item._dsh_handoff_leftover
    handoff = sys.modules.get("looper.agents.dsh_key_handoff")
    if handoff is None or handoff._keys or handoff._timers:
        raise AssertionError("a DSH key handoff outlived the test")
    if any(not timer.finished.is_set() for timer in state["timers"]):
        raise AssertionError("a DSH key handoff timer was not cancelled")
    for env in state["envs"]:
        try:
            _child, fd = handoff.take(env)
        except RuntimeError as exc:
            if "not registered" not in str(exc):
                raise
            continue
        if fd is not None:
            os.close(fd)
        raise AssertionError("a DSH key handoff could still be taken after the test")


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item: pytest.Item, nextitem: pytest.Item | None):
    """Fixture teardown, including ``_clean_dsh_key_handoff``, finishes before the leftover-handoff check."""
    yield
    _assert_dsh_handoff_cleared_after_teardown(item)


@pytest.fixture(autouse=True)
def _chat_stop_default_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test starts with the chat's settings at their pre-default-on baseline (``chat_settings``: stopping a
    reply, completion turns, the delivery layer and the morning brief off), whatever an earlier one set."""
    from looper.agents import chat_settings, persona, session_routing

    monkeypatch.setattr(session_routing, "_scenario_routing", {})

    # Stopping a reply ships on by default; keep the pre-default-on baseline here so legacy unbound
    # ``ManagerOps.begin_turn`` tests do not trip turn-binding enforcement, and restore via ``shipped_defaults``.
    monkeypatch.setattr(chat_settings, "_stop_enabled", False)
    # Completion turns ship dm_only. The suite's notice paths assume the earlier off; the real default is pinned in
    # tests/test_chat_settings_db.py and tests/test_completion_default_on_db.py. The six Manager-context switches
    # also ship on; this fixture keeps the earlier off, and shipped_defaults restores them.
    monkeypatch.setattr(chat_settings, "_completion_turns", chat_settings.CompletionTurns.OFF)
    monkeypatch.setattr(chat_settings, "_completion_turns_explicit", False)
    monkeypatch.setattr(chat_settings, "_metrics_enabled", False)
    monkeypatch.setattr(chat_settings, "_research_order", False)
    monkeypatch.setattr(chat_settings, "_delivery_guard_enabled", False)
    monkeypatch.setattr(chat_settings, "_delivery_enabled", chat_settings.DEFAULT_DELIVERY_ENABLED)
    monkeypatch.setattr(chat_settings, "_morning_brief_enabled", chat_settings.DEFAULT_MORNING_BRIEF_ENABLED)
    monkeypatch.setattr(chat_settings, "_morning_brief_time", chat_settings.DEFAULT_MORNING_BRIEF_TIME)
    monkeypatch.setattr(chat_settings, "_morning_brief_cutoff", None)
    monkeypatch.setattr(chat_settings, "_morning_brief_task_sections",
                        chat_settings.DEFAULT_MORNING_BRIEF_TASK_SECTIONS)
    monkeypatch.setattr(persona, "_current", persona.Persona())
    monkeypatch.setattr(persona, "_warned", None)
    monkeypatch.setattr(chat_settings, "_turn_context_enabled", False)
    monkeypatch.setattr(chat_settings, "_turn_context_explicit", False)
    monkeypatch.setattr(chat_settings, "_research_order_explicit", False)
    monkeypatch.setattr(chat_settings, "_delivery_guard_explicit", False)
    monkeypatch.setattr(chat_settings, "_metrics_explicit", False)
    monkeypatch.setattr(chat_settings, "_timezone", None)
    monkeypatch.setattr(chat_settings, "_reply_language", "zh-CN")


def _pre_default_on_switches() -> tuple[tuple[Any, str], ...]:
    from looper.agents import chat_settings
    from looper.agents.tiers import state_view
    from looper.db import ledger

    return ((chat_settings, "DEFAULT_STOP_ENABLED"),
            (chat_settings, "DEFAULT_RESEARCH_ORDER"), (chat_settings, "DEFAULT_METRICS_ENABLED"),
            (chat_settings, "DEFAULT_DELIVERY_GUARD_ENABLED"), (chat_settings, "DEFAULT_TURN_CONTEXT_ENABLED"),
            (state_view, "DEFAULT_ENABLED"), (ledger, "DEFAULT_ENABLED"))


@pytest.fixture(autouse=True)
def _pre_default_on_world(monkeypatch: pytest.MonkeyPatch) -> dict[tuple[Any, str], bool]:
    """Default-on switches (reply stop, stable context, turn context, research order, delivery guard, ledger, metrics)
    ship on by default. A test written against the old default (off) sees an empty settings table the way an explicit
    stored ``false`` made it behave, which the default-on change promises is unchanged. Returns the shipped values;
    tests of the shipped default use the ``shipped_defaults`` fixture."""
    shipped: dict[tuple[Any, str], bool] = {}
    for module, name in _pre_default_on_switches():
        shipped[(module, name)] = getattr(module, name)
        monkeypatch.setattr(module, name, False)
    return shipped


@pytest.fixture
def shipped_defaults(monkeypatch: pytest.MonkeyPatch,
                     _pre_default_on_world: dict[tuple[Any, str], bool]) -> None:
    """The default-on switches at their shipped values (an empty settings table turns them on)."""
    from looper.agents import chat_settings

    for (module, name), value in _pre_default_on_world.items():
        monkeypatch.setattr(module, name, value)
    for attr, name in (("_stop_enabled", "DEFAULT_STOP_ENABLED"),
                       ("_metrics_enabled", "DEFAULT_METRICS_ENABLED"), ("_research_order", "DEFAULT_RESEARCH_ORDER"),
                       ("_delivery_guard_enabled", "DEFAULT_DELIVERY_GUARD_ENABLED"),
                       ("_turn_context_enabled", "DEFAULT_TURN_CONTEXT_ENABLED")):
        monkeypatch.setattr(chat_settings, attr, getattr(chat_settings, name))


@pytest.fixture(scope="session", autouse=True)
def _no_operator_codex_login(tmp_path_factory: pytest.TempPathFactory) -> Any:
    """No test reaches the operator's Codex login: the login file a Codex login run links to is ``auth.json`` in
    the server's ``CODEX_HOME`` (``runtimes.codex_login.login_file``), here an empty directory of the session's."""
    previous = os.environ.get("CODEX_HOME")
    os.environ["CODEX_HOME"] = str(tmp_path_factory.mktemp("codex-home"))
    yield
    if previous is None:
        os.environ.pop("CODEX_HOME", None)
    else:
        os.environ["CODEX_HOME"] = previous


@pytest.fixture(scope="session", autouse=True)
def _no_operator_grok_login(tmp_path_factory: pytest.TempPathFactory) -> Any:
    """No test reaches the operator's Grok login: the login file a Grok run links to is ``auth.json`` in the
    server's ``GROK_HOME`` (``runtimes.grok_login.login_file``), here an empty directory of the session's."""
    previous = os.environ.get("GROK_HOME")
    os.environ["GROK_HOME"] = str(tmp_path_factory.mktemp("grok-home"))
    yield
    if previous is None:
        os.environ.pop("GROK_HOME", None)
    else:
        os.environ["GROK_HOME"] = previous


@pytest.fixture(autouse=True)
def _no_operator_cursor_mcp(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Cursor Agent launch refuses while the operator's own ``~/.cursor/mcp.json`` configures a server
    (``cursor_login.user_mcp_refusal``); no test reads the machine's file. A test of the refusal puts the real
    file name back and sets HOME itself."""
    from looper.agents.runtimes import cursor_agent

    monkeypatch.setattr(cursor_agent.cursor_login, "USER_MCP_FILE", "/dev/null/mcp.json")
    # Tests see the layout where a run keeps the operator's HOME, whatever system they run on; a test of the
    # private HOME turns it on (``cursor_login.isolates_home``).
    monkeypatch.setattr(cursor_agent.cursor_login, "isolates_home", lambda: False)


@pytest.fixture(scope="session", autouse=True)
def _no_real_lark_cli(tmp_path_factory: pytest.TempPathFactory) -> Any:
    """No test reaches the operator's lark-cli (its signed-in bot and user): a ``lark-cli`` that refuses every call
    comes first on PATH; a test that needs one puts the stand-in of ``lark_cli_stand_in`` before it."""
    directory = tmp_path_factory.mktemp("no-lark-cli")
    fake_claude(directory / "lark-cli", "import json, sys\n"
                "print(json.dumps({'ok': False, 'error': {'message': 'lark-cli is not available in tests'}}),"
                " file=sys.stderr)\nsys.exit(2)\n")
    previous = os.environ.get("PATH", "")
    os.environ["PATH"] = f"{directory}{os.pathsep}{previous}"
    yield
    os.environ["PATH"] = previous


@pytest.fixture(scope="session")
def _stub_claude(tmp_path_factory: pytest.TempPathFactory) -> Path:
    stub = tmp_path_factory.mktemp("stub-claude") / "claude"
    fake_claude(stub, "import sys\nsys.stdin.read()\n")
    return stub


@pytest.fixture
def stub_claude_on_path(_stub_claude: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Make a bare ``claude`` resolve to a stub that answers nothing.

    Each task's Planner starts ``claude`` as soon as it gets its task, so a
    message-flow test that routes a task without a stand-in binary would
    otherwise reach the real CLI (and spend money). The stub waits for its
    stdin to close and exits without output.
    """
    monkeypatch.setenv("PATH", f"{_stub_claude.parent}{os.pathsep}{os.environ.get('PATH', '')}")
    return _stub_claude


_PLANNER_CLAUDE = """\
import fcntl, hashlib, json, os, sys, time
STATE = {state!r}
SESSION = os.path.join(STATE, hashlib.sha256(os.fsencode(os.getcwd())).hexdigest()) if {sessions_by_cwd!r} else STATE
os.makedirs(SESSION, exist_ok=True)
REPLIES = json.loads({replies!r})
AUTONOMOUS = json.loads({autonomous!r})
DENIED = json.loads({denied!r})
WRITES = json.loads({writes!r})
def log(name, value):
    # One write of the whole line, so a reader never sees a record without its newline except mid-write.
    fd = os.open(os.path.join(STATE, name), os.O_WRONLY | os.O_APPEND | os.O_CREAT)
    try:
        os.write(fd, (json.dumps(value) + '\\n').encode())
    finally:
        os.close(fd)
log('argv.jsonl', sys.argv[1:])
log('pids.jsonl', os.getpid())
# Like Claude resuming a session it no longer has: an error result without an init event.
if {forget_sessions!r} and '--resume' in sys.argv:
    sys.stdin.readline()
    print(json.dumps({{'type': 'result', 'subtype': 'error_during_execution', 'is_error': True, 'num_turns': 0,
                      'total_cost_usd': 0, 'errors': ['No conversation found with session ID: '
                                                      + sys.argv[sys.argv.index('--resume') + 1]]}}), flush=True)
    sys.exit(0)
# Like Claude, read the appended system prompt's file when the process starts.
if any(f in sys.argv for f in ('--append-system-prompt-file', '--system-prompt-file')):
    log('prompts.jsonl', open(sys.argv[sys.argv.index(next(f for f in ('--append-system-prompt-file', '--system-prompt-file') if f in sys.argv)) + 1], encoding='utf-8').read())
counter = os.path.join(SESSION, 'turns')
# Like Claude, a process that resumes a session carries on from the session's running total.
session_cost = os.path.join(SESSION, 'session_cost')
cost = float(open(session_cost).read()) if '--resume' in sys.argv and os.path.exists(session_cost) else 0.0
def emit(event):
    print(json.dumps(event), flush=True)
for line in sys.stdin:
    # Several Planners may share this stand-in: never read another process's truncated counter.
    with open(counter + '.lock', 'w') as counter_lock:
        fcntl.flock(counter_lock, fcntl.LOCK_EX)
        n = int(open(counter).read()) + 1 if os.path.exists(counter) else 1
        open(counter, 'w').write(str(n))
    message = json.loads(line)
    log('turns.jsonl', {{'pid': os.getpid(), 'text': message['message']['content']}})
    reply = REPLIES[n - 1] if n <= len(REPLIES) else REPLIES[-1]
    # Like Claude Code 2.1.285 run with --replay-user-messages: the message's lifecycle and its replay
    # carry its uuid, and so does the result that answers it.
    mid = message.get('uuid') or 'claude-named-%d' % n
    if reply == '<blocked>':
        emit({{'type': 'command_lifecycle', 'command_uuid': mid, 'state': 'queued'}})
        emit({{'type': 'system', 'subtype': 'informational',
              'content': 'UserPromptSubmit operation blocked by hook: Request Blocked by Security Policy'}})
        continue
    for state in ('queued', 'started'):
        emit({{'type': 'command_lifecycle', 'command_uuid': mid, 'state': state, 'session_id': 'sess-p'}})
    emit({{'type': 'system', 'subtype': 'init', 'session_id': 'sess-p', 'model': 'fake'}})
    emit({{'type': 'user', 'message': {{'role': 'user', 'content': message['message']['content']}},
          'session_id': 'sess-p', 'parent_tool_use_id': None, 'uuid': mid, 'isReplay': True}})
    if reply == '<exit>':
        sys.exit(3)
    if reply == '<hang>':
        time.sleep(60)
    answers = {{'session_id': 'sess-p', 'user_message_uuid': mid, 'user_message_uuids': [mid]}}
    if reply == '<error>':
        emit({{'type': 'result', 'subtype': 'error_during_execution', 'is_error': True, 'total_cost_usd': cost,
              **answers}})
    elif reply == '<budget>':
        # Like Claude Code 2.1.285 run with --max-budget-usd: the request is made and paid, then the turn
        # ends at the cap without a reply.
        cost += 0.25
        open(session_cost, 'w').write(str(cost))
        emit({{'type': 'result', 'subtype': 'error_max_budget_usd', 'is_error': True, 'total_cost_usd': cost,
              'errors': ['Reached maximum budget ($0.1)'], **answers}})
    else:
        cost += 0.25
        open(session_cost, 'w').write(str(cost))
        for name, content in WRITES.get(str(n), {{}}).items():  # a turn that changes files all the same
            open(os.path.join(os.getcwd(), name), 'w').write(content)
        emit({{'type': 'assistant', 'message': {{'content': [{{'type': 'text', 'text': reply}}]}},
              'parent_tool_use_id': None}})
        emit({{'type': 'result', 'subtype': 'success', 'is_error': False, 'result': reply, 'total_cost_usd': cost,
              **answers, **({{'permission_denials': DENIED[str(n)]}} if str(n) in DENIED else {{}})}})
    emit({{'type': 'command_lifecycle', 'command_uuid': mid, 'state': 'completed', 'session_id': 'sess-p'}})
    if str(n) in AUTONOMOUS:
        # Like Claude once background work started in this turn ends: a turn of its own, answering no message.
        cost += 0.25
        open(session_cost, 'w').write(str(cost))
        emit({{'type': 'system', 'subtype': 'task_notification', 'task_id': 'bg-%d' % n, 'status': 'completed',
              'session_id': 'sess-p'}})
        emit({{'type': 'system', 'subtype': 'init', 'session_id': 'sess-p', 'model': 'fake'}})
        emit({{'type': 'assistant', 'message': {{'content': [{{'type': 'text', 'text': AUTONOMOUS[str(n)]}}]}},
              'parent_tool_use_id': None}})
        emit({{'type': 'result', 'subtype': 'success', 'is_error': False, 'result': AUTONOMOUS[str(n)],
              'session_id': 'sess-p', 'total_cost_usd': cost,
              'origin': {{'kind': 'task-notification', 'producer': 'session-task'}}}})
if {linger!r}:
    time.sleep(60)
"""


class FakePlannerClaude:
    """A stand-in resident ``claude`` for a task's Planner.

    It reads stream-json user turns like the real CLI and answers turn N with
    ``replies[N-1]`` (the last reply repeats), counting turns across restarts.
    Like Claude, each result's ``total_cost_usd`` is its session's running
    total (0.25 per answered turn), which a process started with ``--resume``
    carries on from. A reply of ``<exit>`` exits mid-turn
    without a result, ``<hang>`` never answers, ``<error>`` ends the turn
    with an error result and ``<budget>`` ends it at its ``--max-budget-usd`` cap
    (0.25 spent, no reply). With ``linger`` it keeps running after its stdin
    closes; with ``forget_sessions`` it answers any ``--resume`` the way Claude
    answers one for a session it no longer has: an error result, no init. It logs its argv, pid, the system prompt its file held at start
    and every turn it reads. Like Claude Code 2.1.285, each turn's lifecycle
    events, the replay of its message and its result carry the message's uuid.
    After turn N, ``autonomous[N]`` is the reply of a turn it runs on its own, as
    Claude does once background work ends (0.25 more). Turn N's result reports
    ``denied[N]`` as its ``permission_denials``, the tool calls Claude Code refused,
    and turn N writes ``writes[N]`` (file name to content) into its working directory.
    With ``sessions_by_cwd``, concurrent tasks keep separate turn counts and costs
    in each working directory's session; the logs still collect all processes.
    """

    def __init__(
        self, state: Path, replies: tuple[str, ...], *, linger: bool = False, forget_sessions: bool = False,
        autonomous: dict[int, str] | None = None, denied: dict[int, list[dict[str, Any]]] | None = None,
        writes: dict[int, dict[str, str]] | None = None, sessions_by_cwd: bool = False,
    ) -> None:
        self.state = state
        self.bin = fake_claude(state / "fake-claude", _PLANNER_CLAUDE.format(
            state=str(state), replies=json.dumps(replies), linger=linger, forget_sessions=forget_sessions,
            sessions_by_cwd=sessions_by_cwd,
            autonomous=json.dumps({str(turn): text for turn, text in (autonomous or {}).items()}),
            denied=json.dumps({str(turn): calls for turn, calls in (denied or {}).items()}),
            writes=json.dumps({str(turn): files for turn, files in (writes or {}).items()}),
        ))

    def _log(self, name: str) -> list[Any]:
        path = self.state / name
        # Only newline-terminated records are committed; a half-written tail is read on the next poll.
        return [json.loads(line) for line in path.read_text().split("\n")[:-1]] if path.exists() else []

    def argvs(self) -> list[list[str]]:
        return self._log("argv.jsonl")

    def pids(self) -> list[int]:
        return self._log("pids.jsonl")

    def turns(self) -> list[dict[str, Any]]:
        return self._log("turns.jsonl")

    def prompts(self) -> list[str]:
        """The appended system prompt each started process read from its file."""
        return self._log("prompts.jsonl")


@pytest.fixture
def planner_claude(tmp_path_factory: pytest.TempPathFactory) -> Callable[..., FakePlannerClaude]:
    """Build a ``FakePlannerClaude`` answering with the given replies."""

    def make(
        *replies: str, linger: bool = False, forget_sessions: bool = False, autonomous: dict[int, str] | None = None,
        denied: dict[int, list[dict[str, Any]]] | None = None, writes: dict[int, dict[str, str]] | None = None,
        sessions_by_cwd: bool = False,
    ) -> FakePlannerClaude:
        return FakePlannerClaude(
            tmp_path_factory.mktemp("planner-claude"), replies, linger=linger, forget_sessions=forget_sessions,
            autonomous=autonomous, denied=denied, writes=writes, sessions_by_cwd=sessions_by_cwd,
        )

    return make


@pytest.fixture
def agent_db(monkeypatch: pytest.MonkeyPatch, stub_claude_on_path: Path) -> SimpleNamespace:
    """Record the agent tiers' database writes instead of needing PostgreSQL.

    The agent system treats PostgreSQL as a hard dependency, so message-flow
    tests would otherwise stop at the first unguarded write. Each write becomes
    an ``AsyncMock`` returning ``None`` (``create_project`` returns the new
    project's row), and each read answers as an empty database. The plans and
    sessions the agents save, the tasks created ready and the step workspaces
    are kept in memory (``store``, a ``_PlanStore``) and read back from there:
    ``save_plan``, ``load_plan``, ``save_session``, ``get_session``,
    ``create_task``, ``get_task``, ``start_ready_task`` and the ``*_workspace*`` ones are
    mocks around it. The returned namespace exposes them by
    name so a test can assert what was persisted. A bare ``claude`` is a stub
    that never answers (``stub_claude_on_path``).
    """
    import importlib
    from unittest.mock import AsyncMock

    from looper.agents.tiers import planner as planner_module

    db = SimpleNamespace()
    for module_name, function in _AGENT_DB_WRITES:
        if function == "create_project":
            mock = AsyncMock(side_effect=_created_project)
        else:
            # Record creation returns an id; recovery returns the number of interrupted events.
            mock = AsyncMock(return_value={
                "start_record": 1, "recover": 0,
                "update_task_status": True, "update_task_phase": True, "settle_completion": True,
            }.get(function))
        monkeypatch.setattr(importlib.import_module(f"looper.db.{module_name}"), function, mock)
        setattr(db, function, mock)
    for module_name, function, value in _AGENT_DB_READS:
        mock = AsyncMock(return_value=value)
        monkeypatch.setattr(importlib.import_module(f"looper.db.{module_name}"), function, mock)
        setattr(db, f"manager_{function}" if module_name == "manager_installs" else function, mock)
    from looper.db import agent_sessions, connection as db_connection, journal as db_journal, plans, step_workspaces, task_changes, tasks
    from looper.db import user_gates, waits as db_waits

    db.store = store = _PlanStore()
    for module, name, function, method in (
        (plans, "save_plan", "save", store.save), (plans, "load_plan", "load", store.load),
        (agent_sessions, "save_session", "save_session", store.save_session),
        (agent_sessions, "get_session", "get_session", store.get_session),
        (agent_sessions, "select_profile", "select_profile", store.select_profile),
        (agent_sessions, "other_live_task_has_session", "other_live_task_has_session",
         store.other_live_task_has_session),
        (tasks, "set_planner_session_label", "set_planner_session_label", store.set_planner_session_label),
        (tasks, "create_task", "create_task", store.create_task),
        (tasks, "get_task", "get_task", store.get_task),
        (tasks, "start_ready_task", "start_ready_task", store.start_ready_task),
        (tasks, "settle_completion", "settle_completion", store.settle_completion),
        (step_workspaces, "next_workspace_id", "next_id", store.next_workspace_id),
        (step_workspaces, "save_workspace", "save", store.save_workspace),
        (step_workspaces, "list_workspaces", "list_for_task", store.list_workspaces),
        (step_workspaces, "list_kept_workspaces", "list_kept", store.list_kept_workspaces),
        (task_changes, "add_supplement", "add_supplement", store.add_supplement),
        (task_changes, "pending_changes", "pending", store.pending),
        (task_changes, "mark_delivered", "mark_delivered", store.mark_delivered),
        (task_changes, "change_versions", "versions", store.versions),
        (db_journal, "list_entries", "list_entries", store.list_entries),
        (user_gates, "list_gates", "list_for_task", store.list_gates),
        (user_gates, "get_gate", "get", store.get_gate),
        (user_gates, "pending_gate_messages", "pending", store.pending_gate_messages),
        (user_gates, "gate_thread", "thread", store.gate_thread),
        (user_gates, "add_gate_message", "add_user_message", store.add_gate_message),
        (user_gates, "record_gate_failure", "record_failure", store.record_gate_failure),
    ):
        mock = AsyncMock(side_effect=method)
        monkeypatch.setattr(module, function, mock)
        setattr(db, name, mock)
    # A transaction on the in-memory store: its writes go straight to the store, the connection is a placeholder.
    @contextlib.asynccontextmanager
    async def _transaction() -> Any:
        yield None

    monkeypatch.setattr(db_connection, "transaction", _transaction)
    # The Planner imports these by name rather than through their module.
    monkeypatch.setattr(planner_module, "update_task_phase", db.update_task_phase)
    monkeypatch.setattr(planner_module, "settle_completion", db.settle_completion)
    # Agent tests never ask the loop which waits are ready; that read stays off the real database and on the
    # in-memory rows (a copy, so a delivery cannot change the stored row before its save).
    db.for_planner = AsyncMock(side_effect=store.waits_for_planner)
    monkeypatch.setattr(db_waits, "for_planner", db.for_planner)
    return db


class _Installed:
    """The catalog items the stubbed database lists as installed (``list_installed``), with their files.

    ``global_rows`` are installed globally for every role; ``project_rows``
    maps a project to the skills written in it and installed there for the
    Planner, Workers and Reviewers.
    """

    TASK_ROLES = ("planner", "worker", "reviewer")

    def __init__(self, agent_db: SimpleNamespace) -> None:
        self.global_rows: list[dict[str, Any]] = []
        self.project_rows: dict[str, list[dict[str, Any]]] = {}
        self.files: dict[str, list[dict[str, Any]]] = {}
        agent_db.list_installed.side_effect = self.list_installed
        agent_db.get_item_files.side_effect = lambda item_id, **_: [dict(f) for f in self.files[item_id]]

    def item(self, item_id: str, kind: str, name: str, origin: str, owner: str | None,
             contents: dict[str, str]) -> dict[str, Any]:
        import hashlib

        from looper.agents.library import item_sha256

        files = [{"path": path, "content": text, "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                  "executable": False} for path, text in sorted(contents.items())]
        self.files[item_id] = files
        return {"id": item_id, "kind": kind, "name": name, "origin": origin, "owner_project_id": owner,
                "sha256": item_sha256(files)}

    async def list_installed(self, role: str, project_id: str | None, **_: Any) -> list[dict[str, Any]]:
        rows = [{**row, "scope": "global"} for row in self.global_rows]
        if project_id and role in self.TASK_ROLES:
            rows += [{**row, "scope": "project"} for row in self.project_rows.get(project_id, [])]
        return sorted(rows, key=lambda row: (row["kind"], row["name"]))


@pytest.fixture
def _installed(agent_db: SimpleNamespace) -> _Installed:
    return _Installed(agent_db)


@pytest.fixture
def enabled_library(_installed: _Installed) -> Callable[..., list[dict[str, Any]]]:
    """Install catalog items globally for every role: ``enabled_library((kind, name, {path: content}), ...)``.

    The stubbed database then lists those items as installed (each with the
    version hash of its files) and hands out their files; it returns the item
    rows. Calling it again replaces the global installs.
    """
    import hashlib

    def set_items(*items: tuple[str, str, dict[str, str]]) -> list[dict[str, Any]]:
        _installed.global_rows = [
            _installed.item("lib-" + hashlib.sha256(f"{kind}:{name}".encode()).hexdigest()[:12], kind, name,
                            "machine", None, contents)
            for kind, name, contents in items
        ]
        return [dict(row) for row in _installed.global_rows]

    return set_items


@pytest.fixture
def project_skills(_installed: _Installed) -> Callable[..., list[dict[str, Any]]]:
    """Write skills in projects, each installed in its project for the task roles:
    ``project_skills((project_id, name, description, content), ...)``.

    Each is a catalog item of origin ``project`` whose one file is the
    ``SKILL.md`` the API writes (``project_skills.skill_file``); it returns
    every row. Calling it again replaces the skills.
    """
    from looper.agents.project_skills import skill_file

    def set_skills(*skills: tuple[str, str, str, str]) -> list[dict[str, Any]]:
        _installed.project_rows = {}
        rows = []
        for number, (project_id, name, description, content) in enumerate(skills, start=1):
            row = _installed.item(f"skill-{number:012d}", "skill", name, "project", project_id,
                                  {"SKILL.md": skill_file(name, description, content)})
            _installed.project_rows.setdefault(project_id, []).append(row)
            rows.append(row)
        return [dict(row) for row in rows]

    return set_skills


@pytest.fixture
def project_documents(agent_db: SimpleNamespace) -> Callable[..., list[dict[str, Any]]]:
    """Set the documents of the task's project: ``project_documents((kind, title, summary, source), ...)``.

    ``kind`` is ``text``, ``upload`` or ``path``; ``source`` is the content of a
    text or upload document (an upload is named ``<title>.txt``) and the
    relative path of a path document. The stubbed database then lists those
    rows for every project and hands out their content; it returns the rows.
    Calling it again replaces the documents.
    """
    import hashlib
    from datetime import datetime, timezone

    from looper.agents.knowledge import safe_filename, text_filename

    contents: dict[str, str] = {}

    def set_documents(*documents: tuple[str, str, str, str]) -> list[dict[str, Any]]:
        rows = []
        contents.clear()
        for number, (kind, title, summary, source) in enumerate(documents, start=1):
            document_id = f"doc-{number:012d}"
            stored = kind != "path"
            data = source.encode("utf-8") if stored else b""
            if stored:
                contents[document_id] = source
            rows.append({
                "id": document_id, "project_id": "proj-1", "title": title, "summary": summary, "source_kind": kind,
                "filename": (text_filename(title) if kind == "text" else safe_filename(f"{title}.txt", default="d.txt"))
                if stored else "",
                "path": None if stored else source, "size_bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "created_at": datetime(2026, 10, 13, tzinfo=timezone.utc),
                "updated_at": datetime(2026, 10, 13, tzinfo=timezone.utc),
            })
        agent_db.list_documents.return_value = rows
        return [dict(row) for row in rows]

    agent_db.get_content.side_effect = lambda document_id, **_: contents.get(document_id)
    return set_documents


@pytest.fixture
def current_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    """For tests that drive ``ManagerOps`` as one turn at a time: a turn begun without a binding gets one, and a call
    made without one is the latest begun turn's, as the bridge would send it."""
    from looper.agents.ops.service import ManagerOps

    begin, call = ManagerOps.begin_turn, ManagerOps.call
    bound: dict[int, str | None] = {}

    def begin_turn(self, turn, binding=None, *, session_key="main"):  # type: ignore[no-untyped-def]
        binding = binding or f"test-{id(turn)}"
        bound[id(self)] = binding
        return begin(self, turn, binding, session_key=session_key)

    async def bound_call(self, name, raw, *, binding=None, call_id=None, session_key=None):  # type: ignore[no-untyped-def]
        if binding is None and bound.get(id(self)) and isinstance(raw, dict):
            # As the bridge would: the running turn's stream showed this call (matters to a resident runtime's turn).
            self.expect(bound[id(self)], name, raw)
        return await call(self, name, raw, binding=binding or bound.get(id(self)), call_id=call_id,
                          session_key=session_key)

    monkeypatch.setattr(ManagerOps, "begin_turn", begin_turn)
    monkeypatch.setattr(ManagerOps, "call", bound_call)


@pytest.fixture(autouse=True)
def _temporary_vault_worktrees(monkeypatch, tmp_path):
    """Filesystem transaction defaults in tests must never create real home worktrees."""
    from looper.agents import vault_commit
    monkeypatch.setattr(vault_commit, "default_worktree_root", lambda: tmp_path.parent / f"{tmp_path.name}-vault-worktrees")


@pytest.fixture(autouse=True)
def _runner_join_bound_is_normal():
    """A service stop shortens the tool-join bound process-wide; no test may inherit that."""
    from looper.agents.runtimes.runner import turn

    turn.reset_service_shutdown()
    yield
    turn.reset_service_shutdown()


def _enclosing_git_toplevel(path: Path) -> Path | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0 or not result.stdout.strip():
        return None
    return Path(result.stdout.strip()).resolve()


def checkout_looper_artifacts(repo_root: Path) -> tuple[dict[str, str], set[str]] | None:
    """Return ``(refs_under_looper, commits_authored_by_looper_localhost)`` for ``repo_root``, or ``None`` if git
    cannot be queried (for example on timeout under heavy runner load)."""
    refs: dict[str, str] = {}
    commits: set[str] = set()
    try:
        ref_run = subprocess.run(
            ["git", "-C", str(repo_root), "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads/looper/"],
            capture_output=True, text=True, timeout=10, check=False,
        )
        if ref_run.returncode != 0:
            return None
        for line in ref_run.stdout.splitlines():
            parts = line.split(None, 1)
            if len(parts) == 2:
                refs[parts[0]] = parts[1]
        log_run = subprocess.run(
            ["git", "-C", str(repo_root), "log", "--all", "--author=looper@localhost", "--format=%H"],
            capture_output=True, text=True, timeout=10, check=False,
        )
        if log_run.returncode != 0:
            return None
        commits = {line.strip() for line in log_run.stdout.splitlines() if line.strip()}
    except (OSError, subprocess.SubprocessError):
        return None
    return refs, commits


_ENCLOSING_CHECKOUT = _enclosing_git_toplevel(Path(__file__).resolve().parents[1])


@pytest.fixture(autouse=True)
def _isolate_step_workspaces_from_enclosing_checkout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent tests from resolving ``step_workspaces`` to the enclosing repository checkout."""
    if _ENCLOSING_CHECKOUT is None:
        return
    from looper.agents import step_workspaces

    def _resolves_to_enclosing_checkout(directory: Path) -> bool:
        try:
            resolved = directory.resolve()
        except OSError:
            return False
        for candidate in (resolved, *resolved.parents):
            if candidate == _ENCLOSING_CHECKOUT:
                return True
            if (candidate / ".git").exists():
                return False
        return False

    def _guarded_in_repository(directory: Path) -> bool:
        try:
            resolved = directory.resolve()
        except OSError:
            return False
        for candidate in (resolved, *resolved.parents):
            if candidate == _ENCLOSING_CHECKOUT:
                return False
            if (candidate / ".git").exists():
                return True
        return False

    orig_git = step_workspaces._git

    async def _guarded_git(cwd: str | Path, *args: str, **kwargs: Any) -> Any:
        if _resolves_to_enclosing_checkout(Path(cwd)):
            raise AssertionError(
                f"test invoked step_workspaces._git against the enclosing repository checkout ({_ENCLOSING_CHECKOUT}): "
                f"git {' '.join(args)}"
            )
        return await orig_git(cwd, *args, **kwargs)

    monkeypatch.setattr(step_workspaces, "_in_repository", _guarded_in_repository)
    monkeypatch.setattr(step_workspaces, "_git", _guarded_git)


@pytest.fixture(scope="session", autouse=True)
def _guard_enclosing_checkout_against_looper_git_artifacts() -> Iterator[None]:
    """Fail the suite if any test creates a new ``refs/heads/looper/*`` ref or ``looper@localhost`` commit
    in the checkout the suite ran from."""
    if _ENCLOSING_CHECKOUT is None:
        yield
        return
    before = checkout_looper_artifacts(_ENCLOSING_CHECKOUT)
    yield
    after = checkout_looper_artifacts(_ENCLOSING_CHECKOUT)
    if before is None or after is None:
        return
    before_refs, before_commits = before
    after_refs, after_commits = after
    new_refs = sorted(ref for ref, oid in after_refs.items() if before_refs.get(ref) != oid)
    new_commits = sorted(after_commits - before_commits)
    assert not new_refs and not new_commits, (
        f"test suite mutated the enclosing checkout ({_ENCLOSING_CHECKOUT}): "
        f"new refs/heads/looper/*={new_refs}, new looper@localhost commits={new_commits}"
    )
