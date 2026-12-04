"""A host-overload exit is recorded as a typed reason and the next start holds interrupted work back."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from looper.agents import control_plane, overload_recovery as recovery, serve


def test_the_exit_record_round_trips_once(tmp_path):
    recovery.write(tmp_path, "unconfirmed", now=lambda: 1000.0, load=lambda: 3.456)
    assert json.loads((tmp_path / recovery.FILE).read_text()) == {
        "kind": "unconfirmed", "at": 1000.0, "load_per_cpu": 3.46, "streams_paused_seconds": 0.0}
    record = recovery.read(tmp_path, now=lambda: 1100.0)
    assert record == recovery.ExitRecord("unconfirmed", 1000.0, 3.46, 0.0)
    assert not (tmp_path / recovery.FILE).exists()  # consumed
    assert recovery.read(tmp_path) is None


@pytest.mark.parametrize("content", ["not json", '{"kind": "unconfirmed"}', "[]"])
def test_an_unreadable_record_is_ignored_and_removed(tmp_path, content):
    (tmp_path / recovery.FILE).write_text(content)
    assert recovery.read(tmp_path) is None
    assert not (tmp_path / recovery.FILE).exists()


def test_a_stale_record_is_not_about_this_start(tmp_path):
    recovery.write(tmp_path, "unconfirmed", now=lambda: 1000.0, load=lambda: 2.0)
    assert recovery.read(tmp_path, now=lambda: 1000.0 + recovery.STALE_SECONDS + 1) is None


def test_the_wait_ends_when_the_load_falls_and_is_bounded():
    async def run():
        loads = iter([3.0, 2.0, 0.4])
        now = [0.0]

        async def sleep(seconds):
            now[0] += seconds

        waited, recovered = await recovery.wait_for_recovery(load=lambda: next(loads), sleep=sleep,
                                                             clock=lambda: now[0])
        assert (waited, recovered) == (2 * recovery.CHECK_INTERVAL_SECONDS, True)
        now[0] = 0.0
        waited, recovered = await recovery.wait_for_recovery(load=lambda: 5.0, sleep=sleep, clock=lambda: now[0])
        assert not recovered and recovery.MAX_DELAY_SECONDS <= waited < recovery.MAX_DELAY_SECONDS + 16
        waited, recovered = await recovery.wait_for_recovery(load=lambda: 0.1, sleep=sleep, clock=lambda: now[0])
        assert (waited, recovered) == (0.0, True)  # a recovered host is not delayed
    asyncio.run(run())


def test_the_note_names_the_delayed_steps():
    note = recovery.delay_note(["build", "test"], 45.0, True)
    assert "host was overloaded and has recovered" in note and "delayed by 45 s: build, test" in note
    assert "resumed at once" in recovery.delay_note(["build"], 0.0, True)
    assert "still overloaded" in recovery.delay_note([], 600.0, False)


@pytest.mark.parametrize("kind, recorded", [(control_plane.LossKind.UNCONFIRMED, True),
                                            (control_plane.LossKind.PROVEN, True), (None, False)])
def test_every_lock_loss_leaves_a_typed_exit_record(monkeypatch, tmp_path, kind, recorded):
    from looper.agents import proc_tree
    from looper.db import connection

    async def run():
        monkeypatch.setattr(proc_tree, "_spawns_fenced", False)
        monkeypatch.setattr(connection, "fence", lambda: None)
        monkeypatch.setattr(proc_tree, "end_owned", AsyncMock())
        fence = serve.Fence(exit_now=lambda code: None, runtime_root=tmp_path,
                            lease=SimpleNamespace(loss_kind=kind))
        fence.lost("lost")
        await fence._ending
        fence._backstop.cancel()
    asyncio.run(run())
    assert (tmp_path / recovery.FILE).exists() is recorded
    if recorded:
        assert json.loads((tmp_path / recovery.FILE).read_text())["kind"] == kind.value


def test_interrupted_tasks_resume_after_the_wait_and_each_is_told_what_was_delayed(monkeypatch):
    from looper.db import activity, plans

    async def run():
        order = []
        # Stored step rows (``db.tasks.step_row``): ``step_key`` and ``step_index``.
        steps = {"t1": [{"step_key": "build", "step_index": 0, "status": "dispatched"},
                        {"step_key": "doc", "step_index": 1, "status": "pending"}],
                 "t2": [{"step_key": "", "step_index": 3, "status": "dispatched"}]}
        monkeypatch.setattr(plans, "load", AsyncMock(side_effect=lambda task_id: {"steps": steps[task_id]}))
        notes = []

        async def insert(**kwargs):
            order.append("note")
            notes.append(kwargs)

        monkeypatch.setattr(activity, "insert_activity", insert)

        async def wait():
            order.append("wait")
            return 30.0, True

        async def resume_tasks(ids):
            order.append("resume")

        router = SimpleNamespace(resume_tasks=resume_tasks, start_tasks=AsyncMock())
        await serve.carry_on_after_overload(router, serve.LeftRunning(["t1"], ["t2"]), wait=wait)
        assert order == ["wait", "resume", "note", "note"]
        assert {n["task_id"]: n["summary"] for n in notes} == {
            "t1": recovery.delay_note(["build"], 30.0, True), "t2": recovery.delay_note(["3"], 30.0, True)}
        assert all(n["category"] is activity.ActivityCategory.MESSAGE for n in notes)
    asyncio.run(run())


def test_carry_on_with_an_overload_record_resumes_in_the_background_after_the_wait(monkeypatch):
    async def run():
        order, release = [], asyncio.Event()

        async def wait():
            order.append("wait")
            await release.wait()
            return 0.0, True

        monkeypatch.setattr(recovery, "wait_for_recovery", wait)
        monkeypatch.setattr(serve, "_interrupted_steps", AsyncMock(return_value={}))

        async def resume_tasks(ids):
            order.append("resume")

        router = SimpleNamespace(resume_tasks=resume_tasks, start_tasks=AsyncMock())
        background: list[asyncio.Task] = []
        await serve.carry_on_tasks(router, serve.LeftRunning(["t1"], []), after_overload=background)
        await asyncio.sleep(0)
        assert order == ["wait"] and len(background) == 1  # startup was not held back
        release.set()
        await background[0]
        assert order == ["wait", "resume"]
        await serve.carry_on_tasks(router, serve.LeftRunning(["t1"], []))
        assert order == ["wait", "resume", "resume"]  # no record: at once
    asyncio.run(run())
