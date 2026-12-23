import LooperKit
import SwiftUI

/// Per-Bot 4-tier operational memory sheet (`SOUL.md`, `MEMORY.md`, `memory/<topic>.md`, `memory/archive.md`).
/// Supports optimistic-lock editing, collapsed-by-default guardrail metadata & revision history with 1-click Undo,
/// and lossless Tidy-up preview (`dry_run: true`) + confirmed apply.
struct BotMemorySheet: View {
    let botId: String
    let botName: String
    @Bindable var store: LooperStore
    @Environment(\.dismiss) private var dismiss

    private enum RetryOperation: Equatable {
        case reloadAll
        case loadDocument(String)
        case save
        case previewTidy
        case applyTidy
        case converge
    }

    @State private var documents: [BotMemorySummary] = []
    @State private var mirrorDir: String = ""
    @State private var isSupported: Bool = true
    @State private var selectedDocKey: String = "MEMORY.md"
    @State private var currentDocument: BotMemoryDocument?
    @State private var documentExists: Bool = false
    @State private var history: [BotMemoryHistoryEntry] = []

    @State private var draftContent: String = ""
    @State private var editReason: String = ""
    @State private var lastGuardrailEvents: [[String: BotMemoryJSONValue]] = []

    @State private var isLoadingList: Bool = false
    @State private var isLoadingDocument: Bool = false
    @State private var isSaving: Bool = false
    @State private var isUndoing: Bool = false
    @State private var isRunningTidy: Bool = false
    @State private var isRunningConverge: Bool = false

    @State private var errorMessage: String?
    @State private var retryOperation: RetryOperation?
    @State private var conflictError: BotMemoryConflict?
    @State private var statusNotice: String?

    @State private var isGuardrailSectionExpanded: Bool = false
    @State private var isHistorySectionExpanded: Bool = false

    @State private var tidyPreview: BotMemoryTidyResult?
    @State private var lastAppliedBatchId: String?
    @State private var isConfirmingTidyApply: Bool = false
    @State private var isPresentingNewTopicAlert: Bool = false
    @State private var newTopicSlug: String = ""

    private var isDeviceReadOnly: Bool {
        store.activeServer?.scope.allowsWrites == false
    }

    private var isCurrentDocReadOnly: Bool {
        selectedDocKey == "SOUL.md"
            || currentDocument?.isReadOnly == true
            || isDeviceReadOnly
    }

    private var hasUnsavedChanges: Bool {
        draftContent != (currentDocument?.content ?? "")
    }

    private var orderedDocKeys: [String] {
        var keys: [String] = ["MEMORY.md"]
        let topicKeys = documents
            .map(\.docKey)
            .filter { $0.hasPrefix("memory/") && $0 != "memory/archive.md" }
            .sorted()
        for key in topicKeys where !keys.contains(key) {
            keys.append(key)
        }
        if !keys.contains(selectedDocKey)
            && selectedDocKey != "memory/archive.md"
            && selectedDocKey != "SOUL.md"
        {
            keys.append(selectedDocKey)
        }
        keys.append("memory/archive.md")
        keys.append("SOUL.md")
        return keys
    }

    var body: some View {
        NavigationStack {
            Group {
                if !isSupported {
                    unsupportedHostView
                } else {
                    ScrollView {
                        VStack(alignment: .leading, spacing: 14) {
                            alertBanners
                            documentSwitcherBar
                            editorCard
                            if let tidyPreview {
                                tidyPreviewCard(tidyPreview)
                            }
                            guardrailDisclosureCard
                            historyDisclosureCard
                        }
                        .padding(.horizontal, 16)
                        .padding(.vertical, 12)
                    }
                    .background(LooperTheme.groupedBackground)
                    .scrollDismissesKeyboard(.interactively)
                }
            }
            .navigationTitle(store.tx("\(botName) · 记忆", "\(botName) · Memory"))
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button(store.tx("完成", "Done")) {
                        dismiss()
                    }
                }
                ToolbarItemGroup(placement: .topBarTrailing) {
                    Button {
                        LooperHaptics.impactLight()
                        Task { await loadAll(reconcileMirror: true) }
                    } label: {
                        Image(systemName: "arrow.clockwise")
                    }
                    .disabled(isLoadingList || isLoadingDocument)
                    .accessibilityLabel(store.tx("刷新记忆", "Refresh memory"))

                    if isSupported {
                        Menu {
                            Button {
                                Task { await runTidyPreview() }
                            } label: {
                                Label(
                                    store.tx("整理预览 (Tidy-up)", "Preview Tidy-up"),
                                    systemImage: "sparkles"
                                )
                            }
                            .disabled(isRunningTidy)

                            if !isDeviceReadOnly {
                                Button {
                                    isPresentingNewTopicAlert = true
                                } label: {
                                    Label(
                                        store.tx("新建主题文件", "New Topic File"),
                                        systemImage: "doc.badge.plus"
                                    )
                                }

                                Button {
                                    Task { await runConverge() }
                                } label: {
                                    Label(
                                        store.tx("迁移历史记忆", "Converge Legacy Memory"),
                                        systemImage: "arrow.triangle.merge"
                                    )
                                }
                                .disabled(isRunningConverge)
                            }
                        } label: {
                            Image(systemName: "ellipsis.circle")
                        }
                        .accessibilityLabel(store.tx("更多记忆操作", "More memory actions"))
                    }
                }
            }
            .task(id: botId) {
                await loadAll(reconcileMirror: true)
            }
            .alert(
                store.tx("新建主题记忆", "New Topic Memory"),
                isPresented: $isPresentingNewTopicAlert
            ) {
                TextField(store.tx("例如 deployment", "e.g. deployment"), text: $newTopicSlug)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                Button(store.tx("取消", "Cancel"), role: .cancel) {
                    newTopicSlug = ""
                }
                Button(store.tx("打开", "Open")) {
                    openTopicSlug()
                }
            } message: {
                Text(
                    store.tx(
                        "输入小写字母、数字、下划线或连字符，将创建 memory/<主题>.md。",
                        "Enter lowercase letters, digits, underscores, or hyphens to create memory/<topic>.md."
                    )
                )
            }
            .alert(
                store.tx("确认应用 Tidy-up？", "Apply Tidy-up Changes?"),
                isPresented: $isConfirmingTidyApply
            ) {
                Button(store.tx("取消", "Cancel"), role: .cancel) {}
                Button(store.tx("应用整理", "Apply Tidy-up")) {
                    Task { await applyTidy() }
                }
            } message: {
                let count = tidyPreview?.actions.count ?? 0
                let removed = tidyPreview?.removedLines ?? 0
                Text(
                    store.tx(
                        "将执行 \(count) 项整理操作（精简约 \(removed) 行），归档内容会保留在 memory/archive.md，且可一键撤销。",
                        "Apply \(count) tidy action(s) (removing ~\(removed) lines). Retired lines are preserved in memory/archive.md and can be undone in one tap."
                    )
                )
            }
        }
        .presentationDetents([.large])
    }

    // MARK: - Unsupported Host View

    private var unsupportedHostView: some View {
        VStack(spacing: 14) {
            Image(systemName: "brain")
                .font(.system(size: 38))
                .foregroundStyle(.secondary)
            Text(store.tx("当前主机暂不支持 Bot 4 层记忆", "Bot Operational Memory Unavailable"))
                .font(.headline)
                .multilineTextAlignment(.center)
            Text(
                store.tx(
                    "此 Looper 服务端未提供 /api/v1/bots/memories/* 接口。升级服务端后即可查看、编辑和整理 Bot 记忆。",
                    "This Looper host does not expose /api/v1/bots/memories/* yet. Upgrade the server to view, edit, and tidy Bot operational memory."
                )
            )
            .font(.subheadline)
            .foregroundStyle(.secondary)
            .multilineTextAlignment(.center)
            .padding(.horizontal, 24)

            Button {
                Task { await loadAll(reconcileMirror: true) }
            } label: {
                Label(store.tx("重试", "Retry"), systemImage: "arrow.clockwise")
            }
            .buttonStyle(.borderedProminent)
            .tint(LooperTheme.accent)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(LooperTheme.groupedBackground)
    }

    // MARK: - Alert Banners

    @ViewBuilder
    private var alertBanners: some View {
        if let conflictError {
            VStack(alignment: .leading, spacing: 8) {
                HStack(spacing: 8) {
                    Image(systemName: "exclamationmark.triangle.fill")
                        .foregroundStyle(LooperTheme.warning)
                    Text(store.tx("保存冲突（乐观锁）", "Save Conflict (Optimistic Lock)"))
                        .font(.caption.weight(.semibold))
                        .foregroundStyle(LooperTheme.warning)
                    Spacer()
                    Button {
                        self.conflictError = nil
                    } label: {
                        Image(systemName: "xmark.circle.fill")
                            .foregroundStyle(.secondary)
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel(store.tx("关闭冲突提示", "Dismiss conflict"))
                }
                Text(conflictDescription(conflictError))
                    .font(.caption)
                    .foregroundStyle(.primary)
                HStack(spacing: 10) {
                    Button {
                        LooperHaptics.impactLight()
                        self.conflictError = nil
                        Task { await loadDocument(selectedDocKey, reconcileMirror: true) }
                    } label: {
                        Label(store.tx("重新加载最新版本", "Reload Latest"), systemImage: "arrow.clockwise")
                            .font(.caption.weight(.semibold))
                    }
                    .buttonStyle(.borderedProminent)
                    .tint(LooperTheme.warning)
                    .controlSize(.small)
                }
            }
            .padding(12)
            .background(LooperTheme.warning.opacity(0.12), in: RoundedRectangle(cornerRadius: 12))
        }

        if let errorMessage {
            HStack(alignment: .top, spacing: 8) {
                Image(systemName: "exclamationmark.octagon.fill")
                    .foregroundStyle(LooperTheme.danger)
                VStack(alignment: .leading, spacing: 6) {
                    Text(errorMessage)
                        .font(.caption)
                        .foregroundStyle(LooperTheme.danger)
                        .frame(maxWidth: .infinity, alignment: .leading)
                    if let retryOp = retryOperation {
                        Button {
                            LooperHaptics.impactLight()
                            Task { await performRetry(retryOp) }
                        } label: {
                            Label(store.tx("重试", "Retry"), systemImage: "arrow.clockwise")
                                .font(.caption2.weight(.semibold))
                        }
                        .buttonStyle(.bordered)
                        .tint(LooperTheme.danger)
                        .controlSize(.mini)
                    }
                }
                Button {
                    self.errorMessage = nil
                    self.retryOperation = nil
                } label: {
                    Image(systemName: "xmark.circle.fill")
                        .foregroundStyle(.secondary)
                }
                .buttonStyle(.plain)
                .accessibilityLabel(store.tx("关闭错误提示", "Dismiss error"))
            }
            .padding(12)
            .background(LooperTheme.danger.opacity(0.1), in: RoundedRectangle(cornerRadius: 12))
        }

        if let statusNotice {
            HStack(spacing: 8) {
                Image(systemName: "checkmark.circle.fill")
                    .foregroundStyle(LooperTheme.success)
                Text(statusNotice)
                    .font(.caption)
                    .foregroundStyle(.primary)
                    .frame(maxWidth: .infinity, alignment: .leading)
                if let batchId = lastAppliedBatchId, !isDeviceReadOnly {
                    Button {
                        Task { await undoBatch(batchId) }
                    } label: {
                        Text(store.tx("撤销批次", "Undo Batch"))
                            .font(.caption2.weight(.semibold))
                    }
                    .buttonStyle(.bordered)
                    .tint(LooperTheme.accent)
                    .controlSize(.mini)
                    .disabled(isUndoing)
                }
                Button {
                    self.statusNotice = nil
                    self.lastAppliedBatchId = nil
                } label: {
                    Image(systemName: "xmark.circle.fill")
                        .foregroundStyle(.secondary)
                }
                .buttonStyle(.plain)
                .accessibilityLabel(store.tx("关闭提示", "Dismiss notice"))
            }
            .padding(12)
            .background(LooperTheme.success.opacity(0.12), in: RoundedRectangle(cornerRadius: 12))
        }
    }

    // MARK: - Tier / Document Switcher

    private var documentSwitcherBar: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack {
                Text(store.tx("4 层记忆文档", "4-Tier Memory Documents"))
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(.secondary)
                Spacer()
                if isLoadingList {
                    ProgressView().controlSize(.mini)
                }
            }

            ScrollView(.horizontal, showsIndicators: false) {
                HStack(spacing: 8) {
                    ForEach(orderedDocKeys, id: \.self) { docKey in
                        let summary = documents.first(where: { $0.docKey == docKey })
                        let isSelected = selectedDocKey == docKey
                        Button {
                            guard selectedDocKey != docKey else { return }
                            LooperHaptics.impactLight()
                            selectedDocKey = docKey
                            conflictError = nil
                            errorMessage = nil
                            retryOperation = nil
                            Task { await loadDocument(docKey, reconcileMirror: false) }
                        } label: {
                            HStack(spacing: 5) {
                                Image(systemName: iconName(for: docKey))
                                    .font(.caption2)
                                Text(shortLabel(for: docKey))
                                    .font(.caption.weight(.semibold))
                                if let version = summary?.version, version > 0 {
                                    Text("v\(version)")
                                        .font(.caption2.monospacedDigit())
                                        .opacity(0.75)
                                }
                            }
                            .padding(.horizontal, 11)
                            .padding(.vertical, 7)
                            .foregroundStyle(isSelected ? Color.white : Color.primary)
                            .background(
                                isSelected ? LooperTheme.accent : LooperTheme.cardBackground,
                                in: Capsule()
                            )
                            .overlay(
                                Capsule()
                                    .stroke(isSelected ? Color.clear : LooperTheme.separator.opacity(0.6), lineWidth: 0.5)
                            )
                        }
                        .buttonStyle(.plain)
                    }

                    if !isDeviceReadOnly {
                        Button {
                            LooperHaptics.impactLight()
                            isPresentingNewTopicAlert = true
                        } label: {
                            Label(store.tx("主题", "Topic"), systemImage: "plus")
                                .font(.caption.weight(.medium))
                                .padding(.horizontal, 10)
                                .padding(.vertical, 7)
                                .foregroundStyle(LooperTheme.accent)
                                .background(LooperTheme.accent.opacity(0.12), in: Capsule())
                        }
                        .buttonStyle(.plain)
                    }
                }
                .padding(.vertical, 2)
            }
        }
    }

    // MARK: - Content Viewer / Editor Card

    private var editorCard: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(alignment: .center, spacing: 8) {
                VStack(alignment: .leading, spacing: 2) {
                    HStack(spacing: 6) {
                        Text(selectedDocKey)
                            .font(.subheadline.weight(.semibold).monospaced())
                        StatusPill(localizedTierName(for: selectedDocKey), color: tierColor(for: selectedDocKey))
                    }
                    if let doc = currentDocument {
                        Text(
                            documentExists
                                ? store.tx(
                                    "v\(doc.version) · \(doc.lineCount) 行 · \(doc.chars) 字符",
                                    "v\(doc.version) · \(doc.lineCount) lines · \(doc.chars) chars"
                                )
                                : store.tx("尚未创建（保存后生效）", "Not yet created (save to create)")
                        )
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                    }
                }
                Spacer()
                if isLoadingDocument {
                    ProgressView().controlSize(.small)
                } else if isCurrentDocReadOnly {
                    Label(
                        selectedDocKey == "SOUL.md"
                            ? store.tx("只读", "Read-Only")
                            : store.tx("只读设备", "Read-Only Device"),
                        systemImage: "lock.fill"
                    )
                    .font(.caption2.weight(.semibold))
                    .foregroundStyle(.secondary)
                    .padding(.horizontal, 8)
                    .padding(.vertical, 4)
                    .background(LooperTheme.secondaryBackground, in: Capsule())
                }
            }

            if selectedDocKey == "SOUL.md" {
                Text(
                    store.tx(
                        "SOUL.md 是 Tier 1 身份镜像，仅作只读展示。",
                        "SOUL.md is the Tier 1 identity mirror and is read-only here."
                    )
                )
                .font(.caption)
                .foregroundStyle(.secondary)
            }

            if isCurrentDocReadOnly {
                Group {
                    if draftContent.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                        Text(store.tx("暂无内容。", "No content yet."))
                            .font(.footnote)
                            .foregroundStyle(.secondary)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(12)
                    } else {
                        Text(draftContent)
                            .font(.system(.footnote, design: .monospaced))
                            .textSelection(.enabled)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(12)
                    }
                }
                .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 10))
            } else {
                TextEditor(text: $draftContent)
                    .font(.system(.footnote, design: .monospaced))
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                    .frame(minHeight: 220)
                    .padding(8)
                    .scrollContentBackground(.hidden)
                    .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 10))
                    .overlay(
                        RoundedRectangle(cornerRadius: 10)
                            .stroke(LooperTheme.separator.opacity(0.7), lineWidth: 0.75)
                    )

                TextField(
                    store.tx("修改原因（可选，写入审计历史）", "Edit reason (optional, recorded in history)"),
                    text: $editReason
                )
                .font(.caption)
                .textFieldStyle(.roundedBorder)

                HStack(spacing: 10) {
                    Button {
                        Task { await saveCurrentDocument() }
                    } label: {
                        HStack(spacing: 6) {
                            if isSaving {
                                ProgressView().controlSize(.small)
                            } else {
                                Image(systemName: "checkmark.circle.fill")
                            }
                            Text(store.tx("保存", "Save"))
                                .font(.subheadline.weight(.semibold))
                        }
                        .frame(maxWidth: .infinity)
                    }
                    .buttonStyle(.borderedProminent)
                    .tint(LooperTheme.accent)
                    .disabled(isSaving || isLoadingDocument || !hasUnsavedChanges)

                    if selectedDocKey == "MEMORY.md" {
                        Button {
                            Task { await runTidyPreview() }
                        } label: {
                            HStack(spacing: 5) {
                                if isRunningTidy {
                                    ProgressView().controlSize(.small)
                                } else {
                                    Image(systemName: "sparkles")
                                }
                                Text(store.tx("整理预览", "Tidy Preview"))
                                    .font(.subheadline.weight(.medium))
                            }
                        }
                        .buttonStyle(.bordered)
                        .tint(LooperTheme.info)
                        .disabled(isRunningTidy || isSaving)
                    }
                }
            }

            if !lastGuardrailEvents.isEmpty {
                HStack(alignment: .top, spacing: 6) {
                    Image(systemName: "shield.lefthalf.filled")
                        .font(.caption)
                        .foregroundStyle(LooperTheme.info)
                    Text(
                        store.tx(
                            "护栏记录了 \(lastGuardrailEvents.count) 条事件：\(summarizeGuardrailEvents(lastGuardrailEvents))",
                            "Guardrails recorded \(lastGuardrailEvents.count) event(s): \(summarizeGuardrailEvents(lastGuardrailEvents))"
                        )
                    )
                    .font(.caption2)
                    .foregroundStyle(.secondary)
                }
                .padding(.top, 2)
            }
        }
        .padding(14)
        .background(LooperTheme.cardBackground, in: RoundedRectangle(cornerRadius: 14))
    }

    // MARK: - Tidy-up Preview Card

    private func tidyPreviewCard(_ preview: BotMemoryTidyResult) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Label(
                    preview.dryRun
                        ? store.tx("Tidy-up 预览", "Tidy-up Preview")
                        : store.tx("Tidy-up 结果", "Tidy-up Result"),
                    systemImage: "sparkles"
                )
                .font(.subheadline.weight(.semibold))
                .foregroundStyle(LooperTheme.info)
                Spacer()
                Button {
                    tidyPreview = nil
                } label: {
                    Image(systemName: "xmark.circle.fill")
                        .foregroundStyle(.secondary)
                }
                .buttonStyle(.plain)
                .accessibilityLabel(store.tx("关闭预览", "Dismiss preview"))
            }

            Text(
                store.tx(
                    "建议操作：\(preview.actions.count) 项 · 跳过：\(preview.skippedActions.count) 项 · 精简行数：\(preview.removedLines)/\(preview.totalLinesBefore)",
                    "Actions: \(preview.actions.count) · Skipped: \(preview.skippedActions.count) · Lines removed: \(preview.removedLines)/\(preview.totalLinesBefore)"
                )
            )
            .font(.caption)
            .foregroundStyle(.secondary)

            if !preview.reason.isEmpty {
                Text(preview.reason)
                    .font(.caption)
                    .foregroundStyle(.primary)
            }

            if !preview.actions.isEmpty {
                VStack(alignment: .leading, spacing: 6) {
                    ForEach(Array(preview.actions.enumerated()), id: \.offset) { _, action in
                        let op = action["op"]?.stringValue ?? "action"
                        let lines = action["lines"]?.compactDescription ?? ""
                        let topic = action["topic"]?.stringValue
                        let replacement = action["replacement"]?.stringValue
                        VStack(alignment: .leading, spacing: 2) {
                            HStack(spacing: 6) {
                                StatusPill(op, color: LooperTheme.info)
                                if !lines.isEmpty {
                                    Text(lines)
                                        .font(.caption2.monospaced())
                                        .foregroundStyle(.secondary)
                                        .lineLimit(1)
                                }
                                if let topic, !topic.isEmpty {
                                    Text("→ memory/\(topic).md")
                                        .font(.caption2.monospaced())
                                        .foregroundStyle(LooperTheme.accent)
                                }
                            }
                            if let replacement, !replacement.isEmpty {
                                Text(replacement)
                                    .font(.caption2)
                                    .foregroundStyle(.primary)
                                    .lineLimit(2)
                            }
                        }
                        .padding(8)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 8))
                    }
                }
            }

            if preview.dryRun && !preview.actions.isEmpty && !isDeviceReadOnly {
                Button {
                    LooperHaptics.impactMedium()
                    isConfirmingTidyApply = true
                } label: {
                    HStack {
                        Spacer()
                        if isRunningTidy {
                            ProgressView().controlSize(.small)
                        } else {
                            Label(
                                store.tx("确认应用 Tidy-up", "Apply Tidy-up"),
                                systemImage: "checkmark.seal.fill"
                            )
                            .font(.subheadline.weight(.semibold))
                        }
                        Spacer()
                    }
                }
                .buttonStyle(.borderedProminent)
                .tint(LooperTheme.info)
                .disabled(isRunningTidy)
            }
        }
        .padding(14)
        .background(LooperTheme.cardBackground, in: RoundedRectangle(cornerRadius: 14))
        .overlay(
            RoundedRectangle(cornerRadius: 14)
                .stroke(LooperTheme.info.opacity(0.35), lineWidth: 1)
        )
    }

    // MARK: - Guardrail Metadata Disclosure (Collapsed by Default)

    private var guardrailDisclosureCard: some View {
        DisclosureGroup(isExpanded: $isGuardrailSectionExpanded) {
            VStack(alignment: .leading, spacing: 8) {
                Divider()
                if let doc = currentDocument {
                    metadataRow(
                        label: store.tx("版本 / SHA-256", "Version / SHA-256"),
                        value: doc.sha256.isEmpty ? "v\(doc.version)" : "v\(doc.version) · \(String(doc.sha256.prefix(12)))"
                    )
                    if let updatedAt = doc.updatedAt, !updatedAt.isEmpty {
                        metadataRow(label: store.tx("最近更新", "Updated"), value: updatedAt)
                    }
                    if !mirrorDir.isEmpty {
                        metadataRow(label: store.tx("本地镜像目录", "Mirror Directory"), value: mirrorDir)
                    }
                    metadataRow(
                        label: store.tx("防复活墓碑数", "Anti-Resurrection Tombstones"),
                        value: "\(doc.tombstones.count)"
                    )
                    if !doc.writers.isEmpty {
                        let writerSummary = doc.writers.keys.sorted().map { key in
                            "\(key): \(doc.writers[key]?.compactDescription ?? "")"
                        }.joined(separator: "\n")
                        VStack(alignment: .leading, spacing: 3) {
                            Text(store.tx("写入者记录", "Writers"))
                                .font(.caption2.weight(.semibold))
                                .foregroundStyle(.secondary)
                            Text(writerSummary)
                                .font(.caption2.monospaced())
                                .foregroundStyle(.primary)
                        }
                    }
                } else {
                    Text(store.tx("尚未加载元数据。", "No metadata loaded yet."))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            }
            .padding(.top, 6)
        } label: {
            HStack(spacing: 8) {
                Image(systemName: "shield.checkerboard")
                    .foregroundStyle(LooperTheme.info)
                Text(store.tx("护栏与镜像元数据", "Guardrail & Mirror Metadata"))
                    .font(.subheadline.weight(.semibold))
                    .foregroundStyle(.primary)
                Spacer()
                if let tombstones = currentDocument?.tombstones.count, tombstones > 0 {
                    Text("\(tombstones)")
                        .font(.caption2.monospacedDigit())
                        .foregroundStyle(.secondary)
                }
            }
        }
        .padding(14)
        .background(LooperTheme.cardBackground, in: RoundedRectangle(cornerRadius: 14))
    }

    // MARK: - Revision History Disclosure (Collapsed by Default)

    private var historyDisclosureCard: some View {
        DisclosureGroup(isExpanded: $isHistorySectionExpanded) {
            VStack(alignment: .leading, spacing: 10) {
                Divider()
                if history.isEmpty {
                    Text(store.tx("暂无修订历史。", "No revision history yet."))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                } else {
                    ForEach(history) { entry in
                        HStack(alignment: .top, spacing: 10) {
                            VStack(alignment: .leading, spacing: 3) {
                                HStack(spacing: 6) {
                                    Text("v\(entry.version)")
                                        .font(.caption.weight(.bold).monospacedDigit())
                                    Text(entry.actor)
                                        .font(.caption2.weight(.semibold))
                                        .foregroundStyle(LooperTheme.accent)
                                    if let batchId = entry.batchId, !batchId.isEmpty {
                                        StatusPill(store.tx("批次", "Batch"), color: LooperTheme.info)
                                    }
                                    if entry.isUndone {
                                        StatusPill(store.tx("已撤销", "Undone"), color: .secondary)
                                    }
                                }
                                if !entry.reason.isEmpty {
                                    Text(entry.reason)
                                        .font(.caption)
                                        .foregroundStyle(.primary)
                                }
                                HStack(spacing: 8) {
                                    if let created = entry.createdAt, !created.isEmpty {
                                        Text(created)
                                            .font(.caption2)
                                            .foregroundStyle(.secondary)
                                    }
                                    if !entry.guardrailEvents.isEmpty {
                                        Text(
                                            store.tx(
                                                "护栏 \(entry.guardrailEvents.count)",
                                                "\(entry.guardrailEvents.count) guardrail"
                                            )
                                        )
                                        .font(.caption2)
                                        .foregroundStyle(LooperTheme.info)
                                    }
                                }
                            }
                            Spacer(minLength: 6)
                            if !entry.isUndone && !isCurrentDocReadOnly {
                                Button {
                                    LooperHaptics.impactLight()
                                    Task { await undoEntry(entry) }
                                } label: {
                                    Label(store.tx("撤销", "Undo"), systemImage: "arrow.uturn.backward")
                                        .font(.caption2.weight(.semibold))
                                }
                                .buttonStyle(.bordered)
                                .tint(LooperTheme.warning)
                                .controlSize(.mini)
                                .disabled(isUndoing)
                            }
                        }
                        .padding(10)
                        .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 10))
                    }
                }
            }
            .padding(.top, 6)
        } label: {
            HStack(spacing: 8) {
                Image(systemName: "clock.arrow.circlepath")
                    .foregroundStyle(LooperTheme.accent)
                Text(store.tx("修订历史与一键撤销", "Revision History & 1-Click Undo"))
                    .font(.subheadline.weight(.semibold))
                    .foregroundStyle(.primary)
                Spacer()
                Text("\(history.count)")
                    .font(.caption2.monospacedDigit())
                    .foregroundStyle(.secondary)
            }
        }
        .padding(14)
        .background(LooperTheme.cardBackground, in: RoundedRectangle(cornerRadius: 14))
    }

    // MARK: - Networking Actions

    private func loadAll(reconcileMirror: Bool) async {
        isLoadingList = true
        errorMessage = nil
        retryOperation = nil
        conflictError = nil
        defer { isLoadingList = false }

        do {
            let list = try await store.listBotMemories(botId: botId, reconcileMirror: reconcileMirror)
            isSupported = list.supported
            mirrorDir = list.mirrorDir
            documents = list.documents
            guard list.supported else { return }
            await loadDocument(selectedDocKey, reconcileMirror: false)
        } catch {
            errorMessage = error.localizedDescription
            retryOperation = .reloadAll
        }
    }

    private func loadDocument(_ docKey: String, reconcileMirror: Bool) async {
        isLoadingDocument = true
        errorMessage = nil
        retryOperation = nil
        defer { isLoadingDocument = false }

        do {
            let result = try await store.getBotMemory(
                botId: botId,
                docKey: docKey,
                historyLimit: 30,
                reconcileMirror: reconcileMirror
            )
            isSupported = result.supported
            guard result.supported else { return }
            documentExists = result.exists
            currentDocument = result.document
            history = result.history
            draftContent = result.document.content
            conflictError = nil
        } catch {
            errorMessage = error.localizedDescription
            retryOperation = .loadDocument(docKey)
        }
    }

    private func saveCurrentDocument() async {
        guard !isCurrentDocReadOnly else { return }
        isSaving = true
        errorMessage = nil
        retryOperation = nil
        conflictError = nil
        statusNotice = nil
        lastAppliedBatchId = nil
        defer { isSaving = false }

        let expectedVersion = documentExists ? currentDocument?.version : nil
        let expectedSha: String?
        if documentExists, let sha = currentDocument?.sha256, !sha.isEmpty {
            expectedSha = sha
        } else {
            expectedSha = nil
        }

        let request = BotMemoryUpdateRequest(
            botId: botId,
            docKey: selectedDocKey,
            content: draftContent,
            expectedVersion: expectedVersion,
            expectedSha256: expectedSha,
            reason: editReason.isEmpty ? nil : editReason
        )

        do {
            let result = try await store.updateBotMemory(request)
            LooperHaptics.success()
            currentDocument = result.document
            documentExists = true
            draftContent = result.document.content
            editReason = ""
            lastGuardrailEvents = result.guardrailEvents
            statusNotice = store.tx(
                "已保存 \(selectedDocKey) (v\(result.document.version))",
                "Saved \(selectedDocKey) (v\(result.document.version))"
            )
            await refreshListAndHistorySilently()
        } catch let apiError as LooperAPIError {
            LooperHaptics.error()
            if case .botMemoryConflict(let conflict) = apiError {
                conflictError = conflict
            } else {
                errorMessage = apiError.localizedDescription
                retryOperation = .save
            }
        } catch {
            LooperHaptics.error()
            errorMessage = error.localizedDescription
            retryOperation = .save
        }
    }

    private func undoEntry(_ entry: BotMemoryHistoryEntry) async {
        isUndoing = true
        errorMessage = nil
        conflictError = nil
        statusNotice = nil
        defer { isUndoing = false }

        let request: BotMemoryUndoRequest
        if let batchId = entry.batchId, !batchId.isEmpty {
            request = BotMemoryUndoRequest(botId: botId, batchId: batchId, reason: "ios undo batch")
        } else {
            request = BotMemoryUndoRequest(
                botId: botId,
                docKey: selectedDocKey,
                targetVersion: entry.version,
                reason: "ios undo v\(entry.version)"
            )
        }

        do {
            let result = try await store.undoBotMemory(request)
            LooperHaptics.success()
            lastAppliedBatchId = nil
            statusNotice = store.tx(
                "已撤销并恢复 \(result.restoredDocuments.count) 份记忆文档",
                "Undone and restored \(result.restoredDocuments.count) memory document(s)"
            )
            await loadAll(reconcileMirror: false)
        } catch {
            LooperHaptics.error()
            errorMessage = error.localizedDescription
            retryOperation = .loadDocument(selectedDocKey)
        }
    }

    private func undoBatch(_ batchId: String) async {
        isUndoing = true
        errorMessage = nil
        defer { isUndoing = false }

        do {
            let result = try await store.undoBotMemory(
                BotMemoryUndoRequest(botId: botId, batchId: batchId, reason: "ios undo tidy batch")
            )
            LooperHaptics.success()
            lastAppliedBatchId = nil
            tidyPreview = nil
            statusNotice = store.tx(
                "已撤销 Tidy-up 批次（恢复 \(result.restoredDocuments.count) 份文档）",
                "Undone Tidy-up batch (restored \(result.restoredDocuments.count) document(s))"
            )
            await loadAll(reconcileMirror: false)
        } catch {
            LooperHaptics.error()
            errorMessage = error.localizedDescription
        }
    }

    private func runTidyPreview() async {
        isRunningTidy = true
        errorMessage = nil
        retryOperation = nil
        statusNotice = nil
        defer { isRunningTidy = false }

        do {
            let result = try await store.tidyBotMemory(botId: botId, dryRun: true, force: true)
            isSupported = result.supported
            guard result.supported else { return }
            tidyPreview = result
            LooperHaptics.impactLight()
        } catch {
            LooperHaptics.error()
            errorMessage = error.localizedDescription
            retryOperation = .previewTidy
        }
    }

    private func applyTidy() async {
        isRunningTidy = true
        errorMessage = nil
        retryOperation = nil
        statusNotice = nil
        defer { isRunningTidy = false }

        do {
            let result = try await store.tidyBotMemory(botId: botId, dryRun: false, force: true)
            isSupported = result.supported
            guard result.supported else { return }
            tidyPreview = nil
            lastAppliedBatchId = result.batchId
            LooperHaptics.success()
            statusNotice = result.applied
                ? store.tx(
                    "Tidy-up 已应用：执行 \(result.actions.count) 项，精简 \(result.removedLines) 行",
                    "Tidy-up applied: \(result.actions.count) action(s), \(result.removedLines) line(s) removed"
                )
                : (result.reason.isEmpty ? store.tx("无需整理", "Nothing to tidy") : result.reason)
            await loadAll(reconcileMirror: false)
        } catch {
            LooperHaptics.error()
            errorMessage = error.localizedDescription
            retryOperation = .applyTidy
        }
    }

    private func runConverge() async {
        isRunningConverge = true
        errorMessage = nil
        retryOperation = nil
        statusNotice = nil
        defer { isRunningConverge = false }

        do {
            let result = try await store.convergeBotMemories(botId: botId)
            isSupported = result.supported
            guard result.supported else { return }
            LooperHaptics.success()
            let total = result.migratedSpecialists + result.migratedLessons + result.migratedScratchpads
            statusNotice = store.tx(
                "历史记忆迁移完成（共 \(total) 条：专员 \(result.migratedSpecialists) / 教训 \(result.migratedLessons) / 草稿 \(result.migratedScratchpads)）",
                "Converged \(total) legacy item(s) (\(result.migratedSpecialists) specialists, \(result.migratedLessons) lessons, \(result.migratedScratchpads) scratchpads)"
            )
            await loadAll(reconcileMirror: false)
        } catch {
            LooperHaptics.error()
            errorMessage = error.localizedDescription
            retryOperation = .converge
        }
    }

    private func refreshListAndHistorySilently() async {
        if let list = try? await store.listBotMemories(botId: botId, reconcileMirror: false), list.supported {
            mirrorDir = list.mirrorDir
            documents = list.documents
        }
        if let fetched = try? await store.getBotMemory(
            botId: botId,
            docKey: selectedDocKey,
            historyLimit: 30,
            reconcileMirror: false
        ), fetched.supported {
            history = fetched.history
        }
    }

    private func performRetry(_ op: RetryOperation) async {
        switch op {
        case .reloadAll:
            await loadAll(reconcileMirror: true)
        case .loadDocument(let key):
            await loadDocument(key, reconcileMirror: true)
        case .save:
            await saveCurrentDocument()
        case .previewTidy:
            await runTidyPreview()
        case .applyTidy:
            await applyTidy()
        case .converge:
            await runConverge()
        }
    }

    private func openTopicSlug() {
        let slug = newTopicSlug
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .lowercased()
            .replacingOccurrences(of: " ", with: "-")
        newTopicSlug = ""
        guard !slug.isEmpty else { return }
        let pattern = #"^[a-z0-9][a-z0-9_-]{0,63}$"#
        guard slug.range(of: pattern, options: .regularExpression) != nil else {
            errorMessage = store.tx(
                "主题名须以小写字母或数字开头，仅支持 a-z、0-9、_、-。",
                "Topic name must start with a lowercase letter or digit and use only a-z, 0-9, _, or -."
            )
            return
        }
        selectedDocKey = "memory/\(slug).md"
        Task { await loadDocument(selectedDocKey, reconcileMirror: false) }
    }

    // MARK: - Formatting Helpers

    private func metadataRow(label: String, value: String) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(label)
                .font(.caption2.weight(.semibold))
                .foregroundStyle(.secondary)
            Text(value)
                .font(.caption2.monospaced())
                .foregroundStyle(.primary)
                .textSelection(.enabled)
        }
    }

    private func iconName(for docKey: String) -> String {
        switch docKey {
        case "SOUL.md": return "lock.fill"
        case "MEMORY.md": return "bolt.fill"
        case "memory/archive.md": return "archivebox.fill"
        default: return "doc.text.fill"
        }
    }

    private func shortLabel(for docKey: String) -> String {
        switch docKey {
        case "MEMORY.md": return "MEMORY.md"
        case "SOUL.md": return "SOUL.md"
        case "memory/archive.md": return store.tx("归档", "archive.md")
        default:
            if docKey.hasPrefix("memory/") {
                return String(docKey.dropFirst("memory/".count))
            }
            return docKey
        }
    }

    private func localizedTierName(for docKey: String) -> String {
        switch BotMemoryTier.infer(fromDocKey: docKey) {
        case .tier1Soul: return store.tx("Tier 1 身份", "Tier 1 Soul")
        case .tier2HotMemory: return store.tx("Tier 2 热记忆", "Tier 2 Hot")
        case .tier3Topic: return store.tx("Tier 3 主题", "Tier 3 Topic")
        case .tier4Archive: return store.tx("Tier 4 归档", "Tier 4 Archive")
        case .unknown: return store.tx("记忆", "Memory")
        }
    }

    private func tierColor(for docKey: String) -> Color {
        switch BotMemoryTier.infer(fromDocKey: docKey) {
        case .tier1Soul: return .secondary
        case .tier2HotMemory: return LooperTheme.accent
        case .tier3Topic: return LooperTheme.info
        case .tier4Archive: return LooperTheme.warning
        case .unknown: return .secondary
        }
    }

    private func conflictDescription(_ conflict: BotMemoryConflict) -> String {
        var parts: [String] = []
        if !conflict.message.isEmpty {
            parts.append(conflict.message)
        }
        if let ver = conflict.currentVersion {
            parts.append(store.tx("服务端当前版本 v\(ver)", "Server version v\(ver)"))
        }
        if let writer = conflict.lastWriter, !writer.isEmpty {
            parts.append(store.tx("最近写入者：\(writer)", "Last writer: \(writer)"))
        }
        return parts.isEmpty
            ? store.tx("文档已被其他会话修改，请重新加载后再保存。", "Document was modified concurrently. Reload before saving.")
            : parts.joined(separator: " · ")
    }

    private func summarizeGuardrailEvents(_ events: [[String: BotMemoryJSONValue]]) -> String {
        events.prefix(3).map { event in
            event["kind"]?.stringValue
                ?? event["type"]?.stringValue
                ?? event["rule"]?.stringValue
                ?? "guardrail"
        }.joined(separator: ", ")
    }
}
