"""The default memory cap, its project override and the terminal-task cleanup age.

Docker is a stand-in everywhere: no test reaches a real daemon.
"""
import asyncio

import pytest

from looper.agents import task_containers as tc
from tests.test_task_containers import (  # noqa: F401  (fixtures)
    FakeDocker, clock, make_steward, no_project_override, notes, registry, stored, switch_on, view)

GIB = 1024 ** 3
MIB = 1024 ** 2


# --- the cap arithmetic ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    ("8317202432", 8317202432), ("8317202432\n", 8317202432), ("7.7GiB", int(7.7 * GIB)),
    ("2048 MiB", 2 * GIB), ("512MB", 512 * MIB), ("1.5g", int(1.5 * GIB)), ("0", None),
    ("", None), ("nonsense", None), ("12 xyz", None),
])
def test_parse_bytes(text, expected):
    assert tc.parse_bytes(text) == expected


def test_default_cap_uses_total_minus_reserves_and_other_limits():
    assert tc.default_cap(16 * GIB, 0) == 16 * GIB - 2 * GIB - GIB
    assert tc.default_cap(16 * GIB, 4 * GIB) == 16 * GIB - 2 * GIB - GIB - 4 * GIB
    assert tc.default_cap(3 * GIB, 0) == 512 * MIB  # the floor
    assert tc.default_cap(3 * GIB, 100 * GIB) == 512 * MIB  # never below the floor, even when reserves exceed total
    assert tc.default_cap(None, 0) is None  # an unreadable total means no cap, never a guess
    assert tc.default_cap(0, 0) is None


def test_other_limited_memory_counts_only_limited_long_running_containers():
    long = view("long", oneoff=False, cid="id-long")
    limited = view("limited", oneoff=False, cid="id-limited")
    oneoff = view("oneoff", cid="id-oneoff")
    docker = FakeDocker([long, limited, oneoff], limits={"id-long": GIB, "id-limited": 2 * GIB})

    async def run():
        views = await tc.list_containers(docker)
        return await tc.other_limited_memory(docker, views)

    assert asyncio.run(run()) == 3 * GIB  # the one-off task container is reserved nowhere, unlimited ones add nothing
    inspect_calls = [c for c in docker.calls if c[0] == "inspect"]
    assert inspect_calls == [["inspect", "id-long", "id-limited", "--format", "{{.HostConfig.Memory}}"]]


def test_checked_cap_validates_the_override():
    assert tc.checked_cap(None) is None
    assert tc.checked_cap("none") == "none"
    assert tc.checked_cap(GIB) == str(GIB)
    assert tc.checked_cap(tc.MIN_CAP_BYTES) == str(tc.MIN_CAP_BYTES)
    for bad in ("yes", "", 1.5, tc.MIN_CAP_BYTES - 1, tc.MAX_CAP_BYTES + 1, -GIB, True):
        with pytest.raises(ValueError):
            tc.checked_cap(bad)


# --- resolve_cap: the override, the default and the unreadable total ---------------------------------------------

class Runner:
    """Records argv and answers scripted ``info``/``inspect`` results."""

    def __init__(self, *, total="16" + "G", inspect_lines=(), fail_info=False):
        self.calls = []
        self._total = total
        self._inspect = inspect_lines
        self._fail_info = fail_info

    async def __call__(self, argv):
        self.calls.append(list(argv))
        if argv[0] == "info":
            return tc.RunResult(1 if self._fail_info else 0, "" if self._fail_info else self._total)
        if argv[0] == "inspect":
            return tc.RunResult(0, "\n".join(self._inspect))
        if argv[0] == "update":
            return tc.RunResult(0)
        raise AssertionError(f"unexpected argv {argv}")


def _patch_project(monkeypatch, cap):
    async def get_task_project(task_id, *, pool=None):
        return {"id": "p1", "task_container_memory_cap": cap}

    monkeypatch.setattr(tc.db_projects, "get_task_project", get_task_project)


def test_resolve_cap_defaults_to_the_computed_value(monkeypatch):
    _patch_project(monkeypatch, None)
    runner = Runner(total=str(16 * GIB), inspect_lines=["4294967296"])
    views = [tc.ContainerView(id="id-long", name="long", state="running", project="p",
                              working_dir="/srv", oneoff=False)]
    cap, outcome = asyncio.run(tc.resolve_cap("task-1", runner, views))
    assert outcome is tc.LimitOutcome.APPLIED and cap == 16 * GIB - 2 * GIB - GIB - 4 * GIB
    assert [c[0] for c in runner.calls] == ["info", "inspect"]


def test_resolve_cap_an_explicit_project_override_skips_docker_info(monkeypatch):
    _patch_project(monkeypatch, str(GIB))
    runner = Runner()
    cap, outcome = asyncio.run(tc.resolve_cap("task-1", runner, []))
    assert outcome is tc.LimitOutcome.APPLIED and cap == GIB
    assert runner.calls == []  # the override needs no reading of the Docker machine


def test_resolve_cap_none_override_runs_without_a_cap(monkeypatch):
    _patch_project(monkeypatch, "none")
    runner = Runner()
    cap, outcome = asyncio.run(tc.resolve_cap("task-1", runner, []))
    assert cap is None and outcome is tc.LimitOutcome.NO_CAP and runner.calls == []


@pytest.mark.parametrize("total, fail_info", [("", False), (None, False), ("16G", True)])
def test_resolve_cap_an_unreadable_total_sets_no_cap_with_a_typed_outcome(monkeypatch, total, fail_info):
    _patch_project(monkeypatch, None)
    runner = Runner(total=total or "", fail_info=fail_info)
    cap, outcome = asyncio.run(tc.resolve_cap("task-1", runner, []))
    assert cap is None and outcome is tc.LimitOutcome.UNKNOWN_TOTAL
    assert [c[0] for c in runner.calls] == ["info"]  # no inspect, no update: nothing is guessed


def test_resolve_cap_floors_a_tiny_machine(monkeypatch):
    _patch_project(monkeypatch, None)
    runner = Runner(total=str(3 * GIB))
    cap, outcome = asyncio.run(tc.resolve_cap("task-1", runner, []))
    assert outcome is tc.LimitOutcome.APPLIED and cap == 512 * MIB


# --- the seam: a newly registered container gets exactly one docker update ---------------------------------------

def test_the_seam_runs_docker_update_with_the_computed_cap(stored, notes, registry, clock, monkeypatch):
    switch_on(stored)
    docker = FakeDocker([view("a")], limits={})

    async def active():
        return ["task-1"]

    steward = make_steward(docker, clock, monkeypatch, status="running")
    monkeypatch.setattr(tc, "_active_task_ids", active)
    asyncio.run(steward.handle(tc.Event.SEEN, "task-1"))
    expected = 16 * GIB - 2 * GIB - GIB
    assert [c for c in docker.calls if c[0] == "update"] == [
        ["update", "--memory", str(expected), "--memory-swap", str(expected), "id-a"]]
    assert registry.rows[("task-1", "id-a")]["limit_outcome"] == "applied"


def test_a_failed_update_is_recorded_as_failed_not_applied(stored, notes, registry, clock, monkeypatch):
    switch_on(stored)
    docker = FakeDocker([view("a")], update_fail={"id-a"})
    steward = make_steward(docker, clock, monkeypatch, status="running")
    asyncio.run(steward.handle(tc.Event.SEEN, "task-1"))
    assert registry.rows[("task-1", "id-a")]["limit_outcome"] == "failed"
    assert any("Could not apply the memory cap" in n["summary"] for n in notes)


# --- the usage guard: a running container is never capped below what it already uses ------------------------------

# With the stand-in's 16 GiB machine and no other limited container, the computed cap is 13 GiB.
DEFAULT_CAP = 16 * GIB - 2 * GIB - GIB


class StatsRunner:
    """Answers one scripted ``docker stats`` call, raw or human-readable, so the parser covers both daemon styles."""

    def __init__(self, stdout="", *, fail=False, raise_exc=False):
        self.calls = []
        self._stdout = stdout
        self._fail = fail
        self._raise = raise_exc

    async def __call__(self, argv):
        self.calls.append(list(argv))
        if self._raise:
            raise tc.DockerUnavailable("no daemon")
        return tc.RunResult(1 if self._fail else 0, self._stdout)


def test_container_memory_usage_parses_the_stats_line_raw_and_human_readable():
    raw = StatsRunner("4026531840 / 17179869184\n")
    assert asyncio.run(tc.container_memory_usage(raw, "id-a")) == 4026531840
    assert raw.calls == [["stats", "--no-stream", "--format", "{{.MemUsage}}", "id-a"]]
    human = StatsRunner("3.75GiB / 16GiB\n")
    assert asyncio.run(tc.container_memory_usage(human, "id-a")) == int(3.75 * GIB)


@pytest.mark.parametrize("stdout, fail, raise_exc", [
    ("", False, False), ("nonsense / 16GiB\n", False, False), ("", True, False), ("", False, True)])
def test_container_memory_usage_is_none_when_it_cannot_be_read(stdout, fail, raise_exc):
    runner = StatsRunner(stdout, fail=fail, raise_exc=raise_exc)
    if raise_exc:
        with pytest.raises(tc.DockerUnavailable):
            asyncio.run(tc.container_memory_usage(runner, "id-a"))
    else:
        assert asyncio.run(tc.container_memory_usage(runner, "id-a")) is None


def _register_with_usage(docker, clock, monkeypatch):
    steward = make_steward(docker, clock, monkeypatch, status="running")

    async def active():
        return ["task-1"]

    monkeypatch.setattr(tc, "_active_task_ids", active)
    asyncio.run(steward.handle(tc.Event.SEEN, "task-1"))
    return steward


def test_a_container_below_ninety_percent_usage_is_capped_and_swap_is_pinned_to_the_cap(
        stored, notes, registry, clock, monkeypatch):
    switch_on(stored)
    usage = DEFAULT_CAP * 899 // 1000  # 89.9 % of the cap
    docker = FakeDocker([view("a")], mem_usage={"id-a": usage})
    _register_with_usage(docker, clock, monkeypatch)
    assert [c for c in docker.calls if c[0] == "stats"] == [
        ["stats", "--no-stream", "--format", "{{.MemUsage}}", "id-a"]]
    # --memory-swap equals --memory: with Docker's default the container could use twice the cap through swap
    assert [c for c in docker.calls if c[0] == "update"] == [
        ["update", "--memory", str(DEFAULT_CAP), "--memory-swap", str(DEFAULT_CAP), "id-a"]]
    row = registry.rows[("task-1", "id-a")]
    assert row["limit_outcome"] == "applied" and row["limit_detail"] is None


def test_usage_just_below_the_boundary_is_capped_but_exactly_ninety_percent_is_not(
        stored, notes, registry, clock, monkeypatch):
    switch_on(stored)
    threshold = (DEFAULT_CAP * 90 + 99) // 100  # smallest usage with usage * 100 >= cap * 90
    below = FakeDocker([view("a")], mem_usage={"id-a": threshold - 1})
    _register_with_usage(below, clock, monkeypatch)
    assert [c for c in below.calls if c[0] == "update"] and registry.rows[("task-1", "id-a")]["limit_outcome"] == "applied"

    at = FakeDocker([view("a")], mem_usage={"id-a": threshold})
    registry.rows.clear()
    _register_with_usage(at, clock, monkeypatch)
    assert [c for c in at.calls if c[0] == "update"] == []
    row = registry.rows[("task-1", "id-a")]
    assert row["limit_outcome"] == "skipped-over-usage"
    assert row["limit_detail"] == {"cap_bytes": DEFAULT_CAP, "usage_bytes": threshold}


@pytest.mark.parametrize("num, den", [(90, 100), (95, 100), (100, 100), (120, 100)])
def test_a_container_at_or_above_ninety_percent_is_never_capped(stored, notes, registry, clock, monkeypatch,
                                                                 num, den):
    switch_on(stored)
    usage = (DEFAULT_CAP * num + den - 1) // den  # ceil: the 90 % case lands exactly on the skip boundary
    docker = FakeDocker([view("a")], mem_usage={"id-a": usage})
    _register_with_usage(docker, clock, monkeypatch)
    assert [c for c in docker.calls if c[0] == "update"] == []  # the workload keeps running, uncapped
    assert any(c[0] == "stats" for c in docker.calls)
    row = registry.rows[("task-1", "id-a")]
    assert row["limit_outcome"] == "skipped-over-usage"
    assert row["limit_detail"] == {"cap_bytes": DEFAULT_CAP, "usage_bytes": usage}
    note = next(n["summary"] for n in notes if "memory cap" in n["summary"])
    assert "90%" in note and str(usage) in note and str(DEFAULT_CAP) in note and "a" in note


@pytest.mark.parametrize("how", ["exits", "raises"])
def test_an_unreadable_usage_is_never_capped_and_recorded_as_unknown_usage(
        stored, notes, registry, clock, monkeypatch, how):
    switch_on(stored)
    if how == "exits":
        docker = FakeDocker([view("a")], stats_fail={"id-a"})
    else:
        docker = FakeDocker([view("a")], stats_raise={"id-a"})
    _register_with_usage(docker, clock, monkeypatch)
    assert [c for c in docker.calls if c[0] == "update"] == []
    row = registry.rows[("task-1", "id-a")]
    assert row["limit_outcome"] == "unknown-usage"
    assert row["limit_detail"] == {"cap_bytes": DEFAULT_CAP, "usage_bytes": None}
    assert any("memory usage could not be read" in n["summary"] for n in notes)


# --- the cleanup age and the terminal-task gate ------------------------------------------------------------------

def _stopped_container(docker, registry, clock, *, task_id="task-1", name="mine"):
    docker.containers["id-" + name] = view(name, state="exited")
    asyncio.run(registry.register(task_id, "id-" + name, ownership="strong", state="stopped"))


def test_cleanup_age_boundary_six_point_nine_vs_seven_point_one_days(stored, notes, registry, clock, monkeypatch):
    switch_on(stored, remove_after_days=7)
    docker = FakeDocker([])
    steward = make_steward(docker, clock, monkeypatch, status="completed")  # a terminal task
    _stopped_container(docker, registry, clock)
    clock.later(days=6.9)
    asyncio.run(steward.handle(tc.Event.TICK, "task-1"))
    assert "rm" not in docker.verbs() and registry.states() == {"id-mine": "stopped"}
    clock.later(days=0.2)  # 7.1 days in total
    asyncio.run(steward.handle(tc.Event.TICK, "task-1"))
    assert docker.calls[-1] == ["rm", "id-mine"] and registry.states() == {"id-mine": "removed"}
    assert not any(flag in call for call in docker.calls for flag in ("-v", "--volumes", "-f", "--force"))


def test_an_open_task_even_when_stopped_is_never_cleaned_up(stored, notes, registry, clock, monkeypatch):
    switch_on(stored, remove_after_days=7)
    docker = FakeDocker([])
    steward = make_steward(docker, clock, monkeypatch, status="stopped")  # stopped, but still an open task
    _stopped_container(docker, registry, clock)
    clock.later(days=7.1)
    asyncio.run(steward.handle(tc.Event.TICK, "task-1"))
    assert "rm" not in docker.verbs() and registry.states() == {"id-mine": "stopped"}


def test_a_paused_container_of_an_open_task_is_never_removed(stored, notes, registry, clock, monkeypatch):
    switch_on(stored, remove_after_days=7, stop_after_hours=24 * 365)
    docker = FakeDocker([view("mine", state="paused")])
    steward = make_steward(docker, clock, monkeypatch, status="stopped")
    asyncio.run(registry.register("task-1", "id-mine", ownership="strong", state="paused"))
    clock.later(days=30)
    asyncio.run(steward.handle(tc.Event.TICK, "task-1"))
    assert "rm" not in docker.verbs() and registry.states() == {"id-mine": "paused"}


def test_cleanup_zero_keeps_a_terminal_tasks_container_forever(stored, notes, registry, clock, monkeypatch):
    switch_on(stored, remove_after_days=0)
    docker = FakeDocker([])
    steward = make_steward(docker, clock, monkeypatch, status="cancelled")
    _stopped_container(docker, registry, clock)
    clock.later(days=400)
    asyncio.run(steward.handle(tc.Event.TICK, "task-1"))
    assert "rm" not in docker.verbs() and registry.states() == {"id-mine": "stopped"}
