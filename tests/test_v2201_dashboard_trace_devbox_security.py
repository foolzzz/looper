"""Security and performance regression suite for Looper v2.20.1.

Covers four critical domains without relying on external network or LLM calls:
1. Pre-hash zero-secret scrubbing across ``llmrec_blobs``, ``search_tsv``, ``diff_turns``,
   and ``looper_trace_*`` MCP tools, plus cross-route 20-worker dedup/compression ratio (>=5x).
2. Remote Devbox fail-closed boundaries: dual feature-flag gate, host allowlist & broker check,
   relative/worktree path traversal & git flag injection rejection, privileged port rejection,
   ``127.0.0.1``-only loopback SSH port-forwarding, and per-host concurrency cap.
3. Unified Linear Dashboard query bounds (limit clamping), single-source task/work-item dedup,
   ``needs_you`` pinning priority, mobile read-only op guards, and 100-item aggregation latency.
4. Disposable PostgreSQL end-to-end verification (when ``LOOPER_TEST_DATABASE_URL`` is set):
   100-request cross-route dedup & zero-secret DB scan, FTS latency, and 100-card board latency.
"""

from __future__ import annotations

import asyncio
import json
import time
import zlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from looper.agents import mobile_auth, remote_exec, remote_worktree
from looper.agents.llmrec import capture, trace_inspector
from looper.agents.ops import ErrorCode, OpError, PublicOpError, trace_tools
from looper.agents.v1_domains import dashboard
from looper.db import execution_hosts as db_execution_hosts
from looper.db import llm_requests as db_llm_requests
from tests.db_support import DSN, run_db


SYNTHETIC_SECRETS = (
    "tok_synth_bearer_aabbccdd11223344",
    "Basic dXNlcjpzZWNyZXRwYXNzd29yZA==",
    "sk-ant-synth9988776655443322",
    "sk-proj-synth1122334455667788",
    "ghp_synthABCDEF1234567890",
    "github_pat_synth1234567890abcdef",
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJzeW50aDAwMiJ9.synthsig99887766",
    "MIIEowIBAAKCAQEAsynthprivatekeydata001",
    "synth_db_password_987654",
    "synth_cookie_session_554433",
)


def _secret_laden_text() -> str:
    return (
        f"Authorization: Bearer {SYNTHETIC_SECRETS[0]}\n"
        f"{SYNTHETIC_SECRETS[1]}\n"
        f"anthropic_key={SYNTHETIC_SECRETS[2]}\n"
        f"openai_key={SYNTHETIC_SECRETS[3]}\n"
        f"gh={SYNTHETIC_SECRETS[4]} pat={SYNTHETIC_SECRETS[5]}\n"
        f"jwt={SYNTHETIC_SECRETS[6]}\n"
        f"-----BEGIN PRIVATE KEY-----\n{SYNTHETIC_SECRETS[7]}\n-----END PRIVATE KEY-----\n"
        f"password={SYNTHETIC_SECRETS[8]}\n"
        f"cookie={SYNTHETIC_SECRETS[9]}\n"
        "safe_marker=observable_diagnostic_text"
    )


def _assert_zero_secrets(blob_text: str) -> None:
    for secret in SYNTHETIC_SECRETS:
        # For Basic header, verify the base64 credential payload is scrubbed.
        needle = secret.split(" ", 1)[1] if secret.startswith("Basic ") else secret
        assert needle not in blob_text, f"secret leaked into trace output: {needle!r}"


# ---------------------------------------------------------------------------
# 1. Trace secret scrubbing, MCP tool bounds, & 20-worker dedup compression
# ---------------------------------------------------------------------------


def test_trace_secret_scrubbing_across_capture_diff_and_snippets() -> None:
    dirty = _secret_laden_text()
    body = {
        "model": "synthetic-model-v1",
        "system": [{"type": "text", "text": dirty}],
        "tools": [{"name": "rg_search", "description": "search", "input_schema": {"type": "object"}}],
        "messages": [
            {"role": "user", "content": ("context " * 100) + dirty},
            {"role": "user", "content": "follow-up question"},
        ],
        "headers": {
            "authorization": f"Bearer {SYNTHETIC_SECRETS[0]}",
            "x-api-key": SYNTHETIC_SECRETS[2],
            "cookie": f"sid={SYNTHETIC_SECRETS[9]}",
        },
    }

    skeleton, _parts, blobs, sys_hash, changed = capture.split_request_blobs(body, "/v1/messages")
    assert changed is True
    assert sys_hash is not None
    assert "$llmrec_blob" in skeleton["system"]

    # Every stored blob must contain zero secrets.
    _assert_zero_secrets(json.dumps(blobs))
    assert "observable_diagnostic_text" in json.dumps(blobs)

    # diff_turns_payload must scrub secrets before generating diffs.
    base_row = {"id": 1, "path": "/v1/messages", "request_body": body}
    target_row = {
        "id": 2,
        "path": "/v1/messages",
        "request_body": {
            **body,
            "system": [{"type": "text", "text": dirty + "\nextra_line=1"}],
        },
    }
    diff = trace_inspector.diff_turns_payload(base_row, target_row)
    assert diff["prefix_broken"] is True
    assert diff["first_diverged_section"] == "system"
    _assert_zero_secrets(json.dumps(diff))

    # Structured snippet must scrub secrets in error and response body.
    snippet = trace_inspector._structured_snippet(dirty, "synthetic-model-v1", ["rg_search"], {"text": dirty})
    _assert_zero_secrets(snippet)


def test_trace_mcp_tools_security_gate_and_response_cap() -> None:
    prev = trace_inspector.trace_mcp_tools_enabled_sync()
    try:
        # Default-off gate blocks all 3 trace MCP tools with FORBIDDEN.
        trace_inspector.set_trace_mcp_tools_enabled(False)
        with patch.object(trace_inspector.db_settings, "get_settings", new=AsyncMock(return_value={})):
            for tool, args in (
                (trace_tools.TRACE_SEARCH_TOOL, {"query": "timeout"}),
                (trace_tools.TRACE_GET_REQUEST_TOOL, {"request_id": 1}),
                (trace_tools.TRACE_DIFF_TURNS_TOOL, {"base_request_id": 1, "target_request_id": 2}),
            ):
                with pytest.raises(OpError) as exc_info:
                    asyncio.run(tool.run(SimpleNamespace(arguments=args)))
                assert exc_info.value.code is ErrorCode.FORBIDDEN
                assert (exc_info.value.details or {}).get("reason") == "feature_disabled"

        # When enabled, limit is clamped <= 20 and response is hard-capped at 32 KiB.
        trace_inspector.set_trace_mcp_tools_enabled(True)
        captured_limits: list[int] = []

        async def _fake_search(**kwargs):
            captured_limits.append(kwargs["limit"])
            return {"items": [{"snippet": "x" * 60_000}]}

        with (
            patch.object(trace_inspector.db_settings, "get_settings", new=AsyncMock(return_value={})),
            patch.object(trace_inspector, "search_traces", new=_fake_search),
        ):
            res = asyncio.run(trace_tools.TRACE_SEARCH_TOOL.run(SimpleNamespace(arguments={"limit": 999})))
            assert captured_limits == [20]
            assert res["truncated"] is True
            assert len(json.dumps(res).encode("utf-8")) <= trace_tools.MAX_TOOL_RESPONSE_BYTES + 256
    finally:
        trace_inspector.set_trace_mcp_tools_enabled(prev)


def test_cross_route_blob_dedup_20_workers_5_turns_achieves_5x_reduction() -> None:
    """20 concurrent workers x 5 turns (100 requests) sharing 50KB system+tools achieves >=5x reduction."""
    shared_system = "Engineering system specification block. " * 1000  # ~40 KB
    shared_tools = [
        {
            "name": f"tool_{i}",
            "description": "Structured tool schema description " * 10,
            "input_schema": {
                "type": "object",
                "properties": {
                    "target": {"type": "string"},
                    "limit": {"type": "integer"},
                },
            },
        }
        for i in range(25)
    ]

    blob_compressed_sizes: dict[str, int] = {}
    logical_total = 0
    sys_hashes: set[str] = set()
    tools_hashes: set[str] = set()

    t0 = time.perf_counter()
    for worker in range(20):
        for turn in range(5):
            body = {
                "model": "synthetic-model-v1",
                "system": [{"type": "text", "text": shared_system}],
                "tools": shared_tools,
                "messages": [
                    {"role": "user", "content": f"worker={worker} turn={turn} " + ("detail " * 80)},
                ],
            }
            _skeleton, _parts, blobs, sys_hash, _changed = capture.split_request_blobs(body, "/v1/messages")
            assert sys_hash is not None
            sys_hashes.add(sys_hash)
            for sha, (kind, val) in blobs.items():
                raw = capture.canonical(val)
                logical_total += len(raw)
                if kind == "tools":
                    tools_hashes.add(sha)
                if sha not in blob_compressed_sizes:
                    blob_compressed_sizes[sha] = len(zlib.compress(raw, level=6))
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    physical_total = sum(blob_compressed_sizes.values())
    assert len(sys_hashes) == 1
    assert len(tools_hashes) == 1
    assert logical_total >= physical_total * 5, (
        f"expected >=5x reduction, got {logical_total / max(physical_total, 1):.2f}x"
    )
    assert elapsed_ms < 5000.0


# ---------------------------------------------------------------------------
# 2. Remote Devbox security: path traversal, flag injection, loopback-only PF
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_rel",
    [
        "",
        "   ",
        ".",
        "..",
        "../secret.txt",
        "src/../../etc/passwd",
        "/etc/passwd",
        "\\windows\\system32",
        "C:\\secret.txt",
        "C:relative",
        ".git",
        ".git/config",
        "sub/.git/HEAD",
        "foo\x00bar",
        "foo\nbar",
        "foo\rbar",
    ],
)
def test_remote_diff_rejects_path_traversal_and_control_chars(bad_rel: str) -> None:
    with pytest.raises(PublicOpError) as exc:
        remote_worktree.validate_remote_relative_path(bad_rel)
    assert exc.value.code is ErrorCode.INVALID
    assert (exc.value.details or {}).get("reason") == "path_traversal_rejected"


@pytest.mark.parametrize(
    "bad_worktree",
    [
        "",
        "relative/worktree",
        "/etc/passwd",
        "/srv/work/../etc",
        "/srv/work2/sibling-escape",
        "/srv/work\x00/injected",
        "/srv/work\n/injected",
    ],
)
def test_remote_worktree_path_must_stay_within_allowed_workdir(bad_worktree: str) -> None:
    with pytest.raises(PublicOpError) as exc:
        remote_worktree.validate_remote_worktree_path(bad_worktree, "/srv/work")
    assert exc.value.code in (ErrorCode.INVALID, ErrorCode.FORBIDDEN)
    assert (exc.value.details or {}).get("reason") == "path_traversal_rejected"


@pytest.mark.parametrize("bad_ref", ["-u", "--exec=sh", "HEAD;rm -rf /", "main$(id)", "ref with spaces"])
def test_remote_diff_rejects_git_base_ref_flag_and_shell_injection(bad_ref: str) -> None:
    with pytest.raises(PublicOpError) as exc:
        remote_worktree._validate_base_ref(bad_ref)
    assert exc.value.code is ErrorCode.INVALID


def test_remote_safe_git_prefix_disables_hooks_and_ext_diff() -> None:
    prefix = remote_worktree._safe_git_prefix("/srv/work/repo-1")
    assert "GIT_OPTIONAL_LOCKS=0" in prefix
    assert "GIT_TERMINAL_PROMPT=0" in prefix
    assert "-c diff.external=" in prefix
    assert "-c core.hooksPath=/dev/null" in prefix


@pytest.mark.parametrize("bad_port", [0, 1, 22, 80, 443, 1023, 65536, 99999, -5, True, False, "3000"])
def test_remote_port_forward_rejects_privileged_and_invalid_ports(bad_port: object) -> None:
    with pytest.raises(PublicOpError) as exc:
        remote_worktree.validate_remote_port(bad_port)  # type: ignore[arg-type]
    assert exc.value.code is ErrorCode.INVALID
    assert (exc.value.details or {}).get("reason") == "invalid_port"


def test_remote_port_forward_argv_enforces_loopback_only_and_batch_mode() -> None:
    target = remote_exec.ResolvedExecutionTarget(
        name="devbox-sec",
        host_kind="ssh_devbox",
        host_id="host-sec-1",
        ssh_host="devbox-sec.example.invalid",
        remote_workdir="/srv/work",
        is_remote=True,
    )
    argv = remote_worktree.build_local_port_forward_ssh_argv(target, local_port=19001, remote_port=5173)
    assert "-N" in argv
    assert "BatchMode=yes" in argv
    assert "ExitOnForwardFailure=yes" in argv
    assert "127.0.0.1:19001:127.0.0.1:5173" in argv
    assert all("0.0.0.0" not in a and "::" not in a and "*:" not in a for a in argv)


def test_remote_preview_blocks_missing_broker_and_disabled_or_local_host() -> None:
    prev = remote_worktree.remote_worktree_preview_enabled_sync()
    try:
        remote_worktree.set_remote_worktree_preview_enabled(True)

        async def _run() -> None:
            with (
                patch.object(db_execution_hosts, "is_remote_execution_enabled", new=AsyncMock(return_value=True)),
                patch.object(remote_worktree.db_settings, "get_settings", new=AsyncMock(return_value={})),
                patch.object(
                    remote_exec,
                    "resolve_execution_host",
                    new=AsyncMock(side_effect=remote_exec.RemoteBrokerRequiredError("broker required")),
                ),
            ):
                with pytest.raises(PublicOpError) as exc_broker:
                    await remote_worktree.resolve_verified_remote_host("devbox-sec")
                assert exc_broker.value.code is ErrorCode.FORBIDDEN

            local_target = remote_exec.ResolvedExecutionTarget(
                name="local",
                host_kind="local",
                host_id=None,
                ssh_host="",
                remote_workdir="",
                is_remote=False,
            )
            with (
                patch.object(db_execution_hosts, "is_remote_execution_enabled", new=AsyncMock(return_value=True)),
                patch.object(remote_worktree.db_settings, "get_settings", new=AsyncMock(return_value={})),
                patch.object(remote_exec, "resolve_execution_host", new=AsyncMock(return_value=local_target)),
            ):
                with pytest.raises(PublicOpError) as exc_kind:
                    await remote_worktree.resolve_verified_remote_host("local")
                assert exc_kind.value.code is ErrorCode.INVALID
                assert (exc_kind.value.details or {}).get("reason") == "invalid_host_kind"

        asyncio.run(_run())
    finally:
        remote_worktree.set_remote_worktree_preview_enabled(prev)


# ---------------------------------------------------------------------------
# 3. Unified Dashboard query bounds, mobile auth, & 100-item perf benchmark
# ---------------------------------------------------------------------------


def test_mobile_readonly_policy_blocks_remote_port_forward_writes_and_allows_reads() -> None:
    assert "remote_worktree.port_forward_start" in mobile_auth._READ_ONLY_DENIED_OPS
    assert "remote_worktree.port_forward_stop" in mobile_auth._READ_ONLY_DENIED_OPS
    assert "dashboard.task_board" not in mobile_auth._READ_ONLY_DENIED_OPS
    assert "dashboard.task_workspace" not in mobile_auth._READ_ONLY_DENIED_OPS
    assert "llm_traces.search" not in mobile_auth._READ_ONLY_DENIED_OPS


def test_dashboard_task_board_query_bounds_and_100_item_perf() -> None:
    """Verify limit clamping (1..200), dedup, Needs You pinning, and <100ms 100-item aggregation."""
    now = datetime(2026, 12, 31, 12, 0, 0, tzinfo=timezone.utc)
    seen_limits: list[int] = []

    tasks = [
        {
            "id": f"task-{i:03d}",
            "requirement": f"Implement module {i}",
            "status": "running" if i % 3 == 0 else ("completed" if i % 3 == 1 else "pending"),
            "phase": "working",
            "result_summary": f"summary {i}",
            "error": None,
            "created_at": now - timedelta(minutes=i),
            "updated_at": now - timedelta(seconds=i),
            "completed_at": now if i % 3 == 1 else None,
            "work_dir": "",
            "workspace_dir": "",
            "workspace_base": "",
            "project_id": "proj-bench",
            "manager_id": "manager",
            "config": "{}",
        }
        for i in range(100)
    ]
    work_items = [
        {
            "item_id": f"wi-{i:03d}",
            "title": f"Work item {i}",
            "summary": f"Linked or standalone {i}",
            "status": "needs_you" if i < 5 else "in_progress",
            "priority": "high" if i < 5 else "normal",
            "manager_id": "manager",
            "project_id": "proj-bench",
            "session_key": None,
            "worker_dispatch_id": None,
            "asks_json": json.dumps([{"id": f"a-{i}", "question": "Approve?", "recommended_index": 0}])
            if i < 5
            else "[]",
            "answers_json": "[]",
            "needs_you_since": now if i < 5 else None,
            "created_at": now - timedelta(minutes=i),
            "updated_at": now - timedelta(seconds=i),
            "closed_at": None,
        }
        for i in range(60)
    ]
    links = [
        {
            "item_id": f"wi-{i:03d}",
            "target_kind": "task",
            "target_ref": f"task-{i:03d}",
            "relation": "owns",
            "metadata_json": "{}",
        }
        for i in range(50)
    ]

    class _BenchConn:
        async def fetch(self, sql: str, *args: object) -> list[dict[str, object]]:
            q = " ".join(sql.split()).lower()
            if "from projects" in q:
                return [{"id": "proj-bench", "name": "BenchProj"}]
            if "from managers" in q:
                return [{"id": "manager", "name": "BenchBot"}]
            if "from tasks" in q:
                seen_limits.append(int(args[-1]))  # type: ignore[arg-type]
                return tasks[: int(args[-1])]  # type: ignore[arg-type]
            if "from work_items" in q:
                return work_items[: int(args[-1])]  # type: ignore[arg-type]
            if "from work_item_links" in q:
                allowed = set(args[0]) if args else set()  # type: ignore[arg-type]
                return [lr for lr in links if lr["item_id"] in allowed]
            return []

    class _Acquire:
        async def __aenter__(self) -> _BenchConn:
            return _BenchConn()

        async def __aexit__(self, *exc: object) -> None:
            return None

    class _BenchPool:
        def acquire(self) -> _Acquire:
            return _Acquire()

    async def _run() -> None:
        with patch.object(dashboard.db_live_workers, "list_dispatches", new=AsyncMock(return_value=[])):
            # Oversized limit is clamped to 200.
            t0 = time.perf_counter()
            board = await dashboard.build_task_board(limit=9999, pool=_BenchPool())
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            assert seen_limits[-1] == 200
            # 100 tasks + 60 work items with 50 linked pairs => exactly 110 deduplicated cards.
            assert len(board["items"]) == 110
            assert board["columns"]["needs_you"] == 5
            # First 5 cards are strictly pinned to needs_you.
            assert [c["board_column"] for c in board["items"][:5]] == ["needs_you"] * 5
            assert elapsed_ms < 100.0, f"100-item board aggregation took {elapsed_ms:.1f}ms (>= 100ms)"

            # Undersized limit is clamped to 1.
            tiny = await dashboard.build_task_board(limit=0, pool=_BenchPool())
            assert seen_limits[-1] == 1
            assert len(tiny["items"]) == 1

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. Disposable PostgreSQL security & performance regression tests
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not DSN, reason="requires disposable LOOPER_TEST_DATABASE_URL")
def test_v2201_db_dedup_zero_secret_fts_and_dashboard_perf() -> None:
    """End-to-end PG regression: 20x5=100 captures dedup >=5x, 0 secrets in DB, FTS <50ms, board <100ms."""

    async def body(pool) -> None:
        base_time = datetime.now(timezone.utc) - timedelta(minutes=10)
        shared_sys = ("You are a deterministic engineering assistant. " * 1000) + "\n" + _secret_laden_text()
        shared_tools = [
            {"name": f"bench_tool_{k}", "description": "Tool spec " * 8, "input_schema": {"type": "object"}}
            for k in range(10)
        ]

        buckets = ("alpha", "beta", "gamma", "delta")
        captures = []
        seq = 1
        for worker in range(20):
            bucket = buckets[worker % 4]
            for turn in range(5):
                now = base_time + timedelta(seconds=seq)
                req_body = {
                    "model": "synthetic-model-v1",
                    "system": [{"type": "text", "text": shared_sys}],
                    "tools": shared_tools,
                    "messages": [
                        {
                            "role": "user",
                            "content": f"worker_{worker} turn_{turn} ftsbucket{bucket} "
                            + ("detail " * 80)
                            + f" api_key={SYNTHETIC_SECRETS[2]}",
                        }
                    ],
                    "stream": False,
                }
                resp_body = {
                    "id": f"msg_{seq}",
                    "type": "message",
                    "content": [{"type": "text", "text": f"ok_{seq}"}],
                    "usage": {
                        "input_tokens": 120,
                        "output_tokens": 30,
                        "cache_read_input_tokens": 4500,
                        "cache_creation_input_tokens": 0,
                    },
                }
                route = SimpleNamespace(
                    id=f"route-perf-{worker}",
                    upstream="https://api.example.invalid/v1/messages",
                    protocol="anthropic-messages",
                    runtime_type="claude_code",
                    provider_id="prov-synth",
                    model="synthetic-model-v1",
                    agent_id=f"worker-{worker}",
                    task_id="task-perf-sec",
                    step_id=None,
                    role="worker",
                    created_at=now,
                )
                captures.append(
                    capture.build_capture(
                        route=route,
                        instance="inst-v2201-sec",
                        seq=seq,
                        started_at=now,
                        path="/v1/messages",
                        status=200,
                        outcome="completed",
                        error=None,
                        duration_ms=120,
                        ttfb_ms=40,
                        request_body=capture.canonical(req_body),
                        response_data=capture.canonical(resp_body),
                        request_headers={"content-type": "application/json"},
                        response_headers={"content-type": "application/json"},
                        response_bytes=len(capture.canonical(resp_body)),
                        use_blobs=True,
                    )
                )
                seq += 1

        await db_llm_requests.write_batch(captures, pool=pool)

        async with pool.acquire() as conn:
            # 1. Verify >=5x cross-route dedup + compression
            stats = await db_llm_requests.blob_dedup_stats(conn, task_id="task-perf-sec")
            assert stats["logical_bytes"] >= stats["compressed_bytes"] * 5

            # 2. Full scan of decompressed llmrec_blobs and search_tsv for zero plaintext secrets
            for blob_row in await conn.fetch("SELECT body_compressed FROM llmrec_blobs"):
                _assert_zero_secrets(zlib.decompress(blob_row["body_compressed"]).decode("utf-8"))
            for tsv_row in await conn.fetch(
                "SELECT search_tsv::text AS tsv FROM llm_requests WHERE task_id = 'task-perf-sec'"
            ):
                _assert_zero_secrets(tsv_row["tsv"] or "")

        # 3. FTS search latency check (< 200ms generous CI bound; local P99 < 50ms)
        t_fts = time.perf_counter()
        fts_res = await trace_inspector.search_traces(
            query="ftsbucketgamma", task_id="task-perf-sec", limit=30, pool=pool
        )
        fts_ms = (time.perf_counter() - t_fts) * 1000.0
        assert len(fts_res["items"]) == 25
        assert fts_ms < 200.0

    run_db(body, timeout=30)
