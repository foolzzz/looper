"""The Manager's task tools on a real PostgreSQL: what each call changes, refuses, asks first, and leaves in the trail.

Each call goes through ``ManagerOps`` as the endpoint hands it over, in a turn
of a Lark chat; the bus is real, the TaskRouter a stand-in that says which
tasks have a Planner. Runs only when LOOPER_TEST_DATABASE_URL points at a
disposable database.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from looper.agents.bus import MessageBus
from looper.agents.message import MessageEnvelope, MessageType, channel_address
from looper.agents.ops import ErrorCode, OpError, Turn
from looper.agents.turn_context import SpeakerKind
from looper.agents.ops.service import ManagerOps, Platform
from looper.agents.ops.tasks import GROUP_START_QUESTION, START_QUESTION
from tests.db_support import DSN, run_db
from tests.test_usage_api_db import _get
from tests.builtin_support import BUILTIN_PROFILE_NAMES

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

LARK = channel_address("lark", "channel-lark")


class _Chat:
    """One Lark chat with the Manager: each ``say`` is a turn in which the given calls run."""

    def __init__(self, tmp: Path, planners: set[str] | None = None, *, group: bool = False,
                 sender: str = "ou_1", channel_id: str = "channel-lark") -> None:
        self.channel_id = channel_id  # the bot the chat goes through
        self.group = group  # a Lark group chat, where the sender @-mentioned the bot
        self.sender = sender
        self.bus = MessageBus(runtime_root=tmp)
        self.planners = planners if planners is not None else set()
        router = SimpleNamespace(has_planner=lambda task_id: task_id in self.planners,
                                 forget_task=self.planners.discard)
        self.ops = ManagerOps(Platform(bus=self.bus, task_router=router), url="http://127.0.0.1:9", token="tok")
        self.turns: list[Turn] = []
        self.notes: list[str] = []
        self.speaker = SpeakerKind.OPERATOR  # who the next turns are classified as
        self.client_id: str | None = None
        self.principal: Any = None  # the chat scope's principal of the next turns (the operator profile's sessions)
        self.bound: bool = False  # explicit chat binding metadata for group turns
        self.sender_kind: str = "person"

    async def say(self, text: str, *calls: tuple[str, dict[str, Any]]) -> list[dict[str, Any]]:
        metadata: dict[str, Any] = {"origin_channel_id": self.channel_id}
        if self.group and self.bound:
            metadata["explicit_chat_binding"] = True
        envelope = MessageEnvelope.create(
            source=LARK, target=LARK, message_type=MessageType.USER_MESSAGE,
            payload={"text": text, "channel_context": {"chat_id": "oc_1", "sender_id": self.sender,
                                                       "sender_kind": self.sender_kind,
                                                       "chat_type": "group" if self.group else "p2p"}},
            correlation_id=f"corr-{len(self.turns)}", metadata=metadata,
        )
        turn = Turn(channel="lark", chat="oc_1", message_id=envelope.message_id, envelope=envelope, sender=self.sender,
                    group=self.group, channel_id=self.channel_id, speaker=self.speaker, client_id=self.client_id,
                    principal=self.principal)
        self.turns.append(turn)
        self.notes.append(self.ops.begin_turn(turn))
        try:
            return [await self.ops.call(name, arguments) for name, arguments in calls]
        finally:
            self.ops.end_turn(turn)

    def sent(self, agent_id: str = "task-router") -> list[MessageEnvelope]:
        queue, envelopes = self.bus.get_queue(agent_id), []
        while not queue.empty():
            envelopes.append(queue.get_nowait())
        return envelopes


async def _project(pool: Any, name: str = "calc", work_dir: str = "/w") -> dict[str, Any]:
    from looper.db import projects

    return await projects.create_project(name=name, work_dir=work_dir, pool=pool)


async def _task(pool: Any, task_id: str, status: str, project: dict[str, Any], requirement: str = "build calc") -> None:
    from looper.db import tasks

    await tasks.create_task(task_id=task_id, requirement=requirement, project_id=project["id"], work_dir="/w",
                            status=status, pool=pool)


def _error(answer: dict[str, Any]) -> str:
    assert answer["status"] == "error", answer
    return answer["error"]["code"]


def test_a_task_is_created_ready_in_its_project_and_its_configuration_shown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from looper.db import agent_setting_layers, manager_actions, tasks

    async def test(pool: Any) -> None:
        project = await _project(pool)
        await pool.execute("INSERT INTO agent_profiles (id, name, runtime_id, model_id) VALUES "
                           "('agent-sonnet', 'claude-code/sonnet', 'rt-claude-code', (SELECT id FROM llm_models WHERE provider_id = 'prov-claude-subscription' AND name = 'sonnet'))")
        chat = _Chat(tmp_path)
        (answer,) = await chat.say("确认", ("looper_task_create", {
            "requirement": "build a calculator", "title": "计算器", "project": "CALC",
            "profiles": {"worker": "Claude-Code/Sonnet"}}))
        assert answer["status"] == "ok"
        result = answer["result"]
        task_id = result["task_id"]
        assert (result["status"], result["project"], result["project_created"], result["work_dir"]) == (
            "ready", "calc", False, "/w")
        row = await tasks.get_task(task_id, pool=pool)
        assert (row["status"], row["requirement"], row["title"], row["work_dir"], row["project_id"]) == (
            "init", "build a calculator", "计算器", "/w", project["id"])
        # The end notice goes to the Lark sender; progress to the chat the task was asked for in.
        assert (row["chat_id"], row["chat_kind"], row["chat_mention"], row["chat_group"]) == ("ou_1", "user", None, False)
        assert (row["origin_channel_id"], row["correlation_id"], row["original_user_text"]) == (
            "channel-lark", "corr-0", "确认")
        assert (await agent_setting_layers.profile_overrides(task_id, pool=pool))["worker"]["id"] == "agent-sonnet"
        # Looper shows the configuration itself, after Claude's words; nothing is started.
        (block,) = chat.turns[0].blocks
        lines = block.splitlines()
        assert lines[:4] == ["任务已创建，还没有开始（Ready — not started）：", f"- 任务：计算器（{task_id}）",
                             "- 项目：calc（已有）", "- 目录：/w"]
        assert "- Worker：claude-code/sonnet（effort 默认，来源：本任务），agent teams 关" in lines
        # Concurrency is the task's own: how many of its Workers and Reviewers run at once, not its project's tasks.
        assert "- 并发：这个任务同时最多运行 16 个 Worker、8 个 Reviewer" in lines
        assert lines[-1] == START_QUESTION
        assert chat.sent() == []
        (trail,) = await manager_actions.for_task(task_id, pool=pool)
        assert (trail["tool"], trail["risk"], trail["status"], trail["channel"]) == (
            "looper_task_create", "write", "ok", "lark")
        # The task page shows what the Manager did.
        status, detail = await _get("/api/v1/tasks/detail", {"task_id": task_id})
        assert status == 200
        assert [(a["tool"], a["status"]) for a in detail["manager_actions"]] == [("looper_task_create", "ok")]

    run_db(test, monkeypatch)


def test_a_task_asked_for_in_a_lark_group_tells_the_group_and_its_requester(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from looper.agents.task_notice import NotifyTarget, TargetKind
    from looper.db import tasks

    async def test(pool: Any) -> None:
        await _project(pool)
        chat = _Chat(tmp_path, group=True)
        (answer,) = await chat.say("确认", ("looper_task_create", {"requirement": "build a calculator",
                                                                  "title": "计算器", "project": "calc"}))
        row = await tasks.get_task(answer["result"]["task_id"], pool=pool)
        assert (row["chat_id"], row["chat_kind"], row["chat_mention"], row["chat_group"]) == ("oc_1", "chat", "ou_1", True)
        assert NotifyTarget.from_columns(row) == NotifyTarget(TargetKind.CHAT, "oc_1", mention="ou_1", group=True)

    run_db(test, monkeypatch)


# A turn in each kind of conversation: (channel, the bot, chat, sender, whether it is a group chat).
CONVERSATIONS = {
    "lark group": ("lark", "channel-lark", "oc_1", "ou_1", True),
    "telegram group": ("telegram", "channel-telegram", "-1001234", "7", True),
    "lark direct": ("lark", "channel-lark", "oc_1", "ou_1", False),
    "telegram direct": ("telegram", "channel-telegram", "7", "7", False),
    "dashboard": ("web", "channel-web", "sess-1", None, False),
}


@contextlib.asynccontextmanager
async def _turn_in(conversation: str, ops: ManagerOps) -> AsyncIterator[Turn]:
    """A turn of ``conversation``, its calls made while the context is open."""
    channel, channel_id, chat, sender, group = CONVERSATIONS[conversation]
    context = {"chat_id": chat, **({"session_id": chat} if channel == "web" else {}),
               **({"sender_id": sender, "chat_type": "group" if group else "p2p"} if channel == "lark" else {}),
               **({"user_id": sender} if channel == "telegram" else {})}
    source = channel_address(channel, channel_id)
    envelope = MessageEnvelope.create(source=source, target=source, message_type=MessageType.USER_MESSAGE,
                                      payload={"text": "确认", "channel_context": context},
                                      metadata={"origin_channel_id": channel_id})
    turn = Turn(channel=channel, chat=chat, message_id=envelope.message_id, envelope=envelope, sender=sender,
                group=group, channel_id=channel_id, speaker=SpeakerKind.OPERATOR)
    ops.begin_turn(turn)
    try:
        yield turn
    finally:
        ops.end_turn(turn)


@pytest.mark.parametrize("conversation", list(CONVERSATIONS))
@pytest.mark.parametrize("start", [False, True])
def test_a_group_chat_is_asked_whether_to_start_a_task_without_its_configuration(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, conversation: str, start: bool,
) -> None:
    """A group's members are not shown the operator's configuration (directories, budgets, profiles): only the
    question whether to start the task, and nothing once this turn started it. Direct chats and the dashboard see
    the configuration as before."""
    from looper.db import tasks

    async def test(pool: Any) -> None:
        await _project(pool)
        group = CONVERSATIONS[conversation][-1]
        ops = ManagerOps(Platform(bus=MessageBus(runtime_root=tmp_path),
                                  task_router=SimpleNamespace(has_planner=lambda task_id: False)),
                         url="http://127.0.0.1:9", token="tok")
        async with _turn_in(conversation, ops) as turn:
            created = await ops.call("looper_task_create", {"requirement": "build a calculator", "title": "计算器",
                                                            "project": "calc"})
            assert created["status"] == "ok", created
            task_id = created["result"]["task_id"]
            if start:
                started = await ops.call("looper_task_control", {"task_id": task_id, "action": "start"})
                assert started["status"] == "ok", started
        shown = created["result"]["shown_to_user"]
        if group:
            assert turn.blocks == ([] if start else [GROUP_START_QUESTION])
            assert shown == ("In this group chat Looper adds only the question whether to start it now after your "
                             "reply, not the task's configuration; do not repeat the question or list the "
                             "configuration.")
        else:
            assert shown == ("Looper adds the task's configuration and the question whether to start it now after "
                             "your reply; do not repeat them.")
            (block,) = turn.blocks
            head = "任务已创建：\n" if start else "任务已创建，还没有开始（Ready — not started）：\n"
            assert block.startswith(f"{head}- 任务：计算器（{task_id}）\n- 项目：calc（已有）\n- 目录：/w\n")
            assert block.endswith("\n- 并发：这个任务同时最多运行 16 个 Worker、8 个 Reviewer"
                                  + ("" if start else f"\n\n{START_QUESTION}"))
        # The task keeps whether it came from a group: its progress is not posted there either.
        assert (await tasks.get_task(task_id, pool=pool))["chat_group"] is group

    run_db(test, monkeypatch)


def test_explicit_current_notification_targets_keep_who_they_tell(monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.agents.task_notice import NotifyTarget, TargetKind
    from looper.db import tasks

    async def test(pool: Any) -> None:
        project = await _project(pool)
        for task_id, channel, chat in (("task-lark0000001", "channel-lark", "ou_1"),
                                       ("task-tele0000001", "channel-telegram", "-1001234"),
                                       ("task-web00000001", "channel-web", None)):
            await tasks.create_task(task_id=task_id, requirement="r", project_id=project["id"], pool=pool,
                                    origin_channel_id=channel, chat_id=chat,
                                    chat_kind="user" if channel == "channel-lark" else "chat" if chat else None)
        targets = {task_id: NotifyTarget.from_columns(await tasks.get_task(task_id, pool=pool))
                   for task_id in ("task-lark0000001", "task-tele0000001", "task-web00000001")}
        # A Lark task tells its sender, a Telegram task its chat; a web task, nobody.
        assert targets == {"task-lark0000001": NotifyTarget(TargetKind.USER, "ou_1"),
                           "task-tele0000001": NotifyTarget(TargetKind.CHAT, "-1001234"),
                           "task-web00000001": None}

    run_db(test, monkeypatch)


def test_a_new_project_is_created_only_when_the_next_message_confirms_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from looper.db import projects, tasks

    async def test(pool: Any) -> None:
        await _project(pool)
        chat = _Chat(tmp_path)
        create = ("looper_task_create", {"requirement": "build tetris", "title": "俄罗斯方块", "project": "Tetris",
                                         "work_dir": "/srv/tetris"})
        (asked,) = await chat.say("确认", create)
        assert asked["status"] == "needs_confirmation"
        assert await projects.find_project_by_name("Tetris", pool=pool) is None
        (block,) = chat.turns[0].blocks
        assert "项目「Tetris」还不存在" in block and "/srv/tetris" in block and "calc（/w）" in block
        (done,) = await chat.say("确认新建", ("looper_confirm", {"confirmation_id": asked["confirmation_id"]}))
        assert asked["confirmation_id"] in chat.notes[1]
        assert done["status"] == "ok" and done["result"]["project_created"] is True
        project = await projects.find_project_by_name("tetris", pool=pool)
        assert project["work_dir"] == "/srv/tetris"
        assert (await tasks.get_task(done["result"]["task_id"], pool=pool))["project_id"] == project["id"]
        assert "- 项目：Tetris（新建）" in chat.turns[1].blocks[0]

    run_db(test, monkeypatch)


def test_new_project_uses_the_root_directory_after_confirmation(monkeypatch, tmp_path: Path) -> None:
    from looper.agents import projects as project_ops
    from looper.db import projects, tasks

    root = tmp_path / "projects"
    monkeypatch.setattr(project_ops, "projects_root", lambda: str(root))

    async def test(pool: Any) -> None:
        chat = _Chat(tmp_path)
        (asked,) = await chat.say("在新项目 Tetris 建俄罗斯方块任务", ("looper_task_create", {
            "requirement": "build tetris", "title": "俄罗斯方块", "project": "Tetris"}))
        assert asked["status"] == "needs_confirmation", asked
        assert str(root) in chat.turns[0].blocks[0]
        assert not root.exists()
        assert await projects.find_project_by_name("Tetris", pool=pool) is None
        (done,) = await chat.say("确认新建", ("looper_confirm", {"confirmation_id": asked["confirmation_id"]}))
        assert done["status"] == "ok", done
        assert done["result"]["project_created"] is True
        directory = str(root / "tetris")
        project = await projects.find_project_by_name("Tetris", pool=pool)
        task = await tasks.get_task(done["result"]["task_id"], pool=pool)
        assert project["work_dir"] == task["work_dir"] == done["result"]["work_dir"] == directory
        assert Path(directory).is_dir()
        assert directory in chat.turns[1].blocks[0]

    run_db(test, monkeypatch, timeout=30)


def test_root_does_not_assign_a_directory_to_an_existing_project(monkeypatch, tmp_path: Path) -> None:
    from looper.agents import projects

    monkeypatch.setattr(projects, "projects_root", lambda: str(tmp_path / "projects"))

    async def test(pool: Any) -> None:
        await _project(pool, "notes", "")
        (answer,) = await _Chat(tmp_path).say("新建任务", ("looper_task_create", {
            "requirement": "r", "title": "t", "project": "notes"}))
        assert _error(answer) == "invalid" and "no default" in answer["error"]["message"]
        assert await pool.fetchval("SELECT count(*) FROM tasks") == 0

    run_db(test, monkeypatch, timeout=30)


@pytest.mark.parametrize(("arguments", "message"), [
    ({"project": "Tetris"}, "a new project"),  # a new project needs a directory
    ({"project": "notes"}, "no default"),  # so does a project without a default one
    ({"project": "calc", "work_dir": "relative/dir"}, "work_dir"),
    ({"project": "  "}, "project must not be empty"),
    ({"project": "x" * 81}, "ask the user which project"),
    ({"project": "calc", "profiles": {"worker": "claude-code/nope"}},
     f"registered: {', '.join(BUILTIN_PROFILE_NAMES)}"),
    ({"project": "calc", "profiles": {"worker": None}}, "give an Agent Profile"),
    ({"project": "calc", "requirement": "x" * 32_001}, "requirement has 32001 characters; at most 32000"),
])
def test_a_task_without_what_only_the_user_can_give_is_not_created(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, arguments: dict[str, Any], message: str,
) -> None:
    async def test(pool: Any) -> None:
        await _project(pool)
        await _project(pool, "notes", "")
        chat = _Chat(tmp_path)
        (answer,) = await chat.say("确认", ("looper_task_create", {"requirement": "r", "title": "t", **arguments}))
        assert _error(answer) == "invalid" and message in answer["error"]["message"]
        assert await pool.fetchval("SELECT count(*) FROM tasks") == 0
        assert chat.turns[0].blocks == []

    run_db(test, monkeypatch)


_CONTINUE = {"mode": "continue"}


@pytest.mark.parametrize(("status", "action", "outcome"), [
    ("init", "start", (MessageType.TASK_START, {})),
    ("running", "start", "conflict"),
    ("stopped", "start", "conflict"),
    ("running", "stop", (MessageType.TASK_STOP, {})),
    ("pending", "stop", (MessageType.TASK_STOP, {})),
    ("waiting_user", "stop", (MessageType.TASK_STOP, {})),  # a user gate waits: the task still runs
    ("waiting_user", "restart", "conflict"),
    ("waiting", "stop", (MessageType.TASK_STOP, {})),  # a wait holds it: the task still runs
    ("waiting", "restart", "conflict"),
    ("init", "stop", "conflict"),
    # A restart goes on from the saved plan, and runs at once.
    ("stopped", "restart", (MessageType.TASK_RESTART, _CONTINUE)),
    ("failed", "restart", (MessageType.TASK_RESTART, _CONTINUE)),
    ("cancelled", "restart", (MessageType.TASK_RESTART, _CONTINUE)),
    ("verifying", "restart", "conflict"),
    ("completed", "restart", "conflict"),
    ("verifying", "start_over", "conflict"),  # refused before the user is asked
    ("init", "start_over", "conflict"),
])
def test_task_control_follows_the_tasks_status(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: str, action: str, outcome: Any,
) -> None:
    async def test(pool: Any) -> None:
        await _task(pool, "task-a", status, await _project(pool))
        chat = _Chat(tmp_path)
        (answer,) = await chat.say("go", ("looper_task_control", {"task_id": "task-a", "action": action}))
        if isinstance(outcome, tuple):
            message_type, payload = outcome
            assert answer["status"] == "ok"
            assert [(e.message_type, e.payload) for e in chat.sent()] == [(message_type, {"task_id": "task-a",
                                                                                          **payload})]
        else:
            assert _error(answer) == outcome and chat.sent() == []

    run_db(test, monkeypatch)


def test_cancelling_asks_first_and_only_a_running_task(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        project = await _project(pool)
        await _task(pool, "task-a", "executing", project)
        await _task(pool, "task-r", "init", project)
        chat = _Chat(tmp_path)
        (ready,) = await chat.say("取消还没开始的", ("looper_task_control", {"task_id": "task-r", "action": "cancel"}))
        assert _error(ready) == "conflict" and chat.turns[0].blocks == []
        (asked,) = await chat.say("取消它", ("looper_task_control", {"task_id": "task-a", "action": "cancel"}))
        assert asked["status"] == "needs_confirmation" and chat.sent() == []
        assert "要取消任务「build calc」（task-a，现在 executing）吗？" in chat.turns[1].blocks[0]
        (done,) = await chat.say("确认", ("looper_confirm", {"confirmation_id": asked["confirmation_id"]}))
        assert done["status"] == "ok"
        sent = chat.sent()
        assert [(e.message_type, e.payload) for e in sent] == [(MessageType.TASK_CANCEL, {"task_id": "task-a"})]
        assert sent[0].metadata == {"cancel_by": "manager", "stop_run_no": 1}
        # A task whose user gate waits still runs, so it can be cancelled too.
        await pool.execute("UPDATE tasks SET status = 'waiting_user' WHERE id = 'task-r'")
        (waiting,) = await chat.say("也取消它", ("looper_task_control", {"task_id": "task-r", "action": "cancel"}))
        assert waiting["status"] == "needs_confirmation"

    run_db(test, monkeypatch)


def test_starting_over_asks_first(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """It deletes the task's finished steps, so the user confirms it; a plain restart keeps them and asks nothing."""
    from looper.db import plans

    async def test(pool: Any) -> None:
        await _task(pool, "task-a", "failed", await _project(pool))
        await plans.save("task-a", plan={"plan_id": "plan-a", "status": "failed"}, steps=[
            {"id": "step-1", "index": 0, "key": "s1", "instruction": "do s1", "status": "verified"},
            {"id": "step-2", "index": 1, "key": "s2", "instruction": "do s2", "status": "verified"},
            {"id": "step-3", "index": 2, "key": "s3", "instruction": "do s3", "status": "failed"}], pool=pool)
        chat = _Chat(tmp_path)
        (asked,) = await chat.say("从头再来", ("looper_task_control", {"task_id": "task-a", "action": "start_over"}))
        assert asked["status"] == "needs_confirmation" and chat.sent() == []
        assert ("要从头重新开始任务「build calc」（task-a，现在 failed）吗？它的计划、2 个已完成的步骤、Planner 的会话"
                in chat.turns[0].blocks[0])
        (done,) = await chat.say("确认", ("looper_confirm", {"confirmation_id": asked["confirmation_id"]}))
        assert done["status"] == "ok" and done["result"]["started_over"] is True
        assert [(e.message_type, e.payload) for e in chat.sent()] == [
            (MessageType.TASK_RESTART, {"task_id": "task-a", "mode": "start_over"})]

        (restarted,) = await chat.say("接着做", ("looper_task_control", {"task_id": "task-a", "action": "restart"}))
        assert restarted["status"] == "ok" and chat.turns[2].blocks == []
        assert [(e.message_type, e.payload) for e in chat.sent()] == [
            (MessageType.TASK_RESTART, {"task_id": "task-a", "mode": "continue"})]

    run_db(test, monkeypatch)


@pytest.mark.parametrize(("status", "planner", "outcome"), [
    ("executing", True, "ok"),
    ("pending", False, "ok"),  # queued: its Planner reads it at its first turn
    ("init", False, "conflict"),
    ("completed", False, "conflict"),
])
def test_a_supplement_goes_to_a_task_under_way(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: str, planner: bool, outcome: str,
) -> None:
    from looper.db import task_changes

    async def test(pool: Any) -> None:
        await _task(pool, "task-a", status, await _project(pool))
        chat = _Chat(tmp_path, planners={"task-a"} if planner else set())
        (answer,) = await chat.say("导出改用 CSV", ("looper_task_instruct", {"task_id": "task-a",
                                                                         "text": "导出改用 CSV"}))
        pending = await task_changes.pending("task-a", pool=pool)
        woken = [e.message_type for e in chat.sent("planner-task-a")]
        if outcome == "ok":
            assert answer["status"] == "ok"
            assert [(s.text, s.via) for s in pending.supplements] == [("导出改用 CSV", "manager:lark")]
            assert woken == ([MessageType.TASK_CHANGE] if planner else [])
        else:
            assert _error(answer) == outcome and pending.empty and woken == []

    run_db(test, monkeypatch)


def test_the_manager_sets_and_clears_a_tasks_system_prompt_mode(monkeypatch: pytest.MonkeyPatch,
                                                                tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        project = await _project(pool)
        await _task(pool, "task-r", "init", project)
        await _task(pool, "task-c", "completed", project)
        chat = _Chat(tmp_path)
        modes = "SELECT role, system_prompt_mode FROM task_system_prompt_modes WHERE task_id = 'task-r' ORDER BY role"
        (both, ) = await chat.say("replace", ("looper_task_update", {
            "task_id": "task-r", "system_prompt_modes": {"worker": "replace", "reviewer": "append"}}))
        assert both["status"] == "ok" and both["result"]["changed"] == ["system_prompt_modes"], both
        assert [tuple(r) for r in await pool.fetch(modes)] == [("reviewer", "append"), ("worker", "replace")]

        # null returns a role to its setting; the other role stays.
        (cleared, ) = await chat.say("back", ("looper_task_update", {
            "task_id": "task-r", "system_prompt_modes": {"worker": None}}))
        assert cleared["status"] == "ok", cleared
        assert [tuple(r) for r in await pool.fetch(modes)] == [("reviewer", "append")]

        # A bad role, a bad value, an empty object, a completed task: refused, nothing stored.
        bad_role, bad_value, empty, done = await chat.say(
            "bad",
            ("looper_task_update", {"task_id": "task-r", "system_prompt_modes": {"manager": "append"}}),
            ("looper_task_update", {"task_id": "task-r", "system_prompt_modes": {"worker": "swap"}}),
            ("looper_task_update", {"task_id": "task-r", "system_prompt_modes": {}}),
            ("looper_task_update", {"task_id": "task-c", "system_prompt_modes": {"worker": "replace"}}))
        assert [_error(a) for a in (bad_role, bad_value, empty, done)] == ["invalid", "invalid", "invalid", "conflict"]
        assert "'manager'" in bad_role["error"]["message"] and "worker must be one of: append, replace" in bad_value["error"]["message"]
        assert [tuple(r) for r in await pool.fetch(modes)] == [("reviewer", "append")]
        assert await pool.fetchval("SELECT count(*) FROM task_system_prompt_modes") == 1

    run_db(test, monkeypatch)


def test_updating_a_task(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from looper.db import agent_setting_layers, task_changes, tasks

    async def test(pool: Any) -> None:
        project = await _project(pool)
        await _task(pool, "task-r", "init", project)
        await _task(pool, "task-v", "verifying", project)
        await _task(pool, "task-c", "completed", project)
        chat = _Chat(tmp_path, planners={"task-v"})
        moved, nothing, ended, dir_of_running = await chat.say(
            "改一下",
            ("looper_task_update", {"task_id": "task-r", "requirement": "build calc v2", "work_dir": "/elsewhere",
                                    "profiles": {"reviewer": "claude-code/opus"}}),
            ("looper_task_update", {"task_id": "task-r"}),
            ("looper_task_update", {"task_id": "task-c", "requirement": "again"}),
            ("looper_task_update", {"task_id": "task-v", "work_dir": "/elsewhere"}),
        )
        assert moved["status"] == "ok" and moved["result"]["changed"] == ["profiles", "work_dir", "requirement"]
        row = await tasks.get_task("task-r", pool=pool)
        assert (row["requirement"], row["work_dir"]) == ("build calc v2", "/elsewhere")
        # A task not started plans the new text: nothing is left for a Planner to get.
        assert (await task_changes.pending("task-r", pool=pool)).empty
        assert list(await agent_setting_layers.profile_overrides("task-r", pool=pool)) == ["reviewer"]
        assert (_error(nothing), _error(ended), _error(dir_of_running)) == ("invalid", "conflict", "conflict")

        # A running task's edit is a change its Planner gets in a turn; a profile can be dropped again.
        (edited, cleared) = await chat.say(
            "再改", ("looper_task_update", {"task_id": "task-v", "requirement": "build calc, with a CLI"}),
            ("looper_task_update", {"task_id": "task-r", "profiles": {"reviewer": None}}))
        assert edited["result"]["requirement_version"] == 2 and "requirement_note" in edited["result"]
        assert (await task_changes.pending("task-v", pool=pool)).requirement.text == "build calc, with a CLI"
        assert [e.message_type for e in chat.sent("planner-task-v")] == [MessageType.TASK_CHANGE]
        assert cleared["status"] == "ok" and await agent_setting_layers.profile_overrides("task-r", pool=pool) == {}

    run_db(test, monkeypatch)


def test_a_task_in_any_status_is_renamed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from looper.db import journal, task_changes, tasks

    async def test(pool: Any) -> None:
        project = await _project(pool)
        for task_id, status in (("task-r", "init"), ("task-v", "verifying"), ("task-c", "completed")):
            await _task(pool, task_id, status, project)
        chat = _Chat(tmp_path, planners={"task-v"})
        ready, running, ended, with_more, nothing, empty, long = await chat.say(
            "改名",
            ("looper_task_update", {"task_id": "task-r", "title": "计算器"}),
            ("looper_task_update", {"task_id": "task-v", "title": "  Calc \n v2 "}),
            ("looper_task_update", {"task_id": "task-c", "title": "Done calc"}),
            ("looper_task_update", {"task_id": "task-r", "title": "计算器 2", "work_dir": "/elsewhere"}),
            ("looper_task_update", {"task_id": "task-r"}),
            ("looper_task_update", {"task_id": "task-r", "title": ""}),
            ("looper_task_update", {"task_id": "task-r", "title": "x" * (tasks.TITLE_MAX_CHARS + 1)}))
        assert (ready["status"], ready["result"]["changed"], ready["result"]["title"]) == ("ok", ["title"], "计算器")
        assert running["result"]["changed"] == ["title"] and ended["result"]["changed"] == ["title"]
        assert [(await tasks.get_task(t, pool=pool))["name"] for t in ("task-v", "task-c")] == ["Calc v2", "Done calc"]
        assert with_more["result"]["changed"] == ["work_dir", "title"]
        row = await tasks.get_task("task-r", pool=pool)
        assert (row["title"], row["name"], row["work_dir"]) == ("计算器 2", "计算器 2", "/elsewhere")
        assert _error(nothing) == "invalid" and "requirement, work_dir, title, profiles" in nothing["error"]["message"]
        assert _error(empty) == "invalid" and _error(long) == "invalid"
        # A title is a label: the Planner has nothing to get, and the change is in the task's history.
        assert (await task_changes.pending("task-v", pool=pool)).empty and chat.sent("planner-task-v") == []
        notes = [e for e in await journal.list_entries("task-v", pool=pool) if e["kind"] == "supplement"]
        assert [(e["via"], e["delivered_at"] is not None) for e in notes] == [("manager:lark", True)]

    run_db(test, monkeypatch)


def test_tasks_are_listed_searched_and_read(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from looper.db import task_changes

    async def test(pool: Any) -> None:
        project = await _project(pool)
        await _task(pool, "task-a", "executing", project, requirement="build calc")
        await _task(pool, "task-b", "init", project, requirement="write the docs")
        await task_changes.add_supplement("task-a", "use CSV", via="chat", pool=pool)
        chat = _Chat(tmp_path)
        listed, searched, ready, got, missing = await chat.say(
            "看看", ("looper_tasks", {"action": "list"}), ("looper_tasks", {"action": "list", "query": "DOCS"}),
            ("looper_tasks", {"action": "list", "group": "ready"}), ("looper_tasks", {"action": "get",
                                                                                      "task_id": "task-a"}),
            ("looper_tasks", {"action": "get", "task_id": "task-zzz"}))
        assert [t["task_id"] for t in listed["result"]["tasks"]] == ["task-b", "task-a"]
        assert [t["task_id"] for t in searched["result"]["tasks"]] == ["task-b"]
        assert [t["task_id"] for t in ready["result"]["tasks"]] == ["task-b"]
        task = got["result"]
        assert (task["status"], task["group"], task["project"], task["requirement"]) == (
            "executing", "in_progress", "calc", "build calc")
        assert task["supplements"] == [{"text": "use CSV", "delivered": False}]
        assert _error(missing) == "not_found"

    run_db(test, monkeypatch)


@pytest.mark.parametrize(("title", "stored", "problem"), [
    ("  俄罗斯方块\n小游戏 ", "俄罗斯方块 小游戏", None),  # its words on one line
    ("x" * 70, "x" * 60, None),
    (None, None, "title is required"),
    (["not", "text"], None, "title must be a string"),
])
def test_a_task_is_named_by_its_title(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, title: Any,
                                      stored: str | None, problem: str | None) -> None:
    from looper.db import tasks

    async def test(pool: Any) -> None:
        await _project(pool)
        chat = _Chat(tmp_path)
        (answer,) = await chat.say("确认", ("looper_task_create", {"requirement": "r", "project": "calc",
                                                                  **({"title": title} if title is not None else {})}))
        if problem is not None:
            assert _error(answer) == "invalid" and answer["error"]["message"] == problem
            return
        task_id = answer["result"]["task_id"]
        assert (await tasks.get_task(task_id, pool=pool))["title"] == stored
        assert f"- 任务：{stored}（{task_id}）" in chat.turns[0].blocks[0]

    run_db(test, monkeypatch)


# --- looper_task_create with start: one confirmation covers the creation and the start ---

_CREATE = {"requirement": "build a calculator", "title": "计算器", "project": "calc"}
_NEW_PROJECT = {"requirement": "build tetris", "title": "俄罗斯方块", "project": "Tetris", "work_dir": "/srv/tetris"}
_STARTED_HEAD = "任务已创建并启动：\n"


def _operator(monkeypatch: pytest.MonkeyPatch, sender: str = "ou_1") -> None:
    """The Lark bot's configured operator is ``sender``: its direct chat is the operator's own."""
    from unittest.mock import AsyncMock

    monkeypatch.setattr("looper.agents.ops.service.operator_sender_id", AsyncMock(return_value=sender))


def _starts(chat: _Chat) -> list[str]:
    return [e.payload["task_id"] for e in chat.sent() if e.message_type is MessageType.TASK_START]


def test_create_and_start_in_an_existing_project_is_one_call_without_a_start_question(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    async def test(pool: Any) -> None:
        _operator(monkeypatch)
        await _project(pool)
        chat = _Chat(tmp_path)
        (answer,) = await chat.say("创建并启动", ("looper_task_create", {**_CREATE, "start": True}))
        assert answer["status"] == "ok", answer
        result = answer["result"]
        assert (result["status"], result["started"], "not_started" in result) == ("started", True, False)
        assert _starts(chat) == [result["task_id"]]
        (block,) = chat.turns[0].blocks
        assert block.startswith(f"{_STARTED_HEAD}- 任务：计算器（{result['task_id']}）\n")
        assert START_QUESTION not in block and "还没有开始" not in block
        assert chat.turns[0].created_task_blocks == {}
        assert "do not repeat it" in result["shown_to_user"]

    run_db(test, monkeypatch)


def test_create_and_start_with_a_new_project_asks_once_and_the_confirmation_covers_both(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from looper.db import projects, tasks

    async def test(pool: Any) -> None:
        _operator(monkeypatch)
        await _project(pool)
        chat = _Chat(tmp_path)
        (asked,) = await chat.say("在新项目 Tetris 创建并启动", ("looper_task_create", {**_NEW_PROJECT, "start": True}))
        assert asked["status"] == "needs_confirmation", asked
        assert await projects.find_project_by_name("Tetris", pool=pool) is None
        (question,) = chat.turns[0].blocks
        assert "项目「Tetris」" in question and "/srv/tetris" in question and "「俄罗斯方块」" in question
        assert "并在创建后立即启动它吗" in question
        (done,) = await chat.say("确认", ("looper_confirm", {"confirmation_id": asked["confirmation_id"]}))
        assert done["status"] == "ok", done
        result = done["result"]
        assert (result["status"], result["started"], result["project_created"]) == ("started", True, True)
        assert await projects.find_project_by_name("tetris", pool=pool) is not None
        assert (await tasks.get_task(result["task_id"], pool=pool))["title"] == "俄罗斯方块"
        assert _starts(chat) == [result["task_id"]]
        assert chat.turns[1].blocks[0].startswith(_STARTED_HEAD)
        assert START_QUESTION not in chat.turns[1].blocks[0]

    run_db(test, monkeypatch)


def test_a_call_that_differs_from_the_start_confirmation_creates_and_starts_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from looper.agents.ops import Call
    from looper.agents.ops.tasks import _create, _new_project
    from looper.db import projects

    async def test(pool: Any) -> None:
        _operator(monkeypatch)
        chat = _Chat(tmp_path)
        (asked,) = await chat.say("创建并启动", ("looper_task_create", {**_NEW_PROJECT, "start": True}))
        assert asked["status"] == "needs_confirmation"
        turn, platform = chat.turns[0], chat.ops._platform
        call = Call({**_NEW_PROJECT, "start": True}, turn, platform)
        assert await _new_project(call) is not None and call.confirmation["start_with_project"] is True
        for changed in ({"requirement": "something else"}, {"title": "别的"}, {"work_dir": "/srv/other"},
                        {"project": "Other"}, {"profiles": {"worker": "claude-code/sonnet"}}):
            with pytest.raises(OpError) as refused:
                await _create(Call({**_NEW_PROJECT, "start": True, **changed}, turn, platform,
                                   confirmation=dict(call.confirmation)))
            assert refused.value.code is ErrorCode.INVALID
        assert await pool.fetchval("SELECT count(*) FROM tasks") == 0
        assert await pool.fetchval("SELECT count(*) FROM projects") == 0
        assert _starts(chat) == []

    run_db(test, monkeypatch)


def test_a_project_made_by_someone_else_before_the_confirmation_is_not_started_in(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    async def test(pool: Any) -> None:
        _operator(monkeypatch)
        chat = _Chat(tmp_path)
        (asked,) = await chat.say("创建并启动", ("looper_task_create", {**_NEW_PROJECT, "start": True}))
        assert asked["status"] == "needs_confirmation"
        await _project(pool, "tetris", "/srv/theirs")
        (done,) = await chat.say("确认", ("looper_confirm", {"confirmation_id": asked["confirmation_id"]}))
        assert done["status"] == "ok", done
        result = done["result"]
        assert (result["status"], result["started"], result["project_created"]) == ("ready", False, False)
        assert "confirmed" in result["not_started"]
        assert _starts(chat) == []
        assert chat.turns[1].blocks[0].endswith(START_QUESTION)

    run_db(test, monkeypatch)


@pytest.mark.parametrize("who", [
    "lark direct, not the operator",
    "lark unbound group, the operator's id",
    "lark bound group, another member",
    "lark bound group, bot sender",
    "api client",
])
def test_start_is_ignored_for_anyone_but_the_operators_own_turn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, who: str,
) -> None:
    from looper.agents.ops import API_CHANNEL, Call
    from looper.agents.ops.tasks import _create

    async def test(pool: Any) -> None:
        if who.startswith("lark ") and who != "lark direct, not the operator":
            _operator(monkeypatch)
        await _project(pool)
        if who == "api client":
            envelope = MessageEnvelope.create(source=LARK, target=LARK, message_type=MessageType.USER_MESSAGE,
                                              payload={"text": "x"})
            chat = _Chat(tmp_path)
            turn = Turn(channel=API_CHANNEL, chat="c", message_id=envelope.message_id, envelope=envelope,
                        client_id="client-1", client_name="ci")
            result = await _create(Call({**_CREATE, "start": True}, turn, chat.ops._platform))
            blocks = turn.blocks
        else:
            is_group = "group" in who
            chat = _Chat(tmp_path, group=is_group)
            chat.bound = "bound group" in who and "unbound" not in who
            if "another member" in who:
                chat.sender = "ou_other"
            if "bot sender" in who:
                chat.sender_kind = "bot"
            (answer,) = await chat.say("创建并启动", ("looper_task_create", {**_CREATE, "start": True}))
            assert answer["status"] == "ok", answer
            result, blocks = answer["result"], chat.turns[0].blocks
        assert (result["status"], result["started"]) == ("ready", False)
        assert "operator's own" in result["not_started"]
        assert _starts(chat) == []
        assert blocks[0].endswith(GROUP_START_QUESTION if "group" in who else START_QUESTION)

    run_db(test, monkeypatch)


def test_the_operators_own_api_call_starts_and_a_new_project_never_starts_for_anyone_else(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from looper.agents.ops import API_CHANNEL, Call
    from looper.agents.ops.tasks import _create

    async def test(pool: Any) -> None:
        await _project(pool)
        chat = _Chat(tmp_path)
        envelope = MessageEnvelope.create(source=LARK, target=LARK, message_type=MessageType.USER_MESSAGE,
                                          payload={"text": "x"})
        turn = Turn(channel=API_CHANNEL, chat="c", message_id=envelope.message_id, envelope=envelope)
        result = await _create(Call({**_CREATE, "start": True}, turn, chat.ops._platform))
        assert (result["status"], result["started"]) == ("started", True)
        # A member's turn is refused for a new project as today, start or not: nothing is created.
        envelope = MessageEnvelope.create(source=LARK, target=LARK, message_type=MessageType.USER_MESSAGE,
                                          payload={"text": "x"})
        member = Turn(channel="lark", chat="oc_1", message_id=envelope.message_id, envelope=envelope, sender="ou_2",
                      channel_id="channel-lark", speaker=SpeakerKind.MEMBER)
        chat.ops.begin_turn(member)
        answer = await chat.ops.call("looper_task_create", {**_NEW_PROJECT, "start": True})
        chat.ops.end_turn(member)
        assert _error(answer) == "forbidden"
        assert await pool.fetchval("SELECT count(*) FROM projects WHERE name = 'Tetris'") == 0
        # A direct chat whose sender is not the configured operator: the new project's confirmation does not name the
        # start (as before), and confirming creates the task ready.
        (asked,) = await chat.say("创建并启动", ("looper_task_create", {**_NEW_PROJECT, "start": True}))
        assert asked["status"] == "needs_confirmation" and "立即启动" not in chat.turns[-1].blocks[0]
        (done,) = await chat.say("确认", ("looper_confirm", {"confirmation_id": asked["confirmation_id"]}))
        assert (done["result"]["status"], done["result"]["started"]) == ("ready", False)

    run_db(test, monkeypatch)


@pytest.mark.parametrize("via", ["bound_group_envelope", "operator_group_principal"])
def test_the_operators_own_bound_group_turn_starts_without_group_start_question_or_configuration(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, via: str,
) -> None:
    from looper.agents.chat_scopes import Principal, PrincipalKind, ScopeAudience

    async def test(pool: Any) -> None:
        await _project(pool)
        chat = _Chat(tmp_path, group=True)
        if via == "bound_group_envelope":
            _operator(monkeypatch)
            chat.bound = True
        else:
            chat.principal = Principal(ScopeAudience.OPERATOR, PrincipalKind.PERSON, "scope-1", 1)
        (answer,) = await chat.say("创建并启动", ("looper_task_create", {**_CREATE, "start": True}))
        assert answer["status"] == "ok", answer
        result = answer["result"]
        assert (result["status"], result["started"], "not_started" in result) == ("started", True, False)
        assert _starts(chat) == [result["task_id"]]
        # No private configuration and no redundant start question are appended to the group reply.
        assert chat.turns[0].blocks == []
        assert chat.turns[0].created_task_blocks == {}

    run_db(test, monkeypatch)


def test_bound_group_new_project_with_start_requires_at_most_one_confirmation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    async def test(pool: Any) -> None:
        _operator(monkeypatch)
        await pool.execute(
            "INSERT INTO channel_configs (channel_id, channel_type, display_name, enabled) "
            "VALUES ('channel-lark', 'lark', 'Lark', true) ON CONFLICT (channel_id) DO NOTHING"
        )
        await pool.execute(
            "INSERT INTO manager_chat_bindings (channel_id, chat_id, manager_id) "
            "VALUES ('channel-lark', 'oc_1', 'manager')"
        )
        chat = _Chat(tmp_path, group=True)
        chat.bound = True
        (asked,) = await chat.say("在新项目 Tetris 创建并启动", ("looper_task_create", {**_NEW_PROJECT, "start": True}))
        assert asked["status"] == "needs_confirmation", asked
        assert "并在创建后立即启动它吗" in chat.turns[0].blocks[0]
        (done,) = await chat.say("确认", ("looper_confirm", {"confirmation_id": asked["confirmation_id"]}))
        assert done["status"] == "ok", done
        result = done["result"]
        assert (result["status"], result["started"], result["project_created"]) == ("started", True, True)
        assert _starts(chat) == [result["task_id"]]
        assert all(GROUP_START_QUESTION not in block for block in chat.turns[1].blocks)

    run_db(test, monkeypatch)


def _leads_session(chat: _Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    monkeypatch.setattr(chat.ops, "_session_found_leads", AsyncMock(return_value=True))


def test_the_leads_mark_is_written_before_the_task_starts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from looper.db import tasks

    async def test(pool: Any) -> None:
        _operator(monkeypatch)
        await _project(pool)
        chat = _Chat(tmp_path)
        _leads_session(chat, monkeypatch)
        real, started_when_marked = tasks.mark_untrusted, []

        async def mark(task_id: str, source: str, **kwargs: Any) -> None:
            started_when_marked.append(chat.bus.get_queue("task-router").qsize())
            await real(task_id, source, **kwargs)

        monkeypatch.setattr(tasks, "mark_untrusted", mark)
        (answer,) = await chat.say("创建并启动", ("looper_task_create", {**_CREATE, "start": True}))
        assert answer["status"] == "ok", answer
        task_id = answer["result"]["task_id"]
        assert answer["result"]["started"] is True and _starts(chat) == [task_id]
        assert started_when_marked[0] == 0  # the first mark came before any start was sent
        assert await tasks.untrusted_inputs(task_id, pool=pool) == ("leads",)

    run_db(test, monkeypatch)


def test_a_leads_mark_that_cannot_be_written_leaves_the_created_task_ready(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from looper.db import tasks

    async def test(pool: Any) -> None:
        _operator(monkeypatch)
        await _project(pool)
        chat = _Chat(tmp_path)
        _leads_session(chat, monkeypatch)

        async def broken(task_id: str, source: str, **kwargs: Any) -> None:
            raise RuntimeError("database is down")

        monkeypatch.setattr(tasks, "mark_untrusted", broken)
        (answer,) = await chat.say("创建并启动", ("looper_task_create", {**_CREATE, "start": True}))
        assert _error(answer) == "unavailable"  # as on main, where the same mark fails the call
        assert _starts(chat) == []
        (row,) = await pool.fetch("SELECT status FROM tasks")
        assert row["status"] == "init"

    run_db(test, monkeypatch)


@pytest.mark.parametrize("start", ["absent", "false"])
def test_without_start_the_create_flow_and_texts_are_as_before(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, start: str,
) -> None:
    async def test(pool: Any) -> None:
        _operator(monkeypatch)
        await _project(pool)
        extra = {} if start == "absent" else {"start": False}
        chat = _Chat(tmp_path)
        (answer,) = await chat.say("创建", ("looper_task_create", {**_CREATE, **extra}))
        result = answer["result"]
        assert set(result) == {"task_id", "name", "status", "project", "project_created", "work_dir",
                               "workspace_mode", "shown_to_user"}
        assert result["status"] == "ready" and _starts(chat) == []
        assert result["shown_to_user"] == ("Looper adds the task's configuration and the question whether to start "
                                           "it now after your reply; do not repeat them.")
        (block,) = chat.turns[0].blocks
        assert block.startswith("任务已创建，还没有开始（Ready — not started）：\n") and block.endswith(START_QUESTION)
        assert chat.turns[0].created_task_blocks == {result["task_id"]: block}
        (asked,) = await chat.say("新项目", ("looper_task_create", {**_NEW_PROJECT, **extra}))
        assert asked["status"] == "needs_confirmation"
        assert chat.turns[1].blocks == [
            "需要你确认：\n项目「Tetris」还不存在。要新建这个项目（默认目录 /srv/tetris），并在里面创建任务「俄罗斯方块」吗？\n"
            "也可以改用已有项目：calc（/w）。\n回复「确认」就执行；回复别的就不执行。"]
        (done,) = await chat.say("确认", ("looper_confirm", {"confirmation_id": asked["confirmation_id"]}))
        assert done["result"]["status"] == "ready" and "started" not in done["result"] and _starts(chat) == []
        assert chat.turns[2].blocks[0].endswith(START_QUESTION)

    run_db(test, monkeypatch)


@pytest.mark.parametrize("entry", ["task_create", "task_update", "settings", "schedule_create", "schedule_update"])
def test_manager_tools_refuse_strict_mode_profile_choices(monkeypatch, tmp_path, entry):
    from looper.agents import model_modes, schedules

    async def check(pool):
        project = await _project(pool, work_dir=str(tmp_path))
        await _task(pool, "task-existing", "running", project)
        chosen = model_modes.CLAUDE["explorer"]
        profiles = {"worker": chosen}
        schedule_fields = {"name": "mode-example", "requirement": "Inspect evidence", "cron": "0 9 * * *"}
        if entry == "schedule_update":
            await schedules.create_schedule(project["id"], schedule_fields)
        await model_modes.switch_mode("claude", acknowledge=True)
        await model_modes.update_mode("claude", strict=True)

        tool, args = {
            "task_create": ("looper_task_create", {"project": "calc", "title": "Evidence", "requirement": "Inspect evidence",
                                                 "profiles": profiles}),
            "task_update": ("looper_task_update", {"task_id": "task-existing", "profiles": profiles}),
            "settings": ("looper_settings", {"action": "set", "role": "worker", "values": {"profile": chosen}}),
            "schedule_create": ("looper_schedules", {"action": "create", "project": "calc",
                                                    "fields": {**schedule_fields, "profiles": profiles}}),
            "schedule_update": ("looper_schedules", {"action": "update", "schedule": "mode-example",
                                                    "fields": {"profiles": profiles}}),
        }[entry]
        (answer,) = await _Chat(tmp_path).say("Choose a profile", (tool, args))
        assert _error(answer) == "forbidden", answer
        assert model_modes.CLAUDE["worker"] in answer["error"]["message"]
        assert await pool.fetchval("SELECT selection->>'source' FROM model_mode_refusals") == "role"
        assert await pool.fetchval("SELECT count(*) FROM llm_records") == 0
        assert await pool.fetchval("SELECT count(*) FROM tasks") == 1
        assert await pool.fetchval("SELECT count(*) FROM task_profile_overrides") == 0
        assert await pool.fetchval("SELECT count(*) FROM schedules") == int(entry == "schedule_update")
        assert await pool.fetchval("SELECT count(*) FROM schedule_profile_overrides") == 0
        assert await pool.fetchval("SELECT profile_id FROM agent_setting_layers WHERE role='worker'") == model_modes.CLAUDE["worker"]

    run_db(check, monkeypatch)
