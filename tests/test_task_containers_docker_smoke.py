"""One real-Docker pass over pause, stop of a paused container and remove, with a throwaway ``sleep`` container.

Skipped without a reachable daemon or without the small image already present (it never pulls). The container
is created here, named after this process, and removed in ``finally``; nothing else on the daemon is touched."""
import asyncio
import os
import subprocess

import pytest

from looper.agents import task_containers as tc
from tests.test_task_containers import Clock, FakeRegistry, make_steward  # noqa: F401
from looper.db import activity as db_activity, system_settings, task_containers as db_registry

IMAGE = "alpine:3.20"


def _docker(*argv, timeout=20):
    return subprocess.run(["docker", *argv], capture_output=True, text=True, timeout=timeout)


def _available():
    try:
        return _docker("image", "inspect", IMAGE, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@pytest.mark.skipif(not _available(), reason=f"no reachable Docker daemon with {IMAGE} present")
def test_pause_then_stop_the_paused_container_then_remove(tmp_path, monkeypatch):
    name = f"looper-smoke-{os.getpid()}"
    tree = tmp_path / "task-worktrees" / "smoke-task"
    tree.mkdir(parents=True)
    labels = {"com.docker.compose.project": "smoke", "com.docker.compose.oneoff": "True",
              "com.docker.compose.project.working_dir": str(tree)}
    run = _docker("run", "-d", "--name", name, "--stop-timeout", "1",
                  *[a for k, v in labels.items() for a in ("--label", f"{k}={v}")], IMAGE, "sleep", "300")
    assert run.returncode == 0, run.stderr
    cid = run.stdout.strip()
    stored = {tc.ENABLED_KEY: "true", tc.REMOVE_AFTER_KEY: "1"}

    async def read(keys, **kwargs):
        return {k: stored[k] for k in keys if k in stored}

    async def note(**kwargs):
        return 1

    clock = Clock()
    registry = FakeRegistry(clock)
    monkeypatch.setattr(system_settings, "get_settings", read)
    monkeypatch.setattr(db_activity, "insert_activity", note)
    for method in ("list_for_task", "task_ids", "register", "set_limit_outcome", "forget"):
        monkeypatch.setattr(db_registry, method, getattr(registry, method))

    def state():
        return _docker("inspect", "-f", "{{.State.Status}}", cid).stdout.strip()

    try:
        steward = make_steward(tc.docker_runner, clock, monkeypatch, status="completed",
                               roots=tc.roots_for("smoke-task", tmp_path))
        asyncio.run(steward.handle(tc.Event.STOP, "smoke-task"))
        assert state() == "paused"
        clock.later(hours=25)
        asyncio.run(steward.handle(tc.Event.TICK, "smoke-task"))  # stop_after_hours: a paused container is stopped
        assert state() == "exited"
        clock.later(days=2)
        asyncio.run(steward.handle(tc.Event.TICK, "smoke-task"))  # remove_after_days
        assert _docker("inspect", cid).returncode != 0
    finally:
        _docker("rm", "-f", cid)
