import LooperKit
import SwiftUI
#if canImport(UIKit)
import UIKit
#endif

/// Primary Tab 2: Live Multi-Agent Workbench with Fleet Pulse summary strip,
/// expandable Bot Session -> Worker recursive tree, Bot filter chips,
/// By-Status / By-Project / By-Bot grouping, and swipe-to-archive.
struct WorkbenchView: View {
    @Bindable var store: LooperStore
    @State private var selectedTask: TaskSummary?
    @State private var selectedWorkItem: WorkItem?
    @State private var selectedSpecialist: WorkerSpecialist?
    @State private var selectedFleetWorker: LiveWorkerSummary?
    @State private var isSpecialistsExpanded = false
    @State private var collapsedPulseSessionIds: Set<String> = []

    private struct ProjectTaskGroup: Identifiable {
        let name: String
        let tasks: [TaskSummary]
        let activeCount: Int
        var id: String { name }
    }

    private struct BotTaskGroup: Identifiable {
        let botId: String
        let botName: String
        let tasks: [TaskSummary]
        let activeCount: Int
        var id: String { botId }
    }

    private struct PulseTreeGroup: Identifiable {
        let id: String
        let title: String
        let icon: String
        let nodes: [FleetSessionTreeNode]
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

    private var filteredWorkItems: [WorkItem] {
        guard store.workItemsSupported else { return [] }
        let items = store.activeWorkItems
        guard let empId = store.selectedWorkbenchManagerFilter else {
            return items
        }
        return items.filter { $0.managerId == empId }
    }

    private var filteredTasks: [TaskSummary] {
        guard let empId = store.selectedWorkbenchManagerFilter else {
            return store.workbenchTasks
        }
        return store.workbenchTasks.filter { ($0.managerId ?? "manager") == empId }
    }

    private var filteredTaskBoardItems: [TaskBoardItem] {
        guard let empId = store.selectedWorkbenchManagerFilter else {
            return store.taskBoardItems
        }
        return store.taskBoardItems.filter { ($0.managerId ?? $0.botTag ?? "manager") == empId }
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
        if let match = store.activeBots.first(where: { $0.id == empId }) {
            return match.name
        }
        if let match = store.managers.first(where: { $0.id == empId }) {
            return store.displayName(for: match)
        }
        return empId == "manager" ? store.tx("秘书", "Secretary") : empId
    }

    private var botTaskGroups: [BotTaskGroup] {
        var grouped: [String: [TaskSummary]] = [:]
        for task in filteredTasks {
            let botId = (task.managerId?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty == false)
                ? task.managerId!
                : "manager"
            grouped[botId, default: []].append(task)
        }
        return grouped.map { botId, items in
            let activeCount = items.filter {
                $0.group == "needs_you" || $0.group == "in_progress" || $0.hasCostHold
            }.count
            let name: String
            if let matched = store.managers.first(where: { $0.id == botId }) {
                name = store.displayName(for: matched)
            } else if botId == "manager" {
                name = store.tx("秘书", "Secretary")
            } else if let explicit = items.compactMap(\.managerName).first(where: { !$0.isEmpty }) {
                name = explicit
            } else {
                name = botId
            }
            return BotTaskGroup(botId: botId, botName: name, tasks: items, activeCount: activeCount)
        }
        .sorted { lhs, rhs in
            if lhs.activeCount != rhs.activeCount { return lhs.activeCount > rhs.activeCount }
            return lhs.botName.localizedStandardCompare(rhs.botName) == .orderedAscending
        }
    }

    private var fleetPulseSessionTrees: [FleetSessionTreeNode] {
        guard store.fleetPulseSupported, let pulse = store.fleetPulse else { return [] }
        return pulse.sessionTrees(botIdFilter: store.selectedWorkbenchManagerFilter)
    }

    private var groupedFleetPulseTrees: [PulseTreeGroup] {
        let trees = fleetPulseSessionTrees
        guard !trees.isEmpty else { return [] }
        switch store.workbenchGroupingMode {
        case .status:
            let needsYou = trees.filter { $0.session.needsYou }
            let working = trees.filter { !$0.session.needsYou && ($0.session.isWorking || $0.totalNestedWorkers > 0) }
            let idle = trees.filter { !$0.session.needsYou && !$0.session.isWorking && $0.totalNestedWorkers == 0 }
            var groups: [PulseTreeGroup] = []
            if !needsYou.isEmpty {
                groups.append(PulseTreeGroup(
                    id: "pulse-needs-you",
                    title: store.tx("待你处理 · 会话", "Needs You · Sessions"),
                    icon: "exclamationmark.circle.fill",
                    nodes: needsYou
                ))
            }
            if !working.isEmpty {
                groups.append(PulseTreeGroup(
                    id: "pulse-working",
                    title: store.tx("实时执行 · Bot 会话与 Worker", "Live · Bot Sessions & Workers"),
                    icon: "waveform.path.ecg",
                    nodes: working
                ))
            }
            if !idle.isEmpty {
                groups.append(PulseTreeGroup(
                    id: "pulse-idle",
                    title: store.tx("待命会话", "Idle Sessions"),
                    icon: "moon.zzz.fill",
                    nodes: idle
                ))
            }
            return groups

        case .project:
            let unassigned = store.tx("未归属项目", "Unassigned")
            var byProject: [String: [FleetSessionTreeNode]] = [:]
            for node in trees {
                let raw = node.session.projectName?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                let key = raw.isEmpty ? unassigned : raw
                byProject[key, default: []].append(node)
            }
            return byProject.keys.sorted { $0.localizedStandardCompare($1) == .orderedAscending }.map { name in
                PulseTreeGroup(
                    id: "pulse-proj-\(name)",
                    title: name,
                    icon: "folder.fill",
                    nodes: byProject[name] ?? []
                )
            }

        case .bot:
            var byBot: [String: [FleetSessionTreeNode]] = [:]
            for node in trees {
                byBot[node.session.botId, default: []].append(node)
            }
            return byBot.map { botId, nodes in
                let display = resolvedBotDisplayName(botId: botId, fallbackName: nodes.first?.session.botName)
                return PulseTreeGroup(
                    id: "pulse-bot-\(botId)",
                    title: display,
                    icon: botId == "manager" ? "sparkles" : "cpu.fill",
                    nodes: nodes
                )
            }
            .sorted { lhs, rhs in
                let lhsWorkers = lhs.nodes.reduce(0) { $0 + $1.totalNestedWorkers }
                let rhsWorkers = rhs.nodes.reduce(0) { $0 + $1.totalNestedWorkers }
                if lhsWorkers != rhsWorkers { return lhsWorkers > rhsWorkers }
                return lhs.title.localizedStandardCompare(rhs.title) == .orderedAscending
            }
        }
    }

    private func resolvedBotDisplayName(botId: String, fallbackName: String?) -> String {
        if let matched = store.managers.first(where: { $0.id == botId }) {
            return store.displayName(for: matched)
        }
        if botId == "manager" {
            return store.tx("秘书", "Secretary")
        }
        let cleaned = fallbackName?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        return cleaned.isEmpty ? botId : cleaned
    }

    private var isConnectedOrLoaded: Bool {
        if store.activeServer == nil { return false }
        if !store.workbenchTasks.isEmpty || !store.taskBoardItems.isEmpty || !store.activeBots.isEmpty || store.fleetPulse != nil || !store.activeWorkItems.isEmpty {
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
            .sheet(item: $selectedWorkItem) { item in
                WorkItemDetailSheet(initialItem: item, store: store)
            }
            .sheet(item: $selectedSpecialist) { specialist in
                SpecialistDirectChatSheet(initialSpecialist: specialist, store: store)
            }
            .sheet(item: $selectedFleetWorker) { worker in
                LiveWorkerDetailSheet(
                    initialWorker: worker,
                    isReadOnly: store.activeServer?.scope.allowsWrites == false,
                    store: store,
                    onMutated: {
                        Task { await store.refreshFleetPulse() }
                    }
                )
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
            if store.fleetPulseSupported, let pulse = store.fleetPulse {
                fleetPulseSummaryStrip(pulse.summary)
            }

            if !store.activeBots.isEmpty {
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

                        ForEach(store.activeBots) { bot in
                            let pulseWorkers = store.fleetPulse?.activeWorkers.filter {
                                $0.managerId == bot.id && $0.isActive
                            }.count ?? 0
                            let badgeCount = max(pulseWorkers, store.activeTaskCount(forManagerId: bot.id))
                            employeeFilterChip(
                                title: bot.name,
                                isSelected: store.selectedWorkbenchManagerFilter == bot.id,
                                isBusy: bot.state?.busy == true || pulseWorkers > 0,
                                activeCount: badgeCount
                            ) {
                                LooperHaptics.impactLight()
                                if store.selectedWorkbenchManagerFilter == bot.id {
                                    store.selectedWorkbenchManagerFilter = nil
                                } else {
                                    store.selectedWorkbenchManagerFilter = bot.id
                                }
                            }
                        }
                    }
                    .padding(.horizontal, 16)
                }

                if let empId = store.selectedWorkbenchManagerFilter, let empName = selectedEmployeeName {
                    HStack(spacing: 8) {
                        Text(store.tx("当前筛选 Bot：\(empName)", "Filtered Bot: \(empName)"))
                            .font(.caption.weight(.medium))
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
                        Spacer(minLength: 4)
                        Button {
                            LooperHaptics.impactLight()
                            Task { await store.openBackOfficeEmployeeChat(empId) }
                        } label: {
                            Label(store.tx("打开会话", "Open Chat"), systemImage: "bubble.left.fill")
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
                Text(store.tx("按 Bot", "By Bot")).tag(WorkbenchGroupingMode.bot)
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
        if filteredTasks.isEmpty && filteredTaskBoardItems.isEmpty && fleetPulseSessionTrees.isEmpty && filteredWorkItems.isEmpty {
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
                                store.tx("Bot「\(empName)」暂无活跃会话或任务", "No Sessions or Tasks for \(empName)"),
                                systemImage: "tray"
                            )
                        } description: {
                            Text(
                                store.tx(
                                    "当前筛选条件下没有活跃会话或未归档任务，可清除筛选或直接打开会话。",
                                    "No active sessions or unarchived tasks match this Bot filter."
                                )
                            )
                        } actions: {
                            Button(store.tx("显示全部", "Show All")) {
                                store.selectedWorkbenchManagerFilter = nil
                            }
                            .buttonStyle(.borderedProminent)
                        }
                        .padding(.top, 48)
                    } else {
                        ContentUnavailableView(
                            store.tx("暂无活跃会话与任务", "No Active Sessions or Tasks"),
                            systemImage: "checkmark.circle",
                            description: Text(
                                store.tx(
                                    "由秘书、Bot、Worker 或定时计划启动的会话与任务会实时出现在这里。",
                                    "Sessions and tasks started by the Secretary, Bots, Workers, or schedules will appear here in real time."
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

                if !filteredWorkItems.isEmpty {
                    Section {
                        ForEach(filteredWorkItems) { item in
                            Button {
                                LooperHaptics.impactLight()
                                selectedWorkItem = item
                            } label: {
                                WorkItemCompactRow(item: item, store: store)
                            }
                            .buttonStyle(.plain)
                        }
                    } header: {
                        HStack(spacing: 6) {
                            Image(systemName: "checklist")
                                .font(.caption2)
                                .foregroundStyle(LooperTheme.accent)
                            Text(store.tx("工作项 · Work Items", "Work Items"))
                            Spacer()
                            let needsYouCount = filteredWorkItems.filter { $0.parsedStatus == .needsYou }.count
                            Text(
                                needsYouCount > 0
                                    ? store.tx("\(needsYouCount) 待决 · 共 \(filteredWorkItems.count)", "\(needsYouCount) needs you · \(filteredWorkItems.count)")
                                    : "\(filteredWorkItems.count)"
                            )
                            .font(.caption2.monospacedDigit().weight(.semibold))
                            .foregroundStyle(needsYouCount > 0 ? LooperTheme.warning : .secondary)
                        }
                    }
                }

                // Live Fleet Pulse Recursive Bot Session -> Worker Tree
                ForEach(groupedFleetPulseTrees) { group in
                    Section {
                        ForEach(group.nodes) { node in
                            fleetPulseSessionTreeRow(node)
                        }
                    } header: {
                        HStack(spacing: 6) {
                            Image(systemName: group.icon)
                                .font(.caption2)
                                .foregroundStyle(LooperTheme.accent)
                            Text(group.title)
                            Spacer()
                            let workerTotal = group.nodes.reduce(0) { $0 + $1.totalNestedWorkers }
                            Text(
                                workerTotal > 0
                                    ? store.tx("\(group.nodes.count) 会话 · \(workerTotal) Worker", "\(group.nodes.count) sess · \(workerTotal) W")
                                    : "\(group.nodes.count)"
                            )
                            .font(.caption2.monospacedDigit().weight(.semibold))
                            .foregroundStyle(workerTotal > 0 ? LooperTheme.info : .secondary)
                        }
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

                AutomationsAndGatesSection(store: store)

                BotCollabSummarySection(
                    store: store,
                    onOpenWorkItem: { item in
                        selectedWorkItem = item
                    }
                )

                if !filteredTaskBoardItems.isEmpty && store.workbenchGroupingMode == .status {
                    TaskBoardSectionView(
                        store: store,
                        items: filteredTaskBoardItems,
                        onSelectTask: { boardItem in
                            guard boardItem.hasTask else {
                                if let workItemId = boardItem.workItemId?.trimmingCharacters(in: .whitespacesAndNewlines),
                                   !workItemId.isEmpty {
                                    if let existing = store.activeWorkItems.first(where: { $0.itemId == workItemId })
                                        ?? store.workItems.first(where: { $0.itemId == workItemId }) {
                                        selectedWorkItem = existing
                                    } else {
                                        Task {
                                            if let detail = try? await store.getWorkItemDetail(itemId: workItemId, includeEvents: false, includeLinks: false),
                                               let fetched = detail.item {
                                                selectedWorkItem = fetched
                                            }
                                        }
                                    }
                                }
                                return
                            }
                            if let existing = store.workbenchTasks.first(where: { $0.taskId == boardItem.taskId }) {
                                selectedTask = existing
                            } else {
                                selectedTask = boardItem.toTaskSummary()
                            }
                        },
                        onOpenWorkItem: { workItemId in
                            if let existing = store.activeWorkItems.first(where: { $0.itemId == workItemId })
                                ?? store.workItems.first(where: { $0.itemId == workItemId }) {
                                selectedWorkItem = existing
                            } else {
                                Task {
                                    if let detail = try? await store.getWorkItemDetail(itemId: workItemId, includeEvents: false, includeLinks: false),
                                       let fetched = detail.item {
                                        selectedWorkItem = fetched
                                    }
                                }
                            }
                        }
                    )
                } else if !filteredTasks.isEmpty {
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

                    case .bot:
                        ForEach(botTaskGroups) { group in
                            Section {
                                ForEach(group.tasks) { task in
                                    taskRow(for: task)
                                }
                            } header: {
                                HStack(spacing: 6) {
                                    Image(systemName: group.botId == "manager" ? "sparkles" : "cpu.fill")
                                        .font(.caption2)
                                        .foregroundStyle(group.botId == "manager" ? LooperTheme.accent : Color.indigo)
                                    Text(group.botName)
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
            }
            .listStyle(.insetGrouped)
            .refreshable {
                await store.refreshBootstrap()
                await store.refreshWorkbenchData()
                await store.refreshSpecialists()
            }
        }
    }

    // MARK: - Live Fleet Pulse Summary Strip & Recursive Session -> Worker Tree

    private func fleetPulseSummaryStrip(_ summary: FleetPulseSummary) -> some View {
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 8) {
                pulseMetricPill(
                    icon: "bolt.horizontal.circle.fill",
                    value: summary.workingSessions,
                    label: store.tx("运行会话", "Working"),
                    tint: summary.workingSessions > 0 ? LooperTheme.info : .secondary
                )
                pulseMetricPill(
                    icon: "cpu.fill",
                    value: summary.activeWorkers,
                    label: store.tx("活跃 Worker", "Workers"),
                    tint: summary.activeWorkers > 0 ? LooperTheme.accent : .secondary
                )
                pulseMetricPill(
                    icon: "hand.raised.fill",
                    value: summary.needsYouSessions,
                    label: store.tx("待你处理", "Needs You"),
                    tint: summary.needsYouSessions > 0 ? LooperTheme.warning : .secondary
                )
                pulseMetricPill(
                    icon: "checkmark.shield.fill",
                    value: summary.waitingGates,
                    label: store.tx("门禁等待", "Gates"),
                    tint: summary.waitingGates > 0 ? LooperTheme.danger : .secondary
                )
            }
            .padding(.horizontal, 16)
        }
    }

    private func pulseMetricPill(icon: String, value: Int, label: String, tint: Color) -> some View {
        HStack(spacing: 6) {
            Image(systemName: icon)
                .font(.caption2)
                .foregroundStyle(tint)
            Text("\(value)")
                .font(.caption.monospacedDigit().weight(.bold))
                .foregroundStyle(.primary)
            Text(label)
                .font(.caption2.weight(.medium))
                .foregroundStyle(.secondary)
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 6)
        .background(LooperTheme.cardBackground, in: Capsule())
        .overlay(
            Capsule()
                .stroke(value > 0 ? tint.opacity(0.35) : LooperTheme.separator.opacity(0.3), lineWidth: 0.7)
        )
    }

    @ViewBuilder
    private func fleetPulseSessionTreeRow(_ node: FleetSessionTreeNode) -> some View {
        let session = node.session
        let workers = node.flattenedWorkers
        let isExpanded = !collapsedPulseSessionIds.contains(session.id)
        let botLabel = resolvedBotDisplayName(botId: session.botId, fallbackName: session.botName)

        VStack(alignment: .leading, spacing: 8) {
            // Bot Session header
            HStack(alignment: .top, spacing: 8) {
                if !workers.isEmpty {
                    Button {
                        LooperHaptics.impactLight()
                        withAnimation(.easeInOut(duration: 0.18)) {
                            if isExpanded {
                                collapsedPulseSessionIds.insert(session.id)
                            } else {
                                collapsedPulseSessionIds.remove(session.id)
                            }
                        }
                    } label: {
                        Image(systemName: isExpanded ? "chevron.down" : "chevron.right")
                            .font(.caption2.weight(.bold))
                            .foregroundStyle(.secondary)
                            .frame(minWidth: 32, minHeight: 32)
                            .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel(isExpanded ? store.tx("收起 Worker", "Collapse Workers") : store.tx("展开 Worker", "Expand Workers"))
                } else {
                    Image(systemName: session.botId == "manager" ? "sparkles" : "cpu.fill")
                        .font(.caption)
                        .foregroundStyle(session.botId == "manager" ? LooperTheme.accent : Color.indigo)
                        .frame(width: 18, height: 22)
                }

                VStack(alignment: .leading, spacing: 4) {
                    HStack(spacing: 6) {
                        Text(session.title)
                            .font(.subheadline.weight(.semibold))
                            .foregroundStyle(.primary)
                            .lineLimit(1)
                        Spacer(minLength: 4)
                        StatusPill(
                            store.localizedStatusLabel(session.runtimeState),
                            color: LooperTheme.statusColor(for: session.runtimeState)
                        )
                    }

                    HStack(spacing: 6) {
                        if store.workbenchGroupingMode != .bot {
                            Label(botLabel, systemImage: session.botId == "manager" ? "sparkles" : "cpu")
                                .font(.caption2.weight(.semibold))
                                .foregroundStyle(session.botId == "manager" ? LooperTheme.accent : Color.indigo)
                                .lineLimit(1)
                        }

                        if store.workbenchGroupingMode != .project,
                           let project = session.projectName?.trimmingCharacters(in: .whitespacesAndNewlines),
                           !project.isEmpty {
                            Label(project, systemImage: "folder")
                                .font(.caption2)
                                .foregroundStyle(.secondary)
                                .lineLimit(1)
                        }

                        if session.activeWorkerCount > 0 || !workers.isEmpty {
                            let count = max(session.activeWorkerCount, workers.count)
                            Text("\(count) W")
                                .font(.caption2.monospacedDigit().weight(.semibold))
                                .foregroundStyle(LooperTheme.accent)
                                .padding(.horizontal, 5)
                                .padding(.vertical, 1)
                                .background(LooperTheme.accent.opacity(0.12), in: Capsule())
                        }

                        Spacer(minLength: 4)

                        Button {
                            LooperHaptics.impactLight()
                            Task { await store.openBotSession(session) }
                        } label: {
                            Label(store.tx("会话", "Chat"), systemImage: "bubble.left.fill")
                                .font(.caption2.weight(.semibold))
                        }
                        .buttonStyle(.bordered)
                        .controlSize(.mini)
                    }
                }
            }

            // Recursive Worker Seats (depth 1...4)
            if isExpanded && !workers.isEmpty {
                VStack(alignment: .leading, spacing: 6) {
                    ForEach(workers, id: \.worker.dispatchId) { entry in
                        fleetPulseWorkerRow(entry.worker, depth: entry.depth)
                    }
                }
            }
        }
        .padding(.vertical, 4)
    }

    private func fleetPulseWorkerRow(_ worker: FleetPulseWorkerItem, depth: Int) -> some View {
        let indent = CGFloat(max(0, min(depth - 1, 3))) * 14.0
        let liveActivity = resolvedWorkerLiveActivity(for: worker)

        return Button {
            LooperHaptics.impactLight()
            selectedFleetWorker = worker.toLiveWorkerSummary()
        } label: {
            HStack(alignment: .top, spacing: 8) {
                RoundedRectangle(cornerRadius: 1.5)
                    .fill(worker.isReviewer ? Color.indigo.opacity(0.5) : LooperTheme.accent.opacity(0.45))
                    .frame(width: 2.5)
                    .padding(.vertical, 2)

                VStack(alignment: .leading, spacing: 4) {
                    HStack(spacing: 6) {
                        Text(worker.displaySeatName)
                            .font(.caption.monospaced().weight(.semibold))
                            .foregroundStyle(.primary)
                            .lineLimit(1)

                        Text(worker.isReviewer ? store.tx("审阅", "Reviewer") : "Worker")
                            .font(.system(size: 9, weight: .semibold))
                            .foregroundStyle(worker.isReviewer ? Color.indigo : .secondary)
                            .padding(.horizontal, 5)
                            .padding(.vertical, 1.5)
                            .background(
                                (worker.isReviewer ? Color.indigo : Color.secondary).opacity(0.12),
                                in: Capsule()
                            )

                        Spacer(minLength: 4)

                        StatusPill(
                            localizedPulseWorkerState(worker),
                            color: colorForPulseWorkerState(worker)
                        )
                    }

                    if let activity = liveActivity {
                        HStack(spacing: 5) {
                            Image(systemName: iconForActivityKind(activity.kind))
                                .font(.caption2)
                                .foregroundStyle(colorForActivityKind(activity.kind))
                            Text(activity.text)
                                .font(.caption2.monospaced())
                                .foregroundStyle(colorForActivityKind(activity.kind))
                                .lineLimit(1)
                        }
                        .padding(.horizontal, 7)
                        .padding(.vertical, 3)
                        .background(colorForActivityKind(activity.kind).opacity(0.1), in: Capsule())
                    } else if !worker.title.isEmpty && worker.title != worker.seatKey {
                        Text(worker.title)
                            .font(.caption2)
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
                    }
                }

                Image(systemName: "chevron.right")
                    .font(.caption2)
                    .foregroundStyle(.tertiary)
                    .padding(.top, 4)
            }
            .padding(.horizontal, 8)
            .padding(.vertical, 7)
            .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
            .padding(.leading, 14 + indent)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
    }

    private func resolvedWorkerLiveActivity(for worker: FleetPulseWorkerItem) -> (text: String, kind: String)? {
        if let buffer = store.liveWorkerBuffers[worker.dispatchId] {
            if let runningTool = buffer.activeTools.last(where: { $0.isRunning }) {
                return (runningTool.label, "tool")
            }
            let thinking = buffer.thinkingText.trimmingCharacters(in: .whitespacesAndNewlines)
            if !thinking.isEmpty && !buffer.isDone && buffer.assistantText.isEmpty {
                let tail = thinking.split(separator: "\n").last.map(String.init) ?? thinking
                return (tail, "thinking")
            }
            let assistant = buffer.assistantText.trimmingCharacters(in: .whitespacesAndNewlines)
            if !assistant.isEmpty && !buffer.isDone {
                let tail = assistant.split(separator: "\n").last.map(String.init) ?? assistant
                return (tail, "assistant")
            }
        }
        if let raw = worker.currentActivity?.trimmingCharacters(in: .whitespacesAndNewlines),
           !raw.isEmpty {
            return (raw, worker.currentActivityKind ?? "assistant")
        }
        return nil
    }

    private func iconForActivityKind(_ kind: String) -> String {
        switch kind.lowercased() {
        case "tool": return "wrench.and.screwdriver.fill"
        case "thinking": return "sparkles"
        case "room": return "bubble.left.and.bubble.right.fill"
        default: return "text.bubble.fill"
        }
    }

    private func colorForActivityKind(_ kind: String) -> Color {
        switch kind.lowercased() {
        case "tool": return LooperTheme.info
        case "thinking": return Color.indigo
        case "room": return LooperTheme.warning
        default: return LooperTheme.accent
        }
    }

    private func localizedPulseWorkerState(_ worker: FleetPulseWorkerItem) -> String {
        switch worker.state.lowercased() {
        case "starting": return store.tx("启动中", "Starting")
        case "working": return worker.isReviewer ? store.tx("审阅中", "Reviewing") : store.tx("执行中", "Working")
        case "idle": return store.tx("待命", "Idle")
        case "stopping": return store.tx("停止中", "Stopping")
        case "failed": return store.tx("失败", "Failed")
        case "released": return store.tx("已释放", "Released")
        default: return worker.state
        }
    }

    private func colorForPulseWorkerState(_ worker: FleetPulseWorkerItem) -> Color {
        switch worker.state.lowercased() {
        case "starting": return LooperTheme.info
        case "working": return worker.isReviewer ? Color.indigo : LooperTheme.info
        case "idle": return LooperTheme.success
        case "stopping": return LooperTheme.warning
        case "failed": return LooperTheme.danger
        default: return .secondary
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
                .frame(maxWidth: .infinity, alignment: .leading)
            Button(store.tx("重试", "Retry")) {
                Task {
                    await store.refreshBootstrap()
                    await store.refreshWorkbenchData()
                }
            }
            .font(.caption.weight(.semibold))
            .buttonStyle(.bordered)
            .controlSize(.mini)
            Button {
                store.lastErrorMessage = nil
            } label: {
                Image(systemName: "xmark.circle.fill")
                    .foregroundStyle(.secondary)
            }
            .buttonStyle(.plain)
            .accessibilityLabel(store.tx("关闭错误提示", "Dismiss error"))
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
