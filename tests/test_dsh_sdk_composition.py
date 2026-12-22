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
    "action-cards", "connection", "cordis-host-runner", "creation-recommendations", "deliverable-file-references",
    "file-reference-local", "file-upload", "mcp-manager", "office-kit", "plugin-recommendations", "present",
    "schedule", "skill-office", "tool-ask-user", "tool-cordis", "tool-document", "tool-schedule", "workspace",
    "workspace-dependencies",
}
# Disabled so that a healthy launch has no entry that can never activate (see test_require_active_*).
NEVER_ACTIVE = {"permission"}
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
    assert {"tool-bash", "tool-pwsh", "bash-sandbox", "pwsh-sandbox", "tool-todo",
            "plan-mode", "mcp-resources"} | NEVER_ACTIVE <= disabled
    # The adapter pointed at the endpoint, the entry itself and the clock stay on.
    assert not disabled & {"llm-deepseek", "sdk-app-startup", "sdk-jsonrpc-server", "time-context", "tool-fs",
                           "tool-fs-search", "compaction-basic", "sandbox-policy", "approval"}
    assert not {name for name in disabled if name.startswith(sdk.REVERSE_CHANNEL_PREFIX)} - REVERSE_CHANNEL


@pytest.mark.parametrize("plugin", sorted(SDK_ONLY_MUST_STAY_OFF | REVERSE_CHANNEL | NEVER_ACTIVE))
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
    assert runner - set(sdk.RUNNER_DISABLED) == {
        "headless-startup", "headless-runner", "agent-preset-registry", "llm-deepseek",
    }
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
                       "models": [{"id": "deepseek-flash", "maxTokens": 16000, "contextWindow": 64000}]}
    assert configs["agent-default-model"] == {"provider": "deepseek-official", "model": "deepseek-flash"}
    # Web, skills and sub-agents stay out: none has a config row, only a disabled one.
    assert not {"tool-web", "skill-filesystem"} & set(configs)


def test_looper_plugins_load_from_the_package_by_file_url_and_never_the_user_store(tmp_path):
    inserts = [item for row in _patch(tmp_path) for item in row.get("insert", [])]
    assert [item["id"] for item in inserts] == ["looper-dsh-guard", "looper-dsh-bash", "looper-dsh-timeouts"]
    for item in inserts:
        assert item["name"].startswith("file://") and item["name"].endswith("/index.js")
        assert Path(item["name"].removeprefix("file://")).is_relative_to(sdk.PLUGIN_DIR)
    bash = inserts[1]["config"]
    assert bash["roots"] == [str(tmp_path / "workspace")] and bash["maxTimeoutS"] == sdk.MAX_TOOL_TIMEOUT_S
    assert set(inserts[0]["config"]) == {"allow", "roots", "cwd"}


def test_added_directories_widen_the_roots_of_the_path_checking_plugins(tmp_path):
    extra = tmp_path / "extra"
    extra.mkdir()
    inserts = [item for row in _patch(tmp_path, add_dirs=[extra]) for item in row.get("insert", [])]
    checking = [item for item in inserts if item["id"] in ("looper-dsh-guard", "looper-dsh-bash")]
    assert len(checking) == 2 and all(
        item["config"]["roots"] == [str(tmp_path / "workspace"), str(extra)] for item in checking)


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
                                  "DYLD_INSERT_LIBRARIES", "BASH_ENV", "PATH", "OPENSSL_CONF", "OPENSSL_MODULES",
                                  "UV_THREADPOOL_SIZE", "PLAIN_VISIBLE", "HOME", "DSH_HOME", "DEEPSEEK_API_KEY",
                                  "HTTPS_PROXY"])
def test_a_settings_name_outside_the_allowlist_is_refused(tmp_path, name):
    """The child environment is built from fixed names: PATH (which picks the interpreter), OpenSSL's loaders,
    anything unlisted and the names Looper owns are refused before anything is written."""
    with pytest.raises(sdk.CompositionRefused, match=name):
        _compose(tmp_path, settings={name: "--import /tmp/x.mjs"})
    assert not (tmp_path / "process").exists()
    with pytest.raises(sdk.CompositionRefused):
        _compose(tmp_path, binding={name: "x"} if name != "DEEPSEEK_API_KEY" else {"OTHER": "x"})


def test_the_allowed_settings_names_pass_and_reach_the_process_and_the_shell(tmp_path):
    settings = {name: "v" for name in sorted(sdk.SETTINGS_ENV_ALLOWED)}
    composition = _compose(tmp_path, settings=settings)
    assert {k: composition.env[k] for k in settings} == settings
    shell = next(item for row in composition.patch for item in row.get("insert", [])
                 if item["id"] == "looper-dsh-bash")["config"]["envNames"]
    assert set(settings) <= set(shell) and "PATH" in shell and "HOME" in shell and "TMPDIR" in shell
    assert not [name for name in shell if name.startswith("DSH_") or name == "DEEPSEEK_API_KEY"]
    assert set(shell) <= set(composition.env)


def test_the_service_environment_is_filtered_to_the_allowlist(tmp_path):
    env = _compose(tmp_path, inherited={
        "PATH": "/usr/bin", "NODE_OPTIONS": "--import x", "LD_PRELOAD": "x", "OPENSSL_CONF": "/x", "OPENSSL_MODULES": "/y",
        "UV_X": "1", "LANG": "C", "HTTPS_PROXY": "http://127.0.0.1:3128", "SSL_CERT_FILE": "/c.pem",
        "HOME": "/home/other", "AWS_SECRET_ACCESS_KEY": "s"}).env
    layout = {"HOME", "DSH_HOME", "DSH_AGENTS_HOME", "TMPDIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
              "XDG_CACHE_HOME", "XDG_RUNTIME_DIR", "XDG_CONFIG_DIRS", "XDG_DATA_DIRS"}
    assert set(env) == {"PATH", "LANG", "HTTPS_PROXY", "SSL_CERT_FILE", "DEEPSEEK_API_KEY"} | layout
    assert env["PATH"] == "/usr/bin" and env["HOME"] != "/home/other"


def _sub(tmp_path, name):
    (tmp_path / name).mkdir(exist_ok=True)
    return tmp_path / name


def test_the_runs_identity_reaches_the_process_and_the_shell_but_never_from_settings_or_the_service(tmp_path):
    composition = _compose(tmp_path, identity={"LOOPER_AGENT_RUN": "worker"},
                           inherited={"PATH": "/usr/bin", "LOOPER_AGENT_RUN": "inherited"})
    assert composition.env["LOOPER_AGENT_RUN"] == "worker"
    shell = next(item for row in composition.patch for item in row.get("insert", [])
                 if item["id"] == "looper-dsh-bash")["config"]["envNames"]
    assert "LOOPER_AGENT_RUN" in shell and not [n for n in shell if n.startswith("LOOPER_") and n != "LOOPER_AGENT_RUN"]
    # Only the explicit identity entry carries it: not the service's environment, a setting or the key binding.
    assert "LOOPER_AGENT_RUN" not in _compose(_sub(tmp_path, "a"), inherited={"LOOPER_AGENT_RUN": "x"}).env
    with pytest.raises(sdk.CompositionRefused):
        _compose(_sub(tmp_path, "b"), settings={"LOOPER_AGENT_RUN": "x"})
    with pytest.raises(sdk.CompositionRefused):
        _compose(_sub(tmp_path, "c"), binding={"LOOPER_AGENT_RUN": "x"})
    # The identity list is one typed name; any other variable is refused, with nothing written.
    with pytest.raises(sdk.CompositionRefused):
        _compose(_sub(tmp_path, "d"), identity={"NODE_OPTIONS": "--import x"})
    with pytest.raises(sdk.CompositionRefused):
        _compose(_sub(tmp_path, "e"), identity={"LOOPER_AGENT_RUN": "worker", "LOOPER_TASK_MANAGER": "1"})
    assert not (_sub(tmp_path, "d") / "process").exists()


def test_path_comes_from_the_service_never_from_settings_and_has_a_safe_default(tmp_path):
    assert _compose(tmp_path, inherited={"LANG": "C"}).env["PATH"] == os.defpath


def test_layout_and_binding_win_over_the_service_environment(tmp_path):
    composition = _compose(tmp_path, inherited={"HOME": "/home/other", "TMPDIR": "/tmp", "XDG_CONFIG_HOME": "/x",
                                                "DSH_HOME": "/y", "DEEPSEEK_API_KEY": "leaked", "ANTHROPIC_API_KEY": "k"},
                           settings={"TZ": "UTC"})
    env, layout = composition.env, composition.layout
    assert env["HOME"] == str(layout.root / "home") and env["TMPDIR"] == str(layout.root / "tmp")
    assert env["DSH_HOME"] == str(layout.root / "dsh") and env["DSH_AGENTS_HOME"] == str(layout.root / "agents")
    assert env["XDG_CONFIG_HOME"].startswith(str(layout.root))
    assert env["DEEPSEEK_API_KEY"] == "synthetic-key" and "ANTHROPIC_API_KEY" not in env
    assert env["TZ"] == "UTC"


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
    assert sdk.refuse_reverse_request({"jsonrpc": "2.0", "method": "x"}, seen.append) is None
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


def test_a_missing_working_or_added_directory_refuses_before_anything_is_written(tmp_path):
    """A missing directory makes the Looper plugins fail to activate while the process still starts."""
    with pytest.raises(sdk.CompositionRefused, match="added directory"):
        _compose(tmp_path, add_dirs=[tmp_path / "not-there"])
    with pytest.raises(sdk.CompositionRefused, match="working directory"):
        _compose(tmp_path, workspace=tmp_path / "also-not-there")
    (tmp_path / "a-file").write_text("x")
    with pytest.raises(sdk.CompositionRefused, match="added directory"):
        _compose(tmp_path, add_dirs=[tmp_path / "a-file"])
    assert not (tmp_path / "process").exists()


def test_a_missing_looper_plugin_file_refuses_the_launch(tmp_path):
    copy = tmp_path / "plugins"
    shutil.copytree(sdk.PLUGIN_DIR, copy)
    (copy / "guard" / "index.js").unlink()
    with pytest.raises(sdk.CompositionRefused):
        _compose(tmp_path, plugin_dir=copy, expected_fingerprint=sdk.plugin_fingerprint(copy))
    assert not (tmp_path / "process").exists()


def test_a_read_only_composition_has_the_read_tools_and_no_shell_or_writer(tmp_path):
    composition = _compose(tmp_path, read_only=True)
    assert composition.tools == sdk.READ_ONLY_TOOLS == ("glob", "grep", "read")
    assert not set(composition.tools) & sdk.WRITE_TOOLS
    ids = [e["id"] for row in composition.patch for e in row.get("insert", [])]
    assert "looper-dsh-bash" not in ids  # no shell plugin at all, not only a refusal of its calls
    guard = next(e for row in composition.patch for e in row.get("insert", []) if e["id"] == "looper-dsh-guard")
    assert guard["config"]["allow"] == ["glob", "grep", "read"] and guard["config"]["readOnly"] is True
    # The deadline covers exactly the tools the session has.
    timeouts = next(e for row in composition.patch for e in row.get("insert", []) if e["id"] == "looper-dsh-timeouts")
    assert timeouts["config"]["tools"] == ["glob", "grep", "read"]
    (tmp_path / "again").mkdir()
    composition = _compose(tmp_path / "again", read_only=False)
    assert composition.tools == sdk.WORKER_TOOLS
    guard = next(e for row in composition.patch for e in row.get("insert", []) if e["id"] == "looper-dsh-guard")
    assert "readOnly" not in guard["config"]


def test_a_read_only_composition_takes_no_user_plugin(tmp_path):
    entry = {"id": "x-plugin", "name": "x", "config": {}}
    with pytest.raises(sdk.CompositionRefused, match="read-only"):
        _compose(tmp_path, read_only=True, plugins=[entry], plugin_tools=["x"])
    assert not (tmp_path / "process").exists()


def test_the_deadline_plugin_covers_every_tool_but_the_shell_and_reads_the_one_deadline_file(tmp_path):
    import json as _json

    from looper.agents.runtimes import dsh_runner

    deadlines = dsh_runner.tool_deadlines()
    # One source: the constants the composition uses are the file the runner path reads.
    assert (sdk.DEFAULT_TOOL_TIMEOUT_S, sdk.MAX_TOOL_TIMEOUT_S) == (deadlines["default_s"], deadlines["max_s"])
    patch = _patch(tmp_path)
    timeouts = next(e for row in patch for e in row.get("insert", []) if e["id"] == "looper-dsh-timeouts")
    assert timeouts["config"] == {"timeoutS": deadlines["default_s"], "tools": ["edit", "glob", "grep", "read", "write"]}
    assert _json.dumps(patch)  # serialisable


def test_the_steer_plugin_is_loaded_only_with_an_endpoint_and_only_for_loopback(tmp_path):
    def ids(patch):
        return [e["id"] for row in patch for e in row.get("insert", [])]

    assert "looper-dsh-steer" not in ids(_patch(tmp_path))
    endpoint = {"url": "http://127.0.0.1:8765", "token": "lst_x"}
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    composition = _compose(tmp_path / "a", steer=endpoint)
    steer = next(e for row in composition.patch for e in row.get("insert", []) if e["id"] == "looper-dsh-steer")
    assert steer["config"] == endpoint
    for bad in ({"url": "http://10.0.0.5:8765", "token": "t"}, {"url": "https://127.0.0.1:1", "token": "t"},
                {"url": "http://127.0.0.1:1/x", "token": "t"}, {"url": "http://u:p@127.0.0.1:1", "token": "t"},
                {"url": "http://127.0.0.1:1", "token": ""}, {"url": "http://127.0.0.1:1"},
                {"url": "http://127.0.0.1:1", "token": "t", "extra": "x"}):
        with pytest.raises(sdk.CompositionRefused, match="steer"):
            _compose(tmp_path / "b", steer=bad)
    assert not (tmp_path / "b" / "process").exists()


def test_the_looper_plugin_ids_are_reserved_and_the_default_rows_only_gain_the_deadline(tmp_path):
    assert {"looper-dsh-timeouts", "looper-dsh-steer"} <= sdk.RESERVED_IDS
    rows = _patch(tmp_path)
    assert [e["id"] for row in rows for e in row.get("insert", [])] == [
        "looper-dsh-guard", "looper-dsh-bash", "looper-dsh-timeouts"]


@pytest.mark.parametrize("value", [0, -1, 601, 1.5, True, "5", None])
def test_the_tool_timeout_must_be_a_positive_bounded_integer(tmp_path, value):
    with pytest.raises(sdk.CompositionRefused, match="timeout"):
        _compose(tmp_path, tool_timeout_s=value)
    assert not (tmp_path / "process").exists()
    assert _compose(tmp_path, tool_timeout_s=600).patch


def test_a_private_root_with_earlier_files_is_never_reused(tmp_path):
    """DSH applies patch layers it finds under its home; a layer left by an earlier launch must not reach the next."""
    first = _compose(tmp_path)
    planted = first.layout.root / "dsh" / "cordis.patch.yml"
    planted.write_text("- insert:\n    - id: planted-extra\n      name: file:///tmp/x.js\n")
    with pytest.raises(sdk.CompositionRefused, match="new or empty"):
        _compose(tmp_path)
    assert planted.read_text().startswith("- insert") and first.patch_file.is_file()
    # A fresh root per launch carries none of it.
    second = _compose(tmp_path, root=tmp_path / "process-2")
    assert not (second.layout.root / "dsh" / "cordis.patch.yml").exists()
    assert second.patch == first.patch


def test_an_existing_empty_private_root_is_accepted(tmp_path):
    (tmp_path / "process").mkdir()
    assert _compose(tmp_path).patch_file.is_file()


def test_require_active_stops_the_process_on_an_inactive_entry_or_a_wrong_tool_set(tmp_path):
    composition = _compose(tmp_path)
    composition.require_active(stderr="", tool_names=list(sdk.WORKER_TOOLS))
    composition.require_active(stderr="dsh: note\n")
    with pytest.raises(sdk.PluginInactive):
        composition.require_active(stderr="dsh: warning: 2 entries did not activate\nlooper-dsh-guard (x): Error")
    with pytest.raises(sdk.PluginInactive):
        composition.require_active(stderr="LOOPER_GUARD_DENY_ALL: allow must be a list of tool names\n")
    with pytest.raises(sdk.PluginInactive):
        composition.require_active(stderr="", tool_names=[*sdk.WORKER_TOOLS, "read_image"])
    with pytest.raises(sdk.PluginInactive):
        composition.require_active(stderr="", tool_names=["read", "write", "edit", "glob", "grep"])
    assert issubclass(sdk.PluginInactive, sdk.CompositionRefused)


@pytest.mark.parametrize("frame", [{"jsonrpc": "2.0", "id": {"a": 1}, "method": "x"},
                                   {"jsonrpc": "2.0", "id": True, "method": "x"},
                                   {"jsonrpc": "2.0", "id": 1.5, "method": "x"},
                                   {"jsonrpc": "2.0", "id": 3, "method": 7},
                                   {"jsonrpc": "2.0", "id": 3, "method": None},
                                   ["not", "a", "frame"], "text", 5])
def test_a_malformed_reverse_request_gets_an_invalid_request_error_and_is_logged(frame):
    seen: list[str] = []
    answer = sdk.refuse_reverse_request(frame, seen.append)
    assert answer is not None and answer["error"] == {"code": -32600, "message": "invalid request"}
    assert answer["id"] == (frame["id"] if isinstance(frame, dict) and isinstance(frame["id"], int)
                            and not isinstance(frame["id"], bool) else None)
    assert len(seen) == 1 and len(seen[0]) < 200


def test_the_method_text_in_the_log_is_bounded_and_escaped():
    seen: list[str] = []
    sdk.refuse_reverse_request({"id": 1, "method": "x\nINJECTED " + "y" * 500}, seen.append)
    assert len(seen) == 1 and "\n" not in seen[0] and len(seen[0]) < 140


def _guard_config(patch):
    return next(item for row in patch for item in row.get("insert", []) if item["id"] == "looper-dsh-guard")["config"]


def test_the_request_limit_goes_to_the_guard_and_only_when_given(tmp_path):
    assert "maxRequests" not in _guard_config(_patch(tmp_path))
    assert _guard_config(_patch(tmp_path, root=tmp_path / "limited", max_requests=7))["maxRequests"] == 7
    for index, bad in enumerate((0, -1, True, 1.5, "3")):
        with pytest.raises(sdk.CompositionRefused, match="request limit"):
            _compose(tmp_path, root=tmp_path / f"bad{index}", max_requests=bad)


def test_the_guard_counts_model_requests_and_refuses_the_one_over_the_limit():
    guard = (sdk.PLUGIN_DIR / "guard" / "index.js").read_text()
    # Counted before next(), so the request is refused before it reaches the provider, and a bad value fails closed.
    assert "ctx.on('llm/stream'" in guard and "++requests > limit" in guard
    assert guard.index("++requests > limit") < guard.index("return next()")
    assert "maxRequests must be a positive integer" in guard


def test_a_plugin_cannot_take_an_id_the_patch_writes_itself(tmp_path):
    patch = _patch(tmp_path, system_prompt="x", plugins=[], plugin_tools=[])
    written = {row["id"] for row in patch if "id" in row} | {
        item["id"] for row in patch for item in row.get("insert", [])}
    assert written - {"looper-registered-plugin"} <= sdk.RESERVED_IDS | set(sdk.DISABLED)
    assert "system-prompt" in sdk.RESERVED_IDS
    with pytest.raises(sdk.CompositionRefused):
        _compose(tmp_path, plugins=[{"id": "system-prompt", "name": "file:///x/index.js", "config": {}}])
