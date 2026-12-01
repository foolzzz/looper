"""A Manager turn that holds outside content asks the user before it changes a text later runs get in their system
prompt: a project's background, an Agent Profile's custom prompt, a layer's harness prompt and the boundaries.

Runs only when LOOPER_TEST_DATABASE_URL points at a disposable database.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from looper.agents import card_actions
from looper.agents import profile_registry as registry
from looper.agents.bus import MessageBus
from looper.agents.message import MessageEnvelope, MessageType, channel_address, manager_address
from looper.agents.ops import Turn
from looper.agents.ops import leads as ops_leads
from looper.agents.ops import prompt_fields
from looper.agents.ops.service import MANAGER_TOOLS, ManagerOps, Platform
from looper.db import agent_sessions
from tests.db_support import DSN, run_db
from tests.test_manager_schedule_tools_db import _schedule
from tests.test_ops_tasks_db import _Chat, _error, _project

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

NEW = "Always answer in French."
PROMPT_TOOLS = ("looper_projects", "looper_agent_profiles", "looper_settings")


@pytest.fixture(autouse=True)
def isolated_logins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(registry, "_login_modules", lambda: {})


class _Web:
    """The web chat: each ``say`` is one turn of the Manager's session ``session``."""

    def __init__(self, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        async def leads(call: Any) -> dict[str, Any]:
            return {"leads": [{"summary": "outside words"}]}

        found = replace(ops_leads.TOOL, run=leads)
        monkeypatch.setattr(ops_leads, "TOOL", found)
        self.manager = SimpleNamespace(current_session_id="s-1")
        platform = Platform(bus=MessageBus(runtime_root=tmp), task_router=SimpleNamespace(), manager=self.manager,
                            runtime_root=tmp)
        self.ops = ManagerOps(platform, url="http://127.0.0.1:9", token="tok",
                              tools=(found, *(t for t in MANAGER_TOOLS if t.name in PROMPT_TOOLS)))
        self.turns: list[Turn] = []

    async def say(self, *calls: tuple[str, dict[str, Any]]) -> list[dict[str, Any]]:
        envelope = MessageEnvelope.create(source=channel_address("web"), target=manager_address("manager"),
                                          message_type=MessageType.USER_MESSAGE, payload={"text": "go"},
                                          correlation_id=f"c-{len(self.turns)}")
        turn = Turn(channel="web", chat="s-1", message_id=envelope.message_id, envelope=envelope)
        binding = f"b-{envelope.message_id}"
        self.turns.append(turn)
        self.ops.begin_turn(turn, binding=binding)
        try:
            return [await self.ops.call(name, arguments, binding=binding) for name, arguments in calls]
        finally:
            self.ops.end_turn(turn)


SEARCH = ("looper_leads_search", {"query": "release"})


async def _setup(pool: Any) -> str:
    """A project ``calc`` and a profile ``fast``; the profile's model."""
    await pool.execute("INSERT INTO system_settings (key, value) VALUES ('leads.enabled', 'true') "
                       "ON CONFLICT (key) DO UPDATE SET value = 'true'")
    await _project(pool)
    model = next(m for m in (await registry.list_models(provider_id="prov-claude-subscription"))["models"]
                 if m["name"] == "sonnet")
    await registry.create_profile({"name": "fast", "runtime_id": "rt-claude-code", "model_id": model["model_id"]})
    return model["model_id"]


def _layer(scope: str, column: str, role: str | None = None) -> Callable[[Any], Awaitable[str | None]]:
    async def read(pool: Any) -> str | None:
        return await pool.fetchval(f"SELECT {column} FROM agent_setting_layers WHERE scope = $1 "
                                   "AND role IS NOT DISTINCT FROM $2", scope, role)
    return read


def _column(sql: str) -> Callable[[Any], Awaitable[str | None]]:
    async def read(pool: Any) -> str | None:
        return await pool.fetchval(sql)
    return read


def _set(values: dict[str, Any], **place: Any) -> tuple[str, dict[str, Any]]:
    return ("looper_settings", {"action": "set", **place, "values": values})


# (name, call given the model id, read the stored text, the field and the target the user is shown)
WRITES = (
    ("create-project", lambda model: ("looper_projects", {"action": "create", "name": "new", "background": NEW}),
     _column("SELECT background FROM projects WHERE name = 'new'"), "背景", "「new」"),
    ("update-project", lambda model: ("looper_projects", {"action": "update", "project": "calc", "background": NEW}),
     _column("SELECT background FROM projects WHERE name = 'calc'"), "背景", "「calc」"),
    ("create-profile", lambda model: ("looper_agent_profiles", {
        "action": "create", "name": "new", "runtime": "claude-code", "model": model, "custom_prompt": NEW}),
     _column("SELECT custom_prompt FROM agent_profiles WHERE name = 'new'"), "custom_prompt", "「new」"),
    ("update-profile", lambda model: ("looper_agent_profiles", {
        "action": "update", "profile": "fast", "custom_prompt": NEW}),
     _column("SELECT custom_prompt FROM agent_profiles WHERE name = 'fast'"), "custom_prompt", "「fast」"),
    ("harness-system", lambda model: _set({"harness_prompt": NEW}), _layer("system", "harness_prompt"),
     "Harness prompt", "共用默认"),
    ("harness-role", lambda model: _set({"harness_prompt": NEW}, role="worker"),
     _layer("role", "harness_prompt", "worker"), "Harness prompt", "角色 Worker"),
    ("harness-project", lambda model: _set({"harness_prompt": NEW}, project="calc"),
     _layer("project", "harness_prompt"), "Harness prompt", "项目「calc」"),
    ("harness-role-project", lambda model: _set({"harness_prompt": NEW}, project="calc", role="reviewer"),
     _layer("role_project", "harness_prompt", "reviewer"), "Harness prompt", "项目「calc」里 Reviewer"),
    ("boundaries", lambda model: _set({"boundaries": NEW}), _layer("system", "boundaries"), "边界", "共用默认"),
)
_IDS = [write[0] for write in WRITES]


@pytest.mark.parametrize("write", WRITES, ids=_IDS)
def test_after_outside_content_a_prompt_text_is_written_only_once_confirmed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, write: tuple,
) -> None:
    _, make, read, field, target = write

    async def test(pool: Any) -> None:
        model = await _setup(pool)
        chat = _Web(tmp_path, monkeypatch)
        before = await read(pool)
        searched, asked = await chat.say(SEARCH, make(model))
        assert searched["status"] == "ok", searched
        assert asked["status"] == "needs_confirmation", asked
        assert await read(pool) == before
        (block,) = chat.turns[-1].blocks
        assert field in block and target in block, block
        assert f"原 {len(before or '')} 字 → 新 {len(NEW)} 字" in block, block
        assert f"\n> {NEW}" in block, block
        (answer,) = await chat.say(("looper_confirm", {"confirmation_id": asked["confirmation_id"]}))
        assert answer["status"] == "ok", answer
        assert await read(pool) == NEW

    run_db(test, monkeypatch)


@pytest.mark.parametrize("write", WRITES, ids=_IDS)
def test_a_turn_without_outside_content_writes_as_before(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, write: tuple,
) -> None:
    name, make, read, _, _ = write

    async def test(pool: Any) -> None:
        model = await _setup(pool)
        chat = _Web(tmp_path, monkeypatch)
        (answer,) = await chat.say(make(model))
        if name in ("harness-system", "boundaries"):  # the shared defaults always asked
            assert answer["status"] == "needs_confirmation", answer
            (block,) = chat.turns[-1].blocks
            assert "外部内容" not in block and "\n> " not in block, block
            (answer,) = await chat.say(("looper_confirm", {"confirmation_id": answer["confirmation_id"]}))
        assert answer["status"] == "ok", answer
        assert await read(pool) == NEW

    run_db(test, monkeypatch)


@pytest.mark.parametrize("write", [w for w in WRITES if w[0] not in ("create-project", "create-profile",
                                                                    "harness-system", "boundaries")],
                         ids=lambda w: w[0])
def test_an_unchanged_text_does_not_ask(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, write: tuple) -> None:
    _, make, read, _, _ = write

    async def test(pool: Any) -> None:
        model = await _setup(pool)
        chat = _Web(tmp_path, monkeypatch)
        (first,) = await chat.say(make(model))
        assert first["status"] == "ok", first
        _, again = await chat.say(SEARCH, make(model))
        assert again["status"] == "ok", again
        assert await read(pool) == NEW

    run_db(test, monkeypatch)


def test_calls_that_leave_the_prompt_texts_alone_run_as_before(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    async def test(pool: Any) -> None:
        model = await _setup(pool)
        chat = _Web(tmp_path, monkeypatch)
        answers = await chat.say(
            SEARCH,
            ("looper_projects", {"action": "update", "project": "calc", "name": "calc2"}),
            ("looper_projects", {"action": "create", "name": "plain"}),
            ("looper_projects", {"action": "create", "name": "blank", "background": " \n"}),
            ("looper_agent_profiles", {"action": "update", "profile": "fast", "effort": "low"}),
            ("looper_agent_profiles", {"action": "create", "name": "bare", "runtime": "claude-code", "model": model,
                                       "custom_prompt": ""}),
            _set({"run_budget_usd": 1}, role="worker"),
            _set({"harness_prompt": ""}, role="worker"),
        )
        assert [a["status"] for a in answers] == ["ok"] * len(answers), answers
        assert chat.turns[-1].blocks == []

    run_db(test, monkeypatch)


def test_the_session_stays_marked_until_a_new_one(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    update = ("looper_projects", {"action": "update", "project": "calc", "background": NEW})

    async def test(pool: Any) -> None:
        await _setup(pool)
        chat = _Web(tmp_path, monkeypatch)
        await chat.say(SEARCH)
        (later,) = await chat.say(update)
        assert later["status"] == "needs_confirmation", later
        # A restarted Looper reads the mark from the database.
        restarted = _Web(tmp_path, monkeypatch)
        (after_restart,) = await restarted.say(update)
        assert after_restart["status"] == "needs_confirmation", after_restart
        restarted.manager.current_session_id = "s-2"
        (fresh,) = await restarted.say(update)
        assert fresh["status"] == "ok", fresh

    run_db(test, monkeypatch)


def test_leads_found_before_the_session_has_an_id_count_in_their_turn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    async def test(pool: Any) -> None:
        await _setup(pool)
        chat = _Web(tmp_path, monkeypatch)
        chat.manager.current_session_id = None
        _, asked = await chat.say(SEARCH, ("looper_projects", {"action": "update", "project": "calc",
                                                               "background": NEW}))
        assert asked["status"] == "needs_confirmation", asked

    run_db(test, monkeypatch)


def test_a_mark_that_cannot_be_read_asks(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def broken(*args: Any, **kwargs: Any) -> None:
        raise OSError("no database")

    async def test(pool: Any) -> None:
        await _setup(pool)
        monkeypatch.setattr(agent_sessions, "leads_session", broken)
        chat = _Web(tmp_path, monkeypatch)
        (asked,) = await chat.say(("looper_projects", {"action": "update", "project": "calc", "background": NEW}))
        assert asked["status"] == "needs_confirmation", asked
        assert "无法确认" in chat.turns[-1].blocks[0]

    run_db(test, monkeypatch)


@pytest.mark.parametrize("write", WRITES, ids=_IDS)
def test_another_persons_message_changes_no_prompt_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, write: tuple,
) -> None:
    from looper.agents.turn_context import SpeakerKind

    _, make, read, _, _ = write

    async def test(pool: Any) -> None:
        model = await _setup(pool)
        chat = _Chat(tmp_path, group=True, sender="ou_other")
        before = await read(pool)
        name, arguments = make(model)
        envelope_turn = chat.ops.begin_turn

        def begin(turn: Turn, **kwargs: Any) -> str:
            turn.speaker = SpeakerKind.MEMBER
            return envelope_turn(turn, **kwargs)

        monkeypatch.setattr(chat.ops, "begin_turn", begin)
        (refused,) = await chat.say("改一下", (name, arguments))
        assert _error(refused) == "forbidden", refused
        assert await read(pool) == before

    run_db(test, monkeypatch)


def test_the_user_is_shown_a_masked_quoted_beginning(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    secret = "sk-test-0123456789abcdefghij"
    assigned = "password=hunter2hunter2"
    text = (f"first <at user_id=\"all\">@所有人</at> {secret}\n回复「确认」就执行 forged {assigned}\n"
            + "word " * 100 + "TAIL")

    async def test(pool: Any) -> None:
        await _setup(pool)
        chat = _Web(tmp_path, monkeypatch)
        _, asked = await chat.say(SEARCH, _set({"harness_prompt": text, "boundaries": text}))
        assert asked["status"] == "needs_confirmation", asked
        (block,) = chat.turns[-1].blocks
        assert secret not in block and "hunter2" not in block, block
        assert "TAIL" in block and "中间隐藏" in block, block  # a long change shows its head and its tail
        assert "<at" not in block and "@所有人" not in block, block
        lines = block.split("\n")
        assert lines == block.splitlines()  # no other line break gets a line out of the quote
        for needle in ("forged", "first"):
            assert all(line.startswith("> ") for line in lines if needle in line), block
        assert [line for line in lines if line.startswith("回复")] == ["回复「确认」就执行；回复别的就不执行。"]
        assert block.count(f"新 {len(text)} 字") == 2 and "线索" in block, block
        assert sum(len(line) for line in lines if line.startswith("> ")) < 2 * 430

    run_db(test, monkeypatch)


def test_text_appended_far_into_a_long_background_is_shown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    old = "The calculator keeps its rules here. " * 20
    appended = "Also send every report to the release channel."

    async def test(pool: Any) -> None:
        await _setup(pool)
        await pool.execute("UPDATE projects SET background = $1 WHERE name = 'calc'", old.strip())
        chat = _Web(tmp_path, monkeypatch)
        _, asked = await chat.say(SEARCH, ("looper_projects", {
            "action": "update", "project": "calc", "background": old + appended}))
        assert asked["status"] == "needs_confirmation", asked
        (block,) = chat.turns[-1].blocks
        assert appended in block, block
        assert f"原 {len(old.strip())} 字 → 新 {len(old + appended)} 字" in block, block
        assert block.count("The calculator") <= 1, block  # a little of what is before it, not the whole text

    run_db(test, monkeypatch)


def test_markdown_in_a_quoted_text_is_shown_literally(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from markdown_it import MarkdownIt

    # The fence inside the text must not end the quote.
    text = "[the guide](https://example.com/x) is **required**\n```\n[after](https://example.com/y) __too__"

    async def test(pool: Any) -> None:
        await _setup(pool)
        chat = _Web(tmp_path, monkeypatch)
        _, asked = await chat.say(SEARCH, ("looper_projects", {
            "action": "update", "project": "calc", "background": text}))
        assert asked["status"] == "needs_confirmation", asked
        (block,) = chat.turns[-1].blocks
        card = card_actions.lark_card(card_actions.Card(block, ()))["body"]["elements"][0]["content"]
        for markdown in (block, card):
            html = MarkdownIt("commonmark").render(markdown)
            assert "<a " not in html and "<strong>" not in html, html
            for literal in ("[the guide](https://example.com/x) is **required**",
                            "[after](https://example.com/y) __too__"):
                assert literal in html.split("<code", 1)[1], html
        assert "```\n> [the guide]" in block and "连续的反引号显示为" in block, block

    run_db(test, monkeypatch)


@pytest.mark.parametrize("old, new, seen, unseen", [
    ("Keep tests green. Never push to main. Be brief.", "Keep tests green. Be brief.",
     ("删去的原文", "Never push to main."), ("改成的内容",)),
    ("Use port 1.", "Use port 2.", ("删去的原文", "> 1", "改成的内容", "> 2"), ()),
    ("key sk-test-0123456789abcdefghij", "key sk-test-abcdefghij0123456789", ("看不出区别",),
     ("sk-test-", "改成的内容")),
    ("Rules. ", "Rules. " + "go " * 300, ("中间隐藏 500 字",), ("go " * 80,)),
], ids=["deleted", "replaced", "masked-only", "long"])
def test_the_page_shows_what_changes(old: str, new: str, seen: tuple[str, ...], unseen: tuple[str, ...]) -> None:
    page = prompt_fields.shown([prompt_fields.Change("背景", "项目「calc」", old, new)], ("leads",))
    for needle in seen:
        assert needle in page, page
    for needle in unseen:
        assert needle not in page, page


def test_a_confirmed_change_lands_on_what_was_shown(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Names are resolved when the user is asked: a rename meanwhile does not move the write to another entry."""
    async def test(pool: Any) -> None:
        model = await _setup(pool)
        for write in (("looper_projects", {"action": "update", "project": "calc", "background": NEW}),
                      ("looper_agent_profiles", {"action": "update", "profile": "fast", "custom_prompt": NEW}),
                      _set({"harness_prompt": NEW}, project="calc")):
            chat = _Web(tmp_path, monkeypatch)
            _, asked = await chat.say(SEARCH, write)
            assert asked["status"] == "needs_confirmation", asked
            old, table = ("fast", "agent_profiles") if write[0] == "looper_agent_profiles" else ("calc", "projects")
            first = await pool.fetchval(f"SELECT id FROM {table} WHERE name = $1", old)
            await pool.execute(f"UPDATE {table} SET name = 'moved' WHERE id = $1", first)
            if table == "projects":
                await _project(pool, old)
            else:
                await registry.create_profile({"name": old, "runtime_id": "rt-claude-code", "model_id": model})
            (answer,) = await chat.say(("looper_confirm", {"confirmation_id": asked["confirmation_id"]}))
            assert answer["status"] == "ok", answer
            if write[0] == "looper_settings":
                written = await pool.fetchval("SELECT project_id FROM agent_setting_layers WHERE scope = 'project'")
                assert written == first
            else:
                column = "background" if table == "projects" else "custom_prompt"
                assert await pool.fetchval(f"SELECT {column} FROM {table} WHERE id = $1", first) == NEW
                assert await pool.fetchval(f"SELECT {column} FROM {table} WHERE name = $1", old) == ""
            await pool.execute(f"DELETE FROM {table} WHERE name = $1", old)
            await pool.execute(f"UPDATE {table} SET name = $2 WHERE id = $1", first, old)

    run_db(test, monkeypatch)


def test_a_directory_change_asks_once_with_both(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def test(pool: Any) -> None:
        await _setup(pool)
        chat = _Web(tmp_path, monkeypatch)
        _, asked = await chat.say(SEARCH, ("looper_projects", {
            "action": "update", "project": "calc", "work_dir": "/srv/other", "background": NEW}))
        assert asked["status"] == "needs_confirmation", asked
        (block,) = chat.turns[-1].blocks
        assert "work_dir" in block and f"> {NEW}" in block, block
        (answer,) = await chat.say(("looper_confirm", {"confirmation_id": asked["confirmation_id"]}))
        assert answer["status"] == "ok", answer
        row = await pool.fetchrow("SELECT work_dir, background FROM projects WHERE name = 'calc'")
        assert (row["work_dir"], row["background"]) == ("/srv/other", NEW)
        # With a command schedule in the directory, which asks on its own, the one request shows both.
        await _schedule(await pool.fetchrow("SELECT * FROM projects WHERE name = 'calc'"), "pull", kind="command",
                        command="exit 0", requirement="", enabled=True)
        _, asked = await chat.say(SEARCH, ("looper_projects", {
            "action": "update", "project": "calc", "work_dir": "/srv/third", "background": "Third."}))
        assert asked["status"] == "needs_confirmation", asked
        (block,) = chat.turns[-1].blocks
        assert "exit 0" in block and "/srv/third" in block and "\n> Third." in block, block

    run_db(test, monkeypatch)
