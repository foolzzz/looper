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

            // MARK: Intelligence Loop
            intelligenceLoopSection

            // MARK: Mode C Desktop Doctor
            desktopDoctorSection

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
                    Task {
                        async let ops: Void = store.refreshOpsMonitor()
                        async let intel: Void = store.refreshOpsIntelligenceAndDoctor()
                        _ = await (ops, intel)
                    }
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
            async let ops: Void = store.refreshOpsMonitor()
            async let intel: Void = store.refreshOpsIntelligenceAndDoctor()
            _ = await (ops, intel)
        }
        .refreshable {
            async let ops: Void = store.refreshOpsMonitor()
            async let intel: Void = store.refreshOpsIntelligenceAndDoctor()
            _ = await (ops, intel)
        }
    }

    @ViewBuilder
    private var intelligenceLoopSection: some View {
        Section(store.tx("智能闭环 · Intelligence Loop", "Intelligence Loop")) {
            switch store.intelligenceLoopState {
            case .available(let il):
                let firstPassText = il.taskQuality.firstPassRate.map { String(format: "%.1f%%", $0 * 100) } ?? "—"
                let costText = il.taskQuality.costPerCompletedTaskUsd.map { String(format: "$%.2f", $0) } ?? "—"
                let costSubtitle = il.taskQuality.unpricedRunsTotal > 0
                    ? store.tx("\(il.taskQuality.unpricedRunsTotal) 未计价", "\(il.taskQuality.unpricedRunsTotal) unpriced")
                    : il.taskQuality.costStatus
                let memText = il.botMemory.hitRate.map { String(format: "%.1f%%", $0 * 100) } ?? "—"
                let openCircuits = il.smartRoutingHealth.activeOpenCircuits

                VStack(spacing: 8) {
                    HStack(spacing: 10) {
                        OpsMetricCard(
                            title: store.tx("一次通过率", "First-Pass"),
                            value: firstPassText,
                            subtitle: store.tx("近 \(il.days) 天", "Last \(il.days)d"),
                            tint: LooperTheme.info
                        )
                        OpsMetricCard(
                            title: store.tx("单任务花费", "Cost / Task"),
                            value: costText,
                            subtitle: costSubtitle,
                            tint: il.taskQuality.unpricedRunsTotal > 0 ? LooperTheme.warning : LooperTheme.success
                        )
                    }
                    HStack(spacing: 10) {
                        OpsMetricCard(
                            title: store.tx("熔断器", "Circuits"),
                            value: "\(openCircuits)",
                            subtitle: openCircuits > 0 ? store.tx("熔断开启", "Open") : store.tx("正常", "Healthy"),
                            tint: openCircuits > 0 ? LooperTheme.warning : LooperTheme.success
                        )
                        OpsMetricCard(
                            title: store.tx("Bot 记忆命中", "Bot Memory"),
                            value: memText,
                            subtitle: store.tx("护栏 \(il.botMemory.guardrailBlockedTotal)", "Guardrails \(il.botMemory.guardrailBlockedTotal)"),
                            tint: LooperTheme.accent
                        )
                    }
                }
                .listRowInsets(EdgeInsets(top: 8, leading: 12, bottom: 8, trailing: 12))
                .listRowBackground(Color.clear)
                .accessibilityElement(children: .contain)
                .accessibilityLabel(store.tx("智能闭环观测指标", "Intelligence loop metrics"))
            case .unsupported:
                Text(store.tx("当前服务端未启用智能闭环统计（需 Looper v2.17+）。", "Intelligence loop metrics unavailable on this server (requires Looper v2.17+)."))
                    .font(.footnote)
                    .foregroundStyle(.secondary)
            case .failed(let message):
                Text(message)
                    .font(.footnote)
                    .foregroundStyle(.secondary)
            case .none:
                if store.isLoadingOpsMonitor {
                    Text(store.tx("正在加载智能闭环统计…", "Loading intelligence loop metrics..."))
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                }
            }
        }
    }

    @ViewBuilder
    private var desktopDoctorSection: some View {
        Section(store.tx("Mode C 桌面体检", "Mode C Desktop Doctor")) {
            switch store.desktopDoctorState {
            case .available(let doctor):
                DisclosureGroup {
                    ForEach(doctor.checks) { check in
                        HStack(alignment: .top, spacing: 8) {
                            Image(systemName: check.ok ? "checkmark.circle.fill" : "exclamationmark.triangle.fill")
                                .font(.caption)
                                .foregroundStyle(check.ok ? LooperTheme.success : LooperTheme.warning)
                                .padding(.top, 2)
                            VStack(alignment: .leading, spacing: 2) {
                                Text(doctorCheckTitle(check.id))
                                    .font(.caption.weight(.semibold))
                                if !check.detail.isEmpty {
                                    Text(check.detail)
                                        .font(.caption2)
                                        .foregroundStyle(.secondary)
                                }
                                if !check.ok, let remediation = check.remediation, !remediation.isEmpty {
                                    Text(remediation)
                                        .font(.caption2)
                                        .foregroundStyle(LooperTheme.warning)
                                }
                            }
                            Spacer()
                            StatusPill(
                                check.ok ? store.tx("正常", "OK") : store.tx("需处理", "Fix"),
                                color: check.ok ? LooperTheme.success : LooperTheme.warning
                            )
                        }
                        .padding(.vertical, 2)
                    }
                } label: {
                    HStack(spacing: 8) {
                        Text(store.tx("7 点本地桌面诊断", "7-Point Desktop Diagnostics"))
                            .font(.subheadline.weight(.medium))
                        Spacer()
                        StatusPill(
                            "\(doctor.passedCount)/\(doctor.totalCount)",
                            color: doctor.ok ? LooperTheme.success : LooperTheme.warning
                        )
                    }
                    .accessibilityLabel(
                        store.tx(
                            "Mode C 桌面体检：\(doctor.passedCount) / \(doctor.totalCount) 通过",
                            "Mode C Desktop Doctor: \(doctor.passedCount) of \(doctor.totalCount) passed"
                        )
                    )
                }
            case .unsupported:
                Text(store.tx("仅 macOS 本地宿主启用 Mode C 桌面服务时可用。", "Available only when Mode C desktop service is enabled on a macOS host."))
                    .font(.footnote)
                    .foregroundStyle(.secondary)
            case .failed(let message):
                Text(message)
                    .font(.footnote)
                    .foregroundStyle(.secondary)
            case .none:
                if store.isLoadingOpsMonitor {
                    Text(store.tx("正在检查 Mode C 桌面体检…", "Checking Mode C desktop doctor..."))
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                }
            }
        }
    }

    private func doctorCheckTitle(_ id: String) -> String {
        switch id {
        case "launchagent": return store.tx("LaunchAgent 驻留", "LaunchAgent")
        case "socket_ipc": return store.tx("IPC 通信通道", "IPC Socket")
        case "accessibility": return store.tx("辅助功能权限", "Accessibility")
        case "screen_recording": return store.tx("屏幕录制权限", "Screen Recording")
        case "code_sign": return store.tx("代码签名", "Code Signing")
        case "lease_state": return store.tx("独占租约状态", "Lease State")
        case "daemon_process": return store.tx("守护进程", "Daemon Process")
        default: return id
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
