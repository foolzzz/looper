"""Knowledge vault settings persisted on PostgreSQL; only a disposable database is supported."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import vault
from looper.db import system_settings
from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")


def test_vault_settings_store_read_back_and_clear(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "codex-mem").mkdir()
    (tmp_path / "rules.md").write_text("Keep notes short.", encoding="utf-8")
    monkeypatch.setattr(vault, "_git_root", AsyncMock(return_value=None))

    async def test(pool: Any) -> None:
        assert (await vault.settings_view())["configured"] is False
        view = await vault.update_settings({"path": str(tmp_path), "writable": ["codex-mem/"],
                                            "rules_file": "rules.md"})
        assert view == {"configured": True, "path": str(tmp_path.resolve()), "writable": ["codex-mem"],
                        "rules_file": "rules.md", "manager_read": False, "profile_source": "关于我.md", "git": False,
                        "problem": None, "unattended_writes": {"enabled": False, "reason": "no_generated_folders"}}
        assert (await system_settings.get_settings([vault.SETTING_KEY]))[vault.SETTING_KEY]
        assert await vault.settings_view() == view
        cleared = await vault.update_settings({"path": None})
        assert cleared["configured"] is False and cleared["path"] is None
        assert vault.SETTING_KEY not in await system_settings.get_settings([vault.SETTING_KEY])

    run_db(test, monkeypatch)


def test_saved_vault_becomes_unconfigured_when_its_folder_vanishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "notes"
    root.mkdir()

    async def test(pool: Any) -> None:
        await vault.update_settings({"path": str(root)})
        root.rmdir()
        view = await vault.settings_view()
        assert view["configured"] is False and view["path"] == str(root)
        assert view["problem"] and "no longer holds" in view["problem"]
        assert await vault.active() is None

    run_db(test, monkeypatch)


_OBS = {"backend": "obs-srv", "obs_srv_url": "http://127.0.0.1:18080", "obs_srv_token": "synthetic-token-0123456789",
        "obs_srv_root": "codex-mem", "writable": ["codex-mem"], "rules_file": None}
_ADMIN = "http://127.0.0.1:19090"


def test_a_save_that_leaves_out_the_admin_address_keeps_it(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        from looper.agents import task_manager_sandbox as sandbox

        await vault.update_settings({**_OBS, "obs_srv_admin_url": _ADMIN})
        # What the settings page sends: no token typed, no admin field.
        page = {"backend": "obs-srv", "obs_srv_url": "http://127.0.0.1:18080", "obs_srv_vault": None,
                "writable": ["codex-mem", "notes"], "rules_file": None}
        view = await vault.update_settings(page)
        assert view["obs_srv_admin_url"] == _ADMIN
        denials = await vault.sandbox_denials()
        assert denials.admin_url == _ADMIN
        assert set(sandbox.vault_denied_domains(_ADMIN)) and "127.0.0.1:19090" in sandbox.vault_denied_domains(_ADMIN)
        # A save that names a new token also keeps it.
        await vault.update_settings({**_OBS, "obs_srv_token": "another-synthetic-token-0123"})
        assert (await vault.sandbox_denials()).admin_url == _ADMIN

    monkeypatch.setattr(vault.vault_obs_srv, "probe", AsyncMock())  # the save's one reachability probe
    run_db(test, monkeypatch)


@pytest.mark.parametrize("cleared", [None, ""])
def test_naming_the_admin_address_as_empty_clears_it(monkeypatch: pytest.MonkeyPatch, cleared: str | None) -> None:
    async def test(pool: Any) -> None:
        await vault.update_settings({**_OBS, "obs_srv_admin_url": _ADMIN})
        view = await vault.update_settings({**_OBS, "obs_srv_admin_url": cleared})
        assert view["obs_srv_admin_url"] is None
        assert (await vault.sandbox_denials()).admin_url is None

    monkeypatch.setattr(vault.vault_obs_srv, "probe", AsyncMock())  # the save's one reachability probe
    run_db(test, monkeypatch)


def test_naming_another_admin_address_replaces_it_and_a_bad_one_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    async def test(pool: Any) -> None:
        from looper.agents import projects

        await vault.update_settings({**_OBS, "obs_srv_admin_url": _ADMIN})
        view = await vault.update_settings({**_OBS, "obs_srv_admin_url": "http://127.0.0.1:19091"})
        assert view["obs_srv_admin_url"] == "http://127.0.0.1:19091"
        with pytest.raises(projects.RequestError):
            await vault.update_settings({**_OBS, "obs_srv_admin_url": "nope"})
        assert (await vault.sandbox_denials()).admin_url == "http://127.0.0.1:19091"

    monkeypatch.setattr(vault.vault_obs_srv, "probe", AsyncMock())  # the save's one reachability probe
    run_db(test, monkeypatch)
