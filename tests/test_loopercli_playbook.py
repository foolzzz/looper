"""Tests for `loopercli playbook` (and `playbooks` alias) CLI commands and credential boundaries."""

from __future__ import annotations

import io
import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from typing import Any

import pytest

from looper import loopercli


class _StubServer:
    def __init__(self, handler_fn: Any) -> None:
        self.requests: list[tuple[str, str, dict[str, str], dict[str, Any] | None]] = []
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

            def _handle(self, method: str) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else None
                headers = {k.lower(): v for k, v in self.headers.items()}
                parent.requests.append((method, self.path, headers, body))
                status, payload = handler_fn(method, self.path, headers, body)
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                self._handle("GET")

            def do_POST(self) -> None:
                self._handle("POST")

        self._httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._httpd.server_port}"
        self._thread = Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


def _install_local_operator_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token: str = "op-secret-tok") -> Path:
    home = tmp_path / "home"
    looper_dir = home / ".looper"
    looper_dir.mkdir(parents=True)
    token_path = looper_dir / "operator-token"
    token_path.write_text(token + "\n", encoding="utf-8")
    token_path.chmod(0o600)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("LOOPER_OPERATOR_TOKEN_FILE", raising=False)
    monkeypatch.delenv("LOOPER_CLIENT_FILE", raising=False)
    return token_path


def test_playbook_crud_partial_update_alias_and_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    _install_local_operator_token(tmp_path, monkeypatch, token="op-tok-123")
    # Also place a default ~/.looper/client.json on disk: interactive operator commands must still discover operator-token.
    default_client = tmp_path / "home" / ".looper" / "client.json"
    default_client.write_text(json.dumps({"url": "http://127.0.0.1:9999", "token": "lpc_dummy"}), encoding="utf-8")
    default_client.chmod(0o600)

    store: dict[str, dict[str, Any]] = {}
    seq = [0]

    def handle(_method: str, path: str, headers: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        assert headers.get("authorization") == "Bearer op-tok-123"
        payload = body or {}
        if path == "/api/v1/digital_employees/playbooks_list":
            rows = list(store.values())
            if payload.get("manager_id"):
                rows = [r for r in rows if r["manager_id"] == payload["manager_id"]]
            if payload.get("enabled_only"):
                rows = [r for r in rows if r["enabled"]]
            return 200, {"status": "ok", "result": {"playbooks": rows}}
        if path == "/api/v1/digital_employees/playbooks_upsert":
            pid = payload.get("playbook_id")
            if not pid:
                existing = next(
                    (r for r in store.values() if r["manager_id"] == payload["manager_id"] and r["slug"] == payload["slug"]),
                    None,
                )
                if existing:
                    pid = existing["playbook_id"]
                else:
                    seq[0] += 1
                    pid = f"pb-{seq[0]}"
            row = {
                "playbook_id": pid,
                "manager_id": payload["manager_id"],
                "slug": payload["slug"],
                "title": payload["title"],
                "trigger_keywords": list(payload.get("trigger_keywords") or []),
                "sop_markdown": payload.get("sop_markdown") or "",
                "required_tools": list(payload.get("required_tools") or []),
                "stakes_level": payload.get("stakes_level") or "medium",
                "enabled": bool(payload.get("enabled", True)),
            }
            store[pid] = row
            return 200, {"status": "ok", "result": {"playbook": row}}
        if path == "/api/v1/digital_employees/playbooks_delete":
            pid = payload["playbook_id"]
            if pid not in store:
                return 404, {"status": "error", "error": {"code": "not_found", "message": "not found"}}
            del store[pid]
            return 200, {"status": "ok", "result": {"deleted": pid}}
        if path == "/api/v1/digital_employees/playbooks_match":
            rows = [r for r in store.values() if r["manager_id"] == payload["manager_id"] and r["enabled"]]
            return 200, {
                "status": "ok",
                "result": {
                    "matches": [{"slug": r["slug"], "title": r["title"], "stakes_level": r["stakes_level"], "score": 10} for r in rows],
                    "rendered_markdown": "## Matched SOP\n" + "\n".join(r["sop_markdown"] for r in rows),
                },
            }
        raise AssertionError(f"unexpected path {path}")

    server = _StubServer(handle)
    try:
        sop_file = tmp_path / "triage.md"
        sop_file.write_text("1. Check error logs\n2. Escalate if >1% 5xx\n", encoding="utf-8")

        # 1. put with --sop-file, comma + repeated keywords, and tools
        rc = loopercli.main([
            "playbook", "put", "incident-triage",
            "--url", server.url,
            "--title", "Incident Triage",
            "--sop-file", str(sop_file),
            "--keywords", "incident,5xx",
            "--keywords", "outage",
            "--tools", "looper_tasks,looper_overview",
            "--stakes", "high",
        ])
        assert rc == 0
        capsys.readouterr()

        # 2. list via `playbooks` alias (human table)
        rc = loopercli.main(["playbooks", "list", "--url", server.url])
        assert rc == 0
        out = capsys.readouterr().out
        assert "incident-triage" in out
        assert "Incident Triage" in out
        assert "high" in out

        # 3. update partially via --sop-file - (stdin) preserving untouched title, keywords, tools, stakes
        monkeypatch.setattr(sys, "stdin", io.StringIO("Updated SOP body from stdin\n"))
        rc = loopercli.main([
            "--json", "playbook", "update", "incident-triage",
            "--url", server.url,
            "--sop-file", "-",
        ])
        assert rc == 0
        updated = json.loads(capsys.readouterr().out)["result"]["playbook"]
        assert updated["playbook_id"] == "pb-1"
        assert updated["title"] == "Incident Triage"
        assert updated["trigger_keywords"] == ["incident", "5xx", "outage"]
        assert updated["required_tools"] == ["looper_tasks", "looper_overview"]
        assert updated["stakes_level"] == "high"
        assert updated["sop_markdown"] == "Updated SOP body from stdin\n"

        # 4. get by slug
        rc = loopercli.main(["playbook", "get", "incident-triage", "--url", server.url])
        assert rc == 0
        get_out = capsys.readouterr().out
        assert "Updated SOP body from stdin" in get_out
        assert "playbook_id: pb-1" in get_out

        # 5. match
        rc = loopercli.main(["playbook", "match", "5xx outage", "--url", server.url])
        assert rc == 0
        match_out = capsys.readouterr().out
        assert "incident-triage" in match_out
        assert "Updated SOP body from stdin" in match_out

        # 6. update with no fields fails with EXIT_USAGE
        rc = loopercli.main(["playbook", "update", "incident-triage", "--url", server.url])
        assert rc == loopercli.EXIT_USAGE
        assert "requires at least one field" in capsys.readouterr().err

        # 7. delete by slug resolves playbook_id and removes it
        rc = loopercli.main(["--json", "playbook", "delete", "incident-triage", "--url", server.url])
        assert rc == 0
        assert json.loads(capsys.readouterr().out)["result"]["deleted"] == "pb-1"
        assert store == {}

        # 8. get missing slug returns EXIT_ERROR
        rc = loopercli.main(["playbook", "get", "incident-triage", "--url", server.url])
        assert rc == loopercli.EXIT_ERROR
        assert "not found" in capsys.readouterr().err
    finally:
        server.close()


def test_playbook_refuses_silent_escalation_when_client_file_is_explicit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    _install_local_operator_token(tmp_path, monkeypatch, token="op-tok-secret")
    client_path = tmp_path / "explicit-client.json"
    client_path.write_text(json.dumps({"url": "http://127.0.0.1:9999", "token": "lpc_client"}), encoding="utf-8")
    client_path.chmod(0o600)

    rc = loopercli.main(["--client-file", str(client_path), "playbook", "list"])
    assert rc == loopercli.EXIT_USAGE
    assert "operator token is required" in capsys.readouterr().err

    monkeypatch.setenv("LOOPER_CLIENT_FILE", str(client_path))
    rc2 = loopercli.main(["playbook", "list"])
    assert rc2 == loopercli.EXIT_USAGE
    assert "operator token is required" in capsys.readouterr().err


def test_playbook_get_disambiguates_shared_slug_across_managers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    _install_local_operator_token(tmp_path, monkeypatch, token="op-tok-multi")
    rows = [
        {"playbook_id": "pb-a", "manager_id": "manager", "slug": "triage", "title": "A", "sop_markdown": "a", "enabled": True},
        {"playbook_id": "pb-b", "manager_id": "manager-ops", "slug": "triage", "title": "B", "sop_markdown": "b", "enabled": True},
    ]

    def handle(_method: str, path: str, _headers: dict[str, str], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        assert path == "/api/v1/digital_employees/playbooks_list"
        mid = (body or {}).get("manager_id")
        filtered = [r for r in rows if not mid or r["manager_id"] == mid]
        return 200, {"status": "ok", "result": {"playbooks": filtered}}

    server = _StubServer(handle)
    try:
        rc = loopercli.main(["playbook", "get", "triage", "--url", server.url])
        assert rc == loopercli.EXIT_ERROR
        err = capsys.readouterr().err
        assert "multiple employees" in err and "manager-ops" in err

        rc2 = loopercli.main(["--json", "playbook", "get", "triage", "--manager", "manager-ops", "--url", server.url])
        assert rc2 == 0
        assert json.loads(capsys.readouterr().out)["result"]["playbook"]["playbook_id"] == "pb-b"
    finally:
        server.close()
