"""A default Manager on a DSH profile answers a shared group turn with Looper's platform tools only.

The operator profile turns group isolation on without session routing; a group turn from another sender then runs in
the shared, restricted group session. The DSH runner accepts that session instead of refusing it.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from looper.agents import session_routing
from looper.agents.runtimes import ADAPTERS
from looper.agents.runtimes.dsh_runner import RUN_TOOLS, DshRunnerRuntime
from looper.agents.runtimes.runner.session import Descriptor
from looper.agents.tiers import manager as manager_module
from tests.db_support import DSN, run_db
from tests.test_dsh_runner_opt_in import launch as dsh_launch
from tests.test_manager_session_routing_db import GROUP_A, OTHER, _lark, _published, _Resident, _Rig, _web


@pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")
def test_a_shared_group_turn_on_dsh_runs_with_platform_tools_only(monkeypatch: pytest.MonkeyPatch,
                                                                  tmp_path: Path) -> None:
    monkeypatch.setattr(session_routing, "_routing_enabled", False)
    monkeypatch.setattr(session_routing, "_profile_isolation", True)  # the operator profile is on, routing is off
    executable = tmp_path / "dsh"
    executable.touch(mode=0o700)
    monkeypatch.setitem(ADAPTERS, "dsh", DshRunnerRuntime(SimpleNamespace(), dsh=executable.resolve()))
    monkeypatch.setattr(DshRunnerRuntime, "_check_executable", lambda self, executable: None)  # the stand-in binary
    residents: dict[str, _Resident] = {}
    monkeypatch.setattr(DshRunnerRuntime, "resident_session",
                        lambda self, label: residents.setdefault(label, _Resident(label)))
    settings = dsh_launch().settings

    async def dsh_settings(*args: Any, **kwargs: Any) -> Any:
        return settings

    monkeypatch.setattr(manager_module, "load_agent_settings", dsh_settings)

    async def body(pool: Any) -> None:
        rig = _Rig(tmp_path)
        await rig.start()
        try:
            reply = await rig.reply(await _published(rig, _lark("hello", GROUP_A, OTHER, group=True)))
            assert "尚不支持" not in reply
            (started,) = [r for r in residents.values() if r.starts]
            assert len(started.starts) == 1
            description = Descriptor.parse(started.starts[0])
            assert description.builtin == () and description.add_dirs == () and description.role == "manager"
            # Positive control: the main (operator) session of the same profile keeps its built-in tools.
            await rig.reply(await _published(rig, _web("hello")))
            main = [r for r in residents.values() if r.starts and r is not started]
            assert len(main) == 1 and Descriptor.parse(main[0].starts[0]).builtin == RUN_TOOLS
        finally:
            await rig.close()

    run_db(body, monkeypatch, timeout=90)
