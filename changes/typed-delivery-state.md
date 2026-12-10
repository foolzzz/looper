### Fixed

- Long task results send an in-progress notice followed by up to 10 confirmed body parts. Larger results include a pointer to the full result on the task page. The task's usual completion notice follows confirmed delivery and includes the recorded delivery facts.
- Explicitly rejected parts may be retried. An operator re-send continues from the missing parts and wakes the Planner to finish the same task. An unconfirmed or replaced part keeps completion blocked. Tasks without a notification target still complete with delivery marked as not applicable.
- A task restart prevents its previous Planner from claiming the new run's body. Starting over clears the old steps and resets the task's delivery in the same transaction.
- Queued body messages now carry their task run. A restart retires older queued messages while letting an already-started platform call finish. An upgrade adds two nullable outbox columns without backfilling old messages.
- Long-result notices report the stored length and the delivery outcome of the run that produced the result. Results of up to 1,000 characters keep their existing notice text.
- Operator alerts can recover an interrupted send claim using its durable outbox receipt, so a lost confirmation write does not repeat a confirmed alert.
- A Planner refuses to start with a run number that is not a positive integer: the start raises instead of running a task whose stored run cannot own its body. A row written by an older version with a zero run is refused at start rather than blocked later at delivery.
- A task whose stored run number cannot own its body now ends as failed with a reason, instead of waiting for ever.
- A task whose Planner fails to start for any reason now ends as failed with a reason instead of staying stuck.
- An empty last verified summary continues to mean there is no body to send, matching existing behavior.
- Long-result delivery now has an explicit overall wall-clock time budget with a tail wind-down margin: no new parts or retries start once delivery enters wind-down, receipt waits stay within the remaining budget, and the task detail API, CLI, and chat channels share the same remaining-seconds calculation.
- Stopping or cancelling a task immediately revokes outbound send authorization for that run, retiring unsent queued and pre-transport outbox rows while leaving confirmed, uncertain, and already-in-flight platform calls untouched.
- Upgrading a database with pre-existing plans backfills `task_plans.run_no` from `tasks.run_no`, and recovery ignores any still-untagged plan row instead of misattributing its run.
