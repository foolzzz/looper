"""A write the client policy lets an API client make that still waits for the user's confirmation: cancelling a task
of the client's own. Tests that pin "a client turn reaches the confirmation step, and nothing runs before it" use
these, because a synthetic tool name outside the policy table is refused before it escalates."""

from looper.agents.ops import Risk, Tool
from looper.db import projects, tasks

OWN_TASK = "task-own-synthetic"
CLIENT_ID = "client-1"


async def seed_own_task(pool, *, client_id: str = CLIENT_ID, task_id: str = OWN_TASK) -> str:
    """A running task whose creating client is ``client_id``."""
    project = await projects.create_project(name=f"Example {task_id}", work_dir="/w", pool=pool)
    await tasks.create_task(task_id=task_id, requirement="build calc", project_id=project["id"], work_dir="/w",
                            status="running", client_id=client_id, pool=pool)
    return task_id


def cancel_tool(ran: list) -> Tool:
    """Stands in for ``looper_task_control``: the policy judges it as ``task_control.<action>`` (ALLOW_OWN on a task of
    the client's own), and a cancel asks the user first."""
    async def run(call):
        ran.append((call.turn.message_id, call.arguments["action"], call.arguments["task_id"]))
        return {"done": True}

    async def escalate(call):
        return "Cancel the synthetic task?" if call.arguments["action"] == "cancel" else None

    return Tool("looper_task_control", "control a task",
                {"type": "object", "required": ["task_id", "action"], "additionalProperties": False,
                 "properties": {"task_id": {"type": "string"},
                                "action": {"type": "string", "enum": ["start", "stop", "restart", "start_over",
                                                                      "cancel"]}}},
                Risk.WRITE, run, escalate=escalate, task_id=lambda arguments: arguments.get("task_id"))
