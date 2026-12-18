### Fixed

- **Bound group chats auto-start tasks for the operator**: `looper_task_create(..., start=True)` now creates and starts the task in one call when invoked by the operator in an explicitly bound group chat (or an operator group session), omitting private configuration details and removing the redundant `现在开始吗？@我回复「开始」就会启动。` follow-up prompt so operators confirm at most once. Unbound groups, non-operator members, bot senders, API clients, and scoped chat sessions remain unchanged.
