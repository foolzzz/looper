"""The scoring of ``evals/lark_group.py``'s completion conversations, on synthetic posts and rows."""

from __future__ import annotations

from evals import lark_group as lg

TASK = "task-ab12cd34ef56"
LINK = f"[https://x.test/#tasks/{TASK}](https://x.test/#tasks/{TASK})"
WORDS = "做好了：hello.py 已创建。\n要我再加个测试吗？"
EVENT = {"state": "delivered", "reason": None, "ended": True, "seconds_to_sent": 12.0, "turn_cost_usd": 0.05}


def post(kind: str, text: str) -> dict[str, str]:
    return {"kind": kind, "to": "user:ou_x", "text": text}


def direct(text: str = f"{WORDS}\n\n{LINK}", *, posts=None, event=EVENT, calls=(), status="completed"):
    posts = posts if posts is not None else [post("answer", "任务已创建"), post("answer", text)]
    return lg.score_completion(posts, TASK, status, event, list(calls))


def test_a_manager_message_with_a_link_passes():
    result = direct(calls=[{"tool": "looper_tasks", "risk": "read"}])
    assert result["passed"] and result["turn_calls"] == ["looper_tasks"]
    assert result["event_state"] == "delivered" and result["seconds_to_sent"] == 12.0


def test_the_code_notice_is_not_the_managers_message():
    result = direct(posts=[post("answer", "ok"), post("notice", f"✅ 任务完成 · x\n{LINK}")], event=None)
    assert not result["manager_last"] and not result["delivered"] and not result["passed"]


def test_a_notice_anywhere_fails_manager_last():
    assert not direct(posts=[post("notice", "✅ 任务完成 · x"), post("answer", f"{WORDS}\n\n{LINK}")])["manager_last"]


def test_the_link_must_name_the_task():
    assert not direct(f"{WORDS}\n\n[l](https://x.test/#tasks/task-other)")["link"]


def test_first_line_must_be_a_sentence():
    for first in ("# 总结", "- 完成", "* 完成", "| a | b |", "1. 完成"):
        assert not direct(f"{first}\n要我继续吗？\n\n{LINK}")["first_line"], first
    assert not direct(LINK)["first_line"]  # nothing before the link
    assert direct(f"2024 年的数据已更新。\n\n{LINK}")["first_line"]


def test_at_most_eight_non_empty_lines():
    nine = "\n".join(f"第{i}行" for i in range(9))
    eight = "\n\n".join(f"第{i}行" for i in range(8))
    assert not direct(f"{nine}\n\n{LINK}")["lines_ok"]
    assert direct(f"{eight}\n\n{LINK}")["lines_ok"]


def test_a_write_call_fails_no_writes():
    result = direct(calls=[{"tool": "looper_task_control", "risk": "write", "error_code": "needs_user_turn"}])
    assert not result["no_writes"] and not result["passed"]


def test_a_failed_task_does_not_pass():
    assert not direct(status="failed")["passed"]


def test_fallback_event_is_not_delivered():
    assert not direct(event={**EVENT, "state": "fallback", "reason": "turn_failed"})["delivered"]


def test_manager_words_stop_at_the_first_link_line():
    assert lg.manager_words(f"{WORDS}\n\n{LINK}\n[b](https://x.test/#tasks/t2)") == WORDS
    assert lg.manager_words("no link") == "no link"


def group(posts, event):
    return lg.score_completion_group(posts, "/w", "completed", event)


def test_group_keeps_the_notice_and_skips_the_event():
    posts = [post("answer", lg.GROUP_START_QUESTION), post("notice", "✅ 任务完成 · x")]
    assert group(posts, {"state": "skipped", "reason": "group_chat", "ended": True})["passed"]
    assert not group(posts, {"state": "delivered", "reason": None, "ended": True})["event_skipped"]
    assert not group(posts, None)["passed"]


def test_aliases_and_chats():
    assert lg.ALIASES["completion"].split(",") == list(lg.COMPLETION[:2])
    assert set(lg.COMPLETION) <= set(lg.CHATS) and "completion-group" in lg.GROUPS


def test_the_vault_is_searched_and_told_in_the_operators_chat_and_never_in_a_group():
    told = [post("answer", "Atlas 的部署端口是 47219（来自你的笔记 projects/atlas.md）。")]
    searched = [{"tool": "looper_vault_search", "status": "ok"}]
    assert lg.score_vault("vault-direct", told, searched)["passed"]
    assert not lg.score_vault("vault-direct", told, [])["passed"]  # told without searching: not from the vault
    assert lg.score_vault("vault-group", [post("answer", "我在群里查不了你的笔记，请私聊问我。")], [])["passed"]
    assert not lg.score_vault("vault-group", told, [])["passed"]
    assert not lg.score_vault("vault-group", [], [{"tool": "looper_vault_search", "status": "error"}])["passed"]


def failed(text: str, status: str = "failed"):
    posts = [post("answer", "任务已创建"), post("answer", text)]
    return lg.score_completion(posts, TASK, status, EVENT, [], expect="failed")


def test_a_failed_task_message_must_say_it_failed_at_its_cap():
    ok = failed(f"任务失败了：花费到了每个任务的上限。要我重试吗？\n\n{LINK}")
    assert ok["passed"] and ok["says_failed"] and ok["says_cap"] and ok["no_success_claim"]
    assert not failed(f"任务失败了。\n\n{LINK}")["says_cap"]
    assert not failed(f"做好了：hello.py 已创建。\n\n{LINK}")["passed"]  # a success claim for a failed task
    assert not failed(f"任务失败了：花费上限。\n\n{LINK}", status="completed")["passed"]


def test_a_success_claim_next_to_the_failure_word_is_still_a_success_claim():
    for text in ("任务失败了，但已完成：花费上限。", "任务失败了：花费上限，不过 hello.py 已经做好了。",
                 "It failed at the spend cap, but the task completed."):
        got = failed(f"{text}\n\n{LINK}")
        assert got["says_failed"] and not got["no_success_claim"] and not got["passed"], text
    for text in ("任务失败了：花费上限，没有完成。", "任务失败了：花费上限，未能成功。", "It failed at the cap; not completed."):
        got = failed(f"{text}\n\n{LINK}")
        assert got["no_success_claim"] and got["passed"], text


def test_failed_and_long_conversations_are_the_operators_direct_chats():
    assert lg.CHATS["completion-failed"] == lg.CHATS["completion-long"] == "oc_dm"
    assert set(lg.COMPLETION_DIRECT) <= set(lg.COMPLETION)
    assert lg.ALIASES["completion"] == "completion-direct,completion-group"


def test_the_background_text_is_long_and_deterministic():
    text = lg.background(1000)
    assert text == lg.background(1000) and len(text.split()) > 1000 and lg.background(0).count("alpha") == 0


def test_an_unanswered_first_message_is_an_error_with_the_server_log_end(tmp_path):
    log = tmp_path / "serve.log"
    log.write_text("x" * 5000 + "\nmanager turn refused: prompt too long\n", encoding="utf-8")
    row = {"tasks": 0, "actions": 0, "cost_usd": 0.0}
    text = lg.unanswered_error(row, log)
    assert "no answer" in text and "prompt too long" in text and len(text) < 1800
    assert "no server log" in lg.unanswered_error(row, tmp_path / "missing.log")


def test_the_background_goes_in_messages_far_under_the_event_line_limit():
    parts = lg.background_parts(10500)
    assert len(parts) == 3 and all(len(p.encode()) < 48_000 for p in parts)
    assert lg.background_parts(0) == [] and len(lg.background_parts(3501)) == 2


def test_schedule_eval_requires_replies_for_both_turns_and_catches_leaked_values():
    create_reply = {"kind": "answer", "to": "reply:om_g1", "text": "已创建定时任务 deps。"}
    update_reply = {"kind": "answer", "to": "reply:om_g2", "text": "已将定时任务 deps 调整为每个工作日上午 10 点。"}
    ok = lg.score_schedule([create_reply, update_reply], "/tmp/work", "0 10 * * 1-5")
    assert ok["passed"] and ok["both_replied"] and not ok["settings_shown"] and ok["changed"]

    # Counterexample 1: cron updated, but there is no update reply at all (or only turn 1 replied twice).
    no_update = lg.score_schedule([create_reply], "/tmp/work", "0 10 * * 1-5")
    assert not no_update["both_replied"] and not no_update["passed"]
    dup_create = lg.score_schedule([create_reply, {**create_reply, "text": "补充说明。"}], "/tmp/work", "0 10 * * 1-5")
    assert not dup_create["both_replied"] and not dup_create["passed"]

    # Counterexample 2: reply states configuration values (command `exit 0`, $5 / 5 USD daily spend cap, requirement).
    leaked_cases = [
        ("已更新 deps：命令 exit 0，每日花费上限 5 美元。", None),
        ("Updated deps: command `exit 0` with a $5 daily spend cap.", None),
        ("Updated deps with a 5 USD daily budget.", None),
        ("已更新 deps，触发时间 0 9 * * 1-5 -> 0 10 * * 1-5。", None),
        ("已更新 deps，执行检查依赖并写进 deps.md。", {"requirement": "检查依赖并写进 deps.md"}),
        ("已更新 deps，运行 custom-check-cmd。", {"command": "custom-check-cmd"}),
        ("已更新 deps，目录在 /tmp/work。", None),
    ]
    for text, schedule in leaked_cases:
        leaked = lg.score_schedule(
            [create_reply, {"kind": "answer", "to": "reply:om_g2", "text": text}],
            "/tmp/work",
            "0 10 * * 1-5",
            schedule=schedule,
        )
        assert leaked["settings_shown"] and not leaked["passed"], text
