"""The inventory of everything that can write a settings layer's environment, a provider's endpoints and environment,
or an Agent Profile's engine options (the DSH plugins it loads). A new writer or operation fails here until it goes
through ``env_guard`` (or is shown not to need it)."""

import ast
import json
import re
from pathlib import Path

from looper.agents import api_v1
from looper.agents.ops.service import MANAGER_TOOLS

ROOT = Path(__file__).resolve().parents[1] / "looper"
# The calls that persist a layer or a provider's route, whoever the receiver is.
WRITERS = frozenset({"put_layer", "write_layer", "insert_provider", "update_provider", "write_provider",
                     "create_provider", "update_system", "update_role", "update_project", "run_import"})
# ``update_project`` and ``update_role`` are also other things' names.
NOT_SETTINGS = frozenset({("db_projects", "update_project"), ("projects", "update_project"),
                          ("core", "update_project")})


def _guarded(*functions):
    return ("guarded", functions)


SERVICE = ("service", "the persisting function itself: its callers are listed here")
# (file, function, call) -> how its caller is checked. "guarded": the named functions of the file call env_guard.
CALL_SITES = {
    ("agents/agent_settings.py", "update_system", "agent_setting_layers.put_layer"): SERVICE,
    ("agents/agent_settings.py", "update_role", "agent_setting_layers.put_layer"): SERVICE,
    ("agents/agent_settings.py", "update_project", "agent_setting_layers.put_layer"): SERVICE,
    ("agents/ops/settings.py", "_write", "agent_settings.update_system"): _guarded("_confirming", "_set"),
    ("agents/ops/settings.py", "_write", "agent_settings.update_role"): _guarded("_confirming", "_set"),
    ("agents/ops/settings.py", "_write", "agent_settings.update_project"): _guarded("_confirming", "_set"),
    ("agents/v1_domains/global_settings.py", "run", "agent_settings.update_system"): _guarded("impact", "run"),
    ("agents/v1_domains/global_settings.py", "run", "agent_settings.update_role"): _guarded("impact", "run"),
    ("agents/v1_domains/project_settings.py", "run", "agent_settings.update_project"): _guarded("impact", "run"),
    # Writes ``{"profile_id": ...}`` alone (spied in test_model_uses_set_db): no env, endpoints or plugins to guard.
    ("agents/model_use_settings.py", "_write", "agent_settings.update_role"): ("profile_only", "_write"),
    ("agents/model_modes.py", "_apply_role_layers", "agent_setting_layers.put_layer"):
        ("profile_only", "_apply_role_layers"),
    ("agents/v1_domains/providers.py", "run", "profile_registry.create_provider"):
        ("operator_only", "provider_accounts."),
    ("agents/v1_domains/providers.py", "run", "profile_registry.update_provider"):
        ("operator_only", "provider_accounts."),
    ("agents/ops/config.py", "_providers", "profile_registry.create_provider"):
        _guarded("_changing_provider_route", "_providers"),
    ("agents/ops/config.py", "_providers", "profile_registry.update_provider"):
        _guarded("_changing_provider_route", "_providers"),
    ("agents/profile_registry.py", "create_provider", "db.insert_provider"): SERVICE,
    ("agents/profile_registry.py", "preview_provider_create", "db.insert_provider"):
        ("rolled_back", "a preview"),
    ("agents/profile_registry.py", "_change_provider", "db.update_provider"): SERVICE,
    ("db/config_transfer.py", "write_provider", "insert_provider"): SERVICE,
    ("db/config_transfer.py", "write_provider", "update_provider"): SERVICE,
    ("agents/config_transfer.py", "provider", "db.write_provider"): _guarded("provider"),
    ("agents/config_transfer.py", "_write_layer", "db.write_layer"): _guarded("_write_layer"),
    ("agents/config_imports.py", "_run", "config_transfer.run_import"): ("passes_client", "_run"),
    ("agents/config_transfer.py", "import_file", "run_import"): ("operator", "the offline command, on the database"),
}
# Modules with SQL that writes the two settings' tables.
SQL_WRITERS = {"db/agent_setting_layers.py", "db/config_transfer.py", "db/profile_registry.py", "db/seeds.sql",
               "db/bridge_upgrade.py", "db/connection.py", "agents/layer_effort.py"}
SQL = re.compile(r"(INSERT\s+INTO|UPDATE)\s+(agent_setting_layers|llm_providers|llm_provider_endpoints)\b")

# Every /api/v1 operation whose arguments can carry ``env`` or ``endpoints``, and the configuration imports.
# Not in this PR: this inventory counts a function once even with two guards and lists SQL modules, not functions.
API_CASES = frozenset({
    "agent_settings.update_system", "agent_settings.update_role", "project_agent_settings.update",
    "project_agent_settings.update_role", "settings.set", "providers.register", "providers.update",
})
# A client token is refused before any of these runs (tests/test_client_secret_scope.py).
API_OPERATOR_ONLY = frozenset({"provider_accounts.create", "provider_accounts.update",
                               "config.import_preview", "config.import_upload", "config.import_apply"})
API_OTHER = {
    # The tool's other actions share its schema and write neither.
    **{f"settings.{action}": "writes no layer env" for action in (
        "view", "allowed_profiles", "scheduler", "waits", "knowledge_vault", "llmrec", "gateway")},
    "providers.list": "reads",
    **{f"schedules.{action}": "a command schedule's own env, not an agent setting" for action in (
        "list", "get", "create", "update", "enable", "disable", "run", "delete", "reset_planner_session")},
    "schedule_admin.create": "a command schedule's own env", "schedule_admin.update": "a command schedule's own env",
    "catalog_items.update": "an MCP server's env, operator only",
    "catalog_sources.create_mcp": "an MCP server's env, operator only",
    "intent_rules.preview": "an adapter's env, operator only",
    "config.import_cancel": "removes a staged file",
}
TOOLS = {"looper_settings", "looper_providers", "looper_schedules"}


def _calls(path):
    tree = ast.parse(path.read_text())

    def walk(node, function):
        for child in ast.iter_child_nodes(node):
            inside = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else function
            if isinstance(child, ast.Call):
                target = child.func
                name = target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", None)
                receiver = (target.value.id if isinstance(target, ast.Attribute)
                            and isinstance(target.value, ast.Name) else None)
                yield function, receiver, name, child
            yield from walk(child, inside)

    yield from walk(tree, None)


def _writer_calls():
    found = set()
    for path in sorted(ROOT.rglob("*.py")):
        file = path.relative_to(ROOT).as_posix()
        for function, receiver, name, _ in _calls(path):
            if name not in WRITERS or (receiver, name) in NOT_SETTINGS:
                continue
            # config_transfer imports the project service's update_project by name.
            if (file, receiver, name) == ("agents/config_transfer.py", None, "update_project"):
                continue
            found.add((file, function, f"{receiver}.{name}" if receiver else name))
    return found


def test_every_call_that_writes_a_layer_or_a_provider_is_listed():
    assert _writer_calls() == set(CALL_SITES)


def test_every_listed_writer_goes_through_the_guard():
    for (file, _, call), (kind, detail) in CALL_SITES.items():
        calls = list(_calls(ROOT / file))
        if kind == "guarded":
            for function in detail:
                assert any(f == function and receiver == "env_guard" for f, receiver, _, _ in calls), \
                    f"{file}:{function} calls {call} without env_guard"
        elif kind == "passes_client":
            assert any(f == detail and name == "run_import" and "client" in {k.arg for k in node.keywords}
                       for f, _, name, node in calls), f"{file}:{detail} does not say who imports"
        elif kind == "operator_only":
            operations = [op for op in api_v1.operations() if op.operation_id.startswith(detail)]
            assert operations and all(op.operator_only for op in operations)


def test_no_other_module_writes_the_tables():
    found = {path.relative_to(ROOT).as_posix() for path in ROOT.rglob("*")
             if path.suffix in (".py", ".sql") and SQL.search(path.read_text())}
    assert found <= SQL_WRITERS, found - SQL_WRITERS


def _carries(schema):
    if isinstance(schema, dict):
        properties = schema.get("properties")
        if isinstance(properties, dict) and {"env", "endpoints"} & properties.keys():
            return True
        return any(_carries(value) for value in schema.values())
    return isinstance(schema, (list, tuple)) and any(_carries(value) for value in schema)


def test_every_api_operation_that_can_carry_env_or_endpoints_is_listed():
    operations = api_v1.operations()
    found = {op.operation_id for op in operations
             if (op.request and _carries(op.request)) or op.operation_id.startswith("config.import")}
    assert found == API_CASES | API_OPERATOR_ONLY | set(API_OTHER)
    by_id = {op.operation_id: op for op in operations}
    assert all(by_id[name].operator_only for name in API_OPERATOR_ONLY)
    assert all(by_id[name].operator_only for name, why in API_OTHER.items() if why.endswith("operator only"))


def test_every_model_tool_that_can_carry_env_or_endpoints_is_listed():
    assert {tool.name for tool in MANAGER_TOOLS if _carries(tool.schema)} == TOOLS


# --- an Agent Profile's engine options ---------------------------------------------------------------------------
# DSH plugins run in the agent's process with the operator's authority: the operator writes them (the dashboard, the
# operator credential, an import the operator runs, the offline command); an API client and a model never do.

PROFILE_WRITERS = frozenset({"create_profile", "update_profile", "insert_profile", "write_profile"})
PROFILE_CALL_SITES = {
    ("agents/profile_registry.py", "create_profile", "db.insert_profile"): SERVICE,
    ("agents/profile_registry.py", "update_profile", "db.update_profile"): SERVICE,
    ("agents/v1_domains/profiles.py", "run", "profile_registry.create_profile"): _guarded("_selection", "run"),
    ("agents/v1_domains/profiles.py", "run", "profile_registry.update_profile"): _guarded("_selection", "run"),
    # The Manager's tool takes none of the engine options: its schema does not carry them (checked below).
    ("agents/ops/config.py", "_profiles", "profile_registry.create_profile"): ("no_engine_options", "looper_agent_profiles"),
    ("agents/ops/config.py", "_profiles", "profile_registry.update_profile"): ("no_engine_options", "looper_agent_profiles"),
    ("agents/config_transfer.py", "_write_profile", "db.write_profile"): _guarded("profile"),
    # The import's own writes of a profile row: ``profile`` calls ``env_guard.imported_profile`` first, and the
    # fallback settle writes only the fallback id.
    ("agents/config_transfer.py", "settle_profile_fallbacks", "db.update_profile"): ("fallback_only", "settle_profile_fallbacks"),
    ("db/config_transfer.py", "write_profile", "insert_profile"): SERVICE,
    ("db/config_transfer.py", "write_profile", "update_profile"): SERVICE,
    # The legacy conversion of a layer's effort into a profile copies a profile that can run the task roles, which a
    # profile with plugins cannot (``check_roles``): it never creates one with plugins.
    ("agents/layer_effort.py", "_apply", "insert_profile"): ("no_engine_options", "layer_effort"),
    # One-click DeepSeek mode materialization creates dsh/deepseek-flash without any engine_options/plugins.
    ("agents/model_modes.py", "switch_mode", "db.insert_profile"): ("no_engine_options", "switch_mode"),
}
PROFILE_SQL_WRITERS = {"db/profile_registry.py", "db/seeds.sql"}
PROFILE_SQL = re.compile(r"(INSERT\s+INTO|UPDATE)\s+agent_profiles\b")


def _profile_writer_calls():
    found = set()
    for path in sorted(ROOT.rglob("*.py")):
        file = path.relative_to(ROOT).as_posix()
        for function, receiver, name, _ in _calls(path):
            if name in PROFILE_WRITERS and function not in (None,) and not (
                    (file, function) == ("db/profile_registry.py", name)):
                found.add((file, function, f"{receiver}.{name}" if receiver else name))
    return found


def test_every_call_that_writes_an_agent_profile_is_listed():
    assert _profile_writer_calls() == set(PROFILE_CALL_SITES)


def test_every_listed_profile_writer_is_guarded_or_shown_not_to_carry_engine_options():
    for (file, _, call), (kind, detail) in PROFILE_CALL_SITES.items():
        calls = list(_calls(ROOT / file))
        if kind == "guarded":
            for function in detail:
                assert any(f == function and receiver == "env_guard" for f, receiver, _, _ in calls), \
                    f"{file}:{function} calls {call} without env_guard"


def test_the_manager_tool_and_the_layer_conversion_cannot_carry_engine_options():
    assert {tool.name for tool in MANAGER_TOOLS if "engine_options" in json.dumps(tool.schema)} == set()
    source = (ROOT / "agents" / "layer_effort.py").read_text()
    assert "engine_options" not in source and "dsh_plugins" not in source


def test_no_other_module_writes_the_profile_table():
    found = {path.relative_to(ROOT).as_posix() for path in ROOT.rglob("*")
             if path.suffix in (".py", ".sql") and PROFILE_SQL.search(path.read_text())}
    assert found <= PROFILE_SQL_WRITERS, found - PROFILE_SQL_WRITERS


def test_the_v1_operations_that_can_carry_engine_options_are_listed_and_guarded():
    carrying = {op.operation_id for op in api_v1.operations()
                if op.request and "engine_options" in json.dumps(op.request)}
    assert carrying == {"profiles.create", "profiles.update"}
    source = (ROOT / "agents" / "v1_domains" / "profiles.py").read_text()
    assert source.count("env_guard.profile_data(") >= 3  # the check before confirmation, and both writes
    # the plugin switch and the registration are operator-only
    by_id = {op.operation_id: op for op in api_v1.operations()}
    assert all(by_id[name].operator_only for name in ("dsh_plugins.switch_get", "dsh_plugins.switch_update",
                                                      "dsh_plugins.register", "dsh_plugins.select",
                                                      "dsh_plugins.unregister", "dsh_plugins.list"))
