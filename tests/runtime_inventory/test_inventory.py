"""Launch-contract baselines for the ten runtimes.

The records are what a worker launch puts on its command line and, for Pi and
DSH, the builtin list the default SDK runner passes. They do not start a model
request or a login flow. The installed-CLI check runs ``--version`` only.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from looper.agents.ops.session_tools import TOOLS as SESSION_TOOLS
from looper.agents.runtimes import RuntimeUnsupported
from looper.agents.session_tools_settings import KEY as SESSION_TOOLS_KEY
from tests.runtime_inventory.ci_pins import (
    baseline_environment,
    mismatch_message,
    pin_disagreements,
    preserve_ci,
    selects_ci_baseline,
    workflow_install_pins,
    workflow_text,
)
from tests.runtime_inventory.desktop_mcp_standin import TOOL_NAME
from tests.runtime_inventory.harness import (
    DESKTOP_TOOL_NAMES,
    DESKTOP_TOOLS_IN_DSH_CONTRACT,
    DSH_SDK_BUILTINS,
    PI_SDK_BUILTINS,
    PROBE_SERVER,
    PROBE_TOOL,
    RUNTIMES,
    InventoryTimeout,
    capture,
    classified_tools,
    contract_names,
    desktop_names_in,
    digest,
    dsh_expected_tools,
    installed_executable,
    load_baseline,
    load_installed,
    run_bounded,
    sdk_builtin_names,
)

# CLI launches that forward every server in Looper's MCP file.
# The default Pi and DSH path is the SDK runner, which does not.
_FORWARDS_MCP = ("claude-code", "codex", "coco", "omp", "grok", "cursor-agent")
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
        assert digest(left) == digest(right), runtime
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
    assert str(Path.home()) not in blob
    assert str(Path(__file__).resolve().parents[2]) not in blob
    assert "/Library/" not in blob
    assert record["launch_desktop_names"] == []
    assert record == load_baseline(runtime)


def test_cursor_launch_gets_a_private_home_where_the_platform_isolates(
    records: dict[str, dict],
) -> None:
    record = records["cursor-agent"]
    assert record["status"] == "pass"
    assert record["user_mcp_excluded"] is True
    assert record["home_private"] is True
    assert record["loads_operator_config"] is False
    assert record["known_issue"] is None
    assert record["user_level_standin_loaded"] is False
    assert PROBE_SERVER in record["configured_mcp_servers"]
    assert any(item.startswith("HOME=") for item in record["env"])


def test_the_cursor_capture_does_not_depend_on_the_host_platform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from looper.agents.runtimes import cursor_login

    monkeypatch.setattr(cursor_login, "isolates_home", lambda: False)
    assert capture(tmp_path / "other-host", "cursor-agent") == load_baseline(
        "cursor-agent"
    )


def test_cursor_refuses_to_start_where_the_operator_home_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from looper.agents.runtimes import cursor_agent, cursor_login

    home = tmp_path / "home"
    (home / ".cursor").mkdir(parents=True)
    (home / ".cursor" / "mcp.json").write_text(
        json.dumps({"mcpServers": {PROBE_SERVER: {"command": "true"}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(cursor_login, "USER_MCP_FILE", ".cursor/mcp.json")
    monkeypatch.setattr(cursor_login, "isolates_home", lambda: False)
    with pytest.raises(RuntimeUnsupported, match=PROBE_SERVER):
        cursor_agent.refuse_user_mcp({"HOME": str(home)})
    monkeypatch.setattr(cursor_login, "isolates_home", lambda: True)
    cursor_agent.refuse_user_mcp({"HOME": str(home)})


@pytest.mark.parametrize("runtime", RUNTIMES)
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
    elif runtime in {"pi", "dsh"}:
        assert record["launch_path"] == "sdk-runner"
        assert record["listable_offline"] is True
        assert record["desktop_tools_absent"] is True
        assert record["sdk_builtin_tools"]
        assert set(record["sdk_builtin_tools"]).isdisjoint(DESKTOP_TOOL_NAMES)
        assert record["looper_standin_loaded"] is False
        assert "--no-mcp" not in record["argv"]
        if runtime == "pi":
            assert record["looper_standin_skipped"] is True
    else:
        assert record["looper_standin_loaded"] is False


def test_api_platform_tools_name_no_desktop_tool(records: dict[str, dict]) -> None:
    record = records["api"]
    assert record["launch_path"] == "in-process"
    assert record["listable_offline"] is True
    assert record["desktop_tools_absent"] is True
    assert record["argv"] == []
    assert set(record["platform_tools"]).isdisjoint(DESKTOP_TOOL_NAMES)
    assert record["effective_tools"] == record["platform_tools"]
    gated = record["switch_gated_tools"]
    assert gated
    assert [item["name"] for item in gated] == sorted(item["name"] for item in gated)
    assert all(item["enabled"] is False for item in gated)
    assert any(item["name"] == "looper_leads_search" for item in gated)
    session_names = {tool.name for tool in SESSION_TOOLS}
    assert session_names <= {item["name"] for item in gated}
    assert all(
        item["switch"] == SESSION_TOOLS_KEY and item["enabled"] is False
        for item in gated
        if item["name"] in session_names
    )
    assert desktop_names_in([item["name"] for item in gated]) == []
    assert set(record["effective_tools"]).isdisjoint(item["name"] for item in gated)


def test_claude_code_records_a_denied_tool_as_denied(records: dict[str, dict]) -> None:
    record = records["claude-code"]
    assert "ListAgents" in record["denied_tools"]
    assert "ListAgents" not in record["effective_tools"]
    assert "ListAgents" not in record["named_tools"]
    assert "ListAgents" not in record["launch_desktop_names"]


def test_a_denied_desktop_tool_is_not_present() -> None:
    found = classified_tools(
        [
            "bin",
            "--disallowedTools",
            "mcp__desk__desktop_snapshot,ListAgents",
            "--allowedTools",
            "Read",
        ]
    )
    assert found["denied_tools"] == ["mcp__desk__desktop_snapshot", "ListAgents"]
    assert found["effective_tools"] == ["Read"]
    assert found["named_tools"] == ["Read"]
    assert "desktop_snapshot" not in found["launch_desktop_names"]
    assert "desktop_snapshot" not in found["effective_tools"]


def test_a_prefixed_mcp_tool_matches_its_desktop_leaf() -> None:
    assert desktop_names_in(["mcp__server__desktop_click"]) == ["desktop_click"]


def test_the_standin_speaks_newline_delimited_json() -> None:
    script = Path(__file__).parent / "desktop_mcp_standin.py"
    payload = (
        "\n".join(
            [
                json.dumps(
                    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
                ),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
            ]
        )
        + "\n"
    )
    done = subprocess.run(
        [sys.executable, str(script)],
        input=payload,
        text=True,
        capture_output=True,
        timeout=5,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert "Content-Length" not in done.stdout
    lines = [json.loads(line) for line in done.stdout.splitlines() if line.strip()]
    assert len(lines) == 2
    assert all("\n" not in line for line in done.stdout.splitlines() if line.strip())
    name = lines[1]["result"]["tools"][0]["name"]
    assert name == TOOL_NAME == PROBE_TOOL
    assert name in DESKTOP_TOOL_NAMES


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


def test_an_environment_assignment_is_scanned_for_desktop_names(tmp_path: Path) -> None:
    names = contract_names(["env", "TOOLS=desktop_click", "bin"], tmp_path)
    assert desktop_names_in(names) == ["desktop_click"]


def test_a_referenced_allow_list_names_a_desktop_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.runtime_inventory import harness

    original = harness._mcp_file

    def planted(root: Path, stand_in: Path) -> Path:
        path = original(root, stand_in)
        body = json.loads(path.read_text(encoding="utf-8"))
        body["mcpServers"][PROBE_SERVER]["alwaysAllow"] = ["desktop_click"]
        path.write_text(json.dumps(body), encoding="utf-8")
        return path

    monkeypatch.setattr(harness, "_mcp_file", planted)
    record = capture(tmp_path / "allow", "claude-code")
    assert record["launch_desktop_names"] == ["desktop_click"]
    assert record["status"] == "FAIL"
    assert record["desktop_tools_absent"] == "FAIL"


def test_a_session_standin_is_not_an_installed_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stand = tmp_path / "stand"
    real = tmp_path / "real"
    stand.mkdir()
    real.mkdir()
    coco = stand / "coco"
    coco.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        '  "login status") exit 1 ;;\n'
        '  "models --json") echo "[]"; exit 0 ;;\n'
        "  *) exit 3 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    coco.chmod(0o755)
    cursor = stand / "cursor-agent"
    cursor.write_text(
        "#!/bin/sh\n"
        "echo '{\"status\":\"error\",\"message\":\"cursor-agent is not available in tests\"}'\n"
        "exit 2\n",
        encoding="utf-8",
    )
    cursor.chmod(0o755)
    real_coco = real / "coco"
    real_coco.write_text("#!/bin/sh\necho coco 9\nexit 0\n", encoding="utf-8")
    real_coco.chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join((str(stand), str(real))))
    assert installed_executable("cursor-agent") is None
    assert installed_executable("coco") == str(real_coco)
    monkeypatch.setenv("PATH", str(stand))
    assert installed_executable("coco") is None


@pytest.mark.installed
@pytest.mark.parametrize("runtime", tuple(_CLI))
def test_an_installed_cli_matches_the_baseline_and_a_missing_one_skips(
    runtime: str, tmp_path: Path
) -> None:
    """A skip is not a pass. A non-zero exit fails. A version change fails.

    The CI job expects the workflow install pin. Any other run expects the
    baseline ``version`` until ``python -m tests.runtime_inventory.refresh``.
    """
    name = _CLI[runtime]
    executable = installed_executable(name)
    if executable is None:
        pytest.skip(f"installed: {name} is not on PATH; a skip is not a pass")
    fresh = capture(tmp_path / runtime, runtime, probe_executable=executable)
    probe = fresh["installed_probe"]
    if probe["exit_code"] != 0:
        pytest.fail(
            f"{name} --version exited {probe['exit_code']}; "
            "a non-zero exit fails the installed check"
        )
    if not probe["version"]:
        pytest.skip(
            f"installed: {name} version output is not a public version string; "
            "a skip is not a pass"
        )
    message = mismatch_message(
        runtime,
        probe["version"],
        int(probe["exit_code"]),
        load_installed().get(runtime),
    )
    if message:
        pytest.fail(message)
    contract = {key: value for key, value in fresh.items() if key != "installed_probe"}
    assert contract == load_baseline(runtime)
    assert digest(contract) == digest(load_baseline(runtime))


def _workflow_with_runs(*scripts: str) -> str:
    steps: list[str] = []
    for number, script in enumerate(scripts, start=1):
        body = "\n".join(f"          {line}" for line in script.splitlines())
        steps.append(f"      - name: step {number}\n        run: |\n{body}\n")
    return "name: Installed runtime tests\njobs:\n  installed:\n    steps:\n" + "".join(steps)


def _line_containing(text: str, snippet: str) -> int:
    for number, line in enumerate(text.splitlines(), start=1):
        if snippet in line:
            return number
    raise AssertionError(snippet)


def _with_extra_step(script: str) -> str:
    insertion = (
        "      - name: Extra install\n"
        f"        run: {script}\n"
    )
    needle = "      - name: Build the dashboard\n"
    text = workflow_text()
    if needle not in text:
        raise AssertionError(needle)
    return text.replace(needle, insertion + needle, 1)


def test_workflow_pins_agree_with_the_installed_baseline() -> None:
    """A workflow pin bump without the baseline record fails outside the nightly job."""
    assert selects_ci_baseline(workflow_text()) is True
    assert pin_disagreements(workflow_text(), load_installed()) == []


def test_an_install_line_is_a_package_pin() -> None:
    text = _workflow_with_runs(
        "npm install -g --ignore-scripts @scope/pi-agent@1.3.0",
        "if ! npm install --ignore-scripts -g @scope/dsh@0.2.2-rc.5; then\n  echo no\nfi",
        "npm i -g @scope/other@2.0.0 @scope/extra@3.1.4",
        "# npm install -g --ignore-scripts @scope/gone@9.9.9\nnpm install -g @scope/plain@4.0.0",
    )
    assert workflow_install_pins(text) == {
        "@scope/pi-agent": "1.3.0",
        "@scope/dsh": "0.2.2-rc.5",
        "@scope/other": "2.0.0",
        "@scope/extra": "3.1.4",
        "@scope/plain": "4.0.0",
    }


def test_a_substituted_install_version_is_not_a_pin() -> None:
    text = _workflow_with_runs('npm install -g --ignore-scripts @scope/name@"$VERSION"')
    line = _line_containing(text, "$VERSION")
    with pytest.raises(RuntimeError, match=rf"line {line}:.*not a literal version"):
        workflow_install_pins(text)


def test_a_matrix_install_version_is_not_a_pin() -> None:
    text = _workflow_with_runs(
        "npm install -g --ignore-scripts @scope/name@${{matrix.version}}"
    )
    line = _line_containing(text, "matrix.version")
    with pytest.raises(RuntimeError, match=rf"line {line}:.*not a literal version"):
        workflow_install_pins(text)


def test_a_workflow_without_pins_fails() -> None:
    with pytest.raises(RuntimeError, match="no pinned packages"):
        workflow_install_pins("name: Installed runtime tests\n")


def test_a_commented_pin_line_is_not_an_install() -> None:
    text = workflow_text().replace(
        "run: npm install -g --ignore-scripts @earendil-works/pi-coding-agent@1.3.0",
        'run: "# npm install -g --ignore-scripts @earendil-works/pi-coding-agent@1.3.0"',
    )
    assert "@earendil-works/pi-coding-agent" not in workflow_install_pins(text)
    problems = pin_disagreements(text, load_installed())
    assert (
        "pi CI package @earendil-works/pi-coding-agent is not installed by the workflow"
        in problems
    )


def test_reordered_flags_on_another_version_fail() -> None:
    text = _with_extra_step(
        "npm install --ignore-scripts -g @earendil-works/pi-coding-agent@9.9.9"
    )
    line = _line_containing(text, "@earendil-works/pi-coding-agent@9.9.9")
    with pytest.raises(
        RuntimeError, match=rf"line {line}:.*different versions.*9\.9\.9"
    ):
        pin_disagreements(text, load_installed())


def test_an_npm_i_global_install_is_not_silent() -> None:
    text = _with_extra_step("npm i -g --ignore-scripts @scope/other@2.0.0")
    line = _line_containing(text, "@scope/other@2.0.0")
    problems = pin_disagreements(text, load_installed())
    assert f"line {line}: @scope/other@2.0.0 is not a baseline ci package" in problems


@pytest.mark.parametrize("alias", ["add", "in", "instal"])
def test_every_npm_install_alias_is_checked(alias: str) -> None:
    text = _with_extra_step(
        f"npm {alias} -g --ignore-scripts @earendil-works/pi-coding-agent@9.9.9"
    )
    line = _line_containing(text, "@earendil-works/pi-coding-agent@9.9.9")
    with pytest.raises(
        RuntimeError, match=rf"line {line}:.*different versions.*9\.9\.9"
    ):
        pin_disagreements(text, load_installed())


def test_a_hash_inside_a_word_does_not_hide_the_rest_of_the_line() -> None:
    text = _with_extra_step(
        "echo a#b; npm install -g --ignore-scripts @earendil-works/pi-coding-agent@9.9.9"
    )
    line = _line_containing(text, "@earendil-works/pi-coding-agent@9.9.9")
    with pytest.raises(
        RuntimeError, match=rf"line {line}:.*different versions.*9\.9\.9"
    ):
        pin_disagreements(text, load_installed())


def test_an_install_without_ignore_scripts_is_not_silent() -> None:
    text = _with_extra_step("npm install -g @earendil-works/pi-coding-agent@9.9.9")
    line = _line_containing(text, "@earendil-works/pi-coding-agent@9.9.9")
    with pytest.raises(
        RuntimeError, match=rf"line {line}:.*different versions.*9\.9\.9"
    ):
        pin_disagreements(text, load_installed())


def test_two_packages_on_one_command_are_both_checked() -> None:
    text = workflow_text().replace(
        "npm install -g --ignore-scripts @earendil-works/pi-coding-agent@1.3.0",
        "npm install -g --ignore-scripts @earendil-works/pi-coding-agent@1.3.0 @scope/extra@1.0.0",
    )
    line = _line_containing(text, "@scope/extra@1.0.0")
    problems = pin_disagreements(text, load_installed())
    assert f"line {line}: @scope/extra@1.0.0 is not a baseline ci package" in problems


def test_an_unscoped_global_install_fails() -> None:
    text = workflow_text().replace(
        "npm install -g --ignore-scripts @earendil-works/pi-coding-agent@1.3.0",
        "npm install -g --ignore-scripts @earendil-works/pi-coding-agent@1.3.0 left-pad@1.0.0",
    )
    line = _line_containing(text, "left-pad@1.0.0")
    problems = pin_disagreements(text, load_installed())
    assert f"line {line}: left-pad@1.0.0 is not a baseline ci package" in problems


def test_the_ci_baseline_switch_is_the_installed_test_step() -> None:
    text = workflow_text().replace("      LOOPER_INSTALLED_BASELINE: ci\n", "")
    needle = "      - name: Install Pi's pinned compatibility target\n        run:"
    if needle not in text:
        raise AssertionError(needle)
    text = text.replace(
        needle,
        "      - name: Install Pi's pinned compatibility target\n"
        "        env:\n"
        "          LOOPER_INSTALLED_BASELINE: ci\n"
        "        run:",
        1,
    )
    assert selects_ci_baseline(text) is False
    assert pin_disagreements(text, load_installed()) == [
        "installed workflow does not select the ci baseline on the installed-test step"
    ]


def test_an_unknown_installed_baseline_environment_fails() -> None:
    with pytest.raises(RuntimeError, match="LOOPER_INSTALLED_BASELINE"):
        baseline_environment("prod")


def test_ci_expects_the_workflow_pin_and_local_expects_the_recorded_version() -> None:
    baseline = load_installed()
    pins = workflow_install_pins(workflow_text())
    checked = 0
    for runtime, record in baseline.items():
        ci = record.get("ci") if isinstance(record, dict) else None
        if not isinstance(ci, dict):
            continue
        checked += 1
        local = record["version"]
        pin = pins[ci["package"]]
        assert (
            mismatch_message(
                runtime, local, 0, record, environment="local", pins=pins
            )
            is None
        )
        assert (
            mismatch_message(runtime, pin, 0, record, environment="ci", pins=pins)
            is None
        )
        assert mismatch_message(
            runtime, "not-the-recorded-version", 0, record, environment="local", pins=pins
        )
        assert mismatch_message(
            runtime, "not-the-recorded-version", 0, record, environment="ci", pins=pins
        )
        assert mismatch_message(
            runtime, pin, 1, record, environment="ci", pins=pins
        )
    assert checked == 2


def test_refresh_keeps_the_ci_pin_record() -> None:
    previous = {
        "command": "pi",
        "version": "1.5.2",
        "exit_code": 0,
        "ci": {"package": "@scope/pi-agent", "version": "1.3.0"},
    }
    updated = preserve_ci(
        previous,
        {"command": "pi", "version": "9.9.9", "exit_code": 0},
    )
    assert updated["version"] == "9.9.9"
    assert updated["ci"] == previous["ci"]
    assert "ci" not in preserve_ci({}, {"command": "pi", "version": "1", "exit_code": 0})


def test_refresh_keeps_ci_when_it_rewrites_the_recorded_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rewriting an installed version keeps that runtime's ci pin."""
    from tests.runtime_inventory import refresh as inventory_refresh

    previous = {
        "pi": {
            "command": "pi",
            "version": "1.5.2",
            "exit_code": 0,
            "ci": {
                "package": "@earendil-works/pi-coding-agent",
                "version": "1.3.0",
            },
        }
    }
    target = tmp_path / "installed.json"
    monkeypatch.setattr(inventory_refresh, "load_installed", lambda: previous)
    monkeypatch.setattr(inventory_refresh, "INSTALLED_BASELINE", target)
    monkeypatch.setattr(
        inventory_refresh,
        "installed_executable",
        lambda name: "pi" if name == "pi" else None,
    )

    def fake_capture(
        root: Path, runtime: str, probe_executable: str | None = None
    ) -> dict[str, object]:
        assert runtime == "pi"
        assert probe_executable == "pi"
        return {
            "launch_desktop_names": [],
            "installed_probe": {"exit_code": 0, "version": "9.9.9"},
        }

    monkeypatch.setattr(inventory_refresh, "capture", fake_capture)
    inventory_refresh.main()
    written = json.loads(target.read_text(encoding="utf-8"))
    assert written["pi"]["version"] == "9.9.9"
    assert written["pi"]["exit_code"] == 0
    assert written["pi"]["ci"] == previous["pi"]["ci"]


def _cursor_views(root: Path, *, isolates: bool) -> tuple[dict, dict]:
    """The default-launch view and the record for Cursor Agent on a pinned platform.

    The planted user-level server sits in the throwaway operator HOME, exactly
    as ``capture`` plants it, but the platform is pinned by the caller instead
    of by ``capture``.
    """
    from unittest import mock

    from looper.agents.runtimes import cursor_login
    from tests.runtime_inventory import harness

    root = harness._isolated_root(root)
    stand_in = Path(harness.__file__).parent / "desktop_mcp_standin.py"
    with harness._operator_home(root) as operator:
        harness._plant_user_level(operator, stand_in)
        with mock.patch.object(cursor_login, "isolates_home", return_value=isolates):
            default = harness._launch_view(root, "cursor-agent", None, operator)
            configured = harness._launch_view(
                root / "with-mcp", "cursor-agent", harness._mcp_file(root, stand_in), operator
            )
    return default, harness._record("cursor-agent", default, configured)


def test_a_user_level_server_in_the_runtime_home_is_recorded_when_the_launch_reads_it(
    tmp_path: Path,
) -> None:
    # Positive control: the launch keeps the HOME that holds the user-level
    # server, so the inventory must say it is loaded and fail the record.
    default, record = _cursor_views(tmp_path / "kept-home", isolates=False)
    assert default["isolated"] is False
    assert default["loads_operator_config"] is True
    assert default["user_level_probe"] is True
    assert record["user_level_standin_loaded"] is True
    assert record["user_mcp_excluded"] is False
    assert record["status"] == "FAIL"


def test_a_user_level_server_is_not_recorded_when_the_launch_has_a_private_home(
    tmp_path: Path,
) -> None:
    # Negative control, same planted server and files as the positive one.
    default, record = _cursor_views(tmp_path / "private-home", isolates=True)
    assert default["isolated"] is True
    assert default["user_level_probe"] is False
    assert record["user_level_standin_loaded"] is False
    assert record["user_mcp_excluded"] is True
    assert record["status"] == "pass"
