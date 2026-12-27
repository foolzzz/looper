### Added

- **Page element annotations backend (M2 Track C, Migration 2880)**: added `browser_tab_annotations` persistence, `0o600` crop screenshot storage, escape-safe untrusted web content fencing for page metadata/excerpts, atomic consumption with Worker/session-queue injection, and default-off `/api/v1/browser/annotation_*` operator endpoints gated by `browser.enabled` + `browser.annotations.enabled`.
