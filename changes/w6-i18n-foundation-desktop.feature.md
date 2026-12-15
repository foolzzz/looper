### Added

- **Bilingual i18n foundation & Looper Desktop native shell localization**: added the shared `web/src/lib/i18n.ts` locale hook/storage/event foundation (`looper.locale` / `looper:locale-change` / desktop bridge sync) and full Chinese/English bilingual support across `Looper.app` (persisted in `appearance.json`, synchronized via `looper-desktop:set-locale`, with `语言 / Language` switching in the macOS application menu, service dropdown, and tray menu, plus dynamic localization of `shell.html`, `quick-ask.html`, `pair.html`, and `offline.html`).
