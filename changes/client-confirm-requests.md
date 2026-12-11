### Added

- **Operator-confirmed API client requests (storage and management endpoints)**: added the `client_confirm_requests` table, `ClientConfirmRule` / `x-looper-client-confirm` declaration, single-function untrusted-input renderer, operator-only `client_requests.list`, `client_requests.confirm` (two-step confirmation, applied at most once as the client with re-admission checks), and `client_requests.decline` endpoints, plus the client-scoped `client_requests.status` endpoint. No existing operation is marked yet.
