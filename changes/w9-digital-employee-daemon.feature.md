### Added

- **Autonomous Digital Employee maintenance daemon**: Added `DigitalEmployeeMaintenanceDaemon` wired into `LedgerReconciler`'s background loop to run zero-LLM Work-Ledger SLA patrol (`HEARTBEAT_OK` silent fast-path, audit recording on overdue items) every 15 minutes and deterministic, undoable working-scratchpad Tidy-up every 24 hours, independent of `ledger.enabled`.
