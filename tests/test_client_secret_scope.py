"""An API client (``lpc_``) can not export or import the configuration or run the self checks, and no operation it can
call returns a credential field."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any

import pytest

from looper.agents import api_v1
from tests.test_api_v1_auth import CLIENT_TOKEN, _bearer, _send, _serving, clients  # noqa: F401 (the fixture)
from tests.test_operator_auth import TOKEN

OPERATOR_ONLY = {
    "config.export": ("/api/v1/config/export", "{}"),
    "config_export": ("/api/v1/ops/config_export", "{}"),
    "config.import_preview": ("/api/v1/config/import_preview", '{"document": {}}'),
    "config.import_upload": ("/api/v1/config/import_upload", "{}"),
    "config.import_apply": ("/api/v1/config/import_apply", '{"import_id": "x"}'),
    "config.import_cancel": ("/api/v1/config/import_cancel", '{"import_id": "x"}'),
    "system.check": ("/api/v1/system/check", "{}"),
}


@pytest.mark.parametrize("operation_id", sorted(OPERATOR_ONLY))
def test_these_operations_are_operator_only(operation_id: str) -> None:
    operation = {op.operation_id: op for op in api_v1.operations()}[operation_id]
    assert operation.operator_only
    assert api_v1.document()["paths"][operation.path.removeprefix("/api/v1")]["post"].get("x-looper-operator-only") is True


@pytest.mark.parametrize("operation_id", sorted(OPERATOR_ONLY))
def test_a_client_gets_403_and_the_operator_does_not(tmp_path: Path, clients: Any, operation_id: str) -> None:
    path, body = OPERATOR_ONLY[operation_id]

    async def run() -> None:
        async with _serving(tmp_path) as server:
            status, _, answer = await _send(server, f"POST {path}", _bearer(CLIENT_TOKEN), body)
            assert status == 403 and answer["error"]["code"] == "forbidden"
            assert "operator" in answer["error"]["message"]
            # Not reached by a service stand-in either: nothing was staged for the client.
            assert not list(tmp_path.glob("**/import*"))
            status, _, answer = await _send(server, f"POST {path}", _bearer(TOKEN), body)
            assert not (status == 403 and answer.get("error", {}).get("code") == "forbidden")

    asyncio.run(run())


def test_a_client_upload_is_refused_before_a_byte_of_it_is_read(tmp_path: Path, clients: Any) -> None:
    async def run() -> None:
        async with _serving(tmp_path) as server:
            status, _, answer = await _send(
                server, "POST /api/v1/config/import_upload", {**_bearer(CLIENT_TOKEN), "Content-Length": "5000000",
                                                              "Content-Type": "application/json"})
            assert status == 403 and answer["error"]["code"] == "forbidden"

    asyncio.run(run())


# --- the directory guard -----------------------------------------------------------------------------------

_CREDENTIAL_FIELD = re.compile(r"^(api_key|secret|client_secret|token|access_token|refresh_token|password|"
                               r"bearer|authorization)$", re.I)
# Operations a client may call whose result names a credential field, each carrying a mask or a presence flag, never
# the value: the provider tools' ``api_key`` is ``set`` / ``missing`` or ``***``; ``confirm`` answers one of the
# operations that are listed here or in this table.
MASKED = {"providers.list", "providers.register", "providers.update", "confirm"}


def _credential_fields(node: Any, path: str = "") -> list[str]:
    found: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "properties" and isinstance(value, dict):
                for name, sub in value.items():
                    if _CREDENTIAL_FIELD.match(name):
                        found.append(f"{path}.{name}")
                    found += _credential_fields(sub, f"{path}.{name}")
            else:
                found += _credential_fields(value, path)
    elif isinstance(node, list):
        for item in node:
            found += _credential_fields(item, path)
    return found


def test_no_operation_a_client_can_call_returns_a_credential_field() -> None:
    offenders = {op.operation_id: _credential_fields(op.result) for op in api_v1.operations()
                 if not op.operator_only and op.operation_id not in MASKED}
    assert {name: fields for name, fields in offenders.items() if fields} == {}


def test_the_guard_sees_a_credential_field() -> None:
    schema = {"type": "object", "properties": {"provider": {"type": "object", "properties": {"api_key": {}}}}}
    assert _credential_fields(schema) == [".provider.api_key"]
    assert _credential_fields({"properties": {"secrets_left_out": {}, "input_tokens": {}}}) == []


@pytest.mark.parametrize("operation_id", ["config.export", "system.check", "config.import_preview",
                                          "config.import_apply"])
def test_an_operator_only_operation_that_is_not_a_credential_one_signs_nobody_out(
        tmp_path: Path, clients: Any, operation_id: str) -> None:
    from looper.agents import operator_auth

    path, body = OPERATOR_ONLY[operation_id]

    async def run() -> None:
        async with _serving(tmp_path) as server:
            session = await asyncio.to_thread(server._sessions.create, operator_auth.LINK_SESSION)
            status, _, answer = await _send(server, f"POST {path}", _bearer(TOKEN), body)
            assert not (answer or {}).get("result", {}).get("signed_out")
            assert status != 200 or "signed_out" not in str(answer)
            assert await asyncio.to_thread(server._sessions.valid, session, operator_auth.LINK_SESSION)

    asyncio.run(run())
