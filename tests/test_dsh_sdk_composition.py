"""The launch composition of the DSH sdk entry (looper/agents/runtimes/dsh_sdk_composition.py).

It is a security boundary: the sdk profile ships tools and services the default runner never exposed, and the model
may only see the role's tool set. Every constant is pinned here, so adding a plugin back, widening the tool set or
loosening the environment turns a test red. Tests against an installed dsh are in test_dsh_sdk_composition_installed.py.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
from pathlib import Path

import pytest

from looper.agents.runtimes import RuntimeUnsupported, dsh_sdk_composition as sdk

ROOT = Path(__file__).resolve().parents[1]
SDK_ONLY_MUST_STAY_OFF = {
    "connection", "deliverable-file-references", "file-reference-local", "file-upload", "office-kit", "present",
    "schedule", "skill-office", "tool-ask-user", "tool-office", "tool-schedule", "workspace", "workspace-dependencies",
}
REVERSE_CHANNEL = {"remote-access", "typert", "typert-loader", "typert-gateway"}
# Tools the sdk profile ships that the model must never see on this path.
FORBIDDEN_TOOLS = {"schedule_create", "schedule_edit", "create_goal", "subagent", "subagent_fork", "workflow",
                   "ask_user_question", "send_message", "present", "read_image", "todo_write",
                   "working_directory", "exit_plan_mode", "job_start", "web_fetch"}


def _compose(tmp_path, **overrides):
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    arguments = dict(root=tmp_path / "process", role="worker", route="deepseek-official", model="deepseek-flash",
                     base_url="http://127.0.0.1:9", workspace=workspace, inherited={"PATH": "/usr/bin", "LANG": "C"},
                     binding={"DEEPSEEK_API_KEY": "synthetic-key"})
    arguments.update(overrides)
    return sdk.compose(**arguments)


def _patch(tmp_path, **overrides):
    return _compose(tmp_path, **overrides).patch


def _disabled(patch):
    return {row["id"] for row in patch if row.get("disabled") is True}


def _configs(patch):
    return {row["id"]: row["config"] for row in patch if "config" in row and "id" in row}


def test_disabled_set_is_the_runner_set_plus_sdk_only_plus_reverse_channel(tmp_path):
    disabled = _disabled(_patch(tmp_path))
    assert disabled == set(sdk.DISABLED)
    assert set(sdk.RUNNER_DISABLED) <= disabled
    assert SDK_ONLY_MUST_STAY_OFF <= disabled
    assert REVERSE_CHANNEL <= disabled
    assert {"tool-bash", "tool-pwsh", "bash-sandbox", "pwsh-sandbox", "tool-todo", "tool-working-directory",
            "plan-mode", "mcp-resources"} <= disabled
    # The adapter pointed at the endpoint, the entry itself and the clock stay on.
    assert not disabled & {"llm-deepseek", "sdk-app-startup", "sdk-jsonrpc-server", "time-context", "tool-fs",
                           "tool-fs-search", "compaction-basic", "sandbox-policy", "approval"}
    assert not {name for name in disabled if name.startswith(sdk.REVERSE_CHANNEL_PREFIX)} - REVERSE_CHANNEL


@pytest.mark.parametrize("plugin", sorted(SDK_ONLY_MUST_STAY_OFF | REVERSE_CHANNEL))
def test_every_sdk_only_and_reverse_channel_plugin_is_disabled(tmp_path, plugin):
    """Adding one back (removing it from the constants) enables a tool or channel the runner never had."""
    rows = [row for row in _patch(tmp_path) if row.get("id") == plugin]
    assert rows == [{"id": plugin, "disabled": True}]


def test_runner_disabled_set_matches_the_runner_source():
    """The sdk composition starts from today's runner. The ids that are not in the sdk profile (headless-only)
    and the model adapter (which here points at the endpoint) are the only differences."""
    source = (ROOT / "runners" / "dsh" / "src" / "sdk.ts").read_text(encoding="utf-8")
    block = re.search(r"const disabled = \[(.*?)\];", source, re.S)
    assert block, "runner disabled list not found"
    runner = set(re.findall(r"'([a-z0-9-]+)'", re.sub(r"//[^\n]*", "", block.group(1))))
    assert runner - set(sdk.RUNNER_DISABLED) == {"headless-startup", "headless-runner", "llm-deepseek"}
    assert set(sdk.RUNNER_DISABLED) - runner == set()


def test_the_worker_tool_set_is_pinned_and_the_guard_enforces_it(tmp_path):
    assert sdk.MODEL_VISIBLE_TOOLS == {"worker": ("bash", "edit", "glob", "grep", "read", "write")}
    patch = _patch(tmp_path)
    guard = next(item for row in patch for item in row.get("insert", []) if item["id"] == "looper-dsh-guard")
    assert guard["config"]["allow"] == ["bash", "edit", "glob", "grep", "read", "write"]
    assert not set(guard["config"]["allow"]) & FORBIDDEN_TOOLS


def test_other_roles_have_no_composition_yet(tmp_path):
    for role in ("manager", "planner", "reviewer", "advisor", ""):
        with pytest.raises(sdk.CompositionRefused):
            _compose(tmp_path, role=role)


def test_sandbox_approval_and_endpoint_are_fixed(tmp_path):
    configs = _configs(_patch(tmp_path, effort="max", context_window=64000))
    assert configs["sandbox-policy"] == {"mode": "danger-full-access", "workspaceRoot": str(tmp_path / "workspace")}
    assert configs["approval"] == {"policy": "never"}
    assert "session-telemetry-otel" not in configs  # disabled, not configured
    adapter = configs["llm-deepseek"]
    assert adapter == {"apiKeyEnv": "DEEPSEEK_API_KEY", "baseURL": "http://127.0.0.1:9", "reasoningEffort": "max",
                       "models": [{"id": "deepseek-flash", "contextWindow": 64000}]}
    assert configs["agent-default-model"] == {"provider": "deepseek-official", "model": "deepseek-flash"}
    # Web, skills and sub-agents stay out: none has a config row, only a disabled one.
    assert not {"tool-web", "skill-filesystem"} & set(configs)


def test_looper_plugins_load_from_the_package_by_file_url_and_never_the_user_store(tmp_path):
    inserts = [item for row in _patch(tmp_path) for item in row.get("insert", [])]
    assert [item["id"] for item in inserts] == ["looper-dsh-guard", "looper-dsh-bash"]
    for item in inserts:
        assert item["name"].startswith("file://") and item["name"].endswith("/index.js")
        assert Path(item["name"].removeprefix("file://")).is_relative_to(sdk.PLUGIN_DIR)
    bash = inserts[1]["config"]
    assert bash["roots"] == [str(tmp_path / "workspace")] and bash["maxTimeoutS"] == sdk.MAX_TOOL_TIMEOUT_S


def test_added_directories_widen_the_roots_of_both_plugins(tmp_path):
    extra = tmp_path / "extra"
    extra.mkdir()
    inserts = [item for row in _patch(tmp_path, add_dirs=[extra]) for item in row.get("insert", [])]
    assert all(item["config"]["roots"] == [str(tmp_path / "workspace"), str(extra)] for item in inserts)


def test_shipped_plugins_match_the_pinned_fingerprint_and_the_exact_engine():
    assert sdk.plugin_fingerprint() == sdk.LOOPER_PLUGINS_FINGERPRINT, (
        "a plugin file changed: update LOOPER_PLUGINS_FINGERPRINT in the same commit")
    assert sdk.require_plugin_integrity() == sdk.LOOPER_PLUGINS_FINGERPRINT
    for name in sdk.LOOPER_PLUGINS:
        manifest = json.loads((sdk.PLUGIN_DIR / name / "package.json").read_text())
        assert manifest["engines"] == {"dsh": sdk.SUPPORTED_VERSION} and manifest["private"] is True


def test_a_changed_or_extra_plugin_file_refuses_the_launch(tmp_path):
    copy = tmp_path / "plugins"
    shutil.copytree(sdk.PLUGIN_DIR, copy)
    assert sdk.require_plugin_integrity(copy) == sdk.LOOPER_PLUGINS_FINGERPRINT
    (copy / "bash" / "index.js").write_text((copy / "bash" / "index.js").read_text() + "\n// edited\n")
    with pytest.raises(sdk.CompositionRefused):
        sdk.require_plugin_integrity(copy)
    shutil.rmtree(copy)
    shutil.copytree(sdk.PLUGIN_DIR, copy)
    (copy / "guard" / "extra.js").write_text("export {}\n")
    with pytest.raises(sdk.CompositionRefused):
        sdk.require_plugin_integrity(copy)
    shutil.rmtree(copy)
    shutil.copytree(sdk.PLUGIN_DIR, copy)
    (copy / "guard" / "link.js").symlink_to(copy / "guard" / "index.js")
    with pytest.raises(sdk.CompositionRefused):
        sdk.require_plugin_integrity(copy)


def test_a_manifest_for_another_dsh_version_refuses_the_launch(tmp_path):
    copy = tmp_path / "plugins"
    shutil.copytree(sdk.PLUGIN_DIR, copy)
    manifest = copy / "bash" / "package.json"
    manifest.write_text(manifest.read_text().replace(sdk.SUPPORTED_VERSION, "9.9.9"))
    with pytest.raises(sdk.CompositionRefused):
        sdk.require_plugin_integrity(copy, sdk.plugin_fingerprint(copy))


def test_compose_refuses_a_tampered_plugin_before_writing_anything(tmp_path):
    copy = tmp_path / "plugins"
    shutil.copytree(sdk.PLUGIN_DIR, copy)
    (copy / "guard" / "index.js").write_text("export const name = 'x'\n")
    with pytest.raises(sdk.CompositionRefused):
        _compose(tmp_path, plugin_dir=copy)
    assert not (tmp_path / "process").exists()


@pytest.mark.parametrize("name", ["NODE_OPTIONS", "NODE_PATH", "node_options", "NODE_EXTRA_CA_CERTS", "LD_PRELOAD",
                                  "DYLD_INSERT_LIBRARIES", "BASH_ENV"])
def test_module_loading_variables_in_settings_are_refused(tmp_path, name):
    with pytest.raises(sdk.CompositionRefused, match=name):
        _compose(tmp_path, settings={name: "--import /tmp/x.mjs"})
    assert not (tmp_path / "process").exists()
    with pytest.raises(sdk.CompositionRefused):
        _compose(tmp_path, binding={name: "x"})


def test_the_service_environment_never_carries_module_loading_variables_into_the_child(tmp_path):
    env = _compose(tmp_path, inherited={"PATH": "/usr/bin", "NODE_OPTIONS": "--import x", "LD_PRELOAD": "x",
                                        "LANG": "C"}).env
    assert not [name for name in env if name.startswith(("NODE_", "LD_", "DYLD_"))]
    assert env["PATH"] == "/usr/bin" and env["LANG"] == "C"


def test_layout_and_binding_win_over_settings_and_the_service_environment(tmp_path):
    composition = _compose(tmp_path, inherited={"HOME": "/home/other", "TMPDIR": "/tmp", "XDG_CONFIG_HOME": "/x",
                                                "DSH_HOME": "/y", "DEEPSEEK_API_KEY": "leaked", "ANTHROPIC_API_KEY": "k"},
                           settings={"OPENAI_API_KEY": "k", "KEEP": "1"})
    env, layout = composition.env, composition.layout
    assert env["HOME"] == str(layout.root / "home") and env["TMPDIR"] == str(layout.root / "tmp")
    assert env["DSH_HOME"] == str(layout.root / "dsh") and env["DSH_AGENTS_HOME"] == str(layout.root / "agents")
    assert env["XDG_CONFIG_HOME"].startswith(str(layout.root))
    assert env["DEEPSEEK_API_KEY"] == "synthetic-key" and "ANTHROPIC_API_KEY" not in env and "OPENAI_API_KEY" not in env
    assert env["KEEP"] == "1"


def test_private_layout_patch_file_and_modes(tmp_path):
    composition = _compose(tmp_path)
    layout = composition.layout
    assert composition.patch_file == layout.root / "control" / "looper.json"
    assert json.loads(composition.patch_file.read_text()) == composition.patch
    assert stat.S_IMODE(composition.patch_file.stat().st_mode) == 0o600
    for directory in layout.directories():
        assert directory.is_dir() and stat.S_IMODE(directory.stat().st_mode) == 0o700
    workspace = tmp_path / "workspace"
    assert not composition.patch_file.resolve().is_relative_to(workspace.resolve())
    assert composition.argv("dsh") == ["dsh", "--profile", "sdk", "--patch", str(composition.patch_file)]
    assert "synthetic-key" not in composition.patch_file.read_text()
    # The digest names exactly the bytes written.
    import hashlib
    assert composition.patch_sha256 == hashlib.sha256(composition.patch_file.read_bytes()).hexdigest()


def test_the_private_root_cannot_be_inside_the_workspace_or_an_added_directory(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with pytest.raises(sdk.CompositionRefused):
        _compose(tmp_path, root=workspace / ".dsh")
    extra = tmp_path / "extra"
    extra.mkdir()
    with pytest.raises(sdk.CompositionRefused):
        _compose(tmp_path, root=extra / "process", add_dirs=[extra])
    # A workspace inside the private root would let the session see the patch file.
    with pytest.raises(sdk.CompositionRefused):
        _compose(tmp_path, root=tmp_path, workspace=tmp_path / "workspace")
    assert not (workspace / ".dsh").exists()


def test_a_symlinked_private_directory_is_refused(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "process"
    root.mkdir()
    (root / "control").symlink_to(outside)
    with pytest.raises(sdk.CompositionRefused):
        _compose(tmp_path, root=root)
    assert not list(outside.iterdir())


def test_a_reverse_request_gets_a_typed_refusal_and_is_logged():
    seen: list[str] = []
    answer = sdk.refuse_reverse_request({"jsonrpc": "2.0", "id": 7, "method": "fs/read_text_file", "params": {}},
                                        seen.append)
    assert answer == {"jsonrpc": "2.0", "id": 7, "error": {"code": -32601, "message": "this host serves no requests"}}
    assert seen == ["dsh sdk process request refused: fs/read_text_file"]
    assert sdk.refuse_reverse_request({"jsonrpc": "2.0", "id": "a", "method": "x"}, seen.append)["id"] == "a"


def test_notifications_and_responses_are_not_reverse_requests():
    seen: list[str] = []
    assert sdk.refuse_reverse_request({"jsonrpc": "2.0", "method": "session.event", "params": {}}, seen.append) is None
    assert sdk.refuse_reverse_request({"jsonrpc": "2.0", "id": 1, "result": {}}, seen.append) is None
    assert sdk.refuse_reverse_request({"jsonrpc": "2.0", "id": {"a": 1}, "method": "x"}, seen.append) is None
    assert sdk.refuse_reverse_request({"jsonrpc": "2.0", "id": True, "method": "x"}, seen.append) is None
    assert seen == []


def test_the_tool_less_cli_path_does_not_use_the_sdk_composition():
    """The one-shot tool-less launch (advisor, judge) stays on its own path: dsh.py neither imports nor names this
    module, so its patch cannot change with the sdk composition (its bytes are pinned in test_dsh_no_tools.py)."""
    source = (ROOT / "looper" / "agents" / "runtimes" / "dsh.py").read_text(encoding="utf-8")
    assert "dsh_sdk_composition" not in source and "dsh_plugins" not in source


def test_refusals_are_runtime_unsupported():
    assert issubclass(sdk.CompositionRefused, RuntimeUnsupported)
    assert os.path.isdir(sdk.PLUGIN_DIR)


def test_every_shipped_plugin_file_is_in_the_package_data():
    """A plugin file the wheel leaves out would fail the fingerprint check on an installed copy, never in a checkout."""
    import fnmatch
    import tomllib

    patterns = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["setuptools"]["package-data"][
        "looper.agents.runtimes"]
    base = sdk.PLUGIN_DIR.parent
    files = [p.relative_to(base).as_posix() for p in sdk.PLUGIN_DIR.rglob("*") if p.is_file()]
    assert files
    assert [f for f in files if not any(fnmatch.fnmatch(f, pattern) for pattern in patterns)] == []
