import Foundation

// MARK: - Live Multi-Agent Fleet Pulse (`POST /api/v1/fleet/pulse`)

/// Top-level counters returned by `POST /api/v1/fleet/pulse`.
public struct FleetPulseSummary: Codable, Sendable, Equatable {
    public let workingSessions: Int
    public let activeWorkers: Int
    public let needsYouSessions: Int
    public let waitingGates: Int

    enum CodingKeys: String, CodingKey {
        case workingSessions = "working_sessions"
        case activeWorkers = "active_workers"
        case needsYouSessions = "needs_you_sessions"
        case waitingGates = "waiting_gates"
    }

    public init(
        workingSessions: Int = 0,
        activeWorkers: Int = 0,
        needsYouSessions: Int = 0,
        waitingGates: Int = 0
    ) {
        self.workingSessions = workingSessions
        self.activeWorkers = activeWorkers
        self.needsYouSessions = needsYouSessions
        self.waitingGates = waitingGates
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.workingSessions = try container.decodeIfPresent(Int.self, forKey: .workingSessions) ?? 0
        self.activeWorkers = try container.decodeIfPresent(Int.self, forKey: .activeWorkers) ?? 0
        self.needsYouSessions = try container.decodeIfPresent(Int.self, forKey: .needsYouSessions) ?? 0
        self.waitingGates = try container.decodeIfPresent(Int.self, forKey: .waitingGates) ?? 0
    }
}

/// Active Bot Session row returned by `POST /api/v1/fleet/pulse` and `POST /api/v1/sessions/list`.
public struct FleetPulseSessionItem: Identifiable, Codable, Sendable, Equatable {
    public var id: String { "\(botId):\(sessionKey)" }

    public let botId: String
    public let botName: String
    public let sessionKey: String
    public let chatSessionId: String
    public let kind: String
    public let title: String
    public let projectId: String?
    public let projectName: String?
    public let runtimeState: String
    public let status: String
    public let legacyTaskId: String?
    public let taskStatus: String?
    public let primaryWorkDir: String?
    public let worktreePath: String?
    public let waitingGates: Int
    public let activeWorkerCount: Int
    public let totalWorkerCount: Int
    public let lastActiveAt: String?

    enum CodingKeys: String, CodingKey {
        case botId = "bot_id"
        case botName = "bot_name"
        case sessionKey = "session_key"
        case chatSessionId = "chat_session_id"
        case kind
        case title
        case projectId = "project_id"
        case projectName = "project_name"
        case runtimeState = "runtime_state"
        case status
        case legacyTaskId = "legacy_task_id"
        case taskStatus = "task_status"
        case primaryWorkDir = "primary_work_dir"
        case worktreePath = "worktree_path"
        case waitingGates = "waiting_gates"
        case activeWorkerCount = "active_worker_count"
        case totalWorkerCount = "total_worker_count"
        case lastActiveAt = "last_active_at"
    }

    /// Best chat thread identifier for opening this Session in `ManagerChatView`.
    public var effectiveChatSessionId: String {
        let trimmed = chatSessionId.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmed.isEmpty {
            return trimmed
        }
        if sessionKey.hasPrefix("operator:web:") {
            return String(sessionKey.dropFirst("operator:web:".count))
        }
        if sessionKey.hasPrefix("workspace:web:") {
            return String(sessionKey.dropFirst("workspace:web:".count))
        }
        return sessionKey
    }

    public var isWorking: Bool {
        runtimeState.lowercased() == "working" || status.lowercased() == "working"
    }

    public var needsYou: Bool {
        runtimeState.lowercased() == "needs_you" || status.lowercased() == "needs_you" || waitingGates > 0
    }

    public var isArchived: Bool {
        status.lowercased() == "archived"
    }

    public init(
        botId: String,
        botName: String? = nil,
        sessionKey: String,
        chatSessionId: String = "",
        kind: String = "workspace",
        title: String = "",
        projectId: String? = nil,
        projectName: String? = nil,
        runtimeState: String = "idle",
        status: String? = nil,
        legacyTaskId: String? = nil,
        taskStatus: String? = nil,
        primaryWorkDir: String? = nil,
        worktreePath: String? = nil,
        waitingGates: Int = 0,
        activeWorkerCount: Int = 0,
        totalWorkerCount: Int = 0,
        lastActiveAt: String? = nil
    ) {
        self.botId = botId
        self.botName = (botName?.isEmpty == false) ? botName! : botId
        self.sessionKey = sessionKey
        self.chatSessionId = chatSessionId
        self.kind = kind
        self.title = title.isEmpty ? sessionKey : title
        self.projectId = projectId
        self.projectName = projectName
        self.runtimeState = runtimeState
        self.status = status ?? runtimeState
        self.legacyTaskId = legacyTaskId
        self.taskStatus = taskStatus
        self.primaryWorkDir = primaryWorkDir
        self.worktreePath = worktreePath
        self.waitingGates = waitingGates
        self.activeWorkerCount = activeWorkerCount
        self.totalWorkerCount = totalWorkerCount
        self.lastActiveAt = lastActiveAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        let botId = try container.decodeIfPresent(String.self, forKey: .botId) ?? "manager"
        let sessionKey = try container.decodeIfPresent(String.self, forKey: .sessionKey) ?? "main"
        self.botId = botId
        let decodedBotName = try container.decodeIfPresent(String.self, forKey: .botName) ?? ""
        self.botName = decodedBotName.isEmpty ? botId : decodedBotName
        self.sessionKey = sessionKey
        self.chatSessionId = try container.decodeIfPresent(String.self, forKey: .chatSessionId) ?? ""
        self.kind = try container.decodeIfPresent(String.self, forKey: .kind) ?? "workspace"
        let decodedTitle = try container.decodeIfPresent(String.self, forKey: .title) ?? ""
        self.title = decodedTitle.isEmpty ? sessionKey : decodedTitle
        self.projectId = try container.decodeIfPresent(String.self, forKey: .projectId)
        self.projectName = try container.decodeIfPresent(String.self, forKey: .projectName)
        let runtimeState = try container.decodeIfPresent(String.self, forKey: .runtimeState) ?? "idle"
        self.runtimeState = runtimeState
        self.status = try container.decodeIfPresent(String.self, forKey: .status) ?? runtimeState
        self.legacyTaskId = try container.decodeIfPresent(String.self, forKey: .legacyTaskId)
        self.taskStatus = try container.decodeIfPresent(String.self, forKey: .taskStatus)
        self.primaryWorkDir = try container.decodeIfPresent(String.self, forKey: .primaryWorkDir)
        self.worktreePath = try container.decodeIfPresent(String.self, forKey: .worktreePath)
        self.waitingGates = try container.decodeIfPresent(Int.self, forKey: .waitingGates) ?? 0
        self.activeWorkerCount = try container.decodeIfPresent(Int.self, forKey: .activeWorkerCount) ?? 0
        self.totalWorkerCount = try container.decodeIfPresent(Int.self, forKey: .totalWorkerCount) ?? 0
        self.lastActiveAt = try container.decodeIfPresent(String.self, forKey: .lastActiveAt)
    }
}

/// Live Worker seat row returned by `POST /api/v1/fleet/pulse`.
public struct FleetPulseWorkerItem: Identifiable, Codable, Sendable, Equatable {
    public var id: String { dispatchId }

    public let dispatchId: String
    public let taskId: String?
    public let managerId: String
    public let botName: String
    public let coordinatorSessionKey: String?
    public let chatSessionId: String?
    public let seatKey: String
    public let roleKind: String
    public let roleKey: String
    public let title: String
    public let state: String
    public let workDir: String
    public let worktreeMode: String
    public let projectId: String?
    public let parentDispatchId: String?
    public let treeDepth: Int
    public let currentActivity: String?
    public let currentActivityKind: String?
    public let currentActivityStartedAt: String?
    public let updatedAt: String?

    enum CodingKeys: String, CodingKey {
        case dispatchId = "dispatch_id"
        case taskId = "task_id"
        case managerId = "manager_id"
        case botName = "bot_name"
        case coordinatorSessionKey = "coordinator_session_key"
        case chatSessionId = "chat_session_id"
        case seatKey = "seat_key"
        case roleKind = "role_kind"
        case roleKey = "role_key"
        case title
        case state
        case workDir = "work_dir"
        case worktreeMode = "worktree_mode"
        case projectId = "project_id"
        case parentDispatchId = "parent_dispatch_id"
        case treeDepth = "tree_depth"
        case currentActivity = "current_activity"
        case currentActivityKind = "current_activity_kind"
        case currentActivityStartedAt = "current_activity_started_at"
        case updatedAt = "updated_at"
    }

    public var displaySeatName: String {
        let trimmed = seatKey.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return "@\(dispatchId)" }
        return trimmed.hasPrefix("@") ? trimmed : "@\(trimmed)"
    }

    public var isReviewer: Bool {
        roleKind.lowercased() == "review"
    }

    public var isActive: Bool {
        switch state.lowercased() {
        case "starting", "working", "idle", "stopping":
            return true
        default:
            return false
        }
    }

    /// Converts this Fleet Pulse Worker entry into a `LiveWorkerSummary` so tapping a Worker row
    /// opens `LiveWorkerDetailSheet` with streaming events and steer/interrupt/stop controls.
    public func toLiveWorkerSummary() -> LiveWorkerSummary {
        LiveWorkerSummary(
            dispatchId: dispatchId,
            taskId: taskId ?? "",
            managerId: managerId,
            seatKey: seatKey,
            roleKind: roleKind,
            roleKey: roleKey,
            title: title,
            state: state,
            worktreeMode: worktreeMode,
            workDir: workDir,
            lastSummary: currentActivity,
            updatedAt: updatedAt ?? currentActivityStartedAt ?? ""
        )
    }

    /// Returns a patched copy after receiving a real-time SSE update without an HTTP round-trip.
    public func updating(
        state: String? = nil,
        currentActivity: String?? = nil,
        currentActivityKind: String?? = nil,
        currentActivityStartedAt: String?? = nil,
        updatedAt: String? = nil
    ) -> FleetPulseWorkerItem {
        FleetPulseWorkerItem(
            dispatchId: dispatchId,
            taskId: taskId,
            managerId: managerId,
            botName: botName,
            coordinatorSessionKey: coordinatorSessionKey,
            chatSessionId: chatSessionId,
            seatKey: seatKey,
            roleKind: roleKind,
            roleKey: roleKey,
            title: title,
            state: state ?? self.state,
            workDir: workDir,
            worktreeMode: worktreeMode,
            projectId: projectId,
            parentDispatchId: parentDispatchId,
            treeDepth: treeDepth,
            currentActivity: currentActivity ?? self.currentActivity,
            currentActivityKind: currentActivityKind ?? self.currentActivityKind,
            currentActivityStartedAt: currentActivityStartedAt ?? self.currentActivityStartedAt,
            updatedAt: updatedAt ?? self.updatedAt
        )
    }

    public init(
        dispatchId: String,
        taskId: String? = nil,
        managerId: String = "manager",
        botName: String? = nil,
        coordinatorSessionKey: String? = nil,
        chatSessionId: String? = nil,
        seatKey: String,
        roleKind: String = "work",
        roleKey: String = "worker",
        title: String = "",
        state: String = "working",
        workDir: String = "",
        worktreeMode: String = "shared",
        projectId: String? = nil,
        parentDispatchId: String? = nil,
        treeDepth: Int = 1,
        currentActivity: String? = nil,
        currentActivityKind: String? = nil,
        currentActivityStartedAt: String? = nil,
        updatedAt: String? = nil
    ) {
        self.dispatchId = dispatchId
        self.taskId = taskId
        self.managerId = managerId
        self.botName = (botName?.isEmpty == false) ? botName! : managerId
        self.coordinatorSessionKey = coordinatorSessionKey
        self.chatSessionId = chatSessionId
        self.seatKey = seatKey
        self.roleKind = roleKind
        self.roleKey = roleKey
        self.title = title.isEmpty ? seatKey : title
        self.state = state
        self.workDir = workDir
        self.worktreeMode = worktreeMode
        self.projectId = projectId
        self.parentDispatchId = parentDispatchId
        self.treeDepth = max(1, treeDepth)
        self.currentActivity = currentActivity
        self.currentActivityKind = currentActivityKind
        self.currentActivityStartedAt = currentActivityStartedAt
        self.updatedAt = updatedAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        let dispatchId = try container.decode(String.self, forKey: .dispatchId)
        self.dispatchId = dispatchId
        self.taskId = try container.decodeIfPresent(String.self, forKey: .taskId)
        let managerId = try container.decodeIfPresent(String.self, forKey: .managerId) ?? "manager"
        self.managerId = managerId
        let decodedBotName = try container.decodeIfPresent(String.self, forKey: .botName) ?? ""
        self.botName = decodedBotName.isEmpty ? managerId : decodedBotName
        self.coordinatorSessionKey = try container.decodeIfPresent(String.self, forKey: .coordinatorSessionKey)
        self.chatSessionId = try container.decodeIfPresent(String.self, forKey: .chatSessionId)
        let seatKey = try container.decodeIfPresent(String.self, forKey: .seatKey) ?? dispatchId
        self.seatKey = seatKey
        self.roleKind = try container.decodeIfPresent(String.self, forKey: .roleKind) ?? "work"
        self.roleKey = try container.decodeIfPresent(String.self, forKey: .roleKey) ?? "worker"
        let decodedTitle = try container.decodeIfPresent(String.self, forKey: .title) ?? ""
        self.title = decodedTitle.isEmpty ? seatKey : decodedTitle
        self.state = try container.decodeIfPresent(String.self, forKey: .state) ?? "idle"
        self.workDir = try container.decodeIfPresent(String.self, forKey: .workDir) ?? ""
        self.worktreeMode = try container.decodeIfPresent(String.self, forKey: .worktreeMode) ?? "shared"
        self.projectId = try container.decodeIfPresent(String.self, forKey: .projectId)
        self.parentDispatchId = try container.decodeIfPresent(String.self, forKey: .parentDispatchId)
        self.treeDepth = max(1, try container.decodeIfPresent(Int.self, forKey: .treeDepth) ?? 1)
        self.currentActivity = try container.decodeIfPresent(String.self, forKey: .currentActivity)
        self.currentActivityKind = try container.decodeIfPresent(String.self, forKey: .currentActivityKind)
        self.currentActivityStartedAt = try container.decodeIfPresent(String.self, forKey: .currentActivityStartedAt)
        self.updatedAt = try container.decodeIfPresent(String.self, forKey: .updatedAt)
    }
}

/// Recursive Worker node nested under a Bot Session (depth 1...4).
public struct FleetWorkerTreeNode: Identifiable, Sendable, Equatable {
    public var id: String { worker.dispatchId }

    public let worker: FleetPulseWorkerItem
    public let depth: Int
    public let children: [FleetWorkerTreeNode]

    public init(worker: FleetPulseWorkerItem, depth: Int = 1, children: [FleetWorkerTreeNode] = []) {
        self.worker = worker
        self.depth = max(1, depth)
        self.children = children
    }

    /// Flattens this node and its descendants in pre-order for clean List / VStack rendering.
    public func flattened() -> [(worker: FleetPulseWorkerItem, depth: Int)] {
        var result: [(FleetPulseWorkerItem, Int)] = [(worker, depth)]
        for child in children {
            result.append(contentsOf: child.flattened())
        }
        return result
    }
}

/// A Bot Session node together with its recursively nested Worker seats.
public struct FleetSessionTreeNode: Identifiable, Sendable, Equatable {
    public var id: String { session.id }

    public let session: FleetPulseSessionItem
    public let workerRoots: [FleetWorkerTreeNode]

    public var flattenedWorkers: [(worker: FleetPulseWorkerItem, depth: Int)] {
        workerRoots.flatMap { $0.flattened() }
    }

    public var totalNestedWorkers: Int {
        flattenedWorkers.count
    }

    public init(session: FleetPulseSessionItem, workerRoots: [FleetWorkerTreeNode] = []) {
        self.session = session
        self.workerRoots = workerRoots
    }
}

/// Real-time fleet pulse snapshot returned by `POST /api/v1/fleet/pulse`.
public struct FleetPulseSnapshot: Codable, Sendable, Equatable {
    public static let maxTreeDepth = 4

    public let serverTime: String
    public let summary: FleetPulseSummary
    public let activeSessions: [FleetPulseSessionItem]
    public let activeWorkers: [FleetPulseWorkerItem]

    enum CodingKeys: String, CodingKey {
        case serverTime = "server_time"
        case summary
        case activeSessions = "active_sessions"
        case activeWorkers = "active_workers"
    }

    public init(
        serverTime: String = "",
        summary: FleetPulseSummary = FleetPulseSummary(),
        activeSessions: [FleetPulseSessionItem] = [],
        activeWorkers: [FleetPulseWorkerItem] = []
    ) {
        self.serverTime = serverTime
        self.summary = summary
        self.activeSessions = activeSessions
        self.activeWorkers = activeWorkers
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.serverTime = try container.decodeIfPresent(String.self, forKey: .serverTime) ?? ""
        self.summary = try container.decodeIfPresent(FleetPulseSummary.self, forKey: .summary) ?? FleetPulseSummary()
        self.activeSessions = try container.decodeIfPresent([FleetPulseSessionItem].self, forKey: .activeSessions) ?? []
        self.activeWorkers = try container.decodeIfPresent([FleetPulseWorkerItem].self, forKey: .activeWorkers) ?? []
    }

    /// Groups active Sessions and their nested Worker seats into a recursive `Bot Session -> Worker` forest,
    /// supporting optional `botId` and `projectId` filters without dropping orphan live workers.
    public func sessionTrees(
        botIdFilter: String? = nil,
        projectIdFilter: String? = nil
    ) -> [FleetSessionTreeNode] {
        let cleanedBot = botIdFilter?.trimmingCharacters(in: .whitespacesAndNewlines)
        let activeBotFilter = (cleanedBot?.isEmpty == false) ? cleanedBot : nil
        let cleanedProject = projectIdFilter?.trimmingCharacters(in: .whitespacesAndNewlines)
        let activeProjectFilter = (cleanedProject?.isEmpty == false) ? cleanedProject : nil

        let filteredSessions = activeSessions.filter { session in
            if let bot = activeBotFilter, session.botId != bot {
                return false
            }
            if let project = activeProjectFilter, session.projectId != project {
                return false
            }
            return true
        }

        let filteredWorkers = activeWorkers.filter { worker in
            if let bot = activeBotFilter, worker.managerId != bot {
                return false
            }
            if let project = activeProjectFilter, worker.projectId != project {
                return false
            }
            return true
        }

        var workersBySessionId: [String: [FleetPulseWorkerItem]] = [:]
        var sessionIdByCompositeKey: [String: String] = [:]
        var sessionIdByLegacyTaskId: [String: String] = [:]
        for session in filteredSessions {
            sessionIdByCompositeKey["\(session.botId):\(session.sessionKey)"] = session.id
            if let legacyTid = session.legacyTaskId, !legacyTid.isEmpty {
                sessionIdByLegacyTaskId[legacyTid] = session.id
            }
        }

        var orphanWorkersByBot: [String: [FleetPulseWorkerItem]] = [:]
        for worker in filteredWorkers {
            var matchedSessionId: String?
            if let coordKey = worker.coordinatorSessionKey, !coordKey.isEmpty {
                matchedSessionId = sessionIdByCompositeKey["\(worker.managerId):\(coordKey)"]
            }
            if matchedSessionId == nil, let tid = worker.taskId, !tid.isEmpty {
                matchedSessionId = sessionIdByLegacyTaskId[tid]
            }
            if let matchedSessionId {
                workersBySessionId[matchedSessionId, default: []].append(worker)
            } else {
                orphanWorkersByBot[worker.managerId, default: []].append(worker)
            }
        }

        var result: [FleetSessionTreeNode] = filteredSessions.map { session in
            let attached = workersBySessionId[session.id] ?? []
            return FleetSessionTreeNode(
                session: session,
                workerRoots: Self.buildWorkerForest(from: attached)
            )
        }

        for (botId, orphans) in orphanWorkersByBot.sorted(by: { $0.key < $1.key }) {
            let botName = orphans.first?.botName ?? botId
            let syntheticKey = orphans.first?.coordinatorSessionKey ?? "active-workers:\(botId)"
            let hasWorking = orphans.contains { $0.state.lowercased() == "working" || $0.state.lowercased() == "starting" }
            let syntheticSession = FleetPulseSessionItem(
                botId: botId,
                botName: botName,
                sessionKey: syntheticKey,
                chatSessionId: orphans.first?.chatSessionId ?? "",
                kind: "workspace",
                title: botName,
                projectId: orphans.first?.projectId,
                projectName: nil,
                runtimeState: hasWorking ? "working" : "idle",
                status: hasWorking ? "working" : "idle",
                legacyTaskId: orphans.first?.taskId,
                activeWorkerCount: orphans.filter(\.isActive).count,
                totalWorkerCount: orphans.count,
                lastActiveAt: orphans.first?.updatedAt
            )
            result.append(
                FleetSessionTreeNode(
                    session: syntheticSession,
                    workerRoots: Self.buildWorkerForest(from: orphans)
                )
            )
        }

        return result.sorted { lhs, rhs in
            let lhsRank = Self.sessionPriority(lhs.session)
            let rhsRank = Self.sessionPriority(rhs.session)
            if lhsRank != rhsRank { return lhsRank < rhsRank }
            if lhs.totalNestedWorkers != rhs.totalNestedWorkers {
                return lhs.totalNestedWorkers > rhs.totalNestedWorkers
            }
            return lhs.session.title.localizedStandardCompare(rhs.session.title) == .orderedAscending
        }
    }

    /// Builds a cycle-safe recursive forest of `FleetWorkerTreeNode` from flat workers (max depth 4).
    public static func buildWorkerForest(from workers: [FleetPulseWorkerItem]) -> [FleetWorkerTreeNode] {
        guard !workers.isEmpty else { return [] }
        let byId = Dictionary(workers.map { ($0.dispatchId, $0) }, uniquingKeysWith: { first, _ in first })
        var childrenByParent: [String: [FleetPulseWorkerItem]] = [:]
        var roots: [FleetPulseWorkerItem] = []

        for worker in workers {
            if let parentId = worker.parentDispatchId,
               !parentId.isEmpty,
               parentId != worker.dispatchId,
               byId[parentId] != nil {
                childrenByParent[parentId, default: []].append(worker)
            } else {
                roots.append(worker)
            }
        }

        // Handle pure cycle edge-case where every node has an in-group parent: promote all unvisited nodes.
        var visited: Set<String> = []

        func buildNode(_ worker: FleetPulseWorkerItem, depth: Int) -> FleetWorkerTreeNode {
            visited.insert(worker.dispatchId)
            guard depth < maxTreeDepth else {
                return FleetWorkerTreeNode(worker: worker, depth: depth, children: [])
            }
            let directChildren = (childrenByParent[worker.dispatchId] ?? []).filter {
                !visited.contains($0.dispatchId)
            }
            let builtChildren = directChildren.map { buildNode($0, depth: depth + 1) }
            return FleetWorkerTreeNode(worker: worker, depth: depth, children: builtChildren)
        }

        var forest: [FleetWorkerTreeNode] = []
        for root in roots where !visited.contains(root.dispatchId) {
            forest.append(buildNode(root, depth: 1))
        }
        for worker in workers where !visited.contains(worker.dispatchId) {
            forest.append(buildNode(worker, depth: 1))
        }
        return forest
    }

    private static func sessionPriority(_ session: FleetPulseSessionItem) -> Int {
        if session.needsYou { return 0 }
        if session.isWorking { return 1 }
        if session.activeWorkerCount > 0 { return 2 }
        return 3
    }
}

/// Response from `POST /api/v1/sessions/list`.
public struct BotSessionsListResponse: Codable, Sendable, Equatable {
    public let items: [FleetPulseSessionItem]
    public let nextCursor: String?

    enum CodingKeys: String, CodingKey {
        case items
        case nextCursor = "next_cursor"
    }

    public init(items: [FleetPulseSessionItem] = [], nextCursor: String? = nil) {
        self.items = items
        self.nextCursor = nextCursor
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.items = try container.decodeIfPresent([FleetPulseSessionItem].self, forKey: .items) ?? []
        self.nextCursor = try container.decodeIfPresent(String.self, forKey: .nextCursor)
    }
}

// MARK: - Session Routing & Route Correction (`POST /api/v1/session_routing/*`)

/// Route event returned by `/api/v1/session_routing/{events_list,reroute,recall,reassign_bot,confirm_proposal}`.
public struct SessionRouteEvent: Identifiable, Codable, Sendable, Equatable {
    public let id: String
    public let sourceBotId: String
    public let sourceSessionKey: String
    public let sourceMessageId: String?
    public let fromBotId: String
    public let toBotId: String
    public let targetSessionKey: String
    public let targetMode: String
    public let routeKind: String
    public let confidence: Double?
    public let hopDepth: Int
    public let visitedSessions: [String]
    public let projectId: String?
    public let subject: String
    public let brief: String
    public let handoffSummary: String?
    public let state: String
    public let reroutedToEventId: String?
    public let correlationId: String?
    public let createdAt: String?
    public let updatedAt: String?

    enum CodingKeys: String, CodingKey {
        case id
        case sourceBotId = "source_bot_id"
        case sourceSessionKey = "source_session_key"
        case sourceMessageId = "source_message_id"
        case fromBotId = "from_bot_id"
        case toBotId = "to_bot_id"
        case targetSessionKey = "target_session_key"
        case targetMode = "target_mode"
        case routeKind = "route_kind"
        case confidence
        case hopDepth = "hop_depth"
        case visitedSessions = "visited_sessions"
        case projectId = "project_id"
        case subject
        case brief
        case handoffSummary = "handoff_summary"
        case state
        case reroutedToEventId = "rerouted_to_event_id"
        case correlationId = "correlation_id"
        case createdAt = "created_at"
        case updatedAt = "updated_at"
    }

    /// True when this event is eligible for `POST /api/v1/session_routing/reroute`.
    public var isReroutable: Bool {
        switch state.lowercased() {
        case "routed", "proposed", "needs_you":
            return true
        default:
            return false
        }
    }

    public init(
        id: String,
        sourceBotId: String = "manager",
        sourceSessionKey: String = "main",
        sourceMessageId: String? = nil,
        fromBotId: String = "manager",
        toBotId: String,
        targetSessionKey: String,
        targetMode: String = "existing_session",
        routeKind: String = "auto_route",
        confidence: Double? = nil,
        hopDepth: Int = 0,
        visitedSessions: [String] = [],
        projectId: String? = nil,
        subject: String = "",
        brief: String = "",
        handoffSummary: String? = nil,
        state: String = "routed",
        reroutedToEventId: String? = nil,
        correlationId: String? = nil,
        createdAt: String? = nil,
        updatedAt: String? = nil
    ) {
        self.id = id
        self.sourceBotId = sourceBotId
        self.sourceSessionKey = sourceSessionKey
        self.sourceMessageId = sourceMessageId
        self.fromBotId = fromBotId
        self.toBotId = toBotId
        self.targetSessionKey = targetSessionKey
        self.targetMode = targetMode
        self.routeKind = routeKind
        self.confidence = confidence
        self.hopDepth = hopDepth
        self.visitedSessions = visitedSessions
        self.projectId = projectId
        self.subject = subject
        self.brief = brief
        self.handoffSummary = handoffSummary
        self.state = state
        self.reroutedToEventId = reroutedToEventId
        self.correlationId = correlationId
        self.createdAt = createdAt
        self.updatedAt = updatedAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.id = try container.decode(String.self, forKey: .id)
        self.sourceBotId = try container.decodeIfPresent(String.self, forKey: .sourceBotId) ?? "manager"
        self.sourceSessionKey = try container.decodeIfPresent(String.self, forKey: .sourceSessionKey) ?? "main"
        self.sourceMessageId = try container.decodeIfPresent(String.self, forKey: .sourceMessageId)
        self.fromBotId = try container.decodeIfPresent(String.self, forKey: .fromBotId) ?? sourceBotId
        self.toBotId = try container.decodeIfPresent(String.self, forKey: .toBotId) ?? "manager"
        self.targetSessionKey = try container.decodeIfPresent(String.self, forKey: .targetSessionKey) ?? ""
        self.targetMode = try container.decodeIfPresent(String.self, forKey: .targetMode) ?? "existing_session"
        self.routeKind = try container.decodeIfPresent(String.self, forKey: .routeKind) ?? "auto_route"
        self.confidence = try container.decodeIfPresent(Double.self, forKey: .confidence)
        self.hopDepth = try container.decodeIfPresent(Int.self, forKey: .hopDepth) ?? 0
        self.visitedSessions = try container.decodeIfPresent([String].self, forKey: .visitedSessions) ?? []
        self.projectId = try container.decodeIfPresent(String.self, forKey: .projectId)
        self.subject = try container.decodeIfPresent(String.self, forKey: .subject) ?? ""
        self.brief = try container.decodeIfPresent(String.self, forKey: .brief) ?? ""
        self.handoffSummary = try container.decodeIfPresent(String.self, forKey: .handoffSummary)
        self.state = try container.decodeIfPresent(String.self, forKey: .state) ?? "routed"
        self.reroutedToEventId = try container.decodeIfPresent(String.self, forKey: .reroutedToEventId)
        self.correlationId = try container.decodeIfPresent(String.self, forKey: .correlationId)
        self.createdAt = try container.decodeIfPresent(String.self, forKey: .createdAt)
        self.updatedAt = try container.decodeIfPresent(String.self, forKey: .updatedAt)
    }
}

/// Response from `POST /api/v1/session_routing/events_list`.
public struct SessionRouteEventsListResponse: Codable, Sendable, Equatable {
    public let events: [SessionRouteEvent]

    public init(events: [SessionRouteEvent] = []) {
        self.events = events
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.events = try container.decodeIfPresent([SessionRouteEvent].self, forKey: .events) ?? []
    }
}

/// Request payload for `POST /api/v1/session_routing/reassign_bot`.
public struct SessionReassignBotRequest: Codable, Sendable, Equatable {
    public let fromBotId: String
    public let sessionKey: String
    public let toBotId: String
    public let handoffSummary: String?

    enum CodingKeys: String, CodingKey {
        case fromBotId = "from_bot_id"
        case sessionKey = "session_key"
        case toBotId = "to_bot_id"
        case handoffSummary = "handoff_summary"
    }

    public init(
        fromBotId: String,
        sessionKey: String,
        toBotId: String,
        handoffSummary: String? = nil
    ) {
        self.fromBotId = fromBotId
        self.sessionKey = sessionKey
        self.toBotId = toBotId
        let trimmed = handoffSummary?.trimmingCharacters(in: .whitespacesAndNewlines)
        self.handoffSummary = (trimmed?.isEmpty == false) ? trimmed : nil
    }
}

/// Response from `POST /api/v1/session_routing/reassign_bot`.
public struct SessionReassignBotResponse: Codable, Sendable, Equatable {
    public let session: FleetPulseSessionItem?
    public let routeEvent: SessionRouteEvent
    public let chatSessionId: String
    public let handoffBrief: String
    public let learningTag: String

    enum CodingKeys: String, CodingKey {
        case session
        case routeEvent = "route_event"
        case chatSessionId = "chat_session_id"
        case handoffBrief = "handoff_brief"
        case learningTag = "learning_tag"
    }

    public init(
        session: FleetPulseSessionItem? = nil,
        routeEvent: SessionRouteEvent,
        chatSessionId: String,
        handoffBrief: String = "",
        learningTag: String = ""
    ) {
        self.session = session
        self.routeEvent = routeEvent
        self.chatSessionId = chatSessionId
        self.handoffBrief = handoffBrief
        self.learningTag = learningTag
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.session = try? container.decodeIfPresent(FleetPulseSessionItem.self, forKey: .session)
        self.routeEvent = try container.decode(SessionRouteEvent.self, forKey: .routeEvent)
        self.chatSessionId = try container.decodeIfPresent(String.self, forKey: .chatSessionId) ?? ""
        self.handoffBrief = try container.decodeIfPresent(String.self, forKey: .handoffBrief) ?? ""
        self.learningTag = try container.decodeIfPresent(String.self, forKey: .learningTag) ?? ""
    }
}

/// Request payload for `POST /api/v1/session_routing/reroute`.
public struct SessionRerouteRequest: Codable, Sendable, Equatable {
    public let eventId: String
    public let toBotId: String
    public let targetSessionKey: String?
    public let projectId: String?
    public let handoffSummary: String?

    enum CodingKeys: String, CodingKey {
        case eventId = "event_id"
        case toBotId = "to_bot_id"
        case targetSessionKey = "target_session_key"
        case projectId = "project_id"
        case handoffSummary = "handoff_summary"
    }

    public init(
        eventId: String,
        toBotId: String,
        targetSessionKey: String? = nil,
        projectId: String? = nil,
        handoffSummary: String? = nil
    ) {
        self.eventId = eventId
        self.toBotId = toBotId
        let trimmedSession = targetSessionKey?.trimmingCharacters(in: .whitespacesAndNewlines)
        self.targetSessionKey = (trimmedSession?.isEmpty == false) ? trimmedSession : nil
        let trimmedProject = projectId?.trimmingCharacters(in: .whitespacesAndNewlines)
        self.projectId = (trimmedProject?.isEmpty == false) ? trimmedProject : nil
        let trimmedSummary = handoffSummary?.trimmingCharacters(in: .whitespacesAndNewlines)
        self.handoffSummary = (trimmedSummary?.isEmpty == false) ? trimmedSummary : nil
    }
}

/// Response from `POST /api/v1/session_routing/reroute`.
public struct SessionRerouteResponse: Codable, Sendable, Equatable {
    public let originalEvent: SessionRouteEvent
    public let newEvent: SessionRouteEvent
    public let targetSession: FleetPulseSessionItem?
    public let stoppedPrevious: Bool
    public let learningTag: String

    enum CodingKeys: String, CodingKey {
        case originalEvent = "original_event"
        case newEvent = "new_event"
        case targetSession = "target_session"
        case stoppedPrevious = "stopped_previous"
        case learningTag = "learning_tag"
    }

    public init(
        originalEvent: SessionRouteEvent,
        newEvent: SessionRouteEvent,
        targetSession: FleetPulseSessionItem? = nil,
        stoppedPrevious: Bool = false,
        learningTag: String = ""
    ) {
        self.originalEvent = originalEvent
        self.newEvent = newEvent
        self.targetSession = targetSession
        self.stoppedPrevious = stoppedPrevious
        self.learningTag = learningTag
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.originalEvent = try container.decode(SessionRouteEvent.self, forKey: .originalEvent)
        self.newEvent = try container.decode(SessionRouteEvent.self, forKey: .newEvent)
        self.targetSession = try? container.decodeIfPresent(FleetPulseSessionItem.self, forKey: .targetSession)
        self.stoppedPrevious = try container.decodeIfPresent(Bool.self, forKey: .stoppedPrevious) ?? false
        self.learningTag = try container.decodeIfPresent(String.self, forKey: .learningTag) ?? ""
    }
}
