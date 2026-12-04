"""A stopped task's own containers are paused and a restart unpauses them (``looper.agents.task_containers``).

Docker is a stand-in everywhere: no test reaches a real daemon or a real container.
"""

import asyncio
import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import api_v1, proc_tree, task_containers as tc
from looper.agents.action_levels import ActionLevel
from looper.agents.ops.clients import ClientOps
from looper.db import activity as db_activity, system_settings
from tests.test_api_v1_auth import CLIENT_TOKEN, _bearer, _send, _serving, clients  # noqa: F401
from tests.test_operator_auth import TOKEN

WORKTREE = "/work/task-worktrees/task-1"


def view(name="c1", *, state="running", directory=WORKTREE, oneoff=True, cid=None):
    return tc.ContainerView(id=cid or "id-" + name, name=name, state=state, project="p", working_dir=directory,
                            oneoff=oneoff)


class FakeDocker:
    """A stand-in Docker client: ``ps`` lists ``containers``, ``pause`` and ``unpause`` change their state."""

    def __init__(self, containers=(), *, down=False, fail_pause=(), fail_unpause=(), raise_unpause=()):
        self.containers = {c.id: c for c in containers}
        self.calls = []
        self.down = down
        self.fail_pause = set(fail_pause)
        self.fail_unpause = set(fail_unpause)
        self.raise_unpause = set(raise_unpause)

    async def __call__(self, argv):
        self.calls.append(list(argv))
        if self.down:
            raise tc.DockerUnavailable("no daemon")
        verb = argv[0]
        if verb == "ps":
            lines = ["\t".join((c.id, c.name, c.state, c.project, c.working_dir, "True" if c.oneoff else "False"))
                     for c in self.containers.values()]
            return tc.RunResult(0, "\n".join(lines))
        target = self.containers[argv[1]]
        if verb == "pause":
            if target.id in self.fail_pause:
                return tc.RunResult(1)
            self.containers[target.id] = tc.ContainerView(**{**target.__dict__, "state": "paused"})
        elif verb == "unpause":
            if target.id in self.raise_unpause:
                raise tc.DockerUnavailable("the daemon went away")
            if target.id in self.fail_unpause:
                return tc.RunResult(1)
            self.containers[target.id] = tc.ContainerView(**{**target.__dict__, "state": "running"})
        return tc.RunResult(0)

    def verbs(self):
        return [call[0] for call in self.calls]


@pytest.fixture
def stored(monkeypatch):
    rows = {}

    async def read(keys, **kwargs):
        return {key: rows[key] for key in keys if key in rows}

    async def write(values, **kwargs):
        for key, value in values.items():
            if value is None:
                rows.pop(key, None)
            else:
                rows[key] = value

    monkeypatch.setattr(system_settings, "get_settings", read)
    monkeypatch.setattr(system_settings, "put_settings", write)
    return rows


@pytest.fixture
def notes(monkeypatch):
    written = []

    async def insert(**kwargs):
        written.append(kwargs)
        return len(written)

    monkeypatch.setattr(db_activity, "insert_activity", insert)
    return written


@pytest.mark.parametrize("name, kwargs, worktree, work_dir, expected", [
    ("oneoff in the worktree", {}, WORKTREE, None, tc.Ownership.STRONG),
    ("oneoff below the worktree", {"directory": WORKTREE + "/sub/dir"}, WORKTREE, None, tc.Ownership.STRONG),
    ("long-lived stack in the worktree", {"oneoff": False}, WORKTREE, None, tc.Ownership.WEAK),
    ("task-1 is not task-12", {"directory": "/work/task-worktrees/task-12"}, WORKTREE, None, tc.Ownership.NONE),
    ("a sibling prefix is not inside", {"directory": WORKTREE + "-other"}, WORKTREE, None, tc.Ownership.NONE),
    ("elsewhere", {"directory": "/home/me/project"}, WORKTREE, None, tc.Ownership.NONE),
    ("no worktree: oneoff in the work dir is weak", {"directory": "/home/me/project"}, None, "/home/me/project",
     tc.Ownership.WEAK),
    ("no worktree: long-lived in the work dir is weak", {"directory": "/home/me/project", "oneoff": False}, None,
     "/home/me/project", tc.Ownership.WEAK),
    ("no worktree and no work dir", {}, None, None, tc.Ownership.NONE),
    ("a root work dir attributes nothing", {"directory": "/home/me"}, None, "/", tc.Ownership.NONE),
    ("no recorded directory", {"directory": ""}, WORKTREE, "/home/me/project", tc.Ownership.NONE),
])
def test_ownership(name, kwargs, worktree, work_dir, expected):
    assert tc.owner_of(view(**kwargs), worktree_path=worktree, work_dir=work_dir) is expected, name


def test_ownership_follows_symlinks(tmp_path):
    real = tmp_path / "real-worktree"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    assert tc.owner_of(view(directory=str(link)), worktree_path=str(real), work_dir=None) is tc.Ownership.STRONG
    assert tc.owner_of(view(directory=str(real)), worktree_path=str(link), work_dir=None) is tc.Ownership.STRONG


def test_stop_pauses_only_strongly_owned_running_containers_and_lists_the_weak(stored):
    docker = FakeDocker([
        view("mine"), view("mine-exited", state="exited"), view("mine-paused", state="paused"),
        view("stack", oneoff=False), view("other", directory="/work/task-worktrees/task-12"),
    ])
    report = asyncio.run(tc.pause_task_containers("task-1", worktree_path=WORKTREE, work_dir=None, runner=docker))
    assert report.outcome is tc.PauseOutcome.PAUSED
    assert [v.name for v in report.paused] == ["mine"]
    assert [v.name for v in report.weak] == ["stack"]
    assert [c for c in docker.calls if c[0] == "pause"] == [["pause", "id-mine"]]
    assert json.loads(stored[tc.PAUSED_KEY_PREFIX + "task-1"]) == ["id-mine"]
    assert docker.containers["id-stack"].state == "running"


def test_weak_containers_are_never_touched(stored):
    docker = FakeDocker([view("a", directory="/home/me/project"), view("b", directory="/home/me/project/x",
                                                                      oneoff=False)])
    report = asyncio.run(tc.pause_task_containers("task-1", worktree_path=None, work_dir="/home/me/project",
                                                  runner=docker))
    assert report.outcome is tc.PauseOutcome.SKIPPED_WEAK and len(report.weak) == 2 and not report.paused
    assert "pause" not in docker.verbs() and stored == {}


@pytest.mark.parametrize("docker", [
    FakeDocker(down=True),
    FakeDocker([view()]),  # replaced below: a listing that exits non-zero
])
def test_unreadable_docker_is_unavailable_not_a_guess(stored, docker):
    if not docker.down:
        async def broken(argv):
            docker.calls.append(list(argv))
            return tc.RunResult(1)
        runner = broken
    else:
        runner = docker
    report = asyncio.run(tc.pause_task_containers("task-1", worktree_path=WORKTREE, work_dir=None, runner=runner))
    assert report.outcome is tc.PauseOutcome.UNAVAILABLE
    assert not report.paused and not report.weak and stored == {}
    assert "pause" not in docker.verbs()


def test_a_failed_pause_is_reported_and_not_remembered(stored):
    docker = FakeDocker([view("a"), view("b")], fail_pause={"id-a"})
    report = asyncio.run(tc.pause_task_containers("task-1", worktree_path=WORKTREE, work_dir=None, runner=docker))
    assert report.outcome is tc.PauseOutcome.FAILED
    assert [v.name for v in report.failed] == ["a"] and [v.name for v in report.paused] == ["b"]
    assert json.loads(stored[tc.PAUSED_KEY_PREFIX + "task-1"]) == ["id-b"]


def test_restart_unpauses_exactly_the_containers_the_stop_paused(stored):
    docker = FakeDocker([view("mine"), view("someone-else", state="paused", directory="/elsewhere")])
    asyncio.run(tc.pause_task_containers("task-1", worktree_path=WORKTREE, work_dir=None, runner=docker))
    docker.containers["id-someone-else"] = view("someone-else", state="paused", directory="/elsewhere")
    resumed = asyncio.run(tc.unpause_task_containers("task-1", runner=docker)).resumed
    assert [v.name for v in resumed] == ["mine"]
    assert [c for c in docker.calls if c[0] == "unpause"] == [["unpause", "id-mine"]]
    assert docker.containers["id-someone-else"].state == "paused"
    assert stored == {}  # the record is gone: a second restart does nothing
    docker.calls.clear()
    assert asyncio.run(tc.unpause_task_containers("task-1", runner=docker)).resumed == ()
    assert docker.calls == []


def test_restart_ignores_a_container_that_is_gone_or_no_longer_paused(stored):
    docker = FakeDocker([view("a"), view("b")])
    asyncio.run(tc.pause_task_containers("task-1", worktree_path=WORKTREE, work_dir=None, runner=docker))
    del docker.containers["id-a"]
    docker.containers["id-b"] = view("b", state="running")
    assert asyncio.run(tc.unpause_task_containers("task-1", runner=docker)).resumed == ()
    assert "unpause" not in docker.verbs()


def test_a_second_stop_merges_with_the_ids_an_earlier_stop_paused(stored):
    key = tc.PAUSED_KEY_PREFIX + "task-1"
    docker = FakeDocker([view("a")])
    asyncio.run(tc.pause_task_containers("task-1", worktree_path=WORKTREE, work_dir=None, runner=docker))
    docker.down = True  # the restart could not read Docker: the record stays
    asyncio.run(tc.unpause_task_containers("task-1", runner=docker))
    docker.down = False
    docker.containers["id-b"] = view("b")
    asyncio.run(tc.pause_task_containers("task-1", worktree_path=WORKTREE, work_dir=None, runner=docker))
    assert json.loads(stored[key]) == ["id-a", "id-b"]
    assert sorted(v.name for v in asyncio.run(tc.unpause_task_containers("task-1", runner=docker)).resumed) == [
        "a", "b"]
    assert stored == {}


@pytest.mark.parametrize("kwargs", [{"fail_unpause": {"id-a"}}, {"raise_unpause": {"id-a"}}])
def test_a_container_that_fails_to_unpause_stays_in_the_record_and_is_retried(stored, notes, kwargs):
    key = tc.PAUSED_KEY_PREFIX + "task-1"
    stored[tc.ENABLED_KEY] = "true"
    docker = FakeDocker([view("a"), view("b")], **kwargs)
    asyncio.run(tc.on_stop("task-1", worktree_path=WORKTREE, work_dir=None, runner=docker))
    resumed = asyncio.run(tc.on_restart("task-1", runner=docker))
    assert [v.name for v in resumed] == ["b"]
    assert json.loads(stored[key]) == ["id-a"]  # only the one that failed stays
    assert docker.containers["id-a"].state == "paused"
    assert "Could not resume 1" in notes[-1]["summary"] and "a" in notes[-1]["summary"]
    docker.fail_unpause.clear()
    docker.raise_unpause.clear()
    assert [v.name for v in asyncio.run(tc.on_restart("task-1", runner=docker))] == ["a"]
    assert stored.get(key) is None


def test_with_the_switch_on_an_unreadable_docker_leaves_a_note(stored, notes):
    stored[tc.ENABLED_KEY] = "true"
    asyncio.run(tc.on_stop("task-1", worktree_path=WORKTREE, work_dir=None, runner=FakeDocker(down=True)))
    assert len(notes) == 1 and "no container was paused" in notes[0]["summary"]


def test_restart_keeps_the_record_when_docker_is_unreadable(stored):
    docker = FakeDocker([view("a")])
    asyncio.run(tc.pause_task_containers("task-1", worktree_path=WORKTREE, work_dir=None, runner=docker))
    docker.down = True
    assert asyncio.run(tc.unpause_task_containers("task-1", runner=docker)).resumed == ()
    assert tc.PAUSED_KEY_PREFIX + "task-1" in stored
    docker.down = False
    assert [v.name for v in asyncio.run(tc.unpause_task_containers("task-1", runner=docker)).resumed] == ["a"]


def test_with_the_switch_off_a_stop_makes_no_docker_call(stored, notes):
    docker = FakeDocker([view()])
    assert asyncio.run(tc.on_stop("task-1", worktree_path=WORKTREE, work_dir=None, runner=docker)) is None
    assert docker.calls == [] and stored == {} and notes == []


def test_with_the_switch_on_a_stop_pauses_and_tells_the_operator(stored, notes):
    stored[tc.ENABLED_KEY] = "true"
    docker = FakeDocker([view("mine"), view("stack", oneoff=False)])
    asyncio.run(tc.on_stop("task-1", worktree_path=WORKTREE, work_dir=None, runner=docker))
    assert [c[0] for c in docker.calls if c[0] != "ps"] == ["pause"]
    assert [n["task_id"] for n in notes] == ["task-1", "task-1"]
    assert "Paused 1" in notes[0]["summary"] and "mine" in notes[0]["summary"]
    assert "stack" in notes[1]["summary"] and "operator" in notes[1]["summary"]
    asyncio.run(tc.on_restart("task-1", runner=docker))
    assert "Resumed 1" in notes[-1]["summary"]


def test_a_restart_with_nothing_remembered_makes_no_docker_call(stored, notes):
    docker = FakeDocker([view()])
    assert asyncio.run(tc.on_restart("task-1", runner=docker)) == ()
    assert docker.calls == [] and notes == []


def test_the_switch_is_default_off_validated_and_fails_closed(stored, monkeypatch):
    assert asyncio.run(tc.enabled()) is False
    assert asyncio.run(tc.update({"enabled": True})) is True
    assert stored == {tc.ENABLED_KEY: "true"}
    assert asyncio.run(tc.update({"enabled": None})) is False and stored == {}
    for bad in ({}, {"enabled": "true"}, {"enabled": 1}, {"enabled": True, "x": 1}):
        with pytest.raises(ValueError):
            asyncio.run(tc.update(bad))
    assert stored == {}
    stored[tc.ENABLED_KEY] = "yes"
    assert asyncio.run(tc.enabled()) is False
    monkeypatch.setattr(system_settings, "get_settings", AsyncMock(side_effect=RuntimeError("down")))
    assert asyncio.run(tc.enabled()) is False


@pytest.mark.parametrize("action", ["get", "update"])
@pytest.mark.usefixtures("clients")
def test_agent_token_cannot_reach_the_switch(tmp_path, monkeypatch, stored, action):
    operation = api_v1.find("POST", f"/api/v1/task_container_guard/{action}")
    assert operation is not None and operation.operator_only and operation.tool is None
    assert operation.level is ActionLevel.INSIDE and operation.confirms is (action == "update")
    assert len(operation.summary) <= 120 and operation.description.startswith(operation.summary)
    run = AsyncMock()
    monkeypatch.setattr(api_v1.domain_for(operation), "run", run)

    async def check():
        async with _serving(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            status, _, answer = await _send(server, f"POST {operation.path}", _bearer(CLIENT_TOKEN),
                                           json.dumps({"enabled": True} if action == "update" else {}))
            assert status == 403 and answer["error"]["code"] == "forbidden"
            run.assert_not_awaited()
            assert stored == {}
    asyncio.run(check())


def test_operator_readback_update_and_audit_row(tmp_path, monkeypatch, stored):
    from looper.db import manager_actions
    record = AsyncMock(return_value=1)
    monkeypatch.setattr(manager_actions, "record", record)

    async def check():
        async with _serving(tmp_path) as server:
            server._client_ops = ClientOps(SimpleNamespace())
            for action, body, expected in (
                ("get", {}, {"enabled": False}), ("update", {"enabled": True}, {"enabled": True}),
                ("get", {}, {"enabled": True}), ("update", {"enabled": None}, {"enabled": False}),
            ):
                status, _, answer = await _send(server, f"POST /api/v1/task_container_guard/{action}",
                                               _bearer(TOKEN), json.dumps(body))
                assert status == 200 and answer["result"] == expected, answer
            status, _, answer = await _send(server, "POST /api/v1/task_container_guard/update", _bearer(TOKEN),
                                           json.dumps({"enabled": "yes"}))
            assert status in (400, 422) and stored == {}
    asyncio.run(check())
    assert record.await_count >= 2  # each operator write leaves an audit row


# --- end() and a container that lives outside the agent's process tree --------------------------------------------

# Every stand-in blocks on a pipe whose write end the test holds (``LIFELINE``): when the test process ends, for
# whatever reason, they read EOF and exit, so nothing outlives a failed run. The test also kills and checks them.
_CONTAINER = """\
import os
with open('container.started', 'w') as out:
    out.write(str(os.getpid()))
if os.environ.get('CONTAINER_FAILS'):
    raise SystemExit(1)
os.replace('container.started', 'container.pid')
os.read(int(os.environ['LIFELINE']), 1)
"""

_CLIENT = """\
import os, signal, subprocess, sys, time
lifeline = int(os.environ['LIFELINE'])
deadline = time.monotonic() + float(os.environ['READY_DEADLINE_SEC'])
# The "container": in a session of its own and reparented to init, as a container in Docker's own machine is
# for the host's process table. A launcher starts it and exits at once, so it is not a descendant of the client.
subprocess.run([sys.executable, '-c', 'import os,subprocess,sys\\n'
                'subprocess.Popen([sys.executable, "container.py"], stdin=subprocess.DEVNULL,'
                ' stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,'
                ' pass_fds=(int(os.environ["LIFELINE"]),))'], check=True, pass_fds=(lifeline,))
def stop(*_):
    # `compose run` stops its container on SIGTERM; that takes longer than the grace period.
    time.sleep(5)
    os.kill(int(open('container.pid').read()), signal.SIGKILL)
    sys.exit(0)
signal.signal(signal.SIGTERM, stop)
while not os.path.exists('container.pid'):
    if time.monotonic() > deadline:
        sys.exit(3)
    time.sleep(0.01)
open('ready', 'w').write('1')
os.read(lifeline, 1)
"""


def _alive(pid):
    state = subprocess.run(["ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")


@contextlib.asynccontextmanager
async def _stand_ins(tmp_path, *, seen=None, container_fails=False, ready_deadline=5.0):
    """Start the stand-in client (and, through it, the container); reap both however the body ends.

    Yields ``(client, container_pid_or_None)`` once the client is ready. Raises ``AssertionError`` when it never
    gets ready, after killing and waiting for everything it started."""
    script = tmp_path / "client.py"
    script.write_text(_CLIENT, encoding="utf-8")
    (tmp_path / "container.py").write_text(_CONTAINER, encoding="utf-8")
    read_end, write_end = os.pipe()
    env = {**os.environ, "LIFELINE": str(read_end), "READY_DEADLINE_SEC": str(ready_deadline)}
    if container_fails:
        env["CONTAINER_FAILS"] = "1"
    process = None
    try:
        process = await asyncio.create_subprocess_exec(
            sys.executable, str(script), cwd=tmp_path, env=env, stdin=asyncio.subprocess.DEVNULL,
            start_new_session=True, pass_fds=(read_end,))
        if seen is not None:
            seen["client"] = process.pid
        deadline = time.monotonic() + ready_deadline + 2
        while not (tmp_path / "ready").exists():
            if process.returncode is not None or time.monotonic() > deadline:
                raise AssertionError("the stand-in client did not become ready")
            await asyncio.sleep(0.01)
        yield process, int((tmp_path / "container.pid").read_text())
    finally:
        if process is not None:
            if process.returncode is None:
                process.kill()
            await process.wait()
        for name in ("container.pid", "container.started"):
            if (tmp_path / name).exists():
                try:
                    os.kill(int((tmp_path / name).read_text()), signal.SIGKILL)
                except (ProcessLookupError, ValueError):
                    pass
        os.close(write_end)
        os.close(read_end)


def test_a_failing_stand_in_container_leaves_no_process_behind(tmp_path):
    seen = {}

    async def run():
        with pytest.raises(AssertionError, match="did not become ready"):
            async with _stand_ins(tmp_path, seen=seen, container_fails=True, ready_deadline=0.5):
                raise AssertionError("not reached: the client must not become ready")
    asyncio.run(run())
    container = int((tmp_path / "container.started").read_text())
    assert not _alive(container) and not _alive(seen["client"])


def test_a_failing_body_still_reaps_the_client_and_the_container(tmp_path):
    seen = {}

    async def run():
        with pytest.raises(RuntimeError, match="boom"):
            async with _stand_ins(tmp_path, seen=seen) as (client, container):
                seen["container"] = container
                assert _alive(client.pid) and _alive(container)
                raise RuntimeError("boom")
    asyncio.run(run())
    assert not _alive(seen["client"]) and not _alive(seen["container"])


def test_end_does_not_reach_a_container_outside_the_process_tree_when_the_client_stops_it_slowly(
        tmp_path, monkeypatch):
    """The design's premise: the client is killed after ``TERM_GRACE_SEC`` before it stops its container."""
    monkeypatch.setattr(proc_tree, "TERM_GRACE_SEC", 0.5)
    monkeypatch.setattr(proc_tree, "_spawns_fenced", False)
    monkeypatch.setattr(proc_tree, "_spawning", set())
    monkeypatch.setattr(proc_tree, "_owned", set())
    seen = {}

    async def run():
        async with _stand_ins(tmp_path, seen=seen) as (process, container):
            seen["container"] = container
            began = time.monotonic()
            await proc_tree.end(process, label="client")
            assert time.monotonic() - began >= proc_tree.TERM_GRACE_SEC
            assert process.returncode == -signal.SIGKILL  # the client did not finish stopping the container
            await asyncio.sleep(0.2)
            assert _alive(container)  # the container still runs
    asyncio.run(run())
    assert not _alive(seen["client"]) and not _alive(seen["container"])  # the helper reaped both
