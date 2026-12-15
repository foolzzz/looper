"""Tests for operator_chat.update_session and ChatSession title/state preference merging."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import api_v1, mobile_auth
from looper.agents.action_levels import ActionLevel
from looper.agents.ops import ErrorCode, OpError
from looper.agents.v1_domains import operator_chat_history as history_domain
from looper.db import chat as db_chat
from looper.db import system_settings as db_system_settings


class _FakeSettingsPool:
    """In-memory stand-in for asyncpg pool backing system_settings queries & transactions."""

    def __init__(self, initial: dict[str, str] | None = None, *, yield_before_write: bool = False) -> None:
        self.store: dict[str, str] = dict(initial or {})
        self.yield_before_write = yield_before_write
        self.transactions = 0

    @asynccontextmanager
    async def acquire(self):
        yield self

    @asynccontextmanager
    async def transaction(self):
        self.transactions += 1
        yield

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, str]]:
        assert "FROM system_settings" in sql
        keys = list(args[0])
        return [{"key": k, "value": self.store[k]} for k in keys if k in self.store]

    async def fetchval(self, sql: str, *args: Any) -> str | None:
        assert "FROM system_settings" in sql
        key = args[0]
        if self.yield_before_write:
            await asyncio.sleep(0)
        return self.store.get(key)

    async def execute(self, sql: str, *args: Any) -> str:
        if "DELETE FROM system_settings" in sql:
            self.store.pop(args[0], None)
            return "DELETE 1"
        if "INSERT INTO system_settings" in sql:
            key, value = args
            if self.yield_before_write:
                await asyncio.sleep(0)
            self.store[key] = value
            return "INSERT 0 1"
        raise AssertionError(f"unexpected SQL: {sql}")


def _fake_server() -> SimpleNamespace:
    return SimpleNamespace(
        _managers=None,
        _task_router=SimpleNamespace(),
        _operator_token=None,
        _thread_owner_elsewhere=AsyncMock(return_value=None),
    )


def test_update_session_operation_contract_and_mobile_guard():
    op = api_v1.find("POST", "/api/v1/operator_chat/update_session")
    assert op is not None
    assert op.operation_id == "operator_chat.update_session"
    assert op.operator_only is True
    assert op.risk == "write"
    assert op.level is ActionLevel.INSIDE
    assert op.request is not None and op.request["additionalProperties"] is False
    assert op.result["additionalProperties"] is False
    assert mobile_auth.is_read_only_allowed(op) is False

    assert api_v1.validate_arguments(op.request, {"session_id": "sess-1", "title": "Sprint Review"}) == {
        "session_id": "sess-1",
        "title": "Sprint Review",
    }
    assert api_v1.validate_arguments(op.request, {"session_id": "sess-1", "title": None}) == {
        "session_id": "sess-1",
        "title": None,
    }
    assert api_v1.validate_arguments(op.request, {"session_id": "sess-1", "state": "archived"}) == {
        "session_id": "sess-1",
        "state": "archived",
    }
    with pytest.raises(OpError):
        api_v1.validate_arguments(op.request, {"session_id": "sess-1", "state": "deleted"})


def test_update_session_rename_archive_restore_clear_title(monkeypatch):
    pool = _FakeSettingsPool()
    monkeypatch.setattr(db_system_settings, "get_pool", lambda: pool)
    op = api_v1.find("POST", "/api/v1/operator_chat/update_session")
    server = _fake_server()

    async def scenario():
        # 1. Rename a legacy web session (trim whitespace).
        renamed = await history_domain.run(
            server, op, {"session_id": "session-legacy-1", "title": "  发布复盘  "}, api_v1.OPERATOR, {},
        )
        api_v1.validate_arguments(op.result, renamed)
        assert renamed["session_id"] == "session-legacy-1"
        assert renamed["title"] == "发布复盘"
        assert renamed["state"] == "active"
        assert renamed["archived_at"] is None
        assert renamed["updated_at"]

        # 2. Archive preserves title and sets archived_at.
        archived = await history_domain.run(
            server, op, {"session_id": "session-legacy-1", "state": "archived"}, api_v1.OPERATOR, {},
        )
        api_v1.validate_arguments(op.result, archived)
        assert archived["title"] == "发布复盘"
        assert archived["state"] == "archived"
        assert archived["archived_at"] is not None
        first_archived_at = archived["archived_at"]

        # 3. Renaming while archived keeps state=archived and original archived_at.
        renamed_archived = await history_domain.run(
            server, op, {"session_id": "session-legacy-1", "title": "发布复盘 v2"}, api_v1.OPERATOR, {},
        )
        assert renamed_archived["title"] == "发布复盘 v2"
        assert renamed_archived["state"] == "archived"
        assert renamed_archived["archived_at"] == first_archived_at

        # 4. Clear custom title with title=None while staying archived.
        cleared = await history_domain.run(
            server, op, {"session_id": "session-legacy-1", "title": None}, api_v1.OPERATOR, {},
        )
        assert cleared["title"] is None
        assert cleared["state"] == "archived"
        assert cleared["archived_at"] == first_archived_at

        # 5. Restore clears archived_at and sets state=active.
        restored = await history_domain.run(
            server, op, {"session_id": "session-legacy-1", "state": "active"}, api_v1.OPERATOR, {},
        )
        assert restored["title"] is None
        assert restored["state"] == "active"
        assert restored["archived_at"] is None

        # Raw stored JSON follows expected structure.
        stored = json.loads(pool.store[history_domain.SESSION_PREFS_KEY])
        assert stored["session-legacy-1"]["state"] == "active"
        assert stored["session-legacy-1"]["title"] is None
        assert pool.transactions == 5

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("arguments", "expected_reason"),
    [
        ({"session_id": "s-1"}, None),
        ({"session_id": "s-1", "title": ""}, "name_empty"),
        ({"session_id": "s-1", "title": "   "}, "name_empty"),
        ({"session_id": "s-1", "title": "a" * 41}, "name_too_long"),
        ({"session_id": "s-1", "title": "bad\x00name"}, "name_invalid_character"),
        ({"session_id": "s-1", "title": "line\u2028break"}, "name_invalid_character"),
        ({"session_id": "s-1", "title": "main"}, "name_reserved"),
        ({"session_id": "s-1", "title": "MAIN"}, "name_reserved"),
        ({"session_id": "s-1", "title": "主会话"}, "name_reserved"),
    ],
)
def test_update_session_rejects_invalid_inputs(monkeypatch, arguments, expected_reason):
    pool = _FakeSettingsPool()
    monkeypatch.setattr(db_system_settings, "get_pool", lambda: pool)
    op = api_v1.find("POST", "/api/v1/operator_chat/update_session")
    server = _fake_server()

    async def scenario():
        with pytest.raises(OpError) as exc_info:
            await history_domain.run(server, op, arguments, api_v1.OPERATOR, {})
        err = exc_info.value
        assert err.code is ErrorCode.INVALID
        if expected_reason is None:
            assert "at least one of title or state is required" in str(err)
        else:
            assert err.field == "title"
            assert err.details == {"reason": expected_reason}
        assert pool.store == {}

    asyncio.run(scenario())


def test_update_session_concurrent_writes_preserve_all_sessions(monkeypatch):
    pool = _FakeSettingsPool(yield_before_write=True)
    monkeypatch.setattr(db_system_settings, "get_pool", lambda: pool)
    op = api_v1.find("POST", "/api/v1/operator_chat/update_session")
    server = _fake_server()

    async def scenario():
        await asyncio.gather(
            *(
                history_domain.run(
                    server,
                    op,
                    {
                        "session_id": f"session-{i}",
                        "title": f"会话 {i}",
                        "state": "archived" if i % 2 == 0 else "active",
                    },
                    api_v1.OPERATOR,
                    {},
                )
                for i in range(12)
            )
        )
        stored = json.loads(pool.store[history_domain.SESSION_PREFS_KEY])
        assert len(stored) == 12
        for i in range(12):
            entry = stored[f"session-{i}"]
            assert entry["title"] == f"会话 {i}"
            assert entry["state"] == ("archived" if i % 2 == 0 else "active")

    asyncio.run(scenario())


def test_sessions_merges_prefs_and_recovers_from_malformed_json(monkeypatch):
    pool = _FakeSettingsPool()
    monkeypatch.setattr(db_system_settings, "get_pool", lambda: pool)
    monkeypatch.setattr(
        db_chat,
        "list_sessions",
        AsyncMock(
            side_effect=lambda **_: [
                {
                    "session_id": "session-web-1",
                    "channel": "web",
                    "first_message_at": "2026-12-15T08:00:00Z",
                    "last_message_at": "2026-12-15T09:00:00Z",
                    "last_role": "user",
                    "last_content": "帮我看下构建日志",
                    "message_count": 3,
                    "client_id": None,
                    "client_name": None,
                },
                {
                    "session_id": "lark:oc_group_1",
                    "channel": "lark",
                    "first_message_at": "2026-12-15T10:00:00Z",
                    "last_message_at": "2026-12-15T11:00:00Z",
                    "last_role": "assistant",
                    "last_content": "已处理完成",
                    "message_count": 5,
                    "client_id": None,
                    "client_name": None,
                },
            ]
        ),
    )

    update_op = api_v1.find("POST", "/api/v1/operator_chat/update_session")
    sessions_op = api_v1.find("POST", "/api/v1/operator_chat/sessions")
    server = _fake_server()

    async def scenario():
        await history_domain.run(
            server,
            update_op,
            {"session_id": "session-web-1", "title": "构建排查", "state": "archived"},
            api_v1.OPERATOR,
            {},
        )
        listed = await history_domain.run(server, sessions_op, {}, api_v1.OPERATOR, {})
        api_v1.validate_arguments(sessions_op.result, listed)
        by_id = {row["session_id"]: row for row in listed["sessions"]}
        assert by_id["session-web-1"]["title"] == "构建排查"
        assert by_id["session-web-1"]["state"] == "archived"
        assert by_id["lark:oc_group_1"]["title"] is None
        assert by_id["lark:oc_group_1"]["state"] == "active"

        # Corrupted JSON degrades safely to defaults on read.
        pool.store[history_domain.SESSION_PREFS_KEY] = "{not-json"
        degraded = await history_domain.run(server, sessions_op, {}, api_v1.OPERATOR, {})
        api_v1.validate_arguments(sessions_op.result, degraded)
        assert all(row["title"] is None and row["state"] == "active" for row in degraded["sessions"])

    asyncio.run(scenario())
