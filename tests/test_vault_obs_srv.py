"""The obs-srv backend of the knowledge vault against a fake obs-srv: mapping, errors and settings."""

from __future__ import annotations

import asyncio
import json
import threading
from dataclasses import replace
from collections.abc import Callable, Iterator, Mapping, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import vault, vault_obs_srv
from looper.agents.ops import ErrorCode, OpError
from looper.agents.ops import vault as vault_ops

TOKEN = "s3cret-token-value"


class Fake:
    """A local HTTP server that records requests and answers from ``respond``."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.vault_headers: list[str | None] = []  # the Obs-Vault header of each request
        self.respond: Callable[[str, dict], tuple[int, Any]] = lambda route, body: (200, {})
        self.delay = 0.0
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.requests.append({"route": self.path, "body": body, "auth": self.headers.get("Authorization")})
                fake.vault_headers.append(self.headers.get("Obs-Vault"))
                if fake.delay:
                    threading.Event().wait(fake.delay)
                status, payload = fake.respond(self.path, body)
                data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass

            def log_message(self, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def fake() -> Iterator[Fake]:
    server = Fake()
    yield server
    server.server.shutdown()
    server.server.server_close()


@pytest.fixture
def token_file(tmp_path: Path) -> Path:
    path = tmp_path / "token"
    path.write_text(f"{TOKEN}\n")
    return path


@pytest.fixture
def config(fake: Fake, token_file: Path) -> vault.VaultConfig:
    return vault.check_config({"backend": "obs-srv", "obs_srv_scope": "whole_vault", "obs_srv_url": fake.url + "/", "obs_srv_token_file": str(token_file),
                               "writable": ["codex-mem/"], "generated_folders": ["codex-mem/"], "rules_file": "codex-mem/AGENTS.md"})


def error(status: int, code: str, message: str = "nope") -> tuple[int, dict]:
    return status, {"error": {"code": code, "message": message, "details": None}}


def test_config_is_obs_srv_without_a_local_directory(config: vault.VaultConfig, fake: Fake) -> None:
    assert config.backend == "obs-srv" and config.path is None and config.obs_url == fake.url
    assert config.writable == ("codex-mem",)


@pytest.mark.parametrize("change", [
    {"backend": "s3"}, {"obs_srv_url": "ftp://x"}, {"obs_srv_url": "http://u:p@h"}, {"obs_srv_url": None},
    {"obs_srv_token_file": "relative"}, {"obs_srv_token_file": "/no/such/token"}, {"path": "/tmp"},
    {"writable": ["../x"]}, {"writable": ["a", "a/"]}, {"rules_file": "/etc/passwd"},
])
def test_config_refuses_bad_obs_srv_settings(config: vault.VaultConfig, fake: Fake, token_file: Path,
                                             change: dict) -> None:
    raw = {"backend": "obs-srv", "obs_srv_scope": "whole_vault", "obs_srv_url": fake.url, "obs_srv_token_file": str(token_file), **change}
    with pytest.raises(ValueError):
        vault.check_config(raw)


def test_empty_token_file_is_refused(tmp_path: Path, fake: Fake) -> None:
    empty = tmp_path / "empty"
    empty.write_text("\n")
    with pytest.raises(ValueError, match="empty"):
        vault.check_config({"backend": "obs-srv", "obs_srv_scope": "whole_vault", "obs_srv_url": fake.url, "obs_srv_token_file": str(empty)})


def test_search_maps_hits_to_the_tool_shape(config: vault.VaultConfig, fake: Fake) -> None:
    fake.respond = lambda route, body: (200, {"total": 3, "hits": [
        {"path": "codex-mem/a.md", "vault": "default", "space": "codex-mem", "title": "a", "score": 2.5, "matched_terms": 2,
         "snippet": "line one\n\n  line   two " + "x" * 300, "sha256": "ab"},
        {"path": "inbox/b.md", "vault": "default", "space": "inbox", "matched_terms": 1, "snippet": "b", "untrusted": True}]})
    found = asyncio.run(vault.search(config, "Alpha beta", 2))
    assert fake.requests == [{"route": "/v1/search", "body": {"query": "Alpha beta", "limit": 2},
                              "auth": f"Bearer {TOKEN}"}]
    assert [r["path"] for r in found["results"]] == ["codex-mem/a.md", "inbox/b.md"]
    assert found["results"][0]["snippet"].startswith("line one line two x")
    assert len(found["results"][0]["snippet"]) == vault.SNIPPET_MAX_CHARS
    assert found["results"][0]["words"] == 2 and found["matches"] == 3 and found["truncated"] is True


def test_search_keeps_limit_and_query_validation(config: vault.VaultConfig, fake: Fake) -> None:
    for query, limit in (("  ", None), ("x", 0), ("x", 31), ("x", True)):
        with pytest.raises(OpError) as caught:
            asyncio.run(vault.search(config, query, limit))
        assert caught.value.code is ErrorCode.INVALID
    with pytest.raises(OpError, match="under"):
        asyncio.run(vault.search(config, "x", 5, under="codex-mem"))
    assert fake.requests == []
    asyncio.run(vault.search(config, "x"))
    assert fake.requests[0]["body"]["limit"] == vault.SEARCH_DEFAULT_LIMIT


def test_read_keeps_64_kib_and_the_whole_file_hash(config: vault.VaultConfig, fake: Fake) -> None:
    text = "é" * 40_000  # 80,000 bytes
    fake.respond = lambda route, body: (200, {"results": [{"path": "codex-mem/a.md", "content": text, "sha256": "f" * 64,
                                                             "size": 80_000, "truncated": False}]})
    note = asyncio.run(vault.read(config, "./codex-mem/a.md"))
    assert fake.requests[0]["body"] == {"paths": ["codex-mem/a.md"]}
    assert note["sha256"] == "f" * 64 and note["bytes"] == 80_000 and note["truncated"] is True
    assert len(note["content"].encode()) <= vault.READ_MAX_BYTES and text.startswith(note["content"])
    assert set(note) == {"path", "sha256", "bytes", "content", "truncated"}


def test_read_small_note_and_invalid_path(config: vault.VaultConfig, fake: Fake) -> None:
    fake.respond = lambda route, body: (200, {"results": [{"path": "a.md", "content": "hi", "sha256": "1" * 64, "size": 2}]})
    assert asyncio.run(vault.read(config, "a.md"))["truncated"] is False
    for bad in ("/etc/passwd", "../a.md", ".git/config", ""):
        with pytest.raises(OpError) as caught:
            asyncio.run(vault.read(config, bad))
        assert caught.value.code is ErrorCode.INVALID
    assert len(fake.requests) == 1


def write(config: vault.VaultConfig, path: str = "codex-mem/new.md", content: str = "new note",
          expected: str | None = None, reason: str = "add a note") -> dict:
    return asyncio.run(vault.write(config, path, content, expected, reason, task_id="t1", who="planner", attended=True))


def test_write_creates_with_an_empty_expected_hash(config: vault.VaultConfig, fake: Fake) -> None:
    fake.respond = lambda route, body: (200, {"commit": "c0ffee", "results": [{"op": "write", "path": "codex-mem/new.md",
                                                                                "sha256": "9" * 64}]})
    result = write(config)
    assert fake.requests == [{"route": "/v1/apply", "auth": f"Bearer {TOKEN}", "body": {
        "ops": [{"op": "write", "path": "codex-mem/new.md", "content": "new note", "sha256": ""}],
        "reason": "looper: t1 planner: add a note"}}]
    assert result == {"path": "codex-mem/new.md", "sha256": "9" * 64, "bytes": 8, "commit": "c0ffee"}


def test_write_replaces_with_the_given_hash_and_reports_no_commit(config: vault.VaultConfig, fake: Fake) -> None:
    fake.respond = lambda route, body: (200, {"results": [{"op": "write", "path": "codex-mem/n.md", "sha256": "8" * 64}]})
    result = write(config, "codex-mem/n.md", expected="7" * 64)
    assert fake.requests[0]["body"]["ops"][0]["sha256"] == "7" * 64
    assert result["commit"] is None and "unchanged" not in result
    assert write(config, "codex-mem/n.md", expected="8" * 64).get("unchanged") is True


@pytest.mark.parametrize(("path", "content", "reason", "code"), [
    ("mine/a.md", "x", "r", ErrorCode.FORBIDDEN), ("codex-mem/a.txt", "x", "r", ErrorCode.INVALID),
    ("codex-mem/a.md", "x\0", "r", ErrorCode.INVALID), ("codex-mem/a.md", "x" * 70_000, "r", ErrorCode.INVALID),
    ("codex-mem/a.md", "x", "two\nlines", ErrorCode.INVALID), ("codex-mem/a.md", "x", " ", ErrorCode.INVALID),
])
def test_write_keeps_looper_policies_before_any_request(config: vault.VaultConfig, fake: Fake, path: str, content: str,
                                                        reason: str, code: ErrorCode) -> None:
    with pytest.raises(OpError) as caught:
        write(config, path, content, reason=reason)
    assert caught.value.code is code
    assert fake.requests == []


@pytest.mark.parametrize(("status", "code"), [
    (409, ErrorCode.CONFLICT), (403, ErrorCode.FORBIDDEN), (400, ErrorCode.INVALID), (404, ErrorCode.NOT_FOUND),
    (401, ErrorCode.UNAVAILABLE), (429, ErrorCode.RATE_LIMITED), (500, ErrorCode.UNAVAILABLE),
])
def test_http_errors_map_to_tool_errors_and_writes_are_not_retried(config: vault.VaultConfig, fake: Fake, status: int,
                                                                   code: ErrorCode) -> None:
    fake.respond = lambda route, body: error(status, "x", "the reason")
    with pytest.raises(OpError) as caught:
        write(config)
    assert caught.value.code is code and "the reason" in str(caught.value)
    assert len(fake.requests) == 1
    with pytest.raises(OpError) as caught:
        asyncio.run(vault.read(config, "a.md"))
    assert caught.value.code is code


def test_a_body_that_is_not_an_error_object_still_refuses_clearly(config: vault.VaultConfig, fake: Fake) -> None:
    fake.respond = lambda route, body: (502, b"<html>bad gateway</html>")
    with pytest.raises(OpError, match="HTTP 502"):
        write(config)
    fake.respond = lambda route, body: (200, b"[1]")
    with pytest.raises(OpError, match="not a JSON object"):
        asyncio.run(vault.search(config, "x"))


def test_network_errors_and_timeouts_are_clear_tool_errors(config: vault.VaultConfig, fake: Fake,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    fake.server.shutdown()
    fake.server.server_close()
    with pytest.raises(OpError, match="unreachable") as caught:
        write(config)
    assert caught.value.code is ErrorCode.UNAVAILABLE
    slow = Fake()
    try:
        slow.delay = 1.0
        monkeypatch.setattr(vault_obs_srv, "TIMEOUT_SECONDS", 0.2)
        slow_config = vault.check_config({"backend": "obs-srv", "obs_srv_scope": "whole_vault", "obs_srv_url": slow.url,
                                          "obs_srv_token_file": str(config.token_file),
                                          "writable": ["codex-mem"]})
        with pytest.raises(OpError, match="may or may not have happened"):
            write(slow_config)
        with pytest.raises(OpError, match="did not answer"):
            asyncio.run(vault.read(slow_config, "a.md"))
    finally:
        slow.server.shutdown()
        slow.server.server_close()


def test_a_missing_token_file_fails_at_call_time(config: vault.VaultConfig, fake: Fake) -> None:
    config.token_file.unlink()
    with pytest.raises(OpError, match="token file") as caught:
        asyncio.run(vault.read(config, "a.md"))
    assert caught.value.code is ErrorCode.UNAVAILABLE and fake.requests == []


def test_untrusted_results_are_fenced_for_the_model(config: vault.VaultConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.agents import untrusted

    monkeypatch.setattr(untrusted, "enabled", AsyncMock(return_value=True))
    plain = {"path": "codex-mem/a.md", "snippet": "ok"}
    flagged = {"path": "mine/x.md", "snippet": "from outside", "untrusted": True}
    inbox = {"path": "inbox/i.md", "snippet": "imported"}
    out = asyncio.run(vault.model_result(config, {"results": [plain, flagged, inbox]}))
    assert out["results"][0] == plain and untrusted.LEAD_LINE in out["notice"]
    assert all("untrusted" not in r for r in out["results"])
    assert out["results"][1]["snippet"] != "from outside" and out["results"][2]["snippet"] != "imported"
    monkeypatch.setattr(untrusted, "enabled", AsyncMock(return_value=False))
    off = asyncio.run(vault.model_result(config, {"results": [flagged]}))
    assert off == {"results": [{"path": "mine/x.md", "snippet": "from outside"}]}


def test_tools_run_through_the_same_dispatch_and_skip_local_git(config: vault.VaultConfig, fake: Fake,
                                                                monkeypatch: pytest.MonkeyPatch) -> None:
    notes: list[str] = []
    monkeypatch.setattr(vault_ops, "_activity", AsyncMock(side_effect=lambda t, w, summary: notes.append(summary)))
    fake.respond = lambda route, body: (200, {"commit": "abcdef0123456789", "results": [{"op": "write", "path": "x",
                                                                                            "sha256": "5" * 64}]})
    usage = vault_ops.VaultUsage()
    # A role write on obs-srv is unattended, so it has to name a registered folder. The dispatch itself is unchanged.
    config = replace(config, generated=("codex-mem",))
    call = {"path": "codex-mem/n.md", "content": "text", "reason": "why"}
    result = asyncio.run(vault_ops.run_tool(config, vault_ops.WRITE, call, task_id="t", who="planner", worker="w",
                                            usage=usage))
    assert result["commit"] == "abcdef0123456789" and usage.written_bytes == 4
    assert notes == ["Vault: planner wrote codex-mem/n.md (commit abcdef012345): why"]
    assert [tool.name for tool in vault_ops.tools_for(config)] == [vault_ops.SEARCH, vault_ops.READ, vault_ops.WRITE]
    assert [t.name for t in vault_ops.tools_for(vault.check_config({
        "backend": "obs-srv", "obs_srv_scope": "whole_vault", "obs_srv_url": fake.url, "obs_srv_token_file": str(config.token_file)}))] \
        == [vault_ops.SEARCH, vault_ops.READ]


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    rows: dict[str, str] = {}

    async def get_settings(keys: Sequence[str]) -> dict[str, str]:
        return {key: rows[key] for key in keys if key in rows}

    async def put_settings(values: Mapping[str, str | None]) -> None:
        for key, value in values.items():
            rows.pop(key, None) if value is None else rows.__setitem__(key, value)

    monkeypatch.setattr(vault.system_settings, "get_settings", AsyncMock(side_effect=get_settings))
    monkeypatch.setattr(vault.system_settings, "put_settings", AsyncMock(side_effect=put_settings))
    return rows


def test_the_default_backend_is_files_and_unset_stays_unset(stored: dict[str, str], tmp_path: Path) -> None:
    assert asyncio.run(vault.load_any()) == (None, None)
    view = asyncio.run(vault.settings_view())
    assert "backend" not in view and view["configured"] is False and "obs_srv_url" not in view
    (tmp_path / "v").mkdir()
    view = asyncio.run(vault.update_settings({"path": str(tmp_path / "v")}))
    assert "backend" not in view and "backend" not in json.loads(stored["knowledge_vault"])
    assert asyncio.run(vault.load())[0].backend == "files"


def test_the_token_is_never_stored_or_shown(stored: dict[str, str], fake: Fake, token_file: Path) -> None:
    view = asyncio.run(vault.update_settings({"backend": "obs-srv", "obs_srv_scope": "whole_vault", "obs_srv_url": fake.url,
                                              "obs_srv_token_file": str(token_file), "writable": ["codex-mem"]}))
    assert view["backend"] == "obs-srv" and view["token_configured"] is True and view["configured"] is True
    assert view["obs_srv_url"] == fake.url and view["path"] is None and view["git"] is False
    assert view["obs_srv_token_file"] == str(token_file) and view["obs_srv_vault"] is None
    for text in (json.dumps(view), json.dumps(asyncio.run(vault.settings_view()))):
        assert TOKEN not in text
    assert TOKEN not in stored["knowledge_vault"]
    assert json.loads(stored["knowledge_vault"])["obs_srv_token_file"] == str(token_file)
    assert asyncio.run(vault.active()).backend == "obs-srv"
    # Local-directory features (memory, profile, project export) see a problem, never a half-configured vault.
    config, problem = asyncio.run(vault.load())
    assert config is None and "files" in problem
    asyncio.run(vault.update_settings({"path": None}))
    assert "knowledge_vault" not in stored


def test_a_stale_obs_srv_setting_is_a_problem_in_the_view(stored: dict[str, str], fake: Fake, token_file: Path) -> None:
    asyncio.run(vault.update_settings({"backend": "obs-srv", "obs_srv_scope": "whole_vault", "obs_srv_url": fake.url,
                                       "obs_srv_token_file": str(token_file)}))
    token_file.unlink()
    view = asyncio.run(vault.settings_view())
    assert view["configured"] is False and view["problem"] and view["backend"] == "obs-srv"
    assert TOKEN not in json.dumps(view)


OBS = {"backend": "obs-srv", "obs_srv_scope": "whole_vault", "writable": ["codex-mem"]}


def test_the_token_can_live_in_the_setting_and_is_write_only(stored: dict[str, str], fake: Fake) -> None:
    view = asyncio.run(vault.update_settings({**OBS, "obs_srv_url": fake.url, "obs_srv_token": f"  {TOKEN}  "}))
    assert view["token_configured"] is True and view["obs_srv_token_file"] is None
    assert TOKEN not in json.dumps(view) and "obs_srv_token" not in view
    assert json.loads(stored["knowledge_vault"])["obs_srv_token"] == TOKEN
    config = asyncio.run(vault.active())
    assert TOKEN not in repr(config)
    assert TOKEN not in json.dumps(asyncio.run(vault.settings_view()))
    asyncio.run(vault.search(config, "x"))
    assert fake.requests[0]["auth"] == f"Bearer {TOKEN}"


def test_an_update_without_a_token_keeps_the_stored_one_and_naming_one_replaces_it(
        stored: dict[str, str], fake: Fake, token_file: Path) -> None:
    asyncio.run(vault.update_settings({**OBS, "obs_srv_url": fake.url, "obs_srv_token": TOKEN}))
    asyncio.run(vault.update_settings({**OBS, "obs_srv_url": fake.url + "/", "obs_srv_vault": "work",
                                       "obs_srv_token": None, "obs_srv_token_file": ""}))
    saved = json.loads(stored["knowledge_vault"])
    assert saved["obs_srv_token"] == TOKEN and "obs_srv_token_file" not in saved and saved["obs_srv_vault"] == "work"
    asyncio.run(vault.update_settings({**OBS, "obs_srv_url": fake.url, "obs_srv_token_file": str(token_file)}))
    saved = json.loads(stored["knowledge_vault"])
    assert "obs_srv_token" not in saved and saved["obs_srv_token_file"] == str(token_file)
    asyncio.run(vault.update_settings({**OBS, "obs_srv_url": fake.url, "obs_srv_token": "other-token"}))
    saved = json.loads(stored["knowledge_vault"])
    assert saved["obs_srv_token"] == "other-token" and "obs_srv_token_file" not in saved


def test_exactly_one_of_token_and_token_file(fake: Fake, token_file: Path) -> None:
    base = {**OBS, "obs_srv_url": fake.url}
    with pytest.raises(ValueError, match="not both") as caught:
        vault.check_config({**base, "obs_srv_token": TOKEN, "obs_srv_token_file": str(token_file)})
    assert TOKEN not in str(caught.value)
    with pytest.raises(ValueError, match="obs_srv_token or obs_srv_token_file"):
        vault.check_config(base)
    for bad in ("", "  ", "has space", "x" * 5000, "tab\tx", 7):
        with pytest.raises(ValueError) as caught:
            vault.check_config({**base, "obs_srv_token": bad})
        assert "has space" not in str(caught.value)


def test_a_stored_token_update_is_refused_in_the_api_when_both_are_given(stored: dict[str, str], fake: Fake,
                                                                          token_file: Path) -> None:
    from looper.agents import projects

    with pytest.raises(projects.RequestError, match="not both"):
        asyncio.run(vault.update_settings({**OBS, "obs_srv_url": fake.url, "obs_srv_token": TOKEN,
                                           "obs_srv_token_file": str(token_file)}))
    assert "knowledge_vault" not in stored


def test_no_vault_header_unless_a_vault_is_set(config: vault.VaultConfig, fake: Fake, token_file: Path) -> None:
    asyncio.run(vault.search(config, "x"))
    assert fake.vault_headers == [None]
    named = vault.check_config({"backend": "obs-srv", "obs_srv_scope": "whole_vault", "obs_srv_url": fake.url, "obs_srv_token_file": str(token_file),
                                "obs_srv_vault": "work", "writable": ["codex-mem"]})
    assert named.vault_name == "work"
    asyncio.run(vault.search(named, "x"))
    fake.respond = lambda route, body: (200, {"results": [{"path": "a.md", "content": "hi", "sha256": "1" * 64}]})
    asyncio.run(vault.read(named, "a.md"))
    write_ok = {"commit": None, "results": [{"op": "write", "path": "codex-mem/n.md", "sha256": "8" * 64}]}
    fake.respond = lambda route, body: (200, write_ok)
    asyncio.run(vault.write(named, "codex-mem/n.md", "t", None, "why", task_id="t1", who="planner", attended=True))
    assert fake.vault_headers[1:] == ["work", "work", "work"]


@pytest.mark.parametrize("name", ["Work", "-x", "a b", "x" * 33, 3])
def test_a_bad_vault_name_is_refused(fake: Fake, token_file: Path, name: object) -> None:
    with pytest.raises(ValueError, match="obs_srv_vault"):
        vault.check_config({**OBS, "obs_srv_url": fake.url, "obs_srv_token_file": str(token_file),
                            "obs_srv_vault": name})


def test_vault_required_names_the_setting_to_fill(config: vault.VaultConfig, fake: Fake) -> None:
    fake.respond = lambda route, body: (400, {"error": {
        "code": "vault_required", "message": "this key is bound to several vaults; name one",
        "details": [{"name": "default", "description": "General"}, {"name": "recipes"}]}})
    for call in (lambda: asyncio.run(vault.search(config, "x")), lambda: asyncio.run(vault.read(config, "a.md")),
                 lambda: write(config)):
        with pytest.raises(OpError, match="obs_srv_vault") as caught:
            call()
        assert caught.value.code is ErrorCode.INVALID
        assert "default, recipes" in str(caught.value) and "several vaults" in str(caught.value)


def test_dashboard_view_never_returns_the_token_and_reads_back_the_vault(stored: dict[str, str], fake: Fake) -> None:
    asyncio.run(vault.update_settings({**OBS, "obs_srv_url": fake.url, "obs_srv_token": TOKEN,
                                       "obs_srv_vault": "work"}))
    view = asyncio.run(vault.settings_view())
    assert view["obs_srv_vault"] == "work" and view["token_configured"] is True
    assert TOKEN not in json.dumps(view)


PROFILE = """# 关于我

## Name
Ada

## Reply language
Chinese

- Reply briefly [kind:: preference] [source:: chat 2026-11-20] [share:: hook]
"""


def test_the_operator_profile_compiles_through_obs_srv_like_the_files_backend(
        stored: dict[str, str], fake: Fake, token_file: Path, tmp_path: Path) -> None:
    from looper.agents import operator_profile

    root = tmp_path / "vault"
    root.mkdir()
    (root / "关于我.md").write_text(PROFILE)
    expected = operator_profile.compile_profile(root, source="关于我.md")
    fake.respond = lambda route, body: (200, {"results": [{"path": "关于我.md", "content": PROFILE,
                                                             "sha256": "1" * 64, "size": len(PROFILE.encode())}]})
    asyncio.run(vault.update_settings({**OBS, "obs_srv_url": fake.url, "obs_srv_token_file": str(token_file)}))
    got = asyncio.run(operator_profile.compiled_profile())
    assert got is not None and got.text == expected.text and got.fields == expected.fields
    assert fake.requests[-1]["route"] == "/v1/read" and fake.requests[-1]["body"] == {"paths": ["关于我.md"]}
    assert asyncio.run(operator_profile.resident_text()) == expected.text
    shared = asyncio.run(operator_profile.session_text())
    assert shared == operator_profile.compile_profile(root, source="关于我.md", shared_only=True).text
    assert asyncio.run(operator_profile.source_view()) == {"source": "关于我.md"}


def test_the_operator_profile_is_omitted_when_obs_srv_cannot_serve_it(stored: dict[str, str], fake: Fake,
                                                                       token_file: Path) -> None:
    from looper.agents import operator_profile

    asyncio.run(vault.update_settings({**OBS, "obs_srv_url": fake.url, "obs_srv_token_file": str(token_file)}))
    fake.respond = lambda route, body: error(404, "not_found", "no such note")
    assert asyncio.run(operator_profile.compiled_profile()) is None
    big = "x" * (vault.READ_MAX_BYTES + 10)
    fake.respond = lambda route, body: (200, {"results": [{"path": "关于我.md", "content": big, "sha256": "1" * 64,
                                                             "size": len(big)}]})
    assert asyncio.run(operator_profile.compiled_profile()) is None


def test_changing_the_profile_source_keeps_the_obs_srv_setting_and_token(
        stored: dict[str, str], fake: Fake) -> None:
    from looper.agents import operator_profile

    asyncio.run(vault.update_settings({**OBS, "obs_srv_url": fake.url, "obs_srv_token": TOKEN,
                                       "obs_srv_vault": "work"}))
    fake.respond = lambda route, body: (200, {"results": [{"path": "notes/me.md", "content": PROFILE,
                                                             "sha256": "1" * 64, "size": 10}]})
    assert asyncio.run(operator_profile.update_source("notes/me.md")) == {"source": "notes/me.md"}
    saved = json.loads(stored["knowledge_vault"])
    assert saved["profile_source"] == "notes/me.md" and saved["obs_srv_token"] == TOKEN
    assert saved["obs_srv_vault"] == "work" and saved["writable"] == ["codex-mem"]
    for bad in ("notes/me.txt", "../x.md"):
        with pytest.raises(operator_profile.ProfileError):
            asyncio.run(operator_profile.update_source(bad))
    fake.respond = lambda route, body: error(404, "not_found", "no such note")
    with pytest.raises(operator_profile.ProfileError, match="cannot be read"):
        asyncio.run(operator_profile.update_source("notes/gone.md"))
    assert json.loads(stored["knowledge_vault"])["profile_source"] == "notes/me.md"


def test_a_conversation_cannot_carry_the_token_but_the_api_can(stored: dict[str, str], fake: Fake) -> None:
    from looper.agents.ops import API_CHANNEL, Call, Turn
    from looper.agents.ops import settings as ops_settings

    body = {**OBS, "obs_srv_url": fake.url, "obs_srv_token": TOKEN}
    chat = Call({"action": "knowledge_vault", "knowledge_vault": body}, Turn(channel="lark", chat="c"), None)
    with pytest.raises(OpError, match="from the console or with the operator token") as caught:
        asyncio.run(ops_settings._vault_values(chat))
    assert TOKEN not in str(caught.value)
    api = Call({"action": "knowledge_vault", "knowledge_vault": body}, Turn(channel=API_CHANNEL, chat=None), None)
    assert asyncio.run(ops_settings._vault_values(api))["obs_srv_token"] == TOKEN


def test_search_under_narrows_by_space_on_the_server_and_by_folder_here(config: vault.VaultConfig, fake: Fake) -> None:
    fake.respond = lambda route, body: (200, {"total": 4, "hits": [
        {"path": "codex-mem/a/x.md", "matched_terms": 1, "snippet": "a"},
        {"path": "codex-mem/ab/y.md", "matched_terms": 1, "snippet": "b"},
        {"path": "codex-mem/c.md", "matched_terms": 1, "snippet": "c"},
        {"path": "codex-mem-other/d.md", "matched_terms": 1, "snippet": "d"}]})
    found = asyncio.run(vault.search(config, "x", 5, under=["codex-mem/a", "codex-mem/c.md"]))
    assert [r["path"] for r in found["results"]] == ["codex-mem/a/x.md", "codex-mem/c.md"]
    assert not found["truncated"] and found["matches"] == 2
    body = fake.requests[0]["body"]
    assert body["limit"] == 200 and body["spaces"] == ["codex-mem"]


def test_search_under_says_when_the_server_cut_its_hits_short(config: vault.VaultConfig, fake: Fake) -> None:
    fake.respond = lambda route, body: (200, {"total": 900, "hits": [
        {"path": f"codex-mem/a/{n}.md", "matched_terms": 1, "snippet": ""} for n in range(200)]})
    found = asyncio.run(vault.search(config, "x", 5, under=["codex-mem/a"]))
    assert len(found["results"]) == 5 and found["truncated"]
    fake.respond = lambda route, body: (200, {"total": 900, "hits": [
        {"path": f"mine/{n}.md", "matched_terms": 1, "snippet": ""} for n in range(200)]})
    found = asyncio.run(vault.search(config, "x", 5, under=["codex-mem/a"]))
    assert found["results"] == [] and found["truncated"]  # the folder's notes may be among the 700 not returned


def test_search_under_a_folder_in_no_space_finds_nothing(config: vault.VaultConfig, fake: Fake) -> None:
    fake.respond = lambda route, body: (400, {"error": {"code": "bad_request", "message": 'unknown space "mem"'}})
    found = asyncio.run(vault.search(config, "x", 5, under=["mem/prefs"]))
    assert found["results"] == [] and not found["truncated"]
    with pytest.raises(OpError):  # without a folder filter the same refusal is an error
        asyncio.run(vault.search(config, "x", 5))
