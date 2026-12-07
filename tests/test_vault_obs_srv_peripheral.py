"""The obs-srv knowledge vault backend outside the three tools: project ``knowledge_dir``, the status probe, the
outbound level of a remote service, and what the directory-based protections say when there is no directory."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import (claude_code_entry, knowledge_directory, projects, task_manager_dirs, vault,
                           vault_obs_srv)
from looper.agents.action_levels import ActionLevel
from looper.agents.ops import Turn, levels
from looper.agents.v1_domains import settings_pages
from tests.test_tool_levels import _every_tool
from tests.test_vault_obs_srv import Fake, TOKEN

INSIDE, MACHINE, EXTERNAL, UNKNOWN = (ActionLevel.INSIDE, ActionLevel.MACHINE, ActionLevel.EXTERNAL,
                                      ActionLevel.UNKNOWN)


@pytest.fixture
def fake():
    server = Fake()
    yield server
    server.server.shutdown()
    server.server.server_close()


def _obs(url: str, tmp_path: Path, **extra: Any) -> vault.VaultConfig:
    token = tmp_path / "token"
    token.write_text(TOKEN)
    return vault.check_config({"backend": "obs-srv", "obs_srv_root": "codex-mem", "obs_srv_url": url,
                               "obs_srv_token_file": str(token), **extra})


# ---- the URL's level -------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("url", "loopback"), [
    ("http://127.0.0.1:8080", True), ("http://127.1.2.3", True), ("http://localhost:8080/x", True),
    ("https://obs.localhost", True), ("http://[::1]:9", True), ("http://[::ffff:127.0.0.1]:9", True),
    ("http://192.168.1.5:8080", False), ("http://10.0.0.1", False), ("https://obs.example.test", False),
    ("http://host.docker.internal:8080", False), ("http://localhost.example.test", False),
    ("http://0.0.0.0:8080", False), ("http://[::]:9", False), ("not a url", False), ("", False), (None, False),
])
def test_only_a_loopback_host_is_this_machine(url, loopback):
    assert vault_obs_srv.is_loopback_url(url) is loopback


def _level(name: str, arguments: dict[str, Any]) -> ActionLevel:
    turn = Turn(channel="lark", chat="oc_team", message_id="m-1", sender="ou_me", group=True)
    return asyncio.run(levels.level_of(_every_tool()[name], arguments, turn))


@pytest.mark.parametrize(("url", "level"), [
    ("http://127.0.0.1:8080", MACHINE), ("http://localhost:8080", MACHINE),
    ("https://obs.example.test", EXTERNAL), ("http://192.168.1.5:8080", EXTERNAL),
])
def test_a_note_written_to_a_remote_obs_srv_is_external(monkeypatch, tmp_path, url, level):
    monkeypatch.setattr(vault, "active", AsyncMock(return_value=_obs(url, tmp_path, writable=["notes/"])))
    assert _level("looper_vault_write", {"path": "notes/a.md", "content": "x"}) is level


def test_a_note_written_to_a_directory_is_machine_and_an_unreadable_setting_is_reviewed(monkeypatch, tmp_path):
    (tmp_path / "notes").mkdir()
    files = vault.check_config({"path": str(tmp_path), "writable": ["notes/"]})
    monkeypatch.setattr(vault, "active", AsyncMock(return_value=files))
    assert _level("looper_vault_write", {"path": "notes/a.md"}) is MACHINE
    monkeypatch.setattr(vault, "active", AsyncMock(return_value=None))
    assert _level("looper_vault_write", {"path": "notes/a.md"}) is MACHINE
    monkeypatch.setattr(vault, "active", AsyncMock(side_effect=RuntimeError("database is down")))
    assert _level("looper_vault_write", {"path": "notes/a.md"}) is UNKNOWN


def test_reads_of_a_remote_obs_srv_stay_inside(monkeypatch, tmp_path):
    monkeypatch.setattr(vault, "active", AsyncMock(return_value=_obs("https://obs.example.test", tmp_path)))
    assert _level("looper_vault_search", {"query": "x"}) is INSIDE
    assert _level("looper_vault_read", {"path": "a.md"}) is INSIDE


@pytest.mark.parametrize(("body", "level"), [
    ({"path": "/srv/notes"}, MACHINE),
    ({"backend": "obs-srv", "obs_srv_url": "http://127.0.0.1:8080"}, MACHINE),
    ({"backend": "obs-srv", "obs_srv_url": "https://obs.example.test"}, EXTERNAL),
    ({"backend": "obs-srv"}, EXTERNAL),  # no URL named: not shown to be this machine
    ({"backend": "obs-srv", "obs_srv_url": 7}, EXTERNAL),
    ({"backend": "files", "path": "/srv/notes"}, MACHINE),
])
def test_pointing_the_vault_at_a_remote_obs_srv_is_external(body, level):
    assert _level("looper_settings", {"action": "knowledge_vault", "knowledge_vault": body}) is level
    assert _level("looper_settings", {"action": "knowledge_vault"}) is MACHINE
    assert _level("looper_settings", {"action": "scheduler"}) is INSIDE


# ---- knowledge_dir ---------------------------------------------------------------------------------------------

def test_an_obs_srv_knowledge_dir_is_checked_by_shape_without_touching_a_directory(tmp_path):
    config = _obs("http://127.0.0.1:8080", tmp_path)
    assert config.path is None
    assert knowledge_directory.validate(config, "projects/example") == "projects/example"
    assert knowledge_directory.validate(config, None) is None
    for value in ("../notes", "/notes", ".notes", "notes//x", ""):
        with pytest.raises(ValueError, match="knowledge_dir"):
            knowledge_directory.validate(config, value)


def test_a_project_knowledge_dir_under_obs_srv_is_accepted_not_refused_as_needing_files(monkeypatch, tmp_path):
    config = _obs("http://127.0.0.1:8080", tmp_path)
    monkeypatch.setattr(vault, "load_any", AsyncMock(return_value=(config, None)))
    asyncio.run(projects._validate_knowledge_dir({"knowledge_dir": "projects/example"}))
    asyncio.run(projects._validate_knowledge_dir({"knowledge_dir": None}))
    asyncio.run(projects._validate_knowledge_dir({}))
    with pytest.raises(projects.RequestError, match="knowledge_dir"):  # the shape is checked at the field too
        projects._project_fields({"knowledge_dir": "../x"}, update=True)
    monkeypatch.setattr(vault, "load_any", AsyncMock(return_value=(None, None)))
    with pytest.raises(projects.RequestError, match="not configured"):
        asyncio.run(projects._validate_knowledge_dir({"knowledge_dir": "projects/example"}))
    monkeypatch.setattr(vault, "load_any", AsyncMock(return_value=(None, "the knowledge vault setting no longer holds")))
    with pytest.raises(projects.RequestError, match="no longer holds"):
        asyncio.run(projects._validate_knowledge_dir({"knowledge_dir": "projects/example"}))


def test_a_files_knowledge_dir_is_still_checked_on_disk(monkeypatch, tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "linked").symlink_to(tmp_path / "real", target_is_directory=True)
    config = vault.check_config({"path": str(tmp_path), "writable": []})
    monkeypatch.setattr(vault, "load_any", AsyncMock(return_value=(config, None)))
    with pytest.raises(projects.RequestError, match="symbolic link"):
        asyncio.run(projects._validate_knowledge_dir({"knowledge_dir": "linked/notes"}))


# ---- the backend probe -----------------------------------------------------------------------------------------

def test_the_settings_view_asks_obs_srv_only_when_asked(monkeypatch, tmp_path, fake):
    monkeypatch.setattr(vault, "load_any", AsyncMock(return_value=(_obs(fake.url, tmp_path), None)))
    fake.respond = lambda route, body: (200, {"total": 0, "hits": []})
    plain = asyncio.run(vault.settings_view())
    assert "probe" not in plain and fake.requests == []
    probed = asyncio.run(vault.settings_view(probe=True))
    assert probed["probe"] == {"ok": True, "problem": None}
    assert [r["route"] for r in fake.requests] == ["/v1/search"] and fake.requests[0]["auth"] == f"Bearer {TOKEN}"
    assert TOKEN not in json.dumps(probed)
    assert {key: value for key, value in probed.items() if key != "probe"} == plain


def test_a_rejected_token_and_an_unreachable_service_are_a_failed_probe(monkeypatch, tmp_path, fake):
    monkeypatch.setattr(vault, "load_any", AsyncMock(return_value=(_obs(fake.url, tmp_path), None)))
    fake.respond = lambda route, body: (401, {"error": {"code": "unauthorized", "message": "bad key"}})
    refused = asyncio.run(vault.settings_view(probe=True))["probe"]
    assert refused["ok"] is False and "rejected the token" in refused["problem"] and TOKEN not in refused["problem"]
    fake.server.shutdown()
    fake.server.server_close()
    down = asyncio.run(vault.settings_view(probe=True))["probe"]
    assert down["ok"] is False and "unreachable" in down["problem"]


@pytest.mark.parametrize("via", ["stored", "file"])
def test_probe_redacts_a_stored_or_file_token_echoed_in_an_error(monkeypatch, tmp_path, fake, via):
    token_file = tmp_path / "token"
    token_file.write_text(f"{TOKEN}\n")
    raw = {"backend": "obs-srv", "obs_srv_scope": "whole_vault", "obs_srv_url": fake.url,
           **({"obs_srv_token": TOKEN} if via == "stored" else {"obs_srv_token_file": str(token_file)})}
    config = vault.check_config(raw)
    monkeypatch.setattr(vault, "load_any", AsyncMock(return_value=(config, None)))
    fake.respond = lambda route, body: (401, {"error": {"code": "unauthorized", "message": f"bad bearer {TOKEN}"}})
    probed = asyncio.run(vault.settings_view(probe=True))["probe"]
    assert probed["ok"] is False
    assert TOKEN not in probed["problem"]
    assert "[redacted]" in probed["problem"]


def test_the_files_backend_has_nothing_to_probe(monkeypatch, tmp_path):
    config = vault.check_config({"path": str(tmp_path), "writable": []})
    monkeypatch.setattr(vault, "load_any", AsyncMock(return_value=(config, None)))
    assert "probe" not in asyncio.run(vault.settings_view(probe=True))


def test_the_operation_passes_probe_only_for_the_vault_and_only_when_true(monkeypatch):
    seen: list[Any] = []

    async def view(**kwargs: Any) -> dict:
        seen.append(kwargs)
        return {}

    monkeypatch.setattr(settings_pages.vault, "settings_view", view)
    operation = SimpleNamespace(operation_id="knowledge_vault.get")
    for arguments in ({}, {"probe": False}, {"probe": True}):
        asyncio.run(settings_pages.run(None, operation, arguments, None, {}))
    assert seen == [{}, {}, {"probe": True}]
    assert next(op for op in settings_pages.OPERATIONS if op.operation_id == "knowledge_vault.get").request[
        "properties"] == {"probe": {"type": "boolean"}}


class _Opener:
    """The operator-API opener of ``claude-code status``: records each request's path and body."""

    def __init__(self, vault_answers: list[dict]) -> None:
        self.requests: list[tuple[str, dict, float]] = []
        self.vault_answers = list(vault_answers)

    def open(self, request, timeout: float):
        path = request.full_url.rsplit("/api/v1/", 1)[1]
        self.requests.append((path, json.loads(request.data), timeout))
        result = self.vault_answers.pop(0) if path == "knowledge_vault/get" else {"enabled": False}
        return io.BytesIO(json.dumps({"status": "ok", "result": result}).encode())


def _retrieval(monkeypatch, tmp_path, answers: list[dict]) -> tuple[tuple[dict, dict], _Opener]:
    from looper import ops_config
    from looper.agents import operator_auth

    opener = _Opener(answers)
    monkeypatch.setattr(ops_config, "load", lambda *a, **k: SimpleNamespace(runtime_root=tmp_path))
    monkeypatch.setattr(claude_code_entry, "_retrieval_url", lambda ops: "http://127.0.0.1:18768")
    monkeypatch.setattr(operator_auth, "read_token", lambda root: "operator-token")
    monkeypatch.setattr(claude_code_entry, "build_opener", lambda *a: opener)
    return claude_code_entry._retrieval_settings(SimpleNamespace(runtime_root=str(tmp_path), config=None)), opener


def test_status_asks_for_the_probe_only_of_a_configured_obs_srv(monkeypatch, tmp_path):
    remote = {"configured": True, "backend": "obs-srv", "obs_srv_url": "http://127.0.0.1:8080", "manager_read": True,
              "problem": None}
    (vault_view, _), opener = _retrieval(monkeypatch, tmp_path, [remote, {**remote, "probe": {"ok": True, "problem": None}}])
    assert [(path, body) for path, body, _ in opener.requests] == [
        ("knowledge_vault/get", {}), ("knowledge_vault/get", {"probe": True}), ("leads/settings_get", {})]
    assert opener.requests[1][2] > opener.requests[0][2]  # the probe may wait on the backend
    assert vault_view["probe"]["ok"] is True
    files = {"configured": True, "path": "/srv/notes", "manager_read": True, "problem": None}
    _, opener = _retrieval(monkeypatch, tmp_path, [files])
    assert [(path, body) for path, body, _ in opener.requests] == [("knowledge_vault/get", {}),
                                                                   ("leads/settings_get", {})]
    unconfigured = {"configured": False, "backend": "obs-srv", "obs_srv_url": "http://x", "problem": "broken"}
    _, opener = _retrieval(monkeypatch, tmp_path, [unconfigured])
    assert len(opener.requests) == 2


def _status(monkeypatch, tmp_path, vault_view: dict) -> tuple[int, str]:
    monkeypatch.setattr(claude_code_entry, "settings_path", lambda: tmp_path / "settings.json")
    monkeypatch.setattr(claude_code_entry, "fetch_profile",
                        lambda *_: claude_code_entry.Fetched(claude_code_entry.OK, text="Name: Ada"))
    monkeypatch.setattr(claude_code_entry, "_claude", lambda _: "claude")
    monkeypatch.setattr(claude_code_entry, "_claude_mcp", lambda *_: SimpleNamespace(returncode=0))
    monkeypatch.setattr(claude_code_entry, "_retrieval_settings", lambda args: (vault_view, {"enabled": False}))
    out = io.StringIO()
    code = claude_code_entry.status_command(SimpleNamespace(runtime_root=str(tmp_path), config=None), out=out)
    return code, out.getvalue()


_REMOTE = {"configured": True, "backend": "obs-srv", "obs_srv_url": "https://obs.example.test", "manager_read": True,
           "problem": None, "path": None}


def test_status_shows_the_backend_and_its_probe(monkeypatch, tmp_path):
    code, text = _status(monkeypatch, tmp_path, {**_REMOTE, "probe": {"ok": True, "problem": None}})
    assert code == claude_code_entry.OK
    assert "knowledge vault backend: obs-srv (https://obs.example.test); probe: ok" in text
    assert "knowledge vault for the Manager: readable (obs-srv at https://obs.example.test)" in text
    assert "root None" not in text


def test_status_is_unhealthy_when_the_obs_srv_probe_fails(monkeypatch, tmp_path):
    code, text = _status(monkeypatch, tmp_path, {**_REMOTE, "probe": {"ok": False, "problem": "obs-srv rejected the token"}})
    assert code == claude_code_entry.EMPTY
    assert "probe: failed: obs-srv rejected the token" in text
    assert "knowledge vault for the Manager: off: obs-srv rejected the token" in text
    code, text = _status(monkeypatch, tmp_path, _REMOTE)  # a server that does not probe
    assert code == claude_code_entry.EMPTY and "probe: not probed" in text


def test_status_reports_unattended_vault_writes(monkeypatch, tmp_path):
    """The deploy readback prints enabled or disabled and the typed reason from knowledge_vault.get."""
    code, text = _status(monkeypatch, tmp_path, {
        **_REMOTE, "unattended_writes": {"enabled": False, "reason": "no_generated_folders"}})
    assert code == claude_code_entry.EMPTY
    assert "unattended vault writes: disabled (no_generated_folders)" in text
    code, text = _status(monkeypatch, tmp_path, {
        **_REMOTE, "probe": {"ok": True, "problem": None},
        "unattended_writes": {"enabled": True, "reason": "registered"}})
    assert code == claude_code_entry.OK
    assert "unattended vault writes: enabled (registered)" in text
    _, text = _status(monkeypatch, tmp_path, _REMOTE)
    assert "unattended vault writes: unknown" in text
    _, text = _status(monkeypatch, tmp_path, {**_REMOTE, "unattended_writes": {"enabled": "yes", "reason": 3}})
    assert "unattended vault writes: unknown" in text


def test_an_undefined_unattended_reason_prints_unknown(monkeypatch, tmp_path):
    """A reason outside the five ``knowledge_vault.get`` values is not shown as a real state."""
    _, text = _status(monkeypatch, tmp_path, {
        **_REMOTE, "unattended_writes": {"enabled": True, "reason": "not-a-reason"}})
    assert "unattended vault writes: unknown" in text
    assert "not-a-reason" not in text


def test_status_of_a_files_vault_is_unchanged(monkeypatch, tmp_path):
    code, text = _status(monkeypatch, tmp_path, {"configured": True, "path": "/srv/notes", "manager_read": True,
                                                  "problem": None})
    assert code == claude_code_entry.OK
    assert "knowledge vault for the Manager: readable (root /srv/notes)" in text
    assert "backend" not in text and "probe" not in text


# ---- no directory, so nothing for the directory protections to hold --------------------------------------------

def test_an_obs_srv_vault_names_no_directory_for_the_confinement_record_and_says_so(monkeypatch, tmp_path):
    from looper.db import system_settings

    stored = {"backend": "obs-srv", "obs_srv_root": "codex-mem", "obs_srv_url": "https://obs.example.test",
              "obs_srv_token": "t" * 8}
    monkeypatch.setattr(system_settings, "get_settings",
                        AsyncMock(return_value={vault.SETTING_KEY: json.dumps(stored)}))
    assert asyncio.run(vault.configured_paths()) == ()
    places = asyncio.run(task_manager_dirs.unconfined_places())
    assert all(kind is not task_manager_dirs.Kind.VAULT for kind, _ in places)
    config = vault.check_config(stored)
    assert vault.local_protection_note(config) == {"vault_protection": vault.NO_LOCAL_DIRECTORY}
    assert "no directory on this machine" in vault.NO_LOCAL_DIRECTORY


def test_a_mixed_stored_setting_under_obs_srv_still_names_no_directory(monkeypatch, tmp_path):
    from looper.db import system_settings

    stored = {"backend": "obs-srv", "obs_srv_root": "codex-mem", "obs_srv_url": "https://obs.example.test",
              "obs_srv_token": "t" * 8,
              "path": str(tmp_path), "worktree_root": str(tmp_path / "wt")}
    monkeypatch.setattr(system_settings, "get_settings",
                        AsyncMock(return_value={vault.SETTING_KEY: json.dumps(stored)}))
    assert asyncio.run(vault.configured_paths()) == ()


def test_the_files_backend_adds_no_protection_note(tmp_path):
    assert vault.local_protection_note(vault.check_config({"path": str(tmp_path), "writable": []})) == {}
    assert vault.local_protection_note(None) == {}
