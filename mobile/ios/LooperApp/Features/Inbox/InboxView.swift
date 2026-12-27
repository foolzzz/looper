import LooperKit
import SwiftUI

/// Primary Tab 3: Unified "Needs You" inbox combining Pending Gates,
/// Client Confirmation Requests, and Cost Holds with thumb-zone actions.
struct InboxView: View {
    @Bindable var store: LooperStore
    @State private var selectedWorkItem: WorkItem?

    private var activeErrorMessage: String? {
        if let message = store.lastErrorMessage, !message.isEmpty {
            return message
        }
        if case .error(let message) = store.connectionState, !message.isEmpty {
            return message
        }
        return nil
    }

    private var hasAnyInboxItems: Bool {
        if store.workItemsSupported && !store.needsYouWorkItems.isEmpty {
            return true
        }
        if let snapshot = store.snapshot, snapshot.totalInboxCount > 0 {
            return true
        }
        return !store.pendingDesktopApprovals.isEmpty || !store.pendingCostHolds.isEmpty
    }

    var body: some View {
        NavigationStack {
            Group {
                if store.activeServer == nil {
                    UnpairedPromptView(store: store) {
                        store.selectedTab = .servers
                    }
                } else if hasAnyInboxItems {
                    ScrollViewReader { proxy in
                        ScrollView {
                            LazyVStack(spacing: 14) {
                                if let error = activeErrorMessage {
                                    HStack(spacing: 10) {
                                        Image(systemName: "exclamationmark.triangle.fill")
                                            .foregroundStyle(LooperTheme.danger)
                                        Text(error)
                                            .font(.footnote)
                                            .foregroundStyle(LooperTheme.danger)
                                            .frame(maxWidth: .infinity, alignment: .leading)
                                        Button(store.tx("重试", "Retry")) {
                                            Task {
                                                await store.refreshBootstrap()
                                                await store.refreshInboxExtras()
                                            }
                                        }
                                        .font(.caption.weight(.semibold))
                                        .buttonStyle(.bordered)
                                        .controlSize(.mini)
                                    }
                                    .padding(12)
                                    .background(LooperTheme.danger.opacity(0.1), in: RoundedRectangle(cornerRadius: 12))
                                }

                                if store.workItemsSupported && !store.needsYouWorkItems.isEmpty {
                                    sectionHeader(
                                        store.tx("待你决策 · Work Items", "Needs You · Work Items"),
                                        count: store.needsYouWorkItems.count
                                    )
                                    ForEach(store.needsYouWorkItems) { item in
                                        NeedsYouWorkItemCard(
                                            item: item,
                                            store: store,
                                            isReadOnly: store.activeServer?.scope.allowsWrites == false,
                                            isHighlighted: store.highlightedWorkItemId == item.itemId,
                                            onOpenDetail: {
                                                selectedWorkItem = item
                                            }
                                        )
                                        .id("workitem-\(item.itemId)")
                                    }
                                }

                                if !store.pendingDesktopApprovals.isEmpty {
                                    sectionHeader(
                                        store.tx("桌面授权 (Mode C)", "Desktop Approvals (Mode C)"),
                                        count: store.pendingDesktopApprovals.count
                                    )
                                    ForEach(store.pendingDesktopApprovals) { item in
                                        DesktopApprovalCard(
                                            item: item,
                                            store: store,
                                            isReadOnly: store.activeServer?.scope.allowsWrites == false,
                                            isHighlighted: store.highlightedDesktopApprovalId == item.id,
                                            onApproveOnce: {
                                                Task { await store.approveDesktopApproval(item, scope: .once) }
                                            },
                                            onApproveSession: {
                                                Task { await store.approveDesktopApproval(item, scope: .session) }
                                            },
                                            onDeny: {
                                                Task { await store.denyDesktopApproval(item) }
                                            }
                                        )
                                        .id("desktop-\(item.id)")
                                    }
                                }

                                if let snapshot = store.snapshot, !snapshot.pendingGates.isEmpty {
                                    sectionHeader(
                                        store.tx("人工门禁", "User Gates"),
                                        count: snapshot.pendingGates.count
                                    )
                                    ForEach(snapshot.pendingGates) { gate in
                                        GateApprovalCard(
                                            gate: gate,
                                            store: store,
                                            isReadOnly: store.activeServer?.scope.allowsWrites == false,
                                            isHighlighted: store.highlightedGateId == gate.id,
                                            onReply: { text, agendaItem, option in
                                                Task {
                                                    await store.replyToGate(
                                                        gate,
                                                        text: text,
                                                        agendaItem: agendaItem,
                                                        option: option
                                                    )
                                                }
                                            }
                                        )
                                        .id("gate-\(gate.id)")
                                    }
                                }

                                if let snapshot = store.snapshot, !snapshot.pendingClientRequests.isEmpty {
                                    sectionHeader(
                                        store.tx("客户端确认", "Client Confirmations"),
                                        count: snapshot.pendingClientRequests.count
                                    )
                                    ForEach(snapshot.pendingClientRequests) { request in
                                        ClientConfirmCard(
                                            request: request,
                                            store: store,
                                            isReadOnly: store.activeServer?.scope.allowsWrites == false,
                                            isHighlighted: store.highlightedClientRequestId == request.requestId,
                                            onConfirm: {
                                                Task { await store.confirmClientRequest(request) }
                                            },
                                            onDecline: { reason in
                                                Task { await store.declineClientRequest(request, reason: reason) }
                                            }
                                        )
                                        .id("cr-\(request.requestId)")
                                    }
                                }

                                if !store.pendingCostHolds.isEmpty {
                                    sectionHeader(
                                        store.tx("花费等待", "Cost Holds"),
                                        count: store.pendingCostHolds.count
                                    )
                                    ForEach(store.pendingCostHolds) { hold in
                                        PendingCostHoldCard(
                                            hold: hold,
                                            store: store,
                                            isReadOnly: store.activeServer?.scope.allowsWrites == false,
                                            onContinue: {
                                                Task { await store.decideCostHold(hold, decision: "continue") }
                                            },
                                            onStop: {
                                                Task { await store.decideCostHold(hold, decision: "stop") }
                                            }
                                        )
                                        .id("costhold-\(hold.holdId)")
                                    }
                                } else if let snapshot = store.snapshot, !snapshot.costHoldTasks.isEmpty {
                                    sectionHeader(
                                        store.tx("花费等待", "Cost Holds"),
                                        count: snapshot.costHoldTasks.count
                                    )
                                    ForEach(snapshot.costHoldTasks) { task in
                                        CostHoldCard(
                                            task: task,
                                            store: store,
                                            isReadOnly: store.activeServer?.scope.allowsWrites == false,
                                            onRelease: {
                                                Task { await store.releaseCostHold(taskId: task.taskId) }
                                            },
                                            onInspect: {
                                                store.highlightedTaskId = task.taskId
                                                store.selectedTab = .workbench
                                            }
                                        )
                                        .id("hold-\(task.taskId)")
                                    }
                                }
                            }
                            .padding(16)
                        }
                        .background(LooperTheme.groupedBackground)
                        .refreshable {
                            await store.refreshBootstrap()
                            await store.refreshInboxExtras()
                        }
                        .onChange(of: store.highlightedGateId) { _, gateId in
                            if let gateId {
                                withAnimation { proxy.scrollTo("gate-\(gateId)", anchor: .top) }
                            }
                        }
                        .onChange(of: store.highlightedClientRequestId) { _, requestId in
                            if let requestId {
                                withAnimation { proxy.scrollTo("cr-\(requestId)", anchor: .top) }
                            }
                        }
                        .onChange(of: store.highlightedDesktopApprovalId) { _, desktopId in
                            if let desktopId {
                                withAnimation { proxy.scrollTo("desktop-\(desktopId)", anchor: .top) }
                            }
                        }
                        .onChange(of: store.highlightedWorkItemId) { _, itemId in
                            if let itemId {
                                withAnimation { proxy.scrollTo("workitem-\(itemId)", anchor: .top) }
                            }
                        }
                    }
                } else if case .hostOffline(let slug, let message) = store.connectionState {
                    ScrollView {
                        ContentUnavailableView {
                            Label(
                                slug.map { store.tx("主机「\($0)」离线", "Host '\($0)' Offline") }
                                    ?? store.tx("主机离线", "Host Offline"),
                                systemImage: "desktopcomputer.trianglebadge.exclamationmark"
                            )
                        } description: {
                            Text(
                                store.tx(
                                    "\(message)\n设备配对已保留，主机恢复在线后将自动重连。",
                                    "\(message)\nYour pairing is preserved and will reconnect once your host is back online."
                                )
                            )
                        } actions: {
                            Button(store.tx("重试", "Retry")) {
                                Task {
                                    await store.refreshBootstrap()
                                    if store.connectionState == .connected {
                                        store.startEventStream()
                                    }
                                }
                            }
                            .buttonStyle(.borderedProminent)
                            .tint(LooperTheme.warning)
                        }
                        .padding(.top, 80)
                    }
                    .background(LooperTheme.groupedBackground)
                    .refreshable {
                        await store.refreshBootstrap()
                    }
                } else if let error = activeErrorMessage {
                    ScrollView {
                        ContentUnavailableView {
                            Label(
                                store.tx("无法加载待处理事项", "Unable to Load Inbox"),
                                systemImage: "exclamationmark.triangle.fill"
                            )
                        } description: {
                            Text(error)
                        } actions: {
                            Button(store.tx("重试", "Retry")) {
                                Task { await store.refreshBootstrap() }
                            }
                            .buttonStyle(.borderedProminent)
                        }
                        .padding(.top, 80)
                    }
                    .background(LooperTheme.groupedBackground)
                    .refreshable {
                        await store.refreshBootstrap()
                    }
                } else if store.snapshot == nil && (store.isRefreshing || store.connectionState == .connecting) {
                    ProgressView(store.tx("正在加载待处理事项...", "Loading inbox..."))
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                        .background(LooperTheme.groupedBackground)
                } else {
                    ScrollView {
                        ContentUnavailableView(
                            store.tx("全部已处理", "All Caught Up"),
                            systemImage: "checkmark.seal.fill",
                            description: Text(
                                store.tx(
                                    "当前没有待审批的门禁、客户端确认或花费等待。",
                                    "No pending gates, client confirmations, or cost holds right now."
                                )
                            )
                        )
                        .padding(.top, 80)
                    }
                    .background(LooperTheme.groupedBackground)
                    .refreshable {
                        await store.refreshBootstrap()
                    }
                }
            }
            .navigationTitle(store.tx("待你处理", "Needs You"))
            .sheet(item: $selectedWorkItem) { item in
                WorkItemDetailSheet(initialItem: item, store: store)
            }
            .task(id: store.activeServerId) {
                await store.refreshInboxExtras()
            }
            .toolbar {
                ToolbarItem(placement: .topBarTrailing) {
                    Button {
                        Task {
                            await store.refreshBootstrap()
                            await store.refreshInboxExtras()
                        }
                    } label: {
                        Image(systemName: "arrow.clockwise")
                    }
                    .accessibilityLabel(store.tx("刷新", "Refresh"))
                }
            }
        }
    }

    private func sectionHeader(_ title: String, count: Int) -> some View {
        HStack {
            Text(title)
                .font(.footnote.weight(.semibold))
                .foregroundStyle(.secondary)
                .textCase(.uppercase)
            Spacer()
            Text("\(count)")
                .font(.caption.monospacedDigit().weight(.semibold))
                .foregroundStyle(.secondary)
        }
        .padding(.horizontal, 4)
        .padding(.top, 4)
    }
}

private struct GateApprovalCard: View {
    let gate: GateItem
    let store: LooperStore
    let isReadOnly: Bool
    let isHighlighted: Bool
    let onReply: (String, String?, String?) -> Void

    @State private var customReply: String = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack(alignment: .top) {
                VStack(alignment: .leading, spacing: 2) {
                    Text(gate.taskName)
                        .font(.caption.weight(.semibold))
                        .foregroundStyle(.secondary)
                    Text(gate.topic)
                        .font(.headline)
                }
                Spacer()
                StatusPill(store.tx("门禁", "Gate"), color: LooperTheme.warning)
            }

            if !gate.findings.isEmpty {
                Text(gate.findings)
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
                    .lineLimit(5)
            }

            if let openItem = gate.agenda.first(where: { $0.status == "open" }) {
                VStack(alignment: .leading, spacing: 8) {
                    Text(openItem.question)
                        .font(.subheadline.weight(.medium))
                    if !openItem.options.isEmpty {
                        FlowOptionButtons(options: openItem.options, disabled: isReadOnly) { option in
                            LooperHaptics.success()
                            onReply(option, openItem.id, option)
                        }
                    }
                }
            }

            HStack(spacing: 8) {
                TextField(store.tx("回复门禁...", "Reply to gate..."), text: $customReply)
                    .textFieldStyle(.roundedBorder)
                    .disabled(isReadOnly)

                Button(store.tx("发送", "Send")) {
                    let trimmed = customReply.trimmingCharacters(in: .whitespacesAndNewlines)
                    guard !trimmed.isEmpty else { return }
                    customReply = ""
                    LooperHaptics.success()
                    onReply(trimmed, nil, nil)
                }
                .buttonStyle(.bordered)
                .disabled(isReadOnly || customReply.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
            }

            HStack(spacing: 10) {
                Button {
                    LooperHaptics.success()
                    onReply("Approved", nil, nil)
                } label: {
                    Label(store.tx("批准", "Approve"), systemImage: "checkmark.circle.fill")
                        .frame(maxWidth: .infinity)
                }
                .buttonStyle(.borderedProminent)
                .tint(LooperTheme.success)
                .disabled(isReadOnly)

                Button(role: .destructive) {
                    LooperHaptics.warning()
                    onReply("Hold — please pause and wait for further instructions.", nil, nil)
                } label: {
                    Label(store.tx("暂缓", "Hold"), systemImage: "hand.raised.fill")
                        .frame(maxWidth: .infinity)
                }
                .buttonStyle(.bordered)
                .disabled(isReadOnly)
            }
        }
        .padding(16)
        .background(LooperTheme.cardBackground, in: RoundedRectangle(cornerRadius: 16, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 16, style: .continuous)
                .stroke(isHighlighted ? LooperTheme.accent : LooperTheme.separator.opacity(0.3), lineWidth: isHighlighted ? 2 : 0.5)
        )
    }
}

private struct FlowOptionButtons: View {
    let options: [String]
    let disabled: Bool
    let onSelect: (String) -> Void

    var body: some View {
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 8) {
                ForEach(options, id: \.self) { option in
                    Button(option) {
                        onSelect(option)
                    }
                    .font(.caption.weight(.medium))
                    .buttonStyle(.bordered)
                    .disabled(disabled)
                }
            }
        }
    }
}

private struct ClientConfirmCard: View {
    let request: ClientConfirmRequest
    let store: LooperStore
    let isReadOnly: Bool
    let isHighlighted: Bool
    let onConfirm: () -> Void
    let onDecline: (String?) -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack(alignment: .top) {
                VStack(alignment: .leading, spacing: 2) {
                    Text(request.client.name)
                        .font(.caption.weight(.semibold))
                        .foregroundStyle(.secondary)
                    Text(request.operation)
                        .font(.headline.monospaced())
                }
                Spacer()
                StatusPill(store.tx("确认", "Confirm"), color: LooperTheme.info)
            }

            if !request.shown.isEmpty {
                VStack(alignment: .leading, spacing: 4) {
                    ForEach(request.shown, id: \.self) { line in
                        Text(line)
                            .font(.subheadline)
                            .foregroundStyle(.primary)
                    }
                }
                .padding(10)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
            }

            HStack(spacing: 10) {
                Button {
                    LooperHaptics.success()
                    onConfirm()
                } label: {
                    Label(store.tx("允许", "Approve"), systemImage: "checkmark.shield.fill")
                        .frame(maxWidth: .infinity)
                }
                .buttonStyle(.borderedProminent)
                .tint(LooperTheme.accent)
                .disabled(isReadOnly)

                Button(role: .destructive) {
                    LooperHaptics.warning()
                    onDecline("Declined from Looper iOS")
                } label: {
                    Label(store.tx("拒绝", "Decline"), systemImage: "xmark.circle")
                        .frame(maxWidth: .infinity)
                }
                .buttonStyle(.bordered)
                .disabled(isReadOnly)
            }
        }
        .padding(16)
        .background(LooperTheme.cardBackground, in: RoundedRectangle(cornerRadius: 16, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 16, style: .continuous)
                .stroke(isHighlighted ? LooperTheme.accent : LooperTheme.separator.opacity(0.3), lineWidth: isHighlighted ? 2 : 0.5)
        )
    }
}

private struct DesktopApprovalCard: View {
    let item: DesktopApprovalItem
    let store: LooperStore
    let isReadOnly: Bool
    let isHighlighted: Bool
    let onApproveOnce: () -> Void
    let onApproveSession: () -> Void
    let onDeny: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack(alignment: .top) {
                VStack(alignment: .leading, spacing: 2) {
                    Text(item.bundleId)
                        .font(.caption.monospaced().weight(.semibold))
                        .foregroundStyle(.secondary)
                    Text(item.title)
                        .font(.headline)
                }
                Spacer()
                StatusPill(
                    item.kind == "grant"
                        ? store.tx("桌面授权", "Desktop Grant")
                        : store.tx("桌面操作", "Desktop Action"),
                    color: LooperTheme.info
                )
            }

            if !item.detail.isEmpty {
                Text(item.detail)
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
                    .lineLimit(4)
            }

            if item.requiresForeground || item.isSecure {
                HStack(spacing: 8) {
                    if item.requiresForeground {
                        Label(store.tx("需前台窗口", "Foreground Required"), systemImage: "macwindow")
                            .font(.caption2.weight(.medium))
                            .foregroundStyle(LooperTheme.warning)
                    }
                    if item.isSecure {
                        Label(store.tx("安全输入域", "Secure Field"), systemImage: "lock.shield")
                            .font(.caption2.weight(.medium))
                            .foregroundStyle(LooperTheme.danger)
                    }
                }
            }

            HStack(spacing: 10) {
                Button {
                    LooperHaptics.success()
                    if item.kind == "grant" {
                        onApproveSession()
                    } else {
                        onApproveOnce()
                    }
                } label: {
                    Label(
                        item.kind == "grant"
                            ? store.tx("本次会话允许", "Approve Session")
                            : store.tx("单次允许", "Approve Once"),
                        systemImage: "checkmark.circle.fill"
                    )
                    .frame(maxWidth: .infinity)
                }
                .buttonStyle(.borderedProminent)
                .tint(LooperTheme.success)
                .disabled(isReadOnly)

                Button(role: .destructive) {
                    LooperHaptics.warning()
                    onDeny()
                } label: {
                    Label(store.tx("拒绝", "Deny"), systemImage: "xmark.circle")
                        .frame(maxWidth: .infinity)
                }
                .buttonStyle(.bordered)
                .disabled(isReadOnly)
            }
        }
        .padding(16)
        .background(LooperTheme.cardBackground, in: RoundedRectangle(cornerRadius: 16, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 16, style: .continuous)
                .stroke(isHighlighted ? LooperTheme.accent : LooperTheme.separator.opacity(0.3), lineWidth: isHighlighted ? 2 : 0.5)
        )
    }
}

private struct PendingCostHoldCard: View {
    let hold: CostHoldItem
    let store: LooperStore
    let isReadOnly: Bool
    let onContinue: () -> Void
    let onStop: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                VStack(alignment: .leading, spacing: 2) {
                    Text("\(hold.scope.capitalized) · \(hold.scopeRef)")
                        .font(.caption.monospaced())
                        .foregroundStyle(.secondary)
                    Text(store.tx("花费等待 #\(hold.holdId)", "Cost Hold #\(hold.holdId)"))
                        .font(.headline)
                }
                Spacer()
                StatusPill(store.tx("花费等待", "Cost Hold"), color: LooperTheme.danger)
            }

            if let spent = hold.spentUsd, let limit = hold.limitUsd {
                Text(
                    store.tx(
                        String(format: "已花费 $%.2f / 上限 $%.2f（%@）", spent, limit, hold.reason),
                        String(format: "Spent $%.2f / Limit $%.2f (%@)", spent, limit, hold.reason)
                    )
                )
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
            } else {
                Text(store.tx("原因：\(hold.reason)", "Reason: \(hold.reason)"))
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
            }

            HStack(spacing: 10) {
                Button {
                    LooperHaptics.success()
                    onContinue()
                } label: {
                    Label(store.tx("继续放行", "Continue"), systemImage: "play.circle.fill")
                        .frame(maxWidth: .infinity)
                }
                .buttonStyle(.borderedProminent)
                .tint(LooperTheme.success)
                .disabled(isReadOnly)

                Button(role: .destructive) {
                    LooperHaptics.warning()
                    onStop()
                } label: {
                    Label(store.tx("停止", "Stop"), systemImage: "stop.circle")
                        .frame(maxWidth: .infinity)
                }
                .buttonStyle(.bordered)
                .disabled(isReadOnly)
            }
        }
        .padding(16)
        .background(LooperTheme.cardBackground, in: RoundedRectangle(cornerRadius: 16, style: .continuous))
    }
}

private struct CostHoldCard: View {
    let task: TaskSummary
    let store: LooperStore
    let isReadOnly: Bool
    let onRelease: () -> Void
    let onInspect: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Text(task.name)
                    .font(.headline)
                Spacer()
                StatusPill(store.tx("花费等待", "Cost Hold"), color: LooperTheme.danger)
            }

            if let cost = task.costUsd {
                Text(
                    store.tx(
                        String(format: "当前花费：$%.2f。可放行继续执行或查看任务详情。", cost),
                        String(format: "Current spend: $%.2f. Release hold or inspect task details.", cost)
                    )
                )
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
            }

            HStack(spacing: 10) {
                Button {
                    LooperHaptics.success()
                    onRelease()
                } label: {
                    Label(store.tx("继续放行", "Release Hold"), systemImage: "play.circle.fill")
                        .frame(maxWidth: .infinity)
                }
                .buttonStyle(.borderedProminent)
                .tint(LooperTheme.success)
                .disabled(isReadOnly)

                Button {
                    LooperHaptics.impactLight()
                    onInspect()
                } label: {
                    Label(store.tx("查看任务", "Open Task"), systemImage: "arrow.right.circle")
                        .frame(maxWidth: .infinity)
                }
                .buttonStyle(.bordered)
            }
        }
        .padding(16)
        .background(LooperTheme.cardBackground, in: RoundedRectangle(cornerRadius: 16, style: .continuous))
    }
}

/// Unified modal confirmation sheet presented whenever any `/api/v1/*` action returns HTTP `202 needs_confirmation`.
struct ConfirmationChallengeSheet: View {
    let challenge: ConfirmationChallenge
    @Bindable var store: LooperStore
    @Environment(\.dismiss) private var dismiss
    @State private var isConfirming: Bool = false

    var body: some View {
        NavigationStack {
            VStack(spacing: 18) {
                Image(systemName: "checkmark.shield.fill")
                    .font(.system(size: 44, weight: .light))
                    .foregroundStyle(LooperTheme.warning)
                    .padding(.top, 12)

                Text(challenge.actionTitle ?? store.tx("需要操作者二次确认", "Operator Confirmation Required"))
                    .font(.title3.weight(.semibold))

                VStack(alignment: .leading, spacing: 8) {
                    Text(
                        challenge.impact.isEmpty
                            ? store.tx("请确认是否执行此高影响操作。", "Please confirm you want to proceed with this high-impact action.")
                            : challenge.impact
                    )
                        .font(.subheadline)
                        .foregroundStyle(.primary)
                    Text("\(store.tx("确认 ID", "Confirmation ID")): \(challenge.confirmationId)")
                        .font(.caption2.monospaced())
                        .foregroundStyle(.secondary)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(14)
                .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 14, style: .continuous))

                Spacer()

                HStack(spacing: 12) {
                    Button(store.tx("取消", "Cancel"), role: .cancel) {
                        store.dismissPendingConfirmation()
                        dismiss()
                    }
                    .buttonStyle(.bordered)
                    .frame(maxWidth: .infinity)
                    .disabled(isConfirming)

                    Button {
                        isConfirming = true
                        LooperHaptics.success()
                        Task {
                            await store.confirmPendingAction()
                            isConfirming = false
                            dismiss()
                        }
                    } label: {
                        Group {
                            if isConfirming {
                                ProgressView()
                            } else {
                                Label(store.tx("确认执行", "Confirm"), systemImage: "checkmark.circle.fill")
                            }
                        }
                        .frame(maxWidth: .infinity)
                    }
                    .buttonStyle(.borderedProminent)
                    .tint(LooperTheme.warning)
                    .disabled(isConfirming)
                }
            }
            .padding(20)
            .navigationTitle(store.tx("操作确认 (202)", "Confirm Action (202)"))
            .navigationBarTitleDisplayMode(.inline)
        }
        .presentationDetents([.medium])
    }
}
