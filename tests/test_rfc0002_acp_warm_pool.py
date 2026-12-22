"""RFC 0002 enforcement tests: ACP-first runtime default, Option-A WarmProcessKey hygiene, and no hardcoded models."""

from __future__ import annotations

import ast
from pathlib import Path

from looper import ops_config as ops
from looper.agents.runtimes import ResidentTransport
from looper.agents.runtimes.acp_resident import AcpResidentSession
from looper.agents.runtimes.agy import AgyRuntime
from looper.agents.runtimes.dsh_acp import (
    PERM_FULL,
    PERM_PLATFORM_TOOLS,
    PERM_READ_ONLY,
    DshAcpRuntime,
    warm_process_key,
)
from looper.agents.runtimes.warm_pool import WarmAcpPool, WarmProcessKey

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_rfc0002_dsh_defaults_to_acp(tmp_path: Path) -> None:
    cfg = ops.OpsConfig(runtime_root=tmp_path, path=tmp_path / ops.FILE)
    assert cfg.dsh_runtime == "acp"
    loaded = ops.load(
        ops.Flags(runtime_root=tmp_path),
        require_database=False,
        environ={},
        dotenv=tmp_path / "absent",
    )
    assert loaded.dsh_runtime == "acp"


def test_rfc0002_agy_and_dsh_acp_both_use_acp_resident_session() -> None:
    agy = AgyRuntime()
    dsh_acp_rt = DshAcpRuntime()
    assert agy.resident_transport is ResidentTransport.ACP
    assert dsh_acp_rt.resident_transport is ResidentTransport.ACP
    assert isinstance(agy.resident_session("mgr-agy"), AcpResidentSession)
    assert isinstance(dsh_acp_rt.resident_session("mgr-dsh"), AcpResidentSession)


def test_rfc0002_warm_process_key_schema_excludes_session_fields() -> None:
    # WarmProcessKey fields must strictly represent process-level identity only.
    forbidden = {"cwd", "prompt_file", "mcp_servers", "model", "effort", "session_id"}
    fields = set(WarmProcessKey.__dataclass_fields__.keys())
    assert fields.isdisjoint(forbidden), f"WarmProcessKey leaked session fields: {fields & forbidden}"

    k_full = warm_process_key(
        executable="/bin/dsh",
        patch_path="/tmp/patch.json",
        provider_id="prov-a",
        permission_mode=PERM_FULL,
        dsh_home="/tmp/state/full/dsh",
    )
    k_ro = warm_process_key(
        executable="/bin/dsh",
        patch_path="/tmp/patch-ro.json",
        provider_id="prov-a",
        permission_mode=PERM_READ_ONLY,
        dsh_home="/tmp/state/ro/dsh",
    )
    k_pt = warm_process_key(
        executable="/bin/dsh",
        patch_path="/tmp/patch-pt.json",
        provider_id="prov-a",
        permission_mode=PERM_PLATFORM_TOOLS,
        dsh_home="/tmp/state/pt/dsh",
    )
    assert len({k_full, k_ro, k_pt}) == 3
    assert k_full.state_dir == "/tmp/state/full/dsh"


def test_rfc0002_warm_pool_exposes_all_required_metrics() -> None:
    pool = WarmAcpPool(max_total=2)
    snapshot = pool.metrics()
    for required in ("hits", "misses", "primed", "evicted", "in_flight"):
        assert required in snapshot
        assert isinstance(snapshot[required], int)


def test_rfc0002_warm_pool_and_dsh_startup_prewarm_never_hardcode_models() -> None:
    # RFC 0001 + RFC 0002 Section 2.5: neither WarmAcpPool nor startup prewarm may hardcode model ids.
    forbidden_model_literals = {
        "deepseek-flash",
        "deepseek-v4-pro",
        "deepseek-v4-flash",
        "deepseek-chat",
        "deepseek-reasoner",
        "claude-sonnet",
        "claude-opus",
        "gpt-5",
        "gemini-2.5",
    }

    for rel_path in ("looper/agents/runtimes/warm_pool.py", "looper/agents/runtimes/dsh_acp.py"):
        source = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
        tree = ast.parse(source, filename=rel_path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                lower = node.value.lower()
                for forbidden in forbidden_model_literals:
                    assert forbidden not in lower, f"{rel_path} hardcodes model literal {forbidden!r}"
