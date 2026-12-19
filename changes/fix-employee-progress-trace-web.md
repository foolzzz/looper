### Changed

- **Employee Task Progress & One-Click Agent Trace Access (Web)**:
  - Added clickable **Trace / 轨迹** links to every node in `RunTree` (plus localized **Coordinator / 数字员工协调器** labels for `coordinator` / `manager` runs and seat chips), and refreshed `RunTree` automatically when active employee task activity or Live Worker states change.
  - Added a direct **Trace / 执行轨迹** link (`#history/live-<dispatch_id>?task=<task_id>`) in the `LiveWorkerPanel` header for instant inspection of full `llm_record_events` traces.
  - Updated `TaskAgentsTab` for `employee`-mode tasks to display **Employee Coordinator / 数字员工协调器** runs alongside Live Worker and Reviewer runs (including runs with `step_id: null` and empty `steps`) with direct Agent Trace links.
  - Added an **Employee Execution Progress / 数字员工执行进展** summary card in Task Detail `OverviewTab` showing coordinator status, Live Worker seats, and direct trace links, plus a subtle one-click **Trace / 追踪** link (`#tasks/<task_id>?tab=run-tree`) in the Workbench task header for `employee` tasks.
