"""Unit tests for deterministic human-readable Needs You validator (RFC M1 §3.4)."""

from __future__ import annotations

import pytest

from looper.agents.work_items_validator import (
    NeedsYouValidationError,
    sanitize_human_question,
    validate_needs_you_answers,
    validate_needs_you_asks,
)


def _valid_ask(**overrides):
    base = {
        "id": "q1",
        "question": "PR #123 测试失败已尝试自动修复 2 次仍未通过，希望怎么处理？",
        "options": [
            {"key": "retry", "label": "继续排查", "description": "额外增加 1 次修复预算"},
            {"key": "takeover", "label": "我来手动接管", "description": "暂停自动监控并保留分支"},
            {"key": "close", "label": "暂不合并，先搁置"},
        ],
        "recommended_index": 0,
        "multi_select": False,
        "allow_free_text": True,
    }
    base.update(overrides)
    return base


def test_valid_asks_pass_and_normalize():
    asks = validate_needs_you_asks([_valid_ask()])
    assert len(asks) == 1
    assert asks[0]["id"] == "q1"
    assert asks[0]["recommended_index"] == 0
    assert asks[0]["multi_select"] is False
    assert asks[0]["allow_free_text"] is True
    assert len(asks[0]["options"]) == 3


@pytest.mark.parametrize(
    "bad_question,expected_code",
    [
        ("x" * 141, "question_too_long"),
        ("请确认 task_62b25a117631 是否继续？", "leaks_internal_id"),
        ("请处理 dispatch_9f1a2b3c 的异常", "leaks_internal_id"),
        ("账本项 L-0012 是否关闭？", "leaks_internal_id"),
        ("会话 58b368c8-347e-4d2f-b904-bd8f93a998dc 需要确认", "leaks_uuid"),
        ("提交 fdcb08436 是否合入？", "leaks_commit_sha"),
        ("完整 SHA 1234567890abcdef1234567890abcdef12345678 失败", "leaks_commit_sha"),
        ("是否合并 MR-1 的改动？", "leaks_internal_tag"),
        ("请评审 ADR-3 设计方案", "leaks_internal_tag"),
        ("评审项 B1 是否需要修改？", "leaks_internal_tag"),
        ("评审项 S2 可以忽略吗？", "leaks_internal_tag"),
        ("检查 /Users/alice/repo/main.py 是否修改？", "leaks_local_path"),
        ("查看 /home/runner/work/app.py 报错？", "leaks_local_path"),
        ("查看 /var/folders/ab/tmp.log 报错？", "leaks_local_path"),
        (r"查看 C:\Users\alice\app.py 报错？", "leaks_local_path"),
    ],
)
def test_machine_leaks_and_length_are_rejected(bad_question, expected_code):
    with pytest.raises(NeedsYouValidationError) as exc_info:
        validate_needs_you_asks([_valid_ask(question=bad_question)])
    codes = {v["code"] for v in exc_info.value.violations}
    assert expected_code in codes, exc_info.value.violations


def test_leak_inside_option_label_and_description_is_rejected():
    ask = _valid_ask(
        options=[
            {"key": "a", "label": "查看 task_abcdef1234", "description": "路径 /Users/bob/app"},
        ],
        recommended_index=0,
    )
    with pytest.raises(NeedsYouValidationError) as exc_info:
        validate_needs_you_asks([ask])
    codes = {v["code"] for v in exc_info.value.violations}
    assert "leaks_internal_id" in codes
    assert "leaks_local_path" in codes


def test_schema_bounds_are_enforced():
    # Empty asks
    with pytest.raises(NeedsYouValidationError):
        validate_needs_you_asks([])

    # Too many asks (>5)
    with pytest.raises(NeedsYouValidationError):
        validate_needs_you_asks([_valid_ask(id=f"q{i}") for i in range(6)])

    # Duplicate ask IDs
    with pytest.raises(NeedsYouValidationError) as exc_info:
        validate_needs_you_asks([_valid_ask(id="q1"), _valid_ask(id="q1")])
    assert any(v["code"] == "duplicate_ask_id" for v in exc_info.value.violations)

    # recommended_index out of range
    with pytest.raises(NeedsYouValidationError) as exc_info:
        validate_needs_you_asks([_valid_ask(recommended_index=5)])
    assert any(v["code"] == "recommended_index_out_of_range" for v in exc_info.value.violations)

    # Empty options with allow_free_text=False
    with pytest.raises(NeedsYouValidationError) as exc_info:
        validate_needs_you_asks([_valid_ask(options=[], recommended_index=None, allow_free_text=False)])
    assert any(v["code"] == "options_required_when_free_text_disabled" for v in exc_info.value.violations)


def test_validate_answers_single_multi_and_free_text():
    asks = validate_needs_you_asks([
        _valid_ask(id="q1", multi_select=False, allow_free_text=False),
        _valid_ask(id="q2", multi_select=True, allow_free_text=True),
    ])

    # Valid answers
    res = validate_needs_you_answers(
        asks,
        [
            {"ask_id": "q1", "selected": ["retry"]},
            {"ask_id": "q2", "selected": ["retry", "takeover"], "free_text": "先跑一次"},
        ],
    )
    assert len(res) == 2

    # Free text disallowed on q1
    with pytest.raises(NeedsYouValidationError) as exc_info:
        validate_needs_you_answers(
            asks,
            [
                {"ask_id": "q1", "free_text": "自定义"},
                {"ask_id": "q2", "selected": ["retry"]},
            ],
        )
    assert any(v["code"] == "free_text_not_allowed" for v in exc_info.value.violations)

    # Multiple options disallowed on single-select q1
    with pytest.raises(NeedsYouValidationError) as exc_info:
        validate_needs_you_answers(
            asks,
            [
                {"ask_id": "q1", "selected": ["retry", "close"]},
                {"ask_id": "q2", "selected": ["retry"]},
            ],
        )
    assert any(v["code"] == "multiple_options_not_allowed" for v in exc_info.value.violations)

    # Missing answer for q2
    with pytest.raises(NeedsYouValidationError) as exc_info:
        validate_needs_you_answers(asks, [{"ask_id": "q1", "selected": ["retry"]}])
    assert any(v["code"] == "missing_answer" for v in exc_info.value.violations)


def test_sanitize_human_question_strips_machine_identifiers():
    raw = "请确认 task_62b25a117631 在 /Users/alice/app 中提交 fdcb08436 的改动？"
    cleaned = sanitize_human_question(raw)
    asks = validate_needs_you_asks([_valid_ask(question=cleaned)])
    assert asks[0]["question"] == cleaned
