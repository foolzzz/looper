### Fixed

- **Work view employee header & legacy entry cleanup**:
  - Exclude Live Worker `live-lw-*` LLM runs from legacy read-only `operator_chat/targets` and redirect `#work/task/<id>/agent/live-lw-<dispatch_id>` deep links directly into the interactive `LiveWorkerPanel`, removing the redundant dead `数字员工会话 | 执行者 | 执行者` tab row on employee-mode tasks.
  - Display the owning Digital Employee's actual name as the unified coordinator pill in the Live Worker seat strip, merge per-seat consensus indicators onto seat pills, suppress redundant inline working-seat dropdown boxes and duplicate `role_key` badges, add an in-place `Trace` (`轨迹`) tab in Work, and remove leftover Planner copy from employee-mode task surfaces.
