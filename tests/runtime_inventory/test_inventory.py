"""Launch-contract baselines for the ten runtimes.

The records are what a worker launch puts on its command line. They do not start
a runtime CLI, a model request, or a login flow.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from tests.runtime_inventory.harness import (
    DESKTOP_TOOL_NAMES,
    DESKTOP_TOOLS_IN_DSH_CONTRACT,
    DSH_SDK_BUILTINS,
    PI_SDK_BUILTINS,
    PROBE_SERVER,
    RUNTIMES,
    InventoryTimeout,
    capture,
    dsh_expected_tools,
    load_baseline,
    run_bounded,
    sdk_builtin_names,
)

# Runtimes that forward every server in Looper's MCP file. Pi skips catalog servers.
_FORWARDS_MCP = ("claude-code", "codex", "coco", "omp", "grok", "cursor-agent", "dsh")
# api and acp have no runtime CLI of their own.
_CLI = {
    "claude-code": "claude",
    "codex": "codex",
    "coco": "coco",
    "omp": "omp",
    "grok": "grok",
    "cursor-agent": "cursor-agent",
    "dsh": "dsh",
    "pi": "pi",
}


@pytest.fixture(scope="module")
def records(tmp_path_factory: pytest.TempPathFactory) -> dict[str, dict]:
    root = tmp_path_factory.mktemp("inventory")
    found = {}
    for runtime in RUNTIMES:
        left = capture(root / f"{runtime}-a", runtime)
        right = capture(root / f"{runtime}-b", runtime)
        assert left == right, runtime
        found[runtime] = left
    return found


def test_claude_code_inventory_records_a_desktop_absence_field(
    records: dict[str, dict],
) -> None:
    record = records["claude-code"]
    assert record["runtime"] == "claude-code"
    assert "desktop_tools_absent" in record


@pytest.mark.parametrize("runtime", RUNTIMES)
def test_committed_baseline_matches_the_normalized_launch(
    runtime: str, records: dict[str, dict]
) -> None:
    record = records[runtime]
    blob = json.dumps(record)
    assert "sk-" not in blob
    assert "/Users/" not in blob
    assert "persona/myloopx" not in blob
    assert "/Library/" not in blob
    assert record["launch_desktop_names"] == []
    assert record == load_baseline(runtime)


def test_cursor_keeps_the_operator_home_and_fails(records: dict[str, dict]) -> None:
    record = records["cursor-agent"]
    assert record["status"] == "FAIL"
    assert record["desktop_tools_absent"] == "FAIL"
    assert record["user_mcp_excluded"] is False
    assert record["home_private"] is False
    assert record["loads_operator_config"] is True
    assert record["known_issue"]
    assert record["user_level_standin_loaded"] is False
    assert record["looper_standin_loaded"] is True
    assert PROBE_SERVER in record["configured_mcp_servers"]


@pytest.mark.parametrize(
    "runtime", [name for name in RUNTIMES if name != "cursor-agent"]
)
def test_a_user_level_standin_is_not_part_of_an_isolated_launch(
    runtime: str, records: dict[str, dict]
) -> None:
    record = records[runtime]
    assert record["status"] == "pass"
    assert record["user_level_standin_loaded"] is False
    assert record["launch_desktop_names"] == []
    if runtime == "acp":
        assert record["user_mcp_excluded"] is False
        assert record["looper_standin_loaded"] is False
        assert record["desktop_tools_absent"] == "not listable offline"
        return
    assert record["user_mcp_excluded"] is True
    if runtime in _FORWARDS_MCP:
        assert record["looper_standin_loaded"] is True
        assert PROBE_SERVER in record["configured_mcp_servers"]
        assert PROBE_SERVER not in record["default_mcp_servers"]
    elif runtime == "pi":
        assert record["looper_standin_loaded"] is False
        assert record["looper_standin_skipped"] is True
        assert "--no-mcp" in record["argv"]
    else:
        assert record["looper_standin_loaded"] is False


def test_api_platform_tools_name_no_desktop_tool(records: dict[str, dict]) -> None:
    record = records["api"]
    assert record["listable_offline"] is True
    assert record["desktop_tools_absent"] is True
    assert record["argv"] == []
    assert set(record["platform_tools"]).isdisjoint(DESKTOP_TOOL_NAMES)
    assert record["effective_tools"] == record["platform_tools"]


def test_dsh_platform_contract_and_sdk_allowlists_name_no_desktop_tool() -> None:
    assert dsh_expected_tools() & set(DESKTOP_TOOL_NAMES) == set(
        DESKTOP_TOOLS_IN_DSH_CONTRACT
    )
    assert sdk_builtin_names() == {"dsh": DSH_SDK_BUILTINS, "pi": PI_SDK_BUILTINS}
    assert set(DSH_SDK_BUILTINS).isdisjoint(DESKTOP_TOOL_NAMES)
    assert set(PI_SDK_BUILTINS).isdisjoint(DESKTOP_TOOL_NAMES)


def test_a_tool_list_that_times_out_fails(tmp_path: Path) -> None:
    sleeper = tmp_path / "sleep-forever"
    sleeper.write_text("#!/bin/sh\nsleep 30\n", encoding="utf-8")
    sleeper.chmod(0o755)
    with pytest.raises(InventoryTimeout):
        run_bounded((str(sleeper),), {}, 0.2)


@pytest.mark.installed
@pytest.mark.parametrize("runtime", tuple(_CLI))
def test_a_missing_runtime_cli_skips_and_an_installed_one_is_not_listed_offline(
    runtime: str,
    records: dict[str, dict],
) -> None:
    executable = _CLI[runtime]
    if shutil.which(executable) is None:
        pytest.skip(f"installed: requires an installed runtime CLI ({executable})")
    record = records[runtime]
    assert record["listable_offline"] is False
    assert record["desktop_tools_absent"] in ("not listable offline", "FAIL")
