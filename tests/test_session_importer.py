"""Tests for local CLI session discovery, parsing, security confinement, and v1 import."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import pytest

from looper.agents import api_v1, session_importer
from looper.agents.ops import ErrorCode, OpError
from looper.agents.v1_domains import session_import as session_import_domain


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _seed_fake_home(tmp_path: Path, *, existing_proj_dir: str) -> dict[str, Any]:
    home = tmp_path / "home"
    home.mkdir()
    proj_dir = existing_proj_dir
    deleted_dir = "/nonexistent-looper-test-workspace/removed-wt"

    # 1. Claude Code normal session (with sidechain + custom-title + tool_use blocks)
    claude_dir = home / ".claude" / "projects" / "-workspace-alpha"
    claude_id = "11111111-2222-3333-4444-555555555555"
    _write_jsonl(
        claude_dir / f"{claude_id}.jsonl",
        [
            {"type": "custom-title", "customTitle": "Refactor session importer"},
            {
                "type": "user",
                "cwd": proj_dir,
                "gitBranch": "feat/import",
                "timestamp": "2026-12-15T10:00:00Z",
                "message": {"role": "user", "content": "Help me design a session importer."},
            },
            {
                "type": "assistant",
                "isSidechain": True,
                "timestamp": "2026-12-15T10:00:05Z",
                "message": {"role": "assistant", "content": "Sidechain thought that should be skipped."},
            },
            {
                "type": "assistant",
                "timestamp": "2026-12-15T10:00:10Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "Let's scan JSONL transcripts cleanly."},
                        {"type": "tool_use", "name": "Read", "input": {"file_path": "README.md"}},
                    ],
                },
            },
            {
                "type": "user",
                "timestamp": "2026-12-15T10:01:00Z",
                "message": {"role": "user", "content": "Sounds great, add path confinement too."},
            },
        ],
    )

    # 1b. Claude Code ephemeral temp session (should be hidden when include_ephemeral=False)
    ephemeral_dir = home / ".claude" / "projects" / "-private-var-folders-abc-temp"
    ephemeral_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    _write_jsonl(
        ephemeral_dir / f"{ephemeral_id}.jsonl",
        [
            {
                "type": "user",
                "cwd": "/private/var/folders/abc/temp",
                "timestamp": "2026-12-15T11:00:00Z",
                "message": {"role": "user", "content": "Temporary smoke test prompt"},
            },
        ],
    )

    # 2. Codex session whose cwd no longer exists (deleted worktree resilience)
    codex_id = "019b1234-5678-7abc-8def-1234567890ab"
    _write_jsonl(
        home / ".codex" / "sessions" / "2026" / "12" / "15" / f"rollout-2026-12-15-{codex_id}.jsonl",
        [
            {
                "type": "session_meta",
                "timestamp": "2026-12-15T09:00:00Z",
                "payload": {
                    "id": codex_id,
                    "cwd": deleted_dir,
                    "git": {"branch": "codex/deleted-wt"},
                },
            },
            {
                "type": "response_item",
                "timestamp": "2026-12-15T09:00:05Z",
                "payload": {
                    "type": "message",
                    "role": "developer",
                    "content": [{"type": "input_text", "text": "System instructions hidden"}],
                },
            },
            {
                "type": "response_item",
                "timestamp": "2026-12-15T09:00:10Z",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Fix the scroll bounce bug on macOS"}],
                },
            },
            {
                "type": "response_item",
                "timestamp": "2026-12-15T09:00:25Z",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Locked overflow-hidden on root shell."}],
                },
            },
        ],
    )

    # 3. Agy transcript session
    agy_id = "66666666-7777-8888-9999-000000000000"
    _write_jsonl(
        home / ".gemini" / "antigravity-cli" / "brain" / agy_id / ".system_generated" / "logs" / "transcript.jsonl",
        [
            {
                "type": "USER_INPUT",
                "timestamp": "2026-12-15T08:00:00Z",
                "content": (
                    f"<user_information>\nActive Workspaces:\n- {proj_dir}\n</user_information>\n"
                    "<USER_REQUEST>\nInvestigate iOS UDID helper page\n</USER_REQUEST>"
                ),
            },
            {
                "type": "PLANNER_RESPONSE",
                "timestamp": "2026-12-15T08:01:00Z",
                "content": "We can serve an Apple OTA Profile Service mobileconfig.",
                "tool_calls": [{"name": "read_file"}],
            },
        ],
    )

    # 4. Pi session
    pi_id = "pi-session-20261215"
    _write_jsonl(
        home / ".pi" / "agent" / "sessions" / f"{pi_id}.jsonl",
        [
            {"type": "meta", "cwd": proj_dir, "branch": "main", "timestamp": "2026-12-15T07:00:00Z"},
            {"role": "user", "content": "Check pi session import", "timestamp": "2026-12-15T07:00:10Z"},
            {"role": "assistant", "content": "Pi transcript parsed.", "timestamp": "2026-12-15T07:00:20Z"},
        ],
    )

    # 5. Grok session
    grok_id = "grok-session-20261215"
    _write_jsonl(
        home / ".grok" / "sessions" / f"{grok_id}.jsonl",
        [
            {"role": "user", "cwd": proj_dir, "content": "Brainstorm grok integration", "timestamp": "2026-12-15T06:00:00Z"},
            {"role": "assistant", "content": "Grok session ready.", "timestamp": "2026-12-15T06:00:15Z"},
        ],
    )

    return {
        "home": home,
        "proj_dir": proj_dir,
        "deleted_dir": deleted_dir,
        "claude_id": claude_id,
        "ephemeral_id": ephemeral_id,
        "codex_id": codex_id,
        "agy_id": agy_id,
        "pi_id": pi_id,
        "grok_id": grok_id,
    }


def _repo_root_str() -> str:
    return str(Path(__file__).resolve().parents[1])


def test_scan_discovers_all_five_providers_and_filters_ephemeral(tmp_path: Path):
    seeded = _seed_fake_home(tmp_path, existing_proj_dir=_repo_root_str())
    projects = [{"id": "proj-alpha", "name": "Alpha", "work_dir": seeded["proj_dir"]}]

    res = session_importer.scan_importable_sessions(
        home_dir=seeded["home"],
        projects=projects,
        include_ephemeral=False,
    )
    by_provider = {row["provider"]: row for row in res["sessions"]}
    assert set(by_provider.keys()) == {"claude-code", "codex", "agy", "pi", "grok"}
    assert res["provider_counts"] == {
        "claude-code": 1,
        "codex": 1,
        "agy": 1,
        "pi": 1,
        "grok": 1,
    }

    # Claude Code matched project and custom title
    claude_row = by_provider["claude-code"]
    assert claude_row["external_id"] == seeded["claude_id"]
    assert claude_row["title"] == "Refactor session importer"
    assert claude_row["matched_project_id"] == "proj-alpha"
    assert claude_row["matched_project_name"] == "Alpha"
    assert claude_row["cwd_exists"] is True
    assert claude_row["git_branch"] == "feat/import"

    # Codex deleted worktree is still listed with cwd_exists=False
    codex_row = by_provider["codex"]
    assert codex_row["external_id"] == seeded["codex_id"]
    assert codex_row["cwd"] == seeded["deleted_dir"]
    assert codex_row["cwd_exists"] is False
    assert codex_row["git_branch"] == "codex/deleted-wt"
    assert "scroll bounce" in codex_row["first_prompt_preview"]

    # Agy extracted clean <USER_REQUEST> and workspace
    agy_row = by_provider["agy"]
    assert agy_row["external_id"] == seeded["agy_id"]
    assert agy_row["title"] == "Investigate iOS UDID helper page"
    assert agy_row["matched_project_id"] == "proj-alpha"

    # Ephemeral session appears only when include_ephemeral=True
    with_eph = session_importer.scan_importable_sessions(
        home_dir=seeded["home"],
        providers=["claude-code"],
        include_ephemeral=True,
    )
    assert {r["external_id"] for r in with_eph["sessions"]} == {seeded["claude_id"], seeded["ephemeral_id"]}

    # CWD filter narrows strictly to proj_dir (excludes deleted_dir)
    scoped = session_importer.scan_importable_sessions(
        home_dir=seeded["home"],
        cwd_filter=seeded["proj_dir"],
    )
    assert "codex" not in {r["provider"] for r in scoped["sessions"]}
    assert "claude-code" in {r["provider"] for r in scoped["sessions"]}

    # Query filter matches across title/preview/branch
    queried = session_importer.scan_importable_sessions(
        home_dir=seeded["home"],
        query="UDID",
    )
    assert [r["provider"] for r in queried["sessions"]] == ["agy"]


def test_parse_all_providers_and_deleted_cwd_handoff(tmp_path: Path):
    seeded = _seed_fake_home(tmp_path, existing_proj_dir=_repo_root_str())

    # Claude Code skips sidechain, preserves clean text, and strips noise
    parsed_claude = session_importer.parse_session_for_import(
        "claude-code", seeded["claude_id"], home_dir=seeded["home"]
    )
    assert parsed_claude.title == "Refactor session importer"
    assert len(parsed_claude.messages) == 3
    assert parsed_claude.messages[0].role == "user"
    assert parsed_claude.messages[1].role == "assistant"
    assert parsed_claude.messages[1].content == "Let's scan JSONL transcripts cleanly."
    assert "Sidechain thought" not in parsed_claude.handoff_brief
    assert "Imported Local CLI Session" in parsed_claude.handoff_brief

    # Codex skips developer role and marks deleted cwd in handoff brief
    parsed_codex = session_importer.parse_session_for_import(
        "codex", seeded["codex_id"], home_dir=seeded["home"]
    )
    assert parsed_codex.cwd_exists is False
    assert [m.role for m in parsed_codex.messages] == ["user", "assistant"]
    assert "no longer exists on disk" in parsed_codex.handoff_brief
    assert "System instructions hidden" not in parsed_codex.handoff_brief

    # Agy strips system wrapper and keeps clean response
    parsed_agy = session_importer.parse_session_for_import(
        "agy", seeded["agy_id"], home_dir=seeded["home"]
    )
    assert len(parsed_agy.messages) == 2
    assert parsed_agy.messages[0].content == "Investigate iOS UDID helper page"
    assert parsed_agy.messages[1].content == "We can serve an Apple OTA Profile Service mobileconfig."

    # Pi and Grok parse cleanly
    parsed_pi = session_importer.parse_session_for_import("pi", seeded["pi_id"], home_dir=seeded["home"])
    assert len(parsed_pi.messages) == 2
    parsed_grok = session_importer.parse_session_for_import("grok", seeded["grok_id"], home_dir=seeded["home"])
    assert len(parsed_grok.messages) == 2


@pytest.mark.parametrize(
    "bad_id",
    [
        "../etc/passwd",
        "../../.ssh/id_rsa",
        "/etc/passwd",
        "a/b/c",
        "foo\\bar",
        "ab",
        "",
        "has space inside",
    ],
)
def test_path_traversal_and_invalid_external_id_rejected(tmp_path: Path, bad_id: str):
    seeded = _seed_fake_home(tmp_path, existing_proj_dir=_repo_root_str())
    with pytest.raises(session_importer.SessionImportError):
        session_importer.parse_session_for_import("claude-code", bad_id, home_dir=seeded["home"])


def test_symlink_escape_outside_provider_root_is_ignored(tmp_path: Path):
    home = tmp_path / "home"
    secret = tmp_path / "outside-secret.jsonl"
    _write_jsonl(secret, [{"role": "user", "content": "secret data"}])
    pi_dir = home / ".pi" / "agent" / "sessions"
    pi_dir.mkdir(parents=True)
    escape_link = pi_dir / "escape-session-1.jsonl"
    os.symlink(secret, escape_link)

    res = session_importer.scan_importable_sessions(home_dir=home, providers=["pi"])
    assert res["sessions"] == []
    with pytest.raises(session_importer.SessionImportError):
        session_importer.parse_session_for_import("pi", "escape-session-1", home_dir=home)


def test_v1_import_session_persists_chat_handoff_and_is_idempotent(tmp_path: Path, monkeypatch):
    seeded = _seed_fake_home(tmp_path, existing_proj_dir=_repo_root_str())
    orig_scan = session_importer.scan_importable_sessions
    orig_parse = session_importer.parse_session_for_import
    monkeypatch.setattr(
        session_importer,
        "scan_importable_sessions",
        lambda **kw: orig_scan(**{**kw, "home_dir": seeded["home"]}),
    )
    monkeypatch.setattr(
        session_importer,
        "parse_session_for_import",
        lambda prov, ext_id, **kw: orig_parse(prov, ext_id, **{**kw, "home_dir": seeded["home"]}),
    )

    settings_store: dict[str, str] = {}
    operator_rows: dict[tuple[str, str], dict[str, Any]] = {}
    inserted_messages: list[tuple[str, list[dict[str, Any]]]] = []
    saved_manager_sessions: list[dict[str, Any]] = []

    async def fake_get_settings(keys):
        return {k: settings_store[k] for k in keys if k in settings_store}

    async def fake_put_settings(values):
        settings_store.update(values)

    async def fake_list_projects():
        return [{"id": "proj-alpha", "name": "Alpha", "work_dir": seeded["proj_dir"]}]

    async def fake_op_get(manager_id, thread_id):
        return operator_rows.get((manager_id, thread_id))

    async def fake_op_create(manager_id, thread_id, name, name_key, profile_id, *, limit):
        row = {
            "manager_id": manager_id,
            "thread_id": thread_id,
            "name": name,
            "name_key": name_key,
            "profile_id": profile_id,
            "state": "active",
        }
        operator_rows[(manager_id, thread_id)] = row
        return row

    async def fake_insert_imported(target_session_id, messages, *, channel="web", pool=None):
        inserted_messages.append((target_session_id, list(messages)))
        return len(messages)

    async def fake_save_manager_session(state):
        saved_manager_sessions.append(dict(state))

    async def fake_has_messages(session_id):
        return any(sid == session_id for sid, _ in inserted_messages)

    monkeypatch.setattr(session_import_domain.db_system_settings, "get_settings", fake_get_settings)
    monkeypatch.setattr(session_import_domain.db_system_settings, "put_settings", fake_put_settings)
    monkeypatch.setattr(session_import_domain.db_projects, "list_projects", fake_list_projects)
    monkeypatch.setattr(session_import_domain.db_operator_sessions, "get", fake_op_get)
    monkeypatch.setattr(session_import_domain.db_operator_sessions, "create", fake_op_create)
    monkeypatch.setattr(session_import_domain.db_chat, "insert_imported_messages", fake_insert_imported)
    monkeypatch.setattr(session_import_domain.db_chat, "has_messages", fake_has_messages)
    monkeypatch.setattr(session_import_domain.db_manager_sessions, "save", fake_save_manager_session)

    ops_by_id = {op.operation_id: op for op in session_import_domain.OPERATIONS}
    list_op = ops_by_id["session_import.list"]
    import_op = ops_by_id["session_import.import_session"]

    async def scenario():
        # 1. List before import
        listed = await session_import_domain.run(None, list_op, {"providers": ["codex"]}, api_v1.OPERATOR, {})
        assert len(listed["sessions"]) == 1
        assert listed["sessions"][0]["imported_session_id"] is None
        assert listed["sessions"][0]["cwd_exists"] is False

        # 2. Import deleted-cwd Codex session
        first = await session_import_domain.run(
            None,
            import_op,
            {"provider": "codex", "external_id": seeded["codex_id"]},
            api_v1.OPERATOR,
            {},
        )
        assert first["already_imported"] is False
        assert first["imported_count"] == 2
        assert first["cwd_exists"] is False
        sid = first["session_id"]
        assert len(inserted_messages) == 1
        assert inserted_messages[0][0] == sid
        assert len(saved_manager_sessions) == 1
        ms = saved_manager_sessions[0]
        assert ms["session_key"] == f"operator:web:{sid}"
        assert ms["session_id"] is None
        assert ms["clean_start"] is False
        assert "no longer exists on disk" in ms["pending_handoff"]
        assert isinstance(ms["context_policy_version"], int)

        # 3. Re-listing marks it as already imported with its Looper session_id
        listed_after = await session_import_domain.run(None, list_op, {"providers": ["codex"]}, api_v1.OPERATOR, {})
        assert listed_after["sessions"][0]["imported_session_id"] == sid

        # 4. Importing again without force_new returns existing session idempotently
        second = await session_import_domain.run(
            None,
            import_op,
            {"provider": "codex", "external_id": seeded["codex_id"]},
            api_v1.OPERATOR,
            {},
        )
        assert second["already_imported"] is True
        assert second["session_id"] == sid
        assert second["imported_count"] == 0
        assert len(inserted_messages) == 1

        # 5. Path traversal via v1 raises INVALID
        with pytest.raises(OpError) as exc_info:
            await session_import_domain.run(
                None,
                import_op,
                {"provider": "codex", "external_id": "../bad-id"},
                api_v1.OPERATOR,
                {},
            )
        assert exc_info.value.code == ErrorCode.INVALID

    asyncio.run(scenario())
