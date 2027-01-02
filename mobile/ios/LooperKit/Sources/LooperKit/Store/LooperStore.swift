import Foundation
import Observation

/// Top-level mobile navigation tabs (strictly aligned with RFC M-D10).
public enum AppTab: String, CaseIterable, Sendable, Hashable {
    case managerChat
    case workbench
    case inbox
    case servers
}

/// Live connection state of the currently selected Looper server.
public enum ConnectionState: Sendable, Equatable {
    case disconnected
    case connecting
    case connected
    case hostOffline(slug: String?, message: String)
    case reauthRequired(String)
    case error(String)

    public var isHostOffline: Bool {
        if case .hostOffline = self {
            return true
        }
        return false
    }
}

/// Persists the list of paired `ServerProfile`s (tokens live separately in `TokenStore`).
public protocol ServerProfileStore: Sendable {
    func loadProfiles() -> [ServerProfile]
    func saveProfiles(_ profiles: [ServerProfile])
    func loadActiveServerId() -> UUID?
    func saveActiveServerId(_ id: UUID?)
}

/// In-memory `ServerProfileStore` for tests and previews.
public final class InMemoryServerProfileStore: ServerProfileStore, @unchecked Sendable {
    private let lock = NSLock()
    private var profiles: [ServerProfile]
    private var activeId: UUID?

    public init(profiles: [ServerProfile] = [], activeId: UUID? = nil) {
        self.profiles = profiles
        self.activeId = activeId
    }

    public func loadProfiles() -> [ServerProfile] {
        lock.lock()
        defer { lock.unlock() }
        return profiles
    }

    public func saveProfiles(_ profiles: [ServerProfile]) {
        lock.lock()
        defer { lock.unlock() }
        self.profiles = profiles
    }

    public func loadActiveServerId() -> UUID? {
        lock.lock()
        defer { lock.unlock() }
        return activeId
    }

    public func saveActiveServerId(_ id: UUID?) {
        lock.lock()
        defer { lock.unlock() }
        self.activeId = id
    }
}

/// `UserDefaults`-backed server profile list (never stores tokens).
public final class UserDefaultsServerProfileStore: ServerProfileStore, @unchecked Sendable {
    private let defaults: UserDefaults
    private let profilesKey: String
    private let activeIdKey: String

    public init(
        suiteName: String? = nil,
        profilesKey: String = "looper.ios.server_profiles",
        activeIdKey: String = "looper.ios.active_server_id"
    ) {
        self.defaults = suiteName.flatMap { UserDefaults(suiteName: $0) } ?? .standard
        self.profilesKey = profilesKey
        self.activeIdKey = activeIdKey
    }

    public func loadProfiles() -> [ServerProfile] {
        guard let data = defaults.data(forKey: profilesKey) else { return [] }
        return (try? JSONDecoder().decode([ServerProfile].self, from: data)) ?? []
    }

    public func saveProfiles(_ profiles: [ServerProfile]) {
        if let data = try? JSONEncoder().encode(profiles) {
            defaults.set(data, forKey: profilesKey)
        }
    }

    public func loadActiveServerId() -> UUID? {
        guard let raw = defaults.string(forKey: activeIdKey) else { return nil }
        return UUID(uuidString: raw)
    }

    public func saveActiveServerId(_ id: UUID?) {
        if let id {
            defaults.set(id.uuidString, forKey: activeIdKey)
        } else {
            defaults.removeObject(forKey: activeIdKey)
        }
    }
}

/// Validation errors when pairing via a direct device token (`looper_dev_...`).
public enum DirectTokenError: Error, LocalizedError, Sendable, Equatable {
    case emptyToken
    case invalidPrefix

    public var errorDescription: String? {
        switch self {
        case .emptyToken:
            return "Please enter a device token."
        case .invalidPrefix:
            return "Device token must start with 'looper_dev_'."
        }
    }
}

/// `@MainActor @Observable` state coordinator for Looper iOS.
@MainActor
@Observable
public final class LooperStore {
    public typealias ClientFactory = @Sendable (ServerProfile?, any TokenStore) -> any LooperClientProtocol

    private static let languagePreferenceDefaultsKey = "looper.ios.language_preference"

    public var servers: [ServerProfile]
    public var activeServerId: UUID?
    public var selectedTab: AppTab = .managerChat

    public var languagePreference: LooperLanguagePreference {
        didSet {
            userDefaults.set(languagePreference.rawValue, forKey: Self.languagePreferenceDefaultsKey)
        }
    }
    public var workbenchGroupingMode: WorkbenchGroupingMode = .status
    public var simulatorShouldOpenSwitcherOnAppear: Bool = false
    public private(set) var workbenchTasks: [TaskSummary] = []
    public private(set) var archivedTaskIds: Set<String> = []
    public private(set) var collabRequestsById: [String: EmployeeCollabRequest] = [:]
    public private(set) var activeHandoffs: [EmployeeCollabRequest] = []
    public var selectedWorkbenchManagerFilter: String? = nil

    public var highlightedGateId: String?
    public var highlightedWorkItemId: String?
    public var highlightedClientRequestId: String?
    public var highlightedDesktopApprovalId: String?
    public var highlightedTaskId: String?
    public var pendingIncomingPairingURI: PairingURI?
    public var pendingSharedDraft: String?
    public var pendingConfirmation: ConfirmationChallenge?

    public var connectionState: ConnectionState = .disconnected
    public var snapshot: BootstrapSnapshot? {
        didSet {
            preferTasksPageStatusInMerge = false
            rebuildWorkbenchTasks()
        }
    }
    public var serverHealth: ServerHealthSummary?
    public var managers: [ManagerInfo] = []
    public var selectedManagerId: String = "manager"
    public var managerSessions: [ManagerSessionInfo] = []
    public var pendingDesktopApprovals: [DesktopApprovalItem] = []
    public var pendingCostHolds: [CostHoldItem] = []
    public var providerPoolAccounts: [ProviderPoolAccount] = []
    public var schedules: [ScheduleItem] = []
    public var webhooks: [WebhookEndpointItem] = []
    public var intelligenceLoopState: OptionalCapabilityResult<IntelligenceLoopSnapshot>?
    public var desktopDoctorState: OptionalCapabilityResult<DesktopDoctorSnapshot>?
    public var taskBrowserTabs: [String: OptionalCapabilityResult<[EmbeddedBrowserTabSummary]>] = [:]
    public var taskBrowserAnnotations: [String: OptionalCapabilityResult<[BrowserAnnotationSummary]>] = [:]
    public var taskBrowserVerification: [String: OptionalCapabilityResult<BrowserVerificationSummary?>] = [:]
    public var isLoadingOpsMonitor: Bool = false
    public var opsMonitorErrorMessage: String?
    public var lastTestPushSummary: String?
    public var messages: [ChatTurnItem] = []
    public var isSendingMessage: Bool = false
    public var isLoadingHistory: Bool = false
    public var canSteerActiveTurn: Bool = false
    public var activeTurnMessageId: String?
    public var lastEventId: String?
    public var isRefreshing: Bool = false
    public var lastErrorMessage: String?
    public var chatSessionId: String = "mobile-main"
    public var pendingPushRegistration: PushTokenRegistration?
    public private(set) var resolvedEndpointByServerId: [UUID: URL] = [:]
    public private(set) var currentNetworkInterface: NetworkInterfaceClass
    public private(set) var lastPromotionDecision: DirectPromotionDecision?
    public private(set) var directPromotionProbeCount: Int = 0
    public private(set) var isEventStreamActive: Bool = false
    public private(set) var liveWorkerBuffers: [String: LiveWorkerStreamBuffer] = [:]
    public private(set) var liveWorkersByTaskId: [String: LiveWorkersListResponse] = [:]
    public private(set) var liveWorkerStatesByDispatchId: [String: LiveWorkerStateEvent] = [:]
    public private(set) var fleetPulse: FleetPulseSnapshot?
    public private(set) var fleetPulseSupported: Bool = true
    public private(set) var botSessions: [FleetPulseSessionItem] = []
    public private(set) var activeSessionRouteEvents: [SessionRouteEvent] = []
    public private(set) var specialists: [WorkerSpecialist] = []
    public private(set) var specialistsSupported: Bool = true
    public private(set) var taskCollaborationByTaskId: [String: TaskCollaborationScorecard] = [:]
    public private(set) var liveRoomMessagesByTaskId: [String: [LiveWorkerRoomMessage]] = [:]
    public private(set) var workItems: [WorkItem] = []
    public private(set) var workItemsSupported: Bool = true
    public private(set) var isLoadingWorkItems: Bool = false
    public private(set) var automations: [AutomationSummary] = []
    public private(set) var automationsSupported: Bool = true
    public private(set) var contractGateDecisions: [ContractGateSummary] = []
    public private(set) var contractGatesSupported: Bool = true
    public private(set) var botMailThreads: [BotMailThread] = []
    public private(set) var botMailSupported: Bool = true
    public private(set) var isLoadingBotMail: Bool = false
    public private(set) var botGroupRooms: [BotGroupRoom] = []
    public private(set) var botRoomsSupported: Bool = true
    public private(set) var isLoadingBotRooms: Bool = false
    public private(set) var taskBoardItems: [TaskBoardItem] = []
    public private(set) var taskBoardColumnCounts: TaskBoardColumnCounts = TaskBoardColumnCounts()
    public private(set) var taskBoardSupported: Bool = true
    public private(set) var taskBoardUsingFallback: Bool = false
    public private(set) var isLoadingTaskBoard: Bool = false
    public var taskTraceSummaryByTaskId: [String: OptionalCapabilityResult<LLMTraceSummarySnapshot>] = [:]
    public private(set) var sseResyncRevision: Int = 0
    public private(set) var taskChangedRevision: Int = 0
    public private(set) var connectionGeneration: UInt64 = 0

    private enum CoalescedRefreshTopic: Hashable {
        case activity
        case fleetPulse
        case workItems
        case automations
        case contractGates
        case botMail
        case botRooms
        case taskBoard
    }

    private struct CoalescedRefreshState {
        var task: Task<Void, Never>?
        var windowStartUptimeNs: UInt64?
        var isRunning: Bool = false
        var needsTrailingRefresh: Bool = false
    }

    private let tokenStore: any TokenStore
    private let profileStore: any ServerProfileStore
    private let userDefaults: UserDefaults
    private let networkMonitor: any NetworkPathMonitoring
    private let connectionManager: ConnectionManager
    private let clientFactory: ClientFactory
    private let activityDebounceNanoseconds: UInt64
    private let activityDebounceMaxWaitNanoseconds: UInt64
    private let directPromotionProbeIntervalNanoseconds: UInt64
    private var eventStreamGeneration: UInt64 = 0
    private var eventStreamTask: Task<Void, Never>?
    private var networkMonitorTask: Task<Void, Never>?
    private var directPromotionTask: Task<Void, Never>?
    private var coalescedRefreshStates: [CoalescedRefreshTopic: CoalescedRefreshState] = [:]
    private var inFlightNeedsYouOptimisticByItemId: [String: TaskBoardItem] = [:]
    private var liveWorkersRefreshTasks: [String: Task<Void, Never>] = [:]
    private var sendMessageTask: Task<Void, Never>?
    private var pendingConfirmationFollowUp: (@MainActor () async -> Void)?
    private var inflightBootstrap: (token: UUID, serverId: UUID, generation: UInt64, task: Task<Void, Never>)?
    private var loadedHistorySessionKey: String?
    private var cachedTasksPageTasks: [TaskSummary] = []
    private var preferTasksPageStatusInMerge: Bool = false

    public var activeServer: ServerProfile? {
        guard let activeServerId else { return servers.first }
        return servers.first(where: { $0.id == activeServerId })
    }

    public var activeEndpoint: ServerEndpoint? {
        guard let server = activeServer else { return nil }
        if let resolved = resolvedEndpointByServerId[server.id],
           let match = server.endpoint(for: resolved) {
            return match
        }
        return server.endpoints.first
    }

    public var activeEndpointURL: URL? {
        guard let server = activeServer else { return nil }
        return resolvedEndpointByServerId[server.id] ?? server.baseURL
    }

    public var isUsingFallbackEndpoint: Bool {
        guard let server = activeServer, let resolved = resolvedEndpointByServerId[server.id] else {
            return false
        }
        return resolved != server.baseURL
    }

    /// Human-readable label describing the active transport path:
    /// `"Direct LAN"`, `"LAN HTTP"`, `"Direct HTTPS"`, `"Relay"`, or `"Host Offline"`.
    public var activeTransportLabel: String {
        if case .hostOffline = connectionState {
            return "Host Offline"
        }
        guard let endpoint = activeEndpoint else {
            return "Disconnected"
        }
        return endpoint.transportLabel
    }

    /// True when the active connection is using plaintext HTTP over a private LAN address.
    public var isUsingPlaintextLAN: Bool {
        guard !connectionState.isHostOffline else { return false }
        return activeEndpoint?.isPlaintextLAN == true
    }

    /// First 12 hex characters of the active endpoint's pinned SHA-256 certificate digest, if any.
    public var activePinnedFingerprintPrefix: String? {
        activeEndpoint?.fingerprintPrefix
    }

    public var activeEndpointMode: ActiveEndpointMode {
        guard let endpoint = activeEndpoint else { return .direct }
        return ActiveEndpointMode(endpointKind: endpoint.kind)
    }

    public var isDirectPromotionTimerRunning: Bool {
        directPromotionTask != nil
    }

    /// Human-readable hysteresis & endpoint promotion status shown in `ServersView`.
    public var hysteresisStatusSummary: String {
        guard connectionState == .connected, let endpoint = activeEndpoint else {
            return "Idle"
        }
        let tracker = connectionManager.hysteresisTracker
        if endpoint.kind != .relay {
            return "Direct (\(endpoint.transportLabel)) · Stable"
        }
        let dwell = tracker.remainingDwellSeconds()
        if dwell > 0 {
            return "Relay · Dwell cooldown (\(Int(ceil(dwell)))s)"
        }
        let streak = tracker.consecutiveDirectSuccesses
        let required = tracker.policy.requiredConsecutiveSuccesses
        if streak > 0 {
            return "Relay · Promoting direct (\(streak)/\(required))"
        }
        if case .accumulating(let current, let req) = lastPromotionDecision {
            return "Relay · Promoting direct (\(current)/\(req))"
        }
        return "Relay · Watching LAN (every 20s)"
    }

    public var effectiveLanguageCode: String {
        languagePreference.resolvedCode()
    }

    public var isChineseLocale: Bool {
        effectiveLanguageCode == "zh"
    }

    public func tx(_ zh: String, _ en: String) -> String {
        isChineseLocale ? zh : en
    }

    public var activeManagerInfo: ManagerInfo? {
        managers.first(where: { $0.id == selectedManagerId })
    }

    public var isCurrentTargetFrontDeskSecretary: Bool {
        activeManagerInfo?.isFrontDeskSecretary ?? (selectedManagerId == "manager")
    }

    public var frontDeskManagers: [ManagerInfo] {
        managers.filter { $0.isFrontDeskSecretary && $0.isActiveForSelection }
    }

    public var activeBackOfficeEmployees: [ManagerInfo] {
        managers.filter { $0.isBackOfficeEmployee && $0.isActiveForSelection }
    }

    public var activeBots: [ManagerInfo] {
        activeBackOfficeEmployees
    }

    public var archivedOrDisabledEmployees: [ManagerInfo] {
        managers.filter { $0.isBackOfficeEmployee && !$0.isActiveForSelection }
    }

    public var archivedOrDisabledBots: [ManagerInfo] {
        archivedOrDisabledEmployees
    }

    /// All active selectable targets (Secretary + active Bots).
    public var allActiveBotTargets: [ManagerInfo] {
        var result: [ManagerInfo] = []
        if !frontDeskManagers.isEmpty {
            result.append(contentsOf: frontDeskManagers)
        } else {
            result.append(ManagerInfo(id: "manager", name: tx("秘书", "Secretary"), enabled: true, builtin: true, routingMode: "global"))
        }
        result.append(contentsOf: activeBots)
        return result
    }

    public func displayName(for manager: ManagerInfo) -> String {
        let trimmed = manager.name.trimmingCharacters(in: .whitespacesAndNewlines)
        let folded = trimmed.lowercased()
        let isGenericDefault = trimmed.isEmpty
            || trimmed == "管家"
            || trimmed == "数字员工"
            || trimmed == "前台秘书"
            || trimmed == "秘书"
            || folded == "manager"
            || folded == "manager (管家)"
            || folded == "manager(管家)"
            || folded == "digital employee"
            || folded == "front-desk secretary"
            || folded == "secretary"
        if manager.id == "manager" && isGenericDefault {
            return tx("秘书", "Secretary")
        }
        return trimmed
    }

    public var activeManagerDisplayName: String {
        if let found = managers.first(where: { $0.id == selectedManagerId }) {
            return displayName(for: found)
        }
        if selectedManagerId == "manager" {
            return tx("秘书", "Secretary")
        }
        return selectedManagerId
    }

    public var localizedTransportLabel: String {
        switch activeTransportLabel {
        case "Direct LAN":
            return tx("局域网直连", "Direct LAN")
        case "LAN HTTP":
            return tx("局域网 HTTP", "LAN HTTP")
        case "Direct HTTPS":
            return tx("HTTPS 直连", "Direct HTTPS")
        case "Relay":
            return tx("中继", "Relay")
        case "Host Offline":
            return tx("主机离线", "Host Offline")
        case "Disconnected":
            return tx("未连接", "Disconnected")
        default:
            return activeTransportLabel
        }
    }

    public func localizedStatusLabel(_ raw: String) -> String {
        switch raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
        case "running", "in_progress", "executing", "planning":
            return tx("进行中", "Running")
        case "working":
            return tx("运行中", "Working")
        case "idle":
            return tx("待命", "Idle")
        case "waiting_user", "waiting", "needs_you", "awaiting_user":
            return tx("待你处理", "Needs You")
        case "cost_hold", "awaiting_budget":
            return tx("花费等待", "Cost Hold")
        case "completed", "done", "verified":
            return tx("已完成", "Completed")
        case "stopped":
            return tx("已停止", "Stopped")
        case "failed", "error":
            return tx("失败", "Failed")
        case "cancelled", "canceled":
            return tx("已取消", "Cancelled")
        case "draft", "init", "pending":
            return tx("草稿", "Draft")
        default:
            return raw.replacingOccurrences(of: "_", with: " ").capitalized
        }
    }

    public var activeRoleBadgeText: String {
        isCurrentTargetFrontDeskSecretary
            ? tx("秘书", "Secretary")
            : tx("Bot", "Bot")
    }

    /// Resolves the canonical `session_key` for the currently active chat session.
    public var activeSessionKey: String {
        if let found = managerSessions.first(where: { $0.sessionId == chatSessionId || $0.key == chatSessionId }) {
            return found.key
        }
        if let found = botSessions.first(where: {
            $0.botId == selectedManagerId && ($0.chatSessionId == chatSessionId || $0.sessionKey == chatSessionId || $0.effectiveChatSessionId == chatSessionId)
        }) {
            return found.sessionKey
        }
        if let found = fleetPulse?.activeSessions.first(where: {
            $0.botId == selectedManagerId && ($0.chatSessionId == chatSessionId || $0.sessionKey == chatSessionId || $0.effectiveChatSessionId == chatSessionId)
        }) {
            return found.sessionKey
        }
        if chatSessionId.hasPrefix("op-") {
            return "operator:web:\(chatSessionId)"
        }
        if chatSessionId == "mobile-main" {
            return "main"
        }
        return chatSessionId
    }

    /// Returns enriched Session metadata (`project_name`, `runtime_state`, `active_worker_count`)
    /// for a `ManagerSessionInfo` row from `/api/v1/sessions/list` or `/api/v1/fleet/pulse`.
    public func enrichedSessionMetadata(for session: ManagerSessionInfo) -> FleetPulseSessionItem? {
        let candidates = botSessions + (fleetPulse?.activeSessions ?? [])
        return candidates.first { item in
            item.botId == selectedManagerId && (
                item.sessionKey == session.key
                    || (session.sessionId != nil && (item.chatSessionId == session.sessionId || item.effectiveChatSessionId == session.sessionId))
                    || (session.taskId != nil && item.legacyTaskId == session.taskId)
            )
        }
    }

    public func activeTaskCount(forManagerId managerId: String) -> Int {
        workbenchTasks.filter { task in
            (task.managerId ?? "manager") == managerId
                && (task.group == "in_progress" || task.group == "needs_you" || task.hasCostHold)
        }.count
    }

    public var activeManagerName: String {
        if let found = managers.first(where: { $0.id == selectedManagerId }) {
            return found.name
        }
        return selectedManagerId == "manager" ? "Default Manager" : selectedManagerId
    }

    public var activeSessionTitle: String {
        if let found = managerSessions.first(where: { $0.sessionId == chatSessionId || $0.key == chatSessionId }) {
            return found.name
        }
        if chatSessionId == "main" {
            return "Desktop Main"
        }
        return chatSessionId == "mobile-main" ? "Main Session" : chatSessionId
    }

    public var needsYouWorkItems: [WorkItem] {
        guard workItemsSupported else { return [] }
        return workItems.filter { $0.parsedStatus == .needsYou }
    }

    public var activeWorkItems: [WorkItem] {
        guard workItemsSupported else { return [] }
        return workItems.filter { !$0.parsedStatus.isTerminal }
    }

    public var inboxBadgeCount: Int {
        let baseCount = (snapshot?.pendingGates.count ?? 0) + (snapshot?.pendingClientRequests.count ?? 0)
        let holdCount = max(pendingCostHolds.count, snapshot?.costHoldTasks.count ?? 0)
        let desktopCount = max(pendingDesktopApprovals.count, snapshot?.pendingDesktopApprovalsCount ?? 0)
        return baseCount + holdCount + desktopCount + needsYouWorkItems.count
    }

    public var canStopActiveTurn: Bool {
        guard isSendingMessage, activeTurnMessageId != nil else { return false }
        return messages.last(where: { $0.role == .assistant && $0.isStreaming })?.canStop ?? false
    }

    public init(
        tokenStore: any TokenStore,
        profileStore: any ServerProfileStore = UserDefaultsServerProfileStore(),
        networkMonitor: (any NetworkPathMonitoring)? = nil,
        connectionManager: ConnectionManager = ConnectionManager(),
        activityDebounceNanoseconds: UInt64 = 450_000_000,
        activityDebounceMaxWaitNanoseconds: UInt64? = nil,
        directPromotionProbeIntervalNanoseconds: UInt64 = 20_000_000_000,
        userDefaults: UserDefaults = .standard,
        clientFactory: ClientFactory? = nil
    ) {
        self.tokenStore = tokenStore
        self.profileStore = profileStore
        self.userDefaults = userDefaults
        if let savedRaw = userDefaults.string(forKey: Self.languagePreferenceDefaultsKey),
           let savedPref = LooperLanguagePreference(rawValue: savedRaw) {
            self.languagePreference = savedPref
        } else {
            self.languagePreference = .system
        }
        #if canImport(Network)
        let resolvedMonitor: any NetworkPathMonitoring = networkMonitor ?? NWPathMonitorAdapter()
        #else
        let resolvedMonitor: any NetworkPathMonitoring = networkMonitor ?? StubNetworkPathMonitor(initialInterface: .wifi)
        #endif
        self.networkMonitor = resolvedMonitor
        self.connectionManager = connectionManager
        self.currentNetworkInterface = resolvedMonitor.currentInterface
        self.activityDebounceNanoseconds = activityDebounceNanoseconds
        let defaultMaxWait = activityDebounceNanoseconds == 0
            ? 0
            : activityDebounceNanoseconds.multipliedReportingOverflow(by: 4).overflow
                ? UInt64.max
                : activityDebounceNanoseconds * 4
        self.activityDebounceMaxWaitNanoseconds = max(activityDebounceNanoseconds, activityDebounceMaxWaitNanoseconds ?? defaultMaxWait)
        self.directPromotionProbeIntervalNanoseconds = max(1_000_000, directPromotionProbeIntervalNanoseconds)
        let sharedConnectionManager = connectionManager
        self.clientFactory = clientFactory ?? { profile, store in
            LooperAPIClient(profile: profile, tokenStore: store, connectionManager: sharedConnectionManager)
        }
        let loaded = profileStore.loadProfiles()
        self.servers = loaded
        if let savedActive = profileStore.loadActiveServerId(),
           loaded.contains(where: { $0.id == savedActive }) {
            self.activeServerId = savedActive
        } else {
            self.activeServerId = loaded.first?.id
        }
    }

    // MARK: - Pairing & Multi-Server Management

    /// Parses an incoming `looper://pair?...` deep link from `.onOpenURL` and stages it
    /// for one-tap operator confirmation in the UI.
    @discardableResult
    public func handleIncomingURL(_ url: URL) throws -> PairingURI {
        let parsed = try PairingURI.parse(url: url)
        pendingIncomingPairingURI = parsed
        return parsed
    }

    /// Handles non-pairing `looper://` navigation deep links such as `looper://task/<taskId>`
    /// (from Live Activities) and `looper://gates` / `looper://inbox`.
    /// Returns `true` when the URL was handled as a navigation deep link.
    @discardableResult
    public func handleDeepLinkURL(_ url: URL) -> Bool {
        guard let components = URLComponents(url: url, resolvingAgainstBaseURL: false),
              components.scheme?.lowercased() == "looper",
              let host = components.host?.lowercased() else {
            return false
        }

        let pathSegments = components.path
            .split(separator: "/")
            .map { String($0).trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }

        switch host {
        case "task", "tasks":
            let queryTaskId = components.queryItems?
                .first(where: { $0.name == "id" || $0.name == "task_id" })?
                .value?
                .trimmingCharacters(in: .whitespacesAndNewlines)
            let resolvedTaskId = pathSegments.first ?? (queryTaskId?.isEmpty == false ? queryTaskId : nil)
            highlightedGateId = nil
            highlightedClientRequestId = nil
            highlightedDesktopApprovalId = nil
            highlightedTaskId = resolvedTaskId
            selectedTab = .workbench
            return true
        case "gates", "gate", "inbox":
            let queryGateId = components.queryItems?
                .first(where: { $0.name == "id" || $0.name == "gate_id" })?
                .value?
                .trimmingCharacters(in: .whitespacesAndNewlines)
            highlightedTaskId = nil
            highlightedWorkItemId = nil
            highlightedClientRequestId = nil
            highlightedDesktopApprovalId = nil
            highlightedGateId = pathSegments.first ?? (queryGateId?.isEmpty == false ? queryGateId : nil)
            selectedTab = .inbox
            return true
        case "work_item", "work_items", "work-item", "work-items":
            let queryItemId = components.queryItems?
                .first(where: { $0.name == "id" || $0.name == "item_id" })?
                .value?
                .trimmingCharacters(in: .whitespacesAndNewlines)
            highlightedTaskId = nil
            highlightedGateId = nil
            highlightedClientRequestId = nil
            highlightedDesktopApprovalId = nil
            highlightedWorkItemId = pathSegments.first ?? (queryItemId?.isEmpty == false ? queryItemId : nil)
            selectedTab = .inbox
            return true
        default:
            return false
        }
    }

    /// Handles an incoming `looper://share?text=...&url=...` deep link from `LooperShareExtension`,
    /// pre-filling the Manager Chat composer and switching to the Manager tab.
    @discardableResult
    public func handleShareURL(_ url: URL) -> Bool {
        guard let payload = IncomingSharePayload.parse(url: url) else {
            return false
        }
        let draft = payload.composedDraft
        guard !draft.isEmpty else { return false }
        if let existing = pendingSharedDraft, !existing.isEmpty {
            pendingSharedDraft = "\(existing)\n\(draft)"
        } else {
            pendingSharedDraft = draft
        }
        selectedTab = .managerChat
        return true
    }

    @discardableResult
    public func pairServer(
        uri: PairingURI,
        deviceName: String,
        osVersion: String = "",
        appVersion: String = ""
    ) async throws -> ServerProfile {
        let client = clientFactory(nil, tokenStore)
        let exchangeRequest = PairExchangeRequest(
            code: uri.code,
            deviceName: deviceName,
            platform: "ios",
            osVersion: osVersion,
            appVersion: appVersion
        )

        let candidates = ConnectionManager.orderedEndpoints(
            from: uri.endpoints,
            network: currentNetworkInterface
        )
        var exchangeResult: (endpoint: ServerEndpoint, response: PairExchangeResponse)?
        var lastError: (any Error)?

        for candidate in candidates {
            do {
                let response = try await client.exchangePairingCode(
                    baseURL: candidate.url,
                    request: exchangeRequest,
                    pinnedCertSHA256: candidate.pinnedCertSHA256
                )
                exchangeResult = (candidate, response)
                break
            } catch let apiError as LooperAPIError {
                if apiError.isAuthOrPolicyError {
                    throw apiError
                }
                if apiError.isRetryableEndpointError {
                    lastError = apiError
                    continue
                }
                throw apiError
            } catch {
                lastError = error
                continue
            }
        }

        guard let (pairedEndpoint, response) = exchangeResult else {
            throw lastError ?? LooperAPIError.networkError("Unable to reach any pairing endpoint.")
        }

        let displayName = uri.suggestedName
            ?? response.serverName
            ?? uri.serverURL.host
            ?? "Looper"

        let profile = try ServerProfile(
            name: displayName,
            endpoints: uri.endpoints,
            deviceId: response.deviceId,
            scope: response.scope
        )
        try tokenStore.save(token: response.deviceToken, forKey: profile.tokenKey)

        resetActiveSessionState()
        removeStaleProfiles(matchingDeviceId: profile.deviceId, keeping: profile.id)
        servers.append(profile)
        activeServerId = profile.id
        resolvedEndpointByServerId[profile.id] = pairedEndpoint.url
        pendingIncomingPairingURI = nil
        persistProfiles()

        await refreshBootstrap()
        await flushPendingPushTokenIfNeeded()
        if activeServerId == profile.id && connectionState == .connected && !isEventStreamActive {
            startEventStream()
        }
        return profile
    }

    /// Direct Device Token connection mode: validates the URL (HTTPS remote or direct private LAN) and
    /// `looper_dev_` token via `GET /api/mobile/bootstrap`, saves credentials, and activates immediately.
    @discardableResult
    public func connectWithDirectToken(
        serverURL: URL,
        deviceToken: String,
        suggestedName: String? = nil,
        alternateURLs: [URL] = [],
        pinnedCertSHA256: String? = nil,
        endpointKind: EndpointKind? = nil
    ) async throws -> ServerProfile {
        let normalizedURL = try ServerProfile.validateAndNormalizeURL(serverURL)
        let primaryEndpoint = try ServerEndpoint(
            url: normalizedURL,
            kind: endpointKind,
            pinnedCertSHA256: pinnedCertSHA256
        )
        let trimmedToken = deviceToken.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedToken.isEmpty else {
            throw DirectTokenError.emptyToken
        }
        guard trimmedToken.hasPrefix("looper_dev_") else {
            throw DirectTokenError.invalidPrefix
        }

        let client = clientFactory(nil, tokenStore)
        let verifiedSnapshot = try await client.fetchBootstrap(
            at: primaryEndpoint.url,
            bearerToken: trimmedToken,
            pinnedCertSHA256: primaryEndpoint.pinnedCertSHA256,
            timeout: nil
        )

        let derivedDeviceId: String
        if let serverDeviceId = verifiedSnapshot.deviceId?.trimmingCharacters(in: .whitespacesAndNewlines),
           !serverDeviceId.isEmpty {
            derivedDeviceId = serverDeviceId
        } else {
            let suffix = String(trimmedToken.dropFirst("looper_dev_".count).prefix(12))
            derivedDeviceId = "dev-\(suffix.isEmpty ? UUID().uuidString.prefix(12).lowercased() : suffix)"
        }

        let trimmedSuggested = suggestedName?.trimmingCharacters(in: .whitespacesAndNewlines)
        let displayName = (trimmedSuggested?.isEmpty == false ? trimmedSuggested : nil)
            ?? verifiedSnapshot.serverName
            ?? normalizedURL.host
            ?? "Looper"

        let hasDirectLAN = primaryEndpoint.kind == .directLAN
            || alternateURLs.contains { ServerProfile.isDirectLANHost($0.host ?? "") }
        var builtEndpoints: [ServerEndpoint] = [primaryEndpoint]
        for alt in alternateURLs {
            let normalizedAlt = try ServerProfile.validateAndNormalizeURL(alt)
            let altKind = ServerEndpoint.inferKind(for: normalizedAlt, hasDirectLANPeer: hasDirectLAN)
            let ep = try ServerEndpoint(url: normalizedAlt, kind: altKind)
            if !builtEndpoints.contains(where: { $0.url == ep.url }) {
                builtEndpoints.append(ep)
            }
        }

        let profile = try ServerProfile(
            name: displayName,
            endpoints: builtEndpoints,
            deviceId: derivedDeviceId,
            scope: verifiedSnapshot.deviceScope ?? .full
        )
        try tokenStore.save(token: trimmedToken, forKey: profile.tokenKey)

        resetActiveSessionState()
        removeStaleProfiles(matchingDeviceId: profile.deviceId, keeping: profile.id)
        servers.append(profile)
        activeServerId = profile.id
        resolvedEndpointByServerId[profile.id] = primaryEndpoint.url
        persistProfiles()

        snapshot = verifiedSnapshot
        if !verifiedSnapshot.eventSeq.isEmpty {
            lastEventId = verifiedSnapshot.eventSeq
        }
        connectionState = .connected
        lastErrorMessage = nil

        await flushPendingPushTokenIfNeeded()
        if activeServerId == profile.id {
            startEventStream()
        }
        return profile
    }

    public func addAlternateURL(_ url: URL, to serverId: UUID) throws {
        guard let index = servers.firstIndex(where: { $0.id == serverId }) else { return }
        try servers[index].addAlternateURL(url)
        persistProfiles()
    }

    public func removeAlternateURL(_ url: URL, from serverId: UUID) {
        guard let index = servers.firstIndex(where: { $0.id == serverId }) else { return }
        servers[index].removeAlternateURL(url)
        if resolvedEndpointByServerId[serverId] == url {
            resolvedEndpointByServerId[serverId] = servers[index].baseURL
        }
        persistProfiles()
    }

    public func addEndpoint(_ endpoint: ServerEndpoint, to serverId: UUID) throws {
        guard let index = servers.firstIndex(where: { $0.id == serverId }) else { return }
        try servers[index].addEndpoint(endpoint)
        persistProfiles()
        reconnectIfActiveServer(serverId)
    }

    public func removeEndpoint(url: URL, from serverId: UUID) {
        guard let index = servers.firstIndex(where: { $0.id == serverId }) else { return }
        let normalized = (try? ServerProfile.validateAndNormalizeURL(url)) ?? url
        servers[index].removeEndpoint(url: url)
        if resolvedEndpointByServerId[serverId] == url || resolvedEndpointByServerId[serverId] == normalized {
            resolvedEndpointByServerId[serverId] = servers[index].baseURL
        }
        persistProfiles()
        reconnectIfActiveServer(serverId)
    }

    public func updateEndpoint(_ endpoint: ServerEndpoint, in serverId: UUID) throws {
        guard let index = servers.firstIndex(where: { $0.id == serverId }) else { return }
        try servers[index].updateEndpoint(endpoint)
        persistProfiles()
        reconnectIfActiveServer(serverId)
    }

    public func moveEndpoints(fromOffsets source: IndexSet, toOffset destination: Int, in serverId: UUID) {
        guard let index = servers.firstIndex(where: { $0.id == serverId }) else { return }
        servers[index].moveEndpoints(fromOffsets: source, toOffset: destination)
        persistProfiles()
        reconnectIfActiveServer(serverId)
    }

    private func reconnectIfActiveServer(_ serverId: UUID) {
        guard activeServerId == serverId else { return }
        connectionManager.hysteresisTracker.resetToDirect()
        Task { [weak self] in
            await self?.refreshBootstrap(force: true)
        }
    }

    public func selectServer(_ serverId: UUID, refresh: Bool = true) async {
        guard servers.contains(where: { $0.id == serverId }) else { return }
        let didChange = activeServerId != serverId
        if didChange {
            resetActiveSessionState()
            activeServerId = serverId
            persistProfiles()
        }
        let targetGeneration = connectionGeneration
        if refresh {
            await refreshBootstrap()
            guard connectionGeneration == targetGeneration && activeServerId == serverId else { return }
            await flushPendingPushTokenIfNeeded()
            if connectionGeneration == targetGeneration && activeServerId == serverId && connectionState == .connected && !isEventStreamActive {
                startEventStream()
            }
        } else if didChange && connectionGeneration == targetGeneration && activeServerId == serverId {
            startEventStream()
        }
    }

    public func disconnectActiveServer() async {
        guard let server = activeServer else { return }
        resetActiveSessionState()
        let disconnectGeneration = connectionGeneration
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        try? await client.disconnect()
        try? tokenStore.delete(forKey: server.tokenKey)

        servers.removeAll { $0.id == server.id }
        resolvedEndpointByServerId.removeValue(forKey: server.id)

        // Only advance activeServerId if the user has not already switched to another server
        // while the disconnect RPC was in flight.
        guard connectionGeneration == disconnectGeneration,
              activeServerId == server.id || activeServerId == nil else {
            persistProfiles()
            return
        }

        activeServerId = servers.first?.id
        persistProfiles()

        if let nextServerId = activeServerId {
            let nextGeneration = connectionGeneration
            await refreshBootstrap()
            if connectionGeneration == nextGeneration
                && activeServerId == nextServerId
                && connectionState == .connected
                && !isEventStreamActive
            {
                startEventStream()
            }
        } else {
            connectionState = .disconnected
        }
    }

    // MARK: - Bootstrap, Health, Task Detail, Foreground Resume & SSE Resync

    public func refreshBootstrap(force: Bool = false) async {
        guard let server = activeServer else {
            connectionState = .disconnected
            return
        }
        let expectedGeneration = connectionGeneration
        if !force,
           let inflight = inflightBootstrap,
           inflight.serverId == server.id,
           inflight.generation == expectedGeneration {
            await inflight.task.value
            return
        }

        inflightBootstrap?.task.cancel()
        let runToken = UUID()
        let task = Task { [weak self] in
            guard let self else { return }
            await self.performRefreshBootstrap(for: server, expectedGeneration: expectedGeneration)
        }
        inflightBootstrap = (token: runToken, serverId: server.id, generation: expectedGeneration, task: task)
        await task.value
        if inflightBootstrap?.token == runToken {
            inflightBootstrap = nil
        }
    }

    private func performRefreshBootstrap(for server: ServerProfile, expectedGeneration: UInt64) async {
        guard connectionGeneration == expectedGeneration && activeServerId == server.id else { return }
        isRefreshing = true
        if connectionState == .disconnected {
            connectionState = .connecting
        }
        defer {
            if connectionGeneration == expectedGeneration && activeServerId == server.id {
                isRefreshing = false
            }
        }

        let previousResolvedURL = resolvedEndpointByServerId[server.id]
        let client = clientFactory(server, tokenStore)
        do {
            let latest: BootstrapSnapshot
            let resolvedURL: URL
            if server.endpoints.count <= 1 {
                latest = try await client.fetchBootstrap()
                resolvedURL = server.baseURL
            } else {
                let resolved = try await client.resolveReachableEndpoint(
                    for: server,
                    networkInterface: currentNetworkInterface
                )
                latest = resolved.snapshot
                resolvedURL = resolved.endpoint.url
            }
            guard connectionGeneration == expectedGeneration && activeServerId == server.id else { return }
            resolvedEndpointByServerId[server.id] = resolvedURL
            if let resolvedEp = server.endpoint(for: resolvedURL) {
                connectionManager.hysteresisTracker.recordActiveEndpoint(resolvedEp)
            }
            snapshot = latest
            if managers.isEmpty && !latest.managers.isEmpty {
                managers = latest.managers.map { item in
                    ManagerInfo(
                        id: item.id,
                        name: item.name,
                        enabled: item.state != "disabled",
                        routingMode: item.id == "manager" ? "global" : "explicit_only",
                        archived: item.state == "archived"
                    )
                }
            }
            if !latest.eventSeq.isEmpty {
                lastEventId = latest.eventSeq
            }
            if let serverScope = latest.deviceScope,
               let index = servers.firstIndex(where: { $0.id == server.id }),
               servers[index].scope != serverScope {
                servers[index].scope = serverScope
                persistProfiles()
            }
            connectionState = .connected
            lastErrorMessage = nil
            updateDirectPromotionTimer()
            if !isEventStreamActive || (previousResolvedURL != nil && previousResolvedURL != resolvedURL) {
                startEventStream()
            }
        } catch let error as LooperAPIError {
            guard connectionGeneration == expectedGeneration && activeServerId == server.id else { return }
            handleAPIError(error)
        } catch {
            guard connectionGeneration == expectedGeneration && activeServerId == server.id else { return }
            let message = error.localizedDescription
            connectionState = .error(message)
            lastErrorMessage = message
        }
    }

    public func fetchTaskDetail(taskId: String) async throws -> TaskSummary {
        guard let server = activeServer else {
            throw LooperAPIError.missingToken
        }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            let detail = try await client.fetchTaskDetail(taskId: taskId)
            return detail
        } catch let error as LooperAPIError {
            if activeServerId == server.id {
                handleAPIError(error)
            }
            throw error
        }
    }

    public func refreshHealth() async {
        guard let server = activeServer else { return }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            let health = try await client.fetchHealth()
            guard activeServerId == server.id else { return }
            serverHealth = health
        } catch let error as LooperAPIError {
            if activeServerId == server.id && error.isFatalAuthError {
                handleAPIError(error)
            }
        } catch {
            // Non-fatal health probe failure; preserve existing connection state.
        }
    }

    /// Starts observing network interface transitions (e.g. Cellular 5G -> Wi-Fi) via `NWPathMonitor`.
    /// When the interface changes, automatically re-probes with direct-first routing and seamlessly
    /// reconnects SSE while preserving `deviceId`, Keychain token, and `lastEventId`.
    public func startNetworkMonitoring() {
        guard networkMonitorTask == nil else { return }
        let monitor = networkMonitor
        networkMonitorTask = Task { [weak self] in
            var hasSeenFirst = false
            for await newInterface in monitor.pathUpdates() {
                if Task.isCancelled { break }
                guard let self else { break }
                let previous = self.currentNetworkInterface
                self.currentNetworkInterface = newInterface
                if !hasSeenFirst {
                    hasSeenFirst = true
                    if newInterface == previous {
                        continue
                    }
                } else if newInterface == previous {
                    continue
                }
                guard newInterface != .offline, self.activeServer != nil else {
                    continue
                }
                if !previous.supportsDirectLAN && newInterface.supportsDirectLAN {
                    self.connectionManager.hysteresisTracker.resetToDirect()
                }
                await self.reprobeAfterNetworkChange()
            }
        }
    }

    public func stopNetworkMonitoring() {
        networkMonitorTask?.cancel()
        networkMonitorTask = nil
        stopDirectPromotionTimer()
    }

    // MARK: - Periodic Direct-Promotion Probe Timer (Hysteresis)

    /// Starts the periodic direct-promotion probe timer (default every 20s) whenever the active
    /// server is connected via a `.relay` endpoint and has at least one direct candidate endpoint.
    public func updateDirectPromotionTimer() {
        guard connectionState == .connected,
              let server = activeServer,
              activeEndpoint?.kind == .relay,
              server.endpoints.contains(where: { $0.kind != .relay }) else {
            stopDirectPromotionTimer()
            return
        }
        guard directPromotionTask == nil else { return }
        let serverId = server.id
        let intervalNs = directPromotionProbeIntervalNanoseconds
        directPromotionTask = Task { [weak self] in
            while !Task.isCancelled {
                do {
                    try await Task.sleep(nanoseconds: intervalNs)
                } catch {
                    break
                }
                guard let self, !Task.isCancelled, self.activeServerId == serverId else { break }
                let decision = await self.probeDirectForPromotionNow()
                if decision == .promoteToDirect || decision == .alreadyDirect {
                    break
                }
            }
            if let self, self.activeServerId == serverId {
                self.directPromotionTask = nil
            }
        }
    }

    public func stopDirectPromotionTimer() {
        directPromotionTask?.cancel()
        directPromotionTask = nil
    }

    /// Runs a single background direct-endpoint promotion probe through `connectionManager.probeDirectForPromotion`.
    @discardableResult
    public func probeDirectForPromotionNow() async -> DirectPromotionDecision {
        guard let server = activeServer,
              connectionState == .connected else {
            return .alreadyDirect
        }
        guard let token = try? tokenStore.load(forKey: server.tokenKey), !token.isEmpty else {
            return .probeRejectedReset
        }
        let client = clientFactory(server, tokenStore)
        let network = currentNetworkInterface
        directPromotionProbeCount += 1
        let outcome = await connectionManager.probeDirectForPromotion(
            for: server,
            network: network
        ) { endpoint, timeout in
            try await client.fetchBootstrap(
                at: endpoint.url,
                bearerToken: token,
                pinnedCertSHA256: endpoint.pinnedCertSHA256,
                timeout: timeout
            )
        }
        guard activeServerId == server.id else { return outcome.decision }
        lastPromotionDecision = outcome.decision
        if outcome.decision == .promoteToDirect, let promotedEndpoint = outcome.endpoint {
            resolvedEndpointByServerId[server.id] = promotedEndpoint.url
            if let promotedSnapshot = outcome.snapshot {
                snapshot = promotedSnapshot
                if !promotedSnapshot.eventSeq.isEmpty {
                    lastEventId = promotedSnapshot.eventSeq
                }
            }
            stopDirectPromotionTimer()
            if isEventStreamActive {
                startEventStream()
            }
        }
        return outcome.decision
    }

    private func reprobeAfterNetworkChange() async {
        guard let server = activeServer else { return }
        let previousEndpoint = resolvedEndpointByServerId[server.id] ?? server.baseURL
        let wasConnected = connectionState == .connected
        await refreshBootstrap()
        guard activeServerId == server.id, connectionState == .connected else { return }
        let currentEndpoint = resolvedEndpointByServerId[server.id] ?? server.baseURL
        // Seamlessly restart SSE on the newly selected endpoint while keeping `lastEventId`.
        if currentEndpoint != previousEndpoint || !wasConnected || !isEventStreamActive {
            startEventStream()
        }
    }

    /// Invoked whenever `scenePhase` becomes `.active` so iOS foreground resumes
    /// immediately recover missed events and latest Manager chat history after iOS background suspension.
    public func handleForegroundResume() async {
        guard activeServer != nil else { return }
        await refreshBootstrap()
        await flushPendingPushTokenIfNeeded()
        if connectionState == .connected && !isSendingMessage {
            await loadChatHistoryIfNeeded(force: true)
        }
    }

    /// Starts watching server-level SSE events, debouncing `activity` refreshes and automatically
    /// restarting the stream with the updated `lastEventId` after `event: resync_required`.
    public func startEventStream() {
        stopEventStream()
        guard let initialServer = activeServer else { return }
        let serverId = initialServer.id
        let connGen = connectionGeneration
        eventStreamGeneration &+= 1
        let gen = eventStreamGeneration
        isEventStreamActive = true

        eventStreamTask = Task { [weak self] in
            guard let self else { return }
            defer {
                if self.eventStreamGeneration == gen {
                    self.isEventStreamActive = false
                    self.eventStreamTask = nil
                }
            }
            var consecutiveStaleResyncs = 0

            while !Task.isCancelled && self.connectionGeneration == connGen && self.activeServerId == serverId {
                guard let currentServer = self.servers.first(where: { $0.id == serverId }) else {
                    break
                }
                let client = self.clientFactory(self.effectiveProfile(for: currentServer), self.tokenStore)
                let cursorBeforeStream = self.lastEventId
                var didReceiveResync = false
                var didReceiveEvent = false

                do {
                    for try await output in client.streamServerEvents(lastEventId: cursorBeforeStream) {
                        if Task.isCancelled || self.connectionGeneration != connGen || self.activeServerId != serverId { break }
                        switch output {
                        case .resyncRequired:
                            didReceiveResync = true
                            self.sseResyncRevision &+= 1
                            self.cancelCoalescedRefreshTimers()
                            await self.refreshBootstrap()
                            guard self.connectionGeneration == connGen && self.activeServerId == serverId else { break }
                            if self.fleetPulseSupported {
                                await self.refreshFleetPulse()
                            }
                            if self.workItemsSupported {
                                await self.refreshWorkItems()
                            }
                            if self.automationsSupported {
                                await self.refreshAutomations()
                            }
                            if self.contractGatesSupported {
                                await self.refreshContractGateDecisions()
                            }
                            if self.botMailSupported {
                                await self.refreshBotMailThreads()
                            }
                            if self.botRoomsSupported {
                                await self.refreshBotGroupRooms()
                            }
                            await self.refreshTaskBoard()
                        case .event(let event):
                            didReceiveEvent = true
                            consecutiveStaleResyncs = 0
                            if let eventId = event.id, !eventId.isEmpty {
                                self.lastEventId = eventId
                            }
                            self.handleRealtimeServerEvent(event, for: serverId)
                        case .reconnecting(_, _, let trackedId):
                            if let trackedId, !trackedId.isEmpty {
                                self.lastEventId = trackedId
                            }
                        }
                        if didReceiveResync {
                            break
                        }
                    }
                } catch let error as LooperAPIError where error.isTunnelOffline {
                    if self.connectionGeneration == connGen && self.activeServerId == serverId {
                        if currentServer.endpoints.count > 1 {
                            await self.refreshBootstrap()
                            if !Task.isCancelled,
                               self.connectionGeneration == connGen,
                               self.activeServerId == serverId,
                               self.connectionState == .connected {
                                continue
                            }
                        } else {
                            self.handleAPIError(error)
                        }
                    }
                    break
                } catch let error as LooperAPIError {
                    if self.connectionGeneration == connGen && self.activeServerId == serverId {
                        self.handleAPIError(error)
                    }
                    break
                } catch {
                    // Background event stream terminated; next foreground resume refreshes state.
                    break
                }

                guard didReceiveResync,
                      !Task.isCancelled,
                      self.connectionGeneration == connGen,
                      self.activeServerId == serverId,
                      self.connectionState == .connected else {
                    break
                }

                // If resync did not advance `lastEventId` and no events arrived, throttle retries
                // to avoid tight-looping against a server repeatedly signaling resync_required.
                if !didReceiveEvent && self.lastEventId == cursorBeforeStream {
                    consecutiveStaleResyncs += 1
                    let delayNs = min(UInt64(consecutiveStaleResyncs) * 500_000_000, 5_000_000_000)
                    do {
                        try await Task.sleep(nanoseconds: delayNs)
                    } catch {
                        break
                    }
                } else {
                    consecutiveStaleResyncs = 0
                }
            }
        }
    }

    public func stopEventStream() {
        eventStreamGeneration &+= 1
        isEventStreamActive = false
        eventStreamTask?.cancel()
        eventStreamTask = nil
        cancelCoalescedRefreshTimers()
    }

    private func cancelCoalescedRefreshTimers() {
        for state in coalescedRefreshStates.values {
            state.task?.cancel()
        }
        coalescedRefreshStates.removeAll()
    }

    private func scheduleCoalescedRefresh(
        topic: CoalescedRefreshTopic,
        for serverId: UUID,
        action: @escaping @MainActor () async -> Void
    ) {
        let connGen = connectionGeneration
        var state = coalescedRefreshStates[topic] ?? CoalescedRefreshState()
        if state.isRunning {
            state.needsTrailingRefresh = true
            coalescedRefreshStates[topic] = state
            return
        }

        let nowNs = DispatchTime.now().uptimeNanoseconds
        let windowStart = state.windowStartUptimeNs ?? nowNs
        state.windowStartUptimeNs = windowStart
        let elapsed = nowNs >= windowStart ? (nowNs - windowStart) : 0
        let remainingMaxWait = activityDebounceMaxWaitNanoseconds > elapsed
            ? (activityDebounceMaxWaitNanoseconds - elapsed)
            : 0
        let effectiveDelay = min(activityDebounceNanoseconds, remainingMaxWait)

        state.task?.cancel()
        state.task = Task { [weak self] in
            if effectiveDelay > 0 {
                do {
                    try await Task.sleep(nanoseconds: effectiveDelay)
                } catch {
                    return
                }
            }
            guard let self,
                  !Task.isCancelled,
                  self.connectionGeneration == connGen,
                  self.activeServerId == serverId else {
                return
            }

            var runningState = self.coalescedRefreshStates[topic] ?? CoalescedRefreshState()
            runningState.task = nil
            runningState.windowStartUptimeNs = nil
            runningState.isRunning = true
            runningState.needsTrailingRefresh = false
            self.coalescedRefreshStates[topic] = runningState

            await action()

            guard var finishedState = self.coalescedRefreshStates[topic] else { return }
            finishedState.isRunning = false
            let shouldRunTrailing = finishedState.needsTrailingRefresh
                && !Task.isCancelled
                && self.connectionGeneration == connGen
                && self.activeServerId == serverId
            finishedState.needsTrailingRefresh = false
            self.coalescedRefreshStates[topic] = finishedState

            if shouldRunTrailing {
                self.scheduleCoalescedRefresh(topic: topic, for: serverId, action: action)
            }
        }
        coalescedRefreshStates[topic] = state
    }

    private func scheduleTaskBoardRefresh(for serverId: UUID) {
        scheduleCoalescedRefresh(topic: .taskBoard, for: serverId) { [weak self] in
            await self?.refreshTaskBoard()
        }
    }

    private func scheduleWorkItemsRefresh(for serverId: UUID) {
        guard workItemsSupported else { return }
        scheduleCoalescedRefresh(topic: .workItems, for: serverId) { [weak self] in
            await self?.refreshWorkItems()
        }
    }

    private func scheduleAutomationsRefresh(for serverId: UUID) {
        guard automationsSupported else { return }
        scheduleCoalescedRefresh(topic: .automations, for: serverId) { [weak self] in
            await self?.refreshAutomations()
        }
    }

    private func scheduleBotMailRefresh(for serverId: UUID) {
        guard botMailSupported else { return }
        scheduleCoalescedRefresh(topic: .botMail, for: serverId) { [weak self] in
            await self?.refreshBotMailThreads()
        }
    }

    private func scheduleBotRoomsRefresh(for serverId: UUID) {
        guard botRoomsSupported else { return }
        scheduleCoalescedRefresh(topic: .botRooms, for: serverId) { [weak self] in
            await self?.refreshBotGroupRooms()
        }
    }

    private func scheduleContractGatesRefresh(for serverId: UUID) {
        guard contractGatesSupported else { return }
        scheduleCoalescedRefresh(topic: .contractGates, for: serverId) { [weak self] in
            await self?.refreshContractGateDecisions()
        }
    }

    private func scheduleFleetPulseRefresh(for serverId: UUID) {
        guard fleetPulseSupported else { return }
        scheduleCoalescedRefresh(topic: .fleetPulse, for: serverId) { [weak self] in
            await self?.refreshFleetPulse()
        }
    }

    private func scheduleActivityRefresh(for serverId: UUID) {
        scheduleCoalescedRefresh(topic: .activity, for: serverId) { [weak self] in
            await self?.refreshBootstrap()
        }
    }

    /// Decodes and dispatches one SSE event frame from `/api/mobile/events` into observable store state.
    public func handleRealtimeServerEvent(_ sseEvent: SSEEvent, for serverId: UUID? = nil) {
        let resolvedServerId = serverId ?? activeServerId
        let parsed = ServerRealtimeEvent.decode(from: sseEvent)
        switch parsed {
        case .connected(let eventId):
            if let eventId, !eventId.isEmpty {
                lastEventId = eventId
            }
        case .liveWorkerDelta(let delta):
            applyLiveWorkerDelta(delta)
        case .liveWorkerState(let stateEvent):
            applyLiveWorkerState(stateEvent, for: resolvedServerId)
        case .roomMessage(let roomEvent):
            applyRoomMessage(roomEvent)
        case .taskChanged:
            taskChangedRevision &+= 1
            if let resolvedServerId {
                scheduleActivityRefresh(for: resolvedServerId)
                scheduleFleetPulseRefresh(for: resolvedServerId)
                scheduleTaskBoardRefresh(for: resolvedServerId)
            }
        case .sessionChanged:
            if let resolvedServerId {
                scheduleFleetPulseRefresh(for: resolvedServerId)
            }
        case .gateChanged, .attentionChanged, .systemChanged, .scheduleChanged, .activity:
            if let resolvedServerId {
                scheduleActivityRefresh(for: resolvedServerId)
                scheduleFleetPulseRefresh(for: resolvedServerId)
            }
        case .desktopApprovalChanged:
            if let resolvedServerId {
                scheduleActivityRefresh(for: resolvedServerId)
                Task { [weak self] in
                    guard let self, self.activeServerId == resolvedServerId else { return }
                    await self.refreshInboxExtras()
                }
            }
        case .workItemUpdated, .workItemNeedsYou:
            if let resolvedServerId {
                workItemsSupported = true
                scheduleWorkItemsRefresh(for: resolvedServerId)
                scheduleActivityRefresh(for: resolvedServerId)
                scheduleTaskBoardRefresh(for: resolvedServerId)
            }
        case .automationRunUpdated:
            if let resolvedServerId {
                automationsSupported = true
                scheduleAutomationsRefresh(for: resolvedServerId)
            }
        case .contractGateBlocked:
            if let resolvedServerId {
                contractGatesSupported = true
                scheduleContractGatesRefresh(for: resolvedServerId)
                if workItemsSupported {
                    scheduleWorkItemsRefresh(for: resolvedServerId)
                }
            }
        case .botMailUpdated:
            if let resolvedServerId {
                botMailSupported = true
                scheduleBotMailRefresh(for: resolvedServerId)
                if workItemsSupported {
                    scheduleWorkItemsRefresh(for: resolvedServerId)
                }
            }
        case .botRoomMessage:
            if let resolvedServerId {
                botRoomsSupported = true
                scheduleBotRoomsRefresh(for: resolvedServerId)
            }
        case .taskBoardUpdated:
            if let resolvedServerId {
                taskBoardSupported = true
                taskBoardUsingFallback = false
                scheduleTaskBoardRefresh(for: resolvedServerId)
            }
        case .unknown:
            break
        }
    }

    /// Applies an incremental `live_worker.delta` directly to the per-dispatch observable buffer (zero HTTP refetch).
    public func applyLiveWorkerDelta(_ delta: LiveWorkerDeltaEvent) {
        let key = delta.dispatchId.isEmpty ? delta.seatKey : delta.dispatchId
        guard !key.isEmpty else { return }
        var buffer = liveWorkerBuffers[key] ?? LiveWorkerStreamBuffer(
            taskId: delta.taskId,
            dispatchId: key,
            seatKey: delta.seatKey.isEmpty ? key : delta.seatKey
        )
        buffer.apply(delta)
        liveWorkerBuffers[key] = buffer
        patchFleetPulseWorkerInPlace(with: delta)
    }

    /// Patches the live `fleetPulse` snapshot in place when a `live_worker.delta` arrives (zero HTTP refetch).
    private func patchFleetPulseWorkerInPlace(with delta: LiveWorkerDeltaEvent) {
        guard let current = fleetPulse else { return }
        let dispatchKey = delta.dispatchId.isEmpty ? delta.seatKey : delta.dispatchId
        guard let idx = current.activeWorkers.firstIndex(where: {
            $0.dispatchId == dispatchKey || (!delta.seatKey.isEmpty && $0.seatKey == delta.seatKey)
        }) else {
            return
        }

        var workers = current.activeWorkers
        let existing = workers[idx]
        let loweredKind = delta.kind.lowercased()
        let nextState: String
        let nextActivity: String?
        let nextActivityKind: String?

        switch loweredKind {
        case "tool_start":
            nextState = "working"
            nextActivityKind = "tool"
            let label = delta.meta["label"]?.stringValue
                ?? delta.meta["name"]?.stringValue
                ?? (delta.text.isEmpty ? nil : delta.text)
            nextActivity = label ?? existing.currentActivity
        case "tool_end":
            nextState = existing.state == "idle" ? "working" : existing.state
            nextActivityKind = "tool"
            let name = delta.meta["name"]?.stringValue ?? (delta.text.isEmpty ? nil : delta.text)
            nextActivity = name ?? existing.currentActivity
        case "thinking":
            nextState = "working"
            nextActivityKind = "thinking"
            let snippet = delta.text.trimmingCharacters(in: .whitespacesAndNewlines)
            nextActivity = snippet.isEmpty ? existing.currentActivity : String(snippet.prefix(120))
        case "assistant":
            nextState = "working"
            nextActivityKind = "assistant"
            let snippet = delta.text.trimmingCharacters(in: .whitespacesAndNewlines)
            nextActivity = snippet.isEmpty ? existing.currentActivity : String(snippet.prefix(120))
        case "room":
            nextState = existing.state
            nextActivityKind = "room"
            let snippet = delta.text.trimmingCharacters(in: .whitespacesAndNewlines)
            nextActivity = snippet.isEmpty ? existing.currentActivity : String(snippet.prefix(120))
        case "done":
            nextState = "idle"
            nextActivityKind = "idle"
            nextActivity = nil
        case "error":
            nextState = "failed"
            nextActivityKind = "idle"
            nextActivity = delta.text.isEmpty ? existing.currentActivity : String(delta.text.prefix(120))
        default:
            return
        }

        workers[idx] = existing.updating(
            state: nextState,
            currentActivity: .some(nextActivity),
            currentActivityKind: .some(nextActivityKind),
            currentActivityStartedAt: delta.ts.isEmpty ? nil : .some(delta.ts),
            updatedAt: delta.ts.isEmpty ? existing.updatedAt : delta.ts
        )

        let activeCount = workers.filter(\.isActive).count
        fleetPulse = FleetPulseSnapshot(
            serverTime: delta.ts.isEmpty ? current.serverTime : delta.ts,
            summary: FleetPulseSummary(
                workingSessions: current.summary.workingSessions,
                activeWorkers: activeCount,
                needsYouSessions: current.summary.needsYouSessions,
                waitingGates: current.summary.waitingGates
            ),
            activeSessions: current.activeSessions,
            activeWorkers: workers
        )
    }

    /// Applies a `live_worker.state` event in place to cached live worker state, scheduling a single
    /// debounced task live-worker refresh only if an unseen seat has no embedded `worker` snapshot.
    public func applyLiveWorkerState(_ stateEvent: LiveWorkerStateEvent, for serverId: UUID? = nil) {
        let dispatchKey = stateEvent.dispatchId.isEmpty ? stateEvent.seatKey : stateEvent.dispatchId
        if !dispatchKey.isEmpty {
            liveWorkerStatesByDispatchId[dispatchKey] = stateEvent
        }
        patchFleetPulseWorkerStateInPlace(stateEvent, for: serverId ?? activeServerId)

        let taskId = stateEvent.taskId
        guard !taskId.isEmpty else { return }

        if let existing = liveWorkersByTaskId[taskId] {
            var updatedWorkers = existing.workers
            var matched = false
            if let embeddedWorker = stateEvent.worker {
                if let idx = updatedWorkers.firstIndex(where: {
                    $0.dispatchId == embeddedWorker.dispatchId || $0.seatKey == embeddedWorker.seatKey
                }) {
                    updatedWorkers[idx] = embeddedWorker
                } else {
                    updatedWorkers.append(embeddedWorker)
                }
                matched = true
            } else if let idx = updatedWorkers.firstIndex(where: {
                (!stateEvent.dispatchId.isEmpty && $0.dispatchId == stateEvent.dispatchId)
                    || (!stateEvent.seatKey.isEmpty && $0.seatKey == stateEvent.seatKey)
            }) {
                let current = updatedWorkers[idx]
                updatedWorkers[idx] = Self.patchingLiveWorkerSummary(current, with: stateEvent)
                matched = true
            }

            liveWorkersByTaskId[taskId] = LiveWorkersListResponse(
                taskId: existing.taskId,
                coordinatorMode: existing.coordinatorMode,
                coordinatorSessionKey: existing.coordinatorSessionKey,
                reviewEnabled: stateEvent.reviewEnabled ?? existing.reviewEnabled,
                globalReviewEnabled: existing.globalReviewEnabled,
                taskReviewOverride: existing.taskReviewOverride,
                workers: updatedWorkers,
                consensus: existing.consensus
            )

            if !matched, let resolvedServerId = serverId ?? activeServerId {
                scheduleLiveWorkersRefresh(taskId: taskId, serverId: resolvedServerId)
            }
        } else if let embeddedWorker = stateEvent.worker {
            liveWorkersByTaskId[taskId] = LiveWorkersListResponse(
                taskId: taskId,
                reviewEnabled: stateEvent.reviewEnabled ?? false,
                workers: [embeddedWorker]
            )
        }
    }

    private func patchFleetPulseWorkerStateInPlace(
        _ stateEvent: LiveWorkerStateEvent,
        for serverId: UUID?
    ) {
        guard let current = fleetPulse else { return }
        let dispatchKey = stateEvent.dispatchId.isEmpty ? stateEvent.seatKey : stateEvent.dispatchId
        let loweredState = stateEvent.state.lowercased()
        let isTerminal = loweredState == "released" || loweredState == "failed"

        if let idx = current.activeWorkers.firstIndex(where: {
            (!dispatchKey.isEmpty && $0.dispatchId == dispatchKey)
                || (!stateEvent.seatKey.isEmpty && $0.seatKey == stateEvent.seatKey)
        }) {
            var workers = current.activeWorkers
            if isTerminal {
                workers.remove(at: idx)
            } else {
                workers[idx] = workers[idx].updating(
                    state: stateEvent.state,
                    currentActivity: loweredState == "idle" ? .some(nil) : nil,
                    currentActivityKind: loweredState == "idle" ? .some("idle") : nil,
                    updatedAt: stateEvent.ts.isEmpty ? workers[idx].updatedAt : stateEvent.ts
                )
            }
            fleetPulse = FleetPulseSnapshot(
                serverTime: stateEvent.ts.isEmpty ? current.serverTime : stateEvent.ts,
                summary: FleetPulseSummary(
                    workingSessions: current.summary.workingSessions,
                    activeWorkers: workers.filter(\.isActive).count,
                    needsYouSessions: current.summary.needsYouSessions,
                    waitingGates: current.summary.waitingGates
                ),
                activeSessions: current.activeSessions,
                activeWorkers: workers
            )
            if isTerminal, let serverId {
                scheduleFleetPulseRefresh(for: serverId)
            }
        } else if !isTerminal, let serverId {
            // An unseen active worker appeared: coalesce a single debounced Fleet Pulse refresh.
            scheduleFleetPulseRefresh(for: serverId)
        }
    }

    /// Appends a live `room.message` event into the task's observable room message buffer (deduplicated).
    public func applyRoomMessage(_ roomEvent: RoomMessageEvent) {
        guard !roomEvent.taskId.isEmpty else { return }
        var list = liveRoomMessagesByTaskId[roomEvent.taskId] ?? []
        let fallbackId = (list.map(\.id).max() ?? 100_000) + 1
        let message = roomEvent.toLiveWorkerRoomMessage(fallbackId: fallbackId)
        if let numericId = roomEvent.numericMessageId,
           list.contains(where: { $0.id == numericId }) {
            return
        }
        if roomEvent.numericMessageId == nil,
           list.contains(where: { $0.senderSeat == message.senderSeat && $0.body == message.body && $0.createdAt == message.createdAt }) {
            return
        }
        list.append(message)
        if list.count > 200 {
            list.removeFirst(list.count - 200)
        }
        liveRoomMessagesByTaskId[roomEvent.taskId] = list
    }

    /// Updates cached `liveWorkersByTaskId` entry from a direct fetch or review mutation.
    public func cacheLiveWorkersResponse(_ response: LiveWorkersListResponse) {
        guard !response.taskId.isEmpty else { return }
        liveWorkersByTaskId[response.taskId] = response
    }

    /// Clears the synthetic incremental SSE buffer for `dispatchId` after a fresh `live_workers/read` snapshot.
    public func clearLiveWorkerBuffer(for dispatchId: String) {
        liveWorkerBuffers.removeValue(forKey: dispatchId)
    }

    private func scheduleLiveWorkersRefresh(taskId: String, serverId: UUID) {
        liveWorkersRefreshTasks[taskId]?.cancel()
        let debounceNs = activityDebounceNanoseconds
        liveWorkersRefreshTasks[taskId] = Task { [weak self] in
            if debounceNs > 0 {
                do {
                    try await Task.sleep(nanoseconds: debounceNs)
                } catch {
                    return
                }
            }
            guard let self, !Task.isCancelled, self.activeServerId == serverId else { return }
            self.liveWorkersRefreshTasks.removeValue(forKey: taskId)
            _ = try? await self.listLiveWorkers(taskId: taskId)
        }
    }

    private static func patchingLiveWorkerSummary(
        _ base: LiveWorkerSummary,
        with event: LiveWorkerStateEvent
    ) -> LiveWorkerSummary {
        LiveWorkerSummary(
            dispatchId: base.dispatchId,
            taskId: base.taskId,
            managerId: base.managerId,
            seatKey: event.seatKey.isEmpty ? base.seatKey : event.seatKey,
            roleKind: base.roleKind,
            roleKey: base.roleKey,
            roleCharter: base.roleCharter,
            title: base.title,
            state: event.state.isEmpty ? base.state : event.state,
            transportMode: base.transportMode,
            worktreeMode: base.worktreeMode,
            workDir: base.workDir,
            ownedPaths: base.ownedPaths,
            turnCount: base.turnCount,
            cachedInputTokens: base.cachedInputTokens,
            totalInputTokens: base.totalInputTokens,
            cacheHitRatio: base.cacheHitRatio,
            reviewMode: base.reviewMode,
            reviewVerdict: event.hasReviewVerdictField ? event.reviewVerdict : base.reviewVerdict,
            lastReviewedSha: base.lastReviewedSha,
            fastFixRounds: base.fastFixRounds,
            lastOutcome: base.lastOutcome,
            lastSummary: base.lastSummary,
            filesModified: base.filesModified,
            keepOpen: base.keepOpen,
            idleExpiresAt: base.idleExpiresAt,
            createdAt: base.createdAt,
            updatedAt: event.ts.isEmpty ? base.updatedAt : event.ts,
            endedAt: base.endedAt
        )
    }

    // MARK: - APNs Push & Cross-Instance Deep-Link Routing

    public func registerAPNsToken(_ hexToken: String, sandbox: Bool = false) async {
        let registration = PushTokenRegistration(
            pushProvider: sandbox ? .apnsSandbox : .apns,
            pushToken: hexToken
        )
        pendingPushRegistration = registration
        await flushPendingPushTokenIfNeeded()
    }

    /// Routes a tapped APNs notification into the matching paired Looper instance and target view.
    /// If `route.deviceId` matches another paired `ServerProfile`, switches `activeServerId` first.
    public func handlePushNotification(_ route: PushNotificationRoute) async {
        if let targetDeviceId = route.deviceId,
           let targetProfile = servers.first(where: { $0.deviceId == targetDeviceId }),
           targetProfile.id != activeServerId {
            await selectServer(targetProfile.id, refresh: true)
        } else if snapshot == nil, activeServer != nil {
            await refreshBootstrap()
        }

        // Clear stale highlights before applying the new route.
        highlightedGateId = nil
        highlightedWorkItemId = nil
        highlightedClientRequestId = nil
        highlightedDesktopApprovalId = nil
        highlightedTaskId = nil

        switch route.destination {
        case .gate(let id):
            selectedTab = .inbox
            highlightedGateId = id
        case .workItem(let id):
            selectedTab = .inbox
            highlightedWorkItemId = id
            await refreshWorkItems()
        case .clientRequest(let id):
            selectedTab = .inbox
            highlightedClientRequestId = id
        case .desktopApproval(let id):
            selectedTab = .inbox
            highlightedDesktopApprovalId = id
            await refreshInboxExtras()
        case .costHold(let taskId):
            selectedTab = .inbox
            highlightedTaskId = taskId
            await refreshInboxExtras()
        case .task(let id):
            selectedTab = .workbench
            highlightedTaskId = id
        case .dismiss(let entityId):
            applySilentDismissal(entityId: entityId)
        case .managerChat:
            selectedTab = .managerChat
        }
    }

    public func applySilentDismissal(entityId: String) {
        if let current = snapshot {
            let remainingGates = current.pendingGates.filter {
                $0.id != entityId && $0.stepId != entityId && "\($0.taskId):\($0.step)" != entityId
            }
            let remainingClientReqs = current.pendingClientRequests.filter { $0.requestId != entityId }
            snapshot = copySnapshot(
                current,
                pendingGates: remainingGates,
                pendingClientRequests: remainingClientReqs
            )
        }
        pendingDesktopApprovals.removeAll { $0.id == entityId }
        pendingCostHolds.removeAll { String($0.holdId) == entityId || $0.scopeRef == entityId }
        workItems.removeAll { $0.itemId == entityId }
        if highlightedGateId == entityId { highlightedGateId = nil }
        if highlightedWorkItemId == entityId { highlightedWorkItemId = nil }
        if highlightedClientRequestId == entityId { highlightedClientRequestId = nil }
        if highlightedDesktopApprovalId == entityId { highlightedDesktopApprovalId = nil }
    }

    // MARK: - Unified Manager Chat

    public func loadChatHistoryIfNeeded(limit: Int = 50, force: Bool = false) async {
        guard let server = activeServer else { return }
        let sessionId = chatSessionId
        let historyKey = "\(server.id.uuidString):\(sessionId)"
        if !force && (loadedHistorySessionKey == historyKey || !messages.isEmpty) {
            return
        }

        isLoadingHistory = true
        defer {
            if activeServerId == server.id {
                isLoadingHistory = false
            }
        }

        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            let response = try await client.fetchChatHistory(
                sessionId: sessionId,
                managerId: selectedManagerId == "manager" ? nil : selectedManagerId,
                limit: limit
            )
            guard activeServerId == server.id, chatSessionId == sessionId else { return }
            loadedHistorySessionKey = historyKey
            if force || messages.isEmpty {
                let fractionalFormatter = ISO8601DateFormatter()
                fractionalFormatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
                let standardFormatter = ISO8601DateFormatter()
                let fetched = response.messages.map { item in
                    let role = ChatRole(rawValue: item.role) ?? .assistant
                    let date = fractionalFormatter.date(from: item.createdAt)
                        ?? standardFormatter.date(from: item.createdAt)
                        ?? Date()
                    return ChatTurnItem(
                        id: item.messageId,
                        role: role,
                        content: item.content,
                        createdAt: date
                    )
                }
                if isSendingMessage {
                    let fetchedIds = Set(fetched.map(\.id))
                    let activeTail = messages.filter {
                        !fetchedIds.contains($0.id) && ($0.isStreaming || $0.id == activeTurnMessageId)
                    }
                    messages = fetched + activeTail
                } else {
                    messages = fetched
                }
            }
        } catch let error as LooperAPIError {
            guard activeServerId == server.id else { return }
            handleAPIError(error)
        } catch {
            guard activeServerId == server.id else { return }
            lastErrorMessage = error.localizedDescription
        }
    }

    public func startNewConversation() {
        sendMessageTask?.cancel()
        sendMessageTask = nil
        isSendingMessage = false
        activeTurnMessageId = nil
        messages.removeAll()
        chatSessionId = "mobile-\(UUID().uuidString.prefix(8).lowercased())"
        if let server = activeServer {
            loadedHistorySessionKey = "\(server.id.uuidString):\(chatSessionId)"
        } else {
            loadedHistorySessionKey = nil
        }
    }

    public func sendMessage(
        text: String,
        attachments: [ChatAttachmentUpload] = [],
        language: String? = nil
    ) async {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, let server = activeServer else { return }

        if !server.scope.allowsWrites {
            lastErrorMessage = LooperAPIError.deviceReadOnly("").localizedDescription
            return
        }

        let resolvedLanguage = language ?? effectiveLanguageCode
        sendMessageTask?.cancel()
        let task = Task { [weak self] in
            guard let self else { return }
            await self.performSendMessage(
                server: server,
                trimmed: trimmed,
                attachments: attachments,
                language: resolvedLanguage
            )
        }
        sendMessageTask = task
        await task.value
    }

    private func performSendMessage(
        server: ServerProfile,
        trimmed: String,
        attachments: [ChatAttachmentUpload],
        language: String
    ) async {
        guard activeServerId == server.id else { return }

        let sessionId = chatSessionId
        let userMessageId = "mob-\(UUID().uuidString.prefix(12).lowercased())"
        let userItem = ChatTurnItem(
            id: userMessageId,
            role: .user,
            content: trimmed,
            attachmentNames: attachments.map(\.filename)
        )
        let assistantId = "ast-\(UUID().uuidString.prefix(12).lowercased())"
        let assistantPlaceholder = ChatTurnItem(
            id: assistantId,
            role: .assistant,
            content: "",
            isStreaming: true,
            phaseLabel: "Thinking..."
        )

        messages.append(userItem)
        messages.append(assistantPlaceholder)
        isSendingMessage = true
        activeTurnMessageId = userMessageId
        lastErrorMessage = nil

        defer {
            if activeServerId == server.id {
                isSendingMessage = false
                canSteerActiveTurn = false
                activeTurnMessageId = nil
                if let idx = messages.firstIndex(where: { $0.id == assistantId }) {
                    messages[idx].isStreaming = false
                    messages[idx].phaseLabel = nil
                    messages[idx].activeTool = nil
                    messages[idx].canStop = false
                    for toolIdx in messages[idx].toolActivities.indices where messages[idx].toolActivities[toolIdx].isRunning {
                        messages[idx].toolActivities[toolIdx].isRunning = false
                    }
                }
            }
        }

        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            let sent = try await client.sendOperatorMessage(
                text: trimmed,
                sessionId: sessionId,
                managerId: selectedManagerId == "manager" ? nil : selectedManagerId,
                messageId: userMessageId,
                attachments: attachments,
                language: language,
                delivery: nil
            )
            guard !Task.isCancelled, activeServerId == server.id else { return }

            for try await event in client.streamManagerReply(correlationId: sent.correlationId) {
                if Task.isCancelled || activeServerId != server.id { break }
                guard let idx = messages.firstIndex(where: { $0.id == assistantId }) else { break }
                switch event {
                case .turnStarted(let canStop, let canSteer):
                    messages[idx].canStop = canStop
                    canSteerActiveTurn = canSteer
                case .phase(let label, _, let tool):
                    messages[idx].phaseLabel = label
                    if let tool {
                        messages[idx].activeTool = tool
                    }
                case .thinking(let deltaText):
                    if !deltaText.isEmpty {
                        messages[idx].thinkingText = LiveWorkerStreamBuffer.appendBoundedText(
                            messages[idx].thinkingText,
                            delta: deltaText
                        )
                    }
                case .toolStart(let toolUseId, let name, let label):
                    messages[idx].activeTool = label
                    if let existingToolIdx = messages[idx].toolActivities.firstIndex(where: { $0.id == toolUseId }) {
                        messages[idx].toolActivities[existingToolIdx].label = label
                        messages[idx].toolActivities[existingToolIdx].isRunning = true
                        messages[idx].toolActivities[existingToolIdx].isError = false
                    } else {
                        messages[idx].toolActivities.append(
                            ChatToolActivity(id: toolUseId, name: name, label: label, isRunning: true, isError: false)
                        )
                    }
                case .tool(let toolUseId, let name, let isError):
                    messages[idx].activeTool = name
                    let trimmedToolUseId = toolUseId?.trimmingCharacters(in: .whitespacesAndNewlines)
                    if let id = trimmedToolUseId, !id.isEmpty {
                        if let exactIdx = messages[idx].toolActivities.firstIndex(where: { $0.id == id }) {
                            messages[idx].toolActivities[exactIdx].isRunning = false
                            messages[idx].toolActivities[exactIdx].isError = isError
                        } else {
                            messages[idx].toolActivities.append(
                                ChatToolActivity(
                                    id: id,
                                    name: name,
                                    label: name,
                                    isRunning: false,
                                    isError: isError
                                )
                            )
                        }
                    } else if let runningIdx = messages[idx].toolActivities.lastIndex(where: { $0.isRunning && $0.name == name }) {
                        messages[idx].toolActivities[runningIdx].isRunning = false
                        messages[idx].toolActivities[runningIdx].isError = isError
                    } else {
                        messages[idx].toolActivities.append(
                            ChatToolActivity(
                                id: "tool-\(name)-\(messages[idx].toolActivities.count)",
                                name: name,
                                label: name,
                                isRunning: false,
                                isError: isError
                            )
                        )
                    }
                case .delta(let deltaText):
                    messages[idx].content += deltaText
                    messages[idx].phaseLabel = nil
                case .final(let finalText, _):
                    if !finalText.isEmpty {
                        messages[idx].content = finalText
                    }
                    messages[idx].isStreaming = false
                    messages[idx].phaseLabel = nil
                    messages[idx].activeTool = nil
                    messages[idx].canStop = false
                    for toolIdx in messages[idx].toolActivities.indices where messages[idx].toolActivities[toolIdx].isRunning {
                        messages[idx].toolActivities[toolIdx].isRunning = false
                    }
                case .incompleteStream:
                    messages[idx].isStreaming = false
                    messages[idx].phaseLabel = tx("连接中断，回复未确认完成", "Stream interrupted before completion")
                    messages[idx].activeTool = nil
                    messages[idx].canStop = false
                    lastErrorMessage = tx(
                        "回复流在完成前意外中断，请刷新历史或重试。",
                        "Reply stream ended unexpectedly before completion. Refresh history or retry."
                    )
                case .resyncRequired:
                    await refreshBootstrap()
                case .heartbeat:
                    break
                }
            }
            if let idx = messages.firstIndex(where: { $0.id == assistantId }),
               messages[idx].content.isEmpty,
               let phase = messages[idx].phaseLabel?.trimmingCharacters(in: .whitespacesAndNewlines),
               !phase.isEmpty,
               phase != "Thinking..." {
                messages[idx].content = phase
            }
        } catch is CancellationError {
            return
        } catch let error as LooperAPIError {
            guard activeServerId == server.id else { return }
            handleAPIError(error)
            if let idx = messages.firstIndex(where: { $0.id == assistantId }), messages[idx].content.isEmpty {
                messages[idx].content = "Error: \(error.localizedDescription)"
            }
        } catch {
            guard activeServerId == server.id else { return }
            lastErrorMessage = error.localizedDescription
            if let idx = messages.firstIndex(where: { $0.id == assistantId }), messages[idx].content.isEmpty {
                messages[idx].content = "Error: \(error.localizedDescription)"
            }
        }
    }

    public func stopCurrentTurn() async {
        guard let server = activeServer, let messageId = activeTurnMessageId else { return }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            try await client.stopManagerTurn(messageId: messageId)
        } catch let error as LooperAPIError {
            guard activeServerId == server.id else { return }
            handleAPIError(error)
        } catch {
            guard activeServerId == server.id else { return }
            lastErrorMessage = error.localizedDescription
        }
    }

    /// Sends a mid-turn `delivery = "steer"` message while the active Manager turn is streaming,
    /// without cancelling the ongoing SSE reply stream.
    public func steerCurrentTurn(text: String, language: String? = nil) async {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, let server = activeServer else { return }
        guard server.scope.allowsWrites else {
            lastErrorMessage = LooperAPIError.deviceReadOnly("").localizedDescription
            return
        }
        let resolvedLanguage = language ?? effectiveLanguageCode
        let steerMessageId = "steer-\(UUID().uuidString.prefix(10).lowercased())"
        messages.append(ChatTurnItem(id: steerMessageId, role: .user, content: "[Steer] \(trimmed)"))
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            _ = try await client.sendOperatorMessage(
                text: trimmed,
                sessionId: chatSessionId,
                managerId: selectedManagerId == "manager" ? nil : selectedManagerId,
                messageId: steerMessageId,
                attachments: [],
                language: resolvedLanguage,
                delivery: .steer
            )
            lastErrorMessage = nil
        } catch let error as LooperAPIError {
            guard activeServerId == server.id else { return }
            handleAPIError(error)
        } catch {
            guard activeServerId == server.id else { return }
            lastErrorMessage = error.localizedDescription
        }
    }

    // MARK: - M3 Manager & Session Switching / Forking

    public func loadManagersAndSessions() async {
        guard let server = activeServer else { return }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            let loadedManagers = try await client.listManagers()
            guard activeServerId == server.id else { return }
            managers = loadedManagers
        } catch let error as LooperAPIError where error.isFatalAuthError {
            if activeServerId == server.id { handleAPIError(error) }
            return
        } catch {
            // Keep existing list on transient error.
        }
        do {
            let sessions = try await client.listManagerSessions(
                managerId: selectedManagerId == "manager" ? nil : selectedManagerId
            )
            guard activeServerId == server.id else { return }
            managerSessions = sessions
        } catch let error as LooperAPIError where error.isFatalAuthError {
            if activeServerId == server.id { handleAPIError(error) }
        } catch {
            // Non-fatal session refresh error.
        }
        await refreshBotSessions(botId: selectedManagerId)
    }

    // MARK: - Live Fleet Pulse, Bot Sessions & Session Route Correction

    /// Fetches a real-time snapshot of active Bot sessions and live Workers via `POST /api/v1/fleet/pulse`.
    public func refreshFleetPulse(
        limit: Int? = 50,
        botId: String? = nil,
        projectId: String? = nil
    ) async {
        guard let server = activeServer else { return }
        let serverId = server.id
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            let snap = try await client.fetchFleetPulse(limit: limit, botId: botId, projectId: projectId)
            guard activeServerId == serverId else { return }
            fleetPulseSupported = true
            fleetPulse = snap
        } catch let apiError as LooperAPIError where Self.isUnsupportedEndpointError(apiError) {
            guard activeServerId == serverId else { return }
            fleetPulseSupported = false
            fleetPulse = nil
        } catch let apiError as LooperAPIError where apiError.isFatalAuthError {
            if case .forbidden = apiError {
                return
            }
            if activeServerId == serverId {
                handleAPIError(apiError)
            }
        } catch {
            // Non-fatal: keep last known snapshot visible.
        }
    }

    /// Fetches enriched Bot Session rows (`project_name`, `runtime_state`, `active_worker_count`)
    /// from `POST /api/v1/sessions/list`.
    public func refreshBotSessions(botId: String? = nil) async {
        guard let server = activeServer else { return }
        let serverId = server.id
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            let response = try await client.listBotSessions(
                botId: botId,
                projectId: nil,
                lifecycleState: "active",
                limit: 50
            )
            guard activeServerId == serverId else { return }
            botSessions = response.items
        } catch let apiError as LooperAPIError where Self.isUnsupportedEndpointError(apiError) {
            guard activeServerId == serverId else { return }
            botSessions = []
        } catch {
            // Non-fatal enrichment fetch.
        }
    }

    /// Lists routing events associated with a Bot Session via `POST /api/v1/session_routing/events_list`.
    @discardableResult
    public func loadSessionRouteEvents(
        botId: String,
        sessionKey: String,
        limit: Int = 10
    ) async -> [SessionRouteEvent] {
        guard let server = activeServer else { return [] }
        let serverId = server.id
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            let events = try await client.listSessionRouteEvents(
                botId: botId,
                sessionKey: sessionKey,
                state: nil,
                limit: limit
            )
            guard activeServerId == serverId else { return [] }
            activeSessionRouteEvents = events
            return events
        } catch let apiError as LooperAPIError where apiError.isFatalAuthError {
            if case .forbidden = apiError {
                return []
            }
            if activeServerId == serverId {
                handleAPIError(apiError)
            }
            return []
        } catch {
            return []
        }
    }

    /// Transfers a live Bot Session to another Bot via `POST /api/v1/session_routing/reassign_bot`.
    /// Enforces `read_only` device pairing guard before sending any network call.
    @discardableResult
    public func reassignSessionBot(
        fromBotId: String,
        sessionKey: String,
        toBotId: String,
        handoffSummary: String? = nil
    ) async -> SessionReassignBotResponse? {
        guard let server = activeServer else { return nil }
        guard server.scope.allowsWrites else {
            lastErrorMessage = LooperAPIError.deviceReadOnly("").localizedDescription
            return nil
        }
        let serverId = server.id
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            let response = try await client.reassignSessionBot(
                SessionReassignBotRequest(
                    fromBotId: fromBotId,
                    sessionKey: sessionKey,
                    toBotId: toBotId,
                    handoffSummary: handoffSummary
                )
            )
            guard activeServerId == serverId else { return nil }
            lastErrorMessage = nil
            if selectedManagerId == fromBotId && activeSessionKey == sessionKey {
                selectedManagerId = toBotId
                if !response.chatSessionId.isEmpty {
                    chatSessionId = response.chatSessionId
                }
                loadedHistorySessionKey = nil
            }
            await loadManagersAndSessions()
            await refreshFleetPulse()
            if selectedManagerId == toBotId {
                await loadChatHistoryIfNeeded(force: true)
            }
            return response
        } catch let error as LooperAPIError {
            if activeServerId == serverId {
                handleAPIError(error)
            }
            return nil
        } catch {
            if activeServerId == serverId {
                lastErrorMessage = error.localizedDescription
            }
            return nil
        }
    }

    /// Reroutes an existing routing event to a different Bot via `POST /api/v1/session_routing/reroute`.
    /// Enforces `read_only` device pairing guard before sending any network call.
    @discardableResult
    public func rerouteSessionEvent(
        eventId: String,
        toBotId: String,
        targetSessionKey: String? = nil,
        projectId: String? = nil,
        handoffSummary: String? = nil
    ) async -> SessionRerouteResponse? {
        guard let server = activeServer else { return nil }
        guard server.scope.allowsWrites else {
            lastErrorMessage = LooperAPIError.deviceReadOnly("").localizedDescription
            return nil
        }
        let serverId = server.id
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            let response = try await client.rerouteSessionEvent(
                SessionRerouteRequest(
                    eventId: eventId,
                    toBotId: toBotId,
                    targetSessionKey: targetSessionKey,
                    projectId: projectId,
                    handoffSummary: handoffSummary
                )
            )
            guard activeServerId == serverId else { return nil }
            lastErrorMessage = nil
            if let targetSession = response.targetSession {
                selectedManagerId = targetSession.botId
                chatSessionId = targetSession.effectiveChatSessionId
                loadedHistorySessionKey = nil
            } else {
                selectedManagerId = toBotId
            }
            await loadManagersAndSessions()
            await refreshFleetPulse()
            await loadChatHistoryIfNeeded(force: true)
            return response
        } catch let error as LooperAPIError {
            if activeServerId == serverId {
                handleAPIError(error)
            }
            return nil
        } catch {
            if activeServerId == serverId {
                lastErrorMessage = error.localizedDescription
            }
            return nil
        }
    }

    // MARK: - Per-Bot 4-Tier Operational Memory

    /// Lists 4-tier operational memory documents for a Bot (`POST /api/v1/bots/memories/list`).
    /// Returns `BotMemoryListResult(supported: false)` cleanly when talking to an older host.
    public func listBotMemories(
        botId: String,
        reconcileMirror: Bool? = nil
    ) async throws -> BotMemoryListResult {
        guard let server = activeServer else {
            throw LooperAPIError.missingToken
        }
        let serverId = server.id
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            return try await client.listBotMemories(botId: botId, reconcileMirror: reconcileMirror)
        } catch let apiError as LooperAPIError {
            if activeServerId == serverId && (apiError == .unauthorized || apiError == .missingToken) {
                handleAPIError(apiError)
            }
            throw apiError
        }
    }

    /// Reads one Bot operational memory document and revision history (`POST /api/v1/bots/memories/get`).
    public func getBotMemory(
        botId: String,
        docKey: String,
        historyLimit: Int? = 30,
        reconcileMirror: Bool? = nil
    ) async throws -> BotMemoryGetResult {
        guard let server = activeServer else {
            throw LooperAPIError.missingToken
        }
        let serverId = server.id
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            return try await client.getBotMemory(
                botId: botId,
                docKey: docKey,
                historyLimit: historyLimit,
                reconcileMirror: reconcileMirror
            )
        } catch let apiError as LooperAPIError {
            if activeServerId == serverId && (apiError == .unauthorized || apiError == .missingToken) {
                handleAPIError(apiError)
            }
            throw apiError
        }
    }

    /// Saves a Bot operational memory document with optimistic locking (`POST /api/v1/bots/memories/update`).
    /// Enforces `read_only` device pairing guard before sending any network call.
    public func updateBotMemory(_ request: BotMemoryUpdateRequest) async throws -> BotMemoryUpdateResult {
        guard let server = activeServer else {
            throw LooperAPIError.missingToken
        }
        guard server.scope.allowsWrites else {
            throw LooperAPIError.deviceReadOnly("")
        }
        let serverId = server.id
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            return try await client.updateBotMemory(request)
        } catch let apiError as LooperAPIError {
            if activeServerId == serverId && (apiError == .unauthorized || apiError == .missingToken) {
                handleAPIError(apiError)
            }
            throw apiError
        }
    }

    /// Undoes a single Bot memory revision or a multi-doc Tidy-up batch (`POST /api/v1/bots/memories/undo`).
    public func undoBotMemory(_ request: BotMemoryUndoRequest) async throws -> BotMemoryUndoResult {
        guard let server = activeServer else {
            throw LooperAPIError.missingToken
        }
        guard server.scope.allowsWrites else {
            throw LooperAPIError.deviceReadOnly("")
        }
        let serverId = server.id
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            return try await client.undoBotMemory(request)
        } catch let apiError as LooperAPIError {
            if activeServerId == serverId && (apiError == .unauthorized || apiError == .missingToken) {
                handleAPIError(apiError)
            }
            throw apiError
        }
    }

    /// Runs a Tidy-up preview (`dryRun: true`) or applies a Tidy-up pass (`dryRun: false`) for a Bot's `MEMORY.md`.
    public func tidyBotMemory(
        botId: String,
        dryRun: Bool = true,
        force: Bool = true
    ) async throws -> BotMemoryTidyResult {
        guard let server = activeServer else {
            throw LooperAPIError.missingToken
        }
        if !dryRun && !server.scope.allowsWrites {
            throw LooperAPIError.deviceReadOnly("")
        }
        let serverId = server.id
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            return try await client.tidyBotMemory(botId: botId, dryRun: dryRun, force: force)
        } catch let apiError as LooperAPIError {
            if activeServerId == serverId && (apiError == .unauthorized || apiError == .missingToken) {
                handleAPIError(apiError)
            }
            throw apiError
        }
    }

    /// Idempotently converges legacy specialist memories, lessons, and scratchpads into Bot operational memory.
    public func convergeBotMemories(botId: String? = nil) async throws -> BotMemoryConvergeResult {
        guard let server = activeServer else {
            throw LooperAPIError.missingToken
        }
        guard server.scope.allowsWrites else {
            throw LooperAPIError.deviceReadOnly("")
        }
        let serverId = server.id
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            return try await client.convergeBotMemories(botId: botId)
        } catch let apiError as LooperAPIError {
            if activeServerId == serverId && (apiError == .unauthorized || apiError == .missingToken) {
                handleAPIError(apiError)
            }
            throw apiError
        }
    }

    /// Switches directly to a Bot Session from Fleet Pulse or Workbench.
    public func openBotSession(_ session: FleetPulseSessionItem) async {
        selectedTab = .managerChat
        selectedManagerId = session.botId
        sendMessageTask?.cancel()
        sendMessageTask = nil
        isSendingMessage = false
        canSteerActiveTurn = false
        activeTurnMessageId = nil
        chatSessionId = session.effectiveChatSessionId
        messages.removeAll()
        loadedHistorySessionKey = nil
        await loadManagersAndSessions()
        await loadChatHistoryIfNeeded(force: true)
    }

    public func selectManager(_ managerId: String) async {
        let cleaned = managerId.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !cleaned.isEmpty else { return }
        selectedManagerId = cleaned
        sendMessageTask?.cancel()
        sendMessageTask = nil
        isSendingMessage = false
        canSteerActiveTurn = false
        activeTurnMessageId = nil
        messages.removeAll()
        loadedHistorySessionKey = nil
        await loadManagersAndSessions()
        await loadChatHistoryIfNeeded(force: true)
    }

    public func selectSession(_ sessionId: String) async {
        let cleaned = sessionId.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !cleaned.isEmpty else { return }
        sendMessageTask?.cancel()
        sendMessageTask = nil
        isSendingMessage = false
        canSteerActiveTurn = false
        activeTurnMessageId = nil
        chatSessionId = cleaned
        messages.removeAll()
        loadedHistorySessionKey = nil
        await loadChatHistoryIfNeeded(force: true)
    }

    @discardableResult
    public func createSession(name: String, profileId: String? = nil) async -> ManagerSessionInfo? {
        guard let server = activeServer else { return nil }
        guard server.scope.allowsWrites else {
            lastErrorMessage = LooperAPIError.deviceReadOnly("").localizedDescription
            return nil
        }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        let managerId = selectedManagerId == "manager" ? nil : selectedManagerId
        do {
            let created = try await client.createManagerSession(
                name: name,
                profileId: profileId,
                managerId: managerId
            )
            guard activeServerId == server.id else { return nil }
            await loadManagersAndSessions()
            if let sid = created.sessionId {
                await selectSession(sid)
            }
            lastErrorMessage = nil
            return created
        } catch let error as LooperAPIError {
            if activeServerId == server.id { handleAPIError(error) }
            return nil
        } catch {
            if activeServerId == server.id { lastErrorMessage = error.localizedDescription }
            return nil
        }
    }

    public func renameSession(sessionId: String, name: String) async {
        guard let server = activeServer else { return }
        guard server.scope.allowsWrites else {
            lastErrorMessage = LooperAPIError.deviceReadOnly("").localizedDescription
            return
        }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        let managerId = selectedManagerId == "manager" ? nil : selectedManagerId
        do {
            _ = try await client.renameManagerSession(
                sessionId: sessionId,
                name: name,
                managerId: managerId
            )
            guard activeServerId == server.id else { return }
            await loadManagersAndSessions()
            lastErrorMessage = nil
        } catch let error as LooperAPIError {
            if activeServerId == server.id { handleAPIError(error) }
        } catch {
            if activeServerId == server.id { lastErrorMessage = error.localizedDescription }
        }
    }

    public func archiveSession(sessionId: String) async {
        guard let server = activeServer else { return }
        guard server.scope.allowsWrites else {
            lastErrorMessage = LooperAPIError.deviceReadOnly("").localizedDescription
            return
        }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        let managerId = selectedManagerId == "manager" ? nil : selectedManagerId
        do {
            _ = try await client.archiveManagerSession(sessionId: sessionId, managerId: managerId)
            guard activeServerId == server.id else { return }
            if chatSessionId == sessionId {
                startNewConversation()
            }
            await loadManagersAndSessions()
            lastErrorMessage = nil
        } catch let error as LooperAPIError {
            if activeServerId == server.id { handleAPIError(error) }
        } catch {
            if activeServerId == server.id { lastErrorMessage = error.localizedDescription }
        }
    }

    public func restoreSession(sessionId: String) async {
        guard let server = activeServer else { return }
        guard server.scope.allowsWrites else {
            lastErrorMessage = LooperAPIError.deviceReadOnly("").localizedDescription
            return
        }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        let managerId = selectedManagerId == "manager" ? nil : selectedManagerId
        do {
            _ = try await client.restoreManagerSession(sessionId: sessionId, managerId: managerId)
            guard activeServerId == server.id else { return }
            await loadManagersAndSessions()
            lastErrorMessage = nil
        } catch let error as LooperAPIError {
            if activeServerId == server.id { handleAPIError(error) }
        } catch {
            if activeServerId == server.id { lastErrorMessage = error.localizedDescription }
        }
    }

    @discardableResult
    public func forkCurrentSession(title: String? = nil) async -> ForkSessionResponse? {
        guard let server = activeServer else { return nil }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            let forked = try await client.forkOperatorSession(
                sessionId: chatSessionId,
                manager: selectedManagerId == "manager" ? nil : selectedManagerId,
                upToMessageId: nil,
                title: title
            )
            guard activeServerId == server.id else { return nil }
            chatSessionId = forked.sessionId
            loadedHistorySessionKey = nil
            await loadManagersAndSessions()
            await loadChatHistoryIfNeeded(force: true)
            lastErrorMessage = nil
            return forked
        } catch let error as LooperAPIError {
            if activeServerId == server.id { handleAPIError(error) }
            return nil
        } catch {
            if activeServerId == server.id { lastErrorMessage = error.localizedDescription }
            return nil
        }
    }

    // MARK: - M3 Task Workspace (Diff, Files, Git, PR & Controls)

    public func fetchTaskDiff(taskId: String, path: String? = nil) async throws -> TaskDiffResponse {
        guard let server = activeServer else { throw LooperAPIError.missingToken }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        return try await client.fetchTaskDiff(taskId: taskId, path: path)
    }

    public func listTaskFiles(taskId: String, path: String? = nil) async throws -> TaskFilesListResponse {
        guard let server = activeServer else { throw LooperAPIError.missingToken }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        return try await client.listTaskFiles(taskId: taskId, path: path)
    }

    public func readTaskFile(taskId: String, path: String) async throws -> TaskFileContentResponse {
        guard let server = activeServer else { throw LooperAPIError.missingToken }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        return try await client.readTaskFile(taskId: taskId, path: path)
    }

    public func writeTaskFile(
        taskId: String,
        path: String,
        content: String,
        expectedSha256: String
    ) async throws -> TaskFileWriteResponse {
        guard let server = activeServer else { throw LooperAPIError.missingToken }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        return try await client.writeTaskFile(
            taskId: taskId,
            path: path,
            content: content,
            expectedSha256: expectedSha256
        )
    }

    public func sendTaskDiffComment(
        taskId: String,
        path: String,
        line: Int,
        comment: String
    ) async throws -> TaskInstructResponse {
        guard let server = activeServer else { throw LooperAPIError.missingToken }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        return try await client.sendTaskDiffComment(
            taskId: taskId,
            path: path,
            line: line,
            comment: comment
        )
    }

    public func fetchTaskGitStatus(taskId: String) async throws -> TaskGitStatusResponse {
        guard let server = activeServer else { throw LooperAPIError.missingToken }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        return try await client.fetchTaskGitStatus(taskId: taskId)
    }

    public func fetchTaskPRStatus(taskId: String) async throws -> TaskPRStatusResponse {
        guard let server = activeServer else { throw LooperAPIError.missingToken }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        return try await client.fetchTaskPRStatus(taskId: taskId)
    }

    // MARK: - Live Workers & Auto-Review

    public func listLiveWorkers(taskId: String) async throws -> LiveWorkersListResponse {
        guard let server = activeServer else { throw LooperAPIError.missingToken }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        let response = try await client.listLiveWorkers(taskId: taskId)
        if activeServerId == server.id {
            liveWorkersByTaskId[taskId] = response
        }
        return response
    }

    public func readLiveWorker(dispatchId: String, limit: Int? = nil) async throws -> LiveWorkerReadResponse {
        guard let server = activeServer else { throw LooperAPIError.missingToken }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        return try await client.readLiveWorker(dispatchId: dispatchId, limit: limit)
    }

    public func sendToLiveWorker(
        taskId: String,
        to: String,
        body: String,
        kind: String? = nil,
        delivery: String? = nil,
        interrupt: Bool? = nil,
        keepOpen: Bool? = nil
    ) async throws -> LiveWorkerSendResponse {
        guard let server = activeServer else { throw LooperAPIError.missingToken }
        guard server.scope.allowsWrites else { throw LooperAPIError.deviceReadOnly("") }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        return try await client.sendToLiveWorker(
            LiveWorkerSendRequest(
                taskId: taskId,
                to: to,
                body: body,
                kind: kind,
                delivery: delivery,
                interrupt: interrupt,
                keepOpen: keepOpen
            )
        )
    }

    public func stopLiveWorker(
        taskId: String,
        dispatchId: String? = nil,
        action: String? = nil
    ) async throws -> LiveWorkerStopResponse {
        guard let server = activeServer else { throw LooperAPIError.missingToken }
        guard server.scope.allowsWrites else { throw LooperAPIError.deviceReadOnly("") }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        return try await client.stopLiveWorker(
            LiveWorkerStopRequest(
                taskId: taskId,
                dispatchId: dispatchId,
                action: action
            )
        )
    }

    public func setLiveWorkerReview(
        enabled: Bool,
        taskId: String? = nil,
        applyGlobally: Bool? = nil
    ) async throws -> SetLiveWorkerReviewResponse {
        guard let server = activeServer else { throw LooperAPIError.missingToken }
        guard server.scope.allowsWrites else { throw LooperAPIError.deviceReadOnly("") }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        return try await client.setLiveWorkerReview(
            SetLiveWorkerReviewRequest(
                enabled: enabled,
                taskId: taskId,
                applyGlobally: applyGlobally
            )
        )
    }

    // MARK: - Resident Specialists, Direct Chat & Collaboration Scorecard

    public func refreshSpecialists(
        scope: String = "all",
        projectId: String? = nil,
        status: String = "active"
    ) async {
        guard let server = activeServer else { return }
        let serverId = server.id
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            let list = try await client.listSpecialists(
                scope: scope,
                projectId: projectId,
                status: status,
                roleKind: nil,
                managerId: nil
            )
            guard activeServerId == serverId else { return }
            specialistsSupported = true
            specialists = list.filter { $0.directChatEnabled && !$0.isArchived }
        } catch let apiError as LooperAPIError where Self.isUnsupportedEndpointError(apiError) {
            guard activeServerId == serverId else { return }
            specialistsSupported = false
            specialists = []
        } catch {
            // Non-fatal: keep existing cached specialists without disrupting Workbench tasks.
        }
    }

    public func getSpecialist(
        specialistId: String,
        revisionsLimit: Int? = nil
    ) async throws -> SpecialistDetailResponse {
        guard let server = activeServer else { throw LooperAPIError.missingToken }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        return try await client.getSpecialist(specialistId: specialistId, revisionsLimit: revisionsLimit)
    }

    public func closeSpecialistDirectChat(
        dispatchId: String,
        force: Bool = false
    ) async throws -> DirectChatCloseResponse {
        guard let server = activeServer else { throw LooperAPIError.missingToken }
        guard server.scope.allowsWrites else { throw LooperAPIError.deviceReadOnly("") }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        return try await client.closeDirectChat(dispatchId: dispatchId, force: force)
    }

    public func fetchTaskCollaboration(taskId: String) async throws -> TaskCollaborationScorecard {
        guard let server = activeServer else { throw LooperAPIError.missingToken }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        let card = try await client.fetchTaskCollaboration(taskId: taskId)
        if activeServerId == server.id {
            taskCollaborationByTaskId[taskId] = card
        }
        return card
    }

    public func sendOperatorChat(
        text: String,
        target: OperatorChatTarget,
        sessionId: String? = nil,
        messageId: String? = nil,
        delivery: ChatDeliveryMode? = nil
    ) async throws -> ChatSendResponse {
        guard let server = activeServer else { throw LooperAPIError.missingToken }
        guard server.scope.allowsWrites else { throw LooperAPIError.deviceReadOnly("") }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        return try await client.sendOperatorChat(
            text: text,
            target: target,
            sessionId: sessionId,
            messageId: messageId,
            language: languagePreference.resolvedCode(),
            delivery: delivery
        )
    }

    public func fetchDirectChatHistory(sessionId: String, limit: Int = 50) async throws -> ChatHistoryResponse {
        guard let server = activeServer else { throw LooperAPIError.missingToken }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        return try await client.fetchChatHistory(sessionId: sessionId, managerId: nil, limit: limit)
    }

    public func streamDirectChatReply(correlationId: String) -> AsyncThrowingStream<ManagerReplyEvent, any Error> {
        guard let server = activeServer else {
            return AsyncThrowingStream { continuation in
                continuation.finish(throwing: LooperAPIError.missingToken)
            }
        }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        return client.streamManagerReply(correlationId: correlationId)
    }

    private static func isUnsupportedEndpointError(_ error: LooperAPIError) -> Bool {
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

    public func controlTask(taskId: String, action: String) async {
        guard let server = activeServer else { return }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            try await client.controlTask(taskId: taskId, action: action)
            guard activeServerId == server.id else { return }
            lastErrorMessage = nil
            await refreshBootstrap()
        } catch let error as LooperAPIError {
            if activeServerId == server.id {
                handleAPIError(error, actionTitle: "Task \(action.capitalized)") { [weak self] in
                    await self?.refreshBootstrap()
                }
            }
        } catch {
            if activeServerId == server.id { lastErrorMessage = error.localizedDescription }
        }
    }

    /// One-click "让 Agent 修复 CI" helper: navigates to Manager Chat and sends a structured CI-fix request.
    public func askAgentToFixCI(task: TaskSummary, pr: TaskPRInfo?, failingChecks: [TaskPRCheck]) async {
        let checkNames = failingChecks.map(\.name).joined(separator: ", ")
        var prompt = "请帮我修复任务 \(task.name) (\(task.taskId))"
        if let pr {
            prompt += " PR #\(pr.number) (\(pr.headRef))"
        }
        if !checkNames.isEmpty {
            prompt += " 失败的 CI 检查：\(checkNames)。"
        } else {
            prompt += " 的 CI 失败问题。"
        }
        if let firstSnippet = failingChecks.compactMap(\.logSnippet).first, !firstSnippet.isEmpty {
            let trimmed = String(firstSnippet.prefix(600))
            prompt += "\n错误摘要：\n```\n\(trimmed)\n```"
        }
        selectedTab = .managerChat
        await sendMessage(text: prompt)
    }

    /// Sends a task-scoped follow-up instruction (including voice-dictated instructions) to the Manager.
    public func sendTaskInstruction(task: TaskSummary, instruction: String) async {
        let trimmed = instruction.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        let prompt = "针对任务 \(task.name) (\(task.taskId))：\(trimmed)"
        selectedTab = .managerChat
        await sendMessage(text: prompt)
    }

    // MARK: - Workbench Data, Archival, Employee Collab & Navigation Helpers

    /// Concurrently refreshes managers, full tasks page, archived task IDs, and recent handoff
    /// collaboration requests without letting one endpoint failure wipe other loaded data.
    public func refreshWorkbenchData() async {
        guard let server = activeServer else { return }
        let serverId = server.id
        let client = clientFactory(effectiveProfile(for: server), tokenStore)

        async let managersResult: Result<[ManagerInfo], any Error> = {
            do { return .success(try await client.listManagers()) }
            catch { return .failure(error) }
        }()
        async let tasksPageResult: Result<TasksPageResponse, any Error> = {
            do { return .success(try await client.fetchTasksPage(limit: 50, managerId: nil, projectId: nil)) }
            catch { return .failure(error) }
        }()
        async let archivedResult: Result<[ArchivedTaskItem], any Error> = {
            do { return .success(try await client.listArchivedTasks()) }
            catch { return .failure(error) }
        }()
        async let collabResult: Result<[EmployeeCollabRequest], any Error> = {
            do { return .success(try await client.listEmployeeCollabRequests(managerId: nil, collabKind: "handoff", limit: 30)) }
            catch { return .failure(error) }
        }()
        async let pulseResult: Result<FleetPulseSnapshot, any Error> = {
            do { return .success(try await client.fetchFleetPulse(limit: 50, botId: nil, projectId: nil)) }
            catch { return .failure(error) }
        }()

        let (mRes, tRes, aRes, cRes, pRes) = await (managersResult, tasksPageResult, archivedResult, collabResult, pulseResult)
        guard activeServerId == serverId else { return }

        let allErrors: [any Error] = [
            extractError(mRes),
            extractError(tRes),
            extractError(aRes),
            extractError(cRes),
            extractError(pRes),
        ].compactMap { $0 }

        for err in allErrors {
            if let apiError = err as? LooperAPIError, apiError.isFatalAuthError {
                if case .forbidden = apiError {
                    continue
                }
                handleAPIError(apiError)
                return
            }
        }

        if case .success(let loadedManagers) = mRes, !loadedManagers.isEmpty {
            managers = loadedManagers
        }
        if case .success(let archivedItems) = aRes {
            archivedTaskIds = Set(archivedItems.map(\.taskId))
        }
        if case .success(let page) = tRes {
            cachedTasksPageTasks = page.tasks
            preferTasksPageStatusInMerge = true
        }
        if case .success(let handoffs) = cRes {
            activeHandoffs = handoffs
            for req in handoffs {
                collabRequestsById[req.collabId] = req
            }
        }
        switch pRes {
        case .success(let snap):
            fleetPulseSupported = true
            fleetPulse = snap
        case .failure(let error):
            if let apiError = error as? LooperAPIError, Self.isUnsupportedEndpointError(apiError) {
                fleetPulseSupported = false
                fleetPulse = nil
            }
        }
        rebuildWorkbenchTasks()
        await refreshWorkItems()
        await refreshAutomations()
        await refreshContractGateDecisions()
        await refreshBotMailThreads()
        await refreshBotGroupRooms()
        await refreshTaskBoard()
    }

    // MARK: - v2.20.1 Unified Task Board, 1-Tap Needs You, Mid-Turn Steer & Magpie Trace Summary

    /// Refreshes the Linear-style grouped task board via `POST /api/v1/dashboard/task_board`.
    /// Gracefully falls back to synthesizing board items from existing `workbenchTasks`,
    /// `activeWorkItems`, and `fleetPulse` when connected to a server older than `2.20.1`.
    public func refreshTaskBoard(
        projectId: String? = nil,
        botId: String? = nil,
        needsYouOnly: Bool? = nil,
        includeDone: Bool? = true,
        search: String? = nil,
        limit: Int? = 200
    ) async {
        guard let server = activeServer else { return }
        let serverId = server.id
        let connGen = connectionGeneration
        let client = clientFactory(effectiveProfile(for: server), tokenStore)

        isLoadingTaskBoard = true
        defer {
            if connectionGeneration == connGen && activeServerId == serverId {
                isLoadingTaskBoard = false
            }
        }

        do {
            let response = try await client.fetchTaskBoard(
                projectId: projectId,
                botId: botId,
                needsYouOnly: needsYouOnly,
                includeDone: includeDone,
                search: search,
                limit: limit
            )
            guard connectionGeneration == connGen && activeServerId == serverId else { return }
            if response.supported {
                taskBoardSupported = true
                taskBoardUsingFallback = false
                if inFlightNeedsYouOptimisticByItemId.isEmpty {
                    taskBoardItems = response.items
                    taskBoardColumnCounts = response.columns
                } else {
                    let mergedItems = response.items.map { item in
                        inFlightNeedsYouOptimisticByItemId[item.id] ?? item
                    }
                    taskBoardItems = mergedItems
                    taskBoardColumnCounts = TaskBoardColumnCounts.from(items: mergedItems)
                }
            } else {
                taskBoardSupported = false
                taskBoardUsingFallback = true
                rebuildFallbackTaskBoard()
            }
        } catch let apiError as LooperAPIError where Self.isUnsupportedEndpointError(apiError) {
            guard connectionGeneration == connGen && activeServerId == serverId else { return }
            taskBoardSupported = false
            taskBoardUsingFallback = true
            rebuildFallbackTaskBoard()
        } catch {
            guard connectionGeneration == connGen && activeServerId == serverId else { return }
            if taskBoardItems.isEmpty {
                taskBoardUsingFallback = true
                rebuildFallbackTaskBoard()
            }
        }
    }

    /// Synthesizes `taskBoardItems` from legacy endpoints when server < `2.20.1` does not serve `/api/v1/dashboard/task_board`.
    public func rebuildFallbackTaskBoard() {
        var synthesized: [TaskBoardItem] = []
        var seenTaskIds: Set<String> = []

        let activeWorkersByTaskId: [String: [TaskBoardActiveWorker]] = {
            guard let pulse = fleetPulse else { return [:] }
            var grouped: [String: [TaskBoardActiveWorker]] = [:]
            for worker in pulse.activeWorkers where worker.isActive {
                guard let workerTaskId = worker.taskId, !workerTaskId.isEmpty else { continue }
                grouped[workerTaskId, default: []].append(
                    TaskBoardActiveWorker(
                        dispatchId: worker.dispatchId,
                        role: worker.roleKind,
                        label: worker.title.isEmpty ? worker.displaySeatName : worker.title,
                        state: worker.state,
                        toolName: worker.currentActivityKind,
                        argsSummary: worker.currentActivity,
                        elapsedSeconds: nil
                    )
                )
            }
            return grouped
        }()

        let workItemByTaskRef: [String: WorkItem] = {
            var map: [String: WorkItem] = [:]
            for item in activeWorkItems {
                if let ref = item.sourceRef, !ref.isEmpty {
                    map[ref] = item
                }
            }
            return map
        }()

        for task in workbenchTasks {
            guard !seenTaskIds.contains(task.taskId) else { continue }
            seenTaskIds.insert(task.taskId)
            let matchedWorkItem = workItemByTaskRef[task.taskId]
            let workers = activeWorkersByTaskId[task.taskId] ?? []
            let needsYouAction = matchedWorkItem.flatMap { Self.makeNeedsYouAction(from: $0) }
            let column: TaskBoardColumn
            if needsYouAction != nil || task.group == "needs_you" || task.hasCostHold {
                column = .needsYou
            } else if !workers.isEmpty || task.group == "in_progress" {
                column = .inProgress
            } else {
                column = TaskBoardColumn.from(rawStatus: task.status)
            }
            synthesized.append(
                TaskBoardItem(
                    taskId: task.taskId,
                    workItemId: matchedWorkItem?.itemId,
                    title: task.name,
                    status: task.status,
                    column: column,
                    projectTag: task.projectName,
                    botTag: task.managerName ?? task.managerId,
                    managerId: task.managerId,
                    activeWorkers: workers,
                    prStatus: nil,
                    diffChangedFiles: 0,
                    needsYou: needsYouAction,
                    elapsedSeconds: nil,
                    costUsd: task.costUsd,
                    latestProgress: task.latestProgress,
                    updatedAt: task.updatedAt
                )
            )
        }

        // Include standalone Needs You / active Work Items that are not yet linked to a task in workbenchTasks.
        for item in activeWorkItems where item.parsedStatus == .needsYou {
            let refTaskId = item.sourceRef?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            if !refTaskId.isEmpty && seenTaskIds.contains(refTaskId) { continue }
            synthesized.append(
                TaskBoardItem(
                    taskId: refTaskId,
                    workItemId: item.itemId,
                    title: item.title,
                    status: item.status,
                    column: .needsYou,
                    projectTag: item.projectId,
                    botTag: item.managerId,
                    managerId: item.managerId,
                    activeWorkers: [],
                    prStatus: nil,
                    diffChangedFiles: 0,
                    needsYou: Self.makeNeedsYouAction(from: item),
                    elapsedSeconds: nil,
                    costUsd: nil,
                    latestProgress: item.summary.isEmpty ? nil : item.summary,
                    updatedAt: item.updatedAt
                )
            )
        }

        taskBoardItems = synthesized
        taskBoardColumnCounts = TaskBoardColumnCounts.from(items: synthesized)
    }

    private static func makeNeedsYouAction(from item: WorkItem) -> TaskBoardNeedsYouAction? {
        guard item.parsedStatus == .needsYou else { return nil }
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

    /// 1-Tap `Needs You` decision resolution from the mobile task board or task detail sheet.
    /// Applies an optimistic board transition and rolls back if the server rejects the request.
    @discardableResult
    public func submitNeedsYouDecision(
        item: TaskBoardItem,
        choiceId: String,
        note: String? = nil
    ) async -> Result<WorkItemAnswerResult, LooperAPIError> {
        guard let server = activeServer else {
            return .failure(.missingToken)
        }
        guard server.scope.allowsWrites else {
            let err = LooperAPIError.deviceReadOnly("")
            lastErrorMessage = err.localizedDescription
            return .failure(err)
        }
        guard let action = item.needsYou, !action.itemId.isEmpty else {
            return .failure(.apiError(code: "missing_needs_you", message: "No Needs You action available", statusCode: 400))
        }

        let serverId = server.id
        let connGen = connectionGeneration
        let targetCardId = item.id
        let originalItem = item
        let optimisticItem = item.resolvingNeedsYou(nextColumn: .inProgress)

        // Optimistic update scoped strictly to the target card.
        inFlightNeedsYouOptimisticByItemId[targetCardId] = optimisticItem
        if let idx = taskBoardItems.firstIndex(where: { $0.id == targetCardId }) {
            taskBoardItems[idx] = optimisticItem
            taskBoardColumnCounts = TaskBoardColumnCounts.from(items: taskBoardItems)
        }

        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            let result = try await client.submitNeedsYouDecision(
                itemId: action.itemId,
                askId: action.askId,
                choiceId: choiceId,
                note: note,
                expectedVersion: action.expectedVersion
            )
            guard connectionGeneration == connGen && activeServerId == serverId else { return .success(result) }
            inFlightNeedsYouOptimisticByItemId.removeValue(forKey: targetCardId)
            upsertLocalWorkItem(result.item)
            lastErrorMessage = nil
            await refreshTaskBoard()
            return .success(result)
        } catch let error as LooperAPIError {
            guard connectionGeneration == connGen && activeServerId == serverId else { return .failure(error) }
            inFlightNeedsYouOptimisticByItemId.removeValue(forKey: targetCardId)
            rollbackOptimisticNeedsYouCard(
                itemId: targetCardId,
                expectedOptimistic: optimisticItem,
                original: originalItem
            )
            if case .workItemConflict = error {
                await refreshTaskBoard()
                return .failure(error)
            }
            handleAPIError(error)
            return .failure(error)
        } catch {
            let wrapped = LooperAPIError.networkError(error.localizedDescription)
            if connectionGeneration == connGen && activeServerId == serverId {
                inFlightNeedsYouOptimisticByItemId.removeValue(forKey: targetCardId)
                rollbackOptimisticNeedsYouCard(
                    itemId: targetCardId,
                    expectedOptimistic: optimisticItem,
                    original: originalItem
                )
                lastErrorMessage = wrapped.localizedDescription
            }
            return .failure(wrapped)
        }
    }

    private func rollbackOptimisticNeedsYouCard(
        itemId: String,
        expectedOptimistic: TaskBoardItem,
        original: TaskBoardItem
    ) {
        if let idx = taskBoardItems.firstIndex(where: { $0.id == itemId }) {
            if taskBoardItems[idx] == expectedOptimistic {
                taskBoardItems[idx] = original
                taskBoardColumnCounts = TaskBoardColumnCounts.from(items: taskBoardItems)
            }
        } else {
            taskBoardItems.insert(original, at: 0)
            taskBoardColumnCounts = TaskBoardColumnCounts.from(items: taskBoardItems)
        }
    }

    /// Sends a quick Mid-Turn Steer or Queue instruction to an active worker on a task.
    @discardableResult
    public func sendMidTurnSteer(
        taskId: String,
        dispatchId: String,
        message: String,
        deliveryMode: MidTurnSteerDeliveryMode = .steer
    ) async throws -> MidTurnSteerReceipt {
        guard let server = activeServer else { throw LooperAPIError.missingToken }
        guard server.scope.allowsWrites else { throw LooperAPIError.deviceReadOnly("") }
        let cleaned = message.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !cleaned.isEmpty else {
            throw LooperAPIError.apiError(code: "empty_message", message: "Message cannot be empty", statusCode: 400)
        }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        return try await client.sendMidTurnSteer(
            taskId: taskId,
            dispatchId: dispatchId,
            message: cleaned,
            deliveryMode: deliveryMode
        )
    }

    /// Fetches the read-only Magpie trace summary card for a task (RFC 0003).
    /// Silently marks `.unsupported` when connected to a server older than `2.20.1` or when trace inspector is disabled.
    public func refreshTaskTraceSummary(taskId: String) async {
        let cleanedTaskId = taskId.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !cleanedTaskId.isEmpty, let server = activeServer else { return }
        let serverId = server.id
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        let result = await client.fetchTaskTraceSummary(taskId: cleanedTaskId)
        guard activeServerId == serverId else { return }
        taskTraceSummaryByTaskId[cleanedTaskId] = result
    }

    /// Loads and caches collaboration request details for a delegation receipt capsule.
    @discardableResult
    public func loadCollabRequestDetail(
        collabId: String,
        managerId: String? = nil
    ) async -> EmployeeCollabRequest? {
        let cleanedCollabId = collabId.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !cleanedCollabId.isEmpty, let server = activeServer else { return nil }
        let serverId = server.id
        let client = clientFactory(effectiveProfile(for: server), tokenStore)

        let cleanedManager = managerId?.trimmingCharacters(in: .whitespacesAndNewlines)
        let effectiveManagerId = (cleanedManager?.isEmpty == false) ? cleanedManager : nil

        do {
            let requests = try await client.listEmployeeCollabRequests(
                managerId: effectiveManagerId,
                collabKind: "handoff",
                limit: 30
            )
            guard activeServerId == serverId else { return nil }
            for req in requests {
                collabRequestsById[req.collabId] = req
            }
            if let matched = collabRequestsById[cleanedCollabId] {
                return matched
            }
        } catch let error as LooperAPIError where error.isFatalAuthError {
            if case .forbidden = error {
                // Non-fatal role gate; fall through to cached lookup.
            } else if activeServerId == serverId {
                handleAPIError(error)
                return nil
            }
        } catch {
            // Fall through to unfiltered fallback lookup when managerId was specified.
        }

        if effectiveManagerId != nil {
            do {
                let fallback = try await client.listEmployeeCollabRequests(
                    managerId: nil,
                    collabKind: "handoff",
                    limit: 30
                )
                guard activeServerId == serverId else { return nil }
                for req in fallback {
                    collabRequestsById[req.collabId] = req
                }
                return collabRequestsById[cleanedCollabId]
            } catch let error as LooperAPIError where error.isFatalAuthError {
                if case .forbidden = error {
                    return collabRequestsById[cleanedCollabId]
                }
                if activeServerId == serverId {
                    handleAPIError(error)
                }
                return nil
            } catch {
                return collabRequestsById[cleanedCollabId]
            }
        }

        return collabRequestsById[cleanedCollabId]
    }

    /// Optimistically archives a non-active task from the Workbench, rolling back on failure.
    @discardableResult
    public func archiveWorkbenchTask(_ taskId: String) async -> Bool {
        let cleaned = taskId.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !cleaned.isEmpty, let server = activeServer else { return false }
        if !server.scope.allowsWrites {
            lastErrorMessage = LooperAPIError.deviceReadOnly("").localizedDescription
            return false
        }
        let serverId = server.id
        let previousArchived = archivedTaskIds
        let previousWorkbench = workbenchTasks

        archivedTaskIds.insert(cleaned)
        workbenchTasks.removeAll { $0.taskId == cleaned }

        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            _ = try await client.archiveTask(taskId: cleaned)
            guard activeServerId == serverId else { return false }
            cachedTasksPageTasks.removeAll { $0.taskId == cleaned }
            lastErrorMessage = nil
            return true
        } catch let error as LooperAPIError {
            guard activeServerId == serverId else { return false }
            archivedTaskIds = previousArchived
            workbenchTasks = previousWorkbench
            handleAPIError(error)
            return false
        } catch {
            guard activeServerId == serverId else { return false }
            archivedTaskIds = previousArchived
            workbenchTasks = previousWorkbench
            lastErrorMessage = error.localizedDescription
            return false
        }
    }

    /// Opens a direct chat with a Bot in the Chat tab.
    public func openBackOfficeEmployeeChat(_ managerId: String) async {
        selectedTab = .managerChat
        await selectManager(managerId)
    }

    /// Returns the chat target to the active front-desk secretary.
    public func returnToFrontDeskSecretary() async {
        let targetId = frontDeskManagers.first?.id ?? "manager"
        await selectManager(targetId)
    }

    /// Highlights a task and switches directly to the Workbench tab.
    public func jumpToWorkbenchTask(_ taskId: String) {
        highlightedTaskId = taskId
        selectedTab = .workbench
    }

    // MARK: - M4 Ops Monitor (Provider Pool, Schedules & Webhooks)

    public func refreshOpsMonitor() async {
        guard let server = activeServer else { return }
        let serverId = server.id
        isLoadingOpsMonitor = true
        opsMonitorErrorMessage = nil
        defer {
            if activeServerId == serverId {
                isLoadingOpsMonitor = false
            }
        }

        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        var nonFatalErrors: [String] = []

        do {
            let accounts = try await client.listProviderPool(providerId: nil)
            if activeServerId == serverId {
                providerPoolAccounts = accounts
            }
        } catch let error as LooperAPIError where error.isFatalAuthError {
            if case .forbidden = error {
                if activeServerId == serverId { providerPoolAccounts = [] }
            } else if activeServerId == serverId {
                handleAPIError(error)
                opsMonitorErrorMessage = error.localizedDescription
                return
            }
        } catch {
            nonFatalErrors.append("Provider Pool: \(error.localizedDescription)")
        }

        do {
            let items = try await client.listSchedules()
            if activeServerId == serverId {
                schedules = items
            }
        } catch let error as LooperAPIError where error.isFatalAuthError {
            if case .forbidden = error {
                if activeServerId == serverId { schedules = [] }
            } else if activeServerId == serverId {
                handleAPIError(error)
                opsMonitorErrorMessage = error.localizedDescription
                return
            }
        } catch {
            nonFatalErrors.append("Schedules: \(error.localizedDescription)")
        }

        do {
            let items = try await client.listWebhooks()
            if activeServerId == serverId {
                webhooks = items
            }
        } catch let error as LooperAPIError where error.isFatalAuthError {
            if case .forbidden = error {
                if activeServerId == serverId { webhooks = [] }
            } else if activeServerId == serverId {
                handleAPIError(error)
                opsMonitorErrorMessage = error.localizedDescription
                return
            }
        } catch {
            nonFatalErrors.append("Webhooks: \(error.localizedDescription)")
        }

        if activeServerId == serverId, !nonFatalErrors.isEmpty {
            opsMonitorErrorMessage = nonFatalErrors.joined(separator: "\n")
        }
    }

    /// Concurrently fetches read-only Intelligence Loop metrics and Mode C Desktop Doctor diagnostics.
    public func refreshOpsIntelligenceAndDoctor() async {
        guard let server = activeServer else { return }
        let serverId = server.id
        let client = clientFactory(effectiveProfile(for: server), tokenStore)

        async let ilResult = client.fetchIntelligenceLoop(days: 7)
        async let doctorResult = client.fetchDesktopDoctor()
        let (resolvedIL, resolvedDoctor) = await (ilResult, doctorResult)
        if activeServerId == serverId {
            intelligenceLoopState = resolvedIL
            desktopDoctorState = resolvedDoctor
        }
    }

    /// Loads read-only embedded browser tabs, annotations, and latest verification evidence for a task.
    /// Gracefully records `.unsupported` when the server has browser capabilities disabled (404/501).
    public func refreshTaskBrowserSummary(taskId: String) async {
        let cleanedTaskId = taskId.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !cleanedTaskId.isEmpty, let server = activeServer else { return }
        let serverId = server.id
        let client = clientFactory(effectiveProfile(for: server), tokenStore)

        let tabsResult = await client.fetchEmbeddedBrowserTabs(taskId: cleanedTaskId)
        guard activeServerId == serverId else { return }
        taskBrowserTabs[cleanedTaskId] = tabsResult

        let primaryTabId = tabsResult.value?.first?.tabId
        async let annotationsResult = primaryTabId != nil
            ? client.fetchBrowserAnnotations(taskId: cleanedTaskId, tabId: primaryTabId, limit: 20)
            : .available([BrowserAnnotationSummary]())
        async let verificationResult = client.fetchLatestBrowserVerification(
            taskId: cleanedTaskId,
            tabId: primaryTabId
        )

        let (resolvedAnnotations, resolvedVerification) = await (annotationsResult, verificationResult)
        guard activeServerId == serverId else { return }
        taskBrowserAnnotations[cleanedTaskId] = resolvedAnnotations
        taskBrowserVerification[cleanedTaskId] = resolvedVerification
    }

    // MARK: - M3 Inbox Extras (Mode C Desktop Approvals, Cost Holds & 202 Confirmation)

    public func refreshInboxExtras() async {
        guard let server = activeServer else { return }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)

        // Mode C desktop approvals (endpoint may return 403/404 when browser.desktop is disabled).
        do {
            let desktopItems = try await client.listDesktopApprovals()
            if activeServerId == server.id {
                pendingDesktopApprovals = desktopItems
            }
        } catch let error as LooperAPIError where error.isFatalAuthError {
            if case .forbidden = error {
                // Desktop capability switch disabled; show empty list without failing inbox.
                if activeServerId == server.id { pendingDesktopApprovals = [] }
            } else if activeServerId == server.id {
                handleAPIError(error)
                return
            }
        } catch {
            // Non-fatal: capability disabled or older server.
        }

        // Pending Cost Holds.
        do {
            let holds = try await client.listCostHolds()
            if activeServerId == server.id {
                pendingCostHolds = holds.filter { $0.state == "pending" }
            }
        } catch let error as LooperAPIError where error.isFatalAuthError {
            if activeServerId == server.id { handleAPIError(error) }
        } catch {
            // Non-fatal.
        }

        // Unified M1 Work Items (degrades silently on older servers or disabled switches).
        await refreshWorkItems()
    }

    // MARK: - M1 Work Items, Automations & Contract Gates

    public func refreshWorkItems(needsYouOnly: Bool = false, limit: Int = 50) async {
        guard let server = activeServer else { return }
        let serverId = server.id
        isLoadingWorkItems = true
        defer {
            if activeServerId == serverId {
                isLoadingWorkItems = false
            }
        }

        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            let result = try await client.listWorkItems(
                statuses: nil,
                managerId: nil,
                projectId: nil,
                needsYouOnly: needsYouOnly ? true : nil,
                limit: limit,
                cursor: nil
            )
            guard activeServerId == serverId else { return }
            workItemsSupported = result.supported
            workItems = result.supported ? result.items : []
        } catch let error as LooperAPIError where error.isFatalAuthError {
            if case .forbidden = error {
                if activeServerId == serverId {
                    workItemsSupported = false
                    workItems = []
                }
            } else if activeServerId == serverId {
                handleAPIError(error)
            }
        } catch let error as LooperAPIError where Self.isUnsupportedEndpointError(error) {
            if activeServerId == serverId {
                workItemsSupported = false
                workItems = []
            }
        } catch {
            // Non-fatal: preserve cached workItems without disrupting Inbox/Workbench.
        }
    }

    public func getWorkItemDetail(
        itemId: String,
        includeEvents: Bool = true,
        includeLinks: Bool = true
    ) async throws -> WorkItemGetResult {
        guard let server = activeServer else { throw LooperAPIError.missingToken }
        let serverId = server.id
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        let result = try await client.getWorkItem(
            itemId: itemId,
            includeEvents: includeEvents,
            includeLinks: includeLinks
        )
        if activeServerId == serverId, let refreshed = result.item {
            upsertLocalWorkItem(refreshed)
        }
        return result
    }

    @discardableResult
    public func answerWorkItem(
        _ item: WorkItem,
        answers: [WorkItemAnswer],
        nextStatus: String? = nil
    ) async -> Result<WorkItemAnswerResult, LooperAPIError> {
        guard let server = activeServer else {
            return .failure(.missingToken)
        }
        guard server.scope.allowsWrites else {
            let err = LooperAPIError.deviceReadOnly("")
            lastErrorMessage = err.localizedDescription
            return .failure(err)
        }
        let serverId = server.id
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        let request = WorkItemAnswerRequest(
            itemId: item.itemId,
            answers: answers,
            expectedVersion: item.version,
            nextStatus: nextStatus,
            via: "ios"
        )
        do {
            let result = try await client.answerWorkItem(request)
            guard activeServerId == serverId else { return .success(result) }
            upsertLocalWorkItem(result.item)
            if highlightedWorkItemId == item.itemId {
                highlightedWorkItemId = nil
            }
            lastErrorMessage = nil
            return .success(result)
        } catch let error as LooperAPIError {
            guard activeServerId == serverId else { return .failure(error) }
            if case .workItemConflict = error {
                // Let the decision card render an inline conflict & one-tap reload prompt.
                return .failure(error)
            }
            handleAPIError(error)
            return .failure(error)
        } catch {
            let wrapped = LooperAPIError.networkError(error.localizedDescription)
            if activeServerId == serverId {
                lastErrorMessage = wrapped.localizedDescription
            }
            return .failure(wrapped)
        }
    }

    @discardableResult
    public func completeWorkItem(
        _ item: WorkItem,
        resolution: String? = nil
    ) async -> Result<WorkItemMutationResult, LooperAPIError> {
        guard let server = activeServer else {
            return .failure(.missingToken)
        }
        guard server.scope.allowsWrites else {
            let err = LooperAPIError.deviceReadOnly("")
            lastErrorMessage = err.localizedDescription
            return .failure(err)
        }
        let serverId = server.id
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            let result = try await client.doneWorkItem(
                itemId: item.itemId,
                expectedVersion: item.version,
                resolution: resolution
            )
            guard activeServerId == serverId else { return .success(result) }
            upsertLocalWorkItem(result.item)
            if highlightedWorkItemId == item.itemId {
                highlightedWorkItemId = nil
            }
            lastErrorMessage = nil
            return .success(result)
        } catch let error as LooperAPIError {
            guard activeServerId == serverId else { return .failure(error) }
            if case .workItemConflict = error {
                return .failure(error)
            }
            handleAPIError(error)
            return .failure(error)
        } catch {
            let wrapped = LooperAPIError.networkError(error.localizedDescription)
            if activeServerId == serverId {
                lastErrorMessage = wrapped.localizedDescription
            }
            return .failure(wrapped)
        }
    }

    @discardableResult
    public func cancelWorkItem(
        _ item: WorkItem,
        reason: String? = nil
    ) async -> Result<WorkItemMutationResult, LooperAPIError> {
        guard let server = activeServer else {
            return .failure(.missingToken)
        }
        guard server.scope.allowsWrites else {
            let err = LooperAPIError.deviceReadOnly("")
            lastErrorMessage = err.localizedDescription
            return .failure(err)
        }
        let serverId = server.id
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            let result = try await client.cancelWorkItem(
                itemId: item.itemId,
                expectedVersion: item.version,
                reason: reason
            )
            guard activeServerId == serverId else { return .success(result) }
            upsertLocalWorkItem(result.item)
            if highlightedWorkItemId == item.itemId {
                highlightedWorkItemId = nil
            }
            lastErrorMessage = nil
            return .success(result)
        } catch let error as LooperAPIError {
            guard activeServerId == serverId else { return .failure(error) }
            if case .workItemConflict = error {
                return .failure(error)
            }
            handleAPIError(error)
            return .failure(error)
        } catch {
            let wrapped = LooperAPIError.networkError(error.localizedDescription)
            if activeServerId == serverId {
                lastErrorMessage = wrapped.localizedDescription
            }
            return .failure(wrapped)
        }
    }

    public func refreshAutomations(limit: Int = 50) async {
        guard let server = activeServer else { return }
        let serverId = server.id
        let connGen = connectionGeneration
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            let result = try await client.listAutomations(
                kind: nil,
                enabled: nil,
                managerId: nil,
                projectId: nil,
                limit: limit
            )
            guard connectionGeneration == connGen && activeServerId == serverId else { return }
            automationsSupported = result.supported
            automations = result.supported ? result.automations : []
        } catch let error as LooperAPIError where error.isFatalAuthError {
            if case .forbidden = error {
                if connectionGeneration == connGen && activeServerId == serverId {
                    automationsSupported = false
                    automations = []
                }
            } else if connectionGeneration == connGen && activeServerId == serverId {
                handleAPIError(error)
            }
        } catch let error as LooperAPIError where Self.isUnsupportedEndpointError(error) {
            if connectionGeneration == connGen && activeServerId == serverId {
                automationsSupported = false
                automations = []
            }
        } catch {
            // Non-fatal.
        }
    }

    public func refreshContractGateDecisions(limit: Int = 50) async {
        guard let server = activeServer else { return }
        let serverId = server.id
        let connGen = connectionGeneration
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            let result = try await client.listContractGateDecisions(
                managerId: nil,
                actionClass: nil,
                basisKind: nil,
                demotedOnly: nil,
                limit: limit
            )
            guard connectionGeneration == connGen && activeServerId == serverId else { return }
            contractGatesSupported = result.supported
            contractGateDecisions = result.supported ? result.decisions : []
        } catch let error as LooperAPIError where error.isFatalAuthError {
            if case .forbidden = error {
                if connectionGeneration == connGen && activeServerId == serverId {
                    contractGatesSupported = false
                    contractGateDecisions = []
                }
            } else if connectionGeneration == connGen && activeServerId == serverId {
                handleAPIError(error)
            }
        } catch let error as LooperAPIError where Self.isUnsupportedEndpointError(error) {
            if connectionGeneration == connGen && activeServerId == serverId {
                contractGatesSupported = false
                contractGateDecisions = []
            }
        } catch {
            // Non-fatal.
        }
    }

    private func upsertLocalWorkItem(_ updated: WorkItem) {
        if let idx = workItems.firstIndex(where: { $0.itemId == updated.itemId }) {
            workItems[idx] = updated
        } else {
            workItems.insert(updated, at: 0)
        }
    }

    // MARK: - v2.19 Async Bot Mail & Multi-Bot Group Rooms

    public var circuitBrokenBotMailThreads: [BotMailThread] {
        guard botMailSupported else { return [] }
        return botMailThreads.filter { $0.parsedStatus == .circuitBroken }
    }

    public func refreshBotMailThreads(
        botId: String? = nil,
        status: String? = nil,
        workItemId: String? = nil,
        limit: Int = 50
    ) async {
        guard let server = activeServer else { return }
        let serverId = server.id
        isLoadingBotMail = true
        defer {
            if activeServerId == serverId {
                isLoadingBotMail = false
            }
        }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            let result = try await client.listBotMailThreads(
                botId: botId,
                status: status,
                workItemId: workItemId,
                limit: limit,
                cursor: nil
            )
            guard activeServerId == serverId else { return }
            botMailSupported = result.supported
            botMailThreads = result.supported ? result.threads : []
        } catch let error as LooperAPIError where error.isFatalAuthError {
            if case .forbidden = error {
                if activeServerId == serverId {
                    botMailSupported = false
                    botMailThreads = []
                }
            } else if activeServerId == serverId {
                handleAPIError(error)
            }
        } catch let error as LooperAPIError where Self.isUnsupportedEndpointError(error) {
            if activeServerId == serverId {
                botMailSupported = false
                botMailThreads = []
            }
        } catch {
            // Non-fatal: preserve cached botMailThreads without disrupting Workbench.
        }
    }

    public func getBotMailThreadDetail(threadId: String) async throws -> BotMailThreadGetResult {
        guard let server = activeServer else { throw LooperAPIError.missingToken }
        let serverId = server.id
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        let result = try await client.getBotMailThread(threadId: threadId)
        if activeServerId == serverId, let refreshed = result.thread {
            upsertLocalBotMailThread(refreshed)
        }
        return result
    }

    @discardableResult
    public func closeBotMailThread(
        _ thread: BotMailThread,
        reason: String? = nil
    ) async -> Result<BotMailThreadCloseResult, LooperAPIError> {
        guard let server = activeServer else {
            return .failure(.missingToken)
        }
        guard server.scope.allowsWrites else {
            let err = LooperAPIError.deviceReadOnly("")
            lastErrorMessage = err.localizedDescription
            return .failure(err)
        }
        let serverId = server.id
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            let result = try await client.closeBotMailThread(threadId: thread.threadId, reason: reason)
            if activeServerId == serverId, let updated = result.thread {
                upsertLocalBotMailThread(updated)
            }
            return .success(result)
        } catch let apiError as LooperAPIError {
            if activeServerId == serverId {
                handleAPIError(apiError)
            }
            return .failure(apiError)
        } catch {
            let wrapped = LooperAPIError.networkError(error.localizedDescription)
            if activeServerId == serverId {
                lastErrorMessage = wrapped.localizedDescription
            }
            return .failure(wrapped)
        }
    }

    public func refreshBotGroupRooms(
        status: String? = nil,
        botId: String? = nil,
        workItemId: String? = nil,
        limit: Int = 50
    ) async {
        guard let server = activeServer else { return }
        let serverId = server.id
        isLoadingBotRooms = true
        defer {
            if activeServerId == serverId {
                isLoadingBotRooms = false
            }
        }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            let result = try await client.listBotRooms(
                status: status,
                botId: botId,
                workItemId: workItemId,
                limit: limit
            )
            guard activeServerId == serverId else { return }
            botRoomsSupported = result.supported
            botGroupRooms = result.supported ? result.rooms : []
        } catch let error as LooperAPIError where error.isFatalAuthError {
            if case .forbidden = error {
                if activeServerId == serverId {
                    botRoomsSupported = false
                    botGroupRooms = []
                }
            } else if activeServerId == serverId {
                handleAPIError(error)
            }
        } catch let error as LooperAPIError where Self.isUnsupportedEndpointError(error) {
            if activeServerId == serverId {
                botRoomsSupported = false
                botGroupRooms = []
            }
        } catch {
            // Non-fatal: preserve cached botGroupRooms without disrupting Workbench.
        }
    }

    public func getBotGroupRoomDetail(roomId: String, limit: Int = 50) async throws -> BotGroupRoomGetResult {
        guard let server = activeServer else { throw LooperAPIError.missingToken }
        let serverId = server.id
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        let result = try await client.getBotRoom(roomId: roomId, limit: limit)
        if activeServerId == serverId, let refreshed = result.room {
            upsertLocalBotGroupRoom(refreshed)
        }
        return result
    }

    @discardableResult
    public func postBotGroupRoomMessage(
        roomId: String,
        body: String,
        replyToMessageId: String? = nil,
        idempotencyKey: String? = nil
    ) async -> Result<BotGroupRoomPostResult, LooperAPIError> {
        guard let server = activeServer else {
            return .failure(.missingToken)
        }
        guard server.scope.allowsWrites else {
            let err = LooperAPIError.deviceReadOnly("")
            lastErrorMessage = err.localizedDescription
            return .failure(err)
        }
        let serverId = server.id
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            let result = try await client.postBotRoomMessage(
                roomId: roomId,
                body: body,
                replyToMessageId: replyToMessageId,
                idempotencyKey: idempotencyKey
            )
            return .success(result)
        } catch let apiError as LooperAPIError {
            if activeServerId == serverId {
                handleAPIError(apiError)
            }
            return .failure(apiError)
        } catch {
            let wrapped = LooperAPIError.networkError(error.localizedDescription)
            if activeServerId == serverId {
                lastErrorMessage = wrapped.localizedDescription
            }
            return .failure(wrapped)
        }
    }

    private func upsertLocalBotMailThread(_ updated: BotMailThread) {
        if let idx = botMailThreads.firstIndex(where: { $0.threadId == updated.threadId }) {
            botMailThreads[idx] = updated
        } else {
            botMailThreads.insert(updated, at: 0)
        }
    }

    private func upsertLocalBotGroupRoom(_ updated: BotGroupRoom) {
        if let idx = botGroupRooms.firstIndex(where: { $0.roomId == updated.roomId }) {
            botGroupRooms[idx] = updated
        } else {
            botGroupRooms.insert(updated, at: 0)
        }
    }

    public func approveDesktopApproval(
        _ item: DesktopApprovalItem,
        scope: DesktopApprovalScope = .once
    ) async {
        guard let server = activeServer else { return }
        let previous = pendingDesktopApprovals
        pendingDesktopApprovals.removeAll { $0.id == item.id }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            _ = try await client.approveDesktopApproval(
                id: item.id,
                scope: scope,
                kind: item.kind,
                bindingHash: item.bindingHash
            )
            guard activeServerId == server.id else { return }
            if highlightedDesktopApprovalId == item.id {
                highlightedDesktopApprovalId = nil
            }
            lastErrorMessage = nil
        } catch let error as LooperAPIError {
            guard activeServerId == server.id else { return }
            pendingDesktopApprovals = previous
            handleAPIError(error, actionTitle: "Desktop Approval") { [weak self] in
                await self?.refreshInboxExtras()
            }
        } catch {
            guard activeServerId == server.id else { return }
            pendingDesktopApprovals = previous
            lastErrorMessage = error.localizedDescription
        }
    }

    public func denyDesktopApproval(_ item: DesktopApprovalItem) async {
        guard let server = activeServer else { return }
        let previous = pendingDesktopApprovals
        pendingDesktopApprovals.removeAll { $0.id == item.id }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            _ = try await client.denyDesktopApproval(
                id: item.id,
                kind: item.kind,
                bindingHash: item.bindingHash
            )
            guard activeServerId == server.id else { return }
            if highlightedDesktopApprovalId == item.id {
                highlightedDesktopApprovalId = nil
            }
            lastErrorMessage = nil
        } catch let error as LooperAPIError {
            guard activeServerId == server.id else { return }
            pendingDesktopApprovals = previous
            handleAPIError(error)
        } catch {
            guard activeServerId == server.id else { return }
            pendingDesktopApprovals = previous
            lastErrorMessage = error.localizedDescription
        }
    }

    public func decideCostHold(
        _ hold: CostHoldItem,
        decision: String,
        newLimitUsd: Double? = nil
    ) async {
        guard let server = activeServer else { return }
        let previous = pendingCostHolds
        pendingCostHolds.removeAll { $0.holdId == hold.holdId }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            _ = try await client.decideCostHold(
                holdId: hold.holdId,
                decision: decision,
                newLimitUsd: newLimitUsd
            )
            guard activeServerId == server.id else { return }
            lastErrorMessage = nil
            await refreshBootstrap()
            await refreshInboxExtras()
        } catch let error as LooperAPIError {
            guard activeServerId == server.id else { return }
            pendingCostHolds = previous
            handleAPIError(error, actionTitle: "Cost Hold #\(hold.holdId)") { [weak self] in
                await self?.refreshBootstrap()
                await self?.refreshInboxExtras()
            }
        } catch {
            guard activeServerId == server.id else { return }
            pendingCostHolds = previous
            lastErrorMessage = error.localizedDescription
        }
    }

    public func releaseCostHold(taskId: String) async {
        guard let server = activeServer else { return }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            try await client.releaseCostHold(taskId: taskId)
            guard activeServerId == server.id else { return }
            lastErrorMessage = nil
            await refreshBootstrap()
            await refreshInboxExtras()
        } catch let error as LooperAPIError {
            guard activeServerId == server.id else { return }
            handleAPIError(error, actionTitle: "Release Cost Hold") { [weak self] in
                await self?.refreshBootstrap()
                await self?.refreshInboxExtras()
            }
        } catch {
            guard activeServerId == server.id else { return }
            lastErrorMessage = error.localizedDescription
        }
    }

    /// Executes `POST /api/v1/confirm` for the currently staged `202 needs_confirmation` challenge.
    public func confirmPendingAction() async {
        guard let challenge = pendingConfirmation, let server = activeServer else { return }
        let followUp = pendingConfirmationFollowUp
        pendingConfirmation = nil
        pendingConfirmationFollowUp = nil
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            _ = try await client.confirmAction(id: challenge.confirmationId)
            guard activeServerId == server.id else { return }
            lastErrorMessage = nil
            await followUp?()
        } catch let error as LooperAPIError {
            guard activeServerId == server.id else { return }
            handleAPIError(error)
        } catch {
            guard activeServerId == server.id else { return }
            lastErrorMessage = error.localizedDescription
        }
    }

    public func dismissPendingConfirmation() {
        pendingConfirmation = nil
        pendingConfirmationFollowUp = nil
    }

    /// Triggers a safe test push notification to this paired device via `/api/v1/mobile_devices/test_push`.
    @discardableResult
    public func sendTestPush(dryRun: Bool = false) async -> TestPushResponse? {
        guard let server = activeServer else { return nil }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            let result = try await client.sendTestPush(deviceId: server.deviceId, dryRun: dryRun)
            guard activeServerId == server.id else { return nil }
            if result.sent > 0 {
                lastTestPushSummary = "Sent (\(result.sent))"
            } else if let firstErr = result.results.first?.errorCode, !firstErr.isEmpty {
                lastTestPushSummary = "Failed: \(firstErr)"
            } else if result.attempted == 0 {
                lastTestPushSummary = "No push token registered on host"
            } else {
                lastTestPushSummary = "Skipped (\(result.skipped))"
            }
            lastErrorMessage = nil
            return result
        } catch let error as LooperAPIError {
            guard activeServerId == server.id else { return nil }
            lastTestPushSummary = error.localizedDescription
            handleAPIError(error)
            return nil
        } catch {
            guard activeServerId == server.id else { return nil }
            lastTestPushSummary = error.localizedDescription
            lastErrorMessage = error.localizedDescription
            return nil
        }
    }

    // MARK: - Inbox Actions (Optimistic Update + Rollback)

    public func replyToGate(
        _ gate: GateItem,
        text: String,
        agendaItem: String? = nil,
        option: String? = nil
    ) async {
        guard let server = activeServer else { return }
        let previousSnapshot = snapshot

        if let current = snapshot {
            let remaining = current.pendingGates.filter { $0.id != gate.id }
            snapshot = copySnapshot(current, pendingGates: remaining)
        }

        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            _ = try await client.replyGate(
                taskId: gate.taskId,
                gate: gate.step,
                text: text,
                agendaItem: agendaItem,
                option: option
            )
            guard activeServerId == server.id else { return }
            if highlightedGateId == gate.id {
                highlightedGateId = nil
            }
            lastErrorMessage = nil
        } catch let error as LooperAPIError {
            guard activeServerId == server.id else { return }
            snapshot = previousSnapshot
            handleAPIError(error)
        } catch {
            guard activeServerId == server.id else { return }
            snapshot = previousSnapshot
            lastErrorMessage = error.localizedDescription
        }
    }

    public func confirmClientRequest(_ request: ClientConfirmRequest) async {
        guard let server = activeServer else { return }
        let previousSnapshot = snapshot

        if let current = snapshot {
            let remaining = current.pendingClientRequests.filter { $0.requestId != request.requestId }
            snapshot = copySnapshot(current, pendingClientRequests: remaining)
        }

        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            _ = try await client.confirmClientRequest(requestId: request.requestId)
            guard activeServerId == server.id else { return }
            if highlightedClientRequestId == request.requestId {
                highlightedClientRequestId = nil
            }
            lastErrorMessage = nil
        } catch let error as LooperAPIError {
            guard activeServerId == server.id else { return }
            snapshot = previousSnapshot
            handleAPIError(error)
        } catch {
            guard activeServerId == server.id else { return }
            snapshot = previousSnapshot
            lastErrorMessage = error.localizedDescription
        }
    }

    public func declineClientRequest(_ request: ClientConfirmRequest, reason: String? = nil) async {
        guard let server = activeServer else { return }
        let previousSnapshot = snapshot

        if let current = snapshot {
            let remaining = current.pendingClientRequests.filter { $0.requestId != request.requestId }
            snapshot = copySnapshot(current, pendingClientRequests: remaining)
        }

        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            _ = try await client.declineClientRequest(requestId: request.requestId, reason: reason)
            guard activeServerId == server.id else { return }
            if highlightedClientRequestId == request.requestId {
                highlightedClientRequestId = nil
            }
            lastErrorMessage = nil
        } catch let error as LooperAPIError {
            guard activeServerId == server.id else { return }
            snapshot = previousSnapshot
            handleAPIError(error)
        } catch {
            guard activeServerId == server.id else { return }
            snapshot = previousSnapshot
            lastErrorMessage = error.localizedDescription
        }
    }

    // MARK: - Private Helpers

    private func resetActiveSessionState() {
        connectionGeneration &+= 1
        stopEventStream()
        stopDirectPromotionTimer()
        inFlightNeedsYouOptimisticByItemId.removeAll()
        inflightBootstrap?.task.cancel()
        inflightBootstrap = nil
        sendMessageTask?.cancel()
        sendMessageTask = nil
        isSendingMessage = false
        canSteerActiveTurn = false
        activeTurnMessageId = nil
        isRefreshing = false
        isLoadingHistory = false
        loadedHistorySessionKey = nil
        snapshot = nil
        cachedTasksPageTasks = []
        preferTasksPageStatusInMerge = false
        archivedTaskIds = []
        workbenchTasks = []
        collabRequestsById = [:]
        activeHandoffs = []
        selectedWorkbenchManagerFilter = nil
        serverHealth = nil
        managers = []
        selectedManagerId = "manager"
        managerSessions = []
        pendingDesktopApprovals = []
        pendingCostHolds = []
        providerPoolAccounts = []
        schedules = []
        webhooks = []
        isLoadingOpsMonitor = false
        opsMonitorErrorMessage = nil
        pendingConfirmation = nil
        pendingConfirmationFollowUp = nil
        lastTestPushSummary = nil
        lastPromotionDecision = nil
        for task in liveWorkersRefreshTasks.values {
            task.cancel()
        }
        liveWorkersRefreshTasks.removeAll()
        liveWorkerBuffers = [:]
        liveWorkersByTaskId = [:]
        liveWorkerStatesByDispatchId = [:]
        fleetPulse = nil
        fleetPulseSupported = true
        botSessions = []
        activeSessionRouteEvents = []
        liveRoomMessagesByTaskId = [:]
        specialists = []
        specialistsSupported = true
        taskCollaborationByTaskId = [:]
        workItems = []
        workItemsSupported = true
        isLoadingWorkItems = false
        automations = []
        automationsSupported = true
        contractGateDecisions = []
        contractGatesSupported = true
        botMailThreads = []
        botMailSupported = true
        isLoadingBotMail = false
        botGroupRooms = []
        botRoomsSupported = true
        isLoadingBotRooms = false
        taskBoardItems = []
        taskBoardColumnCounts = TaskBoardColumnCounts()
        taskBoardSupported = true
        taskBoardUsingFallback = false
        isLoadingTaskBoard = false
        taskTraceSummaryByTaskId = [:]
        messages = []
        lastEventId = nil
        lastErrorMessage = nil
        highlightedGateId = nil
        highlightedWorkItemId = nil
        highlightedClientRequestId = nil
        highlightedDesktopApprovalId = nil
        highlightedTaskId = nil
    }

    private func removeStaleProfiles(matchingDeviceId deviceId: String, keeping keepId: UUID) {
        let stale = servers.filter { $0.deviceId == deviceId && $0.id != keepId }
        for old in stale {
            try? tokenStore.delete(forKey: old.tokenKey)
            resolvedEndpointByServerId.removeValue(forKey: old.id)
        }
        servers.removeAll { $0.deviceId == deviceId && $0.id != keepId }
    }

    private func effectiveProfile(for server: ServerProfile) -> ServerProfile {
        guard let resolved = resolvedEndpointByServerId[server.id],
              resolved != server.baseURL,
              let adjusted = try? server.usingEndpoint(resolved) else {
            return server
        }
        return adjusted
    }

    private func flushPendingPushTokenIfNeeded() async {
        guard let registration = pendingPushRegistration, let server = activeServer else { return }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        try? await client.registerPushToken(registration)
    }

    private func persistProfiles() {
        profileStore.saveProfiles(servers)
        profileStore.saveActiveServerId(activeServerId)
    }

    private func handleAPIError(
        _ error: LooperAPIError,
        actionTitle: String? = nil,
        onConfirmed: (@MainActor () async -> Void)? = nil
    ) {
        switch error {
        case .needsConfirmation(let confirmationId, let impact):
            pendingConfirmation = ConfirmationChallenge(
                confirmationId: confirmationId,
                impact: impact,
                actionTitle: actionTitle
            )
            pendingConfirmationFollowUp = onConfirmed
            lastErrorMessage = nil
        case .unauthorized, .missingToken:
            stopDirectPromotionTimer()
            lastErrorMessage = error.localizedDescription
            connectionState = .reauthRequired(error.localizedDescription)
        case .tunnelOffline(let slug):
            // Relay reports host offline: never clear tokens or force re-pairing.
            stopDirectPromotionTimer()
            lastErrorMessage = nil
            connectionState = .hostOffline(slug: slug, message: error.localizedDescription)
        case .httpsRequired(let message):
            lastErrorMessage = error.localizedDescription
            connectionState = .error(message.isEmpty ? error.localizedDescription : message)
        case .privateLanHttpDisabled:
            lastErrorMessage = error.localizedDescription
            connectionState = .error(error.localizedDescription)
        default:
            lastErrorMessage = error.localizedDescription
            if connectionState != .connected {
                connectionState = .error(error.localizedDescription)
            }
        }
    }

    private func copySnapshot(
        _ base: BootstrapSnapshot,
        pendingGates: [GateItem]? = nil,
        pendingClientRequests: [ClientConfirmRequest]? = nil
    ) -> BootstrapSnapshot {
        BootstrapSnapshot(
            serverVersion: base.serverVersion,
            serverName: base.serverName,
            deviceId: base.deviceId,
            eventSeq: base.eventSeq,
            activeTasks: base.activeTasks,
            pendingGates: pendingGates ?? base.pendingGates,
            pendingClientRequests: pendingClientRequests ?? base.pendingClientRequests,
            pendingDesktopApprovalsCount: base.pendingDesktopApprovalsCount,
            unreadAttention: base.unreadAttention,
            managersCount: base.managersCount,
            managers: base.managers,
            routingMode: base.routingMode,
            deviceScope: base.deviceScope,
            health: base.health
        )
    }

    private func extractError<T>(_ result: Result<T, any Error>) -> (any Error)? {
        if case .failure(let error) = result {
            return error
        }
        return nil
    }

    private func rebuildWorkbenchTasks() {
        let snapshotTasks = snapshot?.activeTasks ?? []
        let pageTasks = cachedTasksPageTasks

        if snapshotTasks.isEmpty && pageTasks.isEmpty {
            workbenchTasks = []
            return
        }

        let pageById = Dictionary(pageTasks.map { ($0.taskId, $0) }, uniquingKeysWith: { first, _ in first })
        let snapshotById = Dictionary(snapshotTasks.map { ($0.taskId, $0) }, uniquingKeysWith: { first, _ in first })

        var merged: [TaskSummary] = []
        var seen: Set<String> = []

        for task in snapshotTasks {
            guard !archivedTaskIds.contains(task.taskId), !seen.contains(task.taskId) else { continue }
            seen.insert(task.taskId)
            if let pageCopy = pageById[task.taskId] {
                if preferTasksPageStatusInMerge {
                    merged.append(Self.mergeTaskSummary(primary: pageCopy, fallback: task))
                } else {
                    merged.append(Self.mergeTaskSummary(primary: task, fallback: pageCopy))
                }
            } else {
                merged.append(task)
            }
        }

        for task in pageTasks {
            guard !archivedTaskIds.contains(task.taskId), !seen.contains(task.taskId) else { continue }
            seen.insert(task.taskId)
            if let snapCopy = snapshotById[task.taskId] {
                if preferTasksPageStatusInMerge {
                    merged.append(Self.mergeTaskSummary(primary: task, fallback: snapCopy))
                } else {
                    merged.append(Self.mergeTaskSummary(primary: snapCopy, fallback: task))
                }
            } else {
                merged.append(task)
            }
        }

        workbenchTasks = merged
        if taskBoardUsingFallback {
            rebuildFallbackTaskBoard()
        }
    }

    private static func mergeTaskSummary(primary: TaskSummary, fallback: TaskSummary) -> TaskSummary {
        func nonEmpty(_ value: String?) -> String? {
            guard let trimmed = value?.trimmingCharacters(in: .whitespacesAndNewlines), !trimmed.isEmpty else {
                return nil
            }
            return value
        }

        let resolvedName: String
        if !primary.name.isEmpty && primary.name != primary.taskId {
            resolvedName = primary.name
        } else if !fallback.name.isEmpty {
            resolvedName = fallback.name
        } else {
            resolvedName = primary.name
        }

        return TaskSummary(
            taskId: primary.taskId,
            name: resolvedName,
            status: !primary.status.isEmpty ? primary.status : fallback.status,
            group: !primary.group.isEmpty ? primary.group : fallback.group,
            phase: nonEmpty(primary.phase) ?? fallback.phase,
            projectName: nonEmpty(primary.projectName) ?? fallback.projectName,
            managerId: nonEmpty(primary.managerId) ?? fallback.managerId,
            managerName: nonEmpty(primary.managerName) ?? fallback.managerName,
            requirement: nonEmpty(primary.requirement) ?? fallback.requirement,
            resultSummary: nonEmpty(primary.resultSummary) ?? fallback.resultSummary,
            latestProgress: nonEmpty(primary.latestProgress) ?? fallback.latestProgress,
            completedSteps: primary.completedSteps ?? fallback.completedSteps,
            totalSteps: primary.totalSteps ?? fallback.totalSteps,
            costUsd: primary.costUsd ?? fallback.costUsd,
            hasCostHold: primary.hasCostHold || fallback.hasCostHold,
            hasPR: primary.hasPR ?? fallback.hasPR,
            changedFilesCount: primary.changedFilesCount ?? fallback.changedFilesCount,
            createdAt: nonEmpty(primary.createdAt) ?? fallback.createdAt,
            updatedAt: nonEmpty(primary.updatedAt) ?? fallback.updatedAt,
            steps: !primary.steps.isEmpty ? primary.steps : fallback.steps,
            projectId: nonEmpty(primary.projectId) ?? fallback.projectId
        )
    }

    #if targetEnvironment(simulator)
    /// Applies Simulator-only loopback auto-pairing and initial tab selection from launch arguments.
    /// Compiled strictly under `#if targetEnvironment(simulator)` so physical iOS builds have zero test-hook surface.
    @discardableResult
    public func applySimulatorLaunchConfig(_ config: SimulatorLaunchConfig) -> Bool {
        if let tab = config.initialTab {
            selectedTab = tab
        }
        if let locale = config.localeOverride {
            languagePreference = locale
        }
        if let grouping = config.workbenchGrouping {
            workbenchGroupingMode = grouping
        }
        if config.openSessionSwitcher {
            simulatorShouldOpenSwitcherOnAppear = true
        }

        guard let serverURL = config.serverURL,
              let deviceToken = config.deviceToken,
              !deviceToken.isEmpty else {
            return config.initialTab != nil
                || config.localeOverride != nil
                || config.workbenchGrouping != nil
                || config.openSessionSwitcher
        }

        let effectiveDeviceId = config.deviceId ?? "sim-device"
        do {
            let endpoint = try ServerEndpoint(url: serverURL, allowLoopback: true)
            let profile = try ServerProfile(
                name: serverURL.host ?? "Looper Simulator",
                endpoints: [endpoint],
                deviceId: effectiveDeviceId,
                scope: .full
            )
            try tokenStore.save(token: deviceToken, forKey: profile.tokenKey)
            resetActiveSessionState()
            removeStaleProfiles(matchingDeviceId: profile.deviceId, keeping: profile.id)
            servers.append(profile)
            activeServerId = profile.id
            resolvedEndpointByServerId[profile.id] = endpoint.url
            persistProfiles()
            if let tab = config.initialTab {
                selectedTab = tab
            }
            if let locale = config.localeOverride {
                languagePreference = locale
            }
            if let grouping = config.workbenchGrouping {
                workbenchGroupingMode = grouping
            }
            if config.openSessionSwitcher {
                simulatorShouldOpenSwitcherOnAppear = true
            }
            return true
        } catch {
            lastErrorMessage = error.localizedDescription
            return false
        }
    }
    #endif
}
