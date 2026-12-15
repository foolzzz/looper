### Added

- Added an inline session Model/Agent Profile switcher pill (`ComposerProfilePill`) inside the Manager composer bar so operators can inspect and switch profiles without leaving the conversation.
- Added clipboard image paste (`Cmd+V`), drag-and-drop, and file picker attachments in `ChatComposer` wired directly to `operator_chat.send` (`attachments`), complete with thumbnail chips and size limits.
- Added `/` slash command and `@` project mention autocomplete (`ComposerAutocomplete`) plus a floating text-selection `引用追问` button (`SelectionQuoteButton`) to quote prior transcript lines directly into the draft.
