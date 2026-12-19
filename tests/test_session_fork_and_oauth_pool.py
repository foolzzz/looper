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


def test_grok_issuer_keyed_auth_json_parsing_and_isolated_oauth_args(tmp_path: Path, monkeypatch):
    # 1. Issuer-keyed Grok auth.json prefers https://auth.x.ai* over cursor::session
    issuer_payload = json.dumps({
        "cursor::session": {"key": "cursor-tok-ignored", "email": "cursor@example.com"},
        "https://auth.x.ai::client-abc": {
            "key": "xai-secret-token",
            "email": "grok-dev@example.com",
            "user_id": "uid-grok-1",
            "principal_id": "pid-grok-1",
            "team_id": "team-grok-1",
            "refresh_token": "xai-refresh-1",
            "expires_at": "2026-12-30T00:00:00Z",
        },
    })
    parsed = account_pool.parse_codex_family_credential("grok", issuer_payload)
    assert parsed.access_token == "xai-secret-token"
    assert parsed.email_hint == "grok-dev@example.com"
    assert parsed.sub == "uid-grok-1"
    assert parsed.account_claim == "pid-grok-1"
    assert parsed.refresh_token == "xai-refresh-1"
    assert parsed.expiry is not None

    # Flat fallback remains supported
    flat_parsed = account_pool.parse_codex_family_credential("grok", json.dumps({"access_token": "flat-tok"}))
    assert flat_parsed.access_token == "flat-tok"

    # 2. Isolated OAuth dir uses `--oauth` / `--device-auth` with `--leader-socket` (never `-c`) and scrubs API keys
    monkeypatch.setenv("XAI_API_KEY", "should-be-scrubbed")
    monkeypatch.setenv("GROK_CODE_XAI_API_KEY", "should-be-scrubbed-2")
    monkeypatch.setenv("GROK_AUTH", "should-be-scrubbed-3")

    tmp_browser, cmd_browser, env_browser, _ = account_pool._prepare_isolated_oauth_dir(
        "grok", "/usr/local/bin/fake-grok", mode="browser"
    )
    try:
        assert cmd_browser[:3] == ["/usr/local/bin/fake-grok", "login", "--oauth"]
        assert "--leader-socket" in cmd_browser
        assert "-c" not in cmd_browser
        assert env_browser["GROK_HOME"] == str(tmp_browser)
        assert env_browser["BROWSER"] == "/usr/bin/true"
        assert "XAI_API_KEY" not in env_browser
        assert "GROK_CODE_XAI_API_KEY" not in env_browser
        assert "GROK_AUTH" not in env_browser
    finally:
        account_pool._cleanup_isolated_dir(tmp_browser)

    tmp_device, cmd_device, env_device, _ = account_pool._prepare_isolated_oauth_dir(
        "grok", "/usr/local/bin/fake-grok", mode="code"
    )
    try:
        assert cmd_device[:3] == ["/usr/local/bin/fake-grok", "login", "--device-auth"]
        assert "--leader-socket" in cmd_device
        assert "-c" not in cmd_device
        assert env_device["GROK_HOME"] == str(tmp_device)
    finally:
        account_pool._cleanup_isolated_dir(tmp_device)

    # 3. Device-auth Grok job captures ANSI-wrapped device code + auth URL and imports issuer-keyed auth.json
    fake_grok = tmp_path / "fake-grok-device"
    fake_grok.write_text(
        f"""#!{sys.executable}
import json, os, pathlib, sys, time
assert "--device-auth" in sys.argv
assert "-c" not in sys.argv
print("\\x1b[36mVisit: https://accounts.x.ai/oauth2/device?user_code=WXYZ-1234\\x1b[0m", flush=True)
print("\\x1b[1mEnter code: WXYZ-1234\\x1b[0m", flush=True)
time.sleep(0.1)
grok_home = pathlib.Path(os.environ["GROK_HOME"])
payload = {{
    "https://auth.x.ai::client-abc": {{
        "key": "xai-device-token",
        "email": "grok-device@example.com",
        "user_id": "uid-device-9",
        "refresh_token": "xai-rt-9",
        "expires_at": "2026-12-30T00:00:00Z",
    }}
}}
(grok_home / "auth.json").write_text(json.dumps(payload), encoding="utf-8")
""",
        encoding="utf-8",
    )
    fake_grok.chmod(fake_grok.stat().st_mode | stat.S_IXUSR)

    from looper.agents import pool_quota

    monkeypatch.setattr(pool_quota, "schedule_poll_account", lambda *a, **k: None)
    stored: dict[str, dict[str, Any]] = {}

    async def fake_get_provider(pid: str):
        return {"id": pid, "auth": "oauth", "oauth_runtime_type": "grok"}

    async def fake_find_by_subject(pid: str, sh: str):
        return None

    async def fake_insert_account(**kwargs):
        row = {**kwargs, "last_used_at": None, "last_quota_polled_at": None, "last_error": "", "created_at": None}
        stored[row["account_id"]] = row
        return row

    async def fake_list_accounts(pid: str | None = None):
        return list(stored.values())

    monkeypatch.setattr(db_registry, "get_provider", fake_get_provider)
    monkeypatch.setattr(db_pool, "find_by_subject", fake_find_by_subject)
    monkeypatch.setattr(db_pool, "insert_account", fake_insert_account)
    monkeypatch.setattr(db_pool, "list_accounts", fake_list_accounts)

    async def scenario():
        started = await account_pool.start_oauth_login(
            "prov-grok-login",
            mode="code",
            runtime_root=tmp_path / "rt",
            executable=str(fake_grok),
            timeout_seconds=10.0,
        )
        latest = account_pool.poll_oauth_login(started["job_id"])
        for _ in range(60):
            if latest["state"] in ("completed", "failed"):
                break
            await asyncio.sleep(0.05)
            latest = account_pool.poll_oauth_login(started["job_id"])
        assert latest["state"] == "completed", latest
        assert latest["device_code"] == "WXYZ-1234"
        assert latest["auth_url"] == "https://accounts.x.ai/oauth2/device?user_code=WXYZ-1234"
        acct = stored[latest["account_id"]]
        assert acct["email_hint"] == "grok-device@example.com"

    asyncio.run(scenario())


def test_codex_loopback_callback_replay_and_ssrf_guards(tmp_path: Path, monkeypatch):
    fake_codex = tmp_path / "fake-codex-loopback"
    callback_dump = tmp_path / "callback_dump.json"
    fake_codex.write_text(
        f"""#!{sys.executable}
import base64, http.server, json, os, pathlib, sys, urllib.parse

received = {{}}

class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        received["path"] = self.path
        self.send_response(302)
        self.send_header("Location", "https://example.invalid/never-follow")
        self.end_headers()
    def log_message(self, fmt, *args):
        pass

server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
port = server.server_address[1]
redirect = urllib.parse.quote(f"http://localhost:{{port}}/auth/callback", safe="")
print(f"Open: https://auth.openai.com/oauth/authorize?redirect_uri={{redirect}}&state=st-99", flush=True)
server.handle_request()
server.server_close()

pathlib.Path({str(callback_dump)!r}).write_text(json.dumps(received), encoding="utf-8")
hdr = base64.urlsafe_b64encode(json.dumps({{"alg": "RS256"}}).encode()).decode().rstrip("=")
bdy = base64.urlsafe_b64encode(json.dumps({{"sub": "codex-sub-1", "email": "codex-user@example.com"}}).encode()).decode().rstrip("=")
codex_home = pathlib.Path(os.environ["CODEX_HOME"])
auth_payload = {{
    "tokens": {{
        "access_token": f"{{hdr}}.{{bdy}}.sig",
        "id_token": f"{{hdr}}.{{bdy}}.sig",
        "refresh_token": "rt-codex-1",
        "account_id": "acct-openai-1",
    }}
}}
(codex_home / "auth.json").write_text(json.dumps(auth_payload), encoding="utf-8")
""",
        encoding="utf-8",
    )
    fake_codex.chmod(fake_codex.stat().st_mode | stat.S_IXUSR)

    from looper.agents import pool_quota

    monkeypatch.setattr(pool_quota, "schedule_poll_account", lambda *a, **k: None)
    stored: dict[str, dict[str, Any]] = {}

    async def fake_get_provider(pid: str):
        return {"id": pid, "auth": "oauth", "oauth_runtime_type": "codex"}

    async def fake_find_by_subject(pid: str, sh: str):
        return None

    async def fake_insert_account(**kwargs):
        row = {**kwargs, "last_used_at": None, "last_quota_polled_at": None, "last_error": "", "created_at": None}
        stored[row["account_id"]] = row
        return row

    async def fake_list_accounts(pid: str | None = None):
        return list(stored.values())

    monkeypatch.setattr(db_registry, "get_provider", fake_get_provider)
    monkeypatch.setattr(db_pool, "find_by_subject", fake_find_by_subject)
    monkeypatch.setattr(db_pool, "insert_account", fake_insert_account)
    monkeypatch.setattr(db_pool, "list_accounts", fake_list_accounts)

    async def scenario():
        started = await account_pool.start_oauth_login(
            "prov-codex-login",
            mode="browser",
            runtime_root=tmp_path / "rt",
            executable=str(fake_codex),
            timeout_seconds=10.0,
        )
        job_id = started["job_id"]
        polled = account_pool.poll_oauth_login(job_id)
        for _ in range(60):
            if polled["auth_url"]:
                break
            await asyncio.sleep(0.05)
            polled = account_pool.poll_oauth_login(job_id)
        assert polled["state"] == "awaiting_auth"
        assert polled["needs_code"] is True

        job = account_pool._oauth_jobs[job_id]
        assert job.redirect_uri is not None
        import urllib.parse

        port = urllib.parse.urlparse(job.redirect_uri).port
        assert port is not None

        # SSRF & mismatched port/path guards must reject cleanly
        for bad_url in (
            f"http://169.254.169.254:{port}/auth/callback?code=x",
            f"https://127.0.0.1:{port}/auth/callback?code=x",
            "http://127.0.0.1:80/auth/callback?code=x",
            f"http://127.0.0.1:{port + 1 if port < 65535 else port - 1}/auth/callback?code=x",
            f"http://127.0.0.1:{port}/wrong/path?code=x",
        ):
            with pytest.raises(account_pool.AccountPoolError):
                await account_pool.submit_oauth_code(job_id, bad_url)

        # Valid loopback callback URL completes the isolated login and imports Codex account
        submitted = await account_pool.submit_oauth_code(
            job_id, f"http://127.0.0.1:{port}/auth/callback?code=ac.valid&state=st-99"
        )
        latest = submitted
        for _ in range(60):
            if latest["state"] in ("completed", "failed"):
                break
            await asyncio.sleep(0.05)
            latest = account_pool.poll_oauth_login(job_id)
        assert latest["state"] == "completed", latest
        assert latest["account_id"] is not None
        assert stored[latest["account_id"]]["email_hint"] == "codex-user@example.com"
        dumped = json.loads(callback_dump.read_text(encoding="utf-8"))
        assert dumped["path"] == "/auth/callback?code=ac.valid&state=st-99"

    asyncio.run(scenario())


def test_pool_quota_codex_wham_and_grok_billing_polling(tmp_path: Path, monkeypatch):
    from looper.agents import pool_quota

    now = datetime(2026, 12, 16, 0, 0, tzinfo=timezone.utc)
    codex_dir = tmp_path / ".local" / "accounts" / "codex" / "acct_111111111111"
    codex_dir.mkdir(parents=True)
    (codex_dir / "auth.json").write_text(
        json.dumps({"tokens": {"access_token": "tok-codex", "account_id": "oa-acct-1"}}),
        encoding="utf-8",
    )
    grok_dir = tmp_path / ".local" / "accounts" / "grok" / "acct_222222222222"
    grok_dir.mkdir(parents=True)
    (grok_dir / "auth.json").write_text(
        json.dumps({
            "https://auth.x.ai::cli": {
                "key": "tok-grok",
                "user_id": "uid-grok-42",
                "email": "grok@example.com",
            }
        }),
        encoding="utf-8",
    )

    accounts = {
        "acct_111111111111": {
            "account_id": "acct_111111111111",
            "provider_id": "prov-codex-login",
            "runtime_type": "codex",
            "storage_relpath": "codex/acct_111111111111",
            "auth_slot": "default",
            "status": "active",
        },
        "acct_222222222222": {
            "account_id": "acct_222222222222",
            "provider_id": "prov-grok-login",
            "runtime_type": "grok",
            "storage_relpath": "grok/acct_222222222222",
            "auth_slot": "default",
            "status": "active",
        },
    }
    upserted_windows: list[tuple[str, str, dict[str, Any]]] = []
    marked_statuses: list[tuple[str, str, str]] = []

    async def fake_get_account(aid: str):
        return accounts.get(aid)

    async def fake_upsert_window(aid: str, pid: str, wname: str, fields: dict[str, Any]):
        upserted_windows.append((aid, wname, fields))

    async def fake_touch_polled(aid: str, **kwargs):
        return None

    async def fake_mark_status(aid: str, status: str, *, last_error: str = ""):
        accounts[aid]["status"] = status
        marked_statuses.append((aid, status, last_error))

    async def fake_mirror(*args, **kwargs):
        return None

    monkeypatch.setattr(db_pool, "get_account", fake_get_account)
    monkeypatch.setattr(db_pool, "upsert_window", fake_upsert_window)
    monkeypatch.setattr(db_pool, "touch_quota_polled", fake_touch_polled)
    monkeypatch.setattr(db_pool, "mark_account_status", fake_mark_status)
    monkeypatch.setattr(pool_quota, "_mirror_primary_windows", fake_mirror)

    seen_codex_args: list[tuple[str, str | None]] = []

    def fake_fetch_codex(token: str, acct_id: str | None = None):
        seen_codex_args.append((token, acct_id))
        return 200, {
            "plan_type": "pro",
            "rate_limit": {
                "primary_window": {
                    "used_percent": 1,
                    "limit_window_seconds": 18000,
                    "reset_at": int((now + timedelta(hours=3)).timestamp()),
                },
                "secondary_window": {
                    "used_percent": 10,
                    "limit_window_seconds": 604800,
                    "reset_at": int((now + timedelta(days=5)).timestamp()),
                },
            },
        }

    seen_grok_args: list[tuple[str, str | None]] = []

    def fake_fetch_grok(token: str, user_id: str | None = None):
        seen_grok_args.append((token, user_id))
        return 200, {
            "config": {
                "currentPeriod": {
                    "type": "USAGE_PERIOD_TYPE_WEEKLY",
                    "end": (now + timedelta(days=4)).isoformat(),
                },
                "creditUsagePercent": 1.0,
            }
        }

    monkeypatch.setattr(pool_quota, "_fetch_codex_wham_usage", fake_fetch_codex)
    monkeypatch.setattr(pool_quota, "_fetch_grok_billing", fake_fetch_grok)

    async def scenario():
        res_codex = await pool_quota.poll_account_usage("acct_111111111111", runtime_root=tmp_path, now=now)
        assert res_codex["ok"] is True
        assert res_codex["windows"] == ["codex_5h", "codex_weekly"]
        assert seen_codex_args == [("tok-codex", "oa-acct-1")]

        res_grok = await pool_quota.poll_account_usage("acct_222222222222", runtime_root=tmp_path, now=now)
        assert res_grok["ok"] is True
        assert res_grok["windows"] == ["grok_weekly"]
        assert seen_grok_args == [("tok-grok", "uid-grok-42")]

        by_key = {(aid, wname): fields for aid, wname, fields in upserted_windows}
        # `used_percent: 1` and `creditUsagePercent: 1.0` must be 0.01 (1% used / 99% left), never 1.0!
        assert by_key[("acct_111111111111", "codex_5h")]["utilization"] == pytest.approx(0.01)
        assert by_key[("acct_111111111111", "codex_weekly")]["utilization"] == pytest.approx(0.10)
        assert by_key[("acct_111111111111", "codex_weekly")]["source"] == "codex_wham_usage"
        assert by_key[("acct_222222222222", "grok_weekly")]["utilization"] == pytest.approx(0.01)
        assert by_key[("acct_222222222222", "grok_weekly")]["source"] == "grok_billing"

        # 401 marks signed_out cleanly
        monkeypatch.setattr(pool_quota, "_fetch_codex_wham_usage", lambda *a, **k: (401, None))
        res_expired = await pool_quota.poll_account_usage("acct_111111111111", runtime_root=tmp_path, now=now)
        assert res_expired["ok"] is False
        assert any(aid == "acct_111111111111" and st == "signed_out" for aid, st, _ in marked_statuses)

    asyncio.run(scenario())


def test_nested_session_roots_resolve_top_level_account_pool_vault(tmp_path: Path):
    """Non-main Manager, Task Manager, and Explorer nested session roots must resolve ``.local/accounts``
    at the top-level ``runtime_root`` across Agy, Codex, and Grok runtimes."""
    from looper.agents import account_pool
    from looper.agents.runtimes import agy, codex, grok

    runtime_root = tmp_path / "runtime"
    manager_session_root = runtime_root / ".local" / "manager-sessions" / "e758b84f6c37"
    explorer_session_root = runtime_root / ".local" / "explorer-homes" / "exp-001"
    live_workers_root = runtime_root / ".local" / "live-workers"
    live_worker_task_root = live_workers_root / "task-abc123"
    live_worker_seat_root = live_worker_task_root / "lane_neon"
    task_manager_root = runtime_root / "task-managers" / "task-abc123"

    # 1. Vault root normalization for every nested session layout and top-level root.
    assert account_pool.normalize_vault_root(runtime_root) == runtime_root.absolute()
    assert account_pool.normalize_vault_root(runtime_root / ".local") == runtime_root.absolute()
    assert account_pool.normalize_vault_root(manager_session_root) == runtime_root.absolute()
    assert account_pool.normalize_vault_root(manager_session_root / ".local") == runtime_root.absolute()
    assert account_pool.normalize_vault_root(explorer_session_root) == runtime_root.absolute()
    assert account_pool.normalize_vault_root(live_workers_root) == runtime_root.absolute()
    assert account_pool.normalize_vault_root(live_worker_task_root) == runtime_root.absolute()
    assert account_pool.normalize_vault_root(live_worker_seat_root) == runtime_root.absolute()
    assert account_pool.normalize_vault_root(task_manager_root) == runtime_root.absolute()

    expected_vault = runtime_root.absolute() / ".local" / "accounts" / "agy" / "acct_5cb150394bf1"
    for nested in (
        manager_session_root,
        explorer_session_root,
        live_workers_root,
        live_worker_task_root,
        live_worker_seat_root,
        task_manager_root,
    ):
        assert account_pool.resolve_account_dir(nested, "agy/acct_5cb150394bf1") == expected_vault
        staged = account_pool.resolve_staging_dir(nested, "claude-code", "acct_5cb150394bf1", "stage1")
        assert staged == runtime_root.absolute() / ".local" / "claude-code" / "pool-staging" / "acct_5cb150394bf1" / "stage1"

    # 2. Seed pooled unified Agy credential at top-level runtime_root/.local/accounts/agy/<id>.
    agy_vault = runtime_root / ".local" / "accounts" / "agy" / "acct_5cb150394bf1"
    agy_vault.mkdir(parents=True)
    initial_token = json.dumps({
        "access_token": "ya29.initial-token",
        "refresh_token": "1//refresh-stable",
        "expiry": "2026-12-16T04:00:00Z",
        "token_type": "Bearer",
    })
    (agy_vault / account_pool.AGY_UNIFIED_TOKEN_FILE).write_text(initial_token, encoding="utf-8")

    # Agy resident command with prompt_file under nested manager-sessions, task-managers, and live-workers roots.
    expected_access_token = "ya29.initial-token"
    for prompt_file, expected_parent, label, expiry in (
        (
            manager_session_root / ".local" / "prompts" / "deadbeef.md",
            manager_session_root,
            "manager.group.e758b84f6c37",
            "2026-12-16T05:00:00Z",
        ),
        (
            task_manager_root / ".local" / "prompts" / "deadbeef.md",
            task_manager_root,
            "task-manager-task-abc123",
            "2026-12-16T06:00:00Z",
        ),
        (
            live_worker_seat_root / "prompt.md",
            live_worker_task_root,
            "live-task-abc123-lane_neon",
            "2026-12-16T07:00:00Z",
        ),
    ):
        prompt_file.parent.mkdir(parents=True, exist_ok=True)
        prompt_file.write_text("# system prompt\n", encoding="utf-8")

        spec = agy.parse_resident_command(
            [
                "agy",
                "acp",
                "--prompt-file",
                str(prompt_file),
                "--pool-relpath",
                "agy/acct_5cb150394bf1",
                "--pool-slot",
                "unified",
            ],
            label=label,
        )
        home = spec.prepare()
        staged_token = home / "antigravity-cli" / account_pool.AGY_UNIFIED_TOKEN_FILE
        assert staged_token.is_file() and not staged_token.is_symlink()
        assert json.loads(staged_token.read_text(encoding="utf-8"))["access_token"] == expected_access_token
        assert (home / "antigravity-cli" / account_pool.AGY_UNIFIED_SESSION_FILE).is_file()
        # Session home stays isolated inside the nested session root.
        assert expected_parent.absolute() in home.parents

        # Simulate Agy refreshing the OAuth access token inside the nested session dir and verify CAS write-back.
        next_access_token = f"ya29.refreshed-{label}"
        refreshed_token = json.dumps({
            "access_token": next_access_token,
            "refresh_token": "1//refresh-stable",
            "expiry": expiry,
            "token_type": "Bearer",
        })
        staged_token.write_text(refreshed_token, encoding="utf-8")
        spec.on_success_hook()
        vault_after = json.loads((agy_vault / account_pool.AGY_UNIFIED_TOKEN_FILE).read_text(encoding="utf-8"))
        assert vault_after["access_token"] == next_access_token
        expected_access_token = next_access_token

    # Per-run write_gemini_dir also works under nested Explorer root.
    agy_selection = account_pool.PoolAccountSelection(
        account_id="acct_5cb150394bf1",
        provider_id="prov-agy-login",
        runtime_type="agy",
        label="user@example.com",
        auth_slot="unified",
        storage_relpath="agy/acct_5cb150394bf1",
    )
    run_home = agy.write_gemini_dir(explorer_session_root / ".local", pool_account=agy_selection)
    assert (run_home / "antigravity-cli" / account_pool.AGY_UNIFIED_TOKEN_FILE).is_file()

    # 3. Codex pooled home staging under nested manager-sessions root.
    codex_vault = runtime_root / ".local" / "accounts" / "codex" / "acct_dfc9ebf43cb8"
    codex_vault.mkdir(parents=True)
    codex_auth = json.dumps({"tokens": {"access_token": "codex-tok", "refresh_token": "codex-ref"}})
    (codex_vault / account_pool.CODEX_CREDENTIALS_FILE).write_text(codex_auth, encoding="utf-8")
    codex_selection = account_pool.PoolAccountSelection(
        account_id="acct_dfc9ebf43cb8",
        provider_id="prov-codex-login",
        runtime_type="codex",
        label="codex@example.com",
        auth_slot="default",
        storage_relpath="codex/acct_dfc9ebf43cb8",
    )
    nested_local = manager_session_root / ".local"
    codex_login_path = codex_selection.account_dir(nested_local.parent) / codex.CODEX.login.LOGIN_FILE
    assert codex_login_path == codex_vault.absolute() / "auth.json"
    codex_home = codex.write_home(nested_local, "model = 'gpt-5'\n", "agents", login=codex_login_path)
    assert "pool-runs" in codex_home.parts
    assert (codex_home / "auth.json").is_file() and not (codex_home / "auth.json").is_symlink()
    assert json.loads((codex_home / "auth.json").read_text(encoding="utf-8"))["tokens"]["access_token"] == "codex-tok"

    # 4. Grok pooled home staging under nested manager-sessions root.
    grok_vault = runtime_root / ".local" / "accounts" / "grok" / "acct_999988887777"
    grok_vault.mkdir(parents=True)
    grok_auth = json.dumps({"auth": {"access_token": "grok-tok", "refresh_token": "grok-ref"}})
    (grok_vault / account_pool.GROK_CREDENTIALS_FILE).write_text(grok_auth, encoding="utf-8")
    grok_selection = account_pool.PoolAccountSelection(
        account_id="acct_999988887777",
        provider_id="prov-grok-login",
        runtime_type="grok",
        label="grok@example.com",
        auth_slot="default",
        storage_relpath="grok/acct_999988887777",
    )
    grok_home = grok.write_pool_home(nested_local, "model = 'grok-4'\n", "rules", pool_account=grok_selection)
    assert "pool-runs" in grok_home.parts
    assert (grok_home / "auth.json").is_file() and not (grok_home / "auth.json").is_symlink()
    assert json.loads((grok_home / "auth.json").read_text(encoding="utf-8"))["auth"]["access_token"] == "grok-tok"
