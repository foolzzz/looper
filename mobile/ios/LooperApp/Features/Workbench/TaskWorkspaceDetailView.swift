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
                Picker("Workspace Tab", selection: $selectedTab) {
                    ForEach(WorkspaceTab.allCases) { tab in
                        Text(tab.rawValue).tag(tab)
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
                    .accessibilityLabel("Refresh")
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") { dismiss() }
                }
            }
            .task(id: initialTask.taskId) {
                await loadFullDetail()
            }
            .onChange(of: selectedTab) { _, newTab in
                Task { await ensureTabLoaded(newTab) }
            }
            .sheet(item: $previewedFilePath) { item in
                TaskFilePreviewSheet(taskId: task.taskId, path: item.path, store: store)
            }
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

                    Text("Task ID: \(task.taskId)")
                        .font(.caption.monospaced())
                        .foregroundStyle(.secondary)
                }
                .padding(14)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 14, style: .continuous))

                // Quick task controls
                detailSection(title: "任务控制") {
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
                                    Label("停止", systemImage: "stop.fill")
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
                                    Label("启动", systemImage: "play.fill")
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
                                Label("重启", systemImage: "arrow.counterclockwise")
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
                                Label("取消", systemImage: "xmark.circle")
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
                                Label("放行花费等待 (Release Cost Hold)", systemImage: "dollarsign.circle.fill")
                                    .frame(maxWidth: .infinity)
                            }
                            .buttonStyle(.borderedProminent)
                            .tint(LooperTheme.warning)
                            .disabled(isReadOnly)
                        }
                    }
                }

                if let progress = task.latestProgress, !progress.isEmpty {
                    detailSection(title: "Latest Progress") {
                        Text(progress)
                            .font(.subheadline)
                            .textSelection(.enabled)
                    }
                }

                if !task.steps.isEmpty {
                    detailSection(title: "Steps") {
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
                    detailSection(title: "Result", trailing: {
                        Button {
                            #if canImport(UIKit)
                            UIPasteboard.general.string = result
                            #endif
                            LooperHaptics.impactLight()
                            copiedResult = true
                        } label: {
                            Label(copiedResult ? "Copied" : "Copy", systemImage: copiedResult ? "checkmark" : "doc.on.doc")
                                .font(.caption)
                        }
                    }) {
                        MarkdownMessageContent(markdown: result)
                    }
                } else if let requirement = task.requirement, !requirement.isEmpty {
                    detailSection(title: "Requirement") {
                        MarkdownMessageContent(markdown: requirement)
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
                    ProgressView("Loading unified diff...")
                        .frame(maxWidth: .infinity, minHeight: 200)
                } else if let diffError {
                    inlineErrorBanner(diffError) {
                        Task { await loadDiff() }
                    }
                } else if let diff = diffResponse {
                    if diff.kind != "ok" {
                        ContentUnavailableView(
                            "Diff Unavailable",
                            systemImage: "doc.text.magnifyingglass",
                            description: Text(diff.reason ?? "Workspace diff is unavailable.")
                        )
                        .padding(.top, 40)
                    } else if diff.files.isEmpty {
                        ContentUnavailableView(
                            "No Changes",
                            systemImage: "checkmark.circle",
                            description: Text("This task currently has no changed files.")
                        )
                        .padding(.top, 40)
                    } else {
                        let totalAdd = diff.files.reduce(0) { $0 + $1.additions }
                        let totalDel = diff.files.reduce(0) { $0 + $1.deletions }
                        HStack(spacing: 12) {
                            Label("\(diff.files.count) files", systemImage: "doc.on.doc")
                                .font(.caption.weight(.semibold))
                            Text("+\(totalAdd)")
                                .font(.caption.monospacedDigit().weight(.semibold))
                                .foregroundStyle(LooperTheme.success)
                            Text("-\(totalDel)")
                                .font(.caption.monospacedDigit().weight(.semibold))
                                .foregroundStyle(LooperTheme.danger)
                            Spacer()
                            Button(expandedDiffPaths.count == diff.files.count ? "全部折叠" : "全部展开") {
                                if expandedDiffPaths.count == diff.files.count {
                                    expandedDiffPaths.removeAll()
                                } else {
                                    expandedDiffPaths = Set(diff.files.map(\.path))
                                }
                            }
                            .font(.caption.weight(.medium))
                        }
                        .padding(.horizontal, 4)

                        ForEach(diff.files) { file in
                            CollapsibleDiffCard(
                                file: file,
                                isExpanded: Binding(
                                    get: { expandedDiffPaths.contains(file.path) },
                                    set: { open in
                                        if open {
                                            expandedDiffPaths.insert(file.path)
                                        } else {
                                            expandedDiffPaths.remove(file.path)
                                        }
                                    }
                                )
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
                TextField("搜索路径...", text: $fileSearchText)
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
                ProgressView("Loading files...")
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            } else if let filesError {
                inlineErrorBanner(filesError) {
                    Task { await loadFiles() }
                }
                .padding(16)
                Spacer()
            } else if let resp = filesResponse, resp.kind != "ok" {
                ContentUnavailableView(
                    "Files Unavailable",
                    systemImage: "folder.badge.questionmark",
                    description: Text(resp.reason ?? "Task workspace directory is unavailable.")
                )
            } else if filteredFileEntries.isEmpty {
                ContentUnavailableView(
                    "No Matching Files",
                    systemImage: "doc.questionmark",
                    description: Text("Try clearing the filter or refreshing.")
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
                    ProgressView("Loading Git & PR status...")
                        .frame(maxWidth: .infinity, minHeight: 200)
                } else if let gitPRError {
                    inlineErrorBanner(gitPRError) {
                        Task { await loadGitAndPR() }
                    }
                } else {
                    if let git = gitStatus {
                        detailSection(title: "Git Branch") {
                            if git.kind != "ok" {
                                Text(git.reason ?? "Git repository unavailable.")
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
                                        Text("Base: \(base)")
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
                                        Text("Recent Commits")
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
                        detailSection(title: "Pull Request & CI") {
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
                                            Label("在 GitHub 打开 PR", systemImage: "safari")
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
                                        Label("让 Agent 修复 CI", systemImage: "wrench.and.screwdriver.fill")
                                            .frame(maxWidth: .infinity)
                                    }
                                    .buttonStyle(.borderedProminent)
                                    .tint(prResp.failingChecks.isEmpty ? LooperTheme.accent : LooperTheme.danger)
                                    .disabled(isReadOnly)
                                }
                            } else {
                                VStack(alignment: .leading, spacing: 8) {
                                    Text(prResp.reason ?? "No pull request found for this branch.")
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
                    isReadOnly ? "Read-only device" : "给任务发送语音或文字指令...",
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
                .accessibilityLabel("Send task instruction")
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
            Button("Retry", action: onRetry)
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

private struct CollapsibleDiffCard: View {
    let file: TaskDiffFile
    @Binding var isExpanded: Bool

    var body: some View {
        DisclosureGroup(isExpanded: $isExpanded) {
            if file.binary {
                Text("Binary file changed")
                    .font(.caption.monospaced())
                    .foregroundStyle(.secondary)
                    .padding(.top, 8)
            } else if file.patch.isEmpty {
                Text("(Empty patch)")
                    .font(.caption.monospaced())
                    .foregroundStyle(.secondary)
                    .padding(.top, 8)
            } else {
                ScrollView(.horizontal, showsIndicators: true) {
                    VStack(alignment: .leading, spacing: 1) {
                        ForEach(Array(file.patch.components(separatedBy: "\n").enumerated()), id: \.offset) { _, line in
                            Text(line.isEmpty ? " " : line)
                                .font(.caption2.monospaced())
                                .foregroundStyle(lineForeground(line))
                                .padding(.horizontal, 6)
                                .padding(.vertical, 1)
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .background(lineBackground(line))
                        }
                    }
                    .padding(.vertical, 6)
                }
                .background(LooperTheme.background, in: RoundedRectangle(cornerRadius: 8))
                .padding(.top, 8)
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

private struct TaskFilePreviewSheet: View {
    let taskId: String
    let path: String
    @Bindable var store: LooperStore
    @Environment(\.dismiss) private var dismiss

    @State private var fileResponse: TaskFileContentResponse?
    @State private var isLoading = true
    @State private var errorMessage: String?
    @State private var copied = false

    var body: some View {
        NavigationStack {
            Group {
                if isLoading {
                    ProgressView("Reading file...")
                } else if let errorMessage {
                    ContentUnavailableView("Unable to Read File", systemImage: "exclamationmark.triangle", description: Text(errorMessage))
                } else if let file = fileResponse {
                    if file.binary {
                        ContentUnavailableView(
                            "Binary File",
                            systemImage: "doc.zipper",
                            description: Text("\(file.path) (\(file.size) bytes)")
                        )
                    } else {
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
            .navigationTitle((path as NSString).lastPathComponent)
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    if let content = fileResponse?.content, !content.isEmpty {
                        Button {
                            #if canImport(UIKit)
                            UIPasteboard.general.string = content
                            #endif
                            LooperHaptics.impactLight()
                            copied = true
                        } label: {
                            Label(copied ? "Copied" : "Copy", systemImage: copied ? "checkmark" : "doc.on.doc")
                        }
                    }
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") { dismiss() }
                }
            }
            .task {
                await loadContent()
            }
        }
    }

    private func loadContent() async {
        isLoading = true
        errorMessage = nil
        defer { isLoading = false }
        do {
            fileResponse = try await store.readTaskFile(taskId: taskId, path: path)
        } catch {
            errorMessage = error.localizedDescription
        }
    }
}
