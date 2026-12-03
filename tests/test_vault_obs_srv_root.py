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
    whole = {**base, "obs_srv_scope": "whole_vault"}
    assert vault.check_config(whole).root is None and vault.check_config({**whole, "obs_srv_root": ""}).root is None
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
    result = asyncio.run(vault.write(config, "inbox/n.md", "text", None, "why", task_id="t", who="planner", attended=True))
    assert fake.requests[0]["body"]["ops"][0]["path"] == "codex-mem/inbox/n.md"
    assert result["path"] == "inbox/n.md"
    # The writable folders are relative to the root: a root-prefixed path is not in one.
    with pytest.raises(OpError) as caught:
        asyncio.run(vault.write(config, "codex-mem/inbox/n.md", "text", None, "why", task_id="t", who="planner", attended=True))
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
                                None, "why", task_id="t", who="planner", attended=True))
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


def test_the_scope_must_be_chosen_a_root_or_the_whole_vault(fake: Fake, token_file: Path) -> None:  # noqa: F811
    base = {"backend": "obs-srv", "obs_srv_url": fake.url, "obs_srv_token_file": str(token_file)}
    for raw in (base, {**base, "obs_srv_root": ""}, {**base, "obs_srv_root": None}, {**base, "obs_srv_scope": "root"},
                {**base, "obs_srv_scope": "all"}, {**base, "obs_srv_scope": True},
                {**base, "obs_srv_root": "codex-mem", "obs_srv_scope": "whole_vault"}):
        with pytest.raises(ValueError, match="scope"):
            vault.check_config(raw)
    assert vault.check_config({**base, "obs_srv_root": "codex-mem", "obs_srv_scope": "root"}).whole_vault is False
    whole = vault.check_config({**base, "obs_srv_scope": "whole_vault"})
    assert whole.whole_vault is True and whole.root is None
    assert vault.check_config({**base, "obs_srv_root": "codex-mem"}).whole_vault is False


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
    plain = vault.check_config({"backend": "obs-srv", "obs_srv_url": fake.url, "obs_srv_token_file": str(token_file),
                                "obs_srv_scope": "whole_vault"})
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
                                              "obs_srv_token_file": str(token_file), "obs_srv_scope": "whole_vault"}))
    assert [r["route"] for r in fake.requests] == ["/v1/search"] and view["obs_srv_root"] is None
    assert view["obs_srv_scope"] == "whole_vault" and asyncio.run(vault.settings_view())["obs_srv_scope"] == "whole_vault"
    saved = json.loads(stored["knowledge_vault"])
    assert "obs_srv_root" not in saved and saved["obs_srv_scope"] == "whole_vault"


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
    before = stored["knowledge_vault"]
    with pytest.raises(projects.RequestError, match="scope is not configured"):
        asyncio.run(vault.update_settings({**omitted, "obs_srv_root": None}))  # no silent widening to the whole vault
    assert stored["knowledge_vault"] == before
    asyncio.run(vault.update_settings({**omitted, "obs_srv_root": None, "obs_srv_scope": "whole_vault"}))
    saved = json.loads(stored["knowledge_vault"])
    assert "obs_srv_root" not in saved and saved["obs_srv_scope"] == "whole_vault"
    # An update that names neither keeps the whole-vault choice the operator made.
    asyncio.run(vault.update_settings({**omitted, "writable": []}))
    assert json.loads(stored["knowledge_vault"])["obs_srv_scope"] == "whole_vault"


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


# ---- the root is a privacy boundary: a conversation cannot move it ----

def _conversation(values: Any, channel: str = "web") -> Any:
    from types import SimpleNamespace

    from looper.agents.ops import Call, Turn

    return Call({"action": "knowledge_vault", "knowledge_vault": values}, Turn(channel, "A", message_id="m1"),
                SimpleNamespace())


def _saved_with_root(stored: dict[str, str], fake: Fake, token_file: Path) -> dict[str, Any]:  # noqa: F811
    fake.respond = lambda route, body: (200, probe_body("codex-mem", "mine"))
    body = {**OBS_ROOT, "obs_srv_url": fake.url, "obs_srv_token_file": str(token_file)}
    asyncio.run(vault.update_settings(body))
    return body


@pytest.mark.parametrize("requested", [None, "", "mine", "codex-mem/sub", "  ", 7])
@pytest.mark.parametrize("phase", ["_confirming", "_settings"])
def test_a_conversation_cannot_change_or_clear_the_root(stored: dict[str, str], fake: Fake,  # noqa: F811
                                                        token_file: Path, requested: Any, phase: str) -> None:
    from looper.agents.ops import settings

    body = _saved_with_root(stored, fake, token_file)
    before = stored["knowledge_vault"]
    values = {"backend": "obs-srv", "obs_srv_url": fake.url, "obs_srv_root": requested, "writable": ["inbox"]}
    with pytest.raises(OpError, match="from the console or with the operator token") as caught:
        asyncio.run(getattr(settings, phase)(_conversation(values)))
    assert caught.value.code is ErrorCode.FORBIDDEN
    assert stored["knowledge_vault"] == before and asyncio.run(vault.settings_view())["obs_srv_root"] == "codex-mem"
    assert body["obs_srv_root"] == "codex-mem"


@pytest.mark.parametrize("requested", ["absent", "codex-mem", "codex-mem/"])
@pytest.mark.parametrize("phase", ["_confirming", "_settings"])
def test_a_conversation_that_keeps_the_root_is_refused_too(stored: dict[str, str], fake: Fake,  # noqa: F811
                                                           token_file: Path, requested: str, phase: str) -> None:
    from looper.agents.ops import settings

    _saved_with_root(stored, fake, token_file)
    before = stored["knowledge_vault"]
    values: dict[str, Any] = {"backend": "obs-srv", "obs_srv_url": fake.url, "writable": ["inbox"]}
    if requested != "absent":
        values["obs_srv_root"] = requested
    with pytest.raises(OpError, match="from the console or with the operator token"):
        asyncio.run(getattr(settings, phase)(_conversation(values)))
    assert stored["knowledge_vault"] == before


def test_the_operator_token_path_changes_the_root_and_probes(stored: dict[str, str], fake: Fake,  # noqa: F811
                                                             token_file: Path) -> None:
    from looper.agents.ops import settings
    from looper.agents.ops.settings import API_CHANNEL

    _saved_with_root(stored, fake, token_file)
    fake.requests.clear()
    values = {"backend": "obs-srv", "obs_srv_url": fake.url, "obs_srv_root": "mine"}
    asyncio.run(settings._settings(_conversation(values, API_CHANNEL)))
    assert json.loads(stored["knowledge_vault"])["obs_srv_root"] == "mine"
    assert [r["route"] for r in fake.requests] == ["/v1/folders"]
    asyncio.run(vault.update_settings({**values, "obs_srv_root": None, "obs_srv_scope": "whole_vault"}))  # console
    saved = json.loads(stored["knowledge_vault"])
    assert "obs_srv_root" not in saved and saved["obs_srv_scope"] == "whole_vault"


def test_a_client_app_on_the_api_channel_is_not_the_operator(stored: dict[str, str], fake: Fake,  # noqa: F811
                                                             token_file: Path) -> None:
    from types import SimpleNamespace

    from looper.agents.ops import Call, Turn, settings
    from looper.agents.ops.settings import API_CHANNEL

    _saved_with_root(stored, fake, token_file)
    call = Call({"action": "knowledge_vault", "knowledge_vault": {"backend": "obs-srv", "obs_srv_root": None}},
                Turn(API_CHANNEL, None, client_id="app-1"), SimpleNamespace())
    with pytest.raises(OpError, match="from the console or with the operator token"):
        asyncio.run(settings._vault_values(call))


def test_the_confirmation_shows_the_root_and_the_url_on_both_sides(stored: dict[str, str], fake: Fake,  # noqa: F811
                                                                   token_file: Path) -> None:
    from looper.agents.ops import settings
    from looper.agents.ops.settings import API_CHANNEL

    _saved_with_root(stored, fake, token_file)
    same = asyncio.run(settings._confirming(_conversation(
        {"backend": "obs-srv", "obs_srv_url": fake.url, "writable": ["inbox"]}, API_CHANNEL)))
    assert f"- 目录：obs-srv {fake.url} → obs-srv {fake.url}" in same
    assert "- 根目录：codex-mem → codex-mem" in same
    assert "整个知识库" not in same and "个人区域" not in same
    cleared = asyncio.run(settings._confirming(_conversation(
        {"backend": "obs-srv", "obs_srv_url": fake.url, "obs_srv_root": None, "obs_srv_scope": "whole_vault"},
        API_CHANNEL)))
    assert "- 根目录：codex-mem → 无（整个知识库）" in cleared and "未配置" not in cleared
    assert "- 范围：整个知识库（含个人区域）" in cleared and "Looper 将能读取整个知识库，包括个人区域。" in cleared
    with pytest.raises(OpError, match="scope is not configured"):  # an empty root alone is never the whole vault
        asyncio.run(settings._confirming(_conversation(
            {"backend": "obs-srv", "obs_srv_url": fake.url, "obs_srv_root": None}, API_CHANNEL)))


# ---- the server's error text and other vaults' hits stay out under a root ----

@pytest.mark.parametrize(("status", "code"), [(404, "not_found"), (403, "forbidden"), (400, "invalid")])
def test_a_read_error_under_a_root_carries_no_server_text(config: vault.VaultConfig, fake: Fake,  # noqa: F811
                                                          status: int, code: str) -> None:
    fake.respond = lambda route, body: error(status, code, "no such note: mine/secret-plan.md")
    with pytest.raises(OpError) as caught:
        asyncio.run(vault.read(config, "x.md"))
    assert "secret-plan" not in str(caught.value) and "mine" not in str(caught.value)
    assert code in str(caught.value)


def test_without_a_root_the_server_text_is_still_passed_on(fake: Fake, token_file: Path) -> None:  # noqa: F811
    plain = vault.check_config({"backend": "obs-srv", "obs_srv_url": fake.url, "obs_srv_token_file": str(token_file),
                                "obs_srv_scope": "whole_vault"})
    fake.respond = lambda route, body: error(404, "not_found", "no such note: x.md")
    with pytest.raises(OpError, match="no such note: x.md"):
        asyncio.run(vault.read(plain, "x.md"))


def test_search_drops_hits_from_other_vaults_when_a_vault_is_named(fake: Fake, token_file: Path) -> None:  # noqa: F811
    named = vault.check_config({"backend": "obs-srv", "obs_srv_url": fake.url, "obs_srv_token_file": str(token_file),
                                "obs_srv_root": "codex-mem", "obs_srv_vault": "default"})
    hit = lambda path, **extra: {"path": path, "matched_terms": 1, "snippet": path, **extra}  # noqa: E731
    fake.respond = lambda route, body: (200, {"total": 3, "hits": [
        hit("codex-mem/a.md", vault="default"), hit("codex-mem/b.md", vault="other"), hit("codex-mem/c.md")]})
    found = asyncio.run(vault.search(named, "x", 5))
    assert [r["path"] for r in found["results"]] == ["a.md", "c.md"] and found["matches"] == 2


# ---- the whole obs-srv connection is the operator's, not a conversation's ----

PHASES = ["_confirming", "_settings"]


def _refused(phase: str, values: Any, channel: str = "web") -> None:
    from looper.agents.ops import settings

    with pytest.raises(OpError, match="from the console or with the operator token") as caught:
        asyncio.run(getattr(settings, phase)(_conversation(values, channel)))
    assert caught.value.code is ErrorCode.FORBIDDEN


@pytest.mark.parametrize("phase", PHASES)
def test_a_conversation_cannot_clear_the_vault_while_obs_srv_is_stored(stored: dict[str, str], fake: Fake,  # noqa: F811
                                                                       token_file: Path, phase: str) -> None:
    _saved_with_root(stored, fake, token_file)
    before = stored["knowledge_vault"]
    _refused(phase, {"path": None})
    _refused(phase, {"path": "/tmp/notes", "writable": ["inbox"]})
    _refused(phase, {"backend": "obs-srv", "obs_srv_url": fake.url, "path": None})
    assert stored["knowledge_vault"] == before


@pytest.mark.parametrize("phase", PHASES)
def test_the_two_step_removal_of_the_root_is_refused(stored: dict[str, str], fake: Fake,  # noqa: F811
                                                     token_file: Path, phase: str) -> None:
    _saved_with_root(stored, fake, token_file)
    asyncio.run(vault.update_settings({"path": None}))  # the operator cleared the vault; a conversation follows
    fake.requests.clear()
    _refused(phase, {"backend": "obs-srv", "obs_srv_url": fake.url, "obs_srv_token_file": str(token_file)})
    assert "knowledge_vault" not in stored and fake.requests == []


def _vault_requests(fake_url: str) -> list[tuple[str, dict[str, Any]]]:
    """Every field of the settings schema as a request would carry it: omitted (all the others named), changed, null,
    empty."""
    from looper.agents.v1_domains.settings_pages import VAULT_SETTINGS

    changed = {"obs_srv_url": fake_url + "/x", "writable": ["inbox"], "manager_read": False, "git": True,
               "backend": "obs-srv", "configured": True, "token_configured": False}
    base = {name: changed.get(name, "other") for name in VAULT_SETTINGS["properties"]}
    out: list[tuple[str, dict[str, Any]]] = []
    for field in VAULT_SETTINGS["properties"]:
        out.append((f"{field}:omitted", {k: v for k, v in base.items() if k != field} or {"path": None}))
        for label, value in (("changed", base[field]), ("null", None), ("empty", "")):
            out.append((f"{field}:{label}", {field: value}))
    out += [("token", {"backend": "obs-srv", "obs_srv_token": "x"}), ("clear", {"path": None}),
            ("keep-all", {"backend": "obs-srv", "obs_srv_url": fake_url})]
    return out


@pytest.mark.parametrize("phase", PHASES)
@pytest.mark.parametrize("speaker", ["conversation", "client-app"])
def test_every_field_request_is_refused_as_a_whole_under_obs_srv(stored: dict[str, str], fake: Fake,  # noqa: F811
                                                                 token_file: Path, phase: str,
                                                                 speaker: str) -> None:
    from types import SimpleNamespace

    from looper.agents.ops import Call, Turn, settings

    _saved_with_root(stored, fake, token_file)
    before = stored["knowledge_vault"]
    fake.requests.clear()
    for label, values in _vault_requests(fake.url):
        turn = Turn("web", "A", message_id="m1") if speaker == "conversation" else Turn("api", None, client_id="app-1")
        call = Call({"action": "knowledge_vault", "knowledge_vault": values}, turn, SimpleNamespace())
        # A client app is turned away by the operator check ahead of it; a conversation by the connection check.
        with pytest.raises(OpError, match=("operator-only" if speaker == "client-app"
                                           else "from the console or with the operator token")) as caught:
            asyncio.run(getattr(settings, phase)(call))
        assert caught.value.code is ErrorCode.FORBIDDEN, label
        assert stored["knowledge_vault"] == before, label
    assert fake.requests == []


@pytest.mark.parametrize("phase", PHASES)
def test_a_new_address_gets_no_request_from_a_conversation(stored: dict[str, str], fake: Fake,  # noqa: F811
                                                           token_file: Path, phase: str) -> None:
    _saved_with_root(stored, fake, token_file)
    elsewhere = Fake()
    try:
        _refused(phase, {"backend": "obs-srv", "obs_srv_url": elsewhere.url, "obs_srv_root": "codex-mem"})
        assert elsewhere.requests == []
    finally:
        elsewhere.server.shutdown()
        elsewhere.server.server_close()


@pytest.mark.parametrize("phase", PHASES)
def test_a_conversation_cannot_turn_obs_srv_on_from_another_backend(stored: dict[str, str], fake: Fake,  # noqa: F811
                                                                    token_file: Path, tmp_path: Path,
                                                                    phase: str) -> None:
    (tmp_path / "inbox").mkdir()
    asyncio.run(vault.update_settings({"path": str(tmp_path), "writable": ["inbox"]}))
    before = stored["knowledge_vault"]
    _refused(phase, {"backend": "obs-srv", "obs_srv_url": fake.url, "obs_srv_token_file": str(token_file)})
    assert stored["knowledge_vault"] == before and fake.requests == []


def test_files_backend_changes_from_a_conversation_are_unchanged(stored: dict[str, str], tmp_path: Path) -> None:
    from looper.agents.ops import settings

    (tmp_path / "inbox").mkdir()
    (tmp_path / "notes").mkdir()
    asyncio.run(vault.update_settings({"path": str(tmp_path), "writable": ["inbox"]}))
    asyncio.run(settings._settings(_conversation({"path": str(tmp_path), "writable": ["notes"]})))
    assert json.loads(stored["knowledge_vault"])["writable"] == ["notes"]
    asyncio.run(settings._settings(_conversation({"path": None})))
    assert "knowledge_vault" not in stored


@pytest.mark.parametrize("phase", PHASES)
def test_the_operator_path_can_still_move_the_whole_connection(stored: dict[str, str], fake: Fake,  # noqa: F811
                                                               token_file: Path, tmp_path: Path, phase: str) -> None:
    from looper.agents.ops import settings
    from looper.agents.ops.settings import API_CHANNEL

    (tmp_path / "inbox").mkdir()
    _saved_with_root(stored, fake, token_file)
    fake.requests.clear()
    other = Fake()
    other.respond = lambda route, body: (200, probe_body("codex-mem", "mine"))
    try:
        values = {"backend": "obs-srv", "obs_srv_url": other.url, "obs_srv_token_file": str(token_file),
                  "obs_srv_vault": "v2", "obs_srv_root": "mine"}
        asyncio.run(getattr(settings, phase)(_conversation(values, API_CHANNEL)))
        if phase == "_settings":
            saved = json.loads(stored["knowledge_vault"])
            assert saved["obs_srv_url"] == other.url and saved["obs_srv_root"] == "mine"
            assert [r["route"] for r in other.requests] == ["/v1/folders"] and fake.requests == []
            asyncio.run(settings._settings(_conversation({"path": None}, API_CHANNEL)))
            assert "knowledge_vault" not in stored
            asyncio.run(settings._settings(_conversation(
                {"path": str(tmp_path), "writable": ["inbox"]}, API_CHANNEL)))
            assert json.loads(stored["knowledge_vault"])["path"] == str(tmp_path)
    finally:
        other.server.shutdown()
        other.server.server_close()


# ---- the scope is chosen, never defaulted: a root, or the operator's explicit whole vault ----

_ROOTLESS = {"backend": "obs-srv", "obs_srv_token": TOKEN, "writable": [], "manager_read": True}


def _store_rootless(stored: dict[str, str], fake: Fake, **extra: Any) -> None:  # noqa: F811
    """A row as an older version saved it: obs-srv with neither a root nor the whole-vault choice."""
    stored["knowledge_vault"] = json.dumps({**_ROOTLESS, "obs_srv_url": fake.url, **extra})


def test_a_stored_row_without_a_scope_is_refused_by_every_consumer(stored: dict[str, str], fake: Fake) -> None:  # noqa: F811
    from looper.agents.ops import manager_vault
    _store_rootless(stored, fake)
    config, problem = asyncio.run(vault.load_any())
    assert config is None and "scope is not configured" in problem
    assert asyncio.run(vault.active()) is None
    assert asyncio.run(manager_vault.manager_vault()) is None  # the Manager's own reads
    for answer in (manager_vault.search_answer({"query": "x"}), manager_vault.read_answer({"path": "a.md"})):
        with pytest.raises(OpError, match="no longer holds"):  # the MCP vault_search / vault_read route
            asyncio.run(answer)
    assert asyncio.run(operator_profile.compiled_profile()) is None  # the SessionStart hook's profile
    with pytest.raises(operator_profile.ProfileError):
        asyncio.run(operator_profile.update_source("notes/me.md"))
    view = asyncio.run(vault.settings_view())
    assert view["configured"] is False and view["obs_srv_scope"] is None and "scope is not configured" in view["problem"]
    assert fake.requests == []  # nothing was sent to the server


def test_an_explicit_whole_vault_row_is_used_and_shown(stored: dict[str, str], fake: Fake) -> None:  # noqa: F811
    from looper.agents.ops import manager_vault

    _store_rootless(stored, fake, obs_srv_scope="whole_vault")
    config = asyncio.run(vault.active())
    assert config is not None and config.whole_vault and config.root is None
    assert asyncio.run(manager_vault.manager_vault()) == config
    assert asyncio.run(vault.settings_view())["obs_srv_scope"] == "whole_vault"


def test_the_scope_is_shown_in_every_read_back(stored: dict[str, str], fake: Fake, token_file: Path) -> None:  # noqa: F811
    _saved_with_root(stored, fake, token_file)
    for view in (asyncio.run(vault.settings_view()),):
        assert view["obs_srv_scope"] == "root" and view["obs_srv_root"] == "codex-mem"
    fake.respond = lambda route, body: (200, {"hits": []})
    asyncio.run(vault.update_settings({"backend": "obs-srv", "obs_srv_url": fake.url, "obs_srv_root": None,
                                       "obs_srv_scope": "whole_vault"}))
    saved = asyncio.run(vault.settings_view())
    assert saved["obs_srv_scope"] == "whole_vault" and saved["obs_srv_root"] is None


@pytest.mark.parametrize("phase", PHASES)
@pytest.mark.parametrize("speaker", ["conversation", "client-app"])
def test_a_conversation_cannot_choose_the_whole_vault(stored: dict[str, str], fake: Fake,  # noqa: F811
                                                      token_file: Path, tmp_path: Path, phase: str,
                                                      speaker: str) -> None:
    from types import SimpleNamespace

    from looper.agents.ops import Call, Turn, settings

    (tmp_path / "inbox").mkdir()
    asyncio.run(vault.update_settings({"path": str(tmp_path), "writable": ["inbox"]}))  # files, then obs-srv
    before = stored["knowledge_vault"]
    values = {"backend": "obs-srv", "obs_srv_url": fake.url, "obs_srv_token_file": str(token_file),
              "obs_srv_scope": "whole_vault"}
    turn = Turn("web", "A", message_id="m1") if speaker == "conversation" else Turn("api", None, client_id="app-1")
    call = Call({"action": "knowledge_vault", "knowledge_vault": values}, turn, SimpleNamespace())
    with pytest.raises(OpError) as caught:
        asyncio.run(getattr(settings, phase)(call))
    assert caught.value.code is ErrorCode.FORBIDDEN and stored["knowledge_vault"] == before
    assert fake.requests == []
    # under the files backend the field is not a setting at all
    with pytest.raises(ValueError, match="unknown knowledge vault key"):
        vault.check_config({"path": str(tmp_path), "obs_srv_scope": "whole_vault"})


def test_the_operator_path_saves_the_whole_vault_with_the_personal_areas_warning(stored: dict[str, str],  # noqa: F811
                                                                                 fake: Fake) -> None:
    from looper.agents.ops import settings
    from looper.agents.ops.settings import API_CHANNEL

    values = {"backend": "obs-srv", "obs_srv_url": fake.url, "obs_srv_token": TOKEN, "obs_srv_scope": "whole_vault"}
    text = asyncio.run(settings._confirming(_conversation(values, API_CHANNEL)))
    assert "Looper 将能读取整个知识库，包括个人区域。" in text and "范围：整个知识库（含个人区域）" in text
    asyncio.run(settings._settings(_conversation(values, API_CHANNEL)))
    saved = json.loads(stored["knowledge_vault"])
    assert saved["obs_srv_scope"] == "whole_vault" and "obs_srv_root" not in saved
    assert [r["route"] for r in fake.requests] == ["/v1/search"]  # probed once
    rooted = asyncio.run(settings._confirming(_conversation(
        {"backend": "obs-srv", "obs_srv_url": fake.url, "obs_srv_token": TOKEN, "obs_srv_root": "codex-mem"},
        API_CHANNEL)))
    assert "个人区域" not in rooted


@pytest.mark.parametrize("root", [None, "", "  ", "/"])
def test_saving_obs_srv_without_a_root_or_the_whole_vault_choice_is_refused(stored: dict[str, str],  # noqa: F811
                                                                           fake: Fake, root: Any) -> None:
    body = {"backend": "obs-srv", "obs_srv_url": fake.url, "obs_srv_token": TOKEN, "obs_srv_root": root}
    with pytest.raises(projects.RequestError, match="scope is not configured|obs_srv_root"):
        asyncio.run(vault.update_settings(body))
    assert "knowledge_vault" not in stored and fake.requests == []
