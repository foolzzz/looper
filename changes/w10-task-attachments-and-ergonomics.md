### Added

- **Task multimodal attachments UI**: Connected `tasks.attachments_list`, `tasks.attachment_upload`, and `tasks.attachment_delete` into `WorkFileExplorer` and task `WorkConversation` panes, supporting file picker, clipboard image paste, drag-and-drop upload, image thumbnails, metadata badges, inline preview, download, `@path` chat references, and deletion with zh/en copy.
- **Wide-screen 3-column split preset**: Added a toggleable 1-column / 2-column / 3-column layout preset selector to `WorkSplitPane` (`>=1280px` secondary inspector column with independent tabs and keyboard/pointer resizing), persisted cleanly in `localStorage` with viewport overflow containment.
- **Queued message recall-to-edit**: Added per-item recall buttons to queued messages in `ChatComposer` so an individual staged item can be pulled back into the textarea for editing without losing remaining queued items or the current draft.
- **Subtle account rotation pill**: Added low-profile active/rotated pooled account pills with detailed hover tooltips to `WorkAccountSwitcher` and `WorkStatusBar`, plus an active-in-pool indicator inside the status bar quota popover.
