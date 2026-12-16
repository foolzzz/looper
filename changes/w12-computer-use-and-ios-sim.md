### Added

- **Work Computer Use Live Inspector tab (`画面实况` / `Computer Use`)**: added a lazily mounted Computer Use inspector panel inside `#work` showing Mode A/B session state, Mode C macOS desktop service trust indicators (`Accessibility` / `Screen Recording`) with a 1-click emergency stop button, inline browser/desktop approval cards with digest and binding-hash verification, an audited action timeline with screenshot preview modal, and a graceful `#settings/browser` enablement guide when disabled.
- **Mode M iOS Simulator loopback verification harness (`scripts/ios/sim_mode_m.py`)**: added Simulator-only (`#if targetEnvironment(simulator)`) loopback auto-pair and initial-tab launch arguments (`SimulatorLaunchConfig`) in `LooperKit` / `LooperApp`, alongside a stdlib Python CLI that builds unsigned `LooperApp`, captures per-tab Simulator screenshots, checks process state, and writes `manifest.json`.
- **Native speech dictation in iOS ManagerChat (`SpeechDictationController`)**: added tap-to-dictate / stop-to-insert speech-to-text powered by `SFSpeechRecognizer` and `AVAudioEngine` with graceful Simulator and permission-denial handling.

### Changed

- **Bilingual Computer Use settings & approval banner**: wired `useWorkLocale()` across `browser-settings.tsx` and `desktop-approval-banner.tsx` for `中文 / EN` switching, and added a 1-Click Localhost Visual Smoke Preset (`localhost`, `127.0.0.1`, `confirm_each`) plus a macOS Mode C Readiness Checklist in Settings → Browser.
