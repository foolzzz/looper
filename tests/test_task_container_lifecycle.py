"""The lifecycle of a task's strongly owned containers: the transition table and what the steward does with it.

Docker and the registry are stand-ins; no test reaches a real daemon.
"""
import asyncio

import pytest

from looper.agents import task_containers as tc
from tests.test_task_containers import (  # noqa: F401  (fixtures)
    FakeDocker, STEP_WORKTREE, WORKTREE, clock, make_steward, notes, registry, stored, switch_on, view)

S, E, A = tc.State, tc.Event, tc.Action
STRONG, WEAK, NONE = tc.Ownership.STRONG, tc.Ownership.WEAK, tc.Ownership.NONE
CONFIG = tc.Config(enabled=True, stop_after_hours=24, remove_after_days=None)
REMOVING = tc.Config(enabled=True, stop_after_hours=24, remove_after_days=7)


@pytest.mark.parametrize("state, event, age_hours, config, action, to", [
    # a running task's container is registered when first seen
    (None, E.SEEN, 0, CONFIG, A.REGISTER, S.RUNNING),
    (S.RUNNING, E.SEEN, 0, CONFIG, A.NOTHING, None),
    (S.PAUSED, E.SEEN, 0, CONFIG, A.NOTHING, None),
    # stop pauses; a stop that was not confirmed is retried; stopping a paused one changes nothing
    (None, E.STOP, 0, CONFIG, A.PAUSE, S.PAUSED),
    (S.RUNNING, E.STOP, 0, CONFIG, A.PAUSE, S.PAUSED),
    (S.PAUSING, E.STOP, 0, CONFIG, A.PAUSE, S.PAUSED),
    (S.PAUSING, E.TICK, 0, CONFIG, A.PAUSE, S.PAUSED),
    (S.PAUSED, E.STOP, 0, CONFIG, A.NOTHING, None),
    (S.STOPPED, E.STOP, 0, CONFIG, A.NOTHING, None),
    # restart unpauses; a stopped container is not brought back
    (S.PAUSED, E.RESTART, 0, CONFIG, A.UNPAUSE, S.RUNNING),
    (S.PAUSING, E.RESTART, 0, CONFIG, A.UNPAUSE, S.RUNNING),
    (S.RUNNING, E.RESTART, 0, CONFIG, A.NOTHING, None),
    (S.STOPPED, E.RESTART, 0, CONFIG, A.NOTHING, None),
    # one that stays paused is stopped after the grace period, not before
    (S.PAUSED, E.TICK, 23.9, CONFIG, A.NOTHING, None),
    (S.PAUSED, E.TICK, 24, CONFIG, A.STOP, S.STOPPED),
    (S.PAUSED, E.TICK, 5, tc.Config(enabled=True, stop_after_hours=4), A.STOP, S.STOPPED),
    (S.RUNNING, E.TICK, 1000, CONFIG, A.NOTHING, None),
    # a task that ended for good: stopped at once, from every live state
    (None, E.ENDED, 0, CONFIG, A.STOP, S.STOPPED),
    (S.RUNNING, E.ENDED, 0, CONFIG, A.STOP, S.STOPPED),
    (S.PAUSING, E.ENDED, 0, CONFIG, A.STOP, S.STOPPED),
    (S.PAUSED, E.ENDED, 0, CONFIG, A.STOP, S.STOPPED),
    (S.STOPPED, E.ENDED, 0, CONFIG, A.NOTHING, None),
    # a deleted task: stopped at once; removed only when the operator turned removal on
    (None, E.DELETED, 0, CONFIG, A.STOP, S.STOPPED),
    (S.RUNNING, E.DELETED, 0, CONFIG, A.STOP, S.STOPPED),
    (S.PAUSED, E.DELETED, 0, CONFIG, A.STOP, S.STOPPED),
    (S.STOPPED, E.DELETED, 0, CONFIG, A.NOTHING, None),
    (S.STOPPED, E.DELETED, 0, REMOVING, A.REMOVE, S.REMOVED),
    # removal is off by default, and after its own grace period when on
    (S.STOPPED, E.TICK, 24 * 365, CONFIG, A.NOTHING, None),
    (S.STOPPED, E.TICK, 24 * 7 - 1, REMOVING, A.NOTHING, None),
    (S.STOPPED, E.TICK, 24 * 7, REMOVING, A.REMOVE, S.REMOVED),
    (S.PAUSED, E.TICK, 24 * 30, REMOVING, A.STOP, S.STOPPED),  # a paused one is stopped first, never removed
    (S.REMOVED, E.TICK, 24 * 30, REMOVING, A.NOTHING, None),
    (S.REMOVED, E.DELETED, 0, REMOVING, A.NOTHING, None),
])
def test_transition_table(state, event, age_hours, config, action, to):
    step = tc.plan(state, STRONG, event, age_hours=age_hours, config=config)
    assert (step.action, step.to) == (action, to)


@pytest.mark.parametrize("ownership", [WEAK, NONE])
@pytest.mark.parametrize("state", [None, *tc.State])
@pytest.mark.parametrize("event", list(tc.Event))
def test_only_a_strongly_owned_container_is_ever_acted_on(ownership, state, event):
    assert tc.plan(state, ownership, event, age_hours=10 ** 6, config=REMOVING).action is A.NOTHING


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


def test_removal_is_off_unless_the_operator_sets_it(stored, notes, registry, clock, monkeypatch):
    switch_on(stored)
    docker = FakeDocker([view("mine")])
    steward = make_steward(docker, clock, monkeypatch, status="completed")
    asyncio.run(steward.handle(tc.Event.ENDED, "task-1"))
    clock.later(days=400)
    asyncio.run(steward.handle(tc.Event.TICK, "task-1"))
    assert docker.verbs() == ["ps", "stop", "ps"] and docker.containers["id-mine"].state == "exited"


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
    containers stopped, a task that is running again has them released, a deleted task's are stopped."""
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
    assert docker.containers["id-deleted-task"].state == "exited" and registry.states("deleted-task") == {}
    clock.later(hours=25)
    asyncio.run(steward.handle(tc.Event.TICK, None))
    assert registry.states("stopped-task") == {"id-stopped-task": "stopped"}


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
    assert docker.mutations() == []


def test_the_limit_hook_runs_once_per_new_container_and_is_off_by_default(stored, notes, registry, clock,
                                                                          monkeypatch):
    switch_on(stored)
    seen = []

    async def hook(container):
        seen.append(container.id)
        return "applied"

    docker = FakeDocker([view("a", directory="/work/task-worktrees/task-1")])
    states = {"task-1": "running"}
    steward = tc.Steward(runtime_root="/work", runner=docker, clock=clock)

    async def read_roots(task_id):
        return tc.roots_for(task_id, "/work"), states[task_id]

    async def active():
        return ["task-1"]

    monkeypatch.setattr(steward, "_roots", read_roots)
    monkeypatch.setattr(tc, "_active_task_ids", active)
    assert tc.limit_hook is None
    asyncio.run(steward.handle(tc.Event.SEEN, None))
    assert seen == [] and registry.rows[("task-1", "id-a")]["limit_outcome"] is None
    monkeypatch.setattr(tc, "limit_hook", hook)
    asyncio.run(registry.forget("task-1"))
    asyncio.run(steward.handle(tc.Event.SEEN, None))
    asyncio.run(steward.handle(tc.Event.SEEN, None))
    assert seen == ["id-a"] and registry.rows[("task-1", "id-a")]["limit_outcome"] == "applied"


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
