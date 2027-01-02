import Foundation

/// Injectable HTTP transport protocol so `LooperAPIClient` is 100% unit-testable offline.
public protocol URLSessionProtocol: Sendable {
    func data(for request: URLRequest) async throws -> (Data, URLResponse)
}

extension URLSession: URLSessionProtocol {}

/// Alias matching the remote-access RFC naming.
public typealias APIError = LooperAPIError

/// Typed errors produced by `LooperAPIClient`.
public enum LooperAPIError: Error, LocalizedError, Sendable, Equatable {
    case missingToken
    case unauthorized
    case invalidPairingCode(String)
    case httpsRequired(String)
    case privateLanHttpDisabled
    case deviceReadOnly(String)
    case forbidden(code: String, message: String)
    case tunnelOffline(slug: String?)
    case fileConflict(currentSha256: String?, message: String)
    case botMemoryConflict(BotMemoryConflict)
    case workItemConflict(WorkItemConflict)
    case worktreeDirty(WorktreeDirtyConflict)
    case apiError(code: String, message: String, statusCode: Int)
    case needsConfirmation(confirmationId: String, impact: String)
    case httpError(statusCode: Int, message: String)
    case invalidResponse
    case decodingError(String)
    case networkError(String)

    public var isTunnelOffline: Bool {
        if case .tunnelOffline = self {
            return true
        }
        return false
    }

    /// Extracts a typed `BotMemoryConflict` when this error is `.botMemoryConflict`.
    public var botMemoryConflict: BotMemoryConflict? {
        if case .botMemoryConflict(let conflict) = self {
            return conflict
        }
        return nil
    }

    /// Extracts a typed `WorkItemConflict` when this error is `.workItemConflict`.
    public var workItemConflict: WorkItemConflict? {
        if case .workItemConflict(let conflict) = self {
            return conflict
        }
        return nil
    }

    /// Extracts a typed `WorktreeDirtyConflict` when this error is `.worktreeDirty`.
    public var worktreeDirtyConflict: WorktreeDirtyConflict? {
        if case .worktreeDirty(let conflict) = self {
            return conflict
        }
        return nil
    }

    /// Extracts a typed `ConfirmationChallenge` when this error is `.needsConfirmation`.
    public var confirmationChallenge: ConfirmationChallenge? {
        if case .needsConfirmation(let confirmationId, let impact) = self {
            return ConfirmationChallenge(confirmationId: confirmationId, impact: impact)
        }
        return nil
    }

    public var isFatalAuthError: Bool {
        switch self {
        case .unauthorized, .missingToken, .httpsRequired, .privateLanHttpDisabled, .deviceReadOnly, .forbidden:
            return true
        default:
            return false
        }
    }

    /// True when the error represents an authentication or permission rejection
    /// that must never be masked by endpoint failover.
    public var isAuthOrPolicyError: Bool {
        switch self {
        case .unauthorized, .missingToken, .invalidPairingCode, .httpsRequired, .privateLanHttpDisabled, .deviceReadOnly, .forbidden:
            return true
        default:
            return false
        }
    }

    /// True when trying an alternate endpoint (e.g. Direct LAN or Relay fallback) may succeed.
    public var isRetryableEndpointError: Bool {
        switch self {
        case .networkError, .invalidResponse, .tunnelOffline:
            return true
        case .httpError(let statusCode, _):
            return statusCode >= 500 || statusCode == 408
        default:
            return false
        }
    }

    public var errorDescription: String? {
        switch self {
        case .missingToken:
            return "No device token found for this server. Please pair again."
        case .unauthorized:
            return "This device token was revoked or is no longer valid. Please pair again."
        case .invalidPairingCode(let message):
            return message.isEmpty
                ? "Invalid or expired pairing code. Please generate a new code and try again."
                : message
        case .httpsRequired(let message):
            return message.isEmpty ? "HTTPS is required to connect to a remote Looper instance." : message
        case .privateLanHttpDisabled:
            return "Plaintext LAN HTTP is disabled on your Looper host. Enable 'Allow Private LAN HTTP' in Settings → Mobile Devices, or enable self-signed TLS."
        case .deviceReadOnly(let message):
            return message.isEmpty ? "This device is paired with read-only access." : message
        case .forbidden(_, let message):
            return message.isEmpty ? "Action forbidden." : message
        case .tunnelOffline(let slug):
            if let slug, !slug.isEmpty {
                return "Host '\(slug)' is currently offline. Check that Looper is running on your computer."
            }
            return "Host is currently offline. Check that Looper is running on your computer."
        case .fileConflict(_, let message):
            return message.isEmpty
                ? "File changed on disk since it was loaded. Reload the latest version before saving."
                : message
        case .botMemoryConflict(let conflict):
            if !conflict.message.isEmpty {
                return conflict.message
            }
            if let version = conflict.currentVersion {
                return "Bot memory changed concurrently (current version v\(version)). Reload the latest version before saving."
            }
            return "Bot memory changed concurrently. Reload the latest version before saving."
        case .workItemConflict(let conflict):
            if !conflict.message.isEmpty {
                return conflict.message
            }
            if let version = conflict.currentVersion {
                return "Work item changed concurrently (current version v\(version)). Refresh and try again."
            }
            return "Work item changed concurrently. Refresh and try again."
        case .worktreeDirty(let conflict):
            return conflict.message.isEmpty
                ? "Direct-chat worktree has uncommitted changes or unmerged commits."
                : conflict.message
        case .apiError(_, let message, _):
            return message
        case .needsConfirmation(_, let impact):
            return "Operator confirmation required: \(impact)"
        case .httpError(let statusCode, let message):
            return "HTTP \(statusCode): \(message)"
        case .invalidResponse:
            return "Received an invalid HTTP response from Looper."
        case .decodingError(let detail):
            return "Failed to decode Looper response: \(detail)"
        case .networkError(let detail):
            return "Network error: \(detail)"
        }
    }
}

/// Typed events emitted while streaming a unified Manager chat reply.
public enum ManagerReplyEvent: Sendable, Equatable {
    case turnStarted(canStop: Bool, canSteer: Bool)
    case phase(label: String, activity: String?, tool: String?)
    case thinking(delta: String)
    case toolStart(toolUseId: String, name: String, label: String)
    case tool(toolUseId: String? = nil, name: String, isError: Bool)
    case delta(String)
    case final(text: String, outcome: String?)
    case incompleteStream(reason: String)
    case resyncRequired(reason: String)
    case heartbeat

    /// True when the outcome indicates the server generated a reply but failed to persist it to history.
    public static func isUnsavedOutcome(_ outcome: String?) -> Bool {
        guard let normalized = outcome?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
              !normalized.isEmpty else {
            return false
        }
        return ["unsaved", "save_failed", "persistence_failed", "not_saved"].contains(normalized)
    }

    /// True when the outcome indicates a terminal error or refusal rather than a normal answer.
    public static func isFailureOutcome(_ outcome: String?) -> Bool {
        guard let normalized = outcome?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
              !normalized.isEmpty else {
            return false
        }
        return ["error", "failed", "refused", "rejected", "timeout", "timed_out", "interrupted", "cancelled"].contains(normalized)
    }
}

/// Client protocol used by `LooperStore` so tests can inject deterministic stubs.
public protocol LooperClientProtocol: Sendable {
    func exchangePairingCode(
        baseURL: URL,
        request: PairExchangeRequest
    ) async throws -> PairExchangeResponse

    func exchangePairingCode(
        baseURL: URL,
        request: PairExchangeRequest,
        pinnedCertSHA256: String?
    ) async throws -> PairExchangeResponse

    func fetchBootstrap() async throws -> BootstrapSnapshot
    func fetchBootstrap(at baseURL: URL, bearerToken: String) async throws -> BootstrapSnapshot
    func fetchBootstrap(
        at baseURL: URL,
        bearerToken: String,
        pinnedCertSHA256: String?,
        timeout: TimeInterval?
    ) async throws -> BootstrapSnapshot
    func resolveReachableEndpoint(for profile: ServerProfile) async throws -> (url: URL, snapshot: BootstrapSnapshot)
    func resolveReachableEndpoint(
        for profile: ServerProfile,
        networkInterface: NetworkInterfaceClass
    ) async throws -> (endpoint: ServerEndpoint, snapshot: BootstrapSnapshot)
    func fetchTaskDetail(taskId: String) async throws -> TaskSummary
    func fetchChatHistory(sessionId: String, limit: Int) async throws -> ChatHistoryResponse
    func fetchChatHistory(sessionId: String, managerId: String?, limit: Int) async throws -> ChatHistoryResponse
    func fetchHealth() async throws -> ServerHealthSummary

    func confirmAction(id: String) async throws -> EmptyResult

    func listManagers() async throws -> [ManagerInfo]
    func listManagerSessions(managerId: String?) async throws -> [ManagerSessionInfo]
    func createManagerSession(name: String, profileId: String?, managerId: String?) async throws -> ManagerSessionInfo
    func renameManagerSession(sessionId: String, name: String, managerId: String?) async throws -> ManagerSessionInfo
    func archiveManagerSession(sessionId: String, managerId: String?) async throws -> ManagerSessionInfo
    func restoreManagerSession(sessionId: String, managerId: String?) async throws -> ManagerSessionInfo
    func forkOperatorSession(
        sessionId: String,
        manager: String?,
        upToMessageId: String?,
        title: String?
    ) async throws -> ForkSessionResponse

    func sendManagerMessage(
        text: String,
        sessionId: String?,
        messageId: String?,
        attachments: [ChatAttachmentUpload],
        language: String,
        delivery: String?
    ) async throws -> ChatSendResponse

    func sendOperatorMessage(
        text: String,
        sessionId: String?,
        managerId: String?,
        messageId: String?,
        attachments: [ChatAttachmentUpload],
        language: String,
        delivery: ChatDeliveryMode?
    ) async throws -> ChatSendResponse

    func streamManagerReply(correlationId: String) -> AsyncThrowingStream<ManagerReplyEvent, any Error>
    func stopManagerTurn(messageId: String) async throws

    func fetchTaskDiff(taskId: String, path: String?) async throws -> TaskDiffResponse
    func listTaskFiles(taskId: String, path: String?) async throws -> TaskFilesListResponse
    func readTaskFile(taskId: String, path: String) async throws -> TaskFileContentResponse
    func writeTaskFile(
        taskId: String,
        path: String,
        content: String,
        expectedSha256: String
    ) async throws -> TaskFileWriteResponse
    func sendTaskDiffComment(
        taskId: String,
        path: String,
        line: Int,
        comment: String
    ) async throws -> TaskInstructResponse
    func fetchTaskGitStatus(taskId: String) async throws -> TaskGitStatusResponse
    func fetchTaskPRStatus(taskId: String) async throws -> TaskPRStatusResponse
    func controlTask(taskId: String, action: String) async throws

    func listDesktopApprovals() async throws -> [DesktopApprovalItem]
    func approveDesktopApproval(
        id: String,
        scope: DesktopApprovalScope,
        kind: String,
        bindingHash: String?
    ) async throws -> DesktopApprovalDecisionResponse
    func denyDesktopApproval(
        id: String,
        kind: String,
        bindingHash: String?
    ) async throws -> DesktopApprovalDecisionResponse

    func listCostHolds() async throws -> [CostHoldItem]
    func decideCostHold(holdId: Int, decision: String, newLimitUsd: Double?) async throws -> CostHoldItem
    func releaseCostHold(taskId: String) async throws
    func sendTestPush(deviceId: String?, dryRun: Bool) async throws -> TestPushResponse

    func listProviderPool(providerId: String?) async throws -> [ProviderPoolAccount]
    func listSchedules() async throws -> [ScheduleItem]
    func listWebhooks() async throws -> [WebhookEndpointItem]

    func fetchTasksPage(limit: Int, managerId: String?, projectId: String?) async throws -> TasksPageResponse
    func archiveTask(taskId: String) async throws -> TaskArchiveResponse
    func unarchiveTask(taskId: String) async throws -> TaskArchiveResponse
    func listArchivedTasks() async throws -> [ArchivedTaskItem]
    func listEmployeeCollabRequests(managerId: String?, collabKind: String?, limit: Int) async throws -> [EmployeeCollabRequest]

    func listLiveWorkers(taskId: String) async throws -> LiveWorkersListResponse
    func readLiveWorker(dispatchId: String, limit: Int?) async throws -> LiveWorkerReadResponse
    func sendToLiveWorker(_ request: LiveWorkerSendRequest) async throws -> LiveWorkerSendResponse
    func stopLiveWorker(_ request: LiveWorkerStopRequest) async throws -> LiveWorkerStopResponse
    func setLiveWorkerReview(_ request: SetLiveWorkerReviewRequest) async throws -> SetLiveWorkerReviewResponse

    func listSpecialists(
        scope: String?,
        projectId: String?,
        status: String?,
        roleKind: String?,
        managerId: String?
    ) async throws -> [WorkerSpecialist]
    func getSpecialist(specialistId: String, revisionsLimit: Int?) async throws -> SpecialistDetailResponse
    func closeDirectChat(dispatchId: String, force: Bool) async throws -> DirectChatCloseResponse
    func fetchTaskCollaboration(taskId: String) async throws -> TaskCollaborationScorecard
    func fetchFleetPulse(
        limit: Int?,
        botId: String?,
        projectId: String?
    ) async throws -> FleetPulseSnapshot
    func listBotSessions(
        botId: String?,
        projectId: String?,
        lifecycleState: String?,
        limit: Int?
    ) async throws -> BotSessionsListResponse
    func listSessionRouteEvents(
        botId: String?,
        sessionKey: String?,
        state: String?,
        limit: Int?
    ) async throws -> [SessionRouteEvent]
    func reassignSessionBot(_ request: SessionReassignBotRequest) async throws -> SessionReassignBotResponse
    func rerouteSessionEvent(_ request: SessionRerouteRequest) async throws -> SessionRerouteResponse

    func listBotMemories(botId: String, reconcileMirror: Bool?) async throws -> BotMemoryListResult
    func getBotMemory(
        botId: String,
        docKey: String,
        historyLimit: Int?,
        reconcileMirror: Bool?
    ) async throws -> BotMemoryGetResult
    func updateBotMemory(_ request: BotMemoryUpdateRequest) async throws -> BotMemoryUpdateResult
    func undoBotMemory(_ request: BotMemoryUndoRequest) async throws -> BotMemoryUndoResult
    func tidyBotMemory(botId: String, dryRun: Bool?, force: Bool?) async throws -> BotMemoryTidyResult
    func convergeBotMemories(botId: String?) async throws -> BotMemoryConvergeResult

    func listWorkItems(
        statuses: [String]?,
        managerId: String?,
        projectId: String?,
        needsYouOnly: Bool?,
        limit: Int?,
        cursor: String?
    ) async throws -> WorkItemsListResult
    func getWorkItem(
        itemId: String,
        includeEvents: Bool?,
        includeLinks: Bool?
    ) async throws -> WorkItemGetResult
    func answerWorkItem(_ request: WorkItemAnswerRequest) async throws -> WorkItemAnswerResult
    func doneWorkItem(
        itemId: String,
        expectedVersion: Int?,
        resolution: String?
    ) async throws -> WorkItemMutationResult
    func cancelWorkItem(
        itemId: String,
        expectedVersion: Int?,
        reason: String?
    ) async throws -> WorkItemMutationResult
    func listAutomations(
        kind: String?,
        enabled: Bool?,
        managerId: String?,
        projectId: String?,
        limit: Int?
    ) async throws -> AutomationsListResult
    func listContractGateDecisions(
        managerId: String?,
        actionClass: String?,
        basisKind: String?,
        demotedOnly: Bool?,
        limit: Int?
    ) async throws -> ContractGateDecisionsListResult

    func listBotMailThreads(
        botId: String?,
        status: String?,
        workItemId: String?,
        limit: Int?,
        cursor: String?
    ) async throws -> BotMailThreadsListResult
    func getBotMailThread(threadId: String) async throws -> BotMailThreadGetResult
    func closeBotMailThread(threadId: String, reason: String?) async throws -> BotMailThreadCloseResult
    func listBotRooms(
        status: String?,
        botId: String?,
        workItemId: String?,
        limit: Int?
    ) async throws -> BotGroupRoomsListResult
    func getBotRoom(roomId: String, limit: Int?) async throws -> BotGroupRoomGetResult
    func postBotRoomMessage(
        roomId: String,
        body: String,
        replyToMessageId: String?,
        idempotencyKey: String?
    ) async throws -> BotGroupRoomPostResult

    func fetchIntelligenceLoop(days: Int) async -> OptionalCapabilityResult<IntelligenceLoopSnapshot>
    func fetchDesktopDoctor() async -> OptionalCapabilityResult<DesktopDoctorSnapshot>
    func fetchEmbeddedBrowserTabs(taskId: String?) async -> OptionalCapabilityResult<[EmbeddedBrowserTabSummary]>
    func fetchBrowserAnnotations(
        taskId: String,
        tabId: String?,
        limit: Int
    ) async -> OptionalCapabilityResult<[BrowserAnnotationSummary]>
    func fetchLatestBrowserVerification(
        taskId: String,
        tabId: String?
    ) async -> OptionalCapabilityResult<BrowserVerificationSummary?>

    func fetchTaskBoard(
        projectId: String?,
        botId: String?,
        needsYouOnly: Bool?,
        includeDone: Bool?,
        search: String?,
        limit: Int?
    ) async throws -> TaskBoardResponse
    func submitNeedsYouDecision(
        itemId: String,
        askId: String,
        choiceId: String,
        note: String?,
        expectedVersion: Int?
    ) async throws -> WorkItemAnswerResult
    func sendMidTurnSteer(
        taskId: String,
        dispatchId: String,
        message: String,
        deliveryMode: MidTurnSteerDeliveryMode
    ) async throws -> MidTurnSteerReceipt
    func fetchTaskTraceSummary(taskId: String) async -> OptionalCapabilityResult<LLMTraceSummarySnapshot>

    func sendOperatorChat(
        text: String,
        target: OperatorChatTarget,
        sessionId: String?,
        messageId: String?,
        language: String,
        delivery: ChatDeliveryMode?
    ) async throws -> ChatSendResponse

    func replyGate(
        taskId: String,
        gate: String,
        text: String,
        agendaItem: String?,
        option: String?
    ) async throws -> GateReplyResponse

    func endGate(taskId: String, gate: String, text: String?) async throws -> GateReplyResponse

    func confirmClientRequest(requestId: String) async throws -> ClientRequestDecisionResponse
    func declineClientRequest(requestId: String, reason: String?) async throws -> ClientRequestDecisionResponse

    func registerPushToken(_ registration: PushTokenRegistration) async throws
    func disconnect() async throws

    func streamServerEvents(lastEventId: String?) -> AsyncThrowingStream<SSEStreamOutput, any Error>
}

public extension LooperClientProtocol {
    func exchangePairingCode(
        baseURL: URL,
        request: PairExchangeRequest,
        pinnedCertSHA256: String?
    ) async throws -> PairExchangeResponse {
        try await exchangePairingCode(baseURL: baseURL, request: request)
    }

    func fetchBootstrap(
        at baseURL: URL,
        bearerToken: String,
        pinnedCertSHA256: String?,
        timeout: TimeInterval?
    ) async throws -> BootstrapSnapshot {
        try await fetchBootstrap(at: baseURL, bearerToken: bearerToken)
    }

    func resolveReachableEndpoint(
        for profile: ServerProfile,
        networkInterface: NetworkInterfaceClass
    ) async throws -> (endpoint: ServerEndpoint, snapshot: BootstrapSnapshot) {
        let resolved = try await resolveReachableEndpoint(for: profile)
        let endpoint: ServerEndpoint
        if let existing = profile.endpoint(for: resolved.url) {
            endpoint = existing
        } else {
            endpoint = try ServerEndpoint(url: resolved.url)
        }
        return (endpoint, resolved.snapshot)
    }

    func fetchChatHistory(sessionId: String, managerId: String?, limit: Int) async throws -> ChatHistoryResponse {
        try await fetchChatHistory(sessionId: sessionId, limit: limit)
    }

    func confirmAction(id: String) async throws -> EmptyResult {
        EmptyResult()
    }

    func listManagers() async throws -> [ManagerInfo] { [] }
    func listManagerSessions(managerId: String? = nil) async throws -> [ManagerSessionInfo] { [] }
    func createManagerSession(
        name: String,
        profileId: String? = nil,
        managerId: String? = nil
    ) async throws -> ManagerSessionInfo {
        ManagerSessionInfo(key: "operator:web:op-stub", kind: "operator", name: name, sessionId: "op-stub")
    }
    func renameManagerSession(
        sessionId: String,
        name: String,
        managerId: String? = nil
    ) async throws -> ManagerSessionInfo {
        ManagerSessionInfo(key: "operator:web:\(sessionId)", kind: "operator", name: name, sessionId: sessionId)
    }
    func archiveManagerSession(
        sessionId: String,
        managerId: String? = nil
    ) async throws -> ManagerSessionInfo {
        ManagerSessionInfo(key: "operator:web:\(sessionId)", kind: "operator", name: sessionId, sessionId: sessionId, state: "archived")
    }
    func restoreManagerSession(
        sessionId: String,
        managerId: String? = nil
    ) async throws -> ManagerSessionInfo {
        ManagerSessionInfo(key: "operator:web:\(sessionId)", kind: "operator", name: sessionId, sessionId: sessionId, state: "active")
    }
    func forkOperatorSession(
        sessionId: String,
        manager: String? = nil,
        upToMessageId: String? = nil,
        title: String? = nil
    ) async throws -> ForkSessionResponse {
        ForkSessionResponse(
            sessionId: "op-fork-\(UUID().uuidString.prefix(8).lowercased())",
            manager: manager ?? "manager",
            sourceSessionId: sessionId,
            copiedCount: 0,
            title: title ?? "Fork"
        )
    }

    func sendOperatorMessage(
        text: String,
        sessionId: String? = nil,
        managerId: String? = nil,
        messageId: String? = nil,
        attachments: [ChatAttachmentUpload] = [],
        language: String = "zh",
        delivery: ChatDeliveryMode? = nil
    ) async throws -> ChatSendResponse {
        try await sendManagerMessage(
            text: text,
            sessionId: sessionId,
            messageId: messageId,
            attachments: attachments,
            language: language,
            delivery: delivery?.rawValue
        )
    }

    func fetchTaskDiff(taskId: String, path: String? = nil) async throws -> TaskDiffResponse {
        TaskDiffResponse(taskId: taskId)
    }
    func listTaskFiles(taskId: String, path: String? = nil) async throws -> TaskFilesListResponse {
        TaskFilesListResponse(taskId: taskId)
    }
    func readTaskFile(taskId: String, path: String) async throws -> TaskFileContentResponse {
        TaskFileContentResponse(taskId: taskId, path: path)
    }
    func writeTaskFile(
        taskId: String,
        path: String,
        content: String,
        expectedSha256: String
    ) async throws -> TaskFileWriteResponse {
        TaskFileWriteResponse(path: path, sha256: expectedSha256, bytesWritten: content.utf8.count)
    }
    func sendTaskDiffComment(
        taskId: String,
        path: String,
        line: Int,
        comment: String
    ) async throws -> TaskInstructResponse {
        TaskInstructResponse(taskId: taskId, supplementId: "1", note: "sent")
    }
    func fetchTaskGitStatus(taskId: String) async throws -> TaskGitStatusResponse {
        TaskGitStatusResponse(taskId: taskId)
    }
    func fetchTaskPRStatus(taskId: String) async throws -> TaskPRStatusResponse {
        TaskPRStatusResponse(taskId: taskId, kind: "no_pr")
    }
    func controlTask(taskId: String, action: String) async throws {}

    func listDesktopApprovals() async throws -> [DesktopApprovalItem] { [] }
    func approveDesktopApproval(
        id: String,
        scope: DesktopApprovalScope = .once,
        kind: String = "action",
        bindingHash: String? = nil
    ) async throws -> DesktopApprovalDecisionResponse {
        DesktopApprovalDecisionResponse(status: "ok")
    }
    func denyDesktopApproval(
        id: String,
        kind: String = "action",
        bindingHash: String? = nil
    ) async throws -> DesktopApprovalDecisionResponse {
        DesktopApprovalDecisionResponse(status: "ok", approvedByOperator: false, confirmed: false)
    }

    func listCostHolds() async throws -> [CostHoldItem] { [] }
    func decideCostHold(holdId: Int, decision: String, newLimitUsd: Double? = nil) async throws -> CostHoldItem {
        CostHoldItem(holdId: holdId, scopeRef: "", state: decision == "continue" ? "continued" : "stopped")
    }
    func releaseCostHold(taskId: String) async throws {}
    func sendTestPush(deviceId: String? = nil, dryRun: Bool = false) async throws -> TestPushResponse {
        TestPushResponse(dryRun: dryRun, attempted: 1, sent: dryRun ? 0 : 1, skipped: dryRun ? 1 : 0)
    }

    func listProviderPool(providerId: String? = nil) async throws -> [ProviderPoolAccount] { [] }
    func listSchedules() async throws -> [ScheduleItem] { [] }
    func listWebhooks() async throws -> [WebhookEndpointItem] { [] }

    func fetchTasksPage(
        limit: Int = 50,
        managerId: String? = nil,
        projectId: String? = nil
    ) async throws -> TasksPageResponse {
        TasksPageResponse()
    }

    func archiveTask(taskId: String) async throws -> TaskArchiveResponse {
        throw LooperAPIError.apiError(code: "unsupported", message: "Not implemented", statusCode: 501)
    }

    func unarchiveTask(taskId: String) async throws -> TaskArchiveResponse {
        throw LooperAPIError.apiError(code: "unsupported", message: "Not implemented", statusCode: 501)
    }

    func listArchivedTasks() async throws -> [ArchivedTaskItem] { [] }

    func listEmployeeCollabRequests(
        managerId: String? = nil,
        collabKind: String? = nil,
        limit: Int = 30
    ) async throws -> [EmployeeCollabRequest] {
        []
    }

    func listLiveWorkers(taskId: String) async throws -> LiveWorkersListResponse {
        LiveWorkersListResponse(taskId: taskId)
    }

    func readLiveWorker(dispatchId: String, limit: Int? = nil) async throws -> LiveWorkerReadResponse {
        throw LooperAPIError.apiError(code: "unsupported", message: "Not implemented", statusCode: 501)
    }

    func sendToLiveWorker(_ request: LiveWorkerSendRequest) async throws -> LiveWorkerSendResponse {
        throw LooperAPIError.apiError(code: "unsupported", message: "Not implemented", statusCode: 501)
    }

    func stopLiveWorker(_ request: LiveWorkerStopRequest) async throws -> LiveWorkerStopResponse {
        throw LooperAPIError.apiError(code: "unsupported", message: "Not implemented", statusCode: 501)
    }

    func setLiveWorkerReview(_ request: SetLiveWorkerReviewRequest) async throws -> SetLiveWorkerReviewResponse {
        throw LooperAPIError.apiError(code: "unsupported", message: "Not implemented", statusCode: 501)
    }

    func listSpecialists(
        scope: String? = "all",
        projectId: String? = nil,
        status: String? = "active",
        roleKind: String? = nil,
        managerId: String? = nil
    ) async throws -> [WorkerSpecialist] {
        []
    }

    func getSpecialist(
        specialistId: String,
        revisionsLimit: Int? = nil
    ) async throws -> SpecialistDetailResponse {
        throw LooperAPIError.apiError(code: "unsupported", message: "Not implemented", statusCode: 501)
    }

    func closeDirectChat(
        dispatchId: String,
        force: Bool = false
    ) async throws -> DirectChatCloseResponse {
        throw LooperAPIError.apiError(code: "unsupported", message: "Not implemented", statusCode: 501)
    }

    func fetchTaskCollaboration(taskId: String) async throws -> TaskCollaborationScorecard {
        throw LooperAPIError.apiError(code: "unsupported", message: "Not implemented", statusCode: 501)
    }

    func fetchFleetPulse(
        limit: Int? = nil,
        botId: String? = nil,
        projectId: String? = nil
    ) async throws -> FleetPulseSnapshot {
        FleetPulseSnapshot()
    }

    func listBotSessions(
        botId: String? = nil,
        projectId: String? = nil,
        lifecycleState: String? = "active",
        limit: Int? = 50
    ) async throws -> BotSessionsListResponse {
        BotSessionsListResponse()
    }

    func listSessionRouteEvents(
        botId: String? = nil,
        sessionKey: String? = nil,
        state: String? = nil,
        limit: Int? = 20
    ) async throws -> [SessionRouteEvent] {
        []
    }

    func reassignSessionBot(_ request: SessionReassignBotRequest) async throws -> SessionReassignBotResponse {
        throw LooperAPIError.apiError(code: "unsupported", message: "Not implemented", statusCode: 501)
    }

    func rerouteSessionEvent(_ request: SessionRerouteRequest) async throws -> SessionRerouteResponse {
        throw LooperAPIError.apiError(code: "unsupported", message: "Not implemented", statusCode: 501)
    }

    func listBotMemories(botId: String, reconcileMirror: Bool? = nil) async throws -> BotMemoryListResult {
        BotMemoryListResult.unsupported(botId: botId)
    }

    func getBotMemory(
        botId: String,
        docKey: String,
        historyLimit: Int? = nil,
        reconcileMirror: Bool? = nil
    ) async throws -> BotMemoryGetResult {
        BotMemoryGetResult.unsupported(botId: botId, docKey: docKey)
    }

    func updateBotMemory(_ request: BotMemoryUpdateRequest) async throws -> BotMemoryUpdateResult {
        throw LooperAPIError.apiError(code: "unsupported", message: "Not implemented", statusCode: 501)
    }

    func undoBotMemory(_ request: BotMemoryUndoRequest) async throws -> BotMemoryUndoResult {
        throw LooperAPIError.apiError(code: "unsupported", message: "Not implemented", statusCode: 501)
    }

    func tidyBotMemory(botId: String, dryRun: Bool? = true, force: Bool? = true) async throws -> BotMemoryTidyResult {
        BotMemoryTidyResult.unsupported(botId: botId)
    }

    func convergeBotMemories(botId: String? = nil) async throws -> BotMemoryConvergeResult {
        BotMemoryConvergeResult.unsupported()
    }

    func listWorkItems(
        statuses: [String]? = nil,
        managerId: String? = nil,
        projectId: String? = nil,
        needsYouOnly: Bool? = nil,
        limit: Int? = nil,
        cursor: String? = nil
    ) async throws -> WorkItemsListResult {
        WorkItemsListResult.unsupported()
    }

    func getWorkItem(
        itemId: String,
        includeEvents: Bool? = nil,
        includeLinks: Bool? = nil
    ) async throws -> WorkItemGetResult {
        WorkItemGetResult.unsupported()
    }

    func answerWorkItem(_ request: WorkItemAnswerRequest) async throws -> WorkItemAnswerResult {
        throw LooperAPIError.apiError(code: "unsupported", message: "Not implemented", statusCode: 501)
    }

    func doneWorkItem(
        itemId: String,
        expectedVersion: Int? = nil,
        resolution: String? = nil
    ) async throws -> WorkItemMutationResult {
        throw LooperAPIError.apiError(code: "unsupported", message: "Not implemented", statusCode: 501)
    }

    func cancelWorkItem(
        itemId: String,
        expectedVersion: Int? = nil,
        reason: String? = nil
    ) async throws -> WorkItemMutationResult {
        throw LooperAPIError.apiError(code: "unsupported", message: "Not implemented", statusCode: 501)
    }

    func listAutomations(
        kind: String? = nil,
        enabled: Bool? = nil,
        managerId: String? = nil,
        projectId: String? = nil,
        limit: Int? = nil
    ) async throws -> AutomationsListResult {
        AutomationsListResult.unsupported()
    }

    func fetchIntelligenceLoop(days: Int = 7) async -> OptionalCapabilityResult<IntelligenceLoopSnapshot> {
        .unsupported
    }

    func fetchDesktopDoctor() async -> OptionalCapabilityResult<DesktopDoctorSnapshot> {
        .unsupported
    }

    func fetchEmbeddedBrowserTabs(taskId: String? = nil) async -> OptionalCapabilityResult<[EmbeddedBrowserTabSummary]> {
        .unsupported
    }

    func fetchBrowserAnnotations(
        taskId: String,
        tabId: String? = nil,
        limit: Int = 20
    ) async -> OptionalCapabilityResult<[BrowserAnnotationSummary]> {
        .unsupported
    }

    func fetchLatestBrowserVerification(
        taskId: String,
        tabId: String? = nil
    ) async -> OptionalCapabilityResult<BrowserVerificationSummary?> {
        .unsupported
    }

    func fetchTaskBoard(
        projectId: String? = nil,
        botId: String? = nil,
        needsYouOnly: Bool? = nil,
        includeDone: Bool? = nil,
        search: String? = nil,
        limit: Int? = nil
    ) async throws -> TaskBoardResponse {
        TaskBoardResponse.unsupported()
    }

    func submitNeedsYouDecision(
        itemId: String,
        askId: String = "ask-1",
        choiceId: String,
        note: String? = nil,
        expectedVersion: Int? = nil
    ) async throws -> WorkItemAnswerResult {
        try await answerWorkItem(
            WorkItemAnswerRequest(
                itemId: itemId,
                answers: [
                    WorkItemAnswer(
                        askId: askId,
                        selected: choiceId.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ? [] : [choiceId],
                        freeText: note
                    ),
                ],
                expectedVersion: expectedVersion,
                via: "ios"
            )
        )
    }

    func sendMidTurnSteer(
        taskId: String,
        dispatchId: String,
        message: String,
        deliveryMode: MidTurnSteerDeliveryMode = .steer
    ) async throws -> MidTurnSteerReceipt {
        let response = try await sendToLiveWorker(
            LiveWorkerSendRequest(
                taskId: taskId,
                to: dispatchId,
                body: message,
                kind: LiveWorkerMessageKind.instruct.rawValue,
                delivery: deliveryMode.wireDeliveryValue,
                interrupt: false
            )
        )
        let resolvedMode = response.deliveryMode.isEmpty
            ? deliveryMode
            : MidTurnSteerDeliveryMode(fromWire: response.deliveryMode)
        return MidTurnSteerReceipt(
            taskId: response.taskId.isEmpty ? taskId : response.taskId,
            dispatchId: response.matchedDispatches.first ?? dispatchId,
            deliveryMode: resolvedMode,
            rawDeliveryMode: response.deliveryMode.isEmpty ? deliveryMode.wireDeliveryValue : response.deliveryMode,
            fallbackReason: response.fallbackReason,
            interruptStatus: response.interruptStatus,
            messageId: response.messageId
        )
    }

    func fetchTaskTraceSummary(taskId: String) async -> OptionalCapabilityResult<LLMTraceSummarySnapshot> {
        .unsupported
    }

    func listBotMailThreads(
        botId: String? = nil,
        status: String? = nil,
        workItemId: String? = nil,
        limit: Int? = nil,
        cursor: String? = nil
    ) async throws -> BotMailThreadsListResult {
        BotMailThreadsListResult.unsupported()
    }

    func getBotMailThread(threadId: String) async throws -> BotMailThreadGetResult {
        BotMailThreadGetResult.unsupported()
    }

    func closeBotMailThread(
        threadId: String,
        reason: String? = nil
    ) async throws -> BotMailThreadCloseResult {
        throw LooperAPIError.apiError(code: "unsupported", message: "Not implemented", statusCode: 501)
    }

    func listBotRooms(
        status: String? = nil,
        botId: String? = nil,
        workItemId: String? = nil,
        limit: Int? = nil
    ) async throws -> BotGroupRoomsListResult {
        BotGroupRoomsListResult.unsupported()
    }

    func getBotRoom(
        roomId: String,
        limit: Int? = nil
    ) async throws -> BotGroupRoomGetResult {
        BotGroupRoomGetResult.unsupported()
    }

    func postBotRoomMessage(
        roomId: String,
        body: String,
        replyToMessageId: String? = nil,
        idempotencyKey: String? = nil
    ) async throws -> BotGroupRoomPostResult {
        throw LooperAPIError.apiError(code: "unsupported", message: "Not implemented", statusCode: 501)
    }

    func listContractGateDecisions(
        managerId: String? = nil,
        actionClass: String? = nil,
        basisKind: String? = nil,
        demotedOnly: Bool? = nil,
        limit: Int? = nil
    ) async throws -> ContractGateDecisionsListResult {
        ContractGateDecisionsListResult.unsupported()
    }

    func sendOperatorChat(
        text: String,
        target: OperatorChatTarget,
        sessionId: String? = nil,
        messageId: String? = nil,
        language: String = "zh",
        delivery: ChatDeliveryMode? = nil
    ) async throws -> ChatSendResponse {
        switch target {
        case .manager(let id):
            return try await sendOperatorMessage(
                text: text,
                sessionId: sessionId,
                managerId: id,
                messageId: messageId,
                attachments: [],
                language: language,
                delivery: delivery
            )
        case .liveWorker, .specialist:
            throw LooperAPIError.apiError(code: "unsupported", message: "Not implemented", statusCode: 501)
        }
    }
}

/// Async/await HTTP & SSE client for Looper's `/api/mobile/*` and `/api/v1/*` contracts.
public final class LooperAPIClient: LooperClientProtocol, Sendable {
    public let profile: ServerProfile?
    private let tokenStore: any TokenStore
    private let explicitSession: (any URLSessionProtocol)?
    private let sessionProvider: any EndpointSessionProvider
    private let connectionManager: ConnectionManager
    private let sseClient: SSEStreamClient
    private let onUnauthorized: (@Sendable () async -> Void)?

    public init(
        profile: ServerProfile?,
        tokenStore: any TokenStore,
        session: (any URLSessionProtocol)? = nil,
        sessionProvider: any EndpointSessionProvider = PinnedCertSessionPool.shared,
        connectionManager: ConnectionManager = ConnectionManager(),
        sseClient: SSEStreamClient? = nil,
        onUnauthorized: (@Sendable () async -> Void)? = nil
    ) {
        self.profile = profile
        self.tokenStore = tokenStore
        self.explicitSession = session
        self.sessionProvider = sessionProvider
        self.connectionManager = connectionManager
        if let sseClient {
            self.sseClient = sseClient
        } else {
            let capturedProfile = profile
            let transport = URLSessionSSETransport(
                sessionProvider: sessionProvider,
                pinProvider: { url in
                    Self.resolvePinnedCertSHA256(for: url, in: capturedProfile)
                }
            )
            self.sseClient = SSEStreamClient(transport: transport)
        }
        self.onUnauthorized = onUnauthorized
    }

    // MARK: - Pairing (Unauthenticated)

    public func exchangePairingCode(
        baseURL: URL,
        request: PairExchangeRequest
    ) async throws -> PairExchangeResponse {
        try await exchangePairingCode(baseURL: baseURL, request: request, pinnedCertSHA256: nil)
    }

    public func exchangePairingCode(
        baseURL: URL,
        request: PairExchangeRequest,
        pinnedCertSHA256: String?
    ) async throws -> PairExchangeResponse {
        let normalized = try ServerProfile.validateAndNormalizeURL(baseURL)
        let url = endpointURL(baseURL: normalized, path: "/api/mobile/pair/exchange")
        var urlRequest = URLRequest(url: url)
        urlRequest.httpMethod = "POST"
        urlRequest.setValue("application/json", forHTTPHeaderField: "Content-Type")
        urlRequest.setValue("application/json", forHTTPHeaderField: "Accept")
        urlRequest.httpBody = try JSONEncoder().encode(request)
        return try await execute(
            urlRequest,
            expecting: PairExchangeResponse.self,
            isAuthenticated: false,
            pinnedCertSHA256: pinnedCertSHA256
        )
    }

    // MARK: - Mobile Endpoints

    public func fetchBootstrap() async throws -> BootstrapSnapshot {
        let request = try authenticatedRequest(method: "GET", path: "/api/mobile/bootstrap")
        return try await execute(request, expecting: BootstrapSnapshot.self)
    }

    /// Fetches `/api/mobile/bootstrap` against an explicit URL and Bearer token (used by
    /// direct-token pairing and multi-endpoint failover probes).
    public func fetchBootstrap(at baseURL: URL, bearerToken: String) async throws -> BootstrapSnapshot {
        try await fetchBootstrap(at: baseURL, bearerToken: bearerToken, pinnedCertSHA256: nil, timeout: nil)
    }

    public func fetchBootstrap(
        at baseURL: URL,
        bearerToken: String,
        pinnedCertSHA256: String?,
        timeout: TimeInterval? = nil
    ) async throws -> BootstrapSnapshot {
        let normalized = try ServerProfile.validateAndNormalizeURL(baseURL)
        let trimmedToken = bearerToken.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedToken.isEmpty else {
            throw LooperAPIError.missingToken
        }
        var request = URLRequest(url: ServerProfile.endpointURL(baseURL: normalized, path: "/api/mobile/bootstrap"))
        request.httpMethod = "GET"
        if let timeout, timeout > 0 {
            request.timeoutInterval = timeout
        }
        request.setValue("Bearer \(trimmedToken)", forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        return try await execute(
            request,
            expecting: BootstrapSnapshot.self,
            pinnedCertSHA256: pinnedCertSHA256
        )
    }

    /// Probes reachability with lightweight `GET /api/mobile/ping` first; if the server returns 404
    /// (older Looper host without `/api/mobile/ping`), falls back seamlessly to `GET /api/mobile/bootstrap`.
    /// Returns `nil` when `/api/mobile/ping` succeeded, or the fallback `BootstrapSnapshot` when 404 fallback ran.
    public func probeEndpoint(
        at baseURL: URL,
        bearerToken: String,
        pinnedCertSHA256: String?,
        timeout: TimeInterval? = nil
    ) async throws -> BootstrapSnapshot? {
        let normalized = try ServerProfile.validateAndNormalizeURL(baseURL)
        let trimmedToken = bearerToken.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedToken.isEmpty else {
            throw LooperAPIError.missingToken
        }
        var request = URLRequest(url: ServerProfile.endpointURL(baseURL: normalized, path: "/api/mobile/ping"))
        request.httpMethod = "GET"
        if let timeout, timeout > 0 {
            request.timeoutInterval = timeout
        }
        request.setValue("Bearer \(trimmedToken)", forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        do {
            let (data, http) = try await performRaw(request, pinnedCertSHA256: pinnedCertSHA256)
            try await checkStatus(http, data: data, isAuthenticated: true)
            return nil
        } catch let error as LooperAPIError where Self.isNotFoundError(error) {
            return try await fetchBootstrap(
                at: normalized,
                bearerToken: trimmedToken,
                pinnedCertSHA256: pinnedCertSHA256,
                timeout: timeout
            )
        }
    }

    /// Probes `profile.endpoints` with direct-first routing on the current network interface.
    public func resolveReachableEndpoint(for profile: ServerProfile) async throws -> (url: URL, snapshot: BootstrapSnapshot) {
        let resolved = try await resolveReachableEndpoint(for: profile, networkInterface: .wifi)
        return (resolved.endpoint.url, resolved.snapshot)
    }

    /// Probes `profile.endpoints` using `ConnectionManager` (lightweight `/api/mobile/ping` probe with
    /// 404 fallback to `/api/mobile/bootstrap`, 3.5s LAN timeout on Wi-Fi, skipping LAN on cellular 5G,
    /// failing over on transport errors and `503 tunnel_offline`, never swallowing 401/403), then fetches
    /// the full `BootstrapSnapshot` once from the fastest reachable endpoint.
    public func resolveReachableEndpoint(
        for profile: ServerProfile,
        networkInterface: NetworkInterfaceClass
    ) async throws -> (endpoint: ServerEndpoint, snapshot: BootstrapSnapshot) {
        guard let token = try? tokenStore.load(forKey: profile.tokenKey), !token.isEmpty else {
            throw LooperAPIError.missingToken
        }

        let resolved = try await connectionManager.resolveReachableEndpoint(
            for: profile,
            network: networkInterface
        ) { endpoint, timeout in
            try await self.probeEndpoint(
                at: endpoint.url,
                bearerToken: token,
                pinnedCertSHA256: endpoint.pinnedCertSHA256,
                timeout: timeout
            )
        }

        if let fallbackBootstrap = resolved.snapshot {
            return (resolved.endpoint, fallbackBootstrap)
        }
        let snapshot = try await fetchBootstrap(
            at: resolved.endpoint.url,
            bearerToken: token,
            pinnedCertSHA256: resolved.endpoint.pinnedCertSHA256,
            timeout: connectionManager.remoteProbeTimeoutSeconds
        )
        return (resolved.endpoint, snapshot)
    }

    public func registerPushToken(_ registration: PushTokenRegistration) async throws {
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/mobile/push_token",
            body: registration
        )
        _ = try await executeAllowingEmpty(request)
    }

    public func disconnect() async throws {
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/mobile/disconnect",
            body: EmptyResult()
        )
        _ = try await executeAllowingEmpty(request)
    }

    // MARK: - V1 Operations

    public func fetchTaskDetail(taskId: String) async throws -> TaskSummary {
        struct Payload: Encodable {
            let task_id: String
        }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/tasks/detail",
            body: Payload(task_id: taskId)
        )
        return try await execute(request, expecting: TaskSummary.self)
    }

    public func fetchChatHistory(sessionId: String, limit: Int = 50) async throws -> ChatHistoryResponse {
        try await fetchChatHistory(sessionId: sessionId, managerId: nil, limit: limit)
    }

    public func fetchChatHistory(
        sessionId: String,
        managerId: String? = nil,
        limit: Int = 50
    ) async throws -> ChatHistoryResponse {
        struct Payload: Encodable {
            let session_id: String
            let manager: String?
            let limit: Int
        }
        let cleanedManager = managerId?.trimmingCharacters(in: .whitespacesAndNewlines)
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/operator_chat/messages",
            body: Payload(
                session_id: sessionId,
                manager: (cleanedManager?.isEmpty == false) ? cleanedManager : nil,
                limit: limit
            )
        )
        return try await execute(request, expecting: ChatHistoryResponse.self)
    }

    public func fetchHealth() async throws -> ServerHealthSummary {
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/system/health",
            body: EmptyResult()
        )
        return try await execute(request, expecting: ServerHealthSummary.self)
    }

    /// Confirms a pending `202 needs_confirmation` challenge via `POST /api/v1/confirm`.
    @discardableResult
    public func confirmAction(id: String) async throws -> EmptyResult {
        struct ConfirmPayload: Encodable {
            let confirmation_id: String
        }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/confirm",
            body: ConfirmPayload(confirmation_id: id)
        )
        return try await executeAllowingEmpty(request)
    }

    // MARK: - M3 Managers, Sessions, Fork & Steer

    public func listManagers() async throws -> [ManagerInfo] {
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/managers/list",
            body: EmptyResult()
        )
        let response = try await execute(request, expecting: ManagerListResponse.self)
        return response.managers
    }

    public func listManagerSessions(managerId: String? = nil) async throws -> [ManagerSessionInfo] {
        struct Payload: Encodable {
            let manager_id: String?
        }
        let cleaned = managerId?.trimmingCharacters(in: .whitespacesAndNewlines)
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/manager_sessions/list",
            body: Payload(manager_id: (cleaned?.isEmpty == false) ? cleaned : nil)
        )
        let response = try await execute(request, expecting: ManagerSessionListResponse.self)
        return response.sessions
    }

    public func createManagerSession(
        name: String,
        profileId: String? = nil,
        managerId: String? = nil
    ) async throws -> ManagerSessionInfo {
        struct Payload: Encodable {
            let name: String
            let profile_id: String?
            let manager_id: String?
        }
        let cleanedManager = managerId?.trimmingCharacters(in: .whitespacesAndNewlines)
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/manager_sessions/create",
            body: Payload(
                name: name,
                profile_id: profileId,
                manager_id: (cleanedManager?.isEmpty == false) ? cleanedManager : nil
            )
        )
        return try await execute(request, expecting: ManagerSessionInfo.self)
    }

    public func renameManagerSession(
        sessionId: String,
        name: String,
        managerId: String? = nil
    ) async throws -> ManagerSessionInfo {
        struct Payload: Encodable {
            let session_id: String
            let name: String
            let manager_id: String?
        }
        let cleanedManager = managerId?.trimmingCharacters(in: .whitespacesAndNewlines)
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/manager_sessions/rename",
            body: Payload(
                session_id: sessionId,
                name: name,
                manager_id: (cleanedManager?.isEmpty == false) ? cleanedManager : nil
            )
        )
        return try await execute(request, expecting: ManagerSessionInfo.self)
    }

    public func archiveManagerSession(
        sessionId: String,
        managerId: String? = nil
    ) async throws -> ManagerSessionInfo {
        struct Payload: Encodable {
            let session_id: String
            let manager_id: String?
        }
        let cleanedManager = managerId?.trimmingCharacters(in: .whitespacesAndNewlines)
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/manager_sessions/archive",
            body: Payload(
                session_id: sessionId,
                manager_id: (cleanedManager?.isEmpty == false) ? cleanedManager : nil
            )
        )
        return try await execute(request, expecting: ManagerSessionInfo.self)
    }

    public func restoreManagerSession(
        sessionId: String,
        managerId: String? = nil
    ) async throws -> ManagerSessionInfo {
        struct Payload: Encodable {
            let session_id: String
            let manager_id: String?
        }
        let cleanedManager = managerId?.trimmingCharacters(in: .whitespacesAndNewlines)
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/manager_sessions/restore",
            body: Payload(
                session_id: sessionId,
                manager_id: (cleanedManager?.isEmpty == false) ? cleanedManager : nil
            )
        )
        return try await execute(request, expecting: ManagerSessionInfo.self)
    }

    public func forkOperatorSession(
        sessionId: String,
        manager: String? = nil,
        upToMessageId: String? = nil,
        title: String? = nil
    ) async throws -> ForkSessionResponse {
        struct Payload: Encodable {
            let session_id: String
            let manager: String?
            let up_to_message_id: String?
            let title: String?
        }
        let cleanedManager = manager?.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanedTitle = title?.trimmingCharacters(in: .whitespacesAndNewlines)
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/operator_chat/fork_session",
            body: Payload(
                session_id: sessionId,
                manager: (cleanedManager?.isEmpty == false) ? cleanedManager : nil,
                up_to_message_id: upToMessageId,
                title: (cleanedTitle?.isEmpty == false) ? cleanedTitle : nil
            )
        )
        return try await execute(request, expecting: ForkSessionResponse.self)
    }

    public func sendOperatorMessage(
        text: String,
        sessionId: String? = nil,
        managerId: String? = nil,
        messageId: String? = nil,
        attachments: [ChatAttachmentUpload] = [],
        language: String = "zh",
        delivery: ChatDeliveryMode? = nil
    ) async throws -> ChatSendResponse {
        struct TargetPayload: Encodable {
            let kind: String
            let id: String
        }
        struct Payload: Encodable {
            let text: String
            let session_id: String?
            let message_id: String?
            let target: TargetPayload?
            let language: String
            let delivery: String?
            let attachments: [ChatAttachmentUpload]?
        }
        let cleanedManager = managerId?.trimmingCharacters(in: .whitespacesAndNewlines)
        let target: TargetPayload? = (cleanedManager?.isEmpty == false && cleanedManager != "manager")
            ? TargetPayload(kind: "manager", id: cleanedManager!)
            : nil
        let payload = Payload(
            text: text,
            session_id: sessionId,
            message_id: messageId,
            target: target,
            language: language,
            delivery: delivery?.rawValue,
            attachments: attachments.isEmpty ? nil : attachments
        )
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/operator_chat/send",
            body: payload
        )
        return try await execute(request, expecting: ChatSendResponse.self)
    }

    // MARK: - M3 Task Workspace (Diff, Files, Git, PR & Controls)

    public func fetchTaskDiff(taskId: String, path: String? = nil) async throws -> TaskDiffResponse {
        struct Payload: Encodable {
            let task_id: String
            let path: String?
        }
        let cleanedPath = path?.trimmingCharacters(in: .whitespacesAndNewlines)
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/tasks/diff",
            body: Payload(task_id: taskId, path: (cleanedPath?.isEmpty == false) ? cleanedPath : nil)
        )
        return try await execute(request, expecting: TaskDiffResponse.self)
    }

    public func listTaskFiles(taskId: String, path: String? = nil) async throws -> TaskFilesListResponse {
        struct Payload: Encodable {
            let task_id: String
            let max_entries: Int
        }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/tasks/files_list",
            body: Payload(task_id: taskId, max_entries: 500)
        )
        let response = try await execute(request, expecting: TaskFilesListResponse.self)
        guard let filterPrefix = path?.trimmingCharacters(in: .whitespacesAndNewlines),
              !filterPrefix.isEmpty else {
            return response
        }
        let normalizedPrefix = filterPrefix.hasSuffix("/") ? filterPrefix : "\(filterPrefix)/"
        let filtered = response.entries.filter {
            $0.path == filterPrefix || $0.path.hasPrefix(normalizedPrefix)
        }
        return TaskFilesListResponse(
            taskId: response.taskId,
            kind: response.kind,
            entries: filtered,
            truncated: response.truncated,
            reason: response.reason
        )
    }

    public func readTaskFile(taskId: String, path: String) async throws -> TaskFileContentResponse {
        struct Payload: Encodable {
            let task_id: String
            let path: String
        }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/tasks/file_read",
            body: Payload(task_id: taskId, path: path)
        )
        return try await execute(request, expecting: TaskFileContentResponse.self)
    }

    public func writeTaskFile(
        taskId: String,
        path: String,
        content: String,
        expectedSha256: String
    ) async throws -> TaskFileWriteResponse {
        struct Payload: Encodable {
            let task_id: String
            let path: String
            let content: String
            let expected_sha256: String
        }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/tasks/file_write",
            body: Payload(
                task_id: taskId,
                path: path,
                content: content,
                expected_sha256: expectedSha256
            )
        )
        return try await execute(request, expecting: TaskFileWriteResponse.self)
    }

    public func sendTaskDiffComment(
        taskId: String,
        path: String,
        line: Int,
        comment: String
    ) async throws -> TaskInstructResponse {
        struct Payload: Encodable {
            let task_id: String
            let text: String
        }
        let trimmedComment = comment.trimmingCharacters(in: .whitespacesAndNewlines)
        let formattedText = "[Diff comment \(path):\(max(1, line))] \(trimmedComment)"
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/ops/task_instruct",
            body: Payload(task_id: taskId, text: formattedText)
        )
        return try await execute(request, expecting: TaskInstructResponse.self)
    }

    public func fetchTaskGitStatus(taskId: String) async throws -> TaskGitStatusResponse {
        struct Payload: Encodable {
            let task_id: String
        }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/tasks/git_status",
            body: Payload(task_id: taskId)
        )
        return try await execute(request, expecting: TaskGitStatusResponse.self)
    }

    public func fetchTaskPRStatus(taskId: String) async throws -> TaskPRStatusResponse {
        struct Payload: Encodable {
            let task_id: String
        }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/tasks/pr_status",
            body: Payload(task_id: taskId)
        )
        return try await execute(request, expecting: TaskPRStatusResponse.self)
    }

    public func controlTask(taskId: String, action: String) async throws {
        struct Payload: Encodable {
            let task_id: String
        }
        let allowed = ["start", "stop", "restart", "cancel"]
        let safeAction = allowed.contains(action) ? action : "stop"
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/ops/task_control/\(safeAction)",
            body: Payload(task_id: taskId)
        )
        _ = try await executeAllowingEmpty(request)
    }

    // MARK: - M3 Mode C Desktop Approvals, Cost Holds & Test Push

    public func listDesktopApprovals() async throws -> [DesktopApprovalItem] {
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/browser/desktop_pending_list",
            body: EmptyResult()
        )
        let pending = try await execute(request, expecting: DesktopPendingResponse.self)
        return pending.items
    }

    public func approveDesktopApproval(
        id: String,
        scope: DesktopApprovalScope = .once,
        kind: String = "action",
        bindingHash: String? = nil
    ) async throws -> DesktopApprovalDecisionResponse {
        if kind == "grant" || scope == .session {
            struct GrantPayload: Encodable {
                let grant_request_id: String
                let decision: String
            }
            let request = try authenticatedRequest(
                method: "POST",
                path: "/api/v1/browser/desktop_grant_decide",
                body: GrantPayload(grant_request_id: id, decision: "approve")
            )
            return try await execute(request, expecting: DesktopApprovalDecisionResponse.self)
        }
        struct ConfirmPayload: Encodable {
            let confirmation_id: String
            let decision: String
            let expected_binding_hash: String?
        }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/browser/desktop_confirm",
            body: ConfirmPayload(
                confirmation_id: id,
                decision: "approve",
                expected_binding_hash: bindingHash
            )
        )
        return try await execute(request, expecting: DesktopApprovalDecisionResponse.self)
    }

    public func denyDesktopApproval(
        id: String,
        kind: String = "action",
        bindingHash: String? = nil
    ) async throws -> DesktopApprovalDecisionResponse {
        if kind == "grant" {
            struct GrantPayload: Encodable {
                let grant_request_id: String
                let decision: String
            }
            let request = try authenticatedRequest(
                method: "POST",
                path: "/api/v1/browser/desktop_grant_decide",
                body: GrantPayload(grant_request_id: id, decision: "reject")
            )
            return try await execute(request, expecting: DesktopApprovalDecisionResponse.self)
        }
        struct ConfirmPayload: Encodable {
            let confirmation_id: String
            let decision: String
            let expected_binding_hash: String?
        }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/browser/desktop_confirm",
            body: ConfirmPayload(
                confirmation_id: id,
                decision: "reject",
                expected_binding_hash: bindingHash
            )
        )
        return try await execute(request, expecting: DesktopApprovalDecisionResponse.self)
    }

    public func listCostHolds() async throws -> [CostHoldItem] {
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/cost_holds/list",
            body: EmptyResult()
        )
        let response = try await execute(request, expecting: CostHoldsListResponse.self)
        return response.holds
    }

    public func decideCostHold(
        holdId: Int,
        decision: String,
        newLimitUsd: Double? = nil
    ) async throws -> CostHoldItem {
        struct Payload: Encodable {
            let hold_id: Int
            let decision: String
            let new_limit_usd: Double?
        }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/cost_holds/decide",
            body: Payload(hold_id: holdId, decision: decision, new_limit_usd: newLimitUsd)
        )
        return try await execute(request, expecting: CostHoldItem.self)
    }

    public func releaseCostHold(taskId: String) async throws {
        let holds = try await listCostHolds()
        guard let matching = holds.first(where: {
            $0.state == "pending" && ($0.scopeRef == taskId || $0.taskIds.contains(taskId))
        }) else {
            throw LooperAPIError.apiError(
                code: "not_found",
                message: "No pending cost hold found for task \(taskId).",
                statusCode: 404
            )
        }
        _ = try await decideCostHold(holdId: matching.holdId, decision: "continue", newLimitUsd: nil)
    }

    public func sendTestPush(deviceId: String? = nil, dryRun: Bool = false) async throws -> TestPushResponse {
        struct Payload: Encodable {
            let device_id: String?
            let dry_run: Bool
        }
        let targetDevice = deviceId ?? profile?.deviceId
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/mobile_devices/test_push",
            body: Payload(device_id: targetDevice, dry_run: dryRun)
        )
        return try await execute(request, expecting: TestPushResponse.self)
    }

    // MARK: - M4 Ops Monitor (Provider Pool, Schedules & Webhooks)

    public func listProviderPool(providerId: String? = nil) async throws -> [ProviderPoolAccount] {
        struct Payload: Encodable {
            let provider_id: String?
        }
        let cleaned = providerId?.trimmingCharacters(in: .whitespacesAndNewlines)
        let request: URLRequest
        if let cleaned, !cleaned.isEmpty {
            request = try authenticatedRequest(
                method: "POST",
                path: "/api/v1/provider_pool/list",
                body: Payload(provider_id: cleaned)
            )
        } else {
            request = try authenticatedRequest(
                method: "POST",
                path: "/api/v1/provider_pool/list",
                body: EmptyResult()
            )
        }
        let response = try await execute(request, expecting: ProviderPoolListResponse.self)
        return response.accounts
    }

    public func listSchedules() async throws -> [ScheduleItem] {
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/schedule_admin/list",
            body: EmptyResult()
        )
        let response = try await execute(request, expecting: SchedulesListResponse.self)
        return response.schedules
    }

    public func listWebhooks() async throws -> [WebhookEndpointItem] {
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/webhooks/list",
            body: EmptyResult()
        )
        let response = try await execute(request, expecting: WebhooksListResponse.self)
        return response.webhooks
    }

    // MARK: - Tasks Page, Archival & Employee Collaboration

    public func fetchTasksPage(
        limit: Int = 50,
        managerId: String? = nil,
        projectId: String? = nil
    ) async throws -> TasksPageResponse {
        struct Payload: Encodable {
            let limit: Int
            let manager_id: String?
            let project_id: String?
        }
        let cleanedManager = managerId?.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanedProject = projectId?.trimmingCharacters(in: .whitespacesAndNewlines)
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/tasks/page",
            body: Payload(
                limit: max(1, limit),
                manager_id: (cleanedManager?.isEmpty == false) ? cleanedManager : nil,
                project_id: (cleanedProject?.isEmpty == false) ? cleanedProject : nil
            )
        )
        return try await execute(request, expecting: TasksPageResponse.self)
    }

    public func archiveTask(taskId: String) async throws -> TaskArchiveResponse {
        struct Payload: Encodable {
            let task_id: String
        }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/tasks/archive",
            body: Payload(task_id: taskId)
        )
        return try await execute(request, expecting: TaskArchiveResponse.self)
    }

    public func unarchiveTask(taskId: String) async throws -> TaskArchiveResponse {
        struct Payload: Encodable {
            let task_id: String
        }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/tasks/unarchive",
            body: Payload(task_id: taskId)
        )
        return try await execute(request, expecting: TaskArchiveResponse.self)
    }

    public func listArchivedTasks() async throws -> [ArchivedTaskItem] {
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/tasks/archived_list",
            body: EmptyResult()
        )
        let response = try await execute(request, expecting: ArchivedTasksListResponse.self)
        return response.items
    }

    public func listEmployeeCollabRequests(
        managerId: String? = nil,
        collabKind: String? = nil,
        limit: Int = 30
    ) async throws -> [EmployeeCollabRequest] {
        struct Payload: Encodable {
            let manager_id: String?
            let collab_kind: String?
            let limit: Int
        }
        let cleanedManager = managerId?.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanedKind = collabKind?.trimmingCharacters(in: .whitespacesAndNewlines)
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/employee_collab/list",
            body: Payload(
                manager_id: (cleanedManager?.isEmpty == false) ? cleanedManager : nil,
                collab_kind: (cleanedKind?.isEmpty == false) ? cleanedKind : nil,
                limit: max(1, min(limit, 200))
            )
        )
        let response = try await execute(request, expecting: EmployeeCollabListResponse.self)
        return response.requests
    }

    // MARK: - Live Workers & Auto-Review

    public func listLiveWorkers(taskId: String) async throws -> LiveWorkersListResponse {
        struct Payload: Encodable {
            let task_id: String
        }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/live_workers/list",
            body: Payload(task_id: taskId)
        )
        return try await execute(request, expecting: LiveWorkersListResponse.self)
    }

    public func readLiveWorker(dispatchId: String, limit: Int? = nil) async throws -> LiveWorkerReadResponse {
        struct Payload: Encodable {
            let dispatch_id: String
            let limit: Int?
        }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/live_workers/read",
            body: Payload(dispatch_id: dispatchId, limit: limit)
        )
        return try await execute(request, expecting: LiveWorkerReadResponse.self)
    }

    public func sendToLiveWorker(_ payload: LiveWorkerSendRequest) async throws -> LiveWorkerSendResponse {
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/live_workers/send",
            body: payload
        )
        return try await execute(request, expecting: LiveWorkerSendResponse.self)
    }

    public func stopLiveWorker(_ payload: LiveWorkerStopRequest) async throws -> LiveWorkerStopResponse {
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/live_workers/stop",
            body: payload
        )
        return try await execute(request, expecting: LiveWorkerStopResponse.self)
    }

    public func setLiveWorkerReview(_ payload: SetLiveWorkerReviewRequest) async throws -> SetLiveWorkerReviewResponse {
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/live_workers/set_review",
            body: payload
        )
        return try await execute(request, expecting: SetLiveWorkerReviewResponse.self)
    }

    // MARK: - Resident Specialists, Direct Chat & Collaboration Scorecard

    public func listSpecialists(
        scope: String? = "all",
        projectId: String? = nil,
        status: String? = "active",
        roleKind: String? = nil,
        managerId: String? = nil
    ) async throws -> [WorkerSpecialist] {
        struct Payload: Encodable {
            let scope: String?
            let project_id: String?
            let status: String?
            let role_kind: String?
            let manager_id: String?
        }
        func clean(_ raw: String?) -> String? {
            let trimmed = raw?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            return trimmed.isEmpty ? nil : trimmed
        }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/specialists/list",
            body: Payload(
                scope: clean(scope),
                project_id: clean(projectId),
                status: clean(status),
                role_kind: clean(roleKind),
                manager_id: clean(managerId)
            )
        )
        let response = try await execute(request, expecting: SpecialistsListResponse.self)
        return response.specialists
    }

    public func getSpecialist(
        specialistId: String,
        revisionsLimit: Int? = nil
    ) async throws -> SpecialistDetailResponse {
        struct Payload: Encodable {
            let specialist_id: String
            let revisions_limit: Int?
        }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/specialists/get",
            body: Payload(
                specialist_id: specialistId,
                revisions_limit: revisionsLimit
            )
        )
        return try await execute(request, expecting: SpecialistDetailResponse.self)
    }

    public func closeDirectChat(
        dispatchId: String,
        force: Bool = false
    ) async throws -> DirectChatCloseResponse {
        struct Payload: Encodable {
            let dispatch_id: String
            let force: Bool
        }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/specialists/direct_chat/close",
            body: Payload(dispatch_id: dispatchId, force: force)
        )
        return try await execute(request, expecting: DirectChatCloseResponse.self)
    }

    public func fetchTaskCollaboration(taskId: String) async throws -> TaskCollaborationScorecard {
        struct Payload: Encodable {
            let task_id: String
        }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/metrics/task_collaboration",
            body: Payload(task_id: taskId)
        )
        return try await execute(request, expecting: TaskCollaborationScorecard.self)
    }

    // MARK: - Live Multi-Agent Fleet Pulse, Bot Sessions & Session Routing

    public func fetchFleetPulse(
        limit: Int? = nil,
        botId: String? = nil,
        projectId: String? = nil
    ) async throws -> FleetPulseSnapshot {
        struct Payload: Encodable {
            let limit: Int?
            let bot_id: String?
            let project_id: String?
        }
        let cleanedBot = botId?.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanedProject = projectId?.trimmingCharacters(in: .whitespacesAndNewlines)
        let clampedLimit = limit.map { max(1, min($0, 50)) }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/fleet/pulse",
            body: Payload(
                limit: clampedLimit,
                bot_id: (cleanedBot?.isEmpty == false) ? cleanedBot : nil,
                project_id: (cleanedProject?.isEmpty == false) ? cleanedProject : nil
            )
        )
        return try await execute(request, expecting: FleetPulseSnapshot.self)
    }

    public func listBotSessions(
        botId: String? = nil,
        projectId: String? = nil,
        lifecycleState: String? = "active",
        limit: Int? = 50
    ) async throws -> BotSessionsListResponse {
        struct Payload: Encodable {
            let bot_id: String?
            let project_id: String?
            let lifecycle_state: String?
            let limit: Int?
        }
        let cleanedBot = botId?.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanedProject = projectId?.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanedLifecycle = lifecycleState?.trimmingCharacters(in: .whitespacesAndNewlines)
        let clampedLimit = limit.map { max(1, min($0, 100)) }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/sessions/list",
            body: Payload(
                bot_id: (cleanedBot?.isEmpty == false) ? cleanedBot : nil,
                project_id: (cleanedProject?.isEmpty == false) ? cleanedProject : nil,
                lifecycle_state: (cleanedLifecycle?.isEmpty == false) ? cleanedLifecycle : nil,
                limit: clampedLimit
            )
        )
        return try await execute(request, expecting: BotSessionsListResponse.self)
    }

    public func listSessionRouteEvents(
        botId: String? = nil,
        sessionKey: String? = nil,
        state: String? = nil,
        limit: Int? = 20
    ) async throws -> [SessionRouteEvent] {
        struct Payload: Encodable {
            let bot_id: String?
            let session_key: String?
            let state: String?
            let limit: Int?
        }
        let cleanedBot = botId?.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanedSession = sessionKey?.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanedState = state?.trimmingCharacters(in: .whitespacesAndNewlines)
        let clampedLimit = limit.map { max(1, min($0, 100)) }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/session_routing/events_list",
            body: Payload(
                bot_id: (cleanedBot?.isEmpty == false) ? cleanedBot : nil,
                session_key: (cleanedSession?.isEmpty == false) ? cleanedSession : nil,
                state: (cleanedState?.isEmpty == false) ? cleanedState : nil,
                limit: clampedLimit
            )
        )
        let response = try await execute(request, expecting: SessionRouteEventsListResponse.self)
        return response.events
    }

    public func reassignSessionBot(_ payload: SessionReassignBotRequest) async throws -> SessionReassignBotResponse {
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/session_routing/reassign_bot",
            body: payload
        )
        return try await execute(request, expecting: SessionReassignBotResponse.self)
    }

    public func rerouteSessionEvent(_ payload: SessionRerouteRequest) async throws -> SessionRerouteResponse {
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/session_routing/reroute",
            body: payload
        )
        return try await execute(request, expecting: SessionRerouteResponse.self)
    }

    // MARK: - Per-Bot 4-Tier Operational Memory (`/api/v1/bots/memories/*`)

    public func listBotMemories(
        botId: String,
        reconcileMirror: Bool? = nil
    ) async throws -> BotMemoryListResult {
        struct Payload: Encodable {
            let bot_id: String
            let reconcile_mirror: Bool?
        }
        let cleanedBot = botId.trimmingCharacters(in: .whitespacesAndNewlines)
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/bots/memories/list",
            body: Payload(bot_id: cleanedBot, reconcile_mirror: reconcileMirror)
        )
        do {
            return try await execute(request, expecting: BotMemoryListResult.self)
        } catch let apiError as LooperAPIError where Self.isNotFoundError(apiError) {
            return BotMemoryListResult.unsupported(botId: cleanedBot)
        }
    }

    public func getBotMemory(
        botId: String,
        docKey: String,
        historyLimit: Int? = nil,
        reconcileMirror: Bool? = nil
    ) async throws -> BotMemoryGetResult {
        struct Payload: Encodable {
            let bot_id: String
            let doc_key: String
            let history_limit: Int?
            let reconcile_mirror: Bool?
        }
        let cleanedBot = botId.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanedKey = docKey.trimmingCharacters(in: .whitespacesAndNewlines)
        let clampedLimit = historyLimit.map { max(1, min($0, 200)) }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/bots/memories/get",
            body: Payload(
                bot_id: cleanedBot,
                doc_key: cleanedKey,
                history_limit: clampedLimit,
                reconcile_mirror: reconcileMirror
            )
        )
        do {
            return try await execute(request, expecting: BotMemoryGetResult.self)
        } catch let apiError as LooperAPIError where Self.isNotFoundError(apiError) {
            return BotMemoryGetResult.unsupported(botId: cleanedBot, docKey: cleanedKey)
        }
    }

    public func updateBotMemory(_ payload: BotMemoryUpdateRequest) async throws -> BotMemoryUpdateResult {
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/bots/memories/update",
            body: payload
        )
        return try await execute(request, expecting: BotMemoryUpdateResult.self)
    }

    public func undoBotMemory(_ payload: BotMemoryUndoRequest) async throws -> BotMemoryUndoResult {
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/bots/memories/undo",
            body: payload
        )
        return try await execute(request, expecting: BotMemoryUndoResult.self)
    }

    public func tidyBotMemory(
        botId: String,
        dryRun: Bool? = true,
        force: Bool? = true
    ) async throws -> BotMemoryTidyResult {
        struct Payload: Encodable {
            let bot_id: String
            let dry_run: Bool?
            let force: Bool?
        }
        let cleanedBot = botId.trimmingCharacters(in: .whitespacesAndNewlines)
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/bots/memories/tidy",
            body: Payload(bot_id: cleanedBot, dry_run: dryRun, force: force)
        )
        do {
            return try await execute(request, expecting: BotMemoryTidyResult.self)
        } catch let apiError as LooperAPIError where Self.isNotFoundError(apiError) {
            return BotMemoryTidyResult.unsupported(botId: cleanedBot)
        }
    }

    public func convergeBotMemories(botId: String? = nil) async throws -> BotMemoryConvergeResult {
        struct Payload: Encodable {
            let bot_id: String?
        }
        let cleanedBot = botId?.trimmingCharacters(in: .whitespacesAndNewlines)
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/bots/memories/converge",
            body: Payload(bot_id: (cleanedBot?.isEmpty == false) ? cleanedBot : nil)
        )
        do {
            return try await execute(request, expecting: BotMemoryConvergeResult.self)
        } catch let apiError as LooperAPIError where Self.isNotFoundError(apiError) {
            return BotMemoryConvergeResult.unsupported()
        }
    }

    // MARK: - M1 Work Items, Automations & Contract Gates

    public func listWorkItems(
        statuses: [String]? = nil,
        managerId: String? = nil,
        projectId: String? = nil,
        needsYouOnly: Bool? = nil,
        limit: Int? = nil,
        cursor: String? = nil
    ) async throws -> WorkItemsListResult {
        struct Payload: Encodable {
            let status: [String]?
            let manager_id: String?
            let project_id: String?
            let needs_you_only: Bool?
            let limit: Int?
            let cursor: String?
        }
        let cleanedManager = managerId?.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanedProject = projectId?.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanedCursor = cursor?.trimmingCharacters(in: .whitespacesAndNewlines)
        let clampedLimit = limit.map { min(max($0, 1), 100) }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/work_items/list",
            body: Payload(
                status: (statuses?.isEmpty == false) ? statuses : nil,
                manager_id: (cleanedManager?.isEmpty == false) ? cleanedManager : nil,
                project_id: (cleanedProject?.isEmpty == false) ? cleanedProject : nil,
                needs_you_only: needsYouOnly,
                limit: clampedLimit,
                cursor: (cleanedCursor?.isEmpty == false) ? cleanedCursor : nil
            )
        )
        do {
            return try await execute(request, expecting: WorkItemsListResult.self)
        } catch let apiError as LooperAPIError where Self.isNotFoundOrForbiddenError(apiError) {
            return WorkItemsListResult.unsupported()
        }
    }

    public func getWorkItem(
        itemId: String,
        includeEvents: Bool? = nil,
        includeLinks: Bool? = nil
    ) async throws -> WorkItemGetResult {
        struct Payload: Encodable {
            let item_id: String
            let include_events: Bool?
            let include_links: Bool?
        }
        let cleanedId = itemId.trimmingCharacters(in: .whitespacesAndNewlines)
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/work_items/get",
            body: Payload(
                item_id: cleanedId,
                include_events: includeEvents,
                include_links: includeLinks
            )
        )
        do {
            return try await execute(request, expecting: WorkItemGetResult.self)
        } catch let apiError as LooperAPIError where Self.isNotFoundOrForbiddenError(apiError) {
            return WorkItemGetResult.unsupported()
        }
    }

    public func answerWorkItem(_ requestBody: WorkItemAnswerRequest) async throws -> WorkItemAnswerResult {
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/work_items/answer",
            body: requestBody
        )
        do {
            return try await execute(request, expecting: WorkItemAnswerResult.self)
        } catch let apiError as LooperAPIError {
            throw Self.normalizeWorkItemConflict(apiError)
        }
    }

    public func doneWorkItem(
        itemId: String,
        expectedVersion: Int? = nil,
        resolution: String? = nil
    ) async throws -> WorkItemMutationResult {
        struct Payload: Encodable {
            let item_id: String
            let expected_version: Int?
            let resolution: String?
        }
        let cleanedId = itemId.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanedResolution = resolution?.trimmingCharacters(in: .whitespacesAndNewlines)
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/work_items/done",
            body: Payload(
                item_id: cleanedId,
                expected_version: expectedVersion,
                resolution: (cleanedResolution?.isEmpty == false) ? cleanedResolution : nil
            )
        )
        do {
            return try await execute(request, expecting: WorkItemMutationResult.self)
        } catch let apiError as LooperAPIError {
            throw Self.normalizeWorkItemConflict(apiError)
        }
    }

    public func cancelWorkItem(
        itemId: String,
        expectedVersion: Int? = nil,
        reason: String? = nil
    ) async throws -> WorkItemMutationResult {
        struct Payload: Encodable {
            let item_id: String
            let expected_version: Int?
            let reason: String?
        }
        let cleanedId = itemId.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanedReason = reason?.trimmingCharacters(in: .whitespacesAndNewlines)
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/work_items/cancel",
            body: Payload(
                item_id: cleanedId,
                expected_version: expectedVersion,
                reason: (cleanedReason?.isEmpty == false) ? cleanedReason : nil
            )
        )
        do {
            return try await execute(request, expecting: WorkItemMutationResult.self)
        } catch let apiError as LooperAPIError {
            throw Self.normalizeWorkItemConflict(apiError)
        }
    }

    public func listAutomations(
        kind: String? = nil,
        enabled: Bool? = nil,
        managerId: String? = nil,
        projectId: String? = nil,
        limit: Int? = nil
    ) async throws -> AutomationsListResult {
        struct Payload: Encodable {
            let kind: String?
            let enabled: Bool?
            let manager_id: String?
            let project_id: String?
            let limit: Int?
        }
        let cleanedKind = kind?.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanedManager = managerId?.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanedProject = projectId?.trimmingCharacters(in: .whitespacesAndNewlines)
        let clampedLimit = limit.map { min(max($0, 1), 200) }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/automations/list",
            body: Payload(
                kind: (cleanedKind?.isEmpty == false) ? cleanedKind : nil,
                enabled: enabled,
                manager_id: (cleanedManager?.isEmpty == false) ? cleanedManager : nil,
                project_id: (cleanedProject?.isEmpty == false) ? cleanedProject : nil,
                limit: clampedLimit
            )
        )
        do {
            return try await execute(request, expecting: AutomationsListResult.self)
        } catch let apiError as LooperAPIError where Self.isNotFoundOrForbiddenError(apiError) {
            return AutomationsListResult.unsupported()
        }
    }

    public func listContractGateDecisions(
        managerId: String? = nil,
        actionClass: String? = nil,
        basisKind: String? = nil,
        demotedOnly: Bool? = nil,
        limit: Int? = nil
    ) async throws -> ContractGateDecisionsListResult {
        struct Payload: Encodable {
            let manager_id: String?
            let action_class: String?
            let basis_kind: String?
            let demoted_only: Bool?
            let limit: Int?
        }
        let cleanedManager = managerId?.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanedAction = actionClass?.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanedBasis = basisKind?.trimmingCharacters(in: .whitespacesAndNewlines)
        let clampedLimit = limit.map { min(max($0, 1), 200) }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/contract_gates/decisions_list",
            body: Payload(
                manager_id: (cleanedManager?.isEmpty == false) ? cleanedManager : nil,
                action_class: (cleanedAction?.isEmpty == false) ? cleanedAction : nil,
                basis_kind: (cleanedBasis?.isEmpty == false) ? cleanedBasis : nil,
                demoted_only: demotedOnly,
                limit: clampedLimit
            )
        )
        do {
            return try await execute(request, expecting: ContractGateDecisionsListResult.self)
        } catch let apiError as LooperAPIError where Self.isNotFoundOrForbiddenError(apiError) {
            return ContractGateDecisionsListResult.unsupported()
        }
    }

    // MARK: - v2.19 Async Bot Mail & Multi-Bot Group Rooms

    public func listBotMailThreads(
        botId: String? = nil,
        status: String? = nil,
        workItemId: String? = nil,
        limit: Int? = nil,
        cursor: String? = nil
    ) async throws -> BotMailThreadsListResult {
        struct Payload: Encodable {
            let bot_id: String?
            let status: String?
            let work_item_id: String?
            let limit: Int?
            let cursor: String?
        }
        let cleanedBot = botId?.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanedStatus = status?.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanedWorkItem = workItemId?.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanedCursor = cursor?.trimmingCharacters(in: .whitespacesAndNewlines)
        let clampedLimit = limit.map { min(max($0, 1), 100) }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/bot_mail/threads/list",
            body: Payload(
                bot_id: (cleanedBot?.isEmpty == false) ? cleanedBot : nil,
                status: (cleanedStatus?.isEmpty == false) ? cleanedStatus : nil,
                work_item_id: (cleanedWorkItem?.isEmpty == false) ? cleanedWorkItem : nil,
                limit: clampedLimit,
                cursor: (cleanedCursor?.isEmpty == false) ? cleanedCursor : nil
            )
        )
        do {
            return try await execute(request, expecting: BotMailThreadsListResult.self)
        } catch let apiError as LooperAPIError where Self.isNotFoundOrForbiddenError(apiError) {
            return BotMailThreadsListResult.unsupported()
        }
    }

    public func getBotMailThread(threadId: String) async throws -> BotMailThreadGetResult {
        struct Payload: Encodable {
            let thread_id: String
        }
        let cleanedId = threadId.trimmingCharacters(in: .whitespacesAndNewlines)
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/bot_mail/threads/get",
            body: Payload(thread_id: cleanedId)
        )
        do {
            return try await execute(request, expecting: BotMailThreadGetResult.self)
        } catch let apiError as LooperAPIError where Self.isNotFoundOrForbiddenError(apiError) {
            return BotMailThreadGetResult.unsupported()
        }
    }

    public func closeBotMailThread(
        threadId: String,
        reason: String? = nil
    ) async throws -> BotMailThreadCloseResult {
        struct Payload: Encodable {
            let thread_id: String
            let reason: String?
        }
        let cleanedId = threadId.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanedReason = reason?.trimmingCharacters(in: .whitespacesAndNewlines)
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/bot_mail/threads/close",
            body: Payload(
                thread_id: cleanedId,
                reason: (cleanedReason?.isEmpty == false) ? cleanedReason : nil
            )
        )
        return try await execute(request, expecting: BotMailThreadCloseResult.self)
    }

    public func listBotRooms(
        status: String? = nil,
        botId: String? = nil,
        workItemId: String? = nil,
        limit: Int? = nil
    ) async throws -> BotGroupRoomsListResult {
        struct Payload: Encodable {
            let status: String?
            let bot_id: String?
            let work_item_id: String?
            let limit: Int?
        }
        let cleanedStatus = status?.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanedBot = botId?.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanedWorkItem = workItemId?.trimmingCharacters(in: .whitespacesAndNewlines)
        let clampedLimit = limit.map { min(max($0, 1), 100) }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/bot_rooms/list",
            body: Payload(
                status: (cleanedStatus?.isEmpty == false) ? cleanedStatus : nil,
                bot_id: (cleanedBot?.isEmpty == false) ? cleanedBot : nil,
                work_item_id: (cleanedWorkItem?.isEmpty == false) ? cleanedWorkItem : nil,
                limit: clampedLimit
            )
        )
        do {
            return try await execute(request, expecting: BotGroupRoomsListResult.self)
        } catch let apiError as LooperAPIError where Self.isNotFoundOrForbiddenError(apiError) {
            return BotGroupRoomsListResult.unsupported()
        }
    }

    public func getBotRoom(
        roomId: String,
        limit: Int? = nil
    ) async throws -> BotGroupRoomGetResult {
        struct Payload: Encodable {
            let room_id: String
            let limit: Int?
        }
        let cleanedId = roomId.trimmingCharacters(in: .whitespacesAndNewlines)
        let clampedLimit = limit.map { min(max($0, 1), 100) }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/bot_rooms/get",
            body: Payload(
                room_id: cleanedId,
                limit: clampedLimit
            )
        )
        do {
            return try await execute(request, expecting: BotGroupRoomGetResult.self)
        } catch let apiError as LooperAPIError where Self.isNotFoundOrForbiddenError(apiError) {
            return BotGroupRoomGetResult.unsupported()
        }
    }

    public func postBotRoomMessage(
        roomId: String,
        body: String,
        replyToMessageId: String? = nil,
        idempotencyKey: String? = nil
    ) async throws -> BotGroupRoomPostResult {
        struct Payload: Encodable {
            let room_id: String
            let body: String
            let reply_to_message_id: String?
            let idempotency_key: String?
        }
        let cleanedId = roomId.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanedReply = replyToMessageId?.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanedIdem = idempotencyKey?.trimmingCharacters(in: .whitespacesAndNewlines)
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/bot_rooms/post",
            body: Payload(
                room_id: cleanedId,
                body: body,
                reply_to_message_id: (cleanedReply?.isEmpty == false) ? cleanedReply : nil,
                idempotency_key: (cleanedIdem?.isEmpty == false) ? cleanedIdem : nil
            )
        )
        return try await execute(request, expecting: BotGroupRoomPostResult.self)
    }

    public func sendOperatorChat(
        text: String,
        target: OperatorChatTarget,
        sessionId: String? = nil,
        messageId: String? = nil,
        language: String = "zh",
        delivery: ChatDeliveryMode? = nil
    ) async throws -> ChatSendResponse {
        struct TargetPayload: Encodable {
            let kind: String
            let id: String?
            let dispatch_id: String?
            let specialist_id: String?
            let project_id: String?
        }
        struct Payload: Encodable {
            let text: String
            let session_id: String?
            let message_id: String?
            let target: TargetPayload?
            let language: String
            let delivery: String?
        }

        let targetPayload: TargetPayload?
        let effectiveSessionId: String?
        switch target {
        case .manager(let id):
            let cleaned = id?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            targetPayload = (!cleaned.isEmpty && cleaned != "manager")
                ? TargetPayload(kind: "manager", id: cleaned, dispatch_id: nil, specialist_id: nil, project_id: nil)
                : nil
            effectiveSessionId = sessionId
        case .liveWorker(let dispatchId):
            let cleaned = dispatchId.trimmingCharacters(in: .whitespacesAndNewlines)
            targetPayload = TargetPayload(
                kind: "live_worker",
                id: nil,
                dispatch_id: cleaned,
                specialist_id: nil,
                project_id: nil
            )
            effectiveSessionId = sessionId
        case .specialist(let specialistId, let projectId):
            let cleanedSpec = specialistId.trimmingCharacters(in: .whitespacesAndNewlines)
            let cleanedProject = projectId?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            targetPayload = TargetPayload(
                kind: "specialist",
                id: nil,
                dispatch_id: nil,
                specialist_id: cleanedSpec,
                project_id: cleanedProject.isEmpty ? nil : cleanedProject
            )
            effectiveSessionId = sessionId
        }

        let payload = Payload(
            text: text,
            session_id: effectiveSessionId,
            message_id: messageId,
            target: targetPayload,
            language: language,
            delivery: delivery?.rawValue
        )
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/operator_chat/send",
            body: payload
        )
        return try await execute(request, expecting: ChatSendResponse.self)
    }

    private static func isNotFoundError(_ error: LooperAPIError) -> Bool {
        switch error {
        case .httpError(let statusCode, _):
            return statusCode == 404
        case .apiError(let code, _, let statusCode):
            return statusCode == 404 || code == "not_found" || code == "unknown_operation"
        default:
            return false
        }
    }

    private static func isNotFoundOrUnsupportedError(_ error: LooperAPIError) -> Bool {
        switch error {
        case .forbidden:
            return true
        case .httpError(let statusCode, _):
            return statusCode == 404 || statusCode == 501 || statusCode == 403
        case .apiError(let code, _, let statusCode):
            return statusCode == 404
                || statusCode == 501
                || statusCode == 403
                || code == "not_found"
                || code == "unknown_operation"
                || code == "unsupported"
                || code == "forbidden"
        default:
            return false
        }
    }

    // MARK: - N4 Client Parity (Intelligence Loop, Mode C Doctor & Browser Summaries)

    public func fetchIntelligenceLoop(days: Int = 7) async -> OptionalCapabilityResult<IntelligenceLoopSnapshot> {
        struct Payload: Encodable {
            let days: Int
        }
        let clampedDays = min(max(days, 1), 90)
        do {
            let request = try authenticatedRequest(
                method: "POST",
                path: "/api/v1/metrics/intelligence_loop",
                body: Payload(days: clampedDays)
            )
            let snapshot = try await execute(request, expecting: IntelligenceLoopSnapshot.self)
            return .available(snapshot)
        } catch let apiError as LooperAPIError where Self.isNotFoundOrUnsupportedError(apiError) {
            return .unsupported
        } catch {
            return .failed(error.localizedDescription)
        }
    }

    public func fetchDesktopDoctor() async -> OptionalCapabilityResult<DesktopDoctorSnapshot> {
        struct EmptyPayload: Encodable {}
        do {
            let request = try authenticatedRequest(
                method: "POST",
                path: "/api/v1/browser/desktop_doctor",
                body: EmptyPayload()
            )
            let snapshot = try await execute(request, expecting: DesktopDoctorSnapshot.self)
            return .available(snapshot)
        } catch let apiError as LooperAPIError where Self.isNotFoundOrUnsupportedError(apiError) {
            return .unsupported
        } catch {
            return .failed(error.localizedDescription)
        }
    }

    public func fetchEmbeddedBrowserTabs(
        taskId: String? = nil
    ) async -> OptionalCapabilityResult<[EmbeddedBrowserTabSummary]> {
        struct Payload: Encodable {
            let limit: Int
        }
        do {
            let request = try authenticatedRequest(
                method: "POST",
                path: "/api/v1/browser/embedded_tabs_list",
                body: Payload(limit: 100)
            )
            let envelope = try await execute(request, expecting: EmbeddedBrowserTabsListEnvelope.self)
            let cleanedTaskId = taskId?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            if cleanedTaskId.isEmpty {
                return .available(envelope.tabs)
            }
            let filtered = envelope.tabs.filter { $0.taskId == cleanedTaskId }
            return .available(filtered)
        } catch let apiError as LooperAPIError where Self.isNotFoundOrUnsupportedError(apiError) {
            return .unsupported
        } catch {
            return .failed(error.localizedDescription)
        }
    }

    public func fetchBrowserAnnotations(
        taskId: String,
        tabId: String? = nil,
        limit: Int = 20
    ) async -> OptionalCapabilityResult<[BrowserAnnotationSummary]> {
        struct Payload: Encodable {
            let tab_id: String?
            let limit: Int
        }
        let cleanedTabId = tabId?.trimmingCharacters(in: .whitespacesAndNewlines)
        let clampedLimit = min(max(limit, 1), 200)
        do {
            let request = try authenticatedRequest(
                method: "POST",
                path: "/api/v1/browser/annotation_list",
                body: Payload(
                    tab_id: (cleanedTabId?.isEmpty == false) ? cleanedTabId : nil,
                    limit: clampedLimit
                )
            )
            let envelope = try await execute(request, expecting: BrowserAnnotationsListEnvelope.self)
            return .available(envelope.annotations)
        } catch let apiError as LooperAPIError where Self.isNotFoundOrUnsupportedError(apiError) {
            return .unsupported
        } catch {
            return .failed(error.localizedDescription)
        }
    }

    public func fetchLatestBrowserVerification(
        taskId: String,
        tabId: String? = nil
    ) async -> OptionalCapabilityResult<BrowserVerificationSummary?> {
        struct Payload: Encodable {
            let tab_id: String?
            let limit: Int
        }
        let cleanedTabId = tabId?.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanedTaskId = taskId.trimmingCharacters(in: .whitespacesAndNewlines)
        do {
            let request = try authenticatedRequest(
                method: "POST",
                path: "/api/v1/browser/verify_list",
                body: Payload(
                    tab_id: (cleanedTabId?.isEmpty == false) ? cleanedTabId : nil,
                    limit: 20
                )
            )
            let envelope = try await execute(request, expecting: BrowserVerificationListEnvelope.self)
            let latest: BrowserVerificationSummary?
            if let cleanedTabId, !cleanedTabId.isEmpty {
                latest = envelope.runs.first
            } else if !cleanedTaskId.isEmpty {
                latest = envelope.runs.first(where: { $0.taskId == cleanedTaskId })
            } else {
                latest = envelope.runs.first
            }
            return .available(latest)
        } catch let apiError as LooperAPIError where Self.isNotFoundOrUnsupportedError(apiError) {
            return .unsupported
        } catch {
            return .failed(error.localizedDescription)
        }
    }

    // MARK: - v2.20.1 Unified Task Board, 1-Tap Needs You, Mid-Turn Steer & Magpie Trace Summary

    public func fetchTaskBoard(
        projectId: String? = nil,
        botId: String? = nil,
        needsYouOnly: Bool? = nil,
        includeDone: Bool? = nil,
        search: String? = nil,
        limit: Int? = nil
    ) async throws -> TaskBoardResponse {
        struct Payload: Encodable {
            let project_id: String?
            let bot_id: String?
            let needs_you_only: Bool?
            let include_done: Bool?
            let search: String?
            let limit: Int?
        }
        func clean(_ raw: String?) -> String? {
            let trimmed = raw?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            return trimmed.isEmpty ? nil : trimmed
        }
        let clampedLimit = limit.map { min(max($0, 1), 200) }
        do {
            let request = try authenticatedRequest(
                method: "POST",
                path: "/api/v1/dashboard/task_board",
                body: Payload(
                    project_id: clean(projectId),
                    bot_id: clean(botId),
                    needs_you_only: needsYouOnly,
                    include_done: includeDone,
                    search: clean(search),
                    limit: clampedLimit
                )
            )
            return try await execute(request, expecting: TaskBoardResponse.self)
        } catch let apiError as LooperAPIError where Self.isNotFoundOrUnsupportedError(apiError) {
            return TaskBoardResponse.unsupported()
        }
    }

    public func fetchTaskTraceSummary(taskId: String) async -> OptionalCapabilityResult<LLMTraceSummarySnapshot> {
        struct WaterfallPayload: Encodable {
            let task_id: String
            let include_subworkers: Bool
            let limit: Int
        }
        struct RequestDetailPayload: Encodable {
            let request_id: Int
            let include_raw_json: Bool
        }
        let cleanedTaskId = taskId.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !cleanedTaskId.isEmpty else { return .unsupported }
        do {
            let waterfallRequest = try authenticatedRequest(
                method: "POST",
                path: "/api/v1/llm_traces/waterfall",
                body: WaterfallPayload(
                    task_id: cleanedTaskId,
                    include_subworkers: true,
                    limit: 200
                )
            )
            let waterfall = try await execute(waterfallRequest, expecting: LLMTraceWaterfallResponse.self)

            var latestPreview: LLMTraceRequestDetailPreview? = nil
            let allSpans = waterfall.lanes.flatMap(\.spans)
            if let latestSpan = allSpans.max(by: { lhs, rhs in
                if lhs.requestId != rhs.requestId { return lhs.requestId < rhs.requestId }
                return lhs.turnIndex < rhs.turnIndex
            }), latestSpan.requestId > 0 {
                if let detailRequest = try? authenticatedRequest(
                    method: "POST",
                    path: "/api/v1/llm_traces/request_detail",
                    body: RequestDetailPayload(
                        request_id: latestSpan.requestId,
                        include_raw_json: false
                    )
                ) {
                    latestPreview = try? await execute(detailRequest, expecting: LLMTraceRequestDetailPreview.self)
                }
            }

            let summary = LLMTraceSummarySnapshot.from(
                waterfall: waterfall,
                latestPreview: latestPreview,
                fallbackTaskId: cleanedTaskId
            )
            return .available(summary)
        } catch let apiError as LooperAPIError where Self.isNotFoundOrUnsupportedError(apiError) {
            return .unsupported
        } catch let apiError as LooperAPIError where Self.isForbiddenFeatureDisabled(apiError) {
            return .unsupported
        } catch {
            return .failed(error.localizedDescription)
        }
    }

    private static func isForbiddenFeatureDisabled(_ error: LooperAPIError) -> Bool {
        switch error {
        case .forbidden(let code, _):
            return code == "forbidden" || code == "feature_disabled" || code == "disabled"
        case .apiError(let code, _, let statusCode):
            return statusCode == 403 && (code == "forbidden" || code == "feature_disabled" || code == "disabled")
        default:
            return false
        }
    }

    private static func isNotFoundOrForbiddenError(_ error: LooperAPIError) -> Bool {
        switch error {
        case .forbidden:
            return true
        case .httpError(let statusCode, _):
            return statusCode == 404 || statusCode == 403
        case .apiError(let code, _, let statusCode):
            return statusCode == 404
                || statusCode == 403
                || code == "not_found"
                || code == "unknown_operation"
                || code == "forbidden"
        default:
            return false
        }
    }

    private static func normalizeWorkItemConflict(_ error: LooperAPIError) -> LooperAPIError {
        switch error {
        case .workItemConflict:
            return error
        case .botMemoryConflict(let conflict):
            return .workItemConflict(
                WorkItemConflict(
                    reason: conflict.reason,
                    currentVersion: conflict.currentVersion,
                    currentStatus: nil,
                    message: conflict.message
                )
            )
        case .fileConflict(let state, let message):
            return .workItemConflict(
                WorkItemConflict(
                    reason: "conflict",
                    currentVersion: nil,
                    currentStatus: state,
                    message: message
                )
            )
        case .apiError(let code, let message, let statusCode) where statusCode == 409:
            return .workItemConflict(
                WorkItemConflict(
                    reason: code,
                    currentVersion: nil,
                    currentStatus: nil,
                    message: message
                )
            )
        default:
            return error
        }
    }

    public func sendManagerMessage(
        text: String,
        sessionId: String? = nil,
        messageId: String? = nil,
        attachments: [ChatAttachmentUpload] = [],
        language: String = "zh",
        delivery: String? = nil
    ) async throws -> ChatSendResponse {
        struct Payload: Encodable {
            let text: String
            let session_id: String?
            let message_id: String?
            let language: String
            let delivery: String?
            let attachments: [ChatAttachmentUpload]?
        }
        let payload = Payload(
            text: text,
            session_id: sessionId,
            message_id: messageId,
            language: language,
            delivery: delivery,
            attachments: attachments.isEmpty ? nil : attachments
        )
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/operator_chat/send",
            body: payload
        )
        return try await execute(request, expecting: ChatSendResponse.self)
    }

    public func streamManagerReply(correlationId: String) -> AsyncThrowingStream<ManagerReplyEvent, any Error> {
        struct Payload: Encodable {
            let correlation_id: String
        }
        let sse = sseClient
        let client = self
        return AsyncThrowingStream { continuation in
            let task = Task {
                do {
                    let stream = sse.stream(initialLastEventId: nil, reconnectOnEOF: false) { _ in
                        try client.authenticatedRequest(
                            method: "POST",
                            path: "/api/v1/operator_chat/reply_events",
                            body: Payload(correlation_id: correlationId)
                        )
                    }
                    var receivedTerminalEvent = false
                    for try await output in stream {
                        switch output {
                        case .resyncRequired(let reason):
                            receivedTerminalEvent = true
                            continuation.yield(.resyncRequired(reason: reason))
                        case .reconnecting:
                            break
                        case .event(let sseEvent):
                            if let mapped = Self.mapManagerReplyEvent(sseEvent) {
                                if case .final = mapped {
                                    receivedTerminalEvent = true
                                }
                                continuation.yield(mapped)
                            }
                        }
                    }
                    if !receivedTerminalEvent && !Task.isCancelled {
                        continuation.yield(.incompleteStream(reason: "stream_ended_without_final"))
                    }
                    continuation.finish()
                } catch let error as LooperAPIError where error == .unauthorized {
                    await client.onUnauthorized?()
                    continuation.finish(throwing: error)
                } catch {
                    continuation.finish(throwing: error)
                }
            }
            continuation.onTermination = { _ in
                task.cancel()
            }
        }
    }

    public func stopManagerTurn(messageId: String) async throws {
        struct Payload: Encodable {
            let message_id: String
        }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/operator_chat/stop",
            body: Payload(message_id: messageId)
        )
        _ = try await executeAllowingEmpty(request)
    }

    public func replyGate(
        taskId: String,
        gate: String,
        text: String,
        agendaItem: String? = nil,
        option: String? = nil
    ) async throws -> GateReplyResponse {
        struct Payload: Encodable {
            let task_id: String
            let gate: String
            let text: String
            let agenda_item: String?
            let option: String?
        }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/ops/gates/reply",
            body: Payload(
                task_id: taskId,
                gate: gate,
                text: text,
                agenda_item: agendaItem,
                option: option
            )
        )
        return try await execute(request, expecting: GateReplyResponse.self)
    }

    public func endGate(taskId: String, gate: String, text: String? = nil) async throws -> GateReplyResponse {
        struct Payload: Encodable {
            let task_id: String
            let gate: String
            let text: String?
        }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/ops/gates/end",
            body: Payload(task_id: taskId, gate: gate, text: text)
        )
        return try await execute(request, expecting: GateReplyResponse.self)
    }

    public func confirmClientRequest(requestId: String) async throws -> ClientRequestDecisionResponse {
        struct ConfirmRequestPayload: Encodable {
            let request_id: String
        }
        struct ConfirmTokenPayload: Encodable {
            let confirmation_id: String
        }

        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/client_requests/confirm",
            body: ConfirmRequestPayload(request_id: requestId)
        )
        do {
            return try await execute(request, expecting: ClientRequestDecisionResponse.self)
        } catch LooperAPIError.needsConfirmation(let confirmationId, _) {
            let confirmReq = try authenticatedRequest(
                method: "POST",
                path: "/api/v1/confirm",
                body: ConfirmTokenPayload(confirmation_id: confirmationId)
            )
            return try await execute(confirmReq, expecting: ClientRequestDecisionResponse.self)
        }
    }

    public func declineClientRequest(requestId: String, reason: String? = nil) async throws -> ClientRequestDecisionResponse {
        struct Payload: Encodable {
            let request_id: String
            let reason: String?
        }
        let request = try authenticatedRequest(
            method: "POST",
            path: "/api/v1/client_requests/decline",
            body: Payload(request_id: requestId, reason: reason)
        )
        return try await execute(request, expecting: ClientRequestDecisionResponse.self)
    }

    public func streamServerEvents(lastEventId: String?) -> AsyncThrowingStream<SSEStreamOutput, any Error> {
        let client = self
        return sseClient.stream(initialLastEventId: lastEventId, reconnectOnEOF: true) { _ in
            try client.authenticatedRequest(method: "GET", path: "/api/mobile/events")
        }
    }

    // MARK: - Internal Helpers

    private func authenticatedRequest(method: String, path: String) throws -> URLRequest {
        guard let profile else {
            throw LooperAPIError.missingToken
        }
        guard let token = try? tokenStore.load(forKey: profile.tokenKey), !token.isEmpty else {
            throw LooperAPIError.missingToken
        }
        var request = URLRequest(url: profile.endpointURL(path: path))
        request.httpMethod = method
        request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        request.setValue("mobile-\(profile.deviceId)", forHTTPHeaderField: "X-Looper-Session")
        return request
    }

    private func authenticatedRequest<Body: Encodable>(
        method: String,
        path: String,
        body: Body
    ) throws -> URLRequest {
        var request = try authenticatedRequest(method: method, path: path)
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder().encode(body)
        return request
    }

    private func execute<T: Decodable & Sendable>(
        _ request: URLRequest,
        expecting type: T.Type,
        isAuthenticated: Bool = true,
        pinnedCertSHA256: String? = nil
    ) async throws -> T {
        let (data, http) = try await performRaw(request, pinnedCertSHA256: pinnedCertSHA256)
        try await checkStatus(http, data: data, isAuthenticated: isAuthenticated)

        let decoder = JSONDecoder()
        if let jsonObject = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
           jsonObject["status"] != nil {
            let envelope: APIEnvelope<T>
            do {
                envelope = try decoder.decode(APIEnvelope<T>.self, from: data)
            } catch {
                throw LooperAPIError.decodingError(String(describing: error))
            }
            switch envelope.status {
            case "ok":
                if let result = envelope.result {
                    return result
                }
                if T.self == EmptyResult.self, let empty = EmptyResult() as? T {
                    return empty
                }
                throw LooperAPIError.decodingError("Missing 'result' field in ok envelope.")
            case "needs_confirmation":
                throw LooperAPIError.needsConfirmation(
                    confirmationId: envelope.confirmationId ?? "",
                    impact: envelope.impact ?? ""
                )
            case "error":
                let code = envelope.error?.code ?? "error"
                let message = envelope.error?.message ?? "Unknown API error"
                throw Self.mapAPIError(
                    code: code,
                    message: message,
                    statusCode: http.statusCode,
                    details: envelope.error?.details
                )
            default:
                throw LooperAPIError.decodingError("Unexpected API envelope status '\(envelope.status)'.")
            }
        }

        // Non-envelope flat JSON payloads returned by /api/mobile/* endpoints.
        do {
            return try decoder.decode(T.self, from: data)
        } catch {
            throw LooperAPIError.decodingError(error.localizedDescription)
        }
    }

    private func executeAllowingEmpty(_ request: URLRequest) async throws -> EmptyResult {
        let (data, http) = try await performRaw(request)
        try await checkStatus(http, data: data, isAuthenticated: true)
        if data.isEmpty {
            return EmptyResult()
        }
        if let envelope = try? JSONDecoder().decode(APIEnvelope<EmptyResult>.self, from: data),
           envelope.status == "error" {
            let code = envelope.error?.code ?? "error"
            let message = envelope.error?.message ?? "Unknown API error"
            throw Self.mapAPIError(
                code: code,
                message: message,
                statusCode: http.statusCode,
                reason: envelope.error?.details?.reason
            )
        }
        return EmptyResult()
    }

    private func performRaw(
        _ request: URLRequest,
        pinnedCertSHA256: String? = nil
    ) async throws -> (Data, HTTPURLResponse) {
        let activeSession: any URLSessionProtocol
        if let explicitSession {
            activeSession = explicitSession
        } else if let url = request.url {
            let effectivePin = pinnedCertSHA256 ?? Self.resolvePinnedCertSHA256(for: url, in: profile)
            activeSession = sessionProvider.dataSession(for: url, pinnedCertSHA256: effectivePin)
        } else {
            activeSession = URLSession.shared
        }

        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await activeSession.data(for: request)
        } catch {
            throw LooperAPIError.networkError(error.localizedDescription)
        }
        guard let http = response as? HTTPURLResponse else {
            throw LooperAPIError.invalidResponse
        }
        return (data, http)
    }

    static func resolvePinnedCertSHA256(for requestURL: URL, in profile: ServerProfile?) -> String? {
        guard let profile,
              let reqScheme = requestURL.scheme?.lowercased(),
              reqScheme == "https",
              let reqHost = requestURL.host?.lowercased() else {
            return nil
        }
        let reqPort = requestURL.port ?? 443
        for endpoint in profile.endpoints {
            guard endpoint.url.scheme?.lowercased() == "https",
                  endpoint.url.host?.lowercased() == reqHost,
                  (endpoint.url.port ?? 443) == reqPort else {
                continue
            }
            return endpoint.pinnedCertSHA256
        }
        return nil
    }

    private func checkStatus(
        _ http: HTTPURLResponse,
        data: Data,
        isAuthenticated: Bool
    ) async throws {
        if http.statusCode == 401 {
            let errorDetail = Self.decodeErrorDetail(from: data)
            if !isAuthenticated || errorDetail?.code == "invalid_pairing_code" {
                let rawMessage = errorDetail?.message ?? ""
                let cleaned = (rawMessage == "invalid_pairing_code" || rawMessage == "unauthorized") ? "" : rawMessage
                throw LooperAPIError.invalidPairingCode(cleaned)
            }
            await onUnauthorized?()
            throw LooperAPIError.unauthorized
        }
        if http.statusCode == 403 {
            let errorDetail = Self.decodeErrorDetail(from: data)
            let code = errorDetail?.code ?? "forbidden"
            let message = errorDetail?.message ?? "Access forbidden."
            throw Self.mapAPIError(
                code: code,
                message: message,
                statusCode: 403,
                reason: errorDetail?.details?.reason
            )
        }
        if http.statusCode == 503 {
            if let tunnelOffline = Self.decodeTunnelOffline(from: data) {
                // Relay reports host offline: NEVER invoke onUnauthorized or clear device tokens.
                throw tunnelOffline
            }
        }
        if http.statusCode == 202 {
            if let envelope = try? JSONDecoder().decode(APIEnvelope<EmptyResult>.self, from: data),
               envelope.status == "needs_confirmation",
               let confirmationId = envelope.confirmationId {
                throw LooperAPIError.needsConfirmation(
                    confirmationId: confirmationId,
                    impact: envelope.impact ?? ""
                )
            }
        }
        if !(200 ..< 300).contains(http.statusCode) {
            if let errorDetail = Self.decodeErrorDetail(from: data) {
                throw Self.mapAPIError(
                    code: errorDetail.code,
                    message: errorDetail.message,
                    statusCode: http.statusCode,
                    details: errorDetail.details
                )
            }
            let rawText = String(data: data, encoding: .utf8) ?? ""
            throw LooperAPIError.httpError(statusCode: http.statusCode, message: rawText)
        }
    }

    /// Decodes a Relay `503 Service Unavailable` `{"error":"tunnel_offline","slug":"..."}` payload.
    static func decodeTunnelOffline(from data: Data) -> LooperAPIError? {
        guard !data.isEmpty else { return nil }
        struct FlatTunnelOfflineDTO: Decodable {
            let error: String?
            let slug: String?
        }
        if let flat = try? JSONDecoder().decode(FlatTunnelOfflineDTO.self, from: data),
           flat.error?.trimmingCharacters(in: .whitespacesAndNewlines) == "tunnel_offline" {
            let cleanedSlug = flat.slug?.trimmingCharacters(in: .whitespacesAndNewlines)
            return .tunnelOffline(slug: (cleanedSlug?.isEmpty == false) ? cleanedSlug : nil)
        }
        if let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
           let errObj = json["error"] as? [String: Any],
           (errObj["code"] as? String) == "tunnel_offline" {
            let details = errObj["details"] as? [String: Any]
            let slug = (details?["slug"] as? String ?? json["slug"] as? String)?
                .trimmingCharacters(in: .whitespacesAndNewlines)
            return .tunnelOffline(slug: (slug?.isEmpty == false) ? slug : nil)
        }
        return nil
    }

    static func decodeErrorDetail(from data: Data) -> APIErrorDetail? {
        guard !data.isEmpty else { return nil }
        let decoder = JSONDecoder()
        if let envelope = try? decoder.decode(APIEnvelope<EmptyResult>.self, from: data),
           let detail = envelope.error {
            return detail
        }
        struct FlatErrorPayload: Decodable {
            let error: String
            let message: String?
        }
        if let flat = try? decoder.decode(FlatErrorPayload.self, from: data) {
            return APIErrorDetail(code: flat.error, message: flat.message ?? flat.error)
        }
        return try? decoder.decode(APIErrorDetail.self, from: data)
    }

    static func mapAPIError(
        code: String,
        message: String,
        statusCode: Int,
        reason: String? = nil,
        state: String? = nil,
        details: APIErrorDetails? = nil
    ) -> LooperAPIError {
        let normalizedReason = (details?.reason ?? reason)?.trimmingCharacters(in: .whitespacesAndNewlines)
        let normalizedState = (details?.state ?? state)?.trimmingCharacters(in: .whitespacesAndNewlines)
        let primaryKey = (normalizedReason?.isEmpty == false) ? normalizedReason! : code

        func resolvedMessage(for key: String) -> String {
            message == key ? "" : message
        }

        if statusCode == 409 && normalizedReason == "worktree_dirty" {
            return .worktreeDirty(
                WorktreeDirtyConflict(
                    branch: details?.branch ?? "",
                    dirtyFiles: details?.dirtyFiles ?? [],
                    unmergedCommits: details?.unmergedCommits ?? [],
                    worktreePath: details?.worktreePath ?? "",
                    message: message
                )
            )
        }

        if statusCode == 409 && details?.currentVersion != nil && normalizedState != nil && details?.currentSha256 == nil && details?.lastWriter == nil {
            return .workItemConflict(
                WorkItemConflict(
                    reason: normalizedReason ?? code,
                    currentVersion: details?.currentVersion,
                    currentStatus: normalizedState,
                    message: message
                )
            )
        }

        if statusCode == 409 && (
            details?.currentVersion != nil
                || details?.currentSha256 != nil
                || normalizedReason == "version_mismatch"
                || normalizedReason == "burst_barrier"
        ) {
            return .botMemoryConflict(
                BotMemoryConflict(
                    reason: normalizedReason ?? code,
                    currentVersion: details?.currentVersion,
                    currentSha256: details?.currentSha256,
                    lastWriter: details?.lastWriter,
                    message: message
                )
            )
        }

        if statusCode == 409 && (code == "conflict" || normalizedReason == "sha256_mismatch") {
            return .fileConflict(
                currentSha256: (normalizedState?.isEmpty == false) ? normalizedState : nil,
                message: message
            )
        }

        switch primaryKey {
        case "private_lan_http_disabled":
            return .privateLanHttpDisabled
        case "https_required":
            return .httpsRequired(resolvedMessage(for: "https_required"))
        case "device_read_only":
            return .deviceReadOnly(resolvedMessage(for: "device_read_only"))
        case "invalid_pairing_code":
            return .invalidPairingCode(resolvedMessage(for: "invalid_pairing_code"))
        case "unauthorized":
            return .unauthorized
        case "forbidden", "blocked":
            if code == "private_lan_http_disabled" {
                return .privateLanHttpDisabled
            }
            if code == "https_required" {
                return .httpsRequired(resolvedMessage(for: "https_required"))
            }
            if code == "device_read_only" {
                return .deviceReadOnly(resolvedMessage(for: "device_read_only"))
            }
            return .forbidden(code: code, message: message)
        default:
            if code == "private_lan_http_disabled" {
                return .privateLanHttpDisabled
            }
            if code == "https_required" {
                return .httpsRequired(resolvedMessage(for: "https_required"))
            }
            if code == "device_read_only" {
                return .deviceReadOnly(resolvedMessage(for: "device_read_only"))
            }
            if statusCode == 403 {
                return .forbidden(code: primaryKey, message: message)
            }
            return .apiError(code: primaryKey, message: message, statusCode: statusCode)
        }
    }

    private func endpointURL(baseURL: URL, path: String) -> URL {
        ServerProfile.endpointURL(baseURL: baseURL, path: path)
    }

    // MARK: - SSE Reply Mapping

    static func mapManagerReplyEvent(_ sseEvent: SSEEvent) -> ManagerReplyEvent? {
        struct DeltaDTO: Decodable { let text: String }
        struct ThinkingDTO: Decodable {
            let delta: String?
            let text: String?
        }
        struct ToolStartDTO: Decodable {
            let tool_use_id: String?
            let name: String
            let label: String?
        }
        struct FinalResponseDTO: Decodable { let message: String? }
        struct FinalDTO: Decodable {
            let text: String?
            let response: FinalResponseDTO?
            let outcome: String?
            let persisted: Bool?
            let saved: Bool?
            let save_error: String?
            let error: String?
        }
        struct TurnStartedDTO: Decodable {
            let can_stop: Bool?
            let can_steer: Bool?
        }
        struct PhaseDTO: Decodable {
            let label: String
            let activity: String?
            let tool: String?
        }
        struct ToolDTO: Decodable {
            let tool_use_id: String?
            let name: String
            let is_error: Bool?
        }
        struct SystemOrTaskEventDTO: Decodable {
            let type: String?
            let kind: String?
            let event: String?
            let status: String?
            let outcome: String?
            let text: String?
            let message: String?
            let error: String?
            let reason: String?
            let summary: String?
            let label: String?
        }

        func firstNonEmpty(_ candidates: String?...) -> String? {
            for candidate in candidates {
                if let trimmed = candidate?.trimmingCharacters(in: .whitespacesAndNewlines), !trimmed.isEmpty {
                    return trimmed
                }
            }
            return nil
        }

        switch sseEvent.event {
        case "answer.delta", "delta":
            guard let dto = try? sseEvent.decodeJSON(DeltaDTO.self) else { return nil }
            return .delta(dto.text)
        case "answer.thinking":
            guard let dto = try? sseEvent.decodeJSON(ThinkingDTO.self),
                  let delta = dto.delta ?? dto.text else { return nil }
            return .thinking(delta: delta)
        case "answer.final", "final":
            guard let dto = try? sseEvent.decodeJSON(FinalDTO.self) else { return nil }
            let text = dto.text ?? dto.response?.message ?? ""
            let saveError = dto.save_error?.trimmingCharacters(in: .whitespacesAndNewlines)
            let isUnsaved = dto.persisted == false
                || dto.saved == false
                || (saveError?.isEmpty == false)
            let normalizedOutcome: String?
            if isUnsaved {
                let rawOutcome = dto.outcome?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
                if rawOutcome == nil || rawOutcome == "" || rawOutcome == "answered" || rawOutcome == "completed" {
                    normalizedOutcome = "unsaved"
                } else {
                    normalizedOutcome = dto.outcome
                }
            } else if dto.outcome == nil, let err = dto.error?.trimmingCharacters(in: .whitespacesAndNewlines), !err.isEmpty {
                normalizedOutcome = "error"
            } else {
                normalizedOutcome = dto.outcome
            }
            return .final(text: text, outcome: normalizedOutcome)
        case "turn.started":
            let dto = try? sseEvent.decodeJSON(TurnStartedDTO.self)
            return .turnStarted(canStop: dto?.can_stop ?? false, canSteer: dto?.can_steer ?? false)
        case "agent.phase", "status":
            guard let dto = try? sseEvent.decodeJSON(PhaseDTO.self) else { return nil }
            return .phase(label: dto.label, activity: dto.activity, tool: dto.tool)
        case "agent.tool.start":
            guard let dto = try? sseEvent.decodeJSON(ToolStartDTO.self) else { return nil }
            let toolUseId = dto.tool_use_id?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            let label = dto.label?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            return .toolStart(
                toolUseId: toolUseId.isEmpty ? dto.name : toolUseId,
                name: dto.name,
                label: label.isEmpty ? dto.name : label
            )
        case "agent.tool":
            guard let dto = try? sseEvent.decodeJSON(ToolDTO.self) else { return nil }
            let cleanedToolUseId = dto.tool_use_id?.trimmingCharacters(in: .whitespacesAndNewlines)
            return .tool(
                toolUseId: (cleanedToolUseId?.isEmpty == false) ? cleanedToolUseId : nil,
                name: dto.name,
                isError: dto.is_error ?? false
            )
        case "system.event":
            let dto = try? sseEvent.decodeJSON(SystemOrTaskEventDTO.self)
            let kind = (firstNonEmpty(dto?.kind, dto?.type, dto?.event, dto?.status) ?? "").lowercased()
            let outcome = dto?.outcome?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            let visibleText = firstNonEmpty(dto?.text, dto?.message, dto?.error, dto?.reason, dto?.summary, dto?.label)
            if kind == "refused" || outcome == "refused" {
                return .final(text: visibleText ?? "Request refused.", outcome: "refused")
            }
            if kind == "error" || kind == "failed" || kind == "rejected" || dto?.error != nil {
                let effectiveOutcome = outcome ?? (kind.isEmpty ? "error" : kind)
                return .final(text: visibleText ?? "System error: \(effectiveOutcome)", outcome: effectiveOutcome)
            }
            let fallbackText = visibleText ?? (!kind.isEmpty ? kind : firstNonEmpty(sseEvent.data))
            guard let fallbackText else { return nil }
            return .phase(label: fallbackText, activity: kind.isEmpty ? "system" : kind, tool: nil)
        case "task.event":
            let dto = try? sseEvent.decodeJSON(SystemOrTaskEventDTO.self)
            let kind = (firstNonEmpty(dto?.kind, dto?.type, dto?.event, dto?.status) ?? "").lowercased()
            let outcome = dto?.outcome?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            let visibleText = firstNonEmpty(dto?.text, dto?.message, dto?.error, dto?.reason, dto?.summary, dto?.label)
            if kind == "refused" || outcome == "refused" {
                return .final(text: visibleText ?? "Task refused.", outcome: "refused")
            }
            if kind == "error" || kind == "failed" || dto?.error != nil {
                return .phase(label: visibleText ?? "Task error (\(kind.isEmpty ? "failed" : kind))", activity: "error", tool: nil)
            }
            let fallbackText = visibleText ?? (!kind.isEmpty ? kind : firstNonEmpty(sseEvent.data))
            guard let fallbackText else { return nil }
            return .phase(label: fallbackText, activity: kind.isEmpty ? "task" : kind, tool: nil)
        case "heartbeat":
            return .heartbeat
        default:
            return nil
        }
    }
}
