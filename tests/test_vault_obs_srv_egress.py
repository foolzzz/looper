"""Every request to obs-srv leaves through one egress that joins the vault root and refuses what leaves it."""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from typing import Any

import pytest

from looper.agents import memory_write, vault, vault_obs_srv
from looper.agents.ops import ErrorCode, OpError
from tests.test_vault_obs_srv import TOKEN, Fake, error, fake, token_file  # noqa: F401  (fixtures)

SCOPE_BODY = 'this key may not write space "inbox"; it may write: codex-mem'


@pytest.fixture
def config(fake: Fake, token_file: Path) -> vault.VaultConfig:  # noqa: F811
    return vault.check_config({"backend": "obs-srv", "obs_srv_url": fake.url, "obs_srv_token_file": str(token_file),
                               "obs_srv_root": "codex-mem", "writable": ["notes"]})


def run(coro: Any) -> Any:
    return asyncio.run(coro)


OUTSIDE = ["../mine/x.md", "/mine/x.md", "a/../../mine/x.md", "a/%2e%2e/mine/x.md", "", "a//b.md", "a/./b.md"]


@pytest.mark.parametrize("path", OUTSIDE)
def test_every_call_refuses_a_path_outside_the_root_before_any_request(config: vault.VaultConfig, fake: Fake,  # noqa: F811
                                                                         path: str) -> None:
    calls = [
        vault_obs_srv.read_note(config, path),
        vault_obs_srv.history(config, path),
        vault_obs_srv.history_read(config, path, "abc123"),
        vault_obs_srv.apply_writes(config, [(path, "x", None)], "why"),
        vault_obs_srv.call(config, "/v1/read", {"paths": [path]}, "read"),
        vault_obs_srv.search(config, [], "q", 5, snippet_chars=10, under=(path,)),
    ]
    for coro in calls:
        with pytest.raises(OpError) as caught:
            run(coro)
        assert caught.value.code is ErrorCode.FORBIDDEN
    assert fake.requests == []


def test_history_read_of_a_personal_area_is_refused_before_any_request(config: vault.VaultConfig,  # noqa: F811
                                                                      fake: Fake) -> None:
    with pytest.raises(OpError) as caught:
        run(vault_obs_srv.history_read(config, "../mine/diary.md", "abc123"))
    assert caught.value.code is ErrorCode.FORBIDDEN and fake.requests == []


def test_paths_inside_the_root_are_joined_to_it(config: vault.VaultConfig, fake: Fake) -> None:  # noqa: F811
    fake.respond = lambda route, body: (200, {"results": [{"path": "codex-mem/a.md", "content": "c", "sha256": "1" * 64}],
                                              "entries": [], "content": "old", "sha256": "2" * 64, "commit": "c1"})
    run(vault_obs_srv.read_note(config, "a.md"))
    run(vault_obs_srv.history(config, "a.md"))
    run(vault_obs_srv.history_read(config, "a.md", "abc123"))
    with pytest.raises(vault_obs_srv.Undecided):  # the fake answers one result for the two notes
        run(vault_obs_srv.apply_writes(config, [("a.md", "x", None), ("b.md", "y", None)], "why"))
    assert [r["body"].get("paths") or r["body"].get("path") or [op["path"] for op in r["body"]["ops"]]
            for r in fake.requests] == [["codex-mem/a.md"], "codex-mem/a.md", "codex-mem/a.md",
                                        ["codex-mem/a.md", "codex-mem/b.md"]]


def test_a_search_names_its_folders_below_the_root_and_the_root_space(config: vault.VaultConfig,  # noqa: F811
                                                                      fake: Fake) -> None:
    fake.respond = lambda route, body: (200, {"total": 0, "hits": []})
    run(vault_obs_srv.search(config, [], "q", 5, snippet_chars=10, under=("notes",)))
    run(vault_obs_srv.search(config, [], "q", 5, snippet_chars=10))
    assert [r["body"]["spaces"] for r in fake.requests] == [["codex-mem"], ["codex-mem"]]
    assert all("under" not in r["body"] for r in fake.requests)


def test_a_route_that_is_not_listed_is_not_sent(config: vault.VaultConfig, fake: Fake) -> None:  # noqa: F811
    with pytest.raises(OpError):
        run(vault_obs_srv.call(config, "/v1/delete", {"paths": ["a.md"]}, "delete"))
    assert fake.requests == []


def test_an_unconfigured_scope_sends_nothing_and_a_memory_write_is_refused(fake: Fake, token_file: Path) -> None:  # noqa: F811
    bare = vault.VaultConfig(None, (), None, backend=vault.OBS_SRV, obs_url=fake.url, token_file=token_file)
    assert not bare.root and not bare.whole_vault
    with pytest.raises(vault_obs_srv.ScopeRefused):
        run(vault_obs_srv.apply_writes(bare, [("codex-mem/a.md", "x", None)], "why"))
    with pytest.raises(vault_obs_srv.ScopeRefused):
        run(vault_obs_srv.status(bare))
    assert fake.requests == []
    failure = memory_write._refused(vault_obs_srv.ScopeRefused("scope"))
    assert (failure.state.value, failure.reason.value, failure.detail) == ("blocked", "vault_problem",
                                                                          "obs_srv_forbidden")


def test_the_write_scope_refusal_keeps_its_spaces_under_a_root(config: vault.VaultConfig, fake: Fake) -> None:  # noqa: F811
    fake.respond = lambda route, body: error(403, "forbidden", SCOPE_BODY)
    with pytest.raises(vault_obs_srv.WriteScopeRefused) as caught:
        run(vault_obs_srv.apply_writes(config, [("a.md", "x", None)], "why"))
    assert caught.value.writable_spaces == ("codex-mem",)
    assert "inbox" not in str(caught.value) and len(fake.requests) == 1  # the confined text is the code only
    failure = memory_write._refused(caught.value)
    assert failure.detail == "obs_srv_forbidden: writable spaces codex-mem"


def test_a_scope_refusal_naming_a_path_gives_no_spaces(config: vault.VaultConfig, fake: Fake) -> None:  # noqa: F811
    fake.respond = lambda route, body: error(403, "forbidden", "it may write: mine/secret/diary.md")
    with pytest.raises(OpError) as caught:
        run(vault_obs_srv.apply_writes(config, [("a.md", "x", None)], "why"))
    assert not isinstance(caught.value, vault_obs_srv.WriteScopeRefused)


# ---- the ratchet: exactly one place sends a request ----

LOOPER = Path(__file__).resolve().parent.parent / "looper"
SENDERS = {"get", "post", "put", "patch", "delete", "request", "send", "stream"}
ALLOWED_SITES = {("agents/vault_obs_srv.py", "_get_client", "AsyncClient"), ("agents/vault_obs_srv.py", "call", "get"),
                 ("agents/vault_obs_srv.py", "call", "post")}


def _sites(tree: ast.AST, rel: str) -> set[tuple[str, str, str]]:
    found: set[tuple[str, str, str]] = set()

    def visit(node: ast.AST, function: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else function
            if isinstance(child, ast.Call):
                target = child.func
                name = target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", "")
                receiver = target.value.id if isinstance(target, ast.Attribute) and isinstance(
                    target.value, ast.Name) else ""
                # A request method on a client object (dict.get and the like are not requests), or a client built.
                if name in {"AsyncClient", "Client"} or (name in SENDERS and receiver in {"client", "httpx", "c"}):
                    found.add((rel, function, name))
            visit(child, inner)

    visit(tree, "")
    return found


def test_only_the_egress_sends_obs_srv_requests() -> None:
    """A module that builds an obs-srv URL (reads ``obs_url``) or imports the obs-srv client may send a request
    only through ``vault_obs_srv.call``; a second sending site fails here."""
    seen: set[tuple[str, str, str]] = set()
    modules = 0
    for path in sorted(LOOPER.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "obs_url" not in text and "vault_obs_srv" not in text:
            continue
        modules += 1
        tree = ast.parse(text)
        rel = path.relative_to(LOOPER).as_posix()
        imports_http = any(isinstance(n, (ast.Import, ast.ImportFrom)) and any(
            a.name.split(".")[0] in {"httpx", "requests", "urllib", "aiohttp", "http"} or
            (getattr(n, "module", "") or "").split(".")[0] in {"httpx", "requests", "urllib", "aiohttp", "http"}
            for a in n.names) for n in ast.walk(tree))
        if imports_http and rel != "agents/vault_obs_srv.py":
            seen.add((rel, "", "http-import"))
        if rel == "agents/vault_obs_srv.py":
            seen |= _sites(tree, rel)
    assert modules >= 5  # the scan sees the obs-srv modules (positive control)
    assert seen == ALLOWED_SITES, sorted(seen ^ ALLOWED_SITES)


def test_the_ratchet_sees_a_second_sender() -> None:
    tree = ast.parse("import httpx\nasync def other(c):\n    return await c.post('u')\n")
    assert _sites(tree, "agents/other.py") == {("agents/other.py", "other", "post")}


def test_a_field_or_operation_the_egress_does_not_know_is_refused_before_any_request(config: vault.VaultConfig,  # noqa: F811
                                                                                      fake: Fake) -> None:
    bodies = [
        ("/v1/apply", {"ops": [{"op": "write", "path": "a.md", "content": "x", "to": "../mine/x.md"}], "reason": "r"}),
        ("/v1/apply", {"ops": [{"op": "move", "path": "a.md", "to": "../mine/x.md"}], "reason": "r"}),
        ("/v1/apply", {"ops": [{"op": "write", "path": "a.md", "content": "x"}], "reason": "r", "dry_run": False}),
        ("/v1/read", {"paths": ["a.md"], "vault": "other"}),
        ("/v1/history", {"path": "a.md", "to": "b.md"}),
        ("/v1/history/read", {"path": "a.md", "commit": "abc", "extra": 1}),
        ("/v1/search", {"query": "q", "limit": 1, "spaces": ["mine"]}),
    ]
    for route, body in bodies:
        with pytest.raises(OpError) as caught:
            run(vault_obs_srv.call(config, route, body, "x"))
        assert caught.value.code is ErrorCode.FORBIDDEN, (route, body)
    assert fake.requests == []


def test_a_read_answered_with_another_note_is_a_missing_note(config: vault.VaultConfig, fake: Fake) -> None:  # noqa: F811
    note = {"content": "other note", "sha256": "ab" * 32, "size": 10}
    fake.respond = lambda route, body: (200, {"results": [{**note, "path": "codex-mem/elsewhere/x.md"}]})
    found = run(vault_obs_srv.read_note(config, "prefs/new.md"))
    assert (found.data, found.sha256) == (None, None)
    fake.respond = lambda route, body: (200, {"results": [{**note, "path": "codex-mem/prefs/new.md"}]})
    assert run(vault_obs_srv.read_note(config, "prefs/new.md")).data == b"other note"  # control: the same path is read
