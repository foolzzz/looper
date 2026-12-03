"""A Lark event line larger than asyncio's default 64 KiB reader limit must reach the adapter intact, and one
over the cap is reported (with the ids in its prefix) without stopping the stream."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

import pytest

from looper.agents.channels import lark_transport
from looper.agents.channels.lark_transport import CliTransport

from lark_cli_stand_in import lark_cli_stand_in  # noqa: F401  (fixture)


def _event(message_id: str, content: str) -> dict[str, Any]:
    return {"type": "im.message.receive_v1", "chat_id": "oc_dm", "chat_type": "p2p", "message_id": message_id,
            "message_type": "text", "sender_type": "user", "sender_id": "ou_abcdefgh12", "content": content}


def _collect(tmp_path: Path, events: list[dict[str, Any]], *, cap: int | None = None) -> list[dict[str, Any]]:
    """Run CliTransport.events() against the native CLI stand-in, which prints the world's events once."""
    world = tmp_path / "world.json"
    data = json.loads(world.read_text())
    data["events"] = events
    world.write_text(json.dumps(data))

    async def main() -> list[dict[str, Any]]:
        transport = CliTransport() if cap is None else CliTransport(max_event_bytes=cap)
        return [event async for event in transport.events()]

    return asyncio.run(asyncio.wait_for(main(), 60))


def test_a_200_kib_message_is_delivered_intact(tmp_path: Path, lark_cli_stand_in: Path) -> None:
    big = "x" * (200 * 1024)
    got = _collect(tmp_path, [_event("om_small", "hi"), _event("om_big", big), _event("om_after", "after")])
    assert [event["message_id"] for event in got] == ["om_small", "om_big", "om_after"]
    assert got[1]["content"] == big


def test_an_over_cap_event_is_reported_with_its_ids_and_the_stream_continues(
    tmp_path: Path, lark_cli_stand_in: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    got = _collect(tmp_path, [_event("om_before", "a"), _event("om_huge", "y" * (300 * 1024)),
                              _event("om_after", "b")], cap=128 * 1024)
    assert [event["message_id"] for event in got] == ["om_before", "om_huge", "om_after"]
    marker = got[1]
    assert marker["type"] == lark_transport.OVERSIZED_EVENT
    assert (marker["chat_id"], marker["chat_type"], marker["sender_id"]) == ("oc_dm", "p2p", "ou_abcdefgh12")
    assert marker["size"] > 300 * 1024 and marker["limit"] == 128 * 1024
    assert "content" not in marker and "y" * 100 not in json.dumps(marker)
    assert got[2]["content"] == "b"


def test_an_id_cut_by_the_prefix_is_unknown_and_the_stream_continues(
    tmp_path: Path, lark_cli_stand_in: Path,
) -> None:
    head = lark_transport._OVERSIZED_HEAD_BYTES
    ident = "om_split_by_the_prefix_edge"
    base = {"type": "im.message.receive_v1", "pad": "", "message_id": ident, "chat_id": "oc_dm",
            "content": "y" * (200 * 1024)}
    # The id starts 8 bytes before the prefix ends: its closing quote is outside it.
    cut = {**base, "pad": "p" * (head - 8 - json.dumps(base).index(ident))}
    assert json.dumps(cut).index(ident) == head - 8
    got = _collect(tmp_path, [cut, _event("om_after", "b")], cap=64 * 1024)
    assert got[0]["type"] == lark_transport.OVERSIZED_EVENT and got[0]["message_id"] == ""
    assert got[1]["message_id"] == "om_after"


def test_the_configured_cap_is_honored(tmp_path: Path, lark_cli_stand_in: Path) -> None:
    event = _event("om_100k", "z" * (100 * 1024))
    assert _collect(tmp_path, [event], cap=64 * 1024)[0]["type"] == lark_transport.OVERSIZED_EVENT
    assert _collect(tmp_path, [event], cap=256 * 1024)[0]["content"] == event["content"]


def test_the_cap_setting_is_validated(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger=lark_transport.logger.name)
    cap = lark_transport.event_line_cap
    assert cap(None) == lark_transport.DEFAULT_MAX_EVENT_BYTES == 4 * 1024 * 1024
    assert cap(1024 * 1024) == 1024 * 1024
    assert not caplog.records
    for bad in (100, 10**12, "big", True, 1.5):
        caplog.clear()
        assert cap(bad) == lark_transport.DEFAULT_MAX_EVENT_BYTES
        assert len(caplog.records) == 1


async def _lines(chunks: tuple[bytes, ...], limit: int) -> list[Any]:
    reader = asyncio.StreamReader()
    for chunk in chunks:
        reader.feed_data(chunk)
    reader.feed_eof()
    return [item async for item in lark_transport._bounded_lines(reader, limit)]


def test_bounded_lines_handles_chunk_boundaries_and_a_last_line_without_newline() -> None:
    lines = asyncio.run(_lines((b'{"a":1}\n{"b"', b':2}\n\n{"c":3}'), 1024))
    assert lines == [b'{"a":1}', b'{"b":2}', b"", b'{"c":3}']


def test_bounded_lines_skips_an_oversized_line_across_chunks_and_resumes_at_the_next() -> None:
    head = b'{"message_id":"om_x","content":"'
    lines = asyncio.run(_lines((b"ok\n" + head + b"z" * 50, b"z" * 50, b'"}\nnext\n'), 64))
    assert lines[0] == b"ok" and lines[2] == b"next" and len(lines) == 3
    skipped = lines[1]
    assert isinstance(skipped, lark_transport._Oversized)
    assert skipped.size == len(head) + 100 + 2 and skipped.head.startswith(head)
