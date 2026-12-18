import LooperKit
import SwiftUI
#if canImport(UIKit)
import UIKit
#endif

/// Primary Tab 2: Back-office Workbench with Digital Employee status filter strip,
/// By-Status / By-Project grouping, live progress indicators, and swipe-to-archive.
struct WorkbenchView: View {
    @Bindable var store: LooperStore
    @State private var selectedTask: TaskSummary?
    @State private var selectedSpecialist: WorkerSpecialist?
    @State private var isSpecialistsExpanded = false

    private struct ProjectTaskGroup: Identifiable {
        let name: String
        let tasks: [TaskSummary]
        let activeCount: Int
        var id: String { name }
    }

    private var activeErrorMessage: String? {
        if let message = store.lastErrorMessage, !message.isEmpty {
            return message
        }
        if case .error(let message) = store.connectionState, !message.isEmpty {
            return message
        }
        return nil
    }

    private var filteredTasks: [TaskSummary] {
        guard let empId = store.selectedWorkbenchManagerFilter else {
            return store.workbenchTasks
        }
        return store.workbenchTasks.filter { ($0.managerId ?? "manager") == empId }
    }

    private var projectGroups: [ProjectTaskGroup] {
        let unassignedLabel = store.tx("未归属项目", "Unassigned")
        var grouped: [String: [TaskSummary]] = [:]
        for task in filteredTasks {
            let trimmed = task.projectName?.trimmingCharacters(in: .whitespacesAndNewlines)
            let key = (trimmed?.isEmpty == false) ? trimmed! : unassignedLabel
            grouped[key, default: []].append(task)
        }
        return grouped.map { name, items in
            let activeCount = items.filter {
                $0.group == "needs_you" || $0.group == "in_progress" || $0.hasCostHold
            }.count
            return ProjectTaskGroup(name: name, tasks: items, activeCount: activeCount)
        }
        .sorted { lhs, rhs in
            let lhsHasActive = lhs.activeCount > 0
            let rhsHasActive = rhs.activeCount > 0
            if lhsHasActive != rhsHasActive {
                return lhsHasActive
            }
            if lhs.activeCount != rhs.activeCount {
                return lhs.activeCount > rhs.activeCount
            }
            return lhs.name.localizedStandardCompare(rhs.name) == .orderedAscending
        }
    }

    private var selectedEmployeeName: String? {
        guard let empId = store.selectedWorkbenchManagerFilter else { return nil }
        if let match = store.activeBackOfficeEmployees.first(where: { $0.id == empId }) {
            return match.name
        }
        if let match = store.managers.first(where: { $0.id == empId }) {
            return match.name
        }
        return empId
    }

    private var isConnectedOrLoaded: Bool {
        if store.activeServer == nil { return false }
        if !store.workbenchTasks.isEmpty || !store.activeBackOfficeEmployees.isEmpty {
            return true
        }
        return store.connectionState == .connected || store.snapshot != nil
    }

    var body: some View {
        NavigationStack {
            Group {
                if store.activeServer == nil {
                    UnpairedPromptView(store: store) {
                        store.selectedTab = .servers
                    }
                } else if !isConnectedOrLoaded, case .hostOffline(let slug, let message) = store.connectionState {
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
                                    await store.refreshWorkbenchData()
                                    await store.refreshSpecialists()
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
                    .refreshable {
                        await store.refreshBootstrap()
                        await store.refreshWorkbenchData()
                    }
                } else if !isConnectedOrLoaded, let error = activeErrorMessage {
                    ScrollView {
                        ContentUnavailableView {
                            Label(
                                store.tx("无法加载任务", "Unable to Load Tasks"),
                                systemImage: "exclamationmark.triangle.fill"
                            )
                        } description: {
                            Text(error)
                        } actions: {
                            Button(store.tx("重试", "Retry")) {
                                Task {
                                    await store.refreshBootstrap()
                                    await store.refreshWorkbenchData()
                                }
                            }
                            .buttonStyle(.borderedProminent)
                        }
                        .padding(.top, 80)
                    }
                    .refreshable {
                        await store.refreshBootstrap()
                        await store.refreshWorkbenchData()
                    }
                } else if !isConnectedOrLoaded && (store.isRefreshing || store.connectionState == .connecting) {
                    ProgressView(store.tx("正在加载任务...", "Loading tasks..."))
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                } else {
                    VStack(spacing: 0) {
                        workbenchTopControls
                        workbenchTaskListContent
                    }
                    .background(LooperTheme.groupedBackground)
                }
            }
            .navigationTitle(store.tx("工作台", "Workbench"))
            .toolbar {
                ToolbarItem(placement: .topBarTrailing) {
                    if store.isRefreshing {
                        ProgressView()
                    } else {
                        Button {
                            Task {
                                await store.refreshBootstrap()
                                await store.refreshWorkbenchData()
                                await store.refreshSpecialists()
                            }
                        } label: {
                            Image(systemName: "arrow.clockwise")
                        }
                        .accessibilityLabel(store.tx("刷新", "Refresh"))
                    }
                }
            }
            .sheet(item: $selectedTask, onDismiss: {
                if let current = store.highlightedTaskId,
                   !current.isEmpty {
                    store.highlightedTaskId = nil
                }
            }) { task in
                TaskWorkspaceDetailView(task: task, store: store)
            }
            .sheet(item: $selectedSpecialist) { specialist in
                SpecialistDirectChatSheet(initialSpecialist: specialist, store: store)
            }
            .task(id: store.activeServerId) {
                if store.activeServer != nil {
                    async let wbLoad: Void = store.refreshWorkbenchData()
                    async let specLoad: Void = store.refreshSpecialists()
                    _ = await (wbLoad, specLoad)
                }
            }
            .onChange(of: store.highlightedTaskId) { _, targetId in
                openHighlightedTaskIfPresent(targetId)
            }
            .onAppear {
                openHighlightedTaskIfPresent(store.highlightedTaskId)
            }
        }
    }

    private var workbenchTopControls: some View {
        VStack(spacing: 8) {
            if !store.activeBackOfficeEmployees.isEmpty {
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 8) {
                        employeeFilterChip(
                            title: store.tx("全部", "All"),
                            isSelected: store.selectedWorkbenchManagerFilter == nil,
                            isBusy: nil,
                            activeCount: 0
                        ) {
                            LooperHaptics.impactLight()
                            store.selectedWorkbenchManagerFilter = nil
                        }

                        ForEach(store.activeBackOfficeEmployees) { employee in
                            employeeFilterChip(
                                title: employee.name,
                                isSelected: store.selectedWorkbenchManagerFilter == employee.id,
                                isBusy: employee.state?.busy == true,
                                activeCount: store.activeTaskCount(forManagerId: employee.id)
                            ) {
                                LooperHaptics.impactLight()
                                if store.selectedWorkbenchManagerFilter == employee.id {
                                    store.selectedWorkbenchManagerFilter = nil
                                } else {
                                    store.selectedWorkbenchManagerFilter = employee.id
                                }
                            }
                        }
                    }
                    .padding(.horizontal, 16)
                }

                if let empId = store.selectedWorkbenchManagerFilter, let empName = selectedEmployeeName {
                    HStack(spacing: 8) {
                        Text(store.tx("正在筛选：\(empName)", "Filtered: \(empName)"))
                            .font(.caption.weight(.medium))
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
                        Spacer(minLength: 4)
                        Button {
                            LooperHaptics.impactLight()
                            Task { await store.openBackOfficeEmployeeChat(empId) }
                        } label: {
                            Label(store.tx("直达对话", "Chat"), systemImage: "bubble.left.fill")
                                .font(.caption.weight(.semibold))
                        }
                        .buttonStyle(.borderedProminent)
                        .tint(Color.indigo)
                        .controlSize(.mini)

                        Button(store.tx("清除", "Clear")) {
                            LooperHaptics.impactLight()
                            store.selectedWorkbenchManagerFilter = nil
                        }
                        .font(.caption.weight(.medium))
                        .buttonStyle(.bordered)
                        .controlSize(.mini)
                    }
                    .padding(.horizontal, 16)
                }
            }

            Picker(store.tx("分组方式", "Grouping"), selection: $store.workbenchGroupingMode) {
                Text(store.tx("按状态", "By Status")).tag(WorkbenchGroupingMode.status)
                Text(store.tx("按项目", "By Project")).tag(WorkbenchGroupingMode.project)
            }
            .pickerStyle(.segmented)
            .padding(.horizontal, 16)
        }
        .padding(.vertical, 10)
        .background(LooperTheme.groupedBackground)
    }

    private func employeeFilterChip(
        title: String,
        isSelected: Bool,
        isBusy: Bool?,
        activeCount: Int,
        action: @escaping () -> Void
    ) -> some View {
        Button(action: action) {
            HStack(spacing: 6) {
                if let isBusy {
                    Circle()
                        .fill(isBusy ? LooperTheme.warning : LooperTheme.success)
                        .frame(width: 7, height: 7)
                }
                Text(title)
                    .font(.caption.weight(.medium))
                    .lineLimit(1)
                if activeCount > 0 {
                    Text("\(activeCount)")
                        .font(.caption2.monospacedDigit().weight(.semibold))
                        .padding(.horizontal, 5)
                        .padding(.vertical, 1)
                        .background(
                            isSelected ? Color.white.opacity(0.24) : LooperTheme.separator.opacity(0.25),
                            in: Capsule()
                        )
                }
            }
            .foregroundStyle(isSelected ? .white : .primary)
            .padding(.horizontal, 11)
            .padding(.vertical, 6)
            .background(
                isSelected ? LooperTheme.accent : LooperTheme.cardBackground,
                in: Capsule()
            )
            .overlay(
                Capsule()
                    .stroke(isSelected ? Color.clear : LooperTheme.separator.opacity(0.35), lineWidth: 0.6)
            )
        }
        .buttonStyle(.plain)
    }

    @ViewBuilder
    private var workbenchTaskListContent: some View {
        if filteredTasks.isEmpty {
            ScrollView {
                VStack(spacing: 16) {
                    if let error = activeErrorMessage {
                        inlineErrorCard(error)
                            .padding(.horizontal, 16)
                            .padding(.top, 8)
                    }
                    if store.specialistsSupported && !store.specialists.isEmpty {
                        collapsedSpecialistsCard
                            .padding(.horizontal, 16)
                            .padding(.top, 8)
                    }
                    if let empName = selectedEmployeeName {
                        ContentUnavailableView {
                            Label(
                                store.tx("「\(empName)」暂无任务", "No Tasks for \(empName)"),
                                systemImage: "tray"
                            )
                        } description: {
                            Text(
                                store.tx(
                                    "当前筛选条件下没有未归档任务，可清除筛选或直接发起对话。",
                                    "No unarchived tasks match this Digital Employee filter."
                                )
                            )
                        } actions: {
                            Button(store.tx("显示全部任务", "Show All Tasks")) {
                                store.selectedWorkbenchManagerFilter = nil
                            }
                            .buttonStyle(.borderedProminent)
                        }
                        .padding(.top, 48)
                    } else {
                        ContentUnavailableView(
                            store.tx("暂无任务", "No Active Tasks"),
                            systemImage: "checkmark.circle",
                            description: Text(
                                store.tx(
                                    "由前台秘书、后台数字员工或定时计划启动的任务会实时出现在这里。",
                                    "Tasks started by the Front-Desk Secretary, Digital Employees, or schedules will appear here in real time."
                                )
                            )
                        )
                        .padding(.top, 64)
                    }
                }
            }
            .refreshable {
                await store.refreshBootstrap()
                await store.refreshWorkbenchData()
                await store.refreshSpecialists()
            }
        } else {
            List {
                if let error = activeErrorMessage {
                    Section {
                        inlineErrorRow(error)
                    }
                }

                if store.specialistsSupported && !store.specialists.isEmpty {
                    Section {
                        DisclosureGroup(isExpanded: $isSpecialistsExpanded) {
                            ForEach(store.specialists) { specialist in
                                specialistRow(specialist)
                            }
                        } label: {
                            specialistsDisclosureLabel
                        }
                    }
                }

                switch store.workbenchGroupingMode {
                case .status:
                    let attentionTasks = filteredTasks.filter { $0.group == "needs_you" || $0.hasCostHold }
                    let runningTasks = filteredTasks.filter { $0.group == "in_progress" && !$0.hasCostHold }
                    let otherTasks = filteredTasks.filter {
                        $0.group != "needs_you" && $0.group != "in_progress" && !$0.hasCostHold
                    }

                    if !attentionTasks.isEmpty {
                        Section(store.tx("待你关注", "Needs Attention")) {
                            ForEach(attentionTasks) { task in
                                taskRow(for: task)
                            }
                        }
                    }

                    if !runningTasks.isEmpty {
                        Section(store.tx("进行中", "In Progress")) {
                            ForEach(runningTasks) { task in
                                taskRow(for: task)
                            }
                        }
                    }

                    if !otherTasks.isEmpty {
                        Section {
                            ForEach(otherTasks) { task in
                                taskRow(for: task)
                            }
                        } header: {
                            Text(store.tx("近期与已结束", "Recent & Completed"))
                        } footer: {
                            if store.activeServer?.scope.allowsWrites != false {
                                Text(store.tx("左滑或长按可归档已结束任务", "Swipe left or long-press to archive finished tasks"))
                            }
                        }
                    }

                case .project:
                    ForEach(projectGroups) { group in
                        Section {
                            ForEach(group.tasks) { task in
                                taskRow(for: task)
                            }
                        } header: {
                            HStack(spacing: 6) {
                                Image(systemName: "folder.fill")
                                    .font(.caption2)
                                    .foregroundStyle(LooperTheme.accent)
                                Text(group.name)
                                Spacer()
                                Text(
                                    group.activeCount > 0
                                        ? "\(group.activeCount)/\(group.tasks.count)"
                                        : "\(group.tasks.count)"
                                )
                                .font(.caption2.monospacedDigit().weight(.semibold))
                                .foregroundStyle(group.activeCount > 0 ? LooperTheme.info : .secondary)
                            }
                        }
                    }
                }
            }
            .listStyle(.insetGrouped)
            .refreshable {
                await store.refreshBootstrap()
                await store.refreshWorkbenchData()
                await store.refreshSpecialists()
            }
        }
    }

    private var specialistsDisclosureLabel: some View {
        let activeChats = store.specialists.filter { $0.activeDirectChatDispatchId != nil || $0.activeDispatchCount > 0 }.count
        return HStack(spacing: 8) {
            Image(systemName: "person.2.badge.gearshape.fill")
                .font(.subheadline)
                .foregroundStyle(LooperTheme.accent)
            Text(
                store.tx(
                    "常驻专岗 · \(store.specialists.count)",
                    "Resident Specialists · \(store.specialists.count)"
                )
            )
            .font(.subheadline.weight(.semibold))
            .foregroundStyle(.primary)
            Spacer()
            if activeChats > 0 {
                StatusPill(
                    store.tx("\(activeChats) 活跃", "\(activeChats) live"),
                    color: LooperTheme.success
                )
            }
        }
    }

    private var collapsedSpecialistsCard: some View {
        DisclosureGroup(isExpanded: $isSpecialistsExpanded) {
            VStack(spacing: 8) {
                ForEach(store.specialists) { specialist in
                    specialistRow(specialist)
                }
            }
            .padding(.top, 8)
        } label: {
            specialistsDisclosureLabel
        }
        .padding(14)
        .background(LooperTheme.cardBackground, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
    }

    private func specialistRow(_ specialist: WorkerSpecialist) -> some View {
        Button {
            LooperHaptics.impactLight()
            selectedSpecialist = specialist
        } label: {
            HStack(alignment: .center, spacing: 10) {
                Image(systemName: specialist.isReviewer ? "magnifyingglass.circle.fill" : "cpu.fill")
                    .font(.body)
                    .foregroundStyle(specialist.isReviewer ? Color.indigo : LooperTheme.accent)

                VStack(alignment: .leading, spacing: 3) {
                    HStack(spacing: 6) {
                        Text(specialist.displayName)
                            .font(.subheadline.weight(.semibold))
                            .foregroundStyle(.primary)
                            .lineLimit(1)
                        StatusPill(
                            specialist.scope == "project"
                                ? store.tx("项目", "Project")
                                : store.tx("全局", "Global"),
                            color: LooperTheme.accent
                        )
                        if let memVer = specialist.memoryVersion {
                            Text("v\(memVer)")
                                .font(.caption2.monospacedDigit())
                                .foregroundStyle(.secondary)
                        }
                    }
                    if !specialist.charter.isEmpty {
                        Text(specialist.charter)
                            .font(.caption)
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
                    }
                }

                Spacer(minLength: 4)

                if specialist.activeDirectChatDispatchId != nil {
                    StatusPill(store.tx("直聊中", "Live"), color: LooperTheme.success)
                }
                Image(systemName: "chevron.right")
                    .font(.caption2)
                    .foregroundStyle(.tertiary)
            }
            .padding(.vertical, 4)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
    }

    @ViewBuilder
    private func taskRow(for task: TaskSummary) -> some View {
        let canArchive = task.isArchivable && store.activeServer?.scope.allowsWrites != false
        let responsibleEmployeeName = resolvedResponsibleEmployeeName(for: task)
        let rawStatus = task.hasCostHold ? "cost_hold" : task.status
        TaskRowButton(
            task: task,
            statusLabel: store.localizedStatusLabel(rawStatus),
            statusColor: LooperTheme.statusColor(for: rawStatus),
            showProject: store.workbenchGroupingMode != .project,
            responsibleEmployeeName: responsibleEmployeeName,
            isHighlighted: store.highlightedTaskId == task.taskId
        ) {
            selectedTask = task
        }
        .swipeActions(edge: .trailing, allowsFullSwipe: false) {
            if canArchive {
                Button {
                    LooperHaptics.impactLight()
                    Task { _ = await store.archiveWorkbenchTask(task.taskId) }
                } label: {
                    Label(store.tx("归档", "Archive"), systemImage: "archivebox")
                }
                .tint(.indigo)
            }
        }
        .contextMenu {
            if canArchive {
                Button {
                    LooperHaptics.impactLight()
                    Task { _ = await store.archiveWorkbenchTask(task.taskId) }
                } label: {
                    Label(store.tx("归档", "Archive"), systemImage: "archivebox")
                }
            }
        }
    }

    private func resolvedResponsibleEmployeeName(for task: TaskSummary) -> String? {
        if task.managerId == "manager" {
            return nil
        }
        if let name = task.managerName?.trimmingCharacters(in: .whitespacesAndNewlines), !name.isEmpty {
            return name
        }
        if let managerId = task.managerId, !managerId.isEmpty,
           let matched = store.managers.first(where: { $0.id == managerId }) {
            return matched.name
        }
        return nil
    }

    private func inlineErrorRow(_ error: String) -> some View {
        HStack(spacing: 10) {
            Image(systemName: "exclamationmark.triangle.fill")
                .foregroundStyle(LooperTheme.danger)
            Text(error)
                .font(.footnote)
                .foregroundStyle(LooperTheme.danger)
            Spacer(minLength: 4)
            Button(store.tx("重试", "Retry")) {
                Task {
                    await store.refreshBootstrap()
                    await store.refreshWorkbenchData()
                }
            }
            .font(.caption.weight(.semibold))
            .buttonStyle(.bordered)
            .controlSize(.mini)
        }
    }

    private func inlineErrorCard(_ error: String) -> some View {
        inlineErrorRow(error)
            .padding(12)
            .background(LooperTheme.danger.opacity(0.1), in: RoundedRectangle(cornerRadius: 12))
    }

    private func openHighlightedTaskIfPresent(_ targetId: String?) {
        guard let targetId, !targetId.isEmpty else { return }
        if let match = store.workbenchTasks.first(where: { $0.taskId == targetId })
            ?? store.snapshot?.activeTasks.first(where: { $0.taskId == targetId }) {
            selectedTask = match
            return
        }
        guard store.activeServer != nil else { return }
        Task {
            do {
                let detail = try await store.fetchTaskDetail(taskId: targetId)
                guard store.highlightedTaskId == targetId else { return }
                selectedTask = detail
            } catch {
                // `store.fetchTaskDetail` records API errors on `store.lastErrorMessage`.
            }
        }
    }
}

private struct TaskRowButton: View {
    let task: TaskSummary
    let statusLabel: String
    let statusColor: Color
    let showProject: Bool
    let responsibleEmployeeName: String?
    let isHighlighted: Bool
    let onTap: () -> Void

    var body: some View {
        Button(action: onTap) {
            VStack(alignment: .leading, spacing: 7) {
                HStack(alignment: .top, spacing: 8) {
                    Text(task.name)
                        .font(.headline)
                        .foregroundStyle(Color.primary)
                        .lineLimit(2)
                    Spacer(minLength: 6)
                    StatusPill(statusLabel, color: statusColor)
                }

                HStack(spacing: 10) {
                    if showProject, let project = task.projectName, !project.isEmpty {
                        Label(project, systemImage: "folder")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
                    }
                    if let employeeName = responsibleEmployeeName, !employeeName.isEmpty {
                        Label(employeeName, systemImage: "person.crop.circle")
                            .font(.caption.weight(.medium))
                            .foregroundStyle(Color.indigo)
                            .lineLimit(1)
                    }
                    Spacer()
                    if let cost = task.costUsd {
                        Text(String(format: "$%.2f", cost))
                            .font(.caption.monospacedDigit())
                            .foregroundStyle(.secondary)
                    }
                }

                if let phase = task.phase, !phase.isEmpty {
                    Text(phase)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }

                if let progress = task.progressFraction {
                    HStack(spacing: 8) {
                        ProgressView(value: progress)
                            .tint(LooperTheme.statusColor(for: task.status))
                        if let completed = task.completedSteps, let total = task.totalSteps {
                            Text("\(completed)/\(total)")
                                .font(.caption2.monospacedDigit())
                                .foregroundStyle(.secondary)
                        }
                    }
                }
            }
            .padding(.vertical, 4)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .listRowBackground(
            isHighlighted ? LooperTheme.accent.opacity(0.08) : nil
        )
    }
}

struct TaskDetailSheet: View {
    let initialTask: TaskSummary
    @Bindable var store: LooperStore
    @Environment(\.dismiss) private var dismiss
    @State private var displayedTask: TaskSummary
    @State private var isLoadingDetail = false
    @State private var detailError: String?
    @State private var copiedResult = false

    init(task: TaskSummary, store: LooperStore) {
        self.initialTask = task
        self.store = store
        _displayedTask = State(initialValue: task)
    }

    private var task: TaskSummary { displayedTask }

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 18) {
                    if let detailError {
                        HStack(spacing: 8) {
                            Image(systemName: "exclamationmark.triangle.fill")
                                .foregroundStyle(LooperTheme.danger)
                            Text(detailError)
                                .font(.footnote)
                                .foregroundStyle(LooperTheme.danger)
                            Spacer()
                            Button(store.tx("重试", "Retry")) {
                                Task { await loadFullDetail() }
                            }
                            .font(.caption.weight(.semibold))
                            .buttonStyle(.bordered)
                            .controlSize(.mini)
                        }
                        .padding(12)
                        .background(LooperTheme.danger.opacity(0.1), in: RoundedRectangle(cornerRadius: 12))
                    }

                    VStack(alignment: .leading, spacing: 8) {
                        HStack {
                            let rawStatus = task.hasCostHold ? "cost_hold" : task.status
                            StatusPill(
                                store.localizedStatusLabel(rawStatus),
                                color: LooperTheme.statusColor(for: rawStatus)
                            )
                            if let project = task.projectName, !project.isEmpty {
                                Label(project, systemImage: "folder")
                                    .font(.caption)
                                    .foregroundStyle(.secondary)
                            }
                            Spacer()
                            if isLoadingDetail {
                                ProgressView()
                                    .controlSize(.small)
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
            .navigationTitle(store.tx("任务详情", "Task Detail"))
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button(store.tx("完成", "Done")) { dismiss() }
                }
            }
            .task(id: initialTask.taskId) {
                await loadFullDetail()
            }
        }
    }

    private func loadFullDetail() async {
        isLoadingDetail = true
        detailError = nil
        defer { isLoadingDetail = false }
        do {
            let full = try await store.fetchTaskDetail(taskId: initialTask.taskId)
            displayedTask = full
        } catch {
            detailError = error.localizedDescription
        }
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
        case "completed", "accepted", "done":
            return "checkmark.circle.fill"
        case "running", "in_progress":
            return "arrow.triangle.2.circlepath.circle.fill"
        case "failed", "error":
            return "xmark.circle.fill"
        default:
            return "circle"
        }
    }
}
