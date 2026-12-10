"""The (runtime x role) table: which runtime serves which role, and why a refused cell is refused.

``BEFORE`` is the table as it stood before DSH opened the outbound check and the two memory roles, recorded from
the code of that time (what ``servable_roles``, ``check_roles`` and the model-use check answered for each runtime
and each role). Every cell must still be what it was, except DSH x {outbound_check, memory_draft, memory_retro,
processor, leads_check}, which become accepted. A refusal's text lists the roles the runtime runs, so DSH's listing is compared with that
list masked.
"""

from __future__ import annotations

import re
from types import SimpleNamespace

import pytest

from looper.agents import runtimes
from looper.agents.agent_settings import AgentType
from looper.agents.model_uses import _role_reasons
from looper.agents.profile_registry import RegistryError, check_roles, servable_roles

OPENED_ON_DSH = {"outbound_check", "memory_draft", "memory_retro", "processor", "leads_check", "chat_router"}
# The second exception: the CLI path of DSH does not serve the task Manager (only the runner path does, see
# ``test_the_runner_path_serves_the_task_manager_and_the_cli_path_does_not``).
CLOSED_ON_DSH = {"task_manager"}
# The two roles whose result is read as extracted items (the processor's four uses and the leads check).
EXTRACTION_ROLES = {"processor", "leads_check"}

BEFORE = {
    "acp": {
        "servable": ['reviewer'],
        "advice_check": ("Agent Profile 'p' cannot run the advice_check: the ACP reviewer (pilot) runtime runs only the reviewer", ['runtime_excludes_role', 'runtime_lacks_no_tools']),
        "advisor": ("Agent Profile 'p' cannot run the advisor: the ACP reviewer (pilot) runtime runs only the reviewer", ['runtime_excludes_role', 'runtime_lacks_no_tools']),
        "chat_router": ("Agent Profile 'p' cannot run the chat_router: the ACP reviewer (pilot) runtime runs only the reviewer", ['runtime_excludes_role', 'runtime_lacks_no_tools']),
        "explorer": ("Agent Profile 'p' cannot run the explorer: the ACP reviewer (pilot) runtime runs only the reviewer", ['runtime_excludes_role', 'read_only_not_enforced']),
        "leads_check": ("Agent Profile 'p' cannot run the leads_check: the ACP reviewer (pilot) runtime runs only the reviewer", ['runtime_excludes_role', 'runtime_lacks_no_tools']),
        "manager": ("Agent Profile 'p' cannot run the manager: the ACP reviewer (pilot) runtime runs only the reviewer", ['runtime_excludes_role', 'runtime_lacks_resident_session', 'runtime_lacks_role_capabilities']),
        "memory_draft": ("Agent Profile 'p' cannot run the memory_draft: the ACP reviewer (pilot) runtime runs only the reviewer", ['runtime_excludes_role', 'runtime_lacks_no_tools']),
        "memory_retro": ("Agent Profile 'p' cannot run the memory_retro: the ACP reviewer (pilot) runtime runs only the reviewer", ['runtime_excludes_role', 'runtime_lacks_no_tools']),
        "outbound_check": ("Agent Profile 'p' cannot run the outbound_check: the ACP reviewer (pilot) runtime runs only the reviewer", ['runtime_excludes_role', 'runtime_lacks_no_tools']),
        "planner": ("Agent Profile 'p' cannot run the planner: the ACP reviewer (pilot) runtime runs only the reviewer", ['runtime_excludes_role', 'runtime_lacks_resident_session', 'runtime_lacks_role_capabilities']),
        "processor": ("Agent Profile 'p' cannot run the processor: the ACP reviewer (pilot) runtime runs only the reviewer", ['runtime_excludes_role', 'runtime_lacks_no_tools']),
        "reviewer": (None, []),
        "task_manager": ("Agent Profile 'p' cannot run the task_manager: the ACP reviewer (pilot) runtime runs only the reviewer", ['runtime_excludes_role', 'runtime_lacks_resident_session', 'runtime_lacks_role_capabilities']),
        "worker": ("Agent Profile 'p' cannot run the worker: the ACP reviewer (pilot) runtime runs only the reviewer", ['runtime_excludes_role']),
    },
    "agy": {
        "servable": ['worker', 'reviewer'],
        "advice_check": ("Agent Profile 'p' cannot run the advice_check: its runtime 'agy' (Agy) lacks no_tools, which a advice_check needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "advisor": ("Agent Profile 'p' cannot run the advisor: its runtime 'agy' (Agy) lacks no_tools, which a advisor needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "chat_router": ("Agent Profile 'p' cannot run the chat_router: its runtime 'agy' (Agy) lacks no_tools, which a chat_router needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "explorer": ("Agent Profile 'p' cannot run the explorer: its runtime cannot enforce read-only exploration", ['read_only_not_enforced']),
        "leads_check": ("Agent Profile 'p' cannot run the leads_check: its runtime 'agy' (Agy) lacks no_tools, which a leads_check needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "manager": ("Agent Profile 'p' cannot run the manager: its runtime 'agy' (Agy) lacks resident_session, resume, which a manager needs (resident_session, resume)", ['runtime_lacks_resident_session', 'runtime_lacks_resume']),
        "memory_draft": ("Agent Profile 'p' cannot run the memory_draft: its runtime 'agy' (Agy) lacks no_tools, which a memory_draft needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "memory_retro": ("Agent Profile 'p' cannot run the memory_retro: its runtime 'agy' (Agy) lacks no_tools, which a memory_retro needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "outbound_check": ("Agent Profile 'p' cannot run the outbound_check: its runtime 'agy' (Agy) lacks no_tools, which a outbound_check needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "planner": ("Agent Profile 'p' cannot run the planner: its runtime 'agy' (Agy) lacks resident_session, resume, which a planner needs (resident_session, resume)", ['runtime_lacks_resident_session', 'runtime_lacks_resume']),
        "processor": ("Agent Profile 'p' cannot run the processor: its runtime 'agy' (Agy) lacks no_tools, which a processor needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "reviewer": (None, []),
        "task_manager": ("Agent Profile 'p' cannot run the task_manager: its runtime 'agy' (Agy) lacks resident_session, resume, which a task_manager needs (resident_session, resume)", ['runtime_lacks_resident_session', 'runtime_lacks_resume']),
        "worker": (None, []),
    },
    "api": {
        "servable": ['manager'],
        "advice_check": ("Agent Profile 'p' cannot run the advice_check: the Model API (SDK) runtime runs only the manager", ['runtime_excludes_role', 'runtime_lacks_no_tools', 'runtime_lacks_role_capabilities']),
        "advisor": ("Agent Profile 'p' cannot run the advisor: the Model API (SDK) runtime runs only the manager", ['runtime_excludes_role', 'runtime_lacks_no_tools', 'runtime_lacks_role_capabilities']),
        "chat_router": ("Agent Profile 'p' cannot run the chat_router: the Model API (SDK) runtime runs only the manager", ['runtime_excludes_role', 'runtime_lacks_no_tools', 'runtime_lacks_role_capabilities']),
        "explorer": ("Agent Profile 'p' cannot run the explorer: the Model API (SDK) runtime runs only the manager", ['runtime_excludes_role', 'runtime_lacks_role_capabilities', 'read_only_not_enforced']),
        "leads_check": ("Agent Profile 'p' cannot run the leads_check: the Model API (SDK) runtime runs only the manager", ['runtime_excludes_role', 'runtime_lacks_no_tools', 'runtime_lacks_role_capabilities']),
        "manager": (None, []),
        "memory_draft": ("Agent Profile 'p' cannot run the memory_draft: the Model API (SDK) runtime runs only the manager", ['runtime_excludes_role', 'runtime_lacks_no_tools', 'runtime_lacks_role_capabilities']),
        "memory_retro": ("Agent Profile 'p' cannot run the memory_retro: the Model API (SDK) runtime runs only the manager", ['runtime_excludes_role', 'runtime_lacks_no_tools', 'runtime_lacks_role_capabilities']),
        "outbound_check": ("Agent Profile 'p' cannot run the outbound_check: the Model API (SDK) runtime runs only the manager", ['runtime_excludes_role', 'runtime_lacks_no_tools', 'runtime_lacks_role_capabilities']),
        "planner": ("Agent Profile 'p' cannot run the planner: the Model API (SDK) runtime runs only the manager", ['runtime_excludes_role']),
        "processor": ("Agent Profile 'p' cannot run the processor: the Model API (SDK) runtime runs only the manager", ['runtime_excludes_role', 'runtime_lacks_no_tools', 'runtime_lacks_role_capabilities']),
        "reviewer": ("Agent Profile 'p' cannot run the reviewer: the Model API (SDK) runtime runs only the manager", ['runtime_excludes_role', 'runtime_lacks_role_capabilities']),
        "task_manager": ("Agent Profile 'p' cannot run the task_manager: the Model API (SDK) runtime runs only the manager", ['runtime_excludes_role']),
        "worker": ("Agent Profile 'p' cannot run the worker: the Model API (SDK) runtime runs only the manager", ['runtime_excludes_role', 'runtime_lacks_role_capabilities']),
    },
    "claude-code": {
        "servable": ['manager', 'planner', 'worker', 'explorer', 'reviewer', 'processor', 'advisor', 'advice_check', 'leads_check', 'outbound_check', 'memory_draft', 'memory_retro', 'chat_router'],
        "advice_check": (None, []),
        "advisor": (None, []),
        "chat_router": (None, []),
        "explorer": (None, []),
        "leads_check": (None, []),
        "manager": (None, []),
        "memory_draft": (None, []),
        "memory_retro": (None, []),
        "outbound_check": (None, []),
        "planner": (None, []),
        "processor": (None, []),
        "reviewer": (None, []),
        "task_manager": (None, []),
        "worker": (None, []),
    },
    "coco": {
        "servable": ['manager', 'planner', 'worker', 'explorer', 'reviewer'],
        "advice_check": ("Agent Profile 'p' cannot run the advice_check: its runtime 'coco' (Coco (TRAE CLI)) lacks no_tools, which a advice_check needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "advisor": ("Agent Profile 'p' cannot run the advisor: its runtime 'coco' (Coco (TRAE CLI)) lacks no_tools, which a advisor needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "chat_router": ("Agent Profile 'p' cannot run the chat_router: its runtime 'coco' (Coco (TRAE CLI)) lacks no_tools, which a chat_router needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "explorer": (None, []),
        "leads_check": ("Agent Profile 'p' cannot run the leads_check: its runtime 'coco' (Coco (TRAE CLI)) lacks no_tools, which a leads_check needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "manager": (None, []),
        "memory_draft": ("Agent Profile 'p' cannot run the memory_draft: its runtime 'coco' (Coco (TRAE CLI)) lacks no_tools, which a memory_draft needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "memory_retro": ("Agent Profile 'p' cannot run the memory_retro: its runtime 'coco' (Coco (TRAE CLI)) lacks no_tools, which a memory_retro needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "outbound_check": ("Agent Profile 'p' cannot run the outbound_check: its runtime 'coco' (Coco (TRAE CLI)) lacks no_tools, which a outbound_check needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "planner": (None, []),
        "processor": ("Agent Profile 'p' cannot run the processor: its runtime 'coco' (Coco (TRAE CLI)) lacks no_tools, which a processor needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "reviewer": (None, []),
        "task_manager": (None, []),
        "worker": (None, []),
    },
    "codex": {
        "servable": ['manager', 'planner', 'worker', 'explorer', 'reviewer'],
        "advice_check": ("Agent Profile 'p' cannot run the advice_check: its runtime 'codex' (Codex) lacks no_tools, which a advice_check needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "advisor": ("Agent Profile 'p' cannot run the advisor: its runtime 'codex' (Codex) lacks no_tools, which a advisor needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "chat_router": ("Agent Profile 'p' cannot run the chat_router: its runtime 'codex' (Codex) lacks no_tools, which a chat_router needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "explorer": (None, []),
        "leads_check": ("Agent Profile 'p' cannot run the leads_check: its runtime 'codex' (Codex) lacks no_tools, which a leads_check needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "manager": (None, []),
        "memory_draft": ("Agent Profile 'p' cannot run the memory_draft: its runtime 'codex' (Codex) lacks no_tools, which a memory_draft needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "memory_retro": ("Agent Profile 'p' cannot run the memory_retro: its runtime 'codex' (Codex) lacks no_tools, which a memory_retro needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "outbound_check": ("Agent Profile 'p' cannot run the outbound_check: its runtime 'codex' (Codex) lacks no_tools, which a outbound_check needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "planner": (None, []),
        "processor": ("Agent Profile 'p' cannot run the processor: its runtime 'codex' (Codex) lacks no_tools, which a processor needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "reviewer": (None, []),
        "task_manager": (None, []),
        "worker": (None, []),
    },
    "cursor-agent": {
        "servable": ['manager', 'planner', 'worker', 'explorer', 'reviewer'],
        "advice_check": ("Agent Profile 'p' cannot run the advice_check: its runtime 'cursor-agent' (Cursor Agent) lacks no_tools, which a advice_check needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "advisor": ("Agent Profile 'p' cannot run the advisor: its runtime 'cursor-agent' (Cursor Agent) lacks no_tools, which a advisor needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "chat_router": ("Agent Profile 'p' cannot run the chat_router: its runtime 'cursor-agent' (Cursor Agent) lacks no_tools, which a chat_router needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "explorer": ("Agent Profile 'p' cannot run the explorer: its runtime cannot enforce read-only exploration", ['read_only_not_enforced']),
        "leads_check": ("Agent Profile 'p' cannot run the leads_check: its runtime 'cursor-agent' (Cursor Agent) lacks no_tools, which a leads_check needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "manager": (None, []),
        "memory_draft": ("Agent Profile 'p' cannot run the memory_draft: its runtime 'cursor-agent' (Cursor Agent) lacks no_tools, which a memory_draft needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "memory_retro": ("Agent Profile 'p' cannot run the memory_retro: its runtime 'cursor-agent' (Cursor Agent) lacks no_tools, which a memory_retro needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "outbound_check": ("Agent Profile 'p' cannot run the outbound_check: its runtime 'cursor-agent' (Cursor Agent) lacks no_tools, which a outbound_check needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "planner": (None, []),
        "processor": ("Agent Profile 'p' cannot run the processor: its runtime 'cursor-agent' (Cursor Agent) lacks no_tools, which a processor needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "reviewer": (None, []),
        "task_manager": (None, []),
        "worker": (None, []),
    },
    "dsh": {
        "servable": ['manager', 'planner', 'worker', 'explorer', 'reviewer', 'advisor', 'advice_check'],
        "advice_check": (None, []),
        "advisor": (None, []),
        "chat_router": ("Agent Profile 'p' cannot run the chat_router: the DSH runtime runs only the advice_check, advisor, explorer, manager, planner, reviewer, task_manager, worker", ['runtime_excludes_role']),
        "explorer": (None, []),
        "leads_check": ("Agent Profile 'p' cannot run the leads_check: the DSH runtime runs only the advice_check, advisor, explorer, manager, planner, reviewer, task_manager, worker", ['runtime_excludes_role']),
        "manager": (None, []),
        "memory_draft": ("Agent Profile 'p' cannot run the memory_draft: the DSH runtime runs only the advice_check, advisor, explorer, manager, planner, reviewer, task_manager, worker", ['runtime_excludes_role']),
        "memory_retro": ("Agent Profile 'p' cannot run the memory_retro: the DSH runtime runs only the advice_check, advisor, explorer, manager, planner, reviewer, task_manager, worker", ['runtime_excludes_role']),
        "outbound_check": ("Agent Profile 'p' cannot run the outbound_check: the DSH runtime runs only the advice_check, advisor, explorer, manager, planner, reviewer, task_manager, worker", ['runtime_excludes_role']),
        "planner": (None, []),
        "processor": ("Agent Profile 'p' cannot run the processor: the DSH runtime runs only the advice_check, advisor, explorer, manager, planner, reviewer, task_manager, worker", ['runtime_excludes_role']),
        "reviewer": (None, []),
        "task_manager": (None, []),
        "worker": (None, []),
    },
    "grok": {
        "servable": ['manager', 'planner', 'worker', 'explorer', 'reviewer'],
        "advice_check": ("Agent Profile 'p' cannot run the advice_check: its runtime 'grok' (Grok) lacks no_tools, which a advice_check needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "advisor": ("Agent Profile 'p' cannot run the advisor: its runtime 'grok' (Grok) lacks no_tools, which a advisor needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "chat_router": ("Agent Profile 'p' cannot run the chat_router: its runtime 'grok' (Grok) lacks no_tools, which a chat_router needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "explorer": (None, []),
        "leads_check": ("Agent Profile 'p' cannot run the leads_check: its runtime 'grok' (Grok) lacks no_tools, which a leads_check needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "manager": (None, []),
        "memory_draft": ("Agent Profile 'p' cannot run the memory_draft: its runtime 'grok' (Grok) lacks no_tools, which a memory_draft needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "memory_retro": ("Agent Profile 'p' cannot run the memory_retro: its runtime 'grok' (Grok) lacks no_tools, which a memory_retro needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "outbound_check": ("Agent Profile 'p' cannot run the outbound_check: its runtime 'grok' (Grok) lacks no_tools, which a outbound_check needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "planner": (None, []),
        "processor": ("Agent Profile 'p' cannot run the processor: its runtime 'grok' (Grok) lacks no_tools, which a processor needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "reviewer": (None, []),
        "task_manager": (None, []),
        "worker": (None, []),
    },
    "omp": {
        "servable": ['manager', 'planner', 'worker', 'explorer', 'reviewer'],
        "advice_check": ("Agent Profile 'p' cannot run the advice_check: its runtime 'omp' (OMP) lacks no_tools, which a advice_check needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "advisor": ("Agent Profile 'p' cannot run the advisor: its runtime 'omp' (OMP) lacks no_tools, which a advisor needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "chat_router": ("Agent Profile 'p' cannot run the chat_router: its runtime 'omp' (OMP) lacks no_tools, which a chat_router needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "explorer": (None, []),
        "leads_check": ("Agent Profile 'p' cannot run the leads_check: its runtime 'omp' (OMP) lacks no_tools, which a leads_check needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "manager": (None, []),
        "memory_draft": ("Agent Profile 'p' cannot run the memory_draft: its runtime 'omp' (OMP) lacks no_tools, which a memory_draft needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "memory_retro": ("Agent Profile 'p' cannot run the memory_retro: its runtime 'omp' (OMP) lacks no_tools, which a memory_retro needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "outbound_check": ("Agent Profile 'p' cannot run the outbound_check: its runtime 'omp' (OMP) lacks no_tools, which a outbound_check needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "planner": (None, []),
        "processor": ("Agent Profile 'p' cannot run the processor: its runtime 'omp' (OMP) lacks no_tools, which a processor needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "reviewer": (None, []),
        "task_manager": (None, []),
        "worker": (None, []),
    },
    "pi": {
        "servable": ['manager', 'planner', 'worker', 'explorer', 'reviewer'],
        "advice_check": ("Agent Profile 'p' cannot run the advice_check: its runtime 'pi' (pi) lacks no_tools, which a advice_check needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "advisor": ("Agent Profile 'p' cannot run the advisor: its runtime 'pi' (pi) lacks no_tools, which a advisor needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "chat_router": ("Agent Profile 'p' cannot run the chat_router: its runtime 'pi' (pi) lacks no_tools, which a chat_router needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "explorer": (None, []),
        "leads_check": ("Agent Profile 'p' cannot run the leads_check: its runtime 'pi' (pi) lacks no_tools, which a leads_check needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "manager": (None, []),
        "memory_draft": ("Agent Profile 'p' cannot run the memory_draft: its runtime 'pi' (pi) lacks no_tools, which a memory_draft needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "memory_retro": ("Agent Profile 'p' cannot run the memory_retro: its runtime 'pi' (pi) lacks no_tools, which a memory_retro needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "outbound_check": ("Agent Profile 'p' cannot run the outbound_check: its runtime 'pi' (pi) lacks no_tools, which a outbound_check needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "planner": (None, []),
        "processor": ("Agent Profile 'p' cannot run the processor: its runtime 'pi' (pi) lacks no_tools, which a processor needs (no_tools, run)", ['runtime_lacks_no_tools']),
        "reviewer": (None, []),
        "task_manager": (None, []),
        "worker": (None, []),
    },
}

ROLES = [*runtimes.ROLE_CAPABILITIES, "task_manager"]
_LIST = re.compile(r"runs only the [a-z_, ]+")


def _profile(runtime_type: str):
    adapter = runtimes.ADAPTERS[runtime_type]
    return SimpleNamespace(name="p", runtime=SimpleNamespace(type=runtime_type, name=runtime_type,
                                                             capabilities=frozenset(adapter.capabilities)))


def _check(runtime_type: str, role: str) -> str | None:
    try:
        check_roles(_profile(runtime_type), [role])
    except RegistryError as error:
        return str(error)
    return None


def test_the_table_has_a_row_for_every_runtime_and_a_cell_for_every_role():
    assert set(BEFORE) == set(runtimes.ADAPTERS)
    assert all(set(row) == {"servable", *ROLES} for row in BEFORE.values())


@pytest.mark.parametrize("runtime_type", sorted(BEFORE))
@pytest.mark.parametrize("role", ROLES)
def test_every_cell_is_what_it_was_except_the_five_roles_dsh_now_serves(runtime_type, role):
    message, reasons = BEFORE[runtime_type][role]
    opened = runtime_type == "dsh" and role in OPENED_ON_DSH
    closed = runtime_type == "dsh" and role in CLOSED_ON_DSH
    now_reasons = [reason.value for reason in _role_reasons(_profile(runtime_type), AgentType(role))]
    now_message = _check(runtime_type, role)
    if opened:
        assert message is not None and "runtime_excludes_role" in reasons  # it was refused for being excluded
        assert now_message is None and now_reasons == []
    elif closed:
        assert message is None  # it was accepted
        assert "runtime_excludes_role" in now_reasons and now_message is not None
        assert "task_manager" not in now_message.split("runs only the ", 1)[1]
    else:
        assert now_reasons == reasons
        mask = lambda text: _LIST.sub("runs only the <roles>", text) if text else text
        assert mask(now_message) == mask(message)


@pytest.mark.parametrize("runtime_type", sorted(BEFORE))
def test_the_roles_a_runtime_serves_are_what_they_were_except_dsh_gaining_the_five(runtime_type):
    adapter = runtimes.ADAPTERS[runtime_type]
    now = servable_roles(adapter.capabilities, runtime_type)
    expected = [role for role in BEFORE[runtime_type]["servable"]]
    if runtime_type == "dsh":
        expected = [role for role in runtimes.ROLE_CAPABILITIES if role in {*expected, *OPENED_ON_DSH}]
    assert now == expected


def test_the_processor_and_the_leads_check_are_served_on_dsh_by_their_result_shape():
    dsh = runtimes.ADAPTERS["dsh"]
    for role in EXTRACTION_ROLES:
        assert runtimes.ROLE_RESULT_SHAPES[role] is runtimes.ResultShape.EXTRACTION
        assert runtimes.serves_role(dsh, role)
        assert [r.value for r in _role_reasons(_profile("dsh"), AgentType(role))] == []
        assert _check("dsh", role) is None
    assert runtimes.ResultShape.EXTRACTION in dsh.result_shapes


def test_every_role_names_the_shape_it_needs():
    assert set(runtimes.ROLE_RESULT_SHAPES) == set(ROLES)


def test_a_runtime_that_declares_no_shapes_serves_every_role():
    claude = runtimes.ADAPTERS["claude-code"]
    assert claude.result_shapes is None and runtimes.served_roles(claude) is None
    assert all(runtimes.serves_role(claude, role) for role in ROLES)


def test_the_runner_path_serves_the_task_manager_and_the_cli_path_does_not(monkeypatch):
    from looper.agents.runtimes.dsh import DshRuntime
    from looper.agents.runtimes.dsh_runner import DshRunnerRuntime

    for adapter, served in ((DshRuntime(), False), (DshRunnerRuntime(None, dsh=None), True)):
        monkeypatch.setitem(runtimes.ADAPTERS, "dsh", adapter)
        assert runtimes.serves_role(adapter, "task_manager") is served
        assert (_check("dsh", "task_manager") is None) is served
        assert ([r.value for r in _role_reasons(_profile("dsh"), AgentType.TASK_MANAGER)] == []) is served
        # every other role is served the same by both
        assert all(runtimes.serves_role(adapter, role) for role in ROLES if role != "task_manager")
