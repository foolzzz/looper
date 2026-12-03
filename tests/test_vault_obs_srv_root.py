"""The obs-srv backend's root: a vault-relative folder every search, read and write stays inside."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import pytest

from looper.agents import operator_profile, projects, vault, vault_obs_srv
from looper.agents.ops import ErrorCode, OpError
from tests.test_vault_obs_srv import TOKEN, Fake, error, fake, stored, token_file  # noqa: F401  (fixtures)


@pytest.fixture
def config(fake: Fake, token_file: Path) -> vault.VaultConfig:  # noqa: F811
    return vault.check_config({"backend": "obs-srv", "obs_srv_url": fake.url, "obs_srv_token_file": str(token_file),
                               "obs_srv_root": "codex-mem/", "writable": ["inbox"], "rules_file": "AGENTS.md",
                               "profile_source": "notes/profile.md"})


def note(path: str, content: str = "hi") -> dict[str, Any]:
    return {"path": path, "content": content, "sha256": "1" * 64, "size": len(content.encode())}


def test_the_root_is_typed_and_a_bad_root_is_refused(config: vault.VaultConfig, fake: Fake,  # noqa: F811
                                                     token_file: Path) -> None:
    assert config.root == "codex-mem"
    base = {"backend": "obs-srv", "obs_srv_url": fake.url, "obs_srv_token_file": str(token_file)}
    assert vault.check_config(base).root is None and vault.check_config({**base, "obs_srv_root": ""}).root is None
    for bad in ("/codex-mem", "../x", "a/../b", "a//b", ".hidden", "a/.git", "a\\b", "a%2f..", "a%2E%2e", 7, "a\0b",
                "‥/x", "a／b"):
        with pytest.raises(ValueError, match="obs_srv_root|must be a string"):
            vault.check_config({**base, "obs_srv_root": bad})
    with pytest.raises(ValueError):
        vault.check_config({"path": "/tmp", "obs_srv_root": "x"})  # files backend has no root


def test_reads_are_joined_to_the_root_and_come_back_without_it(config: vault.VaultConfig, fake: Fake) -> None:  # noqa: F811
    fake.respond = lambda route, body: (200, {"results": [note("codex-mem/notes/profile.md", "me")]})
    found = asyncio.run(vault.read(config, "notes/profile.md"))
    assert fake.requests[0]["body"] == {"paths": ["codex-mem/notes/profile.md"]}
    assert found["path"] == "notes/profile.md" and found["content"] == "me"


def test_writes_are_joined_to_the_root_after_the_writable_check(config: vault.VaultConfig, fake: Fake) -> None:  # noqa: F811
    fake.respond = lambda route, body: (200, {"commit": "c0ffee", "results": [{"op": "write", "sha256": "9" * 64}]})
    result = asyncio.run(vault.write(config, "inbox/n.md", "text", None, "why", task_id="t", who="planner"))
    assert fake.requests[0]["body"]["ops"][0]["path"] == "codex-mem/inbox/n.md"
    assert result["path"] == "inbox/n.md"
    # The writable folders are relative to the root: a root-prefixed path is not in one.
    with pytest.raises(OpError) as caught:
        asyncio.run(vault.write(config, "codex-mem/inbox/n.md", "text", None, "why", task_id="t", who="planner"))
    assert caught.value.code is ErrorCode.FORBIDDEN and len(fake.requests) == 1


TRAVERSAL = ["../mine/a.md", "a/../../mine/a.md", "/mine/a.md", "\\mine\\a.md", "a\\..\\b.md", "%2e%2e/mine/a.md",
             "..%2fmine/a.md", "a%2Fb.md", "..%5cmine", ".hidden/a.md", "a/./b.md", "a//b.md", "‥/mine/a.md",
             "a／b.md", "a\x01b.md", "a\0b.md", "", "./../mine/a.md"]


@pytest.mark.parametrize("path", TRAVERSAL)
def test_every_traversal_form_is_refused_before_any_request(config: vault.VaultConfig, fake: Fake,  # noqa: F811
                                                            path: str) -> None:
    with pytest.raises(OpError) as caught:
        asyncio.run(vault.read(config, path))
    assert caught.value.code in (ErrorCode.INVALID, ErrorCode.FORBIDDEN)
    with pytest.raises(OpError) as caught:
        asyncio.run(vault.write(config, "inbox/" + path if path and not path.startswith(("/", "\\")) else path, "x",
                                None, "why", task_id="t", who="planner"))
    assert caught.value.code in (ErrorCode.INVALID, ErrorCode.FORBIDDEN)
    assert fake.requests == []


def test_scoping_never_leaves_the_root_even_when_called_directly(config: vault.VaultConfig) -> None:  # noqa: F811
    from pathlib import PurePosixPath

    for bad in ("../x.md", "a/../../x.md", "/x.md"):
        with pytest.raises(OpError) as caught:
            vault_obs_srv.scoped(config, PurePosixPath(bad))
        assert caught.value.code is ErrorCode.FORBIDDEN
    assert vault_obs_srv.scoped(config, PurePosixPath("a/b.md")).as_posix() == "codex-mem/a/b.md"


@pytest.mark.parametrize("answered", ["mine/secret.md", "codex-mem2/x.md", "AGENTS.md", "codex-mem", "../mine/x.md",
                                      "/codex-mem/x.md", "codex-mem/../mine/x.md"])
def test_a_note_obs_srv_resolves_outside_the_root_is_never_returned(config: vault.VaultConfig, fake: Fake,  # noqa: F811
                                                                    answered: str) -> None:
    # obs-srv resolves bare names across the vault: the answer's path is checked, not only the request's.
    fake.respond = lambda route, body: (200, {"results": [note(answered, "PRIVATE")]})
    with pytest.raises(OpError, match="outside the vault root") as caught:
        asyncio.run(vault.read(config, "secret.md"))
    assert caught.value.code is ErrorCode.FORBIDDEN and "PRIVATE" not in str(caught.value)


def test_search_asks_for_the_root_space_and_drops_what_is_outside(config: vault.VaultConfig, fake: Fake) -> None:  # noqa: F811
    hit = lambda path, **extra: {"path": path, "matched_terms": 1, "snippet": path, **extra}  # noqa: E731
    fake.respond = lambda route, body: (200, {"total": 7, "hits": [
        hit("codex-mem/a.md"), hit("mine/secret.md"), hit("codex-mem2/b.md"), hit("AGENTS.md", space="root"),
        hit("codex-mem/notes/c.md"), hit("../mine/d.md"), hit("codex-mem")]})
    found = asyncio.run(vault.search(config, "x", 5))
    assert fake.requests[0]["body"] == {"query": "x", "limit": 5, "spaces": ["codex-mem"]}
    assert [r["path"] for r in found["results"]] == ["a.md", "notes/c.md"]
    assert found["matches"] == 2 and "mine" not in json.dumps(found) and found["truncated"] is False


def test_search_totals_trust_the_server_only_when_nothing_foreign_came_back(config: vault.VaultConfig,  # noqa: F811
                                                                             fake: Fake) -> None:
    fake.respond = lambda route, body: (200, {"total": 40, "hits": [{"path": "codex-mem/a.md", "snippet": "a"}]})
    found = asyncio.run(vault.search(config, "x", 1))
    assert found["matches"] == 40 and found["truncated"] is True


def test_a_nested_root_fetches_wide_and_keeps_only_what_is_inside(fake: Fake, token_file: Path) -> None:  # noqa: F811
    nested = vault.check_config({"backend": "obs-srv", "obs_srv_url": fake.url, "obs_srv_token_file": str(token_file),
                                 "obs_srv_root": "codex-mem/notes"})
    fake.respond = lambda route, body: (200, {"total": 3, "hits": [
        {"path": "codex-mem/other/x.md", "snippet": "x"}, {"path": "codex-mem/notes/profile.md", "snippet": "p"},
        {"path": "codex-mem/notesx/y.md", "snippet": "y"}]})
    found = asyncio.run(vault.search(nested, "x", 3))
    assert fake.requests[0]["body"] == {"query": "x", "limit": 30, "spaces": ["codex-mem"]}
    assert [r["path"] for r in found["results"]] == ["profile.md"] and found["matches"] == 1


def test_without_a_root_nothing_changes(fake: Fake, token_file: Path) -> None:  # noqa: F811
    plain = vault.check_config({"backend": "obs-srv", "obs_srv_url": fake.url, "obs_srv_token_file": str(token_file)})
    assert plain.root is None
    fake.respond = lambda route, body: (200, {"hits": [{"path": "mine/a.md", "snippet": "a"}],
                                              "results": [note("mine/a.md")]})
    found = asyncio.run(vault.search(plain, "x", 3))
    assert fake.requests[0]["body"] == {"query": "x", "limit": 3} and found["results"][0]["path"] == "mine/a.md"
    assert asyncio.run(vault.read(plain, "mine/a.md"))["path"] == "mine/a.md"
    assert fake.requests[1]["body"] == {"paths": ["mine/a.md"]}


def test_model_visible_paths_equal_the_files_backend(config: vault.VaultConfig, fake: Fake,  # noqa: F811
                                                     tmp_path: Path) -> None:
    """The same vault content under a files root and under obs-srv with root codex-mem: same tool-visible paths,
    same rules text, and the same compiled profile."""
    profile = "# About me\n\n## Name\nAda\n\n- Reply briefly [kind:: preference] [share:: hook]\n"
    root = tmp_path / "codex-mem"
    (root / "notes").mkdir(parents=True)
    (root / "notes" / "profile.md").write_text(profile)
    (root / "AGENTS.md").write_text("rules")
    files = vault.check_config({"path": str(root), "rules_file": "AGENTS.md", "profile_source": "notes/profile.md"})

    def respond(route: str, body: dict) -> tuple[int, Any]:
        if route == "/v1/search":
            return 200, {"total": 2, "hits": [{"path": "codex-mem/notes/profile.md", "snippet": "Ada", "matched_terms": 1},
                                              {"path": "mine/private.md", "snippet": "Ada", "matched_terms": 1}]}
        wanted = body["paths"][0]
        data = {"codex-mem/notes/profile.md": profile, "codex-mem/AGENTS.md": "rules"}.get(wanted)
        return (200, {"results": [note(wanted, data)]}) if data is not None else error(404, "not_found")

    fake.respond = respond
    assert config.profile_source == files.profile_source and config.rules_file == files.rules_file
    obs_search = asyncio.run(vault.search(config, "Ada"))
    files_search = asyncio.run(vault.search(files, "Ada"))
    assert [r["path"] for r in obs_search["results"]] == [r["path"] for r in files_search["results"]] == ["notes/profile.md"]
    assert asyncio.run(vault.rules_text(config)) == asyncio.run(vault.rules_text(files)) == ("rules", None)
    text = asyncio.run(vault.read_text(config, config.profile_source))
    assert operator_profile.compile_note(text, config.profile_source).text == \
        operator_profile.compile_profile(root, source=files.profile_source).text


def probe_body(*paths: str) -> dict:
    return {"folders": [{"path": p, "files": 1, "notes": 1} for p in paths]}


OBS_ROOT = {"backend": "obs-srv", "obs_srv_root": "codex-mem", "writable": []}


def test_saving_probes_once_and_stores_the_root(stored: dict[str, str], fake: Fake, token_file: Path) -> None:  # noqa: F811
    fake.respond = lambda route, body: (200, probe_body("codex-mem", "codex-mem/notes"))
    view = asyncio.run(vault.update_settings({**OBS_ROOT, "obs_srv_url": fake.url,
                                              "obs_srv_token_file": str(token_file)}))
    assert fake.requests == [{"route": "/v1/folders", "body": {"prefix": "codex-mem"}, "auth": f"Bearer {TOKEN}"}]
    assert view["obs_srv_root"] == "codex-mem" and json.loads(stored["knowledge_vault"])["obs_srv_root"] == "codex-mem"
    assert asyncio.run(vault.settings_view())["obs_srv_root"] == "codex-mem"


def test_saving_without_a_root_probes_reachability_and_the_token(stored: dict[str, str], fake: Fake,  # noqa: F811
                                                                 token_file: Path) -> None:
    view = asyncio.run(vault.update_settings({"backend": "obs-srv", "obs_srv_url": fake.url,
                                              "obs_srv_token_file": str(token_file)}))
    assert [r["route"] for r in fake.requests] == ["/v1/search"] and view["obs_srv_root"] is None
    assert "obs_srv_root" not in json.loads(stored["knowledge_vault"])


@pytest.mark.parametrize("answer", [
    (200, probe_body("codex-mem2", "codex-mem/x")), (200, {}), (200, {"folders": "x"}), (200, probe_body()),
    error(401, "unauthorized", "missing or invalid bearer token"), error(500, "internal"), error(403, "forbidden"),
])
def test_a_failing_probe_refuses_the_save_and_falls_back_to_nothing(stored: dict[str, str], fake: Fake,  # noqa: F811
                                                                    token_file: Path, answer: tuple) -> None:
    fake.respond = lambda route, body: answer
    with pytest.raises(projects.RequestError, match="nothing saved"):
        asyncio.run(vault.update_settings({**OBS_ROOT, "obs_srv_url": fake.url, "obs_srv_token_file": str(token_file)}))
    assert "knowledge_vault" not in stored and len(fake.requests) == 1
    assert asyncio.run(vault.active()) is None


def test_an_unreachable_server_refuses_the_save(stored: dict[str, str], fake: Fake, token_file: Path) -> None:  # noqa: F811
    fake.server.shutdown()
    fake.server.server_close()
    with pytest.raises(projects.RequestError, match="unreachable"):
        asyncio.run(vault.update_settings({**OBS_ROOT, "obs_srv_url": fake.url, "obs_srv_token_file": str(token_file)}))
    assert "knowledge_vault" not in stored


def test_a_refused_save_keeps_the_previous_setting(stored: dict[str, str], fake: Fake, token_file: Path) -> None:  # noqa: F811
    fake.respond = lambda route, body: (200, probe_body("codex-mem"))
    body = {**OBS_ROOT, "obs_srv_url": fake.url, "obs_srv_token_file": str(token_file)}
    asyncio.run(vault.update_settings(body))
    before = stored["knowledge_vault"]
    fake.respond = lambda route, body: error(401, "unauthorized")
    with pytest.raises(projects.RequestError):
        asyncio.run(vault.update_settings({**body, "obs_srv_root": "mine"}))
    assert stored["knowledge_vault"] == before


def test_an_update_that_omits_the_root_keeps_it_and_null_clears_it(stored: dict[str, str], fake: Fake,  # noqa: F811
                                                                   token_file: Path) -> None:
    fake.respond = lambda route, body: (200, probe_body("codex-mem"))
    body = {**OBS_ROOT, "obs_srv_url": fake.url, "obs_srv_token_file": str(token_file)}
    asyncio.run(vault.update_settings(body))
    omitted = {k: v for k, v in body.items() if k != "obs_srv_root"}
    omitted["obs_srv_token_file"] = None  # a client that knows neither the token nor the root
    asyncio.run(vault.update_settings({**omitted, "writable": ["inbox"]}))
    saved = json.loads(stored["knowledge_vault"])
    assert saved["obs_srv_root"] == "codex-mem" and saved["writable"] == ["inbox"]
    asyncio.run(vault.update_settings({**omitted, "obs_srv_root": None}))
    assert "obs_srv_root" not in json.loads(stored["knowledge_vault"])


def test_changing_the_profile_source_keeps_the_root(stored: dict[str, str], fake: Fake, token_file: Path) -> None:  # noqa: F811
    fake.respond = lambda route, body: (200, probe_body("codex-mem"))
    asyncio.run(vault.update_settings({**OBS_ROOT, "obs_srv_url": fake.url, "obs_srv_token_file": str(token_file)}))
    fake.respond = lambda route, body: ((200, {"results": [note("codex-mem/notes/me.md", "x")]}) if route == "/v1/read"
                                        else (200, probe_body("codex-mem")))
    asyncio.run(operator_profile.update_source("notes/me.md"))
    saved = json.loads(stored["knowledge_vault"])
    assert saved["obs_srv_root"] == "codex-mem" and saved["profile_source"] == "notes/me.md"
    assert fake.requests[-2]["body"] == {"paths": ["codex-mem/notes/me.md"]}


@pytest.mark.skipif(not (os.environ.get("LOOPER_TEST_OBS_SRV_URL") and os.environ.get("LOOPER_TEST_OBS_SRV_TOKEN_FILE")),
                    reason="set LOOPER_TEST_OBS_SRV_URL and LOOPER_TEST_OBS_SRV_TOKEN_FILE (and optionally "
                           "LOOPER_TEST_OBS_SRV_ROOT, LOOPER_TEST_OBS_SRV_QUERY) to run against a real obs-srv")
def test_against_a_real_obs_srv() -> None:
    root = os.environ.get("LOOPER_TEST_OBS_SRV_ROOT", "codex-mem")
    live = vault.check_config({"backend": "obs-srv", "obs_srv_url": os.environ["LOOPER_TEST_OBS_SRV_URL"],
                               "obs_srv_token_file": os.environ["LOOPER_TEST_OBS_SRV_TOKEN_FILE"],
                               "obs_srv_root": root})
    asyncio.run(vault_obs_srv.probe(live))
    found = asyncio.run(vault.search(live, os.environ.get("LOOPER_TEST_OBS_SRV_QUERY", "obs-srv"), 10))
    assert found["results"], "the query found nothing inside the root"
    assert all(not r["path"].startswith(root + "/") and not r["path"].startswith("..") for r in found["results"])
    first = asyncio.run(vault.read(live, found["results"][0]["path"]))
    assert first["path"] == found["results"][0]["path"] and first["content"]
    for outside in ("../AGENTS.md", f"../{root}/../AGENTS.md", "/AGENTS.md"):
        with pytest.raises(OpError):
            asyncio.run(vault.read(live, outside))
    with pytest.raises(OpError, match="does not exist"):
        asyncio.run(vault_obs_srv.probe(vault.check_config({
            "backend": "obs-srv", "obs_srv_url": os.environ["LOOPER_TEST_OBS_SRV_URL"],
            "obs_srv_token_file": os.environ["LOOPER_TEST_OBS_SRV_TOKEN_FILE"],
            "obs_srv_root": "no-such-root-for-looper-test"})))
