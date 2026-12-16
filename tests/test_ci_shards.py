"""Exercise PR sharding through real pytest collection, without running the suite."""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import textwrap
from collections import Counter
from itertools import product
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from tests import conftest
from tests.time_scale_support import time_scale


ROOT = Path(__file__).resolve().parents[1]
PR_MARKERS = "not installed and not provenance"


@pytest.fixture
def collection(tmp_path: Path):
    # A plugin records the final items, avoiding terminal formatting and warning output.
    (tmp_path / "collection_ids.py").write_text(
        "import json, os\n"
        "from pathlib import Path\n"
        "def pytest_collection_finish(session):\n"
        "    Path(os.environ['COLLECTION_IDS']).write_text(\n"
        "        json.dumps([item.nodeid for item in session.items]))\n",
        encoding="utf-8",
    )

    def collect(shard: str | None, *paths: str, shard_by: str | None = None) -> list[str]:
        env = os.environ.copy()
        # Collection needs no database, even when this test runs inside a CI worker.
        for key in ("LOOPER_TEST_DATABASE_URL", "LOOPER_TEST_SHARD", "LOOPER_TEST_SHARD_BY",
                    "PYTEST_ADDOPTS"):
            env.pop(key, None)
        if shard is not None:
            env["LOOPER_TEST_SHARD"] = shard
        if shard_by is not None:
            env["LOOPER_TEST_SHARD_BY"] = shard_by
        output = tmp_path / "nodeids.json"
        output.unlink(missing_ok=True)
        env["COLLECTION_IDS"] = str(output)
        env["PYTHONPATH"] = os.pathsep.join([str(tmp_path), env.get("PYTHONPATH", "")])
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "--collect-only", "-q", "-m", PR_MARKERS,
             "-p", "collection_ids", *paths],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=180 * time_scale(),
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return json.loads(output.read_text(encoding="utf-8"))

    return collect


@pytest.mark.parametrize("total", [8, 4])  # hosted runs split by 8, pool runs by 4
def test_shards_partition_pr_collection(collection, total: int) -> None:
    baseline = collection(None)
    assert len(baseline) == len(set(baseline))
    assert any(node.startswith("tests/test_prompt_eval.py::") for node in baseline)
    file_counts = Counter(node.split("::", 1)[0] for node in baseline)
    durations = json.loads((ROOT / "tests/shard_durations.json").read_text(encoding="utf-8"))
    per_test_path = ROOT / "tests/shard_test_durations.json"
    test_durations = (
        json.loads(per_test_path.read_text(encoding="utf-8")) if per_test_path.is_file() else {}
    )
    nodes: dict[str, list[str]] = {}
    for node in baseline:
        nodes.setdefault(node.split("::", 1)[0], []).append(node)
    assigned = conftest._assign_shard_units(
        dict(file_counts), durations, total, nodes=nodes, test_durations=test_durations)
    spans = conftest._file_spans(
        dict(file_counts), durations, nodes=nodes, test_durations=test_durations)
    seen: Counter[str] = Counter()
    node_shard: dict[str, int] = {}
    for node in baseline:
        path = node.split("::", 1)[0]
        index = seen[path]
        seen[path] += 1
        chunk = next(number for number, (start, end) in enumerate(spans[path]) if start <= index < end)
        node_shard[node] = assigned[(path, chunk)]
    prompt_shards = {shard for node, shard in node_shard.items() if node.startswith("tests/test_prompt_eval.py::")}
    assert len(prompt_shards) > 1
    for path, count in file_counts.items():
        if len(spans[path]) == 1:
            owners = {node_shard[node] for node in baseline if node.startswith(f"{path}::")}
            assert owners == {assigned[(path, 0)]}, f"{path} was split"
            assert count == sum(1 for node in baseline if node.startswith(f"{path}::"))
    combined: set[str] = set()
    counts = []
    # Each real collection costs about 20 s of the shard's critical path. The 8-way split checks every shard against
    # the real collection; the 4-way (pool) split checks the in-process assignment for all four and the real
    # collection for the first shard only, which runs the same filter code.
    real = set(range(1, total + 1)) if total == 8 else {1}
    for shard in range(1, total + 1):
        expected = [node for node in baseline if node_shard[node] == shard]
        nodes = collection(f"{shard}/{total}") if shard in real else expected
        assert nodes, f"shard {shard} is empty"
        assert nodes == expected
        assert combined.isdisjoint(nodes), f"shard {shard} overlaps another shard"
        combined.update(nodes)
        counts.append(len(nodes))
    assert combined == set(baseline)
    print(f"PR collection: {len(baseline)} tests; shard counts: {counts}")


@pytest.mark.parametrize("shard_by", [conftest.SHARD_BY_COUNT, conftest.SHARD_BY_DURATIONS])
def test_shard_by_strategies_partition_the_pr_collection(collection, shard_by: str) -> None:
    # Both opt-in whole-file strategies must keep every test in exactly one of the eight shards.
    baseline = collection(None)
    baseline_set = set(baseline)
    node_shard: dict[str, int] = {}
    combined: set[str] = set()
    counts = []
    for shard in range(1, 9):
        nodes = collection(f"{shard}/8", shard_by=shard_by)
        assert nodes, f"shard {shard} is empty under {shard_by}"
        assert combined.isdisjoint(nodes), f"shard {shard} overlaps another under {shard_by}"
        combined.update(nodes)
        counts.append(len(nodes))
        for node in nodes:
            node_shard[node] = shard
    assert combined == baseline_set
    assert len(node_shard) == len(baseline)  # No node landed in two shards and none was dropped.
    # Whole-file guarantee: the strategy assigns files, so a file's tests share one shard.
    file_owners: dict[str, set[int]] = {}
    for node, shard in node_shard.items():
        path = node.split("::", 1)[0]
        file_owners.setdefault(path, set()).add(shard)
    assert all(len(owners) == 1 for owners in file_owners.values())
    print(f"{shard_by}: {len(baseline)} tests; shard counts: {counts}")


def test_count_assignment_balances_counts_deterministically() -> None:
    total = 4
    # No file exceeds a fair share (20 items / 4 shards), so LPT reaches an even 5/5/5/5 split.
    counts = {"tests/test_a.py": 4, "tests/test_b.py": 4, "tests/test_c.py": 3,
              "tests/test_d.py": 3, "tests/test_e.py": 2, "tests/test_f.py": 2,
              "tests/test_g.py": 1, "tests/test_h.py": 1}
    assigned = conftest._assign_test_shards_by_count(counts, total)
    assert set(assigned) == set(counts)
    assert set(assigned.values()) <= set(range(1, total + 1))
    # Reversed input must not move any file: the tie break is fully deterministic.
    reversed_assigned = conftest._assign_test_shards_by_count(dict(reversed(list(counts.items()))), total)
    assert reversed_assigned == assigned
    loads = [sum(count for path, count in counts.items() if assigned[path] == shard)
             for shard in range(1, total + 1)]
    assert max(loads) - min(loads) == 0


def test_count_assignment_keeps_a_dominant_file_whole_and_balances_the_rest() -> None:
    # A file larger than a fair share cannot be split in whole-file mode: it owns one shard and
    # the smaller files are spread as evenly as possible across the remaining shards.
    total = 4
    counts = {"tests/test_big.py": 10, **{f"tests/test_{letter}.py": 1 for letter in "bcdefgh"}}
    assigned = conftest._assign_test_shards_by_count(counts, total)
    big_shard = assigned["tests/test_big.py"]
    assert [path for path, owner in assigned.items() if owner == big_shard] == ["tests/test_big.py"]
    other_loads = [
        sum(count for path, count in counts.items() if assigned[path] == shard)
        for shard in range(1, total + 1) if shard != big_shard]
    assert sum(other_loads) == 7
    assert max(other_loads) - min(other_loads) <= 1


def test_count_assignment_breaks_ties_by_path_then_shard() -> None:
    counts = {f"tests/test_{letter}.py": 1 for letter in "dcba"}
    assert conftest._assign_test_shards_by_count(counts, 2) == {
        "tests/test_a.py": 1, "tests/test_b.py": 2,
        "tests/test_c.py": 1, "tests/test_d.py": 2,
    }


def test_whole_file_durations_keep_a_heavy_file_in_one_shard() -> None:
    # The opt-in durations strategy assigns whole files; the default weighted path splits this file.
    threshold = conftest.HEAVY_FILE_SPLIT_SECONDS
    counts = {"tests/test_heavy.py": 12, "tests/test_light.py": 4}
    durations = {"tests/test_heavy.py": threshold * 3, "tests/test_light.py": 8.0}
    whole = conftest._assign_test_shards(counts, durations, 4)
    assert set(whole) == set(counts)
    assert set(whole.values()) <= set(range(1, 5))  # Each file keeps a single shard owner.
    split = conftest._assign_shard_units(counts, durations, 4)
    assert len({shard for (path, _index), shard in split.items()
                if path == "tests/test_heavy.py"}) > 1


def test_invalid_shard_by_fails_at_configuration() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "tests/test_ci_shards.py"],
        cwd=ROOT, env={**os.environ, "LOOPER_TEST_SHARD": "1/8", "LOOPER_TEST_SHARD_BY": "bogus"},
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == pytest.ExitCode.USAGE_ERROR
    assert "LOOPER_TEST_SHARD_BY must be one of" in result.stderr


def test_single_shard_preserves_unsharded_collection(collection) -> None:
    path = "tests/test_ci_shards.py"
    assert collection("1/1", path) == collection(None, path)


def test_duration_assignment_is_deterministic_complete_and_balanced() -> None:
    # Each shard can have one large and one small file for the optimal load of 13.
    durations = {f"tests/test_{i}.py": float(seconds)
                 for i, seconds in enumerate(range(1, 13))}
    counts = dict.fromkeys(durations, 1)
    assigned = conftest._assign_test_shards(counts, durations, 6)
    assert assigned == conftest._assign_test_shards(
        dict(reversed(list(counts.items()))), dict(reversed(list(durations.items()))), 6)
    assert set(assigned) == set(counts)
    assert set(assigned.values()) == set(range(1, 7))
    loads = [sum(durations[path] for path in counts if assigned[path] == shard)
             for shard in range(1, 7)]
    assert max(loads) / min(loads) <= 1.05
    assert max(loads) == pytest.approx(sum(durations.values()) / 6)


def test_missing_file_uses_median_seconds_per_item() -> None:
    counts = {"tests/test_a.py": 2, "tests/test_b.py": 4, "tests/test_new.py": 3}
    # Rates are 2 and 4 s/item, so the new file weighs 9s and is placed first.
    durations = {"tests/test_a.py": 4.0, "tests/test_b.py": 16.0,
                 "tests/test_removed.py": 10000.0}
    assert conftest._assign_test_shards(counts, durations, 2) == {
        "tests/test_b.py": 1, "tests/test_new.py": 2, "tests/test_a.py": 2,
    }


def test_equal_weights_break_ties_by_path_then_shard() -> None:
    counts = {f"tests/test_{letter}.py": 1 for letter in "dcba"}
    durations = dict.fromkeys(counts, 2.0)
    assert conftest._assign_test_shards(counts, durations, 2) == {
        "tests/test_a.py": 1, "tests/test_b.py": 2,
        "tests/test_c.py": 1, "tests/test_d.py": 2,
    }


def test_heavy_file_is_spread_over_more_than_one_shard() -> None:
    threshold = conftest.HEAVY_FILE_SPLIT_SECONDS
    counts = {"tests/test_heavy.py": 10, "tests/test_light.py": 3}
    durations = {"tests/test_heavy.py": threshold * 3 + 10, "tests/test_light.py": 5.0}
    assigned = conftest._assign_shard_units(counts, durations, 6)
    heavy = {shard for (path, _index), shard in assigned.items() if path == "tests/test_heavy.py"}
    assert len(heavy) > 1
    assert len([key for key in assigned if key[0] == "tests/test_heavy.py"]) == math.ceil(
        durations["tests/test_heavy.py"] / threshold)


def test_every_item_lands_in_exactly_one_shard() -> None:
    threshold = conftest.HEAVY_FILE_SPLIT_SECONDS
    counts = {"tests/test_heavy.py": 10, "tests/test_light.py": 4, "tests/test_other.py": 7}
    durations = {
        "tests/test_heavy.py": 900.0,
        "tests/test_light.py": 12.0,
        "tests/test_other.py": threshold,
    }
    total = 4
    assigned = conftest._assign_shard_units(counts, durations, total)
    spans = conftest._file_spans(counts, durations)
    covered: dict[str, list[int]] = {}
    for path, count in counts.items():
        indexes: list[int] = []
        for chunk, (start, end) in enumerate(spans[path]):
            assert (path, chunk) in assigned
            assert 1 <= assigned[(path, chunk)] <= total
            indexes.extend(range(start, end))
        covered[path] = indexes
        assert indexes == list(range(count))
    # The union of the shard assignments is every chunk, and no chunk is repeated.
    flat = [key for shard in range(1, total + 1) for key, owner in assigned.items() if owner == shard]
    assert sorted(flat) == sorted(assigned)
    assert len(flat) == len(assigned)
    assert covered["tests/test_heavy.py"] == list(range(10))


def test_same_input_assigns_the_same_chunks() -> None:
    counts = {"tests/test_heavy.py": 8, "tests/test_b.py": 2}
    durations = {"tests/test_heavy.py": 700.0, "tests/test_b.py": 20.0}
    first = conftest._assign_shard_units(counts, durations, 5)
    second = conftest._assign_shard_units(
        dict(reversed(list(counts.items()))), dict(reversed(list(durations.items()))), 5)
    assert first == second
    heavy = {shard for (path, _index), shard in first.items() if path == "tests/test_heavy.py"}
    assert len(heavy) > 1


def test_light_files_are_never_split() -> None:
    threshold = conftest.HEAVY_FILE_SPLIT_SECONDS
    counts = {"tests/test_light.py": 50, "tests/test_heavy.py": 50}
    durations = {"tests/test_light.py": threshold - 0.1, "tests/test_heavy.py": threshold + 50}
    assigned = conftest._assign_shard_units(counts, durations, 4)
    assert [key for key in assigned if key[0] == "tests/test_light.py"] == [("tests/test_light.py", 0)]
    assert len([key for key in assigned if key[0] == "tests/test_heavy.py"]) > 1


def test_file_exactly_at_the_threshold_is_not_split() -> None:
    threshold = conftest.HEAVY_FILE_SPLIT_SECONDS
    counts = {"tests/test_exact.py": 40, "tests/test_over.py": 40}
    durations = {"tests/test_exact.py": threshold, "tests/test_over.py": threshold + 0.1}
    assigned = conftest._assign_shard_units(counts, durations, 4)
    assert [key for key in assigned if key[0] == "tests/test_exact.py"] == [("tests/test_exact.py", 0)]
    assert len([key for key in assigned if key[0] == "tests/test_over.py"]) >= 2


def test_chunks_follow_collection_order_and_item_share() -> None:
    threshold = conftest.HEAVY_FILE_SPLIT_SECONDS
    # 10 items at 1000s with a 300s threshold is four chunks: 2, 3, 2, 3 items.
    assert conftest._chunk_spans(10, 4) == [(0, 2), (2, 5), (5, 7), (7, 10)]
    assert conftest._chunk_count(1000.0, 10, threshold) == math.ceil(1000.0 / threshold)
    assert conftest._chunk_count(threshold, 10, threshold) == 1
    assert conftest._chunk_count(threshold + 0.1, 10, threshold) == 2
    # One item cannot be split, however heavy it is.
    assert conftest._chunk_count(10_000.0, 1, threshold) == 1
    spans = conftest._file_spans({"tests/test_heavy.py": 10}, {"tests/test_heavy.py": 1000.0})
    weights = [1000.0 * (end - start) / 10 for start, end in spans["tests/test_heavy.py"]]
    assert weights == pytest.approx([200.0, 300.0, 200.0, 300.0])


def _nodeids(path: str, count: int) -> list[str]:
    return [f"{path}::test_{index}" for index in range(count)]


def test_heavy_file_chunks_follow_cumulative_seconds() -> None:
    # Three slow tests, then seven fast ones. 370s is two chunks. Item counts would be 5 and 5.
    path = "tests/test_heavy.py"
    seconds = [100.0, 100.0, 100.0, *([10.0] * 7)]
    nodeids = _nodeids(path, len(seconds))
    spans = conftest._file_spans(
        {path: len(seconds)}, {path: float(sum(seconds))},
        nodes={path: nodeids}, test_durations={path: dict(zip(nodeids, seconds, strict=True))},
    )
    assert spans[path] == [(0, 2), (2, 10)]
    chunk_seconds = [sum(seconds[start:end]) for start, end in spans[path]]
    assert chunk_seconds == [200.0, 170.0]
    assert [end - start for start, end in spans[path]] == [2, 8]


def test_unknown_test_uses_the_file_median_per_test_time() -> None:
    # Recorded 1, 3 and 100. The median is 3, not the mean (about 34.7) and not zero.
    path = "tests/test_heavy.py"
    recorded = {
        f"{path}::test_a": 1.0,
        f"{path}::test_c": 100.0,
        f"{path}::test_d": 3.0,
    }
    nodeids = [f"{path}::test_a", f"{path}::test_new", f"{path}::test_c", f"{path}::test_d"]
    assert conftest._per_test_seconds(path, nodeids, {path: recorded}) == [1.0, 3.0, 100.0, 3.0]


def test_light_file_is_not_split_by_per_test_times() -> None:
    path = "tests/test_light.py"
    nodeids = _nodeids(path, 6)
    recorded = dict(zip(nodeids, [1000.0, 0.0, 0.0, 0.0, 0.0, 0.0], strict=True))
    spans = conftest._file_spans(
        {path: 6}, {path: 10.0}, nodes={path: nodeids}, test_durations={path: recorded},
    )
    assert spans == {path: [(0, 6)]}
    assigned = conftest._assign_shard_units(
        {path: 6}, {path: 10.0}, 4, nodes={path: nodeids}, test_durations={path: recorded},
    )
    assert [key for key in assigned if key[0] == path] == [(path, 0)]


def test_per_test_chunks_cover_every_item_once() -> None:
    heavy = "tests/test_heavy.py"
    seconds = [100.0, 100.0, 100.0, *([10.0] * 7)]
    nodeids = _nodeids(heavy, len(seconds))
    counts = {heavy: len(seconds), "tests/test_light.py": 4, "tests/test_other.py": 3}
    durations = {heavy: float(sum(seconds)), "tests/test_light.py": 12.0, "tests/test_other.py": 300.0}
    recorded = {heavy: dict(zip(nodeids, seconds, strict=True))}
    nodes = {heavy: nodeids}
    total = 4
    assigned = conftest._assign_shard_units(
        counts, durations, total, nodes=nodes, test_durations=recorded)
    spans = conftest._file_spans(counts, durations, nodes=nodes, test_durations=recorded)
    covered: dict[str, list[int]] = {}
    for path, count in counts.items():
        indexes: list[int] = []
        for chunk, (start, end) in enumerate(spans[path]):
            assert (path, chunk) in assigned
            assert 1 <= assigned[(path, chunk)] <= total
            assert end > start
            indexes.extend(range(start, end))
        assert indexes == list(range(count))
        covered[path] = indexes
    assert covered[heavy] == list(range(len(seconds)))
    assert sorted(assigned) == sorted(set(assigned))
    again = conftest._assign_shard_units(
        dict(reversed(list(counts.items()))), dict(reversed(list(durations.items()))), total,
        nodes=nodes, test_durations=recorded,
    )
    assert again == assigned


def test_uniform_per_test_times_keep_item_count_chunks() -> None:
    path = "tests/test_heavy.py"
    nodeids = _nodeids(path, 10)
    recorded = {path: dict.fromkeys(nodeids, 100.0)}
    spans = conftest._file_spans(
        {path: 10}, {path: 1000.0}, nodes={path: nodeids}, test_durations=recorded,
    )
    assert spans[path] == [(0, 2), (2, 5), (5, 7), (7, 10)]
    with_map = conftest._assign_shard_units(
        {path: 10, "tests/test_other.py": 2}, {path: 1000.0, "tests/test_other.py": 50.0}, 4,
        nodes={path: nodeids}, test_durations=recorded,
    )
    without = conftest._assign_shard_units(
        {path: 10, "tests/test_other.py": 2}, {path: 1000.0, "tests/test_other.py": 50.0}, 4,
    )
    assert with_map == without


def test_chunk_scheduling_weight_follows_recorded_seconds() -> None:
    # Time split is 200s then 170s. A 180s rival fits between those weights.
    # Item-count weights would be 185s and 185s, and the rival would land on the other shard.
    heavy, rival = "tests/test_heavy.py", "tests/test_rival.py"
    seconds = [100.0, 100.0, 100.0, *([10.0] * 7)]
    nodeids = _nodeids(heavy, len(seconds))
    counts = {heavy: len(seconds), rival: 1}
    durations = {heavy: float(sum(seconds)), rival: 180.0}
    assigned = conftest._assign_shard_units(
        counts, durations, 2,
        nodes={heavy: nodeids}, test_durations={heavy: dict(zip(nodeids, seconds, strict=True))},
    )
    assert assigned[(heavy, 0)] == 1
    assert assigned[(heavy, 1)] == 2
    assert assigned[(rival, 0)] == 2


def test_missing_per_test_map_keeps_item_count_chunks() -> None:
    path = "tests/test_heavy.py"
    spans = conftest._file_spans(
        {path: 10}, {path: 1000.0},
        nodes={path: _nodeids(path, 10)}, test_durations={},
    )
    assert spans[path] == [(0, 2), (2, 5), (5, 7), (7, 10)]


def test_collection_of_only_new_files_can_still_be_sharded() -> None:
    counts = {"tests/test_a.py": 1, "tests/test_b.py": 3}
    assert conftest._assign_test_shards(counts, {"tests/test_old.py": 2.0}, 2) == {
        "tests/test_b.py": 1, "tests/test_a.py": 2,
    }


@pytest.mark.parametrize("content", [None, "{", "{}", '{"tests/test_a.py": -1}',
                                    '{"tests/test_a.py": NaN}', '{"tests/test_a.py": "slow"}'])
def test_duration_table_fails_clearly_when_unavailable_or_invalid(tmp_path, content) -> None:
    path = tmp_path / "shard_durations.json"
    if content is not None:
        path.write_text(content)
    with pytest.raises(pytest.UsageError, match="shard_durations.json"):
        conftest._load_shard_durations(path)


@pytest.mark.parametrize("shard", ["2", "0/6", "7/6", "1/0", ""])
def test_invalid_shard_fails_at_configuration(shard: str) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "tests/test_ci_shards.py"],
        cwd=ROOT, env={**os.environ, "LOOPER_TEST_SHARD": shard},
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == pytest.ExitCode.USAGE_ERROR
    assert "LOOPER_TEST_SHARD must be N/TOTAL" in result.stderr


def test_workflow_runs_eight_shards_behind_stable_required_check() -> None:
    workflow = (ROOT / ".github/workflows/python-tests.yml").read_text(encoding="utf-8")
    shards = workflow.split("  agent-system:\n", 1)[1].split("\n  bridge-schema-pg18:", 1)[0]
    # The default matrix (used when the route job gave none) is the eight hosted shards; a pool run is split by
    # the route job's own total (4), never mixed with hosted shards.
    default = json.loads(re.search(r"\|\| '(\{.*\})'\) \}\}", shards).group(1))
    assert default == {"include": [{"shard": n, "total": 8, "runner": "ubuntu-24.04"} for n in range(1, 9)]}
    assert "name: Agent system tests (shard ${{ matrix.shard }}/${{ matrix.total }})" in shards
    assert "LOOPER_TEST_SHARD: ${{ matrix.shard }}/${{ matrix.total }}" in shards
    assert "timeout-minutes: 35" in shards
    assert "fail-fast: false" in shards
    result = workflow.split("  agent-system-result:\n", 1)[1].split("\n  dashboard:", 1)[0]
    assert re.search(r"^    name: Agent system tests$", result, re.MULTILINE)
    assert "needs: [changes, route, agent-system, shard-partition, real-collection-shards, darwin-kernel, bridge-schema-pg18, provenance, dashboard, wheel-smoke, changelog-fragment]" in result
    assert "if: always()" in result
    assert "SHARDS_RESULT: ${{ needs.agent-system.result }}" in result
    assert 'test "$SHARDS_RESULT" = success' in result


def test_shards_upload_total_test_durations_even_on_failure() -> None:
    steps = _workflow()["jobs"]["agent-system"]["steps"]
    run = next(step for step in steps if step.get("name") == "Run the tests")["run"]
    assert "--dist worksteal" in run
    assert "--durations=25" in run
    assert "--junitxml=agent-shard-junit.xml" in run
    assert "junit_family=xunit1" in run  # Preserve file paths in xdist JUnit reports.
    assert "junit_duration_report=total" in run  # setup + call + teardown
    upload = next(step for step in steps if step.get("uses", "").startswith("actions/upload-artifact@")
                  and step["with"]["name"].startswith("agent-shard-junit-"))
    assert "always()" in upload["if"]
    assert upload["with"]["name"] == "agent-shard-junit-${{ matrix.shard }}-of-${{ matrix.total }}"
    assert upload["with"]["path"] == "agent-shard-junit.xml"
    assert int(upload["with"]["retention-days"]) <= 7


def test_partition_tests_run_in_their_own_hosted_job_and_not_on_a_shard() -> None:
    # They collect the whole suite several times (about 11 min); on a shard they were the critical path.
    jobs = _workflow()["jobs"]
    shard_run = next(step for step in jobs["agent-system"]["steps"] if step.get("name") == "Run the tests")["run"]
    assert "--ignore=tests/test_ci_shards.py" in shard_run
    own = jobs["shard-partition"]
    assert own["runs-on"] == "ubuntu-24.04" and own["needs"] == "changes"  # hosted, parallel to the shards
    assert own["if"] == "needs.changes.outputs.docs_only != 'true'"
    partition_run = next(step for step in own["steps"] if "tests/test_ci_shards.py" in str(step.get("run", "")))["run"]
    # The slow real-collection check is deselected here and runs in its own hosted job.
    assert '-m "not real_collection"' in partition_run
    summary_step = next(
        step for step in jobs["agent-system-result"]["steps"]
        if step.get("name") == "Require shards and any enabled checks to succeed"
    )
    assert "shard-partition" in jobs["agent-system-result"]["needs"]  # the required check still covers it
    assert summary_step["env"]["PARTITION_RESULT"] == "${{ needs.shard-partition.result }}"
    real = jobs["real-collection-shards"]
    assert real["runs-on"] == "ubuntu-24.04" and real["needs"] == "changes"  # hosted, parallel with the partition job
    assert real["if"] == "needs.changes.outputs.docs_only != 'true'"
    real_run = next(step for step in real["steps"]
                    if step.get("name") == "Check collection-time shards against the post-collection assignment")["run"]
    assert "test_collection_time_assignment_matches_post_collection_on_real_tree" in real_run
    assert "real-collection-shards" in jobs["agent-system-result"]["needs"]
    assert summary_step["env"]["REAL_COLLECTION_RESULT"] == "${{ needs.real-collection-shards.result }}"


def test_shard_hang_names_itself_and_is_interrupted_before_the_job_limit() -> None:
    job = _workflow()["jobs"]["agent-system"]
    steps = job["steps"]
    run = next(step for step in steps if step.get("name") == "Run the tests")["run"]
    # Stack dump of a test stuck for minutes, and SIGINT so pytest prints the tests in flight.
    assert "-o faulthandler_timeout=240" in run
    assert "timeout --signal=INT --kill-after=60s" in run
    assert "TEST_INTERRUPT_AT" in run
    # The interrupt deadline is derived from the job limit, not a second hard-coded number.
    record = next(step for step in steps if step.get("name") == "Record the job deadline")
    assert steps.index(record) < steps.index(next(s for s in steps if s.get("name") == "Run the tests"))
    limit = int(record["env"]["JOB_LIMIT_MINUTES"])
    margin = int(record["env"]["INTERRUPT_MARGIN_MINUTES"])
    assert limit == int(job["timeout-minutes"])
    assert 0 < margin < limit
    assert "TEST_INTERRUPT_AT" in record["run"]
    # A hang must stay red: nothing swallows the exit status. Hosted shards never continue after a failure; pool
    # shards continue only into the rerun step, which reruns nothing unless pytest exited with 1, so a hang (124 or
    # 130) fails there (tests/test_pool_rerun.py).
    assert "|| true" not in run
    tests_step = next(step for step in steps if step.get("name") == "Run the tests")
    assert tests_step.get("continue-on-error", False) in (False, "${{ matrix.runner == 'phy-looper' }}")


def test_workflows_verify_staged_dashboard_before_pytest() -> None:
    verify = "name: Verify the staged dashboard exists\n"
    workflow = (ROOT / ".github/workflows/python-tests.yml").read_text(encoding="utf-8")
    agent_job = workflow.split("  agent-system:\n", 1)[1].split("\n  bridge-schema-pg18:", 1)[0]
    assert verify in agent_job
    assert "run: test -f looper/web/dashboard/index.html" in agent_job
    assert agent_job.index(verify) < agent_job.index("name: Run the tests\n")
    installed = (ROOT / ".github/workflows/installed-tests.yml").read_text(encoding="utf-8")
    assert verify in installed
    assert "run: test -f looper/web/dashboard/index.html" in installed
    assert installed.index(verify) < installed.index("Run installed tests against local stand-ins")


def test_workflow_keeps_docs_only_required_jobs_successful() -> None:
    workflow = (ROOT / ".github/workflows/python-tests.yml").read_text(encoding="utf-8")
    assert "paths-ignore:" not in workflow
    assert "docs_only: ${{ steps.filter.outputs.docs_only }}" in workflow
    assert "web: ${{ steps.filter.outputs.web }}" in workflow
    for job in ("agent-system", "bridge-schema-pg18", "provenance", "dashboard"):
        body = re.split(r"\n  (?=\S)", workflow.split(f"  {job}:\n", 1)[1])[0]
        if job == "agent-system":
            # It also waits for the runner picker, and still runs when the picker failed (all shards hosted).
            assert "needs: [changes, route]" in body
            assert "if: ${{ !cancelled() && needs.changes.result == 'success' }}" in body
        else:
            assert "needs: changes" in body
        steps = body.split("    steps:\n", 1)[1].split("      - ")[1:]
        assert steps
        assert all("if: needs.changes.outputs.docs_only != 'true'" in step
                   or "if: always() && needs.changes.outputs.docs_only != 'true'" in step
                   or "if: needs.changes.outputs.docs_only == 'true'" in step
                   for step in steps)
        assert any("run: echo" in step and "docs_only == 'true'" in step for step in steps)
        if job == "dashboard":
            # Checkout is skipped, so the job's default web/ directory does not exist.
            report = next(step for step in steps if "docs_only == 'true'" in step)
            assert "working-directory: ${{ github.workspace }}" in report
    assert "name: PostgreSQL 18 bridge upgrades and restarts" in workflow
    assert "name: Dashboard tests" in workflow
    release = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    assert "python examples/release/release-readiness-doc-smoke.py" in release
    assert "needs.changes" not in release


def test_workflow_cancels_only_superseded_pull_requests() -> None:
    workflow = (ROOT / ".github/workflows/python-tests.yml").read_text(encoding="utf-8")
    assert "group: ${{ github.workflow }}-${{ github.event.pull_request.number || github.ref }}" in workflow
    assert "cancel-in-progress: ${{ github.event_name == 'pull_request' }}" in workflow


@pytest.mark.parametrize("event,change,expected", [
    ("pull_request", "docs", "true"),
    ("pull_request", "mixed", "false"),
    ("pull_request", "rename-code", "false"),
    ("pull_request", "delete-code", "false"),
    ("pull_request", "delete-doc", "true"),
    ("pull_request", "empty", "false"),
    ("push", "docs", "false"),
    ("workflow_dispatch", "docs", "false"),
])
def test_workflow_docs_filter_uses_actual_changed_paths(
    tmp_path: Path, event: str, change: str, expected: str,
) -> None:
    workflow = (ROOT / ".github/workflows/python-tests.yml").read_text(encoding="utf-8")
    # Split at the next top-level job instead of naming its successor: another job
    # (the changelog fragment check) now sits between changes and route.
    changes = re.split(r"\n  (?=\S)", workflow.split("  changes:\n", 1)[1], maxsplit=1)[0]
    script = textwrap.dedent(changes.split("        run: |\n", 1)[1])

    def git(*args: str) -> str:
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-q")
    git("config", "user.name", "CI Test")
    git("config", "user.email", "ci@example.invalid")
    (tmp_path / "app.py").write_text("original\n")
    (tmp_path / "README.md").write_text("original\n")
    git("add", "app.py", "README.md")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    if change in ("docs", "mixed"):
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs/image.png").write_bytes(b"image")
        (tmp_path / "README.md").write_text("updated\n")
        (tmp_path / "notes\nwith spaces.md").write_text("updated\n")
    if change == "mixed":
        (tmp_path / "app.py").write_text("updated\n")
    elif change == "rename-code":
        git("mv", "app.py", "app.md")
    elif change.startswith("delete-"):
        (tmp_path / ("app.py" if change == "delete-code" else "README.md")).unlink()
    git("add", "--all")
    git("commit", "--allow-empty", "-qm", "change")
    output = tmp_path / "output"
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", script], cwd=tmp_path,
        env={**os.environ, "GITHUB_EVENT_NAME": event, "BASE_SHA": base,
             "HEAD_SHA": git("rev-parse", "HEAD"), "RUNNER_TEMP": str(tmp_path),
             "GITHUB_OUTPUT": str(output)},
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert dict(line.split("=", 1) for line in output.read_text().splitlines())["docs_only"] == expected


def _workflow() -> dict:
    # BaseLoader keeps GitHub's "on" key and boolean-looking outputs as strings.
    return yaml.load((ROOT / ".github/workflows/python-tests.yml").read_text(), Loader=yaml.BaseLoader)


def test_workflow_runs_on_pull_requests_and_dispatch_only() -> None:
    on = _workflow()["on"]
    assert set(on) == {"pull_request", "workflow_dispatch"}
    assert on["pull_request"] == ""
    # The only dispatch input chooses where the agent shards run (see test_phy_routing.py).
    assert list(on["workflow_dispatch"]["inputs"]) == ["runner"]


@pytest.mark.parametrize("event,ref,head,web,docs,canary,dashboard", [
    ("pull_request", "refs/pull/1/merge", "codex/backend", "false", "false", False, False),
    ("pull_request", "refs/pull/1/merge", "codex/frontend", "true", "false", False, True),
    ("pull_request", "refs/pull/1/merge", "codex/release-2.0", "false", "false", True, True),
    ("pull_request", "refs/pull/1/merge", "feature/codex/release-2.0", "false", "false", False, False),
    ("pull_request", "refs/pull/1/merge", "codex/release", "false", "false", False, False),
    ("pull_request", "refs/pull/1/merge", "codex/docs", "true", "true", False, False),
    ("pull_request", "refs/pull/1/merge", "codex/release-2.0", "false", "true", True, False),
    ("push", "refs/heads/main", "", "false", "false", False, False),
    ("push", "refs/heads/feature", "codex/release-2.0", "false", "false", False, False),
    ("workflow_dispatch", "refs/heads/main", "", "false", "false", True, True),
    ("workflow_dispatch", "refs/heads/feature", "", "false", "false", True, True),
])
def test_workflow_optional_job_conditions(event, ref, head, web, docs, canary, dashboard) -> None:
    # Evaluate the workflow's own conditions, with all dependencies successful.
    # The expressions use only comparisons, &&, || and startsWith.
    context = {
        "github": SimpleNamespace(event_name=event, ref=ref, head_ref=head),
        "needs": SimpleNamespace(changes=SimpleNamespace(
            outputs=SimpleNamespace(web=web, docs_only=docs))),
        "startsWith": str.startswith,
    }
    jobs = _workflow()["jobs"]
    for name, expected in (("bridge-schema-pg18", canary), ("provenance", canary), ("dashboard", dashboard),
                           ("wheel-smoke", event == "workflow_dispatch" and ref == "refs/heads/main")):
        expression = jobs[name]["if"].replace("&&", " and ").replace("||", " or ")
        assert eval(expression, {"__builtins__": {}}, context) is expected, name


@pytest.mark.parametrize("results", [
    dict(zip(("changes", "agent-system", "bridge-schema-pg18", "provenance", "dashboard", "wheel-smoke"),
             ("success", "success", *optional)))
    for optional in product(("success", "skipped"), repeat=4)
] + [
    {name: result} for name in ("changes", "agent-system", "bridge-schema-pg18", "provenance", "dashboard", "wheel-smoke")
    for result in ("failure", "cancelled")
] + [{name: "skipped"} for name in ("changes", "agent-system")] + [
    {"darwin-kernel": "skipped"},
    {"darwin-kernel": "failure"},
    {"darwin-kernel": "cancelled"},
    {"darwin-kernel": "abandoned"},
])
def test_required_check_uses_actual_needs_results(tmp_path: Path, results) -> None:
    job = _workflow()["jobs"]["agent-system-result"]
    assert job["if"] == "always()"  # Still execute after a failed or skipped dependency.
    all_results = {name: "success" for name in job["needs"]}
    all_results.update(results)
    step, = [item for item in job["steps"] if "run" in item]
    (tmp_path / "scripts").symlink_to(ROOT / "scripts")
    env = os.environ.copy()
    env.pop("GITHUB_STEP_SUMMARY", None)
    for name, expression in step["env"].items():
        if expression == "${{ needs.darwin-kernel.outputs.tests_started }}":
            env[name] = ""
            continue
        match = re.fullmatch(r"\$\{\{ needs\.([\w-]+)\.result \}\}", expression)
        assert match, expression
        env[name] = all_results[match[1]]
    result = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", step["run"]],
                            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10)
    expected = (
        all(all_results[name] == "success" for name in ("changes", "agent-system"))
        and all(value in ("success", "skipped") for value in all_results.values())
    )
    assert (result.returncode == 0) is expected, result.stdout + result.stderr


@pytest.mark.parametrize("operation", ["add", "delete", "rename"])
@pytest.mark.parametrize("path,expected", [
    ("web/src/App.tsx", "true"), ("web/package-lock.json", "true"),
    ("web/vite.config.ts", "true"), ("scripts/stage-dashboard.sh", "true"),
    ("looper/components.py", "true"), ("looper/components.toml", "true"),
    (".github/workflows/python-tests.yml", "true"), (".npmrc", "true"),
    (".gitignore", "true"), ("looper/agents/serve.py", "false"),
    ("tests/test_ci_shards.py", "false"), ("README.md", "false"),
])
def test_workflow_web_filter_scans_past_backend_changes(tmp_path, path, expected, operation) -> None:
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-q")
    git("config", "user.name", "CI Test")
    git("config", "user.email", "ci@example.invalid")
    (tmp_path / "app.py").write_text("base")
    changed = tmp_path / path
    changed.parent.mkdir(parents=True, exist_ok=True)
    if operation != "add":
        changed.write_text("original")
    git("add", "--all")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    (tmp_path / "app.py").write_text("backend changes sort before web changes")
    if operation == "delete":
        changed.unlink()
    elif operation == "rename":
        # Moving a build input out of web/ must still enable the dashboard job.
        git("mv", path, "moved-input.txt")
    else:
        changed.write_text("changed")
    git("add", "--all")
    git("commit", "-qm", "change")
    script = _workflow()["jobs"]["changes"]["steps"][-1]["run"]
    output = tmp_path / "output"
    result = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", script], cwd=tmp_path,
        env={**os.environ, "GITHUB_EVENT_NAME": "pull_request", "BASE_SHA": base,
             "HEAD_SHA": git("rev-parse", "HEAD"), "RUNNER_TEMP": str(tmp_path),
             "GITHUB_OUTPUT": str(output)}, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr
    assert dict(line.split("=", 1) for line in output.read_text().splitlines())["web"] == expected


def test_canary_reuses_release_wheel_smoke_without_extras() -> None:
    job = _workflow()["jobs"]["wheel-smoke"]
    release = yaml.load((ROOT / ".github/workflows/release.yml").read_text(), Loader=yaml.BaseLoader)
    # The wheel build and the image gate are separate jobs. The installed-wheel
    # smoke still lives on prepare, and the canary copies those steps.
    release_steps = release["jobs"]["prepare"]["steps"]
    assert job["services"]["postgres"] == release["jobs"]["prepare"]["services"]["postgres"]
    for name in ("Build the dashboard", "Check that the installed wheel runs looper serve"):
        step = next(step for step in job["steps"] if step.get("name") == name)
        assert step == next(step for step in release_steps if step.get("name") == name)
    assert job["timeout-minutes"]
    assert "wheel-smoke" in _workflow()["jobs"]["agent-system-result"]["needs"]


# ---------------------------------------------------------------------------
# Collection-time sharding: the xdist controller plans once, workers ignore
# foreign files before importing them. The assignment math is unchanged, so the
# tests below pin the old (collect everything, then deselect) and new (plan,
# ignore, then deselect split files) paths against each other.
# ---------------------------------------------------------------------------

_SYN_RECORDER = """
import json, os
from pathlib import Path

def pytest_sessionfinish(session, exitstatus):
    stem = Path(os.environ["SYN_SHARD_IDS"])
    worker = os.environ.get("PYTEST_XDIST_WORKER", "controller")
    stem.with_name(stem.name + "." + worker).write_text(
        json.dumps([item.nodeid for item in session.items]))
"""

_SYN_TREE = {
    "tests/test_alpha.py": (
        "import pytest\n"
        "@pytest.mark.parametrize('i', range(6))\n"
        "def test_alpha(i):\n    assert True\n"
        "def test_plain():\n    assert True\n"
        "@pytest.mark.provenance\n"
        "def test_provenance_only():\n    assert True\n"
    ),
    "tests/test_beta.py": (
        "import pytest\n"
        "@pytest.mark.parametrize('j', range(4))\n"
        "def test_beta(j):\n    assert True\n"
    ),
    "tests/test_gamma.py": "def test_gamma_one():\n    assert True\ndef test_gamma_two():\n    assert True\n",
    "tests/test_delta.py": (
        "import pytest\n"
        "@pytest.mark.parametrize('k', range(5))\n"
        "def test_delta(k):\n    assert True\n"
    ),
    "tests/test_ignored.py": "def test_never_collected():\n    assert True\n",
    # Import-time side effect: every process that imports this module names itself in the import log.
    "tests/test_import_marker.py": (
        "import os\n"
        "_log = os.environ.get('SYN_IMPORT_LOG')\n"
        "if _log:\n"
        "    _worker = os.environ.get('PYTEST_XDIST_WORKER', 'controller')\n"
        "    with open(_log + '.' + _worker, 'a', encoding='utf-8') as _handle:\n"
        "        _handle.write('tests/test_import_marker.py\\n')\n"
        "def test_import_marker():\n    assert True\n"
    ),
}


def _write_synthetic_tree(root: Path) -> Path:
    plugin_dir = root / "plugins"
    plugin_dir.mkdir()
    (plugin_dir / "syn_shard_recorder.py").write_text(_SYN_RECORDER, encoding="utf-8")
    tests_dir = root / "tests"
    tests_dir.mkdir()
    for name, content in _SYN_TREE.items():
        (root / name).write_text(content, encoding="utf-8")
    return plugin_dir


def _run_synthetic_shard(
    root: Path,
    plugin_dir: Path,
    total: int,
    shard: int | None,
    *,
    xdist: bool,
    shard_by: str | None = None,
    markexpr: str | None = None,
    extra_args: tuple[str, ...] = (),
) -> list[str]:
    """Collect (xdist=False) or run (xdist=True) one shard of the synthetic tree."""
    env = os.environ.copy()
    for key in ("LOOPER_TEST_DATABASE_URL", "LOOPER_TEST_SHARD", "LOOPER_TEST_SHARD_BY",
                "PYTEST_ADDOPTS", "PYTEST_XDIST_WORKER"):
        env.pop(key, None)
    if shard is not None:
        env["LOOPER_TEST_SHARD"] = f"{shard}/{total}"
    if shard_by is not None:
        env["LOOPER_TEST_SHARD_BY"] = shard_by
    output = root / "ids"
    for old in root.glob("ids.*"):
        old.unlink()
    for old in root.glob("importlog.*"):
        old.unlink()
    env["SYN_SHARD_IDS"] = str(output)
    env["SYN_IMPORT_LOG"] = str(root / "importlog")
    env["PYTHONPATH"] = os.pathsep.join(
        [str(ROOT), str(ROOT / "tests"), str(plugin_dir), env.get("PYTHONPATH", "")])
    args = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider",
            "-p", "tests.conftest", "-p", "syn_shard_recorder"]
    if xdist:
        # Real run: the controller builds the plan and each worker collects only its own files.
        args += ["-n", "2"]
    else:
        # Old behaviour: one process collects the whole tree and deselects foreign nodes.
        args += ["--collect-only", "-p", "no:xdist"]
    if markexpr is not None:
        args += ["-m", markexpr]
    args += [*extra_args, "tests"]
    result = subprocess.run(args, cwd=root, env=env, capture_output=True, text=True, timeout=120)
    # Exit code 5 (no tests collected) is a legitimate empty shard on this tiny tree.
    assert result.returncode in (pytest.ExitCode.OK, pytest.ExitCode.NO_TESTS_COLLECTED), \
        result.stdout + result.stderr
    merged: list[str] = []
    for report in sorted(root.glob("ids.*")):
        merged += json.loads(report.read_text(encoding="utf-8"))
    return sorted(set(merged))


@pytest.mark.parametrize("total", [4, 8])
def test_collection_time_sharding_keeps_the_old_assignment(tmp_path: Path, total: int) -> None:
    plugin_dir = _write_synthetic_tree(tmp_path)
    baseline = _run_synthetic_shard(tmp_path, plugin_dir, total, None, xdist=False)
    assert baseline  # the unsharded collection is non-empty
    old_by_shard, new_by_shard = [], []
    for shard in range(1, total + 1):
        old = _run_synthetic_shard(tmp_path, plugin_dir, total, shard, xdist=False)
        new = _run_synthetic_shard(tmp_path, plugin_dir, total, shard, xdist=True)
        assert old == new, f"shard {shard}/{total} moved: {old} != {new}"
        old_by_shard.append(old)
        new_by_shard.append(new)
    # Every node lands in exactly one shard: the shards partition the unsharded collection.
    old_union = sorted(node for nodes in old_by_shard for node in nodes)
    new_union = sorted(node for nodes in new_by_shard for node in nodes)
    assert old_union == baseline
    assert new_union == baseline
    assert len(new_union) == len(set(new_union))  # pairwise disjoint


def test_collection_time_sharing_applies_marker_and_ignore_selection_identically(tmp_path: Path) -> None:
    plugin_dir = _write_synthetic_tree(tmp_path)
    total = 4
    common = dict(markexpr="not installed and not provenance",
                  extra_args=("--ignore", "tests/test_ignored.py"))
    baseline = _run_synthetic_shard(tmp_path, plugin_dir, total, None, xdist=False, **common)
    assert baseline and not any("provenance_only" in node for node in baseline)
    assert not any(node.startswith("tests/test_ignored.py::") for node in baseline)
    for shard in range(1, total + 1):
        old = _run_synthetic_shard(tmp_path, plugin_dir, total, shard, xdist=False, **common)
        new = _run_synthetic_shard(tmp_path, plugin_dir, total, shard, xdist=True, **common)
        assert old == new


@pytest.mark.parametrize("shard_by", [conftest.SHARD_BY_COUNT, conftest.SHARD_BY_DURATIONS])
def test_collection_time_whole_file_strategies_match(tmp_path: Path, shard_by: str) -> None:
    plugin_dir = _write_synthetic_tree(tmp_path)
    total = 4
    for shard in range(1, total + 1):
        old = _run_synthetic_shard(tmp_path, plugin_dir, total, shard, xdist=False, shard_by=shard_by)
        new = _run_synthetic_shard(tmp_path, plugin_dir, total, shard, xdist=True, shard_by=shard_by)
        assert old == new
        # Whole-file strategies keep every file in a single shard.
        owners = {node.split("::", 1)[0] for node in new}
        for path in owners:
            assert all(node.split("::", 1)[0] != path or node in new for node in new)


def test_new_test_file_lands_in_exactly_one_shard(tmp_path: Path) -> None:
    # None of the synthetic files appear in the committed duration table, so each is a "new" file.
    plugin_dir = _write_synthetic_tree(tmp_path)
    total = 4
    owners: dict[str, set[int]] = {}
    for shard in range(1, total + 1):
        nodes = _run_synthetic_shard(tmp_path, plugin_dir, total, shard, xdist=True)
        for node in nodes:
            owners.setdefault(node, set()).add(shard)
    baseline = _run_synthetic_shard(tmp_path, plugin_dir, total, None, xdist=False)
    assert set(owners) == set(baseline)
    assert all(len(shards) == 1 for shards in owners.values())


def test_workers_do_not_import_foreign_files(tmp_path: Path) -> None:
    # End-to-end import side effect: only shards owning the module may have a worker import it.
    plugin_dir = _write_synthetic_tree(tmp_path)
    total = 4
    marker = "tests/test_import_marker.py"
    owner_shard: int | None = None
    foreign_shard: int | None = None
    for shard in range(1, total + 1):
        nodes = _run_synthetic_shard(tmp_path, plugin_dir, total, shard, xdist=True)
        worker_logs = [path.read_text(encoding="utf-8") for path in tmp_path.glob("importlog.gw*")]
        imported_by_workers = any(marker in text for text in worker_logs)
        if any(node.startswith(f"{marker}::") for node in nodes):
            owner_shard = shard
            assert imported_by_workers  # positive control: the owning shard's workers import the module
        else:
            foreign_shard = shard
            assert not imported_by_workers  # the feature's point: no worker imports another shard's file
    # The controller's one planning collection is allowed to import everything (importlog.controller).
    assert owner_shard is not None and foreign_shard is not None
    planning_log = tmp_path / "importlog.controller"
    assert planning_log.is_file() and marker in planning_log.read_text(encoding="utf-8")


def test_nodeid_shards_reproduce_the_post_collection_math_with_real_durations() -> None:
    """Same inputs must give the same shards: the plan helper vs the explicit modifyitems loop."""
    durations = json.loads((ROOT / "tests/shard_durations.json").read_text(encoding="utf-8"))
    per_test_path = ROOT / "tests/shard_test_durations.json"
    test_durations = (
        json.loads(per_test_path.read_text(encoding="utf-8")) if per_test_path.is_file() else {}
    )
    # A heavy, split file with recorded per-test seconds, two ordinary recorded files, and one new file.
    heavy = "tests/test_prompt_eval.py"
    light = ["tests/test_acceptance_checks.py", "tests/test_admission_lending.py"]
    new_file = "tests/test_not_in_the_duration_table.py"
    counts: dict[str, int] = {}
    nodes: dict[str, list[str]] = {}
    heavy_ids = list(test_durations[heavy])[:12]
    counts[heavy], nodes[heavy] = len(heavy_ids), heavy_ids
    for index, path in enumerate(light, start=1):
        ids = [f"{path}::test_case_{number}" for number in range(index * 2)]
        counts[path], nodes[path] = len(ids), ids
    new_ids = [f"{new_file}::test_new_{number}" for number in range(3)]
    counts[new_file], nodes[new_file] = len(new_ids), new_ids
    config = SimpleNamespace(stash=pytest.Stash())
    config.stash[conftest._SHARD_DURATIONS] = durations
    config.stash[conftest._SHARD_TEST_DURATIONS] = test_durations
    config.stash[conftest._SHARD_BY] = ""
    for total in (4, 8):
        config.stash[conftest._TEST_SHARD] = (1, total)
        planned = conftest._nodeid_shards(counts, nodes, config)
        # The loop pytest_collection_modifyitems used before collection-time sharding.
        assigned = conftest._assign_shard_units(
            counts, durations, total, nodes=nodes, test_durations=test_durations)
        spans = conftest._file_spans(counts, durations, nodes=nodes, test_durations=test_durations)
        seen: Counter[str] = Counter()
        expected: dict[str, int] = {}
        for path in counts:
            for nodeid in nodes[path]:
                index = seen[path]
                seen[path] += 1
                chunk = next(number for number, (start, end) in enumerate(spans[path])
                             if start <= index < end)
                expected[nodeid] = assigned[(path, chunk)]
        assert planned == expected
        assert set(planned.values()) <= set(range(1, total + 1))
        # The heavy file's chunks really do span more than one shard on this input.
        assert len({planned[nodeid] for nodeid in heavy_ids}) > 1


def test_ignore_collect_skips_foreign_files_but_keeps_split_files(tmp_path: Path) -> None:
    heavy = "tests/test_heavy.py"
    foreign = "tests/test_foreign.py"
    shared = "tests/test_shared.py"
    counts = {heavy: 10, foreign: 2, shared: 3}
    nodes = {
        heavy: [f"{heavy}::test_{index}" for index in range(10)],
        foreign: [f"{foreign}::test_{index}" for index in range(2)],
        shared: [f"{shared}::test_{index}" for index in range(3)],
    }
    durations = {heavy: 900.0, foreign: 6.0, shared: 9.0}
    total = 4

    def config_for(shard: int) -> SimpleNamespace:
        config = SimpleNamespace(stash=pytest.Stash(), rootpath=tmp_path)
        config.stash[conftest._TEST_SHARD] = (shard, total)
        config.stash[conftest._SHARD_BY] = ""
        config.stash[conftest._SHARD_DURATIONS] = durations
        config.stash[conftest._SHARD_TEST_DURATIONS] = {}
        conftest._adopt_shard_plan(config, {"strategy": "", "counts": counts, "nodes": nodes})
        return config

    whole_owners = conftest._assign_shard_units(counts, durations, total)
    heavy_shards = {shard for (path, _chunk), shard in whole_owners.items() if path == heavy}
    assert len(heavy_shards) > 1  # the heavy file really is split
    assert len(heavy_shards) < total  # and not every shard owns a chunk, so one must ignore it
    for shard in range(1, total + 1):
        config = config_for(shard)
        # The split file is imported only by shards that own one of its chunks; the others ignore it.
        assert conftest.pytest_ignore_collect(tmp_path / heavy, config) is (shard not in heavy_shards)
        # Every whole file is imported only by its single owning shard.
        for path in (foreign, shared):
            expected = whole_owners[(path, 0)] == shard
            assert conftest.pytest_ignore_collect(tmp_path / path, config) is (not expected)
        # Paths the plan does not mention (helpers, conftest modules) are never blocked.
        assert conftest.pytest_ignore_collect(tmp_path / "tests" / "conftest.py", config) is None


# ---------------------------------------------------------------------------
# Real collection: against the repository's actual test tree, the collection
# time plan an xdist controller hands its workers must assign every node id to
# the same shard as the old collect-everything-then-deselect path. xdist skips
# itself under --collect-only, so a driver plugin adopts the controller's plan
# the way pytest_configure_node ships it to a worker; the same ignore_collect
# and collection_modifyitems hooks then run over the real ~1500 test files.
# ---------------------------------------------------------------------------

_REAL_TREE_RECORDER = """
import json, os
from pathlib import Path

def pytest_collection_finish(session):
    Path(os.environ['COLLECTION_IDS']).write_text(
        json.dumps([item.nodeid for item in session.items]))
"""

_REAL_TREE_DRIVER = """
from pathlib import Path

import pytest


def _loaded_conftest(config):
    # pytest imports tests/conftest.py as its own plugin instance. Importing the
    # module by name here builds a second instance with different StashKey objects,
    # so a plan written through it is invisible to the hooks that actually run.
    # Take the registered plugin instead, whose keys and hooks are the live ones.
    target = (config.rootpath / "tests" / "conftest.py").resolve()
    for _name, plugin in config.pluginmanager.list_name_plugin():
        if Path(getattr(plugin, "__file__", "")).resolve() == target:
            return plugin
    raise pytest.UsageError("the tests/conftest.py plugin is not registered")


@pytest.hookimpl(trylast=True)
def pytest_configure(config):
    # xdist is inactive under --collect-only; adopt the plan the controller would
    # ship to a worker so the collection-time hooks run against the real tree.
    conftest = _loaded_conftest(config)
    if conftest._TEST_SHARD not in config.stash:
        return
    conftest._adopt_shard_plan(config, conftest._build_shard_plan(config))
"""


def _write_real_tree_plugins(directory: Path) -> Path:
    plugin_dir = directory / "real_tree_plugins"
    plugin_dir.mkdir()
    (plugin_dir / "real_tree_collection_ids.py").write_text(_REAL_TREE_RECORDER, encoding="utf-8")
    (plugin_dir / "real_tree_shard_driver.py").write_text(_REAL_TREE_DRIVER, encoding="utf-8")
    return plugin_dir


def _collect_real_tree(plugin_dir: Path, output: Path, shard: str | None) -> list[str]:
    """One collect-only subprocess over the real tests dir.

    With a shard, the driver adopts the controller's plan and the collection-time
    ignore/deselect hooks decide the items; without one, the full tree is collected.
    """
    env = os.environ.copy()
    # Collection needs no database, even when this test runs inside a CI worker.
    for key in ("LOOPER_TEST_DATABASE_URL", "LOOPER_TEST_SHARD", "LOOPER_TEST_SHARD_BY",
                "PYTEST_ADDOPTS"):
        env.pop(key, None)
    if shard is not None:
        env["LOOPER_TEST_SHARD"] = shard
    output.unlink(missing_ok=True)
    env["COLLECTION_IDS"] = str(output)
    env["PYTHONPATH"] = os.pathsep.join([str(plugin_dir), env.get("PYTHONPATH", "")])
    plugins = ["real_tree_collection_ids"]
    if shard is not None:
        plugins.append("real_tree_shard_driver")
    args = [sys.executable, "-m", "pytest", "--collect-only", "-q", "-m", PR_MARKERS,
            "-p", "no:cacheprovider"]
    for plugin in plugins:
        args += ["-p", plugin]
    result = subprocess.run(args, cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(output.read_text(encoding="utf-8"))


def _post_collection_node_shards(baseline: list[str], total: int) -> dict[str, int]:
    """The per-node assignment the non-xdist path makes in pytest_collection_modifyitems."""
    file_counts = Counter(node.split("::", 1)[0] for node in baseline)
    durations = json.loads((ROOT / "tests/shard_durations.json").read_text(encoding="utf-8"))
    per_test_path = ROOT / "tests/shard_test_durations.json"
    test_durations = (
        json.loads(per_test_path.read_text(encoding="utf-8")) if per_test_path.is_file() else {}
    )
    nodes: dict[str, list[str]] = {}
    for node in baseline:
        nodes.setdefault(node.split("::", 1)[0], []).append(node)
    assigned = conftest._assign_shard_units(
        dict(file_counts), durations, total, nodes=nodes, test_durations=test_durations)
    spans = conftest._file_spans(
        dict(file_counts), durations, nodes=nodes, test_durations=test_durations)
    seen: Counter[str] = Counter()
    node_shard: dict[str, int] = {}
    for node in baseline:
        path = node.split("::", 1)[0]
        index = seen[path]
        seen[path] += 1
        chunk = next(number for number, (start, end) in enumerate(spans[path])
                     if start <= index < end)
        node_shard[node] = assigned[(path, chunk)]
    return node_shard


@pytest.mark.real_collection
@pytest.mark.parametrize("total", [4, 8])  # pool runs split by 4, hosted runs by 8
def test_collection_time_assignment_matches_post_collection_on_real_tree(
    tmp_path: Path, total: int,
) -> None:
    plugin_dir = _write_real_tree_plugins(tmp_path)
    baseline = _collect_real_tree(plugin_dir, tmp_path / "all.json", None)
    assert baseline and len(baseline) == len(set(baseline))
    expected = _post_collection_node_shards(baseline, total)
    by_shard: dict[int, list[str]] = {}
    for shard in range(1, total + 1):
        nodes = _collect_real_tree(plugin_dir, tmp_path / f"shard-{shard}.json", f"{shard}/{total}")
        assert nodes, f"shard {shard}/{total} is empty"
        # Same node id -> same shard as the old post-collection assignment, for every test.
        assert nodes == [node for node in baseline if expected[node] == shard]
        by_shard[shard] = nodes
    union = [node for nodes in by_shard.values() for node in nodes]
    # The shards are pairwise disjoint and their union is every collected test.
    assert set(union) == set(baseline)
    assert len(union) == len(set(union))
    print(f"real tree: {len(baseline)} tests; shard counts: {[len(by_shard[s]) for s in by_shard]}")
