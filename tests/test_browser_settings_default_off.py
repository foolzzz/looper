"""The browser/computer-use switches: default-off in-memory settings with no consumer yet.

The module owns the ``browser.*`` system settings only. With no row (or any value other than the string ``"true"``)
every switch is off. A failed read, including a re-read after startup, turns the in-memory switches off and leaves
the stored rows unchanged. They are not chat settings, and nothing in the prompt, tool, argv, OpenAPI or task-JSON
surfaces changes. With the switches off (no row, or the stored value ``false``) the manager tool list and the
OpenAPI document match the same surfaces with the switches on, and neither contains a browser tool, operation or
schema. The package version is redacted before the document is compared.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import chat_settings
from looper.agents.browser import browser_settings
from looper.agents.ops import planner, room, service, vault
from looper.agents.room import MemberKind
from tests.db_support import DSN, run_db

KEYS = (
    browser_settings.ENABLED_KEY,
    browser_settings.USER_CHROME_KEY,
    browser_settings.DESKTOP_KEY,
    browser_settings.RETENTION_DAYS_KEY,
)
DEFAULTS = {
    "enabled": False,
    "user_chrome": False,
    "desktop": False,
    "embedded": False,
    "annotations": False,
    "desktop_background_v2": False,
    "retention_days": browser_settings.DEFAULT_RETENTION_DAYS,
}


@pytest.fixture(autouse=True)
def _defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser_settings, "_enabled", False)
    monkeypatch.setattr(browser_settings, "_user_chrome", False)
    monkeypatch.setattr(browser_settings, "_desktop", False)
    monkeypatch.setattr(browser_settings, "_embedded", False)
    monkeypatch.setattr(browser_settings, "_annotations_enabled", False)
    monkeypatch.setattr(browser_settings, "_desktop_background_v2", False)
    monkeypatch.setattr(
        browser_settings, "_retention_days", browser_settings.DEFAULT_RETENTION_DAYS
    )
    monkeypatch.setattr(browser_settings, "_generation", 0)


def test_the_factory_defaults_are_all_off() -> None:
    assert browser_settings.enabled() is False
    assert browser_settings.user_chrome_enabled() is False
    assert browser_settings.desktop_enabled() is False
    assert browser_settings.retention_days() == 7
    assert browser_settings.generation() == 0
    assert browser_settings.view() == DEFAULTS


@pytest.mark.parametrize("stored", [None, "false", "TRUE", "1", "yes", "true "])
def test_only_the_lowercase_string_true_turns_a_switch_on(stored: str | None) -> None:
    browser_settings.apply_stored(
        {
            browser_settings.ENABLED_KEY: stored,
            browser_settings.USER_CHROME_KEY: stored,
            browser_settings.DESKTOP_KEY: stored,
        }
    )
    assert browser_settings.view() == {**DEFAULTS}


def test_each_boolean_switch_reads_its_own_row() -> None:
    browser_settings.apply_stored(
        {
            browser_settings.ENABLED_KEY: "true",
            browser_settings.USER_CHROME_KEY: "true",
            browser_settings.DESKTOP_KEY: "true",
        }
    )
    assert (
        browser_settings.enabled(),
        browser_settings.user_chrome_enabled(),
        browser_settings.desktop_enabled(),
    ) == (True, True, True)
    browser_settings.apply_stored({browser_settings.ENABLED_KEY: "true"})
    assert browser_settings.enabled() is True
    assert (
        browser_settings.user_chrome_enabled() is False
        and browser_settings.desktop_enabled() is False
    )


@pytest.mark.parametrize(
    "raw,expected,warns",
    [
        (None, 7, False),
        ("14", 14, False),
        (" 7 ", 7, False),
        ("1", 1, False),
        (
            str(browser_settings.MAX_RETENTION_DAYS),
            browser_settings.MAX_RETENTION_DAYS,
            False,
        ),
        ("0", 7, True),
        ("-3", 7, True),
        ("1.5", 7, True),
        ("garbage", 7, True),
        ("+7", 7, True),
        ("1_000", 7, True),
        ("\uff17", 7, True),
        (str(browser_settings.MAX_RETENTION_DAYS + 1), 7, True),
        ("99999999999999999999", 7, True),
    ],
)
def test_retention_falls_back_to_the_default_but_accepts_a_positive_integer(
    raw: str | None, expected: int, warns: bool, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(
        logging.WARNING, logger="looper.agents.browser.browser_settings"
    ):
        browser_settings.apply_stored(
            {browser_settings.RETENTION_DAYS_KEY: raw} if raw is not None else {}
        )
    assert browser_settings.retention_days() == expected
    assert browser_settings.view()["retention_days"] == expected
    if warns:
        assert [record.levelname for record in caplog.records] == ["WARNING"]
        assert browser_settings.RETENTION_DAYS_KEY in caplog.records[0].getMessage()
    else:
        assert caplog.records == []


def test_generation_counts_only_master_switch_off_transitions() -> None:
    assert browser_settings.generation() == 0
    browser_settings.set_enabled(True)
    browser_settings.set_enabled(True)
    assert browser_settings.generation() == 0
    browser_settings.set_enabled(False)
    assert browser_settings.generation() == 1
    browser_settings.set_enabled(False)
    assert browser_settings.generation() == 1
    browser_settings.set_enabled(True)
    browser_settings.set_enabled(False)
    assert browser_settings.generation() == 2
    browser_settings.apply_stored({browser_settings.ENABLED_KEY: "true"})
    assert browser_settings.generation() == 2
    browser_settings.apply_stored({})
    assert browser_settings.generation() == 3
    assert browser_settings.enabled() is False


@pytest.fixture
def _stored(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[dict[str, str], list[dict[str, str | None]]]:
    stored: dict[str, str] = {}
    writes: list[dict[str, str | None]] = []

    async def read(keys: list[str], **_: object) -> dict[str, str]:
        return {key: stored[key] for key in keys if key in stored}

    async def write(values: Mapping[str, str | None], **_: object) -> None:
        writes.append(dict(values))
        for key, value in values.items():
            if value is None:
                stored.pop(key, None)
            else:
                stored[key] = value

    monkeypatch.setattr(chat_settings.db_settings, "get_settings", read)
    monkeypatch.setattr(chat_settings.db_settings, "put_settings", write)
    return stored, writes


def test_chat_settings_load_applies_the_stored_rows(
    _stored: tuple[dict[str, str], list[Any]],
) -> None:
    stored, _writes = _stored

    async def check() -> None:
        await chat_settings.load()  # no rows: all off
        assert browser_settings.view() == DEFAULTS
        stored.update(
            {
                browser_settings.ENABLED_KEY: "true",
                browser_settings.USER_CHROME_KEY: "false",
                browser_settings.DESKTOP_KEY: "true",
                browser_settings.RETENTION_DAYS_KEY: "30",
            }
        )
        await chat_settings.load()
        assert browser_settings.view() == {
            "enabled": True,
            "user_chrome": False,
            "desktop": True,
            "embedded": False,
            "annotations": False,
            "desktop_background_v2": False,
            "retention_days": 30,
        }
        stored[browser_settings.RETENTION_DAYS_KEY] = "not-a-number"
        await chat_settings.load()
        assert (
            browser_settings.retention_days() == 7
            and browser_settings.enabled() is True
        )

    import asyncio

    asyncio.run(check())


def test_update_persists_each_field_and_null_deletes_the_row(
    _stored: tuple[dict[str, str], list[dict[str, str | None]]],
) -> None:
    stored, writes = _stored

    async def check() -> None:
        view = await browser_settings.update({"enabled": True, "retention_days": 30})
        assert view == {
            "enabled": True,
            "user_chrome": False,
            "desktop": False,
            "embedded": False,
            "annotations": False,
            "desktop_background_v2": False,
            "retention_days": 30,
        }
        assert stored == {
            browser_settings.ENABLED_KEY: "true",
            browser_settings.RETENTION_DAYS_KEY: "30",
        }
        assert (
            browser_settings.enabled() is True
            and browser_settings.retention_days() == 30
        )
        await browser_settings.update({"user_chrome": True, "desktop": False})
        assert stored[browser_settings.USER_CHROME_KEY] == "true"
        assert stored[browser_settings.DESKTOP_KEY] == "false"
        # A partial null update resets only the fields it names; the other switches keep their values.
        view = await browser_settings.update({"enabled": None, "retention_days": None})
        assert view == {
            "enabled": False,
            "user_chrome": True,
            "desktop": False,
            "embedded": False,
            "annotations": False,
            "desktop_background_v2": False,
            "retention_days": 7,
        }
        assert browser_settings.ENABLED_KEY not in stored
        assert browser_settings.RETENTION_DAYS_KEY not in stored
        # Nulling the remaining rows restores every built-in default.
        assert (
            await browser_settings.update({"user_chrome": None, "desktop": None})
            == DEFAULTS
        )
        assert stored == {}
        assert len(writes) == 4 and all(isinstance(writer, dict) for writer in writes)

    import asyncio

    asyncio.run(check())


@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"unknown": True},
        {"enabled": "true"},
        {"enabled": 1},
        {"user_chrome": None, "desktop": "yes"},
        {"retention_days": 0},
        {"retention_days": -1},
        {"retention_days": 1.5},
        {"retention_days": True},
        {"retention_days": "14"},
        {"retention_days": "+7"},
        {"retention_days": "1_000"},
        {"retention_days": "\uff17"},
        {"retention_days": browser_settings.MAX_RETENTION_DAYS + 1},
    ],
)
def test_update_rejects_bad_input_without_writing(
    _stored: tuple[dict[str, str], list[dict[str, str | None]]], changes: dict[str, Any]
) -> None:
    stored, writes = _stored

    async def check() -> None:
        with pytest.raises(ValueError):
            await browser_settings.update(changes)
        assert stored == {} and writes == []
        assert browser_settings.view() == DEFAULTS

    import asyncio

    asyncio.run(check())


def test_update_accepts_retention_at_the_maximum(
    _stored: tuple[dict[str, str], list[dict[str, str | None]]],
) -> None:
    stored, writes = _stored

    async def check() -> None:
        view = await browser_settings.update(
            {"retention_days": browser_settings.MAX_RETENTION_DAYS}
        )
        assert view["retention_days"] == browser_settings.MAX_RETENTION_DAYS
        assert stored == {
            browser_settings.RETENTION_DAYS_KEY: str(browser_settings.MAX_RETENTION_DAYS)
        }
        assert writes != []

    import asyncio

    asyncio.run(check())


def test_update_keeps_memory_unchanged_when_the_write_fails(
    _stored: tuple[dict[str, str], list[dict[str, str | None]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored, writes = _stored
    browser_settings.apply_stored(
        {
            browser_settings.ENABLED_KEY: "true",
            browser_settings.RETENTION_DAYS_KEY: "30",
        }
    )
    before = browser_settings.view()

    async def fail(values: Mapping[str, str | None], **_: object) -> None:
        raise OSError("store unavailable")

    monkeypatch.setattr(chat_settings.db_settings, "put_settings", fail)

    async def check() -> None:
        with pytest.raises(OSError, match="store unavailable"):
            await browser_settings.update({"user_chrome": True, "retention_days": 14})
        assert browser_settings.view() == before
        assert stored == {}
        assert writes == []

    import asyncio

    asyncio.run(check())


def test_a_failed_runtime_reread_turns_memory_off_and_leaves_the_stored_row(
    _stored: tuple[dict[str, str], list[dict[str, str | None]]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    stored, _writes = _stored
    stored[browser_settings.ENABLED_KEY] = "true"
    stored[browser_settings.RETENTION_DAYS_KEY] = "30"

    async def boom(keys: list[str], **_: object) -> dict[str, str]:
        raise OSError("database unavailable")

    async def check() -> None:
        await chat_settings.load()
        assert browser_settings.enabled() is True
        assert browser_settings.retention_days() == 30
        monkeypatch.setattr(chat_settings.db_settings, "get_settings", boom)
        with caplog.at_level(
            logging.WARNING, logger="looper.agents.browser.browser_settings"
        ):
            with pytest.raises(OSError, match="database unavailable"):
                await chat_settings.update({"stop_enabled": False})
        assert browser_settings.view() == DEFAULTS
        assert browser_settings.generation() == 1
        assert stored[browser_settings.ENABLED_KEY] == "true"
        assert stored[browser_settings.RETENTION_DAYS_KEY] == "30"
        assert [record.levelname for record in caplog.records] == ["WARNING"]
        assert "leaving them off" in caplog.records[0].getMessage()

    import asyncio

    asyncio.run(check())


@pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
def test_settings_round_trip_through_postgresql(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def test(pool: Any) -> None:
        await chat_settings.load()
        assert browser_settings.view() == DEFAULTS
        await pool.execute(
            "INSERT INTO system_settings (key, value) VALUES "
            "($1, 'true'), ($2, 'false'), ($3, 'true'), ($4, '21')",
            *KEYS,
        )
        await chat_settings.load()
        assert browser_settings.view() == {
            "enabled": True,
            "user_chrome": False,
            "desktop": True,
            "embedded": False,
            "annotations": False,
            "desktop_background_v2": False,
            "retention_days": 21,
        }
        await browser_settings.update({"enabled": None, "retention_days": None})
        rows = dict(
            await pool.fetch(
                "SELECT key, value FROM system_settings WHERE key = ANY($1::text[])",
                list(KEYS),
            )
        )
        assert rows == {
            browser_settings.USER_CHROME_KEY: "false",
            browser_settings.DESKTOP_KEY: "true",
        }
        assert browser_settings.enabled() is False
        assert (
            browser_settings.retention_days() == browser_settings.DEFAULT_RETENTION_DAYS
        )

    run_db(test, monkeypatch, timeout=30)


def test_a_failed_settings_read_turns_every_switch_off_and_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def boom(keys: list[str], **_: object) -> dict[str, str]:
        raise OSError("database unavailable")

    monkeypatch.setattr(chat_settings.db_settings, "get_settings", boom)

    async def check() -> None:
        with caplog.at_level(
            logging.WARNING, logger="looper.agents.browser.browser_settings"
        ):
            with pytest.raises(OSError, match="database unavailable"):
                await chat_settings.load()
        assert browser_settings.view() == DEFAULTS
        assert browser_settings.generation() == 0
        browser_settings.apply_stored(
            {
                browser_settings.ENABLED_KEY: "true",
                browser_settings.USER_CHROME_KEY: "true",
                browser_settings.DESKTOP_KEY: "true",
                browser_settings.RETENTION_DAYS_KEY: "30",
            }
        )
        caplog.clear()
        with caplog.at_level(
            logging.WARNING, logger="looper.agents.browser.browser_settings"
        ):
            with pytest.raises(OSError, match="database unavailable"):
                await chat_settings.load()
        assert browser_settings.view() == DEFAULTS
        assert browser_settings.generation() == 1
        assert [record.levelname for record in caplog.records] == ["WARNING"]
        assert "leaving them off" in caplog.records[0].getMessage()

    import asyncio

    asyncio.run(check())


def test_browser_settings_are_not_chat_settings(
    _stored: tuple[dict[str, str], list[dict[str, str | None]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, writes = _stored
    monkeypatch.setattr(
        chat_settings.db_ledger, "enabled", AsyncMock(return_value=False)
    )

    async def check() -> None:
        await chat_settings.load()
        assert chat_settings.FIELDS == (
            "stop_enabled",
            "completion_turns",
            "research_order",
            "ledger_enabled",
        )
        assert await chat_settings.settings_view() == {
            "stop_enabled": False,
            "completion_turns": "dm_only",
            "completion_turns_is_default": True,
            "research_order": False,
            "research_order_is_default": True,
            "ledger_enabled": False,
            "ledger_enabled_is_default": True,
        }
        for body in ({"enabled": True}, {"browser_enabled": True}, {"retention_days": 7}):
            with pytest.raises(ValueError, match="unknown setting"):
                chat_settings.checked(body)
            with pytest.raises(ValueError, match="unknown setting"):
                await chat_settings.update(body)
        assert writes == []
        assert browser_settings.view() == DEFAULTS

    import asyncio

    asyncio.run(check())


def _switches(stored: str | None) -> dict[str, str]:
    if stored is None:
        return {}
    return {
        browser_settings.ENABLED_KEY: stored,
        browser_settings.USER_CHROME_KEY: stored,
        browser_settings.DESKTOP_KEY: stored,
    }


def _apply_switches(stored: str | None) -> None:
    browser_settings.apply_stored(_switches(stored))


def _tool_surface() -> dict[str, Any]:
    return {
        "manager:names": [tool.name for tool in service.MANAGER_TOOLS],
        "manager:listings": {
            tool.name: tool.listing() for tool in service.MANAGER_TOOLS
        },
        "planner:names": [tool.name for tool in (*planner.TOOLS, *planner.ROLE_TOOLS)],
        "worker:names": [
            tool.name for tool in (*room.tools_for(MemberKind.WORK), *vault.TOOLS)
        ],
    }


def _assert_no_browser_tool(surface: Mapping[str, Any]) -> None:
    names = (
        *surface["manager:names"],
        *surface["planner:names"],
        *surface["worker:names"],
    )
    assert all("browser" not in name for name in names)
    assert all("browser" not in name for name in surface["manager:listings"])


@pytest.mark.parametrize("off", ["no row", "false"])
def test_no_browser_tool_or_operation_exists_while_the_capability_is_off(
    off: str,
) -> None:
    from looper.agents.api_v1 import operations

    _apply_switches(None if off == "no row" else "false")
    assert browser_settings.enabled() is False
    manager_names = [tool.name for tool in service.MANAGER_TOOLS]
    planner_names = [tool.name for tool in (*planner.TOOLS, *planner.ROLE_TOOLS)]
    worker_names = [
        tool.name for tool in (*room.tools_for(MemberKind.WORK), *vault.TOOLS)
    ]
    assert all(
        "browser" not in name
        for name in (*manager_names, *planner_names, *worker_names)
    )
    assert all("browser" not in operation.path for operation in operations())
    assert all("browser" not in operation.operation_id for operation in operations())
    # The browser package exposes settings only; it registers no ops Tool.
    import pkgutil

    from looper.agents import ops

    assert "browser" not in {info.name for info in pkgutil.iter_modules(ops.__path__)}


@pytest.mark.parametrize("off", ["no row", "false"])
def test_manager_tool_list_is_switch_gated_by_browser_enabled(off: str) -> None:
    """Static tool catalogs stay unchanged; switch-gated browser tools appear only when browser.enabled is on."""
    from looper.agents.ops import optional_capabilities

    _apply_switches(None if off == "no row" else "false")
    assert browser_settings.enabled() is False
    off_surface = _tool_surface()
    _assert_no_browser_tool(off_surface)
    assert optional_capabilities.manager_browser_tools() == ()
    assert optional_capabilities.task_browser_tools_for("worker") == ()

    _apply_switches("true")
    assert browser_settings.enabled() is True
    # Static catalogs stay identical so default-off and non-operator callers never see browser tools.
    assert _tool_surface() == off_surface
    on_names = {tool.name for tool in optional_capabilities.manager_browser_tools()}
    assert {"browser_open", "browser_snapshot", "browser_click", "browser_fill", "browser_status"} <= on_names
    assert "browser_confirm" not in on_names
    assert len(on_names) == 12
    planner_names = {tool.name for tool in optional_capabilities.task_browser_tools_for("planner")}
    assert "browser_snapshot" in planner_names and "browser_click" not in planner_names


def _openapi_document() -> dict[str, Any]:
    """The public document, rebuilt so a switch-dependent catalog cannot hide in the cache.

    The package version is redacted so a release bump is not an API change.
    """
    from looper.agents import api_v1

    api_v1._default_document.cache_clear()
    document = api_v1.document()
    info = dict(document["info"])
    info["version"] = "<version>"
    return {**document, "info": info}


def _browser_operations_or_schemas(document: Mapping[str, Any]) -> list[str]:
    found: list[str] = []
    paths = document["paths"]
    assert isinstance(paths, dict)
    for path, item in paths.items():
        if "browser" in path:
            found.append(path)
        if not isinstance(item, dict):
            continue
        for operation in item.values():
            operation_id = operation.get("operationId", "") if isinstance(operation, dict) else ""
            if "browser" in str(operation_id):
                found.append(str(operation_id))
    schemas = document["components"]
    assert isinstance(schemas, dict)
    names = schemas["schemas"]
    assert isinstance(names, dict)
    found.extend(name for name in names if "browser" in name)
    return found


@pytest.mark.parametrize("off", ["no row", "false"])
def test_openapi_document_is_switch_gated_by_browser_enabled(off: str) -> None:
    """Off omits every browser path, operationId, and schema; on exposes /api/v1/browser/*."""
    from looper.agents import api_v1

    _apply_switches(None if off == "no row" else "false")
    assert browser_settings.enabled() is False
    off_document = _openapi_document()
    assert _browser_operations_or_schemas(off_document) == []
    assert api_v1.find("POST", "/api/v1/browser/settings_get") is None

    _apply_switches("true")
    assert browser_settings.enabled() is True
    on_document = _openapi_document()
    on_browser = _browser_operations_or_schemas(on_document)
    assert "/browser/settings_get" in on_browser
    assert "/browser/profile_update" in on_browser
    assert "browser.settings_get" in on_browser
    assert "browser.login_complete" in on_browser
    assert api_v1.find("POST", "/api/v1/browser/settings_get") is not None

    # Turning the switch back off restores the byte-identical off document.
    _apply_switches(None if off == "no row" else "false")
    assert _openapi_document() == off_document
    assert api_v1.find("POST", "/api/v1/browser/settings_get") is None


def test_embedded_annotations_and_background_v2_update_and_load(
    _stored: tuple[dict[str, str], list[dict[str, str | None]]],
) -> None:
    stored, _writes = _stored

    async def check() -> None:
        view = await browser_settings.update(
            {
                "enabled": True,
                "embedded": True,
                "annotations": True,
                "desktop_background_v2": True,
            }
        )
        assert view["embedded"] is True
        assert view["annotations"] is True
        assert view["desktop_background_v2"] is True
        assert stored[browser_settings.EMBEDDED_KEY] == "true"
        assert stored[browser_settings.ANNOTATIONS_ENABLED_KEY] == "true"
        assert stored[browser_settings.DESKTOP_BACKGROUND_V2_KEY] == "true"

        browser_settings.apply_stored({})
        assert browser_settings.embedded_enabled() is False
        assert browser_settings.annotations_enabled() is False
        assert browser_settings.desktop_background_v2_enabled() is False

        await chat_settings.load()
        assert browser_settings.embedded_enabled() is True
        assert browser_settings.annotations_enabled() is True
        assert browser_settings.desktop_background_v2_enabled() is True

        await browser_settings.update(
            {"embedded": None, "annotations": None, "desktop_background_v2": None}
        )
        assert browser_settings.EMBEDDED_KEY not in stored
        assert browser_settings.ANNOTATIONS_ENABLED_KEY not in stored
        assert browser_settings.DESKTOP_BACKGROUND_V2_KEY not in stored

    import asyncio

    asyncio.run(check())
