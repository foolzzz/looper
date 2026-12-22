### Fixed

- **Batch-loaded task coordinator metadata in `manager_sessions.list`**: replaced the per-row `get_task_coordinator` lookup in `manager_sessions._rows()` with a single batched `get_task_coordinators(task_ids)` query (`WHERE id = ANY($1::text[])`), eliminating N+1 database queries when listing managers with many historical or archived task sessions.
