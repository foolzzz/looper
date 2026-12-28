### Fixed

- Suppress redundant live-worker room wakes on peer `info`/`announce` broadcasts, resolved-thread closing notes, and multi-round `info`/`announce` replies, while instructing workers not to post polite acknowledgement replies in informational room updates.
- Guard `LiveWorkerPool.deliver_room_message` and queued prompt draining against already-ended tasks so terminal tasks never spawn or cold-resume doomed worker turns.
- Record the resolved model, session ID, and structured cancellation reason (e.g. `cancelled (task_ended)`, `cancelled (worker_stopped)`, `cancelled (slot_evicted)`) when an in-flight live worker turn is cancelled.
