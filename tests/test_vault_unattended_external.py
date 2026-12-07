"""Unattended writes on the obs-srv backend land only in registered generated folders.

A write the operator did not confirm may land only inside generated_folders. Outside that registry, and when
no folder is registered, nothing is sent. An attended write keeps the writable-folder rule.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from unittest.mock import AsyncMock

import pytest

from looper.agents import vault, vault_obs_srv
from looper.agents.ops import ErrorCode, OpError
from looper.agents.ops import vault as vault_ops
from looper.db import system_settings

NEW = {"sha256": "a" * 64, "commit": "c0ffee"}


def _obs(generated: list[str] | None) -> vault.VaultConfig:
    raw: dict = {"backend": "obs-srv", "obs_srv_url": "http://127.0.0.1:9", "obs_srv_token": "tok-value-1",
                 "obs_srv_scope": "whole_vault", "writable": ["notes"]}
    if generated is not None:
        raw["generated_folders"] = generated
    return vault.check_config(raw)


def _write(config: vault.VaultConfig, path: str, *, attended: bool) -> dict:
    return asyncio.run(vault.write(config, path, "text", None, "why", task_id="t1", who="planner", attended=attended))


def test_unattended_write_outside_the_registered_folders_is_refused_on_obs_srv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = AsyncMock(return_value=NEW)
    monkeypatch.setattr(vault_obs_srv, "write", sent)
    config = _obs(["notes/looper"])
    with pytest.raises(OpError) as caught:
        _write(config, "notes/mine/x.md", attended=False)
    assert caught.value.code is ErrorCode.FORBIDDEN and "notes/looper/" in str(caught.value)
    sent.assert_not_awaited()


def test_unattended_write_with_no_registry_is_refused_on_obs_srv(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = AsyncMock(return_value=NEW)
    monkeypatch.setattr(vault_obs_srv, "write", sent)
    config = _obs(None)
    assert config.generated == ()
    with pytest.raises(OpError) as caught:
        _write(config, "notes/looper/x.md", attended=False)
    assert caught.value.code is ErrorCode.FORBIDDEN and "none are registered" in str(caught.value)
    sent.assert_not_awaited()


def test_a_role_tool_call_outside_the_registry_is_refused_on_obs_srv(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = AsyncMock(return_value=NEW)
    monkeypatch.setattr(vault_obs_srv, "write", sent)
    config = _obs(["notes/looper"])
    with pytest.raises(OpError) as caught:
        asyncio.run(vault_ops.run_tool(
            config, vault_ops.WRITE, {"path": "notes/mine/x.md", "content": "text", "reason": "why"},
            task_id="t1", who="worker", worker="w1", usage=vault_ops.VaultUsage()))
    assert caught.value.code is ErrorCode.FORBIDDEN
    sent.assert_not_awaited()


def test_a_role_tool_call_with_no_registry_is_refused_on_obs_srv(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = AsyncMock(return_value=NEW)
    monkeypatch.setattr(vault_obs_srv, "write", sent)
    config = _obs(None)
    with pytest.raises(OpError) as caught:
        asyncio.run(vault_ops.run_tool(
            config, vault_ops.WRITE, {"path": "notes/looper/x.md", "content": "text", "reason": "why"},
            task_id="t1", who="worker", worker="w1", usage=vault_ops.VaultUsage()))
    assert caught.value.code is ErrorCode.FORBIDDEN and "none are registered" in str(caught.value)
    sent.assert_not_awaited()


def test_unattended_write_inside_the_registered_folder_is_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = AsyncMock(return_value=NEW)
    monkeypatch.setattr(vault_obs_srv, "write", sent)
    result = _write(_obs(["notes/looper"]), "notes/looper/x.md", attended=False)
    assert result["path"] == "notes/looper/x.md"
    sent.assert_awaited_once()


def test_a_prefix_of_a_registered_folder_is_not_inside_it(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = AsyncMock(return_value=NEW)
    monkeypatch.setattr(vault_obs_srv, "write", sent)
    with pytest.raises(OpError) as caught:
        _write(_obs(["notes/looper"]), "notes/looper-extra/x.md", attended=False)
    assert caught.value.code is ErrorCode.FORBIDDEN
    sent.assert_not_awaited()


def test_an_attended_write_outside_the_registry_is_still_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = AsyncMock(return_value=NEW)
    monkeypatch.setattr(vault_obs_srv, "write", sent)
    result = _write(_obs(["notes/looper"]), "notes/mine/x.md", attended=True)
    assert result["path"] == "notes/mine/x.md"
    sent.assert_awaited_once()


def test_a_generated_folder_outside_the_writable_folders_is_refused() -> None:
    with pytest.raises(ValueError, match="inside a writable folder"):
        _obs(["elsewhere"])


def test_an_omitted_registry_is_kept_and_an_empty_one_is_not_shown(monkeypatch: pytest.MonkeyPatch) -> None:
    rows: dict[str, str] = {}

    async def get_settings(keys: Sequence[str], **kwargs: object) -> dict[str, str]:
        return {key: rows[key] for key in keys if key in rows}

    async def put_settings(values: Mapping[str, str | None], **kwargs: object) -> None:
        for key, value in values.items():
            if value is None:
                rows.pop(key, None)
            else:
                rows[key] = value

    monkeypatch.setattr(system_settings, "get_settings", get_settings)
    monkeypatch.setattr(system_settings, "put_settings", put_settings)
    monkeypatch.setattr(vault_obs_srv, "probe", AsyncMock())
    body = {"backend": "obs-srv", "obs_srv_url": "http://127.0.0.1:9", "obs_srv_token": "tok-value-1",
            "obs_srv_scope": "whole_vault", "writable": ["notes"], "generated_folders": ["notes/looper"]}
    view = asyncio.run(vault.update_settings(body))
    assert view["generated_folders"] == ["notes/looper"]
    assert json.loads(rows[vault.SETTING_KEY])["generated_folders"] == ["notes/looper"]
    omitted = {key: value for key, value in body.items() if key != "generated_folders"}
    assert asyncio.run(vault.update_settings(omitted))["generated_folders"] == ["notes/looper"]
    cleared = asyncio.run(vault.update_settings({**body, "generated_folders": []}))
    assert "generated_folders" not in cleared
    assert "generated_folders" not in json.loads(rows[vault.SETTING_KEY])
