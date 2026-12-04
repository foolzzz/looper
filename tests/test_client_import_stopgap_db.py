"""A client's configuration import may not change a project's background or an Agent Profile's custom prompt.

Judged on the resulting value, as the importer reaches it: a different value, an omitted field and an empty field
(which clear a stored value) are refused; the same value is not. The operator's import is unchanged. Mutations:
no ``imported_project`` call and no ``imported_profile`` call in ``config_transfer`` (each turns its test red).
"""

from __future__ import annotations

import json

import pytest

from looper.agents import config_transfer as transfer
from looper.agents.ops import ErrorCode, OpError
from looper.agents.ops.client_stopgap import MESSAGE
from tests.db_support import DSN
from tests.test_config_transfer_db import _installation
from tests.test_profile_engine_options_db import _exported, _profile, _setup

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

STORED = "Stored background."


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def _refused(conn, data):
    with pytest.raises(OpError) as caught:
        await transfer.run_import(conn, data, apply=True, client=True)
    assert caught.value.code is ErrorCode.FORBIDDEN and str(caught.value) == MESSAGE


def _project(**fields):
    return {"format": "looper-config/v4", "projects": [{"name": "calc", "description": "", "execution": {}, **fields}]}


@pytest.mark.anyio
@pytest.mark.parametrize(("change", "refused"), [
    ({"background": STORED}, False),  # unchanged
    ({"background": "Another background."}, True),
    ({"background": ""}, True),  # cleared
    ({}, True),  # omitted: the importer writes the empty value
], ids=["same", "different", "empty", "omitted"])
async def test_client_project_import_is_judged_on_the_resulting_background(monkeypatch, change, refused):
    async with _installation() as (pool, _url):
        from looper.db import connection as conn_module

        monkeypatch.setattr(conn_module, "_pool", pool)
        async with pool.acquire() as conn:
            await transfer.run_import(conn, _project(background=STORED), apply=True)
            data = _project(**change)
            if refused:
                await _refused(conn, data)
                assert await conn.fetchval("SELECT background FROM projects WHERE name = 'calc'") == STORED
            else:
                await transfer.run_import(conn, data, apply=True, client=True)
            # the operator's import is not refused: it clears the background
            await transfer.run_import(conn, _project(background=""), apply=True)
            assert await conn.fetchval("SELECT background FROM projects WHERE name = 'calc'") == ""


@pytest.mark.anyio
async def test_client_import_of_a_new_project_with_a_background_is_refused(monkeypatch):
    async with _installation() as (pool, _url):
        from looper.db import connection as conn_module

        monkeypatch.setattr(conn_module, "_pool", pool)
        async with pool.acquire() as conn:
            await _refused(conn, _project(background="New background."))
            assert await conn.fetchval("SELECT count(*) FROM projects WHERE name = 'calc'") == 0
            await transfer.run_import(conn, _project(background=""), apply=True, client=True)  # nothing to change
            assert await conn.fetchval("SELECT count(*) FROM projects WHERE name = 'calc'") == 1


@pytest.mark.anyio
@pytest.mark.parametrize(("change", "refused"), [
    ({"custom_prompt": STORED}, False),
    ({"custom_prompt": "Another prompt."}, True),
    ({"custom_prompt": ""}, True),
    ({"custom_prompt": None}, True),  # omitted
], ids=["same", "different", "empty", "omitted"])
async def test_client_profile_import_is_judged_on_the_resulting_custom_prompt(
        tmp_path, monkeypatch, change, refused):
    async with _installation() as (pool, url):
        await _setup(pool)
        from looper.db import connection as conn_module

        monkeypatch.setattr(conn_module, "_pool", pool)
        await _profile(name="Prompted", custom_prompt=STORED)
        base = transfer.read_file(await _exported(url, tmp_path))
        data = json.loads(json.dumps(base))
        entry = next(p for p in data["profiles"] if p["name"] == "Prompted")
        assert entry["custom_prompt"] == STORED  # positive control: the export carries the field
        if change["custom_prompt"] is None:
            del entry["custom_prompt"]
        else:
            entry["custom_prompt"] = change["custom_prompt"]
        async with pool.acquire() as conn:
            if refused:
                await _refused(conn, data)
                assert await conn.fetchval("SELECT custom_prompt FROM agent_profiles WHERE name = 'Prompted'") == STORED
            else:
                await transfer.run_import(conn, data, apply=True, client=True)
            # the operator's import is not refused: it clears the prompt
            entry["custom_prompt"] = ""
            await transfer.run_import(conn, data, apply=True)
            assert await conn.fetchval("SELECT custom_prompt FROM agent_profiles WHERE name = 'Prompted'") == ""


@pytest.mark.anyio
@pytest.mark.parametrize(("settings", "refused"), [
    ({"roles": [{"role": "planner", "prompt": "Changed role prompt"}]}, True),
    ({"layers": [{"scope": "role", "role": "planner", "harness_prompt": "Changed harness prompt"}]}, True),
    ({"roles": [{"role": "planner", "timeout_seconds": 600}]}, False),  # prompt left as stored
], ids=["role-prompt", "harness-prompt", "other-field"])
async def test_client_import_may_not_change_a_global_role_prompt(monkeypatch, settings, refused):
    async with _installation() as (pool, _url):
        from looper.db import connection as conn_module

        monkeypatch.setattr(conn_module, "_pool", pool)
        data = {"format": "looper-config/v4", "settings": settings}
        async with pool.acquire() as conn:
            before = await conn.fetchval("SELECT system_prompt FROM role_configs WHERE role = 'planner'")
            if refused:
                await _refused(conn, data)
                assert await conn.fetchval("SELECT system_prompt FROM role_configs WHERE role = 'planner'") == before
            else:
                await transfer.run_import(conn, data, apply=True, client=True)
            await transfer.run_import(conn, data, apply=True)  # the operator's import is not refused
