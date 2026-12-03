"""A Lark event line larger than asyncio's default 64 KiB reader limit must reach the adapter intact, and one
too large to hold is skipped without stopping the stream."""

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


def _collect(tmp_path: Path, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Run CliTransport.events() against the native CLI stand-in, which prints the world's events once."""
    world = tmp_path / "world.json"
    data = json.loads(world.read_text())
    data["events"] = events
    world.write_text(json.dumps(data))

    async def main() -> list[dict[str, Any]]:
        return [event async for event in CliTransport().events()]

    return asyncio.run(asyncio.wait_for(main(), 60))


def test_a_200_kib_message_is_delivered_intact(tmp_path: Path, lark_cli_stand_in: Path) -> None:
    big = "x" * (200 * 1024)
    got = _collect(tmp_path, [_event("om_small", "hi"), _event("om_big", big), _event("om_after", "after")])
    assert [event["message_id"] for event in got] == ["om_small", "om_big", "om_after"]
    assert got[1]["content"] == big


def test_an_over_bound_event_is_skipped_with_one_warning_and_the_stream_continues(
    tmp_path: Path, lark_cli_stand_in: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(lark_transport, "MAX_EVENT_LINE_BYTES", 128 * 1024)
    caplog.set_level(logging.WARNING, logger=lark_transport.logger.name)
    got = _collect(tmp_path, [_event("om_before", "a"), _event("om_huge", "y" * (300 * 1024)),
                              _event("om_after", "b")])
    assert [event["message_id"] for event in got] == ["om_before", "om_after"]
    warnings = [r.getMessage() for r in caplog.records if "too large" in r.getMessage()]
    assert len(warnings) == 1 and "om_huge" in warnings[0]
    assert int(warnings[0].split("size=")[1].split()[0]) > 300 * 1024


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
