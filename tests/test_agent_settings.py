"""What every agent inherits: the harness prompt, the Agent Profile, the environment and the per-run cap.

Each resolves through system -> role -> project -> role in a project, a later
layer winning; the Manager has only the first two, and a task's choice of
profile for one of its roles wins over them all. The environment merges key by
key, and a Reviewer without a harness of its own at a role layer takes the
Workers' at that layer. A run's effort is its profile's: no layer sets one.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from dataclasses import asdict, replace
from types import SimpleNamespace
from typing import Any

import pytest

from looper import child_env
from looper.agents import agent_settings
from looper.agents.profile_registry import (
    BUILTIN_PROFILE, BUILTIN_PROVIDER, BUILTIN_RUNTIME, AgentProfile, ResolvedAgentProfile, builtin_profile,
    builtin_resolved_profile,
)
from looper.agents.runtimes.pricing import PRICES_AS_OF
from tests.runtime_model_helpers import resolved_profile
from looper.agents.agent_settings import (
    BUILTIN_SYSTEM_PROMPT_MODE,
    BUILTIN_SETTINGS,
    AgentSettings,
    DEFAULT_HARNESS_PROMPT,
    AgentType,
    Concurrency,
    Launch,
    Layer,
    LayerValues,
    SettingsError,
    index_layers,
    resolve,
    resolve_task_concurrency,
    task_agents_view,
)
from looper.agents.http_server import AgentHTTPServer
from looper.agents.runtimes.claude_code import AGENT_TEAMS, TEAMMATE_MODE_ARGS
from looper.agents.tiers.task import TaskRouter

ORDER = (Layer.SYSTEM, Layer.ROLE, Layer.PROJECT, Layer.ROLE_PROJECT)
TASK_ROLES = ("planner", "worker", "reviewer")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _place(layer: Layer, role: str) -> tuple[Layer, AgentType | None]:
    return layer, AgentType(role) if layer in (Layer.ROLE, Layer.ROLE_PROJECT, Layer.TASK) else None


def _builtin_settings() -> AgentSettings:
    """The built-in defaults as a run resolves them: with the built-in profile's resolved model binding."""
    return replace(BUILTIN_SETTINGS, profile=builtin_resolved_profile())


def _profile(model: str, effort: str | None = None) -> AgentProfile:
    """A profile of the built-in runtime and provider with ``model``."""
    return resolved_profile(f"agent-{model}", f"claude-code/{model}", BUILTIN_RUNTIME, BUILTIN_PROVIDER, model, effort)


# A distinct value of each field at each layer.
VALUES: dict[str, dict[Layer, Any]] = {
    "harness_prompt": {layer: f"HARNESS {layer.value}" for layer in ORDER},
    "profile": {layer: _profile(f"model-{layer.value}") for layer in ORDER},
    "run_budget_usd": dict(zip(ORDER, (1.0, 2.0, 3.0, 4.0))),
    "env": {layer: (("SHARED", f"from {layer.value}"),) for layer in ORDER},
}


def _resolved(settings: agent_settings.AgentSettings, field: str) -> tuple[Any, Layer]:
    if field == "harness_prompt":
        return settings.harness.text, settings.harness.source
    if field == "profile":
        return settings.profile, settings.profile_source
    if field == "run_budget_usd":
        return settings.max_budget_usd, settings.max_budget_source
    return settings.env, dict(settings.env_sources).get("SHARED", Layer.BUILTIN)


def _row(profile: AgentProfile) -> dict[str, Any]:
    """``profile`` as the database gives it (``db.profile_registry.PROFILE_JSON``)."""
    if isinstance(profile, ResolvedAgentProfile):
        resolved = profile.resolved_model
        provider = asdict(resolved.provider)
        provider["env"] = [{"key": key, "value": value} for key, value in resolved.provider.env]
        return {"id": profile.id, "name": profile.name, "model_id": profile.model_id,
                "model": asdict(resolved.model), "provider": provider, "endpoint": asdict(resolved.endpoint),
                "effort": profile.effort, "agent_teams": profile.agent_teams, "custom_prompt": profile.custom_prompt,
                "builtin": False, "runtime_id": profile.runtime.id, "runtime_name": profile.runtime.name,
                "runtime_type": profile.runtime.type, "runtime_executable": profile.runtime.executable,
                "runtime_capabilities": sorted(c.value for c in profile.runtime.capabilities)}
    return {"id": profile.id, "name": profile.name, "model": profile.model, "effort": profile.effort,
            "builtin": False, "runtime_id": profile.runtime.id, "runtime_name": profile.runtime.name,
            "runtime_type": profile.runtime.type, "runtime_executable": profile.runtime.executable,
            "runtime_capabilities": sorted(c.value for c in profile.runtime.capabilities),
            "provider_id": profile.provider.id, "provider_name": profile.provider.name,
            "provider_auth": profile.provider.auth.value,
            "provider_protocols": sorted(p.value for p in profile.provider.protocols),
            "provider_oauth_runtime_type": profile.provider.oauth_runtime_type, "provider_base_url": "",
            "provider_models": []}


# --- Resolution ---


class TestPrecedence:
    # ``resolve`` reads every field in one loop over the layers: each field once with all the layers set, and the
    # profile with the layers cut short at a role's own, a project's and the first.
    @pytest.mark.parametrize(("field", "upto", "role"), [
        *[(field, Layer.ROLE_PROJECT, "worker") for field in VALUES],
        ("profile", Layer.SYSTEM, "worker"), ("profile", Layer.PROJECT, "planner"), ("profile", Layer.ROLE, "reviewer"),
    ])
    def test_each_layer_wins_over_the_ones_before_and_an_unset_later_one_inherits(
        self, field: str, upto: Layer, role: str,
    ) -> None:
        layers = {_place(layer, role): LayerValues(**{field: VALUES[field][layer]})
                  for layer in ORDER[:ORDER.index(upto) + 1]}
        assert _resolved(resolve(role, layers, "proj-a"), field) == (VALUES[field][upto], upto)

    @pytest.mark.parametrize("field", list(VALUES))
    def test_the_manager_has_only_the_system_and_its_role_layer(self, field: str) -> None:
        layers = {_place(layer, "manager"): LayerValues(**{field: VALUES[field][layer]}) for layer in ORDER}
        assert _resolved(resolve("manager", layers, "proj-a"), field) == (VALUES[field][Layer.ROLE], Layer.ROLE)
        only_project = {(Layer.PROJECT, None): LayerValues(**{field: VALUES[field][Layer.PROJECT]})}
        assert _resolved(resolve("manager", only_project, "proj-a"), field)[1] is Layer.BUILTIN

    def test_the_manager_chain_is_four_places_in_order(self) -> None:
        assert agent_settings._chain(AgentType.MANAGER, None) == [
            (Layer.SYSTEM, None), (Layer.ROLE, AgentType.MANAGER), (Layer.MANAGER, AgentType.MANAGER),
            (Layer.SESSION, AgentType.MANAGER)]

    def test_nothing_set_is_the_builtin_default(self) -> None:
        for role in AgentType:
            # Spawned roles have their own profiles; explorers also have a built-in budget.
            assert resolve(role, {}, "proj-a") == replace(BUILTIN_SETTINGS, profile=builtin_profile(role.value),
                                                         system_prompt_mode=BUILTIN_SYSTEM_PROMPT_MODE[role],
                                                         max_budget_usd=.5 if role is AgentType.EXPLORER else None)
        assert (BUILTIN_SETTINGS.harness.text, BUILTIN_SETTINGS.profile, BUILTIN_SETTINGS.model,
                BUILTIN_SETTINGS.effort) == (DEFAULT_HARNESS_PROMPT, BUILTIN_PROFILE, "opus", "")
        assert (BUILTIN_SETTINGS.env, BUILTIN_SETTINGS.max_budget_usd) == ((), None)

    def test_a_project_layer_counts_only_inside_its_project(self) -> None:
        rows = [{"scope": "project", "project_id": "proj-a", "profile": _row(_profile("a-model"))},
                {"scope": "role_project", "role": "worker", "project_id": "proj-a",
                 "profile": _row(_profile("a-worker"))}]
        assert resolve("worker", index_layers(rows, "proj-a"), "proj-a").model == "a-worker"
        assert resolve("worker", index_layers(rows, "proj-b"), "proj-b").model == "opus"
        assert resolve("worker", index_layers(rows, None)).model == "opus"

    @pytest.mark.parametrize("role", TASK_ROLES)
    def test_a_tasks_profile_wins_over_every_layer_for_its_role_only(self, role: str) -> None:
        layers = {_place(layer, role): LayerValues(profile=_profile(f"model-{layer.value}", effort="low"))
                  for layer in ORDER}
        layers[(Layer.TASK, AgentType(role))] = LayerValues(profile=_profile("task-model", effort="high"))
        chosen = resolve(role, layers, "proj-a")
        assert (chosen.model, chosen.profile_source, chosen.effort) == ("task-model", Layer.TASK, "high")
        for other in set(TASK_ROLES) - {role}:
            assert resolve(other, layers, "proj-a").profile_source is not Layer.TASK
        # The Manager spans every task.
        assert resolve("manager", {(Layer.TASK, AgentType.MANAGER): LayerValues(profile=_profile("x"))}).model == "opus"

    def test_a_runs_effort_is_its_profiles(self) -> None:
        layers = {(Layer.SYSTEM, None): LayerValues(profile=_profile("opus", effort="max")),
                  (Layer.ROLE, AgentType.WORKER): LayerValues(profile=_profile("sonnet", effort="low")),
                  (Layer.ROLE, AgentType.REVIEWER): LayerValues(profile=_profile("haiku"))}
        assert (resolve("worker", layers).effort, resolve("worker", layers).effort_source) == ("low", Layer.PROFILE)
        assert (resolve("planner", layers).effort, resolve("planner", layers).effort_source) == ("max", Layer.PROFILE)
        # A profile without an effort runs with the runtime's own, whatever the profiles above have.
        assert (resolve("reviewer", layers).effort, resolve("reviewer", layers).effort_source) == ("", Layer.BUILTIN)

    @pytest.mark.parametrize("layer", [Layer.ROLE, Layer.ROLE_PROJECT])
    def test_a_role_layer_reaches_only_its_role(self, layer: Layer) -> None:
        layers = {_place(layer, "worker"): LayerValues(profile=_profile("worker-only", effort="max"),
                                                       run_budget_usd=0.5, env=(("ONLY", "w"),))}
        worker = resolve("worker", layers, "proj-a")
        assert (worker.model, worker.effort, worker.max_budget_usd, worker.env) == (
            "worker-only", "max", 0.5, (("ONLY", "w"),))
        for other in ("manager", "planner", "reviewer"):
            assert resolve(other, layers, "proj-a").model == "opus"
            assert resolve(other, layers, "proj-a").env == ()

    def test_a_system_harness_equal_to_the_builtin_one_is_the_builtin(self) -> None:
        text = DEFAULT_HARNESS_PROMPT
        layers = {(Layer.SYSTEM, None): LayerValues(harness_prompt=text)}
        assert resolve("worker", layers).harness.source is Layer.BUILTIN
        assert resolve("worker", layers).harness.text == DEFAULT_HARNESS_PROMPT


class TestEnvironment:
    def test_layers_add_override_and_unset_keys_in_order(self) -> None:
        layers = {
            (Layer.SYSTEM, None): LayerValues(env=(("TZ", "UTC"), ("LANG", "C"), ("GONE", "x"))),
            (Layer.ROLE, AgentType.WORKER): LayerValues(env=(("LANG", "C.UTF-8"), ("ROLE_ONLY", "1"))),
            (Layer.PROJECT, None): LayerValues(env=(("GONE", None), ("NEVER_SET", None), ("PROJ", "p"))),
            (Layer.ROLE_PROJECT, AgentType.WORKER): LayerValues(env=(("ROLE_ONLY", None), ("GONE", "back"))),
        }
        worker = resolve("worker", layers, "proj-a")
        assert worker.env == (("TZ", "UTC"), ("LANG", "C.UTF-8"), ("PROJ", "p"), ("GONE", "back"))
        assert dict(worker.env_sources) == {"TZ": Layer.SYSTEM, "LANG": Layer.ROLE, "PROJ": Layer.PROJECT,
                                            "GONE": Layer.ROLE_PROJECT}
        # The Planner of the project has no Worker layers: the system's, minus what the project unsets.
        planner = resolve("planner", layers, "proj-a")
        assert planner.env == (("TZ", "UTC"), ("LANG", "C"), ("PROJ", "p"))

    def test_the_variables_go_on_top_of_child_environment_and_the_record_holds_no_value(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("LOOPER_SERVER_ONLY", "kept")
        monkeypatch.setenv("TZ", "Asia/Shanghai")
        launch = Launch(replace(
            resolve("worker", {(Layer.SYSTEM, None): LayerValues(env=(("TZ", "UTC"), ("LANG", "C.UTF-8")))}),
            profile=builtin_resolved_profile()), role=AgentType.TASK_MANAGER, use_id="task_manager")
        env = launch.environment()
        assert "LOOPER_SERVER_ONLY" not in env
        assert (env["TZ"], env["LANG"]) == ("UTC", "C.UTF-8")
        assert os.environ["TZ"] == "Asia/Shanghai"
        record = launch.record()
        assert record["env"] == {"sha256": launch.env_sha256, "keys": {"TZ": _sha("UTC"), "LANG": _sha("C.UTF-8")}}
        assert "C.UTF-8" not in json.dumps(record)
        # A profile without agent teams still gets an explicit child environment; the built-in profile
        # adds its agent teams variable.
        monkeypatch.delenv(AGENT_TEAMS, raising=False)
        plain = Launch(resolve("worker", {(Layer.SYSTEM, None): LayerValues(profile=_profile("opus"))}), role=AgentType.TASK_MANAGER, use_id="task_manager")
        marked = {child_env.AGENT_RUN_ENV: "task_manager"}
        assert plain.environment() == {**child_env.inherited(), **marked} and plain.env_sha256 is None
        assert Launch(_builtin_settings(), role=AgentType.TASK_MANAGER, use_id="task_manager").environment() == {**child_env.inherited(), AGENT_TEAMS: "1", **marked}
        assert Launch(_builtin_settings(), role=AgentType.WORKER, use_id="worker").environment()[child_env.AGENT_RUN_ENV] == "worker"


class TestReviewerHarness:
    @pytest.mark.parametrize("layer", [Layer.ROLE, Layer.ROLE_PROJECT])
    def test_a_reviewer_without_its_own_follows_the_workers_at_that_layer(self, layer: Layer) -> None:
        layers = {(Layer.SYSTEM, None): LayerValues(harness_prompt="SYSTEM"),
                  _place(layer, "worker"): LayerValues(harness_prompt="WORKER", profile=_profile("worker-model")),
                  _place(layer, "planner"): LayerValues(harness_prompt="PLANNER")}
        reviewer = resolve("reviewer", layers, "proj-a")
        assert (reviewer.harness.text, reviewer.harness.source, reviewer.harness.from_role) == (
            "WORKER", layer, AgentType.WORKER)
        assert reviewer.model == "opus"  # only the harness follows the Workers
        assert reviewer.harness.record()["from_role"] == "worker"
        # Its own harness at that layer wins, and a Planner's is never taken.
        layers[_place(layer, "reviewer")] = LayerValues(harness_prompt="REVIEWER")
        own = resolve("reviewer", layers, "proj-a").harness
        assert (own.text, own.from_role) == ("REVIEWER", None)
        del layers[_place(layer, "worker")]
        del layers[_place(layer, "reviewer")]
        assert resolve("reviewer", layers, "proj-a").harness.text == "SYSTEM"

    def test_a_later_layer_beats_the_workers_harness_at_an_earlier_one(self) -> None:
        layers = {(Layer.ROLE, AgentType.WORKER): LayerValues(harness_prompt="WORKER ROLE"),
                  (Layer.PROJECT, None): LayerValues(harness_prompt="PROJECT")}
        assert resolve("reviewer", layers, "proj-a").harness.source is Layer.PROJECT


class TestRecord:
    def test_a_run_records_each_settings_layer(self) -> None:
        layers = {(Layer.SYSTEM, None): LayerValues(env=(("TZ", "UTC"),)),
                  (Layer.ROLE, AgentType.WORKER): LayerValues(profile=_profile("sonnet", effort="high")),
                  (Layer.PROJECT, None): LayerValues(run_budget_usd=0.5),
                  (Layer.ROLE_PROJECT, AgentType.WORKER): LayerValues(harness_prompt="H", env=(("LANG", "C"),))}
        settings = resolve("worker", layers, "proj-a")
        launch = Launch(settings, role=AgentType.TASK_MANAGER, use_id="task_manager")
        record = launch.record()
        assert record["model_choice"] == {"model": "sonnet", "source": "role", "effort": "high"}
        assert record["profile"] == {"id": "agent-sonnet", "name": "claude-code/sonnet", "model": "sonnet",
                                     "model_id": "model-agent-sonnet", "custom_prompt": "",
                                     "runtime": {"id": "rt-claude-code", "name": "claude-code", "type": "claude-code"},
                                     "provider": {"id": "prov-claude-subscription", "name": "claude-subscription",
                                                  "auth": "oauth"}, "source": "role"}
        assert record["settings_sources"] == {"harness": "role_project", "profile": "role", "effort": "profile",
                                              "env": {"TZ": "system", "LANG": "role_project"},
                                              "run_budget_usd": "project"}
        assert record["max_budget_usd"] == 0.5
        assert settings.harness.record() == {"source": "role_project", "sha256": _sha("H"), "project_id": "proj-a"}
        from looper.agents.claude_cli import permission_args
        assert launch.args() == [*permission_args(), "--disallowedTools", "ListAgents,SendMessage",
                                 "--model", "sonnet", "--effort", "high", "--max-budget-usd", "0.5"]

    def test_the_builtin_launch(self) -> None:
        from looper.agents.claude_cli import permission_args

        # It has agent teams, which keep SendMessage.
        launch = Launch(_builtin_settings(), role=AgentType.TASK_MANAGER, use_id="task_manager")
        assert launch.args() == [*permission_args(), "--disallowedTools", "ListAgents", "--model", "opus",
                                 *TEAMMATE_MODE_ARGS]
        assert launch.record() == {
            "system_prompt_mode": "append",
            "profile": {**builtin_resolved_profile().record(), "source": "builtin"},
            "model_choice": {"model": "opus", "source": "builtin", "effort": None},
            "llm_model": {"model_id": "model-84f4b69e-12a7-5fd7-b665-a9b7d01568eb", "provider_id": BUILTIN_PROVIDER.id,
                          "name": "opus", "protocol": "anthropic-messages", "path": "direct"},
            "pricing": {"builtin_prices_as_of": PRICES_AS_OF, "cost_source": "runtime", "rule": "runtime_reported"},
            "settings_sources": {"harness": "builtin", "profile": "builtin", "effort": "builtin", "env": {},
                                 "run_budget_usd": "builtin"},
        }


class TestStoredRows:
    def test_an_unusable_stored_value_is_ignored(self) -> None:
        values = LayerValues.from_row({
            "scope": "system", "harness_prompt": "\n\n  Mine.\n", "profile": {"id": "agent-x"},
            "env": [{"key": "lang", "value": "x"}], "run_budget_usd": -1,
        })
        assert values == LayerValues(harness_prompt="  Mine.")

    def test_a_null_env_value_unsets_except_at_the_system_layer(self) -> None:
        row = {"env": [{"key": "TZ", "value": None}]}
        assert LayerValues.from_row({**row, "scope": "role", "role": "worker"}).env == (("TZ", None),)
        assert LayerValues.from_row({**row, "scope": "system"}).env == ()

    def test_unreadable_layers_give_the_builtin_settings_with_the_reason(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from looper.db import agent_setting_layers

        async def _down(*_: Any, **__: Any) -> list[dict[str, Any]]:
            raise ConnectionError("database is down")

        monkeypatch.setattr(agent_setting_layers, "list_layers", _down)
        settings = asyncio.run(agent_settings.load_agent_settings("worker", "proj-a"))
        assert settings == _builtin_settings() and settings.error and "ConnectionError" in settings.error


# --- Validation ---


class TestValidation:
    @pytest.mark.parametrize("name", ["opus", "sonnet", "claude-opus-4-5-20251101", "opus[1m]", "us.anthropic.x:0"])
    def test_model_names(self, name: str) -> None:
        assert agent_settings.model_name(name) == name

    @pytest.mark.parametrize("name", ["--dangerously-skip-permissions", "-x", "two words", "a" * 201, 5])
    def test_bad_model_names(self, name: Any) -> None:
        with pytest.raises(SettingsError):
            agent_settings.model_name(name)

    @pytest.mark.parametrize("key", ["ANTHROPIC_API_KEY", "GH_TOKEN", "CLIENT_SECRET", "DB_PASSWORD",
                                     "AWS_CREDENTIALS", "KEY"])
    def test_credential_like_names_are_refused(self, key: str) -> None:
        with pytest.raises(SettingsError, match="secrets do not belong"):
            agent_settings.environment([{"key": key, "value": "v"}])

    @pytest.mark.parametrize(("scope", "role"), [(Layer.SYSTEM, None), (Layer.ROLE, AgentType.WORKER),
                                                 (Layer.PROJECT, None), (Layer.ROLE_PROJECT, AgentType.PLANNER)])
    def test_the_agent_teams_variable_is_refused_in_every_layer_but_a_stored_one_still_loads(
        self, scope: Layer, role: AgentType | None,
    ) -> None:
        env = [{"key": "LANG", "value": "C"}, {"key": "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS", "value": "1"}]
        with pytest.raises(SettingsError, match="Agent Profile's agent teams switch"):
            agent_settings.layer_update({"env": env}, scope, role)
        # A layer stored before the switch keeps its other variables; a run removes this one (runtimes.claude_code).
        stored = LayerValues.from_row({"scope": scope.value, "env": env})
        assert stored.env == (("LANG", "C"), ("CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS", "1"))

    @pytest.mark.parametrize("raw", [
        {"LANG": "C"}, [["LANG", "C"]], [{"key": "LANG"}], [{"key": "LANG", "value": 1}],
        [{"key": "LANG", "value": "a\x00b"}], [{"key": "LANG", "value": "x", "extra": 1}],
        [{"key": "LANG", "value": "a"}, {"key": "LANG", "value": "b"}], [{"key": "LANG", "value": None}],
    ])
    def test_malformed_environments(self, raw: Any) -> None:
        with pytest.raises(SettingsError):
            agent_settings.environment(raw)


# --- The settings API (an in-memory layer table) ---


# The registered profiles of the stand-in table, by id.
PROFILES = {profile.id: profile for profile in (BUILTIN_PROFILE, _profile("sonnet", effort="high"), _profile("haiku"),
                                                _profile("opus[1m]"))}


class _Layers:
    """An in-memory stand-in for ``agent_setting_layers``, with one project, ``proj-a``, and ``PROFILES``."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str | None, str | None], dict[str, Any]] = {}
        self.writes = 0

    async def list_layers(self, project_id: str | None = None, **_: Any) -> list[dict[str, Any]]:
        return [{"scope": s, "role": r, "project_id": p, **values,
                 "profile": _row(PROFILES[values["profile_id"]]) if values["profile_id"] else None}
                for (s, r, p), values in self.rows.items() if p in (None, project_id)]

    async def put_layer(self, scope: str, role: str | None, project_id: str | None, values: dict[str, Any],
                        **_: Any) -> None:
        self.writes += 1
        row = self.rows.setdefault((scope, role, project_id), {
            "harness_prompt": None, "profile_id": None, "env": [], "run_budget_usd": None, "max_concurrency": None,
            "boundaries": None})
        row.update({k: (list(v or []) if k == "env" else v) for k, v in values.items()})
        if not any(row.values()):
            del self.rows[(scope, role, project_id)]


@pytest.fixture
def layers(monkeypatch: pytest.MonkeyPatch) -> _Layers:
    from looper.db import agent_setting_layers, model_use_profiles, profile_registry, projects

    table = _Layers()
    monkeypatch.setattr(agent_setting_layers, "list_layers", table.list_layers)
    monkeypatch.setattr(agent_setting_layers, "put_layer", table.put_layer)

    async def no_pins(**_: Any) -> dict[str, str]:
        return {}

    monkeypatch.setattr(model_use_profiles, "selections", no_pins)

    async def get_profile(profile_id: str, **_: Any) -> dict[str, Any] | None:
        return _row(PROFILES[profile_id]) if profile_id in PROFILES else None

    monkeypatch.setattr(profile_registry, "get_profile", get_profile)

    async def get_project(project_id: str, **_: Any) -> dict[str, Any] | None:
        return {"id": project_id} if project_id == "proj-a" else None

    monkeypatch.setattr(projects, "get_project", get_project)
    return table


class _Writer:
    def __init__(self) -> None:
        self.data = b""

    def write(self, data: bytes) -> None:
        self.data += data

    async def drain(self) -> None:
        pass


def _call(method: str, path: str, body: Any = None, *, router: Any = None, pool: Any = None) -> tuple[int, Any]:
    import tempfile
    from pathlib import Path

    server = AgentHTTPServer(web_adapter=SimpleNamespace(), supervisor=SimpleNamespace(),
                             task_router=router or TaskRouter(runtime_root=Path(tempfile.mkdtemp())), worker_pool=pool)
    from looper.agents.api_v1 import OPERATOR
    from looper.agents.ops.clients import ClientOps
    from tests.test_catalog_db import _global_settings_request

    method, path, body = _global_settings_request(method, path, body)
    raw = body if isinstance(body, bytes) else (b"" if body is None else json.dumps(body).encode())
    writer = _Writer()
    v1 = path.startswith(("/api/v1/roles/", "/api/v1/agent_settings/", "/api/v1/project_agent_settings/"))
    if v1:
        server._client_ops = ClientOps(SimpleNamespace())
        asyncio.run(server._handle_v1(method, path, {}, {}, raw, writer, OPERATOR))
    else:
        asyncio.run(server._route_api(method, path, {}, raw, writer))
    head, _, payload = writer.data.partition(b"\r\n\r\n")
    answer = json.loads(payload)
    if v1:
        answer = answer["result"] if answer["status"] == "ok" else {"error": answer["error"]["message"]}
    return int(head.split()[1]), answer


UNSET = {"harness_prompt": None, "profile_id": None, "env": [], "run_budget_usd": None, "max_concurrency": None,
         "boundaries": None}


def _now(profile: AgentProfile, source: str) -> dict[str, Any]:
    """An effective view's profile."""
    return {"value": {"profile_id": profile.id, "name": profile.name, "model": profile.model, "effort": profile.effort,
                      "runtime": "claude-code", "provider": "claude-subscription"}, "source": source}


class TestSettingsApi:
    def test_get_shows_the_builtin_defaults(self, layers: _Layers) -> None:
        status, body = _call("GET", "/api/agent-settings")
        assert status == 200
        assert body["limits"]["builtin_harness_prompt"] == DEFAULT_HARNESS_PROMPT
        assert body["system"]["values"] == UNSET and set(body["roles"]) == {r.value for r in agent_settings.GLOBAL_ROLES}
        for role, view in (("", body["system"]), *body["roles"].items()):
            effective = view["effective"]
            assert effective["harness_prompt"] == {"value": DEFAULT_HARNESS_PROMPT, "source": "builtin"}
            assert effective["profile"] == _now(builtin_profile(role), "builtin")
            effort = {"value": "high", "source": "profile"} if role == "advisor" else {"value": None, "source": "builtin"}
            assert (effective["effort"], effective["env"]) == (effort, [])

    def test_each_page_edits_its_layer_and_shows_what_applies(self, layers: _Layers) -> None:
        sonnet, haiku, opus_1m = PROFILES["agent-sonnet"], PROFILES["agent-haiku"], PROFILES["agent-opus[1m]"]
        status, body = _call("PUT", "/api/agent-settings/system", {
            "harness_prompt": "\nBe careful.\n", "profile_id": sonnet.id, "env": [{"key": "TZ", "value": "UTC"}]})
        assert status == 200 and body["system"]["values"] == {
            "harness_prompt": "Be careful.", "profile_id": sonnet.id, "env": [{"key": "TZ", "value": "UTC"}],
            "run_budget_usd": None, "max_concurrency": None, "boundaries": None}
        status, body = _call("PUT", "/api/agent-settings/roles/worker", {"profile_id": haiku.id, "run_budget_usd": 2})
        assert status == 200
        worker = body["roles"]["worker"]["effective"]
        assert (worker["profile"], worker["run_budget_usd"]) == (_now(haiku, "role"), {"value": 2.0, "source": "role"})
        assert worker["harness_prompt"] == {"value": "Be careful.", "source": "system"}
        assert worker["effort"] == {"value": None, "source": "builtin"}  # haiku's: none
        assert body["roles"]["planner"]["effective"]["profile"] == _now(sonnet, "system")
        assert body["roles"]["planner"]["effective"]["effort"] == {"value": "high", "source": "profile"}

        status, body = _call("PUT", "/api/projects/proj-a/agent-settings", {"profile_id": opus_1m.id, "env": [
            {"key": "TZ", "value": None}]})
        assert status == 200 and body["project"]["values"]["profile_id"] == opus_1m.id
        status, body = _call("PUT", "/api/projects/proj-a/agent-settings/roles/worker", {"harness_prompt": "W."})
        assert status == 200 and body["roles"]["worker"]["values"]["harness_prompt"] == "W."
        planner, worker, reviewer = (body["roles"][r]["effective"] for r in TASK_ROLES)
        assert planner["profile"] == _now(opus_1m, "project") and planner["env"] == []
        assert worker["harness_prompt"] == {"value": "W.", "source": "role_project"}
        assert reviewer["harness_prompt"] == {"value": "W.", "source": "role_project", "from_role": "worker"}
        assert _call("GET", "/api/projects/proj-a/agent-settings")[1] == body

    def test_an_empty_value_or_the_builtin_text_unsets(self, layers: _Layers) -> None:
        _call("PUT", "/api/agent-settings/system", {"harness_prompt": "Mine.", "profile_id": "agent-sonnet",
                                                    "run_budget_usd": 1})
        status, body = _call("PUT", "/api/agent-settings/system", {"profile_id": "", "run_budget_usd": None,
                                                                   "harness_prompt": DEFAULT_HARNESS_PROMPT})
        assert status == 200 and body["system"]["values"] == UNSET
        assert layers.rows == {}  # a layer with nothing set has no row
        # At the role layer, the built-in text is a value of its own.
        _call("PUT", "/api/agent-settings/roles/manager", {"harness_prompt": DEFAULT_HARNESS_PROMPT})
        assert layers.rows[("role", "manager", None)]["harness_prompt"] == DEFAULT_HARNESS_PROMPT

    @pytest.mark.parametrize(("path", "body", "status", "message"), [
        ("/api/agent-settings/system", {"harness_prompt": "x" * 20_001}, 400, "at most 20000"),
        ("/api/agent-settings/system", {"model": "sonnet"}, 400, "declared schema"),
        ("/api/agent-settings/system", {"profile_id": "agent-nowhere"}, 400, "no Agent Profile 'agent-nowhere'"),
        ("/api/agent-settings/system", {"profile_id": 5}, 400, "declared schema"),
        # The effort is the Agent Profile's: a layer refuses one, valid or not, with or without a profile.
        ("/api/agent-settings/system", {"effort": "high"}, 400, "declared schema"),
        ("/api/agent-settings/roles/worker", {"effort": None}, 400, "declared schema"),
        ("/api/projects/proj-a/agent-settings/roles/worker", {"effort": "low"}, 400,
         "declared schema"),
        ("/api/agent-settings/system", {"env": [{"key": "GITHUB_TOKEN", "value": "x"}]}, 400, "secrets"),
        ("/api/agent-settings/system", {"env": [{"key": "TZ", "value": None}]}, 400, "at most 4000"),
        ("/api/agent-settings/system", {"run_budget_usd": 0}, 400, "more than 0"),
        ("/api/agent-settings/system", {"profile_id": "agent-sonnet", "effort": "high"}, 400, "declared schema"),
        ("/api/agent-settings/system", {"default_model": "sonnet"}, 400, "declared schema"),
        ("/api/agent-settings/system", {}, 400, "at least one"),
        ("/api/agent-settings/system", b"not json", 400, "body must be a JSON object"),
        ("/api/agent-settings/roles/boss", {"profile_id": "agent-sonnet"}, 400, "declared schema"),
        ("/api/projects/proj-a/agent-settings/roles/manager", {"profile_id": "agent-sonnet"}, 400, "declared schema"),
        ("/api/projects/proj-zzz/agent-settings", {"profile_id": "agent-sonnet"}, 404, "not found"),
        # Concurrency is per task: only the Workers' and the Reviewers' role layers take a limit, the default for
        # every task; a project, a role in a project and the Planner have none.
        *[(path, {"max_concurrency": 2}, 400, "concurrency is per task") for path in (
            "/api/agent-settings/system", "/api/agent-settings/roles/manager", "/api/agent-settings/roles/planner",
            "/api/projects/proj-a/agent-settings", "/api/projects/proj-a/agent-settings/roles/planner",
            "/api/projects/proj-a/agent-settings/roles/worker", "/api/projects/proj-a/agent-settings/roles/reviewer")],
        ("/api/agent-settings/roles/worker", {"max_concurrency": 0}, 400, "from 1 to 64"),
        ("/api/agent-settings/roles/worker", {"max_concurrency": 65}, 400, "from 1 to 64"),
        ("/api/agent-settings/roles/worker", {"max_concurrency": 2.5}, 400, "declared schema"),
        ("/api/agent-settings/roles/worker", {"max_concurrency": "3"}, 400, "from 1 to 64"),
        ("/api/agent-settings/roles/reviewer", {"max_concurrency": True}, 400, "declared schema"),
    ])
    def test_refused_updates_change_nothing(
        self, layers: _Layers, path: str, body: Any, status: int, message: str,
    ) -> None:
        answer_status, answer = _call("PUT", path, body)
        assert answer_status == status and message in answer["error"]
        assert layers.writes == 0
        assert _call("GET", "/api/projects/proj-zzz/agent-settings")[0] == 404


class TestConcurrencyLimits:
    """``max_concurrency`` is per task: a task's Workers or Reviewers run at most its own limit at once, else the role
    layer's (the default for every task), else the built-in one; nothing else counts."""

    @pytest.mark.parametrize(("rows", "worker", "reviewer"), [
        ([], (16, Layer.BUILTIN), (8, Layer.BUILTIN)),
        ([{"scope": "role", "role": "worker", "max_concurrency": 4}], (4, Layer.ROLE), (8, Layer.BUILTIN)),
        ([{"scope": "task", "role": "reviewer", "max_concurrency": 1}], (16, Layer.BUILTIN), (1, Layer.TASK)),
        # The task's own wins over the default, above it or below it: nothing caps it.
        ([{"scope": "role", "role": "worker", "max_concurrency": 4},
          {"scope": "task", "role": "worker", "max_concurrency": 32}], (32, Layer.TASK), (8, Layer.BUILTIN)),
        ([{"scope": "role", "role": "reviewer", "max_concurrency": 6},
          {"scope": "task", "role": "reviewer", "max_concurrency": 2}], (16, Layer.BUILTIN), (2, Layer.TASK)),
        # A project's, a role's in a project or the Planner's stored before the upgrade counts for nothing.
        ([{"scope": "role_project", "role": "worker", "project_id": "proj-a", "max_concurrency": 2},
          {"scope": "role", "role": "planner", "max_concurrency": 3}], (16, Layer.BUILTIN), (8, Layer.BUILTIN)),
    ])
    def test_a_tasks_limit_is_its_own_else_the_role_layers_else_the_builtin_one(
        self, rows: list[dict[str, Any]], worker: tuple[int, Layer], reviewer: tuple[int, Layer],
    ) -> None:
        layers = index_layers(rows, "proj-a")
        assert resolve_task_concurrency(AgentType.WORKER, layers) == Concurrency(*worker)
        assert resolve_task_concurrency(AgentType.REVIEWER, layers) == Concurrency(*reviewer)

    def test_a_tasks_view_gives_the_planner_no_limit_and_a_worker_its_own_and_the_default(self) -> None:
        layers = index_layers([{"scope": "role", "role": "worker", "max_concurrency": 4},
                               {"scope": "task", "role": "worker", "max_concurrency": 9}], "proj-a")
        view = task_agents_view(layers, "proj-a")
        assert "concurrency" not in view["planner"]
        assert view["worker"]["concurrency"] == {"value": 9, "source": "task", "task": 9,
                                                 "default": {"value": 4, "source": "role"}}
        assert view["reviewer"]["concurrency"] == {"value": 8, "source": "builtin", "task": None,
                                                   "default": {"value": 8, "source": "builtin"}}

    def test_the_workers_and_reviewers_role_layers_set_the_default_and_nothing_else_shows_one(
        self, layers: _Layers,
    ) -> None:
        body = _call("GET", "/api/agent-settings")[1]
        assert {role: body["roles"][role]["effective"].get("max_concurrency") for role in TASK_ROLES} == {
            "planner": None, "worker": {"value": 16, "source": "builtin"},
            "reviewer": {"value": 8, "source": "builtin"}}
        assert "max_concurrency" not in body["roles"]["manager"]["effective"]
        assert "max_concurrency" not in body["system"]["effective"]

        status, body = _call("PUT", "/api/agent-settings/roles/worker", {"max_concurrency": 3})
        assert status == 200 and body["roles"]["worker"]["values"]["max_concurrency"] == 3
        assert body["roles"]["worker"]["effective"]["max_concurrency"] == {"value": 3, "source": "role"}
        # A project shows none: it has no limits.
        body = _call("GET", "/api/projects/proj-a/agent-settings")[1]
        assert all("max_concurrency" not in body["roles"][role]["effective"] for role in TASK_ROLES)
        # Cleared, the default is the built-in one again.
        body = _call("PUT", "/api/agent-settings/roles/worker", {"max_concurrency": None})[1]
        assert body["roles"]["worker"]["effective"]["max_concurrency"] == {"value": 16, "source": "builtin"}
        assert ("role", "worker", None) not in layers.rows

    @pytest.mark.parametrize(("path", "body", "rechecked"), [
        ("/api/agent-settings/roles/worker", {"max_concurrency": 4}, True),
        ("/api/agent-settings/roles/reviewer", {"max_concurrency": None}, True),
        ("/api/agent-settings/roles/worker", {"run_budget_usd": 1}, False),
        ("/api/agent-settings/roles/worker", {"max_concurrency": 0}, False),  # refused: nothing changed
        ("/api/agent-settings/roles/planner", {"max_concurrency": 3}, False),  # refused: the Planner has none
    ])
    def test_a_changed_limit_tells_the_pool_to_start_what_it_allows(
        self, layers: _Layers, path: str, body: dict[str, Any], rechecked: bool,
    ) -> None:
        from unittest.mock import AsyncMock

        pool = SimpleNamespace(recheck=AsyncMock())
        _call("PUT", path, body, pool=pool)
        assert pool.recheck.await_count == (1 if rechecked else 0)


class TestMovedFields:
    @pytest.mark.parametrize("field", ["harness_prompt", "model", "max_concurrency"])
    def test_a_role_config_refuses_its_old_settings(self, monkeypatch: pytest.MonkeyPatch, field: str) -> None:
        from looper.db import role_configs

        updates: list[Any] = []

        async def set_config(*args: Any, **_: Any) -> dict[str, Any]:
            updates.append(args)
            return {}

        monkeypatch.setattr(role_configs, "set_config", set_config)
        status, body = _call("PUT", "/api/roles/worker", {field: "x", "system_prompt": "y"})
        assert status == 400 and "agent_settings.update_role" in body["error"] and updates == []


@pytest.mark.parametrize("layer", ["SYSTEM", "PROJECT"])
def test_a_default_that_declares_no_shapes_still_runs_the_processor(layer: str) -> None:
    """The common installation: Claude Code (or any runtime without declared result shapes) as the shared or the
    project default, no profile of the processor's own. Nothing is refused and nothing raises."""
    from looper.agents.agent_settings import BUILTIN_PROFILE, AgentSettings, AgentType, Layer, _inherited_processor_problem
    from looper.agents.runtimes import ADAPTERS

    assert ADAPTERS[BUILTIN_PROFILE.runtime.type].result_shapes is None
    settings = AgentSettings(profile=BUILTIN_PROFILE, profile_source=Layer[layer])
    assert _inherited_processor_problem(AgentType.PROCESSOR, settings) is None


def test_shared_defaults_save_returns_warning_for_no_tools_uses_instead_of_blocking(monkeypatch: pytest.MonkeyPatch) -> None:
    """Non-Claude shared defaults (lacking NO_TOOLS) save cleanly and surface a typed warning for processor.*."""
    import asyncio
    from unittest.mock import AsyncMock
    from dataclasses import replace
    from looper.agents import agent_settings, model_uses
    from looper.db import agent_setting_layers, model_use_profiles, profile_registry

    base = _profile("gpt-5")
    codex_profile = replace(
        base,
        id="agent-codex",
        name="codex/gpt-5",
        runtime=replace(base.runtime, id="rt-codex", name="codex", type="codex", capabilities=frozenset()),
        effort=None,
    )
    fake_layers: list[dict[str, Any]] = []

    monkeypatch.setattr(profile_registry, "get_profile", AsyncMock(return_value={"id": "agent-codex"}))
    monkeypatch.setattr(model_uses, "_parse_profile", lambda _row: codex_profile)
    monkeypatch.setattr(agent_setting_layers, "list_layers", AsyncMock(side_effect=lambda _pid: list(fake_layers)))
    monkeypatch.setattr(model_use_profiles, "selections", AsyncMock(return_value={}))

    warnings = asyncio.run(agent_settings._system_use_warnings({"profile_id": "agent-codex"}))
    assert len(warnings) == 1
    assert warnings[0]["reason"] == agent_settings.DEFAULT_CANNOT_RUN_USES_REASON
    assert "processor.subscription" in warnings[0]["message"]
    assert warnings[0]["fixes"]

    # Once processor has its own role profile, no warning is produced.
    monkeypatch.setattr(
        agent_settings,
        "index_layers",
        lambda _rows, _pid: {(Layer.ROLE, AgentType.PROCESSOR): LayerValues(profile=BUILTIN_PROFILE)},
    )
    assert asyncio.run(agent_settings._system_use_warnings({"profile_id": "agent-codex"})) == []
