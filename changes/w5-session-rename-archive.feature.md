### Added

- **Workbench session rename, archive, and restore across all session types**: added `POST /api/v1/operator_chat/update_session` (backed by `system_settings["chat.session_prefs"]` with transactional read-modify-write) and optional `title`/`state` fields on `operator_chat.sessions`, plus unified inline rename, hover archive controls, and a collapsible archived-sessions drawer in the Work sidebar covering named `op-*` operator sessions, legacy `session-*` web threads, external channel threads, and historical `manager-*` sessions.
