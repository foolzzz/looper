"""Granted task capabilities become listed chat tools, and each tool call maps back to one capability."""
from __future__ import annotations

import pytest

from looper.agents import chat_scopes as scopes, session_visibility as visibility
from looper.agents.chat_scopes import TaskAction as A
from tests.test_chat_scopes import SHARED, SUPPORTED, PLATFORM, _definition

READ, CREATE, INSTRUCT, CONTROL = ("looper_chat_tasks", "looper_chat_task_create", "looper_chat_task_instruct",
                                   "looper_chat_task_control")


def _eff(actions, visibility_=scopes.TaskVisibility.CHAT):
    return scopes.effective((scopes.Chat(), scopes.Tasks("manager", frozenset(actions), visibility_, False)),
                            _definition())


@pytest.mark.parametrize("actions,tools", [
    ({A.READ}, {READ}),
    ({A.CREATE}, {CREATE}),
    ({A.INSTRUCT}, {INSTRUCT}),
    ({A.START}, {CONTROL}),
    ({A.STOP, A.RESTART}, {CONTROL}),
    ({A.READ, A.CREATE}, {READ, CREATE}),
    (set(A), {READ, CREATE, INSTRUCT, CONTROL}),
], ids=["read", "create", "instruct", "start", "stop-restart", "read-create", "all"])
def test_tools_follow_actions(actions, tools):
    assert scopes.looper_tools(_eff(actions)) == frozenset(tools)


def test_chat_only_lists_no_tool_and_keeps_its_allowlist():
    eff = scopes.effective(scopes.BUILTIN_VERSIONS["chat_only"][1], _definition())
    assert scopes.looper_tools(eff) == frozenset()
    resolved = scopes.Resolved("chat_only", SHARED, scopes.PrincipalKind.PERSON, False)
    scope = scopes.session_scope(resolved, 1, scopes.to_json(scopes.BUILTIN_VERSIONS["chat_only"][1]), _definition(),
                                 supported=SUPPORTED, inputs_version=2)
    assert visibility.inputs_for(scope) is visibility.SCOPED_CHAT_ALLOWLIST  # version 2, no grants: byte-identical


@pytest.mark.parametrize("name", ["task_reader", "task_entry"])
def test_granted_set_lists_its_tools_in_a_new_allowlist_version(name):
    resolved = scopes.Resolved(name, SHARED, scopes.PrincipalKind.PERSON, False)
    items = scopes.BUILTIN_VERSIONS[name][1]
    scope = scopes.session_scope(resolved, 1, scopes.to_json(items), _definition(), supported=SUPPORTED,
                                 inputs_version=3)
    policy = visibility.inputs_for(scope)
    assert policy.version == 3 and scope.mode is PLATFORM
    assert policy.tools == scopes.looper_tools(scope.effective) != frozenset()
    assert policy.grants == scopes.tasks_item(scope.effective)
    assert policy.inputs == visibility.SCOPED_CHAT_ALLOWLIST.inputs
    assert (READ in policy.tools) and ((CREATE in policy.tools) == (name == "task_entry"))


def test_grant_change_changes_the_fingerprint():
    def fingerprint(actions):
        return scopes.fingerprint(scope_id="set-x", version=1, eff=_eff(actions), audience=SHARED, inputs_version=3,
                                  mode=PLATFORM)
    assert fingerprint({A.READ}) != fingerprint({A.READ, A.CREATE})


@pytest.mark.parametrize("name,arguments,capability", [
    (READ, {"action": "list"}, "tasks.read"),
    (READ, {"action": "get", "task_id": "x"}, "tasks.read"),
    (CREATE, {}, "tasks.create"),
    (INSTRUCT, {}, "tasks.instruct"),
    (CONTROL, {"action": "start"}, "tasks.start"),
    (CONTROL, {"action": "stop"}, "tasks.stop"),
    (CONTROL, {"action": "restart"}, "tasks.restart"),
    (CONTROL, {"action": "cancel"}, "full"),
    (CONTROL, {"action": "start_over"}, "full"),
    (CONTROL, {}, "full"),
])
def test_capability_of_chat_tools(name, arguments, capability):
    assert scopes.capability_of(name, arguments) == capability


@pytest.mark.parametrize("capability,expected", [
    ("tasks.read", True), ("tasks.create", False), ("tasks.start", False), ("full", False), ("unknown", False),
    ("schedules.read", False),
])
def test_granted_reads_only_the_named_actions(capability, expected):
    assert scopes.granted(scopes.tasks_item(_eff({A.READ})), capability) is expected
    assert scopes.granted(None, capability) is False
