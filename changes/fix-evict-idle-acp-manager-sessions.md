### Fixed

- **Evict idle ACP Manager sessions under resident cap**: `SessionRouter._stop_idle()` now stops idle `AcpResidentSession`, `FallbackAcpResidentSession` (ACP mode), and `AcpGrok` routed Manager sessions when no turn or prompt is in flight (keeping the saved `session_id` for `session/load` resume), preventing permanent `resident_busy` deadlocks once ACP Manager sessions fill `max_resident`.
