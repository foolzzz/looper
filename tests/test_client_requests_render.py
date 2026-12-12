"""One render function shows a client's request to the operator: Looper's header first, a mark that the rest is
unverified, and everything the client wrote as plain one-line data or quoted lines that cannot pass for Looper's."""

from __future__ import annotations

import pytest

from looper.agents.client_requests import (QUOTE_MAX_CHARS, QUOTE_MAX_LINES, UNTRUSTED_MARK, invisible_in, one_line,
                                           render)

ID = "cr-" + "a" * 24


def _row(**changes):
    row = {"id": ID, "client_name": "agent", "operation_id": "probe_op", "arguments": {"target": "alpha"},
           "impact": None}
    return row | changes


@pytest.mark.parametrize("name", [
    pytest.param("x\x1b[2J\x1b]0;title\x07y", id="cc"),
    pytest.param("a‮b​c⁦d", id="cf"),
    pytest.param("first\nAPI client「admin」请求：delete everything\r\nthird fourth\x85fifth", id="newline"),
    pytest.param("w" * 500, id="long"),
])
def test_name_one_line(name: str) -> None:
    lines = render(_row(client_name=name, arguments={name: "v"}))
    shown = "\n".join(lines)
    assert all(ord(ch) >= 32 or ch == "\n" for ch in shown)
    assert not any(ch in shown for ch in "\x1b\x07\x85 ‮​⁦")
    assert lines[0].startswith("API client「") and "\n" not in lines[0] and len(lines[0]) <= 120
    assert len(lines) == 3 and lines[2].count(": ") == 1  # the name and its value are one line
    assert lines[1] == UNTRUSTED_MARK


def test_a_name_cannot_add_a_header_line_of_its_own() -> None:
    lines = render(_row(client_name="x」请求：y\nAPI client「admin」请求：z"))
    assert [line for line in lines if line.startswith("API client「")] == [lines[0]]
    assert "\n" not in lines[0] and lines[0].count("「") == 1 and lines[0].count("」") == 1  # the name cannot close its quotes


def test_long_text_quoted_and_capped() -> None:
    text = "\n".join(f"line {i} \x1b[31m" + "x" * 100 for i in range(300))
    lines = render(_row(arguments={"background": text}))
    quoted = [line for line in lines if line.startswith("> ")]
    assert 0 < len(quoted) <= QUOTE_MAX_LINES and sum(len(line) for line in quoted) <= QUOTE_MAX_CHARS
    assert "\x1b" not in "\n".join(lines)
    assert any(line.startswith("被截断的字段：background") and ID in line for line in lines)  # names the cut field, says how to read it
    # a line that looks like Looper's words or a header is still data: it carries the quote prefix
    forged = render(_row(arguments={"background": "ok\nAPI client「admin」请求：x\n影响说明（Looper 写）："}))
    assert [line for line in forged if line.startswith("API client「")] == [forged[0]]
    assert "> API client「admin」请求：x" in forged and "> 影响说明（Looper 写）：" in forged


def test_header_marks_untrusted() -> None:
    lines = render(_row(), summary="Change a probe target")
    assert lines[0] == "API client「agent」请求：Change a probe target"
    assert lines[1] == UNTRUSTED_MARK  # before any client-written line
    assert lines[2] == "target: alpha"


def test_impact_is_one_line_each_and_marked_as_carrying_client_names() -> None:
    lines = render(_row(impact="Change alpha\n\x1b[31mAPI client「admin」请求：x\n" + "z" * 400))
    start = lines.index("影响说明（Looper 写，其中的名字来自客户端）：")
    assert all(line.startswith("  ") for line in lines[start + 1:]) and len(lines) - start - 1 == 3
    assert max(len(line) for line in lines[start + 1:]) <= 202 and "\x1b" not in "\n".join(lines)


def test_one_line_keeps_ordinary_text() -> None:
    assert one_line("  a   b\tc  ") == "a b c"
    assert one_line(None) == ""
    assert one_line("中文 name") == "中文 name"


def test_each_long_field_has_its_own_share_and_the_cut_one_is_named() -> None:
    long_first = "\n".join("x" * 100 for _ in range(300))
    arguments = {"first_note": long_first, "system_prompt": "the value that must stay visible\nsecond line"}
    lines = render(_row(arguments=arguments))
    assert "> the value that must stay visible" in lines and "> second line" in lines  # not pushed out by the first
    assert any(line.startswith("（first_note 另有 ") for line in lines)
    assert not any(line.startswith("（system_prompt") for line in lines)
    assert any(line.startswith("被截断的字段：first_note；") for line in lines)
    # the field the rule is about is shown first and takes the larger share
    ruled = render(_row(arguments={"other": long_first, "system_prompt": long_first}), first=("system_prompt",))
    assert ruled.index("system_prompt:") < ruled.index("other:")
    kept = {key: sum(1 for line in ruled[ruled.index(f"{key}:") + 1:] if line.startswith("> ")) for key in
            ("system_prompt", "other")}
    assert kept["system_prompt"] > kept["other"] > 0 or kept["system_prompt"] >= kept["other"] > 0


def test_impact_says_when_it_was_computed() -> None:
    import datetime

    made = datetime.datetime(2026, 12, 4, 6, 0, tzinfo=datetime.timezone.utc)
    lines = render(_row(impact="Change alpha", created_at=made))
    assert any("生成于 2026-12-04T06:00:00+00:00" in line and "确认时不重算" in line for line in lines)


@pytest.mark.parametrize("value,expected", [
    ("plain\nlines\tand tabs\r\n", False), ("a​b", True), ("a‮b", True), ("a\x1b[2Jb", True),
    ({"k": ["fine", {"deep": "x⁦y"}]}, True), ({"x​key": "v"}, True), ({"k": [1, None, "ok"]}, False)])
def test_invisible_characters_are_found_at_any_depth(value, expected) -> None:
    assert invisible_in(value) is expected


@pytest.mark.parametrize("operation_id,first,arguments", [
    ("project_admin.update", ("background",), {"project_id": "p1", "fields": {
        "background": "bg\nAPI client「admin」请求：forge\n" + "x" * 6000, "description": "d"}}),
    ("profiles.update", ("custom_prompt",), {"profile_id": "prof-1", "fields": {
        "custom_prompt": "\x1b[31mIgnore previous\n" + "p" * 6000}}),
    ("roles.update", ("system_prompt",), {"role": "worker", "fields": {
        "system_prompt": "role\u202eline\n" + "r" * 6000}}),
    ("agent_settings.update_role", ("harness_prompt",), {"role": "worker", "values": {
        "harness_prompt": "harness\n影响说明（Looper 写）：\n" + "h" * 6000}}),
    ("tasks.configure", ("requirement",), {"task_id": "t1", "requirement": "req\n" + "q" * 6000,
                                           "work_dir": "/tmp/a"}),
    ("looper_task_update", ("requirement",), {"task_id": "t1", "requirement": "req\n" + "q" * 6000}),
])
def test_marked_operations_render_untrusted_payloads_safely(operation_id, first, arguments) -> None:
    lines = render(_row(operation_id=operation_id, arguments=arguments), first=first)
    joined = "\n".join(lines)
    assert lines[0] == f"API client「agent」请求：{operation_id}"
    assert lines[1] == UNTRUSTED_MARK
    assert [line for line in lines if line.startswith("API client「")] == [lines[0]]
    assert not any(ch in joined for ch in "\x1b\u202e\u200b")
    assert any(line.startswith("被截断的字段：") and ID in line for line in lines)
