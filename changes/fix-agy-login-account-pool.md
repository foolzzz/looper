### Fixed

- **Agy account-pool login status check**: check `_pooled_oauth_coverage("agy")` in `self_check.agy_login_check()` and `agy_login.login_view()` (matching `codex_login` and `grok_login`), and stop pooled Agy ACP runs from mutating the host-level `agy_login` singleton on auth errors so a failed/removed pooled account no longer leaves a permanent false-positive "Agy login signed out" banner while active pooled accounts are healthy.
- **ACP resident JSON-string `rawInput` parsing**: parse JSON-object string `rawInput` payloads in `AcpResidentTurn._tool_call` into structured dicts so turn-binding matching receives accurate tool arguments.
