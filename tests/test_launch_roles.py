import ast
import copy
import dataclasses
from functools import partial
import json
from pathlib import Path
import subprocess
import sys

import pytest

from looper.agents.agent_settings import AgentType, Launch, LaunchRoleError


@pytest.mark.parametrize("construct", [
    lambda launch: Launch(use_id="worker"),
    lambda launch: dataclasses.replace(launch, **{"role": None}),
    lambda launch: replace_alias(launch, role=None),
    lambda launch: partial(dataclasses.replace, role=None)(launch),
    lambda launch: getattr(dataclasses, "replace")(launch, role=None),
    lambda launch: type(launch)(use_id="worker"),
    pytest.param(lambda launch: copy.replace(launch, role=None),
                 marks=pytest.mark.skipif(not hasattr(copy, "replace"), reason="requires Python 3.13")),
])
def test_wrong_role_is_rejected(construct):
    with pytest.raises(LaunchRoleError, match="worker.*None"):
        construct(Launch(use_id="worker", role=AgentType.WORKER))


replace_alias = dataclasses.replace


def test_untyped_role_is_rejected():
    with pytest.raises(LaunchRoleError, match="worker.*worker"):
        Launch(use_id="worker", role="worker")


def test_unknown_use_is_rejected():
    with pytest.raises(LaunchRoleError, match="unknown-use.*worker"):
        Launch(use_id="unknown-use", role=AgentType.WORKER)


@pytest.mark.parametrize(("use_id", "role"), [
    ("consult", AgentType.WORKER),
    ("consult", AgentType.REVIEWER),
    ("task_manager", AgentType.TASK_MANAGER),
])
def test_compatible_roles_survive_field_replacement(use_id, role):
    launch = Launch(use_id=use_id, role=role)
    changed = dataclasses.replace(launch, read_dirs=("project",))
    assert (changed.use_id, changed.role) == (use_id, role)


def test_task_manager_rejects_role_none():
    with pytest.raises(LaunchRoleError, match="task_manager.*None"):
        Launch(use_id="task_manager", role=None)


@pytest.mark.parametrize("first", ["agent_settings", "model_uses"])
def test_import_orders(first):
    subprocess.run([sys.executable, "-c", f"""
import looper.agents.{first}
from looper.agents.agent_settings import AgentType, Launch
Launch(use_id='worker', role=AgentType.WORKER)
"""], check=True)


def _constructor_sites(path):
    tree = ast.parse(path.read_text())
    return sorted(
        (node for node in ast.walk(tree) if isinstance(node, ast.Call)
         and isinstance(node.func, ast.Name) and node.func.id == "Launch"),
        key=lambda node: (node.lineno, node.col_offset),
    )


_ROOT = Path(__file__).resolve().parents[1]
# Constructor expressions captured from the RFC baseline (57c258c0a), with the intended use IDs.
_SITES = json.loads((_ROOT / "tests/fixtures/launch_constructor_fields.json").read_text())


@pytest.mark.parametrize("path", _SITES)
def test_launch_constructor_fields_match_rfc_baseline(path):
    """Compare each original argument expression and the new use at every direct site."""
    current = [
        {"args": [ast.unparse(arg) for arg in call.args],
         "keywords": {kw.arg: ast.unparse(kw.value) for kw in call.keywords if kw.arg != "use_id"},
         "use_id": next(ast.unparse(kw.value) for kw in call.keywords if kw.arg == "use_id")}
        for call in _constructor_sites(_ROOT / path)
    ]
    assert current == _SITES[path]
