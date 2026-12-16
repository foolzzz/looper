"""Tests for session forking, isolated background OAuth pool login, and per-session account pinning."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from looper.agents import account_pool, api_v1, mobile_auth
from looper.agents.action_levels import ActionLevel
from looper.agents.ops import ErrorCode, OpError
from looper.agents.v1_domains import operator_chat_history as history_domain
from looper.agents.v1_domains import provider_pool as pool_domain
from looper.db import chat as db_chat
from looper.db import managers as db_managers
from looper.db import operator_sessions as db_operator_sessions
from looper.db import profile_registry as db_registry
from looper.db import provider_pool as db_pool


@pytest.fixture(autouse=True)
def _reset_pool_state():
    account_pool.reset_locks()
    yield
    account_pool.reset_locks()


def test_fork_session_operation_contract_and_mobile_guard():
    op = api_v1.find("POST", "/api/v1/operator_chat/fork_session")
    assert op is not None
    assert op.operation_id == "operator_chat.fork_session"
    assert op.operator_only is True
    assert op.level is ActionLevel.INSIDE
    assert op.risk == "write"
    assert op.request is not None and op.request["additionalProperties"] is False
    assert op.result["additionalProperties"] is False
    assert mobile_auth.is_read_only_allowed(op) is False

    assert api_v1.validate_arguments(op.request, {"session_id": "sess-1"}) == {"session_id": "sess-1"}
    assert api_v1.validate_arguments(
        op.request,
        {"session_id": "sess-1", "manager": "researcher", "up_to_message_id": 12, "title": "Branch A"},
    )["up_to_message_id"] == 12
    assert api_v1.validate_arguments(
        op.request,
        {"session_id": "sess-1", "up_to_message_id": "msg-2"},
    )["up_to_message_id"] == "msg-2"


class _FakeChatPool:
    """Minimal in-memory stand-in for asyncpg pool/connection supporting copy_session_messages."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = [dict(r) for r in rows]
        self._next_id = max((r["id"] for r in self.rows), default=0) + 1

    def is_in_transaction(self) -> bool:
        return False

    @asynccontextmanager
    async def transaction(self):
        yield

    @asynccontextmanager
    async def acquire(self):
        yield self

    async def fetchval(self, sql: str, *args: Any) -> Any:
        if "SELECT id FROM chat_messages" in sql:
            sid, mid = args
            for row in self.rows:
                if row["session_id"] == sid and row["message_id"] == mid:
                    return row["id"]
            return None
        raise AssertionError(f"unexpected fetchval: {sql}")

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        assert "FROM chat_messages" in sql
        sid, cutoff_id, limit = args
        matched = [
            row for row in self.rows
            if row["session_id"] == sid and (cutoff_id is None or row["id"] <= cutoff_id)
        ]
        matched.sort(key=lambda r: r["id"], reverse=True)
        newest = matched[:limit]
        newest.reverse()
        return [
            {
                "message_id": r["message_id"],
                "role": r["role"],
                "content": r["content"],
                "channel": r["channel"],
                "created_at": r["created_at"],
                "delivery_failure": r.get("delivery_failure"),
                "delivery_error": r.get("delivery_error"),
            }
            for r in newest
        ]

    async def execute(self, sql: str, *args: Any) -> str:
        assert "INSERT INTO chat_messages" in sql
        sid, mid, role, content, channel, created_at, delivery_failure, delivery_error = args
        self.rows.append({
            "id": self._next_id,
            "session_id": sid,
            "message_id": mid,
            "role": role,
            "content": content,
            "channel": channel,
            "created_at": created_at,
            "delivery_failure": delivery_failure,
            "delivery_error": delivery_error,
        })
        self._next_id += 1
        return "INSERT 0 1"


def test_copy_session_messages_respects_cutoff_cap_and_order():
    now = datetime(2026, 12, 15, 0, 0, tzinfo=timezone.utc)
    source_rows = [
        {
            "id": idx,
            "session_id": "src-1",
            "message_id": f"m-{idx}",
            "role": "user" if idx % 2 == 1 else "assistant",
            "content": f"message {idx}",
            "channel": "web",
            "created_at": now + timedelta(seconds=idx),
        }
        for idx in range(1, 215)
    ]
    pool = _FakeChatPool(source_rows)

    async def scenario():
        # Copy up to a specific string message_id
        copied_str = await db_chat.copy_session_messages("src-1", "dst-str", up_to_message_id="m-3", pool=pool)
        assert copied_str == 3
        dst_str = [r for r in pool.rows if r["session_id"] == "dst-str"]
        assert [(r["role"], r["content"]) for r in dst_str] == [
            ("user", "message 1"),
            ("assistant", "message 2"),
            ("user", "message 3"),
        ]

        # Copy up to an integer row id
        copied_int = await db_chat.copy_session_messages("src-1", "dst-int", up_to_message_id=2, pool=pool)
        assert copied_int == 2
        dst_int = [r for r in pool.rows if r["session_id"] == "dst-int"]
        assert [r["content"] for r in dst_int] == ["message 1", "message 2"]

        # Copy entire session caps at 200 newest messages in chronological order
        copied_cap = await db_chat.copy_session_messages("src-1", "dst-cap", limit=500, pool=pool)
        assert copied_cap == 200
        dst_cap = [r for r in pool.rows if r["session_id"] == "dst-cap"]
        assert dst_cap[0]["content"] == "message 15"
        assert dst_cap[-1]["content"] == "message 214"

    asyncio.run(scenario())


def test_fork_session_default_and_fleet_managers(monkeypatch):
    op = api_v1.find("POST", "/api/v1/operator_chat/fork_session")
    assert op is not None

    created_sessions: list[dict[str, Any]] = []
    claimed_threads: list[tuple[str, str]] = []
    copy_calls: list[tuple[str, str, int | str | None, int]] = []

    async def fake_op_get(manager_id: str, thread_id: str):
        if manager_id == "manager" and thread_id == "op-source":
            return {"thread_id": "op-source", "name": "架构讨论"}
        return None

    async def fake_op_create(manager_id, thread_id, name, name_key, profile_id, *, limit):
        if any(s["name_key"] == name_key for s in created_sessions):
            raise db_operator_sessions.NameTaken(name_key)
        row = {"thread_id": thread_id, "manager_id": manager_id, "name": name, "name_key": name_key}
        created_sessions.append(row)
        return row

    async def fake_get_manager(manager_id: str):
        return {"id": manager_id, "name": "Fleet"} if manager_id == "mgr-fleet" else None

    async def fake_claim_thread(session_id: str, manager_id: str, **kwargs):
        claimed_threads.append((session_id, manager_id))
        return manager_id

    async def fake_resolve_row_id(session_id: str, up_to: int | str, **kwargs):
        if up_to == "missing-msg":
            raise db_chat.UnknownCursor("missing-msg")
        return 7 if up_to == "msg-7" else int(up_to)

    async def fake_copy(src: str, dst: str, *, up_to_message_id=None, limit=200, **kwargs):
        copy_calls.append((src, dst, up_to_message_id, limit))
        return 4

    monkeypatch.setattr(db_operator_sessions, "get", fake_op_get)
    monkeypatch.setattr(db_operator_sessions, "create", fake_op_create)
    monkeypatch.setattr(db_managers, "get_manager", fake_get_manager)
    monkeypatch.setattr(db_chat, "claim_thread", fake_claim_thread)
    monkeypatch.setattr(db_chat, "resolve_message_row_id", fake_resolve_row_id)
    monkeypatch.setattr(db_chat, "copy_session_messages", fake_copy)

    async def _no_foreign(sid, mid):
        return None

    server = SimpleNamespace(_thread_owner_elsewhere=_no_foreign)

    async def scenario():
        # Default manager creates an operator session
        res1 = await history_domain.run(
            server, op, {"session_id": "op-source", "up_to_message_id": "msg-7"}, None, {}
        )
        assert res1["manager"] == "manager"
        assert res1["source_session_id"] == "op-source"
        assert res1["copied_count"] == 4
        assert res1["session_id"].startswith("op-")
        assert res1["title"] == "架构讨论 分叉"
        assert copy_calls[-1] == ("op-source", res1["session_id"], 7, 200)

        # Forking again with same default title appends unique suffix on NameTaken
        res2 = await history_domain.run(server, op, {"session_id": "op-source"}, None, {})
        assert res2["session_id"] != res1["session_id"]
        assert res2["title"].startswith("架构讨论 分叉 ")

        # Fleet manager creates fork-<uuid12> thread
        res3 = await history_domain.run(
            server,
            op,
            {"session_id": "fleet-s1", "manager": "mgr-fleet", "up_to_message_id": 15, "title": "实验分支"},
            None,
            {},
        )
        assert res3["manager"] == "mgr-fleet"
        assert res3["session_id"].startswith("fork-")
        assert len(res3["session_id"]) == len("fork-") + 12
        assert res3["title"] == "实验分支"
        assert claimed_threads[-1] == (res3["session_id"], "mgr-fleet")
        assert copy_calls[-1] == ("fleet-s1", res3["session_id"], 15, 200)

        # Missing message id returns NOT_FOUND
        with pytest.raises(OpError) as missing_exc:
            await history_domain.run(
                server, op, {"session_id": "op-source", "up_to_message_id": "missing-msg"}, None, {}
            )
        assert missing_exc.value.code is ErrorCode.NOT_FOUND

        # Task thread is refused
        with pytest.raises(OpError) as task_exc:
            await history_domain.run(server, op, {"session_id": "task-chat:t-1"}, None, {})
        assert task_exc.value.code is ErrorCode.INVALID

        # Unknown fleet manager returns NOT_FOUND
        with pytest.raises(OpError) as mgr_exc:
            await history_domain.run(server, op, {"session_id": "s1", "manager": "no-such-mgr"}, None, {})
        assert mgr_exc.value.code is ErrorCode.NOT_FOUND

    asyncio.run(scenario())


def test_background_isolated_oauth_login_captures_url_imports_and_cleans_up(tmp_path: Path, monkeypatch):
    fake_cli = tmp_path / "fake-agy-cli"
    env_dump = tmp_path / "env_dump.json"
    fake_cli.write_text(
        f"""#!{sys.executable}
import json, os, pathlib, sys, time
home = pathlib.Path(os.environ["HOME"])
env_info = {{
    "HOME": os.environ.get("HOME"),
    "USERPROFILE": os.environ.get("USERPROFILE"),
    "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": os.environ.get("AGY_CLI_FORCE_FILE_TOKEN_STORAGE"),
    "AGY_CLI_DISABLE_AUTO_UPDATE": os.environ.get("AGY_CLI_DISABLE_AUTO_UPDATE"),
    "argv": sys.argv[1:],
}}
pathlib.Path({str(env_dump)!r}).write_text(json.dumps(env_info), encoding="utf-8")
print("Open this URL to continue: https://auth.example.com/oauth/authorize?state=abc123", flush=True)
time.sleep(0.08)
cli_dir = home / ".gemini" / "antigravity-cli"
cli_dir.mkdir(parents=True, exist_ok=True)
(cli_dir / "antigravity-oauth-token-unified-session").write_bytes(b"")
token_payload = {{
    "auth_method": "consumer",
    "unified": True,
    "id_token_email": "isolated-oauth@example.com",
    "token": {{
        "access_token": "ya29.isolated-access",
        "refresh_token": "1//isolated-refresh",
        "expiry": "2026-12-28T00:00:00Z",
    }},
}}
(cli_dir / "antigravity-oauth-token-unified").write_text(json.dumps(token_payload), encoding="utf-8")
""",
        encoding="utf-8",
    )
    fake_cli.chmod(fake_cli.stat().st_mode | stat.S_IXUSR)

    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir()
    stored_accounts: dict[str, dict[str, Any]] = {}

    async def fake_get_provider(provider_id: str):
        if provider_id == "prov-agy-login":
            return {"id": provider_id, "auth": "oauth", "oauth_runtime_type": "agy"}
        return None

    async def fake_find_by_subject(provider_id: str, subject_hash: str):
        return None

    async def fake_insert_account(**kwargs):
        row = {**kwargs, "last_used_at": None, "last_quota_polled_at": None, "last_error": "", "created_at": None}
        stored_accounts[row["account_id"]] = row
        return row

    async def fake_list_accounts(provider_id: str | None = None):
        return list(stored_accounts.values())

    monkeypatch.setattr(db_registry, "get_provider", fake_get_provider)
    monkeypatch.setattr(db_pool, "find_by_subject", fake_find_by_subject)
    monkeypatch.setattr(db_pool, "insert_account", fake_insert_account)
    monkeypatch.setattr(db_pool, "list_accounts", fake_list_accounts)

    async def scenario():
        started = await account_pool.start_oauth_login(
            "prov-agy-login",
            label="Secondary Agy",
            priority=20,
            runtime_root=runtime_root,
            executable=str(fake_cli),
            timeout_seconds=10.0,
        )
        job_id = started["job_id"]
        assert started["provider_id"] == "prov-agy-login"
        assert started["runtime_type"] == "agy"
        assert started["needs_code"] is False
        assert started["state"] in ("pending", "awaiting_auth", "completed")

        # Wait for background job to complete via poll_oauth_login
        latest = account_pool.poll_oauth_login(job_id)
        for _ in range(80):
            if latest["state"] in ("completed", "failed"):
                break
            await asyncio.sleep(0.05)
            latest = account_pool.poll_oauth_login(job_id)

        assert latest["state"] == "completed", latest
        assert latest["auth_url"] == "https://auth.example.com/oauth/authorize?state=abc123"
        assert latest["account_id"] is not None
        assert latest["needs_code"] is False
        assert latest["error"] is None

        # Verify browser mode (default) runs `agy login` without `--no-browser` in isolated HOME
        dumped = json.loads(env_dump.read_text(encoding="utf-8"))
        assert dumped["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] == "1"
        assert dumped["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"
        assert dumped["HOME"] != str(Path.home())
        assert dumped["USERPROFILE"] == dumped["HOME"]
        assert dumped["argv"] == ["login"]
        # Temp dir was wiped after completion
        assert not Path(dumped["HOME"]).exists()

        # Verify vault credential file was written with 0600 permissions
        acct = stored_accounts[latest["account_id"]]
        acct_dir = account_pool.resolve_account_dir(runtime_root, acct["storage_relpath"])
        token_file = acct_dir / account_pool.AGY_UNIFIED_TOKEN_FILE
        assert token_file.is_file()
        assert (token_file.stat().st_mode & 0o777) == 0o600
        assert "ya29.isolated-access" not in json.dumps(latest)

    asyncio.run(scenario())


def test_background_isolated_oauth_code_mode_writes_stdin_and_extracts_jwt_email(tmp_path: Path, monkeypatch):
    import base64

    header = base64.urlsafe_b64encode(json.dumps({"alg": "RS256"}).encode()).decode().rstrip("=")
    payload = base64.urlsafe_b64encode(
        json.dumps({"sub": "google-sub-code-99", "email": "remote-dev@example.com", "name": "Remote Dev"}).encode()
    ).decode().rstrip("=")
    fake_id_token = f"{header}.{payload}.sig"

    fake_cli = tmp_path / "fake-agy-code-cli"
    stdin_dump = tmp_path / "stdin_dump.json"
    fake_cli.write_text(
        f"""#!{sys.executable}
import json, os, pathlib, sys
home = pathlib.Path(os.environ["HOME"])
print("Visit this URL: https://accounts.google.com/o/oauth2/v2/auth?state=code-mode", flush=True)
code = sys.stdin.readline()
if not code:
    sys.exit(9)
pathlib.Path({str(stdin_dump)!r}).write_text(
    json.dumps({{"argv": sys.argv[1:], "code": code.strip()}}),
    encoding="utf-8",
)
cli_dir = home / ".gemini" / "antigravity-cli"
cli_dir.mkdir(parents=True, exist_ok=True)
(cli_dir / "antigravity-oauth-token-unified-session").write_bytes(b"")
token_payload = {{
    "auth_method": "consumer",
    "unified": True,
    "id_token": {fake_id_token!r},
    "token": {{
        "access_token": "ya29.code-mode-access",
        "refresh_token": "1//code-mode-refresh",
        "expiry": "2026-12-28T00:00:00Z",
    }},
}}
(cli_dir / "antigravity-oauth-token-unified").write_text(json.dumps(token_payload), encoding="utf-8")
""",
        encoding="utf-8",
    )
    fake_cli.chmod(fake_cli.stat().st_mode | stat.S_IXUSR)

    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir()
    stored_accounts: dict[str, dict[str, Any]] = {}

    async def fake_get_provider(provider_id: str):
        return {"id": provider_id, "auth": "oauth", "oauth_runtime_type": "agy"}

    async def fake_find_by_subject(provider_id: str, subject_hash: str):
        return None

    async def fake_insert_account(**kwargs):
        row = {**kwargs, "last_used_at": None, "last_quota_polled_at": None, "last_error": "", "created_at": None}
        stored_accounts[row["account_id"]] = row
        return row

    async def fake_list_accounts(provider_id: str | None = None):
        return list(stored_accounts.values())

    monkeypatch.setattr(db_registry, "get_provider", fake_get_provider)
    monkeypatch.setattr(db_pool, "find_by_subject", fake_find_by_subject)
    monkeypatch.setattr(db_pool, "insert_account", fake_insert_account)
    monkeypatch.setattr(db_pool, "list_accounts", fake_list_accounts)

    submit_op = api_v1.find("POST", "/api/v1/provider_pool/oauth_submit_code")
    assert submit_op is not None
    assert submit_op.operation_id == "provider_pool.oauth_submit_code"
    assert submit_op.operator_only is True
    assert submit_op.credential_write is True
    assert submit_op.risk == "write"
    assert submit_op.level is ActionLevel.INSIDE
    assert mobile_auth.is_read_only_allowed(submit_op) is False

    async def scenario():
        started = await account_pool.start_oauth_login(
            "prov-agy-login",
            mode="code",
            runtime_root=runtime_root,
            executable=str(fake_cli),
            timeout_seconds=10.0,
        )
        job_id = started["job_id"]
        assert started["needs_code"] is True

        # Wait until auth_url is captured and process is blocked waiting on stdin
        polled = account_pool.poll_oauth_login(job_id)
        for _ in range(40):
            if polled["auth_url"]:
                break
            await asyncio.sleep(0.05)
            polled = account_pool.poll_oauth_login(job_id)
        assert polled["state"] == "awaiting_auth"
        assert polled["needs_code"] is True
        assert polled["auth_url"] == "https://accounts.google.com/o/oauth2/v2/auth?state=code-mode"

        # Submit authorization code via API domain handler
        submitted = await pool_domain.run(
            SimpleNamespace(_runtime_root=runtime_root),
            submit_op,
            {"job_id": job_id, "code": "  4/0A-remote-auth-code  "},
            None,
            {},
        )
        assert submitted["job_id"] == job_id

        latest = submitted
        for _ in range(60):
            if latest["state"] in ("completed", "failed"):
                break
            await asyncio.sleep(0.05)
            latest = account_pool.poll_oauth_login(job_id)

        assert latest["state"] == "completed", latest
        assert latest["account_id"] is not None
        assert latest["error"] is None

        dumped = json.loads(stdin_dump.read_text(encoding="utf-8"))
        assert dumped["argv"] == ["login", "--no-browser"]
        assert dumped["code"] == "4/0A-remote-auth-code"

        # Auto-labeled from JWT id_token email because no explicit label was passed
        acct = stored_accounts[latest["account_id"]]
        assert acct["email_hint"] == "remote-dev@example.com"
        assert acct["label"] == "remote-dev@example.com"

        # Submitting again to a completed job raises INVALID
        with pytest.raises(OpError) as completed_exc:
            await pool_domain.run(
                SimpleNamespace(_runtime_root=runtime_root),
                submit_op,
                {"job_id": job_id, "code": "duplicate-code"},
                None,
                {},
            )
        assert completed_exc.value.code is ErrorCode.INVALID

        # Submitting to an unknown job returns NOT_FOUND
        with pytest.raises(OpError) as missing_exc:
            await pool_domain.run(
                SimpleNamespace(_runtime_root=runtime_root),
                submit_op,
                {"job_id": "oauth_doesnotexist", "code": "abc"},
                None,
                {},
            )
        assert missing_exc.value.code is ErrorCode.NOT_FOUND

    asyncio.run(scenario())


def test_agy_credential_jwt_name_fallback_and_auto_numbered_label(tmp_path: Path, monkeypatch):
    import base64

    def _jwt(claims: dict[str, Any]) -> str:
        hdr = base64.urlsafe_b64encode(json.dumps({"alg": "RS256"}).encode()).decode().rstrip("=")
        bdy = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        return f"{hdr}.{bdy}.sig"

    stored: list[dict[str, Any]] = []

    async def fake_get_provider(provider_id: str):
        return {"id": provider_id, "auth": "oauth", "oauth_runtime_type": "agy"}

    async def fake_find_by_subject(provider_id: str, subject_hash: str):
        return next((r for r in stored if r["subject_hash"] == subject_hash), None)

    async def fake_insert_account(**kwargs):
        row = {**kwargs, "last_used_at": None, "last_quota_polled_at": None, "last_error": "", "created_at": None}
        stored.append(row)
        return row

    async def fake_list_accounts(provider_id: str | None = None):
        return list(stored)

    monkeypatch.setattr(db_registry, "get_provider", fake_get_provider)
    monkeypatch.setattr(db_pool, "find_by_subject", fake_find_by_subject)
    monkeypatch.setattr(db_pool, "insert_account", fake_insert_account)
    monkeypatch.setattr(db_pool, "list_accounts", fake_list_accounts)

    async def scenario():
        # 1. No email and no name -> auto-numbered AGY Account #1
        cred1 = json.dumps({
            "auth_method": "consumer",
            "unified": True,
            "token": {"access_token": "ya29.anon-1", "refresh_token": "1//anon-1"},
        })
        row1 = await account_pool.import_raw_credential("prov-agy-login", cred1, label="", runtime_root=tmp_path)
        assert row1["email_hint"] == ""
        assert row1["label"] == "AGY Account #1"

        # 2. JWT id_token with name only (in token.extra.id_token) -> uses name
        cred2 = json.dumps({
            "auth_method": "consumer",
            "unified": True,
            "token": {
                "access_token": "ya29.named-2",
                "refresh_token": "1//named-2",
                "extra": {"id_token": _jwt({"sub": "sub-named-2", "name": "Alice Workspace"})},
            },
        })
        row2 = await account_pool.import_raw_credential("prov-agy-login", cred2, label="", runtime_root=tmp_path)
        assert row2["email_hint"] == "Alice Workspace"
        assert row2["label"] == "Alice Workspace"

        # 3. Another anonymous account -> auto-numbered AGY Account #3 (since 2 accounts already exist)
        cred3 = json.dumps({
            "auth_method": "consumer",
            "unified": True,
            "token": {"access_token": "ya29.anon-3", "refresh_token": "1//anon-3"},
        })
        row3 = await account_pool.import_raw_credential("prov-agy-login", cred3, label="", runtime_root=tmp_path)
        assert row3["label"] == "AGY Account #3"

    asyncio.run(scenario())


def test_background_isolated_oauth_login_failure_cleans_up(tmp_path: Path, monkeypatch):
    failing_cli = tmp_path / "fail-codex-cli"
    temp_record = tmp_path / "codex_home.txt"
    failing_cli.write_text(
        f"""#!{sys.executable}
import os, pathlib, sys
pathlib.Path({str(temp_record)!r}).write_text(os.environ.get("CODEX_HOME", ""), encoding="utf-8")
sys.exit(2)
""",
        encoding="utf-8",
    )
    failing_cli.chmod(failing_cli.stat().st_mode | stat.S_IXUSR)

    async def fake_get_provider(provider_id: str):
        return {"id": provider_id, "auth": "oauth", "oauth_runtime_type": "codex"}

    monkeypatch.setattr(db_registry, "get_provider", fake_get_provider)

    async def scenario():
        started = await account_pool.start_oauth_login(
            "prov-codex-login",
            runtime_root=tmp_path,
            executable=str(failing_cli),
            timeout_seconds=10.0,
        )
        job_id = started["job_id"]
        latest = account_pool.poll_oauth_login(job_id)
        for _ in range(50):
            if latest["state"] in ("completed", "failed"):
                break
            await asyncio.sleep(0.05)
            latest = account_pool.poll_oauth_login(job_id)
        assert latest["state"] == "failed"
        assert latest["account_id"] is None
        assert "exited with status 2" in (latest["error"] or "")
        isolated_home = Path(temp_record.read_text(encoding="utf-8"))
        assert not isolated_home.exists()

    asyncio.run(scenario())


def test_session_account_pinning_prefers_pinned_and_falls_back(monkeypatch):
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    accounts = [
        {
            "account_id": "acct_aaaaaaaaaaaa",
            "provider_id": "prov-agy-login",
            "runtime_type": "agy",
            "label": "Primary",
            "auth_slot": "unified",
            "storage_relpath": "agy/acct_aaaaaaaaaaaa",
            "status": "active",
            "priority": 10,
        },
        {
            "account_id": "acct_bbbbbbbbbbbb",
            "provider_id": "prov-agy-login",
            "runtime_type": "agy",
            "label": "Secondary",
            "auth_slot": "unified",
            "storage_relpath": "agy/acct_bbbbbbbbbbbb",
            "status": "active",
            "priority": 20,
        },
    ]
    cooldowns: list[dict[str, Any]] = []

    async def fake_list_accounts(provider_id: str | None = None):
        return list(accounts)

    async def fake_get_account(account_id: str):
        return next((a for a in accounts if a["account_id"] == account_id), None)

    async def fake_list_cooldowns(**kwargs):
        return list(cooldowns)

    async def fake_list_windows(**kwargs):
        return []

    monkeypatch.setattr(db_pool, "list_accounts", fake_list_accounts)
    monkeypatch.setattr(db_pool, "get_account", fake_get_account)
    monkeypatch.setattr(db_pool, "list_cooldowns", fake_list_cooldowns)
    monkeypatch.setattr(db_pool, "list_windows", fake_list_windows)

    async def scenario():
        # Default selection picks highest-priority account A
        default_pick = await account_pool.select_account_for_launch(
            "prov-agy-login", "agy", now=now, touch=False
        )
        assert default_pick is not None and default_pick.account_id == "acct_aaaaaaaaaaaa"

        # Pin account B via API domain op
        pin_op = api_v1.find("POST", "/api/v1/provider_pool/pin_session_account")
        get_op = api_v1.find("POST", "/api/v1/provider_pool/get_session_account")
        assert pin_op is not None and get_op is not None
        pinned = await pool_domain.run(
            SimpleNamespace(), pin_op, {"session_key": "manager:op-123", "account_id": "acct_bbbbbbbbbbbb"}, None, {}
        )
        assert pinned == {"session_key": "manager:op-123", "account_id": "acct_bbbbbbbbbbbb"}
        got = await pool_domain.run(SimpleNamespace(), get_op, {"session_key": "manager:op-123"}, None, {})
        assert got == {"session_key": "manager:op-123", "account_id": "acct_bbbbbbbbbbbb"}

        # Selection respects pinned account B for that session
        pinned_pick = await account_pool.select_account_for_launch(
            "prov-agy-login", "agy", session_key="manager:op-123", now=now, touch=False
        )
        assert pinned_pick is not None and pinned_pick.account_id == "acct_bbbbbbbbbbbb"

        # If pinned account B enters cooldown, selection falls back cleanly to healthy account A
        cooldowns.append({
            "account_id": "acct_bbbbbbbbbbbb",
            "quota_group": "all",
            "cooldown_until": now + timedelta(minutes=10),
        })
        fallback_pick = await account_pool.select_account_for_launch(
            "prov-agy-login", "agy", session_key="manager:op-123", now=now, touch=False
        )
        assert fallback_pick is not None and fallback_pick.account_id == "acct_aaaaaaaaaaaa"

        # If cooldown clears but pinned account B is signed_out, still falls back to A
        cooldowns.clear()
        accounts[1]["status"] = "signed_out"
        signed_out_fallback = await account_pool.select_account_for_launch(
            "prov-agy-login", "agy", session_key="manager:op-123", now=now, touch=False
        )
        assert signed_out_fallback is not None and signed_out_fallback.account_id == "acct_aaaaaaaaaaaa"

        # Clear pin returns None
        cleared = await pool_domain.run(
            SimpleNamespace(), pin_op, {"session_key": "manager:op-123", "account_id": None}, None, {}
        )
        assert cleared == {"session_key": "manager:op-123", "account_id": None}
        assert account_pool.get_pinned_account("manager:op-123") is None

        # Pinning unknown account returns NOT_FOUND
        with pytest.raises(OpError) as not_found_exc:
            await pool_domain.run(
                SimpleNamespace(), pin_op, {"session_key": "manager:op-123", "account_id": "acct_missing"}, None, {}
            )
        assert not_found_exc.value.code is ErrorCode.NOT_FOUND

    asyncio.run(scenario())
