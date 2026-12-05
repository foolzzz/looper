"""Which of a Manager's sessions launch with Looper's platform tools only (no built-in tools, no catalog servers)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from looper.agents import session_routing
from looper.agents.managers_api import DEFAULT_MANAGER_ID
from looper.agents.session_routing import MAIN_KEY, SessionKey, SessionKind
from looper.agents.tiers.manager import ManagerAgent

CLIENT = session_routing.client_key("agent-a")
GROUP = SessionKey(SessionKind.GROUP, "bot-1", "chat-1")


def _restricted(agent_id: str, key: SessionKey) -> bool:
    session = SimpleNamespace(route=key, scope=None)
    return ManagerAgent._launches_restricted(SimpleNamespace(agent_id=agent_id, _session_now=lambda: session))


@pytest.mark.parametrize("agent_id, key, restricted", [
    (DEFAULT_MANAGER_ID, MAIN_KEY, False),  # the operator's own conversation keeps its full launch
    (DEFAULT_MANAGER_ID, CLIENT, True),
    (DEFAULT_MANAGER_ID, GROUP, True),
    ("scenario", MAIN_KEY, False),  # a scenario Manager's operator session is unchanged
    ("scenario", CLIENT, True),  # an API client's session of any Manager
])
def test_launch_access_follows_the_sessions_policy(agent_id: str, key: SessionKey, restricted: bool) -> None:
    assert _restricted(agent_id, key) is restricted
