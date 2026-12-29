import LooperKit
import SwiftUI

// MARK: - Needs You Decision Card

/// Interactive human-readable `Needs You` decision card for unified M1 Work Items.
/// Supports structured single/multi-select options, recommended badges, free-text answers,
/// inline HTTP 409 optimistic-lock conflict recovery, and read-only device guards.
struct NeedsYouWorkItemCard: View {
    let item: WorkItem
    @Bindable var store: LooperStore
    let isReadOnly: Bool
    let isHighlighted: Bool
    var onOpenDetail: (() -> Void)? = nil

    @State private var selectedKeysByAskId: [String: [String]] = [:]
    @State private var freeTextByAskId: [String: String] = [:]
    @State private var isSubmitting: Bool = false
    @State private var isReloading: Bool = false
    @State private var conflictError: WorkItemConflict?
    @State private var inlineError: String?

    private var canSubmit: Bool {
        guard !isReadOnly, !isSubmitting, !isReloading else { return false }
        if item.asks.isEmpty {
            return true
        }
        return item.asks.allSatisfy { ask in
            let selected = selectedKeysByAskId[ask.id] ?? []
            let freeText = (freeTextByAskId[ask.id] ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            if ask.options.isEmpty {
                return !freeText.isEmpty
            }
            if !selected.isEmpty {
                return true
            }
            return ask.allowFreeText && !freeText.isEmpty
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            // Header
            HStack(alignment: .top, spacing: 8) {
                VStack(alignment: .leading, spacing: 3) {
                    HStack(spacing: 6) {
                        priorityBadge
                        Text("v\(item.version)")
                            .font(.caption2.monospacedDigit())
                            .foregroundStyle(.secondary)
                    }
                    Text(item.title)
                        .font(.headline)
                        .foregroundStyle(.primary)
                }
                Spacer(minLength: 8)
                StatusPill(store.tx("待你决策", "Needs You"), color: LooperTheme.warning)
            }

            if !item.summary.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                Text(item.summary)
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
                    .lineLimit(5)
            }

            // Inline 409 conflict recovery banner
            if let conflict = conflictError {
                conflictBanner(conflict)
            }

            // Inline dismissible error banner
            if let inlineError {
                HStack(alignment: .top, spacing: 8) {
                    Image(systemName: "exclamationmark.octagon.fill")
                        .foregroundStyle(LooperTheme.danger)
                    Text(inlineError)
                        .font(.caption)
                        .foregroundStyle(LooperTheme.danger)
                        .frame(maxWidth: .infinity, alignment: .leading)
                    Button {
                        self.inlineError = nil
                    } label: {
                        Image(systemName: "xmark.circle.fill")
                            .foregroundStyle(.secondary)
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel(store.tx("关闭错误提示", "Dismiss error"))
                }
                .padding(10)
                .background(LooperTheme.danger.opacity(0.1), in: RoundedRectangle(cornerRadius: 10, style: .continuous))
            }

            // Structured Asks
            ForEach(item.asks) { ask in
                askBlock(ask)
            }

            // Actions
            HStack(spacing: 10) {
                Button {
                    Task { await submitAnswers() }
                } label: {
                    HStack(spacing: 6) {
                        if isSubmitting {
                            ProgressView().controlSize(.small)
                        } else {
                            Image(systemName: "paperplane.fill")
                        }
                        Text(store.tx("提交决策", "Submit Decision"))
                            .font(.subheadline.weight(.semibold))
                    }
                    .frame(maxWidth: .infinity)
                }
                .buttonStyle(.borderedProminent)
                .tint(LooperTheme.accent)
                .disabled(!canSubmit)

                Menu {
                    if let onOpenDetail {
                        Button {
                            onOpenDetail()
                        } label: {
                            Label(store.tx("查看详情与历史", "View Details & History"), systemImage: "info.circle")
                        }
                    }
                    if !isReadOnly {
                        Button {
                            Task { await markDone() }
                        } label: {
                            Label(store.tx("直接标记完成", "Mark Done"), systemImage: "checkmark.circle")
                        }
                        Button(role: .destructive) {
                            Task { await cancelItem() }
                        } label: {
                            Label(store.tx("取消此事项", "Cancel Work Item"), systemImage: "xmark.circle")
                        }
                    }
                } label: {
                    Image(systemName: "ellipsis.circle")
                        .font(.title3)
                        .frame(width: 36, height: 36)
                }
                .buttonStyle(.bordered)
                .accessibilityLabel(store.tx("更多操作", "More actions"))
            }

            if isReadOnly {
                Label(
                    store.tx("当前设备为只读配对，无法提交决策。", "This device is paired read-only and cannot submit decisions."),
                    systemImage: "lock.fill"
                )
                .font(.caption2)
                .foregroundStyle(.secondary)
            }
        }
        .padding(16)
        .background(LooperTheme.cardBackground, in: RoundedRectangle(cornerRadius: 16, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 16, style: .continuous)
                .stroke(
                    isHighlighted ? LooperTheme.accent : LooperTheme.separator.opacity(0.35),
                    lineWidth: isHighlighted ? 2 : 0.6
                )
        )
        .onAppear {
            seedRecommendedDefaultsIfNeeded()
        }
        .onChange(of: item.version) { _, _ in
            conflictError = nil
            seedRecommendedDefaultsIfNeeded()
        }
    }

    @ViewBuilder
    private var priorityBadge: some View {
        switch item.parsedPriority {
        case .urgent:
            StatusPill(store.tx("紧急", "Urgent"), color: LooperTheme.danger)
        case .high:
            StatusPill(store.tx("高优先级", "High"), color: LooperTheme.warning)
        case .low:
            StatusPill(store.tx("低优先级", "Low"), color: .secondary)
        case .normal, .unknown:
            EmptyView()
        }
    }

    private func askBlock(_ ask: WorkItemAsk) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                Text(ask.question)
                    .font(.subheadline.weight(.semibold))
                    .foregroundStyle(.primary)
                if ask.multiSelect {
                    Text(store.tx("可多选", "Multi-select"))
                        .font(.caption2.weight(.medium))
                        .foregroundStyle(.secondary)
                }
            }

            if !ask.options.isEmpty {
                VStack(spacing: 8) {
                    ForEach(Array(ask.options.enumerated()), id: \.element.key) { index, option in
                        let isSelected = (selectedKeysByAskId[ask.id] ?? []).contains(option.key)
                        let isRecommended = ask.recommendedIndex == index
                        Button {
                            LooperHaptics.impactLight()
                            toggleOption(option.key, for: ask)
                        } label: {
                            HStack(alignment: .top, spacing: 10) {
                                Image(systemName: optionIconName(selected: isSelected, multiSelect: ask.multiSelect))
                                    .font(.body)
                                    .foregroundStyle(isSelected ? LooperTheme.accent : .secondary)
                                    .padding(.top, 1)

                                VStack(alignment: .leading, spacing: 2) {
                                    HStack(spacing: 6) {
                                        Text(option.label)
                                            .font(.subheadline.weight(.medium))
                                            .foregroundStyle(.primary)
                                            .multilineTextAlignment(.leading)
                                        if isRecommended {
                                            Text(store.tx("推荐", "Recommended"))
                                                .font(.caption2.weight(.semibold))
                                                .padding(.horizontal, 6)
                                                .padding(.vertical, 2)
                                                .foregroundStyle(LooperTheme.accent)
                                                .background(LooperTheme.accent.opacity(0.14), in: Capsule())
                                        }
                                    }
                                    if let desc = option.description?.trimmingCharacters(in: .whitespacesAndNewlines),
                                       !desc.isEmpty {
                                        Text(desc)
                                            .font(.caption)
                                            .foregroundStyle(.secondary)
                                            .multilineTextAlignment(.leading)
                                    }
                                }
                                Spacer(minLength: 0)
                            }
                            .padding(11)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .background(
                                isSelected ? LooperTheme.accent.opacity(0.12) : LooperTheme.secondaryBackground,
                                in: RoundedRectangle(cornerRadius: 12, style: .continuous)
                            )
                            .overlay(
                                RoundedRectangle(cornerRadius: 12, style: .continuous)
                                    .stroke(
                                        isSelected ? LooperTheme.accent : LooperTheme.separator.opacity(0.45),
                                        lineWidth: isSelected ? 1.2 : 0.6
                                    )
                            )
                        }
                        .buttonStyle(.plain)
                        .disabled(isReadOnly || isSubmitting)
                        .accessibilityAddTraits(isSelected ? .isSelected : [])
                        .accessibilityLabel(
                            isRecommended
                                ? "\(option.label), \(store.tx("推荐", "Recommended"))"
                                : option.label
                        )
                    }
                }
            }

            if ask.allowFreeText || ask.options.isEmpty {
                let binding = Binding<String>(
                    get: { freeTextByAskId[ask.id] ?? "" },
                    set: { freeTextByAskId[ask.id] = $0 }
                )
                TextField(
                    ask.options.isEmpty
                        ? store.tx("输入你的决定或说明...", "Enter your decision or note...")
                        : store.tx("补充说明（可选）...", "Additional note (optional)..."),
                    text: binding,
                    axis: .vertical
                )
                .lineLimit(1...4)
                .font(.subheadline)
                .textFieldStyle(.roundedBorder)
                .disabled(isReadOnly || isSubmitting)
                .accessibilityLabel(store.tx("自由输入回答", "Free text answer"))
            }
        }
        .padding(12)
        .background(LooperTheme.secondaryBackground.opacity(0.45), in: RoundedRectangle(cornerRadius: 12, style: .continuous))
    }

    private func conflictBanner(_ conflict: WorkItemConflict) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 6) {
                Image(systemName: "exclamationmark.triangle.fill")
                    .foregroundStyle(LooperTheme.warning)
                Text(store.tx("事项状态已更新（409 冲突）", "Item Updated Concurrently (409 Conflict)"))
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(LooperTheme.warning)
                Spacer()
                Button {
                    conflictError = nil
                } label: {
                    Image(systemName: "xmark.circle.fill")
                        .foregroundStyle(.secondary)
                }
                .buttonStyle(.plain)
                .accessibilityLabel(store.tx("关闭冲突提示", "Dismiss conflict"))
            }

            Text(conflictSummaryText(conflict))
                .font(.caption)
                .foregroundStyle(.primary)

            Button {
                Task { await reloadLatestItem() }
            } label: {
                HStack(spacing: 5) {
                    if isReloading {
                        ProgressView().controlSize(.mini)
                    } else {
                        Image(systemName: "arrow.clockwise")
                    }
                    Text(store.tx("刷新最新版本", "Reload Latest"))
                        .font(.caption.weight(.semibold))
                }
            }
            .buttonStyle(.borderedProminent)
            .tint(LooperTheme.warning)
            .controlSize(.small)
            .disabled(isReloading)
        }
        .padding(12)
        .background(LooperTheme.warning.opacity(0.12), in: RoundedRectangle(cornerRadius: 12, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 12, style: .continuous)
                .stroke(LooperTheme.warning.opacity(0.35), lineWidth: 0.6)
        )
    }

    private func conflictSummaryText(_ conflict: WorkItemConflict) -> String {
        if let ver = conflict.currentVersion {
            return store.tx(
                "服务端最新版本为 v\(ver)（当前为 v\(item.version)）。请刷新后确认最新问题再提交。",
                "Server is now at v\(ver) (this card shows v\(item.version)). Reload to review the latest state before retrying."
            )
        }
        if let state = conflict.currentStatus, !state.isEmpty {
            return store.tx(
                "该事项当前状态已变为「\(store.localizedStatusLabel(state))」，请刷新查看。",
                "This work item is now '\(store.localizedStatusLabel(state))'. Reload to sync."
            )
        }
        return conflict.message.isEmpty
            ? store.tx("事项已在其他端更新，请刷新后重试。", "This work item changed elsewhere. Reload and try again.")
            : conflict.message
    }

    private func optionIconName(selected: Bool, multiSelect: Bool) -> String {
        if multiSelect {
            return selected ? "checkmark.square.fill" : "square"
        }
        return selected ? "largecircle.fill.circle" : "circle"
    }

    private func toggleOption(_ key: String, for ask: WorkItemAsk) {
        var current = selectedKeysByAskId[ask.id] ?? []
        if ask.multiSelect {
            if let idx = current.firstIndex(of: key) {
                current.remove(at: idx)
            } else {
                current.append(key)
            }
        } else {
            current = [key]
        }
        selectedKeysByAskId[ask.id] = current
    }

    private func seedRecommendedDefaultsIfNeeded() {
        for ask in item.asks {
            let existing = selectedKeysByAskId[ask.id] ?? []
            guard existing.isEmpty else { continue }
            if let recommended = ask.recommendedOption {
                selectedKeysByAskId[ask.id] = [recommended.key]
            }
        }
    }

    private func submitAnswers() async {
        isSubmitting = true
        conflictError = nil
        inlineError = nil
        defer { isSubmitting = false }

        let builtAnswers: [WorkItemAnswer] = item.asks.map { ask in
            let selected = selectedKeysByAskId[ask.id] ?? []
            let rawText = (freeTextByAskId[ask.id] ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            return WorkItemAnswer(
                askId: ask.id,
                selected: selected,
                freeText: rawText.isEmpty ? nil : rawText
            )
        }

        let result = await store.answerWorkItem(item, answers: builtAnswers)
        switch result {
        case .success:
            LooperHaptics.success()
        case .failure(let error):
            LooperHaptics.warning()
            if case .workItemConflict(let conflict) = error {
                conflictError = conflict
            } else {
                inlineError = error.localizedDescription
            }
        }
    }

    private func markDone() async {
        isSubmitting = true
        conflictError = nil
        inlineError = nil
        defer { isSubmitting = false }
        let result = await store.completeWorkItem(item)
        switch result {
        case .success:
            LooperHaptics.success()
        case .failure(let error):
            LooperHaptics.warning()
            if case .workItemConflict(let conflict) = error {
                conflictError = conflict
            } else {
                inlineError = error.localizedDescription
            }
        }
    }

    private func cancelItem() async {
        isSubmitting = true
        conflictError = nil
        inlineError = nil
        defer { isSubmitting = false }
        let result = await store.cancelWorkItem(item)
        switch result {
        case .success:
            LooperHaptics.warning()
        case .failure(let error):
            LooperHaptics.warning()
            if case .workItemConflict(let conflict) = error {
                conflictError = conflict
            } else {
                inlineError = error.localizedDescription
            }
        }
    }

    private func reloadLatestItem() async {
        isReloading = true
        defer { isReloading = false }
        _ = try? await store.getWorkItemDetail(itemId: item.itemId, includeEvents: false, includeLinks: false)
        await store.refreshWorkItems()
        conflictError = nil
        inlineError = nil
    }
}

// MARK: - Compact Workbench Row

/// Compact Work Item row for `WorkbenchView`, surfacing status, waiting wake info, and Needs You count.
struct WorkItemCompactRow: View {
    let item: WorkItem
    let store: LooperStore

    private var statusColor: Color {
        switch item.parsedStatus {
        case .needsYou:
            return LooperTheme.warning
        case .inProgress:
            return LooperTheme.info
        case .waiting:
            return Color.purple
        case .done:
            return LooperTheme.success
        case .cancelled:
            return .secondary
        case .planned, .unknown:
            return LooperTheme.accent
        }
    }

    private var statusIcon: String {
        switch item.parsedStatus {
        case .needsYou:
            return "exclamationmark.bubble.fill"
        case .inProgress:
            return "bolt.circle.fill"
        case .waiting:
            return "clock.badge.checkmark"
        case .done:
            return "checkmark.circle.fill"
        case .cancelled:
            return "xmark.circle"
        case .planned, .unknown:
            return "list.bullet.circle"
        }
    }

    var body: some View {
        HStack(alignment: .top, spacing: 10) {
            Image(systemName: statusIcon)
                .font(.title3)
                .foregroundStyle(statusColor)
                .padding(.top, 1)

            VStack(alignment: .leading, spacing: 4) {
                HStack(alignment: .center, spacing: 6) {
                    Text(item.title)
                        .font(.subheadline.weight(.semibold))
                        .foregroundStyle(.primary)
                        .lineLimit(2)
                    Spacer(minLength: 4)
                    StatusPill(localizedWorkItemStatus(item.parsedStatus), color: statusColor)
                }

                if !item.summary.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                    Text(item.summary)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .lineLimit(2)
                }

                HStack(spacing: 8) {
                    if item.parsedStatus == .waiting, let wakeAt = item.wakeAt, !wakeAt.isEmpty {
                        Label(
                            store.tx("唤醒：\(shortTimestamp(wakeAt))", "Wake: \(shortTimestamp(wakeAt))"),
                            systemImage: "alarm"
                        )
                        .font(.caption2)
                        .foregroundStyle(Color.purple)
                    } else if item.parsedStatus == .needsYou && !item.asks.isEmpty {
                        Label(
                            store.tx("\(item.asks.count) 个待决问题", "\(item.asks.count) \(item.asks.count == 1 ? "question" : "questions")"),
                            systemImage: "questionmark.circle"
                        )
                        .font(.caption2.weight(.medium))
                        .foregroundStyle(LooperTheme.warning)
                    }

                    if item.parsedPriority == .urgent || item.parsedPriority == .high {
                        Text(
                            item.parsedPriority == .urgent
                                ? store.tx("紧急", "Urgent")
                                : store.tx("高优", "High")
                        )
                        .font(.caption2.weight(.semibold))
                        .foregroundStyle(item.parsedPriority == .urgent ? LooperTheme.danger : LooperTheme.warning)
                    }
                }
            }
        }
        .padding(.vertical, 4)
        .accessibilityElement(children: .combine)
    }

    private func localizedWorkItemStatus(_ status: WorkItemStatus) -> String {
        switch status {
        case .planned:
            return store.tx("计划中", "Planned")
        case .inProgress:
            return store.tx("进行中", "In Progress")
        case .waiting:
            return store.tx("等待唤醒", "Waiting")
        case .needsYou:
            return store.tx("待你决策", "Needs You")
        case .done:
            return store.tx("已完成", "Done")
        case .cancelled:
            return store.tx("已取消", "Cancelled")
        case .unknown:
            return store.localizedStatusLabel(item.status)
        }
    }

    private func shortTimestamp(_ raw: String) -> String {
        if raw.count >= 16 {
            return String(raw.prefix(16)).replacingOccurrences(of: "T", with: " ")
        }
        return raw
    }
}

// MARK: - Work Item Detail Sheet

/// Full detail sheet for a Work Item with inline Needs You card, Waiting wake metadata,
/// and collapsed-by-default technical links & immutable event history.
struct WorkItemDetailSheet: View {
    let initialItem: WorkItem
    @Bindable var store: LooperStore
    @Environment(\.dismiss) private var dismiss

    @State private var item: WorkItem
    @State private var events: [WorkItemEvent] = []
    @State private var links: [WorkItemLink] = []
    @State private var isLoading: Bool = false
    @State private var isMutating: Bool = false
    @State private var conflictError: WorkItemConflict?
    @State private var errorMessage: String?
    @State private var isLinksExpanded: Bool = false
    @State private var isEventsExpanded: Bool = false
    @State private var selectedBotMailThreadId: String?
    @State private var selectedBotGroupRoomId: String?

    private var isReadOnly: Bool {
        store.activeServer?.scope.allowsWrites == false
    }

    init(initialItem: WorkItem, store: LooperStore) {
        self.initialItem = initialItem
        self.store = store
        _item = State(initialValue: initialItem)
    }

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 14) {
                    if let conflict = conflictError {
                        HStack(alignment: .top, spacing: 8) {
                            Image(systemName: "exclamationmark.triangle.fill")
                                .foregroundStyle(LooperTheme.warning)
                            VStack(alignment: .leading, spacing: 6) {
                                Text(conflict.message.isEmpty
                                     ? store.tx("版本已变化，请刷新后再操作。", "Version changed. Reload before retrying.")
                                     : conflict.message)
                                    .font(.caption)
                                Button(store.tx("刷新", "Reload")) {
                                    Task { await loadDetail() }
                                }
                                .buttonStyle(.borderedProminent)
                                .tint(LooperTheme.warning)
                                .controlSize(.small)
                            }
                        }
                        .padding(12)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(LooperTheme.warning.opacity(0.12), in: RoundedRectangle(cornerRadius: 12))
                    }

                    if let errorMessage {
                        HStack(spacing: 8) {
                            Image(systemName: "exclamationmark.octagon.fill")
                                .foregroundStyle(LooperTheme.danger)
                            Text(errorMessage)
                                .font(.caption)
                                .foregroundStyle(LooperTheme.danger)
                                .frame(maxWidth: .infinity, alignment: .leading)
                            Button {
                                self.errorMessage = nil
                            } label: {
                                Image(systemName: "xmark.circle.fill")
                                    .foregroundStyle(.secondary)
                            }
                            .buttonStyle(.plain)
                        }
                        .padding(12)
                        .background(LooperTheme.danger.opacity(0.1), in: RoundedRectangle(cornerRadius: 12))
                    }

                    if item.parsedStatus == .needsYou {
                        NeedsYouWorkItemCard(
                            item: item,
                            store: store,
                            isReadOnly: isReadOnly,
                            isHighlighted: false
                        )
                    } else {
                        overviewCard
                    }

                    if item.parsedStatus == .waiting || item.wakeAt != nil {
                        waitingWakeCard
                    }

                    if !links.isEmpty {
                        DisclosureGroup(isExpanded: $isLinksExpanded) {
                            VStack(alignment: .leading, spacing: 8) {
                                ForEach(links) { link in
                                    if link.targetKind == "bot_mail_thread" || link.targetKind == "bot_group_room" {
                                        Button {
                                            if link.targetKind == "bot_mail_thread" {
                                                selectedBotMailThreadId = link.targetRef
                                            } else {
                                                selectedBotGroupRoomId = link.targetRef
                                            }
                                        } label: {
                                            HStack(spacing: 8) {
                                                StatusPill(link.targetKind, color: LooperTheme.accent)
                                                Text(link.targetRef)
                                                    .font(.caption.monospaced())
                                                    .foregroundStyle(.primary)
                                                    .lineLimit(2)
                                                Spacer()
                                                Text(link.relation)
                                                    .font(.caption2)
                                                    .foregroundStyle(.secondary)
                                                Image(systemName: "chevron.right")
                                                    .font(.caption2)
                                                    .foregroundStyle(.tertiary)
                                            }
                                            .padding(.vertical, 2)
                                        }
                                        .buttonStyle(.plain)
                                    } else {
                                        HStack(spacing: 8) {
                                            StatusPill(link.targetKind, color: LooperTheme.info)
                                            Text(link.targetRef)
                                                .font(.caption.monospaced())
                                                .foregroundStyle(.primary)
                                                .textSelection(.enabled)
                                                .lineLimit(2)
                                            Spacer()
                                            Text(link.relation)
                                                .font(.caption2)
                                                .foregroundStyle(.secondary)
                                        }
                                        .padding(.vertical, 2)
                                    }
                                }
                            }
                            .padding(.top, 6)
                        } label: {
                            Label(
                                store.tx("关联对象 (\(links.count))", "Linked Resources (\(links.count))"),
                                systemImage: "link"
                            )
                            .font(.subheadline.weight(.semibold))
                        }
                        .padding(14)
                        .background(LooperTheme.cardBackground, in: RoundedRectangle(cornerRadius: 14))
                    }

                    if !events.isEmpty {
                        DisclosureGroup(isExpanded: $isEventsExpanded) {
                            VStack(alignment: .leading, spacing: 8) {
                                ForEach(events) { event in
                                    VStack(alignment: .leading, spacing: 2) {
                                        HStack {
                                            Text(event.eventType)
                                                .font(.caption.weight(.semibold).monospaced())
                                            Spacer()
                                            Text(event.via)
                                                .font(.caption2)
                                                .foregroundStyle(.secondary)
                                        }
                                        if let from = event.fromStatus, let to = event.toStatus {
                                            Text("\(from) → \(to)")
                                                .font(.caption2)
                                                .foregroundStyle(.secondary)
                                        }
                                        if let ts = event.createdAt, !ts.isEmpty {
                                            Text(ts)
                                                .font(.caption2.monospaced())
                                                .foregroundStyle(.tertiary)
                                        }
                                    }
                                    .padding(.vertical, 3)
                                }
                            }
                            .padding(.top, 6)
                        } label: {
                            Label(
                                store.tx("事件时间线 (\(events.count))", "Event Timeline (\(events.count))"),
                                systemImage: "clock.arrow.circlepath"
                            )
                            .font(.subheadline.weight(.semibold))
                        }
                        .padding(14)
                        .background(LooperTheme.cardBackground, in: RoundedRectangle(cornerRadius: 14))
                    }

                    if !isReadOnly && !item.parsedStatus.isTerminal && item.parsedStatus != .needsYou {
                        HStack(spacing: 10) {
                            Button {
                                Task { await markDone() }
                            } label: {
                                Label(store.tx("标记完成", "Mark Done"), systemImage: "checkmark.circle.fill")
                                    .frame(maxWidth: .infinity)
                            }
                            .buttonStyle(.borderedProminent)
                            .tint(LooperTheme.success)
                            .disabled(isMutating)

                            Button(role: .destructive) {
                                Task { await cancelItem() }
                            } label: {
                                Label(store.tx("取消", "Cancel"), systemImage: "xmark.circle")
                                    .frame(maxWidth: .infinity)
                            }
                            .buttonStyle(.bordered)
                            .disabled(isMutating)
                        }
                    }
                }
                .padding(16)
            }
            .background(LooperTheme.groupedBackground)
            .navigationTitle(store.tx("工作项详情", "Work Item"))
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button(store.tx("完成", "Done")) {
                        dismiss()
                    }
                }
                ToolbarItem(placement: .topBarTrailing) {
                    Button {
                        Task { await loadDetail() }
                    } label: {
                        if isLoading {
                            ProgressView().controlSize(.small)
                        } else {
                            Image(systemName: "arrow.clockwise")
                        }
                    }
                    .disabled(isLoading)
                    .accessibilityLabel(store.tx("刷新详情", "Refresh details"))
                }
            }
            .task(id: initialItem.itemId) {
                await loadDetail()
            }
            .onChange(of: store.workItems) { _, updatedList in
                if let latest = updatedList.first(where: { $0.itemId == item.itemId }) {
                    item = latest
                }
            }
            .sheet(isPresented: Binding(
                get: { selectedBotMailThreadId != nil },
                set: { if !$0 { selectedBotMailThreadId = nil } }
            )) {
                if let threadId = selectedBotMailThreadId {
                    BotMailThreadDetailSheet(threadId: threadId, store: store)
                }
            }
            .sheet(isPresented: Binding(
                get: { selectedBotGroupRoomId != nil },
                set: { if !$0 { selectedBotGroupRoomId = nil } }
            )) {
                if let roomId = selectedBotGroupRoomId {
                    BotGroupRoomDetailSheet(roomId: roomId, store: store)
                }
            }
        }
        .presentationDetents([.large])
    }

    private var overviewCard: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(alignment: .top) {
                Text(item.title)
                    .font(.headline)
                Spacer()
                StatusPill(store.localizedStatusLabel(item.status), color: LooperTheme.accent)
            }
            if !item.summary.isEmpty {
                Text(item.summary)
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
            }
            HStack(spacing: 12) {
                Text("v\(item.version)")
                    .font(.caption2.monospacedDigit())
                    .foregroundStyle(.secondary)
                Text(item.managerId)
                    .font(.caption2.monospaced())
                    .foregroundStyle(.secondary)
            }
        }
        .padding(14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(LooperTheme.cardBackground, in: RoundedRectangle(cornerRadius: 14))
    }

    private var waitingWakeCard: some View {
        VStack(alignment: .leading, spacing: 6) {
            Label(store.tx("等待唤醒绑定", "Waiting Wake Binding"), systemImage: "alarm.fill")
                .font(.subheadline.weight(.semibold))
                .foregroundStyle(Color.purple)
            if let sourceKind = item.wakeSourceKind, !sourceKind.isEmpty {
                Text(
                    store.tx(
                        "唤醒源：\(sourceKind)\(item.wakeSourceId.map { " · \($0)" } ?? "")",
                        "Source: \(sourceKind)\(item.wakeSourceId.map { " · \($0)" } ?? "")"
                    )
                )
                .font(.caption)
                .foregroundStyle(.secondary)
            }
            if let wakeAt = item.wakeAt, !wakeAt.isEmpty {
                Text(store.tx("兜底唤醒时间：\(wakeAt)", "Fallback wake at: \(wakeAt)"))
                    .font(.caption.monospaced())
                    .foregroundStyle(.secondary)
            }
            if !item.wakeReason.isEmpty {
                Text(item.wakeReason)
                    .font(.caption)
                    .foregroundStyle(.primary)
            }
        }
        .padding(14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(LooperTheme.cardBackground, in: RoundedRectangle(cornerRadius: 14))
    }

    private func loadDetail() async {
        isLoading = true
        conflictError = nil
        errorMessage = nil
        defer { isLoading = false }
        do {
            let detail = try await store.getWorkItemDetail(
                itemId: item.itemId,
                includeEvents: true,
                includeLinks: true
            )
            if let refreshed = detail.item {
                item = refreshed
            }
            events = detail.events
            links = detail.links
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    private func markDone() async {
        isMutating = true
        conflictError = nil
        errorMessage = nil
        defer { isMutating = false }
        let result = await store.completeWorkItem(item)
        switch result {
        case .success(let res):
            item = res.item
            LooperHaptics.success()
        case .failure(let err):
            if case .workItemConflict(let conflict) = err {
                conflictError = conflict
            } else {
                errorMessage = err.localizedDescription
            }
        }
    }

    private func cancelItem() async {
        isMutating = true
        conflictError = nil
        errorMessage = nil
        defer { isMutating = false }
        let result = await store.cancelWorkItem(item)
        switch result {
        case .success(let res):
            item = res.item
            LooperHaptics.warning()
        case .failure(let err):
            if case .workItemConflict(let conflict) = err {
                conflictError = conflict
            } else {
                errorMessage = err.localizedDescription
            }
        }
    }
}

// MARK: - Collapsed Automations & Contract Gates Summary (Workbench)

/// Low-frequency, collapsed-by-default read-only summary for M1 Event Automations
/// and Contract Gate Decision Ledger entries in Workbench.
struct AutomationsAndGatesSection: View {
    let store: LooperStore
    @State private var isAutomationsExpanded = false
    @State private var isGatesExpanded = false

    var body: some View {
        if store.automationsSupported && !store.automations.isEmpty {
            Section {
                DisclosureGroup(isExpanded: $isAutomationsExpanded) {
                    ForEach(store.automations) { automation in
                        VStack(alignment: .leading, spacing: 4) {
                            HStack(spacing: 6) {
                                Circle()
                                    .fill(automation.enabled ? LooperTheme.success : .secondary)
                                    .frame(width: 7, height: 7)
                                Text(automation.name)
                                    .font(.subheadline.weight(.medium))
                                    .lineLimit(1)
                                Spacer()
                                StatusPill(automation.kind, color: LooperTheme.info)
                            }
                            if let ref = automation.entityRef, !ref.isEmpty {
                                Text(ref)
                                    .font(.caption.monospaced())
                                    .foregroundStyle(.secondary)
                            }
                            HStack(spacing: 10) {
                                if automation.kind == "watch_pr" {
                                    Text(
                                        store.tx(
                                            "自动修复 \(automation.fixAttemptsUsed)/\(automation.maxFixAttempts)",
                                            "Auto-fix \(automation.fixAttemptsUsed)/\(automation.maxFixAttempts)"
                                        )
                                    )
                                    .font(.caption2)
                                    .foregroundStyle(.secondary)
                                }
                                if automation.precheckCommand != nil {
                                    Label("precheck", systemImage: "bolt.shield")
                                        .font(.caption2)
                                        .foregroundStyle(LooperTheme.success)
                                }
                            }
                        }
                        .padding(.vertical, 2)
                    }
                } label: {
                    HStack(spacing: 6) {
                        Image(systemName: "bolt.badge.automatic")
                            .foregroundStyle(LooperTheme.info)
                        Text(store.tx("事件自动化", "Automations"))
                            .font(.subheadline.weight(.medium))
                        Spacer()
                        Text("\(store.automations.count)")
                            .font(.caption.monospacedDigit())
                            .foregroundStyle(.secondary)
                    }
                }
            }
        }

        if store.contractGatesSupported && !store.contractGateDecisions.isEmpty {
            Section {
                DisclosureGroup(isExpanded: $isGatesExpanded) {
                    ForEach(store.contractGateDecisions.prefix(10)) { decision in
                        VStack(alignment: .leading, spacing: 4) {
                            HStack(spacing: 6) {
                                Text(decision.actionClass)
                                    .font(.subheadline.weight(.medium).monospaced())
                                    .lineLimit(1)
                                Spacer()
                                StatusPill(
                                    decision.outcome,
                                    color: decision.demoted ? LooperTheme.warning : LooperTheme.success
                                )
                            }
                            HStack(spacing: 8) {
                                Text("\(decision.requestedLevel) → \(decision.levelApplied)")
                                    .font(.caption2.monospaced())
                                    .foregroundStyle(.secondary)
                                if decision.demoted {
                                    Text(store.tx("已自动降档", "Auto-demoted"))
                                        .font(.caption2.weight(.semibold))
                                        .foregroundStyle(LooperTheme.warning)
                                }
                            }
                        }
                        .padding(.vertical, 2)
                    }
                } label: {
                    HStack(spacing: 6) {
                        Image(systemName: "checkmark.shield")
                            .foregroundStyle(LooperTheme.accent)
                        Text(store.tx("契约门禁审计", "Contract Gate Ledger"))
                            .font(.subheadline.weight(.medium))
                        Spacer()
                        Text("\(store.contractGateDecisions.count)")
                            .font(.caption.monospacedDigit())
                            .foregroundStyle(.secondary)
                    }
                }
            }
        }
    }
}
