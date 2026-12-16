"""Tests for Paseo bidirectional CLI session relay (get_session_link, sync_session, prepare_cli_handoff)."""

from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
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


def _append_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    with path.open("a", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


@pytest.mark.parametrize(
    ("provider", "external_id", "expected"),
    [
        ("claude-code", "11111111-2222-3333-4444-555555555555", "claude --resume 11111111-2222-3333-4444-555555555555"),
        ("codex", "019b1234-5678-7abc-8def-1234567890ab", "codex resume 019b1234-5678-7abc-8def-1234567890ab"),
        ("agy", "66666666-7777-8888-9999-000000000000", "agy --conversation=66666666-7777-8888-9999-000000000000"),
        ("grok", "grok-session-1", "grok --continue"),
        ("pi", "pi-session-1", "pi --continue"),
    ],
)
def test_native_resume_commands_cover_all_five_providers(provider: str, external_id: str, expected: str) -> None:
    assert session_importer.native_resume_command(provider, external_id) == expected
    cmd_resume, is_resume = session_importer.build_cli_handoff_command(
        provider, cwd="/tmp/my workspace", external_id=external_id
    )
    assert is_resume is True
    assert cmd_resume == f"cd '/tmp/my workspace' && {expected}"

    cmd_fresh, is_fresh_resume = session_importer.build_cli_handoff_command(
        provider, cwd="/tmp/my workspace", external_id=None
    )
    assert is_fresh_resume is False
    assert cmd_fresh == f"cd '/tmp/my workspace' && {session_importer.PROVIDER_CLI_BINARIES[provider]}"


def test_session_link_incremental_sync_and_cli_handoff_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    proj_dir = tmp_path / "workspace-alpha"
    proj_dir.mkdir(parents=True)
    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir(parents=True)

    claude_id = "11111111-2222-3333-4444-555555555555"
    transcript = home / ".claude" / "projects" / "-workspace-alpha" / f"{claude_id}.jsonl"
    _write_jsonl(
        transcript,
        [
            {"type": "custom-title", "customTitle": "Bidirectional relay test"},
            {
                "type": "user",
                "cwd": str(proj_dir),
                "gitBranch": "feat/relay",
                "timestamp": "2026-12-16T08:00:00Z",
                "message": {"role": "user", "content": "Initial question from CLI"},
            },
            {
                "type": "assistant",
                "timestamp": "2026-12-16T08:00:10Z",
                "message": {"role": "assistant", "content": "Initial answer from CLI"},
            },
        ],
    )

    orig_parse = session_importer.parse_session_for_import
    orig_inspect = session_importer.inspect_session_link_upstream
    monkeypatch.setattr(
        session_importer,
        "parse_session_for_import",
        lambda prov, ext_id, **kw: orig_parse(prov, ext_id, **{**kw, "home_dir": home}),
    )
    monkeypatch.setattr(
        session_importer,
        "inspect_session_link_upstream",
        lambda prov, ext_id, **kw: orig_inspect(prov, ext_id, **{**kw, "home_dir": home}),
    )

    settings_store: dict[str, str] = {}
    operator_rows: dict[tuple[str, str], dict[str, Any]] = {}
    chat_store: dict[str, list[dict[str, Any]]] = {}
    manager_sessions_store: dict[tuple[str, str], dict[str, Any]] = {}

    async def fake_get_settings(keys):
        return {k: settings_store[k] for k in keys if k in settings_store}

    async def fake_put_settings(values):
        settings_store.update(values)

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
        bucket = chat_store.setdefault(target_session_id, [])
        bucket.extend(dict(m) for m in messages)
        return len(messages)

    async def fake_list_messages(session_id, *, limit=200, pool=None):
        return list(chat_store.get(session_id, []))[-limit:]

    async def fake_has_messages(session_id):
        return bool(chat_store.get(session_id))

    async def fake_ms_get(manager_id, session_key):
        return manager_sessions_store.get((manager_id, session_key))

    async def fake_ms_save(state):
        manager_sessions_store[(state["manager_id"], state["session_key"])] = dict(state)

    async def fake_get_project(project_id):
        if project_id == "proj-beta":
            beta = tmp_path / "workspace-beta"
            beta.mkdir(exist_ok=True)
            return {"id": "proj-beta", "name": "Beta", "work_dir": str(beta)}
        return None

    monkeypatch.setattr(session_import_domain.db_system_settings, "get_settings", fake_get_settings)
    monkeypatch.setattr(session_import_domain.db_system_settings, "put_settings", fake_put_settings)
    monkeypatch.setattr(session_import_domain.db_operator_sessions, "get", fake_op_get)
    monkeypatch.setattr(session_import_domain.db_operator_sessions, "create", fake_op_create)
    monkeypatch.setattr(session_import_domain.db_chat, "insert_imported_messages", fake_insert_imported)
    monkeypatch.setattr(session_import_domain.db_chat, "list_messages", fake_list_messages)
    monkeypatch.setattr(session_import_domain.db_chat, "has_messages", fake_has_messages)
    monkeypatch.setattr(session_import_domain.db_manager_sessions, "get", fake_ms_get)
    monkeypatch.setattr(session_import_domain.db_manager_sessions, "save", fake_ms_save)
    monkeypatch.setattr(session_import_domain.db_projects, "get_project", fake_get_project)

    op_import = api_v1.find("POST", "/api/v1/session_import/import_session")
    op_link = api_v1.find("POST", "/api/v1/session_import/get_session_link")
    op_sync = api_v1.find("POST", "/api/v1/session_import/sync_session")
    op_handoff = api_v1.find("POST", "/api/v1/session_import/prepare_cli_handoff")
    assert op_import and op_link and op_sync and op_handoff
    server = SimpleNamespace(_runtime_root=runtime_root)

    async def scenario() -> None:
        # 1. Unlinked Looper-native session reports linked=False cleanly.
        unlinked = await session_import_domain.run(
            server, op_link, {"session_id": "op-native-1"}, api_v1.OPERATOR, {}
        )
        api_v1.validate_arguments(op_link.result, unlinked)
        assert unlinked["linked"] is False
        assert unlinked["provider"] is None
        assert unlinked["has_upstream_updates"] is False
        assert unlinked["resume_command"] is None

        # 2. Import Claude Code session (2 turns).
        imported = await session_import_domain.run(
            server,
            op_import,
            {"provider": "claude-code", "external_id": claude_id},
            api_v1.OPERATOR,
            {},
        )
        sid = imported["session_id"]
        assert imported["imported_count"] == 2
        assert len(chat_store[sid]) == 2

        # Preserve profile_id on manager_sessions to verify sync does not wipe it.
        ms_key = ("manager", f"operator:web:{sid}")
        manager_sessions_store[ms_key]["profile_id"] = "prof-custom"
        manager_sessions_store[ms_key]["session_totals"] = {"cost_usd": 0.12}

        # 3. Link immediately after import shows no upstream updates yet.
        link_before = await session_import_domain.run(
            server, op_link, {"session_id": sid}, api_v1.OPERATOR, {}
        )
        api_v1.validate_arguments(op_link.result, link_before)
        assert link_before["linked"] is True
        assert link_before["provider"] == "claude-code"
        assert link_before["provider_label"] == "Claude Code"
        assert link_before["external_id"] == claude_id
        assert link_before["cwd"] == str(proj_dir)
        assert link_before["cwd_exists"] is True
        assert link_before["imported_count"] == 2
        assert link_before["upstream_total_count"] == 2
        assert link_before["has_upstream_updates"] is False
        assert link_before["resume_command"] == f"claude --resume {claude_id}"

        # 4. Append 2 new turns upstream in local CLI transcript.
        _append_jsonl(
            transcript,
            [
                {
                    "type": "user",
                    "timestamp": "2026-12-16T08:05:00Z",
                    "message": {"role": "user", "content": "Follow-up turn from terminal"},
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-12-16T08:05:15Z",
                    "message": {"role": "assistant", "content": "Updated answer from terminal"},
                },
            ],
        )

        link_after = await session_import_domain.run(
            server, op_link, {"session_id": sid}, api_v1.OPERATOR, {}
        )
        assert link_after["imported_count"] == 2
        assert link_after["upstream_total_count"] == 4
        assert link_after["has_upstream_updates"] is True

        # 5. Incremental sync appends ONLY the 2 new turns and refreshes pending_handoff.
        synced = await session_import_domain.run(
            server, op_sync, {"session_id": sid}, api_v1.OPERATOR, {}
        )
        api_v1.validate_arguments(op_sync.result, synced)
        assert synced == {
            "session_id": sid,
            "provider": "claude-code",
            "external_id": claude_id,
            "appended_count": 2,
            "total_count": 4,
        }
        assert [m["content"] for m in chat_store[sid]] == [
            "Initial question from CLI",
            "Initial answer from CLI",
            "Follow-up turn from terminal",
            "Updated answer from terminal",
        ]
        updated_ms = manager_sessions_store[ms_key]
        assert updated_ms["profile_id"] == "prof-custom"
        assert updated_ms["session_totals"] == {"cost_usd": 0.12}
        assert "Updated answer from terminal" in updated_ms["pending_handoff"]

        # Second immediate sync is a no-op (appended_count=0).
        synced_again = await session_import_domain.run(
            server, op_sync, {"session_id": sid}, api_v1.OPERATOR, {}
        )
        assert synced_again["appended_count"] == 0
        assert synced_again["total_count"] == 4
        assert len(chat_store[sid]) == 4

        # Sync on unlinked session returns NOT_FOUND.
        with pytest.raises(OpError) as exc_unlinked:
            await session_import_domain.run(
                server, op_sync, {"session_id": "op-native-1"}, api_v1.OPERATOR, {}
            )
        assert exc_unlinked.value.code is ErrorCode.NOT_FOUND

        # 6. Prepare CLI handoff to same provider -> native resume command + confined handoff brief.
        handoff_same = await session_import_domain.run(
            server,
            op_handoff,
            {"session_id": sid, "provider": "claude-code"},
            api_v1.OPERATOR,
            {},
        )
        api_v1.validate_arguments(op_handoff.result, handoff_same)
        assert handoff_same["is_native_resume"] is True
        assert handoff_same["cwd"] == str(proj_dir)
        assert handoff_same["cwd_exists"] is True
        assert f"claude --resume {claude_id}" in handoff_same["command"]
        handoff_file = Path(handoff_same["handoff_path"])
        assert handoff_file.is_file()
        assert handoff_file.resolve().is_relative_to((runtime_root / ".local" / "cli-handoffs").resolve())
        brief_text = handoff_file.read_text(encoding="utf-8")
        assert "Updated answer from terminal" in brief_text
        assert handoff_same["handoff_path"] in handoff_same["handoff_prompt"]

        # 7. Prepare CLI handoff to a DIFFERENT provider -> fresh launch command (not native resume)
        #    and project_id overrides provenance cwd when explicit cwd is omitted.
        handoff_cross = await session_import_domain.run(
            server,
            op_handoff,
            {"session_id": sid, "provider": "codex", "project_id": "proj-beta"},
            api_v1.OPERATOR,
            {},
        )
        api_v1.validate_arguments(op_handoff.result, handoff_cross)
        assert handoff_cross["is_native_resume"] is False
        assert handoff_cross["provider"] == "codex"
        assert handoff_cross["cwd"] == str(tmp_path / "workspace-beta")
        assert handoff_cross["command"].endswith("&& codex")

        # 8. Prepare CLI handoff for a Looper-native (unlinked) session falls back to runtime root.
        chat_store["op-native-1"] = [
            {"role": "user", "content": "Native Looper prompt", "created_at": datetime.now(timezone.utc)},
        ]
        handoff_native = await session_import_domain.run(
            server,
            op_handoff,
            {"session_id": "op-native-1", "provider": "agy"},
            api_v1.OPERATOR,
            {},
        )
        api_v1.validate_arguments(op_handoff.result, handoff_native)
        assert handoff_native["is_native_resume"] is False
        assert handoff_native["cwd"] == str(runtime_root)
        assert handoff_native["command"].endswith("&& agy")
        assert "Native Looper prompt" in Path(handoff_native["handoff_path"]).read_text(encoding="utf-8")

    asyncio.run(scenario())


def test_prepare_cli_handoff_refuses_traversal_and_symlinks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (runtime_root / ".local").mkdir()
    os.symlink(outside, runtime_root / ".local" / "cli-handoffs")

    async def fake_get_settings(_keys):
        return {}

    async def fake_list_messages(_sid, *, limit=200, pool=None):
        return []

    monkeypatch.setattr(session_import_domain.db_system_settings, "get_settings", fake_get_settings)
    monkeypatch.setattr(session_import_domain.db_chat, "list_messages", fake_list_messages)

    op_handoff = api_v1.find("POST", "/api/v1/session_import/prepare_cli_handoff")
    assert op_handoff is not None
    server = SimpleNamespace(_runtime_root=runtime_root)

    with pytest.raises(OpError) as exc_cwd:
        asyncio.run(
            session_import_domain.run(
                server,
                op_handoff,
                {"session_id": "op-sec-1", "provider": "codex", "cwd": "/tmp/../etc"},
                api_v1.OPERATOR,
                {},
            )
        )
    assert exc_cwd.value.code is ErrorCode.INVALID_PATH

    with pytest.raises(OpError) as exc_sym:
        asyncio.run(
            session_import_domain.run(
                server,
                op_handoff,
                {"session_id": "op-sec-1", "provider": "codex"},
                api_v1.OPERATOR,
                {},
            )
        )
    assert exc_sym.value.code is ErrorCode.INVALID_PATH
    assert list(outside.iterdir()) == []
