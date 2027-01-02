import Foundation

// MARK: - V1 Envelope & Errors

/// Optional structured error details returned by `/api/v1/*` endpoints.
public struct APIErrorDetails: Codable, Sendable, Equatable {
    public let reason: String?
    public let state: String?
    public let branch: String?
    public let dirtyFiles: [String]?
    public let unmergedCommits: [String]?
    public let worktreePath: String?
    public let currentVersion: Int?
    public let currentSha256: String?
    public let lastWriter: String?

    enum CodingKeys: String, CodingKey {
        case reason
        case state
        case branch
        case dirtyFiles = "dirty_files"
        case unmergedCommits = "unmerged_commits"
        case worktreePath = "worktree_path"
        case currentVersion = "current_version"
        case currentSha256 = "current_sha256"
        case lastWriter = "last_writer"
    }

    public init(
        reason: String? = nil,
        state: String? = nil,
        branch: String? = nil,
        dirtyFiles: [String]? = nil,
        unmergedCommits: [String]? = nil,
        worktreePath: String? = nil,
        currentVersion: Int? = nil,
        currentSha256: String? = nil,
        lastWriter: String? = nil
    ) {
        self.reason = reason
        self.state = state
        self.branch = branch
        self.dirtyFiles = dirtyFiles
        self.unmergedCommits = unmergedCommits
        self.worktreePath = worktreePath
        self.currentVersion = currentVersion
        self.currentSha256 = currentSha256
        self.lastWriter = lastWriter
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.reason = try? container.decodeIfPresent(String.self, forKey: .reason)
        self.state = try? container.decodeIfPresent(String.self, forKey: .state)
        self.branch = try? container.decodeIfPresent(String.self, forKey: .branch)
        self.dirtyFiles = try? container.decodeIfPresent([String].self, forKey: .dirtyFiles)
        self.unmergedCommits = try? container.decodeIfPresent([String].self, forKey: .unmergedCommits)
        self.worktreePath = try? container.decodeIfPresent(String.self, forKey: .worktreePath)
        self.currentVersion = try? container.decodeIfPresent(Int.self, forKey: .currentVersion)
        self.currentSha256 = try? container.decodeIfPresent(String.self, forKey: .currentSha256)
        self.lastWriter = try? container.decodeIfPresent(String.self, forKey: .lastWriter)
    }
}

/// Structured HTTP 409 conflict payload returned by `POST /api/v1/specialists/direct_chat/close`
/// when a direct-chat worktree has uncommitted files or unmerged commits.
public struct WorktreeDirtyConflict: Codable, Sendable, Equatable {
    public let branch: String
    public let dirtyFiles: [String]
    public let unmergedCommits: [String]
    public let worktreePath: String
    public let message: String

    enum CodingKeys: String, CodingKey {
        case branch
        case dirtyFiles = "dirty_files"
        case unmergedCommits = "unmerged_commits"
        case worktreePath = "worktree_path"
        case message
    }

    public init(
        branch: String = "",
        dirtyFiles: [String] = [],
        unmergedCommits: [String] = [],
        worktreePath: String = "",
        message: String = ""
    ) {
        self.branch = branch
        self.dirtyFiles = dirtyFiles
        self.unmergedCommits = unmergedCommits
        self.worktreePath = worktreePath
        self.message = message
    }
}

/// Standard Looper `/api/v1/` & `/api/mobile/` error body.
public struct APIErrorDetail: Codable, Sendable, Equatable {
    public let code: String
    public let message: String
    public let field: String?
    public let details: APIErrorDetails?

    public init(
        code: String,
        message: String,
        field: String? = nil,
        details: APIErrorDetails? = nil
    ) {
        self.code = code
        self.message = message
        self.field = field
        self.details = details
    }
}

/// Standard Looper response envelope (`status`: `"ok"` | `"error"` | `"needs_confirmation"` | `"pending_operator"`).
public struct APIEnvelope<T: Decodable & Sendable>: Decodable, Sendable {
    public let status: String
    public let result: T?
    public let error: APIErrorDetail?
    public let confirmationId: String?
    public let expiresInSeconds: Int?
    public let impact: String?
    public let notes: [String]?

    enum CodingKeys: String, CodingKey {
        case status
        case result
        case error
        case confirmationId = "confirmation_id"
        case expiresInSeconds = "expires_in_seconds"
        case impact
        case notes
    }
}

/// Empty payload for endpoints whose `result` is `{}` or omitted.
public struct EmptyResult: Codable, Sendable, Equatable {
    public init() {}
}

/// Unified challenge payload returned when a `/api/v1/*` call answers HTTP `202 needs_confirmation`.
public struct ConfirmationChallenge: Identifiable, Codable, Sendable, Equatable {
    public var id: String { confirmationId }

    public let confirmationId: String
    public let impact: String
    public let expiresInSeconds: Int?
    public let actionTitle: String?

    enum CodingKeys: String, CodingKey {
        case confirmationId = "confirmation_id"
        case impact
        case expiresInSeconds = "expires_in_seconds"
        case actionTitle = "action_title"
    }

    public init(
        confirmationId: String,
        impact: String,
        expiresInSeconds: Int? = nil,
        actionTitle: String? = nil
    ) {
        self.confirmationId = confirmationId
        self.impact = impact
        self.expiresInSeconds = expiresInSeconds
        self.actionTitle = actionTitle
    }
}

// MARK: - Pairing & Push Token Registration

public struct PairExchangeRequest: Codable, Sendable, Equatable {
    public let code: String
    public let deviceName: String
    public let platform: String
    public let osVersion: String
    public let appVersion: String

    enum CodingKeys: String, CodingKey {
        case code
        case deviceName = "name"
        case platform
        case osVersion = "os_version"
        case appVersion = "app_version"
    }

    public init(
        code: String,
        deviceName: String,
        platform: String = "ios",
        osVersion: String = "",
        appVersion: String = ""
    ) {
        self.code = code
        self.deviceName = deviceName
        self.platform = platform
        self.osVersion = osVersion
        self.appVersion = appVersion
    }
}

public struct PairExchangeResponse: Codable, Sendable, Equatable {
    public let deviceId: String
    public let deviceToken: String
    public let scope: DeviceScope
    public let serverVersion: String
    public let serverName: String?

    enum CodingKeys: String, CodingKey {
        case deviceId = "device_id"
        case deviceToken = "device_token"
        case scope
        case serverVersion = "server_version"
        case serverName = "server_name"
    }

    public init(
        deviceId: String,
        deviceToken: String,
        scope: DeviceScope = .full,
        serverVersion: String = "",
        serverName: String? = nil
    ) {
        self.deviceId = deviceId
        self.deviceToken = deviceToken
        self.scope = scope
        self.serverVersion = serverVersion
        self.serverName = serverName
    }
}

public enum PushProvider: String, Codable, Sendable, Equatable {
    case apns
    case apnsSandbox = "apns_sandbox"
    case fcm
    case none
}

public struct PushTokenRegistration: Codable, Sendable, Equatable {
    public let pushProvider: PushProvider
    public let pushToken: String
    public let taskId: String?
    public let liveActivityToken: String?

    enum CodingKeys: String, CodingKey {
        case pushProvider = "push_provider"
        case pushToken = "push_token"
        case liveActivityTokens = "live_activity_tokens"
        case taskId = "task_id"
        case liveActivityToken = "live_activity_token"
    }

    public init(
        pushProvider: PushProvider,
        pushToken: String,
        taskId: String? = nil,
        liveActivityToken: String? = nil
    ) {
        self.pushProvider = pushProvider
        self.pushToken = pushToken
        self.taskId = taskId
        self.liveActivityToken = liveActivityToken
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.pushProvider = try container.decode(PushProvider.self, forKey: .pushProvider)
        self.pushToken = try container.decode(String.self, forKey: .pushToken)
        if let tokens = try container.decodeIfPresent([String: String].self, forKey: .liveActivityTokens),
           let first = tokens.first {
            self.taskId = first.key
            self.liveActivityToken = first.value
        } else {
            self.taskId = try container.decodeIfPresent(String.self, forKey: .taskId)
            self.liveActivityToken = try container.decodeIfPresent(String.self, forKey: .liveActivityToken)
        }
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(pushProvider, forKey: .pushProvider)
        try container.encode(pushToken, forKey: .pushToken)
        if let taskId, !taskId.isEmpty, let liveActivityToken, !liveActivityToken.isEmpty {
            try container.encode([taskId: liveActivityToken], forKey: .liveActivityTokens)
        }
    }
}

// MARK: - Bootstrap & Core Domain Models

/// Alias matching the `/api/mobile/bootstrap` endpoint payload name.
public typealias MobileBootstrapResponse = BootstrapSnapshot

/// Compact manager summary returned inline by `/api/mobile/bootstrap` for fast boot.
public struct BootstrapManagerSummary: Identifiable, Codable, Sendable, Equatable {
    public let id: String
    public let name: String
    public let state: String

    public init(id: String, name: String, state: String = "enabled") {
        self.id = id
        self.name = name
        self.state = state
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        let id = try container.decode(String.self, forKey: .id)
        self.id = id
        self.name = try container.decodeIfPresent(String.self, forKey: .name) ?? id
        self.state = try container.decodeIfPresent(String.self, forKey: .state) ?? "enabled"
    }
}

public struct BootstrapSnapshot: Codable, Sendable, Equatable {
    public let serverVersion: String
    public let serverName: String?
    public let deviceId: String?
    public let eventSeq: String
    public let activeTasks: [TaskSummary]
    public let pendingGates: [GateItem]
    public let pendingClientRequests: [ClientConfirmRequest]
    public let pendingDesktopApprovalsCount: Int
    public let unreadAttention: Int
    public let managersCount: Int
    public let managers: [BootstrapManagerSummary]
    public let routingMode: String
    public let deviceScope: DeviceScope?
    public let health: ServerHealthSummary?

    enum CodingKeys: String, CodingKey {
        case serverVersion = "server_version"
        case serverName = "server_name"
        case deviceId = "device_id"
        case eventSeq = "event_seq"
        case activeTasks = "active_tasks"
        case pendingGates = "pending_gates"
        case pendingClientRequests = "pending_client_requests"
        case pendingDesktopApprovalsCount = "pending_desktop_approvals_count"
        case unreadAttention = "unread_attention"
        case managersCount = "managers_count"
        case managers
        case routingMode = "routing_mode"
        case deviceScope = "device_scope"
        case health
    }

    public init(
        serverVersion: String,
        serverName: String? = nil,
        deviceId: String? = nil,
        eventSeq: String,
        activeTasks: [TaskSummary] = [],
        pendingGates: [GateItem] = [],
        pendingClientRequests: [ClientConfirmRequest] = [],
        pendingDesktopApprovalsCount: Int = 0,
        unreadAttention: Int = 0,
        managersCount: Int = 1,
        managers: [BootstrapManagerSummary] = [],
        routingMode: String = "global",
        deviceScope: DeviceScope? = nil,
        health: ServerHealthSummary? = nil
    ) {
        self.serverVersion = serverVersion
        self.serverName = serverName
        self.deviceId = deviceId
        self.eventSeq = eventSeq
        self.activeTasks = activeTasks
        self.pendingGates = pendingGates
        self.pendingClientRequests = pendingClientRequests
        self.pendingDesktopApprovalsCount = pendingDesktopApprovalsCount
        self.unreadAttention = unreadAttention
        self.managersCount = managersCount
        self.managers = managers
        self.routingMode = routingMode
        self.deviceScope = deviceScope
        self.health = health
    }

    private struct AttentionTotalPayload: Decodable {
        let total: Int?
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.serverVersion = try container.decodeIfPresent(String.self, forKey: .serverVersion) ?? ""
        self.serverName = try container.decodeIfPresent(String.self, forKey: .serverName)
        self.deviceId = try container.decodeIfPresent(String.self, forKey: .deviceId)
        self.eventSeq = try container.decodeIfPresent(String.self, forKey: .eventSeq) ?? ""
        self.activeTasks = try container.decodeIfPresent([TaskSummary].self, forKey: .activeTasks) ?? []
        self.pendingGates = try container.decodeIfPresent([GateItem].self, forKey: .pendingGates) ?? []
        self.pendingClientRequests = try container.decodeIfPresent([ClientConfirmRequest].self, forKey: .pendingClientRequests) ?? []
        self.pendingDesktopApprovalsCount = try container.decodeIfPresent(Int.self, forKey: .pendingDesktopApprovalsCount) ?? 0
        if let intUnread = try? container.decodeIfPresent(Int.self, forKey: .unreadAttention) {
            self.unreadAttention = intUnread
        } else if let objUnread = try? container.decodeIfPresent(AttentionTotalPayload.self, forKey: .unreadAttention) {
            self.unreadAttention = objUnread.total ?? 0
        } else {
            self.unreadAttention = 0
        }
        self.managersCount = try container.decodeIfPresent(Int.self, forKey: .managersCount) ?? 1
        self.managers = try container.decodeIfPresent([BootstrapManagerSummary].self, forKey: .managers) ?? []
        self.routingMode = try container.decodeIfPresent(String.self, forKey: .routingMode) ?? "default"
        self.deviceScope = try container.decodeIfPresent(DeviceScope.self, forKey: .deviceScope)
        self.health = try container.decodeIfPresent(ServerHealthSummary.self, forKey: .health)
    }

    public var totalInboxCount: Int {
        pendingGates.count + pendingClientRequests.count + costHoldTasks.count + pendingDesktopApprovalsCount
    }

    public var costHoldTasks: [TaskSummary] {
        activeTasks.filter { $0.hasCostHold }
    }
}

public struct TaskStepSummary: Identifiable, Codable, Sendable, Equatable {
    public let id: String
    public let stepKey: String?
    public let kind: String
    public let status: String
    public let instruction: String?

    enum CodingKeys: String, CodingKey {
        case id
        case stepKey = "step_key"
        case kind
        case status
        case instruction
    }

    public init(
        id: String,
        stepKey: String? = nil,
        kind: String = "work",
        status: String,
        instruction: String? = nil
    ) {
        self.id = id
        self.stepKey = stepKey
        self.kind = kind
        self.status = status
        self.instruction = instruction
    }
}

/// Task summary matching `tasks.page` / `BootstrapSnapshot.active_tasks`.
public struct TaskSummary: Identifiable, Codable, Sendable, Equatable {
    public var id: String { taskId }

    public let taskId: String
    public let name: String
    public let status: String
    public let group: String
    public let phase: String?
    public let projectId: String?
    public let projectName: String?
    public let managerId: String?
    public let managerName: String?
    public let requirement: String?
    public let resultSummary: String?
    public let latestProgress: String?
    public let completedSteps: Int?
    public let totalSteps: Int?
    public let costUsd: Double?
    public let hasCostHold: Bool
    public let hasPR: Bool?
    public let changedFilesCount: Int?
    public let createdAt: String?
    public let updatedAt: String?
    public let coordinatorMode: String?
    public let steps: [TaskStepSummary]

    enum CodingKeys: String, CodingKey {
        case taskId = "task_id"
        case name
        case status
        case group
        case phase
        case projectId = "project_id"
        case projectName = "project_name"
        case managerId = "manager_id"
        case managerName = "manager_name"
        case requirement
        case resultSummary = "result_summary"
        case latestProgress = "latest_progress"
        case progress
        case completedSteps = "completed_steps"
        case totalSteps = "total_steps"
        case costUsd = "cost_usd"
        case cost
        case hasCostHold = "has_cost_hold"
        case hasPR = "has_pr"
        case changedFilesCount = "changed_files_count"
        case createdAt = "created_at"
        case updatedAt = "updated_at"
        case coordinatorMode = "coordinator_mode"
        case steps
    }

    private struct NestedCostPayload: Decodable {
        let costUsd: Double?

        enum CodingKeys: String, CodingKey {
            case costUsd = "cost_usd"
        }
    }

    private struct ProgressEntryPayload: Decodable {
        let done: String?
        let now: String?
        let next: String?
        let risks: String?
        let estimate: String?

        var formattedSummary: String? {
            var parts: [String] = []
            if let now = now?.trimmingCharacters(in: .whitespacesAndNewlines), !now.isEmpty {
                parts.append("Now: \(now)")
            }
            if let done = done?.trimmingCharacters(in: .whitespacesAndNewlines), !done.isEmpty {
                parts.append("Done: \(done)")
            }
            if let next = next?.trimmingCharacters(in: .whitespacesAndNewlines), !next.isEmpty {
                parts.append("Next: \(next)")
            }
            if let risks = risks?.trimmingCharacters(in: .whitespacesAndNewlines), !risks.isEmpty {
                parts.append("Risks: \(risks)")
            }
            if let estimate = estimate?.trimmingCharacters(in: .whitespacesAndNewlines), !estimate.isEmpty {
                parts.append("Estimate: \(estimate)")
            }
            return parts.isEmpty ? nil : parts.joined(separator: "\n")
        }
    }

    public init(
        taskId: String,
        name: String,
        status: String,
        group: String = "in_progress",
        phase: String? = nil,
        projectName: String? = nil,
        managerId: String? = nil,
        managerName: String? = nil,
        requirement: String? = nil,
        resultSummary: String? = nil,
        latestProgress: String? = nil,
        completedSteps: Int? = nil,
        totalSteps: Int? = nil,
        costUsd: Double? = nil,
        hasCostHold: Bool = false,
        hasPR: Bool? = nil,
        changedFilesCount: Int? = nil,
        createdAt: String? = nil,
        updatedAt: String? = nil,
        steps: [TaskStepSummary] = [],
        projectId: String? = nil,
        coordinatorMode: String? = nil
    ) {
        self.taskId = taskId
        self.name = name
        self.status = status
        self.group = group
        self.phase = phase
        self.projectId = projectId
        self.projectName = projectName
        self.managerId = managerId
        self.managerName = managerName
        self.requirement = requirement
        self.resultSummary = resultSummary
        self.latestProgress = latestProgress
        self.completedSteps = completedSteps
        self.totalSteps = totalSteps
        self.costUsd = costUsd
        self.hasCostHold = hasCostHold
        self.hasPR = hasPR
        self.changedFilesCount = changedFilesCount
        self.createdAt = createdAt
        self.updatedAt = updatedAt
        self.coordinatorMode = coordinatorMode
        self.steps = steps
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.taskId = try container.decode(String.self, forKey: .taskId)
        self.name = try container.decodeIfPresent(String.self, forKey: .name) ?? taskId
        self.status = try container.decodeIfPresent(String.self, forKey: .status) ?? "running"
        self.group = try container.decodeIfPresent(String.self, forKey: .group) ?? "in_progress"
        self.phase = try container.decodeIfPresent(String.self, forKey: .phase)
        self.projectId = try container.decodeIfPresent(String.self, forKey: .projectId)
        self.projectName = try container.decodeIfPresent(String.self, forKey: .projectName)
        self.managerId = try container.decodeIfPresent(String.self, forKey: .managerId)
        self.managerName = try container.decodeIfPresent(String.self, forKey: .managerName)
        self.requirement = try container.decodeIfPresent(String.self, forKey: .requirement)
        self.resultSummary = try container.decodeIfPresent(String.self, forKey: .resultSummary)
        let explicitProgress = try container.decodeIfPresent(String.self, forKey: .latestProgress)
        if let explicitProgress, !explicitProgress.isEmpty {
            self.latestProgress = explicitProgress
        } else if let progressEntries = try? container.decodeIfPresent([ProgressEntryPayload].self, forKey: .progress),
                  let firstSummary = progressEntries.first?.formattedSummary {
            self.latestProgress = firstSummary
        } else {
            self.latestProgress = explicitProgress
        }
        self.completedSteps = try container.decodeIfPresent(Int.self, forKey: .completedSteps)
        self.totalSteps = try container.decodeIfPresent(Int.self, forKey: .totalSteps)
        if let directCost = try container.decodeIfPresent(Double.self, forKey: .costUsd) {
            self.costUsd = directCost
        } else if let nestedCost = try? container.decodeIfPresent(NestedCostPayload.self, forKey: .cost) {
            self.costUsd = nestedCost.costUsd
        } else {
            self.costUsd = nil
        }
        let explicitCostHold = try container.decodeIfPresent(Bool.self, forKey: .hasCostHold)
        self.hasCostHold = (explicitCostHold ?? false) || status == "awaiting_budget" || status == "cost_hold"
        self.hasPR = try container.decodeIfPresent(Bool.self, forKey: .hasPR)
        self.changedFilesCount = try container.decodeIfPresent(Int.self, forKey: .changedFilesCount)
        self.createdAt = try container.decodeIfPresent(String.self, forKey: .createdAt)
        self.updatedAt = try container.decodeIfPresent(String.self, forKey: .updatedAt)
        self.coordinatorMode = try container.decodeIfPresent(String.self, forKey: .coordinatorMode)
        self.steps = try container.decodeIfPresent([TaskStepSummary].self, forKey: .steps) ?? []
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(taskId, forKey: .taskId)
        try container.encode(name, forKey: .name)
        try container.encode(status, forKey: .status)
        try container.encode(group, forKey: .group)
        try container.encodeIfPresent(phase, forKey: .phase)
        try container.encodeIfPresent(projectId, forKey: .projectId)
        try container.encodeIfPresent(projectName, forKey: .projectName)
        try container.encodeIfPresent(managerId, forKey: .managerId)
        try container.encodeIfPresent(managerName, forKey: .managerName)
        try container.encodeIfPresent(requirement, forKey: .requirement)
        try container.encodeIfPresent(resultSummary, forKey: .resultSummary)
        try container.encodeIfPresent(latestProgress, forKey: .latestProgress)
        try container.encodeIfPresent(completedSteps, forKey: .completedSteps)
        try container.encodeIfPresent(totalSteps, forKey: .totalSteps)
        try container.encodeIfPresent(costUsd, forKey: .costUsd)
        try container.encode(hasCostHold, forKey: .hasCostHold)
        try container.encodeIfPresent(hasPR, forKey: .hasPR)
        try container.encodeIfPresent(changedFilesCount, forKey: .changedFilesCount)
        try container.encodeIfPresent(createdAt, forKey: .createdAt)
        try container.encodeIfPresent(updatedAt, forKey: .updatedAt)
        try container.encodeIfPresent(coordinatorMode, forKey: .coordinatorMode)
        try container.encode(steps, forKey: .steps)
    }

    public var progressFraction: Double? {
        if let completed = completedSteps, let total = totalSteps, total > 0 {
            return min(max(Double(completed) / Double(total), 0), 1)
        }
        guard !steps.isEmpty else { return nil }
        let done = steps.filter { $0.status == "completed" || $0.status == "accepted" || $0.status == "skipped" }.count
        return Double(done) / Double(steps.count)
    }

    public static let archivableStatuses: Set<String> = [
        "stopped", "draft", "init", "failed", "cancelled", "completed",
    ]

    public var isArchivable: Bool {
        Self.archivableStatuses.contains(status.lowercased()) && !hasCostHold
    }
}

public struct GateAgendaItem: Identifiable, Codable, Sendable, Equatable {
    public let id: String
    public let question: String
    public let status: String
    public let answer: String?
    public let options: [String]

    public init(
        id: String,
        question: String,
        status: String = "open",
        answer: String? = nil,
        options: [String] = []
    ) {
        self.id = id
        self.question = question
        self.status = status
        self.answer = answer
        self.options = options
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.id = try container.decode(String.self, forKey: .id)
        self.question = try container.decode(String.self, forKey: .question)
        self.status = try container.decodeIfPresent(String.self, forKey: .status) ?? "open"
        self.answer = try container.decodeIfPresent(String.self, forKey: .answer)
        self.options = try container.decodeIfPresent([String].self, forKey: .options) ?? []
    }
}

/// Pending user gate matching `looper_gates` & `gate_service.gate_view`.
public struct GateItem: Identifiable, Codable, Sendable, Equatable {
    public let id: String
    public let taskId: String
    public let taskName: String
    public let step: String
    public let stepId: String?
    public let topic: String
    public let findings: String
    public let state: String
    public let waitingOn: String?
    public let agenda: [GateAgendaItem]
    public let openedAt: String?

    enum CodingKeys: String, CodingKey {
        case id
        case gateId = "gate_id"
        case taskId = "task_id"
        case taskName = "task_name"
        case step
        case stepKey = "step_key"
        case stepId = "step_id"
        case topic
        case findings
        case state
        case waitingOn = "waiting_on"
        case agenda
        case openedAt = "opened_at"
    }

    public init(
        id: String? = nil,
        taskId: String,
        taskName: String,
        step: String,
        stepId: String? = nil,
        topic: String,
        findings: String = "",
        state: String = "waiting",
        waitingOn: String? = "user",
        agenda: [GateAgendaItem] = [],
        openedAt: String? = nil
    ) {
        self.id = id ?? "\(taskId):\(step)"
        self.taskId = taskId
        self.taskName = taskName
        self.step = step
        self.stepId = stepId
        self.topic = topic
        self.findings = findings
        self.state = state
        self.waitingOn = waitingOn
        self.agenda = agenda
        self.openedAt = openedAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        let taskId = try container.decode(String.self, forKey: .taskId)
        let gateId: String?
        if let stringGateId = try? container.decodeIfPresent(String.self, forKey: .gateId) {
            gateId = stringGateId
        } else if let intGateId = try? container.decodeIfPresent(Int64.self, forKey: .gateId) {
            gateId = String(intGateId)
        } else {
            gateId = nil
        }
        let rawId: String?
        if let stringId = try? container.decodeIfPresent(String.self, forKey: .id) {
            rawId = stringId
        } else if let intId = try? container.decodeIfPresent(Int64.self, forKey: .id) {
            rawId = String(intId)
        } else {
            rawId = nil
        }
        let step = try container.decodeIfPresent(String.self, forKey: .step)
            ?? container.decodeIfPresent(String.self, forKey: .stepKey)
            ?? gateId
            ?? "gate"
        self.taskId = taskId
        self.step = step
        self.stepId = try container.decodeIfPresent(String.self, forKey: .stepId)
        self.id = rawId ?? gateId ?? "\(taskId):\(step)"
        self.taskName = try container.decodeIfPresent(String.self, forKey: .taskName) ?? taskId
        self.topic = try container.decodeIfPresent(String.self, forKey: .topic) ?? step
        self.findings = try container.decodeIfPresent(String.self, forKey: .findings) ?? ""
        self.state = try container.decodeIfPresent(String.self, forKey: .state) ?? "waiting"
        self.waitingOn = try container.decodeIfPresent(String.self, forKey: .waitingOn)
        self.agenda = try container.decodeIfPresent([GateAgendaItem].self, forKey: .agenda) ?? []
        self.openedAt = try container.decodeIfPresent(String.self, forKey: .openedAt)
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(id, forKey: .id)
        try container.encode(taskId, forKey: .taskId)
        try container.encode(taskName, forKey: .taskName)
        try container.encode(step, forKey: .step)
        try container.encodeIfPresent(stepId, forKey: .stepId)
        try container.encode(topic, forKey: .topic)
        try container.encode(findings, forKey: .findings)
        try container.encode(state, forKey: .state)
        try container.encodeIfPresent(waitingOn, forKey: .waitingOn)
        try container.encode(agenda, forKey: .agenda)
        try container.encodeIfPresent(openedAt, forKey: .openedAt)
    }
}

public struct ClientIdentity: Codable, Sendable, Equatable {
    public let id: String
    public let name: String

    public init(id: String, name: String) {
        self.id = id
        self.name = name
    }
}

/// Pending API client request requiring operator confirmation (`client_requests.list` view).
public struct ClientConfirmRequest: Identifiable, Codable, Sendable, Equatable {
    public var id: String { requestId }

    public let requestId: String
    public let client: ClientIdentity
    public let operation: String
    public let state: String
    public let createdAt: String
    public let expiresAt: String
    public let decidedAt: String?
    public let reason: String?
    public let shown: [String]

    enum CodingKeys: String, CodingKey {
        case requestId = "request_id"
        case client
        case clientName = "client_name"
        case operation
        case operationId = "operation_id"
        case state
        case createdAt = "created_at"
        case expiresAt = "expires_at"
        case decidedAt = "decided_at"
        case reason
        case shown
    }

    public init(
        requestId: String,
        client: ClientIdentity,
        operation: String,
        state: String = "pending",
        createdAt: String = "",
        expiresAt: String = "",
        decidedAt: String? = nil,
        reason: String? = nil,
        shown: [String] = []
    ) {
        self.requestId = requestId
        self.client = client
        self.operation = operation
        self.state = state
        self.createdAt = createdAt
        self.expiresAt = expiresAt
        self.decidedAt = decidedAt
        self.reason = reason
        self.shown = shown
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.requestId = try container.decode(String.self, forKey: .requestId)
        if let decodedClient = try container.decodeIfPresent(ClientIdentity.self, forKey: .client) {
            self.client = decodedClient
        } else if let name = try container.decodeIfPresent(String.self, forKey: .clientName), !name.isEmpty {
            self.client = ClientIdentity(id: name, name: name)
        } else {
            self.client = ClientIdentity(id: "unknown", name: "API Client")
        }
        self.operation = try container.decodeIfPresent(String.self, forKey: .operation)
            ?? container.decode(String.self, forKey: .operationId)
        self.state = try container.decodeIfPresent(String.self, forKey: .state) ?? "pending"
        self.createdAt = try container.decodeIfPresent(String.self, forKey: .createdAt) ?? ""
        self.expiresAt = try container.decodeIfPresent(String.self, forKey: .expiresAt) ?? ""
        self.decidedAt = try container.decodeIfPresent(String.self, forKey: .decidedAt)
        self.reason = try container.decodeIfPresent(String.self, forKey: .reason)
        self.shown = try container.decodeIfPresent([String].self, forKey: .shown) ?? []
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(requestId, forKey: .requestId)
        try container.encode(client, forKey: .client)
        try container.encode(operation, forKey: .operation)
        try container.encode(state, forKey: .state)
        try container.encode(createdAt, forKey: .createdAt)
        try container.encode(expiresAt, forKey: .expiresAt)
        try container.encodeIfPresent(decidedAt, forKey: .decidedAt)
        try container.encodeIfPresent(reason, forKey: .reason)
        try container.encode(shown, forKey: .shown)
    }
}

public struct ChatAttachmentUpload: Codable, Sendable, Equatable {
    public static let maxAttachmentsPerMessage = 10
    public static let maxTotalBytes = 6_000_000

    public let filename: String
    public let contentBase64: String

    enum CodingKeys: String, CodingKey {
        case filename
        case contentBase64 = "content_base64"
    }

    public init(filename: String, contentBase64: String) {
        self.filename = filename
        self.contentBase64 = contentBase64
    }

    public init(filename: String, data: Data) {
        self.filename = filename
        self.contentBase64 = data.base64EncodedString()
    }

    /// Exact decoded payload size in bytes.
    public var decodedByteCount: Int {
        let length = contentBase64.utf8.count
        guard length > 0 else { return 0 }
        var padding = 0
        if contentBase64.hasSuffix("==") {
            padding = 2
        } else if contentBase64.hasSuffix("=") {
            padding = 1
        }
        return max(0, (length / 4) * 3 - padding)
    }
}

public enum ChatRole: String, Codable, Sendable, Equatable {
    case user
    case assistant
    case system
}

/// One message turn in the unified Manager conversation.
public struct ChatTurnItem: Identifiable, Codable, Sendable, Equatable {
    public let id: String
    public let role: ChatRole
    public var content: String
    public var thinkingText: String
    public var toolActivities: [ChatToolActivity]
    public var createdAt: Date
    public var isStreaming: Bool
    public var phaseLabel: String?
    public var activeTool: String?
    public var canStop: Bool
    public var attachmentNames: [String]

    enum CodingKeys: String, CodingKey {
        case id
        case role
        case content
        case thinkingText
        case toolActivities
        case createdAt
        case isStreaming
        case phaseLabel
        case activeTool
        case canStop
        case attachmentNames
    }

    public init(
        id: String = UUID().uuidString,
        role: ChatRole,
        content: String,
        thinkingText: String = "",
        toolActivities: [ChatToolActivity] = [],
        createdAt: Date = Date(),
        isStreaming: Bool = false,
        phaseLabel: String? = nil,
        activeTool: String? = nil,
        canStop: Bool = false,
        attachmentNames: [String] = []
    ) {
        self.id = id
        self.role = role
        self.content = content
        self.thinkingText = thinkingText
        self.toolActivities = toolActivities
        self.createdAt = createdAt
        self.isStreaming = isStreaming
        self.phaseLabel = phaseLabel
        self.activeTool = activeTool
        self.canStop = canStop
        self.attachmentNames = attachmentNames
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.id = try container.decode(String.self, forKey: .id)
        self.role = try container.decode(ChatRole.self, forKey: .role)
        self.content = try container.decodeIfPresent(String.self, forKey: .content) ?? ""
        self.thinkingText = try container.decodeIfPresent(String.self, forKey: .thinkingText) ?? ""
        self.toolActivities = try container.decodeIfPresent([ChatToolActivity].self, forKey: .toolActivities) ?? []
        self.createdAt = try container.decodeIfPresent(Date.self, forKey: .createdAt) ?? Date()
        self.isStreaming = try container.decodeIfPresent(Bool.self, forKey: .isStreaming) ?? false
        self.phaseLabel = try container.decodeIfPresent(String.self, forKey: .phaseLabel)
        self.activeTool = try container.decodeIfPresent(String.self, forKey: .activeTool)
        self.canStop = try container.decodeIfPresent(Bool.self, forKey: .canStop) ?? false
        self.attachmentNames = try container.decodeIfPresent([String].self, forKey: .attachmentNames) ?? []
    }
}

/// Summary returned by `/api/v1/system/health` or embedded in `/api/mobile/bootstrap`.
public struct ServerHealthSummary: Codable, Sendable, Equatable {
    public let status: String
    public let version: String
    public let startedAt: String?
    public let schedulerRunning: Bool
    public let spendTodayUsd: Double?
    public let activeDevices: Int?

    enum CodingKeys: String, CodingKey {
        case status
        case version
        case startedAt = "started_at"
        case scheduler
        case schedulerRunning = "scheduler_running"
        case spendTodayUsd = "spend_today_usd"
        case activeDevices = "active_devices"
    }

    private struct SchedulerHealth: Decodable {
        let running: Bool
    }

    public init(
        status: String = "ok",
        version: String = "",
        startedAt: String? = nil,
        schedulerRunning: Bool = true,
        spendTodayUsd: Double? = nil,
        activeDevices: Int? = nil
    ) {
        self.status = status
        self.version = version
        self.startedAt = startedAt
        self.schedulerRunning = schedulerRunning
        self.spendTodayUsd = spendTodayUsd
        self.activeDevices = activeDevices
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.status = try container.decodeIfPresent(String.self, forKey: .status) ?? "ok"
        self.version = try container.decodeIfPresent(String.self, forKey: .version) ?? ""
        self.startedAt = try container.decodeIfPresent(String.self, forKey: .startedAt)
        if let nested = try? container.decodeIfPresent(SchedulerHealth.self, forKey: .scheduler) {
            self.schedulerRunning = nested.running
        } else {
            self.schedulerRunning = try container.decodeIfPresent(Bool.self, forKey: .schedulerRunning) ?? true
        }
        self.spendTodayUsd = try container.decodeIfPresent(Double.self, forKey: .spendTodayUsd)
        self.activeDevices = try container.decodeIfPresent(Int.self, forKey: .activeDevices)
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(status, forKey: .status)
        try container.encode(version, forKey: .version)
        try container.encodeIfPresent(startedAt, forKey: .startedAt)
        try container.encode(schedulerRunning, forKey: .schedulerRunning)
        try container.encodeIfPresent(spendTodayUsd, forKey: .spendTodayUsd)
        try container.encodeIfPresent(activeDevices, forKey: .activeDevices)
    }
}

// MARK: - Operator Chat & Gate Wire DTOs

public struct ChatSendResponse: Codable, Sendable, Equatable {
    public let correlationId: String

    enum CodingKeys: String, CodingKey {
        case correlationId = "correlation_id"
    }

    public init(correlationId: String) {
        self.correlationId = correlationId
    }
}

public struct GateReplyResponse: Codable, Sendable, Equatable {
    public let taskId: String
    public let delivered: String

    enum CodingKeys: String, CodingKey {
        case taskId = "task_id"
        case delivered
    }

    public init(taskId: String, delivered: String) {
        self.taskId = taskId
        self.delivered = delivered
    }
}

public struct ClientRequestDecisionResponse: Codable, Sendable, Equatable {
    public let requestId: String
    public let state: String

    enum CodingKeys: String, CodingKey {
        case requestId = "request_id"
        case state
    }

    public init(requestId: String, state: String) {
        self.requestId = requestId
        self.state = state
    }
}

public struct ChatHistoryMessage: Codable, Sendable, Equatable {
    public let messageId: String
    public let role: String
    public let content: String
    public let createdAt: String

    enum CodingKeys: String, CodingKey {
        case messageId = "message_id"
        case role
        case content
        case text
        case createdAt = "created_at"
    }

    public init(messageId: String, role: String, content: String, createdAt: String) {
        self.messageId = messageId
        self.role = role
        self.content = content
        self.createdAt = createdAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.messageId = try container.decode(String.self, forKey: .messageId)
        self.role = try container.decode(String.self, forKey: .role)
        self.content = try container.decodeIfPresent(String.self, forKey: .content)
            ?? container.decodeIfPresent(String.self, forKey: .text)
            ?? ""
        self.createdAt = try container.decodeIfPresent(String.self, forKey: .createdAt) ?? ""
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(messageId, forKey: .messageId)
        try container.encode(role, forKey: .role)
        try container.encode(content, forKey: .content)
        try container.encode(createdAt, forKey: .createdAt)
    }
}

public struct ChatHistoryResponse: Codable, Sendable, Equatable {
    public let messages: [ChatHistoryMessage]
    public let hasMore: Bool
    public let nextBefore: String?

    enum CodingKeys: String, CodingKey {
        case messages
        case hasMore = "has_more"
        case nextBefore = "next_before"
    }

    public init(messages: [ChatHistoryMessage], hasMore: Bool = false, nextBefore: String? = nil) {
        self.messages = messages
        self.hasMore = hasMore
        self.nextBefore = nextBefore
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.messages = try container.decodeIfPresent([ChatHistoryMessage].self, forKey: .messages) ?? []
        self.hasMore = try container.decodeIfPresent(Bool.self, forKey: .hasMore) ?? false
        self.nextBefore = try container.decodeIfPresent(String.self, forKey: .nextBefore)
    }
}

// MARK: - M3 Managers, Sessions & Delivery Modes

public enum ChatDeliveryMode: String, Codable, Sendable, Equatable {
    case queue
    case steer
}

public struct ManagerRuntimeState: Codable, Sendable, Equatable {
    public let running: Bool
    public let busy: Bool
    public let healthy: Bool
    public let sync: String?

    public init(running: Bool = true, busy: Bool = false, healthy: Bool = true, sync: String? = "ok") {
        self.running = running
        self.busy = busy
        self.healthy = healthy
        self.sync = sync
    }
}

public struct ManagerSpendSummary: Codable, Sendable, Equatable {
    public let todayUsd: Double
    public let last7dUsd: Double
    public let runsToday: Int

    enum CodingKeys: String, CodingKey {
        case todayUsd = "today_usd"
        case last7dUsd = "last_7d_usd"
        case runsToday = "runs_today"
    }

    public init(todayUsd: Double = 0, last7dUsd: Double = 0, runsToday: Int = 0) {
        self.todayUsd = todayUsd
        self.last7dUsd = last7dUsd
        self.runsToday = runsToday
    }
}

public struct ManagerInfo: Identifiable, Codable, Sendable, Equatable {
    public let id: String
    public let name: String
    public let description: String
    public let enabled: Bool
    public let builtin: Bool
    public let routingMode: String
    public let archived: Bool
    public let state: ManagerRuntimeState?
    public let spend: ManagerSpendSummary?

    enum CodingKeys: String, CodingKey {
        case id
        case name
        case description
        case enabled
        case builtin
        case routingMode = "routing_mode"
        case archived
        case state
        case spend
    }

    public var isFrontDeskSecretary: Bool {
        id == "manager" || routingMode == "global"
    }

    public var isBackOfficeEmployee: Bool {
        !isFrontDeskSecretary
    }

    public var isActiveForSelection: Bool {
        enabled && !archived
    }

    public init(
        id: String,
        name: String,
        description: String = "",
        enabled: Bool = true,
        builtin: Bool = false,
        routingMode: String = "global",
        state: ManagerRuntimeState? = nil,
        spend: ManagerSpendSummary? = nil,
        archived: Bool = false
    ) {
        self.id = id
        self.name = name
        self.description = description
        self.enabled = enabled
        self.builtin = builtin
        self.routingMode = routingMode
        self.archived = archived
        self.state = state
        self.spend = spend
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.id = try container.decode(String.self, forKey: .id)
        self.name = try container.decodeIfPresent(String.self, forKey: .name) ?? id
        self.description = try container.decodeIfPresent(String.self, forKey: .description) ?? ""
        self.enabled = try container.decodeIfPresent(Bool.self, forKey: .enabled) ?? true
        self.builtin = try container.decodeIfPresent(Bool.self, forKey: .builtin) ?? false
        self.routingMode = try container.decodeIfPresent(String.self, forKey: .routingMode) ?? "global"
        self.archived = try container.decodeIfPresent(Bool.self, forKey: .archived) ?? false
        self.state = try container.decodeIfPresent(ManagerRuntimeState.self, forKey: .state)
        self.spend = try container.decodeIfPresent(ManagerSpendSummary.self, forKey: .spend)
    }
}

public struct ManagerListResponse: Codable, Sendable, Equatable {
    public let managers: [ManagerInfo]
    public let maxEnabled: Int

    enum CodingKeys: String, CodingKey {
        case managers
        case maxEnabled = "max_enabled"
    }

    public init(managers: [ManagerInfo], maxEnabled: Int = 10) {
        self.managers = managers
        self.maxEnabled = maxEnabled
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.managers = try container.decodeIfPresent([ManagerInfo].self, forKey: .managers) ?? []
        self.maxEnabled = try container.decodeIfPresent(Int.self, forKey: .maxEnabled) ?? 10
    }
}

public struct ManagerSessionInfo: Identifiable, Codable, Sendable, Equatable {
    public var id: String { sessionId ?? key }

    public let key: String
    public let kind: String
    public let name: String
    public let sessionId: String?
    public let state: String?
    public let resident: Bool
    public let lastActiveAt: String?
    public let costUsd: Double?
    public let retired: Bool
    public let profileId: String?
    public let taskId: String?
    public let taskStatus: String?
    public let coordinatorMode: String?
    public let activeWorkerCount: Int?
    public let totalWorkerCount: Int?

    enum CodingKeys: String, CodingKey {
        case key
        case kind
        case name
        case sessionId = "session_id"
        case state
        case resident
        case lastActiveAt = "last_active_at"
        case costUsd = "cost_usd"
        case retired
        case profileId = "profile_id"
        case taskId = "task_id"
        case taskStatus = "task_status"
        case coordinatorMode = "coordinator_mode"
        case activeWorkerCount = "active_worker_count"
        case totalWorkerCount = "total_worker_count"
    }

    public var isArchived: Bool {
        state == "archived" || retired
    }

    /// True when this session represents a Bot per-task session (`kind == "task"`).
    public var isTaskSession: Bool {
        kind == "task" || key.hasPrefix("task:")
    }

    /// True when this session can be safely selected in the mobile/web operator chat switcher
    /// (excludes non-web channel threads like `group:*` / `dm:*` that lack a web `sessionId`).
    public var isSelectableOperatorSession: Bool {
        if let sid = sessionId?.trimmingCharacters(in: .whitespacesAndNewlines), !sid.isEmpty {
            return true
        }
        if key.hasPrefix("group:") || key.hasPrefix("dm:") {
            return false
        }
        return kind == "operator" || kind == "main" || kind == "task"
    }

    public init(
        key: String,
        kind: String = "operator",
        name: String,
        sessionId: String? = nil,
        state: String? = "active",
        resident: Bool = false,
        lastActiveAt: String? = nil,
        costUsd: Double? = nil,
        retired: Bool = false,
        profileId: String? = nil,
        taskId: String? = nil,
        taskStatus: String? = nil,
        coordinatorMode: String? = nil,
        activeWorkerCount: Int? = nil,
        totalWorkerCount: Int? = nil
    ) {
        self.key = key
        self.kind = kind
        self.name = name
        self.sessionId = sessionId
        self.state = state
        self.resident = resident
        self.lastActiveAt = lastActiveAt
        self.costUsd = costUsd
        self.retired = retired
        self.profileId = profileId
        self.taskId = taskId
        self.taskStatus = taskStatus
        self.coordinatorMode = coordinatorMode
        self.activeWorkerCount = activeWorkerCount
        self.totalWorkerCount = totalWorkerCount
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.key = try container.decode(String.self, forKey: .key)
        self.kind = try container.decodeIfPresent(String.self, forKey: .kind) ?? "operator"
        self.name = try container.decodeIfPresent(String.self, forKey: .name) ?? key
        self.sessionId = try container.decodeIfPresent(String.self, forKey: .sessionId)
        self.state = try container.decodeIfPresent(String.self, forKey: .state)
        self.resident = try container.decodeIfPresent(Bool.self, forKey: .resident) ?? false
        self.lastActiveAt = try container.decodeIfPresent(String.self, forKey: .lastActiveAt)
        self.costUsd = try container.decodeIfPresent(Double.self, forKey: .costUsd)
        self.retired = try container.decodeIfPresent(Bool.self, forKey: .retired) ?? false
        self.profileId = try container.decodeIfPresent(String.self, forKey: .profileId)
        self.taskId = try container.decodeIfPresent(String.self, forKey: .taskId)
        self.taskStatus = try container.decodeIfPresent(String.self, forKey: .taskStatus)
        self.coordinatorMode = try container.decodeIfPresent(String.self, forKey: .coordinatorMode)
        self.activeWorkerCount = try container.decodeIfPresent(Int.self, forKey: .activeWorkerCount)
        self.totalWorkerCount = try container.decodeIfPresent(Int.self, forKey: .totalWorkerCount)
    }
}

public struct ManagerSessionListResponse: Codable, Sendable, Equatable {
    public let routingEnabled: Bool
    public let sessions: [ManagerSessionInfo]

    enum CodingKeys: String, CodingKey {
        case routingEnabled = "routing_enabled"
        case sessions
    }

    public init(routingEnabled: Bool = true, sessions: [ManagerSessionInfo] = []) {
        self.routingEnabled = routingEnabled
        self.sessions = sessions
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.routingEnabled = try container.decodeIfPresent(Bool.self, forKey: .routingEnabled) ?? true
        self.sessions = try container.decodeIfPresent([ManagerSessionInfo].self, forKey: .sessions) ?? []
    }
}

public struct ForkSessionResponse: Codable, Sendable, Equatable {
    public let sessionId: String
    public let manager: String
    public let sourceSessionId: String
    public let copiedCount: Int
    public let title: String

    enum CodingKeys: String, CodingKey {
        case sessionId = "session_id"
        case manager
        case sourceSessionId = "source_session_id"
        case copiedCount = "copied_count"
        case title
    }

    public init(
        sessionId: String,
        manager: String = "manager",
        sourceSessionId: String,
        copiedCount: Int = 0,
        title: String
    ) {
        self.sessionId = sessionId
        self.manager = manager
        self.sourceSessionId = sourceSessionId
        self.copiedCount = copiedCount
        self.title = title
    }
}

// MARK: - M3 Task Workspace (Diff, Files, Git & PR)

public struct TaskDiffFile: Identifiable, Codable, Sendable, Equatable {
    public var id: String { path }

    public let path: String
    public let status: String
    public let oldPath: String?
    public let binary: Bool
    public let truncated: Bool
    public let additions: Int
    public let deletions: Int
    public let patch: String

    enum CodingKeys: String, CodingKey {
        case path
        case status
        case oldPath = "old_path"
        case binary
        case truncated
        case additions
        case deletions
        case patch
    }

    public init(
        path: String,
        status: String = "modified",
        oldPath: String? = nil,
        binary: Bool = false,
        truncated: Bool = false,
        additions: Int = 0,
        deletions: Int = 0,
        patch: String = ""
    ) {
        self.path = path
        self.status = status
        self.oldPath = oldPath
        self.binary = binary
        self.truncated = truncated
        self.additions = additions
        self.deletions = deletions
        self.patch = patch
    }
}

public struct TaskDiffResponse: Codable, Sendable, Equatable {
    public let taskId: String
    public let kind: String
    public let scope: String?
    public let files: [TaskDiffFile]
    public let truncated: Bool
    public let reason: String?

    enum CodingKeys: String, CodingKey {
        case taskId = "task_id"
        case kind
        case scope
        case files
        case truncated
        case reason
    }

    public init(
        taskId: String,
        kind: String = "ok",
        scope: String? = "task_branch",
        files: [TaskDiffFile] = [],
        truncated: Bool = false,
        reason: String? = nil
    ) {
        self.taskId = taskId
        self.kind = kind
        self.scope = scope
        self.files = files
        self.truncated = truncated
        self.reason = reason
    }
}

public struct TaskFileEntry: Identifiable, Codable, Sendable, Equatable {
    public var id: String { path }

    public let path: String
    public let kind: String
    public let size: Int

    public var isDirectory: Bool { kind == "dir" }

    public init(path: String, kind: String = "file", size: Int = 0) {
        self.path = path
        self.kind = kind
        self.size = size
    }
}

public struct TaskFilesListResponse: Codable, Sendable, Equatable {
    public let taskId: String
    public let kind: String
    public let entries: [TaskFileEntry]
    public let truncated: Bool
    public let reason: String?

    enum CodingKeys: String, CodingKey {
        case taskId = "task_id"
        case kind
        case entries
        case truncated
        case reason
    }

    public init(
        taskId: String,
        kind: String = "ok",
        entries: [TaskFileEntry] = [],
        truncated: Bool = false,
        reason: String? = nil
    ) {
        self.taskId = taskId
        self.kind = kind
        self.entries = entries
        self.truncated = truncated
        self.reason = reason
    }
}

public struct TaskFileContentResponse: Codable, Sendable, Equatable {
    public let taskId: String
    public let kind: String
    public let path: String
    public let encoding: String?
    public let mimeType: String?
    public let content: String
    public let size: Int
    public let truncated: Bool
    public let binary: Bool
    public let sha256: String?
    public let reason: String?

    enum CodingKeys: String, CodingKey {
        case taskId = "task_id"
        case kind
        case path
        case encoding
        case mimeType = "mime_type"
        case content
        case size
        case truncated
        case binary
        case sha256
        case reason
    }

    public init(
        taskId: String,
        kind: String = "ok",
        path: String,
        encoding: String? = "utf-8",
        mimeType: String? = "text/plain",
        content: String = "",
        size: Int = 0,
        truncated: Bool = false,
        binary: Bool = false,
        sha256: String? = nil,
        reason: String? = nil
    ) {
        self.taskId = taskId
        self.kind = kind
        self.path = path
        self.encoding = encoding
        self.mimeType = mimeType
        self.content = content
        self.size = size
        self.truncated = truncated
        self.binary = binary
        self.sha256 = sha256
        self.reason = reason
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.taskId = try container.decode(String.self, forKey: .taskId)
        self.kind = try container.decodeIfPresent(String.self, forKey: .kind) ?? "ok"
        self.path = try container.decode(String.self, forKey: .path)
        self.encoding = try container.decodeIfPresent(String.self, forKey: .encoding)
        self.mimeType = try container.decodeIfPresent(String.self, forKey: .mimeType)
        self.content = try container.decodeIfPresent(String.self, forKey: .content) ?? ""
        self.size = try container.decodeIfPresent(Int.self, forKey: .size) ?? 0
        self.truncated = try container.decodeIfPresent(Bool.self, forKey: .truncated) ?? false
        self.binary = try container.decodeIfPresent(Bool.self, forKey: .binary) ?? false
        self.sha256 = try container.decodeIfPresent(String.self, forKey: .sha256)
        self.reason = try container.decodeIfPresent(String.self, forKey: .reason)
    }
}

/// Response from `POST /api/v1/tasks/file_write` after an optimistic-lock file save.
public struct TaskFileWriteResponse: Codable, Sendable, Equatable {
    public let path: String
    public let sha256: String
    public let bytesWritten: Int

    enum CodingKeys: String, CodingKey {
        case path
        case sha256
        case bytesWritten = "bytes_written"
    }

    public init(path: String, sha256: String, bytesWritten: Int) {
        self.path = path
        self.sha256 = sha256
        self.bytesWritten = bytesWritten
    }
}

/// Response from `POST /api/v1/ops/task_instruct` when dispatching line-level diff instructions.
public struct TaskInstructResponse: Codable, Sendable, Equatable {
    public let taskId: String
    public let supplementId: String?
    public let note: String?

    enum CodingKeys: String, CodingKey {
        case taskId = "task_id"
        case supplementId = "supplement_id"
        case note
    }

    public init(taskId: String, supplementId: String? = nil, note: String? = nil) {
        self.taskId = taskId
        self.supplementId = supplementId
        self.note = note
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.taskId = try container.decode(String.self, forKey: .taskId)
        if let strId = try? container.decodeIfPresent(String.self, forKey: .supplementId) {
            self.supplementId = strId
        } else if let intId = try? container.decodeIfPresent(Int64.self, forKey: .supplementId) {
            self.supplementId = String(intId)
        } else {
            self.supplementId = nil
        }
        self.note = try container.decodeIfPresent(String.self, forKey: .note)
    }
}

public struct TaskGitFile: Identifiable, Codable, Sendable, Equatable {
    public var id: String { "\(staged ? "s" : "u"):\(path)" }

    public let path: String
    public let status: String
    public let staged: Bool

    public init(path: String, status: String = "modified", staged: Bool = false) {
        self.path = path
        self.status = status
        self.staged = staged
    }
}

public struct TaskGitCommit: Identifiable, Codable, Sendable, Equatable {
    public var id: String { sha }

    public let sha: String
    public let subject: String
    public let author: String
    public let at: String

    public init(sha: String, subject: String, author: String = "", at: String = "") {
        self.sha = sha
        self.subject = subject
        self.author = author
        self.at = at
    }
}

public struct TaskGitStatusResponse: Codable, Sendable, Equatable {
    public let taskId: String
    public let kind: String
    public let branch: String?
    public let baseBranch: String?
    public let ahead: Int
    public let behind: Int
    public let files: [TaskGitFile]
    public let commits: [TaskGitCommit]
    public let reason: String?

    enum CodingKeys: String, CodingKey {
        case taskId = "task_id"
        case kind
        case branch
        case baseBranch = "base_branch"
        case ahead
        case behind
        case files
        case commits
        case reason
    }

    public init(
        taskId: String,
        kind: String = "ok",
        branch: String? = nil,
        baseBranch: String? = nil,
        ahead: Int = 0,
        behind: Int = 0,
        files: [TaskGitFile] = [],
        commits: [TaskGitCommit] = [],
        reason: String? = nil
    ) {
        self.taskId = taskId
        self.kind = kind
        self.branch = branch
        self.baseBranch = baseBranch
        self.ahead = ahead
        self.behind = behind
        self.files = files
        self.commits = commits
        self.reason = reason
    }
}

public struct TaskPRInfo: Codable, Sendable, Equatable {
    public let number: Int
    public let url: String
    public let title: String
    public let state: String
    public let mergeStateStatus: String?
    public let headRef: String
    public let baseRef: String

    enum CodingKeys: String, CodingKey {
        case number
        case url
        case title
        case state
        case mergeStateStatus = "merge_state_status"
        case headRef = "head_ref"
        case baseRef = "base_ref"
    }

    public init(
        number: Int,
        url: String,
        title: String,
        state: String = "OPEN",
        mergeStateStatus: String? = nil,
        headRef: String = "",
        baseRef: String = "main"
    ) {
        self.number = number
        self.url = url
        self.title = title
        self.state = state
        self.mergeStateStatus = mergeStateStatus
        self.headRef = headRef
        self.baseRef = baseRef
    }
}

public struct TaskPRCheck: Identifiable, Codable, Sendable, Equatable {
    public var id: String { "\(name):\(state)" }

    public let name: String
    public let state: String
    public let bucket: String
    public let link: String?
    public let description: String
    public let logSnippet: String?

    enum CodingKeys: String, CodingKey {
        case name
        case state
        case bucket
        case link
        case description
        case logSnippet = "log_snippet"
    }

    public var isFailing: Bool { bucket == "fail" }

    public init(
        name: String,
        state: String = "SUCCESS",
        bucket: String = "pass",
        link: String? = nil,
        description: String = "",
        logSnippet: String? = nil
    ) {
        self.name = name
        self.state = state
        self.bucket = bucket
        self.link = link
        self.description = description
        self.logSnippet = logSnippet
    }
}

public struct TaskPRReviewComment: Identifiable, Codable, Sendable, Equatable {
    public let id: String
    public let author: String
    public let body: String
    public let path: String?
    public let line: Int?
    public let state: String?
    public let url: String?
    public let createdAt: String?
    public let resolved: Bool

    enum CodingKeys: String, CodingKey {
        case id
        case author
        case body
        case path
        case line
        case state
        case url
        case createdAt = "created_at"
        case resolved
    }

    public init(
        id: String,
        author: String,
        body: String,
        path: String? = nil,
        line: Int? = nil,
        state: String? = nil,
        url: String? = nil,
        createdAt: String? = nil,
        resolved: Bool = false
    ) {
        self.id = id
        self.author = author
        self.body = body
        self.path = path
        self.line = line
        self.state = state
        self.url = url
        self.createdAt = createdAt
        self.resolved = resolved
    }
}

public struct TaskPRStatusResponse: Codable, Sendable, Equatable {
    public let taskId: String
    public let kind: String
    public let pr: TaskPRInfo?
    public let checks: [TaskPRCheck]
    public let reviewComments: [TaskPRReviewComment]
    public let reason: String?

    enum CodingKeys: String, CodingKey {
        case taskId = "task_id"
        case kind
        case pr
        case checks
        case reviewComments = "review_comments"
        case reason
    }

    public var failingChecks: [TaskPRCheck] {
        checks.filter(\.isFailing)
    }

    public init(
        taskId: String,
        kind: String = "ok",
        pr: TaskPRInfo? = nil,
        checks: [TaskPRCheck] = [],
        reviewComments: [TaskPRReviewComment] = [],
        reason: String? = nil
    ) {
        self.taskId = taskId
        self.kind = kind
        self.pr = pr
        self.checks = checks
        self.reviewComments = reviewComments
        self.reason = reason
    }
}

// MARK: - M3 Mode C Desktop Approvals, Cost Holds & Test Push

public enum DesktopApprovalScope: String, Codable, Sendable, Equatable {
    case once
    case session
}

public struct DesktopGrantRequest: Identifiable, Codable, Sendable, Equatable {
    public var id: String { grantRequestId }

    public let grantRequestId: String
    public let bundleId: String
    public let scope: String
    public let ownerKey: String
    public let expiresAt: Double

    enum CodingKeys: String, CodingKey {
        case grantRequestId = "grant_request_id"
        case bundleId = "bundle_id"
        case scope
        case ownerKey = "owner_key"
        case expiresAt = "expires_at"
    }

    public init(
        grantRequestId: String,
        bundleId: String,
        scope: String = "session",
        ownerKey: String = "",
        expiresAt: Double = 0
    ) {
        self.grantRequestId = grantRequestId
        self.bundleId = bundleId
        self.scope = scope
        self.ownerKey = ownerKey
        self.expiresAt = expiresAt
    }
}

public struct DesktopActionConfirmation: Identifiable, Codable, Sendable, Equatable {
    public var id: String { confirmationId }

    public let confirmationId: String
    public let bindingHash: String
    public let effect: String
    public let bundleId: String
    public let ref: String?
    public let role: String?
    public let isSecure: Bool
    public let requiresForeground: Bool
    public let modelStatedPurpose: String?
    public let ownerKey: String
    public let expiresAt: Double

    enum CodingKeys: String, CodingKey {
        case confirmationId = "confirmation_id"
        case bindingHash = "binding_hash"
        case effect
        case bundleId = "bundle_id"
        case ref
        case role
        case isSecure = "is_secure"
        case requiresForeground = "requires_foreground"
        case modelStatedPurpose = "model_stated_purpose"
        case ownerKey = "owner_key"
        case expiresAt = "expires_at"
    }

    public init(
        confirmationId: String,
        bindingHash: String = "",
        effect: String = "action",
        bundleId: String,
        ref: String? = nil,
        role: String? = nil,
        isSecure: Bool = false,
        requiresForeground: Bool = false,
        modelStatedPurpose: String? = nil,
        ownerKey: String = "",
        expiresAt: Double = 0
    ) {
        self.confirmationId = confirmationId
        self.bindingHash = bindingHash
        self.effect = effect
        self.bundleId = bundleId
        self.ref = ref
        self.role = role
        self.isSecure = isSecure
        self.requiresForeground = requiresForeground
        self.modelStatedPurpose = modelStatedPurpose
        self.ownerKey = ownerKey
        self.expiresAt = expiresAt
    }
}

/// Unified Mode C Desktop Approval item displayed in InboxView (covers both app grants and bound action confirmations).
public struct DesktopApprovalItem: Identifiable, Codable, Sendable, Equatable {
    public let id: String
    public let kind: String // "grant" | "action"
    public let bundleId: String
    public let title: String
    public let detail: String
    public let scope: String?
    public let bindingHash: String?
    public let requiresForeground: Bool
    public let isSecure: Bool
    public let expiresAt: Double

    public init(
        id: String,
        kind: String,
        bundleId: String,
        title: String,
        detail: String = "",
        scope: String? = nil,
        bindingHash: String? = nil,
        requiresForeground: Bool = false,
        isSecure: Bool = false,
        expiresAt: Double = 0
    ) {
        self.id = id
        self.kind = kind
        self.bundleId = bundleId
        self.title = title
        self.detail = detail
        self.scope = scope
        self.bindingHash = bindingHash
        self.requiresForeground = requiresForeground
        self.isSecure = isSecure
        self.expiresAt = expiresAt
    }

    public init(grant: DesktopGrantRequest) {
        self.init(
            id: grant.grantRequestId,
            kind: "grant",
            bundleId: grant.bundleId,
            title: "Desktop Access · \(grant.bundleId)",
            detail: "Requested scope: \(grant.scope)",
            scope: grant.scope,
            bindingHash: nil,
            requiresForeground: false,
            isSecure: false,
            expiresAt: grant.expiresAt
        )
    }

    public init(confirmation: DesktopActionConfirmation) {
        let targetHint = [confirmation.role, confirmation.ref].compactMap { $0 }.joined(separator: " ")
        let detail = confirmation.modelStatedPurpose ?? (targetHint.isEmpty ? confirmation.effect : targetHint)
        self.init(
            id: confirmation.confirmationId,
            kind: "action",
            bundleId: confirmation.bundleId,
            title: "\(confirmation.effect.capitalized) · \(confirmation.bundleId)",
            detail: detail,
            scope: "once",
            bindingHash: confirmation.bindingHash,
            requiresForeground: confirmation.requiresForeground,
            isSecure: confirmation.isSecure,
            expiresAt: confirmation.expiresAt
        )
    }
}

public struct DesktopPendingResponse: Codable, Sendable, Equatable {
    public let grants: [DesktopGrantRequest]
    public let confirmations: [DesktopActionConfirmation]

    public var items: [DesktopApprovalItem] {
        grants.map(DesktopApprovalItem.init(grant:)) + confirmations.map(DesktopApprovalItem.init(confirmation:))
    }

    public init(grants: [DesktopGrantRequest] = [], confirmations: [DesktopActionConfirmation] = []) {
        self.grants = grants
        self.confirmations = confirmations
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.grants = try container.decodeIfPresent([DesktopGrantRequest].self, forKey: .grants) ?? []
        self.confirmations = try container.decodeIfPresent([DesktopActionConfirmation].self, forKey: .confirmations) ?? []
    }
}

public struct DesktopApprovalDecisionResponse: Codable, Sendable, Equatable {
    public let status: String
    public let code: String?
    public let message: String?
    public let approvedByOperator: Bool?
    public let confirmed: Bool?

    enum CodingKeys: String, CodingKey {
        case status
        case code
        case message
        case approvedByOperator = "approved_by_operator"
        case confirmed
    }

    public init(
        status: String = "ok",
        code: String? = nil,
        message: String? = nil,
        approvedByOperator: Bool? = true,
        confirmed: Bool? = true
    ) {
        self.status = status
        self.code = code
        self.message = message
        self.approvedByOperator = approvedByOperator
        self.confirmed = confirmed
    }
}

public struct CostHoldItem: Identifiable, Codable, Sendable, Equatable {
    public var id: String { String(holdId) }

    public let holdId: Int
    public let scope: String
    public let scopeRef: String
    public let currency: String?
    public let limitUsd: Double?
    public let spentUsd: Double?
    public let reason: String
    public let state: String
    public let taskIds: [String]
    public let createdAt: String

    enum CodingKeys: String, CodingKey {
        case holdId = "id"
        case scope
        case scopeRef = "scope_ref"
        case currency
        case limitUsd = "limit_usd"
        case spentUsd = "spent_usd"
        case reason
        case state
        case taskIds = "task_ids"
        case createdAt = "created_at"
    }

    public init(
        holdId: Int,
        scope: String = "task",
        scopeRef: String,
        currency: String? = "USD",
        limitUsd: Double? = nil,
        spentUsd: Double? = nil,
        reason: String = "cap",
        state: String = "pending",
        taskIds: [String] = [],
        createdAt: String = ""
    ) {
        self.holdId = holdId
        self.scope = scope
        self.scopeRef = scopeRef
        self.currency = currency
        self.limitUsd = limitUsd
        self.spentUsd = spentUsd
        self.reason = reason
        self.state = state
        self.taskIds = taskIds
        self.createdAt = createdAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.holdId = try container.decode(Int.self, forKey: .holdId)
        self.scope = try container.decodeIfPresent(String.self, forKey: .scope) ?? "task"
        self.scopeRef = try container.decodeIfPresent(String.self, forKey: .scopeRef) ?? ""
        self.currency = try container.decodeIfPresent(String.self, forKey: .currency)
        self.limitUsd = try container.decodeIfPresent(Double.self, forKey: .limitUsd)
        self.spentUsd = try container.decodeIfPresent(Double.self, forKey: .spentUsd)
        self.reason = try container.decodeIfPresent(String.self, forKey: .reason) ?? "cap"
        self.state = try container.decodeIfPresent(String.self, forKey: .state) ?? "pending"
        self.taskIds = try container.decodeIfPresent([String].self, forKey: .taskIds) ?? []
        self.createdAt = try container.decodeIfPresent(String.self, forKey: .createdAt) ?? ""
    }
}

public struct CostHoldsListResponse: Codable, Sendable, Equatable {
    public let holds: [CostHoldItem]

    public init(holds: [CostHoldItem] = []) {
        self.holds = holds
    }
}

public struct TestPushItemResult: Identifiable, Codable, Sendable, Equatable {
    public var id: String { deviceId }

    public let deviceId: String
    public let status: String
    public let apnsStatus: Int?
    public let errorCode: String
    public let tokenCleared: Bool

    enum CodingKeys: String, CodingKey {
        case deviceId = "device_id"
        case status
        case apnsStatus = "apns_status"
        case errorCode = "error_code"
        case tokenCleared = "token_cleared"
    }

    public init(
        deviceId: String,
        status: String,
        apnsStatus: Int? = nil,
        errorCode: String = "",
        tokenCleared: Bool = false
    ) {
        self.deviceId = deviceId
        self.status = status
        self.apnsStatus = apnsStatus
        self.errorCode = errorCode
        self.tokenCleared = tokenCleared
    }
}

public struct TestPushResponse: Codable, Sendable, Equatable {
    public let dryRun: Bool
    public let attempted: Int
    public let sent: Int
    public let failed: Int
    public let skipped: Int
    public let results: [TestPushItemResult]

    enum CodingKeys: String, CodingKey {
        case dryRun = "dry_run"
        case attempted
        case sent
        case failed
        case skipped
        case results
    }

    public init(
        dryRun: Bool = false,
        attempted: Int = 0,
        sent: Int = 0,
        failed: Int = 0,
        skipped: Int = 0,
        results: [TestPushItemResult] = []
    ) {
        self.dryRun = dryRun
        self.attempted = attempted
        self.sent = sent
        self.failed = failed
        self.skipped = skipped
        self.results = results
    }
}

// MARK: - APNs Deep-Link Routing

public enum PushNotificationDestination: Sendable, Equatable, Hashable {
    case gate(id: String)
    case workItem(id: String)
    case clientRequest(id: String)
    case desktopApproval(id: String)
    case task(id: String)
    case costHold(taskId: String)
    case dismiss(entityId: String)
    case managerChat
}

/// Deep-link route parsed from an APNs `userInfo` dictionary.
/// Supports multi-Looper targeting via `userInfo["looper"]["device_id"]`.
public struct PushNotificationRoute: Sendable, Equatable, Hashable {
    public let destination: PushNotificationDestination
    public let deviceId: String?
    public let eventKind: String?
    public let entityId: String?
    public let collapseId: String?

    public init(
        destination: PushNotificationDestination,
        deviceId: String? = nil,
        eventKind: String? = nil,
        entityId: String? = nil,
        collapseId: String? = nil
    ) {
        self.destination = destination
        self.deviceId = deviceId
        self.eventKind = eventKind
        self.entityId = entityId
        self.collapseId = collapseId
    }

    public static func gate(id: String, deviceId: String? = nil) -> PushNotificationRoute {
        PushNotificationRoute(destination: .gate(id: id), deviceId: deviceId, eventKind: "gate_opened", entityId: id)
    }

    public static func workItem(id: String, deviceId: String? = nil) -> PushNotificationRoute {
        PushNotificationRoute(destination: .workItem(id: id), deviceId: deviceId, eventKind: "work_item_needs_you", entityId: id)
    }

    public static func clientRequest(id: String, deviceId: String? = nil) -> PushNotificationRoute {
        PushNotificationRoute(destination: .clientRequest(id: id), deviceId: deviceId, eventKind: "client_confirm", entityId: id)
    }

    public static func desktopApproval(id: String, deviceId: String? = nil) -> PushNotificationRoute {
        PushNotificationRoute(destination: .desktopApproval(id: id), deviceId: deviceId, eventKind: "desktop_approval", entityId: id)
    }

    public static func dismiss(entityId: String, deviceId: String? = nil, collapseId: String? = nil) -> PushNotificationRoute {
        PushNotificationRoute(destination: .dismiss(entityId: entityId), deviceId: deviceId, eventKind: "dismiss", entityId: entityId, collapseId: collapseId)
    }

    public static func task(id: String, deviceId: String? = nil) -> PushNotificationRoute {
        PushNotificationRoute(destination: .task(id: id), deviceId: deviceId, eventKind: "task_completed", entityId: id)
    }

    public static func costHold(taskId: String, deviceId: String? = nil) -> PushNotificationRoute {
        PushNotificationRoute(destination: .costHold(taskId: taskId), deviceId: deviceId, eventKind: "cost_hold", entityId: taskId)
    }

    public static func managerChat(deviceId: String? = nil) -> PushNotificationRoute {
        PushNotificationRoute(destination: .managerChat, deviceId: deviceId)
    }

    /// Extracts the `looper` nested dictionary from an APNs `userInfo` payload, falling back to top-level keys.
    public static func extractLooperPayload(from userInfo: [AnyHashable: Any]) -> [AnyHashable: Any] {
        if let nested = userInfo["looper"] as? [AnyHashable: Any] {
            return nested
        }
        if let nested = userInfo["looper"] as? [String: Any] {
            return Dictionary(uniqueKeysWithValues: nested.map { (AnyHashable($0.key), $0.value) })
        }
        return userInfo
    }

    /// Parses APNs `userInfo`, checking `userInfo["looper"]` first and falling back to top-level keys.
    public static func parse(userInfo: [AnyHashable: Any]) -> PushNotificationRoute? {
        let payload = extractLooperPayload(from: userInfo)

        guard let rawKind = (payload["event_kind"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines),
              !rawKind.isEmpty else {
            return nil
        }

        let rawDeviceId = (payload["device_id"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
        let deviceId = (rawDeviceId?.isEmpty == false) ? rawDeviceId : nil

        let rawEntityId = (payload["entity_id"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
        let entityId = (rawEntityId?.isEmpty == false) ? rawEntityId : nil

        let rawCollapseId = (payload["apns-collapse-id"] as? String ?? payload["collapse_id"] as? String)?
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let collapseId = (rawCollapseId?.isEmpty == false) ? rawCollapseId : nil

        switch rawKind {
        case "gate_opened":
            guard let entityId else { return nil }
            return PushNotificationRoute(
                destination: .gate(id: entityId),
                deviceId: deviceId,
                eventKind: rawKind,
                entityId: entityId,
                collapseId: collapseId
            )
        case "work_item_needs_you", "work_item":
            guard let entityId else { return nil }
            return PushNotificationRoute(
                destination: .workItem(id: entityId),
                deviceId: deviceId,
                eventKind: rawKind,
                entityId: entityId,
                collapseId: collapseId
            )
        case "client_confirm":
            guard let entityId else { return nil }
            return PushNotificationRoute(
                destination: .clientRequest(id: entityId),
                deviceId: deviceId,
                eventKind: rawKind,
                entityId: entityId,
                collapseId: collapseId
            )
        case "desktop_approval":
            guard let entityId else { return nil }
            return PushNotificationRoute(
                destination: .desktopApproval(id: entityId),
                deviceId: deviceId,
                eventKind: rawKind,
                entityId: entityId,
                collapseId: collapseId
            )
        case "dismiss":
            let rawDismiss = (payload["dismiss_entity_id"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
            guard let dismissId = (rawDismiss?.isEmpty == false ? rawDismiss : entityId) else { return nil }
            return PushNotificationRoute(
                destination: .dismiss(entityId: dismissId),
                deviceId: deviceId,
                eventKind: rawKind,
                entityId: dismissId,
                collapseId: collapseId
            )
        case "task_completed":
            guard let entityId else { return nil }
            return PushNotificationRoute(
                destination: .task(id: entityId),
                deviceId: deviceId,
                eventKind: rawKind,
                entityId: entityId,
                collapseId: collapseId
            )
        case "cost_hold":
            guard let entityId else { return nil }
            return PushNotificationRoute(
                destination: .costHold(taskId: entityId),
                deviceId: deviceId,
                eventKind: rawKind,
                entityId: entityId,
                collapseId: collapseId
            )
        case "oncall_alert", "test", "manager_message":
            return PushNotificationRoute(
                destination: .managerChat,
                deviceId: deviceId,
                eventKind: rawKind,
                entityId: entityId,
                collapseId: collapseId
            )
        default:
            return PushNotificationRoute(
                destination: .managerChat,
                deviceId: deviceId,
                eventKind: rawKind,
                entityId: entityId,
                collapseId: collapseId
            )
        }
    }
}

// MARK: - M4 Lock-Screen Interactive Notification Categories & Actions

/// Canonical `UNNotificationCategory` identifiers registered by Looper iOS.
public enum NotificationCategoryID {
    public static let gateDecision = "GATE_DECISION"
    public static let desktopApproval = "DESKTOP_APPROVAL"
    /// Event-kind aliases emitted by APNs payloads.
    public static let gateOpenedAlias = "gate_opened"
    public static let desktopApprovalAlias = "desktop_approval"
    public static let clientConfirm = "client_confirm"
    public static let costHold = "cost_hold"
    public static let taskCompleted = "task_completed"
}

/// Canonical `UNNotificationAction` identifiers for Face ID-authenticated lock-screen approvals.
public enum NotificationActionID {
    public static let approveGate = "APPROVE_GATE"
    public static let rejectGate = "REJECT_GATE"
    public static let approveDesktopOnce = "APPROVE_DESKTOP_ONCE"
    public static let denyDesktop = "DENY_DESKTOP"
    public static let openInLooper = "LOOPER_OPEN"
}

/// Authenticated background decision parsed from an interactive lock-screen notification response.
public enum InteractiveNotificationDecision: Sendable, Equatable, Hashable {
    case approveGate(taskId: String, gate: String, deviceId: String?, entityId: String, agendaItem: String? = nil)
    case rejectGate(taskId: String, gate: String, deviceId: String?, entityId: String, agendaItem: String? = nil)
    case approveDesktopOnce(id: String, kind: String, bindingHash: String?, deviceId: String?)
    case denyDesktop(id: String, kind: String, bindingHash: String?, deviceId: String?)

    public var deviceId: String? {
        switch self {
        case .approveGate(_, _, let deviceId, _, _),
             .rejectGate(_, _, let deviceId, _, _),
             .approveDesktopOnce(_, _, _, let deviceId),
             .denyDesktop(_, _, _, let deviceId):
            return deviceId
        }
    }

    public var entityId: String {
        switch self {
        case .approveGate(_, _, _, let entityId, _),
             .rejectGate(_, _, _, let entityId, _):
            return entityId
        case .approveDesktopOnce(let id, _, _, _),
             .denyDesktop(let id, _, _, _):
            return id
        }
    }

    /// Parses a `UNNotificationResponse.actionIdentifier` and `userInfo` into an executable background decision.
    /// Returns `nil` for default taps, dismiss actions, or malformed payloads lacking required identifiers.
    public static func parse(
        actionIdentifier: String,
        userInfo: [AnyHashable: Any]
    ) -> InteractiveNotificationDecision? {
        let payload = PushNotificationRoute.extractLooperPayload(from: userInfo)
        let rawDeviceId = (payload["device_id"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
        let deviceId = (rawDeviceId?.isEmpty == false) ? rawDeviceId : nil

        switch actionIdentifier {
        case NotificationActionID.approveGate, NotificationActionID.rejectGate:
            guard let (taskId, gate, entityId) = extractGateTarget(from: payload) else {
                return nil
            }
            let rawAgendaItem = (payload["agenda_item"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
            let agendaItem = (rawAgendaItem?.isEmpty == false) ? rawAgendaItem : nil
            if actionIdentifier == NotificationActionID.approveGate {
                return .approveGate(taskId: taskId, gate: gate, deviceId: deviceId, entityId: entityId, agendaItem: agendaItem)
            }
            return .rejectGate(taskId: taskId, gate: gate, deviceId: deviceId, entityId: entityId, agendaItem: agendaItem)

        case NotificationActionID.approveDesktopOnce, NotificationActionID.denyDesktop:
            let rawId = (
                payload["entity_id"] as? String
                    ?? payload["confirmation_id"] as? String
                    ?? payload["grant_request_id"] as? String
            )?.trimmingCharacters(in: .whitespacesAndNewlines)
            guard let id = rawId, !id.isEmpty else {
                return nil
            }
            let rawKind = (payload["action_kind"] as? String ?? payload["kind"] as? String)?
                .trimmingCharacters(in: .whitespacesAndNewlines)
            let kind = (rawKind?.isEmpty == false) ? rawKind! : "action"
            let rawBinding = (payload["binding_hash"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
            let bindingHash = (rawBinding?.isEmpty == false) ? rawBinding : nil

            if actionIdentifier == NotificationActionID.approveDesktopOnce {
                return .approveDesktopOnce(id: id, kind: kind, bindingHash: bindingHash, deviceId: deviceId)
            }
            return .denyDesktop(id: id, kind: kind, bindingHash: bindingHash, deviceId: deviceId)

        default:
            return nil
        }
    }

    private static func extractGateTarget(from payload: [AnyHashable: Any]) -> (taskId: String, gate: String, entityId: String)? {
        let rawTaskId = (payload["task_id"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
        let rawStepKey = (payload["step_key"] as? String ?? payload["gate"] as? String)?
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let rawEntityId = (payload["entity_id"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)

        if let taskId = rawTaskId, !taskId.isEmpty, let stepKey = rawStepKey, !stepKey.isEmpty {
            let entityId = (rawEntityId?.isEmpty == false) ? rawEntityId! : "\(taskId):\(stepKey)"
            return (taskId, stepKey, entityId)
        }

        if let entityId = rawEntityId, !entityId.isEmpty {
            if let colonIndex = entityId.firstIndex(of: ":") {
                let taskPart = String(entityId[..<colonIndex]).trimmingCharacters(in: .whitespacesAndNewlines)
                let gatePart = String(entityId[entityId.index(after: colonIndex)...]).trimmingCharacters(in: .whitespacesAndNewlines)
                if !taskPart.isEmpty && !gatePart.isEmpty {
                    return (taskPart, gatePart, entityId)
                }
            }
            if let taskId = rawTaskId, !taskId.isEmpty {
                return (taskId, entityId, entityId)
            }
        }
        return nil
    }
}

// MARK: - M4 Share Extension Deep-Link Payload

/// Shared text and/or URL handed off from `LooperShareExtension` via `looper://share?text=...&url=...`.
public struct IncomingSharePayload: Identifiable, Sendable, Equatable {
    public let id: UUID
    public let text: String?
    public let url: URL?

    public init(id: UUID = UUID(), text: String? = nil, url: URL? = nil) {
        self.id = id
        let trimmedText = text?.trimmingCharacters(in: .whitespacesAndNewlines)
        self.text = (trimmedText?.isEmpty == false) ? trimmedText : nil
        self.url = url
    }

    /// Pre-filled draft text ready for the Manager Chat composer.
    public var composedDraft: String {
        switch (text, url?.absoluteString) {
        case (let text?, let urlString?):
            if text.contains(urlString) {
                return text
            }
            return "\(text)\n\(urlString)"
        case (let text?, nil):
            return text
        case (nil, let urlString?):
            return urlString
        case (nil, nil):
            return ""
        }
    }

    /// Parses a `looper://share?text=...&url=...` URL.
    public static func parse(url: URL) -> IncomingSharePayload? {
        guard let components = URLComponents(url: url, resolvingAgainstBaseURL: false),
              components.scheme?.lowercased() == "looper",
              components.host?.lowercased() == "share" else {
            return nil
        }
        let queryItems = components.queryItems ?? []
        let rawText = queryItems.first(where: { $0.name == "text" })?.value?
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let rawURL = queryItems.first(where: { $0.name == "url" })?.value?
            .trimmingCharacters(in: .whitespacesAndNewlines)

        let cleanedText = (rawText?.isEmpty == false) ? rawText : nil
        let parsedURL: URL? = (rawURL?.isEmpty == false) ? URL(string: rawURL!) : nil

        // If `url` was non-empty but could not parse as URL, preserve it as text.
        if cleanedText == nil && parsedURL == nil {
            if let fallback = rawURL, !fallback.isEmpty {
                return IncomingSharePayload(text: fallback, url: nil)
            }
            return nil
        }
        return IncomingSharePayload(text: cleanedText, url: parsedURL)
    }

    /// Builds a `looper://share?text=...&url=...` deep-link URL for handoff from the Share Extension.
    public static func buildDeeplinkURL(text: String?, url: String?, maxTextLength: Int = 4_000) -> URL? {
        let trimmedText = text?.trimmingCharacters(in: .whitespacesAndNewlines)
        let trimmedURL = url?.trimmingCharacters(in: .whitespacesAndNewlines)
        let hasText = trimmedText?.isEmpty == false
        let hasURL = trimmedURL?.isEmpty == false
        guard hasText || hasURL else { return nil }

        var components = URLComponents()
        components.scheme = "looper"
        components.host = "share"
        var items: [URLQueryItem] = []
        if let trimmedText, !trimmedText.isEmpty {
            let clipped = trimmedText.count > maxTextLength
                ? String(trimmedText.prefix(maxTextLength))
                : trimmedText
            items.append(URLQueryItem(name: "text", value: clipped))
        }
        if let trimmedURL, !trimmedURL.isEmpty {
            items.append(URLQueryItem(name: "url", value: trimmedURL))
        }
        components.queryItems = items
        return components.url
    }
}

// MARK: - M4 Ops Monitor (Provider Pool, Schedules & Webhooks)

public struct ProviderPoolCooldown: Identifiable, Codable, Sendable, Equatable {
    public var id: String { "\(quotaGroup):\(reason):\(cooldownUntil ?? "unknown")" }

    public let quotaGroup: String
    public let reason: String
    public let cooldownUntil: String?
    public let untilKnown: Bool
    public let backoffStep: Int

    enum CodingKeys: String, CodingKey {
        case quotaGroup = "quota_group"
        case reason
        case cooldownUntil = "cooldown_until"
        case untilKnown = "until_known"
        case backoffStep = "backoff_step"
    }

    public init(
        quotaGroup: String = "all",
        reason: String = "",
        cooldownUntil: String? = nil,
        untilKnown: Bool = false,
        backoffStep: Int = 0
    ) {
        self.quotaGroup = quotaGroup
        self.reason = reason
        self.cooldownUntil = cooldownUntil
        self.untilKnown = untilKnown
        self.backoffStep = backoffStep
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.quotaGroup = try container.decodeIfPresent(String.self, forKey: .quotaGroup) ?? "all"
        self.reason = try container.decodeIfPresent(String.self, forKey: .reason) ?? ""
        self.cooldownUntil = try container.decodeIfPresent(String.self, forKey: .cooldownUntil)
        self.untilKnown = try container.decodeIfPresent(Bool.self, forKey: .untilKnown) ?? false
        self.backoffStep = try container.decodeIfPresent(Int.self, forKey: .backoffStep) ?? 0
    }
}

public struct ProviderPoolWindow: Identifiable, Codable, Sendable, Equatable {
    public var id: String { "\(quotaGroup):\(windowName)" }

    public let windowName: String
    public let quotaGroup: String
    public let status: String
    public let utilization: Double?
    public let resetsAt: String?
    public let windowMinutes: Int?
    public let source: String
    public let observedAt: String?

    enum CodingKeys: String, CodingKey {
        case windowName = "window_name"
        case quotaGroup = "quota_group"
        case status
        case utilization
        case resetsAt = "resets_at"
        case windowMinutes = "window_minutes"
        case source
        case observedAt = "observed_at"
    }

    public init(
        windowName: String,
        quotaGroup: String = "all",
        status: String = "allowed",
        utilization: Double? = nil,
        resetsAt: String? = nil,
        windowMinutes: Int? = nil,
        source: String = "",
        observedAt: String? = nil
    ) {
        self.windowName = windowName
        self.quotaGroup = quotaGroup
        self.status = status
        self.utilization = utilization
        self.resetsAt = resetsAt
        self.windowMinutes = windowMinutes
        self.source = source
        self.observedAt = observedAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.windowName = try container.decodeIfPresent(String.self, forKey: .windowName) ?? "window"
        self.quotaGroup = try container.decodeIfPresent(String.self, forKey: .quotaGroup) ?? "all"
        self.status = try container.decodeIfPresent(String.self, forKey: .status) ?? "allowed"
        self.utilization = try container.decodeIfPresent(Double.self, forKey: .utilization)
        self.resetsAt = try container.decodeIfPresent(String.self, forKey: .resetsAt)
        self.windowMinutes = try container.decodeIfPresent(Int.self, forKey: .windowMinutes)
        self.source = try container.decodeIfPresent(String.self, forKey: .source) ?? ""
        self.observedAt = try container.decodeIfPresent(String.self, forKey: .observedAt)
    }
}

public struct ProviderPoolAccount: Identifiable, Codable, Sendable, Equatable {
    public var id: String { accountId }

    public let accountId: String
    public let providerId: String
    public let runtimeType: String
    public let label: String
    public let emailHint: String
    public let authSlot: String
    public let status: String
    public let priority: Int
    public let lastUsedAt: String?
    public let lastQuotaPolledAt: String?
    public let lastError: String
    public let createdAt: String?
    public let cooldowns: [ProviderPoolCooldown]
    public let windows: [ProviderPoolWindow]

    enum CodingKeys: String, CodingKey {
        case accountId = "account_id"
        case providerId = "provider_id"
        case runtimeType = "runtime_type"
        case label
        case emailHint = "email_hint"
        case authSlot = "auth_slot"
        case status
        case priority
        case lastUsedAt = "last_used_at"
        case lastQuotaPolledAt = "last_quota_polled_at"
        case lastError = "last_error"
        case createdAt = "created_at"
        case cooldowns
        case windows
    }

    public var isCoolingDown: Bool {
        !cooldowns.isEmpty
    }

    public var highestUtilization: Double? {
        windows.compactMap(\.utilization).max()
    }

    public var effectiveHealthLabel: String {
        if status != "active" {
            return status
        }
        if isCoolingDown {
            return "cooldown"
        }
        if windows.contains(where: { $0.status == "rejected" }) {
            return "throttled"
        }
        if windows.contains(where: { $0.status == "warning" }) {
            return "warning"
        }
        return "active"
    }

    public init(
        accountId: String,
        providerId: String,
        runtimeType: String = "claude-code",
        label: String,
        emailHint: String = "",
        authSlot: String = "default",
        status: String = "active",
        priority: Int = 100,
        lastUsedAt: String? = nil,
        lastQuotaPolledAt: String? = nil,
        lastError: String = "",
        createdAt: String? = nil,
        cooldowns: [ProviderPoolCooldown] = [],
        windows: [ProviderPoolWindow] = []
    ) {
        self.accountId = accountId
        self.providerId = providerId
        self.runtimeType = runtimeType
        self.label = label
        self.emailHint = emailHint
        self.authSlot = authSlot
        self.status = status
        self.priority = priority
        self.lastUsedAt = lastUsedAt
        self.lastQuotaPolledAt = lastQuotaPolledAt
        self.lastError = lastError
        self.createdAt = createdAt
        self.cooldowns = cooldowns
        self.windows = windows
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        let accountId = try container.decode(String.self, forKey: .accountId)
        self.accountId = accountId
        self.providerId = try container.decodeIfPresent(String.self, forKey: .providerId) ?? ""
        self.runtimeType = try container.decodeIfPresent(String.self, forKey: .runtimeType) ?? ""
        self.label = try container.decodeIfPresent(String.self, forKey: .label) ?? accountId
        self.emailHint = try container.decodeIfPresent(String.self, forKey: .emailHint) ?? ""
        self.authSlot = try container.decodeIfPresent(String.self, forKey: .authSlot) ?? "default"
        self.status = try container.decodeIfPresent(String.self, forKey: .status) ?? "active"
        self.priority = try container.decodeIfPresent(Int.self, forKey: .priority) ?? 100
        self.lastUsedAt = try container.decodeIfPresent(String.self, forKey: .lastUsedAt)
        self.lastQuotaPolledAt = try container.decodeIfPresent(String.self, forKey: .lastQuotaPolledAt)
        self.lastError = try container.decodeIfPresent(String.self, forKey: .lastError) ?? ""
        self.createdAt = try container.decodeIfPresent(String.self, forKey: .createdAt)
        self.cooldowns = try container.decodeIfPresent([ProviderPoolCooldown].self, forKey: .cooldowns) ?? []
        self.windows = try container.decodeIfPresent([ProviderPoolWindow].self, forKey: .windows) ?? []
    }
}

public struct ProviderPoolListResponse: Codable, Sendable, Equatable {
    public let accounts: [ProviderPoolAccount]

    public init(accounts: [ProviderPoolAccount] = []) {
        self.accounts = accounts
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.accounts = try container.decodeIfPresent([ProviderPoolAccount].self, forKey: .accounts) ?? []
    }
}

public struct ScheduleRunSummary: Codable, Sendable, Equatable {
    public let runId: String
    public let status: String
    public let trigger: String?
    public let firedAt: String?
    public let finishedAt: String?
    public let summary: String?
    public let error: String?
    public let costUsd: Double?

    enum CodingKeys: String, CodingKey {
        case runId = "run_id"
        case status
        case trigger
        case firedAt = "fired_at"
        case at
        case finishedAt = "finished_at"
        case summary
        case error
        case costUsd = "cost_usd"
    }

    public init(
        runId: String,
        status: String,
        trigger: String? = nil,
        firedAt: String? = nil,
        finishedAt: String? = nil,
        summary: String? = nil,
        error: String? = nil,
        costUsd: Double? = nil
    ) {
        self.runId = runId
        self.status = status
        self.trigger = trigger
        self.firedAt = firedAt
        self.finishedAt = finishedAt
        self.summary = summary
        self.error = error
        self.costUsd = costUsd
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.runId = try container.decode(String.self, forKey: .runId)
        self.status = try container.decodeIfPresent(String.self, forKey: .status) ?? "unknown"
        self.trigger = try container.decodeIfPresent(String.self, forKey: .trigger)
        self.firedAt = try container.decodeIfPresent(String.self, forKey: .firedAt)
            ?? container.decodeIfPresent(String.self, forKey: .at)
        self.finishedAt = try container.decodeIfPresent(String.self, forKey: .finishedAt)
        self.summary = try container.decodeIfPresent(String.self, forKey: .summary)
        self.error = try container.decodeIfPresent(String.self, forKey: .error)
        self.costUsd = try container.decodeIfPresent(Double.self, forKey: .costUsd)
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(runId, forKey: .runId)
        try container.encode(status, forKey: .status)
        try container.encodeIfPresent(trigger, forKey: .trigger)
        try container.encodeIfPresent(firedAt, forKey: .firedAt)
        try container.encodeIfPresent(finishedAt, forKey: .finishedAt)
        try container.encodeIfPresent(summary, forKey: .summary)
        try container.encodeIfPresent(error, forKey: .error)
        try container.encodeIfPresent(costUsd, forKey: .costUsd)
    }
}

public struct ScheduleItem: Identifiable, Codable, Sendable, Equatable {
    public var id: String { scheduleId }

    public let scheduleId: String
    public let name: String
    public let projectId: String?
    public let projectName: String?
    public let managerId: String?
    public let managerName: String?
    public let kind: String
    public let cron: String
    public let timezone: String
    public let description: String
    public let enabled: Bool
    public let nextFireAt: String?
    public let lastFiredAt: String?
    public let lastSuccessAt: String?
    public let consecutiveFailures: Int
    public let spentTodayUsd: Double?
    public let dailyBudgetUsd: Double?
    public let lastRun: ScheduleRunSummary?

    enum CodingKeys: String, CodingKey {
        case scheduleId = "schedule_id"
        case name
        case projectId = "project_id"
        case projectName = "project_name"
        case project
        case managerId = "manager_id"
        case managerName = "manager_name"
        case kind
        case cron
        case timezone
        case description
        case enabled
        case nextFireAt = "next_fire_at"
        case lastFiredAt = "last_fired_at"
        case lastSuccessAt = "last_success_at"
        case consecutiveFailures = "consecutive_failures"
        case spentTodayUsd = "spent_today_usd"
        case dailyBudgetUsd = "daily_budget_usd"
        case lastRun = "last_run"
    }

    public init(
        scheduleId: String,
        name: String,
        projectId: String? = nil,
        projectName: String? = nil,
        managerId: String? = nil,
        managerName: String? = nil,
        kind: String = "agent",
        cron: String = "",
        timezone: String = "UTC",
        description: String = "",
        enabled: Bool = true,
        nextFireAt: String? = nil,
        lastFiredAt: String? = nil,
        lastSuccessAt: String? = nil,
        consecutiveFailures: Int = 0,
        spentTodayUsd: Double? = nil,
        dailyBudgetUsd: Double? = nil,
        lastRun: ScheduleRunSummary? = nil
    ) {
        self.scheduleId = scheduleId
        self.name = name
        self.projectId = projectId
        self.projectName = projectName
        self.managerId = managerId
        self.managerName = managerName
        self.kind = kind
        self.cron = cron
        self.timezone = timezone
        self.description = description
        self.enabled = enabled
        self.nextFireAt = nextFireAt
        self.lastFiredAt = lastFiredAt
        self.lastSuccessAt = lastSuccessAt
        self.consecutiveFailures = consecutiveFailures
        self.spentTodayUsd = spentTodayUsd
        self.dailyBudgetUsd = dailyBudgetUsd
        self.lastRun = lastRun
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        let scheduleId = try container.decode(String.self, forKey: .scheduleId)
        self.scheduleId = scheduleId
        self.name = try container.decodeIfPresent(String.self, forKey: .name) ?? scheduleId
        self.projectId = try container.decodeIfPresent(String.self, forKey: .projectId)
        self.projectName = try container.decodeIfPresent(String.self, forKey: .projectName)
            ?? container.decodeIfPresent(String.self, forKey: .project)
        self.managerId = try container.decodeIfPresent(String.self, forKey: .managerId)
        self.managerName = try container.decodeIfPresent(String.self, forKey: .managerName)
        self.kind = try container.decodeIfPresent(String.self, forKey: .kind) ?? "agent"
        self.cron = try container.decodeIfPresent(String.self, forKey: .cron) ?? ""
        self.timezone = try container.decodeIfPresent(String.self, forKey: .timezone) ?? "UTC"
        self.description = try container.decodeIfPresent(String.self, forKey: .description) ?? ""
        self.enabled = try container.decodeIfPresent(Bool.self, forKey: .enabled) ?? true
        self.nextFireAt = try container.decodeIfPresent(String.self, forKey: .nextFireAt)
        self.lastFiredAt = try container.decodeIfPresent(String.self, forKey: .lastFiredAt)
        self.lastSuccessAt = try container.decodeIfPresent(String.self, forKey: .lastSuccessAt)
        self.consecutiveFailures = try container.decodeIfPresent(Int.self, forKey: .consecutiveFailures) ?? 0
        self.spentTodayUsd = try container.decodeIfPresent(Double.self, forKey: .spentTodayUsd)
        self.dailyBudgetUsd = try container.decodeIfPresent(Double.self, forKey: .dailyBudgetUsd)
        self.lastRun = try container.decodeIfPresent(ScheduleRunSummary.self, forKey: .lastRun)
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(scheduleId, forKey: .scheduleId)
        try container.encode(name, forKey: .name)
        try container.encodeIfPresent(projectId, forKey: .projectId)
        try container.encodeIfPresent(projectName, forKey: .projectName)
        try container.encodeIfPresent(managerId, forKey: .managerId)
        try container.encodeIfPresent(managerName, forKey: .managerName)
        try container.encode(kind, forKey: .kind)
        try container.encode(cron, forKey: .cron)
        try container.encode(timezone, forKey: .timezone)
        try container.encode(description, forKey: .description)
        try container.encode(enabled, forKey: .enabled)
        try container.encodeIfPresent(nextFireAt, forKey: .nextFireAt)
        try container.encodeIfPresent(lastFiredAt, forKey: .lastFiredAt)
        try container.encodeIfPresent(lastSuccessAt, forKey: .lastSuccessAt)
        try container.encode(consecutiveFailures, forKey: .consecutiveFailures)
        try container.encodeIfPresent(spentTodayUsd, forKey: .spentTodayUsd)
        try container.encodeIfPresent(dailyBudgetUsd, forKey: .dailyBudgetUsd)
        try container.encodeIfPresent(lastRun, forKey: .lastRun)
    }
}

public struct SchedulesListResponse: Codable, Sendable, Equatable {
    public let schedules: [ScheduleItem]

    public init(schedules: [ScheduleItem] = []) {
        self.schedules = schedules
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.schedules = try container.decodeIfPresent([ScheduleItem].self, forKey: .schedules) ?? []
    }
}

public struct WebhookEndpointItem: Identifiable, Codable, Sendable, Equatable {
    public var id: String { webhookId }

    public let webhookId: String
    public let name: String
    public let enabled: Bool
    public let secretHint: String
    public let signatureHeader: String
    public let targetKind: String
    public let targetManagerId: String
    public let targetProjectId: String?
    public let endpointPath: String
    public let createdAt: String?
    public let updatedAt: String?

    enum CodingKeys: String, CodingKey {
        case webhookId = "webhook_id"
        case name
        case enabled
        case secretHint = "secret_hint"
        case signatureHeader = "signature_header"
        case targetKind = "target_kind"
        case targetManagerId = "target_manager_id"
        case targetProjectId = "target_project_id"
        case endpointPath = "endpoint_path"
        case createdAt = "created_at"
        case updatedAt = "updated_at"
    }

    public init(
        webhookId: String,
        name: String,
        enabled: Bool = true,
        secretHint: String = "",
        signatureHeader: String = "X-Hub-Signature-256",
        targetKind: String = "manager",
        targetManagerId: String = "manager",
        targetProjectId: String? = nil,
        endpointPath: String = "",
        createdAt: String? = nil,
        updatedAt: String? = nil
    ) {
        self.webhookId = webhookId
        self.name = name
        self.enabled = enabled
        self.secretHint = secretHint
        self.signatureHeader = signatureHeader
        self.targetKind = targetKind
        self.targetManagerId = targetManagerId
        self.targetProjectId = targetProjectId
        self.endpointPath = endpointPath
        self.createdAt = createdAt
        self.updatedAt = updatedAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        let webhookId = try container.decode(String.self, forKey: .webhookId)
        self.webhookId = webhookId
        self.name = try container.decodeIfPresent(String.self, forKey: .name) ?? webhookId
        self.enabled = try container.decodeIfPresent(Bool.self, forKey: .enabled) ?? true
        self.secretHint = try container.decodeIfPresent(String.self, forKey: .secretHint) ?? ""
        self.signatureHeader = try container.decodeIfPresent(String.self, forKey: .signatureHeader) ?? "X-Hub-Signature-256"
        self.targetKind = try container.decodeIfPresent(String.self, forKey: .targetKind) ?? "manager"
        self.targetManagerId = try container.decodeIfPresent(String.self, forKey: .targetManagerId) ?? "manager"
        self.targetProjectId = try container.decodeIfPresent(String.self, forKey: .targetProjectId)
        self.endpointPath = try container.decodeIfPresent(String.self, forKey: .endpointPath) ?? ""
        self.createdAt = try container.decodeIfPresent(String.self, forKey: .createdAt)
        self.updatedAt = try container.decodeIfPresent(String.self, forKey: .updatedAt)
    }
}

public struct WebhooksListResponse: Codable, Sendable, Equatable {
    public let webhooks: [WebhookEndpointItem]

    public init(webhooks: [WebhookEndpointItem] = []) {
        self.webhooks = webhooks
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.webhooks = try container.decodeIfPresent([WebhookEndpointItem].self, forKey: .webhooks) ?? []
    }
}

// MARK: - Employee Collaboration, Tasks Page & Task Archival

/// Persisted inter-employee handoff or question request returned by `POST /api/v1/employee_collab/list`.
public struct EmployeeCollabRequest: Identifiable, Codable, Sendable, Equatable {
    public var id: String { collabId }

    public let collabId: String
    public let fromManagerId: String
    public let toManagerId: String
    public let collabKind: String
    public let callerTier: String
    public let hopDepth: Int
    public let subject: String
    public let taskIds: [String]
    public let effectiveCapabilities: [String]
    public let state: String
    public let responseText: String
    public let createdAt: String?
    public let updatedAt: String?

    enum CodingKeys: String, CodingKey {
        case collabId = "collab_id"
        case fromManagerId = "from_manager_id"
        case toManagerId = "to_manager_id"
        case collabKind = "collab_kind"
        case callerTier = "caller_tier"
        case hopDepth = "hop_depth"
        case subject
        case payload
        case effectiveCapabilities = "effective_capabilities"
        case state
        case responseText = "response_text"
        case createdAt = "created_at"
        case updatedAt = "updated_at"
    }

    private struct AnyCodableSkip: Decodable {}

    private struct CollabPayloadEnvelope: Codable {
        let taskIds: [String]

        enum CodingKeys: String, CodingKey {
            case taskIds = "task_ids"
        }

        init(taskIds: [String]) {
            self.taskIds = taskIds
        }

        init(from decoder: any Decoder) throws {
            let container = try decoder.container(keyedBy: CodingKeys.self)
            if var unkeyed = try? container.nestedUnkeyedContainer(forKey: .taskIds) {
                var parsed: [String] = []
                while !unkeyed.isAtEnd {
                    if let value = try? unkeyed.decode(String.self) {
                        let trimmed = value.trimmingCharacters(in: .whitespacesAndNewlines)
                        if !trimmed.isEmpty {
                            parsed.append(trimmed)
                        }
                    } else {
                        _ = try? unkeyed.decode(AnyCodableSkip.self)
                    }
                }
                self.taskIds = parsed
            } else {
                self.taskIds = []
            }
        }

        func encode(to encoder: any Encoder) throws {
            var container = encoder.container(keyedBy: CodingKeys.self)
            try container.encode(taskIds, forKey: .taskIds)
        }
    }

    public init(
        collabId: String,
        fromManagerId: String = "manager",
        toManagerId: String,
        collabKind: String = "handoff",
        callerTier: String = "front_desk",
        hopDepth: Int = 0,
        subject: String = "",
        taskIds: [String] = [],
        effectiveCapabilities: [String] = [],
        state: String = "open",
        responseText: String = "",
        createdAt: String? = nil,
        updatedAt: String? = nil
    ) {
        self.collabId = collabId
        self.fromManagerId = fromManagerId
        self.toManagerId = toManagerId
        self.collabKind = collabKind
        self.callerTier = callerTier
        self.hopDepth = hopDepth
        self.subject = subject
        self.taskIds = taskIds
        self.effectiveCapabilities = effectiveCapabilities
        self.state = state
        self.responseText = responseText
        self.createdAt = createdAt
        self.updatedAt = updatedAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.collabId = try container.decode(String.self, forKey: .collabId)
        self.fromManagerId = try container.decodeIfPresent(String.self, forKey: .fromManagerId) ?? "manager"
        self.toManagerId = try container.decodeIfPresent(String.self, forKey: .toManagerId) ?? ""
        self.collabKind = try container.decodeIfPresent(String.self, forKey: .collabKind) ?? "handoff"
        self.callerTier = try container.decodeIfPresent(String.self, forKey: .callerTier) ?? "front_desk"
        self.hopDepth = try container.decodeIfPresent(Int.self, forKey: .hopDepth) ?? 0
        self.subject = try container.decodeIfPresent(String.self, forKey: .subject) ?? ""
        if let nested = try? container.decodeIfPresent(CollabPayloadEnvelope.self, forKey: .payload) {
            self.taskIds = nested.taskIds
        } else {
            self.taskIds = []
        }
        self.effectiveCapabilities = try container.decodeIfPresent([String].self, forKey: .effectiveCapabilities) ?? []
        self.state = try container.decodeIfPresent(String.self, forKey: .state) ?? "open"
        self.responseText = try container.decodeIfPresent(String.self, forKey: .responseText) ?? ""
        self.createdAt = try container.decodeIfPresent(String.self, forKey: .createdAt)
        self.updatedAt = try container.decodeIfPresent(String.self, forKey: .updatedAt)
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(collabId, forKey: .collabId)
        try container.encode(fromManagerId, forKey: .fromManagerId)
        try container.encode(toManagerId, forKey: .toManagerId)
        try container.encode(collabKind, forKey: .collabKind)
        try container.encode(callerTier, forKey: .callerTier)
        try container.encode(hopDepth, forKey: .hopDepth)
        try container.encode(subject, forKey: .subject)
        try container.encode(CollabPayloadEnvelope(taskIds: taskIds), forKey: .payload)
        try container.encode(effectiveCapabilities, forKey: .effectiveCapabilities)
        try container.encode(state, forKey: .state)
        try container.encode(responseText, forKey: .responseText)
        try container.encodeIfPresent(createdAt, forKey: .createdAt)
        try container.encodeIfPresent(updatedAt, forKey: .updatedAt)
    }
}

public struct EmployeeCollabListResponse: Codable, Sendable, Equatable {
    public let requests: [EmployeeCollabRequest]

    public init(requests: [EmployeeCollabRequest] = []) {
        self.requests = requests
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.requests = try container.decodeIfPresent([EmployeeCollabRequest].self, forKey: .requests) ?? []
    }
}

public struct TasksPageResponse: Codable, Sendable, Equatable {
    public let tasks: [TaskSummary]
    public let counts: [String: Int]
    public let nextBefore: String?

    enum CodingKeys: String, CodingKey {
        case tasks
        case counts
        case nextBefore = "next_before"
    }

    public init(
        tasks: [TaskSummary] = [],
        counts: [String: Int] = [:],
        nextBefore: String? = nil
    ) {
        self.tasks = tasks
        self.counts = counts
        self.nextBefore = nextBefore
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.tasks = try container.decodeIfPresent([TaskSummary].self, forKey: .tasks) ?? []
        self.counts = try container.decodeIfPresent([String: Int].self, forKey: .counts) ?? [:]
        self.nextBefore = try container.decodeIfPresent(String.self, forKey: .nextBefore)
    }
}

public struct TaskArchiveResponse: Codable, Sendable, Equatable {
    public let taskId: String
    public let status: String
    public let archived: Bool
    public let archivedAt: String?

    enum CodingKeys: String, CodingKey {
        case taskId = "task_id"
        case status
        case archived
        case archivedAt = "archived_at"
    }

    public init(
        taskId: String,
        status: String = "stopped",
        archived: Bool = true,
        archivedAt: String? = nil
    ) {
        self.taskId = taskId
        self.status = status
        self.archived = archived
        self.archivedAt = archivedAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.taskId = try container.decode(String.self, forKey: .taskId)
        self.status = try container.decodeIfPresent(String.self, forKey: .status) ?? ""
        self.archived = try container.decodeIfPresent(Bool.self, forKey: .archived) ?? false
        self.archivedAt = try container.decodeIfPresent(String.self, forKey: .archivedAt)
    }
}

public struct ArchivedTaskItem: Identifiable, Codable, Sendable, Equatable {
    public var id: String { taskId }

    public let taskId: String
    public let title: String
    public let projectId: String
    public let projectName: String
    public let status: String
    public let archivedAt: String

    enum CodingKeys: String, CodingKey {
        case taskId = "task_id"
        case title
        case projectId = "project_id"
        case projectName = "project_name"
        case status
        case archivedAt = "archived_at"
    }

    public init(
        taskId: String,
        title: String = "",
        projectId: String = "",
        projectName: String = "",
        status: String = "stopped",
        archivedAt: String = ""
    ) {
        self.taskId = taskId
        self.title = title
        self.projectId = projectId
        self.projectName = projectName
        self.status = status
        self.archivedAt = archivedAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        let taskId = try container.decode(String.self, forKey: .taskId)
        self.taskId = taskId
        self.title = try container.decodeIfPresent(String.self, forKey: .title) ?? taskId
        self.projectId = try container.decodeIfPresent(String.self, forKey: .projectId) ?? ""
        self.projectName = try container.decodeIfPresent(String.self, forKey: .projectName) ?? ""
        self.status = try container.decodeIfPresent(String.self, forKey: .status) ?? ""
        self.archivedAt = try container.decodeIfPresent(String.self, forKey: .archivedAt) ?? ""
    }
}

public struct ArchivedTasksListResponse: Codable, Sendable, Equatable {
    public let items: [ArchivedTaskItem]
    public let count: Int

    public init(items: [ArchivedTaskItem] = [], count: Int? = nil) {
        self.items = items
        self.count = count ?? items.count
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        let items = try container.decodeIfPresent([ArchivedTaskItem].self, forKey: .items) ?? []
        self.items = items
        self.count = try container.decodeIfPresent(Int.self, forKey: .count) ?? items.count
    }
}

// MARK: - Live Workers & Auto-Review

/// Summary of a single live execution or review worker seat attached to a task.
public struct LiveWorkerSummary: Identifiable, Codable, Sendable, Equatable {
    public var id: String { dispatchId }

    public let dispatchId: String
    public let taskId: String
    public let managerId: String
    public let seatKey: String
    public let roleKind: String
    public let roleKey: String
    public let roleCharter: String
    public let title: String
    public let state: String
    public let transportMode: String
    public let worktreeMode: String
    public let workDir: String
    public let ownedPaths: [String]
    public let turnCount: Int
    public let cachedInputTokens: Int
    public let totalInputTokens: Int
    public let cacheHitRatio: Double
    public let reviewMode: String
    public let reviewVerdict: String?
    public let lastReviewedSha: String?
    public let fastFixRounds: Int
    public let lastOutcome: String?
    public let lastSummary: String?
    public let filesModified: [String]
    public let keepOpen: Bool
    public let idleExpiresAt: String?
    public let createdAt: String
    public let updatedAt: String
    public let endedAt: String?
    public let systemPrompt: String?

    enum CodingKeys: String, CodingKey {
        case dispatchId = "dispatch_id"
        case taskId = "task_id"
        case managerId = "manager_id"
        case seatKey = "seat_key"
        case roleKind = "role_kind"
        case roleKey = "role_key"
        case roleCharter = "role_charter"
        case title
        case state
        case transportMode = "transport_mode"
        case worktreeMode = "worktree_mode"
        case workDir = "work_dir"
        case ownedPaths = "owned_paths"
        case turnCount = "turn_count"
        case cachedInputTokens = "cached_input_tokens"
        case totalInputTokens = "total_input_tokens"
        case cacheHitRatio = "cache_hit_ratio"
        case reviewMode = "review_mode"
        case reviewVerdict = "review_verdict"
        case lastReviewedSha = "last_reviewed_sha"
        case fastFixRounds = "fast_fix_rounds"
        case lastOutcome = "last_outcome"
        case lastSummary = "last_summary"
        case filesModified = "files_modified"
        case keepOpen = "keep_open"
        case idleExpiresAt = "idle_expires_at"
        case createdAt = "created_at"
        case updatedAt = "updated_at"
        case endedAt = "ended_at"
        case systemPrompt = "system_prompt"
    }

    public var isReviewer: Bool {
        roleKind.lowercased() == "review"
    }

    public var isDuplex: Bool {
        transportMode.lowercased() == "duplex_chat"
    }

    public var isActive: Bool {
        switch state.lowercased() {
        case "starting", "working", "idle", "stopping":
            return true
        default:
            return false
        }
    }

    /// Rounded Prompt Cache hit percentage (0...100) when `totalInputTokens > 0`.
    public var cacheHitPercent: Int? {
        guard totalInputTokens > 0 else { return nil }
        let ratio = cacheHitRatio > 0
            ? cacheHitRatio
            : (Double(cachedInputTokens) / Double(totalInputTokens))
        let pct = Int((ratio * 100.0).rounded())
        return min(max(pct, 0), 100)
    }

    public init(
        dispatchId: String,
        taskId: String,
        managerId: String = "",
        seatKey: String,
        roleKind: String = "work",
        roleKey: String = "",
        roleCharter: String = "",
        title: String = "",
        state: String = "idle",
        transportMode: String = "duplex_chat",
        worktreeMode: String = "shared",
        workDir: String = "",
        ownedPaths: [String] = [],
        turnCount: Int = 0,
        cachedInputTokens: Int = 0,
        totalInputTokens: Int = 0,
        cacheHitRatio: Double = 0,
        reviewMode: String = "async",
        reviewVerdict: String? = nil,
        lastReviewedSha: String? = nil,
        fastFixRounds: Int = 0,
        lastOutcome: String? = nil,
        lastSummary: String? = nil,
        filesModified: [String] = [],
        keepOpen: Bool = false,
        idleExpiresAt: String? = nil,
        createdAt: String = "",
        updatedAt: String = "",
        endedAt: String? = nil,
        systemPrompt: String? = nil
    ) {
        self.dispatchId = dispatchId
        self.taskId = taskId
        self.managerId = managerId
        self.seatKey = seatKey
        self.roleKind = roleKind
        self.roleKey = roleKey
        self.roleCharter = roleCharter
        self.title = title
        self.state = state
        self.transportMode = transportMode
        self.worktreeMode = worktreeMode
        self.workDir = workDir
        self.ownedPaths = ownedPaths
        self.turnCount = turnCount
        self.cachedInputTokens = cachedInputTokens
        self.totalInputTokens = totalInputTokens
        self.cacheHitRatio = cacheHitRatio
        self.reviewMode = reviewMode
        self.reviewVerdict = reviewVerdict
        self.lastReviewedSha = lastReviewedSha
        self.fastFixRounds = fastFixRounds
        self.lastOutcome = lastOutcome
        self.lastSummary = lastSummary
        self.filesModified = filesModified
        self.keepOpen = keepOpen
        self.idleExpiresAt = idleExpiresAt
        self.createdAt = createdAt
        self.updatedAt = updatedAt
        self.endedAt = endedAt
        self.systemPrompt = systemPrompt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        let dispatchId = try container.decode(String.self, forKey: .dispatchId)
        self.dispatchId = dispatchId
        self.taskId = try container.decodeIfPresent(String.self, forKey: .taskId) ?? ""
        self.managerId = try container.decodeIfPresent(String.self, forKey: .managerId) ?? ""
        self.seatKey = try container.decodeIfPresent(String.self, forKey: .seatKey) ?? dispatchId
        self.roleKind = try container.decodeIfPresent(String.self, forKey: .roleKind) ?? "work"
        self.roleKey = try container.decodeIfPresent(String.self, forKey: .roleKey) ?? ""
        self.roleCharter = try container.decodeIfPresent(String.self, forKey: .roleCharter) ?? ""
        self.title = try container.decodeIfPresent(String.self, forKey: .title) ?? ""
        self.state = try container.decodeIfPresent(String.self, forKey: .state) ?? "idle"
        self.transportMode = try container.decodeIfPresent(String.self, forKey: .transportMode) ?? "duplex_chat"
        self.worktreeMode = try container.decodeIfPresent(String.self, forKey: .worktreeMode) ?? "shared"
        self.workDir = try container.decodeIfPresent(String.self, forKey: .workDir) ?? ""
        self.ownedPaths = try container.decodeIfPresent([String].self, forKey: .ownedPaths) ?? []
        self.turnCount = try container.decodeIfPresent(Int.self, forKey: .turnCount) ?? 0
        self.cachedInputTokens = try container.decodeIfPresent(Int.self, forKey: .cachedInputTokens) ?? 0
        self.totalInputTokens = try container.decodeIfPresent(Int.self, forKey: .totalInputTokens) ?? 0
        self.cacheHitRatio = try container.decodeIfPresent(Double.self, forKey: .cacheHitRatio) ?? 0
        self.reviewMode = try container.decodeIfPresent(String.self, forKey: .reviewMode) ?? "async"
        self.reviewVerdict = try container.decodeIfPresent(String.self, forKey: .reviewVerdict)
        self.lastReviewedSha = try container.decodeIfPresent(String.self, forKey: .lastReviewedSha)
        self.fastFixRounds = try container.decodeIfPresent(Int.self, forKey: .fastFixRounds) ?? 0
        self.lastOutcome = try container.decodeIfPresent(String.self, forKey: .lastOutcome)
        self.lastSummary = try container.decodeIfPresent(String.self, forKey: .lastSummary)
        self.filesModified = try container.decodeIfPresent([String].self, forKey: .filesModified) ?? []
        self.keepOpen = try container.decodeIfPresent(Bool.self, forKey: .keepOpen) ?? false
        self.idleExpiresAt = try container.decodeIfPresent(String.self, forKey: .idleExpiresAt)
        self.createdAt = try container.decodeIfPresent(String.self, forKey: .createdAt) ?? ""
        self.updatedAt = try container.decodeIfPresent(String.self, forKey: .updatedAt) ?? ""
        self.endedAt = try container.decodeIfPresent(String.self, forKey: .endedAt)
        self.systemPrompt = try container.decodeIfPresent(String.self, forKey: .systemPrompt)
    }
}

/// Unresolved peer or reviewer question blocking all-workers consensus.
public struct ConsensusConcern: Identifiable, Codable, Sendable, Equatable {
    public var id: Int { messageId > 0 ? messageId : threadId }

    public let threadId: Int
    public let messageId: Int
    public let from: String
    public let to: [String]
    public let bodyPreview: String

    enum CodingKeys: String, CodingKey {
        case threadId = "thread_id"
        case messageId = "message_id"
        case from
        case to
        case bodyPreview = "body_preview"
    }

    public init(
        threadId: Int,
        messageId: Int,
        from: String,
        to: [String] = [],
        bodyPreview: String = ""
    ) {
        self.threadId = threadId
        self.messageId = messageId
        self.from = from
        self.to = to
        self.bodyPreview = bodyPreview
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.threadId = try container.decodeIfPresent(Int.self, forKey: .threadId) ?? 0
        self.messageId = try container.decodeIfPresent(Int.self, forKey: .messageId) ?? 0
        self.from = try container.decodeIfPresent(String.self, forKey: .from) ?? ""
        self.to = try container.decodeIfPresent([String].self, forKey: .to) ?? []
        self.bodyPreview = try container.decodeIfPresent(String.self, forKey: .bodyPreview) ?? ""
    }
}

/// All-workers consensus status included in `POST /api/v1/live_workers/list`.
public struct LiveWorkerConsensus: Codable, Sendable, Equatable {
    public let ready: Bool
    public let agreedSeats: [String]
    public let workingSeats: [String]
    public let openConcerns: [ConsensusConcern]

    enum CodingKeys: String, CodingKey {
        case ready
        case agreedSeats = "agreed_seats"
        case workingSeats = "working_seats"
        case openConcerns = "open_concerns"
    }

    public init(
        ready: Bool = false,
        agreedSeats: [String] = [],
        workingSeats: [String] = [],
        openConcerns: [ConsensusConcern] = []
    ) {
        self.ready = ready
        self.agreedSeats = agreedSeats
        self.workingSeats = workingSeats
        self.openConcerns = openConcerns
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.ready = try container.decodeIfPresent(Bool.self, forKey: .ready) ?? false
        self.agreedSeats = try container.decodeIfPresent([String].self, forKey: .agreedSeats) ?? []
        self.workingSeats = try container.decodeIfPresent([String].self, forKey: .workingSeats) ?? []
        self.openConcerns = try container.decodeIfPresent([ConsensusConcern].self, forKey: .openConcerns) ?? []
    }
}

/// Response from `POST /api/v1/live_workers/list`.
public struct LiveWorkersListResponse: Codable, Sendable, Equatable {
    public let taskId: String
    public let coordinatorMode: String
    public let coordinatorSessionKey: String?
    public let reviewEnabled: Bool
    public let globalReviewEnabled: Bool
    public let taskReviewOverride: Bool?
    public let consensus: LiveWorkerConsensus?
    public let workers: [LiveWorkerSummary]

    enum CodingKeys: String, CodingKey {
        case taskId = "task_id"
        case coordinatorMode = "coordinator_mode"
        case coordinatorSessionKey = "coordinator_session_key"
        case reviewEnabled = "review_enabled"
        case globalReviewEnabled = "global_review_enabled"
        case taskReviewOverride = "task_review_override"
        case consensus
        case workers
    }

    public init(
        taskId: String,
        coordinatorMode: String = "legacy",
        coordinatorSessionKey: String? = nil,
        reviewEnabled: Bool = false,
        globalReviewEnabled: Bool = false,
        taskReviewOverride: Bool? = nil,
        workers: [LiveWorkerSummary] = [],
        consensus: LiveWorkerConsensus? = nil
    ) {
        self.taskId = taskId
        self.coordinatorMode = coordinatorMode
        self.coordinatorSessionKey = coordinatorSessionKey
        self.reviewEnabled = reviewEnabled
        self.globalReviewEnabled = globalReviewEnabled
        self.taskReviewOverride = taskReviewOverride
        self.consensus = consensus
        self.workers = workers
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.taskId = try container.decodeIfPresent(String.self, forKey: .taskId) ?? ""
        self.coordinatorMode = try container.decodeIfPresent(String.self, forKey: .coordinatorMode) ?? "legacy"
        self.coordinatorSessionKey = try container.decodeIfPresent(String.self, forKey: .coordinatorSessionKey)
        self.reviewEnabled = try container.decodeIfPresent(Bool.self, forKey: .reviewEnabled) ?? false
        self.globalReviewEnabled = try container.decodeIfPresent(Bool.self, forKey: .globalReviewEnabled) ?? false
        self.taskReviewOverride = try container.decodeIfPresent(Bool.self, forKey: .taskReviewOverride)
        self.consensus = try container.decodeIfPresent(LiveWorkerConsensus.self, forKey: .consensus)
        self.workers = try container.decodeIfPresent([LiveWorkerSummary].self, forKey: .workers) ?? []
    }
}

/// Single event line emitted by a live worker stream.
public struct LiveWorkerEvent: Identifiable, Codable, Sendable, Equatable {
    public var id: Int { seq }

    public let seq: Int
    public let kind: String
    public let text: String
    public let createdAt: String

    enum CodingKeys: String, CodingKey {
        case seq
        case kind
        case text
        case createdAt = "created_at"
    }

    public init(seq: Int, kind: String = "output", text: String = "", createdAt: String = "") {
        self.seq = seq
        self.kind = kind
        self.text = text
        self.createdAt = createdAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.seq = try container.decodeIfPresent(Int.self, forKey: .seq) ?? 0
        self.kind = try container.decodeIfPresent(String.self, forKey: .kind) ?? "output"
        self.text = try container.decodeIfPresent(String.self, forKey: .text) ?? ""
        self.createdAt = try container.decodeIfPresent(String.self, forKey: .createdAt) ?? ""
    }
}

/// Inter-worker or operator room message associated with a live worker seat.
public struct LiveWorkerRoomMessage: Identifiable, Codable, Sendable, Equatable {
    public let id: Int
    public let senderSeat: String
    public let kind: String
    public let body: String
    public let createdAt: String

    enum CodingKeys: String, CodingKey {
        case id
        case senderSeat = "sender_seat"
        case kind
        case body
        case createdAt = "created_at"
    }

    public init(id: Int, senderSeat: String = "", kind: String = "message", body: String = "", createdAt: String = "") {
        self.id = id
        self.senderSeat = senderSeat
        self.kind = kind
        self.body = body
        self.createdAt = createdAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.id = try container.decodeIfPresent(Int.self, forKey: .id) ?? 0
        self.senderSeat = try container.decodeIfPresent(String.self, forKey: .senderSeat) ?? ""
        self.kind = try container.decodeIfPresent(String.self, forKey: .kind) ?? "message"
        self.body = try container.decodeIfPresent(String.self, forKey: .body) ?? ""
        self.createdAt = try container.decodeIfPresent(String.self, forKey: .createdAt) ?? ""
    }
}

/// Response from `POST /api/v1/live_workers/read`.
public struct LiveWorkerReadResponse: Codable, Sendable, Equatable {
    public let worker: LiveWorkerSummary
    public let events: [LiveWorkerEvent]
    public let roomMessages: [LiveWorkerRoomMessage]

    enum CodingKeys: String, CodingKey {
        case worker
        case events
        case roomMessages = "room_messages"
    }

    public init(
        worker: LiveWorkerSummary,
        events: [LiveWorkerEvent] = [],
        roomMessages: [LiveWorkerRoomMessage] = []
    ) {
        self.worker = worker
        self.events = events
        self.roomMessages = roomMessages
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.worker = try container.decode(LiveWorkerSummary.self, forKey: .worker)
        self.events = try container.decodeIfPresent([LiveWorkerEvent].self, forKey: .events) ?? []
        self.roomMessages = try container.decodeIfPresent([LiveWorkerRoomMessage].self, forKey: .roomMessages) ?? []
    }
}

/// Valid `kind` values accepted by `POST /api/v1/live_workers/send`.
public enum LiveWorkerMessageKind: String, Codable, Sendable, Equatable, CaseIterable {
    case instruct
    case question
    case answer
    case status
    case review
    case fastFix = "fast_fix"
    case room
}

/// Request body for `POST /api/v1/live_workers/send`.
public struct LiveWorkerSendRequest: Codable, Sendable, Equatable {
    public let taskId: String
    public let to: String
    public let body: String
    public let kind: String?
    public let delivery: String?
    public let interrupt: Bool?
    public let keepOpen: Bool?

    enum CodingKeys: String, CodingKey {
        case taskId = "task_id"
        case to
        case body
        case kind
        case delivery
        case interrupt
        case keepOpen = "keep_open"
    }

    public init(
        taskId: String,
        to: String,
        body: String,
        kind: String? = nil,
        delivery: String? = nil,
        interrupt: Bool? = nil,
        keepOpen: Bool? = nil
    ) {
        self.taskId = taskId
        self.to = to
        self.body = body
        self.kind = kind
        self.delivery = delivery
        self.interrupt = interrupt
        self.keepOpen = keepOpen
    }
}

/// Response from `POST /api/v1/live_workers/send`.
public struct LiveWorkerSendResponse: Codable, Sendable, Equatable {
    public let taskId: String
    public let to: String
    public let matchedDispatches: [String]
    public let deliveryMode: String
    public let fallbackReason: String?
    public let interruptStatus: String
    public let messageId: Int?

    enum CodingKeys: String, CodingKey {
        case taskId = "task_id"
        case to
        case matchedDispatches = "matched_dispatches"
        case deliveryMode = "delivery_mode"
        case fallbackReason = "fallback_reason"
        case interruptStatus = "interrupt_status"
        case messageId = "message_id"
    }

    public init(
        taskId: String,
        to: String,
        matchedDispatches: [String] = [],
        deliveryMode: String = "steer",
        fallbackReason: String? = nil,
        interruptStatus: String = "none",
        messageId: Int? = nil
    ) {
        self.taskId = taskId
        self.to = to
        self.matchedDispatches = matchedDispatches
        self.deliveryMode = deliveryMode
        self.fallbackReason = fallbackReason
        self.interruptStatus = interruptStatus
        self.messageId = messageId
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.taskId = try container.decodeIfPresent(String.self, forKey: .taskId) ?? ""
        self.to = try container.decodeIfPresent(String.self, forKey: .to) ?? ""
        self.matchedDispatches = try container.decodeIfPresent([String].self, forKey: .matchedDispatches) ?? []
        self.deliveryMode = try container.decodeIfPresent(String.self, forKey: .deliveryMode) ?? ""
        self.fallbackReason = try container.decodeIfPresent(String.self, forKey: .fallbackReason)
        self.interruptStatus = try container.decodeIfPresent(String.self, forKey: .interruptStatus) ?? ""
        self.messageId = try container.decodeIfPresent(Int.self, forKey: .messageId)
    }
}

/// Request body for `POST /api/v1/live_workers/stop`.
public struct LiveWorkerStopRequest: Codable, Sendable, Equatable {
    public let taskId: String
    public let dispatchId: String?
    public let action: String?

    enum CodingKeys: String, CodingKey {
        case taskId = "task_id"
        case dispatchId = "dispatch_id"
        case action
    }

    public init(taskId: String, dispatchId: String? = nil, action: String? = nil) {
        self.taskId = taskId
        self.dispatchId = dispatchId
        self.action = action
    }
}

/// Entry describing a live worker seat stopped or released by `POST /api/v1/live_workers/stop`.
public struct LiveWorkerStoppedEntry: Identifiable, Codable, Sendable, Equatable {
    public var id: String { dispatchId }

    public let dispatchId: String
    public let seatKey: String
    public let state: String

    enum CodingKeys: String, CodingKey {
        case dispatchId = "dispatch_id"
        case seatKey = "seat_key"
        case state
    }

    public init(dispatchId: String, seatKey: String, state: String) {
        self.dispatchId = dispatchId
        self.seatKey = seatKey
        self.state = state
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        let dispatchId = try container.decode(String.self, forKey: .dispatchId)
        self.dispatchId = dispatchId
        self.seatKey = try container.decodeIfPresent(String.self, forKey: .seatKey) ?? dispatchId
        self.state = try container.decodeIfPresent(String.self, forKey: .state) ?? "released"
    }
}

/// Response from `POST /api/v1/live_workers/stop`.
public struct LiveWorkerStopResponse: Codable, Sendable, Equatable {
    public let taskId: String
    public let stopped: [LiveWorkerStoppedEntry]

    enum CodingKeys: String, CodingKey {
        case taskId = "task_id"
        case stopped
    }

    public init(taskId: String, stopped: [LiveWorkerStoppedEntry] = []) {
        self.taskId = taskId
        self.stopped = stopped
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.taskId = try container.decodeIfPresent(String.self, forKey: .taskId) ?? ""
        self.stopped = try container.decodeIfPresent([LiveWorkerStoppedEntry].self, forKey: .stopped) ?? []
    }
}

/// Request body for `POST /api/v1/live_workers/set_review`.
public struct SetLiveWorkerReviewRequest: Codable, Sendable, Equatable {
    public let enabled: Bool
    public let taskId: String?
    public let applyGlobally: Bool?

    enum CodingKeys: String, CodingKey {
        case enabled
        case taskId = "task_id"
        case applyGlobally = "apply_globally"
    }

    public init(enabled: Bool, taskId: String? = nil, applyGlobally: Bool? = nil) {
        self.enabled = enabled
        self.taskId = taskId
        self.applyGlobally = applyGlobally
    }
}

/// Response from `POST /api/v1/live_workers/set_review`.
public struct SetLiveWorkerReviewResponse: Codable, Sendable, Equatable {
    public let taskId: String?
    public let reviewEnabled: Bool
    public let globalReviewEnabled: Bool
    public let taskReviewOverride: Bool?
    public let reviewerDispatchId: String?

    enum CodingKeys: String, CodingKey {
        case taskId = "task_id"
        case reviewEnabled = "review_enabled"
        case globalReviewEnabled = "global_review_enabled"
        case taskReviewOverride = "task_review_override"
        case reviewerDispatchId = "reviewer_dispatch_id"
    }

    public init(
        taskId: String? = nil,
        reviewEnabled: Bool = false,
        globalReviewEnabled: Bool = false,
        taskReviewOverride: Bool? = nil,
        reviewerDispatchId: String? = nil
    ) {
        self.taskId = taskId
        self.reviewEnabled = reviewEnabled
        self.globalReviewEnabled = globalReviewEnabled
        self.taskReviewOverride = taskReviewOverride
        self.reviewerDispatchId = reviewerDispatchId
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.taskId = try container.decodeIfPresent(String.self, forKey: .taskId)
        self.reviewEnabled = try container.decodeIfPresent(Bool.self, forKey: .reviewEnabled) ?? false
        self.globalReviewEnabled = try container.decodeIfPresent(Bool.self, forKey: .globalReviewEnabled) ?? false
        self.taskReviewOverride = try container.decodeIfPresent(Bool.self, forKey: .taskReviewOverride)
        self.reviewerDispatchId = try container.decodeIfPresent(String.self, forKey: .reviewerDispatchId)
    }
}

// MARK: - Resident Specialists, Direct Chat & 4-Dimension Collaboration Scorecard

/// Target routing selector for `POST /api/v1/operator_chat/send`.
public enum OperatorChatTarget: Sendable, Equatable {
    case manager(id: String? = nil)
    case liveWorker(dispatchId: String)
    case specialist(specialistId: String, projectId: String? = nil)
}

/// Global or Project Resident Specialist returned by `POST /api/v1/specialists/list` and `/get`.
public struct WorkerSpecialist: Identifiable, Codable, Sendable, Equatable {
    public let id: String
    public let scope: String
    public let projectId: String?
    public let parentSpecialistId: String?
    public let slug: String
    public let displayName: String
    public let roleKind: String
    public let roleKey: String
    public let charter: String
    public let ownedPaths: [String]
    public let profileId: String?
    public let worktreeMode: String
    public let maxConcurrency: Int
    public let directChatEnabled: Bool
    public let memoryDistillMode: String
    public let status: String
    public let memoryVersion: Int?
    public let memoryUpdatedAt: String?
    public let hasPendingDraft: Bool
    public let activeDispatchCount: Int
    public let activeDirectChatDispatchId: String?
    public let activeDirectChatSessionId: String?
    public let archivedAt: String?

    enum CodingKeys: String, CodingKey {
        case id
        case scope
        case projectId = "project_id"
        case parentSpecialistId = "parent_specialist_id"
        case slug
        case displayName = "display_name"
        case roleKind = "role_kind"
        case roleKey = "role_key"
        case charter
        case ownedPaths = "owned_paths"
        case profileId = "profile_id"
        case worktreeMode = "worktree_mode"
        case maxConcurrency = "max_concurrency"
        case directChatEnabled = "direct_chat_enabled"
        case memoryDistillMode = "memory_distill_mode"
        case status
        case memoryVersion = "memory_version"
        case memoryUpdatedAt = "memory_updated_at"
        case hasPendingDraft = "has_pending_draft"
        case activeDispatchCount = "active_dispatch_count"
        case activeDirectChatDispatchId = "active_direct_chat_dispatch_id"
        case activeDirectChatSessionId = "active_direct_chat_session_id"
        case archivedAt = "archived_at"
    }

    public var isReviewer: Bool {
        roleKind.lowercased() == "review"
    }

    public var isArchived: Bool {
        status.lowercased() == "archived" || (archivedAt?.isEmpty == false)
    }

    public init(
        id: String,
        scope: String = "global",
        projectId: String? = nil,
        parentSpecialistId: String? = nil,
        slug: String = "",
        displayName: String,
        roleKind: String = "work",
        roleKey: String = "worker",
        charter: String = "",
        ownedPaths: [String] = [],
        profileId: String? = nil,
        worktreeMode: String = "worktree",
        maxConcurrency: Int = 2,
        directChatEnabled: Bool = true,
        memoryDistillMode: String = "auto",
        status: String = "active",
        memoryVersion: Int? = nil,
        memoryUpdatedAt: String? = nil,
        hasPendingDraft: Bool = false,
        activeDispatchCount: Int = 0,
        activeDirectChatDispatchId: String? = nil,
        activeDirectChatSessionId: String? = nil,
        archivedAt: String? = nil
    ) {
        self.id = id
        self.scope = scope
        self.projectId = projectId
        self.parentSpecialistId = parentSpecialistId
        self.slug = slug.isEmpty ? id : slug
        self.displayName = displayName
        self.roleKind = roleKind
        self.roleKey = roleKey
        self.charter = charter
        self.ownedPaths = ownedPaths
        self.profileId = profileId
        self.worktreeMode = worktreeMode
        self.maxConcurrency = maxConcurrency
        self.directChatEnabled = directChatEnabled
        self.memoryDistillMode = memoryDistillMode
        self.status = status
        self.memoryVersion = memoryVersion
        self.memoryUpdatedAt = memoryUpdatedAt
        self.hasPendingDraft = hasPendingDraft
        self.activeDispatchCount = activeDispatchCount
        self.activeDirectChatDispatchId = activeDirectChatDispatchId
        self.activeDirectChatSessionId = activeDirectChatSessionId
        self.archivedAt = archivedAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        let id = try container.decode(String.self, forKey: .id)
        self.id = id
        self.scope = try container.decodeIfPresent(String.self, forKey: .scope) ?? "global"
        self.projectId = try container.decodeIfPresent(String.self, forKey: .projectId)
        self.parentSpecialistId = try container.decodeIfPresent(String.self, forKey: .parentSpecialistId)
        let slug = try container.decodeIfPresent(String.self, forKey: .slug) ?? id
        self.slug = slug
        self.displayName = try container.decodeIfPresent(String.self, forKey: .displayName) ?? slug
        self.roleKind = try container.decodeIfPresent(String.self, forKey: .roleKind) ?? "work"
        self.roleKey = try container.decodeIfPresent(String.self, forKey: .roleKey) ?? "worker"
        self.charter = try container.decodeIfPresent(String.self, forKey: .charter) ?? ""
        self.ownedPaths = try container.decodeIfPresent([String].self, forKey: .ownedPaths) ?? []
        self.profileId = try container.decodeIfPresent(String.self, forKey: .profileId)
        self.worktreeMode = try container.decodeIfPresent(String.self, forKey: .worktreeMode) ?? "worktree"
        self.maxConcurrency = try container.decodeIfPresent(Int.self, forKey: .maxConcurrency) ?? 2
        self.directChatEnabled = try container.decodeIfPresent(Bool.self, forKey: .directChatEnabled) ?? true
        self.memoryDistillMode = try container.decodeIfPresent(String.self, forKey: .memoryDistillMode) ?? "auto"
        let archivedAt = try container.decodeIfPresent(String.self, forKey: .archivedAt)
        self.archivedAt = archivedAt
        if let explicitStatus = try container.decodeIfPresent(String.self, forKey: .status) {
            self.status = explicitStatus
        } else {
            self.status = (archivedAt?.isEmpty == false) ? "archived" : "active"
        }
        self.memoryVersion = try container.decodeIfPresent(Int.self, forKey: .memoryVersion)
        self.memoryUpdatedAt = try container.decodeIfPresent(String.self, forKey: .memoryUpdatedAt)
        self.hasPendingDraft = try container.decodeIfPresent(Bool.self, forKey: .hasPendingDraft) ?? false
        self.activeDispatchCount = try container.decodeIfPresent(Int.self, forKey: .activeDispatchCount) ?? 0
        self.activeDirectChatDispatchId = try container.decodeIfPresent(String.self, forKey: .activeDirectChatDispatchId)
        self.activeDirectChatSessionId = try container.decodeIfPresent(String.self, forKey: .activeDirectChatSessionId)
    }
}

/// Response from `POST /api/v1/specialists/list`.
public struct SpecialistsListResponse: Codable, Sendable, Equatable {
    public let specialists: [WorkerSpecialist]

    public init(specialists: [WorkerSpecialist] = []) {
        self.specialists = specialists
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.specialists = try container.decodeIfPresent([WorkerSpecialist].self, forKey: .specialists) ?? []
    }
}

/// 4-section bounded module memory for a Resident Specialist.
public struct SpecialistMemory: Codable, Sendable, Equatable {
    public let specialistId: String
    public let version: Int
    public let sections: [String: String]
    public let renderedMarkdown: String
    public let contentSha256: String
    public let lastDistilledDispatchId: String?
    public let lastDistilledAt: String?
    public let updatedBy: String
    public let updatedAt: String?

    enum CodingKeys: String, CodingKey {
        case specialistId = "specialist_id"
        case version
        case sections
        case renderedMarkdown = "rendered_markdown"
        case contentSha256 = "content_sha256"
        case lastDistilledDispatchId = "last_distilled_dispatch_id"
        case lastDistilledAt = "last_distilled_at"
        case updatedBy = "updated_by"
        case updatedAt = "updated_at"
    }

    public init(
        specialistId: String,
        version: Int = 1,
        sections: [String: String] = [:],
        renderedMarkdown: String = "",
        contentSha256: String = "",
        lastDistilledDispatchId: String? = nil,
        lastDistilledAt: String? = nil,
        updatedBy: String = "system",
        updatedAt: String? = nil
    ) {
        self.specialistId = specialistId
        self.version = version
        self.sections = sections
        self.renderedMarkdown = renderedMarkdown
        self.contentSha256 = contentSha256
        self.lastDistilledDispatchId = lastDistilledDispatchId
        self.lastDistilledAt = lastDistilledAt
        self.updatedBy = updatedBy
        self.updatedAt = updatedAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.specialistId = try container.decodeIfPresent(String.self, forKey: .specialistId) ?? ""
        self.version = try container.decodeIfPresent(Int.self, forKey: .version) ?? 1
        self.sections = (try? container.decodeIfPresent([String: String].self, forKey: .sections)) ?? [:]
        self.renderedMarkdown = try container.decodeIfPresent(String.self, forKey: .renderedMarkdown) ?? ""
        self.contentSha256 = try container.decodeIfPresent(String.self, forKey: .contentSha256) ?? ""
        self.lastDistilledDispatchId = try container.decodeIfPresent(String.self, forKey: .lastDistilledDispatchId)
        self.lastDistilledAt = try container.decodeIfPresent(String.self, forKey: .lastDistilledAt)
        self.updatedBy = try container.decodeIfPresent(String.self, forKey: .updatedBy) ?? "system"
        self.updatedAt = try container.decodeIfPresent(String.self, forKey: .updatedAt)
    }
}

/// Historical or draft revision entry for a Specialist's module memory.
public struct SpecialistMemoryRevision: Identifiable, Codable, Sendable, Equatable {
    public let id: Int
    public let specialistId: String
    public let version: Int
    public let baseVersion: Int
    public let state: String
    public let sourceDispatchId: String?
    public let sourceTaskId: String?
    public let sections: [String: String]
    public let diffSummary: String
    public let createdAt: String?

    enum CodingKeys: String, CodingKey {
        case id
        case specialistId = "specialist_id"
        case version
        case baseVersion = "base_version"
        case state
        case sourceDispatchId = "source_dispatch_id"
        case sourceTaskId = "source_task_id"
        case sections
        case diffSummary = "diff_summary"
        case createdAt = "created_at"
    }

    public init(
        id: Int,
        specialistId: String,
        version: Int,
        baseVersion: Int = 0,
        state: String = "applied",
        sourceDispatchId: String? = nil,
        sourceTaskId: String? = nil,
        sections: [String: String] = [:],
        diffSummary: String = "",
        createdAt: String? = nil
    ) {
        self.id = id
        self.specialistId = specialistId
        self.version = version
        self.baseVersion = baseVersion
        self.state = state
        self.sourceDispatchId = sourceDispatchId
        self.sourceTaskId = sourceTaskId
        self.sections = sections
        self.diffSummary = diffSummary
        self.createdAt = createdAt
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.id = try container.decodeIfPresent(Int.self, forKey: .id) ?? 0
        self.specialistId = try container.decodeIfPresent(String.self, forKey: .specialistId) ?? ""
        self.version = try container.decodeIfPresent(Int.self, forKey: .version) ?? 1
        self.baseVersion = try container.decodeIfPresent(Int.self, forKey: .baseVersion) ?? 0
        self.state = try container.decodeIfPresent(String.self, forKey: .state) ?? "applied"
        self.sourceDispatchId = try container.decodeIfPresent(String.self, forKey: .sourceDispatchId)
        self.sourceTaskId = try container.decodeIfPresent(String.self, forKey: .sourceTaskId)
        self.sections = (try? container.decodeIfPresent([String: String].self, forKey: .sections)) ?? [:]
        self.diffSummary = try container.decodeIfPresent(String.self, forKey: .diffSummary) ?? ""
        self.createdAt = try container.decodeIfPresent(String.self, forKey: .createdAt)
    }
}

/// Response from `POST /api/v1/specialists/get`.
public struct SpecialistDetailResponse: Codable, Sendable, Equatable {
    public let specialist: WorkerSpecialist
    public let memory: SpecialistMemory?
    public let revisions: [SpecialistMemoryRevision]
    public let activeDispatches: [LiveWorkerSummary]
    public let activeDirectChatDispatchId: String?
    public let activeDirectChatSessionId: String?

    enum CodingKeys: String, CodingKey {
        case specialist
        case memory
        case revisions
        case activeDispatches = "active_dispatches"
        case activeDirectChatDispatchId = "active_direct_chat_dispatch_id"
        case activeDirectChatSessionId = "active_direct_chat_session_id"
    }

    public init(
        specialist: WorkerSpecialist,
        memory: SpecialistMemory? = nil,
        revisions: [SpecialistMemoryRevision] = [],
        activeDispatches: [LiveWorkerSummary] = [],
        activeDirectChatDispatchId: String? = nil,
        activeDirectChatSessionId: String? = nil
    ) {
        self.specialist = specialist
        self.memory = memory
        self.revisions = revisions
        self.activeDispatches = activeDispatches
        self.activeDirectChatDispatchId = activeDirectChatDispatchId
        self.activeDirectChatSessionId = activeDirectChatSessionId
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.specialist = try container.decode(WorkerSpecialist.self, forKey: .specialist)
        self.memory = try container.decodeIfPresent(SpecialistMemory.self, forKey: .memory)
        self.revisions = try container.decodeIfPresent([SpecialistMemoryRevision].self, forKey: .revisions) ?? []
        self.activeDispatches = (try? container.decodeIfPresent([LiveWorkerSummary].self, forKey: .activeDispatches)) ?? []
        self.activeDirectChatDispatchId = try container.decodeIfPresent(String.self, forKey: .activeDirectChatDispatchId)
        self.activeDirectChatSessionId = try container.decodeIfPresent(String.self, forKey: .activeDirectChatSessionId)
    }
}

/// Response from `POST /api/v1/specialists/direct_chat/close`.
public struct DirectChatCloseResponse: Codable, Sendable, Equatable {
    public let dispatchId: String
    public let state: String
    public let worktreeRemoved: Bool

    enum CodingKeys: String, CodingKey {
        case dispatchId = "dispatch_id"
        case state
        case worktreeRemoved = "worktree_removed"
    }

    public init(dispatchId: String, state: String = "released", worktreeRemoved: Bool = false) {
        self.dispatchId = dispatchId
        self.state = state
        self.worktreeRemoved = worktreeRemoved
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.dispatchId = try container.decodeIfPresent(String.self, forKey: .dispatchId) ?? ""
        self.state = try container.decodeIfPresent(String.self, forKey: .state) ?? "released"
        self.worktreeRemoved = try container.decodeIfPresent(Bool.self, forKey: .worktreeRemoved) ?? false
    }
}

/// Dimension 1 of `TaskCollaborationScorecard`: delivery speed & parallelism.
public struct CollaborationDeliverySpeed: Codable, Sendable, Equatable {
    public let endToEndWallClockMs: Int
    public let activeWallClockMs: Int
    public let firstWorkerQueueMs: Int?
    public let effectiveConcurrencyRatio: Double

    enum CodingKeys: String, CodingKey {
        case endToEndWallClockMs = "end_to_end_wall_clock_ms"
        case activeWallClockMs = "active_wall_clock_ms"
        case firstWorkerQueueMs = "first_worker_queue_ms"
        case effectiveConcurrencyRatio = "effective_concurrency_ratio"
    }

    public init(
        endToEndWallClockMs: Int = 0,
        activeWallClockMs: Int = 0,
        firstWorkerQueueMs: Int? = nil,
        effectiveConcurrencyRatio: Double = 0
    ) {
        self.endToEndWallClockMs = endToEndWallClockMs
        self.activeWallClockMs = activeWallClockMs
        self.firstWorkerQueueMs = firstWorkerQueueMs
        self.effectiveConcurrencyRatio = effectiveConcurrencyRatio
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.endToEndWallClockMs = try container.decodeIfPresent(Int.self, forKey: .endToEndWallClockMs) ?? 0
        self.activeWallClockMs = try container.decodeIfPresent(Int.self, forKey: .activeWallClockMs) ?? 0
        self.firstWorkerQueueMs = try container.decodeIfPresent(Int.self, forKey: .firstWorkerQueueMs)
        self.effectiveConcurrencyRatio = try container.decodeIfPresent(Double.self, forKey: .effectiveConcurrencyRatio) ?? 0
    }
}

/// Compact consensus summary nested inside `CollaborationAutonomy`.
public struct CollaborationConsensusStatus: Codable, Sendable, Equatable {
    public let ready: Bool
    public let agreedSeats: [String]
    public let workingSeats: [String]
    public let openConcernsCount: Int

    enum CodingKeys: String, CodingKey {
        case ready
        case agreedSeats = "agreed_seats"
        case workingSeats = "working_seats"
        case openConcernsCount = "open_concerns_count"
    }

    public init(
        ready: Bool = false,
        agreedSeats: [String] = [],
        workingSeats: [String] = [],
        openConcernsCount: Int = 0
    ) {
        self.ready = ready
        self.agreedSeats = agreedSeats
        self.workingSeats = workingSeats
        self.openConcernsCount = openConcernsCount
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.ready = try container.decodeIfPresent(Bool.self, forKey: .ready) ?? false
        self.agreedSeats = try container.decodeIfPresent([String].self, forKey: .agreedSeats) ?? []
        self.workingSeats = try container.decodeIfPresent([String].self, forKey: .workingSeats) ?? []
        self.openConcernsCount = try container.decodeIfPresent(Int.self, forKey: .openConcernsCount) ?? 0
    }
}

/// Dimension 2 of `TaskCollaborationScorecard`: peer autonomy & communication health.
public struct CollaborationAutonomy: Codable, Sendable, Equatable {
    public let roomMessageCount: Int
    public let peerMessageCount: Int
    public let peerResolutionRate: Double?
    public let circuitBreakCount: Int
    public let ignoredMentionRate: Double
    public let consensusStatus: CollaborationConsensusStatus?
    public let humanInterventions: Int

    enum CodingKeys: String, CodingKey {
        case roomMessageCount = "room_message_count"
        case peerMessageCount = "peer_message_count"
        case peerResolutionRate = "peer_resolution_rate"
        case circuitBreakCount = "circuit_break_count"
        case ignoredMentionRate = "ignored_mention_rate"
        case consensusStatus = "consensus_status"
        case humanInterventions = "human_interventions"
    }

    public init(
        roomMessageCount: Int = 0,
        peerMessageCount: Int = 0,
        peerResolutionRate: Double? = nil,
        circuitBreakCount: Int = 0,
        ignoredMentionRate: Double = 0,
        consensusStatus: CollaborationConsensusStatus? = nil,
        humanInterventions: Int = 0
    ) {
        self.roomMessageCount = roomMessageCount
        self.peerMessageCount = peerMessageCount
        self.peerResolutionRate = peerResolutionRate
        self.circuitBreakCount = circuitBreakCount
        self.ignoredMentionRate = ignoredMentionRate
        self.consensusStatus = consensusStatus
        self.humanInterventions = humanInterventions
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.roomMessageCount = try container.decodeIfPresent(Int.self, forKey: .roomMessageCount) ?? 0
        self.peerMessageCount = try container.decodeIfPresent(Int.self, forKey: .peerMessageCount) ?? 0
        self.peerResolutionRate = try container.decodeIfPresent(Double.self, forKey: .peerResolutionRate)
        self.circuitBreakCount = try container.decodeIfPresent(Int.self, forKey: .circuitBreakCount) ?? 0
        self.ignoredMentionRate = try container.decodeIfPresent(Double.self, forKey: .ignoredMentionRate) ?? 0
        self.consensusStatus = try? container.decodeIfPresent(CollaborationConsensusStatus.self, forKey: .consensusStatus)
        self.humanInterventions = try container.decodeIfPresent(Int.self, forKey: .humanInterventions) ?? 0
    }
}

/// Dimension 3 of `TaskCollaborationScorecard`: outcome quality & review loops.
public struct CollaborationQuality: Codable, Sendable, Equatable {
    public let firstPassRate: Double?
    public let totalFastFixRounds: Int
    public let reviewRejections: Int
    public let hasAlerts: Bool

    enum CodingKeys: String, CodingKey {
        case firstPassRate = "first_pass_rate"
        case totalFastFixRounds = "total_fast_fix_rounds"
        case reviewRejections = "review_rejections"
        case hasAlerts = "has_alerts"
    }

    public init(
        firstPassRate: Double? = nil,
        totalFastFixRounds: Int = 0,
        reviewRejections: Int = 0,
        hasAlerts: Bool = false
    ) {
        self.firstPassRate = firstPassRate
        self.totalFastFixRounds = totalFastFixRounds
        self.reviewRejections = reviewRejections
        self.hasAlerts = hasAlerts
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.firstPassRate = try container.decodeIfPresent(Double.self, forKey: .firstPassRate)
        self.totalFastFixRounds = try container.decodeIfPresent(Int.self, forKey: .totalFastFixRounds) ?? 0
        self.reviewRejections = try container.decodeIfPresent(Int.self, forKey: .reviewRejections) ?? 0
        self.hasAlerts = try container.decodeIfPresent(Bool.self, forKey: .hasAlerts) ?? false
    }
}

/// Dimension 4 of `TaskCollaborationScorecard`: coordination tax, cache hit & wasted work.
public struct CollaborationCostEfficiency: Codable, Sendable, Equatable {
    public let coordinationTaxPct: Double
    public let totalCostUsd: Double
    public let wastedWorkPct: Double
    public let promptCacheHitRate: Double

    enum CodingKeys: String, CodingKey {
        case coordinationTaxPct = "coordination_tax_pct"
        case totalCostUsd = "total_cost_usd"
        case wastedWorkPct = "wasted_work_pct"
        case promptCacheHitRate = "prompt_cache_hit_rate"
    }

    public init(
        coordinationTaxPct: Double = 0,
        totalCostUsd: Double = 0,
        wastedWorkPct: Double = 0,
        promptCacheHitRate: Double = 0
    ) {
        self.coordinationTaxPct = coordinationTaxPct
        self.totalCostUsd = totalCostUsd
        self.wastedWorkPct = wastedWorkPct
        self.promptCacheHitRate = promptCacheHitRate
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.coordinationTaxPct = try container.decodeIfPresent(Double.self, forKey: .coordinationTaxPct) ?? 0
        self.totalCostUsd = try container.decodeIfPresent(Double.self, forKey: .totalCostUsd) ?? 0
        self.wastedWorkPct = try container.decodeIfPresent(Double.self, forKey: .wastedWorkPct) ?? 0
        self.promptCacheHitRate = try container.decodeIfPresent(Double.self, forKey: .promptCacheHitRate) ?? 0
    }
}

/// 4-Dimension task collaboration scorecard returned by `POST /api/v1/metrics/task_collaboration`.
public struct TaskCollaborationScorecard: Codable, Sendable, Equatable {
    public let taskId: String
    public let coordinatorMode: String
    public let status: String
    public let deliverySpeed: CollaborationDeliverySpeed
    public let collaborationAutonomy: CollaborationAutonomy
    public let quality: CollaborationQuality
    public let costEfficiency: CollaborationCostEfficiency

    enum CodingKeys: String, CodingKey {
        case taskId = "task_id"
        case coordinatorMode = "coordinator_mode"
        case status
        case deliverySpeed = "delivery_speed"
        case collaborationAutonomy = "collaboration_autonomy"
        case quality
        case costEfficiency = "cost_efficiency"
    }

    /// True whenever circuit breaks, ignored mentions, or review rejections require operator visibility.
    public var hasAlerts: Bool {
        quality.hasAlerts
            || collaborationAutonomy.circuitBreakCount > 0
            || collaborationAutonomy.ignoredMentionRate > 0
            || quality.reviewRejections > 0
    }

    public init(
        taskId: String,
        coordinatorMode: String = "employee",
        status: String = "running",
        deliverySpeed: CollaborationDeliverySpeed = CollaborationDeliverySpeed(),
        collaborationAutonomy: CollaborationAutonomy = CollaborationAutonomy(),
        quality: CollaborationQuality = CollaborationQuality(),
        costEfficiency: CollaborationCostEfficiency = CollaborationCostEfficiency()
    ) {
        self.taskId = taskId
        self.coordinatorMode = coordinatorMode
        self.status = status
        self.deliverySpeed = deliverySpeed
        self.collaborationAutonomy = collaborationAutonomy
        self.quality = quality
        self.costEfficiency = costEfficiency
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        self.taskId = try container.decodeIfPresent(String.self, forKey: .taskId) ?? ""
        self.coordinatorMode = try container.decodeIfPresent(String.self, forKey: .coordinatorMode) ?? "planner"
        self.status = try container.decodeIfPresent(String.self, forKey: .status) ?? ""
        self.deliverySpeed = try container.decodeIfPresent(CollaborationDeliverySpeed.self, forKey: .deliverySpeed)
            ?? CollaborationDeliverySpeed()
        self.collaborationAutonomy = try container.decodeIfPresent(CollaborationAutonomy.self, forKey: .collaborationAutonomy)
            ?? CollaborationAutonomy()
        self.quality = try container.decodeIfPresent(CollaborationQuality.self, forKey: .quality)
            ?? CollaborationQuality()
        self.costEfficiency = try container.decodeIfPresent(CollaborationCostEfficiency.self, forKey: .costEfficiency)
            ?? CollaborationCostEfficiency()
    }
}
