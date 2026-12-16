"""Unit tests for Wave 9-D: NAT-friendly GitHub pull sync & deterministic correction capture.

Covers:
- ``github_pull_sync``: strict repo validation, cursor key formatting, read-only
  ``gh api`` invocation contract, PR vs Issue ``InboundEvent`` normalization,
  bot detection, incremental cursor persistence & monotonic advancement,
  failure safety (no cursor advance on fetch failure), and ``inbound_bus``
  idempotent deduplication & bot filtering;
- ``correction_capture``: volatile token stripping (PR/MR/issue refs, commit
  SHAs, ISO-8601 timestamps, local absolute paths, credential redaction),
  non-actionable / trivial feedback rejection, mandatory
  ``[source:<id>; date:<YYYY-MM-DD>]`` provenance, ``PENDING``-only proposal
  persistence (never auto-applying Playbooks), and Rule-of-Three flagging when
  ``>= 3`` matching corrections accumulate.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from looper.agents import (
    correction_capture,
    github_pull_sync,
    inbound_bus,
    learning_flywheel,
    rule_of_three,
)
from looper.db import digital_employee_autonomy as db_autonomy
from looper.db import inbound_bus_and_learning as db_inbound
from looper.db import system_settings


# ---------------------------------------------------------------------------
# github_pull_sync tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("octocat/hello-world", "octocat/hello-world"),
        ("  org_1/repo.name-2  ", "org_1/repo.name-2"),
    ],
)
def test_validate_github_repo_accepts_strict_owner_name(raw: str, expected: str) -> None:
    assert github_pull_sync.validate_github_repo(raw) == expected
    assert github_pull_sync.cursor_setting_key(raw) == f"github_pull_sync.cursor.{expected}"


@pytest.mark.parametrize(
    "bad_repo",
    [
        "",
        "   ",
        "no-slash",
        "owner/repo/extra",
        "/leading/slash",
        "owner/",
        "/repo",
        "../secret",
        "owner/..",
        "./repo",
        "owner/repo;rm -rf /",
        "owner/repo?foo=bar",
        "owner name/repo",
        None,
        123,
    ],
)
def test_validate_github_repo_rejects_invalid_inputs(bad_repo) -> None:
    with pytest.raises(ValueError):
        github_pull_sync.validate_github_repo(bad_repo)


def test_fetch_github_issues_via_gh_is_read_only_and_uses_devnull(monkeypatch) -> None:
    captured: dict = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout=json.dumps([{"number": 7, "title": "Fix bug"}]),
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    items = github_pull_sync._fetch_github_issues_via_gh(
        "acme/service",
        since="2026-12-15T10:00:00Z",
        per_page=25,
    )
    assert len(items) == 1
    assert items[0]["number"] == 7
    assert captured["cmd"][:4] == ["gh", "api", "--method", "GET"]
    assert "repos/acme/service/issues?" in captured["cmd"][4]
    assert "since=2026-12-15T10%3A00%3A00Z" in captured["cmd"][4]
    assert "per_page=25" in captured["cmd"][4]
    assert "direction=asc" in captured["cmd"][4]
    assert captured["kwargs"]["stdin"] is subprocess.DEVNULL
    assert captured["kwargs"]["timeout"] == 15.0


def test_fetch_github_issues_via_gh_raises_on_nonzero_exit(monkeypatch) -> None:
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(args=cmd, returncode=1, stdout="", stderr="auth required")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="auth required"):
        github_pull_sync._fetch_github_issues_via_gh("acme/service")


def test_issue_item_to_inbound_event_distinguishes_pr_issue_and_bots() -> None:
    pr_item = {
        "id": 9001,
        "number": 42,
        "title": "Add pull sync cursor",
        "body": "Handles NAT deployments",
        "state": "open",
        "updated_at": "2026-12-16T01:00:00Z",
        "html_url": "https://github.com/acme/service/pull/42",
        "pull_request": {"url": "https://api.github.com/repos/acme/service/pulls/42"},
        "user": {"login": "alice", "type": "User"},
    }
    pr_event = github_pull_sync.issue_item_to_inbound_event("acme/service", pr_item, manager_id="mgr-pr")
    assert pr_event.source_kind is inbound_bus.SourceKind.GITHUB
    assert pr_event.entity_kind == "pull_request"
    assert pr_event.entity_ref == "acme/service#42"
    assert pr_event.subject_key == "github:acme/service#42"
    assert pr_event.dedupe_key == "github:acme/service#42:2026-12-16T01:00:00Z"
    assert pr_event.author_id == "alice"
    assert pr_event.is_bot is False
    assert pr_event.routed_manager_id == "mgr-pr"
    assert pr_event.payload_summary["source_system"] == "github"
    assert pr_event.payload_summary["revision"] == "2026-12-16T01:00:00Z"
    assert "Add pull sync cursor" in pr_event.payload_summary["summary"]
    assert pr_event.payload_summary["payload"]["number"] == 42

    bot_issue_by_type = {
        "id": 9002,
        "number": 43,
        "title": "Automated dependency alert",
        "state": "open",
        "updated_at": "2026-12-16T01:05:00Z",
        "user": {"login": "security-scanner", "type": "Bot"},
    }
    ev_bot_type = github_pull_sync.issue_item_to_inbound_event("acme/service", bot_issue_by_type)
    assert ev_bot_type.entity_kind == "issue"
    assert ev_bot_type.entity_ref == "acme/service#43"
    assert ev_bot_type.is_bot is True

    bot_issue_by_suffix = {
        "id": 9003,
        "number": 44,
        "title": "Bump package",
        "state": "open",
        "updated_at": "2026-12-16T01:06:00Z",
        "user": {"login": "dependabot[bot]", "type": "User"},
    }
    ev_bot_suffix = github_pull_sync.issue_item_to_inbound_event("acme/service", bot_issue_by_suffix)
    assert ev_bot_suffix.entity_kind == "issue"
    assert ev_bot_suffix.is_bot is True


def test_sync_github_repo_events_cursor_persistence_dedupe_and_bot_filtering(monkeypatch) -> None:
    settings_store: dict[str, str] = {}
    stored_events: dict[str, dict] = {}
    watches_state: list[dict] = [
        {
            "watch_id": "ew-pr-10",
            "manager_id": "mgr-ops",
            "entity_kind": "pull_request",
            "entity_ref": "github:acme/service#10",
            "state": "watching",
            "last_fingerprint": "",
            "attempt_count": 0,
            "max_attempts": 3,
            "human_takeover": False,
            "bot_allowlist": ["ci-helper[bot]"],
            "metadata": {},
            "updated_at": "2026-12-15T00:00:00Z",
            "created_at": "2026-12-15T00:00:00Z",
        }
    ]

    async def fake_get_settings(keys, *, pool=None):
        return {k: settings_store[k] for k in keys if k in settings_store}

    async def fake_put_settings(values, *, pool=None):
        for k, v in values.items():
            if v is None:
                settings_store.pop(k, None)
            else:
                settings_store[k] = v

    async def fake_get_by_dedupe(dedupe_key, *, pool=None):
        return stored_events.get(dedupe_key)

    async def fake_record_event(**kwargs):
        dk = kwargs["dedupe_key"]
        if dk in stored_events:
            return stored_events[dk], False
        row = {
            "event_id": kwargs.get("event_id") or f"iev-{len(stored_events) + 1}",
            "dedupe_key": dk,
            "source_kind": kwargs["source_kind"],
            "source_ref": kwargs.get("source_ref", ""),
            "subject_key": kwargs.get("subject_key", ""),
            "author_id": kwargs.get("author_id", ""),
            "is_self_bot": bool(kwargs.get("is_self_bot", False)),
            "routed_manager_id": kwargs.get("routed_manager_id"),
            "watch_id": kwargs.get("watch_id"),
            "decision": kwargs["decision"],
            "payload_summary": dict(kwargs.get("payload_summary") or {}),
            "created_at": "2026-12-16T00:00:00Z",
        }
        stored_events[dk] = row
        return row, True

    async def fake_list_watches(manager_id=None, *, state=None, entity_kind=None, pool=None):
        return [w for w in watches_state if manager_id is None or w["manager_id"] == manager_id]

    monkeypatch.setattr(system_settings, "get_settings", fake_get_settings)
    monkeypatch.setattr(system_settings, "put_settings", fake_put_settings)
    monkeypatch.setattr(db_inbound, "get_inbound_event_by_dedupe_key", fake_get_by_dedupe)
    monkeypatch.setattr(db_inbound, "record_inbound_event", fake_record_event)
    monkeypatch.setattr(db_autonomy, "list_watches", fake_list_watches)
    monkeypatch.setattr(db_autonomy, "get_owned_trigger_by_ref", AsyncMock(return_value=None))

    seen_since: list[str | None] = []

    async def run() -> None:
        batch_1 = [
            {
                "id": 100,
                "number": 10,
                "title": "PR with noisy bot",
                "updated_at": "2026-12-16T02:00:00Z",
                "pull_request": {},
                "user": {"login": "noisy-bot[bot]", "type": "Bot"},
            },
            {
                "id": 101,
                "number": 11,
                "title": "Human issue update",
                "updated_at": "2026-12-16T02:10:00Z",
                "user": {"login": "alice", "type": "User"},
            },
            {
                "id": 102,
                "number": 12,
                "title": "Older human PR update",
                "updated_at": "2026-12-16T02:05:00Z",
                "pull_request": {},
                "user": {"login": "bob", "type": "User"},
            },
        ]

        def fetcher_1(repo: str, *, since: str | None = None):
            seen_since.append(since)
            return batch_1

        res1 = await github_pull_sync.sync_github_repo_events(
            "acme/service",
            manager_id="mgr-ops",
            fetcher=fetcher_1,
            now=datetime(2026, 12, 16, 2, 15, tzinfo=UTC),
        )
        assert seen_since == [None]
        assert res1["repo"] == "acme/service"
        assert res1["fetched"] == 3
        assert res1["dispatched"] == 2
        assert res1["deduped"] == 0
        assert res1["filtered"] == 1  # noisy-bot[bot] blocked by EntityWatch bot_allowlist
        # Cursor advances to the chronologically newest updated_at across items.
        assert res1["cursor"] == "2026-12-16T02:10:00Z"
        assert settings_store["github_pull_sync.cursor.acme/service"] == "2026-12-16T02:10:00Z"

        # Second sync replays one existing revision (deduped!) and adds one newer revision.
        batch_2 = [
            batch_1[1],  # Same entity + revision -> deduped by inbound_bus
            {
                "id": 101,
                "number": 11,
                "title": "Human issue update v2",
                "updated_at": "2026-12-16T03:00:00Z",
                "user": {"login": "alice", "type": "User"},
            },
        ]

        async def fetcher_2(repo: str, *, since: str | None = None, per_page: int = 30):
            seen_since.append(since)
            return batch_2

        res2 = await github_pull_sync.sync_github_repo_events(
            "acme/service",
            manager_id="mgr-ops",
            fetcher=fetcher_2,
        )
        assert seen_since == [None, "2026-12-16T02:10:00Z"]
        assert res2["fetched"] == 2
        assert res2["dispatched"] == 1
        assert res2["deduped"] == 1
        assert res2["cursor"] == "2026-12-16T03:00:00Z"
        assert settings_store["github_pull_sync.cursor.acme/service"] == "2026-12-16T03:00:00Z"

        # Empty fetch preserves existing cursor without rewriting it.
        res3 = await github_pull_sync.sync_github_repo_events(
            "acme/service",
            manager_id="mgr-ops",
            fetcher=lambda repo, since=None: [],
        )
        assert res3["fetched"] == 0
        assert res3["dispatched"] == 0
        assert res3["deduped"] == 0
        assert res3["cursor"] == "2026-12-16T03:00:00Z"

        # Fetcher failure must NOT advance or corrupt the stored cursor.
        def failing_fetcher(repo: str, *, since: str | None = None):
            raise RuntimeError("network unreachable")

        with pytest.raises(RuntimeError, match="network unreachable"):
            await github_pull_sync.sync_github_repo_events(
                "acme/service",
                manager_id="mgr-ops",
                fetcher=failing_fetcher,
            )
        assert settings_store["github_pull_sync.cursor.acme/service"] == "2026-12-16T03:00:00Z"

    asyncio.run(run())


# ---------------------------------------------------------------------------
# correction_capture tests
# ---------------------------------------------------------------------------


def test_sanitize_correction_lesson_strips_volatile_tokens_and_redacts_secrets() -> None:
    macos_home_path = "/".join(("", "Users", "alice", "workspace", "app.py"))
    raw = (
        f"  Fix regression from PR #2518 and MR !99 at commit 1234567 and sha 816bded22 "
        f"(full a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2) seen on 2026-12-16T01:41:58Z "
        f"and 2026-12-16T09:30:00+08:00 in {macos_home_path}, /tmp/run.log, "
        f"and /var/folders/ab/cd/T/trace.txt; never log Bearer eyJhbGciOiJIUzI1NiJ9.secret, "
        f"ghp_1234567890abcdef123456, or sk-testkey1234567890abcd.   "
    )
    cleaned = correction_capture.sanitize_correction_lesson(raw)

    assert "#2518" not in cleaned
    assert "!99" not in cleaned
    assert cleaned.count("#<id>") == 2
    assert "1234567" not in cleaned
    assert "816bded22" not in cleaned
    assert "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2" not in cleaned
    assert "commit <sha>" in cleaned
    assert cleaned.count("<sha>") == 3
    assert "2026-12-16T01:41:58Z" not in cleaned
    assert "2026-12-16T09:30:00+08:00" not in cleaned
    assert cleaned.count("<timestamp>") == 2
    assert macos_home_path not in cleaned
    assert "/tmp/run.log" not in cleaned
    assert "/var/folders/ab/cd/T/trace.txt" not in cleaned
    assert cleaned.count("<path>") == 3
    assert "eyJhbGciOiJIUzI1NiJ9" not in cleaned
    assert "ghp_1234567890abcdef123456" not in cleaned
    assert "sk-testkey1234567890abcd" not in cleaned
    assert cleaned.count("[REDACTED]") == 3
    assert "  " not in cleaned


def test_sanitize_correction_lesson_preserves_normal_words_and_plain_numbers() -> None:
    text = "Always retry with exponential backoff up to 3600000 ms after defaced header checks."
    cleaned = correction_capture.sanitize_correction_lesson(text)
    # Plain digits without 'commit' prefix and pure-alpha English words must remain intact.
    assert "3600000" in cleaned
    assert "defaced" in cleaned
    assert "<sha>" not in cleaned


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "ok",
        "OK!",
        "LGTM",
        "retry",
        "继续",
        "重试。",
        "short text",
    ],
)
def test_is_actionable_correction_rejects_trivial_and_short_inputs(text: str) -> None:
    assert correction_capture.is_actionable_correction(text) is False


def test_is_actionable_correction_accepts_substantive_feedback() -> None:
    assert (
        correction_capture.is_actionable_correction(
            "Always run unit tests before creating a pull request."
        )
        is True
    )
    assert (
        correction_capture.is_actionable_correction(
            "每次修改数据库迁移后必须同时补充回滚测试验证"
        )
        is True
    )


def test_capture_human_correction_rejects_non_actionable_without_db_writes(monkeypatch) -> None:
    create_mock = AsyncMock()
    list_mock = AsyncMock()
    monkeypatch.setattr(db_inbound, "create_learning_proposal", create_mock)
    monkeypatch.setattr(db_inbound, "list_learning_proposals", list_mock)

    async def run() -> None:
        result = await correction_capture.capture_human_correction(
            manager_id="mgr-dev",
            source_id="chat-1",
            raw_feedback="lgtm!",
            now=datetime(2026, 12, 16, 1, 0, tzinfo=UTC),
        )
        assert result["captured"] is False
        assert result["reason"] == "non_actionable"
        create_mock.assert_not_awaited()
        list_mock.assert_not_awaited()

    asyncio.run(run())


def test_capture_human_correction_persists_pending_only_with_provenance_and_rule_of_three(
    monkeypatch,
) -> None:
    stored_proposals: list[dict] = []
    playbook_mutator = AsyncMock()

    async def fake_create_proposal(**kwargs):
        row = {
            "proposal_id": kwargs["proposal_id"],
            "manager_id": kwargs["manager_id"],
            "target_kind": kwargs["target_kind"],
            "target_ref": kwargs["target_ref"],
            "title": kwargs["title"],
            "rationale": kwargs["rationale"],
            "base_sha256": kwargs["base_sha256"],
            "proposed_diff": kwargs["proposed_diff"],
            "proposed_content": kwargs["proposed_content"],
            "status": kwargs["status"],
            "reviewer_note": kwargs.get("reviewer_note", ""),
            "created_at": "2026-12-16T01:00:00Z",
            "updated_at": "2026-12-16T01:00:00Z",
        }
        stored_proposals.append(row)
        return row

    async def fake_list_proposals(manager_id=None, *, target_kind=None, status=None, limit=100, pool=None):
        return [p for p in stored_proposals if manager_id is None or p["manager_id"] == manager_id]

    monkeypatch.setattr(db_inbound, "create_learning_proposal", fake_create_proposal)
    monkeypatch.setattr(db_inbound, "list_learning_proposals", fake_list_proposals)
    monkeypatch.setattr(db_inbound, "apply_playbook_proposal_atomically", playbook_mutator)

    fixed_now = datetime(2026, 12, 16, 4, 30, tzinfo=UTC)

    async def run() -> None:
        feedbacks = [
            "Never use asyncio.wait_for in PR #2518; always use asyncio.timeout instead.",
            "Replace asyncio.wait_for from commit 816bded22 with asyncio.timeout context manager.",
            "In /tmp/worker.py at 2026-12-16T04:00:00Z avoid asyncio.wait_for and use asyncio.timeout.",
        ]

        results = []
        for idx, fb in enumerate(feedbacks, start=1):
            res = await correction_capture.capture_human_correction(
                manager_id="mgr-review",
                source_id=f"review-thread-{idx}",
                raw_feedback=fb,
                target_kind="playbook",
                target_ref="async-timeouts",
                now=fixed_now,
            )
            results.append(res)

        # Every captured proposal is strictly PENDING with mandatory provenance and sanitized content.
        for idx, res in enumerate(results, start=1):
            assert res["captured"] is True
            prop = res["proposal"]
            assert prop["status"] == learning_flywheel.ProposalStatus.PENDING.value
            expected_prov = f"[source:review-thread-{idx}; date:2026-12-16]"
            assert expected_prov in prop["proposed_content"]
            assert expected_prov in prop["rationale"]
            assert "#2518" not in prop["proposed_content"]
            assert "816bded22" not in prop["proposed_content"]
            assert "/tmp/worker.py" not in prop["proposed_content"]
            assert "2026-12-16T04:00:00Z" not in prop["proposed_content"]

        # Playbooks must NEVER be auto-mutated.
        playbook_mutator.assert_not_awaited()

        # First two corrections are below Rule-of-Three threshold; third triggers promotion candidate.
        assert results[0]["rule_of_three"] == []
        assert results[1]["rule_of_three"] == []
        assert len(results[2]["rule_of_three"]) == 1
        candidate = results[2]["rule_of_three"][0]
        assert candidate["manager_id"] == "mgr-review"
        assert candidate["target_kind"] == "playbook"
        assert candidate["normalized_tag"] == "async-timeouts"
        assert candidate["count"] == 3
        assert candidate["recommendation"] == rule_of_three.RECOMMENDATION_PROMOTE
        assert candidate["status_breakdown"] == {"pending": 3}

    asyncio.run(run())


def test_capture_human_correction_supports_knowledge_note_and_validates_inputs(monkeypatch) -> None:
    stored: list[dict] = []

    async def fake_create_proposal(**kwargs):
        stored.append(dict(kwargs))
        return dict(kwargs)

    async def fake_list_proposals(manager_id=None, **kwargs):
        return list(stored)

    monkeypatch.setattr(db_inbound, "create_learning_proposal", fake_create_proposal)
    monkeypatch.setattr(db_inbound, "list_learning_proposals", fake_list_proposals)

    async def run() -> None:
        res = await correction_capture.capture_human_correction(
            manager_id="mgr-docs",
            source_id="note-feedback-1",
            raw_feedback="Always redact Bearer topsecret-token-value before archiving incident notes.",
            target_kind="knowledge_note",
            target_ref="ops/incident-hygiene.md",
            now=datetime(2026, 12, 16, 8, 0, tzinfo=UTC),
        )
        assert res["captured"] is True
        assert res["proposal"]["target_kind"] == "knowledge_note"
        assert res["proposal"]["target_ref"] == "ops/incident-hygiene.md"
        assert res["proposal"]["status"] == "pending"
        assert "[REDACTED]" in res["sanitized_lesson"]
        assert "topsecret-token-value" not in res["proposal"]["proposed_content"]

        with pytest.raises(ValueError, match="unsupported target_kind"):
            await correction_capture.capture_human_correction(
                manager_id="mgr-docs",
                source_id="s1",
                raw_feedback="Always keep validation strict and explicit.",
                target_kind="invalid_kind",
            )

        with pytest.raises(ValueError, match="source_id"):
            await correction_capture.capture_human_correction(
                manager_id="mgr-docs",
                source_id="   ",
                raw_feedback="Always keep validation strict and explicit.",
            )

    asyncio.run(run())
