"""Unit tests for loopercli intent-rules, triage-settings, proactive-preset, and attention ack-stale commands."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from looper import loopercli
from looper.agents import api_v1


class _FakeApi:
    """In-memory stub for loopercli.Api recording every request."""

    def __init__(self, responses: list[tuple[int, dict[str, Any]]]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def call(self, method: str, path: str, body: dict[str, Any] | None = None, *, timeout: float = 120):
        self.calls.append((method, path, body))
        if not self.responses:
            raise AssertionError(f"Unexpected call {method} {path} {body}")
        return self.responses.pop(0)


def _token_file(tmp_path: Path) -> Path:
    path = tmp_path / "operator-token"
    path.write_text("op_synthetic_test_token\n", encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def _patch_api(monkeypatch: pytest.MonkeyPatch, fake: _FakeApi) -> None:
    monkeypatch.setattr(loopercli, "Api", lambda url, token, session=None: fake)


def test_intent_rules_list_add_update_delete(tmp_path, monkeypatch, capsys):
    token = _token_file(tmp_path)
    rule_id = "11111111-1111-4111-8111-111111111111"
    preview_id = "22222222-2222-4222-8222-222222222222"

    # 1. list
    fake = _FakeApi([(200, {"status": "ok", "result": {"generation": 3, "rules": [{"id": rule_id, "version": 1, "position": 1}]}})])
    _patch_api(monkeypatch, fake)
    code = loopercli.main(["--json", "intent-rules", "list", "--operator-token-file", str(token)])
    assert code == 0
    assert fake.calls == [("POST", "/api/v1/intent_rules/list", {})]
    out = json.loads(capsys.readouterr().out)
    assert out["result"]["generation"] == 3

    # 2. add (list -> preview -> confirm)
    fake = _FakeApi([
        (200, {"status": "ok", "result": {"generation": 3, "rules": [{"id": rule_id, "version": 1, "position": 1}]}}),
        (200, {"status": "ok", "result": {"preview_id": preview_id, "required_acceptance": []}}),
        (200, {"status": "ok", "result": {"generation": 4, "rules": []}}),
    ])
    _patch_api(monkeypatch, fake)
    code = loopercli.main([
        "--json", "intent-rules", "add",
        "--intent-type", "bug_report",
        "--action", "record_only",
        "--operator-token-file", str(token),
    ])
    assert code == 0
    assert [c[1] for c in fake.calls] == [
        "/api/v1/intent_rules/list",
        "/api/v1/intent_rules/preview",
        "/api/v1/intent_rules/confirm",
    ]
    preview_body = fake.calls[1][2]
    assert preview_body["expected_generation"] == 3
    assert preview_body["change"]["kind"] == "rule_create"
    assert preview_body["change"]["rule"]["position"] == 2
    assert preview_body["change"]["rule"]["intent_type"] == "bug_report"
    assert preview_body["change"]["rule"]["action"] == "record_only"
    assert fake.calls[2][2] == {"preview_id": preview_id, "acceptance": []}
    capsys.readouterr()

    # 3. add with --dry-run stops after preview
    fake = _FakeApi([
        (200, {"status": "ok", "result": {"generation": 4, "rules": []}}),
        (200, {"status": "ok", "result": {"preview_id": preview_id, "required_acceptance": ["source_migration"]}}),
    ])
    _patch_api(monkeypatch, fake)
    code = loopercli.main([
        "--json", "intent-rules", "add",
        "--action", "push_for_confirmation",
        "--dry-run",
        "--operator-token-file", str(token),
    ])
    assert code == 0
    assert len(fake.calls) == 2
    capsys.readouterr()

    # 4. update (auto-resolves expected_version from list)
    fake = _FakeApi([
        (200, {"status": "ok", "result": {"generation": 4, "rules": [{"id": rule_id, "version": 2, "position": 1}]}}),
        (200, {"status": "ok", "result": {"preview_id": preview_id, "required_acceptance": []}}),
        (200, {"status": "ok", "result": {"generation": 5, "rules": []}}),
    ])
    _patch_api(monkeypatch, fake)
    code = loopercli.main([
        "--json", "intent-rules", "update",
        "--rule-id", rule_id,
        "--no-enabled",
        "--position", "3",
        "--operator-token-file", str(token),
    ])
    assert code == 0
    assert fake.calls[1][2]["change"] == {
        "kind": "rule_update",
        "rule_id": rule_id,
        "expected_version": 2,
        "fields": {"position": 3, "enabled": False},
    }
    capsys.readouterr()

    # 5. delete (with required acceptance -> returns EXIT_CONFIRM without --yes, succeeds with --yes)
    fake = _FakeApi([
        (200, {"status": "ok", "result": {"generation": 5, "rules": [{"id": rule_id, "version": 3, "position": 1}]}}),
        (200, {"status": "ok", "result": {"preview_id": preview_id, "required_acceptance": ["source_migration"]}}),
    ])
    _patch_api(monkeypatch, fake)
    code = loopercli.main([
        "intent-rules", "delete",
        "--rule-id", rule_id,
        "--operator-token-file", str(token),
    ])
    assert code == loopercli.EXIT_CONFIRM
    assert "source_migration" in capsys.readouterr().out

    fake = _FakeApi([
        (200, {"status": "ok", "result": {"generation": 5, "rules": [{"id": rule_id, "version": 3, "position": 1}]}}),
        (200, {"status": "ok", "result": {"preview_id": preview_id, "required_acceptance": ["source_migration"]}}),
        (200, {"status": "ok", "result": {"generation": 6, "rules": []}}),
    ])
    _patch_api(monkeypatch, fake)
    code = loopercli.main([
        "--json", "intent-rules", "delete",
        "--rule-id", rule_id,
        "--yes",
        "--operator-token-file", str(token),
    ])
    assert code == 0
    assert fake.calls[2][2] == {"preview_id": preview_id, "acceptance": ["source_migration"]}
    capsys.readouterr()


def test_triage_settings_get_and_set(tmp_path, monkeypatch, capsys):
    token = _token_file(tmp_path)

    fake = _FakeApi([(200, {"status": "ok", "result": {"enabled": False, "max_turns_per_day": 12}})])
    _patch_api(monkeypatch, fake)
    code = loopercli.main(["--json", "triage-settings", "get", "--operator-token-file", str(token)])
    assert code == 0
    assert fake.calls == [("POST", "/api/v1/triage_settings/get", {})]
    assert json.loads(capsys.readouterr().out)["result"] == {"enabled": False, "max_turns_per_day": 12}

    # set with --yes auto-confirms needs_confirmation
    fake = _FakeApi([
        (202, {"status": "needs_confirmation", "confirmation_id": "conf-1", "impact": "Enable triage?", "expires_in_seconds": 600}),
        (200, {"status": "ok", "result": {"enabled": True, "max_turns_per_day": 20}}),
    ])
    _patch_api(monkeypatch, fake)
    code = loopercli.main([
        "--json", "triage-settings", "set",
        "--enabled", "--max-turns", "20", "--yes",
        "--operator-token-file", str(token),
    ])
    assert code == 0
    assert fake.calls == [
        ("POST", "/api/v1/triage_settings/update", {"enabled": True, "max_turns_per_day": 20}),
        ("POST", "/api/v1/confirm", {"confirmation_id": "conf-1"}),
    ]
    assert json.loads(capsys.readouterr().out)["result"] == {"enabled": True, "max_turns_per_day": 20}

    # set with no fields is usage error
    code = loopercli.main(["triage-settings", "set", "--operator-token-file", str(token)])
    assert code == loopercli.EXIT_USAGE
    capsys.readouterr()


def test_proactive_preset_apply_cli(tmp_path, monkeypatch, capsys):
    token = _token_file(tmp_path)
    fake = _FakeApi([
        (200, {"status": "ok", "result": {"applied": False, "dry_run": True, "preset": "digital_employee_balanced", "changes": []}}),
    ])
    _patch_api(monkeypatch, fake)
    code = loopercli.main([
        "--json", "proactive-preset", "apply",
        "--dry-run", "--quiet-start", "23", "--quiet-end", "7", "--daily-cap", "4",
        "--operator-token-file", str(token),
    ])
    assert code == 0
    assert fake.calls == [
        ("POST", "/api/v1/proactive_delivery/apply_preset", {
            "preset": "digital_employee_balanced",
            "quiet_start_hour": 23,
            "quiet_end_hour": 7,
            "daily_dm_cap": 4,
            "dry_run": True,
        }),
    ]
    assert json.loads(capsys.readouterr().out)["result"]["dry_run"] is True


def test_attention_ack_stale_cli_and_generated_subcommands_coexist(tmp_path, monkeypatch, capsys):
    token = _token_file(tmp_path)
    fake = _FakeApi([
        (200, {"status": "ok", "result": {
            "applied": True, "dry_run": False, "older_than_hours": 72,
            "cutoff": "2026-12-12T00:00:00+00:00", "batch_id": "b1",
            "count": 3, "by_kind": {"intents": 3}, "acknowledged": [], "skipped_sections": [],
        }}),
    ])
    _patch_api(monkeypatch, fake)
    code = loopercli.main([
        "--json", "attention", "ack-stale",
        "--older-than-hours", "72", "--kind", "intents",
        "--operator-token-file", str(token),
    ])
    assert code == 0
    assert fake.calls == [
        ("POST", "/api/v1/attention/acknowledge_stale", {
            "older_than_hours": 72,
            "dry_run": False,
            "kinds": ["intents"],
        }),
    ]
    assert json.loads(capsys.readouterr().out)["result"]["count"] == 3

    # Verify generated attention subcommands (summary, ack, undo) still coexist in parser
    parser = loopercli.build_parser(api_v1.document())
    parsed = parser.parse_args(["attention", "summary"])
    assert parsed._generated.path == "/api/v1/attention/summary"
    parsed_stale = parser.parse_args(["attention", "ack-stale", "--dry-run"])
    assert parsed_stale.attention_command == "ack-stale"
    assert parsed_stale.dry_run is True
