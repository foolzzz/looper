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
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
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
    assert "needs: [changes, route, agent-system, shard-partition, bridge-schema-pg18, provenance, dashboard, wheel-smoke, release-docs-gate, release-wheel-smoke]" in result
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
    upload = next(step for step in steps if step.get("uses", "").startswith("actions/upload-artifact@"))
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
    assert own["if"] == "needs.changes.outputs.skip_tests != 'true'"  # also skipped on a verified tree
    assert any("tests/test_ci_shards.py" in str(step.get("run", "")) for step in own["steps"])
    assert "shard-partition" in jobs["agent-system-result"]["needs"]  # the required check still covers it
    assert jobs["agent-system-result"]["steps"][0]["env"]["PARTITION_RESULT"] == "${{ needs.shard-partition.result }}"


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
    # A hang must stay red: nothing swallows the exit status.
    assert "|| true" not in run and "continue-on-error" not in next(
        step for step in steps if step.get("name") == "Run the tests")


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
            assert "if: ${{ !cancelled() && needs.changes.result == 'success' && needs.changes.outputs.verified_tree != 'true' }}" in body
        else:
            assert "needs: changes" in body
        steps = body.split("    steps:\n", 1)[1].split("      - ")[1:]
        assert steps
        assert all("if: needs.changes.outputs.docs_only != 'true'" in step
                   or "if: always() && needs.changes.outputs.docs_only != 'true'" in step
                   or "if: needs.changes.outputs.skip_tests != 'true'" in step  # also skipped on a verified tree
                   or "if: always() && needs.changes.outputs.skip_tests != 'true'" in step
                   or "if: needs.changes.outputs.docs_only != 'true' && needs.changes.outputs.verified_tree == 'true'" in step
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
    changes = workflow.split("  changes:\n", 1)[1].split("\n  route:", 1)[0]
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
    dict(zip(("changes", "agent-system", "bridge-schema-pg18", "provenance", "dashboard", "wheel-smoke",
              "release-docs-gate", "release-wheel-smoke"), ("success", "success", *optional)))
    for optional in product(("success", "skipped"), repeat=6)
] + [
    {name: result} for name in ("changes", "agent-system", "bridge-schema-pg18", "provenance", "dashboard",
                                "wheel-smoke", "release-docs-gate", "release-wheel-smoke")
    for result in ("failure", "cancelled")
] + [{name: "skipped"} for name in ("changes", "agent-system")])
def test_required_check_uses_actual_needs_results(results) -> None:
    job = _workflow()["jobs"]["agent-system-result"]
    assert job["if"] == "always()"  # Still execute after a failed or skipped dependency.
    all_results = {name: "success" for name in job["needs"]}
    all_results.update(results)
    step, = job["steps"]
    env = os.environ.copy()
    for name, expression in step["env"].items():
        if expression.startswith("${{ needs.changes.outputs."):  # verified-tree outputs: not a verified run here
            env[name] = "false" if name == "VERIFIED_TREE" else ""
            continue
        match = re.fullmatch(r"\$\{\{ needs\.([\w-]+)\.result \}\}", expression)
        assert match, expression
        env[name] = all_results[match[1]]
    result = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", step["run"]],
                            env=env, capture_output=True, text=True, timeout=10)
    expected = (all(all_results[name] == "success" for name in ("changes", "agent-system"))
                and all(value in ("success", "skipped") for value in all_results.values()))
    assert (result.returncode == 0) is expected, result.stdout + result.stderr


@pytest.mark.parametrize("shards,docs,wheel,expected", [
    ("skipped", "success", "success", True),
    ("success", "success", "success", False),  # shards must not exist on a verified tree
    ("skipped", "skipped", "success", False),  # the release jobs must really have run
    ("skipped", "success", "skipped", False),
    ("skipped", "failure", "success", False),
    ("skipped", "success", "failure", False),
    ("failure", "success", "success", False),
])
def test_required_check_on_a_verified_tree(shards, docs, wheel, expected) -> None:
    job = _workflow()["jobs"]["agent-system-result"]
    step, = job["steps"]
    env = os.environ.copy()
    results = {"changes": "success", "agent-system": shards, "release-docs-gate": docs, "release-wheel-smoke": wheel}
    for name, expression in step["env"].items():
        if expression.startswith("${{ needs.changes.outputs."):
            env[name] = "true" if name == "VERIFIED_TREE" else "tree summary"
            continue
        env[name] = results.get(re.fullmatch(r"\$\{\{ needs\.([\w-]+)\.result \}\}", expression)[1], "skipped")
    result = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", step["run"]],
                            env=env, capture_output=True, text=True, timeout=10)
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
    release_steps = release["jobs"]["release"]["steps"]
    assert job["services"]["postgres"] == release["jobs"]["release"]["services"]["postgres"]
    for name in ("Build the dashboard", "Check that the installed wheel runs looper serve"):
        step = next(step for step in job["steps"] if step.get("name") == name)
        assert step == next(step for step in release_steps if step.get("name") == name)
    assert job["timeout-minutes"]
    assert "wheel-smoke" in _workflow()["jobs"]["agent-system-result"]["needs"]
