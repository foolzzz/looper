"""The Manager creating, changing and running schedules, and exporting the configuration, on a real PostgreSQL.

A new schedule is disabled, its configuration is shown with the question whether to enable it, and the turn that
created it can neither enable nor run it; a change is made at once and shown before and after, but one raising or
removing a spend cap, one changing what an enabled or queued command schedule runs, enabling or running now waits
for the user's word in the next message; a confirmed Run now
fires it as the dashboard's button does.
The configuration export writes the file, without secrets, into the runtime directory. Each call goes through
``ManagerOps`` in a turn of a Lark chat (``tests.test_ops_tasks_db._Chat``); what changed is read back through the
dashboard's HTTP API. Runs only when LOOPER_TEST_DATABASE_URL points at a disposable database.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from tests.db_support import DSN, run_db
from tests.test_manager_config_tools_db import _ok, _trail
from tests.test_manager_schedule_tools_db import _confirm, _schedule, _starting_state
from tests.test_ops_tasks_db import _Chat, _error, _project

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

TOOL = "looper_schedules"
DEPS = {"name": "deps", "cron": "0 9 * * 1-5", "timezone": "Asia/Shanghai",
        "requirement": "Check the deps and write deps.md."}
SECRET = "sk-test-0123456789"


def _create(**fields: Any) -> tuple[str, dict[str, Any]]:
    return TOOL, {"action": "create", "project": "calc", "fields": {**DEPS, **fields}}


async def _view(name: str) -> dict[str, Any]:
    return next(s for s in (await _ok("POST", "/api/v1/schedule_admin/list", {}))["schedules"] if s["name"] == name)


def _with(chat: _Chat, **platform: Any) -> _Chat:
    """``chat`` whose tools act through a platform with ``platform`` (a scheduler, a runtime directory)."""
    chat.ops._platform = replace(chat.ops._platform, **platform)
    return chat


# --- create ---


def test_changing_only_environment_values_reports_changed_keys_without_values(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    async def test(pool: Any) -> None:
        await _schedule(await _project(pool, work_dir=str(tmp_path)), "pull", enabled=True,
                        kind="command", command="exit 0", requirement="",
                        env={"MODE": "dry-run", "UNCHANGED": "private-unchanged"})
        chat = _Chat(tmp_path)
        arguments = {"action": "update", "schedule": "pull", "fields": {
            "env": {"MODE": "apply", "UNCHANGED": "private-unchanged"}}}
        (changed,) = await chat.say("修改环境变量值", (TOOL, arguments))
        assert changed["status"] == "needs_confirmation", changed
        assert all(value not in chat.turns[-1].blocks[0] for value in
                   ("dry-run", "apply", "private-unchanged"))
        changed = await _confirm(chat, changed)
        assert changed["status"] == "ok", changed
        assert changed["result"]["changed"] == ["env"]
        (block,) = chat.turns[-1].blocks
        line = next(line for line in block.splitlines() if "值已修改" in line)
        assert "MODE" in line and "UNCHANGED" not in line
        assert "没有变化" not in block
        assert all(value not in block for value in ("dry-run", "apply", "private-unchanged"))
        stored = await _view("pull")
        assert stored["enabled"] and stored["env"] == arguments["fields"]["env"]
        (unchanged,) = await chat.say("重复相同修改", (TOOL, arguments))
        assert unchanged["result"]["changed"] == []
        assert "- 没有变化" in chat.turns[-1].blocks[0]

    run_db(test, monkeypatch, timeout=30)


def test_editing_only_the_tail_of_an_enabled_long_command_shows_the_full_change(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    async def test(pool: Any) -> None:
        command = "echo " + "x" * 1994 + "a"
        updated = command[:-1] + "b"
        schedule = await _schedule(await _project(pool, work_dir=str(tmp_path)), "pull", enabled=True,
                                   kind="command", command=command, requirement="")
        chat = _Chat(tmp_path)
        arguments = {"action": "update", "schedule": "pull", "fields": {"command": updated}}

        (changed,) = await chat.say("只修改命令末尾", (TOOL, arguments))
        assert changed["status"] == "needs_confirmation", changed
        assert command in chat.turns[-1].blocks[0] and updated in chat.turns[-1].blocks[0]
        changed = await _confirm(chat, changed)
        assert changed["status"] == "ok", changed
        assert changed["result"]["changed"] == ["command"]
        (block,) = chat.turns[-1].blocks
        assert f"- 命令：\n```\n{command}\n```\n → \n```\n{updated}\n```\n" in block
        assert "没有变化" not in block
        stored = (await _ok("POST", "/api/v1/schedule_admin/get", {
            "schedule_id": schedule["schedule_id"]}))["schedule"]
        assert stored["command"] == updated and stored["enabled"] is True

        (unchanged,) = await chat.say("重复相同修改", (TOOL, arguments))
        assert unchanged["status"] == "ok", unchanged
        assert unchanged["result"]["changed"] == []
        assert "- 没有变化" in chat.turns[-1].blocks[0]

    run_db(test, monkeypatch)


def test_changing_a_command_schedule_shows_the_command_and_alert_settings_before_and_after(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    async def test(pool: Any) -> None:
        await _project(pool, work_dir=str(tmp_path))
        (tmp_path / "pull.env").write_text("TOKEN=synthetic-value\n")
        chat = _Chat(tmp_path)
        (created,) = await chat.say("创建脚本定时任务", (TOOL, {
            "action": "create", "project": "calc", "fields": {
                "name": "pull", "kind": "command", "command": "old", "cron": "* * * * *"}}))
        assert created["status"] == "ok", created
        (changed,) = await chat.say("修改命令和告警", (TOOL, {
            "action": "update", "schedule": "pull", "fields": {
                "command": "new", "env": {"A": "hidden", "B": "hidden"}, "env_file": str(tmp_path / "pull.env"),
                "success_deadline": "08:00", "alert_failures_after": 1,
                "alert_stale_after_seconds": 600, "alert_overlap_after": 0}}))
        assert changed["status"] == "ok", changed
        (block,) = chat.turns[-1].blocks
        assert "- 命令：\n```\nold\n```\n → \n```\nnew\n```\n" in block
        assert "- 环境变量：没有 → A、B" in block
        assert f"- 环境文件：没有 → {tmp_path / 'pull.env'}" in block
        assert "- 最晚成功时间：不设 → 08:00" in block
        assert "连续失败 1 次、长时间没成功 600 秒、连续跳过 0 次（0 为不发）" in block
        assert "hidden" not in block
        assert set(changed["result"]["changed"]) == {
            "command", "env", "env_file", "success_deadline", "alert_policy"}

    run_db(test, monkeypatch)


def test_a_schedule_is_created_disabled_with_its_configuration_and_enabled_only_in_a_later_turn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    async def test(pool: Any) -> None:
        await _project(pool, "calc", str(tmp_path))
        chat = _Chat(tmp_path)
        created, enabled_now, run_now = await chat.say(
            "每个工作日早上 9 点检查依赖", _create(), (TOOL, {"action": "enable", "schedule": "deps"}),
            (TOOL, {"action": "run", "schedule": "deps"}))

        assert created["status"] == "ok" and created["result"]["enabled"] is False, created
        # The user has not seen it yet: neither enabled nor run in the turn that made it.
        for refused in (enabled_now, run_now):
            assert _error(refused) == "conflict" and "was created in this turn" in refused["error"]["message"]
        schedule = await _view("deps")
        assert (schedule["enabled"], schedule["created_via"], schedule["next_fire_at"]) == (False, "manager", None)
        (block,) = chat.turns[0].blocks
        lines = block.split("\n")
        assert lines[:2] == ["定时任务已创建，还没有启用：",
                             f"- 定时任务：deps（{schedule['schedule_id']}），项目 calc"]
        assert lines[2] == "- 时间规则：0 9 * * 1-5（Weekdays at 09:00 (Asia/Shanghai)），时区 Asia/Shanghai"
        assert re.fullmatch(r"- 接下来 3 次：(\d{4}-\d\d-\d\d 09:00 CST、){2}\d{4}-\d\d-\d\d 09:00 CST", lines[3])
        assert lines[4:] == [
            f"- 目录：项目的默认目录（{tmp_path}）", "- 需求：33 字：Check the deps and write deps.md.",
            "- 上一次还在运行时：跳过这次触发；错过的触发：补跑一次", "- 前置检查：没有",
            "- 用户确认：关闭",
            "- 花费上限：每次运行 项目的每任务上限，每天 不限", "- 通知：失败时 → 只在控制台",
            "- 通知格式：运行报告", "- 运行超时：系统默认（不限）", "",
            "要启用吗？回复「启用」就启用，之后按规则无人值守地运行；也可以稍后在 Schedules 页打开它的开关。"]

        (asked,) = await chat.say("启用", (TOOL, {"action": "enable", "schedule": "deps"}))
        assert await _starting_state(pool, schedule["schedule_id"]) == (False, 0)
        enabled = await _confirm(chat, asked)
        assert enabled["status"] == "ok"
        assert (await _view("deps"))["enabled"] is True
        assert await _trail(pool) == [(TOOL, "write", "ok"), (TOOL, "write", "error"), (TOOL, "write", "error"),
                                      (TOOL, "high", "needs_confirmation"), (TOOL, "high", "ok")]

    run_db(test, monkeypatch)


def test_a_schedule_made_in_a_group_chat_shows_only_the_question_whether_to_enable_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """A group's members are not shown the schedule's configuration (directory, requirement, caps): only the
    question; the schedule is created as from a direct chat."""
    from looper.agents.ops.schedules import GROUP_ENABLE_QUESTION

    async def test(pool: Any) -> None:
        await _project(pool, "calc", str(tmp_path))
        chat = _Chat(tmp_path, group=True)
        (created,) = await chat.say("每个工作日早上 9 点检查依赖", _create())

        assert created["status"] == "ok" and created["result"]["enabled"] is False, created
        assert created["result"]["shown_to_user"] == (
            "In this group chat Looper adds only the question whether to enable it after your reply, not the "
            "schedule's configuration; do not repeat the question or list the configuration, and enable it only "
            "when the user answers.")
        assert chat.turns[0].blocks == [GROUP_ENABLE_QUESTION]
        assert (await _view("deps"))["enabled"] is False

    run_db(test, monkeypatch)


def test_a_group_chat_is_shown_no_schedule_settings_when_one_is_changed_enabled_or_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """In a group chat a change, and what enabling, running or raising a cap asks, are one short line each: no
    before and after values, directory, command, requirement or budget, which are the operator's. The change and the
    confirmed enable take effect as from a direct chat."""
    async def test(pool: Any) -> None:
        from looper.agents.channels import chat_routing
        from looper.agents.serve import seed_channel_configs

        await seed_channel_configs(pool)
        await chat_routing.bind_chat("channel-lark", "oc_1", "manager", pool=pool)
        project = await _project(pool, "calc", str(tmp_path))
        await _schedule(project, "nightly", "0 2 * * *", daily_budget_usd=3)
        await _schedule(project, "pull", kind="command", command="exit 0", requirement="")
        await _schedule(project, "push", kind="command", command="exit 0", requirement="", enabled=True)
        chat = _Chat(tmp_path, group=True)
        private = (str(tmp_path), "Look at the alerts.", "exit 0", "exit 7", "$", "→")

        (changed,) = await chat.say("改成每天 10 点", (TOOL, {"action": "update", "schedule": "nightly",
                                                              "fields": {"cron": "0 10 * * *"}}))
        assert changed["status"] == "ok", changed
        assert changed["result"]["shown_to_user"] == (
            "In this group chat Looper adds only one line after your reply: which settings changed (their names, "
            "not their values) and whether the schedule is enabled; do not repeat it or list the values.")
        assert chat.turns[-1].blocks == ["已修改定时任务「nightly」（项目 calc）：时间规则。它现在是停用的。"]
        assert (await _view("nightly"))["cron"] == "0 10 * * *"

        (asked,) = await chat.say("每日上限提到 5 美元", (TOOL, {"action": "update", "schedule": "nightly",
                                                               "fields": {"daily_budget_usd": 5}}))
        assert asked["status"] == "needs_confirmation", asked
        (block,) = chat.turns[-1].blocks
        assert "\n要修改定时任务「nightly」（项目 calc）吗？\n这会提高（或取消）它的花费上限。\n" in block
        assert await _confirm(chat, asked) and chat.turns[-1].blocks == [
            "已修改定时任务「nightly」（项目 calc）：每日花费上限。它现在是停用的。"]
        assert (await _view("nightly"))["daily_budget_usd"] == 5.0

        (asked,) = await chat.say("启用", (TOOL, {"action": "enable", "schedule": "nightly"}))
        (block,) = chat.turns[-1].blocks
        assert "要启用定时任务「nightly」（项目 calc）吗？启用后它按规则无人值守地运行。" in block
        assert (await _confirm(chat, asked))["status"] == "ok" and (await _view("nightly"))["enabled"] is True

        for action, question in (("enable", "要启用定时任务「pull」（项目 calc）吗？启用后它按规则无人值守地运行。"),
                                 ("run", "要现在运行定时任务「pull」（项目 calc）一次吗？")):
            (asked,) = await chat.say(action, (TOOL, {"action": action, "schedule": "pull"}))
            assert asked["status"] == "needs_confirmation", asked
            (block,) = chat.turns[-1].blocks
            assert question in block
        (asked,) = await chat.say("改命令", (TOOL, {"action": "update", "schedule": "push",
                                                   "fields": {"command": "exit 7"}}))
        assert asked["status"] == "needs_confirmation", asked
        (block,) = chat.turns[-1].blocks
        assert "\n要修改定时任务「push」（项目 calc）吗？\n它已启用：之后的运行都按修改后的设置无人值守地执行" in block
        for block in (block for turn in chat.turns for block in turn.blocks):
            assert not any(word in block for word in private), block

    run_db(test, monkeypatch)


def test_user_gates_are_configured_listed_changed_and_shown_before_enabling(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    async def test(pool: Any) -> None:
        await _project(pool, "calc", str(tmp_path))
        chat = _Chat(tmp_path)
        (created,) = await chat.say("创建允许用户确认的定时任务", _create(user_gates="on"))
        assert created["status"] == "ok", created
        assert created["result"]["schedule"]["user_gates"] == "on"
        assert "- 用户确认：开启" in chat.turns[-1].blocks[0]
        (listed,) = await chat.say("列出定时任务", (TOOL, {"action": "list"}))
        assert listed["result"]["schedules"][0]["user_gates"] == "on"
        (got,) = await chat.say("查看定时任务", (TOOL, {"action": "get", "schedule": "deps"}))
        assert got["result"]["schedule"]["user_gates"] == "on"
        (changed,) = await chat.say("关闭用户确认", (TOOL, {
            "action": "update", "schedule": "deps", "fields": {"user_gates": "off"}}))
        assert changed["status"] == "ok", changed
        assert changed["result"]["changed"] == ["user_gates"]
        assert "- 用户确认：开启 → 关闭" in chat.turns[-1].blocks[0]
        assert (await _view("deps"))["user_gates"] == "off"
        await chat.say("开启用户确认", (TOOL, {
            "action": "update", "schedule": "deps", "fields": {"user_gates": "on"}}))
        (asked,) = await chat.say("启用", (TOOL, {"action": "enable", "schedule": "deps"}))
        assert asked["status"] == "needs_confirmation", asked
        assert "- 用户确认：开启" in chat.turns[-1].blocks[0]
        enabled = await _confirm(chat, asked)
        assert enabled["status"] == "ok", enabled
        assert enabled["result"]["schedule"]["user_gates"] == "on"
        assert (await _view("deps"))["user_gates"] == "on"

    run_db(test, monkeypatch)


@pytest.mark.parametrize("action", ["enable", "run"])
def test_a_schedule_created_this_turn_cannot_start_or_leave_a_pending_confirmation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, action: str,
) -> None:
    """The creation's configuration must reach the user before a start can even ask for confirmation."""
    async def test(pool: Any) -> None:
        await _project(pool, "calc", str(tmp_path))
        chat = _Chat(tmp_path)
        created, refused = await chat.say("建好并启用或运行", _create(), (TOOL, {"action": action, "schedule": "deps"}))
        assert created["status"] == "ok", created
        assert _error(refused) == "conflict" and "was created in this turn" in refused["error"]["message"]
        sid = (await _view("deps"))["schedule_id"]
        assert await _starting_state(pool, sid) == (False, 0)
        (block,) = chat.turns[-1].blocks
        assert block.startswith("定时任务已创建，还没有启用：")
        assert await pool.fetchval("SELECT count(*) FROM manager_actions WHERE confirmation_id IS NOT NULL") == 0

        # No id was issued, and the next message carries no pending-confirmation note.
        (missing,) = await chat.say("确认", ("looper_confirm", {"confirmation_id": "c-not-issued"}))
        assert _error(missing) == "not_found" and chat.notes[-1] == ""
        assert await _starting_state(pool, sid) == (False, 0)
        assert await _trail(pool) == [(TOOL, "write", "ok"), (TOOL, "write", "error"),
                                      ("looper_confirm", "high", "error")]

    run_db(test, monkeypatch)


def test_creating_takes_every_setting_the_dashboard_takes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        await _project(pool, "calc", str(tmp_path))
        await pool.execute("INSERT INTO agent_profiles (id, name, runtime_id, model_id) VALUES "
                           "('agent-sonnet', 'claude-code/sonnet', 'rt-claude-code', (SELECT id FROM llm_models WHERE provider_id = 'prov-claude-subscription' AND name = 'sonnet'))")
        chat = _Chat(tmp_path)
        (created,) = await chat.say("建定时任务", _create(
            overlap="parallel", max_parallel_runs=2, catch_up="skip", run_timeout_seconds=1800, run_budget_usd=1.5,
            daily_budget_usd=3, gate_command="./new-items", gate_timeout_seconds=30, notify="always",
            profiles={"worker": "claude-code/sonnet"}, task_limits={"worker": 2}, work_dir=str(tmp_path)))

        assert created["status"] == "ok", created
        schedule = await _view("deps")
        assert {k: schedule[k] for k in ("overlap", "max_parallel_runs", "catch_up", "run_timeout_seconds",
                                         "run_budget_usd", "daily_budget_usd", "gate_command",
                                         "gate_timeout_seconds", "notify", "profile_overrides", "task_limits",
                                         "work_dir")} == {
            "overlap": "parallel", "max_parallel_runs": 2, "catch_up": "skip", "run_timeout_seconds": 1800,
            "run_budget_usd": 1.5, "daily_budget_usd": 3.0, "gate_command": "./new-items", "gate_timeout_seconds": 30,
            "notify": "always", "profile_overrides": {"worker": "agent-sonnet"},
            "task_limits": {"worker": 2, "reviewer": None}, "work_dir": str(tmp_path)}
        (block,) = chat.turns[0].blocks
        for line in (f"- 目录：{tmp_path}", "- 上一次还在运行时：并行运行，最多 2 个同时运行；错过的触发：跳过",
                     "- 前置检查：`./new-items`", "- 花费上限：每次运行 $1.5，每天 $3", "- 通知：每次运行 → 只在控制台",
                     "- 运行超时：1800 秒", "- Agent Profile：worker：claude-code/sonnet", "- 每次运行的任务并发：worker 2"):
            assert line in block.split("\n"), (line, block)

    run_db(test, monkeypatch)


@pytest.mark.parametrize("allowed", [True, False], ids=["allowed", "not-allowed"])
def test_a_schedule_made_from_a_lark_chat_tells_whoever_asked_when_the_allowlist_lets_them(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, allowed: bool,
) -> None:
    async def test(pool: Any) -> None:
        from looper.agents.serve import seed_channel_configs

        await _project(pool, "calc", str(tmp_path))
        await seed_channel_configs(pool)
        sender = "ou_0123456789abcdef"
        await pool.execute("UPDATE channel_configs SET config = config || $1::jsonb WHERE channel_id = 'channel-lark'",
                           json.dumps({"allowed_open_ids": [sender if allowed else "ou_someone0else"]}))
        chat = _Chat(tmp_path, sender=sender)
        (created,) = await chat.say("建定时任务", _create())

        assert created["status"] == "ok", created
        target = (await _view("deps"))["notify_target"]
        assert target == ({"channel": "lark", "chat": sender} if allowed else None)
        (block,) = chat.turns[0].blocks
        assert (f"- 通知：失败时 → 飞书 · {sender}" if allowed else "- 通知：失败时 → 只在控制台") in block

    run_db(test, monkeypatch)


@pytest.mark.parametrize(("arguments", "code", "message"), [
    ({"action": "create", "fields": DEPS}, "invalid", "project is required for action create"),
    ({"action": "create", "project": "nope", "fields": DEPS}, "not_found", "no project named 'nope'"),
    ({"action": "create", "project": "calc"}, "invalid", "fields is required for action create"),
    ({"action": "create", "project": "calc", "fields": {**DEPS, "cron": "*/3 * * * *"}}, "invalid",
     "fires 3 minutes apart"),
    ({"action": "create", "project": "calc", "fields": {**DEPS, "enabled": True}}, "invalid",
     "fields has an unknown key 'enabled'"),
    ({"action": "create", "project": "calc", "fields": {**DEPS, "name": "Nightly"}}, "conflict",
     "this project already has a schedule named 'Nightly'"),
    ({"action": "create", "project": "calc", "fields": {**DEPS, "task_limits": {"planner": 2}}}, "invalid",
     "task_limits: one Planner runs a task"),
])
def test_a_schedule_is_not_created_when_the_dashboard_would_refuse_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, arguments: dict[str, Any], code: str, message: str,
) -> None:
    async def test(pool: Any) -> None:
        await _schedule(await _project(pool, "calc", str(tmp_path)), "nightly")
        chat = _Chat(tmp_path)
        (answer,) = await chat.say("建定时任务", (TOOL, arguments))

        assert _error(answer) == code and message in answer["error"]["message"], answer
        assert chat.turns[0].blocks == []
        assert await pool.fetchval("SELECT count(*) FROM schedules") == 1

    run_db(test, monkeypatch)


# --- update ---


def test_a_change_is_made_at_once_and_shown_before_and_after(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        await _schedule(await _project(pool, "calc", str(tmp_path)), "nightly", "0 2 * * *", enabled=True,
                        daily_budget_usd=3)
        chat = _Chat(tmp_path)
        (changed,) = await chat.say("改成每天 10 点，并行跑两个，Worker 并发 2，每日上限降到 1 美元", (TOOL, {
            "action": "update", "schedule": "nightly", "fields": {
                "cron": "0 10 * * *", "overlap": "parallel", "max_parallel_runs": 2, "task_limits": {"worker": 2},
                "daily_budget_usd": 1}}))

        assert changed["status"] == "ok", changed
        assert changed["result"]["changed"] == ["cron", "overlap", "max_parallel_runs", "daily_budget_usd",
                                                "task_limits"]
        schedule = await _view("nightly")
        assert (schedule["cron"], schedule["overlap"], schedule["max_parallel_runs"], schedule["daily_budget_usd"],
                schedule["task_limits"], schedule["enabled"]) == (
            "0 10 * * *", "parallel", 2, 1.0, {"worker": 2, "reviewer": None}, True)
        (block,) = chat.turns[0].blocks
        lines = block.split("\n")
        assert lines[:6] == [
            "已修改定时任务「nightly」（项目 calc）：",
            "- 时间规则：0 2 * * *（Daily at 02:00 (America/Los_Angeles)） → 0 10 * * *（Daily at 10:00 "
            "(America/Los_Angeles)）",
            "- 上一次还在运行时：跳过这次触发 → 并行运行", "- 同时运行的上限：3 → 2", "- 每日花费上限：$3 → $1",
            "- 每次运行的任务并发：按角色的默认值 → worker 2"]
        assert lines[6].startswith("- 接下来 3 次：") and lines[7] == "它现在已启用。"
        assert await _trail(pool) == [(TOOL, "write", "ok")]

    run_db(test, monkeypatch)


@pytest.mark.parametrize(("before", "after", "line"), [
    ({"daily_budget_usd": 3}, {"daily_budget_usd": 5}, "- 每日花费上限：$3 → $5"),
    ({"daily_budget_usd": 3}, {"daily_budget_usd": None}, "- 每日花费上限：$3 → 不限"),
    ({"run_budget_usd": 1}, {"run_budget_usd": 2}, "- 每次运行的花费上限：$1 → $2"),
])
def test_raising_or_removing_a_spend_cap_waits_for_the_users_word_in_the_next_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, before: dict[str, Any], after: dict[str, Any], line: str,
) -> None:
    async def test(pool: Any) -> None:
        await _schedule(await _project(pool, "calc", str(tmp_path)), "nightly", **before)
        (key, value), = after.items()
        update = (TOOL, {"action": "update", "schedule": "nightly", "fields": after})
        chat = _Chat(tmp_path)

        (asked,) = await chat.say("提高上限", update)
        assert asked["status"] == "needs_confirmation", asked
        (block,) = chat.turns[0].blocks
        assert block == (f"需要你确认：\n要修改定时任务「nightly」（项目 calc）吗？\n{line}\n这会提高（或取消）它的花费上限。\n"
                         "回复「确认」就执行；回复别的就不执行。")
        assert (await _view("nightly"))[key] == next(iter(before.values()))
        assert await chat.say("算了") == []  # not confirmed: it lapses
        assert (await _view("nightly"))[key] == next(iter(before.values()))

        (again,) = await chat.say("还是提高吧", update)
        (done,) = await chat.say("确认", ("looper_confirm", {"confirmation_id": again["confirmation_id"]}))
        assert done["status"] == "ok", done
        assert (await _view("nightly"))[key] == value
        assert await _trail(pool) == [(TOOL, "high", "needs_confirmation"), (TOOL, "high", "needs_confirmation"),
                                      (TOOL, "high", "ok")]

    run_db(test, monkeypatch)


@pytest.mark.parametrize(("before", "after"), [
    ({"daily_budget_usd": 3}, {"daily_budget_usd": 1}),  # lowered
    ({}, {"daily_budget_usd": 2}),  # a cap where there was none
    ({}, {"run_budget_usd": None}),  # none removed: nothing rises
], ids=["lowered", "added", "none-removed"])
def test_a_spend_cap_lowered_or_added_changes_at_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, before: dict[str, Any], after: dict[str, Any],
) -> None:
    async def test(pool: Any) -> None:
        await _schedule(await _project(pool, "calc", str(tmp_path)), "nightly", **before)
        (answer,) = await _Chat(tmp_path).say("改上限", (TOOL, {"action": "update", "schedule": "nightly",
                                                               "fields": after}))
        assert answer["status"] == "ok", answer
        (key, value), = after.items()
        assert (await _view("nightly"))[key] == value

    run_db(test, monkeypatch)


@pytest.mark.parametrize(("project_cap", "fields", "asks"), [
    (5, {"run_budget_usd": 100}, True),  # null is the project's cap: $100 raises it
    (5, {"run_budget_usd": 3}, False),  # below the project's cap
    (5, {"run_budget_usd": 5}, False),
    (None, {"run_budget_usd": 100}, False),  # the project has none either: any value is a decrease
], ids=["above-project", "below-project", "equal-project", "no-project-cap"])
def test_a_run_cap_the_schedule_does_not_set_is_the_projects_when_raising_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, project_cap: float | None, fields: dict[str, Any], asks: bool,
) -> None:
    async def test(pool: Any) -> None:
        project = await _project(pool, "calc", str(tmp_path))
        await pool.execute("UPDATE projects SET task_budget_usd = $1 WHERE id = $2", project_cap, project["id"])
        await _schedule(project, "nightly")
        (answer,) = await _Chat(tmp_path).say("改上限", (TOOL, {"action": "update", "schedule": "nightly",
                                                               "fields": fields}))
        assert answer["status"] == ("needs_confirmation" if asks else "ok"), answer
        assert (await _view("nightly"))["run_budget_usd"] == (None if asks else fields["run_budget_usd"])

    run_db(test, monkeypatch)


def test_a_change_the_dashboard_would_refuse_is_refused_before_anything_is_asked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    async def test(pool: Any) -> None:
        await _schedule(await _project(pool, "calc", str(tmp_path)), "nightly", daily_budget_usd=3)
        chat = _Chat(tmp_path)
        (answer,) = await chat.say("每 3 分钟跑一次，上限 5 美元", (TOOL, {
            "action": "update", "schedule": "nightly", "fields": {"cron": "*/3 * * * *", "daily_budget_usd": 5}}))

        assert _error(answer) == "invalid" and "fires 3 minutes apart" in answer["error"]["message"], answer
        assert chat.turns[0].blocks == []
        assert (await _view("nightly"))["cron"] == "0 9 * * 1-5"

    run_db(test, monkeypatch)


# --- run ---


@pytest.mark.parametrize(("fields", "status"), [({}, "running"), ({"gate_command": "sleep 5"}, "gating")],
                         ids=["task", "gate"])
def test_run_now_fires_the_schedule_once_as_the_dashboards_button_does(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fields: dict[str, Any], status: str,
) -> None:
    async def test(pool: Any) -> None:
        from looper.agents.scheduler import Scheduler

        await _schedule(await _project(pool, "calc", str(tmp_path)), "nightly", **fields)  # disabled: it runs too
        chat = _Chat(tmp_path)
        scheduler = Scheduler(bus=chat.bus)
        _with(chat, scheduler=scheduler)
        try:
            (asked,) = await chat.say("现在跑一次 nightly", (TOOL, {"action": "run", "schedule": "nightly"}))
            assert await _starting_state(pool, (await _view("nightly"))["schedule_id"]) == (False, 0)
            ran = await _confirm(chat, asked)
        finally:
            await scheduler.stop()

        assert ran["status"] == "ok", ran
        assert ran["result"]["run"]["status"] == status and ran["result"]["run"]["trigger"] == "manual"
        runs = (await _ok("POST", "/api/v1/schedule_admin/runs", {"schedule_id": (await _view('nightly'))['schedule_id']}))["runs"]
        assert [(r["status"], r["trigger"]) for r in runs] == [(status, "manual")]
        assert ((await _view("nightly"))["enabled"], (await _view("nightly"))["next_fire_at"]) == (False, None)
        assert await _trail(pool) == [(TOOL, "high", "needs_confirmation"), (TOOL, "high", "ok")]

    run_db(test, monkeypatch)


def test_run_now_without_a_scheduler_is_unavailable(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        await _schedule(await _project(pool, "calc", str(tmp_path)), "nightly")
        chat = _Chat(tmp_path)
        (asked,) = await chat.say("跑一次", (TOOL, {"action": "run", "schedule": "nightly"}))
        assert await pool.fetchval("SELECT count(*) FROM schedule_runs") == 0
        answer = await _confirm(chat, asked)
        assert _error(answer) == "unavailable" and "runs no scheduler" in answer["error"]["message"]
        assert await pool.fetchval("SELECT count(*) FROM schedule_runs") == 0
        assert await _trail(pool) == [(TOOL, "high", "needs_confirmation"), (TOOL, "high", "error")]

    run_db(test, monkeypatch)


@pytest.mark.parametrize("arguments", [
    {"action": "create", "project": "calc", "fields": DEPS},
    {"action": "update", "schedule": "nightly", "fields": {"cron": "0 10 * * *"}},
    {"action": "enable", "schedule": "nightly"},
    {"action": "run", "schedule": "nightly"},
], ids=["create", "update", "enable", "run"])
def test_a_turn_claude_runs_on_its_own_creates_changes_and_runs_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, arguments: dict[str, Any],
) -> None:
    async def test(pool: Any) -> None:
        await _schedule(await _project(pool, "calc", str(tmp_path)), "nightly")
        chat = _Chat(tmp_path)
        answer = await chat.ops.call(TOOL, arguments)
        assert _error(answer) == "needs_user_turn"
        assert [tuple(r) for r in await pool.fetch("SELECT name, cron FROM schedules")] == [("nightly", "0 9 * * 1-5")]
        assert await pool.fetchval("SELECT count(*) FROM schedule_runs") == 0
        assert (await _view("nightly"))["enabled"] is False
        assert await _trail(pool) == [(TOOL, "write", "error")]

    run_db(test, monkeypatch)


# --- looper_config_export ---


def test_the_configuration_is_exported_into_the_runtime_directory_without_secrets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    async def test(pool: Any) -> None:
        await _ok("POST", "/api/v1/provider_accounts/create", {"name": "keyed", "vendor_type": "custom", "api_key": SECRET, "endpoints": [
            {"protocol": "anthropic-messages", "base_url": "https://api.example.test"}]})
        await _schedule(await _project(pool, "calc", str(tmp_path)), "nightly", enabled=True)
        runtime = tmp_path / "runtime"
        chat = _with(_Chat(tmp_path), runtime_root=runtime)

        (answer,) = await chat.say("把配置导出来，包括项目", ("looper_config_export", {"include_projects": True}))

        assert answer["status"] == "ok", answer
        result = answer["result"]
        path = Path(result["path"])
        assert path.parent == runtime / "exports" and path.name.startswith("looper-config-")
        text = path.read_text()
        assert SECRET not in text
        data = json.loads(text)
        assert data["format"] == result["format"] == "looper-config/v5" and data["secrets"] == "omitted"
        (project,) = data["projects"]
        assert [s["name"] for s in project["schedules"]] == ["nightly"]
        assert result["counts"]["schedules"] == 1 and result["secrets_left_out"] >= 1
        assert result["bytes"] == path.stat().st_size
        # A read: Claude's own turns may export too, and the trail keeps no result.
        assert (await chat.ops.call("looper_config_export", {}))["status"] == "ok"
        assert len(list((runtime / "exports").iterdir())) == 2
        assert await _trail(pool) == [("looper_config_export", "read", "ok")] * 2
        assert await pool.fetchval("SELECT count(*) FROM manager_actions WHERE result IS NOT NULL") == 0

    run_db(test, monkeypatch)


def test_without_projects_the_export_leaves_them_and_their_schedules_out(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    async def test(pool: Any) -> None:
        await _schedule(await _project(pool, "calc", str(tmp_path)), "nightly")
        chat = _with(_Chat(tmp_path), runtime_root=tmp_path / "runtime")
        (answer,) = await chat.say("导出配置", ("looper_config_export", {}))
        data = json.loads(Path(answer["result"]["path"]).read_text())
        assert "projects" not in data and "schedules" not in answer["result"]["counts"]
        assert datetime.fromisoformat(data["exported_at"])

    run_db(test, monkeypatch)


@pytest.mark.parametrize(("arguments", "runtime", "code"), [
    ({"include_secrets": True}, True, "forbidden"),
    ({"path": "/etc/looper.json"}, True, "invalid"),
    ({}, False, "unavailable"),
], ids=["secrets", "path", "no-runtime-directory"])
def test_the_export_takes_neither_secrets_nor_a_path_and_needs_a_runtime_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, arguments: dict[str, Any], runtime: bool, code: str,
) -> None:
    async def test(pool: Any) -> None:
        chat = _Chat(tmp_path)
        if runtime:
            _with(chat, runtime_root=tmp_path / "runtime")
        (answer,) = await chat.say("导出配置", ("looper_config_export", arguments))
        assert _error(answer) == code, answer
        assert not (tmp_path / "runtime" / "exports").exists() or not list((tmp_path / "runtime" / "exports").iterdir())

    run_db(test, monkeypatch)
