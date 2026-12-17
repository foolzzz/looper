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

    // Quick instruction & voice dictation composer state
    @State private var instructionDraft = ""
    @State private var dictationController = VoiceDictationController()
    @FocusState private var isInstructionFocused: Bool

    init(task: TaskSummary, store: LooperStore) {
        self.initialTask = task
        self.store = store
        _displayedTask = State(initialValue: task)
    }

    private var task: TaskSummary { displayedTask }
    private var isReadOnly: Bool { store.activeServer?.scope.allowsWrites == false }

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
                await loadFullDetail()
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

                if let progress = task.latestProgress, !progress.isEmpty {
                    detailSection(title: store.tx("最新进展", "Latest Progress")) {
                        Text(progress)
                            .font(.subheadline)
                            .textSelection(.enabled)
                    }
                }

                if !task.steps.isEmpty {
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
        !isReadOnly && !instructionDraft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    private var taskComposerBar: some View {
        VStack(spacing: 6) {
            Divider()
            VoiceDictationStatusStrip(controller: dictationController)
            HStack(alignment: .bottom, spacing: 8) {
                TextField(
                    isReadOnly
                        ? store.tx("只读设备", "Read-only device")
                        : store.tx("给任务发送语音或文字指令...", "Send voice or text instruction to task..."),
                    text: $instructionDraft,
                    axis: .vertical
                )
                .lineLimit(1 ... 4)
                .textFieldStyle(.plain)
                .padding(.horizontal, 12)
                .padding(.vertical, 8)
                .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 16, style: .continuous))
                .disabled(isReadOnly)
                .focused($isInstructionFocused)

                VoiceDictationPill(
                    controller: dictationController,
                    text: $instructionDraft,
                    isDisabled: isReadOnly
                )

                Button {
                    sendTaskInstructionDraft()
                } label: {
                    Image(systemName: "arrow.up.circle.fill")
                        .font(.title2)
                        .foregroundStyle(canSendInstruction ? LooperTheme.accent : Color.secondary.opacity(0.4))
                }
                .disabled(!canSendInstruction)
                .accessibilityLabel(store.tx("发送任务指令", "Send task instruction"))
            }
            .padding(.horizontal, 12)
            .padding(.bottom, 10)
        }
        .background(LooperTheme.background)
    }

    private func sendTaskInstructionDraft() {
        dictationController.stopRecording()
        let text = instructionDraft.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { return }
        instructionDraft = ""
        isInstructionFocused = false
        LooperHaptics.impactLight()
        let targetTask = task
        dismiss()
        Task {
            await store.sendTaskInstruction(task: targetTask, instruction: text)
        }
    }

    private func reloadActiveTab() async {
        switch selectedTab {
        case .control: await loadFullDetail()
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
