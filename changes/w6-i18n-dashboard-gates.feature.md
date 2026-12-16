### Changed

- **Dashboard and User Gates bilingual i18n**: localized the Dashboard (`DashboardPage`, `DashboardGates`, `StatusCard`, `CostGuardSummary`, `TaskQualitySection`, `MetricsAlertsControl`) and User Gates (`GatesPage`, `GateReply`) pages with full Simplified Chinese and English parity via `web/src/lib/i18n.ts`, defaulting to English in non-Chinese locales so existing browser and unit tests remain green.
