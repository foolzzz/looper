# RFC 0001: Model Uses Are Configurable

- **Status:** Accepted
- **Date:** 2026-12-05

## 1. Rule and Model-Use Categories

Every product-path model invocation in Looper MUST be registered as a use point in `looper.agents.model_uses.REGISTRY` (`looper/agents/model_uses.py`).

Registered use points fall into two categories with distinct configuration scopes:

### (a) Built-in use points

Built-in use points are the model calls that drive Looper's own operation: `manager`, `manager.background`, `manager.handoff`, `background_model`, `chat_router`, `planner`, `worker`, `reviewer`, `consult`, `explorer`, `task_manager`, `processor.subscription`, `processor.extraction`, `processor.intent_recognition`, `processor.leads_backfill`, `leads_check`, `outbound_check`, `memory_draft`, `memory_retro`, `specialist_memory_distill`, and `gate` (21 use points).

All configurability requirements in this RFC apply to every built-in use point:

- An operator MUST be able to switch every built-in use point (subject only to the explicit non-switchable exceptions in Section 4) to any compatible Agent Profile on any supported runtime (including Claude Code, DSH, Codex, Pi, OMP, Grok, and the in-process API runtime).
- Global configuration MUST work through `model_uses.set` and `model_uses.clear` (HTTP v1 API and generated `loopercli model-uses set/clear` commands) and through the dashboard **Settings → Model uses** page.
- **Settings → Model uses** MUST show each use point's effective Agent Profile, source layer (`builtin`, `system`, `role`, or follows target), compatibility list, fallback chain, and any active static problem or advisory warning.

### (b) Platform-feature use points

Platform-feature use points are optional platform capabilities that users enable and configure per task rather than core system plumbing. Today this category consists of `advisor` and its companion request validator `advice_check` (2 use points):

- **Why `advice_check` belongs with `advisor`:** In `looper/agents/advisor.py`, every advisor consult passes through format validation, code linting, and the `advice_check` judge before an `advisor` round may run; `advice_check` is never invoked outside an `advisor` consult. Grouping `advice_check` in category (b) keeps its configuration lifecycle aligned with `advisor` while preserving a separate use id so a lighter judge profile can be selected independently of the advisor profile.
- **Task-layer configuration:** Platform-feature use points are configured at the **task layer** and are visible and editable on the **Task** page. Global (`role` / `system`) and `project` layers serve as fallback defaults for pre-upgrade `NULL` tasks, stored `defaulted` rows, and `advice_check` (and as the suggested default shown during Planner initialization); the UI MUST label which layer supplied the active profile.
- **Planner initialization and user precedence:** For each task, the task's Planner selects and writes the initial task-layer `advisor` profile during planning initialization. The user may change that selection on the task at any time afterward; a user-set value ALWAYS takes precedence, and the Planner MUST NOT overwrite a user selection. The UI MUST distinguish `planner-initialized` from `user-set` (and from inherited `project` / `role` / `builtin` defaults when unset).
- **Default behavior when unset:** For new tasks in projects with `advisor` enabled, if neither the user nor the Planner selects an advisor profile before the plan is saved, the task transitions to `off` (`not_chosen` / `incompatible`) and consults are refused (`advisor_off`) until the Planner or user picks a profile. Pre-upgrade tasks (`advisor_profile_state IS NULL`) keep their legacy `role` → built-in chain (`claude-code/fable-5-2`, effort `high`), and `advice_check` defaults to `role` → `claude-code/sonnet-5-5` unless overridden per task. Projects with `advisor` off stay unchanged.

## 2. Prohibitions

The following are prohibited in product execution paths (`looper/`):

1. **Hardcoding a model name or runtime** at a call site instead of resolving through an Agent Profile.
2. **Bypassing Agent Profile resolution** to invoke an LLM provider SDK (`anthropic`, `openai`), an HTTP model endpoint, or a runtime CLI directly.
3. **Silent fallback** to a different runtime, provider account, or model. Every fallback — including a model-only fallback within the same runtime and provider — MUST be explicit, visible in `model_uses.list` and **Settings → Model uses**, and recorded with typed metadata (`looper/agents/fallback_policy.py`: `describe()`, `event()`). Separately, the `model_uses.cross_runtime_fallback` switch (`allow` or `refuse`, failing closed when unreadable or invalid) governs the **runtime/provider boundary** (`fallback_policy.crosses()`: a change in `AgentProfile.runtime.type` or `AgentProfile.provider.id`, or an unresolved provider binding, plus unreadable-settings fallback to the built-in default via `unreadable_settings()`); it does not block a same-runtime, same-provider model fallback, which still MUST remain explicit, visible, and typed.
4. **Adding a model call without registering its use point** in `looper.agents.model_uses.REGISTRY` (or mapping it to an existing registered use point).

## 3. Defaults

Configurability MUST NOT change defaults.

- An installation that does not configure a new setting or use point keeps its existing behavior, prompts, tool lists, and launch command lines unchanged.
- Any intentional change to a built-in default Agent Profile MUST be proposed and reviewed explicitly and documented in the release notes.

## 4. Follows-Type Use Points and Non-Switchable Exceptions

Use points that currently carry a `follows` relationship (`manager.background`, `manager.handoff`, `consult`, `gate`) MUST also support independent configuration unless they satisfy the strict exception criteria below.

- When a follows-type use point has no independent override set, it follows its parent target and **Settings → Model uses** MUST display `follows <target>`.
- **Criteria for a non-switchable exception:** A use point may be declared non-switchable ONLY when running it on an independent profile is structurally impossible or contradictory for that turn's lifecycle — specifically when the turn MUST execute inside an already-open resident session's in-flight context immediately before that session closes, so starting a different profile would destroy the state the turn exists to hand off.
- Every non-switchable use point MUST:
  1. Be refused by `model_uses.set` and `model_uses.clear` with a typed reason code (`follows_other_use`, `requires_previous_session_author`, or `catalog_bound`) and surface that typed reason in **Settings → Model uses**; and
  2. Be listed in the Non-Switchable Exceptions table below with an explicit rationale.

### Non-Switchable Exceptions

| Use ID | Follows | Typed Refusal Reason | Rationale |
| --- | --- | --- | --- |
| `manager.handoff` | `previous_session` | `requires_previous_session_author` | Executed as the closing turn of the outgoing resident Manager session immediately before switching to a new Agent Profile. It must run inside that outgoing session using the outgoing profile to preserve its in-flight conversation context; an independent profile cannot perform that handoff. |
| `background_model` | `active_profile_catalog` | `catalog_bound` | Runtime-internal side requests (titles, summaries, quick subagents) are dispatched by the active runtime using the `CatalogModel.background_model` field of the active Agent Profile's model catalog entry (falling back to the profile's own model when unset). It cannot be bound to an independent Agent Profile or runtime separately from its catalog row; configure it on the model's catalog entry in Settings → Providers / Models. |

`manager.background` (`follows manager`), `consult` (`follows seat`), and `gate` (`follows planner`) support independent per-use profile overrides (`setting_scope = use`).

## 5. Capability Matching

Every use point in `REGISTRY` declares its static requirements (`Requirement`: `NO_TOOLS`, `RESIDENT_SESSION`, `READ_ONLY_ENFORCED`, `CLAUDE_CODE_SANDBOX`, `NOT_GATEWAY_TRANSLATED`, plus the conditional `PLATFORM_TOOLS` requirement surfaced on `manager` by `assemble_use()` when `restricted_sessions_possible()` is true).

- `looper.agents.model_uses.incompatibilities()` evaluates a parsed candidate Agent Profile against role capabilities, use-point requirements, provider enablement, stored API-key presence, and spend-cap pricing, returning typed `Incompatibility` codes (`runtime_lacks_no_tools`, `runtime_lacks_resident_session`, `read_only_not_enforced`, `not_claude_code`, `sandbox_required_runtime_unsupported`, `gateway_translated`, `runtime_lacks_role_capabilities`, `runtime_excludes_role`, `runtime_unknown`, `provider_disabled`, `api_key_missing`, `price_blocks_cap`).
- `binding_invalid` is produced outside `incompatibilities()` by the catalog and save wrapper logic when a stored profile row fails to parse (`_parse_profile()` returning `None` in `looper/agents/model_uses.py::_compatible()` and `looper/agents/model_use_settings.py::_check_compatible()`), which marks the profile incompatible in the list and refuses saves with `400 invalid` (`reason: incompatible_profile`, `reasons: ["binding_invalid"]`).
- `restricted_sessions_unsupported` is deliberately kept out of `incompatibilities()` and produced by separate Manager advisory logic (`restricted_session_reason()`, `restricted_session_warning()`, and `manager_restricted_session_warning()` in `looper/agents/model_uses.py`, wired into `assemble_use()` and `model_use_settings._write()`): saving a Manager profile whose runtime lacks `LaunchMode.PLATFORM_TOOLS` is allowed with a typed warning rather than refused, while the hard refusal is enforced at launch when a restricted Manager session actually starts (`ManagerAgent._prepare_turn()` in `looper/agents/tiers/manager.py`).
- **Settings → Model uses** MUST render incompatible profiles as disabled choices alongside their typed incompatibility reason(s).
- `model_uses.set` MUST refuse profiles that fail `_check_compatible()` (`binding_invalid` or any `incompatibilities()` code) at save time (`400 invalid`, `reason: incompatible_profile`, `reasons: [...]`); Looper MUST NOT accept such an incompatible profile and defer failure to runtime.

## 6. Modes (Preset and Custom Profile Bundles)

A **mode** is a named assignment of Agent Profiles covering all **built-in use points** (category (a)). Switching modes lets an operator move the entire set of built-in use points in a single action and switch cleanly back without editing each use point one by one.

- **Built-in read-only modes:**
  - **`claude` mode (baseline):** The code-level built-in profile baseline (`BUILTIN_PROFILE` and `BUILTIN_ROLE_PROFILES` in `looper/agents/profile_registry.py`, pinned in `tests/test_model_uses.py::_BUILTIN`). Individual installations may still hold their own global `system` or `role` overrides; the appendix below records only the repository's built-in baseline, never any installation-specific configuration.
  - **`deepseek` mode:** All built-in use points run `DeepSeek-V4.1-Flash` (`dsh/deepseek-flash`, model `deepseek-flash[1m]` or `deepseek-flash`) through the **DSH** runtime (`dsh`, ACP or runner adapter) with complete effective four-field pricing (catalog overrides or Looper's `BUILTIN_PRICES["deepseek-flash"]`) so spend-cap validation (`price_blocks_cap`) passes on every no-tools, spawned, explorer, and consult use point. When no `dsh/deepseek-flash` Agent Profile exists yet, switching to `deepseek` mode atomically materializes it from a registered `dsh` runtime (`rt-dsh`) and a unique enabled `anthropic-messages` API-key `deepseek-flash` / `deepseek-flash[1m]` model on `https://api.deepseek.com/anthropic` with a stored API key.
  - **`deepseek-ark` mode:** All built-in use points run `DeepSeek-V4.1-Flash` (`dsh/deepseek-ark`, e.g., `deepseek-v4.1-flash-1214` or `deepseek-v4.1-flash`) through the **DSH** runtime (`dsh`, native `llm-pi-ai` `openai-chat` / `openai-completions` transport) against a non-official OpenAI-compatible DeepSeek endpoint such as Volcengine Ark / Ark Coding Plan, with complete effective four-field pricing (catalog overrides or Looper's built-in DeepSeek Flash pricing). When no `dsh/deepseek-ark` Agent Profile exists yet, switching to `deepseek-ark` mode atomically materializes it from a registered `dsh` runtime (`rt-dsh`) and a unique enabled `openai-chat` API-key DeepSeek Flash model (preferring a unique Ark-named provider/endpoint when multiple non-official OpenAI-compatible providers exist) with a stored API key.
  - **`gemini` mode:** All built-in use points run tier-matched Gemini 4 models on the **Agy** runtime (`agy`) over its ACP v1 stdio channel and resident session engine: `agy/gemini-4-neon-high` for high-reasoning core roles (`manager`, `planner`, `worker`, `reviewer`, and global default `advisor`, keeping `worker` and `reviewer` identical so `consult` passes), `agy/gemini-4-carbon-high` for mid-tier roles (`explorer`, `task_manager`, `advice_check`, `outbound_check`, `memory_draft`, `memory_retro`, `specialist_memory_distill`), and `agy/gemini-4-hydrogen-medium` for high-throughput no-tools classification/extraction roles (`chat_router`, `leads_check`, `processor.*`). When any of the three canonical `agy/gemini-4-*` models or profiles is missing (or `rt-agy`'s stored capabilities are stale), switching to `gemini` mode atomically refreshes `rt-agy` capabilities, materializes the missing models on the unique enabled `agy-login` OAuth provider with complete four-field `0.0` pricing, and creates the missing profiles before applying all assignments.
- **Custom modes:** Operators MUST be able to create, save, edit, delete, and switch to custom modes (custom profile assignments over built-in use points). Built-in modes (`claude`, `deepseek`, `deepseek-ark`, `gemini`) are read-only and cannot be edited or deleted (operators may clone them into a custom mode).
- **Whole-group switching contract:** Switching to a mode validates every target built-in use point for compatibility before applying, surfaces side-effect acknowledgements (such as `INVALIDATES_SUBSCRIPTIONS`) explicitly, applies all built-in assignments atomically, and supports switching back to `claude` mode or any other mode. Platform-feature use points (category (b)) retain their task-layer configuration unless the operator explicitly changes their fallback defaults.

## 7. Acceptance for `deepseek` Mode

Merging code or feature work for `deepseek` mode does **not** constitute acceptance. `deepseek` mode is accepted ONLY when all **Level 1** criteria below pass on a dedicated test installation.

### Test installation

Run acceptance on a separate, isolated test installation with its own runtime root, disposable database, and dedicated port, with no real external messaging channels attached.

Because switching to `deepseek` mode assigns only the **built-in use points** (category (a); Section 6) and leaves platform-feature use points unchanged, the acceptance installation MUST also explicitly configure `advisor` and `advice_check` to DeepSeek profiles (via their task-layer or global role fallback settings) so that Level 1 items (a), (c), and (e) exercise DeepSeek across all model uses with zero non-DeepSeek invocations.

### Level 1 — Operational readiness ("runs cleanly")

All six items (a)–(f) MUST pass:

- **(a) Startup, health, and configuration surface:** The test installation starts cleanly, passes its health check, and **Settings → Model uses** displays DeepSeek profiles across all model uses with zero active problems.
- **(b) Complete end-to-end task run:** One full task completes end-to-end — conversation creates the task → Planner plans → Worker executes → Reviewer reviews → completion turn — including at least one user gate and one `consult` round.
- **(c) Every `NO_TOOLS` use point:** At least one real, successful model call for each `NO_TOOLS` use point: all four `processor.*` uses (`processor.subscription`, `processor.extraction`, `processor.intent_recognition`, `processor.leads_backfill`), `leads_check`, `advice_check`, `outbound_check`, `memory_draft`, `memory_retro`, `specialist_memory_distill`, `chat_router`, and `advisor`.
- **(d) Specialized execution roles:** At least one real, successful invocation each for `explorer` and `task_manager`.
- **(e) Zero non-DeepSeek invocations:** Every recorded `llm_records` entry reports an actual DeepSeek model, including implicit side-channel requests such as `CatalogModel.background_model`; the count of non-DeepSeek LLM records MUST be **0**.
- **(f) 24-hour soak stability:** Continuous operation for 24 hours with no crashes and no stuck steps.

### Level 2 — Quality, cost, latency, and reliability

Evaluated **only after** Level 1 passes in full:

- **Quality:** Pass rate of the existing evaluation suites (`evals/`) under `deepseek` mode compared against `claude` mode.
- **Cost:** Spend under `deepseek` mode compared against `claude` mode.
- **Latency:** Turn and task latency distribution.
- **Reliability:** Failure rate and retry rate.

## 8. Scope: Product Paths vs. Evals, Scripts, and Tests

- **Product execution paths (`looper/`):** Governed by `REGISTRY` and human code review against Section 9, backed by the bounded automated checks in Section 10. The static checks guard known launch seams, runtime command-builder references outside `looper/agents/runtimes/`, and imports of the two named provider SDKs (`anthropic`, `openai`), while review remains responsible for runtime internals, other SDKs or raw HTTP/CLI model calls, and dynamic dispatch forms that static scanning does not cover.
- **Non-product tooling (`evals/`, `scripts/`, `tests/`):** Model calls in evaluation harnesses, helper scripts, and tests are NOT `REGISTRY` use points, but they MUST accept a profile or model parameter (such as `--agent`, `--register-agent`, `--profile`, or `--model`) and MUST NOT hardcode model names or runtime-specific model assertions. Existing gaps in `evals/` are tracked in Section 11.

## 9. Development and Review Checklist

Both PR authors and reviewers MUST verify every applicable item when adding or changing a model invocation:

- [ ] **Registered:** The call maps to a use point in `looper.agents.model_uses.REGISTRY` with accurate `role`, `group`, `purpose`, `requires`, `follows`, and `side_effects`.
- [ ] **Categorized:** Built-in use points (category (a)) are globally switchable; platform-feature use points (category (b)) support task-layer configuration with explicit source-layer display.
- [ ] **Switchable:** Settable and clearable through `model_uses.set` and `model_uses.clear` (API and CLI), or documented in Section 4's Non-Switchable Exceptions table with a typed refusal reason.
- [ ] **Visible in UI:** Rendered in **Settings → Model uses** (effective profile, source layer, compatibility reasons, fallback chain, problems/warnings), with `web/src/components/model-uses.registry.generated.ts` regenerated via `scripts/generate_model_uses_web_fixture.py`.
- [ ] **No hardcoding or bypass:** No hardcoded model name or runtime; no direct LLM SDK or CLI invocation bypassing `AgentProfile` resolution and `Launch`.
- [ ] **No silent fallback:** Any fallback (including model-only fallback) is explicit, visible, and typed, and cross-runtime/cross-provider fallback is governed by `model_uses.cross_runtime_fallback`.
- [ ] **Capabilities declared:** `requires` and `incompatibilities()` prevent saving incompatible profiles instead of failing at runtime.
- [ ] **Defaults preserved:** Unconfigured installations keep existing behavior unchanged (or an intentional default change is documented for release notes).
- [ ] **Tests and gap table updated:** Enforcement tests pass (`tests/test_model_uses.py`, `tests/test_model_launch_ratchet.py`, `tests/test_model_use_launch_sites.py`, `web/src/components/model-uses.test.tsx`), and any closed gap is updated in Section 11 in the same PR.

## 10. Enforcement Tests

Four complementary test layers automate bounded structural checks for this RFC. They guard known seams and registration invariants against accidental drift; they do not prove that no unregistered model call can exist anywhere under `looper/`, so human review against Section 9 remains required for uncovered paths.

1. **Registry and partition tests (`tests/test_model_uses.py`, `tests/test_model_uses_db.py`, `tests/test_model_uses_set_db.py`):**
   - `test_every_agent_type_is_registered_or_listed_as_not_calling_a_model` guarantees every `AgentType` is either in `REGISTRY` or explicitly listed in `DOES_NOT_CALL_MODEL`.
   - `test_the_real_registry_partitions_into_switchable_and_derived_uses` verifies the exact partition between switchable (`model_uses.set`/`clear`) and `follows` use points.
   - `test_every_use_is_either_derived_or_reports_typed_incompatibility` and `test_an_unset_installation_keeps_todays_builtin_profile` pin typed incompatibility codes and built-in defaults.
2. **Frontend fixture drift and UI tests (`tests/test_model_uses.py`, `web/src/components/model-uses.test.tsx`):**
   - `test_the_generated_web_fixture_matches_the_real_registry` fails whenever `REGISTRY` changes without regenerating `web/src/components/model-uses.registry.generated.ts`.
   - `web/src/components/model-uses.test.tsx` verifies dashboard rendering, disabled incompatible profile options with typed reasons, and write controls.
3. **High-level model-launch seam ratchet (`tests/test_model_launch_ratchet.py`, `tests/model_launch_sites.py`, `tests/fixtures/model_launch_baseline.txt`):**
   - AST-scans `looper/` for calls to `load_agent_settings`, `fallback_settings`, `processor.run`, `spawn`, `run_child`, `model_call.call`, and `single_run.run_once`, failing on any unmapped call site or stale baseline entry.
4. **Lower-level launch, runtime-command, and SDK static check (`tests/test_model_use_launch_sites.py`):**
   - **What the static test guarantees:** Matching purely by AST structure (no substring heuristics and no scope/type analysis), the check guarantees only that every module under `looper/` whose AST references `Launch` defines the class, owns mapped/exempted launch sites, or is explicitly exempted in `TYPE_ONLY_LAUNCH_MODULES`, and checks `role` at registered call sites inside such modules — alongside per-site registration of `RuntimeAdapter` command-builder references (`consult_command`, `resident_command`, `operator_resident_command`, `run_command`, `steer_command`) outside `looper/agents/runtimes/` and direct imports of `anthropic` or `openai` (including `import_module` with a string literal).
   - **Module-level `Launch` boundary and registered call sites:** Any module under `looper/` whose AST references `Launch` (an import of `Launch`, `from looper.agents.agent_settings import *`, an attribute access `x.Launch`, the name `Launch`, `class Launch`, or `getattr(..., "Launch")`) MUST define the class, own registered/exempted `Launch` sites, or appear in `TYPE_ONLY_LAUNCH_MODULES` with a non-empty reason. In `TYPE_ONLY_LAUNCH_MODULES`, `from ... import Launch` is permitted only in annotation-only positions (module top-level under `from __future__ import annotations`, or direct statements inside top-level `if TYPE_CHECKING:`); runtime-scope imports fail with `runtime_launch_in_type_only_module`. Inside `Launch`-referencing modules, aliases, `x.Launch`, star imports of `agent_settings`, `getattr(..., "Launch")`, and non-call value uses of `Launch` fail as `indirect_launch_reference`; direct `Launch(...)` calls and `dataclasses.replace`/`copy.replace`/bare or import-aliased `replace`/`__replace__` calls setting `role=...` or unpacking `**kwargs` are scanned as `launch` sites requiring a valid `REGISTRY` mapping (with static `AgentType.<X>` arguments verified against those uses' roles) or a reasoned `EXEMPTIONS` entry. Field-only `replace` updates that leave `role` untouched stay allowed, and `replace(..., role=...)` calls on unrelated dataclasses in modules that do not reference `Launch` are not flagged.
   - **Role validation at construction:** The required keyword-only `use_id` selects the allowed roles derived from the registry. `Launch.__post_init__` validates the pair before preparing the launch. Direct and reflective constructors, `dataclasses.replace`, and Python 3.13's `copy.replace` all reach this check, including forwarded keyword arguments, aliases, partials, and calls from modules that never reference `Launch`. The static site registration still tracks which uses belong to each call site.
   - **Scope of enforcement:** This is an internal consistency check. Raw object allocation with `object.__new__`, field mutation with `object.__setattr__`, and pickle reconstruction can bypass construction. The command-builder scan skips `looper/agents/runtimes/`. The SDK scan covers direct `anthropic` and `openai` imports and literal `import_module` calls.
   - The test file includes positive controls, negative controls (including non-`Launch` modules updating another dataclass's `role` field via `replace` vs. the same call inside a `Launch`-referencing module, runtime-import, role-replace, indirect-reference, and per-error table-hygiene cases), and mutation verification.

## 11. Known Gaps

When a gap below is resolved, update this table in the same pull request.

| Gap | Impact | Tracking |
| --- | --- | --- |
| **Settings → Model uses inline write controls** | Previously read-only; operators could not switch use points directly from the page. | Closed on `main` ([#2147](https://github.com/foolzzz/looper/pull/2147); supersedes [#2146](https://github.com/foolzzz/looper/pull/2146)) |
| **Follows-type use points cannot be configured independently (`manager.background`, `consult`, `gate`)** | Previously refused with `follows_other_use`; `manager.background`, `consult`, and `gate` now support independent per-use profile pins (`model_use_profile_overrides`). (`manager.handoff` and `background_model` remain intentional exceptions per Section 4.) | Closed on `main` |
| **Processor use points share a single `processor` role layer** | Previously setting or clearing any one of `processor.subscription`, `processor.extraction`, `processor.intent_recognition`, or `processor.leads_backfill` changed all four together; each now supports an independent per-use pin (`model_use_profile_overrides`) falling back to the `processor` role layer when unset. | Closed ([#2288](https://github.com/foolzzz/looper/issues/2288)) |
| **`memory_retro` has no built-in default profile** | Previously `memory_retro` (`no_default=True`) refused to run until an operator assigned a profile; it now ships with built-in default `claude-code/sonnet-5-5` (`agent-claude-code-sonnet-5-5`) while remaining configurable on its role layer. | Closed ([#2289](https://github.com/foolzzz/looper/issues/2289)) |
| **Platform-feature (`advisor`, `advice_check`) task-layer configuration and Planner initialization** | Previously both roles resolved only from the global `role` layer with no task-layer UI, Planner initialization, or user-override precedence. `advisor` and `advice_check` now belong to `Group.PLATFORM_FEATURE`; new tasks in `advisor=on` projects initialize via `looper_task_advisor_init` or user selection (unset plans store `off` and refuse consults; pre-upgrade `NULL` tasks keep legacy fallback); Task Create, Task Agents, `tasks.advisor_profile`, and operator-only `advisor_project_default` are available. | Closed ([#2290](https://github.com/foolzzz/looper/issues/2290)) |
| **Mode definitions and whole-group mode switching (`claude`, `deepseek`, custom modes)** | Previously unavailable; operators now switch all built-in use points atomically between built-in `claude` and `deepseek` (`dsh/deepseek-flash`) modes, auto-materialize `dsh/deepseek-flash` on switch when ready, and create, clone, edit (re-applying active custom modes), delete, and export/import (v5) custom modes. | Closed ([#2178](https://github.com/foolzzz/looper/pull/2178)) |
| **Explicit profile choice while a model mode is active** | Explicit choices stay allowed by default with outside-mode attribution recorded by exact `use_id` and source (`operator`, `user`, `planner`, `role`) on run records and dashboard views; per-mode `strict` mode refuses and records out-of-mode agent choices across tool and launch entry points while keeping direct operator/user overrides allowed and marked. | Closed ([#2181](https://github.com/foolzzz/looper/issues/2181); [#2178](https://github.com/foolzzz/looper/pull/2178)) |
| **`task_manager` on DSH runtime & non-hosted `Launch(role=None)`** | Switching `task_manager` to DSH uses the DSH runner adapter (`task_manager_launch = True`) when `task_manager_direct_sandbox = not_required`; the Claude Code non-hosted path in `looper/agents/tiers/task_manager.py` now passes `role=AgentType.TASK_MANAGER` and `LAUNCH_ROLES` no longer accepts `role=None`. | Closed ([#2292](https://github.com/foolzzz/looper/issues/2292)) |
| **DSH provider API key provisioning and complete catalog pricing for `deepseek` mode** | DSH launch paths bind configured provider credentials and DeepSeek presets ship complete four-field pricing (`BUILTIN_PRICES["deepseek-flash"]`) so no-tools, spawned, explorer, and consult uses pass `price_blocks_cap`. | Closed ([#2293](https://github.com/foolzzz/looper/issues/2293)) |
| **Runtime credential isolation under sandboxed shells** | Across multiple runtimes, provider API keys passed in process environments or credential files either remain readable from agent shells or conflict with OS sandbox read-deny policies (`looper/agents/task_manager_sandbox.py`). Implemented via the host-side Credential Broker (`looper/agents/credential_broker/`, Migration `2910`, default-off `credential_broker.enabled = false`), which issues short-lived scope-bound `lcb_*` session tokens, injects real upstream API keys / OAuth tokens on the host with zero-buffering SSE forwarding across Claude Code, Codex, DSH, Agy, and Grok, and tightens OS sandbox/Keychain confinement so child shells see zero plaintext real credentials. | Closed ([#2294](https://github.com/foolzzz/looper/issues/2294)) |
| **Implicit `background_model` channel is not visible as a model use** | `background_model` is now registered in `REGISTRY` as a catalog-bound non-switchable exception (`follows = active_profile_catalog`, `edit_reason = catalog_bound`), surfacing the active profile's `CatalogModel.background_model` on `model_uses.list` and **Settings → Model uses**. | Closed ([#2295](https://github.com/foolzzz/looper/issues/2295)) |
| **Hardcoded model assertions and missing profile flags in `evals/`** | Evaluation entry points accept profile/model parameters and no longer hardcode Claude/DeepSeek model assertions. | Closed ([#2296](https://github.com/foolzzz/looper/issues/2296)) |

## Appendix: Mode Baseline and Target Assignment Table

The table below lists all 23 registered use points in `looper.agents.model_uses.REGISTRY`.

- **`claude` mode (code built-in defaults):** Exact defaults defined in code for an unconfigured installation (`tests/test_model_uses.py::_BUILTIN`). Individual installations may have their own global settings (`system` or `role` layer overrides); this table documents the repository's built-in defaults only.
- **`deepseek` mode (target assignment):** Target `DeepSeek-V4.1-Flash` profile (`dsh/deepseek-flash`, model `deepseek-flash[1m]` or `deepseek-flash`) running on the **DSH** runtime (`dsh`, ACP or runner adapter, `anthropic-messages`) with complete effective four-field pricing (catalog overrides or `BUILTIN_PRICES["deepseek-flash"]`) across all built-in use points.
- **`deepseek-ark` mode (OpenAI-protocol Ark target assignment):** Target `DeepSeek-V4.1-Flash` profile (`dsh/deepseek-ark`, e.g., `deepseek-v4.1-flash-1214`) running on the **DSH** runtime (`dsh`, native `llm-pi-ai` `openai-chat` transport) against a Volcengine Ark or OpenAI-compatible DeepSeek endpoint across all built-in use points (same per-use assignment layout as `deepseek` mode, using `dsh/deepseek-ark`).
- **`gemini` mode (Agy target assignment):** Three-tier Gemini 4 profiles (`agy/gemini-4-neon-high`, `agy/gemini-4-carbon-high`, `agy/gemini-4-hydrogen-medium`) running on the **Agy** runtime (`agy`) with the `agy-login` OAuth provider and complete four-field `0.0` pricing across all built-in use points.

| Use ID | Category | Role | Group | Follows | Requires | `claude` mode (built-in baseline) | `deepseek` mode (DSH target) | `gemini` mode (Agy target) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `manager` | Built-in | `manager` | `conversation` | — | `RESIDENT_SESSION` *(+ conditional `PLATFORM_TOOLS`)* | `claude-code/opus` (`opus`) | `dsh/deepseek-flash` | `agy/gemini-4-neon-high` |
| `manager.background` | Built-in | `manager` | `conversation` | `manager` | `RESIDENT_SESSION` | `claude-code/opus` (`opus`) | `dsh/deepseek-flash` *(follows `manager`)* | `agy/gemini-4-neon-high` *(follows `manager`)* |
| `manager.handoff` | Built-in *(exception)* | `manager` | `conversation` | `previous_session` | `RESIDENT_SESSION` | Follows outgoing session (`claude-code/opus` (`opus`) when unset) | Follows outgoing session *(non-switchable exception)* | Follows outgoing session *(non-switchable exception)* |
| `background_model` | Built-in *(exception)* | `manager` | `conversation` | `active_profile_catalog` | — | Active profile's `CatalogModel.background_model` (`opus` when unset) | Active profile's `CatalogModel.background_model` *(catalog-bound exception)* | Active profile's `CatalogModel.background_model` *(catalog-bound exception)* |
| `chat_router` | Built-in | `chat_router` | `conversation` | — | `NO_TOOLS`, `NOT_GATEWAY_TRANSLATED` | `claude-code/haiku-5-5` (`claude-haiku-5-5`) | `dsh/deepseek-flash` | `agy/gemini-4-hydrogen-medium` |
| `planner` | Built-in | `planner` | `task_execution` | — | `RESIDENT_SESSION` | `claude-code/opus` (`opus`) | `dsh/deepseek-flash` | `agy/gemini-4-neon-high` |
| `worker` | Built-in | `worker` | `task_execution` | — | — | `claude-code/opus` (`opus`) | `dsh/deepseek-flash` | `agy/gemini-4-neon-high` |
| `reviewer` | Built-in | `reviewer` | `task_execution` | — | — | `claude-code/opus` (`opus`) | `dsh/deepseek-flash` | `agy/gemini-4-neon-high` |
| `consult` | Built-in | `worker` *(seat: worker/reviewer)* | `task_execution` | `seat` | `READ_ONLY_ENFORCED` | `claude-code/opus` (`opus`) | `dsh/deepseek-flash` *(follows seat)* | `agy/gemini-4-neon-high` *(follows seat)* |
| `explorer` | Built-in | `explorer` | `task_execution` | — | `READ_ONLY_ENFORCED`, `NOT_GATEWAY_TRANSLATED`, `CLI_COMMAND` | `claude-code/sonnet-5-5` (`claude-sonnet-5-5`) | `dsh/deepseek-flash` | `agy/gemini-4-carbon-high` |
| `task_manager` | Built-in | `task_manager` | `task_execution` | — | `CLAUDE_CODE_SANDBOX` *(when direct sandbox is `required`)* | `claude-code/sonnet-5-5` (`claude-sonnet-5-5`) | `dsh/deepseek-flash` *(DSH runner)* | `agy/gemini-4-carbon-high` *(Agy ACP resident)* |
| `gate` | Built-in | `planner` | `task_execution` | `planner` | `RESIDENT_SESSION` | `claude-code/opus` (`opus`) | `dsh/deepseek-flash` *(follows `planner`)* | `agy/gemini-4-neon-high` *(follows `planner`)* |
| `processor.subscription` | Built-in | `processor` | `message_processing` | — | `NO_TOOLS`, `NOT_GATEWAY_TRANSLATED` | `claude-code/opus` (`opus`) | `dsh/deepseek-flash` | `agy/gemini-4-hydrogen-medium` |
| `processor.extraction` | Built-in | `processor` | `message_processing` | — | `NO_TOOLS`, `NOT_GATEWAY_TRANSLATED` | `claude-code/opus` (`opus`) | `dsh/deepseek-flash` | `agy/gemini-4-hydrogen-medium` |
| `processor.intent_recognition` | Built-in | `processor` | `message_processing` | — | `NO_TOOLS`, `NOT_GATEWAY_TRANSLATED` | `claude-code/opus` (`opus`) | `dsh/deepseek-flash` | `agy/gemini-4-hydrogen-medium` |
| `processor.leads_backfill` | Built-in | `processor` | `message_processing` | — | `NO_TOOLS`, `NOT_GATEWAY_TRANSLATED` | `claude-code/opus` (`opus`) | `dsh/deepseek-flash` | `agy/gemini-4-hydrogen-medium` |
| `leads_check` | Built-in | `leads_check` | `message_processing` | — | `NO_TOOLS`, `NOT_GATEWAY_TRANSLATED` | `claude-code/haiku-5-5` (`claude-haiku-5-5`) | `dsh/deepseek-flash` | `agy/gemini-4-hydrogen-medium` |
| `outbound_check` | Built-in | `outbound_check` | `review_advice` | — | `NO_TOOLS`, `NOT_GATEWAY_TRANSLATED` | `claude-code/sonnet-5-5` (`claude-sonnet-5-5`) | `dsh/deepseek-flash` | `agy/gemini-4-carbon-high` |
| `memory_draft` | Built-in | `memory_draft` | `memory` | — | `NO_TOOLS`, `NOT_GATEWAY_TRANSLATED` | `claude-code/sonnet-5-5` (`claude-sonnet-5-5`) | `dsh/deepseek-flash` | `agy/gemini-4-carbon-high` |
| `memory_retro` | Built-in | `memory_retro` | `memory` | — | `NO_TOOLS`, `NOT_GATEWAY_TRANSLATED` | `claude-code/sonnet-5-5` (`claude-sonnet-5-5`) | `dsh/deepseek-flash` | `agy/gemini-4-carbon-high` |
| `specialist_memory_distill` | Built-in | `memory_retro` *(independent pin)* | `memory` | — | `NO_TOOLS`, `NOT_GATEWAY_TRANSLATED` | `claude-code/sonnet-5-5` (`claude-sonnet-5-5`) | `dsh/deepseek-flash` | `agy/gemini-4-carbon-high` |
| `advisor` | Platform feature *(task-scoped)* | `advisor` | `platform_feature` | — | `NO_TOOLS`, `NOT_GATEWAY_TRANSLATED` | Task-scoped (Planner-initialized / user-set; unset new tasks stay `off`; pre-upgrade `NULL` tasks and global default suggestion use `claude-code/fable-5-2`, effort `high`) | Task-scoped *(Planner-initialized / user-set; optional global default suggestion `dsh/deepseek-flash`)* | Task-scoped *(Planner-initialized / user-set; global default `agy/gemini-4-neon-high`)* |
| `advice_check` | Platform feature *(task-scoped)* | `advice_check` | `platform_feature` | — | `NO_TOOLS`, `NOT_GATEWAY_TRANSLATED` | Task-scoped user override; global default `claude-code/sonnet-5-5` (`claude-sonnet-5-5`) | Task-scoped *(optional global default `dsh/deepseek-flash`)* | Task-scoped *(global default `agy/gemini-4-carbon-high`)* |
