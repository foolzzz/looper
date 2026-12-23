"""Unit tests for DshAcpRuntime (dsh --profile acp), Option-A warm pool keys, and JSONL usage readback."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper import ops_config as ops
from looper.agents import serve
from looper.agents.agent_settings import Access, AgentSettings, AgentType, Launch
from looper.agents.library import AgentLibrary
from looper.agents.profile_registry import CatalogModel, LegacyProviderSpec, RuntimeSpec
from looper.agents.runtimes import ADAPTERS, ApiProtocol, AuthKind, ResidentTransport, RuntimeUnsupported
from looper.agents.runtimes import dsh, dsh_acp, dsh_runner, pi_runner
from looper.agents.runtimes.acp_resident import AcpResidentSession
from looper.agents.runtimes.dsh_acp import (
    DshAcpRuntime,
    DshJsonlUsageTracker,
    PERM_FULL,
    PERM_PLATFORM_TOOLS,
    PERM_READ_ONLY,
    READ_ONLY_TOOL_FS_CONFIG,
    acp_mcp_servers,
    build_acp_patch,
    ensure_state_dirs,
    format_model_config_option,
    parse_resident_command,
    prime_startup_warm_pool,
    warm_process_key,
    write_acp_patch,
)
from looper.agents.runtimes.live_session import AcpLiveSession, ResidentFallbackLiveSession, build_live_session
from looper.agents.runtimes.warm_pool import WarmAcpPool, WarmInitializedHandle
from tests.launch_test_support import launch_use_id
from tests.runtime_model_helpers import resolved_profile

TEST_KEY = "test-dsh-acp-key"
MODEL_A = "deepseek-flash[1m]"
MODEL_B = "deepseek-v4-pro[1m]"


def _make_launch(
    role: AgentType = AgentType.MANAGER,
    *,
    model: str = MODEL_A,
    effort: str = "high",
    provider_id: str = "dsh-acct-1",
    base_url: str = "https://gateway.example.invalid/anthropic/v1/",
    access: Access | None = None,
    no_tools: bool = False,
    mcp_config: str | None = None,
) -> Launch:
    provider = LegacyProviderSpec(
        id=provider_id,
        name="DSH Provider",
        auth=AuthKind.API_KEY,
        protocols=frozenset({ApiProtocol.ANTHROPIC_MESSAGES}),
        api_key=TEST_KEY,
        base_url=base_url,
        catalog=(
            CatalogModel(MODEL_A, context_window=1_048_576),
            CatalogModel(MODEL_B, context_window=1_048_576),
        ),
    )
    profile = resolved_profile("prof-dsh", "DSH", RuntimeSpec("rt-dsh", "DSH", "dsh"), provider, model, effort)
    lib = AgentLibrary(mcp_config=mcp_config) if mcp_config else AgentLibrary()
    kwargs: dict[str, object] = {"role": role, "use_id": launch_use_id(role), "library": lib}
    if access is not None:
        kwargs["access"] = access
    if no_tools:
        kwargs["access"] = Access.ADVISOR
    return Launch(AgentSettings(profile=profile), **kwargs)


def _prompt_file(tmp_path: Path, text: str = "LOOPER SYSTEM CONTRACT") -> Path:
    path = tmp_path / ".local" / "prompts" / "contract.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _mcp_file(tmp_path: Path, payload: dict, name: str = "mcp.json") -> Path:
    path = tmp_path / ".local" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


# --- Patch generation ---


def test_build_acp_patch_full_mode_disables_unwanted_and_includes_models() -> None:
    rows = build_acp_patch(
        base_url="https://api.example.invalid/anthropic",
        models=[
            {"id": "deepseek-v4-pro", "maxTokens": 256_000, "contextWindow": 1_048_576},
            {"id": "deepseek-flash", "maxTokens": 256_000, "contextWindow": 1_048_576},
        ],
        permission_mode=PERM_FULL,
    )
    disabled = {row["id"] for row in rows if row.get("disabled") is True}
    for required_off in (
        "hmr",
        "otel",
        "session-telemetry-otel",
        "deepseek-account",
        "agent-instructions",
        "recommended-bundles",
        "tool-cordis",
        "mcp-manager",
        "upstream-skills",
        "cli-account",
        "action-cards",
        "creation-recommendations",
        "plugin-recommendations",
        "cordis-host-runner",
        "remote-access",
        "typert",
    ):
        assert required_off in disabled

    by_id = {row["id"]: row["config"] for row in rows if "config" in row}
    assert by_id["llm-deepseek"]["baseURL"] == "https://api.example.invalid/anthropic"
    assert by_id["llm-deepseek"]["apiKeyEnv"] == "DEEPSEEK_API_KEY"
    # Models are sorted deterministically so the patch hash is stable.
    assert [m["id"] for m in by_id["llm-deepseek"]["models"]] == ["deepseek-flash", "deepseek-v4-pro"]
    assert by_id["sandbox-policy"]["mode"] == "danger-full-access"
    assert by_id["sandbox-policy"]["workspaceRoot"] == {"__jsExpr": "process.cwd()"}
    assert by_id["approval"] == {"policy": "never"}
    assert by_id["session-persistence-jsonl"]["compression"] == "none"
    # Full mode keeps tool-fs and tool-bash enabled.
    assert "tool-fs" not in disabled
    assert "tool-bash" not in disabled
    assert "tool-fs" not in by_id


def test_build_acp_patch_read_only_restricts_fs_and_disables_shell() -> None:
    rows = build_acp_patch(
        base_url="https://api.example.invalid/anthropic",
        models=[{"id": "deepseek-flash", "maxTokens": 32_000}],
        permission_mode=PERM_READ_ONLY,
    )
    disabled = {row["id"] for row in rows if row.get("disabled") is True}
    by_id = {row["id"]: row["config"] for row in rows if "config" in row}
    for shell_id in ("tool-bash", "tool-pwsh", "bash-sandbox", "pwsh-sandbox"):
        assert shell_id in disabled
    assert "tool-fs" not in disabled
    assert "tool-fs-search" not in disabled
    assert by_id["tool-fs"] == READ_ONLY_TOOL_FS_CONFIG
    assert by_id["tool-fs"]["write"] is False
    assert by_id["tool-fs"]["edit"] is False
    assert by_id["tool-fs"]["applyPatch"] is False


def test_build_acp_patch_platform_tools_only_disables_all_builtin_tools() -> None:
    rows = build_acp_patch(
        base_url="https://api.example.invalid/anthropic",
        models=[{"id": "deepseek-flash", "maxTokens": 32_000}],
        permission_mode=PERM_PLATFORM_TOOLS,
    )
    disabled = {row["id"] for row in rows if row.get("disabled") is True}
    for builtin in (
        "tool-fs",
        "tool-fs-search",
        "tool-bash",
        "tool-pwsh",
        "bash-sandbox",
        "pwsh-sandbox",
        "working-directory-context",
    ):
        assert builtin in disabled


def test_write_acp_patch_is_deterministic_content_hashed(tmp_path: Path) -> None:
    local = tmp_path / ".local"
    rows = build_acp_patch(
        base_url="https://api.example.invalid/anthropic",
        models=[{"id": "deepseek-flash", "maxTokens": 32_000}],
        permission_mode=PERM_FULL,
    )
    p1 = write_acp_patch(local, rows)
    p2 = write_acp_patch(local, rows)
    assert p1 == p2
    assert p1.parent == local / "dsh" / "acp" / "patches"
    assert (p1.stat().st_mode & 0o777) == 0o600


# --- WarmProcessKey & compact config_options ---


def test_warm_process_key_excludes_session_fields(tmp_path: Path) -> None:
    adapter = DshAcpRuntime(dsh_bin=Path("/usr/local/bin/dsh"), runtime_root=tmp_path)
    p1 = _prompt_file(tmp_path, "Prompt A")
    p2 = _prompt_file(tmp_path, "Prompt B")
    mcp1 = _mcp_file(
        tmp_path,
        {"mcpServers": {"looper": {"type": "http", "url": "http://127.0.0.1:8767/api/agent/v1/mcp", "headers": {"Authorization": "Bearer tok-1"}}}},
        name="mcp1.json",
    )
    mcp2 = _mcp_file(
        tmp_path,
        {"mcpServers": {"looper": {"type": "http", "url": "http://127.0.0.1:8767/api/agent/v1/mcp", "headers": {"Authorization": "Bearer tok-2"}}}},
        name="mcp2.json",
    )

    launch1 = _make_launch(AgentType.WORKER, model=MODEL_A, effort="low", mcp_config=str(mcp1))
    launch2 = _make_launch(AgentType.MANAGER, model=MODEL_B, effort="max", mcp_config=str(mcp2))

    cmd1 = adapter.resident_command("/usr/local/bin/dsh", cwd=tmp_path / "w1", prompt_file=p1, launch=launch1)
    cmd2 = adapter.resident_command("/usr/local/bin/dsh", cwd=tmp_path / "w2", prompt_file=p2, launch=launch2)

    spec1 = parse_resident_command(cmd1, label="worker-1", cwd=str(tmp_path / "w1"))
    spec2 = parse_resident_command(cmd2, label="manager-1", cwd=str(tmp_path / "w2"))

    # Different cwd, prompt_file, mcp_servers, model, effort -> IDENTICAL Option-A WarmProcessKey!
    assert spec1.warm_key is not None
    assert spec1.warm_key == spec2.warm_key
    assert spec1.warm_key.runtime_name == "dsh"
    assert spec1.warm_key.executable == "/usr/local/bin/dsh"
    assert spec1.warm_key.account_key == "dsh-acct-1"
    assert spec1.warm_key.permission_mode == PERM_FULL
    assert spec1.warm_key.state_dir.endswith("/full/dsh")
    assert spec1.auto_prime_blank is True

    # Different permission_mode -> DIFFERENT WarmProcessKey!
    launch_ro = _make_launch(AgentType.PLANNER, model=MODEL_A, access=Access.READ_ONLY)
    cmd_ro = adapter.resident_command("/usr/local/bin/dsh", cwd=tmp_path / "w1", prompt_file=p1, launch=launch_ro)
    spec_ro = parse_resident_command(cmd_ro, label="planner-1", cwd=str(tmp_path / "w1"))
    assert spec_ro.warm_key != spec1.warm_key
    assert spec_ro.warm_key.permission_mode == PERM_READ_ONLY

    # Compact JSON config_options (no spaces!)
    assert format_model_config_option(MODEL_A) == '["deepseek-official","deepseek-flash"]'
    assert spec1.config_options == (
        ("model", '["deepseek-official","deepseek-flash"]'),
        ("reasoning_effort", "low"),
    )
    assert spec2.config_options == (
        ("model", '["deepseek-official","deepseek-v4-pro"]'),
        ("reasoning_effort", "max"),
    )
    assert spec1.set_model is False


# --- HTTP MCP injection ---


def test_acp_mcp_servers_http_and_stdio_promotion(tmp_path: Path) -> None:
    # 1. Explicit HTTP MCP passes through verbatim.
    http_cfg = _mcp_file(
        tmp_path,
        {
            "mcpServers": {
                "looper": {
                    "type": "http",
                    "url": "http://127.0.0.1:8767/api/agent/v1/mcp",
                    "headers": {"Authorization": "Bearer sec-http"},
                },
                "extra": {
                    "type": "http",
                    "url": "http://127.0.0.1:9000/mcp",
                    "headers": {"X-Test": "1"},
                },
            }
        },
        name="http.json",
    )
    servers, skipped = acp_mcp_servers(http_cfg, {})
    assert skipped == []
    assert servers == [
        {"type": "http", "name": "extra", "url": "http://127.0.0.1:9000/mcp", "headers": [{"name": "X-Test", "value": "1"}]},
        {
            "type": "http",
            "name": "looper",
            "url": "http://127.0.0.1:8767/api/agent/v1/mcp",
            "headers": [{"name": "Authorization", "value": "Bearer sec-http"}],
        },
    ]

    # Read-only omits external non-looper MCP servers.
    ro_servers, ro_skipped = acp_mcp_servers(http_cfg, {}, read_only=True)
    assert [s["name"] for s in ro_servers] == ["looper"]
    assert any("extra" in msg for msg in ro_skipped)

    # 2. Legacy stdio looper entry with LOOPER_AGENT_URL + LOOPER_AGENT_TOKEN auto-promotes to HTTP MCP!
    stdio_cfg = _mcp_file(
        tmp_path,
        {
            "mcpServers": {
                "looper": {
                    "command": "/usr/bin/python3",
                    "args": ["-I", "-m", "looper.cli", "mcp-server"],
                    "env": {
                        "LOOPER_AGENT_URL": "http://127.0.0.1:8767",
                        "LOOPER_AGENT_TOKEN": "tok-promoted",
                    },
                }
            }
        },
        name="stdio.json",
    )
    promoted, _ = acp_mcp_servers(stdio_cfg, {})
    assert promoted == [
        {
            "type": "http",
            "name": "looper",
            "url": "http://127.0.0.1:8767/api/agent/v1/mcp",
            "headers": [{"name": "Authorization", "value": "Bearer tok-promoted"}],
        }
    ]


# --- no_tools delegation ---


def test_no_tools_launch_delegates_to_hardened_headless_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = DshAcpRuntime(dsh_bin=Path("/fake/dsh"), runtime_root=tmp_path)
    no_tools_launch = _make_launch(AgentType.ADVISOR, no_tools=True)

    # Environment strips DEEPSEEK_API_KEY and sets NODE_OPTIONS preload (dsh_key_fd.cjs).
    env = adapter.environment(no_tools_launch)
    assert "DEEPSEEK_API_KEY" not in env
    assert "dsh_key_fd.cjs" in env["NODE_OPTIONS"]

    # launch_args returns headless, not acp.
    assert adapter.launch_args(no_tools_launch) == ["--profile", "headless"]

    # resident_command refuses no_tools.
    with pytest.raises(RuntimeUnsupported, match="require tools"):
        adapter.resident_command("/fake/dsh", cwd=tmp_path, prompt_file=_prompt_file(tmp_path), launch=no_tools_launch)

    # run_command delegates strictly to DshRuntime.run_command (super).
    called: list[str] = []

    def fake_super_run(self, executable, **kwargs):
        called.append(executable)
        return ["env", executable, "--profile", "headless", "--json", "-"]

    monkeypatch.setattr(dsh.DshRuntime, "run_command", fake_super_run)
    cmd = adapter.run_command("/fake/dsh", cwd=tmp_path, prompt_file=_prompt_file(tmp_path), launch=no_tools_launch)
    assert called == ["/fake/dsh"]
    assert "--profile" in cmd and "headless" in cmd


# --- Incremental JSONL turn_usage_hook ---


def test_jsonl_usage_tracker_incremental_and_no_double_counting(tmp_path: Path) -> None:
    dsh_home = tmp_path / "dsh"
    session_id = "sess-abc-123"
    log_dir = dsh_home / "sessions" / "--project-slug--" / session_id
    log_dir.mkdir(parents=True)
    log_file = log_dir / "session.v4.jsonl"

    def _msg(inp: int, out: int, cr: int, cw: int, reas: int) -> str:
        return json.dumps(
            {
                "type": "assistant/message",
                "data": {
                    "usage": {
                        "inputTokens": inp,
                        "outputTokens": out,
                        "cacheReadTokens": cr,
                        "cacheWriteTokens": cw,
                        "reasoningTokens": reas,
                    }
                },
            }
        )

    tracker = DshJsonlUsageTracker(dsh_home)

    # Turn 1 writes two assistant/message steps + non-usage header.
    log_file.write_text(
        json.dumps({"type": "session", "id": session_id})
        + "\n"
        + _msg(100, 40, 200, 50, 10)
        + "\n"
        + _msg(20, 30, 300, 0, 5)
        + "\n",
        encoding="utf-8",
    )
    t1 = asyncio.run(tracker.read_turn_usage(session_id))
    assert t1 == {
        "input_tokens": 120,
        "output_tokens": 70,
        "cache_read_input_tokens": 500,
        "cache_creation_input_tokens": 50,
    }
    assert tracker.last_reasoning_tokens == 15

    # Re-reading without new lines returns {} (zero double-counting).
    assert asyncio.run(tracker.read_turn_usage(session_id)) == {}

    # Turn 2 appends a complete line AND a partial (unflushed) line.
    partial_line = _msg(999, 999, 0, 0, 0)
    split_at = len(partial_line) // 2
    with log_file.open("a", encoding="utf-8") as handle:
        handle.write(_msg(50, 25, 400, 10, 8) + "\n")
        handle.write(partial_line[:split_at])

    t2 = asyncio.run(tracker.read_turn_usage(session_id))
    assert t2 == {
        "input_tokens": 50,
        "output_tokens": 25,
        "cache_read_input_tokens": 400,
        "cache_creation_input_tokens": 10,
    }
    assert tracker.last_reasoning_tokens == 8

    # Finishing the partial line makes it visible on Turn 3 without losing bytes.
    with log_file.open("a", encoding="utf-8") as handle:
        handle.write(partial_line[split_at:] + "\n")
    t3 = asyncio.run(tracker.read_turn_usage(session_id))
    assert t3 == {
        "input_tokens": 999,
        "output_tokens": 999,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
    }
    assert tracker.last_reasoning_tokens == 0


# --- ops_config default + live_session wiring + enable + startup prewarm ---


@pytest.mark.parametrize("choice", ["acp", "runner", "cli", "sdk"])
def test_ops_config_dsh_runtime_choices_and_default(tmp_path: Path, choice: str) -> None:
    default_cfg = ops.OpsConfig(runtime_root=tmp_path, path=tmp_path / ops.FILE)
    assert default_cfg.dsh_runtime == "acp"
    assert '# dsh = "acp"' in ops.render(default_cfg)

    cfg = ops.OpsConfig(runtime_root=tmp_path, path=tmp_path / ops.FILE, dsh_runtime=choice)
    rendered = ops.render(cfg)
    ops.write_private(cfg.path, rendered)
    loaded = ops.load(ops.Flags(runtime_root=tmp_path), require_database=False, environ={}, dotenv=tmp_path / "absent")
    assert loaded.dsh_runtime == choice


def test_build_live_session_routes_dsh_acp_to_acp_live_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = DshAcpRuntime(dsh_bin=Path("/usr/local/bin/dsh"), runtime_root=tmp_path)
    monkeypatch.setitem(ADAPTERS, "dsh", adapter)
    prompt = _prompt_file(tmp_path)
    launch = _make_launch(AgentType.WORKER, model=MODEL_A)
    session = build_live_session(
        launch=launch,
        work_dir=str(tmp_path),
        prompt_file=prompt,
        label="live-worker-dsh",
        signature="sig-1",
    )
    assert isinstance(session, AcpLiveSession)
    assert session.transport_mode == "duplex_chat"
    assert session.runtime_type == "dsh"

    # Explicit DshRunnerRuntime still routes to ResidentFallbackLiveSession.
    fake_dsh = tmp_path / "dsh"
    fake_dsh.touch(mode=0o755)
    runner_adapter = dsh_runner.DshRunnerRuntime(SimpleNamespace(), dsh=fake_dsh.resolve())
    monkeypatch.setitem(ADAPTERS, "dsh", runner_adapter)
    monkeypatch.setattr(dsh_runner.shutil, "which", lambda _: str(fake_dsh))
    mgr_launch = _make_launch(AgentType.MANAGER, model=MODEL_A)
    runner_session = build_live_session(
        launch=mgr_launch,
        work_dir=str(tmp_path),
        prompt_file=prompt,
        label="live-mgr-runner",
        signature="sig-2",
    )
    assert isinstance(runner_session, ResidentFallbackLiveSession)
    assert runner_session.transport_mode == "duplex_chat"


def test_enable_checks_dsh_version_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(ADAPTERS, "dsh", dsh.DshRuntime())
    monkeypatch.setattr(dsh_acp.shutil, "which", lambda _: None)
    assert dsh_acp.enable(tmp_path) is None
    assert isinstance(ADAPTERS["dsh"], DshAcpRuntime)
    assert ADAPTERS["dsh"].unavailable and "not on PATH" in ADAPTERS["dsh"].unavailable

    # Wrong version is rejected with clear opt-out.
    pkg = tmp_path / "pkg"
    (pkg / "bin").mkdir(parents=True)
    (pkg / "package.json").write_text(json.dumps({"name": "@deepseek-ai/dsh", "version": "0.2.2-rc.5"}))
    exe = pkg / "bin" / "dsh"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    monkeypatch.setattr(dsh_acp.shutil, "which", lambda _: str(exe))
    assert dsh_acp.enable(tmp_path) is None
    assert "0.3.0-rc.4" in (ADAPTERS["dsh"].unavailable or "")
    assert "0.2.2-rc.5" in (ADAPTERS["dsh"].unavailable or "")

    # Exact pinned version succeeds.
    (pkg / "package.json").write_text(json.dumps({"name": "@deepseek-ai/dsh", "version": "0.3.0-rc.4"}))
    installed = dsh_acp.enable(tmp_path)
    assert isinstance(installed, DshAcpRuntime)
    assert installed.unavailable is None
    assert installed.resident_transport is ResidentTransport.ACP
    assert isinstance(installed.resident_session("mgr"), AcpResidentSession)


def test_prime_startup_warm_pool_reads_profiles_dynamically(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    exe = tmp_path / "dsh-custom"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    adapter = DshAcpRuntime(dsh_bin=exe, runtime_root=tmp_path)
    monkeypatch.setitem(ADAPTERS, "dsh", adapter)

    scheduled_keys = []
    pool = WarmAcpPool(max_total=4)

    def fake_schedule(key, **kwargs):
        scheduled_keys.append((key, kwargs))
        return asyncio.create_task(asyncio.sleep(0))

    monkeypatch.setattr(dsh_acp, "schedule_initialized_prewarm", fake_schedule)

    profiles = [
        {
            "id": "p-custom-dsh",
            "model": "custom-gw-model-x",
            "effort": "low",
            "runtime": {"type": "dsh", "executable": str(exe)},
            "provider": {
                "id": "custom-provider-99",
                "auth": "api_key",
                "api_key": "sk-secret",
                "base_url": "https://custom-gw.example.invalid/anthropic",
                "protocols": ["anthropic-messages"],
                "catalog": [{"id": "custom-gw-model-x", "context_window": 200_000}],
                "env": {},
            },
        },
        # Non-DSH profile must be ignored.
        {
            "id": "p-other",
            "model": "claude-sonnet",
            "runtime": {"type": "claude-code", "executable": "claude"},
            "provider": {"id": "anth", "auth": "api_key", "api_key": "k", "protocols": ["anthropic-messages"]},
        },
    ]

    async def _run() -> None:
        tasks = await prime_startup_warm_pool(tmp_path, profiles=profiles, pool=pool)
        assert len(tasks) == 1
        await asyncio.gather(*tasks)

    asyncio.run(_run())
    assert len(scheduled_keys) == 1
    key, kwargs = scheduled_keys[0]
    assert key.runtime_name == "dsh"
    assert key.account_key == "custom-provider-99"
    assert key.permission_mode == PERM_FULL
    assert key.executable == str(exe)
    assert kwargs["env"]["DEEPSEEK_API_KEY"] == "sk-secret"


def test_serve_enables_dsh_acp_by_default_without_dsh_runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    monkeypatch.setattr(dsh_acp, "enable", lambda root: calls.append("enable dsh_acp") or DshAcpRuntime(runtime_root=root))
    monkeypatch.setattr(dsh_runner, "enable", lambda root: calls.append("enable dsh_runner"))
    monkeypatch.setattr(pi_runner, "enable", lambda root, executable="pi": calls.append("enable pi"))

    async def fake_owned(**kwargs):
        assert kwargs.get("runner_supervisors", ()) == ()
        raise serve.StartupCheckFailed("stop after enable")

    monkeypatch.setattr(serve, "_run_agent_system_owned", fake_owned)
    config = ops.OpsConfig(runtime_root=tmp_path, path=tmp_path / ops.FILE, pi_runtime="cli")
    assert config.dsh_runtime == "acp"
    with pytest.raises(serve.StartupCheckFailed):
        asyncio.run(serve._run_agent_system(ops=config, runtime_root=tmp_path, work_dir=tmp_path))
    assert calls == ["enable dsh_acp"]


# --- Regression tests for startup DB schema, key matching, single_run, consult, rework, confinement, usage, cleanup ---


def test_prime_startup_warm_pool_reads_real_db_profile_json_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """prime_startup_warm_pool(profiles=None) imports looper.db.profile_registry and parses real PROFILE_JSON rows."""
    from looper.db import profile_registry as db_profiles

    exe = tmp_path / "bin" / "dsh"
    exe.parent.mkdir(parents=True)
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)
    adapter = DshAcpRuntime(dsh_bin=exe, runtime_root=tmp_path)
    monkeypatch.setitem(ADAPTERS, "dsh", adapter)

    real_rows = [
        # Valid DSH PROFILE_JSON row (flat runtime_type + provider_id + endpoint + model dict).
        {
            "id": "prof-real-1",
            "name": "DSH Flash",
            "runtime_id": "rt-dsh",
            "runtime_type": "dsh",
            "runtime_executable": str(exe),
            "provider_id": "prov-deepseek-real",
            "provider": {
                "id": "prov-deepseek-real",
                "name": "DeepSeek",
                "auth": "api_key",
                "enabled": True,
                "env": {"CUSTOM_VAR": "1"},
            },
            "endpoint": {
                "protocol": "anthropic-messages",
                "base_url": "https://api.example.invalid/anthropic",
            },
            "model": {"id": "model-deepseek-flash", "name": "deepseek-flash", "context_window": 1_048_576},
            "effort": "high",
        },
        # Disabled provider must be skipped.
        {
            "id": "prof-disabled",
            "runtime_type": "dsh",
            "runtime_executable": str(exe),
            "provider_id": "prov-disabled",
            "provider": {"id": "prov-disabled", "auth": "api_key", "enabled": False, "env": {}},
            "endpoint": {"protocol": "anthropic-messages", "base_url": "https://disabled.example.invalid"},
            "model": {"name": "deepseek-flash"},
        },
        # Wrong protocol must be skipped.
        {
            "id": "prof-wrong-proto",
            "runtime_type": "dsh",
            "runtime_executable": str(exe),
            "provider_id": "prov-openai",
            "provider": {"id": "prov-openai", "auth": "api_key", "enabled": True, "env": {}},
            "endpoint": {"protocol": "openai-chat", "base_url": "https://openai.example.invalid"},
            "model": {"name": "deepseek-flash"},
        },
    ]

    async def fake_list_profiles():
        return real_rows

    async def fake_get_api_key(provider_id: str) -> str | None:
        return "sk-from-db-key" if provider_id == "prov-deepseek-real" else None

    async def fake_list_models(*, provider_id: str | None = None):
        if provider_id == "prov-deepseek-real":
            return [
                {
                    "id": "model-deepseek-flash",
                    "name": "deepseek-flash",
                    "protocol": "anthropic-messages",
                    "context_window": 1_048_576,
                },
                {
                    "id": "model-deepseek-v4-pro",
                    "name": "deepseek-v4-pro",
                    "protocol": "anthropic-messages",
                    "context_window": 1_048_576,
                },
            ]
        return []

    monkeypatch.setattr(db_profiles, "list_profiles", fake_list_profiles)
    monkeypatch.setattr(db_profiles, "get_api_key", fake_get_api_key)
    monkeypatch.setattr(db_profiles, "list_models", fake_list_models)

    scheduled: list[tuple] = []

    def fake_schedule(key, **kwargs):
        scheduled.append((key, kwargs))
        return asyncio.create_task(asyncio.sleep(0))

    monkeypatch.setattr(dsh_acp, "schedule_initialized_prewarm", fake_schedule)

    async def _run() -> None:
        tasks = await prime_startup_warm_pool(tmp_path, profiles=None, pool=WarmAcpPool(max_total=4))
        assert len(tasks) == 1
        await asyncio.gather(*tasks)

    asyncio.run(_run())
    assert len(scheduled) == 1
    key, kwargs = scheduled[0]
    assert key.runtime_name == "dsh"
    assert key.account_key == "prov-deepseek-real"
    assert key.executable == str(exe.resolve())
    assert kwargs["env"]["DEEPSEEK_API_KEY"] == "sk-from-db-key"
    assert kwargs["env"]["CUSTOM_VAR"] == "1"

    # DB surrogate model.id ("model-deepseek-flash") must NEVER leak into the generated --patch file.
    patch_file = Path(key.base_argv[key.base_argv.index("--patch") + 1])
    patch_text = patch_file.read_text(encoding="utf-8")
    assert "model-deepseek-flash" not in patch_text

    # Primed WarmProcessKey must match the live resident_command() WarmProcessKey identically!
    launch = _make_launch(
        AgentType.MANAGER,
        model=MODEL_A,
        effort="high",
        provider_id="prov-deepseek-real",
        base_url="https://api.example.invalid/anthropic",
    )
    cmd = adapter.resident_command(str(exe), cwd=tmp_path / "w", prompt_file=_prompt_file(tmp_path), launch=launch)
    spec = parse_resident_command(cmd, label="mgr-db", cwd=str(tmp_path / "w"))
    assert key == spec.warm_key


def test_warm_process_key_matches_between_startup_prewarm_and_resident_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Startup prewarm and resident_command produce identical WarmProcessKeys even via symlinked PATH binary."""
    real_bin = tmp_path / "real" / "dsh-bin"
    real_bin.parent.mkdir(parents=True)
    real_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    real_bin.chmod(0o755)
    bin_dir = tmp_path / "pathbin"
    bin_dir.mkdir()
    link = bin_dir / "dsh"
    link.symlink_to(real_bin)
    monkeypatch.setenv("PATH", f"{bin_dir}:{tmp_path}")

    adapter = DshAcpRuntime(dsh_bin=real_bin.resolve(), runtime_root=tmp_path)
    monkeypatch.setitem(ADAPTERS, "dsh", adapter)

    scheduled: list = []

    def fake_schedule(key, **kwargs):
        scheduled.append(key)
        return asyncio.create_task(asyncio.sleep(0))

    monkeypatch.setattr(dsh_acp, "schedule_initialized_prewarm", fake_schedule)

    profiles = [
        {
            "id": "p-match",
            "runtime_type": "dsh",
            "runtime_executable": "dsh",
            "provider_id": "dsh-acct-1",
            "provider": {
                "id": "dsh-acct-1",
                "auth": "api_key",
                "enabled": True,
                "api_key": TEST_KEY,
                "env": {},
            },
            "endpoint": {
                "protocol": "anthropic-messages",
                "base_url": "https://gateway.example.invalid/anthropic/v1/",
            },
            "model": {"name": MODEL_A, "context_window": 1_048_576},
        }
    ]

    async def _run() -> None:
        tasks = await prime_startup_warm_pool(tmp_path, profiles=profiles, pool=WarmAcpPool(max_total=4))
        await asyncio.gather(*tasks)

    asyncio.run(_run())
    assert len(scheduled) == 1

    launch = _make_launch(AgentType.MANAGER, model=MODEL_B, effort="low", provider_id="dsh-acct-1")
    cmd = adapter.resident_command("dsh", cwd=tmp_path / "w", prompt_file=_prompt_file(tmp_path), launch=launch)
    spec = parse_resident_command(cmd, label="mgr", cwd=str(tmp_path / "w"))
    assert spec.warm_key == scheduled[0]
    assert spec.warm_key.executable == str(real_bin.resolve())


def test_single_run_uses_dsh_acp_channel_with_tools_and_headless_without_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """single_run.run_once drives DshAcpChannel when tools are enabled, and headless CLI when no_tools=True."""
    from looper.agents import proc_tree, single_run

    adapter = DshAcpRuntime(dsh_bin=Path("/usr/local/bin/dsh"), runtime_root=tmp_path)
    monkeypatch.setitem(ADAPTERS, "dsh", adapter)

    class _FakeStream:
        def __init__(self, data: bytes = b"") -> None:
            self._data = data
            self._pos = 0

        async def read(self, n: int = -1) -> bytes:
            if self._pos >= len(self._data):
                return b""
            chunk = self._data[self._pos :] if n < 0 else self._data[self._pos : self._pos + n]
            self._pos += len(chunk)
            return chunk

    class _FakeStdin:
        def __init__(self) -> None:
            self.written: list[bytes] = []
            self.closed = False

        def is_closing(self) -> bool:
            return self.closed

        def write(self, data: bytes) -> None:
            self.written.append(data)

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            self.closed = True

    class _FakeProc:
        def __init__(self) -> None:
            self.pid = 424242
            self.returncode: int | None = None
            self.stdin = _FakeStdin()
            self.stdout = _FakeStream()
            self.stderr = _FakeStream()

        async def wait(self) -> int:
            self.returncode = 0
            return 0

    class _FakeRecorder:
        def __init__(self) -> None:
            self.events: list[dict] = []
            self.finished = False

        def track_pid(self, _fn) -> None:
            return None

        cap_stop = None

        async def record(self, event: dict) -> None:
            self.events.append(event)

        async def finish(self, **_kwargs) -> None:
            self.finished = True

    monkeypatch.setattr(proc_tree, "tree_of", lambda _p: {})
    monkeypatch.setattr(proc_tree, "end", AsyncMock())

    # 1. With tools (read-only explorer/consult) -> uses DshAcpChannel via runtime.run_channel.
    channel_calls: list[dict] = []

    class _StubChannel:
        def __init__(self, proc: _FakeProc) -> None:
            self._proc = proc
            self.started_prompt: str | None = None

        async def start(self, prompt: str) -> None:
            self.started_prompt = prompt

        async def events(self):
            yield {"type": "system", "subtype": "init", "session_id": "acp-sid-1"}
            yield {"type": "result", "subtype": "success", "is_error": False, "result": "acp ok", "session_id": "acp-sid-1"}
            self._proc.returncode = 0

        def end_input(self) -> None:
            return None

    fake_proc_tools = _FakeProc()

    async def fake_spawn_tools(*_args, **_kwargs):
        return fake_proc_tools

    def fake_run_channel(process, **kwargs):
        channel_calls.append(kwargs)
        return _StubChannel(process)

    monkeypatch.setattr(proc_tree, "spawn", fake_spawn_tools)
    monkeypatch.setattr(adapter, "run_channel", fake_run_channel)

    launch_ro = _make_launch(AgentType.PLANNER, access=Access.READ_ONLY)
    prompt_file = _prompt_file(tmp_path)
    cmd_ro = adapter.run_command("/usr/local/bin/dsh", cwd=tmp_path, prompt_file=prompt_file, launch=launch_ro)
    rec1 = _FakeRecorder()
    finished1 = asyncio.run(
        single_run.run_once(
            rec1,
            cmd_ro,
            cwd=str(tmp_path),
            prompt="inspect repo",
            launch=launch_ro,
            timeout=10.0,
            what="explorer",
            label="test-explorer",
            prompt_file=prompt_file,
        )
    )
    assert len(channel_calls) == 1
    assert channel_calls[0]["session_dir"] == adapter.kept_session_dir(cmd_ro)
    assert finished1.result and finished1.result["result"] == "acp ok"
    assert finished1.started is True

    # 2. Without tools (no_tools=True) -> stays on headless CLI (channel=None, uses write_turn + parse_process).
    fake_proc_notools = _FakeProc()

    async def fake_spawn_notools(*_args, **_kwargs):
        return fake_proc_notools

    async def fake_parse_process(_proc, **_kwargs):
        yield {"type": "result", "subtype": "success", "is_error": False, "result": "headless ok"}
        fake_proc_notools.returncode = 0

    monkeypatch.setattr(proc_tree, "spawn", fake_spawn_notools)
    monkeypatch.setattr(adapter, "parse_process", fake_parse_process)
    launch_nt = _make_launch(AgentType.ADVISOR, no_tools=True)
    rec2 = _FakeRecorder()
    finished2 = asyncio.run(
        single_run.run_once(
            rec2,
            ["/usr/local/bin/dsh", "--profile", "headless", "--json", "-"],
            cwd=str(tmp_path),
            prompt="judge this",
            launch=launch_nt,
            timeout=10.0,
            what="advisor",
            label="test-advisor",
            prompt_file=prompt_file,
        )
    )
    # run_channel was NOT called a second time.
    assert len(channel_calls) == 1
    assert any(b"judge this" in chunk for chunk in fake_proc_notools.stdin.written)
    assert finished2.result and finished2.result["result"] == "headless ok"


def test_dsh_acp_consult_command_copies_snapshot_and_resumes_via_channel(tmp_path: Path) -> None:
    """consult_command copies source/dsh to fork/dsh, writes consult meta, emits no --resume flag, and channel loads it."""
    adapter = DshAcpRuntime(dsh_bin=Path("/usr/local/bin/dsh"), runtime_root=tmp_path)
    source = tmp_path / ".local" / "dsh" / "sessions" / "worker-1"
    (source / "dsh" / "sessions" / "proj" / "sess-orig-99").mkdir(parents=True)
    (source / "dsh" / "sessions" / "proj" / "sess-orig-99" / "session.v4.jsonl").write_text(
        json.dumps({"type": "session", "id": "sess-orig-99"}) + "\n", encoding="utf-8"
    )
    fork = tmp_path / ".local" / "dsh" / "consults" / "fork-1"
    fork.parent.mkdir(parents=True)

    launch = _make_launch(AgentType.PLANNER, access=Access.CONSULT)
    prompt_file = _prompt_file(tmp_path, "CONSULT CONTRACT")
    cmd = adapter.consult_command(
        "/usr/local/bin/dsh",
        cwd=tmp_path,
        prompt_file=prompt_file,
        launch=launch,
        session_id="sess-orig-99",
        session_dir=source,
        fork_dir=fork,
    )

    # Zero --resume flag on CLI argv, read-only patch generated, snapshot + consult meta persisted.
    assert "--resume" not in cmd
    assert "--profile" in cmd and "acp" in cmd
    assert (fork / "dsh" / "sessions" / "proj" / "sess-orig-99" / "session.v4.jsonl").is_file()
    meta_path = fork / dsh_acp.CONSULT_META_FILE
    assert meta_path.is_file()
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["session_id"] == "sess-orig-99"
    assert adapter.kept_session_dir(cmd) == fork.resolve()

    # Patch referenced by consult_command enforces read-only tools.
    patch_file = Path(cmd[cmd.index("--patch") + 1])
    patch_rows = json.loads(patch_file.read_text(encoding="utf-8"))
    disabled = {row["id"] for row in patch_rows if row.get("disabled") is True}
    assert "tool-bash" in disabled

    # run_channel + start() reads consult metadata off-loop and populates _resume_session_id.
    class _FakeStdin:
        def __init__(self) -> None:
            self.payloads: list[dict] = []

        def is_closing(self) -> bool:
            return False

        def write(self, data: bytes) -> None:
            self.payloads.append(json.loads(data.decode("utf-8")))

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

    fake_proc = SimpleNamespace(stdin=_FakeStdin(), stdout=None, stderr=None)
    ch = adapter.run_channel(fake_proc, launch=launch, cwd=tmp_path, session_dir=fork, prompt_file=prompt_file)
    assert isinstance(ch, dsh_acp.DshAcpChannel)
    assert ch._resume_session_id is None  # not read synchronously in run_channel
    asyncio.run(ch.start("what did you change?"))
    assert ch._resume_session_id == "sess-orig-99"
    assert ch._prompt == [{"type": "text", "text": "what did you change?"}]
    assert fake_proc.stdin.payloads[0]["method"] == "initialize"


def test_worker_rework_resume_uses_channel_resume_without_cli_flag(tmp_path: Path) -> None:
    """Worker rework resume never appends --resume to dsh --profile acp, and passes resume_session_id to DshAcpChannel."""
    from looper.agents.tiers import worker as worker_mod

    adapter = DshAcpRuntime(dsh_bin=Path("/usr/local/bin/dsh"), runtime_root=tmp_path)
    launch = _make_launch(AgentType.WORKER, model=MODEL_A)
    prompt_file = _prompt_file(tmp_path)
    acp_cmd = adapter.run_command("/usr/local/bin/dsh", cwd=tmp_path, prompt_file=prompt_file, launch=launch)

    resumed_cmd = worker_mod._apply_resume_args(acp_cmd, adapter.resume_args("sess-rework-42"), runtime_type="dsh")
    assert resumed_cmd == acp_cmd
    assert "--resume" not in resumed_cmd

    # Headless CLI commands still accept --resume.
    headless_cmd = ["env", "DSH_HOME=/tmp/x", "/usr/local/bin/dsh", "--profile", "headless", "--json", "-"]
    resumed_headless = worker_mod._apply_resume_args(
        headless_cmd, adapter.resume_args("sess-headless-7"), runtime_type="dsh"
    )
    assert resumed_headless[-2:] == ["--resume", "sess-headless-7"]

    # ProcessRun stores resume_session_id and passes it through run_channel -> DshAcpChannel.
    fake_proc = SimpleNamespace(stdin=None, stdout=None, stderr=None)
    ch = adapter.run_channel(
        fake_proc,
        launch=launch,
        cwd=tmp_path,
        session_dir=adapter.kept_session_dir(acp_cmd),
        prompt_file=prompt_file,
        resume_session_id="sess-rework-42",
    )
    assert isinstance(ch, dsh_acp.DshAcpChannel)
    assert ch._resume_session_id == "sess-rework-42"


def test_dsh_acp_paths_satisfy_worker_confinement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """DSH ACP state dir (.local/dsh/acp/...) and --patch pass worker_confinement without ConfinementError."""
    from looper.agents import worker_confinement
    from looper.agents.vault import SandboxDenials

    adapter = DshAcpRuntime(dsh_bin=Path("/usr/local/bin/dsh"), runtime_root=tmp_path)
    monkeypatch.setitem(ADAPTERS, "dsh", adapter)
    work_dir = tmp_path / "worktrees" / "w1"
    work_dir.mkdir(parents=True)
    prompt_file = _prompt_file(tmp_path)
    launch = _make_launch(AgentType.WORKER, model=MODEL_A)
    cmd = adapter.run_command("/usr/local/bin/dsh", cwd=work_dir, prompt_file=prompt_file, launch=launch)

    paths = worker_confinement._runtime_paths(cmd, launch, tmp_path, None)
    assert len(paths) == 1
    assert paths[0].is_relative_to((tmp_path / ".local" / "dsh").resolve())

    host = worker_confinement.Host(
        database_url="postgresql://localhost/test",
        ops_path=tmp_path / "ops.toml",
        http_port=8767,
    )
    req = worker_confinement._request(
        cmd,
        host=host,
        root=tmp_path,
        cwd=work_dir,
        launch=launch,
        env=adapter.environment(launch),
        prompt_file=prompt_file,
        session_dir=None,
        vault_denials=SandboxDenials(),
    )
    patch_file = Path(cmd[cmd.index("--patch") + 1]).resolve()
    assert patch_file in req.extra_read_files


def test_jsonl_usage_tracker_resume_primes_offset_and_skips_history(tmp_path: Path) -> None:
    """Resumed DSH ACP sessions prime JSONL offset to EOF so prior turns are never double-counted."""
    dsh_home = dsh_acp.acp_state_root(tmp_path / ".local", "dsh-acct-1", PERM_FULL) / "dsh"
    session_id = "sess-resumed-1"
    log_dir = dsh_home / "sessions" / "--proj--" / session_id
    log_dir.mkdir(parents=True)
    log_file = log_dir / "session.v4.jsonl"

    def _msg(inp: int, out: int, reas: int = 0) -> str:
        return json.dumps(
            {
                "type": "assistant/message",
                "data": {"usage": {"inputTokens": inp, "outputTokens": out, "reasoningTokens": reas}},
            }
        )

    # Pre-existing turn written before resume.
    log_file.write_text(_msg(500, 200, 40) + "\n", encoding="utf-8")

    # 1. Direct tracker prime_offset skips pre-existing lines.
    tracker = DshJsonlUsageTracker(dsh_home)
    primed_offset = asyncio.run(tracker.prime_offset(session_id))
    assert primed_offset == log_file.stat().st_size
    assert asyncio.run(tracker.read_turn_usage(session_id)) == {}

    # Appending a new turn after resume reports ONLY the new turn (and does not inflate output with reasoning).
    with log_file.open("a", encoding="utf-8") as handle:
        handle.write(_msg(60, 30, 12) + "\n")
    after = asyncio.run(tracker.read_turn_usage(session_id))
    assert after == {
        "input_tokens": 60,
        "output_tokens": 30,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
    }
    assert tracker.last_reasoning_tokens == 12

    # 2. parse_resident_command with --resume primes its tracker before the first resumed turn.
    adapter = DshAcpRuntime(dsh_bin=Path("/usr/local/bin/dsh"), runtime_root=tmp_path)
    launch = _make_launch(AgentType.MANAGER, model=MODEL_A, provider_id="dsh-acct-1")
    cmd = adapter.resident_command("/usr/local/bin/dsh", cwd=tmp_path, prompt_file=_prompt_file(tmp_path), launch=launch)
    resumed_spec = parse_resident_command(cmd + adapter.resume_args(session_id), label="mgr", cwd=str(tmp_path))
    assert resumed_spec.turn_usage_hook is not None
    assert asyncio.run(resumed_spec.turn_usage_hook(session_id)) == {}
    with log_file.open("a", encoding="utf-8") as handle:
        handle.write(_msg(15, 7, 3) + "\n")
    assert asyncio.run(resumed_spec.turn_usage_hook(session_id)) == {
        "input_tokens": 15,
        "output_tokens": 7,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
    }


def test_dsh_acp_channel_and_resident_do_not_double_count_reasoning_tokens(tmp_path: Path) -> None:
    """DSH outputTokens already includes reasoningTokens; neither DshAcpChannel nor AcpResidentSession adds them twice."""
    dsh_home = tmp_path / "dsh"
    session_id = "sess-reas-1"
    log_dir = dsh_home / "sessions" / "--proj--" / session_id
    log_dir.mkdir(parents=True)
    (log_dir / "session.v4.jsonl").write_text(
        json.dumps(
            {
                "type": "assistant/message",
                "data": {
                    "usage": {
                        "inputTokens": 100,
                        "outputTokens": 70,
                        "cacheReadTokens": 20,
                        "cacheWriteTokens": 5,
                        "reasoningTokens": 20,
                    }
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    ch = dsh_acp.DshAcpChannel(
        SimpleNamespace(stdin=None, stdout=None, stderr=None),
        cwd=str(tmp_path),
        prompt_file=None,
        model=MODEL_A,
        api_model="deepseek-flash",
        effort="high",
        dsh_home=dsh_home,
    )
    ch._session = session_id
    ev = asyncio.run(ch._build_result(stop_reason="end_turn"))
    assert ev["usage"] == {
        "input_tokens": 100,
        "output_tokens": 70,
        "cache_read_input_tokens": 20,
        "cache_creation_input_tokens": 5,
    }
    assert ev["modelUsage"][MODEL_A]["outputTokens"] == 70

    # Verify AcpResidentSession's hook normalization + _apply_raw_usage produces exact same 70 output tokens.
    from looper.agents.runtimes import acp_resident

    tracker = DshJsonlUsageTracker(dsh_home)
    raw = asyncio.run(tracker.read_turn_usage(session_id))
    normalized = acp_resident._normalize_hook_usage(raw)
    assert "thoughtTokens" not in normalized
    resident_event: dict = {"type": "result"}
    acp_resident._apply_raw_usage(resident_event, normalized, model_key=MODEL_A)
    assert resident_event["usage"]["output_tokens"] == 70
    assert resident_event["modelUsage"][MODEL_A]["outputTokens"] == 70


def test_jsonl_usage_tracker_none_session_id_and_disappeared_file_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """None session_id never scans shared sessions dir, and stat OSError on disappeared files never raises."""
    dsh_home = tmp_path / "dsh"
    other = dsh_home / "sessions" / "--proj--" / "other-session"
    other.mkdir(parents=True)
    other_file = other / "session.v4.jsonl"
    other_file.write_text(
        json.dumps({"type": "assistant/message", "data": {"usage": {"inputTokens": 999, "outputTokens": 999}}}) + "\n",
        encoding="utf-8",
    )
    tracker = DshJsonlUsageTracker(dsh_home)
    assert tracker._find_session_jsonl(None) is None
    assert tracker._find_session_jsonl("") is None
    assert asyncio.run(tracker.read_turn_usage(None)) == {}

    # Simulate stat() raising OSError on a disappeared candidate during sorting.
    missing = tmp_path / "vanished.jsonl"
    assert DshJsonlUsageTracker._sort_key(missing) == (-1, "vanished.jsonl")


def test_serve_cleanup_cancels_warm_tasks_before_pool_close_and_guards_runner_warm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """serve.py cancels warm tasks before closing default_warm_pool, and runner warm failures are logged safely."""
    import inspect

    src = inspect.getsource(serve._run_agent_system_watched)
    # In clean_up_failed_start(), cancel_tasks must appear before default_warm_pool().close_all().
    cleanup_start = src.index("async def clean_up_failed_start")
    cleanup_end = src.index("if lease is not None:", cleanup_start)
    cleanup_block = src[cleanup_start:cleanup_end]
    cancel_pos = cleanup_block.index("cancel_tasks([manifest_prewarm, runtime_warm, dsh_warm, grok_warm, *lazy_starters])")
    close_pos = cleanup_block.index("default_warm_pool().close_all()")
    assert cancel_pos < close_pos

    # Runner warm path wraps dsh_sup.warm("dsh") with exception handling (no unretrieved task exception).
    assert "_warm_dsh_runner" in src
    assert "DSH runner startup prewarm failed" in src


def test_dsh_acp_run_channel_performs_zero_sync_disk_io(tmp_path: Path) -> None:
    """DshAcpRuntime.run_channel defers reading mcp_config and prompt_file to async DshAcpChannel.start()."""
    adapter = DshAcpRuntime(dsh_bin=Path("/usr/local/bin/dsh"), runtime_root=tmp_path)
    mcp_path = tmp_path / ".local" / "delayed-mcp.json"
    prompt_path = tmp_path / ".local" / "prompts" / "delayed.md"
    launch = _make_launch(AgentType.WORKER, mcp_config=str(mcp_path))

    class _FakeStdin:
        def __init__(self) -> None:
            self.payloads: list[dict] = []

        def is_closing(self) -> bool:
            return False

        def write(self, data: bytes) -> None:
            self.payloads.append(json.loads(data.decode("utf-8")))

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

    fake_proc = SimpleNamespace(stdin=_FakeStdin(), stdout=None, stderr=None)
    # Neither mcp_path nor prompt_path exists yet; run_channel must not touch disk synchronously!
    ch = adapter.run_channel(fake_proc, launch=launch, cwd=tmp_path, prompt_file=prompt_path)
    assert isinstance(ch, dsh_acp.DshAcpChannel)

    # Now create both files and start asynchronously -> resolves both off-loop.
    mcp_path.parent.mkdir(parents=True, exist_ok=True)
    mcp_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "looper": {
                        "type": "http",
                        "url": "http://127.0.0.1:8767/api/agent/v1/mcp",
                        "headers": {"Authorization": "Bearer delayed-tok"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    prompt_path.parent.mkdir(parents=True, exist_ok=True)
    prompt_path.write_text("DELAYED CONTRACT", encoding="utf-8")
    asyncio.run(ch.start("run task"))
    assert ch._startup_error is None
    assert ch._mcp_servers and ch._mcp_servers[0]["name"] == "looper"
    assert "DELAYED CONTRACT" in ch._prompt[0]["text"]


def test_acp_mcp_servers_resolves_relative_stdio_command_via_path(tmp_path: Path) -> None:
    """Non-absolute stdio MCP command is resolved to an absolute path via PATH for dsh-acp compatibility."""
    bin_dir = tmp_path / "mcpbin"
    bin_dir.mkdir()
    script = bin_dir / "custom-mcp-srv"
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    script.chmod(0o755)
    cfg = _mcp_file(
        tmp_path,
        {"mcpServers": {"custom": {"command": "custom-mcp-srv", "args": ["--stdio"], "env": {}}}},
        name="stdio-rel.json",
    )
    servers, skipped = acp_mcp_servers(cfg, {"PATH": str(bin_dir)})
    assert skipped == []
    assert len(servers) == 1
    assert servers[0]["command"] == str(script)


@pytest.mark.parametrize(
    ("catalog_model", "expected_wire"),
    [
        ("deepseek-v4.1-flash", "deepseek-flash"),
        ("deepseek-v4.1-flash[1m]", "deepseek-flash"),
        ("deepseek-v4-flash", "deepseek-flash"),
        ("deepseek-v4-flash[1m]", "deepseek-flash"),
        ("deepseek-v4.1-pro", "deepseek-v4-pro"),
        ("deepseek-v4.1-pro[1m]", "deepseek-v4-pro"),
    ],
)
def test_deepseek_v4_catalog_aliases_normalize_to_dsh_wire_ids(catalog_model: str, expected_wire: str) -> None:
    assert dsh.DshRuntime().api_model(catalog_model) == expected_wire
    assert DshAcpRuntime(dsh_bin=Path("/usr/local/bin/dsh")).api_model(catalog_model) == expected_wire
    assert format_model_config_option(catalog_model) == f'["deepseek-official","{expected_wire}"]'
    normalized = dsh_acp._normalize_catalog_models([{"name": catalog_model, "context_window": 1_048_576}])
    assert [m["id"] for m in normalized] == [expected_wire]
    assert dsh_acp._uses_builtin_catalog(normalized) is True


def test_dsh_acp_openai_chat_patch_resident_command_and_warm_pool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.agents import runtimes

    exe = tmp_path / "dsh"
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)
    prompt = tmp_path / ".local" / "prompts" / "sys.md"
    prompt.parent.mkdir(parents=True, exist_ok=True)
    prompt.write_text("System contract", encoding="utf-8")

    # 1. Patch switches to llm-pi-ai (openai-completions) and disables llm-deepseek.
    rows = build_acp_patch(
        base_url="http://127.0.0.1:18322/v1",
        models=[{"id": "deepseek-v4.1-flash-1214", "contextWindow": 1_048_576, "maxTokens": 256_000}],
        protocol=ApiProtocol.OPENAI_CHAT,
    )
    disabled = {row["id"] for row in rows if row.get("disabled") is True}
    assert "llm-deepseek" in disabled
    assert "llm-pi-ai" not in disabled
    by_id = {row["id"]: row["config"] for row in rows if "config" in row}
    assert by_id["agent-default-model"]["provider"] == dsh_acp.OPENAI_PROVIDER_ROUTE
    assert by_id["agent-default-model"]["model"] == "deepseek-v4.1-flash-1214"
    assert by_id["acp"] == {"provider": dsh_acp.OPENAI_PROVIDER_ROUTE, "model": "deepseek-v4.1-flash-1214"}
    pi_route = by_id["llm-pi-ai"]["providers"][dsh_acp.OPENAI_PROVIDER_ROUTE]
    assert pi_route["api"] == "openai-completions"
    assert pi_route["baseURL"] == "http://127.0.0.1:18322/v1"
    assert pi_route["apiKeyEnv"] == dsh.KEY_ENV
    assert pi_route["models"][0]["id"] == "deepseek-v4.1-flash-1214"

    # 2. resident_command + parse_resident_command preserve --provider-route looper-openai.
    provider = LegacyProviderSpec(
        id="prov-ark",
        name="ark-agent-plan",
        auth=AuthKind.API_KEY,
        protocols=frozenset({ApiProtocol.OPENAI_CHAT}),
        base_url="http://127.0.0.1:18322/v1",
        catalog=(CatalogModel("deepseek-v4.1-flash-1214", context_window=1_048_576),),
        api_key="sk-ark-test",
    )
    runtime_spec = RuntimeSpec("rt-dsh", "DSH", "dsh", str(exe), DshAcpRuntime().capabilities)
    profile = resolved_profile("agent-ark", "dsh/deepseek-ark", runtime_spec, provider, "deepseek-v4.1-flash-1214")
    adapter = DshAcpRuntime(dsh_bin=exe, runtime_root=tmp_path)
    monkeypatch.setitem(runtimes.ADAPTERS, "dsh", adapter)
    launch = Launch(AgentSettings(profile=profile), role=AgentType.WORKER, use_id="worker")
    cmd = adapter.resident_command(str(exe), cwd=tmp_path, prompt_file=prompt, launch=launch)
    assert "--provider-route" in cmd and cmd[cmd.index("--provider-route") + 1] == "looper-openai"
    spec = parse_resident_command(cmd, label="worker", cwd=str(tmp_path))
    assert ("model", '["looper-openai","deepseek-v4.1-flash-1214"]') in spec.config_options
    assert ("reasoning_effort", "high") in spec.config_options

    # 3. prime_startup_warm_pool warms openai-chat DSH profiles with distinct account_key.
    scheduled_keys: list[tuple[WarmProcessKey, dict[str, Any]]] = []
    monkeypatch.setattr(
        dsh_acp,
        "schedule_initialized_prewarm",
        lambda key, **kwargs: scheduled_keys.append((key, kwargs)) or asyncio.create_task(asyncio.sleep(0)),
    )
    profiles = [
        {
            "id": "p-ark-dsh",
            "model": {"name": "deepseek-v4.1-flash-1214", "context_window": 1_048_576},
            "runtime_type": "dsh",
            "runtime_executable": str(exe),
            "provider_id": "prov-ark",
            "endpoint": {"protocol": "openai-chat", "base_url": "http://127.0.0.1:18322/v1"},
            "provider": {"id": "prov-ark", "auth": "api_key", "api_key": "sk-ark-test", "enabled": True, "env": {}},
        }
    ]
    asyncio.run(prime_startup_warm_pool(tmp_path, profiles=profiles, pool=WarmAcpPool(max_total=4)))
    assert len(scheduled_keys) == 1
    assert scheduled_keys[0][0].account_key == "prov-ark:openai-chat"


def _make_single_model_launch(
    role: AgentType,
    *,
    model: str,
    context_window: int | None = 262_144,
    effort: str = "high",
    provider_id: str = "prov-custom-gw",
    base_url: str = "https://gateway.example.invalid/anthropic/v1/",
    access: Access | None = None,
) -> Launch:
    """Build a Launch mirroring ResolvedProfile.binding_provider() (1-model catalog)."""
    provider = LegacyProviderSpec(
        id=provider_id,
        name="Custom Gateway",
        auth=AuthKind.API_KEY,
        protocols=frozenset({ApiProtocol.ANTHROPIC_MESSAGES}),
        api_key=TEST_KEY,
        base_url=base_url,
        catalog=(CatalogModel(model, context_window=context_window),),
    )
    profile = resolved_profile("prof-custom", "Custom", RuntimeSpec("rt-dsh", "DSH", "dsh"), provider, model, effort)
    kwargs: dict[str, object] = {"role": role, "use_id": launch_use_id(role), "library": AgentLibrary()}
    if access is not None:
        kwargs["access"] = access
    return Launch(AgentSettings(profile=profile), **kwargs)


def test_live_worker_and_non_main_manager_match_startup_warm_pool_key_with_single_model_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live Workers and non-main Manager sessions share startup warm keys despite nested prompt paths and 1-model launches."""
    exe = tmp_path / "bin" / "dsh"
    exe.parent.mkdir(parents=True)
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)

    adapter = DshAcpRuntime(dsh_bin=exe, runtime_root=tmp_path)
    monkeypatch.setitem(ADAPTERS, "dsh", adapter)

    # Provider has 3 non-builtin models across separate profiles (no provider.catalog key on individual rows).
    profiles = [
        {
            "id": f"prof-{idx}",
            "runtime_type": "dsh",
            "runtime_executable": str(exe),
            "provider_id": "prov-custom-gw",
            "provider": {
                "id": "prov-custom-gw",
                "auth": "api_key",
                "enabled": True,
                "api_key": TEST_KEY,
                "env": {},
            },
            "endpoint": {
                "protocol": "anthropic-messages",
                "base_url": "https://gateway.example.invalid/anthropic/v1/",
            },
            "model": {"name": model_name, "context_window": 262_144},
        }
        for idx, model_name in enumerate(("custom-model-a", "custom-model-b", "custom-model-c"), start=1)
    ]

    pool = WarmAcpPool(max_total=4, clock=lambda: 100.0)
    primed_keys: list = []

    async def fake_spawn(key, **kwargs):
        primed_keys.append(key)
        writer = SimpleNamespace(is_closing=lambda: False)
        reader = SimpleNamespace(at_eof=lambda: False)
        proc = SimpleNamespace(returncode=None, stdin=writer, stdout=reader)
        return WarmInitializedHandle(
            key=key,
            process=proc,  # type: ignore[arg-type]
            reader=reader,  # type: ignore[arg-type]
            writer=writer,  # type: ignore[arg-type]
            capabilities={},
            created_at=100.0,
        )

    monkeypatch.setattr("looper.agents.runtimes.warm_pool.spawn_initialized_handle", fake_spawn)

    async def _run() -> None:
        tasks = await prime_startup_warm_pool(tmp_path, profiles=profiles, pool=pool)
        assert len(tasks) == 1
        await asyncio.gather(*tasks)

        assert len(primed_keys) == 1
        startup_key = primed_keys[0]
        shared_acp_root = (tmp_path / ".local" / "dsh" / "acp").resolve()

        # 1. Live Worker with nested prompt path and 1-model launch catalog ("custom-model-b").
        lw_prompt = tmp_path / ".local" / "live-workers" / "task-123" / "prompts" / "worker.md"
        lw_prompt.parent.mkdir(parents=True)
        lw_prompt.write_text("LIVE WORKER CONTRACT", encoding="utf-8")
        lw_launch = _make_single_model_launch(AgentType.WORKER, model="custom-model-b", context_window=262_144)
        lw_cmd = adapter.resident_command(str(exe), cwd=tmp_path / "wt-1", prompt_file=lw_prompt, launch=lw_launch)
        lw_spec = parse_resident_command(lw_cmd, label="lw-task-123", cwd=str(tmp_path / "wt-1"))

        assert lw_spec.warm_key == startup_key
        lw_patch = Path(lw_cmd[lw_cmd.index("--patch") + 1]).resolve()
        lw_state = Path(lw_cmd[lw_cmd.index("--state-dir") + 1]).resolve()
        lw_prepared_prompt = Path(lw_cmd[lw_cmd.index("--prompt-file") + 1]).resolve()
        assert lw_patch.is_relative_to(shared_acp_root)
        assert lw_state.is_relative_to(shared_acp_root)
        assert not lw_patch.is_relative_to((tmp_path / ".local" / "live-workers").resolve())
        assert not lw_state.is_relative_to((tmp_path / ".local" / "live-workers").resolve())
        assert lw_prepared_prompt.is_file()
        assert "LIVE WORKER CONTRACT" in lw_prepared_prompt.read_text(encoding="utf-8")

        # Adopting the startup-primed process from WarmAcpPool succeeds!
        adopted = await pool.adopt_initialized(lw_spec.warm_key)
        assert adopted is not None
        assert pool.hits == 1

        # 2. Non-main Manager session with nested prompt path and 1-model launch catalog ("custom-model-c").
        nm_prompt = tmp_path / ".local" / "manager-sessions" / "abc123" / ".local" / "prompts" / "manager.md"
        nm_prompt.parent.mkdir(parents=True)
        nm_prompt.write_text("NON-MAIN MANAGER CONTRACT", encoding="utf-8")
        nm_launch = _make_single_model_launch(AgentType.MANAGER, model="custom-model-c", context_window=262_144)
        nm_cmd = adapter.resident_command(str(exe), cwd=tmp_path / "wt-2", prompt_file=nm_prompt, launch=nm_launch)
        nm_spec = parse_resident_command(nm_cmd, label="mgr-group", cwd=str(tmp_path / "wt-2"))

        assert nm_spec.warm_key == startup_key
        nm_patch = Path(nm_cmd[nm_cmd.index("--patch") + 1]).resolve()
        nm_state = Path(nm_cmd[nm_cmd.index("--state-dir") + 1]).resolve()
        nm_prepared_prompt = Path(nm_cmd[nm_cmd.index("--prompt-file") + 1]).resolve()
        assert nm_patch.is_relative_to(shared_acp_root)
        assert nm_state.is_relative_to(shared_acp_root)
        assert not nm_patch.is_relative_to((tmp_path / ".local" / "manager-sessions").resolve())
        assert not nm_state.is_relative_to((tmp_path / ".local" / "manager-sessions").resolve())
        assert nm_prepared_prompt.is_file()
        assert "NON-MAIN MANAGER CONTRACT" in nm_prepared_prompt.read_text(encoding="utf-8")

    asyncio.run(_run())


def test_dsh_acp_standalone_without_runtime_root_falls_back_to_prompt_parent(tmp_path: Path) -> None:
    """When runtime_root is omitted, DshAcpRuntime derives local dir from prompt_file.parent.parent."""
    adapter = DshAcpRuntime(dsh_bin=Path("/usr/local/bin/dsh"), runtime_root=None)
    nested_prompt = tmp_path / "standalone" / "prompts" / "worker.md"
    nested_prompt.parent.mkdir(parents=True)
    nested_prompt.write_text("STANDALONE CONTRACT", encoding="utf-8")

    launch = _make_single_model_launch(AgentType.WORKER, model="custom-model-a", context_window=262_144)
    cmd = adapter.resident_command("/usr/local/bin/dsh", cwd=tmp_path, prompt_file=nested_prompt, launch=launch)
    patch_path = Path(cmd[cmd.index("--patch") + 1]).resolve()
    state_dir = Path(cmd[cmd.index("--state-dir") + 1]).resolve()
    expected_root = (tmp_path / "standalone" / "dsh" / "acp").resolve()
    assert patch_path.is_relative_to(expected_root)
    assert state_dir.is_relative_to(expected_root)


def test_dsh_acp_launch_handles_new_model_and_updated_context_window(tmp_path: Path) -> None:
    """Remembered provider catalog lets new models launch and lets an updated launch context_window win."""
    adapter = DshAcpRuntime(dsh_bin=Path("/usr/local/bin/dsh"), runtime_root=tmp_path)
    adapter.remember_provider_catalog(
        "prov-custom-gw",
        [
            {"name": "custom-model-a", "context_window": 262_144},
            {"name": "custom-model-b", "context_window": 262_144},
        ],
    )
    prompt = _prompt_file(tmp_path)

    # 1. Brand-new model not in startup cache still builds a valid patch including both cached + new models.
    new_launch = _make_single_model_launch(AgentType.WORKER, model="custom-model-new", context_window=131_072)
    cmd_new = adapter.resident_command("/usr/local/bin/dsh", cwd=tmp_path, prompt_file=prompt, launch=new_launch)
    patch_new = json.loads(Path(cmd_new[cmd_new.index("--patch") + 1]).read_text(encoding="utf-8"))
    models_new = {
        m["id"]: m
        for row in patch_new
        if row.get("id") == "llm-deepseek"
        for m in row["config"]["models"]
    }
    assert set(models_new) == {"custom-model-a", "custom-model-b", "custom-model-new"}
    assert models_new["custom-model-new"]["contextWindow"] == 131_072

    # 2. Updated (smaller) context_window on an already-cached model overrides the stale cached window.
    shrunk_launch = _make_single_model_launch(AgentType.WORKER, model="custom-model-a", context_window=131_072)
    cmd_shrunk = adapter.resident_command("/usr/local/bin/dsh", cwd=tmp_path, prompt_file=prompt, launch=shrunk_launch)
    patch_shrunk = json.loads(Path(cmd_shrunk[cmd_shrunk.index("--patch") + 1]).read_text(encoding="utf-8"))
    models_shrunk = {
        m["id"]: m
        for row in patch_shrunk
        if row.get("id") == "llm-deepseek"
        for m in row["config"]["models"]
    }
    assert models_shrunk["custom-model-a"]["contextWindow"] == 131_072
    assert models_shrunk["custom-model-b"]["contextWindow"] == 262_144


def test_dsh_acp_run_command_creates_nested_session_dir_parents(tmp_path: Path) -> None:
    """One-shot DSH ACP run_command creates missing run-sessions/<task>/<worker> parents with 0700 perms."""
    adapter = DshAcpRuntime(dsh_bin=Path("/usr/local/bin/dsh"), runtime_root=tmp_path)
    prompt = _prompt_file(tmp_path)
    launch = _make_single_model_launch(AgentType.WORKER, model="custom-model-a", context_window=262_144)

    nested_session_dir = tmp_path / ".local" / "dsh" / "run-sessions" / "task-008d12c18f28" / "worker-ff5bae8c0b3a"
    assert not nested_session_dir.parent.exists()

    cmd = adapter.run_command(
        "/usr/local/bin/dsh",
        cwd=tmp_path,
        prompt_file=prompt,
        launch=launch,
        session_dir=nested_session_dir,
    )
    assert nested_session_dir.is_dir()
    assert (nested_session_dir / "dsh").is_dir()
    assert (nested_session_dir.stat().st_mode & 0o777) == 0o700
    assert (nested_session_dir.parent.stat().st_mode & 0o777) == 0o700
    assert f"DSH_HOME={nested_session_dir / 'dsh'}" in cmd

    # ensure_state_dirs with boundary=None / boundary==state_root preserves existing outer ancestor permissions.
    outer = tmp_path / "outer-ancestor"
    outer.mkdir()
    outer.chmod(0o755)
    isolated = outer / "task-x" / "worker-y"
    ensure_state_dirs(isolated, boundary=isolated)
    assert (isolated / "dsh").is_dir()
    assert (isolated.stat().st_mode & 0o777) == 0o700
    assert (outer.stat().st_mode & 0o777) == 0o755


def test_dsh_acp_run_command_rejects_symlink_or_traversal_session_dir(tmp_path: Path) -> None:
    """run_command fails closed if session_dir has a symlink parent or parent traversal."""
    adapter = DshAcpRuntime(dsh_bin=Path("/usr/local/bin/dsh"), runtime_root=tmp_path)
    prompt = _prompt_file(tmp_path)
    launch = _make_single_model_launch(AgentType.WORKER, model="custom-model-a", context_window=262_144)

    target = tmp_path / "real-target"
    target.mkdir()
    link = tmp_path / "linked-parent"
    link.symlink_to(target)

    with pytest.raises(RuntimeUnsupported):
        adapter.run_command(
            "/usr/local/bin/dsh",
            cwd=tmp_path,
            prompt_file=prompt,
            launch=launch,
            session_dir=link / "worker-1",
        )

    with pytest.raises(RuntimeUnsupported):
        adapter.run_command(
            "/usr/local/bin/dsh",
            cwd=tmp_path,
            prompt_file=prompt,
            launch=launch,
            session_dir=tmp_path / "run-sessions" / ".." / "escape",
        )


def test_dsh_acp_allows_unresolved_symlinked_ancestor_above_runtime_root(tmp_path: Path) -> None:
    """Symlinked ancestors above runtime_root (such as macOS /var -> /private/var) never fail prepare/run_command."""
    real_base = tmp_path / "real-base"
    real_base.mkdir()
    symlink_base = tmp_path / "var-link"
    symlink_base.symlink_to(real_base)
    unresolved_root = symlink_base / "runtime"
    unresolved_root.mkdir()

    adapter = DshAcpRuntime(dsh_bin=Path("/usr/local/bin/dsh"), runtime_root=unresolved_root)
    prompt = _prompt_file(unresolved_root)
    launch = _make_single_model_launch(AgentType.WORKER, model="custom-model-a", context_window=262_144)

    # 1. Resident command + parse_resident_command.prepare() succeeds with unresolved symlinked runtime_root.
    res_cmd = adapter.resident_command("/usr/local/bin/dsh", cwd=unresolved_root, prompt_file=prompt, launch=launch)
    spec = parse_resident_command(res_cmd, label="worker-symlink", cwd=str(unresolved_root))
    assert spec.prepare is not None
    spec.prepare()

    # 2. One-shot run_command with nested session_dir under runtime_root/.local succeeds.
    nested = unresolved_root / ".local" / "dsh" / "run-sessions" / "task-sym" / "worker-sym"
    run_cmd = adapter.run_command(
        "/usr/local/bin/dsh",
        cwd=unresolved_root,
        prompt_file=prompt,
        launch=launch,
        session_dir=nested,
    )
    assert (nested / "dsh").is_dir()
    assert f"DSH_HOME={nested / 'dsh'}" in run_cmd


def test_ensure_state_dirs_rejects_unrelated_or_traversal_boundary(tmp_path: Path) -> None:
    """ensure_state_dirs fails fast with RuntimeUnsupported instead of recursing infinitely on invalid boundaries."""
    target = tmp_path / "target" / "sub"
    other = tmp_path / "other"

    with pytest.raises(RuntimeUnsupported):
        ensure_state_dirs(target, boundary=other)

    with pytest.raises(RuntimeUnsupported):
        ensure_state_dirs(other / "child", boundary=tmp_path / "x" / ".." / "other")


def test_dsh_acp_one_shot_session_dir_passes_process_confinement_prepare_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One-shot DSH ACP worker with nested run-sessions/<task>/<worker> passes full process_confinement.prepare_launch."""
    from looper.agents import process_confinement, worker_confinement
    from looper.agents.vault import SandboxDenials

    adapter = DshAcpRuntime(dsh_bin=Path("/usr/local/bin/dsh"), runtime_root=tmp_path)
    monkeypatch.setitem(ADAPTERS, "dsh", adapter)
    work_dir = tmp_path / "worktrees" / "w-oneshot"
    work_dir.mkdir(parents=True)
    prompt_file = _prompt_file(tmp_path)
    launch = _make_single_model_launch(AgentType.WORKER, model="custom-model-a", context_window=262_144)
    session_dir = tmp_path / ".local" / "dsh" / "run-sessions" / "task-008d12c18f28" / "worker-ff5bae8c0b3a"

    cmd = adapter.run_command(
        "/usr/local/bin/dsh",
        cwd=work_dir,
        prompt_file=prompt_file,
        launch=launch,
        session_dir=session_dir,
    )
    host = worker_confinement.Host(
        database_url="postgresql://localhost/test",
        ops_path=tmp_path / "ops.toml",
        http_port=8767,
    )
    req = worker_confinement._request(
        cmd,
        host=host,
        root=tmp_path,
        cwd=work_dir,
        launch=launch,
        env={},
        prompt_file=prompt_file,
        session_dir=session_dir,
        vault_denials=SandboxDenials(),
    )
    # Full prepare_launch must accept per-run .local/dsh/run-sessions/... home and .local/dsh/acp/patches/<digest>.json.
    patch_file = next(p for p in req.extra_read_files if p.parent == (tmp_path / ".local" / "dsh" / "acp" / "patches").resolve())
    assert process_confinement._named_grant_problem(str(session_dir), str(tmp_path), "runtime_home") is None
    assert process_confinement._named_grant_problem(str(patch_file), str(tmp_path), "launch_file") is None
    # Shared warm-pool ACP state dir must remain denied as a confined per-run runtime_home.
    shared_state = tmp_path / ".local" / "dsh" / "acp" / "state" / "deadbeef" / "full"
    assert process_confinement._named_grant_problem(str(shared_state), str(tmp_path), "runtime_home") is not None
    profile = process_confinement.seatbelt_profile(req)
    assert str(session_dir.resolve()) in profile
    assert str(patch_file.resolve()) in profile


@pytest.mark.parametrize("protocol", (ApiProtocol.ANTHROPIC_MESSAGES, ApiProtocol.OPENAI_CHAT))
def test_dsh_acp_run_command_creates_nested_missing_session_dir(
    tmp_path: Path, protocol: ApiProtocol,
) -> None:
    """One-shot DSH ACP run_command creates missing parent directories for a kept session_dir."""
    root = tmp_path.resolve()
    exe = root / "dsh"
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)
    prompt = root / ".local" / "prompts" / "worker.md"
    prompt.parent.mkdir(parents=True, exist_ok=True)
    prompt.write_text("Worker instructions", encoding="utf-8")

    provider = LegacyProviderSpec(
        id="prov-gw",
        name="Gateway",
        auth=AuthKind.API_KEY,
        protocols=frozenset({protocol}),
        api_key=TEST_KEY,
        base_url="https://gateway.example.invalid/v1",
        catalog=(CatalogModel("deepseek-v4.1-flash-1214", context_window=1_048_576),),
    )
    profile = resolved_profile(
        "prof-gw",
        "Gateway",
        RuntimeSpec("rt-dsh", "DSH", "dsh", str(exe), DshAcpRuntime().capabilities),
        provider,
        "deepseek-v4.1-flash-1214",
        "high",
    )
    launch = Launch(AgentSettings(profile=profile), role=AgentType.WORKER, use_id="worker")
    adapter = DshAcpRuntime(dsh_bin=exe, runtime_root=root)

    session_dir = root / ".local" / "dsh" / "run-sessions" / "task-nested" / "worker-nested"
    assert not session_dir.parent.exists()

    cmd = adapter.run_command(
        str(exe),
        cwd=root,
        prompt_file=prompt,
        launch=launch,
        session_dir=session_dir,
    )
    assert session_dir.is_dir()
    assert (session_dir / "dsh").is_dir()
    assert f"DSH_HOME={session_dir / 'dsh'}" in cmd
