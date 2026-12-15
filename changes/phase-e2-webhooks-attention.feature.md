### Added

- **Event-Driven Webhook Gateway**: Added inbound HMAC-SHA256 webhook routing (`POST /api/webhooks/<webhook_id>`) with file-isolated signing secrets, declarative `where` filtering, `pick` payload capping, `subject_from` folding into active tasks or manager threads, untrusted content fencing, and operator `/api/v1/webhooks/*` management APIs and Settings UI.
- **Global Attention Pill**: Added a compact sidebar attention pill outside the primary `<nav>` that surfaces pending operator attention counts and jumps directly to `#work`.
