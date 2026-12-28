### Added

- **Shared Embedded Browser & Page Element Annotations UX**: completed the Desktop/Web end-to-end annotation loop with Electron `WebContentsView` Shadow DOM element/region picking, +24px cropped previews with password-input redaction, Web fallback Canvas picking, `PageAnnotationOverlay` composer, collapsible `PageAnnotationDrawer`, `browser.annotation_updated` SSE real-time sync, debounced Worker-completion auto-refresh (suppressed during human takeover or annotating), and domain-prefilled Chrome cookie import management.

### Fixed

- **Embedded Browser Web Frame Rendering**: aligned `EmbeddedBrowserPane` frame decoding with the backend `browser.embedded_frame` `{ image_base64, media_type }` payload and wired missing Desktop preload IPC methods (`reloadTab`, `clearDomainCookies`, `startElementPicker`, `cancelElementPicker`).
