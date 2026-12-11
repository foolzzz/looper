"""A run's own vault writes (no operator in the turn) are limited to the registered generated folders, on both
backends; an operator-confirmed write keeps the writable-folder rule; the obs-srv commit reason names task and role."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from looper.agents import vault, vault_obs_srv
from looper.agents.ops import ErrorCode, OpError
from looper.agents.ops import vault as vault_ops

NEW = {"sha256": "a" * 64, "commit": "c0ffee"}


def _files(tmp_path: Path, generated: list[str] | None) -> vault.VaultConfig:
    root = tmp_path / "vault"
    (root / "notes/looper").mkdir(parents=True, exist_ok=True)
    (root / "notes/mine").mkdir(exist_ok=True)
    raw: dict = {"path": str(root), "writable": ["notes"]}
    if generated is not None:
        raw["generated_folders"] = generated
    return vault.check_config(raw)


def _obs(tmp_path: Path, generated: list[str] | None) -> vault.VaultConfig:
    raw: dict = {"backend": "obs-srv", "obs_srv_url": "http://127.0.0.1:9", "obs_srv_token": "tok-value-1",
                 "obs_srv_scope": "whole_vault", "writable": ["notes"]}
    if generated is not None:
        raw["generated_folders"] = generated
    return vault.check_config(raw)


@pytest.fixture(params=["files", "obs-srv"])
def backend(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """(make a config with these generated folders, whether the note at a path was written)."""
    if request.param == "files":
        monkeypatch.setattr(vault, "_git_root_sync", lambda root: None)  # a plain directory: written, no commit

        def written(config: vault.VaultConfig, rel: str) -> bool:
            return (config.path / rel).exists()

        return (lambda generated: _files(tmp_path, generated)), written
    sent = AsyncMock(return_value=NEW)
    monkeypatch.setattr(vault_obs_srv, "write", sent)
    return (lambda generated: _obs(tmp_path, generated)), lambda config, rel: any(
        call.args[1].as_posix() == rel for call in sent.await_args_list)


def _write(config: vault.VaultConfig, path: str, *, attended: bool) -> dict:
    return asyncio.run(vault.write(config, path, "text", None, "why", task_id="t1", who="planner", attended=attended))


def test_unattended_write_outside_the_generated_folders_is_refused(backend) -> None:
    make, written = backend
    config = make(["notes/looper"])
    with pytest.raises(OpError) as caught:
        _write(config, "notes/mine/x.md", attended=False)
    assert caught.value.code is ErrorCode.FORBIDDEN and "notes/looper/" in str(caught.value)
    assert not written(config, "notes/mine/x.md")


def test_unattended_write_with_no_registry_is_refused(backend) -> None:
    make, written = backend
    config = make(None)
    assert config.generated == ()
    with pytest.raises(OpError) as caught:
        _write(config, "notes/looper/x.md", attended=False)
    assert caught.value.code is ErrorCode.FORBIDDEN and "none are registered" in str(caught.value)
    assert not written(config, "notes/looper/x.md")


def test_unattended_write_inside_a_generated_folder_is_written(backend) -> None:
    make, written = backend
    config = make(["notes/looper"])
    _write(config, "notes/looper/sub/x.md", attended=False)
    assert written(config, "notes/looper/sub/x.md")


def test_a_folder_that_only_shares_the_prefix_is_not_generated(backend) -> None:
    make, written = backend
    config = make(["notes/looper"])
    with pytest.raises(OpError):
        _write(config, "notes/looper-extra/x.md", attended=False)
    assert not written(config, "notes/looper-extra/x.md")


def test_attended_write_keeps_the_writable_rule(backend) -> None:
    make, written = backend
    config = make(["notes/looper"])
    _write(config, "notes/mine/x.md", attended=True)
    assert written(config, "notes/mine/x.md")
    with pytest.raises(OpError) as caught:
        _write(config, "elsewhere/x.md", attended=True)
    assert caught.value.code is ErrorCode.FORBIDDEN and not written(config, "elsewhere/x.md")
    empty = make(None)
    _write(empty, "notes/mine/y.md", attended=True)
    assert written(empty, "notes/mine/y.md")


def test_a_roles_tool_call_is_unattended(backend) -> None:
    make, written = backend
    config = make(["notes/looper"])
    usage = vault_ops.VaultUsage()
    for path, ok in (("notes/mine/x.md", False), ("notes/looper/x.md", True)):
        call = vault_ops.run_tool(config, vault_ops.WRITE, {"path": path, "content": "text", "reason": "why"},
                                  task_id="t1", who="worker", worker="w1", usage=usage)
        if ok:
            asyncio.run(call)
        else:
            with pytest.raises(OpError) as caught:
                asyncio.run(call)
            assert caught.value.code is ErrorCode.FORBIDDEN
        assert written(config, path) is ok
    empty = make(None)
    with pytest.raises(OpError) as caught:
        asyncio.run(vault_ops.run_tool(
            empty, vault_ops.WRITE, {"path": "notes/looper/z.md", "content": "text", "reason": "why"},
            task_id="t1", who="worker", worker="w1", usage=vault_ops.VaultUsage()))
    assert caught.value.code is ErrorCode.FORBIDDEN and "none are registered" in str(caught.value)
    assert not written(empty, "notes/looper/z.md")


def test_obs_srv_commit_reason_names_the_task_and_role(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sent = AsyncMock(return_value=NEW)
    monkeypatch.setattr(vault_obs_srv, "write", sent)
    _write(_obs(tmp_path, ["notes/looper"]), "notes/looper/x.md", attended=False)
    assert sent.await_args.args[4] == "looper: t1 planner: why"


def test_the_write_tool_is_offered_only_with_a_registry(tmp_path: Path) -> None:
    assert vault_ops.WRITE not in {t.name for t in vault_ops.tools_for(_files(tmp_path, None))}
    assert vault_ops.WRITE in {t.name for t in vault_ops.tools_for(_files(tmp_path, ["notes/looper"]))}
    assert "looper_vault_write" not in vault_ops.planner_guide(_files(tmp_path, None))
    assert "notes/looper/" in vault_ops.planner_guide(_files(tmp_path, ["notes/looper"]))


@pytest.mark.parametrize("raw", [
    {"generated_folders": ["other"]}, {"generated_folders": ["notes", "notes/"]}, {"generated_folders": "notes"},
    {"generated_folders": ["../notes"]}, {"generated_folders": [3]},
])
def test_the_registry_must_lie_inside_the_writable_folders(tmp_path: Path, raw: dict) -> None:
    root = tmp_path / "vault"
    (root / "notes").mkdir(parents=True)
    with pytest.raises(ValueError):
        vault.check_config({"path": str(root), "writable": ["notes"], **raw})
    with pytest.raises(ValueError):
        vault.check_config({"backend": "obs-srv", "obs_srv_url": "http://127.0.0.1:9", "obs_srv_token": "tok-value-1",
                            "obs_srv_scope": "whole_vault", "writable": ["notes"], **raw})


def test_a_save_that_omits_the_registry_keeps_it_inside_the_new_writable_folders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored: dict[str, str] = {}

    async def get_settings(keys):
        return {k: stored[k] for k in keys if k in stored}

    async def put_settings(values):
        stored.update({k: v for k, v in values.items() if v is not None})

    monkeypatch.setattr(vault.system_settings, "get_settings", get_settings)
    monkeypatch.setattr(vault.system_settings, "put_settings", put_settings)
    monkeypatch.setattr(vault_obs_srv, "probe", AsyncMock(return_value=None))
    stored[vault.SETTING_KEY] = json.dumps({
        "backend": "obs-srv", "obs_srv_url": "http://127.0.0.1:9", "obs_srv_token": "tok-value-1",
        "obs_srv_scope": "whole_vault", "writable": ["notes", "other"], "generated_folders": ["notes/looper", "other/gen"]})
    base = {"backend": "obs-srv", "obs_srv_url": "http://127.0.0.1:9", "obs_srv_scope": "whole_vault"}
    view = asyncio.run(vault.update_settings({**base, "writable": ["notes", "other"]}))
    assert view["generated_folders"] == ["notes/looper", "other/gen"]
    view = asyncio.run(vault.update_settings({**base, "writable": ["notes"]}))
    assert view["generated_folders"] == ["notes/looper"]
    view = asyncio.run(vault.update_settings({**base, "writable": ["notes"], "generated_folders": []}))
    assert "generated_folders" not in view and "generated_folders" not in json.loads(stored[vault.SETTING_KEY])


def test_a_writable_vault_without_a_registry_reports_unattended_writes_stopped(tmp_path: Path) -> None:
    """knowledge_vault.get's state: enabled only with a registered generated folder; a writable vault with none is stopped."""
    stopped = _files(tmp_path, None)
    assert vault.unattended_state(stopped, None) == {"enabled": False, "reason": "no_generated_folders"}
    assert vault.unattended_state(_files(tmp_path, ["notes/looper"]), None) == {"enabled": True, "reason": "registered"}
    assert vault.unattended_state(_obs(tmp_path, None), None) == {"enabled": False, "reason": "no_generated_folders"}
    assert vault.unattended_state(_obs(tmp_path, ["notes"]), None) == {"enabled": True, "reason": "registered"}
    bare = tmp_path / "bare"
    bare.mkdir()
    assert vault.unattended_state(vault.check_config({"path": str(bare), "writable": []}), None) == {
        "enabled": False, "reason": "no_writable_folder"}
    assert vault.unattended_state(None, None) == {"enabled": False, "reason": "not_configured"}
    assert vault.unattended_state(None, "the knowledge vault setting no longer holds") == {
        "enabled": False, "reason": "setting_invalid"}


def test_the_operator_read_reports_the_unattended_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """knowledge_vault.get is settings_view: a writable vault with no registry reads back as stopped, then as registered."""
    rows: dict[str, str] = {}

    async def get_settings(keys):
        return {key: rows[key] for key in keys if key in rows}

    async def put_settings(values):
        for key, value in values.items():
            rows.pop(key, None) if value is None else rows.__setitem__(key, value)

    monkeypatch.setattr(vault.system_settings, "get_settings", get_settings)
    monkeypatch.setattr(vault.system_settings, "put_settings", put_settings)
    monkeypatch.setattr(vault, "_git_root", AsyncMock(return_value=None))
    monkeypatch.setattr(vault_obs_srv, "probe", AsyncMock(return_value=None))
    assert asyncio.run(vault.settings_view())["unattended_writes"] == {"enabled": False, "reason": "not_configured"}
    root = tmp_path / "vault"
    (root / "notes").mkdir(parents=True)
    view = asyncio.run(vault.update_settings({"path": str(root), "writable": ["notes"]}))
    assert view["unattended_writes"] == {"enabled": False, "reason": "no_generated_folders"}
    assert "generated_folders" not in view
    view = asyncio.run(vault.update_settings({"path": str(root), "writable": ["notes"], "generated_folders": ["notes"]}))
    assert view["unattended_writes"] == {"enabled": True, "reason": "registered"}
    assert view["generated_folders"] == ["notes"]
    view = asyncio.run(vault.update_settings({
        "backend": "obs-srv", "obs_srv_url": "http://127.0.0.1:9", "obs_srv_token": "tok-value-1",
        "obs_srv_scope": "whole_vault", "writable": ["notes"]}))
    assert view["unattended_writes"] == {"enabled": False, "reason": "no_generated_folders"}
    assert view["backend"] == "obs-srv"


def test_under_a_root_the_registry_is_root_relative_and_cannot_fold_out_of_it(tmp_path: Path,
                                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    base = {"backend": "obs-srv", "obs_srv_url": "http://127.0.0.1:9", "obs_srv_token": "tok-value-1",
            "obs_srv_root": "codex-mem", "writable": ["notes"]}
    for bad in ("notes/a%2f..", "notes/a%2E%2e", "notes/\u2025/x", "notes/a\x00b"):
        with pytest.raises(ValueError, match="generated folder"):
            vault.check_config({**base, "generated_folders": [bad]})
    config = vault.check_config({**base, "generated_folders": ["notes/looper"]})
    sent = AsyncMock(return_value=NEW)
    monkeypatch.setattr(vault_obs_srv, "write", sent)
    _write(config, "notes/looper/x.md", attended=False)  # the root prefix is added by the backend, as for any write
    assert sent.await_args.args[1].as_posix() == "notes/looper/x.md"
    with pytest.raises(OpError) as caught:
        _write(config, "codex-mem/notes/looper/x.md", attended=False)  # a root-prefixed path is in no folder
    assert caught.value.code is ErrorCode.FORBIDDEN and sent.await_count == 1
