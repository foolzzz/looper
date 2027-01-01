"""Unit tests for pre-hash secret redaction, cross-route blob splitting, Prompt Diff, and trace MCP tools."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from looper.agents.llmrec import capture, trace_inspector
from looper.agents.ops import ErrorCode, OpError, trace_tools


def test_sanitize_payload_scrubs_secrets_before_hashing():
    raw = {
        "system": [
            {
                "type": "text",
                "text": (
                    "Authorization: Bearer tok_super_secret_1234567890\n"
                    "api_key=sk-ant-abcdef1234567890xyz\n"
                    "jwt=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abc123def456\n"
                    "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAtest\n-----END RSA PRIVATE KEY-----\n"
                    "normal_text=hello world"
                ),
            }
        ],
        "headers": {"authorization": "Bearer secret999", "x-api-key": "sk-proj-999999999999"},
    }
    sanitized, changed = capture.sanitize_payload(raw)
    assert changed is True
    dumped = json.dumps(sanitized)
    for forbidden in (
        "tok_super_secret_1234567890",
        "sk-ant-abcdef1234567890xyz",
        "eyJhbGciOiJIUzI1NiJ9",
        "MIIEowIBAAKCAQEAtest",
        "secret999",
        "sk-proj-999999999999",
    ):
        assert forbidden not in dumped
    assert "normal_text=hello world" in dumped


def test_split_and_join_request_blobs_dedup_and_redaction():
    large_msg = {"role": "user", "content": "x" * 1024 + " Bearer secret_token_abcdef123456"}
    small_msg = {"role": "user", "content": "hi"}
    body = {
        "model": "test-model",
        "system": [{"type": "text", "text": "System prompt with sk-proj-secret1234567890"}],
        "tools": [{"name": "read_file", "input_schema": {"type": "object"}}],
        "messages": [large_msg, small_msg],
    }
    skeleton, parts, blobs, sys_hash, changed = capture.split_request_blobs(body, "/v1/messages")
    assert changed is True
    assert sys_hash is not None
    assert "$llmrec_blob" in skeleton["system"]
    assert "$llmrec_blob" in skeleton["tools"]
    assert "$llmrec_blob" in skeleton["messages"][0]
    assert "$llmrec_part" in skeleton["messages"][1]
    assert len(blobs) == 3
    assert len(parts) == 1
    assert "sk-proj-secret1234567890" not in json.dumps(blobs)
    assert "secret_token_abcdef123456" not in json.dumps(blobs)

    restored = capture.join_request(
        skeleton,
        parts,
        "/v1/messages",
        blobs={sha: val for sha, (_kind, val) in blobs.items()},
    )
    assert restored["tools"] == body["tools"]
    assert restored["messages"][1] == small_msg
    assert "<redacted>" in restored["system"][0]["text"]
    assert "<redacted>" in restored["messages"][0]["content"]


def test_diff_turns_payload_detects_prefix_break_and_append():
    base = {
        "id": 10,
        "path": "/v1/messages",
        "input_tokens": 100,
        "cache_read_tokens": 5000,
        "cache_write_tokens": 0,
        "request_body": {
            "system": [{"type": "text", "text": "Stable system prompt"}],
            "tools": [{"name": "read", "input_schema": {"type": "object"}}],
            "messages": [{"role": "user", "content": "turn 1"}],
        },
    }
    # Appending a message keeps prefix intact
    target_append = {
        **base,
        "id": 11,
        "input_tokens": 150,
        "cache_read_tokens": 5100,
        "request_body": {
            **base["request_body"],
            "messages": [
                {"role": "user", "content": "turn 1"},
                {"role": "assistant", "content": "reply 1"},
                {"role": "user", "content": "turn 2"},
            ],
        },
    }
    diff_ok = trace_inspector.diff_turns_payload(base, target_append)
    assert diff_ok["prefix_broken"] is False
    assert diff_ok["first_diverged_section"] is None
    assert diff_ok["sections"]["messages_added_count"] == 2
    assert diff_ok["token_delta"]["input_delta"] == 50

    # Mutating system breaks KV cache at system[0]
    target_broken = {
        **base,
        "id": 12,
        "input_tokens": 5200,
        "cache_read_tokens": 0,
        "cache_write_tokens": 5200,
        "request_body": {
            **base["request_body"],
            "system": [{"type": "text", "text": "Stable system prompt\ntimestamp=2027-01-01"}],
        },
    }
    diff_brk = trace_inspector.diff_turns_payload(base, target_broken)
    assert diff_brk["prefix_broken"] is True
    assert diff_brk["first_diverged_section"] == "system"
    assert diff_brk["first_diverged_index"] == 0
    assert diff_brk["sections"]["system_diff"] is not None
    assert "kv_cache_prefix_broken_at_system[0]" == diff_brk["token_delta"]["estimated_bloat_cause"]


def test_trace_mcp_tools_default_off_and_cap():
    trace_inspector.set_trace_mcp_tools_enabled(False)
    call = SimpleNamespace(arguments={"query": "hello"})
    with pytest.raises(OpError) as exc_info:
        asyncio.run(trace_tools.TRACE_SEARCH_TOOL.run(call))
    assert exc_info.value.code is ErrorCode.FORBIDDEN

    huge = {"items": [{"text": "a" * 50000}]}
    capped = trace_tools._cap_payload(huge, max_bytes=4096)
    assert capped["truncated"] is True
    assert len(json.dumps(capped).encode("utf-8")) <= 4096 + 256
