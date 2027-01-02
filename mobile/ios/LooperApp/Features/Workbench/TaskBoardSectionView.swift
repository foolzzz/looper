import LooperKit
import SwiftUI

/// Compact Linear-Style Grouped Task Progress List sections for `WorkbenchView`.
/// Orders columns strictly: `Needs You` (pinned at top) -> `In Progress` -> `Waiting` -> `Planned` -> `Done` (collapsed by default).
struct TaskBoardSectionView: View {
    @Bindable var store: LooperStore
    let items: [TaskBoardItem]
    let onSelectTask: (TaskBoardItem) -> Void
    let onOpenWorkItem: (String) -> Void

    @State private var isDoneExpanded = false
    @State private var submittingKeyByItemId: [String: String] = [:]
    @State private var inlineFeedbackByItemId: [String: String] = [:]

    private var isReadOnly: Bool {
        store.activeServer?.scope.allowsWrites == false
    }

    private func items(for column: TaskBoardColumn) -> [TaskBoardItem] {
        items.filter { $0.column == column }
    }

    var body: some View {
        ForEach(TaskBoardColumn.displayOrder) { column in
            let columnItems = items(for: column)
            if !columnItems.isEmpty {
                if column == .done {
                    Section {
                        if isDoneExpanded {
                            ForEach(columnItems) { item in
                                taskBoardCardRow(item)
                            }
                        }
                    } header: {
                        Button {
                            withAnimation(.easeInOut(duration: 0.18)) {
                                isDoneExpanded.toggle()
                            }
                            LooperHaptics.impactLight()
                        } label: {
                            HStack(spacing: 6) {
                                Image(systemName: icon(for: column))
                                    .font(.caption2)
                                    .foregroundStyle(tint(for: column))
                                Text(title(for: column))
                                    .foregroundStyle(.secondary)
                                Spacer()
                                Text("\(columnItems.count)")
                                    .font(.caption2.monospacedDigit().weight(.semibold))
                                    .foregroundStyle(.secondary)
                                Image(systemName: isDoneExpanded ? "chevron.down" : "chevron.right")
                                    .font(.caption2.weight(.semibold))
                                    .foregroundStyle(.tertiary)
                            }
                            .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                    }
                } else {
                    Section {
                        ForEach(columnItems) { item in
                            taskBoardCardRow(item)
                        }
                    } header: {
                        HStack(spacing: 6) {
                            Image(systemName: icon(for: column))
                                .font(.caption2)
                                .foregroundStyle(tint(for: column))
                            Text(title(for: column))
                                .foregroundStyle(column == .needsYou ? LooperTheme.warning : .secondary)
                            Spacer()
                            Text("\(columnItems.count)")
                                .font(.caption2.monospacedDigit().weight(.semibold))
                                .padding(.horizontal, 6)
                                .padding(.vertical, 1)
                                .background(
                                    column == .needsYou
                                        ? LooperTheme.warning.opacity(0.18)
                                        : LooperTheme.separator.opacity(0.22),
                                    in: Capsule()
                                )
                                .foregroundStyle(column == .needsYou ? LooperTheme.warning : .secondary)
                        }
                    }
                }
            }
        }
    }

    @ViewBuilder
    private func taskBoardCardRow(_ item: TaskBoardItem) -> some View {
        let canOpenCard = item.hasTask || item.isStandaloneWorkItem
        VStack(alignment: .leading, spacing: 8) {
            Button {
                if item.hasTask {
                    LooperHaptics.impactLight()
                    onSelectTask(item)
                } else if let workItemId = item.workItemId?.trimmingCharacters(in: .whitespacesAndNewlines), !workItemId.isEmpty {
                    LooperHaptics.impactLight()
                    onOpenWorkItem(workItemId)
                }
            } label: {
                VStack(alignment: .leading, spacing: 6) {
                    // Row 1: Column status dot + Title + Elapsed/Cost capsule
                    HStack(alignment: .firstTextBaseline, spacing: 8) {
                        Circle()
                            .fill(tint(for: item.column))
                            .frame(width: 8, height: 8)

                        Text(item.title)
                            .font(.subheadline.weight(.semibold))
                            .foregroundStyle(.primary)
                            .lineLimit(2)
                            .multilineTextAlignment(.leading)

                        Spacer(minLength: 4)

                        if let cost = item.costUsd, cost > 0 {
                            Text(String(format: "$%.2f", cost))
                                .font(.caption2.monospacedDigit().weight(.medium))
                                .foregroundStyle(.secondary)
                        }

                        if let elapsed = formattedElapsed(item.elapsedSeconds) {
                            Text(elapsed)
                                .font(.caption2.monospacedDigit())
                                .foregroundStyle(.secondary)
                        }
                    }

                    // Row 2: Active Worker progress indicator & current tool micro-status
                    if !item.activeWorkers.isEmpty {
                        activeWorkersProgressStrip(item.activeWorkers)
                    } else if let progress = item.latestProgress, !progress.isEmpty {
                        Text(progress)
                            .font(.caption)
                            .foregroundStyle(.secondary)
                            .lineLimit(2)
                    }

                    // Row 3: Compact metadata badges (Standalone Work Item, Project, Bot, PR/CI, Changed Files)
                    HStack(spacing: 6) {
                        if item.isStandaloneWorkItem {
                            compactBadge(
                                icon: "tray.full.fill",
                                text: store.tx("事项", "Work Item"),
                                tint: LooperTheme.accent
                            )
                        }
                        if let project = item.projectTag, !project.isEmpty {
                            compactBadge(icon: "folder.fill", text: project, tint: .secondary)
                        }
                        if let bot = item.botTag, !bot.isEmpty {
                            compactBadge(icon: "cpu.fill", text: bot, tint: Color.indigo)
                        }
                        if let pr = item.prStatus {
                            prStatusBadge(pr)
                        }
                        if item.diffChangedFiles > 0 {
                            compactBadge(
                                icon: "doc.badge.plus",
                                text: store.tx("\(item.diffChangedFiles) 变更文件", "\(item.diffChangedFiles) changed"),
                                tint: LooperTheme.info
                            )
                        }
                        if item.openCommentFiles > 0 {
                            compactBadge(
                                icon: "text.bubble.fill",
                                text: store.tx("\(item.openCommentFiles) 批注文件", "\(item.openCommentFiles) commented"),
                                tint: LooperTheme.warning
                            )
                        } else if item.openCommentCount > 0 {
                            compactBadge(
                                icon: "text.bubble.fill",
                                text: store.tx("\(item.openCommentCount) 批注", "\(item.openCommentCount) comments"),
                                tint: LooperTheme.warning
                            )
                        }
                        Spacer(minLength: 0)
                    }
                }
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .disabled(!canOpenCard)

            // Inline 1-Tap Needs You approval controls directly on the card
            if let needsYou = item.needsYou {
                NeedsYouOneTapCardView(
                    action: needsYou,
                    isReadOnly: isReadOnly,
                    submittingOptionKey: submittingKeyByItemId[item.id],
                    feedbackMessage: inlineFeedbackByItemId[item.id],
                    store: store,
                    onSelectOption: { option in
                        Task {
                            await submitOneTapOption(item: item, option: option)
                        }
                    }
                )
            }
        }
        .padding(.vertical, 4)
    }

    private func activeWorkersProgressStrip(_ workers: [TaskBoardActiveWorker]) -> some View {
        let primary = workers[0]
        return VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 6) {
                ProgressView()
                    .controlSize(.mini)
                    .tint(LooperTheme.info)
                Text(
                    workers.count == 1
                        ? primary.displayName
                        : store.tx("\(workers.count) 个 Worker 运行中", "\(workers.count) workers active")
                )
                .font(.caption.weight(.medium))
                .foregroundStyle(LooperTheme.info)
                .lineLimit(1)

                if !primary.microStatusText.isEmpty {
                    Text("·")
                        .font(.caption)
                        .foregroundStyle(.tertiary)
                    Text(primary.microStatusText)
                        .font(.caption2.monospaced())
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }
                Spacer(minLength: 0)
            }
            .padding(.horizontal, 8)
            .padding(.vertical, 5)
            .background(LooperTheme.info.opacity(0.08), in: RoundedRectangle(cornerRadius: 8, style: .continuous))
        }
    }

    private func prStatusBadge(_ pr: TaskBoardPRStatus) -> some View {
        let ciLower = (pr.ciStatus ?? "").lowercased()
        let color: Color
        let icon: String
        switch ciLower {
        case "pass", "passed", "success", "green":
            color = LooperTheme.success
            icon = "checkmark.circle.fill"
        case "fail", "failed", "failure", "error", "red":
            color = LooperTheme.danger
            icon = "xmark.octagon.fill"
        case "pending", "running", "in_progress":
            color = LooperTheme.warning
            icon = "clock.fill"
        default:
            color = pr.state.lowercased() == "merged" ? Color.purple : LooperTheme.accent
            icon = "arrow.triangle.pull"
        }
        let label = pr.number.map { "PR #\($0)" } ?? pr.state.capitalized
        return compactBadge(icon: icon, text: label, tint: color)
    }

    private func compactBadge(icon: String, text: String, tint: Color) -> some View {
        HStack(spacing: 3) {
            Image(systemName: icon)
                .font(.system(size: 9, weight: .semibold))
            Text(text)
                .font(.caption2.weight(.medium))
                .lineLimit(1)
        }
        .foregroundStyle(tint)
        .padding(.horizontal, 6)
        .padding(.vertical, 2)
        .background(tint.opacity(0.12), in: Capsule())
    }

    private func submitOneTapOption(item: TaskBoardItem, option: TaskBoardNeedsYouOption) async {
        guard !isReadOnly else { return }
        submittingKeyByItemId[item.id] = option.key
        inlineFeedbackByItemId[item.id] = nil
        LooperHaptics.impactMedium()
        let result = await store.submitNeedsYouDecision(item: item, choiceId: option.key)
        submittingKeyByItemId[item.id] = nil
        switch result {
        case .success:
            inlineFeedbackByItemId.removeValue(forKey: item.id)
            LooperHaptics.success()
        case .failure(let error):
            LooperHaptics.error()
            inlineFeedbackByItemId[item.id] = error.localizedDescription
        }
    }

    private func title(for column: TaskBoardColumn) -> String {
        switch column {
        case .needsYou: return store.tx("待你处理 · Needs You", "Needs You")
        case .inProgress: return store.tx("进行中 · In Progress", "In Progress")
        case .waiting: return store.tx("等待中 · Waiting", "Waiting")
        case .planned: return store.tx("已规划 · Planned", "Planned")
        case .done: return store.tx("已完成 · Done", "Done")
        }
    }

    private func icon(for column: TaskBoardColumn) -> String {
        switch column {
        case .needsYou: return "hand.raised.fill"
        case .inProgress: return "bolt.horizontal.circle.fill"
        case .waiting: return "clock.fill"
        case .planned: return "circle.dashed"
        case .done: return "checkmark.circle.fill"
        }
    }

    private func tint(for column: TaskBoardColumn) -> Color {
        switch column {
        case .needsYou: return LooperTheme.warning
        case .inProgress: return LooperTheme.info
        case .waiting: return Color.orange
        case .planned: return .secondary
        case .done: return LooperTheme.success
        }
    }

    private func formattedElapsed(_ seconds: Double?) -> String? {
        guard let seconds, seconds >= 1 else { return nil }
        let total = Int(seconds.rounded())
        if total < 60 { return "\(total)s" }
        if total < 3600 { return "\(total / 60)m" }
        return "\(total / 3600)h\((total % 3600) / 60)m"
    }
}

// MARK: - Reusable 1-Tap Needs You Decision Card

/// Inline 1-Tap `Needs You` approval/selection card with Recommended badge,
/// shared between `TaskBoardSectionView` and `TaskWorkspaceDetailView`.
struct NeedsYouOneTapCardView: View {
    let action: TaskBoardNeedsYouAction
    let isReadOnly: Bool
    let submittingOptionKey: String?
    let feedbackMessage: String?
    @Bindable var store: LooperStore
    let onSelectOption: (TaskBoardNeedsYouOption) -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 6) {
                Image(systemName: "hand.raised.fill")
                    .font(.caption2)
                    .foregroundStyle(LooperTheme.warning)
                Text(store.tx("待你决策", "Needs Your Decision"))
                    .font(.caption2.weight(.bold))
                    .foregroundStyle(LooperTheme.warning)
                Spacer()
                if isReadOnly {
                    Text(store.tx("只读", "Read-Only"))
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                }
            }

            if !action.question.isEmpty {
                Text(action.question)
                    .font(.caption)
                    .foregroundStyle(.primary)
                    .lineLimit(3)
            }

            if action.canSubmitOneTap {
                VStack(spacing: 6) {
                    ForEach(action.options) { option in
                        let isSubmittingThis = submittingOptionKey == option.key
                        let isDisabled = isReadOnly || submittingOptionKey != nil
                        Button {
                            onSelectOption(option)
                        } label: {
                            HStack(spacing: 8) {
                                if isSubmittingThis {
                                    ProgressView()
                                        .controlSize(.mini)
                                } else {
                                    Image(systemName: option.isRecommended ? "sparkles" : "checkmark.circle")
                                        .font(.caption)
                                }
                                VStack(alignment: .leading, spacing: 1) {
                                    Text(option.label)
                                        .font(.caption.weight(.semibold))
                                        .lineLimit(2)
                                        .multilineTextAlignment(.leading)
                                    if let desc = option.description, !desc.isEmpty {
                                        Text(desc)
                                            .font(.caption2)
                                            .foregroundStyle(option.isRecommended ? Color.white.opacity(0.85) : .secondary)
                                            .lineLimit(2)
                                    }
                                }
                                Spacer(minLength: 4)
                                if option.isRecommended {
                                    Text(store.tx("推荐", "Recommended"))
                                        .font(.system(size: 10, weight: .bold))
                                        .padding(.horizontal, 6)
                                        .padding(.vertical, 2)
                                        .background(Color.white.opacity(0.22), in: Capsule())
                                }
                            }
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(.horizontal, 10)
                            .padding(.vertical, 8)
                            .foregroundStyle(option.isRecommended ? Color.white : Color.primary)
                            .background(
                                option.isRecommended
                                    ? LooperTheme.warning
                                    : LooperTheme.secondaryBackground,
                                in: RoundedRectangle(cornerRadius: 10, style: .continuous)
                            )
                            .overlay(
                                RoundedRectangle(cornerRadius: 10, style: .continuous)
                                    .stroke(
                                        option.isRecommended
                                            ? Color.clear
                                            : LooperTheme.separator.opacity(0.4),
                                        lineWidth: 0.7
                                    )
                            )
                        }
                        .buttonStyle(.plain)
                        .disabled(isDisabled)
                    }
                }
            } else if action.source == "user_gate" {
                Text(store.tx("点击卡片打开任务详情回复", "Open task detail to reply"))
                    .font(.caption2)
                    .foregroundStyle(.secondary)
            }

            if let feedback = feedbackMessage, !feedback.isEmpty {
                Text(feedback)
                    .font(.caption2)
                    .foregroundStyle(LooperTheme.danger)
            }
        }
        .padding(10)
        .background(LooperTheme.warning.opacity(0.09), in: RoundedRectangle(cornerRadius: 12, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 12, style: .continuous)
                .stroke(LooperTheme.warning.opacity(0.32), lineWidth: 0.8)
        )
    }
}

// MARK: - Read-Only Magpie Trace Summary Card (RFC 0003)

/// Read-only Magpie LLM Trace summary card rendered inside `TaskWorkspaceDetailView`:
/// displays turn count, prompt cache hit %, total tokens/cost, dedup savings, and latest system prompt preview.
struct MagpieTraceSummaryCard: View {
    let summary: LLMTraceSummarySnapshot
    @Bindable var store: LooperStore
    @State private var isPromptExpanded = false

    private var cacheHitPercent: Int {
        Int((summary.cacheHitRatio * 100).rounded())
    }

    private var cacheTint: Color {
        if summary.cacheHitRatio >= 0.7 { return LooperTheme.success }
        if summary.cacheHitRatio >= 0.35 { return LooperTheme.warning }
        return LooperTheme.danger
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            // Header row
            HStack(spacing: 6) {
                Image(systemName: "waveform.path.ecg.rectangle")
                    .font(.caption)
                    .foregroundStyle(LooperTheme.accent)
                Text(store.tx("Magpie LLM Trace 摘要", "Magpie LLM Trace Summary"))
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(.secondary)
                Spacer()
                if let model = summary.latestModel, !model.isEmpty {
                    Text(model)
                        .font(.caption2.monospaced())
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }
            }

            // Key metrics grid
            HStack(spacing: 8) {
                traceMetricBox(
                    label: store.tx("轮次", "Turns"),
                    value: summary.errorTurnCount > 0
                        ? "\(summary.turnCount) (\(summary.errorTurnCount) err)"
                        : "\(summary.turnCount)",
                    tint: summary.errorTurnCount > 0 ? LooperTheme.danger : .primary
                )

                traceMetricBox(
                    label: store.tx("缓存命中", "Cache Hit"),
                    value: "\(cacheHitPercent)%",
                    tint: cacheTint
                )

                traceMetricBox(
                    label: store.tx("总 Token", "Tokens"),
                    value: formatTokenCount(summary.totalTokens),
                    tint: .primary
                )

                if let cost = summary.totalCostUsd {
                    traceMetricBox(
                        label: store.tx("费用", "Cost"),
                        value: String(format: "$%.3f", cost),
                        tint: .primary
                    )
                }
            }

            // Cache hit visual bar
            VStack(alignment: .leading, spacing: 4) {
                GeometryReader { geo in
                    ZStack(alignment: .leading) {
                        Capsule()
                            .fill(LooperTheme.separator.opacity(0.22))
                        Capsule()
                            .fill(cacheTint)
                            .frame(width: max(4, geo.size.width * CGFloat(summary.cacheHitRatio)))
                    }
                }
                .frame(height: 5)

                HStack(spacing: 8) {
                    Text(
                        store.tx(
                            "输入 \(formatTokenCount(summary.totalInputTokens)) · 输出 \(formatTokenCount(summary.totalOutputTokens)) · 缓存读 \(formatTokenCount(summary.totalCacheReadTokens))",
                            "In \(formatTokenCount(summary.totalInputTokens)) · Out \(formatTokenCount(summary.totalOutputTokens)) · Cache \(formatTokenCount(summary.totalCacheReadTokens))"
                        )
                    )
                    .font(.caption2.monospacedDigit())
                    .foregroundStyle(.secondary)
                    Spacer()
                    if let saving = summary.dedupSavingRatio, saving > 0 {
                        Text(store.tx("去重省 \(Int((saving * 100).rounded()))%", "Dedup -\(Int((saving * 100).rounded()))%"))
                            .font(.caption2.monospacedDigit().weight(.medium))
                            .foregroundStyle(LooperTheme.info)
                    }
                }
            }

            // Latest sanitized system prompt preview
            if let promptPreview = summary.latestSystemPromptPreview, !promptPreview.isEmpty {
                VStack(alignment: .leading, spacing: 4) {
                    Button {
                        withAnimation(.easeInOut(duration: 0.16)) {
                            isPromptExpanded.toggle()
                        }
                    } label: {
                        HStack(spacing: 4) {
                            Image(systemName: "doc.plaintext")
                                .font(.caption2)
                                .foregroundStyle(.secondary)
                            Text(store.tx("最新 System Prompt 预览（已脱敏）", "Latest System Prompt Preview (Sanitized)"))
                                .font(.caption2.weight(.medium))
                                .foregroundStyle(.secondary)
                            Spacer()
                            Image(systemName: isPromptExpanded ? "chevron.up" : "chevron.down")
                                .font(.caption2)
                                .foregroundStyle(.tertiary)
                        }
                    }
                    .buttonStyle(.plain)

                    Text(promptPreview)
                        .font(.caption2.monospaced())
                        .foregroundStyle(.secondary)
                        .lineLimit(isPromptExpanded ? 12 : 3)
                        .textSelection(.enabled)
                        .padding(8)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(LooperTheme.background, in: RoundedRectangle(cornerRadius: 8, style: .continuous))
                }
            }
        }
        .padding(14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
        .accessibilityElement(children: .contain)
        .accessibilityLabel(store.tx("Magpie LLM Trace 只读摘要", "Read-only Magpie LLM Trace summary"))
    }

    private func traceMetricBox(label: String, value: String, tint: Color) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(label)
                .font(.caption2)
                .foregroundStyle(.secondary)
            Text(value)
                .font(.caption.monospacedDigit().weight(.bold))
                .foregroundStyle(tint)
                .lineLimit(1)
                .minimumScaleFactor(0.8)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(.horizontal, 8)
        .padding(.vertical, 6)
        .background(LooperTheme.background, in: RoundedRectangle(cornerRadius: 8, style: .continuous))
    }

    private func formatTokenCount(_ count: Int) -> String {
        if count >= 1_000_000 {
            return String(format: "%.1fM", Double(count) / 1_000_000.0)
        }
        if count >= 1_000 {
            return String(format: "%.1fK", Double(count) / 1_000.0)
        }
        return "\(count)"
    }
}
