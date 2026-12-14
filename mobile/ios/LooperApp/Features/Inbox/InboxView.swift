import LooperKit
import SwiftUI

/// Primary Tab 3: Unified "Needs You" inbox combining Pending Gates,
/// Client Confirmation Requests, and Cost Holds with thumb-zone actions.
struct InboxView: View {
    @Bindable var store: LooperStore

    private var activeErrorMessage: String? {
        if let message = store.lastErrorMessage, !message.isEmpty {
            return message
        }
        if case .error(let message) = store.connectionState, !message.isEmpty {
            return message
        }
        return nil
    }

    var body: some View {
        NavigationStack {
            Group {
                if store.activeServer == nil {
                    UnpairedPromptView {
                        store.selectedTab = .servers
                    }
                } else if let snapshot = store.snapshot, snapshot.totalInboxCount > 0 {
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
                                        Button("Retry") {
                                            Task { await store.refreshBootstrap() }
                                        }
                                        .font(.caption.weight(.semibold))
                                        .buttonStyle(.bordered)
                                        .controlSize(.mini)
                                    }
                                    .padding(12)
                                    .background(LooperTheme.danger.opacity(0.1), in: RoundedRectangle(cornerRadius: 12))
                                }

                                if !snapshot.pendingGates.isEmpty {
                                    sectionHeader("User Gates", count: snapshot.pendingGates.count)
                                    ForEach(snapshot.pendingGates) { gate in
                                        GateApprovalCard(
                                            gate: gate,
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

                                if !snapshot.pendingClientRequests.isEmpty {
                                    sectionHeader("Client Confirmations", count: snapshot.pendingClientRequests.count)
                                    ForEach(snapshot.pendingClientRequests) { request in
                                        ClientConfirmCard(
                                            request: request,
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

                                if !snapshot.costHoldTasks.isEmpty {
                                    sectionHeader("Cost Holds", count: snapshot.costHoldTasks.count)
                                    ForEach(snapshot.costHoldTasks) { task in
                                        CostHoldCard(task: task) {
                                            store.highlightedTaskId = task.taskId
                                            store.selectedTab = .workbench
                                        }
                                        .id("hold-\(task.taskId)")
                                    }
                                }
                            }
                            .padding(16)
                        }
                        .background(LooperTheme.groupedBackground)
                        .refreshable {
                            await store.refreshBootstrap()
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
                    }
                } else if case .hostOffline(let slug, let message) = store.connectionState {
                    ScrollView {
                        ContentUnavailableView {
                            Label(
                                slug.map { "Host '\($0)' Offline" } ?? "Host Offline",
                                systemImage: "desktopcomputer.trianglebadge.exclamationmark"
                            )
                        } description: {
                            Text("\(message)\nYour pairing is preserved and will reconnect once your host is back online.")
                        } actions: {
                            Button("Retry") {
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
                            Label("Unable to Load Inbox", systemImage: "exclamationmark.triangle.fill")
                        } description: {
                            Text(error)
                        } actions: {
                            Button("Retry") {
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
                    ProgressView("Loading inbox...")
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                        .background(LooperTheme.groupedBackground)
                } else {
                    ScrollView {
                        ContentUnavailableView(
                            "All Caught Up",
                            systemImage: "checkmark.seal.fill",
                            description: Text("No pending gates, client confirmations, or cost holds right now.")
                        )
                        .padding(.top, 80)
                    }
                    .background(LooperTheme.groupedBackground)
                    .refreshable {
                        await store.refreshBootstrap()
                    }
                }
            }
            .navigationTitle("Needs You")
            .toolbar {
                ToolbarItem(placement: .topBarTrailing) {
                    Button {
                        Task { await store.refreshBootstrap() }
                    } label: {
                        Image(systemName: "arrow.clockwise")
                    }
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
                StatusPill("Gate", color: LooperTheme.warning)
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
                TextField("Reply to gate...", text: $customReply)
                    .textFieldStyle(.roundedBorder)
                    .disabled(isReadOnly)

                Button("Send") {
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
                    Label("Approve", systemImage: "checkmark.circle.fill")
                        .frame(maxWidth: .infinity)
                }
                .buttonStyle(.borderedProminent)
                .tint(LooperTheme.success)
                .disabled(isReadOnly)

                Button(role: .destructive) {
                    LooperHaptics.warning()
                    onReply("Hold — please pause and wait for further instructions.", nil, nil)
                } label: {
                    Label("Hold", systemImage: "hand.raised.fill")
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
                StatusPill("Confirm", color: LooperTheme.info)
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
                    Label("Approve", systemImage: "checkmark.shield.fill")
                        .frame(maxWidth: .infinity)
                }
                .buttonStyle(.borderedProminent)
                .tint(LooperTheme.accent)
                .disabled(isReadOnly)

                Button(role: .destructive) {
                    LooperHaptics.warning()
                    onDecline("Declined from Looper iOS")
                } label: {
                    Label("Decline", systemImage: "xmark.circle")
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

private struct CostHoldCard: View {
    let task: TaskSummary
    let onInspect: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Text(task.name)
                    .font(.headline)
                Spacer()
                StatusPill("Cost Hold", color: LooperTheme.danger)
            }

            if let cost = task.costUsd {
                Text(String(format: "Current spend: $%.2f. Open task detail to review budget or resume.", cost))
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
            }

            Button {
                LooperHaptics.impactLight()
                onInspect()
            } label: {
                Label("Inspect Task", systemImage: "arrow.right.circle.fill")
                    .frame(maxWidth: .infinity)
            }
            .buttonStyle(.borderedProminent)
        }
        .padding(16)
        .background(LooperTheme.cardBackground, in: RoundedRectangle(cornerRadius: 16, style: .continuous))
    }
}
