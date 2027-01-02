import CryptoKit
import LooperKit
import SwiftUI
#if canImport(UIKit)
import UIKit
#endif

/// M3 4-tab native task workspace: 控制 / Diff / 文件 / Git & PR.
struct TaskWorkspaceDetailView: View {
    enum WorkspaceTab: String, CaseIterable, Identifiable {
        case control = "控制"
        case diff = "Diff"
        case files = "文件"
        case gitPR = "Git & PR"

        var id: String { rawValue }
    }

    let initialTask: TaskSummary
    @Bindable var store: LooperStore
    @Environment(\.dismiss) private var dismiss

    @State private var selectedTab: WorkspaceTab = .control
    @State private var displayedTask: TaskSummary
    @State private var isLoadingDetail = false
    @State private var detailError: String?
    @State private var copiedResult = false

    // Diff tab state
    @State private var diffResponse: TaskDiffResponse?
    @State private var isLoadingDiff = false
    @State private var diffError: String?
    @State private var expandedDiffPaths: Set<String> = []
    @State private var selectedDiffLine: DiffLineSelection?
    @State private var diffCommentBanner: String?

    // Files tab state
    @State private var filesResponse: TaskFilesListResponse?
    @State private var isLoadingFiles = false
    @State private var filesError: String?
    @State private var fileSearchText = ""
    @State private var previewedFilePath: IdentifiablePath?

    // Git & PR tab state
    @State private var gitStatus: TaskGitStatusResponse?
    @State private var prStatus: TaskPRStatusResponse?
    @State private var isLoadingGitPR = false
    @State private var gitPRError: String?

    // Live Workers & Auto-Review state
    @State private var liveWorkersResponse: LiveWorkersListResponse?
    @State private var isLoadingLiveWorkers = false
    @State private var isUpdatingReviewToggle = false
    @State private var liveWorkersError: String?
    @State private var liveWorkersNotice: String?
    @State private var selectedLiveWorker: LiveWorkerSummary?

    // 4-Dimension Collaboration Scorecard & Consensus state
    @State private var collaborationScorecard: TaskCollaborationScorecard?
    @State private var isScorecardExpanded = false
    @State private var isConcernsExpanded = false

    // Quick instruction, Mid-Turn Steer/Queue & voice dictation composer state
    @State private var instructionDraft = ""
    @State private var dictationController = VoiceDictationController()
    @FocusState private var isInstructionFocused: Bool
    @State private var steerDeliveryMode: MidTurnSteerDeliveryMode = .steer
    @State private var selectedSteerDispatchId: String?
    @State private var isSendingSteer = false
    @State private var steerFeedbackMessage: String?
    @State private var steerFeedbackIsError = false
    @State private var submittingNeedsYouKey: String?
    @State private var needsYouFeedbackError: String?

    init(task: TaskSummary, store: LooperStore) {
        self.initialTask = task
        self.store = store
        _displayedTask = State(initialValue: task)
    }

    private var task: TaskSummary { displayedTask }
    private var isReadOnly: Bool { store.activeServer?.scope.allowsWrites == false }
    private var resolvedLiveWorkersResponse: LiveWorkersListResponse? {
        store.liveWorkersByTaskId[initialTask.taskId] ?? liveWorkersResponse
    }
    private var resolvedScorecard: TaskCollaborationScorecard? {
        store.taskCollaborationByTaskId[initialTask.taskId] ?? collaborationScorecard
    }
    private var activeLiveWorkers: [LiveWorkerSummary] {
        (resolvedLiveWorkersResponse?.workers ?? []).filter { worker in
            switch worker.state.lowercased() {
            case "starting", "working", "idle":
                return true
            default:
                return false
            }
        }
    }
    private var resolvedTaskBoardItem: TaskBoardItem? {
        store.taskBoardItems.first(where: { $0.taskId == initialTask.taskId })
    }
    private var resolvedNeedsYouAction: TaskBoardNeedsYouAction? {
        if let boardAction = resolvedTaskBoardItem?.needsYou {
            return boardAction
        }
        guard let item = store.activeWorkItems.first(where: {
            $0.parsedStatus == .needsYou && $0.sourceRef == initialTask.taskId
        }) else {
            return nil
        }
        let firstAsk = item.asks.first
        let options = (firstAsk?.options ?? []).enumerated().map { idx, opt in
            TaskBoardNeedsYouOption(
                key: opt.key,
                label: opt.label,
                description: opt.description,
                isRecommended: firstAsk?.recommendedIndex == idx
            )
        }
        return TaskBoardNeedsYouAction(
            itemId: item.itemId,
            askId: firstAsk?.id ?? "ask-1",
            question: firstAsk?.question ?? item.summary,
            options: options,
            recommendedIndex: firstAsk?.recommendedIndex,
            expectedVersion: item.version,
            multiSelect: firstAsk?.multiSelect ?? false,
            allowFreeText: firstAsk?.allowFreeText ?? true
        )
    }

    var body: some View {
        NavigationStack {
            VStack(spacing: 0) {
                Picker(store.tx("工作区标签", "Workspace Tab"), selection: $selectedTab) {
                    ForEach(WorkspaceTab.allCases) { tab in
                        Text(tabTitle(tab)).tag(tab)
                    }
                }
                .pickerStyle(.segmented)
                .padding(.horizontal, 16)
                .padding(.vertical, 10)
                .background(LooperTheme.background)

                Divider()

                Group {
                    switch selectedTab {
                    case .control:
                        controlTabContent
                    case .diff:
                        diffTabContent
                    case .files:
                        filesTabContent
                    case .gitPR:
                        gitPRTabContent
                    }
                }

                taskComposerBar
            }
            .navigationTitle(task.name)
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    Button {
                        Task { await reloadActiveTab() }
                    } label: {
                        Image(systemName: "arrow.clockwise")
                    }
                    .accessibilityLabel(store.tx("刷新", "Refresh"))
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button(store.tx("完成", "Done")) { dismiss() }
                }
            }
            .task(id: initialTask.taskId) {
                async let detailLoad: Void = loadFullDetail()
                async let workersLoad: Void = loadLiveWorkers()
                async let collabLoad: Void = loadCollaborationScorecard()
                async let browserLoad: Void = store.refreshTaskBrowserSummary(taskId: initialTask.taskId)
                async let traceLoad: Void = store.refreshTaskTraceSummary(taskId: initialTask.taskId)
                _ = await (detailLoad, workersLoad, collabLoad, browserLoad, traceLoad)
            }
            .onChange(of: store.sseResyncRevision) { _, _ in
                Task {
                    async let detailLoad: Void = loadFullDetail()
                    async let workersLoad: Void = loadLiveWorkers()
                    async let collabLoad: Void = loadCollaborationScorecard()
                    async let browserLoad: Void = store.refreshTaskBrowserSummary(taskId: initialTask.taskId)
                    async let traceLoad: Void = store.refreshTaskTraceSummary(taskId: initialTask.taskId)
                    _ = await (detailLoad, workersLoad, collabLoad, browserLoad, traceLoad)
                }
            }
            .onChange(of: store.taskChangedRevision) { _, _ in
                if let latest = store.workbenchTasks.first(where: { $0.taskId == initialTask.taskId }) {
                    displayedTask = latest
                }
            }
            .onChange(of: selectedTab) { _, newTab in
                Task { await ensureTabLoaded(newTab) }
            }
            .sheet(item: $previewedFilePath) { item in
                TaskFilePreviewSheet(
                    taskId: task.taskId,
                    path: item.path,
                    isReadOnly: isReadOnly,
                    store: store
                )
            }
            .sheet(item: $selectedDiffLine) { selection in
                DiffLineCommentSheet(
                    task: task,
                    selection: selection,
                    isReadOnly: isReadOnly,
                    store: store
                ) { confirmation in
                    diffCommentBanner = confirmation
                }
            }
            .sheet(item: $selectedLiveWorker) { worker in
                LiveWorkerDetailSheet(
                    initialWorker: worker,
                    isReadOnly: isReadOnly,
                    store: store,
                    onMutated: {
                        Task { await loadLiveWorkers() }
                    }
                )
            }
        }
    }

    private func tabTitle(_ tab: WorkspaceTab) -> String {
        switch tab {
        case .control: return store.tx("控制", "Control")
        case .diff: return "Diff"
        case .files: return store.tx("文件", "Files")
        case .gitPR: return "Git & PR"
        }
    }

    @ViewBuilder
    private var browserSummarySection: some View {
        let tabs = store.taskBrowserTabs[initialTask.taskId]?.value ?? []
        let annotations = store.taskBrowserAnnotations[initialTask.taskId]?.value ?? []
        let verification = store.taskBrowserVerification[initialTask.taskId]?.value ?? nil
        let openAnnotations = annotations.filter(\.isOpen)

        if !tabs.isEmpty || !annotations.isEmpty || verification != nil {
            detailSection(title: store.tx("浏览器与批注摘要", "Browser & Annotations")) {
                VStack(alignment: .leading, spacing: 10) {
                    if let primaryTab = tabs.first {
                        HStack(alignment: .top, spacing: 8) {
                            Image(systemName: "globe")
                                .font(.caption)
                                .foregroundStyle(LooperTheme.info)
                                .padding(.top, 2)
                            VStack(alignment: .leading, spacing: 2) {
                                Text(primaryTab.title.isEmpty ? store.tx("内置预览标签", "Embedded Preview Tab") : primaryTab.title)
                                    .font(.caption.weight(.semibold))
                                    .lineLimit(1)
                                if !primaryTab.url.isEmpty {
                                    Text(primaryTab.url)
                                        .font(.caption2.monospaced())
                                        .foregroundStyle(.secondary)
                                        .lineLimit(1)
                                }
                            }
                            Spacer()
                            StatusPill(
                                primaryTab.ownerMode == "human"
                                    ? store.tx("人工控制", "Human")
                                    : store.tx("智能体", "Agent"),
                                color: primaryTab.ownerMode == "human" ? LooperTheme.warning : LooperTheme.info
                            )
                        }
                    }

                    if !annotations.isEmpty {
                        HStack(spacing: 6) {
                            Image(systemName: "note.text")
                                .font(.caption)
                                .foregroundStyle(openAnnotations.isEmpty ? .secondary : LooperTheme.warning)
                            Text(
                                store.tx(
                                    "批注：\(openAnnotations.count) 未解决 / 共 \(annotations.count)",
                                    "Annotations: \(openAnnotations.count) open / \(annotations.count) total"
                                )
                            )
                            .font(.caption.weight(.medium))
                            Spacer()
                        }
                        ForEach(openAnnotations.prefix(2)) { item in
                            Text("• \(item.note.isEmpty ? item.selector : item.note)")
                                .font(.caption2)
                                .foregroundStyle(.secondary)
                                .lineLimit(2)
                        }
                    }

                    if let verification {
                        HStack(spacing: 8) {
                            StatusPill(
                                verification.verdict,
                                color: verification.isPassing ? LooperTheme.success : LooperTheme.danger
                            )
                            Text(
                                store.tx(
                                    "控制台错误 \(verification.consoleErrorCount) · 5xx \(verification.network5xxCount)",
                                    "Console \(verification.consoleErrorCount) · 5xx \(verification.network5xxCount)"
                                )
                            )
                            .font(.caption2.monospacedDigit())
                            .foregroundStyle(.secondary)
                            Spacer()
                            if verification.assertionsTotal > 0 {
                                Text("\(verification.assertionsPassed)/\(verification.assertionsTotal)")
                                    .font(.caption2.monospacedDigit().weight(.semibold))
                                    .foregroundStyle(verification.isPassing ? LooperTheme.success : LooperTheme.warning)
                            }
                        }
                    }
                }
            }
            .accessibilityElement(children: .contain)
            .accessibilityLabel(store.tx("浏览器与批注只读摘要", "Read-only browser and annotation summary"))
        }
    }

    // MARK: - Tab 1: 控制 (Control)

    private var controlTabContent: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                if let detailError {
                    inlineErrorBanner(detailError) {
                        Task { await loadFullDetail() }
                    }
                }

                VStack(alignment: .leading, spacing: 8) {
                    HStack {
                        StatusPill(task.hasCostHold ? "cost_hold" : task.status)
                        if let project = task.projectName, !project.isEmpty {
                            Label(project, systemImage: "folder")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                        }
                        Spacer()
                        if isLoadingDetail {
                            ProgressView().controlSize(.small)
                        } else if let cost = task.costUsd {
                            Text(String(format: "$%.2f", cost))
                                .font(.footnote.monospacedDigit().weight(.medium))
                                .foregroundStyle(.secondary)
                        }
                    }

                    Text(task.name)
                        .font(.title3.weight(.semibold))

                    Text("\(store.tx("任务 ID", "Task ID")): \(task.taskId)")
                        .font(.caption.monospaced())
                        .foregroundStyle(.secondary)
                }
                .padding(14)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 14, style: .continuous))

                // 1-Tap Needs You Decision Card (when task requires operator approval)
                if let needsYouAction = resolvedNeedsYouAction {
                    NeedsYouOneTapCardView(
                        action: needsYouAction,
                        isReadOnly: isReadOnly,
                        submittingOptionKey: submittingNeedsYouKey,
                        feedbackMessage: needsYouFeedbackError,
                        store: store,
                        onSelectOption: { option in
                            Task {
                                await submitDetailNeedsYou(action: needsYouAction, option: option)
                            }
                        }
                    )
                }

                // Quick task controls
                detailSection(title: store.tx("任务控制", "Task Controls")) {
                    VStack(spacing: 10) {
                        HStack(spacing: 8) {
                            if task.status == "running" || task.status == "in_progress" {
                                Button(role: .destructive) {
                                    LooperHaptics.warning()
                                    Task {
                                        await store.controlTask(taskId: task.taskId, action: "stop")
                                        await loadFullDetail()
                                    }
                                } label: {
                                    Label(store.tx("停止", "Stop"), systemImage: "stop.fill")
                                        .frame(maxWidth: .infinity)
                                }
                                .buttonStyle(.borderedProminent)
                                .tint(LooperTheme.danger)
                                .disabled(isReadOnly)
                            } else {
                                Button {
                                    LooperHaptics.success()
                                    Task {
                                        await store.controlTask(taskId: task.taskId, action: "start")
                                        await loadFullDetail()
                                    }
                                } label: {
                                    Label(store.tx("启动", "Start"), systemImage: "play.fill")
                                        .frame(maxWidth: .infinity)
                                }
                                .buttonStyle(.borderedProminent)
                                .tint(LooperTheme.success)
                                .disabled(isReadOnly)
                            }

                            Button {
                                LooperHaptics.impactMedium()
                                Task {
                                    await store.controlTask(taskId: task.taskId, action: "restart")
                                    await loadFullDetail()
                                }
                            } label: {
                                Label(store.tx("重启", "Restart"), systemImage: "arrow.counterclockwise")
                                    .frame(maxWidth: .infinity)
                            }
                            .buttonStyle(.bordered)
                            .disabled(isReadOnly)

                            Button(role: .destructive) {
                                LooperHaptics.warning()
                                Task {
                                    await store.controlTask(taskId: task.taskId, action: "cancel")
                                    await loadFullDetail()
                                }
                            } label: {
                                Label(store.tx("取消", "Cancel"), systemImage: "xmark.circle")
                                    .frame(maxWidth: .infinity)
                            }
                            .buttonStyle(.bordered)
                            .disabled(isReadOnly)
                        }

                        if task.hasCostHold {
                            Button {
                                LooperHaptics.success()
                                Task {
                                    await store.releaseCostHold(taskId: task.taskId)
                                    await loadFullDetail()
                                }
                            } label: {
                                Label(
                                    store.tx("放行花费等待", "Release Cost Hold"),
                                    systemImage: "dollarsign.circle.fill"
                                )
                                    .frame(maxWidth: .infinity)
                            }
                            .buttonStyle(.borderedProminent)
                            .tint(LooperTheme.warning)
                            .disabled(isReadOnly)
                        }
                    }
                }

                if let scorecard = resolvedScorecard {
                    collaborationScorecardStrip(scorecard)
                }

                browserSummarySection

                if case .available(let traceSummary) = store.taskTraceSummaryByTaskId[initialTask.taskId],
                   traceSummary.turnCount > 0 {
                    MagpieTraceSummaryCard(summary: traceSummary, store: store)
                }

                if resolvedLiveWorkersResponse != nil || liveWorkersError != nil || isLoadingLiveWorkers {
                    liveWorkersSection
                }

                if let progress = task.latestProgress, !progress.isEmpty {
                    detailSection(title: store.tx("最新进展", "Latest Progress")) {
                        Text(progress)
                            .font(.subheadline)
                            .textSelection(.enabled)
                    }
                }

                let effectiveCoordinatorMode = task.coordinatorMode ?? resolvedLiveWorkersResponse?.coordinatorMode
                let hideEmptyLegacySteps = effectiveCoordinatorMode == "employee" && task.steps.isEmpty
                if !hideEmptyLegacySteps && !task.steps.isEmpty {
                    detailSection(title: store.tx("步骤", "Steps")) {
                        VStack(alignment: .leading, spacing: 10) {
                            ForEach(task.steps) { step in
                                HStack(alignment: .top, spacing: 10) {
                                    Image(systemName: iconForStepStatus(step.status))
                                        .foregroundStyle(LooperTheme.statusColor(for: step.status))
                                    VStack(alignment: .leading, spacing: 2) {
                                        Text(step.stepKey ?? step.id)
                                            .font(.subheadline.weight(.medium))
                                        if let instruction = step.instruction, !instruction.isEmpty {
                                            Text(instruction)
                                                .font(.caption)
                                                .foregroundStyle(.secondary)
                                                .lineLimit(3)
                                        }
                                    }
                                    Spacer()
                                    StatusPill(step.status)
                                }
                            }
                        }
                    }
                }

                if let result = task.resultSummary, !result.isEmpty {
                    detailSection(title: store.tx("执行结果", "Result"), trailing: {
                        Button {
                            #if canImport(UIKit)
                            UIPasteboard.general.string = result
                            #endif
                            LooperHaptics.impactLight()
                            copiedResult = true
                        } label: {
                            Label(
                                copiedResult ? store.tx("已复制", "Copied") : store.tx("复制", "Copy"),
                                systemImage: copiedResult ? "checkmark" : "doc.on.doc"
                            )
                                .font(.caption)
                        }
                    }) {
                        MarkdownMessageContent(markdown: result, store: store)
                    }
                } else if let requirement = task.requirement, !requirement.isEmpty {
                    detailSection(title: store.tx("任务需求", "Requirement")) {
                        MarkdownMessageContent(markdown: requirement, store: store)
                    }
                }
            }
            .padding(16)
        }
    }

    // MARK: - Tab 2: Diff (Single-hand Collapsible Viewer)

    private var diffTabContent: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                if isLoadingDiff {
                    ProgressView(store.tx("正在加载 Diff...", "Loading unified diff..."))
                        .frame(maxWidth: .infinity, minHeight: 200)
                } else if let diffError {
                    inlineErrorBanner(diffError) {
                        Task { await loadDiff() }
                    }
                } else if let diff = diffResponse {
                    if diff.kind != "ok" {
                        ContentUnavailableView(
                            store.tx("Diff 不可用", "Diff Unavailable"),
                            systemImage: "doc.text.magnifyingglass",
                            description: Text(diff.reason ?? store.tx("当前工作区 Diff 不可用。", "Workspace diff is unavailable."))
                        )
                        .padding(.top, 40)
                    } else if diff.files.isEmpty {
                        ContentUnavailableView(
                            store.tx("无文件变更", "No Changes"),
                            systemImage: "checkmark.circle",
                            description: Text(store.tx("当前任务暂无已变更文件。", "This task currently has no changed files."))
                        )
                        .padding(.top, 40)
                    } else {
                        let totalAdd = diff.files.reduce(0) { $0 + $1.additions }
                        let totalDel = diff.files.reduce(0) { $0 + $1.deletions }
                        HStack(spacing: 12) {
                            Label(
                                store.tx("\(diff.files.count) 个文件", "\(diff.files.count) files"),
                                systemImage: "doc.on.doc"
                            )
                                .font(.caption.weight(.semibold))
                            Text("+\(totalAdd)")
                                .font(.caption.monospacedDigit().weight(.semibold))
                                .foregroundStyle(LooperTheme.success)
                            Text("-\(totalDel)")
                                .font(.caption.monospacedDigit().weight(.semibold))
                                .foregroundStyle(LooperTheme.danger)
                            Spacer()
                            Button(
                                expandedDiffPaths.count == diff.files.count
                                    ? store.tx("全部折叠", "Collapse All")
                                    : store.tx("全部展开", "Expand All")
                            ) {
                                if expandedDiffPaths.count == diff.files.count {
                                    expandedDiffPaths.removeAll()
                                } else {
                                    expandedDiffPaths = Set(diff.files.map(\.path))
                                }
                            }
                            .font(.caption.weight(.medium))
                        }
                        .padding(.horizontal, 4)

                        if let banner = diffCommentBanner {
                            HStack(spacing: 8) {
                                Image(systemName: "checkmark.circle.fill")
                                    .foregroundStyle(LooperTheme.success)
                                Text(banner)
                                    .font(.caption)
                                    .foregroundStyle(.primary)
                                Spacer()
                                Button {
                                    diffCommentBanner = nil
                                } label: {
                                    Image(systemName: "xmark")
                                        .font(.caption2)
                                        .foregroundStyle(.secondary)
                                }
                            }
                            .padding(10)
                            .background(LooperTheme.success.opacity(0.12), in: RoundedRectangle(cornerRadius: 10))
                        }

                        ForEach(diff.files) { file in
                            CollapsibleDiffCard(
                                file: file,
                                store: store,
                                isExpanded: Binding(
                                    get: { expandedDiffPaths.contains(file.path) },
                                    set: { open in
                                        if open {
                                            expandedDiffPaths.insert(file.path)
                                        } else {
                                            expandedDiffPaths.remove(file.path)
                                        }
                                    }
                                ),
                                onSelectLine: { selection in
                                    LooperHaptics.impactLight()
                                    selectedDiffLine = selection
                                }
                            )
                        }
                    }
                }
            }
            .padding(16)
        }
    }

    // MARK: - Tab 3: 文件 (Workspace File Tree & Monospace Preview)

    private var filteredFileEntries: [TaskFileEntry] {
        guard let entries = filesResponse?.entries else { return [] }
        let query = fileSearchText.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard !query.isEmpty else { return entries }
        return entries.filter { $0.path.lowercased().contains(query) }
    }

    private var filesTabContent: some View {
        VStack(spacing: 0) {
            HStack(spacing: 8) {
                Image(systemName: "magnifyingglass")
                    .foregroundStyle(.secondary)
                TextField(store.tx("搜索路径...", "Filter path..."), text: $fileSearchText)
                    .textFieldStyle(.plain)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                if !fileSearchText.isEmpty {
                    Button {
                        fileSearchText = ""
                    } label: {
                        Image(systemName: "xmark.circle.fill")
                            .foregroundStyle(.secondary)
                    }
                }
            }
            .padding(10)
            .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
            .padding(.horizontal, 16)
            .padding(.vertical, 10)

            if isLoadingFiles {
                ProgressView(store.tx("正在加载文件...", "Loading files..."))
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            } else if let filesError {
                inlineErrorBanner(filesError) {
                    Task { await loadFiles() }
                }
                .padding(16)
                Spacer()
            } else if let resp = filesResponse, resp.kind != "ok" {
                ContentUnavailableView(
                    store.tx("文件列表不可用", "Files Unavailable"),
                    systemImage: "folder.badge.questionmark",
                    description: Text(resp.reason ?? store.tx("当前任务工作区目录不可用。", "Task workspace directory is unavailable."))
                )
            } else if filteredFileEntries.isEmpty {
                ContentUnavailableView(
                    store.tx("无匹配文件", "No Matching Files"),
                    systemImage: "doc.questionmark",
                    description: Text(store.tx("请尝试清空搜索词或刷新。", "Try clearing the filter or refreshing."))
                )
            } else {
                List(filteredFileEntries) { entry in
                    if entry.isDirectory {
                        HStack(spacing: 10) {
                            Image(systemName: "folder.fill")
                                .foregroundStyle(LooperTheme.accent)
                            Text(entry.path)
                                .font(.footnote.monospaced())
                                .lineLimit(1)
                        }
                    } else {
                        Button {
                            LooperHaptics.impactLight()
                            previewedFilePath = IdentifiablePath(path: entry.path)
                        } label: {
                            HStack(spacing: 10) {
                                Image(systemName: "doc.text")
                                    .foregroundStyle(.secondary)
                                Text(entry.path)
                                    .font(.footnote.monospaced())
                                    .foregroundStyle(.primary)
                                    .lineLimit(1)
                                Spacer()
                                Text(ByteCountFormatter.string(fromByteCount: Int64(entry.size), countStyle: .file))
                                    .font(.caption2.monospacedDigit())
                                    .foregroundStyle(.secondary)
                                Image(systemName: "chevron.right")
                                    .font(.caption2)
                                    .foregroundStyle(.tertiary)
                            }
                        }
                    }
                }
                .listStyle(.plain)
            }
        }
    }

    // MARK: - Tab 4: Git & PR (Branch, CI Status & 1-Click Fix CI)

    private var gitPRTabContent: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 16) {
                if isLoadingGitPR {
                    ProgressView(store.tx("正在加载 Git 与 PR 状态...", "Loading Git & PR status..."))
                        .frame(maxWidth: .infinity, minHeight: 200)
                } else if let gitPRError {
                    inlineErrorBanner(gitPRError) {
                        Task { await loadGitAndPR() }
                    }
                } else {
                    if let git = gitStatus {
                        detailSection(title: store.tx("Git 分支", "Git Branch")) {
                            if git.kind != "ok" {
                                Text(git.reason ?? store.tx("Git 仓库不可用。", "Git repository unavailable."))
                                    .font(.footnote)
                                    .foregroundStyle(.secondary)
                            } else {
                                VStack(alignment: .leading, spacing: 8) {
                                    HStack {
                                        Label(git.branch ?? "detached", systemImage: "arrow.triangle.branch")
                                            .font(.subheadline.monospaced().weight(.semibold))
                                        Spacer()
                                        Text("↑\(git.ahead) ↓\(git.behind)")
                                            .font(.caption.monospacedDigit())
                                            .foregroundStyle(.secondary)
                                    }
                                    if let base = git.baseBranch, !base.isEmpty {
                                        Text("\(store.tx("基线", "Base")): \(base)")
                                            .font(.caption.monospaced())
                                            .foregroundStyle(.secondary)
                                    }
                                    if !git.files.isEmpty {
                                        Divider()
                                        ForEach(git.files.prefix(20)) { file in
                                            HStack(spacing: 8) {
                                                StatusPill(file.staged ? "staged" : file.status)
                                                Text(file.path)
                                                    .font(.caption.monospaced())
                                                    .lineLimit(1)
                                            }
                                        }
                                    }
                                    if !git.commits.isEmpty {
                                        Divider()
                                        Text(store.tx("最近提交", "Recent Commits"))
                                            .font(.caption2.weight(.semibold))
                                            .foregroundStyle(.secondary)
                                        ForEach(git.commits.prefix(5)) { commit in
                                            HStack(alignment: .top, spacing: 8) {
                                                Text(String(commit.sha.prefix(7)))
                                                    .font(.caption2.monospaced())
                                                    .foregroundStyle(LooperTheme.accent)
                                                Text(commit.subject)
                                                    .font(.caption)
                                                    .lineLimit(2)
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }

                    if let prResp = prStatus {
                        detailSection(title: store.tx("Pull Request 与 CI", "Pull Request & CI")) {
                            if let pr = prResp.pr {
                                VStack(alignment: .leading, spacing: 10) {
                                    HStack(alignment: .top) {
                                        VStack(alignment: .leading, spacing: 2) {
                                            Text("#\(pr.number) \(pr.title)")
                                                .font(.subheadline.weight(.semibold))
                                            Text("\(pr.headRef) → \(pr.baseRef)")
                                                .font(.caption.monospaced())
                                                .foregroundStyle(.secondary)
                                        }
                                        Spacer()
                                        StatusPill(pr.state)
                                    }

                                    if let url = URL(string: pr.url) {
                                        Link(destination: url) {
                                            Label(store.tx("在 GitHub 打开 PR", "Open PR on GitHub"), systemImage: "safari")
                                                .font(.caption.weight(.medium))
                                        }
                                    }

                                    if !prResp.checks.isEmpty {
                                        Divider()
                                        ForEach(prResp.checks) { check in
                                            VStack(alignment: .leading, spacing: 4) {
                                                HStack(spacing: 8) {
                                                    Image(systemName: iconForCheckBucket(check.bucket))
                                                        .foregroundStyle(colorForCheckBucket(check.bucket))
                                                    Text(check.name)
                                                        .font(.caption.weight(.medium))
                                                    Spacer()
                                                    StatusPill(check.bucket, color: colorForCheckBucket(check.bucket))
                                                }
                                                if let snippet = check.logSnippet, !snippet.isEmpty {
                                                    Text(snippet)
                                                        .font(.caption2.monospaced())
                                                        .foregroundStyle(LooperTheme.danger)
                                                        .lineLimit(5)
                                                        .padding(8)
                                                        .frame(maxWidth: .infinity, alignment: .leading)
                                                        .background(LooperTheme.danger.opacity(0.08), in: RoundedRectangle(cornerRadius: 8))
                                                }
                                            }
                                        }
                                    }

                                    // 1-click "让 Agent 修复 CI" button
                                    Button {
                                        LooperHaptics.impactMedium()
                                        let failing = prResp.failingChecks
                                        dismiss()
                                        Task {
                                            await store.askAgentToFixCI(
                                                task: task,
                                                pr: pr,
                                                failingChecks: failing
                                            )
                                        }
                                    } label: {
                                        Label(
                                            store.tx("让 Agent 修复 CI", "Ask Agent to Fix CI"),
                                            systemImage: "wrench.and.screwdriver.fill"
                                        )
                                            .frame(maxWidth: .infinity)
                                    }
                                    .buttonStyle(.borderedProminent)
                                    .tint(prResp.failingChecks.isEmpty ? LooperTheme.accent : LooperTheme.danger)
                                    .disabled(isReadOnly)
                                }
                            } else {
                                VStack(alignment: .leading, spacing: 8) {
                                    Text(prResp.reason ?? store.tx("当前分支未关联 Pull Request。", "No pull request found for this branch."))
                                        .font(.footnote)
                                        .foregroundStyle(.secondary)
                                }
                            }
                        }
                    }
                }
            }
            .padding(16)
        }
    }

    // MARK: - Data Loaders

    private var canSendInstruction: Bool {
        !isReadOnly && !isSendingSteer && !instructionDraft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    private var effectiveSteerTargetDispatchId: String? {
        guard !activeLiveWorkers.isEmpty else { return nil }
        if let selected = selectedSteerDispatchId,
           selected == "all" || activeLiveWorkers.contains(where: { $0.dispatchId == selected }) {
            return selected
        }
        return activeLiveWorkers.first?.dispatchId
    }

    private var taskComposerBar: some View {
        VStack(spacing: 6) {
            Divider()
            VoiceDictationStatusStrip(controller: dictationController)

            if let feedback = steerFeedbackMessage, !feedback.isEmpty {
                HStack(spacing: 6) {
                    Image(systemName: steerFeedbackIsError ? "exclamationmark.triangle.fill" : "checkmark.circle.fill")
                        .font(.caption2)
                        .foregroundStyle(steerFeedbackIsError ? LooperTheme.danger : LooperTheme.success)
                    Text(feedback)
                        .font(.caption2.weight(.medium))
                        .foregroundStyle(.primary)
                        .lineLimit(2)
                    Spacer()
                    Button {
                        steerFeedbackMessage = nil
                    } label: {
                        Image(systemName: "xmark")
                            .font(.caption2)
                            .foregroundStyle(.secondary)
                    }
                }
                .padding(.horizontal, 10)
                .padding(.vertical, 6)
                .background(
                    (steerFeedbackIsError ? LooperTheme.danger : LooperTheme.success).opacity(0.12),
                    in: RoundedRectangle(cornerRadius: 8, style: .continuous)
                )
                .padding(.horizontal, 12)
            }

            if !activeLiveWorkers.isEmpty {
                HStack(spacing: 8) {
                    Picker(store.tx("投递模式", "Delivery Mode"), selection: $steerDeliveryMode) {
                        Text(store.tx("实时纠偏", "Steer")).tag(MidTurnSteerDeliveryMode.steer)
                        Text(store.tx("排队", "Queue")).tag(MidTurnSteerDeliveryMode.queued)
                    }
                    .pickerStyle(.segmented)
                    .frame(maxWidth: 168)

                    Spacer(minLength: 4)

                    if activeLiveWorkers.count > 1 {
                        Menu {
                            ForEach(activeLiveWorkers) { worker in
                                Button {
                                    selectedSteerDispatchId = worker.dispatchId
                                } label: {
                                    Text(worker.title.isEmpty ? worker.seatKey : worker.title)
                                }
                            }
                            Divider()
                            Button {
                                selectedSteerDispatchId = "all"
                            } label: {
                                Text(store.tx("全部活跃 Worker", "All Active Workers"))
                            }
                        } label: {
                            HStack(spacing: 4) {
                                Image(systemName: "cpu.fill")
                                    .font(.caption2)
                                Text(selectedSteerTargetLabel)
                                    .font(.caption2.weight(.medium))
                                    .lineLimit(1)
                                Image(systemName: "chevron.up.chevron.down")
                                    .font(.system(size: 8))
                            }
                            .foregroundStyle(LooperTheme.info)
                            .padding(.horizontal, 8)
                            .padding(.vertical, 4)
                            .background(LooperTheme.info.opacity(0.12), in: Capsule())
                        }
                    } else if let onlyWorker = activeLiveWorkers.first {
                        HStack(spacing: 4) {
                            Circle()
                                .fill(LooperTheme.info)
                                .frame(width: 6, height: 6)
                            Text(onlyWorker.title.isEmpty ? onlyWorker.seatKey : onlyWorker.title)
                                .font(.caption2.weight(.medium))
                                .foregroundStyle(.secondary)
                                .lineLimit(1)
                        }
                    }
                }
                .padding(.horizontal, 12)
            }

            HStack(alignment: .bottom, spacing: 8) {
                TextField(
                    composerPlaceholder,
                    text: $instructionDraft,
                    axis: .vertical
                )
                .lineLimit(1 ... 4)
                .textFieldStyle(.plain)
                .padding(.horizontal, 12)
                .padding(.vertical, 8)
                .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 16, style: .continuous))
                .disabled(isReadOnly || isSendingSteer)
                .focused($isInstructionFocused)

                VoiceDictationPill(
                    controller: dictationController,
                    text: $instructionDraft,
                    isDisabled: isReadOnly || isSendingSteer
                )

                Button {
                    sendTaskInstructionDraft()
                } label: {
                    if isSendingSteer {
                        ProgressView()
                            .controlSize(.small)
                    } else {
                        Image(systemName: !activeLiveWorkers.isEmpty && steerDeliveryMode == .steer ? "bolt.circle.fill" : "arrow.up.circle.fill")
                            .font(.title2)
                            .foregroundStyle(
                                canSendInstruction
                                    ? (!activeLiveWorkers.isEmpty && steerDeliveryMode == .steer ? LooperTheme.warning : LooperTheme.accent)
                                    : Color.secondary.opacity(0.4)
                            )
                    }
                }
                .disabled(!canSendInstruction)
                .accessibilityLabel(
                    !activeLiveWorkers.isEmpty
                        ? (steerDeliveryMode == .steer ? store.tx("实时纠偏", "Steer Worker") : store.tx("排队指令", "Queue Instruction"))
                        : store.tx("发送任务指令", "Send task instruction")
                )
            }
            .padding(.horizontal, 12)
            .padding(.bottom, 10)
        }
        .background(LooperTheme.background)
    }

    private var selectedSteerTargetLabel: String {
        guard let targetId = effectiveSteerTargetDispatchId else {
            return store.tx("Worker", "Worker")
        }
        if targetId == "all" {
            return store.tx("全部 (\(activeLiveWorkers.count))", "All (\(activeLiveWorkers.count))")
        }
        if let worker = activeLiveWorkers.first(where: { $0.dispatchId == targetId }) {
            return worker.title.isEmpty ? worker.seatKey : worker.title
        }
        return targetId
    }

    private var composerPlaceholder: String {
        if isReadOnly {
            return store.tx("只读设备", "Read-only device")
        }
        if !activeLiveWorkers.isEmpty {
            return steerDeliveryMode == .steer
                ? store.tx("实时纠偏运行中的 Worker...", "Steer active worker mid-turn...")
                : store.tx("排队发送下一轮指令...", "Queue instruction for next turn...")
        }
        return store.tx("给任务发送语音或文字指令...", "Send voice or text instruction to task...")
    }

    private func sendTaskInstructionDraft() {
        dictationController.stopRecording()
        let text = instructionDraft.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { return }

        if let targetDispatch = effectiveSteerTargetDispatchId {
            let mode = steerDeliveryMode
            instructionDraft = ""
            isInstructionFocused = false
            isSendingSteer = true
            steerFeedbackMessage = nil
            steerFeedbackIsError = false
            LooperHaptics.impactMedium()
            Task {
                defer { isSendingSteer = false }
                do {
                    let receipt = try await store.sendMidTurnSteer(
                        taskId: task.taskId,
                        dispatchId: targetDispatch,
                        message: text,
                        deliveryMode: mode
                    )
                    LooperHaptics.success()
                    steerFeedbackIsError = false
                    steerFeedbackMessage = formattedSteerReceiptMessage(receipt)
                    await loadLiveWorkers()
                } catch {
                    LooperHaptics.error()
                    steerFeedbackIsError = true
                    steerFeedbackMessage = error.localizedDescription
                    instructionDraft = text
                }
            }
            return
        }

        instructionDraft = ""
        isInstructionFocused = false
        LooperHaptics.impactLight()
        let targetTask = task
        dismiss()
        Task {
            await store.sendTaskInstruction(task: targetTask, instruction: text)
        }
    }

    private func formattedSteerReceiptMessage(_ receipt: MidTurnSteerReceipt) -> String {
        let base: String
        if receipt.wasSteered {
            base = store.tx("已实时纠偏运行中的 Worker", "Steered active worker mid-turn")
        } else if receipt.wasWokenOrResumed {
            base = store.tx("已唤醒空闲 Worker 执行", "Woke idle worker")
        } else if receipt.wasPreempted {
            base = store.tx("已中断当前回合并切入新指令", "Preempted current turn with new instruction")
        } else if receipt.isMixed {
            base = store.tx("部分 Worker 已实时纠偏，部分已排队", "Mixed delivery: some steered, some queued")
        } else if receipt.deliveryMode == .steer {
            base = store.tx("已实时纠偏运行中的 Worker", "Steered active worker mid-turn")
        } else {
            base = store.tx("已加入 Worker 下一轮队列", "Queued for worker next turn")
        }

        guard let reason = receipt.fallbackReason, !reason.isEmpty else {
            return base
        }
        switch reason.lowercased() {
        case "runtime_no_mid_turn_input":
            return base + store.tx("（当前运行时不支持回合中纠偏）", " (runtime does not support mid-turn steer)")
        case "worker_idle":
            return base + store.tx("（Worker 原为空闲）", " (worker was idle)")
        default:
            return "\(base) (\(reason))"
        }
    }

    private func submitDetailNeedsYou(action: TaskBoardNeedsYouAction, option: TaskBoardNeedsYouOption) async {
        guard !isReadOnly, action.canSubmitOneTap else { return }
        submittingNeedsYouKey = option.key
        needsYouFeedbackError = nil
        LooperHaptics.impactMedium()
        let boardItem = resolvedTaskBoardItem ?? TaskBoardItem(
            taskId: task.taskId,
            workItemId: action.itemId,
            title: task.name,
            status: task.status,
            column: .needsYou,
            needsYou: action
        )
        let result = await store.submitNeedsYouDecision(item: boardItem, choiceId: option.key)
        submittingNeedsYouKey = nil
        switch result {
        case .success:
            LooperHaptics.success()
            await loadFullDetail()
        case .failure(let error):
            LooperHaptics.error()
            needsYouFeedbackError = error.localizedDescription
        }
    }

    private func reloadActiveTab() async {
        switch selectedTab {
        case .control:
            async let detailLoad: Void = loadFullDetail()
            async let workersLoad: Void = loadLiveWorkers()
            async let collabLoad: Void = loadCollaborationScorecard()
            async let traceLoad: Void = store.refreshTaskTraceSummary(taskId: initialTask.taskId)
            _ = await (detailLoad, workersLoad, collabLoad, traceLoad)
        case .diff: await loadDiff()
        case .files: await loadFiles()
        case .gitPR: await loadGitAndPR()
        }
    }

    private func ensureTabLoaded(_ tab: WorkspaceTab) async {
        switch tab {
        case .control:
            break
        case .diff:
            if diffResponse == nil { await loadDiff() }
        case .files:
            if filesResponse == nil { await loadFiles() }
        case .gitPR:
            if gitStatus == nil && prStatus == nil { await loadGitAndPR() }
        }
    }

    private func loadFullDetail() async {
        isLoadingDetail = true
        detailError = nil
        defer { isLoadingDetail = false }
        do {
            displayedTask = try await store.fetchTaskDetail(taskId: initialTask.taskId)
        } catch {
            detailError = error.localizedDescription
        }
    }

    private func loadLiveWorkers() async {
        isLoadingLiveWorkers = true
        liveWorkersError = nil
        defer { isLoadingLiveWorkers = false }
        do {
            liveWorkersResponse = try await store.listLiveWorkers(taskId: initialTask.taskId)
        } catch let apiError as LooperAPIError where Self.isUnsupportedLiveWorkersError(apiError) {
            // Older Looper servers without live_workers endpoints stay silent and clean.
            liveWorkersResponse = nil
            liveWorkersError = nil
        } catch {
            liveWorkersError = error.localizedDescription
        }
    }

    private func loadCollaborationScorecard() async {
        do {
            collaborationScorecard = try await store.fetchTaskCollaboration(taskId: initialTask.taskId)
        } catch let apiError as LooperAPIError where Self.isUnsupportedLiveWorkersError(apiError) {
            // Older Looper servers without metrics/task_collaboration stay silent.
            collaborationScorecard = nil
        } catch {
            // Non-fatal: scorecard is supplementary telemetry.
        }
    }

    private func updateLiveWorkerReview(enabled: Bool, applyGlobally: Bool?) async {
        guard !isReadOnly else { return }
        isUpdatingReviewToggle = true
        liveWorkersError = nil
        liveWorkersNotice = nil
        defer { isUpdatingReviewToggle = false }
        do {
            let response = try await store.setLiveWorkerReview(
                enabled: enabled,
                taskId: task.taskId,
                applyGlobally: applyGlobally
            )
            LooperHaptics.success()
            if let existing = resolvedLiveWorkersResponse {
                let updated = LiveWorkersListResponse(
                    taskId: existing.taskId,
                    coordinatorMode: existing.coordinatorMode,
                    coordinatorSessionKey: existing.coordinatorSessionKey,
                    reviewEnabled: response.reviewEnabled,
                    globalReviewEnabled: response.globalReviewEnabled,
                    taskReviewOverride: response.taskReviewOverride,
                    workers: existing.workers,
                    consensus: existing.consensus
                )
                liveWorkersResponse = updated
                store.cacheLiveWorkersResponse(updated)
            }
            if applyGlobally == true {
                liveWorkersNotice = response.globalReviewEnabled
                    ? store.tx("已设为全局默认：自动跟审开启", "Saved as global default: Auto-Review On")
                    : store.tx("已设为全局默认：自动跟审关闭", "Saved as global default: Auto-Review Off")
            } else {
                liveWorkersNotice = response.reviewEnabled
                    ? store.tx("已为当前任务开启异步跟审", "Async review enabled for this task")
                    : store.tx("已为当前任务关闭自动跟审", "Auto-review disabled for this task")
            }
            await loadLiveWorkers()
        } catch {
            LooperHaptics.error()
            liveWorkersError = error.localizedDescription
        }
    }

    private static func isUnsupportedLiveWorkersError(_ error: LooperAPIError) -> Bool {
        switch error {
        case .httpError(let statusCode, _):
            return statusCode == 404 || statusCode == 501
        case .apiError(let code, _, let statusCode):
            return statusCode == 404
                || statusCode == 501
                || code == "not_found"
                || code == "unknown_operation"
                || code == "unsupported"
        default:
            return false
        }
    }

    // MARK: - 4-Dimension Collaboration Scorecard Strip

    @ViewBuilder
    private func collaborationScorecardStrip(_ card: TaskCollaborationScorecard) -> some View {
        let cbCount = card.collaborationAutonomy.circuitBreakCount
        let ignoredRate = card.collaborationAutonomy.ignoredMentionRate
        let rejections = card.quality.reviewRejections

        VStack(alignment: .leading, spacing: 10) {
            Button {
                LooperHaptics.impactLight()
                withAnimation(.easeInOut(duration: 0.2)) {
                    isScorecardExpanded.toggle()
                }
            } label: {
                VStack(alignment: .leading, spacing: 6) {
                    HStack(spacing: 8) {
                        Image(systemName: card.hasAlerts ? "exclamationmark.triangle.fill" : "chart.bar.xaxis")
                            .font(.caption.weight(.semibold))
                            .foregroundStyle(card.hasAlerts ? LooperTheme.warning : LooperTheme.accent)
                        Text(store.tx("协作体检单", "Collaboration Scorecard"))
                            .font(.caption.weight(.semibold))
                            .foregroundStyle(.primary)

                        Spacer(minLength: 4)

                        Text(
                            String(
                                format: "ECR %.1fx · %@ %.0f%%",
                                card.deliverySpeed.effectiveConcurrencyRatio,
                                store.tx("税", "Tax"),
                                card.costEfficiency.coordinationTaxPct
                            )
                        )
                        .font(.caption2.monospacedDigit())
                        .foregroundStyle(.secondary)

                        Image(systemName: isScorecardExpanded ? "chevron.up" : "chevron.down")
                            .font(.caption2.weight(.semibold))
                            .foregroundStyle(.secondary)
                    }

                    // Always show alert badges even in collapsed state (never hide anomalies).
                    if cbCount > 0 || ignoredRate > 0 || rejections > 0 {
                        HStack(spacing: 6) {
                            if cbCount > 0 {
                                StatusPill(
                                    store.tx("熔断 \(cbCount)", "Circuit Break \(cbCount)"),
                                    color: LooperTheme.danger
                                )
                            }
                            if ignoredRate > 0 {
                                StatusPill(
                                    store.tx(
                                        String(format: "忽略 %.0f%%", ignoredRate * 100),
                                        String(format: "Ignored %.0f%%", ignoredRate * 100)
                                    ),
                                    color: LooperTheme.warning
                                )
                            }
                            if rejections > 0 {
                                StatusPill(
                                    store.tx("质询打回 \(rejections)", "Rejections \(rejections)"),
                                    color: LooperTheme.danger
                                )
                            }
                        }
                    }
                }
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)

            if isScorecardExpanded {
                Divider()

                LazyVGrid(
                    columns: [
                        GridItem(.flexible(), spacing: 8),
                        GridItem(.flexible(), spacing: 8)
                    ],
                    spacing: 8
                ) {
                    scorecardQuadCard(
                        title: store.tx("速度与并发", "Delivery Speed"),
                        icon: "bolt.fill",
                        tint: LooperTheme.info
                    ) {
                        scorecardMetricRow(
                            store.tx("有效并发度", "Effective Concurrency"),
                            value: String(format: "%.2fx", card.deliverySpeed.effectiveConcurrencyRatio)
                        )
                        scorecardMetricRow(
                            store.tx("活跃耗时", "Active Wall"),
                            value: formatDurationMs(card.deliverySpeed.activeWallClockMs)
                        )
                        scorecardMetricRow(
                            store.tx("总耗时", "End-to-End"),
                            value: formatDurationMs(card.deliverySpeed.endToEndWallClockMs)
                        )
                    }

                    scorecardQuadCard(
                        title: store.tx("自治与协同", "Autonomy"),
                        icon: "bubble.left.and.bubble.right.fill",
                        tint: LooperTheme.accent
                    ) {
                        scorecardMetricRow(
                            store.tx("房间 / 对等消息", "Room / Peer Msgs"),
                            value: "\(card.collaborationAutonomy.roomMessageCount) / \(card.collaborationAutonomy.peerMessageCount)"
                        )
                        scorecardMetricRow(
                            store.tx("对等闭环率", "Peer Resolution"),
                            value: card.collaborationAutonomy.peerResolutionRate.map {
                                String(format: "%.0f%%", $0 * 100)
                            } ?? "—"
                        )
                        scorecardMetricRow(
                            store.tx("人工介入", "Human Touches"),
                            value: "\(card.collaborationAutonomy.humanInterventions)"
                        )
                    }

                    scorecardQuadCard(
                        title: store.tx("交付质量", "Quality"),
                        icon: "checkmark.seal.fill",
                        tint: card.quality.reviewRejections > 0 ? LooperTheme.warning : LooperTheme.success
                    ) {
                        scorecardMetricRow(
                            store.tx("一次通过率", "First-Pass Rate"),
                            value: card.quality.firstPassRate.map {
                                String(format: "%.0f%%", $0 * 100)
                            } ?? "—"
                        )
                        scorecardMetricRow(
                            store.tx("快修轮次", "Fast-Fix Rounds"),
                            value: "\(card.quality.totalFastFixRounds)"
                        )
                        scorecardMetricRow(
                            store.tx("质询打回", "Review Rejections"),
                            value: "\(card.quality.reviewRejections)"
                        )
                    }

                    scorecardQuadCard(
                        title: store.tx("成本与缓存", "Cost Efficiency"),
                        icon: "dollarsign.circle.fill",
                        tint: LooperTheme.success
                    ) {
                        scorecardMetricRow(
                            store.tx("协调税", "Coord. Tax"),
                            value: String(format: "%.1f%%", card.costEfficiency.coordinationTaxPct)
                        )
                        scorecardMetricRow(
                            store.tx("缓存命中", "Cache Hit"),
                            value: String(format: "%.0f%%", card.costEfficiency.promptCacheHitRate * 100)
                        )
                        scorecardMetricRow(
                            store.tx("浪费占比 / 花费", "Wasted / Cost"),
                            value: String(
                                format: "%.1f%% · $%.2f",
                                card.costEfficiency.wastedWorkPct,
                                card.costEfficiency.totalCostUsd
                            )
                        )
                    }
                }
            }
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(
            LooperTheme.secondaryBackground,
            in: RoundedRectangle(cornerRadius: 14, style: .continuous)
        )
        .overlay(
            RoundedRectangle(cornerRadius: 14, style: .continuous)
                .stroke(
                    card.hasAlerts ? LooperTheme.warning.opacity(0.45) : Color.clear,
                    lineWidth: 1
                )
        )
    }

    @ViewBuilder
    private func scorecardQuadCard<Content: View>(
        title: String,
        icon: String,
        tint: Color,
        @ViewBuilder content: () -> Content
    ) -> some View {
        VStack(alignment: .leading, spacing: 5) {
            Label(title, systemImage: icon)
                .font(.caption2.weight(.semibold))
                .foregroundStyle(tint)
                .lineLimit(1)
            content()
        }
        .padding(9)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(LooperTheme.background, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
    }

    private func scorecardMetricRow(_ label: String, value: String) -> some View {
        HStack(spacing: 4) {
            Text(label)
                .font(.caption2)
                .foregroundStyle(.secondary)
                .lineLimit(1)
            Spacer(minLength: 2)
            Text(value)
                .font(.caption2.monospacedDigit().weight(.semibold))
                .foregroundStyle(.primary)
                .lineLimit(1)
        }
    }

    private func formatDurationMs(_ ms: Int) -> String {
        let totalSeconds = max(0, ms / 1000)
        if totalSeconds < 60 {
            return "\(totalSeconds)s"
        }
        let minutes = totalSeconds / 60
        let seconds = totalSeconds % 60
        if minutes < 60 {
            return "\(minutes)m \(seconds)s"
        }
        let hours = minutes / 60
        return "\(hours)h \(minutes % 60)m"
    }

    // MARK: - Live Workers & Auto-Review Section

    @ViewBuilder
    private var liveWorkersSection: some View {
        detailSection(title: store.tx("实时执行席位与自动跟审", "Live Workers & Auto-Review"), trailing: {
            if isLoadingLiveWorkers {
                ProgressView()
                    .controlSize(.mini)
            } else {
                Button {
                    LooperHaptics.impactLight()
                    Task { await loadLiveWorkers() }
                } label: {
                    Image(systemName: "arrow.clockwise")
                        .font(.caption)
                }
                .accessibilityLabel(store.tx("刷新实时席位", "Refresh live workers"))
            }
        }) {
            VStack(alignment: .leading, spacing: 12) {
                if let error = liveWorkersError {
                    HStack(spacing: 8) {
                        Image(systemName: "exclamationmark.triangle.fill")
                            .foregroundStyle(LooperTheme.danger)
                        Text(error)
                            .font(.caption)
                            .foregroundStyle(LooperTheme.danger)
                            .frame(maxWidth: .infinity, alignment: .leading)
                        Button(store.tx("重试", "Retry")) {
                            Task { await loadLiveWorkers() }
                        }
                        .font(.caption2.weight(.semibold))
                        .buttonStyle(.bordered)
                        .controlSize(.mini)
                        Button {
                            liveWorkersError = nil
                        } label: {
                            Image(systemName: "xmark")
                                .font(.caption2)
                                .foregroundStyle(.secondary)
                        }
                        .buttonStyle(.plain)
                        .accessibilityLabel(store.tx("关闭错误", "Dismiss error"))
                    }
                    .padding(10)
                    .background(LooperTheme.danger.opacity(0.1), in: RoundedRectangle(cornerRadius: 10, style: .continuous))
                }

                if let notice = liveWorkersNotice {
                    HStack(spacing: 8) {
                        Image(systemName: "checkmark.circle.fill")
                            .foregroundStyle(LooperTheme.success)
                        Text(notice)
                            .font(.caption)
                            .foregroundStyle(.primary)
                            .frame(maxWidth: .infinity, alignment: .leading)
                        Button {
                            liveWorkersNotice = nil
                        } label: {
                            Image(systemName: "xmark")
                                .font(.caption2)
                                .foregroundStyle(.secondary)
                        }
                        .buttonStyle(.plain)
                        .accessibilityLabel(store.tx("关闭提示", "Dismiss notice"))
                    }
                    .padding(10)
                    .background(LooperTheme.success.opacity(0.12), in: RoundedRectangle(cornerRadius: 10, style: .continuous))
                }

                if let resp = resolvedLiveWorkersResponse {
                    // 1-tap Review Toggle Bar
                    VStack(alignment: .leading, spacing: 6) {
                        HStack(spacing: 8) {
                            Button {
                                LooperHaptics.impactLight()
                                Task {
                                    await updateLiveWorkerReview(
                                        enabled: !resp.reviewEnabled,
                                        applyGlobally: nil
                                    )
                                }
                            } label: {
                                HStack(spacing: 5) {
                                    if isUpdatingReviewToggle {
                                        ProgressView()
                                            .controlSize(.mini)
                                    } else {
                                        Image(systemName: resp.reviewEnabled ? "checkmark.shield.fill" : "shield.slash")
                                            .font(.caption)
                                    }
                                    Text(
                                        resp.reviewEnabled
                                            ? store.tx("自动跟审：异步开", "Review: Async On")
                                            : store.tx("自动跟审：关", "Review: Off")
                                    )
                                    .font(.caption.weight(.semibold))
                                    .lineLimit(1)
                                }
                                .foregroundStyle(resp.reviewEnabled ? .white : .primary)
                                .padding(.horizontal, 10)
                                .padding(.vertical, 6)
                                .background(
                                    resp.reviewEnabled
                                        ? LooperTheme.success
                                        : LooperTheme.separator.opacity(0.25),
                                    in: Capsule()
                                )
                            }
                            .buttonStyle(.plain)
                            .disabled(isReadOnly || isUpdatingReviewToggle)

                            if !isReadOnly {
                                Button {
                                    LooperHaptics.impactLight()
                                    Task {
                                        await updateLiveWorkerReview(
                                            enabled: resp.reviewEnabled,
                                            applyGlobally: true
                                        )
                                    }
                                } label: {
                                    Text(store.tx("设为全局默认", "Set as global default"))
                                        .font(.caption2.weight(.medium))
                                }
                                .buttonStyle(.bordered)
                                .controlSize(.mini)
                                .disabled(isUpdatingReviewToggle)
                            }

                            Spacer(minLength: 0)
                        }

                        HStack(spacing: 6) {
                            Text(
                                resp.globalReviewEnabled
                                    ? store.tx("全局默认：开", "Global default: On")
                                    : store.tx("全局默认：关", "Global default: Off")
                            )
                            .font(.caption2)
                            .foregroundStyle(.secondary)
                            if resp.taskReviewOverride != nil {
                                Text("·")
                                    .font(.caption2)
                                    .foregroundStyle(.secondary)
                                Text(store.tx("当前任务已单独配置", "Task override active"))
                                    .font(.caption2)
                                    .foregroundStyle(LooperTheme.accent)
                            }
                            if isReadOnly {
                                Text("·")
                                    .font(.caption2)
                                    .foregroundStyle(.secondary)
                                Label(store.tx("只读", "Read-only"), systemImage: "lock.fill")
                                    .font(.caption2)
                                    .foregroundStyle(LooperTheme.warning)
                            }
                        }
                    }

                    Divider()

                    if let consensus = resp.consensus {
                        consensusStatusBanner(consensus)
                    }

                    if resp.workers.isEmpty {
                        Text(
                            store.tx(
                                "当前任务暂无活跃执行席位。",
                                "No live worker seats attached to this task yet."
                            )
                        )
                        .font(.caption)
                        .foregroundStyle(.secondary)
                    } else {
                        VStack(spacing: 8) {
                            ForEach(resp.workers) { worker in
                                Button {
                                    LooperHaptics.impactLight()
                                    selectedLiveWorker = worker
                                } label: {
                                    liveWorkerSeatRow(worker)
                                }
                                .buttonStyle(.plain)
                            }
                        }
                    }
                } else if isLoadingLiveWorkers {
                    HStack(spacing: 8) {
                        ProgressView()
                            .controlSize(.mini)
                        Text(store.tx("正在加载执行席位...", "Loading live workers..."))
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }
                }
            }
        }
    }

    @ViewBuilder
    private func consensusStatusBanner(_ consensus: LiveWorkerConsensus) -> some View {
        let openCount = consensus.openConcerns.count
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 8) {
                if openCount > 0 {
                    Label(
                        store.tx(
                            "\(openCount) 条同行质询待收敛",
                            "\(openCount) Open Peer \(openCount == 1 ? "Concern" : "Concerns")"
                        ),
                        systemImage: "exclamationmark.bubble.fill"
                    )
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(LooperTheme.warning)
                    .padding(.horizontal, 9)
                    .padding(.vertical, 4)
                    .background(LooperTheme.warning.opacity(0.14), in: Capsule())
                } else if consensus.ready {
                    Label(
                        store.tx("全员共识就绪", "Consensus Ready"),
                        systemImage: "checkmark.seal.fill"
                    )
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(LooperTheme.success)
                    .padding(.horizontal, 9)
                    .padding(.vertical, 4)
                    .background(LooperTheme.success.opacity(0.14), in: Capsule())
                } else {
                    Label(
                        store.tx(
                            "\(consensus.workingSeats.count) 席位协同中",
                            "\(consensus.workingSeats.count) Working"
                        ),
                        systemImage: "person.2.wave.2.fill"
                    )
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(LooperTheme.info)
                    .padding(.horizontal, 9)
                    .padding(.vertical, 4)
                    .background(LooperTheme.info.opacity(0.14), in: Capsule())
                }

                Spacer(minLength: 4)

                if openCount > 0 {
                    Button {
                        LooperHaptics.impactLight()
                        withAnimation(.easeInOut(duration: 0.18)) {
                            isConcernsExpanded.toggle()
                        }
                    } label: {
                        Text(isConcernsExpanded ? store.tx("收起", "Hide") : store.tx("查看质询", "Inspect"))
                            .font(.caption2.weight(.semibold))
                    }
                    .buttonStyle(.bordered)
                    .controlSize(.mini)
                } else if !consensus.agreedSeats.isEmpty {
                    Text(
                        store.tx(
                            "已达成：\(consensus.agreedSeats.count)",
                            "Agreed: \(consensus.agreedSeats.count)"
                        )
                    )
                    .font(.caption2.monospacedDigit())
                    .foregroundStyle(.secondary)
                }
            }

            if openCount > 0 && isConcernsExpanded {
                VStack(alignment: .leading, spacing: 6) {
                    ForEach(consensus.openConcerns) { concern in
                        VStack(alignment: .leading, spacing: 3) {
                            HStack(spacing: 4) {
                                Text(concern.from.isEmpty ? "peer" : concern.from)
                                    .font(.caption2.monospaced().weight(.semibold))
                                    .foregroundStyle(LooperTheme.warning)
                                if !concern.to.isEmpty {
                                    Text("→ \(concern.to.joined(separator: ", "))")
                                        .font(.caption2.monospaced())
                                        .foregroundStyle(.secondary)
                                        .lineLimit(1)
                                }
                            }
                            if !concern.bodyPreview.isEmpty {
                                Text(concern.bodyPreview)
                                    .font(.caption2)
                                    .foregroundStyle(.primary)
                                    .lineLimit(3)
                            }
                        }
                        .padding(8)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(LooperTheme.background, in: RoundedRectangle(cornerRadius: 8, style: .continuous))
                    }
                }
            }
        }
        .padding(10)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(
            (openCount > 0 ? LooperTheme.warning : (consensus.ready ? LooperTheme.success : LooperTheme.info))
                .opacity(0.08),
            in: RoundedRectangle(cornerRadius: 10, style: .continuous)
        )
    }

    private func liveWorkerSeatRow(_ worker: LiveWorkerSummary) -> some View {
        HStack(alignment: .top, spacing: 10) {
            Image(systemName: worker.isReviewer ? "magnifyingglass.circle.fill" : "cpu.fill")
                .font(.body)
                .foregroundStyle(worker.isReviewer ? Color.indigo : LooperTheme.accent)
                .padding(.top, 2)

            VStack(alignment: .leading, spacing: 4) {
                HStack(spacing: 6) {
                    Text(worker.seatKey.hasPrefix("@") ? worker.seatKey : "@\(worker.seatKey)")
                        .font(.subheadline.monospaced().weight(.semibold))
                        .foregroundStyle(.primary)
                        .lineLimit(1)
                    Spacer(minLength: 4)
                    StatusPill(
                        localizedWorkerState(worker),
                        color: colorForWorkerState(worker)
                    )
                }

                if !worker.title.isEmpty && worker.title != worker.seatKey {
                    Text(worker.title)
                        .font(.caption.weight(.medium))
                        .foregroundStyle(.primary)
                        .lineLimit(1)
                }

                HStack(spacing: 6) {
                    Label(
                        worker.isDuplex
                            ? store.tx("双工", "Duplex")
                            : store.tx("单轮", "Per-turn"),
                        systemImage: worker.isDuplex ? "bolt.horizontal.fill" : "arrow.triangle.2.circlepath"
                    )
                    .font(.caption2.weight(.semibold))
                    .foregroundStyle(worker.isDuplex ? LooperTheme.accent : .secondary)
                    .padding(.horizontal, 6)
                    .padding(.vertical, 2)
                    .background(
                        (worker.isDuplex ? LooperTheme.accent : Color.secondary).opacity(0.12),
                        in: Capsule()
                    )

                    Text(store.tx("\(worker.turnCount) 轮", "\(worker.turnCount) turns"))
                        .font(.caption2.monospacedDigit())
                        .foregroundStyle(.secondary)

                    if let cachePct = worker.cacheHitPercent {
                        Text("Cache \(cachePct)%")
                            .font(.caption2.monospacedDigit().weight(.semibold))
                            .foregroundStyle(cachePct >= 50 ? LooperTheme.success : .secondary)
                            .padding(.horizontal, 6)
                            .padding(.vertical, 2)
                            .background(
                                (cachePct >= 50 ? LooperTheme.success : Color.secondary).opacity(0.12),
                                in: Capsule()
                            )
                    }

                    if let verdict = worker.reviewVerdict, !verdict.isEmpty {
                        StatusPill(
                            verdict,
                            color: verdictColor(verdict)
                        )
                    }
                }

                if let liveSnippet = liveActivitySnippet(for: worker.dispatchId) {
                    HStack(spacing: 5) {
                        Circle()
                            .fill(LooperTheme.accent)
                            .frame(width: 5, height: 5)
                        Text(liveSnippet)
                            .font(.caption.monospaced())
                            .foregroundStyle(LooperTheme.accent)
                            .lineLimit(1)
                    }
                } else if let summary = worker.lastSummary?.trimmingCharacters(in: .whitespacesAndNewlines),
                   !summary.isEmpty {
                    Text(summary)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .lineLimit(2)
                }
            }

            Image(systemName: "chevron.right")
                .font(.caption2)
                .foregroundStyle(.tertiary)
                .padding(.top, 5)
        }
        .padding(10)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(LooperTheme.background, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 10, style: .continuous)
                .stroke(LooperTheme.separator.opacity(0.35), lineWidth: 0.6)
        )
    }

    private func liveActivitySnippet(for dispatchId: String) -> String? {
        guard let buffer = store.liveWorkerBuffers[dispatchId] else { return nil }
        if let err = buffer.lastError?.trimmingCharacters(in: .whitespacesAndNewlines), !err.isEmpty {
            return err
        }
        if let runningTool = buffer.activeTools.last(where: { $0.isRunning }) {
            return store.tx("运行工具: \(runningTool.label)", "Tool: \(runningTool.label)")
        }
        let assistantTrimmed = buffer.assistantText.trimmingCharacters(in: .whitespacesAndNewlines)
        if !assistantTrimmed.isEmpty {
            let tail = assistantTrimmed.split(separator: "\n").last.map(String.init) ?? assistantTrimmed
            return tail
        }
        let thinkingTrimmed = buffer.thinkingText.trimmingCharacters(in: .whitespacesAndNewlines)
        if !thinkingTrimmed.isEmpty {
            return store.tx("思考中… (\(thinkingTrimmed.count) 字)", "Thinking… (\(thinkingTrimmed.count) chars)")
        }
        return nil
    }

    private func localizedWorkerState(_ worker: LiveWorkerSummary) -> String {
        switch worker.state.lowercased() {
        case "starting":
            return store.tx("启动中", "Starting")
        case "working":
            return worker.isReviewer
                ? store.tx("同行质询中", "Peer Critic")
                : store.tx("工作中", "Working")
        case "idle":
            return worker.isReviewer
                ? store.tx("质询待命", "Critic Ready")
                : store.tx("待命保活", "Idle Warm")
        case "stopping":
            return store.tx("停止中", "Stopping")
        case "released":
            return store.tx("已释放", "Released")
        case "failed":
            return store.tx("失败", "Failed")
        default:
            return worker.state
        }
    }

    private func colorForWorkerState(_ worker: LiveWorkerSummary) -> Color {
        switch worker.state.lowercased() {
        case "starting":
            return LooperTheme.info
        case "working":
            return worker.isReviewer ? Color.indigo : LooperTheme.info
        case "idle":
            return LooperTheme.success
        case "stopping":
            return LooperTheme.warning
        case "released":
            return .secondary
        case "failed":
            return LooperTheme.danger
        default:
            return .secondary
        }
    }

    private func verdictColor(_ verdict: String) -> Color {
        switch verdict.lowercased() {
        case "pass", "approve", "approved", "lgtm", "ok":
            return LooperTheme.success
        case "changes_requested", "reject", "rejected", "fail", "failed":
            return LooperTheme.danger
        default:
            return LooperTheme.warning
        }
    }

    private func loadDiff() async {
        isLoadingDiff = true
        diffError = nil
        defer { isLoadingDiff = false }
        do {
            let resp = try await store.fetchTaskDiff(taskId: initialTask.taskId)
            diffResponse = resp
            if expandedDiffPaths.isEmpty, let first = resp.files.first {
                expandedDiffPaths.insert(first.path)
            }
        } catch {
            diffError = error.localizedDescription
        }
    }

    private func loadFiles() async {
        isLoadingFiles = true
        filesError = nil
        defer { isLoadingFiles = false }
        do {
            filesResponse = try await store.listTaskFiles(taskId: initialTask.taskId)
        } catch {
            filesError = error.localizedDescription
        }
    }

    private func loadGitAndPR() async {
        isLoadingGitPR = true
        gitPRError = nil
        defer { isLoadingGitPR = false }
        do {
            async let git = store.fetchTaskGitStatus(taskId: initialTask.taskId)
            async let pr = store.fetchTaskPRStatus(taskId: initialTask.taskId)
            gitStatus = try await git
            prStatus = try await pr
        } catch {
            gitPRError = error.localizedDescription
        }
    }

    // MARK: - Helper Views

    private func inlineErrorBanner(_ message: String, onRetry: @escaping () -> Void) -> some View {
        HStack(spacing: 8) {
            Image(systemName: "exclamationmark.triangle.fill")
                .foregroundStyle(LooperTheme.danger)
            Text(message)
                .font(.footnote)
                .foregroundStyle(LooperTheme.danger)
            Spacer()
            Button(store.tx("重试", "Retry"), action: onRetry)
                .font(.caption.weight(.semibold))
                .buttonStyle(.bordered)
                .controlSize(.mini)
        }
        .padding(12)
        .background(LooperTheme.danger.opacity(0.1), in: RoundedRectangle(cornerRadius: 12))
    }

    @ViewBuilder
    private func detailSection<Content: View>(
        title: String,
        @ViewBuilder content: () -> Content
    ) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(title)
                .font(.footnote.weight(.semibold))
                .foregroundStyle(.secondary)
                .textCase(.uppercase)
            content()
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(14)
                .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
        }
    }

    @ViewBuilder
    private func detailSection<Trailing: View, Content: View>(
        title: String,
        @ViewBuilder trailing: () -> Trailing,
        @ViewBuilder content: () -> Content
    ) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack {
                Text(title)
                    .font(.footnote.weight(.semibold))
                    .foregroundStyle(.secondary)
                    .textCase(.uppercase)
                Spacer()
                trailing()
            }
            content()
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(14)
                .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
        }
    }

    private func iconForStepStatus(_ status: String) -> String {
        switch status.lowercased() {
        case "completed", "accepted", "done": return "checkmark.circle.fill"
        case "running", "in_progress": return "arrow.triangle.2.circlepath.circle.fill"
        case "failed", "error": return "xmark.circle.fill"
        default: return "circle"
        }
    }

    private func iconForCheckBucket(_ bucket: String) -> String {
        switch bucket {
        case "pass": return "checkmark.circle.fill"
        case "fail": return "xmark.octagon.fill"
        case "pending": return "clock.fill"
        default: return "minus.circle"
        }
    }

    private func colorForCheckBucket(_ bucket: String) -> Color {
        switch bucket {
        case "pass": return LooperTheme.success
        case "fail": return LooperTheme.danger
        case "pending": return LooperTheme.warning
        default: return .secondary
        }
    }
}

private struct IdentifiablePath: Identifiable {
    let path: String
    var id: String { path }
}

private struct DiffLineSelection: Identifiable {
    let id = UUID()
    let path: String
    let lineNumber: Int
    let lineText: String
}

private struct DiffDisplayLine: Identifiable {
    let id: Int
    let rawText: String
    let lineNumber: Int?
    let isCommentable: Bool
}

private struct CollapsibleDiffCard: View {
    let file: TaskDiffFile
    let store: LooperStore
    @Binding var isExpanded: Bool
    let onSelectLine: (DiffLineSelection) -> Void

    private var parsedLines: [DiffDisplayLine] {
        let rawLines = file.patch.components(separatedBy: "\n")
        var currentNewLine = 1
        var currentOldLine = 1
        var result: [DiffDisplayLine] = []
        result.reserveCapacity(rawLines.count)

        for (index, line) in rawLines.enumerated() {
            if line.hasPrefix("@@") {
                if let parsed = Self.parseHunkStart(line) {
                    currentOldLine = parsed.oldStart
                    currentNewLine = parsed.newStart
                }
                result.append(DiffDisplayLine(id: index, rawText: line, lineNumber: nil, isCommentable: false))
            } else if line.hasPrefix("+++") || line.hasPrefix("---") || line.hasPrefix("diff --git") || line.hasPrefix("index ") {
                result.append(DiffDisplayLine(id: index, rawText: line, lineNumber: nil, isCommentable: false))
            } else if line.hasPrefix("+") {
                result.append(DiffDisplayLine(id: index, rawText: line, lineNumber: currentNewLine, isCommentable: true))
                currentNewLine += 1
            } else if line.hasPrefix("-") {
                result.append(DiffDisplayLine(id: index, rawText: line, lineNumber: currentOldLine, isCommentable: true))
                currentOldLine += 1
            } else {
                result.append(DiffDisplayLine(id: index, rawText: line, lineNumber: currentNewLine, isCommentable: !line.isEmpty))
                currentNewLine += 1
                currentOldLine += 1
            }
        }
        return result
    }

    var body: some View {
        DisclosureGroup(isExpanded: $isExpanded) {
            if file.binary {
                Text(store.tx("二进制文件已变更", "Binary file changed"))
                    .font(.caption.monospaced())
                    .foregroundStyle(.secondary)
                    .padding(.top, 8)
            } else if file.patch.isEmpty {
                Text(store.tx("(空差异)", "(Empty patch)"))
                    .font(.caption.monospaced())
                    .foregroundStyle(.secondary)
                    .padding(.top, 8)
            } else {
                VStack(alignment: .leading, spacing: 6) {
                    Text(store.tx("轻点代码行可向 Agent 发送行级修改意见", "Tap a code line to send inline feedback to the Agent"))
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                        .padding(.top, 6)

                    ScrollView(.horizontal, showsIndicators: true) {
                        VStack(alignment: .leading, spacing: 1) {
                            ForEach(parsedLines) { entry in
                                if entry.isCommentable, let lineNum = entry.lineNumber {
                                    Button {
                                        onSelectLine(
                                            DiffLineSelection(
                                                path: file.path,
                                                lineNumber: lineNum,
                                                lineText: entry.rawText
                                            )
                                        )
                                    } label: {
                                        diffLineRow(entry.rawText, lineNumber: lineNum)
                                    }
                                    .buttonStyle(.plain)
                                } else {
                                    diffLineRow(entry.rawText, lineNumber: entry.lineNumber)
                                }
                            }
                        }
                        .padding(.vertical, 6)
                    }
                    .background(LooperTheme.background, in: RoundedRectangle(cornerRadius: 8))
                }
            }
        } label: {
            HStack(spacing: 8) {
                Text(file.path)
                    .font(.caption.monospaced().weight(.semibold))
                    .foregroundStyle(.primary)
                    .lineLimit(1)
                Spacer(minLength: 4)
                Text("+\(file.additions)")
                    .font(.caption2.monospacedDigit().weight(.semibold))
                    .foregroundStyle(LooperTheme.success)
                Text("-\(file.deletions)")
                    .font(.caption2.monospacedDigit().weight(.semibold))
                    .foregroundStyle(LooperTheme.danger)
            }
        }
        .padding(12)
        .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
    }

    private func diffLineRow(_ line: String, lineNumber: Int?) -> some View {
        HStack(spacing: 6) {
            Text(lineNumber.map { String($0) } ?? "")
                .font(.caption2.monospacedDigit())
                .foregroundStyle(.secondary)
                .frame(width: 34, alignment: .trailing)
            Text(line.isEmpty ? " " : line)
                .font(.caption2.monospaced())
                .foregroundStyle(lineForeground(line))
                .frame(maxWidth: .infinity, alignment: .leading)
        }
        .padding(.horizontal, 6)
        .padding(.vertical, 2)
        .background(lineBackground(line))
    }

    private static func parseHunkStart(_ header: String) -> (oldStart: Int, newStart: Int)? {
        // Parses unified diff hunk headers like "@@ -12,7 +45,9 @@".
        let pattern = #"@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@"#
        guard let regex = try? NSRegularExpression(pattern: pattern),
              let match = regex.firstMatch(in: header, range: NSRange(header.startIndex..., in: header)),
              let oldRange = Range(match.range(at: 1), in: header),
              let newRange = Range(match.range(at: 2), in: header),
              let oldStart = Int(header[oldRange]),
              let newStart = Int(header[newRange]) else {
            return nil
        }
        return (oldStart, newStart)
    }

    private func lineForeground(_ line: String) -> Color {
        if line.hasPrefix("+") && !line.hasPrefix("+++") {
            return LooperTheme.success
        }
        if line.hasPrefix("-") && !line.hasPrefix("---") {
            return LooperTheme.danger
        }
        if line.hasPrefix("@@") {
            return LooperTheme.info
        }
        return .primary
    }

    private func lineBackground(_ line: String) -> Color {
        if line.hasPrefix("+") && !line.hasPrefix("+++") {
            return LooperTheme.success.opacity(0.12)
        }
        if line.hasPrefix("-") && !line.hasPrefix("---") {
            return LooperTheme.danger.opacity(0.12)
        }
        if line.hasPrefix("@@") {
            return LooperTheme.info.opacity(0.08)
        }
        return .clear
    }
}

private struct DiffLineCommentSheet: View {
    let task: TaskSummary
    let selection: DiffLineSelection
    let isReadOnly: Bool
    @Bindable var store: LooperStore
    let onDispatched: (String) -> Void
    @Environment(\.dismiss) private var dismiss

    @State private var commentText = ""
    @State private var isSending = false
    @State private var errorMessage: String?

    private var quickSuggestions: [String] {
        [
            store.tx("请修复这里的边界条件", "Please fix the edge case here"),
            store.tx("请补充对应的单元测试", "Please add unit tests for this"),
            store.tx("请简化这里的实现", "Please simplify this implementation"),
        ]
    }

    var body: some View {
        NavigationStack {
            VStack(alignment: .leading, spacing: 14) {
                VStack(alignment: .leading, spacing: 6) {
                    Label("\(selection.path):\(selection.lineNumber)", systemImage: "text.bubble.fill")
                        .font(.caption.monospaced().weight(.semibold))
                        .foregroundStyle(LooperTheme.accent)

                    Text(selection.lineText)
                        .font(.caption.monospaced())
                        .padding(10)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 8))
                        .lineLimit(4)
                }

                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 8) {
                        ForEach(quickSuggestions, id: \.self) { suggestion in
                            Button(suggestion) {
                                commentText = suggestion
                            }
                            .font(.caption)
                            .buttonStyle(.bordered)
                            .controlSize(.small)
                        }
                    }
                }

                TextField(
                    store.tx("输入要发给任务 Agent 的修改指令...", "Enter feedback for the task Agent..."),
                    text: $commentText,
                    axis: .vertical
                )
                    .lineLimit(3 ... 6)
                    .textFieldStyle(.plain)
                    .padding(12)
                    .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 12))
                    .disabled(isReadOnly || isSending)

                if let errorMessage {
                    VStack(alignment: .leading, spacing: 8) {
                        Text(errorMessage)
                            .font(.caption)
                            .foregroundStyle(LooperTheme.danger)
                        Button {
                            let fallbackText = "在 \(selection.path):\(selection.lineNumber) (\(selection.lineText))：\(commentText.trimmingCharacters(in: .whitespacesAndNewlines))"
                            dismiss()
                            Task {
                                await store.sendTaskInstruction(task: task, instruction: fallbackText)
                            }
                        } label: {
                            Label(store.tx("改为通过秘书发送", "Send via Secretary instead"), systemImage: "sparkles")
                                .font(.caption.weight(.semibold))
                        }
                        .buttonStyle(.bordered)
                        .controlSize(.small)
                    }
                }

                Spacer()

                Button {
                    Task { await dispatchComment() }
                } label: {
                    Group {
                        if isSending {
                            ProgressView()
                        } else {
                            Label(store.tx("发送到任务 Agent", "Send to Task Agent"), systemImage: "paperplane.fill")
                        }
                    }
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 6)
                }
                .buttonStyle(.borderedProminent)
                .disabled(isReadOnly || isSending || commentText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
            }
            .padding(16)
            .navigationTitle(store.tx("Diff 行级批注", "Diff Line Comment"))
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button(store.tx("取消", "Cancel")) { dismiss() }
                }
            }
        }
        .presentationDetents([.medium, .large])
    }

    private func dispatchComment() async {
        let trimmed = commentText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        isSending = true
        errorMessage = nil
        defer { isSending = false }
        do {
            _ = try await store.sendTaskDiffComment(
                taskId: task.taskId,
                path: selection.path,
                line: selection.lineNumber,
                comment: trimmed
            )
            LooperHaptics.success()
            onDispatched(
                store.tx(
                    "已发送行级批注至 \(selection.path):\(selection.lineNumber)",
                    "Sent line comment to \(selection.path):\(selection.lineNumber)"
                )
            )
            dismiss()
        } catch {
            LooperHaptics.error()
            errorMessage = error.localizedDescription
        }
    }
}

private struct TaskFilePreviewSheet: View {
    let taskId: String
    let path: String
    let isReadOnly: Bool
    @Bindable var store: LooperStore
    @Environment(\.dismiss) private var dismiss

    @State private var fileResponse: TaskFileContentResponse?
    @State private var isLoading = true
    @State private var errorMessage: String?
    @State private var copied = false

    // M5 Quick-Edit & 409 Optimistic Lock Conflict State
    @State private var isEditing = false
    @State private var draftContent = ""
    @State private var currentSha256: String?
    @State private var isSaving = false
    @State private var saveErrorMessage: String?
    @State private var saveSuccessMessage: String?
    @State private var conflictAlertMessage: String?

    private var canEdit: Bool {
        guard !isReadOnly, let file = fileResponse else { return false }
        return file.kind == "ok" && !file.binary && !file.truncated && file.encoding == "utf-8"
    }

    private var hasUnsavedChanges: Bool {
        guard let file = fileResponse else { return false }
        return draftContent != file.content
    }

    var body: some View {
        NavigationStack {
            Group {
                if isLoading {
                    ProgressView(store.tx("正在读取文件...", "Reading file..."))
                } else if let errorMessage {
                    ContentUnavailableView(
                        store.tx("无法读取文件", "Unable to Read File"),
                        systemImage: "exclamationmark.triangle",
                        description: Text(errorMessage)
                    )
                } else if let file = fileResponse {
                    if file.binary {
                        ContentUnavailableView(
                            store.tx("二进制文件", "Binary File"),
                            systemImage: "doc.zipper",
                            description: Text("\(file.path) (\(file.size) bytes)")
                        )
                    } else if isEditing {
                        VStack(spacing: 0) {
                            if let saveErrorMessage {
                                HStack(spacing: 8) {
                                    Image(systemName: "exclamationmark.triangle.fill")
                                        .foregroundStyle(LooperTheme.danger)
                                    Text(saveErrorMessage)
                                        .font(.caption)
                                        .foregroundStyle(LooperTheme.danger)
                                    Spacer()
                                }
                                .padding(10)
                                .background(LooperTheme.danger.opacity(0.1))
                            }
                            TextEditor(text: $draftContent)
                                .font(.caption.monospaced())
                                .textInputAutocapitalization(.never)
                                .autocorrectionDisabled()
                                .padding(10)
                        }
                    } else {
                        VStack(spacing: 0) {
                            if let saveSuccessMessage {
                                HStack(spacing: 6) {
                                    Image(systemName: "checkmark.circle.fill")
                                        .foregroundStyle(LooperTheme.success)
                                    Text(saveSuccessMessage)
                                        .font(.caption)
                                    Spacer()
                                }
                                .padding(.horizontal, 14)
                                .padding(.vertical, 8)
                                .background(LooperTheme.success.opacity(0.12))
                            }
                            ScrollView([.vertical, .horizontal]) {
                                Text(file.content)
                                    .font(.caption.monospaced())
                                    .textSelection(.enabled)
                                    .padding(14)
                                    .frame(maxWidth: .infinity, alignment: .leading)
                            }
                        }
                    }
                }
            }
            .navigationTitle((path as NSString).lastPathComponent)
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    if isEditing {
                        Button(store.tx("取消", "Cancel")) {
                            draftContent = fileResponse?.content ?? ""
                            saveErrorMessage = nil
                            isEditing = false
                        }
                        .disabled(isSaving)
                    } else if let content = fileResponse?.content, !content.isEmpty {
                        Button {
                            #if canImport(UIKit)
                            UIPasteboard.general.string = content
                            #endif
                            LooperHaptics.impactLight()
                            copied = true
                        } label: {
                            Label(
                                copied ? store.tx("已复制", "Copied") : store.tx("复制", "Copy"),
                                systemImage: copied ? "checkmark" : "doc.on.doc"
                            )
                        }
                    }
                }
                ToolbarItemGroup(placement: .topBarTrailing) {
                    if isEditing {
                        Button {
                            Task { await saveEdits() }
                        } label: {
                            if isSaving {
                                ProgressView().controlSize(.small)
                            } else {
                                Text(store.tx("保存", "Save")).fontWeight(.semibold)
                            }
                        }
                        .disabled(isSaving || !hasUnsavedChanges)
                    } else {
                        if canEdit {
                            Button(store.tx("编辑", "Edit")) {
                                draftContent = fileResponse?.content ?? ""
                                saveErrorMessage = nil
                                saveSuccessMessage = nil
                                isEditing = true
                            }
                        }
                        Button(store.tx("完成", "Done")) { dismiss() }
                    }
                }
            }
            .alert(
                store.tx("文件已在磁盘变更 (409 Conflict)", "File Changed on Disk (409 Conflict)"),
                isPresented: Binding(
                    get: { conflictAlertMessage != nil },
                    set: { if !$0 { conflictAlertMessage = nil } }
                )
            ) {
                Button(store.tx("重新加载最新内容", "Reload Latest"), role: .destructive) {
                    conflictAlertMessage = nil
                    isEditing = false
                    Task { await loadContent() }
                }
                Button(store.tx("继续编辑", "Keep Editing"), role: .cancel) {
                    conflictAlertMessage = nil
                }
            } message: {
                Text(conflictAlertMessage ?? store.tx("文件已在磁盘上被修改，请先重新加载再保存。", "File changed on disk. Reload before saving."))
            }
            .task {
                await loadContent()
            }
        }
    }

    private static func sha256Hex(of text: String) -> String {
        let digest = SHA256.hash(data: Data(text.utf8))
        return digest.map { String(format: "%02x", $0) }.joined()
    }

    private func loadContent() async {
        isLoading = true
        errorMessage = nil
        saveErrorMessage = nil
        defer { isLoading = false }
        do {
            let loaded = try await store.readTaskFile(taskId: taskId, path: path)
            fileResponse = loaded
            draftContent = loaded.content
            currentSha256 = loaded.sha256 ?? Self.sha256Hex(of: loaded.content)
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    private func saveEdits() async {
        guard let file = fileResponse else { return }
        let expected = currentSha256 ?? file.sha256 ?? Self.sha256Hex(of: file.content)
        isSaving = true
        saveErrorMessage = nil
        defer { isSaving = false }
        do {
            let saved = try await store.writeTaskFile(
                taskId: taskId,
                path: path,
                content: draftContent,
                expectedSha256: expected
            )
            currentSha256 = saved.sha256
            fileResponse = TaskFileContentResponse(
                taskId: file.taskId,
                kind: file.kind,
                path: saved.path,
                encoding: file.encoding,
                mimeType: file.mimeType,
                content: draftContent,
                size: saved.bytesWritten,
                truncated: false,
                binary: false,
                sha256: saved.sha256,
                reason: nil
            )
            isEditing = false
            saveSuccessMessage = store.tx(
                "已保存 (\(saved.bytesWritten) B)",
                "Saved (\(saved.bytesWritten) B)"
            )
            LooperHaptics.success()
        } catch let apiError as LooperAPIError {
            LooperHaptics.error()
            if case .fileConflict(let latestSha, let message) = apiError {
                if let latestSha, !latestSha.isEmpty {
                    conflictAlertMessage = store.tx(
                        "\(message)\n最新 SHA-256: \(latestSha.prefix(12))…",
                        "\(message)\nLatest SHA-256: \(latestSha.prefix(12))…"
                    )
                } else {
                    conflictAlertMessage = message
                }
            } else {
                saveErrorMessage = apiError.localizedDescription
            }
        } catch {
            LooperHaptics.error()
            saveErrorMessage = error.localizedDescription
        }
    }
}

/// Native detail sheet for inspecting a single live Worker seat, its stream events,
/// modified files, room messages, collapsed technical metadata, and direct steer/interrupt/release controls.
struct LiveWorkerDetailSheet: View {
    let initialWorker: LiveWorkerSummary
    let isReadOnly: Bool
    @Bindable var store: LooperStore
    let onMutated: () -> Void
    @Environment(\.dismiss) private var dismiss

    @State private var workerDetail: LiveWorkerReadResponse?
    @State private var isLoading = false
    @State private var isSubmittingAction = false
    @State private var errorMessage: String?
    @State private var actionNotice: String?
    @State private var isMetadataExpanded = false
    @State private var isSystemPromptExpanded = false
    @State private var copiedSystemPrompt = false
    @State private var isLiveThinkingExpanded = false
    @State private var messageDraft = ""
    @FocusState private var isDraftFocused: Bool

    private var liveBuffer: LiveWorkerStreamBuffer? {
        store.liveWorkerBuffers[initialWorker.dispatchId]
    }

    private var worker: LiveWorkerSummary {
        let base = store.liveWorkersByTaskId[initialWorker.taskId]?.workers.first(where: {
            $0.dispatchId == initialWorker.dispatchId
        }) ?? workerDetail?.worker ?? initialWorker
        if let liveState = store.liveWorkerStatesByDispatchId[initialWorker.dispatchId] {
            if let embedded = liveState.worker {
                return embedded
            }
            return LiveWorkerSummary(
                dispatchId: base.dispatchId,
                taskId: base.taskId,
                managerId: base.managerId,
                seatKey: liveState.seatKey.isEmpty ? base.seatKey : liveState.seatKey,
                roleKind: base.roleKind,
                roleKey: base.roleKey,
                roleCharter: base.roleCharter,
                title: base.title,
                state: liveState.state.isEmpty ? base.state : liveState.state,
                transportMode: base.transportMode,
                worktreeMode: base.worktreeMode,
                workDir: base.workDir,
                ownedPaths: base.ownedPaths,
                turnCount: base.turnCount,
                cachedInputTokens: base.cachedInputTokens,
                totalInputTokens: base.totalInputTokens,
                cacheHitRatio: base.cacheHitRatio,
                reviewMode: base.reviewMode,
                reviewVerdict: liveState.hasReviewVerdictField ? liveState.reviewVerdict : base.reviewVerdict,
                lastReviewedSha: base.lastReviewedSha,
                fastFixRounds: base.fastFixRounds,
                lastOutcome: base.lastOutcome,
                lastSummary: base.lastSummary,
                filesModified: base.filesModified,
                keepOpen: base.keepOpen,
                idleExpiresAt: base.idleExpiresAt,
                createdAt: base.createdAt,
                updatedAt: liveState.ts.isEmpty ? base.updatedAt : liveState.ts,
                endedAt: base.endedAt,
                systemPrompt: workerDetail?.worker.systemPrompt ?? base.systemPrompt
            )
        }
        return base
    }

    private var startupSystemPrompt: String? {
        if let loaded = workerDetail?.worker.systemPrompt, !loaded.isEmpty {
            return loaded
        }
        if let current = worker.systemPrompt, !current.isEmpty {
            return current
        }
        return nil
    }

    private var events: [LiveWorkerEvent] {
        let snapshotEvents = workerDetail?.events ?? []
        let streamedEvents = liveBuffer?.liveEvents ?? []
        if streamedEvents.isEmpty { return snapshotEvents }
        if snapshotEvents.isEmpty { return streamedEvents }
        var seenSeqs = Set(snapshotEvents.map(\.seq))
        var merged = snapshotEvents
        for ev in streamedEvents where !seenSeqs.contains(ev.seq) {
            seenSeqs.insert(ev.seq)
            merged.append(ev)
        }
        return merged
    }

    private var roomMessages: [LiveWorkerRoomMessage] {
        let snapshotMessages = workerDetail?.roomMessages ?? []
        let streamedMessages = store.liveRoomMessagesByTaskId[worker.taskId] ?? []
        if streamedMessages.isEmpty { return snapshotMessages }
        if snapshotMessages.isEmpty { return streamedMessages }
        var seenIds = Set(snapshotMessages.map(\.id))
        var merged = snapshotMessages
        for msg in streamedMessages where !seenIds.contains(msg.id) {
            seenIds.insert(msg.id)
            merged.append(msg)
        }
        return merged
    }

    private var displaySeatKey: String {
        let trimmed = worker.seatKey.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return "@\(worker.dispatchId)" }
        return trimmed.hasPrefix("@") ? trimmed : "@\(trimmed)"
    }

    private var isReleased: Bool {
        worker.state.lowercased() == "released"
    }

    private var canSendMessage: Bool {
        !isReadOnly
            && !isReleased
            && !isSubmittingAction
            && !messageDraft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    var body: some View {
        NavigationStack {
            VStack(spacing: 0) {
                ScrollView {
                    VStack(alignment: .leading, spacing: 14) {
                        if let errorMessage {
                            HStack(spacing: 8) {
                                Image(systemName: "exclamationmark.triangle.fill")
                                    .foregroundStyle(LooperTheme.danger)
                                Text(errorMessage)
                                    .font(.caption)
                                    .foregroundStyle(LooperTheme.danger)
                                    .frame(maxWidth: .infinity, alignment: .leading)
                                Button(store.tx("重试", "Retry")) {
                                    Task { await loadDetail() }
                                }
                                .font(.caption2.weight(.semibold))
                                .buttonStyle(.bordered)
                                .controlSize(.mini)
                                Button {
                                    self.errorMessage = nil
                                } label: {
                                    Image(systemName: "xmark")
                                        .font(.caption2)
                                        .foregroundStyle(.secondary)
                                }
                                .buttonStyle(.plain)
                                .accessibilityLabel(store.tx("关闭错误", "Dismiss error"))
                            }
                            .padding(10)
                            .background(LooperTheme.danger.opacity(0.1), in: RoundedRectangle(cornerRadius: 10, style: .continuous))
                        }

                        if let actionNotice {
                            HStack(spacing: 8) {
                                Image(systemName: "checkmark.circle.fill")
                                    .foregroundStyle(LooperTheme.success)
                                Text(actionNotice)
                                    .font(.caption)
                                    .foregroundStyle(.primary)
                                    .frame(maxWidth: .infinity, alignment: .leading)
                                Button {
                                    self.actionNotice = nil
                                } label: {
                                    Image(systemName: "xmark")
                                        .font(.caption2)
                                        .foregroundStyle(.secondary)
                                }
                                .buttonStyle(.plain)
                                .accessibilityLabel(store.tx("关闭提示", "Dismiss notice"))
                            }
                            .padding(10)
                            .background(LooperTheme.success.opacity(0.12), in: RoundedRectangle(cornerRadius: 10, style: .continuous))
                        }

                        // Header card
                        VStack(alignment: .leading, spacing: 8) {
                            HStack(spacing: 8) {
                                Image(systemName: worker.isReviewer ? "magnifyingglass.circle.fill" : "cpu.fill")
                                    .foregroundStyle(worker.isReviewer ? Color.indigo : LooperTheme.accent)
                                Text(displaySeatKey)
                                    .font(.headline.monospaced())
                                Spacer()
                                StatusPill(localizedState, color: stateColor)
                            }

                            if !worker.title.isEmpty && worker.title != worker.seatKey {
                                Text(worker.title)
                                    .font(.subheadline.weight(.medium))
                            }

                            HStack(spacing: 8) {
                                Label(
                                    worker.isDuplex
                                        ? store.tx("双工长连接", "Duplex Chat")
                                        : store.tx("单轮回退", "Per-turn Fallback"),
                                    systemImage: worker.isDuplex ? "bolt.horizontal.fill" : "arrow.triangle.2.circlepath"
                                )
                                .font(.caption2.weight(.semibold))
                                .foregroundStyle(worker.isDuplex ? LooperTheme.accent : .secondary)

                                Text("·")
                                    .font(.caption2)
                                    .foregroundStyle(.secondary)

                                Text(store.tx("\(worker.turnCount) 轮", "\(worker.turnCount) turns"))
                                    .font(.caption2.monospacedDigit())
                                    .foregroundStyle(.secondary)

                                if let cachePct = worker.cacheHitPercent {
                                    Text("·")
                                        .font(.caption2)
                                        .foregroundStyle(.secondary)
                                    Text("Cache \(cachePct)%")
                                        .font(.caption2.monospacedDigit().weight(.semibold))
                                        .foregroundStyle(cachePct >= 50 ? LooperTheme.success : .secondary)
                                }
                            }

                            if let summary = worker.lastSummary?.trimmingCharacters(in: .whitespacesAndNewlines),
                               !summary.isEmpty {
                                Text(summary)
                                    .font(.footnote)
                                    .foregroundStyle(.secondary)
                                    .textSelection(.enabled)
                            }
                        }
                        .padding(14)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 14, style: .continuous))

                        // Low-frequency metadata collapsed by default (UX Evaluator Gate)
                        DisclosureGroup(
                            store.tx("席位元数据（路径、工作区与审阅记录）", "Seat Metadata (Paths, Workspace & Review)"),
                            isExpanded: $isMetadataExpanded
                        ) {
                            VStack(alignment: .leading, spacing: 6) {
                                metadataRow(store.tx("工作区模式", "Worktree Mode"), value: worker.worktreeMode)
                                if !worker.workDir.isEmpty {
                                    metadataRow(store.tx("工作目录", "Work Dir"), value: worker.workDir, monospaced: true)
                                }
                                if !worker.ownedPaths.isEmpty {
                                    metadataRow(
                                        store.tx("归属路径", "Owned Paths"),
                                        value: worker.ownedPaths.joined(separator: ", "),
                                        monospaced: true
                                    )
                                }
                                if let sha = worker.lastReviewedSha, !sha.isEmpty {
                                    metadataRow(store.tx("最近审阅 SHA", "Last Reviewed SHA"), value: sha, monospaced: true)
                                }
                                if let verdict = worker.reviewVerdict, !verdict.isEmpty {
                                    metadataRow(store.tx("审阅结论", "Review Verdict"), value: verdict)
                                }
                                if worker.fastFixRounds > 0 {
                                    metadataRow(store.tx("快修轮次", "Fast-Fix Rounds"), value: "\(worker.fastFixRounds)")
                                }
                                if !worker.roleCharter.isEmpty {
                                    metadataRow(store.tx("职责说明", "Charter"), value: worker.roleCharter)
                                }
                                metadataRow(
                                    store.tx("保活状态", "Keep Open"),
                                    value: worker.keepOpen ? store.tx("是", "Yes") : store.tx("否", "No")
                                )
                            }
                            .padding(.top, 8)
                        }
                        .font(.caption.weight(.semibold))
                        .foregroundStyle(.secondary)
                        .padding(12)
                        .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 12, style: .continuous))

                        // Collapsible Startup System Prompt (collapsed by default)
                        startupSystemPromptSection

                        // Modified files
                        if !worker.filesModified.isEmpty {
                            VStack(alignment: .leading, spacing: 8) {
                                Text(store.tx("已修改文件 (\(worker.filesModified.count))", "Files Modified (\(worker.filesModified.count))"))
                                    .font(.footnote.weight(.semibold))
                                    .foregroundStyle(.secondary)
                                    .textCase(.uppercase)
                                VStack(alignment: .leading, spacing: 4) {
                                    ForEach(worker.filesModified, id: \.self) { filePath in
                                        HStack(spacing: 6) {
                                            Image(systemName: "doc.badge.gearshape")
                                                .font(.caption2)
                                                .foregroundStyle(LooperTheme.accent)
                                            Text(filePath)
                                                .font(.caption.monospaced())
                                                .foregroundStyle(.primary)
                                                .textSelection(.enabled)
                                                .lineLimit(2)
                                        }
                                    }
                                }
                                .padding(12)
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
                            }
                        }

                        // Live stream events (SSE-driven zero-polling updates merged with initial snapshot)
                        VStack(alignment: .leading, spacing: 8) {
                            HStack {
                                Text(store.tx("实时输出流", "Live Stream Events"))
                                    .font(.footnote.weight(.semibold))
                                    .foregroundStyle(.secondary)
                                    .textCase(.uppercase)
                                Spacer()
                                if isLoading {
                                    ProgressView().controlSize(.mini)
                                }
                            }

                            if let buffer = liveBuffer,
                               !buffer.thinkingText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                                DisclosureGroup(
                                    store.tx(
                                        "实时思考过程（\(buffer.thinkingText.count) 字）",
                                        "Live Thinking (\(buffer.thinkingText.count) chars)"
                                    ),
                                    isExpanded: $isLiveThinkingExpanded
                                ) {
                                    ScrollView {
                                        Text(buffer.thinkingText)
                                            .font(.caption)
                                            .foregroundStyle(.secondary)
                                            .frame(maxWidth: .infinity, alignment: .leading)
                                            .textSelection(.enabled)
                                            .padding(.top, 4)
                                    }
                                    .frame(maxHeight: 160)
                                }
                                .font(.caption.weight(.medium))
                                .foregroundStyle(.secondary)
                                .padding(10)
                                .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
                            }

                            if let buffer = liveBuffer, !buffer.activeTools.isEmpty {
                                ScrollView(.horizontal, showsIndicators: false) {
                                    HStack(spacing: 6) {
                                        ForEach(buffer.activeTools) { tool in
                                            HStack(spacing: 4) {
                                                if tool.isRunning {
                                                    ProgressView().controlSize(.mini)
                                                } else if tool.isError {
                                                    Image(systemName: "xmark.circle.fill")
                                                        .font(.caption2)
                                                        .foregroundStyle(LooperTheme.danger)
                                                } else {
                                                    Image(systemName: "checkmark.circle.fill")
                                                        .font(.caption2)
                                                        .foregroundStyle(LooperTheme.success)
                                                }
                                                Text(tool.label)
                                                    .font(.caption2.monospaced().weight(.medium))
                                                    .lineLimit(1)
                                            }
                                            .padding(.horizontal, 8)
                                            .padding(.vertical, 4)
                                            .background(LooperTheme.secondaryBackground, in: Capsule())
                                        }
                                    }
                                }
                            }

                            if events.isEmpty {
                                Text(
                                    isLoading
                                        ? store.tx("正在加载事件流...", "Loading events...")
                                        : store.tx("暂无输出事件。", "No stream events yet.")
                                )
                                .font(.caption)
                                .foregroundStyle(.secondary)
                                .padding(12)
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
                            } else {
                                VStack(alignment: .leading, spacing: 8) {
                                    ForEach(events) { ev in
                                        VStack(alignment: .leading, spacing: 4) {
                                            HStack(spacing: 6) {
                                                Text("#\(ev.seq)")
                                                    .font(.caption2.monospacedDigit())
                                                    .foregroundStyle(.secondary)
                                                StatusPill(ev.kind, color: colorForEventKind(ev.kind))
                                                Spacer()
                                                if !ev.createdAt.isEmpty {
                                                    Text(shortTimestamp(ev.createdAt))
                                                        .font(.caption2.monospacedDigit())
                                                        .foregroundStyle(.tertiary)
                                                }
                                            }
                                            if !ev.text.isEmpty {
                                                Text(ev.text)
                                                    .font(.caption.monospaced())
                                                    .foregroundStyle(.primary)
                                                    .textSelection(.enabled)
                                            }
                                        }
                                        .padding(10)
                                        .frame(maxWidth: .infinity, alignment: .leading)
                                        .background(LooperTheme.background, in: RoundedRectangle(cornerRadius: 8, style: .continuous))
                                    }
                                }
                                .padding(10)
                                .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
                            }
                        }

                        // Room messages
                        if !roomMessages.isEmpty {
                            VStack(alignment: .leading, spacing: 8) {
                                Text(store.tx("协作消息 (\(roomMessages.count))", "Room Messages (\(roomMessages.count))"))
                                    .font(.footnote.weight(.semibold))
                                    .foregroundStyle(.secondary)
                                    .textCase(.uppercase)
                                VStack(alignment: .leading, spacing: 8) {
                                    ForEach(roomMessages) { msg in
                                        VStack(alignment: .leading, spacing: 4) {
                                            HStack(spacing: 6) {
                                                Text(msg.senderSeat.isEmpty ? "operator" : msg.senderSeat)
                                                    .font(.caption.monospaced().weight(.semibold))
                                                    .foregroundStyle(LooperTheme.accent)
                                                StatusPill(msg.kind, color: .secondary)
                                                Spacer()
                                                if !msg.createdAt.isEmpty {
                                                    Text(shortTimestamp(msg.createdAt))
                                                        .font(.caption2.monospacedDigit())
                                                        .foregroundStyle(.tertiary)
                                                }
                                            }
                                            Text(msg.body)
                                                .font(.caption)
                                                .foregroundStyle(.primary)
                                                .textSelection(.enabled)
                                        }
                                        .padding(10)
                                        .frame(maxWidth: .infinity, alignment: .leading)
                                        .background(LooperTheme.background, in: RoundedRectangle(cornerRadius: 8, style: .continuous))
                                    }
                                }
                                .padding(10)
                                .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
                            }
                        }
                    }
                    .padding(16)
                }

                // Bottom direct steer / interrupt / release intervention bar
                interventionBar
            }
            .navigationTitle(displaySeatKey)
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    Button {
                        LooperHaptics.impactLight()
                        Task { await loadDetail() }
                    } label: {
                        Image(systemName: "arrow.clockwise")
                    }
                    .disabled(isLoading)
                    .accessibilityLabel(store.tx("刷新席位详情", "Refresh live worker"))
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button(store.tx("完成", "Done")) { dismiss() }
                }
            }
            .task(id: initialWorker.dispatchId) {
                await loadDetail()
            }
            .onChange(of: store.sseResyncRevision) { _, _ in
                Task { await loadDetail() }
            }
            .onChange(of: liveBuffer?.isDone ?? false) { wasDone, isNowDone in
                if !wasDone && isNowDone && isLiveThinkingExpanded {
                    withAnimation(.easeInOut(duration: 0.18)) {
                        isLiveThinkingExpanded = false
                    }
                }
            }
        }
    }

    private var interventionBar: some View {
        VStack(spacing: 8) {
            Divider()
            if isReadOnly {
                Label(
                    store.tx("只读配对设备，已禁用席位干预。", "Read-only device pairing. Live worker intervention is disabled."),
                    systemImage: "lock.fill"
                )
                .font(.caption)
                .foregroundStyle(LooperTheme.warning)
                .padding(.horizontal, 16)
                .padding(.bottom, 10)
            } else if isReleased {
                Text(store.tx("该席位已释放。", "This worker seat has been released."))
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .padding(.horizontal, 16)
                    .padding(.bottom, 10)
            } else {
                VStack(spacing: 8) {
                    TextField(
                        worker.taskId.isEmpty
                            ? store.tx(
                                "向 \(displaySeatKey) 发送追改指令...",
                                "Send steer instruction to \(displaySeatKey)..."
                            )
                            : store.tx(
                                "向 \(displaySeatKey) 发送追改或打断指令...",
                                "Send steer or interrupt instruction to \(displaySeatKey)..."
                            ),
                        text: $messageDraft,
                        axis: .vertical
                    )
                    .lineLimit(1 ... 4)
                    .textFieldStyle(.plain)
                    .padding(.horizontal, 12)
                    .padding(.vertical, 8)
                    .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
                    .focused($isDraftFocused)
                    .disabled(isSubmittingAction)

                    HStack(spacing: 8) {
                        Button {
                            Task { await sendInstruction(interrupt: false) }
                        } label: {
                            Label(store.tx("发送 / 追改", "Send / Steer"), systemImage: "paperplane.fill")
                                .font(.caption.weight(.semibold))
                                .frame(maxWidth: .infinity)
                        }
                        .buttonStyle(.borderedProminent)
                        .tint(LooperTheme.accent)
                        .controlSize(.small)
                        .disabled(!canSendMessage)

                        if !worker.taskId.isEmpty {
                            Button {
                                Task { await sendInstruction(interrupt: true) }
                            } label: {
                                Text(store.tx("⚡ 打断并转向", "⚡ Interrupt"))
                                    .font(.caption.weight(.semibold))
                                    .lineLimit(1)
                                    .frame(maxWidth: .infinity)
                            }
                            .buttonStyle(.borderedProminent)
                            .tint(LooperTheme.warning)
                            .controlSize(.small)
                            .disabled(!canSendMessage)

                            Button(role: .destructive) {
                                Task { await releaseWorker() }
                            } label: {
                                Text(store.tx("释放", "Release"))
                                    .font(.caption.weight(.semibold))
                            }
                            .buttonStyle(.bordered)
                            .controlSize(.small)
                            .disabled(isSubmittingAction)
                        }
                    }
                }
                .padding(.horizontal, 12)
                .padding(.bottom, 10)
            }
        }
        .background(LooperTheme.background)
    }

    private func metadataRow(_ label: String, value: String, monospaced: Bool = false) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(label)
                .font(.caption2.weight(.medium))
                .foregroundStyle(.secondary)
            Text(value)
                .font(monospaced ? .caption2.monospaced() : .caption2)
                .foregroundStyle(.primary)
                .textSelection(.enabled)
        }
    }

    private var localizedState: String {
        switch worker.state.lowercased() {
        case "starting": return store.tx("启动中", "Starting")
        case "working":
            return worker.isReviewer
                ? store.tx("异步跟审", "Async Review")
                : store.tx("工作中", "Working")
        case "idle": return store.tx("待命保活", "Idle Warm")
        case "stopping": return store.tx("停止中", "Stopping")
        case "released": return store.tx("已释放", "Released")
        case "failed": return store.tx("失败", "Failed")
        default: return worker.state
        }
    }

    private var stateColor: Color {
        switch worker.state.lowercased() {
        case "starting": return LooperTheme.info
        case "working": return worker.isReviewer ? Color.indigo : LooperTheme.info
        case "idle": return LooperTheme.success
        case "stopping": return LooperTheme.warning
        case "released": return .secondary
        case "failed": return LooperTheme.danger
        default: return .secondary
        }
    }

    private var startupSystemPromptSection: some View {
        DisclosureGroup(isExpanded: $isSystemPromptExpanded) {
            startupSystemPromptContent
                .padding(.top, 8)
        } label: {
            HStack(spacing: 6) {
                Image(systemName: "doc.text")
                    .foregroundStyle(LooperTheme.accent)
                Text(store.tx("启动 System Prompt", "Startup System Prompt"))
                if let prompt = startupSystemPrompt {
                    let lineCount = prompt.split(separator: "\n", omittingEmptySubsequences: false).count
                    Spacer(minLength: 4)
                    Text(
                        store.tx(
                            "\(prompt.count.formatted()) 字符 · \(lineCount) 行",
                            "\(prompt.count.formatted()) chars · \(lineCount) lines"
                        )
                    )
                    .font(.caption2.monospacedDigit())
                    .foregroundStyle(.secondary)
                }
            }
        }
        .font(.caption.weight(.semibold))
        .foregroundStyle(.secondary)
        .padding(12)
        .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
    }

    @ViewBuilder
    private var startupSystemPromptContent: some View {
        VStack(alignment: .leading, spacing: 8) {
            if let prompt = startupSystemPrompt {
                HStack(spacing: 8) {
                    Spacer()
                    Button {
                        UIPasteboard.general.string = prompt
                        LooperHaptics.success()
                        copiedSystemPrompt = true
                        Task {
                            try? await Task.sleep(for: .seconds(1.8))
                            copiedSystemPrompt = false
                        }
                    } label: {
                        Label(
                            copiedSystemPrompt
                                ? store.tx("已复制", "Copied")
                                : store.tx("复制", "Copy"),
                            systemImage: copiedSystemPrompt ? "checkmark" : "doc.on.doc"
                        )
                        .font(.caption2.weight(.semibold))
                    }
                    .buttonStyle(.bordered)
                    .controlSize(.mini)
                    .tint(copiedSystemPrompt ? LooperTheme.success : LooperTheme.accent)
                }

                ScrollView {
                    Text(prompt)
                        .font(.caption2.monospaced())
                        .foregroundStyle(.primary)
                        .textSelection(.enabled)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                .frame(maxHeight: 260)
                .padding(10)
                .background(LooperTheme.background, in: RoundedRectangle(cornerRadius: 8, style: .continuous))
            } else if isLoading && workerDetail == nil {
                HStack(spacing: 6) {
                    ProgressView()
                        .controlSize(.mini)
                    Text(store.tx("正在加载启动 System Prompt…", "Loading startup system prompt…"))
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                }
            } else {
                Text(store.tx("暂无启动 System Prompt 记录", "No startup system prompt recorded"))
                    .font(.caption2)
                    .foregroundStyle(.secondary)
            }
        }
    }

    private func colorForEventKind(_ kind: String) -> Color {
        switch kind.lowercased() {
        case "error", "stderr", "failed": return LooperTheme.danger
        case "tool", "tool_use": return LooperTheme.info
        case "result", "completed", "done": return LooperTheme.success
        case "steer", "interrupt": return LooperTheme.warning
        default: return .secondary
        }
    }

    private func shortTimestamp(_ raw: String) -> String {
        if let tIndex = raw.firstIndex(of: "T") {
            let afterT = raw[raw.index(after: tIndex)...]
            return String(afterT.prefix(8))
        }
        return String(raw.suffix(8))
    }

    private func loadDetail() async {
        isLoading = true
        errorMessage = nil
        defer { isLoading = false }
        do {
            workerDetail = try await store.readLiveWorker(dispatchId: initialWorker.dispatchId, limit: 80)
            store.clearLiveWorkerBuffer(for: initialWorker.dispatchId)
        } catch {
            errorMessage = error.localizedDescription
        }
    }

    private func sendInstruction(interrupt: Bool) async {
        let trimmed = messageDraft.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, !isReadOnly else { return }
        isSubmittingAction = true
        errorMessage = nil
        actionNotice = nil
        isDraftFocused = false
        defer { isSubmittingAction = false }
        do {
            if worker.taskId.isEmpty {
                _ = try await store.sendOperatorChat(
                    text: trimmed,
                    target: .liveWorker(dispatchId: worker.dispatchId),
                    sessionId: nil,
                    delivery: .steer
                )
                messageDraft = ""
                LooperHaptics.success()
                actionNotice = store.tx(
                    "已发送追改指令给 \(displaySeatKey)",
                    "Sent steer instruction to \(displaySeatKey)"
                )
            } else {
                let response = try await store.sendToLiveWorker(
                    taskId: worker.taskId,
                    to: worker.seatKey,
                    body: trimmed,
                    kind: LiveWorkerMessageKind.instruct.rawValue,
                    delivery: interrupt ? "interrupt" : "steer",
                    interrupt: interrupt,
                    keepOpen: nil
                )
                messageDraft = ""
                LooperHaptics.success()
                actionNotice = interrupt
                    ? store.tx(
                        "已打断并转向（\(response.interruptStatus.isEmpty ? "interrupt" : response.interruptStatus)）",
                        "Interrupted & redirected (\(response.interruptStatus.isEmpty ? "interrupt" : response.interruptStatus))"
                    )
                    : store.tx(
                        "已发送追改指令（\(response.deliveryMode.isEmpty ? "steer" : response.deliveryMode)）",
                        "Sent steer instruction (\(response.deliveryMode.isEmpty ? "steer" : response.deliveryMode))"
                    )
            }
            await loadDetail()
            onMutated()
        } catch {
            LooperHaptics.error()
            errorMessage = error.localizedDescription
        }
    }

    private func releaseWorker() async {
        guard !isReadOnly, !worker.taskId.isEmpty else { return }
        isSubmittingAction = true
        errorMessage = nil
        actionNotice = nil
        defer { isSubmittingAction = false }
        do {
            _ = try await store.stopLiveWorker(
                taskId: worker.taskId,
                dispatchId: worker.dispatchId,
                action: "release"
            )
            LooperHaptics.warning()
            actionNotice = store.tx("已发送释放指令", "Release requested")
            await loadDetail()
            onMutated()
        } catch {
            LooperHaptics.error()
            errorMessage = error.localizedDescription
        }
    }
}
