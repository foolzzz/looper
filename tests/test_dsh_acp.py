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
    assert p1.parent == local / "dsh-acp" / "patches"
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
        "reasoning_tokens": 15,
    }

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
        "reasoning_tokens": 8,
    }

    # Finishing the partial line makes it visible on Turn 3 without losing bytes.
    with log_file.open("a", encoding="utf-8") as handle:
        handle.write(partial_line[split_at:] + "\n")
    t3 = asyncio.run(tracker.read_turn_usage(session_id))
    assert t3 == {
        "input_tokens": 999,
        "output_tokens": 999,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
        "reasoning_tokens": 0,
    }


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
    monkeypatch.setitem(ADAPTERS, "dsh", DshAcpRuntime(dsh_bin=exe, runtime_root=tmp_path))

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
