"""A missing Claude Code or agy CLI keeps its old message unless the container recorded a problem."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from looper.agents import container_agent_clis, self_check
from looper.agents.runtimes import agy_login, instructions
from looper.agents.runtimes.agy import AgyRuntime
from looper.agents.runtimes.claude_code import ClaudeCodeRuntime


def _state(tmp_path: Path, monkeypatch, tools: dict) -> None:
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"tools": tools}), encoding="utf-8")
    monkeypatch.setenv("LOOPER_AGENT_CLI_STATE", str(path))


def test_missing_messages_stay_exact_without_a_state_file(monkeypatch) -> None:
    monkeypatch.delenv("LOOPER_AGENT_CLI_STATE", raising=False)
    assert container_agent_clis.install_problem("claude-code") is None
    assert container_agent_clis.annotate_missing("agy", "Agy is not installed") == "Agy is not installed"
    monkeypatch.setattr(self_check.shutil, "which", lambda _command: None)
    checks = self_check.check_claude()
    assert checks[0].detail == "`claude` is not on PATH"
    assert checks[0].fix == self_check.CLAUDE_INSTALL_FIX
    agy = asyncio.run(self_check.agy_login_check())
    assert agy.detail == "not checked: Agy is not installed"
    monkeypatch.setattr(agy_login.shutil, "which", lambda _command: None)
    assert asyncio.run(agy_login.login_view()) == {"state": "unknown", "detail": "Agy is not installed"}
    assert ClaudeCodeRuntime().probe("/no/such/claude-binary").error == "'/no/such/claude-binary' was not found"


def test_failed_or_disabled_install_is_appended(tmp_path: Path, monkeypatch) -> None:
    _state(tmp_path, monkeypatch, {
        "claude-code": {
            "status": "failed",
            "reason": "download failed: HTTP 500",
            "manual_command": "curl -fsSL -o /var/lib/looper-agent-clis/bin/claude 'https://downloads.example.invalid/claude'",
        },
        "agy": {
            "status": "disabled",
            "reason": "LOOPER_INSTALL_AGY=0",
            "manual_command": "curl -fsSL -o /tmp/looper-agent-cli.tar.gz 'https://releases.example.invalid/agy.tar.gz'",
        },
    })
    monkeypatch.setattr(self_check.shutil, "which", lambda _command: None)
    checks = self_check.check_claude()
    assert checks[0].detail.startswith("`claude` is not on PATH: download failed: HTTP 500")
    assert "Install manually: curl -fsSL" in checks[0].detail
    assert checks[0].fix.startswith("curl -fsSL")
    agy = asyncio.run(self_check.agy_login_check())
    assert agy.detail.startswith("not checked: Agy is not installed: LOOPER_INSTALL_AGY=0")
    monkeypatch.setattr(agy_login.shutil, "which", lambda _command: None)
    detail = asyncio.run(agy_login.login_view())["detail"]
    assert detail.startswith("Agy is not installed: LOOPER_INSTALL_AGY=0")
    probe = ClaudeCodeRuntime().probe("/no/such/claude-binary")
    assert probe.error is not None and "download failed: HTTP 500" in probe.error
    previous = instructions._runtime_root
    instructions.configure_runtime_root(tmp_path)
    try:
        agy_probe = AgyRuntime().probe("/no/such/agy-binary")
    finally:
        instructions._runtime_root = previous
    assert agy_probe.error is not None and "LOOPER_INSTALL_AGY=0" in agy_probe.error


def test_installed_state_does_not_change_the_missing_message(tmp_path: Path, monkeypatch) -> None:
    _state(tmp_path, monkeypatch, {"claude-code": {"status": "installed", "reason": "download failed: HTTP 500"}})
    assert container_agent_clis.install_problem("claude-code") is None
    assert container_agent_clis.annotate_missing("claude-code", "`claude` is not on PATH") == "`claude` is not on PATH"
