"""The lifecycle of a task's strongly owned containers: the transition table and what the steward does with it.

Docker and the registry are stand-ins; no test reaches a real daemon.
"""
import asyncio

import pytest

from looper.agents import task_containers as tc
from tests.test_task_containers import (  # noqa: F401  (fixtures)
    FakeDocker, STEP_WORKTREE, WORKTREE, clock, make_steward, no_project_override, notes, registry, stored,
    switch_on, view)

S, E, A = tc.State, tc.Event, tc.Action
STRONG, WEAK, NONE = tc.Ownership.STRONG, tc.Ownership.WEAK, tc.Ownership.NONE
CONFIG = tc.Config(enabled=True, stop_after_hours=24, remove_after_days=0)  # cleanup disabled
REMOVING = tc.Config(enabled=True, stop_after_hours=24, remove_after_days=7)


@pytest.mark.parametrize("state, event, age_hours, config, terminal, action, to", [
    # a running task's container is registered when first seen
    (None, E.SEEN, 0, CONFIG, False, A.REGISTER, S.RUNNING),
    (S.RUNNING, E.SEEN, 0, CONFIG, False, A.NOTHING, None),
    (S.PAUSED, E.SEEN, 0, CONFIG, False, A.NOTHING, None),
    # stop pauses; a stop that was not confirmed is retried; stopping a paused one changes nothing
    (None, E.STOP, 0, CONFIG, False, A.PAUSE, S.PAUSED),
    (S.RUNNING, E.STOP, 0, CONFIG, False, A.PAUSE, S.PAUSED),
    (S.PAUSING, E.STOP, 0, CONFIG, False, A.PAUSE, S.PAUSED),
    (S.PAUSING, E.TICK, 0, CONFIG, False, A.PAUSE, S.PAUSED),
    (S.PAUSED, E.STOP, 0, CONFIG, False, A.NOTHING, None),
    (S.STOPPED, E.STOP, 0, CONFIG, False, A.NOTHING, None),
    # restart unpauses; a stopped container is not brought back
    (S.PAUSED, E.RESTART, 0, CONFIG, False, A.UNPAUSE, S.RUNNING),
    (S.PAUSING, E.RESTART, 0, CONFIG, False, A.UNPAUSE, S.RUNNING),
    (S.RUNNING, E.RESTART, 0, CONFIG, False, A.NOTHING, None),
    (S.STOPPED, E.RESTART, 0, CONFIG, False, A.NOTHING, None),
    # one that stays paused is stopped after the grace period, not before
    (S.PAUSED, E.TICK, 23.9, CONFIG, False, A.NOTHING, None),
    (S.PAUSED, E.TICK, 24, CONFIG, False, A.STOP, S.STOPPED),
    (S.PAUSED, E.TICK, 5, tc.Config(enabled=True, stop_after_hours=4), False, A.STOP, S.STOPPED),
    (S.RUNNING, E.TICK, 1000, CONFIG, False, A.NOTHING, None),
    # a task that ended for good: stopped at once, from every live state
    (None, E.ENDED, 0, CONFIG, False, A.STOP, S.STOPPED),
    (S.RUNNING, E.ENDED, 0, CONFIG, False, A.STOP, S.STOPPED),
    (S.PAUSING, E.ENDED, 0, CONFIG, False, A.STOP, S.STOPPED),
    (S.PAUSED, E.ENDED, 0, CONFIG, False, A.STOP, S.STOPPED),
    (S.STOPPED, E.ENDED, 0, CONFIG, False, A.NOTHING, None),
    # a deleted task: stopped at once; removed only when cleanup is on
    (None, E.DELETED, 0, CONFIG, False, A.STOP, S.STOPPED),
    (S.RUNNING, E.DELETED, 0, CONFIG, False, A.STOP, S.STOPPED),
    (S.PAUSED, E.DELETED, 0, CONFIG, False, A.STOP, S.STOPPED),
    (S.STOPPED, E.DELETED, 0, CONFIG, False, A.NOTHING, None),
    (S.STOPPED, E.DELETED, 0, REMOVING, False, A.REMOVE, S.REMOVED),
    # cleanup disabled, or the task still open: a stopped container is never removed on a tick
    (S.STOPPED, E.TICK, 24 * 365, CONFIG, True, A.NOTHING, None),
    (S.STOPPED, E.TICK, 24 * 365, REMOVING, False, A.NOTHING, None),
    # a terminal task's stopped container: the age boundary, not before
    (S.STOPPED, E.TICK, 24 * 7 - 1, REMOVING, True, A.NOTHING, None),
    (S.STOPPED, E.TICK, 24 * 7, REMOVING, True, A.REMOVE, S.REMOVED),
    (S.PAUSED, E.TICK, 24 * 30, REMOVING, True, A.STOP, S.STOPPED),  # a paused one is stopped first, never removed
    (S.REMOVED, E.TICK, 24 * 30, REMOVING, True, A.NOTHING, None),
    (S.REMOVED, E.DELETED, 0, REMOVING, False, A.NOTHING, None),
])
def test_transition_table(state, event, age_hours, config, terminal, action, to):
    step = tc.plan(state, STRONG, event, age_hours=age_hours, config=config, task_terminal=terminal)
    assert (step.action, step.to) == (action, to)


@pytest.mark.parametrize("ownership", [WEAK, NONE])
@pytest.mark.parametrize("state", [None, *tc.State])
@pytest.mark.parametrize("event", list(tc.Event))
def test_only_a_strongly_owned_container_is_ever_acted_on(ownership, state, event):
    assert tc.plan(state, ownership, event, age_hours=10 ** 6, config=REMOVING,
                   task_terminal=True).action is A.NOTHING


def test_weak_never_stopped_or_removed(stored, notes, registry, clock, monkeypatch):
    """Every event, with removal on and every grace period long over: a weak or unrelated container is untouched,
    including one a forged registry row claims as strong."""
    switch_on(stored, stop_after_hours=1, remove_after_days=1)
    docker = FakeDocker([view("stack", oneoff=False), view("stack-step", directory=STEP_WORKTREE, oneoff=False),
                         view("mine-elsewhere", directory="/home/me/project"),
                         view("someone", directory="/work/task-worktrees/task-12")])
    for cid in docker.containers:
        registry.rows[("task-1", cid)] = {
            "task_id": "task-1", "container_id": cid, "ownership": "strong", "state": "paused",
            "paused_at": clock(), "stopped_at": None, "limit_outcome": None}
    clock.later(days=60)
    for status in ("stopped", "completed", "running", None):
        steward = make_steward(docker, clock, monkeypatch, status=status)
        for event in tc.Event:
            asyncio.run(steward.handle(event, "task-1"))
    assert docker.mutations() == []
    assert {c.state for c in docker.containers.values()} == {"running"}


def test_remove_never_passes_volume_flag(stored, notes, registry, clock, monkeypatch):
    switch_on(stored, remove_after_days=1)
    docker = FakeDocker([view("mine"), view("step", directory=STEP_WORKTREE)])
    steward = make_steward(docker, clock, monkeypatch, status="completed")
    asyncio.run(steward.handle(tc.Event.ENDED, "task-1"))
    clock.later(days=2)
    asyncio.run(steward.handle(tc.Event.TICK, "task-1"))
    removals = [c for c in docker.calls if c[0] == "rm"]
    assert sorted(removals) == [["rm", "id-mine"], ["rm", "id-step"]]
    assert not any(flag in call for call in docker.calls for flag in ("-v", "--volumes", "-f", "--force"))
    assert docker.containers == {} and registry.states() == {"id-mine": "removed", "id-step": "removed"}


def test_removal_is_disabled_by_remove_after_days_zero(stored, notes, registry, clock, monkeypatch):
    switch_on(stored, remove_after_days=0)
    docker = FakeDocker([view("mine")])
    steward = make_steward(docker, clock, monkeypatch, status="completed")
    asyncio.run(steward.handle(tc.Event.ENDED, "task-1"))
    clock.later(days=400)
    asyncio.run(steward.handle(tc.Event.TICK, "task-1"))
    assert "rm" not in docker.verbs() and docker.containers["id-mine"].state == "exited"


def test_a_running_container_is_never_removed(stored, notes, registry, clock, monkeypatch):
    switch_on(stored, remove_after_days=1)
    docker = FakeDocker([view("mine")])
    steward = make_steward(docker, clock, monkeypatch, status="completed")
    asyncio.run(steward.handle(tc.Event.ENDED, "task-1"))
    docker.containers["id-mine"] = view("mine", state="running")  # started again by hand
    clock.later(days=2)
    asyncio.run(steward.handle(tc.Event.TICK, "task-1"))
    assert "rm" not in docker.verbs()


def test_step_worktree_container_is_strong(stored, notes, registry, clock, monkeypatch):
    switch_on(stored)
    docker = FakeDocker([view("step", directory=STEP_WORKTREE + "/pkg"),
                         view("other-task-step", directory="/work/worktrees/task-12/build-1")])
    asyncio.run(make_steward(docker, clock, monkeypatch).handle(tc.Event.STOP, "task-1"))
    assert docker.containers["id-step"].state == "paused"
    assert docker.containers["id-other-task-step"].state == "running"


def test_the_stop_after_hours_setting_moves_the_grace_period(stored, notes, registry, clock, monkeypatch):
    switch_on(stored, stop_after_hours=2)
    docker = FakeDocker([view("mine")])
    steward = make_steward(docker, clock, monkeypatch)
    asyncio.run(steward.handle(tc.Event.STOP, "task-1"))
    clock.later(hours=1)
    asyncio.run(steward.handle(tc.Event.TICK, "task-1"))
    assert docker.containers["id-mine"].state == "paused"
    clock.later(hours=1)
    asyncio.run(steward.handle(tc.Event.TICK, "task-1"))
    assert docker.containers["id-mine"].state == "exited" and registry.states() == {"id-mine": "stopped"}
    assert "Stopped 1" in notes[-1]["summary"] and "does not come back" in notes[-1]["summary"]


def test_a_restart_does_not_bring_back_a_stopped_container(stored, notes, registry, clock, monkeypatch):
    switch_on(stored, stop_after_hours=1)
    docker = FakeDocker([view("mine")])
    asyncio.run(make_steward(docker, clock, monkeypatch).handle(tc.Event.STOP, "task-1"))
    clock.later(hours=2)
    asyncio.run(make_steward(docker, clock, monkeypatch).handle(tc.Event.TICK, "task-1"))
    assert "does not come back when the task restarts" in notes[-1]["summary"]
    docker.calls.clear()
    asyncio.run(make_steward(docker, clock, monkeypatch, status="running").handle(tc.Event.RESTART, "task-1"))
    assert docker.calls == [] and docker.containers["id-mine"].state == "exited"


def test_a_sweep_reads_each_tasks_real_state(stored, notes, registry, clock, monkeypatch):
    """A tick or a start-up sweep: the grace period runs on, a task that ended while the server was down has its
    containers stopped, a task that is running again has them released, a deleted task's are removed (cleanup on
    by default; a deleted task has no grace period)."""
    switch_on(stored)
    states = {"stopped-task": "stopped", "ended-task": "completed", "running-task": "running", "deleted-task": None}
    docker = FakeDocker([view(t, directory=f"/work/task-worktrees/{t}") for t in states])
    steward = tc.Steward(runtime_root="/work", runner=docker, clock=clock)

    async def read_roots(task_id):
        return tc.roots_for(task_id, "/work"), states[task_id]

    monkeypatch.setattr(steward, "_roots", read_roots)
    for task_id in states:  # as if every task's containers were paused before the server went down
        asyncio.run(registry.register(task_id, f"id-{task_id}", ownership="strong", state="paused"))
        docker.containers[f"id-{task_id}"] = view(task_id, state="paused", directory=f"/work/task-worktrees/{task_id}")
    asyncio.run(steward.handle(tc.Event.TICK, None))
    assert registry.states("stopped-task") == {"id-stopped-task": "paused"}  # still inside its grace period
    assert registry.states("ended-task") == {"id-ended-task": "stopped"}
    assert registry.states("running-task") == {"id-running-task": "running"}
    # The deleted task has no grace period: its paused container is stopped and removed at once, never with -v.
    assert "id-deleted-task" not in docker.containers and registry.states("deleted-task") == {}
    assert ["rm", "id-deleted-task"] in docker.calls
    assert not any(flag in call for call in docker.calls for flag in ("-v", "--volumes", "-f", "--force"))
    clock.later(hours=25)
    asyncio.run(steward.handle(tc.Event.TICK, None))
    assert registry.states("stopped-task") == {"id-stopped-task": "stopped"}


def test_a_deleted_task_keeps_its_container_when_cleanup_is_disabled(stored, notes, registry, clock, monkeypatch):
    switch_on(stored, remove_after_days=0)
    states = {"deleted-task": None}
    docker = FakeDocker([view("deleted-task", directory="/work/task-worktrees/deleted-task")])
    steward = tc.Steward(runtime_root="/work", runner=docker, clock=clock)

    async def read_roots(task_id):
        return tc.roots_for(task_id, "/work"), states[task_id]

    monkeypatch.setattr(steward, "_roots", read_roots)
    asyncio.run(registry.register("deleted-task", "id-deleted-task", ownership="strong", state="paused"))
    docker.containers["id-deleted-task"] = view("deleted-task", state="paused",
                                                directory="/work/task-worktrees/deleted-task")
    asyncio.run(steward.handle(tc.Event.TICK, None))
    assert "rm" not in docker.verbs() and docker.containers["id-deleted-task"].state == "exited"


def test_a_container_that_disappeared_leaves_the_registry(stored, notes, registry, clock, monkeypatch):
    switch_on(stored)
    docker = FakeDocker([view("mine")])
    steward = make_steward(docker, clock, monkeypatch)
    asyncio.run(steward.handle(tc.Event.STOP, "task-1"))
    del docker.containers["id-mine"]
    asyncio.run(steward.handle(tc.Event.TICK, "task-1"))
    assert registry.rows == {}


def test_polling_registers_the_containers_of_running_tasks_only(stored, notes, registry, clock, monkeypatch):
    switch_on(stored)
    states = {"task-1": "running", "task-2": "stopped"}
    docker = FakeDocker([view("a", directory="/work/task-worktrees/task-1"),
                         view("b", directory="/work/task-worktrees/task-2")])
    steward = tc.Steward(runtime_root="/work", runner=docker, clock=clock)

    async def read_roots(task_id):
        return tc.roots_for(task_id, "/work"), states[task_id]

    monkeypatch.setattr(steward, "_roots", read_roots)

    async def active():
        return ["task-1", "task-2"]

    monkeypatch.setattr(tc, "_active_task_ids", active)
    asyncio.run(steward.handle(tc.Event.SEEN, None))
    assert registry.states("task-1") == {"id-a": "running"} and registry.states("task-2") == {}
    # Only the running task's newly registered container is capped, once; the stopped task is never touched.
    expected = 16 * 1024 ** 3 - 2 * 1024 ** 3 - 1024 ** 3
    assert [c for c in docker.calls if c[0] == "update"] == [
        ["update", "--memory", str(expected), "--memory-swap", str(expected), "id-a"]]
    assert registry.rows[("task-1", "id-a")]["limit_outcome"] == "applied"
    asyncio.run(steward.handle(tc.Event.SEEN, None))  # a second look applies nothing again
    assert len([c for c in docker.calls if c[0] == "update"]) == 1


def test_a_new_container_is_capped_once_through_the_update_seam(stored, notes, registry, clock, monkeypatch):
    switch_on(stored)
    docker = FakeDocker([view("a", directory="/work/task-worktrees/task-1")])
    states = {"task-1": "running"}
    steward = tc.Steward(runtime_root="/work", runner=docker, clock=clock)

    async def read_roots(task_id):
        return tc.roots_for(task_id, "/work"), states[task_id]

    async def active():
        return ["task-1"]

    monkeypatch.setattr(steward, "_roots", read_roots)
    monkeypatch.setattr(tc, "_active_task_ids", active)
    asyncio.run(steward.handle(tc.Event.SEEN, None))
    expected = 16 * 1024 ** 3 - 2 * 1024 ** 3 - 1024 ** 3  # total minus the DB reserve and headroom
    assert [c for c in docker.calls if c[0] == "update"] == [
        ["update", "--memory", str(expected), "--memory-swap", str(expected), "id-a"]]
    assert docker.memory_limits == {"id-a": expected}
    assert registry.rows[("task-1", "id-a")]["limit_outcome"] == "applied"
    assert any("memory cap" in n["summary"] for n in notes)
    asyncio.run(steward.handle(tc.Event.SEEN, None))  # already registered: the seam does not run again
    assert len([c for c in docker.calls if c[0] == "update"]) == 1


def test_an_unreadable_total_sets_no_cap_and_records_the_typed_warning(stored, notes, registry, clock, monkeypatch):
    switch_on(stored)
    docker = FakeDocker([view("a", directory="/work/task-worktrees/task-1")], mem_total=None)
    states = {"task-1": "running"}
    steward = tc.Steward(runtime_root="/work", runner=docker, clock=clock)

    async def read_roots(task_id):
        return tc.roots_for(task_id, "/work"), states[task_id]

    async def active():
        return ["task-1"]

    monkeypatch.setattr(steward, "_roots", read_roots)
    monkeypatch.setattr(tc, "_active_task_ids", active)
    asyncio.run(steward.handle(tc.Event.SEEN, None))
    assert [c for c in docker.calls if c[0] == "update"] == []
    assert registry.rows[("task-1", "id-a")]["limit_outcome"] == "unknown-total"
    assert any("without a memory cap" in n["summary"] and "could not be read" in n["summary"] for n in notes)


def test_the_loop_polls_when_idle_and_handles_queued_events_in_order(monkeypatch):
    async def run():
        steward = tc.Steward(runtime_root="/work", runner=FakeDocker(), poll_seconds=0.05)
        handled, polled = [], []

        async def handle(event, task_id, **kwargs):
            handled.append((event, task_id))

        async def poll():
            polled.append(1)

        monkeypatch.setattr(steward, "handle", handle)
        monkeypatch.setattr(steward, "_poll", poll)
        steward.start()
        for event in (tc.Event.STOP, tc.Event.RESTART, tc.Event.ENDED):
            steward.submit(event, "task-1")
        await asyncio.wait_for(steward.drain(), 5)
        await asyncio.sleep(0.2)
        await steward.stop()
        assert handled == [(tc.Event.STOP, "task-1"), (tc.Event.RESTART, "task-1"), (tc.Event.ENDED, "task-1")]
        assert len(polled) >= 2
    asyncio.run(run())


def _fast_deadlines(monkeypatch, *, event=0.4, call=0.4):
    monkeypatch.setattr(tc, "EVENT_DEADLINE_SEC", event)
    monkeypatch.setattr(tc, "DOCKER_TIMEOUT_SEC", call)
    monkeypatch.setattr(tc, "STOP_GRACE_SECONDS", 0)
    monkeypatch.setattr(tc, "STOP_MARGIN_SECONDS", 0.0)


def test_two_slow_stops_are_both_done_and_recorded(stored, notes, registry, clock, monkeypatch):
    """Each stop takes close to its own deadline; together they take longer than the old whole-task deadline."""
    _fast_deadlines(monkeypatch)
    switch_on(stored)
    docker = FakeDocker([view("a", state="paused"), view("b", state="paused")], slow={"stop": 0.25})
    for cid in docker.containers:
        registry.rows[("task-1", cid)] = {
            "task_id": "task-1", "container_id": cid, "ownership": "strong", "state": "paused",
            "paused_at": clock(), "stopped_at": None, "limit_outcome": None}
    steward = make_steward(docker, clock, monkeypatch, status="completed")
    asyncio.run(steward.handle(E.ENDED, "task-1"))
    assert [c.state for c in docker.containers.values()] == ["exited", "exited"]
    assert registry.states() == {"id-a": "stopped", "id-b": "stopped"}
    assert [n["summary"] for n in notes if "Stopped 2" in n["summary"]]
    assert not [n for n in notes if "no container" in n["summary"] or "did not confirm" in n["summary"]]


def test_a_stop_that_does_not_answer_is_cancelled_and_recorded_as_unknown(stored, notes, registry, clock,
                                                                         monkeypatch):
    """The first stop is confirmed, the second hangs: the first is recorded, the second is unknown (never "nothing
    was changed"), its client call is cancelled, and the next pass settles it from what Docker really says."""
    _fast_deadlines(monkeypatch, call=0.1)
    switch_on(stored)
    docker = FakeDocker([view("a", state="paused"), view("b", state="paused")], hang={("stop", "id-b")})
    for cid in docker.containers:
        registry.rows[("task-1", cid)] = {
            "task_id": "task-1", "container_id": cid, "ownership": "strong", "state": "paused",
            "paused_at": clock(), "stopped_at": None, "limit_outcome": None}
    steward = make_steward(docker, clock, monkeypatch, status="completed")
    asyncio.run(steward.handle(E.ENDED, "task-1"))
    assert docker.cancelled == [["stop", "-t", "0", "id-b"]]
    summaries = [n["summary"] for n in notes]
    assert any(t.startswith("Stopped 1 container(s)") and "a" in t for t in summaries)
    assert any("did not confirm in time" in t and "b" in t for t in summaries)
    assert not any("no container" in t for t in summaries)
    assert registry.states() == {"id-a": "stopped", "id-b": "paused"}
    # The daemon did stop b meanwhile: the next pass finds it exited and records it, without another stop.
    docker.containers["id-b"] = tc.ContainerView(**{**docker.containers["id-b"].__dict__, "state": "exited"})
    docker.hang.clear()
    asyncio.run(steward.handle(E.TICK, None))
    assert registry.states() == {"id-a": "stopped", "id-b": "stopped"}
    assert len([c for c in docker.mutations() if c[0] == "stop"]) == 2


def test_a_cut_short_task_still_records_what_was_done(stored, notes, registry, clock, monkeypatch):
    """The whole handling is cancelled from outside after the first stop: its record is written anyway."""
    switch_on(stored)
    docker = FakeDocker([view("a", state="paused"), view("b", state="paused")], hang={("stop", "id-b")})
    for cid in docker.containers:
        registry.rows[("task-1", cid)] = {
            "task_id": "task-1", "container_id": cid, "ownership": "strong", "state": "paused",
            "paused_at": clock(), "stopped_at": None, "limit_outcome": None}
    steward = make_steward(docker, clock, monkeypatch, status="completed")

    async def run():
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.3):
                await steward.handle(E.ENDED, "task-1")

    asyncio.run(run())
    assert any(n["summary"].startswith("Stopped 1 container(s)") for n in notes)
    assert not any("no container" in n["summary"] for n in notes)


def test_a_delete_does_not_forget_a_container_whose_stop_is_unknown(stored, notes, registry, clock, monkeypatch):
    _fast_deadlines(monkeypatch, call=0.1)
    switch_on(stored)
    docker = FakeDocker([view("a", state="paused")], hang={("stop", "id-a")})
    registry.rows[("task-1", "id-a")] = {
        "task_id": "task-1", "container_id": "id-a", "ownership": "strong", "state": "paused",
        "paused_at": clock(), "stopped_at": None, "limit_outcome": None}
    steward = make_steward(docker, clock, monkeypatch, status=None)
    asyncio.run(steward.handle(E.DELETED, "task-1"))
    assert ("task-1", "id-a") in registry.rows


def test_an_active_task_takes_only_its_restart_rows_on_a_tick(stored, notes, registry, clock, monkeypatch):
    """A restart whose unpause was lost must be retried by the next tick, not turned into a pause or a stop."""
    switch_on(stored, stop_after_hours=1)
    docker = FakeDocker([view("a", state="paused")])
    registry.rows[("task-1", "id-a")] = {
        "task_id": "task-1", "container_id": "id-a", "ownership": "strong", "state": "paused",
        "paused_at": clock(), "stopped_at": None, "limit_outcome": None}
    clock.later(hours=5)
    steward = make_steward(docker, clock, monkeypatch, status="running")
    asyncio.run(steward.handle(E.TICK, None))
    assert docker.mutations() == [["unpause", "id-a"]]


def test_the_docker_command_shapes_are_pinned(stored, notes, registry, clock, monkeypatch):
    switch_on(stored, remove_after_days=1)
    docker = FakeDocker([view("a")])
    steward = make_steward(docker, clock, monkeypatch, status="completed")  # a terminal task: cleanup can remove
    asyncio.run(steward.handle(E.STOP, "task-1"))
    clock.later(hours=25)
    asyncio.run(steward.handle(E.TICK, "task-1"))  # paused 25 h: stop
    clock.later(days=2)
    asyncio.run(steward.handle(E.TICK, "task-1"))  # stopped 2 days on an ended task: rm
    steward = make_steward(docker, clock, monkeypatch, status="running", roots=tc.roots_for("task-1", "/work"))
    ps = docker.calls[0]
    assert ps[:4] == ["ps", "-a", "--no-trunc", "--filter"] and ps[4] == "label=com.docker.compose.project"
    assert ps[5:] == ["--format", tc._LIST_FORMAT]
    assert docker.mutations() == [["pause", "id-a"], ["stop", "-t", "10", "id-a"], ["rm", "id-a"]]
    assert tc.call_deadline(["stop", "-t", "10", "x"]) > tc.STOP_GRACE_SECONDS > 0
    assert tc.call_deadline(["pause", "x"]) == tc.DOCKER_TIMEOUT_SEC


def test_parse_reads_real_docker_ps_output():
    line = "\t".join(("0123abcd" * 8, "proj-web-run-1", "Running", "proj", "/work/task-worktrees/task-1", "True"))
    other = "\t".join(("beef" * 16, "db", "exited", "proj", "", ""))
    parsed = tc._parse(line + "\n" + other + "\nnoise\n")
    assert [(v.name, v.state, v.oneoff) for v in parsed] == [("proj-web-run-1", "running", True), ("db", "exited", False)]
