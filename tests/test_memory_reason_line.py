"""The commit reason Looper sends to obs-srv stays within the server's 200-character limit, and the server's answer
for a path that was never written (history 404) is "no commits", not an error. Fake server, synthetic data."""

from __future__ import annotations

import asyncio

import pytest

from looper.agents import memory_write as writer, vault, vault_obs_srv
from looper.agents.ops import ErrorCode, OpError
from tests.obs_srv_fake import REASON_MAX, TOKEN, FakeObs

ROW = {"id": 42, "attempts": 2, "revision": 3, "content_hash": "ab" * 32}


def found(title: str, tasks: int = 4, *, leads: int = 0) -> dict:
    sources = [{"kind": "journal", "task_id": f"t-{i:014d}"} for i in range(tasks)]
    sources += [{"kind": "lead", "lead_id": 1000 + i} for i in range(leads)]
    return {"sources": sources, "candidate": {**ROW, "title": title}}


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def obs():
    fake = FakeObs({"mem/a.md": "x\n"})
    yield fake
    fake.close()


@pytest.fixture
def config(obs):
    return vault.check_config({"backend": "obs-srv", "obs_srv_url": obs.url, "obs_srv_token": TOKEN,
                               "obs_srv_scope": "whole_vault", "writable": []})


@pytest.mark.parametrize("target", [199, 200, 201])
def test_a_reason_is_cut_to_the_limit_by_characters_and_keeps_the_marker(target):
    empty = len(writer.reason_line(found("")))
    title = "t" * (target - empty)
    assert 0 < len(title) <= 120, "the case must be reachable with a 120-character title"
    line = writer.reason_line(found(title))
    # whole names are dropped from the origin, so the shortened line may end a few characters under the limit
    assert len(line) == target if target <= REASON_MAX else REASON_MAX - 25 <= len(line) <= REASON_MAX
    assert line.endswith(title)  # the origin gives way first: a title that can still fit is kept whole
    assert ("more" in line) == (target > REASON_MAX)
    assert writer.reason_pattern(ROW).search(line)  # recovery still finds the candidate, revision and hash
    assert "M-0042 a2 rev3 abababababab" in line


def test_many_sources_and_a_long_title_stay_within_the_limit():
    for tasks, leads in ((6, 0), (12, 5), (1, 30), (0, 0)):
        line = writer.reason_line(found("T" * 60, tasks, leads=leads))
        assert len(line) <= REASON_MAX and "\n" not in line
        assert writer.reason_pattern(ROW).search(line)
        assert line.endswith("T" * 60)  # the origin gives way before the title does
    assert "more" in writer.reason_line(found("T" * 60, 12))
    assert writer.reason_line(found("T", 1)).startswith("looper: task t-00000000000000 memory: ")  # short stays whole


def test_wide_unicode_titles_are_counted_in_characters_not_bytes_and_cut_with_an_ellipsis(monkeypatch):
    monkeypatch.setattr(writer, "_TITLE_MAX_CHARS", 190)  # a title the origin cannot make room for
    line = writer.reason_line(found("记" * 190, 6))
    assert len(line) == REASON_MAX and len(line.encode()) > REASON_MAX  # characters, as the server counts
    assert line.endswith("记…") and writer.reason_pattern(ROW).search(line)
    assert line.startswith("looper: task t-00000000000000 ") and "M-0042 a2 rev3 abababababab" in line


@pytest.mark.parametrize("tasks,title", [(6, "T" * 60), (12, "记" * 120), (0, "short")])
def test_the_server_takes_every_reason_line(obs, config, tasks, title):
    line = writer.reason_line(found(title, tasks))
    run(vault_obs_srv.apply_writes(config, [("mem/new.md", "n\n", None)], line))
    assert obs.applies()[-1]["reason"] == line


def test_the_fake_refuses_a_longer_or_multi_line_reason_like_obs_srv(obs, config):
    """Control: the limit is really enforced, so the tests above prove something."""
    for reason in ("r" * (REASON_MAX + 1), "two\nlines"):
        with pytest.raises(OpError) as caught:
            run(vault_obs_srv.apply_writes(config, [("mem/new.md", "n\n", None)], reason))
        assert caught.value.code is ErrorCode.INVALID
    run(vault_obs_srv.apply_writes(config, [("mem/new.md", "n\n", None)], "r" * REASON_MAX))


def test_history_of_a_path_never_written_is_empty_not_an_error(obs, config):
    assert run(vault_obs_srv.history(config, "mem/never.md")) == []
    assert [e["subject"] for e in run(vault_obs_srv.history(config, "mem/a.md"))] == ["Seed"]
    obs.history_status = 503  # any other failure is still an error
    with pytest.raises(OpError):
        run(vault_obs_srv.history(config, "mem/a.md"))
