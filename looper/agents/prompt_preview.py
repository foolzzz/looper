"""Read-only profile prompt previews, composed with the same builders as launches."""
from __future__ import annotations

from dataclasses import asdict, replace

from ..db import profile_registry as db_profiles, projects as db_projects, role_configs as db_roles
from ..db import agent_setting_layers, project_documents as db_documents
from .agent_settings import (
    SPAWN_ROLES, AgentType, Launch, index_layers, profile_problem, resolve, system_prompt_mode_choice,
)
from .engine_options import NONE as NO_ENGINE_OPTIONS
from .knowledge import AgentKnowledge, SourceKind, StoredSet, _entry, clipped_index
from .project_execution import ProjectExecution
from .profile_registry import AgentProfile, ResolvedAgentProfile, RegistryError, RegistryNotFound
from .runtimes import can_replace_for
from .system_prompt import work_contract, REVIEW_CONTRACT, build_system_prompt, is_recommended


async def _role_prompt(role: AgentType) -> tuple[str, bool]:
    if role in (AgentType.WORKER, AgentType.REVIEWER):
        from .tiers.worker import _load_settings

        settings = await _load_settings(role)
        return settings.system_prompt, settings.recommended
    if role is AgentType.PLANNER:
        from .tiers.planner import load_settings

        settings = await load_settings()
        return settings.system_prompt, settings.recommended
    from .tiers.manager import DEFAULT_SYSTEM_PROMPT

    config = await db_roles.get_config(role.value)
    text = (config or {}).get("system_prompt") or DEFAULT_SYSTEM_PROMPT
    recommended = (config or {}).get("default_prompt") or DEFAULT_SYSTEM_PROMPT
    return text, is_recommended(text, recommended)


async def preview(profile_id: str, role: str, project_id: str | None = None) -> dict:
    """Preview a profile in a role without materializing launch files or starting a runtime."""
    try:
        agent = AgentType(role)
    except ValueError:
        raise RegistryError("role is required and must be planner, worker, reviewer or manager") from None
    if agent is AgentType.PROCESSOR:
        raise RegistryError("the processor's prompt is composed for each run from what it processes; its run "
                            "record (Runs) shows the whole prompt")
    if agent in SPAWN_ROLES:
        raise RegistryError(f"the {agent.value} role's prompt is its role prompt and its reply contract, and what "
                            "it is given comes with each run; its run record (Runs) shows the whole prompt")
    row = await db_profiles.get_profile(profile_id)
    if row is None:
        raise RegistryNotFound(f"no Agent Profile {profile_id!r}")
    profile = ResolvedAgentProfile.from_row(row) if "model_id" in row else AgentProfile.from_row(row)
    # The Manager spans projects; its launch never receives project context or project layers.
    project_id = None if agent is AgentType.MANAGER else project_id
    layers = index_layers(await agent_setting_layers.list_layers(project_id), project_id)
    # Resolve the same layers as a launch, without loading another selected profile's credentials.
    settings = replace(resolve(role, layers, project_id), profile=profile)
    if problem := profile_problem(profile, agent):
        raise RegistryError(problem)
    role_text, recommended = await _role_prompt(agent)
    notes = ["the Task section is filled in at launch"]
    project = None
    knowledge = AgentKnowledge()
    if project_id is not None:
        project = await db_projects.get_project(project_id)
        if project is None:
            raise RegistryNotFound(f"no project {project_id!r}")
        documents = await db_documents.list_documents(project_id)
        entries = []
        for document in documents:
            if SourceKind(document["source_kind"]) is SourceKind.PATH:
                # Reuse the launch index formatting and missing-file check without materializing files.
                entries.append(_entry(StoredSet(None, {}), project, document))
            else:
                notes.append(f"Project knowledge document {document['title']!r} ({document['id']}) is omitted: "
                             "its path requires a launch-time directory.")
        knowledge = AgentKnowledge(index=clipped_index(entries), documents=len(entries))
        if project.get("operator_notes"):
            notes.append("Operator notes are resolved from the task's working directory at launch.")
    cwd = (project or {}).get("work_dir") or None
    notes.append("Installed skills, native project instruction files and environment context are resolved at launch.")
    if cwd is None:
        notes.append("Injected project instruction files require the task's working directory at launch.")
    else:
        notes.append("Injected project instruction files use the project directory; a task may use another directory.")
    launch = Launch(settings, knowledge=knowledge, role=agent, use_id="prompt_preview")
    if agent is AgentType.MANAGER:
        from .tiers.manager import root_adjusted, tools_contract

        contract_name, contract = "TOOLS_CONTRACT", root_adjusted(tools_contract())
        from .ops.leads import contract as leads_contract, leads_on

        if await leads_on():  # the default Manager's, as ManagerAgent._composed_prompt adds it
            contract_name, contract = "TOOLS_CONTRACT+LEADS_CONTRACT", contract + "\n" + leads_contract()
        from .ops.intents_recognize import CONTRACT as RECOGNIZE_CONTRACT, enabled as recognize_enabled

        if await recognize_enabled():
            contract_name += "+INTENTS_RECOGNIZE_CONTRACT"
            contract += "\n" + RECOGNIZE_CONTRACT
        from .ops.manager_vault import VAULT_CONTRACT, manager_vault

        if await manager_vault() is not None:  # as ManagerAgent._composed_prompt adds it
            contract_name, contract = contract_name + "+VAULT_CONTRACT", contract + "\n" + VAULT_CONTRACT
        from . import chat_settings

        if chat_settings.research_order():
            notes.append("The Manager's research order (where to look things up) is composed for each turn from "
                         "the tools that turn has; it is not shown here.")
        from .tiers import state_view

        try:
            stable = await state_view.enabled()
        except Exception:  # no database: off, as for a Manager that could not read it
            stable = False
        if stable:  # last, as ManagerAgent._composed_prompt adds it
            contract_name += "+STABLE_CONTEXT_CONTRACT"
            contract += "\n" + state_view.STABLE_CONTEXT_CONTRACT
        if chat_settings.turn_context_enabled():
            from .turn_context import TURN_CONTEXT_CONTRACT

            contract_name += "+TURN_CONTEXT_CONTRACT"
            contract += "\n" + TURN_CONTEXT_CONTRACT
        if recommended:
            role_text = root_adjusted(role_text)
    elif agent is AgentType.PLANNER:
        from .tiers.planner_protocol import reply_contract

        mode = ProjectExecution.from_row(project).acceptance_checks
        contract_name, contract = "REPLY_CONTRACT", reply_contract(acceptance_checks=mode)
        if project and mode.value != "off":
            notes.append("Planner contract uses the project's acceptance check permission; other task-specific "
                         "tools and options are added at launch.")
        else:
            notes.append("Planner contract uses default arguments; task-specific tools and options are added at launch.")
    elif agent is AgentType.REVIEWER:
        contract_name, contract = "REVIEW_CONTRACT", REVIEW_CONTRACT
    else:
        contract_name, contract = "WORK_CONTRACT", work_contract(launch.runtime)
    system_prompt = build_system_prompt(
        harness=settings.harness, custom_prompt=profile.custom_prompt,
        role_id=role, role=role_text, recommended=recommended,
        contract_name=contract_name, contract=contract, project=project, knowledge=knowledge,
    )
    _, mode_source = system_prompt_mode_choice(agent, layers)
    return {
        "profile": {"id": profile.id, "name": profile.name}, "role": role,
        "runtime": launch.runtime.type, "system_prompt_mode": launch.system_prompt_mode.value,
        # The role's setting (the mode above is what the launch uses: append where the runtime cannot replace).
        "role_system_prompt_mode": settings.system_prompt_mode.value,
        "system_prompt_mode_source": (mode_source.value if can_replace_for(launch.runtime, launch) else "runtime"),
        "role_system_prompt_mode_source": mode_source.value,
        "custom_prompt_set": bool(profile.custom_prompt.strip()),
        "looper_prompt_sha256": system_prompt.sha256, "prompt_layers": system_prompt.layers,
        "blocks": [asdict(block) for block in launch.runtime.prompt_blocks(launch, system_prompt.text, cwd=cwd)],
        "notes": notes,
        # Read-only: the plugins this profile pins (names, versions, short fingerprints; never the configuration).
        "engine_options": getattr(profile, "engine_options", NO_ENGINE_OPTIONS).view(),
    }
