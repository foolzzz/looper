"""A task's own containers: ownership, the registry and the steward that acts on it (``looper.agents.task_containers``).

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
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import api_v1, proc_tree, task_containers as tc
from looper.agents.action_levels import ActionLevel
from looper.agents.ops.clients import ClientOps
from looper.db import activity as db_activity, system_settings, task_containers as db_registry
from tests.test_api_v1_auth import CLIENT_TOKEN, _bearer, _send, _serving, clients  # noqa: F401
from tests.test_operator_auth import TOKEN

RUNTIME = "/work"
WORKTREE = "/work/task-worktrees/task-1"
STEP_WORKTREE = "/work/worktrees/task-1/build-3"
ROOTS = tc.roots_for("task-1", RUNTIME, worktree_path=WORKTREE)
DEFAULTS = {"enabled": False, "stop_after_hours": 24, "remove_after_days": 7}


def view(name="c1", *, state="running", directory=WORKTREE, oneoff=True, cid=None):
    return tc.ContainerView(id=cid or "id-" + name, name=name, state=state, project="p", working_dir=directory,
                            oneoff=oneoff)


class FakeDocker:
    """A stand-in Docker client: ``ps`` lists ``containers``; pause, unpause, stop and rm change them."""

    def __init__(self, containers=(), *, down=False, fail=(), raise_on=(), delay=0.0, slow=None, hang=(),
                 mem_total=str(16 * 1024 ** 3), info_fail=False, update_fail=(), limits=None,
                 mem_usage=None, stats_fail=(), stats_raise=()):
        self.containers = {c.id: c for c in containers}
        self.calls = []
        self.down = down
        self.fail = set(fail)  # (verb, id): the verb exits non-zero for that container
        self.raise_on = set(raise_on)  # (verb, id): the daemon goes away during that call
        self.delay = delay
        self.slow = dict(slow or {})  # verb: seconds that verb takes (the daemon still acts when the call ends)
        self.hang = set(hang)  # (verb, id): the client never answers; it must be cancelled
        self.cancelled = []  # argv of the calls that were cancelled (a real client would have been killed)
        self.mem_total = mem_total  # what `docker info --format {{.MemTotal}}` prints; None/"" means unreadable
        self.info_fail = info_fail  # `docker info` exits non-zero
        self.update_fail = set(update_fail)  # container ids whose `docker update` exits non-zero
        self.memory_limits = dict(limits or {})  # container id -> bytes, as `docker inspect` would report
        self.mem_usage = dict(mem_usage or {})  # container id -> used bytes, as `docker stats` would report
        self.stats_fail = set(stats_fail)  # container ids whose `docker stats` exits non-zero
        self.stats_raise = set(stats_raise)  # container ids whose `docker stats` loses the daemon

    async def __call__(self, argv):
        self.calls.append(list(argv))
        if self.delay:
            await asyncio.sleep(self.delay)
        if (argv[0], argv[-1]) in self.hang:
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                self.cancelled.append(list(argv))
                raise
        if self.slow.get(argv[0]):
            await asyncio.sleep(self.slow[argv[0]])
        if self.down:
            raise tc.DockerUnavailable("no daemon")
        verb = argv[0]
        if verb == "info":
            if self.info_fail:
                return tc.RunResult(1)
            return tc.RunResult(0, "" if self.mem_total is None else str(self.mem_total))
        if verb == "inspect":
            ids = argv[1:argv.index("--format")]
            return tc.RunResult(0, "\n".join(str(self.memory_limits.get(cid, 0)) for cid in ids))
        if verb == "stats":
            cid = argv[-1]
            if cid in self.stats_raise:
                raise tc.DockerUnavailable("the daemon went away")
            if cid in self.stats_fail:
                return tc.RunResult(1)
            # A live container always uses some memory; 1 MiB is the stand-in's low-usage default.
            return tc.RunResult(0, f"{self.mem_usage.get(cid, 1024 ** 2)} / {self.mem_total}\n")
        if verb == "update":
            cid = argv[-1]
            if cid in self.update_fail:
                return tc.RunResult(1)
            cap = int(argv[argv.index("--memory") + 1])
            self.memory_limits[cid] = cap
            return tc.RunResult(0)
        if verb == "ps":
            lines = ["\t".join((c.id, c.name, c.state, c.project, c.working_dir, "True" if c.oneoff else "False"))
                     for c in self.containers.values()]
            return tc.RunResult(0, "\n".join(lines))
        target = self.containers[argv[-1]]
        if (verb, target.id) in self.raise_on:
            raise tc.DockerUnavailable("the daemon went away")
        if (verb, target.id) in self.fail:
            return tc.RunResult(1)
        if verb == "rm":
            del self.containers[target.id]
            return tc.RunResult(0)
        state = {"pause": "paused", "unpause": "running", "stop": "exited"}[verb]
        self.containers[target.id] = tc.ContainerView(**{**target.__dict__, "state": state})
        return tc.RunResult(0)

    def verbs(self):
        return [call[0] for call in self.calls]

    def mutations(self):
        return [call for call in self.calls if call[0] != "ps"]


class FakeRegistry:
    """An in-memory ``task_containers`` table with the table's grace-clock rules, installed over the DB module."""

    def __init__(self, clock):
        self.rows = {}
        self.clock = clock

    async def list_for_task(self, task_id, *, pool=None):
        return [dict(r) for (t, _), r in sorted(self.rows.items()) if t == task_id]

    async def task_ids(self, *, pool=None):
        return sorted({t for (t, _), r in self.rows.items() if r["state"] != "removed"})

    async def register(self, task_id, container_id, *, ownership, state, pool=None):
        now = self.clock()
        old = self.rows.get((task_id, container_id))
        paused = state in ("pausing", "paused")
        stopped = state in ("stopped", "removed")
        was_paused = old is not None and old["state"] in ("pausing", "paused")
        was_stopped = old is not None and old["state"] in ("stopped", "removed")
        self.rows[(task_id, container_id)] = {
            "task_id": task_id, "container_id": container_id, "ownership": ownership, "state": state,
            "paused_at": None if state == "running" else ((old["paused_at"] if was_paused else now) if paused
                                                          else (old or {}).get("paused_at")),
            "stopped_at": ((old["stopped_at"] if was_stopped else now) if stopped else None),
            "limit_outcome": (old or {}).get("limit_outcome"),
            "limit_detail": (old or {}).get("limit_detail")}

    async def set_limit_outcome(self, task_id, container_id, outcome, *, detail=None, pool=None):
        row = self.rows[(task_id, container_id)]
        row["limit_outcome"] = outcome
        row["limit_detail"] = detail

    async def forget(self, task_id, container_ids=None, *, pool=None):
        for key in [k for k in self.rows if k[0] == task_id and (container_ids is None or k[1] in container_ids)]:
            del self.rows[key]

    def states(self, task_id="task-1"):
        return {c: r["state"] for (t, c), r in sorted(self.rows.items()) if t == task_id}


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def later(self, **delta):
        self.now += timedelta(**delta)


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


@pytest.fixture(autouse=True)
def no_project_override(monkeypatch):
    """The non-DB tests have no projects table: every task inherits the computed default cap."""

    async def get_task_project(task_id, *, pool=None):
        return None

    monkeypatch.setattr(tc.db_projects, "get_task_project", get_task_project)
    return get_task_project


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def registry(monkeypatch, clock):
    fake = FakeRegistry(clock)
    for name in ("list_for_task", "task_ids", "register", "set_limit_outcome", "forget"):
        monkeypatch.setattr(db_registry, name, getattr(fake, name))
    return fake


def make_steward(docker, clock, monkeypatch, *, status="stopped", roots=ROOTS):
    """A steward over ``docker`` whose task is in ``status`` (None: the task row is gone) with ``roots``."""
    steward = tc.Steward(runtime_root=RUNTIME, runner=docker, clock=clock)

    async def read_roots(task_id):
        return roots, status

    monkeypatch.setattr(steward, "_roots", read_roots)
    return steward


def switch_on(stored, **extra):
    stored[tc.ENABLED_KEY] = "true"
    for key, value in extra.items():
        stored[{"stop_after_hours": tc.STOP_AFTER_KEY, "remove_after_days": tc.REMOVE_AFTER_KEY}[key]] = str(value)


@pytest.mark.parametrize("name, kwargs, worktree, work_dir, expected", [
    ("oneoff in the worktree", {}, WORKTREE, None, tc.Ownership.STRONG),
    ("oneoff below the worktree", {"directory": WORKTREE + "/sub/dir"}, WORKTREE, None, tc.Ownership.STRONG),
    ("oneoff in a step worktree", {"directory": STEP_WORKTREE}, WORKTREE, None, tc.Ownership.STRONG),
    ("oneoff below a step worktree", {"directory": STEP_WORKTREE + "/pkg"}, WORKTREE, None, tc.Ownership.STRONG),
    ("another task's step worktree", {"directory": "/work/worktrees/task-12/x"}, WORKTREE, None, tc.Ownership.NONE),
    ("long-lived stack in the worktree", {"oneoff": False}, WORKTREE, None, tc.Ownership.WEAK),
    ("long-lived stack in a step worktree", {"directory": STEP_WORKTREE, "oneoff": False}, WORKTREE, None,
     tc.Ownership.WEAK),
    ("task-1 is not task-12", {"directory": "/work/task-worktrees/task-12"}, WORKTREE, None, tc.Ownership.NONE),
    ("a sibling prefix is not inside", {"directory": WORKTREE + "-other"}, WORKTREE, None, tc.Ownership.NONE),
    ("elsewhere", {"directory": "/home/me/project"}, WORKTREE, None, tc.Ownership.NONE),
    ("no worktree: oneoff in the work dir is weak", {"directory": "/home/me/project"}, None, "/home/me/project",
     tc.Ownership.WEAK),
    ("no worktree: long-lived in the work dir is weak", {"directory": "/home/me/project", "oneoff": False}, None,
     "/home/me/project", tc.Ownership.WEAK),
    ("no recorded worktree: the task's own directory under the runtime root still counts", {}, None, None,
     tc.Ownership.STRONG),
    ("no worktree and no work dir", {"directory": "/home/me/project"}, None, None, tc.Ownership.NONE),
    ("a root work dir attributes nothing", {"directory": "/home/me"}, None, "/", tc.Ownership.NONE),
    ("no recorded directory", {"directory": ""}, WORKTREE, "/home/me/project", tc.Ownership.NONE),
])
def test_ownership(name, kwargs, worktree, work_dir, expected):
    roots = tc.roots_for("task-1", RUNTIME, worktree_path=worktree, work_dir=work_dir)
    assert tc.owner_of(view(**kwargs), roots=roots) is expected, name


def test_ownership_follows_symlinks(tmp_path):
    real = tmp_path / "real-worktree"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    assert tc.owner_of(view(directory=str(link)), roots=tc.Roots((str(real),))) is tc.Ownership.STRONG
    assert tc.owner_of(view(directory=str(real)), roots=tc.Roots((str(link),))) is tc.Ownership.STRONG


# --- stop, restart ----------------------------------------------------------------------------------------------

def test_stop_pauses_only_strongly_owned_running_containers_and_lists_the_weak(stored, notes, registry, clock,
                                                                                monkeypatch):
    switch_on(stored)
    docker = FakeDocker([
        view("mine"), view("mine-exited", state="exited"), view("mine-paused", state="paused"),
        view("stack", oneoff=False), view("other", directory="/work/task-worktrees/task-12"),
    ])
    steward = make_steward(docker, clock, monkeypatch)
    asyncio.run(steward.handle(tc.Event.STOP, "task-1"))
    assert [c for c in docker.calls if c[0] == "pause"] == [["pause", "id-mine"]]
    assert registry.states() == {"id-mine": "paused", "id-mine-exited": "stopped", "id-mine-paused": "paused"}
    assert docker.containers["id-stack"].state == "running" and docker.containers["id-other"].state == "running"
    assert "Paused 1" in notes[0]["summary"] and "mine" in notes[0]["summary"]
    assert "stack" in notes[-1]["summary"] and "operator" in notes[-1]["summary"]
    assert {n["worker"] for n in notes} == {"looper"} and {n["kind"] for n in notes} == {"containers"}


def test_restart_unpauses_exactly_the_containers_the_stop_paused(stored, notes, registry, clock, monkeypatch):
    switch_on(stored)
    docker = FakeDocker([view("mine"), view("someone-else", state="paused", directory="/elsewhere")])
    steward = make_steward(docker, clock, monkeypatch)
    asyncio.run(steward.handle(tc.Event.STOP, "task-1"))
    docker.calls.clear()
    steward = make_steward(docker, clock, monkeypatch, status="running")
    asyncio.run(steward.handle(tc.Event.RESTART, "task-1"))
    assert [c for c in docker.calls if c[0] == "unpause"] == [["unpause", "id-mine"]]
    assert docker.containers["id-someone-else"].state == "paused"
    assert registry.states() == {"id-mine": "running"}
    assert "Resumed 1" in notes[-1]["summary"]


def test_a_restart_with_nothing_remembered_makes_no_docker_call(stored, notes, registry, clock, monkeypatch):
    switch_on(stored)
    docker = FakeDocker([view()])
    asyncio.run(make_steward(docker, clock, monkeypatch, status="running").handle(tc.Event.RESTART, "task-1"))
    assert docker.calls == [] and notes == []


def test_a_restart_releases_what_a_stop_paused_even_when_the_switch_was_turned_off_since(
        stored, notes, registry, clock, monkeypatch):
    switch_on(stored)
    docker = FakeDocker([view("mine")])
    asyncio.run(make_steward(docker, clock, monkeypatch).handle(tc.Event.STOP, "task-1"))
    stored.clear()
    asyncio.run(make_steward(docker, clock, monkeypatch, status="running").handle(tc.Event.RESTART, "task-1"))
    assert docker.containers["id-mine"].state == "running"
    assert docker.verbs().count("pause") == 1 and docker.verbs().count("unpause") == 1


@pytest.mark.parametrize("fail", [{("unpause", "id-a")}, set()])
@pytest.mark.parametrize("how", ["exits", "raises"])
def test_a_container_that_fails_to_unpause_stays_paused_and_is_retried(stored, notes, registry, clock, monkeypatch,
                                                                       fail, how):
    switch_on(stored)
    docker = FakeDocker([view("a"), view("b")])
    asyncio.run(make_steward(docker, clock, monkeypatch).handle(tc.Event.STOP, "task-1"))
    if fail:
        (docker.fail if how == "exits" else docker.raise_on).update(fail)
    asyncio.run(make_steward(docker, clock, monkeypatch, status="running").handle(tc.Event.RESTART, "task-1"))
    if fail:
        assert registry.states() == {"id-a": "paused", "id-b": "running"}
        assert docker.containers["id-a"].state == "paused"
        assert "Could not unpause 1" in notes[-1]["summary"]
        docker.fail.clear()
        docker.raise_on.clear()
        asyncio.run(make_steward(docker, clock, monkeypatch, status="running").handle(tc.Event.RESTART, "task-1"))
    assert registry.states() == {"id-a": "running", "id-b": "running"}


def test_a_failed_pause_is_reported_and_stays_pausing_for_the_next_pass(stored, notes, registry, clock, monkeypatch):
    switch_on(stored)
    docker = FakeDocker([view("a"), view("b")], fail={("pause", "id-a")})
    steward = make_steward(docker, clock, monkeypatch)
    asyncio.run(steward.handle(tc.Event.STOP, "task-1"))
    assert registry.states() == {"id-a": "pausing", "id-b": "paused"}
    assert any("Could not pause 1" in n["summary"] for n in notes)
    docker.fail.clear()
    asyncio.run(steward.handle(tc.Event.TICK, "task-1"))  # the next tick finishes the interrupted pause
    assert registry.states() == {"id-a": "paused", "id-b": "paused"}


def test_a_second_stop_keeps_the_first_stops_ids_and_its_grace_clock(stored, notes, registry, clock, monkeypatch):
    switch_on(stored)
    docker = FakeDocker([view("a")])
    steward = make_steward(docker, clock, monkeypatch)
    asyncio.run(steward.handle(tc.Event.STOP, "task-1"))
    first = registry.rows[("task-1", "id-a")]["paused_at"]
    clock.later(hours=5)
    docker.containers["id-b"] = view("b")
    asyncio.run(steward.handle(tc.Event.STOP, "task-1"))
    assert registry.states() == {"id-a": "paused", "id-b": "paused"}
    assert registry.rows[("task-1", "id-a")]["paused_at"] == first


@pytest.mark.parametrize("event", [tc.Event.STOP, tc.Event.ENDED, tc.Event.RESTART])
def test_an_unreadable_docker_changes_nothing_and_leaves_one_note(stored, notes, registry, clock, monkeypatch, event):
    switch_on(stored)
    registry.rows[("task-1", "id-a")] = {"task_id": "task-1", "container_id": "id-a", "ownership": "strong",
                                         "state": "paused", "paused_at": clock(), "stopped_at": None,
                                         "limit_outcome": None}
    asyncio.run(make_steward(FakeDocker(down=True), clock, monkeypatch).handle(event, "task-1"))
    assert registry.states() == {"id-a": "paused"}
    assert len(notes) == 1 and "could not be read" in notes[0]["summary"]


def test_an_unreadable_docker_is_not_a_listing_that_exits_non_zero_guess(stored, notes, registry, clock, monkeypatch):
    switch_on(stored)

    async def broken(argv):
        return tc.RunResult(1)

    asyncio.run(make_steward(broken, clock, monkeypatch).handle(tc.Event.STOP, "task-1"))
    assert registry.rows == {} and len(notes) == 1


# --- the switch --------------------------------------------------------------------------------------------------

def test_the_settings_are_default_off_validated_and_fail_closed(stored, monkeypatch):
    assert asyncio.run(tc.config()) == tc.Config()
    assert asyncio.run(tc.update({"enabled": True})) == {**DEFAULTS, "enabled": True}
    assert stored == {tc.ENABLED_KEY: "true"}
    assert asyncio.run(tc.update({"stop_after_hours": 6, "remove_after_days": 7})) == {
        "enabled": True, "stop_after_hours": 6, "remove_after_days": 7}  # only the fields given change
    assert asyncio.run(tc.update({"remove_after_days": 0}))["remove_after_days"] == 0  # 0 disables cleanup
    assert asyncio.run(tc.update({"remove_after_days": None}))["remove_after_days"] == 7  # null restores the default
    assert asyncio.run(tc.update({"enabled": None, "stop_after_hours": None})) == DEFAULTS and stored == {}
    for bad in ({}, {"enabled": "true"}, {"enabled": 1}, {"enabled": True, "x": 1}, {"stop_after_hours": 0},
                {"stop_after_hours": True}, {"stop_after_hours": 1.5}, {"remove_after_days": "7"},
                {"remove_after_days": -1}, {"remove_after_days": 10 ** 6}):
        with pytest.raises(ValueError):
            asyncio.run(tc.update(bad))
    assert stored == {}
    stored.update({tc.ENABLED_KEY: "yes", tc.STOP_AFTER_KEY: "junk", tc.REMOVE_AFTER_KEY: "-3"})
    assert asyncio.run(tc.config()) == tc.Config()  # unreadable values fall back to the defaults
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
                ("get", {}, DEFAULTS), ("update", {"enabled": True}, {**DEFAULTS, "enabled": True}),
                ("update", {"stop_after_hours": 48}, {**DEFAULTS, "enabled": True, "stop_after_hours": 48}),
                ("get", {}, {**DEFAULTS, "enabled": True, "stop_after_hours": 48}),
                ("update", {"enabled": None, "stop_after_hours": None}, DEFAULTS),
            ):
                status, _, answer = await _send(server, f"POST /api/v1/task_container_guard/{action}",
                                               _bearer(TOKEN), json.dumps(body))
                assert status == 200 and answer["result"] == expected, answer
            for bad in ({"enabled": "yes"}, {"stop_after_hours": 0}, {"remove_after_days": "7"},
                        {"remove_after_days": -1}, {}):
                status, _, answer = await _send(server, "POST /api/v1/task_container_guard/update", _bearer(TOKEN),
                                               json.dumps(bad))
                assert status in (400, 422) and stored == {}, bad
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
