import LooperKit
import SwiftUI

/// Operations monitor surfacing Provider Pool quota/failover health, active Schedules,
/// and inbound Webhook endpoints with pull-to-refresh.
struct OpsMonitorView: View {
    @Bindable var store: LooperStore

    private var activeScheduleCount: Int {
        store.schedules.filter(\.enabled).count
    }

    private var coolingDownCount: Int {
        store.providerPoolAccounts.filter(\.isCoolingDown).count
    }

    var body: some View {
        List {
            if let error = store.opsMonitorErrorMessage, !error.isEmpty {
                Section {
                    HStack(alignment: .top, spacing: 8) {
                        Image(systemName: "exclamationmark.triangle.fill")
                            .foregroundStyle(LooperTheme.warning)
                        Text(error)
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }
                }
            }

            Section {
                HStack(spacing: 10) {
                    OpsMetricCard(
                        title: "Pool Accounts",
                        value: "\(store.providerPoolAccounts.count)",
                        subtitle: coolingDownCount > 0 ? "\(coolingDownCount) cooling down" : "Healthy",
                        tint: coolingDownCount > 0 ? LooperTheme.warning : LooperTheme.success
                    )
                    OpsMetricCard(
                        title: "Schedules",
                        value: "\(activeScheduleCount)/\(store.schedules.count)",
                        subtitle: "Active",
                        tint: LooperTheme.info
                    )
                    OpsMetricCard(
                        title: "Webhooks",
                        value: "\(store.webhooks.filter(\.enabled).count)/\(store.webhooks.count)",
                        subtitle: "Enabled",
                        tint: LooperTheme.accent
                    )
                }
                .listRowInsets(EdgeInsets(top: 8, leading: 12, bottom: 8, trailing: 12))
                .listRowBackground(Color.clear)
            }

            // MARK: Provider Pool
            Section("Provider Pool · Quota & Failover") {
                if store.providerPoolAccounts.isEmpty {
                    Text(store.isLoadingOpsMonitor ? "Loading provider pool..." : "No pooled OAuth accounts configured.")
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                } else {
                    ForEach(store.providerPoolAccounts) { account in
                        ProviderPoolAccountRow(account: account)
                    }
                }
            }

            // MARK: Schedules
            Section("Schedules") {
                if store.schedules.isEmpty {
                    Text(store.isLoadingOpsMonitor ? "Loading schedules..." : "No schedules configured.")
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                } else {
                    ForEach(store.schedules) { schedule in
                        ScheduleRow(schedule: schedule)
                    }
                }
            }

            // MARK: Webhooks
            Section("Webhooks") {
                if store.webhooks.isEmpty {
                    Text(store.isLoadingOpsMonitor ? "Loading webhooks..." : "No webhook endpoints configured.")
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                } else {
                    ForEach(store.webhooks) { webhook in
                        WebhookRow(webhook: webhook)
                    }
                }
            }
        }
        .navigationTitle("Ops Monitor")
        .navigationBarTitleDisplayMode(.inline)
        .toolbar {
            ToolbarItem(placement: .topBarTrailing) {
                Button {
                    LooperHaptics.impactLight()
                    Task { await store.refreshOpsMonitor() }
                } label: {
                    if store.isLoadingOpsMonitor {
                        ProgressView().controlSize(.small)
                    } else {
                        Image(systemName: "arrow.clockwise")
                    }
                }
                .disabled(store.isLoadingOpsMonitor)
                .accessibilityLabel("Refresh Ops Monitor")
            }
        }
        .task {
            await store.refreshOpsMonitor()
        }
        .refreshable {
            await store.refreshOpsMonitor()
        }
    }
}

private struct OpsMetricCard: View {
    let title: String
    let value: String
    let subtitle: String
    let tint: Color

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(title)
                .font(.caption2.weight(.medium))
                .foregroundStyle(.secondary)
                .lineLimit(1)
            Text(value)
                .font(.headline.monospacedDigit())
                .foregroundStyle(.primary)
            Text(subtitle)
                .font(.caption2.weight(.semibold))
                .foregroundStyle(tint)
                .lineLimit(1)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(10)
        .background(LooperTheme.cardBackground, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
    }
}

private struct ProviderPoolAccountRow: View {
    let account: ProviderPoolAccount

    private var healthColor: Color {
        switch account.effectiveHealthLabel {
        case "active": return LooperTheme.success
        case "warning", "cooldown", "paused": return LooperTheme.warning
        case "throttled", "signed_out": return LooperTheme.danger
        default: return .secondary
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 8) {
                VStack(alignment: .leading, spacing: 2) {
                    Text(account.label)
                        .font(.subheadline.weight(.semibold))
                    HStack(spacing: 6) {
                        Text("\(account.providerId) · \(account.runtimeType)")
                            .font(.caption2.monospaced())
                            .foregroundStyle(.secondary)
                        if !account.emailHint.isEmpty {
                            Text(account.emailHint)
                                .font(.caption2)
                                .foregroundStyle(.secondary)
                                .lineLimit(1)
                        }
                    }
                }
                Spacer()
                StatusPill(account.effectiveHealthLabel, color: healthColor)
            }

            if !account.windows.isEmpty {
                VStack(alignment: .leading, spacing: 6) {
                    ForEach(account.windows) { window in
                        VStack(alignment: .leading, spacing: 3) {
                            HStack {
                                Text("\(window.windowName) (\(window.quotaGroup))")
                                    .font(.caption2.weight(.medium))
                                Spacer()
                                if let util = window.utilization {
                                    Text("\(Int((util * 100).rounded()))%")
                                        .font(.caption2.monospacedDigit().weight(.semibold))
                                        .foregroundStyle(windowColor(window.status))
                                } else {
                                    Text(window.status)
                                        .font(.caption2)
                                        .foregroundStyle(windowColor(window.status))
                                }
                            }
                            if let util = window.utilization {
                                ProgressView(value: min(max(util, 0), 1))
                                    .tint(windowColor(window.status))
                            }
                        }
                    }
                }
            }

            if !account.cooldowns.isEmpty {
                VStack(alignment: .leading, spacing: 4) {
                    ForEach(account.cooldowns) { cooldown in
                        HStack(spacing: 6) {
                            Image(systemName: "clock.badge.exclamationmark")
                                .font(.caption2)
                                .foregroundStyle(LooperTheme.warning)
                            Text("Cooldown (\(cooldown.quotaGroup)): \(cooldown.reason.isEmpty ? "rate limited" : cooldown.reason)")
                                .font(.caption2)
                                .foregroundStyle(LooperTheme.warning)
                                .lineLimit(2)
                            Spacer()
                            if cooldown.backoffStep > 0 {
                                Text("step \(cooldown.backoffStep)")
                                    .font(.caption2.monospacedDigit())
                                    .foregroundStyle(.secondary)
                            }
                        }
                    }
                }
            }

            if !account.lastError.isEmpty {
                Text("Last error: \(account.lastError)")
                    .font(.caption2)
                    .foregroundStyle(LooperTheme.danger)
                    .lineLimit(2)
            }

            HStack {
                Text("Priority \(account.priority)")
                    .font(.caption2.monospacedDigit())
                    .foregroundStyle(.secondary)
                Spacer()
                if let used = account.lastUsedAt, !used.isEmpty {
                    Text("Used \(used)")
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }
            }
        }
        .padding(.vertical, 4)
    }

    private func windowColor(_ status: String) -> Color {
        switch status.lowercased() {
        case "allowed": return LooperTheme.success
        case "warning": return LooperTheme.warning
        case "rejected": return LooperTheme.danger
        default: return .secondary
        }
    }
}

private struct ScheduleRow: View {
    let schedule: ScheduleItem

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 8) {
                Text(schedule.name)
                    .font(.subheadline.weight(.semibold))
                    .lineLimit(1)
                Spacer()
                StatusPill(
                    schedule.enabled ? "enabled" : "paused",
                    color: schedule.enabled ? LooperTheme.success : .secondary
                )
            }

            HStack(spacing: 8) {
                Label(schedule.cron.isEmpty ? schedule.kind : schedule.cron, systemImage: "calendar.badge.clock")
                    .font(.caption.monospaced())
                    .foregroundStyle(.secondary)
                Text(schedule.timezone)
                    .font(.caption2)
                    .foregroundStyle(.secondary)
                if let project = schedule.projectName, !project.isEmpty {
                    Text("· \(project)")
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }
            }

            HStack(spacing: 10) {
                if let next = schedule.nextFireAt, !next.isEmpty {
                    Text("Next: \(next)")
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }
                Spacer()
                if schedule.consecutiveFailures > 0 {
                    StatusPill("\(schedule.consecutiveFailures) fails", color: LooperTheme.danger)
                } else if let last = schedule.lastRun {
                    StatusPill(last.status)
                }
            }

            if let spent = schedule.spentTodayUsd {
                let budgetSuffix = schedule.dailyBudgetUsd.map { String(format: " / $%.2f", $0) } ?? ""
                Text(String(format: "Today: $%.2f%@", spent, budgetSuffix))
                    .font(.caption2.monospacedDigit())
                    .foregroundStyle(.secondary)
            }
        }
        .padding(.vertical, 4)
    }
}

private struct WebhookRow: View {
    let webhook: WebhookEndpointItem

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 8) {
                Text(webhook.name)
                    .font(.subheadline.weight(.semibold))
                    .lineLimit(1)
                Spacer()
                StatusPill(
                    webhook.enabled ? "enabled" : "disabled",
                    color: webhook.enabled ? LooperTheme.success : .secondary
                )
            }

            if !webhook.endpointPath.isEmpty {
                Text(webhook.endpointPath)
                    .font(.caption.monospaced())
                    .foregroundStyle(LooperTheme.info)
                    .lineLimit(1)
            }

            HStack(spacing: 8) {
                Label("\(webhook.targetKind) → \(webhook.targetManagerId)", systemImage: "arrow.turn.down.right")
                    .font(.caption2)
                    .foregroundStyle(.secondary)
                Spacer()
                if !webhook.secretHint.isEmpty {
                    Text(webhook.secretHint)
                        .font(.caption2.monospaced())
                        .foregroundStyle(.secondary)
                }
            }
        }
        .padding(.vertical, 4)
    }
}
